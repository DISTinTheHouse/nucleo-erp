from collections import defaultdict
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from rest_framework.exceptions import ValidationError
from nucleo.kpis import error_de_parametro

from auditoria.models import AuditoriaEvento
from catalogo.codigos import sku_base_variante
from catalogo.tallas import ordenar_tallas
from ventas.models import Pedido, PedidoDetalleTalla
from ventas.services.retencion_service import exigir_no_retenido
from ventas.services.sku_produccion_service import es_muestra
from ventas.api.selector_pedidos import nombre_cliente_pedido
from wms.models import Estado as PackingEstado, Picking, PickingDetalle, Transferencia
from wms.services.existencia_service import ExistenciaService
from wms.services.transferencia_service import TransferenciaService
from wms.services.picking_pipeline.catalogs import (
    ALMACEN_POR_DESTINO,
    almacenes_por_destino,
    almacenes_visibles,
    armar_header_preview,
    armar_payload_vacio,
    cargar_catalogos,
    pedidos_visibles,
    programaciones_de,
    surtido_por_destino,
    serializar_almacen,
    sugerir_apartados_por_defecto,
    sugerir_origen,
    LIMITE_PEDIDOS,
    LIMITE_PEDIDOS_MAX,
)
from wms.services.picking_pipeline.cantidad_validator import resolve_requested_items
from wms.services.picking_pipeline.context import (
    parse_pk_estricto,
    validar_contexto_picking,
)
from wms.services.picking_pipeline.pendientes import (
    armar_tracker_pedido,
    build_snapshots,
    historical_maps,
)
from wms.utils.decimales import normalizar_decimal
from wms.utils.folios import generate_folio


# Programación de servicio → flag de la talla del pedido que la lleva. EMBARQUE y
# APARTADO no filtran: van todas las tallas.
FLAG_POR_SERVICIO = {
    Picking.ProgramacionDestino.BORDADO: "lleva_bordado",
    Picking.ProgramacionDestino.REFLEJANTE: "lleva_reflejante",
    Picking.ProgramacionDestino.CORTE_MANGA: "lleva_corte_manga",
}


def servicios_de_talla(talla):
    return [servicio for servicio, flag in FLAG_POR_SERVICIO.items() if getattr(talla, flag, False)]


def _piezas(valor):
    return format(normalizar_decimal(valor).normalize(), "f")


def validar_tope_programado(pedido, destino, requested_items):
    """Hotfix go-live (2C): no se surte más de lo que Mesa de Control programó.

    Con ``programacion_destino``, lo surtido a ese destino (pickings y renglones no
    cancelados, como ``surtido_por_destino``) más este picking no pasa de la suma de sus
    parcialidades programadas; un destino sin parcialidades tiene 0. Con o sin destino,
    todo lo surtido del pedido (también los pickings viejos sin destino) más este
    picking no pasa del total programado. Antes el excedente no se bloqueaba y sólo el
    front avisaba (2d757025). Se llama bajo el lock del pedido: dos altas simultáneas
    del mismo pedido se ven una a otra. Una consulta."""
    programado = defaultdict(Decimal)
    for parcialidad in (pedido.programacion_conf or {}).get("programaciones") or []:
        programado[parcialidad.get("destino")] += normalizar_decimal(parcialidad.get("cantidad"))
    surtido = surtido_por_destino(pedido, incluir_sin_destino=True)
    solicitado = sum((normalizar_decimal(item["cantidad"]) for item in requested_items), Decimal("0"))
    topes = [("el pedido", sum(programado.values(), Decimal("0")), sum(map(normalizar_decimal, surtido.values()), Decimal("0")))]
    if destino:
        topes.insert(0, (destino, programado[destino], normalizar_decimal(surtido.get(destino))))
    for nombre, tope, ya_surtido in topes:
        if ya_surtido + solicitado > tope:
            raise ValidationError({"picking_detalle": (
                f"No se puede surtir más de lo programado: {nombre} tiene {_piezas(tope)} piezas "
                f"programadas, ya se surtieron {_piezas(ya_surtido)} y este picking trae "
                f"{_piezas(solicitado)} (quedan {_piezas(max(tope - ya_surtido, Decimal('0')))})."
            )})


class PickingService:
    """Facade público del módulo de picking (WMS).

    Modelo **Tracker de prendas por pedido** (v2 rediseño):
    - ``onboarding_payload``: catálogos + selector origen/destino +
      existencia + ``header.tracker`` con los KPIs de surtido del pedido.
    - ``handle_store``: crea el documento ``Picking`` + ``PickingDetalle`` +
      folio y genera la ``Transferencia`` (folio TR) origen → destino que
      mueve el inventario. No crea reservas.
    - El almacén destino es **seleccionable libremente** por el usuario
      (sugerencia default a APARTADOS, sin obligatoriedad).
    - Los campos ``cantidad_asignada / cantidad_surtida`` de
      ``PickingDetalle`` alimentan los dashboards de ``% surtido`` y
      ``% avance`` del pedido y de sus órdenes de trabajo vinculadas.
      Lo asignado cuenta como surtido desde que se crea el picking.

    Flujo real operativo:
      1. ``GET onboarding`` → seleccionar pedido / origen / destino / cantidades.
      2. ``POST create`` → picking + TR que deja las prendas en el destino.
      3. ``trasladar`` → otra TR por cada cambio de almacén.

    No crea reservas ni órdenes de producción dentro de este endpoint:
    - Reservas y órdenes de trabajo quedan en sus propios endpoints/services de
      otros módulos (Produccion) cuando el flujo de negocio lo necesite.
    """

    # ------------------------------------------------------------------
    # Helpers tracking (porcentajes y totales normalizados)
    # ------------------------------------------------------------------
    @classmethod
    def _armar_tracker(cls, pedido, picking_maps=None):
        """Delega SSoT a ``armar_tracker_pedido()`` (pendientes.py).

        Se mantiene este wrapper aquí por backwards-compat: el servicio de
        onboarding lo usa directamente, y el serializer de Pedido usa el
        mismo helper para garantizar idéntica métrica entre pantallas.

        ``picking_maps`` se pasa tal cual al helper: cuando el llamador ya
        resolvió los mapas históricos, el tracker no repite la agregación.
        """
        return armar_tracker_pedido(pedido, picking_maps=picking_maps)

    # ------------------------------------------------------------------
    # GET onboarding (4 pasos: pedido → origen/destino → existencias → OT)
    # ------------------------------------------------------------------
    @classmethod
    def onboarding_payload(
        cls,
        user,
        pedido_id=None,
        almacen_origen_id=None,
        almacen_destino_id=None,
        limite_pedidos=None,
        vista_detalle=False,
        programacion_destino=None,
        vista_catalogos=False,
    ):
        """``vista_detalle`` (``?vista=detalle``, EC-987) con ``pedido_id``: sólo el
        paso 2, sin los catálogos del paso 1. Sin pedido no cambia nada.

        ``vista_catalogos`` (``?vista=catalogos``, EC-1097): el paso 1 sin ``pedidos`` ni
        ``pedidos_truncado`` (los pide ``onboarding/pedidos/``); lo demás igual. Con
        ``pedido_id`` es 400: no hay pedidos que acotar.

        ``programacion_destino`` BORDADO/REFLEJANTE/CORTE_MANGA: ``picking_detalle``
        trae sólo las tallas que llevan ese servicio; EMBARQUE/APARTADO, todas."""
        programacion_destino = (programacion_destino or "").strip() or None
        if programacion_destino and programacion_destino not in Picking.ProgramacionDestino.values:
            raise error_de_parametro("programacion_destino", "Destino inexistente.")
        pedido_id = parse_pk_estricto(pedido_id, "pedido")
        solo_detalle = vista_detalle and pedido_id is not None
        if vista_catalogos and pedido_id is not None:
            raise error_de_parametro(
                "vista", "`catalogos` no trae pedidos: no se combina con `pedido` (usa `vista=detalle`).",
            )
        # Sin lista (``vista=catalogos``) ``pedidos_limit`` no tiene efecto: no se valida.
        limite_pedidos = LIMITE_PEDIDOS if vista_catalogos else min(
            parse_pk_estricto(limite_pedidos, "pedidos_limit") or LIMITE_PEDIDOS, LIMITE_PEDIDOS_MAX
        )
        almacen_origen_id = parse_pk_estricto(almacen_origen_id, "almacen_origen")
        almacen_destino_id = parse_pk_estricto(almacen_destino_id, "almacen_destino")
        empresa = getattr(user, "empresa", None)
        if empresa is None:
            return armar_payload_vacio(con_catalogos=not solo_detalle, con_pedidos=not vista_catalogos)

        es_staff = getattr(user, "is_superuser", False) or getattr(
            user, "is_admin_empresa", False
        )
        sucursal_ids = user.sucursales_permitidas()

        pedido_qs = pedidos_visibles(empresa, es_staff, sucursal_ids)
        almacenes_qs = almacenes_visibles(empresa, es_staff, sucursal_ids)
        if solo_detalle:
            catalogos, almacenes_por_sucursal = {}, {}
        else:
            catalogos, almacenes_por_sucursal = cargar_catalogos(
                user, empresa, es_staff, sucursal_ids, pedido_qs, almacenes_qs, limite_pedidos,
                con_pedidos=not vista_catalogos,
            )

        almacen_origen = (
            almacenes_qs.filter(pk=almacen_origen_id).first() if almacen_origen_id else None
        )
        almacen_destino = (
            almacenes_qs.filter(pk=almacen_destino_id).first() if almacen_destino_id else None
        )
        # Un id que no existe o está fuera de alcance es 400, igual que ``pedido``:
        # antes se reemplazaba en silencio por la sugerencia (#817).
        if almacen_origen_id and almacen_origen is None:
            raise error_de_parametro("almacen_origen", "Almacén no encontrado o sin acceso.")
        if almacen_destino_id and almacen_destino is None:
            raise error_de_parametro("almacen_destino", "Almacén no encontrado o sin acceso.")

        payload = {
            **catalogos,
            "almacen_origen": serializar_almacen(almacen_origen),
            "almacen_destino": serializar_almacen(almacen_destino),
            "header": {
                "fecha_picking_sugerida": None,
                "folio_sugerido_preview": None,
                "tracker": cls._armar_tracker(None),
            },
            "pedido": None,
            "picking_detalle": [],
        }

        if pedido_id is None:
            return payload

        pedido = pedido_qs.filter(pk=pedido_id).first()
        if pedido is None:
            raise error_de_parametro("pedido", "Pedido no encontrado o sin acceso.")

        # Mapas históricos del pedido, UNA sola vez por petición: los consumen
        # el tracker del header y los snapshots por línea. Antes cada uno
        # llamaba a ``historical_maps`` por su cuenta y la agregación sobre
        # ``PickingDetalle`` corría dos veces. El de aquí va sin ``talla_ids``
        # (todas las líneas del pedido), que es exactamente el conjunto que
        # ``build_snapshots`` recibe en este flujo.
        asignado_map, surtido_map = historical_maps(pedido)
        picking_maps = {"asignado_map": asignado_map, "surtido_map": surtido_map}

        header_base = armar_header_preview(pedido)
        header_base["tracker"] = cls._armar_tracker(pedido, picking_maps=picking_maps)
        payload["header"] = header_base

        # Almacenes por destino de la sucursal del pedido, con la misma regla
        # (ACTIVO + ``permite_entrada``) que el listado: alimentan la sugerencia
        # de destino y ``pedido.programaciones[].almacen_sugerido``. Se reusa lo
        # que el listado ya resolvió; solo consulta sin listado (``vista=detalle``)
        # o si el pedido quedó fuera de los 50.
        almacenes_destino = almacenes_por_sucursal.get(pedido.sucursal_id)
        if almacenes_destino is None:
            almacenes_destino = almacenes_por_destino(pedido)

        # Sin query param: destino = el almacén al que apuntan las programaciones
        # del pedido si es uno solo (#816), si no APARTADOS; origen =
        # ``sugerir_origen``, que nunca repite el destino.
        if almacen_destino is None:
            programados = {
                almacenes_destino[nombre].pk: almacenes_destino[nombre]
                for p in (pedido.programacion_conf or {}).get("programaciones") or []
                if (nombre := ALMACEN_POR_DESTINO.get(p.get("destino"))) in almacenes_destino
                # Nunca el origen pedido: el POST rechaza origen = destino.
                and almacenes_destino[nombre] != almacen_origen
            }
            almacen_destino = (
                next(iter(programados.values())) if len(programados) == 1
                else almacenes_destino.get(ALMACEN_POR_DESTINO["APARTADO"])
            )
            payload["almacen_destino"] = serializar_almacen(almacen_destino)
        if almacen_origen is None:
            almacen_origen = sugerir_origen(pedido, almacen_destino)
            payload["almacen_origen"] = serializar_almacen(almacen_origen)

        tallas_qs = PedidoDetalleTalla.objects.filter(pedido_detalle__pedido=pedido)
        if programacion_destino in FLAG_POR_SERVICIO:
            tallas_qs = tallas_qs.filter(**{FLAG_POR_SERVICIO[programacion_destino]: True})
        tallas = list(
            # Las muestras se surten por su SKU de muestra (existencia propia en
            # ``Existencia.variante_produccion``); ``build_snapshots`` lo resuelve.
            tallas_qs
            .select_related(
                "talla",
                "pedido_detalle__producto",
                "variante",
                "variante__talla",
                "variante__color",
                # ``str(talla.variante)`` (abajo, en ``producto_variante_nombre``)
                # entra a ``ProductoVariante.__str__``, que compone
                # ``producto.nombre - color.nombre - talla.nombre``. ``color`` y
                # ``talla`` ya venían; ``producto`` NO, y disparaba una consulta
                # por renglón. Ojo: ``pedido_detalle__producto`` cubre el mismo
                # producto pero por OTRA ruta de FK, y ``select_related`` no las
                # comparte.
                "variante__producto",
            )
            .order_by("pedido_detalle_id", "id")
        )
        snapshots = build_snapshots(
            tallas,
            pedido,
            almacen_origen=almacen_origen,
            picking_maps=picking_maps,
        )

        detalle_payload = []
        for snap in snapshots:
            talla = snap.talla
            requiere_bordado = bool(getattr(talla, "lleva_bordado", False))
            requiere_reflejante = bool(getattr(talla, "lleva_reflejante", False))
            requiere_corte_manga = bool(getattr(talla, "lleva_corte_manga", False))
            muestra = talla.sku_muestra_obj
            producto = talla.pedido_detalle.producto

            detalle_payload.append(
                {
                    "pedido_detalle": talla.pedido_detalle_id,
                    "pedido_detalle_talla": talla.id,
                    "producto": talla.pedido_detalle.producto_id,
                    "producto_nombre": (
                        producto.nombre if producto else talla.pedido_detalle.producto_nombre_externo
                    ),
                    "producto_variante": talla.variante_id,
                    "producto_variante_nombre": (
                        str(talla.variante) if talla.variante_id else None
                    ),
                    # Mismos nombres que packing y despacho (#1275, #1277).
                    "producto_variante_sku": getattr(talla.variante, "sku", None),
                    "producto_codigo": getattr(producto, "codigo", None),
                    "producto_cod_proscai": getattr(producto, "cod_proscai", None),
                    # SKU de modelo/color sin talla de la variante que se surte (EC-1093):
                    # mismo color que ``producto_variante_sku`` y ``color_nombre``, aunque
                    # el renglón del pedido diga otro. ``variante__producto``/``__color``
                    # ya vienen en el ``select_related``: 0 consultas. ``None`` en muestras,
                    # sin variante o si no se puede armar.
                    "sku_base": sku_base_variante(talla.variante),
                    # Muestra: se surte por su SKU de muestra (``null`` si aún no tiene).
                    "es_muestra": es_muestra(talla.pedido_detalle),
                    "variante_produccion": getattr(muestra, "pk", None),
                    "sku_muestra": getattr(muestra, "sku", None),
                    "talla": getattr(talla.variante, "talla_id", None) or talla.talla_id,
                    "talla_nombre": getattr(
                        getattr(talla.variante, "talla", None), "nombre", None
                    ) or getattr(talla.talla, "nombre", None),
                    "color": getattr(talla.variante, "color_id", None) or getattr(muestra, "color_id", None),
                    "color_nombre": getattr(
                        getattr(talla.variante, "color", None), "nombre", None
                    ) or getattr(getattr(muestra, "color", None), "nombre", None),
                    "cantidad_pedida": str(snap.cantidad_pedida),
                    "cantidad_ya_asignada": str(snap.cantidad_asignada_historica),
                    "cantidad_ya_surtida": str(snap.cantidad_surtida_historica),
                    "cantidad_pendiente": str(snap.cantidad_pendiente),
                    "existencia_fisica": str(snap.existencia_fisica),
                    "existencia_reservada": str(snap.existencia_reservada),
                    "existencia_disponible": str(snap.existencia_disponible),
                    "maximo_picking_permitido": str(snap.maximo_picking_permitido),
                    "requiere_bordado": requiere_bordado,
                    "requiere_reflejante": requiere_reflejante,
                    "requiere_corte_manga": requiere_corte_manga,
                    "servicios": servicios_de_talla(talla),
                    "bordado_config": getattr(talla, "bordado_config", None),
                    "reflejante_config": getattr(talla, "reflejante_config", None),
                    "corte_manga_config": getattr(talla, "corte_manga_config", None),
                }
            )

        payload["pedido"] = {
            "id": pedido.id,
            "folio": pedido.folio,
            "cliente": pedido.cliente_id,
            "cliente_nombre": nombre_cliente_pedido(pedido),
            "sucursal": pedido.sucursal_id,
            "sucursal_nombre": getattr(pedido.sucursal, "nombre", None),
            "programaciones": programaciones_de(pedido, almacenes_destino, surtido_por_destino(pedido)),
        }
        # Tallas de chica a grande dentro de cada línea del pedido (#1828). Solo la salida:
        # la consulta y ``build_snapshots`` siguen en el orden de ``id``.
        detalle_payload = ordenar_tallas(
            detalle_payload, talla=lambda fila: fila["talla_nombre"], grupo=lambda fila: fila["pedido_detalle"],
        )
        payload["picking_detalle"] = detalle_payload
        return payload

    # ------------------------------------------------------------------
    # POST onboarding: solo crear documento Picking + Detalle
    # ------------------------------------------------------------------
    @classmethod
    @transaction.atomic
    def handle_store(cls, data, user):
        """Crea el documento Picking (parcial o total) con sus detalles.

        Modelo **Tracker de prendas por pedido** (v2): este endpoint
        registra la ruta y las cantidades asignadas de un picking y genera
        la transferencia (folio TR) que mueve el inventario origen → destino.
        No genera reservas ni órdenes de trabajo.

        El almacén destino lo elige el usuario (selector libre). Si no
        envía ninguno, se sugiere APARTADOS como convención, pero ya no
        es obligatorio: si APARTADOS no existe, se le pide al usuario
        seleccionar un destino manualmente.
        """
        pedido = data.pop("pedido")
        almacen = data.pop("almacen")
        almacen_destino = data.pop("almacen_destino", None)
        operador = data.pop("operador")
        requested_rows = data.pop("picking_detalle")

        if almacen_destino is None:
            almacen_destino = sugerir_apartados_por_defecto(pedido)
            if almacen_destino is None:
                sucursal_nombre = (
                    getattr(getattr(pedido, "sucursal", None), "nombre", None)
                    or f"sucursal #{pedido.sucursal_id}"
                )
                raise ValidationError({
                    "almacen_destino": (
                        "Selecciona un almacén destino. No existe un APARTADOS "
                        f"default configurado para {sucursal_nombre}."
                    ),
                })

        # 1. Contexto (scope empresa / sucursal / permisos / origendestino)
        validar_contexto_picking(pedido, almacen, almacen_destino, operador, user)
        # Tenencia antes de bloquear nada; después, el Pedido primero (mismo orden
        # que packing y despacho, EC-574) y la retención revisada sobre la fila
        # bloqueada: un ``retener/`` concurrente ya no se cuela entre la lectura
        # del pedido y el alta (EC-953).
        # Las reglas del pedido de ``validar_contexto_picking`` se repiten sobre la
        # fila bloqueada (un ``cancelar/`` concurrente tampoco se cuela), con sus
        # mismos mensajes; si ya no existe, el 400 del pedido no encontrado.
        pedido_bloqueado = Pedido.objects.select_for_update(of=("self",)).filter(pk=pedido.pk).first()
        if pedido_bloqueado is None:
            raise ValidationError({"pedido": "Pedido no encontrado o sin acceso."})
        if pedido_bloqueado.estatus == Pedido.ESTATUS_CANCELADO:
            raise ValidationError({"pedido": "El pedido está CANCELADO; no se puede surtir."})
        exigir_no_retenido(pedido_bloqueado)
        if not pedido_bloqueado.activo or pedido_bloqueado.estatus not in (3, 4):
            raise ValidationError({"pedido": "El pedido no está autorizado ni en proceso; no se puede surtir."})

        # 2. Resolución y validación de líneas (individual + agregada)
        requested_items = resolve_requested_items(
            pedido, requested_rows, almacen_origen=almacen
        )
        flag = FLAG_POR_SERVICIO.get(data.get("programacion_destino"))
        sin_servicio = sorted(
            item["talla"].pk for item in requested_items if flag and not getattr(item["talla"], flag)
        )
        if sin_servicio:
            raise ValidationError({
                "picking_detalle": (
                    f"Las tallas {sin_servicio} no llevan {data['programacion_destino']}; "
                    "no se pueden surtir a esa programación."
                )
            })
        # 2b. Tope de lo programado, sobre la fila bloqueada (programación vigente).
        validar_tope_programado(pedido_bloqueado, data.get("programacion_destino"), requested_items)

        # 3. Folio picking
        folio = generate_folio(pedido.empresa, pedido.sucursal, "Picking", unico_en=Picking)

        # 4. Traspaso (folio TR): mueve las prendas del almacén origen al
        #    destino y deja el movimiento en el ledger de inventario.
        transferencia = TransferenciaService.handle_store(
            {
                "almacen_origen": almacen,
                "almacen_destino": almacen_destino,
                "observaciones": f"Traspaso del picking {folio}",
                "transferencia_detalle": [
                    {
                        "producto": item["talla"].pedido_detalle.producto,
                        "producto_variante": item["talla"].variante,
                        "variante_produccion": item["talla"].sku_muestra_obj,
                        "cantidad": item["cantidad"],
                    }
                    for item in requested_items
                ],
            },
            user,
            empresa=pedido.empresa,
            sucursal=pedido.sucursal,
        )

        # 5. Crear encabezado Picking
        picking = Picking.objects.create(
            folio=folio,
            empresa=pedido.empresa,
            sucursal=pedido.sucursal,
            pedido=pedido,
            operador=operador,
            almacen=almacen,
            almacen_destino=almacen_destino,
            usuario=user,
            transferencia=transferencia,
            total_lineas=len(requested_items),
            total_lineas_completas=0,
            **data,
        )
        # La TR nació antes que el picking (paso 4): se liga ahora (EC-916). Con
        # ``update()``: una consulta, sin fila de historial ni bitácora (ligarla no
        # es un cambio de estado).
        Transferencia.objects.filter(pk=transferencia.pk).update(picking=picking)
        transferencia.picking = picking

        # 6. bulk_create PickingDetalle + contar líneas completas. Crear la orden
        #    de surtido es surtir: lo asignado queda como surtido en ese momento.
        ahora = timezone.now()
        picking_rows = []
        # Las que cubren todo lo pendiente de su talla (deciden COMPLETADO/PARCIAL).
        lineas_completas = 0
        for item in requested_items:
            talla = item["talla"]
            cantidad = item["cantidad"]
            pendiente = item["cantidad_pendiente"]
            if cantidad == pendiente:
                lineas_completas += 1

            picking_rows.append(
                PickingDetalle(
                    picking=picking,
                    pedido_detalle=talla.pedido_detalle,
                    pedido_detalle_talla=talla,
                    producto=talla.pedido_detalle.producto,
                    producto_variante=talla.variante,
                    variante_produccion=talla.sku_muestra_obj,
                    cantidad_solicitada=cantidad,
                    cantidad_asignada=cantidad,
                    cantidad_surtida=cantidad,
                    estado=PickingDetalle.EstadoLinea.SURTIDA,
                    fecha_surtido=ahora,
                    operador=operador,
                    observaciones=item.get("observaciones") or None,
                )
            )

        PickingDetalle.objects.bulk_create(picking_rows)
        # Completado si cada línea cubre todo lo pendiente de su talla; si no, parcial.
        # Toda línea nace SURTIDA (crear el picking es surtir): completas = todas.
        picking.total_lineas_completas = len(picking_rows)
        update_fields = ["total_lineas_completas", "estado", "updated_at"]
        if lineas_completas == len(picking_rows):
            picking.estado = Picking.Estado.COMPLETADO
            picking.fecha_fin = ahora
            update_fields.append("fecha_fin")
        else:
            picking.estado = Picking.Estado.PARCIAL
        picking.save(update_fields=update_fields)

        # 7. Return: ordenes_trabajo_generadas vacío (low-noise: las OT van por
        #    módulo Produccion endpoints dedicados).
        ordenes_trabajo_generadas = []
        return picking, ordenes_trabajo_generadas

    @staticmethod
    def lineas_de_prendas(picking):
        """Renglones de TR con las prendas del picking: la ``cantidad_asignada`` de sus
        líneas vivas. Es lo que mueve ``trasladar`` y lo que regresa la cancelación."""
        return [
            {
                "producto": d.producto, "producto_variante": d.producto_variante,
                "variante_produccion": d.variante_produccion, "cantidad": d.cantidad_asignada,
            }
            for d in picking.picking_detalle.exclude(estado=PickingDetalle.EstadoLinea.CANCELADA)
            .filter(cantidad_asignada__gt=0)
            .exclude(producto__isnull=True, producto_variante__isnull=True, variante_produccion__isnull=True)
            .select_related("producto", "producto_variante", "variante_produccion")
        ]

    ESTADOS_TRASLADABLES = (
        Picking.Estado.PENDIENTE,
        Picking.Estado.ASIGNADO,
        Picking.Estado.EN_PROCESO,
        Picking.Estado.PAUSADO,
        Picking.Estado.PARCIAL,
        Picking.Estado.COMPLETADO,
    )

    @classmethod
    @transaction.atomic
    def trasladar(cls, picking, almacen, user, observaciones=None):
        """Mueve un picking abierto a otro almacén (p. ej. de bordados a EMBARQUE).

        Genera una transferencia (folio TR) con las prendas del picking desde el
        almacén donde están hoy hasta el nuevo, para que el inventario no las pierda.
        Después el picking queda en el nuevo almacén y sin destino (las prendas ya
        están ahí). Las ubicaciones de línea del almacén anterior se limpian.
        """
        picking = Picking.objects.select_for_update().get(pk=picking.pk)
        if picking.estado not in cls.ESTADOS_TRASLADABLES:
            raise ValidationError(
                {"estado": f"No se puede trasladar un picking en estado {picking.estado}."}
            )
        if picking.packings.exclude(estado=PackingEstado.CANCELADO).exists():
            raise ValidationError({"picking": "No se puede trasladar un picking que ya tiene packing."})
        actual = picking.almacen_actual
        if actual.pk == almacen.pk:
            raise ValidationError({"almacen": "El picking ya está en ese almacén."})
        # Un almacén sin empresa o sin sucursal tampoco pertenece al picking (#510).
        if almacen.empresa_id != picking.empresa_id:
            raise ValidationError({"almacen": "El almacén no pertenece a la empresa del picking."})
        if almacen.sucursal_id != picking.sucursal_id:
            raise ValidationError({"almacen": "El almacén no pertenece a la sucursal del picking."})
        if almacen.estatus != "ACTIVO":
            raise ValidationError({"almacen": "El almacén está inactivo."})
        if not bool(getattr(almacen, "permite_entrada", False)):
            raise ValidationError({"almacen": "Este almacén no permite entradas."})
        if not (getattr(user, "is_superuser", False) or getattr(user, "is_admin_empresa", False)):
            if picking.sucursal_id not in user.sucursales_permitidas():
                raise ValidationError({"picking": "No tiene acceso a la sucursal del picking."})

        # Trasladar solo mueve las prendas; lo surtido no cambia.
        lineas = cls.lineas_de_prendas(picking)
        # Las prendas cambian de almacén: la TR las saca del actual y las mete al nuevo.
        transferencia = None
        if lineas:
            transferencia = TransferenciaService.handle_store(
                {
                    "almacen_origen": actual,
                    "almacen_destino": almacen,
                    "observaciones": f"Traslado del picking {picking.folio}",
                    "picking": picking,  # EC-916: la TR recuerda su picking
                    "transferencia_detalle": lineas,
                },
                user,
                empresa=picking.empresa,
                sucursal=picking.sucursal,
            )

        antes = {
            "almacen_id": picking.almacen_id, "almacen_destino_id": picking.almacen_destino_id,
            "transferencia_id": picking.transferencia_id,
        }
        picking.almacen = almacen
        picking.almacen_destino = None
        picking.transferencia = transferencia  # sin líneas no hay TR que describa el traslado (#697)
        nota = f"Trasladado de {actual.nombre} a {almacen.nombre}."
        if transferencia is not None:
            nota += f" Transferencia {transferencia.folio}."
        if observaciones:
            nota += f" {observaciones}"
        picking.observaciones = f"{picking.observaciones}\n{nota}" if picking.observaciones else nota
        picking.save(update_fields=["almacen", "almacen_destino", "transferencia", "observaciones", "updated_at"])
        picking.picking_detalle.exclude(ubicacion__isnull=True).exclude(
            ubicacion__almacen=almacen
        ).update(ubicacion=None)

        AuditoriaEvento.objects.create(
            empresa=picking.empresa,
            usuario=user,
            modulo="wms",
            accion="TRASLADO_PICKING",
            tabla="picking",
            id_registro=str(picking.pk),
            antes_json=antes,
            despues_json={
                "almacen_id": almacen.pk, "almacen_destino_id": None,
                "transferencia_id": picking.transferencia_id,
            },
        )
        return picking

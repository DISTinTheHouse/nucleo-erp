import logging
from collections import defaultdict
from decimal import Decimal

from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Q, Sum
from rest_framework.exceptions import ValidationError
from nucleo.kpis import error_de_parametro

from logistica.models import Envio
from hr.models import Empleado
from ventas.api.selector_pedidos import nombre_cliente_pedido
from ventas.models import Pedido, PedidoDetalleTalla
from ventas.services.sku_produccion_service import TALLAS_DE_LINEA_NO_MUESTRA_Q, linea_no_muestra_q
from wms.models import Despacho, DespachoDetalle, DespachoGuia, Packing, PackingDetalle, PickingDetalle
from inventarios.models import Existencia, MovimientoInventario, MovimientoInventarioDetalle, TipoMovimiento
from inventarios.services import costeo
from wms.scope import documentos_wms_visibles
from wms.services.existencia_service import SaldoExistenciaAlmacen
from ventas.services.retencion_service import bloquear_pedido_vivo
from wms.services.packing_service import _almacen_actual
from wms.services.picking_pipeline.context import parse_pk_estricto
from wms.utils.decimales import stock_espejo

logger = logging.getLogger(__name__)

# Línea de packing cuya línea de pedido no es muestra (mismo criterio que
# ``TALLAS_DE_LINEA_NO_MUESTRA_Q``).
PACKING_DETALLE_NO_MUESTRA_Q = linea_no_muestra_q("picking_detalle__pedido_detalle__")

# 400 de un ``despacho_detalle`` con renglones repetidos (#1825), aquí y en
# ``DespachoCreateSerializer``: el front lo muestra tal cual, así que va en lenguaje de
# negocio; los ids (internos) van al log.
MENSAJE_RENGLONES_REPETIDOS = "Hay renglones del embarque repetidos. Revisa la captura e inténtalo de nuevo."


def _piezas(cantidad):
    """``Decimal`` de piezas sin ceros de relleno (``188.0000`` -> ``188``)."""
    return f"{cantidad.normalize():f}"


def actualizar_estado_envio(packing):
    """Estado del packing según lo enviado: sus renglones vivos en despachos activos.
    Todos → ENVIADO; algunos → ENVIADO_PARCIAL; ninguno → PENDIENTE. Un packing
    cancelado no se toca. Una consulta de conteo y, si cambia, un ``UPDATE``."""
    if packing.estado == Packing.EstadoPacking.CANCELADO:
        return
    enviado = DespachoDetalle.objects.filter(
        packing_detalle=OuterRef("pk"), despacho__estado=Despacho.Estado.ACTIVO
    )
    cuenta = (
        PackingDetalle.objects.filter(packing_id=packing.pk).exclude(estado="CANCELADO")
        .aggregate(vivos=Count("id"), enviados=Count("id", filter=Q(Exists(enviado))))
    )
    if cuenta["enviados"] == 0:
        nuevo = Packing.EstadoPacking.PENDIENTE
    elif cuenta["enviados"] == cuenta["vivos"]:
        nuevo = Packing.EstadoPacking.ENVIADO
    else:
        nuevo = Packing.EstadoPacking.ENVIADO_PARCIAL
    if packing.estado != nuevo:
        packing.estado = nuevo
        Packing.objects.filter(pk=packing.pk).update(estado=nuevo)


class DespachoService:
    @classmethod
    def _despachado_map(cls, packing, packing_detalle_ids=None):
        qs = DespachoDetalle.objects.filter(despacho__packing=packing, despacho__estado=Despacho.Estado.ACTIVO)
        if packing_detalle_ids is not None:
            qs = qs.filter(packing_detalle_id__in=packing_detalle_ids)

        map_ids = defaultdict(lambda: False)
        for row in qs.values_list("packing_detalle_id", flat=True):
            map_ids[row] = True
        return map_ids

    @classmethod
    def packings_candidatos(cls, user):
        """Packings que ``user`` puede despachar, el más reciente primero. Única definición
        (EC-987): la lista y el ``?packing=`` del onboarding, y ``packings/selector/``.

        Empresa activa y sus sucursales, no cancelados, con el pedido sin retener y con
        algún renglón vivo fuera de todo despacho activo: cancelar un despacho libera los
        suyos. Sin renglones vivos, o con el pedido cancelado o dado de baja, no se ofrece
        (#1538): el alta lo rechazaría.
        """
        vivos = PackingDetalle.objects.exclude(estado="CANCELADO")
        despachado = DespachoDetalle.objects.filter(
            packing_detalle=OuterRef("pk"), despacho__estado=Despacho.Estado.ACTIVO
        )
        pendientes = vivos.filter(~Exists(despachado), packing=OuterRef("pk"))
        return (
            documentos_wms_visibles(Packing.objects.all(), user)
            .exclude(estado="CANCELADO")
            # Pedido retenido por mesa de control: no se ofrece (el alta lo rechazaría).
            .exclude(pedido__retenido=True)
            .exclude(pedido__estatus=Pedido.ESTATUS_CANCELADO)
            .exclude(pedido__activo=False)
            .filter(Exists(pendientes))
            .select_related(
                "pedido",
                "pedido__cliente",
                "sucursal",
                "picking",
                "picking__almacen",
                # ``almacen_actual`` sin consultas por fila (#1287).
                "picking__almacen_destino",
                "picking__transferencia",
                "operador",
            )
            .order_by("-created_at", "-id")
        )

    @staticmethod
    def fila_candidato(packing):
        """Fila de ``packings`` del onboarding y de ``packings/selector/``."""
        return {
            "id": packing.id,
            "folio": packing.folio,
            "pedido": packing.pedido_id,
            "pedido_folio": getattr(packing.pedido, "folio", None),
            "cliente_nombre": nombre_cliente_pedido(packing.pedido)
            if getattr(packing, "pedido_id", None)
            else None,
            "sucursal": packing.sucursal_id,
            "sucursal_nombre": getattr(packing.sucursal, "nombre", None),
            "picking": packing.picking_id,
            "picking_folio": getattr(packing.picking, "folio", None),
            "almacen": getattr(packing.picking, "almacen_id", None),
            "almacen_nombre": getattr(getattr(packing.picking, "almacen", None), "nombre", None),
            **_almacen_actual(packing.picking),
            "estado": packing.estado,
        }

    @classmethod
    def onboarding_payload(cls, user, packing_id=None, vista_detalle=False):
        """``vista_detalle`` (``?vista=detalle``, EC-987) con ``packing_id``: sin la lista
        ``packings``. ``choferes`` se queda. Sin packing no cambia nada."""
        packing_id = parse_pk_estricto(packing_id, "packing")
        solo_detalle = vista_detalle and packing_id is not None
        payload = {
            **({} if solo_detalle else {"packings": []}),
            "envios": [],
            "packing": None,
            "despacho_detalle": [],
            "embarque": None,
            "choferes": [],
        }
        empresa = getattr(user, "empresa", None)
        if empresa is None:
            return payload

        packings_qs = cls.packings_candidatos(user)
        if not solo_detalle:
            payload["packings"] = [cls.fila_candidato(packing) for packing in packings_qs[:50]]
        # Choferes locales (``Empleado.es_chofer``) para envíos ``LOCAL``.
        payload["choferes"] = [
            {"id": e.id, "nombre": " ".join(x for x in (e.nombre, e.apellido_paterno, e.apellido_materno) if x)}
            for e in Empleado.objects.filter(empresa=empresa, es_chofer=True, activo=True)
            .only("id", "nombre", "apellido_paterno", "apellido_materno").order_by("nombre", "apellido_paterno")
        ]

        if packing_id is None:
            return payload

        packing = (
            packings_qs.filter(pk=packing_id)
            .prefetch_related(
                "packing_detalle",
                "packing_detalle__caja",
                "packing_detalle__picking_detalle",
                "packing_detalle__picking_detalle__producto",
                "packing_detalle__picking_detalle__producto_variante",
                "packing_detalle__picking_detalle__pedido_detalle_talla",
                "packing_detalle__picking_detalle__pedido_detalle_talla__variante",
                "packing_detalle__picking_detalle__pedido_detalle_talla__variante__talla",
                "packing_detalle__picking_detalle__pedido_detalle_talla__variante__color",
                "packing_detalle__picking_detalle__variante_produccion__talla",
                "packing_detalle__picking_detalle__variante_produccion__color",
                "packing_detalle__picking_detalle__ubicacion",
                "packing_detalle__picking_detalle__ubicacion__almacen",
            )
            .first()
        )
        if packing is None:
            raise error_de_parametro("packing", "Packing no encontrado o sin acceso.")

        envios_qs = (
            Envio.objects.filter(
                empresa=empresa,
                pedido_id=packing.pedido_id,
                sucursal_id=packing.sucursal_id,
            )
            .select_related("transportista")
            .order_by("-id")
        )
        payload["envios"] = [
            {
                "id": envio.id,
                "pedido": envio.pedido_id,
                "transportista": envio.transportista_id,
                "transportista_nombre": getattr(envio.transportista, "nombre", None),
            }
            for envio in envios_qs[:50]
        ]

        payload["packing"] = {
            "id": packing.id,
            "folio": packing.folio,
            "pedido": packing.pedido_id,
            "pedido_folio": getattr(packing.pedido, "folio", None),
            "cliente": getattr(packing.pedido, "cliente_id", None),
            "cliente_nombre": nombre_cliente_pedido(packing.pedido)
            if getattr(packing, "pedido_id", None)
            else None,
            "sucursal": packing.sucursal_id,
            "sucursal_nombre": getattr(packing.sucursal, "nombre", None),
            "picking": packing.picking_id,
            "picking_folio": getattr(packing.picking, "folio", None),
            "almacen": getattr(packing.picking, "almacen_id", None),
            "almacen_nombre": getattr(getattr(packing.picking, "almacen", None), "nombre", None),
            **_almacen_actual(packing.picking),
            "estado": packing.estado,
        }

        # Las líneas canceladas no se ofrecen para despachar (EC-574).
        # En memoria: ``exclude``/``order_by`` sobre el prefetch lo descartaban (N+1).
        rows = sorted((r for r in packing.packing_detalle.all() if r.estado != "CANCELADO"), key=lambda r: r.id)
        already_dispatched = cls._despachado_map(
            packing, packing_detalle_ids=[row.id for row in rows]
        )
        # Lo empacado siempre se puede despachar; ``embarque`` solo avisa si el
        # pedido no admite embarque parcial y aún falta por empacar.
        embarque = cls._resumen_embarque(packing.pedido)
        payload["embarque"] = embarque
        def _vp(row):
            return getattr(row.picking_detalle, "variante_produccion", None)

        def _variante(row):
            pdt = getattr(row.picking_detalle, "pedido_detalle_talla", None)
            if pdt is not None and pdt.variante_id:
                return pdt.variante
            return _vp(row)

        payload["despacho_detalle"] = [
            {
                "packing_detalle": row.id,
                "picking_detalle": row.picking_detalle_id,
                "pedido_detalle": getattr(row.picking_detalle, "pedido_detalle_id", None),
                "pedido_detalle_talla": getattr(row.picking_detalle, "pedido_detalle_talla_id", None),
                "producto": getattr(row.picking_detalle, "producto_id", None),
                # #1544: misma regla que el onboarding de packing; una muestra toma
                # nombre, SKU, talla y color de su ``variante_produccion``.
                "producto_nombre": getattr(getattr(row.picking_detalle, "producto", None), "nombre", None)
                or getattr(_vp(row), "nombre", None),
                "producto_variante": getattr(row.picking_detalle, "producto_variante_id", None),
                "producto_variante_nombre": getattr(
                    getattr(row.picking_detalle, "producto_variante", None),
                    "nombre",
                    None,
                ),
                "sku_muestra": getattr(_vp(row), "sku", None),
                # Mismos nombres que el onboarding de packing (#1275).
                "producto_variante_sku": getattr(getattr(row.picking_detalle, "producto_variante", None), "sku", None),
                "producto_codigo": getattr(getattr(row.picking_detalle, "producto", None), "codigo", None),
                "producto_cod_proscai": getattr(getattr(row.picking_detalle, "producto", None), "cod_proscai", None),
                "talla": getattr(_variante(row), "talla_id", None),
                "talla_nombre": getattr(getattr(_variante(row), "talla", None), "nombre", None),
                "color": getattr(_variante(row), "color_id", None),
                "color_nombre": getattr(getattr(_variante(row), "color", None), "nombre", None),
                "ubicacion": getattr(row.picking_detalle, "ubicacion_id", None),
                "ubicacion_nombre": str(row.picking_detalle.ubicacion)
                if getattr(row.picking_detalle, "ubicacion_id", None)
                else None,
                "caja": row.caja_id,
                "caja_numero": getattr(getattr(row, "caja", None), "numero", None),
                "cantidad_empacada": str(row.cantidad_empacada),
                "estado": row.estado,
                "ya_despachado": bool(already_dispatched[row.id]),
                "disponible_para_despacho": not bool(already_dispatched[row.id]),
            }
            for row in rows
        ]
        return payload

    @classmethod
    def _validate_context(cls, packing, envio, user):
        empresa = getattr(user, "empresa", None)
        if empresa is None:
            raise ValidationError("El usuario no tiene una empresa asignada.")
        if packing.empresa_id != empresa.pk:
            raise ValidationError("El packing no pertenece a la empresa del usuario.")
        if packing.estado == "CANCELADO":
            raise ValidationError("No se puede despachar un packing cancelado.")

        es_staff = getattr(user, "is_superuser", False) or getattr(
            user, "is_admin_empresa", False
        )
        if not es_staff:
            sucursales_permitidas = user.sucursales_permitidas()
            if packing.sucursal_id not in sucursales_permitidas:
                raise ValidationError(
                    "No tiene acceso a la sucursal del packing para generar el despacho."
                )

        if envio is None:
            return

        if envio.empresa_id != empresa.pk:
            raise ValidationError("El envío no pertenece a la empresa del usuario.")
        if packing.pedido_id != envio.pedido_id:
            raise ValidationError("El envío no corresponde al pedido del packing.")
        if packing.sucursal_id != envio.sucursal_id:
            raise ValidationError("El envío no corresponde a la sucursal del packing.")

    @classmethod
    def _resumen_embarque(cls, pedido):
        """Piezas del pedido contra lo empacado vivo, con el criterio de la regla
        O1 (EC-574 / WM-02): cuentan packings y líneas vivos de líneas de picking
        no canceladas, y las muestras (con su propio flujo) quedan fuera de ambos
        lados.

        Es informativo: lo ya empacado siempre se despacha. Sin
        ``embarque_parcial`` y con piezas por empacar, ``motivo`` lleva el aviso;
        ``despachable`` queda en ``True`` por compatibilidad con el front."""
        total = Decimal(
            PedidoDetalleTalla.objects.filter(pedido_detalle__pedido_id=pedido.pk)
            .filter(TALLAS_DE_LINEA_NO_MUESTRA_Q)
            .aggregate(total=Sum("cantidad"))["total"]
            or 0
        )
        empacado = (
            PackingDetalle.objects.filter(packing__pedido_id=pedido.pk)
            .exclude(packing__estado="CANCELADO")
            .exclude(estado="CANCELADO")
            .exclude(picking_detalle__estado=PickingDetalle.EstadoLinea.CANCELADA)
            .filter(PACKING_DETALLE_NO_MUESTRA_Q)
            .aggregate(total=Sum("cantidad_empacada"))["total"]
            or Decimal("0")
        )
        faltan = max(total - empacado, Decimal("0"))
        aviso = not pedido.embarque_parcial and faltan > 0
        return {
            "embarque_parcial": bool(pedido.embarque_parcial),
            "total_piezas_pedido": _piezas(total),
            "piezas_empacadas": _piezas(empacado),
            "piezas_por_empacar": _piezas(faltan),
            "despachable": True,
            "motivo": (
                "Aviso: el pedido no admite embarque parcial y faltan "
                f"{_piezas(faltan)} piezas por empacar de las {_piezas(total)} del pedido."
            )
            if aviso
            else None,
        }

    @classmethod
    def _resolve_requested_rows(cls, packing, requested_rows):
        if not requested_rows:
            raise ValidationError(
                {"despacho_detalle": "Debe enviar al menos una línea para despachar."}
            )

        packing_rows = {
            row.id: row for row in packing.packing_detalle.all().order_by("id")
        }
        cancelados = {row_id for row_id, row in packing_rows.items() if row.estado == "CANCELADO"}
        requested_ids = []
        for row in requested_rows:
            packing_detalle_id = row.get("packing_detalle")
            if not packing_detalle_id:
                raise ValidationError(
                    {
                        "despacho_detalle": (
                            "Cada línea debe incluir packing_detalle."
                        )
                    }
                )
            requested_ids.append(int(packing_detalle_id))

        # Hotfix go-live (2A): un renglón repetido creaba dos ``DespachoDetalle`` y su
        # SALIDA descontaba dos veces. Se rechaza antes de escribir nada.
        repetidos = sorted({i for i in requested_ids if requested_ids.count(i) > 1})
        if repetidos:
            logger.warning(
                "Despacho rechazado: packing_detalle repetidos %s en el packing %s.", repetidos, packing.pk,
            )
            raise ValidationError({"despacho_detalle": MENSAJE_RENGLONES_REPETIDOS})

        invalid_ids = set(requested_ids) - set(packing_rows.keys())
        if invalid_ids:
            raise ValidationError(
                {
                    "despacho_detalle": (
                        "Los siguientes packing_detalle no pertenecen al packing "
                        f"seleccionado: {sorted(invalid_ids)}"
                    )
                }
            )

        cancelados_pedidos = cancelados.intersection(requested_ids)
        if cancelados_pedidos:
            raise ValidationError(
                {
                    "despacho_detalle": (
                        "Los siguientes packing_detalle están cancelados y no se "
                        f"pueden despachar: {sorted(cancelados_pedidos)}"
                    )
                }
            )

        already_dispatched = cls._despachado_map(packing, packing_detalle_ids=requested_ids)
        for packing_detalle_id in requested_ids:
            if already_dispatched[packing_detalle_id]:
                raise ValidationError(
                    {
                        "despacho_detalle": (
                            f"El packing_detalle {packing_detalle_id} ya fue despachado."
                        )
                    }
                )

        return [packing_rows[row_id] for row_id in requested_ids]

    @staticmethod
    @transaction.atomic
    def handle_store(data, user):
        packing_input = data.pop("packing")
        envio_input = data.pop("envio", None)
        despacho_detalle = data.pop("despacho_detalle")
        guia = (data.pop("guia", "") or "").strip()
        tipo_envio = data.pop("tipo_envio", None)
        paqueteria = data.pop("paqueteria", "") or ""
        paqueteria_otra = data.pop("paqueteria_otra", "") or ""
        guias = data.pop("guias", None) or []
        chofer = data.pop("chofer", None)

        # Tenencia antes de bloquear nada; después, el orden de bloqueo común a
        # packing y despacho (EC-574): Pedido -> Picking -> líneas de picking ->
        # Packing -> Envio (el despacho no toca el picking), siempre
        # ``of=("self",)`` para no bloquear de paso empresa ni sucursal.
        DespachoService._validate_context(packing_input, envio_input, user)
        bloquear_pedido_vivo(packing_input.pedido_id)
        packing = (
            Packing.objects.select_for_update(of=("self",))
            .select_related("empresa", "sucursal", "pedido", "picking", "picking__almacen",
                            "picking__almacen_destino", "picking__transferencia")
            .get(pk=packing_input.pk)
        )
        envio = None
        if envio_input is not None:
            envio = (
                Envio.objects.select_for_update(of=("self",))
                .select_related("transportista")
                .get(pk=envio_input.pk)
            )

        DespachoService._validate_context(packing, envio, user)
        resolved_rows = DespachoService._resolve_requested_rows(packing, despacho_detalle)
        if guias:
            # Una guía por cada caja del embarque: ni de más ni de menos.
            cajas = {r.caja_id for r in resolved_rows if r.caja_id}
            pedidas = {g["caja"] for g in guias}
            if pedidas != cajas:
                raise ValidationError({"guias": (
                    "Captura una guía por cada caja del embarque "
                    f"({len(cajas)} caja{'s' if len(cajas) != 1 else ''}); "
                    f"llegaron {len(pedidas)}" + (" con cajas que no son del embarque." if pedidas - cajas else ".")
                )})
            if not guia:
                guia = guias[0]["guia"]  # la columna ``guia`` del listado y la búsqueda

        despacho = Despacho.objects.create(
            packing=packing,
            envio=envio,
            guia=guia,
            tipo_envio=tipo_envio,
            paqueteria=paqueteria,
            paqueteria_otra=paqueteria_otra,
            chofer=chofer,
            usuario=user,
        )
        DespachoDetalle.objects.bulk_create(
            [
                DespachoDetalle(
                    despacho=despacho,
                    packing_detalle=row,
                )
                for row in resolved_rows
            ]
        )
        if guias:
            DespachoGuia.objects.bulk_create(
                [DespachoGuia(despacho=despacho, caja_id=g["caja"], guia=g["guia"]) for g in guias]
            )
        DespachoService._registrar_salida(despacho, packing, resolved_rows, user)
        actualizar_estado_envio(packing)
        return despacho

    @staticmethod
    def _registrar_salida(despacho, packing, rows, user):
        """Las prendas despachadas salen del inventario (del almacén donde están
        hoy: EMBARQUE, donde se empacó): una SALIDA ligada al pedido, al costo promedio.
        Sin esto seguían contando como existencia después de irse."""
        almacen = packing.picking.almacen_actual
        saldo = SaldoExistenciaAlmacen(almacen, lock=True)
        detalles = []
        picking_dets = {
            d.pk: d for d in PickingDetalle.objects.filter(pk__in=[r.picking_detalle_id for r in rows])
            .select_related("producto")
        }
        # Las filas de existencia de todas las claves que salen, en una consulta (y
        # un bloqueo en orden de pk) en vez de una por clave; mismas claves que
        # recorre el ciclo de abajo (los renglones sin piezas no bloquean nada).
        saldo.precargar([
            (pd.producto_id, pd.producto_variante_id, pd.variante_produccion_id)
            for pd in (picking_dets.get(r.picking_detalle_id) for r in rows
                       if Decimal(str(r.cantidad_empacada or 0)) > 0)
            if pd is not None
        ])
        for row in rows:
            pd = picking_dets[row.picking_detalle_id]
            cantidad = Decimal(str(row.cantidad_empacada or 0))
            if cantidad <= 0:
                continue
            antes = saldo.disponible(pd.producto_id, pd.producto_variante_id, pd.variante_produccion_id)
            _, faltante = saldo.consumir(pd.producto_id, pd.producto_variante_id, cantidad, pd.variante_produccion_id)
            if faltante:
                nombre = pd.producto.nombre if pd.producto_id else f"renglón {pd.pk}"
                raise ValidationError({"despacho_detalle": (
                    f"No hay existencia en {almacen.nombre} para despachar {nombre}: faltan {_piezas(faltante)}.")})
            detalles.append(MovimientoInventarioDetalle(
                producto_id=pd.producto_id, producto_variante_id=pd.producto_variante_id,
                variante_produccion_id=pd.variante_produccion_id, almacen=almacen,
                cantidad=cantidad, costo_unitario=Decimal("0"),
                cantidad_antes=antes, cantidad_despues=antes - cantidad,  # existencia del almacén
            ))
        if not detalles:
            return
        # Un UPDATE para todas las filas (lo que hacía ``save(update_fields=["cantidad"])``
        # fila por fila; ``Existencia`` no tiene señales).
        consumidas = []
        for existencia, saldo_final in saldo.filas_consumidas():
            existencia.cantidad = saldo_final
            existencia.stock = stock_espejo(saldo_final)  # hotfix go-live: el espejo también
            consumidas.append(existencia)
        if consumidas:
            Existencia.objects.bulk_update(consumidas, ["cantidad", "stock"])
        mov = MovimientoInventario.objects.create(
            empresa_id=packing.empresa_id, sucursal_id=packing.sucursal_id, pedido_id=packing.pedido_id,
            despacho=despacho,  # salida de WMS, no manual (#1250)
            tipo_movimiento=TipoMovimiento.SALIDA, usuario=user,
            observaciones=f"Despacho {despacho.pk} del pedido {packing.pedido.folio or packing.pedido_id}"[:150],
        )
        for d in detalles:
            d.movimiento_inventario = mov
        MovimientoInventarioDetalle.objects.bulk_create(detalles)
        costeo.costear(packing.empresa_id, [(d, -d.cantidad, None) for d in detalles], costeo.Origen.PEDIDO)

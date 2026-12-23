from collections import defaultdict
from decimal import Decimal

from django.core.exceptions import EmptyResultSet
from django.db import transaction
from django.db.models import F, Q, Sum
from django.db.models.expressions import RawSQL
from rest_framework.exceptions import ValidationError
from nucleo.kpis import error_de_parametro

from ventas.api.selector_pedidos import nombre_cliente_pedido
from ventas.services.retencion_service import bloquear_pedido_vivo
from ventas.models import Pedido
from wms.utils.decimales import MENSAJE_PIEZAS_ENTERAS, es_pieza_entera, normalizar_decimal
from wms.utils.folios import generate_folio
from nucleo.scope import empresa_ids_lectura
from wms.models import Packing, PackingCaja, PackingDetalle, Picking, PickingDetalle, Transferencia
from wms.scope import documentos_wms_visibles
from wms.services.picking_pipeline.catalogs import ALMACEN_POR_DESTINO
from wms.services.picking_pipeline.context import parse_pk_estricto


# Solo se empaca (y por tanto se despacha) lo que está en EMBARQUE.
ALMACEN_EMBARQUE = ALMACEN_POR_DESTINO["EMBARQUE"]


CM3_POR_M3 = Decimal("1000000")


def volumen_total_m3(cajas):
    """Σ del ``volumen`` (cm³) de las cajas con medidas, en m³ con 6 decimales (#1499)."""
    total_cm3 = sum((c.volumen or Decimal("0") for c in cajas), Decimal("0"))
    return (total_cm3 / CM3_POR_M3).quantize(Decimal("0.000001"))


def _almacen_actual(picking):
    """``almacen_actual``/``almacen_actual_nombre``: dónde están hoy las prendas del
    picking (``Picking.almacen_actual``), de donde sale el packing y el despacho (#1287).
    Sin consultas si se cargó ``almacen``, ``almacen_destino`` y ``transferencia``."""
    actual = picking.almacen_actual if picking is not None else None
    return {"almacen_actual": getattr(actual, "pk", None), "almacen_actual_nombre": getattr(actual, "nombre", None)}


def movido_a_destino_q():
    """Pickings que ya están en su ``almacen_destino`` (misma regla que ``Picking.almacen_actual``)."""
    return Q(transferencia__isnull=False, almacen_destino__isnull=False,
             transferencia__status=Transferencia.TransferenciaStatus.COMPLETADA)


def en_embarque_q():
    """Pickings cuyas prendas están hoy en EMBARQUE (misma regla que ``Picking.almacen_actual``)."""
    movido = movido_a_destino_q()
    return (movido & Q(almacen_destino__nombre__iexact=ALMACEN_EMBARQUE)) | (
        ~movido & Q(almacen__nombre__iexact=ALMACEN_EMBARQUE))


class PackingService:
    _normalize_quantity = staticmethod(normalizar_decimal)

    @classmethod
    def _packing_scope_queryset(cls, picking):
        return PackingDetalle.objects.filter(packing__picking=picking).exclude(
            packing__estado="CANCELADO"
        ).exclude(estado="CANCELADO")

    @classmethod
    def _historical_packed_map(cls, picking, picking_detalle_ids=None):
        qs = cls._packing_scope_queryset(picking)
        if picking_detalle_ids is not None:
            qs = qs.filter(picking_detalle_id__in=picking_detalle_ids)

        packed_map = defaultdict(lambda: Decimal("0"))
        for row in qs.values("picking_detalle_id").annotate(
            total_empacado=Sum("cantidad_empacada")
        ):
            packed_map[row["picking_detalle_id"]] = cls._normalize_quantity(
                row["total_empacado"]
            )
        return packed_map

    @staticmethod
    def _ids_por_empacar(empresa_ids, ids=None):
        """Subconsulta con los ids de los pickings de ``empresa_ids`` (de ``ids``, si se
        mandan) que tienen algo por empacar: lo empacado no cubre lo surtido, que es el
        tope que valida el alta. Se comparan los totales del picking, no cada renglón, sin
        contar nada cancelado. Sin renglones vivos o con surtido 0 no sale (#1538).

        Cada SUM se agrupa una sola vez y se unen los dos totales, nunca los renglones:
        ese join repetiría cada renglón surtido por cada uno empacado e inflaría las
        sumas. El ORM arma las dos sumas, pero no puede unirlas; por eso esa parte es SQL.

        Regresa los que sí entran y no los excluidos: un ``NOT IN`` deja de usar hash
        cuando no cabe en ``work_mem`` y recorre la subconsulta por cada fila, y una SUM
        correlacionada por picking activa JIT (EC-987: con 12,000 cerrados, de 2 s a 0.3 s).
        """
        surtido = PickingDetalle.objects.filter(picking__empresa_id__in=empresa_ids).exclude(
            estado=PickingDetalle.EstadoLinea.CANCELADA
        )
        empacado = (
            PackingDetalle.objects.filter(picking_detalle__picking__empresa_id__in=empresa_ids)
            .exclude(picking_detalle__estado=PickingDetalle.EstadoLinea.CANCELADA)
            .exclude(estado="CANCELADO")
            .exclude(packing__estado="CANCELADO")
        )
        if ids is not None:
            surtido = surtido.filter(picking_id__in=ids)
            empacado = empacado.filter(picking_detalle__picking_id__in=ids)
        sql_surtido, params_surtido = (
            surtido.order_by().values(ref=F("picking_id")).annotate(total=Sum("cantidad_surtida"))
            .query.sql_with_params()
        )
        sql_empacado, params_empacado = (
            empacado.order_by().values(ref=F("picking_detalle__picking_id")).annotate(total=Sum("cantidad_empacada"))
            .query.sql_with_params()
        )
        # #1538: sin renglones vivos o con surtido 0 no hay nada que empacar (el JOIN lo deja fuera).
        return RawSQL(
            f'SELECT p.id FROM "{Picking._meta.db_table}" p '
            f"JOIN ({sql_surtido}) s ON s.ref = p.id "
            f"LEFT JOIN ({sql_empacado}) e ON e.ref = p.id "
            "WHERE p.empresa_id = ANY(%s) "
            "AND COALESCE(e.total, 0) < s.total",
            (*params_surtido, *params_empacado, list(empresa_ids)),
        )

    @classmethod
    def pickings_candidatos(cls, user, ids=None):
        """Pickings que ``user`` puede empacar, el más reciente primero. Única definición
        (EC-987): la lista y el ``?picking=`` del onboarding, y ``pickings/selector/``.

        Empresa activa y sus sucursales, no cancelados, con el pedido sin retener, en
        EMBARQUE y con algo por empacar (``_ids_por_empacar``). ``ids`` acota a esos
        pickings, sin saltar ninguna regla, y evita sumar el resto del historial.
        """
        try:
            por_empacar = cls._ids_por_empacar(empresa_ids_lectura(user), ids)
        except EmptyResultSet:  # sin empresa activa
            return Picking.objects.none()
        candidatos = documentos_wms_visibles(Picking.objects.all(), user)
        if ids is not None:
            candidatos = candidatos.filter(pk__in=ids)
        return (
            candidatos.filter(pk__in=por_empacar)
            .exclude(estado=Picking.Estado.CANCELADO)
            # Pedido retenido por mesa de control: no se ofrece (el alta lo rechazaría).
            .exclude(pedido__retenido=True)
            # #1538: cancelado o dado de baja, igual que ``bloquear_pedido_vivo``.
            .exclude(pedido__estatus=Pedido.ESTATUS_CANCELADO)
            .exclude(pedido__activo=False)
            .filter(en_embarque_q())
            .select_related(
                "pedido",
                "pedido__cliente",
                "sucursal",
                "operador",
                "almacen",
                # ``almacen_actual`` sin consultas por fila (#1287).
                "almacen_destino",
                "transferencia",
            )
            .order_by("-created_at", "-id")
        )

    @staticmethod
    def fila_candidato(picking):
        """Fila de ``pickings`` del onboarding y de ``pickings/selector/``."""
        return {
            "id": picking.id,
            "folio": picking.folio,
            "pedido": picking.pedido_id,
            "pedido_folio": getattr(picking.pedido, "folio", None),
            "cliente_nombre": nombre_cliente_pedido(picking.pedido)
            if getattr(picking, "pedido_id", None)
            else None,
            "sucursal": picking.sucursal_id,
            "sucursal_nombre": getattr(picking.sucursal, "nombre", None),
            "operador": picking.operador_id,
            "operador_nombre": picking.operador.get_full_name().strip()
            or picking.operador.email,
            "almacen": picking.almacen_id,
            "almacen_nombre": getattr(picking.almacen, "nombre", None),
            **_almacen_actual(picking),
            "estado": picking.estado,
        }

    @classmethod
    def onboarding_payload(cls, user, picking_id=None, vista_detalle=False):
        """``vista_detalle`` (``?vista=detalle``, EC-987) con ``picking_id``: sin la lista
        ``pickings``. Sin picking no cambia nada."""
        picking_id = parse_pk_estricto(picking_id, "picking")
        solo_detalle = vista_detalle and picking_id is not None
        payload = {
            **({} if solo_detalle else {"pickings": []}),
            "picking": None,
            "packing_detalle": [],
        }
        if getattr(user, "empresa", None) is None:
            return payload

        if not solo_detalle:
            payload["pickings"] = [cls.fila_candidato(picking) for picking in cls.pickings_candidatos(user)[:50]]

        if picking_id is None:
            return payload

        picking = (
            cls.pickings_candidatos(user, ids=[picking_id])
            .prefetch_related(
                "picking_detalle",
                "picking_detalle__producto",
                "picking_detalle__producto_variante",
                "picking_detalle__pedido_detalle_talla",
                "picking_detalle__pedido_detalle_talla__variante",
                "picking_detalle__pedido_detalle_talla__variante__talla",
                "picking_detalle__pedido_detalle_talla__variante__color",
                "picking_detalle__variante_produccion__talla",
                "picking_detalle__variante_produccion__color",
                "picking_detalle__ubicacion",
                "picking_detalle__ubicacion__almacen",
            )
            .first()
        )
        if picking is None:
            raise error_de_parametro("picking", "Picking no encontrado o sin acceso.")

        detalle_rows = [
            row
            # Orden en memoria: ``.order_by()`` sobre el prefetch lo descartaba y
            # cada renglón volvía a consultar producto, variante, talla y color.
            for row in sorted(picking.picking_detalle.all(), key=lambda r: r.id)
            if row.estado != PickingDetalle.EstadoLinea.CANCELADA
        ]
        packed_map = cls._historical_packed_map(
            picking,
            picking_detalle_ids=[row.id for row in detalle_rows],
        )

        payload["picking"] = {
            "id": picking.id,
            "folio": picking.folio,
            "pedido": picking.pedido_id,
            "pedido_folio": getattr(picking.pedido, "folio", None),
            "cliente": getattr(picking.pedido, "cliente_id", None),
            "cliente_nombre": nombre_cliente_pedido(picking.pedido)
            if getattr(picking, "pedido_id", None)
            else None,
            "sucursal": picking.sucursal_id,
            "sucursal_nombre": getattr(picking.sucursal, "nombre", None),
            "operador": picking.operador_id,
            "operador_nombre": picking.operador.get_full_name().strip()
            or picking.operador.email,
            "almacen": picking.almacen_id,
            "almacen_nombre": getattr(picking.almacen, "nombre", None),
            **_almacen_actual(picking),
            "estado": picking.estado,
        }
        def _variante(row):
            # Talla/color de la variante de catálogo o, en una muestra, de su SKU de muestra.
            if row.pedido_detalle_talla_id and row.pedido_detalle_talla.variante_id:
                return row.pedido_detalle_talla.variante
            return row.variante_produccion

        payload["packing_detalle"] = [
            {
                "picking_detalle": row.id,
                "pedido_detalle": row.pedido_detalle_id,
                "pedido_detalle_talla": row.pedido_detalle_talla_id,
                "producto": row.producto_id,
                "producto_nombre": getattr(row.producto, "nombre", None)
                or getattr(row.variante_produccion, "nombre", None),
                "producto_variante": row.producto_variante_id,
                "producto_variante_nombre": getattr(
                    row.producto_variante, "nombre", None
                ),
                "sku_muestra": getattr(row.variante_produccion, "sku", None),
                # Mismos nombres que los renglones de OC/recepción (ya prefetcheados).
                "producto_variante_sku": getattr(row.producto_variante, "sku", None),
                "producto_codigo": getattr(row.producto, "codigo", None),
                "producto_cod_proscai": getattr(row.producto, "cod_proscai", None),
                "talla": getattr(_variante(row), "talla_id", None),
                "talla_nombre": getattr(getattr(_variante(row), "talla", None), "nombre", None),
                "color": getattr(_variante(row), "color_id", None),
                "color_nombre": getattr(getattr(_variante(row), "color", None), "nombre", None),
                "ubicacion": row.ubicacion_id,
                "ubicacion_nombre": str(row.ubicacion) if row.ubicacion_id else None,
                "cantidad_solicitada": str(
                    cls._normalize_quantity(row.cantidad_solicitada)
                ),
                "cantidad_asignada": str(
                    cls._normalize_quantity(row.cantidad_asignada)
                ),
                "cantidad_surtida": str(cls._normalize_quantity(row.cantidad_surtida)),
                "cantidad_ya_empacada": str(packed_map[row.id]),
                "cantidad_pendiente_empacar": str(
                    max(
                        cls._normalize_quantity(row.cantidad_surtida)
                        - packed_map[row.id],
                        Decimal("0"),
                    )
                ),
                "estado": row.estado,
            }
            for row in detalle_rows
        ]
        return payload

    @classmethod
    def _validate_context(cls, picking, user):
        empresa = getattr(user, "empresa", None)
        if empresa is None:
            raise ValidationError("El usuario no tiene una empresa asignada.")
        if picking.empresa_id != empresa.pk:
            raise ValidationError("El picking no pertenece a la empresa del usuario.")
        if picking.estado == Picking.Estado.CANCELADO:
            raise ValidationError("No se puede empacar un picking cancelado.")

        es_staff = getattr(user, "is_superuser", False) or getattr(
            user, "is_admin_empresa", False
        )
        if not es_staff:
            sucursales_permitidas = user.sucursales_permitidas()
            if picking.sucursal_id not in sucursales_permitidas:
                raise ValidationError(
                    "No tiene acceso a la sucursal del picking para generar el packing."
                )

    @classmethod
    def lineas_fraccionarias_completas(cls, picking, pares):
        """#1830: ids de ``picking_detalle`` cuya fracción se acepta al empacar.

        El embarque va en piezas enteras (#1814), pero un surtido anterior puede dejar un
        pendiente de empacar fraccionario (2.5) que así no se completaba nunca. Solo pasa
        la línea con pendiente fraccionario (lo surtido menos lo empacado vivo) cuyos
        renglones, ``pares`` de ``(picking_detalle, cantidad)`` en todas las cajas, suman
        exactamente ese pendiente: la línea se empaca completa. Sin fracciones en
        ``pares``, ninguna consulta; con ellas, dos, sin importar cuántas líneas.
        """
        fraccionarias = {pd for pd, cantidad in pares if pd and not es_pieza_entera(cantidad)}
        if not fraccionarias:
            return set()
        suma = defaultdict(lambda: Decimal("0"))
        for pd, cantidad in pares:
            if pd:
                suma[int(pd)] += cls._normalize_quantity(cantidad)
        surtido = dict(
            PickingDetalle.objects.filter(picking=picking, pk__in=[int(pd) for pd in fraccionarias])
            .exclude(estado=PickingDetalle.EstadoLinea.CANCELADA)
            .values_list("pk", "cantidad_surtida")
        )
        empacado = cls._historical_packed_map(picking, picking_detalle_ids=list(surtido))
        completas = set()
        for pd, cantidad_surtida in surtido.items():
            pendiente = cls._normalize_quantity(cantidad_surtida) - empacado[pd]
            if not es_pieza_entera(pendiente) and suma[pd] == pendiente:
                completas.add(pd)
        return completas

    @classmethod
    def _resolve_requested_rows(cls, picking, requested_rows):
        if not requested_rows:
            raise ValidationError(
                {"packing_detalle": "Debe enviar al menos una línea para empacar."}
            )
        # #1830: la fracción de una línea con pendiente fraccionario que se empaca completa.
        completas = cls.lineas_fraccionarias_completas(
            picking, [(row.get("picking_detalle"), row.get("cantidad_empacada")) for row in requested_rows]
        )

        picking_rows = {
            row.id: row
            for row in picking.picking_detalle.exclude(
                estado=PickingDetalle.EstadoLinea.CANCELADA
            ).order_by("id")
        }
        requested_by_picking_detalle = defaultdict(lambda: Decimal("0"))
        normalized_rows = []
        for row in requested_rows:
            picking_detalle_id = row.get("picking_detalle")
            if not picking_detalle_id:
                raise ValidationError(
                    {
                        "packing_detalle": (
                            "Cada línea debe incluir picking_detalle."
                        )
                    }
                )

            cantidad_empacada = cls._normalize_quantity(row.get("cantidad_empacada"))
            if cantidad_empacada <= 0:
                raise ValidationError(
                    {
                        "packing_detalle": (
                            "Cada línea debe incluir una cantidad_empacada mayor a cero."
                        )
                    }
                )
            if not es_pieza_entera(cantidad_empacada) and int(picking_detalle_id) not in completas:
                # Hotfix go-live: también aquí, no sólo en el serializer (cajas incluidas). El
                # texto limpio: la llave ya dice dónde falló (#1826).
                raise ValidationError({"packing_detalle": MENSAJE_PIEZAS_ENTERAS})

            picking_detalle_id = int(picking_detalle_id)
            requested_by_picking_detalle[picking_detalle_id] += cantidad_empacada
            normalized_rows.append(
                {
                    "picking_detalle_id": picking_detalle_id,
                    "cantidad_empacada": cantidad_empacada,
                    "observaciones": row.get("observaciones"),
                }
            )

        invalid_ids = set(requested_by_picking_detalle.keys()) - set(picking_rows.keys())
        if invalid_ids:
            raise ValidationError(
                {
                    "packing_detalle": (
                        "Los siguientes picking_detalle no pertenecen al picking "
                        f"seleccionado: {sorted(invalid_ids)}"
                    )
                }
            )

        previously_packed_quantities = cls._historical_packed_map(
            picking,
            picking_detalle_ids=list(requested_by_picking_detalle.keys()),
        )
        for picking_detalle_id, cantidad_solicitada in requested_by_picking_detalle.items():
            picking_row = picking_rows[picking_detalle_id]
            # Empacar solo registra lo empacado: el tope es lo surtido menos lo
            # ya empacado en packings vivos.
            cantidad_surtida = cls._normalize_quantity(picking_row.cantidad_surtida)
            cantidad_ya_empacada = previously_packed_quantities[picking_detalle_id]
            cantidad_pendiente = cantidad_surtida - cantidad_ya_empacada

            if cantidad_pendiente <= 0:
                raise ValidationError(
                    {
                        "packing_detalle": (
                            f"El picking_detalle {picking_detalle_id} ya no tiene "
                            "cantidad pendiente por empacar."
                        )
                    }
                )

            if cantidad_solicitada > cantidad_pendiente:
                raise ValidationError(
                    {
                        "packing_detalle": (
                            f"La cantidad empacada para picking_detalle "
                            f"{picking_detalle_id} excede lo pendiente."
                        )
                    }
                )

        return [
            {
                "picking_detalle": picking_rows[row["picking_detalle_id"]],
                "cantidad_empacada": row["cantidad_empacada"],
                "observaciones": row.get("observaciones"),
            }
            for row in normalized_rows
        ]

    @classmethod
    def _validar_cajas_completas(cls, picking, filas):
        """Con cajas, cada ``picking_detalle`` enviado debe empacarse completo:
        la suma en todas las cajas es igual a lo surtido pendiente de empacar."""
        suma = defaultdict(lambda: Decimal("0"))
        for fila in filas:
            suma[int(fila["picking_detalle"])] += cls._normalize_quantity(fila["cantidad_empacada"])
        surtido = dict(
            PickingDetalle.objects.filter(picking=picking, pk__in=list(suma)).values_list("pk", "cantidad_surtida")
        )
        empacado = cls._historical_packed_map(picking, picking_detalle_ids=list(suma))
        errores = []
        for pd_id, total in sorted(suma.items()):
            pendiente = cls._normalize_quantity(surtido[pd_id]) - empacado[pd_id]
            if total != pendiente:
                errores.append(
                    f"picking_detalle {pd_id}: las cajas suman {total} y lo pendiente de empacar es {pendiente}."
                )
        if errores:
            raise ValidationError({"cajas": errores})

    @staticmethod
    @transaction.atomic
    def handle_store(data, user):
        picking_input = data.pop("picking")
        cajas = data.pop("cajas", None) or []
        packing_detalle = data.pop("packing_detalle", None) or []
        if cajas:
            # Formato por cajas: cada renglón de ``contenido`` es un packing_detalle
            # con su caja; los totales del packing salen de las cajas.
            packing_detalle = [
                {
                    "picking_detalle": fila["picking_detalle"],
                    "cantidad_empacada": fila["cantidad"],
                    "caja_numero": caja["numero"],
                }
                for caja in cajas
                for fila in caja["contenido"]
            ]

        # Tenencia antes de bloquear nada; después, el orden de bloqueo común a
        # packing y despacho (EC-574): Pedido -> Picking -> líneas de picking ->
        # Packing -> Envio, siempre ``of=("self",)`` para no bloquear de paso
        # empresa, sucursal ni las demás filas del ``select_related``.
        PackingService._validate_context(picking_input, user)
        bloquear_pedido_vivo(picking_input.pedido_id)
        picking = (
            Picking.objects.select_for_update(of=("self",))
            .select_related("empresa", "sucursal", "pedido", "operador", "almacen", "almacen_destino",
                            "transferencia")
            .get(pk=picking_input.pk)
        )

        PackingService._validate_context(picking, user)
        # Solo se empaca lo que ya llegó a EMBARQUE: antes el picking puede ir y
        # venir entre almacenes (apartados, bordados, etc.) y el despacho saca de donde esté.
        actual = picking.almacen_actual
        if (actual.nombre or "").strip().upper() != ALMACEN_EMBARQUE:
            raise ValidationError({"picking": (
                f"El picking {picking.folio} está en {actual.nombre}; trasládalo a EMBARQUE para empacarlo.")})
        if cajas:
            try:
                resolved_rows = PackingService._resolve_requested_rows(picking, packing_detalle)
            except ValidationError as exc:
                detalle = exc.detail.get("packing_detalle") if isinstance(exc.detail, dict) else None
                raise ValidationError({"cajas": detalle if detalle is not None else exc.detail})
            PackingService._validar_cajas_completas(picking, packing_detalle)
            peso_total = sum((c["peso"] for c in cajas), Decimal("0"))
            cajas_obj = []
            for caja in cajas:
                obj = PackingCaja(
                    numero=caja["numero"],
                    peso=caja["peso"],
                    largo=caja.get("largo"),
                    ancho=caja.get("ancho"),
                    alto=caja.get("alto"),
                    observaciones=caja.get("observaciones") or None,
                )
                obj.volumen = obj.calcular_volumen()
                cajas_obj.append(obj)
            data["numero_cajas"] = len(cajas_obj)
            data["peso_total"] = peso_total
            # #1499: ``volumen_total`` en m³; el de cada caja va en cm³.
            data["volumen_total"] = volumen_total_m3(cajas_obj)
        else:
            resolved_rows = PackingService._resolve_requested_rows(picking, packing_detalle)
            cajas_obj = []

        folio = generate_folio(picking.empresa, picking.sucursal, "Packing", unico_en=Packing)
        packing = Packing.objects.create(
            folio=folio,
            empresa=picking.empresa,
            sucursal=picking.sucursal,
            pedido=picking.pedido,
            picking=picking,
            almacen_empaque=actual,  # dónde se empacó; ya no cambia (#1852)
            operador=picking.operador,
            usuario=user,
            **data,
        )

        for caja in cajas_obj:
            caja.packing = packing
        # bulk_create no pasa por save(): el volumen ya se calculó arriba.
        caja_por_numero = {c.numero: c for c in PackingCaja.objects.bulk_create(cajas_obj)}

        bulk_rows = [
            PackingDetalle(
                packing=packing,
                caja=caja_por_numero.get(requested.get("caja_numero")),
                picking_detalle=item["picking_detalle"],
                cantidad_empacada=item["cantidad_empacada"],
                observaciones=item.get("observaciones", None),
            )
            for item, requested in zip(resolved_rows, packing_detalle)
        ]

        PackingDetalle.objects.bulk_create(bulk_rows)
        return packing

from collections import defaultdict
from decimal import Decimal

from rest_framework.exceptions import ValidationError

from ventas.models import PedidoDetalleTalla
from wms.services.existencia_service import ExistenciaService
from ventas.services.sku_produccion_service import es_muestra
from wms.services.picking_pipeline.pendientes import anotar_sku_muestra, build_snapshots
from wms.utils.decimales import MENSAJE_PIEZAS_ENTERAS, es_pieza_entera, normalizar_decimal


def _agrupar_requested_rows(requested_rows):
    """Descompone el input del POST en maps keyed por ``talla_id``.

    Devuelve:
    - ``quantity_by_talla``: suma de ``cantidad_asignada`` por talla
      (permitimos que el frontend envíe la misma talla en >1 renglón,
      aunque el serializer actual lo impida).
    - ``extras_by_talla``: observaciones. Los flags ``generar_orden_*``
      se aceptan pero se ignoran en este endpoint de ``create``; las OT
      se generan mediante endpoints del módulo Producción.
    """
    quantity_by_talla = defaultdict(lambda: Decimal("0"))
    extras_by_talla = {}

    for row in requested_rows:
        talla_id = row.get("pedido_detalle_talla")
        if not talla_id:
            raise ValidationError(
                {"picking_detalle": "Cada línea debe incluir pedido_detalle_talla."}
            )
        cantidad = normalizar_decimal(row.get("cantidad_asignada"))
        if cantidad <= 0:
            raise ValidationError(
                {
                    "picking_detalle": (
                        "Cada línea debe incluir una cantidad_asignada mayor a cero."
                    )
                }
            )
        if not es_pieza_entera(cantidad):
            # Hotfix go-live: también aquí, no sólo en el serializer. El texto limpio: la
            # llave ya dice dónde falló (#1826).
            raise ValidationError({"picking_detalle": MENSAJE_PIEZAS_ENTERAS})
        key = int(talla_id)
        quantity_by_talla[key] += cantidad
        extras_by_talla.setdefault(
            key,
            {
                "observaciones": row.get("observaciones") or "",
            },
        )
    return quantity_by_talla, extras_by_talla


def _cargar_tallas_del_pedido(pedido, talla_ids):
    tallas = list(
        PedidoDetalleTalla.objects.filter(
            pedido_detalle__pedido=pedido,
            pk__in=list(talla_ids),
        )
        .select_related(
            "talla",
            "pedido_detalle__producto",
            "pedido_detalle__color",  # color de los renglones de muestra en OB/OR/OCM
            "variante",
            "variante__talla",
            "variante__color",
        )
        .order_by("pedido_detalle_id", "id")
    )
    if len(tallas) != len(talla_ids):
        raise ValidationError(
            {"picking_detalle": "Una o más líneas no pertenecen al pedido indicado."}
        )
    # Una muestra se surte por su SKU de muestra: sin él no tiene stock que mover.
    anotar_sku_muestra(tallas)
    sin_sku = [t.pk for t in tallas if es_muestra(t.pedido_detalle) and t.sku_muestra_obj is None]
    if sin_sku:
        raise ValidationError(
            {"picking_detalle": f"Las tallas de muestra {sin_sku} aún no tienen SKU de muestra."}
        )
    return tallas


def _validar_linea_por_linea(snapshots_by_talla, quantity_by_talla, extras_by_talla, almacen_origen):
    requested_items = []
    for talla_id, cantidad_solicitada in quantity_by_talla.items():
        snap = snapshots_by_talla[talla_id]
        talla = snap.talla
        if snap.cantidad_pendiente <= Decimal("0"):
            raise ValidationError(
                {
                    "picking_detalle": (
                        f"La línea de talla {talla.id} ya no tiene cantidad pendiente."
                    )
                }
            )
        if cantidad_solicitada > snap.cantidad_pendiente:
            raise ValidationError(
                {
                    "picking_detalle": (
                        f"La cantidad solicitada para la talla {talla.id} excede lo pendiente "
                        f"(solicitada={cantidad_solicitada}, "
                        f"pendiente={snap.cantidad_pendiente})."
                    )
                }
            )
        if almacen_origen and cantidad_solicitada > snap.existencia_disponible:
            raise ValidationError(
                {
                    "picking_detalle": (
                        f"La cantidad solicitada para la talla {talla.id} excede la existencia "
                        f"disponible en el almacén origen "
                        f"(solicitada={cantidad_solicitada}, "
                        f"disponible={snap.existencia_disponible}, "
                        f"pendiente_pedido={snap.cantidad_pendiente})."
                    )
                }
            )

        extras = extras_by_talla.get(talla.id, {})

        requested_items.append(
            {
                "talla": talla,
                "cantidad": cantidad_solicitada,
                "cantidad_pedida": snap.cantidad_pedida,
                "cantidad_asignada_historica": snap.cantidad_asignada_historica,
                "cantidad_surtida_historica": snap.cantidad_surtida_historica,
                "cantidad_pendiente": snap.cantidad_pendiente,
                "existencia_disponible": snap.existencia_disponible,
                "observaciones": extras.get("observaciones") or "",
                "_clave_stock": snap.clave_stock,
            }
        )
    return requested_items


def _validar_por_clave_stock(requested_items, almacen_origen):
    """Validación agregada por clave ``(producto_id, variante_id)``.

    Previene el colapso F: varias tallas con ``variante=None`` del mismo
    producto no pueden colectivamente agotar la existencia si el frontend
    envía cada una individualmente dentro del ``maximo_picking_permitido``
    de su línea.
    """
    if not almacen_origen:
        return

    solicitado_por_clave = defaultdict(lambda: Decimal("0"))
    for item in requested_items:
        solicitado_por_clave[item["_clave_stock"]] += item["cantidad"]
    # Lo de ``get_existencia_agregada`` clave por clave, en 2 consultas para todas.
    disponible_por_clave = {
        clave: normalizar_decimal(dis)
        for clave, dis in ExistenciaService.get_disponible_por_clave(
            almacen_origen, list(solicitado_por_clave)
        ).items()
    }

    for clave, total_solicitado in solicitado_por_clave.items():
        total_disponible = disponible_por_clave.get(clave, Decimal("0"))
        if total_solicitado > total_disponible:
            producto_id, variante_id, muestra_id = clave
            scope = (
                f"SKU de muestra {muestra_id}" if muestra_id
                else f"producto_variante {variante_id}" if variante_id
                else f"producto {producto_id}"
            )
            raise ValidationError(
                {
                    "picking_detalle": (
                        f"La suma de cantidades para el {scope} ({total_solicitado}) "
                        f"excede la existencia disponible agregada ({total_disponible}). "
                        f"Varias líneas del pedido comparten el mismo stock."
                    )
                }
            )


def resolve_requested_items(pedido, requested_rows, almacen_origen=None):
    """Validación total del ``picking_detalle`` de un POST.

    Flow:
      1. Desglosa y normaliza cantidades/extras.
      2. Carga las tallas del pedido (valida que todas pertenezcan).
      3. Construye ``PickingLineaSnapshot`` con histórico y existencias
         (mismo calculo que el GET onboarding).
      4. Valida línea por línea (pendiente, existencia por línea).
      5. Valida agregado por clave de stock (colapso variante=None).
    """
    if not requested_rows:
        raise ValidationError(
            {"picking_detalle": "Debe enviar al menos una línea para surtir."}
        )

    quantity_by_talla, extras_by_talla = _agrupar_requested_rows(requested_rows)
    tallas = _cargar_tallas_del_pedido(pedido, quantity_by_talla.keys())
    snapshots = build_snapshots(tallas, pedido, almacen_origen=almacen_origen)
    snapshots_by_talla = {s.talla.id: s for s in snapshots}

    requested_items = _validar_linea_por_linea(
        snapshots_by_talla=snapshots_by_talla,
        quantity_by_talla=quantity_by_talla,
        extras_by_talla=extras_by_talla,
        almacen_origen=almacen_origen,
    )
    _validar_por_clave_stock(requested_items, almacen_origen)
    return requested_items

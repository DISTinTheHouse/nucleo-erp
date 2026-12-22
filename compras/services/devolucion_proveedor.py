"""Devolución a proveedor de lo que calidad rechazó o puso en cuarentena.

Lo rechazado/en cuarentena no entra a ``Existencia`` (calidad solo abona lo
aprobado). Por eso la SALIDA de inventario es de delta 0: queda el movimiento
formal y costeado (``costeo.costear`` con delta 0 = al promedio vigente) sin
descontar un stock que nunca entró. El ``total`` del documento es lo que se
reclama al proveedor: cantidad × costo unitario del renglón de la OC.

Devolver material en cuarentena lo vuelve un rechazo definitivo (EC-1155,
``compras.services.calidad``): la OC u OP de la recepción se recalcula, también al cancelar.

Consultas fijas por documento, no por renglón.
"""
from collections import defaultdict
from decimal import Decimal

from django.db import transaction
from django.db.models import Case, DecimalField, F, Q, Value, When
from django.db.models.functions import Greatest
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from auditoria.models import AuditoriaEvento
from compras.models import (
    CalidadInspeccion, CalidadInspeccionDetalle, DevolucionProveedor, DevolucionProveedorDetalle, OrdenCompra,
    OrdenCompraDetalle, Recepcion,
)
from compras.services.calidad import RESULTADO_CUARENTENA, devuelto_al_proveedor
from inventarios.models import MovimientoInventario, MovimientoInventarioDetalle
from inventarios.services import costeo
from nucleo.models import SerieFolio
from produccion.models import OrdenProduccion

RESULTADOS_DEVOLVIBLES = ("rechazo", "cuarentena")
TIPO_DOCUMENTO_FOLIO = "DEVOLUCION_PROVEEDOR"
CERO = Decimal("0")
CENT = Decimal("0.01")
# Artículo del renglón (``RecepcionDetalle.articulo_*``) desde ``CalidadInspeccionDetalle``.
ARTICULO_RELACIONADOS = (
    "recepcion_detalle__producto",
    "recepcion_detalle__producto_variante__talla", "recepcion_detalle__producto_variante__color",
    "recepcion_detalle__variante_produccion__talla", "recepcion_detalle__variante_produccion__color",
    "recepcion_detalle__salida_maquila_detalle",
)


def _folio(empresa_id, sucursal_id):
    """Serie ``DEVOLUCION_PROVEEDOR`` de la sucursal si existe; si no, ``DVP-AAMMDDhhmmssµs``."""
    serie = SerieFolio.resolve(empresa_id, sucursal_id, TIPO_DOCUMENTO_FOLIO, lock=True)
    if serie is not None:
        try:
            folio, consecutivo, anio = serie.get_siguiente_folio()
        except ValueError:
            raise ValidationError({"folio": f"Serie {serie.serie}: no fue posible generar el folio."})
        serie.folio_actual, serie.ultimo_anio = consecutivo, anio
        serie.save(update_fields=["folio_actual", "ultimo_anio"])
        return folio
    return f"DVP-{timezone.now():%y%m%d%H%M%S%f}"


def _costo_oc(detalles_recepcion):
    """Costo unitario en MXN por renglón de recepción, del renglón de su OC (1 consulta).

    Sin costo (renglón sin ``orden_compra_detalle`` u OC en otra moneda sin
    ``tipo_cambio``) el renglón no va en el resultado: ``crear`` lo rechaza (#1471).
    El ``tipo_cambio`` es el de la entrada: la OC ya no se edita con recepciones."""
    ids = {d.orden_compra_detalle_id for d in detalles_recepcion if d.orden_compra_detalle_id}
    lineas = {
        l.pk: l for l in OrdenCompraDetalle.objects.filter(pk__in=ids).select_related("orden_compra__moneda")
    }
    costos = {}
    for d in detalles_recepcion:
        linea = lineas.get(d.orden_compra_detalle_id)
        if linea is None:
            continue
        unitario = (linea.importe / linea.cantidad) if linea.cantidad else linea.precio
        oc = linea.orden_compra
        if (oc.moneda.codigo_iso or "").upper() != "MXN":
            if not oc.tipo_cambio:
                continue
            unitario = unitario * oc.tipo_cambio
        costos[d.pk] = Decimal(str(unitario or 0))
    return costos


def renglones_devolvibles():
    """Renglones ``rechazo``/``cuarentena`` de inspecciones no anuladas, y los de cualquier
    otro resultado con piezas rechazadas, con ``cantidad_pendiente`` anotada: la rechazada
    (o inspeccionada − aprobada) menos lo ya devuelto en devoluciones aplicadas, nunca
    negativa.

    Un renglón ``liberado`` o en concesión con ``cantidad_rechazada`` (aprobar 5 y rechazar
    1 del mismo SKU, como lo captura el front) también deja esas piezas fuera del inventario
    (calidad solo abona lo aprobado) y ya cuentan como pendientes de la OC: antes no se
    podían devolver (verificación de Compras, 11 dic 2026).

    Única regla de "pendiente de devolver" (EC-973): la usan ``pendientes`` (y por
    él el POST), la bandera ``tiene_devolucion_pendiente`` de la inspección y el
    filtro ``?devolucion_pendiente=`` de su listado. Sin acotar por empresa: quien
    la usa filtra por la inspección o la anida en un queryset ya acotado.

    Solo recepciones con proveedor u OC (#1477): lo rechazado de una OP no tiene a
    quién devolverse."""
    decimal = DecimalField(max_digits=18, decimal_places=4)
    base = Case(
        When(cantidad_rechazada__gt=0, then=F("cantidad_rechazada")),
        default=F("cantidad_inspeccionada") - F("cantidad_aprobada"),
        output_field=decimal,
    )
    return (
        CalidadInspeccionDetalle.objects.filter(Q(resultado__in=RESULTADOS_DEVOLVIBLES) | Q(cantidad_rechazada__gt=0))
        .filter(Q(calidad_inspeccion__recepcion__proveedor_id__isnull=False)
                | Q(calidad_inspeccion__recepcion__orden_compra_id__isnull=False))
        .exclude(calidad_inspeccion__estado=CalidadInspeccion.ESTADO_ANULADA)
        .annotate(cantidad_pendiente=Greatest(
            base - devuelto_al_proveedor(), Value(CERO), output_field=decimal,
        ))
    )


def pendientes(inspeccion_id):
    """``{calidad_detalle_id: (renglón, cantidad aún devolvible)}`` (1 consulta).

    Inspección anulada → vacío. El renglón trae su artículo (nombre, SKU, talla y
    color: ``RecepcionDetalle.articulo_*``) en el mismo ``select_related``."""
    filas = (
        renglones_devolvibles().filter(calidad_inspeccion_id=inspeccion_id)
        .select_related(*ARTICULO_RELACIONADOS)
        .order_by("id")
    )
    return {f.pk: (f, f.cantidad_pendiente) for f in filas}


def _articulo(fila):
    """``"Playera (SKU PL-01, talla M)"``: el renglón como lo ve el usuario en
    ``pendientes/``, no por su id interno (#1421). Sin consultas: la fila llega con
    ``ARTICULO_RELACIONADOS``."""
    rd = fila.recepcion_detalle
    extras = [f"SKU {rd.articulo_sku}" if rd.articulo_sku else None,
              f"talla {rd.articulo_talla}" if rd.articulo_talla else None,
              f"color {rd.articulo_color}" if rd.articulo_color else None]
    extras = ", ".join(e for e in extras if e)
    nombre = rd.articulo_nombre or "Artículo"
    return f"{nombre} ({extras})" if extras else nombre


def _movimiento(dev, tipo, renglones, observaciones, user):
    """Movimiento de delta 0 ligado a la recepción y costeado (``costeo``)."""
    claves = {costeo.clave(d.producto_id, d.producto_variante_id, d.variante_produccion_id) for d in renglones}
    existencia = defaultdict(lambda: CERO, costeo._existencias(dev.empresa_id, claves))
    mov = MovimientoInventario.objects.create(
        empresa_id=dev.empresa_id, sucursal_id=dev.sucursal_id, tipo_movimiento=tipo, usuario=user,
        observaciones=observaciones[:150], recepcion_id=dev.recepcion_id,
    )
    detalles = MovimientoInventarioDetalle.objects.bulk_create([
        MovimientoInventarioDetalle(
            movimiento_inventario=mov, producto_id=d.producto_id, producto_variante_id=d.producto_variante_id,
            variante_produccion_id=d.variante_produccion_id, cantidad=d.cantidad, costo_unitario=CERO,
            cantidad_antes=existencia[costeo.clave(d.producto_id, d.producto_variante_id, d.variante_produccion_id)],
            cantidad_despues=existencia[costeo.clave(d.producto_id, d.producto_variante_id, d.variante_produccion_id)],
        )
        for d in renglones
    ])
    costeo.costear(dev.empresa_id, [(m, 0, None) for m in detalles], costeo.Origen.OPERACION)
    return mov


def _bloquear_origen(recepcion):
    """``(oc, op)`` de la recepción, con su fila bloqueada: su estatus se recalcula y
    ``cerrar-saldo/`` no puede correr en medio."""
    oc = op = None
    if recepcion.tipo_origen == Recepcion.TipoOrigen.ORDEN_COMPRA and recepcion.orden_compra_id:
        oc = OrdenCompra.objects.select_for_update().get(pk=recepcion.orden_compra_id)
    elif recepcion.tipo_origen == Recepcion.TipoOrigen.ORDEN_PRODUCCION and recepcion.op_id:
        op = OrdenProduccion.objects.select_for_update().get(pk=recepcion.op_id)
    return oc, op


def _recalcular_origen(oc, op):
    """Estatus de la OC (y sus necesidades, al confirmar) o de la OP, como al inspeccionar."""
    from compras.api.views import RecepcionViewSet, _liberar_saldo_necesidades

    if oc is not None:
        RecepcionViewSet()._actualizar_estatus_oc(oc)
        if oc.saldo_cerrado:
            # Cerrada con cuarentena antes de que ``cerrar-saldo/`` lo impidiera: no se
            # reabre, así que lo que deja de estar cubierto vuelve a Pendiente. Después de
            # repartir, que también corre al confirmar.
            def liberar():
                with transaction.atomic():
                    _liberar_saldo_necesidades(oc)
            transaction.on_commit(liberar)
    elif op is not None:
        RecepcionViewSet()._actualizar_estatus_op(op)


@transaction.atomic
def crear(*, inspeccion, motivo, renglones, user, ip=None, user_agent=None):
    """``renglones``: ``[{"calidad_detalle": id, "cantidad": x}]``; vacío = todo lo pendiente."""
    # Recepción y luego inspección, como ``revertir/`` (al revés, interbloqueo). Se
    # relee activa bajo su candado: la vista la validó antes de la transacción (EC-990).
    if not Recepcion.objects.select_for_update(of=("self",)).filter(
        calidad_inspecciones=inspeccion.pk, activo=True,
    ).first():
        raise ValidationError({"calidad_inspeccion": "Inspección no encontrada."})
    inspeccion = (
        CalidadInspeccion.objects.select_for_update(of=("self",))
        .select_related("recepcion__orden_compra").get(pk=inspeccion.pk)
    )
    if inspeccion.estado == CalidadInspeccion.ESTADO_ANULADA:
        raise ValidationError({"calidad_inspeccion": "La inspección está anulada."})
    recepcion = inspeccion.recepcion
    if not recepcion.proveedor_id and not recepcion.orden_compra_id:
        raise ValidationError({"calidad_inspeccion": (
            "La recepción no tiene proveedor ni orden de compra (p. ej. viene de una OP): "
            "no hay a quién devolverle.")})
    disponibles = pendientes(inspeccion.pk)
    if not renglones:
        renglones = [{"calidad_detalle": k, "cantidad": v} for k, (_, v) in disponibles.items() if v > 0]
    if not renglones:
        raise ValidationError({"detalles": "No hay nada rechazado ni en cuarentena pendiente de devolver."})
    pedidos = defaultdict(lambda: CERO)
    for r in renglones:
        try:
            cantidad = Decimal(str(r["cantidad"]))
            if not cantidad.is_finite():  # NaN/Infinity: 500 al comparar (#1402)
                raise ValueError
            pedidos[int(r["calidad_detalle"])] += cantidad
        except Exception:
            raise ValidationError({"detalles": "Cada renglón lleva calidad_detalle y cantidad."})
    for cd_id, cantidad in pedidos.items():
        if cd_id not in disponibles:
            # Solo en el error: 1 consulta para nombrar el artículo (#1421), acotada a la inspección.
            fila = CalidadInspeccionDetalle.objects.filter(
                pk=cd_id, calidad_inspeccion_id=inspeccion.pk).select_related(*ARTICULO_RELACIONADOS).first()
            raise ValidationError({"detalles": (
                f"{_articulo(fila)}: no es rechazo ni cuarentena de esta inspección." if fila
                else "Uno de los renglones no pertenece a esta inspección.")})
        if cantidad <= 0 or cantidad > disponibles[cd_id][1]:
            raise ValidationError({"detalles": (
                f"{_articulo(disponibles[cd_id][0])}: se pueden devolver hasta {disponibles[cd_id][1].normalize():f}.")})

    filas = {k: disponibles[k][0] for k in pedidos}
    costos = _costo_oc([f.recepcion_detalle for f in filas.values()])
    if recepcion.orden_compra_id:
        for cd_id in pedidos:
            rd = filas[cd_id].recepcion_detalle
            if rd.pk in costos:
                continue
            raise ValidationError({"detalles": (
                f"{_articulo(filas[cd_id])}: sin costo, el renglón no está ligado a la orden de compra."
                if not rd.orden_compra_detalle_id
                else f"{_articulo(filas[cd_id])}: sin costo, la orden de compra no tiene tipo de cambio.")})
    unitarios = {cd_id: costos.get(filas[cd_id].recepcion_detalle_id, CERO) for cd_id in pedidos}
    importes = {cd_id: (cantidad * unitarios[cd_id]).quantize(CENT) for cd_id, cantidad in pedidos.items()}
    de_cuarentena = any(filas[cd_id].resultado == RESULTADO_CUARENTENA for cd_id in pedidos)
    origen = _bloquear_origen(recepcion) if de_cuarentena else None
    # El total va en el alta: la bitácora toma el ``total`` del INSERT (#1420).
    dev = DevolucionProveedor.objects.create(
        empresa_id=recepcion.empresa_id, sucursal_id=recepcion.sucursal_id,
        folio=_folio(recepcion.empresa_id, recepcion.sucursal_id),
        calidad_inspeccion=inspeccion, recepcion=recepcion, orden_compra_id=recepcion.orden_compra_id,
        proveedor_id=recepcion.proveedor_id or getattr(recepcion.orden_compra, "proveedor_id", None),
        almacen_id=recepcion.almacen_id, motivo=motivo, usuario=user, total=sum(importes.values(), CERO),
    )
    detalles = []
    for cd_id, cantidad in pedidos.items():
        rd = filas[cd_id].recepcion_detalle
        detalles.append(DevolucionProveedorDetalle(
            devolucion=dev, calidad_detalle_id=cd_id, recepcion_detalle=rd, producto_id=rd.producto_id,
            producto_variante_id=rd.producto_variante_id, variante_produccion_id=rd.variante_produccion_id,
            cantidad=cantidad, costo_unitario=unitarios[cd_id], importe=importes[cd_id],
        ))
    DevolucionProveedorDetalle.objects.bulk_create(detalles)
    dev.movimiento_inventario = _movimiento(dev, "SALIDA", detalles, f"Devolución a proveedor {dev.folio}: {motivo}", user)
    dev.save(update_fields=["movimiento_inventario", "updated_at"])
    if origen:
        _recalcular_origen(*origen)
    AuditoriaEvento.objects.create(
        empresa_id=dev.empresa_id, usuario=user, modulo="compras", accion="CREAR",
        tabla=DevolucionProveedor._meta.db_table, id_registro=str(dev.pk), ip=ip, user_agent=user_agent,
        antes_json=None,
        despues_json={
            "folio": dev.folio, "estatus": dev.estatus, "motivo": motivo, "total": str(dev.total),
            "calidad_inspeccion_id": inspeccion.pk, "recepcion_id": recepcion.pk,
            "orden_compra_id": dev.orden_compra_id, "movimiento_inventario_id": dev.movimiento_inventario_id,
            "detalles": [{"calidad_detalle_id": d.calidad_detalle_id, "cantidad": str(d.cantidad),
                          "costo_unitario": str(d.costo_unitario)} for d in detalles],
        },
    )
    return dev


@transaction.atomic
def cancelar(*, devolucion, motivo, user, ip=None, user_agent=None):
    """Cancela la devolución: ENTRADA de delta 0 que revierte la salida, con motivo. Lo que
    venía de cuarentena vuelve a cuarentena; con el saldo de la OC cerrado no se puede: su
    calidad ya no se revierte y ese material no tendría cómo resolverse (EC-1155)."""
    dev = DevolucionProveedor.objects.select_for_update().get(pk=devolucion.pk)
    if dev.estatus == DevolucionProveedor.Estatus.CANCELADA:
        raise ValidationError({"estatus": "La devolución ya está cancelada."})
    detalles = list(dev.detalles.select_related("calidad_detalle"))
    origen = None
    if any(d.calidad_detalle.resultado == RESULTADO_CUARENTENA for d in detalles):
        origen = _bloquear_origen(dev.recepcion)
        if origen[0] is not None and origen[0].saldo_cerrado:
            raise ValidationError({"orden_compra": (
                "La OC ya tiene el saldo cerrado: no se puede cancelar la devolución de material en cuarentena."
            )})
    mov = _movimiento(dev, "ENTRADA", detalles, f"Cancelación de devolución {dev.folio}: {motivo}", user)
    dev.estatus = DevolucionProveedor.Estatus.CANCELADA
    dev.motivo_cancelacion, dev.fecha_cancelacion, dev.cancelado_por = motivo, timezone.now(), user
    dev.movimiento_cancelacion = mov  # EC-1040: antes solo quedaba en la auditoría
    dev.save(update_fields=[
        "estatus", "motivo_cancelacion", "fecha_cancelacion", "cancelado_por", "movimiento_cancelacion", "updated_at",
    ])
    if origen:
        _recalcular_origen(*origen)
    AuditoriaEvento.objects.create(
        empresa_id=dev.empresa_id, usuario=user, modulo="compras", accion="CANCELAR",
        tabla=DevolucionProveedor._meta.db_table, id_registro=str(dev.pk), ip=ip, user_agent=user_agent,
        antes_json={"estatus": DevolucionProveedor.Estatus.APLICADA},
        despues_json={"estatus": dev.estatus, "motivo": motivo, "movimiento_inventario_id": mov.pk},
    )
    return dev

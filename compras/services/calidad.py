"""Qué rechazó Calidad en definitiva y qué sigue pendiente de ella (EC-1155).

``CalidadInspeccionDetalle.cantidad_rechazada`` es lo que no se aprobó, con cualquier
``resultado``. En ``cuarentena`` no es un rechazo: Calidad todavía no decide, así que
cuenta igual que lo que espera inspección (se libera o se rechaza revirtiendo la
inspección y volviendo a inspeccionar). Con cualquier otro resultado sí lo es, también
lo no aprobado de un renglón ``liberado`` o en concesión.

Única copia de la regla: la usan el estatus y el pendiente de la OC y de la OP, las
necesidades de compra, ``cerrar-saldo/``, los KPIs de cumplimiento y el stock digital.
"""
from decimal import Decimal

from django.db.models import Sum

from compras.models import CalidadInspeccion, CalidadInspeccionDetalle, Recepcion, RecepcionDetalle

RESULTADO_CUARENTENA = "cuarentena"


def _no_aprobado():
    """Renglones con algo no aprobado, de recepciones vivas e inspecciones no anuladas."""
    return (
        CalidadInspeccionDetalle.objects.filter(cantidad_rechazada__gt=0, recepcion_detalle__recepcion__activo=True)
        .exclude(recepcion_detalle__recepcion__estatus=Recepcion.EstatusRecepcion.CANCELADA)
        .exclude(calidad_inspeccion__estado=CalidadInspeccion.ESTADO_ANULADA)
    )


def rechazo_definitivo():
    """Lo que Calidad rechazó: vuelve a ser pendiente de la orden de origen."""
    return _no_aprobado().exclude(resultado=RESULTADO_CUARENTENA)


def en_cuarentena():
    """Lo que Calidad apartó sin decidir: sigue pendiente de Calidad."""
    return _no_aprobado().filter(resultado=RESULTADO_CUARENTENA)


def pendiente_de_calidad(orden_compra_detalle_ids):
    """``{renglón de OC: cantidad}`` recibida que no está ni aprobada ni rechazada:
    lo que espera inspección y lo que está en cuarentena. 2 consultas."""
    total = {}
    esperando = RecepcionDetalle.objects.filter(
        orden_compra_detalle_id__in=orden_compra_detalle_ids, recepcion__activo=True,
        recepcion__estatus=Recepcion.EstatusRecepcion.EN_CALIDAD,
    )
    apartado = en_cuarentena().filter(recepcion_detalle__orden_compra_detalle_id__in=orden_compra_detalle_ids)
    for filas, renglon, campo in (
        (esperando, "orden_compra_detalle_id", "cantidad_recibida"),
        (apartado, "recepcion_detalle__orden_compra_detalle_id", "cantidad_rechazada"),
    ):
        for pk, cantidad in filas.order_by().values(renglon).annotate(t=Sum(campo)).values_list(renglon, "t"):
            total[pk] = total.get(pk, Decimal("0")) + cantidad
    return total

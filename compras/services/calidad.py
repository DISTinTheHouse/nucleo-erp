"""Qué rechazó Calidad en definitiva y qué sigue pendiente de ella (EC-1155).

``CalidadInspeccionDetalle.cantidad_rechazada`` es lo que no se aprobó, con cualquier
``resultado``. En ``cuarentena`` no es un rechazo: Calidad todavía no decide, así que
cuenta igual que lo que espera inspección (se libera o se rechaza revirtiendo la
inspección y volviendo a inspeccionar). Con cualquier otro resultado sí lo es, también
lo no aprobado de un renglón ``liberado`` o en concesión.

Lo que estaba en cuarentena y se devolvió al proveedor (devolución aplicada) sí es un
rechazo: ya no está. Solo la parte devuelta; cancelar la devolución la regresa a cuarentena.
Por eso un renglón puede tener de las dos cosas: se suma ``cantidad_definitiva`` o
``cantidad_apartada``, no ``cantidad_rechazada``.

Única copia de la regla: la usan el estatus y el pendiente de la OC y de la OP, las
necesidades de compra, ``cerrar-saldo/``, los KPIs de cumplimiento y el stock digital.
"""
from decimal import Decimal

from django.db.models import Case, DecimalField, F, OuterRef, Subquery, Sum, Value, When
from django.db.models.functions import Coalesce

from compras.models import (
    CalidadInspeccion, CalidadInspeccionDetalle, DevolucionProveedor, DevolucionProveedorDetalle, Recepcion,
    RecepcionDetalle,
)

RESULTADO_CUARENTENA = "cuarentena"
_NUM = DecimalField(max_digits=18, decimal_places=4)


def devuelto_al_proveedor():
    """Lo devuelto de cada ``CalidadInspeccionDetalle`` en devoluciones aplicadas, como
    expresión (subconsulta por FK indexada)."""
    devuelto = (
        DevolucionProveedorDetalle.objects.filter(
            calidad_detalle=OuterRef("pk"), devolucion__estatus=DevolucionProveedor.Estatus.APLICADA,
        )
        .order_by().values("calidad_detalle").annotate(t=Sum("cantidad")).values("t")
    )
    return Coalesce(Subquery(devuelto, output_field=_NUM), Value(Decimal("0")), output_field=_NUM)


def _no_aprobado():
    """Renglones con algo no aprobado, de recepciones vivas e inspecciones no anuladas."""
    return (
        CalidadInspeccionDetalle.objects.filter(cantidad_rechazada__gt=0, recepcion_detalle__recepcion__activo=True)
        .exclude(recepcion_detalle__recepcion__estatus=Recepcion.EstatusRecepcion.CANCELADA)
        .exclude(calidad_inspeccion__estado=CalidadInspeccion.ESTADO_ANULADA)
    )


def rechazo_definitivo():
    """Lo que Calidad rechazó y la cuarentena ya devuelta al proveedor, en
    ``cantidad_definitiva``: vuelve a ser pendiente de la orden de origen."""
    return _no_aprobado().annotate(cantidad_definitiva=Case(
        When(resultado=RESULTADO_CUARENTENA, then=devuelto_al_proveedor()),
        default=F("cantidad_rechazada"), output_field=_NUM,
    )).filter(cantidad_definitiva__gt=0)


def en_cuarentena():
    """Lo que Calidad apartó sin decidir y no se ha devuelto, en ``cantidad_apartada``:
    sigue pendiente de Calidad."""
    return _no_aprobado().filter(resultado=RESULTADO_CUARENTENA).annotate(
        cantidad_apartada=F("cantidad_rechazada") - devuelto_al_proveedor(),
    ).filter(cantidad_apartada__gt=0)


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
        (apartado, "recepcion_detalle__orden_compra_detalle_id", "cantidad_apartada"),
    ):
        for pk, cantidad in filas.order_by().values(renglon).annotate(t=Sum(campo)).values_list(renglon, "t"):
            total[pk] = total.get(pk, Decimal("0")) + cantidad
    return total

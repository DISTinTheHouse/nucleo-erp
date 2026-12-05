"""Qué recepción se puede facturar al proveedor (#1659).

Una recepción cancelada no se factura. Mientras está en Calidad (borrador / en
calidad) sí, como hasta ahora: la factura suele llegar con la mercancía. Una vez
que Calidad la revisó, solo si aprobó algo: recibido − rechazado (sin inspecciones
anuladas) mayor a 0, la misma cuenta que el progreso de la OC y el stock digital.
"""
from decimal import Decimal

from django.db.models import Sum

from compras.models import CalidadInspeccion, CalidadInspeccionDetalle, Recepcion, RecepcionDetalle

ESTATUS_EN_CALIDAD = (Recepcion.EstatusRecepcion.BORRADOR, Recepcion.EstatusRecepcion.EN_CALIDAD)

MENSAJE_CANCELADA = "La recepción está cancelada; no se puede facturar."
MENSAJE_SIN_APROBADO = "Calidad no aprobó ninguna pieza de esta recepción; no hay nada por facturar."


def piezas_aprobadas(recepcion):
    """Recibido − rechazado por Calidad de la recepción, en dos consultas por FK indexada."""
    recibido = RecepcionDetalle.objects.filter(recepcion=recepcion).aggregate(t=Sum("cantidad_recibida"))["t"]
    rechazado = (
        CalidadInspeccionDetalle.objects.filter(recepcion_detalle__recepcion=recepcion)
        .exclude(calidad_inspeccion__estado=CalidadInspeccion.ESTADO_ANULADA)
        .aggregate(t=Sum("cantidad_rechazada"))["t"]
    )
    return Decimal(str(recibido or 0)) - Decimal(str(rechazado or 0))


def error_recepcion_no_facturable(recepcion):
    """Mensaje de error si la recepción no se puede facturar; ``None`` si sí."""
    if recepcion.estatus == Recepcion.EstatusRecepcion.CANCELADA or not recepcion.activo:
        return MENSAJE_CANCELADA
    if recepcion.estatus in ESTATUS_EN_CALIDAD:
        return None
    if piezas_aprobadas(recepcion) <= 0:
        return MENSAJE_SIN_APROBADO
    return None

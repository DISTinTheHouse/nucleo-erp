"""Saldo y estatus que le corresponden a una CxC según sus documentos vigentes.

Auditoría 14 dic 2026. Es la regla que ya aplican ``CobroService`` y ``NotaCreditoService`` al mover
el saldo, escrita como consulta para revisarla en bloque (``diagnosticar_finanzas``) y regularizar
(``regularizar_saldos_cxc``):

    saldo = max(0, total - cobros aplicados y activos - notas de crédito emitidas)
    estatus = Pagada si el saldo es 0; Pendiente si no se ha abonado nada (±0.01); si no, Parcial.

A menos de un centavo del total valen Pendiente y Parcial: aplicar un cobro o una nota deja
Parcial cualquier saldo entre 0 y el total, y cancelarlos deja Pendiente el que queda a un centavo.

Las CxC canceladas quedan fuera: conservan su saldo a propósito (#574, #603).
"""

from decimal import Decimal

from django.db.models import Case, CharField, DecimalField, F, OuterRef, Q, Subquery, Sum, Value, When
from django.db.models.functions import Coalesce, Greatest

from finanzas.models import Cobro, CobroDetalle, CuentaPorCobrar, NotaCredito

CERO = Decimal("0.00")
CENTAVO = Decimal("0.01")
_DINERO = DecimalField(max_digits=18, decimal_places=2)


def _cero():
    return Value(CERO, output_field=_DINERO)


def con_saldo_esperado(qs):
    """Anota ``aplicado``, ``notas``, ``pendiente`` (puede ser negativo: se aplicó de más),
    ``esperado`` y ``estatus_esperado``. Tres subconsultas, sin importar el número de CxC."""
    aplicado = (
        CobroDetalle.objects.filter(cxc=OuterRef("pk"), cobro__estatus=Cobro.Estatus.APLICADO, cobro__activo=True)
        .values("cxc").annotate(s=Sum("importe_aplicado")).values("s")
    )
    notas = (
        NotaCredito.objects.filter(factura=OuterRef("factura_id"), estatus=NotaCredito.Estatus.EMITIDA)
        .values("factura").annotate(s=Sum("total")).values("s")
    )
    return (
        qs.exclude(estatus=CuentaPorCobrar.EstatusCxC.CANCELADA)
        .annotate(
            aplicado=Coalesce(Subquery(aplicado, output_field=_DINERO), _cero()),
            notas=Coalesce(Subquery(notas, output_field=_DINERO), _cero()),
        )
        .annotate(pendiente=F("total") - F("aplicado") - F("notas"))
        .annotate(esperado=Greatest(F("pendiente"), _cero()))
        .annotate(estatus_esperado=Case(
            When(esperado__lte=CERO, then=Value(CuentaPorCobrar.EstatusCxC.PAGADA.value)),
            # A un centavo del total: la Parcial que deja aplicar 0.01 también es correcta.
            When(esperado__lt=F("total"), estatus=CuentaPorCobrar.EstatusCxC.PARCIAL,
                 then=Value(CuentaPorCobrar.EstatusCxC.PARCIAL.value)),
            When(esperado__gte=F("total") - Value(CENTAVO, output_field=_DINERO),
                 then=Value(CuentaPorCobrar.EstatusCxC.PENDIENTE.value)),
            default=Value(CuentaPorCobrar.EstatusCxC.PARCIAL.value),
            output_field=CharField(),
        ))
    )


def inconsistentes(qs):
    """Las CxC vigentes de ``qs`` cuyo saldo o estatus no es el que dan sus documentos, o a las
    que se les aplicó más que su total."""
    return con_saldo_esperado(qs).filter(
        ~Q(saldo=F("esperado")) | ~Q(estatus=F("estatus_esperado")) | Q(pendiente__lt=0)
    )

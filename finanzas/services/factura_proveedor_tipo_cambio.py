"""Tipo de cambio de la factura de proveedor (#1854): pesos por unidad de su moneda.

Decisión del dueño, «propio, con la OC de respaldo»: el capturado (el ``TipoCambio`` del
CFDI del proveedor cuenta como capturado); si no viene y la factura está en USD, el del
DOF del día anterior a su ``fecha_emision`` (``banxico``, la regla de la factura de
venta, EC-585); si tampoco, el de su OC cuando está en la misma moneda; en moneda
extranjera sin ninguno, 400 pidiendo capturarlo. En MXN no se guarda (vale 1), como en
``Factura`` (#669). Su CxP lo copia al nacer (``CuentaPorPagarService``).
"""
from django.utils import timezone
from rest_framework.exceptions import ValidationError


def resolver_tipo_cambio(*, moneda, capturado=None, fecha_emision=None, oc=None, empresa_id=None):
    """Pesos por unidad de ``moneda`` (``None`` en MXN); ``ValidationError`` por campo si
    está en moneda extranjera y no hay de dónde tomarlo."""
    codigo = (getattr(moneda, "codigo_iso", "") or "").upper()
    if moneda is None or codigo == "MXN":
        return None
    if capturado is not None:
        return capturado
    if codigo == "USD":
        from finanzas.services.banxico import tipo_cambio_oficial  # EC-585

        oficial = tipo_cambio_oficial(fecha_emision or timezone.localdate())
        if oficial:
            return oficial
    if oc is not None and oc.moneda_id == moneda.pk and oc.empresa_id == empresa_id and oc.tipo_cambio:
        return oc.tipo_cambio
    raise ValidationError(
        {"tipo_cambio": [f"La factura está en {codigo}: captura su tipo de cambio (pesos por {codigo})."]}
    )

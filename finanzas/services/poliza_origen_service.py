"""Folio del documento que originó una póliza (EC-1014), calculado al leer."""

from collections import defaultdict

from finanzas.models import Cobro, Factura, FacturaProveedor, MovimientoBancario, NotaCredito, Pago
from finanzas.services.cobro_poliza_service import ORIGEN as COBRO
from finanzas.services.factura_poliza_service import ORIGEN as FACTURA
from finanzas.services.factura_proveedor_poliza_service import ORIGEN as FACTURA_PROVEEDOR
from finanzas.services.movimiento_bancario_poliza_service import ORIGEN as MOVIMIENTO_BANCARIO
from finanzas.services.nota_credito_poliza_service import ORIGEN as NOTA_CREDITO
from finanzas.services.pago_poliza_service import ORIGEN as PAGO

# ``origen_tipo`` → (modelo, ruta a su empresa, campo que se muestra). Pago y movimiento
# bancario no tienen folio: va su referencia de operación o bancaria.
ORIGENES = {
    FACTURA: (Factura, "empresa_id", "folio"),
    FACTURA_PROVEEDOR: (FacturaProveedor, "empresa_id", "folio"),
    NOTA_CREDITO: (NotaCredito, "factura__empresa_id", "folio"),
    COBRO: (Cobro, "empresa_id", "folio"),
    PAGO: (Pago, "empresa_id", "referencia_operacion"),
    MOVIMIENTO_BANCARIO: (MovimientoBancario, "cuenta_bancaria__empresa_id", "referencia"),
}


def folios_de_origen(polizas):
    """``{(empresa_id, origen_tipo, origen_id): folio}`` de ``polizas``, con una consulta
    por tipo presente.

    Cada documento se busca en la empresa de su póliza. Los que no existen, son de otra
    empresa o tienen un tipo desconocido no aparecen; un folio vacío vale ``None``. Nunca
    se usa el id como folio.
    """
    ids, empresas = defaultdict(set), defaultdict(set)
    for poliza in polizas:
        if poliza.origen_tipo in ORIGENES and poliza.origen_id is not None:
            ids[poliza.origen_tipo].add(poliza.origen_id)
            empresas[poliza.origen_tipo].add(poliza.empresa_id)

    folios = {}
    for tipo, pks in ids.items():
        modelo, empresa, campo = ORIGENES[tipo]
        documentos = modelo.objects.filter(
            **{"pk__in": pks, f"{empresa}__in": empresas[tipo]}
        ).values_list(empresa, "pk", campo)
        for empresa_id, pk, folio in documentos:
            folios[empresa_id, tipo, pk] = folio or None
    return folios

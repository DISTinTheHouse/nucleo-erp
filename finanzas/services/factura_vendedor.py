"""Vendedor de una factura: la misma regla para ``facturas/`` y ``cuentas-por-cobrar/`` (EC-1014).

1. El vendedor de la cotización de su pedido (mismo criterio que "mis pedidos" en ventas).
2. Si no hay, el asignado al cliente de la factura (``Cliente.vendedores``, el de menor id).

Pedido, cotización y cliente solo cuentan si son de la empresa de la factura. No se
compara ``Usuario.empresa``: es la empresa activa y cambia con el tiempo.
"""

from django.contrib.auth import get_user_model
from django.db.models import CharField, OuterRef, Subquery, Value
from django.db.models.functions import Coalesce, Concat, NullIf, Trim

from finanzas.services.facturama.cfdi_payload import pedido_de_la_factura


def anotar_vendedor_del_cliente(qs, prefijo=""):
    """Anota ``vendedor_cliente_id`` y ``vendedor_cliente_nombre`` con subconsultas, sin
    viajes por fila. ``prefijo`` es la ruta hasta la factura (``""`` sobre ``Factura``,
    ``"factura__"`` sobre ``CuentaPorCobrar``)."""
    asignado = (
        get_user_model().objects.filter(
            clientes_asignados=OuterRef(f"{prefijo}cliente_id"),
            clientes_asignados__empresa_id=OuterRef(f"{prefijo}empresa_id"),
        )
        .order_by("id")
    )
    return qs.annotate(
        vendedor_cliente_id=Subquery(asignado.values("id")[:1]),
        vendedor_cliente_nombre=Subquery(asignado.annotate(_n=Coalesce(
            NullIf(Trim(Concat("first_name", Value(" "), "last_name")), Value("")), "email", output_field=CharField(),
        )).values("_n")[:1]),
    )


def _vendedor_de_la_cotizacion(factura):
    cotizacion = getattr(pedido_de_la_factura(factura), "cotizacion", None)
    if cotizacion is None or cotizacion.empresa_id != factura.empresa_id:
        return None
    return cotizacion.vendedor


def vendedor_de_la_factura(factura, fila):
    """``(id, nombre)`` del vendedor, o ``(None, None)``. ``fila`` es el objeto que trae
    ``anotar_vendedor_del_cliente``: la propia factura o su CxC. Para no consultar por
    fila, ``pedido__cotizacion__vendedor`` debe venir en ``select_related``."""
    vendedor = _vendedor_de_la_cotizacion(factura)
    if vendedor is not None:
        return vendedor.pk, vendedor.get_full_name() or vendedor.email
    return getattr(fila, "vendedor_cliente_id", None), getattr(fila, "vendedor_cliente_nombre", None)

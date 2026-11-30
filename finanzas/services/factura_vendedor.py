"""Vendedor de una factura: la misma regla para ``facturas/`` y ``cuentas-por-cobrar/`` (EC-1014).

1. El vendedor de la cotización de su pedido (mismo criterio que "mis pedidos" en ventas).
2. Si no hay, el asignado al cliente de la factura (``Cliente.vendedores``, el de menor id).

El pedido debe ser de la empresa de la factura. La cotización y el cliente solo se
descartan si son de OTRA empresa: sin empresa (``NULL``, datos viejos) sí cuentan. No se
compara ``Usuario.empresa``: es la empresa activa y cambia con el tiempo.
"""

from django.contrib.auth import get_user_model
from django.db.models import Case, CharField, F, OuterRef, Q, Subquery, Value, When
from django.db.models.functions import Coalesce, Concat, NullIf, Trim

from finanzas.services.facturama.cfdi_payload import q_factura_del_pedido


def anotar_vendedor(qs, prefijo=""):
    """Anota lo que lee ``vendedor_anotado``, sin viajes por fila y sin traer las filas
    completas de pedido, cotización y usuario (sus JSON pesan). ``prefijo`` es la ruta
    hasta la factura (``""`` sobre ``Factura``, ``"factura__"`` sobre ``CuentaPorCobrar``)."""
    cotizacion = f"{prefijo}pedido__cotizacion__"
    vendedor = f"{cotizacion}vendedor__"
    cotizacion_valida = q_factura_del_pedido(prefijo) & (
        Q(**{f"{cotizacion}empresa__isnull": True}) | Q(**{f"{cotizacion}empresa_id": F(f"{prefijo}empresa_id")})
    )
    asignado = (
        get_user_model().objects.filter(
            Q(clientes_asignados__empresa__isnull=True)
            | Q(clientes_asignados__empresa_id=OuterRef(f"{prefijo}empresa_id")),
            clientes_asignados=OuterRef(f"{prefijo}cliente_id"),
        )
        .order_by("id")
    )
    return qs.annotate(
        vendedor_cotizacion_id=Case(When(cotizacion_valida, then=F(f"{cotizacion}vendedor_id"))),
        vendedor_cotizacion_nombre=F(f"{vendedor}first_name"),
        vendedor_cotizacion_apellido=F(f"{vendedor}last_name"),
        vendedor_cotizacion_correo=F(f"{vendedor}email"),
        vendedor_cliente_id=Subquery(asignado.values("id")[:1]),
        vendedor_cliente_nombre=Subquery(asignado.annotate(_n=Coalesce(
            NullIf(Trim(Concat("first_name", Value(" "), "last_name")), Value("")), "email", output_field=CharField(),
        )).values("_n")[:1]),
    )


def vendedor_anotado(fila):
    """``(id, nombre)`` del vendedor, o ``(None, None)``. ``fila`` (la factura o su CxC)
    viene de ``anotar_vendedor``. Sin nombre va el correo."""
    if fila.vendedor_cotizacion_id is not None:
        # Igual que ``Usuario.get_full_name()``, sin cargar al usuario.
        nombre = f"{fila.vendedor_cotizacion_nombre} {fila.vendedor_cotizacion_apellido}".strip()
        return fila.vendedor_cotizacion_id, nombre or fila.vendedor_cotizacion_correo
    return fila.vendedor_cliente_id, fila.vendedor_cliente_nombre

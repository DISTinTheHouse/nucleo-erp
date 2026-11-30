"""Vendedor de una factura: la misma regla para ``facturas/``, ``cuentas-por-cobrar/`` (EC-1014)
y ``notas-credito/``, y para su filtro ``?vendedor=`` (EC-1016).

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


def _vendedor_cotizacion_id(prefijo):
    """Paso 1 de la regla: id del vendedor de la cotización, o ``NULL``."""
    cotizacion = f"{prefijo}pedido__cotizacion__"
    cotizacion_valida = q_factura_del_pedido(prefijo) & (
        Q(**{f"{cotizacion}empresa__isnull": True}) | Q(**{f"{cotizacion}empresa_id": F(f"{prefijo}empresa_id")})
    )
    return Case(When(cotizacion_valida, then=F(f"{cotizacion}vendedor_id")))


def _asignados_al_cliente(prefijo):
    """Usuarios asignados al cliente de la factura, el de menor id primero."""
    return (
        get_user_model().objects.filter(
            Q(clientes_asignados__empresa__isnull=True)
            | Q(clientes_asignados__empresa_id=OuterRef(f"{prefijo}empresa_id")),
            clientes_asignados=OuterRef(f"{prefijo}cliente_id"),
        )
        .order_by("id")
    )


def _vendedor_cliente_id(prefijo):
    """Paso 2 de la regla: id del vendedor asignado al cliente, o ``NULL``."""
    return Subquery(_asignados_al_cliente(prefijo).values("id")[:1])


def anotar_vendedor(qs, prefijo=""):
    """Anota lo que lee ``vendedor_anotado``, sin viajes por fila y sin traer las filas
    completas de pedido, cotización y usuario (sus JSON pesan). ``prefijo`` es la ruta
    hasta la factura (``""`` sobre ``Factura``, ``"factura__"`` sobre ``CuentaPorCobrar``
    y ``NotaCredito``)."""
    vendedor = f"{prefijo}pedido__cotizacion__vendedor__"

    def sin_cotizacion(subconsulta):
        # Postgres solo ejecuta la subconsulta del cliente si la cotización no dio vendedor.
        return Case(When(vendedor_cotizacion_id__isnull=True, then=subconsulta))

    return qs.annotate(vendedor_cotizacion_id=_vendedor_cotizacion_id(prefijo)).annotate(
        vendedor_cotizacion_nombre=F(f"{vendedor}first_name"),
        vendedor_cotizacion_apellido=F(f"{vendedor}last_name"),
        vendedor_cotizacion_correo=F(f"{vendedor}email"),
        vendedor_cliente_id=sin_cotizacion(_vendedor_cliente_id(prefijo)),
        vendedor_cliente_nombre=sin_cotizacion(Subquery(_asignados_al_cliente(prefijo).annotate(_n=Coalesce(
            NullIf(Trim(Concat("first_name", Value(" "), "last_name")), Value("")), "email", output_field=CharField(),
        )).values("_n")[:1])),
    )


def filtrar_por_vendedor(qs, vendedor_id, prefijo=""):
    """Filas cuyo ``vendedor_anotado`` es ``vendedor_id`` (EC-1016): los mismos dos pasos
    en el mismo orden. No necesita ``anotar_vendedor``, ni agrega columnas, ni duplica
    filas. No decide si quien consulta puede ver al vendedor: eso es de la vista."""
    return qs.alias(
        vendedor_resuelto_id=Coalesce(_vendedor_cotizacion_id(prefijo), _vendedor_cliente_id(prefijo)),
    ).filter(vendedor_resuelto_id=vendedor_id)


def vendedor_anotado(fila):
    """``(id, nombre)`` del vendedor, o ``(None, None)``. ``fila`` (factura, CxC o nota)
    viene de ``anotar_vendedor``. Sin nombre va el correo."""
    if fila.vendedor_cotizacion_id is not None:
        # Igual que ``Usuario.get_full_name()``, sin cargar al usuario.
        nombre = f"{fila.vendedor_cotizacion_nombre} {fila.vendedor_cotizacion_apellido}".strip()
        return fila.vendedor_cotizacion_id, nombre or fila.vendedor_cotizacion_correo
    return fila.vendedor_cliente_id, fila.vendedor_cliente_nombre

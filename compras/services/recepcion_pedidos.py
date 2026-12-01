"""Pedido maestro de una recepción (#calidad): de qué pedido(s) viene lo recibido.

- OC: ``OrdenCompra.pedidos`` (una OC de materia prima puede surtir varios) y
  ``OrdenCompra.pedido`` (el primero, por compatibilidad).
- OP (también la recepción de una SM de OP): ``OrdenProduccionPedido`` y
  ``OrdenProduccion.pedido`` (el principal).
- SM de OB/OR: el pedido de la OB u OR.

El principal va primero. Quien llama trae en ``select_related``
``RELACIONES_PEDIDO``; aquí solo se consultan las dos tablas de varios pedidos
(OC y OP), en bloque: dos consultas sin importar cuántas recepciones.

``ligadas_a``, ``sin_pedido``, ``pedidos_ligados`` (EC-1017) y
``folio_primer_pedido`` (EC-1018) son la misma regla en SQL: si cambia una, cambian
las demás.
"""
from django.db.models import Case, CharField, Exists, F, OuterRef, Q, Subquery, When
from django.db.models.functions import Coalesce

from compras.models import OrdenCompra
from produccion.models import OrdenProduccionPedido
from ventas.models import Pedido

RELACIONES_PEDIDO = (
    "orden_compra__pedido", "op__pedido", "salida_maquila__ob__pedido", "salida_maquila__orden_r__pedido",
)


def pedido_principal(recepcion):
    sm = recepcion.salida_maquila
    for doc in (recepcion.orden_compra, recepcion.op, getattr(sm, "ob", None), getattr(sm, "orden_r", None)):
        if doc is not None and doc.pedido_id:
            return doc.pedido
    return None


def origen_folio(recepcion):
    """Folio del documento contra el que se recibió: SM, OC u OP."""
    if recepcion.salida_maquila_id:
        return recepcion.salida_maquila.folio
    if recepcion.orden_compra_id:
        return recepcion.orden_compra.folio
    if recepcion.op_id:
        return recepcion.op.folio_op
    return None


def pedidos_de_recepciones(recepciones):
    """``{recepcion_id: [{"id", "folio"}]}``, el principal primero."""
    recepciones = list(recepciones)
    oc_ids = {r.orden_compra_id for r in recepciones if r.orden_compra_id}
    op_ids = {r.op_id for r in recepciones if r.op_id}
    por_oc, por_op = {}, {}
    if oc_ids:
        for oc_id, pid, folio in OrdenCompra.pedidos.through.objects.filter(ordencompra_id__in=oc_ids).values_list(
            "ordencompra_id", "pedido_id", "pedido__folio"
        ).order_by("id"):
            por_oc.setdefault(oc_id, []).append((pid, folio))
    if op_ids:
        for op_id, pid, folio in OrdenProduccionPedido.objects.filter(op_id__in=op_ids).values_list(
            "op_id", "pedido_id", "pedido__folio"
        ).order_by("id"):
            por_op.setdefault(op_id, []).append((pid, folio))

    out = {}
    for r in recepciones:
        pares = []
        principal = pedido_principal(r)
        if principal is not None:
            pares.append((principal.pk, principal.folio))
        pares += por_oc.get(r.orden_compra_id, []) + por_op.get(r.op_id, [])
        vistos, lista = set(), []
        for pid, folio in pares:
            if pid not in vistos:
                vistos.add(pid)
                lista.append({"id": pid, "folio": folio})
        out[r.pk] = lista
    return out


# ``pedido_principal`` en SQL: mismos documentos y mismo orden. Se agrega con
# ``qs.alias(**ALIAS_PEDIDO_PRINCIPAL)`` antes de ``ligadas_a`` o ``sin_pedido``.
ALIAS_PEDIDO_PRINCIPAL = {"pedido_principal_id": Coalesce(*(f"{relacion}_id" for relacion in RELACIONES_PEDIDO))}


def ligadas_a(pedidos):
    """``Q`` de las recepciones ligadas a alguno de ``pedidos`` (ids o subconsulta de
    ids), sea el principal u otro. Por subconsultas: no repite filas."""
    return (
        Q(pedido_principal_id__in=pedidos)
        | Q(orden_compra__in=OrdenCompra.pedidos.through.objects.filter(pedido__in=pedidos).values("ordencompra"))
        | Q(op__in=OrdenProduccionPedido.objects.filter(pedido__in=pedidos).values("op"))
    )


def sin_pedido():
    """``Q`` de las recepciones sin ningún pedido ligado."""
    de_oc = OrdenCompra.pedidos.through.objects.filter(ordencompra=OuterRef("orden_compra"))
    de_op = OrdenProduccionPedido.objects.filter(op=OuterRef("op"))
    return Q(pedido_principal_id__isnull=True) & ~Exists(de_oc) & ~Exists(de_op)


def folio_primer_pedido(recepcion):
    """Folio del primer pedido de ``pedidos_de_recepciones`` (el principal o, si no hay,
    el primero de la OC o de la OP) como expresión; ``recepcion`` es la ruta a la
    recepción. Se elige por el id: si ese pedido no tiene folio, NULL. El folio del
    principal sale del JOIN de ``RELACIONES_PEDIDO``; solo sin principal se consulta."""
    de_oc = OrdenCompra.pedidos.through.objects.filter(ordencompra=OuterRef(OuterRef(f"{recepcion}__orden_compra")))
    de_op = OrdenProduccionPedido.objects.filter(op=OuterRef(OuterRef(f"{recepcion}__op")))
    secundario = Coalesce(
        *(Subquery(filas.order_by("id").values("pedido")[:1]) for filas in (de_oc, de_op)),
    )
    return Case(
        *(
            When(**{f"{recepcion}__{relacion}__isnull": False}, then=F(f"{recepcion}__{relacion}__folio"))
            for relacion in RELACIONES_PEDIDO
        ),
        default=Subquery(Pedido.objects.filter(pk=secundario).values("folio")[:1]),
        output_field=CharField(),
    )


def pedidos_ligados(recepciones):
    """Pedidos ligados a alguna recepción del queryset ``recepciones``, sin repetir."""
    recepciones = recepciones.order_by()
    principales = (
        recepciones.annotate(**ALIAS_PEDIDO_PRINCIPAL)
        .filter(pedido_principal_id__isnull=False).values("pedido_principal_id")
    )
    de_oc = OrdenCompra.pedidos.through.objects.filter(
        ordencompra__in=recepciones.filter(orden_compra__isnull=False).values("orden_compra")
    ).values("pedido")
    de_op = OrdenProduccionPedido.objects.filter(
        op__in=recepciones.filter(op__isnull=False).values("op")
    ).values("pedido")
    return Pedido.objects.filter(pk__in=principales.union(de_oc, de_op))

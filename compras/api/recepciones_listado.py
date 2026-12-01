"""Listado de recepciones en modo servidor (EC-1017): búsqueda por pedido, filtros de
columna, opciones de ``filtros/`` y conteos de ``resumen/`` de WMS › Recepciones.

Los filtros van encima del alcance (``RecepcionViewSet.get_queryset``) y sólo en el
listado. ``filtros/`` y ``resumen/`` usan ese mismo alcance, sin filtros. Los demás
parámetros (``estatus``, ``tipo_origen``, ``proveedor``…) siguen en la vista.
"""

from django.db.models import Count, DecimalField, Q, Value
from django.db.models.functions import Coalesce
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter

from compras.models import Recepcion
from compras.services.recepcion_pedidos import (
    ALIAS_PEDIDO_PRINCIPAL, ligadas_a, pedidos_ligados, sin_pedido,
)
from nucleo.kpis import entero_param
from nucleo.listados import BusquedaSoloListadoFilter, booleano_param
from nucleo.opciones_filtros import clave_orden
from ventas.models import Pedido

ACCION_FILTROS = "filtros"
ACCION_RESUMEN = "resumen"

# Pestañas del front (``receiptTabOf``).
_E = Recepcion.EstatusRecepcion
PESTANAS = {
    "pendientes": (_E.BORRADOR, _E.PARCIAL, _E.EN_CALIDAD),
    "completas": (_E.RECIBIDA, _E.CERRADA),
    "canceladas": (_E.CANCELADA,),
}

PARAMETROS_OPENAPI = [
    OpenApiParameter("search", OpenApiTypes.STR, description=(
        "Contiene, en el folio de la recepción, OC, OP o SM, el proveedor, la remisión, la factura o el "
        "folio de cualquier pedido ligado. Varias palabras: cada una debe coincidir en algún campo."
    )),
    OpenApiParameter("pedido", OpenApiTypes.INT, description=(
        "Id de cualquier pedido ligado (los de `pedidos` en la fila), no solo el principal."
    )),
    OpenApiParameter("con_pedido", OpenApiTypes.BOOL, description="true: con algún pedido ligado; false: sin pedido."),
    OpenApiParameter("con_proveedor", OpenApiTypes.BOOL, description=(
        "true: solo recepciones con proveedor; false: sin proveedor (internas)."
    )),
    OpenApiParameter("con_rechazos", OpenApiTypes.BOOL, description=(
        "true: `piezas_rechazadas` de la fila (última inspección no anulada) mayor a 0; false: 0 o `null`."
    )),
]


class BusquedaRecepcionesFilter(BusquedaSoloListadoFilter):
    """``search_fields`` de la vista o el folio de cualquier pedido ligado.

    Los pedidos van en subconsultas: con sus rutas en ``search_fields``, los JOIN de
    varios pedidos repiten filas y todas las palabras tendrían que coincidir en el
    mismo pedido. Solo los pedidos de la empresa activa, la de las recepciones (#1536)."""

    def filter_queryset(self, request, queryset, view):
        campos = self.get_search_fields(view, request)
        palabras = self.get_search_terms(request)
        if not campos or not palabras:
            return queryset
        lookups = [self.construct_search(campo, queryset) for campo in campos]
        queryset = queryset.alias(**ALIAS_PEDIDO_PRINCIPAL)
        pedidos = Pedido.objects.filter(empresa_id=getattr(request.user, "empresa_id", None))
        for palabra in palabras:
            condicion = ligadas_a(pedidos.filter(folio__icontains=palabra).values("pk"))
            for lookup in lookups:
                condicion |= Q(**{lookup: palabra})
            queryset = queryset.filter(condicion)
        return queryset


def filtrar(request, qs):
    """``pedido``, ``con_pedido``, ``con_proveedor`` y ``con_rechazos``; inválidos → 400.
    ``qs`` ya trae ``piezas_rechazadas``, la anotación que muestra la fila."""
    pedido = entero_param(request, "pedido", positivo=True)
    con_pedido = booleano_param(request, "con_pedido", None)
    if pedido is not None or con_pedido is not None:
        qs = qs.alias(**ALIAS_PEDIDO_PRINCIPAL)
    if pedido is not None:
        qs = qs.filter(ligadas_a([pedido]))
    if con_pedido is not None:
        qs = qs.filter(~sin_pedido() if con_pedido else sin_pedido())

    con_proveedor = booleano_param(request, "con_proveedor", None)
    if con_proveedor is not None:
        qs = qs.filter(proveedor__isnull=not con_proveedor)

    con_rechazos = booleano_param(request, "con_rechazos", None)
    if con_rechazos is not None:
        # ``null`` (sin inspección vigente o sin renglones) es "sin rechazos". Con
        # ``Coalesce`` la subconsulta se evalúa una vez por fila; con ``IS NULL OR``, dos.
        qs = qs.alias(rechazadas=Coalesce("piezas_rechazadas", Value(0), output_field=DecimalField()))
        qs = qs.filter(**{"rechazadas__gt" if con_rechazos else "rechazadas__lte": 0})
    return qs


def catalogos_filtros(qs):
    """Pedidos ligados y proveedores con al menos una recepción en ``qs``: 2 consultas.
    Cada pedido, con la forma de ``pedidos`` en la fila; los que no tienen folio, al final."""
    proveedores = qs.order_by().filter(proveedor__isnull=False).values("proveedor_id", "proveedor__nombre").distinct()
    return {
        "pedidos": sorted(
            pedidos_ligados(qs).values("id", "folio"),
            key=lambda p: (not p["folio"], clave_orden(p["folio"] or ""), p["id"]),
        ),
        "proveedores": sorted(
            ({"id": p["proveedor_id"], "nombre": p["proveedor__nombre"]} for p in proveedores),
            key=lambda p: (clave_orden(p["nombre"] or ""), p["id"]),
        ),
    }


def resumen_pestanas(qs):
    """Recepciones de ``qs`` por pestaña, en una consulta."""
    return qs.order_by().aggregate(
        **{pestana: Count("id", filter=Q(estatus__in=estatus)) for pestana, estatus in PESTANAS.items()}
    )

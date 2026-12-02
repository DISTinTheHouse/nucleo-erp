"""Listado de packings en modo servidor (EC-986): ``?vista=lista``, ``?search=``,
``?ordering=`` y los KPIs de WMS › Embarque, como el de pickings (EC-921).

Todo corre encima del alcance (``documentos_wms_visibles``, vía
``PackingViewSet.get_queryset``) y sólo en el listado: en el detalle un parámetro
suelto no cambia nada.
"""

from decimal import Decimal

from django.contrib.postgres.aggregates import JSONBAgg
from django.db.models import Count, DecimalField, IntegerField, JSONField, OuterRef, Subquery, Sum, Value
from django.db.models.functions import Coalesce, JSONObject
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter

from nucleo.listados import BusquedaSoloListadoFilter, OrdenamientoPorColumnas, nombre_para_mostrar_sql
from wms.models import Despacho, Estado, Packing, PackingDetalle

ACCION_KPIS = "kpis"

# ``operador_nombre`` del serializer (nombre completo o, si queda vacío, el correo).
CAMPO_OPERADOR_NOMBRE = "sql_operador_nombre"
OPERADOR_NOMBRE = nombre_para_mostrar_sql("operador")

CAMPOS_BUSQUEDA = ("folio", "picking__folio", "pedido__folio", CAMPO_OPERADOR_NOMBRE)

# ``?ordering=`` con el nombre de la columna del front → ruta del ORM o anotación.
CAMPOS_ORDEN = {
    "id": "id",
    "folio": "folio",
    "picking_folio": "picking__folio",
    "pedido_folio": "pedido__folio",
    "estado": "estado",
    "numero_cajas": "numero_cajas",
    "operador_nombre": CAMPO_OPERADOR_NOMBRE,
    "created_at": "created_at",
}

PARAMETROS_OPENAPI = (
    OpenApiParameter("vista", OpenApiTypes.STR, enum=["lista"], description=(
        "`lista`: filas ligeras, sin `packing_detalle` ni `cajas` y con `piezas`. Sin él, cada "
        "fila anida el detalle. No depende de `limit`."
    )),
    OpenApiParameter("search", OpenApiTypes.STR, description=(
        "Contiene, en el folio del packing, del surtido o del pedido, o en el nombre del operador. "
        "Varias palabras: cada una debe coincidir en algún campo."
    )),
    OpenApiParameter("ordering", OpenApiTypes.STR, description=(
        "Campo de orden, `-` para descendente; varios separados por coma: " + ", ".join(CAMPOS_ORDEN) + ". "
        "Los nulos al final y desempate por `id`. Sin él (o con un campo fuera de la lista), más "
        "reciente primero."
    )),
)


class BusquedaPackingsFilter(BusquedaSoloListadoFilter):
    """``?search=`` del listado; anota el nombre del operador sólo cuando hay búsqueda."""

    def filter_queryset(self, request, queryset, view):
        if self.get_search_fields(view, request) and self.get_search_terms(request):
            queryset = queryset.annotate(**{CAMPO_OPERADOR_NOMBRE: OPERADOR_NOMBRE})
        return super().filter_queryset(request, queryset, view)


class OrdenamientoPackingsFilter(OrdenamientoPorColumnas):
    rutas = CAMPOS_ORDEN
    anotaciones = {CAMPO_OPERADOR_NOMBRE: OPERADOR_NOMBRE}


def _por_packing(renglones, expr, output_field):
    """Subconsulta escalar sobre los renglones del packing (FK indexada). Nunca un join:
    repetiría el encabezado por renglón y sus totales saldrían inflados."""
    return Coalesce(
        Subquery(
            renglones.filter(packing=OuterRef("pk")).order_by()
            .values("packing").annotate(v=expr).values("v")[:1]
        ),
        Value(0),
        output_field=output_field,
    )


def _despachos_activos():
    """``[{id, guia, guias}]`` de los despachos activos del packing, en la misma
    consulta del listado (las guías por caja, anidadas con su propia subconsulta)."""
    from wms.api.despachos_listado import GUIAS

    return Subquery(
        Despacho.objects.filter(packing=OuterRef("pk"), estado=Despacho.Estado.ACTIVO)
        .annotate(guias_json=Coalesce(GUIAS, Value([], output_field=JSONField())))
        .values("packing")
        .annotate(j=JSONBAgg(JSONObject(id="id", guia="guia", guias="guias_json"), order_by="id"))
        .values("j")[:1],
        output_field=JSONField(),
    )


def ligero(qs):
    """Consulta de ``?vista=lista``: sin precargas del detalle, sólo las columnas que lee
    ``PackingListSerializer`` y ``piezas`` (Σ ``cantidad_empacada`` de todos los
    renglones, también en los packings cancelados)."""
    return (
        qs.prefetch_related(None)
        .select_related(None)
        .select_related("pedido__cliente", "picking", "operador")
        .only(
            "folio", "estado", "numero_cajas", "peso_total", "created_at", "pedido", "picking", "operador",
            "picking__folio",
            "operador__first_name", "operador__last_name", "operador__email",
            "pedido__folio", "pedido__cliente",
            "pedido__cliente_nombre", "pedido__cliente_razon_social", "pedido__cliente_rfc",
            "pedido__cliente__nombre", "pedido__cliente__razon_social", "pedido__cliente__rfc",
        )
        .annotate(piezas=_por_packing(
            PackingDetalle.objects.all(), Sum("cantidad_empacada"),
            DecimalField(max_digits=18, decimal_places=4),
        ), despachos_json=_despachos_activos())
    )


def kpis(qs):
    """Tarjetas de ``PackingView`` en UNA consulta, con la definición de
    ``computePackingKpis`` del front y sin los packings cancelados:

    - ``total_lineas_empacadas``: renglones con ``cantidad_empacada > 0``, sea cual sea
      el estado del renglón.
    - ``total_cajas`` y ``peso_total``: suma de ``numero_cajas`` y ``peso_total`` del
      encabezado (no de ``PackingCaja``).
    """
    datos = (
        qs.prefetch_related(None).select_related(None).order_by()
        .exclude(estado=Estado.CANCELADO)
        .annotate(lineas=_por_packing(
            PackingDetalle.objects.filter(cantidad_empacada__gt=0), Count("id"), IntegerField(),
        ))
        .aggregate(
            total_lineas_empacadas=Coalesce(Sum("lineas"), Value(0)),
            total_cajas=Coalesce(Sum("numero_cajas"), Value(0)),
            peso=Sum("peso_total"),
        )
    )
    # Mismo texto que ``peso_total`` de la fila: con los decimales de la columna.
    peso = datos.pop("peso") or Decimal("0")
    decimales = Packing._meta.get_field("peso_total").decimal_places
    return {**datos, "peso_total": f"{peso:.{decimales}f}"}

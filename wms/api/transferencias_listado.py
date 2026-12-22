"""Listado de traspasos (transferencias) en modo servidor (EC-1038).

``?vista=lista`` (alias: la fila de siempre ya es ligera), filtros, ``?search=``,
``?ordering=`` y ``filtros/``. Todo corre encima del alcance
(``documentos_wms_visibles``, vía ``TransferenciaViewSet.get_queryset``) y sólo en
``ACCIONES_FILTRADAS``: en el detalle (y en ``revertir/``) un parámetro suelto no
cambia nada. Inválidos → 400. Sin ``resumen/``: la pantalla no tiene tarjetas.
"""

from django.db.models import Q
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter

from inventarios.api.listados_estrictos import (
    OrdenamientoPorColumnasEstricto, filtrar_rango_fechas, parametros_listado, valores_param,
)
from inventarios.models import Almacen
from nucleo.kpis import entero_param
from nucleo.listados import BusquedaSoloListadoFilter, nombre_para_mostrar_sql
from wms.models import Transferencia

ACCION_FILTROS = "filtros"
ACCIONES_FILTRADAS = ("list", ACCION_FILTROS)

ESTATUS = tuple(Transferencia.TransferenciaStatus.values)

# ``usuario_nombre`` del serializer (nombre completo o, si queda vacío, el correo).
CAMPO_USUARIO_NOMBRE = "sql_usuario_nombre"
USUARIO_NOMBRE = nombre_para_mostrar_sql("usuario")

CAMPOS_BUSQUEDA = (
    "folio", "almacen_origen__nombre", "almacen_destino__nombre", CAMPO_USUARIO_NOMBRE, "observaciones",
)

# ``?ordering=`` con el nombre de la columna del front → ruta del ORM o anotación.
CAMPOS_ORDEN = {
    "id": "id",
    "folio": "folio",
    "status": "status",
    "fecha_creacion": "fecha_creacion",
    "usuario_nombre": CAMPO_USUARIO_NOMBRE,
    "almacen_origen_nombre": "almacen_origen__nombre",
    "almacen_destino_nombre": "almacen_destino__nombre",
}

PARAMETROS_FILTRO_OPENAPI = (
    OpenApiParameter("status", OpenApiTypes.STR, description=(
        "Uno o varios estatus separados por coma: " + ", ".join(ESTATUS) + "."
    )),
    OpenApiParameter("almacen_origen", OpenApiTypes.INT, description="Id del almacén de origen."),
    OpenApiParameter("almacen_destino", OpenApiTypes.INT, description="Id del almacén de destino."),
    OpenApiParameter("almacen", OpenApiTypes.INT, description="Id de almacén, de origen o de destino."),
    OpenApiParameter("usuario", OpenApiTypes.INT, description="Id del usuario que hizo el traspaso."),
    OpenApiParameter("fecha_desde", OpenApiTypes.DATE, description="Alta desde (AAAA-MM-DD, hora de México)."),
    OpenApiParameter("fecha_hasta", OpenApiTypes.DATE, description="Alta hasta (AAAA-MM-DD, hora de México), inclusive."),
)
# Lo único que admiten el listado y ``filtros/`` (#1708): otro nombre → 400.
PARAMETROS_LISTADO = parametros_listado(PARAMETROS_FILTRO_OPENAPI)
PARAMETROS_LISTADO_OPENAPI = (
    OpenApiParameter("vista", OpenApiTypes.STR, enum=["lista"], description=(
        "`lista`: la misma fila ligera de siempre (alias). Otro valor → 400."
    )),
    OpenApiParameter("search", OpenApiTypes.STR, description=(
        "Contiene, en el folio, el nombre del almacén de origen o destino, el nombre del usuario "
        "o las observaciones. Varias palabras: cada una debe coincidir en algún campo."
    )),
    OpenApiParameter("ordering", OpenApiTypes.STR, description=(
        "Campo de orden, `-` para descendente; varios separados por coma: " + ", ".join(CAMPOS_ORDEN)
        + ". Nulos al final y desempate por `id`. Sin él, más reciente primero. Otro campo → 400."
    )),
)


def filtrar(request, qs):
    """``status`` (varios por coma), ``almacen_origen``, ``almacen_destino``, ``almacen``
    (cualquiera de los dos lados), ``usuario`` y ``fecha_desde``/``fecha_hasta`` sobre
    ``fecha_creacion``. Inválidos → 400."""
    estatus = valores_param(
        request, "status", frozenset(ESTATUS), "Estatus inexistente. Admite: " + ", ".join(ESTATUS) + ".",
    )
    if estatus is not None:
        qs = qs.filter(status__in=estatus)
    for nombre in ("almacen_origen", "almacen_destino", "usuario"):
        valor = entero_param(request, nombre, positivo=True)
        if valor is not None:
            qs = qs.filter(**{f"{nombre}_id": valor})
    almacen = entero_param(request, "almacen", positivo=True)
    if almacen is not None:
        qs = qs.filter(Q(almacen_origen_id=almacen) | Q(almacen_destino_id=almacen))
    return filtrar_rango_fechas(request, qs, "fecha_creacion")


class BusquedaTransferenciasFilter(BusquedaSoloListadoFilter):
    """``?search=`` del listado; anota el nombre del usuario sólo cuando hay búsqueda."""

    def filter_queryset(self, request, queryset, view):
        if self.get_search_fields(view, request) and self.get_search_terms(request):
            queryset = queryset.annotate(**{CAMPO_USUARIO_NOMBRE: USUARIO_NOMBRE})
        return super().filter_queryset(request, queryset, view)


class OrdenamientoTransferenciasFilter(OrdenamientoPorColumnasEstricto):
    rutas = CAMPOS_ORDEN
    anotaciones = {CAMPO_USUARIO_NOMBRE: USUARIO_NOMBRE}


def catalogos_filtros(qs):
    """Almacenes (de origen o destino), usuarios y estatus presentes en el conjunto
    (con los filtros, sin ``search``): 3 consultas."""
    qs = qs.order_by().select_related(None).prefetch_related(None)
    almacenes = Almacen.objects.filter(
        Q(pk__in=qs.values("almacen_origen_id")) | Q(pk__in=qs.values("almacen_destino_id"))
    ).values("id_almacen", "nombre")
    usuarios = qs.values("usuario_id").annotate(nombre=USUARIO_NOMBRE).values("usuario_id", "nombre").distinct()
    presentes = set(qs.values_list("status", flat=True).distinct())
    return {
        "almacenes": sorted(
            ({"id": a["id_almacen"], "nombre": a["nombre"]} for a in almacenes),
            key=lambda a: ((a["nombre"] or "").upper(), a["id"]),
        ),
        "usuarios": sorted(
            ({"id": u["usuario_id"], "nombre": u["nombre"]} for u in usuarios),
            key=lambda u: ((u["nombre"] or "").upper(), u["id"]),
        ),
        "estatus": [e for e in ESTATUS if e in presentes],
    }

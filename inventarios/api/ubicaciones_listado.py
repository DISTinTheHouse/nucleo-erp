"""Listado de ubicaciones en modo servidor (EC-1038).

``?vista=lista`` (alias: la fila ya es ligera), filtros, ``?search=``, ``?ordering=``
y ``filtros/``, encima del alcance de ``UbicacionViewSet.get_queryset`` y sólo en
``ACCIONES_FILTRADAS``: en el detalle y las escrituras un parámetro suelto no cambia
nada. Inválidos → 400.

Los formularios de alta de movimiento y traspaso leen la lista completa sin ``limit``
(arreglo plano): ``?almacen=X&estatus=ACTIVO`` les da sólo lo que necesitan, con la
misma forma.
"""

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter

from inventarios.models import Almacen, EstatusUbicacion, TipoUbicacion
from nucleo.kpis import entero_param
from nucleo.models import Sucursal

from .listados_estrictos import OrdenamientoPorColumnasEstricto, parametros_listado, valores_param

ACCION_FILTROS = "filtros"
ACCIONES_FILTRADAS = ("list", ACCION_FILTROS)

ESTATUS = tuple(EstatusUbicacion.values)
TIPOS = tuple(TipoUbicacion.values)

CAMPOS_BUSQUEDA = ("pasillo", "rack", "nivel", "posicion", "almacen__nombre")

# ``?ordering=`` con el nombre de la columna → ruta del ORM. ``id`` es el desempate de
# ``OrdenamientoEstableFilter``; aquí la PK es ``id_ubicacion``.
CAMPOS_ORDEN = {
    "id": "id_ubicacion",
    "id_ubicacion": "id_ubicacion",
    "almacen_nombre": "almacen__nombre",
    "pasillo": "pasillo",
    "rack": "rack",
    "nivel": "nivel",
    "posicion": "posicion",
    "estatus": "estatus",
    "tipo_ubicacion": "tipo_ubicacion",
    "created_at": "created_at",
}

PARAMETROS_FILTRO_OPENAPI = (
    OpenApiParameter("almacen", OpenApiTypes.INT, description="Id del almacén."),
    OpenApiParameter("estatus", OpenApiTypes.STR, description=(
        "Uno o varios separados por coma: " + ", ".join(ESTATUS) + "."
    )),
    OpenApiParameter("tipo_ubicacion", OpenApiTypes.STR, description=(
        "Uno o varios separados por coma: " + ", ".join(TIPOS) + "."
    )),
    OpenApiParameter("sucursal", OpenApiTypes.INT, description="Id de la sucursal del almacén."),
)
# Lo único que admiten el listado y ``filtros/`` (#1708): otro nombre → 400.
PARAMETROS_LISTADO = parametros_listado(PARAMETROS_FILTRO_OPENAPI)
PARAMETROS_LISTADO_OPENAPI = (
    OpenApiParameter("vista", OpenApiTypes.STR, enum=["lista"], description=(
        "`lista`: la misma fila de siempre (alias). Otro valor → 400."
    )),
    OpenApiParameter("search", OpenApiTypes.STR, description=(
        "Contiene, en pasillo, rack, nivel, posición o el nombre del almacén. Varias palabras: "
        "cada una debe coincidir en algún campo."
    )),
    OpenApiParameter("ordering", OpenApiTypes.STR, description=(
        "Campo de orden, `-` para descendente; varios separados por coma: " + ", ".join(CAMPOS_ORDEN)
        + ". Nulos al final y desempate por `id_ubicacion`. Sin él, más reciente primero. Otro campo → 400."
    )),
)


def filtrar(request, qs):
    """``almacen``, ``estatus`` y ``tipo_ubicacion`` (varios por coma) y ``sucursal``
    (la del almacén). Inválidos → 400."""
    for nombre, validos in (("estatus", ESTATUS), ("tipo_ubicacion", TIPOS)):
        valores = valores_param(
            request, nombre, frozenset(validos), f"Valor inexistente. Admite: {', '.join(validos)}.",
        )
        if valores is not None:
            qs = qs.filter(**{f"{nombre}__in": valores})
    almacen = entero_param(request, "almacen", positivo=True)
    if almacen is not None:
        qs = qs.filter(almacen_id=almacen)
    sucursal = entero_param(request, "sucursal", positivo=True)
    if sucursal is not None:
        qs = qs.filter(almacen__sucursal_id=sucursal)
    return qs


class OrdenamientoUbicacionesFilter(OrdenamientoPorColumnasEstricto):
    rutas = CAMPOS_ORDEN


def catalogos_filtros(qs):
    """Almacenes, sucursales, estatus y tipos presentes en el conjunto (con los filtros,
    sin ``search``): 4 consultas."""
    qs = qs.order_by().select_related(None)
    almacenes = Almacen.objects.filter(pk__in=qs.values("almacen_id")).values("id_almacen", "nombre")
    sucursales = Sucursal.objects.filter(pk__in=qs.values("almacen__sucursal_id")).values("id_sucursal", "nombre")
    presentes = set(qs.values_list("estatus", "tipo_ubicacion").distinct())
    return {
        "almacenes": sorted(
            ({"id": a["id_almacen"], "nombre": a["nombre"]} for a in almacenes),
            key=lambda a: ((a["nombre"] or "").upper(), a["id"]),
        ),
        "sucursales": sorted(
            ({"id": s["id_sucursal"], "nombre": s["nombre"]} for s in sucursales),
            key=lambda s: ((s["nombre"] or "").upper(), s["id"]),
        ),
        "estatus": [e for e in ESTATUS if any(p[0] == e for p in presentes)],
        "tipos_ubicacion": [t for t in TIPOS if any(p[1] == t for p in presentes)],
    }


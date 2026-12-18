"""Contrato de los ``selector/`` (EC-886): ``q``, ``limit``, ``offset`` e ``ids``, siempre
paginado con ``{count, next, previous, results}``. Lo comparten los de catálogo
(productos y variantes) y los de WMS (pickings y packings, EC-987)."""

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter

from nucleo.kpis import (
    DIGITOS_MAXIMOS, ENTERO_MAXIMO, ESPACIOS_ASCII, MENSAJE_ENTERO, entero_estricto, error_de_parametro, vacio,
)
from nucleo.listados import PaginacionOpcionalLimitOffset

PARAM_Q = OpenApiParameter(
    "q", OpenApiTypes.STR, OpenApiParameter.QUERY,
    description="Búsqueda por subcadena, sin distinguir mayúsculas.",
)

PARAM_ACTIVO = OpenApiParameter(
    "activo", OpenApiTypes.STR, OpenApiParameter.QUERY, enum=["true", "false", "todos"],
    description=(
        "Sin él o `true`, sólo activos; `false`, sólo inactivos; `todos`, ambos. "
        "`1`/`0` equivalen a `true`/`false`. Con `ids` no aplica."
    ),
)

# Palabras de ``q`` que se buscan (EC-1141): cada una agrega un ``OR`` de ``icontains``
# por columna, así que un ``q`` de miles de palabras armaba una consulta enorme.
TOPE_PALABRAS_Q = 10


def palabras_q(q):
    """Las primeras ``TOPE_PALABRAS_Q`` palabras de ``q`` (``q_param``); el resto se ignora."""
    return q.split()[:TOPE_PALABRAS_Q]


def activo_param(request):
    """``?activo=`` de los selectores de clientes y usuarios y, a través de ``filtro_activo``,
    de los de RH y del listado de tallas (#1831), con los valores y el 400 de EC-1036: sin
    él, ``true`` o ``1`` → ``True`` (sólo activos, como EC-886); ``false``/``0`` → ``False``;
    ``todos`` → ``None`` (sin filtro)."""
    valor = (request.query_params.get("activo") or "").strip().lower()
    if valor == "todos":
        return None
    if valor in ("", "true", "1"):
        return True
    if valor in ("false", "0"):
        return False
    raise error_de_parametro("activo", "Debe ser true, false o todos.")


class PaginacionSelector(PaginacionOpcionalLimitOffset):
    """``selector/`` (EC-886) siempre pagina: sin ``?limit=`` usa ``default_limit``.
    Mismas reglas que la paginación opcional (400 con valores inválidos, tope 500).
    50 es el tamaño por defecto de la otra paginación opcional del ERP
    (``produccion.api.views.PaginacionOpcional``); el selector puede pedir más."""

    default_limit = 50

    def get_limit(self, request):
        # Con ``?ids=`` y sin ``?limit=``, una sola página con todos los pedidos
        # (``TOPE_IDS_SELECTOR`` como máximo): el selector resuelve la etiqueta de
        # todo lo ya elegido aunque pase de 50. Un ``limit`` explícito manda.
        if vacio(request.query_params.get(self.limit_query_param)):
            ids = ids_param(request)
            if ids is not None:
                return len(ids)
        return super().get_limit(request)


# Tope de ``?ids=`` en ``selector/``: el mismo que ``limit``, una página llena.
TOPE_IDS_SELECTOR = PaginacionSelector.max_limit


def q_param(request, nombre="q"):
    """``?q=`` (u otro texto de búsqueda, ``nombre``) sin espacios alrededor; ausente o
    vacío → ``""``. Un byte NUL es 400 con la clave ``nombre``: PostgreSQL no lo acepta
    en un texto y la consulta terminaba en 500 (EC-987, #1577)."""
    q = (request.query_params.get(nombre) or "").strip()
    if "\x00" in q:
        raise error_de_parametro(nombre, "No se permiten caracteres nulos.")
    return q


def id_de_busqueda(q):
    """El id que ``q`` también busca (#1864, #1863): el "#<id>" que el front pinta para un
    pedido sin folio o una cotización. Un ``#`` inicial opcional (con espacios ASCII
    después) y luego sólo dígitos ASCII, con o sin ceros a la izquierda, dentro de un
    bigint positivo; otra cosa → ``None``, nunca una excepción: ``q`` sigue buscando como
    texto y el id sólo se suma con OR, sobre el queryset ya acotado.

    ``str.isdigit`` acepta "²" o "١٢", que ``int()`` rechaza: por eso ASCII. Los ceros se
    quitan antes del ``int()``, que con más de 4300 dígitos lanza ``ValueError`` (500)."""
    texto = q or ""
    if texto.startswith("#"):
        texto = texto[1:].lstrip(ESPACIOS_ASCII)
    if not (texto.isascii() and texto.isdigit()):
        return None
    texto = texto.lstrip("0")
    if not texto or len(texto) > DIGITOS_MAXIMOS:
        return None
    numero = int(texto)
    return numero if numero <= ENTERO_MAXIMO else None


def ids_param(request):
    """``?ids=1,2,3`` de ``selector/`` (EC-886); ausente o vacío → ``None``.

    Se parsea una vez por petición y se guarda en el ``request``: la acción, el
    queryset y ``PaginacionSelector.get_limit`` leen el mismo resultado."""
    if not hasattr(request, "_ids_selector"):
        request._ids_selector = _parsear_ids(request)
    return request._ids_selector


def _parsear_ids(request):
    """Cada id con el parser estricto de EC-829 (``entero_estricto``, positivo): un
    token inválido o vacío (``1,,2``) es 400, y también más de ``TOPE_IDS_SELECTOR``."""
    crudo = request.query_params.get("ids")
    if vacio(crudo):
        return None
    return ids_de_tokens(crudo.split(","), "ids")


def ids_de_tokens(tokens, nombre):
    """Ids enteros positivos (``entero_estricto``) de ``tokens``, con 400 bajo la clave
    ``nombre`` si alguno es inválido o vacío o si pasan de ``TOPE_IDS_SELECTOR``."""
    if len(tokens) > TOPE_IDS_SELECTOR:
        raise error_de_parametro(nombre, f"Máximo {TOPE_IDS_SELECTOR} ids.")
    ids = [entero_estricto(token, nombre, positivo=True) for token in tokens]
    if None in ids:
        raise error_de_parametro(nombre, MENSAJE_ENTERO)
    return ids


def ids_filtro(request, nombre):
    """Filtro por FK (EC-896): ``?{nombre}=3``, ``?{nombre}=1,3`` o repetido
    (``?{nombre}=1&{nombre}=3``). Ausente o vacío → ``None`` (sin filtro, como
    ``entero_param``); un token inválido o vacío (``1,``) → 400; tope
    ``TOPE_IDS_SELECTOR``. No comprueba que los ids existan: el queryset ya está
    acotado a la empresa, así que un id ajeno responde igual que uno inexistente.
    Lo usan los filtros del catálogo y ``sucursal`` de ``hr/empleados/selector/`` (#1671)."""
    crudos = [crudo for crudo in request.query_params.getlist(nombre) if not vacio(crudo)]
    if not crudos:
        return None
    return ids_de_tokens([token for crudo in crudos for token in crudo.split(",")], nombre)


def respuesta_selector(view, qs, serializer_class):
    # ``view.paginator`` es ``PaginacionSelector`` (``pagination_class`` de la acción).
    pagina = view.paginate_queryset(qs)
    return view.get_paginated_response(serializer_class(pagina, many=True).data)


class PaginacionSelectorPadron(PaginacionSelector):
    """``PaginacionSelector`` de ``hr/empleados/selector/`` y ``hr/puestos/selector/``
    (#1670): ``?limit=all`` (sin distinguir mayúsculas) regresa todas las filas que
    cumplen los filtros (la empresa activa, ``q``, ``ids``, ``activo``...) en una sola
    página y UNA consulta, sin el ``COUNT``: ``{count, next: null, previous: null,
    results}`` con ``count`` = filas; más de ``TOPE_TODOS`` es 400 en ``limit``. Con ``offset`` mayor a 0 es 400: no hay más
    páginas. Un ``limit`` numérico, como ``PaginacionSelector`` (50 por defecto, máx.
    500; ``0`` o ``todo`` son 400). Los demás selectores no lo aceptan."""

    TODOS = "all"
    # Tope de seguridad de ``limit=all`` (#1933), muy por encima del padrón (1,201
    # empleados al 2026-12): nunca se recorta en silencio, al pasarse es 400 en
    # ``limit``. Se detecta leyendo como máximo TOPE_TODOS + 1 filas, sin ``COUNT``.
    TOPE_TODOS = 5000

    def paginate_queryset(self, queryset, request, view=None):
        if (request.query_params.get(self.limit_query_param) or "").strip().lower() != self.TODOS:
            return super().paginate_queryset(queryset, request, view)
        if self.get_offset(request):
            raise error_de_parametro(self.offset_query_param, "No aplica con limit=all.")
        self.request = request
        filas = list(queryset[:self.TOPE_TODOS + 1])
        if len(filas) > self.TOPE_TODOS:
            raise error_de_parametro(self.limit_query_param, (
                f"Hay más de {self.TOPE_TODOS:,} filas: acota con q, activo o sucursal, "
                "o pagina con un limit numérico y offset."
            ))
        # Una sola página: ``get_paginated_response`` deja ``next`` y ``previous`` en ``null``.
        self.count = self.limit = len(filas)
        self.offset = 0
        return filas

    def get_schema_operation_parameters(self, view):
        parametros = super().get_schema_operation_parameters(view)
        for parametro in parametros:
            if parametro["name"] == self.limit_query_param:
                parametro["schema"] = {"oneOf": [
                    {"type": "integer", "minimum": 1}, {"type": "string", "enum": [self.TODOS]},
                ]}
                parametro["description"] = (
                    "Filas por página (50 por defecto, máx. 500) o `all`: todas las que cumplen "
                    f"los filtros en una sola página (con `all`, `offset` no aplica). Con más de "
                    f"{self.TOPE_TODOS:,} filas, `all` es 400 en `limit` (nunca recorta)."
                )
        return parametros


def filtro_activo(request):
    """El ``dict`` del ``filter`` con la regla de ``activo_param`` (#1831): sin él, ``true``
    o ``1``, sólo activos; ``false``/``0``, sólo inactivos; ``todos``, sin filtro (``{}``);
    otro valor → 400. Lo usan los selectores de RH y el listado de tallas."""
    activo = activo_param(request)
    return {} if activo is None else {"activo": activo}

"""Piezas de los listados paginados por servidor (#863): paginación opcional,
``?ordering=`` con desempate estable, los filtros comunes de Compras y los rangos
``*_min``/``*_max``."""
from django.core.exceptions import FieldDoesNotExist
from django.db.models import CharField, F, Func, Value
from django.db.models.functions import Coalesce, Concat, NullIf
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import PolymorphicProxySerializer, inline_serializer
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from rest_framework.filters import OrderingFilter, SearchFilter
from rest_framework.pagination import LimitOffsetPagination

from nucleo.kpis import entero_param, error_de_parametro, rango_fechas, validar_parametros


# Lo que ``str.strip()`` quita en la práctica (espacio, tabulador, saltos de línea,
# tabulador vertical, avance de página): ``TRIM`` de SQL sólo quita espacios, y un
# nombre de puro tabulador ordenaba distinto de la etiqueta que pinta Python (EC-1081).
ESPACIOS_STRIP = " \t\n\r\x0b\x0c"


def nombre_para_mostrar_sql(relacion):
    """Gemela SQL de ``ventas.utils.helpers.nombre_para_mostrar`` (#1262): nombre
    completo del usuario en ``relacion`` (``"operador"``, ``"cotizacion__vendedor"``)
    o, si queda vacío, su correo; ``None`` si no hay usuario. ``""`` = el propio
    ``Usuario``. Única copia de la regla para anotar, ordenar y buscar en los listados."""
    prefijo = f"{relacion}__" if relacion else ""
    return Coalesce(
        NullIf(
            Func(
                Concat(
                    Coalesce(F(f"{prefijo}first_name"), Value("")),
                    Value(" "),
                    Coalesce(F(f"{prefijo}last_name"), Value("")),
                ),
                Value(ESPACIOS_STRIP),
                function="BTRIM",
                output_field=CharField(),
            ),
            Value(""),
        ),
        F(f"{prefijo}email"),
        output_field=CharField(),
    )


def nombre_para_mostrar_usuario(usuario):
    """Gemela Python de ``nombre_para_mostrar_sql`` (#1380): nombre completo del
    usuario o, si no tiene first/last name, su correo; ``None`` sin usuario.
    Única copia de la regla para los serializers de producción, WMS y compras."""
    return (usuario.get_full_name().strip() or usuario.email) if usuario else None


def recortar(qs, tope):
    """``(filas, ¿quedaron más?)``: pide una fila extra en lugar de contar (#818)."""
    filas = list(qs[:tope + 1])
    return filas[:tope], len(filas) > tope


class BusquedaSoloListadoFilter(SearchFilter):
    """``SearchFilter`` que sólo busca en acciones sin ``{id}`` (``list``, ``kpis``,
    ``exportar``...). ``get_object()`` también pasa por los filter backends: con el
    ``SearchFilter`` de DRF, un ``?search=`` suelto en el detalle (``retrieve``,
    ``update``, ``destroy`` o ``@action(detail=True)``) sacaba el registro del
    queryset y respondía 404 sobre un registro visible (#1261)."""

    def get_search_fields(self, view, request):
        if getattr(view, "detail", False):
            return None
        return super().get_search_fields(view, request)

    def get_schema_operation_parameters(self, view):
        """Sin ``search_fields`` el filtro no busca nada: no se publica ``search`` en el
        OpenAPI (#1587, #1596; antes salía en vistas donde no tenía efecto, #839, #1501)."""
        if not getattr(view, "search_fields", None):
            return []
        return super().get_schema_operation_parameters(view)


class PaginacionOpcionalLimitOffset(LimitOffsetPagination):
    """Sin ``?limit=`` regresa la lista completa, como antes; con él,
    ``{count, next, previous, results}``. ``limit`` se topa en ``max_limit``.

    ``limit`` que no es entero positivo u ``offset`` negativo o no entero → 400
    (#950). DRF los trata como ausentes: el cliente pedía una página y recibía
    la lista completa, sin tope y con otra forma (arreglo en vez de
    ``{count, results}``). Vacíos cuentan como ausentes, igual que en
    ``entero_param``."""

    max_limit = 500

    def get_limit(self, request):
        valor = (request.query_params.get(self.limit_query_param) or "").strip()
        if not valor:
            return self.default_limit
        try:
            limit = int(valor)
        except ValueError:
            limit = 0
        if limit <= 0:
            raise error_de_parametro(self.limit_query_param, "Debe ser un entero positivo.")
        return min(limit, self.max_limit) if self.max_limit else limit

    def get_offset(self, request):
        valor = (request.query_params.get(self.offset_query_param) or "").strip()
        if not valor:
            return 0
        try:
            offset = int(valor)
        except ValueError:
            offset = -1
        if offset < 0:
            raise error_de_parametro(self.offset_query_param, "Debe ser un entero mayor o igual a 0.")
        return offset


class OrdenamientoEstableFilter(OrderingFilter):
    """``?ordering=`` con ``campo_desempate`` (``id`` por omisión) como último
    desempate: sin él, las filas con el mismo valor se repiten o se pierden entre
    páginas con ``offset``. El desempate sigue la dirección del primer campo y no
    se agrega si ya viene un término único (``id``, ``pk`` o el desempate)."""

    campo_desempate = "id"

    def get_ordering(self, request, queryset, view):
        ordering = super().get_ordering(request, queryset, view)
        unicos = {"id", "pk", self.campo_desempate}
        if ordering and not any(campo.lstrip("-") in unicos for campo in ordering):
            desempate = self.campo_desempate
            ordering = [*ordering, f"-{desempate}" if ordering[0].startswith("-") else desempate]
        return ordering


class OrdenamientoPorCodigoFilter(OrdenamientoEstableFilter):
    """``OrdenamientoEstableFilter`` que desempata por ``codigo`` (único), para los
    catálogos SAT cuya PK no se llama ``id`` (prod-serv y unidades, #1834)."""

    campo_desempate = "codigo"


class PaginacionOpcionalDocumentada(PaginacionOpcionalLimitOffset):
    """``PaginacionOpcionalLimitOffset`` con el schema real (EC-886): sin ``?limit=``
    el arreglo plano de siempre; con él, ``{count, next, previous, results}``.
    drf-spectacular documentaba sólo el sobre."""

    def get_paginated_response_schema(self, schema):
        return {
            "oneOf": [schema, super().get_paginated_response_schema(schema)],
            "description": "Arreglo plano sin ``limit``; sobre paginado con ``limit``.",
        }


def respuesta_listado_paginable(nombre, completa, ligera):
    """Respuesta OpenAPI de un listado con filas completas o ligeras, cada una como
    arreglo (sin ``limit``) o como página (con ``limit``). Componentes
    ``{nombre}Listado`` y ``{nombre}Pagina{Completa,Ligera}`` (EC-986, EC-1025)."""

    def pagina(sufijo, fila):
        return inline_serializer(f"{nombre}Pagina{sufijo}", {
            "count": serializers.IntegerField(),
            "next": serializers.URLField(allow_null=True),
            "previous": serializers.URLField(allow_null=True),
            "results": fila(many=True),
        })

    # ``many=False`` y sin discriminador: cada forma ya dice si es arreglo o página.
    return PolymorphicProxySerializer(
        component_name=f"{nombre}Listado",
        serializers=[
            completa(many=True), ligera(many=True), pagina("Completa", completa), pagina("Ligera", ligera),
        ],
        resource_type_field_name=None,
        many=False,
    )


class ListadoPaginableMixin:
    # ``?limit=&offset=`` opcional en el listado (EC-1025): sin ``limit`` responde el
    # arreglo plano de siempre, así que quien no pagina no nota nada; con él, una página
    # ``{count, next, previous, results}`` (tope ``max_limit``). ``?ordering=`` desempata
    # por ``id`` para que las páginas no repitan ni pierdan filas.
    #
    # Sólo para viewsets cuyo orden por defecto ya es estable (termina en ``id``): el
    # arreglo sin ``limit`` conserva su orden.
    #
    # Comentario y no docstring: drf-spectacular toma el primer docstring del MRO como
    # descripción de cada operación del viewset, y éste taparía el del viewset.

    filter_backends = [DjangoFilterBackend, BusquedaSoloListadoFilter, OrdenamientoEstableFilter]

    @property
    def pagination_class(self):
        # Sólo ``list``: las acciones que responden arreglos (``alta-catalogo``,
        # ``onboarding``...) no paginan, y el OpenAPI no les publica ``limit``/``offset``.
        return PaginacionOpcionalDocumentada if getattr(self, "action", None) == "list" else None


class OrdenamientoNullsAlFinal(OrdenamientoEstableFilter):
    """``OrdenamientoEstableFilter`` con los NULL al final en ambas direcciones
    (EC-826). PostgreSQL los pone primero en DESC: con un campo NULL-able (p. ej.
    ``created_at`` de clientes anteriores a su historial) ``-campo`` encabezaba la
    lista con filas sin valor. Sólo SQL NULL: una cadena vacía es un valor más.

    ``NULLS LAST`` sólo en los términos que pueden ser NULL: en una columna
    NOT NULL (``id``, ``nombre``…) no cambia el resultado y en DESC impide que
    PostgreSQL recorra un btree al revés (eso da ``DESC NULLS FIRST``).

    Lista blanca, desempate y orden por defecto no cambian: sin ``?ordering=``
    válido no hay términos y el queryset conserva el orden de ``get_queryset``."""

    def filter_queryset(self, request, queryset, view):
        ordering = self.get_ordering(request, queryset, view)
        if not ordering:
            return queryset
        return queryset.order_by(*[self._termino(queryset.model, campo) for campo in ordering])

    @staticmethod
    def _termino(modelo, campo):
        nombre = campo.lstrip("-")
        if not _admite_null(modelo, nombre):
            return campo
        return F(nombre).desc(nulls_last=True) if campo.startswith("-") else F(nombre).asc(nulls_last=True)


class OrdenamientoPorColumnas(OrdenamientoNullsAlFinal):
    """``OrdenamientoNullsAlFinal`` con los nombres de columna del front (EC-986):
    ``rutas`` (``{columna: ruta del ORM o anotación}``) traduce la lista blanca de la
    vista, y ``anotaciones`` (``{alias: expresión}``) se agregan sólo cuando el orden
    las pide."""

    rutas = {}
    anotaciones = {}

    def get_rutas(self, request, view):
        """``{columna: ruta}`` de esta petición; por omisión, ``rutas`` de la clase."""
        return self.rutas

    def get_anotaciones(self, request, view):
        """``{alias: expresión}`` de esta petición (EC-1063): una subclase la arma por
        petición cuando la expresión depende del momento (``timezone.now()``) o de la
        vista. Por omisión, ``anotaciones`` de la clase."""
        return self.anotaciones

    def get_ordering(self, request, queryset, view):
        ordering = super().get_ordering(request, queryset, view)
        if not ordering:
            return ordering
        rutas = self.get_rutas(request, view)
        signos = {}
        for campo in ordering:
            nombre = campo.lstrip("-")
            # Manda la primera aparición de cada ruta; repetirla no ordena nada.
            signos.setdefault(rutas.get(nombre, nombre), "-" if campo.startswith("-") else "")
        return [f"{signo}{ruta}" for ruta, signo in signos.items()]

    def filter_queryset(self, request, queryset, view):
        pedidas = {campo.lstrip("-") for campo in self.get_ordering(request, queryset, view) or ()}
        anotaciones = {
            alias: expr for alias, expr in self.get_anotaciones(request, view).items() if alias in pedidas
        }
        if anotaciones:
            queryset = queryset.annotate(**anotaciones)
        return super().filter_queryset(request, queryset, view)


def validar_ordering(request, view, nombre="ordering"):
    """400 si ``?ordering=`` trae un campo fuera de ``view.ordering_fields`` (EC-1038).

    Quita a lo sumo un ``-``, como ``OrderingFilter``: con ``lstrip("-")``, ``--campo``
    pasaba aquí y DRF lo descartaba en silencio (200 con el orden por omisión, #1782).
    """
    valor = request.query_params.get(nombre)
    if not valor:
        return
    campos = [c.strip() for c in valor.split(",") if c.strip()]
    permitidos = set(view.ordering_fields)
    invalidos = [c for c in campos if (c[1:] if c.startswith("-") else c) not in permitidos]
    if not campos or invalidos:
        raise error_de_parametro(
            nombre,
            f"Campo de orden inválido: {', '.join(invalidos) or valor}. "
            f"Admite: {', '.join(view.ordering_fields)} (con - para descendente).",
        )


class OrdenamientoPorColumnasEstricto(OrdenamientoPorColumnas):
    """``OrdenamientoPorColumnas`` (nulos al final, desempate por ``id``, nombres de
    columna del front) que responde 400 si ``?ordering=`` trae un campo fuera de
    ``ordering_fields`` de la vista. Sólo valida en acciones sin ``{id}``: en el
    detalle el parámetro no ordena nada (EC-1038; aquí desde EC-1063)."""

    def get_ordering(self, request, queryset, view):
        if not getattr(view, "detail", False):
            validar_ordering(request, view, self.ordering_param)
        return super().get_ordering(request, queryset, view)


class OrdenamientoDeVista(OrdenamientoPorColumnasEstricto):
    """Ordenamiento estricto configurado por la vista (EC-1063), para listados con
    columnas calculadas que dependen de la vista o de la petición:

    - ``ordering_fields``: los nombres públicos (lista blanca curada; otro → 400).
    - ``ordering_rutas``: ``{nombre: ruta del ORM o alias}``; sin entrada, el nombre.
    - ``get_ordering_anotaciones(request)``: ``{alias: expresión}``; cada una se
      anota sólo si el orden la pide.
    - ``ordering_desempate``: término fijo al final (``-id``; ``-pk`` donde la PK no
      se llama ``id``), en lugar del ``id`` en la dirección del primer campo; o
      varios (el orden por omisión de la vista), sin repetir los ya pedidos.
    - ``ordering_invertidas``: rutas que ordenan al revés de su nombre (``dias_en_estatus``
      sale de una fecha: más días = fecha anterior).

    Sin ``?ordering=`` no toca el queryset: conserva el orden de ``get_queryset``.
    Sólo ordena (y valida) el ``list``: en el detalle y en las acciones el parámetro
    no aplica, y sus anotaciones pueden depender de lo que sólo anota el listado."""

    def filter_queryset(self, request, queryset, view):
        if getattr(view, "action", None) != "list":
            return queryset
        return super().filter_queryset(request, queryset, view)

    def get_rutas(self, request, view):
        return getattr(view, "ordering_rutas", {})

    def get_anotaciones(self, request, view):
        construir = getattr(view, "get_ordering_anotaciones", None)
        return construir(request) if construir else {}

    def get_ordering(self, request, queryset, view):
        ordering = super().get_ordering(request, queryset, view)
        if not ordering:
            return ordering
        desempate = getattr(view, "ordering_desempate", "-id")
        desempates = [desempate] if isinstance(desempate, str) else list(desempate)
        invertidas = getattr(view, "ordering_invertidas", ())
        terminos = []
        for campo in ordering:
            ruta = campo.lstrip("-")
            if ruta in ("id", "pk"):
                continue
            if ruta in invertidas:
                campo = ruta if campo.startswith("-") else f"-{ruta}"
            terminos.append(campo)
        usadas = {t.lstrip("-") for t in terminos}
        return [*terminos, *[d for d in desempates if d.lstrip("-") not in usadas]]


class ListadoEstrictoMixin:
    # Listado estricto (#1748, EC-1063): un parámetro que el ``list`` no soporta →
    # 400 ``{"parametros": [...]}`` (``validar_parametros``) en vez de responder como si
    # no existiera. Sólo ``list``: detalle y acciones conservan su contrato. Cada
    # viewset declara ``parametros_listado`` (sus filtros); ``format`` siempre pasa.
    #
    # Comentario y no docstring: drf-spectacular toma el primer docstring del MRO.

    parametros_listado = frozenset()

    def get_parametros_listado(self):
        return set(self.parametros_listado)

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if getattr(self, "action", None) == "list":
            validar_parametros(request, self.get_parametros_listado())


def _admite_null(modelo, ruta):
    """``True`` si ``ruta`` (``campo`` o ``fk__campo``) puede valer NULL en la
    consulta: algún campo del camino es ``null=True`` (las relaciones inversas
    lo son) o es M2M (join externo). Lo que no resuelve a un campo del modelo
    (una anotación) cuenta como NULL-able: ``NULLS LAST`` nunca está de más."""
    try:
        for parte in ruta.split("__"):
            campo = modelo._meta.pk if parte == "pk" else modelo._meta.get_field(parte)
            if campo.null or campo.many_to_many:
                return True
            modelo = campo.related_model
            if modelo is None:
                break
    except FieldDoesNotExist:
        return True
    return False


def estatus_param(request, estatus_validos, nombre="estatus"):
    """``?estatus=3`` o ``?estatus=3,4`` (EC-782) → lista de enteros; vacío → ``None``.
    Un valor no entero → 400 como ``entero_param``; uno fuera de ``estatus_validos``
    → 400 ``Estatus inexistente.``, igual que cuando sólo se aceptaba uno."""
    valor = (request.query_params.get(nombre) or "").strip()
    if not valor:
        return None
    try:
        lista = [int(parte) for parte in valor.split(",") if parte.strip()]
    except ValueError:
        raise error_de_parametro(nombre, "Debe ser un entero válido.")
    if not lista:
        raise error_de_parametro(nombre, "Debe ser un entero válido.")
    if any(e not in estatus_validos for e in lista):
        raise error_de_parametro(nombre, "Estatus inexistente.")
    return lista


def filtrar_listado_compras(request, qs, estatus_validos, campo_fecha):
    """``?estatus`` (uno o varios separados por coma, EC-782), ``?proveedor``,
    ``?sucursal`` y ``?fecha_desde``/``?fecha_hasta`` (sobre ``campo_fecha``) de los
    listados de OC y recepciones. Inválidos → 400."""
    estatus = estatus_param(request, estatus_validos)
    if estatus is not None:
        qs = qs.filter(estatus__in=estatus)
    for nombre in ("proveedor", "sucursal"):
        valor = entero_param(request, nombre)
        if valor is not None:
            qs = qs.filter(**{f"{nombre}_id": valor})
    fecha_desde, fecha_hasta = rango_fechas(request)
    if fecha_desde:
        qs = qs.filter(**{f"{campo_fecha}__gte": fecha_desde})
    if fecha_hasta:
        qs = qs.filter(**{f"{campo_fecha}__lte": fecha_hasta})
    return qs


def booleano_param(request, nombre, default):
    """``true``/``false`` (también ``1``/``0``) del query string; vacío → ``default``."""
    valor = (request.query_params.get(nombre) or "").strip().lower()
    if not valor:
        return default
    if valor in ("true", "1"):
        return True
    if valor in ("false", "0"):
        return False
    raise error_de_parametro(nombre, "Debe ser true o false.")


def decimal_param(request, nombre, modelo, campo):
    """Decimal del query param ``nombre`` con la precisión de ``modelo.{campo}``
    (``max_digits``/``decimal_places``: el mismo ``DecimalField`` de DRF que valida
    la escritura); vacío → ``None``. Inválido o fuera de rango → 400 ``{nombre:
    ["mensaje"]}``, como ``entero_param`` y ``booleano_param`` (``error_de_parametro``,
    #1627). Sin el tope, un valor que la columna no puede representar llegaba a
    Postgres y respondía 500."""
    valor = (request.query_params.get(nombre) or "").strip()
    if not valor:
        return None
    campo_modelo = modelo._meta.get_field(campo)
    validador = serializers.DecimalField(
        max_digits=campo_modelo.max_digits, decimal_places=campo_modelo.decimal_places,
    )
    try:
        return validador.run_validation(valor)
    except ValidationError as error:
        detalle = error.detail[0] if isinstance(error.detail, list) else error.detail
        raise error_de_parametro(nombre, detalle)


def filtrar_rango(request, qs, campo, lector=None):
    """``?{campo}_min=`` (inclusivo) y ``?{campo}_max=`` (exclusivo) sobre ``campo``,
    como ``matchesRangeFilter`` del front; un valor NULL no cae en ningún rango.

    ``lector(request, nombre, campo)`` lee y valida cada extremo; por defecto,
    ``decimal_param`` con la precisión de ``qs.model.{campo}``. Para un campo que no
    es del modelo (una anotación) o no es decimal, pasa el tuyo. Lo usan los
    importes del listado de pedidos y los precios del catálogo."""
    if lector is None:
        def lector(request, nombre, campo):
            return decimal_param(request, nombre, qs.model, campo)
    minimo = lector(request, f"{campo}_min", campo)
    maximo = lector(request, f"{campo}_max", campo)
    if minimo is not None:
        qs = qs.filter(**{f"{campo}__gte": minimo})
    if maximo is not None:
        qs = qs.filter(**{f"{campo}__lt": maximo})
    return qs

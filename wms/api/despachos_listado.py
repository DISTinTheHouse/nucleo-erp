"""Listado de despachos en modo servidor (EC-986): ``?vista=lista``, ``?search=``,
``?ordering=``, los filtros de columna y las opciones de ``filtros/`` de WMS › Envíos,
como el de pickings (EC-921).

Todo corre encima del alcance (``DespachoViewSet.get_queryset``) y los filtros sólo en
el listado: en el detalle, ``cancelar/`` o ``entregar/`` un parámetro suelto daría 404
sobre un despacho visible. ``estado`` y ``entregado`` siguen en la vista. El listado
responde 400 ante un parámetro fuera de ``PARAMETROS_LISTADO`` (#1861).
"""

from django.contrib.postgres.aggregates import ArrayAgg, JSONBAgg
from django.db.models import (
    BooleanField, Case, CharField, Count, DateField, DecimalField, ExpressionWrapper, F, Func, IntegerField,
    JSONField,
    OuterRef, Q, Subquery, Sum, Value, When,
)
from django.db.models.functions import Coalesce, Concat, JSONObject, NullIf, Trunc
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter

from nucleo.kpis import entero_param, vacio
from nucleo.listados import (
    BusquedaSoloListadoFilter, OrdenamientoPorColumnas, booleano_param, decimal_param,
)
from nucleo.opciones_filtros import clave_orden, mes_param, opciones_meses
from wms.api.pickings_listado import _valores_param
from wms.models import Despacho, DespachoDetalle, DespachoGuia, PackingDetalle

ACCION_FILTROS = "filtros"

# --- Transporte ------------------------------------------------------------------

TRANSPORTE_PAQUETERIA = "PAQUETERIA"  # con guía y sin paquetería capturada
TRANSPORTE_SIN_DATO = "SIN_DATO"

# Valor de ``?transporte=`` → etiqueta que pinta la columna (``shipmentTransporteLabel``).
TRANSPORTES = {
    Despacho.TipoEnvio.LOCAL.value: "Local",
    **{valor: str(etiqueta) for valor, etiqueta in Despacho.Paqueteria.choices},
    TRANSPORTE_PAQUETERIA: "Paquetería",
    TRANSPORTE_SIN_DATO: "Sin dato",
}

# Guía con texto después de ``trim``: algún carácter que no sea espacio.
CON_GUIA_Q = Q(guia__regex=r"\S")


def _transporte_sql(local, de_paqueteria, con_guia, sin_dato):
    """La regla del transporte, una sola vez para el valor y la etiqueta: local, la
    paquetería, con guía pero sin paquetería, o sin dato."""
    return Case(
        When(tipo_envio=Despacho.TipoEnvio.LOCAL, then=Value(local)),
        *de_paqueteria,
        When(CON_GUIA_Q, then=Value(con_guia)),
        default=Value(sin_dato),
        output_field=CharField(),
    )


# Una paquetería fuera del catálogo se muestra tal cual, como ``get_paqueteria_display``.
_PAQUETERIA_CRUDA = When(~Q(paqueteria=""), then=F("paqueteria"))

TRANSPORTE = _transporte_sql(
    Despacho.TipoEnvio.LOCAL.value, [_PAQUETERIA_CRUDA], TRANSPORTE_PAQUETERIA, TRANSPORTE_SIN_DATO,
)
TRANSPORTE_ETIQUETA = _transporte_sql(
    TRANSPORTES[Despacho.TipoEnvio.LOCAL.value],
    [
        *[When(paqueteria=v, then=Value(TRANSPORTES[v])) for v in Despacho.Paqueteria.values],
        _PAQUETERIA_CRUDA,
    ],
    TRANSPORTES[TRANSPORTE_PAQUETERIA],
    TRANSPORTES[TRANSPORTE_SIN_DATO],
)

# ``nombre_chofer`` en SQL: nombre y apellidos que no estén vacíos, separados por un
# espacio (``CONCAT_WS`` omite los NULL); ``""`` sin chofer.
CHOFER_NOMBRE = Func(
    Value(" "),
    *[NullIf(F(f"chofer__{c}"), Value("")) for c in ("nombre", "apellido_paterno", "apellido_materno")],
    function="CONCAT_WS",
    output_field=CharField(),
)

# --- Totales del contenido -------------------------------------------------------


def _por_despacho(expr, output_field):
    """Subconsulta escalar sobre los renglones del despacho (FK indexada)."""
    return Coalesce(
        Subquery(
            DespachoDetalle.objects.filter(despacho=OuterRef("pk")).order_by()
            .values("despacho").annotate(v=expr).values("v")[:1]
        ),
        Value(0),
        output_field=output_field,
    )


# Σ ``cantidad_empacada`` de los renglones, también en los cancelados.
PIEZAS = _por_despacho(
    Sum("packing_detalle__cantidad_empacada"), DecimalField(max_digits=18, decimal_places=4),
)
LINEAS = _por_despacho(Count("id"), IntegerField())
# ``caja_numero`` distintos; los renglones sin caja no cuentan.
CAJAS = _por_despacho(Count("packing_detalle__caja__numero", distinct=True), IntegerField())

# Guías por caja en la misma consulta del listado: un arreglo JSON por despacho.
GUIAS = Subquery(
    DespachoGuia.objects.filter(despacho=OuterRef("pk"))
    .values("despacho")
    .annotate(j=JSONBAgg(
        JSONObject(caja="caja_id", caja_numero="caja__numero", guia="guia"), order_by="caja__numero",
    ))
    .values("j")[:1],
    output_field=JSONField(),
)

# --- Búsqueda y orden ------------------------------------------------------------

CAMPO_TRANSPORTE_ETIQUETA = "sql_transporte_etiqueta"
CAMPO_CHOFER_NOMBRE = "sql_chofer_nombre"
CAMPO_ORDEN_CLIENTE = "orden_cliente"
CAMPO_ORDEN_SIN_FOLIO = "orden_sin_folio"
CAMPO_ORDEN_TRANSPORTE = "orden_transporte"

CAMPOS_BUSQUEDA = (
    "packing__folio", "packing__pedido__folio", "packing__pedido__cliente__nombre", "guia",
    CAMPO_TRANSPORTE_ETIQUETA, CAMPO_CHOFER_NOMBRE,
)
_ANOTACIONES_BUSQUEDA = {
    CAMPO_TRANSPORTE_ETIQUETA: TRANSPORTE_ETIQUETA,
    CAMPO_CHOFER_NOMBRE: CHOFER_NOMBRE,
}

# ``?ordering=`` con el nombre de la columna del front → ruta del ORM o anotación.
CAMPOS_ORDEN = {
    "id": "id",
    "packing_folio": "packing__folio",
    "fecha_creacion": "created_at",
    "cliente": CAMPO_ORDEN_CLIENTE,
    "transporte": CAMPO_ORDEN_TRANSPORTE,
    "guia": "guia",
    "contenido": "piezas",
}

PARAMETROS_ESTADO_OPENAPI = (
    OpenApiParameter("estado", OpenApiTypes.STR, description=(
        "`ACTIVO` o `CANCELADO`; otro valor se ignora. Un entregado sigue `ACTIVO`."
    )),
)
PARAMETROS_OPENAPI = (
    *PARAMETROS_ESTADO_OPENAPI,
    OpenApiParameter("entregado", OpenApiTypes.STR, enum=["true", "false"], description=(
        "Con o sin `fecha_entrega`. Otro valor → 400."
    )),
    OpenApiParameter("vista", OpenApiTypes.STR, enum=["lista"], description=(
        "`lista`: filas ligeras, sin `despacho_detalle` y con `piezas`, `lineas` y `cajas`. Sin él, "
        "cada fila anida el detalle. No depende de `limit`."
    )),
    OpenApiParameter("search", OpenApiTypes.STR, description=(
        "Contiene, en el folio del packing o del pedido, el nombre del cliente, la guía, el transporte "
        "(`Local`, la paquetería, `Paquetería` o `Sin dato`) o el nombre del chofer. Varias palabras: "
        "cada una debe coincidir en algún campo."
    )),
    OpenApiParameter("mes", OpenApiTypes.STR, description="Mes de alta `AAAA-MM`, en hora de México."),
    OpenApiParameter("cliente", OpenApiTypes.INT, description="Id del cliente del pedido."),
    OpenApiParameter("packing", OpenApiTypes.INT, description=(
        "Id del packing (#1861), entero mayor a 0. `packing_id` es su alias, como en `onboarding/`: "
        "con los dos manda `packing`."
    )),
    OpenApiParameter("packing_id", OpenApiTypes.INT, description="Alias de `packing`."),
    OpenApiParameter("transporte", OpenApiTypes.STR, description=(
        "Uno o varios separados por coma: " + ", ".join(TRANSPORTES) + ". `PAQUETERIA` = con guía y sin "
        "paquetería."
    )),
    OpenApiParameter("con_guia", OpenApiTypes.BOOL, description="Guía con texto (`true`) o vacía (`false`)."),
    OpenApiParameter("piezas_min", OpenApiTypes.DECIMAL, description=(
        "Piezas desde, inclusive. Con `piezas_min` o `piezas_max` no salen los cancelados."
    )),
    OpenApiParameter("piezas_max", OpenApiTypes.DECIMAL, description="Piezas hasta, sin incluirlo."),
    OpenApiParameter("ordering", OpenApiTypes.STR, description=(
        "Campo de orden, `-` para descendente; varios separados por coma: " + ", ".join(CAMPOS_ORDEN) + ". "
        "`cliente` ordena por folio del pedido y cliente (sin folio, al final); `transporte`, por transporte y chofer; "
        "`contenido`, por piezas. Los nulos al final y desempate por `id`. Sin él (o con un campo fuera "
        "de la lista), el packing más reciente primero."
    )),
)

# Lo único que lee el ``list`` (#1861, ``ListadoEstrictoMixin``): otro parámetro → 400 en vez
# de responder como si lo hubiera aplicado (``?packing=`` se ignoraba y devolvía todo). Cubre
# lo que manda la tabla de Envíos del front; ``format`` siempre pasa.
PARAMETROS_LISTADO = frozenset({
    "vista", "limit", "offset", "search", "ordering", "estado", "entregado", "packing", "packing_id",
    "mes", "cliente", "transporte", "con_guia", "piezas_min", "piezas_max",
})


class BusquedaDespachosFilter(BusquedaSoloListadoFilter):
    """``?search=`` del listado; anota transporte y chofer sólo cuando hay búsqueda."""

    def filter_queryset(self, request, queryset, view):
        if self.get_search_fields(view, request) and self.get_search_terms(request):
            queryset = queryset.annotate(**_ANOTACIONES_BUSQUEDA)
        return super().filter_queryset(request, queryset, view)


class OrdenamientoDespachosFilter(OrdenamientoPorColumnas):
    rutas = CAMPOS_ORDEN
    # ``cliente`` y ``transporte`` ordenan por el texto compuesto de su columna.
    anotaciones = {
        CAMPO_ORDEN_SIN_FOLIO: ExpressionWrapper(
            Q(packing__pedido__folio__isnull=True), output_field=BooleanField(),
        ),
        CAMPO_ORDEN_CLIENTE: Concat(
            Coalesce(F("packing__pedido__folio"), Value("")), Value(" "),
            Coalesce(F("packing__pedido__cliente__nombre"), Value("")),
            output_field=CharField(),
        ),
        CAMPO_ORDEN_TRANSPORTE: Concat(
            TRANSPORTE_ETIQUETA, Value(" "), CHOFER_NOMBRE, output_field=CharField(),
        ),
        "piezas": PIEZAS,
    }

    def get_ordering(self, request, queryset, view):
        """``cliente`` deja los pedidos sin folio al final en ambas direcciones: el texto
        compuesto nunca es NULL, así que va antes ``orden_sin_folio``, siempre ascendente
        (el desempate por ``id`` ya siguió la dirección pedida)."""
        ordering = super().get_ordering(request, queryset, view)
        for i, campo in enumerate(ordering or ()):
            if campo.lstrip("-") == CAMPO_ORDEN_CLIENTE:
                return [*ordering[:i], CAMPO_ORDEN_SIN_FOLIO, *ordering[i:]]
        return ordering


# --- Listado ---------------------------------------------------------------------


def ligero(qs):
    """Consulta de ``?vista=lista``: sin precargas del detalle, sólo las columnas que lee
    ``DespachoListSerializer`` y los totales del contenido."""
    return (
        qs.prefetch_related(None)
        .select_related(None)
        .select_related("packing__pedido__cliente", "chofer", "usuario")
        .only(
            "estado", "fecha_entrega", "created_at", "tipo_envio", "paqueteria", "paqueteria_otra", "guia",
            "packing", "chofer", "usuario",
            "packing__folio", "packing__pedido",
            "packing__pedido__folio", "packing__pedido__cliente", "packing__pedido__cliente__nombre",
            "chofer__nombre", "chofer__apellido_paterno", "chofer__apellido_materno",
            "usuario__first_name", "usuario__last_name", "usuario__email",
        )
        .annotate(piezas=PIEZAS, lineas=LINEAS, cajas=CAJAS)
    )


def _filtrar_piezas(qs, minimo, maximo):
    """``minimo`` ≤ piezas < ``maximo`` con una sola suma agrupada por despacho
    (``HAVING``): comparar cada extremo con ``PIEZAS`` repetía su subconsulta por fila.

    Un despacho sin renglones (0 piezas) no sale en los grupos: si el 0 entra en el
    rango, se excluyen los que quedan fuera en vez de incluir los que quedan dentro.

    Sólo suma los despachos de ``qs``, que ya trae el alcance (empresa y sucursal) y los
    demás filtros: sin eso leería los renglones de todas las empresas."""
    rango = Q()
    if minimo is not None:
        rango &= Q(suma__gte=minimo)
    if maximo is not None:
        rango &= Q(suma__lt=maximo)
    grupos = (
        DespachoDetalle.objects.filter(despacho__in=qs.order_by().values("pk"))
        .order_by().values("despacho")
        .annotate(suma=Sum("packing_detalle__cantidad_empacada"))
    )
    if (minimo is None or minimo <= 0) and (maximo is None or maximo > 0):
        return qs.exclude(pk__in=grupos.filter(~rango).values("despacho"))
    return qs.filter(pk__in=grupos.filter(rango).values("despacho"))


def filtrar(request, qs):
    """Filtros de columna del listado: ``mes``, ``cliente``, ``transporte``, ``con_guia``,
    ``piezas_min`` (inclusivo) y ``piezas_max`` (exclusivo), y ``packing`` (#1861). Inválidos
    → 400. ``qs`` ya viene con el alcance aplicado (lo usa ``_filtrar_piezas``)."""
    mes = mes_param(request, "mes")
    if mes:
        anio, numero_mes = mes
        # ``USE_TZ``: año y mes en ``America/Mexico_City`` (``TIME_ZONE``).
        qs = qs.filter(created_at__year=anio, created_at__month=numero_mes)

    cliente = entero_param(request, "cliente", positivo=True)
    if cliente is not None:
        qs = qs.filter(packing__pedido__cliente_id=cliente)

    # ``packing`` o su alias ``packing_id``, como ``onboarding/``; uno vacío cuenta como ausente
    # y el 400 lleva la clave que se mandó. Antes se ignoraba y respondía todo lo visible (#1861).
    nombre = "packing_id" if vacio(request.query_params.get("packing")) else "packing"
    packing = entero_param(request, nombre, positivo=True)
    if packing is not None:
        qs = qs.filter(packing_id=packing)

    transportes = _valores_param(request, "transporte", TRANSPORTES, "Transporte inexistente.")
    if transportes is not None:
        qs = qs.annotate(sql_transporte=TRANSPORTE).filter(sql_transporte__in=transportes)

    con_guia = booleano_param(request, "con_guia", None)
    if con_guia is not None:
        qs = qs.filter(CON_GUIA_Q if con_guia else ~CON_GUIA_Q)

    minimo = decimal_param(request, "piezas_min", PackingDetalle, "cantidad_empacada")
    maximo = decimal_param(request, "piezas_max", PackingDetalle, "cantidad_empacada")
    if minimo is not None or maximo is not None:
        # Las piezas de un cancelado regresaron al almacén: no entra en ningún rango.
        qs = _filtrar_piezas(qs.exclude(estado=Despacho.Estado.CANCELADO), minimo, maximo)
    return qs


def catalogos_filtros(qs):
    """Opciones de los filtros sobre el conjunto visible, en UNA consulta: meses de alta
    (el más reciente primero, en hora de México), clientes (el nombre actual) y
    transportes presentes, por etiqueta."""
    datos = qs.prefetch_related(None).select_related(None).order_by().aggregate(
        meses=ArrayAgg(
            Trunc("created_at", "month", output_field=DateField()),
            distinct=True, filter=Q(created_at__isnull=False),
        ),
        clientes=ArrayAgg(
            JSONObject(id=F("packing__pedido__cliente_id"), nombre=F("packing__pedido__cliente__nombre")),
            distinct=True, filter=Q(packing__pedido__cliente__isnull=False),
        ),
        transportes=ArrayAgg(TRANSPORTE, distinct=True),
    )
    return {
        "mes": opciones_meses(datos["meses"]),
        "clientes": sorted(
            datos["clientes"] or [], key=lambda c: (clave_orden(c["nombre"] or ""), c["id"]),
        ),
        # Sólo los que acepta ``?transporte=``.
        "transportes": sorted(
            ({"value": t, "label": TRANSPORTES[t]} for t in datos["transportes"] or [] if t in TRANSPORTES),
            key=lambda t: clave_orden(t["label"]),
        ),
    }

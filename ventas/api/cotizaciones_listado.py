"""Listado de cotizaciones en modo servidor (EC-811): filtros compartidos por el
listado y sus acciones agregadas.

Lo consume Ventas (``/sales/quotes`` y el dashboard de ``/sales``), que hoy baja la
lista completa y filtra, cuenta y arma el tablero en el navegador.

Los filtros van SIEMPRE encima del alcance (``ventas.scope``, vía
``CotizacionViewSet.get_queryset``): sólo pueden acotar lo que el usuario ya ve.
Un id ajeno (cliente o vendedor de otra empresa, o de otro vendedor) no trae
filas; nunca responde 400, para no servir de oráculo de existencia.

Mismo patrón que ``pedidos_listado`` (EC-782): los filtros se aplican en todas las
``ACCIONES_FILTRADAS``; las anotaciones y el ``only()`` del listado, sólo donde se
serializan filas.
"""

from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.db.models import (
    Case, CharField, Count, DecimalField, Exists, F, IntegerField, OuterRef, Q, Subquery, Sum, Value, When, Window,
)
from django.db.models.functions import Coalesce, Collate, NullIf, Round, RowNumber, Trim
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter
from rest_framework.exceptions import ValidationError

from nucleo.kpis import entero_estricto, entero_param, error_de_parametro, rango_fechas, vacio
from nucleo.listados import (
    OrdenamientoEstableFilter, decimal_param, estatus_param, filtrar_rango, nombre_para_mostrar_sql,
)
from nucleo.models import Moneda
from nucleo.opciones_filtros import clave_orden
from nucleo.selectores import id_de_busqueda, q_param
from terceros.models import Cliente
from usuarios.models import Usuario
from ventas.models import Cotizacion, CotizacionDetalleTalla

# Acciones que pasan por los filtros del listado en ``CotizacionViewSet._apply_filters``.
# Las de detalle no: un filtro suelto en una acción de detalle (``get_object()``
# también pasa por ``get_queryset``) puede dar 404 sobre una cotización visible.
ACCION_KPIS = "kpis"
ACCION_TABLERO = "tablero"
ACCIONES_FILTRADAS = ("list", ACCION_KPIS, ACCION_TABLERO)

# Orden por defecto del listado (EC-619): más reciente primero, ``-id`` de desempate.
# ``nulls_last``: ``created_at`` es NULL-able (filas anteriores a la migración que lo
# agregó); en PostgreSQL un DESC las pondría al principio. El tablero ordena cada
# columna con ESTE mismo orden, para que "ver más" (``?estatus=N&offset=k``) continúe
# justo donde terminó la columna.
ORDEN_POR_DEFECTO = (F("created_at").desc(nulls_last=True), F("id").desc())

POR_COLUMNA_DEFECTO = 20
POR_COLUMNA_MAXIMO = 100

ESTATUS_VALIDOS = frozenset(e for e, _ in Cotizacion.CHOICES_ESTATUS)
SIN_CLIENTE = "sin_cliente"
ETIQUETA_SIN_CLIENTE = "Sin cliente"
SIN_MONEDA = "sin_moneda"
ETIQUETA_SIN_MONEDA = "Sin moneda"
SIN_VENDEDOR = "sin_vendedor"
ETIQUETA_SIN_VENDEDOR = "Sin vendedor"
# Código de moneda como lo agrupan el filtro y el catálogo (EC-1072): recortado, y
# vacío o solo espacios cuenta como sin moneda (como ``moneda_codigo || null`` del
# front). Por código y no por ``moneda_id``: cada empresa puede tener su "MXN" además
# de la global, y ``kpis/`` ya agrupa por código.
MONEDA_CODIGO = NullIf(Trim(F("moneda__codigo_iso")), Value(""))
# Lo que ``?moneda=`` acepta como código: lo que cabe en ``Moneda.codigo_iso``.
MONEDA_CODIGO_LARGO_MAXIMO = Moneda._meta.get_field("codigo_iso").max_length
CENTAVOS = Decimal("0.01")
# Parámetros que lee ``filtrar``: ÚNICA lista. De ella salen el schema del listado,
# ``kpis/`` y ``tablero/`` (``PARAMETROS_FILTRO_OPENAPI``) y lo que esas dos acciones
# aceptan (``PARAMETROS_FILTRO``). Un filtro nuevo en ``filtrar`` va aquí; si no,
# ``CotizacionParametrosFiltroTests`` falla.
PARAMETROS_FILTRO_OPENAPI = (
    OpenApiParameter("q", OpenApiTypes.STR, description=(
        "Contiene, en OC y nombre, razón social o RFC del cliente; si son dígitos ASCII, con o "
        "sin `#` delante y con o sin ceros a la izquierda, también el id exacto."
    )),
    OpenApiParameter("estatus", OpenApiTypes.STR, description="Uno o varios estatus (1-5) separados por coma."),
    OpenApiParameter("cliente", OpenApiTypes.STR, description=(
        f"Id del cliente, o `{SIN_CLIENTE}` para las cotizaciones sin cliente."
    )),
    OpenApiParameter("vendedor", OpenApiTypes.STR, description=(
        f"Id del vendedor, o `{SIN_VENDEDOR}` para las cotizaciones sin vendedor."
    )),
    OpenApiParameter("fecha_desde", OpenApiTypes.DATE, description="Día local de creación, desde (YYYY-MM-DD), inclusivo."),
    OpenApiParameter("fecha_hasta", OpenApiTypes.DATE, description="Día local de creación, hasta (YYYY-MM-DD), inclusivo."),
    OpenApiParameter("moneda", OpenApiTypes.STR, description=(
        f"Código de la moneda (el `value` de `opciones/`, p. ej. `MXN`), o `{SIN_MONEDA}` para las "
        "cotizaciones sin moneda o con código vacío. Agrupa todas las monedas con ese código "
        "(la global y la de la empresa). Un código que no está en el alcance no trae filas."
    )),
    OpenApiParameter("piezas_min", OpenApiTypes.INT, description="Piezas (columna `piezas`), desde, inclusivo."),
    OpenApiParameter("piezas_max", OpenApiTypes.INT, description="Piezas (columna `piezas`), hasta, exclusivo."),
    OpenApiParameter("importe_sin_iva_min", OpenApiTypes.DECIMAL, description=(
        "Importe sin IVA (columna `importe_sin_iva`), desde, inclusivo. Sólo el número: no agrupa "
        "por moneda. Se calcula en SQL (redondeo de la mitad hacia arriba): en un empate exacto de "
        "medio centavo (sólo con IVA 4, 12, 20…) puede diferir un centavo del valor que pinta la columna."
    )),
    OpenApiParameter("importe_sin_iva_max", OpenApiTypes.DECIMAL, description=(
        "Importe sin IVA (columna `importe_sin_iva`), hasta, exclusivo. Mismo cálculo en SQL que "
        "`importe_sin_iva_min` (puede diferir un centavo en un empate de medio centavo)."
    )),
)
PARAMETROS_FILTRO = frozenset(p.name for p in PARAMETROS_FILTRO_OPENAPI)


def cliente_param(request):
    """``?cliente=<id>`` → entero; ``?cliente=sin_cliente`` → ``SIN_CLIENTE``;
    vacío → ``None``; cualquier otro valor → 400."""
    valor = (request.query_params.get("cliente") or "").strip()
    if not valor:
        return None
    if valor == SIN_CLIENTE:
        return SIN_CLIENTE
    try:
        return int(valor)
    except ValueError:
        raise error_de_parametro("cliente", f"Debe ser un entero válido o `{SIN_CLIENTE}`.")


def moneda_param(request):
    """``?moneda=<código>`` → el código recortado; ``?moneda=sin_moneda`` →
    ``SIN_MONEDA``; vacío → ``None``. Inválido (400) es sólo el formato: letras o
    dígitos ASCII, hasta el largo de ``Moneda.codigo_iso``. Un código bien formado que
    no está en el alcance no trae filas, como un id de cliente ajeno: sin oráculo."""
    valor = (request.query_params.get("moneda") or "").strip()
    if not valor:
        return None
    if valor == SIN_MONEDA:
        return SIN_MONEDA
    if not (valor.isascii() and valor.isalnum() and len(valor) <= MONEDA_CODIGO_LARGO_MAXIMO):
        raise error_de_parametro("moneda", (
            f"Debe ser un código de moneda (hasta {MONEDA_CODIGO_LARGO_MAXIMO} letras o dígitos) o `{SIN_MONEDA}`."
        ))
    return valor


def vendedor_param(request):
    """``?vendedor=<id>`` → entero (``entero_estricto``, EC-829); ``?vendedor=sin_vendedor``
    → ``SIN_VENDEDOR``; vacío → ``None``; otro valor → 400."""
    valor = request.query_params.get("vendedor")
    if not vacio(valor) and valor.strip() == SIN_VENDEDOR:
        return SIN_VENDEDOR
    try:
        return entero_estricto(valor, "vendedor")
    except ValidationError:
        raise error_de_parametro("vendedor", f"Debe ser un entero válido o `{SIN_VENDEDOR}`.")


def _piezas_param(request, nombre, campo=None):
    """``piezas_min``/``piezas_max``: entero con signo, como en pedidos (EC-829)."""
    return entero_param(request, nombre, con_signo=True)


def _importe_param(request, nombre, campo=None):
    """``importe_sin_iva_min``/``_max`` con la precisión de ``gran_total`` (de donde
    sale el importe): fuera de rango → 400, no un 500 de Postgres."""
    return decimal_param(request, nombre, Cotizacion, "gran_total")


def anotar_piezas(qs):
    """``piezas``: Σ cantidades de las tallas de la cotización, la columna del
    listado. Subconsulta correlacionada y no ``Sum`` sobre el join (ver
    ``CotizacionViewSet._anotar_listado``). Sólo para pintar filas: para filtrar,
    ``filtrar_piezas``."""
    piezas_qs = (
        CotizacionDetalleTalla.objects.filter(cotizacion_detalle__cotizacion_id=OuterRef("pk"))
        .values("cotizacion_detalle__cotizacion_id")
        .annotate(total=Sum("cantidad"))
        .values("total")
    )
    return qs.annotate(piezas=Coalesce(Subquery(piezas_qs[:1]), 0))


def filtrar_piezas(qs, minimo, maximo):
    """``piezas`` en ``[minimo, maximo)`` (cualquiera ``None``: sin ese extremo), con
    UNA pasada agrupada por cotización sobre las tallas del alcance y no con la
    subconsulta correlacionada de ``anotar_piezas`` en el WHERE: ésa se evalúa para
    cada cotización del alcance antes del ``LIMIT``, y con ~50 000 cotizaciones el
    listado tardaba ~2-3 s contra ~0.5-0.8 s así; ``kpis/`` y ``tablero/``, ~0.5-0.9 s
    contra ~0.1-0.3 s (EC-1072, copia local con datos sintéticos).

    Mismo resultado que filtrar la columna: una cotización sin tallas tiene 0 piezas
    y entra si 0 cae en el rango. ``cantidad`` tiene ``CHECK (cantidad >= 0)``: un
    rango sin máximo y con mínimo <= 0 no excluye nada y no se aplica."""
    if maximo is None and (minimo is None or minimo <= 0):
        return qs
    sumas = (
        CotizacionDetalleTalla.objects.filter(cotizacion_detalle__cotizacion_id__in=qs.order_by().values("pk"))
        .order_by()
        .values("cotizacion_detalle__cotizacion_id")
        .annotate(total=Sum("cantidad"))
    )
    if minimo is not None:
        sumas = sumas.filter(total__gte=minimo)
    if maximo is not None:
        sumas = sumas.filter(total__lt=maximo)
    condicion = Q(pk__in=sumas.values("cotizacion_detalle__cotizacion_id"))
    if (minimo is None or minimo <= 0) and (maximo is None or maximo > 0):
        sin_tallas = ~Exists(CotizacionDetalleTalla.objects.filter(cotizacion_detalle__cotizacion_id=OuterRef("pk")))
        condicion |= sin_tallas
    return qs.filter(condicion)


def inicio_del_dia(fecha):
    """Medianoche local (``TIME_ZONE``) de ``fecha`` como datetime aware."""
    return timezone.make_aware(datetime.combine(fecha, time.min))


def filtrar(request, qs):
    """Filtros del listado sobre columnas de ``cotizaciones`` (y la búsqueda ``q``).
    Inválidos → 400.

    - ``estatus``: uno o varios del catálogo (``estatus_param``).
    - ``cliente``: id o ``sin_cliente``.
    - ``vendedor``: id o ``sin_vendedor``.
    - ``fecha_desde``/``fecha_hasta``: día local de ``created_at``, ambos inclusivos.
      Como rango aware (``>=`` medianoche de ``desde``, ``<`` medianoche del día
      siguiente a ``hasta``) y no ``created_at__date``: el cast a fecha local
      descarta el índice de ``created_at``.
    - ``q``: OC, razón social, nombre o RFC del cliente; si es un id ("123", "#123",
      ``id_de_busqueda``), también esa cotización.
    - ``moneda``: código (``MONEDA_CODIGO``: recortado; agrupa la moneda global y la
      de la empresa con ese código) o ``sin_moneda`` para las cotizaciones sin moneda
      o con código vacío (EC-1072).
    - ``piezas_min``/``piezas_max`` e ``importe_sin_iva_min``/``importe_sin_iva_max``
      (EC-1072): mínimo inclusivo, máximo exclusivo (como ``filtrar_rango`` de los
      rangos de pedidos y ``matchesRangeFilter`` del front). Piezas con
      ``filtrar_piezas`` (pasada agrupada); el importe es ``IMPORTE_SIN_IVA``, el
      mismo que ordena.
    """
    estatus = estatus_param(request, ESTATUS_VALIDOS)
    if estatus is not None:
        qs = qs.filter(estatus__in=estatus)

    cliente = cliente_param(request)
    if cliente == SIN_CLIENTE:
        qs = qs.filter(cliente__isnull=True)
    elif cliente is not None:
        qs = qs.filter(cliente_id=cliente)

    vendedor = vendedor_param(request)
    if vendedor == SIN_VENDEDOR:
        qs = qs.filter(vendedor__isnull=True)
    elif vendedor is not None:
        qs = qs.filter(vendedor_id=vendedor)

    fecha_desde, fecha_hasta = rango_fechas(request)
    if fecha_hasta and fecha_hasta >= date.max:
        # El límite superior es la medianoche del día siguiente: no existe para
        # ``date.max`` (``9999-12-31`` + 1 día desborda).
        raise error_de_parametro("fecha_hasta", "Fecha fuera de rango; usa una anterior a 9999-12-31.")
    if fecha_desde:
        qs = qs.filter(created_at__gte=inicio_del_dia(fecha_desde))
    if fecha_hasta:
        qs = qs.filter(created_at__lt=inicio_del_dia(fecha_hasta + timedelta(days=1)))

    q = q_param(request)
    if q:
        q_filter = (
            Q(oc__icontains=q)
            | Q(cliente__razon_social__icontains=q)
            | Q(cliente__nombre__icontains=q)
            | Q(cliente__rfc__icontains=q)
        )
        # ``id_de_busqueda`` (#1864): dígitos ASCII con o sin "#"; "²", "①" o miles de
        # dígitos no son id (``int()`` los rechazaba con 500).
        if (pk := id_de_busqueda(q)) is not None:
            q_filter = q_filter | Q(id=pk)
        qs = qs.filter(q_filter)

    moneda = moneda_param(request)
    if moneda is not None:
        qs = qs.alias(moneda_codigo_filtro=MONEDA_CODIGO)
        if moneda == SIN_MONEDA:
            qs = qs.filter(moneda_codigo_filtro__isnull=True)
        else:
            qs = qs.filter(moneda_codigo_filtro=moneda)

    qs = filtrar_piezas(qs, _piezas_param(request, "piezas_min"), _piezas_param(request, "piezas_max"))

    if not all(vacio(request.query_params.get(n)) for n in ("importe_sin_iva_min", "importe_sin_iva_max")):
        # ``alias``: sólo para el WHERE, no viaja en el SELECT ni en el GROUP BY de ``kpis``.
        # Es la expresión SQL (mitad hacia arriba), no ``importes_iva`` (al par): en un
        # empate exacto de medio centavo el filtro puede diferir un centavo de la columna
        # (``CotizacionImporteSinIvaSqlTests``).
        qs = qs.alias(importe_sin_iva=IMPORTE_SIN_IVA)
    qs = filtrar_rango(request, qs, "importe_sin_iva", _importe_param)
    return qs


# --- KPIs --------------------------------------------------------------------------


def _importe(valor):
    """Texto con dos decimales, como ``gran_total`` en el listado."""
    return str((valor or Decimal("0")).quantize(CENTAVOS))


def kpis(qs):
    """Conteos por estatus y ``gran_total`` por moneda del conjunto filtrado, en UNA
    consulta agrupada por ``(estatus, código de moneda)``. ``por_estatus`` trae siempre los 5
    estatus del catálogo (en cero si no hay); una fila con estatus fuera del catálogo
    no tiene bloque pero cuenta en ``total`` y ``por_moneda`` (``total`` = ``count``
    del listado con los mismos filtros); la moneda nula es un grupo más
    (``moneda`` en ``null``) y va al final. Por código y no por ``moneda_id``: cada
    empresa tiene su propia ``Moneda``, y un superusuario recibía "MXN" repetido.
    ``order_by()`` antes de agrupar: el orden por defecto del listado entraría al
    ``GROUP BY``."""
    filas = list(
        qs.order_by()
        .values("estatus", "moneda__codigo_iso")
        .annotate(total=Count("id"), gran_total=Sum("gran_total"))
        .order_by("moneda__codigo_iso", "estatus")
    )
    por_moneda = {}
    por_estatus = {e: {"total": 0, "por_moneda": []} for e in ESTATUS_VALIDOS}
    for f in filas:
        moneda = {"moneda": f["moneda__codigo_iso"]}
        acumulado = por_moneda.setdefault(f["moneda__codigo_iso"], {**moneda, "total": 0, "gran_total": Decimal("0")})
        acumulado["total"] += f["total"]
        acumulado["gran_total"] += f["gran_total"] or Decimal("0")
        bloque = por_estatus.get(f["estatus"])
        if bloque is None:
            # Estatus fuera del catálogo (la columna no tiene CheckConstraint): no
            # tiene bloque, pero sí cuenta en ``total`` y ``por_moneda``, igual que en
            # el ``count`` del listado con los mismos filtros.
            continue
        bloque["total"] += f["total"]
        bloque["por_moneda"].append({**moneda, "total": f["total"], "gran_total": _importe(f["gran_total"])})
    etiquetas = dict(Cotizacion.CHOICES_ESTATUS)
    return {
        "total": sum(f["total"] for f in filas),
        "por_estatus": [
            {"estatus": e, "estatus_label": etiquetas[e], **por_estatus[e]}
            for e, _ in Cotizacion.CHOICES_ESTATUS
        ],
        "por_moneda": [{**m, "gran_total": _importe(m["gran_total"])} for m in por_moneda.values()],
    }


# --- Tablero -----------------------------------------------------------------------


def por_columna_param(request):
    """``?por_columna=`` entero de 1 a ``POR_COLUMNA_MAXIMO``; vacío → el default."""
    # Con signo (EC-829): ``-1`` llega al rango y responde su mensaje, como ``0``.
    valor = entero_param(request, "por_columna", con_signo=True)
    if valor is None:
        return POR_COLUMNA_DEFECTO
    if not 1 <= valor <= POR_COLUMNA_MAXIMO:
        raise error_de_parametro("por_columna", f"Debe ser un entero entre 1 y {POR_COLUMNA_MAXIMO}.")
    return valor


def ventana_tablero(qs, por_columna):
    """``[(id, estatus, total_del_estatus)]`` de las primeras ``por_columna``
    cotizaciones de cada estatus, en el orden del listado, en UNA consulta.

    Ventana ligera a propósito: sólo ids y conteos sobre el queryset filtrado SIN las
    anotaciones del listado. Con ellas (subconsultas de ``piezas``/``pedido_*``),
    Postgres las calcula para todas las filas antes de recortar por ``fila``: ~950 ms
    con 50 000 cotizaciones contra ~75 ms así (EC-811). ``total_del_estatus`` es el
    ``count`` que daría el listado con ``?estatus=N`` y los mismos filtros. Un
    estatus sin filas no aparece, ni uno fuera del catálogo (no tiene columna)."""
    return list(
        qs.filter(estatus__in=ESTATUS_VALIDOS)
        .annotate(
            fila_tablero=Window(RowNumber(), partition_by=[F("estatus")], order_by=ORDEN_POR_DEFECTO),
            total_estatus=Window(Count("id"), partition_by=[F("estatus")]),
        )
        .filter(fila_tablero__lte=por_columna)
        .order_by("estatus", "fila_tablero")
        .values_list("id", "estatus", "total_estatus")
    )


def columnas_tablero(ventana, filas_serializadas):
    """Las 5 columnas del catálogo con su ``total`` y sus filas, en el orden de la
    ventana. ``filas_serializadas``: ``{id: fila}``."""
    totales, results = {}, {e: [] for e in ESTATUS_VALIDOS}
    for pk, estatus, total in ventana:
        if estatus not in results:
            continue  # fuera del catálogo: sin columna (``ventana_tablero`` ya los excluye)
        totales[estatus] = total
        if pk in filas_serializadas:
            results[estatus].append(filas_serializadas[pk])
    return [
        {"estatus": e, "estatus_label": etiqueta, "total": totales.get(e, 0), "results": results[e]}
        for e, etiqueta in Cotizacion.CHOICES_ESTATUS
    ]


# --- Ordenamiento ------------------------------------------------------------------

CAMPO_ORDEN_IMPORTE = "importe_sin_iva"

# El mismo importe que pinta el listado (``serializers.importes_iva``): ``gran_total``
# sin el IVA, redondeado a centavos; con ``iva`` <= 0, ``gran_total`` tal cual.
# ``importes_iva`` redondea con ``ROUND_HALF_EVEN`` y Postgres a la mitad hacia
# arriba: sólo difieren en un empate exacto de medio centavo, que sólo existe cuando
# ``100 + iva`` es múltiplo de 8 (IVA 4, 12, 20, 100…; nunca con 0, 8, 16 u 80, las
# tasas que hay en la base). ``CotizacionImporteSinIvaSqlTests`` compara las dos. ``gran_total * 100 / (100 + iva)``
# y no ``gran_total / (1 + iva / 100)``: en Postgres ``iva / 100`` es división entera (0).
IMPORTE_SIN_IVA = Case(
    When(
        iva__gt=0,
        then=Round(F("gran_total") * Value(Decimal("100")) / (Value(100) + F("iva")), 2),
    ),
    default=F("gran_total"),
    output_field=DecimalField(max_digits=14, decimal_places=2),
)
# Código de moneda por el que ordenan ``importe_sin_iva`` (el grupo) y ``moneda_codigo``:
# ``MONEDA_CODIGO`` (recortado; vacío o en blanco = sin moneda), el mismo que filtra
# ``?moneda=`` y que lista ``opciones/`` (#1817). Collation ``C``: por bytes ("USD"
# antes que "aaa"), sin depender de la collation de la base. Desde EC-1073 el front
# ordena en el servidor: ya no hay un orden en memoria que imitar.
MONEDA_ORDEN = Collate(MONEDA_CODIGO, "C")


# EC-1081: las columnas Piezas, Vendedor y Moneda, con el nombre del campo de la fila.
# ``piezas`` ordena por la MISMA subconsulta de ``anotar_piezas`` que pinta la columna
# (no se calcula dos veces). Con ~50 000 cotizaciones (copia local, ``jit = off`` como
# Supabase) la página tarda ~0.3-0.55 s; un ``Sum`` sobre el join tardaba ~4 s (y su
# ``count`` ~5 s), y un LEFT JOIN a una pasada agrupada (~0.2 s) no se puede expresar
# en el ORM sin una vista o internals de Django. Con JIT encendido la subconsulta sube a
# ~1.3-1.6 s: si algún día se activa en la base, revisar esto.
CAMPO_ORDEN_PIEZAS = "piezas"
CAMPO_ORDEN_VENDEDOR = "vendedor_nombre"
CAMPO_ORDEN_MONEDA = "moneda_codigo"
# Término de ``?ordering=`` → (alias de orden, expresión). Sin valor (sin vendedor; sin
# moneda o código vacío) va AL FINAL en los dos sentidos, como ``vendedor_nombre`` en
# pedidos y el ``sortUndefined: "last"`` del front.
# - Vendedor: la etiqueta de la fila y del catálogo de ``opciones/`` (nombre completo
#   o, si queda vacío, el correo: ``nombre_para_mostrar_sql``), con la collation de la
#   base, como ``vendedor_nombre`` en pedidos.
# - Moneda: ``MONEDA_ORDEN``, la misma expresión del grupo de ``importe_sin_iva``.
ORDEN_CON_ALIAS = {
    CAMPO_ORDEN_VENDEDOR: ("orden_vendedor_nombre", nombre_para_mostrar_sql("vendedor")),
    CAMPO_ORDEN_MONEDA: ("orden_moneda_codigo", MONEDA_ORDEN),
}


def _orden(campo):
    """Expresiones de ``order_by`` de un término de ``?ordering=``.

    ``importe_sin_iva``: primero la moneda (``MONEDA_ORDEN``) y dentro de ella el
    importe; en descendente se invierten los códigos y el importe. Sin moneda va AL
    FINAL en los dos sentidos (#1817), como los vacíos de ``vendedor_nombre`` y
    ``moneda_codigo`` (``ORDEN_CON_ALIAS``). ``piezas`` es la columna anotada del
    listado (nunca nula: 0 sin tallas). El desempate por ``id`` lo agrega
    ``OrdenamientoEstableFilter``."""
    nombre, descendente = campo.lstrip("-"), campo.startswith("-")
    if nombre == CAMPO_ORDEN_IMPORTE:
        if descendente:
            return [F("orden_moneda").desc(nulls_last=True), F("orden_importe_sin_iva").desc()]
        return [F("orden_moneda").asc(nulls_last=True), F("orden_importe_sin_iva").asc()]
    if nombre in ORDEN_CON_ALIAS:
        alias = F(ORDEN_CON_ALIAS[nombre][0])
        return [alias.desc(nulls_last=True) if descendente else alias.asc(nulls_last=True)]
    return [campo]


class OrdenamientoCotizacionesFilter(OrdenamientoEstableFilter):
    """``?ordering=`` del listado de cotizaciones (y de mesa de control): la lista
    blanca de la vista, con ``id`` de desempate, y ``importe_sin_iva`` agrupado por
    moneda. Las columnas de orden se anotan sólo cuando se piden; ``piezas`` sólo
    existe donde el listado la anota (``list``): en otra acción se descarta, como
    cualquier término inválido."""

    def remove_invalid_fields(self, queryset, fields, view, request):
        validos = super().remove_invalid_fields(queryset, fields, view, request)
        if CAMPO_ORDEN_PIEZAS not in queryset.query.annotations:
            validos = [f for f in validos if f.lstrip("-") != CAMPO_ORDEN_PIEZAS]
        return validos

    def filter_queryset(self, request, queryset, view):
        ordering = self.get_ordering(request, queryset, view)
        if not ordering:
            return queryset
        nombres = {campo.lstrip("-") for campo in ordering}
        if CAMPO_ORDEN_IMPORTE in nombres:
            queryset = queryset.annotate(orden_moneda=MONEDA_ORDEN, orden_importe_sin_iva=IMPORTE_SIN_IVA)
        # ``alias``: sólo para el ORDER BY, no viaja en el SELECT.
        queryset = queryset.alias(**{
            alias: expresion for nombre, (alias, expresion) in ORDEN_CON_ALIAS.items() if nombre in nombres
        })
        return queryset.order_by(*[expr for campo in ordering for expr in _orden(campo)])

    def get_schema_operation_parameters(self, view):
        parametros = super().get_schema_operation_parameters(view)
        campos = getattr(view, "ordering_fields", None) or []
        valores = f": {', '.join(f'`{c}`' for c in campos)}" if campos else ""
        for parametro in parametros:
            if parametro["name"] == self.ordering_param:
                parametro["description"] = (
                    f"Uno o varios campos separados por coma, `-` para descendente{valores}. "
                    "Otro valor se ignora (queda el orden por defecto: más reciente primero). "
                    "Siempre desempata por `id` en la dirección del primer campo. "
                    "`importe_sin_iva` agrupa por código de moneda (recortado, como `?moneda=`) "
                    "y dentro de cada moneda ordena por el importe; en descendente se invierten "
                    "los códigos y el importe; sin moneda o código vacío al final en los dos "
                    "sentidos. `piezas`: la columna "
                    "`piezas` (0 sin tallas). `vendedor_nombre`: nombre completo o correo, como la "
                    "columna; sin vendedor al final en los dos sentidos. `moneda_codigo`: el código "
                    "recortado, como `?moneda=`; sin moneda o código vacío al final en los dos sentidos."
                )
        return parametros


# --- Opciones de filtros -----------------------------------------------------------


def opciones(qs):
    """Opciones de los filtros de cliente, vendedor y moneda sobre el conjunto visible
    completo (no reaccionan a filtros, como ``pedidos_listado.opciones``), en UNA
    consulta. Cada ``value`` es el parámetro del listado (``?cliente=``,
    ``?vendedor=``, ``?moneda=``).

    - ``cliente``: la etiqueta es la razón social o, si está vacía, el nombre; "Sin
      cliente" va al final y sólo si alguna cotización visible no tiene cliente. Cada
      cliente lleva además su ``nombre`` (el contacto, recortado): el buscador del
      filtro lo compara sin mostrarlo, porque la etiqueta ya no lo incluye
      (lazzar-erp#478).
    - ``vendedor`` (EC-1072): nombre completo o, si queda vacío, el correo
      (``nombre_para_mostrar``, como ``vendedor_nombre`` del listado y el catálogo de
      ``pedidos/opciones/``); "Sin vendedor" al final y sólo si alguna cotización
      visible no tiene.
    - ``moneda`` (EC-1072): una opción por código (``MONEDA_CODIGO``; ``value`` y
      ``label`` son el código), aunque la empresa tenga su moneda además de la global;
      "Sin moneda" al final y sólo si alguna cotización visible no tiene moneda o su
      código está vacío.

    Primero se deduplican (``Cliente``/``Usuario``/``Moneda`` por ``pk__in`` de los
    ids visibles; los códigos con ``DISTINCT``) y sólo entonces se arma cada
    etiqueta, una por fila del catálogo y no una por cotización. Todo va en la misma
    consulta: ``UNION ALL`` de los tres catálogos, con una columna que dice de cuál es
    cada fila, y las marcas "Sin cliente"/"Sin vendedor"/"Sin moneda" como filas sin
    ``pk`` (``[:1]``: basta con que exista una)."""
    from ventas.utils.helpers import nombre_para_mostrar

    visibles = qs.order_by()
    texto = CharField()

    def fila(tipo, *columnas):
        return (Value(tipo, output_field=texto), *columnas)

    def marca(tipo, sin):
        nulo = Value(None, output_field=texto)
        return sin.values_list(*fila(tipo, Value(None, output_field=IntegerField()), nulo, nulo, nulo))[:1]

    clientes = (
        Cliente.objects.filter(pk__in=visibles.filter(cliente__isnull=False).values("cliente_id"))
        .order_by()
        .values_list(*fila(
            "cliente", "pk", Coalesce(NullIf(Trim(F("razon_social")), Value("")), F("nombre")), "nombre",
            Value(None, output_field=texto),
        ))
    )
    vendedores = (
        Usuario.objects.filter(pk__in=visibles.filter(vendedor__isnull=False).values("vendedor_id"))
        .order_by()
        .values_list(*fila("vendedor", "pk", "first_name", "last_name", "email"))
    )
    # Un código por fila (``DISTINCT``): el ``pk`` no viaja, sólo una marca no nula.
    codigo = NullIf(Trim(F("codigo_iso")), Value(""))
    monedas = (
        Moneda.objects.filter(pk__in=visibles.filter(moneda__isnull=False).values("moneda_id"))
        .alias(codigo_normalizado=codigo)
        .filter(codigo_normalizado__isnull=False)
        .order_by()
        .values_list(*fila(
            "moneda", Value(0, output_field=IntegerField()), codigo,
            Value(None, output_field=texto), Value(None, output_field=texto),
        ))
        .distinct()
    )
    filas = list(clientes.union(
        marca("cliente", visibles.filter(cliente__isnull=True)),
        vendedores,
        marca("vendedor", visibles.filter(vendedor__isnull=True)),
        monedas,
        marca("moneda", visibles.alias(moneda_codigo_opcion=MONEDA_CODIGO).filter(moneda_codigo_opcion__isnull=True)),
        all=True,
    ))

    catalogos = {"cliente": [], "vendedor": [], "moneda": []}
    sin = set()
    for tipo, pk, a, b, c in filas:
        if pk is None:
            sin.add(tipo)
        elif tipo == "cliente":
            catalogos[tipo].append({"value": pk, "label": (a or "").strip(), "nombre": (b or "").strip()})
        elif tipo == "vendedor":
            catalogos[tipo].append({"value": pk, "label": nombre_para_mostrar(a, b, c)})
        else:
            catalogos[tipo].append({"value": a, "label": a})
    for opciones_tipo in catalogos.values():
        opciones_tipo.sort(key=lambda o: (clave_orden(o["label"] or ""), o["value"]))
    if "cliente" in sin:
        catalogos["cliente"].append({"value": SIN_CLIENTE, "label": ETIQUETA_SIN_CLIENTE})
    if "vendedor" in sin:
        catalogos["vendedor"].append({"value": SIN_VENDEDOR, "label": ETIQUETA_SIN_VENDEDOR})
    if "moneda" in sin:
        catalogos["moneda"].append({"value": SIN_MONEDA, "label": ETIQUETA_SIN_MONEDA})
    return catalogos

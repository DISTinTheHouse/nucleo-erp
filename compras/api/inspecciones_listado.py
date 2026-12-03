"""Inspecciones de Calidad en modo servidor (EC-1018): búsqueda, filtros, orden,
opciones de ``filtros/`` y total de ``resumen/`` del historial de WMS › Calidad.

Todo va encima del alcance (``CalidadInspeccionViewSet.get_queryset``) y solo en
``ACCIONES_FILTRADAS``: el detalle y ``revertir/`` resuelven por pk sin filtros. A
diferencia de recepciones, ``filtros/`` y ``resumen/`` aplican los mismos filtros y
``search`` que el listado. ``devolucion_pendiente`` sigue en la vista.
"""

import re

from django.db.models import Case, CharField, DecimalField, Exists, F, OuterRef, Q, Subquery, Sum, Value, When
from django.db.models.functions import Coalesce, Concat
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter
from rest_framework.exceptions import ValidationError

from compras.models import CalidadInspeccion, CalidadInspeccionDetalle, Recepcion
from compras.services.recepcion_pedidos import (
    ALIAS_PEDIDO_PRINCIPAL, folio_primer_pedido, ligadas_a, pedidos_ligados,
)
from nucleo.kpis import entero_param, error_de_parametro, rango_fechas, vacio
from nucleo.listados import BusquedaSoloListadoFilter, OrdenamientoPorColumnas, booleano_param
from nucleo.opciones_filtros import clave_orden
from nucleo.scope import empresa_ids_lectura
from ventas.models import Pedido

ACCION_LISTADO = "list"
ACCION_FILTROS = "filtros"
ACCION_RESUMEN = "resumen"
ACCIONES_FILTRADAS = (ACCION_LISTADO, ACCION_FILTROS, ACCION_RESUMEN)

TIPOS_ORIGEN = tuple(Recepcion.TipoOrigen.values)
ESTADOS = tuple(valor for valor, _ in CalidadInspeccion.ESTADO_CHOICES)
FECHA_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

# --- Orden -----------------------------------------------------------------------


def _suma(campo):
    """Σ ``campo`` de los renglones de la inspección (FK indexada); 0 sin renglones."""
    decimal = DecimalField(max_digits=18, decimal_places=2)
    return Coalesce(
        Subquery(
            CalidadInspeccionDetalle.objects.filter(calidad_inspeccion=OuterRef("pk")).order_by()
            .values("calidad_inspeccion").annotate(total=Sum(campo)).values("total")[:1],
            output_field=decimal,
        ),
        Value(0),
        output_field=decimal,
    )


# ``origen_folio`` en SQL. Elige el documento por su FK: uno sin folio da NULL, no el
# folio del siguiente.
_ORIGEN_FOLIO = Case(
    When(recepcion__salida_maquila__isnull=False, then=F("recepcion__salida_maquila__folio")),
    When(recepcion__orden_compra__isnull=False, then=F("recepcion__orden_compra__folio")),
    When(recepcion__op__isnull=False, then=F("recepcion__op__folio_op")),
    default=Value(None),
    output_field=CharField(),
)

# ``inspector_nombre`` en SQL, para ordenar y buscar.
_INSPECTOR_NOMBRE = Concat(
    "inspector__nombre", Value(" "), "inspector__apellido_paterno", output_field=CharField(),
)

# ``?ordering=`` → ruta del ORM o anotación. Los cuatro primeros son los de antes.
CAMPOS_ORDEN = {
    "id": "id",
    "fecha": "fecha",
    "estado": "estado",
    "recepcion__folio": "recepcion__folio",
    "recepcion_folio": "recepcion__folio",
    "pedido_folio": "orden_pedido_folio",
    "origen_folio": "orden_origen_folio",
    "proveedor_nombre": "recepcion__proveedor__nombre",
    "inspector_nombre": "orden_inspector_nombre",
    "piezas_aprobadas": "orden_piezas_aprobadas",
    "piezas_rechazadas": "orden_piezas_rechazadas",
}


class OrdenamientoInspeccionesFilter(OrdenamientoPorColumnas):
    """``?ordering=`` solo en el listado; cada anotación, solo si el orden la pide."""

    rutas = CAMPOS_ORDEN
    anotaciones = {
        "orden_pedido_folio": folio_primer_pedido("recepcion"),
        "orden_origen_folio": _ORIGEN_FOLIO,
        "orden_inspector_nombre": _INSPECTOR_NOMBRE,
        # Lo aprobado de una anulada ya salió del almacén.
        "orden_piezas_aprobadas": Case(
            When(estado=CalidadInspeccion.ESTADO_ANULADA, then=Value(0)),
            default=_suma("cantidad_aprobada"),
            output_field=DecimalField(max_digits=18, decimal_places=2),
        ),
        "orden_piezas_rechazadas": _suma("cantidad_rechazada"),
    }

    def filter_queryset(self, request, queryset, view):
        if getattr(view, "action", None) != ACCION_LISTADO:
            return queryset
        return super().filter_queryset(request, queryset, view)


# --- Búsqueda y filtros ----------------------------------------------------------

# Nombre y apellido juntos: entre comillas, DRF busca la frase completa.
CAMPO_INSPECTOR_NOMBRE = "busqueda_inspector_nombre"

CAMPOS_BUSQUEDA = (
    "recepcion__folio", "recepcion__orden_compra__folio", "recepcion__proveedor__nombre",
    "recepcion__proveedor__razon_social", "recepcion__op__folio_op", "recepcion__salida_maquila__folio",
    CAMPO_INSPECTOR_NOMBRE,
)


def _ligadas_a_pedidos(request, **lookups):
    """``Q`` de las inspecciones ligadas a algún pedido de la empresa activa con
    ``lookups``; uno de otra empresa, ligado por error, no cuenta. En subconsulta: no
    repite filas."""
    empresas = empresa_ids_lectura(request.user)
    pedidos = Pedido.objects.filter(empresa_id__in=empresas, **lookups)
    return Q(recepcion__in=(
        Recepcion.objects.filter(empresa_id__in=empresas)
        .alias(**ALIAS_PEDIDO_PRINCIPAL).filter(ligadas_a(pedidos.values("pk"))).values("pk")
    ))


def _proveedor_visible(request):
    """``Q`` de las inspecciones con proveedor de la empresa activa o sin empresa."""
    return Q(recepcion__proveedor__isnull=False) & (
        Q(recepcion__proveedor__empresa__isnull=True)
        | Q(recepcion__proveedor__empresa_id__in=empresa_ids_lectura(request.user))
    )


def _inspector_visible(request):
    """``Q`` de las inspecciones cuyo inspector es empleado de la empresa activa."""
    return Q(inspector__empresa_id__in=empresa_ids_lectura(request.user))


class BusquedaInspeccionesFilter(BusquedaSoloListadoFilter):
    """``search_fields`` de la vista o el folio de cualquier pedido ligado. Cada palabra
    puede coincidir en otro campo u otro pedido, como en ``BusquedaRecepcionesFilter``.
    Sin empresa no hay filas y no se valida el texto."""

    def filter_queryset(self, request, queryset, view):
        campos = self.get_search_fields(view, request)
        if not campos or not empresa_ids_lectura(request.user):
            return queryset
        try:
            palabras = self.get_search_terms(request)
        except ValidationError as error:  # carácter nulo: DRF responde una lista sin clave
            raise error_de_parametro(self.search_param, error.detail[0])
        if not palabras:
            return queryset
        queryset = queryset.alias(**{CAMPO_INSPECTOR_NOMBRE: _INSPECTOR_NOMBRE})
        lookups = [self.construct_search(campo, queryset) for campo in campos]
        for palabra in palabras:
            condicion = _ligadas_a_pedidos(request, folio__icontains=palabra)
            for lookup in lookups:
                condicion |= Q(**{lookup: palabra})
            queryset = queryset.filter(condicion)
        return queryset


def _opcion_param(request, nombre, validas):
    """Un valor exacto de ``validas``; vacío → ``None``; otro → 400 con texto."""
    valor = (request.query_params.get(nombre) or "").strip()
    if not valor:
        return None
    if valor not in validas:
        raise error_de_parametro(nombre, f"Valor inválido. Usa {', '.join(validas)}.")
    return valor


def _rango_fechas_exacto(request):
    """``rango_fechas`` solo con ``YYYY-MM-DD``: ``parse_date`` también acepta
    ``20260301``, ``2026-3-1`` y ``2026-W10-1``."""
    for nombre in ("fecha_desde", "fecha_hasta"):
        valor = request.query_params.get(nombre)
        if not vacio(valor) and not FECHA_RE.fullmatch(valor.strip()):
            raise error_de_parametro(nombre, "Fecha inválida; formato YYYY-MM-DD.")
    return rango_fechas(request)


def leer_filtros(request):
    """``{filtro: Q}`` de los filtros presentes; inválidos → 400. Un filtro puede juntar
    dos parámetros (``pedido`` y ``con_pedido``): es lo que cada lista de ``filtros/``
    ignora. Sin empresa no hay filas y no se lee ni valida ninguno."""
    if not empresa_ids_lectura(request.user):
        return {}
    filtros = {}

    def agregar(filtro, condicion):
        filtros[filtro] = filtros.get(filtro, Q()) & condicion

    desde, hasta = _rango_fechas_exacto(request)
    if desde:
        agregar("fecha", Q(fecha__gte=desde))
    if hasta:
        agregar("fecha", Q(fecha__lte=hasta))

    pedido = entero_param(request, "pedido", positivo=True)
    if pedido is not None:
        agregar("pedido", _ligadas_a_pedidos(request, pk=pedido))
    con_pedido = booleano_param(request, "con_pedido", None)
    if con_pedido is not None:
        ligadas = _ligadas_a_pedidos(request)
        agregar("pedido", ligadas if con_pedido else ~ligadas)

    # El de la fila: una OP recibida con SM es ``OP`` (en recepciones también sale en ``SM``).
    tipo_origen = _opcion_param(request, "tipo_origen", TIPOS_ORIGEN)
    if tipo_origen is not None:
        agregar("tipo_origen", Q(recepcion__tipo_origen=tipo_origen))

    proveedor = entero_param(request, "proveedor", positivo=True)
    if proveedor is not None:
        agregar("proveedor", Q(recepcion__proveedor_id=proveedor) & _proveedor_visible(request))
    con_proveedor = booleano_param(request, "con_proveedor", None)
    if con_proveedor is not None:
        agregar("proveedor", Q(recepcion__proveedor__isnull=not con_proveedor))

    inspector = entero_param(request, "inspector", positivo=True)
    if inspector is not None:
        agregar("inspector", Q(inspector_id=inspector) & _inspector_visible(request))

    estado = _opcion_param(request, "estado", ESTADOS)
    if estado is not None:
        agregar("estado", Q(estado=estado))

    # Los de esta inspección, también anulada; ``piezas_rechazadas`` de recepciones es
    # solo de la última no anulada.
    con_rechazos = booleano_param(request, "con_rechazos", None)
    if con_rechazos is not None:
        rechazos = Exists(CalidadInspeccionDetalle.objects.filter(
            calidad_inspeccion=OuterRef("pk"), cantidad_rechazada__gt=0,
        ))
        agregar("con_rechazos", Q(rechazos) if con_rechazos else ~Q(rechazos))
    return filtros


def filtrar(qs, filtros, excepto=None):
    """``qs`` con los ``filtros`` de ``leer_filtros``, menos ``excepto``."""
    for filtro, condicion in filtros.items():
        if filtro != excepto:
            qs = qs.filter(condicion)
    return qs


# --- filtros/ y resumen/ ---------------------------------------------------------


# Con más palabras, ``filtros/`` busca una vez y reutiliza los ids: repetir la búsqueda
# en sus 5 consultas pasaba de 2 s. Con pocas no compensa otro viaje a la BD.
PALABRAS_SIN_FIJAR = 3


def _fijar_busqueda(request, qs):
    if not empresa_ids_lectura(request.user):
        return qs
    if len(BusquedaInspeccionesFilter().get_search_terms(request)) <= PALABRAS_SIN_FIJAR:
        return qs
    return CalidadInspeccion.objects.filter(pk__in=list(qs.values_list("pk", flat=True)))


def catalogos_filtros(request, qs):
    """Valores presentes en ``qs`` (alcance, ``devolucion_pendiente`` y ``search``), una
    consulta por lista (y una más si ``search`` es largo). Cada lista aplica todos los
    filtros menos el suyo."""
    filtros = leer_filtros(request)
    qs = _fijar_busqueda(request, qs.prefetch_related(None).select_related(None).order_by())

    def distintos(filtro, *campos):
        return filtrar(qs, filtros, excepto=filtro).values_list(*campos).distinct()

    recepciones = Recepcion.objects.filter(
        pk__in=filtrar(qs, filtros, excepto="pedido").values("recepcion")
    )
    pedidos = pedidos_ligados(recepciones).filter(empresa_id__in=empresa_ids_lectura(request.user))
    tipos = {tipo for tipo, in distintos("tipo_origen", "recepcion__tipo_origen")}
    estados = {estado for estado, in distintos("estado", "estado")}
    proveedores = distintos("proveedor", "recepcion__proveedor_id", "recepcion__proveedor__nombre")
    inspectores = distintos(
        "inspector", "inspector_id", "inspector__nombre", "inspector__apellido_paterno", "inspector__numero_empleado",
    )

    def por_nombre(opciones):
        return sorted(opciones, key=lambda o: (clave_orden(o["nombre"] or ""), o["id"]))

    return {
        "pedidos": sorted(
            pedidos.values("id", "folio"),
            key=lambda p: (not p["folio"], clave_orden(p["folio"] or ""), p["id"]),
        ),
        "tipos_origen": [tipo for tipo in TIPOS_ORIGEN if tipo in tipos],
        "proveedores": por_nombre(
            {"id": pk, "nombre": nombre} for pk, nombre in proveedores.filter(_proveedor_visible(request))
        ),
        "estados": [estado for estado in ESTADOS if estado in estados],
        "inspectores": por_nombre(
            # Mismo texto que ``inspector_nombre`` de la fila.
            {"id": pk, "nombre": f"{nombre} {apellido}".strip(), "numero_empleado": numero}
            for pk, nombre, apellido, numero in inspectores.filter(_inspector_visible(request))
        ),
    }


# --- OpenAPI ---------------------------------------------------------------------

PARAMETROS_FILTRO_OPENAPI = (
    OpenApiParameter("search", OpenApiTypes.STR, description=(
        "Contiene, en el folio de la recepción, OC, OP o SM, el nombre o razón social del proveedor, el nombre "
        "o apellido paterno del inspector, o el folio de cualquier pedido ligado. Varias palabras: cada una "
        "debe coincidir en algún campo o pedido; entre comillas, la frase completa."
    )),
    OpenApiParameter("fecha_desde", OpenApiTypes.DATE, description="Fecha de la inspección desde, inclusive."),
    OpenApiParameter("fecha_hasta", OpenApiTypes.DATE, description="Fecha de la inspección hasta, inclusive."),
    OpenApiParameter("pedido", OpenApiTypes.INT, description=(
        "Id de cualquier pedido ligado de la empresa, no solo el principal."
    )),
    OpenApiParameter("con_pedido", OpenApiTypes.BOOL, description=(
        "true: con algún pedido ligado de la empresa; false: sin ninguno."
    )),
    OpenApiParameter("tipo_origen", OpenApiTypes.STR, enum=TIPOS_ORIGEN, description=(
        "El `tipo_origen` de la fila. Una OP recibida con salida a maquila es `OP`, no `SM`."
    )),
    OpenApiParameter("proveedor", OpenApiTypes.INT, description=(
        "Id del proveedor de la recepción, de la empresa o sin empresa."
    )),
    OpenApiParameter("con_proveedor", OpenApiTypes.BOOL, description=(
        "true: con proveedor; false: sin proveedor (internas)."
    )),
    OpenApiParameter("inspector", OpenApiTypes.INT, description=(
        "Id del empleado de la empresa que inspeccionó."
    )),
    OpenApiParameter("estado", OpenApiTypes.STR, enum=ESTADOS, description=(
        "Resultado de la inspección (`estado`), no el `resultado` de sus renglones."
    )),
    OpenApiParameter("con_rechazos", OpenApiTypes.BOOL, description=(
        "true: algún renglón con `cantidad_rechazada` mayor a 0, también en las anuladas; false: ninguno."
    )),
    OpenApiParameter("devolucion_pendiente", OpenApiTypes.BOOL, description=(
        "Según `tiene_devolucion_pendiente` de la fila."
    )),
)
PARAMETRO_ORDERING_OPENAPI = OpenApiParameter("ordering", OpenApiTypes.STR, description=(
    "Campo de orden, `-` para descendente; varios separados por coma: " + ", ".join(CAMPOS_ORDEN) + ". "
    "`pedido_folio` es el primer pedido de la fila y `piezas_aprobadas` vale 0 en las anuladas. Los nulos al "
    "final y desempate por `id`. Sin él (o con un campo fuera de la lista), `-fecha,-id`."
))

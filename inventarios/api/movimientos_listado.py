"""Listado de movimientos de inventario en modo servidor (EC-1038).

``GET inventarios/movimientos/`` lista el ledger (``MovimientoInventario``), una fila
por movimiento (encabezado), no la bitácora (``AuditoriaEvento``): el ledger tiene
todo lo que tiene la bitácora más los caminos que no la escriben (despachos de WMS,
parte de las recepciones y los movimientos anteriores a ella).

Alcance: empresa activa; superusuario y admin de empresa ven todas sus sucursales y
el resto ``sucursales_permitidas()``, como Traspasos (``documentos_wms_visibles``).
Los filtros (``filtrar``) van
encima del alcance y sólo en ``ACCIONES_FILTRADAS``; ``?search=`` sólo en el listado
y ``resumen/`` (``BusquedaMovimientosFilter``).

El almacén de un movimiento sale de sus renglones con la precedencia de
``RUTAS_ALMACEN_POR_LADO`` (la del reporte y el detalle formal); la fila muestra el
del primer renglón que lo tenga.
"""

import re
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from django.db.models import (
    Case, CharField, Count, DecimalField, Exists, F, IntegerField, OuterRef, Q, Subquery, Sum, Value, When,
)
from django.db.models.functions import Abs, Coalesce
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter
from rest_framework import serializers

from inventarios.models import Almacen, MovimientoInventario, MovimientoInventarioDetalle, TipoMovimiento
from nucleo.kpis import entero_param
from nucleo.models import Sucursal
from nucleo.listados import BusquedaSoloListadoFilter, nombre_para_mostrar_sql
from nucleo.scope import empresa_ids_lectura

from . import origen as origen_mod
from .listados_estrictos import (
    OrdenamientoPorColumnasEstricto, filtrar_rango_fechas, inicio_del_dia, parametros_listado, valores_param,
)
from .reportes_periodo import almacen_por_lado, deltas_ajuste_auditoria, quantize_qty

ACCION_RESUMEN = "resumen"
ACCION_FILTROS = "filtros"
ACCIONES_FILTRADAS = ("list", ACCION_RESUMEN, ACCION_FILTROS)

TIPOS = tuple(TipoMovimiento.values)  # ENTRADA, SALIDA, AJUSTE, TRANSFERENCIA

# --- Alcance ---------------------------------------------------------------------


def movimientos_visibles(user):
    """Movimientos activos del ledger que ``user`` puede ver: su empresa activa (nada
    sin ella); superusuario y admin de empresa, todas sus sucursales; el resto, sus
    ``sucursales_permitidas()`` (la regla de ``documentos_wms_visibles``: un admin ve
    aquí lo mismo que en Traspasos). Lo comparten el listado, ``resumen/``,
    ``filtros/`` y los tres detalles."""
    empresa_ids = empresa_ids_lectura(user)
    if not empresa_ids:
        return MovimientoInventario.objects.none()
    qs = MovimientoInventario.objects.filter(activo=True, empresa_id__in=empresa_ids)
    if not (user.is_superuser or getattr(user, "is_admin_empresa", False)):
        qs = qs.filter(sucursal_id__in=list(user.sucursales_permitidas()))
    return qs


# --- Anotaciones de la fila ------------------------------------------------------

# ``origen.CAMPOS_ORIGEN`` va desde el renglón; aquí, desde el encabezado.
CAMPOS_ORIGEN = {nombre: ruta.removeprefix(origen_mod.M) for nombre, ruta in origen_mod.CAMPOS_ORIGEN.items()}
CAMPOS_FOLIO = tuple(CAMPOS_ORIGEN[c] for c in (
    "pedido_folio", "recepcion_folio", "transferencia_folio", "tr_picking_folio",
    "despacho_picking_folio", "op_folio", "factura_folio", "devprov_folio", "devprov_cancelada_folio",
))

CAMPO_USUARIO_NOMBRE = "sql_usuario_nombre"
USUARIO_NOMBRE = nombre_para_mostrar_sql("usuario")


def _renglones():
    return MovimientoInventarioDetalle.objects.filter(movimiento_inventario=OuterRef("pk"))


def _renglones_con_almacen():
    """Renglones del movimiento con ``almacen_origen_res``/``almacen_destino_res``."""
    return _renglones().annotate(**almacen_por_lado(TIPOS))


def _almacen_del_lado(lado):
    """Almacén del lado ``lado`` del primer renglón (por id) que lo tenga."""
    campo = f"almacen_{lado}_res"
    return Subquery(
        _renglones_con_almacen().filter(**{f"{campo}__isnull": False}).order_by("id").values(campo)[:1]
    )


def _nombre_almacen(referencia):
    return Subquery(Almacen.objects.filter(pk=OuterRef(referencia)).values("nombre")[:1])


ALMACEN_NOMBRE = Coalesce(F("almacen_origen_nombre"), F("almacen_destino_nombre"))


def anotar_fila(qs):
    """Todo lo que lee la fila, en la misma consulta del listado: documento de origen
    (LEFT JOINs por FK), usuario y sucursal, almacenes y número de renglones
    (subconsultas por la FK indexada ``movimiento_inventario_id``)."""
    return (
        qs.select_related(None)
        .annotate(**{f"o_{k}": F(v) for k, v in CAMPOS_ORIGEN.items()})
        .annotate(
            usuario_nombre=USUARIO_NOMBRE,
            sucursal_nombre=F("sucursal__nombre"),
            almacen_origen_id=_almacen_del_lado("origen"),
            almacen_destino_id=_almacen_del_lado("destino"),
            renglones=Coalesce(
                Subquery(_renglones().order_by().values("movimiento_inventario").annotate(c=Count("id")).values("c")),
                Value(0), output_field=IntegerField(),
            ),
        )
        .annotate(
            almacen_origen_nombre=_nombre_almacen("almacen_origen_id"),
            almacen_destino_nombre=_nombre_almacen("almacen_destino_id"),
        )
    )


# --- Filtros ---------------------------------------------------------------------

PARAMETROS_FILTRO_OPENAPI = (
    OpenApiParameter("tipo", OpenApiTypes.STR, description=(
        "Uno o varios tipos separados por coma: " + ", ".join(TIPOS) + "."
    )),
    OpenApiParameter("usuario", OpenApiTypes.INT, description="Id del usuario que hizo el movimiento."),
    OpenApiParameter("almacen", OpenApiTypes.INT, description=(
        "Id de almacén: movimientos con algún renglón que sale de él o entra a él (precedencia "
        "ubicación → almacén del renglón → documento, la del reporte por periodo)."
    )),
    OpenApiParameter("sucursal", OpenApiTypes.INT, description="Id de sucursal (dentro de las permitidas)."),
    OpenApiParameter("fecha_desde", OpenApiTypes.DATE, description="Desde (AAAA-MM-DD, hora de México)."),
    OpenApiParameter("fecha_hasta", OpenApiTypes.DATE, description="Hasta (AAAA-MM-DD, hora de México), inclusive."),
)
# Lo único que admiten el listado, ``resumen/`` y ``filtros/`` (#1708): otro nombre → 400.
PARAMETROS_LISTADO = parametros_listado(PARAMETROS_FILTRO_OPENAPI)


def filtrar(request, qs):
    """``tipo`` (varios por coma), ``usuario``, ``almacen``, ``sucursal`` y
    ``fecha_desde``/``fecha_hasta``. Inválidos → 400."""
    tipos = valores_param(request, "tipo", frozenset(TIPOS), "Tipo inexistente. Admite: " + ", ".join(TIPOS) + ".")
    if tipos is not None:
        qs = qs.filter(tipo_movimiento__in=tipos)
    for nombre in ("usuario", "sucursal"):
        valor = entero_param(request, nombre, positivo=True)
        if valor is not None:
            qs = qs.filter(**{f"{nombre}_id": valor})
    almacen = entero_param(request, "almacen", positivo=True)
    if almacen is not None:
        qs = qs.filter(Exists(
            _renglones_con_almacen().filter(Q(almacen_origen_res=almacen) | Q(almacen_destino_res=almacen))
        ))
    return filtrar_rango_fechas(request, qs, "fecha_movimiento")


# --- Búsqueda y orden ------------------------------------------------------------

CAMPOS_BUSQUEDA = (
    *CAMPOS_FOLIO, CAMPO_USUARIO_NOMBRE, "observaciones",
    "detalles__producto_variante__sku", "detalles__variante_produccion__sku", "detalles__producto__nombre",
)
_SINTETICO = re.compile(r"(?i)(AJ|DEV|MOV)-(\d+)")
_CAMPO_SINTETICO = {"AJ": "ajuste_inventario_id", "DEV": "devolucion_id", "MOV": "id"}


class BusquedaMovimientosFilter(BusquedaSoloListadoFilter):
    """``?search=``: cada palabra debe aparecer (contiene, sin distinguir mayúsculas) en
    algún folio del documento de origen, el nombre del usuario, las observaciones o, en
    algún renglón, el SKU (catálogo o producción) o el nombre del producto. Los folios
    sintéticos de la fila (``AJ-<id>``, ``DEV-<id>``, ``MOV-<id>``) también encuentran
    su movimiento. Los renglones van en ``EXISTS``: nunca repiten el movimiento."""

    def filter_queryset(self, request, queryset, view):
        if not self.get_search_fields(view, request):
            return queryset
        palabras = self.get_search_terms(request)
        if not palabras:
            return queryset
        queryset = queryset.annotate(**{CAMPO_USUARIO_NOMBRE: USUARIO_NOMBRE})
        for palabra in palabras:
            q = Q(**{f"{CAMPO_USUARIO_NOMBRE}__icontains": palabra}) | Q(observaciones__icontains=palabra)
            for campo in CAMPOS_FOLIO:
                q |= Q(**{f"{campo}__icontains": palabra})
            q |= Exists(_renglones().filter(
                Q(producto_variante__sku__icontains=palabra)
                | Q(variante_produccion__sku__icontains=palabra)
                | Q(producto__nombre__icontains=palabra)
            ))
            sintetico = _SINTETICO.fullmatch(palabra)
            if sintetico:
                q |= Q(**{_CAMPO_SINTETICO[sintetico.group(1).upper()]: int(sintetico.group(2))})
            queryset = queryset.filter(q)
        return queryset


# ``?ordering=`` con el nombre de la columna → ruta del ORM o anotación de ``anotar_fila``.
CAMPOS_ORDEN = {
    "id": "id",
    "fecha": "fecha_movimiento",
    "fecha_movimiento": "fecha_movimiento",
    "tipo_movimiento": "tipo_movimiento",
    "usuario_nombre": "usuario_nombre",
    "sucursal_nombre": "sucursal_nombre",
    "almacen_nombre": "almacen_nombre",
    "renglones": "renglones",
}


class OrdenamientoMovimientosFilter(OrdenamientoPorColumnasEstricto):
    rutas = CAMPOS_ORDEN
    anotaciones = {"almacen_nombre": ALMACEN_NOMBRE}


PARAMETRO_SEARCH_OPENAPI = OpenApiParameter("search", OpenApiTypes.STR, description=(
    "Contiene, en el folio del documento de origen (también AJ-, DEV-, MOV-<id>), el "
    "nombre del usuario, las observaciones o el SKU/producto de algún renglón. Varias "
    "palabras: cada una debe coincidir en algún campo."
))
PARAMETROS_LISTADO_OPENAPI = (
    OpenApiParameter("vista", OpenApiTypes.STR, enum=["lista"], description=(
        "`lista`: la fila ligera (sin documentos de origen sueltos ni observaciones). "
        "Otro valor → 400. No depende de `limit`."
    )),
    PARAMETRO_SEARCH_OPENAPI,
    OpenApiParameter("ordering", OpenApiTypes.STR, description=(
        "Campo de orden, `-` para descendente; varios separados por coma: " + ", ".join(CAMPOS_ORDEN)
        + ". Nulos al final y desempate por `id`. Sin él, más reciente primero. Otro campo → 400."
    )),
)


# --- Filas -----------------------------------------------------------------------


class MovimientoListaSerializer(serializers.Serializer):
    """Fila ligera (``?vista=lista``). Lee las anotaciones de ``anotar_fila``."""

    id = serializers.IntegerField()
    tipo_movimiento = serializers.CharField()
    fecha_movimiento = serializers.DateTimeField(allow_null=True)
    usuario = serializers.IntegerField(source="usuario_id")
    usuario_nombre = serializers.CharField(allow_null=True)
    sucursal = serializers.IntegerField(source="sucursal_id")
    sucursal_nombre = serializers.CharField(allow_null=True)
    almacen_origen = serializers.IntegerField(source="almacen_origen_id", allow_null=True)
    almacen_origen_nombre = serializers.CharField(allow_null=True)
    almacen_destino = serializers.IntegerField(source="almacen_destino_id", allow_null=True)
    almacen_destino_nombre = serializers.CharField(allow_null=True)
    origen_tipo = serializers.SerializerMethodField()
    origen_folio = serializers.SerializerMethodField()
    renglones = serializers.IntegerField()

    def _origen(self, obj):
        # La misma regla que el reporte por periodo (``origen.resolver_origen``), con los
        # valores ya anotados: cero consultas por fila.
        if not hasattr(obj, "_origen_resuelto"):
            obj._origen_resuelto = origen_mod.resolver_origen(
                obj.tipo_movimiento, obj.pk, lambda campo: getattr(obj, f"o_{campo}"),
            )
        return obj._origen_resuelto

    def get_origen_tipo(self, obj) -> str:
        return self._origen(obj)[0]

    def get_origen_folio(self, obj) -> str:
        return self._origen(obj)[1]


class MovimientoSerializer(MovimientoListaSerializer):
    """Fila completa (sin ``vista``): la ligera más observaciones y los ids de cada
    documento de origen."""

    empresa = serializers.IntegerField(source="empresa_id")
    observaciones = serializers.CharField(allow_null=True)
    origen_id = serializers.SerializerMethodField()
    pedido = serializers.IntegerField(source="pedido_id", allow_null=True)
    entrega = serializers.IntegerField(source="entrega_id", allow_null=True)
    devolucion = serializers.IntegerField(source="devolucion_id", allow_null=True)
    ajuste_inventario = serializers.IntegerField(source="ajuste_inventario_id", allow_null=True)
    recepcion = serializers.IntegerField(source="recepcion_id", allow_null=True)
    transferencia = serializers.IntegerField(source="transferencia_id", allow_null=True)
    op = serializers.IntegerField(source="op_id", allow_null=True)
    despacho = serializers.IntegerField(source="despacho_id", allow_null=True)
    factura = serializers.IntegerField(source="factura_id", allow_null=True)

    def get_origen_id(self, obj) -> int:
        return self._origen(obj)[2]


# --- resumen/ ----------------------------------------------------------------------

_DECIMAL = DecimalField(max_digits=30, decimal_places=8)
UNIDAD = Case(
    When(producto__isnull=False, then=F("producto__unidad_medida__clave")),
    default=F("producto_variante__producto__unidad_medida__clave"),
    output_field=CharField(),
)


def _clave_unidad(unidad):
    # Unidades ascendentes; los renglones sin unidad (``null``) al final.
    return (unidad is None, unidad or "")


def resumen(qs, user):
    """Las tarjetas de Movimientos sobre TODO el conjunto filtrado (no la página), en
    2 consultas (3 si hay ajustes viejos sin cantidades antes/después):

    - ``total``: movimientos; ``hoy``: los de hoy (día de México); ``ajustes``: los de
      tipo AJUSTE; ``precision``: ``(1 − ajustes/total) × 100`` con 2 decimales, 100 sin
      movimientos.
    - ``volumen``: ``[{unidad, cantidad}]``, Σ|cantidad| de los renglones por la
      ``unidad_medida`` (clave) del producto; sin producto o sin unidad, ``null`` (al
      final). En un AJUSTE ``cantidad`` es la final: cuenta |después − antes| y, sin
      esos campos, el delta de la bitácora (una vez por llave); sin ninguno, el renglón no suma.
    """
    qs = qs.order_by()
    hoy = inicio_del_dia(timezone.localdate())
    manana = inicio_del_dia(timezone.localdate() + timedelta(days=1))
    datos = qs.aggregate(
        total=Count("id"),
        hoy=Count("id", filter=Q(fecha_movimiento__gte=hoy, fecha_movimiento__lt=manana)),
        ajustes=Count("id", filter=Q(tipo_movimiento=TipoMovimiento.AJUSTE)),
    )
    total, ajustes = datos["total"], datos["ajustes"]
    precision = Decimal("100") if not total else Decimal(total - ajustes) * 100 / Decimal(total)
    return {
        "total": total,
        "hoy": datos["hoy"],
        "ajustes": ajustes,
        "precision": str(precision.quantize(Decimal("0.01"))),
        "volumen": volumen(qs, user),
    }


def volumen(qs, user):
    renglones = MovimientoInventarioDetalle.objects.filter(movimiento_inventario__in=qs.values("pk"))
    es_ajuste = Q(movimiento_inventario__tipo_movimiento=TipoMovimiento.AJUSTE)
    cantidad = Case(
        When(es_ajuste, then=Abs(F("cantidad_despues") - F("cantidad_antes"))),
        default=Abs(F("cantidad")),
        output_field=_DECIMAL,
    )
    por_unidad = defaultdict(Decimal)
    filas = renglones.annotate(unidad=UNIDAD).values("unidad").annotate(c=Sum(cantidad, output_field=_DECIMAL)).order_by()
    for fila in filas:
        if fila["c"] is not None:
            por_unidad[fila["unidad"]] += fila["c"]

    # Ajustes anteriores a ``cantidad_antes``/``cantidad_despues``: el delta de la
    # bitácora (misma llave que el reporte por periodo); sin él, no suman.
    viejos = list(
        renglones.filter(es_ajuste)
        .filter(Q(cantidad_antes__isnull=True) | Q(cantidad_despues__isnull=True))
        .annotate(unidad=UNIDAD)
        .values_list(
            "movimiento_inventario__ajuste_inventario_id", "producto_variante_id",
            "ubicacion_destino_id", "ubicacion_origen_id", "unidad",
        )
    )
    if viejos:
        deltas = deltas_ajuste_auditoria(
            empresa_ids_lectura(user), {ajuste for ajuste, *_ in viejos if ajuste},
        )
        # Cada delta de la bitácora cuenta una sola vez: dos renglones con la misma
        # llave (ajuste, variante, ubicación) no lo suman dos veces.
        consumidas = set()
        for ajuste, variante, destino, origen, unidad in viejos:
            llave = (ajuste, variante, destino or origen)
            delta = deltas.get(llave)
            if delta is not None and llave not in consumidas:
                consumidas.add(llave)
                por_unidad[unidad] += abs(delta)

    return [
        {"unidad": unidad, "cantidad": str(quantize_qty(por_unidad[unidad]))}
        for unidad in sorted(por_unidad, key=_clave_unidad)
    ]


# --- filtros/ ----------------------------------------------------------------------


def catalogos_filtros(qs):
    """Tipos, usuarios, almacenes y sucursales presentes en el conjunto (con los
    filtros, sin ``search``): 4 consultas. Las sucursales, como en ubicaciones (#1707)."""
    qs = qs.order_by()
    presentes = set(qs.values_list("tipo_movimiento", flat=True).distinct())
    usuarios = qs.values("usuario_id").annotate(nombre=USUARIO_NOMBRE).values("usuario_id", "nombre").distinct()
    renglones = MovimientoInventarioDetalle.objects.filter(
        movimiento_inventario__in=qs.values("pk")
    ).annotate(**almacen_por_lado(TIPOS))
    almacenes = Almacen.objects.filter(
        Q(pk__in=renglones.filter(almacen_origen_res__isnull=False).values("almacen_origen_res"))
        | Q(pk__in=renglones.filter(almacen_destino_res__isnull=False).values("almacen_destino_res"))
    ).values("id_almacen", "nombre")
    sucursales = Sucursal.objects.filter(pk__in=qs.values("sucursal_id")).values("id_sucursal", "nombre")
    return {
        "tipos": [t for t in TIPOS if t in presentes],
        "usuarios": sorted(
            ({"id": u["usuario_id"], "nombre": u["nombre"]} for u in usuarios),
            key=lambda u: ((u["nombre"] or "").upper(), u["id"]),
        ),
        "almacenes": sorted(
            ({"id": a["id_almacen"], "nombre": a["nombre"]} for a in almacenes),
            key=lambda a: ((a["nombre"] or "").upper(), a["id"]),
        ),
        "sucursales": sorted(
            ({"id": s["id_sucursal"], "nombre": s["nombre"]} for s in sucursales),
            key=lambda s: ((s["nombre"] or "").upper(), s["id"]),
        ),
    }

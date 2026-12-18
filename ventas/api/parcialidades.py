"""Pedidos programados por parcialidad en modo servidor (EC-1048).

``GET /api/v1/ventas/pedidos/parcialidades/`` sirve una fila por parcialidad (un
elemento de ``Pedido.programacion_conf.programaciones``) de los pedidos AUTORIZADA y
EN PROCESO, paginada, filtrada y ordenada en SQL sobre la vista
``pedido_parcialidades`` (``ventas.models.PedidoParcialidad``). Reemplaza que Mesa de
Control baje ``pedidos/?estatus=3,4&programado=true`` completo y lo aplane en el
navegador (``flattenScheduledParcialidades``): mismas filas, mismo ``indice`` y
``total_parcialidades`` (sólo cuentan los elementos que son objeto).

- Alcance: ``pedidos_visibles`` (empresa activa, superusuario incluido) sobre
  ``pedidos_base`` (sin borrados), estatus 3 y 4.
- Siempre paginado: ``{count, total_pedidos, next, previous, results}``; ``limit`` por
  defecto 50 y tope 500, como los ``selector/`` (EC-886).
- Importes (``subtotal``) con la regla de lectura del pedido (``puede_ver_contabilidad``,
  EC-784): a quien no los ve se le quita el campo de cada fila, como en el listado de
  pedidos, y se ignoran en silencio ``subtotal_min``/``subtotal_max`` y el orden por
  ``subtotal`` (#837). ``moneda`` (#1762) no revela importes y aplica siempre: acotar a
  una moneda es lo que deja comparar el rango y el orden por ``subtotal``.
- Parámetro desconocido, valor fuera de catálogo u orden fuera de la lista blanca → 400.

Consultas por petición: los permisos, un ``aggregate`` (``count`` + ``total_pedidos``) y
la página. No crecen con las filas.
"""

import operator
from functools import reduce

from django.contrib.postgres.aggregates import ArrayAgg
from django.db.models import Case, CharField, Count, DateField, F, Q, Value, When
from django.db.models.functions import Trunc
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import mixins, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from inventarios.api.listados_estrictos import validar_ordering, valores_param
from nucleo.kpis import entero_param, error_de_parametro, validar_parametros
from nucleo.listados import PaginacionOpcionalLimitOffset, filtrar_rango
from nucleo.opciones_filtros import clave_orden, mes_param, opciones_meses
from nucleo.permisos import CODIGOS_PEDIDOS_PROGRAMADOS, LecturaPorCodigo
from nucleo.selectores import q_param
from ventas.api.pedidos_listado import (
    anotar_pedido_mas_reciente, clientes_agregados, monedas_agregadas, opciones_moneda,
)
from ventas.api.selector_pedidos import razon_social_cliente_pedido_sql
from ventas.api.serializers import DESTINOS_PROGRAMACION
from ventas.models import Pedido, PedidoParcialidad
from ventas.scope import pedidos_base, pedidos_visibles
from ventas.services.clasificacion_service import rango_fecha_entrega_sql
from ventas.services.pedido_field_filter_service import puede_ver_contabilidad, quitar_campos_contabilidad_pedido

ESTATUS_PROGRAMADOS = (Pedido.ESTATUS_AUTORIZADA, Pedido.ESTATUS_EN_PROCESO)

# Mismas etiquetas que ``PEDIDO_PROGRAMACION_DESTINO_LABELS`` del front.
DESTINO_ETIQUETAS = {
    "BORDADO": "Bordado",
    "REFLEJANTE": "Reflejante",
    "CORTE_MANGA": "Corte de manga",
    "EMBARQUE": "Embarque",
    "APARTADO": "Apartado",
}
assert set(DESTINO_ETIQUETAS) == set(DESTINOS_PROGRAMACION)

SIN_FECHA = "sin_fecha"
PARCIALIDADES = ("unica", "varias")
COMENTARIOS = ("con", "sin")
# Lo que quita ``String.prototype.trim()`` del front (espacio blanco y terminadores de
# línea de ECMAScript), uno por uno: el ``\s`` de PostgreSQL depende del locale.
ESPACIOS_TRIM_JS = (
    "\t\n\x0b\x0c\r           "
    "       　﻿"
)
# Algún carácter fuera de esa lista = "con comentario".
CON_COMENTARIO_REGEX = f"[^{ESPACIOS_TRIM_JS}]"

# ``search`` (por palabras, todas deben aparecer) y ``q`` (la frase completa) buscan en
# folio, OC y cliente del pedido (razón social, nombre y RFC del snapshot congelado en
# ``pedidos``, como el listado, #1871), y en destino (código y etiqueta) y comentarios
# de la parcialidad.
CAMPOS_BUSQUEDA = (
    "pedido__folio", "pedido__oc", "pedido__cliente_razon_social", "pedido__cliente_nombre", "pedido__cliente_rfc",
    "destino", "destino_etiqueta", "comentarios",
)

# ``?ordering=`` (columna del front → ruta o expresión en la consulta). NULL al final en
# ambos sentidos. Siempre se desempata con ``ORDEN_POR_DEFECTO``: las parcialidades de un
# pedido quedan juntas y en orden, y la paginación no repite ni pierde filas.
ORDEN = {
    "folio": "pedido__folio",
    "destino": "destino",
    "cantidad": "cantidad",
    # La etiqueta del filtro de ``opciones/`` (#1763): la foto del pedido y, vacía, el catálogo.
    "cliente": razon_social_cliente_pedido_sql("pedido__"),
    "entrega": "fecha_entrega_min",
    "clasificacion": "pedido__clasificacion",
    "programacion": "ultima_programacion",
    "created_at": "pedido__created_at",
    "subtotal": "pedido__subtotal",
}
ORDEN_IMPORTES = ("subtotal",)
ORDEN_POR_DEFECTO = (
    F("pedido__created_at").desc(nulls_last=True),
    F("pedido_id").desc(),
    F("indice").asc(),
)

PARAMETROS_LISTADO = frozenset({
    "limit", "offset", "ordering", "search", "q",
    "cliente", "moneda", "clasificacion", "mes", "mes_entrega", "mes_programacion",
    "destino", "parcialidades", "comentarios", "cantidad_min", "cantidad_max",
    "subtotal_min", "subtotal_max",
})


def parcialidades_visibles(user, pedidos=None):
    """Parcialidades de los pedidos programables que ``user`` ve. ``pedidos`` (opcional)
    ya filtrado por campos del pedido; siempre se le aplica el alcance."""
    if pedidos is None:
        pedidos = pedidos_base()
    pedidos = pedidos_visibles(pedidos, user).filter(estatus__in=ESTATUS_PROGRAMADOS)
    return PedidoParcialidad.objects.filter(pedido_id__in=pedidos.values("id"))


def anotar_filas(qs):
    """Columnas del pedido de cada fila, en la misma consulta (JOIN a ``pedidos`` y ``monedas``)."""
    entrega_min, entrega_max = rango_fecha_entrega_sql("pedido__")
    return qs.annotate(
        folio=F("pedido__folio"),
        oc=F("pedido__oc"),
        estatus=F("pedido__estatus"),
        cliente_id=F("pedido__cliente_id"),
        cliente_razon_social=F("pedido__cliente_razon_social"),
        cliente_nombre=F("pedido__cliente_nombre"),
        clasificacion=F("pedido__clasificacion"),
        created_at=F("pedido__created_at"),
        fecha_confirmacion=F("pedido__fecha_confirmacion"),
        subtotal=F("pedido__subtotal"),
        moneda=F("pedido__moneda_id"),
        moneda_codigo=F("pedido__moneda__codigo_iso"),
        fecha_entrega_min=entrega_min,
        fecha_entrega_max=entrega_max,
    )


def _anotar_destino_etiqueta(qs):
    return qs.annotate(destino_etiqueta=Case(
        *[When(destino=codigo, then=Value(etiqueta)) for codigo, etiqueta in DESTINO_ETIQUETAS.items()],
        default=Value(""),
        output_field=CharField(),
    ))


def _clasificaciones(request):
    """``?clasificacion=A`` o ``A,B`` (sin distinguir mayúsculas, como el listado de
    pedidos); fuera de catálogo → 400."""
    valor = (request.query_params.get("clasificacion") or "").strip()
    if not valor:
        return None
    codigos = list(dict.fromkeys(c.strip().upper() for c in valor.split(",") if c.strip()))
    if not codigos or set(codigos) - set(Pedido.Clasificacion.values):
        raise error_de_parametro("clasificacion", f"Usa uno o varios de: {', '.join(Pedido.Clasificacion.values)}.")
    return codigos


def _opcion(request, nombre, validos):
    valor = (request.query_params.get(nombre) or "").strip()
    if valor and valor not in validos:
        raise error_de_parametro(nombre, f"Usa uno de: {', '.join(validos)}.")
    return valor or None


def _filtrar_mes(qs, campo, mes):
    if mes == SIN_FECHA:
        return qs.filter(**{f"{campo}__isnull": True})
    if mes:
        return qs.filter(**{f"{campo}__year": mes[0], f"{campo}__month": mes[1]})
    return qs


def filtrar_pedidos(request, ver_importes):
    """Filtros por campos del pedido, sobre ``pedidos`` (antes de expandir parcialidades)."""
    qs = pedidos_base()
    cliente = entero_param(request, "cliente")
    if cliente is not None:
        qs = qs.filter(cliente_id=cliente)
    # Id, como el listado de pedidos (#1762); con o sin permiso de importes.
    moneda = entero_param(request, "moneda")
    if moneda is not None:
        qs = qs.filter(moneda_id=moneda)
    clasificaciones = _clasificaciones(request)
    if clasificaciones:
        qs = qs.filter(clasificacion__in=clasificaciones)
    qs = _filtrar_mes(qs, "created_at", mes_param(request, "mes"))
    mes_entrega = mes_param(request, "mes_entrega", permitir=(SIN_FECHA,))
    if mes_entrega:
        qs = _filtrar_mes(qs.annotate(fecha_entrega_min=rango_fecha_entrega_sql()[0]), "fecha_entrega_min", mes_entrega)
    if ver_importes:
        qs = filtrar_rango(request, qs, "subtotal")
    return qs


def filtrar_parcialidades(request, qs):
    """Filtros por campos de la parcialidad (y la última programación del pedido)."""
    qs = _filtrar_mes(qs, "ultima_programacion", mes_param(request, "mes_programacion", permitir=(SIN_FECHA,)))
    destinos = valores_param(
        request, "destino", DESTINOS_PROGRAMACION, f"Usa uno o varios de: {', '.join(DESTINOS_PROGRAMACION)}.",
    )
    if destinos:
        qs = qs.filter(destino__in=destinos)
    parcialidades = _opcion(request, "parcialidades", PARCIALIDADES)
    if parcialidades == "unica":
        qs = qs.filter(total_parcialidades=1)
    elif parcialidades == "varias":
        qs = qs.filter(total_parcialidades__gt=1)
    # "Con comentario" = algo más que espacios (``comentarios.trim()`` del front).
    comentarios = _opcion(request, "comentarios", COMENTARIOS)
    if comentarios == "con":
        qs = qs.filter(comentarios__regex=CON_COMENTARIO_REGEX)
    elif comentarios == "sin":
        qs = qs.exclude(comentarios__regex=CON_COMENTARIO_REGEX)
    # Mínimo inclusivo, máximo exclusivo (``matchesRangeFilter`` del front).
    return filtrar_rango(
        request, qs, "cantidad", lambda request, nombre, campo: entero_param(request, nombre, con_signo=True),
    )


def buscar(request, qs):
    """``?q=`` (frase) y ``?search=`` (palabras, todas) sobre ``CAMPOS_BUSQUEDA``."""
    frase = q_param(request)
    palabras = q_param(request, "search").split()
    terminos = ([frase] if frase else []) + palabras
    if not terminos:
        return qs
    qs = _anotar_destino_etiqueta(qs)
    for termino in terminos:
        qs = qs.filter(reduce(operator.or_, (Q(**{f"{c}__icontains": termino}) for c in CAMPOS_BUSQUEDA)))
    return qs


def ordenar(request, view, qs, ver_importes):
    validar_ordering(request, view)
    pedido = [c.strip() for c in (request.query_params.get("ordering") or "").split(",") if c.strip()]
    terminos, vistos = [], set()
    for campo in pedido:
        nombre = campo.lstrip("-")
        if nombre in vistos or (nombre in ORDEN_IMPORTES and not ver_importes):
            continue
        vistos.add(nombre)
        expresion = F(ORDEN[nombre]) if isinstance(ORDEN[nombre], str) else ORDEN[nombre]
        terminos.append(expresion.desc(nulls_last=True) if campo.startswith("-") else expresion.asc(nulls_last=True))
    return qs.order_by(*terminos, *ORDEN_POR_DEFECTO)


class PaginacionParcialidades(PaginacionOpcionalLimitOffset):
    """Siempre pagina (sin ``limit``, 50), tope 500. ``count`` (parcialidades) y
    ``total_pedidos`` (pedidos distintos) del conjunto filtrado, en un solo
    ``aggregate``."""

    default_limit = 50

    def get_count(self, queryset):
        totales = queryset.order_by().aggregate(
            count=Count("id"), total_pedidos=Count("pedido_id", distinct=True),
        )
        self.total_pedidos = totales["total_pedidos"]
        return totales["count"]

    def get_paginated_response(self, data):
        return Response({
            "count": self.count,
            "total_pedidos": self.total_pedidos,
            "next": self.get_next_link(),
            "previous": self.get_previous_link(),
            "results": data,
        })

    def get_paginated_response_schema(self, schema):
        respuesta = super().get_paginated_response_schema(schema)
        respuesta["properties"] = {
            "count": respuesta["properties"]["count"],
            "total_pedidos": {"type": "integer", "description": "Pedidos distintos en el conjunto filtrado."},
            **{k: v for k, v in respuesta["properties"].items() if k != "count"},
        }
        respuesta["required"] = ["count", "total_pedidos", "results"]
        return respuesta


class PedidoParcialidadSerializer(serializers.Serializer):
    """Una fila: la parcialidad y las columnas de su pedido (anotadas en la consulta).
    Nombres y valores de las columnas del pedido, los de ``PedidoListSerializer``."""

    _ESTATUS = dict(Pedido.CHOICES_ESTATUS)
    _CLASIFICACIONES = dict(Pedido.Clasificacion.choices)

    # Parcialidad
    id = serializers.CharField(help_text="``<pedido_id>-<indice>``.")
    pedido_id = serializers.IntegerField()
    indice = serializers.IntegerField(help_text="Posición desde 0 entre las parcialidades del pedido.")
    total_parcialidades = serializers.IntegerField()
    destino = serializers.CharField(allow_null=True)
    cantidad = serializers.IntegerField(allow_null=True)
    comentarios = serializers.CharField(allow_blank=True)
    fecha = serializers.DateTimeField(allow_null=True)
    usuario_nombre = serializers.CharField(allow_null=True)
    # Pedido
    ultima_programacion = serializers.DateTimeField(allow_null=True)
    ultima_programacion_usuario = serializers.CharField(allow_null=True)
    folio = serializers.CharField(allow_null=True)
    oc = serializers.CharField(allow_null=True)
    estatus = serializers.IntegerField()
    estatus_display = serializers.SerializerMethodField()
    cliente_id = serializers.IntegerField(allow_null=True)
    cliente_razon_social = serializers.CharField(allow_null=True)
    cliente_nombre = serializers.CharField(allow_null=True, help_text="Nombre congelado en el pedido (#1763).")
    clasificacion = serializers.CharField(allow_null=True)
    clasificacion_display = serializers.SerializerMethodField()
    fecha_entrega_min = serializers.DateField(allow_null=True)
    fecha_entrega_max = serializers.DateField(allow_null=True)
    created_at = serializers.DateTimeField(allow_null=True)
    fecha_confirmacion = serializers.DateTimeField(allow_null=True)
    subtotal = serializers.DecimalField(
        max_digits=10, decimal_places=2, help_text="Sólo para quien ve importes (EC-784).",
    )
    moneda = serializers.IntegerField()
    moneda_codigo = serializers.CharField(
        read_only=True, allow_null=True, help_text="Código ISO de ``moneda`` (EC-1149); no depende del permiso de importes.",
    )

    def get_estatus_display(self, obj) -> str:
        return self._ESTATUS.get(obj.estatus, str(obj.estatus))

    def get_clasificacion_display(self, obj) -> str | None:
        return self._CLASIFICACIONES.get(obj.clasificacion) if obj.clasificacion else None


def _parametros_listado():
    def p(nombre, tipo, descripcion, **extra):
        return OpenApiParameter(nombre, tipo, OpenApiParameter.QUERY, description=descripcion, **extra)

    return [
        p("limit", OpenApiTypes.INT, "Filas por página (50 por defecto, tope 500)."),
        p("offset", OpenApiTypes.INT, "Desplazamiento."),
        p("search", OpenApiTypes.STR, (
            "Palabras (todas): folio, OC, cliente (razón social, nombre o RFC del pedido), destino o comentarios."
        )),
        p("q", OpenApiTypes.STR, "Frase completa, mismos campos que ``search``."),
        p("ordering", OpenApiTypes.STR, (
            f"Uno o varios de {', '.join(ORDEN)} (``-`` descendente). Siempre desempata por "
            "``-created_at, -pedido_id, indice``. ``subtotal`` se ignora sin permiso de importes."
        )),
        p("cliente", OpenApiTypes.INT, "Id del cliente del pedido."),
        p("moneda", OpenApiTypes.INT, (
            "Id de la moneda del pedido (``moneda`` de ``opciones/``); aplica también sin permiso de importes."
        )),
        p("clasificacion", OpenApiTypes.STR, "Una o varias, separadas por coma."),
        p("mes", OpenApiTypes.STR, "Mes de creación del pedido, ``AAAA-MM``."),
        p("mes_entrega", OpenApiTypes.STR, "Mes de ``fecha_entrega_min``, ``AAAA-MM`` o ``sin_fecha``."),
        p("mes_programacion", OpenApiTypes.STR, "Mes de ``ultima_programacion``, ``AAAA-MM`` o ``sin_fecha``."),
        p("destino", OpenApiTypes.STR, f"Uno o varios de {', '.join(DESTINOS_PROGRAMACION)}."),
        p("parcialidades", OpenApiTypes.STR, "``unica`` o ``varias`` (del pedido).", enum=list(PARCIALIDADES)),
        p("comentarios", OpenApiTypes.STR, "``con`` o ``sin`` comentario.", enum=list(COMENTARIOS)),
        p("cantidad_min", OpenApiTypes.INT, "Cantidad mínima (inclusiva)."),
        p("cantidad_max", OpenApiTypes.INT, "Cantidad máxima (exclusiva)."),
        p("subtotal_min", OpenApiTypes.NUMBER, "Subtotal del pedido mínimo (inclusivo); sin permiso se ignora."),
        p("subtotal_max", OpenApiTypes.NUMBER, "Subtotal del pedido máximo (exclusivo); sin permiso se ignora."),
    ]


class PedidoParcialidadViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """Pedidos programados de Mesa de Control, una fila por parcialidad (EC-1048)."""

    permission_classes = [IsAuthenticated, LecturaPorCodigo]
    codigos_lectura = {"list": CODIGOS_PEDIDOS_PROGRAMADOS, "opciones": CODIGOS_PEDIDOS_PROGRAMADOS}
    serializer_class = PedidoParcialidadSerializer
    pagination_class = PaginacionParcialidades
    filter_backends = ()
    ordering_fields = list(ORDEN)  # ``validar_ordering``

    def get_queryset(self):
        return PedidoParcialidad.objects.none()  # cada acción arma el suyo

    @extend_schema(summary="Pedidos programados, una fila por parcialidad (EC-1048)", parameters=_parametros_listado())
    def list(self, request, *args, **kwargs):
        validar_parametros(request, PARAMETROS_LISTADO)
        ver_importes = puede_ver_contabilidad(request.user)
        qs = parcialidades_visibles(request.user, filtrar_pedidos(request, ver_importes))
        qs = buscar(request, filtrar_parcialidades(request, qs))
        qs = ordenar(request, self, anotar_filas(qs), ver_importes)
        pagina = self.paginate_queryset(qs)
        filas = self.get_serializer(pagina, many=True).data
        if not ver_importes:
            for fila in filas:
                quitar_campos_contabilidad_pedido(fila)
        return self.get_paginated_response(filas)

    @extend_schema(
        summary="Opciones de los filtros de encabezado de pedidos programados",
        parameters=[],
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=["get"], url_path="opciones", pagination_class=None)
    def opciones(self, request):
        """Clientes, clasificaciones, meses (creación, entrega y programación), destinos y
        monedas (#1762) presentes en todas las parcialidades visibles, en una consulta. No
        reaccionan a los filtros, como ``pedidos/opciones/``.

        ``cliente``: una opción por cliente con la etiqueta de ``ordering=cliente``, la de su
        pedido más reciente entre los que tienen parcialidades visibles (#1763)."""
        validar_parametros(request, set())
        qs = parcialidades_visibles(request.user).annotate(fecha_entrega_min=rango_fecha_entrega_sql("pedido__")[0])
        datos = anotar_pedido_mas_reciente(qs, "pedido__").order_by().aggregate(
            clientes=clientes_agregados("pedido__"),
            clasificaciones=ArrayAgg("pedido__clasificacion", distinct=True, filter=Q(pedido__clasificacion__isnull=False)),
            meses=ArrayAgg(
                Trunc("pedido__created_at", "month", output_field=DateField()),
                distinct=True, filter=Q(pedido__created_at__isnull=False),
            ),
            meses_entrega=ArrayAgg(
                Trunc("fecha_entrega_min", "month", output_field=DateField()),
                distinct=True, filter=Q(fecha_entrega_min__isnull=False),
            ),
            sin_fecha_entrega=Count("id", filter=Q(fecha_entrega_min__isnull=True)),
            meses_programacion=ArrayAgg(
                Trunc("ultima_programacion", "month", output_field=DateField()),
                distinct=True, filter=Q(ultima_programacion__isnull=False),
            ),
            sin_programacion=Count("id", filter=Q(ultima_programacion__isnull=True)),
            destinos=ArrayAgg("destino", distinct=True, filter=Q(destino__isnull=False)),
            monedas=monedas_agregadas("pedido__"),
        )
        clasificaciones = dict(Pedido.Clasificacion.choices)
        mes_entrega = opciones_meses(datos["meses_entrega"])
        if datos["sin_fecha_entrega"]:
            mes_entrega.append({"value": SIN_FECHA, "label": "Sin fecha de entrega"})
        mes_programacion = opciones_meses(datos["meses_programacion"])
        if datos["sin_programacion"]:
            mes_programacion.append({"value": SIN_FECHA, "label": "Sin guardar"})
        destinos = set(datos["destinos"] or [])
        return Response({
            "cliente": sorted(
                ({"value": c["value"], "label": (c["label"] or "").strip()} for c in datos["clientes"] or []),
                key=lambda o: clave_orden(o["label"]),
            ),
            "clasificacion": [
                {"value": c, "label": clasificaciones.get(c, c)} for c in sorted(datos["clasificaciones"] or [])
            ],
            "mes": opciones_meses(datos["meses"]),
            "mes_entrega": mes_entrega,
            "mes_programacion": mes_programacion,
            # Orden de ``DESTINOS_PROGRAMACION``; un código fuera de catálogo (datos
            # viejos) al final, con el código como etiqueta.
            "destino": [
                {"value": d, "label": DESTINO_ETIQUETAS[d]} for d in DESTINOS_PROGRAMACION if d in destinos
            ] + [{"value": d, "label": d} for d in sorted(destinos - set(DESTINOS_PROGRAMACION))],
            "moneda": opciones_moneda(datos["monedas"]),
            "puede_ver_importes": puede_ver_contabilidad(request.user),
        })

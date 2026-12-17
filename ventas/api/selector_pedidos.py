"""Pedidos de un onboarding como selector con búsqueda en servidor (EC-1096).

``onboarding/pedidos/`` de Surtido (``wms/pickings/``) y de OB, OR y OCM
(``produccion/orden-bordado|orden-reflejante|orden-corte-manga/``): los pedidos que
ofrece la lista ``pedidos`` de su ``onboarding/``, con el contrato de los ``selector/``
(EC-886, ``nucleo/selectores.py``): ``q``, ``limit``/``offset`` (50 por omisión, tope
500) e ``ids``, siempre ``{count, next, previous, results}``.

Cada módulo pone su alcance (empresa y sucursales), su elegibilidad (la misma ``Q`` en
SQL que usa su onboarding) y su fila ligera; aquí va lo común:

- sin ``ids``: sólo los elegibles, filtrados por ``q``, contados y paginados en SQL;
- ``ids``: esos pedidos dentro del alcance, elegibles o no, sin ``q`` y, sin ``limit``,
  todos en una página. Un pedido que dejó de ser elegible sale con ``elegible: false`` y
  su saldo actual; uno fuera del alcance o dado de baja (``activo=False``) no sale,
  salvo los cancelados, que Ventas sigue leyendo por id (#1118, ``pedidos_leibles_q``). A diferencia de ``pickings/selector/``
  (EC-987), aquí ``ids`` sí salta la elegibilidad: el front fija lo ya elegido aunque
  ya no se pueda elegir;
- orden: elegibles primero y, dentro, el desempate fijo del onboarding.
"""

from functools import reduce
import operator

from django.db.models import BooleanField, Case, F, Q, Value, When
from django.db.models.functions import Coalesce, NullIf, Trim
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter
from rest_framework import serializers

from nucleo.selectores import PaginacionSelector, id_de_busqueda, ids_param, q_param
from ventas.scope import pedidos_leibles_q

#: ``q``: folio y cliente. ``cliente_nombre``, ``cliente_razon_social`` y ``cliente_rfc``
#: son la foto en el pedido que busca ``?q=`` de ``/ventas/pedidos/``
#: (``PedidoViewSet.CAMPOS_BUSQUEDA``); ``cliente__nombre`` (catálogo) es el respaldo de
#: la etiqueta de la fila cuando la foto está vacía (``nombre_cliente_pedido``, #1870).
CAMPOS_BUSQUEDA = ("folio", "cliente__nombre", "cliente_nombre", "cliente_razon_social", "cliente_rfc")

#: Columnas que leen las filas de los dos módulos; pide ``select_related("cliente", "sucursal")``.
CAMPOS_FILA = (
    "id", "folio", "cliente_id", "sucursal_id", "programacion_conf", "cliente_nombre", "cliente__nombre",
    "sucursal__nombre",
)

PARAMETROS_OPENAPI = (
    OpenApiParameter("q", OpenApiTypes.STR, description=(
        "Búsqueda por subcadena, sin distinguir mayúsculas, en el folio y en el cliente "
        "(nombre del catálogo y nombre, razón social y RFC guardados en el pedido); si son "
        "dígitos ASCII, con o sin `#` delante y con o sin ceros a la izquierda, también el "
        "id exacto del pedido."
    )),
    OpenApiParameter("limit", OpenApiTypes.INT, description="Tamaño de página (por omisión 50, máximo 500)."),
    OpenApiParameter("offset", OpenApiTypes.INT, description="Filas a saltar (por omisión 0)."),
    OpenApiParameter("ids", OpenApiTypes.STR, description=(
        "Ids separados por comas (máx. 500) para resolver lo ya elegido: sin aplicar `q` ni "
        "la elegibilidad, pero sí el alcance de empresa y sucursal. Uno que ya no es elegible "
        "sale con `elegible: false` y su saldo actual; uno fuera de alcance o dado de baja no "
        "sale (los cancelados sí, como en Ventas). Sin "
        "`limit`, todos en una página."
    )),
)


def buscar(q):
    """``Q`` de ``?q=`` sobre ``CAMPOS_BUSQUEDA``; si ``q`` es un id ("123", "#123",
    ``nucleo.selectores.id_de_busqueda``), también ese pedido (#1864). Se aplica sobre los
    elegibles del alcance: el id nunca trae un pedido ajeno ni uno que no se puede elegir."""
    condicion = reduce(operator.or_, (Q(**{f"{campo}__icontains": q}) for campo in CAMPOS_BUSQUEDA))
    if (pk := id_de_busqueda(q)) is not None:
        condicion |= Q(pk=pk)
    return condicion


def responder(request, alcance, elegible, orden, filas):
    """Página ``{count, next, previous, results}`` de pedidos.

    ``alcance``: ``Pedido`` de la empresa y sucursales del usuario, con las anotaciones
    que use ``elegible``. ``elegible``: la ``Q`` de elegibilidad del onboarding.
    ``orden``: desempate (estable, termina en ``id``). ``filas``: arma los dicts de la
    página en bloque (una consulta por página como mucho, nunca por fila).

    El paginador se instancia aquí y no por ``pagination_class`` de la acción:
    ``ListadoPaginableMixin`` declara ``pagination_class`` como propiedad, y DRF no
    puede fijarla por acción en esos viewsets."""
    ids = ids_param(request)
    if ids is not None:
        # Sin los dados de baja, con la regla de lectura de Ventas (#1118): un
        # cancelado sí sale (``elegible: false``).
        qs = alcance.filter(pedidos_leibles_q(), pk__in=ids).annotate(
            elegible=Case(When(elegible, then=Value(True)), default=Value(False), output_field=BooleanField()),
        )
        qs = qs.order_by("-elegible", *orden)
    else:
        qs = alcance.filter(elegible)
        if q := q_param(request):
            qs = qs.filter(buscar(q))
        # Todos son elegibles: el orden es el desempate.
        qs = qs.annotate(elegible=Value(True, output_field=BooleanField())).order_by(*orden)
    # Sólo lo que leen las filas (``fila_base`` y ``programacion_conf``): sin los demás
    # JSON y textos del pedido.
    qs = qs.only(*CAMPOS_FILA)
    paginador = PaginacionSelector()
    pagina = paginador.paginate_queryset(qs, request)
    return paginador.get_paginated_response(filas(pagina))


class FilaPedidoBaseSerializer(serializers.Serializer):
    """Campos comunes de la fila ligera (para OpenAPI; la fila la arma cada módulo)."""

    id = serializers.IntegerField()
    folio = serializers.CharField(allow_null=True)
    cliente = serializers.IntegerField(allow_null=True)
    cliente_nombre = serializers.CharField(allow_null=True, help_text=(
        "Nombre del cliente congelado en el pedido (el de Ventas); vacío, el del catálogo (#1870)."
    ))
    sucursal = serializers.IntegerField(allow_null=True)
    sucursal_nombre = serializers.CharField(allow_null=True)
    elegible = serializers.BooleanField(help_text=(
        "Si hoy se puede elegir (la regla del onboarding). Sólo puede ser `false` con `ids`."
    ))


def pagina_serializer(nombre, fila_serializer):
    """Serializer de OpenAPI de la página ``{count, next, previous, results}``."""
    return type(nombre, (serializers.Serializer,), {
        "count": serializers.IntegerField(),
        "next": serializers.URLField(allow_null=True),
        "previous": serializers.URLField(allow_null=True),
        "results": fila_serializer(many=True),
    })


def _texto(valor):
    """``valor`` sin espacios a los lados; ``None`` si queda vacío."""
    return (valor or "").strip() or None


def nombre_cliente_pedido(pedido):
    """Nombre del cliente de ``pedido`` (#1870): el congelado en el pedido
    (``cliente_nombre``, el que muestran y buscan Ventas y Surtido) y, sólo si está vacío
    o en blanco, el del catálogo. Sin espacios a los lados; ``None`` si no hay ninguno.
    Lee ``pedido.cliente`` sólo para el respaldo: pide ``select_related("cliente")``."""
    return _texto(pedido.cliente_nombre) or _texto(getattr(pedido.cliente, "nombre", None))


def razon_social_cliente_pedido_sql(prefijo=""):
    """Etiqueta del cliente de un pedido como expresión SQL (#1763), la del filtro y el
    orden por cliente: razón social y nombre congelados en el pedido y, si los dos están
    vacíos, razón social y nombre del catálogo. Vacío o sólo espacios cuenta como
    faltante; ``NULL`` si no hay ninguno. ``prefijo`` lleva del modelo de la consulta al
    pedido (``"pedido__"`` desde ``PedidoParcialidad``)."""
    return Coalesce(*(
        NullIf(Trim(F(f"{prefijo}{campo}")), Value(""))
        for campo in ("cliente_razon_social", "cliente_nombre", "cliente__razon_social", "cliente__nombre")
    ))


def fila_base(pedido):
    """Campos comunes de la fila, con los mismos nombres que la lista ``pedidos`` de los
    onboardings. Pide ``cliente`` y ``sucursal`` en ``select_related``."""
    return {
        "id": pedido.id,
        "folio": pedido.folio,
        "cliente": pedido.cliente_id,
        "cliente_nombre": nombre_cliente_pedido(pedido),
        "sucursal": pedido.sucursal_id,
        "sucursal_nombre": getattr(pedido.sucursal, "nombre", None),
        "elegible": pedido.elegible,
    }

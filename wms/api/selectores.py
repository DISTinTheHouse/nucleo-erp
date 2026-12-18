"""``pickings/selector/`` (lo que se puede empacar) y ``packings/selector/`` (lo que se
puede despachar), EC-987: los candidatos del onboarding, sin su tope de 50 y con
búsqueda en servidor. Mismo contrato que los selectores de catálogo (EC-886): ``q``,
``limit``, ``offset`` e ``ids``, siempre paginado.

Alcance y exclusiones salen de ``PackingService.pickings_candidatos`` y
``DespachoService.packings_candidatos``, las mismas del onboarding. A diferencia de
EC-886, ``ids`` no las salta: un documento que ya no es candidato no sale.

EC-1096: ``pickings/onboarding/pedidos/``, los pedidos del onboarding de picking con
el contrato de ``ventas/api/selector_pedidos.py`` (ahí ``ids`` sí salta la elegibilidad).
"""

from django.db.models import Q
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter
from rest_framework import serializers

from nucleo.selectores import PARAM_Q, ids_param, q_param, respuesta_selector
from ventas.api import selector_pedidos
from ventas.models import Pedido
from wms.services.despacho_service import DespachoService
from wms.services.packing_service import PackingService, movido_a_destino_q
from wms.services.picking_pipeline.catalogs import (
    pedidos_en_alcance, programaciones_de, surtido_por_destino_de_pedidos,
)
from wms.services.picking_pipeline.pendientes import pedidos_por_surtir_q

PARAMETROS_OPENAPI = (
    PARAM_Q,
    OpenApiParameter("ids", OpenApiTypes.STR, description=(
        "Ids separados por comas (máx. 500), sin aplicar `q`. Sólo regresa los que siguen "
        "siendo candidatos; sin `limit` todos caben en una página."
    )),
)


class _CandidatoSerializer(serializers.Serializer):
    """Fila de un candidato. La arma el service (``fila_candidato``), la misma del
    onboarding; los campos la describen en OpenAPI."""

    id = serializers.IntegerField()
    folio = serializers.CharField()
    pedido = serializers.IntegerField()
    pedido_folio = serializers.CharField(allow_null=True)
    cliente_nombre = serializers.CharField(allow_null=True)
    sucursal = serializers.IntegerField()
    sucursal_nombre = serializers.CharField(allow_null=True)
    almacen = serializers.IntegerField(allow_null=True)
    almacen_nombre = serializers.CharField(allow_null=True)
    almacen_actual = serializers.IntegerField(allow_null=True)
    almacen_actual_nombre = serializers.CharField(allow_null=True)
    estado = serializers.CharField()

    def to_representation(self, instance):
        return self.service.fila_candidato(instance)


class PickingCandidatoSerializer(_CandidatoSerializer):
    service = PackingService

    operador = serializers.IntegerField()
    operador_nombre = serializers.CharField()


class PackingCandidatoSerializer(_CandidatoSerializer):
    service = DespachoService

    picking = serializers.IntegerField()
    picking_folio = serializers.CharField(allow_null=True)


def _contiene(q, *campos):
    filtro = Q()
    for campo in campos:
        filtro |= Q(**{f"{campo}__icontains": q})
    return filtro


def _buscar_picking(q):
    # El almacén actual es ``almacen`` (ya incluido) o, si su TR lo movió, el destino.
    # Cliente: el nombre guardado en el pedido (el que muestra la fila, #1926) y el del
    # catálogo, su respaldo; como ``CAMPOS_BUSQUEDA`` de los selectores de pedidos.
    return _contiene(
        q, "folio", "pedido__folio", "pedido__cliente_nombre", "pedido__cliente__nombre", "almacen__nombre",
    ) | (
        movido_a_destino_q() & _contiene(q, "almacen_destino__nombre")
    )


def _buscar_packing(q):
    # Almacén: el de origen del picking y el donde se empacó (``almacen_empaque``, #1928).
    return _contiene(
        q, "folio", "pedido__folio", "pedido__cliente_nombre", "pedido__cliente__nombre",
        "picking__almacen__nombre", "almacen_empaque__nombre", "picking__folio",
    )


def _responder(view, candidatos, buscar, serializer_class):
    ids = ids_param(view.request)
    if ids is not None:
        candidatos = candidatos.filter(pk__in=ids)
    elif q := q_param(view.request):
        candidatos = candidatos.filter(buscar(q))
    return respuesta_selector(view, candidatos, serializer_class)


def pickings(view):
    # Con ``ids`` sólo suma los renglones de esos pickings.
    candidatos = PackingService.pickings_candidatos(view.request.user, ids=ids_param(view.request))
    return _responder(view, candidatos, _buscar_picking, PickingCandidatoSerializer)


def packings(view):
    candidatos = DespachoService.packings_candidatos(view.request.user)
    return _responder(view, candidatos, _buscar_packing, PackingCandidatoSerializer)


# --- EC-1096: pedidos de ``pickings/onboarding/`` --------------------------------------


class ProgramacionPedidoOnboardingSerializer(serializers.Serializer):
    destino = serializers.CharField(allow_null=True)
    # El valor del JSON tal cual: entero o con decimales (``5.0``).
    cantidad = serializers.FloatField(allow_null=True)
    comentarios = serializers.CharField(allow_blank=True)
    surtido = serializers.FloatField()
    pendiente = serializers.FloatField()


class FilaPedidoPorSurtirSerializer(selector_pedidos.FilaPedidoBaseSerializer):
    """Fila de ``pickings/onboarding/pedidos/``: la de ``pedidos`` del onboarding sin el
    ``almacen_sugerido`` de cada programación (lo trae el paso 2, ``?pedido=``)."""

    programaciones = ProgramacionPedidoOnboardingSerializer(many=True, help_text=(
        "Parcialidades programadas: `surtido` (en pickings no cancelados a ese destino) y "
        "`pendiente` por surtir, como en el onboarding."
    ))


PaginaPedidosPorSurtirSerializer = selector_pedidos.pagina_serializer(
    "PaginaPedidosOnboardingPicking", FilaPedidoPorSurtirSerializer,
)


def _filas_por_surtir(pedidos):
    # Surtido por programación de la página: una consulta agrupada, como el onboarding.
    surtido = surtido_por_destino_de_pedidos([p.pk for p in pedidos])
    return [
        {**selector_pedidos.fila_base(p), "programaciones": programaciones_de(p, surtido=surtido[p.pk])}
        for p in pedidos
    ]


def pedidos_por_surtir(request):
    """``pickings/onboarding/pedidos/`` (EC-1096): alcance de ``pedidos_en_alcance`` y
    elegibilidad ``pedidos_por_surtir_q``, las de ``PickingService.onboarding_payload``;
    mismo orden (``-id``) y sin su tope de 50."""
    user = request.user
    empresa = getattr(user, "empresa", None)
    if empresa is None:
        alcance = Pedido.objects.none()
    else:
        es_staff = getattr(user, "is_superuser", False) or getattr(user, "is_admin_empresa", False)
        alcance = pedidos_en_alcance(empresa, es_staff, user.sucursales_permitidas())
    return selector_pedidos.responder(
        request, alcance.select_related("cliente", "sucursal"), pedidos_por_surtir_q(), ("-id",), _filas_por_surtir,
    )

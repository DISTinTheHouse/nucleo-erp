"""``onboarding/pedidos/`` de OB, OR y OCM (EC-1096): los pedidos del ``onboarding/``
como selector con búsqueda en servidor (contrato en ``ventas/api/selector_pedidos.py``).

La elegibilidad es la de ``_payload_pedidos_onboarding`` (``produccion/api/views.py``),
pasada a SQL para filtrar, contar y paginar sin traer los pedidos candidatos:

1. activo, no retenido y con alguna talla marcada (``_con_talla_que``);
2. programado por mesa de control hacia el destino de la orden;
3. ``disponible = programado − Σ renglones de órdenes vivas del pedido > EPS``;
4. alguna línea con pendiente ``> EPS`` sobre las tallas marcadas con ``cantidad > 0``
   y sin muestras sin SKU, después de drenar lo asignado sin talla de su detalle en orden
   de ``id``: la cuenta de ``pendientes_por_linea``, línea por línea (``_hay_linea_pendiente``).

``programado`` sale de la vista ``pedido_parcialidades`` (``PedidoParcialidad``), la
misma lectura del JSON de ``programacion_conf`` que usa el resto del ERP; ``programar``
sólo escribe cantidades enteras, así que su suma es la del Python. La prueba de paridad
compara este conjunto con la lista del onboarding.
"""

from dataclasses import dataclass

from django.db.models import Exists, F, FloatField, OuterRef, Q, Subquery, Sum, Value, Window
from django.db.models.functions import Cast, Coalesce, Greatest, Least
from rest_framework import serializers

from produccion.models import OrdenBordadoDetalle, OrdenCorteMangaDetalle, OrdenReflejanteDetalle
from produccion.services.cancelacion_service import estatus_cancelado
from produccion.services.common import EPS_CANTIDAD, detalle_en_ordenes_vivas, tallas_contratadas_qs
from ventas.api import selector_pedidos
from ventas.models import Pedido, PedidoDetalleTalla, PedidoParcialidad


@dataclass(frozen=True)
class TipoOrden:
    """Lo que distingue a OB, OR y OCM en su onboarding: flag de la talla, destino de la
    programación y de dónde sale lo ya asignado (``cantidades_asignadas_por_pedidos``)."""

    flag: str
    destino: str
    detalle_model: type
    fk: str
    campo_estatus: str
    estatus_cancelado: int


BORDADO = TipoOrden(
    "lleva_bordado", "BORDADO", OrdenBordadoDetalle, "ob", "estatus_bordado", estatus_cancelado("bordado"),
)
REFLEJANTE = TipoOrden(
    "lleva_reflejante", "REFLEJANTE", OrdenReflejanteDetalle, "orden_r", "estatus_reflejante",
    estatus_cancelado("reflejante"),
)
CORTE_MANGA = TipoOrden(
    "lleva_corte_manga", "CORTE_MANGA", OrdenCorteMangaDetalle, "ocm", "estatus_corte",
    estatus_cancelado("corte_manga"),
)

FLOAT = FloatField()
CERO = Value(0.0, output_field=FLOAT)


def _suma(qs, llave, campo="cantidad"):
    """``Σ campo`` de ``qs`` (ya correlacionado) agrupado por ``llave``, como subconsulta;
    ``NULL`` si no hay filas."""
    return Subquery(
        qs.order_by().values(llave).annotate(t=Sum(campo)).values("t")[:1], output_field=FLOAT,
    )


def _vivos(tipo):
    return detalle_en_ordenes_vivas(tipo.detalle_model, tipo.fk, tipo.campo_estatus, tipo.estatus_cancelado)


def _hay_linea_pendiente(tipo):
    """Regla 4 del docstring del módulo, para ``Pedido`` ``OuterRef("pk")``: la misma
    cuenta de ``pendientes_por_linea``, línea por línea.

    Por talla elegible, en el orden de ``_tallas_ot_prefetch`` (``id``) dentro de su
    detalle: ``p = max(0, cantidad − asignado de su (detalle, talla))``; lo asignado sin
    talla del detalle se drena en ese orden, así que antes de la línea queda
    ``max(0, sin_talla − Σ p de las anteriores)`` y la línea se queda con
    ``p − min(eso, p)``. Pasa si alguna línea queda ``> EPS``."""
    del_pedido = OuterRef(OuterRef("pk"))  # dos niveles arriba: renglón → talla → pedido
    orden_del_pedido = f"{tipo.fk}__pedido_id"
    asignado_linea = Coalesce(_suma(_vivos(tipo).filter(**{
        "pedido_detalle_id": OuterRef("pedido_detalle_id"),
        "talla_id": OuterRef("talla_id"),
        orden_del_pedido: del_pedido,
    }), "pedido_detalle_id"), CERO)
    asignado_sin_talla = Coalesce(_suma(_vivos(tipo).filter(**{
        "pedido_detalle_id": OuterRef("pedido_detalle_id"), "talla__isnull": True, orden_del_pedido: del_pedido,
    }), "pedido_detalle_id"), CERO)
    lineas = (
        tallas_contratadas_qs(tipo.flag, pedido_detalle__pedido_id=OuterRef("pk"))
        .annotate(p=Greatest(Cast("cantidad", FLOAT) - asignado_linea, CERO))
        # Σ ``p`` hasta esta línea (inclusive) dentro de su detalle.
        .annotate(acumulado=Window(Sum("p"), partition_by=[F("pedido_detalle_id")], order_by=F("id").asc()))
        .annotate(pool_antes=Greatest(asignado_sin_talla - (F("acumulado") - F("p")), CERO))
        .annotate(resto=F("p") - Least(F("pool_antes"), F("p")))
        .filter(resto__gt=EPS_CANTIDAD)
    )
    return Exists(lineas)


def anotar_saldo(qs, tipo):
    """``programado_destino`` (``NULL`` sin programación al destino),
    ``asignado_destino`` y ``disponible_destino`` (``programado − asignado``, sin piso)."""
    programado = Subquery(
        PedidoParcialidad.objects.filter(pedido_id=OuterRef("pk"), destino=tipo.destino)
        .order_by().values("pedido_id").annotate(t=Sum("cantidad")).values("t")[:1],
    )
    asignado = Coalesce(_suma(_vivos(tipo).filter(**{
        f"{tipo.fk}__pedido_id": OuterRef("pk"), "pedido_detalle__pedido_id": OuterRef("pk"),
    }), f"{tipo.fk}__pedido_id"), CERO)
    return qs.annotate(
        programado_destino=Cast(programado, FLOAT),
        asignado_destino=asignado,
    ).annotate(disponible_destino=F("programado_destino") - F("asignado_destino"))


def elegible_q(tipo):
    """La elegibilidad del onboarding (reglas 1–4) sobre un queryset con ``anotar_saldo``."""
    return (
        Q(activo=True, retenido=False)
        & Q(Exists(PedidoDetalleTalla.objects.filter(pedido_detalle__pedido_id=OuterRef("pk"), **{tipo.flag: True})))
        & Q(programacion_conf__contains={"programaciones": [{"destino": tipo.destino}]})
        & Q(disponible_destino__gt=EPS_CANTIDAD)
        & Q(_hay_linea_pendiente(tipo))
    )


def _filas(tipo):
    from produccion.api.views import _programado_para_destino  # views importa este módulo

    def filas(pedidos):
        resultado = []
        for p in pedidos:
            # Mismo ``programado`` que la lista del onboarding: cantidad, fecha y usuario
            # del JSON; ``asignado``/``disponible`` del saldo anotado en la consulta.
            programado = _programado_para_destino(p, tipo.destino)
            if programado is not None:
                programado["asignado"] = p.asignado_destino
                programado["disponible"] = max(0.0, programado["cantidad"] - p.asignado_destino)
            resultado.append({
                **selector_pedidos.fila_base(p),
                "programado": programado,
                "disponible_programado": programado["disponible"] if programado else None,
            })
        return resultado

    return filas


def responder(request, tipo, empresa, sucursal_ids):
    """``sucursal_ids``: ``_sucursales_onboarding(user)`` (``None`` = todas las de la
    empresa)."""
    if empresa is None or (sucursal_ids is not None and not sucursal_ids):
        alcance = Pedido.objects.none()
    else:
        alcance = Pedido.objects.filter(
            empresa=empresa, **({} if sucursal_ids is None else {"sucursal_id__in": sucursal_ids}),
        )
    alcance = anotar_saldo(alcance.select_related("cliente", "sucursal"), tipo)
    # Mismo orden que el onboarding.
    return selector_pedidos.responder(request, alcance, elegible_q(tipo), ("-created_at", "-id"), _filas(tipo))


class ProgramadoPedidoOnboardingSerializer(serializers.Serializer):
    cantidad = serializers.FloatField()
    fecha = serializers.CharField(allow_null=True)
    usuario_nombre = serializers.CharField(allow_null=True)
    asignado = serializers.FloatField()
    disponible = serializers.FloatField()


class FilaPedidoOrdenSerializer(selector_pedidos.FilaPedidoBaseSerializer):
    """Fila de ``onboarding/pedidos/`` de OB, OR y OCM: la de la lista ``pedidos`` del
    onboarding sin ``detalles``."""

    programado = ProgramadoPedidoOnboardingSerializer(allow_null=True, help_text=(
        "Lo programado al destino (`null` sin programación): `asignado` en órdenes vivas y "
        "`disponible` = programado − asignado (mínimo 0)."
    ))
    disponible_programado = serializers.FloatField(allow_null=True, help_text="`programado.disponible`.")


PaginaPedidosOrdenSerializer = selector_pedidos.pagina_serializer(
    "PaginaPedidosOnboardingOrden", FilaPedidoOrdenSerializer,
)

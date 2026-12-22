from dataclasses import dataclass
import logging

from django.db.models.functions import JSONObject
from django.contrib.postgres.expressions import ArraySubquery
import math
import re
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import Sum, Count, Exists, F, IntegerField, OuterRef, Prefetch, Q, Subquery, Value, prefetch_related_objects
from django.db.models.functions import Coalesce
from django_filters.rest_framework import DjangoFilterBackend
from django.db import IntegrityError, transaction
from collections import defaultdict
from django.utils import timezone
from rest_framework import serializers, status, viewsets, mixins
from rest_framework.decorators import action
from rest_framework.viewsets import GenericViewSet
from rest_framework.response import Response
from rest_framework.exceptions import MethodNotAllowed, PermissionDenied, ValidationError
from rest_framework.pagination import PageNumberPagination

from ventas.models import CotizacionDetalle, Pedido, PedidoDetalleTalla
from ventas.services.sku_produccion_service import detalles_de_muestra, nombre_es_muestra, variantes_produccion_activas
from usuarios.models import Usuario
from nucleo.models import Sucursal
from nucleo.scope import sucursales_permitidas_q
from seguridad.role_identity import (
    CLAVE_DEPARTAMENTO_PRODUCCION,
    usuario_tiene_clave_departamento,
)

from nucleo.kpis import entero_param, error_de_parametro, rango_fechas, TOPE_DRILL_DOWN, validar_parametros
from nucleo.selectores import q_param
from nucleo.errores import errores_por_renglon
from nucleo.listados import (
    BusquedaSoloListadoFilter,
    ListadoEstrictoMixin,
    ListadoPaginableMixin,
    OrdenamientoDeVista,
    booleano_param,
    estatus_param,
    nombre_para_mostrar_sql,
    nombre_para_mostrar_usuario,
    recortar,
)
from nucleo.permisos import (
    CODIGOS_PRODUCCION_ALTA_OP,
    CODIGOS_PRODUCCION_CM,
    CODIGOS_PRODUCCION_OB,
    CODIGOS_PRODUCCION_OP,
    CODIGOS_PRODUCCION_OR,
    LecturaPorCodigo,
    permisos_de_la_peticion,
)
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated
from produccion.services.common import EPS_CANTIDAD, config_como_dict, pendientes_por_linea
from produccion.scope import (
    ordenes_bordado_base,
    ordenes_bordado_visibles,
    ordenes_corte_manga_base,
    ordenes_corte_manga_visibles,
    ordenes_produccion_base,
    ordenes_produccion_visibles,
    ordenes_reflejante_base,
    ordenes_reflejante_visibles,
)

from produccion.models import (
    PreOrdenEvento,
    PreOrdenProduccion,
    PreOrdenProduccionDetalle,
    CorteMangaAvances,
    ListaMaterialBom,
    BomDetalle,
    OrdenProduccion,
    OrdenProduccionDetalle,
    OrdenProduccionPedido,
    OrdenProduccionRutaCritica,
    ConsumoProduccion,
    ProductoTerminadoEntradas,
    OrdenesBordado,
    OrdenBordadoDetalle,
    BordadoAvances,
    BordadoIncidencias,
    OrdenesReflejante,
    OrdenReflejanteDetalle,
    ReflejanteAvances,
    ReflejanteIncidencias,
    OrdenesCorteManga,
    OrdenCorteMangaDetalle
)

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import inline_serializer
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema, extend_schema_view

from produccion.api.serializers import (
    anotar_pre_orden,
    CorteMangaAvancesSerializer,
    leer_mapa_pdt,
    nombre_cancelado_por,
    AltaCatalogoInputSerializer,
    ConsumoPorTallaInputSerializer,
    ConsumoPorTallaSerializer,
    ListaMaterialBomConOpsSerializer,
    ListaMaterialBomSerializer,
    BomDetalleSerializer,
    BomBulkItemSerializer,
    OrdenProduccionSerializer,
    OrdenProduccionListSerializer,
    OrdenProduccionRutaCriticaSerializer,
    ConsumoProduccionSerializer,
    ProductoTerminadoEntradasSerializer,
    OrdenBordadoSerializer,
    OrdenBordadoListSerializer,
    OrdenBordadoListaLigeraSerializer,
    OrdenBordadoRetrieveSerializer,
    BordadoAvancesSerializer,
    BordadoIncidenciasSerializer,
    OrdenReflejanteSerializer,
    OrdenReflejanteEditarSerializer,
    OrdenReflejanteListSerializer,
    OrdenReflejanteListaLigeraSerializer,
    OrdenReflejanteRetrieveSerializer,
    ReflejanteAvancesSerializer,
    ReflejanteIncidenciasSerializer,
    OrdenesCorteMangaSerializer,
    OrdenesCorteMangaEditarSerializer,
    OrdenesCorteMangaListSerializer,
    OrdenesCorteMangaListaLigeraSerializer,
    OrdenesCorteMangaRetrieveSerializer,
    PedidoEspecialListSerializer,
    PedidoEspecialDetailSerializer,
    VarianteProduccionOnboardingSerializer,
    VarianteProduccionSerializer,
)
from catalogo.models import CategoriaProducto, Producto, ProductoVariante, TipoProducto, VarianteProductoProduccion
from catalogo.codigos import siguiente_codigo_producto
from catalogo.tallas import ordenar_tallas
from catalogo.api.views import CODIGO_PRODUCTO_TERMINADO
from inventarios.models import Existencia

from produccion.services.orden_bordado_service import OrdenBordadoService
from produccion.services.orden_reflejante_service import OrdenReflejanteService
from produccion.services.orden_produccion_service import OrdenProduccionService
from produccion.services import estatus_op_service
from produccion.services.recalculo_consumo_service import RecalculoConsumoTelaService
from produccion.services.orden_corte_manga_service import OrdenCorteMangaService
from produccion.api import onboarding_pedidos as pedidos_onboarding
from wms.services.picking_pipeline.context import parse_pk_estricto

logger = logging.getLogger(__name__)


def _tallas_ot_prefetch(flag, con_variante=False):
    """``Prefetch`` de las tallas elegibles para una orden de trabajo.

    Filtra en la BD por el flag y por ``cantidad > 0`` —el mismo criterio que
    ``services.common.tallas_orden_trabajo_qs`` aplica al crear la orden—, así
    que el GET deja de ofrecer renglones que el POST rechaza.

    Sustituye a filtrar con ``det.tallas.filter(...)`` dentro del loop: eso
    ignora la caché del prefetch y dispara una query por ``PedidoDetalle``,
    dejando además inservible el ``prefetch_related`` del queryset.
    """
    qs = (
        PedidoDetalleTalla.objects
        .filter(**{flag: True}, cantidad__gt=0)
        .select_related("talla")
        .order_by("id")
    )
    if con_variante:
        qs = qs.select_related("variante__producto")
    return Prefetch("detalles__tallas", queryset=qs)


def _programado_para_destino(pedido, destino):
    """Lo que mesa de control programó para este pedido hacia ``destino``
    (``ventas.Pedido.programacion_conf``), o ``None`` si no hay nada.

    Es solo informativo (cantidad agregada, sin desglose por producto/talla —
    ver ``ventas.api.views.PedidoViewSet.programar``): bordado/reflejante/corte
    de manga siguen resolviendo sus líneas reales desde
    ``PedidoDetalleTalla.lleva_*=True``, esto sólo les dice de un vistazo qué
    pedidos ya fueron programados y cuántas piezas les tocan.
    """
    filas = [
        fila
        for fila in ((pedido.programacion_conf or {}).get("programaciones") or [])
        if isinstance(fila, dict) and fila.get("destino") == destino
    ]
    if not filas:
        return None
    return {
        "cantidad": sum(float(fila.get("cantidad") or 0) for fila in filas),
        "fecha": filas[-1].get("fecha"),
        "usuario_nombre": filas[-1].get("usuario_nombre"),
    }


def _sucursales_onboarding(user):
    """Sucursales cuyos pedidos ofrece el GET de onboarding de OB/OR/OCM, con la
    misma regla que su POST (``_pedido_en_alcance``) y que ``produccion/scope.py``
    (EC-880): ``None`` = todas las de la empresa activa para superusuario e
    ``is_admin_empresa``; ``sucursales_permitidas()`` para el resto (#1446)."""
    if user.is_superuser or user.is_admin_empresa:
        return None
    return user.sucursales_permitidas()


def _payload_pedidos_onboarding(pedidos_qs, config_attr, cantidades_asignadas_fn,
                                incluir_config_crudo=False, destino_programacion=None,
                                incluir_sku=False, sucursal_ids_existencias=(),
                                incluir_existencias=True, incluir_nombre_externo=False):
    """Arma la lista ``pedidos`` del GET de onboarding de órdenes de trabajo.

    Compartido por Bordado / Reflejante / Corte de Manga: los tres emitían el
    mismo bloque verbatim y sólo divergen en el flag de la talla (ya resuelto
    por el ``Prefetch``) y en el campo de configuración (``config_attr``).

    Por línea agrega ``cantidad_asignada``/``cantidad_pendiente`` sobre lo ya
    programado en órdenes activas, y descarta el pedido que no tenga ninguna
    línea con saldo. El descarte se decide **antes** de construir los dicts:
    parsear ``*_config``, ubicaciones, foto y notas de un pedido ya cubierto
    era trabajo que se tiraba a la basura.

    ``incluir_config_crudo`` añade a cada línea el ``*_config`` SIN NORMALIZAR,
    bajo una clave con el nombre del propio campo (``config_attr``). Es opt-in
    porque los cuatro campos derivados de arriba —``posicion_sugerida``,
    ``ubicaciones``, ``foto``, ``notas``— sólo saben leer un config con forma de
    OBJETO, que es la de bordado y corte de manga; el de reflejante es un
    ARREGLO, así que ``config_como_dict`` lo convierte en ``{}`` y esos cuatro
    salen vacíos: el endpoint devolvía 200 pero SIN un solo dato de reflejante,
    y el Paso 2 del alta de OR no tenía nada que pintar.

    No se emite para los tres por igual —que sería lo genérico— porque eso
    cambiaría el shape de las respuestas de Bordado y Corte de Manga, que hoy
    ya son correctas. Se activa sólo donde falta el dato.

    ``incluir_nombre_externo`` (Reflejante y Corte de Manga, EC-964) añade a cada
    línea ``producto_nombre_externo``: el nombre de la muestra, que no tiene
    ``producto`` de catálogo. Opt-in para no cambiar la respuesta de Bordado.
    ``incluir_existencias=False`` (esos dos mismos) publica el SKU sin
    ``existencias``: se ahorra la query agregada, que sólo usa Bordado.
    """
    # Retenido por mesa de control: no se ofrece (el alta lo rechazaría).
    pedidos_qs = pedidos_qs.filter(retenido=False)
    if destino_programacion:
        # El gate de ``_programado_para_destino`` (abajo), ya en SQL: sin una
        # fila de ``programaciones`` hacia este destino el pedido se descartaba
        # en Python DESPUÉS de traer sus líneas, tallas, productos y colores.
        # JSONB ``@>`` con la misma igualdad exacta de ``destino``; el gate de
        # Python se queda para lo demás (cantidad, fecha, usuario) (EC-1025).
        pedidos_qs = pedidos_qs.filter(
            programacion_conf__contains={"programaciones": [{"destino": destino_programacion}]}
        )
    pedidos_lista = list(pedidos_qs)
    por_linea, sin_talla = cantidades_asignadas_fn([p.id for p in pedidos_lista])
    # Lo asignado por ``pedido_detalle`` con TODAS sus tallas, elegibles o no:
    # el tope del POST (``exigir_tope_programado``) suma todo lo que hay en
    # órdenes activas, aunque después se desmarque el ``lleva_*`` de una talla
    # (#1444).
    asignado_por_detalle = dict(sin_talla)
    for (det_id, _talla_id), cantidad in por_linea.items():
        asignado_por_detalle[det_id] = asignado_por_detalle.get(det_id, 0.0) + cantidad

    existencias = {}
    if incluir_sku and incluir_existencias:
        # ``incluir_sku`` (Bordado, Reflejante y Corte de Manga): se descartan las
        # líneas de MUESTRA sin SKU (sin ``variante`` de catálogo ni ``sku_muestra``)
        # y cada línea publica ``sku``/``sku_proscai`` (+ ``existencias`` con
        # ``incluir_existencias``). Las existencias se suman en UNA query agregada
        # por las variantes de todo el payload.
        variante_ids = {
            dt.variante_id
            for p in pedidos_lista for det in p.detalles.all() for dt in det.tallas.all()
            if dt.variante_id
        }
        if variante_ids:
            existencias = {
                r["producto_variante_id"]: float(r["total"] or 0)
                for r in Existencia.objects.filter(
                    producto_variante_id__in=variante_ids,
                    # Mismo alcance que el endpoint (empresa + sucursales del usuario) y solo
                    # prenda terminada disponible: almacenes PT ACTIVOS (#518). No cuentan MP,
                    # proceso, cuarentena, devolución ni tránsito.
                    almacen__empresa_id=pedidos_lista[0].empresa_id,
                    # ``None``: todas las sucursales de la empresa (superusuario/admin).
                    **({} if sucursal_ids_existencias is None
                       else {"almacen__sucursal_id__in": sucursal_ids_existencias}),
                    almacen__estatus="ACTIVO",
                    almacen__tipo_almacen="PT",
                ).values("producto_variante_id").annotate(total=Sum("cantidad"))
            }

    pedidos_payload = []
    for p in pedidos_lista:
        pares = [(det, dt) for det in p.detalles.all() for dt in det.tallas.all()
                 if not incluir_sku or dt.variante_id or dt.sku_muestra
                 or not nombre_es_muestra(det.producto_nombre_externo)]
        pendientes = pendientes_por_linea(
            [(det.id, dt.talla_id, float(dt.cantidad or 0)) for det, dt in pares],
            por_linea,
            sin_talla,
        )
        if not any(pendiente > 0 for _asignada, pendiente in pendientes):
            continue

        # Filtro fijo: bordado/reflejante/corte de manga sólo arman OT sobre
        # pedidos que mesa de control ya programó explícitamente hacia este
        # destino (``PATCH /pedidos/{id}/programar/``). Sin programación, el
        # pedido no aparece aquí aunque tenga saldo pendiente por bordar/etc.
        programado = _programado_para_destino(p, destino_programacion) if destino_programacion else None
        if destino_programacion and programado is None:
            continue
        if programado is not None:
            # Lo programado a este destino que aún no está en órdenes activas (todo
            # el pedido, piezas sin talla incluidas). Cubierto -> el pedido sale.
            ya = sum(asignado_por_detalle.get(det.id, 0.0) for det in p.detalles.all())
            disponible = max(0.0, programado["cantidad"] - ya)
            if disponible <= EPS_CANTIDAD:
                continue
            programado["asignado"] = ya
            programado["disponible"] = disponible

        lineas = []
        for (det, dt), (cantidad_asignada, cantidad_pendiente) in zip(pares, pendientes):
            # ``config_como_dict``, no ``or {}``: ``reflejante_config`` es un
            # ARREGLO en el 100% de las filas reales, así que las cinco lecturas
            # de ``cfg`` de aquí abajo (``ubicaciones``, ``foto``, ``notas``,
            # ``posicion``) reventaban con ``AttributeError: 'list' object has
            # no attribute 'get'`` y el GET de onboarding de OR respondía 500.
            # El helper es el mismo que ya usa el retrieve (ver
            # ``services.common.config_como_dict``).
            cfg_crudo = getattr(dt, config_attr, None)
            cfg = config_como_dict(cfg_crudo)
            ubicaciones = cfg.get("ubicaciones") or []
            if isinstance(ubicaciones, list) and ubicaciones:
                primera_ubic = ubicaciones[0] or {}
            else:
                primera_ubic = {}
            foto = None
            for k in ("foto", "imagen", "imagen_url", "foto_url"):
                v = cfg.get(k)
                if v:
                    foto = {"url": v} if isinstance(v, str) else v
                    break
            notas = next(
                (cfg[k] for k in ("notas", "observaciones", "comentarios") if cfg.get(k)),
                None,
            )
            tipos_servicio = []
            tipos_servicio_display = []
            if config_attr == "bordado_config":
                ts = cfg.get("tipos_servicio") if isinstance(cfg, dict) else None
                if isinstance(ts, list):
                    tipos_servicio = ts
                    from ventas.servicios_bordado import tipos_servicio_display_list
                    tipos_servicio_display = tipos_servicio_display_list(ts)
            linea = {
                "pedido_detalle_talla_id": dt.id,
                "pedido_detalle_id": det.id,
                "producto_id": det.producto_id,
                "producto_nombre": getattr(det.producto, "nombre", None),
                "talla_id": getattr(dt.talla, "id", None),
                "talla_nombre": getattr(dt.talla, "nombre", None),
                "color_id": getattr(det, "color_id", None),
                "color_nombre": getattr(getattr(det, "color", None), "nombre", None),
                "cantidad_pedido": float(dt.cantidad or 0),
                "cantidad_asignada": cantidad_asignada,
                "cantidad_pendiente": cantidad_pendiente,
                "posicion_sugerida": (
                    cfg.get("posicion")
                    or primera_ubic.get("codigo")
                    or primera_ubic.get("nombre")
                    or None
                ),
                "ubicaciones": ubicaciones if isinstance(ubicaciones, list) else [],
                "foto": foto,
                "notas": notas,
                "tipos_servicio": tipos_servicio,
                "tipos_servicio_display": tipos_servicio_display,
            }
            if incluir_sku:
                var = dt.variante
                linea["sku"] = var.sku if var else dt.sku_muestra
                # El código Proscai del PRODUCTO (contrato del front desde EC-1054), con el
                # de la variante sólo si el del producto está vacío: en el catálogo oficial
                # el de la variante es el SKU (EC-1057). Los dos, además, por separado
                # (#1684): el del producto de la línea (null en muestras) y el de la variante.
                linea["sku_proscai"] = (var.producto.cod_proscai or var.cod_proscai or None) if var else None
                linea["producto_cod_proscai"] = getattr(det.producto, "cod_proscai", None) or None
                linea["variante_cod_proscai"] = (var.cod_proscai or None) if var else None
                if incluir_existencias:
                    linea["existencias"] = existencias.get(dt.variante_id, 0) if var else None
            if incluir_nombre_externo:
                linea["producto_nombre_externo"] = det.producto_nombre_externo
            if incluir_config_crudo:
                # El config ÍNTEGRO, con todos sus elementos y sus claves
                # verbatim. Misma clave, misma forma y mismo ``or None`` que
                # publica el retrieve (``OrdenReflejanteDetalleSerializer
                # .get_reflejante_config``), para que el mismo nombre signifique
                # lo mismo en los dos endpoints.
                linea[config_attr] = cfg_crudo or None
            lineas.append(linea)
        # Por línea del pedido y, dentro, tallas de chica a grande, como los ``detalles``
        # de la orden (EC-1080). Solo la salida: ``pendientes_por_linea`` ya repartió
        # sobre ``pares`` en su orden por ``id``.
        lineas = ordenar_tallas(
            sorted(lineas, key=lambda l: l["pedido_detalle_id"]),
            talla=lambda l: l["talla_nombre"], grupo=lambda l: l["pedido_detalle_id"],
        )

        pedidos_payload.append({
            "id": p.id,
            "folio": p.folio,
            "cliente": p.cliente_id,
            "cliente_nombre": pedidos_onboarding.selector_pedidos.nombre_cliente_pedido(p),
            "sucursal": p.sucursal_id,
            "sucursal_nombre": getattr(p.sucursal, "nombre", None),
            "detalles": lineas,
            "programado": programado,
            # Tope para la orden nueva: programado al destino − Σ órdenes activas.
            "disponible_programado": programado["disponible"] if programado else None,
        })
    return pedidos_payload


# --- EC-1097: GET de ``onboarding/`` de OB, OR y OCM ------------------------------------

#: ``vista`` del GET de onboarding (EC-1097). ``detalle`` con ``pedido``: sólo ``pedidos``
#: (el paso 2); ``catalogos`` sin ``pedido``: sólo ``preview`` (el paso 1, que elige el
#: pedido en ``onboarding/pedidos/``). Otro valor, o ``detalle`` sin ``pedido``, no cambia
#: nada, como ``?vista=`` de los onboardings de WMS (EC-987).
VISTA_ONBOARDING_DETALLE = "detalle"
VISTA_ONBOARDING_CATALOGOS = "catalogos"


@dataclass(frozen=True)
class _OnboardingOrden:
    """Lo que distingue el GET de onboarding de OB, OR y OCM: flag de la talla, campo de
    configuración, destino programado, servicio que cuenta lo ya asignado, folio de la
    vista previa y las opciones de ``_payload_pedidos_onboarding`` de cada uno."""

    codigos_lectura: tuple
    flag: str
    config_attr: str
    destino: str
    servicio: type
    clave_preview: str
    funcion_preview: str
    opciones: dict


_ONBOARDING_OB = _OnboardingOrden(
    CODIGOS_PRODUCCION_OB, "lleva_bordado", "bordado_config", "BORDADO", OrdenBordadoService,
    "folio_ob_sugerido", "preview_ob_folio", {"incluir_sku": True},
)
_ONBOARDING_OR = _OnboardingOrden(
    CODIGOS_PRODUCCION_OR, "lleva_reflejante", "reflejante_config", "REFLEJANTE", OrdenReflejanteService,
    "folio_or_sugerido", "preview_or_folio",
    {
        # Sólo reflejante: su config es un ARREGLO, así que los cuatro campos derivados
        # (``posicion_sugerida``/``ubicaciones``/``foto``/``notas``) salen vacíos y sin
        # esto la línea no llevaría NINGÚN dato de reflejante. Bordado y corte de manga
        # tienen config con forma de objeto y ya lo publican por esa vía.
        "incluir_config_crudo": True,
        # Muestras como en Bordado (EC-964): sin SKU no se ofrecen; con SKU salen con
        # ``sku`` y ``producto_nombre_externo``. Sin existencias: no se usan aquí y
        # costarían una query más.
        "incluir_sku": True, "incluir_existencias": False, "incluir_nombre_externo": True,
    },
)
_ONBOARDING_OCM = _OnboardingOrden(
    CODIGOS_PRODUCCION_CM, "lleva_corte_manga", "corte_manga_config", "CORTE_MANGA", OrdenCorteMangaService,
    "folio_ocm_sugerido", "preview_ocm_folio",
    # Como Reflejante (EC-964), sin el config crudo.
    {"incluir_sku": True, "incluir_existencias": False, "incluir_nombre_externo": True},
)


def _vista_onboarding_orden(request):
    """``(pedido_id, vista)`` del GET de onboarding de OB, OR y OCM (EC-1097).

    ``pedido`` no numérico o ``<= 0``: 400 con su clave (``parse_pk_estricto``, como
    Surtido). ``vista=catalogos`` con ``pedido``: 400, porque piden cosas opuestas.
    ``vista`` es ``None`` cuando no cambia la respuesta."""
    pedido_id = parse_pk_estricto(request.query_params.get("pedido"), "pedido")
    vista = request.query_params.get("vista")
    if vista == VISTA_ONBOARDING_CATALOGOS and pedido_id is not None:
        raise error_de_parametro(
            "vista", "`catalogos` no trae pedidos: no se combina con `pedido` (usa `vista=detalle`).",
        )
    if vista == VISTA_ONBOARDING_CATALOGOS or (vista == VISTA_ONBOARDING_DETALLE and pedido_id is not None):
        return pedido_id, vista
    return pedido_id, None


def _preview_folio_onboarding(user, empresa, funcion):
    """Folio siguiente con la sucursal por omisión del usuario, sólo si es de la empresa
    activa (#1039); ``None`` sin serie, con el rango agotado o si falla.

    #1874: la vista previa no bloquea el formulario, pero un error inesperado (BD, formato
    de la serie, un bug) queda en el log con su traza: antes se veía igual que "sin serie"
    y solo se descubría en el alta, que sí consume folio."""
    sucursal_default = getattr(user, "sucursal_default", None)
    if sucursal_default is None or sucursal_default.empresa_id != empresa.pk:
        return None
    try:
        from produccion.utils import folios

        return getattr(folios, funcion)(empresa.pk, sucursal_default.pk)
    except Exception:
        logger.exception(
            "No se pudo calcular la vista previa del folio (%s) de la empresa %s, sucursal %s.",
            funcion, empresa.pk, sucursal_default.pk,
        )
        return None


def _onboarding_orden_get(request, tipo):
    """GET de ``onboarding/`` de OB, OR y OCM: ``pedidos`` (con ``detalles`` por talla),
    ``operadores`` y ``preview``. Pide el código ``R-`` aquí y no en ``codigos_lectura``,
    que es por acción: ahí también lo exigía a la POST de alta (EC-1097).

    - Sin parámetros: la respuesta de siempre.
    - ``?pedido=``: ``pedidos`` acotada a ese pedido, ``[]`` si no existe, está fuera de
      alcance o ya no es elegible (la elegibilidad no cambia; como
      ``recepciones/onboarding/?orden_compra_id=``, #1578). Con ``vista=detalle``, sin
      ``operadores`` ni ``preview``.
    - ``?vista=catalogos``: sólo ``preview``; los pedidos se eligen en
      ``onboarding/pedidos/`` y ``operadores`` no lo usa el alta (``usuario_asignado`` es
      siempre quien la crea).
    """
    if not any(c in permisos_de_la_peticion(request) for c in tipo.codigos_lectura):
        raise PermissionDenied(LecturaPorCodigo.message)
    pedido_id, vista = _vista_onboarding_orden(request)
    con_pedidos = vista != VISTA_ONBOARDING_CATALOGOS
    con_operadores = vista is None
    con_preview = vista != VISTA_ONBOARDING_DETALLE

    def respuesta(pedidos=(), operadores=(), preview=None):
        payload = {}
        if con_pedidos:
            payload["pedidos"] = list(pedidos)
        if con_operadores:
            payload["operadores"] = list(operadores)
        if con_preview:
            payload["preview"] = {tipo.clave_preview: preview}
        return Response(payload)

    user = request.user
    empresa = getattr(user, "empresa", None)
    if empresa is None:
        return respuesta()
    sucursal_ids = _sucursales_onboarding(user)
    if sucursal_ids is not None and not sucursal_ids:
        return respuesta()

    pedidos_payload = ()
    if con_pedidos:
        pedidos_qs = (
            Pedido.objects.filter(
                empresa=empresa,
                activo=True,
                **({} if sucursal_ids is None else {"sucursal_id__in": sucursal_ids}),
                **({} if pedido_id is None else {"pk": pedido_id}),
            )
            .filter(_con_talla_que(tipo.flag))
            .select_related("cliente", "sucursal")
            .prefetch_related(
                "detalles",
                _tallas_ot_prefetch(tipo.flag, con_variante=True),
                "detalles__producto",
                "detalles__color",
            )
            .order_by("-created_at", "-id")
        )
        pedidos_payload = _payload_pedidos_onboarding(
            pedidos_qs,
            tipo.config_attr,
            tipo.servicio.cantidades_asignadas_por_pedidos,
            destino_programacion=tipo.destino,
            sucursal_ids_existencias=sucursal_ids,
            **tipo.opciones,
        )

    operadores = ()
    if con_operadores:
        operadores = [
            {"id": u.id, "nombre": nombre_para_mostrar_usuario(u)}
            for u in Usuario.objects.filter(empresa=empresa, is_active=True).order_by(
                "first_name", "last_name", "email",
            )
        ]
    preview = _preview_folio_onboarding(user, empresa, tipo.funcion_preview) if con_preview else None
    return respuesta(pedidos_payload, operadores, preview)


def _onboarding_orden_schema(clave_preview):
    """OpenAPI del GET de ``onboarding/`` de OB, OR y OCM (EC-1097)."""
    return extend_schema(methods=["GET"], parameters=[
        OpenApiParameter("pedido", OpenApiTypes.INT, description=(
            "Sólo ese pedido: `pedidos` trae su fila completa (con `detalles`) o `[]` si no "
            "existe, está fuera de tu alcance o ya no es elegible. Id no numérico o <= 0: 400."
        )),
        OpenApiParameter("vista", OpenApiTypes.STR, enum=[VISTA_ONBOARDING_DETALLE, VISTA_ONBOARDING_CATALOGOS], description=(
            f"`detalle`, con `pedido`: sin `operadores` ni `preview`. `catalogos`, sin `pedido`: "
            f"sólo `preview` (`{clave_preview}`); con `pedido` es 400. Otro valor, o `detalle` "
            "sin `pedido`, no cambia nada."
        )),
    ])


def _con_detalles_prefetcheados(orden, detalle_model):
    """Prefetchea ``detalles`` sobre una orden recién creada, antes de serializarla.

    El ``select_related``/``Prefetch`` de ``get_queryset()`` sólo cubre
    ``list``/``retrieve``: las respuestas de ``create`` y del POST de
    ``onboarding`` serializan el objeto que devuelve el service, que nunca pasa
    por ese queryset. Como el service hace ``bulk_create`` de los renglones,
    ``orden.detalles.all()`` volvía a consultar la BD y cada renglón resolvía
    ``producto`` y ``talla`` por separado —2 queries extra por renglón—.

    Se prefetchea sobre la instancia en vez de re-consultarla por
    ``get_queryset()`` para no depender del filtro de tenant (la orden recién
    creada siempre cae dentro, pero un ``.get()`` que fallara daría un 500 en
    lugar de una respuesta válida). ``empresa``/``sucursal``/``pedido``/
    ``usuario_asignado`` ya vienen cacheados como objetos desde el service, así
    que no necesitan ``select_related`` aquí.
    """
    prefetch_related_objects(
        [orden],
        Prefetch(
            "detalles",
            # Mismo orden que el detalle (``get_queryset``): por línea; el serializer
            # ordena las tallas dentro de cada una (EC-1080).
            queryset=detalle_model.objects.select_related(
                "producto", "talla", "color", "pedido_detalle"
            ).order_by("pedido_detalle_id", "id"),
        ),
    )
    return orden


def _respuesta_alta(orden, detalle_model, serializer_cls, config_field, tallas_qs):
    """EC-889: respuesta de ``create``/POST ``onboarding`` sin N+1.

    Igual que el detalle, la config y el SKU de cada renglón salen de una sola
    lectura de ``pedido_detalle_talla`` en lugar de una por renglón.
    """
    orden = _con_detalles_prefetcheados(orden, detalle_model)
    context = {}
    if orden.pedido_id:
        config_map, sku_map, _ = leer_mapa_pdt(orden.pedido_id, config_field, tallas_qs(orden.pedido_id))
        context = {f"pdt_{config_field}_map": config_map, "sku_por_linea": sku_map}
    return serializer_cls(orden, context=context).data


def _sincronizar_pre_orden_por_bom(bom, usuario=None):
    """BOM de una variante de producción de muestra → crea/actualiza la
    pre-orden de producción de su pedido (``pre_orden_service``)."""
    if bom is None or not getattr(bom, "variante_produccion_id", None):
        return
    pedido_id = (
        VarianteProductoProduccion.objects.filter(pk=bom.variante_produccion_id)
        .values_list("pedido_detalle__pedido_id", flat=True).first()
    )
    if pedido_id:
        from produccion.services.pre_orden_service import sincronizar_pre_orden
        sincronizar_pre_orden(pedido_id, usuario=usuario)


def _con_talla_que(campo):
    """Pedidos con al menos una talla ``campo=True``. ``Exists`` en vez de
    JOIN + ``DISTINCT``: el JOIN multiplicaba cada pedido (con cliente y
    sucursal) por talla antes de deduplicar."""
    return Exists(PedidoDetalleTalla.objects.filter(pedido_detalle__pedido_id=OuterRef("pk"), **{campo: True}))


def _componentes_bom():
    # ``_base_manager`` = el mismo que usa el prefetch por omisión de una FK.
    return Producto._base_manager.only('nombre')


def _colores_bom():
    """``componente_variante`` de los renglones del BOM: sólo lo que publica el
    serializer (``componente_variante_sku`` y ``componente_variante_color``). Sin
    renglones con color, Django no lanza la consulta."""
    return ProductoVariante._base_manager.select_related('color').only('sku', 'color__nombre')


def _lectura(codigos, *acciones):
    """``codigos_lectura`` de un ViewSet de producción (#1133): ``list``,
    ``retrieve`` y las acciones GET extra, todas con los mismos códigos."""
    return {accion: codigos for accion in ("list", "retrieve", *acciones)}


def _exigir_codigo(user, clave, verbo):
    """403 si el usuario no tiene ``clave`` (EC-899). Superusuario y admin de
    empresa pasan (``tiene_permiso``)."""
    if not user.tiene_permiso(clave):
        raise PermissionDenied(f"No tienes permiso para {verbo} ({clave}).")


class _EscrituraConCodigoMixin:
    """PUT/PATCH exigen ``permiso_editar`` y DELETE ``permiso_borrar`` (#1133),
    como la OP. Superusuario y admin de empresa pasan (``tiene_permiso``)."""

    permiso_editar = None
    permiso_borrar = None

    def _exigir(self, clave, verbo):
        if not self.request.user.tiene_permiso(clave):
            raise PermissionDenied(f"No tienes permiso para {verbo} ({clave}).")

    def update(self, request, *args, **kwargs):
        self._exigir(self.permiso_editar, "editar")
        return super().update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        self._exigir(self.permiso_borrar, "borrar")
        return super().destroy(request, *args, **kwargs)


def _renglones_op_abiertas(user):
    """Renglones activos de OP abiertas de la empresa de ``user``, por folio, para ``ops_abiertas``
    del BOM (EC-1159). Se llega por ``bom`` y no por variante: una OP de muestra guarda
    ``variante_produccion`` aunque su BOM ya esté ligado a la variante de catálogo.
    ``op_visible``: si la OP sale en el listado de OP de ``user`` (su sucursal)."""
    visibles = ordenes_produccion_visibles(OrdenProduccion.objects.filter(pk=OuterRef('op_id')), user)
    return (
        OrdenProduccionDetalle.objects.filter(
            activo=True, op__activo=True, op__empresa=user.empresa,
            op__estatus_op__in=estatus_op_service.ABIERTOS,
        )
        .annotate(op_visible=Exists(visibles))
        .select_related('op').only('bom_id', 'op__folio_op').order_by('op__folio_op')
    )


class ListaMaterialBomViewSet(viewsets.ModelViewSet):
    serializer_class = ListaMaterialBomSerializer

    def _con_ops_abiertas(self):
        """``ops_abiertas`` solo sale en el listado filtrado por variante."""
        return (
            self.action == 'list'
            and entero_param(self.request, 'producto_variante_id', positivo=True) is not None
        )

    def get_serializer_class(self):
        # ``request`` es ``None`` al generar el esquema OpenAPI.
        if self.request is not None and self._con_ops_abiertas():
            return ListaMaterialBomConOpsSerializer
        return super().get_serializer_class()

    def get_queryset(self):
        user = self.request.user
        empresa = getattr(user, 'empresa', None)

        if empresa is None:
            return ListaMaterialBom.objects.none()
        
        queryset = ListaMaterialBom.objects.filter(empresa=empresa).prefetch_related(
            'materia_prima_detalle',
            # El serializer sólo lee ``componente.nombre``: no traer el resto
            # de las columnas de ``Producto`` (miles de renglones en el listado).
            Prefetch('materia_prima_detalle__componente', queryset=_componentes_bom()),
            'materia_prima_detalle__unidad',
            Prefetch('materia_prima_detalle__componente_variante', queryset=_colores_bom()),
        )

        # Misma forma que el resto de los filtros: ``{"producto_variante_id": ["..."]}`` (#1627).
        producto_variante_id = entero_param(self.request, 'producto_variante_id', positivo=True)
        if producto_variante_id is not None:
            queryset = queryset.filter(producto_variante_id=producto_variante_id)
        if self._con_ops_abiertas():
            queryset = queryset.prefetch_related(Prefetch(
                'ordenproducciondetalle_set', queryset=_renglones_op_abiertas(user),
                to_attr='renglones_op_abiertas',
            ))

        return queryset

    def perform_create(self, serializer):
        # ``empresa`` es de solo lectura en el serializer: sale siempre del
        # usuario autenticado (superusuario incluido), igual que el alcance de
        # ``get_queryset``. Mismo patrón que ``_crear_op_desde_request``.
        empresa = getattr(self.request.user, 'empresa', None)
        if empresa is None:
            raise ValidationError({'empresa': 'El usuario no tiene una empresa asignada.'})
        _sincronizar_pre_orden_por_bom(serializer.save(empresa=empresa), self.request.user)

    def perform_update(self, serializer):
        _sincronizar_pre_orden_por_bom(serializer.save(), self.request.user)

    def perform_destroy(self, instance):
        instance.delete()
        _sincronizar_pre_orden_por_bom(instance, self.request.user)

    @action(detail=False, methods=['get'], url_path='bulk')
    def bulk(self, request):
        raw = request.query_params.get('producto_variante_ids', '').strip()
        if not raw:
            raise error_de_parametro('producto_variante_ids', 'This parameter is required.')

        try:
            ids = [int(v.strip()) for v in raw.split(',') if v.strip()]
        except ValueError:
            raise error_de_parametro('producto_variante_ids', 'All values must be integers.')

        if not ids:
            raise error_de_parametro('producto_variante_ids', 'This parameter is required.')

        empresa = getattr(request.user, 'empresa', None)
        if empresa is None:
            return Response([], status=status.HTTP_200_OK)

        boms = ListaMaterialBom.objects.filter(
            producto_variante_id__in=ids,
            activo=True,
            empresa=empresa,
        )
        bom_by_variante = {bom.producto_variante_id: bom for bom in boms}

        all_detalles = BomDetalle.objects.filter(
            bom_id__in=[bom.bom_id for bom in bom_by_variante.values()],
            activo=True,
        ).select_related('componente', 'unidad', 'componente_variante__color')

        detalles_by_bom = {}
        for detalle in all_detalles:
            detalles_by_bom.setdefault(detalle.bom_id, []).append(detalle)

        result = []
        for variante_id in ids:
            bom = bom_by_variante.get(variante_id)
            if bom is None:
                continue
            result.append({
                'producto_variante_id': variante_id,
                'bom_id': bom.bom_id,
                'detalles': detalles_by_bom.get(bom.bom_id, []),
            })

        return Response(BomBulkItemSerializer(result, many=True).data)

class BomDetalleViewSet(viewsets.ModelViewSet):
    serializer_class = BomDetalleSerializer

    def get_queryset(self):
        user = self.request.user
        empresa = getattr(user, 'empresa', None)

        if empresa is None:
            return BomDetalle.objects.none()
        
        # ``componente_nombre``/``unidad_clave`` leen ambas FKs por renglón:
        # prefetch (no join) para no alterar la consulta base ni su orden.
        queryset = BomDetalle.objects.filter(bom__empresa=empresa).prefetch_related(
            Prefetch('componente', queryset=_componentes_bom()), 'unidad',
            Prefetch('componente_variante', queryset=_colores_bom()),
        )

        return queryset

    def perform_create(self, serializer):
        _sincronizar_pre_orden_por_bom(serializer.save().bom, self.request.user)

    def perform_update(self, serializer):
        _sincronizar_pre_orden_por_bom(serializer.save().bom, self.request.user)

    def perform_destroy(self, instance):
        bom = instance.bom
        instance.delete()
        _sincronizar_pre_orden_por_bom(bom, self.request.user)

# Criterios de "a tiempo / tardía / atrasada" de OP: una sola definición para
# el KPI y para el filtro ``?kpi=`` del listado, así el listado reproduce
# EXACTAMENTE cada conjunto del tablero (#358).
_OP_CON_AMBAS_FECHAS = Q(fecha_fin__isnull=False, fecha_entrega_estimada__isnull=False)
_OP_A_TIEMPO = _OP_CON_AMBAS_FECHAS & Q(fecha_fin__date__lte=F("fecha_entrega_estimada"))
_OP_TARDIA = _OP_CON_AMBAS_FECHAS & Q(fecha_fin__date__gt=F("fecha_entrega_estimada"))


# "Terminada" = estatus_op Completado (#354), no por ``fecha_fin``.
_OP_TERMINADA = Q(estatus_op=OrdenProduccion.EstatusOrdenProduccion.COMPLETADO)


def _ops_terminadas(qs):
    return qs.filter(_OP_TERMINADA)


def _op_atrasada():
    """Abierta (ni Completada ni Cancelada) y con la entrega estimada vencida."""
    return ~Q(
        estatus_op__in=[
            OrdenProduccion.EstatusOrdenProduccion.COMPLETADO,
            OrdenProduccion.EstatusOrdenProduccion.CANCELADO,
        ]
    ) & Q(fecha_entrega_estimada__lt=timezone.localdate())


def _ops_atrasadas(qs):
    return qs.filter(_op_atrasada())


KPI_OP_CONJUNTOS = {
    "terminadas": _ops_terminadas,
    "a_tiempo": lambda qs: _ops_terminadas(qs).filter(_OP_A_TIEMPO),
    "tardias": lambda qs: _ops_terminadas(qs).filter(_OP_TARDIA),
    "sin_clasificar": lambda qs: _ops_terminadas(qs).filter(~_OP_CON_AMBAS_FECHAS),
    "atrasadas": _ops_atrasadas,
}


def _cantidad_total_op():
    """``cantidad_total`` del listado de OP: Σ ``cantidad`` de sus renglones activos,
    por subconsulta sobre el FK (una sola consulta para todo el listado)."""
    from django.db.models import DecimalField
    suma = (
        OrdenProduccionDetalle.objects.filter(op_id=OuterRef("pk"), activo=True)
        .order_by().values("op_id").annotate(t=Sum("cantidad")).values("t")[:1]
    )
    return Coalesce(
        Subquery(suma, output_field=DecimalField(max_digits=14, decimal_places=2)),
        Value(Decimal("0")),
        output_field=DecimalField(max_digits=14, decimal_places=2),
    )


def _suma_renglones(modelo_detalle, fk, expresion="cantidad", agregado=Sum, salida=None):
    """``agregado(expresion)`` sobre los renglones de una OB/OR/OCM
    (``OuterRef("pk")``), por subconsulta sobre el FK: con ``cantidad`` es
    ``resumen_avance.cantidad_programada`` del listado, sin traer los renglones
    (EC-1046). Sin renglones, 0."""
    from django.db.models import FloatField
    salida = salida or FloatField()
    return Coalesce(
        Subquery(
            modelo_detalle.objects.filter(**{fk: OuterRef("pk")})
            .order_by().values(fk).annotate(t=agregado(expresion)).values("t")[:1],
            output_field=salida,
        ),
        Value(0, output_field=salida),
        output_field=salida,
    )


def _resumen_por_estatus(queryset, campo, choices, piezas=None, clave="ordenes", partidas=None, distintos=None,
                         condiciones=None):
    """``resumen/`` de un listado (EC-1046): conteo por estatus, en UNA consulta
    agrupada, más el total.

    - ``piezas``: expresión por fila (la misma del listado) que se suma por
      estatus como ``cantidad_programada`` (float). Sin ella, no sale.
    - ``partidas``: expresión por fila (renglones) que se suma como ``partidas``.
    - ``distintos``: ``{nombre: campo}`` que se cuentan sin repetir
      (``pedidos``). El total de un distinto NO es la suma de los estatus (un
      pedido puede tener órdenes en dos): sale de una segunda consulta.
    - ``condiciones``: ``{nombre: Q}`` que se cuentan por estatus y en el total
      (``urgentes`` de las pre-órdenes).
    - ``clave``: nombre del conteo de filas (``ordenes``, ``salidas``…).

    Salen todos los estatus del modelo, en su orden y con cero si no hay filas,
    más cualquier valor fuera del catálogo que exista en los datos. Sin
    agrupaciones de negocio (activas, terminadas…): las arma el cliente."""
    distintos, condiciones = distintos or {}, condiciones or {}
    anotaciones, agregados = {}, {clave: Count("pk")}
    for nombre, condicion in condiciones.items():
        agregados[nombre] = Count("pk", filter=condicion)
    if piezas is not None:
        anotaciones["resumen_piezas"] = piezas
        agregados["cantidad_programada"] = Sum("resumen_piezas")
    if partidas is not None:
        anotaciones["resumen_partidas"] = partidas
        agregados["partidas"] = Sum("resumen_partidas")
    for nombre, campo_distinto in distintos.items():
        agregados[nombre] = Count(campo_distinto, distinct=True)
    base = queryset.order_by()
    filas = {f[campo]: f for f in base.annotate(**anotaciones).values(campo).annotate(**agregados)}
    etiquetas = dict(choices)
    por_estatus = []
    for valor in [*etiquetas, *sorted(v for v in filas if v not in etiquetas)]:
        fila = filas.get(valor) or {}
        entrada = {"estatus": valor, "estatus_display": etiquetas.get(valor), clave: fila.get(clave) or 0}
        if piezas is not None:
            entrada["cantidad_programada"] = round(float(fila.get("cantidad_programada") or 0), 4)
        if partidas is not None:
            entrada["partidas"] = int(fila.get("partidas") or 0)
        for nombre in [*distintos, *condiciones]:
            entrada[nombre] = fila.get(nombre) or 0
        por_estatus.append(entrada)
    total = {clave: sum(f[clave] for f in por_estatus)}
    for nombre in condiciones:
        total[nombre] = sum(f[nombre] for f in por_estatus)
    if piezas is not None:
        total["cantidad_programada"] = round(sum(f["cantidad_programada"] for f in por_estatus), 4)
    if partidas is not None:
        total["partidas"] = sum(f["partidas"] for f in por_estatus)
    if distintos:
        total.update(base.aggregate(**{n: Count(c, distinct=True) for n, c in distintos.items()}))
    return {"total": total, "por_estatus": por_estatus}


# EC-1068: "Fecha inicio" y "Fecha fin" de la tabla de OP, por día local (como
# ``fecha_inicio_desde``/``fecha_inicio_hasta`` de OB/OR/OCM, EC-1046). Ambas son
# ``DateTimeField``. Las OP sin ``fecha_fin`` capturada quedan fuera de los filtros
# ``fecha_fin_*``; una Completada puede no tenerla (sólo se sella al pasar por
# ``estatus/``).
_FILTROS_FECHAS_OP = (
    ("fecha_inicio", "fecha_inicio_desde", "fecha_inicio_hasta"),
    ("fecha_fin", "fecha_fin_desde", "fecha_fin_hasta"),
)
_PARAMETROS_FECHAS_OP = frozenset(n for _, desde, hasta in _FILTROS_FECHAS_OP for n in (desde, hasta))
_PARAMS_FECHAS_OP_SCHEMA = [
    OpenApiParameter(nombre, OpenApiTypes.DATE, description=(
        f"EC-1068: `{campo}` (día local, inclusivo) {signo}. Formato `YYYY-MM-DD`; inválida o "
        f"`*_desde` posterior a `*_hasta` → 400."
        + (" Las OP sin `fecha_fin` capturada quedan fuera (una Completada puede no tenerla)." if campo == "fecha_fin" else "")))
    for campo, desde, hasta in _FILTROS_FECHAS_OP
    for nombre, signo in ((desde, "≥"), (hasta, "≤"))
]


class PaginacionOpcional(PageNumberPagination):
    """Solo pagina si el cliente manda ``page`` o ``page_size``: sin ellos el
    listado sigue devolviendo la lista completa (contrato previo)."""

    page_size = 50
    page_size_query_param = "page_size"
    max_page_size = 200


@extend_schema_view(list=extend_schema(parameters=[
    OpenApiParameter("estatus_op", OpenApiTypes.STR, description=(
        "EC-1063: uno o varios separados por coma (`1,2,3,4,6`). No entero o inexistente → 400.")),
    OpenApiParameter("sucursal", OpenApiTypes.INT), OpenApiParameter("pedido", OpenApiTypes.INT, description=(
        "Cualquiera de sus pedidos, no solo el principal.")),
    OpenApiParameter("fecha_desde", OpenApiTypes.DATE, description="`fecha_entrega_estimada` ≥."),
    OpenApiParameter("fecha_hasta", OpenApiTypes.DATE, description="`fecha_entrega_estimada` ≤."),
    *_PARAMS_FECHAS_OP_SCHEMA,
    OpenApiParameter("kpi", OpenApiTypes.STR, description="Conjunto de una tarjeta de `kpis/`."),
    OpenApiParameter("search", OpenApiTypes.STR, description=(
        "EC-1063: contiene, sin distinguir mayúsculas: folio de la OP, folio de su pedido principal o de "
        "cualquiera de sus pedidos ligados, o nombre del centro de confección.")),
    OpenApiParameter("ordering", OpenApiTypes.STR, description=(
        "EC-1063: columnas separadas por coma, `-` para descendente: `folio_op`, `pedido` (folio del "
        "pedido principal), `centro_confeccion` (sin centro, `Interno`), `fecha_pedido`, `fecha_vence`, "
        "`cantidad_total`, `ruta_critica` (etapas completas, 0 a 4), `fecha_inicio`, `fecha_fin`, "
        "`estatus_op`, `prioridad`, `pedido__folio`, `sucursal__nombre`. Nulos al final y desempate "
        "`-op_id`. Otro nombre → 400. Un parámetro que el listado no soporta también → 400.")),
    OpenApiParameter("page", OpenApiTypes.INT, description="Con `page` o `page_size`, `{count, results}`."),
    OpenApiParameter("page_size", OpenApiTypes.INT, description="Hasta 200 (por omisión 50)."),
]))
class OrdenProduccionViewSet(ListadoEstrictoMixin, viewsets.ModelViewSet):
    queryset = OrdenProduccion.objects.all()
    serializer_class = OrdenProduccionSerializer
    permission_classes = [IsAuthenticated, LecturaPorCodigo]
    # ``ruta_critica`` y ``estatus`` piden ``R-PRODUCCION-OP`` sólo en su GET (y HEAD), dentro
    # de la acción: declararlas aquí lo exigía también al PATCH/POST, que tienen su propia
    # regla (departamento Producción y, para cancelar, ``D-PRODUCCION-OP``) (#1873, como EC-1097).
    codigos_lectura = _lectura(
        CODIGOS_PRODUCCION_OP, "onboarding", "ruta_critica_bulk", "kpis", "resumen",
    )
    acciones_sin_codigo = ("ruta_critica", "estatus")
    # EC-1063: listado en modo servidor. Sin estos parámetros, la respuesta de siempre
    # (arreglo plano; ``{count, results}`` sólo con ``page``/``page_size``).
    filter_backends = [DjangoFilterBackend, BusquedaSoloListadoFilter, OrdenamientoDeVista]
    parametros_listado = frozenset({
        "estatus_op", "sucursal", "pedido", "fecha_desde", "fecha_hasta", "kpi", "search", "ordering",
        "page", "page_size", *_PARAMETROS_FECHAS_OP,
    })
    ordering_fields = [
        "folio_op", "pedido", "centro_confeccion", "fecha_pedido", "fecha_vence", "cantidad_total",
        "ruta_critica", "fecha_inicio", "fecha_fin",
        # Los de siempre.
        "estatus_op", "prioridad", "pedido__folio", "sucursal__nombre",
    ]
    ordering_rutas = {
        "pedido": "orden_pedido",
        "centro_confeccion": "orden_centro",
        "fecha_pedido": "orden_fecha_pedido",
        "fecha_vence": "orden_fecha_vence",
        "ruta_critica": "orden_ruta_critica",
    }
    # La PK de la OP es ``op_id``: el desempate es ``pk`` (``id`` no existe).
    ordering_desempate = "-pk"

    def get_ordering_anotaciones(self, request):
        from django.db.models import CharField, Case, When
        from django.db.models.functions import Cast, Concat, LPad, NullIf, TruncDate
        from produccion.api.serializers import etapas_completas_ruta_critica_sql
        from ventas.services.clasificacion_service import rango_fecha_entrega_sql
        return {
            # Folio del pedido principal (``Pedido #id`` sin folio); sin pedido, al final.
            "orden_pedido": Case(
                When(pedido__isnull=False, then=Coalesce(
                    NullIf("pedido__folio", Value("")),
                    Concat(Value("Pedido #"), LPad(Cast("pedido_id", CharField()), 12, Value("0"))),
                )),
                default=Value(None), output_field=CharField(),
            ),
            # La columna muestra ``"Interno"`` sin centro de confección.
            "orden_centro": Coalesce("centro_confeccion__nombre", Value("Interno"), output_field=CharField()),
            "orden_fecha_pedido": TruncDate("pedido__created_at"),
            "orden_fecha_vence": rango_fecha_entrega_sql("pedido__")[1],
            "orden_ruta_critica": etapas_completas_ruta_critica_sql(),
        }

    def get_serializer_class(self):
        if getattr(self, "action", None) == "list":
            return OrdenProduccionListSerializer
        return OrdenProduccionSerializer

    def get_serializer_context(self):
        # ``pedidos[].cliente`` (EC-880) en el detalle, igual que en
        # ``onboarding/?op_id=``; el listado no lo lleva.
        contexto = super().get_serializer_context()
        if getattr(self, "action", None) == "retrieve":
            contexto["pedidos_con_cliente"] = True
        return contexto

    # EC-870: editar requiere ``E-PRODUCCION-OP`` y el DELETE es baja lógica
    # (pasa a Cancelado) con ``D-PRODUCCION-OP``: el borrado físico arrastraba en
    # cascada movimientos de inventario, recepciones y consumos de la OP.
    PERMISO_EDITAR = "E-PRODUCCION-OP"
    PERMISO_BORRAR = "D-PRODUCCION-OP"

    def perform_update(self, serializer):
        if not self.request.user.tiene_permiso(self.PERMISO_EDITAR):
            raise PermissionDenied("No tienes permiso para editar órdenes de producción (E-PRODUCCION-OP).")
        serializer.save()

    def destroy(self, request, *args, **kwargs):
        if not request.user.tiene_permiso(self.PERMISO_BORRAR):
            raise PermissionDenied("No tienes permiso para dar de baja órdenes de producción (D-PRODUCCION-OP).")
        try:
            _require_produccion(request.user)
        except ValidationError as e:
            raise PermissionDenied(e.detail.get("permiso") if isinstance(e.detail, dict) else e.detail)
        op = self.get_object()
        cancelado = OrdenProduccion.EstatusOrdenProduccion.CANCELADO
        if op.estatus_op == cancelado:
            return Response(status=status.HTTP_204_NO_CONTENT)
        # Misma cancelación que ``POST estatus/``: motivo, candados, devolución de
        # material y auditoría. El motivo va en el body o en ``?motivo=``.
        motivo = (request.data.get("motivo") if hasattr(request.data, "get") else None) or request.query_params.get("motivo")
        try:
            estatus_op_service.cambiar_estatus(
                op.pk, OrdenProduccion.objects.filter(pk=op.pk), request.user, cancelado,
                motivo=motivo or "", request=request,
            )
        except estatus_op_service.EstatusOpError as exc:
            return Response(exc.detalle, status=exc.codigo)
        return Response(status=status.HTTP_204_NO_CONTENT)

    def get_queryset(self):
        user = self.request.user
        empresa = getattr(user, 'empresa', None)
        if empresa is None: return OrdenProduccion.objects.none()
        if self.action == "resumen":
            # Mismo alcance que el listado, sin orden, anotaciones ni precargas:
            # ``resumen/`` solo agrupa por estatus (EC-1046).
            return ordenes_produccion_visibles(OrdenProduccion.objects.all(), user)
        # Listado más reciente primero; el desempate usa la PK real del modelo
        # (``op_id``, no ``id``).
        queryset = anotar_pre_orden(
            ordenes_produccion_visibles(OrdenProduccion.objects.all(), user)
            .order_by("-fecha_inicio", "-op_id")
        )
        if self.action == "retrieve":
            queryset = queryset.filter(activo=True)
        # El nested ``orden_produccion_detalle`` (con su cadena de FKs) solo lo
        # consumen retrieve/create/update; el listado usa un serializer ligero
        # que no lo toca, así que evitamos el prefetch pesado en ``list``.
        if getattr(self, "action", None) != "list":
            # Los cuatro FKs de encabezado alimentan las etiquetas legibles del
            # serializer (``empresa_nombre``/``sucursal_nombre``/``pedido_folio``/
            # ``usuario_nombre``). Sin este ``select_related`` cada una dispararía
            # una query lazy en retrieve; el listado usa el serializer ligero y no
            # las toca, por eso solo se aplica fuera de ``list``.
            queryset = queryset.select_related(
                "empresa", "sucursal", "pedido__cliente", "usuario_asignado", "cancelado_por"
            ).prefetch_related(
                # En el detalle cada pedido trae su cliente (``pedidos[].cliente``):
                # una sola consulta para todos los pedidos de la OP.
                Prefetch("op_pedidos", queryset=(
                    OrdenProduccionPedido.objects.select_related("pedido__cliente")
                    if self.action == "retrieve"
                    else OrdenProduccionPedido.objects.select_related("pedido").only(
                        "id", "op_id", "pedido_id", "pedido__folio")
                )),
                Prefetch(
                    "orden_produccion_detalle",
                    # Sólo renglones activos (EC-880), como el listado. Por ``pk``: las
                    # líneas salen en el orden de captura y el serializer ordena las
                    # tallas dentro de cada una (EC-1080).
                    queryset=OrdenProduccionDetalle.objects.filter(activo=True).order_by("pk").select_related(
                        "producto_variante",
                        "producto_variante__producto",
                        "producto_variante__color",
                        "producto_variante__talla",
                        "bom",
                    ).prefetch_related(
                        # ``variante_produccion_sku`` por renglón: una consulta
                        # para todos (prefetch, no join: no altera el orden). Con su
                        # ``talla`` en la misma consulta, las muestras se ordenan en
                        # memoria, sin leer el catálogo de tallas (EC-1080).
                        Prefetch(
                            "variante_produccion",
                            queryset=VarianteProductoProduccion.objects.select_related("talla"),
                        ),
                        Prefetch(
                            "bom__materia_prima_detalle",
                            queryset=BomDetalle.objects.select_related(
                                "componente", "unidad", "componente_variante__color",
                            ),
                        ),
                    ),
                ),
            )
        if getattr(self, "action", None) == "list":
            queryset = self._filtrar_listado(
                queryset.select_related("pedido", "centro_confeccion", "ruta_critica")
                .prefetch_related(Prefetch("op_pedidos", queryset=OrdenProduccionPedido.objects.select_related(
                    "pedido").only("id", "op_id", "pedido_id", "pedido__folio")))
                .annotate(cantidad_total=_cantidad_total_op())
            )
        return queryset

    def _filtrar_listado(self, queryset, con_estatus=True):
        # Sin las inactivas (como los KPIs y como OB/OR/OCM) y con filtros que
        # reproducen los conjuntos del tablero: ``?kpi=tardias`` etc.
        # ``con_estatus=False``: ``resumen/`` usa los mismos filtros salvo el de
        # estatus, que es justo lo que desglosa (EC-1046).
        params = self.request.query_params
        queryset = queryset.filter(activo=True)
        # EC-1063: uno o varios (``5,7``); no entero o inexistente → 400 (antes, uno
        # inexistente daba vacío).
        if con_estatus:
            validos = set(OrdenProduccion.EstatusOrdenProduccion.values)
            estatus = estatus_param(self.request, validos, nombre="estatus_op")
            if estatus is not None:
                queryset = queryset.filter(estatus_op__in=estatus)
        sucursal = entero_param(self.request, "sucursal")
        if sucursal is not None:
            queryset = queryset.filter(sucursal_id=sucursal)
        pedido = entero_param(self.request, "pedido")
        if pedido is not None:  # cualquiera de sus pedidos, no solo el principal
            queryset = queryset.filter(
                Exists(OrdenProduccionPedido.objects.filter(op_id=OuterRef("pk"), pedido_id=pedido))
            )
        desde, hasta = rango_fechas(self.request)
        if desde:
            queryset = queryset.filter(fecha_entrega_estimada__gte=desde)
        if hasta:
            queryset = queryset.filter(fecha_entrega_estimada__lte=hasta)
        for campo, nombre_desde, nombre_hasta in _FILTROS_FECHAS_OP:
            desde, hasta = rango_fechas(self.request, nombre_desde, nombre_hasta)
            if desde:
                queryset = queryset.filter(**{f"{campo}__date__gte": desde})
            if hasta:
                queryset = queryset.filter(**{f"{campo}__date__lte": hasta})
        # También en ``resumen/`` (EC-1063): las tarjetas siguen al buscador.
        texto = q_param(self.request, "search")
        if texto:
            # Folio de la OP, de su pedido principal o de cualquiera de sus pedidos
            # ligados, y nombre del centro de confección. Sin fechas como texto.
            queryset = queryset.filter(
                Q(folio_op__icontains=texto) | Q(centro_confeccion__nombre__icontains=texto)
                | Q(pedido__folio__icontains=texto)
                | Exists(OrdenProduccionPedido.objects.filter(
                    op_id=OuterRef("pk"), pedido__folio__icontains=texto))
            )
        kpi = (params.get("kpi") or "").strip()
        if kpi:
            if kpi not in KPI_OP_CONJUNTOS:
                raise error_de_parametro("kpi", f"Debe ser uno de: {', '.join(KPI_OP_CONJUNTOS)}.")
            # El listado ya llega con el MISMO alcance que los KPIs (empresa activa
            # y, para quien no es admin, sus sucursales: ``get_queryset``), así que
            # cada conjunto reproduce el de la tarjeta. Volver a aplicar
            # ``ordenes_produccion_visibles`` no cambia el resultado.
            queryset = KPI_OP_CONJUNTOS[kpi](ordenes_produccion_visibles(queryset, self.request.user))
        return queryset

    def list(self, request, *args, **kwargs):
        if "page" in request.query_params or "page_size" in request.query_params:
            paginator = PaginacionOpcional()
            page = paginator.paginate_queryset(self.filter_queryset(self.get_queryset()), request, view=self)
            return paginator.get_paginated_response(self.get_serializer(page, many=True).data)
        return super().list(request, *args, **kwargs)

    @extend_schema(
        parameters=[
            OpenApiParameter("sucursal", OpenApiTypes.INT, description="Igual que en el listado."),
            OpenApiParameter("pedido", OpenApiTypes.INT, description="Igual que en el listado (cualquiera de sus pedidos)."),
            OpenApiParameter("fecha_desde", OpenApiTypes.DATE, description="`fecha_entrega_estimada` ≥, como el listado."),
            OpenApiParameter("fecha_hasta", OpenApiTypes.DATE, description="`fecha_entrega_estimada` ≤, como el listado."),
            *_PARAMS_FECHAS_OP_SCHEMA,
            OpenApiParameter("kpi", OpenApiTypes.STR, description="Igual que en el listado."),
            OpenApiParameter("search", OpenApiTypes.STR, description="EC-1063: igual que en el listado."),
        ],
        responses={200: OpenApiTypes.OBJECT},
        description=(
            "EC-1046: órdenes y piezas programadas (`cantidad_total` del listado) por `estatus_op`, "
            "con los filtros del listado salvo `estatus_op` (es lo que se desglosa). "
            "`{total: {ordenes, cantidad_programada}, por_estatus: [{estatus, estatus_display, ordenes, "
            "cantidad_programada}]}`. Un parámetro no soportado (incluido `estatus_op`) → 400."
        ),
    )
    @action(detail=False, methods=["get"], url_path="resumen")
    def resumen(self, request):
        validar_parametros(request, {
            "sucursal", "pedido", "fecha_desde", "fecha_hasta", "kpi", "search", *_PARAMETROS_FECHAS_OP,
        })
        queryset = self._filtrar_listado(self.get_queryset(), con_estatus=False)
        return Response(_resumen_por_estatus(
            queryset, "estatus_op", OrdenProduccion.EstatusOrdenProduccion.choices, piezas=_cantidad_total_op(),
        ))

    def save_op(self, request):
        return self._crear_op_desde_request(request)
    
    def get_op_detalle(self, request):
        # ``?op_id=undefined`` (o cualquier no numérico) llegaba al ``filter(pk=...)``
        # del servicio y respondía 500 (#1662): 400 ``{"op_id": [...]}`` como los demás filtros.
        op_id = entero_param(request, 'op_id', positivo=True)
        if op_id is None:
            return Response({'msg': 'No se proporcionó orden de producción'}, status=status.HTTP_400_BAD_REQUEST)
        # Aislamiento multi-tenant: esta acción es ``detail=False`` y NO pasa por
        # ``get_queryset()``, así que sin esta verificación cualquier usuario
        # autenticado podría leer la OP de otra empresa adivinando el ``op_id``
        # (IDOR). El servicio hace ``filter(pk=op_id)`` sin filtro de empresa. Se
        # valida la pertenencia aquí, en la capa de vista, antes de delegar. Se
        # responde 404 (no 403) para no revelar la existencia del documento a
        # otra empresa —mismo criterio que ``retrieve`` en OB/OR/OCM—. El alcance
        # va en la MISMA consulta que lee la OP (antes era un ``exists()`` aparte).
        empresa = getattr(request.user, 'empresa', None)
        if empresa is None:
            return Response({'msg': 'Orden de producción no encontrada'}, status=status.HTTP_404_NOT_FOUND)
        res_data = OrdenProduccionService.get_formatted_op_detalle(
            op_id,
            request=request,
            base=ordenes_produccion_visibles(OrdenProduccion.objects.filter(activo=True), request.user),
        )
        if res_data is None:
            return Response({'msg': 'Orden de producción no encontrada'}, status=status.HTTP_404_NOT_FOUND)
        return Response(res_data)

    @staticmethod
    def _resolver_sucursal_op(request, empresa):
        """Sucursal de la OP: la del body si viene y el usuario puede operar en ella;
        si no viene, su ``sucursal_default``. Una sucursal ajena o fuera de alcance
        responde igual que un pk inexistente (400), sin revelar que existe."""
        user = request.user
        pedida = request.data.get('sucursal')
        if pedida in (None, ''):
            # Solo si es de la empresa de la OP (#1039): una ``sucursal_default``
            # de otra empresa se ignora y se cae al 400 de "sin sucursal".
            por_omision = getattr(user, 'sucursal_default', None)
            if por_omision is not None and por_omision.empresa_id == getattr(empresa, 'pk', None):
                return por_omision
            return None
        error = ValidationError({'sucursal': 'Sucursal no válida.'})
        try:
            pedida = int(pedida)
        except (TypeError, ValueError):
            raise error
        sucursal = Sucursal.objects.filter(pk=pedida, empresa=empresa).first()
        if sucursal is None:
            raise error
        if not (user.is_superuser or user.is_admin_empresa) and pedida not in user.sucursales_permitidas():
            raise error
        return sucursal

    def _crear_op_desde_request(self, request, data=None, sucursal=None, post_crear=None):
        """Alta de OP. ``data``/``sucursal``/``post_crear(op)`` los usa
        ``pre-ordenes/{id}/crear-op``: cuerpo armado en el servidor, sucursal de
        la pre-orden y su cambio de estatus dentro de la misma transacción.
        Exige ``C-PRODUCCION-OP`` (EC-899)."""
        _exigir_codigo(request.user, "C-PRODUCCION-OP", "crear órdenes de producción")
        empresa = getattr(request.user, 'empresa', None)
        if empresa is None:
            return Response(
                {'msg': 'El usuario no tiene una empresa asignada'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if sucursal is None:
            sucursal = self._resolver_sucursal_op(request, empresa)
        if sucursal is None:
            return Response(
                {'msg': 'El usuario no tiene una sucursal asignada'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = OrdenProduccionSerializer(
            data=request.data if data is None else data,
            # ``sucursal_op``: los pedidos ligados deben ser de esta sucursal (#1089).
            context={'request': request, 'sucursal_op': sucursal},
        )
        serializer.is_valid(raise_exception=True)
        # ``empresa``/``sucursal`` son read-only en el serializer (no se
        # confía en el body): se inyectan ya resueltas y validadas contra el
        # usuario autenticado, mismo patrón que ``OrdenBordadoService.save``.
        serializer.validated_data['empresa'] = empresa
        serializer.validated_data['sucursal'] = sucursal

        # Las reglas de ``pedido`` (empresa, producción especial, clasificado y
        # confirmado) viven en ``OrdenProduccionSerializer.validate_pedido``.
        with transaction.atomic():
            for detalle in serializer.validated_data.get('orden_produccion_detalle', []):
                variante_produccion = detalle.get('variante_produccion')
                if variante_produccion is not None:
                    # Muestra sin catálogo: su BOM activo (el más reciente si
                    # hubiera más de uno).
                    bom = (
                        ListaMaterialBom.objects.filter(
                            variante_produccion=variante_produccion, activo=True, empresa=empresa,
                        ).order_by('-bom_id').first()
                    )
                    if bom is None:
                        raise ValidationError({
                            'orden_produccion_detalle': (
                                f"No existe un BOM activo para la variante de producción "
                                f"{variante_produccion.sku or variante_produccion.pk} en la empresa actual."
                            )
                        })
                    detalle['bom'] = bom
                    continue
                producto_variante = detalle.get('producto_variante')
                producto_variante_id = getattr(producto_variante, 'pk', None)
                try:
                    bom = ListaMaterialBom.objects.get(
                        producto_variante_id=producto_variante_id,
                        activo=True,
                        empresa=empresa,
                    )
                except ListaMaterialBom.DoesNotExist:
                    raise ValidationError({
                        'orden_produccion_detalle': (
                            f"No existe un BOM activo para el producto_variante_id "
                            f"{producto_variante_id} en la empresa actual."
                        )
                    })
                detalle['bom'] = bom

            result = OrdenProduccionService.save_orden_produccion(
                serializer.validated_data,
                request.user,
                request=request,
            )
            if post_crear is not None:
                post_crear(result["op"])

        op = result["op"]
        return Response(
            {
                'msg': 'Orden de producción creada exitosamente',
                'op_id': op.op_id,
                'folio_op': op.folio_op,
                'consumo_produccion_id': result["consumo_produccion"].consumo_produccion_id,
                'movimiento_inventario_id': result["movimiento_inventario"].pk,
                'movimiento_id': getattr(result["auditoria_evento"], 'id_evento', None),
            },
            status=status.HTTP_201_CREATED,
        )

    # Alta MANUAL de OP deshabilitada: toda OP nace de una pre-orden
    # (``pre-ordenes/{id}/crear-op``, que sigue usando ``_crear_op_desde_request``).
    # Se deja comentado, sin borrar, por si se necesita reactivar.
    # def create(self, request, *args, **kwargs):
    #     return self._crear_op_desde_request(request)
    def create(self, request, *args, **kwargs):
        raise MethodNotAllowed("POST", detail="La OP se genera desde una pre-orden (pre-ordenes/{id}/crear-op/).")

    # Antes: methods=['get', 'post'] (POST = alta manual de OP, deshabilitada).
    @action(detail=False, methods=['get'], url_path='onboarding')
    def onboarding(self, request):
        # if request.method == 'GET':
        #     return self.get_op_detalle(request)
        # return self._crear_op_desde_request(request)
        return self.get_op_detalle(request)

    def _require_produccion(self, user):
        _require_produccion(user)

    @action(detail=True, methods=['post'], url_path='recalcular-consumos')
    def recalcular_consumos(self, request, pk=None):
        """Ajusta los consumos de la OP a las piezas realmente cortadas.

        Body: ``{"cantidad_real_corte": 100, "productos": [ids]}``. Sin
        ``cantidad_real_corte`` usa la ya capturada en la ruta crítica; con
        ella, también la guarda ahí. ``productos`` (obligatorio) son las
        telas a recalcular: el catálogo no distingue telas, así que las
        elige el usuario y el resto de los insumos no se toca.
        Registra solo la diferencia (movimiento de inventario + consumo
        nuevo, sin pólizas). No acepta menos piezas que las planeadas; se
        puede repetir. 404 por empresa como la ruta crítica.
        """
        _exigir_codigo(request.user, "E-PRODUCCION-OP", "recalcular consumos")  # EC-899
        empresa = getattr(request.user, 'empresa', None)
        op = (
            OrdenProduccion.objects.filter(pk=pk, empresa=empresa).first()
            if empresa is not None else None
        )
        if op is None:
            return Response({'msg': 'Orden de producción no encontrada'}, status=status.HTTP_404_NOT_FOUND)

        ruta = OrdenProduccionRutaCritica.objects.filter(op=op).first()
        cantidad = request.data.get('cantidad_real_corte', None)
        if cantidad is None and ruta is not None:
            cantidad = ruta.cantidad_real_corte
        try:
            cantidad = Decimal(str(cantidad))
        except (TypeError, ValueError, ArithmeticError):
            raise ValidationError({'cantidad_real_corte': 'Captura la cantidad real cortada.'})
        if not cantidad.is_finite() or cantidad <= 0 or cantidad != cantidad.to_integral_value():
            raise ValidationError({'cantidad_real_corte': 'Debe ser un número entero de piezas mayor a 0.'})

        productos = request.data.get('productos', None)
        try:
            productos = [int(x) for x in productos]
        except (TypeError, ValueError):
            raise ValidationError({'productos': 'Lista de ids de las telas a recalcular.'})
        if not productos:
            raise ValidationError({'productos': 'Selecciona al menos una tela.'})

        with transaction.atomic():
            resultado = RecalculoConsumoTelaService.recalcular(
                pk, empresa, cantidad, productos, request.user, request=request
            )
            if resultado is None:
                return Response({'msg': 'Orden de producción no encontrada'}, status=status.HTTP_404_NOT_FOUND)
            if 'cantidad_real_corte' in request.data:
                ruta, _ = OrdenProduccionRutaCritica.objects.get_or_create(op=op)
                ruta.cantidad_real_corte = cantidad
                ruta.save(update_fields=['cantidad_real_corte', 'updated_at'])
        return Response({
            'op': op.pk,
            'cantidad_real_corte': str(cantidad),
            'consumo_produccion': getattr(resultado['consumo_produccion'], 'pk', None),
            'cambios': resultado['cambios'],
        })

    MAX_OPS_RUTA_CRITICA = 200

    @action(detail=False, methods=['get'], url_path='ruta-critica')
    def ruta_critica_bulk(self, request):
        """Ruta crítica de varias OPs: ``?op_id=1,2,3``. Solo lectura, acotada
        por empresa; los ids ajenos o inexistentes se omiten. Sin captura, la OP
        sale con los valores por defecto (sin escribir), igual que el detalle."""
        try:
            ids = {int(x) for x in request.query_params.get('op_id', '').split(',') if x.strip()}
        except ValueError:
            raise error_de_parametro('op_id', 'Lista de enteros separados por coma.')
        if not ids:
            raise ValidationError({'op_id': 'Requerido.'})
        if len(ids) > self.MAX_OPS_RUTA_CRITICA:
            raise ValidationError({'op_id': f'Máximo {self.MAX_OPS_RUTA_CRITICA} OPs por llamada.'})

        empresa = getattr(request.user, 'empresa', None)
        ops = list(
            ordenes_produccion_visibles(OrdenProduccion.objects.all(), request.user)
            .filter(pk__in=ids, activo=True).order_by('op_id')
            if empresa is not None else []
        )
        capturadas = {
            rc.op_id: rc for rc in OrdenProduccionRutaCritica.objects.filter(op__in=[op.pk for op in ops])
        }
        return Response([
            OrdenProduccionRutaCriticaSerializer(
                capturadas.get(op.pk) or OrdenProduccionRutaCritica(op=op)
            ).data
            for op in ops
        ])

    @action(detail=True, methods=['get', 'patch'], url_path='ruta-critica')
    def ruta_critica(self, request, pk=None):
        # Deliberadamente NO pasa por ``get_queryset()``: ese queryset trae el
        # prefetch pesado de detalles/BOM que este endpoint no necesita —el
        # objetivo es que actualizar un checkbox de ruta crítica sea barato.
        # Aun así se valida pertenencia a la empresa antes de tocar nada
        # (mismo criterio IDOR que ``get_op_detalle``): 404, no 403, para no
        # revelar la existencia de la OP a otra empresa. Mismo alcance que el
        # detalle: sucursales permitidas y solo OPs activas.
        # Leer (GET y HEAD) pide ``R-PRODUCCION-OP`` aquí, antes de buscar la OP, con el
        # mismo 403 de ``LecturaPorCodigo``; el PATCH sólo su propia regla (#1873).
        lectura = request.method in SAFE_METHODS
        if lectura and not any(c in permisos_de_la_peticion(request) for c in CODIGOS_PRODUCCION_OP):
            raise PermissionDenied(LecturaPorCodigo.message)
        empresa = getattr(request.user, 'empresa', None)
        op = (
            ordenes_produccion_visibles(OrdenProduccion.objects.all(), request.user)
            .filter(pk=pk, activo=True).first()
            if empresa is not None else None
        )
        if op is None:
            return Response({'msg': 'Orden de producción no encontrada'}, status=status.HTTP_404_NOT_FOUND)

        if lectura:
            # Leer no escribe: sin renglón aún se devuelven los valores por
            # defecto sin persistirlos; el renglón nace en el primer PATCH.
            instance = (
                OrdenProduccionRutaCritica.objects.filter(op=op).first()
                or OrdenProduccionRutaCritica(op=op)
            )
            return Response(OrdenProduccionRutaCriticaSerializer(instance).data)

        # PATCH: solo produccion (o superuser/admin_empresa) puede escribir
        # ruta crítica -- mismo patrón que ``exigir_mesa_control`` en
        # ``ventas.api.views`` para ``Pedido.clasificacion``/``fecha_confirmacion``.
        self._require_produccion(request.user)
        with transaction.atomic():
            # La OP primero y su estatus leído DESPUÉS del candado (EC-1130): un
            # ``estatus/`` simultáneo (Detenido, Cancelado) no se cruza con el 409
            # ni con el paso automático a Preparación. Mismo orden que ``estatus/``.
            # ``op`` ya salió del alcance del usuario; aquí se revalida que siga activa:
            # dada de baja entre la búsqueda y el candado, 404 sin escribir nada.
            op = OrdenProduccion.objects.select_for_update().filter(pk=op.pk, activo=True).first()
            if op is None:
                return Response({'msg': 'Orden de producción no encontrada'}, status=status.HTTP_404_NOT_FOUND)
            if op.estatus_op in (
                OrdenProduccion.EstatusOrdenProduccion.COMPLETADO,
                OrdenProduccion.EstatusOrdenProduccion.CANCELADO,
            ):
                return Response(
                    {'msg': f'La OP tiene estatus «{op.get_estatus_op_display()}»: su ruta crítica ya no se puede editar.'},
                    status=status.HTTP_409_CONFLICT,
                )
            # Bloqueo de fila: dos PATCH simultáneos no se pisan el sellado de fechas.
            OrdenProduccionRutaCritica.objects.get_or_create(op=op)
            instance = OrdenProduccionRutaCritica.objects.select_for_update().get(op=op)
            antes = {campo: getattr(instance, campo) for campo in estatus_op_service.CAPTURE_FIELDS}
            serializer = OrdenProduccionRutaCriticaSerializer(instance, data=request.data, partial=True)
            serializer.is_valid(raise_exception=True)
            serializer.save()
            # Capturar las etapas 2 a 5 saca a la OP de Pendiente (EC-1130).
            capturados = estatus_op_service.captured_fields(antes, instance)
            if capturados:
                estatus_op_service.move_to_preparation_on_capture(
                    op, instance, request.user, capturados, request=request,
                )
        return Response(serializer.data)

    @action(detail=True, methods=['get', 'post'], url_path='estatus')
    def estatus(self, request, pk=None):
        """GET: estatus actual y siguientes estatus posibles. POST: cambia el
        estatus. Fuera de ``get_queryset()`` (sin el prefetch de BOM) para que
        abrir el menú de estatus cueste 1-2 queries; el alcance es el mismo
        que list/detail: solo la empresa activa (#507). 404 si la OP es de
        otra empresa."""
        # Leer (GET y HEAD) pide ``R-PRODUCCION-OP`` aquí, antes de buscar la OP, con el
        # mismo 403 de ``LecturaPorCodigo``; el POST sólo su propia regla (#1873).
        lectura = request.method in SAFE_METHODS
        if lectura and not any(c in permisos_de_la_peticion(request) for c in CODIGOS_PRODUCCION_OP):
            raise PermissionDenied(LecturaPorCodigo.message)
        empresa = getattr(request.user, 'empresa', None)
        visibles = (
            ordenes_produccion_visibles(OrdenProduccion.objects.all(), request.user).filter(activo=True)
            if empresa else OrdenProduccion.objects.none()
        )

        if lectura:
            op = visibles.only('op_id', 'folio_op', 'estatus_op').filter(pk=pk).first()
            if op is None:
                return Response({'msg': 'Orden de producción no encontrada'}, status=status.HTTP_404_NOT_FOUND)
            ruta = OrdenProduccionRutaCritica.objects.filter(op_id=op.pk).first()
            return Response({
                'op_id': op.pk,
                'folio_op': op.folio_op,
                'estatus_op': op.estatus_op,
                'estatus_op_display': op.get_estatus_op_display(),
                'opciones': estatus_op_service.opciones(op, ruta, request.user),
            })

        self._require_produccion(request.user)
        estatus_destino = request.data.get('estatus_op')
        if isinstance(estatus_destino, bool) or not isinstance(estatus_destino, int):
            raise ValidationError({'estatus_op': 'Requerido: entero con el estatus destino.'})
        if estatus_destino == OrdenProduccion.EstatusOrdenProduccion.CANCELADO:
            _exigir_codigo(request.user, "D-PRODUCCION-OP", "cancelar órdenes de producción")  # EC-899
        try:
            op = estatus_op_service.cambiar_estatus(
                pk, visibles, request.user, estatus_destino,
                motivo=request.data.get('motivo') or '',
                forzar=request.data.get('forzar') is True,
                request=request,
            )
        except estatus_op_service.EstatusOpError as exc:
            return Response(exc.detalle, status=exc.codigo)
        return Response({
            'msg': 'Estatus actualizado',
            'op_id': op.pk,
            'estatus_op': op.estatus_op,
            'estatus_op_display': op.get_estatus_op_display(),
            'fecha_fin': op.fecha_fin,
            'motivo_cancelacion': op.motivo_cancelacion,
            'fecha_cancelacion': op.fecha_cancelacion,
            'cancelado_por': op.cancelado_por_id,
            'cancelado_por_nombre': nombre_cancelado_por(op),
        })

    # ``detail=False`` fuera de ``get_queryset()`` a propósito (EC-412): el
    # dashboard siempre es "todas las OP de mi empresa/sucursales", nunca una
    # sola fila, y así evita el ``select_related``/``prefetch_related``
    # pesado del listado normal -- todo aquí es ``aggregate()``/``Count`` en
    # DB, nunca iterar OPs fila por fila en Python.
    @action(detail=False, methods=["get"], url_path="kpis")
    def kpis(self, request):
        user = request.user
        # Sin empresa no se ve nada, NI el superusuario (#361): el alcance
        # debe cuadrar con ``OrdenProduccionViewSet.get_queryset()``
        # (list/detail de OP), que tampoco le da vista global al
        # superusuario -- ver el docstring de ``ordenes_produccion_visibles``.
        if getattr(user, "empresa", None) is None:
            return Response(self._kpis_vacio())

        # Parámetro desconocido → 400 (#357): antes se ignoraba con 200 y la
        # tarjeta parecía filtrada sin estarlo.
        validar_parametros(request, {"meta_otd", "sucursal", "fecha_desde", "fecha_hasta"})
        meta_otd_raw = request.query_params.get("meta_otd", "95")
        try:
            meta_otd = float(meta_otd_raw)
        except (TypeError, ValueError):
            raise error_de_parametro("meta_otd", "Debe ser un número.")
        if not math.isfinite(meta_otd) or not (0 <= meta_otd <= 100):
            raise error_de_parametro("meta_otd", "Debe ser un número entre 0 y 100.")

        # Alcance: SIEMPRE la empresa activa del usuario (#361), y dentro de
        # ella por sucursal (#355) -- admin/superuser ven todas, el resto
        # solo ``sucursales_permitidas()``.
        base = ordenes_produccion_visibles(ordenes_produccion_base(), user)
        # ``fecha_desde``/``fecha_hasta`` acotan por ``fecha_entrega_estimada``:
        # la fecha compromiso con la que se miden los dos KPIs.
        sucursal = entero_param(request, "sucursal")
        fecha_desde, fecha_hasta = rango_fechas(request)
        if sucursal is not None:
            base = base.filter(sucursal_id=sucursal)
        if fecha_desde:
            base = base.filter(fecha_entrega_estimada__gte=fecha_desde)
        if fecha_hasta:
            base = base.filter(fecha_entrega_estimada__lte=fecha_hasta)
        data = {
            "generado_en": timezone.now(),
            "filtros": {
                "meta_otd": meta_otd,
                "sucursal": sucursal,
                "fecha_desde": fecha_desde,
                "fecha_hasta": fecha_hasta,
            },
        }
        # Todos los conteos en UNA consulta (antes el de atrasadas era otra).
        # Invariante (#362): a_tiempo + tardias + sin_clasificar == terminadas.
        conteos = base.aggregate(
            terminadas=Count("op_id", filter=_OP_TERMINADA),
            a_tiempo=Count("op_id", filter=_OP_TERMINADA & _OP_A_TIEMPO),
            tardias=Count("op_id", filter=_OP_TERMINADA & _OP_TARDIA),
            sin_clasificar=Count("op_id", filter=_OP_TERMINADA & ~_OP_CON_AMBAS_FECHAS),
            atrasadas=Count("op_id", filter=_op_atrasada()),
        )
        data["cumplimiento_a_tiempo"] = self._kpi_otd(base, meta_otd, conteos)
        data["avance_produccion"] = {
            "disponible": False,
            "motivo": "No se registra piezas terminadas por OP en el esquema actual (solo piezas programadas).",
        }
        data["eficiencia_linea"] = {
            "disponible": False,
            "motivo": "No existen campos de SAM, operarios asignados ni minutos trabajados en el esquema actual.",
        }
        data["ops_atrasadas"] = self._kpi_atrasadas(base, conteos["atrasadas"] or 0)
        return Response(data)

    def _kpis_vacio(self):
        return {
            "generado_en": timezone.now(),
            "filtros": None,
            "cumplimiento_a_tiempo": {"disponible": False, "motivo": "Usuario sin empresa asignada."},
            "avance_produccion": {"disponible": False, "motivo": "Usuario sin empresa asignada."},
            "eficiencia_linea": {"disponible": False, "motivo": "Usuario sin empresa asignada."},
            "ops_atrasadas": {"disponible": False, "motivo": "Usuario sin empresa asignada."},
        }

    def _semaforo(self, pct, meta):
        if pct is None:
            return "sin_datos"
        if pct >= meta:
            return "verde"
        if pct >= meta - 10:
            return "amarillo"
        return "rojo"

    def _kpi_otd(self, base, meta_otd, conteos):
        # "Terminada" = estatus_op Completado (#354) -- NO por fecha_fin: ese
        # campo casi nunca se llena (solo lo hace una recepción automática de
        # OC con cerrar_orden=True), así que decidir por su presencia dejaba
        # fuera OPs completadas de verdad y, al revés, dejaba entrar
        # Canceladas que sí tuvieran fecha_fin capturada a mano.
        # "A tiempo" exige fecha_fin Y fecha_entrega_estimada: sin alguna de
        # las dos no se puede afirmar que llegó a tiempo NI que llegó tarde,
        # así que esa OP cuenta en el denominador (está terminada) pero no
        # entra ni al numerador ni al drill-down de tardías.
        terminadas = _ops_terminadas(base)

        # #362: conteo exacto de tardías y sin-clasificar en el aggregate() de
        # ``kpis`` (nunca len(drill_down_tardias), que se corta en 20).
        total = conteos["terminadas"] or 0
        a_tiempo = conteos["a_tiempo"] or 0
        n_tardias = conteos["tardias"] or 0
        sin_clasificar = conteos["sin_clasificar"] or 0
        pct = round((a_tiempo / total) * 100, 1) if total else None

        # ``-op_id`` desempata: dos OP con la misma ``fecha_fin`` no cambian de
        # lugar entre llamadas.
        drill_down_tardias = [
            {**row, "fecha_fin": timezone.localtime(row["fecha_fin"]) if row["fecha_fin"] else None}
            for row in terminadas.filter(_OP_TARDIA)
            .order_by("-fecha_fin", "-op_id")
            .values("op_id", "folio_op", "fecha_fin", "fecha_entrega_estimada")[:TOPE_DRILL_DOWN]
        ]
        return {
            "disponible": True,
            "pct": pct,
            "meta": meta_otd,
            "semaforo": self._semaforo(pct, meta_otd),
            "ops_terminadas": total,
            "ops_a_tiempo": a_tiempo,
            "ops_tardias": n_tardias,
            "ops_sin_clasificar": sin_clasificar,
            "drill_down_tardias": drill_down_tardias,
            "drill_down_tardias_total": n_tardias,
            "drill_down_tardias_truncado": n_tardias > len(drill_down_tardias),
            # Todas las del conjunto: GET .../orden-produccion/?kpi=tardias
            "listado": "?kpi=tardias",
        }

    def _kpi_atrasadas(self, base, total):
        # Solo cuenta lo que hoy es medible: OP vencida (fecha_entrega_estimada
        # ya pasó) y todavía no cerrada. La otra mitad del KPI del ticket
        # ("avance menor al tiempo transcurrido") necesita piezas terminadas
        # por OP, que no existen en el esquema -- ver avance_produccion.
        hoy = timezone.localdate()
        vencidas_qs = _ops_atrasadas(base)
        drill_down = [
            {
                "op_id": row["op_id"],
                "folio_op": row["folio_op"],
                "fecha_entrega_estimada": row["fecha_entrega_estimada"],
                "dias_vencida": (hoy - row["fecha_entrega_estimada"]).days,
            }
            for row in vencidas_qs.order_by("fecha_entrega_estimada", "op_id").values(
                "op_id", "folio_op", "fecha_entrega_estimada"
            )[:TOPE_DRILL_DOWN]
        ]
        return {
            "disponible": True,
            "total": total,
            "nota": "Solo cuenta OPs vencidas (fecha_entrega_estimada pasada); no incluye 'en riesgo por avance'.",
            "drill_down": drill_down,
            "drill_down_total": total,
            "drill_down_truncado": total > len(drill_down),
            # Todas las del conjunto: GET .../orden-produccion/?kpi=atrasadas
            "listado": "?kpi=atrasadas",
        }

class ConsumoProduccionViewSet(viewsets.ModelViewSet):
    # Sin ``select_related('op')``: el serializer sólo publica ``op`` como id
    # (``op_id``) y el filtro por empresa ya hace su JOIN (EC-1025).
    queryset = ConsumoProduccion.objects.all().prefetch_related('detalles__producto')
    serializer_class = ConsumoProduccionSerializer
    http_method_names = ['get', 'post']

    def get_queryset(self):
        user = self.request.user
        empresa = getattr(user, 'empresa', None)
        if empresa is None:
            return ConsumoProduccion.objects.none()
        return self.queryset.filter(op__empresa=empresa)

    def create(self, request, *args, **kwargs):
        # EC-880: mismo gate que las demás escrituras de consumo de la OP
        # (``recalcular-consumos``); antes cualquier usuario de la empresa podía
        # crear encabezados de consumo (vacíos) para cualquier OP.
        _require_produccion(request.user)
        return super().create(request, *args, **kwargs)

    # Sin ``confirmar``/``anular``: eran stubs que respondían 200 sin hacer nada (#1124).

class ProductoTerminadoEntradasViewSet(viewsets.ModelViewSet):
    queryset = ProductoTerminadoEntradas.objects.all()
    serializer_class = ProductoTerminadoEntradasSerializer
    http_method_names = ['get', 'post']

    def get_queryset(self):
        # La entrada no tiene ``empresa`` propia: su empresa es la de su OP
        # (mismo criterio que ``ConsumoProduccionViewSet``). Siempre
        # ``user.empresa``, superusuario incluido; sin empresa no se ve nada.
        empresa = getattr(self.request.user, 'empresa', None)
        if empresa is None:
            return ProductoTerminadoEntradas.objects.none()
        return self.queryset.filter(op__empresa=empresa)

    # Sin ``confirmar``/``anular``: eran stubs que respondían 200 sin hacer nada (#1124).

def _suma_avances(modelo, fk, campo, **filtro):
    """``Σ campo`` de los avances activos de la orden (``OuterRef("pk")``) como
    subconsulta: el listado la anota y no hace un viaje por orden."""
    from django.db.models import FloatField
    return Coalesce(
        Subquery(
            modelo.objects.filter(**{fk: OuterRef("pk")}, activo=True, **filtro)
            .order_by().values(fk).annotate(t=Sum(campo)).values("t")[:1],
            output_field=FloatField(),
        ),
        Value(0.0),
        output_field=FloatField(),
    )


# Filtros del listado de OB/OR/OCM y de su ``resumen/`` (EC-1046): los lee
# ``_ListadoOrdenServicioMixin._filtrar_listado``. Se publican en el OpenAPI aquí
# porque ``get_queryset`` los lee a mano (sin ``filterset_fields``/``search_fields``).
def _params_listado_orden_servicio(campo_estatus, con_estatus=True, ligero=False, folio=None, cobertura=False,
                                   operador=False, proveedor=False):
    params = []
    if con_estatus:
        params.append(OpenApiParameter(campo_estatus, OpenApiTypes.STR, description=(
            f"`{campo_estatus}`: uno o varios separados por coma (`5,7`). No entero o "
            "inexistente → 400.")))
    params += [
        OpenApiParameter("sucursal", OpenApiTypes.INT, description="Sucursal de la orden. No entero → 400."),
        OpenApiParameter("pedido", OpenApiTypes.INT, description="Pedido de la orden. No entero → 400."),
        OpenApiParameter("usuario_asignado", OpenApiTypes.INT, description="Operador asignado. No entero → 400."),
        OpenApiParameter("fecha_inicio_desde", OpenApiTypes.DATE, description=(
            "Alta (`fecha_inicio`, día local) ≥. Inválida → 400.")),
        OpenApiParameter("fecha_inicio_hasta", OpenApiTypes.DATE, description=(
            "Alta (`fecha_inicio`, día local) ≤. Inválida → 400.")),
        OpenApiParameter("con_observaciones", OpenApiTypes.BOOL, description=(
            "`true`: con observaciones; `false`: vacías o solo espacios. Otro valor → 400.")),
        OpenApiParameter("search", OpenApiTypes.STR, description=(
            "Contiene, sin distinguir mayúsculas: folio, folio del pedido, observaciones, operador "
            "(nombre completo o correo), sucursal y, en OB, proveedor.")),
    ]
    if ligero:
        params.append(OpenApiParameter("ligero", OpenApiTypes.BOOL, description=(
            "`true`: cada fila sin `detalles`, con `num_partidas` (entero) y `resumen_avance` / "
            "cobertura calculados en la consulta; el resto de los campos no cambia. Por omisión "
            "`false`. Otro valor → 400.")))
    if cobertura:
        params.append(OpenApiParameter("cobertura", OpenApiTypes.BOOL, description=(
            "EC-1063: `true`: `cobertura_completa`; `false`: no completa (parcial, cancelada o sin "
            "piezas contratadas). Otro valor → 400.")))
    if folio:
        nombres = [
            folio, "pedido_folio", "sucursal_nombre", "fecha_pedido", "fecha_vence", "cantidad_total", "avance",
            *(["cobertura"] if cobertura else []), *(["usuario_nombre"] if operador else []),
            *(["proveedor_nombre"] if proveedor else []), "fecha_inicio", campo_estatus, "prioridad",
            "observaciones", "pedido__folio", "sucursal__nombre",
        ]
        params.append(OpenApiParameter("ordering", OpenApiTypes.STR, description=(
            "EC-1063: columnas separadas por coma, `-` para descendente: " + ", ".join(f"`{n}`" for n in nombres)
            + ". Nulos al final y desempate `-id`. Sin él, alta más reciente primero. Otro nombre → 400. "
            "Un parámetro que el listado no soporta también → 400 (`parametros`).")))
    return params


# "En blanco" como ``value.trim() === ""`` del frontend (EC-1046): los espacios que
# quita ``String.prototype.trim`` (WhiteSpace + LineTerminator de ECMAScript). El
# ``\s`` de PostgreSQL no coincide: no incluye U+FEFF y sí incluye U+0085.
_ESPACIOS_JS = "".join(map(chr, (
    0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x20, 0xA0, 0x1680, 0x2028, 0x2029, 0x202F, 0x205F, 0x3000, 0xFEFF,
))) + chr(0x2000) + "-" + chr(0x200A)
_REGEX_EN_BLANCO_JS = f"^[{_ESPACIOS_JS}]*$"


class _ListadoOrdenServicioMixin(ListadoEstrictoMixin):
    """Listado de OB/OR/OCM en modo servidor (EC-1046): filtros, búsqueda, fila
    ligera (``?ligero=true``) y ``resumen/`` por estatus. EC-1063: ``?ordering=``
    por las columnas de la tabla (lista blanca curada; otro nombre → 400),
    ``?cobertura=`` en OB/OR y parámetro desconocido en el listado → 400.

    Sin ningún parámetro el listado responde exactamente lo de antes. Cada
    viewset declara su modelo de renglón y sus campos."""

    campo_estatus = None
    campo_folio = None
    modelo_detalle = None
    fk_detalle = None
    busca_proveedor = False
    #: Gemela SQL de ``cobertura_completa`` (``Orden*Service.cobertura_completa_sql``);
    #: ``None`` en OCM, que no tiene cobertura en el listado.
    cobertura_sql = None
    #: OR y OCM tienen columna Operador; OB no (EC-1063).
    ordena_operador = False
    PARAMETROS_RESUMEN = frozenset({
        "sucursal", "pedido", "usuario_asignado", "fecha_inicio_desde", "fecha_inicio_hasta",
        "con_observaciones", "search",
    })
    filter_backends = [DjangoFilterBackend, BusquedaSoloListadoFilter, OrdenamientoDeVista]

    def get_parametros_listado(self):
        parametros = {
            *self.PARAMETROS_RESUMEN, self.campo_estatus, "ligero", "ordering", "limit", "offset",
        }
        if self.cobertura_sql:
            parametros.add("cobertura")
        return parametros

    # --- ``?ordering=`` (EC-1063) ------------------------------------------------
    # Nombres públicos = ids de columna del frontend; más los de siempre que
    # funcionaban (``folio_*``, ``fecha_inicio``, ``estatus_*``, ``pedido__folio``,
    # ``sucursal__nombre``, ``prioridad``, ``observaciones``). Sin ``get_*_display`` ni
    # ``detalles`` (#1747). Los calculados se anotan sólo si el orden los pide.

    @property
    def ordering_fields(self):
        campos = [
            self.campo_folio, "pedido_folio", "pedido__folio", "sucursal_nombre", "sucursal__nombre",
            "fecha_pedido", "fecha_vence", "cantidad_total", "avance", "fecha_inicio", self.campo_estatus,
            "prioridad", "observaciones",
        ]
        if self.cobertura_sql:
            campos.append("cobertura")
        if self.ordena_operador:
            campos.append("usuario_nombre")
        if self.busca_proveedor:
            campos.append("proveedor_nombre")
        return campos

    @property
    def ordering_rutas(self):
        # En la fila ligera lo programado ya viene anotado: se reusa.
        return {
            "pedido_folio": "pedido__folio",
            "sucursal_nombre": "sucursal__nombre",
            "fecha_pedido": "orden_fecha_pedido",
            "fecha_vence": "orden_fecha_vence",
            "cantidad_total": "cantidad_programada_orden" if self._es_listado_ligero() else "orden_cantidad_total",
            "avance": "orden_avance",
            "cobertura": "orden_cobertura",
            "usuario_nombre": "orden_usuario_nombre",
            "proveedor_nombre": "orden_proveedor_nombre",
        }

    def get_ordering_anotaciones(self, request):
        from django.db.models.functions import TruncDate
        from produccion.api.serializers import porcentaje_avance_sql
        from ventas.services.clasificacion_service import rango_fecha_entrega_sql
        programada = (
            F("cantidad_programada_orden") if self._es_listado_ligero()
            else _suma_renglones(self.modelo_detalle, self.fk_detalle)
        )
        anotaciones = {
            "orden_cantidad_total": _suma_renglones(self.modelo_detalle, self.fk_detalle),
            # ``fecha_pedido`` = ``localdate(pedido.created_at)``: ``TruncDate`` usa la zona actual.
            "orden_fecha_pedido": TruncDate("pedido__created_at"),
            "orden_fecha_vence": rango_fecha_entrega_sql("pedido__")[1],
            # ``resumen_avance.porcentaje_avance``: ``av_cantidad`` ya viene anotada en el listado.
            "orden_avance": porcentaje_avance_sql("av_cantidad", programada),
            "orden_usuario_nombre": nombre_para_mostrar_sql("usuario_asignado"),
            # La columna "Centro" muestra ``proveedor_nombre ?? "Interno"``.
            "orden_proveedor_nombre": Coalesce("proveedor__nombre", Value("Interno")),
        }
        if self.cobertura_sql:
            anotaciones["orden_cobertura"] = self.cobertura_sql()
        return anotaciones

    def _filtrar_cobertura(self, queryset):
        """``?cobertura=true|false`` (EC-1063, OB/OR): ``cobertura_completa`` de la fila
        en la consulta. ``false`` = no completa: incluye canceladas y las de
        contratado 0, como el filtro "Parcial" del frontend. Otro valor → 400."""
        if not self.cobertura_sql:
            return queryset
        valor = booleano_param(self.request, "cobertura", None)
        if valor is None:
            return queryset
        return queryset.alias(filtro_cobertura=self.cobertura_sql()).filter(filtro_cobertura=valor)

    def _estatus_choices(self):
        return self.queryset.model._meta.get_field(self.campo_estatus).choices

    def _es_listado_ligero(self):
        return self.action == "list" and booleano_param(self.request, "ligero", False)

    def _anotaciones_ligeras(self):
        """Lo que reemplaza a ``detalles`` en la fila ligera, por subconsulta."""
        return {
            "cantidad_programada_orden": _suma_renglones(self.modelo_detalle, self.fk_detalle),
            "num_partidas": _suma_renglones(self.modelo_detalle, self.fk_detalle, "pk", Count, IntegerField()),
        }

    def _filtrar_listado(self, queryset, con_estatus=True):
        """Filtros del listado; ``con_estatus=False`` en ``resumen/``, que desglosa
        justamente por estatus. Valor inválido → 400 ``{param: [mensaje]}``."""
        request = self.request
        if con_estatus:
            validos = {valor for valor, _ in self._estatus_choices()}
            estatus = estatus_param(request, validos, nombre=self.campo_estatus)
            if estatus is not None:
                queryset = queryset.filter(**{f"{self.campo_estatus}__in": estatus})
        for nombre in ("sucursal", "pedido", "usuario_asignado"):
            valor = entero_param(request, nombre)
            if valor is not None:
                queryset = queryset.filter(**{f"{nombre}_id": valor})
        desde, hasta = rango_fechas(request, "fecha_inicio_desde", "fecha_inicio_hasta")
        if desde:
            queryset = queryset.filter(fecha_inicio__date__gte=desde)
        if hasta:
            queryset = queryset.filter(fecha_inicio__date__lte=hasta)
        con_obs = booleano_param(request, "con_observaciones", None)
        if con_obs is not None:
            vacias = Q(observaciones__isnull=True) | Q(observaciones__regex=_REGEX_EN_BLANCO_JS)
            queryset = queryset.exclude(vacias) if con_obs else queryset.filter(vacias)
        texto = q_param(request, "search")
        if texto:
            condicion = (
                Q(**{f"{self.campo_folio}__icontains": texto})
                | Q(pedido__folio__icontains=texto)
                | Q(observaciones__icontains=texto)
                | Q(operador_busqueda__icontains=texto)
                | Q(sucursal__nombre__icontains=texto)
            )
            if self.busca_proveedor:
                condicion |= Q(proveedor__nombre__icontains=texto)
            queryset = queryset.annotate(operador_busqueda=nombre_para_mostrar_sql("usuario_asignado")).filter(condicion)
        return queryset

    def _cubierto(self, orden):
        """Piezas que programa la orden: de la anotación en la fila ligera, de los
        renglones precargados en la normal (mismo valor)."""
        if hasattr(orden, "cantidad_programada_orden"):
            return float(orden.cantidad_programada_orden or 0)
        return sum(float(d.cantidad or 0) for d in orden.detalles.all())

    @action(detail=False, methods=["get"], url_path="resumen")
    def resumen(self, request):
        """EC-1046: por estatus, órdenes, piezas programadas (Σ
        ``detalles.cantidad``, la ``resumen_avance.cantidad_programada`` del
        listado), ``partidas`` (renglones, el ``num_partidas`` de la fila ligera)
        y ``pedidos`` distintos, con los filtros del listado salvo el de estatus.
        ``{total: {ordenes, cantidad_programada, partidas, pedidos}, por_estatus:
        [{estatus, estatus_display, ordenes, cantidad_programada, partidas,
        pedidos}]}``; ``total.pedidos`` cuenta cada pedido una vez aunque tenga
        órdenes en varios estatus. Dos consultas (la agrupada y la de pedidos
        distintos); parámetro no soportado (incluido el de estatus) → 400."""
        # Los filtros del listado salvo el de estatus (EC-1063: también ``cobertura``).
        validar_parametros(request, {*self.PARAMETROS_RESUMEN, *(("cobertura",) if self.cobertura_sql else ())})
        queryset = self._filtrar_cobertura(self._filtrar_listado(self.get_queryset(), con_estatus=False))
        return Response(_resumen_por_estatus(
            queryset, self.campo_estatus, self._estatus_choices(),
            piezas=_suma_renglones(self.modelo_detalle, self.fk_detalle),
            partidas=_suma_renglones(self.modelo_detalle, self.fk_detalle, "pk", Count, IntegerField()),
            distintos={"pedidos": "pedido_id"},
        ))


@extend_schema_view(
    list=extend_schema(parameters=_params_listado_orden_servicio("estatus_bordado", ligero=True, folio="folio_bordado", cobertura=True, proveedor=True)),
    resumen=extend_schema(
        parameters=_params_listado_orden_servicio("estatus_bordado", con_estatus=False, cobertura=True),
        responses={200: OpenApiTypes.OBJECT},
    ),
)
class OrdenBordadoViewSet(_ListadoOrdenServicioMixin, ListadoPaginableMixin, _EscrituraConCodigoMixin, mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.CreateModelMixin, mixins.UpdateModelMixin, mixins.DestroyModelMixin, GenericViewSet):
    queryset = OrdenesBordado.objects.filter()
    serializer_class = OrdenBordadoSerializer
    permission_classes = [IsAuthenticated, LecturaPorCodigo]
    # ``onboarding`` pide ``R-PRODUCCION-OB`` sólo en su GET (``_onboarding_orden_get``):
    # declararlo aquí lo exigía también a la POST de alta, que pide sólo ``C-`` (EC-1097).
    codigos_lectura = _lectura(CODIGOS_PRODUCCION_OB, "onboarding_pedidos", "resumen")
    acciones_sin_codigo = ("onboarding",)
    permiso_editar = "E-PRODUCCION-OB"
    permiso_borrar = "D-PRODUCCION-OB"
    campo_estatus = "estatus_bordado"
    campo_folio = "folio_bordado"
    modelo_detalle = OrdenBordadoDetalle
    fk_detalle = "ob"
    busca_proveedor = True
    cobertura_sql = staticmethod(OrdenBordadoService.cobertura_completa_sql)

    def perform_update(self, serializer):
        """Guarda y responde con la orden recién leída y precargada (EC-889).

        DRF serializaba la instancia del PATCH sin precarga: ``producto``,
        ``talla`` y el ``bordado_config`` del pedido se consultaban por renglón
        (104 consultas y ~10 s con 33 renglones). Se relee con el mismo
        ``get_queryset()`` del detalle y el config del pedido va en UNA consulta
        (``leer_mapa_pdt``), igual que en ``retrieve``.
        """
        serializer.save()
        orden = self.get_queryset().get(pk=serializer.instance.pk)
        config_map, sku_map, _ = leer_mapa_pdt(
            orden.pedido_id, "bordado_config", OrdenBordadoService._tallas_bordado_qs(orden.pedido_id),
        )
        serializer.instance = orden
        serializer.context.update(pdt_bordado_config_map=config_map, sku_por_linea=sku_map)

    def perform_destroy(self, instance):
        from produccion.services.cancelacion_service import auditar_baja
        auditar_baja(self.request, instance._meta.db_table, instance.empresa_id, instance.pk,
                     {"folio": instance.folio_bordado, "activo": True})
        instance.soft_delete()

    @action(detail=True, methods=["post"], url_path="cancelar")
    def cancelar(self, request, pk=None):
        """Cancela la orden con ``motivo`` (obligatorio). Permiso de borrado de la
        sección. No se cancela terminada ni con salida a maquila enviada. Deja
        ``motivo_cancelacion``/``fecha_cancelacion``/``cancelado_por`` y auditoría."""
        from produccion.services.cancelacion_service import cancelar_orden_servicio, motivo_de
        orden = self.get_object()  # otra empresa: 404
        motivo = motivo_de(request.data)
        orden = cancelar_orden_servicio("bordado", orden, request.user, motivo, request)
        return Response({
            "id": orden.pk, "folio": orden.folio_bordado,
            "estatus": orden.estatus_bordado,
            "motivo_cancelacion": orden.motivo_cancelacion, "fecha_cancelacion": orden.fecha_cancelacion,
            "cancelado_por": orden.cancelado_por_id,
            "cancelado_por_nombre": nombre_cancelado_por(orden),
        })

    def get_queryset(self):
        """Aislamiento multi-tenant: empresa + sucursal.

        El predicado vive en ``produccion.scope`` (base + visibles), compartido
        con el buscador global: siempre la empresa activa (``user.empresa``,
        superusuario incluido, EC-880) y sin empresa no se ve nada; dentro de
        ella superusuario y admin de empresa ven todas las sucursales y el resto
        queda acotado a ``sucursales_permitidas()``. ``list`` devuelve ``200 []``
        fuera de alcance y ``retrieve`` de otra empresa/sucursal devuelve ``404``
        (no ``403``): no se revela la existencia del documento.

        ``select_related``/``prefetch_related`` cortan el N+1: el serializer
        resuelve ``pedido`` (``pedido_folio``), ``usuario_asignado``
        (``usuario_nombre``), ``empresa``/``sucursal``
        (``empresa_nombre``/``sucursal_nombre``) y ``proveedor``
        (``proveedor_nombre``/``proveedor_display``) por orden, y por renglón de
        ``detalles``, ``producto``/``talla``/``color``.

        ``resumen/`` (EC-1046) solo agrupa: mismo alcance, sin precargas. La
        fila ligera no precarga ``detalles``: anota sus totales.
        """
        if self.action == "resumen":
            return ordenes_bordado_visibles(ordenes_bordado_base(), self.request.user)
        ligero = self._es_listado_ligero()
        qs = ordenes_bordado_base().select_related(
            "pedido", "usuario_asignado", "empresa", "sucursal", "proveedor", "cancelado_por",
        )
        if not ligero:
            qs = qs.prefetch_related(
                Prefetch(
                    "detalles",
                    # ``order_by`` local al Prefetch, no ``Meta.ordering``: el
                    # modelo no declara orden y el de la BD no es estable, así
                    # que ``detalles`` salía en distinto orden en list y en
                    # retrieve. Ponerlo en el ``Meta`` afectaría toda consulta
                    # al modelo (admin incluido); aquí sólo afecta a esta vista.
                    # Por línea del pedido; las tallas de cada una las ordena el
                    # serializer en memoria, de chica a grande (EC-1080), igual en
                    # ``detalles`` y ``resumen_avance.por_detalle``. Nada reparte
                    # cantidades por posición.
                    queryset=OrdenBordadoDetalle.objects.select_related(
                        "producto", "talla", "color", "pedido_detalle"
                    ).order_by("pedido_detalle_id", "id"),
                )
            )
        # Listado más reciente primero; ``-id`` como desempate estable.
        qs = qs.order_by("-fecha_inicio", "-id")
        if self.action == "list":
            qs = self._filtrar_cobertura(self._filtrar_listado(qs))
            if ligero:
                qs = qs.annotate(
                    **self._anotaciones_ligeras(),
                    puntadas_presupuesto_orden=_suma_renglones(OrdenBordadoDetalle, "ob", "puntadas", salida=IntegerField()),
                    puntadas_presupuesto_total_orden=_suma_renglones(
                        OrdenBordadoDetalle, "ob", F("puntadas") * F("cantidad"),
                    ),
                )
            qs = qs.annotate(
                av_cantidad=_suma_avances(BordadoAvances, "ob", "cantidad_bordada"),
                av_puntadas_realizadas=_suma_avances(BordadoAvances, "ob", "puntadas_realizadas"),
                av_puntadas_total=_suma_avances(BordadoAvances, "ob", "puntadas_total"),
                # Promedio ponderado de puntadas por pieza, como el retrieve.
                av_pp_num=_suma_avances(
                    BordadoAvances, "ob", F("puntadas_por_pieza") * F("cantidad_bordada"),
                    puntadas_por_pieza__gt=0, cantidad_bordada__gt=0,
                ),
                av_pp_den=_suma_avances(
                    BordadoAvances, "ob", "cantidad_bordada",
                    puntadas_por_pieza__gt=0, cantidad_bordada__gt=0,
                ),
            )
        if self.action == "retrieve":
            # ``pedido_vinculado.cliente`` (EC-880): respaldo al cliente vivo
            # cuando la foto del pedido está vacía, en el mismo JOIN.
            qs = qs.select_related("pedido__cliente")
        return ordenes_bordado_visibles(qs, self.request.user)

    def get_serializer_class(self):
        # list → renglón ligero, sin los campos que obligan a re-leer
        # ``PedidoDetalleTalla`` una vez por renglón (ver
        # ``OrdenBordadoDetalleListSerializer``), más los tres campos de
        # cobertura. retrieve → el serializer completo más el contexto de
        # parcialidad por línea. ``create`` conserva ``OrdenBordadoSerializer``
        # tal cual, para no alterar lo que devuelve el alta.
        # Mismo patrón que ``TransferenciaViewSet``.
        if self.action == "list":
            return OrdenBordadoListaLigeraSerializer if self._es_listado_ligero() else OrdenBordadoListSerializer
        if self.action == "retrieve":
            return OrdenBordadoRetrieveSerializer
        return OrdenBordadoSerializer

    def _serializar_pagina(self, ordenes):
        """Serializa un conjunto de órdenes con la cobertura ya resuelta.

        La cobertura se calcula para el conjunto ENTERO antes de serializar, en
        vez de dos queries por fila. Lo cubierto sale de los ``detalles`` ya
        prefetcheados (todos los renglones, como la suma agrupada que
        reemplaza, igual que ``retrieve``); sólo lo contratado cuesta 1 query
        agrupada (EC-1025).
        """
        ordenes = list(ordenes)
        cubierto = {o.pk: self._cubierto(o) for o in ordenes}
        return self.get_serializer(
            ordenes,
            many=True,
            context={
                **self.get_serializer_context(),
                "cobertura": OrdenBordadoService.cobertura_por_orden(ordenes, cubierto_override=cubierto),
            },
        )

    def list(self, request, *args, **kwargs):
        """Listado con la cobertura de cada orden sobre su pedido.

        Réplica de ``ListModelMixin.list`` —incluida la paginación, que la
        versión anterior de este override omitía: sin ``paginate_queryset`` este
        endpoint habría ignorado en silencio cualquier
        ``DEFAULT_PAGINATION_CLASS`` que se configurara después, devolviendo el
        arreglo completo mientras el resto de los listados sí paginaba—. Lo
        único que añade es el contexto de cobertura.
        """
        queryset = self.filter_queryset(self.get_queryset())

        page = self.paginate_queryset(queryset)
        if page is not None:
            return self.get_paginated_response(self._serializar_pagina(page).data)

        return Response(self._serializar_pagina(list(queryset)).data)

    def retrieve(self, request, *args, **kwargs):
        """Detalle con el contexto de parcialidad del pedido.

        Resuelve una sola vez —para todos los renglones— lo contratado, lo ya
        asignado por las OBs activas y las órdenes hermanas. La cobertura
        (``cantidad_cubierta``/``cantidad_contratada``/``cobertura_completa``)
        también viaja aquí: el serializer del detalle hereda del de listado, así
        que el diálogo puede enunciar "cubre 7 de 40" sin leer además la fila
        del listado.
        """
        orden = self.get_object()

        # ``bordado_config`` de TODAS las tallas del pedido, en UNA query, con
        # la misma clave que usa el renglón. Sin esto,
        # ``OrdenBordadoDetalleSerializer._get_pedido_detalle_talla`` consultaba
        # ``PedidoDetalleTalla`` una vez por renglón (su caché no puede acertar:
        # la clave es única por renglón). Se lee en vivo del pedido —no del
        # snapshot ``OrdenBordadoDetalle.configuracion``— porque el contrato es
        # publicar el config ACTUAL: ver
        # ``ToleranciaFormaConfigTests.test_retrieve_ob_con_config_arreglo_no_revienta``,
        # que edita el pedido después de emitir la orden y espera el valor nuevo.
        # Sin filtro por ``lleva_bordado``/``cantidad``: la query por fila
        # tampoco lo tenía, y un renglón cuyo pedido cambió después seguiría
        # resolviendo su config.
        # La misma query trae el ``sku`` de la variante de cada talla
        # (``detalles[].sku``) y las tallas de la parcialidad, sin viaje extra.
        pdt_config_map, sku_por_linea, tallas_ot = leer_mapa_pdt(
            orden.pedido_id, "bordado_config", OrdenBordadoService._tallas_bordado_qs(orden.pedido_id),
        )
        por_linea, por_detalle, hermanas, aproximado = (
            OrdenBordadoService.partialidad_de_orden(orden, tallas=tallas_ot)
        )

        avances = list(
            BordadoAvances.objects
            .filter(ob=orden, activo=True)
            .select_related(
                "usuario",
                "orden_bordado_detalle",
                "orden_bordado_detalle__producto",
                "orden_bordado_detalle__talla",
                "orden_bordado_detalle__color",
                "pedido_detalle_talla",
                "pedido_detalle_talla__talla",
            )
            .order_by("-fecha", "-id")
        )
        # Numerador y denominador de la cobertura, ya en memoria: los renglones
        # de la OB vienen del prefetch de ``detalles`` (``.all()`` lee su caché)
        # y lo contratado por el pedido es la suma de ``por_detalle``, que
        # ``partialidad_de_orden`` armó con el MISMO predicado que
        # ``contratado_por_pedido`` (``lleva_bordado=True, cantidad__gt=0``, sin muestras
        # sin SKU: ``excluir_muestras_sin_sku``).
        # Pasarlos evita repetir esas dos agregaciones; el listado, que no los
        # tiene, sigue consultándolas.
        cubierto = sum(float(d.cantidad or 0) for d in orden.detalles.all())
        contratado = sum(v[0] for v in por_detalle.values())

        serializer = self.get_serializer(
            orden,
            context={
                **self.get_serializer_context(),
                "cobertura": OrdenBordadoService.cobertura_por_orden(
                    [orden],
                    cubierto_override={orden.pk: cubierto},
                    contratado_override={orden.pedido_id: contratado},
                ),
                "partialidad_por_linea": por_linea,
                "partialidad_por_detalle": por_detalle,
                "hermanas": hermanas,
                "reparto_aproximado": aproximado,
                "avances": avances,
                "pdt_bordado_config_map": pdt_config_map,
                "sku_por_linea": sku_por_linea,
            },
        )
        return Response(serializer.data)

    def create(self, request):
        _exigir_codigo(request.user, "C-PRODUCCION-OB", "crear órdenes de bordado")  # EC-899
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        orden_bordado = OrdenBordadoService.save(serializer.validated_data, request.user)
        return Response(
            _respuesta_alta(orden_bordado, OrdenBordadoDetalle, OrdenBordadoSerializer, "bordado_config", OrdenBordadoService._tallas_bordado_qs),
            status=status.HTTP_201_CREATED,  # #1875: como el POST de onboarding/
        )

    @extend_schema(
        summary="Pedidos del onboarding, para el selector (paginado)",
        description=(
            "Los pedidos de la lista `pedidos` de `onboarding/` (mismo alcance, elegibilidad, "
            "permisos y orden), sin `detalles` y con búsqueda en servidor (EC-1096). "
            "Mismo contrato que los `selector/`: `q`, `limit`/`offset` e `ids`."
        ),
        parameters=[*pedidos_onboarding.selector_pedidos.PARAMETROS_OPENAPI],
        responses=pedidos_onboarding.PaginaPedidosOrdenSerializer,
        filters=False,
    )
    @action(detail=False, methods=["get"], url_path="onboarding/pedidos", url_name="onboarding-pedidos")
    def onboarding_pedidos(self, request):
        user = request.user
        empresa = getattr(user, "empresa", None)
        return pedidos_onboarding.responder(
            request, pedidos_onboarding.BORDADO, empresa, _sucursales_onboarding(user) if empresa else None,
        )

    @_onboarding_orden_schema("folio_ob_sugerido")
    @action(detail=False, methods=["get", "post"], url_path="onboarding", url_name="onboarding")
    def onboarding(self, request):
        """Onboarding para OrdenBordado (patrón WMS picking/packing/despacho).

        GET → catálogos de pedidos con prendas que requieren bordado,
        operadores de la empresa, preview del folio siguiente y un detalle
        por pedido con las líneas elegibles (producto/talla/color/cantidad
        + ubicaciones/foto del bordado_config). Este detalle permite al
        frontend armar un selector de cantidades antes de crear la OB.

        POST → mismo save que create() (comparte serializer y service).
        Body opcional `detalles_override[]` permite que el usuario elija
        por cada línea qué cantidad incluir en la OB (en vez del 100%).
        """
        if request.method in SAFE_METHODS:  # HEAD también: es lectura
            return _onboarding_orden_get(request, _ONBOARDING_OB)

        _exigir_codigo(request.user, "C-PRODUCCION-OB", "crear órdenes")  # EC-899
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        orden_bordado = OrdenBordadoService.save(serializer.validated_data, request.user)
        return Response(
            _respuesta_alta(orden_bordado, OrdenBordadoDetalle, OrdenBordadoSerializer, "bordado_config", OrdenBordadoService._tallas_bordado_qs),
            status=status.HTTP_201_CREATED,
        )

class _OrdenPadreTenantScopedMixin:
    """``get_queryset`` multi-tenant a través de la FK a la orden padre.

    Los modelos satélite (Avances/Incidencias de Bordado y Reflejante) no
    tienen ``empresa``/``sucursal`` propios: el tenant sólo se alcanza
    atravesando ``orden_padre_field`` (``ob``/``orden_r``/``ocm``). Mismo criterio
    que ``OrdenBordadoViewSet.get_queryset()``, pero sobre la orden padre: siempre
    la empresa activa (``user.empresa``), superusuario incluido (EC-880). Una sola
    definición para los cinco ViewSets; cada uno declara su ``orden_padre_field``.
    """

    #: Nombre de la FK a la orden padre en el modelo satélite.
    orden_padre_field = None

    def get_queryset(self):
        user = self.request.user
        qs = self.queryset.model.objects.filter(activo=True)

        empresa = getattr(user, "empresa", None)
        if not empresa:
            return qs.none()
        qs = qs.filter(**{f"{self.orden_padre_field}__empresa": empresa})
        if getattr(user, "is_superuser", False) or getattr(user, "is_admin_empresa", False):
            return qs
        # Mismo conjunto que ``sucursales_permitidas()``, como subconsulta en la
        # misma consulta: sin el viaje aparte por petición (EC-1025).
        return qs.filter(sucursales_permitidas_q(user, campo=f"{self.orden_padre_field}__sucursal_id"))


def _estatus_por_avance(orden, avance_model, fk, campo, estatus_field, parcial, completo, intocables):
    """Ajusta el estatus de la orden (ya bloqueada) a sus avances activos.

    - realizado ≥ programado (> 0) → ``completo`` (sella ``fecha_fin`` si falta);
    - 0 < realizado < programado → ``parcial`` (si venía de ``completo``, limpia
      ``fecha_fin``, igual que reabrir desde el PATCH de la orden, #777);
    - sin avances: si estaba ``completo`` regresa a ``parcial``; si no, no se toca.
    Orden inactiva o en ``intocables`` (Detenida/Cancelada): no se toca.
    2 consultas (dos ``aggregate``) + el ``UPDATE`` cuando cambia.
    """
    actual = getattr(orden, estatus_field)
    if not orden.activo or actual in intocables:
        return
    programada = float(orden.detalles.aggregate(t=Sum("cantidad"))["t"] or 0)
    realizada = float(
        avance_model.objects.filter(**{fk: orden}, activo=True).aggregate(t=Sum(campo))["t"] or 0
    )
    if programada > 0 and realizada >= programada - EPS_CANTIDAD:
        nuevo = completo
    elif realizada > 0 or actual == completo:
        nuevo = parcial
    else:
        return
    if nuevo == actual:
        return
    campos = [estatus_field]
    setattr(orden, estatus_field, nuevo)
    if nuevo == completo and not orden.fecha_fin:
        orden.fecha_fin = timezone.now()
        campos.append("fecha_fin")
    elif actual == completo and orden.fecha_fin:
        orden.fecha_fin = None
        campos.append("fecha_fin")
    orden.save(update_fields=campos)


class BordadoAvancesViewSet(_EscrituraConCodigoMixin, _OrdenPadreTenantScopedMixin, viewsets.ModelViewSet):
    queryset = BordadoAvances.objects.filter(activo=True)
    serializer_class = BordadoAvancesSerializer
    permission_classes = [IsAuthenticated, LecturaPorCodigo]
    codigos_lectura = _lectura(CODIGOS_PRODUCCION_OB)
    permiso_editar = "E-PRODUCCION-OB"
    permiso_borrar = "D-PRODUCCION-OB"
    orden_padre_field = "ob"
    filterset_fields = ["ob"]

    def get_queryset(self):
        # Los ``*_display`` leen detalle (producto/talla/color) y talla del
        # pedido por renglón. Prefetch, no join: la consulta base (sin orden
        # explícito) queda idéntica.
        return super().get_queryset().prefetch_related(
            "orden_bordado_detalle__producto", "orden_bordado_detalle__talla",
            "orden_bordado_detalle__color", "pedido_detalle_talla__talla",
        )

    @staticmethod
    def _puntadas_total(por_pieza, cantidad):
        # puntadas_total = puntadas_por_pieza × cantidad_bordada
        return int(round(float(por_pieza or 0) * float(cantidad or 0)))

    def _ajustar_estatus(self, ob_id):
        E = OrdenesBordado.EstatusBordado
        orden = OrdenesBordado.objects.select_for_update().get(pk=ob_id)
        _estatus_por_avance(
            orden, BordadoAvances, "ob", "cantidad_bordada", "estatus_bordado",
            E.BORDANDO, E.FINALIZADO, (E.DETENIDO, E.CANCELADO_LEGACY),
        )

    def perform_create(self, serializer):
        _exigir_codigo(self.request.user, "E-PRODUCCION-OB", "capturar avances")  # EC-899
        v = serializer.validated_data
        with transaction.atomic():
            # Bloquea la orden antes de sumar: dos capturas simultáneas no
            # calculan el estatus sobre la misma foto.
            OrdenesBordado.objects.select_for_update().filter(pk=v["ob"].pk).first()
            avance = serializer.save(
                usuario=self.request.user,
                puntadas_total=self._puntadas_total(
                    v.get("puntadas_por_pieza"), v.get("cantidad_bordada")
                ),
            )
            self._ajustar_estatus(avance.ob_id)

    def perform_update(self, serializer):
        with transaction.atomic():
            OrdenesBordado.objects.select_for_update().filter(pk=serializer.instance.ob_id).first()
            self._perform_update(serializer)
            self._ajustar_estatus(serializer.instance.ob_id)

    def _perform_update(self, serializer):
        inst, v = serializer.instance, serializer.validated_data
        # Un PATCH que no toca piezas ni puntadas no recalcula, y un avance
        # legacy (puntadas_por_pieza=0, total capturado a mano) conserva su total.
        if "puntadas_por_pieza" not in v and "cantidad_bordada" not in v:
            return serializer.save()
        if not inst.puntadas_por_pieza and not v.get("puntadas_por_pieza"):
            return serializer.save()
        serializer.save(
            puntadas_total=self._puntadas_total(
                v.get("puntadas_por_pieza", inst.puntadas_por_pieza),
                v.get("cantidad_bordada", inst.cantidad_bordada),
            )
        )

    def perform_destroy(self, instance):
        with transaction.atomic():
            ob = OrdenesBordado.objects.select_for_update().filter(pk=instance.ob_id).first()
            from produccion.services.cancelacion_service import auditar_baja
            auditar_baja(self.request, instance._meta.db_table, ob.empresa_id, instance.pk,
                         {"ob_id": instance.ob_id, "cantidad_bordada": str(instance.cantidad_bordada)})
            instance.soft_delete()
            self._ajustar_estatus(instance.ob_id)

class BordadoIncidenciasViewSet(_EscrituraConCodigoMixin, _OrdenPadreTenantScopedMixin, viewsets.ModelViewSet):
    queryset = BordadoIncidencias.objects.filter(activo=True)
    serializer_class = BordadoIncidenciasSerializer
    permission_classes = [IsAuthenticated, LecturaPorCodigo]
    codigos_lectura = _lectura(CODIGOS_PRODUCCION_OB)
    permiso_editar = "E-PRODUCCION-OB"
    permiso_borrar = "D-PRODUCCION-OB"
    orden_padre_field = "ob"

    def perform_create(self, serializer):
        _exigir_codigo(self.request.user, self.permiso_editar, "capturar incidencias")  # EC-899
        super().perform_create(serializer)

    def perform_destroy(self, instance):
        instance.soft_delete()

class _OrdenServicioEditableMixin:
    """PATCH/DELETE de reflejante y corte de manga con ``permiso_editar`` /
    ``permiso_borrar`` de la sección (EC-899), y el PATCH con la orden bloqueada
    para que no pise una cancelación concurrente (#778)."""

    permiso_editar = None
    permiso_borrar = None

    def partial_update(self, request, *args, **kwargs):
        _exigir_codigo(request.user, self.permiso_editar, "editar")
        with transaction.atomic():
            list(self.get_queryset().model.objects.select_for_update().filter(pk=kwargs["pk"]).values_list("pk"))
            return super().partial_update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        _exigir_codigo(request.user, self.permiso_borrar, "borrar")
        return super().destroy(request, *args, **kwargs)


@extend_schema_view(
    list=extend_schema(parameters=_params_listado_orden_servicio("estatus_reflejante", ligero=True, folio="folio_reflejante", cobertura=True, operador=True)),
    resumen=extend_schema(
        parameters=_params_listado_orden_servicio("estatus_reflejante", con_estatus=False, cobertura=True),
        responses={200: OpenApiTypes.OBJECT},
    ),
)
class OrdenReflejanteViewSet(
    _ListadoOrdenServicioMixin,
    ListadoPaginableMixin,
    _OrdenServicioEditableMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.DestroyModelMixin,
    mixins.UpdateModelMixin,
    mixins.CreateModelMixin, GenericViewSet
    ):
    queryset = OrdenesReflejante.objects.all()
    http_method_names = ['get', 'post', 'patch', 'delete']
    serializer_class = OrdenReflejanteSerializer
    permission_classes = [IsAuthenticated, LecturaPorCodigo]
    # ``onboarding`` pide ``R-PRODUCCION-OR`` sólo en su GET (``_onboarding_orden_get``):
    # declararlo aquí lo exigía también a la POST de alta, que pide sólo ``C-`` (EC-1097).
    codigos_lectura = _lectura(CODIGOS_PRODUCCION_OR, "onboarding_pedidos", "resumen")
    acciones_sin_codigo = ("onboarding",)
    permiso_editar = "E-PRODUCCION-OR"
    permiso_borrar = "D-PRODUCCION-OR"
    campo_estatus = "estatus_reflejante"
    campo_folio = "folio_reflejante"
    modelo_detalle = OrdenReflejanteDetalle
    fk_detalle = "orden_r"
    cobertura_sql = staticmethod(OrdenReflejanteService.cobertura_completa_sql)
    ordena_operador = True

    def get_queryset(self):
        """Aislamiento multi-tenant: empresa + sucursal.

        El predicado vive en ``produccion.scope`` (base + visibles), compartido
        con el buscador global. Mismo criterio que ``OrdenBordadoViewSet``/
        ``PickingViewSet``.

        El ``select_related``/``prefetch_related`` corta el N+1 del serializer:
        cada orden resolvía ``empresa``/``sucursal`` (``*_nombre``), ``pedido``
        (``pedido_folio``) y ``usuario_asignado`` (``usuario_nombre``) en
        consultas sueltas, y cada renglón de ``detalles`` resolvía
        ``producto``/``talla``/``color`` en otras más. Contra el pooler de
        Supabase cada ida y vuelta cuesta ~85 ms, así que el costo del endpoint
        lo dominaba el **número** de queries, no su peso: 8 queries para 1 sola
        orden. Con esto el list queda en 2 queries constantes, sin importar
        cuántas órdenes o renglones traiga.

        ``resumen/`` y la fila ligera: ver ``OrdenBordadoViewSet.get_queryset``.
        """
        if self.action == "resumen":
            return ordenes_reflejante_visibles(ordenes_reflejante_base(), self.request.user)
        ligero = self._es_listado_ligero()
        qs = ordenes_reflejante_base().select_related(
            "empresa", "sucursal", "pedido", "usuario_asignado", "cancelado_por",
        )
        if not ligero:
            qs = qs.prefetch_related(
                Prefetch(
                    "detalles",
                    # Orden estable local al Prefetch; ver el equivalente en
                    # ``OrdenBordadoViewSet``.
                    queryset=OrdenReflejanteDetalle.objects.select_related(
                        "producto", "talla", "color", "pedido_detalle"
                    ).order_by("pedido_detalle_id", "id"),
                )
            )
        # Listado más reciente primero; ``-id`` como desempate estable.
        qs = qs.order_by("-fecha_inicio", "-id")
        if self.action == "list":
            qs = self._filtrar_cobertura(self._filtrar_listado(qs))
            if ligero:
                qs = qs.annotate(**self._anotaciones_ligeras())
            qs = qs.annotate(av_cantidad=_suma_avances(ReflejanteAvances, "orden_r", "cantidad_aplicada"))
        if self.action == "retrieve":
            # ``pedido_vinculado.cliente`` (EC-880): respaldo al cliente vivo
            # cuando la foto del pedido está vacía, en el mismo JOIN.
            qs = qs.select_related("pedido__cliente")
        return ordenes_reflejante_visibles(qs, self.request.user)

    def get_serializer_class(self):
        # Ver ``OrdenBordadoViewSet.get_serializer_class``.
        if self.action == "list":
            return OrdenReflejanteListaLigeraSerializer if self._es_listado_ligero() else OrdenReflejanteListSerializer
        if self.action == "retrieve":
            return OrdenReflejanteRetrieveSerializer
        if self.action == "partial_update":
            return OrdenReflejanteEditarSerializer
        return OrdenReflejanteSerializer

    def _serializar_pagina(self, ordenes):
        """Serializa un conjunto de órdenes con la cobertura ya resuelta.

        Lo cubierto sale de los ``detalles`` prefetcheados; sólo lo contratado
        cuesta 1 query agrupada. Ver ``OrdenBordadoViewSet._serializar_pagina``.
        """
        ordenes = list(ordenes)
        cubierto = {o.pk: self._cubierto(o) for o in ordenes}
        return self.get_serializer(
            ordenes,
            many=True,
            context={
                **self.get_serializer_context(),
                "cobertura": OrdenReflejanteService.cobertura_por_orden(ordenes, cubierto_override=cubierto),
            },
        )

    def list(self, request, *args, **kwargs):
        """Listado con la cobertura de cada orden sobre su pedido.

        Réplica de ``ListModelMixin.list`` —incluida la paginación, que sin
        ``paginate_queryset`` este endpoint ignoraría en silencio si algún día
        se configurara un ``DEFAULT_PAGINATION_CLASS``, devolviendo el arreglo
        completo mientras el resto de los listados sí pagina—. Lo único que
        añade es el contexto de cobertura. Mismo patrón que
        ``OrdenBordadoViewSet.list``.
        """
        queryset = self.filter_queryset(self.get_queryset())

        page = self.paginate_queryset(queryset)
        if page is not None:
            return self.get_paginated_response(self._serializar_pagina(page).data)

        return Response(self._serializar_pagina(list(queryset)).data)

    def retrieve(self, request, *args, **kwargs):
        """Detalle con el contexto de parcialidad del pedido.

        Resuelve una sola vez —para todos los renglones— lo contratado, lo ya
        asignado por las ORs activas y las órdenes hermanas. La cobertura
        (``cantidad_cubierta``/``cantidad_contratada``/``cobertura_completa``)
        también viaja aquí: el serializer del detalle hereda del de listado, así
        que el diálogo puede enunciar "cubre 7 de 40" sin leer además la fila
        del listado.
        """
        orden = self.get_object()

        # ``reflejante_config`` de TODAS las tallas del pedido, en UNA query,
        # con la misma clave que usa el renglón. Sin esto,
        # ``OrdenReflejanteDetalleSerializer._get_pedido_detalle_talla``
        # consultaba ``PedidoDetalleTalla`` una vez por renglón (su caché no
        # puede acertar: la clave es única por renglón). Mismo arreglo que en
        # ``OrdenBordadoViewSet.retrieve``. Sin filtro por
        # ``lleva_reflejante``/``cantidad``: la query por fila tampoco lo tenía,
        # y un renglón cuyo pedido cambió después seguiría resolviendo su config.
        # La misma query trae el ``sku`` de cada talla (``detalles[].sku``) y
        # las tallas de la parcialidad.
        pdt_config_map, sku_por_linea, tallas_ot = leer_mapa_pdt(
            orden.pedido_id, "reflejante_config", OrdenReflejanteService._tallas_reflejante_qs(orden.pedido_id),
        )
        por_linea, por_detalle, hermanas, aproximado = (
            OrdenReflejanteService.partialidad_de_orden(orden, tallas=tallas_ot)
        )
        avances = _avances_de_piezas(ReflejanteAvances, "orden_r", orden, "cantidad_aplicada")

        # Numerador y denominador de la cobertura, ya en memoria: los renglones
        # de la OR vienen del prefetch de ``detalles`` (``.all()`` lee su caché)
        # y lo contratado por el pedido es la suma de ``por_detalle``, que
        # ``partialidad_de_orden`` armó con el MISMO predicado que
        # ``contratado_por_pedido`` (``lleva_reflejante=True, cantidad__gt=0``, sin muestras
        # sin SKU: ``excluir_muestras_sin_sku``).
        # Pasarlos evita repetir esas dos agregaciones; el listado, que no los
        # tiene, sigue consultándolas.
        cubierto = sum(float(d.cantidad or 0) for d in orden.detalles.all())
        contratado = sum(v[0] for v in por_detalle.values())

        serializer = self.get_serializer(
            orden,
            context={
                **self.get_serializer_context(),
                "cobertura": OrdenReflejanteService.cobertura_por_orden(
                    [orden],
                    cubierto_override={orden.pk: cubierto},
                    contratado_override={orden.pedido_id: contratado},
                ),
                "partialidad_por_linea": por_linea,
                "partialidad_por_detalle": por_detalle,
                "hermanas": hermanas,
                "reparto_aproximado": aproximado,
                "pdt_reflejante_config_map": pdt_config_map,
                "sku_por_linea": sku_por_linea,
                "avances": avances,
            },
        )
        return Response(serializer.data)

    def create(self, request):
        _exigir_codigo(request.user, "C-PRODUCCION-OR", "crear órdenes")  # EC-899
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        orden_reflejante = OrdenReflejanteService.save(serializer.validated_data, request.user)
        return Response(
            _respuesta_alta(orden_reflejante, OrdenReflejanteDetalle, OrdenReflejanteSerializer, "reflejante_config", OrdenReflejanteService._tallas_reflejante_qs),
            status=status.HTTP_201_CREATED,  # #1875: como el POST de onboarding/
        )

    def perform_destroy(self, instance):
        from produccion.services.cancelacion_service import auditar_baja
        auditar_baja(self.request, instance._meta.db_table, instance.empresa_id, instance.pk,
                     {"folio": instance.folio_reflejante, "activo": True})
        instance.soft_delete()

    @action(detail=True, methods=["post"], url_path="cancelar")
    def cancelar(self, request, pk=None):
        """Cancela la orden con ``motivo`` (obligatorio). Permiso de borrado de la
        sección. No se cancela terminada ni con salida a maquila enviada. Deja
        ``motivo_cancelacion``/``fecha_cancelacion``/``cancelado_por`` y auditoría."""
        from produccion.services.cancelacion_service import cancelar_orden_servicio, motivo_de
        orden = self.get_object()  # otra empresa: 404
        motivo = motivo_de(request.data)
        orden = cancelar_orden_servicio("reflejante", orden, request.user, motivo, request)
        return Response({
            "id": orden.pk, "folio": orden.folio_reflejante,
            "estatus": orden.estatus_reflejante,
            "motivo_cancelacion": orden.motivo_cancelacion, "fecha_cancelacion": orden.fecha_cancelacion,
            "cancelado_por": orden.cancelado_por_id,
            "cancelado_por_nombre": nombre_cancelado_por(orden),
        })

    @extend_schema(
        summary="Pedidos del onboarding, para el selector (paginado)",
        description=(
            "Los pedidos de la lista `pedidos` de `onboarding/` (mismo alcance, elegibilidad, "
            "permisos y orden), sin `detalles` y con búsqueda en servidor (EC-1096). "
            "Mismo contrato que los `selector/`: `q`, `limit`/`offset` e `ids`."
        ),
        parameters=[*pedidos_onboarding.selector_pedidos.PARAMETROS_OPENAPI],
        responses=pedidos_onboarding.PaginaPedidosOrdenSerializer,
        filters=False,
    )
    @action(detail=False, methods=["get"], url_path="onboarding/pedidos", url_name="onboarding-pedidos")
    def onboarding_pedidos(self, request):
        user = request.user
        empresa = getattr(user, "empresa", None)
        return pedidos_onboarding.responder(
            request, pedidos_onboarding.REFLEJANTE, empresa, _sucursales_onboarding(user) if empresa else None,
        )

    @_onboarding_orden_schema("folio_or_sugerido")
    @action(detail=False, methods=["get", "post"], url_path="onboarding", url_name="onboarding")
    def onboarding(self, request):
        """Onboarding para OrdenReflejante (patrón WMS picking/packing/despacho).

        GET → catálogos de pedidos con prendas que requieren reflejante,
        operadores de la empresa, preview del folio siguiente y detalle
        por pedido con líneas elegibles (producto/talla/color y cantidad
        del pedido + ubicaciones/foto de reflejante_config). El selector
        de cantidades en Next.js usa este detalle para armar el POST.

        POST → mismo save que create() (comparte serializer y service).
        Body opcional `detalles_override[]` permite seleccionar líneas
        y cantidades para OR parciales.
        """
        if request.method in SAFE_METHODS:  # HEAD también: es lectura
            return _onboarding_orden_get(request, _ONBOARDING_OR)

        _exigir_codigo(request.user, "C-PRODUCCION-OR", "crear órdenes")  # EC-899
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        orden_reflejante = OrdenReflejanteService.save(serializer.validated_data, request.user)
        return Response(
            _respuesta_alta(orden_reflejante, OrdenReflejanteDetalle, OrdenReflejanteSerializer, "reflejante_config", OrdenReflejanteService._tallas_reflejante_qs),
            status=status.HTTP_201_CREATED,
        )

def _avances_de_piezas(modelo, fk, orden, campo_cantidad):
    """Avances activos de la orden, del más reciente al más antiguo, en UNA
    query (con el usuario). ``cantidad`` queda normalizada en cada objeto
    (reflejante la guarda como ``cantidad_aplicada``)."""
    avances = list(
        modelo.objects.filter(**{fk: orden}, activo=True)
        .select_related("usuario")
        .order_by("-fecha", "-id")
    )
    for a in avances:
        a.cantidad = getattr(a, campo_cantidad)
    return avances


class _AvancePiezasViewSetMixin:
    """Alta/baja de avances de piezas (reflejante, corte de manga).

    - Escritura con el código de la sección (``permiso_editar``/``permiso_borrar``, EC-899).
    - La orden se bloquea (``select_for_update``) y debe seguir abierta.
    - Σ avances activos + nuevo ≤ piezas programadas (Σ renglones de la orden).
    - El usuario sale de la sesión.
    """

    http_method_names = ["get", "post", "delete"]
    orden_model = None
    orden_padre_field = None
    campo_cantidad = None
    estatus_field = None
    # Sin avances nuevos ni bajas. Completado ya no cierra: el estatus lo mueven
    # los propios avances y una baja debe poder regresarla a parcial.
    estatus_cerrados = ()
    # (parcial, completo, intocables) para ``_estatus_por_avance``.
    estatus_parcial = None
    estatus_completo = None
    estatus_intocables = ()

    def _ajustar_estatus(self, orden):
        _estatus_por_avance(
            orden, self.queryset.model, self.orden_padre_field, self.campo_cantidad,
            self.estatus_field, self.estatus_parcial, self.estatus_completo, self.estatus_intocables,
        )

    def _orden_bloqueada(self, orden_id):
        return self.orden_model.objects.select_for_update().get(pk=orden_id)

    def _exigir_abierta(self, orden):
        if not orden.activo or getattr(orden, self.estatus_field) in self.estatus_cerrados:
            raise ValidationError({self.orden_padre_field: "La orden está cerrada; no admite avances."})

    def perform_create(self, serializer):
        _exigir_codigo(self.request.user, self.permiso_editar, "capturar avances")  # EC-899
        v = serializer.validated_data
        with transaction.atomic():
            orden = self._orden_bloqueada(v[self.orden_padre_field].pk)
            self._exigir_abierta(orden)
            programada = float(
                orden.detalles.aggregate(t=Sum("cantidad"))["t"] or 0
            )
            realizada = float(
                self.queryset.model.objects
                .filter(**{self.orden_padre_field: orden}, activo=True)
                .aggregate(t=Sum(self.campo_cantidad))["t"] or 0
            )
            nueva = float(v[self.campo_cantidad])
            if realizada + nueva > programada + EPS_CANTIDAD:
                disponible = max(programada - realizada, 0)
                raise ValidationError({
                    "cantidad": (
                        f"El avance excede las piezas programadas: {realizada:g} de "
                        f"{programada:g} ya registradas; quedan {disponible:g}."
                    )
                })
            serializer.save(usuario=self.request.user)
            self._ajustar_estatus(orden)

    def perform_destroy(self, instance):
        _exigir_codigo(self.request.user, self.permiso_borrar, "borrar avances")  # EC-899
        with transaction.atomic():
            orden = self._orden_bloqueada(getattr(instance, f"{self.orden_padre_field}_id"))
            self._exigir_abierta(orden)
            from produccion.services.cancelacion_service import auditar_baja
            auditar_baja(self.request, instance._meta.db_table, orden.empresa_id, instance.pk,
                         {f"{self.orden_padre_field}_id": orden.pk,
                          self.campo_cantidad: str(getattr(instance, self.campo_cantidad))})
            instance.soft_delete()
            self._ajustar_estatus(orden)


class ReflejanteAvancesViewSet(_AvancePiezasViewSetMixin, _OrdenPadreTenantScopedMixin, viewsets.ModelViewSet):
    queryset = ReflejanteAvances.objects.filter(activo=True)
    serializer_class = ReflejanteAvancesSerializer
    permission_classes = [IsAuthenticated, LecturaPorCodigo]
    codigos_lectura = _lectura(CODIGOS_PRODUCCION_OR)
    permiso_editar = "E-PRODUCCION-OR"
    permiso_borrar = "D-PRODUCCION-OR"
    orden_padre_field = "orden_r"
    filterset_fields = ["orden_r"]
    orden_model = OrdenesReflejante
    campo_cantidad = "cantidad_aplicada"
    estatus_field = "estatus_reflejante"
    estatus_cerrados = (OrdenesReflejante.EstatusReflejante.CANCELADO,)
    estatus_parcial = OrdenesReflejante.EstatusReflejante.APLICANDO
    estatus_completo = OrdenesReflejante.EstatusReflejante.COMPLETADO
    estatus_intocables = (
        OrdenesReflejante.EstatusReflejante.DETENIDO,
        OrdenesReflejante.EstatusReflejante.CANCELADO,
    )

    def get_queryset(self):
        return super().get_queryset().select_related("usuario").order_by("-fecha", "-id")


class CorteMangaAvancesViewSet(_AvancePiezasViewSetMixin, _OrdenPadreTenantScopedMixin, viewsets.ModelViewSet):
    queryset = CorteMangaAvances.objects.filter(activo=True)
    serializer_class = CorteMangaAvancesSerializer
    permission_classes = [IsAuthenticated, LecturaPorCodigo]
    codigos_lectura = _lectura(CODIGOS_PRODUCCION_CM)
    permiso_editar = "E-PRODUCCION-CM"
    permiso_borrar = "D-PRODUCCION-CM"
    orden_padre_field = "ocm"
    filterset_fields = ["ocm"]
    orden_model = OrdenesCorteManga
    campo_cantidad = "cantidad"
    estatus_field = "estatus_corte"
    estatus_cerrados = (OrdenesCorteManga.EstatusCorte.CANCELADO,)
    estatus_parcial = OrdenesCorteManga.EstatusCorte.CORTANDO
    estatus_completo = OrdenesCorteManga.EstatusCorte.COMPLETADO
    estatus_intocables = (
        OrdenesCorteManga.EstatusCorte.DETENIDO,
        OrdenesCorteManga.EstatusCorte.CANCELADO,
    )

    def get_queryset(self):
        return super().get_queryset().select_related("usuario").order_by("-fecha", "-id")

class ReflejanteIncidenciasViewSet(_EscrituraConCodigoMixin, _OrdenPadreTenantScopedMixin, viewsets.ModelViewSet):
    queryset = ReflejanteIncidencias.objects.filter(activo=True)
    serializer_class = ReflejanteIncidenciasSerializer
    permission_classes = [IsAuthenticated, LecturaPorCodigo]
    codigos_lectura = _lectura(CODIGOS_PRODUCCION_OR)
    permiso_editar = "E-PRODUCCION-OR"
    permiso_borrar = "D-PRODUCCION-OR"
    orden_padre_field = "orden_r"

    def perform_create(self, serializer):
        _exigir_codigo(self.request.user, self.permiso_editar, "capturar incidencias")  # EC-899
        super().perform_create(serializer)

    def perform_destroy(self, instance):
        instance.soft_delete()

@extend_schema_view(
    list=extend_schema(parameters=_params_listado_orden_servicio("estatus_corte", ligero=True, folio="folio_ocm", operador=True)),
    resumen=extend_schema(
        parameters=_params_listado_orden_servicio("estatus_corte", con_estatus=False),
        responses={200: OpenApiTypes.OBJECT},
    ),
)
class OrdenesCorteMangaViewSet(
    _ListadoOrdenServicioMixin,
    ListadoPaginableMixin,
    _OrdenServicioEditableMixin,
    mixins.RetrieveModelMixin,
    mixins.ListModelMixin,
    mixins.CreateModelMixin,
    mixins.DestroyModelMixin,
    mixins.UpdateModelMixin,
    GenericViewSet
    ):
    queryset = OrdenesCorteManga.objects.all()
    http_method_names = ['get', 'post', 'patch', 'delete']
    serializer_class = OrdenesCorteMangaSerializer
    permission_classes = [IsAuthenticated, LecturaPorCodigo]
    # ``onboarding`` pide ``R-PRODUCCION-CM`` sólo en su GET (``_onboarding_orden_get``):
    # declararlo aquí lo exigía también a la POST de alta, que pide sólo ``C-`` (EC-1097).
    codigos_lectura = _lectura(CODIGOS_PRODUCCION_CM, "onboarding_pedidos", "resumen")
    acciones_sin_codigo = ("onboarding",)
    permiso_editar = "E-PRODUCCION-CM"
    permiso_borrar = "D-PRODUCCION-CM"
    campo_estatus = "estatus_corte"
    campo_folio = "folio_ocm"
    modelo_detalle = OrdenCorteMangaDetalle
    fk_detalle = "ocm"
    ordena_operador = True

    def get_queryset(self):
        """Aislamiento multi-tenant: empresa + sucursal.

        El predicado vive en ``produccion.scope`` (base + visibles), compartido
        con el buscador global. Mismo criterio que ``OrdenBordadoViewSet``/
        ``OrdenReflejanteViewSet``.

        ``select_related``/``prefetch_related`` cortan el N+1: el serializer
        resuelve ``pedido`` (``pedido_folio``), ``usuario_asignado``
        (``usuario_nombre``) y ``empresa``/``sucursal``
        (``empresa_nombre``/``sucursal_nombre``) por orden, y por renglón de
        ``detalles``, ``producto``/``talla``/``color``.
        ``OrdenCorteMangaDetalle.configuracion`` es un ``JSONField`` plano (no
        una FK), así que no necesita ``select_related``.

        ``resumen/`` y la fila ligera: ver ``OrdenBordadoViewSet.get_queryset``.
        """
        if self.action == "resumen":
            return ordenes_corte_manga_visibles(ordenes_corte_manga_base(), self.request.user)
        ligero = self._es_listado_ligero()
        qs = ordenes_corte_manga_base().select_related(
            "pedido", "usuario_asignado", "empresa", "sucursal", "cancelado_por",
        )
        if not ligero:
            qs = qs.prefetch_related(
                Prefetch(
                    "detalles",
                    # Orden estable local al Prefetch; ver el equivalente en
                    # ``OrdenBordadoViewSet``.
                    queryset=OrdenCorteMangaDetalle.objects.select_related(
                        "producto", "talla", "color", "pedido_detalle"
                    ).order_by("pedido_detalle_id", "id"),
                )
            )
        # Listado más reciente primero; ``-id`` como desempate estable.
        qs = qs.order_by("-fecha_inicio", "-id")
        if self.action == "list":
            qs = self._filtrar_cobertura(self._filtrar_listado(qs))
            if ligero:
                qs = qs.annotate(**self._anotaciones_ligeras())
            qs = qs.annotate(av_cantidad=_suma_avances(CorteMangaAvances, "ocm", "cantidad"))
        if self.action == "retrieve":
            # ``pedido_vinculado.cliente`` (EC-880): respaldo al cliente vivo
            # cuando la foto del pedido está vacía, en el mismo JOIN.
            qs = qs.select_related("pedido__cliente")
        return ordenes_corte_manga_visibles(qs, self.request.user)

    def get_serializer_class(self):
        # Ver ``OrdenBordadoViewSet.get_serializer_class``.
        if self.action == "list":
            return OrdenesCorteMangaListaLigeraSerializer if self._es_listado_ligero() else OrdenesCorteMangaListSerializer
        if self.action == "retrieve":
            return OrdenesCorteMangaRetrieveSerializer
        if self.action == "partial_update":
            return OrdenesCorteMangaEditarSerializer
        return OrdenesCorteMangaSerializer

    def retrieve(self, request, *args, **kwargs):
        """``RetrieveModelMixin.retrieve`` + el mapa de configs del pedido.

        Réplica exacta del mixin —``get_object``, serializar, responder—; lo
        único que añade es ``pdt_corte_manga_config_map``. A diferencia de
        Bordado y Reflejante, este módulo NO tiene cobertura ni parcialidad
        (``OrdenCorteMangaService`` no las declara), así que no hay nada más que
        inyectar y este override existe sólo por el mapa.

        Sin él, ``OrdenCorteMangaDetalleSerializer._get_pedido_detalle_talla``
        consultaba ``PedidoDetalleTalla`` una vez por renglón para leer
        ``corte_manga_config`` (su caché no puede acertar: la clave es única por
        renglón), y como aquí no hay nada más alrededor, ese N+1 era el 91% del
        endpoint. Se lee en vivo del pedido y SIN filtro por
        ``lleva_corte_manga``/``cantidad``, igual que hacía la query por fila.
        """
        orden = self.get_object()
        # La misma query trae el ``sku`` de cada talla (``detalles[].sku``) y
        # las tallas de la parcialidad.
        pdt_config_map, sku_por_linea, tallas_ot = leer_mapa_pdt(
            orden.pedido_id, "corte_manga_config", OrdenCorteMangaService._tallas_corte_manga_qs(orden.pedido_id),
        )
        por_linea, por_detalle, hermanas, aproximado = (
            OrdenCorteMangaService.partialidad_de_orden(orden, tallas=tallas_ot)
        )
        avances = _avances_de_piezas(CorteMangaAvances, "ocm", orden, "cantidad")

        # Cobertura con los totales ya en memoria, como en reflejante.
        cubierto = sum(float(d.cantidad or 0) for d in orden.detalles.all())
        contratado = sum(v[0] for v in por_detalle.values())

        serializer = self.get_serializer(
            orden,
            context={
                **self.get_serializer_context(),
                "pdt_corte_manga_config_map": pdt_config_map,
                "sku_por_linea": sku_por_linea,
                "cobertura": OrdenCorteMangaService.cobertura_por_orden(
                    [orden],
                    cubierto_override={orden.pk: cubierto},
                    contratado_override={orden.pedido_id: contratado},
                ),
                "partialidad_por_linea": por_linea,
                "partialidad_por_detalle": por_detalle,
                "hermanas": hermanas,
                "reparto_aproximado": aproximado,
                "avances": avances,
            },
        )
        return Response(serializer.data)

    def create(self, request):
        _exigir_codigo(request.user, "C-PRODUCCION-CM", "crear órdenes")  # EC-899
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        orden_corte_manga = OrdenCorteMangaService.save(serializer.validated_data, request.user)
        return Response(
            _respuesta_alta(orden_corte_manga, OrdenCorteMangaDetalle, OrdenesCorteMangaSerializer, "corte_manga_config", OrdenCorteMangaService._tallas_corte_manga_qs),
            status=status.HTTP_201_CREATED,  # #1875: como el POST de onboarding/
        )

    def perform_destroy(self, instance):
        from produccion.services.cancelacion_service import auditar_baja
        auditar_baja(self.request, instance._meta.db_table, instance.empresa_id, instance.pk,
                     {"folio": instance.folio_ocm, "activo": True})
        instance.soft_delete()

    @action(detail=True, methods=["post"], url_path="cancelar")
    def cancelar(self, request, pk=None):
        """Cancela la orden con ``motivo`` (obligatorio). Permiso de borrado de la
        sección. No se cancela terminada ni con salida a maquila enviada. Deja
        ``motivo_cancelacion``/``fecha_cancelacion``/``cancelado_por`` y auditoría."""
        from produccion.services.cancelacion_service import cancelar_orden_servicio, motivo_de
        orden = self.get_object()  # otra empresa: 404
        motivo = motivo_de(request.data)
        orden = cancelar_orden_servicio("corte_manga", orden, request.user, motivo, request)
        return Response({
            "id": orden.pk, "folio": orden.folio_ocm,
            "estatus": orden.estatus_corte,
            "motivo_cancelacion": orden.motivo_cancelacion, "fecha_cancelacion": orden.fecha_cancelacion,
            "cancelado_por": orden.cancelado_por_id,
            "cancelado_por_nombre": nombre_cancelado_por(orden),
        })

    @extend_schema(
        summary="Pedidos del onboarding, para el selector (paginado)",
        description=(
            "Los pedidos de la lista `pedidos` de `onboarding/` (mismo alcance, elegibilidad, "
            "permisos y orden), sin `detalles` y con búsqueda en servidor (EC-1096). "
            "Mismo contrato que los `selector/`: `q`, `limit`/`offset` e `ids`."
        ),
        parameters=[*pedidos_onboarding.selector_pedidos.PARAMETROS_OPENAPI],
        responses=pedidos_onboarding.PaginaPedidosOrdenSerializer,
        filters=False,
    )
    @action(detail=False, methods=["get"], url_path="onboarding/pedidos", url_name="onboarding-pedidos")
    def onboarding_pedidos(self, request):
        user = request.user
        empresa = getattr(user, "empresa", None)
        return pedidos_onboarding.responder(
            request, pedidos_onboarding.CORTE_MANGA, empresa, _sucursales_onboarding(user) if empresa else None,
        )

    @_onboarding_orden_schema("folio_ocm_sugerido")
    @action(detail=False, methods=["get", "post"], url_path="onboarding", url_name="onboarding")
    def onboarding(self, request):
        """Onboarding para OrdenesCorteManga (patrón WMS picking/packing/despacho).

        GET → catálogos de pedidos con prendas que requieren corte de manga,
        operadores de la empresa, preview del folio siguiente y detalle
        por pedido con líneas elegibles (producto/talla/color, cantidad
        del pedido y ubicaciones/foto de corte_manga_config). El selector
        de cantidades en Next.js usa este detalle para armar el POST.

        POST → mismo save que create() (comparte serializer y service).
        Body opcional `detalles_override[]` permite seleccionar líneas
        y cantidades para OCM parciales.
        """
        if request.method in SAFE_METHODS:  # HEAD también: es lectura
            return _onboarding_orden_get(request, _ONBOARDING_OCM)

        _exigir_codigo(request.user, "C-PRODUCCION-CM", "crear órdenes")  # EC-899
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        orden_corte_manga = OrdenCorteMangaService.save(serializer.validated_data, request.user)
        return Response(
            _respuesta_alta(orden_corte_manga, OrdenCorteMangaDetalle, OrdenesCorteMangaSerializer, "corte_manga_config", OrdenCorteMangaService._tallas_corte_manga_qs),
            status=status.HTTP_201_CREATED,
        )


def _detalles_especiales_qs():
    """``PedidoDetalle`` de muestra: los que traen ``producto_nombre_externo``.

    Unica definicion de "especial" para el listado y el detalle de
    ``PedidoEspecialViewSet``. Replica exactamente el ``bool(...)`` con el que
    ventas/utils/helpers.py deriva ``requiere_produccion``: null y ``""`` no
    cuentan, un nombre con solo espacios si.

    Se lee el nombre y no el flag guardado porque el flag se desincroniza:
    autorizar, aceptar-cambios y recomprar lo copian tal cual desde la
    cotizacion, y los PATCH genericos/admin no lo recalculan.
    """
    return detalles_de_muestra()


def _categorias_de_muestras(pedido):
    """``{nombre externo: {color_id: CategoriaProducto}}`` de las líneas de muestra de la
    cotización del pedido: la categoría la captura ventas ahí (el pedido no la tiene). Un query."""
    categorias = {}
    if not pedido.cotizacion_id:
        return categorias
    for cd in CotizacionDetalle.objects.filter(
        cotizacion_id=pedido.cotizacion_id, producto__isnull=True, categoria_producto__isnull=False,
    ).select_related("categoria_producto"):
        categorias.setdefault(cd.producto_nombre_externo, {})[cd.color_id] = cd.categoria_producto
    return categorias


def _categoria_de_linea(categorias, detalle):
    """La guardada en la línea; si no tiene (pedido anterior a #768), la de la
    línea de cotización con el mismo nombre: la del mismo color o sin color."""
    if detalle.categoria_producto_id:
        return detalle.categoria_producto
    por_color = categorias.get(detalle.producto_nombre_externo, {})
    return por_color.get(detalle.color_id) or por_color.get(None) or next(iter(por_color.values()), None)


def _insumos_por_talla(detalle, detalles_bom, tallas):
    """``{PedidoDetalleTalla.id: [renglones del BOM]}`` de las tallas que se dan de
    alta en ``variante-onboarding``. Cada renglón usa su ``cantidad_por_talla`` de
    esa talla si la trae (``0`` = el material no va en la talla) y si no
    ``cantidad``; sin ``cantidad_por_talla`` todas las tallas llevan lo mismo.

    ``400`` si un id no es talla de la línea (en el renglón del material, como los
    errores de DRF) o si una talla se quedaría sin materiales: sin insumos su SKU
    no entraría a la pre-orden y el alta incremental ya no la volvería a generar."""
    renglones = [
        ({k: v for k, v in d.items() if k != 'cantidad_por_talla'}, d.get('cantidad_por_talla') or {})
        for d in detalles_bom
    ]
    if any(por_talla for _, por_talla in renglones):
        # Todas las tallas de la línea, no solo las pendientes: un reintento
        # incremental puede reenviar las de las tallas que ya tienen SKU.
        de_la_linea = set(
            PedidoDetalleTalla.objects.filter(pedido_detalle=detalle).values_list('pk', flat=True)
        )
        errores = {}
        for i, (_, por_talla) in enumerate(renglones):
            ajenas = sorted(set(por_talla) - de_la_linea)
            if ajenas:
                errores[i] = {'cantidad_por_talla': [
                    f"No es talla de esta línea: {', '.join(str(t) for t in ajenas)}."
                ]}
        if errores:
            raise ValidationError({'materia_prima_detalle': errores_por_renglon(errores)})
    insumos = {}
    for dt in tallas:
        insumos[dt.pk] = [
            campos if dt.pk not in por_talla else {**campos, 'cantidad': por_talla[dt.pk]}
            for campos, por_talla in renglones
            if por_talla.get(dt.pk) != 0
        ]
    sin_materiales = [dt.talla.nombre for dt in tallas if not insumos[dt.pk]]
    if sin_materiales:
        raise ValidationError({'materia_prima_detalle': [
            f"La talla {nombre} se quedaría sin materiales: todos sus consumos están en 0."
            for nombre in sin_materiales
        ]})
    return insumos


@dataclass
class _ConsumoDeLinea:
    """Consumo por talla de una línea especial (``_consumo_de_linea``)."""
    detalle: object
    tallas: list  # ``PedidoDetalleTalla`` de la línea, por id
    variantes: dict  # talla_id -> ``VarianteProductoProduccion`` activa
    bom_de: dict  # variante_id -> bom_id vigente
    renglones: dict  # (variante_id, (componente_id, componente_variante_id)) -> [``BomDetalle``]
    materiales: dict  # (componente_id, componente_variante_id) -> su primer ``BomDetalle`` en la línea
    ops: dict  # variante_id -> {folio de OP}


def _linea_especial(pedido, pedido_detalle_id):
    detalle = _detalles_especiales_qs().filter(pedido=pedido, pk=pedido_detalle_id).first()
    if detalle is None:
        raise ValidationError({'pedido_detalle_id': ['No es una línea de producción especial de este pedido.']})
    return detalle


def _consumo_de_linea(pedido, detalle):
    """Lo que leen el GET y el PATCH de ``consumo-por-talla``, en 5 consultas sin
    importar cuántas tallas o materiales tenga la línea: sus tallas, sus SKU
    activos, el BOM vigente de cada SKU (el activo más reciente, el mismo que toma
    el alta de la OP), sus materiales y las OP no canceladas ni dadas de baja en
    las que ya está cada talla. La OP llega por el SKU de producción o por el BOM
    (la de un SKU de catálogo solo trae el BOM)."""
    tallas = list(
        PedidoDetalleTalla.objects.filter(pedido_detalle=detalle).select_related('talla').order_by('id')
    )
    variantes = {
        v.talla_id: v
        for v in variantes_produccion_activas().filter(pedido_detalle=detalle).only('id', 'sku', 'talla_id')
    }
    vids = [v.pk for v in variantes.values()]
    bom_de = {}
    for bom_id, vid in ListaMaterialBom.objects.filter(
        variante_produccion_id__in=vids, activo=True, empresa_id=pedido.empresa_id,
    ).values_list('bom_id', 'variante_produccion_id'):
        bom_de[vid] = max(bom_de.get(vid, 0), bom_id)
    variante_de_bom = {bom_id: vid for vid, bom_id in bom_de.items()}
    renglones, materiales = defaultdict(list), {}
    for d in (
        BomDetalle.objects.filter(bom_id__in=list(variante_de_bom), activo=True, componente__isnull=False)
        .select_related('componente', 'unidad', 'componente_variante__color').order_by('bom_detalle_id')
    ):
        # Material = componente + color (``componente_variante``): dos colores, dos filas.
        material = (d.componente_id, d.componente_variante_id)
        renglones[(variante_de_bom[d.bom_id], material)].append(d)
        materiales.setdefault(material, d)
    ops = defaultdict(set)
    for vid, vid_bom, folio in (
        OrdenProduccionDetalle.objects.filter(
            Q(variante_produccion_id__in=vids) | Q(bom__variante_produccion_id__in=vids),
            activo=True, op__activo=True,
        )
        .exclude(op__estatus_op=OrdenProduccion.EstatusOrdenProduccion.CANCELADO)
        .values_list('variante_produccion_id', 'bom__variante_produccion_id', 'op__folio_op')
    ):
        for v in {vid, vid_bom} & set(vids):
            ops[v].add(folio)
    return _ConsumoDeLinea(detalle, tallas, variantes, bom_de, renglones, materiales, ops)


def _matriz_consumo(estado):
    """Matriz material × talla (``ConsumoPorTallaSerializer``). ``cantidad_por_talla``
    trae todas las tallas con BOM: ``0`` si el material no va en esa talla. Las tallas,
    de chica a grande (#1828; la talla ya viene cargada: no consulta)."""
    con_bom = []
    tallas = []
    for dt in ordenar_tallas(estado.tallas):
        variante = estado.variantes.get(dt.talla_id)
        tiene_bom = variante is not None and variante.pk in estado.bom_de
        folios = sorted(estado.ops.get(variante.pk, ())) if variante else []
        if tiene_bom:
            con_bom.append((dt, variante))
        tallas.append({
            'id': dt.pk,
            'talla_nombre': dt.talla.nombre,
            'cantidad': dt.cantidad,
            'sku_produccion': (variante.sku or None) if variante else None,
            'op_folios': folios,
            'editable': tiene_bom and not folios,
        })
    materiales = []
    for material, primero in estado.materiales.items():
        por_talla, desperdicios = {}, set()
        for dt, variante in con_bom:
            renglones = estado.renglones.get((variante.pk, material), [])
            por_talla[dt.pk] = sum((r.cantidad for r in renglones), Decimal('0'))
            desperdicios.update(r.desperdicio for r in renglones)
        color = primero.componente_variante
        materiales.append({
            'componente': material[0],
            'componente_variante': material[1],
            'componente_variante_sku': color.sku if color else None,
            'componente_variante_color': color.color.nombre if color else None,
            'componente_nombre': primero.componente.nombre,
            'unidad': primero.unidad_id,
            'unidad_clave': primero.unidad.clave,
            'desperdicio': next(iter(desperdicios)) if len(desperdicios) == 1 else None,
            'cantidad_por_talla': por_talla,
        })
    return {'pedido_detalle_id': estado.detalle.pk, 'tallas': tallas, 'materia_prima_detalle': materiales}


def _plan_consumo_por_talla(estado, materiales):
    """``(borrar, actualizar, crear)`` de ``BomDetalle`` para el PATCH de
    ``consumo-por-talla``, o ``400`` con todos los errores.

    Solo cambia lo que difiere del BOM actual: un valor igual al actual no cuenta,
    aunque la talla ya esté en una OP. ``0`` quita el material de la talla; un
    material que la talla no tenía se agrega con la unidad, el desperdicio y lo
    obligatorio de su primer renglón en la línea. Una talla que ya está en una OP
    no cambia (la OP calcula con su BOM cada vez que se consulta), ni una talla
    que se quedaría sin materiales."""
    por_id = {dt.pk: dt for dt in estado.tallas}
    errores, borrar, actualizar, crear, tocadas = {}, [], [], [], {}
    for i, material in enumerate(materiales):
        # El material es el componente con su color (``componente_variante``, opcional).
        llave = (material['componente'], material.get('componente_variante'))
        primero = estado.materiales.get(llave)
        if primero is None:
            errores[i] = {'componente': [
                'El material no está en el BOM de esta línea; agrégalo desde el módulo de BOM.'
            ]}
            continue
        mensajes = []
        ajenas = sorted(t for t in material['cantidad_por_talla'] if t not in por_id)
        if ajenas:
            mensajes.append(f"No es talla de esta línea: {', '.join(str(t) for t in ajenas)}.")
        for talla_id, nueva in material['cantidad_por_talla'].items():
            dt = por_id.get(talla_id)
            if dt is None:
                continue
            talla = dt.talla.nombre
            variante = estado.variantes.get(dt.talla_id)
            if variante is None:
                mensajes.append(f"Talla {talla}: todavía no tiene SKU; dala de alta primero.")
                continue
            bom_id = estado.bom_de.get(variante.pk)
            if bom_id is None:
                mensajes.append(f"Talla {talla}: su SKU no tiene BOM activo.")
                continue
            actuales = estado.renglones.get((variante.pk, llave), [])
            if sum((r.cantidad for r in actuales), Decimal('0')) == nueva:
                continue
            folios = sorted(estado.ops.get(variante.pk, ()))
            if folios:
                en = 'la OP' if len(folios) == 1 else 'las OP'
                mensajes.append(f"Talla {talla}: ya está en {en} {', '.join(folios)}; su consumo ya no se puede cambiar.")
                continue
            if len(actuales) > 1:
                mensajes.append(
                    f"Talla {talla}: el material está {len(actuales)} veces en su BOM; corrígelo en el módulo de BOM."
                )
                continue
            tocadas[variante.pk] = talla
            if not actuales:
                crear.append(BomDetalle(
                    bom_id=bom_id, variante_produccion_id=variante.pk, componente_id=llave[0],
                    componente_variante_id=llave[1],
                    cantidad=nueva, unidad_id=primero.unidad_id, desperdicio=primero.desperdicio,
                    obligatorio=primero.obligatorio,
                ))
            elif nueva == 0:
                borrar.append((variante.pk, actuales[0]))
            else:
                actuales[0].cantidad = nueva
                actualizar.append(actuales[0])
        if mensajes:
            errores[i] = {'cantidad_por_talla': mensajes}
    if errores:
        raise ValidationError({'materia_prima_detalle': errores_por_renglon(errores)})
    # Mismo criterio que el alta: sin materiales, el SKU saldría de la pre-orden.
    quedan = defaultdict(set)
    for variante_id, llave in estado.renglones:
        quedan[variante_id].add(llave)
    for variante_id, renglon in borrar:
        quedan[variante_id].discard((renglon.componente_id, renglon.componente_variante_id))
    for renglon in crear:
        quedan[renglon.variante_produccion_id].add((renglon.componente_id, renglon.componente_variante_id))
    sin_materiales = [talla for variante_id, talla in tocadas.items() if not quedan[variante_id]]
    if sin_materiales:
        raise ValidationError({'materia_prima_detalle': [
            f"La talla {talla} se quedaría sin materiales: todos sus consumos están en 0."
            for talla in sin_materiales
        ]})
    return [renglon for _, renglon in borrar], actualizar, crear


def _categoria_para_alta(pedido, detalle, tallas):
    """Categoría de la línea para darla de alta en catálogo; exige que exista y
    que las tallas sean de ella."""
    categoria = _categoria_de_linea(_categorias_de_muestras(pedido), detalle)
    if categoria is None:
        raise ValidationError({'alta_catalogo': (
            'La línea no tiene categoría (se captura en la cotización); '
            'no se puede dar de alta en catálogo.'
        )})
    if not categoria.activo:
        raise ValidationError({'alta_catalogo': (
            f"La categoría {categoria.nombre} está inactiva; no se puede dar de alta en catálogo."
        )})
    # Misma regla que el catálogo (``talla_permitida_para_producto``): una categoría
    # sin tallas configuradas no acepta ninguna (#927).
    permitidas = set(categoria.tallas.values_list('pk', flat=True))
    if not permitidas:
        raise ValidationError({'alta_catalogo': (
            f"La categoría {categoria.nombre} no tiene tallas configuradas; "
            'no se puede dar de alta en catálogo.'
        )})
    fuera = [t.nombre for t in tallas if t.pk not in permitidas]
    if fuera:
        raise ValidationError({'alta_catalogo': (
            f"Tallas que no son de la categoría {categoria.nombre}: {', '.join(fuera)}."
        )})
    return categoria


def _crear_producto_catalogo(pedido, detalle, categoria, nombre):
    # Una línea = un Producto: si ya dio de alta tallas antes (alta incremental),
    # las nuevas cuelgan del mismo (#764).
    existente = (
        variantes_produccion_activas().filter(pedido_detalle=detalle, producto_base__isnull=False)
        .values_list('producto_base', flat=True).first()
    )
    if existente:
        return Producto.objects.get(pk=existente)
    # Mismo alta que el catálogo (``ProductoViewSet.onboarding``): código
    # consecutivo de la categoría, Producto Terminado.
    return Producto.objects.create(
        empresa=pedido.empresa, categoria_producto=categoria,
        codigo=siguiente_codigo_producto(categoria), tipo=TipoProducto.objects.get(codigo=CODIGO_PRODUCTO_TERMINADO),
        unidad_medida=categoria.unidad_medida,
        nombre=nombre[:Producto._meta.get_field('nombre').max_length].rstrip(' -_,;:./|'),
        precio_base=detalle.precio_unitario,
    )


def _alta_variante_catalogo(variante, producto, precio):
    """``ProductoVariante`` (SKU ``codigo-color-talla``) para una variante de
    producción; su BOM queda ligado también al SKU de catálogo, que es por el
    que la OP lo busca (``con_bom``)."""
    sku = f"{producto.codigo}-{variante.color.codigo}-{variante.talla.nombre}".strip().upper()
    if ProductoVariante.objects.filter(empresa=producto.empresa, sku=sku).exists():
        raise ValidationError({'alta_catalogo': f"El SKU '{sku}' ya existe en catálogo."})
    try:
        # Savepoint: si otra alta ganó el mismo SKU entre el ``exists`` y el
        # INSERT, se responde el mismo 400 en vez de un 500 (#782).
        with transaction.atomic():
            pv = ProductoVariante.objects.create(
                producto=producto, empresa=producto.empresa, color=variante.color,
                talla=variante.talla, sku=sku, precio_base=precio,
            )
    except IntegrityError:
        raise ValidationError({'alta_catalogo': f"El SKU '{sku}' ya existe en catálogo."})
    variante.aplica_catalogo = True
    variante.producto_base = producto
    variante.save(update_fields=['aplica_catalogo', 'producto_base'])
    ListaMaterialBom.objects.filter(variante_produccion=variante).update(producto_variante=pv)
    variante.sku_catalogo = sku
    return pv


def _errores_con_renglon(detalle, fabricados):
    """Al 400 de ``crear-op`` le agrega ``renglones: [{renglon, sku, errores}]`` con el
    SKU de cada renglón de la pre-orden que falló; las llaves de siempre se quedan.

    Los errores de renglón llegan como ``{<i>: {...}}`` (DRF 3.18 y #1601, #1626); la
    lista posicional de dicts es la forma anterior. Un error del campo completo (texto o
    lista de textos, p. ej. «No existe un BOM activo…») no es de ningún renglón."""
    errores = detalle.get("orden_produccion_detalle") if isinstance(detalle, dict) else None
    if isinstance(errores, dict):
        pares = sorted(((int(i), err) for i, err in errores.items() if str(i).isdigit()), key=lambda par: par[0])
    elif isinstance(errores, list) and all(isinstance(err, dict) for err in errores):
        pares = enumerate(errores)
    else:
        return detalle
    renglones = []
    for i, err in pares:
        if not err or i >= len(fabricados):
            continue
        d = fabricados[i]
        variante = d.variante_produccion or d.producto_variante
        renglones.append({"renglon": i + 1, "sku": getattr(variante, "sku", None), "errores": err})
    return {**detalle, "renglones": renglones} if renglones else detalle


def cantidad_renglon_op(cantidad):
    """Cantidad de un renglón de pre-orden (4 decimales, p. ej. ``25.0000``) para el
    renglón de la OP, que admite 2: DRF cuenta los ceros a la derecha como decimales
    y ``25.0000`` daba 400. Las piezas son enteras; se redondea por si acaso."""
    return str(Decimal(str(cantidad)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _require_produccion(user):
    """Gate compartido por las acciones de escritura de producción (ruta
    crítica de OP, onboarding de SKU de muestra): superuser/admin_empresa
    pasan siempre, el resto necesita el departamento Producción."""
    if getattr(user, "is_superuser", False):
        return
    if getattr(user, "is_admin_empresa", False):
        return
    empresa = getattr(user, "empresa", None)
    if usuario_tiene_clave_departamento(user, CLAVE_DEPARTAMENTO_PRODUCCION, empresa=empresa):
        return
    raise ValidationError({"permiso": "Acción disponible solo para producción."})


def _contadores_tallas_especiales():
    """``tallas_total``/``tallas_con_sku``/``tallas_en_catalogo`` por pedido.

    Tres subconsultas correlacionadas (una por contador) sobre las tallas con
    ``cantidad > 0`` de las líneas de muestra; ninguna consulta por fila.
    Mismas reglas que el detalle: ``sku_produccion`` = variante de producción
    ACTIVA con ``sku`` no vacío; ``sku_catalogo`` = existe un
    ``ProductoVariante`` (producto_base, color, talla) de esa variante.
    """
    def base():
        return PedidoDetalleTalla.objects.filter(
            pedido_detalle__pedido_id=OuterRef("pk"),
            cantidad__gt=0,
        ).exclude(pedido_detalle__producto_nombre_externo__isnull=True).exclude(
            pedido_detalle__producto_nombre_externo=""
        )

    def variantes_con_sku():
        return VarianteProductoProduccion.objects.filter(
            activo=True,
            pedido_detalle_id=OuterRef("pedido_detalle_id"),
            talla_id=OuterRef("talla_id"),
        ).exclude(sku__isnull=True).exclude(sku="")

    en_catalogo = VarianteProductoProduccion.objects.filter(
        activo=True,
        pedido_detalle_id=OuterRef("pedido_detalle_id"),
        talla_id=OuterRef("talla_id"),
    ).filter(
        Exists(ProductoVariante.objects.filter(
            producto_id=OuterRef("producto_base_id"),
            color_id=OuterRef("color_id"),
            talla_id=OuterRef("talla_id"),
        ))
    )

    def contar(qs):
        return Coalesce(
            Subquery(
                qs.order_by().values("pedido_detalle__pedido_id")
                .annotate(n=Count("id")).values("n")[:1],
                output_field=IntegerField(),
            ),
            Value(0),
        )

    return {
        "tallas_total": contar(base()),
        "tallas_con_sku": contar(base().filter(Exists(variantes_con_sku()))),
        "tallas_en_catalogo": contar(base().filter(Exists(en_catalogo))),
    }


def _resumen_pedido_especial():
    """Anotaciones del listado de pedidos especiales, todas en la misma consulta.

    - ``prendas_total``: líneas de muestra del pedido.
    - ``piezas_total``: Σ cantidad de sus tallas con cantidad > 0.
    - ``lleva_*_any``: alguna de esas tallas lleva el servicio.
    - ``ops_json``: OP activas ligadas al pedido (``ArraySubquery`` de
      ``JSONObject``), más antigua primero.
    """
    from django.contrib.postgres.expressions import ArraySubquery
    from django.db.models import DecimalField
    from django.db.models.functions import JSONObject

    def base():
        return PedidoDetalleTalla.objects.filter(
            pedido_detalle__pedido_id=OuterRef("pk"),
            cantidad__gt=0,
        ).exclude(pedido_detalle__producto_nombre_externo__isnull=True).exclude(
            pedido_detalle__producto_nombre_externo=""
        )

    prendas = (
        _detalles_especiales_qs().filter(pedido_id=OuterRef("pk")).order_by()
        .values("pedido_id").annotate(n=Count("pk")).values("n")[:1]
    )
    piezas = (
        base().order_by().values("pedido_detalle__pedido_id")
        .annotate(t=Sum("cantidad")).values("t")[:1]
    )
    ops = (
        OrdenProduccion.objects.filter(
            Exists(OrdenProduccionPedido.objects.filter(op_id=OuterRef("pk"), pedido_id=OuterRef(OuterRef("pk")))),
            activo=True,
        )
        .order_by("op_id")
        .values(json=JSONObject(op_id="op_id", folio_op="folio_op", estatus_op="estatus_op"))
    )
    return {
        "prendas_total": Coalesce(Subquery(prendas, output_field=IntegerField()), Value(0)),
        "piezas_total": Coalesce(
            Subquery(piezas, output_field=DecimalField(max_digits=18, decimal_places=4)),
            Value(Decimal("0")),
            output_field=DecimalField(max_digits=18, decimal_places=4),
        ),
        "lleva_bordado_any": Exists(base().filter(lleva_bordado=True)),
        "lleva_reflejante_any": Exists(base().filter(lleva_reflejante=True)),
        "lleva_corte_manga_any": Exists(base().filter(lleva_corte_manga=True)),
        "ops_json": ArraySubquery(ops),
        "pre_orden_json": _pre_orden_json(OuterRef("pk")),
        **_ordenes_servicio_json(OuterRef("pk")),
    }


def _fecha_estimada_material(pre_orden_ref):
    """Entrega estimada más tardía de las OC (aún no recibidas) que traen
    necesidades de la pre-orden, como subconsulta."""
    from compras.models import NecesidadCompra
    return Subquery(
        NecesidadCompra.objects.filter(
            pre_orden_id=pre_orden_ref, estatus=NecesidadCompra.Estatus.EN_OC,
            orden_compra__fecha_entrega_estimada__isnull=False,
        ).order_by("-orden_compra__fecha_entrega_estimada").values("orden_compra__fecha_entrega_estimada")[:1]
    )


def _ordenes_servicio_json(pedido_ref):
    """``{bordado_json, reflejante_json, corte_manga_json}``: órdenes activas del
    pedido como arreglos JSON (id, folio, estatus, asignado, proveedor). Tres
    subconsultas por FK indexada, en la misma consulta del pedido."""
    from django.contrib.postgres.expressions import ArraySubquery
    from django.db.models.functions import Concat, JSONObject, Trim
    from produccion.models import OrdenesBordado, OrdenesCorteManga, OrdenesReflejante

    def arr(model, folio, estatus, proveedor=False):
        campos = dict(
            id="id", folio=folio, estatus=estatus, estatus_previo="estatus_previo",
            asignado=Trim(Concat("usuario_asignado__first_name", Value(" "), "usuario_asignado__last_name")),
        )
        if proveedor:
            campos["proveedor"] = "proveedor__nombre"
        return ArraySubquery(
            model.objects.filter(pedido_id=pedido_ref, activo=True).order_by("id").values(json=JSONObject(**campos))
        )

    return {
        "bordado_json": arr(OrdenesBordado, "folio_bordado", "estatus_bordado", proveedor=True),
        "reflejante_json": arr(OrdenesReflejante, "folio_reflejante", "estatus_reflejante"),
        "corte_manga_json": arr(OrdenesCorteManga, "folio_ocm", "estatus_corte"),
    }


def _pre_orden_json(pedido_ref):
    """Pre-orden vigente del pedido (la más reciente no cancelada) como JSON:
    ``{id, estatus, materiales_faltantes, fecha_estimada_material, op_estatus}``
    (``op_estatus``: el de la OP ligada, EC-968; ``null`` sin OP)."""
    from django.db.models.functions import JSONObject
    return Subquery(
        PreOrdenProduccion.objects.filter(pedido_id=pedido_ref)
        .exclude(estatus=PreOrdenProduccion.Estatus.CANCELADA)
        .order_by("-id")
        .annotate(fem=_fecha_estimada_material(OuterRef("pk")))
        .values(json=JSONObject(id="id", estatus="estatus", materiales_faltantes="materiales_faltantes",
                                fecha_estimada_material="fem", op_estatus="op__estatus_op"))[:1]
    )


def _repartir(total, renglones):
    """Reparte ``total`` piezas entre ``[(clave, programado)]`` en proporción a
    lo programado, en enteros (residuo mayor), sin pasar de lo programado.

    Para los avances que se registran por ORDEN (reflejante, corte de manga y
    los de bordado sin talla): la orden no dice a qué talla corresponde cada
    pieza, así que se atribuye en proporción.
    """
    import math as _m
    renglones = [(k, float(p or 0)) for k, p in renglones if (p or 0) > 0]
    prog = sum(p for _, p in renglones)
    total = min(float(total or 0), prog)
    if total <= 0 or prog <= 0:
        return {}
    exactos = [(k, p, total * p / prog) for k, p in renglones]
    out = {k: min(_m.floor(x), p) for k, p, x in exactos}
    faltan = int(round(total)) - int(sum(out.values()))
    for k, p, x in sorted(exactos, key=lambda e: e[2] - _m.floor(e[2]), reverse=True):
        if faltan <= 0:
            break
        if out[k] + 1 <= p:
            out[k] += 1
            faltan -= 1
    return out


def _avance_por_talla_especial(pedido, tallas):
    """``{pdt_id: {surtido, bordado, reflejante, corte_manga}}`` para todo el
    pedido en 2 consultas constantes: picking y un ``UNION ALL`` con los
    renglones y los avances de los servicios que el pedido sí lleva.

    - ``surtido``: Σ ``cantidad_surtida`` de picking (mismo alcance que el
      pipeline: picking y renglón no cancelados).
    - ``programado``: Σ renglones de las órdenes ACTIVAS de ese servicio en la
      misma (pedido_detalle, talla).
    - ``realizado``: avances activos. Bordado los trae por talla
      (``pedido_detalle_talla`` u ``orden_bordado_detalle``); reflejante y
      corte de manga son por orden y se reparten en proporción a lo programado
      por renglón (``_repartir``).
    - ``null`` si la talla no lleva ese servicio.
    """
    from collections import defaultdict
    from django.db.models import CharField
    from wms.services.picking_pipeline.pendientes import historical_maps

    _, surtido_map = historical_maps(pedido)
    clave_de_pdt = {dt.pk: (dt.pedido_detalle_id, dt.talla_id) for dt in tallas}

    nulo = lambda: Value(None, output_field=IntegerField())
    servicios = [
        # (clave, lleva, modelo renglón, fk, modelo avance, campo cantidad)
        ("bordado", "lleva_bordado", OrdenBordadoDetalle, "ob", BordadoAvances, "cantidad_bordada"),
        ("reflejante", "lleva_reflejante", OrdenReflejanteDetalle, "orden_r", ReflejanteAvances, "cantidad_aplicada"),
        ("corte_manga", "lleva_corte_manga", OrdenCorteMangaDetalle, "ocm", CorteMangaAvances, "cantidad"),
    ]
    activos = [sv for sv in servicios if any(getattr(dt, sv[1]) for dt in tallas)]

    partes = []
    for clave, _lleva, det_model, fk, av_model, campo in activos:
        filtro = {f"{fk}__pedido_id": pedido.pk, f"{fk}__activo": True}
        partes.append(
            det_model.objects.filter(**filtro).order_by()
            .annotate(
                t=Value(f"{clave}:d", output_field=CharField()),
                o=F(f"{fk}_id"), pd=F("pedido_detalle_id"), ta=F("talla_id"),
                c=F("cantidad"), x1=nulo(), x2=F("id"),
            ).values_list("t", "o", "pd", "ta", "c", "x1", "x2")
        )
        es_bordado = av_model is BordadoAvances
        partes.append(
            av_model.objects.filter(**filtro, activo=True).order_by()
            .annotate(
                t=Value(f"{clave}:a", output_field=CharField()),
                o=F(f"{fk}_id"), pd=nulo(), ta=nulo(),
                c=F(campo),
                x1=F("pedido_detalle_talla_id") if es_bordado else nulo(),
                x2=F("orden_bordado_detalle_id") if es_bordado else nulo(),
            ).values_list("t", "o", "pd", "ta", "c", "x1", "x2")
        )

    programado = defaultdict(lambda: defaultdict(float))
    realizado = defaultdict(lambda: defaultdict(float))
    por_orden = defaultdict(list)       # (servicio, orden_id) -> [(clave, prog)]
    renglon_clave = {}                  # (servicio, renglon_id) -> clave
    avances = []
    if partes:
        union = partes[0].union(*partes[1:], all=True) if len(partes) > 1 else partes[0]
        for t, oid, pd_id, talla_id, cant, x1, x2 in union:
            serv, tipo = t.split(":")
            if tipo == "d":
                k = (pd_id, talla_id)
                programado[serv][k] += float(cant or 0)
                por_orden[(serv, oid)].append((k, float(cant or 0)))
                renglon_clave[(serv, x2)] = k
            else:
                avances.append((serv, oid, float(cant or 0), x1, x2))

    sin_talla = defaultdict(float)
    for serv, oid, cant, pdt_id, obd_id in avances:
        k = clave_de_pdt.get(pdt_id) if pdt_id is not None else None
        if k is None and obd_id is not None:
            k = renglon_clave.get((serv, obd_id))
        if k is not None:
            realizado[serv][k] += cant
        else:
            sin_talla[(serv, oid)] += cant
    for (serv, oid), cant in sin_talla.items():
        for k, n in _repartir(cant, por_orden.get((serv, oid), [])).items():
            realizado[serv][k] += n

    out = {}
    for dt in tallas:
        k = (dt.pedido_detalle_id, dt.talla_id)
        fila = {"surtido": float(surtido_map.get(dt.pk, 0) or 0)}
        for clave, lleva, *_ in servicios:
            fila[clave] = (
                {"programado": programado[clave].get(k, 0.0), "realizado": realizado[clave].get(k, 0.0)}
                if getattr(dt, lleva) else None
            )
        out[dt.pk] = fila
    return out


@extend_schema_view(list=extend_schema(parameters=[
    # Los lee ``get_queryset`` a mano: sin ``search_fields`` el filtro global ya no
    # publica ``search`` (#1587), así que se declaran aquí.
    OpenApiParameter("search", OpenApiTypes.STR, description="Contiene, en el SKU o el nombre."),
    OpenApiParameter("pedido", OpenApiTypes.INT, description="Variantes de los renglones de ese pedido."),
    OpenApiParameter("tiene_bom", OpenApiTypes.BOOL, description="`true`/`false`: con o sin BOM activo."),
]))
class VarianteProduccionViewSet(mixins.ListModelMixin, GenericViewSet):
    """``GET /produccion/variantes-produccion/``: variantes de producción activas
    de la empresa del usuario (superusuario incluido, como el resto de OP/BOM),
    para elegir el ``variante_produccion_id`` de un renglón de OP.

    Filtros: ``?pedido=<id>``, ``?tiene_bom=true|false``, ``?search=`` (SKU o
    nombre). Una sola consulta (JOINs + ``Exists`` del BOM activo); paginación
    opcional con ``?page``/``?page_size``.
    """

    permission_classes = [IsAuthenticated, LecturaPorCodigo]
    codigos_lectura = _lectura(CODIGOS_PRODUCCION_ALTA_OP)  # EC-1046

    def get_serializer_class(self):
        from produccion.api.serializers import VarianteProduccionListSerializer
        return VarianteProduccionListSerializer

    def get_queryset(self):
        empresa = getattr(self.request.user, "empresa", None)
        if empresa is None:
            return VarianteProductoProduccion.objects.none()
        qs = (
            variantes_produccion_activas().filter(empresa=empresa)
            .select_related("talla", "color", "pedido_detalle__pedido")
            .only(
                "id", "sku", "nombre", "aplica_catalogo", "pedido_detalle",
                "talla__nombre", "color__nombre",
                "pedido_detalle__pedido_id", "pedido_detalle__pedido__folio",
            )
            .annotate(tiene_bom=Exists(
                ListaMaterialBom.objects.filter(
                    variante_produccion_id=OuterRef("pk"), activo=True, empresa=empresa,
                )
            ))
            .order_by("-id")
        )
        params = self.request.query_params
        pedido = entero_param(self.request, "pedido")
        if pedido is not None:
            qs = qs.filter(pedido_detalle__pedido_id=pedido)
        tiene_bom = (params.get("tiene_bom") or "").strip().lower()
        if tiene_bom in ("true", "1"):
            qs = qs.filter(tiene_bom=True)
        elif tiene_bom in ("false", "0"):
            qs = qs.filter(tiene_bom=False)
        search = (params.get("search") or "").strip()
        if search:
            qs = qs.filter(Q(sku__icontains=search) | Q(nombre__icontains=search))
        return qs

    def list(self, request, *args, **kwargs):
        if "page" in request.query_params or "page_size" in request.query_params:
            paginator = PaginacionOpcional()
            page = paginator.paginate_queryset(self.get_queryset(), request, view=self)
            return paginator.get_paginated_response(self.get_serializer(page, many=True).data)
        return super().list(request, *args, **kwargs)


def _q_pedido_especial_atrasado(ahora):
    """``PedidoEspecialListSerializer.get_atrasado`` como ``Q`` (EC-1046): activo,
    no cancelado, con 24 h o más desde ``created_at`` (``horas >= 24`` con horas
    enteras truncadas ⇔ ``created_at <= ahora − 24 h``) y sin avance: ninguna
    pre-orden del pedido que no esté cancelada (``pre_orden_json``) ni OP activa
    ligada (``ops_json``). ``ahora`` es el instante de la petición."""
    from datetime import timedelta as _td
    from produccion.api.serializers import HORAS_ALERTA_PEDIDO_ESPECIAL
    con_pre_orden = Exists(
        PreOrdenProduccion.objects.filter(pedido_id=OuterRef("pk"))
        .exclude(estatus=PreOrdenProduccion.Estatus.CANCELADA)
    )
    con_op = Exists(OrdenProduccionPedido.objects.filter(pedido_id=OuterRef("pk"), op__activo=True))
    return (
        Q(activo=True, created_at__isnull=False, created_at__lte=ahora - _td(hours=HORAS_ALERTA_PEDIDO_ESPECIAL))
        & ~Q(estatus=Pedido.ESTATUS_CANCELADO) & ~con_pre_orden & ~con_op
    )


# "Completo" de Fabricación especial (EC-1046): todas sus tallas con cantidad ya
# tienen SKU de producción, sobre ``_contadores_tallas_especiales`` (``isCompleto``).
_Q_PEDIDO_ESPECIAL_COMPLETO = Q(tallas_total__gt=0, tallas_con_sku__gte=F("tallas_total"))


# Claves del "Siguiente paso" de Fabricación especial (``getSiguientePaso`` de
# ``SpecialOrderPriorityCells.tsx``, ``PASO``): ``?siguiente_paso=`` las recibe.
PASOS_PEDIDO_ESPECIAL = ("sku", "validar", "material", "op", "produccion", "terminado")


def _estatus_pre_orden_vigente():
    """Estatus de la pre-orden vigente del pedido (``OuterRef("pk")``): la más
    reciente no cancelada, la misma que ``_pre_orden_json`` muestra en la fila."""
    E = PreOrdenProduccion.Estatus
    return Subquery(
        PreOrdenProduccion.objects.filter(pedido_id=OuterRef("pk")).exclude(estatus=E.CANCELADA)
        .order_by("-id").values("estatus")[:1]
    )


def _siguiente_paso_pedido_especial(valores=None):
    """``getSiguientePaso`` del frontend como expresión (EC-1046), sobre
    ``tallas_total``/``tallas_con_sku`` (``_contadores_tallas_especiales``):

    1. tallas con cantidad sin SKU de producción → ``sku``;
    2. sin OP activa ligada (``ops_json`` vacío), según el estatus de la
       pre-orden vigente (la más reciente no cancelada, ``pre_orden_json``):
       ``pendiente_validar`` → ``validar``; ``faltan_materiales``/``en_compra``
       → ``material``; cualquier otro o sin pre-orden → ``op``;
    3. todas sus OP activas Completadas o Canceladas → ``terminado``; si no,
       ``produccion``.

    ``valores`` (EC-1063) cambia lo que devuelve cada paso: ``{paso: n}`` da su
    etapa para ordenar (``_RANGO_SIGUIENTE_PASO``) con la misma regla."""
    from django.db.models import Case, CharField, When
    from django.db.models.lookups import Exact, In
    E = PreOrdenProduccion.Estatus
    valores = valores or {paso: paso for paso in PASOS_PEDIDO_ESPECIAL}
    salida = IntegerField() if isinstance(valores["sku"], int) else CharField()
    estatus_pre = _estatus_pre_orden_vigente()
    ops = OrdenProduccionPedido.objects.filter(pedido_id=OuterRef("pk"), op__activo=True)
    cerrados = [OrdenProduccion.EstatusOrdenProduccion.COMPLETADO, OrdenProduccion.EstatusOrdenProduccion.CANCELADO]

    def paso(clave):
        return Value(valores[clave])

    return Case(
        When(Q(tallas_total__gt=0) & Q(tallas_con_sku__lt=F("tallas_total")), then=paso("sku")),
        When(~Exists(ops), then=Case(
            When(Exact(estatus_pre, E.PENDIENTE_VALIDAR), then=paso("validar")),
            When(In(estatus_pre, [E.FALTAN_MATERIALES, E.EN_COMPRA]), then=paso("material")),
            default=paso("op"), output_field=salida,
        )),
        When(~Exists(ops.exclude(op__estatus_op__in=cerrados)), then=paso("terminado")),
        default=paso("produccion"), output_field=salida,
    )


#: Etapa de cada "Siguiente paso" para ordenar (EC-1063): el orden del proceso.
_RANGO_SIGUIENTE_PASO = {paso: n for n, paso in enumerate(PASOS_PEDIDO_ESPECIAL)}


def _rango_pre_orden_vigente():
    """Etapa de la pre-orden vigente del pedido para ordenar la columna "Pre-orden"
    (EC-1063): el orden de ``PreOrdenProduccion.Estatus`` (por aceptar → validar →
    faltan materiales → en compra → lista → convertida…), no su etiqueta. Sin
    pre-orden, ``NULL`` (al final)."""
    from django.contrib.postgres.fields import ArrayField
    from django.db.models import CharField, Func
    # ``array_position`` (desde 1) escribe la subconsulta una sola vez; un ``CASE``
    # por estatus la repetía hasta ocho veces por fila.
    return Func(
        Value(PreOrdenProduccion.Estatus.values, output_field=ArrayField(CharField())),
        _estatus_pre_orden_vigente(),
        function="array_position", output_field=IntegerField(),
    )


def _filtrar_pedidos_especiales(request, qs, ahora, con_completo=True, omitir=()):
    """Filtros opcionales del listado de pedidos especiales y de su ``resumen/``
    (EC-1046), los de la tabla del frontend. Inválido → 400 ``{param: [mensaje]}``.

    - ``cliente_nombre``: igual exacto; se repite para varios.
    - ``clasificacion``: una o varias separadas por coma (``A,B``).
    - ``fecha_confirmacion_mes``: ``AAAA-MM``, mes en hora local (México).
    - ``atrasado``: ``true``/``false`` (la alerta de 24 h).
    - ``completo``: ``true``/``false`` (las pestañas; no en ``resumen/``).
    - ``siguiente_paso``: una o varias claves de ``PASOS_PEDIDO_ESPECIAL``.
    - ``search``: contiene, en el folio (o ``Pedido #id`` sin folio), el cliente,
      los folios de sus OB/OR/OCM activas y los de sus OP activas.
    """
    import re as _re
    from datetime import datetime as _dt
    from django.db.models import CharField
    from django.db.models.functions import Cast, Concat, NullIf
    from produccion.models import OrdenesBordado, OrdenesCorteManga, OrdenesReflejante
    params = request.query_params
    # ``omitir`` (EC-1063): el catálogo ``clientes/`` aplica los filtros del listado
    # salvo ``cliente_nombre`` (es lo que lista) y su propio ``search``.
    clientes = [] if "cliente_nombre" in omitir else [c for c in params.getlist("cliente_nombre") if c != ""]
    if any("\x00" in c for c in clientes):
        raise error_de_parametro("cliente_nombre", "No se permiten caracteres nulos.")
    if clientes:
        qs = qs.filter(cliente_nombre__in=clientes)
    clasificacion = (params.get("clasificacion") or "").strip()
    if clasificacion:
        validas = {c for c, _ in Pedido._meta.get_field("clasificacion").choices}
        lista = [c.strip() for c in clasificacion.split(",") if c.strip()]
        if not lista or any(c not in validas for c in lista):
            raise error_de_parametro("clasificacion", f"Clasificación inexistente. Opciones: {', '.join(sorted(validas))}.")
        qs = qs.filter(clasificacion__in=lista)
    mes = (params.get("fecha_confirmacion_mes") or "").strip()
    if mes:
        if not _re.fullmatch(r"\d{4}-\d{2}", mes) or not 1 <= int(mes[5:]) <= 12:
            raise error_de_parametro("fecha_confirmacion_mes", "Mes inválido; formato AAAA-MM.")
        anio, num = int(mes[:4]), int(mes[5:])
        zona = timezone.get_current_timezone()
        try:
            inicio = timezone.make_aware(_dt(anio, num, 1), zona)
            fin = timezone.make_aware(_dt(anio + (num == 12), num % 12 + 1, 1), zona)
        except (ValueError, OverflowError):  # año 0000, o el mes siguiente a 9999-12
            raise error_de_parametro("fecha_confirmacion_mes", "Mes inválido; formato AAAA-MM.")
        qs = qs.filter(fecha_confirmacion__gte=inicio, fecha_confirmacion__lt=fin)
    atrasado = booleano_param(request, "atrasado", None)
    if atrasado is not None:
        condicion = _q_pedido_especial_atrasado(ahora)
        qs = qs.filter(condicion) if atrasado else qs.exclude(condicion)
    if con_completo:
        completo = booleano_param(request, "completo", None)
        if completo is not None:
            qs = qs.filter(_Q_PEDIDO_ESPECIAL_COMPLETO) if completo else qs.exclude(_Q_PEDIDO_ESPECIAL_COMPLETO)
    pasos = (params.get("siguiente_paso") or "").strip()
    if pasos:
        lista = [p.strip() for p in pasos.split(",") if p.strip()]
        if not lista or any(p not in PASOS_PEDIDO_ESPECIAL for p in lista):
            raise error_de_parametro(
                "siguiente_paso", f"Paso inexistente. Opciones: {', '.join(PASOS_PEDIDO_ESPECIAL)}.")
        qs = qs.alias(siguiente_paso_calc=_siguiente_paso_pedido_especial()).filter(siguiente_paso_calc__in=lista)
    texto = None if "search" in omitir else q_param(request, "search")
    if texto:
        def folio_de(modelo, campo):
            return Exists(modelo.objects.filter(pedido_id=OuterRef("pk"), activo=True, **{f"{campo}__icontains": texto}))
        qs = qs.alias(folio_busqueda=Coalesce(
            NullIf("folio", Value("")), Concat(Value("Pedido #"), Cast("pk", CharField())), output_field=CharField(),
        )).filter(
            Q(folio_busqueda__icontains=texto) | Q(cliente_nombre__icontains=texto)
            | folio_de(OrdenesBordado, "folio_bordado") | folio_de(OrdenesReflejante, "folio_reflejante")
            | folio_de(OrdenesCorteManga, "folio_ocm")
            | Exists(OrdenProduccionPedido.objects.filter(
                pedido_id=OuterRef("pk"), op__activo=True, op__folio_op__icontains=texto))
        )
    return qs


_PARAMS_PEDIDOS_ESPECIALES = [
    OpenApiParameter("siguiente_paso", OpenApiTypes.STR, description=(
        "EC-1046: el \"Siguiente paso\" de la tabla, una o varias claves (`sku,op`): `sku` (Generar SKU), "
        "`validar` (Validar existencias), `material` (Esperando material), `op` (Crear OP), `produccion` "
        "(En producción), `terminado` (OP cerradas). Inexistente → 400.")),
    OpenApiParameter("cliente_nombre", OpenApiTypes.STR, description="EC-1046: igual exacto; se repite para varios."),
    OpenApiParameter("clasificacion", OpenApiTypes.STR, description="EC-1046: una o varias (`A,B`). Inexistente → 400."),
    OpenApiParameter("fecha_confirmacion_mes", OpenApiTypes.STR, description=(
        "EC-1046: `AAAA-MM`, mes de `fecha_confirmacion` en hora local. Inválido → 400.")),
    OpenApiParameter("atrasado", OpenApiTypes.BOOL, description="EC-1046: la alerta de 24 h (`atrasado`). Otro valor → 400."),
    OpenApiParameter("search", OpenApiTypes.STR, description=(
        "EC-1046: contiene: folio (o `Pedido #id`), cliente, folios de sus OB/OR/OCM y de sus OP activas.")),
]


@extend_schema_view(
    list=extend_schema(parameters=[
        *_PARAMS_PEDIDOS_ESPECIALES,
        OpenApiParameter("completo", OpenApiTypes.BOOL, description=(
            "EC-1046: `true`: todas sus tallas con cantidad tienen SKU de producción (pestaña \"Completos\"); "
            "`false`: \"En proceso\". Otro valor → 400.")),
        OpenApiParameter("ordering", OpenApiTypes.STR, description=(
            "EC-1063: columnas separadas por coma, `-` para descendente: `folio` (sin folio, `Pedido #id` "
            "con el id en orden numérico), `cliente_nombre`, `clasificacion`, `fecha_compromiso`, "
            "`piezas_total`, `siguiente_paso` (por etapa: sku, validar, material, op, producción, "
            "terminado), `pre_orden` (por etapa de su estatus), `sku_avance` (`tallas_con_sku / "
            "tallas_total`), `fecha_confirmacion` y `atrasado` (EC-1046; ahora se combina: "
            "`-atrasado,folio`). Nulos al final; cada empate en el orden por omisión "
            "(`-fecha_confirmacion`, `-id`). Otro nombre → 400. Un parámetro que el listado no soporta "
            "también → 400 (`parametros`).")),
    ]),
    resumen=extend_schema(
        parameters=_PARAMS_PEDIDOS_ESPECIALES,
        responses={200: OpenApiTypes.OBJECT},
        description=(
            "EC-1046: `{pedidos, en_proceso, completos, atrasados}` con el alcance y los filtros del "
            "listado (salvo `completo`, que es lo que se desglosa). Una consulta. Parámetro no "
            "soportado → 400."
        ),
    ),
)
class PedidoEspecialViewSet(ListadoEstrictoMixin, ListadoPaginableMixin, mixins.ListModelMixin,
                            mixins.RetrieveModelMixin, GenericViewSet):
    """Pedidos con produccion especial (muestras sin SKU de catalogo).

    Especial = al menos una linea con ``producto_nombre_externo`` (ver
    ``_detalles_especiales_qs``). El listado usa ``Exists`` (no join) para no
    aparecer pesado, y el detalle solo trae las lineas especiales con todas
    sus tallas -- nada de precios ni del resto del pedido, que no le interesa
    a produccion.

    ``variante_onboarding`` (POST) es la única escritura: da de alta, en un
    solo paso, el SKU de producción (``catalogo.VarianteProductoProduccion``)
    de cada talla de una línea especial junto con su lista de materiales.
    """

    permission_classes = [IsAuthenticated, LecturaPorCodigo]
    codigos_lectura = _lectura(
        CODIGOS_PRODUCCION_ALTA_OP, "resumen", "clientes", "consumo_por_talla",
    )  # EC-1046, EC-1063
    # EC-1063: listado estricto y ``?ordering=`` por las columnas de la tabla.
    filter_backends = [DjangoFilterBackend, BusquedaSoloListadoFilter, OrdenamientoDeVista]
    parametros_listado = frozenset({
        "cliente_nombre", "clasificacion", "fecha_confirmacion_mes", "atrasado", "completo", "siguiente_paso",
        "search", "ordering", "limit", "offset",
    })
    #: Filtros del listado que acota ``clientes/`` (sin ``cliente_nombre``: es lo que lista).
    PARAMETROS_CLIENTES = frozenset({
        "clasificacion", "fecha_confirmacion_mes", "atrasado", "completo", "siguiente_paso", "search", "limit",
    })
    TOPE_CLIENTES = 50
    ordering_fields = [
        "folio", "cliente_nombre", "clasificacion", "fecha_compromiso", "piezas_total", "siguiente_paso",
        "pre_orden", "sku_avance", "fecha_confirmacion", "atrasado",
    ]
    ordering_rutas = {
        "folio": "orden_folio",
        "fecha_compromiso": "orden_compromiso",
        "siguiente_paso": "orden_siguiente_paso",
        "pre_orden": "orden_pre_orden",
        "sku_avance": "orden_sku_avance",
        "atrasado": "orden_atrasado",
    }
    # Dentro de cada empate, el orden por omisión: así ``?ordering=-atrasado`` sigue
    # dando "atrasados primero y, en cada grupo, ``-fecha_confirmacion, -id``" (EC-1046),
    # y es el orden en que la tabla deja los empates (su sort es estable).
    ordering_desempate = ("-fecha_confirmacion", "-id")

    def get_ordering_anotaciones(self, request):
        from django.db.models import BooleanField, Case, CharField, FloatField, When
        from django.db.models.functions import Cast, Concat, LPad, NullIf
        from ventas.services.clasificacion_service import rango_fecha_entrega_sql
        return {
            # ``folio || "Pedido #id"``, con el id en orden numérico.
            "orden_folio": Coalesce(
                NullIf("folio", Value("")),
                Concat(Value("Pedido #"), LPad(Cast("pk", CharField()), 12, Value("0"))),
                output_field=CharField(),
            ),
            # ``fecha_compromiso`` de la fila: ``rango_fecha_entrega(pedido)[1]``.
            "orden_compromiso": rango_fecha_entrega_sql("")[1],
            "orden_siguiente_paso": _siguiente_paso_pedido_especial(_RANGO_SIGUIENTE_PASO),
            "orden_pre_orden": _rango_pre_orden_vigente(),
            # ``tallas_con_sku / tallas_total``; sin tallas, sin valor (al final).
            "orden_sku_avance": Case(
                When(tallas_total__gt=0, then=Cast("tallas_con_sku", FloatField()) / Cast("tallas_total", FloatField())),
                default=Value(None), output_field=FloatField(),
            ),
            "orden_atrasado": Case(
                When(_q_pedido_especial_atrasado(self._ahora()), then=Value(True)),
                default=Value(False), output_field=BooleanField(),
            ),
        }

    def get_serializer_class(self):
        return PedidoEspecialDetailSerializer if self.action == "retrieve" else PedidoEspecialListSerializer

    def _ahora(self):
        """Un solo instante por petición (EC-1063): el filtro ``atrasado``, el orden por
        ``atrasado``, el ``resumen/`` y las horas de la fila miden contra el mismo."""
        if not hasattr(self, "_instante"):
            self._instante = timezone.now()
        return self._instante

    def get_serializer_context(self):
        return {**super().get_serializer_context(), "ahora": self._ahora()}

    @action(detail=False, methods=["get"], url_path="resumen")
    def resumen(self, request):
        validar_parametros(request, {
            "cliente_nombre", "clasificacion", "fecha_confirmacion_mes", "atrasado", "siguiente_paso", "search",
        })
        from django.db.models import BooleanField, Case, When

        def bandera(condicion):
            return Case(When(condicion, then=Value(True)), default=Value(False), output_field=BooleanField())

        # Las condiciones van como columnas y el conteo las lee: ``aggregate()``
        # sobre anotaciones envuelve la consulta y un ``Exists`` dentro del
        # ``FILTER`` perdería la referencia al pedido.
        qs = self.get_queryset().order_by().annotate(
            es_completo=bandera(_Q_PEDIDO_ESPECIAL_COMPLETO),
            es_atrasado=bandera(_q_pedido_especial_atrasado(self._ahora())),
        )
        return Response(qs.aggregate(
            pedidos=Count("pk"),
            en_proceso=Count("pk", filter=Q(es_completo=False)),
            completos=Count("pk", filter=Q(es_completo=True)),
            atrasados=Count("pk", filter=Q(es_atrasado=True)),
        ))

    def get_queryset(self):
        user = self.request.user
        empresa = getattr(user, "empresa", None)
        if empresa is None:
            return Pedido.objects.none()
        qs = (
            Pedido.objects.filter(empresa=empresa)
            .filter(Exists(_detalles_especiales_qs().filter(pedido=OuterRef("pk"))))
            # Filtro fijo: producción sólo ve el pedido especial una vez que
            # mesa de control ya lo clasificó y confirmó la fecha (mismo
            # criterio de "gate" que el onboarding de OB/OR/OCM con
            # programacion_conf) -- antes de eso, no hay compromiso de
            # entrega real sobre el que producción pueda planear.
            .filter(clasificacion__isnull=False, fecha_confirmacion__isnull=False)
            .only("id", "folio", "cliente_nombre", "clasificacion", "fecha_confirmacion", "fecha_clasificacion", "activo", "estatus", "created_at", "empresa", "cotizacion")
            # Contadores y resumen sólo los lee el listado: el detalle y el alta
            # de variantes no pagan sus subconsultas (EC-1025).
            .annotate(**(_contadores_tallas_especiales() if self.action in ("list", "resumen", "clientes") else {}))
            .annotate(**(_resumen_pedido_especial() if self.action == "list" else {}))
            .order_by("-fecha_confirmacion", "-id")
        )
        if self.action in ("list", "resumen", "clientes"):
            # EC-1046: filtros opcionales; sin ellos, lo de siempre. El orden
            # (``-atrasado`` incluido, EC-1063) lo aplica ``OrdenamientoDeVista``.
            qs = _filtrar_pedidos_especiales(
                self.request, qs, self._ahora(), con_completo=self.action != "resumen",
                omitir=("cliente_nombre", "search") if self.action == "clientes" else (),
            )
        return qs

    @extend_schema(
        parameters=[
            OpenApiParameter("search", OpenApiTypes.STR, description=(
                "Contiene, sin distinguir mayúsculas, en el nombre del cliente. (No es el `search` del "
                "listado.)")),
            OpenApiParameter("limit", OpenApiTypes.INT, description="Tope de clientes, 1 a 50 (por omisión 50)."),
            *[p for p in _PARAMS_PEDIDOS_ESPECIALES if p.name not in ("cliente_nombre", "search")],
            OpenApiParameter("completo", OpenApiTypes.BOOL, description="Igual que en el listado."),
        ],
        responses={200: inline_serializer("PedidosEspecialesClientes", {
            "clientes": serializers.ListField(child=serializers.CharField()),
            "truncado": serializers.BooleanField(),
            "count": serializers.IntegerField(),
        })},
        description=(
            "EC-1063: opciones del filtro de cabecera \"Cliente\": los `cliente_nombre` distintos y no vacíos, "
            "tal cual (el filtro del listado es por igualdad exacta), en orden alfabético, de los pedidos "
            "especiales que ve el listado con sus mismos filtros salvo `cliente_nombre` (como `resumen/` "
            "omite el estatus). `truncado`: había más de `limit`. `count` (#1785): cuántos nombres "
            "coinciden en total (igual a `len(clientes)` sin `truncado`), para mostrar \"N más\". "
            "Parámetro no soportado → 400."
        ),
    )
    @action(detail=False, methods=["get"], url_path="clientes")
    def clientes(self, request):
        validar_parametros(request, self.PARAMETROS_CLIENTES)
        tope = entero_param(request, "limit", positivo=True)
        tope = min(tope or self.TOPE_CLIENTES, self.TOPE_CLIENTES)
        nombres = self.get_queryset().exclude(cliente_nombre__isnull=True).exclude(cliente_nombre="")
        texto = q_param(request, "search")
        if texto:
            nombres = nombres.filter(cliente_nombre__icontains=texto)
        valores = nombres.order_by("cliente_nombre").values_list("cliente_nombre", flat=True).distinct()
        filas, truncado = recortar(valores, tope)
        # ``count`` (#1785): el total de nombres, para "N más". Solo se cuenta aparte
        # cuando hubo tope; sin él son las filas, sin consulta extra (``recortar``, #818).
        count = valores.count() if truncado else len(filas)
        return Response({"clientes": filas, "truncado": truncado, "count": count})

    def retrieve(self, request, *args, **kwargs):
        pedido = self.get_object()
        detalles = list(
            _detalles_especiales_qs()
            .filter(pedido=pedido)
            .select_related("color", "categoria_producto")
            .prefetch_related(
                Prefetch(
                    "tallas",
                    queryset=PedidoDetalleTalla.objects.select_related("talla").order_by("id"),
                    to_attr="tallas_especiales",
                )
            )
        )
        # "Ya existe SKU" sin reconsultar por talla: un solo query trae todas
        # las variantes de producción ya generadas para estas líneas, y se
        # cuelgan por (pedido_detalle_id, talla_id) sobre cada ``dt`` -- lo
        # que lee ``PedidoDetalleTallaEspecialSerializer.get_sku_produccion``.
        # Una sola consulta para activas e inactivas (antes eran dos): el índice
        # único (pedido_detalle, talla) garantiza una variante por talla.
        todas = list(
            VarianteProductoProduccion.objects.filter(pedido_detalle_id__in=[d.id for d in detalles])
            .only("id", "sku", "pedido_detalle_id", "talla_id", "color_id", "aplica_catalogo",
                  "producto_base_id", "activo")
        )
        # Mismo criterio que ``variantes_produccion_activas()`` (``activo=True``).
        variantes = [v for v in todas if v.activo]
        variantes_por_talla = {(v.pedido_detalle_id, v.talla_id): v for v in variantes}
        # Tallas con variante aunque esté inactiva: ``variante-onboarding`` (y su
        # índice único) no la vuelve a generar, así que no se ofrece como pendiente (#788).
        con_variante = {(v.pedido_detalle_id, v.talla_id) for v in todas}
        # SKU de catálogo de las que ya se dieron de alta: una consulta (#767).
        sku_catalogo = {
            (pv.producto_id, pv.color_id, pv.talla_id): pv.sku
            for pv in ProductoVariante.objects.filter(
                producto_id__in={v.producto_base_id for v in variantes if v.producto_base_id}
            ).only("sku", "producto_id", "color_id", "talla_id")
        }
        for v in variantes:
            v.sku_catalogo = sku_catalogo.get((v.producto_base_id, v.color_id, v.talla_id))
        categorias = _categorias_de_muestras(pedido)
        for det in detalles:
            det.categoria = _categoria_de_linea(categorias, det)
            for dt in det.tallas_especiales:
                dt.variante_produccion = variantes_por_talla.get((det.id, dt.talla_id))
                dt.tiene_variante = (det.id, dt.talla_id) in con_variante

        avance_por_talla = _avance_por_talla_especial(
            pedido, [dt for det in detalles for dt in det.tallas_especiales]
        )
        for det in detalles:
            for dt in det.tallas_especiales:
                dt.avance = avance_por_talla[dt.pk]

        pedido.detalles_especiales = detalles
        extra = (
            Pedido.objects.filter(pk=pedido.pk)
            .annotate(pre_orden_json=_pre_orden_json(OuterRef("pk")), **_ordenes_servicio_json(OuterRef("pk")))
            .values("pre_orden_json", "bordado_json", "reflejante_json", "corte_manga_json").first()
        ) or {}
        for k, v in extra.items():
            setattr(pedido, k, v)
        serializer = self.get_serializer(pedido)
        return Response(serializer.data)

    @extend_schema(
        request=VarianteProduccionOnboardingSerializer,
        responses={201: VarianteProduccionSerializer(many=True), 400: OpenApiResponse(description="Validación")},
    )
    @action(detail=True, methods=['post'], url_path='variante-onboarding')
    def variante_onboarding(self, request, pk=None):
        """Alta rápida: una ``VarianteProductoProduccion`` (SKU) por cada
        talla con cantidad de la línea especial indicada, cada una con su
        propia ``ListaMaterialBom`` -- mismo detalle de insumos enviado una
        sola vez, reutilizado para todas las tallas. Un solo POST, un solo
        formulario de materiales. El material cuyo consumo cambia por talla
        trae ``cantidad_por_talla`` (``{"<tallas[].id>": "1.60"}``): cada
        talla usa la suya, la que no venga usa ``cantidad`` y ``0`` deja el
        material fuera de esa talla.

        Incremental: un reintento solo genera SKU para las tallas con cantidad
        que aún no tienen; si no falta ninguna, responde 400.

        El color del SKU es el de la línea. Las muestras suelen llegar sin
        color, así que el body puede traer ``color``: obligatorio si la línea
        no tiene (se guarda en la línea, en la misma transacción) y, si ya
        tiene, sólo se acepta el mismo.
        """
        pedido = self.get_object()
        _require_produccion(request.user)
        # El alta escribe en la línea de venta (color) además de crear SKU y
        # BOM: no aplica a un pedido cancelado. Mismo criterio y clave que
        # facturación y picking; el GET sigue mostrando el pedido.
        if pedido.estatus == Pedido.ESTATUS_CANCELADO:
            raise ValidationError({
                'pedido': 'El pedido está CANCELADO; no se pueden generar SKU de producción.'
            })
        # #1098: dado de baja (``activo=False``) tampoco; el listado lo muestra
        # (EC-873) pero ya no se escribe sobre él.
        if not pedido.activo:
            raise ValidationError({
                'pedido': 'El pedido está dado de baja; no se pueden generar SKU de producción.'
            })

        # Con contexto: ``BomDetalleSerializer`` valida ``componente`` contra la
        # empresa de ``request.user`` y sin ``request`` rechaza todo.
        serializer = VarianteProduccionOnboardingSerializer(
            data=request.data, context={**self.get_serializer_context(), 'pedido': pedido}
        )
        serializer.is_valid(raise_exception=True)
        pedido_detalle_id = serializer.validated_data['pedido_detalle_id']
        detalles_bom = serializer.validated_data['materia_prima_detalle']

        YA_TIENE_SKU = {'pedido_detalle_id': 'Esta línea ya tiene SKU(s) de producción generados.'}

        # Todo el chequeo-y-escritura va en UNA transacción con la línea
        # bloqueada (``select_for_update``): dos altas simultáneas de la misma
        # línea se serializan y la segunda ya ve los SKU de la primera. Sin
        # ``select_related``: Postgres no admite FOR UPDATE sobre el lado
        # nullable del JOIN con ``colores``.
        with transaction.atomic():
            detalle = (
                _detalles_especiales_qs()
                .select_for_update()
                .filter(pedido=pedido, pk=pedido_detalle_id)
                .first()
            )
            if detalle is None:
                raise ValidationError({
                    'pedido_detalle_id': 'No es una línea de producción especial de este pedido.'
                })

            # El alta es incremental: un reintento sólo genera SKU para las
            # tallas con cantidad que aún no tienen variante (talla en 0 durante
            # el primer alta o agregada después con editar-mesa-control). Antes
            # que cualquier validación de color: si no falta ninguna, la línea
            # ya no admite otra alta.
            tallas_con_variante = set(
                VarianteProductoProduccion.objects.filter(pedido_detalle=detalle)
                .values_list('talla_id', flat=True)
            )
            if tallas_con_variante and not (
                PedidoDetalleTalla.objects.filter(pedido_detalle=detalle, cantidad__gt=0)
                .exclude(talla_id__in=tallas_con_variante)
                .exists()
            ):
                raise ValidationError(YA_TIENE_SKU)

            color_body = serializer.validated_data.get('color')
            color = detalle.color
            asignar_color = color is None
            if asignar_color:
                # El color lo aporta el body: debe existir activo y con código.
                if color_body is None:
                    raise ValidationError({
                        'color': 'La línea no tiene color: envía `color` para generar el SKU.'
                    })
                if not color_body.activo:
                    raise ValidationError({'color': 'El color seleccionado está inactivo.'})
                if not color_body.codigo:
                    raise ValidationError({
                        'color': 'El color seleccionado no tiene código para generar el SKU.'
                    })
                color = color_body
            else:
                # Manda el color de la línea (lo capturó ventas): el body sólo
                # puede repetirlo, aunque hoy esté inactivo, nunca reemplazarlo.
                if color_body is not None and color_body.pk != color.pk:
                    raise ValidationError({
                        'color': 'La línea ya tiene otro color; omite `color` o envía el mismo.'
                    })
                if not color.codigo:
                    raise ValidationError({
                        'pedido_detalle_id': (
                            'El color de la línea no tiene código para generar el SKU; '
                            'complétalo en el catálogo de colores.'
                        )
                    })

            tallas = list(
                PedidoDetalleTalla.objects.filter(pedido_detalle=detalle, cantidad__gt=0)
                .exclude(talla_id__in=tallas_con_variante)
                .select_related("talla")
            )
            if not tallas:
                raise ValidationError({'pedido_detalle_id': 'La línea no tiene tallas con cantidad.'})

            insumos_por_talla = _insumos_por_talla(detalle, detalles_bom, tallas)

            alta_catalogo = serializer.validated_data.get('alta_catalogo', False)
            if alta_catalogo:
                categoria = _categoria_para_alta(pedido, detalle, [dt.talla for dt in tallas])

            # ``producto_nombre_externo`` admite más caracteres que ``nombre`` de la
            # variante y Postgres no trunca solo (DataError -> 500): se recorta al
            # ``max_length`` del campo. Sólo al recortar se quitan los espacios y
            # separadores que el corte deje colgando; un nombre que cabe se copia
            # tal cual. No lleva sufijo de talla/color: eso lo distingue el SKU.
            max_nombre = VarianteProductoProduccion._meta.get_field('nombre').max_length
            nombre = detalle.producto_nombre_externo or ''
            if len(nombre) > max_nombre:
                nombre = nombre[:max_nombre].rstrip(' -_,;:./|')

            creadas = []
            try:
                # Savepoint propio: si el índice único rechaza una variante, se
                # deshace sólo esto y la transacción externa sigue utilizable.
                with transaction.atomic():
                    if asignar_color:
                        detalle.color = color
                        detalle.save(update_fields=['color'])
                    if alta_catalogo:
                        producto_catalogo = _crear_producto_catalogo(pedido, detalle, categoria, nombre)
                    for dt in tallas:
                        # Sin ``producto.codigo`` real que usar (es una muestra sin
                        # catálogo): el prefijo sale del propio ``pedido_detalle_id``,
                        # ya único, así que el SKU no choca sin pedirle nada al
                        # usuario -- mismo espíritu que el onboarding real
                        # (``ProductoVarianteViewSet.onboarding``), adaptado a que
                        # aquí no hay producto de catálogo del que sacar el código.
                        sku = f"MP{detalle.pk}-{color.codigo}-{dt.talla.nombre}".strip().upper()
                        variante = VarianteProductoProduccion.objects.create(
                            empresa=pedido.empresa,
                            pedido_detalle=detalle,
                            color=color,
                            talla=dt.talla,
                            nombre=nombre,
                            sku=sku,
                            aplica_catalogo=alta_catalogo,
                            producto_base=producto_catalogo if alta_catalogo else None,
                        )
                        bom = ListaMaterialBom.objects.create(
                            empresa=pedido.empresa, variante_produccion=variante
                        )
                        BomDetalle.objects.bulk_create([
                            BomDetalle(bom=bom, **{**detalle_bom, "variante_produccion": variante})
                            for detalle_bom in insumos_por_talla[dt.pk]
                        ])
                        if alta_catalogo:
                            _alta_variante_catalogo(
                                variante, producto_catalogo,
                                dt.precio_unitario if dt.precio_unitario is not None else detalle.precio_unitario,
                            )
                        creadas.append(variante)
            except IntegrityError as exc:
                # Red de seguridad del candado: si aun así otra alta ganó, el
                # índice único (pedido_detalle, talla) rechaza el INSERT. Se
                # responde lo mismo que el chequeo de arriba; cualquier otro
                # error de integridad no se disfraza.
                if 'uq_variante_produccion_pedido_detalle_talla' not in str(exc):
                    raise
                raise ValidationError(YA_TIENE_SKU)

        if creadas:
            from produccion.services.pre_orden_service import sincronizar_pre_orden
            sincronizar_pre_orden(pedido.pk, usuario=request.user)
        return Response(
            VarianteProduccionSerializer(creadas, many=True).data,
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(
        request=AltaCatalogoInputSerializer,
        responses={201: VarianteProduccionSerializer(many=True), 400: OpenApiResponse(description="Validación")},
    )
    @action(detail=True, methods=['post'], url_path='alta-catalogo')
    def alta_catalogo(self, request, pk=None):
        """Alta en catálogo de los SKU de producción que una línea ya tiene
        (generados sin ``alta_catalogo``): un Producto y una variante por
        talla, con el BOM ligado para que salgan en la OP y en inventarios."""
        pedido = self.get_object()
        _require_produccion(request.user)
        if pedido.estatus == Pedido.ESTATUS_CANCELADO:
            raise ValidationError({'pedido': 'El pedido está CANCELADO; no se puede dar de alta en catálogo.'})
        try:
            pedido_detalle_id = int(request.data.get('pedido_detalle_id'))
        except (TypeError, ValueError):
            raise ValidationError({'pedido_detalle_id': 'Requerido.'})
        with transaction.atomic():
            detalle = (
                _detalles_especiales_qs().select_for_update()
                .filter(pedido=pedido, pk=pedido_detalle_id).first()
            )
            if detalle is None:
                raise ValidationError({
                    'pedido_detalle_id': 'No es una línea de producción especial de este pedido.'
                })
            variantes = list(
                variantes_produccion_activas().filter(pedido_detalle=detalle, aplica_catalogo=False)
                .select_related('color', 'talla').order_by('pk')
            )
            if not variantes:
                raise ValidationError({
                    'pedido_detalle_id': 'La línea no tiene SKU de producción pendientes de alta en catálogo.'
                })
            # Línea sin categoría (cotización anterior al campo): la manda el body
            # y queda guardada en la línea.
            categoria_body = request.data.get('categoria_producto')
            if categoria_body not in (None, '') and not _categoria_de_linea(_categorias_de_muestras(pedido), detalle):
                try:
                    detalle.categoria_producto = CategoriaProducto.objects.get(
                        pk=int(categoria_body), empresa_id=pedido.empresa_id
                    )
                except (TypeError, ValueError, CategoriaProducto.DoesNotExist):
                    raise ValidationError({'categoria_producto': 'Categoría no válida.'})
                detalle.save(update_fields=['categoria_producto'])
            categoria = _categoria_para_alta(pedido, detalle, [v.talla for v in variantes])
            producto = _crear_producto_catalogo(pedido, detalle, categoria, variantes[0].nombre)
            precios = dict(
                PedidoDetalleTalla.objects.filter(pedido_detalle=detalle)
                .values_list('talla_id', 'precio_unitario')
            )
            for v in variantes:
                precio = precios.get(v.talla_id)
                _alta_variante_catalogo(v, producto, precio if precio is not None else detalle.precio_unitario)
        return Response(VarianteProduccionSerializer(variantes, many=True).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        parameters=[OpenApiParameter(
            "pedido_detalle_id", OpenApiTypes.INT, required=True,
            description="Línea especial del pedido (`detalles[].id`).",
        )],
        responses={200: ConsumoPorTallaSerializer, 400: OpenApiResponse(description="Validación")},
    )
    @action(detail=True, methods=['get'], url_path='consumo-por-talla')
    def consumo_por_talla(self, request, pk=None):
        """Consumo por talla de una línea que ya tiene SKU: la matriz material ×
        talla del BOM vigente de cada talla, para verlo y corregirlo en la misma
        tira de tallas del alta. Cada talla trae sus OP y si se puede editar."""
        pedido = self.get_object()
        pedido_detalle_id = entero_param(request, 'pedido_detalle_id', positivo=True)
        if pedido_detalle_id is None:
            raise error_de_parametro('pedido_detalle_id', 'Este parámetro es obligatorio.')
        estado = _consumo_de_linea(pedido, _linea_especial(pedido, pedido_detalle_id))
        return Response(ConsumoPorTallaSerializer(_matriz_consumo(estado)).data)

    @extend_schema(
        request=ConsumoPorTallaInputSerializer,
        responses={200: ConsumoPorTallaSerializer, 400: OpenApiResponse(description="Validación")},
    )
    @consumo_por_talla.mapping.patch
    def editar_consumo_por_talla(self, request, pk=None):
        """Corrige el consumo por talla de una línea que ya tiene SKU, con la forma
        de ``cantidad_por_talla`` del alta: por material, solo las tallas que
        cambian (``0`` = el material ya no va en esa talla). Las tallas que ya
        están en una OP no cambian. Recalcula la pre-orden y responde la matriz."""
        pedido = self.get_object()
        _require_produccion(request.user)
        if pedido.estatus == Pedido.ESTATUS_CANCELADO:
            raise ValidationError({'pedido': ['El pedido está CANCELADO; no se puede cambiar su consumo.']})
        if not pedido.activo:
            raise ValidationError({'pedido': ['El pedido está dado de baja; no se puede cambiar su consumo.']})
        serializer = ConsumoPorTallaInputSerializer(
            data=request.data, context={**self.get_serializer_context(), 'pedido': pedido}
        )
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            # Mismo candado que ``crear-op`` y la pre-orden: una OP que nace al mismo
            # tiempo espera, y la talla que ya entró a una OP no se edita.
            Pedido.objects.select_for_update().filter(pk=pedido.pk).values_list('pk', flat=True).first()
            detalle = _linea_especial(pedido, serializer.validated_data['pedido_detalle_id'])
            estado = _consumo_de_linea(pedido, detalle)
            borrar, actualizar, crear = _plan_consumo_por_talla(
                estado, serializer.validated_data['materia_prima_detalle']
            )
            if borrar or actualizar or crear:
                if borrar:
                    BomDetalle.objects.filter(pk__in=[r.pk for r in borrar]).delete()
                if actualizar:
                    BomDetalle.objects.bulk_update(actualizar, ['cantidad'])
                if crear:
                    BomDetalle.objects.bulk_create(crear)
                from produccion.services.pre_orden_service import sincronizar_pre_orden
                sincronizar_pre_orden(pedido.pk, usuario=request.user)
                estado = _consumo_de_linea(pedido, detalle)
        return Response(ConsumoPorTallaSerializer(_matriz_consumo(estado)).data)


def _compromiso_pre_orden():
    """``pre_orden_service.compromiso`` como expresión (EC-1046): la
    ``fecha_compromiso`` capturada o, si no hay, la del pedido
    (``rango_fecha_entrega(pedido)[1]``). La del pedido es la gemela SQL de siempre,
    ``rango_fecha_entrega_sql`` (EC-1063: antes se repetía aquí la misma tabla)."""
    from django.db.models import DateField
    from ventas.services.clasificacion_service import rango_fecha_entrega_sql
    return Coalesce(F("fecha_compromiso"), rango_fecha_entrega_sql("pedido__")[1], output_field=DateField())


def _q_pre_orden_urgente():
    """``isUrgentPreOrder`` del frontend como ``Q`` (EC-1046), sobre las anotaciones
    ``fem`` (``_fecha_estimada_material``) y ``compromiso_calc``
    (``_compromiso_pre_orden``): abierta (ni convertida, ni cancelada, ni rechazada)
    y pendiente de aceptar, lista, de vuelta por consumo con faltantes
    (``regreso`` = ``regreso_fecha`` no nula y estatus ``faltan_materiales``) o con
    semáforo rojo. Rojo = ``pre_orden_service.semaforo``: con faltantes, la
    fecha estimada del material pasa del compromiso (las dos conocidas)."""
    E = PreOrdenProduccion.Estatus
    rojo = (
        ~Q(estatus__in=[E.CANCELADA, E.CONVERTIDA]) & Q(materiales_faltantes__gt=0)
        & Q(fem__isnull=False, compromiso_calc__isnull=False, fem__gt=F("compromiso_calc"))
    )
    return ~Q(estatus__in=[E.CONVERTIDA, E.CANCELADA, E.RECHAZADA]) & (
        Q(estatus=E.PENDIENTE_ACEPTAR) | Q(estatus=E.LISTA)
        | Q(regreso_fecha__isnull=False, estatus=E.FALTAN_MATERIALES) | rojo
    )


def _referencia_pre_orden_sql(relleno=False):
    """``pre_orden_service.referencia`` sin el prefijo ``pedido `` (el ``referencia`` de
    la fila): ``Resurtido #id`` o el folio del pedido (su id sin folio). Con
    ``relleno`` (EC-1063, para ordenar) los ids van con ceros a la izquierda, así
    ``Resurtido #9`` queda antes que ``Resurtido #10`` como en la tabla; los folios
    ya ordenan bien por collation."""
    from django.db.models import CharField, Case, When
    from django.db.models.functions import Cast, Concat, LPad, NullIf

    def id_texto(campo):
        texto = Cast(campo, CharField())
        return LPad(texto, 12, Value("0")) if relleno else texto

    return Case(
        When(origen=PreOrdenProduccion.Origen.RESURTIDO, then=Concat(Value("Resurtido #"), id_texto("pk"))),
        default=Coalesce(NullIf("pedido__folio", Value("")), id_texto("pedido_id")),
        output_field=CharField(),
    )


def _estatus_display_pre_orden_sql():
    """``estatus_display`` de la fila (la etiqueta de ``PreOrdenProduccion.Estatus``)."""
    from django.db.models import CharField, Case, When
    return Case(
        *[When(estatus=valor, then=Value(etiqueta)) for valor, etiqueta in PreOrdenProduccion.Estatus.choices],
        default=Value(""), output_field=CharField(),
    )


def _origen_pre_orden_param(request):
    """``?origen=pedido`` o ``?origen=pedido,resurtido`` → lista; vacío → ``None``. Un
    valor fuera de ``PreOrdenProduccion.Origen`` → 400 (#1749), en el listado y
    ``resumen-estatus/``, como ``?estatus=`` (#1736)."""
    valor = (request.query_params.get("origen") or "").strip()
    if not valor:
        return None
    lista = [o.strip() for o in valor.split(",") if o.strip()]
    validos = PreOrdenProduccion.Origen.values
    if not lista or any(o not in validos for o in lista):
        raise error_de_parametro("origen", f"Origen inexistente. Válidos: {', '.join(validos)}.")
    return lista


def _filtrar_busqueda_pre_ordenes(request, qs):
    """``?search=`` de pre-órdenes (EC-1046): contiene, sin distinguir mayúsculas,
    en lo que busca la tabla del frontend: la referencia (``Resurtido #id`` o el
    folio del pedido, o su id sin folio), el cliente del pedido, el estatus como
    se muestra (``estatus_display``) y el folio de su OP."""
    texto = q_param(request, "search")
    if not texto:
        return qs
    return qs.alias(
        referencia_busqueda=_referencia_pre_orden_sql(), estatus_busqueda=_estatus_display_pre_orden_sql(),
    ).filter(
        Q(referencia_busqueda__icontains=texto) | Q(pedido__cliente_nombre__icontains=texto)
        | Q(estatus_busqueda__icontains=texto) | Q(op__folio_op__icontains=texto)
    )


@extend_schema_view(list=extend_schema(parameters=[
    OpenApiParameter("estatus", OpenApiTypes.STR, description=(
        "Uno o varios separados por coma (`lista,en_compra`). Un valor fuera de "
        "`PreOrdenProduccion.Estatus` → 400 (#1736).")),
    OpenApiParameter("urgente", OpenApiTypes.BOOL, description=(
        "EC-1046: `true`: solo las urgentes (pestaña \"Urgentes\": abiertas y pendientes de aceptar, listas, "
        "de vuelta por consumo con faltantes o con semáforo rojo); `false`: las demás. Otro valor → 400.")),
    OpenApiParameter("search", OpenApiTypes.STR, description=(
        "EC-1046: contiene, sin distinguir mayúsculas: referencia (folio del pedido o `Resurtido #id`), "
        "cliente del pedido, estatus (`estatus_display`) o folio de la OP. Byte nulo → 400.")),
    OpenApiParameter("origen", OpenApiTypes.STR, description=(
        "`pedido`, `resurtido` o ambos separados por coma. Otro valor → 400 (#1749).")),
    OpenApiParameter("pedido", OpenApiTypes.INT, description="Pre-órdenes del pedido. No entero → 400."),
    OpenApiParameter("ordering", OpenApiTypes.STR, description=(
        "EC-1063: columnas separadas por coma, `-` para descendente: `referencia` (los ids de "
        "`Resurtido #id` en orden numérico), `cliente_nombre`, `estatus_display`, `semaforo` (rojo, "
        "amarillo, verde, sin semáforo), `fecha_compromiso`, `fecha_estimada_material`, "
        "`materiales_faltantes`, `dias_en_estatus`, `piezas_total`, `op_folio`, `estatus`, `pedido__folio`, "
        "`op__folio_op`, `sucursal__nombre`. Nulos al final y desempate `-id`. Otro nombre → 400. Un "
        "parámetro que el listado no soporta también → 400 (`parametros`).")),
]))
class PreOrdenProduccionViewSet(ListadoEstrictoMixin, ListadoPaginableMixin, mixins.ListModelMixin,
                                mixins.RetrieveModelMixin, GenericViewSet):
    """Pre-órdenes de producción de Fabricación especial (``pre_orden_service``).

    Alcance: ``user.empresa`` (superusuario incluido), sin acotar por sucursal:
    acotarla es una decisión de negocio aparte (EC-1046), y los pedidos especiales,
    su ``pre_orden`` y los avisos de ``pre_orden_service`` tampoco lo hacen.
    Lectura con ``C-PRODUCCION-OP``, el código de su ruta en el frontend (EC-1046),
    también en ``disponibilidad/``, que es una lectura aunque vaya por POST.
    Filtros del listado: ``?pedido=``, ``?estatus=``. El detalle recalcula el
    estatus con la existencia de hoy (no se aparta material).
    """

    permission_classes = [IsAuthenticated, LecturaPorCodigo]
    # EC-1046: el código de la ruta ``/manufacturing/pre-orders`` (crear OP), en
    # todas las lecturas; antes bastaba con estar autenticado.
    codigos_lectura = _lectura(
        CODIGOS_PRODUCCION_ALTA_OP, "historial", "catalogo_resurtido", "resumen_estatus", "disponibilidad",
    )
    # EC-1063: listado estricto y ``?ordering=`` por las columnas de la tabla.
    filter_backends = [DjangoFilterBackend, BusquedaSoloListadoFilter, OrdenamientoDeVista]
    parametros_listado = frozenset({
        "pedido", "estatus", "origen", "urgente", "search", "ordering", "limit", "offset",
    })
    ordering_fields = [
        "referencia", "cliente_nombre", "estatus_display", "semaforo", "fecha_compromiso",
        "fecha_estimada_material", "materiales_faltantes", "dias_en_estatus", "piezas_total", "op_folio",
        # Los de siempre que ya ordenaban.
        "estatus", "pedido__folio", "op__folio_op", "sucursal__nombre",
    ]
    ordering_rutas = {
        "referencia": "orden_referencia",
        "cliente_nombre": "pedido__cliente_nombre",
        "estatus_display": "orden_estatus_display",
        "semaforo": "orden_semaforo",
        "fecha_compromiso": "orden_compromiso",
        "fecha_estimada_material": "fem",
        "dias_en_estatus": "orden_desde",
        "op_folio": "op__folio_op",
    }
    # Más días en el estatus = el estatus empezó antes.
    ordering_invertidas = ("orden_desde",)

    def get_ordering_anotaciones(self, request):
        from django.db.models.functions import TruncDate
        from produccion.services.pre_orden_service import semaforo_rango_sql
        return {
            "orden_referencia": _referencia_pre_orden_sql(relleno=True),
            "orden_estatus_display": _estatus_display_pre_orden_sql(),
            # ``fem`` ya viene anotada en el listado.
            "orden_semaforo": semaforo_rango_sql(F("fem"), _compromiso_pre_orden()),
            "orden_compromiso": _compromiso_pre_orden(),
            # ``dias_en_estatus`` = hoy − día local de ``estatus_desde`` (o ``created_at``).
            "orden_desde": TruncDate(Coalesce("estatus_desde", "created_at")),
        }


    def get_serializer_class(self):
        from produccion.api.serializers import PreOrdenProduccionDetailSerializer, PreOrdenProduccionListSerializer
        return PreOrdenProduccionListSerializer if self.action == "list" else PreOrdenProduccionDetailSerializer

    def get_queryset(self):
        from django.db.models import BooleanField, Case, DecimalField, When
        empresa = getattr(self.request.user, "empresa", None)
        if empresa is None:
            return PreOrdenProduccion.objects.none()
        # ``?origen=`` filtra (y se valida) sólo en el listado y ``resumen-estatus/``;
        # el detalle y las acciones lo ignoran, como antes (#1749).
        origen = (_origen_pre_orden_param(self.request)
                  if self.action in ("list", "resumen_estatus") else None)
        if self.action == "resumen_estatus":
            # EC-1046: conteos por estatus y urgentes, con los filtros del listado
            # salvo ``estatus``; solo lo que piden la agrupación y el semáforo.
            qs = PreOrdenProduccion.objects.filter(empresa=empresa)
            if origen:
                qs = qs.filter(origen__in=origen)
            pedido = entero_param(self.request, "pedido")
            if pedido is not None:
                qs = qs.filter(pedido_id=pedido)
            return _filtrar_busqueda_pre_ordenes(self.request, qs)
        piezas = (
            PreOrdenProduccionDetalle.objects.filter(pre_orden_id=OuterRef("pk")).order_by()
            .values("pre_orden_id").annotate(t=Sum("cantidad")).values("t")[:1]
        )
        tallas = (
            PreOrdenProduccionDetalle.objects.filter(pre_orden_id=OuterRef("pk")).order_by()
            .values("pre_orden_id").annotate(n=Count("pk")).values("n")[:1]
        )
        qs = (
            PreOrdenProduccion.objects.filter(empresa=empresa).select_related("pedido", "op", "usuario_confirma", "producto", "sucursal")
            .annotate(
                piezas_total=Coalesce(Subquery(piezas, output_field=DecimalField(max_digits=14, decimal_places=2)), Value(Decimal("0"))),
                tallas_total=Coalesce(Subquery(tallas, output_field=IntegerField()), Value(0)),
                fem=_fecha_estimada_material(OuterRef("pk")),
                # Pedidos ligados al resurtido, en la misma consulta. ``estatus``,
                # ``activo`` y ``sucursal`` son para la vista previa de la omisión
                # (EC-980); el serializer no los expone.
                pedidos_json=ArraySubquery(
                    PreOrdenProduccion.pedidos.through.objects.filter(preordenproduccion_id=OuterRef("pk"))
                    .order_by("pedido_id").values(json=JSONObject(
                        id="pedido_id", folio="pedido__folio", cliente_nombre="pedido__cliente_nombre",
                        estatus="pedido__estatus", activo="pedido__activo", sucursal="pedido__sucursal_id"))
                ),
                # Resurtido cancelado sin registro de omitidos: ¿se convirtió alguna vez?
                # (``op`` es SET_NULL). El CASE solo evalúa el EXISTS en esas filas.
                convertida_alguna_vez=Case(
                    When(origen=PreOrdenProduccion.Origen.RESURTIDO, estatus=PreOrdenProduccion.Estatus.CANCELADA,
                         pedidos_omitidos__isnull=True,
                         then=Exists(PreOrdenEvento.objects.filter(
                             pre_orden_id=OuterRef("pk"), evento=PreOrdenEvento.Evento.OP_CREADA))),
                    default=Value(False), output_field=BooleanField(),
                ),
            )
        )
        if origen and self.action == "list":
            qs = qs.filter(origen__in=origen)
        if self.action == "list":
            pedido = entero_param(self.request, "pedido")
            if pedido is not None:
                qs = qs.filter(pedido_id=pedido)
            estatus_q = (self.request.query_params.get("estatus") or "").strip()
            if estatus_q:
                # Uno o varios separados por coma; uno inexistente es 400 y no
                # ``200 []`` (#1736), como ``estatus_param`` de los demás listados.
                estatus = [e.strip() for e in estatus_q.split(",") if e.strip()]
                validos = PreOrdenProduccion.Estatus.values
                if not estatus or any(e not in validos for e in estatus):
                    raise error_de_parametro(
                        "estatus", f"Estatus inexistente. Válidos: {', '.join(validos)}."
                    )
                qs = qs.filter(estatus__in=estatus)
            # EC-1046, opcionales: ``?urgente=`` (la pestaña "Urgentes") y ``?search=``.
            urgente = booleano_param(self.request, "urgente", None)
            if urgente is not None:
                qs = qs.alias(compromiso_calc=_compromiso_pre_orden())
                qs = qs.filter(_q_pre_orden_urgente()) if urgente else qs.exclude(_q_pre_orden_urgente())
            qs = _filtrar_busqueda_pre_ordenes(self.request, qs)
        elif self.action != "historial":
            from compras.models import NecesidadCompra
            qs = qs.prefetch_related(
                Prefetch("detalles", queryset=PreOrdenProduccionDetalle.objects.select_related(
                    "variante_produccion__talla", "variante_produccion__color",
                    "producto_variante__talla", "producto_variante__color", "producto_variante__producto__unidad_medida",
                    "producto__unidad_medida").order_by("id")),
                Prefetch("detalles__necesidades", queryset=NecesidadCompra.objects.select_related("orden_compra").order_by("id")),
                Prefetch("necesidades", queryset=NecesidadCompra.objects.select_related(
                    # ``producto_variante__color``: el material con su color (``material_nombre``).
                    "producto", "unidad", "pedido", "orden_compra", "producto_variante__color",
                ).order_by("fecha_requerida", "id")),
                "ordenes_compra",
            )
        return qs.order_by("-id")

    def _respuesta(self, pre, mats=None, status_code=status.HTTP_200_OK, extra=None):
        from produccion.services.pre_orden_service import materiales
        pre = self.get_queryset().get(pk=pre.pk)
        mats = materiales(pre) if mats is None else mats
        data = self.get_serializer_class()(pre, context={**self.get_serializer_context(), "materiales": mats}).data
        return Response({**data, **(extra or {})}, status=status_code)

    def retrieve(self, request, *args, **kwargs):
        """Detalle; recalcula al abrir SÓLO si algo cambió (EC-890).

        ``requiere_recalculo`` es lectura pura: si nada cambió (lo normal al
        volver a la pestaña) no se bloquea ni se escribe. Si cambió, se
        recalcula sobre la fila bloqueada (``select_for_update``): dos GET
        simultáneos ya no duplican eventos ni notificaciones, porque el segundo
        espera y encuentra la pre-orden ya al día.
        """
        from produccion.services.pre_orden_service import materiales, recalcular, requiere_recalculo
        pre = self.get_object()
        mats = materiales(pre)
        if not requiere_recalculo(pre, mats):
            data = self.get_serializer(pre, context={**self.get_serializer_context(), "materiales": mats}).data
            return Response(data)
        with transaction.atomic():
            fila = PreOrdenProduccion.objects.select_for_update(of=("self",)).select_related("pedido", "empresa").get(pk=pre.pk)
            recalcular(fila, mats, usuario=request.user)
        return self._respuesta(fila, mats)

    @extend_schema(
        parameters=[
            OpenApiParameter("origen", OpenApiTypes.STR, description="Igual que en el listado (`pedido,resurtido`)."),
            OpenApiParameter("pedido", OpenApiTypes.INT, description="Igual que en el listado."),
            OpenApiParameter("search", OpenApiTypes.STR, description=(
                "Igual que en el listado: referencia, cliente, estatus o folio de la OP.")),
        ],
        responses={200: OpenApiTypes.OBJECT},
        description=(
            "EC-1046: pre-órdenes por `estatus` (todas las opciones, con su etiqueta) y cuántas de "
            "ellas son urgentes (la pestaña \"Urgentes\": `?urgente=true` del listado), más el total, "
            "con los filtros del listado salvo `estatus`: `{total: {pre_ordenes, urgentes}, "
            "por_estatus: [{estatus, estatus_display, pre_ordenes, urgentes}]}`. Una consulta. "
            "Parámetro no soportado (incluido `estatus`) → 400. Los badges salen de aquí: `resumen/` "
            "se retiró (#1784)."
        ),
    )
    @action(detail=False, methods=["get"], url_path="resumen-estatus")
    def resumen_estatus(self, request):
        validar_parametros(request, {"origen", "pedido", "search"})
        queryset = self.get_queryset().alias(
            fem=_fecha_estimada_material(OuterRef("pk")), compromiso_calc=_compromiso_pre_orden(),
        )
        return Response(_resumen_por_estatus(
            queryset, "estatus", PreOrdenProduccion.Estatus.choices, clave="pre_ordenes",
            condiciones={"urgentes": _q_pre_orden_urgente()},
        ))

    @action(detail=True, methods=["get"], url_path="historial")
    def historial(self, request, pk=None):
        """Línea de tiempo: ``[{fecha, evento, evento_display, usuario, descripcion}]``."""
        from produccion.api.serializers import PreOrdenEventoSerializer
        pre = self.get_object()
        eventos = PreOrdenEvento.objects.filter(pre_orden=pre).select_related("usuario").order_by("fecha", "id")
        return Response(PreOrdenEventoSerializer(eventos, many=True).data)

    @action(detail=True, methods=["post"], url_path="confirmar-existencias")
    def confirmar_existencias(self, request, pk=None):
        """Almacén confirma existencias. Cada material que falta queda como
        necesidad de compra (``/compras/necesidades/``)."""
        from produccion.services.pre_orden_service import confirmar_existencias
        pre = self.get_object()
        pre, mats, creadas = confirmar_existencias(pre.pk, request.user)
        return self._respuesta(pre, mats, extra={"necesidades_creadas": [n.pk for n in creadas]})

    @action(detail=True, methods=["post"], url_path="crear-op")
    def crear_op(self, request, pk=None):
        """Convierte la pre-orden en OP: body ``{centro_confeccion?, prioridad?}``.
        Solo en "Lista para producir" (se revalida con la existencia de hoy). La
        respuesta trae ``pedidos_omitidos``: pedidos del resurtido que no se ligaron (#1367)."""
        from nucleo.models import UnidadMedida
        from produccion.api.serializers import ligar_pedidos_op
        from produccion.services.pre_orden_service import marcar_convertida, materiales, motivo_omision, recalcular
        pre = self.get_object()
        from ventas.services.retencion_service import mensaje_retenido
        with transaction.atomic():
            # Retención (EC-953) sobre filas bloqueadas, como en ``retener/``: el
            # ``pre.pedido`` y los del resurtido (``pre.pedidos``, que no pasan por
            # ``validate_pedido``). Pedidos ANTES que la pre-orden: el mismo orden que
            # ``cancelar/`` (pedido -> sus pre-órdenes) y EC-574; al revés, un
            # ``cancelar/`` simultáneo se interbloquea con este alta. Los ids se leen
            # sin candado: ``pre.pedido`` y ``pre.pedidos`` solo se fijan al crear la
            # pre-orden (``crear_resurtido`` para el resurtido).
            ligados_ids = list(pre.pedidos.values_list("pk", flat=True))
            bloqueados = list(
                Pedido.objects.select_for_update(of=("self",))
                .filter(pk__in=[pre.pedido_id, *ligados_ids]).order_by("pk")
            )
            pre = PreOrdenProduccion.objects.select_for_update(of=("self",)).select_related("pedido").get(pk=pre.pk)
            recalcular(pre, materiales(pre), usuario=request.user)
            if pre.estatus != PreOrdenProduccion.Estatus.LISTA:
                raise ValidationError({"estatus": f"Solo se convierte en OP una pre-orden Lista para producir (está {pre.get_estatus_display().lower()})."})
            ligados = set(ligados_ids)
            # #1367: un pedido del resurtido cancelado, dado de baja o de otra sucursal no se
            # liga (el resurtido no edita sus pedidos: rechazarlo lo dejaría sin poder
            # convertirse) y la respuesta lo lista en ``pedidos_omitidos``; tampoco cuenta
            # para la retención. ``pre.pedido`` sigue pasando por ``validate_pedido``.
            pedidos_omitidos = []
            for p in bloqueados:
                if p.pk not in ligados or p.pk == pre.pedido_id:
                    continue
                motivo = motivo_omision(p.estatus, p.activo, p.sucursal_id, pre.sucursal_id)
                if motivo:
                    pedidos_omitidos.append({"id": p.pk, "folio": p.folio, "motivo": motivo})
            omitidos = {o["id"] for o in pedidos_omitidos}
            bloqueados = [p for p in bloqueados if p.pk not in omitidos]
            retenido = next((p for p in bloqueados if p.retenido), None)
            if retenido is not None:
                raise ValidationError({"pedido": [mensaje_retenido(retenido)]})
            pedidos_ligados = [p for p in bloqueados if p.pk in ligados]
            pieza = UnidadMedida.objects.filter(clave__iexact="pz").first()
            if pieza is None:
                raise ValidationError({"unidad": "No existe la unidad de medida 'pz'."})
            fabricados = [d for d in pre.detalles.all() if d.tipo_linea == "fabricado"]
            data = {
                "pedido": pre.pedido_id,
                "centro_confeccion": request.data.get("centro_confeccion"),
                "orden_produccion_detalle": [
                    {"variante_produccion_id": d.variante_produccion_id, "pedido_detalle": d.pedido_detalle_id,
                     "cantidad": cantidad_renglon_op(d.cantidad), "unidad": pieza.pk}
                    if d.variante_produccion_id else
                    # Resurtido: una sola OP con todos los SKUs fabricados (los de compra no).
                    {"producto_variante_id": d.producto_variante_id, "cantidad": cantidad_renglon_op(d.cantidad), "unidad": pieza.pk}
                    for d in fabricados
                ],
            }
            if request.data.get("prioridad") not in (None, ""):
                data["prioridad"] = request.data.get("prioridad")
            vista = OrdenProduccionViewSet(request=request, format_kwarg=None, action="create")
            try:
                respuesta = vista._crear_op_desde_request(
                    request, data=data, sucursal=pre.sucursal,
                    # Los pedidos del resurtido van directo a la OP, revisados arriba (no son
                    # pedidos de muestra: no pasan por ``_validar_pedido``).
                    post_crear=lambda op: (marcar_convertida(pre, op, request.user, pedidos_omitidos),
                                           ligar_pedidos_op(op, pedidos_ligados)),
                )
            except ValidationError as exc:
                # ``detail`` se asigna directo: ``ValidationError(dict)`` volvería texto
                # el número de ``renglon`` (#1626).
                error = ValidationError()
                error.detail = _errores_con_renglon(exc.detail, fabricados)
                raise error
        if respuesta.status_code != status.HTTP_201_CREATED:
            return respuesta
        return Response({**respuesta.data, "pre_orden": pre.pk, "estatus": pre.estatus,
                         "pedidos_omitidos": pedidos_omitidos}, status=status.HTTP_201_CREATED)

    def _resolver_variantes(self, empresa, lineas_in):
        """Cada renglón trae ``variante`` (id), ``sku`` o ``producto`` (id, para
        productos sin variante). Devuelve ``(items_por_renglon, errores)`` con
        ``ProductoVariante`` o ``Producto``; 3 consultas para toda la lista.

        Solo variantes activas de un producto activo, la regla de
        ``catalogo-resurtido``: la de un producto dado de baja da "Producto dado de
        baja." en su renglón (#1725), con el producto que ya trae la consulta."""
        from catalogo.models import Producto, ProductoVariante
        ids, skus, prods = set(), set(), set()
        for t in lineas_in:
            if not isinstance(t, dict):
                continue
            if str(t.get("variante") or "").isdigit():
                ids.add(int(t["variante"]))
            elif t.get("sku"):
                skus.add(str(t["sku"]).strip())
            elif str(t.get("producto") or "").isdigit():
                prods.add(int(t["producto"]))
        base = ProductoVariante.objects.filter(empresa=empresa, activo=True).select_related("producto__tipo", "producto__unidad_medida")
        por_id = {v.pk: v for v in base.filter(pk__in=ids)} if ids else {}
        por_sku = defaultdict(list)
        if skus:
            for v in base.filter(sku__in=skus):
                por_sku[v.sku].append(v)
        por_prod = {}
        if prods:
            por_prod = {
                p.pk: p for p in Producto.objects.filter(pk__in=prods, empresa=empresa, activo=True)
                .select_related("tipo", "unidad_medida").annotate(n_var=Count("variantes", filter=Q(variantes__activo=True)))
            }
        out, errs = [], [{} for _ in lineas_in]
        for i, t in enumerate(lineas_in):
            v = None
            if not isinstance(t, dict):
                errs[i]["variante"] = "Renglón inválido."
            elif str(t.get("variante") or "").isdigit():
                v = por_id.get(int(t["variante"]))
                if v is None:
                    errs[i]["variante"] = "Variante no encontrada."
                elif not v.producto.activo:
                    errs[i]["variante"], v = "Producto dado de baja.", None
            elif t.get("sku"):
                encontradas = por_sku.get(str(t["sku"]).strip(), [])
                if len(encontradas) == 1:
                    v = encontradas[0]
                    if not v.producto.activo:
                        errs[i]["sku"], v = "Producto dado de baja.", None
                else:
                    errs[i]["sku"] = "SKU no encontrado." if not encontradas else "SKU repetido en el catálogo; usa la variante."
            elif str(t.get("producto") or "").isdigit():
                v = por_prod.get(int(t["producto"]))
                if v is None:
                    errs[i]["producto"] = "Producto no encontrado."
            else:
                errs[i]["variante"] = "Indica variante, sku o producto."
            out.append(v)
        return out, errs

    @action(detail=False, methods=["get"], url_path="catalogo-resurtido")
    def catalogo_resurtido(self, request):
        """Buscador paginado para el alta de resurtido: ``?q=`` (del producto: nombre,
        código, clave Proscai o descripción; de sus variantes activas: SKU o clave
        Proscai; o el SKU de producción de una muestra dada de alta en catálogo,
        EC-1130), ``?tipo=MP,PT,COMPRAS``, ``?limit=`` (50, tope 200)
        y ``?offset=``. Un renglón por producto con sus variantes activas y el
        ``tipo_linea`` de cada una (``fabricado``/``compra``/``null``). 4 consultas.

        ``?skus=`` (separados por coma, punto y coma o cualquier espacio en blanco,
        incluido el salto de línea; hasta 200 distintos, más → 400) resuelve de una
        vez los SKU pegados de Excel, sin bajar el catálogo: cada producto trae solo
        esas variantes (SKU exacto, variante activa de un producto activo de la
        empresa), y ``no_encontrados`` lista los que no casan en ninguna página.

        ``?tipo_linea=fabricado|compra`` (#1727, opcional) deja solo los productos con
        alguna línea de ese tipo, antes de contar y paginar: ``fabricado``, alguna de
        sus variantes listadas tiene BOM; ``compra``, el producto es de compra. La
        regla es la de ``tipo_linea``. Las variantes de cada producto no se filtran
        (cada una trae su ``tipo_linea``). Otro valor → 400."""
        from catalogo.models import Producto, ProductoVariante, VarianteProductoProduccion
        from produccion.services.pre_orden_service import (
            boms_que_fabrican, clasificar_variantes, es_comprable, q_producto_comprable,
        )
        empresa = getattr(request.user, "empresa", None)
        if empresa is None:
            return Response({"count": 0, "results": []})
        p = request.query_params
        qs = Producto.objects.filter(empresa=empresa, activo=True)
        tipos = [t.strip().upper() for t in (p.get("tipo") or "").split(",") if t.strip()]
        if tipos:
            qs = qs.filter(tipo__codigo__in=tipos)
        q = (p.get("q") or "").strip()
        if q:
            # Variantes y SKU de producción en subconsultas sin correlación (``pk IN``),
            # que PostgreSQL resuelve una vez con sus índices trigram; el ``Exists``
            # correlacionado dentro del OR recorría las variantes por producto (~0.3 s
            # con el catálogo oficial, EC-1130). ``pk IN`` no duplica productos.
            busqueda = (
                Q(nombre__icontains=q) | Q(codigo__icontains=q) | Q(cod_proscai__icontains=q)
                | Q(descripcion__icontains=q)
            )
            # Con menos de 3 caracteres pg_trgm no tiene trigramas y las subconsultas
            # recorrerían todas las variantes: solo los campos del producto.
            if len(q) >= 3:
                busqueda |= (
                    Q(pk__in=ProductoVariante.objects.filter(empresa=empresa, activo=True).filter(
                        Q(sku__icontains=q) | Q(cod_proscai__icontains=q)).values("producto_id"))
                    # SKU de producción: el de una muestra promovida a catálogo (la misma
                    # regla que ``sku_produccion`` del catálogo de variantes).
                    | Q(pk__in=VarianteProductoProduccion.objects.filter(
                        empresa=empresa, activo=True, aplica_catalogo=True, producto_base__isnull=False,
                        sku__icontains=q).values("producto_base_id"))
                )
            qs = qs.filter(busqueda)
        skus = list(dict.fromkeys(s for s in re.split(r"[\s,;]+", p.get("skus") or "") if s))
        if len(skus) > 200:
            # Antes se recortaba en silencio y los sobrantes no salían ni en
            # ``no_encontrados`` (#1723).
            raise error_de_parametro("skus", f"Máximo 200 SKUs por consulta (llegaron {len(skus)}).")
        variantes_qs = ProductoVariante.objects.filter(activo=True)
        if skus:
            variantes_qs = variantes_qs.filter(sku__in=skus)
            qs = qs.filter(Exists(variantes_qs.filter(producto_id=OuterRef("pk"))))
        tipo_linea = (p.get("tipo_linea") or "").strip()
        if tipo_linea == "fabricado":
            # #1727: antes de contar; el front descartaba en el cliente los productos sin
            # variantes fabricables y ``count`` prometía filas que no veía.
            qs = qs.filter(Exists(variantes_qs.filter(
                producto_id=OuterRef("pk"), pk__in=boms_que_fabrican(empresa.pk).values("producto_variante_id"),
            )))
        elif tipo_linea == "compra":
            qs = qs.filter(q_producto_comprable())
        elif tipo_linea:
            raise error_de_parametro("tipo_linea", "Tipo de línea inexistente. Válidos: fabricado, compra.")
        try:
            limit = min(max(int(p.get("limit", 200 if skus else 50)), 1), 200)
            offset = max(int(p.get("offset", 0)), 0)
        except ValueError:
            raise error_de_parametro("limit", "limit/offset deben ser enteros.")
        total = qs.count()
        pagina = list(
            qs.select_related("tipo", "unidad_medida").order_by("nombre", "pk")[offset:offset + limit]
            .prefetch_related(Prefetch("variantes", queryset=variantes_qs
                                       .select_related("talla", "color").order_by("sku"), to_attr="vars_activas"))
        )
        variantes = [v for pr in pagina for v in pr.vars_activas]
        for v in variantes:
            v.producto = next(pr for pr in pagina if pr.pk == v.producto_id)
        tipo_var = clasificar_variantes(empresa.pk, variantes)
        resultados = []
        for pr in pagina:
            u = pr.unidad_medida
            resultados.append({
                # ``codigo``: ``cod_proscai`` y, sin él, ``codigo`` (``Producto.clave_material``, #1689).
                "producto": pr.pk, "nombre": pr.nombre, "codigo": pr.clave_material,
                "tipo": pr.tipo.codigo if pr.tipo_id else None,
                "unidad": u.clave if u else None, "unidad_id": pr.unidad_medida_id,
                # Pedir el producto sin variante: solo si es de compra.
                "tipo_linea": "compra" if es_comprable(pr) else None,
                "variantes": [
                    {"id": v.pk, "sku": v.sku, "nombre": v.nombre, "talla": v.talla.nombre if v.talla_id else None,
                     "color": v.color.nombre if v.color_id else None, "tipo_linea": tipo_var.get(v.pk)}
                    for v in pr.vars_activas
                ],
            })
        respuesta = {"count": total, "results": resultados}
        if skus:
            if offset == 0 and total <= limit:
                encontrados = {v.sku for v in variantes}
            else:
                # La página no trae todos los productos: los SKU de otra página
                # existen (#1724). Una consulta más, solo al paginar.
                encontrados = set(
                    variantes_qs.filter(producto__in=qs.values("pk")).values_list("sku", flat=True)
                )
            respuesta["no_encontrados"] = [s for s in skus if s not in encontrados]
        return Response(respuesta)

    def create(self, request, *args, **kwargs):
        """Alta de resurtido de planeación (sin pedido), muchos SKUs de una sucursal:
        ``{origen: "resurtido", sucursal, fecha_compromiso, lineas: [{variante | sku, cantidad}], notas?}``.
        Cada SKU se clasifica: con BOM → fabricado; sin BOM y de compra → compra;
        si no, error en su renglón. La variante de un producto dado de baja también es
        error en su renglón (#1725). Nace en Pendiente de aceptar. Requiere ``C-PRODUCCION-OP``."""
        from datetime import date
        from nucleo.models import Sucursal
        from catalogo.models import ProductoVariante
        from produccion.services.pre_orden_service import clasificar_variantes, crear_resurtido, es_comprable
        user = request.user
        empresa = getattr(user, "empresa", None)
        if empresa is None:
            raise ValidationError({"empresa": "El usuario no tiene una empresa asignada."})
        if not user.tiene_permiso("C-PRODUCCION-OP"):
            raise PermissionDenied("No tienes permiso para crear pre-órdenes de resurtido (C-PRODUCCION-OP).")
        d = request.data
        if d.get("origen", "resurtido") != "resurtido":
            raise ValidationError({"origen": "El alta manual solo es para resurtido; las de pedido nacen solas con el BOM."})
        errores = {}
        sucursal = Sucursal.objects.filter(pk=d.get("sucursal"), empresa=empresa).first() if str(d.get("sucursal") or "").isdigit() else None
        if sucursal is None:
            errores["sucursal"] = "Sucursal no válida."
        fecha = None
        try:
            fecha = date.fromisoformat(str(d.get("fecha_compromiso")))
        except (TypeError, ValueError):
            errores["fecha_compromiso"] = "Fecha compromiso requerida (AAAA-MM-DD)."
        if fecha and fecha < timezone.localdate():
            errores["fecha_compromiso"] = "La fecha compromiso no puede ser pasada."
        lineas_in = d.get("lineas") or d.get("tallas") or []
        # La llave del error es la que mandó el cliente (``tallas`` es alias de ``lineas``).
        campo_lineas = "tallas" if not d.get("lineas") and d.get("tallas") else "lineas"
        if not isinstance(lineas_in, list) or not lineas_in:
            errores[campo_lineas] = ["Indica al menos un SKU."]
        if errores:
            raise ValidationError(errores)
        variantes, errs = self._resolver_variantes(empresa, lineas_in)
        tipos = clasificar_variantes(empresa.pk, [v for v in variantes if isinstance(v, ProductoVariante)])
        vistos, lineas = {}, []
        for i, (t, v) in enumerate(zip(lineas_in, variantes)):
            try:
                cant = Decimal(str(t.get("cantidad"))) if isinstance(t, dict) else None
            except Exception:
                cant = None
            if cant is None or cant <= 0:
                errs[i]["cantidad"] = "La cantidad debe ser mayor a 0."
            tipo = None
            if isinstance(v, ProductoVariante):
                llave, campo, nombre = ("v", v.pk), "variante", v.sku
                tipo = tipos.get(v.pk)
                if tipo is None:
                    errs[i][campo] = f"{nombre}: no tiene BOM y no es de compra."
            elif v is not None:  # producto sin variante
                llave, campo, nombre = ("p", v.pk), "producto", v.nombre
                if v.n_var and not es_comprable(v):
                    errs[i][campo] = f"{nombre} tiene variantes: elige la variante (talla/color)."
                elif es_comprable(v):
                    tipo = "compra"
                else:
                    errs[i][campo] = f"{nombre}: no tiene BOM y no es de compra."
            if v is not None:
                if llave in vistos:
                    errs[i][campo] = f"Renglón repetido (renglón {vistos[llave] + 1})."
                vistos.setdefault(llave, i)
                if tipo == "fabricado" and cant is not None and cant != cant.to_integral_value():
                    errs[i]["cantidad"] = "Las piezas a fabricar van en enteros."
                if cant is not None and cant.as_tuple().exponent < -4:
                    errs[i]["cantidad"] = "Máximo 4 decimales."
            if not errs[i]:
                lineas.append((v, cant, tipo))
        if any(errs):
            # #1590: solo los renglones con error, por su índice, como DRF 3.18.
            raise ValidationError({campo_lineas: errores_por_renglon(errs)})
        pedidos = []
        pedidos_in = d.get("pedidos") or []
        if pedidos_in:
            from ventas.models import Pedido
            try:
                pids = {int(x) for x in pedidos_in}
            except (TypeError, ValueError):
                raise ValidationError({"pedidos": "Lista de ids de pedidos."})
            # Misma regla que ``crear-op`` al ligarlos a la OP (#1367): de la sucursal del
            # resurtido, activos y no cancelados.
            pedidos = list(Pedido.objects.filter(pk__in=pids, empresa=empresa, sucursal=sucursal, activo=True)
                           .exclude(estatus=Pedido.ESTATUS_CANCELADO))
            if len(pedidos) != len(pids):
                faltan = sorted(pids - {p.pk for p in pedidos})
                raise ValidationError({"pedidos": (
                    "Pedido(s) no encontrado(s), cancelado(s), dado(s) de baja o de otra sucursal: "
                    f"{', '.join(map(str, faltan))}."
                )})
        pre = crear_resurtido(user, sucursal, lineas, fecha, d.get("notas") or "", pedidos)
        return self._respuesta(pre, status_code=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"], url_path="aceptar")
    def aceptar(self, request, pk=None):
        """Producción acepta el resurtido (Pendiente de aceptar → Pendiente de validar)."""
        from produccion.services.pre_orden_service import aceptar
        return self._respuesta(aceptar(self.get_object().pk, request.user))

    @action(detail=True, methods=["post"], url_path="rechazar")
    def rechazar(self, request, pk=None):
        """Producción rechaza el resurtido: ``{motivo}``; avisa a quien lo creó."""
        from produccion.services.pre_orden_service import rechazar
        return self._respuesta(rechazar(self.get_object().pk, request.user, request.data.get("motivo")))

    @action(detail=False, methods=["post"], url_path="disponibilidad")
    def disponibilidad(self, request):
        """``{sucursal, variantes: [ids]}`` → una fila por variante con existencia,
        por_fabricar, por_comprar, comprometido y disponible. 5 consultas."""
        from catalogo.models import ProductoVariante
        from nucleo.models import Sucursal
        from produccion.services.pre_orden_service import disponibilidad
        empresa = getattr(request.user, "empresa", None)
        if empresa is None:
            return Response([])
        suc = request.data.get("sucursal")
        if not str(suc or "").isdigit() or not Sucursal.objects.filter(pk=suc, empresa=empresa).exists():
            raise ValidationError({"sucursal": "Sucursal no válida."})
        try:
            ids = [int(x) for x in (request.data.get("variantes") or [])]
        except (TypeError, ValueError):
            raise ValidationError({"variantes": "Lista de ids de variantes."})
        try:
            pids = [int(x) for x in (request.data.get("productos") or [])]
        except (TypeError, ValueError):
            raise ValidationError({"productos": "Lista de ids de productos."})
        from catalogo.models import Producto
        from produccion.services.pre_orden_service import disponibilidad_productos
        validas = dict(ProductoVariante.objects.filter(pk__in=ids, empresa=empresa).values_list("pk", "sku")) if ids else {}
        datos = disponibilidad(empresa.pk, int(suc), [i for i in ids if i in validas]) if validas else {}
        filas = [
            {"variante": vid, "producto": None, "sku": validas[vid], **{k: float(v) for k, v in datos[vid].items()}}
            for vid in ids if vid in validas
        ]
        if pids:
            # ``sku`` del producto: ``cod_proscai`` y, sin él, ``codigo`` (#1689).
            prods = {pk: Producto.clave_material_de(codigo, cod_proscai)
                     for pk, cod_proscai, codigo in Producto.objects.filter(pk__in=pids, empresa=empresa)
                     .values_list("pk", "cod_proscai", "codigo")}
            dp = disponibilidad_productos(empresa.pk, int(suc), list(prods))
            filas += [
                {"variante": None, "producto": pid, "sku": prods[pid], **{k: float(v) for k, v in dp[pid].items()}}
                for pid in pids if pid in prods
            ]
        return Response(filas)

    @action(detail=True, methods=["post"], url_path="cancelar")
    def cancelar(self, request, pk=None):
        """Cancela: las necesidades pendientes se liberan y las que ya están en
        una OC quedan ``huerfana``."""
        from produccion.services.pre_orden_service import cancelar
        pre = cancelar(self.get_object().pk, request.user)
        return self._respuesta(pre)

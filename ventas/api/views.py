from nucleo.middleware import ip_auditoria
from nucleo.motivo import exigir_largo_motivo
import json
import logging
import operator
from functools import reduce
from itertools import combinations
from decimal import Decimal, ROUND_HALF_UP
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import router, transaction
from django.db.models.deletion import Collector, ProtectedError, RestrictedError
from django.db.models import BooleanField, Count, Exists, ExpressionWrapper, F, OuterRef, Prefetch, Q, Subquery, Sum
from django.db.models.functions import Coalesce, JSONObject
from django.contrib.postgres.expressions import ArraySubquery
from datetime import datetime, time, timedelta
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status, viewsets
from rest_framework.decorators import action
from catalogo.compatibilidad import exigir_compatibilidad, matriz_onboarding
from catalogo.tallas import ordenar_tallas
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError
from rest_framework.fields import ChoiceField
from rest_framework.filters import OrderingFilter
from rest_framework.generics import get_object_or_404
from rest_framework.response import Response
from rest_framework.settings import api_settings
from django.conf import settings

from auditoria.models import AuditoriaEvento
from inventarios.services import costeo
from inventarios.models import (
    ALMACEN_SURTIDO as ALMACEN_PRODUCTO_TERMINADO,
    Existencia,
    MovimientoInventario,
    MovimientoInventarioDetalle,
    TipoMovimiento,
    inventario_reservas,
)
from finanzas.api.idempotencia import (
    PARAMETRO_IDEMPOTENCY_KEY,
    AltaIdempotenteBase,
    CodigoDeErrorEnEncabezadoMixin,
    DocumentoIdempotenteYaNoExiste,
)
from finanzas.api.views import ConcurrencyConflictsAs409Mixin
from finanzas.models import Factura, FacturaDetalle, NotaCreditoDetalle
from finanzas.services.facturama.cfdi_payload import errores_pago_con_cfdi_vigente
from ventas.models import (
    Cotizacion,
    CotizacionComentario,
    CotizacionDetalle,
    CotizacionDetalleTalla,
    CotizacionServicioExtra,
    Pedido,
    PedidoDetalle,
    PedidoDetalleTalla,
    PedidoServicioExtra,
    TIPO_PEDIDO_CHOICES,
)

from ventas.api import pedidos_listado
from ventas.api.serializers import (
    CotizacionComentarioSerializer,
    CotizacionSerializer,
    CotizacionDashboardItemSerializer,
    CotizacionDetalleSerializer,
    CotizacionDetalleWithTallasSerializer,
    CotizacionFullSerializer,
    CotizacionDelPedidoSerializer,
    PedidoSerializer,
    PedidoListSerializer,
    PedidoDetalleSerializer,
    PedidoDetalleTallaSerializer,
    PedidoDetalleWithTallasSerializer,
    CotizacionOnboardingCreateSerializer,
    PedidoMesaControlUpdateSerializer,
    PedidoProgramarSerializer,
    errores_montos_guardados,
)

from nucleo.kpis import entero_estricto, entero_param, rango_fechas, validar_parametros, vacio
from nucleo.listados import PaginacionOpcionalLimitOffset, estatus_param
from ventas.services import subtotales
from ventas.services.retencion_service import registrar_bitacora, retenido_por_nombre
from nucleo.models import SerieFolio, Empresa
from ventas.api import cotizaciones_listado
from notificaciones.services.notificacion_service import crear_notificacion_usuario
from produccion.models import (
    OrdenProduccionDetalle,
    OrdenesBordado,
    OrdenBordadoDetalle,
    OrdenesReflejante,
    OrdenReflejanteDetalle,
    OrdenProduccion,
    OrdenesCorteManga,
    OrdenCorteMangaDetalle,
)
from seguridad.role_identity import (
    CLAVE_DEPARTAMENTO_MESA_CONTROL,
    es_mesa_control,
)

from ventas.scope import (
    alcance_cotizaciones,
    cotizaciones_base,
    pedidos_base,
    pedidos_leibles_q,
    pedidos_visibles,
)
from ventas.utils.helpers import (
    _precios_por_talla,
    _save_cotizacion_detalle,
    _save_servicios_extras,
    _save_pedido_detalle,
    _save_pedido_servicios_extras,
    exigir_color_si_hay_variantes,
    exigir_reflejante_inventario_guardado,
    nombre_para_mostrar,
)
from ventas.services.sku_produccion_service import (
    linea_no_muestra_q,
    es_muestra,
    variante_produccion_de_talla,
    variantes_produccion_activas,
    variantes_produccion_prefetch,
)
from ventas.services.pedido_field_filter_service import (
    CAMPOS_CONTABILIDAD_PEDIDO,
    filtrar_campos_contabilidad_pedido,
    puede_modificar_importes_pedido,
    puede_ver_contabilidad,
    quitar_campos_contabilidad_pedido,
)
from nucleo.permisos import (
    CODIGOS_COTIZACIONES,
    CODIGOS_PEDIDO_NEUTRO,
    CODIGOS_PEDIDOS,
    CODIGOS_PEDIDOS_LISTADO,
    LecturaPorCodigo,
)
from rest_framework.permissions import IsAuthenticated
from nucleo.importes import quitar_montos
from nucleo.scope import exigir_empresa_activa
from nucleo.selectores import id_de_busqueda, ids_de_tokens, q_param
from wms.models import Estado as EstadoWms, Picking, PickingDetalle

logger = logging.getLogger(__name__)
QTY_PRECISION = Decimal("0.0001")
MODO_EDICION_MESA_CONTROL = "estricto_contable_operativo"
PEDIDO_COTIZACION_MIRROR_FIELDS = (
    "sucursal",
    "cliente",
    "moneda",
    "tipo_pedido",
    "recompra",
    "chat_online",
    "pedido_online",
    "prospeccion",
    "recomendacion",
    "amazon",
    "google",
    "publicidad",
    "mercado_libre",
    "redes_sociales",
    "otro",
    "mailing",
    "persona_pagos",
    "correo_facturas",
    "telefono_pagos",
    "oc",
    "forma_pago",
    "metodo_pago",
    "uso_cfdi",
    "anticipo_total",
    "anticipo_parcial",
    "vendedor_autoriza",
    "pago_antes_embarque",
    "por_confirmar",
    "otra_cantidad",
    "monto",
    "empaque_ecologico",
    "embarque_parcial",
    "comentarios_parcialidad",
    "destinatario",
    "empresa_envio",
    "telefono_envio",
    "celular_envio",
    "direccion_envio",
    "colonia_envio",
    "codigo_postal",
    "ciudad_envio",
    "estado_envio",
    "referencias",
    "envio",
    "programa_bordados",
    "bordado_pantalones_extras",
    "bordado_logotipo",
    "serigrafia",
    "reflejante",
    "observaciones",
    "flete",
    "seguros",
    "anticipo",
    "subtotal",
    "descuento_global",
    "ieps",
    "iva",
    "gran_total",
    "clasificacion",
    "programacion_conf",
)


# ``accion_requerida`` de cada tipo de bloqueo de la edición estricta de mesa de
# control (``PedidoViewSet._get_bloqueos_edicion_estricta``).
ACCIONES_BLOQUEO_MESA_CONTROL = {
    "factura_emitida": "Cancelar la factura o emitir la nota de crédito correspondiente antes de editar el pedido.",
    "orden_bordado_activa": "Cancelar y dar de baja la orden de bordado antes de editar el pedido.",
    "orden_reflejante_activa": "Cancelar y dar de baja la orden de reflejante antes de editar el pedido.",
    "orden_corte_manga_activa": "Cancelar y dar de baja la orden de corte de manga antes de editar el pedido.",
    "orden_produccion_activa": "Cancelar y dar de baja la orden de producción antes de editar el pedido.",
    "picking_activo": "Cancelar el picking antes de editar el pedido.",
    "factura_detalle_ligado": "Cancelar la factura y limpiar su detalle antes de editar el pedido.",
    "nota_credito_ligada": "Revisar/cancelar la nota de crédito ligada antes de editar el pedido.",
    "orden_bordado_detalle_ligado": "Dar de baja los renglones de bordado ligados antes de editar el pedido.",
    "orden_reflejante_detalle_ligado": "Dar de baja los renglones de reflejante ligados antes de editar el pedido.",
    "orden_corte_manga_detalle_ligado": "Dar de baja los renglones de corte de manga ligados antes de editar el pedido.",
    "orden_produccion_detalle_ligado": "Dar de baja los renglones de producción ligados antes de editar el pedido.",
    "picking_detalle_ligado": "Cancelar el picking y sus líneas antes de editar el pedido.",
    "reserva_inventario_activa": "Liberar o cancelar las reservas de inventario antes de editar el pedido.",
    "reserva_talla_activa": "Liberar o cancelar las reservas por talla antes de editar el pedido.",
}


_FOTO_CLIENTE = (
    "cliente_razon_social", "cliente_nombre", "cliente_rfc", "cliente_regimen_fiscal_id",
    "cliente_direccion_fiscal", "cliente_colonia", "cliente_codigo_postal", "cliente_ciudad",
    "cliente_estado", "cliente_giro_empresarial",
)


def _vaciar_foto_cliente(pedido):
    """Vacía en memoria la foto del cliente para que ``_snapshot_facturacion*`` la
    vuelva a tomar completa del cliente nuevo (#1127: solo llenaba vacíos)."""
    for campo in _FOTO_CLIENTE:
        setattr(pedido, campo, None)


def _pedido_detalles_prefetch():
    """Prefetch de ``detalles`` (+``tallas``) con las FK que
    ``PedidoDetalleReadSerializer`` resuelve a nombre — un único set de
    consultas, sin N+1 por renglón; misma convención que
    ``PickingViewSet``/``TransferenciaViewSet`` en WMS.
    """
    return Prefetch(
        "detalles",
        queryset=PedidoDetalle.objects.select_related("producto", "color")
        .prefetch_related(
            Prefetch(
                "tallas",
                queryset=PedidoDetalleTalla.objects.select_related(
                    "talla", "variante"
                ).order_by("id"),
            ),
            # ``sku_produccion`` de cada talla (``PedidoDetalleTallaReadSerializer``).
            variantes_produccion_prefetch(),
        )
        .order_by("id"),
    )


def _pedido_servicios_extras_prefetch():
    """Prefetch de ``servicios_extras`` con el orden por ``id`` que antes
    imponía ``PedidoSerializer.get_servicios_extras``.

    El orden vive aquí (no en el serializer) por la misma razón que en
    ``_pedido_detalles_prefetch()``: encadenar ``.order_by()`` sobre una
    relación ya prefetcheada clona el queryset, descarta la caché y vuelve a
    consultar.
    """
    return Prefetch(
        "servicios_extras",
        queryset=PedidoServicioExtra.objects.order_by("id"),
    )


def _cotizacion_detalles_prefetch_qs(cotizacion):
    """Renglones de la cotización con producto/color/categoría y tallas (+talla)
    ya cargados: sirve tanto para copiarlos a un pedido como para serializarlos
    en el snapshot, sin una consulta por renglón/talla."""
    return (
        CotizacionDetalle.objects.filter(cotizacion=cotizacion)
        .select_related("producto", "color", "categoria_producto")
        .prefetch_related(
            Prefetch(
                "tallas",
                queryset=CotizacionDetalleTalla.objects.select_related("talla").order_by("id"),
            )
        )
        .order_by("id")
    )


def _copiar_renglones_cotizacion_a_pedido(cotizacion, pedido, claves_sat_servicios=()):
    """Copia renglones, tallas y servicios extra de ``cotizacion`` a ``pedido``
    con inserciones en lote (``bulk_create``) en vez de un INSERT por fila.

    La cotización no guarda claves SAT de sus servicios: ``claves_sat_servicios``
    trae las ``(sat_prodserv_id, sat_unidad_id)`` que tenía el pedido, por
    posición (orden por ``id``, como ``_save_pedido_servicios_extras``) (EC-791).

    Al final recalcula los importes por renglón (#1121) y el encabezado del pedido
    (#1832): el ``subtotal`` y el ``gran_total`` copiados de la cotización no cuentan."""
    detalles = list(_cotizacion_detalles_prefetch_qs(cotizacion))
    pedido_detalles = PedidoDetalle.objects.bulk_create(
        [
            PedidoDetalle(
                pedido=pedido,
                producto_id=det.producto_id,
                producto_nombre_externo=getattr(det, "producto_nombre_externo", None),
                color_id=getattr(det, "color_id", None),
                categoria_producto_id=getattr(det, "categoria_producto_id", None),
                direccion_envio_cliente_id=getattr(
                    det, "direccion_envio_cliente_id", None
                ),
                precio_lista=det.precio_lista,
                precio_unitario=det.precio_unitario,
                costo_unitario=det.costo_unitario,
                subtotal_linea=det.subtotal_linea,
            )
            for det in detalles
        ]
    )
    tallas = []
    for det, pedido_det in zip(detalles, pedido_detalles):
        for t in det.tallas.all():
            tallas.append(
                PedidoDetalleTalla(
                    pedido_detalle=pedido_det,
                    talla_id=t.talla_id,
                    cantidad=t.cantidad,
                    precio_unitario=t.precio_unitario,
                    subtotal_talla=t.subtotal_talla,
                    lleva_bordado=t.lleva_bordado,
                    bordado_config=t.bordado_config,
                    lleva_reflejante=t.lleva_reflejante,
                    reflejante_config=t.reflejante_config,
                    lleva_corte_manga=t.lleva_corte_manga,
                    corte_manga_config=t.corte_manga_config,
                    lleva_cambio_talla=t.lleva_cambio_talla,
                    cambio_talla_config=t.cambio_talla_config,
                    requiere_produccion=t.requiere_produccion,
                    variante_id=t.variante_id,
                    sku_muestra=t.sku_muestra,
                )
            )
    PedidoDetalleTalla.objects.bulk_create(tallas)
    claves_sat_servicios = list(claves_sat_servicios)
    servicios = []
    for i, s in enumerate(CotizacionServicioExtra.objects.filter(cotizacion=cotizacion).order_by("id")):
        prodserv_id, unidad_id = claves_sat_servicios[i] if i < len(claves_sat_servicios) else (None, None)
        servicios.append(
            PedidoServicioExtra(
                pedido=pedido,
                nombre=s.nombre,
                monto=s.monto,
                cantidad=s.cantidad,
                visible_en_factura=s.visible_en_factura,
                sat_prodserv_id=prodserv_id,
                sat_unidad_id=unidad_id,
            )
        )
    PedidoServicioExtra.objects.bulk_create(servicios)
    subtotales.recalcular_pedido(pedido)  # #1121
    subtotales.recalcular_totales_pedido(pedido)  # #1832


class PedidoConDependencias(APIException):
    status_code = 409
    default_code = "pedido_con_dependencias"

    def __init__(self, dependencias):
        super().__init__({
            "detail": (
                "No se pueden aplicar los cambios: los renglones del pedido ya tienen "
                f"{', '.join(dependencias)}. Cancélalos o elimínalos primero."
            ),
            "dependencias": dependencias,
        })


class PedidoConOcAbiertas(ValidationError):
    """400 de ``pedidos/{id}/cancelar/`` con OC en borrador o por autorizar (EC-973).

    ``ordenes_compra`` es el texto de siempre (el front lo muestra tal cual) y
    ``ordenes_compra_bloqueantes`` la lista ``[{id, folio, estatus}]`` para ligar a
    cada OC. ``detail`` se asigna sin pasar por ``_get_error_details`` de DRF, que
    volvería texto los ids y el estatus y ``"None"`` un folio vacío. Por eso
    ``get_codes``/``get_full_details`` se redefinen: las de DRF piden ``.code`` a
    cada valor y con enteros o ``None`` lanzarían ``AttributeError``."""

    default_code = "ordenes_compra_abiertas"

    def __init__(self, ocs):
        super().__init__()
        etiquetas = ", ".join(o["folio"] or f"#{o['id']}" for o in ocs)
        self.detail = {
            "ordenes_compra": (
                f"Tiene OC en borrador o por autorizar: {etiquetas}. Cancélalas o autorízalas primero."),
            "ordenes_compra_bloqueantes": ocs,
        }

    def get_codes(self):
        return {"ordenes_compra": self.default_code, "ordenes_compra_bloqueantes": self.default_code}

    def get_full_details(self):
        return {
            "ordenes_compra": {"message": self.detail["ordenes_compra"], "code": self.default_code},
            "ordenes_compra_bloqueantes": {
                "message": self.detail["ordenes_compra_bloqueantes"], "code": self.default_code},
        }


class ProgramacionSinExistencia(ValidationError):
    """400 de ``PATCH pedidos/{id}/programar/`` sin existencia suficiente en ALM-00.

    ``programaciones`` es el texto que el diálogo ya muestra y ``existencias`` la lista
    ``[{pedido_detalle_talla_id, pedido_detalle_id, sku, producto, talla, requerido,
    disponible, faltante}]``. Como en ``PedidoConOcAbiertas``, ``detail`` se asigna sin
    ``_get_error_details`` para conservar enteros y ``None``."""

    default_code = "sin_existencia"

    def __init__(self, texto, existencias):
        super().__init__()
        self.detail = {"programaciones": texto, "existencias": existencias}

    def get_codes(self):
        return {"programaciones": self.default_code, "existencias": self.default_code}

    def get_full_details(self):
        return {clave: {"message": valor, "code": self.default_code} for clave, valor in self.detail.items()}


def _objetos_bloqueantes(exc):
    return getattr(exc, "protected_objects", None) or getattr(exc, "restricted_objects", None) or ()


def _etiquetas(objetos_o_modelos):
    modelos = {o if isinstance(o, type) else type(o) for o in objetos_o_modelos}
    return sorted(str(m._meta.verbose_name_plural) for m in modelos)


def _exigir_renglones_sin_dependencias(pedido):
    """409 si borrar los renglones del pedido tocaría algo fuera de ellos mismos.

    Lo decide el ``Collector`` de Django (el mismo que usa ``delete()``): cubre
    cualquier relación, incluidas las que se agreguen después, sin listarlas aquí.
    Incluye los servicios extras, que ``_aplicar_cotizacion_a_pedido`` también
    borra y recrea: una línea de factura ligada (aunque esté cancelada) los
    protege y antes eso daba 500 (EC-790).
    """
    renglones = list(PedidoDetalle.objects.filter(pedido=pedido))
    servicios = list(PedidoServicioExtra.objects.filter(pedido=pedido))
    if not renglones and not servicios:
        return
    collector = Collector(using=router.db_for_write(PedidoDetalle))
    try:
        if renglones:
            collector.collect(renglones)
        if servicios:
            collector.collect(servicios)
    except (ProtectedError, RestrictedError) as exc:
        raise PedidoConDependencias(_etiquetas(_objetos_bloqueantes(exc))) from exc
    propios = {PedidoDetalle, PedidoDetalleTalla, PedidoServicioExtra}
    afectados = {m for m, objs in collector.data.items() if objs and m not in propios}
    afectados |= {qs.model for qs in collector.fast_deletes if qs.model not in propios and qs.exists()}
    afectados |= {
        campo.model
        for (campo, _valor), lotes in collector.field_updates.items()
        if any(lote.exists() if hasattr(lote, "exists") else lote for lote in lotes)
    }
    if afectados:
        raise PedidoConDependencias(_etiquetas(afectados))


def _notificar_vendedor_cambios(cotizacion, pedido_id, *, tipo, titulo, mensaje):
    """Aviso (1 INSERT) al vendedor sobre un cambio de mesa de control en su
    cotización ya autorizada. Llamar dentro de la transacción del flujo."""
    crear_notificacion_usuario(
        empresa=cotizacion.empresa,
        usuario_id=cotizacion.vendedor_id,
        titulo=titulo,
        mensaje=mensaje,
        modulo="ventas",
        tipo=tipo,
        data={"cotizacion_id": cotizacion.id, "pedido_id": pedido_id},
    )


def _texto_comentario(data):
    """``comentario`` del body como texto recortado; ``""`` si falta o es null.

    Un body que no es objeto, o un ``comentario`` que no es texto, responde 400
    (antes se guardaba su repr de Python o fallaba con 500).
    """
    if not hasattr(data, "get"):
        raise ValidationError({"comentario": "El cuerpo debe ser un objeto JSON."})
    valor = data.get("comentario")
    if valor is None:
        return ""
    if not isinstance(valor, str):
        raise ValidationError({"comentario": "El comentario debe ser texto."})
    return valor.strip()


def exigir_mesa_control(user):
    """400 ``{"permiso": ...}`` si ``user`` no es Mesa de Control.

    Lo usan ``CotizacionViewSet`` y ``PedidoViewSet`` como ``_require_mesa_control``
    (antes eran dos copias idénticas). La decisión es ``es_mesa_control``, la misma
    función que alimenta la bandera ``es_mesa_control`` del perfil (EC-944).
    """
    if not es_mesa_control(user):
        raise ValidationError(
            {"permiso": "Acción disponible solo para mesa de control."}
        )


# Los backends globales menos el ``OrderingFilter`` de DRF (EC-619): sin
# ``ordering_fields``, DRF acepta en ``?ordering=`` los ``source`` del serializer,
# que reemplazaban el orden por defecto y daban 500 con los que no son columnas
# (``get_estatus_display``). Su lugar lo toma un ``OrdenamientoEstableFilter`` con
# la lista blanca de cada vista. Tupla: el mismo objeto lo comparten varios ViewSets
# y ninguno debe poder mutarlo.
FILTER_BACKENDS_SIN_ORDERING = tuple(
    backend for backend in api_settings.DEFAULT_FILTER_BACKENDS if not issubclass(backend, OrderingFilter)
)
# Modo servidor de cotizaciones y mesa de control (EC-757): ``?ordering=`` solo con
# la lista blanca ``ordering_fields`` e ``id`` como desempate. Sin el parámetro queda
# el orden fijo de ``get_queryset`` (más reciente primero, EC-619). Los importes de
# cotización no se le ocultan a nadie (el listado y el detalle siempre los traen),
# así que se puede ordenar por ``importe_sin_iva``, agrupado por moneda como el front
# (EC-811, ``OrdenamientoCotizacionesFilter``). La regla de no ordenar por un monto
# que el usuario no ve (#537, #947, EC-784) es de pedidos: ``OrdenamientoPedidosFilter``.
FILTER_BACKENDS_LISTADO = (*FILTER_BACKENDS_SIN_ORDERING, cotizaciones_listado.OrdenamientoCotizacionesFilter)

# Filtros del listado de cotizaciones (``cotizaciones_listado.filtrar``, EC-811): la
# lista vive allá, junto a quien los lee.
PARAMETROS_FILTRO_COTIZACIONES = list(cotizaciones_listado.PARAMETROS_FILTRO_OPENAPI)


# Onboarding de cotización (EC-1044): tope OPCIONAL de productos. Sin
# ``producto_limit``/``limit`` regresa el catálogo completo, como antes; el front
# actual lo llama sin parámetros. Un valor inválido es 400 con la clave del
# parámetro (``entero_estricto``, #1732); el onboarding de OC todavía lo cambia por 20.
def _tope_onboarding(raw, nombre):
    if vacio(raw) or raw in ("all", "ALL"):
        return None
    valor = entero_estricto(raw, nombre, con_signo=True)
    if valor in (0, -1):
        return None
    return max(1, min(valor, 1000))


def _param_onboarding(nombre, descripcion, tipo=OpenApiTypes.STR):
    return OpenApiParameter(nombre, tipo, OpenApiParameter.QUERY, description=descripcion)


PARAMS_ONBOARDING_COTIZACION = [
    _param_onboarding("cliente_q", "Busca clientes por razón social, nombre o RFC."),
    _param_onboarding("cliente_id", "Cliente cuyas `direcciones_envio` se regresan."),
    _param_onboarding("producto_q", (
        "Busca productos por `nombre`, `descripcion`, `cod_proscai` o `codigo` (subcadena, "
        "sin distinguir mayúsculas)."
    )),
    _param_onboarding("producto_limit", (
        "Tope de productos (1–1000; `all`, `0` o `-1`: todos; no entero: 400). Sin él (ni "
        "`limit`), todos. Con más filas, `busqueda.productos_truncado` es `true`. Nunca topa clientes."
    )),
    _param_onboarding("limit", "Alias de `producto_limit` (`producto_limit` manda). No topa clientes."),
    _param_onboarding("producto_ids", (
        "Ids separados por comas (máx. 500): esos productos de la empresa, activos o no y aun "
        "sin variantes activas, sin aplicar `producto_q` ni el tope. Un token inválido: 400. "
        "Presente y vacío (`producto_ids=`): ningún producto."
    )),
    _param_onboarding("solo", (
        "`productos`: sólo `busqueda.productos` y `busqueda.productos_truncado`. `contexto`: todo "
        "lo demás, con `busqueda.productos` vacío y `productos_truncado` en `false`, sin consultar "
        "productos ni variantes; los parámetros de productos (`producto_q`, `producto_limit`, "
        "`limit`, `producto_ids`) se ignoran, también si son inválidos. Otro valor se ignora."
    )),
]


def _recortar_onboarding(qs, tope):
    """Filas de ``qs`` hasta ``tope`` y si quedaron fuera: pide una de más en vez de
    contar todo (como ``*_truncado`` del onboarding de OC, #838)."""
    if tope is None:
        return list(qs), False
    filas = list(qs[: tope + 1])
    return filas[:tope], len(filas) > tope


def _notificar_cambios_solicitados(cotizacion):
    """Aviso a Mesa de Control cuando una cotización autorizada entra a Cambios
    solicitados (5): es quien la resuelve con ``aceptar-cambios`` /
    ``rechazar-cambios`` (#1316). Mismo destinatario que ``enviar-revision``."""
    from notificaciones.services.notificacion_service import crear_notificacion_por_rol

    vendedor = cotizacion.vendedor
    vendedor_nombre = (vendedor.get_full_name() or vendedor.username) if vendedor else "Sistema"
    cliente = cotizacion.cliente
    cliente_nombre = (getattr(cliente, "razon_social", None) or getattr(cliente, "nombre", None)) if cliente else None
    pedido_id = cotizacion.pedidos.order_by("id").values_list("id", flat=True).first()
    crear_notificacion_por_rol(
        empresa=cotizacion.empresa,
        codigo_rol="MESA-DE-CONTROL",
        titulo="Cotización con cambios solicitados",
        mensaje=(
            f"El vendedor {vendedor_nombre} editó la cotización autorizada #{cotizacion.id} "
            f"({cliente_nombre or 'Sin cliente asignado'}): requiere aceptar o rechazar los cambios."
        ),
        modulo="ventas",
        tipo="cotizacion_cambios_solicitados",
        data={
            "cotizacion_id": cotizacion.id,
            "pedido_id": pedido_id,
            "vendedor_id": cotizacion.vendedor_id,
            "vendedor_nombre": vendedor_nombre,
            "cliente_nombre": cliente_nombre,
        },
        clave_departamento=CLAVE_DEPARTAMENTO_MESA_CONTROL,
    )


#: #1948: estatus en que Mesa de Control tiene la cotización y nadie la edita (tampoco un
#: administrador o el superusuario): autorizaría o aceptaría algo distinto de lo que revisó.
COTIZACION_SIN_EDICION = {
    2: (
        "La cotización está en revisión de Mesa de Control y no se puede editar. "
        "Para cambiarla, Mesa de Control debe rechazarla."
    ),
    5: (
        "La cotización tiene cambios pendientes de que Mesa de Control los acepte o los rechace "
        "y no se puede editar."
    ),
}


def exigir_cotizacion_editable(cotizacion, clave):
    """``400`` en ``clave`` si la cotización está en ``COTIZACION_SIN_EDICION``. Se llama con
    la fila ya bloqueada: así no compite con ``enviar-revision`` ni con ``autorizar``."""
    mensaje = COTIZACION_SIN_EDICION.get(cotizacion.estatus)
    if mensaje:
        raise ValidationError({clave: mensaje})


class CotizacionViewSet(
    ConcurrencyConflictsAs409Mixin, CodigoDeErrorEnEncabezadoMixin, AltaIdempotenteBase, viewsets.ModelViewSet,
):
    # #1850: ``Idempotency-Key`` (opcional) solo en ``autorizar/``; la base no envuelve
    # ``create``. Una sola clave para ``/cotizaciones/`` y ``/mesa-control/``: el reintento
    # por cualquiera de las dos rutas responde el pedido ya generado.
    idempotencia_endpoint = "ventas.cotizaciones.autorizar"
    idempotencia_documento = "autorización"
    idempotencia_femenino = True
    # #1020: lecturas con código R-*; el detalle también desde ``/orders/[id]``.
    permission_classes = [IsAuthenticated, LecturaPorCodigo]
    # Lecturas sin código R-* a propósito; cualquier otra no declarada se niega (#1108).
    acciones_sin_codigo = ("onboarding", "comentarios")
    codigos_lectura = {
        "list": CODIGOS_COTIZACIONES,
        "kpis": CODIGOS_COTIZACIONES,
        # #1811: los catálogos de los filtros y el tablero del listado, con su código.
        "opciones": CODIGOS_COTIZACIONES,
        "tablero": CODIGOS_COTIZACIONES,
        "retrieve": CODIGOS_COTIZACIONES + CODIGOS_PEDIDO_NEUTRO,
    }
    queryset = cotizaciones_base()
    serializer_class = CotizacionSerializer
    http_method_names = ["get", "post", "patch"]
    pagination_class = PaginacionOpcionalLimitOffset  # sin ?limit= regresa la lista completa
    ordering_fields = [
        "id", "estatus", "tipo_pedido", "oc", "created_at", "updated_at", "autorizada_at",
        "cliente__nombre", "cliente__razon_social",
        # EC-811: agrupado por moneda, como la columna "Importe sin IVA" del front.
        cotizaciones_listado.CAMPO_ORDEN_IMPORTE,
        # EC-1081: columnas Piezas (sólo en ``list``, donde se anota), Vendedor y Moneda.
        cotizaciones_listado.CAMPO_ORDEN_PIEZAS,
        cotizaciones_listado.CAMPO_ORDEN_VENDEDOR,
        cotizaciones_listado.CAMPO_ORDEN_MONEDA,
    ]
    filter_backends = FILTER_BACKENDS_LISTADO

    def get_serializer_class(self):
        if getattr(self, "action", None) == "list":
            return CotizacionDashboardItemSerializer
        if getattr(self, "action", None) == "retrieve":
            return CotizacionFullSerializer
        return super().get_serializer_class()

    @extend_schema(parameters=PARAMETROS_FILTRO_COTIZACIONES)
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    def get_queryset(self):
        user = self.request.user
        qs = (
            super()
            .get_queryset()
            .select_related("cliente", "sucursal", "moneda", "vendedor")
        )
        # El alcance vive en ``ventas.scope`` para que el buscador global
        # (``/api/v1/search/``) reutilice EXACTAMENTE éste y no una copia que
        # pueda separarse de él. ``con_alcance`` viene de la misma función que
        # acota el queryset: quien no ve nada sale ANTES de ``_apply_filters``,
        # que valida ``?estatus=`` y devolvería 400 donde hoy devuelve ``200 []``.
        qs, con_alcance = alcance_cotizaciones(qs, user)
        if not con_alcance:
            return qs
        return self._apply_filters(qs)

    def create(self, request, *args, **kwargs):
        exigir_empresa_activa(request.user)  # #1036: 400 explícito antes de validar
        return super().create(request, *args, **kwargs)

    def perform_create(self, serializer):
        user = self.request.user
        with transaction.atomic():
            # Hotfix go-live (2D): ``subtotal`` y ``gran_total`` del servidor, no del cliente.
            subtotales.recalcular_totales_cotizacion(serializer.save(empresa=user.empresa, vendedor=user))

    def perform_update(self, serializer):
        user = self.request.user
        empresa = getattr(user, "empresa", None)
        cotizacion = serializer.instance
        if not empresa or cotizacion.empresa_id != empresa.pk:  # superusuario incluido (EC-798)
            raise ValidationError({"cotizacion": "No tienes acceso a esta cotización."})
        if not getattr(user, "is_superuser", False) and not getattr(
            user, "is_admin_empresa", False
        ):
            if cotizacion.vendedor_id and cotizacion.vendedor_id != getattr(
                user, "id", None
            ):
                raise ValidationError(
                    {"cotizacion": "No tienes acceso a esta cotización."}
                )
        edit_minutes = int(getattr(settings, "COTIZACION_EDIT_WINDOW_MINUTES", 30))
        edit_minutes = max(1, edit_minutes)

        with transaction.atomic():
            # #1948: bloqueada y releída. Con lo leído antes, guardar regresaba el estatus de
            # una cotización que otra petición acababa de enviar a revisión.
            cotizacion.refresh_from_db(from_queryset=Cotizacion.objects.select_for_update())
            exigir_cotizacion_editable(cotizacion, "cotizacion")
            entra_a_cambios = cotizacion.estatus == 3 and bool(cotizacion.autorizada_at)
            if entra_a_cambios:
                limite = cotizacion.autorizada_at + timedelta(minutes=edit_minutes)
                if (
                    timezone.now() > limite
                    and not getattr(user, "is_superuser", False)
                    and not getattr(user, "is_admin_empresa", False)
                ):
                    raise ValidationError(
                        {
                            "cotizacion": "La cotización ya no está dentro del periodo permitido para edición."
                        }
                    )
                # Los guarda ``serializer.save()``, que escribe la fila completa.
                cotizacion.estatus = 5
                cotizacion.cambios_solicitados_at = timezone.now()
            # Hotfix go-live (2D). El anticipo contra el total sólo si el PATCH trae montos
            # (EC-571/EC-1084); lo guardado lo revisan enviar-revision y autorizar.
            subtotales.recalcular_totales_cotizacion(
                serializer.save(),
                revisar_anticipo=not subtotales.CAMPOS_QUE_REVISAN_ANTICIPO.isdisjoint(serializer.validated_data),
            )
            if entra_a_cambios:  # #1316: solo al entrar a 5 (desde Autorizada)
                _notificar_cambios_solicitados(cotizacion)

    def _apply_filters(self, qs):
        if getattr(self, "action", None) == "retrieve":
            detalles_qs = CotizacionDetalle.objects.select_related(
                "producto"
            ).prefetch_related(
                Prefetch(
                    "tallas",
                    queryset=CotizacionDetalleTalla.objects.select_related("talla"),
                )
            )
            qs = qs.prefetch_related(
                Prefetch("cotizaciondetalle", queryset=detalles_qs)
            )

        # Los filtros de query param sólo en ``cotizaciones_listado.ACCIONES_FILTRADAS``
        # (el listado y sus acciones agregadas). ``_apply_filters`` se llama desde
        # ``get_queryset()``, así que lo atraviesan TODAS las acciones —incluidas
        # las de detalle, que resuelven por pk vía ``get_object()``—. Sin el guard,
        # un parámetro suelto en una URL de detalle acotaba el queryset del que sale
        # el objeto y devolvía 404 sobre un registro que existe y es visible: en
        # Mesa de Control, ``GET /mesa-control/5/stock-detalle/?estatus=3`` cruzaba
        # el ``estatus__in=[2,5]`` del ViewSet con ``estatus=3`` y no quedaba nada.
        # Las anotaciones del listado van aparte (``_anotar_listado``, sólo donde se
        # serializan filas): los agregados no las necesitan.
        if getattr(self, "action", None) in cotizaciones_listado.ACCIONES_FILTRADAS:
            qs = cotizaciones_listado.filtrar(self.request, qs)

        if getattr(self, "action", None) == "list":
            qs = self._anotar_listado(qs)

        # Orden por defecto: más reciente primero, con ``-id`` como desempate
        # estable (EC-619). ``OrdenamientoCotizacionesFilter`` (EC-757, EC-811) corre después
        # de ``get_queryset`` y solo lo reemplaza con un ``?ordering=`` de la lista
        # blanca ``ordering_fields``, con ``id`` como desempate; un término fuera de
        # ella (``get_*_display``, campos inexistentes) se ignora y queda este orden.
        # ``nulls_last``: ``Cotizacion.created_at`` es NULL-able y las filas
        # anteriores a la migración que lo agregó siguen en NULL; en PostgreSQL
        # un DESC las pondría al principio del listado. El tablero ordena cada
        # columna con el mismo ``ORDEN_POR_DEFECTO`` (EC-811).
        qs = qs.order_by(*cotizaciones_listado.ORDEN_POR_DEFECTO)

        return qs

    @staticmethod
    def _anotar_listado(qs):
        """Anotaciones y columnas de ``CotizacionDashboardItemSerializer``: sólo donde
        se serializan filas del listado (``list`` y las filas de ``tablero/``)."""
        pedido_qs = Pedido.objects.filter(cotizacion_id=OuterRef("pk")).order_by(
            "-id"
        )
        # ``piezas`` va como Subquery correlacionada, no como ``Sum`` sobre
        # el join: un agregado obliga a Django a agrupar por TODAS las
        # columnas seleccionadas, y con el ``select_related`` de
        # ``get_queryset`` eso eran 143 —68 de ``cotizaciones`` + 28 de
        # ``clientes`` + 17 de ``sucursales`` + 9 de ``monedas`` + 21 de
        # ``usuarios``—, entre ellas ``aprobado_snapshot``, un ``jsonb`` que
        # Postgres tiene que hashear por fila para agrupar. Y todo eso sobre
        # el producto cartesiano detalle×talla. La subquery calcula la misma
        # suma aparte: mismo número de queries (1), sin ``GROUP BY``, y sin
        # los dos JOINs multivaluados en la consulta principal.
        #
        # Efecto colateral buscado: al no depender del join, la suma deja de
        # ser sensible a que un filtro futuro añada otra relación
        # multivaluada al queryset —eso habría inflado el ``Sum``—.
        #
        # La subquery vive en ``cotizaciones_listado.anotar_piezas`` (EC-1072); el
        # filtro ``?piezas_min=``/``?piezas_max=`` no la usa (``filtrar_piezas``).
        qs = cotizaciones_listado.anotar_piezas(qs).annotate(
            pedido_id=Subquery(pedido_qs.values("id")[:1]),
            pedido_folio=Subquery(pedido_qs.values("folio")[:1]),
        )
        # Solo las columnas que pinta ``CotizacionDashboardItemSerializer``:
        # sin esto el ``select_related`` traía ~70 columnas por fila (JSONB de
        # ``aprobado_snapshot`` incluido) de cotización, cliente, sucursal,
        # moneda y vendedor (~1.6 MB por listado), y la transferencia pesaba
        # más que la consulta. ``sucursal`` no se pinta: fuera del join.
        qs = qs.select_related(None).select_related("cliente", "moneda", "vendedor").only(
            "id", "estatus", "tipo_pedido", "oc", "uso_cfdi", "gran_total", "iva",
            "autorizada_at", "cambios_solicitados_at", "motivo_rechazo", "created_at", "updated_at",
            "codigo_postal",
            "cliente_id", "cliente__nombre", "cliente__razon_social",
            "moneda_id", "moneda__codigo_iso",
            "vendedor_id", "vendedor__first_name", "vendedor__last_name", "vendedor__email",
        )
        return qs

    def _asignar_folio_pedido(self, pedido, empresa):
        if pedido.folio:
            return
        serie_folio = (
            SerieFolio.objects.select_for_update()
            .filter(
                empresa=empresa,
                sucursal=pedido.sucursal,
                tipo_documento__iexact="PEDIDO",
                activo=True,
            )
            .order_by("id_serie_folio")
            .first()
        )
        if not serie_folio:
            raise ValidationError(
                {
                    "serie_folio": "No hay una Serie/Folio activa configurada para tipo_documento='Pedido' en esta sucursal."
                }
            )
        try:
            folio_formateado, nuevo_consecutivo, anio_actual = (
                serie_folio.get_siguiente_folio()
            )
        except Exception:
            raise ValidationError({"folio": "No se pudo generar el folio del pedido."})
        serie_folio.folio_actual = nuevo_consecutivo
        serie_folio.ultimo_anio = anio_actual
        serie_folio.save(update_fields=["folio_actual", "ultimo_anio", "updated_at"])
        pedido.serie_folio = serie_folio
        pedido.folio = folio_formateado
        pedido.folio_consecutivo = nuevo_consecutivo
        pedido.save(update_fields=["serie_folio", "folio", "folio_consecutivo"])

    def _snapshot_facturacion_pedido(self, pedido):
        try:
            cl = pedido.cliente
        except Exception:
            cl = None
        if not cl:
            return
        updates = {}
        if not pedido.cliente_razon_social:
            updates["cliente_razon_social"] = cl.razon_social
        if not pedido.cliente_nombre:
            updates["cliente_nombre"] = cl.nombre
        if not pedido.cliente_rfc:
            updates["cliente_rfc"] = cl.rfc
        if not pedido.cliente_regimen_fiscal_id and getattr(
            cl, "sat_regimen_fiscal_id", None
        ):
            updates["cliente_regimen_fiscal_id"] = cl.sat_regimen_fiscal_id
        if not pedido.cliente_direccion_fiscal:
            updates["cliente_direccion_fiscal"] = cl.direccion_fiscal
        if not pedido.cliente_colonia:
            updates["cliente_colonia"] = cl.colonia
        if not pedido.cliente_codigo_postal:
            updates["cliente_codigo_postal"] = cl.codigo_postal
        if not pedido.cliente_ciudad:
            updates["cliente_ciudad"] = cl.ciudad
        if not pedido.cliente_estado:
            updates["cliente_estado"] = cl.estado
        if not pedido.cliente_giro_empresarial:
            updates["cliente_giro_empresarial"] = cl.giro_empresarial
        if updates:
            for k, v in updates.items():
                setattr(pedido, k, v)
            pedido.save(update_fields=list(updates.keys()))

    def _snapshot_cotizacion(self, cotizacion_obj):
        detalles_qs = _cotizacion_detalles_prefetch_qs(cotizacion_obj)
        servicios_extras_qs = CotizacionServicioExtra.objects.filter(
            cotizacion=cotizacion_obj
        ).order_by("id")
        cotizacion_data = dict(CotizacionSerializer(cotizacion_obj).data)
        # Sin el snapshot anterior (EC-801): antes cada autorización guardaba el
        # previo dentro del nuevo (hasta 7 niveles, 123 KB). ``rechazar-cambios``
        # nunca lo usó (lo salta al revertir).
        cotizacion_data.pop("aprobado_snapshot", None)
        snapshot = {
            "cotizacion": cotizacion_data,
            "detalles": CotizacionDetalleWithTallasSerializer(
                detalles_qs, many=True
            ).data,
            "servicios_extras": list(
                servicios_extras_qs.values(
                    "nombre", "monto", "cantidad", "visible_en_factura"
                )
            ),
        }
        # `servicios_extras` proviene de `.values("monto")`, que devuelve Decimal
        # crudo, y `aprobado_snapshot` es un JSONField sin encoder: el serializador
        # JSON por defecto no sabe convertir Decimal (ni fechas), por lo que el
        # save() lanzaba "Object of type Decimal is not JSON serializable" (HTTP 500)
        # al autorizar/aceptar-cambios cualquier cotización con servicios extra.
        # Normalizamos todo el snapshot a tipos JSON nativos con DjangoJSONEncoder
        # (Decimal -> str, datetime -> ISO), consistente con cómo DRF ya serializa
        # el resto de importes del snapshot.
        return json.loads(json.dumps(snapshot, cls=DjangoJSONEncoder))

    def _to_decimal_inventory(self, value):
        return Decimal(str(value or 0)).quantize(
            QTY_PRECISION, rounding=ROUND_HALF_UP
        )

    def _build_inventory_plan_from_rows(self, rows, producto_attr, variante_attr, cantidad_attr):
        plan = {}
        for row in rows:
            producto = getattr(row, producto_attr)
            if producto is None:
                continue
            variante = getattr(row, variante_attr)
            cantidad = self._to_decimal_inventory(getattr(row, cantidad_attr))
            key = (
                "variante",
                variante.pk,
            ) if variante else (
                "producto",
                producto.pk,
            )

            if key not in plan:
                plan[key] = {
                    "producto": producto,
                    "producto_id": producto.pk,
                    "producto_variante_id": getattr(variante, "pk", None),
                    "cantidad": Decimal("0.0000"),
                }
            plan[key]["cantidad"] += cantidad

        return list(plan.values())

    def _build_pedido_inventory_plan(self, pedido):
        detalles_talla = (
            PedidoDetalleTalla.objects.filter(
                pedido_detalle__pedido=pedido,
                cantidad__gt=0,
            )
            .select_related("pedido_detalle__producto", "variante")
            .order_by("id")
        )
        plan = {}
        for row in detalles_talla:
            producto = row.pedido_detalle.producto
            if producto is None:
                continue
            variante = row.variante
            cantidad = self._to_decimal_inventory(row.cantidad)
            key = (
                "variante",
                variante.pk,
            ) if variante else (
                "producto",
                producto.pk,
            )

            if key not in plan:
                plan[key] = {
                    "producto": producto,
                    "producto_id": producto.pk,
                    "producto_variante_id": getattr(variante, "pk", None),
                    "cantidad": Decimal("0.0000"),
                }
            plan[key]["cantidad"] += cantidad

        return list(plan.values())

    def _build_cotizacion_inventory_plan(self, cotizacion):
        detalles_talla = (
            CotizacionDetalleTalla.objects.filter(
                cotizacion_detalle__cotizacion=cotizacion,
                cantidad__gt=0,
            )
            .select_related("cotizacion_detalle__producto", "variante")
            .order_by("id")
        )
        plan = {}
        for row in detalles_talla:
            producto = row.cotizacion_detalle.producto
            if producto is None:
                continue
            variante = row.variante
            cantidad = self._to_decimal_inventory(row.cantidad)
            key = (
                "variante",
                variante.pk,
            ) if variante else (
                "producto",
                producto.pk,
            )

            if key not in plan:
                plan[key] = {
                    "producto": producto,
                    "producto_id": producto.pk,
                    "producto_variante_id": getattr(variante, "pk", None),
                    "cantidad": Decimal("0.0000"),
                }
            plan[key]["cantidad"] += cantidad

        return list(plan.values())

    def _compute_inventory_delta(self, current_plan, target_plan):
        current_map = {
            (item["producto_id"], item["producto_variante_id"]): item
            for item in current_plan
        }
        target_map = {
            (item["producto_id"], item["producto_variante_id"]): item
            for item in target_plan
        }
        keys = set(current_map.keys()) | set(target_map.keys())

        salidas = []
        entradas = []
        for key in keys:
            current_item = current_map.get(key)
            target_item = target_map.get(key)
            producto = (
                (target_item or current_item)["producto"]
            )
            delta = self._to_decimal_inventory(
                (target_item or {}).get("cantidad", 0)
            ) - self._to_decimal_inventory(
                (current_item or {}).get("cantidad", 0)
            )
            if delta > 0:
                salidas.append(
                    {
                        "producto": producto,
                        "producto_id": key[0],
                        "producto_variante_id": key[1],
                        "cantidad": delta,
                    }
                )
            elif delta < 0:
                entradas.append(
                    {
                        "producto": producto,
                        "producto_id": key[0],
                        "producto_variante_id": key[1],
                        "cantidad": abs(delta),
                    }
                )
        return salidas, entradas

    def _update_existencia_quantity(self, existencia, nueva_cantidad):
        nueva_cantidad = self._to_decimal_inventory(nueva_cantidad)
        existencia.cantidad = nueva_cantidad
        existencia.stock = max(int(nueva_cantidad), 0)
        existencia.save(update_fields=["cantidad", "stock", "fecha_actualizacion"])

    def _get_request_meta(self, request=None):
        if request is None:
            return None, None
        ip = ip_auditoria(request)
        user_agent = request.META.get("HTTP_USER_AGENT")
        return ip, user_agent

    def _get_existencias_queryset(
        self,
        empresa,
        sucursal,
        producto_id,
        producto_variante_id=None,
        for_update=False,
    ):
        # La venta solo sale de almacenes activos con salida permitida: misma regla
        # que el picking de WMS (#421). Antes tomaba cualquiera, materia prima incluida.
        queryset = Existencia.objects.filter(
            almacen__empresa_id=empresa.pk,
            almacen__sucursal_id=sucursal.pk,
            almacen__estatus="ACTIVO",
            almacen__permite_salida=True,
        )
        if for_update:
            queryset = queryset.select_for_update()
        if producto_variante_id:
            return queryset.filter(producto_variante_id=producto_variante_id)
        return queryset.filter(
            producto_id=producto_id,
            producto_variante__isnull=True,
        )

    def _get_total_disponible(
        self,
        empresa,
        sucursal,
        producto_id,
        producto_variante_id=None,
    ):
        total = (
            self._get_existencias_queryset(
                empresa=empresa,
                sucursal=sucursal,
                producto_id=producto_id,
                producto_variante_id=producto_variante_id,
            ).aggregate(total=Sum("cantidad"))["total"]
            or Decimal("0.0000")
        )
        return self._to_decimal_inventory(total)

    def _serialize_inventory_quantity(self, value):
        value = self._to_decimal_inventory(value)
        if value == value.to_integral_value():
            return int(value)
        return float(value)

    def _get_pedido_inventory_location_balance(self, pedido, producto_id, producto_variante_id):
        balance = {}
        eventos = AuditoriaEvento.objects.filter(
            modulo="inventarios",
            tabla="existencias",
            id_registro=str(pedido.pk),
        ).order_by("id_evento")

        for evento in eventos:
            payload = evento.despues_json or {}
            # Otros flujos comparten modulo/tabla con otro pk en ``id_registro``.
            if payload.get("pedido_id") != pedido.pk:
                continue
            for item in payload.get("items", []):
                if item.get("almacen_id") is None:
                    continue
                if item.get("producto_id") != producto_id:
                    continue
                if item.get("producto_variante_id") != producto_variante_id:
                    continue
                key = (
                    item.get("almacen_id"),
                    item.get("ubicacion_id"),
                )
                balance.setdefault(key, Decimal("0.0000"))
                balance[key] += -self._to_decimal_inventory(item.get("delta", 0))

        return [
            {
                "almacen_id": almacen_id,
                "ubicacion_id": ubicacion_id,
                "cantidad_disponible_retorno": cantidad,
            }
            for (almacen_id, ubicacion_id), cantidad in sorted(
                balance.items(),
                key=lambda entry: (-entry[1], entry[0][0] or 0, entry[0][1] or 0),
            )
            if cantidad > 0
        ]


    def _discount_existencias_pedido(self, plan, empresa, sucursal):
        consumos = []
        if not plan:
            return consumos

        # Una sola consulta (con bloqueo) para todas las existencias del plan,
        # en vez de una por producto/variante; mismos filtros que
        # ``_get_existencias_queryset`` y mismo orden de consumo.
        variante_ids = {i["producto_variante_id"] for i in plan if i["producto_variante_id"]}
        producto_ids = {i["producto"].pk for i in plan if not i["producto_variante_id"]}
        filtro = Q()
        if variante_ids:
            filtro |= Q(producto_variante_id__in=variante_ids)
        if producto_ids:
            filtro |= Q(producto_id__in=producto_ids, producto_variante__isnull=True)
        por_clave = {}
        for existencia in (
            Existencia.objects.filter(
                filtro,
                almacen__empresa_id=empresa.pk,
                almacen__sucursal_id=sucursal.pk,
                almacen__estatus="ACTIVO",
                almacen__permite_salida=True,
            )
            .select_for_update()
            .order_by("-cantidad", "id")
        ):
            if existencia.producto_variante_id:
                clave = ("variante", existencia.producto_variante_id)
            else:
                clave = ("producto", existencia.producto_id)
            por_clave.setdefault(clave, []).append(existencia)

        modificadas = []
        for item in plan:
            producto = item["producto"]
            producto_variante_id = item["producto_variante_id"]
            cantidad_requerida = item["cantidad"].quantize(
                QTY_PRECISION, rounding=ROUND_HALF_UP
            )
            existencias = por_clave.get(
                ("variante", producto_variante_id)
                if producto_variante_id
                else ("producto", producto.pk),
                [],
            )

            disponible = sum(
                (
                    self._to_decimal_inventory(existencia.cantidad)
                    for existencia in existencias
                ),
                Decimal("0.0000"),
            )
            if disponible < cantidad_requerida:
                raise ValidationError(
                    {
                        "inventario": (
                            f"Existencia insuficiente para {producto.nombre} en almacenes con salida "
                            f"permitida. Requerido: {cantidad_requerida}, disponible: {disponible}."
                        )
                    }
                )

            restante = cantidad_requerida
            for existencia in existencias:
                if restante <= 0:
                    break

                cantidad_actual = self._to_decimal_inventory(existencia.cantidad)
                if cantidad_actual <= 0:
                    continue

                cantidad_consumida = min(cantidad_actual, restante).quantize(
                    QTY_PRECISION, rounding=ROUND_HALF_UP
                )
                cantidad_nueva = (cantidad_actual - cantidad_consumida).quantize(
                    QTY_PRECISION, rounding=ROUND_HALF_UP
                )

                existencia.cantidad = cantidad_nueva
                existencia.stock = max(int(cantidad_nueva), 0)
                existencia.fecha_actualizacion = timezone.now()
                modificadas.append(existencia)

                consumos.append(
                    {
                        "producto": producto,
                        "producto_id": producto.pk,
                        "producto_variante_id": existencia.producto_variante_id,
                        "existencia_id": existencia.pk,
                        "almacen_id": existencia.almacen_id,
                        "ubicacion_id": existencia.ubicacion_id,
                        "cantidad_before": cantidad_actual,
                        "cantidad_after": cantidad_nueva,
                        "cantidad_movimiento": cantidad_consumida,
                        "cantidad_consumida": cantidad_consumida,
                        "delta": -cantidad_consumida,
                    }
                )
                restante -= cantidad_consumida

        Existencia.objects.bulk_update(
            modificadas, ["cantidad", "stock", "fecha_actualizacion"]
        )
        return consumos

    def _restore_existencias_pedido(self, pedido, plan):
        entradas = []

        for item in plan:
            producto = item["producto"]
            producto_id = item["producto_id"]
            producto_variante_id = item["producto_variante_id"]
            restante = self._to_decimal_inventory(item["cantidad"])
            targets = self._get_pedido_inventory_location_balance(
                pedido=pedido,
                producto_id=producto_id,
                producto_variante_id=producto_variante_id,
            )

            if not targets:
                raise ValidationError(
                    {
                        "inventario": (
                            f"No se pudo determinar la ubicación para devolver existencias de {producto.nombre}."
                        )
                    }
                )

            for target in targets:
                if restante <= 0:
                    break

                capacidad = self._to_decimal_inventory(
                    target["cantidad_disponible_retorno"]
                )
                if capacidad <= 0:
                    continue

                cantidad_retorno = min(capacidad, restante).quantize(
                    QTY_PRECISION, rounding=ROUND_HALF_UP
                )
                existencia = (
                    Existencia.objects.select_for_update()
                    .filter(
                        producto_id=producto_id,
                        producto_variante_id=producto_variante_id,
                        almacen_id=target["almacen_id"],
                        ubicacion_id=target["ubicacion_id"],
                    )
                    .first()
                )
                if existencia is None:
                    existencia = Existencia.objects.create(
                        producto_id=producto_id,
                        producto_variante_id=producto_variante_id,
                        almacen_id=target["almacen_id"],
                        ubicacion_id=target["ubicacion_id"],
                        cantidad=Decimal("0.0000"),
                        stock=0,
                    )

                cantidad_actual = self._to_decimal_inventory(existencia.cantidad)
                cantidad_nueva = (cantidad_actual + cantidad_retorno).quantize(
                    QTY_PRECISION, rounding=ROUND_HALF_UP
                )
                self._update_existencia_quantity(existencia, cantidad_nueva)

                entradas.append(
                    {
                        "producto": producto,
                        "producto_id": producto_id,
                        "producto_variante_id": producto_variante_id,
                        "existencia_id": existencia.pk,
                        "almacen_id": existencia.almacen_id,
                        "ubicacion_id": existencia.ubicacion_id,
                        "cantidad_before": cantidad_actual,
                        "cantidad_after": cantidad_nueva,
                        "cantidad_movimiento": cantidad_retorno,
                        "delta": cantidad_retorno,
                    }
                )
                restante -= cantidad_retorno

            if restante > 0:
                raise ValidationError(
                    {
                        "inventario": (
                            f"No se pudo devolver completamente el inventario de {producto.nombre}. "
                            f"Pendiente por regresar: {restante}."
                        )
                    }
                )

        return entradas

    def _registrar_movimiento_inventario_pedido(
        self,
        pedido,
        user,
        items,
        tipo_movimiento,
        observaciones,
    ):
        movimiento = MovimientoInventario.objects.create(
            empresa_id=pedido.empresa_id,
            sucursal_id=pedido.sucursal_id,
            pedido=pedido,
            entrega_id=None,
            devolucion_id=None,
            ajuste_inventario_id=None,
            tipo_movimiento=tipo_movimiento,
            usuario=user,
            observaciones=observaciones,
            recepcion_id=None,
            transferencia_id=None,
            op_id=None,
        )

        detalles = MovimientoInventarioDetalle.objects.bulk_create(
            [
                MovimientoInventarioDetalle(
                    movimiento_inventario=movimiento,
                    producto_id=item["producto_id"],
                    # Un item = una existencia (filtrada por la variante del
                    # renglón, o sin variante si el renglón no trae).
                    producto_variante_id=item["producto_variante_id"],
                    # La ubicación sale (SALIDA) o recibe (ENTRADA), como el resto de las entradas (#665).
                    ubicacion_origen_id=item["ubicacion_id"] if tipo_movimiento == TipoMovimiento.SALIDA else None,
                    ubicacion_destino_id=item["ubicacion_id"] if tipo_movimiento == TipoMovimiento.ENTRADA else None,
                    almacen_id=item.get("almacen_id"),
                    lote_id=None,
                    serie_id=None,
                    cantidad=item["cantidad_movimiento"],
                    costo_unitario=Decimal("0"),
                    cantidad_antes=item["cantidad_before"],
                    cantidad_despues=item["cantidad_after"],
                )
                for item in items
            ]
        )
        # Salida o reintegro del pedido al costo promedio vigente (#809).
        signo = 1 if tipo_movimiento == TipoMovimiento.ENTRADA else -1
        costeo.costear(pedido.empresa_id, [(d, signo * d.cantidad, None) for d in detalles], costeo.Origen.PEDIDO)
        return movimiento

    def _registrar_auditoria_inventario_pedido(
        self,
        pedido,
        user,
        items,
        accion,
        request=None,
    ):
        items = [
            {
                "producto_id": item["producto_id"],
                "producto_variante_id": item["producto_variante_id"],
                "almacen_id": item["almacen_id"],
                "ubicacion_id": item["ubicacion_id"],
                "cantidad_before": str(item["cantidad_before"]),
                "cantidad_after": str(item["cantidad_after"]),
                "delta": str(item["delta"]),
            }
            for item in items
        ]

        ip, user_agent = self._get_request_meta(request)

        return AuditoriaEvento.objects.create(
            empresa_id=pedido.empresa_id,
            usuario=user if getattr(user, "pk", None) else None,
            modulo="inventarios",
            accion=accion,
            tabla="existencias",
            id_registro=str(pedido.pk),
            antes_json={"items": items, "pedido_id": pedido.pk, "folio": pedido.folio},
            despues_json={
                "empresa_id": pedido.empresa_id,
                "sucursal_id": pedido.sucursal_id,
                "pedido_id": pedido.pk,
                "folio": pedido.folio,
                "items": items,
            },
            ip=ip,
            user_agent=user_agent,
        )

    def handle_get_onboarding(self, request):
        from catalogo.models import Producto, Color
        from terceros.models import DireccionCliente
        from terceros.scope import clientes_base, clientes_visibles
        from nucleo.models import SatRegimenFiscal

        user = request.user
        empresa = getattr(user, "empresa", None)
        qp = request.query_params

        # ``solo=productos``: sólo ``busqueda.productos`` y ``productos_truncado``,
        # para la búsqueda en servidor. ``solo=contexto`` (#1734): lo demás, con
        # ``busqueda.productos`` vacío, sin consultar productos ni variantes; sus
        # parámetros (``producto_limit``/``limit``, ``producto_ids``, ``producto_q``)
        # tampoco se leen, así que uno inválido ya no es 400 (#1757). Otro valor
        # se ignora.
        solo = (qp.get("solo") or "").strip()
        solo_productos = solo == "productos"

        if solo == "contexto":
            productos, productos_truncado = [], False
        else:
            # EC-1044. ``producto_limit`` topa sólo productos; ``limit`` queda como su
            # alias y ya no recorta ``clientes``. Sin ninguno de los dos, sin tope.
            nombre_tope = "limit" if vacio(qp.get("producto_limit")) else "producto_limit"
            producto_limit = _tope_onboarding(qp.get(nombre_tope), nombre_tope)
            # ``producto_ids=1,2``: resolver lo ya elegido (editar una cotización) sin
            # bajar el catálogo. Mismo parser y tope que ``?ids=`` de los ``selector/``.
            # Separados por comas o repetidos (``producto_ids=1&producto_ids=2``), como
            # ``nucleo.selectores.ids_filtro``; el tope y el 400 aplican a la lista completa.
            crudos_ids = [c for c in qp.getlist("producto_ids") if not vacio(c)]
            if crudos_ids:
                producto_ids = ids_de_tokens([t for c in crudos_ids for t in c.split(",")], "producto_ids")
            elif "producto_ids" in qp:
                # Presente y vacío: "resuelve estos 0 ids" es ninguno, no el catálogo
                # completo (#1733). ``pk__in=[]`` no consulta.
                producto_ids = []
            else:
                producto_ids = None
            # El superusuario ya no elige otra empresa con ``?empresa_id=`` (EC-798).
            # Solo la empresa activa, superusuario incluido (EC-798): sin empresa,
            # catálogos vacíos (antes el superusuario sin empresa veía todos).
            productos_qs = (
                Producto.objects.filter(empresa=empresa) if empresa else Producto.objects.none()
            )
            if producto_ids is not None:
                # Por id: también inactivos o sin variantes activas (con ``activo`` y
                # ``variantes`` posiblemente vacía), sin ``producto_q`` ni tope. Un id de
                # otra empresa responde igual que uno inexistente.
                productos_qs = productos_qs.filter(pk__in=producto_ids)
                tope = None
            else:
                productos_qs = productos_qs.filter(activo=True, variantes__activo=True).distinct()
                producto_q = q_param(request, "producto_q")
                if producto_q:
                    # ``cod_proscai`` y ``codigo`` también: los nombres del catálogo
                    # oficial no traen el código y se repiten entre productos.
                    productos_qs = productos_qs.filter(
                        Q(nombre__icontains=producto_q)
                        | Q(descripcion__icontains=producto_q)
                        | Q(cod_proscai__icontains=producto_q)
                        | Q(codigo__icontains=producto_q)
                    )
                tope = producto_limit

            productos_qs = productos_qs.order_by("nombre", "id").values(
                "id",
                "codigo",
                "cod_proscai",
                "nombre",
                "descripcion",
                "precio_base",
                "activo",
                # Para filtrar procesos/ubicaciones por línea con
                # ``catalogos.matriz_compatibilidad`` (EC-575).
                "categoria_producto",
            )
            productos, productos_truncado = _recortar_onboarding(productos_qs, tope)

        # Annotate each product with its variants (sku + color + talla) from variantes_producto
        from catalogo.models import ProductoVariante

        producto_ids_respuesta = [p["id"] for p in productos]
        variantes_qs = (
            ProductoVariante.objects.filter(producto_id__in=producto_ids_respuesta, activo=True)
            .values(
                "producto_id",
                "sku",
                "color_id",
                "color__nombre",
                "color__codigo_hex",
                "talla_id",
                "talla__nombre",
            )
            .order_by("producto_id", "color_id", "talla_id")
        )

        variantes_por_producto: dict = {}
        for v in variantes_qs:
            pid = v["producto_id"]
            if pid not in variantes_por_producto:
                variantes_por_producto[pid] = []
            variantes_por_producto[pid].append(
                {
                    "sku": v["sku"],
                    "color": {
                        "id": v["color_id"],
                        "nombre": v["color__nombre"],
                        "codigo_hex": v["color__codigo_hex"],
                    },
                    "talla": {
                        "id": v["talla_id"],
                        "nombre": v["talla__nombre"],
                    },
                }
            )
        # Dentro de cada color, tallas en orden canónico (no por ``talla_id``).
        # ``sort`` es estable y el color va primero en la clave, así que el
        # orden de colores del queryset se conserva.
        from catalogo.tallas import talla_sort_key

        for variantes in variantes_por_producto.values():
            variantes.sort(
                key=lambda v: (v["color"]["id"], talla_sort_key(v["talla"]["nombre"]))
            )
        for p in productos:
            p["variantes"] = variantes_por_producto.get(p["id"], [])

        if solo_productos:
            return {
                "busqueda": {
                    "productos": productos,
                    "productos_truncado": productos_truncado,
                },
            }

        cliente_q = q_param(request, "cliente_q")
        cliente_id_raw = (qp.get("cliente_id") or qp.get("cliente") or "").strip()

        # El alcance de clientes del ERP (``terceros.scope.clientes_visibles``):
        # empresa activa; admin, Mesa de Control y Contabilidad, todos; el resto,
        # sus asignados. También acota las direcciones de envío (#1720).
        clientes_visibles_qs = clientes_visibles(clientes_base(), user)
        clientes_qs = clientes_visibles_qs

        if cliente_q:
            clientes_qs = (
                clientes_qs.filter(razon_social__icontains=cliente_q)
                | clientes_qs.filter(nombre__icontains=cliente_q)
                | clientes_qs.filter(rfc__icontains=cliente_q)
            )

        # Sin tope (EC-1044): el front filtra y valida el cliente sobre la lista completa.
        clientes = list(
            clientes_qs.order_by("id").values(
                "id",
                "razon_social",
                "nombre",
                "rfc",
                "correo",
                "telefono",
                "direccion_fiscal",
                "colonia",
                "codigo_postal",
                "ciudad",
                "estado",
                "giro_empresarial",
                "sat_regimen_fiscal_id",
                "sat_regimen_fiscal__codigo",
                "sat_regimen_fiscal__descripcion",
                "sat_uso_cfdi_id",
                "sat_uso_cfdi__codigo",
                "sat_uso_cfdi__descripcion",
            )
        )

        colores = list(
            Color.objects.filter(activo=True)
            .order_by("id")
            .values("id", "nombre", "codigo", "codigo_hex")
        )
        direcciones_envio = []

        if cliente_id_raw:
            try:
                cliente_id = int(cliente_id_raw)
            except Exception:
                cliente_id = None
            if cliente_id:
                direcciones_qs = DireccionCliente.objects.filter(
                    activo=True, cliente_id=cliente_id, cliente__in=clientes_visibles_qs
                )
                direcciones_qs = direcciones_qs.filter(empresa=empresa)
                direcciones_envio = list(
                    direcciones_qs.order_by("id").values(
                        "id",
                        "destinatario",
                        "empresa_envio",
                        "telefono_envio",
                        "celular_envio",
                        "direccion_envio",
                        "colonia_envio",
                        "codigo_postal",
                        "ciudad_envio",
                        "estado_envio",
                        "referencias",
                        "is_default",
                    )
                )
        regimenes_fiscales = list(
            SatRegimenFiscal.objects.filter(activo=True)
            .order_by("codigo")
            .values("codigo", "descripcion")
        )
        regimenes_fiscales = [
            {"value": r["codigo"], "label": f"{r['codigo']} - {r['descripcion']}"}
            for r in regimenes_fiscales
        ]
        tipos_pedido = [{"value": tp[0], "label": tp[1]} for tp in TIPO_PEDIDO_CHOICES]
        return  {
                "vendedor": {
                    "id": getattr(user, "pk", None),
                    "username": getattr(user, "username", None),
                    "email": getattr(user, "email", None),
                    "empresa_id": getattr(empresa, "pk", None),
                },
                "catalogos": {
                    "formas_pago": [
                        {"value": k, "label": v}
                        for k, v in Cotizacion.FormaPago.choices
                    ],
                    "metodos_pago": [
                        {"value": k, "label": v}
                        for k, v in Cotizacion.MetodoPago.choices
                    ],
                    "usos_cfdi": [
                        {"value": k, "label": v} for k, v in Cotizacion.UsoCfdi.choices
                    ],
                    "colores": colores,
                    "tipos_pedido": tipos_pedido,
                    "regimenes_fiscales": regimenes_fiscales,
                    "matriz_compatibilidad": matriz_onboarding(getattr(empresa, "pk", None)),
                },
                "busqueda": {
                    "clientes": clientes,
                    "productos": productos,
                    "productos_truncado": productos_truncado,
                    "direcciones_envio": direcciones_envio,
                },
            }

    @extend_schema(methods=["GET"], parameters=PARAMS_ONBOARDING_COTIZACION)
    @action(detail=False, methods=["get", "post"], url_path="onboarding")
    # TODO: SAVE OP
    def onboarding(self, request):
        user = request.user
        empresa = getattr(user, "empresa", None)

        if request.method.lower() == "get":
            res = self.handle_get_onboarding(request)
            return Response(res)

        # Antes de validar el body, como el alta de cotizaciones y pedidos (#1313).
        exigir_empresa_activa(user)
        raw = request.data
        if isinstance(raw, dict):
            raw_dict = raw
        else:
            try:
                raw_dict = dict(raw)
            except Exception:
                raw_dict = {}

        if "cotizacion" not in raw_dict:
            if "pedido" in raw_dict:
                cotizacion_payload = raw_dict.get("pedido") or {}
            else:
                cotizacion_payload = {
                    k: v
                    for k, v in raw_dict.items()
                    if k
                    not in {"detalle", "detalles", "cotizacion_id", "servicios_extras"}
                }
            # filtrar solo campos válidos del modelo
            try:
                from ventas.models import Cotizacion as CotModel

                allowed = {
                    f.name
                    for f in CotModel._meta.get_fields()
                    if getattr(f, "concrete", False)
                }
                cotizacion_payload = {
                    k: v for k, v in cotizacion_payload.items() if k in allowed
                }
                for k in [
                    "empresa",
                    "vendedor",
                    "estatus",
                    "created_at",
                    "updated_at",
                    "autorizada_at",
                    "cambios_solicitados_at",
                    "aprobado_snapshot",
                ]:
                    cotizacion_payload.pop(k, None)
            except Exception:
                pass
            normalized = {
                "cotizacion_id": raw_dict.get("cotizacion_id")
                or (
                    cotizacion_payload.get("id")
                    if isinstance(cotizacion_payload, dict)
                    else None
                ),
                "cotizacion": cotizacion_payload,
                "detalle": raw_dict.get("detalle") or raw_dict.get("detalles") or [],
                "servicios_extras": raw_dict.get("servicios_extras") or [],
            }
            if normalized.get("cotizacion_id") in (None, ""):
                normalized.pop("cotizacion_id", None)
        else:
            normalized = raw_dict
            if isinstance(normalized, dict) and normalized.get("cotizacion_id") in (
                None,
                "",
            ):
                normalized = dict(normalized)
                normalized.pop("cotizacion_id", None)

        # ``CotizacionSerializer`` (anidado) valida sus FKs contra la empresa de
        # la cotización: la del usuario, salvo un superuser editando una
        # cotización existente, que se valida contra la de ESA cotización. Para
        # los demás, que la cotización sea de su empresa lo exige más abajo.
        empresa_documento_id = getattr(empresa, "pk", None)
        cotizacion_raw = normalized.get("cotizacion")
        cotizacion_id_raw = normalized.get("cotizacion_id") or (
            cotizacion_raw.get("id") if isinstance(cotizacion_raw, dict) else None
        )
        if getattr(user, "is_superuser", False) and cotizacion_id_raw not in (None, ""):
            try:
                empresa_documento_id = (
                    Cotizacion.objects.filter(pk=int(cotizacion_id_raw))
                    .values_list("empresa_id", flat=True)
                    .first()
                ) or empresa_documento_id
            except (TypeError, ValueError):
                pass
        # Al editar, el cliente que la cotización ya tiene decide la excepción del CP
        # de extranjero si el payload no manda ``cliente`` (EC-570), y sus montos
        # guardados completan la regla ``anticipo <= gran_total`` (EC-571). Solo de
        # la empresa del documento: una cotización ajena no aporta nada.
        #
        # El acceso (empresa y vendedor/admin) se revisa ANTES de validar: con una
        # cotización ajena, un 400 por CP o montos dejaría deducir sus datos.
        cliente_documento = cotizacion_actual = None
        if cotizacion_id_raw not in (None, ""):
            try:
                cotizacion_id_previa = int(cotizacion_id_raw)
            except (TypeError, ValueError):
                cotizacion_id_previa = None  # lo rechaza el serializer
            if cotizacion_id_previa is not None:
                cotizacion_previa = (
                    Cotizacion.objects.select_related("cliente").filter(pk=cotizacion_id_previa).first()
                )
                self._exigir_acceso_cotizacion_onboarding(cotizacion_previa, user, empresa)
                if cotizacion_previa.empresa_id == empresa_documento_id:
                    cotizacion_actual = cotizacion_previa
            cliente_documento = getattr(cotizacion_actual, "cliente", None)
        serializer = CotizacionOnboardingCreateSerializer(
            data=normalized,
            context={
                **self.get_serializer_context(),
                "empresa_documento_id": empresa_documento_id,
                "cliente_documento": cliente_documento,
                "documento_actual": cotizacion_actual,
            },
        )
        serializer.is_valid(raise_exception=True)
        cotizacion_id = serializer.validated_data.get("cotizacion_id") or (
            request.data.get("cotizacion") or {}
        ).get("id")
        
        cotizacion_data = serializer.validated_data["cotizacion"]
        detalle_data = serializer.validated_data["detalle"]
        servicios_extras_data = serializer.validated_data.get("servicios_extras") or []

        with transaction.atomic():
            edit_minutes = int(getattr(settings, "COTIZACION_EDIT_WINDOW_MINUTES", 30))
            edit_minutes = max(1, edit_minutes)
            now = timezone.now()

            try:
                if cotizacion_id:
                    cotizacion = (
                        Cotizacion.objects.select_for_update()
                        .filter(pk=cotizacion_id)
                        .first()
                    )
                    self._exigir_acceso_cotizacion_onboarding(cotizacion, user, empresa)
                    exigir_cotizacion_editable(cotizacion, "cotizacion_id")  # #1948

                    entra_a_cambios = cotizacion.estatus == 3 and bool(cotizacion.autorizada_at)
                    if cotizacion.estatus == 3 and cotizacion.autorizada_at:
                        limite = cotizacion.autorizada_at + timedelta(
                            minutes=edit_minutes
                        )
                        if (
                            now > limite
                            and not getattr(user, "is_superuser", False)
                            and not getattr(user, "is_admin_empresa", False)
                        ):
                            raise ValidationError(
                                {
                                    "cotizacion_id": "La cotización ya no está dentro del periodo permitido para edición."
                                }
                            )
                        cotizacion.estatus = 5
                        cotizacion.cambios_solicitados_at = now
                    elif cotizacion.estatus == 4:
                        cotizacion.estatus = 1

                    for k, v in cotizacion_data.items():
                        setattr(cotizacion, k, v)
                    update_fields = list(cotizacion_data.keys())
                    update_fields += ["estatus", "cambios_solicitados_at"]
                    cotizacion.save(update_fields=list(dict.fromkeys(update_fields)))
                    if entra_a_cambios:  # #1316: solo al entrar a 5 (desde Autorizada)
                        _notificar_cambios_solicitados(cotizacion)
                else:
                    cotizacion = Cotizacion.objects.create(
                        empresa=empresa, vendedor=user, estatus=1, **cotizacion_data
                    )
            except TypeError:
                logger.exception("TypeError al crear/actualizar cotización.")
                raise ValidationError({"cotizacion": "Datos inválidos."})
            except ValueError:
                logger.exception("ValueError al crear/actualizar cotización.")
                raise ValidationError({"cotizacion": "Datos inválidos."})

            _save_cotizacion_detalle(cotizacion, detalle_data, empresa, user)
            _save_servicios_extras(cotizacion, servicios_extras_data)
            # Hotfix go-live (2D): el encabezado sale de los renglones guardados. El anticipo
            # contra el total real se sigue exigiendo al enviar a revisión y al autorizar.
            # El tope de ``descuento_global`` (EC-1084) se anida en ``cotizacion``, como
            # los demás errores del encabezado en este payload.
            try:
                subtotales.recalcular_totales_cotizacion(cotizacion)
            except ValidationError as exc:
                raise ValidationError({"cotizacion": exc.detail}) from exc

            # ``select_related``/``prefetch`` cubren los ``*_nombre`` del
            # serializer: sin ellos eran 3-4 queries por renglón y 1 por talla.
            detalles_qs = (
                CotizacionDetalle.objects.filter(cotizacion=cotizacion)
                .select_related("producto", "color", "categoria_producto")
                .prefetch_related(
                    Prefetch(
                        "tallas",
                        queryset=CotizacionDetalleTalla.objects.select_related("talla"),
                    )
                )
            )
            servicios_extras_qs = CotizacionServicioExtra.objects.filter(
                cotizacion=cotizacion
            ).order_by("id")
            return Response(
                {
                    "cotizacion": CotizacionSerializer(cotizacion).data,
                    "detalles": CotizacionDetalleWithTallasSerializer(detalles_qs, many=True).data,
                    "servicios_extras": list(
                        servicios_extras_qs.values(
                            "id", "nombre", "monto", "cantidad", "visible_en_factura"
                        )
                    ),
                    "pedido": None,
                },
                status=status.HTTP_201_CREATED,
            )

    @staticmethod
    def _exigir_acceso_cotizacion_onboarding(cotizacion, user, empresa):
        """Quién puede editar ``cotizacion`` por onboarding: de su empresa y, salvo
        superusuario o admin de empresa, su vendedor."""
        if not cotizacion:
            raise ValidationError({"cotizacion_id": "Cotización no encontrada."})
        if not empresa or cotizacion.empresa_id != empresa.pk:  # superusuario incluido (EC-798)
            raise ValidationError({"cotizacion_id": "No tienes acceso a esta cotización."})
        if not getattr(user, "is_superuser", False) and not getattr(user, "is_admin_empresa", False):
            if (cotizacion.vendedor_id and cotizacion.vendedor_id != getattr(user, "id", None)
            ):
                raise ValidationError({"cotizacion_id": "No tienes acceso a esta cotización."})

    _require_mesa_control = staticmethod(exigir_mesa_control)

    @staticmethod
    def _exigir_sucursal(cotizacion):
        # El pedido exige sucursal; sin ella el alta daba 500 (#719).
        if not cotizacion.sucursal_id:
            raise ValidationError({"sucursal": "La cotización no tiene sucursal; asígnala antes de autorizar."})

    def _copiar_cotizacion_a_pedido(self, cotizacion, empresa):
        self._exigir_sucursal(cotizacion)
        # Valores por omisión para campos NOT NULL de Pedido que cotización no
        # siempre define. Elegidos alineados a los TextChoices de Cotizacion y
        # a los defaults razonables usados en producción.
        defaults = {
            "forma_pago": getattr(cotizacion, "FormaPago", None)
            and cotizacion.FormaPago.TRANSFERENCIA,
            "metodo_pago": getattr(cotizacion, "MetodoPago", None)
            and cotizacion.MetodoPago.PUE,
            "uso_cfdi": getattr(cotizacion, "UsoCfdi", None)
            and cotizacion.UsoCfdi.GO3,
        }
        cliente_email = (
            getattr(cotizacion.cliente, "email", None) if cotizacion.cliente else None
        )
        cliente_tel = (
            getattr(cotizacion.cliente, "telefono", None) if cotizacion.cliente else None
        )
        cliente_nombre = (
            (
                getattr(cotizacion.cliente, "razon_social", None)
                or getattr(cotizacion.cliente, "nombre_comercial", None)
            )
            if cotizacion.cliente
            else None
        )
        pedido = Pedido.objects.create(
            empresa=empresa,
            sucursal=cotizacion.sucursal,
            cliente=cotizacion.cliente,
            cotizacion=cotizacion,
            moneda=cotizacion.moneda,
            tipo_pedido=cotizacion.tipo_pedido,
            estatus=3,
            recompra=cotizacion.recompra,
            chat_online=cotizacion.chat_online,
            pedido_online=cotizacion.pedido_online,
            prospeccion=cotizacion.prospeccion,
            recomendacion=cotizacion.recomendacion,
            amazon=cotizacion.amazon,
            google=cotizacion.google,
            publicidad=cotizacion.publicidad,
            mercado_libre=cotizacion.mercado_libre,
            redes_sociales=cotizacion.redes_sociales,
            otro=cotizacion.otro,
            mailing=cotizacion.mailing,
            persona_pagos=cotizacion.persona_pagos or cliente_nombre or "",
            correo_facturas=cotizacion.correo_facturas or cliente_email or (
                cliente_nombre and f"{cliente_nombre.lower().split()[0]}@example.com"
                if cliente_nombre else ""
            ) or "",
            telefono_pagos=cotizacion.telefono_pagos or cliente_tel or "",
            oc=cotizacion.oc,
            forma_pago=cotizacion.forma_pago or defaults["forma_pago"],
            metodo_pago=cotizacion.metodo_pago or defaults["metodo_pago"],
            uso_cfdi=cotizacion.uso_cfdi or defaults["uso_cfdi"],
            anticipo_total=cotizacion.anticipo_total,
            anticipo_parcial=cotizacion.anticipo_parcial,
            vendedor_autoriza=cotizacion.vendedor_autoriza,
            pago_antes_embarque=cotizacion.pago_antes_embarque,
            por_confirmar=cotizacion.por_confirmar,
            otra_cantidad=cotizacion.otra_cantidad,
            monto=cotizacion.monto,
            empaque_ecologico=cotizacion.empaque_ecologico,
            embarque_parcial=cotizacion.embarque_parcial,
            comentarios_parcialidad=cotizacion.comentarios_parcialidad,
            destinatario=cotizacion.destinatario,
            empresa_envio=cotizacion.empresa_envio,
            telefono_envio=cotizacion.telefono_envio,
            celular_envio=cotizacion.celular_envio,
            direccion_envio=cotizacion.direccion_envio,
            colonia_envio=cotizacion.colonia_envio,
            codigo_postal=cotizacion.codigo_postal,
            ciudad_envio=cotizacion.ciudad_envio,
            estado_envio=cotizacion.estado_envio,
            referencias=cotizacion.referencias,
            envio=cotizacion.envio,
            programa_bordados=cotizacion.programa_bordados,
            bordado_pantalones_extras=cotizacion.bordado_pantalones_extras,
            bordado_logotipo=cotizacion.bordado_logotipo,
            serigrafia=cotizacion.serigrafia,
            reflejante=cotizacion.reflejante,
            observaciones=cotizacion.observaciones,
            flete=cotizacion.flete,
            seguros=cotizacion.seguros,
            anticipo=cotizacion.anticipo,
            subtotal=cotizacion.subtotal,
            descuento_global=cotizacion.descuento_global,
            ieps=cotizacion.ieps,
            iva=cotizacion.iva,
            gran_total=cotizacion.gran_total,
        )
        self._asignar_folio_pedido(pedido, empresa)
        self._snapshot_facturacion_pedido(pedido)

        _copiar_renglones_cotizacion_a_pedido(cotizacion, pedido)

        # Generar Órdenes de Trabajo al autorizar cotización -> crear pedido:
        # DESHABILITADO por decisión de negocio (Presidencia, 2026-07-31).
        # Las órdenes de trabajo (OB/OR/OP/OCM) se generan únicamente de forma
        # manual desde sus módulos de Producción / WMS. Las funciones
        # _generar_ordenes_* se conservan para re-usarse cuando se habilite un
        # endpoint/action dedicado (sin acoplarse al flujo autorizar cotización).
        #
        # try:
        #     from produccion.services.orden_bordado_service import OrdenBordadoService
        #     if OrdenBordadoService.buscar_existente_full_match(pedido) is None:
        #         self._generar_ordenes_bordado(pedido, empresa)
        #     self._generar_ordenes_reflejante(pedido, empresa)
        #     self._generar_orden_produccion(pedido, empresa)
        #     self._generar_ordenes_corte_manga(pedido, empresa)
        # except Exception as e:
        #     pass

        return pedido

    def _generar_ordenes_corte_manga(self, pedido, empresa):
        """
        Genera órdenes de corte de manga para los productos del pedido que tengan 'lleva_corte_manga=True'.
        """
        detalles_con_tallas_corte = PedidoDetalleTalla.objects.filter(
            pedido_detalle__pedido=pedido, lleva_corte_manga=True, cantidad__gt=0
        ).select_related("pedido_detalle__producto", "pedido_detalle__color", "talla")

        if not detalles_con_tallas_corte.exists():
            return

        with transaction.atomic():
            try:
                from nucleo.models import SerieFolio

                folio_ocm = SerieFolio.consumir_siguiente_folio(
                    empresa,
                    pedido.sucursal_id,
                    [
                        "ORDEN_CORTE_MANGA",
                        "Orden de Corte de Manga",
                        "Orden Corte de Manga",
                        "CorteManga",
                        "OCM",
                    ],
                    descripcion_documento="Orden de Corte de Manga",
                )
            except Exception:
                folio_ocm = None

            if not folio_ocm:
                folio_ocm = f"OCM-{pedido.folio or pedido.id}"

            ocm = OrdenesCorteManga.objects.create(
                empresa=empresa,
                sucursal=pedido.sucursal,
                pedido=pedido,
                folio_ocm=folio_ocm,
                estatus_corte=1,  # PENDIENTE
                prioridad=1,
            )

            for dt in detalles_con_tallas_corte:
                OrdenCorteMangaDetalle.objects.create(
                    ocm=ocm,
                    pedido_detalle=dt.pedido_detalle,
                    producto=dt.pedido_detalle.producto,
                    cantidad=dt.cantidad,
                    talla=dt.talla,
                    color=dt.pedido_detalle.color,
                    configuracion=dt.corte_manga_config,
                )

    def _generar_orden_produccion(self, pedido, empresa):
        """
        Genera una Orden de Producción (OP) para el pedido.
        """
        with transaction.atomic():
            try:
                from nucleo.models import SerieFolio

                folio_op = SerieFolio.consumir_siguiente_folio(
                    empresa,
                    pedido.sucursal_id,
                    [
                        "ORDEN_PRODUCCION",
                        "Orden de Produccion",
                        "Orden Produccion",
                        "Orden de Producción",
                        "OP",
                    ],
                    descripcion_documento="Orden de Producción",
                )
            except Exception:
                folio_op = None

            if not folio_op:
                # Fallback: Folio basado en el folio del pedido
                folio_op = f"OP-{pedido.folio or pedido.id}"

            # Crear la Orden de Producción
            OrdenProduccion.objects.create(
                empresa=empresa,
                sucursal=pedido.sucursal,
                pedido=pedido,
                folio_op=folio_op,
                estatus_op=1,  # PENDIENTE
                prioridad=1,
            )

    def _generar_ordenes_bordado(self, pedido, empresa):
        """
        Genera órdenes de bordado para los productos del pedido que tengan 'lleva_bordado=True'.
        """
        # Obtener todas las tallas del pedido que requieren bordado
        detalles_con_tallas_bordado = PedidoDetalleTalla.objects.filter(
            pedido_detalle__pedido=pedido, lleva_bordado=True, cantidad__gt=0
        ).select_related("pedido_detalle__producto", "pedido_detalle__color", "talla")

        if not detalles_con_tallas_bordado.exists():
            return

        with transaction.atomic():
            try:
                from nucleo.models import SerieFolio

                folio_ob = SerieFolio.consumir_siguiente_folio(
                    empresa,
                    pedido.sucursal_id,
                    [
                        "ORDEN_BORDADO",
                        "Orden de Bordado",
                        "Orden Bordado",
                        "Bordado",
                        "OB",
                    ],
                    descripcion_documento="Orden de Bordado",
                )
            except Exception:
                folio_ob = None

            if not folio_ob:
                # Fallback: Folio basado en el folio del pedido
                folio_ob = f"OB-{pedido.folio or pedido.id}"

            # Crear la Orden de Bordado maestra
            ob = OrdenesBordado.objects.create(
                empresa=empresa,
                sucursal=pedido.sucursal,
                pedido=pedido,
                folio_bordado=folio_ob,
                estatus_bordado=1,  # PENDIENTE
                prioridad=1,
            )

            # Crear el detalle de la Orden de Bordado
            for dt in detalles_con_tallas_bordado:
                OrdenBordadoDetalle.objects.create(
                    ob=ob,
                    pedido_detalle=dt.pedido_detalle,
                    producto=dt.pedido_detalle.producto,
                    cantidad=dt.cantidad,
                    talla=dt.talla,
                    color=dt.pedido_detalle.color,
                    # Configuración inicial (se puede pulir después)
                    posicion_bordado=(
                        dt.bordado_config.get("posicion") if dt.bordado_config else None
                    ),
                    colores_hilo=0,
                    puntadas=0,
                )

    def _generar_ordenes_reflejante(self, pedido, empresa):
        """
        Genera órdenes de reflejante para los productos del pedido que tengan 'lleva_reflejante=True'.
        """
        # Obtener todas las tallas del pedido que requieren reflejante
        detalles_con_tallas_reflejante = PedidoDetalleTalla.objects.filter(
            pedido_detalle__pedido=pedido, lleva_reflejante=True, cantidad__gt=0
        ).select_related("pedido_detalle__producto", "pedido_detalle__color", "talla")

        if not detalles_con_tallas_reflejante.exists():
            return

        with transaction.atomic():
            try:
                from nucleo.models import SerieFolio

                folio_or = SerieFolio.consumir_siguiente_folio(
                    empresa,
                    pedido.sucursal_id,
                    [
                        "ORDEN_REFLEJANTE",
                        "Orden de Reflejante",
                        "Orden Reflejante",
                        "Reflejante",
                        "OR",
                    ],
                    descripcion_documento="Orden de Reflejante",
                )
            except Exception:
                folio_or = None

            if not folio_or:
                # Fallback: Folio basado en el folio del pedido
                folio_or = f"OR-{pedido.folio or pedido.id}"

            # Crear la Orden de Reflejante maestra
            orden_r = OrdenesReflejante.objects.create(
                empresa=empresa,
                sucursal=pedido.sucursal,
                pedido=pedido,
                folio_reflejante=folio_or,
                estatus_reflejante=1,  # PENDIENTE
                prioridad=1,
            )

            # Crear el detalle de la Orden de Reflejante. ``reflejante_config``
            # llega como arreglo: se normaliza igual que en producción (#1138).
            from produccion.services.orden_reflejante_service import config_reflejante_principal

            for dt in detalles_con_tallas_reflejante:
                cfg = config_reflejante_principal(dt.reflejante_config)
                OrdenReflejanteDetalle.objects.create(
                    orden_r=orden_r,
                    pedido_detalle=dt.pedido_detalle,
                    producto=dt.pedido_detalle.producto,
                    cantidad=dt.cantidad,
                    talla=dt.talla,
                    color=dt.pedido_detalle.color,
                    # Configuración inicial
                    tipo_reflejante=cfg.get("tipo_reflejante") or cfg.get("tipo"),
                    posicion=cfg.get("posicion"),
                    metros=0,
                )

    def _aplicar_cotizacion_a_pedido(self, cotizacion, pedido):
        self._exigir_sucursal(cotizacion)
        pedido.empresa = cotizacion.empresa
        pedido.sucursal = cotizacion.sucursal
        cambio_cliente = pedido.cliente_id != cotizacion.cliente_id
        if cambio_cliente:
            _vaciar_foto_cliente(pedido)
        pedido.cliente = cotizacion.cliente
        pedido.moneda = cotizacion.moneda
        pedido.tipo_pedido = cotizacion.tipo_pedido
        pedido.recompra = cotizacion.recompra
        pedido.chat_online = cotizacion.chat_online
        pedido.pedido_online = cotizacion.pedido_online
        pedido.prospeccion = cotizacion.prospeccion
        pedido.recomendacion = cotizacion.recomendacion
        pedido.amazon = cotizacion.amazon
        pedido.google = cotizacion.google
        pedido.publicidad = cotizacion.publicidad
        pedido.mercado_libre = cotizacion.mercado_libre
        pedido.redes_sociales = cotizacion.redes_sociales
        pedido.otro = cotizacion.otro
        pedido.mailing = cotizacion.mailing
        pedido.persona_pagos = cotizacion.persona_pagos
        pedido.correo_facturas = cotizacion.correo_facturas
        pedido.telefono_pagos = cotizacion.telefono_pagos
        pedido.oc = cotizacion.oc
        pedido.forma_pago = cotizacion.forma_pago
        pedido.metodo_pago = cotizacion.metodo_pago
        pedido.uso_cfdi = cotizacion.uso_cfdi
        pedido.anticipo_total = cotizacion.anticipo_total
        pedido.anticipo_parcial = cotizacion.anticipo_parcial
        pedido.vendedor_autoriza = cotizacion.vendedor_autoriza
        pedido.pago_antes_embarque = cotizacion.pago_antes_embarque
        pedido.por_confirmar = cotizacion.por_confirmar
        pedido.otra_cantidad = cotizacion.otra_cantidad
        pedido.monto = cotizacion.monto
        pedido.empaque_ecologico = cotizacion.empaque_ecologico
        pedido.embarque_parcial = cotizacion.embarque_parcial
        pedido.comentarios_parcialidad = cotizacion.comentarios_parcialidad
        pedido.destinatario = cotizacion.destinatario
        pedido.empresa_envio = cotizacion.empresa_envio
        pedido.telefono_envio = cotizacion.telefono_envio
        pedido.celular_envio = cotizacion.celular_envio
        pedido.direccion_envio = cotizacion.direccion_envio
        pedido.colonia_envio = cotizacion.colonia_envio
        pedido.codigo_postal = cotizacion.codigo_postal
        pedido.ciudad_envio = cotizacion.ciudad_envio
        pedido.estado_envio = cotizacion.estado_envio
        pedido.referencias = cotizacion.referencias
        pedido.envio = cotizacion.envio
        pedido.programa_bordados = cotizacion.programa_bordados
        pedido.bordado_pantalones_extras = cotizacion.bordado_pantalones_extras
        pedido.bordado_logotipo = cotizacion.bordado_logotipo
        pedido.serigrafia = cotizacion.serigrafia
        pedido.reflejante = cotizacion.reflejante
        pedido.observaciones = cotizacion.observaciones
        pedido.flete = cotizacion.flete
        pedido.seguros = cotizacion.seguros
        pedido.anticipo = cotizacion.anticipo
        pedido.subtotal = cotizacion.subtotal
        pedido.descuento_global = cotizacion.descuento_global
        pedido.ieps = cotizacion.ieps
        pedido.iva = cotizacion.iva
        pedido.gran_total = cotizacion.gran_total
        pedido.save()
        if cambio_cliente:
            self._snapshot_facturacion_pedido(pedido)

        try:
            PedidoDetalle.objects.filter(pedido=pedido).delete()
        except (ProtectedError, RestrictedError) as exc:
            raise PedidoConDependencias(_etiquetas(_objetos_bloqueantes(exc))) from exc
        servicios = PedidoServicioExtra.objects.filter(pedido=pedido)
        claves_sat = list(servicios.order_by("id").values_list("sat_prodserv_id", "sat_unidad_id"))
        servicios.delete()
        _copiar_renglones_cotizacion_a_pedido(cotizacion, pedido, claves_sat)

    @action(detail=True, methods=["post"], url_path="enviar-revision")
    def enviar_revision(self, request, pk=None):
        cotizacion = self.get_object()
        user = request.user

        # Solo el vendedor o un admin pueden enviarla a revisión
        if not getattr(user, "is_superuser", False) and not getattr(
            user, "is_admin_empresa", False
        ):
            if cotizacion.vendedor_id and cotizacion.vendedor_id != user.id:
                raise ValidationError(
                    {
                        "permiso": "No tienes permiso para enviar esta cotización a revisión."
                    }
                )

        # Cambios solicitados (5) va por aceptar/rechazar-cambios: en revisión normal
        # ya no se podría autorizar, porque tiene pedido (#710).
        if cotizacion.estatus == 5:
            raise ValidationError(
                {"estatus": "Tiene cambios solicitados: usa aceptar-cambios o rechazar-cambios."}
            )
        if cotizacion.estatus not in [1, 4]:  # Borrador o Rechazada
            raise ValidationError(
                {"estatus": "La cotización ya está en revisión o autorizada."}
            )
        if Pedido.objects.filter(cotizacion=cotizacion, activo=True).exists():
            raise ValidationError({"cotizacion": "La cotización ya tiene un pedido generado."})
        # Mismas reglas de montos que el guardado, sobre lo guardado (EC-571).
        errores_montos = errores_montos_guardados(cotizacion)
        if errores_montos:
            raise ValidationError(errores_montos)
        # Matriz prenda/proceso (EC-572).
        exigir_compatibilidad(
            cotizacion.empresa_id,
            CotizacionDetalleTalla.objects.filter(cotizacion_detalle__cotizacion=cotizacion),
        )
        # Reflejante «Del inventario»: máximo 50 piezas por partida (CO-06).
        exigir_reflejante_inventario_guardado(CotizacionDetalle.objects.filter(cotizacion=cotizacion))
        exigir_color_si_hay_variantes(CotizacionDetalle.objects.filter(cotizacion=cotizacion))

        comentario = _texto_comentario(request.data)
        with transaction.atomic():
            # Estatus releído con la fila bloqueada, como ``autorizar``: dos envíos
            # simultáneos pasaban la guarda y duplicaban el REENVIO y el aviso (#1334).
            cotizacion.estatus = (
                Cotizacion.objects.select_for_update()
                .filter(pk=cotizacion.pk)
                .values_list("estatus", flat=True)
                .first()
            )
            if cotizacion.estatus not in [1, 4]:
                raise ValidationError(
                    {"estatus": "La cotización ya está en revisión o autorizada."}
                )
            if cotizacion.estatus == 4 and comentario:
                CotizacionComentario.objects.create(
                    cotizacion=cotizacion,
                    autor=user,
                    tipo=CotizacionComentario.Tipo.REENVIO,
                    comentario=comentario,
                )
            cotizacion.estatus = 2
            cotizacion.save(update_fields=["estatus", "updated_at"])

            # --- Notificación a Mesa de Control ---
            from notificaciones.services.notificacion_service import (
                crear_notificacion_por_rol,
            )

            vendedor_nombre = "Sistema"
            if cotizacion.vendedor:
                if hasattr(cotizacion.vendedor, "get_full_name"):
                    nombre_full = cotizacion.vendedor.get_full_name()
                    if nombre_full:
                        vendedor_nombre = nombre_full
                    else:
                        vendedor_nombre = getattr(
                            cotizacion.vendedor, "username", "Sistema"
                        )
                else:
                    vendedor_nombre = getattr(
                        cotizacion.vendedor, "username", "Sistema"
                    )

            cliente_nombre = None
            if cotizacion.cliente_id:
                cliente_nombre = getattr(
                    cotizacion.cliente, "razon_social", None
                ) or getattr(cotizacion.cliente, "nombre", None)

            enviada_en = (
                cotizacion.updated_at.isoformat()
                if cotizacion.updated_at
                else None
            )

            crear_notificacion_por_rol(
                empresa=cotizacion.empresa,
                codigo_rol="MESA-DE-CONTROL",
                titulo="Nueva cotización en revisión",
                mensaje=(
                    f"El vendedor {vendedor_nombre} envió la cotización #{cotizacion.id} "
                    f"({cliente_nombre or 'Sin cliente asignado'}) a revisión."
                ),
                modulo="ventas",
                tipo="cotizacion_en_revision",
                data={
                    "cotizacion_id": cotizacion.id,
                    "vendedor_id": cotizacion.vendedor_id,
                    "vendedor_nombre": vendedor_nombre,
                    "cliente_nombre": cliente_nombre,
                    "gran_total": (
                        float(cotizacion.gran_total)
                        if cotizacion.gran_total is not None
                        else 0.0
                    ),
                    "enviada_en": enviada_en,
                },
                clave_departamento=CLAVE_DEPARTAMENTO_MESA_CONTROL,
            )
            # --- Fin Notificación ---

        return Response(
            {
                "ok": True,
                "estatus": "EN REVISION",
                "cotizacion": CotizacionSerializer(cotizacion).data,
            }
        )

    @extend_schema(parameters=[PARAMETRO_IDEMPOTENCY_KEY])
    @action(detail=True, methods=["post"], url_path="autorizar")
    def autorizar(self, request, pk=None):
        self._require_mesa_control(request.user)
        # #1850: con ``Idempotency-Key``, el reintento tras una respuesta perdida responde la
        # cotización y su pedido (201) en lugar del 400 "debe estar EN REVISION". Se resuelve
        # antes de ``get_object()``: en Mesa de Control la autorizada ya no está en su listado.
        return self.alta_idempotente(request, lambda: self._autorizar(request))

    def objeto_id_de_respuesta(self, response):
        return response.data["cotizacion"]["id"]

    def visibles_para_repetir(self):
        # En ``autorizar/`` el queryset es solo el alcance: los filtros del listado aplican
        # únicamente a sus acciones (``cotizaciones_listado.ACCIONES_FILTRADAS``).
        return self.get_queryset()

    def respuesta_repetida(self, cotizacion):
        """La cotización y el pedido que generó, en su estado actual, con el contexto del
        detalle del pedido (el del alta da por hecho un pedido sin surtido ni documentos)."""
        pedido = (
            Pedido.objects.filter(cotizacion=cotizacion, activo=True)
            .select_related("cotizacion")
            .prefetch_related(_pedido_detalles_prefetch(), _pedido_servicios_extras_prefetch())
            .order_by("-id")
            .first()
        )
        if pedido is None:
            raise DocumentoIdempotenteYaNoExiste("El pedido que generó esta autorización ya fue eliminado.")
        return {
            "cotizacion": CotizacionSerializer(cotizacion).data,
            "pedido": PedidoSerializer(pedido, context=PedidoViewSet._contexto_detalle(pedido)).data,
        }

    def _autorizar(self, request):
        cotizacion = self.get_object()
        empresa = cotizacion.empresa

        with transaction.atomic():
            cotizacion = (
                Cotizacion.objects.select_for_update().filter(pk=cotizacion.pk).first()
            )

            if not cotizacion:
                raise ValidationError(
                    {"cotizacion": "No se encontró la cotización para autorizar."}
                )

            if cotizacion.estatus != 2:
                raise ValidationError(
                    {"cotizacion": "La cotización debe estar EN REVISION para ser autorizada."}
                )
            # La fila se releyó bajo lock; la empresa es la misma ya cargada (sin otra consulta).
            cotizacion.empresa = empresa
            # Antes de generar el pedido, que copia estos montos tal cual (EC-571).
            errores_montos = errores_montos_guardados(cotizacion)
            if errores_montos:
                raise ValidationError(errores_montos)
            # Matriz prenda/proceso (EC-572).
            exigir_compatibilidad(
                cotizacion.empresa_id,
                CotizacionDetalleTalla.objects.filter(cotizacion_detalle__cotizacion=cotizacion),
            )
            # Reflejante «Del inventario»: máximo 50 piezas por partida (CO-06).
            exigir_reflejante_inventario_guardado(CotizacionDetalle.objects.filter(cotizacion=cotizacion))
            exigir_color_si_hay_variantes(CotizacionDetalle.objects.filter(cotizacion=cotizacion))

            pedido_existente = (
                Pedido.objects.select_for_update()
                .filter(cotizacion=cotizacion, activo=True)
                .order_by("-id")
                .first()
            )

            if pedido_existente:
                raise ValidationError(
                    {"cotizacion": "La cotización ya tiene un pedido generado."}
                )

            # Autorizar no saca inventario: las prendas se mueven con las TR de la orden
            # de surtido (picking). Antes había SALIDA aquí y se descontaba dos veces (#704).
            pedido = self._copiar_cotizacion_a_pedido(cotizacion, empresa)
            cotizacion.estatus = 3
            cotizacion.autorizada_at = timezone.now()
            cotizacion.cambios_solicitados_at = None
            cotizacion.aprobado_snapshot = self._snapshot_cotizacion(cotizacion)
            cotizacion.save(
                update_fields=[
                    "estatus",
                    "autorizada_at",
                    "cambios_solicitados_at",
                    "aprobado_snapshot",
                    "updated_at",
                ]
            )
            # Aviso instantáneo (1 INSERT) al vendedor: cotización #N -> pedido P-xxxx.
            crear_notificacion_usuario(
                empresa=cotizacion.empresa,
                usuario_id=cotizacion.vendedor_id,
                titulo="Cotización autorizada",
                mensaje=(
                    f"Tu cotización #{cotizacion.id} fue autorizada y generó "
                    f"el pedido {pedido.folio or pedido.pk}."
                ),
                modulo="ventas",
                tipo="cotizacion_autorizada",
                data={
                    "cotizacion_id": cotizacion.id,
                    "pedido_id": pedido.pk,
                    "pedido_folio": pedido.folio,
                },
            )

        pedido = (
            Pedido.objects.filter(pk=pedido.pk)
            .select_related("cotizacion")
            .prefetch_related(
                _pedido_detalles_prefetch(),
                _pedido_servicios_extras_prefetch(),
            )
            .first()
        )
        # Pedido recién creado bajo el lock de la cotización: aún no tiene picking,
        # órdenes, facturas ni envíos. Se le pasa al serializer lo ya sabido (como
        # ``retrieve()``) en vez de consultar ~20 tablas que vienen vacías.
        contexto = {
            "_pedido_nuevo": True,
            "_picking_tracking": {"asignado_map": {}, "surtido_map": {}},
            "_total_prendas_pedido": sum(
                (t.cantidad or 0) for d in pedido.detalles.all() for t in d.tallas.all()
            ),
        }
        return Response(
            {
                "cotizacion": CotizacionSerializer(cotizacion).data,
                "pedido": PedidoSerializer(pedido, context=contexto).data,
            },
            status=status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=["post"], url_path="rechazar")
    def rechazar(self, request, pk=None):
        user = request.user
        self._require_mesa_control(user)
        cotizacion = self.get_object()
        motivo = _texto_comentario(request.data)
        if not motivo:
            raise ValidationError(
                {"comentario": "Indica el motivo del rechazo para que el vendedor lo vea."}
            )
        with transaction.atomic():
            cotizacion = (
                Cotizacion.objects.select_for_update().filter(pk=cotizacion.pk).first()
            )
            if cotizacion.estatus == 3:
                raise ValidationError(
                    {"cotizacion": "La cotización ya está autorizada."}
                )
            if cotizacion.estatus != 2:
                raise ValidationError(
                    {"cotizacion": "La cotización debe estar EN REVISION para ser rechazada."}
                )
            cotizacion.estatus = 4
            cotizacion.motivo_rechazo = motivo
            cotizacion.save(update_fields=["estatus", "motivo_rechazo", "updated_at"])
            CotizacionComentario.objects.create(
                cotizacion=cotizacion,
                autor=user,
                tipo=CotizacionComentario.Tipo.RECHAZO,
                comentario=motivo,
            )
            crear_notificacion_usuario(
                empresa=cotizacion.empresa,
                usuario_id=cotizacion.vendedor_id,
                titulo="Cotización rechazada",
                mensaje=f"Tu cotización #{cotizacion.id} fue rechazada: {motivo}",
                modulo="ventas",
                tipo="cotizacion_rechazada",
                data={"cotizacion_id": cotizacion.id, "motivo": motivo},
            )
        return Response({"cotizacion": CotizacionSerializer(cotizacion).data})

    @action(detail=True, methods=["get"], url_path="comentarios")
    def comentarios(self, request, pk=None):
        cotizacion = self.get_object()
        qs = cotizacion.comentarios.select_related("autor")
        return Response(CotizacionComentarioSerializer(qs, many=True).data)

    @action(detail=True, methods=["post"], url_path="aceptar-cambios")
    def aceptar_cambios(self, request, pk=None):
        user = request.user
        self._require_mesa_control(user)
        cotizacion = self.get_object()
        with transaction.atomic():
            cotizacion = (
                Cotizacion.objects.select_for_update().filter(pk=cotizacion.pk).first()
            )
            if cotizacion.estatus != 5:
                raise ValidationError(
                    {"cotizacion": "La cotización no tiene cambios pendientes."}
                )
            # Antes de copiar nada al pedido, como en ``autorizar`` (EC-571).
            errores_montos = errores_montos_guardados(cotizacion)
            if errores_montos:
                raise ValidationError(errores_montos)
            # Matriz prenda/proceso (EC-575), también antes de copiar.
            exigir_compatibilidad(
                cotizacion.empresa_id,
                CotizacionDetalleTalla.objects.filter(cotizacion_detalle__cotizacion=cotizacion),
            )
            # Reflejante «Del inventario»: máximo 50 piezas por partida (CO-06).
            exigir_reflejante_inventario_guardado(CotizacionDetalle.objects.filter(cotizacion=cotizacion))
            exigir_color_si_hay_variantes(CotizacionDetalle.objects.filter(cotizacion=cotizacion))
            pedido = (
                Pedido.objects.select_for_update()
                .filter(cotizacion=cotizacion, activo=True)
                .order_by("-id")
                .first()
            )
            if not pedido:
                raise ValidationError(
                    {"cotizacion": "No existe pedido para aplicar cambios."}
                )
            # Aplicar los cambios borra y recrea los renglones del pedido: con algo
            # ligado a ellos (factura, picking, órdenes, reservas...) eso daba 500 o
            # lo borraba en cascada sin avisar (#420). Se rechaza antes de escribir.
            _exigir_renglones_sin_dependencias(pedido)
            self._aplicar_cotizacion_a_pedido(cotizacion, pedido)
            cotizacion.estatus = 3
            cotizacion.cambios_solicitados_at = None
            cotizacion.aprobado_snapshot = self._snapshot_cotizacion(cotizacion)
            cotizacion.save(
                update_fields=[
                    "estatus",
                    "cambios_solicitados_at",
                    "aprobado_snapshot",
                    "updated_at",
                ]
            )
            _notificar_vendedor_cambios(
                cotizacion,
                pedido.id,
                tipo="cotizacion_cambios_aceptados",
                titulo="Cambios aceptados",
                mensaje=f"Mesa de control aceptó los cambios de tu cotización #{cotizacion.id} y los aplicó al pedido.",
            )
        return Response(
            {
                "cotizacion": CotizacionSerializer(cotizacion).data,
                "pedido_id": pedido.id,
            }
        )

    @action(detail=True, methods=["post"], url_path="rechazar-cambios")
    def rechazar_cambios(self, request, pk=None):
        user = request.user
        self._require_mesa_control(user)
        cotizacion = self.get_object()
        with transaction.atomic():
            cotizacion = (
                Cotizacion.objects.select_for_update().filter(pk=cotizacion.pk).first()
            )
            if cotizacion.estatus != 5:
                raise ValidationError(
                    {"cotizacion": "La cotización no tiene cambios pendientes."}
                )
            snapshot = cotizacion.aprobado_snapshot or {}
            snap_cot = snapshot.get("cotizacion") or {}
            snap_det = snapshot.get("detalles") or []
            snap_servicios = snapshot.get("servicios_extras") or []
            if not snap_cot:
                raise ValidationError(
                    {"cotizacion": "No hay snapshot aprobado para revertir."}
                )

            skip = {
                "id",
                "empresa",
                "empresa_id",
                "created_at",
                "updated_at",
                "aprobado_snapshot",
            }
            model_fields_by_name = {f.name: f for f in Cotizacion._meta.fields}
            campos_restaurados = []
            for k, v in snap_cot.items():
                if k in skip:
                    continue
                field = model_fields_by_name.get(k)
                if field is None:
                    continue
                if field.is_relation:
                    # El snapshot guarda las FK como id crudo (así las
                    # serializa CotizacionSerializer). setattr(cotizacion,
                    # "moneda", 7) lo rechaza el descriptor de Django con
                    # ValueError ("must be a Moneda instance"): hay que
                    # asignar por attname (moneda_id), que es un entero
                    # plano sin esa validación.
                    setattr(cotizacion, field.attname, v)
                else:
                    setattr(cotizacion, k, v)
                # save(update_fields=...) exige el NOMBRE del campo (p. ej.
                # "moneda"), no el attname ("moneda_id"), aunque se haya
                # asignado por attname arriba.
                campos_restaurados.append(k)
            cotizacion.estatus = 3
            cotizacion.cambios_solicitados_at = None
            cotizacion.save(
                update_fields=["estatus", "cambios_solicitados_at", "updated_at"]
                + campos_restaurados
            )

            CotizacionDetalle.objects.filter(cotizacion=cotizacion).delete()
            CotizacionServicioExtra.objects.filter(cotizacion=cotizacion).delete()
            for det in snap_det:
                prod_id = det.get("producto")
                if isinstance(prod_id, dict):
                    prod_id = prod_id.get("id")
                color_id = det.get("color")
                if isinstance(color_id, dict):
                    color_id = color_id.get("id")
                direccion_id = det.get("direccion_envio_cliente")
                if isinstance(direccion_id, dict):
                    direccion_id = direccion_id.get("id")
                from catalogo.models import CategoriaProducto as _CategoriaProducto

                categoria_id = det.get("categoria_producto")
                if isinstance(categoria_id, dict):
                    categoria_id = categoria_id.get("id")
                # El id del snapshot puede apuntar a una categoría ya desactivada o borrada.
                if categoria_id and not _CategoriaProducto.objects.filter(pk=categoria_id, activo=True).exists():
                    categoria_id = None
                cot_det = CotizacionDetalle.objects.create(
                    cotizacion=cotizacion,
                    producto_id=prod_id,
                    # Renglón de muestra (sin producto de catálogo): el
                    # snapshot sí trae este campo (fields='__all__'), pero
                    # antes no se pasaba aquí y la línea quedaba sin nombre.
                    producto_nombre_externo=det.get("producto_nombre_externo"),
                    color_id=color_id or None,
                    categoria_producto_id=categoria_id,
                    direccion_envio_cliente_id=direccion_id or None,
                    precio_lista=det.get("precio_lista"),
                    precio_unitario=det.get("precio_unitario") or 0,
                    costo_unitario=det.get("costo_unitario"),
                    subtotal_linea=det.get("subtotal_linea") or 0,
                )
                for t in det.get("tallas") or []:
                    lleva_reflejante = bool(
                        t.get("lleva_reflejante") or t.get("lleva_serigrafia")
                    )
                    reflejante_config = t.get("reflejante_config")
                    if reflejante_config is None:
                        reflejante_config = t.get("serigrafia_config")
                    CotizacionDetalleTalla.objects.create(
                        cotizacion_detalle=cot_det,
                        talla_id=t.get("talla"),
                        cantidad=t.get("cantidad") or 1,
                        precio_unitario=t.get("precio_unitario"),
                        subtotal_talla=t.get("subtotal_talla") or 0,
                        lleva_bordado=bool(t.get("lleva_bordado")),
                        bordado_config=t.get("bordado_config"),
                        lleva_reflejante=lleva_reflejante,
                        reflejante_config=reflejante_config,
                        lleva_corte_manga=bool(t.get("lleva_corte_manga")),
                        corte_manga_config=t.get("corte_manga_config"),
                        lleva_cambio_talla=bool(t.get("lleva_cambio_talla")),
                        cambio_talla_config=t.get("cambio_talla_config"),
                        sku=t.get("sku"),
                        sku_muestra=t.get("sku_muestra"),
                        # Mismo hueco que producto_nombre_externo: el snapshot
                        # los trae (fields='__all__') pero no se restauraban.
                        variante_id=t.get("variante"),
                        requiere_produccion=bool(t.get("requiere_produccion")),
                    )
            for s in snap_servicios:
                CotizacionServicioExtra.objects.create(
                    cotizacion=cotizacion,
                    nombre=s.get("nombre") or "",
                    monto=s.get("monto") or 0,
                    cantidad=s.get("cantidad") or 1,
                    visible_en_factura=bool(s.get("visible_en_factura", True)),
                )
            subtotales.recalcular_cotizacion(cotizacion)  # #1121: el snapshot podía traer 0
            pedido_id = (
                Pedido.objects.filter(cotizacion=cotizacion, activo=True)
                .order_by("-id")
                .values_list("id", flat=True)
                .first()
            )
            _notificar_vendedor_cambios(
                cotizacion,
                pedido_id,
                tipo="cotizacion_cambios_rechazados",
                titulo="Cambios rechazados",
                mensaje=f"Mesa de control rechazó los cambios de tu cotización #{cotizacion.id}; se conservó la versión autorizada.",
            )
        return Response({"cotizacion": CotizacionSerializer(cotizacion).data})

    # --- Modo servidor del listado (EC-811) -----------------------------------
    # Las tres acciones parten de ``self.get_queryset()``: el alcance es el del
    # listado (y el de la subclase, si la hubiera), nunca una copia de él.

    @extend_schema(
        summary="Opciones de los filtros de cliente, vendedor y moneda del listado de cotizaciones",
        description=(
            "`{\"cliente\": [{value, label, nombre}], \"vendedor\": [{value, label}], "
            "\"moneda\": [{value, label}]}` sobre las cotizaciones que el usuario ve, sin "
            "reaccionar a filtros. Cada `value` es el parámetro del listado; `sin_cliente` y "
            "`sin_moneda` van al final sólo si existen. Mismo permiso de lectura que el "
            "listado (#1811). Cualquier parámetro → 400."
        ),
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=["get"], url_path="opciones")
    def opciones(self, request):
        """Clientes, vendedores y monedas presentes en las cotizaciones que el usuario
        ve, más "Sin cliente"/"Sin moneda" si alguna no tiene, en una consulta. No
        reaccionan a los filtros (como ``pedidos/opciones/``)."""
        validar_parametros(request, set())
        return Response(cotizaciones_listado.opciones(self.get_queryset()))

    @extend_schema(
        summary="KPIs del listado de cotizaciones con sus filtros",
        parameters=PARAMETROS_FILTRO_COTIZACIONES,
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=["get"], url_path="kpis")
    def kpis(self, request):
        """Conteos por estatus y ``gran_total`` por moneda con los mismos filtros que
        el listado (``cotizaciones_listado.ACCIONES_FILTRADAS``), en una consulta.
        Sin ``ordering``/``limit``/``offset``: un parámetro que no es filtro → 400."""
        validar_parametros(request, cotizaciones_listado.PARAMETROS_FILTRO)
        return Response({"generado_en": timezone.now(), **cotizaciones_listado.kpis(self.get_queryset())})

    @extend_schema(
        summary="Tablero de cotizaciones: primeras N de cada estatus y su total",
        parameters=[
            *PARAMETROS_FILTRO_COTIZACIONES,
            OpenApiParameter("por_columna", OpenApiTypes.INT, description=(
                f"Cotizaciones por columna, 1-{cotizaciones_listado.POR_COLUMNA_MAXIMO} "
                f"(default {cotizaciones_listado.POR_COLUMNA_DEFECTO}). "
                "Las siguientes de una columna: el listado con `?estatus=N&limit=…&offset=…` y los mismos filtros."
            )),
        ],
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=["get"], url_path="tablero")
    def tablero(self, request):
        """Las 5 columnas del tablero en una respuesta y DOS consultas: la ventana
        ligera (ids + total por estatus, ``cotizaciones_listado.ventana_tablero``) y
        las filas del listado por id, con sus mismas anotaciones y serializer. Sin
        ``?ordering=``: cada columna va en el orden por defecto del listado, el
        mismo que sigue "ver más" con ``?estatus=N&offset=k``."""
        validar_parametros(request, cotizaciones_listado.PARAMETROS_FILTRO | {"por_columna"})
        por_columna = cotizaciones_listado.por_columna_param(request)
        ventana = cotizaciones_listado.ventana_tablero(self.get_queryset(), por_columna)
        filas = {}
        if ventana:
            # Otra vez por ``get_queryset()`` (alcance y filtros) aunque los ids ya
            # salen de él: no cuesta consulta y no depende de que lo sigan haciendo.
            qs = self._anotar_listado(self.get_queryset().filter(pk__in=[pk for pk, _, _ in ventana]))
            datos = CotizacionDashboardItemSerializer(qs, many=True, context=self.get_serializer_context()).data
            filas = {fila["id"]: fila for fila in datos}
        return Response({
            "por_columna": por_columna,
            "columnas": cotizaciones_listado.columnas_tablero(ventana, filas),
        })


class CotizacionDetalleViewSet(viewsets.ModelViewSet):
    queryset = CotizacionDetalle.objects.all()
    serializer_class = CotizacionDetalleSerializer
    http_method_names = ["get", "post", "patch"]

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset()
        # Solo la empresa activa, superusuario incluido (EC-798).
        empresa = getattr(user, "empresa", None)
        if empresa:
            return qs.filter(cotizacion__empresa=empresa)
        return qs.none()

    @staticmethod
    def _exigir_editables(ids):
        """#1948: los renglones, con la misma regla que la cotización (bloqueada en orden)."""
        for cotizacion in Cotizacion.objects.select_for_update().filter(pk__in=ids).order_by("pk"):
            exigir_cotizacion_editable(cotizacion, "cotizacion")

    @transaction.atomic
    def perform_create(self, serializer):
        self._exigir_editables({serializer.validated_data["cotizacion"].pk})
        serializer.save()

    @transaction.atomic
    def perform_update(self, serializer):
        actual = serializer.instance.cotizacion_id
        destino = serializer.validated_data.get("cotizacion")
        self._exigir_editables({actual, destino.pk if destino else actual})
        serializer.save()


def _nombre_corto(nombre, largo=40):
    """Nombre del producto recortado a ``largo`` caracteres sin partir palabras
    (el catálogo no guarda un nombre corto)."""
    nombre = " ".join((nombre or "").split())
    if len(nombre) <= largo:
        return nombre or None
    return nombre[:largo].rsplit(" ", 1)[0].rstrip(" -_,;:./|") + "…"


# Filtros que lee ``PedidoViewSet.get_queryset`` en el listado y en las acciones que
# filtran igual (#948, EC-782); ``search``/``ordering``/``limit``/``offset`` los
# publica cada backend.
PARAMETROS_LISTADO_PEDIDOS = [
    OpenApiParameter("q", OpenApiTypes.STR, description=(
        "Contiene la frase completa, en folio, OC y nombre, razón social o RFC del cliente; "
        "si son dígitos ASCII, con o sin `#` delante y con o sin ceros a la izquierda, "
        "también el id exacto (el `#<id>` de un pedido sin folio). "
        "`search` busca en los mismos campos de texto, por palabras."
    )),
    OpenApiParameter("folio", OpenApiTypes.STR, description="Contiene, solo en el folio."),
    OpenApiParameter("cliente", OpenApiTypes.INT, description="Id del cliente."),
    OpenApiParameter("vendedor", OpenApiTypes.INT, description="Id del vendedor de la cotización de origen."),
    OpenApiParameter("sucursal", OpenApiTypes.INT, description="Id de la sucursal."),
    OpenApiParameter("fecha_desde", OpenApiTypes.DATE, description="Día local de creación, desde (YYYY-MM-DD)."),
    OpenApiParameter("fecha_hasta", OpenApiTypes.DATE, description="Día local de creación, hasta (YYYY-MM-DD)."),
    OpenApiParameter("estatus", OpenApiTypes.STR, description="Uno o varios estatus separados por coma."),
    OpenApiParameter("mis_pedidos", OpenApiTypes.BOOL, description="Solo los de cotizaciones del usuario."),
    OpenApiParameter("sin_clasificar", OpenApiTypes.BOOL, description="Solo los que no tienen clasificación."),
    OpenApiParameter("programado", OpenApiTypes.BOOL, description="Solo los que tienen alguna parcialidad programada."),
    OpenApiParameter("con_muestras", OpenApiTypes.BOOL, description="Solo los que tienen alguna línea de muestra."),
    # EC-782: filtros de columna de Mesa de Control, Compras › Pedidos y Mis pedidos.
    OpenApiParameter("moneda", OpenApiTypes.INT, description="Id de la moneda."),
    OpenApiParameter("clasificacion", OpenApiTypes.STR, description="Una o varias clasificaciones (A-F, X) separadas por coma."),
    OpenApiParameter("confirmado", OpenApiTypes.BOOL, description="true: con `fecha_confirmacion`; false: por confirmar."),
    OpenApiParameter("mes", OpenApiTypes.STR, description="AAAA-MM de `created_at` (hora de México)."),
    OpenApiParameter("mes_confirmacion", OpenApiTypes.STR, description="AAAA-MM de `fecha_confirmacion` (hora de México), o `sin_confirmar`."),
    OpenApiParameter("piezas_min", OpenApiTypes.NUMBER, description="Piezas, mínimo inclusivo."),
    OpenApiParameter("piezas_max", OpenApiTypes.NUMBER, description="Piezas, máximo exclusivo."),
    OpenApiParameter("subtotal_min", OpenApiTypes.NUMBER, description="Subtotal, mínimo inclusivo. Se ignora sin permiso de importes."),
    OpenApiParameter("subtotal_max", OpenApiTypes.NUMBER, description="Subtotal, máximo exclusivo. Se ignora sin permiso de importes."),
    OpenApiParameter("gran_total_min", OpenApiTypes.NUMBER, description="Gran total, mínimo inclusivo. Se ignora sin permiso de importes."),
    OpenApiParameter("gran_total_max", OpenApiTypes.NUMBER, description="Gran total, máximo exclusivo. Se ignora sin permiso de importes."),
    OpenApiParameter("muestras", OpenApiTypes.STR, enum=list(pedidos_listado.MUESTRAS), description=(
        "con: alguna pieza de muestra; solo: todas; sin: ninguna."
    )),
]


class PedidoViewSet(viewsets.ModelViewSet):
    # #1740: lecturas con los códigos de las rutas del frontend que las piden, como
    # cotizaciones y clientes (#1020); sin ninguno, 403. ``programar`` y el contexto de
    # edición de Mesa de Control conservan su propia regla (``_require_mesa_control``),
    # y las escrituras la suya.
    permission_classes = [IsAuthenticated, LecturaPorCodigo]
    acciones_sin_codigo = ("programar", "editar_mesa_control_contexto")
    codigos_lectura = {
        "list": CODIGOS_PEDIDOS_LISTADO,
        "retrieve": CODIGOS_PEDIDO_NEUTRO,
        "cotizacion": CODIGOS_PEDIDO_NEUTRO,
        "trazabilidad": CODIGOS_PEDIDO_NEUTRO,
        "documentos": CODIGOS_PEDIDO_NEUTRO,
        "stock_detalle": CODIGOS_PEDIDO_NEUTRO,
        "kpis": CODIGOS_PEDIDOS,
        "kpis_mesa": CODIGOS_PEDIDOS,
        "opciones": CODIGOS_PEDIDOS,
        "exportar": CODIGOS_PEDIDOS,
    }
    pagination_class = PaginacionOpcionalLimitOffset  # sin ?limit= regresa la lista completa
    ordering_fields = [
        "id", "folio", "estatus", "clasificacion", "oc", "created_at", "updated_at", "fecha_confirmacion",
        "cliente_nombre", "cliente_razon_social", "cliente_rfc",
        # EC-782: columnas anotadas (sólo en ``list``/``exportar``) e importes (sólo
        # para quien los ve); los filtra ``OrdenamientoPedidosFilter``.
        *pedidos_listado.CAMPOS_ORDEN,
    ]
    http_method_names = ["get", "post", "put", "patch", "head", "options"]
    queryset = pedidos_base()
    serializer_class = PedidoSerializer
    filter_backends = (*FILTER_BACKENDS_SIN_ORDERING, pedidos_listado.OrdenamientoPedidosFilter)
    # Campos de ``?q=`` (la frase completa) y de ``?search=`` (``SearchFilter``,
    # por palabras): el schema publicaba ``search`` y se ignoraba (#948, como #839
    # en Compras). Todos en la tabla ``pedidos``, sin JOIN.
    CAMPOS_BUSQUEDA = ("folio", "oc", "cliente_nombre", "cliente_razon_social", "cliente_rfc")
    search_fields = list(CAMPOS_BUSQUEDA)

    def get_serializer_class(self):
        # Listado: serializer minimalista (escalares y ``parcialidades``). Resto de acciones
        # (retrieve/create/update/...): ``PedidoSerializer`` completo con
        # ``detalles``/``servicios_extras``/``documentos``.
        if getattr(self, "action", None) == "list":
            return PedidoListSerializer
        return PedidoSerializer

    @extend_schema(parameters=PARAMETROS_LISTADO_PEDIDOS)
    def list(self, request, *args, **kwargs):
        # #947: el listado oculta los mismos importes que el detalle (#537); antes
        # ``gran_total``/``subtotal`` salían aquí a cualquier rol. El permiso se
        # evalúa una sola vez por petición, no por fila, y cada fila ya es un
        # dict propio del serializer: se limpia en sitio, sin ``deepcopy``.
        # ``?ordering=`` por ``subtotal``/``gran_total`` y los rangos de importe se
        # ignoran para él (``OrdenamientoPedidosFilter``, EC-782; como las OC, #837).
        response = super().list(request, *args, **kwargs)
        if puede_ver_contabilidad(request.user):
            return response
        paginado = isinstance(response.data, dict) and "results" in response.data
        for fila in response.data["results"] if paginado else response.data:
            quitar_campos_contabilidad_pedido(fila)
        return response

    @extend_schema(
        summary="Cotización ligada al pedido, con el alcance del pedido (Pedido 360°)",
        responses=CotizacionDelPedidoSerializer,
    )
    @action(detail=True, methods=["get"], url_path="cotizacion")
    def cotizacion(self, request, pk=None):
        """Cotización ligada al pedido con el alcance del pedido (EC-787).

        Pedido 360° la leía de ``/cotizaciones/{id}/``, cuyo alcance es el de
        ventas (vendedor/estatus): mesa de control, WMS, compras y producción
        recibían 404. Aquí basta ver el pedido; la cotización debe ser de la
        misma empresa y los importes se ocultan con la regla de #537.

        Sin ``aprobado_snapshot`` para nadie (EC-794): lleva los importes de la
        cotización autorizada fuera del alcance del filtro. Tampoco se lee de la BD.
        """
        pedido = get_object_or_404(
            pedidos_visibles(pedidos_base(), request.user).only("id", "empresa_id", "cotizacion_id"),
            pk=pk,
        )
        if not pedido.cotizacion_id:
            raise NotFound("El pedido no tiene cotización ligada.")
        detalles_qs = CotizacionDetalle.objects.select_related("producto", "color", "categoria_producto").prefetch_related(
            Prefetch("tallas", queryset=CotizacionDetalleTalla.objects.select_related("talla"))
        )
        cotizacion = (
            Cotizacion.objects.filter(pk=pedido.cotizacion_id, empresa_id=pedido.empresa_id)
            .defer("aprobado_snapshot")
            .select_related("cliente", "sucursal", "moneda", "vendedor")
            .prefetch_related(Prefetch("cotizaciondetalle", queryset=detalles_qs), "servicios_extras")
            .first()
        )
        if cotizacion is None:
            raise NotFound("Cotización no encontrada.")
        data = CotizacionDelPedidoSerializer(cotizacion, context=self.get_serializer_context()).data
        return Response(filtrar_campos_contabilidad_pedido(data, request.user))

    def retrieve(self, request, *args, **kwargs):
        # ``get_queryset`` ya prefetchea ``detalles``+``tallas`` para las acciones
        # de detalle; aquí sólo se añaden los ``documentos`` del ciclo de vida del
        # pedido (todos en un único set de prefetch para evitar el N+1).
        # ``get_object_or_404`` sobre el queryset ya aislado por empresa devuelve
        # 404 (no 500) para un pedido de otra empresa o inexistente — misma
        # convención multi-tenant del resto de la API.
        from ventas.services.pedido_documentos_service import documentos_related_prefetch_args

        # ``select_related("cotizacion")``: ``listar_documentos_pedido`` lee la
        # FK ``pedido.cotizacion`` (el único documento ``is_single``), que sin
        # esto disparaba una consulta extra durante la serialización. Sólo aquí,
        # no en el listado — ``PedidoListSerializer`` no la toca.
        # ``pre_orden`` (seguimiento de producción para Ventas): subconsulta en
        # la misma consulta del pedido.
        from produccion.api.views import _pre_orden_json
        qs = (
            self.get_queryset()
            # ``retenido_por``: ``retenido_por_nombre`` (EC-953) sin consulta extra.
            .select_related("cotizacion", "retenido_por")
            .prefetch_related(*documentos_related_prefetch_args())
            .annotate(pre_orden_json=_pre_orden_json(OuterRef("pk")))
        )
        instance = get_object_or_404(qs, pk=kwargs.get("pk"))

        # Precomputa UNA SOLA VEZ los mapas de tracking surtido/asignado por
        # PedidoDetalleTalla y se los pasa a todos los serializers anidados
        # via serializer.context. Los 3 serializers (Pedido, PedidoDetalleRead,
        # PedidoDetalleTallaRead) consumen exactamente estos mismos mapas y
        # no repiten queries. Si hay un fallo (ej: módulo WMS no disponible),
        # se cae a mapas vacíos (tracker=0 en toda la UI), sin romper el detalle.
        serializer_class = self.get_serializer_class()
        context = dict(self.get_serializer_context() or {})
        context.update(self._contexto_detalle(instance))
        serializer = serializer_class(instance, context=context)

        data = filtrar_campos_contabilidad_pedido(serializer.data, request.user)
        return Response(data)

    @staticmethod
    def _contexto_detalle(instance):
        """Lo que el serializer del detalle recalcularía por su cuenta: mapas de surtido,
        total de piezas y destinos, sobre los renglones ya prefetcheados (detalle y PATCH)."""
        from wms.services.picking_pipeline.pendientes import historical_maps

        try:
            asignado_map, surtido_map = historical_maps(instance)
            tracking_ctx = {
                "asignado_map": dict(asignado_map),
                "surtido_map": dict(surtido_map),
            }
        except Exception:
            tracking_ctx = {"asignado_map": {}, "surtido_map": {}}

        # Total de piezas del pedido, sumado en Python sobre lo que
        # ``get_queryset()`` ya prefetcheó (``detalles``+``tallas``) para esta
        # acción: 0 queries extra. ``armar_tracker_pedido`` sin este dato
        # repite un ``aggregate(Sum("cantidad"))`` sobre ``PedidoDetalleTalla``
        # que es exactamente lo que el prefetch ya trajo a memoria.
        try:
            total_prendas_pedido = sum(
                (talla.cantidad or 0)
                for detalle in instance.detalles.all()
                for talla in detalle.tallas.all()
            )
        except Exception:
            total_prendas_pedido = None
        return {
            "_picking_tracking": tracking_ctx,
            "_total_prendas_pedido": total_prendas_pedido,
            "_tallas_en_memoria": True,
        }

    def _snapshot_facturacion(self, pedido):
        try:
            cl = pedido.cliente
        except Exception:
            cl = None
        if not cl:
            return
        updates = {}
        if not pedido.cliente_razon_social:
            updates["cliente_razon_social"] = cl.razon_social
        if not pedido.cliente_nombre:
            updates["cliente_nombre"] = cl.nombre
        if not pedido.cliente_rfc:
            updates["cliente_rfc"] = cl.rfc
        if not pedido.cliente_regimen_fiscal_id and getattr(
            cl, "sat_regimen_fiscal_id", None
        ):
            updates["cliente_regimen_fiscal_id"] = cl.sat_regimen_fiscal_id
        if not pedido.cliente_direccion_fiscal:
            updates["cliente_direccion_fiscal"] = cl.direccion_fiscal
        if not pedido.cliente_colonia:
            updates["cliente_colonia"] = cl.colonia
        if not pedido.cliente_codigo_postal:
            updates["cliente_codigo_postal"] = cl.codigo_postal
        if not pedido.cliente_ciudad:
            updates["cliente_ciudad"] = cl.ciudad
        if not pedido.cliente_estado:
            updates["cliente_estado"] = cl.estado
        if not pedido.cliente_giro_empresarial:
            updates["cliente_giro_empresarial"] = cl.giro_empresarial
        if updates:
            for k, v in updates.items():
                setattr(pedido, k, v)
            pedido.save(update_fields=list(updates.keys()))

    def _asignar_folio(self, pedido, empresa):
        if pedido.folio:
            return

        if pedido.serie_folio_id:
            # Por ``empresa`` además del pk: una serie de otra empresa no se
            # encuentra (y no se consume). ``PedidoSerializer.validate_serie_folio``
            # ya la rechaza antes; esto cubre cualquier otro camino.
            serie_folio = (
                SerieFolio.objects.select_for_update()
                # ``activo=True`` (#1037): una serie dada de baja no consume folios.
                .filter(pk=pedido.serie_folio_id, empresa_id=pedido.empresa_id, activo=True)
                .first()
            )
        else:
            serie_folio = (
                SerieFolio.objects.select_for_update()
                .filter(
                    empresa=empresa,
                    sucursal=pedido.sucursal,
                    tipo_documento__iexact="PEDIDO",
                    activo=True,
                )
                .order_by("id_serie_folio")
                .first()
            )

        if not serie_folio:
            raise ValidationError(
                {
                    "serie_folio": "No hay una Serie/Folio activa configurada para tipo_documento='Pedido' en esta sucursal."
                }
            )

        try:
            folio_formateado, nuevo_consecutivo, anio_actual = (
                serie_folio.get_siguiente_folio()
            )
        except Exception:
            raise ValidationError({"folio": "No se pudo generar el folio del pedido."})

        serie_folio.folio_actual = nuevo_consecutivo
        serie_folio.ultimo_anio = anio_actual
        serie_folio.save(update_fields=["folio_actual", "ultimo_anio", "updated_at"])

        pedido.serie_folio = serie_folio
        pedido.folio = folio_formateado
        pedido.folio_consecutivo = nuevo_consecutivo
        pedido.save(update_fields=["serie_folio", "folio", "folio_consecutivo"])

    _require_mesa_control = staticmethod(exigir_mesa_control)

    def _aplicar_pedido_a_cotizacion(
        self, pedido, cotizacion, detalle_data, servicios_extras_data
    ):
        for field in PEDIDO_COTIZACION_MIRROR_FIELDS:
            setattr(cotizacion, field, getattr(pedido, field))
        cotizacion.estatus = 3
        cotizacion.cambios_solicitados_at = None
        cotizacion.save(
            update_fields=list(PEDIDO_COTIZACION_MIRROR_FIELDS)
            + ["estatus", "cambios_solicitados_at", "updated_at"]
        )
        # Copia del pedido (ya validado en ``_save_pedido_detalle``) a la cotización:
        # copia del servidor, fuera del alcance de la matriz (EC-575). Las tallas llevan
        # el precio que quedó en el pedido, no el que tenía la cotización (#1836).
        _save_cotizacion_detalle(
            cotizacion, detalle_data, cotizacion.empresa, self.request.user, validar_matriz=False,
            precios_talla_previos=_precios_por_talla(
                PedidoDetalleTalla.objects.filter(pedido_detalle__pedido=pedido), "pedido_detalle"
            ),
        )
        _save_servicios_extras(cotizacion, servicios_extras_data)
        # #1832: sus totales, recalculados de sus renglones; el anticipo ya se revisó en
        # el pedido con los mismos importes.
        subtotales.recalcular_totales_cotizacion(cotizacion, revisar_anticipo=False)

    def _get_bloqueos_edicion_estricta(self, pedido):
        """Bloqueos de la edición estricta de mesa de control, en UNA consulta sobre
        la fila del pedido (EC-776): un ``ArraySubquery`` por tipo de documento y un
        ``EXISTS`` por vínculo de renglón.

        Sólo la lista de documentos (lo que expone ``id``/``folio``/``estatus``) se
        acota a la empresa del pedido: un documento de otra empresa ligado al pedido
        (dato heredado) no se muestra. Los ``EXISTS`` de renglón NO se acotan: son la
        garantía con la que ``_save_pedido_detalle`` borra renglones y tallas
        sobrantes y ``_save_pedido_servicios_extras`` borra servicios extras, y un
        vínculo de cualquier empresa lo rompería (``FacturaDetalle`` es PROTECT ->
        500; picking, órdenes y reservas son CASCADE -> borraría filas de otra
        empresa). Sólo informan ``tipo`` y ``accion_requerida``, así que no exponen
        nada del documento ajeno.

        No se revisan entregas ni devoluciones (``EntregaDetalle`` y
        ``DevolucionDetalle`` son CASCADE sobre el renglón): quitar un renglón con
        ellas las borra sin bloqueo. Tampoco las reservas canceladas o liberadas, ni
        los renglones de un picking cancelado: cancelarlo es justo la acción que se
        pide; sus líneas (y las de su packing y despacho, ya cancelados) se borran en
        cascada con el renglón que se quita.

        Mismo shape que antes: los tipos en el mismo orden, los documentos de cada
        tipo por ``id`` y ``estatus`` con el tipo de su columna (texto en factura y
        picking, entero en las órdenes de producción; el JSONB lo conserva).
        """
        misma_empresa = {"empresa_id": OuterRef("empresa_id")}
        # (tipo, queryset, campo id, campo folio, campo estatus, acción requerida)
        documentos = [
            (
                "factura_emitida",
                Factura.objects.filter(activo=True, estatus=Factura.FacturaStatus.EMITIDA),
                "id", "folio", "estatus",
                ACCIONES_BLOQUEO_MESA_CONTROL["factura_emitida"],
            ),
            (
                "orden_bordado_activa",
                OrdenesBordado.objects.filter(activo=True),
                "id", "folio_bordado", "estatus_bordado",
                ACCIONES_BLOQUEO_MESA_CONTROL["orden_bordado_activa"],
            ),
            (
                "orden_reflejante_activa",
                OrdenesReflejante.objects.filter(activo=True),
                "id", "folio_reflejante", "estatus_reflejante",
                ACCIONES_BLOQUEO_MESA_CONTROL["orden_reflejante_activa"],
            ),
            (
                "orden_corte_manga_activa",
                OrdenesCorteManga.objects.filter(activo=True),
                "id", "folio_ocm", "estatus_corte",
                ACCIONES_BLOQUEO_MESA_CONTROL["orden_corte_manga_activa"],
            ),
            (
                "orden_produccion_activa",
                OrdenProduccion.objects.filter(activo=True),
                "op_id", "folio_op", "estatus_op",
                ACCIONES_BLOQUEO_MESA_CONTROL["orden_produccion_activa"],
            ),
            (
                "picking_activo",
                Picking.objects.exclude(estado=Picking.Estado.CANCELADO),
                "id", "folio", "estado",
                ACCIONES_BLOQUEO_MESA_CONTROL["picking_activo"],
            ),
        ]

        reserva_viva = ~Q(
            estado__in=[
                inventario_reservas.Estado.CANCELADA,
                inventario_reservas.Estado.LIBERADA,
            ]
        )
        en_el_pedido = {"pedido_detalle__pedido_id": OuterRef("pk")}
        # (tipo, querysets que lo activan, acción requerida). Varios querysets bajo un
        # mismo ``tipo`` se combinan con OR en una sola anotación.
        vinculos = [
            (
                "factura_detalle_ligado",
                [
                    FacturaDetalle.objects.filter(**en_el_pedido),
                    # Líneas de un servicio extra (#744): ``_save_pedido_servicios_extras``
                    # borra los sobrantes y la FK es PROTECT.
                    FacturaDetalle.objects.filter(pedido_servicio_extra__pedido_id=OuterRef("pk")),
                    # Líneas ligadas solo a una talla (``pedido_detalle_talla`` es PROTECT
                    # e independiente de ``pedido_detalle``).
                    FacturaDetalle.objects.filter(pedido_detalle_talla__pedido_detalle__pedido_id=OuterRef("pk")),
                ],
                ACCIONES_BLOQUEO_MESA_CONTROL["factura_detalle_ligado"],
            ),
            (
                "nota_credito_ligada",
                [
                    NotaCreditoDetalle.objects.filter(factura_detalle__pedido_detalle__pedido_id=OuterRef("pk")),
                    NotaCreditoDetalle.objects.filter(factura_detalle__pedido_servicio_extra__pedido_id=OuterRef("pk")),
                    NotaCreditoDetalle.objects.filter(
                        factura_detalle__pedido_detalle_talla__pedido_detalle__pedido_id=OuterRef("pk")
                    ),
                ],
                ACCIONES_BLOQUEO_MESA_CONTROL["nota_credito_ligada"],
            ),
            (
                "orden_bordado_detalle_ligado",
                [OrdenBordadoDetalle.objects.filter(**en_el_pedido)],
                ACCIONES_BLOQUEO_MESA_CONTROL["orden_bordado_detalle_ligado"],
            ),
            (
                "orden_reflejante_detalle_ligado",
                [OrdenReflejanteDetalle.objects.filter(**en_el_pedido)],
                ACCIONES_BLOQUEO_MESA_CONTROL["orden_reflejante_detalle_ligado"],
            ),
            (
                "orden_corte_manga_detalle_ligado",
                [OrdenCorteMangaDetalle.objects.filter(**en_el_pedido)],
                ACCIONES_BLOQUEO_MESA_CONTROL["orden_corte_manga_detalle_ligado"],
            ),
            (
                "orden_produccion_detalle_ligado",
                [OrdenProduccionDetalle.objects.filter(**en_el_pedido)],
                ACCIONES_BLOQUEO_MESA_CONTROL["orden_produccion_detalle_ligado"],
            ),
            (
                "picking_detalle_ligado",
                [PickingDetalle.objects.filter(**en_el_pedido).exclude(picking__estado=Picking.Estado.CANCELADO)],
                ACCIONES_BLOQUEO_MESA_CONTROL["picking_detalle_ligado"],
            ),
            (
                "reserva_inventario_activa",
                [inventario_reservas.objects.filter(reserva_viva, **en_el_pedido)],
                ACCIONES_BLOQUEO_MESA_CONTROL["reserva_inventario_activa"],
            ),
            (
                "reserva_talla_activa",
                [
                    inventario_reservas.objects.filter(
                        reserva_viva,
                        pedido_detalle_talla__pedido_detalle__pedido_id=OuterRef("pk"),
                    )
                ],
                ACCIONES_BLOQUEO_MESA_CONTROL["reserva_talla_activa"],
            ),
        ]

        def alguno(subs):
            if len(subs) == 1:
                return Exists(subs[0])
            return ExpressionWrapper(
                reduce(operator.or_, (Q(Exists(sub)) for sub in subs)), output_field=BooleanField()
            )

        anotaciones = {
            tipo: ArraySubquery(
                qs.filter(pedido_id=OuterRef("pk"), **misma_empresa)
                .order_by(campo_id)
                .values(doc=JSONObject(id=campo_id, folio=campo_folio, estatus=campo_estatus))
            )
            for tipo, qs, campo_id, campo_folio, campo_estatus, _ in documentos
        }
        anotaciones.update({tipo: alguno(subs) for tipo, subs, _ in vinculos})
        hay = (
            Pedido.objects.filter(pk=pedido.pk)
            .annotate(**anotaciones)
            .values(*anotaciones)
            .first()
        ) or {}

        bloqueos = []
        for tipo, _, _, _, _, accion in documentos:
            for doc in hay.get(tipo) or []:
                bloqueos.append(
                    {
                        "tipo": tipo,
                        "id": doc["id"],
                        "folio": doc["folio"],
                        "estatus": doc["estatus"],
                        "accion_requerida": accion,
                    }
                )
        for tipo, _, accion in vinculos:
            if hay.get(tipo):
                bloqueos.append({"tipo": tipo, "accion_requerida": accion})

        return bloqueos

    def _build_editar_mesa_control_contexto(self, pedido, bloqueos=None):
        bloqueos = list(bloqueos or [])
        editable = len(bloqueos) == 0
        return {
            "pedido_id": pedido.pk,
            "folio": pedido.folio,
            "editable": editable,
            "modo": MODO_EDICION_MESA_CONTROL,
            "requiere_ids_detalle": True,
            "permite_eliminar_renglones": True,
            "permite_eliminar_tallas": True,
            "permite_eliminar_servicios_extras": True,
            "requiere_cancelacion_previa": not editable,
            "codigo": None if editable else "pedido_con_bloqueos",
            "mensaje": (
                "Pedido editable desde mesa de control."
                if editable
                else (
                    "El pedido tiene documentos operativos/contables/logísticos "
                    "ligados. Deben cancelarse o darse de baja manualmente antes "
                    "de editarlo desde mesa de control."
                )
            ),
            "bloqueos": bloqueos,
            "tipos_bloqueo": [item.get("tipo") for item in bloqueos],
        }

    def _incluye_cancelados(self):
        """Un cancelado queda ``activo=False`` (#1118): solo se lee en el detalle y en el
        listado con ``?estatus=5`` explícito. Ninguna escritura lo encuentra."""
        accion = getattr(self, "action", None)
        if accion == "retrieve":
            return True
        return accion in ("list", "kpis_mesa") and Pedido.ESTATUS_CANCELADO in (estatus_param(  # #1144
            self.request, {e for e, _ in Pedido.CHOICES_ESTATUS}) or ())

    def get_queryset(self):
        user = self.request.user
        # Queryset base + aislamiento multi-tenant, común a todas las acciones.
        # El predicado vive en ``ventas.scope`` para que el buscador global
        # (``/api/v1/search/``) reutilice EXACTAMENTE éste y no una copia que
        # pueda separarse de él: superuser ve todo, y sin empresa no se ve nada
        # (antes ese usuario no caía en ninguna rama y se llevaba los pedidos de
        # todas las empresas).
        base = super().get_queryset()
        if self._incluye_cancelados():  # #1118
            base = Pedido.objects.filter(pedidos_leibles_q())
        qs = pedidos_visibles(base, user)
        # ``?mis_pedidos=true``: sólo los pedidos que nacieron de una cotización
        # creada por el usuario autenticado. El vendedor no vive en ``Pedido``,
        # se resuelve por la cadena ``pedido.cotizacion.vendedor``. Ambos
        # eslabones son NULL-ables, así que el INNER JOIN deja fuera por sí solo
        # los pedidos sin cotización de origen — que es lo buscado: no son de
        # nadie. El usuario sale del token, nunca del query string.
        mis_pedidos = self.request.query_params.get("mis_pedidos", "")
        if mis_pedidos.lower() in ("true", "1"):
            qs = qs.filter(cotizacion__vendedor=user)
        # ``?q=`` busca en folio, OC y los datos del cliente congelados en el pedido
        # (EC-757): todo en la tabla ``pedidos``, sin JOIN, con los índices trigram
        # de nombre y razón social. ``?folio=`` sigue buscando solo el folio. Si ``q``
        # es un id ("123", "#123", #1864: el "#<id>" que el front pinta en un pedido
        # sin folio), también trae ese pedido, siempre dentro del alcance de arriba.
        q = q_param(self.request)
        if q:
            condicion = reduce(operator.or_, (Q(**{f"{c}__icontains": q}) for c in self.CAMPOS_BUSQUEDA))
            if (pk := id_de_busqueda(q)) is not None:
                condicion |= Q(pk=pk)
            qs = qs.filter(condicion)
        folio = (self.request.query_params.get("folio") or "").strip()
        if folio:
            qs = qs.filter(folio__icontains=folio)
        # ``estatus``/``sin_clasificar`` sólo en el listado — mismo motivo que
        # ``CotizacionViewSet._apply_filters``: un filtro suelto que se cuele a
        # una acción de detalle (``get_object()`` también pasa por aquí) puede
        # devolver 404 sobre un pedido que existe y es visible. Pensados para
        # la pestaña "Programación de pedidos" de mesa de control. Las acciones de
        # ``pedidos_listado.ACCIONES_FILTRADAS`` (EC-782) filtran igual que el listado.
        accion = getattr(self, "action", None)
        if accion in pedidos_listado.ACCIONES_FILTRADAS:
            estatus_list = estatus_param(
                self.request, {e for e, _ in Pedido.CHOICES_ESTATUS}
            )
            if estatus_list:
                qs = qs.filter(estatus__in=estatus_list)
            sin_clasificar = self.request.query_params.get("sin_clasificar", "")
            if sin_clasificar.lower() in ("true", "1"):
                qs = qs.filter(clasificacion__isnull=True)
            # ``programado``: pedidos con al menos una entrada en
            # ``programacion_conf.programaciones`` (lo que deja
            # ``PATCH /pedidos/{id}/programar/``). El índice ``0`` extrae el
            # primer elemento del arreglo JSON; si la llave no existe o el
            # arreglo está vacío, la extracción da NULL y ``isnull=False`` lo
            # descarta — no hace falta comprobar la existencia de la llave por
            # separado. Funciona igual en Postgres y SQLite (settings de test).
            programado = self.request.query_params.get("programado", "")
            if programado.lower() in ("true", "1"):
                qs = qs.filter(programacion_conf__programaciones__0__isnull=False)
            # ``?con_muestras=true``: pedidos con al menos una línea de muestra.
            con_muestras = self.request.query_params.get("con_muestras", "")
            if con_muestras.lower() in ("true", "1"):
                qs = qs.filter(Exists(
                    PedidoDetalle.objects.filter(pedido_id=OuterRef("pk")).exclude(linea_no_muestra_q(""))
                ))
            # ``?cliente=``, ``?sucursal=``, ``?vendedor=`` (el de la cotización de
            # origen, como ``?mis_pedidos=``) y ``?fecha_desde=``/``?fecha_hasta=``
            # sobre el día local de ``created_at`` (#948): se ignoraban y llegaba el
            # listado completo. Mismos lectores que los listados de Compras
            # (``filtrar_listado_compras``): inválido → 400; un id ajeno no trae
            # filas. Van en la misma consulta, por FK indexada.
            for nombre, campo in (
                ("cliente", "cliente_id"), ("sucursal", "sucursal_id"), ("vendedor", "cotizacion__vendedor_id"),
            ):
                valor = entero_param(self.request, nombre)
                if valor is not None:
                    qs = qs.filter(**{campo: valor})
            fecha_desde, fecha_hasta = rango_fechas(self.request)
            if fecha_desde:
                qs = qs.filter(created_at__date__gte=fecha_desde)
            if fecha_hasta:
                qs = qs.filter(created_at__date__lte=fecha_hasta)
            # Filtros de columna de EC-782 (moneda, clasificación, confirmación,
            # meses, rangos de importe y muestras), sobre columnas de ``pedidos``.
            ver_importes = puede_ver_contabilidad(user)
            qs = pedidos_listado.filtrar(self.request, qs, ver_importes)
            # ``piezas``/``piezas_muestra`` y el resto de columnas son subqueries por
            # FK indexada (nada de JOINs multivaluados): ni el filtro ni el orden por
            # ellas multiplican filas. ``kpis-mesa`` sólo anota piezas si filtra por
            # ellas. ``piezas_programables`` no se anota: hoy es igual a ``piezas`` y
            # el serializer la lee de ahí (EC-776).
            if accion in pedidos_listado.ACCIONES_CON_COLUMNAS or pedidos_listado.filtra_piezas(self.request):
                qs = pedidos_listado.filtrar_piezas(self.request, pedidos_listado.anotar_piezas(qs))
            if accion in pedidos_listado.ACCIONES_CON_COLUMNAS:
                qs = pedidos_listado.anotar_columnas(qs)
        # El shape de detalle (retrieve/create/update) serializa ``detalles`` +
        # ``tallas`` vía ``PedidoSerializer``: se prefetchean para evitar el N+1.
        # El listado usa ``PedidoListSerializer`` (escalares y ``parcialidades``) y NO los
        # toca, así que ahí se omite el prefetch — es lo que baja el tiempo del
        # listado de ~15s a <1s. ``documentos`` sólo lo añade ``retrieve()``.
        # ``editar-mesa-control-contexto`` tampoco: sólo lee ``pk`` y ``folio``
        # del pedido; los bloqueos van por su propia consulta (EC-776). Ni
        # ``editar-mesa-control``: de ``get_object()`` sólo usa el ``pk`` para
        # el ``select_for_update`` y la respuesta vuelve a traer el pedido con
        # su propio prefetch.
        if getattr(self, "action", None) not in (
            "list", "cancelar", "editar_mesa_control_contexto", "editar_mesa_control",
            "exportar", "kpis_mesa", "opciones",
        ):
            qs = qs.prefetch_related(
                _pedido_detalles_prefetch(),
                _pedido_servicios_extras_prefetch(),
            )
        # Listado más reciente primero; ``-id`` como desempate estable.
        # ``nulls_last``: ``Pedido.created_at`` se agregó como NULL-able
        # (migración 0007) y los pedidos previos siguen en NULL; en PostgreSQL
        # un DESC los pondría al principio del listado.
        # Es el orden por defecto (EC-619): ``OrdenamientoEstableFilter`` (EC-757)
        # corre después de ``get_queryset`` y sólo lo reemplaza con un ``?ordering=``
        # de la lista blanca ``ordering_fields``, con ``id`` como desempate.
        return qs.order_by(F("created_at").desc(nulls_last=True), "-id")

    def _exigir_permiso_campos_contabilidad(self, request):
        """#537: lo que la lectura le oculta (importes, forma/método de pago, uso
        CFDI) tampoco lo puede escribir. Corre ANTES de validar el payload: un 400
        por el valor (p. ej. anticipo contra gran_total) le dejaría deducir lo oculto,
        así que con cualquier valor la respuesta es el mismo 403. Escribirlos exige
        contabilidad de ventas, aunque compras ya los vea (EC-784).

        Quien SÍ ve los importes pero no los escribe (compras, contabilidad) puede
        reenviarlos sin cambio —un formulario que devuelve lo que leyó—: sólo se
        rechaza si el valor cambia. A quien no los ve se le rechaza con sólo
        mandarlos: aceptarle el valor exacto le dejaría adivinarlo (200 si acierta).
        """
        user = request.user
        if puede_modificar_importes_pedido(user):
            return
        campos = self.get_serializer().fields
        escribibles = {n for n, f in campos.items() if not f.read_only}
        enviados = sorted(set(CAMPOS_CONTABILIDAD_PEDIDO) & escribibles & set(request.data))
        if not enviados:
            return
        pedido = self.get_object()  # un pedido ajeno sigue siendo 404, no 403
        if puede_ver_contabilidad(user):
            enviados = [n for n in enviados if self._cambia_campo(campos[n], pedido, request.data[n])]
        if enviados:
            raise PermissionDenied(f"No puedes modificar: {', '.join(enviados)}.")

    @staticmethod
    def _cambia_campo(campo, pedido, valor):
        """``True`` si ``valor`` (crudo del payload) cambia lo guardado, comparado ya
        interpretado por el propio campo del serializer: ``"1.00"`` y ``Decimal("1")``,
        ``"true"`` y ``True`` o ``"16"`` y ``16`` son iguales. En los choices, ``""`` y
        ``None`` también (``forma_pago`` vacía). Un valor que el campo no acepta cuenta
        como cambio: 403, igual que antes, sin el 400 de la validación."""
        try:
            nuevo = campo.run_validation(valor)
        except (ValidationError, DjangoValidationError, TypeError, ValueError):
            return True
        actual = getattr(pedido, campo.source)
        if isinstance(campo, ChoiceField):
            return (nuevo or "") != (actual or "")
        return nuevo != actual

    def _filtrar_respuesta_contabilidad(self, response):
        # Mismo filtro que ``retrieve`` y ``editar-mesa-control``: la respuesta del
        # alta o la edición no muestra lo que el detalle oculta.
        response.data = filtrar_campos_contabilidad_pedido(response.data, self.request.user)
        return response

    def create(self, request, *args, **kwargs):
        exigir_empresa_activa(request.user)  # #1036: 400 explícito antes de validar
        return self._filtrar_respuesta_contabilidad(super().create(request, *args, **kwargs))

    def update(self, request, *args, **kwargs):
        # ``partial_update`` pasa por aquí con ``partial=True``.
        self._exigir_permiso_campos_contabilidad(request)
        return self._filtrar_respuesta_contabilidad(super().update(request, *args, **kwargs))

    def perform_create(self, serializer):
        # Mismos controles que ``perform_update`` (#532): clasificación y confirmación
        # son de mesa de control; nacer CANCELADO no existe (``/cancelar/``).
        datos = serializer.validated_data
        if datos.get("estatus") == Pedido.ESTATUS_CANCELADO:
            raise ValidationError({"estatus": "Para cancelar usa POST /pedidos/{id}/cancelar/."})
        if {"clasificacion", "fecha_confirmacion"} & set(datos):
            self._require_mesa_control(self.request.user)
        empresa = self.request.user.empresa
        with transaction.atomic():
            pedido = serializer.save(empresa=empresa)
            # #1832: ``subtotal`` y ``gran_total`` del servidor (sin renglones: los cargos).
            subtotales.recalcular_totales_pedido(pedido)
            self._asignar_folio(pedido, empresa)
            self._snapshot_facturacion(pedido)

    def perform_update(self, serializer):
        # ``clasificacion``/``fecha_confirmacion`` viajan en el PATCH normal del
        # pedido (mismo endpoint que ya consume el frontend, sin URL nueva),
        # pero solo mesa de control puede tocarlos — igual que
        # ``editar-mesa-control``/``programar``, sólo que aquí el gate aplica
        # nada más si esos dos campos vienen en el body; el resto del pedido
        # sigue editable normal por cualquiera con acceso al pedido.
        campos_mesa_control = {"clasificacion", "fecha_confirmacion"}
        if campos_mesa_control & set(serializer.validated_data.keys()):
            self._require_mesa_control(self.request.user)
        # La restricción #537 (campos de contabilidad) ya corrió en ``update()``,
        # antes de validar el payload. #1886: con una factura timbrada vigente, el método
        # y la forma de pago ya van en su CFDI y no cambian.
        errores_cfdi = errores_pago_con_cfdi_vigente(serializer.instance, serializer.validated_data)
        if errores_cfdi:
            raise ValidationError(errores_cfdi)
        self._validar_cambio_estatus(serializer.instance, serializer.validated_data.get("estatus"))
        self._validar_vaciado_confirmacion(serializer.instance, serializer.validated_data)
        nuevo_cliente = serializer.validated_data.get("cliente")
        cambio_cliente = nuevo_cliente is not None and nuevo_cliente.pk != serializer.instance.cliente_id
        with transaction.atomic():
            pedido = serializer.save()
            # #1832: como en la cotización. El anticipo contra el total sólo si el PATCH
            # trae montos (EC-571).
            subtotales.recalcular_totales_pedido(
                pedido,
                revisar_anticipo=not subtotales.CAMPOS_QUE_REVISAN_ANTICIPO.isdisjoint(serializer.validated_data),
            )
        if cambio_cliente:
            _vaciar_foto_cliente(pedido)
            self._snapshot_facturacion(pedido)
        # ``UpdateModelMixin.update`` vacía el prefetch de ``serializer.instance``
        # después de este método y la respuesta recargaba renglones y tallas uno
        # por uno (N+1, y sin el orden por ``id`` del GET). Se serializa una
        # instancia recargada con el mismo prefetch que el detalle.
        serializer.instance = self.get_queryset().select_related("cotizacion").get(pk=serializer.instance.pk)
        serializer.context.update(self._contexto_detalle(serializer.instance))

    @staticmethod
    def _exigir_programacion_cubre_surtido(pedido, programaciones):
        """Lo que almacén ya surtió hacia un destino (pickings y líneas vivos) no puede
        quedar sin programación: reprogramar por debajo dejaría piezas surtidas sin
        destino. Para bajar más, primero se cancela el picking. Una consulta agrupada.
        Devuelve lo surtido por destino, que la validación de existencia reutiliza."""
        surtido = dict(
            PickingDetalle.objects.filter(picking__pedido=pedido, picking__programacion_destino__isnull=False)
            .exclude(picking__estado=Picking.Estado.CANCELADO)
            .exclude(estado=PickingDetalle.EstadoLinea.CANCELADA)
            .order_by()
            .values_list("picking__programacion_destino")
            .annotate(total=Sum("cantidad_solicitada"))
        )
        programado = {}
        for p in programaciones:
            programado[p["destino"]] = programado.get(p["destino"], 0) + int(p["cantidad"] or 0)
        faltan = [
            f"{destino}: {int(total)} pzs ya surtidas, {programado.get(destino, 0)} programadas"
            for destino, total in sorted(surtido.items())
            if total and programado.get(destino, 0) < total
        ]
        if faltan:
            raise ValidationError({"programaciones": (
                "No puedes programar menos de lo que almacén ya surtió (" + "; ".join(faltan)
                + "). Cancela primero el picking."
            )})
        return surtido

    def _exigir_existencia_programada(self, pedido, programaciones, surtido):
        """Programar exige existencia: lo programado a cada destino, menos lo que almacén
        ya surtió ahí, tiene que estar cubierto por el ALM-00 de la sucursal del pedido
        en tallas que llevan ese servicio (EMBARQUE y APARTADO: cualquier talla), sin
        contar dos veces una pieza. Se revisa cada combinación de servicios: dos destinos
        no pueden apoyarse en las mismas piezas. Mismo cálculo que el ``GET``
        (``_cobertura_alm00``). Solo valida: no reserva ni mueve inventario.

        Bajar, quitar o solo cambiar comentarios no pide existencia: se valida cuando
        algún destino sube respecto a lo guardado. Si no alcanza,
        ``ProgramacionSinExistencia`` (400) y no se guarda nada. Consultas solo si algún
        destino sube: las de ``_cobertura_alm00``."""
        from ventas.services.programacion_service import _DESTINOS_POR_SERVICIO

        def por_destino(items):
            total = {}
            for p in items:
                total[p.get("destino")] = total.get(p.get("destino"), 0) + int(p.get("cantidad") or 0)
            return total

        nuevo = por_destino(programaciones)
        previo = por_destino((pedido.programacion_conf or {}).get("programaciones") or [])
        if not any(cantidad > previo.get(destino, 0) for destino, cantidad in nuevo.items()):
            return
        demanda = {}
        for destino, cantidad in nuevo.items():
            por_surtir = cantidad - int(surtido.get(destino) or 0)
            if por_surtir > 0:
                demanda[destino] = por_surtir
        if not demanda:
            return

        tallas, cobertura, sin_destino = self._cobertura_alm00(pedido)
        # Como el tope del WMS (``validar_tope_programado``), lo surtido en pickings viejos
        # sin destino cuenta contra el total programado: ningún grupo de destinos puede
        # surtir más que la demanda total menos esas piezas.
        tope = sum(demanda.values()) - sin_destino
        if tope <= 0:
            return
        campos = dict(_DESTINOS_POR_SERVICIO)

        def lleva(talla, destinos):
            return any(d not in campos or getattr(talla, campos[d]) for d in destinos)

        # Cada combinación de servicios con demanda y, si hay EMBARQUE o APARTADO, todo
        # junto: lo que piden no puede pasar de lo cubierto en las tallas que los llevan.
        servicios = [d for d, _ in _DESTINOS_POR_SERVICIO if d in demanda]
        grupos = [g for n in range(1, len(servicios) + 1) for g in combinations(servicios, n)]
        if any(d not in campos for d in demanda):
            grupos.append(tuple(demanda))
        fallas = []
        for grupo in grupos:
            # Solo la combinación mínima: si ya falló una más chica, no se repite.
            if any(set(previa) < set(grupo) for previa, _, _ in fallas):
                continue
            pide = min(sum(demanda[d] for d in grupo), tope)
            hay = sum(cobertura[t.pk]["cubierto"] for t in tallas if lleva(t, grupo))
            if pide > hay:
                fallas.append((grupo, pide, hay))
        if not fallas:
            return

        existencias = []
        for t in ordenar_tallas(tallas, grupo=lambda t: t.pedido_detalle_id):
            cob = cobertura[t.pk]
            if cob["pendiente"] <= cob["cubierto"] or not any(lleva(t, g) for g, _, _ in fallas):
                continue
            det = t.pedido_detalle
            existencias.append({
                "pedido_detalle_talla_id": t.pk,
                "pedido_detalle_id": t.pedido_detalle_id,
                "sku": (t.variante.sku if t.variante else t.sku_muestra) or None,
                "producto": det.producto.nombre if det.producto else det.producto_nombre_externo,
                "talla": t.talla.nombre,
                "requerido": cob["pendiente"],
                "disponible": cob["disponible"],
                "faltante": cob["pendiente"] - cob["cubierto"],
            })

        def etiqueta(grupo):
            return " + ".join(grupo) if all(d in campos for d in grupo) or len(grupo) == 1 else "En total"

        resumen = "; ".join(
            f"{etiqueta(g)}: programas {pide} pzs por surtir y solo hay existencia para {hay}"
            for g, pide, hay in fallas
        )
        texto = f"Sin existencia suficiente en {self.ALMACEN_SURTIDO} para programar. {resumen}."
        if existencias:
            detalle = ", ".join(
                f"{e['sku'] or e['producto']} ({e['talla']}) {e['faltante']} pzs" for e in existencias[:5]
            )
            mas = f" y {len(existencias) - 5} más" if len(existencias) > 5 else ""
            texto += f" Faltan: {detalle}{mas}."
        raise ProgramacionSinExistencia(texto, existencias)

    # Destinos que mueven la prenda por SKU: una talla pendiente de SKU (#731) no
    # puede ir ahí. APARTADO no se valida: apartar no consume la variante.
    DESTINOS_REQUIEREN_SKU = {
        "BORDADO": "lleva_bordado", "REFLEJANTE": "lleva_reflejante",
        "CORTE_MANGA": "lleva_corte_manga", "EMBARQUE": None,
    }

    @staticmethod
    def _pendiente_sku_q(empresa_id):
        """Anotación ``pendiente_sku``: talla de catálogo (no muestra) sin variante de un
        producto que sí tiene variantes en la empresa. Subconsulta por FK indexada."""
        from catalogo.models import ProductoVariante
        no_muestra = (Q(pedido_detalle__producto_nombre_externo__isnull=True)
                      | Q(pedido_detalle__producto_nombre_externo=""))
        catalogo = (Q(variante__isnull=True, pedido_detalle__producto__isnull=False) & no_muestra
                    & Exists(ProductoVariante.objects.filter(
                        producto_id=OuterRef("pedido_detalle__producto_id"), empresa_id=empresa_id)))
        # Muestra sin SKU de producción vinculado: tampoco tiene SKU.
        muestra = ~no_muestra & (Q(sku_muestra__isnull=True) | Q(sku_muestra=""))
        return ExpressionWrapper(catalogo | muestra, output_field=BooleanField())

    def _exigir_sin_pendientes_sku(self, pedido, programaciones):
        """Lo programado a BORDADO/REFLEJANTE/CORTE_MANGA/EMBARQUE no puede exceder las
        piezas con SKU que llevan ese destino: las tallas pendientes de SKU no se
        programan. Una consulta."""
        programado = {}
        for p in programaciones:
            if p["destino"] in self.DESTINOS_REQUIEREN_SKU:
                programado[p["destino"]] = programado.get(p["destino"], 0) + int(p["cantidad"] or 0)
        if not programado:
            return
        tallas = list(
            PedidoDetalleTalla.objects.filter(pedido_detalle__pedido=pedido)
            .annotate(pendiente_sku=self._pendiente_sku_q(pedido.empresa_id))
            .order_by("pedido_detalle_id", "id")
            .values("id", "pedido_detalle_id", "cantidad", "pendiente_sku", "talla__nombre",
                    "pedido_detalle__producto__nombre", "pedido_detalle__producto_nombre_externo", "lleva_bordado", "lleva_reflejante",
                    "lleva_corte_manga")
        )
        errores = []
        for destino, cantidad in sorted(programado.items()):
            campo = self.DESTINOS_REQUIEREN_SKU[destino]
            alcance = [t for t in tallas if campo is None or t[campo]]
            pendientes = [t for t in alcance if t["pendiente_sku"]]
            con_sku = sum(t["cantidad"] for t in alcance if not t["pendiente_sku"])
            if pendientes and cantidad > con_sku:
                detalle = ", ".join(
                    f"renglón {t['pedido_detalle_id']} ({t['pedido_detalle__producto__nombre'] or t['pedido_detalle__producto_nombre_externo']}) "
                    f"talla {t['talla__nombre']} [pedido_detalle_talla_id={t['id']}]"
                    for t in pendientes
                )
                errores.append(
                    f"{destino}: programas {cantidad} pzs y solo {con_sku} tienen SKU. "
                    f"Pendientes de SKU: {detalle}."
                )
        if errores:
            raise ValidationError({"programaciones": (
                "No se pueden programar tallas pendientes de SKU. " + " ".join(errores)
            )})

    @staticmethod
    def _exigir_programable(pedido):
        """Solo se programa un pedido confirmado y no cancelado (EC-750). Sin consultas:
        ambos campos vienen en la fila ya cargada (con lock en el PATCH)."""
        if pedido.estatus == Pedido.ESTATUS_CANCELADO:
            raise ValidationError({"estatus": "El pedido está CANCELADO; no se puede programar."})
        if pedido.fecha_confirmacion is None:
            raise ValidationError({"fecha_confirmacion": "Confirma el pedido antes de programarlo."})

    @staticmethod
    def _validar_vaciado_confirmacion(pedido, validated_data):
        """Un pedido ya programado no pierde su confirmación (EC-750): vaciarla dejaría una
        programación de un pedido sin confirmar. Primero se quita la programación."""
        if "fecha_confirmacion" not in validated_data or validated_data["fecha_confirmacion"] is not None:
            return
        programaciones = (pedido.programacion_conf or {}).get("programaciones") if isinstance(
            pedido.programacion_conf, dict
        ) else None
        if pedido.fecha_confirmacion is not None and programaciones:
            raise ValidationError({"fecha_confirmacion": (
                "El pedido ya está programado; quita la programación antes de vaciar la confirmación."
            )})

    def _validar_cambio_estatus(self, pedido, nuevo):
        """CANCELADO es terminal y solo se pone con ``POST /pedidos/{id}/cancelar/``."""
        if nuevo is None or nuevo == pedido.estatus:
            return
        if pedido.estatus == Pedido.ESTATUS_CANCELADO:
            raise ValidationError({"estatus": "Un pedido CANCELADO no cambia de estatus."})
        if nuevo == Pedido.ESTATUS_CANCELADO:
            raise ValidationError({"estatus": "Para cancelar usa POST /pedidos/{id}/cancelar/."})

    @action(detail=True, methods=["post"], url_path="cancelar")
    def cancelar(self, request, pk=None):
        """Cancela y da de baja el pedido. Solo mesa de control, sin documentos vivos y con
        ``motivo``. En una transacción devuelve el inventario que se descontó al autorizar,
        libera sus reservas activas y deja el motivo en la auditoría."""
        self._require_mesa_control(request.user)
        motivo = str(request.data.get("motivo") or "").strip() if hasattr(request.data, "get") else ""
        if not motivo:
            raise ValidationError({"motivo": "Indica el motivo de la cancelación."})
        exigir_largo_motivo(motivo)
        pedido = self.get_object()
        with transaction.atomic():
            pedido = Pedido.objects.select_for_update(of=("self",)).get(pk=pedido.pk)
            if pedido.estatus == Pedido.ESTATUS_CANCELADO:
                raise ValidationError({"pedido": "El pedido ya está cancelado."})
            self._exigir_pedido_sin_documentos_vivos(pedido)
            ocs_marcadas = self._ocs_del_pedido_cancelado(pedido, request.user)
            pre_ordenes = self._cancelar_pre_ordenes_del_pedido(pedido, request.user, motivo)
            entradas = self._devolver_inventario_pedido(pedido)
            # Movimiento y auditoría de inventario: los mismos helpers de autorizar.
            inventario = CotizacionViewSet()
            if entradas:
                inventario._registrar_movimiento_inventario_pedido(
                    pedido=pedido, user=request.user, items=entradas, tipo_movimiento=TipoMovimiento.ENTRADA,
                    observaciones=f"Reintegro por cancelación del pedido {pedido.folio or pedido.pk}",
                )
                inventario._registrar_auditoria_inventario_pedido(
                    pedido=pedido, user=request.user, items=entradas, accion="ENTRADA", request=request
                )
            reservas = inventario_reservas.objects.filter(
                pedido_detalle__pedido=pedido, estado=inventario_reservas.Estado.ACTIVA
            ).update(estado=inventario_reservas.Estado.LIBERADA, fecha_devolucion=timezone.now())
            estatus_anterior = pedido.estatus
            pedido.estatus = Pedido.ESTATUS_CANCELADO
            pedido.activo = False
            pedido.motivo_cancelacion = motivo
            pedido.save(update_fields=["estatus", "activo", "motivo_cancelacion", "updated_at"])
            devuelto = [
                {"producto_id": e["producto_id"], "producto_variante_id": e["producto_variante_id"],
                 "cantidad": str(e["cantidad_movimiento"])}
                for e in entradas
            ]
            ip, user_agent = inventario._get_request_meta(request)
            AuditoriaEvento.objects.create(
                empresa_id=pedido.empresa_id, usuario=request.user, modulo="ventas", accion="CANCELAR",
                tabla="pedidos", id_registro=str(pedido.pk), ip=ip, user_agent=user_agent,
                antes_json={"estatus": estatus_anterior, "activo": True},
                despues_json={"estatus": pedido.estatus, "activo": False, "motivo": motivo,
                              "inventario_devuelto": devuelto, "reservas_liberadas": reservas,
                              "pre_ordenes_canceladas": pre_ordenes, "ordenes_compra_marcadas": ocs_marcadas},
            )
        return Response({
            "id": pedido.pk, "folio": pedido.folio, "estatus": pedido.estatus, "activo": False,
            "motivo": motivo, "inventario_devuelto": devuelto, "reservas_liberadas": reservas,
            "pre_ordenes_canceladas": pre_ordenes, "ordenes_compra_marcadas": ocs_marcadas,
        })

    def _ocs_del_pedido_cancelado(self, pedido, user):
        """400 si alguna OC ligada sigue en borrador o por autorizar (compras la cancela
        o la autoriza primero). Las autorizadas o en recepción no se cancelan solas:
        quedan con ``pedido_cancelado`` para que compras decida. Consultas fijas, no
        por OC (5 como máximo)."""
        from auditoria.bitacora import etiqueta_uniforme
        from auditoria.models import BitacoraDocumento
        from compras.models import OrdenCompra as OC
        from simple_history.utils import bulk_update_with_history
        E = OC.EstatusOrdenCompra
        ocs = list(
            OC.objects.filter(Q(pedido=pedido) | Q(pedidos=pedido), activo=True)
            .exclude(estatus__in=[E.CANCELADA, E.RECIBIDA]).distinct().order_by("pk").values("pk", "folio", "estatus")
        )
        abiertas = [
            {"id": o["pk"], "folio": o["folio"] or None, "estatus": o["estatus"]}  # "" → null
            for o in ocs if o["estatus"] in (E.BORRADOR, E.POR_AUTORIZAR)
        ]
        if abiertas:
            raise PedidoConOcAbiertas(abiertas)
        if not ocs:
            return []
        # #1403: una OC que también cubre otro pedido vivo no se marca; compras la
        # sigue necesitando. Una consulta con dos EXISTS (FK ``pedido`` y M2M ``pedidos``).
        vivo = Q(activo=True) & ~Q(estatus=Pedido.ESTATUS_CANCELADO) & ~Q(pk=pedido.pk)
        Liga = OC.pedidos.through
        otro_vivo = Exists(Pedido.objects.filter(vivo, pk=OuterRef("pedido_id"))) | Exists(
            Liga.objects.filter(ordencompra_id=OuterRef("pk"), pedido__in=Pedido.objects.filter(vivo)))
        marcar = list(OC.objects.filter(pk__in=[o["pk"] for o in ocs]).exclude(otro_vivo).order_by("pk"))
        if marcar:
            # #1404: con historial (``QuerySet.update`` no deja ``HistoricalOrdenCompra``) y
            # con el pedido que la causó. Un UPDATE y un INSERT de historial para todas.
            ahora = timezone.now()
            usuario = user if getattr(user, "pk", None) else None
            for oc in marcar:
                oc.pedido_cancelado, oc.fecha_pedido_cancelado, oc.updated_at = True, ahora, ahora
                oc.pedido_cancelado_origen = pedido
            bulk_update_with_history(
                marcar, OC, ["pedido_cancelado", "fecha_pedido_cancelado", "pedido_cancelado_origen", "updated_at"],
                default_user=usuario, default_change_reason=f"Pedido {pedido.folio or pedido.pk} cancelado"[:100],
            )
            # El estatus de la OC no cambia, así que la señal de la bitácora no lo ve: el
            # renglón se escribe aquí, con el pedido como origen (como retener/cerrar saldo).
            BitacoraDocumento.objects.bulk_create([
                BitacoraDocumento(
                    empresa_id=oc.empresa_id, sucursal_id=oc.sucursal_id, tipo_documento="orden_compra",
                    documento_id=str(oc.pk), folio=(oc.folio or "")[:60], accion=BitacoraDocumento.Accion.ESTATUS,
                    estatus_anterior=etiqueta_uniforme(oc.get_estatus_display())[:40],
                    estatus_nuevo="Pedido cancelado", estatus_codigo="PEDIDO_CANCELADO",
                    total=oc.gran_total, moneda_id=oc.moneda_id, origen_tipo="pedido", origen_id=pedido.pk,
                    usuario=usuario,
                )
                for oc in marcar
            ])
        marcadas = {oc.pk for oc in marcar}
        return [{"id": o["pk"], "folio": o["folio"]} for o in ocs if o["pk"] in marcadas]

    def _cancelar_pre_ordenes_del_pedido(self, pedido, user, motivo):
        """Cancela la pre-orden abierta del pedido y libera sus necesidades (las ya en OC
        quedan huérfanas), con evento ``cancelada`` y el motivo."""
        from produccion.models import PreOrdenProduccion as P
        from produccion.services import pre_orden_service
        canceladas = []
        # #1405: mismo criterio que ``pre_orden_service.cancelar``: también la convertida
        # cuya OP se canceló o ya no existe.
        convertida_sin_op = Q(estatus=P.Estatus.CONVERTIDA) & (
            Q(op__isnull=True) | Q(op__estatus_op=OrdenProduccion.EstatusOrdenProduccion.CANCELADO))
        for pk in P.objects.filter(
            Q(estatus__in=pre_orden_service.CANCELABLES) | convertida_sin_op, pedido=pedido,
        ).values_list("pk", flat=True):
            pre = pre_orden_service.cancelar(pk, user, motivo=f"pedido cancelado: {motivo}")
            canceladas.append({"id": pre.pk, "necesidades_liberadas": pre._liberadas,
                               "necesidades_huerfanas": pre._huerfanas})
        return canceladas

    @action(detail=True, methods=["post"], url_path="retener")
    def retener(self, request, pk=None):
        """Congela el pedido sin cancelarlo: mientras esté retenido no se surte, empaca
        ni despacha, ni se crean OP/OB/OR/OCM sobre él. Solo mesa de control; ``motivo``
        obligatorio. Lo que ya está abierto sigue; se cancela con su propio endpoint."""
        self._require_mesa_control(request.user)
        motivo = str(request.data.get("motivo") or "").strip() if hasattr(request.data, "get") else ""
        if not motivo:
            raise ValidationError({"motivo": "Indica el motivo de la retención."})
        exigir_largo_motivo(motivo)
        base = self.get_object()
        with transaction.atomic():
            pedido = Pedido.objects.select_for_update(of=("self",)).get(pk=base.pk)
            if pedido.estatus == Pedido.ESTATUS_CANCELADO:
                raise ValidationError({"pedido": "El pedido está cancelado."})
            if pedido.retenido:
                raise ValidationError({"pedido": "El pedido ya está retenido."})
            pedido.retenido, pedido.motivo_retencion = True, motivo
            pedido.fecha_retencion, pedido.retenido_por = timezone.now(), request.user
            pedido.save(update_fields=["retenido", "motivo_retencion", "fecha_retencion", "retenido_por", "updated_at"])
            self._auditar_retencion(request, pedido, "RETENER", {"retenido": False}, {"retenido": True, "motivo": motivo})
            registrar_bitacora(pedido, request.user, retenido=True)
        return Response(self._respuesta_retencion(pedido))

    @action(detail=True, methods=["post"], url_path="liberar")
    def liberar(self, request, pk=None):
        """Quita la retención; el pedido sigue su flujo donde iba. ``comentario`` opcional."""
        self._require_mesa_control(request.user)
        comentario = str(request.data.get("comentario") or "").strip()[:500] if hasattr(request.data, "get") else ""
        base = self.get_object()
        with transaction.atomic():
            pedido = Pedido.objects.select_for_update(of=("self",)).get(pk=base.pk)
            if not pedido.retenido:
                raise ValidationError({"pedido": "El pedido no está retenido."})
            antes = {"retenido": True, "motivo": pedido.motivo_retencion,
                     "fecha_retencion": pedido.fecha_retencion.isoformat() if pedido.fecha_retencion else None,
                     "retenido_por": pedido.retenido_por_id}
            pedido.retenido, pedido.motivo_retencion = False, ""
            pedido.fecha_retencion, pedido.retenido_por = None, None
            pedido.save(update_fields=["retenido", "motivo_retencion", "fecha_retencion", "retenido_por", "updated_at"])
            self._auditar_retencion(request, pedido, "LIBERAR", antes, {"retenido": False, "comentario": comentario})
            registrar_bitacora(pedido, request.user, retenido=False)
        return Response(self._respuesta_retencion(pedido))

    @staticmethod
    def _respuesta_retencion(pedido):
        return {
            "id": pedido.pk, "folio": pedido.folio, "retenido": pedido.retenido,
            "motivo_retencion": pedido.motivo_retencion, "fecha_retencion": pedido.fecha_retencion,
            "retenido_por": pedido.retenido_por_id,
            "retenido_por_nombre": retenido_por_nombre(pedido),
        }

    def _auditar_retencion(self, request, pedido, accion, antes, despues):
        ip, user_agent = CotizacionViewSet()._get_request_meta(request)
        AuditoriaEvento.objects.create(
            empresa_id=pedido.empresa_id, usuario=request.user, modulo="ventas", accion=accion,
            tabla="pedidos", id_registro=str(pedido.pk), ip=ip, user_agent=user_agent,
            antes_json=antes, despues_json=despues,
        )

    def _devolver_inventario_pedido(self, pedido):
        """Devuelve a cada existencia lo que este pedido le sigue debiendo: el neto de su
        auditoría de inventario (salidas al autorizar menos reintegros) por producto,
        variante, almacén y ubicación. Nada si nunca descontó. Queries fijas: una lectura,
        un bloqueo y una escritura en lote, sin importar cuántos renglones tenga."""
        neto = {}
        for payload in AuditoriaEvento.objects.filter(
            modulo="inventarios", tabla="existencias", id_registro=str(pedido.pk)
        ).values_list("despues_json", flat=True):
            if not payload or payload.get("pedido_id") != pedido.pk:
                continue
            for item in payload.get("items", []):
                if item.get("almacen_id") is None:
                    continue
                clave = (item.get("producto_id"), item.get("producto_variante_id"), item["almacen_id"], item.get("ubicacion_id"))
                neto[clave] = neto.get(clave, Decimal("0")) - Decimal(str(item.get("delta") or 0))
        neto = {clave: cantidad for clave, cantidad in neto.items() if cantidad > 0}
        if not neto:
            return []
        existentes = {}
        for e in Existencia.objects.select_for_update().filter(
            producto_id__in={c[0] for c in neto}, almacen_id__in={c[2] for c in neto}
        ).order_by("id"):
            existentes.setdefault((e.producto_id, e.producto_variante_id, e.almacen_id, e.ubicacion_id), e)
        ahora, entradas, modificadas, nuevas = timezone.now(), [], [], []
        for (producto_id, variante_id, almacen_id, ubicacion_id), cantidad in neto.items():
            e = existentes.get((producto_id, variante_id, almacen_id, ubicacion_id)) or Existencia(
                producto_id=producto_id, producto_variante_id=variante_id, almacen_id=almacen_id,
                ubicacion_id=ubicacion_id, cantidad=Decimal("0"),
            )
            antes = Decimal(str(e.cantidad or 0))
            e.cantidad = (antes + cantidad).quantize(QTY_PRECISION, rounding=ROUND_HALF_UP)
            e.stock = max(int(e.cantidad), 0)
            e.fecha_actualizacion = ahora
            (modificadas if e.pk else nuevas).append(e)
            entradas.append({
                "producto_id": producto_id, "producto_variante_id": variante_id, "almacen_id": almacen_id,
                "ubicacion_id": ubicacion_id, "cantidad_before": antes, "cantidad_after": e.cantidad,
                "cantidad_movimiento": cantidad, "delta": cantidad,
            })
        Existencia.objects.bulk_update(modificadas, ["cantidad", "stock", "fecha_actualizacion"])
        Existencia.objects.bulk_create(nuevas)
        return entradas

    def _exigir_pedido_sin_documentos_vivos(self, pedido):
        vivos = [
            nombre
            for nombre, qs in (
                ("picking", pedido.pickings.exclude(estado=Picking.Estado.CANCELADO)),
                ("packing", pedido.packings.exclude(estado=EstadoWms.CANCELADO)),
                ("factura", pedido.facturas.filter(activo=True).exclude(estatus=Factura.FacturaStatus.CANCELADA)),
                ("orden de producción", OrdenProduccion.objects.filter(Q(pedido=pedido) | Q(op_pedidos__pedido=pedido), activo=True).exclude(estatus_op=OrdenProduccion.EstatusOrdenProduccion.CANCELADO)),
                ("orden de bordado", OrdenesBordado.objects.filter(pedido=pedido, activo=True).exclude(estatus_bordado=OrdenesBordado.EstatusBordado.CANCELADO_LEGACY)),
                ("orden de reflejante", OrdenesReflejante.objects.filter(pedido=pedido, activo=True).exclude(estatus_reflejante=OrdenesReflejante.EstatusReflejante.CANCELADO)),
                ("orden de corte de manga", OrdenesCorteManga.objects.filter(pedido=pedido, activo=True).exclude(estatus_corte=OrdenesCorteManga.EstatusCorte.CANCELADO)),
            )
            if qs.exists()
        ]
        if vivos:
            raise ValidationError({"pedido": f"Tiene documentos vivos: {', '.join(vivos)}. Cancélalos primero."})

    @action(detail=True, methods=["get"], url_path="editar-mesa-control-contexto")
    def editar_mesa_control_contexto(self, request, pk=None):
        user = request.user
        self._require_mesa_control(user)
        pedido = self.get_object()
        bloqueos = self._get_bloqueos_edicion_estricta(pedido)
        return Response(self._build_editar_mesa_control_contexto(pedido, bloqueos))

    @action(detail=True, methods=["post"], url_path="editar-mesa-control")
    def editar_mesa_control(self, request, pk=None):
        user = request.user
        self._require_mesa_control(user)
        base_pedido = self.get_object()

        with transaction.atomic():
            # Sin ``select_related("cotizacion")``: ``Pedido.cotizacion`` es
            # NULL-able, así que Django la resolvía como LEFT OUTER JOIN y
            # PostgreSQL rechaza ``FOR UPDATE`` contra el lado nullable de un
            # outer join (``NotSupportedError`` -> 500 en cada llamada). El join
            # además no servía para nada: abajo sólo se lee ``cotizacion_id``
            # (columna propia de ``pedidos``) y la cotización se vuelve a traer
            # con su propio ``select_for_update`` unas líneas más adelante.
            pedido = (
                Pedido.objects.select_for_update()
                .filter(pk=base_pedido.pk)
                .first()
            )
            if not pedido:
                raise ValidationError({"pedido": "No se encontró el pedido."})
            if not pedido.cotizacion_id:
                raise ValidationError(
                    {
                        "pedido": "El pedido no tiene cotización relacionada para sincronizar."
                    }
                )

            cotizacion = (
                Cotizacion.objects.select_for_update()
                .filter(pk=pedido.cotizacion_id)
                .first()
            )
            if not cotizacion:
                raise ValidationError(
                    {
                        "cotizacion": "No se encontró la cotización relacionada para sincronizar."
                    }
                )
            bloqueos = self._get_bloqueos_edicion_estricta(pedido)
            if bloqueos:
                return Response(
                    self._build_editar_mesa_control_contexto(pedido, bloqueos),
                    status=status.HTTP_409_CONFLICT,
                )

            # ``documento_actual``: el header no trae ``instance``; da los montos que el
            # payload omite para las reglas de no negativos. Los topes de anticipo y
            # descuento los revisa el recálculo contra los totales recalculados (#1832).
            serializer = PedidoMesaControlUpdateSerializer(
                data=request.data,
                context={**self.get_serializer_context(), "documento_actual": pedido},
            )
            serializer.is_valid(raise_exception=True)

            pedido_data = dict(serializer.validated_data["pedido"])
            detalle_data = serializer.validated_data["detalle"]
            servicios_extras_data = (
                serializer.validated_data.get("servicios_extras") or []
            )
            # #1886: la misma regla que el PATCH del pedido. Hoy los bloqueos de arriba ya
            # detienen al pedido con factura emitida o ligada a sus renglones (409).
            errores_cfdi = errores_pago_con_cfdi_vigente(pedido, pedido_data)
            if errores_cfdi:
                raise ValidationError(errores_cfdi)

            if "cliente" in pedido_data and pedido_data["cliente"].pk != pedido.cliente_id:
                _vaciar_foto_cliente(pedido)  # #1127
            for field, value in pedido_data.items():
                setattr(pedido, field, value)
            pedido.save(update_fields=list(pedido_data.keys()) + ["updated_at"])
            self._snapshot_facturacion(pedido)
            _save_pedido_detalle(pedido, detalle_data, pedido.empresa, user)
            exigir_color_si_hay_variantes(PedidoDetalle.objects.filter(pedido=pedido))
            # Misma regla que ``programar`` con las tallas nuevas (#918): no
            # quedan menos piezas que las ya programadas. El 400 deshace todo.
            programado = sum(
                p.get("cantidad") or 0
                for p in (pedido.programacion_conf or {}).get("programaciones", [])
            )
            if programado:
                total_piezas = (
                    PedidoDetalleTalla.objects.filter(pedido_detalle__pedido=pedido)
                    .aggregate(total=Sum("cantidad"))["total"]
                    or 0
                )
                if programado > total_piezas:
                    raise ValidationError(
                        {
                            "detalle": (
                                f"El pedido quedaría con {total_piezas} piezas y tiene "
                                f"{programado} programadas. Ajusta la programación primero."
                            )
                        }
                    )
            _save_pedido_servicios_extras(pedido, servicios_extras_data)
            # #1832: el encabezado sale de los renglones y servicios recién guardados, no
            # del payload; sus 400 van en ``pedido``, como los del serializer.
            try:
                subtotales.recalcular_totales_pedido(pedido)
            except ValidationError as exc:
                raise ValidationError({"pedido": exc.detail}) from exc
            self._aplicar_pedido_a_cotizacion(
                pedido, cotizacion, detalle_data, servicios_extras_data
            )
            cotizacion.aprobado_snapshot = CotizacionViewSet._snapshot_cotizacion(
                self, cotizacion
            )
            cotizacion.save(update_fields=["aprobado_snapshot", "updated_at"])
            _notificar_vendedor_cambios(
                cotizacion,
                pedido.pk,
                tipo="cotizacion_editada_mesa",
                titulo="Cotización editada por mesa de control",
                mensaje=f"Mesa de control editó el pedido y actualizó tu cotización #{cotizacion.id}.",
            )

        pedido = (
            Pedido.objects.filter(pk=pedido.pk)
            .prefetch_related(
                _pedido_detalles_prefetch(),
                _pedido_servicios_extras_prefetch(),
            )
            .first()
        )
        cotizacion = Cotizacion.objects.filter(pk=cotizacion.pk).first()
        pedido_payload = filtrar_campos_contabilidad_pedido(
            PedidoSerializer(pedido, context=self.get_serializer_context()).data, user
        )
        return Response(
            {
                "pedido": pedido_payload,
                "cotizacion": CotizacionSerializer(cotizacion).data,
                "sincronizado": True,
                "modo": MODO_EDICION_MESA_CONTROL,
            }
        )

    @action(detail=True, methods=["get", "patch"], url_path="programar")
    def programar(self, request, pk=None):
        """GET: todo lo que necesita la pantalla de programar (renglones, servicios,
        stock en PRODUCTO TERMINADO, destinos y programación actual).
        PATCH: reemplaza ``programacion_conf`` del pedido; no toca nada más. Programar
        exige existencia en ALM-00 (``_exigir_existencia_programada``), medida igual que
        en el GET; solo valida, no reserva ni mueve inventario.

        Mismo permiso (mesa de control) y mismo alcance por empresa
        (``get_object`` -> ``pedidos_visibles``) que ``editar-mesa-control``,
        pero SIN ``_get_bloqueos_edicion_estricta``: esos bloqueos protegen la
        reescritura de renglones, y aquí no se reescribe ninguno. Tampoco se
        sincroniza la cotización: la programación vive sólo en el pedido.
        """
        user = request.user
        self._require_mesa_control(user)
        if request.method == "GET":
            # Sin ``get_object()``: su queryset prefetchea renglones que aquí no se usan.
            pedido = get_object_or_404(pedidos_visibles(pedidos_base(), user), pk=pk)
            self._exigir_programable(pedido)
            return Response(self._programar_contexto(pedido))
        base_pedido = self.get_object()

        with transaction.atomic():
            # Bloquea el pedido antes de sumar sus piezas: ``editar-mesa-control``
            # toma este mismo lock para reescribir las tallas, así que el total
            # validado no puede cambiar entre la validación y el guardado.
            pedido = Pedido.objects.select_for_update().get(pk=base_pedido.pk)
            self._exigir_programable(pedido)
            # Todas las piezas del pedido, muestras incluidas: un pedido de solo
            # muestras también se programa. El diálogo las distingue por ``es_muestra``.
            total_piezas = (
                PedidoDetalleTalla.objects.filter(pedido_detalle__pedido=pedido)
                .aggregate(total=Sum("cantidad"))["total"]
                or 0
            )

            serializer = PedidoProgramarSerializer(
                data=request.data, context={"total_piezas": total_piezas}
            )
            serializer.is_valid(raise_exception=True)
            # Matriz prenda/proceso (EC-572).
            exigir_compatibilidad(
                pedido.empresa_id,
                PedidoDetalleTalla.objects.filter(pedido_detalle__pedido=pedido),
            )

            # No dejar programar un servicio que el pedido no lleva (ej.
            # CORTE_MANGA en un pedido sin ninguna talla de corte de manga) —
            # mismo criterio que expone ``destinos_aplicables`` en el detalle
            # del pedido, aquí como validación dura del lado servidor.
            from ventas.services.programacion_service import destinos_aplicables
            aplicables = set(destinos_aplicables(pedido))
            invalidos = sorted(
                {p["destino"] for p in serializer.validated_data["programaciones"]}
                - aplicables
            )
            if invalidos:
                raise ValidationError(
                    {
                        "programaciones": (
                            "Este pedido no lleva estos servicios, no se puede "
                            f"programar: {', '.join(invalidos)}."
                        )
                    }
                )

            # Sello del servidor, mismo criterio que el reporte de movimientos
            # de inventarios (``usuario_id`` / ``usuario_nombre``).
            fecha = timezone.now().isoformat()
            usuario_nombre = nombre_para_mostrar(user.first_name, user.last_name, user.email)
            # Una parcialidad igual a una ya guardada (destino, cantidad, comentarios)
            # conserva su sello; solo las nuevas o cambiadas llevan el de este guardado (#728).
            previas = {}
            for p in (pedido.programacion_conf or {}).get("programaciones", []):
                clave = (p.get("destino"), p.get("cantidad"), p.get("comentarios") or "")
                previas.setdefault(clave, []).append(p)
            programaciones = []
            for p in serializer.validated_data["programaciones"]:
                clave = (p["destino"], p["cantidad"], p.get("comentarios") or "")
                previa = previas.get(clave, []).pop(0) if previas.get(clave) else None
                sello = previa or {"fecha": fecha, "usuario_id": user.pk, "usuario_nombre": usuario_nombre}
                programaciones.append({
                    "destino": clave[0], "cantidad": clave[1], "comentarios": clave[2],
                    "fecha": sello.get("fecha"), "usuario_id": sello.get("usuario_id"),
                    "usuario_nombre": sello.get("usuario_nombre"),
                })
            surtido = self._exigir_programacion_cubre_surtido(pedido, programaciones)
            self._exigir_sin_pendientes_sku(pedido, programaciones)
            self._exigir_existencia_programada(pedido, programaciones, surtido)
            pedido.programacion_conf = {"programaciones": programaciones}
            pedido.save(update_fields=["programacion_conf", "updated_at"])

        # Se relee de BD para que la respuesta refleje lo persistido, no lo enviado.
        pedido.refresh_from_db(fields=["programacion_conf"])
        return Response(
            {
                "pedido_id": pedido.pk,
                "total_piezas": total_piezas,
                "total_parcialidades": len(pedido.programacion_conf["programaciones"]),
                "programacion_conf": pedido.programacion_conf,
            }
        )

    # Las prendas siempre salen de PRODUCTO TERMINADO hacia el destino (#694).
    ALMACEN_SURTIDO = ALMACEN_PRODUCTO_TERMINADO

    def _cobertura_alm00(self, pedido, pantalla=False):
        """Tallas del pedido en orden de captura (línea, ``id``) y lo que cubre de cada una
        el ALM-00 de la sucursal del pedido. Es la base única del ``GET`` (``surtido``,
        ``stock_disponible``, ``faltante``) y de la validación de existencia del ``PATCH``:
        la pantalla y el guardado miden igual.

        Devuelve ``(tallas, cobertura, sin_destino)``; ``sin_destino`` son las piezas de
        pickings vivos sin ``programacion_destino`` (anteriores a la programación por
        destino), que el WMS cuenta contra el total programado.

        Por talla, ``{talla_id: {surtido, pendiente, disponible, cubierto}}``:
        - ``surtido``: piezas en pickings y líneas vivos. Ya salieron de ALM-00 con la TR
          del picking, así que no piden existencia.
        - ``pendiente``: ``cantidad - surtido``, mínimo 0.
        - ``disponible``: existencia de su clave menos reservas activas de otros pedidos,
          repartida entre los renglones que comparten clave (EC-644); ``None`` sin clave.
        - ``cubierto``: ``min(pendiente, disponible)``; 0 sin clave.

        Queries fijas, sin importar renglones: tallas, lo surtido (agrupado por talla), SKU
        de muestra si hay muestras, existencias y reservas si hay claves. ``pantalla``
        trae además la categoría y el color que solo muestra el ``GET``."""
        from catalogo.models import ProductoVariante

        relacionados = ["pedido_detalle__producto", "talla", "variante"]
        if pantalla:
            relacionados += [
                "pedido_detalle__producto__categoria_producto", "pedido_detalle__categoria_producto",
                "pedido_detalle__color",
            ]
        tallas = list(
            PedidoDetalleTalla.objects.filter(pedido_detalle__pedido=pedido)
            .select_related(*relacionados)
            # Mismo criterio que el guardado al resolver la variante: variantes de la
            # empresa del pedido, activas o no.
            .annotate(producto_con_variantes=Exists(ProductoVariante.objects.filter(
                producto_id=OuterRef("pedido_detalle__producto_id"), empresa_id=pedido.empresa_id)))
            .order_by("pedido_detalle_id", "id")
        )
        # Una consulta agrupada (más barata que una subconsulta por renglón): lo surtido
        # por talla y, aparte, lo de pickings viejos sin destino.
        surtido, sin_destino = {}, 0
        for talla_id, destino, total in (
            PickingDetalle.objects.filter(picking__pedido=pedido)
            .exclude(picking__estado=Picking.Estado.CANCELADO)
            .exclude(estado=PickingDetalle.EstadoLinea.CANCELADA)
            .order_by()
            .values_list("pedido_detalle_talla_id", "picking__programacion_destino")
            .annotate(total=Sum("cantidad_solicitada"))
        ):
            surtido[talla_id] = surtido.get(talla_id, 0) + int(total or 0)
            if destino is None:
                sin_destino += int(total or 0)
        # SKU de muestra por (línea, talla): una query para todas las muestras.
        muestras = {t.pedido_detalle_id for t in tallas if es_muestra(t.pedido_detalle)}
        sku_muestra_por_talla = {
            (pd, talla): vp
            for pd, talla, vp in variantes_produccion_activas()
            .filter(pedido_detalle_id__in=muestras)
            .values_list("pedido_detalle_id", "talla_id", "pk")
        } if muestras else {}

        # Clave de stock como en ``ExistenciaService``: la variante o, sin ella, el
        # producto (filas de ``Existencia`` sin variante). Sólo si el producto no tiene
        # ninguna variante: si las tiene, la talla quedó sin resolver (#731) y su stock
        # por producto no dice nada. Una muestra se mide por su SKU de muestra
        # (``Existencia.variante_produccion``); sin SKU generado, sin clave.
        def clave(t):
            if es_muestra(t.pedido_detalle):
                vp = sku_muestra_por_talla.get((t.pedido_detalle_id, t.talla_id))
                return ("muestra", vp) if vp else None
            if t.variante_id:
                return ("variante", t.variante_id)
            if t.pedido_detalle.producto_id and not t.producto_con_variantes:
                return ("producto", t.pedido_detalle.producto_id)
            return None

        clave_por_talla = {t.pk: clave(t) for t in tallas}
        claves = {c for c in clave_por_talla.values() if c}
        variantes = {i for tipo, i in claves if tipo == "variante"}
        productos = {i for tipo, i in claves if tipo == "producto"}
        skus_muestra = {i for tipo, i in claves if tipo == "muestra"}
        alcance = dict(almacen__empresa_id=pedido.empresa_id, almacen__sucursal_id=pedido.sucursal_id,
                       almacen__codigo=self.ALMACEN_SURTIDO)

        def por_clave(qs, prefijo=""):
            """Una query: suma ``cantidad`` por clave. Se acumula porque una fila con
            variante agrupa también por su ``producto_id``."""
            producto, variante = f"{prefijo}producto_id", f"{prefijo}producto_variante_id"
            muestra = f"{prefijo}variante_produccion_id"
            qs = qs.filter(Q(**{f"{variante}__in": variantes})
                           | Q(**{f"{producto}__in": productos, f"{variante}__isnull": True})
                           | Q(**{f"{muestra}__in": skus_muestra}))
            totales = {}
            filas = qs.values(producto, variante, muestra).annotate(t=Sum("cantidad")).values_list(
                producto, variante, muestra, "t")
            for p, v, m, total in filas:
                c = ("muestra", m) if m else ("variante", v) if v else ("producto", p)
                totales[c] = totales.get(c, 0) + total
            return totales

        stock = por_clave(Existencia.objects.filter(**alcance)) if claves else {}
        reservado = por_clave(
            inventario_reservas.objects.filter(estado=inventario_reservas.Estado.ACTIVA, **alcance)
            .exclude(pedido_detalle__pedido=pedido), "existencia__"
        ) if claves else {}

        # El stock de una clave se reparte entre sus renglones en el orden de captura
        # (línea y ``id``) sobre lo pendiente de surtir: cada uno ve lo que dejaron los
        # anteriores, para que la cobertura no cuente dos veces las mismas piezas
        # (EC-644). El GET reordena después para la respuesta: un producto sin
        # variantes, cuyas tallas comparten la clave, conserva el reparto por captura.
        restante = {c: max(int((stock.get(c) or 0) - (reservado.get(c) or 0)), 0) for c in claves}
        cobertura = {}
        for t in tallas:
            c = clave_por_talla[t.pk]
            surtido_talla = int(surtido.get(t.pk) or 0)
            pendiente = max(t.cantidad - surtido_talla, 0)
            disponible, cubierto = None, 0
            if c:
                disponible = restante[c]
                cubierto = min(pendiente, disponible)
                restante[c] = disponible - cubierto
            cobertura[t.pk] = {"surtido": surtido_talla, "pendiente": pendiente,
                               "disponible": disponible, "cubierto": cubierto}
        return tallas, cobertura, sin_destino

    def _programar_contexto(self, pedido):
        """Renglones del pedido con servicios y stock disponible en el ALM-00 de la
        sucursal del pedido (existencia menos reservas activas de otros pedidos), por
        variante o, si el producto no tiene variantes, por producto, repartido entre los
        renglones que comparten clave sobre lo pendiente de surtir
        (``_cobertura_alm00``, el mismo cálculo que valida el ``PATCH``). Queries fijas,
        sin importar renglones."""
        from ventas.services.programacion_service import _DESTINOS_LOGISTICA, _DESTINOS_POR_SERVICIO

        tallas, cobertura, _sin_destino = self._cobertura_alm00(pedido, pantalla=True)
        renglones = []
        for t in tallas:
            det = t.pedido_detalle
            muestra = es_muestra(det)
            cob = cobertura[t.pk]
            disponible = cob["disponible"]
            # Solo lectura, para que el operario ubique la prenda sin leer la
            # descripción: la categoría del producto o, en una muestra, la de la línea.
            categoria = det.producto.categoria_producto if det.producto else det.categoria_producto
            nombre = det.producto.nombre if det.producto else det.producto_nombre_externo
            renglones.append({
                "pedido_detalle_talla_id": t.pk,
                "pedido_detalle_id": t.pedido_detalle_id,
                "producto": nombre,
                "producto_nombre_corto": _nombre_corto(nombre),
                "categoria_id": categoria.pk if categoria else None,
                "categoria_nombre": categoria.nombre if categoria else None,
                "color": det.color.nombre if det.color else None,
                "talla": t.talla.nombre,
                "sku": t.variante.sku if t.variante else t.sku_muestra,
                "variante_id": t.variante_id,
                # Talla de catálogo sin variante de un producto con variantes (#731), o
                # muestra sin SKU de producción vinculado:
                # no se programa a BORDADO/REFLEJANTE/CORTE_MANGA/EMBARQUE. Sin consultas.
                "pendiente_sku": (not t.sku_muestra) if muestra else bool(
                    not t.variante_id and det.producto_id and t.producto_con_variantes),
                "es_muestra": muestra,
                "cantidad": t.cantidad,
                # Ya salió de ALM-00 con la TR de su picking: no pide existencia.
                "surtido": cob["surtido"],
                "servicios": [s for s, f in (("BORDADO", t.lleva_bordado), ("REFLEJANTE", t.lleva_reflejante),
                              ("CORTE_MANGA", t.lleva_corte_manga), ("CAMBIO_TALLA", t.lleva_cambio_talla)) if f],
                "stock_disponible": disponible,
                "faltante": None if disponible is None else cob["pendiente"] - cob["cubierto"],
            })
        # Ya repartido el stock: dentro de cada línea, tallas de chica a grande (EC-1080).
        # Las líneas siguen por ``id``.
        por_talla = {r["pedido_detalle_talla_id"]: r for r in renglones}
        renglones = [por_talla[t.pk] for t in ordenar_tallas(tallas, grupo=lambda t: t.pedido_detalle_id)]
        return {
            "pedido_id": pedido.pk,
            "folio": pedido.folio,
            # La sucursal cuyo ALM-00 da ``stock_disponible`` (#1805): el front abre
            # Stock digital con ``?sucursal=`` sin pedir el detalle. Sin consulta extra.
            "sucursal": pedido.sucursal_id,
            "almacen_surtido": self.ALMACEN_SURTIDO,
            "total_piezas": sum(r["cantidad"] for r in renglones),
            # Mismo criterio que ``destinos_aplicables``, sin volver a consultar.
            "destinos_aplicables": [d for d, campo in _DESTINOS_POR_SERVICIO if any(getattr(t, campo) for t in tallas)]
            + list(_DESTINOS_LOGISTICA),
            "programacion_conf": pedido.programacion_conf or {"programaciones": []},
            "renglones": renglones,
        }

    @action(detail=True, methods=["post"], url_path="vincular-sku-muestra")
    def vincular_sku_muestra(self, request, pk=None):
        """Copia el SKU de producción (``variante_onboarding``, muestra sin
        catálogo) a la talla del pedido -- y, si hay cotización de origen, a
        su talla espejo. Un clic, no crea nada nuevo: solo refleja lo que
        producción ya generó. No toca ``producto_nombre_externo``.
        """
        user = request.user
        self._require_mesa_control(user)
        pedido = self.get_object()

        if pedido.estatus == Pedido.ESTATUS_CANCELADO:
            raise ValidationError({"pedido": "El pedido está cancelado."})

        talla_id = request.data.get("pedido_detalle_talla_id")
        if not talla_id:
            raise ValidationError({"pedido_detalle_talla_id": "Este campo es requerido."})
        try:
            talla_id = int(talla_id)
        except (TypeError, ValueError):
            raise ValidationError({"pedido_detalle_talla_id": "Debe ser un número entero."})

        dt = (
            PedidoDetalleTalla.objects.filter(pk=talla_id, pedido_detalle__pedido=pedido)
            .select_related("pedido_detalle")
            .first()
        )
        if dt is None:
            raise ValidationError({"pedido_detalle_talla_id": "No pertenece a este pedido."})

        if not es_muestra(dt.pedido_detalle):
            raise ValidationError({"pedido_detalle_talla_id": "La línea ya no es una muestra."})

        variante = variante_produccion_de_talla(dt.pedido_detalle_id, dt.talla_id)
        if variante is None:
            raise ValidationError({
                "pedido_detalle_talla_id": "Esta talla no tiene SKU de producción generado todavía."
            })

        with transaction.atomic():
            dt.sku_muestra = variante.sku
            dt.save(update_fields=["sku_muestra"])
            reflejado = self._reflejar_sku_muestra_en_cotizacion(pedido, dt, variante.sku)

        return Response({
            "pedido_detalle_talla_id": dt.pk,
            "sku_muestra": dt.sku_muestra,
            "cotizacion_actualizada": reflejado,
        })

    @staticmethod
    def _reflejar_sku_muestra_en_cotizacion(pedido, dt, sku):
        """Copia el SKU a la talla espejo de la cotización de origen; ``True`` si la halló.

        Match por producto_nombre_externo + talla y el color del pedido o, si la
        cotización se capturó sin color (el caso habitual: el color se asigna después en
        el pedido, #436), sin color. Sin cotización o sin match no falla: el pedido ya
        quedó actualizado, que es lo que pidió el clic.
        """
        if not pedido.cotizacion_id:
            return False
        tallas = CotizacionDetalleTalla.objects.filter(
            cotizacion_detalle__cotizacion_id=pedido.cotizacion_id,
            cotizacion_detalle__producto_nombre_externo=dt.pedido_detalle.producto_nombre_externo,
            talla_id=dt.talla_id,
        )
        color_id = dt.pedido_detalle.color_id
        actualizadas = tallas.filter(cotizacion_detalle__color_id=color_id).update(sku_muestra=sku)
        if not actualizadas and color_id is not None:
            actualizadas = tallas.filter(cotizacion_detalle__color__isnull=True).update(sku_muestra=sku)
        return bool(actualizadas)

    @action(detail=True, methods=["post"], url_path="recomprar")
    def recomprar(self, request, pk=None):
        """Clona este pedido en una ``Cotizacion`` nueva (BORRADOR) para que el
        vendedor la ajuste (cantidades, tallas, etc.) antes de mandarla a
        revisión — es el espejo inverso de ``_copiar_cotizacion_a_pedido``
        (que corre al autorizar una cotización), reusando el mismo
        ``PEDIDO_COTIZACION_MIRROR_FIELDS`` para la cabecera.

        No modifica el pedido original ni requiere que tenga una cotización
        de origen (a diferencia de ``editar-mesa-control``, que sí).
        """
        user = request.user
        pedido = self.get_object()
        # Clona precios y montos (#537): mismo permiso que escribirlos, contabilidad
        # de ventas; compras los ve pero no recompra (EC-784).
        if not puede_modificar_importes_pedido(request.user):
            raise PermissionDenied("No tienes permiso para recomprar pedidos.")
        # La cotización solo acepta productos activos al guardarse y no se puede
        # borrar: con un producto dado de baja quedaría un borrador imposible de
        # guardar. Se rechaza antes de crear nada (#1737). Una consulta.
        inactivos = list(
            PedidoDetalle.objects.filter(pedido=pedido, producto__activo=False)
            .values_list("producto_id", "producto__nombre")
            .order_by("producto_id")
            .distinct()
        )
        if inactivos:
            # ``Response`` y no ``ValidationError``: DRF convertiría los ids a texto.
            return Response({
                "detalle": "El pedido tiene productos dados de baja: "
                + ", ".join(nombre or str(pid) for pid, nombre in inactivos),
                "productos_inactivos": [{"id": pid, "nombre": nombre} for pid, nombre in inactivos],
            }, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            cotizacion = Cotizacion.objects.create(
                empresa=pedido.empresa,
                vendedor=user,
                estatus=1,  # BORRADOR: el vendedor edita libremente antes de enviarla a revisión
                **{
                    field: getattr(pedido, field)
                    for field in PEDIDO_COTIZACION_MIRROR_FIELDS
                },
            )
            # ``recompra`` viene en el mirror (copia el valor del pedido origen,
            # que normalmente es False); esta acción SIEMPRE es una recompra.
            cotizacion.recompra = True
            cotizacion.save(update_fields=["recompra"])

            detalles = (
                PedidoDetalle.objects.filter(pedido=pedido)
                .prefetch_related("tallas")
                .order_by("id")
            )
            for det in detalles:
                cot_det = CotizacionDetalle.objects.create(
                    cotizacion=cotizacion,
                    producto=det.producto,
                    producto_nombre_externo=det.producto_nombre_externo,
                    color=det.color,
                    direccion_envio_cliente=det.direccion_envio_cliente,
                    precio_lista=det.precio_lista,
                    precio_unitario=det.precio_unitario,
                    costo_unitario=det.costo_unitario,
                    subtotal_linea=det.subtotal_linea,
                )
                for t in det.tallas.all():
                    CotizacionDetalleTalla.objects.create(
                        cotizacion_detalle=cot_det,
                        talla=t.talla,
                        cantidad=t.cantidad,
                        precio_unitario=t.precio_unitario,
                        subtotal_talla=t.subtotal_talla,
                        lleva_bordado=t.lleva_bordado,
                        bordado_config=t.bordado_config,
                        lleva_reflejante=t.lleva_reflejante,
                        reflejante_config=t.reflejante_config,
                        lleva_corte_manga=t.lleva_corte_manga,
                        corte_manga_config=t.corte_manga_config,
                        lleva_cambio_talla=t.lleva_cambio_talla,
                        cambio_talla_config=t.cambio_talla_config,
                        requiere_produccion=t.requiere_produccion,
                        variante=t.variante,
                        sku=getattr(t.variante, "sku", None),
                    )

            for s in PedidoServicioExtra.objects.filter(pedido=pedido).order_by("id"):
                CotizacionServicioExtra.objects.create(
                    cotizacion=cotizacion,
                    nombre=s.nombre,
                    monto=s.monto,
                    cantidad=s.cantidad,
                    visible_en_factura=s.visible_en_factura,
                )
            subtotales.recalcular_cotizacion(cotizacion)  # #1121
            # EC-1084: el encabezado de la cotización nueva sale de sus renglones, no del
            # pedido. Un ``descuento_global`` del pedido mayor al subtotal bruto es un 400
            # y no se crea nada: el borrador no se podría guardar, como con #1737.
            subtotales.recalcular_totales_cotizacion(cotizacion)

        cotizacion = Cotizacion.objects.filter(pk=cotizacion.pk).first()
        # Las tallas llegan sin la ``talla`` cargada: ordenarlas (EC-1080) lee el orden
        # en caché, una consulta solo con la caché fría (una vez por proceso y TTL).
        detalles_qs = CotizacionDetalle.objects.filter(
            cotizacion=cotizacion
        ).prefetch_related("tallas")
        servicios_extras_qs = CotizacionServicioExtra.objects.filter(
            cotizacion=cotizacion
        ).order_by("id")
        return Response(
            {
                "cotizacion": CotizacionSerializer(cotizacion).data,
                "detalles": CotizacionDetalleWithTallasSerializer(
                    detalles_qs, many=True
                ).data,
                "servicios_extras": list(
                    servicios_extras_qs.values(
                        "id", "nombre", "monto", "cantidad", "visible_en_factura"
                    )
                ),
                "pedido_origen": pedido.pk,
            },
            status=status.HTTP_201_CREATED,
        )

    def _to_decimal_inventory(self, value):
        return Decimal(str(value or 0)).quantize(QTY_PRECISION, rounding=ROUND_HALF_UP)

    def _serialize_inventory_quantity(self, value):
        value = self._to_decimal_inventory(value)
        if value == value.to_integral_value():
            return int(value)
        return float(value)

    def _stock_disponible_en_batch(self, pedido, detalles):
        """Stock disponible de todas las líneas del pedido, en UNA query.

        Movido de ``MesaControlViewSet.stock_detalle`` (cotizaciones): ahí
        nunca bloqueaba nada — una cotización jamás se rechaza por falta de
        stock. Tiene sentido real aquí, con el pedido ya aceptado, para saber
        si hace falta reponer/solicitar producción. Misma lógica exacta,
        adaptada a ``PedidoDetalle``/``PedidoDetalleTalla``.

        Devuelve ``(stock_por_variante, stock_por_producto)``: con variante se
        filtra SOLO por ``producto_variante_id`` (``Existencia.producto`` es
        nullable, así que agrupar por el par dejaría fuera filas legítimas);
        sin variante, por ``producto_id`` entre las filas sin variante. Los
        totales se ACUMULAN, no se asignan, por la misma razón que en la
        versión original.
        """
        variante_ids = set()
        producto_ids = set()
        for det in detalles:
            for dt in det.tallas.all():
                if dt.variante_id:
                    variante_ids.add(dt.variante_id)
                elif det.producto_id:
                    producto_ids.add(det.producto_id)

        stock_por_variante = {}
        stock_por_producto = {}
        if not variante_ids and not producto_ids:
            return stock_por_variante, stock_por_producto

        condiciones = []
        if variante_ids:
            condiciones.append(Q(producto_variante_id__in=list(variante_ids)))
        if producto_ids:
            condiciones.append(
                Q(producto_id__in=list(producto_ids), producto_variante__isnull=True)
            )
        q_cond = condiciones[0]
        for condicion in condiciones[1:]:
            q_cond = q_cond | condicion

        filas = (
            Existencia.objects.filter(
                almacen__empresa_id=pedido.empresa_id,
                almacen__sucursal_id=pedido.sucursal_id,
            )
            .filter(q_cond)
            .values("producto_id", "producto_variante_id")
            .annotate(total=Sum("cantidad"))
        )
        for fila in filas:
            total = fila["total"] or Decimal("0.0000")
            variante_id = fila["producto_variante_id"]
            if variante_id is not None:
                stock_por_variante[variante_id] = (
                    stock_por_variante.get(variante_id, Decimal("0.0000")) + total
                )
            else:
                producto_id = fila["producto_id"]
                stock_por_producto[producto_id] = (
                    stock_por_producto.get(producto_id, Decimal("0.0000")) + total
                )
        return stock_por_variante, stock_por_producto

    @action(detail=True, methods=["get"], url_path="trazabilidad")
    def trazabilidad(self, request, pk=None):
        """Paso actual, avance por paso y semáforo del pedido.

        Ver ``ventas.services.trazabilidad_service``. Sin ``get_object()``: el
        ``get_queryset()`` de detalle prefetchea renglones que aquí no se usan.
        Mismo scope multi-tenant (404 para un pedido de otra empresa).
        """
        from ventas.services.trazabilidad_service import trazabilidad_pedido

        pedido = get_object_or_404(pedidos_visibles(pedidos_base(), request.user), pk=pk)
        data = trazabilidad_pedido(pedido)
        if not puede_ver_contabilidad(request.user):
            data["resumen"]["cobrado_pct"] = None
        return Response(data)

    @action(detail=True, methods=["get"], url_path="documentos")
    def documentos(self, request, pk=None):
        """Vista 360 del pedido: pre-órdenes, salidas a maquila, pickings (y dónde
        están), movimientos de inventario, despachos, envíos, facturas, cobros y,
        con las reglas de ``pedido.documentos`` (EC-920), cotización, OC,
        OP/OB/OR/OCM y packings.
        Mismo scope que ``trazabilidad`` (404 fuera de alcance). Cada sección con el
        permiso y el alcance por sucursal de su módulo (#1243, ``documentos_pedido``):
        null sin el permiso; sin admin, solo lo de sus sucursales."""
        from nucleo.permisos import permisos_de_la_peticion
        from ventas.services.pedido_documentos_service import campos_diferidos_de_la_cotizacion
        from ventas.services.trazabilidad_service import documentos_pedido

        # ``select_related("cotizacion")``: el bloque ``cotizaciones`` la lee sin otro
        # viaje, y sin las columnas que no usa (snapshots JSON).
        pedido = get_object_or_404(
            pedidos_visibles(pedidos_base(), request.user)
            .select_related("cotizacion")
            .defer(*campos_diferidos_de_la_cotizacion()),
            pk=pk,
        )
        data = documentos_pedido(pedido, user=request.user, permisos=permisos_de_la_peticion(request))
        return Response(data)

    @action(detail=True, methods=["get"], url_path="stock-detalle")
    def stock_detalle(self, request, pk=None):
        """
        Consulta el stock actual de cada producto/talla del pedido —
        "revisar inventario". Ver nota de ``_stock_disponible_en_batch``: es
        el mismo endpoint que antes vivía en cotizaciones, movido aquí.
        """
        pedido = self.get_object()

        detalles = list(
            PedidoDetalle.objects.filter(pedido=pedido)
            .select_related("producto", "color")
            .prefetch_related(
                Prefetch(
                    "tallas",
                    queryset=PedidoDetalleTalla.objects.select_related(
                        "talla"
                    ).order_by("id"),
                )
            )
        )

        stock_por_variante, stock_por_producto = self._stock_disponible_en_batch(
            pedido, detalles
        )

        resultados = []
        for det in detalles:
            item = {
                "producto": det.producto.nombre if det.producto else (det.producto_nombre_externo or "Muestra sin producto"),
                "color": det.color.nombre if det.color else "N/A",
                "tallas": [],
            }
            # De chica a grande (EC-1080), sobre el prefetch: 0 consultas.
            for dt in ordenar_tallas(det.tallas.all()):
                # Con variante se resuelve por variante (sin mirar el
                # producto), y sin ella por producto entre las filas que no
                # tienen variante.
                if dt.variante_id:
                    stock_total = stock_por_variante.get(dt.variante_id)
                else:
                    stock_total = stock_por_producto.get(det.producto_id)
                stock_total = self._to_decimal_inventory(stock_total)
                cantidad_pedida = self._to_decimal_inventory(dt.cantidad)
                diferencia = stock_total - cantidad_pedida

                item["tallas"].append(
                    {
                        "talla": dt.talla.nombre,
                        "cantidad_pedida": dt.cantidad,
                        "stock_actual": self._serialize_inventory_quantity(stock_total),
                        "diferencia": self._serialize_inventory_quantity(diferencia),
                    }
                )
            resultados.append(item)

        return Response(resultados)

    # --- Modo servidor de Mesa de Control y Compras › Pedidos (EC-782) ----------
    # Detalle en ``ventas/api/pedidos_listado.py``.

    @extend_schema(
        summary="Pedidos filtrados sin paginar, para exportar (Compras › Pedidos)",
        parameters=PARAMETROS_LISTADO_PEDIDOS,
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=["get"], url_path="exportar")
    def exportar(self, request):
        """Mismos filtros, ``search``, ``ordering`` y regla de importes que el
        listado (parte de ``get_queryset`` y ``filter_queryset``: un filtro nuevo del
        listado aplica solo), sin paginar y con sólo las columnas de la exportación.
        Más de ``TOPE_EXPORTACION`` filas → 400 pidiendo acotar los filtros (#971)."""
        qs = self.filter_queryset(self.get_queryset())
        try:
            filas = pedidos_listado.filas_exportacion(qs, puede_ver_contabilidad(request.user))
        except pedidos_listado.ExportacionExcedeTope:
            tope = pedidos_listado.TOPE_EXPORTACION
            return Response(
                {"detail": f"La exportación excede {tope} pedidos. Acota los filtros (fechas, estatus, cliente).", "tope": tope},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(filas)

    @extend_schema(
        summary="KPIs de pedidos de Mesa de Control con los filtros del listado",
        parameters=PARAMETROS_LISTADO_PEDIDOS,
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=["get"], url_path="kpis-mesa")
    def kpis_mesa(self, request):
        """``total`` = ``confirmados`` + ``por_confirmar``, sin cancelados; el valor
        por moneda (``gran_total``) solo para quien ve importes. No es el
        ``kpis/`` de EC-420, que siempre es "mis pedidos" y no se toca. Mismo
        ``get_queryset`` + ``filter_queryset`` que el listado: mismos filtros."""
        qs = self.filter_queryset(self.get_queryset())
        ver_importes = puede_ver_contabilidad(request.user)
        return Response({"generado_en": timezone.now(), **pedidos_listado.kpis_mesa(qs, ver_importes)})

    @extend_schema(
        summary="Opciones de los filtros de encabezado del listado de pedidos",
        parameters=[
            OpenApiParameter("mis_pedidos", OpenApiTypes.BOOL, description="Solo los de cotizaciones del usuario."),
        ],
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=["get"], url_path="opciones")
    def opciones(self, request):
        """Clientes, vendedores, meses de creación y de confirmación,
        clasificaciones y monedas (#1762) presentes en los pedidos que el usuario
        ve, en una consulta. No reaccionan a los filtros (como
        ``por-almacen/resumen/``)."""
        validar_parametros(request, {"mis_pedidos"})
        # Incluye cancelados (activo=False, #1118): el filtro estatus=5 debe poder ofrecer sus meses (#1195).
        qs = pedidos_visibles(Pedido.objects.filter(Q(activo=True) | Q(estatus=Pedido.ESTATUS_CANCELADO)), request.user)
        if (request.query_params.get("mis_pedidos") or "").lower() in ("true", "1"):
            qs = qs.filter(cotizacion__vendedor=request.user)
        datos = pedidos_listado.opciones(qs)
        datos["puede_ver_importes"] = puede_ver_contabilidad(request.user)
        return Response(datos)

    # ``detail=False`` fuera de ``get_queryset()`` a propósito (EC-420): mismo
    # criterio que ``OrdenProduccionViewSet.kpis``/``OrdenBordadoViewSet.kpis``
    # -- todo con ``aggregate()`` en DB, nunca iterando pedidos fila por fila.
    # Siempre acotado a "mis pedidos" (``cotizacion__vendedor=user``), igual
    # que ``?mis_pedidos=true``: es el dashboard personal del vendedor, no uno
    # de toda la empresa.
    ESTATUS_PEDIDO_ACTIVOS = [Pedido.CHOICES_ESTATUS[2][0], Pedido.CHOICES_ESTATUS[3][0]]  # AUTORIZADA, EN PROCESO

    @action(detail=False, methods=["get"], url_path="kpis")
    def kpis(self, request):
        user = request.user
        empresa = getattr(user, "empresa", None)
        if empresa is None and not getattr(user, "is_superuser", False):
            return Response(self._kpis_vacio())

        base = pedidos_visibles(pedidos_base(), user).filter(cotizacion__vendedor=user)
        # Misma regla de importes que el listado y el detalle (EC-784).
        ver_importes = puede_ver_contabilidad(user)
        data = {
            "generado_en": timezone.now(),
            "pedidos_activos": self._kpi_pedidos_activos(base, ver_importes),
            "otif": {
                "disponible": False,
                "motivo": "Entrega/EnvioDetalle no registran fecha ni cantidad entregada: no hay forma de saber si un pedido se entregó a tiempo y completo.",
            },
            "lead_time_promedio": {
                "disponible": False,
                "motivo": "No existe fecha de embarque en ningún lado (logistica.Envio y wms.Despacho no tienen campos de fecha).",
            },
            "pedidos_en_riesgo": self._kpi_pedidos_en_riesgo(base),
        }
        # Mismo contrato que los ``kpis/`` de compras (#841, #860): sin permiso se
        # omiten ``valor`` y el ``gran_total`` del drill-down; los conteos quedan.
        data["puede_ver_importes"] = ver_importes
        if not ver_importes:
            quitar_montos(data["pedidos_activos"], ["valor", "gran_total"])
        return Response(data)

    def _kpis_vacio(self):
        motivo = {"disponible": False, "motivo": "Usuario sin empresa asignada."}
        return {
            "generado_en": timezone.now(),
            "pedidos_activos": motivo,
            "otif": motivo,
            "lead_time_promedio": motivo,
            "pedidos_en_riesgo": motivo,
            # Clave fija del contrato; sin datos no hay importes.
            "puede_ver_importes": False,
        }

    def _kpi_pedidos_activos(self, base, ver_importes):
        # "Activo" = AUTORIZADA o EN PROCESO: ya es un pedido en firme, no un
        # borrador ni algo cancelado (se excluye lo que todavía no es compromiso
        # real).
        activos = base.filter(estatus__in=self.ESTATUS_PEDIDO_ACTIVOS)
        # El valor va por moneda (#370): un pedido en USD no se suma con los MXN.
        por_moneda = [
            {"moneda": fila["moneda__codigo_iso"], "total": fila["total"], "valor": fila["valor"] or Decimal("0")}
            for fila in activos.values("moneda__codigo_iso")
            .annotate(total=Count("id"), valor=Sum("gran_total"))
            .order_by("moneda__codigo_iso")
        ]
        total = sum(f["total"] for f in por_moneda)
        # Sin permiso, los 20 del drill-down son los más recientes: elegir los de
        # mayor ``gran_total`` delataría cuáles son los pedidos más grandes.
        orden = ("-gran_total", "-id") if ver_importes else ("-id",)
        drill_down = list(
            activos.order_by(*orden).values(
                "id", "folio", "estatus", "gran_total", "cliente_nombre", "moneda__codigo_iso"
            )[:20]
        )
        estatus_labels = dict(Pedido.CHOICES_ESTATUS)
        for fila in drill_down:
            fila["estatus_label"] = estatus_labels.get(fila["estatus"], str(fila["estatus"]))
            fila["moneda"] = fila.pop("moneda__codigo_iso")
        return {
            "disponible": True,
            "total": total,
            "por_moneda": por_moneda,
            "drill_down": drill_down,
            "drill_down_total": total,
            "drill_down_truncado": total > len(drill_down),
        }


    # Pedidos críticos (EC-818): ``fecha_confirmacion`` es la fecha compromiso.
    DIAS_POR_VENCER = 7

    def _kpi_pedidos_en_riesgo(self, base):
        """Pedidos en firme (AUTORIZADA/EN PROCESO) con fecha compromiso vencida o que
        vence en los próximos ``DIAS_POR_VENCER`` días. Una consulta para los conteos y
        otra para el drill-down. El pedido no registra la entrega: uno ya entregado
        sigue contando mientras siga EN PROCESO.

        La fecha compromiso es un día calendario (el front manda la medianoche de
        México): el pedido vence cuando termina ese día, no a las 00:00 (#1344). Misma
        regla que las OC vencidas y las OP atrasadas (``fecha_entrega_estimada < hoy``).
        Por vencer = de hoy a hoy + ``DIAS_POR_VENCER``. Límites en hora local sobre la
        columna, sin ``__date``, para no convertir zona por fila."""
        hoy = timezone.localdate()
        inicio_hoy = timezone.make_aware(datetime.combine(hoy, time.min))
        limite = timezone.make_aware(datetime.combine(hoy + timedelta(days=self.DIAS_POR_VENCER + 1), time.min))
        criticos = base.filter(
            estatus__in=self.ESTATUS_PEDIDO_ACTIVOS, fecha_confirmacion__isnull=False, fecha_confirmacion__lt=limite,
        )
        conteos = criticos.aggregate(
            vencidos=Count("id", filter=Q(fecha_confirmacion__lt=inicio_hoy)),
            por_vencer=Count("id", filter=Q(fecha_confirmacion__gte=inicio_hoy)),
        )
        total = conteos["vencidos"] + conteos["por_vencer"]
        drill_down = list(
            criticos.order_by("fecha_confirmacion", "id").values(
                "id", "folio", "estatus", "cliente_nombre", "fecha_confirmacion"
            )[:20]
        )
        estatus_labels = dict(Pedido.CHOICES_ESTATUS)
        for fila in drill_down:
            fila["estatus_label"] = estatus_labels.get(fila["estatus"], str(fila["estatus"]))
            fila["vencido"] = fila["fecha_confirmacion"] < inicio_hoy
        return {
            "disponible": True,
            "criterio": (
                f"Pedido autorizado o en proceso con fecha compromiso anterior a hoy (vencido) "
                f"o de hoy a los próximos {self.DIAS_POR_VENCER} días (por vencer)."
            ),
            "total": total,
            "vencidos": conteos["vencidos"],
            "por_vencer": conteos["por_vencer"],
            "dias_por_vencer": self.DIAS_POR_VENCER,
            "drill_down": drill_down,
            "drill_down_total": total,
            "drill_down_truncado": total > len(drill_down),
        }


def _guardar_renglon_y_recalcular(serializer, pedido_de, campo_importe):
    """#1832: alta o edición de un renglón suelto (``/pedido-detalle/``,
    ``/pedido-detalle-talla/``). Como en los demás caminos, se recalculan los importes por
    renglón (#1121) y el encabezado del pedido, también el del anterior si el renglón
    cambió de pedido. Sin revisar el anticipo: estos endpoints nunca lo compararon."""
    anterior = pedido_de(serializer.instance) if serializer.instance is not None else None
    with transaction.atomic():
        renglon = serializer.save()
        for pedido in {p.pk: p for p in (anterior, pedido_de(renglon)) if p is not None}.values():
            subtotales.recalcular_pedido(pedido)
            subtotales.recalcular_totales_pedido(pedido, revisar_anticipo=False)
    renglon.refresh_from_db(fields=[campo_importe])  # la respuesta, con su importe nuevo


class PedidoDetalleViewSet(viewsets.ModelViewSet):
    queryset = PedidoDetalle.objects.all()
    serializer_class = PedidoDetalleSerializer
    http_method_names = ["get", "post", "patch"]

    def perform_create(self, serializer):
        _guardar_renglon_y_recalcular(serializer, lambda detalle: detalle.pedido, "subtotal_linea")

    def perform_update(self, serializer):
        _guardar_renglon_y_recalcular(serializer, lambda detalle: detalle.pedido, "subtotal_linea")

    def get_queryset(self):
        # Aislamiento multi-tenant vía la FK ``pedido`` -> ``Pedido.empresa``.
        # Sin este override el ViewSet servía ``PedidoDetalle`` de todas las
        # empresas (list/retrieve/patch). Misma convención que
        # ``PedidoViewSet.get_queryset()``: superuser ve todo; sin empresa no se
        # ve nada; el resto sólo su empresa.
        user = self.request.user
        qs = super().get_queryset()
        # Solo la empresa activa, superusuario incluido (EC-798).
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return qs.none()
        return qs.filter(pedido__empresa=empresa)

    @action(detail=True, methods=["post"])
    def anular(self, request, pk=None):
        return Response({"msg": "PedidoDetalleViewSet.anular"})


class PedidoDetalleTallaViewSet(viewsets.ModelViewSet):
    queryset = PedidoDetalleTalla.objects.all()
    serializer_class = PedidoDetalleTallaSerializer
    http_method_names = ["get", "post", "patch"]

    def perform_create(self, serializer):
        _guardar_renglon_y_recalcular(serializer, lambda talla: talla.pedido_detalle.pedido, "subtotal_talla")

    def perform_update(self, serializer):
        _guardar_renglon_y_recalcular(serializer, lambda talla: talla.pedido_detalle.pedido, "subtotal_talla")

    def get_queryset(self):
        # Aislamiento multi-tenant vía ``pedido_detalle`` -> ``pedido`` ->
        # ``Pedido.empresa``. Sin este override el ViewSet servía
        # ``PedidoDetalleTalla`` de todas las empresas (list/retrieve/patch).
        # Misma convención que ``PedidoViewSet.get_queryset()``.
        user = self.request.user
        qs = super().get_queryset()
        # Solo la empresa activa, superusuario incluido (EC-798).
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return qs.none()
        return qs.filter(pedido_detalle__pedido__empresa=empresa)


class MesaControlViewSet(CotizacionViewSet):
    """
    ViewSet exclusivo para Mesa de Control para gestionar cotizaciones en revisión,
    ver stock y realizar acciones de autorización.
    """

    http_method_names = ["get", "post"]

    # Estatus del listado: EN REVISION y CAMBIOS SOLICITADOS. ``kpis/`` no lo aplica.
    ESTATUS_LISTADO = (2, 5)

    # De las acciones del modo servidor del listado de Ventas (EC-811) se publican
    # ``kpis/`` (EC-1061), con su propio queryset: todos los estatus, y
    # ``opciones/`` (EC-1072), sobre el queryset del listado: estatus [2, 5].
    # ``tablero/`` en Mesa de Control sigue sin decidirse: con ``None`` DRF no
    # registra la ruta, y ``/mesa-control/tablero/`` cae en el detalle con un pk no
    # numérico → 404.
    tablero = None

    # ``onboarding/`` (#1722) no se publica aquí: la heredada era una copia idéntica de
    # ``cotizaciones/onboarding/`` (mismo permiso y datos, sin el alcance de Mesa de
    # Control) que nadie usa; las cotizaciones se capturan por esa y Mesa de Control
    # edita pedidos por ``pedidos/{id}/editar-mesa-control/``. Como ``tablero``: GET
    # ``/mesa-control/onboarding/`` cae en el detalle → 404, y POST → 405.
    onboarding = None

    # ``opciones/`` con el mismo código que el listado, como ``kpis/``. Desde #1811
    # ``CotizacionViewSet`` también lo exige; aquí se deja explícito porque ve toda la
    # empresa: sin él, un operador del departamento MESACONTROL sin código de lectura
    # recibiría los catálogos de la empresa mientras el listado le responde 403.
    codigos_lectura = {**CotizacionViewSet.codigos_lectura, "opciones": CODIGOS_COTIZACIONES}

    def get_queryset(self):
        return self._alcance_mesa(cotizaciones_base().filter(estatus__in=self.ESTATUS_LISTADO))

    def visibles_para_repetir(self):
        # #1850: la cotización ya autorizada (estatus 3) sale del listado [2, 5], no del
        # alcance de Mesa de Control: el reintento de ``autorizar/`` la sigue viendo.
        return self._alcance_mesa(cotizaciones_base())

    @extend_schema(
        summary="KPIs de cotizaciones de Mesa de Control (todos los estatus)",
        parameters=PARAMETROS_FILTRO_COTIZACIONES,
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=["get"], url_path="kpis")
    def kpis(self, request):
        """Mismo payload que ``/cotizaciones/kpis/`` (``cotizaciones_listado.kpis``)
        sobre el alcance del listado de Mesa de Control, pero sin su filtro de
        estatus [2, 5]: cuenta los cinco (EC-1061). El operador de mesa ve toda su
        empresa; ``/cotizaciones/kpis/`` lo acotaría a sus cotizaciones como
        vendedor. Mismo permiso (``codigos_lectura["kpis"]``) y filtros que el listado."""
        validar_parametros(request, cotizaciones_listado.PARAMETROS_FILTRO)
        qs = self._alcance_mesa(cotizaciones_base())
        return Response({"generado_en": timezone.now(), **cotizaciones_listado.kpis(qs)})

    @extend_schema(
        summary="Opciones de los filtros del listado de Mesa de Control (cliente, vendedor y moneda)",
        description=(
            "Mismo payload que `/cotizaciones/opciones/` sobre el alcance del listado de Mesa "
            "de Control (estatus 2 y 5; toda la empresa para el operador), sin reaccionar a "
            "filtros. Mismo permiso de lectura que el listado. Cualquier parámetro → 400."
        ),
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=["get"], url_path="opciones")
    def opciones(self, request):
        """``cotizaciones_listado.opciones`` sobre ``self.get_queryset()``: el alcance
        y los estatus [2, 5] del listado (EC-1072). Se redefine sólo por su schema."""
        return super().opciones(request)

    def _alcance_mesa(self, base):
        """Alcance de Mesa de Control (empresa y rol) sobre ``base``, más los filtros
        de query param y el orden del listado (``_apply_filters``). El filtro de
        estatus lo pone quien llama: el listado [2, 5], ``kpis/`` ninguno."""
        user = self.request.user
        # Quién es de mesa de control lo decide ``es_mesa_control``, la misma regla
        # que las acciones POST (``_require_mesa_control``) y que la bandera del
        # perfil (EC-944): un operador que puede autorizar ve el listado sobre el
        # que actúa. Sin empresa activa no pasa (falla cerrado): su rol se resuelve
        # sobre la empresa activa, y sin ella no hay rol.
        if not es_mesa_control(user):
            return Cotizacion.objects.none()

        if getattr(user, "is_superuser", False) or getattr(user, "is_admin_empresa", False):
            # Mismo alcance que ``CotizacionViewSet`` y que el buscador global:
            # una sola definición en ``ventas.scope``. Sin alcance (sin empresa
            # activa) sale ANTES de ``_apply_filters``, que valida los parámetros y
            # respondería 400 donde corresponde ``200 []`` / KPIs en cero.
            qs, con_alcance = alcance_cotizaciones(base, user)
            if not con_alcance:
                return qs
        else:
            # Mesa de control NO admin: ve toda la empresa (``es_mesa_control``
            # garantiza que hay empresa activa). No se pasa por
            # ``cotizaciones_visibles`` porque su sub-scope por ``vendedor``
            # (decidido sólo con ``is_admin_empresa``) dejaría fuera justo las
            # cotizaciones que mesa de control debe revisar, y ``ventas.scope`` es
            # compartido con ``CotizacionViewSet`` y el buscador global: no puede
            # ampliarse sólo para este listado.
            qs = base.filter(empresa_id=user.empresa_id)

        # Se delega en ``_apply_filters`` (heredado de ``CotizacionViewSet``) el
        # ordenamiento y los filtros de query params, en vez de duplicar aquí una
        # variante que divergía del listado de cotizaciones. ``_apply_filters``
        # también aporta el ``Prefetch`` de ``cotizaciondetalle`` en ``retrieve``
        # y las anotaciones (``pedido_id``/``pedido_folio``/``piezas``) en
        # ``list``, así que no se declara aquí un prefetch propio: duplicar el
        # mismo lookup con otro queryset hace que Django reviente al ejecutar.
        return self._apply_filters(qs.select_related("cliente", "sucursal", "moneda", "vendedor"))

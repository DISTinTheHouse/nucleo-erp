from datetime import timedelta
from django.utils.dateparse import parse_date
from decimal import Decimal
import logging

from django.db import IntegrityError, OperationalError, transaction
from django.core.exceptions import FieldDoesNotExist
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import (
    BooleanField, Case, Count, DecimalField, Exists, ExpressionWrapper, Max, Min, OuterRef, Prefetch, Q, Subquery, Sum,
    Value, When,
)
from django.db.models.functions import Coalesce
from django.http import HttpResponse
from django.utils import timezone
from django.http import QueryDict
from rest_framework.filters import OrderingFilter
from rest_framework import serializers, status, viewsets
from rest_framework.views import APIView
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, MethodNotAllowed, NotFound, PermissionDenied, ValidationError
from rest_framework.fields import get_error_detail
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response
from rest_framework.permissions import SAFE_METHODS, BasePermission, IsAuthenticated
from catalogo.tallas import ordenar_tallas
from finanzas.api.idempotencia import AltaIdempotenteMixin, CodigoDeErrorEnEncabezadoMixin, PARAMETRO_IDEMPOTENCY_KEY
from finanzas.api.permisos import permisos_de_la_peticion
from finanzas.services import cancelacion_auditoria as canc
from finanzas.services.facturama.acceso import empresa_usa_facturama, puede_consultar_cfdis, puede_usar_facturama
from finanzas.services.facturama.client import estado_configuracion
from finanzas.services.facturama.service import FacturamaService
from finanzas.services.facturama.cfdi_payload import metodo_pago_de_la_factura_en_consulta, q_factura_ppd
from finanzas.services.facturama.exceptions import FacturamaAPIException
from finanzas.services.pdf_fusion_service import fusionar_pdf_factura_proveedor
from finanzas.services.factura_proveedor_montos import completar_linea, recalcular_encabezado
from finanzas.services.factura_proveedor_recepcion import validar_alta_contra_recepcion
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiParameter, extend_schema, extend_schema_view, inline_serializer,
)
from finanzas.services.syncfy.client import SyncfyClient
from finanzas.services.syncfy.exceptions import SyncfyAPIException
from finanzas.exceptions import (
    CONCURRENCY_SQLSTATES,
    CONCURRENT_OPERATION_MESSAGE,
    DUPLICATE_RECORD_MESSAGE,
    UNIQUE_VIOLATION,
    ConcurrentOperationError,
    ErrorDeNegocio,
    database_error_sqlstate,
)
from finanzas.models import (
    AlertaMora,
    Banco,
    CentroCosto,
    Cobro,
    CobroDetalle,
    ConciliacionBancaria,
    CuentaBancaria,
    CuentaContable,
    CuentaPorCobrar,
    CuentaPorPagar,
    ConceptoContable,
    ConfiguracionContable,
    ParametrosContabilidad,
    Factura,
    FacturaDetalle,
    FacturaProveedor,
    FacturaProveedorDetalle,
    MovimientoBancario,
    NotaCredito,
    NotaCreditoDetalle,
    Pago,
    PagoDetalle,
    Poliza,
    PolizaDetalle,
    SyncfyUser
)

from finanzas.api.serializers import (
    IMPORTES_NOTA_CREDITO,
    validar_importes_nota_credito,
    AjusteMaquilaSerializer,
    AlertaMoraSerializer,
    BancoSerializer,
    CancelacionFacturaInputSerializer,
    CancelacionInputSerializer,
    CancelacionNotaCreditoInputSerializer,
    CancelacionRepInputSerializer,
    CentroCostoSerializer,
    CobroLecturaSerializer,
    CobroLigeraSerializer,
    CobroSerializer,
    ConciliacionBancariaSerializer,
    ConciliacionPrepararInputSerializer,
    CuentaBancariaSerializer,
    CuentaContableSerializer,
    CuentaPorCobrarDetalleSerializer,
    CuentaPorCobrarListSerializer,
    CuentaPorCobrarSerializer,
    CuentaPorPagarCreateSerializer,
    CuentaPorPagarLecturaSerializer,
    CuentaPorPagarSerializer,
    ConfiguracionContableSerializer,
    ParametrosContabilidadSerializer,
    FacturaListSerializer,
    FacturaRetrieveSerializer,
    FacturaSerializer,
    FacturaDesdePedidoInputSerializer,
    FacturaPendienteCobroInputSerializer,
    FacturaProveedorLecturaSerializer,
    FacturaProveedorLigeraSerializer,
    FacturaProveedorSerializer,
    MovimientoBancarioSerializer,
    NotaCreditoLecturaSerializer,
    NotaCreditoListSerializer,
    NotaCreditoLigeraSerializer,
    NotaCreditoSerializer,
    PagoLecturaSerializer,
    PagoLigeraSerializer,
    PagoSerializer,
    PolizaLecturaSerializer,
    PolizaLigeraSerializer,
    PolizaSerializer,
    FacturamaProductSerializer,
    FacturamaCfdiFileSerializer,
    FacturamaAcuseSerializer,
)

from finanzas.services.alerta_mora_service import AlertaMoraService
from finanzas.services.cobro_service import CobroService
from finanzas.services.conciliacion_service import ConciliacionService
from finanzas.services.cuenta_por_pagar_service import CuentaPorPagarService
from finanzas.services.dashboard_service import DashboardFinancieroService, _quantize
from finanzas.services.factura_service import FacturaService
from finanzas.services.movimiento_bancario_service import MovimientoBancarioService
from finanzas.services.nota_credito_service import NotaCreditoService
from finanzas.services.nota_credito_poliza_service import NotaCreditoPolizaService
from finanzas.services.pago_service import PagoService
from finanzas.services.plan_contable_service import PlanContableService
from finanzas.services.factura_cancelacion_service import FacturaCancelacionService
from finanzas.services.factura_inventario_service import FacturaInventarioService
from finanzas.services.factura_emision_service import FacturaEmisionService
from finanzas.services.factura_timbrado_service import PENDIENTE_CFDI, FacturaTimbradoService, timbrado_en_curso
from finanzas.services.factura_proveedor_responsable import filtrar_por_responsable
from finanzas.services.factura_vendedor import anotar_vendedor, filtrar_por_vendedor
from finanzas.services.factura_poliza_service import FacturaPolizaService
from finanzas.services.factura_proveedor_poliza_service import FacturaProveedorPolizaService
from finanzas.services.poliza_origen_service import folios_de_origen
from finanzas.services.poliza_service import PolizaService
from finanzas.services.reporte_contable_service import LIMITE_OMISION, ReporteContableService
from finanzas.scope import (
    cobros_por_sucursal,
    exigir_factura_visible,
    por_sucursal,
    resolver_sucursal_documento,
    sucursales_de_cxcs,
    sucursales_de_cxps,
)
from finanzas.utils.folios import (
    TIPOS_DOCUMENTO_FACTURA,
    folio_factura_ocupado,
    generate_factura_folio,
    generate_poliza_folio,
    tomar_candado_folios_factura,
)
from nucleo.borrado import BorradoProtegidoComo409Mixin
from nucleo.kpis import entero_estricto, error_de_parametro, vacio
from nucleo.listados import ListadoPaginableMixin, respuesta_listado_paginable
from nucleo.models import Moneda, SerieFolio, Sucursal

PERMISO_CANCELAR_FACTURA = 'E-FIN-FACTURAS'
from ventas.models import Pedido, PedidoDetalleTalla
from terceros.models import Cliente
from terceros.api.serializers import ClienteSerializer


_VERDADEROS = {"1", "true", "si", "sí", "yes"}
_FALSOS = {"", "0", "false", "no"}


def _bool_param(v, campo="valor"):
    """Booleano de query string. Ausente o vacío = False; un valor que no es ni
    verdadero ni falso responde 400 en vez de invertir el filtro en silencio (#899)."""
    s = str(v if v is not None else "").strip().lower()
    if s in _VERDADEROS:
        return True
    if s in _FALSOS:
        return False
    raise error_de_parametro(campo, "Debe ser true o false.")


def _bool_opcional(qp, nombre):
    """Booleano de un filtro que se puede omitir (``?activo=``, ``?acepta_movimientos=``):
    ausente, vacío o de solo espacios → ``None`` (no filtra); si no, ``_bool_param``.
    #1608: las vistas comprobaban ``not in (None, "")`` y ``?activo=%20`` pasaba esa
    comprobación; ``_bool_param`` lo recortaba a ``""`` y lo leía como ``false``, así que
    el listado traía solo las bajas."""
    valor = qp.get(nombre)
    return None if vacio(valor) else _bool_param(valor, nombre)


def _opcion_param(qp, nombre, modelo, campo=None):
    """Un valor del catálogo (``choices``) de ``modelo.campo`` en ``?nombre=``, con su
    mayúscula exacta como ``_estatus_param``. Ausente o vacío → ``None``; fuera del
    catálogo → 400 (#1608: ``?tipo=xyz`` respondía ``200 []``, igual que "no hay")."""
    valor = (qp.get(nombre) or "").strip()
    if not valor:
        return None
    validos = [clave for clave, _ in modelo._meta.get_field(campo or nombre).choices]
    if valor not in validos:
        raise error_de_parametro(nombre, f"Valor inexistente. Usa {', '.join(validos)}.")
    return valor


def _fecha_param(qp, nombre, alias, defecto):
    """Fecha ``AAAA-MM-DD`` de ``?nombre=`` o, si va vacía, de ``?alias=``; las dos vacías
    → ``defecto``; mal formada → 400 con la clave ``nombre``."""
    valor = (qp.get(nombre) or "").strip() or (qp.get(alias) or "").strip()
    if not valor:
        return defecto
    try:
        fecha = parse_date(valor)
    except ValueError:
        fecha = None
    # ``parse_date`` también acepta ``20260101``, ``2026-W01-1`` y ``2026-1-5``.
    if fecha is None or fecha.isoformat() != valor:
        raise error_de_parametro(nombre, "Usa el formato AAAA-MM-DD.")
    return fecha


def _exigir_rango(fecha_inicio, fecha_fin):
    """Rango invertido → 400; una fecha vacía (``None``) deja ese lado abierto."""
    if fecha_inicio and fecha_fin and fecha_inicio > fecha_fin:
        raise error_de_parametro("fecha_fin", "No puede ser anterior a fecha_inicio.")


def _estatus_param(qp, modelo):
    """``?estatus=`` de los listados de finanzas (#1586, #1591, #1595): uno o varios
    separados por coma (como OC y recepciones, EC-782), cada uno del catálogo del modelo
    con su mayúscula exacta (``Pendiente``). Ausente, vacío o con solo comas y espacios
    (``?estatus=,``, #1636) → ``None`` (no filtra); un valor fuera del catálogo → 400:
    antes respondía 200 vacío, igual que "no hay nada"."""
    lista = [parte.strip() for parte in (qp.get("estatus") or "").split(",") if parte.strip()]
    if not lista:
        return None
    validos = [clave for clave, _ in modelo._meta.get_field("estatus").choices]
    if any(v not in validos for v in lista):
        raise error_de_parametro("estatus", f"Estatus inexistente. Usa {', '.join(validos)}.")
    return lista


def _cliente_param(qp):
    """Id de ``?cliente=`` o, si va vacío, de ``?cliente_id=``; los dos vacíos → ``None``;
    inválido → 400 con la clave ``cliente`` (EC-1016)."""
    return _id_param(qp, FILTROS_ID["cliente"])


def _periodo_param(qp):
    """``(fecha_inicio, fecha_fin)`` de un resumen de lectura (resumen de cobros y
    dashboard): por omisión del día 1 del mes a hoy; alias ``fecha_desde`` /
    ``fecha_hasta``; un rango invertido → 400, mismo mensaje que reportes-contables/."""
    hoy = timezone.localdate()
    fecha_inicio = _fecha_param(qp, "fecha_inicio", "fecha_desde", hoy.replace(day=1))
    fecha_fin = _fecha_param(qp, "fecha_fin", "fecha_hasta", hoy)
    _exigir_rango(fecha_inicio, fecha_fin)
    return fecha_inicio, fecha_fin


# Alcance (#1054, EC-798): nadie lee ni escribe fuera de su empresa activa,
# superusuario incluido. Un ERP opera una empresa a la vez y el M2M ``empresas``
# sólo dice a cuáles puede cambiarse el usuario. No hay rama de superusuario en
# este módulo: el predicado ``_puede_ver_todo`` (siempre ``False``) y sus 57 ramas
# muertas se quitaron para que no puedan reactivarse de golpe.


def _user_empresa_or_none(user):
    """Devuelve ``user.empresa``, superusuario incluido; sin empresa activa,
    ``PermissionDenied``. Nunca devuelve ``None``."""
    empresa = getattr(user, "empresa", None)
    if empresa is None:
        raise PermissionDenied("Usuario sin empresa asignada.")
    return empresa


def _aplicar_scope_empresa(qs, user, lookup="empresa"):
    """Filtra por la empresa activa del usuario mediante ``lookup`` (default
    ``empresa``), superusuario incluido. Sin empresa → ``qs.none()``."""
    empresa = getattr(user, "empresa", None)
    if empresa is None:
        return qs.none()
    return qs.filter(**{lookup: empresa})


def _resolve_empresa(user, validated_data=None, *, required=True, allow_user_empresa_fallback=True):
    """Resuelve la empresa para operaciones write (create/update/action).

    Para todos, superusuario incluido (#1054):
    - Requiere ``user.empresa`` (si no → PermissionDenied).
    - Si ``validated_data`` trae ``empresa``, DEBE ser la activa (si no → 400).
    - Si no la trae, se usa ``user.empresa``.
    """
    validated_data = validated_data or {}
    data_emp = validated_data.get("empresa") if validated_data else None
    user_emp = getattr(user, "empresa", None)

    if user_emp is None:
        raise PermissionDenied("Usuario sin empresa asignada.")

    if data_emp is not None and getattr(data_emp, "pk", data_emp) != user_emp.pk:
        raise ValidationError({"empresa": "La empresa indicada no coincide con su usuario."})

    if allow_user_empresa_fallback:
        return data_emp or user_emp
    return data_emp if data_emp is not None else user_emp


def _validate_fk_empresa(user, related_obj, field_name, user_emp, *, permite_global=False):
    """Valida que un FK pertenezca a ``user_emp``. Falla cerrado (EC-846).

    Un FK sin empresa (``empresa_id`` null) se rechaza igual que uno de otra
    empresa: antes se dejaba pasar y un Cliente/Proveedor huérfano podía ligarse
    a cualquier documento. ``permite_global=True`` acepta el null sólo donde es
    diseño: la ``Moneda`` global del sistema (catálogo híbrido, igual que en
    compras). Sin ``user_emp`` no hay contra qué validar: 403, nunca un pase en
    silencio (todos los llamadores la resuelven antes con ``_resolve_empresa``,
    que ya da 403 sin empresa).
    """
    if related_obj is None:
        return
    if user_emp is None:
        raise PermissionDenied("Usuario sin empresa asignada.")
    obj_emp = getattr(related_obj, "empresa_id", None)
    if obj_emp is None and permite_global:
        return
    if obj_emp != user_emp.pk:
        raise ValidationError(
            {field_name: f"{field_name.replace('_', ' ').capitalize()} no pertenece a la empresa."}
        )


def _exigir_de_la_empresa_del_usuario(user, empresa_id):
    """Guard de edición, borrado y acciones (EC-846): el registro --o el documento
    del que cuelga-- es de la empresa activa del usuario. Falla cerrado: sin empresa
    en el usuario o en el registro → 403; antes ambos casos pasaban sin comprobar."""
    empresa = getattr(user, "empresa", None)
    if empresa is None or empresa_id is None or empresa_id != empresa.pk:
        raise PermissionDenied()


def _attr_chain(obj, *attrs):
    current = obj
    for attr in attrs:
        current = getattr(current, attr, None)
        if current is None:
            return None
    return current


def _empresa_id_relacionada(obj):
    """Empresa de un objeto, directa o vía FK padre (varios detalles no la cargan directo)."""
    for chain in (
        ("empresa_id",),
        ("factura", "empresa_id"),
        ("factura_proveedor", "empresa_id"),
        ("cuenta_bancaria", "empresa_id"),
        ("orden_compra", "empresa_id"),
        ("recepcion", "empresa_id"),
        ("poliza", "empresa_id"),
    ):
        empresa_id = _attr_chain(obj, *chain)
        if empresa_id is not None:
            return empresa_id
    return None


def _validate_related_parent_empresa(related_obj, field_name, parent_empresa):
    """Línea hija debe pertenecer a la empresa del documento padre. Corre siempre, incluso superuser.

    Una línea cuya empresa no se puede resolver se rechaza (EC-846): todas las
    relaciones que llegan aquí tienen empresa NOT NULL directa o vía su padre.
    """
    if related_obj is None or parent_empresa is None:
        return
    related_empresa_id = _empresa_id_relacionada(related_obj)
    parent_empresa_id = getattr(parent_empresa, "pk", parent_empresa)
    if related_empresa_id != parent_empresa_id:
        raise ValidationError(
            {field_name: [f"{field_name.replace('_', ' ').capitalize()} no pertenece a la misma empresa del documento."]}
        )


class ErroresDeNegocioComo400Mixin:
    """Traduce el ``ErrorDeNegocio`` que lanzan los servicios a la 400 de DRF.

    Los servicios de ``finanzas`` no pueden levantar la ``ValidationError`` de
    DRF —deben seguir siendo agnósticos del framework—, así que DRF no las
    conocía y las dejaba escapar como un 500. Cada regla de negocio violada
    (importe que excede el saldo, pago sin detalle, póliza descuadrada) llegaba
    al frontend como un error opaco. Antes del alta de líneas anidadas esos
    caminos eran inalcanzables; ahora son de uso diario.

    Se convierte **sólo** ``ErrorDeNegocio``, no la ``ValidationError`` de Django
    a secas: un ``Model.clean()``, un validador de campo o una librería de
    terceros levantan esa misma clase ante datos corruptos o un bug de
    configuración, y eso es un 500 legítimo que debe verse en monitoreo, no un
    400 que el cliente no puede accionar. La subclase es la que marca "esto sí es
    para el cliente".

    Se traduce aquí, en la frontera HTTP de finanzas, y no con un
    ``EXCEPTION_HANDLER`` global, para no cambiar el comportamiento de las demás
    apps. Va en ``handle_exception`` y no en cada ``perform_*`` porque cubre de
    una sola vez las ~26 llamadas a servicios repartidas entre ``perform_create``,
    ``perform_update``, ``perform_destroy`` y las acciones ``@action``, sin que
    una ruta nueva se quede fuera por olvido.

    Se conserva la forma del mensaje: los servicios lanzan diccionarios como
    ``{"cobro_detalles": [...]}`` y así llegan al cliente, que puede mapear el
    error a su campo. La conversión la hace ``get_error_detail`` de DRF, que
    además preserva el ``code`` de cada error e interpola sus ``params``.
    """

    def handle_exception(self, exc):
        if isinstance(exc, ErrorDeNegocio):
            exc = ValidationError(get_error_detail(exc))
        return super().handle_exception(exc)


class ConcurrentOperationConflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = CONCURRENT_OPERATION_MESSAGE
    default_code = "operacion_concurrente"


class RegistroDuplicadoConflict(APIException):
    """409 de un índice único que rechazó la segunda de dos escrituras simultáneas."""

    status_code = status.HTTP_409_CONFLICT
    default_detail = DUPLICATE_RECORD_MESSAGE
    default_code = "registro_duplicado"


logger = logging.getLogger(__name__)


class ConcurrencyConflictsAs409Mixin:
    """Traduce los choques con otra transacción a 409 en lugar de un 500.

    Dos fuentes, y sólo ésas:

    - ``ConcurrentOperationError``: un servicio pidió sus bloqueos con NOWAIT y
      otra transacción ya los tenía (el guard de borrado de CxP).
    - Un ``OperationalError`` de Postgres con SQLSTATE 40P01 (deadlock) o 55P03
      (bloqueo no disponible), venga de donde venga. ``PagoService`` bloquea en dos
      órdenes opuestos, así que un deadlock residual sigue siendo posible: Postgres
      aborta a una de las transacciones y aquí sale como algo que el cliente puede
      reintentar.

    - Un ``IntegrityError`` con SQLSTATE 23505 (índice único): dos peticiones guardaron
      el mismo dato a la vez y la segunda chocó (auditoría 14 dic 2026: el UUID repetido de
      una nota de crédito salía como 500 en HTML). 409 con código ``registro_duplicado``:
      el cliente recarga antes de reintentar. Queda en el log como advertencia.

    Cualquier otro ``DatabaseError`` sigue saliendo como 500. El 409 es el de
    ``hr`` y ``produccion`` (subclase de ``APIException``); el cuerpo es una lista
    con el mensaje, como los demás errores sin campo de finanzas.
    """

    def handle_exception(self, exc):
        if isinstance(exc, ConcurrentOperationError):
            exc = ConcurrentOperationConflict([str(exc)])
        elif (
            isinstance(exc, OperationalError)
            and database_error_sqlstate(exc) in CONCURRENCY_SQLSTATES
        ):
            exc = ConcurrentOperationConflict([CONCURRENT_OPERATION_MESSAGE])
        elif isinstance(exc, IntegrityError) and database_error_sqlstate(exc) == UNIQUE_VIOLATION:
            logger.warning("Índice único en %s convertido a 409: %s", type(self).__name__, exc)
            exc = RegistroDuplicadoConflict([DUPLICATE_RECORD_MESSAGE])
        return super().handle_exception(exc)


# Los tres viewsets base de finanzas. Existen para que la traducción de errores
# de negocio sea por construcción y no por memoria: antes el mixin se aplicaba
# clase por clase y siete viewsets se habían quedado fuera, de modo que volvían a
# responder 500 en cuanto su ``perform_*`` llamara a un servicio. Cada base
# conserva la clase de DRF que ya usaba el viewset, así que ninguna superficie
# HTTP cambia: ``AlertaMoraViewSet`` sigue siendo de sólo lectura y
# ``DashboardFinancieroViewSet`` sigue sin rutas de detalle. El mapeo de choques
# de concurrencia a 409 va en las mismas bases por la misma razón.
def lee_seccion_finanzas(permisos, seccion):
    """Lectura de una sección de Finanzas: ``R-CONTABILIDAD`` (todo el módulo, #636) o
    el código de la sección (EC-746). ``permisos``: ``permisos_de_la_peticion``. La usan
    ``PermisoFinanzas`` y las secciones de finanzas de la vista 360 del pedido (#1243)."""
    return 'R-CONTABILIDAD' in permisos or bool(seccion and seccion in permisos)


class PermisoFinanzas(BasePermission):
    """Lecturas: ``R-CONTABILIDAD`` (#636) o, en los viewsets que declaran
    ``codigo_lectura_seccion``, también ese código de sección (EC-746): el de módulo lee
    todo Finanzas y el de sección sólo su sección, igual que en el frontend. Escrituras:
    ``E-FIN-FACTURAS`` (#856), revisado antes de validar el body. Un POST que solo lee se
    declara en ``acciones_de_lectura`` del viewset y se trata como lectura. Las acciones en
    ``acciones_solo_modulo`` no aceptan el código de sección: siguen exigiendo
    ``R-CONTABILIDAD``. Superusuario y admin de empresa pasan siempre."""

    def has_permission(self, request, view):
        permisos = permisos_de_la_peticion(request)
        if request.method in SAFE_METHODS or getattr(view, "action", None) in getattr(view, "acciones_de_lectura", ()):
            seccion = getattr(view, "codigo_lectura_seccion", None)
            if getattr(view, "action", None) in getattr(view, "acciones_solo_modulo", ()):
                seccion = None
            return lee_seccion_finanzas(permisos, seccion)
        self.message = getattr(view, "mensaje_sin_permiso_escritura", "No tienes permiso para modificar datos de finanzas.")
        return PERMISO_CANCELAR_FACTURA in permisos


# El ``DELETE`` que cancela en vez de borrar (cobro/pago Aplicado, movimiento bancario,
# CxP con pagos) exige el motivo en la URL (#1399).
_DESTROY_CON_MOTIVO = extend_schema(parameters=[OpenApiParameter(
    "motivo", str, OpenApiParameter.QUERY, required=False,
    description="Motivo de la cancelación (hasta 500 caracteres). Obligatorio cuando el DELETE cancela.",
)])


#: Filtros por id del módulo: ``principal -> (principal, *alias)``. Como ``_cliente_param``
#: (EC-1016), vale el primero que no venga vacío (los espacios cuentan como vacío) y el 400
#: sale con la clave principal (#1517). Un no numérico respondía 500 (``ValueError`` de Django).
FILTROS_ID = {grupo[0]: grupo for grupo in (
    ("cliente", "cliente_id"), ("proveedor", "proveedor_id"), ("moneda", "moneda_id"),
    ("factura", "factura_id"), ("pedido", "pedido_id"), ("oc", "orden_compra", "orden_compra_id"),
    ("recepcion", "recepcion_id"), ("salida_maquila",), ("origen_id",), ("sucursal", "sucursal_id"),
    ("centro_costo", "centro_costo_id"), ("cuenta_bancaria", "cuenta_bancaria_id"), ("cobro", "cobro_id"),
    ("pago", "pago_id"), ("cuenta_por_cobrar", "cxc"), ("cuenta_por_pagar", "cxp"),
    ("factura_proveedor", "factura_proveedor_id"), ("banco", "banco_id"),
    ("cuenta_contable", "cuenta_contable_id"),
)}


# --- OpenAPI de los filtros que se leen a mano en ``get_queryset`` (#1587, #1596) ---
# drf-spectacular no los ve; sin esto ``/api/docs/`` solo mostraba ``ordering``.


def _param_filtro_id(grupo, descripcion):
    nombre, *alias = FILTROS_ID[grupo]
    texto = descripcion + (" Alias: " + ", ".join(f"`{a}`" for a in alias) + "." if alias else "")
    return OpenApiParameter(nombre, OpenApiTypes.INT, description=texto + " Vacío no filtra; `0` filtra (lista vacía, #1646); no entero → 400.")


def _params_fecha(campo):
    return [
        OpenApiParameter("fecha_inicio", OpenApiTypes.DATE, description=(
            f"`{campo}` desde, inclusive (AAAA-MM-DD). Alias `fecha_desde`. Mal formada → 400.")),
        OpenApiParameter("fecha_fin", OpenApiTypes.DATE, description=(
            f"`{campo}` hasta, inclusive. Alias `fecha_hasta`. Mal formada o anterior a `fecha_inicio` → 400.")),
    ]


def _param_estatus(modelo):
    validos = [clave for clave, _ in modelo._meta.get_field("estatus").choices]
    return OpenApiParameter("estatus", OpenApiTypes.STR, description=(
        "Uno o varios separados por coma: " + ", ".join(f"`{v}`" for v in validos) + ". Otro valor → 400."))


def _param_bool(nombre, descripcion):
    return OpenApiParameter(nombre, OpenApiTypes.BOOL, description=(
        descripcion + " `true`/`false` (también `1`/`0`); vacío = `false`; otro valor → 400."))


def _param_folio(descripcion):
    return OpenApiParameter("folio", OpenApiTypes.STR, description=descripcion)


def _param_bool_opcional(nombre, descripcion):
    """Booleano leído con ``_bool_opcional``: a diferencia de ``_param_bool``, vacío no filtra."""
    return OpenApiParameter(nombre, OpenApiTypes.BOOL, description=(
        descripcion + " `true`/`false` (también `1`/`0`); vacío o solo espacios no filtra; otro valor → 400."))


def _param_contiene(nombre, descripcion):
    return OpenApiParameter(nombre, OpenApiTypes.STR, description=(
        f"Contiene, sin distinguir mayúsculas, en {descripcion}. Vacío no filtra."))


def _param_opcion(nombre, modelo, descripcion, campo=None):
    """Parámetro leído con ``_opcion_param``: el catálogo del campo como ``enum``."""
    validos = [clave for clave, _ in modelo._meta.get_field(campo or nombre).choices]
    return OpenApiParameter(nombre, OpenApiTypes.STR, enum=validos, description=(
        f"{descripcion} Uno de: " + ", ".join(f"`{v}`" for v in validos)
        + ", con su mayúscula exacta. Vacío no filtra; otro valor → 400."))


def _id_param(qp, grupo, clave=None):
    """Id del primer parámetro de ``grupo`` que no venga vacío ni con solo espacios;
    todos vacíos → ``None``; inválido → 400 con la clave ``clave`` (por omisión, ``grupo[0]``)."""
    valor = next((qp.get(n) for n in grupo if not vacio(qp.get(n))), None)
    return entero_estricto(valor, clave or grupo[0])


class FiltrosIdComo400Mixin:
    """Cada viewset declara en ``filtros_id`` los filtros por id que aplica (claves de
    ``FILTROS_ID``): solo esos se validan (#1555: validar uno que no filtra hacía creer
    que funcionaba) y ``id_filtro`` regresa el mismo valor que se validó (#1554: con
    ``qp.get(a) or qp.get(b)``, ``" "`` llegaba al filtro y respondía 500)."""

    filtros_id = ()

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        for nombre in self.filtros_id:
            self.id_filtro(nombre)

    def id_filtro(self, nombre):
        return _id_param(self.request.query_params, FILTROS_ID[nombre])


class DetalleSinFiltrosDeListadoMixin:
    """#1526: los filtros del listado (``?cliente=``, ``?estatus=``, fechas…) viven en cada
    ``get_queryset`` y ``get_object`` usa ese mismo queryset, así que un detalle o una
    acción respondía 404 con un filtro que no coincidía. Al buscar el registro se leen
    los parámetros vacíos: solo queda el alcance por empresa y sucursal. Los listados y
    las acciones tipo listado (que no llaman ``get_object``) no cambian."""

    def get_object(self):
        django_request = self.request._request
        originales = django_request.GET
        django_request.GET = QueryDict()
        try:
            return super().get_object()
        finally:
            django_request.GET = originales


def _es_relacion_multiple(model, ruta):
    """``True`` si algún tramo de ``ruta`` (``a__b``) es una relación a muchos."""
    for tramo in ruta.split("__"):
        try:
            campo = model._meta.get_field(tramo)
        except FieldDoesNotExist:
            return False
        if campo.one_to_many or campo.many_to_many:
            return True
        if not campo.is_relation:
            return False
        model = campo.related_model
    return False


class OrdenSinRelacionesMultiplesMixin:
    """``?ordering=`` acepta los campos que DRF deriva del serializer, menos las
    relaciones a muchos (las líneas anidadas): ordenar por ellas une las líneas y
    repite el documento una vez por línea (#1528, #1565). Un ``ordering_fields``
    propio del viewset sigue mandando."""

    @property
    def ordering_fields(self):
        model = getattr(getattr(self.get_serializer_class(), "Meta", None), "model", None)
        if model is None:
            return None  # sin modelo: lo que DRF haga por omisión
        campos = OrderingFilter().get_default_valid_fields(
            model._default_manager.none(), self, {"request": getattr(self, "request", None)})
        return [c for c, _ in campos if not _es_relacion_multiple(model, c)]


class FinanzasBaseViewSet(
    OrdenSinRelacionesMultiplesMixin, DetalleSinFiltrosDeListadoMixin, FiltrosIdComo400Mixin, BorradoProtegidoComo409Mixin, ConcurrencyConflictsAs409Mixin, CodigoDeErrorEnEncabezadoMixin, ErroresDeNegocioComo400Mixin, viewsets.ModelViewSet
):
    permission_classes = [IsAuthenticated, PermisoFinanzas]


class FinanzasBaseReadOnlyViewSet(
    OrdenSinRelacionesMultiplesMixin, DetalleSinFiltrosDeListadoMixin, FiltrosIdComo400Mixin, BorradoProtegidoComo409Mixin, ConcurrencyConflictsAs409Mixin, CodigoDeErrorEnEncabezadoMixin, ErroresDeNegocioComo400Mixin, viewsets.ReadOnlyModelViewSet
):
    permission_classes = [IsAuthenticated, PermisoFinanzas]


class FinanzasBaseSimpleViewSet(
    BorradoProtegidoComo409Mixin, ConcurrencyConflictsAs409Mixin, CodigoDeErrorEnEncabezadoMixin, ErroresDeNegocioComo400Mixin, viewsets.ViewSet
):
    permission_classes = [IsAuthenticated, PermisoFinanzas]


def _aplicar_filtros_fecha(qs, params, fecha_campo="fecha"):
    """``?fecha_inicio=``/``?fecha_fin=`` (alias ``fecha_desde``/``fecha_hasta``), ambas
    inclusive y opcionales. Una fecha mal formada o un rango invertido → 400 (EC-1016):
    va antes del retorno para quien no tiene empresa, que también lo recibe."""
    fi = _fecha_param(params, "fecha_inicio", "fecha_desde", None)
    ff = _fecha_param(params, "fecha_fin", "fecha_hasta", None)
    _exigir_rango(fi, ff)
    if fi:
        qs = qs.filter(**{f"{fecha_campo}__gte": fi})
    if ff:
        qs = qs.filter(**{f"{fecha_campo}__lte": ff})
    return qs


def _aplicar_ordering(qs, params, default):
    ordering = (params.get("ordering") or "").strip()
    if not ordering:
        return qs.order_by(*default)
    campos_validos = {f.lstrip("-") for f in default}
    campo = ordering.lstrip("-")
    if campo in campos_validos:
        return qs.order_by(ordering)
    return qs.order_by(*default)


# #1612: los filtros que ``get_queryset`` lee a mano, en el OpenAPI de los cinco catálogos.
@extend_schema_view(list=extend_schema(parameters=[
    OpenApiParameter("nombre", OpenApiTypes.STR, description=(
        "Contiene, sin distinguir mayúsculas, en el nombre o la razón social. Vacío no filtra.")),
    OpenApiParameter("activo", OpenApiTypes.BOOL, description=(
        "Sin él (o vacío), solo activos; `false` trae solo las bajas. `true`/`false` (también `1`/`0`); "
        "otro valor → 400.")),
]))
class ClienteViewSetContabilidad(ListadoPaginableMixin, FinanzasBaseViewSet):
    codigo_lectura_seccion = "R-CONTABILIDAD-CLIENTES"  # EC-746
    queryset = Cliente.objects.filter(activo=True)
    serializer_class = ClienteSerializer
    http_method_names = ['get']

    def get_queryset(self):
        user = self.request.user
        # ``vendedores`` (M2M del serializer) en una sola consulta, no una por cliente.
        qs = Cliente.objects.prefetch_related("vendedores")
        qs = _aplicar_scope_empresa(qs, user, lookup="empresa")
        qp = self.request.query_params
        nombre = (qp.get("nombre") or "").strip()
        if nombre:
            qs = qs.filter(Q(nombre__icontains=nombre) | Q(razon_social__icontains=nombre))
        # Sin ``activo``, solo activos (como antes); ``?activo=false`` trae las bajas (#799).
        activo = _bool_opcional(qp, "activo")
        qs = qs.filter(activo=True if activo is None else activo)
        # #1612: sin ``order_by`` el orden lo decidía Postgres y podía cambiar entre
        # peticiones (y entre páginas). Por nombre, con desempate por id.
        return _aplicar_ordering(qs, qp, ["nombre", "id"])


ClienteViewSet = ClienteViewSetContabilidad


#: Lo que se puede editar de una CxC y queda en su ``AuditoriaEvento`` (Fase 1 CxC, 1.1).
#: ``cliente`` y ``total`` no cambian (``CuentaPorCobrarSerializer.validate``).
CXC_CAMPOS_AUDITADOS = ("fecha_vencimiento", "referencia", "observaciones")


def sincronizar_vencimiento_cxc(factura, request):
    """El vencimiento de la factura pasa a su CxC (Fase 1 CxC, 1.1): al emitirla la CxC ya
    nace con el de la factura; después, un PATCH de la factura dejaba a las dos con fechas
    distintas, y la mora y el tablero leen la de la CxC. Con la fila bloqueada y auditado.
    Una CxC cancelada no cambia."""
    cxc = (
        CuentaPorCobrar.objects.select_for_update(of=("self",))
        .filter(factura_id=factura.pk)
        .exclude(estatus=CuentaPorCobrar.EstatusCxC.CANCELADA)
        .first()
    )
    if cxc is None or cxc.fecha_vencimiento == factura.fecha_vencimiento:
        return
    antes = cxc.fecha_vencimiento
    cxc.fecha_vencimiento = factura.fecha_vencimiento
    cxc.save(update_fields=["fecha_vencimiento", "updated_at"])
    canc.auditar_cambio(
        cxc, request, {"fecha_vencimiento": antes},
        {"fecha_vencimiento": cxc.fecha_vencimiento, "origen": f"factura {factura.folio or factura.pk}"},
    )


@extend_schema_view(list=extend_schema(parameters=[
    *_params_fecha("fecha_emision"),
    _param_filtro_id("cliente", "Cliente de la cuenta."),
    OpenApiParameter("vendedor", OpenApiTypes.INT, description=(
        "Usuario vendedor que muestra el listado (EC-1016). No entero → 400.")),
    _param_estatus(CuentaPorCobrar),
    _param_bool("saldo_pendiente", "`true`: con saldo mayor a 0 y no canceladas."),
    _param_bool("vencidas", "`true`: vencidas (fecha de vencimiento pasada) con saldo, no canceladas."),
    _param_bool("cobrable", "`true`: las que se pueden cobrar (selector de cobros)."),
    _param_folio("Contiene, en el folio de la factura."),
    _param_filtro_id("moneda", "Moneda de la factura."),
    _param_filtro_id("factura", "Factura de la cuenta."),
    _param_filtro_id("sucursal", "Sucursal de la factura (#1622)."),
]))
class CuentaPorCobrarViewSet(ListadoPaginableMixin, FinanzasBaseViewSet):
    filtros_id = ("cliente", "moneda", "factura", "sucursal")
    codigo_lectura_seccion = "R-CONTABILIDAD-CXC"  # EC-746
    serializer_class = CuentaPorCobrarSerializer
    # Sin POST: una CxC nace de la factura (``uq_cxc_factura``). El alta manual daba
    # 500 -- el serializer no recibe ``factura`` y la columna es NOT NULL-- y de
    # funcionar habría creado saldos que ninguna póliza respalda.
    http_method_names = ['get', 'put', 'patch']

    def get_serializer_class(self):
        if self.action == 'retrieve':
            return CuentaPorCobrarDetalleSerializer
        if self.action == 'list':
            return CuentaPorCobrarListSerializer
        return CuentaPorCobrarSerializer

    @transaction.atomic
    def perform_update(self, serializer):
        """Fase 1 CxC (1.1, C-09): cada cambio de vencimiento, referencia u observaciones
        deja un ``AuditoriaEvento`` con el valor de antes y el de después. El de antes se lee
        con la fila bloqueada: un cobro o una nota que la mueven a la vez esperan."""
        antes = (
            CuentaPorCobrar.objects.select_for_update(of=("self",))
            .values(*CXC_CAMPOS_AUDITADOS).get(pk=serializer.instance.pk)
        )
        cxc = serializer.save()
        cambios = [campo for campo in CXC_CAMPOS_AUDITADOS if antes[campo] != getattr(cxc, campo)]
        if cambios:
            canc.auditar_cambio(
                cxc, self.request,
                {campo: antes[campo] for campo in cambios},
                {campo: getattr(cxc, campo) for campo in cambios},
            )

    def get_queryset(self):
        user = self.request.user
        empresa = getattr(user, 'empresa', None)
        qp = self.request.query_params
        # EC-1016: solo en el listado y validado antes de mirar la empresa.
        vendedor_id = entero_estricto(qp.get('vendedor'), 'vendedor') if self.action == 'list' else None
        cliente_id = _cliente_param(qp)

        qs = (
            CuentaPorCobrar.objects.select_related(
                'cliente',
                'factura',
                'factura__moneda',
                'factura__sucursal',
            )
        )
        # EC-1107: ``factura_metodo_pago`` (columna del pedido por JOIN, sin traer la fila).
        qs = qs.annotate(factura_metodo_pago=metodo_pago_de_la_factura_en_consulta("factura__"))
        qs = _aplicar_filtros_fecha(qs, qp, fecha_campo="fecha_emision")
        if empresa is None:
            return CuentaPorCobrar.objects.none()
        if self.action == 'retrieve':
            # EC-971: ``cancelado_por_nombre`` de la factura anidada.
            # EC-1025: la factura anidada (``FacturaSerializer``) lee su pedido
            # (``correo_facturas``) y cada renglón su producto o servicio y su
            # talla: en bloque, como el detalle de ``facturas/`` (EC-904). Antes
            # cada renglón costaba ~3 consultas.
            # ``factura__cliente``: ``cliente_nombre`` de la factura anidada; el listado no
            # lo lee (EC-1025).
            qs = qs.select_related('factura__cancelado_por', 'factura__pedido', 'factura__cliente').prefetch_related(
                Prefetch(
                    'factura__factura_detalles',
                    queryset=FacturaDetalle.objects.select_related(
                        'producto', 'pedido_servicio_extra', 'pedido_detalle_talla__talla',
                    ),
                )
            )
        if self.action == 'list':
            # EC-1014: vendedor con la regla de ``facturas/``; el cliente es el de la
            # factura porque ``CxC.cliente`` se puede editar.
            qs = anotar_vendedor(qs, prefijo='factura__')
        # Sin ``distinct()``: alcance y filtros solo siguen FK directas (no duplican filas)
        # y con las columnas del vendedor duplicaba el tiempo del listado (EC-1014).
        qs = qs.filter(CuentaPorCobrar.q_de_la_empresa(empresa))
        qs = por_sucursal(qs, user, 'factura__sucursal')
        if vendedor_id is not None:
            # Con factura de otra empresa el listado deja ``vendedor`` en null: sin este
            # candado, el filtro devolvería la fila y revelaría al vendedor.
            qs = filtrar_por_vendedor(qs.filter(factura__empresa=empresa), vendedor_id, prefijo='factura__')

        estatus = _estatus_param(qp, CuentaPorCobrar)
        saldo_pendiente = qp.get('saldo_pendiente')
        vencidas = qp.get('vencidas')
        folio = (qp.get('folio') or "").strip()
        moneda = self.id_filtro("moneda")
        factura_id = self.id_filtro("factura")
        sucursal = self.id_filtro("sucursal")

        if cliente_id is not None:
            qs = qs.filter(cliente_id=cliente_id)
        if sucursal is not None:  # #1622: la de la factura, la que exige el cobro (EC-874)
            qs = qs.filter(factura__sucursal_id=sucursal)
        if estatus:
            qs = qs.filter(estatus__in=estatus)
        if _bool_param(saldo_pendiente, "saldo_pendiente"):
            qs = qs.filter(saldo__gt=0).exclude(estatus=CuentaPorCobrar.EstatusCxC.CANCELADA)
        if _bool_param(vencidas, "vencidas"):
            qs = qs.filter(
                fecha_vencimiento__isnull=False,
                fecha_vencimiento__lt=timezone.localdate(),
                saldo__gt=0,
            ).exclude(estatus=CuentaPorCobrar.EstatusCxC.CANCELADA)
        if folio:
            qs = qs.filter(factura__folio__icontains=folio)
        if moneda is not None:
            qs = qs.filter(factura__moneda_id=moneda)
        if factura_id is not None:
            qs = qs.filter(factura_id=factura_id)
        if _bool_param(qp.get('cobrable'), "cobrable"):  # lazzar-erp#353: para el selector de cobros
            qs = qs.filter(CuentaPorCobrar.q_cobrable())
        qs = _aplicar_ordering(qs, qp, ["-fecha_emision", "-id"])
        return qs


_PARAM_ACTIVO_FACTURAS = _param_bool_opcional("activo", (
    "#1664: sin él, solo las vigentes (las eliminadas ya no llegan al listado); `false`, solo las "
    "eliminadas; `true`, solo las vigentes. El detalle no se acota."))


@extend_schema_view(
    list=extend_schema(parameters=[_PARAM_ACTIVO_FACTURAS]),
    # #1824: ``POST /facturas/`` responde 405 (el alta va por ``onboarding/``, ``desde-pedido/`` o
    # ``registrar-pendiente-cobro/``); el schema ya no lo anuncia.
    create=extend_schema(exclude=True),
)
class FacturaViewSet(ListadoPaginableMixin, AltaIdempotenteMixin, FinanzasBaseViewSet):
    filtros_id = ("cliente", "moneda", "pedido")
    # Hotfix go-live (sección 3): ``Idempotency-Key`` opcional en el alta, como cobros y
    # pagos (EC-1031). Una parcialidad repetida por doble clic o por reintento tras un
    # timeout ya no crea otra factura con otro folio: la misma clave responde la original.
    # #1822: también ``registrar-pendiente-cobro/`` y ``desde-pedido/``, cada una con su propia
    # clave; ``onboarding/`` conserva la de siempre (como ``wms.pickings``, #1850).
    _IDEMPOTENCIA_POR_ACCION = {
        "registrar_pendiente_cobro": "finanzas.facturas.registrar-pendiente-cobro",
        "desde_pedido": "finanzas.facturas.desde-pedido",
    }
    idempotencia_documento = "factura"
    idempotencia_femenino = True
    # EC-746. Incluye ``desglose``, que trae la cobranza (CxC) y las notas de crédito
    # de la factura: son su seguimiento, no la sección de CxC.
    codigo_lectura_seccion = "R-CONTABILIDAD-FACTURACION"
    # El asiento contable (cuentas contables) es de Contabilidad: sólo con el módulo,
    # pendiente de decisión. Quitarla de aquí la abre a la sección.
    acciones_solo_modulo = {"previsualizar_poliza"}
    serializer_class = FacturaSerializer
    http_method_names = ['delete', 'get', 'post', 'put', 'patch']

    def _es_listado(self):
        """``GET /facturas/`` y ``GET /facturas/onboarding/`` sin ``?pedido=``:
        los dos devuelven la tabla de facturas."""
        if self.action == 'list':
            return True
        request = getattr(self, 'request', None)
        return (
            self.action == 'onboarding'
            and request is not None
            and request.method == 'GET'
            and 'pedido' not in request.query_params
        )

    @property
    def idempotencia_endpoint(self):
        return self._IDEMPOTENCIA_POR_ACCION.get(self.action, "finanzas.facturas")

    def visibles_para_repetir(self):
        """El alcance de ``GET {id}/`` (empresa y sucursal), sin los filtros del listado."""
        user = self.request.user
        return por_sucursal(_aplicar_scope_empresa(Factura.objects.all(), user, lookup="empresa"), user, "sucursal")

    def objeto_id_de_respuesta(self, response):
        if self.action == "registrar_pendiente_cobro":  # #1822: ``{factura, cuenta_por_cobrar, poliza}``
            return response.data["factura"]["id"]
        return super().objeto_id_de_respuesta(response)

    def respuesta_repetida(self, instancia):
        # #1822: la repetición responde con la forma de cada alta y el estado actual.
        if self.action == "registrar_pendiente_cobro":
            return self._respuesta_pendiente_cobro(
                instancia,
                CuentaPorCobrar.objects.filter(factura=instancia).first(),
                Poliza.objects.filter(
                    empresa_id=instancia.empresa_id, origen_tipo="Factura", origen_id=instancia.pk,
                    poliza_reversa_de__isnull=True,
                ).first(),
            )
        if self.action == "desde_pedido":
            return FacturaSerializer(instancia).data
        return super().respuesta_repetida(instancia)

    @staticmethod
    def _respuesta_pendiente_cobro(factura, cxc, poliza):
        return {
            'factura': FacturaSerializer(factura).data,
            'cuenta_por_cobrar': cxc and {
                'id': cxc.pk,
                'estatus': cxc.estatus,
                'saldo': str(cxc.saldo),
                'referencia': cxc.referencia,
                'fecha_vencimiento': cxc.fecha_vencimiento,
            },
            'poliza': poliza and {
                'id': poliza.pk,
                'folio': poliza.folio,
                'tipo': poliza.tipo,
                'estatus': poliza.estatus,
                'detalles': poliza.poliza_detalles.count(),
            },
        }

    def get_serializer_class(self):
        if self._es_listado():
            return FacturaListSerializer
        if self.action == 'retrieve':
            return FacturaRetrieveSerializer
        return super().get_serializer_class()

    def get_queryset(self):
        user = self.request.user
        qs = (
            Factura.objects
            .select_related('pedido', 'cliente', 'moneda')
        )
        if self.action == 'retrieve':
            # EC-904: catálogos SAT del receptor y renglones con su producto, servicio
            # y talla en bloque. Antes cada renglón costaba ~3 consultas.
            qs = qs.select_related(
                'cliente__sat_regimen_fiscal', 'cliente__sat_uso_cfdi', 'pedido__cliente_regimen_fiscal',
                'cancelado_por',  # EC-971: ``cancelado_por_nombre``
            ).prefetch_related(
                Prefetch(
                    'factura_detalles',
                    queryset=FacturaDetalle.objects.select_related(
                        'producto', 'pedido_servicio_extra', 'pedido_detalle_talla__talla',
                    ),
                )
            )
        if self.action == 'desglose':
            # EC-1025: emisor (empresa, sucursal) y catálogos SAT del receptor
            # (``datos_fiscales``) en la misma consulta; antes, uno por uno.
            qs = qs.select_related(
                'empresa', 'sucursal',
                'cliente__sat_regimen_fiscal', 'cliente__sat_uso_cfdi', 'pedido__cliente_regimen_fiscal',
            )
        if self._es_listado():
            # Piezas y precio por subconsulta, no uniendo renglones: el filtro
            # ``saldo_pendiente`` ya une con CxC y multiplicaría las sumas.
            renglones = (
                # Solo piezas: los servicios extras no son prendas (#744).
                FacturaDetalle.objects.filter(factura=OuterRef('pk'), producto__isnull=False)
                .order_by()
                .values('factura')
            )
            decimal = DecimalField(max_digits=18, decimal_places=2)

            def _por_factura(agregado):
                return Subquery(
                    renglones.annotate(valor=agregado).values('valor')[:1],
                    output_field=decimal,
                )

            qs = anotar_vendedor(qs).annotate(
                cantidad_piezas=_por_factura(Sum('cantidad')),
                precio_minimo=_por_factura(Min('precio_unitario')),
                precio_maximo=_por_factura(Max('precio_unitario')),
            )
        qs = por_sucursal(_aplicar_scope_empresa(qs, user, lookup="empresa"), user, "sucursal")
        qp = self.request.query_params
        if self._es_listado():
            # #1664: las eliminadas (Borrador dado de baja) ya no llegan al listado, que el
            # frontend descartaba; ``?activo=false`` las trae, como clientes (#799).
            activo = _bool_opcional(qp, "activo")
            qs = qs.filter(activo=True if activo is None else activo)
        vendedor_id = entero_estricto(qp.get('vendedor'), 'vendedor') if self._es_listado() else None
        if vendedor_id is not None:  # EC-1016
            qs = filtrar_por_vendedor(qs, vendedor_id)
        cliente_id = _cliente_param(qp)
        estatus = _estatus_param(qp, Factura)
        folio = (qp.get('folio') or '').strip()
        moneda = self.id_filtro("moneda")
        pedido = self.id_filtro("pedido")
        saldo_pendiente = qp.get('saldo_pendiente')
        if cliente_id is not None:
            qs = qs.filter(cliente_id=cliente_id)
        if estatus:
            qs = qs.filter(estatus__in=estatus)
        if folio:
            qs = qs.filter(folio__icontains=folio)
        if moneda is not None:
            qs = qs.filter(moneda_id=moneda)
        if pedido is not None:
            qs = qs.filter(pedido_id=pedido)
        if _bool_param(saldo_pendiente, "saldo_pendiente"):
            # Una CxC cancelada conserva su saldo: no es pendiente (#734, como en CxC #591).
            vivas = [e for e in CuentaPorCobrar.EstatusCxC.values if e != CuentaPorCobrar.EstatusCxC.CANCELADA]
            # ``Exists`` en vez de JOIN + ``distinct()`` (EC-1025): mismas facturas, sin
            # que Postgres deduplique cada fila con todas sus columnas y anotaciones.
            qs = qs.filter(Exists(CuentaPorCobrar.objects.filter(
                factura_id=OuterRef('pk'), saldo__gt=0, estatus__in=vivas,
            )))
        qs = _aplicar_filtros_fecha(qs, qp, fecha_campo="fecha_emision")
        qs = _aplicar_ordering(qs, qp, ["-fecha_emision", "-id"])
        return qs

    def create(self, request, *args, **kwargs):
        # El alta va por ``onboarding/``, ``desde-pedido/`` o
        # ``registrar-pendiente-cobro/``; el POST genérico nunca funcionó (500).
        raise MethodNotAllowed(
            'POST', detail='Usa POST /facturas/onboarding/, /facturas/desde-pedido/ o /facturas/registrar-pendiente-cobro/.'
        )

    def update(self, request, *args, **kwargs):
        if not kwargs.get('partial', False):
            raise MethodNotAllowed('PUT', detail='Usa PATCH /facturas/{id}/.')
        return super().update(request, *args, **kwargs)

    @transaction.atomic
    def perform_update(self, serializer):
        vencimiento_antes = serializer.instance.fecha_vencimiento
        factura = serializer.save()
        # Fase 1 CxC (1.1): el vencimiento que se edita en la factura pasa a su CxC.
        if "fecha_vencimiento" in serializer.validated_data and factura.fecha_vencimiento != vencimiento_antes:
            sincronizar_vencimiento_cxc(factura, self.request)

    def perform_destroy(self, instance):
        # Una Emitida ya tiene CxC y póliza: borrarla las dejaba vivas (#339).
        if instance.estatus != Factura.FacturaStatus.BORRADOR:
            raise ValidationError({
                'estatus': f'Solo se puede eliminar una factura en Borrador (esta está {instance.estatus}).'
            })
        # Un Borrador timbrado ya tiene CFDI: borrarlo lo dejaría vigente y sin factura.
        if instance.cfdi_uuid:
            raise ValidationError({
                'estatus': 'La factura ya tiene CFDI: cancélala en vez de eliminarla.'
            })
        # Con el timbre en vuelo el CFDI puede existir: eliminada, ya no se podría
        # cancelar ante el SAT (EC-760). Primero se concilia.
        if instance.cfdi_pendiente:
            raise ValidationError({'cfdi': PENDIENTE_CFDI})
        # Como al cancelarlo: un Borrador regresa lo que su alta volvió a descontar (#858).
        with transaction.atomic():
            instance.soft_delete()
            FacturaInventarioService.reintegrar(instance, self.request.user, solo_redescontado=True)
            canc.auditar_baja(instance, self.request)

    def _get_default_sucursal(self, user, empresa):
        sucursal = getattr(user, "sucursal_default", None)
        if sucursal and getattr(sucursal, "empresa_id", None) == getattr(empresa, "pk", None):
            return sucursal
        # Nunca una sucursal que el usuario no vería después (#753).
        return por_sucursal(Sucursal.objects.filter(empresa=empresa, activo=True), user, "pk").order_by("pk").first()  # #1050: la más antigua

    @extend_schema(parameters=[PARAMETRO_IDEMPOTENCY_KEY])  # #1822
    @action(detail=False, methods=['post'], url_path='registrar-pendiente-cobro')
    def registrar_pendiente_cobro(self, request):
        # #1822: un reintento tras un timeout sin ``pedido`` ni ``folio`` creaba otra factura con
        # su CxC y su póliza; con la misma clave responde la original.
        return self.alta_idempotente(request, lambda: self._registrar_pendiente_cobro(request))

    def _registrar_pendiente_cobro(self, request):
        serializer = FacturaPendienteCobroInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        user = request.user
        # Siempre la empresa activa, nunca la del body (#1054).
        empresa = getattr(user, 'empresa', None)
        if empresa is None:
            raise ValidationError({'empresa': 'El usuario no tiene empresa asignada.'})

        sucursal = self._get_default_sucursal(user, empresa)
        if sucursal is None:
            raise ValidationError({'sucursal': 'No hay una sucursal disponible para registrar la factura.'})

        cliente_qs = Cliente.objects.filter(pk=data['cliente'], activo=True)
        cliente_qs = cliente_qs.filter(empresa=empresa)
        cliente = cliente_qs.first()
        if cliente is None:
            raise ValidationError({'cliente': 'Cliente no encontrado o sin acceso.'})

        moneda = Moneda.objects.filter(
            pk=data['moneda'],
            activo=True,
        ).filter(
            Q(empresa__isnull=True) | Q(empresa=empresa)
        ).first()
        if moneda is None:
            raise ValidationError({'moneda': 'Moneda no encontrada o sin acceso.'})
        # Nace Emitida, con CxC y póliza en pesos: fuera de MXN el tipo de cambio va desde el alta (#668).
        tipo_cambio = None
        if (moneda.codigo_iso or '').upper() != 'MXN':
            tipo_cambio = data.get('tipo_cambio')
            if tipo_cambio is None and (moneda.codigo_iso or '').upper() == 'USD':
                from finanzas.services.banxico import tipo_cambio_oficial  # EC-585

                tipo_cambio = tipo_cambio_oficial(timezone.localdate())
            if tipo_cambio is None:
                raise ValidationError({'tipo_cambio': f'La factura está en {moneda.codigo_iso}: indica su tipo de cambio.'})

        pedido = None
        pedido_id = data.get('pedido')
        if pedido_id:
            pedido_qs = Pedido.objects.filter(pk=pedido_id)
            pedido_qs = pedido_qs.filter(empresa=empresa)
            pedido = pedido_qs.first()
            if pedido is None:
                raise ValidationError({'pedido': 'Pedido no encontrado o sin acceso.'})
            if pedido.cliente_id != cliente.pk:
                raise ValidationError({'pedido': 'El pedido no corresponde al cliente indicado.'})
            if pedido.moneda_id != moneda.pk:
                raise ValidationError({'pedido': 'El pedido no corresponde a la moneda indicada.'})

        folio = (data.get('folio') or '').strip()

        with transaction.atomic():
            if pedido is not None:
                pedido_qs_for_update = Pedido.objects.select_for_update().filter(pk=pedido.pk)
                pedido_qs_for_update = pedido_qs_for_update.filter(empresa=empresa)
                pedido = pedido_qs_for_update.first()
                if pedido is None:
                    raise ValidationError({'pedido': 'Pedido no encontrado o sin acceso.'})
                # Un pedido cancelado no se factura, como en ``desde-pedido/`` (EC-1115).
                FacturaService._exigir_pedido_vigente(pedido)
                ya_facturado = (
                    Factura.objects.filter(pedido=pedido, activo=True)
                    .exclude(estatus=Factura.FacturaStatus.CANCELADA)
                    .exists()
                )
                if ya_facturado:
                    raise ValidationError({
                        'pedido': 'El pedido ya tiene una factura activa; no puede facturarse más de una vez.'
                    })

            # Sin vencimiento explícito, vence según el plazo de crédito del cliente.
            fecha_vencimiento = data.get('fecha_vencimiento')
            if fecha_vencimiento is None and cliente.dias_credito:
                fecha_vencimiento = timezone.localdate() + timedelta(days=cliente.dias_credito)

            # EC-1115: el folio se consume dentro de esta transacción, ya validado el pedido (como
            # ``_crear_factura``): si algo falla después, el consecutivo se revierte con el alta y la
            # serie queda bloqueada hasta el final. Sin serie activa (o con su rango agotado), el 400
            # de las otras altas de factura en vez del 500.
            serie_folio = None
            if folio:
                # #1904: el folio capturado se revisa dentro de la transacción, con el candado de folios
                # de factura de la empresa (el que toma ``generate_factura_folio``) tomado después del
                # pedido, en el orden de ``_crear_factura``. Antes se revisaba fuera y sin candado: dos
                # altas simultáneas con el mismo folio pasaban las dos.
                tomar_candado_folios_factura(empresa)
                if folio_factura_ocupado(empresa, folio):
                    raise ValidationError({'folio': 'Ya existe una factura activa con ese folio.'})
            else:
                try:
                    folio = generate_factura_folio(empresa, sucursal)
                except DjangoValidationError as exc:
                    raise ErrorDeNegocio({'serie_folio': exc.messages})
                # La serie guardada es la de la que salió el folio (#341), ya bloqueada por el
                # consumo; un folio capturado a mano no sale de ninguna serie.
                serie_folio = SerieFolio.resolve(empresa, sucursal, TIPOS_DOCUMENTO_FACTURA)
            factura = Factura.objects.create(
                empresa=empresa,
                sucursal=sucursal,
                cliente=cliente,
                pedido=pedido,
                moneda=moneda,
                tipo_cambio=tipo_cambio,
                serie_folio=serie_folio,
                folio=folio,
                fecha_vencimiento=fecha_vencimiento,
                subtotal=data['subtotal'],
                descuento=data['descuento'],
                impuestos=data['impuestos'],
                total=data['total'],
                estatus=Factura.FacturaStatus.EMITIDA,
                observaciones=data.get('observaciones') or None,
            )
            cxc = CuentaPorCobrar.objects.create(
                empresa=empresa,
                cliente=cliente,
                factura=factura,
                fecha_vencimiento=fecha_vencimiento,
                total=data['total'],
                saldo=data['total'],
                estatus=CuentaPorCobrar.EstatusCxC.PENDIENTE,
                referencia=(data.get('referencia') or folio or None),
                observaciones=data.get('observaciones') or None,
            )
            poliza = FacturaPolizaService.generar(factura, user)

        return Response(self._respuesta_pendiente_cobro(factura, cxc, poliza), status=status.HTTP_201_CREATED)

    def _acotar_onboarding_a_empresa(self, empresa, validated_data):
        pedido_recibido = validated_data.get('pedido')
        if pedido_recibido is None:
            raise ValidationError({'pedido': 'El pedido es obligatorio.'})

        pedido = (
            Pedido.objects.select_for_update()
            .filter(pk=pedido_recibido.pk, empresa=empresa)
            .first()
        )
        if pedido is None:
            raise NotFound('El pedido no existe o no pertenece a tu empresa.')

        # Las piezas pendientes, las líneas vacías y la doble facturación las
        # valida ``FacturaService``; aquí solo se acota a la empresa y al pedido.
        detalles = validated_data.get('factura_detalles') or []
        ids_talla = {fila['pedido_detalle_talla'].pk for fila in detalles}
        ids_propios = set(
            PedidoDetalleTalla.objects.filter(
                pk__in=ids_talla,
                pedido_detalle__pedido=pedido,
            ).values_list('pk', flat=True)
        )
        ajenos = sorted(ids_talla - ids_propios)
        if ajenos:
            raise ValidationError({
                'factura_detalles': f'Líneas que no pertenecen al pedido indicado: {ajenos}.'
            })

        serie_folio = validated_data.get('serie_folio')
        if serie_folio is not None and serie_folio.empresa_id != empresa.pk:
            raise ValidationError({
                'serie_folio': 'Serie de folio no encontrada o sin acceso.'
            })

        validated_data['pedido'] = pedido
        return pedido

    @extend_schema(methods=["POST"], parameters=[PARAMETRO_IDEMPOTENCY_KEY])
    @action(detail=False, methods=['get', 'post'], url_path='onboarding', url_name='onboarding')
    def onboarding(self, request):
        if request.method == 'GET':
            # Con ``?pedido=``: las piezas por talla de ese pedido para armar la
            # siguiente parcialidad. Sin él, el listado de facturas de siempre.
            if 'pedido' in request.query_params:
                return self._onboarding_piezas(request)
            queryset = self.filter_queryset(self.get_queryset())
            serializer = self.get_serializer(queryset, many=True)
            return Response(serializer.data)
        elif request.method == 'POST':
            return self.alta_idempotente(request, lambda: self._alta_por_piezas(request))

    def _alta_por_piezas(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        empresa = getattr(request.user, 'empresa', None)
        if empresa is None:
            raise ValidationError({'empresa': 'El usuario no tiene empresa asignada.'})

        sucursal = self._get_default_sucursal(request.user, empresa)
        if sucursal is None:
            raise ValidationError({'sucursal': 'No hay una sucursal disponible para registrar la factura.'})

        with transaction.atomic():
            self._acotar_onboarding_a_empresa(empresa, serializer.validated_data)
            factura = FacturaService.store_factura(
                request.user, serializer.validated_data, sucursal
            )

        serializer = self.get_serializer(factura)
        return Response(serializer.data)

    @extend_schema(parameters=[PARAMETRO_IDEMPOTENCY_KEY])  # #1822
    @action(detail=False, methods=['post'], url_path='desde-pedido', url_name='desde-pedido')
    def desde_pedido(self, request):
        # #1822: el reintento respondía 400 ("no tiene piezas pendientes") en vez de la factura creada.
        return self.alta_idempotente(request, lambda: self._desde_pedido(request))

    def _desde_pedido(self, request):
        input_serializer = FacturaDesdePedidoInputSerializer(data=request.data)
        input_serializer.is_valid(raise_exception=True)
        pedido_id = input_serializer.validated_data['pedido']

        user = request.user
        empresa = getattr(user, 'empresa', None)

        if empresa is None:
            raise ValidationError({'empresa': 'El usuario no tiene empresa asignada.'})

        sucursal = self._get_default_sucursal(user, empresa)
        if sucursal is None:
            raise ValidationError({'sucursal': 'No hay una sucursal disponible para registrar la factura.'})

        with transaction.atomic():
            pedido = (
                Pedido.objects.select_for_update()
                .filter(pk=pedido_id, empresa=empresa)
                .first()
            )
            if pedido is None:
                raise NotFound('El pedido no existe o no pertenece a tu empresa.')

            factura = FacturaService.facturar_pendiente(pedido, empresa, sucursal, usuario=user)

        return Response(
            FacturaSerializer(factura).data,
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(request=CancelacionFacturaInputSerializer, responses=FacturaSerializer)  # #1399
    @action(detail=True, methods=['post'], url_path='cancelar', url_name='cancelar')
    def cancelar(self, request, pk=None):
        """Cancela la factura y su CxC y crea la contrapóliza del día. Los cobros aplicados no se tocan."""
        # Mueve contabilidad e inventario: exige el permiso, no solo estar autenticado (#515).
        factura = self.get_object()  # otra empresa -> 404 antes que 403
        if not request.user.tiene_permiso(PERMISO_CANCELAR_FACTURA):
            raise PermissionDenied('No tienes permiso para cancelar facturas.')
        motivo = canc.motivo_requerido(request)

        def registrar_rastro(bloqueada, antes, contrapoliza):
            # Dentro de la transacción de la cancelación en el ERP y con la fila bloqueada: el
            # rastro queda junto con ella (#1356) y ``antes`` es el estatus real, no el de
            # ``get_object()``. Un reintento ante el SAT de una ya cancelada no llega aquí.
            canc.registrar_cancelacion(bloqueada, request, motivo, antes, {
                'contrapoliza_id': contrapoliza.pk if contrapoliza else None,
                'motivo_sat': bloqueada.cfdi_cancelacion_motivo,
            })
            factura.motivo_cancelacion = bloqueada.motivo_cancelacion
            factura.fecha_cancelacion = bloqueada.fecha_cancelacion
            factura.cancelado_por = bloqueada.cancelado_por

        def auditar_cancelacion_cfdi(cancelada):
            # #567: ya Cancelada en el ERP, el CFDI se canceló ahora ante el SAT. No reescribe el
            # rastro de la cancelación en el ERP; deja quién, cuándo y por qué, como ``cancelar-rep/``.
            canc.auditar_evento(cancelada, request, 'CANCELAR_CFDI', {
                'cfdi_uuid': cancelada.cfdi_uuid,
                'motivo_sat': cancelada.cfdi_cancelacion_motivo, 'motivo': motivo,
            })

        # ``motivo`` es la nota interna; ``motivo_sat`` (02/03) el que va al SAT (EC-806). Sin
        # ``atomic`` aquí: Facturama se llama fuera de toda transacción y la reserva, el motivo
        # fijado y ``cfdi_cancelado`` se guardan aunque la parte del ERP falle (EC-972).
        contrapoliza = FacturaCancelacionService.cancelar(
            factura, request.user, motivo[:200], motivo_sat=request.data.get('motivo_sat'),
            al_cancelar=registrar_rastro, al_cancelar_cfdi=auditar_cancelacion_cfdi,
        )
        data = dict(FacturaSerializer(factura).data)
        data['contrapoliza_id'] = contrapoliza.pk if contrapoliza else None
        return Response(data)

    @action(detail=True, methods=['post'], url_path='emitir', url_name='emitir')
    def emitir(self, request, pk=None):
        """Borrador -> Emitida: crea la CxC (saldo = total) y la póliza. Es una acción del usuario, no del alta."""
        factura = self.get_object()  # otra empresa -> 404 antes que 403
        if not request.user.tiene_permiso(PERMISO_CANCELAR_FACTURA):
            raise PermissionDenied('No tienes permiso para emitir facturas.')
        cxc, poliza = FacturaEmisionService.emitir(factura, request.user)
        return Response({
            'factura': FacturaSerializer(factura).data,
            'cuenta_por_cobrar': {
                'id': cxc.pk,
                'estatus': cxc.estatus,
                'saldo': str(cxc.saldo),
                'referencia': cxc.referencia,
                'fecha_vencimiento': cxc.fecha_vencimiento,
            },
            'poliza': poliza and {
                'id': poliza.pk,
                'folio': poliza.folio,
                'tipo': poliza.tipo,
                'estatus': poliza.estatus,
            },
        })

    @action(detail=True, methods=['post'], url_path='timbrar', url_name='timbrar')
    def timbrar(self, request, pk=None):
        """Timbra el CFDI de la factura con Facturama. No cambia su estatus, CxC ni póliza."""
        factura = self.get_object()  # otra empresa -> 404 antes que 403
        if not request.user.tiene_permiso(PERMISO_CANCELAR_FACTURA):
            raise PermissionDenied('No tienes permiso para timbrar facturas.')
        FacturaTimbradoService.timbrar(factura)
        return Response(FacturaSerializer(factura).data)

    @action(detail=True, methods=['post'], url_path='conciliar-cfdi', url_name='conciliar-cfdi')
    def conciliar_cfdi(self, request, pk=None):
        """Resuelve un ``cfdi_pendiente`` contra Facturama: trae el timbre o libera la reserva."""
        factura = self.get_object()  # otra empresa -> 404 antes que 403
        if not request.user.tiene_permiso(PERMISO_CANCELAR_FACTURA):
            raise PermissionDenied('No tienes permiso para timbrar facturas.')
        resultado, aviso = FacturaTimbradoService.conciliar_cfdi(factura)
        return Response({'resultado': resultado, 'aviso': aviso, 'factura': FacturaSerializer(factura).data})

    @action(detail=True, methods=['post'], url_path='enviar-cfdi', url_name='enviar-cfdi')
    def enviar_cfdi(self, request, pk=None):
        """Envía por correo el PDF y XML del CFDI. ``email`` opcional: por defecto
        el ``correo_facturas`` de la factura (pedido, luego cliente)."""
        factura = self.get_object()  # otra empresa -> 404 antes que 403
        if not request.user.tiene_permiso(PERMISO_CANCELAR_FACTURA):
            raise PermissionDenied('No tienes permiso para enviar facturas.')
        email = (request.data.get('email') or '').strip() or FacturaSerializer(factura).get_correo_facturas(factura)
        enviado_a = FacturaTimbradoService.enviar_cfdi(factura, email)
        return Response({'enviado_a': enviado_a})

    @action(detail=True, methods=['get'], url_path='cfdi', url_name='cfdi')
    def cfdi(self, request, pk=None):
        """XML o PDF del CFDI timbrado (``?formato=xml|pdf``, pdf por defecto), en el
        base64 que entrega Facturama (``Content``/``ContentType``). Mismo formato que
        el passthrough ``/facturama/cfdi/{formato}/issued/{id}/``, pero acotado a
        las facturas de la empresa: otra empresa responde 404."""
        factura = self.get_object()
        formato = (request.query_params.get('formato') or 'pdf').lower()
        if formato not in ('pdf', 'xml'):
            raise ValidationError({'formato': 'Usa pdf o xml.'})
        if not factura.facturama_id:
            raise ValidationError({'cfdi': 'La factura no tiene CFDI timbrado.'})
        try:
            return Response(FacturamaService().get_cfdi_file(formato, 'issued', factura.facturama_id))
        except FacturamaAPIException as exc:
            return Response(
                {'cfdi': f'Facturama no entregó el archivo: {exc.message}'},
                status=status.HTTP_502_BAD_GATEWAY,
            )

    @action(detail=True, methods=['get'], url_path='previsualizar-poliza', url_name='previsualizar-poliza')
    def previsualizar_poliza(self, request, pk=None):
        """Asiento que generaría esta factura, sin guardarlo. Sirve para revisar el
        plan contable aunque la contabilización automática esté apagada."""
        return Response(FacturaPolizaService.previsualizar(self.get_object()))

    @action(detail=True, methods=['get'], url_path='desglose', url_name='desglose')
    def desglose(self, request, pk=None):
        """Factura completa para consulta: conceptos por producto con las piezas
        de cada talla, importes, avance del pedido, parcialidades, cobranza y
        notas de crédito. ``get_object`` aplica el alcance por empresa: la de
        otra empresa responde 404."""
        return Response(FacturaService.desglose(self.get_object()))

    def _onboarding_piezas(self, request):
        """Piezas del pedido por talla (pedidas, facturadas, pendientes) para
        elegir qué se factura en la siguiente parcialidad."""
        input_serializer = FacturaDesdePedidoInputSerializer(data=request.query_params)
        input_serializer.is_valid(raise_exception=True)

        pedido = _aplicar_scope_empresa(
            Pedido.objects.filter(pk=input_serializer.validated_data['pedido']),
            request.user,
        ).first()
        if pedido is None:
            raise NotFound('El pedido no existe o no pertenece a tu empresa.')

        # Por línea del pedido y, dentro, tallas de chica a grande (#1828). Solo la salida:
        # ``piezas_por_facturar`` reparte lo facturado sin talla en su propio orden.
        piezas = ordenar_tallas(
            FacturaService.piezas_por_facturar(pedido),
            talla=lambda p: p['pedido_detalle_talla'].talla,
            grupo=lambda p: p['pedido_detalle_talla'].pedido_detalle_id,
        )
        tallas = []
        for pieza in piezas:
            talla = pieza['pedido_detalle_talla']
            detalle = talla.pedido_detalle
            producto = detalle.producto
            tallas.append({
                'pedido_detalle_talla': talla.pk,
                'pedido_detalle': detalle.pk,
                'producto': getattr(producto, 'pk', None),
                'producto_nombre': producto.nombre if producto else detalle.producto_nombre_externo,
                'talla': talla.talla_id,
                'talla_nombre': talla.talla.nombre,
                # Color del renglón del pedido; ``None`` sin color (p. ej. muestras).
                'color_nombre': detalle.color.nombre if detalle.color_id else None,
                'precio_unitario': str(pieza['precio_unitario']),
                'cantidad_pedida': int(pieza['cantidad_pedida']),
                'cantidad_facturada': int(pieza['cantidad_facturada']),
                'cantidad_pendiente': int(pieza['cantidad_pendiente']),
            })

        servicios = [
            {
                'pedido_servicio_extra': fila['servicio'].pk,
                'nombre': fila['servicio'].nombre,
                'cantidad': fila['servicio'].cantidad,
                'precio_unitario': str(fila['servicio'].monto),
                'importe': str(fila['importe']),
                'sat_prodserv': fila['servicio'].sat_prodserv_id,
                'sat_unidad': fila['servicio'].sat_unidad_id,
                'facturado': fila['facturado'],
                'facturado_en': fila['facturado_en'],
            }
            for fila in FacturaService.servicios_por_facturar(pedido)
        ]

        return Response({
            'pedido': pedido.pk,
            'pedido_folio': pedido.folio,
            'porcentaje_impuesto': str(Decimal(pedido.iva or 0)),
            'servicios_extras': servicios,
            'total_piezas_pedidas': sum(t['cantidad_pedida'] for t in tallas),
            'total_piezas_facturadas': sum(t['cantidad_facturada'] for t in tallas),
            'total_piezas_pendientes': sum(t['cantidad_pendiente'] for t in tallas),
            'tallas': tallas,
        })


@extend_schema_view(list=extend_schema(parameters=[
    _param_contiene("codigo", "el código"),
    _param_contiene("nombre", "el nombre"),
    _param_opcion("tipo", CuentaContable, "Tipo de cuenta."),
    OpenApiParameter("nivel", OpenApiTypes.INT, description="Nivel exacto. Vacío no filtra; no entero → 400."),
    _param_bool_opcional("acepta_movimientos", "`false`: solo las de agrupación."),
    _param_bool_opcional("activo", "`false`: solo las dadas de baja."),
]))
class CuentaContableViewSet(FinanzasBaseViewSet):
    queryset = CuentaContable.objects.all()
    serializer_class = CuentaContableSerializer

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset()
        # El alcance decide QUÉ filas, no CÓMO se filtran: con ``return qs`` en
        # esta rama el superusuario se saltaba también los query params y el
        # ordering, y recibía la lista completa sin filtrar ni ordenar. Misma
        # forma que ``PolizaViewSet``/``BancoViewSet.get_queryset()``.
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return qs.none()
        qs = qs.filter(empresa=empresa)
        qp = self.request.query_params
        codigo = (qp.get("codigo") or "").strip()
        nombre = (qp.get("nombre") or "").strip()
        # #1608: un tipo fuera del catálogo era ``200 []``; #1606: ``?nivel=abc``, un 500.
        tipo = _opcion_param(qp, "tipo", CuentaContable)
        nivel = entero_estricto(qp.get("nivel"), "nivel")
        acepta_movimientos = _bool_opcional(qp, "acepta_movimientos")
        activo = _bool_opcional(qp, "activo")
        if codigo:
            qs = qs.filter(codigo__icontains=codigo)
        if nombre:
            qs = qs.filter(nombre__icontains=nombre)
        if tipo:
            qs = qs.filter(tipo=tipo)
        if nivel is not None:
            qs = qs.filter(nivel=nivel)
        if acepta_movimientos is not None:
            qs = qs.filter(acepta_movimientos=acepta_movimientos)
        if activo is not None:
            qs = qs.filter(activo=activo)
        return _aplicar_ordering(qs, qp, ["codigo", "id"])

    def perform_create(self, serializer):
        user = self.request.user
        empresa = _resolve_empresa(user, serializer.validated_data, required=True)
        cp = serializer.validated_data.get("cuenta_padre")
        _validate_fk_empresa(user, cp, "cuenta_padre", empresa)
        serializer.save(empresa=empresa)

    def perform_update(self, serializer):
        user = self.request.user
        _exigir_de_la_empresa_del_usuario(user, serializer.instance.empresa_id)
        # La cuenta padre, de la empresa de la cuenta, también al editar (#894).
        if "cuenta_padre" in serializer.validated_data:
            _validate_fk_empresa(
                user, serializer.validated_data["cuenta_padre"], "cuenta_padre", serializer.instance.empresa
            )
        serializer.save()

    def perform_destroy(self, instance):
        user = self.request.user
        _exigir_de_la_empresa_del_usuario(user, instance.empresa_id)
        instance.delete()


@extend_schema_view(list=extend_schema(parameters=[
    _param_contiene("codigo", "el código"),
    _param_contiene("nombre", "el nombre"),
    _param_bool_opcional("activo", "`false`: solo los dados de baja."),
]))
class CentroCostoViewSet(FinanzasBaseViewSet):
    queryset = CentroCosto.objects.all()
    serializer_class = CentroCostoSerializer

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset()
        # Igual que en ``CuentaContableViewSet``: el alcance no debe llevarse por
        # delante los query params ni el ordering del superusuario.
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return qs.none()
        qs = qs.filter(empresa=empresa)
        qp = self.request.query_params
        codigo = (qp.get("codigo") or "").strip()
        nombre = (qp.get("nombre") or "").strip()
        activo = _bool_opcional(qp, "activo")
        if codigo:
            qs = qs.filter(codigo__icontains=codigo)
        if nombre:
            qs = qs.filter(nombre__icontains=nombre)
        if activo is not None:
            qs = qs.filter(activo=activo)
        return _aplicar_ordering(qs, qp, ["codigo", "id"])

    def perform_create(self, serializer):
        user = self.request.user
        empresa = _resolve_empresa(user, serializer.validated_data, required=True)
        serializer.save(empresa=empresa)

    def perform_update(self, serializer):
        user = self.request.user
        _exigir_de_la_empresa_del_usuario(user, serializer.instance.empresa_id)
        serializer.save()

    def perform_destroy(self, instance):
        user = self.request.user
        _exigir_de_la_empresa_del_usuario(user, instance.empresa_id)
        # Baja lógica, como en FacturaViewSet y en el resto de los catálogos del
        # proyecto: ``Poliza.centro_costo`` es CASCADE, así que un borrado físico
        # se llevaba las pólizas que lo usan --contabilizadas incluidas-- saltándose
        # el guard de PolizaViewSet.perform_destroy. ``CentroCosto`` no hereda de
        # StatusLifecycleModel, así que no tiene ``soft_delete()``: se asigna aquí.
        instance.activo = False
        instance.save(update_fields=["activo"])


class ConfiguracionContableViewSet(FinanzasBaseViewSet):
    """Concepto contable -> cuenta, por empresa. Es lo que lee el motor de
    pólizas en vez de adivinar "la primera cuenta activa del tipo X"."""

    queryset = ConfiguracionContable.objects.all()
    serializer_class = ConfiguracionContableSerializer

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset().select_related("cuenta_contable", "centro_costo")
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return qs.none()
        qs = qs.filter(empresa=empresa)
        qp = self.request.query_params
        concepto = (qp.get("concepto") or "").strip()
        activo = _bool_opcional(qp, "activo")
        if concepto:
            qs = qs.filter(concepto=concepto)
        if activo is not None:
            qs = qs.filter(activo=activo)
        return _aplicar_ordering(qs, qp, ["concepto", "clave", "id"])

    def perform_create(self, serializer):
        empresa = _resolve_empresa(self.request.user, serializer.validated_data, required=True)
        serializer.save(empresa=empresa)

    def perform_update(self, serializer):
        user = self.request.user
        _exigir_de_la_empresa_del_usuario(user, serializer.instance.empresa_id)
        serializer.save()

    def perform_destroy(self, instance):
        user = self.request.user
        _exigir_de_la_empresa_del_usuario(user, instance.empresa_id)
        # Baja lógica: la constraint única sólo mira las activas, así que una
        # baja libera el concepto y conserva el rastro de con qué cuenta se
        # contabilizó en su momento.
        instance.activo = False
        instance.save(update_fields=["activo", "updated_at"])

    @action(detail=False, methods=["get"], url_path="conceptos")
    def conceptos(self, request):
        """Catálogo de conceptos para armar el formulario."""
        return Response([
            {"clave": valor, "nombre": etiqueta}
            for valor, etiqueta in ConceptoContable.choices
        ])

    @action(detail=False, methods=["get"], url_path="estado")
    def estado(self, request):
        """Qué conceptos ya tienen cuenta y cuáles faltan, más el interruptor."""
        empresa = _resolve_empresa(request.user, required=False)
        if empresa is None:
            raise ValidationError({"empresa": "Superusuario debe indicar empresa."})
        empresa_id = getattr(empresa, "pk", empresa)

        configurados = {
            fila.concepto: fila
            for fila in ConfiguracionContable.objects.filter(
                empresa_id=empresa_id, activo=True, clave=""
            ).select_related("cuenta_contable")
        }
        parametros = PlanContableService.parametros(empresa_id)
        return Response({
            "empresa": empresa_id,
            "contabilizacion_automatica": bool(
                parametros and parametros.contabilizacion_automatica
            ),
            # Auditoría 14 dic 2026: lo que impide encenderla (vacío si nada).
            "faltan_para_encender": PlanContableService.faltantes_para_encender(empresa_id),
            "fecha_inicio_contabilizacion": getattr(
                parametros, "fecha_inicio_contabilizacion", None
            ),
            "conceptos": [
                {
                    "clave": valor,
                    "nombre": etiqueta,
                    "configurado": valor in configurados,
                    "cuenta_codigo": getattr(
                        getattr(configurados.get(valor), "cuenta_contable", None), "codigo", None
                    ),
                }
                for valor, etiqueta in ConceptoContable.choices
            ],
        })


class ParametrosContabilidadViewSet(FinanzasBaseViewSet):
    """El interruptor de la contabilización automática, por empresa.

    Nace apagado: el motor puede estar desplegado sin generar un solo asiento
    hasta que contabilidad valide el plan de cuentas.
    """

    queryset = ParametrosContabilidad.objects.all()
    serializer_class = ParametrosContabilidadSerializer

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset()
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return qs.none()
        qs = qs.filter(empresa=empresa)
        return qs.order_by("empresa_id")

    def perform_create(self, serializer):
        empresa = _resolve_empresa(self.request.user, serializer.validated_data, required=True)
        if serializer.validated_data.get("contabilizacion_automatica"):
            PlanContableService.exigir_para_encender(getattr(empresa, "pk", empresa))
        serializer.save(empresa=empresa)

    def perform_update(self, serializer):
        user = self.request.user
        _exigir_de_la_empresa_del_usuario(user, serializer.instance.empresa_id)
        # Auditoría 14 dic 2026: solo al encenderla; apagarla o mover la fecha siempre se puede.
        if serializer.validated_data.get("contabilizacion_automatica") and not serializer.instance.contabilizacion_automatica:
            PlanContableService.exigir_para_encender(serializer.instance.empresa_id)
        serializer.save()


class LecturaConDatosPdfMixin:
    """EC-904: ``list`` y ``retrieve`` responden con ``serializer_lectura`` (los datos
    del PDF), y sus querysets unen esas relaciones en bloque. Create, update y las
    acciones siguen con ``serializer_class``: misma forma y mismas consultas que antes."""

    serializer_lectura = None

    def _es_lectura(self):
        return self.action in ("list", "retrieve")

    def get_serializer_class(self):
        if self.serializer_lectura is not None and self._es_lectura():
            return self.serializer_lectura
        return super().get_serializer_class()


class BloqueaAlEscribirMixin:
    # #1950-#1952: editar, eliminar y cancelar un cobro o un pago trabajan sobre su fila
    # bloqueada y releída, desde antes de validar y hasta confirmar. Con la leída antes del
    # bloqueo, una petición simultánea movía saldos dos veces, regresaba a Borrador uno
    # recién aplicado u ocultaba uno aplicado creyéndolo Borrador. (Comentario y no
    # docstring: ver ``ListadoPaginableMixin``.)

    acciones_que_bloquean = ("update", "partial_update", "destroy", "cancelar")

    def get_object(self):
        leido = super().get_object()  # alcance y permisos, sin bloquear documentos ajenos
        if self.action not in self.acciones_que_bloquean:
            return leido
        bloqueado = type(leido).objects.select_for_update().filter(pk=leido.pk, activo=True).first()
        if bloqueado is None:
            raise NotFound()  # otra petición lo eliminó mientras se esperaba el bloqueo
        if self.action == "destroy" and bloqueado.estatus != leido.estatus:
            # Quien pidió eliminar vio otro estatus: no se cancela en su lugar uno que
            # otra petición acaba de aplicar.
            raise ConcurrentOperationConflict([
                f"El documento cambió a {bloqueado.get_estatus_display()} mientras lo eliminabas. "
                "Recarga y revisa antes de volver a intentar."
            ])
        return bloqueado

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        return super().update(request, *args, **kwargs)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        return super().destroy(request, *args, **kwargs)


class ListadoLigeroMixin:
    # ``?ligero=1`` del listado (#1566, EC-1015, #1663): ``serializer_ligero`` en lugar
    # de la lectura con las líneas anidadas; el viewset anota lo que lo reemplaza. Solo
    # en ``list``; un valor inválido responde 400. (Comentario y no docstring: ver
    # ``ListadoPaginableMixin``.)

    serializer_ligero = None

    def _es_listado_ligero(self):
        return self.action == "list" and _bool_param(self.request.query_params.get("ligero"), "ligero")

    def get_serializer_class(self):
        if self._es_listado_ligero():
            return self.serializer_ligero
        return super().get_serializer_class()


def _num_partidas(modelo, fk):
    """Número de líneas de cada documento del listado ligero, por subconsulta sobre el
    FK indexado de la línea: ni ``GROUP BY`` ni filas repetidas (EC-1015, #1663)."""
    lineas = modelo.objects.filter(**{fk: OuterRef("pk")}).order_by().values(fk)
    return Coalesce(Subquery(lineas.annotate(n=Count("pk")).values("n")), 0)


def _facturas_ppd_del_cobro():
    """EC-1107: ``facturas_ppd`` del listado ligero, que no trae las líneas: el cobro tiene
    alguna y ninguna es de una factura ajena o sin pedido PPD. Dos subconsultas por el FK
    indexado de la línea, sin ``GROUP BY`` ni filas repetidas; la misma regla que
    ``CobroLecturaSerializer.get_facturas_ppd`` sobre las líneas precargadas."""
    lineas = CobroDetalle.objects.filter(cobro_id=OuterRef("pk")).order_by()
    # EC-1111: ``admite_cobro_de_la_empresa`` en consulta: la factura y la CxC efectiva (la
    # suya o, sin empresa, la de su factura) son de la empresa del cobro.
    de_la_empresa = Q(cxc__factura__empresa_id=OuterRef("empresa_id")) & (
        Q(cxc__empresa_id=OuterRef("empresa_id")) | Q(cxc__empresa_id__isnull=True)
    )
    no_ppd = lineas.exclude(de_la_empresa & q_factura_ppd("cxc__factura__"))
    return ExpressionWrapper(Q(Exists(lineas)) & ~Q(Exists(no_ppd)), output_field=BooleanField())


def _param_ligero(sustituto, lineas):
    return OpenApiParameter("ligero", bool, OpenApiParameter.QUERY, required=False, description=(
        f"Con `true`, cada fila trae {sustituto} en lugar de `{lineas}`; el resto de los campos no "
        "cambia. Por omisión, `false`. Otro valor → 400."))


#: Cómo se nombra el documento de una póliza automática en el 400 de ``cancelar/``.
_DOCUMENTO_DE_ORIGEN = {
    "Factura": "la factura", "NotaCredito": "la nota de crédito", "Cobro": "el cobro", "Pago": "el pago",
    "FacturaProveedor": "la factura de proveedor", "MovimientoBancario": "el movimiento bancario",
}


def _exigir_poliza_manual(poliza):
    """Fase 1 CxC (1.8, N-17): la póliza automática y su contrapóliza se cancelan con su
    documento, que además revierte saldos y banco. Cancelada aquí, el documento seguía
    vigente sin póliza y el motor no la regeneraba (``uq_poliza_empresa_origen``). La
    póliza manual (sin ``origen_tipo``) se sigue cancelando aquí. ``400 estatus``, la llave
    con que el front ya trata un documento que no se puede cancelar."""
    if not poliza.origen_tipo:
        return
    folio = folios_de_origen([poliza]).get((poliza.empresa_id, poliza.origen_tipo, poliza.origen_id))
    documento = _DOCUMENTO_DE_ORIGEN.get(poliza.origen_tipo, poliza.origen_tipo)
    documento = f"{documento} {folio}" if folio else f"{documento} #{poliza.origen_id}"
    if poliza.poliza_reversa_de_id:
        mensaje = f"Esta contrapóliza la generó la cancelación de {documento}: no se cancela."
    else:
        mensaje = (f"Esta póliza la generó {documento}: se cancela cancelando ese documento, "
                   "que genera su contrapóliza.")
    raise ValidationError({"estatus": mensaje})


@extend_schema_view(list=extend_schema(
    parameters=[
        OpenApiParameter(
            "ligero", bool, OpenApiParameter.QUERY, required=False,
            description="#1566: con `true`, cada póliza trae `tiene_documentos_ligados` (booleano) en lugar "
                        "de `poliza_detalles`; los totales y el cuadre no cambian. Por omisión, `false`.",
        ),
        # #1631: los filtros que ``get_queryset`` lee a mano.
        OpenApiParameter("usuario_creacion", OpenApiTypes.INT, description=(
            "Usuario que dio de alta la póliza (`usuario_creacion_nombre`, EC-1021). Vacío no filtra; "
            "no entero → 400.")),
        *_params_fecha("fecha"),
        OpenApiParameter("tipo", OpenApiTypes.STR, description="Tipo de póliza, coincidencia exacta."),
        _param_estatus(Poliza),
        _param_folio("Contiene, en el folio de la póliza."),
        _param_filtro_id("sucursal", "Sucursal de la póliza."),
        _param_filtro_id("centro_costo", "Centro de costo de la póliza."),
        OpenApiParameter("origen_tipo", OpenApiTypes.STR, description=(
            "Tipo del documento que originó la póliza (`origen_tipo`), coincidencia exacta.")),
        _param_filtro_id("origen_id", "Id del documento que originó la póliza (`origen_id`)."),
        _param_filtro_id("cuenta_contable", (
            "Pólizas con al menos una línea en esa cuenta contable (#1614); cada póliza sale una vez.")),
    ],
    # Todas las filas completas o todas ligeras; arreglo sin ``limit``, página con él (EC-1025).
    responses=respuesta_listado_paginable("Polizas", PolizaLecturaSerializer, PolizaLigeraSerializer),
))
class PolizaViewSet(ListadoLigeroMixin, ListadoPaginableMixin, LecturaConDatosPdfMixin, FinanzasBaseViewSet):
    filtros_id = ("sucursal", "centro_costo", "origen_id", "cuenta_contable")
    queryset = Poliza.objects.all()
    serializer_class = PolizaSerializer
    serializer_lectura = PolizaLecturaSerializer
    serializer_ligero = PolizaLigeraSerializer  # #1566

    # Crear, editar, borrar, contabilizar y cancelar (que genera contrapóliza) son
    # asientos (#826). ``validar-cuadre`` es un POST que solo lee.
    acciones_de_lectura = {"validar_cuadre"}
    mensaje_sin_permiso_escritura = "No tienes permiso para registrar o cancelar pólizas."

    def get_queryset(self):
        user = self.request.user
        # Las líneas se leen una vez para todo el listado (el serializer las suma); al
        # leer, con su cuenta contable en la misma consulta (EC-904).
        qs = super().get_queryset()
        if self._es_listado_ligero():
            # #1566: sin las líneas. Totales y documentos ligados por subconsulta sobre
            # ``poliza_detalle.poliza_id`` (índice del FK): ni ``GROUP BY`` ni filas repetidas.
            lineas = PolizaDetalle.objects.filter(poliza=OuterRef("pk")).order_by().values("poliza")
            cero = Value(Decimal("0.00"), output_field=DecimalField(max_digits=18, decimal_places=2))
            qs = qs.annotate(
                suma_cargos=Coalesce(Subquery(lineas.annotate(t=Sum("cargo")).values("t")), cero),
                suma_abonos=Coalesce(Subquery(lineas.annotate(t=Sum("abono")).values("t")), cero),
                tiene_documentos_ligados=Exists(lineas.filter(
                    Q(factura__isnull=False) | Q(factura_proveedor__isnull=False) | Q(pago__isnull=False)
                    | Q(cobro__isnull=False) | Q(movimiento_bancario__isnull=False)
                )),
            )
        else:
            # Las líneas en el orden de ``PolizaService`` (``orden``, ``id``). Sin ``ORDER BY``
            # salían en el orden físico de la tabla: el listado, su página y el detalle
            # podían traer la misma póliza con las líneas en otro orden.
            lineas = PolizaDetalle.objects.order_by("orden", "id")
            if self._es_lectura():
                lineas = lineas.select_related("cuenta_contable")
            qs = qs.prefetch_related(Prefetch("poliza_detalles", queryset=lineas))
        if self._es_lectura():
            # EC-971: ``cancelado_por_nombre``; EC-1014: ``usuario_creacion_nombre``.
            qs = qs.select_related("cancelado_por", "usuario_creacion", "sucursal")
        qp = self.request.query_params
        # EC-1021: quien dio de alta la póliza (``usuario_creacion_nombre``). Como
        # ``?vendedor=``, solo en el listado (ligero o no) y validado antes de mirar la empresa.
        usuario_creacion_id = (
            entero_estricto(qp.get("usuario_creacion"), "usuario_creacion") if self.action == "list" else None
        )
        qs = _aplicar_filtros_fecha(qs, qp, fecha_campo="fecha")
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return qs.none()
        qs = qs.filter(empresa=empresa)
        if usuario_creacion_id is not None:
            qs = qs.filter(usuario_creacion_id=usuario_creacion_id)
        tipo = (qp.get("tipo") or "").strip()
        estatus = _estatus_param(qp, Poliza)
        folio = (qp.get("folio") or "").strip()
        sucursal = self.id_filtro("sucursal")
        centro_costo = self.id_filtro("centro_costo")
        if tipo:
            qs = qs.filter(tipo=tipo)
        if estatus:
            qs = qs.filter(estatus__in=estatus)
        if folio:
            qs = qs.filter(folio__icontains=folio)
        if sucursal is not None:
            qs = qs.filter(sucursal_id=sucursal)
        if centro_costo is not None:
            qs = qs.filter(centro_costo_id=centro_costo)
        # Rastro de un documento: sus pólizas, con la contrapóliza si se canceló.
        origen_tipo = (qp.get("origen_tipo") or "").strip()
        origen_id = self.id_filtro("origen_id")
        if origen_tipo:
            qs = qs.filter(origen_tipo=origen_tipo)
        if origen_id is not None:
            qs = qs.filter(origen_id=origen_id)
        # #1614: las pólizas con al menos una línea en esa cuenta (antes el parámetro se
        # ignoraba y salían todas). ``Exists`` sobre ``poliza_detalle`` (índices de sus FK
        # ``poliza_id`` y ``cuenta_contable_id``): ni filas repetidas ni ``DISTINCT``.
        cuenta_contable = self.id_filtro("cuenta_contable")
        if cuenta_contable is not None:
            qs = qs.filter(Exists(PolizaDetalle.objects.filter(
                poliza=OuterRef("pk"), cuenta_contable_id=cuenta_contable,
            )))
        return _aplicar_ordering(qs, qp, ["-fecha", "-folio_consecutivo", "-id"])

    # El encabezado y sus renglones entran juntos: las líneas se crean DESPUÉS
    # del ``save()``, así que sin la transacción un renglón rechazado dejaba la
    # póliza ya confirmada y huérfana, con el cliente recibiendo un 400. Mismo
    # decorador que Cobro/Pago/MovimientoBancario/Conciliación/NotaCrédito.
    @transaction.atomic
    def perform_create(self, serializer):
        user = self.request.user
        empresa = _resolve_empresa(user, serializer.validated_data, required=True)
        suc = serializer.validated_data.get("sucursal")
        _validate_fk_empresa(user, suc, "sucursal", empresa)
        cc = serializer.validated_data.get("centro_costo")
        _validate_fk_empresa(user, cc, "centro_costo", empresa)
        detalles_data = serializer.validated_data.pop("poliza_detalles", [])
        # #1573: el alta manual también toma folio de la serie de la empresa; antes
        # quedaba en ``NULL`` o con el que mandara el cliente, aunque se repitiera.
        folio, consecutivo = generate_poliza_folio(empresa.pk, suc.pk)
        poliza = serializer.save(
            empresa=empresa, usuario_creacion=user, folio=folio, folio_consecutivo=consecutivo)
        for detalle_data in detalles_data:
            for field_name in (
                "cuenta_contable",
                "centro_costo",
                "factura",
                "factura_proveedor",
                "pago",
                "cobro",
                "movimiento_bancario",
            ):
                _validate_related_parent_empresa(detalle_data.get(field_name), field_name, empresa)
            PolizaDetalle.objects.create(poliza=poliza, **detalle_data)

    @transaction.atomic
    def perform_update(self, serializer):
        user = self.request.user
        _exigir_de_la_empresa_del_usuario(user, serializer.instance.empresa_id)
        # Un asiento contabilizado es un hecho registrado: se corrige con una
        # póliza de reversa, no editándolo. Sin este guard, un PATCH podía
        # cambiarle concepto, tipo, centro de costo e incluso el ``estatus``
        # --saltándose ``PolizaService``, que es quien exige el cuadre--.
        # #1560: con el estatus de la fila bloqueada, no el que se leyó al inicio
        # de la petición; si no, el ``save()`` regresaba a Borrador una póliza que
        # otra petición acababa de contabilizar o cancelar.
        estatus_actual = PolizaService.bloquear(serializer.instance).estatus
        if estatus_actual in (Poliza.PolizaStatus.CONTABILIZADA, Poliza.PolizaStatus.CANCELADA):
            raise ValidationError({
                "estatus": (
                    f"No se puede editar una póliza {estatus_actual.lower()}. "
                    "Cancélela y registre una nueva."
                )
            })
        serializer.save()

    def perform_destroy(self, instance):
        user = self.request.user
        _exigir_de_la_empresa_del_usuario(user, instance.empresa_id)
        with transaction.atomic():
            # #1560: decide con la fila bloqueada; otra petición pudo contabilizarla.
            estatus = PolizaService.bloquear(instance).estatus
            if estatus == Poliza.PolizaStatus.CONTABILIZADA:
                raise ValidationError("No se puede eliminar una póliza contabilizada. Cancelela primero.")
            # #1562: como facturas y facturas de proveedor, solo se borra un Borrador. Una
            # Cancelada se conserva con su motivo, fecha y usuario de cancelación.
            if estatus != Poliza.PolizaStatus.BORRADOR:
                raise ValidationError(
                    "Solo se puede eliminar una póliza en Borrador; la cancelada se conserva con su motivo.")
            canc.auditar_baja(instance, self.request)
            instance.delete()

    @action(detail=True, methods=["post"], url_path="contabilizar")
    def contabilizar(self, request, pk=None):
        poliza = PolizaService.contabilizar(self.get_object())
        return Response(PolizaSerializer(poliza).data)

    @extend_schema(request=CancelacionInputSerializer, responses=PolizaSerializer)  # #1399
    @action(detail=True, methods=["post"], url_path="cancelar")
    def cancelar(self, request, pk=None):
        poliza = self.get_object()
        canc.exigir_permiso(request.user, canc.PERMISO_POLIZAS)
        canc.exigir_no_cancelado(poliza)
        _exigir_poliza_manual(poliza)
        motivo = canc.motivo_requerido(request)
        with transaction.atomic():
            # #1560: estatus de la fila bloqueada. Una cancelación simultánea ya
            # terminada responde 400 sin reescribir motivo ni usuario; una póliza
            # recién contabilizada genera su contrapóliza.
            poliza = PolizaService.bloquear(poliza)
            canc.exigir_no_cancelado(poliza)
            antes = poliza.estatus
            contrapoliza = PolizaService.cancelar(poliza, request.user)
            poliza.refresh_from_db()
            canc.registrar_cancelacion(poliza, request, motivo, antes, {
                "contrapoliza_id": contrapoliza.pk if contrapoliza else None})
        data = PolizaSerializer(poliza).data
        data["contrapoliza_id"] = contrapoliza.pk if contrapoliza else None
        return Response(data)

    @action(detail=True, methods=["post"], url_path="validar-cuadre")
    def validar_cuadre(self, request, pk=None):
        poliza = self.get_object()
        cargos, abonos = PolizaService.validar_suma_cero(poliza)
        return Response({
            "total_cargos": str(cargos),
            "total_abonos": str(abonos),
            "cuadre_correcto": True,
        })


def _vacio_como_nulo(value):
    """"" y null valen lo mismo al comparar contra lo guardado."""
    return None if value == "" else value


@extend_schema_view(list=extend_schema(
    parameters=[
        OpenApiParameter(
            "ligero", bool, OpenApiParameter.QUERY, required=False,
            description="EC-1015: con `true`, cada factura trae `num_partidas` (entero) en lugar de "
                        "`factura_proveedor_detalles`. Por omisión, `false`.",
        ),
        # #1596: los filtros que ``get_queryset`` lee a mano.
        OpenApiParameter("responsable", OpenApiTypes.INT, description=(
            "Usuario `responsable` que muestra el listado (EC-1021). No entero → 400.")),
        _param_filtro_id("proveedor", "Proveedor de la factura."),
        _param_filtro_id("moneda", "Moneda de la factura."),
        _param_filtro_id("oc", "Orden de compra de la factura."),
        _param_filtro_id("recepcion", "Recepción de la factura."),
        _param_filtro_id("salida_maquila", "Salida a maquila de la factura."),
        _param_bool_opcional("sin_cxp", (
            "#1624: `true`, solo las facturas sin ninguna CxP (de cualquier estatus, como exige el alta "
            "de la CxP); `false`, solo las que tienen una.")),
        _param_estatus(FacturaProveedor),
        _PARAM_ACTIVO_FACTURAS,
        _param_folio("Contiene, en el folio de la factura."),
        *_params_fecha("fecha_emision"),
    ],
    # Todas las filas completas o todas ligeras, como los listados de WMS; arreglo sin
    # ``limit``, página con él (EC-1025).
    responses=respuesta_listado_paginable(
        "FacturasProveedor", FacturaProveedorLecturaSerializer, FacturaProveedorLigeraSerializer),
), create=extend_schema(parameters=[PARAMETRO_IDEMPOTENCY_KEY]))
class FacturaProveedorViewSet(
    ListadoLigeroMixin, ListadoPaginableMixin, LecturaConDatosPdfMixin, AltaIdempotenteMixin, FinanzasBaseViewSet
):
    filtros_id = ("proveedor", "moneda", "oc", "recepcion", "salida_maquila")
    # ``Idempotency-Key`` opcional en el alta, como facturas, cobros y pagos (EC-1031): el
    # reintento tras un timeout creaba otra factura y otra CxP (CxP 754/755 del 11 dic).
    idempotencia_endpoint = "finanzas.facturas_proveedor"
    idempotencia_documento = "factura"
    idempotencia_femenino = True
    queryset = FacturaProveedor.objects.all()
    serializer_class = FacturaProveedorSerializer
    serializer_lectura = FacturaProveedorLecturaSerializer
    serializer_ligero = FacturaProveedorLigeraSerializer  # EC-1015

    @property
    def ordering_fields(self):
        """Los de la base, sin las partidas anidadas (#1528), y sin ``num_partidas``."""
        return [c for c in super().ordering_fields if c != "num_partidas"]

    def get_queryset(self):
        user = self.request.user
        # List/retrieve = OC + recepción + factura en una sola respuesta: todo se
        # resuelve con JOINs/prefetch (sin N+1) y el PDF binario nunca viaja en
        # la consulta; ``tiene_pdf_adjunto`` sale de un CASE en SQL.
        qs = (
            super().get_queryset()
            .select_related("proveedor", "moneda", "oc", "recepcion", "salida_maquila")
            .defer("pdf_adjunto")
            .annotate(
                _tiene_pdf=Case(
                    When(pdf_adjunto__isnull=False, then=Value(True)),
                    default=Value(False),
                    output_field=BooleanField(),
                )
            )
        )
        if self._es_listado_ligero():
            # EC-1015: por subconsulta, no uniendo partidas: ni ``GROUP BY`` ni filas
            # duplicadas. Cuenta todas, como el prefetch de abajo.
            qs = qs.annotate(num_partidas=_num_partidas(FacturaProveedorDetalle, "factura_proveedor"))
        elif self.action != "pdf_fusionado":
            # ``pdf-fusionado`` consulta sus partidas con su propio orden: el prefetch
            # era una consulta de más (EC-1025).
            # EC-904: al leer, el producto de cada línea en la misma consulta de las líneas.
            qs = qs.prefetch_related(
                Prefetch(
                    "factura_proveedor_detalles",
                    # Orden estable de las partidas (#1529).
                    queryset=FacturaProveedorDetalle.objects.select_related("producto").order_by("pk"),
                )
                if self._es_lectura() else "factura_proveedor_detalles"
            )
        if self._es_lectura():
            # EC-971: ``cancelado_por`` para ``cancelado_por_nombre``, sin consulta por
            # fila. Sólo al leer, como en ``CobroViewSet``: las escrituras no lo usan.
            # EC-1014: ``oc__usuario`` para ``responsable``.
            qs = qs.select_related("cancelado_por", "oc__usuario")
        qp = self.request.query_params
        # EC-1021: como ``?vendedor=``, solo en el listado (ligero o no) y validado antes
        # de mirar la empresa: un valor inválido es 400 también para un usuario sin empresa.
        responsable_id = entero_estricto(qp.get("responsable"), "responsable") if self.action == "list" else None
        qs = _aplicar_filtros_fecha(qs, qp, fecha_campo="fecha_emision")
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return qs.none()
        qs = qs.filter(empresa=empresa)
        if responsable_id is not None:
            qs = filtrar_por_responsable(qs, responsable_id)
        if self.action == "list":
            # #1664: como en facturas de cliente; hoy se borran de verdad, pero una con
            # ``activo=False`` (datos anteriores o el admin) no llega al listado.
            activo = _bool_opcional(qp, "activo")
            qs = qs.filter(activo=True if activo is None else activo)
        proveedor = self.id_filtro("proveedor")
        estatus = _estatus_param(qp, FacturaProveedor)
        folio = (qp.get("folio") or "").strip()
        moneda = self.id_filtro("moneda")
        oc = self.id_filtro("oc")
        recepcion = self.id_filtro("recepcion")
        salida_maquila = self.id_filtro("salida_maquila")
        sin_cxp = _bool_opcional(qp, "sin_cxp")
        if salida_maquila is not None:
            qs = qs.filter(salida_maquila_id=salida_maquila)
        if sin_cxp is not None:
            # #1624: cualquier CxP cuenta, también una Cancelada (``uq_cxp_factura_proveedor``).
            con_cxp = Exists(CuentaPorPagar.objects.filter(factura_proveedor=OuterRef("pk")))
            qs = qs.filter(~con_cxp if sin_cxp else con_cxp)
        if proveedor is not None:
            qs = qs.filter(proveedor_id=proveedor)
        if estatus:
            qs = qs.filter(estatus__in=estatus)
        if folio:
            qs = qs.filter(folio__icontains=folio)
        if moneda is not None:
            qs = qs.filter(moneda_id=moneda)
        if oc is not None:
            qs = qs.filter(oc_id=oc)
        if recepcion is not None:
            qs = qs.filter(recepcion_id=recepcion)
        return _aplicar_ordering(qs, qp, ["-fecha_emision", "-id"])

    def visibles_para_repetir(self):
        """El alcance de ``GET {id}/`` (la empresa activa), con lo que lee el serializer del alta."""
        empresa = getattr(self.request.user, "empresa", None)
        if empresa is None:
            return FacturaProveedor.objects.none()
        return (
            FacturaProveedor.objects.filter(empresa=empresa)
            .select_related("proveedor", "moneda", "oc", "recepcion", "salida_maquila")
            .defer("pdf_adjunto")
            .annotate(_tiene_pdf=Case(
                When(pdf_adjunto__isnull=False, then=Value(True)), default=Value(False), output_field=BooleanField(),
            ))
            .prefetch_related(Prefetch(
                "factura_proveedor_detalles", queryset=FacturaProveedorDetalle.objects.order_by("pk"),
            ))
        )

    # Mismo motivo que en ``PolizaViewSet.perform_create``: los renglones se
    # crean tras el ``save()`` del encabezado, y un renglón rechazado dejaba la
    # factura de proveedor huérfana.
    @transaction.atomic
    def perform_create(self, serializer):
        user = self.request.user
        empresa = _resolve_empresa(user, serializer.validated_data, required=True)
        oc = serializer.validated_data.get("oc")
        _validate_fk_empresa(user, oc, "oc", empresa)
        recep = serializer.validated_data.get("recepcion")
        _validate_fk_empresa(user, recep, "recepcion", empresa)
        detalles_data = serializer.validated_data.pop("factura_proveedor_detalles", [])
        oc_id = getattr(oc, "pk", None)
        recepcion_id = getattr(recep, "pk", None)
        # El parentesco de cada renglón, antes de guardar nada y antes del tope por partida.
        for detalle_data in detalles_data:
            oc_detalle = detalle_data.get("oc_detalle")
            recepcion_detalle = detalle_data.get("recepcion_detalle")
            producto = detalle_data.get("producto")
            _validate_related_parent_empresa(oc_detalle, "oc_detalle", empresa)
            _validate_related_parent_empresa(recepcion_detalle, "recepcion_detalle", empresa)
            _validate_related_parent_empresa(producto, "producto", empresa)
            if oc_detalle is not None and oc_detalle.orden_compra_id != oc_id:
                raise ValidationError({"oc_detalle": ["Detalle de OC no corresponde a la orden de compra de la factura."]})
            if recepcion_detalle is not None and recepcion_detalle.recepcion_id != recepcion_id:
                raise ValidationError({"recepcion_detalle": ["Detalle de recepción no corresponde a la recepción de la factura."]})
            if producto is not None and oc_detalle is not None and oc_detalle.producto_id != producto.pk:
                raise ValidationError({"producto": ["Producto no coincide con el detalle de orden de compra."]})
            if producto is not None and recepcion_detalle is not None and recepcion_detalle.producto_id != producto.pk:
                raise ValidationError({"producto": ["Producto no coincide con el detalle de recepción."]})
        # Con la recepción bloqueada hasta el fin del alta: ni más de lo recibido por
        # partida (contando las facturas vivas), ni un folio repetido en la recepción, ni
        # dos sesiones a la vez sobre la misma mercancía (la segunda ve lo de la primera).
        validar_alta_contra_recepcion(recep, serializer.validated_data.get("folio"), detalles_data)
        factura_proveedor = serializer.save(empresa=empresa)
        for detalle_data in detalles_data:
            FacturaProveedorDetalle.objects.create(
                factura_proveedor=factura_proveedor,
                **detalle_data,
            )
        # Crear la factura directamente como Registrada también la registra.
        if factura_proveedor.estatus == FacturaProveedor.FacturaProveedorStatus.REGISTRADA:
            CuentaPorPagarService.generate_for_invoice(factura_proveedor)
            FacturaProveedorPolizaService.generar(factura_proveedor, self.request.user)

    @transaction.atomic
    def perform_update(self, serializer):
        user = self.request.user
        _exigir_de_la_empresa_del_usuario(user, serializer.instance.empresa_id)
        # La decisión "esta petición es la que registra la factura" se toma con la
        # fila bloqueada, igual que en NotaCreditoViewSet.perform_update: con el
        # estatus del objeto cargado antes del lock, dos registros concurrentes
        # veían ambos "Borrador" e intentaban generar la CxP dos veces.
        locked = FacturaProveedor.objects.select_for_update().filter(pk=serializer.instance.pk).first()
        if locked is None:
            raise NotFound("La factura de proveedor ya no existe.")
        serializer.instance = locked
        previous_status = locked.estatus
        # Cancelada es definitiva, igual que en NotaCredito, Poliza y
        # ConciliacionBancaria: ni cambia de estatus ni se edita. Sin esto,
        # re-registrar una factura cancelada generaba o revivía su CxP para un
        # documento que alguien dio de baja a propósito. Se compara contra la fila
        # bloqueada, no contra lo que dice el cuerpo, y como en
        # ensure_invoice_edit_keeps_account sólo cuenta un valor distinto del
        # vigente: reenviar la fila tal cual no es una edición. "" y null son el
        # mismo valor vacío: un formulario manda "" en un campo de texto sin llenar.
        if previous_status == FacturaProveedor.FacturaProveedorStatus.CANCELADA:
            changed = []
            blank_resends = []
            for field, value in serializer.validated_data.items():
                stored = getattr(locked, field)
                if value == stored:
                    continue
                if _vacio_como_nulo(value) == _vacio_como_nulo(stored):
                    blank_resends.append(field)
                else:
                    changed.append(field)
            if changed:
                errors = {
                    field: "No se puede modificar una factura de proveedor cancelada."
                    for field in changed
                }
                if "estatus" in errors:
                    errors["estatus"] = (
                        f"Una factura de proveedor cancelada no puede pasar a "
                        f"{serializer.validated_data['estatus']}: la cancelación es definitiva."
                    )
                raise ErrorDeNegocio(errors)
            # Sin cambio real tampoco se reescribe: el null guardado se queda.
            for field in blank_resends:
                serializer.validated_data.pop(field)
        elif serializer.validated_data.get("estatus") == FacturaProveedor.FacturaProveedorStatus.CANCELADA:
            # #1395: cancelar exige motivo, permiso y auditoría; sólo por ``POST cancelar/``.
            raise ValidationError({"estatus": "Para cancelar usa POST cancelar/ con motivo."})
        # Con CxP, la factura ya no cambia de total ni de proveedor ni vuelve a
        # Borrador/Cancelada: se compara contra la fila bloqueada, no la de get_object().
        CuentaPorPagarService.ensure_invoice_edit_keeps_account(locked, serializer.validated_data)
        factura_proveedor = serializer.save()
        if (
            factura_proveedor.estatus == FacturaProveedor.FacturaProveedorStatus.REGISTRADA
            and previous_status != FacturaProveedor.FacturaProveedorStatus.REGISTRADA
        ):
            CuentaPorPagarService.generate_for_invoice(factura_proveedor)
            FacturaProveedorPolizaService.generar(factura_proveedor, self.request.user)

    @transaction.atomic
    def perform_destroy(self, instance):
        user = self.request.user
        _exigir_de_la_empresa_del_usuario(user, instance.empresa_id)
        # Borrar la factura se lleva su CxP. La FK es PROTECT (ningún borrado
        # ajeno a este flujo puede arrastrarla), así que la CxP se borra aquí, ya
        # bloqueada y comprobada sin pagos aplicados. Se bloquea primero la
        # factura para no competir con un registro concurrente que esté
        # generando su CxP.
        locked = FacturaProveedor.objects.select_for_update().filter(pk=instance.pk).first()
        if locked is None:
            raise NotFound("La factura de proveedor ya no existe.")
        # Registrada ya movió CxP y póliza: se cancela (queda la evidencia), no se borra.
        if locked.estatus != FacturaProveedor.FacturaProveedorStatus.BORRADOR:
            raise ValidationError({"estatus": (
                f"Solo se elimina una factura en Borrador (esta está {locked.estatus}): "
                "usa POST cancelar/ con motivo.")})
        CuentaPorPagarService.ensure_invoice_deletable(locked)
        cuentas = CuentaPorPagar.objects.filter(factura_proveedor=locked)
        if PagoDetalle.objects.filter(cxp__in=cuentas).exists():
            raise ValidationError({"estatus": "La factura tiene pagos ligados: usa POST cancelar/ con motivo."})
        FacturaProveedorPolizaService.cancelar(locked, user)
        canc.auditar_baja(locked, self.request)
        cuentas.delete()
        locked.delete()

    @extend_schema(request=CancelacionInputSerializer, responses=FacturaProveedorLecturaSerializer)  # #1399
    @action(detail=True, methods=["post"], url_path="cancelar")
    @transaction.atomic
    def cancelar(self, request, pk=None):
        """Cancela la factura del proveedor: su CxP queda CANCELADA y su póliza con
        contrapóliza. Bloquea si tiene pagos aplicados (se cancelan primero)."""
        factura = self.get_object()  # otra empresa -> 404
        canc.exigir_permiso(request.user, canc.PERMISO_PAGOS)
        motivo = canc.motivo_requerido(request)
        locked = FacturaProveedor.objects.select_for_update().get(pk=factura.pk)
        antes = locked.estatus
        if antes == FacturaProveedor.FacturaProveedorStatus.CANCELADA:
            raise ValidationError({"estatus": "La factura ya está cancelada."})
        CuentaPorPagarService.ensure_invoice_deletable(locked, accion="cancelar")  # #1399: no "eliminar"
        FacturaProveedorPolizaService.cancelar(locked, request.user)
        # La CxP queda con el mismo motivo/quién/cuándo que su factura (#1399).
        ahora = timezone.now()
        CuentaPorPagar.objects.filter(factura_proveedor=locked).exclude(
            estatus=CuentaPorPagar.EstatusCxP.CANCELADA
        ).update(
            estatus=CuentaPorPagar.EstatusCxP.CANCELADA, updated_at=ahora, motivo_cancelacion=motivo,
            fecha_cancelacion=ahora, cancelado_por=request.user if getattr(request.user, "pk", None) else None,
        )
        locked.estatus = FacturaProveedor.FacturaProveedorStatus.CANCELADA
        locked.save(update_fields=["estatus", "updated_at"])
        canc.registrar_cancelacion(locked, request, motivo, antes)
        return Response(FacturaProveedorLecturaSerializer(locked, context=self.get_serializer_context()).data)

    @action(detail=True, methods=["post"], url_path="adjuntar-pdf", parser_classes=[MultiPartParser])
    def adjuntar_pdf(self, request, pk=None):
        """Sube el PDF de la factura del proveedor (EC-397). Se guarda como
        bytes en la propia fila; ver ``FacturaProveedor.pdf_adjunto``."""
        factura = self.get_object()
        archivo = request.FILES.get("archivo")
        if not archivo:
            raise ValidationError({"archivo": "El archivo PDF es requerido."})
        contenido = archivo.read()
        if not contenido.startswith(b"%PDF"):
            raise ValidationError({"archivo": "El archivo debe ser un PDF válido."})
        if len(contenido) > 10 * 1024 * 1024:
            raise ValidationError({"archivo": "El PDF no puede pesar más de 10 MB."})

        factura.pdf_adjunto = contenido
        factura.pdf_adjunto_nombre = archivo.name
        factura.save(update_fields=["pdf_adjunto", "pdf_adjunto_nombre", "updated_at"])
        return Response(
            {"tiene_pdf_adjunto": True, "pdf_adjunto_nombre": factura.pdf_adjunto_nombre},
            status=status.HTTP_200_OK,
        )

    @extend_schema(request=AjusteMaquilaSerializer, responses=FacturaProveedorLecturaSerializer)
    @action(detail=True, methods=["post"], url_path="ajustar-maquila")
    @transaction.atomic
    def ajustar_maquila(self, request, pk=None):
        """Factura de maquila de una SM en Borrador (#1242): nace con las líneas de la
        SM al precio de maquila y sin impuestos; aquí se ajustan ``precio_unitario``,
        ``descuento`` e ``impuesto`` de sus líneas a la factura real del maquilero.
        No agrega ni quita líneas. El encabezado se recalcula de las líneas."""
        factura = self.get_object()
        _exigir_de_la_empresa_del_usuario(request.user, factura.empresa_id)
        factura = FacturaProveedor.objects.select_for_update().get(pk=factura.pk)
        if factura.salida_maquila_id is None:
            raise ValidationError({"salida_maquila": ["Solo aplica a facturas de maquila de una SM."]})
        if factura.estatus != FacturaProveedor.FacturaProveedorStatus.BORRADOR:
            raise ValidationError({"estatus": ["Solo se ajusta una factura en Borrador."]})
        entrada = AjusteMaquilaSerializer(data=request.data)
        entrada.is_valid(raise_exception=True)
        lineas = {l.pk: l for l in factura.factura_proveedor_detalles.all()}
        cambiadas = []
        for i, dato in enumerate(entrada.validated_data["lineas"]):
            linea = lineas.get(dato["id"])
            if linea is None:
                raise ValidationError({"lineas": [f"La línea {dato['id']} no es de esta factura."]})
            for campo in ("precio_unitario", "descuento", "impuesto"):
                if campo in dato:
                    setattr(linea, campo, dato[campo])
            linea.subtotal, linea.total = completar_linea(linea.cantidad, linea.precio_unitario,
                                                          linea.descuento, linea.impuesto)
            if linea.total < 0:
                raise ValidationError({"lineas": [f"La línea {linea.pk} queda con total negativo."]})
            cambiadas.append(linea)
        FacturaProveedorDetalle.objects.bulk_update(
            cambiadas, ["precio_unitario", "descuento", "impuesto", "subtotal", "total"])
        recalcular_encabezado(factura)
        factura = FacturaProveedor.objects.select_related(
            "proveedor", "moneda", "oc", "recepcion", "salida_maquila",
        ).prefetch_related(
            Prefetch("factura_proveedor_detalles",
                     queryset=FacturaProveedorDetalle.objects.select_related("producto").order_by("pk"))
        ).get(pk=factura.pk)
        return Response(FacturaProveedorLecturaSerializer(factura, context=self.get_serializer_context()).data)

    @action(detail=True, methods=["get"], url_path="pdf-fusionado")
    def pdf_fusionado(self, request, pk=None):
        """OC + Recepción + factura del proveedor en un solo PDF (EC-397)."""
        factura = self.get_object()
        if not factura.pdf_adjunto:
            raise ValidationError(
                {"pdf_adjunto": "Primero adjunta el PDF de la factura del proveedor (ver adjuntar-pdf/)."}
            )
        pdf_bytes = fusionar_pdf_factura_proveedor(factura)
        # Factura de maquila: SM en lugar de OC (#1233).
        prefijo = "OC" if factura.oc_id else "SM" if factura.salida_maquila_id else None
        nombre = f"{prefijo + '-' if prefijo else ''}RC-Factura-{factura.folio or factura.pk}.pdf"
        response = HttpResponse(pdf_bytes, content_type="application/pdf")
        response["Content-Disposition"] = f'inline; filename="{nombre}"'
        return response


@extend_schema_view(list=extend_schema(parameters=[
    _param_contiene("nombre", "el nombre"),
    _param_contiene("codigo", "el código"),
    _param_contiene("swift", "el SWIFT"),
    _param_bool_opcional("activo", "`false`: solo los dados de baja."),
]))
class BancoViewSet(FinanzasBaseViewSet):
    queryset = Banco.objects.all()
    serializer_class = BancoSerializer

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset()
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return qs.none()
        qs = qs.filter(empresa=empresa)
        qp = self.request.query_params
        nombre = (qp.get("nombre") or "").strip()
        codigo = (qp.get("codigo") or "").strip()
        swift = (qp.get("swift") or "").strip()
        activo = _bool_opcional(qp, "activo")
        if nombre:
            qs = qs.filter(nombre__icontains=nombre)
        if codigo:
            qs = qs.filter(codigo__icontains=codigo)
        if swift:
            qs = qs.filter(swift__icontains=swift)
        if activo is not None:
            qs = qs.filter(activo=activo)
        return _aplicar_ordering(qs, qp, ["nombre", "codigo", "id"])

    def perform_create(self, serializer):
        user = self.request.user
        empresa = _resolve_empresa(user, serializer.validated_data, required=True)
        serializer.save(empresa=empresa)

    def perform_update(self, serializer):
        user = self.request.user
        _exigir_de_la_empresa_del_usuario(user, serializer.instance.empresa_id)
        serializer.save()

    def perform_destroy(self, instance):
        user = self.request.user
        _exigir_de_la_empresa_del_usuario(user, instance.empresa_id)
        instance.delete()


@extend_schema_view(list=extend_schema(parameters=[
    _param_filtro_id("banco", "Banco de la cuenta."),
    _param_filtro_id("moneda", "Moneda de la cuenta."),
    _param_contiene("alias", "el alias"),
    OpenApiParameter("numero_cuenta", OpenApiTypes.STR, description=(
        "Contiene, sin distinguir mayúsculas, en el número de cuenta. Alias `numero`. Vacío no filtra.")),
    _param_bool_opcional("activo", "`false`: solo las dadas de baja."),
]))
class CuentaBancariaViewSet(FinanzasBaseViewSet):
    filtros_id = ("banco", "moneda")
    queryset = CuentaBancaria.objects.all()
    serializer_class = CuentaBancariaSerializer

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset()
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return qs.none()
        qs = qs.filter(empresa=empresa)
        qp = self.request.query_params
        banco = self.id_filtro("banco")
        moneda = self.id_filtro("moneda")
        alias = (qp.get("alias") or "").strip()
        numero = (qp.get("numero_cuenta") or qp.get("numero") or "").strip()
        activo = _bool_opcional(qp, "activo")
        if banco is not None:
            qs = qs.filter(banco_id=banco)
        if moneda is not None:
            qs = qs.filter(moneda_id=moneda)
        if alias:
            qs = qs.filter(alias__icontains=alias)
        if numero:
            qs = qs.filter(numero_cuenta__icontains=numero)
        if activo is not None:
            qs = qs.filter(activo=activo)
        return _aplicar_ordering(qs.select_related("banco", "moneda"), qp, ["banco__nombre", "alias", "id"])

    def perform_create(self, serializer):
        user = self.request.user
        empresa = _resolve_empresa(user, serializer.validated_data, required=True)
        banco = serializer.validated_data.get("banco")
        _validate_fk_empresa(user, banco, "banco", empresa)
        moneda = serializer.validated_data.get("moneda")
        # La moneda global (sin empresa) es catálogo del sistema: vale para todas.
        _validate_fk_empresa(user, moneda, "moneda", empresa, permite_global=True)
        serializer.save(empresa=empresa)

    def perform_update(self, serializer):
        user = self.request.user
        _exigir_de_la_empresa_del_usuario(user, serializer.instance.empresa_id)
        serializer.save()

    def perform_destroy(self, instance):
        user = self.request.user
        _exigir_de_la_empresa_del_usuario(user, instance.empresa_id)
        instance.delete()

    @action(detail=True, methods=["get"], url_path="resumen")
    def resumen(self, request, pk=None):
        cuenta = self.get_object()
        return Response(MovimientoBancarioService.resumen_cuenta(cuenta))


@extend_schema_view(
    destroy=_DESTROY_CON_MOTIVO,  # #1399
    # #1631: los filtros que ``get_queryset`` lee a mano; el listado solo publicaba ``ordering``.
    list=extend_schema(parameters=[
        OpenApiParameter("responsable", OpenApiTypes.INT, description=(
            "Usuario `responsable` que muestra el listado (EC-1021). Vacío no filtra; no entero → 400.")),
        *_params_fecha("fecha_emision"),
        _param_filtro_id("proveedor", "Proveedor de la cuenta."),
        _param_estatus(CuentaPorPagar),
        _param_bool("saldo_pendiente", "`true`: con saldo mayor a 0 y no canceladas."),
        _param_bool("vencidas", "`true`: vencidas (fecha de vencimiento pasada) con saldo, no canceladas."),
        _param_folio("Contiene, en el folio de la factura."),
        _param_filtro_id("moneda", "Moneda de la factura."),
        _param_filtro_id("factura_proveedor", "Factura de la cuenta."),
        _param_filtro_id("sucursal", "Sucursal de la factura de proveedor (#1622)."),
    ]),
)
class CuentaPorPagarViewSet(ListadoPaginableMixin, FinanzasBaseViewSet):
    filtros_id = ("proveedor", "moneda", "factura_proveedor", "sucursal")
    queryset = CuentaPorPagar.objects.all()
    serializer_class = CuentaPorPagarSerializer

    def get_queryset(self):
        user = self.request.user
        qp = self.request.query_params
        # EC-1021: como ``?vendedor=`` en CxC, solo en el listado y validado antes de mirar
        # la empresa.
        responsable_id = entero_estricto(qp.get("responsable"), "responsable") if self.action == "list" else None
        qs = _aplicar_filtros_fecha(super().get_queryset(), qp, fecha_campo="fecha_emision")
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return qs.none()
        qs = qs.filter(empresa=empresa)
        if responsable_id is not None:
            # Con factura de otra empresa el listado deja ``responsable`` en null
            # (``CuentaPorPagarLecturaSerializer.factura_del_responsable``): sin este
            # candado, el filtro devolvería la fila y revelaría al responsable.
            qs = filtrar_por_responsable(
                qs.filter(factura_proveedor__empresa=empresa), responsable_id, prefijo="factura_proveedor__",
            )
        if self.action in ("list", "retrieve"):
            # EC-974: ``tiene_pagos`` con la misma regla que ``perform_destroy``.
            qs = CuentaPorPagarService.annotate_has_linked_payments(qs)
            # Proveedor, factura y moneda del serializer en la misma consulta (antes
            # eran tres por fila); el PDF binario de la factura no viaja.
            # EC-1014: ``oc__usuario`` de la factura para ``responsable``.
            # #1622: ``factura_proveedor__sucursal`` para ``sucursal_*``.
            qs = qs.select_related(
                "proveedor", "factura_proveedor__moneda", "factura_proveedor__oc__usuario",
                "factura_proveedor__sucursal", "cancelado_por",
            ).defer("factura_proveedor__pdf_adjunto")
        proveedor = self.id_filtro("proveedor")
        estatus = _estatus_param(qp, CuentaPorPagar)
        saldo_pendiente = qp.get("saldo_pendiente")
        vencidas = qp.get("vencidas")
        folio = (qp.get("folio") or "").strip()
        moneda = self.id_filtro("moneda")
        factura_proveedor = self.id_filtro("factura_proveedor")
        sucursal = self.id_filtro("sucursal")
        if proveedor is not None:
            qs = qs.filter(proveedor_id=proveedor)
        if sucursal is not None:  # #1622: la de la factura, la que exige el pago (EC-874)
            qs = qs.filter(factura_proveedor__sucursal_id=sucursal)
        if estatus:
            qs = qs.filter(estatus__in=estatus)
        if _bool_param(saldo_pendiente, "saldo_pendiente"):
            # Una CxP cancelada conserva su saldo: no es pendiente (#1521, como CxC).
            qs = qs.filter(saldo__gt=0).exclude(estatus=CuentaPorPagar.EstatusCxP.CANCELADA)
        if _bool_param(vencidas, "vencidas"):
            qs = qs.filter(
                fecha_vencimiento__isnull=False,
                fecha_vencimiento__lt=timezone.localdate(),
                saldo__gt=0,
            ).exclude(estatus=CuentaPorPagar.EstatusCxP.CANCELADA)
        if folio:
            qs = qs.filter(factura_proveedor__folio__icontains=folio)
        if moneda is not None:
            qs = qs.filter(factura_proveedor__moneda_id=moneda)
        if factura_proveedor is not None:
            qs = qs.filter(factura_proveedor_id=factura_proveedor)
        return _aplicar_ordering(qs, qp, ["-fecha_emision", "-id"])

    def get_serializer_class(self):
        # El alta usa su propia clase para que el esquema OpenAPI del POST y el del
        # PUT/PATCH difieran como difieren en ejecución: ver
        # CuentaPorPagarCreateSerializer.
        if self.action == "create":
            return CuentaPorPagarCreateSerializer
        if self.action in ("list", "retrieve"):
            return CuentaPorPagarLecturaSerializer
        return super().get_serializer_class()

    @staticmethod
    def _lock_invoice(factura):
        # La factura se bloquea antes de crear o mover una CxP hacia ella, igual que
        # al registrarla y al borrarla. Sin el lock, una CxP que llegaba a la factura
        # mientras ésta se borraba quedaba fuera de la comprobación de pagos
        # aplicados del borrado, y la cascada se la llevaba junto con esos pagos.
        locked = FacturaProveedor.objects.select_for_update().filter(pk=factura.pk).first()
        if locked is None:
            raise ErrorDeNegocio({"factura_proveedor": "La factura de proveedor ya no existe."})
        return locked

    @transaction.atomic
    def perform_create(self, serializer):
        user = self.request.user
        empresa = _resolve_empresa(user, serializer.validated_data, required=True)
        fp = serializer.validated_data.get("factura_proveedor")
        _validate_fk_empresa(user, fp, "factura_proveedor", empresa)
        prov = serializer.validated_data.get("proveedor")
        _validate_fk_empresa(user, prov, "proveedor", empresa)
        invoice = self._lock_invoice(fp)
        # Una CxP manual nace cuadrada: saldo = total y Pendiente. El serializer ya
        # no acepta saldo/estatus al crear.
        total = serializer.validated_data.get("total", Decimal("0.00"))
        # El serializer ya exigió factura Registrada y cuadrada; ambas cosas se
        # repiten con la fila bloqueada porque, sin CxP todavía, nada congela a la
        # factura: entre la validación y el lock pudo volver a Borrador o cambiar de
        # total o de proveedor, y ese descuadre ya sería permanente.
        CuentaPorPagarService.ensure_invoice_registered(invoice)
        CuentaPorPagarService.ensure_account_matches_invoice(invoice, proveedor=prov, total=total)
        # Mismo origen que la generación automática: vence cuando vence la
        # factura, salvo que el cliente mande una fecha real. Un null explícito
        # cuenta como ausente: un campo de fecha vacío en el formulario no debe
        # dejar la CxP sin vencimiento.
        due_date = {}
        if serializer.validated_data.get("fecha_vencimiento") is None:
            due_date["fecha_vencimiento"] = invoice.fecha_vencimiento
        with CuentaPorPagarService.duplicate_invoice_as_business_error(invoice.pk):
            serializer.save(
                empresa=empresa,
                saldo=total,
                estatus=CuentaPorPagar.EstatusCxP.PENDIENTE,
                # #1854: como la generación automática, la moneda y el tipo de cambio de su factura.
                moneda_id=invoice.moneda_id,
                tipo_cambio=invoice.tipo_cambio,
                **due_date,
            )

    @transaction.atomic
    def perform_update(self, serializer):
        user = self.request.user
        _exigir_de_la_empresa_del_usuario(user, serializer.instance.empresa_id)
        factura = serializer.validated_data.get("factura_proveedor")
        requested_status = serializer.validated_data.get("estatus")
        locked_invoice = None
        if factura is not None:
            # Factura antes que CxP: el mismo orden que su borrado.
            locked_invoice = self._lock_invoice(factura)
        elif requested_status not in (None, CuentaPorPagar.EstatusCxP.CANCELADA):
            # Un estatus vivo exige factura Registrada: la factura se bloquea
            # también (mismo orden) para que no deje de estar Registrada entre la
            # comprobación y el guardado.
            locked_invoice = self._lock_invoice(serializer.instance.factura_proveedor)
        # El candado se evalúa con la fila bloqueada y releída. PagoService también
        # bloquea la CxP antes de descontar, así que un pago concurrente no se cuela
        # entre la comprobación y el guardado.
        locked = CuentaPorPagar.objects.select_for_update().filter(pk=serializer.instance.pk).first()
        if locked is None:
            raise NotFound("La cuenta por pagar ya no existe.")
        serializer.instance = locked
        antes = locked.estatus
        nuevo = serializer.validated_data.get("estatus", antes)
        cancela = nuevo == CuentaPorPagar.EstatusCxP.CANCELADA and antes != nuevo
        extra = {}
        revive = antes == CuentaPorPagar.EstatusCxP.CANCELADA and nuevo != antes
        if cancela:
            # #1399: cancelarla por aquí también exige permiso y motivo, como el DELETE.
            canc.exigir_permiso(user, canc.PERMISO_PAGOS)
            motivo = canc.motivo_requerido(self.request)
        elif revive:
            # Revivida: sin el rastro de la cancelación (queda en su AuditoriaEvento).
            extra = {"motivo_cancelacion": "", "fecha_cancelacion": None, "cancelado_por": None}
        CuentaPorPagarService.ensure_frozen_fields_unchanged(locked, serializer.validated_data)
        reapunta = factura is not None and locked_invoice.pk != locked.factura_proveedor_id
        if reapunta:
            # Re-apuntar la CxP: la factura destino todavía no tiene CxP, así que
            # nada la congelaba. Se repiten con la fila bloqueada las dos
            # comprobaciones del serializer, igual que en el alta. La moneda vigente
            # sale de la factura de origen, que sí está congelada por esta CxP.
            CuentaPorPagarService.ensure_invoice_registered(locked_invoice)
            CuentaPorPagarService.ensure_account_matches_invoice(
                locked_invoice,
                proveedor=serializer.validated_data.get("proveedor", locked.proveedor),
                total=serializer.validated_data.get("total", locked.total),
                moneda_id=locked.factura_proveedor.moneda_id,
            )
        if locked_invoice is not None:
            # La factura que respaldará a la CxP: la destino si se re-apunta, si no
            # la actual. Si un re-apuntado concurrente la movió antes de bloquearla,
            # se bloquea la que la respalda de verdad.
            backing_invoice = locked_invoice
            if factura is None and locked_invoice.pk != locked.factura_proveedor_id:
                backing_invoice = self._lock_invoice(locked.factura_proveedor)
            CuentaPorPagarService.ensure_live_account_has_registered_invoice(
                locked, backing_invoice, serializer.validated_data
            )
            if reapunta or revive:
                # #1854: como al nacer, la moneda y el tipo de cambio de la factura que la
                # respalda (en una cancelada pudieron cambiar).
                extra.update(moneda_id=backing_invoice.moneda_id, tipo_cambio=backing_invoice.tipo_cambio)
        factura_id = factura.pk if factura is not None else locked.factura_proveedor_id
        with CuentaPorPagarService.duplicate_invoice_as_business_error(
            factura_id, excluding_account_id=locked.pk
        ):
            serializer.save(**extra)
        if cancela:
            canc.registrar_cancelacion(serializer.instance, self.request, motivo, antes, {"via": "PATCH"})

    @transaction.atomic
    def perform_destroy(self, instance):
        user = self.request.user
        _exigir_de_la_empresa_del_usuario(user, instance.empresa_id)
        CuentaPorPagarService.ensure_account_deletable(instance)
        if CuentaPorPagarService.has_linked_payments(instance):
            # Con pagos cancelados o en borrador hay histórico (FK PROTECT): la
            # CxP se cancela en vez de borrarse, con motivo y rastro.
            if instance.estatus == CuentaPorPagar.EstatusCxP.CANCELADA:
                raise ValidationError({"estatus": "La cuenta por pagar ya está cancelada."})
            canc.exigir_permiso(user, canc.PERMISO_PAGOS)
            motivo = canc.motivo_requerido(self.request)
            antes = instance.estatus
            with transaction.atomic():
                instance.estatus = CuentaPorPagar.EstatusCxP.CANCELADA
                instance.save(update_fields=["estatus", "updated_at"])
                canc.registrar_cancelacion(instance, self.request, motivo, antes, {"via": "DELETE"})
            return
        with transaction.atomic():
            canc.auditar_baja(instance, self.request)
            instance.delete()


def _validar_transicion_estatus_cobro_pago(Estatus, anterior, nuevo, documento):
    """Un cobro/pago solo avanza: Borrador -> Aplicado/Cancelado y Aplicado -> Cancelado.

    Regresar de Aplicado a Borrador dejaba los saldos descontados sin documento
    que los respaldara, y un segundo Borrador -> Aplicado los descontaba de nuevo.
    """
    if nuevo == anterior:
        return
    permitidas = {
        Estatus.BORRADOR: {Estatus.APLICADO, Estatus.CANCELADO},
        Estatus.APLICADO: {Estatus.CANCELADO},
    }
    if nuevo not in permitidas.get(anterior, set()):
        raise ValidationError(
            {"estatus": f"No se puede pasar el {documento} de {anterior} a {nuevo}."}
        )


@extend_schema_view(destroy=_DESTROY_CON_MOTIVO)  # #1399
@extend_schema_view(create=extend_schema(parameters=[PARAMETRO_IDEMPOTENCY_KEY]))  # EC-1031
@extend_schema_view(list=extend_schema(  # #1663
    parameters=[_param_ligero("`num_partidas` (entero)", "cobro_detalles")],
    responses=respuesta_listado_paginable("Cobros", CobroLecturaSerializer, CobroLigeraSerializer),
))
class CobroViewSet(BloqueaAlEscribirMixin, ListadoLigeroMixin, ListadoPaginableMixin, AltaIdempotenteMixin, LecturaConDatosPdfMixin, FinanzasBaseViewSet):
    idempotencia_endpoint = "finanzas.cobros"
    idempotencia_documento = "cobro"
    filtros_id = ("cliente", "cuenta_bancaria", "sucursal", "moneda", "factura", "cuenta_por_cobrar")
    codigo_lectura_seccion = "R-CONTABILIDAD-CXC"  # EC-746: CxC y Cobros son una sección
    queryset = Cobro.objects.all()
    serializer_class = CobroSerializer
    serializer_lectura = CobroLecturaSerializer
    serializer_ligero = CobroLigeraSerializer

    def _cobros_visibles(self):
        """Alcance del listado sin sus filtros de ``?``: activos, empresa y sucursal (#753)."""
        user = self.request.user
        qs = super().get_queryset().filter(activo=True)
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return qs.none()
        qs = qs.filter(empresa=empresa)
        return cobros_por_sucursal(qs, user)

    def visibles_para_repetir(self):  # EC-1031
        return self._cobros_visibles()

    def create(self, request, *args, **kwargs):
        response = super().create(request, *args, **kwargs)
        # Fase 1 CxC (1.10, N-18): aviso, nunca bloqueo. También en la repetición con la
        # misma ``Idempotency-Key``. Una consulta; sin referencia de operación, ninguna.
        if 200 <= response.status_code < 300 and isinstance(response.data, dict) and "id" in response.data:
            response.data["posibles_duplicados"] = CobroService.posibles_duplicados(
                self._cobros_visibles(),
                cobro_id=response.data["id"],
                cuenta_bancaria_id=response.data.get("cuenta_bancaria"),
                referencia_operacion=response.data.get("referencia_operacion"),
                total_cobrado=response.data.get("total_cobrado"),
            )
        return response

    def get_queryset(self):
        # Cliente, cuenta (con su moneda, EC-746) y líneas en bloque: antes eran tres
        # consultas por fila del listado. Sólo al leer: en las escrituras ``get_object``
        # no usa esa caché (los servicios releen las líneas) y sería una consulta más.
        qs = self._cobros_visibles()
        if self._es_lectura():
            # EC-904: cada línea con la factura de su CxC (folio) en la misma consulta.
            # EC-874: y la sucursal (``sucursal_nombre``/``sucursal_codigo``).
            # EC-971: ``cancelado_por`` para ``cancelado_por_nombre``.
            # #1552: ``moneda`` para ``moneda_codigo``.
            qs = qs.select_related("cliente", "cuenta_bancaria__moneda", "moneda", "sucursal", "cancelado_por")
            if self._es_listado_ligero():  # #1663: sin las líneas, solo cuántas son
                # EC-1107: y si todas son de facturas PPD, en la misma consulta.
                qs = qs.annotate(num_partidas=_num_partidas(CobroDetalle, "cobro"), facturas_ppd=_facturas_ppd_del_cobro())
            else:
                # EC-1107: cada línea con el método de pago de su factura (columna del pedido
                # por JOIN, misma consulta); ``facturas_ppd`` sale de estas líneas.
                lineas = CobroDetalle.objects.select_related("cxc__factura").annotate(
                    factura_metodo_pago=metodo_pago_de_la_factura_en_consulta("cxc__factura__"))
                qs = qs.prefetch_related(Prefetch("cobro_detalles", queryset=lineas))
        qp = self.request.query_params
        cliente = self.id_filtro("cliente")
        metodo_pago = (qp.get("metodo_pago") or "").strip()
        estatus = _estatus_param(qp, Cobro)
        cuenta_bancaria = self.id_filtro("cuenta_bancaria")
        referencia = (qp.get("referencia_operacion") or qp.get("referencia") or "").strip()
        if cliente is not None:
            qs = qs.filter(cliente_id=cliente)
        if metodo_pago:
            qs = qs.filter(metodo_pago=metodo_pago)
        if estatus:
            qs = qs.filter(estatus__in=estatus)
        if cuenta_bancaria is not None:
            qs = qs.filter(cuenta_bancaria_id=cuenta_bancaria)
        # #1555: se validaban pero no filtraban. Sucursal del cobro (dentro del alcance
        # de ``_cobros_visibles``); moneda guardada del cobro o, sin ella, la de su cuenta
        # (#1552); factura y CxC por ``EXISTS`` sobre las líneas: sin repetir cobros.
        sucursal = self.id_filtro("sucursal")
        moneda = self.id_filtro("moneda")
        factura = self.id_filtro("factura")
        cxc = self.id_filtro("cuenta_por_cobrar")
        if sucursal is not None:
            qs = qs.filter(sucursal_id=sucursal)
        if moneda is not None:
            qs = qs.filter(Q(moneda_id=moneda) | Q(moneda__isnull=True, cuenta_bancaria__moneda_id=moneda))
        if factura is not None:
            qs = qs.filter(Exists(CobroDetalle.objects.filter(cobro=OuterRef("pk"), cxc__factura_id=factura)))
        if cxc is not None:
            qs = qs.filter(Exists(CobroDetalle.objects.filter(cobro=OuterRef("pk"), cxc_id=cxc)))
        if referencia:
            qs = qs.filter(
                Q(referencia_operacion__icontains=referencia) | Q(referencia__icontains=referencia)
            )
        qs = _aplicar_filtros_fecha(qs, qp, fecha_campo="fecha_cobro")
        return _aplicar_ordering(qs, qp, ["-fecha_cobro", "-id"])

    # Mueve CxC, banco y póliza (#581), revisado antes de validar el body (#589).
    mensaje_sin_permiso_escritura = "No tienes permiso para registrar o cancelar cobros."

    @action(detail=False, methods=["get"], url_path="resumen", url_name="resumen")
    def resumen(self, request):
        """Cobros aplicados del periodo por moneda del cobro (EC-746): la guardada o, si es
        ``null``, la de su cuenta bancaria (#1552).

        El ``cobros_periodo`` del dashboard por código de moneda y con el alcance del
        listado (sucursal incluida), para quien sólo tiene ``R-CONTABILIDAD-CXC``. Una
        entrada por cada ``codigo_iso`` (tal cual, sin normalizar) de las monedas de las
        cuentas bancarias de la empresa (activas o no), aunque no tenga cobros: varias
        filas de ``Moneda`` con el mismo código (global y privada) se suman, y entonces
        ``moneda_id`` es ``None``. Por código equivale a la SUMA del dashboard con
        ``?moneda_id=`` sobre cada moneda de ese código. Ignora los filtros del listado.
        Dos consultas como máximo, sin importar cuántos cobros haya: las monedas y el
        agregado, además de las de permisos.
        """
        user = request.user
        fecha_inicio, fecha_fin = _periodo_param(request.query_params)

        # La empresa activa del usuario, superusuario incluido (EC-798); ``?empresa_id=``
        # no se lee (EC-849). Sin empresa no ve nada: monedas y cobros quedan vacíos.
        cobros = self._cobros_visibles()
        empresa = getattr(user, "empresa", None)

        # Código -> ids de ``Moneda`` de las cuentas de la empresa con ese código.
        monedas_por_codigo = {}
        if empresa is not None:
            for moneda_id, codigo in (
                CuentaBancaria.objects.filter(empresa=empresa)
                .exclude(moneda__codigo_iso="")
                .values_list("moneda_id", "moneda__codigo_iso")
                .distinct()
            ):
                monedas_por_codigo.setdefault(codigo, set()).add(moneda_id)
        totales = {}
        if monedas_por_codigo:
            totales = {
                fila["codigo"]: fila
                for fila in cobros.filter(
                    estatus=Cobro.Estatus.APLICADO,
                    fecha_cobro__gte=fecha_inicio,
                    fecha_cobro__lte=fecha_fin,
                )
                .annotate(moneda_efectiva=Cobro.id_moneda_efectiva(), codigo=Cobro.codigo_moneda_efectiva())
                .filter(moneda_efectiva__in=set().union(*monedas_por_codigo.values()))
                .values("codigo")
                .annotate(cantidad=Count("id"), monto_total=Sum("total_cobrado"))
                .order_by()
            }
        por_moneda = []
        for codigo in sorted(monedas_por_codigo):
            ids = monedas_por_codigo[codigo]
            fila = totales.get(codigo, {})
            por_moneda.append({
                "moneda_id": next(iter(ids)) if len(ids) == 1 else None,
                "moneda_codigo": codigo,
                "cantidad": fila.get("cantidad", 0),
                "monto_total": str(_quantize(fila.get("monto_total"))),
            })
        return Response({
            "periodo": {"fecha_inicio": fecha_inicio.isoformat(), "fecha_fin": fecha_fin.isoformat()},
            "por_moneda": por_moneda,
        })

    @transaction.atomic
    def perform_create(self, serializer):
        if serializer.validated_data.get("estatus") == Cobro.Estatus.CANCELADO:  # #578
            raise ValidationError({"estatus": "Un cobro no se crea Cancelado."})
        user = self.request.user
        empresa = _resolve_empresa(user, serializer.validated_data, required=True)
        cliente = serializer.validated_data.get("cliente")
        _validate_fk_empresa(user, cliente, "cliente", empresa)
        cta = serializer.validated_data.get("cuenta_bancaria")
        _validate_fk_empresa(user, cta, "cuenta_bancaria", empresa)
        detalles_data = serializer.validated_data.pop("cobro_detalles", [])
        sucursal = self._sucursal(user, empresa, serializer.validated_data.pop("sucursal", None), detalles_data)
        cobro = serializer.save(empresa=empresa, sucursal=sucursal)
        self._guardar_detalles(cobro, detalles_data)
        if cobro.estatus == Cobro.Estatus.APLICADO:
            CobroService.aplicar_cobro(cobro, user)

    @staticmethod
    def _sucursal(user, empresa, enviada, detalles_data):
        """La de las facturas de las líneas (EC-874), en una sola consulta."""
        cxc_ids = [d["cxc"].pk for d in detalles_data if d.get("cxc") is not None]
        return resolver_sucursal_documento(empresa, enviada, sucursales_de_cxcs(cxc_ids), documento="cobro", user=user)

    @staticmethod
    def _guardar_detalles(cobro, detalles_data):
        """Crea las líneas validando empresa/cliente. El folio se asigna al aplicar (#644)."""
        for d in detalles_data:
            # El campo real de ``CobroDetalle`` es ``cxc``: leer
            # ``cuenta_por_cobrar`` devolvía siempre ``None`` y esta validación no
            # se ejecutaba nunca. Se compara contra la empresa del DOCUMENTO padre
            # y sin excluir al superusuario, porque una línea de otra empresa es
            # incoherente la escriba quien la escriba. ``CobroService`` sólo la
            # cazaba con ``estatus="Aplicado"``; en ``Borrador`` no corre.
            cxc = d.get("cxc")
            if cxc is not None:
                # Las CxC antiguas sin empresa son de la de su factura. EC-1111: y la
                # factura también debe ser de la empresa del cobro; el queryset de ``cxc``
                # (``CobroSerializer.get_fields``) acota sólo por la CxC y ya trae la
                # factura en ``select_related``: sin consultas extra.
                if not cxc.admite_cobro_de_la_empresa(cobro.empresa_id):
                    raise ValidationError(
                        {"cobro_detalles": [CuentaPorCobrar.mensaje_otra_empresa(cxc.pk)]}
                    )
                if cxc.cliente_id != cobro.cliente_id:  # #576
                    raise ValidationError(
                        {"cobro_detalles": [f"La CxC {cxc.pk} es de otro cliente."]}
                    )
            CobroDetalle.objects.create(cobro=cobro, **d)

    @transaction.atomic
    def perform_update(self, serializer):
        user = self.request.user
        _exigir_de_la_empresa_del_usuario(user, serializer.instance.empresa_id)
        # Ya viene bloqueado y releído de ``get_object`` (#575, #1951).
        bloqueado = serializer.instance
        if bloqueado.estatus == Cobro.Estatus.CANCELADO:
            raise ValidationError("No se puede editar un cobro cancelado.")
        # EC-541: en Borrador las líneas se reemplazan completas; Aplicado no las admite (#573).
        detalles_data = serializer.validated_data.pop("cobro_detalles", None)
        if detalles_data is not None and bloqueado.estatus != Cobro.Estatus.BORRADOR:
            raise ValidationError({"cobro_detalles": "Las líneas solo se editan mientras el cobro es Borrador."})
        if bloqueado.estatus == Cobro.Estatus.APLICADO:  # #571: no reaplica saldos/banco/póliza
            cambiados = {
                k for k, v in serializer.validated_data.items()
                if k not in ("estatus", "observaciones", "referencia_operacion") and getattr(bloqueado, k) != v
            }
            if cambiados:
                raise ValidationError({c: "No editable en un cobro Aplicado: cancélalo y captura otro." for c in cambiados})
        anterior_estatus = bloqueado.estatus
        nuevo_estatus = serializer.validated_data.get("estatus", anterior_estatus)
        _validar_transicion_estatus_cobro_pago(Cobro.Estatus, anterior_estatus, nuevo_estatus, "cobro")
        if nuevo_estatus == Cobro.Estatus.CANCELADO:
            canc.exigir_permiso(user, canc.PERMISO_COBROS)
            motivo = canc.motivo_requerido(self.request)
            # El servicio decide qué revertir según el estatus PREVIO: si el
            # ``save()`` ya lo hubiera cambiado, ``cancelar_cobro`` saldría por su
            # guard de idempotencia sin devolver saldos ni banco.
            serializer.validated_data["estatus"] = anterior_estatus
        extra = {}
        if detalles_data is not None:
            # EC-874: líneas nuevas en Borrador → la sucursal se recalcula con ellas.
            extra["sucursal"] = self._sucursal(
                user, bloqueado.empresa_id, serializer.validated_data.pop("sucursal", None), detalles_data,
            )
        cobro = serializer.save(**extra)
        if detalles_data is not None:
            cobro.cobro_detalles.all().delete()  # líneas de Borrador: aún no mueven saldos
            self._guardar_detalles(cobro, detalles_data)
        if nuevo_estatus == Cobro.Estatus.CANCELADO:
            CobroService.cancelar_cobro(cobro, self.request.user)
            canc.registrar_cancelacion(cobro, self.request, motivo, anterior_estatus)
        elif nuevo_estatus == Cobro.Estatus.APLICADO and anterior_estatus != Cobro.Estatus.APLICADO:
            CobroService.aplicar_cobro(cobro, self.request.user)

    def perform_destroy(self, instance):
        user = self.request.user
        _exigir_de_la_empresa_del_usuario(user, instance.empresa_id)
        with transaction.atomic():
            antes = instance.estatus
            if antes == Cobro.Estatus.APLICADO:
                canc.exigir_permiso(user, canc.PERMISO_COBROS)
                motivo = canc.motivo_requerido(self.request)
                CobroService.cancelar_cobro(instance, self.request.user)
                canc.registrar_cancelacion(instance, self.request, motivo, antes, {"via": "DELETE"})
                # #1396: queda Cancelado y visible, como ``POST cancelar/``; ocultarlo
                # o borrarlo perdía el motivo y quién canceló.
                return
            canc.auditar_baja(instance, self.request)
            if instance.movimientos_bancarios.exists():
                # El movimiento bancario es la huella del documento (FK PROTECT):
                # borrar de verdad daba 500. Queda cancelado y fuera del listado.
                instance.activo = False
                instance.save(update_fields=["activo", "updated_at"])
            else:
                instance.delete()

    @extend_schema(request=CancelacionInputSerializer, responses=CobroSerializer)  # #1399
    @action(detail=True, methods=["post"], url_path="cancelar")
    @transaction.atomic
    def cancelar(self, request, pk=None):
        cobro = self.get_object()
        canc.exigir_permiso(request.user, canc.PERMISO_COBROS)
        canc.exigir_no_cancelado(cobro)
        motivo = canc.motivo_requerido(request)
        antes = cobro.estatus
        CobroService.cancelar_cobro(cobro, request.user)
        canc.registrar_cancelacion(cobro, request, motivo, antes)
        return Response(CobroSerializer(cobro).data)

    @action(detail=True, methods=["post"], url_path="timbrar-rep", url_name="timbrar-rep")
    def timbrar_rep(self, request, pk=None):
        """Timbra el complemento de pago (REP) del cobro con Facturama."""
        cobro = self.get_object()  # otra empresa -> 404; sin E-FIN-FACTURAS ya es 403 (check_permissions)
        FacturaTimbradoService.timbrar_rep(cobro)
        return Response(CobroSerializer(cobro).data)

    @action(detail=True, methods=["get"], url_path="rep", url_name="rep")
    def rep(self, request, pk=None):
        """XML o PDF del REP timbrado (``?formato=xml|pdf``, pdf por defecto), en el base64
        de Facturama (``Content``/``ContentType``). Sin permiso de Facturama: basta poder
        ver el cobro (otra empresa -> 404)."""
        cobro = self.get_object()
        formato = (request.query_params.get("formato") or "pdf").lower()
        if formato not in ("pdf", "xml"):
            raise ValidationError({"formato": "Usa pdf o xml."})
        if not cobro.rep_uuid or not cobro.rep_facturama_id:
            raise ValidationError({"rep": "El cobro no tiene un REP timbrado."})
        try:
            return Response(FacturamaService().get_cfdi_file(formato, "issued", cobro.rep_facturama_id))
        except FacturamaAPIException as exc:
            return Response({"rep": f"Facturama no entregó el archivo: {exc.message}"}, status=status.HTTP_502_BAD_GATEWAY)

    @extend_schema(request=CancelacionRepInputSerializer, responses=CobroSerializer)  # #1399
    @action(detail=True, methods=["post"], url_path="cancelar-rep", url_name="cancelar-rep")
    def cancelar_rep(self, request, pk=None):
        """Cancela el REP del cobro ante el SAT (Facturama) con ``motivo_sat`` 02 o 03 (EC-806)."""
        cobro = self.get_object()  # otra empresa -> 404; sin E-FIN-FACTURAS ya es 403 (check_permissions)
        canc.exigir_permiso(request.user, canc.PERMISO_COBROS)
        motivo = canc.motivo_requerido(request)
        # #1399: el motivo también queda en el cobro, como el del CFDI de una factura.
        FacturaTimbradoService.cancelar_rep(
            cobro, request.data.get("motivo_sat"), nota=f"REP cancelado ante el SAT: {motivo}")
        canc.auditar_evento(cobro, request, "CANCELAR_REP", {
            "rep_uuid": getattr(cobro, "rep_uuid", None),
            "motivo_sat": request.data.get("motivo_sat"), "motivo": motivo})
        return Response(CobroSerializer(cobro).data)


@extend_schema_view(destroy=_DESTROY_CON_MOTIVO, create=extend_schema(parameters=[PARAMETRO_IDEMPOTENCY_KEY]))  # #1399, EC-1031
@extend_schema_view(list=extend_schema(  # #1663
    parameters=[_param_ligero("`num_partidas` (entero)", "pago_detalles")],
    responses=respuesta_listado_paginable("Pagos", PagoLecturaSerializer, PagoLigeraSerializer),
))
class PagoViewSet(BloqueaAlEscribirMixin, ListadoLigeroMixin, ListadoPaginableMixin, AltaIdempotenteMixin, LecturaConDatosPdfMixin, FinanzasBaseViewSet):
    idempotencia_endpoint = "finanzas.pagos"
    idempotencia_documento = "pago"
    filtros_id = ("proveedor", "cuenta_bancaria")
    queryset = Pago.objects.all()
    serializer_class = PagoSerializer
    serializer_lectura = PagoLecturaSerializer
    serializer_ligero = PagoLigeraSerializer

    def _pagos_visibles(self):
        """Alcance sin los filtros de ``?``: activos y de la empresa activa, sin acotar por
        sucursal (como el listado y el detalle de siempre)."""
        empresa = getattr(self.request.user, "empresa", None)
        qs = super().get_queryset().filter(activo=True)
        return qs.filter(empresa=empresa) if empresa else qs.none()

    def visibles_para_repetir(self):  # EC-1031
        return self._pagos_visibles()

    def get_queryset(self):
        qp = self.request.query_params
        # Las fechas se validan aun sin empresa (EC-1016): sobre ``none()`` también.
        qs = _aplicar_filtros_fecha(self._pagos_visibles(), qp, fecha_campo="fecha_pago")
        if not getattr(self.request.user, "empresa", None):
            return qs  # vacío, sin validar los demás filtros (como antes)
        if self._es_lectura():
            # EC-904: proveedor, cuenta (con su moneda) y líneas (con el folio de su
            # factura de proveedor) en bloque; antes eran ~3 consultas por fila del
            # listado. Sólo al leer, como en ``CobroViewSet``.
            # EC-874: y la sucursal (``sucursal_nombre``/``sucursal_codigo``).
            # EC-971: ``cancelado_por`` para ``cancelado_por_nombre``.
            qs = qs.select_related("proveedor", "cuenta_bancaria__moneda", "sucursal", "cancelado_por")
            if self._es_listado_ligero():  # #1663: sin las líneas, solo cuántas son
                qs = qs.annotate(num_partidas=_num_partidas(PagoDetalle, "pago"))
            else:
                qs = qs.prefetch_related(
                    # Sin el PDF adjunto de la factura de proveedor (``bytea``, hasta 10 MB
                    # por línea): la línea sólo publica su folio (EC-1025), igual que CxP.
                    Prefetch("pago_detalles", queryset=PagoDetalle.objects.select_related(
                        "cxp__factura_proveedor").defer("cxp__factura_proveedor__pdf_adjunto"))
                )
        proveedor = self.id_filtro("proveedor")
        metodo_pago = (qp.get("metodo_pago") or "").strip()
        estatus = _estatus_param(qp, Pago)
        cuenta_bancaria = self.id_filtro("cuenta_bancaria")
        referencia = (qp.get("referencia_operacion") or qp.get("referencia") or "").strip()
        if proveedor is not None:
            qs = qs.filter(proveedor_id=proveedor)
        if metodo_pago:
            qs = qs.filter(metodo_pago=metodo_pago)
        if estatus:
            qs = qs.filter(estatus__in=estatus)
        if cuenta_bancaria is not None:
            qs = qs.filter(cuenta_bancaria_id=cuenta_bancaria)
        if referencia:
            qs = qs.filter(
                Q(referencia_operacion__icontains=referencia) | Q(referencia__icontains=referencia)
            )
        return _aplicar_ordering(qs, qp, ["-fecha_pago", "-id"])

    @transaction.atomic
    def perform_create(self, serializer):
        user = self.request.user
        empresa = _resolve_empresa(user, serializer.validated_data, required=True)
        proveedor = serializer.validated_data.get("proveedor")
        _validate_fk_empresa(user, proveedor, "proveedor", empresa)
        cta = serializer.validated_data.get("cuenta_bancaria")
        _validate_fk_empresa(user, cta, "cuenta_bancaria", empresa)
        detalles_data = serializer.validated_data.pop("pago_detalles", [])
        # Que cada CxP sea de la empresa lo impone el queryset de ``pago_detalles.cxp``
        # del serializer (EC-874: una ajena responde como un id inexistente);
        # ``PagoService`` lo repite al aplicar.
        cxp_ids = [d["cxp"].pk for d in detalles_data if d.get("cxp") is not None]
        # EC-874: la de las facturas de proveedor de las líneas, en una consulta. Sin
        # ``user``: los pagos van por empresa, como las CxP.
        sucursal = resolver_sucursal_documento(
            empresa, serializer.validated_data.pop("sucursal", None), sucursales_de_cxps(cxp_ids), documento="pago",
        )
        pago = serializer.save(empresa=empresa, sucursal=sucursal)
        for d in detalles_data:
            PagoDetalle.objects.create(pago=pago, **d)
        if pago.estatus == Pago.Estatus.APLICADO:
            PagoService.aplicar_pago(pago, user)

    @transaction.atomic
    def perform_update(self, serializer):
        user = self.request.user
        _exigir_de_la_empresa_del_usuario(user, serializer.instance.empresa_id)
        if serializer.instance.estatus == Pago.Estatus.CANCELADO:
            raise ValidationError("No se puede editar un pago cancelado.")
        anterior_estatus = serializer.instance.estatus
        nuevo_estatus = serializer.validated_data.get("estatus", anterior_estatus)
        _validar_transicion_estatus_cobro_pago(Pago.Estatus, anterior_estatus, nuevo_estatus, "pago")
        if nuevo_estatus == Pago.Estatus.CANCELADO:
            canc.exigir_permiso(user, canc.PERMISO_PAGOS)
            motivo = canc.motivo_requerido(self.request)
            # Ver ``CobroViewSet.perform_update``: el servicio necesita el estatus previo.
            serializer.validated_data["estatus"] = anterior_estatus
        pago = serializer.save()
        if nuevo_estatus == Pago.Estatus.CANCELADO:
            PagoService.cancelar_pago(pago, self.request.user)
            canc.registrar_cancelacion(pago, self.request, motivo, anterior_estatus)
        elif nuevo_estatus == Pago.Estatus.APLICADO and anterior_estatus != Pago.Estatus.APLICADO:
            PagoService.aplicar_pago(pago, self.request.user)

    def perform_destroy(self, instance):
        user = self.request.user
        _exigir_de_la_empresa_del_usuario(user, instance.empresa_id)
        with transaction.atomic():
            antes = instance.estatus
            if antes == Pago.Estatus.APLICADO:
                canc.exigir_permiso(user, canc.PERMISO_PAGOS)
                motivo = canc.motivo_requerido(self.request)
                PagoService.cancelar_pago(instance, self.request.user)
                canc.registrar_cancelacion(instance, self.request, motivo, antes, {"via": "DELETE"})
                # #1396: queda Cancelado y visible, como ``POST cancelar/``; ocultarlo
                # o borrarlo perdía el motivo y quién canceló.
                return
            canc.auditar_baja(instance, self.request)
            if instance.movimientos_bancarios.exists():
                # El movimiento bancario es la huella del documento (FK PROTECT):
                # borrar de verdad daba 500. Queda cancelado y fuera del listado.
                instance.activo = False
                instance.save(update_fields=["activo", "updated_at"])
            else:
                instance.delete()

    @extend_schema(request=CancelacionInputSerializer, responses=PagoSerializer)  # #1399
    @action(detail=True, methods=["post"], url_path="cancelar")
    @transaction.atomic
    def cancelar(self, request, pk=None):
        pago = self.get_object()
        canc.exigir_permiso(request.user, canc.PERMISO_PAGOS)
        canc.exigir_no_cancelado(pago)
        motivo = canc.motivo_requerido(request)
        antes = pago.estatus
        PagoService.cancelar_pago(pago, request.user)
        canc.registrar_cancelacion(pago, request, motivo, antes)
        return Response(PagoSerializer(pago).data)


@extend_schema_view(destroy=_DESTROY_CON_MOTIVO)  # #1399
class MovimientoBancarioViewSet(ListadoPaginableMixin, FinanzasBaseViewSet):
    filtros_id = ("cuenta_bancaria", "cobro", "pago")
    queryset = MovimientoBancario.objects.all()
    serializer_class = MovimientoBancarioSerializer

    def get_queryset(self):
        user = self.request.user
        qp = self.request.query_params
        qs = _aplicar_filtros_fecha(MovimientoBancario.objects.all(), qp, fecha_campo="fecha")
        empresa = getattr(user, "empresa", None)
        if empresa is None:
            return MovimientoBancario.objects.none()
        # EC-971: ``cancelado_por`` para ``cancelado_por_nombre``, sin consulta por fila.
        qs = qs.filter(cuenta_bancaria__empresa=empresa).select_related("cuenta_bancaria", "cancelado_por")
        cuenta_bancaria = self.id_filtro("cuenta_bancaria")
        tipo_movimiento = (qp.get("tipo_movimiento") or "").strip()
        estatus = _estatus_param(qp, MovimientoBancario)
        origen = (qp.get("origen") or "").strip()
        concepto = (qp.get("concepto") or "").strip()
        referencia = (qp.get("referencia") or "").strip()
        cobro = self.id_filtro("cobro")
        pago = self.id_filtro("pago")
        if cuenta_bancaria is not None:
            qs = qs.filter(cuenta_bancaria_id=cuenta_bancaria)
        if tipo_movimiento:
            qs = qs.filter(tipo_movimiento=tipo_movimiento)
        if estatus:
            qs = qs.filter(estatus__in=estatus)
        if origen:
            qs = qs.filter(origen=origen)
        if concepto:
            qs = qs.filter(concepto__icontains=concepto)
        if referencia:
            qs = qs.filter(referencia__icontains=referencia)
        if cobro is not None:
            qs = qs.filter(cobro_id=cobro)
        if pago is not None:
            qs = qs.filter(pago_id=pago)
        return _aplicar_ordering(qs, qp, ["-fecha", "-id"])

    @transaction.atomic
    def perform_create(self, serializer):
        user = self.request.user
        cta = serializer.validated_data.get("cuenta_bancaria")
        if cta is None:
            raise ValidationError({"cuenta_bancaria": "Requerida."})
        user_emp = getattr(user, "empresa", None)
        if user_emp is None:
            raise PermissionDenied("Usuario sin empresa.")
        # Falla cerrado: una cuenta sin empresa tampoco es de ésta (EC-846).
        if cta.empresa_id != user_emp.pk:
            raise PermissionDenied()
        movimiento = serializer.save()
        MovimientoBancarioService.registrar_movimiento(
            movimiento, empresa_id=cta.empresa_id, usuario=user
        )

    @transaction.atomic
    def perform_update(self, serializer):
        user = self.request.user
        _exigir_de_la_empresa_del_usuario(user, _attr_chain(serializer.instance, "cuenta_bancaria", "empresa_id"))
        raise ValidationError(
            "Los movimientos bancarios generados por cobros/pagos no se deben editar directamente."
        )

    @transaction.atomic
    def perform_destroy(self, instance):
        user = self.request.user
        _exigir_de_la_empresa_del_usuario(user, _attr_chain(instance, "cuenta_bancaria", "empresa_id"))
        # Ya no se borra: queda CANCELADO con motivo (el saldo se revierte igual).
        if instance.estatus == MovimientoBancario.Estatus.CANCELADO:
            raise ValidationError({"estatus": "El movimiento ya está cancelado."})
        canc.exigir_permiso(user, canc.PERMISO_BANCOS)
        motivo = canc.motivo_requerido(self.request)
        antes = instance.estatus
        MovimientoBancarioService.revertir_movimiento(instance, user)
        canc.registrar_cancelacion(instance, self.request, motivo, antes, {"via": "DELETE"})

    @extend_schema(request=CancelacionInputSerializer, responses=MovimientoBancarioSerializer)  # #1399
    @action(detail=True, methods=["post"], url_path="cancelar")
    def cancelar(self, request, pk=None):
        mb = self.get_object()
        canc.exigir_permiso(request.user, canc.PERMISO_BANCOS)
        if mb.estatus == MovimientoBancario.Estatus.CANCELADO:
            raise ValidationError({"estatus": "El movimiento ya está cancelado."})
        motivo = canc.motivo_requerido(request)
        antes = mb.estatus
        with transaction.atomic():
            MovimientoBancarioService.revertir_movimiento(mb, request.user)
            canc.registrar_cancelacion(mb, request, motivo, antes)
        return Response(MovimientoBancarioSerializer(mb).data)


class ConciliacionBancariaViewSet(ListadoPaginableMixin, FinanzasBaseViewSet):
    filtros_id = ("cuenta_bancaria",)
    queryset = ConciliacionBancaria.objects.all()
    serializer_class = ConciliacionBancariaSerializer

    # Preparar, cerrar y cancelar cambian el estatus de los movimientos del banco (#827).
    mensaje_sin_permiso_escritura = "No tienes permiso para conciliar cuentas bancarias."

    def get_queryset(self):
        user = self.request.user
        qp = self.request.query_params
        # #1580: mismas reglas que ``_aplicar_filtros_fecha`` (EC-1016): mal formada o rango
        # invertido → 400, también sin empresa. No se usa tal cual porque aquí el rango se
        # traslapa con el periodo de la conciliación (dos campos).
        fi = _fecha_param(qp, "fecha_inicio", "fecha_desde", None)
        ff = _fecha_param(qp, "fecha_fin", "fecha_hasta", None)
        _exigir_rango(fi, ff)
        empresa = getattr(user, "empresa", None)
        if empresa is None:
            return ConciliacionBancaria.objects.none()
        # EC-971: ``cancelado_por`` para ``cancelado_por_nombre`` y ``cuenta_bancaria`` para
        # ``cuenta_bancaria_alias``, sin consulta por fila.
        qs = ConciliacionBancaria.objects.filter(cuenta_bancaria__empresa=empresa).select_related(
            "cuenta_bancaria", "cancelado_por"
        )
        cuenta_bancaria = self.id_filtro("cuenta_bancaria")
        estatus = _estatus_param(qp, ConciliacionBancaria)
        if cuenta_bancaria is not None:
            qs = qs.filter(cuenta_bancaria_id=cuenta_bancaria)
        if estatus:
            qs = qs.filter(estatus__in=estatus)
        # #1581: una fecha del periodo en NULL es un extremo abierto; antes la comparación
        # con NULL sacaba la conciliación del listado en cuanto se filtraba por fechas.
        if fi:
            qs = qs.filter(Q(fecha_final__gte=fi) | Q(fecha_final__isnull=True))
        if ff:
            qs = qs.filter(Q(fecha_inicio__lte=ff) | Q(fecha_inicio__isnull=True))
        return _aplicar_ordering(qs, qp, ["-fecha_final", "-id"])

    @transaction.atomic
    def perform_create(self, serializer):
        user = self.request.user
        cta = serializer.validated_data.get("cuenta_bancaria")
        if cta is None:
            raise ValidationError({"cuenta_bancaria": "Requerida."})
        user_emp = getattr(user, "empresa", None)
        if user_emp is None:
            raise PermissionDenied("Usuario sin empresa.")
        if cta.empresa_id != user_emp.pk:
            raise ValidationError({"cuenta_bancaria": "Cuenta no pertenece a la empresa."})
        serializer.save()

    def perform_update(self, serializer):
        user = self.request.user
        _exigir_de_la_empresa_del_usuario(user, _attr_chain(serializer.instance, "cuenta_bancaria", "empresa_id"))
        if serializer.instance.estatus == ConciliacionBancaria.Estatus.CERRADA:
            raise ValidationError("No se puede editar una conciliación cerrada.")
        serializer.save()

    def perform_destroy(self, instance):
        user = self.request.user
        _exigir_de_la_empresa_del_usuario(user, _attr_chain(instance, "cuenta_bancaria", "empresa_id"))
        if instance.estatus == ConciliacionBancaria.Estatus.CERRADA:
            raise ValidationError("No se puede eliminar una conciliación cerrada. Cancelela primero.")
        with transaction.atomic():
            canc.auditar_baja(instance, self.request)
            instance.delete()

    @action(detail=False, methods=["post"], url_path="preparar")
    def preparar(self, request):
        s = ConciliacionPrepararInputSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        user = request.user
        data = s.validated_data
        empresa = getattr(user, "empresa", None)
        if empresa is None:
            raise PermissionDenied("Usuario sin empresa.")
        cta = CuentaBancaria.objects.filter(pk=data["cuenta_bancaria"], empresa=empresa).first()
        if cta is None:
            raise ValidationError({"cuenta_bancaria": "Cuenta no pertenece a la empresa."})
        resultado = ConciliacionService.preparar_conciliacion(
            empresa=empresa,
            cuenta_bancaria_id=data["cuenta_bancaria"],
            fecha_inicio=data.get("fecha_inicio"),
            fecha_final=data.get("fecha_final"),
            saldo_estado_cuenta=data.get("saldo_estado_cuenta") or Decimal("0.00"),
        )
        return Response(resultado, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"], url_path="cerrar")
    def cerrar(self, request, pk=None):
        conciliacion = self.get_object()
        user = request.user
        _exigir_de_la_empresa_del_usuario(user, _attr_chain(conciliacion, "cuenta_bancaria", "empresa_id"))
        with transaction.atomic():
            ConciliacionService.cerrar_conciliacion(conciliacion)
        return Response(ConciliacionBancariaSerializer(conciliacion).data)

    @extend_schema(request=CancelacionInputSerializer, responses=ConciliacionBancariaSerializer)  # #1399
    @action(detail=True, methods=["post"], url_path="cancelar")
    def cancelar(self, request, pk=None):
        conciliacion = self.get_object()
        canc.exigir_permiso(request.user, canc.PERMISO_BANCOS)
        if conciliacion.estatus == ConciliacionBancaria.Estatus.CANCELADA:
            raise ValidationError({"estatus": "La conciliación ya está cancelada."})
        motivo = canc.motivo_requerido(request)
        antes = conciliacion.estatus
        with transaction.atomic():
            conciliacion = ConciliacionService.cancelar_conciliacion(conciliacion)
            canc.registrar_cancelacion(conciliacion, request, motivo, antes)
        return Response(ConciliacionBancariaSerializer(conciliacion).data)


# Ciclo de vida del estatus de una nota de crédito, como pares
# (actual, solicitado) que ``perform_update`` acepta. Sólo hay uno: emitir un
# borrador. El resto de los movimientos no son ediciones de un campo:
#
#   - crear en Borrador o en Emitida  -> ``perform_create``
#   - Emitida -> Cancelada            -> acción ``cancelar``, que es la única
#     que devuelve el importe acreditado a la cuenta por cobrar
#
# ``estatus`` es escribible (el serializer declara ``fields = "__all__"``) y
# ``perform_update`` sólo bloqueaba editar una nota ya Cancelada, así que dos
# rutas secuenciales corrompían el saldo: bajar una Emitida a Borrador no
# revertía la CxC y la siguiente emisión volvía a descontar el total, y un
# ``PATCH estatus="Cancelada"`` cancelaba sin devolver nada y dejaba la nota
# inservible (ya no se puede editar por cancelada, y la acción ``cancelar`` sale
# por su guard). Un cambio de estatus fuera de esta tabla es ahora un 400.
TRANSICIONES_ESTATUS_NOTA_CREDITO = frozenset(
    {
        (NotaCredito.Estatus.BORRADOR, NotaCredito.Estatus.EMITIDA),
    }
)


def _mensaje_transicion_invalida(anterior, solicitado):
    """Motivo accionable del rechazo, en términos del saldo de la CxC."""
    if solicitado == NotaCredito.Estatus.CANCELADA:
        return (
            "Una nota de crédito no se cancela editando su estatus: usa la "
            "acción cancelar (POST /notas-credito/{id}/cancelar/), que además "
            "devuelve el importe acreditado al saldo de la cuenta por cobrar."
        )
    if anterior == NotaCredito.Estatus.EMITIDA:
        return (
            "Una nota de crédito emitida no puede regresar a Borrador: su "
            "importe ya se aplicó a la cuenta por cobrar. Cancélala para "
            "devolver el saldo."
        )
    return (
        f"Transición de estatus no permitida: de {anterior} a {solicitado}."
    )


CAMPOS_EDITABLES_NOTA_EMITIDA = {"observaciones", "estatus"}


class TimbradoNotaCreditoFallido(ValidationError):
    """400 del timbrado fallido al emitir: el error y ``nota_credito`` con cómo quedó (#724).
    ``ValidationError`` convierte a texto todo valor anidado; ``nota_credito`` se agrega
    después para que ``id`` llegue como entero."""

    def __init__(self, error, nota):
        super().__init__(get_error_detail(error))
        self.detail["nota_credito"] = {"id": nota.pk, "estatus": nota.estatus}


@extend_schema_view(
    list=extend_schema(  # #1663
        parameters=[_param_ligero("`num_partidas` (entero)", "nota_credito_detalles")],
        responses=respuesta_listado_paginable("NotasCredito", NotaCreditoListSerializer, NotaCreditoLigeraSerializer),
    ),
    create=extend_schema(parameters=[PARAMETRO_IDEMPOTENCY_KEY]),
)
class NotaCreditoViewSet(AltaIdempotenteMixin, ListadoLigeroMixin, ListadoPaginableMixin, LecturaConDatosPdfMixin, FinanzasBaseViewSet):
    filtros_id = ("cliente", "factura")
    queryset = NotaCredito.objects.all()
    serializer_class = NotaCreditoSerializer
    serializer_lectura = NotaCreditoLecturaSerializer
    serializer_ligero = NotaCreditoLigeraSerializer
    # Auditoría 14 dic 2026: un doble envío o un reintento tras un timeout creaba otra nota y
    # bajaba la CxC dos veces. ``Idempotency-Key`` opcional, como cobros y facturas (EC-1031).
    # El timbrado va DESPUÉS de la transacción de la clave (``create``): la reserva
    # ``cfdi_pendiente`` debe quedar confirmada antes de llamar a Facturama (#601).
    idempotencia_endpoint = "finanzas.notas-credito"
    idempotencia_documento = "nota de crédito"
    idempotencia_femenino = True
    idempotencia_campo_empresa = "factura__empresa_id"  # la nota no tiene empresa propia

    # Crear, editar, borrar, emitir y cancelar mueven la CxC y la póliza (#752).
    mensaje_sin_permiso_escritura = "No tienes permiso para registrar o cancelar notas de crédito."

    def get_serializer_class(self):
        # Ligero lo resuelve ``ListadoLigeroMixin`` (#1663); el resto del listado lleva vendedor.
        if self.action == "list" and not self._es_listado_ligero():
            return NotaCreditoListSerializer
        return super().get_serializer_class()

    def get_queryset(self):
        user = self.request.user
        empresa = getattr(user, "empresa", None)
        qp = self.request.query_params
        # EC-1016: solo en el listado y validado antes de mirar la empresa.
        vendedor_id = entero_estricto(qp.get("vendedor"), "vendedor") if self.action == "list" else None
        cliente_id = _cliente_param(qp)
        qs = _aplicar_filtros_fecha(NotaCredito.objects.all(), qp, fecha_campo="fecha_emision")
        if empresa is None:
            return NotaCredito.objects.none()
        qs = qs.filter(factura__empresa=empresa)
        qs = por_sucursal(qs, user, "factura__sucursal")
        if self.action == "list":
            qs = anotar_vendedor(qs, prefijo="factura__")
        if vendedor_id is not None:
            qs = filtrar_por_vendedor(qs, vendedor_id, prefijo="factura__")
        if self._es_lectura():
            # EC-904: cliente, factura (moneda) y líneas con su renglón de factura en
            # bloque. Antes el listado hacía ~3 consultas por nota.
            # EC-971: ``cancelado_por`` para ``cancelado_por_nombre``.
            qs = qs.select_related("cliente", "factura__moneda", "cancelado_por")
            if self._es_listado_ligero():  # #1663: sin las líneas, solo cuántas son
                qs = qs.annotate(num_partidas=_num_partidas(NotaCreditoDetalle, "nota_credito"))
            else:
                qs = qs.prefetch_related(
                    Prefetch(
                        "nota_credito_detalles",
                        queryset=NotaCreditoDetalle.objects.select_related(
                            "factura_detalle__producto",
                            "factura_detalle__pedido_servicio_extra",
                            "factura_detalle__pedido_detalle_talla__talla",
                        ),
                    )
                )
        estatus = _estatus_param(qp, NotaCredito)
        folio = (qp.get("folio") or "").strip()
        factura = self.id_filtro("factura")
        motivo = (qp.get("motivo") or "").strip()
        if cliente_id is not None:
            qs = qs.filter(cliente_id=cliente_id)
        if estatus:
            qs = qs.filter(estatus__in=estatus)
        if folio:
            qs = qs.filter(folio__icontains=folio)
        if factura is not None:
            qs = qs.filter(factura_id=factura)
        # #1397: sólo en el listado; en DELETE y ``cancelar/`` ``?motivo=`` es el de la cancelación.
        if motivo and self.action == "list":
            qs = qs.filter(motivo__icontains=motivo)
        return _aplicar_ordering(qs, qp, ["-fecha_emision", "-id"])

    def visibles_para_repetir(self):
        """El alcance de ``GET {id}/`` (empresa y sucursal de su factura), sin los filtros del listado."""
        user = self.request.user
        empresa = getattr(user, "empresa", None)
        if empresa is None:
            return NotaCredito.objects.none()
        return por_sucursal(NotaCredito.objects.filter(factura__empresa=empresa), user, "factura__sucursal")

    def respuesta_repetida(self, instancia):
        # Lo que el alta original dejó pendiente (timbre o póliza) se termina al salir de la
        # transacción de la clave, en ``create``.
        self._nota_por_completar = instancia
        return super().respuesta_repetida(instancia)

    def create(self, request, *args, **kwargs):
        self._nota_por_completar = None
        response = super().create(request, *args, **kwargs)
        nota = self._nota_por_completar
        if nota is not None and response.status_code < 400:
            self._completar_emision(nota, request.user)
            response.data = NotaCreditoSerializer(nota, context=self.get_serializer_context()).data
        return response

    def _completar_emision(self, nota, user):
        """Lo que la emisión hace fuera de la transacción del alta: timbrar y generar la póliza.

        Lo llama el alta y también su repetición con la misma ``Idempotency-Key``. Si el alta se
        interrumpió después de aplicar la nota (proceso caído, timeout de la plataforma), el
        reintento termina ESA nota, sin crear otra ni volver a descontar la CxC, y sin timbrar a
        ciegas: la reserva ``cfdi_pendiente`` se confirma antes de llamar a Facturama, así que
        una nota Emitida sin CFDI y sin reserva nunca llegó a Facturama.

        - Sin CFDI ni reserva: se timbra (``_timbrar_al_emitir``). Sin Facturama en la empresa
          no hay nada que hacer: la póliza se generó al aplicarla.
        - Con CFDI o con reserva: no se vuelve a timbrar; falta, si acaso, la póliza (el motor
          regresa la existente). La reserva se resuelve con ``conciliar-cfdi/``. Si la reserva es
          de la petición original y Facturama todavía puede contestarle, responde la nota como
          está, sin póliza: la original la genera o deshace la emisión (``_generar_poliza``).
        - Cancelada o Borrador: nada.
        """
        nota.refresh_from_db()
        if nota.estatus != NotaCredito.Estatus.EMITIDA:
            return
        if not (nota.cfdi_uuid or nota.cfdi_pendiente):
            if self._exigir_permiso_timbrar(nota.factura, user):
                self._timbrar_al_emitir(nota, user, desde_borrador=False)
            return
        try:
            self._generar_poliza(nota, user, reserva_propia=False)
        except ErrorDeNegocio as exc:
            raise TimbradoNotaCreditoFallido(exc, nota)

    @staticmethod
    def _generar_poliza(nota, user, reserva_propia):
        """Póliza de una nota Emitida con CFDI o con reserva (#749), con la fila de la nota bloqueada.

        Cancelar la nota o regresarla a Borrador también la bloquean primero: si se adelantaron,
        aquí ya no se genera nada; si no, esperan y la contrapóliza encuentra esta póliza. Sin el
        bloqueo, la póliza de un reintento podía confirmarse después de la cancelación y quedar
        sin contrapóliza.

        ``reserva_propia``: la reserva ``cfdi_pendiente`` es de esta petición y su llamada a
        Facturama ya terminó. Si no, mientras Facturama todavía pueda contestarle a la petición
        que reservó (``timbrado_en_curso``) no se genera: esa petición genera la póliza con el
        timbre o, con un rechazo, cancela la nota o la regresa a Borrador sin póliza (#723).
        """
        with transaction.atomic():
            actual = NotaCredito.objects.select_for_update(of=("self",)).select_related(
                "factura", "cliente",
            ).get(pk=nota.pk)
            if actual.estatus != NotaCredito.Estatus.EMITIDA or not (actual.cfdi_uuid or actual.cfdi_pendiente):
                return None
            if not reserva_propia and timbrado_en_curso(actual):
                return None
            return NotaCreditoPolizaService.generar(actual, user)

    def perform_create(self, serializer):
        user = self.request.user
        factura = serializer.validated_data.get("factura")
        cliente = serializer.validated_data.get("cliente")
        user_emp = getattr(user, "empresa", None)
        if user_emp is None:
            raise PermissionDenied("Usuario sin empresa.")
        # Un FK sin empresa tampoco es de ésta (EC-846).
        if factura and factura.empresa_id != user_emp.pk:
            raise ValidationError({"factura": "Factura no pertenece a la empresa."})
        if cliente and cliente.empresa_id != user_emp.pk:
            raise ValidationError({"cliente": "Cliente no pertenece a la empresa."})
        exigir_factura_visible(user, factura)
        detalles_data = serializer.validated_data.pop("nota_credito_detalles", [])
        for detalle_data in detalles_data:
            factura_detalle = detalle_data.get("factura_detalle")
            if factura_detalle is not None and factura_detalle.factura_id != factura.pk:
                raise ValidationError({"factura_detalle": "Detalle de factura no corresponde a la factura de la nota."})
        emite = serializer.validated_data.get("estatus") == NotaCredito.Estatus.EMITIDA
        self._validar_importes(serializer.validated_data, None, emite)
        timbra = emite and self._exigir_permiso_timbrar(factura, user)
        # Emitida: se guarda y aplica con la CxC bloqueada (valida saldo) y SOLO después se timbra,
        # con la reserva ``cfdi_pendiente`` de ``timbrar/`` (#613). El timbre lo hace ``create``
        # al salir de esta transacción y de la de ``Idempotency-Key``.
        with transaction.atomic():
            # Dos altas con el mismo folio se forman en su candado: la segunda ve a la primera.
            NotaCreditoService.reservar_folio(factura.empresa_id, serializer.validated_data.get("folio"))
            nota = serializer.save()
            for detalle_data in detalles_data:
                NotaCreditoDetalle.objects.create(nota_credito=nota, **detalle_data)
            if emite:
                self._aplicar(nota, user, timbra)
        if timbra:
            self._nota_por_completar = nota

    @staticmethod
    def _validar_importes(datos, nota, emite):
        """Valida los importes (``validar_importes_nota_credito``) al crear, al emitir o
        cuando la petición cambia alguno; lo que el cuerpo no trae se toma de ``nota``, la
        fila ya bloqueada. Reenviar los mismos valores o solo ``estatus`` no revalida
        (#1619): una nota anterior a #1549 que no cuadra sigue admitiendo
        ``observaciones``."""
        cambia = nota is None or any(c in datos and datos[c] != getattr(nota, c) for c in IMPORTES_NOTA_CREDITO)
        if cambia or emite:
            validar_importes_nota_credito(
                *(datos[c] if c in datos else getattr(nota, c, 0) for c in IMPORTES_NOTA_CREDITO), emite=emite,
            )

    @staticmethod
    def _exigir_permiso_timbrar(factura, user):
        """``True`` si emitir esta nota timbra CFDI; exige el mismo permiso que ``timbrar/`` (#725)."""
        if factura is None or not empresa_usa_facturama(factura.empresa):
            return False
        if not user.tiene_permiso(PERMISO_CANCELAR_FACTURA):
            raise PermissionDenied("No tienes permiso para timbrar la nota de crédito.")
        return True

    @staticmethod
    def _aplicar(nota, user, timbra):
        """Aplica a la CxC. Si se va a timbrar, valida el CFDI y la póliza aquí, dentro de la
        transacción: si falta un dato fiscal o contable no se guarda nada (#722, #749). La
        póliza se genera después del timbre. El folio (de la serie de notas de crédito si no
        trae) se fija antes: lo llevan el CFDI y la póliza."""
        NotaCreditoService.asignar_folio(nota)
        NotaCreditoService.aplicar_nota_credito(nota, user, poliza=not timbra)
        if timbra:
            FacturaTimbradoService.preparar_nota(nota)
            NotaCreditoPolizaService.validar(nota)

    @staticmethod
    def _timbrar_al_emitir(nota, user, desde_borrador):
        """Timbra la nota recién emitida y responde siempre con cómo quedó (#724).

        - Facturama la rechaza (sin CFDI ni reserva): un Borrador vuelve a Borrador (#723)
          y un POST se cancela.
        - Otra petición cambió la nota entre la emisión y el timbre y el segundo
          ``preparar`` falla (#751): se decide con la nota releída, igual que un rechazo.
        - Con CFDI o con timbrado sin confirmar, se genera la póliza; si aun así falla,
          el 400 lo dice junto con la nota (#749).
        - Otra petición timbró o reservó primero (el reintento con la misma ``Idempotency-Key``
          llegó a la vez): ``preparar`` falla sin reservar. Esa petición decide; ésta responde la
          nota como está, sin error, y la póliza solo si Facturama ya no le puede contestar a la
          otra (``_generar_poliza``).
        """
        reserva_propia = False
        try:
            error = FacturaTimbradoService._timbrar_nota(nota)
            reserva_propia = True  # ``preparar`` pasó: esta petición reservó y Facturama ya contestó
        except ErrorDeNegocio as exc:
            error = exc
        nota.refresh_from_db()
        con_cfdi = bool(nota.cfdi_uuid or nota.cfdi_pendiente)
        if error and not con_cfdi and nota.estatus == NotaCredito.Estatus.EMITIDA:
            if desde_borrador:
                NotaCreditoService.regresar_a_borrador(nota)
            else:
                NotaCreditoService.cancelar_nota_credito(nota, user)
            nota.refresh_from_db()
        elif con_cfdi:
            if not reserva_propia and nota.estatus == NotaCredito.Estatus.EMITIDA:
                error = None
            try:
                NotaCreditoViewSet._generar_poliza(nota, user, reserva_propia)
            except ErrorDeNegocio as exc:
                error = error or exc
        if error:
            raise TimbradoNotaCreditoFallido(error, nota)

    def perform_update(self, serializer):
        with transaction.atomic():
            timbra = self._actualizar(serializer)
        if timbra:
            self._timbrar_al_emitir(serializer.instance, self.request.user, desde_borrador=True)

    def _actualizar(self, serializer):
        user = self.request.user
        _exigir_de_la_empresa_del_usuario(user, _attr_chain(serializer.instance, "factura", "empresa_id"))
        exigir_factura_visible(user, serializer.validated_data.get("factura"))
        # La decisión "esta petición es la que emite" se toma con la fila de la
        # nota bloqueada. Leyendo el estatus previo del objeto cargado antes del
        # lock, dos emisiones concurrentes veían ambas "Borrador" y aplicaban el
        # crédito dos veces a la CxC. Orden de bloqueo: nota -> CxC, el mismo que
        # ya usa NotaCreditoService.
        bloqueada = (
            NotaCredito.objects.select_for_update()
            .filter(pk=serializer.instance.pk)
            .first()
        )
        if bloqueada is None:
            # La nota se borró entre get_object() y el lock. Seguir con la
            # instancia obsoleta haría que save() la reinsertara con el mismo pk
            # (UPDATE de 0 filas -> INSERT) y aplicara el crédito sobre una nota
            # que ya no existía.
            raise NotFound("La nota de crédito ya no existe.")
        # Se reemplaza la instancia obsoleta para no reescribir con save() los
        # valores leídos antes del lock.
        serializer.instance = bloqueada
        if serializer.instance.estatus == NotaCredito.Estatus.CANCELADA:
            raise ValidationError("No se puede editar una nota de crédito cancelada.")
        anterior = serializer.instance.estatus
        # El estatus solicitado se compara contra el de la fila bloqueada, no
        # contra el que traía la instancia obsoleta: un cliente con la lista
        # desactualizada no puede colar una transición leyendo un estado viejo.
        # Si el cuerpo no trae ``estatus`` (una edición de cabecera, o un PUT
        # sin el campo) no hay transición que validar.
        solicitado = serializer.validated_data.get("estatus", anterior)
        if solicitado != anterior and (
            (anterior, solicitado) not in TRANSICIONES_ESTATUS_NOTA_CREDITO
        ):
            raise ErrorDeNegocio(
                {"estatus": _mensaje_transicion_invalida(anterior, solicitado)}
            )
        emite = solicitado == NotaCredito.Estatus.EMITIDA and anterior != NotaCredito.Estatus.EMITIDA
        timbra = emite and self._exigir_permiso_timbrar(serializer.instance.factura, user)
        if anterior == NotaCredito.Estatus.EMITIDA:
            # Ya aplicada a la CxC y (quizá) timbrada: solo se edita lo que no cambia importes ni CFDI (#615).
            cambiados = [
                c for c, v in serializer.validated_data.items()
                if c not in CAMPOS_EDITABLES_NOTA_EMITIDA and getattr(serializer.instance, c, None) != v
            ]
            if cambiados:
                raise ValidationError({c: "No se edita en una nota Emitida; cancélala y emite otra." for c in cambiados})
        else:
            # Borrador: en una Emitida los importes ya no cambian (#615).
            self._validar_importes(serializer.validated_data, serializer.instance, emite)
            folio = serializer.validated_data.get("folio")
            if "folio" in serializer.validated_data and (folio or "").strip() != (serializer.instance.folio or "").strip():
                NotaCreditoService.reservar_folio(
                    serializer.instance.factura.empresa_id, folio, excluir_pk=serializer.instance.pk,
                )
        nota = serializer.save()
        if emite:
            self._aplicar(nota, user, timbra)
        return timbra

    @transaction.atomic
    def perform_destroy(self, instance):
        user = self.request.user
        _exigir_de_la_empresa_del_usuario(user, _attr_chain(instance, "factura", "empresa_id"))
        # Mismo bloqueo y relectura que perform_update, y en el mismo orden
        # nota -> CxC. El estatus se leía del objeto cargado por get_object(),
        # fuera de toda transacción: una emisión concurrente podía aplicar el
        # crédito y confirmar mientras este borrado seguía viendo "Borrador",
        # dejando la CxC rebajada sin ningún documento que lo respalde.
        bloqueada = (
            NotaCredito.objects.select_for_update().filter(pk=instance.pk).first()
        )
        if bloqueada is None:
            raise NotFound("La nota de crédito ya no existe.")
        if bloqueada.estatus == NotaCredito.Estatus.EMITIDA:
            raise ValidationError("No se puede eliminar una nota de crédito emitida. Cancelela primero.")
        canc.auditar_baja(bloqueada, self.request)
        bloqueada.delete()

    @extend_schema(request=CancelacionNotaCreditoInputSerializer, responses=NotaCreditoSerializer)  # #1399
    @action(detail=True, methods=["post"], url_path="cancelar")
    def cancelar(self, request, pk=None):
        """Cancela la nota y devuelve su importe a la CxC, una sola vez, con su contrapóliza.

        Con CFDI de egreso vigente (auditoría 14 dic 2026) primero se cancela ante el SAT con
        Facturama (``motivo_sat`` 02/03, fuera de toda transacción, como la factura) y solo con
        ``canceled`` se cancela en el ERP. Si falta que el receptor acepte
        (``cancelacion_pendiente``), Facturama no respondió o el SAT la rechazó: 400 y la nota
        sigue Emitida y aplicada; el reintento reenvía el mismo motivo. Si el SAT ya la canceló
        y la parte del ERP falló, el reintento no vuelve a llamar a Facturama.
        """
        nota = self.get_object()
        if not request.user.tiene_permiso(PERMISO_CANCELAR_FACTURA):
            raise PermissionDenied("No tienes permiso para cancelar notas de crédito.")
        motivo = canc.motivo_requerido(request)
        motivo_sat = request.data.get("motivo_sat") if hasattr(request.data, "get") else None
        if nota.estatus == NotaCredito.Estatus.CANCELADA and nota.cfdi_uuid and not nota.cfdi_cancelado:
            # Cancelada en el ERP con su CFDI vigente (antes de esta corrección, o conciliada
            # después de cancelarla, #902): solo falta el SAT. No reescribe el rastro de la
            # cancelación en el ERP; deja quién, cuándo y por qué, como en la factura (#567).
            FacturaTimbradoService.cancelar_cfdi_nota(nota, motivo_sat, texto=f"CFDI cancelado ante el SAT: {motivo}")
            canc.auditar_evento(nota, request, "CANCELAR_CFDI", {
                "cfdi_uuid": nota.cfdi_uuid, "motivo_sat": nota.cfdi_cancelacion_motivo, "motivo": motivo,
            })
            return Response(NotaCreditoSerializer(nota).data)
        canc.exigir_no_cancelado(nota)
        if nota.cfdi_uuid and not nota.cfdi_cancelado:
            FacturaTimbradoService.cancelar_cfdi_nota(nota, motivo_sat)
        antes = nota.estatus
        try:
            with transaction.atomic():
                cancelada = NotaCreditoService.cancelar_nota_credito(nota, request.user)
                nota.refresh_from_db()
                if cancelada:  # otra petición pudo cancelarla antes del lock: no se reescribe su rastro
                    canc.registrar_cancelacion(nota, request, motivo, antes, {
                        "motivo_sat": nota.cfdi_cancelacion_motivo if nota.cfdi_cancelado else None,
                        "cfdi_uuid": nota.cfdi_uuid,
                    })
        except NotaCredito.DoesNotExist:
            # Borrada entre get_object() y el lock del servicio.
            raise NotFound("La nota de crédito ya no existe.")
        return Response(NotaCreditoSerializer(nota).data)

    @action(detail=True, methods=["post"], url_path="timbrar", url_name="timbrar")
    def timbrar(self, request, pk=None):
        """Timbra el CFDI de egreso de la nota con Facturama, relacionado a su factura."""
        nota = self.get_object()  # otra empresa -> 404
        if not request.user.tiene_permiso(PERMISO_CANCELAR_FACTURA):
            raise PermissionDenied("No tienes permiso para timbrar notas de crédito.")
        # #1537, #1620: notas guardadas antes de validar el desglose y el signo.
        validar_importes_nota_credito(nota.subtotal, nota.impuestos, nota.total, emite=True)
        # Una emisión interrumpida antes del timbre (proceso caído) dejó la nota aplicada y sin
        # póliza: lo contable se valida antes de timbrar y la póliza se genera con el CFDI o con
        # la reserva, como al emitir (#749). El motor regresa la existente si ya la tiene.
        sin_poliza = (
            nota.estatus == NotaCredito.Estatus.EMITIDA
            and PlanContableService.contabilizacion_activa(
                nota.factura.empresa_id, fecha=nota.fecha_emision or timezone.localdate()
            )
            and not NotaCreditoPolizaService.existe(nota)
        )
        if sin_poliza:
            # Primero lo fiscal y luego lo contable, como al emitir (``_aplicar``).
            FacturaTimbradoService.preparar_nota(nota)
            NotaCreditoPolizaService.validar(nota)
        try:
            FacturaTimbradoService.timbrar_nota_credito(nota)
            error = None
        except ErrorDeNegocio as exc:  # con timeout puede quedar la reserva: también lleva póliza
            error = exc
        # ``nota`` solo trae CFDI o reserva si esta petición reservó (``_timbrar`` los copia al
        # terminar); si ``preparar`` falló porque otra ya reservó, sigue sin ellos.
        if sin_poliza and (nota.cfdi_uuid or nota.cfdi_pendiente):
            self._generar_poliza(nota, request.user, reserva_propia=True)
        if error:
            raise error
        return Response(NotaCreditoSerializer(nota).data)

    @action(detail=True, methods=["post"], url_path="conciliar-cfdi", url_name="conciliar-cfdi")
    def conciliar_cfdi(self, request, pk=None):
        """Resuelve un ``cfdi_pendiente`` contra Facturama: trae el timbre o libera la reserva."""
        nota = self.get_object()  # otra empresa -> 404
        resultado, aviso = FacturaTimbradoService.conciliar_cfdi(nota)
        if resultado == "timbrado":
            # La emisión que reservó se interrumpió esperando a Facturama, antes de su póliza
            # (#749): con el timbre ya guardado, la póliza se genera aquí. Si falla, el timbre
            # se queda y el aviso lo dice; la nota cancelada no lleva póliza.
            try:
                self._generar_poliza(nota, request.user, reserva_propia=True)
            except ErrorDeNegocio as exc:
                aviso = aviso or (
                    "El CFDI quedó guardado, pero no se pudo generar la póliza de la nota: "
                    + " ".join(exc.messages) + " Pide a contabilidad que revise la configuración contable."
                )
        return Response({"resultado": resultado, "aviso": aviso, "nota_credito": NotaCreditoSerializer(nota).data})


class AlertaMoraViewSet(FinanzasBaseReadOnlyViewSet):
    filtros_id = ("cuenta_por_cobrar", "cuenta_por_pagar")
    queryset = AlertaMora.objects.all()
    serializer_class = AlertaMoraSerializer

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset()
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return qs.none()
        qs = qs.filter(empresa=empresa)
        # Las de CxC, por la sucursal de su factura; las de CxP siguen por empresa (#753).
        qs = por_sucursal(
            qs, user, "cuenta_por_cobrar__factura__sucursal_id", ademas=Q(cuenta_por_cobrar__isnull=True),
        )
        qp = self.request.query_params
        tipo_cuenta = (qp.get("tipo_cuenta") or "").strip()
        nivel = (qp.get("nivel") or "").strip()
        cxc = self.id_filtro("cuenta_por_cobrar")
        cxp = self.id_filtro("cuenta_por_pagar")
        notificado = _bool_opcional(qp, "notificado")
        if tipo_cuenta:
            qs = qs.filter(tipo_cuenta=tipo_cuenta)
        if nivel:
            qs = qs.filter(nivel=nivel)
        if cxc is not None:
            qs = qs.filter(cuenta_por_cobrar_id=cxc)
        if cxp is not None:
            qs = qs.filter(cuenta_por_pagar_id=cxp)
        if notificado is not None:
            qs = qs.filter(notificado=notificado)
        return _aplicar_ordering(qs, qp, ["-dias_mora", "-fecha_generada"])

    @action(detail=False, methods=["post"], url_path="generar")
    def generar(self, request):
        # Sólo para la empresa activa, superusuario incluido (EC-798); ni el body ni el
        # query eligen otra (EC-849). Sin empresa, 403: ``generar_alertas(None)``
        # recorrería todas las empresas.
        empresa = getattr(request.user, "empresa", None)
        if empresa is None:
            raise PermissionDenied()
        total = AlertaMoraService.generar_alertas(empresa=empresa)
        return Response({"alertas_generadas": total})


class DashboardFinancieroViewSet(FinanzasBaseSimpleViewSet):
    http_method_names = ["get"]

    def list(self, request):
        qp = request.query_params
        # Los parámetros se validan como en el resumen de cobros, antes de mirar la
        # empresa: mal formados o rango invertido → 400 también sin empresa (EC-849).
        fecha_inicio, fecha_fin = _periodo_param(qp)
        moneda = _id_param(qp, FILTROS_ID["moneda"], "moneda_id")
        # La empresa activa, superusuario incluido (EC-798); ``?empresa_id=`` no se lee.
        # Sin empresa, 200 con la forma de siempre en cero (EC-849), igual que el resumen
        # de cobros: el servicio no consulta nada para ``None``.
        empresa = getattr(request.user, "empresa", None)
        return Response(
            DashboardFinancieroService.obtener_resumen(
                empresa=empresa,
                fecha_inicio=fecha_inicio,
                fecha_fin=fecha_fin,
                moneda_id=moneda,
            )
        )

class ReporteContableViewSet(FinanzasBaseSimpleViewSet):
    """Libro diario, auxiliar de cuenta y balanza de comprobación sobre las pólizas."""

    http_method_names = ["get"]

    def _empresa(self, request):
        # La empresa activa, superusuario incluido (EC-798); ``?empresa=`` no se lee (EC-849).
        empresa = getattr(request.user, "empresa", None)
        if empresa is None:
            raise PermissionDenied("Usuario sin empresa.")
        return empresa.pk

    def _fechas(self, request):
        qp = request.query_params
        fechas = {}
        for campo in ("fecha_inicio", "fecha_fin"):
            valor = parse_date(qp.get(campo) or "")
            if valor is None:
                raise error_de_parametro(campo, "Requerida, con formato AAAA-MM-DD.")
            fechas[campo] = valor
        if fechas["fecha_inicio"] > fechas["fecha_fin"]:
            raise error_de_parametro("fecha_fin", "No puede ser anterior a fecha_inicio.")
        return fechas["fecha_inicio"], fechas["fecha_fin"]

    @staticmethod
    def _pagina(qp):
        try:
            return int(qp.get("limit", LIMITE_OMISION)), int(qp.get("offset", 0))
        except ValueError:
            raise error_de_parametro("limit", "limit y offset deben ser enteros.")

    @action(detail=False, methods=["get"], url_path="libro-diario")
    def libro_diario(self, request):
        empresa_id, (inicio, fin) = self._empresa(request), self._fechas(request)
        limit, offset = self._pagina(request.query_params)
        return Response(ReporteContableService.libro_diario(
            empresa_id, inicio, fin, sucursal=request.query_params.get("sucursal"),
            tipo=request.query_params.get("tipo"), limit=limit, offset=offset,
        ))

    @action(detail=False, methods=["get"], url_path="auxiliar")
    def auxiliar(self, request):
        empresa_id, (inicio, fin) = self._empresa(request), self._fechas(request)
        cuenta = CuentaContable.objects.filter(
            pk=request.query_params.get("cuenta") or 0, empresa_id=empresa_id
        ).first()
        if cuenta is None:
            raise error_de_parametro("cuenta", "Requerida; cuenta no encontrada en la empresa.")
        limit, offset = self._pagina(request.query_params)
        return Response(ReporteContableService.auxiliar(empresa_id, cuenta, inicio, fin, limit=limit, offset=offset))

    @action(detail=False, methods=["get"], url_path="balanza")
    def balanza(self, request):
        empresa_id, (inicio, fin) = self._empresa(request), self._fechas(request)
        return Response(ReporteContableService.balanza(empresa_id, inicio, fin))


class PuedeUsarFacturama(BasePermission):
    """Candado de la cuenta única de Facturama (ver ``facturama/acceso.py``).

    Estos ViewSets no filtran por empresa: hablan directo con Facturama, así que
    el aislamiento multi-tenant vive aquí y responde 403, no 404.
    """

    message = "No tienes acceso a Facturama."

    def has_permission(self, request, view):
        return puede_usar_facturama(request.user)


class FacturamaProductsViewSet(ErroresDeNegocioComo400Mixin, viewsets.ViewSet):
    permission_classes = [IsAuthenticated, PuedeUsarFacturama]
    service_class = FacturamaService

    def get_service(self):
        return self.service_class()

    def handle_facturama_error(self, exc):
        return Response(
            {
                "error": exc.code,
                "message": exc.message,
                "details": exc.details,
            },
            status=(
                exc.status_code
                if exc.status_code and exc.status_code < 500
                else status.HTTP_502_BAD_GATEWAY
            )
        )
    
    def list(self, request):
        try:
            service = self.get_service()
            res = service.get_products(**request.query_params.dict())
            return Response(res)
        except FacturamaAPIException as exc:
            return self.handle_facturama_error(exc)

    def retrieve(self, request, pk=None):
        try:
            service = self.get_service()
            res = service.get_product(pk)
            return Response(res)
        except FacturamaAPIException as exc:
            return self.handle_facturama_error(exc)

    def create(self, request):
        serializer = FacturamaProductSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            service = self.get_service()
            response = service.create_product(serializer.validated_data)
            return Response(response, status=status.HTTP_201_CREATED)

        except FacturamaAPIException as exc:
            return self.handle_facturama_error(exc)

    def update(self, request, pk=None):
        serializer = FacturamaProductSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            service = self.get_service()
            response = service.update_product(
                pk,
                serializer.validated_data
            )
            return Response(response)

        except FacturamaAPIException as exc:
            return self.handle_facturama_error(exc)

    def destroy(self, request, pk=None):
        try:
            service = self.get_service()
            response = service.delete_product(pk)
            return Response(response, status=status.HTTP_200_OK)

        except FacturamaAPIException as exc:
            return self.handle_facturama_error(exc)

def _cfdis_visibles(user, cfdi_ids):
    """De ``cfdi_ids`` (ids de Facturama), los de una factura, nota de crédito o REP que el
    usuario ve: su empresa activa (superusuario incluido, EC-798) y, desde la Fase 1 CxC
    (1.6, N-04), también sus sucursales (#753), las mismas reglas que ``GET /facturas/``,
    ``/notas-credito/`` y ``/cobros/``. 3 consultas, sin importar cuántos ids."""
    ids = {str(i) for i in cfdi_ids if i not in (None, "")}
    if not ids:
        return set()
    facturas = por_sucursal(
        _aplicar_scope_empresa(Factura.objects.filter(facturama_id__in=ids), user), user, "sucursal")
    notas = por_sucursal(
        _aplicar_scope_empresa(NotaCredito.objects.filter(facturama_id__in=ids), user, "factura__empresa"),
        user, "factura__sucursal")
    cobros = cobros_por_sucursal(
        _aplicar_scope_empresa(Cobro.objects.filter(rep_facturama_id__in=ids), user), user)
    return (
        set(facturas.values_list("facturama_id", flat=True))
        | set(notas.values_list("facturama_id", flat=True))
        | set(cobros.values_list("rep_facturama_id", flat=True))
    )


def _cfdi_es_de_la_empresa(user, cfdi_id):
    """``True`` si el id de Facturama es de una factura, nota de crédito o REP que el
    usuario ve (``_cfdis_visibles``)."""
    return str(cfdi_id) in _cfdis_visibles(user, [cfdi_id])


#: Fase 1 CxC (1.6, N-04): solo CFDI emitidos. Recibidos y nómina no son de cobranza;
#: el front solo baja ``issued`` (notas de crédito y REP).
TIPO_CFDI_DESCARGABLE = "issued"


class PuedeConsultarCfdis(BasePermission):
    message = "No tienes acceso a los CFDIs de Facturama."

    def has_permission(self, request, view):
        return puede_consultar_cfdis(request.user)


CFDI_FILTROS = ("keyword", "status", "rfc", "taxEntityName", "folioStart", "folioEnd", "dateStart", "dateEnd")


class FacturamaCfdiEmisionViewSet(ErroresDeNegocioComo400Mixin, viewsets.ViewSet):
    """Consulta y descarga de CFDI emitidos. Descargar archivo/acuse sólo pide sesión: el
    id debe ser de un CFDI que el usuario ve (``_cfdis_visibles``; 404 si no), así
    contabilidad descarga sin ``R-FIN-FACTURAMA`` y nadie baja nómina, recibidos ni CFDIs
    ajenos o de otra sucursal.

    Fase 1 CxC (1.6, N-04): ya no timbra. ``POST`` daba 500 y, arreglado, habría timbrado
    un CFDI que ningún documento del ERP registra; se timbra con ``facturas/{id}/timbrar/``,
    ``notas-credito/{id}/timbrar/`` y el REP del cobro. El listado y el detalle se acotan
    a los CFDI visibles, como la descarga."""

    permission_classes = [IsAuthenticated, PuedeUsarFacturama]
    service_class = FacturamaService

    def get_permissions(self):
        if self.action in ("cfdi_file", "acuse"):
            return [IsAuthenticated()]
        if self.action in ("list", "retrieve"):
            return [IsAuthenticated(), PuedeConsultarCfdis()]
        return super().get_permissions()

    def get_service(self):
        return self.service_class()

    def handle_facturama_error(self, exc):
        return Response(
            {
                "error": exc.code,
                "message": exc.message,
                "details": exc.details,
            },
            status=(
                exc.status_code
                if exc.status_code and exc.status_code < 500
                else status.HTTP_502_BAD_GATEWAY
            )
        )

    def list(self, request):
        params = {k: v for k, v in request.query_params.items() if k in CFDI_FILTROS}
        try:
            cfdis = self.get_service().list_cfdis(**params)
        except FacturamaAPIException as exc:
            return self.handle_facturama_error(exc)
        # Fase 1 CxC (1.6): la cuenta es de toda la empresa emisora; cada quien ve solo los
        # CFDI de sus documentos. Una respuesta que no es lista no se puede acotar: vacía.
        if not isinstance(cfdis, list):
            return Response([])
        visibles = _cfdis_visibles(request.user, [c.get("Id") for c in cfdis if isinstance(c, dict)])
        return Response([c for c in cfdis if isinstance(c, dict) and str(c.get("Id")) in visibles])

    def retrieve(self, request, pk=None):
        if not _cfdi_es_de_la_empresa(request.user, pk):  # Fase 1 CxC (1.6)
            raise NotFound("CFDI no encontrado.")
        try:
            return Response(self.get_service().get_cfdi(pk))
        except FacturamaAPIException as exc:
            return self.handle_facturama_error(exc)

    @action(
        detail=False,
        methods=["get"],
        url_path=r"(?P<file_format>[^/.]+)/(?P<cfdi_type>[^/.]+)/(?P<cfdi_id>[^/.]+)"
    )
    def cfdi_file(
        self,
        request,
        file_format=None,
        cfdi_type=None,
        cfdi_id=None
    ):
        if cfdi_type != TIPO_CFDI_DESCARGABLE:  # Fase 1 CxC (1.6): como un id sin registro
            raise NotFound("CFDI no encontrado.")
        serializer = FacturamaCfdiFileSerializer(
            data={
                "format": file_format,
                "type": cfdi_type,
                "id": cfdi_id,
            }
        )
        serializer.is_valid(raise_exception=True)
        if not _cfdi_es_de_la_empresa(request.user, cfdi_id):
            raise NotFound("CFDI no encontrado.")

        try:
            service = self.get_service()
            response = service.get_cfdi_file(
                file_format=file_format,
                cfdi_type=cfdi_type,
                cfdi_id=cfdi_id
            )

            return Response(response)

        except FacturamaAPIException as exc:
            return self.handle_facturama_error(exc)

    @action(
        detail=False,
        methods=["get"],
        url_path=r"acuse/(?P<file_format>[^/.]+)/(?P<cfdi_type>[^/.]+)/(?P<cfdi_id>[^/.]+)"
    )
    def acuse(
        self,
        request,
        file_format=None,
        cfdi_type=None,
        cfdi_id=None
    ):
        if cfdi_type != TIPO_CFDI_DESCARGABLE:  # Fase 1 CxC (1.6)
            raise NotFound("CFDI no encontrado.")
        serializer = FacturamaAcuseSerializer(
            data={
                "format": file_format,
                "type": cfdi_type,
                "id": cfdi_id,
            }
        )
        serializer.is_valid(raise_exception=True)
        if not _cfdi_es_de_la_empresa(request.user, cfdi_id):
            raise NotFound("CFDI no encontrado.")

        try:
            service = self.get_service()
            response = service.get_cfdi_acknowledgement(
                file_format=file_format,
                cfdi_type=cfdi_type,
                cfdi_id=cfdi_id
            )
            return Response(response)
        except FacturamaAPIException as exc:
            return self.handle_facturama_error(exc)


class FacturamaEstadoView(APIView):
    """``GET /facturama/estado/`` (Fase 1 CxC, 1.5, N-05): si el ERP está listo para timbrar
    y contra qué ambiente de Facturama (``estado_configuracion``), sin secretos y sin llamar
    a Facturama. El mismo candado que el passthrough (``PuedeUsarFacturama``)."""

    permission_classes = [IsAuthenticated, PuedeUsarFacturama]

    @extend_schema(responses=inline_serializer("FacturamaEstado", fields={
        "ambiente": serializers.ChoiceField(choices=["produccion", "sandbox", "otro"]),
        "host": serializers.CharField(),
        "servidor_produccion": serializers.BooleanField(),
        "credenciales": serializers.BooleanField(),
        "listo": serializers.BooleanField(),
        "motivo": serializers.CharField(allow_null=True),
        "bloquea": serializers.BooleanField(),
    }))
    def get(self, request):
        return Response(estado_configuracion())


class SyncfySessionViewSet(ErroresDeNegocioComo400Mixin, viewsets.ViewSet):
    # Abrir sesión de vinculación bancaria es escritura de finanzas (#856).
    permission_classes = [IsAuthenticated, PermisoFinanzas]
    client_class = SyncfyClient

    def get_client(self):
        return self.client_class()

    def handle_syncfy_error(self, exc):
        return Response(
            {
                "error": exc.code,
                "message": exc.message,
                "details": exc.details,
            },
            status=(
                exc.status_code
                if exc.status_code and exc.status_code < 500
                else status.HTTP_502_BAD_GATEWAY
            )
        )        

    def create(self, request):
        user = request.user
        empresa = getattr(user, "empresa", None)

        if not empresa:
            return Response(data={'err': 'Usuario sin empresa asignada'})
        
        try:
            client = self.get_client()
            sync_user, _ = SyncfyUser.objects.get_or_create(
                empresa=empresa,
                defaults={"id_user": client.create_user({'name': f"ERP-{empresa.id_empresa}"})['response']['id_user']}
            )
            session = client.create_session(sync_user.id_user)
            return Response({'token': session['response']['token']}, status=status.HTTP_201_CREATED)
        except SyncfyAPIException as exc:
            return self.handle_syncfy_error(exc)
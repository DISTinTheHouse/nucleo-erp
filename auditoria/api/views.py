"""Bitácora de documentos: ``GET /api/v1/auditoria/documentos/``.

Solo lectura, empresa activa (superusuario incluido). Para quien no es
superusuario ni admin de empresa, además, solo las sucursales de
``sucursales_permitidas()`` (#1063). ``total`` sale ``null`` si el usuario no
puede ver los importes de ese tipo de documento con la regla de su módulo (#1848,
``ReglasDeImportes``): pedido la de ventas (EC-784), OC y devolución a proveedor la de
compras, salida a maquila ``R-PRODUCCION-COSTOS`` y los de finanzas la lectura de su
sección.

Paginación por cursor sobre ``-id`` (sin ``COUNT``), 50 por página (``limit``
hasta 200). Sin ``?ordering=`` ni ``?search=`` (#1064). Filtros (400 si son
inválidos): ``tipo``, ``documento_id``, ``accion``, ``usuario``, ``sucursal``,
``origen_tipo`` + ``origen_id``, ``folio`` (contiene), ``fecha_desde`` /
``fecha_hasta`` (YYYY-MM-DD).

``GET .../documentos/linea-tiempo/?tipo=pedido&documento_id=123`` devuelve
``{"eventos": [...], "truncado": bool}``: la historia del documento y la de todo
lo que deriva de él (OP, OC, recepciones, picking y su transferencia, facturas y
sus cobros, movimientos de inventario...), en orden cronológico; los 500 eventos
más recientes. 404 si el documento no existe en la empresa.
"""
from datetime import date

from django.apps import apps
from django.db.models import Q
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import permissions, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound
from rest_framework.pagination import CursorPagination
from rest_framework.response import Response
from nucleo.kpis import error_de_parametro

from nucleo.importes import tiene_claves_de_importes
from nucleo.permisos import permisos_de_la_peticion
from ventas.services.pedido_field_filter_service import CLAVES_IMPORTES_PEDIDO

from ..bitacora import TIPOS
from ..models import BitacoraDocumento
from .serializers import BitacoraDocumentoSerializer, LineaTiempoSerializer

CODIGOS_BITACORA = ("R-CORE", "R-CORE-REPORTES")


def _ve_importes_de_compras(request):
    from compras.services.orden_compra_view_service import puede_ver_contabilidad

    return puede_ver_contabilidad(request.user)


def _ve_costos_de_maquila(request):
    # La regla de ``salidas-maquila/`` (#1211): su ``total`` solo con ``R-PRODUCCION-COSTOS``.
    from produccion.api.serializers import PERMISO_COSTOS_PRODUCCION

    return PERMISO_COSTOS_PRODUCCION in permisos_de_la_peticion(request)


def _lectura_de_seccion_finanzas(nombre_vista):
    """La lectura de la sección de finanzas del documento (``R-CONTABILIDAD`` o el código de
    su sección), como sus secciones en la vista 360 del pedido (#1243)."""

    def regla(request):
        from finanzas.api import views as finanzas_views

        seccion = getattr(getattr(finanzas_views, nombre_vista), "codigo_lectura_seccion", None)
        return finanzas_views.lee_seccion_finanzas(permisos_de_la_peticion(request), seccion)

    return regla


#: #1848: la regla de importes de cada tipo de documento con ``total``, la de su módulo.
#: Un tipo que no está aquí no tiene ``total`` en la bitácora; si lo tuviera, sale ``null``.
REGLA_IMPORTES_POR_TIPO = {
    "pedido": ("ventas", lambda request: tiene_claves_de_importes(request.user, CLAVES_IMPORTES_PEDIDO)),
    "orden_compra": ("compras", _ve_importes_de_compras),
    "devolucion_proveedor": ("compras", _ve_importes_de_compras),
    "salida_maquila": ("maquila", _ve_costos_de_maquila),
    "factura": ("factura", _lectura_de_seccion_finanzas("FacturaViewSet")),
    "factura_proveedor": ("factura_proveedor", _lectura_de_seccion_finanzas("FacturaProveedorViewSet")),
    "cobro": ("cobro", _lectura_de_seccion_finanzas("CobroViewSet")),
    "pago": ("pago", _lectura_de_seccion_finanzas("PagoViewSet")),
    "nota_credito": ("nota_credito", _lectura_de_seccion_finanzas("NotaCreditoViewSet")),
    "movimiento_bancario": ("movimiento_bancario", _lectura_de_seccion_finanzas("MovimientoBancarioViewSet")),
}


class ReglasDeImportes:
    """``ver(tipo_documento)``: si el ``total`` de ese tipo se ve (#1848). Cada regla se
    evalúa una sola vez por petición y solo si la página trae ese tipo; las de ventas y
    compras comparten las claves de departamento y las demás los permisos de la petición,
    ya resueltos: sin consultas por fila."""

    def __init__(self, request):
        self.request = request
        self._resueltas = {}

    def ver(self, tipo_documento):
        familia, regla = REGLA_IMPORTES_POR_TIPO.get(tipo_documento, (None, None))
        if regla is None:
            return False
        if familia not in self._resueltas:
            self._resueltas[familia] = bool(regla(self.request))
        return self._resueltas[familia]


MAX_LINEA_TIEMPO = 500
_NIVELES_DERIVADOS = 5


class LecturaBitacora(permissions.BasePermission):
    message = "No tienes permiso para consultar la bitácora de documentos."

    def has_permission(self, request, view):
        return any(c in permisos_de_la_peticion(request) for c in CODIGOS_BITACORA)


class PaginacionBitacora(CursorPagination):
    page_size = 50
    max_page_size = 200
    page_size_query_param = "limit"
    ordering = "-id"

    def get_page_size(self, request):
        valor = request.query_params.get(self.page_size_query_param)
        if valor in (None, ""):
            return self.page_size
        if not (valor.isascii() and valor.isdecimal()) or int(valor) < 1:
            raise error_de_parametro("limit", "Debe ser un entero positivo.")
        return min(int(valor), self.max_page_size)


def _entero(params, nombre):
    valor = params.get(nombre)
    if valor in (None, ""):
        return None
    valor = str(valor)
    if not (valor.isascii() and valor.isdecimal()) or len(valor) > 9:
        raise error_de_parametro(nombre, "Debe ser un número entero.")
    return int(valor)


def _fecha(params, nombre):
    valor = params.get(nombre)
    if not valor:
        return None
    try:
        return date.fromisoformat(valor)
    except ValueError:
        raise error_de_parametro(nombre, "Usa el formato YYYY-MM-DD.")


def _tipo(params, requerido=False):
    tipo = params.get("tipo")
    if not tipo:
        if requerido:
            raise error_de_parametro("tipo", "Es obligatorio.")
        return None
    if tipo not in TIPOS:
        raise error_de_parametro("tipo", f"Tipo inválido. Opciones: {', '.join(sorted(TIPOS))}.")
    return tipo


#: Documentos que finanzas acota por empresa, no por sucursal (``finanzas/scope.py``):
#: la bitácora sigue la misma regla (#1073).
TIPOS_POR_EMPRESA = ("poliza", "factura_proveedor", "pago")


def _acotado_por_sucursal(user):
    return not (user.is_superuser or getattr(user, "is_admin_empresa", False))


def _alcance(user):
    """Bitácora visible: empresa activa y, para no admins, sus sucursales (salvo
    ``TIPOS_POR_EMPRESA``)."""
    empresa_id = getattr(user, "empresa_id", None)
    if not empresa_id:
        return BitacoraDocumento.objects.none()
    qs = BitacoraDocumento.objects.filter(empresa_id=empresa_id)
    if _acotado_por_sucursal(user):
        qs = qs.filter(Q(sucursal_id__in=user.sucursales_permitidas()) | Q(tipo_documento__in=TIPOS_POR_EMPRESA))
    return qs


def _param(nombre, tipo, descripcion, enum=None, requerido=False):
    return OpenApiParameter(nombre, tipo, OpenApiParameter.QUERY, required=requerido, description=descripcion, enum=enum)


_TIPOS_ENUM = sorted(TIPOS)
_FILTROS_LISTADO = [
    _param("tipo", OpenApiTypes.STR, "Tipo de documento.", _TIPOS_ENUM),
    _param("documento_id", OpenApiTypes.INT, "Id del documento."),
    _param("accion", OpenApiTypes.STR, "Acción.", list(BitacoraDocumento.Accion.values)),
    _param("usuario", OpenApiTypes.INT, "Id del usuario."),
    _param("sucursal", OpenApiTypes.INT, "Id de la sucursal."),
    _param("origen_tipo", OpenApiTypes.STR, "Tipo del documento origen.", _TIPOS_ENUM),
    _param("origen_id", OpenApiTypes.INT, "Id del documento origen."),
    _param("folio", OpenApiTypes.STR, "Folio (contiene)."),
    _param("fecha_desde", OpenApiTypes.DATE, "Desde (YYYY-MM-DD)."),
    _param("fecha_hasta", OpenApiTypes.DATE, "Hasta (YYYY-MM-DD)."),
]


@extend_schema_view(list=extend_schema(parameters=_FILTROS_LISTADO))
class BitacoraDocumentoViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = BitacoraDocumentoSerializer
    permission_classes = [permissions.IsAuthenticated, LecturaBitacora]
    pagination_class = PaginacionBitacora
    filter_backends = []  # sin ?ordering= / ?search= heredados (#1064)

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx["ver_importes"] = ReglasDeImportes(self.request)
        return ctx

    def get_queryset(self):
        qs = _alcance(self.request.user).select_related("usuario")
        if self.action != "list":
            return qs
        p = self.request.query_params
        tipo = _tipo(p)
        if tipo:
            qs = qs.filter(tipo_documento=tipo)
        if p.get("documento_id"):
            qs = qs.filter(documento_id=str(_entero(p, "documento_id")))
        accion = p.get("accion")
        if accion:
            if accion not in BitacoraDocumento.Accion.values:
                raise error_de_parametro("accion", f"Opciones: {', '.join(BitacoraDocumento.Accion.values)}.")
            qs = qs.filter(accion=accion)
        for param, campo in (("usuario", "usuario_id"), ("sucursal", "sucursal_id"), ("origen_id", "origen_id")):
            valor = _entero(p, param)
            if valor is not None:
                qs = qs.filter(**{campo: valor})
        if p.get("origen_tipo"):
            if p["origen_tipo"] not in TIPOS:
                raise error_de_parametro("origen_tipo", "Tipo inválido.")
            qs = qs.filter(origen_tipo=p["origen_tipo"])
        if p.get("folio"):
            qs = qs.filter(folio__icontains=p["folio"])
        desde, hasta = _fecha(p, "fecha_desde"), _fecha(p, "fecha_hasta")
        if desde:
            qs = qs.filter(created_at__date__gte=desde)
        if hasta:
            qs = qs.filter(created_at__date__lte=hasta)
        return qs

    @extend_schema(
        parameters=[
            _param("tipo", OpenApiTypes.STR, "Tipo de documento.", _TIPOS_ENUM, requerido=True),
            _param("documento_id", OpenApiTypes.INT, "Id del documento.", requerido=True),
        ],
        responses=LineaTiempoSerializer,
    )
    @action(detail=False, methods=["get"], url_path="linea-tiempo", pagination_class=None)
    def linea_tiempo(self, request):
        p = request.query_params
        tipo = _tipo(p, requerido=True)
        doc_id = _entero(p, "documento_id")
        if doc_id is None:
            raise error_de_parametro("documento_id", "Es obligatorio.")
        user = request.user
        modelo = apps.get_model(TIPOS[tipo])
        # Despacho e inspección de calidad no guardan empresa ni sucursal: son las
        # de su packing / su recepción.
        prefijo = {"despacho": "packing__", "calidad_inspeccion": "recepcion__", "nota_credito": "factura__",
                   "movimiento_bancario": "cuenta_bancaria__", "conciliacion_bancaria": "cuenta_bancaria__"}.get(tipo, "")
        raiz = modelo.objects.filter(pk=doc_id, **{f"{prefijo}empresa_id": getattr(user, "empresa_id", None)})
        # #1073: la raíz con la misma regla que sus eventos; fuera de alcance → 404.
        if (
            _acotado_por_sucursal(user) and tipo not in TIPOS_POR_EMPRESA
            and (prefijo or any(f.name == "sucursal" for f in modelo._meta.get_fields()))
        ):
            raiz = raiz.filter(**{f"{prefijo}sucursal_id__in": user.sucursales_permitidas()})
        if not raiz.exists():
            raise NotFound("Documento no encontrado.")

        base = _alcance(user)
        docs = {(tipo, doc_id)}
        frontera = {(tipo, doc_id)}
        # Derivados por origen, un nivel por consulta (pedido → OC → recepción → ...).
        for _ in range(_NIVELES_DERIVADOS):
            q = Q()
            for t, i in frontera:
                q |= Q(origen_tipo=t, origen_id=i)
            nuevos = {
                (t, int(i)) for t, i in base.filter(q).values_list("tipo_documento", "documento_id").distinct()
            }
            # #1074: dentro de cada nivel, para seguir también lo que cuelga de ellos
            # (pedido → picking → TR → movimientos de la TR).
            nuevos = (nuevos | _derivados_sin_origen(frontera)) - docs
            if not nuevos:
                break
            docs |= nuevos
            frontera = nuevos

        q = Q()
        for t, i in docs:
            q |= Q(tipo_documento=t, documento_id=str(i))
        filas = list(base.filter(q).select_related("usuario").order_by("-id")[: MAX_LINEA_TIEMPO + 1])
        truncado = len(filas) > MAX_LINEA_TIEMPO
        filas = filas[:MAX_LINEA_TIEMPO][::-1]
        data = BitacoraDocumentoSerializer(filas, many=True, context=self.get_serializer_context()).data
        return Response({"eventos": data, "truncado": truncado})


def _derivados_sin_origen(docs):
    """Documentos ligados que no guardan origen en la bitácora (#1065): la
    transferencia de cada picking, los cobros de cada factura y las OP que
    cubren un pedido como secundario (#1086)."""
    from finanzas.models import CobroDetalle
    from produccion.models import OrdenProduccionPedido
    from wms.models import Picking

    extra = set()
    # OP que cubren el pedido como secundario (#1086): su origen en la
    # bitácora es solo el pedido principal.
    pedidos = [i for t, i in docs if t == "pedido"]
    if pedidos:
        extra |= {
            ("orden_produccion", op)
            for op in OrdenProduccionPedido.objects.filter(pedido_id__in=pedidos)
            .values_list("op_id", flat=True).distinct()
        }
    pickings = [i for t, i in docs if t == "picking"]
    if pickings:
        extra |= {
            ("transferencia", tr)
            for tr in Picking.objects.filter(pk__in=pickings, transferencia__isnull=False)
            .values_list("transferencia_id", flat=True)
        }
    facturas = [i for t, i in docs if t == "factura"]
    if facturas:
        extra |= {
            ("cobro", c)
            for c in CobroDetalle.objects.filter(cxc__factura_id__in=facturas)
            .values_list("cobro_id", flat=True).distinct()
        }
    return extra

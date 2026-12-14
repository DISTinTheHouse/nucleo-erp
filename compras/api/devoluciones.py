"""``/api/v1/compras/devoluciones-proveedor/``: devolución a proveedor de lo que
calidad rechazó o puso en cuarentena. Lógica en ``compras.services.devolucion_proveedor``."""
from decimal import Decimal

from django.db.models import Prefetch
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.filters import OrderingFilter
from rest_framework.response import Response

from compras.api.serializers import _nombre_usuario
from compras.models import CalidadInspeccion, DevolucionProveedor, DevolucionProveedorDetalle
from compras.services import devolucion_proveedor as servicio
from compras.services.orden_compra_view_service import puede_ver_contabilidad
from nucleo.importes import Importes, quitar_importes
from nucleo.kpis import entero_param
from nucleo.listados import OrdenamientoEstableFilter, PaginacionOpcionalLimitOffset
from nucleo.middleware import ip_auditoria
from nucleo.motivo import exigir_largo_motivo

PERMISO_LEER = "R-WMS-RECEPCIONES"
PERMISO_ESCRIBIR = "C-WMS-RECEPCIONES"
CUATRO = Decimal("0.0001")

# #1847: los importes de la devolución son los de la OC (el costo de su renglón), con la
# misma regla que la OC (``puede_ver_contabilidad``): sin ella no viajan en la respuesta.
IMPORTES_DEVOLUCION = Importes(("total",), {"detalles": Importes(("costo_unitario", "importe"))})


class DevolucionProveedorDetalleSerializer(serializers.ModelSerializer):
    # Artículo del renglón como en ``pendientes/`` y en la recepción (#1409): nombre
    # (también de muestras), SKU, talla y color. Vienen en el ``Prefetch`` del viewset.
    producto_nombre = serializers.CharField(source="recepcion_detalle.articulo_nombre", read_only=True, default=None)
    producto_variante_sku = serializers.CharField(source="recepcion_detalle.articulo_sku", read_only=True, default=None)
    producto_variante_talla = serializers.CharField(
        source="recepcion_detalle.articulo_talla", read_only=True, default=None)
    producto_variante_color = serializers.CharField(
        source="recepcion_detalle.articulo_color", read_only=True, default=None)

    class Meta:
        model = DevolucionProveedorDetalle
        fields = ["id", "calidad_detalle", "recepcion_detalle", "producto", "producto_nombre", "producto_variante",
                  "producto_variante_sku", "producto_variante_talla", "producto_variante_color",
                  "variante_produccion", "cantidad", "costo_unitario", "importe"]


class DevolucionProveedorSerializer(serializers.ModelSerializer):
    detalles = DevolucionProveedorDetalleSerializer(many=True, read_only=True)
    # #1865: el nombre del proveedor como en el resto de Compras (OC, recepción, inspección);
    # la razón social, para quien la necesite (p. ej. el PDF), en su propia llave.
    proveedor_nombre = serializers.CharField(source="proveedor.nombre", read_only=True, default=None)
    proveedor_razon_social = serializers.CharField(source="proveedor.razon_social", read_only=True, default=None)
    recepcion_folio = serializers.CharField(source="recepcion.folio", read_only=True, default=None)
    orden_compra_folio = serializers.CharField(source="orden_compra.folio", read_only=True, default=None)
    # Como en recepciones (EC-975, para el PDF de EC-976): ambas FK son NOT NULL y
    # van en el ``select_related`` del viewset, sin consultas extra.
    sucursal_nombre = serializers.CharField(source="sucursal.nombre", read_only=True)
    almacen_nombre = serializers.CharField(source="almacen.nombre", read_only=True)
    # #1406: nombre completo o correo, como ``cancelado_por_nombre``.
    usuario_nombre = serializers.SerializerMethodField()

    def get_usuario_nombre(self, obj):
        return _nombre_usuario(obj.usuario) if obj.usuario_id else None
    # Nombre completo o correo; ``null`` sin cancelar (EC-966, como ``_CancelacionRecepcionMixin``).
    # ``cancelado_por`` va en el ``select_related`` del viewset.
    cancelado_por_nombre = serializers.SerializerMethodField()

    class Meta:
        model = DevolucionProveedor
        fields = ["id", "folio", "estatus", "calidad_inspeccion", "recepcion", "recepcion_folio", "orden_compra",
                  "orden_compra_folio", "proveedor", "proveedor_nombre", "proveedor_razon_social",
                  "sucursal_nombre", "almacen",
                  "almacen_nombre", "motivo", "fecha", "usuario",
                  "usuario_nombre", "total", "movimiento_inventario", "motivo_cancelacion", "fecha_cancelacion",
                  "cancelado_por", "cancelado_por_nombre", "detalles"]

    def get_cancelado_por_nombre(self, obj):
        return _nombre_usuario(obj.cancelado_por) if obj.cancelado_por_id else None

    def to_representation(self, instance):
        # #1847: ``ver_importes`` lo pone el viewset, evaluado una vez por petición; sin
        # él no se muestran (falla cerrado). ``puede_ver_importes`` distingue "sin permiso"
        # de "sin importe".
        data = super().to_representation(instance)
        ver = bool(self.context.get("ver_importes", False))
        if not ver:
            quitar_importes(data, IMPORTES_DEVOLUCION)
        data["puede_ver_importes"] = ver
        return data


def _motivo(request, mensaje):
    motivo = request.data.get("motivo") if hasattr(request.data, "get") else None
    if not isinstance(motivo, str) or not motivo.strip():
        raise ValidationError({"motivo": mensaje})
    return exigir_largo_motivo(motivo.strip())


class _OrdenamientoSinImportesFilter(OrdenamientoEstableFilter):
    """#1847: ``?ordering=total`` sin permiso de importes deja deducir qué devolución vale
    más; se descarta en silencio y queda el orden por defecto, como en la OC (#837)."""

    def remove_invalid_fields(self, queryset, fields, view, request):
        validos = super().remove_invalid_fields(queryset, fields, view, request)
        if view.ver_importes():
            return validos
        return [f for f in validos if f.lstrip("-") not in IMPORTES_DEVOLUCION.campos]


class DevolucionProveedorViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = DevolucionProveedorSerializer
    http_method_names = ["get", "post"]
    # EC-973: como OC y recepciones. Sin ``?limit=`` sigue la lista completa; con él,
    # ``{count, next, previous, results}``. ``?search=`` solo en el listado.
    pagination_class = PaginacionOpcionalLimitOffset
    search_fields = [
        "folio", "recepcion__folio", "orden_compra__folio", "proveedor__nombre", "proveedor__razon_social",
    ]
    filter_backends = [
        *[b for b in viewsets.ReadOnlyModelViewSet.filter_backends if b is not OrderingFilter],
        _OrdenamientoSinImportesFilter,
    ]
    # Lista blanca de ``?ordering=`` (#863); sin él, ``-fecha, -id``. ``proveedor_nombre`` se
    # ordena con ``proveedor__nombre`` y ``proveedor_razon_social`` con ``proveedor__razon_social``
    # (#1419, #1865).
    ordering_fields = [
        "id", "folio", "fecha", "estatus", "total", "proveedor__nombre", "proveedor__razon_social",
        "recepcion__folio", "orden_compra__folio",
    ]

    def ver_importes(self):
        """La regla de importes de la OC, una sola vez por petición (consulta los roles)."""
        if not hasattr(self, "_ver_importes"):
            self._ver_importes = puede_ver_contabilidad(self.request.user)
        return self._ver_importes

    def get_serializer_context(self):
        return {**super().get_serializer_context(), "ver_importes": self.ver_importes()}

    def get_queryset(self):
        user = self.request.user
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return DevolucionProveedor.objects.none()
        qs = (
            DevolucionProveedor.objects.filter(empresa=empresa)
            .select_related(
                "proveedor", "recepcion", "orden_compra", "usuario", "cancelado_por", "sucursal", "almacen",
            )
            .prefetch_related(Prefetch("detalles", queryset=DevolucionProveedorDetalle.objects.select_related(
                *servicio.ARTICULO_RELACIONADOS).order_by("id")))
            .order_by("-fecha", "-id")
        )
        # Ids no enteros → 400 como los demás listados (#1402); antes, 500.
        for campo in ("recepcion", "calidad_inspeccion", "orden_compra", "proveedor"):
            valor = entero_param(self.request, campo)
            if valor is not None:
                qs = qs.filter(**{f"{campo}_id": valor})
        if self.request.query_params.get("estatus"):
            qs = qs.filter(estatus=self.request.query_params["estatus"])
        return qs

    def _exigir(self, clave):
        if not self.request.user.tiene_permiso(clave):
            raise PermissionDenied(f"No tienes permiso para esta acción ({clave}).")

    @staticmethod
    def _exigir_inspeccion(empresa, pk):
        """400 si la inspección no existe, es de otra empresa o su recepción está
        inactiva: el mismo alcance que ``calidad-inspecciones/`` (EC-990)."""
        if not empresa or not pk or not CalidadInspeccion.objects.filter(
            pk=pk, recepcion__empresa=empresa, recepcion__activo=True,
        ).exists():
            raise ValidationError({"calidad_inspeccion": "Inspección no encontrada."})

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if request.method == "GET":
            self._exigir(PERMISO_LEER)

    def create(self, request, *args, **kwargs):
        """``{"calidad_inspeccion", "motivo", "detalles": [{"calidad_detalle", "cantidad"}]?}``."""
        self._exigir(PERMISO_ESCRIBIR)
        motivo = _motivo(request, "Indica el motivo de la devolución.")
        empresa = getattr(request.user, "empresa", None)
        try:
            pk = int(request.data.get("calidad_inspeccion") or 0)
        except (TypeError, ValueError):
            pk = 0
        self._exigir_inspeccion(empresa, pk)
        detalles = request.data.get("detalles") or []
        if not isinstance(detalles, list):
            raise ValidationError({"detalles": "Debe ser una lista."})
        dev = servicio.crear(
            inspeccion=CalidadInspeccion(pk=pk), motivo=motivo, renglones=detalles, user=request.user,
            ip=ip_auditoria(request), user_agent=request.META.get("HTTP_USER_AGENT"),
        )
        return Response(self.get_serializer(self.get_queryset().get(pk=dev.pk)).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"], url_path="cancelar")
    def cancelar(self, request, pk=None):
        self._exigir(PERMISO_ESCRIBIR)
        motivo = _motivo(request, "Indica el motivo de la cancelación.")
        dev = self.get_object()  # otra empresa: 404
        servicio.cancelar(
            devolucion=dev, motivo=motivo, user=request.user,
            ip=ip_auditoria(request), user_agent=request.META.get("HTTP_USER_AGENT"),
        )
        return Response(self.get_serializer(self.get_queryset().get(pk=dev.pk)).data)

    @action(detail=False, methods=["get"], url_path="pendientes")
    def pendientes(self, request):
        """``?calidad_inspeccion=`` → renglones rechazo/cuarentena con lo que falta devolver
        y su artículo (nombre, SKU, talla, color; EC-973). Inspección anulada → ``[]``
        (el POST la rechaza); sin los renglones ya devueltos completos. 2 consultas sin
        importar los renglones."""
        empresa = getattr(request.user, "empresa", None)
        pk = entero_param(request, "calidad_inspeccion")  # no entero → 400 (#1402)
        self._exigir_inspeccion(empresa, pk)
        filas = []
        for k, (f, v) in servicio.pendientes(pk).items():
            if v <= 0:  # ya devuelto completo: el POST no lo acepta
                continue
            rd = f.recepcion_detalle
            filas.append({
                "calidad_detalle": k, "recepcion_detalle": rd.pk, "resultado": f.resultado,
                "producto": rd.producto_id, "producto_nombre": rd.articulo_nombre,
                # Mismos nombres que los renglones de la recepción y de la OC.
                "producto_variante_sku": rd.articulo_sku, "producto_variante_talla": rd.articulo_talla,
                # Escala fija de 4 decimales, como ``cantidad`` del detalle (#1409).
                "producto_variante_color": rd.articulo_color, "cantidad_pendiente": f"{v.quantize(CUATRO):f}",
            })
        return Response(filas)

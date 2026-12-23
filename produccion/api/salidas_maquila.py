"""SM — salida de prendas a maquila: ``/api/v1/produccion/salidas-maquila/``.

- ``GET`` listado (``?op=``, ``?centro_confeccion=``, ``?estatus=``) y detalle.
- ``POST`` crea con folio SM. Body: un solo origen, ``op``, ``ob`` u ``orden_r``;
  ``centro_confeccion`` (si no, el de la OP o el proveedor de la OB; la OR no
  tiene), ``fecha_envio`` (hoy), ``fecha_compromiso``, ``observaciones`` y
  ``detalles`` ``[{op_detalle?|ob_detalle?|or_detalle?, descripcion?, cantidad,
  precio_unitario?}]``. OP sin ``detalles``: se arman de sus renglones con el
  ``costo_maquila_unitario`` como precio. OB/OR no tienen costo de maquila:
  ``detalles`` con ``precio_unitario`` es obligatorio (#1218).
- Errores 400 siempre ``{campo: ["mensaje"]}`` (#1222).
- Permisos por origen: SM de OP, ``R-PRODUCCION-OP`` para ver y el gate de
  producción para generar/cancelar (como antes); SM de OB u OR, ``R-PRODUCCION-OB``
  para ver y ``C-PRODUCCION-OB`` (o el gate de producción) para generar/cancelar.
  Cada quien ve solo las SM de los orígenes que puede leer.
- Al crear una SM desde una OB, su ``centro_confeccion`` queda como ``proveedor``
  de la OB (el ``PATCH`` de la OB ya no lo cambia). Al cancelarla, vuelve al de la
  SM más reciente no cancelada de esa OB, o a ``None`` (bordado interno).
- Costos: ``total``, ``precio_unitario`` e ``importe`` solo
  con ``R-PRODUCCION-COSTOS`` (#1211).
- Detalle: ``recepciones`` (RC de WMS) y ``facturas_proveedor`` (maquila en CxP);
  listado: ``recepcion_folio`` (#1239).
- ``POST {id}/cerrar/``: 400; la SM queda ``RECIBIDA`` al recibir todas sus piezas
  en WMS (``compras/recepciones/onboarding/`` con ``salida_maquila``) o al recibir
  con ``cerrar_salida_maquila``.
- Detalle: cada renglón de ``detalles`` trae ``cantidad_recibida`` y
  ``cantidad_pendiente`` (lo recibido con la SM; en SM de OP, por ``op_detalle``).
- ``piezas_recibidas`` (lo que regresó en sus recepciones) y ``piezas_faltantes``
  (enviadas − recibidas): en una SM Recibida, lo que no regresó del maquilero.
  Anotadas en la misma consulta.
- ``POST {id}/cancelar/``.
- EC-1046: ``?search=`` en el listado y ``resumen/`` (salidas por estatus con los
  filtros del listado salvo ``estatus``). Sin ``search`` el listado no cambia.

No mueve inventario (la OP ya consumió la materia prima). Siempre la empresa
activa, superusuario incluido (decisión #361 de producción). Escrituras: solo
producción, superusuario o admin de empresa.
"""
from decimal import Decimal

from django.db import transaction
from django.db.models import F, IntegerField, Min, OuterRef, Prefetch, Q, Subquery, Sum, Window
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from django.utils import timezone
from rest_framework import mixins, serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet
from nucleo.kpis import entero_param, error_de_parametro, validar_parametros
from nucleo.selectores import q_param

from compras.models import Recepcion
from finanzas.models import FacturaProveedor
from django.db.models.functions import Coalesce
from django_filters.rest_framework import DjangoFilterBackend
from nucleo.listados import (
    BusquedaSoloListadoFilter, ListadoEstrictoMixin, ListadoPaginableMixin, OrdenamientoDeVista,
    nombre_para_mostrar_usuario,
)
from catalogo.tallas import en_orden_de_talla
from nucleo.models import SerieFolio
from nucleo.permisos import CODIGOS_PRODUCCION_OB, CODIGOS_PRODUCCION_OP, LecturaPorCodigo, permisos_de_la_peticion
from produccion.models import (
    OrdenBordadoDetalle, OrdenesBordado, OrdenesReflejante, OrdenReflejanteDetalle, OrdenProduccion, OrdenProduccionDetalle, SalidaMaquila, SalidaMaquilaDetalle,
)
from produccion.api.serializers import CanceladoPorNombreMixin
from produccion.scope import ordenes_bordado_visibles, ordenes_produccion_visibles, ordenes_reflejante_visibles
from terceros.models import Proveedor


class SalidaMaquilaDetalleSerializer(serializers.ModelSerializer):
    descripcion = serializers.CharField(max_length=255, required=False, allow_blank=True)
    # > 0 (#1088): una maquila sin precio no es válida.
    precio_unitario = serializers.DecimalField(
        max_digits=14, decimal_places=4, min_value=Decimal("0.0001"), required=False,
        error_messages={"min_value": "El precio de maquila debe ser mayor que 0."},
    )
    cantidad = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal("0.01"))

    class Meta:
        model = SalidaMaquilaDetalle
        fields = ["id", "op_detalle", "ob_detalle", "or_detalle", "descripcion", "cantidad", "precio_unitario", "importe"]
        read_only_fields = ["id", "importe"]
        extra_kwargs = {"op_detalle": {"required": False, "allow_null": True,
                                       "queryset": OrdenProduccionDetalle.objects.none()},
                        "ob_detalle": {"required": False, "allow_null": True,
                                       "queryset": OrdenBordadoDetalle.objects.none()},
                        "or_detalle": {"required": False, "allow_null": True,
                                       "queryset": OrdenReflejanteDetalle.objects.none()}}


class SalidaMaquilaSerializer(CanceladoPorNombreMixin, serializers.ModelSerializer):
    detalles = SalidaMaquilaDetalleSerializer(many=True, required=False)
    op_folio = serializers.CharField(source="op.folio_op", read_only=True, allow_null=True, default=None)
    ob_folio = serializers.CharField(source="ob.folio_bordado", read_only=True, allow_null=True, default=None)
    orden_r_folio = serializers.CharField(source="orden_r.folio_reflejante", read_only=True, allow_null=True,
                                          default=None)
    # Documento de origen, para mostrar de dónde viene cada SM.
    origen = serializers.SerializerMethodField()
    origen_id = serializers.SerializerMethodField()
    origen_folio = serializers.SerializerMethodField()
    # Para pantalla: "SM-00012 · OR-00006" (el folio no cambia).
    folio_display = serializers.SerializerMethodField()

    def get_folio_display(self, obj):
        return f"{obj.folio} · {self.get_origen_folio(obj)}"

    def get_origen(self, obj):
        return "OB" if obj.ob_id else "OR" if obj.orden_r_id else "OP"

    def get_origen_id(self, obj):
        return obj.ob_id or obj.orden_r_id or obj.op_id

    def get_origen_folio(self, obj):
        if obj.ob_id:
            return obj.ob.folio_bordado
        if obj.orden_r_id:
            return obj.orden_r.folio_reflejante
        return obj.op.folio_op
    centro_confeccion_nombre = serializers.CharField(source="centro_confeccion.nombre", read_only=True)
    sucursal_nombre = serializers.CharField(source="sucursal.nombre", read_only=True, default=None)
    usuario_nombre = serializers.SerializerMethodField()

    def get_usuario_nombre(self, obj):
        return nombre_para_mostrar_usuario(obj.usuario)

    recepciones = serializers.SerializerMethodField()
    facturas_proveedor = serializers.SerializerMethodField()
    piezas_recibidas = serializers.SerializerMethodField()
    piezas_faltantes = serializers.SerializerMethodField()

    def get_piezas_recibidas(self, obj):
        return _n(getattr(obj, "piezas_recibidas", 0) or 0)

    def get_piezas_faltantes(self, obj):
        return _n(max(obj.total_piezas - (getattr(obj, "piezas_recibidas", 0) or 0), 0))

    def get_recepciones(self, obj):
        """Recepciones (RC) con que WMS recibió la SM (#1239); ``prefetch`` en el detalle."""
        return [
            {"id": r.pk, "folio": r.folio, "estatus": r.estatus, "fecha_recepcion": r.fecha_recepcion}
            for r in obj.recepciones.all() if r.activo
        ]

    def get_facturas_proveedor(self, obj):
        """Facturas de maquila en CxP (#1239). ``total`` solo con ``R-PRODUCCION-COSTOS``."""
        ve = self._ve_costos()
        filas = []
        for f in obj.facturas_proveedores.all():
            if not f.activo:
                continue
            fila = {"id": f.pk, "folio": f.folio, "estatus": f.estatus, "recepcion": f.recepcion_id}
            if ve:
                fila["total"] = f"{f.total:.2f}"  # string con 2 decimales, como el serializer (#1296)
            filas.append(fila)
        return filas

    def _ve_costos(self):
        """``R-PRODUCCION-COSTOS`` (#1211, como el costo de maquila de la OP, #1135)."""
        request = self.context.get("request")
        if request is None or not getattr(request, "user", None):
            return False
        from produccion.api.serializers import PERMISO_COSTOS_PRODUCCION
        return PERMISO_COSTOS_PRODUCCION in permisos_de_la_peticion(request)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if not self._ve_costos():
            data.pop("total", None)
            for d in data.get("detalles") or []:
                d.pop("precio_unitario", None)
                d.pop("importe", None)
        if "detalles" in data and instance.pk:
            # Detalle: lo recibido y pendiente por renglón (una consulta).
            from compras.services.maquila import recibido_por_renglon_sm

            recibido = recibido_por_renglon_sm(instance, instance.detalles.all())
            for d in data["detalles"]:
                r = recibido.get(d["id"], Decimal("0"))
                d["cantidad_recibida"] = _n(r)
                d["cantidad_pendiente"] = _n(max(Decimal(str(d["cantidad"])) - r, Decimal("0")))
        return data
    estatus_display = serializers.CharField(source="get_estatus_display", read_only=True)
    fecha_envio = serializers.DateField(required=False)

    class Meta:
        model = SalidaMaquila
        fields = [
            "id", "folio", "folio_display", "estatus", "estatus_display", "origen", "origen_id", "origen_folio",
            "op", "op_folio", "ob", "ob_folio", "orden_r", "orden_r_folio",
            "centro_confeccion", "centro_confeccion_nombre", "sucursal", "sucursal_nombre",
            "fecha_envio", "fecha_compromiso", "fecha_recepcion",
            "total_piezas", "piezas_recibidas", "piezas_faltantes",
            "total", "observaciones", "usuario", "usuario_nombre", "created_at", "detalles",
            "recepciones", "facturas_proveedor",
            "motivo_cancelacion", "fecha_cancelacion", "cancelado_por", "cancelado_por_nombre",
        ]
        read_only_fields = ["folio", "estatus", "sucursal", "fecha_recepcion", "total_piezas", "total",
                            "usuario", "created_at", "motivo_cancelacion", "fecha_cancelacion", "cancelado_por"]
        extra_kwargs = {"centro_confeccion": {"required": False}, "op": {"required": False},
                        "ob": {"required": False}, "orden_r": {"required": False}}

    def get_fields(self):
        fields = super().get_fields()
        user = getattr(self.context.get("request"), "user", None)
        empresa_id = getattr(user, "empresa_id", None)
        # EC-871: solo OP de las sucursales del usuario (mismo alcance que el listado de OP).
        fields["op"].queryset = ordenes_produccion_visibles(OrdenProduccion.objects.filter(activo=True), user)
        fields["ob"].queryset = ordenes_bordado_visibles(OrdenesBordado.objects.filter(activo=True), user)
        fields["orden_r"].queryset = ordenes_reflejante_visibles(OrdenesReflejante.objects.filter(activo=True), user)
        fields["centro_confeccion"].queryset = Proveedor.objects.filter(empresa_id=empresa_id)
        if "detalles" in fields:
            hijos = fields["detalles"].child.fields
            hijos["op_detalle"].queryset = OrdenProduccionDetalle.objects.filter(op__empresa_id=empresa_id)
            hijos["ob_detalle"].queryset = OrdenBordadoDetalle.objects.filter(ob__empresa_id=empresa_id)
            hijos["or_detalle"].queryset = OrdenReflejanteDetalle.objects.filter(orden_r__empresa_id=empresa_id)
        return fields

    def validate(self, attrs):
        op, ob, orr = attrs.get("op"), attrs.get("ob"), attrs.get("orden_r")
        enviados = [k for k, v in (("op", op), ("ob", ob), ("orden_r", orr)) if v is not None]
        if len(enviados) != 1:
            # La llave es la del primer origen enviado (o ``op`` si no llegó ninguno).
            raise ValidationError({(enviados or ["op"])[0]: "Indica el documento de origen: OP, OB u OR (solo uno)."})
        if op is not None and op.estatus_op == OrdenProduccion.EstatusOrdenProduccion.CANCELADO:
            raise ValidationError({"op": "La OP está cancelada."})
        if ob is not None and ob.estatus_bordado == OrdenesBordado.EstatusBordado.CANCELADO_LEGACY:
            raise ValidationError({"ob": "La OB está cancelada."})
        if orr is not None and orr.estatus_reflejante == OrdenesReflejante.EstatusReflejante.CANCELADO:
            raise ValidationError({"orden_r": "La OR está cancelada."})
        # La OR no tiene maquilero propio: se indica en la salida.
        maquilero = attrs.get("centro_confeccion") or (
            op.centro_confeccion if op else ob.proveedor if ob else None)
        if maquilero is None:
            sigla = "OP" if op else "OB" if ob else "OR"
            raise ValidationError({"centro_confeccion": f"Indica el centro de confección (la {sigla} no tiene)."})
        # La OB también sale a un centro de bordado, que no confecciona OP; su rechazo dice la causa.
        if ob is not None:
            if not maquilero.activo:
                raise ValidationError({"centro_confeccion": "El proveedor está dado de baja."})
            if not (maquilero.es_maquilero or maquilero.es_bordador):
                raise ValidationError({"centro_confeccion": "El proveedor no es maquilero ni bordador."})
        elif not (maquilero.activo and maquilero.es_maquilero):
            raise ValidationError({"centro_confeccion": "El proveedor no está activo como maquilero."})
        attrs["centro_confeccion"] = maquilero
        envio = attrs.get("fecha_envio") or timezone.localdate()
        compromiso = attrs.get("fecha_compromiso")
        if compromiso and compromiso < envio:
            raise ValidationError({"fecha_compromiso": "No puede ser anterior a la fecha de envío."})
        sigla, doc = ("OP", op) if op else ("OB", ob) if ob else ("OR", orr)
        propio = {"OP": "op_detalle", "OB": "ob_detalle", "OR": "or_detalle"}[sigla]
        fk_doc = {"OP": "op_id", "OB": "ob_id", "OR": "orden_r_id"}[sigla]
        detalles = attrs.get("detalles") or []
        for d in detalles:
            # #1221: renglón de otro tipo que el origen ≠ renglón de otro documento.
            if any(d.get(c) is not None for c in ("op_detalle", "ob_detalle", "or_detalle") if c != propio):
                raise ValidationError({"detalles": f"La salida es de la {sigla}: sus renglones van con {propio}."})
            if d.get(propio) is not None and getattr(d[propio], fk_doc) != doc.pk:
                raise ValidationError({"detalles": f"Un renglón no pertenece a la {sigla}."})
        if sigla != "OP":
            # #1218: OB/OR no tienen costo de maquila; se captura por renglón.
            if not detalles:
                raise ValidationError({"detalles": (
                    f"Para una salida desde {sigla} captura los renglones con su precio_unitario.")})
            if any(d.get("precio_unitario") is None for d in detalles):
                raise ValidationError({"precio_unitario": (
                    f"La {sigla} no tiene costo de maquila: indica el precio_unitario de cada renglón (mayor que 0).")})
        return attrs


class SalidaMaquilaListSerializer(SalidaMaquilaSerializer):
    """Mismo renglón sin ``detalles``, ``recepciones`` ni ``facturas_proveedor``:
    serializarlos costaba consultas por salida. En su lugar ``recepcion_folio``,
    el folio de la última recepción, anotado en la consulta del listado (#1239)."""

    recepcion_folio = serializers.CharField(read_only=True, default=None)

    class Meta(SalidaMaquilaSerializer.Meta):
        fields = [
            f for f in SalidaMaquilaSerializer.Meta.fields
            if f not in ("detalles", "recepciones", "facturas_proveedor")
        ] + ["recepcion_folio"]


TIPOS_SERIE_SM = ["Salida a Maquila", "SALIDA_MAQUILA", "SM"]
# ``cancelado_por``: ``cancelado_por_nombre`` (EC-966) sin consulta por fila.
_RELACIONES = ("op", "ob", "orden_r", "centro_confeccion", "sucursal", "usuario", "cancelado_por")


def _detalles_en_orden():
    """``detalles`` de la SM por línea de origen (en el orden en que se capturaron) y,
    dentro, por la talla de su renglón de OB/OR/OP de chica a grande (EC-1080). La talla
    y la línea salen en el mismo SELECT del prefetch (JOINs, ``MIN(id) OVER``): sin
    consultas por renglón. Lo recibido por renglón se empata por ``id``, no por posición.
    Con la caché del orden fría, una consulta más al catálogo de tallas (una vez por
    proceso y por TTL, ``catalogo.tallas.orden_tallas``)."""
    entero = IntegerField()
    linea = (
        Coalesce("ob_detalle__pedido_detalle_id", "or_detalle__pedido_detalle_id",
                 "op_detalle__pedido_detalle_id", output_field=entero),
        Coalesce("op_detalle__producto_variante__producto_id",
                 "op_detalle__variante_produccion__producto_base_id", output_field=entero),
        Coalesce("op_detalle__producto_variante__color_id",
                 "op_detalle__variante_produccion__color_id", output_field=entero),
    )
    qs = SalidaMaquilaDetalle.objects.alias(
        _talla_sm=Coalesce(
            "ob_detalle__talla_id", "or_detalle__talla_id", "op_detalle__producto_variante__talla_id",
            "op_detalle__variante_produccion__talla_id", output_field=entero,
        ),
        _linea_sm=Window(Min("pk"), partition_by=[F("salida_id"), *linea]),
    )
    return Prefetch("detalles", queryset=en_orden_de_talla(qs, "_linea_sm", campo="_talla_sm"))


# Recepción y factura de maquila del detalle (#1239), sin el PDF binario de la factura.
_PREFETCH_DOCUMENTOS = (
    Prefetch("recepciones", queryset=Recepcion.objects.only(
        "id", "folio", "estatus", "fecha_recepcion", "activo", "salida_maquila_id").order_by("id")),
    Prefetch("facturas_proveedores", queryset=FacturaProveedor.objects.only(
        "id", "folio", "estatus", "total", "activo", "recepcion_id", "salida_maquila_id").order_by("id")),
)


def _n(valor):
    """Piezas sin ceros de sobra: ``20``, ``15``, ``5.5`` (#1222)."""
    return f"{Decimal(str(valor)).normalize():f}"


def _serie_sm(empresa_id, sucursal_id):
    """Serie SM de la sucursal (#1091: una por sucursal). Si la sucursal no
    tiene, se da de alta al primer uso con el formato de la serie SM existente
    de la empresa; el prefijo lleva el id de la sucursal (``SM61``) porque el
    folio es único por empresa. Mismo patrón que la serie de pólizas."""
    if SerieFolio.resolve(empresa_id, sucursal_id, TIPOS_SERIE_SM, lock=True) is not None:
        return
    molde = (
        SerieFolio.objects.filter(empresa_id=empresa_id, tipo_documento__in=TIPOS_SERIE_SM)
        .order_by("id_serie_folio").first()
    )
    serie, creada = SerieFolio.objects.get_or_create(
        sucursal_id=sucursal_id, tipo_documento="Salida a Maquila", serie=f"SM{sucursal_id}",
        defaults={
            "empresa_id": empresa_id, "folio_actual": 0,
            "relleno_ceros": molde.relleno_ceros if molde else 5,
            "separador": molde.separador if molde else "-",
        },
    )
    if not creada and not serie.activo:
        serie.activo = True
        serie.save(update_fields=["activo", "updated_at"])


def _descripcion(det):
    v = det.producto_variante or det.variante_produccion
    if v is None:
        return f"Renglón {det.pk}"
    return getattr(v, "sku", None) or str(v)


def _descripcion_ob(det):
    # Muestra (``producto`` nulo, EC-964): su nombre externo en lugar del producto.
    nombre = getattr(det.producto, "nombre", None) if det.producto_id else (
        getattr(det.pedido_detalle, "producto_nombre_externo", None)
    )
    partes = [nombre, getattr(det.talla, "nombre", None), getattr(det.color, "nombre", None)]
    return " ".join(p for p in partes if p) or f"Renglón {det.pk}"


def _exigir_produccion(user):
    """Mismo gate que el resto de producción, pero sin permiso responde 403
    (EC-871), no el 400 ``{"permiso": ...}`` de ``_require_produccion``."""
    from produccion.api.views import _require_produccion
    try:
        _require_produccion(user)
    except ValidationError as exc:
        raise PermissionDenied(exc.detail.get("permiso") if isinstance(exc.detail, dict) else None)


PERMISO_SM_SERVICIO = "C-PRODUCCION-OB"  # SM de OB u OR (bordado cubre ambas)


def _exigir_por_origen(request, es_op):
    """SM de OP: el gate de producción de siempre. SM de OB/OR: además pasa con
    ``C-PRODUCCION-OB`` (almacén de bordados, sin permisos de OP)."""
    if not es_op and PERMISO_SM_SERVICIO in permisos_de_la_peticion(request):
        return
    _exigir_produccion(request.user)


def _recalcular_proveedor_ob(ob_id):
    """Al cancelar una SM de OB, el proveedor de la OB vuelve al centro de la SM
    más reciente no cancelada; sin ninguna, ``None`` (bordado interno)."""
    ob = OrdenesBordado.objects.select_for_update().get(pk=ob_id)
    vigente = (
        SalidaMaquila.objects.filter(ob_id=ob_id, activo=True)
        .exclude(estatus=SalidaMaquila.Estatus.CANCELADA)
        .order_by("-id").values_list("centro_confeccion_id", flat=True).first()
    )
    if ob.proveedor_id != vigente:
        ob.proveedor_id = vigente
        ob.save(update_fields=["proveedor"])


_PARAM_BUSQUEDA_SM = OpenApiParameter("search", OpenApiTypes.STR, description=(
    "EC-1046: contiene, sin distinguir mayúsculas: folio de la SM, folio de su origen (OP/OB/OR), "
    "maquilero (`centro_confeccion_nombre`) o folio de su última recepción (`recepcion_folio`). "
    "Byte nulo → 400."))
_PARAMS_FILTRO_SM = [
    OpenApiParameter("origen", OpenApiTypes.STR, description="`OP`, `OB` u `OR`."),
    OpenApiParameter("op", OpenApiTypes.INT), OpenApiParameter("ob", OpenApiTypes.INT),
    OpenApiParameter("orden_r", OpenApiTypes.INT), OpenApiParameter("centro_confeccion", OpenApiTypes.INT),
]


def _ultima_recepcion_folio():
    """Folio de la última recepción no cancelada de la SM (``OuterRef("pk")``): el
    ``recepcion_folio`` del listado (#1239) y la búsqueda (EC-1046)."""
    return Subquery(
        Recepcion.objects.filter(salida_maquila=OuterRef("pk"), activo=True)
        .exclude(estatus=Recepcion.EstatusRecepcion.CANCELADA)
        .order_by("-id").values("folio")[:1]
    )


_PARAM_ORDEN_SM = OpenApiParameter("ordering", OpenApiTypes.STR, description=(
    "EC-1063: columnas separadas por coma, `-` para descendente: `folio`, `origen` (folio de la OP/OB/OR), "
    "`centro_confeccion_nombre`, `fecha_envio`, `fecha_compromiso`, `total_piezas`, `recepcion_folio` y "
    "`total` (sólo con `R-PRODUCCION-COSTOS`; sin él → 400). Nulos al final y desempate `-id`. Sin él, "
    "la más reciente primero. Otro nombre (también `detalles`) → 400. Un parámetro que el listado no "
    "soporta también → 400 (`parametros`)."))


@extend_schema_view(
    list=extend_schema(parameters=[
        *_PARAMS_FILTRO_SM,
        OpenApiParameter("estatus", OpenApiTypes.STR, description="`ENVIADA`, `RECIBIDA` o `CANCELADA`."),
        _PARAM_BUSQUEDA_SM, _PARAM_ORDEN_SM,
    ]),
    resumen=extend_schema(
        parameters=[*_PARAMS_FILTRO_SM, _PARAM_BUSQUEDA_SM],
        responses={200: OpenApiTypes.OBJECT},
        description=(
            "EC-1046: salidas por `estatus` (todas las opciones del modelo, con su etiqueta) más el "
            "total, con el alcance y los filtros del listado salvo `estatus`: `{total: {salidas}, "
            "por_estatus: [{estatus, estatus_display, salidas}]}`. Parámetro no soportado (incluido "
            "`estatus`) → 400."
        ),
    ),
)
class SalidaMaquilaViewSet(ListadoEstrictoMixin, ListadoPaginableMixin, mixins.ListModelMixin,
                           mixins.RetrieveModelMixin, mixins.CreateModelMixin, GenericViewSet):
    serializer_class = SalidaMaquilaSerializer
    permission_classes = [IsAuthenticated, LecturaPorCodigo]
    codigos_lectura = {"list": CODIGOS_PRODUCCION_OP + CODIGOS_PRODUCCION_OB,
                       "retrieve": CODIGOS_PRODUCCION_OP + CODIGOS_PRODUCCION_OB,
                       "resumen": CODIGOS_PRODUCCION_OP + CODIGOS_PRODUCCION_OB}
    # EC-1063: listado estricto y ``?ordering=`` con lista blanca explícita: sin
    # ``detalles`` (anidado: repetiría filas) y ``total`` sólo con el permiso de costos.
    filter_backends = [DjangoFilterBackend, BusquedaSoloListadoFilter, OrdenamientoDeVista]
    parametros_listado = frozenset({
        "origen", "op", "ob", "orden_r", "centro_confeccion", "estatus", "search", "ordering", "limit", "offset",
    })
    ordering_fields = [
        "folio", "origen", "centro_confeccion_nombre", "fecha_envio", "fecha_compromiso", "total_piezas",
        "recepcion_folio", "total",
    ]
    ordering_rutas = {"origen": "orden_origen", "centro_confeccion_nombre": "centro_confeccion__nombre"}

    def get_ordering_anotaciones(self, request):
        # ``origen_folio`` de la fila: la OB, la OR o la OP, en ese orden.
        return {"orden_origen": Coalesce("ob__folio_bordado", "orden_r__folio_reflejante", "op__folio_op")}

    def _validar_orden_por_total(self, request):
        """``?ordering=total`` sin ``R-PRODUCCION-COSTOS`` → 400: ordenar por un importe que
        la fila oculta dejaría deducirlo (como #837 en compras)."""
        from produccion.api.serializers import PERMISO_COSTOS_PRODUCCION
        pedidos = {c.strip().lstrip("-") for c in (request.query_params.get("ordering") or "").split(",")}
        if "total" in pedidos and PERMISO_COSTOS_PRODUCCION not in permisos_de_la_peticion(request):
            raise error_de_parametro(
                "ordering", f"Ordenar por `total` requiere el permiso {PERMISO_COSTOS_PRODUCCION}.")

    def get_queryset(self):
        # EC-871: empresa activa + sucursales del usuario (la SM lleva la sucursal
        # de su OP), el mismo alcance que la OP: lo que no ve en OP da 404 aquí.
        from compras.services.maquila import recibido_sm_subquery

        qs = (
            ordenes_produccion_visibles(SalidaMaquila.objects.filter(activo=True), self.request.user)
            .select_related(*_RELACIONES)
            .annotate(piezas_recibidas=recibido_sm_subquery(OuterRef("pk")))
            .order_by("-id")
        )
        # Cada origen con su permiso de lectura: OP con R-PRODUCCION-OP, OB/OR con
        # R-PRODUCCION-OB (superusuario y admin traen todos en permisos_efectivos).
        permisos = permisos_de_la_peticion(self.request)
        if not any(c in permisos for c in CODIGOS_PRODUCCION_OP):
            qs = qs.filter(op__isnull=True)
        if not any(c in permisos for c in CODIGOS_PRODUCCION_OB):
            qs = qs.filter(op__isnull=False)
        if self.action == "retrieve":
            qs = qs.prefetch_related(_detalles_en_orden(), *_PREFETCH_DOCUMENTOS)
        p = self.request.query_params
        # ``entero_param`` (#1780): ``isdigit()`` aceptaba dígitos no ASCII; ``²`` daba
        # 500 en ``int()`` y ``٣`` filtraba como ``3``.
        for param, campo in (("op", "op_id"), ("ob", "ob_id"), ("orden_r", "orden_r_id"),
                             ("centro_confeccion", "centro_confeccion_id")):
            valor = entero_param(self.request, param)
            if valor is not None:
                qs = qs.filter(**{campo: valor})
        origen = (p.get("origen") or "").upper()
        if origen:
            if origen not in ("OP", "OB", "OR"):
                raise ValidationError({"origen": ["Opciones: OP, OB, OR."]})
            campo = {"OP": "op", "OB": "ob", "OR": "orden_r"}[origen]
            qs = qs.filter(**{f"{campo}__isnull": False})
        # ``resumen/`` desglosa justo por estatus: no lo filtra (y lo rechaza, 400).
        if p.get("estatus") and self.action != "resumen":
            if p["estatus"] not in SalidaMaquila.Estatus.values:
                raise ValidationError({"estatus": [f"Opciones: {', '.join(SalidaMaquila.Estatus.values)}."]})
            qs = qs.filter(estatus=p["estatus"])
        # ``?search=`` solo en el listado y su resumen: en el detalle sacaría la SM y
        # daría 404 sobre una visible (#1261).
        if self.action in ("list", "resumen"):
            texto = q_param(self.request, "search")
            if texto:
                qs = qs.alias(recepcion_folio_busqueda=_ultima_recepcion_folio()).filter(
                    Q(folio__icontains=texto)
                    | Q(op__folio_op__icontains=texto)
                    | Q(ob__folio_bordado__icontains=texto)
                    | Q(orden_r__folio_reflejante__icontains=texto)
                    | Q(centro_confeccion__nombre__icontains=texto)
                    | Q(recepcion_folio_busqueda__icontains=texto)
                )
        return qs

    @action(detail=False, methods=["get"], url_path="resumen")
    def resumen(self, request):
        from produccion.api.views import _resumen_por_estatus
        validar_parametros(request, {"origen", "op", "ob", "orden_r", "centro_confeccion", "search"})
        return Response(_resumen_por_estatus(
            self.get_queryset(), "estatus", SalidaMaquila.Estatus.choices, clave="salidas",
        ))

    def list(self, request, *args, **kwargs):
        # El listado no lleva renglones (sin consultas por fila); el folio de la
        # última recepción va en la misma consulta (#1239).
        self._validar_orden_por_total(request)
        # ``?ordering=`` (EC-1063); sin él, el ``-id`` de siempre.
        qs = self.filter_queryset(self.get_queryset().annotate(recepcion_folio=_ultima_recepcion_folio()))
        contexto = self.get_serializer_context()
        # ``?limit=&offset=`` opcional (EC-1025); sin ``limit``, el arreglo de siempre.
        page = self.paginate_queryset(qs)
        if page is not None:
            return self.get_paginated_response(
                SalidaMaquilaListSerializer(page, many=True, context=contexto).data
            )
        return Response(SalidaMaquilaListSerializer(qs, many=True, context=contexto).data)

    @transaction.atomic
    def perform_create(self, serializer):
        user = self.request.user
        datos = serializer.validated_data
        _exigir_por_origen(self.request, datos.get("op") is not None)
        renglones = datos.pop("detalles", None)
        # Bloquea el documento de origen: dos SM simultáneas no rebasan juntas el tope (#1088).
        if datos.get("op") is not None:
            doc = OrdenProduccion.objects.select_for_update().get(pk=datos["op"].pk)
            if doc.estatus_op == OrdenProduccion.EstatusOrdenProduccion.CANCELADO:
                raise ValidationError({"op": "La OP está cancelada: no admite salidas a maquila."})
            sigla, precio_op = "OP", doc.costo_maquila_unitario or Decimal("0")
            base = doc.orden_produccion_detalle.filter(activo=True)
            if not renglones:
                renglones = [
                    {"op_detalle": d, "cantidad": d.cantidad, "precio_unitario": precio_op}
                    for d in base.select_related("producto_variante", "variante_produccion")
                ]
            programado = base.aggregate(t=Sum("cantidad"))["t"] or Decimal("0")
            enviadas = SalidaMaquilaDetalle.objects.filter(salida__op=doc)
            base_por_pk = {}
        else:
            # OB / OR: sus renglones; no tienen costo de maquila (precio por renglón).
            if datos.get("ob") is not None:
                doc, sigla, campo_det = OrdenesBordado.objects.select_for_update().get(pk=datos["ob"].pk), "OB", "ob_detalle"
                enviadas = SalidaMaquilaDetalle.objects.filter(salida__ob=doc)
            else:
                doc, sigla, campo_det = (OrdenesReflejante.objects.select_for_update().get(pk=datos["orden_r"].pk),
                                         "OR", "or_detalle")
                enviadas = SalidaMaquilaDetalle.objects.filter(salida__orden_r=doc)
            if (sigla == "OB" and doc.estatus_bordado == OrdenesBordado.EstatusBordado.CANCELADO_LEGACY) or (
                    sigla == "OR" and doc.estatus_reflejante == OrdenesReflejante.EstatusReflejante.CANCELADO):
                raise ValidationError({"ob" if sigla == "OB" else "orden_r": f"La {sigla} está cancelada: no admite salidas a maquila."})
            precio_op = Decimal("0")
            base = list(doc.detalles.select_related("producto", "talla", "color", "pedido_detalle"))
            if not renglones:
                renglones = [{campo_det: d, "cantidad": Decimal(str(d.cantidad))} for d in base]
            programado = sum((Decimal(str(d.cantidad)) for d in base), Decimal("0"))
            base_por_pk = {d.pk: d for d in base}
        if not renglones:
            raise ValidationError({"detalles": [f"La {sigla} no tiene renglones; captura los de la salida."]})
        if any((precio_op if r.get("precio_unitario") is None else r["precio_unitario"]) <= 0 for r in renglones):
            raise ValidationError({"precio_unitario": [
                f"La {sigla} no tiene costo de maquila: indica el precio_unitario de cada renglón (mayor que 0)."
            ]})
        # Tope total por documento (#1088): Σ piezas de sus SM no canceladas + esta
        # ≤ Σ piezas de sus renglones.
        enviado = (
            enviadas.filter(salida__activo=True).exclude(salida__estatus=SalidaMaquila.Estatus.CANCELADA)
            .aggregate(t=Sum("cantidad"))["t"] or Decimal("0")
        )
        nuevo = sum((r["cantidad"] for r in renglones), Decimal("0"))
        if enviado + nuevo > programado:
            raise ValidationError({"detalles": [
                f"La salida excede las piezas de la {sigla}: {_n(programado)} programadas, "
                f"{_n(enviado)} ya enviadas a maquila; quedan {_n(max(programado - enviado, Decimal('0')))}."
            ]})
        try:
            _serie_sm(doc.empresa_id, doc.sucursal_id)
            folio = SerieFolio.consumir_siguiente_folio(
                doc.empresa_id, doc.sucursal_id, TIPOS_SERIE_SM,
                descripcion_documento="Salida a Maquila", unico_en=SalidaMaquila,  # #1957
            )
        except Exception as exc:  # serie no configurada / agotada
            raise ValidationError({"folio": [str(getattr(exc, "message", exc))]})
        sm = serializer.save(
            empresa_id=doc.empresa_id, sucursal_id=doc.sucursal_id, folio=folio, usuario=user,
            fecha_envio=serializer.validated_data.get("fecha_envio") or timezone.localdate(),
        )
        filas, piezas, total = [], Decimal("0"), Decimal("0")
        for r in renglones:
            precio = r.get("precio_unitario")
            precio = precio_op if precio is None else precio
            importe = (r["cantidad"] * precio).quantize(Decimal("0.01"))
            det, det_ob, det_or = r.get("op_detalle"), r.get("ob_detalle"), r.get("or_detalle")
            # El renglón ya leído en ``base`` (con sus JOINs): la descripción no
            # consulta producto/talla/color/pedido_detalle por renglón.
            det_servicio = det_ob or det_or
            if det_servicio is not None:
                det_servicio = base_por_pk.get(det_servicio.pk, det_servicio)
            filas.append(SalidaMaquilaDetalle(
                salida=sm, op_detalle=det, ob_detalle=det_ob, or_detalle=det_or, cantidad=r["cantidad"],
                precio_unitario=precio, importe=importe,
                descripcion=(r.get("descripcion") or (_descripcion(det) if det else "")
                             or (_descripcion_ob(det_servicio) if det_servicio else "") or "Prenda")[:255],
            ))
            piezas += r["cantidad"]
            total += importe
        SalidaMaquilaDetalle.objects.bulk_create(filas)
        if sigla == "OB" and doc.proveedor_id != sm.centro_confeccion_id:
            # El proveedor de la OB solo cambia con una salida real.
            doc.proveedor_id = sm.centro_confeccion_id
            doc.save(update_fields=["proveedor"])
        sm.total_piezas, sm.total = piezas, total
        sm.save(update_fields=["total_piezas", "total", "updated_at"])

    def create(self, request, *args, **kwargs):
        # 403 antes de validar el cuerpo: sin gate de producción ni C-PRODUCCION-OB
        # no hay origen posible; el origen exacto se revisa en perform_create.
        if PERMISO_SM_SERVICIO not in permisos_de_la_peticion(request):
            _exigir_produccion(request.user)
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        sm = SalidaMaquila.objects.prefetch_related(_detalles_en_orden()).select_related(*_RELACIONES).get(
            pk=serializer.instance.pk
        )
        return Response(SalidaMaquilaSerializer(sm, context=self.get_serializer_context()).data,
                        status=status.HTTP_201_CREATED)

    def _cambiar(self, request, nuevo, permitido_desde):
        _exigir_por_origen(request, self.get_object().op_id is not None)
        motivo = None
        if nuevo == SalidaMaquila.Estatus.CANCELADA:
            from produccion.services.cancelacion_service import motivo_de
            motivo = motivo_de(request.data)
        with transaction.atomic():
            sm = self.get_queryset().select_for_update(of=("self",)).get(pk=self.get_object().pk)
            if sm.estatus not in permitido_desde:
                raise ValidationError({"estatus": [f"No se puede pasar de {sm.get_estatus_display()} a {nuevo.label}."]})
            # Con recepciones activas la SM ya no se cancela (#1294): el faltante se
            # cierra desde la recepción con ``cerrar_salida_maquila``.
            if nuevo == SalidaMaquila.Estatus.CANCELADA and sm.recepciones.filter(activo=True).exclude(
                estatus=Recepcion.EstatusRecepcion.CANCELADA
            ).exists():
                raise ValidationError({"estatus": [
                    "La SM ya tiene recepciones; cierra el faltante desde la recepción."
                ]})
            antes = sm.estatus
            sm.estatus = nuevo
            campos = ["estatus", "updated_at"]
            if motivo is not None:
                from auditoria.models import AuditoriaEvento
                from nucleo.middleware import ip_auditoria
                from produccion.services.cancelacion_service import sellar
                campos += sellar(sm, request.user, motivo)
                AuditoriaEvento.objects.create(
                    empresa_id=sm.empresa_id, usuario=request.user, modulo="produccion", accion="CANCELAR",
                    tabla=SalidaMaquila._meta.db_table, id_registro=str(sm.pk),
                    antes_json={"estatus": antes, "folio": sm.folio},
                    despues_json={"estatus": nuevo, "folio": sm.folio, "motivo": motivo},
                    ip=ip_auditoria(request),
                    user_agent=request.META.get("HTTP_USER_AGENT"),
                )
            if nuevo == SalidaMaquila.Estatus.RECIBIDA:
                sm.fecha_recepcion = timezone.now()
                campos.append("fecha_recepcion")
            sm.save(update_fields=campos)
            if nuevo == SalidaMaquila.Estatus.CANCELADA and sm.ob_id is not None:
                _recalcular_proveedor_ob(sm.ob_id)
        return Response(SalidaMaquilaSerializer(sm, context=self.get_serializer_context()).data)

    @action(detail=True, methods=["post"], url_path="cerrar")
    def cerrar(self, request, pk=None):
        """Ya no se cierra a mano: la SM queda Recibida al recepcionarla en WMS
        (``compras/recepciones/onboarding/`` con ``salida_maquila``), que además
        registra la recepción y crea la factura de maquila para CxP.
        Antes: ``self._cambiar(request, SalidaMaquila.Estatus.RECIBIDA, {SalidaMaquila.Estatus.ENVIADA})``."""
        self.get_object()  # 404 fuera de alcance, como antes
        raise ValidationError({"estatus": ["La SM se recibe en WMS (Recepciones → Orden de Producción)."]})

    @action(detail=True, methods=["post"], url_path="cancelar")
    def cancelar(self, request, pk=None):
        return self._cambiar(request, SalidaMaquila.Estatus.CANCELADA, {SalidaMaquila.Estatus.ENVIADA})

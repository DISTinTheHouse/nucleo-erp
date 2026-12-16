from decimal import Decimal

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Manager, Q, Sum
from rest_framework import serializers
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema_field
from rest_framework.exceptions import ValidationError
from rest_framework.settings import api_settings

from nucleo.listados import nombre_para_mostrar_usuario
from nucleo.models import Sucursal
from terceros.models import Cliente, Proveedor
from ventas.models import Pedido
from finanzas.models import (
    AlertaMora,
    Banco,
    CentroCosto,
    Cobro,
    CobroDetalle,
    ConceptoContable,
    ConciliacionBancaria,
    ConfiguracionContable,
    CuentaBancaria,
    CuentaContable,
    CuentaPorCobrar,
    CuentaPorPagar,
    Factura,
    FacturaDetalle,
    FacturaProveedor,
    FacturaProveedorDetalle,
    MotivoCancelacionSat,
    MovimientoBancario,
    NotaCredito,
    NotaCreditoDetalle,
    Pago,
    ParametrosContabilidad,
    PagoDetalle,
    Poliza,
    PolizaDetalle,
)
from finanzas.services.factura_proveedor_montos import (
    CENTAVO,
    completar_linea,
    encabezado_cuadra,
    totales_desde_lineas,
)
from finanzas.scope import por_sucursal
from finanzas.api.permisos import permisos_de_la_peticion
from finanzas.services.factura_proveedor_recepcion import error_folio_repetido, error_recepcion_no_facturable
from finanzas.services.factura_proveedor_responsable import responsable_de_factura_proveedor
from finanzas.services.factura_proveedor_tipo_cambio import resolver_tipo_cambio
from finanzas.services.factura_service import FacturaService
from finanzas.services.facturama.cfdi_payload import metodo_pago_de_la_factura
from finanzas.services.factura_vendedor import vendedor_anotado
from finanzas.services.poliza_origen_service import folios_de_origen
from finanzas.services.poliza_service import PolizaService
from finanzas.services.cuentas_en_mensajes import ids_repetidos, mensaje_cuentas_repetidas, nombre_de_cuenta
from finanzas.services.cuenta_por_pagar_service import (
    CuentaPorPagarService,
    DUPLICATE_INVOICE_MESSAGE,
)


def _no_existe(campo, obj):
    """Un id de otra empresa responde igual que uno inexistente (#893, #894)."""
    msg = str(serializers.PrimaryKeyRelatedField.default_error_messages["does_not_exist"])
    return ValidationError({campo: [msg.format(pk_value=obj.pk)]}, code="does_not_exist")


def _empresa_id_del_registro(serializer, attrs):
    """Empresa del registro: la de la instancia en update; en create, la que manda
    el superusuario o la del usuario."""
    if serializer.instance is not None:
        return serializer.instance.empresa_id
    emp = attrs.get("empresa")
    if emp is not None:
        return getattr(emp, "pk", emp)
    user = getattr(serializer.context.get("request"), "user", None)
    return getattr(getattr(user, "empresa", None), "pk", None)



class CancelacionSoloLecturaMixin:
    """``motivo_cancelacion``/``fecha_cancelacion``/``cancelado_por`` los pone
    ``cancelar/`` (o el DELETE que cancela), nunca el cliente."""
    CAMPOS_CANCELACION = ("motivo_cancelacion", "fecha_cancelacion", "cancelado_por")

    def get_fields(self):
        fields = super().get_fields()
        for campo in self.CAMPOS_CANCELACION:
            if campo in fields:
                fields[campo].read_only = True
        return fields


def nombre_cancelado_por(doc):
    """Quién canceló (EC-971): nombre completo o, si no tiene, su correo; ``None``
    si no está cancelado. Misma regla que Producción (EC-966), WMS (EC-949) y
    Compras (EC-926)."""
    usuario = doc.cancelado_por if doc.cancelado_por_id else None
    return (usuario.get_full_name().strip() or usuario.email) if usuario else None


class CanceladoPorNombreMixin(serializers.Serializer):
    """``cancelado_por_nombre`` (EC-971) junto a ``cancelado_por``. ``cancelado_por``
    viaja en el ``select_related`` del viewset: sin consulta extra por fila."""

    cancelado_por_nombre = serializers.SerializerMethodField()

    @extend_schema_field({"type": "string", "nullable": True})
    def get_cancelado_por_nombre(self, obj):
        return nombre_cancelado_por(obj)


class ResponsableFacturaProveedorMixin(serializers.Serializer):
    """``responsable`` y ``responsable_nombre`` (EC-1014), de solo lectura, para lecturas
    de una factura de proveedor o de un documento que cuelga de ella. El viewset une
    ``oc__usuario`` de la factura: sin consulta extra por fila."""

    responsable = serializers.SerializerMethodField()
    responsable_nombre = serializers.SerializerMethodField()

    def factura_del_responsable(self, obj):
        """La factura de proveedor de ``obj``; ``None`` si no se debe leer."""
        return obj

    def get_responsable(self, obj) -> int | None:
        usuario = responsable_de_factura_proveedor(self.factura_del_responsable(obj))
        return usuario.pk if usuario else None

    def get_responsable_nombre(self, obj) -> str | None:
        return nombre_para_mostrar_usuario(responsable_de_factura_proveedor(self.factura_del_responsable(obj)))


class VendedorAnotadoMixin(serializers.Serializer):
    """``vendedor`` y ``vendedor_nombre``, de solo lectura, de una factura o de un documento
    que cuelga de ella (EC-1014, EC-1016). Su queryset pasa por ``anotar_vendedor``."""

    vendedor = serializers.SerializerMethodField()
    vendedor_nombre = serializers.SerializerMethodField()

    def get_vendedor(self, obj) -> int | None:
        return vendedor_anotado(obj)[0]

    def get_vendedor_nombre(self, obj) -> str | None:
        return vendedor_anotado(obj)[1]


# Bodies de las cancelaciones (#1399). Solo documentan el esquema OpenAPI: la vista
# lee ``motivo`` con ``cancelacion_auditoria.motivo_requerido`` y ``motivo_sat`` con
# ``FacturaTimbradoService``, que validan lo mismo.

class CancelacionInputSerializer(serializers.Serializer):
    motivo = serializers.CharField(max_length=500, help_text="Obligatorio, hasta 500 caracteres.")


class CancelacionFacturaInputSerializer(CancelacionInputSerializer):
    motivo_sat = serializers.ChoiceField(
        choices=MotivoCancelacionSat.choices, required=False,
        help_text="Motivo ante el SAT (02/03). Obligatorio si la factura tiene CFDI vigente.",
    )


class CancelacionNotaCreditoInputSerializer(CancelacionInputSerializer):
    motivo_sat = serializers.ChoiceField(
        choices=MotivoCancelacionSat.choices, required=False,
        help_text="Motivo ante el SAT (02/03). Obligatorio si la nota tiene CFDI de egreso vigente.",
    )


class CancelacionRepInputSerializer(CancelacionInputSerializer):
    motivo_sat = serializers.ChoiceField(
        choices=MotivoCancelacionSat.choices, help_text="Motivo ante el SAT (02/03).",
    )


class EmpresaResueltaEnServidorMixin:
    """``empresa`` la fija el servidor, no el cliente.

    Estos serializers usan ``fields = "__all__"`` sobre modelos cuya FK
    ``empresa`` es NOT NULL, así que DRF la generaba como
    ``PrimaryKeyRelatedField(required=True)``. Como ``is_valid()`` corre ANTES de
    ``perform_create()``, un alta sin ``empresa`` moría en la validación del
    serializer con ``{"empresa": ["Este campo es requerido."]}`` y el
    ``_resolve_empresa()`` del ViewSet —que ya sabe deducirla de ``user.empresa``—
    nunca llegaba a ejecutarse. Era código muerto en la ruta de create.

    Reglas, decididas con el equipo:

    - **Update (PUT/PATCH): de sólo lectura para TODOS**, superusuario incluido.
      Reasignar el tenant por PATCH arrastraba facturas, CxC, pólizas y
      movimientos a otra empresa sin ninguna validación de consistencia; hoy eso
      era posible para el superusuario (medido: HTTP 200 moviendo un banco de la
      empresa 1 a la 2).
    - **Create: de sólo lectura salvo para el superusuario**, que puede
      mandarla explícitamente (crear para cualquier empresa) o, si la omite,
      cae en su propia ``user.empresa`` (``_resolve_empresa()``).

    Para el resto de usuarios el campo desaparece de la entrada, así que
    ``_resolve_empresa()`` cae en ``user.empresa``. El aislamiento no se relaja:
    lo que el cliente mande ya no se usa, y ``perform_create()`` sigue pasando la
    empresa resuelta a ``serializer.save(empresa=...)``.

    ``empresa`` sigue apareciendo en la RESPUESTA: los campos de sólo lectura se
    serializan igual. Es un cambio de escritura, no de shape.
    """

    def _empresa_es_escribible(self):
        # En update ``self.instance`` es el objeto que se edita. En list, DRF
        # instancia el hijo del ``ListSerializer`` sin instancia, pero ahí sólo
        # se serializa: que el campo quede escribible no tiene efecto.
        if self.instance is not None:
            return False
        user = getattr(self.context.get("request"), "user", None)
        return False  # empresa activa siempre, superusuario incluido (EC-798)

    def get_extra_kwargs(self):
        extra_kwargs = super().get_extra_kwargs()
        if not self._empresa_es_escribible():
            kwargs = dict(extra_kwargs.get("empresa", {}))
            kwargs["read_only"] = True
            # ``read_only`` y ``required`` son incompatibles en DRF.
            kwargs.pop("required", None)
            extra_kwargs["empresa"] = kwargs
        else:
            # Superusuario en create: opcional, el ViewSet la deduce de su empresa.
            kwargs = dict(extra_kwargs.get("empresa", {}))
            kwargs["required"] = False
            extra_kwargs["empresa"] = kwargs
        return extra_kwargs


class CreateOnlyNestedLinesMixin:
    """Líneas anidadas escribibles solo en create; en update quedan read-only."""

    nested_write_on_create_only = ()

    def get_fields(self):
        fields = super().get_fields()
        if self.instance is not None:
            for name in self.nested_write_on_create_only:
                field = fields.get(name)
                if field is None:
                    continue
                field.read_only = True
                field.required = False
        return fields


class FacturaDesdePedidoInputSerializer(serializers.Serializer):
    pedido = serializers.IntegerField(min_value=1)


class FacturaPendienteCobroInputSerializer(serializers.Serializer):
    cliente = serializers.IntegerField(min_value=1)
    moneda = serializers.IntegerField(min_value=1)
    pedido = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    folio = serializers.CharField(max_length=30, required=False, allow_blank=True)
    fecha_vencimiento = serializers.DateField(required=False, allow_null=True)
    subtotal = serializers.DecimalField(max_digits=18, decimal_places=2, min_value=Decimal("0"))
    descuento = serializers.DecimalField(
        max_digits=18,
        decimal_places=2,
        min_value=Decimal("0"),
        required=False,
        default=Decimal("0.00"),
    )
    impuestos = serializers.DecimalField(
        max_digits=18,
        decimal_places=2,
        min_value=Decimal("0"),
        required=False,
        default=Decimal("0.00"),
    )
    total = serializers.DecimalField(max_digits=18, decimal_places=2, min_value=Decimal("0.01"))
    # Obligatorio fuera de MXN (#668); en MXN no se guarda, pero se valida si viene (#676).
    tipo_cambio = serializers.DecimalField(
        max_digits=18, decimal_places=6, min_value=Decimal("0.000001"), required=False, allow_null=True
    )
    referencia = serializers.CharField(max_length=100, required=False, allow_blank=True)
    observaciones = serializers.CharField(required=False, allow_blank=True, allow_null=True)

    def validate(self, attrs):
        expected_total = attrs["subtotal"] - attrs["descuento"] + attrs["impuestos"]
        if abs(expected_total - attrs["total"]) > Decimal("0.01"):
            raise serializers.ValidationError(
                {"total": "El total debe ser igual a subtotal - descuento + impuestos."}
            )
        return attrs


class ConciliacionPrepararInputSerializer(serializers.Serializer):
    cuenta_bancaria = serializers.IntegerField(min_value=1)
    fecha_inicio = serializers.DateField(required=False, allow_null=True)
    fecha_final = serializers.DateField(required=False, allow_null=True)
    saldo_estado_cuenta = serializers.DecimalField(
        max_digits=18, decimal_places=2, default=Decimal("0.00")
    )


_SIN_ANOTAR = object()


def _factura_metodo_pago(obj, factura):
    """EC-1107: ``factura_metodo_pago`` de una CxC o línea de cobro. Los viewsets lo anotan
    (``metodo_pago_de_la_factura_en_consulta``); sin anotación se calcula con la misma
    regla sobre la instancia (``metodo_pago_de_la_factura``)."""
    valor = getattr(obj, "factura_metodo_pago", _SIN_ANOTAR)
    return metodo_pago_de_la_factura(factura) if valor is _SIN_ANOTAR else valor


#: Esquema de ``factura_metodo_pago``: el ``metodo_pago`` del pedido o ``null``.
_CAMPO_FACTURA_METODO_PAGO = serializers.ChoiceField(choices=Pedido.MetodoPago.choices, allow_null=True)


class CuentaPorCobrarSerializer(serializers.ModelSerializer):
    cliente_nombre = serializers.CharField(source="cliente.nombre", read_only=True)
    factura_id = serializers.IntegerField(read_only=True)
    factura_folio = serializers.CharField(source="factura.folio", read_only=True)
    moneda_id = serializers.IntegerField(source="factura.moneda_id", read_only=True)
    moneda_codigo = serializers.CharField(source="factura.moneda.codigo_iso", read_only=True)
    empresa_id = serializers.IntegerField(read_only=True)
    # lazzar-erp#353: CFDI de la factura que ya no admite cobro. ``factura`` viene en
    # ``select_related``: sin consultas extra.
    factura_cfdi_cancelado = serializers.BooleanField(source="factura.cfdi_cancelado", read_only=True, default=False)
    factura_cfdi_cancelacion_solicitada = serializers.BooleanField(
        source="factura.cfdi_cancelacion_solicitada", read_only=True, default=False)
    factura_cfdi_pendiente = serializers.BooleanField(source="factura.cfdi_pendiente", read_only=True, default=False)
    # #1622: la sucursal de la factura; un cobro es de una sola (EC-874). ``factura__sucursal``
    # viene en ``select_related``.
    sucursal_id = serializers.IntegerField(source="factura.sucursal_id", read_only=True, allow_null=True, default=None)
    sucursal_nombre = serializers.CharField(
        source="factura.sucursal.nombre", read_only=True, allow_null=True, default=None)
    sucursal_codigo = serializers.CharField(
        source="factura.sucursal.codigo", read_only=True, allow_null=True, default=None)
    # EC-1107: PUE/PPD/NA del pedido de la factura (``metodo_pago_de_la_factura``), para
    # saber sin otra petición si sus cobros llevan REP. ``null`` sin pedido o si es de
    # otra empresa. ``CuentaPorCobrarViewSet`` lo anota.
    factura_metodo_pago = serializers.SerializerMethodField()
    cobrable = serializers.SerializerMethodField()
    # #1328: por qué no es cobrable (null si lo es), con su texto para mostrar.
    motivo_no_cobrable = serializers.SerializerMethodField()
    motivo_no_cobrable_display = serializers.SerializerMethodField()

    def _motivo(self, obj):
        # Una sola evaluación por fila, sin consultas: ``factura`` viene en ``select_related``.
        if not hasattr(obj, "_motivo_no_cobrable"):
            obj._motivo_no_cobrable = obj.motivo_no_cobrable()
        return obj._motivo_no_cobrable

    @extend_schema_field(_CAMPO_FACTURA_METODO_PAGO)
    def get_factura_metodo_pago(self, obj):
        return _factura_metodo_pago(obj, obj.factura)

    @extend_schema_field(OpenApiTypes.BOOL)  # #1341
    def get_cobrable(self, obj):
        """Lo mismo que exige aplicar un cobro (``CuentaPorCobrar.motivo_no_cobrable``)."""
        return self._motivo(obj) is None

    @extend_schema_field(serializers.ChoiceField(choices=CuentaPorCobrar.MotivoNoCobrable.choices, allow_null=True))
    def get_motivo_no_cobrable(self, obj):
        motivo = self._motivo(obj)
        return motivo.value if motivo else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_motivo_no_cobrable_display(self, obj):
        motivo = self._motivo(obj)
        return motivo.label if motivo else None

    class Meta:
        model = CuentaPorCobrar
        fields = [
            "id",
            "empresa_id",
            "cliente",
            "cliente_nombre",
            "factura_id",
            "factura_folio",
            "moneda_id",
            "moneda_codigo",
            "fecha_emision",
            "fecha_vencimiento",
            "total",
            "saldo",
            "estatus",
            "referencia",
            "fecha_ultimo_pago",
            "observaciones",
            "created_at",
            "updated_at",
            "factura_cfdi_cancelado",
            "factura_cfdi_cancelacion_solicitada",
            "factura_cfdi_pendiente",
            "sucursal_id",
            "sucursal_nombre",
            "sucursal_codigo",
            "factura_metodo_pago",
            "cobrable",
            "motivo_no_cobrable",
            "motivo_no_cobrable_display",
        ]
        # Saldo y estatus los mueve solo el servicio de cobros/notas de crédito:
        # editables aquí, una CxC podía quedar con un saldo que ninguna póliza respalda.
        read_only_fields = ["fecha_emision", "saldo", "estatus", "fecha_ultimo_pago"]

    #: #1518: datos que salen de la factura; ``null`` si la factura es de otra empresa.
    CAMPOS_FACTURA_AJENA = ("factura_folio", "moneda_id", "moneda_codigo", "factura_cfdi_cancelado",
                            "factura_cfdi_cancelacion_solicitada", "factura_cfdi_pendiente", "factura",
                            "sucursal_id", "sucursal_nombre", "sucursal_codigo", "factura_metodo_pago")

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if instance.factura_id and instance.factura.empresa_id != instance.empresa_efectiva_id:
            for campo in self.CAMPOS_FACTURA_AJENA:
                if campo in data:
                    data[campo] = None
        return data

    def validate(self, attrs):
        # #568: el cliente debe ser de la empresa de la CxC.
        cliente = attrs.get("cliente")
        if self.instance is not None and cliente is not None:
            # Un cliente sin empresa no es de ninguna (EC-846).
            empresa_id = self.instance.empresa_efectiva_id
            if empresa_id is None or cliente.empresa_id != empresa_id:
                raise ValidationError({"cliente": "Cliente no pertenece a la empresa."})
        attrs = super().validate(attrs)
        if self.instance is not None and "total" in attrs and attrs["total"] != self.instance.total:
            raise serializers.ValidationError({"total": "El total de una CxC existente no se puede editar."})
        return attrs


class CuentaPorCobrarListSerializer(VendedorAnotadoMixin, CuentaPorCobrarSerializer):
    """``GET /cuentas-por-cobrar/`` (EC-1014): la CxC más importes, UUID del CFDI y
    vendedor de su factura. Solo el listado: el detalle ya trae la factura anidada y
    las escrituras no cambian. ``CuentaPorCobrarViewSet`` anota y une lo necesario."""

    CAMPOS_DE_LA_FACTURA = [
        "subtotal", "descuento", "impuestos", "factura_cfdi_uuid", "vendedor", "vendedor_nombre",
    ]

    subtotal = serializers.DecimalField(
        source="factura.subtotal", max_digits=18, decimal_places=2, read_only=True, allow_null=True)
    # #1585: con descuento, ``subtotal + impuestos`` no da ``total``
    # (``total = subtotal - descuento + impuestos``). ``factura`` ya viene en ``select_related``.
    descuento = serializers.DecimalField(
        source="factura.descuento", max_digits=18, decimal_places=2, read_only=True, allow_null=True)
    impuestos = serializers.DecimalField(
        source="factura.impuestos", max_digits=18, decimal_places=2, read_only=True, allow_null=True)
    factura_cfdi_uuid = serializers.CharField(source="factura.cfdi_uuid", read_only=True, allow_null=True)

    class Meta(CuentaPorCobrarSerializer.Meta):
        fields = CuentaPorCobrarSerializer.Meta.fields + [
            "subtotal",
            "descuento",
            "impuestos",
            "factura_cfdi_uuid",
            "vendedor",
            "vendedor_nombre",
        ]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if instance.factura.empresa_id != instance.empresa_efectiva_id:
            # Factura de otra empresa: los campos nuevos no muestran nada de ella.
            data.update(dict.fromkeys(self.CAMPOS_DE_LA_FACTURA))
        return data


class PolizaDetalleRelacionadoSerializer(serializers.ModelSerializer):
    cuenta_contable_id = serializers.IntegerField(read_only=True)
    cuenta_contable_codigo = serializers.CharField(source="cuenta_contable.codigo", read_only=True)
    cuenta_contable_nombre = serializers.CharField(source="cuenta_contable.nombre", read_only=True)
    centro_costo_id = serializers.IntegerField(read_only=True)
    centro_costo_nombre = serializers.CharField(source="centro_costo.nombre", read_only=True)

    class Meta:
        model = PolizaDetalle
        fields = [
            "id",
            "cuenta_contable_id",
            "cuenta_contable_codigo",
            "cuenta_contable_nombre",
            "centro_costo_id",
            "centro_costo_nombre",
            "cargo",
            "abono",
            "referencia",
            "observaciones",
            "orden",
        ]


class FacturaDetalleSerializer(serializers.ModelSerializer):
    # Producto del renglón de piezas, o nombre del servicio extra (#744).
    producto_nombre = serializers.SerializerMethodField()
    talla_nombre = serializers.CharField(
        source='pedido_detalle_talla.talla.nombre', read_only=True, default=None
    )

    class Meta:
        model = FacturaDetalle
        # Se factura por piezas de una talla: el renglón del pedido, el producto
        # y los importes los deriva el servidor de ``pedido_detalle_talla``.
        read_only_fields = [
            'factura',
            'pedido_detalle',
            'precio_unitario',
            'descuento',
            'porcentaje_impuesto',
            'impuesto',
            'subtotal',
            'total',
            'producto',
            'pedido_servicio_extra',
        ]
        fields = '__all__'
        extra_kwargs = {
            'pedido_detalle_talla': {'required': True, 'allow_null': False},
            'cantidad': {'required': True},
        }

    def get_producto_nombre(self, obj):
        return nombre_producto_o_servicio(obj)


def nombre_producto_o_servicio(factura_detalle):
    """Producto del renglón de piezas, o nombre del servicio extra (#744)."""
    if factura_detalle.producto_id:
        return factura_detalle.producto.nombre
    servicio = factura_detalle.pedido_servicio_extra
    return servicio.nombre if servicio else None


class FacturaSerializer(CancelacionSoloLecturaMixin, CanceladoPorNombreMixin, serializers.ModelSerializer):
    factura_detalles = FacturaDetalleSerializer(many=True, required=False)
    # Alta: ids de ``PedidoServicioExtra`` del pedido a facturar completos (#744).
    servicios_extras = serializers.ListField(
        child=serializers.IntegerField(min_value=1), write_only=True, required=False
    )
    moneda_nombre = serializers.CharField(source='moneda.codigo_iso', read_only=True)
    cliente_nombre = serializers.CharField(source='cliente.nombre', read_only=True)
    correo_facturas = serializers.SerializerMethodField()

    def get_fields(self):
        # ``pedido``, ``serie_folio`` y la talla de cada renglón solo aceptan
        # registros de la empresa de la factura (la del usuario en el alta). Un id
        # de otra empresa responde igual que uno inexistente: no deja enumerar.
        from nucleo.models import SerieFolio
        from ventas.models import Pedido, PedidoDetalleTalla

        fields = super().get_fields()
        if self.instance is not None and not hasattr(self.instance, '__iter__'):
            empresa_id = self.instance.empresa_id
        else:
            request = self.context.get('request')
            empresa_id = getattr(getattr(request, 'user', None), 'empresa_id', None)
        fields['pedido'].queryset = Pedido.objects.filter(empresa_id=empresa_id)
        # Solo series activas (#1037); la que ya tiene la factura se acepta
        # aunque se haya desactivado después.
        serie_actual = getattr(self.instance, 'serie_folio_id', None) if self.instance is not None and not hasattr(self.instance, '__iter__') else None
        fields['serie_folio'].queryset = SerieFolio.objects.filter(empresa_id=empresa_id).filter(
            Q(activo=True) | Q(pk=serie_actual)
        )
        fields['factura_detalles'].child.fields['pedido_detalle_talla'].queryset = (
            PedidoDetalleTalla.objects.filter(pedido_detalle__pedido__empresa_id=empresa_id)
        )
        return fields

    # Fijos tras el alta: un PATCH que intente cambiarlos responde 400 (#338).
    CAMPOS_FIJOS = ('pedido', 'serie_folio', 'activo')

    def validate(self, attrs):
        factura = self.instance
        # En MXN el tipo de cambio siempre es 1: no se guarda (#669).
        moneda = factura.moneda if factura is not None else getattr(attrs.get('pedido'), 'moneda', None)
        if 'tipo_cambio' in attrs and (getattr(moneda, 'codigo_iso', '') or '').upper() == 'MXN':
            attrs['tipo_cambio'] = None
        if factura is None:
            # Alta: la serie es la del folio y la factura nace activa (#341).
            attrs.pop('serie_folio', None)
            attrs.pop('activo', None)
            return attrs
        if factura.estatus == Factura.FacturaStatus.CANCELADA:
            raise ValidationError({'estatus': 'Una factura cancelada no se puede editar.'})
        # Emitida, la CxC y la póliza ya lo usan (EC-581); timbrada, el CFDI (#669).
        if 'tipo_cambio' in attrs and attrs['tipo_cambio'] != factura.tipo_cambio and (
            factura.estatus != Factura.FacturaStatus.BORRADOR or factura.cfdi_uuid or factura.cfdi_pendiente
        ):
            raise ValidationError({'tipo_cambio': 'El tipo de cambio solo se captura en Borrador y antes de timbrar.'})
        errores = {
            campo: 'No editable; por PATCH solo fecha_vencimiento, observaciones y tipo_cambio (en Borrador).'
            for campo in self.CAMPOS_FIJOS
            if campo in attrs and attrs[campo] != getattr(self.instance, campo)
        }
        if 'factura_detalles' in attrs:
            errores['factura_detalles'] = 'Los renglones no se editan por PATCH.'
        if errores:
            raise ValidationError(errores)
        return attrs

    def get_correo_facturas(self, obj):
        pedido = getattr(obj, 'pedido', None)
        if pedido is not None and pedido.empresa_id == obj.empresa_id:
            correo_pedido = (pedido.correo_facturas or '').strip()
            if correo_pedido:
                return correo_pedido
        cliente = getattr(obj, 'cliente', None)
        if cliente is not None:
            correo_cliente = (cliente.correo or '').strip()
            if correo_cliente:
                return correo_cliente
        return None

    class Meta:
        model = Factura
        read_only_fields = [
            'empresa',
            'sucursal',
            'estatus',
            'created_at',
            'updated_at',
            'folio',
            'subtotal',
            'descuento',
            'impuestos',
            'total',
            'cliente',
            'moneda',
            # La fija el servidor (día local del alta); en PATCH se ignora.
            'fecha_emision',
            # Solo lectura: los escribe ``FacturaTimbradoService`` (timbrar/cancelar el CFDI).
            'cfdi_uuid',
            'facturama_id',
            'cfdi_fecha_timbrado',
            'cfdi_pendiente',
            'cfdi_cancelado',
            'cfdi_cancelacion_solicitada',
            'cfdi_cancelacion_motivo',
            'cfdi_cancelacion_en_curso_desde',
        ]
        fields = '__all__'
        extra_kwargs = {'tipo_cambio': {'min_value': Decimal('0.000001')}}


class FacturaRetrieveSerializer(FacturaSerializer):
    """``GET /facturas/{id}/`` (EC-904): la factura más los datos fiscales que el
    PDF necesita, con la misma regla que ``desglose/`` (``FacturaService.datos_fiscales``).

    Solo el detalle: ``FacturaSerializer`` va anidado en el detalle de CxC y en las
    respuestas de ``emitir``/``timbrar``/``cancelar``/``desde-pedido``, que no cambian.
    ``FacturaViewSet`` une cliente, pedido y sus catálogos SAT al leer el detalle.

    Los campos se declaran aquí (esquema de la API) y los llena ``to_representation``
    con una sola llamada al helper; la factura no tiene esos atributos.
    """

    receptor = serializers.DictField(read_only=True, default=None)
    forma_pago = serializers.CharField(read_only=True, default=None)
    forma_pago_nombre = serializers.CharField(read_only=True, default=None)
    metodo_pago = serializers.CharField(read_only=True, default=None)
    metodo_pago_nombre = serializers.CharField(read_only=True, default=None)
    uso_cfdi = serializers.CharField(read_only=True, default=None)
    uso_cfdi_nombre = serializers.CharField(read_only=True, default=None)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        receptor, datos_pago = FacturaService.datos_fiscales(
            instance, FacturaService.pedido_de_la_factura(instance)
        )
        data["receptor"] = receptor
        data.update(datos_pago)
        return data


class FacturaListSerializer(VendedorAnotadoMixin, serializers.ModelSerializer):
    """Serializer minimalista para el LISTADO de facturas.

    Campos planos de la tabla del frontend, sin ``factura_detalles``: los
    renglones costaban ~13 consultas por factura y viven en el detalle y en
    ``desglose/``. ``cantidad_piezas``/``precio_minimo``/``precio_maximo`` los
    anota ``FacturaViewSet.get_queryset`` con subconsultas, sin unir renglones.
    """

    pedido_folio = serializers.CharField(source='pedido.folio', read_only=True, default=None)
    cliente_nombre = serializers.CharField(source='cliente.nombre', read_only=True)
    moneda_nombre = serializers.CharField(source='moneda.codigo_iso', read_only=True)
    cantidad = serializers.SerializerMethodField()
    precio_unitario = serializers.SerializerMethodField()

    def get_cantidad(self, obj) -> int:
        """Total de piezas facturadas."""
        return int(getattr(obj, 'cantidad_piezas', None) or 0)

    def get_precio_unitario(self, obj) -> str | None:
        """Precio por pieza (sin IVA) si todas las piezas tienen el mismo; con
        varios precios (o sin renglones) es ``null``."""
        minimo = getattr(obj, 'precio_minimo', None)
        if minimo is None or minimo != getattr(obj, 'precio_maximo', None):
            return None
        return str(Decimal(minimo).quantize(Decimal('0.01')))

    class Meta:
        model = Factura
        fields = [
            'id',
            'folio',
            'estatus',
            # El listado incluye las facturas eliminadas (baja lógica): ``activo``
            # es lo que las distingue.
            'activo',
            'fecha_emision',
            'fecha_vencimiento',
            'pedido',
            'pedido_folio',
            'cliente',
            'cliente_nombre',
            'vendedor',
            'vendedor_nombre',
            'cantidad',
            'precio_unitario',
            'subtotal',
            'impuestos',
            'total',
            'moneda',
            'moneda_nombre',
            'cfdi_uuid',
            'cfdi_cancelacion_solicitada',
            'cfdi_cancelacion_motivo',
            'cfdi_cancelado',
            'cfdi_pendiente',
        ]
        read_only_fields = fields


class CuentaPorCobrarDetalleSerializer(CuentaPorCobrarSerializer):
    factura = FacturaSerializer(read_only=True)
    total_pagado = serializers.SerializerMethodField()
    polizas = serializers.SerializerMethodField()

    class Meta(CuentaPorCobrarSerializer.Meta):
        fields = CuentaPorCobrarSerializer.Meta.fields + [
            "factura",
            "total_pagado",
            "polizas",
        ]

    def get_total_pagado(self, obj):
        total = Decimal(str(obj.total or 0))
        saldo = Decimal(str(obj.saldo or 0))
        return str((total - saldo).quantize(Decimal("0.01")))

    def get_polizas(self, obj):
        # EC-746: el detalle de CxC se lee con ``R-CONTABILIDAD-CXC``, pero las pólizas
        # (cuentas contables, centros de costo, cargos y abonos) son de Contabilidad:
        # sin ``R-CONTABILIDAD`` llegan vacías. Superusuario y admin de empresa las ven
        # siempre (``permisos_efectivos`` los trata como "tienen todo"). El conjunto es el
        # que ya resolvió ``PermisoFinanzas`` en esta petición: no vuelve a consultar.
        request = self.context.get("request")
        if request is None or "R-CONTABILIDAD" not in permisos_de_la_peticion(request):
            return []
        detalles = (
            PolizaDetalle.objects.filter(factura=obj.factura)
            .select_related("poliza", "cuenta_contable", "centro_costo")
            .order_by("poliza_id", "orden", "id")
        )
        polizas_map = {}
        for detalle in detalles:
            poliza = detalle.poliza
            if poliza is None:
                continue
            if poliza.pk not in polizas_map:
                polizas_map[poliza.pk] = {
                    "id": poliza.pk,
                    "folio": poliza.folio,
                    "tipo": poliza.tipo,
                    "fecha": poliza.fecha,
                    "concepto": poliza.concepto,
                    "estatus": poliza.estatus,
                    "total_cargos": Decimal("0.00"),
                    "total_abonos": Decimal("0.00"),
                    "detalles": [],
                }
            row = polizas_map[poliza.pk]
            row["total_cargos"] += Decimal(str(detalle.cargo or 0))
            row["total_abonos"] += Decimal(str(detalle.abono or 0))
            row["detalles"].append(PolizaDetalleRelacionadoSerializer(detalle).data)
        for row in polizas_map.values():
            row["total_cargos"] = str(row["total_cargos"].quantize(Decimal("0.01")))
            row["total_abonos"] = str(row["total_abonos"].quantize(Decimal("0.01")))
        return list(polizas_map.values())


class CuentaContableSerializer(EmpresaResueltaEnServidorMixin, serializers.ModelSerializer):
    class Meta:
        model = CuentaContable
        fields = "__all__"
        # DRF deriva un ``UniqueTogetherValidator`` de
        # ``uq_cuenta_contable_empresa_codigo``, pero sólo corre cuando el cliente
        # manda ``empresa`` --el superusuario-- y reporta en ``non_field_errors``,
        # ignorando además la condición del código en blanco. Se desactiva para
        # que la unicidad hable siempre por ``codigo``, la mande quien la mande:
        # de eso se encarga ``_validar_codigo_unico_en_la_empresa``.
        validators = []
        # #1609: ``POST {}`` daba de alta una cuenta sin nombre. El modelo lo conserva
        # con ``default=""`` para las cuentas viejas: un PATCH que no lo manda no obliga
        # a capturarlo. ``codigo`` sigue opcional: el código en blanco es válido y no
        # choca con otro en blanco (EC-139). ``nivel`` arranca en 1 (#1607).
        extra_kwargs = {
            "nombre": {"required": True, "allow_blank": False},
            "nivel": {"min_value": 1},
        }

    def validate(self, attrs):
        req = self.context.get("request")
        if req and hasattr(req, "user"):
            user_empresa = getattr(req.user, "empresa", None)
            emp = attrs.get("empresa")
            if user_empresa and emp and getattr(emp, "pk", emp) != getattr(user_empresa, "pk", user_empresa):
                raise ValidationError({"empresa": "Empresa no autorizada."})
        padre = attrs.get("cuenta_padre")
        emp_id = _empresa_id_del_registro(self, attrs)
        if padre is not None and emp_id and padre.empresa_id != emp_id:
            raise _no_existe("cuenta_padre", padre)
        self._validar_codigo_unico_en_la_empresa(attrs)
        self._validar_arbol(attrs, emp_id)
        return attrs

    def _validar_arbol(self, attrs, empresa_id):
        """#1607: el plan de cuentas es un árbol y ``nivel`` es la profundidad.

        - ``cuenta_padre`` no puede ser la propia cuenta ni una de sus subcuentas
          (quedaban en ciclo).
        - Con padre, ``nivel`` es el de la padre más uno: si no se manda, se deriva; si
          se manda otro, 400. Sin padre, cualquier nivel desde 1 (el front captura el
          nivel de las cuentas sin padre).
        - Una cuenta con subcuentas no cambia de nivel si ellas dejan de quedar un nivel
          abajo: se responde 400 en vez de mover en silencio otras filas.

        Solo se revisa al crear o cuando cambian ``cuenta_padre`` o ``nivel``: editar el
        nombre de una cuenta vieja con el árbol incoherente no se bloquea.
        """
        cuenta = self.instance
        if cuenta is None:
            cambia_padre, cambia_nivel = True, True
            padre = attrs.get("cuenta_padre")
        else:
            padre = attrs.get("cuenta_padre", cuenta.cuenta_padre)
            cambia_padre = "cuenta_padre" in attrs and getattr(padre, "pk", None) != cuenta.cuenta_padre_id
            cambia_nivel = "nivel" in attrs and attrs["nivel"] != cuenta.nivel
        if not (cambia_padre or cambia_nivel):
            return
        if cuenta is not None and cambia_padre and padre is not None:
            self._exigir_sin_ciclo(cuenta, padre, empresa_id)
        if padre is not None:
            esperado = padre.nivel + 1
            if "nivel" not in attrs:
                attrs["nivel"] = esperado
            elif attrs["nivel"] != esperado:
                raise ValidationError({"nivel": (
                    f"Debe ser {esperado}: la cuenta padre {padre.codigo or padre.pk} es de nivel {padre.nivel}."
                )})
        nivel = attrs.get("nivel", cuenta.nivel if cuenta is not None else 1)
        if cuenta is not None and nivel != cuenta.nivel:
            niveles = sorted(set(
                CuentaContable.objects.filter(cuenta_padre=cuenta).values_list("nivel", flat=True)
            ))
            if niveles and niveles != [nivel + 1]:
                requerido = f" Debe ser {niveles[0] - 1}." if len(niveles) == 1 else ""
                raise ValidationError({"nivel": (
                    f"Tiene subcuentas de nivel {', '.join(map(str, niveles))}: quedarían fuera de su "
                    f"nivel.{requerido}"
                )})

    @staticmethod
    def _exigir_sin_ciclo(cuenta, padre, empresa_id):
        """La nueva padre no puede ser la cuenta ni descender de ella: se sube por sus
        ancestros (una consulta con las padres de la empresa; el plan de cuentas es
        chico). El conjunto ``vistos`` corta un ciclo viejo en vez de girar en él."""
        padres = dict(
            CuentaContable.objects.filter(empresa_id=empresa_id).values_list("id", "cuenta_padre_id")
        )
        actual, vistos = padre.pk, set()
        while actual is not None and actual not in vistos:
            if actual == cuenta.pk:
                raise ValidationError({"cuenta_padre": (
                    "Una cuenta no puede quedar bajo sí misma ni bajo una de sus subcuentas."
                )})
            vistos.add(actual)
            actual = padres.get(actual)

    def _validar_codigo_unico_en_la_empresa(self, attrs):
        """Devuelve un 400 por campo donde la constraint daría un 500.

        ``uq_cuenta_contable_empresa_codigo`` es la garantía real; esto es su
        mensaje. No se usa ``UniqueTogetherValidator``: ``empresa`` es de sólo
        lectura para el usuario normal (``EmpresaResueltaEnServidorMixin``), así
        que no llega en ``attrs`` y el validador de DRF la exigiría como campo
        escribible --el alcance saldría del cuerpo de la petición, que es justo
        lo que el aislamiento por empresa no permite. La empresa se toma de la
        misma fuente que ``perform_create``: la del superusuario cuando la manda
        explícitamente, si no la del usuario; y en una edición, la de la fila.
        """
        codigo = attrs.get("codigo", getattr(self.instance, "codigo", "") or "")
        # El código en blanco no es identidad: repetirlo es válido, igual que en
        # la condición de la constraint.
        if not codigo:
            return
        empresa_id = self._empresa_del_servidor(attrs)
        if empresa_id is None:
            return
        gemelas = CuentaContable.objects.filter(empresa_id=empresa_id, codigo=codigo)
        if self.instance is not None:
            gemelas = gemelas.exclude(pk=self.instance.pk)
        if gemelas.exists():
            raise ValidationError(
                {"codigo": "Ya existe una cuenta contable con este código en la empresa."}
            )

    def _empresa_del_servidor(self, attrs):
        if self.instance is not None:
            return self.instance.empresa_id
        emp = attrs.get("empresa")
        if emp is not None:
            return getattr(emp, "pk", emp)
        user = getattr(self.context.get("request"), "user", None)
        return getattr(getattr(user, "empresa", None), "pk", None)


class _ValidaCuentaDeLaEmpresaMixin:
    """Una cuenta usable en un asiento: de la empresa, viva y de movimientos.

    Postgres no puede expresar "misma empresa" en un ``CheckConstraint``, así
    que la regla vive en código. Aquí es el 400 por campo; el motor la vuelve a
    comprobar al contabilizar, por si la cuenta se dio de baja después.
    """

    def _validar_cuenta(self, cuenta, empresa_id, campo):
        if cuenta is None or empresa_id is None:
            return
        if cuenta.empresa_id != empresa_id:
            # La de otra empresa responde igual que una inexistente (#1611, #893).
            raise _no_existe(campo, cuenta)
        if not cuenta.activo:
            raise ValidationError({campo: "La cuenta contable está dada de baja."})
        if not cuenta.acepta_movimientos:
            raise ValidationError({
                campo: "La cuenta contable es de agrupación: no acepta movimientos."
            })


class ConfiguracionContableSerializer(
    _ValidaCuentaDeLaEmpresaMixin, EmpresaResueltaEnServidorMixin, serializers.ModelSerializer
):
    concepto_nombre = serializers.CharField(source="get_concepto_display", read_only=True)
    cuenta_codigo = serializers.CharField(source="cuenta_contable.codigo", read_only=True)
    cuenta_nombre = serializers.CharField(source="cuenta_contable.nombre", read_only=True)

    class Meta:
        model = ConfiguracionContable
        fields = "__all__"
        # Mismo motivo que en ``CuentaContableSerializer``: el
        # ``UniqueTogetherValidator`` derivado sólo corre cuando el cliente manda
        # ``empresa`` --que para el usuario normal es de sólo lectura-- y
        # reportaría en ``non_field_errors``. La unicidad la explica
        # ``_validar_concepto_unico``.
        validators = []

    def validate(self, attrs):
        empresa_id = self._empresa_del_servidor(attrs)
        req = self.context.get("request")
        if req and hasattr(req, "user"):
            user_empresa = getattr(req.user, "empresa", None)
            emp = attrs.get("empresa")
            if user_empresa and emp and getattr(emp, "pk", emp) != getattr(user_empresa, "pk", user_empresa):
                raise ValidationError({"empresa": "Empresa no autorizada."})

        cuenta = attrs.get("cuenta_contable", getattr(self.instance, "cuenta_contable", None))
        self._validar_cuenta(cuenta, empresa_id, "cuenta_contable")

        centro = attrs.get("centro_costo", getattr(self.instance, "centro_costo", None))
        if centro is not None and empresa_id is not None and centro.empresa_id != empresa_id:
            raise _no_existe("centro_costo", centro)  # como la cuenta (#1611)

        self._validar_concepto_unico(attrs, empresa_id)
        return attrs

    def _validar_concepto_unico(self, attrs, empresa_id):
        if empresa_id is None:
            return
        concepto = attrs.get("concepto", getattr(self.instance, "concepto", None))
        clave = attrs.get("clave", getattr(self.instance, "clave", "") or "")
        activo = attrs.get("activo", getattr(self.instance, "activo", True))
        if concepto is None or not activo:
            return
        gemelas = ConfiguracionContable.objects.filter(
            empresa_id=empresa_id, concepto=concepto, clave=clave, activo=True
        )
        if self.instance is not None:
            gemelas = gemelas.exclude(pk=self.instance.pk)
        if gemelas.exists():
            raise ValidationError({
                "concepto": "Ya existe una configuración activa para este concepto en la empresa."
            })

    def _empresa_del_servidor(self, attrs):
        if self.instance is not None:
            return self.instance.empresa_id
        emp = attrs.get("empresa")
        if emp is not None:
            return getattr(emp, "pk", emp)
        user = getattr(self.context.get("request"), "user", None)
        return getattr(getattr(user, "empresa", None), "pk", None)


class ParametrosContabilidadSerializer(EmpresaResueltaEnServidorMixin, serializers.ModelSerializer):
    class Meta:
        model = ParametrosContabilidad
        fields = "__all__"
        validators = []


class ConceptoContableSerializer(serializers.Serializer):
    """El catálogo de conceptos, para que el front arme el formulario."""

    clave = serializers.CharField()
    nombre = serializers.CharField()


class CentroCostoSerializer(EmpresaResueltaEnServidorMixin, serializers.ModelSerializer):
    class Meta:
        model = CentroCosto
        fields = "__all__"
        # DRF deriva un ``UniqueTogetherValidator`` de
        # ``uq_centro_costo_empresa_codigo``, pero sólo corre cuando el cliente
        # manda ``empresa`` --el superusuario-- y reporta en ``non_field_errors``,
        # ignorando además la condición del código en blanco. Se desactiva para
        # que la unicidad hable siempre por ``codigo``, la mande quien la mande:
        # de eso se encarga ``_validar_codigo_unico_en_la_empresa``. Ojo: vaciar
        # ``validators`` apaga TODOS los derivados, no sólo ése. Un segundo campo
        # único que se agregue al modelo no se validará aquí y su violación
        # saldrá como 500 hasta que se le escriba su propia comprobación.
        validators = []
        # #1609: ``POST {}`` daba de alta un centro de costo sin nombre. El código
        # sigue opcional (la constraint deja fuera el código en blanco a propósito).
        extra_kwargs = {"nombre": {"required": True, "allow_blank": False}}

    def validate(self, attrs):
        req = self.context.get("request")
        if req and hasattr(req, "user"):
            user_empresa = getattr(req.user, "empresa", None)
            emp = attrs.get("empresa")
            if user_empresa and emp and getattr(emp, "pk", emp) != getattr(user_empresa, "pk", user_empresa):
                raise ValidationError({"empresa": "Empresa no autorizada."})
        self._validar_codigo_unico_en_la_empresa(attrs)
        return attrs

    def _validar_codigo_unico_en_la_empresa(self, attrs):
        """Devuelve un 400 por campo donde la constraint daría un 500.

        Mismo criterio que ``CuentaContableSerializer``:
        ``uq_centro_costo_empresa_codigo`` es la garantía real y esto es su
        mensaje. No se usa ``UniqueTogetherValidator`` porque ``empresa`` es de
        sólo lectura para el usuario normal (``EmpresaResueltaEnServidorMixin``),
        así que no llega en ``attrs`` y el validador de DRF la exigiría como campo
        escribible --el alcance saldría del cuerpo de la petición, que es justo lo
        que el aislamiento por empresa no permite. La empresa se toma de la misma
        fuente que ``perform_create``: la del superusuario cuando la manda
        explícitamente, si no la del usuario; y en una edición, la de la fila.
        """
        codigo = attrs.get("codigo", getattr(self.instance, "codigo", "") or "")
        # El código en blanco no es identidad: repetirlo es válido, igual que en
        # la condición de la constraint.
        if not codigo:
            return
        # Y una fila dada de baja tampoco reserva su código: se compara el estatus
        # con el que la fila QUEDARÁ, no con el que tenía. Así, reactivar por PATCH
        # una baja cuyo código ya ocupa otra activa se rechaza aquí en vez de
        # reventar contra la constraint, y darla de alta inactiva no disputa nada.
        activo = attrs.get("activo", getattr(self.instance, "activo", True))
        if not activo:
            return
        empresa_id = self._empresa_del_servidor(attrs)
        if empresa_id is None:
            return
        gemelos = CentroCosto.objects.filter(empresa_id=empresa_id, codigo=codigo, activo=True)
        if self.instance is not None:
            gemelos = gemelos.exclude(pk=self.instance.pk)
        if gemelos.exists():
            raise ValidationError(
                {"codigo": "Ya existe un centro de costo con este código en la empresa."}
            )

    def _empresa_del_servidor(self, attrs):
        if self.instance is not None:
            return self.instance.empresa_id
        emp = attrs.get("empresa")
        if emp is not None:
            return getattr(emp, "pk", emp)
        user = getattr(self.context.get("request"), "user", None)
        return getattr(getattr(user, "empresa", None), "pk", None)


class PolizaDetalleSerializer(serializers.ModelSerializer):
    class Meta:
        model = PolizaDetalle
        fields = "__all__"
        extra_kwargs = {
            "poliza": {"read_only": True},
        }

    def validate(self, attrs):
        # #1563: la regla de ``ck_poliza_detalle_cargo_xor_abono`` como 400 en la línea.
        # DRF no deriva validadores de un ``CheckConstraint``: sin esto el
        # ``IntegrityError`` salía como 500.
        cargo = attrs.get("cargo", getattr(self.instance, "cargo", None)) or Decimal("0")
        abono = attrs.get("abono", getattr(self.instance, "abono", None)) or Decimal("0")
        if cargo < 0 or abono < 0:
            raise ValidationError({"cargo" if cargo < 0 else "abono": "El importe no puede ser negativo."})
        if cargo > 0 and abono > 0:
            raise ValidationError({"abono": "Una línea lleva cargo o abono, no ambos."})
        if cargo == 0 and abono == 0:
            raise ValidationError({"cargo": "La línea necesita un cargo o un abono mayor que cero."})
        return attrs


class PolizaSerializer(CancelacionSoloLecturaMixin, CanceladoPorNombreMixin, CreateOnlyNestedLinesMixin, EmpresaResueltaEnServidorMixin, serializers.ModelSerializer):
    nested_write_on_create_only = ("poliza_detalles",)
    poliza_detalles = PolizaDetalleSerializer(many=True, required=False)
    total_cargos = serializers.SerializerMethodField()
    total_abonos = serializers.SerializerMethodField()
    cuadre_correcto = serializers.SerializerMethodField()

    class Meta:
        model = Poliza
        fields = "__all__"
        # Los fija el servidor: la póliza nace en Borrador y cambia de estatus solo con
        # ``contabilizar/`` (que exige el cuadre) y ``cancelar/``; origen y reversa los
        # pone el motor, y ``usuario_creacion`` es quien la da de alta (#892, #896).
        # #1573: el folio lo asigna el servidor (``generate_poliza_folio``), único por empresa.
        read_only_fields = (
            "estatus", "origen_tipo", "origen_id", "poliza_reversa_de", "usuario_creacion",
            "folio", "folio_consecutivo",
        )

    def get_validators(self):
        # Sin el validador que DRF deriva de ``uq_poliza_empresa_origen``: sus campos ya no
        # llegan del cliente (los pone el motor, que ya maneja el choque) y con ellos de
        # solo lectura el validador truena con ``KeyError`` en cada PATCH (#844).
        return []

    def _sumas(self, obj):
        # Una sola lectura de las líneas (prefetch en el listado) en vez de tres agregados.
        if not hasattr(obj, "_sumas_cache"):
            obj._sumas_cache = PolizaService.calcular_sumas(obj, list(obj.poliza_detalles.all()))
        return obj._sumas_cache

    def get_total_cargos(self, obj):
        return str(self._sumas(obj)[0])

    def get_total_abonos(self, obj):
        return str(self._sumas(obj)[1])

    def get_cuadre_correcto(self, obj):
        cargos, abonos = self._sumas(obj)
        return cargos == abonos  # al centavo, como ``contabilizar/`` (auditoría 14 dic 2026)

    def validate(self, attrs):
        req = self.context.get("request")
        if req and hasattr(req, "user"):
            user_empresa = getattr(req.user, "empresa", None)
            emp = attrs.get("empresa")
            suc = attrs.get("sucursal")
            cc = attrs.get("centro_costo")
            if user_empresa and emp and getattr(emp, "pk", emp) != getattr(user_empresa, "pk", user_empresa):
                raise ValidationError({"empresa": "Empresa no autorizada."})
            # Misma resolución que FacturaProveedor/CuentaBancaria/CuentaPorPagar/
            # Cobro/Pago: ``empresa`` la fija el servidor y no llega en ``attrs``,
            # así que las comprobaciones de FK se apoyan en la empresa del usuario.
            # Colgarlas de ``emp`` las dejaba muertas y permitía guardar una
            # sucursal de otra empresa en un update.
            emp_id = getattr(emp, "pk", emp) if emp else getattr(user_empresa, "pk", None)
            if suc and emp_id and suc.empresa_id != emp_id:
                raise ValidationError({"sucursal": "Sucursal no pertenece a la empresa."})
            if cc and emp_id and cc.empresa_id != emp_id:
                raise ValidationError({"centro_costo": "Centro de costo no pertenece a la empresa."})
        return attrs


class FacturaProveedorDetalleSerializer(serializers.ModelSerializer):
    class Meta:
        model = FacturaProveedorDetalle
        fields = "__all__"
        # OC, recepción y producto se siguen exigiendo por la API; solo la factura de
        # maquila de una SM (la crea el backend) los deja nulos (#1242).
        extra_kwargs = {
            "factura_proveedor": {"read_only": True},
            "oc_detalle": {"required": True, "allow_null": False},
            "recepcion_detalle": {"required": True, "allow_null": False},
            "producto": {"required": True, "allow_null": False},
            "salida_maquila_detalle": {"read_only": True},
        }

    def validate(self, attrs):
        # ``subtotal``/``total`` no capturados se derivan; uno capturado que no
        # cuadra (total != subtotal - descuento + impuesto) se rechaza (#385).
        try:
            subtotal, total = completar_linea(
                attrs.get("cantidad"), attrs.get("precio_unitario"),
                attrs.get("descuento"), attrs.get("impuesto"),
                subtotal=attrs.get("subtotal"), total=attrs.get("total"),
            )
        except ValueError:
            raise ValidationError({"total": "El total no cuadra con subtotal - descuento + impuesto."})
        attrs["subtotal"], attrs["total"] = subtotal, total
        attrs.setdefault("descuento", Decimal("0"))
        attrs.setdefault("impuesto", Decimal("0"))
        return attrs


class FacturaProveedorSerializer(CancelacionSoloLecturaMixin, CanceladoPorNombreMixin, CreateOnlyNestedLinesMixin, EmpresaResueltaEnServidorMixin, serializers.ModelSerializer):
    nested_write_on_create_only = ("factura_proveedor_detalles",)
    factura_proveedor_detalles = FacturaProveedorDetalleSerializer(many=True, required=False)
    proveedor_nombre = serializers.CharField(source="proveedor.nombre", read_only=True)
    moneda_codigo = serializers.CharField(source="moneda.codigo_iso", read_only=True)
    # ``default=None``: la factura de maquila no tiene OC y la llave debe venir (#1233).
    oc_folio = serializers.CharField(source="oc.folio", read_only=True, default=None)
    recepcion_folio = serializers.CharField(source="recepcion.folio", read_only=True)
    salida_maquila_folio = serializers.CharField(source="salida_maquila.folio", read_only=True, default=None)
    tiene_pdf_adjunto = serializers.SerializerMethodField()

    class Meta:
        model = FacturaProveedor
        # ``pdf_adjunto`` es ``BinaryField``: DRF no tiene mapeo para serializarlo
        # y además no tiene sentido mandar el binario completo en cada
        # list/retrieve. Se sube y se descarga por las acciones dedicadas
        # (``adjuntar-pdf`` / ``pdf-fusionado``); aquí solo se informa si existe.
        exclude = ["pdf_adjunto"]
        # La factura de maquila nace en el servidor al recibir la SM (``facturar_maquila``):
        # por la API no se liga ni se cambia de SM, ni a una de otra empresa (#1293).
        read_only_fields = ["salida_maquila"]
        extra_kwargs = {"tipo_cambio": {"min_value": Decimal("0.000001")}}  # #1854

    def get_tiene_pdf_adjunto(self, obj):
        anotado = getattr(obj, "_tiene_pdf", None)
        return anotado if anotado is not None else bool(obj.pdf_adjunto)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if instance.oc_id and instance.oc.empresa_id != instance.empresa_id:
            data["oc_folio"] = None  # #1518: OC de otra empresa
        return data

    def validate_oc(self, value):
        # #1519: una factura de maquila nace sin OC y su origen es la salida de maquila.
        if value is not None and self.instance is not None and self.instance.salida_maquila_id:
            raise ValidationError("Una factura de maquila no puede ligarse a una OC.")
        return value

    def validate(self, attrs):
        req = self.context.get("request")
        if req and hasattr(req, "user"):
            user_empresa = getattr(req.user, "empresa", None)
            emp = attrs.get("empresa")
            if user_empresa and emp and getattr(emp, "pk", emp) != getattr(user_empresa, "pk", user_empresa):
                raise ValidationError({"empresa": "Empresa no autorizada."})
            emp_id = getattr(emp, "pk", emp) if emp else getattr(user_empresa, "pk", None)
            prov = attrs.get("proveedor")
            if prov and emp_id and prov.empresa_id != emp_id:
                raise ValidationError({"proveedor": "Proveedor no pertenece a la empresa."})
            suc = attrs.get("sucursal")
            if suc and emp_id and suc.empresa_id != emp_id:
                raise ValidationError({"sucursal": "Sucursal no pertenece a la empresa."})
            oc = attrs.get("oc")
            if oc and emp_id and oc.empresa_id != emp_id:
                raise ValidationError({"oc": "Orden de compra no pertenece a la empresa."})
            # Contra lo guardado si el cuerpo trae solo una de las dos (#897).
            if {"oc", "recepcion"} & attrs.keys():
                oc = attrs["oc"] if "oc" in attrs else getattr(self.instance, "oc", None)
                recepcion = attrs["recepcion"] if "recepcion" in attrs else getattr(self.instance, "recepcion", None)
                if recepcion and oc and getattr(recepcion, "orden_compra_id", None) and recepcion.orden_compra_id != getattr(oc, "pk", oc):
                    raise ValidationError({"recepcion": "Recepción no corresponde a la OC."})
        self._validar_recepcion_facturable(attrs)
        self._validar_sucursal_del_documento(attrs)
        self._validar_proveedor_y_moneda_de_la_oc(attrs)
        self._validar_folio_en_la_recepcion(attrs)
        self._validar_montos_contra_lineas(attrs)
        self._resolver_tipo_cambio(attrs)
        return attrs

    def _resolver_tipo_cambio(self, attrs):
        """#1854: pesos por unidad de su moneda (``resolver_tipo_cambio``). En el alta
        siempre; al editar, solo si cambia la moneda, la fecha de emisión o el tipo de
        cambio (reenviar lo guardado no es una edición; ``null`` pide resolverlo). Con CxP
        viva no se recalcula: la CxP ya lo copió y cambiarlo responde 400
        (``ensure_invoice_edit_keeps_account``). Una cancelada no se edita (``perform_update``)."""
        inst = self.instance
        if inst is None:
            user = getattr(self.context.get("request"), "user", None)
            attrs["tipo_cambio"] = resolver_tipo_cambio(
                moneda=attrs.get("moneda"), capturado=attrs.get("tipo_cambio"),
                fecha_emision=attrs.get("fecha_emision"), oc=attrs.get("oc"),
                empresa_id=getattr(user, "empresa_id", None),
            )
            return
        if inst.estatus == FacturaProveedor.FacturaProveedorStatus.CANCELADA:
            return
        moneda = attrs.get("moneda", inst.moneda)
        fecha = attrs.get("fecha_emision", inst.fecha_emision)
        enviado = attrs.get("tipo_cambio")
        cambia_tipo = "tipo_cambio" in attrs and enviado != inst.tipo_cambio
        if not cambia_tipo and moneda.pk == inst.moneda_id and fecha == inst.fecha_emision:
            return
        if enviado is None and CuentaPorPagar.objects.filter(factura_proveedor=inst).exclude(
            estatus=CuentaPorPagar.EstatusCxP.CANCELADA
        ).exists():
            return
        attrs["tipo_cambio"] = resolver_tipo_cambio(
            moneda=moneda, capturado=enviado, fecha_emision=fecha,
            oc=attrs.get("oc", inst.oc), empresa_id=inst.empresa_id,
        )

    def _validar_proveedor_y_moneda_de_la_oc(self, attrs):
        """Proveedor y moneda son los de la OC, como ya los siembra el front: una factura en
        MXN sobre una OC en USD (o de otro proveedor) dejaba la CxP en otra moneda que sus
        precios. Al editar, solo el campo que cambia (los dos si cambia la OC); reenviar lo
        guardado no es una edición."""
        if not {"oc", "proveedor", "moneda"} & attrs.keys():
            return
        inst = self.instance
        oc = attrs["oc"] if "oc" in attrs else getattr(inst, "oc", None)
        if oc is None:
            return
        cambia_oc = inst is None or oc.pk != inst.oc_id
        for campo, nombre in (("proveedor", "el proveedor"), ("moneda", "la moneda")):
            if campo in attrs:
                valor = attrs[campo]
                if not cambia_oc and getattr(valor, "pk", None) == getattr(inst, f"{campo}_id"):
                    continue  # reenvío del valor guardado: no es una edición
            elif cambia_oc:
                valor = getattr(inst, campo, None)
            else:
                continue
            esperado = getattr(oc, f"{campo}_id", None)
            if valor is not None and esperado is not None and valor.pk != esperado:
                raise ValidationError({campo: f"Debe ser {nombre} de la orden de compra."})

    def _validar_folio_en_la_recepcion(self, attrs):
        """Al editar: el folio no se repite entre las facturas vivas de la recepción. En el
        alta lo revisa ``perform_create`` con la recepción bloqueada. Solo si cambia el folio
        o la recepción, y solo en una factura viva (una cancelada no ocupa folio)."""
        inst = self.instance
        if inst is None or inst.estatus == FacturaProveedor.FacturaProveedorStatus.CANCELADA or not inst.activo:
            return
        folio = attrs["folio"] if "folio" in attrs else inst.folio
        recepcion = attrs["recepcion"] if "recepcion" in attrs else inst.recepcion
        if recepcion is None:
            return
        mismo_folio = (folio or "").strip().upper() == (inst.folio or "").strip().upper()
        if mismo_folio and recepcion.pk == inst.recepcion_id:
            return
        error = error_folio_repetido(recepcion.pk, folio, excluir_pk=inst.pk)
        if error:
            raise ValidationError({"folio": error})

    def _validar_recepcion_facturable(self, attrs):
        """#1659: ni una recepción cancelada ni una que Calidad revisó sin aprobar nada.
        Al editar, solo si cambia la recepción: las facturas ya registradas no se tocan."""
        recepcion = attrs.get("recepcion")
        if recepcion is None:
            return
        if self.instance is not None and self.instance.recepcion_id == recepcion.pk:
            return
        error = error_recepcion_no_facturable(recepcion)
        if error:
            raise ValidationError({"recepcion": error})

    def _validar_sucursal_del_documento(self, attrs):
        """La factura va en la sucursal de su OC y de su recepción (#813). Al editar se
        compara con lo guardado, solo si el cuerpo toca alguno de los tres campos."""
        if not {"sucursal", "oc", "recepcion"} & attrs.keys():
            return
        inst = self.instance

        def efectivo(campo):
            return attrs[campo] if campo in attrs else getattr(inst, campo, None)

        sucursal = efectivo("sucursal")
        if sucursal is None:
            return
        for campo, nombre in (("oc", "orden de compra"), ("recepcion", "recepción")):
            doc = efectivo(campo)
            if doc is not None and doc.sucursal_id and doc.sucursal_id != sucursal.pk:
                raise ValidationError({"sucursal": f"Debe ser la sucursal de la {nombre}."})

    CAMPOS_MONTO = ("subtotal", "descuento", "impuestos", "total")

    def _validar_montos_contra_lineas(self, attrs):
        """Los montos del encabezado se derivan de las líneas (#385)."""
        capturados = {k: attrs[k] for k in self.CAMPOS_MONTO if k in attrs}
        if self.instance is None:
            lineas = attrs.get("factura_proveedor_detalles") or []
            if not lineas:
                raise ValidationError({"factura_proveedor_detalles": "La factura necesita al menos una línea."})
            derivado = totales_desde_lineas(lineas)
            distintos = encabezado_cuadra(capturados, derivado)
            if distintos:
                raise ValidationError({
                    campo: f"No cuadra con las líneas (suma {derivado[campo]})." for campo in distintos
                })
            attrs.update(derivado)
            return
        # Update: las líneas no se editan, así que los montos tampoco. Una factura
        # vieja SIN líneas (creada antes de esta regla; por la API ya no se pueden
        # agregar líneas) conserva sus montos editables para poder corregirla.
        if not self.instance.factura_proveedor_detalles.exists():
            return
        cambiados = [
            k for k, v in capturados.items()
            if abs(Decimal(str(v)) - Decimal(str(getattr(self.instance, k)))) > CENTAVO
        ]
        if cambiados:
            raise ValidationError({
                campo: "Se deriva de las líneas de la factura y no se edita." for campo in cambiados
            })


class BancoSerializer(EmpresaResueltaEnServidorMixin, serializers.ModelSerializer):
    class Meta:
        model = Banco
        fields = "__all__"
        # #1609: ``POST {}`` daba de alta un banco sin nombre (``__str__`` devolvía None).
        # La columna admite null por los bancos viejos; la API ya no lo acepta.
        extra_kwargs = {"nombre": {"required": True, "allow_blank": False, "allow_null": False}}

    def validate(self, attrs):
        req = self.context.get("request")
        if req and hasattr(req, "user"):
            user_empresa = getattr(req.user, "empresa", None)
            emp = attrs.get("empresa")
            if user_empresa and emp and getattr(emp, "pk", emp) != getattr(user_empresa, "pk", user_empresa):
                raise ValidationError({"empresa": "Empresa no autorizada."})
        return attrs


class CuentaBancariaSerializer(
    _ValidaCuentaDeLaEmpresaMixin, EmpresaResueltaEnServidorMixin, serializers.ModelSerializer
):
    banco_nombre = serializers.CharField(source="banco.nombre", read_only=True)
    moneda_codigo = serializers.CharField(source="moneda.codigo_iso", read_only=True)

    class Meta:
        model = CuentaBancaria
        # Credenciales de Open Banking: ni se devuelven ni se aceptan, igual que
        # en el admin (EC-710). Su cifrado en reposo va en el issue #850.
        exclude = ("token", "refresh_token")
        # ``saldo_actual`` lo mueven cobros, pagos y movimientos bancarios; la
        # sincronización, el día que exista Open Banking (EC-710).
        read_only_fields = ("saldo_actual", "api_provider", "ultima_sincronizacion")

    def validate(self, attrs):
        req = self.context.get("request")
        emp_id = getattr(self.instance, "empresa_id", None)
        if req and hasattr(req, "user"):
            user_empresa = getattr(req.user, "empresa", None)
            emp = attrs.get("empresa")
            if user_empresa and emp and getattr(emp, "pk", emp) != getattr(user_empresa, "pk", user_empresa):
                raise ValidationError({"empresa": "Empresa no autorizada."})
            emp_id = emp_id or (getattr(emp, "pk", emp) if emp else getattr(user_empresa, "pk", None))
            banco = attrs.get("banco")
            if banco and emp_id and banco.empresa_id != emp_id:
                raise _no_existe("banco", banco)  # igual que un id inexistente (#1611)
        moneda = attrs.get("moneda")
        if moneda is not None and emp_id and moneda.empresa_id and moneda.empresa_id != emp_id:
            raise _no_existe("moneda", moneda)
        if moneda is not None and self.instance is not None:
            try:
                self.instance.exigir_moneda_sin_cambio(moneda.pk)  # #1552
            except DjangoValidationError as exc:
                raise ValidationError(exc.message_dict)
        self._validar_cuenta(attrs.get("cuenta_contable"), emp_id, "cuenta_contable")
        return attrs


class CuentaPorPagarSerializer(
    CancelacionSoloLecturaMixin, CanceladoPorNombreMixin, EmpresaResueltaEnServidorMixin, serializers.ModelSerializer
):
    proveedor_nombre = serializers.CharField(source="proveedor.nombre", read_only=True)
    factura_proveedor_folio = serializers.CharField(source="factura_proveedor.folio", read_only=True)
    moneda_id = serializers.IntegerField(source="factura_proveedor.moneda_id", read_only=True)
    moneda_codigo = serializers.CharField(source="factura_proveedor.moneda.codigo_iso", read_only=True)
    # #1622: la sucursal de la factura de proveedor; un pago es de una sola (EC-874).
    sucursal_id = serializers.IntegerField(
        source="factura_proveedor.sucursal_id", read_only=True, allow_null=True, default=None)
    sucursal_nombre = serializers.CharField(
        source="factura_proveedor.sucursal.nombre", read_only=True, allow_null=True, default=None)
    sucursal_codigo = serializers.CharField(
        source="factura_proveedor.sucursal.codigo", read_only=True, allow_null=True, default=None)
    total_pagado = serializers.SerializerMethodField()
    # EC-974: si el ``DELETE`` la borra (``false``) o la cancela con motivo (``true``).
    tiene_pagos = serializers.SerializerMethodField()

    def to_representation(self, instance):
        data = super().to_representation(instance)
        fp = instance.factura_proveedor if instance.factura_proveedor_id else None
        if fp is not None and fp.empresa_id != instance.empresa_id:
            data.update(dict.fromkeys((  # #1518
                "factura_proveedor_folio", "moneda_id", "moneda_codigo", "sucursal_id", "sucursal_nombre", "sucursal_codigo",
                "moneda", "tipo_cambio",  # #1854: los copió de esa factura
            )))
        elif fp is not None and data.get("moneda") is None:
            data["moneda"] = fp.moneda_id  # #1854: CxP anterior a que copiara la de su factura
        return data
    class Meta:
        model = CuentaPorPagar
        fields = "__all__"
        # #1854: los de su factura, al nacer, al revivirla o al re-apuntarla (servidor).
        read_only_fields = ("moneda", "tipo_cambio")

    def get_total_pagado(self, obj):
        t = Decimal(str(obj.total or 0)) - Decimal(str(obj.saldo or 0))
        return str(t.quantize(Decimal("0.01")))

    def get_tiene_pagos(self, obj) -> bool:
        """Todo uso de varias filas (listados, ``many=True``) debe pasar por
        ``CuentaPorPagarService.annotate_has_linked_payments``: sin la anotación,
        el respaldo de abajo hace una consulta por objeto. Ese respaldo es sólo
        para las respuestas de escritura (alta/edición), de una sola fila."""
        anotado = getattr(obj, "_tiene_pagos", None)
        if anotado is not None:
            return anotado
        return CuentaPorPagarService.has_linked_payments(obj)

    def validate(self, attrs):
        req = self.context.get("request")
        if req and hasattr(req, "user"):
            user_empresa = getattr(req.user, "empresa", None)
            emp = attrs.get("empresa")
            if user_empresa and emp and getattr(emp, "pk", emp) != getattr(user_empresa, "pk", user_empresa):
                raise ValidationError({"empresa": "Empresa no autorizada."})
            emp_id = getattr(emp, "pk", emp) if emp else getattr(user_empresa, "pk", None)
            prov = attrs.get("proveedor")
            if prov and emp_id and prov.empresa_id != emp_id:
                raise ValidationError({"proveedor": "Proveedor no pertenece a la empresa."})
            fp = attrs.get("factura_proveedor")
            if fp and emp_id and fp.empresa_id != emp_id:
                raise ValidationError({"factura_proveedor": "Factura de proveedor no pertenece a la empresa."})
        factura = attrs.get("factura_proveedor")
        if factura is not None:
            self._validate_single_account_per_invoice(factura)
        if self.instance is None:
            if factura is not None:
                # Misma regla que la generación automática: sólo una factura
                # Registrada origina CxP. DRF convierte a 400 por campo el
                # ErrorDeNegocio lanzado desde validate().
                CuentaPorPagarService.ensure_invoice_registered(factura)
                self._validate_matches_invoice(attrs.get("proveedor"), attrs.get("total", 0), factura)
        elif self._changes_invoice_alignment(attrs):
            reapunta = factura is not None and factura.pk != self.instance.factura_proveedor_id
            if reapunta:
                # Re-apuntar la CxP sigue la misma regla que el alta: la factura
                # destino tiene que estar Registrada.
                CuentaPorPagarService.ensure_invoice_registered(factura)
            # En una edición se vuelve a cruzar contra la factura si cambia algo de
            # lo que ata la CxP a ella: si no, una CxP creada cuadrada podía
            # editarse después hacia otra factura, otro proveedor u otro total. Al
            # re-apuntarla se cruza además la moneda, la de sus importes (#1854).
            self._validate_matches_invoice(
                attrs.get("proveedor", self.instance.proveedor),
                attrs.get("total", self.instance.total),
                factura if factura is not None else self.instance.factura_proveedor,
                moneda_id=self.instance.factura_proveedor.moneda_id if reapunta else None,
            )
        return attrs

    INVOICE_ALIGNED_FIELDS = ("factura_proveedor", "proveedor", "total")

    def _changes_invoice_alignment(self, attrs):
        # Sólo un valor distinto del vigente cuenta como cambio: un PUT que reenvía
        # los valores actuales no dispara el cruce.
        return any(
            field in attrs and attrs[field] != getattr(self.instance, field)
            for field in self.INVOICE_ALIGNED_FIELDS
        )

    def _validate_single_account_per_invoice(self, factura):
        # DRF no genera validador para un UniqueConstraint sobre un FK: sin esto
        # el duplicado llegaba a la base y volvía como IntegrityError (500).
        if self.instance is not None and self.instance.factura_proveedor_id == factura.pk:
            return
        if CuentaPorPagar.objects.filter(factura_proveedor=factura).exists():
            raise ValidationError({"factura_proveedor": DUPLICATE_INVOICE_MESSAGE})

    def _validate_matches_invoice(self, proveedor, total, factura, moneda_id=None):
        # La comparación vive en el servicio: es la misma que el ViewSet repite con
        # la factura ya bloqueada.
        CuentaPorPagarService.ensure_account_matches_invoice(
            factura, proveedor=proveedor, total=total, moneda_id=moneda_id,
        )


class CuentaPorPagarCreateSerializer(CuentaPorPagarSerializer):
    """Alta manual: ``saldo`` y ``estatus`` los fija el servidor (saldo = total,
    Pendiente), así que una CxP manual no puede nacer descuadrada.

    Es una clase aparte, y no un ``read_only`` condicionado a la instancia, para
    que el esquema OpenAPI refleje la ejecución: drf-spectacular construye los
    request de PUT/PATCH sin instancia y registra los componentes por nombre de
    serializer (el primero gana), así que con una sola clase ``saldo``/``estatus``
    salían de sólo lectura también en la edición, donde sí se aceptan.
    """

    class Meta(CuentaPorPagarSerializer.Meta):
        read_only_fields = (*CuentaPorPagarSerializer.Meta.read_only_fields, "saldo", "estatus")


class CuentaPorPagarLecturaSerializer(ResponsableFacturaProveedorMixin, CuentaPorPagarSerializer):
    """``list`` y ``retrieve`` de CxP (EC-1014): suma importes y responsable de su
    factura de proveedor. Las escrituras siguen con ``CuentaPorPagarSerializer``."""

    subtotal = serializers.DecimalField(
        source="factura_proveedor.subtotal", max_digits=18, decimal_places=2, read_only=True, allow_null=True)
    # #1635: con descuento, ``subtotal + impuestos`` no da ``total``
    # (``total = subtotal - descuento + impuestos``), como ``descuento`` de CxC (#1585).
    descuento = serializers.DecimalField(
        source="factura_proveedor.descuento", max_digits=18, decimal_places=2, read_only=True, allow_null=True)
    impuestos = serializers.DecimalField(
        source="factura_proveedor.impuestos", max_digits=18, decimal_places=2, read_only=True, allow_null=True)

    def factura_del_responsable(self, obj):
        factura = obj.factura_proveedor
        return factura if factura.empresa_id == obj.empresa_id else None

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if self.factura_del_responsable(instance) is None:
            # Factura de otra empresa: tampoco se muestran sus importes.
            data.update(subtotal=None, descuento=None, impuestos=None)
        return data


def _empresa_del_documento(serializer):
    """Empresa del pago o cobro: la de la instancia al editar; al crear, la del usuario."""
    instancia = serializer.instance
    if instancia is not None and not hasattr(instancia, "__iter__"):
        return instancia.empresa_id
    return getattr(getattr(serializer.context.get("request"), "user", None), "empresa_id", None)


def _exigir_lineas_sin_repetir(lineas, campo, documento, etiqueta, empresa_id, campo_factura):
    """#1556: la misma CxC/CxP en dos líneas del documento → 400 al validar, antes de
    escribir nada (un PATCH conserva las líneas anteriores). El servicio lo vuelve a
    revisar al aplicar, para los borradores que ya existan (#586, #1546), con el mismo
    texto (#1625) y nombrando cada cuenta por el folio de su factura (#1623): el
    queryset de la línea ya la trae en ``select_related``."""
    cuentas = {c.pk: c for c in (linea.get(campo) for linea in lineas or ()) if c is not None}
    repetidas = ids_repetidos(getattr(linea.get(campo), "pk", None) for linea in lineas or ())
    if repetidas:
        raise ValidationError(mensaje_cuentas_repetidas([
            nombre_de_cuenta(etiqueta, i, getattr(cuentas[i], campo_factura), empresa_id) for i in repetidas
        ], documento))
    return lineas


class CobroDetalleSerializer(serializers.ModelSerializer):
    class Meta:
        model = CobroDetalle
        fields = "__all__"
        extra_kwargs = {
            "cobro": {"read_only": True},
        }


class _CodigoONulo(serializers.CharField):
    """Cadena de solo lectura; vacía se entrega como ``null`` (contrato nullable)."""

    def to_representation(self, value):
        return super().to_representation(value) or None


class CobroSerializer(CancelacionSoloLecturaMixin, CanceladoPorNombreMixin, CreateOnlyNestedLinesMixin, EmpresaResueltaEnServidorMixin, serializers.ModelSerializer):
    nested_write_on_create_only = ()  # EC-541: las líneas también se editan en Borrador (lo decide la vista)
    cobro_detalles = CobroDetalleSerializer(many=True, required=False)
    cliente_nombre = serializers.CharField(source="cliente.nombre", read_only=True)
    cuenta_bancaria_alias = serializers.CharField(source="cuenta_bancaria.alias", read_only=True)
    # EC-746: quien sólo tiene ``R-CONTABILIDAD-CXC`` no lee ``cuentas-bancarias/``; la
    # moneda y si la cuenta sigue activa le llegan con el cobro (``CobroViewSet`` las une).
    cuenta_bancaria_moneda_codigo = _CodigoONulo(
        source="cuenta_bancaria.moneda.codigo_iso", read_only=True, allow_null=True
    )
    # #1552: código ISO de ``moneda`` (la del cobro, o la de su cuenta si es ``null``).
    moneda_codigo = serializers.SerializerMethodField()
    cuenta_bancaria_activo = serializers.BooleanField(source="cuenta_bancaria.activo", read_only=True)
    # EC-874: nombre y código de la sucursal junto al id (null sin líneas).
    sucursal_nombre = serializers.CharField(
        source="sucursal.nombre", read_only=True, allow_null=True, default=None,
        help_text="Nombre de la sucursal del cobro; null si aún no tiene líneas.",
    )
    sucursal_codigo = serializers.CharField(
        source="sucursal.codigo", read_only=True, allow_null=True, default=None,
        help_text="Código de la sucursal del cobro; null si aún no tiene líneas.",
    )

    def get_moneda_codigo(self, obj) -> str | None:
        moneda = obj.moneda if obj.moneda_id else getattr(obj.cuenta_bancaria, "moneda", None)
        return (moneda.codigo_iso or None) if moneda is not None else None

    class Meta:
        model = Cobro
        fields = "__all__"
        # ``activo`` solo lo apaga el DELETE, que revierte saldos (#572).
        read_only_fields = ("rep_uuid", "rep_facturama_id", "rep_fecha_timbrado", "rep_pendiente", "rep_cancelacion_solicitada", "rep_cancelacion_motivo", "rep_cancelacion_en_curso_desde", "rep_cancelado_uuid", "rep_fecha_cancelacion", "activo", "moneda", "folio")

    def get_fields(self):
        # #570: una CxC de otra empresa responde igual que una inexistente.
        fields = super().get_fields()
        empresa_id = _empresa_del_documento(self)
        fields["cliente"].queryset = Cliente.objects.filter(empresa_id=empresa_id, activo=True)
        fields["cuenta_bancaria"].queryset = CuentaBancaria.objects.filter(empresa_id=empresa_id, activo=True).select_related("moneda")
        # EC-874: la sucursal es la de las facturas de las líneas; la enviada nunca se
        # asigna, solo se compara, así que se acepta inactiva (reenviar la actual de un
        # cobro de una sucursal dada de baja no da 400). Borrador sin líneas: null.
        fields["sucursal"].queryset = Sucursal.objects.filter(empresa_id=empresa_id)
        fields["sucursal"].help_text = (
            "Sale de las facturas de las líneas; si se manda debe coincidir (si no, 400). "
            "Sin líneas: null (la enviada se ignora). Al editar las líneas de un Borrador se recalcula; "
            "sin líneas nuevas, mandar otra responde 400."
        )
        # #1623: la factura en la misma consulta de cada línea, para nombrarla por su folio.
        cxcs = CuentaPorCobrar.objects.filter(CuentaPorCobrar.q_de_la_empresa(empresa_id)).select_related("factura")
        user = getattr(self.context.get("request"), "user", None)
        if "cobro_detalles" in fields:  # el listado ligero no las trae (#1663)
            fields["cobro_detalles"].child.fields["cxc"].queryset = (
                por_sucursal(cxcs, user, "factura__sucursal") if user else cxcs)
        return fields

    def validate_cobro_detalles(self, value):
        return _exigir_lineas_sin_repetir(value, "cxc", "cobro", "CxC", _empresa_del_documento(self), "factura")

    def validate(self, attrs):
        # EC-874: con líneas nuevas (Borrador) la vista recalcula la sucursal y compara
        # contra ellas la enviada; sin líneas nuevas no cambia (#1096: otra → 400).
        if self.instance is not None and "cobro_detalles" not in attrs:
            nueva = attrs.pop("sucursal", None)
            if nueva is not None and nueva.pk != self.instance.sucursal_id:
                raise ValidationError({"sucursal": "No se puede cambiar: sale de las facturas del cobro."})
        req = self.context.get("request")
        if req and hasattr(req, "user"):
            user_empresa = getattr(req.user, "empresa", None)
            emp = attrs.get("empresa")
            if user_empresa and emp and getattr(emp, "pk", emp) != getattr(user_empresa, "pk", user_empresa):
                raise ValidationError({"empresa": "Empresa no autorizada."})
            emp_id = getattr(emp, "pk", emp) if emp else getattr(user_empresa, "pk", None)
            if self.instance is not None:  # #569: en edición manda la empresa del cobro
                emp_id = self.instance.empresa_id
            cliente = attrs.get("cliente")
            if cliente and emp_id and cliente.empresa_id != emp_id:
                raise ValidationError({"cliente": "Cliente no pertenece a la empresa."})
            cta = attrs.get("cuenta_bancaria")
            if cta and emp_id and cta.empresa_id != emp_id:
                raise ValidationError({"cuenta_bancaria": "Cuenta bancaria no pertenece a la empresa."})
        # EC-537: la moneda sale de la cuenta; fuera de MXN el tipo de cambio es obligatorio.
        cta = attrs.get("cuenta_bancaria") or getattr(self.instance, "cuenta_bancaria", None)
        if cta:
            attrs["moneda"] = cta.moneda
            if cta.moneda.codigo_iso.upper() == "MXN":
                attrs["tipo_cambio"] = Decimal("1")
            else:
                previo = self.instance if self.instance and self.instance.moneda_id == cta.moneda_id else None
                tc = attrs.get("tipo_cambio", previo.tipo_cambio if previo else None)
                if tc is None and cta.moneda.codigo_iso.upper() == "USD":
                    from finanzas.services.banxico import tipo_cambio_oficial  # EC-585
                    from django.utils import timezone

                    tc = tipo_cambio_oficial(attrs.get("fecha_cobro") or timezone.localdate())
                    if tc is not None:
                        attrs["tipo_cambio"] = tc
                if tc is None or tc <= 0:
                    raise ValidationError({"tipo_cambio": f"Indica el tipo de cambio (MXN por {cta.moneda.codigo_iso})."})
        return attrs


class PagoDetalleSerializer(serializers.ModelSerializer):
    class Meta:
        model = PagoDetalle
        fields = "__all__"
        extra_kwargs = {
            "pago": {"read_only": True},
        }


class PagoSerializer(CancelacionSoloLecturaMixin, CanceladoPorNombreMixin, CreateOnlyNestedLinesMixin, EmpresaResueltaEnServidorMixin, serializers.ModelSerializer):
    nested_write_on_create_only = ("pago_detalles",)
    pago_detalles = PagoDetalleSerializer(many=True, required=False)
    proveedor_nombre = serializers.CharField(source="proveedor.nombre", read_only=True)
    cuenta_bancaria_alias = serializers.CharField(source="cuenta_bancaria.alias", read_only=True)
    # EC-874: nombre y código de la sucursal junto al id (null sin líneas).
    sucursal_nombre = serializers.CharField(
        source="sucursal.nombre", read_only=True, allow_null=True, default=None,
        help_text="Nombre de la sucursal del pago; null si aún no tiene líneas.",
    )
    sucursal_codigo = serializers.CharField(
        source="sucursal.codigo", read_only=True, allow_null=True, default=None,
        help_text="Código de la sucursal del pago; null si aún no tiene líneas.",
    )

    class Meta:
        model = Pago
        fields = "__all__"

    def get_fields(self):
        # #1077: sucursal, proveedor y cuenta de otra empresa responden igual que
        # un id inexistente (mismo patrón que cobros, #570).
        fields = super().get_fields()
        empresa_id = _empresa_del_documento(self)
        # EC-874: la sucursal es la de las facturas de proveedor de las líneas; la enviada
        # nunca se asigna, solo se compara, así que se acepta inactiva. Las líneas solo
        # se escriben al crear, así que al editar no cambia (#1096).
        fields["sucursal"].queryset = Sucursal.objects.filter(empresa_id=empresa_id)
        fields["sucursal"].help_text = (
            "Sale de las facturas de proveedor de las líneas; si se manda debe coincidir (si no, 400). "
            "Sin líneas: null (la enviada se ignora). Al editar, mandar otra responde 400."
        )
        fields["proveedor"].queryset = Proveedor.objects.filter(empresa_id=empresa_id)
        # #1621: una cuenta inactiva responde como inexistente, igual que en cobros.
        fields["cuenta_bancaria"].queryset = CuentaBancaria.objects.filter(
            empresa_id=empresa_id, activo=True,
        ).select_related("moneda")
        # EC-874: una CxP de otra empresa responde igual que un id inexistente (#570).
        # #1623: con su factura en la misma consulta, para nombrarla por su folio.
        detalles = fields.get("pago_detalles")
        if detalles is not None and not detalles.read_only:
            detalles.child.fields["cxp"].queryset = CuentaPorPagar.objects.filter(
                empresa_id=empresa_id,
            ).select_related("factura_proveedor").defer("factura_proveedor__pdf_adjunto")  # EC-1025
        return fields

    def validate_pago_detalles(self, value):
        empresa_id = _empresa_del_documento(self)
        # #1889 (EC-1111 en cobros): la CxP y su factura de proveedor, ambas de la empresa del
        # pago, antes que cualquier otra regla de las líneas, para no nombrar una ajena por su
        # folio. El queryset de ``cxp`` acota sólo por la CxP y ya trae la factura en
        # ``select_related``: sin consultas extra.
        for linea in value:
            cxp = linea.get("cxp")
            if cxp is not None and not cxp.admite_pago_de_la_empresa(empresa_id):
                raise ValidationError(CuentaPorPagar.mensaje_otra_empresa(cxp.pk))
        return _exigir_lineas_sin_repetir(value, "cxp", "pago", "CxP", empresa_id, "factura_proveedor")

    def validate(self, attrs):
        if self.instance is not None:
            # #1063: la sucursal se fija al crear. #1096: antes se ignoraba en silencio.
            nueva = attrs.pop("sucursal", None)
            if nueva is not None and nueva.pk != self.instance.sucursal_id:
                raise ValidationError({"sucursal": "No se puede cambiar: sale de las facturas del pago."})
        req = self.context.get("request")
        if req and hasattr(req, "user"):
            user_empresa = getattr(req.user, "empresa", None)
            emp = attrs.get("empresa")
            if user_empresa and emp and getattr(emp, "pk", emp) != getattr(user_empresa, "pk", user_empresa):
                raise ValidationError({"empresa": "Empresa no autorizada."})
            emp_id = getattr(emp, "pk", emp) if emp else getattr(user_empresa, "pk", None)
            prov = attrs.get("proveedor")
            if prov and emp_id and prov.empresa_id != emp_id:
                raise ValidationError({"proveedor": "Proveedor no pertenece a la empresa."})
            cta = attrs.get("cuenta_bancaria")
            if cta and emp_id and cta.empresa_id != emp_id:
                raise ValidationError({"cuenta_bancaria": "Cuenta bancaria no pertenece a la empresa."})
        return attrs


class MovimientoBancarioSerializer(CancelacionSoloLecturaMixin, CanceladoPorNombreMixin, serializers.ModelSerializer):
    cuenta_bancaria_alias = serializers.CharField(source="cuenta_bancaria.alias", read_only=True)

    class Meta:
        model = MovimientoBancario
        fields = "__all__"

    def validate(self, attrs):
        req = self.context.get("request")
        if req and hasattr(req, "user"):
            user_empresa = getattr(req.user, "empresa", None)
            cta = attrs.get("cuenta_bancaria")
            if cta and user_empresa and cta.empresa_id != getattr(user_empresa, "pk", None):
                raise ValidationError({"cuenta_bancaria": "Cuenta bancaria no pertenece a la empresa."})
            if attrs.get("cobro") and cta and attrs["cobro"].cuenta_bancaria_id != getattr(cta, "pk", cta):
                raise ValidationError({"cobro": "Cobro corresponde a otra cuenta bancaria."})
            if attrs.get("pago") and cta and attrs["pago"].cuenta_bancaria_id != getattr(cta, "pk", cta):
                raise ValidationError({"pago": "Pago corresponde a otra cuenta bancaria."})
        # Se valida al guardar, no solo cuando el motor genera la póliza (#894).
        contrapartida = attrs.get("cuenta_contable_contrapartida")
        cta = attrs.get("cuenta_bancaria") or getattr(self.instance, "cuenta_bancaria", None)
        if contrapartida is not None and cta is not None and contrapartida.empresa_id != cta.empresa_id:
            raise _no_existe("cuenta_contable_contrapartida", contrapartida)
        return attrs


class ConciliacionBancariaSerializer(CancelacionSoloLecturaMixin, CanceladoPorNombreMixin, serializers.ModelSerializer):
    diferencia = serializers.SerializerMethodField()
    cuenta_bancaria_alias = serializers.CharField(source="cuenta_bancaria.alias", read_only=True)

    class Meta:
        model = ConciliacionBancaria
        fields = "__all__"
        # El estatus cambia por ``cerrar/`` y ``cancelar/``; ``saldo_libros`` lo
        # calcula ``preparar/`` (#893).
        read_only_fields = ("estatus", "saldo_libros", "created_at", "updated_at")

    def validate(self, attrs):
        cta = attrs.get("cuenta_bancaria")
        if cta is None:
            return attrs
        if self.instance is not None:
            # La empresa de la conciliación es la de su cuenta: no se cambia (#893).
            if cta.empresa_id != self.instance.cuenta_bancaria.empresa_id:
                raise _no_existe("cuenta_bancaria", cta)
            if cta.pk != self.instance.cuenta_bancaria_id:
                raise ValidationError({"cuenta_bancaria": "No se cambia la cuenta de una conciliación."})
            return attrs
        user = getattr(self.context.get("request"), "user", None)
        empresa_id = getattr(getattr(user, "empresa", None), "pk", None)
        if cta.empresa_id != empresa_id:
            raise _no_existe("cuenta_bancaria", cta)
        return attrs

    def get_diferencia(self, obj):
        return str((Decimal(str(obj.saldo_estado_cuenta or 0)) - Decimal(str(obj.saldo_libros or 0))).quantize(Decimal("0.01")))


class NotaCreditoDetalleSerializer(serializers.ModelSerializer):
    class Meta:
        model = NotaCreditoDetalle
        fields = "__all__"
        extra_kwargs = {
            "nota_credito": {"read_only": True},
        }


IMPORTES_NOTA_CREDITO = ("subtotal", "impuestos", "total")
TOTAL_NOTA_CREDITO_EN_CERO = "El total debe ser mayor a 0 para emitir la nota."


def validar_importes_nota_credito(subtotal, impuestos, total, *, emite):
    """Los importes de una nota de crédito, en cualquier moneda y con o sin contabilización.

    - Ninguno negativo, y ``total`` mayor a 0 para emitirla (#1620): con importes
      negativos la póliza llevaba un cargo negativo (500 por ``ck_poliza_detalle_cargo_xor_abono``)
      y una nota Emitida en 0 no acreditaba nada. El error va en el campo.
    - ``subtotal + impuestos`` igual a ``total`` ±0.01 (#1537): una nota con solo
      ``total`` se rechaza. Es una regla entre los tres importes y sale en
      ``non_field_errors`` (#1618): con la clave ``total`` el formulario marcaba ese
      campo aunque el usuario hubiera cambiado otro.
    """
    valores = dict(zip(IMPORTES_NOTA_CREDITO, (Decimal(str(v or 0)) for v in (subtotal, impuestos, total))))
    errores = {campo: ["No puede ser negativo."] for campo, valor in valores.items() if valor < 0}
    if emite and "total" not in errores and valores["total"] <= 0:
        errores["total"] = [TOTAL_NOTA_CREDITO_EN_CERO]
    if errores:
        raise ValidationError(errores)
    subtotal, impuestos, total = valores.values()
    if abs(subtotal + impuestos - total) > Decimal("0.01"):
        raise ValidationError({api_settings.NON_FIELD_ERRORS_KEY: [
            f"subtotal ({subtotal}) + impuestos ({impuestos}) debe ser igual a total ({total})."
        ]})


class NotaCreditoSerializer(CancelacionSoloLecturaMixin, CanceladoPorNombreMixin, CreateOnlyNestedLinesMixin, serializers.ModelSerializer):
    nested_write_on_create_only = ("nota_credito_detalles",)
    nota_credito_detalles = NotaCreditoDetalleSerializer(many=True, required=False)
    cliente_nombre = serializers.CharField(source="cliente.nombre", read_only=True)
    factura_folio = serializers.CharField(source="factura.folio", read_only=True)

    class Meta:
        model = NotaCredito
        fields = "__all__"
        # El estado fiscal solo lo escriben el timbrado, la conciliación y la cancelación ante
        # el SAT (auditoría 14 dic 2026).
        read_only_fields = (
            "cfdi_uuid", "facturama_id", "cfdi_fecha_timbrado", "cfdi_pendiente", "cfdi_pendiente_desde",
            "cfdi_cancelado", "cfdi_cancelacion_solicitada", "cfdi_cancelacion_motivo",
            "cfdi_cancelacion_en_curso_desde",
        )

    def validate(self, attrs):
        req = self.context.get("request")
        if req and hasattr(req, "user"):
            user_empresa = getattr(req.user, "empresa", None)
            factura = attrs.get("factura")
            cliente = attrs.get("cliente")
            if factura and user_empresa and factura.empresa_id != getattr(user_empresa, "pk", None):
                raise ValidationError({"factura": "Factura no pertenece a la empresa."})
            # Un PATCH con solo uno de los dos se compara contra el otro ya guardado.
            if self.instance is not None:
                factura = factura or self.instance.factura
                cliente = cliente or self.instance.cliente
            if cliente and factura and cliente.pk != getattr(factura, "cliente_id", None):
                raise ValidationError({"cliente": "Cliente no coincide con la factura."})
        # Los importes los valida la vista (``validar_importes_nota_credito``) con la nota
        # ya bloqueada: si la petición la emite se decide contra la fila, no contra esta
        # instancia leída antes del lock (#1619).
        return attrs


# == Lectura (list/retrieve) con los datos del PDF (EC-904) =====================
#
# Solo los usan ``list`` y ``retrieve``, cuyos querysets unen estas relaciones en
# bloque. Create, update y las acciones (``cancelar``, ``contabilizar``,
# ``timbrar``...) siguen con los serializers base, con la forma y las consultas de
# siempre: después de mutar, el frontend relee el detalle.


class PolizaDetalleLecturaSerializer(PolizaDetalleSerializer):
    # Mismos nombres que ``PolizaDetalleRelacionadoSerializer``; ``null`` si la línea
    # perdió su cuenta (SET_NULL).
    cuenta_contable_codigo = serializers.CharField(source="cuenta_contable.codigo", read_only=True, default=None)
    cuenta_contable_nombre = serializers.CharField(source="cuenta_contable.nombre", read_only=True, default=None)


class PolizaLecturaListSerializer(serializers.ListSerializer):
    """Busca una sola vez los folios de origen de todo el listado (EC-1014)."""

    def to_representation(self, data):
        polizas = list(data.all() if isinstance(data, Manager) else data)
        self.child.folios_de_origen = folios_de_origen(polizas)
        return super().to_representation(polizas)


class PolizaLecturaSerializer(PolizaSerializer):
    poliza_detalles = PolizaDetalleLecturaSerializer(many=True, read_only=True)
    # EC-1014: ``usuario_creacion`` viene en ``select_related``; ``origen_folio`` se
    # calcula al leer (``poliza_origen_service``).
    usuario_creacion_nombre = serializers.SerializerMethodField()
    origen_folio = serializers.SerializerMethodField()
    # #1575: mismos nombres que Cobro/Pago; ``sucursal`` viene en ``select_related``.
    sucursal_nombre = serializers.CharField(source="sucursal.nombre", read_only=True, default=None)
    sucursal_codigo = serializers.CharField(source="sucursal.codigo", read_only=True, default=None)

    # El mapa del listado, que llena ``PolizaLecturaListSerializer``. En el detalle es
    # ``None`` y se busca solo el de esa póliza.
    folios_de_origen = None

    class Meta(PolizaSerializer.Meta):
        list_serializer_class = PolizaLecturaListSerializer

    def get_usuario_creacion_nombre(self, obj) -> str | None:
        return nombre_para_mostrar_usuario(obj.usuario_creacion)

    def get_origen_folio(self, obj) -> str | None:
        folios = folios_de_origen([obj]) if self.folios_de_origen is None else self.folios_de_origen
        return folios.get((obj.empresa_id, obj.origen_tipo, obj.origen_id))


class PolizaLigeraSerializer(PolizaLecturaSerializer):
    """``GET /polizas/?ligero=1`` (#1566): la lectura sin ``poliza_detalles``. Los totales
    salen de ``suma_cargos``/``suma_abonos`` y ``tiene_documentos_ligados`` (si alguna línea
    tiene factura, factura de proveedor, pago, cobro o movimiento bancario), que anota
    ``PolizaViewSet``."""

    poliza_detalles = None  # quita el campo heredado
    tiene_documentos_ligados = serializers.SerializerMethodField()

    def _sumas(self, obj):
        return (
            Decimal(obj.suma_cargos).quantize(Decimal("0.01")),
            Decimal(obj.suma_abonos).quantize(Decimal("0.01")),
        )

    def get_tiene_documentos_ligados(self, obj) -> bool:
        return obj.tiene_documentos_ligados


class FacturaProveedorDetalleLecturaSerializer(FacturaProveedorDetalleSerializer):
    # Convención de los renglones de compras.
    # Línea de maquila sin producto (SM de OB/OR): ``null`` y el texto en ``descripcion``.
    producto_nombre = serializers.CharField(source="producto.nombre", read_only=True, default=None)
    producto_codigo = serializers.CharField(source="producto.codigo", read_only=True, default=None)
    # El catálogo oficial no tiene ``codigo`` (#1688), como ``producto_cod_proscai`` de compras.
    producto_cod_proscai = serializers.CharField(source="producto.cod_proscai", read_only=True, default=None)


class AjusteLineaMaquilaSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    precio_unitario = serializers.DecimalField(max_digits=18, decimal_places=2, min_value=Decimal("0"), required=False)
    descuento = serializers.DecimalField(max_digits=18, decimal_places=2, min_value=Decimal("0"), required=False)
    impuesto = serializers.DecimalField(max_digits=18, decimal_places=2, min_value=Decimal("0"), required=False)


class AjusteMaquilaSerializer(serializers.Serializer):
    lineas = AjusteLineaMaquilaSerializer(many=True, allow_empty=False)


class FacturaProveedorLecturaSerializer(ResponsableFacturaProveedorMixin, FacturaProveedorSerializer):
    factura_proveedor_detalles = FacturaProveedorDetalleLecturaSerializer(many=True, read_only=True)


class FacturaProveedorLigeraSerializer(FacturaProveedorLecturaSerializer):
    """``GET /facturas-proveedor/?ligero=1`` (EC-1015): la lectura con ``num_partidas``,
    que anota ``FacturaProveedorViewSet``, en lugar de las partidas."""

    factura_proveedor_detalles = None  # quita el campo heredado
    # Método y no ``IntegerField``: con ``source`` propio, ``?ordering=`` lo aceptaría.
    num_partidas = serializers.SerializerMethodField()

    def get_num_partidas(self, obj) -> int:
        return obj.num_partidas

    def get_tiene_pdf_adjunto(self, obj) -> bool:
        # Mismo valor que el heredado: solo le da su tipo en el OpenAPI.
        return super().get_tiene_pdf_adjunto(obj)


class _FacturaDeLaEmpresaDelDocumentoMixin:
    """#1553 (como #1518 en CxC): los datos de la factura de la línea salen en ``null``
    si la factura es de otra empresa que el cobro o pago. Sin consultas: la factura
    viene con la línea y el documento es el padre del prefetch."""

    documento = None  # "cobro" o "pago"
    factura = None  # ruta a la factura desde la línea: "cxc.factura"
    campos_factura = ()

    def to_representation(self, instance):
        data = super().to_representation(instance)
        cuenta, _, atributo = self.factura.partition(".")
        factura = getattr(getattr(instance, cuenta, None), atributo, None)
        if factura is not None and factura.empresa_id != getattr(instance, self.documento).empresa_id:
            for campo in self.campos_factura:
                data[campo] = None
        return data


class CobroDetalleLecturaSerializer(_FacturaDeLaEmpresaDelDocumentoMixin, CobroDetalleSerializer):
    # Factura de la CxC, con los nombres de ``CuentaPorCobrarSerializer``. Sin saldo.
    factura_id = serializers.IntegerField(source="cxc.factura_id", read_only=True)
    factura_folio = serializers.CharField(source="cxc.factura.folio", read_only=True, default=None)
    # EC-1107: como en ``CuentaPorCobrarSerializer``; ``CobroViewSet`` lo anota en las líneas.
    factura_metodo_pago = serializers.SerializerMethodField()

    documento, factura, campos_factura = (
        "cobro", "cxc.factura", ("factura_id", "factura_folio", "factura_metodo_pago"))

    @extend_schema_field(_CAMPO_FACTURA_METODO_PAGO)
    def get_factura_metodo_pago(self, obj):
        return _factura_metodo_pago(obj, obj.cxc.factura)


def _linea_ppd(cobro, linea):
    """EC-1107: la línea es de una factura de la empresa del cobro y su
    ``factura_metodo_pago`` es PPD (lo que la línea serializada muestra). EC-1111: la
    empresa con la regla del REP (``admite_cobro_de_la_empresa``: CxC efectiva y factura)."""
    return linea.cxc.admite_cobro_de_la_empresa(cobro.empresa_id) and _factura_metodo_pago(linea, linea.cxc.factura) == "PPD"


class CobroLecturaSerializer(CobroSerializer):
    cobro_detalles = CobroDetalleLecturaSerializer(many=True, read_only=True)
    # EC-1107: ``true`` solo si el cobro tiene líneas y todas son de facturas PPD (la regla
    # de ``factura_metodo_pago``). No dice si el REP se puede timbrar: las demás condiciones
    # (cobro aplicado, sin REP, facturas timbradas...) siguen en ``timbrar-rep/``. Solo en
    # la lectura (listado, ``?ligero=1`` y detalle); las respuestas de escritura no lo traen.
    facturas_ppd = serializers.SerializerMethodField()

    @extend_schema_field(OpenApiTypes.BOOL)
    def get_facturas_ppd(self, obj) -> bool:
        anotado = getattr(obj, "facturas_ppd", None)  # listado ligero (``CobroViewSet``)
        if anotado is not None:
            return anotado
        lineas = list(obj.cobro_detalles.all())  # listado y detalle: las del prefetch
        return bool(lineas) and all(_linea_ppd(obj, linea) for linea in lineas)


class _NumPartidasMixin(serializers.Serializer):
    """``num_partidas`` (entero) del listado ligero, que anota el viewset por
    subconsulta. Método y no ``IntegerField``: con ``source`` propio ``?ordering=`` lo
    aceptaría (como ``FacturaProveedorLigeraSerializer``)."""

    num_partidas = serializers.SerializerMethodField()

    def get_num_partidas(self, obj) -> int:
        return obj.num_partidas


class CobroLigeraSerializer(_NumPartidasMixin, CobroLecturaSerializer):
    """``GET /cobros/?ligero=1`` (#1663): la lectura con ``num_partidas`` en lugar de
    ``cobro_detalles``; el resto de los campos no cambia."""

    cobro_detalles = None  # quita el campo heredado


class PagoDetalleLecturaSerializer(_FacturaDeLaEmpresaDelDocumentoMixin, PagoDetalleSerializer):
    # Nombre de ``CuentaPorPagarSerializer``.
    factura_proveedor_folio = serializers.CharField(source="cxp.factura_proveedor.folio", read_only=True, default=None)

    documento, factura, campos_factura = "pago", "cxp.factura_proveedor", ("factura_proveedor_folio",)


class PagoLecturaSerializer(PagoSerializer):
    pago_detalles = PagoDetalleLecturaSerializer(many=True, read_only=True)
    # El pago no guarda moneda: es la de su cuenta bancaria, con la forma de
    # ``FacturaSerializer`` (id + código ISO). Sin tipo de cambio: el pago todavía
    # no lo registra; su CxP y su factura de proveedor sí (#1854).
    moneda = serializers.IntegerField(source="cuenta_bancaria.moneda_id", read_only=True)
    moneda_nombre = serializers.CharField(source="cuenta_bancaria.moneda.codigo_iso", read_only=True)


class PagoLigeraSerializer(_NumPartidasMixin, PagoLecturaSerializer):
    """``GET /pagos/?ligero=1`` (#1663): la lectura con ``num_partidas`` en lugar de
    ``pago_detalles``; el resto de los campos no cambia."""

    pago_detalles = None  # quita el campo heredado


class NotaCreditoDetalleLecturaSerializer(NotaCreditoDetalleSerializer):
    # Lo que se acredita, del renglón de la factura (regla de ``FacturaDetalleSerializer``):
    # producto, o servicio extra con talla ``null``.
    producto_nombre = serializers.SerializerMethodField()
    talla_nombre = serializers.CharField(
        source="factura_detalle.pedido_detalle_talla.talla.nombre", read_only=True, default=None
    )

    def get_producto_nombre(self, obj) -> str | None:
        return nombre_producto_o_servicio(obj.factura_detalle)


class NotaCreditoLecturaSerializer(NotaCreditoSerializer):
    nota_credito_detalles = NotaCreditoDetalleLecturaSerializer(many=True, read_only=True)
    # La nota no guarda moneda ni tipo de cambio: son los de su factura. Moneda con la
    # forma de ``FacturaSerializer``; tipo de cambio ``1`` en MXN y ``null`` si la
    # factura en otra moneda no lo tiene.
    moneda = serializers.IntegerField(source="factura.moneda_id", read_only=True)
    moneda_nombre = serializers.CharField(source="factura.moneda.codigo_iso", read_only=True)
    tipo_cambio = serializers.DecimalField(
        source="factura.tipo_cambio_mxn", max_digits=18, decimal_places=6, read_only=True, allow_null=True
    )
    factura_uuid = serializers.CharField(source="factura.cfdi_uuid", read_only=True, default=None)


class NotaCreditoListSerializer(VendedorAnotadoMixin, NotaCreditoLecturaSerializer):
    """``GET /notas-credito/`` (EC-1016): la lectura más el vendedor de su factura. El
    detalle y las escrituras no cambian."""


class NotaCreditoLigeraSerializer(_NumPartidasMixin, NotaCreditoListSerializer):
    """``GET /notas-credito/?ligero=1`` (#1663): el listado (con vendedor) con
    ``num_partidas`` en lugar de ``nota_credito_detalles``."""

    nota_credito_detalles = None  # quita el campo heredado


class AlertaMoraSerializer(serializers.ModelSerializer):
    class Meta:
        model = AlertaMora
        fields = "__all__"

    def validate(self, attrs):
        req = self.context.get("request")
        if req and hasattr(req, "user"):
            user_empresa = getattr(req.user, "empresa", None)
            emp = attrs.get("empresa")
            if user_empresa and emp and getattr(emp, "pk", emp) != getattr(user_empresa, "pk", user_empresa):
                raise ValidationError({"empresa": "Empresa no autorizada."})
        return attrs

FEDERAL_TAXES = {"IVA", "ISR", "IEPS"}
# Catálogo c_ObjetoImp del SAT.
OBJETO_IMP_CHOICES = ["01", "02", "03", "04", "05"]
UNIT_CODE_RE = r"^[A-Za-z0-9]{2,3}$"          # c_ClaveUnidad (p. ej. E48, H87, KGM)
CODE_PROD_SERV_RE = r"^[0-9]{8}$"             # c_ClaveProdServ (8 dígitos)
CUENTA_PREDIAL_RE = r"^[0-9]{1,150}$"         # según la documentación
PEDIMENTO_RE = r"^[0-9]{2} [0-9]{2} [0-9]{4} [0-9]{7}$"  # "21 47 3807 8003832"
 

class ProductTaxSerializer(serializers.Serializer):
    Name = serializers.CharField(max_length=50)
    # Doc: [0-4][0-9]?.[0-9]{1,6}|0  ->  de 0 a 49.999999 con hasta 6 decimales
    Rate = serializers.DecimalField(
        max_digits=8,
        decimal_places=6,
        min_value=Decimal("0"),
        max_value=Decimal("49.999999"),
        required=False,
    )
    IsRetention = serializers.BooleanField(default=False)
    IsFederalTax = serializers.BooleanField(default=True)
    IsQuota = serializers.BooleanField(default=False)
    # Doc: [0-9]{1,18}(.[0-9]{1,6})?
    Total = serializers.DecimalField(
        max_digits=24,
        decimal_places=6,
        min_value=Decimal("0"),
        required=False,
    )
 
    def validate(self, attrs):
        if "Rate" not in attrs and "Total" not in attrs:
            raise serializers.ValidationError("Debes indicar 'Rate' o 'Total'.")
 
        if attrs.get("IsFederalTax", True):
            name = attrs.get("Name", "").upper()
            if name and name not in FEDERAL_TAXES:
                raise serializers.ValidationError(
                    {"Name": f"Un impuesto federal debe ser uno de: {', '.join(sorted(FEDERAL_TAXES))}."}
                )
            attrs["Name"] = name
        return attrs
 
class ItemComplementSerializer(serializers.Serializer):
    EducationalInstitution = serializers.DictField(required=False)
    ThirdPartyAccount = serializers.DictField(required=False)
    HidroYPetro = serializers.DictField(required=False)

class FacturamaProductSerializer(serializers.Serializer):
    Unit = serializers.CharField(min_length=1, max_length=20)
    UnitCode = serializers.RegexField(
        UNIT_CODE_RE,
        error_messages={"invalid": "Clave de unidad SAT inválida (2 o 3 caracteres alfanuméricos, p. ej. E48, H87)."},
    )
    IdentificationNumber = serializers.CharField(
        max_length=50, required=False, allow_blank=True, allow_null=True
    )
    Name = serializers.CharField(min_length=2, max_length=50)
    Description = serializers.CharField(max_length=1000)
    Price = serializers.DecimalField(
        max_digits=24, decimal_places=6, min_value=Decimal("0")
    )
    CodeProdServ = serializers.RegexField(
        CODE_PROD_SERV_RE,
        error_messages={"invalid": "La clave de producto/servicio del SAT debe tener 8 dígitos."},
    )
    CodeProdServName = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    CuentaPredial = serializers.RegexField(
        CUENTA_PREDIAL_RE,
        required=False,
        allow_null=True,
        error_messages={"invalid": "La cuenta predial solo admite dígitos (1 a 150)."},
    )
    CuentasPredial = serializers.ListField(
        child=serializers.RegexField(
            CUENTA_PREDIAL_RE,
            error_messages={"invalid": "La cuenta predial solo admite dígitos (1 a 150)."},
        ),
        required=False,
        allow_null=True,
    )
    NumerosPedimento = serializers.ListField(
        child=serializers.RegexField(
            PEDIMENTO_RE,
            error_messages={"invalid": "Formato de pedimento inválido. Usa 'AA AA NNNN NNNNNNN'."},
        ),
        required=False,
        allow_null=True,
    )
    Complement = ItemComplementSerializer(required=False, allow_null=True)
    Taxes = ProductTaxSerializer(many=True, required=False, allow_null=True)
    ObjetoImp = serializers.ChoiceField(
        choices=OBJETO_IMP_CHOICES, required=False, allow_null=True
    )
 
 
    def validate_UnitCode(self, value):
        return value.upper()
 
    def validate_Taxes(self, taxes):
        seen = set()
        for tax in taxes or []:
            key = (
                tax["Name"].upper(),
                tax.get("IsRetention", False),
                tax.get("IsFederalTax", True),
            )
            if key in seen:
                kind = "retención" if key[1] else "traslado"
                raise serializers.ValidationError(
                    f"El impuesto '{key[0]}' ({kind}) está repetido."
                )
            seen.add(key)
        return taxes
 
    def validate(self, attrs):
        objeto_imp = attrs.get("ObjetoImp")
        taxes = attrs.get("Taxes")
 
        if objeto_imp == "01" and taxes:
            raise serializers.ValidationError(
                {"Taxes": "Con ObjetoImp '01' (no objeto de impuesto) no se deben enviar impuestos."}
            )
        if objeto_imp == "02" and not self.partial and not taxes:
            raise serializers.ValidationError(
                {"Taxes": "Con ObjetoImp '02' (sí objeto de impuesto) se requiere al menos un impuesto."}
            )
        return attrs
 
 
    def to_facturama_payload(self) -> dict:
        return _clean(self.validated_data)
 
def _clean(value):
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items() if v is not None}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    if isinstance(value, Decimal):
        return float(value)
    return value

class FacturamaReceiverSerializer(serializers.Serializer):
    Rfc = serializers.CharField(
        max_length=13,
        min_length=12
    )
    Name = serializers.CharField(
        max_length=254
    )
    CfdiUse = serializers.CharField()
    FiscalRegime = serializers.CharField()
    TaxZipCode = serializers.CharField(
        max_length=5,
        min_length=5
    )

class FacturamaItemSerializer(serializers.Serializer):
    ProductCode = serializers.CharField()
    Description = serializers.CharField(
        max_length=1000
    )
    UnitCode = serializers.CharField()
    Quantity = serializers.DecimalField(
        max_digits=18,
        decimal_places=6
    )
    UnitPrice = serializers.DecimalField(
        max_digits=18,
        decimal_places=6
    )
    TaxObject = serializers.CharField()

class FacturamaCfdiCreateSerializer(serializers.Serializer):
    NameId = serializers.IntegerField(
        required=False,
        default=1
    )

    Date = serializers.DateTimeField()

    Currency = serializers.CharField(
        max_length=3,
        min_length=3
    )

    ExpeditionPlace = serializers.CharField(
        max_length=5,
        min_length=5
    )

    Exportation = serializers.ChoiceField(
        choices=[
            ("01", "No aplica"),
            ("02", "Definitiva con clave A1"),
            ("03", "Temporal"),
            ("04", "Definitiva distinta de A1"),
        ]
    )

    CfdiType = serializers.ChoiceField(
        choices=[
            ("I", "Ingreso"),
            ("E", "Egreso"),
            ("T", "Traslado"),
            ("N", "Nómina"),
            ("P", "Pago"),
        ]
    )

    PaymentForm = serializers.ChoiceField(
        choices=[
            ("01", "Efectivo"),
            ("02", "Cheque nominativo"),
            ("03", "Transferencia electrónica"),
            ("04", "Tarjeta de crédito"),
            ("05", "Monedero electrónico"),
            ("06", "Dinero electrónico"),
            ("08", "Vales de despensa"),
            ("12", "Dación en pago"),
            ("13", "Pago por subrogación"),
            ("14", "Pago por consignación"),
            ("15", "Condonación"),
            ("17", "Compensación"),
            ("23", "Novación"),
            ("24", "Confusión"),
            ("25", "Remisión de deuda"),
            ("26", "Prescripción o caducidad"),
            ("27", "A satisfacción del acreedor"),
            ("28", "Tarjeta de débito"),
            ("29", "Tarjeta de servicios"),
            ("30", "Aplicación de anticipos"),
            ("31", "Intermediario pagos"),
            ("99", "Por definir"),
        ],
        required=False
    )

    PaymentMethod = serializers.ChoiceField(
        choices=[
            ("PUE", "Pago en una sola exhibición"),
            ("PPD", "Pago en parcialidades o diferido"),
        ],
        required=False
    )

    Receiver = FacturamaReceiverSerializer()

    Items = FacturamaItemSerializer(
        many=True,
        allow_empty=False
    )

    def validate(self, attrs):
        payment_method = attrs.get("PaymentMethod")
        payment_form = attrs.get("PaymentForm")

        if payment_method == "PPD" and payment_form != "99":
            raise serializers.ValidationError({
                "PaymentForm": (
                    "PaymentForm debe ser '99' cuando "
                    "PaymentMethod es 'PPD'."
                )
            })

        return attrs

class FacturamaCfdiFileSerializer(serializers.Serializer):

    FORMAT_CHOICES = [
        ("pdf", "PDF"),
        ("html", "HTML"),
        ("xml", "XML"),
    ]

    TYPE_CHOICES = [
        ("payroll", "Payroll"),
        ("received", "Received"),
        ("issued", "Issued"),
        ("issuedLite", "Issued Lite"),
    ]

    format = serializers.ChoiceField(
        choices=FORMAT_CHOICES
    )

    type = serializers.ChoiceField(
        choices=TYPE_CHOICES
    )

    id = serializers.CharField(
        required=True
    )

class FacturamaAcuseSerializer(serializers.Serializer):

    FORMAT_CHOICES = [
        ("pdf", "PDF"),
        ("html", "HTML"),
    ]

    TYPE_CHOICES = [
        ("payroll", "Payroll"),
        ("issued", "Issued"),
        ("issuedLite", "Issued Lite"),
    ]

    format = serializers.ChoiceField(
        choices=FORMAT_CHOICES
    )

    type = serializers.ChoiceField(
        choices=TYPE_CHOICES
    )

    id = serializers.CharField(
        required=True
    )
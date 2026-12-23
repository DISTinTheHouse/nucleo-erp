from drf_spectacular.utils import extend_schema_field
from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone
from rest_framework import serializers
from terceros.models import Proveedor, Cliente, DireccionCliente
from nucleo.models import SatRegimenFiscal, SatUsoCfdi
from nucleo.utils import (
    RFCS_GENERICOS,
    errores_codigo_postal,
    exigir_codigos_postales,
    validate_rfc,
    validate_telefono,
)
from finanzas.services.facturama.acceso import empresa_usa_facturama
from nucleo.permisos import permisos_de_la_peticion

# Definir o cambiar el crédito del cliente es una capacidad aparte de editarlo (#462).
PERMISO_CREDITO_CLIENTE = "E-CRM-CLIENTES-CREDITO"
CAMPOS_CREDITO_CLIENTE = ("dias_credito", "limite_credito")


def verificar_rfc_cliente(rfc, empresa):
    """``(aplica, error)`` del RFC de un cliente de ``empresa``; ``rfc`` ya normalizado.

    Facturama rechaza los RFC mal formados: si la empresa sube sus clientes allá
    (``aplica``), se valida formato + dígito verificador para no guardar un cliente
    que nunca se podrá sincronizar. ``error`` es el mensaje con el que el guardado
    rechaza el campo ``rfc``, o ``None``. Única definición para
    ``ClienteSerializer.validate()`` y ``GET clientes/verificar-rfc/`` (EC-570,
    CL-04): verificar y guardar no pueden dar resultados distintos.
    """
    aplica = bool(rfc) and empresa_usa_facturama(empresa)
    if not aplica:
        return aplica, None
    rfc_valido, error_rfc = validate_rfc(rfc)
    return aplica, None if rfc_valido else error_rfc


def clientes_con_rfc_duplicado(empresa, rfc):
    """Clientes activos de ``empresa`` con ese RFC (``rfc`` ya normalizado), o ``None`` si
    la regla de duplicado no aplica (sin empresa, sin RFC o RFC genérico: público en general
    / extranjero lo comparten muchos, EC-570, CL-03). Toda la empresa, sin el alcance del
    vendedor. Única definición para ``ClienteSerializer.validate()`` e ``importar-csf``.
    """
    if not (empresa and rfc and rfc not in RFCS_GENERICOS):
        return None
    return Cliente.objects.filter(empresa=empresa, rfc__iexact=rfc, activo=True)


class ClienteSelectorSerializer(serializers.ModelSerializer):
    """Fila de ``clientes/selector/`` (EC-1141): lo que muestra un selector (nombre,
    razón social, RFC y clave para distinguirlos), sin contacto, domicilio ni crédito.
    ``activo`` en ``false`` es un cliente dado de baja (sale con ``?ids=`` o
    ``?activo=false|todos``)."""

    class Meta:
        model = Cliente
        fields = ["id", "nombre", "razon_social", "rfc", "clave", "activo"]
        read_only_fields = fields


class ClienteSerializer(serializers.ModelSerializer):
    razon_social = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    correo = serializers.EmailField(required=False, allow_blank=True, allow_null=True)
    telefono = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, max_length=Cliente._meta.get_field("telefono").max_length,
        validators=[validate_telefono],
    )
    giro_empresarial = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    sat_regimen_fiscal_codigo = serializers.CharField(write_only=True, required=False, allow_blank=True)
    sat_uso_cfdi_codigo = serializers.CharField(write_only=True, required=False, allow_blank=True)
    # #659: ``null`` si la empresa no usa Facturama; si la usa, ``true`` cuando el
    # cliente ya está en Facturama y completo. ``facturama_faltantes``: qué le falta.
    facturama_verificado = serializers.SerializerMethodField()
    facturama_faltantes = serializers.SerializerMethodField()

    def _usa_facturama(self, obj):
        # Una consulta por respuesta (el contexto lo comparte todo el listado), no por cliente.
        if "_empresa_facturama_id" not in self.context:
            from finanzas.services.facturama.acceso import codigo_empresa_facturama
            from nucleo.models import Empresa

            codigo = codigo_empresa_facturama()
            self.context["_empresa_facturama_id"] = (
                Empresa.objects.filter(codigo=codigo).values_list("pk", flat=True).first() if codigo else None
            )
        return obj.empresa_id is not None and obj.empresa_id == self.context["_empresa_facturama_id"]

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))  # #673
    def get_facturama_faltantes(self, obj):
        from terceros.facturama import faltantes

        return faltantes(obj) if self._usa_facturama(obj) else []

    @extend_schema_field(serializers.BooleanField(allow_null=True))
    def get_facturama_verificado(self, obj):
        from terceros.facturama import faltantes

        if not self._usa_facturama(obj):
            return None
        return bool(obj.facturama_id) and not faltantes(obj)

    class Meta:
        model = Cliente
        # Todos los campos menos ``created_at`` (EC-817): por ahora solo lo usa
        # ``clientes/kpis/``; exponerlo en listado/detalle es otro ticket.
        exclude = ["created_at"]
        read_only_fields = ["activo", "empresa", "vendedores", "facturama_id"]
        extra_kwargs = {"telefono_2": {"validators": [validate_telefono]}}

    def _validar_permiso_credito(self, attrs, request):
        """Sin el permiso de crédito solo se puede mandar el valor que ya tiene (o el de alta: 0).
        Con los permisos de la petición: la misma consulta con que la acción ya exigió su
        código (#1896), no otra (``tiene_permiso`` usa la misma regla)."""
        if getattr(request, "user", None) is None or PERMISO_CREDITO_CLIENTE in permisos_de_la_peticion(request):
            return
        errores = {}
        for campo in CAMPOS_CREDITO_CLIENTE:
            if campo not in attrs:
                continue
            actual = getattr(self.instance, campo) if self.instance is not None else Cliente._meta.get_field(campo).get_default()
            if attrs[campo] != actual:
                errores[campo] = "No tienes permiso para definir las condiciones de crédito."
        if errores:
            raise serializers.ValidationError(errores)

    def _validar_regimen_del_rfc(self, attrs, rfc_cliente, campo):
        """#1897: el régimen fiscal tiene que aplicar al tipo de persona del RFC (13
        caracteres: física; 12: moral), con ``SatRegimenFiscal.aplica_a_rfc``. Solo en el
        alta o cuando cambia el RFC o el régimen: un cliente que ya tenía la combinación
        (dato viejo) se sigue editando en lo demás. Sin consultas cuando nada de eso cambia."""
        actual = self.instance
        cambia_regimen = "sat_regimen_fiscal" in attrs and (
            actual is None or getattr(attrs["sat_regimen_fiscal"], "pk", None) != actual.sat_regimen_fiscal_id
        )
        cambia_rfc = "rfc" in attrs and (
            actual is None or (attrs["rfc"] or "").strip().upper() != (actual.rfc or "").strip().upper()
        )
        if actual is not None and not (cambia_regimen or cambia_rfc):
            return
        regimen = attrs["sat_regimen_fiscal"] if "sat_regimen_fiscal" in attrs else getattr(actual, "sat_regimen_fiscal", None)
        if regimen is None or regimen.aplica_a_rfc(rfc_cliente):
            return
        # No aplica: el RFC es del tipo que el régimen no tiene marcado.
        solo, rfc_de = ("personas morales", "física") if regimen.aplica_moral else ("personas físicas", "moral")
        raise serializers.ValidationError({campo: (
            f"El régimen fiscal {regimen.codigo} solo aplica a {solo}; "
            f"el RFC es de persona {rfc_de} ({len(rfc_cliente.strip())} caracteres)."
        )})

    def validate(self, attrs):
        rfc = (attrs.get("rfc") or "").strip().upper()
        if rfc:
            attrs["rfc"] = rfc
        request = self.context.get("request")
        self._validar_permiso_credito(attrs, request)
        empresa = getattr(getattr(request, "user", None), "empresa", None)
        if self.instance is None and empresa is None:  # sin empresa sería un cliente huérfano (#686)
            raise serializers.ValidationError({"empresa": "No tienes empresa activa para crear clientes."})
        sucursal = attrs.get("sucursal")
        empresa_cliente_id = self.instance.empresa_id if self.instance else empresa.pk
        if sucursal and sucursal.empresa_id != empresa_cliente_id:
            # De otra empresa responde igual que un id inexistente, sin delatar que existe (#685).
            raise serializers.ValidationError({"sucursal": self.fields["sucursal"].error_messages[
                "does_not_exist"].format(pk_value=sucursal.pk)})
        _, error_rfc = verificar_rfc_cliente(rfc, self.instance.empresa if self.instance else empresa)
        if error_rfc:
            raise serializers.ValidationError({"rfc": error_rfc})
        # Los RFC genéricos (público en general / extranjero) los comparten
        # muchos clientes: no cuentan como duplicado (EC-570, CL-03).
        qs = clientes_con_rfc_duplicado(empresa, rfc)
        if qs is not None:
            if self.instance:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError({"rfc": "Este cliente ya existe en tu empresa (RFC duplicado)."})
        # El RFC que se guarda: el que viene o, si no viene, el que ya tiene.
        rfc_cliente = attrs["rfc"] if "rfc" in attrs else getattr(self.instance, "rfc", None)
        datos_cp = attrs
        # #1906: una edición que cambia el RFC sin mandar el CP revisa el CP guardado contra
        # el RFC nuevo (p. ej. de extranjero a nacional con "SW1A 1AA"). Mismo "cambia" que
        # ``_validar_regimen_del_rfc``; sin cambio de RFC, un CP heredado no bloquea la edición.
        if (
            self.instance is not None and "codigo_postal" not in attrs and "rfc" in attrs
            and (attrs["rfc"] or "").strip().upper() != (self.instance.rfc or "").strip().upper()
        ):
            datos_cp = {"codigo_postal": self.instance.codigo_postal}
        errores_cp = errores_codigo_postal(datos_cp, ("codigo_postal",), rfc_cliente)
        if errores_cp:
            raise serializers.ValidationError(errores_cp)
        codigo_regimen = attrs.pop("sat_regimen_fiscal_codigo", None)
        campo_regimen = "sat_regimen_fiscal"
        if codigo_regimen and not attrs.get("sat_regimen_fiscal"):
            try:
                attrs["sat_regimen_fiscal"] = SatRegimenFiscal.objects.get(codigo=str(codigo_regimen).strip())
            except SatRegimenFiscal.DoesNotExist:
                raise serializers.ValidationError({"sat_regimen_fiscal_codigo": "Régimen fiscal no encontrado"})
            campo_regimen = "sat_regimen_fiscal_codigo"
        self._validar_regimen_del_rfc(attrs, rfc_cliente, campo_regimen)
        codigo_uso = attrs.pop("sat_uso_cfdi_codigo", None)
        if codigo_uso and not attrs.get("sat_uso_cfdi"):
            try:
                attrs["sat_uso_cfdi"] = SatUsoCfdi.objects.get(codigo=str(codigo_uso).strip())
            except SatUsoCfdi.DoesNotExist:
                raise serializers.ValidationError({"sat_uso_cfdi_codigo": "Uso CFDI no encontrado"})
        if "telefono" in attrs and not attrs["telefono"]:
            attrs["telefono"] = ""
        if "correo" in attrs and not attrs["correo"]:
            attrs["correo"] = ""
        if "giro_empresarial" in attrs and not attrs["giro_empresarial"]:
            attrs["giro_empresarial"] = ""
        if "razon_social" in attrs and not attrs["razon_social"]:
            attrs["razon_social"] = ""
        return attrs

class ProveedorSerializer(serializers.ModelSerializer):
    def validate_moneda(self, moneda):
        # Global (sin empresa) o privada de la empresa del proveedor.
        if moneda is None or moneda.empresa_id is None:
            return moneda
        if self.instance is not None:
            empresa_id = self.instance.empresa_id
        else:
            empresa_id = getattr(getattr(self.context.get("request"), "user", None), "empresa_id", None)
        if moneda.empresa_id != empresa_id:
            raise serializers.ValidationError("La moneda no está disponible para la empresa del proveedor.")
        return moneda

    CAMPOS_INTERNACIONAL = ("internacional_telas", "internacional_avios", "internacional_prendas")

    def validate(self, attrs):
        attrs = super().validate(attrs)
        # Solo si la petición toca estos campos: editar lo demás no los exige.
        if not {"es_internacional", "pais", *self.CAMPOS_INTERNACIONAL} & attrs.keys():
            return attrs
        valor = lambda campo: attrs.get(campo, getattr(self.instance, campo, None))
        surte = any(valor(campo) for campo in self.CAMPOS_INTERNACIONAL)
        if valor("es_internacional"):
            if not surte:
                raise serializers.ValidationError(
                    {"es_internacional": "Indica qué se le compra: telas, avíos o prendas."})
            if not valor("pais"):
                raise serializers.ValidationError({"pais": "Indica el país del proveedor internacional."})
        elif surte:
            raise serializers.ValidationError(
                {"es_internacional": "Telas, avíos y prendas internacionales solo aplican a un proveedor internacional."})
        return attrs

    class Meta:
        model = Proveedor
        fields = "__all__"
        # ``empresa`` la asigna el servidor (``ProveedorViewSet.perform_create``);
        # ``fecha_baja`` la llena el DELETE. Los acumulados no se escriben por API.
        read_only_fields = [
            "activo", "empresa", "fecha_baja", "codigo",
            "saldo_anterior", "saldo_actual", "saldo_acumulado",
            "plazo_real_dias", "fecha_ultima_compra", "fecha_ultimo_pago",
        ]

class DireccionClienteSerializer(serializers.ModelSerializer):
    def validate_cliente(self, cliente):
        # Solo un cliente de la empresa del usuario (superusuario incluido, EC-798),
        # activo o dado de baja. Uno de otra empresa responde igual que un pk
        # inexistente, sin delatar que existe.
        user = getattr(self.context.get("request"), "user", None)
        if cliente.empresa_id is None or cliente.empresa_id != getattr(user, "empresa_id", None):
            raise serializers.ValidationError(
                self.fields["cliente"].error_messages["does_not_exist"].format(pk_value=cliente.pk),
                code="does_not_exist",
            )
        # La dirección toma la empresa del cliente (``DireccionClienteViewSet``); al
        # editar sin cambiar de cliente se conserva la que ya tiene.
        cambia_cliente = self.instance is None or self.instance.cliente_id != cliente.pk
        if cliente.empresa_id is None and cambia_cliente:
            raise serializers.ValidationError("El cliente no tiene empresa asignada.")
        return cliente

    def validate(self, attrs):
        exigir_codigos_postales(attrs, ("codigo_postal",), getattr(self.instance, "cliente", None))
        return attrs

    class Meta:
        model = DireccionCliente
        fields = "__all__"
        # ``empresa`` la fija el servidor con la del cliente; antes la mandaba el cliente HTTP.
        read_only_fields = ["activo", "empresa"]
        # #1956: marcar otra predeterminada no es un error (``uq_direccion_default_por_cliente``):
        # la vista desmarca la anterior al guardar.
        validators = []
        extra_kwargs = {
            "telefono_envio": {"validators": [validate_telefono]},
            "celular_envio": {"validators": [validate_telefono]},
        }


class ClienteConUltimaCompraSerializer(ClienteSerializer):
    """``ClienteSerializer`` + ``fecha_ultima_compra`` (fecha local o ``None``).

    La fecha sale de la anotación ``fecha_ultima_compra`` (datetime) de
    ``ventas.scope.anotar_fecha_ultima_compra``: pedido más reciente activo de su
    empresa que es venta real (sin MUESTRA, PEDIDO DE ERROR, BORRADOR, POR
    AUTORIZAR ni CANCELADO); ``None`` si nunca ha comprado. Sólo para lecturas
    sobre un queryset anotado: listado/detalle de ``clientes`` (EC-853) y Mesa de
    Control. Alta y edición siguen con ``ClienteSerializer``.

    Una instancia sin la anotación es un error de programación, no un cliente sin
    compras: truena con ``ImproperlyConfigured`` en vez de responder ``null``.
    """

    fecha_ultima_compra = serializers.SerializerMethodField()

    @extend_schema_field(serializers.DateField(allow_null=True))
    def get_fecha_ultima_compra(self, obj):
        try:
            ultimo = obj.fecha_ultima_compra
        except AttributeError:
            raise ImproperlyConfigured(
                "ClienteConUltimaCompraSerializer necesita un queryset anotado con "
                "ventas.scope.anotar_fecha_ultima_compra."
            ) from None
        return timezone.localtime(ultimo).date().isoformat() if ultimo else None

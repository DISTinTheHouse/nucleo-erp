from rest_framework import serializers
from ..models import (
    Empresa, Moneda, Sucursal, Departamento, 
    SatRegimenFiscal, SatUsoCfdi, SatMetodoPago, SatFormaPago, 
    SatClaveProdServ, SatClaveUnidad,
    SerieFolio,
    Impuesto, UnidadMedida
)
from ..utils import validate_rfc


class CambiarEmpresaSerializer(serializers.Serializer):
    """Cuerpo de ``POST /api/v1/nucleo/cambiar-empresa/`` (EC-843).

    Solo lee el id. Si es la empresa actual (no-op) o una empresa activa lo
    decide la vista, una sola vez, sobre la fila del usuario ya bloqueada. Un
    cuerpo inválido (sin ``empresa``, ``null``, texto, booleano) no es un error
    de este serializer: la vista lo trata como cualquier empresa no válida, con
    el mismo 400.
    """

    MENSAJE = "Empresa no válida."

    empresa = serializers.IntegerField(required=False, allow_null=True)

class SatRegimenFiscalSerializer(serializers.ModelSerializer):
    class Meta:
        model = SatRegimenFiscal
        fields = ['id_sat_regimen_fiscal', 'codigo', 'descripcion', 'aplica_fisica', 'aplica_moral']

class SatUsoCfdiSerializer(serializers.ModelSerializer):
    class Meta:
        model = SatUsoCfdi
        fields = ['id_sat_uso_cfdi', 'codigo', 'descripcion', 'aplica_fisica', 'aplica_moral']

class SatMetodoPagoSerializer(serializers.ModelSerializer):
    class Meta:
        model = SatMetodoPago
        fields = ['id_sat_metodo_pago', 'codigo', 'descripcion']

class SatFormaPagoSerializer(serializers.ModelSerializer):
    class Meta:
        model = SatFormaPago
        fields = ['id_sat_forma_pago', 'codigo', 'descripcion', 'bancarizado']

class SatClaveProdServSerializer(serializers.ModelSerializer):
    class Meta:
        model = SatClaveProdServ
        fields = ['id_sat_prodserv', 'codigo', 'descripcion', 'activo']

class SatClaveUnidadSerializer(serializers.ModelSerializer):
    class Meta:
        model = SatClaveUnidad
        fields = ['id_sat_unidad', 'codigo', 'descripcion', 'activo']

class UnidadMedidaSerializer(serializers.ModelSerializer):
    class Meta:
        model = UnidadMedida
        fields = ['id', 'clave', 'nombre', 'activo']

class ImpuestoSerializer(serializers.ModelSerializer):
    class Meta:
        model = Impuesto
        fields = ['id', 'codigo', 'nombre', 'tasa', 'tipo', 'activo']

class MonedaSerializer(serializers.ModelSerializer):
    class Meta:
        model = Moneda
        fields = ['id', 'empresa', 'codigo_iso', 'nombre', 'simbolo', 'decimales', 'activo']
        read_only_fields = ['id', 'empresa'] # Empresa se asigna en el viewset

    def validate(self, data):
        request = self.context.get('request')
        if not request or not request.user:
            return data
            
        codigo_iso = data.get('codigo_iso')
        if not codigo_iso:
            return data # Dejar que la validación estándar de required lo maneje
            
        user = request.user
        empresa = user.empresa
        
        # Validar unicidad (Global o Local)
        # 1. Si existe como global
        if Moneda.objects.filter(codigo_iso=codigo_iso, empresa__isnull=True).exists():
             # Si el usuario NO es superuser, no puede crear una que ya existe globalmente (se usa la global)
             if not user.is_superuser:
                 raise serializers.ValidationError(f"La moneda {codigo_iso} ya existe en el catálogo global.")
             
             # Superusuario: las altas son privadas de su empresa activa (#1059),
             # así que tampoco puede duplicar una global.
             if not (self.instance and self.instance.codigo_iso == codigo_iso):
                 raise serializers.ValidationError(f"La moneda {codigo_iso} ya existe en el catálogo global.")

        # 2. Si existe localmente para esta empresa
        if empresa:
             qs = Moneda.objects.filter(codigo_iso=codigo_iso, empresa=empresa)
             if self.instance:
                 qs = qs.exclude(pk=self.instance.pk)
             if qs.exists():
                 raise serializers.ValidationError(f"Ya tienes configurada la moneda {codigo_iso} en tu empresa.")
                 
        return data

class UserEmpresaSerializer(serializers.Serializer):
    """Forma de cada elemento de ``mis-empresas`` (solo documentación OpenAPI)."""
    id = serializers.IntegerField()
    codigo = serializers.CharField()
    razon_social = serializers.CharField()
    nombre_comercial = serializers.CharField(allow_null=True)
    rfc = serializers.CharField(allow_null=True)
    logo = serializers.CharField(allow_null=True)


class SucursalSerializer(serializers.ModelSerializer):
    class Meta:
        model = Sucursal
        fields = '__all__'
        read_only_fields = ['empresa']  # la fija el servidor (#1059)

class DepartamentoSerializer(serializers.ModelSerializer):
    class Meta:
        model = Departamento
        fields = '__all__'

class EmpresaSerializer(serializers.ModelSerializer):
    # Permitir buscar/asignar moneda por su código ISO (ej: 'MXN') en lugar de ID
    moneda_base = serializers.SlugRelatedField(
        slug_field='codigo_iso',
        queryset=Moneda.objects.all(),
        required=False
    )

    class Meta:
        model = Empresa
        fields = [
            'id_empresa', 'codigo', 'razon_social', 'nombre_comercial', 
            'rfc', 'email_contacto', 'telefono', 'sitio_web', 
            'moneda_base', 'timezone', 'idioma', 'activo', 'logo_url'
        ]
        read_only_fields = ['id_empresa', 'created_at', 'updated_at', 'deleted_at']

    def validate_rfc(self, value):
        if not value:
            return value
        is_valid, error_msg = validate_rfc(value)
        if not is_valid:
            raise serializers.ValidationError(error_msg)
        return value.upper()

class SerieFolioSerializer(serializers.ModelSerializer):
    class Meta:
        model = SerieFolio
        fields = '__all__'
        read_only_fields = ['id_serie_folio', 'empresa', 'folio_actual', 'ultimo_anio', 'created_at', 'updated_at']

    def validate(self, attrs):
        # Validar que la sucursal pertenezca a la empresa
        # Nota: 'empresa' no viene en attrs porque es read_only, se obtiene del usuario en perform_create
        # Pero para validación aquí, necesitamos saber la empresa del contexto o de la instancia.
        
        request = self.context.get('request')
        user = request.user if request else None
        
        empresa = None
        if self.instance:
            empresa = self.instance.empresa
        elif user and user.empresa:
            empresa = user.empresa
            
        # Si es superuser y no hay instancia, podría faltar empresa si no se pasa... 
        # pero como es read_only, el superuser tampoco podría pasarla por el body directamente si usamos el mismo serializer.
        # Asumimos flujo estándar de usuario normal por ahora.

        sucursal = attrs.get('sucursal')
        
        # Si es update, obtener valores de la instancia si no vienen en attrs
        if self.instance:
            sucursal = sucursal or self.instance.sucursal

        if empresa and sucursal and sucursal.empresa != empresa:
             raise serializers.ValidationError({'sucursal': 'La sucursal no pertenece a la empresa seleccionada.'})

        # #1957: dos sucursales con la misma serie generan los mismos folios. Solo se rechaza
        # el choque que causa este cambio: las que ya chocaban se siguen pudiendo editar.
        if empresa and sucursal:
            antes = {s.pk for s in self.instance.con_los_mismos_folios()} if self.instance else set()
            valores = {
                c: getattr(self.instance, c) for c in (
                    "tipo_documento", "serie", "prefijo", "sufijo", "separador", "relleno_ceros", "incluir_anio",
                    "folio_inicial", "folio_final", "activo",
                )
            } if self.instance else {}
            propuesta = SerieFolio(**{
                **valores, **{c: v for c, v in attrs.items() if c != "sucursal"},
                "pk": self.instance.pk if self.instance else None, "empresa": empresa, "sucursal": sucursal,
            })
            choca = next((s for s in propuesta.con_los_mismos_folios() if s.pk not in antes), None)
            if choca:
                raise serializers.ValidationError({"serie": [
                    f"La sucursal {choca.sucursal.nombre} ya usa esta serie para {choca.tipo_documento} y las dos "
                    "generarían los mismos folios. Usa otra serie o un prefijo distinto."
                ]})

        return attrs


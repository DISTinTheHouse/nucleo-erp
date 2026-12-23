from django.db.models import F
from rest_framework import serializers
from catalogo.models import TipoProducto, CategoriaProducto, Color, Talla, Producto, ProductoVariante, CategoriaProductoProceso
from catalogo.compatibilidad import normalizar_ubicacion
from catalogo.validaciones import mensaje_sku_repetido, mensaje_variante_existente, talla_permitida_para_producto
from finanzas.api.serializers import EmpresaResueltaEnServidorMixin

# Mismo 400 para el chequeo del serializer y para la carrera que llega al
# ``UniqueConstraint`` (``IntegrityError``) en la matriz prenda/proceso (EC-575).
REGLA_DUPLICADA = "Ya existe una regla activa para esa categoría, proceso y ubicación."


class EmpresaValidadaEnCreateMixin:
    """``empresa`` no se reasigna por update y en create debe ser la del usuario.

    Para los ViewSets SIN ``perform_create`` que inyecte la empresa (categoría y
    variante): el cliente la sigue mandando en el POST, así que no puede volverse
    de sólo lectura en create sin romper el alta (FK NOT NULL -> IntegrityError).

    - **Update (PUT/PATCH): de sólo lectura para TODOS**, superusuario incluido,
      igual que ``EmpresaResueltaEnServidorMixin``.
    - **Create: se valida** contra ``user.empresa``; el superusuario puede mandar
      cualquiera.

    ``empresa`` sigue apareciendo en la RESPUESTA: es un cambio de escritura, no
    de shape.
    """

    def get_extra_kwargs(self):
        extra_kwargs = super().get_extra_kwargs()
        if self.instance is not None:
            kwargs = dict(extra_kwargs.get("empresa", {}))
            kwargs["read_only"] = True
            # ``read_only`` y ``required`` son incompatibles en DRF.
            kwargs.pop("required", None)
            extra_kwargs["empresa"] = kwargs
        return extra_kwargs

    def validate_empresa(self, empresa):
        user = getattr(self.context.get("request"), "user", None)
        if getattr(user, "is_superuser", False):
            return empresa
        empresa_usuario = getattr(user, "empresa", None)
        if empresa_usuario is None or empresa.pk != empresa_usuario.pk:
            raise serializers.ValidationError("La empresa no corresponde a la empresa del usuario.")
        return empresa


class TipoProductoSerializer(serializers.ModelSerializer):
    class Meta:
        model = TipoProducto
        fields = '__all__'
        # Sin nombre el selector del frontend sale en blanco (#909).
        extra_kwargs = {'nombre': {'required': True, 'allow_blank': False}}

    def get_extra_kwargs(self):
        # El alta nace activa (#908): un tipo inactivo desde el POST no se
        # listaría. Reactivar o dar de baja es por update o ``DELETE`` (#907).
        extra_kwargs = super().get_extra_kwargs()
        if self.instance is None:
            extra_kwargs['activo'] = {'read_only': True}
        return extra_kwargs

class CategoriaProductoSerializer(EmpresaValidadaEnCreateMixin, serializers.ModelSerializer):
    class Meta:
        model = CategoriaProducto
        exclude = ['activo', 'created_at', 'updated_at']

class ClaveProscaiUnicaMixin:
    """``cod_proscai`` de color y talla (EC-1057): sin espacios, en mayúsculas, vacío =
    ``null`` (sin clave) y única entre las filas del modelo, con 400 en vez del
    ``IntegrityError`` de ``uq_color_cod_proscai``/``uq_talla_cod_proscai``."""

    def validate_cod_proscai(self, value):
        clave = (value or "").strip().upper() or None
        if clave is None:
            return None
        otras = self.Meta.model.objects.filter(cod_proscai=clave)
        if self.instance is not None:
            otras = otras.exclude(pk=self.instance.pk)
        duena = otras.values_list("nombre", flat=True).first()
        if duena is not None:
            raise serializers.ValidationError(f"La clave Proscai '{clave}' ya la tiene '{duena}'.")
        return clave


class ColorSerializer(ClaveProscaiUnicaMixin, serializers.ModelSerializer):
    # Declarado: el automático pondría su propio ``UniqueValidator`` sobre el valor sin normalizar.
    cod_proscai = serializers.CharField(
        min_length=3, max_length=3, required=False, allow_null=True, allow_blank=True,
    )

    class Meta:
        model = Color
        exclude = ['activo']

class TallaSerializer(ClaveProscaiUnicaMixin, serializers.ModelSerializer):
    cod_proscai = serializers.CharField(max_length=10, required=False, allow_null=True, allow_blank=True)

    class Meta:
        model = Talla
        exclude = ['activo']

# Anotaciones de ``producto/`` (los nombres son los campos de sólo lectura de los
# serializers de producto). Las aplica ``ProductoViewSet``: listado, detalle y la
# relectura tras alta, edición y onboarding (EC-905), y ``selector/`` sólo las de
# unidad. Un LEFT JOIN por FK, sin instanciar la unidad ni la categoría por fila.
ANOTACIONES_UNIDAD = {
    "unidad_nombre": F("unidad_medida__nombre"),
    "unidad_abreviatura": F("unidad_medida__clave"),
}
ANOTACIONES_PRODUCTO = {
    **ANOTACIONES_UNIDAD,
    "categoria_producto_nombre": F("categoria_producto__nombre"),
    "categoria_producto_linea": F("categoria_producto__linea"),
}


class ProductoSerializer(EmpresaResueltaEnServidorMixin, serializers.ModelSerializer):
    # Unidad de inventario (``unidad_medida``) legible; el BOM la toma de aquí.
    unidad_id = serializers.IntegerField(source='unidad_medida_id', read_only=True, allow_null=True)
    unidad_nombre = serializers.CharField(read_only=True, allow_null=True, default=None)
    unidad_abreviatura = serializers.CharField(read_only=True, allow_null=True, default=None)
    # Nombre y línea de la categoría aunque esté inactiva (EC-905): el catálogo de
    # categorías sólo trae activas y la tabla mostraba "—". ``null`` sin categoría;
    # la línea vacía (``""``) tal cual la guarda el modelo, la misma que ``?linea=``
    # trata como ``SIN_LINEA``. Salen de ``ANOTACIONES_PRODUCTO``.
    categoria_producto_nombre = serializers.CharField(read_only=True, allow_null=True, default=None)
    categoria_producto_linea = serializers.ChoiceField(
        choices=CategoriaProducto.Linea.choices, read_only=True, allow_blank=True, allow_null=True,
        default=None,
    )

    # ``perform_create`` de ``ProductoViewSet`` ya inyecta ``user.empresa``, que es
    # justo el contrato de ``EmpresaResueltaEnServidorMixin``: sólo lectura en update
    # para todos; en create sólo la manda el superusuario.
    class Meta:
        model = Producto
        fields = '__all__'
        extra_kwargs = {
            'empresa': {'required': False},
        }

    def validate_cod_proscai(self, value):
        # Sin espacios y en mayúsculas, como color y talla (``ClaveProscaiUnicaMixin``)
        # y como lo usa el SKU oficial de ``producto-variante/onboarding/`` (#1699).
        return (value or "").strip().upper()

    def _empresa_id_resuelta(self, attrs):
        # Misma resolución que el ViewSet: en update ``empresa`` es de sólo
        # lectura (sale de la instancia); en create ``perform_create`` inyecta
        # ``user.empresa`` a todos, superusuario incluido (EC-798), y ahí se compara.
        if self.instance is not None:
            return self.instance.empresa_id
        user = getattr(self.context.get("request"), "user", None)
        return getattr(getattr(user, "empresa", None), "pk", None)

    def validate(self, attrs):
        # Aislamiento multi-tenant: la categoria debe ser de la empresa del
        # producto, para TODOS (superusuario incluido). Sólo cuando llega: en update
        # ``empresa`` es de sólo lectura, así que sin ``categoria_producto`` el par no
        # cambia y leer la categoría guardada era una consulta de más (EC-905).
        categoria = attrs.get('categoria_producto')
        if categoria is not None and categoria.empresa_id != self._empresa_id_resuelta(attrs):
            raise serializers.ValidationError(
                {"categoria_producto": "La categoria no pertenece a la empresa del producto."}
            )
        return attrs

class CodigoRecortadoField(serializers.CharField):
    """Cadena sin espacios alrededor y en mayúsculas, como la usa el SKU oficial del
    onboarding de variante (#1699); vacía (``""``) si no hay valor."""

    def to_representation(self, value):
        return (value or "").strip().upper()


class ProductoSelectorSerializer(serializers.ModelSerializer):
    """Fila de ``producto/selector/`` (EC-886): lo que leen los selectores. ``tipo`` y
    ``categoria_producto`` son ids, como en ``ProductoSerializer``; ``unidad_*`` con
    la misma forma (``ANOTACIONES_UNIDAD``). ``cod_proscai`` (EC-1055) recortado:
    ``""`` sin código o sólo espacios (lo mismo que ``con_cod_proscai``), nunca
    ``null``; el catálogo oficial no trae ``codigo`` y sin él los homónimos no se
    distinguen."""
    cod_proscai = CodigoRecortadoField(read_only=True)
    unidad_id = serializers.IntegerField(source='unidad_medida_id', read_only=True, allow_null=True)
    unidad_nombre = serializers.CharField(read_only=True, allow_null=True, default=None)
    unidad_abreviatura = serializers.CharField(read_only=True, allow_null=True, default=None)

    class Meta:
        model = Producto
        fields = [
            'id', 'nombre', 'codigo', 'cod_proscai', 'descripcion', 'activo', 'unidad_id',
            'unidad_nombre', 'unidad_abreviatura', 'tipo', 'categoria_producto',
        ]
        read_only_fields = fields


class ProductoOnboardingSerializer(serializers.ModelSerializer):
    """Alta simplificada de Producto para producción: nombre + tipo + categoria + precio, sin descripcion."""
    tipo = serializers.PrimaryKeyRelatedField(
        queryset=TipoProducto.objects.filter(activo=True), required=False, allow_null=True,
    )
    categoria_producto = serializers.PrimaryKeyRelatedField(queryset=CategoriaProducto.objects.all())
    precio_base = serializers.DecimalField(max_digits=10, decimal_places=2)

    class Meta:
        model = Producto
        fields = ['id', 'nombre', 'tipo', 'categoria_producto', 'precio_base']

class ProductoVarianteOnboardingSerializer(serializers.ModelSerializer):
    """Alta simplificada de ProductoVariante: producto + color + talla + precio, el SKU se calcula en el server.
    talla es opcional: materia prima (tipo != Producto Terminado) no la exige, ver onboarding() en views.py.
    Solo productos activos (#1690): uno dado de baja es 400, igual que uno inexistente."""
    producto = serializers.PrimaryKeyRelatedField(queryset=Producto.objects.filter(activo=True))
    color = serializers.PrimaryKeyRelatedField(queryset=Color.objects.all())
    talla = serializers.PrimaryKeyRelatedField(queryset=Talla.objects.all(), required=False, allow_null=True)
    precio_base = serializers.DecimalField(max_digits=10, decimal_places=2)

    class Meta:
        model = ProductoVariante
        fields = ['id', 'producto', 'color', 'talla', 'precio_base', 'sku']
        read_only_fields = ['sku']

class ProductoVarianteSerializer(EmpresaValidadaEnCreateMixin, serializers.ModelSerializer):
    producto_nombre = serializers.CharField(source='producto.nombre', read_only=True)
    color_nombre = serializers.CharField(source='color.nombre', read_only=True)
    talla_nombre = serializers.CharField(source='talla.nombre', read_only=True, allow_null=True, default=None)
    # Alias de compatibilidad: es el del PRODUCTO, como lo lee el front desde EC-1054;
    # no se reutiliza para el de la variante (#1683).
    cod_proscai = serializers.CharField(source='producto.cod_proscai', read_only=True)
    # #1683: el mismo del producto, con su nombre, y el propio de la variante (en el
    # catálogo oficial, igual al SKU; lo guarda ``onboarding/``).
    producto_cod_proscai = serializers.CharField(source='producto.cod_proscai', read_only=True)
    variante_cod_proscai = serializers.CharField(source='cod_proscai', read_only=True)
    # SKU de producción (``MP...``) de una muestra dada de alta en catálogo;
    # lo anota ``ProductoVarianteViewSet.get_queryset``.
    sku_produccion = serializers.CharField(read_only=True, default=None)

    class Meta:
        model = ProductoVariante
        fields = '__all__'
        # #1949: ``uq_variante_empresa_sku`` la revisa ``validate`` y responde en ``sku``. El
        # validador de DRF sólo aplicaba al alta (en update ``empresa`` es de sólo lectura) y
        # respondía en ``non_field_errors``.
        validators = []

    def validate(self, attrs):
        producto = attrs.get('producto') or getattr(self.instance, 'producto', None)
        # Aislamiento multi-tenant: el producto debe ser de la empresa de la
        # variante, para TODOS (superusuario incluido). En update ``empresa`` es
        # de sólo lectura, así que se resuelve de la instancia.
        empresa_id = attrs['empresa'].pk if 'empresa' in attrs else getattr(self.instance, 'empresa_id', None)
        if producto is not None and producto.empresa_id != empresa_id:
            raise serializers.ValidationError(
                {"producto": "El producto no pertenece a la empresa de la variante."}
            )
        talla = attrs['talla'] if 'talla' in attrs else getattr(self.instance, 'talla', None)
        if producto and talla is not None and not talla_permitida_para_producto(producto, talla):
            raise serializers.ValidationError(
                {"talla": "Esta talla no esta permitida para la categoria de este producto."}
            )
        # Una variante por producto, color y talla (EC-1057), como el onboarding. En
        # update sólo si cambia alguno de los tres: editar el precio no la revisa.
        if self.instance is None or any(c in attrs for c in ('producto', 'color', 'talla')):
            color = attrs['color'] if 'color' in attrs else getattr(self.instance, 'color', None)
            mensaje = mensaje_variante_existente(
                producto, color, talla, excluir_pk=getattr(self.instance, 'pk', None),
            )
            if mensaje:
                raise serializers.ValidationError({"sku": mensaje})
        # #1949: SKU único por empresa. En update sólo si cambia: editar el precio no lo revisa.
        sku = attrs.get('sku')
        if sku is not None and (self.instance is None or sku != self.instance.sku):
            repetidas = ProductoVariante.objects.filter(empresa_id=empresa_id, sku=sku)
            if self.instance is not None:
                repetidas = repetidas.exclude(pk=self.instance.pk)
            if repetidas.exists():
                raise serializers.ValidationError({"sku": mensaje_sku_repetido(sku)})
        return attrs


class ProductoVarianteSelectorSerializer(serializers.ModelSerializer):
    """Fila de ``producto-variante/selector/`` (EC-886): lo que leen los selectores.

    ``cod_proscai`` es el del producto, igual que en ``ProductoVarianteSerializer``
    (alias de compatibilidad); ``producto_cod_proscai``, el mismo valor con su nombre
    (la vista lo anota), y ``variante_cod_proscai``, el propio de la variante
    (#1683). ``sku_produccion`` y ``tiene_bom`` también los anota la vista;
    ``tiene_bom`` sólo existe aquí, no en el listado ni en el detalle de OP."""
    cod_proscai = serializers.CharField(source='producto_cod_proscai', read_only=True)
    producto_cod_proscai = serializers.CharField(read_only=True)
    variante_cod_proscai = serializers.CharField(source='cod_proscai', read_only=True)
    sku_produccion = serializers.CharField(read_only=True, default=None)
    tiene_bom = serializers.BooleanField(read_only=True)

    class Meta:
        model = ProductoVariante
        fields = [
            'id', 'sku', 'nombre', 'cod_proscai', 'producto_cod_proscai', 'variante_cod_proscai',
            'sku_produccion', 'tiene_bom', 'activo',
        ]
        read_only_fields = fields


class CategoriaProductoProcesoSerializer(EmpresaValidadaEnCreateMixin, serializers.ModelSerializer):
    class Meta:
        model = CategoriaProductoProceso
        exclude = ['activo', 'created_at', 'updated_at']

    def validate(self, attrs):
        categoria = attrs.get('categoria_producto') or getattr(self.instance, 'categoria_producto', None)
        empresa = attrs.get('empresa') or getattr(self.instance, 'empresa', None)
        if categoria and empresa and categoria.empresa_id != empresa.pk:
            raise serializers.ValidationError({'categoria_producto': 'La categoría no es de la empresa.'})
        # Valor efectivo: un PATCH que no manda ``ubicacion`` conserva la guardada.
        ubicacion = attrs['ubicacion'] if 'ubicacion' in attrs else getattr(self.instance, 'ubicacion', '')
        attrs['ubicacion'] = normalizar_ubicacion(ubicacion)
        proceso = attrs.get('proceso') or getattr(self.instance, 'proceso', None)
        duplicada = CategoriaProductoProceso.objects.filter(
            activo=True, empresa=empresa, categoria_producto=categoria, proceso=proceso,
            ubicacion__iexact=attrs['ubicacion'],
        )
        if self.instance is not None:
            duplicada = duplicada.exclude(pk=self.instance.pk)
        if duplicada.exists():
            raise serializers.ValidationError(REGLA_DUPLICADA)
        return attrs

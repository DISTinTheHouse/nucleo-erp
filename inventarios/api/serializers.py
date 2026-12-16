from rest_framework import serializers
from inventarios.api.existencias_por_almacen import piezas_de
from inventarios.models import Almacen, Ubicacion, Existencia, MovimientoInventario, MovimientoInventarioDetalle, AjusteInventario
from nucleo.models import Sucursal


def ve_todas_las_sucursales(user):
    """Superusuario y admin de empresa ven y escriben almacenes y ubicaciones de
    todas las sucursales de su empresa activa, como en Movimientos y WMS (#1706)."""
    return getattr(user, "is_superuser", False) or getattr(user, "is_admin_empresa", False)


def sucursal_en_alcance(user, sucursal_id):
    """Escritura con la regla de la lectura: superusuario y admin de empresa, todas;
    el resto, ``sucursales_permitidas()`` (M2M + ``sucursal_default``, #1702). La
    empresa activa la revisa cada llamador."""
    return ve_todas_las_sucursales(user) or sucursal_id in user.sucursales_permitidas()


class AlmacenSerializer(serializers.ModelSerializer):
    class Meta:
        model = Almacen
        fields = [
            'id_almacen', 'empresa', 'sucursal', 'codigo', 'nombre', 'estatus',
            'tipo_almacen', 'permite_entrada', 'permite_salida', 'permite_transferencia',
            'requiere_ubicacion', 'created_at', 'updated_at'
        ]
        # El tipo y los flags se capturan en el alta y la edición (#1859): fuera de
        # ``fields`` DRF los descartaba sin error. El WMS identifica EMBARQUE por nombre
        # y como destino lo exige ``ACTIVO`` y con ``permite_entrada`` (#1842).
        read_only_fields = ['id_almacen', 'created_at', 'updated_at', 'empresa']

    def validate(self, attrs):
        request = self.context.get('request')
        user = getattr(request, 'user', None)
        sucursal = attrs.get('sucursal') or getattr(self.instance, 'sucursal', None)

        if sucursal and not isinstance(sucursal, Sucursal):
            raise serializers.ValidationError({'sucursal': 'Sucursal inválida'})

        # Enforce empresa derivada de sucursal si existe
        if sucursal:
            attrs['empresa'] = sucursal.empresa

        # Alcance antes de guardar, superusuario incluido: solo su empresa activa (EC-816).
        # Antes el superusuario se revisaba en ``perform_create`` después de guardar, así
        # que el 403 dejaba el almacén creado en la otra empresa, y su PATCH lo movía.
        if user and sucursal:
            # Usuario debe tener acceso a la sucursal (superusuario y admin: todas)
            if not sucursal_en_alcance(user, sucursal.pk):
                raise serializers.ValidationError({'sucursal': 'No tiene acceso a esta sucursal'})
            # Usuario debe tener acceso a la empresa
            if sucursal.empresa_id != user.empresa_id:  # sin empresa activa no se escribe (EC-816)
                raise serializers.ValidationError({'empresa': 'No tiene acceso a esta empresa'})

        return attrs

    def create(self, validated_data):
        # empresa viene derivada de sucursal en validate()
        return super().create(validated_data)

    def update(self, instance, validated_data):
        # empresa se mantiene consistente con sucursal si cambia
        if 'sucursal' in validated_data and validated_data['sucursal']:
            validated_data['empresa'] = validated_data['sucursal'].empresa
        return super().update(instance, validated_data)

class UbicacionSerializer(serializers.ModelSerializer):
    nombre_completo = serializers.CharField(source='__str__', read_only=True)
    # Nombre del almacén para la tabla (EC-1038); el front lo armaba con el catálogo.
    almacen_nombre = serializers.CharField(source='almacen.nombre', read_only=True, default=None, allow_null=True)
    empresa = serializers.IntegerField(source='almacen.empresa_id', read_only=True)
    sucursal = serializers.IntegerField(source='almacen.sucursal_id', read_only=True)
    
    class Meta:
        model = Ubicacion
        fields = [
            'id_ubicacion', 'empresa', 'sucursal', 'almacen', 'tipo_ubicacion', 'estatus',
            'pasillo', 'rack', 'nivel', 'posicion',
            'orden_recorrido', 'bloqueada_entrada', 'bloqueada_salida',
            'permite_mezcla_productos', 'permite_mezcla_lotes',
            'almacen_nombre', 'nombre_completo',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id_ubicacion', 'created_at', 'updated_at', 'nombre_completo', 'almacen_nombre', 'empresa', 'sucursal']

    def validate(self, attrs):
        request = self.context.get('request')
        user = getattr(request, 'user', None)
        almacen = attrs.get('almacen') or getattr(self.instance, 'almacen', None)

        if not almacen:
            raise serializers.ValidationError({'almacen': 'Almacén es requerido'})

        # Alcance del usuario si no es superuser
        if user and not user.is_superuser:
            # Usuario debe tener acceso a la sucursal del almacén
            if almacen.sucursal_id and not sucursal_en_alcance(user, almacen.sucursal_id):
                raise serializers.ValidationError({'almacen': 'No tiene acceso al almacén (sucursal no permitida)'})
            # Usuario debe tener acceso a la empresa del almacén
            if almacen.empresa_id != user.empresa_id:  # sin empresa activa no se escribe (EC-816)
                raise serializers.ValidationError({'almacen': 'No tiene acceso al almacén (empresa no permitida)'})

        return attrs

    def create(self, validated_data):
        return super().create(validated_data)

    def update(self, instance, validated_data):
        return super().update(instance, validated_data)

class ExistenciaSerializer(serializers.ModelSerializer):
    producto_info = serializers.SerializerMethodField(read_only=True)
    almacen_info = serializers.SerializerMethodField(read_only=True)
    ubicacion_info = serializers.SerializerMethodField(read_only=True)
    lote_info = serializers.SerializerMethodField(read_only=True)
    serie_info = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = Existencia
        fields = '__all__'

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # #1820: ``stock`` son las piezas de ``cantidad``, la regla de ``por-almacen/``
        # (``existencias_por_almacen.PIEZAS``), no el espejo, que las TR, despachos y
        # reintegros dejaron desfasado en filas viejas. La columna se escribe igual que antes.
        data['stock'] = piezas_de(instance.cantidad)
        return data

    def validate(self, attrs):
        # Aislamiento multi-tenant: la existencia hereda la empresa de su
        # almacén, y producto/variante/ubicación deben ser de esa misma empresa,
        # para TODOS (superusuario incluido). En un update parcial, lo que no
        # venga en el body se resuelve de la instancia.
        def resuelto(campo):
            return attrs[campo] if campo in attrs else getattr(self.instance, campo, None)

        empresa_id = getattr(resuelto('almacen'), 'empresa_id', None)
        errores = {}
        producto = resuelto('producto')
        if producto is not None and producto.empresa_id != empresa_id:
            errores['producto'] = 'El producto no pertenece a la empresa del almacén.'
        variante = resuelto('producto_variante')
        if variante is not None and variante.empresa_id != empresa_id:
            errores['producto_variante'] = 'La variante no pertenece a la empresa del almacén.'
        muestra = resuelto('variante_produccion')
        if muestra is not None and muestra.empresa_id != empresa_id:
            errores['variante_produccion'] = 'El SKU de muestra no pertenece a la empresa del almacén.'
        ubicacion = resuelto('ubicacion')
        if ubicacion is not None and getattr(ubicacion.almacen, 'empresa_id', None) != empresa_id:
            errores['ubicacion'] = 'La ubicación no pertenece a la empresa del almacén.'
        if errores:
            raise serializers.ValidationError(errores)
        return attrs

    def get_producto_info(self, obj):
        variante = getattr(obj, "producto_variante", None)
        producto = getattr(obj, "producto", None) or (getattr(variante, "producto", None) if variante else None)
        if not producto:
            muestra = getattr(obj, "variante_produccion", None)
            if not muestra:
                return None
            # SKU de muestra: sin producto de catálogo.
            return {
                'id': None, 'nombre': muestra.nombre, 'descripcion': None, 'tipo': None, 'tipo_id': None,
                'categoria_producto': None, 'unidad_medida': None, 'sku': muestra.sku,
                'color_id': muestra.color_id, 'color': getattr(muestra.color, 'nombre', None),
                'talla_id': muestra.talla_id, 'talla': getattr(muestra.talla, 'nombre', None),
                'es_muestra': True,
            }
        tipo_producto = getattr(producto, 'tipo', None)
        return {
            'id': producto.pk,
            'nombre': getattr(producto, 'nombre', None),
            'descripcion': getattr(producto, 'descripcion', None),
            'tipo': getattr(tipo_producto, 'codigo', None),
            'tipo_id': getattr(producto, 'tipo_id', None),
            'categoria_producto': getattr(producto, 'categoria_producto_id', None),
            'unidad_medida': getattr(producto, 'unidad_medida_id', None),
            'sku': getattr(variante, 'sku', None) if variante else None,
            'color_id': getattr(variante, 'color_id', None) if variante else None,
            'color': getattr(getattr(variante, 'color', None), 'nombre', None) if variante else None,
            'talla_id': getattr(variante, 'talla_id', None) if variante else None,
            'talla': getattr(getattr(variante, 'talla', None), 'nombre', None) if variante else None,
        }

    def get_almacen_info(self, obj):
        almacen = getattr(obj, 'almacen', None)
        if not almacen:
            return None
        return {
            'id_almacen': getattr(almacen, 'id_almacen', None),
            'codigo': getattr(almacen, 'codigo', None),
            'nombre': getattr(almacen, 'nombre', None),
            'empresa': getattr(almacen, 'empresa_id', None),
            'sucursal': getattr(almacen, 'sucursal_id', None),
            'estatus': getattr(almacen, 'estatus', None),
            'tipo_almacen': getattr(almacen, 'tipo_almacen', None),
        }

    def get_ubicacion_info(self, obj):
        ubicacion = getattr(obj, 'ubicacion', None)
        if not ubicacion:
            return None
        return {
            'id_ubicacion': getattr(ubicacion, 'id_ubicacion', None),
            'almacen': getattr(ubicacion, 'almacen_id', None),
            'tipo_ubicacion': getattr(ubicacion, 'tipo_ubicacion', None),
            'estatus': getattr(ubicacion, 'estatus', None),
            'pasillo': getattr(ubicacion, 'pasillo', None),
            'rack': getattr(ubicacion, 'rack', None),
            'nivel': getattr(ubicacion, 'nivel', None),
            'posicion': getattr(ubicacion, 'posicion', None),
            'nombre_completo': str(ubicacion),
        }

    def get_lote_info(self, obj):
        lote = getattr(obj, 'lote', None)
        if not lote:
            return None
        return {
            'id': getattr(lote, 'id', None),
            'producto': getattr(lote, 'producto_id', None),
        }

    def get_serie_info(self, obj):
        serie = getattr(obj, 'serie', None)
        if not serie:
            return None
        return {
            'id': getattr(serie, 'id', None),
            'producto': getattr(serie, 'producto_id', None),
        }

class MovimientoInventarioSerializer(serializers.ModelSerializer):
    class Meta:
        model = MovimientoInventario
        fields = '__all__'

class MovimientoInventarioDetalleSerializer(serializers.ModelSerializer):
    class Meta:
        model = MovimientoInventarioDetalle
        fields = '__all__'

class AjusteInventarioSerializer(serializers.ModelSerializer):
    class Meta:
        model = AjusteInventario
        fields = '__all__'


class ExistenciaPorAlmacenSerializer(serializers.Serializer):
    """Renglón de ``existencias/por-almacen/`` (EC-774): solo lo que pinta la
    pantalla de stock, con las mismas llaves y anidación que
    ``ExistenciaSerializer`` para que el tipo del front cambie lo mínimo. Lee
    los diccionarios de ``existencias_por_almacen.filas()``, no modelos."""

    id = serializers.IntegerField()
    producto_info = serializers.SerializerMethodField()
    ubicacion_info = serializers.SerializerMethodField()
    # Hotfix go-live: ``max(int(cantidad), 0)``, no la columna ``stock`` (ver
    # ``existencias_por_almacen.PIEZAS``).
    stock = serializers.IntegerField(source="piezas")
    cantidad = serializers.DecimalField(max_digits=18, decimal_places=4)
    fecha_actualizacion = serializers.DateTimeField(allow_null=True)
    estado = serializers.ChoiceField(choices=["full", "ok", "low", "critical"])

    def get_producto_info(self, fila) -> dict | None:
        # Sin producto, variante ni muestra no hay nombre: ``null``, igual que
        # ``ExistenciaSerializer.get_producto_info``.
        if fila["nombre"] is None:
            return None
        return {"nombre": fila["nombre"], "sku": fila["sku"], "tipo": fila["tipo"], "color": fila["color"]}

    def get_ubicacion_info(self, fila) -> dict | None:
        if fila["ubicacion_id"] is None:
            return None
        return {"id_ubicacion": fila["ubicacion_id"], "nombre_completo": fila["ubicacion_nombre"]}

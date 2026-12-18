from decimal import Decimal, InvalidOperation
from types import SimpleNamespace

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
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
)
from ventas.services.subtotales import (
    MSJ_ANTICIPO_MAYOR_AL_TOTAL, MSJ_DESCUENTO_MAYOR_AL_SUBTOTAL, MSJ_MONTO_NEGATIVO, OTROS_CARGOS,
)
from ventas.services.sku_produccion_service import (
    cargar_variantes_produccion,
    skus_produccion_por_talla,
)
from catalogo.codigos import sku_base_renglon
from catalogo.tallas import ListaEnOrdenDeTalla, ordenar_tallas
from catalogo.compatibilidad import exigir_compatibilidad
from nucleo.models import SatClaveProdServ, SatClaveUnidad
from nucleo.utils import exigir_codigos_postales, validate_telefono
from ventas.utils.helpers import nombre_para_mostrar


# --- Matriz prenda/proceso en los endpoints de renglón (EC-575) ----------------
#
# ``cotizacion-detalle``, ``pedido-detalle`` y ``pedido-detalle-talla`` escriben
# renglones y tallas fuera del onboarding. Se valida la talla (o las tallas del
# renglón) como quedaría guardada, armada en memoria, y solo cuando el payload
# cambia algo que cambia el resultado (comparado con lo guardado): un PATCH que
# repite valores o toca otros campos sigue pasando.
CAMPOS_PROCESO_TALLA = (
    "lleva_bordado",
    "bordado_config",
    "lleva_reflejante",
    "reflejante_config",
    "lleva_corte_manga",
    "corte_manga_config",
)


def _cambia(instance, attrs, campos):
    """Alta, o algún ``campo`` del payload difiere de lo guardado."""
    return instance is None or any(c in attrs and attrs[c] != getattr(instance, c) for c in campos)


def _procesos_efectivos(attrs, instance, modelo):
    """Los ``CAMPOS_PROCESO_TALLA`` como quedarían: del payload si vienen; si no, los
    guardados o, en un alta, los default del ``modelo``."""
    return SimpleNamespace(**{
        c: attrs[c] if c in attrs
        else getattr(instance, c) if instance is not None
        else modelo._meta.get_field(c).get_default()
        for c in CAMPOS_PROCESO_TALLA
    })


def _tallas_con_detalle(tallas, clave, **detalle):
    """Las ``tallas`` (con proceso) vistas con el renglón efectivo ``detalle``, colgado
    de ``clave`` (``cotizacion_detalle`` o ``pedido_detalle``)."""
    renglon = SimpleNamespace(**detalle)
    return [
        SimpleNamespace(**{clave: renglon}, **{c: getattr(t, c) for c in CAMPOS_PROCESO_TALLA})
        for t in tallas
        if t.lleva_bordado or t.lleva_reflejante or t.lleva_corte_manga
    ]


# --- CP y teléfonos de cotización/pedido (EC-570, CL-01/CL-02) -----------------
#
# Los teléfonos se validan a nivel de campo. El CP depende del RFC del cliente
# (XEXX010101000 queda exento), así que se revisa en ``validate()`` y solo si
# viene en el payload: un PATCH parcial sin CP sigue pasando.
_VALIDA_TELEFONO = {"validators": [validate_telefono]}
CAMPOS_CP_COTIZACION = ("codigo_postal",)
# ``cliente_codigo_postal`` es el CP fiscal que el pedido congela y que el CFDI usa.
CAMPOS_CP_PEDIDO = ("codigo_postal", "cliente_codigo_postal")


def _exigir_codigos_postales(serializer, attrs, campos):
    # Sin ``instance`` (anidado en onboarding aun al editar), el caller puede pasar
    # en ``context["cliente_documento"]`` el cliente que el documento ya tiene.
    if serializer.instance is not None:
        cliente_actual = serializer.instance.cliente
    else:
        cliente_actual = serializer.context.get("cliente_documento")
    exigir_codigos_postales(attrs, campos, cliente_actual)


def _cp_de_envio_vacio_a_null(attrs):
    """#1816: sin CP de envío se guarda null, no ``""`` (el front manda ``""`` con el
    campo vacío). Solo si viene en el body: lo ya guardado no se toca. También en el
    pedido: la edición de Mesa de Control copia su ``codigo_postal`` a la cotización."""
    if attrs.get("codigo_postal") == "":
        attrs["codigo_postal"] = None


def importes_iva(documento):
    """``(importe_sin_iva, importe_iva)`` de una cotización o pedido (EC-571, CO-08).

    ``gran_total`` ya trae el IVA, así que se desglosa:
    ``importe_sin_iva = gran_total / (1 + iva/100)`` redondeado a centavos e
    ``importe_iva = gran_total - importe_sin_iva``. Los dos salen de la
    misma cuenta y siempre suman ``gran_total``. ``importe_sin_iva`` es ``Decimal``
    (contrato previo); ``importe_iva`` es texto con dos decimales, como ``gran_total``.

    En la cotización ``gran_total`` lo calcula el servidor al guardar (ver
    ``ventas.services.subtotales.recalcular_totales_cotizacion``) como
    ``round(base × (1 + iva/100))``; el error de ese redondeo es menor a medio
    centavo, así que ``importe_sin_iva`` recupera la base exacta (subtotal −
    descuento_global + servicios extra, flete, seguros y ``OTROS_CARGOS``) e
    ``importe_iva`` el IVA de esa base. En el pedido también, con la misma cuenta
    (``recalcular_totales_pedido``, #1832).
    """
    gran_total = getattr(documento, "gran_total", None)
    iva = getattr(documento, "iva", None)
    try:
        iva_int = int(iva or 0)
    except Exception:
        iva_int = 0
    if gran_total in (None, ""):
        base = Decimal("0")
    else:
        try:
            base = Decimal(str(gran_total))
        except (InvalidOperation, TypeError, ValueError):
            base = Decimal("0")
    if iva_int <= 0:
        return base, "0.00"
    factor = Decimal("1") + (Decimal(iva_int) / Decimal("100"))
    try:
        sin_iva = (base / factor).quantize(Decimal("0.01"))
    except Exception:
        sin_iva = base / factor
    return sin_iva, str((base - sin_iva).quantize(Decimal("0.01")))


class _ImportesIvaMixin:
    """El par de ``importes_iva`` se calcula una sola vez por documento: con
    ``many=True`` el serializer hijo es el mismo para todas las filas y sus campos se
    evalúan fila por fila, así que basta recordar el último documento."""

    def _importes_iva(self, obj):
        ultimo = getattr(self, "_importes_iva_de", None)
        if ultimo is None or ultimo[0] is not obj:
            ultimo = self._importes_iva_de = (obj, importes_iva(obj))
        return ultimo[1]

    def get_importe_sin_iva(self, obj) -> Decimal:
        return self._importes_iva(obj)[0]

    def get_importe_iva(self, obj) -> str:
        return self._importes_iva(obj)[1]


# --- Anticipo, flete y seguros de cotización/pedido (EC-571, CO-03/CO-07) -------
#
# Aquí sólo se exige coherencia de los montos. Una sola definición de las reglas
# (``errores_montos``) sobre los valores efectivos: la usan los serializers (payload
# sobre lo guardado, solo los campos que vienen) y
# ``enviar_revision``/``autorizar``/``aceptar_cambios`` (todo lo guardado).
#
# ``descuento_global`` (EC-1084) entra en las reglas de la cotización y, desde #1832, en
# las del pedido (``CAMPOS_MONTO_COTIZACION``): no negativo y no mayor al ``subtotal``. El
# tope se revisa sólo si ``valores`` trae ``subtotal``: los serializers no lo pasan porque
# el del cliente no cuenta (el bruto real lo calcula y lo revisa
# ``recalcular_totales_cotizacion``/``recalcular_totales_pedido`` al guardar); lo
# guardado sí, porque es el del servidor.
#
# En la cotización y en el pedido el serializer tampoco compara ``anticipo`` contra
# ``gran_total`` (``compara_total=False``): el ``gran_total`` del cliente se ignora y la
# regla la revisa el recálculo contra el recalculado.
#
# ``OTROS_CARGOS`` (#1838) entran a la base del IVA como ``flete`` y ``seguros``, así que
# tampoco aceptan negativos: uno negativo descontaría sin el tope de ``descuento_global``.
# También en el pedido, que se recalcula con la misma cuenta (#1832).
CAMPOS_MONTO_NO_NEGATIVO = ("anticipo", "flete", "seguros")
CAMPOS_MONTO = (*CAMPOS_MONTO_NO_NEGATIVO, "gran_total")
CAMPOS_MONTO_COTIZACION = (*CAMPOS_MONTO, "descuento_global", *OTROS_CARGOS)


def errores_montos(valores, campos=CAMPOS_MONTO, compara_total=True):
    """``{campo: [mensaje]}`` de las reglas de montos sobre ``valores`` (efectivos).

    Solo se revisan ``campos``: cada monto no negativo si viene, y
    ``anticipo <= gran_total`` si viene cualquiera de los dos. Así un PATCH parcial
    sin montos no se rechaza por lo que ya estaba guardado.
    """
    errores = {}
    for campo in (*CAMPOS_MONTO_NO_NEGATIVO, *OTROS_CARGOS):
        if campo in campos and (valores.get(campo) or 0) < 0:
            errores[campo] = [MSJ_MONTO_NEGATIVO]
    revisa_total = compara_total and ("anticipo" in campos or "gran_total" in campos)
    if revisa_total and "anticipo" not in errores and (valores.get("anticipo") or 0) > (valores.get("gran_total") or 0):
        errores["anticipo"] = [MSJ_ANTICIPO_MAYOR_AL_TOTAL]
    if "descuento_global" in campos:
        descuento = valores.get("descuento_global") or 0
        if descuento < 0:
            errores["descuento_global"] = [MSJ_MONTO_NEGATIVO]
        elif "subtotal" in valores and descuento > (valores["subtotal"] or 0):
            errores["descuento_global"] = [MSJ_DESCUENTO_MAYOR_AL_SUBTOTAL]
    return errores


def errores_montos_guardados(cotizacion):
    """``errores_montos`` sobre todo lo guardado de la cotización, ``subtotal`` incluido
    (el bruto que calculó el servidor) para el tope de ``descuento_global``."""
    campos = (*CAMPOS_MONTO_COTIZACION, "subtotal")
    return errores_montos({campo: getattr(cotizacion, campo) for campo in campos}, CAMPOS_MONTO_COTIZACION)


def _documento_actual(serializer):
    """El documento que se edita: ``instance`` o, si el serializer va anidado sin
    ``instance`` (onboarding, editar-mesa-control), ``context["documento_actual"]``."""
    if serializer.instance is not None:
        return serializer.instance
    return serializer.context.get("documento_actual")


def _exigir_montos(serializer, attrs, campos_monto=CAMPOS_MONTO, compara_total=True):
    campos = {campo for campo in campos_monto if campo in attrs}
    if not campos:
        return
    documento = _documento_actual(serializer)
    modelo = serializer.Meta.model

    def valor(campo):
        if campo in attrs:
            return attrs[campo]
        if documento is not None:
            return getattr(documento, campo)
        return modelo._meta.get_field(campo).get_default()

    errores = errores_montos({campo: valor(campo) for campo in campos_monto}, campos, compara_total)
    if errores:
        raise serializers.ValidationError(errores)


# --- Aislamiento multi-tenant de las FKs en ESCRITURA (#249) -------------------
#
# Con ``fields='__all__'`` cada FK es un ``PrimaryKeyRelatedField`` sobre
# ``Model.objects.all()``: sin esto aceptaba el pk de cualquier empresa. Cada FK
# se compara contra la empresa del DOCUMENTO dueño (el pedido/cotización, o el
# padre de un renglón), también para superusuarios: por esta vía nadie mezcla
# empresas. El rechazo es exactamente el error de DRF para un pk inexistente, para
# no revelar que el pk existe en otra empresa.


def _usuario(serializer):
    return getattr(serializer.context.get("request"), "user", None)


def _de_la_empresa(obj, empresa_id):
    # ``empresa_id`` None (usuario sin empresa) o un registro con empresa NULL
    # nunca coinciden: se rechaza.
    return empresa_id is not None and obj.empresa_id == empresa_id


def _moneda_de_la_empresa(moneda, empresa_id):
    # ``Moneda`` con ``empresa=NULL`` es global (del sistema); si no, privada.
    return moneda.empresa_id is None or _de_la_empresa(moneda, empresa_id)


def _oportunidad_de_la_empresa(oportunidad, empresa_id):
    return _de_la_empresa(oportunidad, empresa_id)


def _error_pk_inexistente(serializer, campo, obj):
    # Mismo texto y código que ``PrimaryKeyRelatedField`` para un pk que no existe.
    mensaje = serializer.fields[campo].error_messages["does_not_exist"]
    return mensaje.format(pk_value=obj.pk)


def _exigir_empresa(serializer, campo, obj, pertenece, empresa_id):
    if obj is not None and not pertenece(obj, empresa_id):
        raise serializers.ValidationError(
            _error_pk_inexistente(serializer, campo, obj), code="does_not_exist"
        )
    return obj


def _empresa_id_documento(serializer):
    """Empresa de referencia para las FKs de un Pedido/Cotización.

    En update, la del documento (``empresa`` es de solo lectura). En alta, la
    que el caller fije en ``context["empresa_documento_id"]`` (onboarding, que
    anida este serializer y puede editar una cotización existente) o, si no, la
    del usuario: es la que ``perform_create`` le asigna al documento.
    """
    if serializer.instance is not None:
        return serializer.instance.empresa_id
    if "empresa_documento_id" in serializer.context:
        return serializer.context["empresa_documento_id"]
    return getattr(_usuario(serializer), "empresa_id", None)


def _exigir_empresa_documento(serializer, campo, obj, pertenece=_de_la_empresa):
    """FK de un Pedido/Cotización contra la empresa del documento."""
    return _exigir_empresa(serializer, campo, obj, pertenece, _empresa_id_documento(serializer))


def _exigir_empresa_del_usuario(serializer, campo, obj):
    """FK de un renglón, validada A NIVEL DE CAMPO contra la empresa del usuario.

    Equivale a la empresa del padre, superusuario incluido (EC-798): su padre
    sólo puede ser de su empresa (``validate_<padre>`` en alta, ``get_queryset``
    en update). Se hace a nivel de campo y no en ``validate()`` porque éste no
    corre si otro campo ya falló: una FK ajena que "pasara" junto a un pk
    inexistente delataría que existe.
    """
    empresa_id = getattr(_usuario(serializer), "empresa_id", None)
    return _exigir_empresa(serializer, campo, obj, _de_la_empresa, empresa_id)


def _exigir_empresa_del_padre(serializer, attrs, campo_padre, empresa_id, campos):
    """FKs de un renglón contra la empresa de su padre efectivo (el nuevo o el actual).

    Si el PATCH cambia el padre, también se revisan las FKs que el renglón ya
    tenía: moverlo a otra empresa dejaría su producto/variante como ajenos.
    """
    cambia_padre = serializer.instance is not None and campo_padre in attrs
    errores = {}
    for campo in campos:
        if campo in attrs:
            obj = attrs[campo]
        elif cambia_padre:
            obj = getattr(serializer.instance, campo)
        else:
            continue
        if obj is not None and not _de_la_empresa(obj, empresa_id):
            errores[campo] = [_error_pk_inexistente(serializer, campo, obj)]
    if errores:
        raise serializers.ValidationError(errores, code="does_not_exist")


class CotizacionSerializer(_ImportesIvaMixin, serializers.ModelSerializer):
    # Solo lectura (EC-571, CO-08): ver ``importes_iva``. ``importe_sin_iva`` (#1837),
    # número como en el listado y el detalle, para que el alta, el PATCH, el onboarding
    # y las acciones de flujo lo devuelvan sin derivarlo de ``gran_total``.
    importe_sin_iva = serializers.SerializerMethodField()
    importe_iva = serializers.SerializerMethodField()

    def validate_sucursal(self, sucursal):
        return _exigir_empresa_documento(self, "sucursal", sucursal)

    def validate_cliente(self, cliente):
        return _exigir_empresa_documento(self, "cliente", cliente)

    def validate_oportunidad(self, oportunidad):
        return _exigir_empresa_documento(
            self, "oportunidad", oportunidad, _oportunidad_de_la_empresa
        )

    def validate_moneda(self, moneda):
        return _exigir_empresa_documento(self, "moneda", moneda, _moneda_de_la_empresa)

    def validate_vendedor(self, vendedor):
        # Pertenencia por la empresa ACTIVA del usuario (``Usuario.empresa``), la
        # misma que usa ``UsuarioViewSet.get_queryset``; el M2M ``empresas`` no cuenta.
        return _exigir_empresa_documento(self, "vendedor", vendedor)

    def validate(self, attrs):
        _exigir_codigos_postales(self, attrs, CAMPOS_CP_COTIZACION)
        _cp_de_envio_vacio_a_null(attrs)
        _exigir_montos(self, attrs, CAMPOS_MONTO_COTIZACION, compara_total=False)
        return attrs

    class Meta:
        model = Cotizacion
        # El estatus y sus marcas de flujo solo cambian por las acciones
        # (enviar-revision / autorizar / rechazar / ...), que exigen mesa de control
        # y dejan motivo, pedido y notificaciones.
        read_only_fields = [
            'empresa', 'motivo_rechazo', 'estatus', 'autorizada_at',
            'cambios_solicitados_at', 'aprobado_snapshot',
        ]
        fields = '__all__'
        extra_kwargs = {
            'oc': {'required': False, 'allow_null': True},
            'persona_pagos': {'required': False, 'allow_null': True, 'allow_blank': True},
            'correo_facturas': {'required': False, 'allow_null': True, 'allow_blank': True},
            'telefono_pagos': {'required': False, 'allow_null': True, 'allow_blank': True, **_VALIDA_TELEFONO},
            'telefono_envio': _VALIDA_TELEFONO,
            'celular_envio': _VALIDA_TELEFONO,
            'cliente': {'required': False, 'allow_null': True},
            'moneda': {'required': False, 'allow_null': True},
            'forma_pago': {'required': False, 'allow_null': True, 'allow_blank': True},
            'metodo_pago': {'required': False, 'allow_null': True, 'allow_blank': True},
            'uso_cfdi': {'required': False, 'allow_null': True, 'allow_blank': True},
        }

class CotizacionComentarioSerializer(serializers.ModelSerializer):
    autor_nombre = serializers.SerializerMethodField()

    class Meta:
        model = CotizacionComentario
        fields = ["id", "tipo", "comentario", "autor", "autor_nombre", "created_at"]
        read_only_fields = fields

    def get_autor_nombre(self, obj):
        autor = obj.autor
        if not autor:
            return None
        return autor.get_full_name() or getattr(autor, "email", None)


class CotizacionDashboardItemSerializer(_ImportesIvaMixin, serializers.ModelSerializer):
    estatus_label = serializers.CharField(source="get_estatus_display", read_only=True)
    tipo_pedido_label = serializers.CharField(
        source="get_tipo_pedido_display", read_only=True
    )
    cliente_nombre = serializers.CharField(source="cliente.nombre", read_only=True)
    cliente_razon_social = serializers.CharField(source="cliente.razon_social", read_only=True)
    # ``moneda`` admite null: sin ``allow_null`` DRF omite la llave en vez de mandar null.
    moneda_codigo = serializers.CharField(source="moneda.codigo_iso", read_only=True, allow_null=True)
    pedido_id = serializers.IntegerField(read_only=True)
    pedido_folio = serializers.CharField(read_only=True)
    piezas = serializers.SerializerMethodField()
    importe_sin_iva = serializers.SerializerMethodField()
    importe_iva = serializers.SerializerMethodField()
    # ``vendedor`` ya viene en el ``select_related`` del ViewSet: sin consulta extra.
    vendedor_nombre = serializers.SerializerMethodField()

    def get_vendedor_nombre(self, obj):
        v = obj.vendedor
        return nombre_para_mostrar(v.first_name, v.last_name, v.email) if v else None

    def get_piezas(self, obj):
        piezas = getattr(obj, "piezas", None)
        if piezas is not None:
            try:
                return int(piezas)
            except Exception:
                return 0
        total = 0
        try:
            detalles = obj.cotizaciondetalle.all()
        except Exception:
            detalles = []
        for det in detalles:
            try:
                tallas = det.tallas.all()
            except Exception:
                tallas = []
            for t in tallas:
                total += int(getattr(t, "cantidad", 0) or 0)
        return total

    class Meta:
        model = Cotizacion
        fields = [
            "id",
            "estatus",
            "estatus_label",
            "tipo_pedido",
            "tipo_pedido_label",
            "cliente",
            "cliente_nombre",
            "cliente_razon_social",
            "oc",
            "uso_cfdi",
            # EC-1081: C.P. de envío de la cotización (no el fiscal del cliente); columna de
            # ``cotizaciones``, ya en el ``only()`` del listado: sin consulta extra.
            "codigo_postal",
            "gran_total",
            "importe_sin_iva",
            "importe_iva",
            "piezas",
            "autorizada_at",
            "cambios_solicitados_at",
            "motivo_rechazo",
            "created_at",
            "updated_at",
            "pedido_id",
            "pedido_folio",
            "moneda",
            "moneda_codigo",
            "vendedor",
            "vendedor_nombre",
        ]
        read_only_fields = ["motivo_rechazo", "moneda"]

class CotizacionDetalleSerializer(serializers.ModelSerializer):
    producto_nombre = serializers.CharField(source="producto.nombre", read_only=True)
    color_nombre = serializers.CharField(source="color.nombre", read_only=True, default=None)
    color_codigo_hex = serializers.CharField(source="color.codigo_hex", read_only=True, default=None)
    categoria_producto_nombre = serializers.CharField(source="categoria_producto.nombre", read_only=True, default=None)

    def validate_cotizacion(self, cotizacion):
        # Misma convención que ``PedidoDetalleSerializer.validate_pedido``
        # (superuser puede todo; sin empresa no; el resto sólo la suya), pero con
        # el error de pk inexistente para no confirmar que la cotización existe.
        return _exigir_empresa(
            self, "cotizacion", cotizacion, _de_la_empresa,
            getattr(_usuario(self), "empresa_id", None),
        )

    # ``color`` no se valida: ``Color`` es catálogo global.
    def validate_producto(self, producto):
        return _exigir_empresa_del_usuario(self, "producto", producto)

    def validate_direccion_envio_cliente(self, direccion):
        return _exigir_empresa_del_usuario(self, "direccion_envio_cliente", direccion)

    def validate_categoria_producto(self, categoria):
        categoria = _exigir_empresa_del_usuario(self, "categoria_producto", categoria)
        # Una asignación nueva exige categoría activa; la que la línea ya tenía se tolera (#429).
        actual = self.instance.categoria_producto_id if self.instance is not None else None
        if categoria is not None and not categoria.activo and categoria.pk != actual:
            raise serializers.ValidationError("La categoría de producto está inactiva.")
        return categoria

    def validate(self, attrs):
        cotizacion = attrs.get("cotizacion") or self.instance.cotizacion
        _exigir_empresa_del_padre(
            self, attrs, "cotizacion", cotizacion.empresa_id,
            ("producto", "direccion_envio_cliente", "categoria_producto"),
        )
        # Matriz prenda/proceso (EC-575): un renglón nuevo aún no tiene tallas; en uno
        # existente, cambiar producto o categoría re-evalúa sus tallas.
        if self.instance is not None and _cambia(self.instance, attrs, ("producto", "categoria_producto")):
            exigir_compatibilidad(
                cotizacion.empresa_id,
                _tallas_con_detalle(
                    self.instance.tallas.all(),
                    "cotizacion_detalle",
                    producto=attrs.get("producto", self.instance.producto),
                    categoria_producto=attrs.get("categoria_producto", self.instance.categoria_producto),
                ),
            )
        return attrs

    class Meta:
        model = CotizacionDetalle
        fields = '__all__'

class CotizacionDetalleTallaSerializer(serializers.ModelSerializer):
    talla_nombre = serializers.CharField(source="talla.nombre", read_only=True)

    class Meta:
        model = CotizacionDetalleTalla
        fields = "__all__"

class CotizacionDetalleWithTallasSerializer(serializers.ModelSerializer):
    # Tallas de chica a grande, no por captura (EC-1080).
    tallas = ListaEnOrdenDeTalla(child=CotizacionDetalleTallaSerializer(), read_only=True)
    producto_nombre = serializers.CharField(source="producto.nombre", read_only=True)
    color_nombre = serializers.CharField(source="color.nombre", read_only=True, default=None)
    color_codigo_hex = serializers.CharField(source="color.codigo_hex", read_only=True, default=None)
    categoria_producto_nombre = serializers.CharField(source="categoria_producto.nombre", read_only=True, default=None)

    class Meta:
        model = CotizacionDetalle
        fields = "__all__"

class CotizacionServicioExtraSerializer(serializers.ModelSerializer):
    class Meta:
        model = CotizacionServicioExtra
        fields = "__all__"

class CotizacionFullSerializer(_ImportesIvaMixin, serializers.ModelSerializer):
    estatus_label = serializers.CharField(source="get_estatus_display", read_only=True)
    detalles = CotizacionDetalleWithTallasSerializer(source="cotizaciondetalle", many=True, read_only=True)
    servicios_extras = CotizacionServicioExtraSerializer(many=True, read_only=True)
    cliente_nombre = serializers.CharField(source="cliente.nombre", read_only=True)
    cliente_razon_social = serializers.CharField(source="cliente.razon_social", read_only=True)
    piezas = serializers.SerializerMethodField()
    importe_sin_iva = serializers.SerializerMethodField()
    importe_iva = serializers.SerializerMethodField()

    def get_piezas(self, obj):
        piezas = getattr(obj, "piezas", None)
        if piezas is not None:
            try:
                return int(piezas)
            except Exception:
                return 0
        total = 0
        try:
            detalles = obj.cotizaciondetalle.all()
        except Exception:
            detalles = []
        for det in detalles:
            try:
                tallas = det.tallas.all()
            except Exception:
                tallas = []
            for t in tallas:
                total += int(getattr(t, "cantidad", 0) or 0)
        return total

    class Meta:
        model = Cotizacion
        fields = "__all__"


class CotizacionDelPedidoSerializer(CotizacionFullSerializer):
    """``GET /pedidos/{id}/cotizacion/`` (EC-787): ``CotizacionFullSerializer`` sin
    ``aprobado_snapshot``, para todos los perfiles (EC-794).

    El snapshot es una copia JSON de la cotización autorizada con todos sus importes
    (y los snapshots anteriores anidados), y el filtro de contabilidad del pedido no
    entra en él. Ningún consumidor de este endpoint lo lee; ``rechazar-cambios`` usa
    el guardado en la BD, no esta respuesta. El resto de lecturas de cotización
    (``/cotizaciones/``, ``mesa-control/``) lo siguen devolviendo.
    """

    class Meta(CotizacionFullSerializer.Meta):
        fields = None
        exclude = ["aprobado_snapshot"]


class PedidoDetalleTallaReadSerializer(serializers.ModelSerializer):
    """Talla anidada de un renglón de pedido (solo lectura).

    Resuelve los nombres a través de las FK que el ``prefetch_related`` del
    viewset ya trae con ``select_related`` — sin consultas por fila, misma
    convención que ``TransferenciaDetalleReadSerializer`` en WMS.

    ``variante`` (``ProductoVariante``) es opcional por talla; cuando falta,
    ``variante_nombre``/``variante_sku`` quedan en ``null``. Como
    ``ProductoVariante.nombre`` puede venir vacío, ``variante_nombre`` cae al
    ``sku`` (que es único y siempre existe).

    ``sku_produccion`` es el SKU que producción ya generó para esa talla de una
    línea de MUESTRA (``catalogo.VarianteProductoProduccion``) — el que copiaría
    ``vincular-sku-muestra`` a ``sku_muestra``. ``None`` si la línea no es
    muestra o la talla aún no tiene SKU. Lo resuelve el renglón padre
    (``PedidoDetalleReadSerializer.get_tallas``) y llega por contexto; usado
    sin ese contexto lo calcula él mismo, una vez por renglón.
    """

    talla_nombre = serializers.CharField(source="talla.nombre", read_only=True)
    variante_nombre = serializers.SerializerMethodField()
    variante_sku = serializers.CharField(source="variante.sku", read_only=True, default=None)
    cantidad_asignada_picking = serializers.SerializerMethodField()
    cantidad_surtida_picking = serializers.SerializerMethodField()
    sku_produccion = serializers.SerializerMethodField()

    class Meta:
        model = PedidoDetalleTalla
        fields = "__all__"

    def get_sku_produccion(self, obj):
        skus = self.context.get("_skus_produccion_por_talla")
        if skus is None:
            # Fuera de ``get_tallas``: mismo helper, cacheado por renglón.
            cache = self.__dict__.setdefault("_skus_produccion_cache", {})
            if obj.pedido_detalle_id not in cache:
                cache[obj.pedido_detalle_id] = skus_produccion_por_talla(obj.pedido_detalle)
            skus = cache[obj.pedido_detalle_id]
        return skus.get(obj.talla_id)

    def get_variante_nombre(self, obj):
        if not obj.variante_id:
            return None
        return obj.variante.nombre or obj.variante.sku

    def _tracking_context(self):
        return self.context.get("_picking_tracking") or {}

    def get_cantidad_asignada_picking(self, obj):
        ctx = self._tracking_context()
        m = ctx.get("asignado_map")
        if not m:
            return "0"
        return str(m.get(obj.id, 0))

    def get_cantidad_surtida_picking(self, obj):
        ctx = self._tracking_context()
        m = ctx.get("surtido_map")
        if not m:
            return "0"
        return str(m.get(obj.id, 0))

class PedidoDetalleReadSerializer(serializers.ModelSerializer):
    """Renglón anidado (``detalles``) de un pedido (solo lectura).

    A diferencia de Transferencias/Picking en WMS, ``PedidoDetalle`` NO tiene
    ``producto_variante`` ni ``cantidad`` propios: la variante y la cantidad
    viven por talla (``PedidoDetalleTalla``), así que aquí se anidan las
    ``tallas`` y se agrega ``cantidad_total`` como suma de sus cantidades ya
    prefetcheadas — mismo criterio que ``get_piezas`` en cotizaciones.

    ``sku_base`` es el SKU del renglón sin talla (``producto.codigo`` +
    ``color.codigo``, p. ej. ``6003703``); en el catálogo real es el prefijo
    de los ``variante_sku`` de sus ``tallas``. Con el catálogo oficial de
    Proscai, sin ``producto.codigo``, sale de esos SKU: ``cod_proscai`` + color
    (``B00066ARE``). ``None`` en muestras, renglones sin color o sin códigos.
    """

    producto_nombre = serializers.CharField(source="producto.nombre", read_only=True)
    color_nombre = serializers.CharField(source="color.nombre", read_only=True, default=None)
    color_codigo_hex = serializers.CharField(source="color.codigo_hex", read_only=True, default=None)
    sku_base = serializers.SerializerMethodField()
    tallas = serializers.SerializerMethodField()
    cantidad_total = serializers.SerializerMethodField()
    tracker_picking = serializers.SerializerMethodField()

    class Meta:
        model = PedidoDetalle
        fields = "__all__"

    def get_sku_base(self, obj):
        # Regla compartida con el onboarding de surtido (``sku_base_renglon``).
        # Sale de las FK del renglón, que ``_pedido_detalles_prefetch()`` ya trae
        # con ``select_related``; en el catálogo oficial de Proscai, de los SKU
        # de sus tallas, que ya vienen en el prefetch (``select_related("variante")``):
        # 0 consultas.
        # Función generadora y no ``(... for t in obj.tallas.all())``: esa evalúa
        # ``obj.tallas.all()`` al crearse, aunque el catálogo interno no la use.
        def skus():
            yield from (t.variante.sku for t in obj.tallas.all() if t.variante_id)

        return sku_base_renglon(obj.producto, obj.color, skus())

    def get_tallas(self, obj):
        # Reusamos la clase PedidoDetalleTallaReadSerializer pero le inyectamos
        # el contexto compartido de tracking (mapas de asignado/surtido) para
        # evitar N queries y reutilizar el snapshot de una sola pasada.
        #
        # ``obj.tallas.all()`` SIN ``.order_by()``: encadenar un ``.order_by()``
        # clonaba el queryset, descartaba ``_result_cache`` y re-ejecutaba la
        # consulta UNA VEZ POR RENGLÓN (N+1), tirando a la basura el prefetch del
        # viewset. Las tallas salen de chica a grande (EC-1080): se ordenan en
        # memoria sobre ese mismo prefetch, que trae la ``talla``; 0 consultas.
        ctx_safe = dict(self.context or {})
        # ``{talla_id: sku}`` de ESTE renglón, sobre las variantes de producción
        # que ``_pedido_detalles_prefetch()`` ya trajo: 0 queries por talla.
        ctx_safe["_skus_produccion_por_talla"] = skus_produccion_por_talla(obj)
        child = PedidoDetalleTallaReadSerializer(
            instance=ordenar_tallas(obj.tallas.all()),
            many=True,
            context=ctx_safe,
        )
        return child.data

    def get_cantidad_total(self, obj):
        return sum(int(t.cantidad or 0) for t in obj.tallas.all())

    def get_tracker_picking(self, obj):
        from wms.services.picking_pipeline.pendientes import armar_tracker_linea
        ctx = self.context.get("_picking_tracking") or {}
        asignado_map = ctx.get("asignado_map") or {}
        surtido_map = ctx.get("surtido_map") or {}
        try:
            return armar_tracker_linea(obj, asignado_map, surtido_map)
        except Exception:
            return {
                "pct_asignado_linea": "0.0000",
                "pct_surtido_linea": "0.0000",
                "total_prendas_linea": "0",
                "total_asignado_linea": "0",
                "total_surtido_linea": "0",
            }

class PedidoListSerializer(serializers.ModelSerializer):
    """Serializer minimalista para el LISTADO de pedidos.

    Devuelve sólo los campos escalares que consume la tabla del frontend, sin
    ``detalles``/``tallas``/``servicios_extras``/``documentos``. Estos anidados
    (y sus prefetch) sólo se necesitan en el detalle (``retrieve``), no en la
    lista — evitar serializarlos en cada renglón del listado es lo que baja el
    tiempo de respuesta de ~15s a <1s. Campos explícitos, no ``__all__``.

    ``estatus_display``/``clasificacion``/``clasificacion_display``/
    ``fecha_entrega_min``/``fecha_entrega_max``/``parcialidades``/
    ``total_parcialidades`` se agregaron para la pestaña de "Programación de
    pedidos" de mesa de control: le basta este mismo listado para armar su
    tabla, sin pedir el detalle completo de cada pedido uno por uno. La
    programación viaja una sola vez, en ``parcialidades`` (#1741): el JSON
    completo ``programacion_conf`` sólo lo traen el detalle y ``programar/``.
    """

    estatus_display = serializers.CharField(source="get_estatus_display", read_only=True)
    clasificacion_display = serializers.CharField(
        source="get_clasificacion_display", read_only=True
    )
    fecha_entrega_min = serializers.SerializerMethodField()
    fecha_entrega_max = serializers.SerializerMethodField()
    total_parcialidades = serializers.SerializerMethodField()
    # ``programacion_conf.programaciones`` en top-level, para que el frontend
    # arme "1 línea por parcialidad" sin leer el JSON interno. Es la única copia
    # de la programación en el listado (#1741: antes también iba
    # ``programacion_conf`` y viajaba dos veces). Cada item: destino/cantidad/
    # comentarios/fecha/usuario_id/usuario_nombre (mismo shape que arma ``programar``).
    parcialidades = serializers.SerializerMethodField()
    # EC-571, PE-01. ``piezas`` y ``vendedor_nombre`` (de ``cotizacion.vendedor``) los
    # anota ``PedidoViewSet.get_queryset`` en el listado (``pedidos_listado``):
    # piezas = todas las tallas, muestras incluidas; ``vendedor_nombre`` es el nombre
    # completo o el correo (``nombre_para_mostrar`` en SQL, la misma columna que usa
    # ``?ordering=vendedor_nombre``) y ``None`` sin cotización o sin vendedor.
    piezas = serializers.IntegerField(read_only=True)
    # El ``total_piezas`` de ``programar`` (muestras incluidas, hoy igual a ``piezas``).
    # Sale de la anotación de ``piezas`` (EC-776): si los dos valores vuelven a
    # diferir, ``PedidoViewSet.get_queryset`` debe anotarla otra vez por separado.
    piezas_programables = serializers.IntegerField(source="piezas", read_only=True)
    # Tallas de líneas de muestra (``es_muestra``); 0 si no tiene.
    piezas_muestra = serializers.IntegerField(read_only=True)
    # Σ surtido de sus pickings (= ``tracker_picking.total_surtido`` del detalle), entero.
    piezas_surtidas = serializers.SerializerMethodField()
    # Σ ``programacion_conf.programaciones[].cantidad``: el mismo valor con el que
    # ordena ``?ordering=piezas_programadas``; 0 sin programación.
    piezas_programadas = serializers.SerializerMethodField()
    vendedor_nombre = serializers.CharField(read_only=True, allow_null=True)
    # EC-1149: código ISO de ``moneda``, anotado en ``pedidos_listado.anotar_columnas``
    # (el mismo de ``exportar/``). No es un importe: también va a quien no los ve.
    moneda_codigo = serializers.CharField(read_only=True, allow_null=True)

    def get_piezas_surtidas(self, obj):
        return int(obj.piezas_surtidas or 0)

    def get_piezas_programadas(self, obj):
        return int(getattr(obj, "piezas_programadas", 0) or 0)

    def get_fecha_entrega_min(self, obj):
        from ventas.services.clasificacion_service import rango_fecha_entrega
        return rango_fecha_entrega(obj)[0]

    def get_fecha_entrega_max(self, obj):
        from ventas.services.clasificacion_service import rango_fecha_entrega
        return rango_fecha_entrega(obj)[1]

    def get_total_parcialidades(self, obj):
        return len((obj.programacion_conf or {}).get("programaciones") or [])

    def get_parcialidades(self, obj):
        return (obj.programacion_conf or {}).get("programaciones") or []

    class Meta:
        model = Pedido
        fields = [
            "id",
            "folio",
            "folio_consecutivo",
            "oc",
            "cliente_razon_social",
            "cliente_nombre",
            # #1808: C.P. de envío y fiscal (ver ``extra_kwargs``), columnas de
            # ``pedidos``: sin consulta extra. Mesa de Control pinta el de envío, como
            # el ``codigo_postal`` del listado de cotizaciones.
            "codigo_postal",
            "cliente_codigo_postal",
            "gran_total",
            "subtotal",
            "created_at",
            "fecha_confirmacion",
            "estatus",
            "estatus_display",
            "clasificacion",
            "clasificacion_display",
            "fecha_entrega_min",
            "fecha_entrega_max",
            "total_parcialidades",
            "parcialidades",
            "activo",
            "cliente",
            "moneda",
            "moneda_codigo",
            # Id de la sucursal del pedido (#1805): columna de la fila, sin consulta extra.
            "sucursal",
            "piezas",
            "piezas_programables",
            "piezas_muestra",
            "piezas_surtidas",
            "piezas_programadas",
            "vendedor_nombre",
            "retenido",
            "motivo_retencion",
        ]
        extra_kwargs = {
            "codigo_postal": {"read_only": True, "help_text": (
                "C.P. de envío capturado en el pedido (#1808): el de la columna C.P. de Mesa de Control."
            )},
            "cliente_codigo_postal": {"read_only": True, "help_text": (
                "C.P. fiscal del cliente congelado en el pedido, el del CFDI (#1808)."
            )},
        }

class PedidoSerializer(serializers.ModelSerializer):
    folio = serializers.CharField(read_only=True)
    folio_consecutivo = serializers.IntegerField(read_only=True)
    servicios_extras = serializers.SerializerMethodField()
    documentos = serializers.SerializerMethodField()
    # Pre-orden de producción ``{id, estatus, estatus_display, semaforo, ...}``;
    # solo en el detalle (``retrieve`` anota ``pre_orden_json``), si no ``None``.
    pre_orden = serializers.SerializerMethodField()

    def get_pre_orden(self, obj):
        if not hasattr(obj, "pre_orden_json"):
            return None
        from produccion.api.serializers import resumen_pre_orden_pedido
        return resumen_pre_orden_pedido(obj)

    tracker_picking = serializers.SerializerMethodField()
    folios_picking = serializers.SerializerMethodField()
    # Solo lectura: no cambia el contrato de escritura de ningún endpoint de
    # Pedido (POST/PATCH ignoran ``detalles``).
    detalles = serializers.SerializerMethodField()
    # Derivadas de ``clasificacion`` + ``created_at`` (ver
    # ``ventas.services.clasificacion_service``); no son columnas, se
    # recalculan en cada lectura. ``None`` si el pedido no tiene clasificación
    # o es ``X`` (solo para facturar, sin compromiso de entrega).
    fecha_entrega_min = serializers.SerializerMethodField()
    fecha_entrega_max = serializers.SerializerMethodField()
    # Cuántas parcialidades tiene programadas (len de
    # ``programacion_conf.programaciones``) — mismo cálculo que devuelve
    # PATCH /pedidos/{id}/programar/ como "total_parcialidades".
    total_parcialidades = serializers.SerializerMethodField()
    # Qué destinos de PATCH /pedidos/{id}/programar/ tienen sentido para ESTE
    # pedido según lo que realmente lleva (ver
    # ``ventas.services.programacion_service``) — para que el formulario de
    # programación no ofrezca, p. ej., CORTE_MANGA en un pedido sin ninguna
    # talla de corte de manga.
    destinos_aplicables = serializers.SerializerMethodField()
    # Mismos datos que ``programacion_conf.programaciones``, expuestos aparte
    # en top-level (ver ``PedidoListSerializer.parcialidades`` — mismo campo,
    # mismo cálculo, para que el detalle y el listado sean consistentes).
    parcialidades = serializers.SerializerMethodField()
    # Solo lectura (EC-571, CO-08): ver ``importes_iva``. Contabilidad: se oculta
    # junto con ``iva``/``gran_total`` (``CAMPOS_CONTABILIDAD_PEDIDO``).
    importe_iva = serializers.SerializerMethodField()

    def get_importe_iva(self, obj):
        return importes_iva(obj)[1]

    # Quién retuvo el pedido (EC-953): nombre o correo, ``None`` si no está
    # retenido. El detalle trae ``retenido_por`` en su ``select_related``.
    retenido_por_nombre = serializers.SerializerMethodField()

    @extend_schema_field({"type": "string", "nullable": True})
    def get_retenido_por_nombre(self, obj):
        from ventas.services.retencion_service import retenido_por_nombre
        return retenido_por_nombre(obj)

    def get_fecha_entrega_min(self, obj):
        from ventas.services.clasificacion_service import rango_fecha_entrega
        return rango_fecha_entrega(obj)[0]

    def get_fecha_entrega_max(self, obj):
        from ventas.services.clasificacion_service import rango_fecha_entrega
        return rango_fecha_entrega(obj)[1]

    def get_destinos_aplicables(self, obj):
        from ventas.services.programacion_service import destinos_aplicables, destinos_de_tallas
        # Con renglones y tallas ya prefetcheados (alta, detalle, PATCH): sin consultar.
        if self.context.get("_pedido_nuevo") or self.context.get("_tallas_en_memoria"):
            return destinos_de_tallas(t for d in obj.detalles.all() for t in d.tallas.all())
        return destinos_aplicables(obj)

    def get_total_parcialidades(self, obj):
        return len((obj.programacion_conf or {}).get("programaciones") or [])

    def get_parcialidades(self, obj):
        return (obj.programacion_conf or {}).get("programaciones") or []

    # ``cliente_regimen_fiscal`` no se valida: ``SatRegimenFiscal`` es catálogo global.
    def validate_sucursal(self, sucursal):
        return _exigir_empresa_documento(self, "sucursal", sucursal)

    def validate_cliente(self, cliente):
        return _exigir_empresa_documento(self, "cliente", cliente)

    def validate_cotizacion(self, cotizacion):
        return _exigir_empresa_documento(self, "cotizacion", cotizacion)

    def validate_serie_folio(self, serie_folio):
        # Rechazada aquí, antes de ``perform_create``: una serie ajena nunca llega
        # a ``_asignar_folio`` ni consume su consecutivo.
        serie_folio = _exigir_empresa_documento(self, "serie_folio", serie_folio)
        # Inactiva (#1037): mismo 400 que una inexistente. Si el pedido ya la
        # tenía (se desactivó después), no se obliga a cambiarla.
        actual = getattr(self.instance, "serie_folio_id", None)
        if serie_folio is not None and not serie_folio.activo and serie_folio.pk != actual:
            raise serializers.ValidationError(
                _error_pk_inexistente(self, "serie_folio", serie_folio), code="does_not_exist"
            )
        return serie_folio

    def validate_moneda(self, moneda):
        return _exigir_empresa_documento(self, "moneda", moneda, _moneda_de_la_empresa)

    def validate(self, attrs):
        _exigir_codigos_postales(self, attrs, CAMPOS_CP_PEDIDO)
        _cp_de_envio_vacio_a_null(attrs)
        # #1832: las reglas de la cotización; el anticipo, contra el total recalculado.
        _exigir_montos(self, attrs, CAMPOS_MONTO_COTIZACION, compara_total=False)
        return attrs

    def get_servicios_extras(self, obj):
        # Sin ``.order_by("id")``: el orden lo impone el ``Prefetch`` del
        # viewset (``_pedido_servicios_extras_prefetch()``); encadenarlo aquí
        # clonaba el queryset e invalidaba esa caché. Si el pedido llega sin
        # prefetch (p.ej. la respuesta de un POST recién creado, sin renglones)
        # ``.all()`` consulta igual que antes.
        try:
            qs = obj.servicios_extras.all()
        except Exception:
            return []
        return PedidoServicioExtraSerializer(qs, many=True).data

    def get_documentos(self, obj):
        from ventas.services.pedido_documentos_service import listar_documentos_pedido
        try:
            request = self.context.get("request")
            # Recién creado (``autorizar``): nada más que su cotización lo referencia aún.
            tipos = {"cotizacion"} if self.context.get("_pedido_nuevo") else None
            return listar_documentos_pedido(obj, getattr(request, "user", None), tipos=tipos)
        except Exception:
            return []

    def get_tracker_picking(self, obj):
        from wms.services.picking_pipeline.pendientes import armar_tracker_pedido
        try:
            # ``retrieve()`` ya calculó los mapas históricos y el total de
            # piezas una sola vez y los dejó en el contexto; se los pasamos
            # para que el tracker no repita la agregación sobre
            # ``PickingDetalle``/``PedidoDetalleTalla``. Si no hay contexto
            # (POST / PATCH / mesa-control) van en ``None`` y el tracker los
            # calcula solo, igual que antes.
            return armar_tracker_pedido(
                obj,
                picking_maps=self.context.get("_picking_tracking"),
                total_prendas=self.context.get("_total_prendas_pedido"),
            )
        except Exception:
            return {
                "pct_asignado_pedido": "0.0000",
                "pct_surtido_pedido": "0.0000",
                "total_prendas_pedido": "0",
                "total_asignado": "0",
                "total_surtido": "0",
            }

    def get_folios_picking(self, obj):
        from wms.services.picking_pipeline.pendientes import listar_folios_picking
        if self.context.get("_pedido_nuevo"):
            return []
        try:
            return listar_folios_picking(obj)
        except Exception:
            return []

    def get_detalles(self, obj):
        # ``PedidoViewSet.retrieve()`` construye ``_picking_tracking`` en el
        # serializer.context con {asignado_map, surtido_map} una sola vez por
        # pedido. Aquí lo propagamos a los hijos sin recalcular:
        ctx_safe = dict(self.context or {})
        if "_picking_tracking" not in ctx_safe:
            from wms.services.picking_pipeline.pendientes import historical_maps
            try:
                asignado_map, surtido_map = historical_maps(obj)
                ctx_safe["_picking_tracking"] = {
                    "asignado_map": dict(asignado_map),
                    "surtido_map": dict(surtido_map),
                }
            except Exception:
                ctx_safe["_picking_tracking"] = {"asignado_map": {}, "surtido_map": {}}
        # ``obj.detalles.all()`` SIN ``.order_by()``: ``_pedido_detalles_prefetch()``
        # ya ordena por ``id`` los renglones y sus tallas. El ``.order_by("id")``
        # que había aquí clonaba el queryset, descartaba ``_result_cache`` y
        # re-ejecutaba tanto la consulta de ``detalles`` como su prefetch anidado
        # de ``tallas``.
        #
        # ``list(...)`` reutiliza ese mismo caché cuando hay prefetch. Cuando no
        # lo hay (respuesta de un PATCH o del alta), ``cargar_variantes_produccion``
        # trae las variantes de ``sku_produccion`` de TODO el pedido en una
        # consulta, en vez de una por renglón de muestra.
        detalles = list(obj.detalles.all())
        cargar_variantes_produccion(detalles)
        child = PedidoDetalleReadSerializer(
            instance=detalles,
            many=True,
            context=ctx_safe,
        )
        return child.data

    class Meta:
        model = Pedido
        read_only_fields = [
            'empresa',
            'motivo_cancelacion',  # solo vía cancelar/ (#1118)
            # Solo vía retener/ y liberar/ (mesa de control).
            'retenido', 'motivo_retencion', 'fecha_retencion', 'retenido_por',
            # Sólo se escribe vía ``PATCH /pedidos/{id}/programar/``, que valida
            # destino/cantidades y sella fecha/usuario en el servidor. Aquí de
            # solo lectura para que un PATCH genérico no se salte ese flujo.
            'programacion_conf',
            # La baja va por DELETE (con su permiso); un PATCH no la hace ni la revierte.
            'activo',
        ]
        fields = '__all__'
        extra_kwargs = {
            'cotizacion': {'required': False, 'allow_null': True},
            'telefono_pagos': _VALIDA_TELEFONO,
            'telefono_envio': _VALIDA_TELEFONO,
            'celular_envio': _VALIDA_TELEFONO,
        }

class PedidoServicioExtraSerializer(serializers.ModelSerializer):
    class Meta:
        model = PedidoServicioExtra
        fields = "__all__"

class PedidoDetalleSerializer(serializers.ModelSerializer):
    pedido_folio = serializers.CharField(source='pedido.folio', read_only=True)

    def validate_pedido(self, pedido):
        # Aislamiento multi-tenant en ESCRITURA (POST/PATCH). ``get_queryset`` del
        # ViewSet sólo acota LECTURAS; con ``fields='__all__'`` el campo ``pedido``
        # acepta cualquier ``Pedido`` (``queryset=Pedido.objects.all()``), así que
        # sin esto un usuario podría crear un renglón —o mover el suyo— hacia el
        # pedido de otra empresa. Misma convención empresa-only que
        # ``PedidoDetalleViewSet.get_queryset()`` y ``SerieFolioSerializer.validate``
        # (nucleo): superuser puede todo; sin empresa no se permite; el resto sólo
        # su empresa.
        request = self.context.get("request")
        user = getattr(request, "user", None)
        empresa = getattr(user, "empresa", None)
        if empresa is None or pedido.empresa_id != empresa.pk:
            raise serializers.ValidationError(
                "El pedido no pertenece a la empresa del usuario."
            )
        return pedido

    # ``color`` no se valida: ``Color`` es catálogo global.
    def validate_producto(self, producto):
        return _exigir_empresa_del_usuario(self, "producto", producto)

    def validate_direccion_envio_cliente(self, direccion):
        return _exigir_empresa_del_usuario(self, "direccion_envio_cliente", direccion)

    def validate_categoria_producto(self, categoria):
        # Como en ``CotizacionDetalleSerializer`` (#1036): una categoría de otra
        # empresa se trataba como válida.
        return _exigir_empresa_del_usuario(self, "categoria_producto", categoria)

    def validate(self, attrs):
        pedido = attrs.get("pedido") or self.instance.pedido
        _exigir_empresa_del_padre(
            self, attrs, "pedido", pedido.empresa_id,
            ("producto", "direccion_envio_cliente", "categoria_producto"),
        )
        # Matriz prenda/proceso (EC-575): cambiar el producto de un renglón existente
        # re-evalúa sus tallas (uno nuevo aún no tiene).
        if self.instance is not None and _cambia(self.instance, attrs, ("producto",)):
            exigir_compatibilidad(
                pedido.empresa_id,
                _tallas_con_detalle(
                    self.instance.tallas.all(), "pedido_detalle", producto=attrs["producto"]
                ),
            )
        return attrs

    class Meta:
        model = PedidoDetalle
        fields = '__all__'

class PedidoDetalleTallaSerializer(serializers.ModelSerializer):
    pedido_folio = serializers.CharField(source='pedido_detalle.pedido.folio', read_only=True)

    def validate_pedido_detalle(self, pedido_detalle):
        # Aislamiento multi-tenant en ESCRITURA vía la cadena ``pedido_detalle`` ->
        # ``pedido`` -> ``Pedido.empresa`` (misma cadena que
        # ``PedidoDetalleTallaViewSet.get_queryset()``). Ver la nota en
        # ``PedidoDetalleSerializer.validate_pedido``.
        request = self.context.get("request")
        user = getattr(request, "user", None)
        empresa = getattr(user, "empresa", None)
        if empresa is None or pedido_detalle.pedido.empresa_id != empresa.pk:
            raise serializers.ValidationError(
                "El renglón de pedido no pertenece a la empresa del usuario."
            )
        return pedido_detalle

    # ``talla`` no se valida: ``Talla`` es catálogo global.
    def validate_variante(self, variante):
        return _exigir_empresa_del_usuario(self, "variante", variante)

    def validate(self, attrs):
        pedido_detalle = attrs.get("pedido_detalle") or self.instance.pedido_detalle
        _exigir_empresa_del_padre(
            self, attrs, "pedido_detalle", pedido_detalle.pedido.empresa_id, ("variante",)
        )
        # La talla de una fila existente no se reasigna: arrastraría el
        # ``sku_muestra`` de la talla anterior.
        if (
            self.instance is not None
            and "talla" in attrs
            and attrs["talla"].pk != self.instance.talla_id
        ):
            raise serializers.ValidationError(
                {"talla": "No se puede cambiar la talla de un renglón existente."}
            )
        # Matriz prenda/proceso (EC-575): la talla como quedaría guardada, solo en un
        # alta o si cambia el renglón o un proceso.
        if _cambia(self.instance, attrs, ("pedido_detalle", *CAMPOS_PROCESO_TALLA)):
            exigir_compatibilidad(
                pedido_detalle.pedido.empresa_id,
                _tallas_con_detalle(
                    [_procesos_efectivos(attrs, self.instance, PedidoDetalleTalla)],
                    "pedido_detalle",
                    producto=pedido_detalle.producto,
                ),
            )
        return attrs

    class Meta:
        model = PedidoDetalleTalla
        fields = '__all__'
        # Sólo ``vincular-sku-muestra`` (mesa de control) escribe el SKU de muestra.
        read_only_fields = ('sku_muestra',)

class PedidoDetalleWithTallasSerializer(serializers.ModelSerializer):
    pedido_folio = serializers.CharField(source='pedido.folio', read_only=True)
    tallas = PedidoDetalleTallaSerializer(many=True, read_only=True)
    class Meta:
        model = PedidoDetalle
        fields = '__all__'

class PedidoOnboardingTallaInputSerializer(serializers.Serializer):
    talla = serializers.IntegerField()
    cantidad = serializers.IntegerField(min_value=1)
    lleva_bordado = serializers.BooleanField(required=False, default=False)
    bordado_config = serializers.JSONField(required=False, allow_null=True)
    lleva_reflejante = serializers.BooleanField(required=False, default=False)
    reflejante_config = serializers.JSONField(required=False, allow_null=True)
    lleva_corte_manga = serializers.BooleanField(required=False, default=False)
    corte_manga_config = serializers.JSONField(required=False, allow_null=True)
    lleva_cambio_talla = serializers.BooleanField(required=False, default=False)
    cambio_talla_config = serializers.JSONField(required=False, allow_null=True)
    lleva_serigrafia = serializers.BooleanField(required=False, default=False)
    serigrafia_config = serializers.JSONField(required=False, allow_null=True)

class ServicioExtraInputSerializer(serializers.Serializer):
    nombre = serializers.CharField(max_length=150)
    monto = serializers.DecimalField(max_digits=10, decimal_places=2, required=False, default=0)
    cantidad = serializers.IntegerField(min_value=1, required=False, default=1)
    visible_en_factura = serializers.BooleanField(required=False, default=True)
    # Claves SAT del concepto al facturar (#744); solo las guarda el pedido.
    sat_prodserv = serializers.PrimaryKeyRelatedField(
        queryset=SatClaveProdServ.objects.filter(activo=True), required=False, allow_null=True
    )
    sat_unidad = serializers.PrimaryKeyRelatedField(
        queryset=SatClaveUnidad.objects.filter(activo=True), required=False, allow_null=True
    )


class PedidoMesaControlHeaderSerializer(serializers.ModelSerializer):
    clasificacion = serializers.ChoiceField(
        choices=Pedido.Clasificacion.choices,
        required=False,
        allow_null=True,
        help_text="Clasificación de tiempo de entrega"
    )

    class Meta:
        model = Pedido
        exclude = [
            "empresa",
            "serie_folio",
            "folio",
            "folio_consecutivo",
            "cotizacion",
            "estatus",
            "activo",
            "created_at",
            "updated_at",
            "fecha_confirmacion",
            # Solo vía retener/ y liberar/.
            "retenido",
            "motivo_retencion",
            "fecha_retencion",
            "retenido_por",
        ]
        # Sólo se escribe vía ``PATCH /pedidos/{id}/programar/``: aceptarlo aquí
        # dejaba que un formulario abierto antes revirtiera la programación nueva.
        read_only_fields = ["programacion_conf"]
        extra_kwargs = {
            "telefono_pagos": _VALIDA_TELEFONO,
            "telefono_envio": _VALIDA_TELEFONO,
            "celular_envio": _VALIDA_TELEFONO,
        }

    def validate(self, attrs):
        # Anidado en ``PedidoMesaControlUpdateSerializer``, sin ``instance``: el
        # cliente siempre viene en ``attrs`` (es obligatorio en ``Pedido``); los
        # montos que falten se toman del pedido (``context["documento_actual"]``).
        # El anticipo contra el total recalculado lo revisa la vista (#1832).
        _exigir_codigos_postales(self, attrs, CAMPOS_CP_PEDIDO)
        _cp_de_envio_vacio_a_null(attrs)
        _exigir_montos(self, attrs, CAMPOS_MONTO_COTIZACION, compara_total=False)
        return attrs

    def validate_cliente(self, cliente):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        empresa = getattr(user, "empresa", None)
        if empresa is None or getattr(cliente, "empresa_id", None) != empresa.pk:
            raise serializers.ValidationError(
                "El cliente no pertenece a la empresa del usuario."
            )
        return cliente

    def validate_sucursal(self, sucursal):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        empresa = getattr(user, "empresa", None)
        if empresa is None or getattr(sucursal, "empresa_id", None) != empresa.pk:
            raise serializers.ValidationError(
                "La sucursal no pertenece a la empresa del usuario."
            )
        return sucursal

    def validate_moneda(self, moneda):
        # Global o privada de la empresa, como ``PedidoSerializer.validate_moneda``
        # (#1036): ``editar-mesa-control`` aceptaba la moneda privada de otra empresa.
        return _exigir_empresa(
            self, "moneda", moneda, _moneda_de_la_empresa, getattr(_usuario(self), "empresa_id", None),
        )


class PedidoMesaControlDetalleInputSerializer(serializers.Serializer):
    id = serializers.IntegerField(required=False, allow_null=True)
    producto = serializers.IntegerField(required=False, allow_null=True)
    producto_nombre_externo = serializers.CharField(
        max_length=350, required=False, allow_null=True, allow_blank=True
    )
    color = serializers.IntegerField(required=False, allow_null=True)
    color_id = serializers.IntegerField(required=False, allow_null=True)
    direccion_envio_cliente = serializers.IntegerField(required=False, allow_null=True)
    direccion_envio = serializers.IntegerField(required=False, allow_null=True)
    precio_lista = serializers.DecimalField(
        max_digits=10, decimal_places=2, required=False, allow_null=True
    )
    precio_unitario = serializers.DecimalField(
        max_digits=10, decimal_places=2, required=False, allow_null=True
    )
    costo_unitario = serializers.DecimalField(
        max_digits=10, decimal_places=2, required=False, allow_null=True
    )
    tallas = PedidoOnboardingTallaInputSerializer(many=True)


class PedidoMesaControlUpdateSerializer(serializers.Serializer):
    pedido = PedidoMesaControlHeaderSerializer()
    detalle = PedidoMesaControlDetalleInputSerializer(many=True)
    servicios_extras = ServicioExtraInputSerializer(many=True, required=False)


# Lista blanca cerrada por decisión de producto. Los tres primeros replican los
# códigos de ``wms.PickingOrdenTrabajo.TipoOrden``; se escriben aquí a mano y no
# se derivan de ese enum para que agregarle un tipo en WMS no amplíe en silencio
# los destinos programables.
DESTINOS_PROGRAMACION = ("BORDADO", "REFLEJANTE", "CORTE_MANGA", "EMBARQUE", "APARTADO")


class PedidoProgramacionInputSerializer(serializers.Serializer):
    # ``destino``/``cantidad``/``comentarios`` vienen del cliente. ``fecha``,
    # ``usuario_id`` y ``usuario_nombre`` los sella el servidor; como no están
    # declarados aquí, ``to_internal_value`` los descarta si el cliente los manda.
    destino = serializers.ChoiceField(
        choices=DESTINOS_PROGRAMACION,
        error_messages={
            "invalid_choice": (
                "Destino inválido: \"{input}\". Valores permitidos: "
                + ", ".join(DESTINOS_PROGRAMACION)
                + "."
            )
        },
    )
    cantidad = serializers.IntegerField(min_value=1)
    # Nota de mesa de control sobre ESTA parcialidad puntual (ej. "urgente",
    # "cliente pidió cambio de color"). Opcional, libre, sin validar contenido.
    comentarios = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, max_length=500
    )


class PedidoProgramarSerializer(serializers.Serializer):
    """Cuerpo de ``PATCH /pedidos/{id}/programar/``.

    Espera ``total_piezas`` en el contexto: la regla "la suma de cantidades no
    excede las piezas del pedido" depende del pedido, no sólo del payload.
    """

    programaciones = PedidoProgramacionInputSerializer(many=True, allow_empty=True)

    def validate(self, attrs):
        total_piezas = self.context["total_piezas"]
        suma = sum(p["cantidad"] for p in attrs["programaciones"])
        if suma > total_piezas:
            raise serializers.ValidationError(
                {
                    "programaciones": (
                        f"La suma de cantidades programadas ({suma}) excede el "
                        f"total de piezas del pedido ({total_piezas})."
                    )
                }
            )
        return attrs

class CotizacionOnboardingTallaInputSerializer(serializers.Serializer):
    talla = serializers.IntegerField()
    cantidad = serializers.IntegerField(min_value=1)
    # Precio propio de la talla (#1836), con las mismas reglas que el del renglón. Sin él,
    # la talla conserva el que tenía (al editar, mismo renglón y mismo precio de renglón)
    # o toma el del renglón (``_save_cotizacion_detalle``).
    precio_unitario = serializers.DecimalField(max_digits=10, decimal_places=2, required=False)
    lleva_bordado = serializers.BooleanField(required=False, default=False)
    bordado_config = serializers.JSONField(required=False, allow_null=True)
    lleva_reflejante = serializers.BooleanField(required=False, default=False)
    reflejante_config = serializers.JSONField(required=False, allow_null=True)
    lleva_corte_manga = serializers.BooleanField(required=False, default=False)
    corte_manga_config = serializers.JSONField(required=False, allow_null=True)
    lleva_cambio_talla = serializers.BooleanField(required=False, default=False)
    cambio_talla_config = serializers.JSONField(required=False, allow_null=True)
    lleva_serigrafia = serializers.BooleanField(required=False, default=False)
    serigrafia_config = serializers.JSONField(required=False, allow_null=True)

class CotizacionOnboardingDetalleInputSerializer(serializers.Serializer):
    # ``producto`` es opcional/nullable desde a56ae9d: un renglón de MUESTRA se
    # captura como texto libre (``producto_nombre_externo``) porque el producto
    # todavía no existe en catálogo — alguien lo da de alta después. Sin
    # declarar aquí ``producto_nombre_externo``, ``Serializer.to_internal_value``
    # sólo itera campos declarados y lo descartaba de ``validated_data``, así que
    # nunca llegaba a ``_save_cotizacion_detalle`` (que sí lo sabe persistir).
    # La exclusividad (todo muestra XOR todo catálogo) y los precios los
    # garantiza el frontend; aquí no se valida.
    producto = serializers.IntegerField(required=False, allow_null=True)
    producto_nombre_externo = serializers.CharField(
        max_length=350, required=False, allow_null=True, allow_blank=True
    )
    color = serializers.IntegerField(required=False, allow_null=True)
    color_id = serializers.IntegerField(required=False, allow_null=True)
    # Opcional, mismo criterio que ``color``/``color_id``: sugerencia del
    # vendedor para una línea de MUESTRA, no exigida ni validada aquí (la
    # exclusividad/precio los garantiza el frontend, igual que el resto de
    # este serializer -- ver comentario de ``producto_nombre_externo``).
    categoria_producto = serializers.IntegerField(required=False, allow_null=True)
    categoria_producto_id = serializers.IntegerField(required=False, allow_null=True)
    direccion_envio_cliente = serializers.IntegerField(required=False, allow_null=True)
    direccion_envio = serializers.IntegerField(required=False, allow_null=True)
    precio_unitario = serializers.DecimalField(max_digits=10, decimal_places=2, required=False)
    costo_unitario = serializers.DecimalField(max_digits=10, decimal_places=2, required=False, allow_null=True)
    tallas = CotizacionOnboardingTallaInputSerializer(many=True)

class CotizacionOnboardingCreateSerializer(serializers.Serializer):
    cotizacion_id = serializers.IntegerField(required=False)
    cotizacion = CotizacionSerializer()
    detalle = CotizacionOnboardingDetalleInputSerializer(many=True)
    servicios_extras = ServicioExtraInputSerializer(many=True, required=False)

from django.contrib.postgres.indexes import OpClass
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone
from django.db.models.functions import Upper
from nucleo.indices import GinIndexSoloPostgres, IndexSoloPostgres
from django.conf import settings
from nucleo.models import Empresa, Sucursal, Moneda, SerieFolio, StatusLifecycleModel, SatRegimenFiscal
from terceros.models import Cliente, DireccionCliente
from catalogo.models import Producto, Talla, Color, ProductoVariante, CategoriaProducto
from simple_history.models import HistoricalRecords

TIPO_PEDIDO_VENTA = 1
TIPO_PEDIDO_MUESTRA = 2
TIPO_PEDIDO_ERROR = 3

TIPO_PEDIDO_CHOICES = (
    (TIPO_PEDIDO_VENTA, "PEDIDO DE VENTA"),
    (TIPO_PEDIDO_MUESTRA, "MUESTRA"),
    (TIPO_PEDIDO_ERROR, "PEDIDO DE ERROR"),
)

class Prospecto(models.Model):
    empresa = models.ForeignKey(Empresa, on_delete=models.PROTECT, related_name="prospectos")
    
    class Meta:
        db_table = "prospectos"
        verbose_name = "Prospecto"
        verbose_name_plural = "Prospectos"
    
    def __str__(self):
        return str(self.id)

class Oportunidad(StatusLifecycleModel):
    """Un posible negocio, antes de la cotización.

    Cotizada y Ganada no se guardan: se calculan de las cotizaciones ligadas
    (con cotización = Cotizada, alguna Autorizada = Ganada). Así el flujo
    cotización -> mesa de control -> pedido no se toca.
    """

    class Etapa(models.TextChoices):
        NUEVA = "Nueva", "Nueva"
        CONTACTADA = "Contactada", "Contactada"
        PERDIDA = "Perdida", "Perdida"

    empresa = models.ForeignKey(Empresa, on_delete=models.PROTECT, related_name="oportunidades")
    vendedor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="oportunidades", null=True, blank=True)
    cliente = models.ForeignKey(Cliente, on_delete=models.PROTECT, related_name="oportunidades", null=True, blank=True)
    nombre_contacto = models.CharField(max_length=120, blank=True, default="")
    telefono = models.CharField(max_length=30, blank=True, default="")
    correo = models.EmailField(max_length=120, blank=True, default="")
    titulo = models.CharField(max_length=150, default="")
    monto_estimado = models.DecimalField(max_digits=14, decimal_places=2, default=0, validators=[MinValueValidator(0)])
    etapa = models.CharField(max_length=20, choices=Etapa.choices, default=Etapa.NUEVA)
    motivo_perdida = models.CharField(max_length=255, blank=True, default="")
    proximo_contacto = models.DateField(null=True, blank=True)
    # ``proximo_contacto`` que ya se avisó al vendedor como notificación (EC-1133). Si
    # cambia la fecha, deja de coincidir y se vuelve a avisar cuando llegue.
    proximo_contacto_notificado = models.DateField(null=True, blank=True)
    notas = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, null=True)
    updated_at = models.DateTimeField(auto_now=True, null=True)
    history = HistoricalRecords()

    class Meta:
        db_table = "oportunidades"
        verbose_name = "Oportunidad"
        verbose_name_plural = "Oportunidades"
        indexes = [
            # Búsqueda del buscador global (``icontains``): ver ``terceros.Cliente``.
            GinIndexSoloPostgres(
                OpClass(Upper("titulo"), name="gin_trgm_ops"), name="oport_titulo_upper_trgm"
            ),
            GinIndexSoloPostgres(
                OpClass(Upper("nombre_contacto"), name="gin_trgm_ops"), name="oport_contacto_upper_trgm"
            ),
            models.Index(fields=["empresa", "vendedor", "etapa"], name="ix_oport_emp_vend_etapa"),
            models.Index(fields=["empresa", "vendedor", "proximo_contacto"], name="ix_oport_emp_vend_contacto"),
        ]

    def __str__(self):
        return self.titulo or str(self.id)

class OportunidadSeguimiento(models.Model):
    """Una nota, llamada, correo, visita o tarea de una oportunidad, con recordatorio opcional.

    Las fechas las pone quien captura. Al llegar la fecha, el dueño de la oportunidad
    recibe una notificación (``ventas.services.recordatorios_crm``, EC-1133).
    """

    class Tipo(models.TextChoices):
        NOTA = "Nota", "Nota"
        LLAMADA = "Llamada", "Llamada"
        CORREO = "Correo", "Correo"
        VISITA = "Visita", "Visita"
        TAREA = "Tarea", "Tarea"

    oportunidad = models.ForeignKey(Oportunidad, on_delete=models.CASCADE, related_name="seguimientos")
    vendedor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="seguimientos_oportunidad", null=True, blank=True)
    tipo = models.CharField(max_length=20, choices=Tipo.choices, default=Tipo.NOTA)
    detalle = models.TextField()
    fecha_recordatorio = models.DateField(null=True, blank=True)
    # ``fecha_recordatorio`` que ya se avisó como notificación (EC-1133). Si cambia la
    # fecha, deja de coincidir y se vuelve a avisar cuando llegue.
    recordatorio_notificado = models.DateField(null=True, blank=True)
    completado = models.BooleanField(default=False)
    completado_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "oportunidad_seguimientos"
        verbose_name = "Seguimiento de oportunidad"
        verbose_name_plural = "Seguimientos de oportunidad"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["oportunidad", "completado"], name="ix_seg_oport_completado"),
            models.Index(fields=["completado", "fecha_recordatorio"], name="ix_seg_pendientes"),
        ]

    def __str__(self):
        return f"{self.tipo} - {self.oportunidad_id}"


class Cotizacion(models.Model):
    class FormaPago(models.TextChoices):
        EFECTIVO = '01', '01 - EFECTIVO'
        TRANSFERENCIA = '03', '03 - TRANSFERENCIA'
        TARJETA = '04', '04 - TARJETA'

    class MetodoPago(models.TextChoices):
        PUE = 'PUE', 'PUE - PAGO EN UNA SOLA EXHIBICIÓN'
        PPD = 'PPD', 'PPD - PAGO EN PARCIALIDADES'
        NA = 'NA', 'N/A'

    class UsoCfdi(models.TextChoices):
        GO3 = 'G03', 'G03 - GASTOS EN GENERAL (OTROS)'
        GO1 = 'G01', 'G01 - ADQUISICIÓN DE MERCANCIAS'
        IO1 = 'I01', 'I01 - CONSTRUCCIONES'

    class Clasificacion(models.TextChoices):
        A = 'A', 'A - 2 a 5 días'
        B = 'B', 'B - 5 a 8 días'
        C = 'C', 'C - 5 a 15 días'
        D = 'D', 'D - 4 a 6 semanas'
        E = 'E', 'E - 6 a 8 semanas'
        F = 'F', 'F - 8 a 10 semanas'
        X = 'X', 'X - Solo para facturar'

    CHOICES_ESTATUS = (
        (1, "BORRADOR"),
        (2, "EN REVISION"),
        (3, "AUTORIZADA"),
        (4, "RECHAZADA"),
        (5, "CAMBIOS SOLICITADOS"),
    )

    empresa = models.ForeignKey(Empresa, on_delete=models.PROTECT, related_name="cotizacion", null=True, blank=True)
    vendedor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="cotizaciones", null=True, blank=True, db_index=True)
    sucursal = models.ForeignKey(Sucursal, on_delete=models.PROTECT, related_name="cotizacion", null=True, blank=True)
    cliente = models.ForeignKey(Cliente, on_delete=models.CASCADE, related_name="cotizacion", null=True, blank=True)
    oportunidad = models.ForeignKey(Oportunidad, on_delete=models.SET_NULL, related_name="cotizacion", null=True, blank=True)
    moneda = models.ForeignKey(Moneda, on_delete=models.CASCADE, related_name="cotizacion", null=True, blank=True)
    tipo_pedido = models.SmallIntegerField(default=1, choices=TIPO_PEDIDO_CHOICES)
    estatus = models.SmallIntegerField(default=1, choices=CHOICES_ESTATUS, db_index=True)
    autorizada_at = models.DateTimeField(null=True, blank=True)
    # Último motivo con el que mesa de control rechazó la cotización; el
    # historial completo vive en ``CotizacionComentario``.
    motivo_rechazo = models.TextField(null=True, blank=True)
    cambios_solicitados_at = models.DateTimeField(null=True, blank=True)
    aprobado_snapshot = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, null=True, blank=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True, null=True, blank=True)
    # Origen
    recompra = models.BooleanField(default=False)
    chat_online = models.BooleanField(default=False)
    pedido_online = models.BooleanField(default=False)
    prospeccion = models.BooleanField(default=False)
    recomendacion = models.BooleanField(default=False)
    amazon = models.BooleanField(default=False)
    google = models.BooleanField(default=False)
    publicidad = models.BooleanField(default=False)
    mercado_libre = models.BooleanField(default=False)
    redes_sociales = models.BooleanField(default=False)
    otro = models.BooleanField(default=False)
    mailing = models.BooleanField(default=False)
    # Forma de pago y contacto para envio de facturas
    persona_pagos = models.CharField(max_length=100, null=True, blank=True)
    correo_facturas = models.EmailField(max_length=150, null=True, blank=True)
    telefono_pagos = models.CharField(max_length=20, null=True, blank=True)
    oc = models.CharField(max_length=100, null=True, blank=True)
    forma_pago = models.CharField(max_length=5, choices=FormaPago.choices, null=True, blank=True)
    metodo_pago = models.CharField(max_length=10, choices=MetodoPago.choices, null=True, blank=True)
    uso_cfdi = models.CharField(max_length=10, choices=UsoCfdi.choices, null=True, blank=True)
    # Condiciones de pago
    anticipo_total = models.BooleanField(default=False)
    anticipo_parcial = models.BooleanField(default=False)
    vendedor_autoriza = models.BooleanField(default=False)
    pago_antes_embarque = models.BooleanField(default=False)
    por_confirmar = models.BooleanField(default=False)
    otra_cantidad = models.BooleanField(default=False)
    monto = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    # Envio
    empaque_ecologico = models.BooleanField(default=False)
    embarque_parcial = models.BooleanField(default=False)
    comentarios_parcialidad = models.TextField(null=True, blank=True)
    destinatario = models.CharField(max_length=150, null=True, blank=True)
    empresa_envio = models.CharField(max_length=150, null=True, blank=True)
    telefono_envio = models.CharField(max_length=20, null=True, blank=True)
    celular_envio = models.CharField(max_length=20, null=True, blank=True)
    direccion_envio = models.CharField(max_length=255, null=True, blank=True)
    colonia_envio = models.CharField(max_length=120, null=True, blank=True)
    codigo_postal = models.CharField(max_length=10, null=True, blank=True)
    ciudad_envio = models.CharField(max_length=120, null=True, blank=True)
    estado_envio = models.CharField(max_length=120, null=True, blank=True)
    referencias = models.TextField(null=True, blank=True)
    # Servicios extra
    envio = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    programa_bordados = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    bordado_pantalones_extras = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    bordado_logotipo = models.BooleanField(default=False)
    serigrafia = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    reflejante = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    observaciones = models.TextField(null=True, blank=True)
    # Cargos adicionales
    flete = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    seguros = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    anticipo = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    subtotal = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    descuento_global = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    ieps = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    iva = models.IntegerField(default=16)
    gran_total = models.DecimalField(max_digits=10, decimal_places=2, default=0)

    # Clasificación del pedido: solo modificable por mesa de control
    clasificacion = models.CharField(
        max_length=1,
        choices=Clasificacion.choices,
        null=True,
        blank=True,
        help_text="Clasificación de tiempo de entrega"
    )

    # Programación de maquila (múltiples parcialidades)
    programacion_conf = models.JSONField(
        default=dict,
        blank=True,
        null=True,
        help_text="Programación de maquila con múltiples fechas y cantidades de entrega"
    )

    history = HistoricalRecords()

    class Meta:
        db_table = "cotizaciones"
        verbose_name = "Cotización"
        verbose_name_plural = "Cotizaciones"
    
    def __str__(self):
        return str(self.id)

class CotizacionComentario(models.Model):
    """Historial de comentarios del ciclo rechazo -> corrección -> reenvío."""

    class Tipo(models.TextChoices):
        RECHAZO = "RECHAZO", "Rechazo de mesa de control"
        REENVIO = "REENVIO", "Reenvío del vendedor a revisión"

    cotizacion = models.ForeignKey(Cotizacion, on_delete=models.CASCADE, related_name="comentarios")
    autor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    tipo = models.CharField(max_length=10, choices=Tipo.choices)
    comentario = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "cotizacion_comentarios"
        verbose_name = "Comentario de Cotización"
        verbose_name_plural = "Comentarios de Cotización"
        ordering = ["created_at", "id"]

    def __str__(self):
        return f"{self.tipo} #{self.cotizacion_id}"


class CotizacionDetalle(models.Model):
    cotizacion = models.ForeignKey(Cotizacion, on_delete=models.CASCADE, related_name="cotizaciondetalle")
    producto = models.ForeignKey(Producto, on_delete=models.CASCADE, related_name="cotizaciondetalle", null=True, blank=True)
    producto_nombre_externo = models.CharField(max_length=350, null=True, blank=True)
    color = models.ForeignKey(Color, on_delete=models.PROTECT, related_name="cotizacion_detalles", null=True, blank=True)
    # Opcional, mismo criterio que ``color``: el vendedor la puede sugerir al
    # describir una MUESTRA sin SKU de catálogo (``producto_nombre_externo``),
    # para orientar a producción/catálogo cuando den de alta el producto real.
    categoria_producto = models.ForeignKey(
        CategoriaProducto, on_delete=models.PROTECT, related_name="cotizacion_detalles", null=True, blank=True
    )
    direccion_envio_cliente = models.ForeignKey(
        DireccionCliente, on_delete=models.PROTECT, related_name="cotizacion_detalles", null=True, blank=True
    )
    precio_lista = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    precio_unitario = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    costo_unitario = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    subtotal_linea = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    class Meta:
        db_table = "cotizacion_detalle"
        verbose_name = "Cotización Detalle"
        verbose_name_plural = "Cotizaciones Detalle"
    
    def __str__(self):
        return str(self.id)

class CotizacionDetalleTalla(models.Model):
    cotizacion_detalle = models.ForeignKey(CotizacionDetalle, on_delete=models.CASCADE, related_name="tallas")
    talla = models.ForeignKey(Talla, on_delete=models.PROTECT, related_name="cotizacion_detalles_talla")
    cantidad = models.PositiveIntegerField(default=1)
    precio_unitario = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    subtotal_talla = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    lleva_bordado = models.BooleanField(default=False)
    bordado_config = models.JSONField(null=True, blank=True)
    lleva_reflejante = models.BooleanField(default=False)
    reflejante_config = models.JSONField(null=True, blank=True)
    lleva_corte_manga = models.BooleanField(default=False)
    corte_manga_config = models.JSONField(null=True, blank=True)
    lleva_cambio_talla = models.BooleanField(default=False)
    cambio_talla_config = models.JSONField(null=True, blank=True)
    sku = models.CharField(max_length=150, null=True, blank=True)
    # Distinto de ``sku`` de arriba (ese es snapshot del SKU de CATÁLOGO real
    # al recomprar, vía ``variante``). Este es el SKU de producción de una
    # MUESTRA (``catalogo.VarianteProductoProduccion``, fuera de catálogo) --
    # ver el mismo campo en ``PedidoDetalleTalla`` para el porqué no es FK.
    sku_muestra = models.CharField(max_length=50, null=True, blank=True)
    requiere_produccion = models.BooleanField(default=False)
    variante = models.ForeignKey(ProductoVariante, on_delete=models.SET_NULL, null=True, blank=True, related_name="cotizacion_tallas")

    class Meta:
        db_table = "cotizacion_detalle_talla"
        verbose_name = "Cotización Detalle Talla"
        verbose_name_plural = "Cotizaciones Detalle Tallas"
    
    def __str__(self):
        return str(self.id)

class CotizacionServicioExtra(models.Model):
    cotizacion = models.ForeignKey(Cotizacion, on_delete=models.CASCADE, related_name="servicios_extras")
    nombre = models.CharField(max_length=150)
    monto = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    cantidad = models.PositiveIntegerField(default=1, verbose_name="cantidad")
    visible_en_factura = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "cotizacion_servicios_extras"
        verbose_name = "Cotización Servicio Extra"
        verbose_name_plural = "Cotizaciones Servicios Extras"

    def __str__(self):
        return str(self.id)

class Pedido(StatusLifecycleModel):
    # ``id`` y ``programacion_conf`` los usa la vista SQL ``pedido_parcialidades``
    # (``PedidoParcialidad``, EC-1048): alterarlos exige recrear la vista.
    class FormaPago(models.TextChoices):
        EFECTIVO = '01', '01 - EFECTIVO'
        TRANSFERENCIA = '03', '03 - TRANSFERENCIA'
        TARJETA = '04', '04 - TARJETA'

    class MetodoPago(models.TextChoices):
        PUE = 'PUE', 'PUE - PAGO EN UNA SOLA EXHIBICIÓN'
        PPD = 'PPD', 'PPD - PAGO EN PARCIALIDADES'
        NA = 'NA', 'N/A'

    class UsoCfdi(models.TextChoices):
        GO3 = 'G03', 'G03 - GASTOS EN GENERAL (OTROS)'
        GO1 = 'G01', 'G01 - ADQUISICIÓN DE MERCANCIAS'
        IO1 = 'I01', 'I01 - CONSTRUCCIONES'

    class Clasificacion(models.TextChoices):
        A = 'A', 'A - 2 a 5 días'
        B = 'B', 'B - 5 a 8 días'
        C = 'C', 'C - 5 a 15 días'
        D = 'D', 'D - 4 a 6 semanas'
        E = 'E', 'E - 6 a 8 semanas'
        F = 'F', 'F - 8 a 10 semanas'
        X = 'X', 'X - Solo para facturar'

    ESTATUS_BORRADOR = 1
    ESTATUS_POR_AUTORIZAR = 2
    ESTATUS_AUTORIZADA = 3
    ESTATUS_EN_PROCESO = 4
    ESTATUS_CANCELADO = 5
    CHOICES_ESTATUS = (
        (ESTATUS_BORRADOR, "BORRADOR"),
        (ESTATUS_POR_AUTORIZAR, "POR AUTORIZAR"),
        (ESTATUS_AUTORIZADA, "AUTORIZADA"),
        (ESTATUS_EN_PROCESO, "EN PROCESO"),
        (ESTATUS_CANCELADO, "CANCELADO"),
    )

    empresa = models.ForeignKey(Empresa, on_delete=models.PROTECT, related_name="pedidos")
    sucursal = models.ForeignKey(Sucursal, on_delete=models.PROTECT, related_name="pedidos")
    serie_folio = models.ForeignKey(SerieFolio, on_delete=models.PROTECT, related_name="pedidos", null=True, blank=True)
    folio = models.CharField(max_length=50, null=True, blank=True, db_index=True)
    folio_consecutivo = models.PositiveIntegerField(null=True, blank=True)
    cliente = models.ForeignKey(Cliente, on_delete=models.CASCADE, related_name="pedidos")
    cotizacion = models.ForeignKey(Cotizacion, on_delete=models.CASCADE, related_name="pedidos", null=True, blank=True)
    moneda = models.ForeignKey(Moneda, on_delete=models.CASCADE, related_name="pedidos")
    tipo_pedido = models.SmallIntegerField(default=1, choices=TIPO_PEDIDO_CHOICES)
    estatus = models.SmallIntegerField(default=1, choices=CHOICES_ESTATUS)
    # Origen
    recompra = models.BooleanField(default=False)
    chat_online = models.BooleanField(default=False)
    pedido_online = models.BooleanField(default=False)
    prospeccion = models.BooleanField(default=False)
    recomendacion = models.BooleanField(default=False)
    amazon = models.BooleanField(default=False)
    google = models.BooleanField(default=False)
    publicidad = models.BooleanField(default=False)
    mercado_libre = models.BooleanField(default=False)
    redes_sociales = models.BooleanField(default=False)
    otro = models.BooleanField(default=False)
    mailing = models.BooleanField(default=False)
    # Forma de pago y contacto para envio de facturas
    persona_pagos = models.CharField(max_length=100)
    correo_facturas = models.EmailField(max_length=150)
    telefono_pagos = models.CharField(max_length=20)
    oc = models.CharField(max_length=100, null=True, blank=True)
    forma_pago = models.CharField(max_length=5, choices=FormaPago.choices)
    metodo_pago = models.CharField(max_length=10, choices=MetodoPago.choices)
    uso_cfdi = models.CharField(max_length=10, choices=UsoCfdi.choices)
    cliente_razon_social = models.CharField(max_length=255, null=True, blank=True)
    cliente_nombre = models.CharField(max_length=150, null=True, blank=True)
    cliente_rfc = models.CharField(max_length=13, null=True, blank=True)
    cliente_regimen_fiscal = models.ForeignKey(SatRegimenFiscal, on_delete=models.PROTECT, related_name="pedidos", null=True, blank=True)
    cliente_direccion_fiscal = models.CharField(max_length=255, null=True, blank=True)
    cliente_colonia = models.CharField(max_length=120, null=True, blank=True)
    cliente_codigo_postal = models.CharField(max_length=10, null=True, blank=True)
    cliente_ciudad = models.CharField(max_length=120, null=True, blank=True)
    cliente_estado = models.CharField(max_length=120, null=True, blank=True)
    cliente_giro_empresarial = models.CharField(max_length=150, null=True, blank=True)
    # Condiciones de pago
    anticipo_total = models.BooleanField(default=False)
    anticipo_parcial = models.BooleanField(default=False)
    vendedor_autoriza = models.BooleanField(default=False)
    pago_antes_embarque = models.BooleanField(default=False)
    por_confirmar = models.BooleanField(default=False)
    otra_cantidad = models.BooleanField(default=False)
    monto = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    # Envio
    empaque_ecologico = models.BooleanField(default=False)
    embarque_parcial = models.BooleanField(default=False)
    comentarios_parcialidad = models.TextField(null=True, blank=True)
    destinatario = models.CharField(max_length=150, null=True, blank=True)
    empresa_envio = models.CharField(max_length=150, null=True, blank=True)
    telefono_envio = models.CharField(max_length=20, null=True, blank=True)
    celular_envio = models.CharField(max_length=20, null=True, blank=True)
    direccion_envio = models.CharField(max_length=255, null=True, blank=True)
    colonia_envio = models.CharField(max_length=120, null=True, blank=True)
    codigo_postal = models.CharField(max_length=10, null=True, blank=True)
    ciudad_envio = models.CharField(max_length=120, null=True, blank=True)
    estado_envio = models.CharField(max_length=120, null=True, blank=True)
    referencias = models.TextField(null=True, blank=True)
    # Servicios extra
    envio = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    programa_bordados = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    bordado_pantalones_extras = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    bordado_logotipo = models.BooleanField(default=False)
    serigrafia = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    reflejante = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    observaciones = models.TextField(null=True, blank=True)
    # Cargos adicionales
    flete = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    seguros = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    anticipo = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    subtotal = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    descuento_global = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    ieps = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    iva = models.IntegerField(default=16)
    gran_total = models.DecimalField(max_digits=10, decimal_places=2, default=0)

    # Programación de mesa de control (maquila): múltiples parcialidades.
    # Estructura: {"programaciones": [{"destino", "cantidad", "fecha", "usuario_id",
    # "usuario_nombre"}, ...]} -- fecha/usuario los sella el servidor, el cliente
    # solo manda destino/cantidad.
    # Solo editable desde ``PATCH /pedidos/{id}/programar/``; de solo lectura en el
    # resto de la API (incluido ``editar-mesa-control``).
    # La vista SQL ``pedido_parcialidades`` (``PedidoParcialidad``, EC-1048) lee esta
    # columna y ``id``: una migración que las altere, renombre o borre debe borrar la
    # vista antes y recrearla después (ver ``ventas.0067``).
    programacion_conf = models.JSONField(
        default=dict,
        blank=True,
        null=True,
        help_text="Programación de maquila con múltiples fechas y cantidades de entrega"
    )

    # Clasificación del pedido: solo editable desde mesa de control
    # Define los tiempos de entrega esperados
    clasificacion = models.CharField(
        max_length=1,
        choices=Clasificacion.choices,
        null=True,
        blank=True,
        db_index=True,
        help_text="Clasificación de tiempo de entrega: A=2-5d, B=5-8d, C=5-15d, D=4-6sem, E=6-8sem, F=8-10sem, X=Solo facturar"
    )
    # Lo llena ``POST /pedidos/{id}/cancelar/`` (#1118).
    motivo_cancelacion = models.CharField(max_length=500, null=True, blank=True)
    # Retención de mesa de control (``POST /pedidos/{id}/retener/`` y ``liberar/``):
    # congela el pedido sin cancelarlo; ``ventas/services/retencion_service.py``.
    retenido = models.BooleanField(default=False)
    motivo_retencion = models.CharField(max_length=500, blank=True, default="")
    fecha_retencion = models.DateTimeField(null=True, blank=True)
    retenido_por = models.ForeignKey(
        "usuarios.Usuario", on_delete=models.PROTECT, related_name="+", null=True, blank=True
    )

    activo = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True, null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True, null=True, blank=True)
    fecha_confirmacion = models.DateTimeField(null=True, blank=True)
    # Día (hora local) en que se asignó la ``clasificacion`` vigente: desde aquí
    # corre la entrega estimada (``rango_fecha_entrega``). Lo sella ``save()`` al
    # asignar o cambiar la clasificación; cambiar ``fecha_confirmacion`` no lo toca.
    fecha_clasificacion = models.DateField(null=True, blank=True)

    history = HistoricalRecords()

    class Meta:
        db_table = "pedidos"
        verbose_name = "Pedido"
        verbose_name_plural = "Pedidos"
        constraints = [
            models.UniqueConstraint(fields=["serie_folio", "folio"], name="uq_pedido_seriefolio_folio"),
            # #1957: dos series (de dos sucursales) no repiten folio en la empresa. Los pedidos
            # sin folio (``NULL`` o vacío) no chocan.
            models.UniqueConstraint(
                fields=["empresa", "folio"], condition=~models.Q(folio=""), name="uq_pedido_empresa_folio"),
        ]
        indexes = [
            # Índices del buscador global (``/api/v1/search/``). Son de EXPRESIÓN
            # sobre ``UPPER(col)``: en PostgreSQL Django compila ``istartswith``/
            # ``icontains`` como ``UPPER("col"::text) LIKE UPPER(%s)`` —no
            # ``ILIKE``—, y ni el btree de ``folio`` (``db_index=True``) ni su
            # ``_like`` sirven a ese predicado (verificado con EXPLAIN y
            # ``enable_seqscan = off``). Esos dos se conservan: son del campo y
            # sirven a los lookups exactos / sensibles a mayúsculas.
            #
            # - ``folio`` (CÓDIGO, prefijo): btree ``text_pattern_ops``.
            # - columnas snapshot del cliente (NOMBRE, subcadena): GIN trigram.
            #
            # Sólo existen en PostgreSQL: ver
            # ``nucleo.indices``.
            IndexSoloPostgres(
                OpClass(Upper("folio"), name="text_pattern_ops"),
                name="pedidos_folio_upper_like",
            ),
            GinIndexSoloPostgres(
                OpClass(Upper("cliente_nombre"), name="gin_trgm_ops"),
                name="pedidos_cli_nom_upper_trgm",
            ),
            GinIndexSoloPostgres(
                OpClass(Upper("cliente_razon_social"), name="gin_trgm_ops"),
                name="pedidos_cli_rs_upper_trgm",
            ),
        ]
    
    def __str__(self):
        return str(self.id)

    @classmethod
    def from_db(cls, db, field_names, values):
        obj = super().from_db(db, field_names, values)
        if "clasificacion" in field_names:
            obj._clasificacion_original = obj.clasificacion
        return obj

    def save(self, *args, **kwargs):
        self._exigir_cliente_de_la_empresa(kwargs.get("update_fields"))
        self._sellar_fecha_clasificacion(kwargs)
        super().save(*args, **kwargs)

    def _sellar_fecha_clasificacion(self, kwargs):
        """La entrega estimada se fija al clasificar: solo un cambio de
        ``clasificacion`` (o su alta) vuelve a sellar ``fecha_clasificacion``."""
        update_fields = kwargs.get("update_fields")
        if update_fields is not None and "clasificacion" not in update_fields:
            return
        original = getattr(self, "_clasificacion_original", None)
        if not self._state.adding and not hasattr(self, "_clasificacion_original"):
            return  # cargado sin ``clasificacion`` (``only``/``defer``): no se sabe si cambió
        if self.clasificacion == original and (self.fecha_clasificacion or not self.clasificacion):
            return
        self.fecha_clasificacion = timezone.localdate() if self.clasificacion else None
        self._clasificacion_original = self.clasificacion
        if update_fields is not None:
            kwargs["update_fields"] = {*update_fields, "fecha_clasificacion"}

    def _exigir_cliente_de_la_empresa(self, update_fields):
        """Última barrera (#1024): el cliente del pedido es de su misma empresa.

        Las altas por API ya lo validan en el serializer; esto cubre las rutas que
        no pasan por él (servicios, shell, scripts). Sin consulta extra cuando el
        cliente ya viene cargado; si no, una sola y sólo en el alta o cuando el
        ``save`` toca ``cliente``/``empresa``.
        """
        if not (self.cliente_id and self.empresa_id):
            return
        if update_fields is not None and not {"cliente", "cliente_id", "empresa", "empresa_id"} & set(update_fields):
            return
        if Pedido.cliente.is_cached(self):
            empresa_cliente = self.cliente.empresa_id
        elif self._state.adding or update_fields is not None:
            empresa_cliente = Cliente.objects.filter(pk=self.cliente_id).values_list("empresa_id", flat=True).first()
        else:
            return
        if empresa_cliente != self.empresa_id:
            from django.core.exceptions import ValidationError
            raise ValidationError({"cliente": "El cliente no pertenece a la empresa del pedido."})

class PedidoParcialidad(models.Model):
    """Una parcialidad de la programación de un pedido (EC-1048): un elemento de
    ``Pedido.programacion_conf.programaciones``, que NO tiene tabla propia. Modelo de
    sólo lectura sobre la vista SQL ``pedido_parcialidades`` (migración
    ``0067_pedido_parcialidades_vista``), que expande el arreglo JSON con
    ``jsonb_array_elements ... WITH ORDINALITY``. ``programar`` sigue escribiendo el
    JSON como siempre; la vista lo lee en cada consulta, así que nunca se desfasa.

    Misma regla que ``getProgramacionesValidas`` del front: sólo cuentan los
    elementos que son objeto, ``indice`` es la posición (desde 0) entre ellos y
    ``total_parcialidades`` cuántos son; ``comentarios`` ausente o no texto → ``""``.
    Un valor de tipo inesperado queda en ``NULL`` en lugar de romper la consulta.

    ``fecha`` sin desfase se toma como hora de México; una fecha inválida y una
    ``cantidad`` que no es número ni texto numérico quedan en NULL
    (``pedido_parcialidad_fecha``, misma migración).

    Depende de ``pedidos.id`` y ``pedidos.programacion_conf``: una migración que
    altere, renombre o borre esas columnas debe borrar ``pedido_parcialidades`` antes
    y recrearla después; si no, PostgreSQL rechaza el ``ALTER`` y falla el deploy.

    ``ultima_programacion``/``ultima_programacion_usuario``: la ``fecha`` más reciente
    del pedido y el usuario de esa parcialidad (la primera, si empatan), como
    ``getUltimaProgramacion`` del front. Son del pedido: se repiten en sus filas.
    """

    id = models.CharField(primary_key=True, max_length=40)  # "<pedido_id>-<indice>"
    pedido = models.ForeignKey(
        Pedido, on_delete=models.DO_NOTHING, db_constraint=False, related_name="+",
    )
    indice = models.IntegerField()
    total_parcialidades = models.IntegerField()
    destino = models.CharField(max_length=50, null=True)
    cantidad = models.BigIntegerField(null=True)
    comentarios = models.TextField()
    fecha = models.DateTimeField(null=True)
    usuario_nombre = models.TextField(null=True)
    ultima_programacion = models.DateTimeField(null=True)
    ultima_programacion_usuario = models.TextField(null=True)

    class Meta:
        managed = False
        db_table = "pedido_parcialidades"
        verbose_name = "Parcialidad de pedido"
        verbose_name_plural = "Parcialidades de pedido"

    def save(self, *args, **kwargs):
        raise NotImplementedError("PedidoParcialidad es de sólo lectura: se programa con PATCH /pedidos/{id}/programar/.")

    def delete(self, *args, **kwargs):
        raise NotImplementedError("PedidoParcialidad es de sólo lectura.")


class PedidoServicioExtra(models.Model):
    pedido = models.ForeignKey(Pedido, on_delete=models.CASCADE, related_name="servicios_extras")
    nombre = models.CharField(max_length=150)
    monto = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    cantidad = models.PositiveIntegerField(default=1, verbose_name="cantidad")
    visible_en_factura = models.BooleanField(default=True)
    # Claves SAT del concepto al facturarlo (#744). Vacías = las de servicio por
    # defecto (``finanzas.services.factura_service.SAT_SERVICIO_DEFECTO``).
    sat_prodserv = models.ForeignKey(
        "nucleo.SatClaveProdServ", on_delete=models.PROTECT, related_name="pedido_servicios_extras",
        null=True, blank=True,
    )
    sat_unidad = models.ForeignKey(
        "nucleo.SatClaveUnidad", on_delete=models.PROTECT, related_name="pedido_servicios_extras",
        null=True, blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "pedido_servicios_extras"
        verbose_name = "Pedido Servicio Extra"
        verbose_name_plural = "Pedidos Servicios Extras"

    def __str__(self):
        return str(self.id)
    
class PedidoDetalle(models.Model):
    pedido = models.ForeignKey(Pedido, on_delete=models.CASCADE, related_name="detalles")
    producto = models.ForeignKey(Producto, on_delete=models.PROTECT, related_name="detalles", null=True, blank=True)
    producto_nombre_externo = models.CharField(max_length=350, null=True, blank=True)
    color = models.ForeignKey(Color, on_delete=models.PROTECT, related_name="pedido_detalles", null=True, blank=True)
    # Categoría de la muestra, copiada de la cotización al autorizar: ya no se
    # deduce por el nombre de la línea, que mesa de control puede cambiar (#768).
    categoria_producto = models.ForeignKey(
        CategoriaProducto, on_delete=models.PROTECT, related_name="pedido_detalles", null=True, blank=True
    )
    direccion_envio_cliente = models.ForeignKey(
        DireccionCliente, on_delete=models.PROTECT, related_name="pedido_detalles", null=True, blank=True
    )
    precio_lista = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    precio_unitario = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    costo_unitario = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    subtotal_linea = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    class Meta:
        db_table = "pedido_detalle"
        verbose_name = "Pedido Detalle"
        verbose_name_plural = "Pedidos Detalle"

    def __str__(self):
        return str(self.id)

class PedidoDetalleTalla(models.Model):
    pedido_detalle = models.ForeignKey(PedidoDetalle, on_delete=models.CASCADE, related_name="tallas")
    talla = models.ForeignKey(Talla, on_delete=models.PROTECT, related_name="pedido_detalles_talla")
    cantidad = models.PositiveIntegerField(default=1)
    precio_unitario = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    subtotal_talla = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    lleva_bordado = models.BooleanField(default=False)
    bordado_config = models.JSONField(null=True, blank=True)
    lleva_reflejante = models.BooleanField(default=False)
    reflejante_config = models.JSONField(null=True, blank=True)
    lleva_corte_manga = models.BooleanField(default=False)
    corte_manga_config = models.JSONField(null=True, blank=True)
    lleva_cambio_talla = models.BooleanField(default=False)
    cambio_talla_config = models.JSONField(null=True, blank=True)
    requiere_produccion = models.BooleanField(default=False)
    variante = models.ForeignKey(ProductoVariante, on_delete=models.SET_NULL, null=True, blank=True, related_name="pedido_tallas")
    # Copia de ``catalogo.VarianteProductoProduccion.sku`` (SKU de producción
    # para una muestra, fuera del catálogo real) -- NO es FK a propósito: esa
    # variante vive en otra tabla por diseño (no es ``ProductoVariante``/
    # ``variante`` de arriba), y copiar el string es más simple/rápido que
    # unir contra ella en cada lectura. La pone mesa de control con un clic
    # (``PedidoViewSet.vincular_sku_muestra``); no toca ``producto_nombre_externo``.
    sku_muestra = models.CharField(max_length=50, null=True, blank=True)

    class Meta:
        db_table = "pedido_detalle_talla"
        verbose_name = "Pedido Detalle Talla"
        verbose_name_plural = "Pedidos Detalle Tallas"
    
    def __str__(self):
        return str(self.id)

class Entrega(models.Model):
    pedido = models.ForeignKey(Pedido, on_delete=models.CASCADE, related_name="entregas")

    class Meta:
        db_table = "entregas"
        verbose_name = "Entrega"
        verbose_name_plural = "Entregas"

    def __str__(self):
        return str(self.id)

class EntregaDetalle(models.Model):
    entrega = models.ForeignKey(Entrega, on_delete=models.CASCADE, related_name="detalles")
    pedido_detalle = models.ForeignKey(PedidoDetalle, on_delete=models.CASCADE, related_name="entregas")

    class Meta:
        db_table = "entrega_detalle"
        verbose_name = "Entrega Detalle"
        verbose_name_plural = "Entregas Detalles"

    def __str__(self):
        return str(self.id)

class Devolucion(models.Model):
    entrega = models.ForeignKey(Entrega, on_delete=models.CASCADE, related_name="devoluciones")
    pedido = models.ForeignKey(Pedido, on_delete=models.CASCADE, related_name="devoluciones")

    class Meta:
        db_table = "devoluciones"
        verbose_name = "Devolución"
        verbose_name_plural = "Devoluciones"
    
    def __str__(self):
        return str(self.id)

class DevolucionDetalle(models.Model):
    devolucion = models.ForeignKey(Devolucion, on_delete=models.CASCADE, related_name="detalles")
    entrega_detalle = models.ForeignKey(EntregaDetalle, on_delete=models.CASCADE, related_name="devoluciones")
    pedido_detalle = models.ForeignKey(PedidoDetalle, on_delete=models.CASCADE, related_name="devoluciones")

    class Meta:
        db_table = "devolucion_detalle"
        verbose_name = "Devolución Detalle"
        verbose_name_plural = "Devoluciones Detalle"
    
    def __str__(self):
        return str(self.id)

from decimal import Decimal

from django.conf import settings
from django.contrib.postgres.indexes import OpClass
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models.functions import Coalesce, Upper
from nucleo.cifrado import TextoCifradoField
from nucleo.indices import IndexSoloPostgres
from django.utils import timezone
from nucleo.models import StatusLifecycleModel
from simple_history.models import HistoricalRecords
import uuid


class CancelacionFinanzasMixin(models.Model):
    """Quién, cuándo y por qué se canceló el documento. Solo los escribe
    ``finanzas.services.cancelacion_auditoria.registrar_cancelacion``."""

    motivo_cancelacion = models.TextField(blank=True, default='')
    fecha_cancelacion = models.DateTimeField(null=True, blank=True)
    cancelado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )

    class Meta:
        abstract = True


class MetodoPago(models.TextChoices):
    EFECTIVO = 'Efectivo', 'Efectivo'
    TRANSFERENCIA = 'Transferencia', 'Transferencia'
    TARJETA = 'Tarjeta', 'Tarjeta'
    CHEQUE = 'Cheque', 'Cheque'

class MotivoCancelacionSat(models.TextChoices):
    """Motivos del SAT que el ERP ofrece al cancelar un CFDI de factura o REP (EC-806).

    El 01 (con relación) no se ofrece: el ERP no timbra el sustituto con relación 04. El 04
    (factura global) tampoco: el ERP no emite facturas globales.
    """
    ERRORES_SIN_RELACION = '02', 'Comprobante emitido con errores sin relación'
    NO_SE_LLEVO_A_CABO = '03', 'No se llevó a cabo la operación'

class CuentaContable(models.Model):
    class CuentaTipo(models.TextChoices):
        ACTIVO = 'Activo', 'Activo'
        PASIVO = 'Pasivo', 'Pasivo'
        CAPITAL = 'Capital', 'Capital'
        INGRESO = 'Ingreso', 'Ingreso'
        GASTO = 'Gasto', 'Gasto'
        COSTO = 'Costo', 'Costo'

    empresa = models.ForeignKey('nucleo.Empresa', on_delete=models.PROTECT, related_name="cuentas_contables")
    codigo = models.CharField(max_length=30, default="", blank=True)
    nombre = models.CharField(max_length=200, default="", blank=True)
    tipo = models.CharField(max_length=30, choices=CuentaTipo.choices, default=CuentaTipo.ACTIVO.value)
    nivel = models.IntegerField(default=1)
    cuenta_padre = models.ForeignKey("self", null=True, blank=True, on_delete=models.PROTECT)
    acepta_movimientos = models.BooleanField(default=True)
    activo = models.BooleanField(default=True)

    class Meta:
        db_table = "cuentas_contables"
        verbose_name = "Cuenta Contable"
        verbose_name_plural = "Cuentas Contables"
        constraints = [
            # El código identifica a la cuenta dentro de su empresa. La condición
            # deja fuera el código en blanco: el campo nace con ``default=""`` y
            # ``blank=True``, así que sin ella una segunda cuenta sin código sería
            # imposible y ``codigo`` quedaría obligatorio de hecho.
            models.UniqueConstraint(
                fields=("empresa", "codigo"),
                condition=~models.Q(codigo=""),
                name="uq_cuenta_contable_empresa_codigo",
            ),
        ]

    def __str__(self):
        return f"{self.codigo} - {self.nombre}"

class CentroCosto(models.Model):
    empresa = models.ForeignKey('nucleo.Empresa', on_delete=models.PROTECT, related_name="centro_costos")
    codigo = models.CharField(max_length=30, default="", blank=True)
    nombre = models.CharField(max_length=200, default="", blank=True)
    descripcion = models.TextField(null=True, blank=True)
    activo = models.BooleanField(default=True)

    class Meta:
        db_table = "centros_costo"
        verbose_name = "Centro de Costo"
        verbose_name_plural = "Centros de Costo"
        constraints = [
            # El código identifica al centro de costo ACTIVO dentro de su empresa.
            # La condición deja fuera dos casos:
            #   - el código en blanco, porque el campo nace con ``default=""`` y
            #     ``blank=True``: sin esto un segundo centro sin código sería
            #     imposible y ``codigo`` quedaría obligatorio de hecho;
            #   - las filas dadas de baja, porque el borrado del catálogo es
            #     lógico: una baja conserva su fila, y sin esto se quedaría con el
            #     código secuestrado para siempre. Un código que libera una baja
            #     se puede volver a usar, y ambas filas conviven.
            models.UniqueConstraint(
                fields=("empresa", "codigo"),
                condition=~models.Q(codigo="") & models.Q(activo=True),
                name="uq_centro_costo_empresa_codigo",
            ),
        ]
    
    def __str__(self):
        return f"{self.codigo} - {self.nombre}"


class ConceptoContable(models.TextChoices):
    """Los papeles que juega una cuenta en un asiento automático.

    El asiento declara *conceptos*, no cuentas: cada empresa decide con qué
    cuenta de su catálogo responde a cada concepto (``ConfiguracionContable``).
    Antes se elegía "la primera cuenta activa del tipo X por código", que podía
    mandar el cargo de clientes a Caja y el IVA a cualquier pasivo.

    Incluye desde ahora los conceptos de los documentos que aún no se
    contabilizan, para no migrar el enum cada vez que entre uno.
    """

    # Ventas y clientes
    CLIENTES = 'Clientes', 'Clientes (cuentas por cobrar)'
    INGRESO_VENTAS = 'IngresoVentas', 'Ingresos por ventas'
    DESCUENTO_VENTAS = 'DescuentoSobreVentas', 'Descuentos sobre ventas'
    DEVOLUCIONES_VENTAS = 'DevolucionesSobreVentas', 'Devoluciones y rebajas sobre ventas'
    IVA_TRASLADADO = 'IvaTrasladado', 'IVA trasladado'
    # Fluctuación cambiaria (EC-585): cobro en moneda extranjera a otro tipo de cambio que la factura.
    UTILIDAD_CAMBIARIA = 'UtilidadCambiaria', 'Utilidad cambiaria'
    PERDIDA_CAMBIARIA = 'PerdidaCambiaria', 'Pérdida cambiaria'
    # Compras y proveedores
    PROVEEDORES = 'Proveedores', 'Proveedores (cuentas por pagar)'
    COMPRAS_INVENTARIO = 'ComprasInventario', 'Compras / inventario'
    GASTOS_COMPRA = 'GastosCompra', 'Gastos por compras'
    DESCUENTO_COMPRAS = 'DescuentoSobreCompras', 'Descuentos sobre compras'
    IVA_ACREDITABLE = 'IvaAcreditable', 'IVA acreditable'
    # Tesorería
    BANCOS = 'Bancos', 'Bancos (cuenta por omisión)'
    CONTRAPARTIDA_MB_CARGO = 'ContrapartidaMovimientoCargo', 'Contrapartida de retiro sin documento'
    CONTRAPARTIDA_MB_ABONO = 'ContrapartidaMovimientoAbono', 'Contrapartida de depósito sin documento'
    # Nómina
    PERCEPCION_NOMINA = 'PercepcionNomina', 'Percepción de nómina'
    DEDUCCION_NOMINA = 'DeduccionNomina', 'Deducción de nómina'
    NOMINA_POR_PAGAR = 'NominaPorPagar', 'Nómina por pagar'


class ConfiguracionContable(models.Model):
    """Concepto contable -> cuenta, una fila por concepto y empresa."""

    empresa = models.ForeignKey(
        'nucleo.Empresa', on_delete=models.PROTECT, related_name="configuraciones_contables"
    )
    concepto = models.CharField(max_length=40, choices=ConceptoContable.choices)
    # Subclave DENTRO del concepto: el ``codigo`` de ``NominaDetalle``, para
    # mandar cada percepción o deducción a su cuenta. "" es la regla por
    # omisión del concepto, y es a la que se cae cuando la clave no está dada
    # de alta; para los demás conceptos siempre va vacía.
    clave = models.CharField(max_length=30, default="", blank=True)
    cuenta_contable = models.ForeignKey(
        CuentaContable, on_delete=models.PROTECT, related_name="configuraciones_contables"
    )
    centro_costo = models.ForeignKey(
        CentroCosto, on_delete=models.SET_NULL, related_name="configuraciones_contables",
        null=True, blank=True,
    )
    descripcion = models.CharField(max_length=200, default="", blank=True)
    activo = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False, null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True, null=True, blank=True)

    class Meta:
        db_table = "configuraciones_contables"
        verbose_name = "Configuración Contable"
        verbose_name_plural = "Configuraciones Contables"
        constraints = [
            # Un concepto resuelve a UNA cuenta. Igual que en ``CentroCosto``,
            # la condición deja fuera las bajas para que una fila dada de baja
            # no secuestre el concepto para siempre.
            models.UniqueConstraint(
                fields=("empresa", "concepto", "clave"),
                condition=models.Q(activo=True),
                name="uq_config_contable_empresa_concepto_clave",
            ),
        ]
        indexes = [models.Index(fields=["empresa", "concepto"])]

    def __str__(self):
        return f"{self.get_concepto_display()} -> {self.cuenta_contable_id}"


class ParametrosContabilidad(models.Model):
    """Interruptores de contabilización de una empresa.

    Sembrar el catálogo y encender la contabilización son actos distintos: se
    puede configurar y revisar el plan en producción con la generación
    apagada, y encenderla sólo cuando contabilidad valide los asientos.
    """

    empresa = models.OneToOneField(
        'nucleo.Empresa', on_delete=models.CASCADE, related_name="parametros_contabilidad"
    )
    # Nace apagada a propósito: el motor puede estar desplegado sin efecto.
    contabilizacion_automatica = models.BooleanField(default=False)
    # Evita que editar un documento viejo genere un asiento retroactivo en un
    # periodo ya entregado. Nulo = sin piso.
    fecha_inicio_contabilizacion = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False, null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True, null=True, blank=True)

    class Meta:
        db_table = "parametros_contabilidad"
        verbose_name = "Parámetros de Contabilidad"
        verbose_name_plural = "Parámetros de Contabilidad"

    def __str__(self):
        estado = "activa" if self.contabilizacion_automatica else "apagada"
        return f"Contabilización {estado} (empresa {self.empresa_id})"


class Poliza(CancelacionFinanzasMixin, models.Model):
    class PolizaTipo(models.TextChoices):
        DIARIO = 'Diario', 'Diario'
        INGRESO = 'Ingreso', 'Ingreso'
        EGRESO = 'Egreso', 'Egreso'
        AJUSTE = 'Ajuste', 'Ajuste'

    class PolizaStatus(models.TextChoices):
        BORRADOR = 'Borrador', 'Borrador'
        CONTABILIZADA = 'Contabilizada', 'Contabilizada'
        CANCELADA = 'Cancelada', 'Cancelada'

    empresa = models.ForeignKey('nucleo.Empresa', on_delete=models.PROTECT, related_name="polizas")
    sucursal = models.ForeignKey('nucleo.Sucursal', on_delete=models.PROTECT, related_name="polizas")
    # SET_NULL, no CASCADE: el centro de costo es una referencia de la póliza, no
    # su documento padre. Con CASCADE, borrar un centro --por el admin o por una
    # consulta directa, fuera de la baja lógica del catálogo-- se llevaba las
    # pólizas que lo usaban, contabilizadas incluidas. Mismo criterio que la
    # migración 0008 aplicó a PolizaDetalle.centro_costo.
    centro_costo = models.ForeignKey('finanzas.CentroCosto', on_delete=models.SET_NULL, related_name="polizas", null=True, blank=True)
    folio = models.CharField(max_length=30, null=True, blank=True)
    folio_consecutivo = models.PositiveIntegerField(null=True, blank=True)
    tipo = models.CharField(max_length=30, choices=PolizaTipo.choices, default=PolizaTipo.DIARIO.value)
    # Fecha CONTABLE: la del documento que origina el asiento, no la de captura.
    # Con ``auto_now`` se reescribía en cada save(); con ``auto_now_add`` tampoco
    # se podía fijar --toda póliza quedaba fechada el día en que se creó--, así
    # que una factura de ayer contabilizada hoy caía en el periodo equivocado.
    fecha = models.DateField(default=timezone.localdate, null=True, blank=True)
    concepto = models.CharField(max_length=200, null=True, blank=True)
    estatus = models.CharField(max_length=30, choices=PolizaStatus.choices, default=PolizaStatus.BORRADOR.value)
    usuario_creacion = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="polizas", null=True, blank=True)
    # Contrapóliza: la que revierte a ``poliza_reversa_de`` invirtiendo cargos y
    # abonos. PROTECT para que no se pueda borrar el original dejando viva su
    # reversa, y único parcial para que un asiento no se revierta dos veces.
    poliza_reversa_de = models.ForeignKey(
        "self", on_delete=models.PROTECT, related_name="reversas", null=True, blank=True
    )
    # Documento que originó la póliza automática (p. ej. "Factura", 15). Con
    # el único de abajo, un documento no puede tener dos pólizas.
    origen_tipo = models.CharField(max_length=30, null=True, blank=True)
    origen_id = models.PositiveIntegerField(null=True, blank=True)
    activo = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False, null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True, null=True, blank=True)

    class Meta:
        db_table = "polizas"
        verbose_name = "Poliza"
        verbose_name_plural = "Pólizas"
        indexes = [
            models.Index(fields=["empresa", "fecha"], name="ix_poliza_empresa_fecha"),
            # Póliza de un documento (factura, pago...): la buscan los reportes de inventario por renglón.
            models.Index(fields=["origen_tipo", "origen_id"], name="ix_poliza_origen"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=("empresa", "origen_tipo", "origen_id"),
                condition=models.Q(origen_tipo__isnull=False, poliza_reversa_de__isnull=True),
                name="uq_poliza_empresa_origen",
            ),
            models.UniqueConstraint(
                fields=("poliza_reversa_de",),
                condition=models.Q(poliza_reversa_de__isnull=False),
                name="uq_poliza_reversa_de",
            ),
            # #1573: el folio identifica la póliza dentro de su empresa (como
            # ``uq_cobro_empresa_folio``). Sin folio (``NULL``) no choca.
            models.UniqueConstraint(fields=("empresa", "folio"), name="uq_poliza_empresa_folio"),
        ]

    def __str__(self):
        # ``folio`` es nullable y el POST manual de pólizas no lo exige, así que
        # devolverlo a secas reventaba con TypeError en el admin y en los logs.
        return self.folio or f"Póliza {self.pk}"

class Factura(CancelacionFinanzasMixin, StatusLifecycleModel):
    class FacturaStatus(models.TextChoices):
        BORRADOR = 'Borrador', 'Borrador'
        EMITIDA = 'Emitida', 'Emitida'
        CANCELADA = 'Cancelada', 'Cancelada'
        
    empresa = models.ForeignKey('nucleo.Empresa', on_delete=models.PROTECT, related_name="facturas")
    sucursal = models.ForeignKey('nucleo.Sucursal', on_delete=models.PROTECT, related_name="facturas")
    cliente = models.ForeignKey('terceros.Cliente', on_delete=models.PROTECT, related_name="facturas")
    pedido = models.ForeignKey('ventas.Pedido', on_delete=models.CASCADE, related_name="facturas", null=True, blank=True)
    serie_folio = models.ForeignKey('nucleo.SerieFolio', on_delete=models.PROTECT, related_name="facturas", null=True, blank=True)
    moneda = models.ForeignKey('nucleo.Moneda', on_delete=models.PROTECT, related_name="facturas")
    fecha_emision = models.DateField(default=timezone.localdate)
    fecha_vencimiento = models.DateField(null=True, blank=True)
    folio = models.CharField(max_length=30, null=True, blank=True)
    subtotal = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    descuento = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    impuestos = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    estatus = models.CharField(max_length=30, choices=FacturaStatus.choices, default=FacturaStatus.BORRADOR)
    observaciones = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # CFDI timbrado con Facturama (``POST /facturas/{id}/timbrar/``).
    cfdi_uuid = models.CharField(max_length=36, null=True, blank=True, unique=True)
    facturama_id = models.CharField(max_length=60, null=True, blank=True)
    cfdi_fecha_timbrado = models.DateTimeField(null=True, blank=True)
    # Facturama no confirmó el timbrado: no se reintenta hasta revisarlo y desmarcarlo (admin).
    cfdi_pendiente = models.BooleanField(default=False)
    # Cuándo se reservó el timbrado: la ventana de ``conciliar-cfdi/`` se mide desde aquí (#901).
    cfdi_pendiente_desde = models.DateTimeField(null=True, blank=True)
    # CFDI ya cancelado ante el SAT; se guarda aparte de la cancelación en el ERP (#554).
    cfdi_cancelado = models.BooleanField(default=False)
    # Cancelación solicitada; falta que el receptor la acepte (#565).
    cfdi_cancelacion_solicitada = models.BooleanField(default=False)
    # Motivo SAT de la última solicitud de cancelación (EC-806). Mientras está solicitada,
    # el reintento reenvía este mismo motivo.
    cfdi_cancelacion_motivo = models.CharField(
        max_length=2, choices=MotivoCancelacionSat.choices, null=True, blank=True
    )
    # Reserva de la cancelación ante el SAT (EC-806), como ``cfdi_pendiente_desde`` del timbrado:
    # se fija antes de llamar a Facturama y se limpia con una respuesta definitiva. Sin respuesta
    # se queda: el motivo sigue fijo y otro intento espera la ventana de ``conciliar-cfdi/``.
    cfdi_cancelacion_en_curso_desde = models.DateTimeField(null=True, blank=True)
    # Pesos por unidad de ``moneda`` (EC-581). Obligatorio para emitir o timbrar si no es MXN.
    tipo_cambio = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)

    history = HistoricalRecords()

    def tipo_cambio_mxn(self):
        """Pesos por unidad: ``1`` en MXN; si no, el capturado (``None`` si falta)."""
        if (self.moneda.codigo_iso or "").upper() == "MXN":
            return Decimal("1")
        return self.tipo_cambio

    class Meta:
        db_table = "facturas"
        verbose_name = "Factura"
        verbose_name_plural = "Facturas"
        indexes = [
            # Buscador global (``/api/v1/search/``): ``folio__istartswith`` se
            # compila como ``UPPER("folio"::text) LIKE UPPER(%s)``, que sólo un
            # índice de expresión sobre ``UPPER(folio)`` puede servir. Mismo
            # patrón que ``ventas.Pedido`` (ver ``nucleo/api/search.py``). Sólo
            # existe en PostgreSQL: ver
            # ``nucleo.indices``.
            IndexSoloPostgres(
                OpClass(Upper("folio"), name="text_pattern_ops"),
                name="facturas_folio_upper_like",
            ),
        ]
    
    def __str__(self):
        return str(self.id)

    @property
    def cancelada_o_en_cancelacion(self):
        """Cancelada o con la cancelación ante el SAT en curso: no admite nota ni REP (#614, #733).

        En curso incluye la reserva de ``cancelar/`` (EC-806): la llamada a Facturama en vuelo o
        un intento sin respuesta, tras el cual el CFDI pudo quedar cancelado.
        """
        return (
            self.estatus == Factura.FacturaStatus.CANCELADA
            or self.cfdi_cancelado
            or self.cfdi_cancelacion_solicitada
            or self.cfdi_cancelacion_en_curso_desde is not None
        )

    # Tiene (o pudo tener, si el timbrado no se confirmó) un CFDI que el SAT no ha cancelado:
    # el pedido ya no cambia el método ni la forma de pago que ese CFDI lleva (#1886). La misma
    # regla que ``NotaCredito.Q_CFDI_VIGENTE``.
    Q_CFDI_VIGENTE = (models.Q(cfdi_uuid__isnull=False) | models.Q(cfdi_pendiente=True)) & models.Q(cfdi_cancelado=False)

class FacturaDetalle(models.Model):
    factura = models.ForeignKey(Factura, on_delete=models.CASCADE, related_name="factura_detalles")
    # Un renglón es de piezas (``pedido_detalle`` + talla + ``producto``) o de un
    # servicio extra del pedido (``pedido_servicio_extra``, sin producto) (#744).
    pedido_detalle = models.ForeignKey(
        'ventas.PedidoDetalle', on_delete=models.PROTECT, related_name="factura_detalles", null=True, blank=True
    )
    pedido_servicio_extra = models.ForeignKey(
        'ventas.PedidoServicioExtra', on_delete=models.PROTECT, related_name="factura_detalles",
        null=True, blank=True,
    )
    # Talla exacta que se factura: un pedido se factura en parcialidades, por
    # piezas de cada talla. Nulo solo en renglones anteriores a la facturación
    # parcial, que facturaban el renglón del pedido sin distinguir talla.
    pedido_detalle_talla = models.ForeignKey(
        'ventas.PedidoDetalleTalla',
        on_delete=models.PROTECT,
        related_name="factura_detalles",
        null=True,
        blank=True,
    )
    producto = models.ForeignKey(
        'catalogo.Producto', on_delete=models.PROTECT, related_name="factura_detalles", null=True, blank=True
    )

    cantidad = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    precio_unitario = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    descuento = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    # Tasa de IVA (en %) con la que se calculó ``impuesto``. Se congela en el
    # renglón porque el timbrado del CFDI la necesita por concepto.
    porcentaje_impuesto = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    impuesto = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    subtotal = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    
    class Meta:
        db_table = "factura_detalle"
        verbose_name = "Factura Detalle"
        verbose_name_plural = "Renglones de factura"
    
    def __str__(self):
        return str(self.id)

class FacturaProveedor(CancelacionFinanzasMixin, models.Model):
    class FacturaProveedorStatus(models.TextChoices):
        BORRADOR = 'Borrador', 'Borrador'
        REGISTRADA = 'Registrada', 'Registrada'
        CANCELADA = 'Cancelada', 'Cancelada'

    empresa = models.ForeignKey('nucleo.Empresa', on_delete=models.PROTECT, related_name="facturas_proveedores")
    sucursal = models.ForeignKey('nucleo.Sucursal', on_delete=models.PROTECT, related_name="facturas_proveedores")
    proveedor = models.ForeignKey('terceros.Proveedor', on_delete=models.PROTECT, related_name="facturas_proveedores")
    # Sin OC cuando es la factura de maquila de una SM.
    oc = models.ForeignKey('compras.OrdenCompra', on_delete=models.PROTECT, related_name="facturas_proveedores",
                           null=True, blank=True)
    salida_maquila = models.ForeignKey('produccion.SalidaMaquila', on_delete=models.PROTECT, null=True, blank=True,
                                       related_name="facturas_proveedores")
    recepcion = models.ForeignKey('compras.Recepcion', on_delete=models.PROTECT, related_name="facturas_proveedores")
    moneda = models.ForeignKey('nucleo.Moneda', on_delete=models.PROTECT, related_name="facturas_proveedores")
    # Pesos por unidad de ``moneda`` (#1854), como ``Factura.tipo_cambio``: el capturado, el
    # del DOF o el de su OC (``services.factura_proveedor_tipo_cambio``). ``null`` en MXN
    # (vale 1) y en las facturas anteriores a #1854.
    tipo_cambio = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    fecha_emision = models.DateField(default=timezone.localdate)
    fecha_vencimiento = models.DateField(null=True, blank=True)
    folio = models.CharField(max_length=30, null=True, blank=True)
    subtotal = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    descuento = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    impuestos = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    estatus = models.CharField(
        max_length=30,
        choices=FacturaProveedorStatus.choices,
        default=FacturaProveedorStatus.BORRADOR,
    )
    observaciones = models.TextField(null=True, blank=True)
    # PDF de la factura del proveedor (EC-397), guardado como bytes en la
    # propia fila: nada de almacenamiento de archivos en disco, que en
    # serverless (Vercel) es efímero y que habría que reconfigurar otra vez
    # al migrar a Oracle OCI. Es un documento chico (una factura), así que
    # vive bien en la base de datos sin necesitar un bucket.
    pdf_adjunto = models.BinaryField(null=True, blank=True)
    pdf_adjunto_nombre = models.CharField(max_length=255, null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False, null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True, null=True, blank=True)
    activo = models.BooleanField(default=True)

    class Meta:
        db_table = "facturas_proveedor"
        verbose_name = "Factura Proveedor"
        verbose_name_plural = "Facturas de proveedor"
    
    def __str__(self):
        return str(self.id)

class FacturaProveedorDetalle(models.Model):
    factura_proveedor = models.ForeignKey(FacturaProveedor, on_delete=models.CASCADE, related_name="factura_proveedor_detalles")
    # Nulos solo en la factura de maquila de una SM (#1242): no hay OC, la SM de
    # OB/OR no tiene renglones de recepción ni producto. La API los sigue exigiendo.
    oc_detalle = models.ForeignKey('compras.OrdenCompraDetalle', on_delete=models.PROTECT, related_name="factura_proveedor_detalles",
                                   null=True, blank=True)
    recepcion_detalle = models.ForeignKey('compras.RecepcionDetalle', on_delete=models.PROTECT, related_name="factura_proveedor_detalles",
                                          null=True, blank=True)
    producto = models.ForeignKey('catalogo.Producto', on_delete=models.PROTECT, related_name="factura_proveedor_detalles",
                                 null=True, blank=True)
    salida_maquila_detalle = models.ForeignKey('produccion.SalidaMaquilaDetalle', on_delete=models.PROTECT,
                                               related_name="factura_proveedor_detalles", null=True, blank=True)
    descripcion = models.CharField(max_length=255, blank=True, default="")
    cantidad = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    precio_unitario = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    descuento = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    impuesto = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    subtotal = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=18, decimal_places=2, default=0)

    class Meta:
        db_table = "factura_proveedor_detalle"
        verbose_name = "Factura Proveedor Detalle"
        verbose_name_plural = "Renglones de factura de proveedor"

    def __str__(self):
        return str(self.id)

class Banco(models.Model):
    empresa = models.ForeignKey('nucleo.Empresa', on_delete=models.PROTECT, related_name="bancos")
    nombre = models.CharField(max_length=150, null=True, blank=True)
    codigo = models.CharField(max_length=20, null=True, blank=True)
    swift = models.CharField(max_length=20, null=True, blank=True)
    observaciones = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False, null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True, null=True, blank=True)
    activo = models.BooleanField(default=True)

    class Meta:
        db_table = "bancos"
        verbose_name = "Banco"
        verbose_name_plural = "Bancos"

    def __str__(self):
        # ``nombre`` admite null en la base (bancos dados de alta vacíos, #1609): un
        # ``__str__`` que devuelve ``None`` truena en el admin, la auditoría y cualquier
        # ``f"{banco}"``.
        return self.nombre or self.codigo or (f"Banco {self.pk}" if self.pk else "Banco")

class CuentaBancaria(models.Model):
    empresa = models.ForeignKey('nucleo.Empresa', on_delete=models.PROTECT, related_name="cuentas_bancarias")
    banco = models.ForeignKey(Banco, on_delete=models.PROTECT, related_name="cuentas_bancarias")
    moneda = models.ForeignKey('nucleo.Moneda', on_delete=models.PROTECT, related_name="cuentas_bancarias")
    alias = models.CharField(max_length=100, null=True, blank=True)
    titular = models.CharField(max_length=150, null=True, blank=True)
    sucursal_bancaria = models.CharField(max_length=150, null=True, blank=True)
    numero_cuenta = models.CharField(max_length=30, null=True, blank=True)
    clabe = models.CharField(max_length=30, null=True, blank=True)
    numero_cliente = models.CharField(max_length=30, null=True, blank=True)
    convenio = models.CharField(max_length=50, null=True, blank=True)
    # Cada cuenta de banco se asienta en su propia cuenta contable, así que no
    # basta el concepto ``BANCOS`` de la configuración: ese queda de respaldo
    # para quien sólo maneja una.
    cuenta_contable = models.ForeignKey(
        CuentaContable, on_delete=models.PROTECT, related_name="cuentas_bancarias",
        null=True, blank=True,
    )
    fecha_apertura = models.DateField(default=timezone.localdate, null=True, blank=True)
    saldo_actual = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    observaciones = models.TextField(null=True, blank=True)

    # proximamente Open Banking ---
    api_provider = models.CharField(max_length=50, null=True, blank=True)
    # #850: cifrados en reposo (``nucleo.cifrado``); la API y el admin no los exponen.
    # Cada instancia que los carga los descifra. Mientras Open Banking no se use
    # (tokens nulos) los listados no los difieren: ``.defer()`` costaría ~5 µs por
    # fila sin ahorrar nada. Cuando se pueblen, los que traen la cuenta por
    # ``select_related`` (cobros, pagos, movimientos, conciliaciones) deben diferir
    # ``cuenta_bancaria__token`` y ``cuenta_bancaria__refresh_token``: ~37 µs menos
    # por fila (medido en EC-1025).
    token = TextoCifradoField(null=True, blank=True)
    refresh_token = TextoCifradoField(null=True, blank=True)
    ultima_sincronizacion = models.DateTimeField(null=True, blank=True)
    # ---

    created_at = models.DateTimeField(default=timezone.now, editable=False, null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True, null=True, blank=True)
    activo = models.BooleanField(default=True)

    class Meta:
        db_table = "cuentas_bancarias"
        verbose_name = "Cuenta Bancaria"
        verbose_name_plural = "Cuentas Bancarias"

    MENSAJE_MONEDA_FIJA = (
        "La cuenta ya tiene cobros, pagos o movimientos bancarios: su moneda no se puede "
        "cambiar. Da de alta otra cuenta en la nueva moneda."
    )

    def __str__(self):
        return str(self.id)

    def tiene_operaciones(self):
        """Cobros, pagos o movimientos bancarios en cualquier estatus. Tres ``EXISTS``."""
        return self.cobros.exists() or self.pagos.exists() or self.movimientos_bancarios.exists()

    def exigir_moneda_sin_cambio(self, moneda_id):
        """#1552: con operaciones la moneda queda fija. Saldo, pagos y el resumen de cobros
        se leen en la moneda de la cuenta: cambiarla los pasaba a otra moneda sin convertir."""
        if self.pk and moneda_id != self.moneda_id and self.tiene_operaciones():
            raise ValidationError({"moneda": self.MENSAJE_MONEDA_FIJA})

    def clean(self):
        # El admin (``full_clean``) aplica la misma regla que la API.
        super().clean()
        if self.pk:
            guardada = type(self).objects.filter(pk=self.pk).values_list("moneda_id", flat=True).first()
            if guardada is not None and guardada != self.moneda_id:
                type(self)(pk=self.pk, moneda_id=guardada).exigir_moneda_sin_cambio(self.moneda_id)

class CuentaPorCobrar(models.Model):
    class EstatusCxC(models.TextChoices):
        PENDIENTE = 'Pendiente', 'Pendiente'
        PARCIAL = 'Parcial', 'Parcial'
        PAGADA = 'Pagada', 'Pagada'
        CANCELADA = 'Cancelada', 'Cancelada'

    class MotivoNoCobrable(models.TextChoices):
        """Por qué una CxC no admite cobros (#1328), en el orden en que se evalúa."""
        CXC_CANCELADA = 'CXC_CANCELADA', 'CxC cancelada'
        FACTURA_CANCELADA = 'FACTURA_CANCELADA', 'Factura cancelada'
        CFDI_CANCELADO = 'CFDI_CANCELADO', 'CFDI cancelado ante el SAT'
        CANCELACION_SOLICITADA = 'CANCELACION_SOLICITADA', 'Cancelación del CFDI solicitada ante el SAT'
        CANCELACION_EN_CURSO = 'CANCELACION_EN_CURSO', 'Cancelación del CFDI en curso'
        CFDI_PENDIENTE = 'CFDI_PENDIENTE', 'CFDI pendiente de timbrar'
        SALDO_CERO = 'SALDO_CERO', 'Sin saldo por cobrar'

    # Fase 1 CxC (1.9): PROTECT como el resto de documentos de finanzas; borrar una empresa
    # nunca se lleva sus CxC (su factura ya es PROTECT).
    empresa = models.ForeignKey('nucleo.Empresa', on_delete=models.PROTECT, related_name="cuentas_por_cobrar", null=True, blank=True)
    cliente = models.ForeignKey('terceros.Cliente', on_delete=models.PROTECT, related_name="cuentas_por_cobrar")
    factura = models.ForeignKey(Factura, on_delete=models.PROTECT, related_name="cuentas_por_cobrar")
    fecha_emision = models.DateField(default=timezone.localdate)
    fecha_vencimiento = models.DateField(null=True, blank=True)
    total = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    saldo = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    estatus = models.CharField(max_length=30, choices=EstatusCxC.choices, default=EstatusCxC.PENDIENTE)
    referencia = models.CharField(max_length=100, null=True, blank=True)
    fecha_ultimo_pago = models.DateField(null=True, blank=True)
    observaciones = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "cuentas_por_cobrar"
        verbose_name = "Cuenta Por Cobrar"
        verbose_name_plural = "Cuentas Por Cobrar"
        constraints = [
            models.UniqueConstraint(fields=["factura"], name="uq_cxc_factura"),
            # Fase 1 CxC (1.9): la regla de ``integridad_cxc`` (saldo = max(0, total - cobros - notas)),
            # que los servicios ya respetan, también en la BD.
            models.CheckConstraint(
                condition=models.Q(saldo__gte=0, saldo__lte=models.F("total")),
                name="ck_cxc_saldo_entre_0_y_total",
                violation_error_message="El saldo de la cuenta por cobrar debe estar entre 0 y su total.",
            ),
        ]

    def __str__(self):
        return str(self.id)

    MENSAJE_TOTAL_DE_LA_FACTURA = "El total de la cuenta por cobrar debe ser el de su factura."

    def clean(self):
        """#1637: el total de una CxC es el de su factura; el listado lo muestra junto a
        sus importes. Un ``CheckConstraint`` no cruza tablas: lo copian los dos caminos
        que crean CxC (``FacturaEmisionService`` y ``registrar-pendiente-cobro``) y la API
        no deja editar ninguno de los dos totales. El admin (``full_clean``) aplica la
        misma regla al dar de alta una CxC o al cambiar su total o su factura; editar
        otro campo de una fila antigua que no cuadre no exige corregirla antes."""
        super().clean()
        if not self.factura_id:
            return
        if self.pk is not None:
            guardada = type(self).objects.filter(pk=self.pk).values_list("total", "factura_id").first()
            if guardada == (self.total, self.factura_id):
                return
        if self.total != self.factura.total:
            raise ValidationError({"total": self.MENSAJE_TOTAL_DE_LA_FACTURA})

    # ``empresa`` es NULL-able: las CxC antiguas no la cargan y son de la empresa
    # de su factura. Esta regla vive sólo aquí (EC-846): la propiedad para una
    # instancia cargada y el ``Q`` para filtrar querysets.

    @property
    def empresa_efectiva_id(self):
        """Empresa de la CxC: la suya o, si es null, la de su factura.

        Sólo toca ``factura`` cuando ``empresa_id`` es null; quien la use en un
        bucle debe traer la factura con ``select_related``.
        """
        return self.empresa_id or self.factura.empresa_id

    def admite_cobro_de_la_empresa(self, empresa_id):
        """EC-1111: la CxC entra en un cobro de ``empresa_id`` sólo si ella (efectiva) Y
        su factura son de esa empresa. Única definición de la regla: la usan las líneas
        del cobro por API, ``CobroService.aplicar_cobro`` y el inline del admin. Toca
        ``factura``: quien la use en un bucle debe traerla con ``select_related``."""
        return self.empresa_efectiva_id == empresa_id and self.factura.empresa_id == empresa_id

    @staticmethod
    def mensaje_otra_empresa(cxc_id):
        """El 400 de ``admite_cobro_de_la_empresa`` (EC-1111), el mismo en todos los caminos:
        nombra la línea por su CxC, nunca con datos (folio, UUID) de la otra empresa."""
        return f"La CxC {cxc_id} no pertenece a la misma empresa que el cobro."

    @staticmethod
    def q_de_la_empresa(empresa):
        """Filtro de las CxC de ``empresa`` (instancia o id), incluidas las antiguas
        sin empresa cuya factura es de ella."""
        empresa_id = getattr(empresa, "pk", empresa)
        return models.Q(empresa_id=empresa_id) | models.Q(empresa__isnull=True, factura__empresa_id=empresa_id)

    # Regla de «cobrable» (lazzar-erp#353, #1328): la misma para una instancia
    # cargada (``motivo_no_cobrable``, sin consultas si la factura viene en
    # ``select_related``) y para filtrar (``q_cobrable``). Aplicar un cobro, el
    # campo ``cobrable`` y el filtro ``?cobrable=true`` salen de aquí.

    def motivo_no_cobrable(self, *, considerar_saldo=True):
        """``MotivoNoCobrable`` o ``None`` si admite cobros. ``considerar_saldo=False``
        para quien valida el saldo contra el importe aplicado (``CobroService``)."""
        M = CuentaPorCobrar.MotivoNoCobrable
        if self.estatus == CuentaPorCobrar.EstatusCxC.CANCELADA:
            return M.CXC_CANCELADA
        f = self.factura
        if f.estatus == Factura.FacturaStatus.CANCELADA:
            return M.FACTURA_CANCELADA
        if f.cfdi_cancelado:
            return M.CFDI_CANCELADO
        if f.cfdi_cancelacion_solicitada:
            return M.CANCELACION_SOLICITADA
        if f.cfdi_cancelacion_en_curso_desde is not None:
            return M.CANCELACION_EN_CURSO
        if f.cfdi_pendiente:
            return M.CFDI_PENDIENTE
        if considerar_saldo and (self.saldo or 0) <= 0:
            return M.SALDO_CERO
        return None

    @staticmethod
    def q_cobrable():
        """Filtro de las CxC sin ``motivo_no_cobrable``."""
        return models.Q(saldo__gt=0) & ~models.Q(estatus=CuentaPorCobrar.EstatusCxC.CANCELADA) & ~(
            models.Q(factura__estatus=Factura.FacturaStatus.CANCELADA) | models.Q(factura__cfdi_cancelado=True)
            | models.Q(factura__cfdi_cancelacion_solicitada=True) | models.Q(factura__cfdi_pendiente=True)
            | models.Q(factura__cfdi_cancelacion_en_curso_desde__isnull=False)
        )

class CuentaPorPagar(CancelacionFinanzasMixin, models.Model):
    class EstatusCxP(models.TextChoices):
        PENDIENTE = 'Pendiente', 'Pendiente'
        PARCIAL = 'Parcial', 'Parcial'
        PAGADA = 'Pagada', 'Pagada'
        CANCELADA = 'Cancelada', 'Cancelada'
        # ``Vencida`` no es un estado de la CxP: se deriva al consultar, de
        # ``fecha_vencimiento`` y ``saldo``. El estatus sólo sigue al saldo.

    empresa = models.ForeignKey('nucleo.Empresa', on_delete=models.PROTECT, related_name="cuentas_por_pagar")
    proveedor = models.ForeignKey('terceros.Proveedor', on_delete=models.PROTECT, related_name="cuentas_por_pagar")
    factura_proveedor = models.ForeignKey(FacturaProveedor, on_delete=models.PROTECT, related_name="cuentas_por_pagar")
    # Los de su factura al nacer (#1854): sus importes van en ``moneda`` y ``tipo_cambio``
    # (pesos por unidad, ``null`` en MXN) los valúa en pesos. ``null`` en las anteriores a #1854.
    moneda = models.ForeignKey(
        'nucleo.Moneda', on_delete=models.PROTECT, related_name="cuentas_por_pagar", null=True, blank=True,
    )
    tipo_cambio = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    fecha_emision = models.DateField(default=timezone.localdate)
    fecha_vencimiento = models.DateField(null=True, blank=True)
    total = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    saldo = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    estatus = models.CharField(max_length=30, choices=EstatusCxP.choices, default=EstatusCxP.PENDIENTE)
    fecha_ultimo_pago = models.DateField(null=True, blank=True)
    observaciones = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False, null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "cuentas_por_pagar"
        verbose_name = "Cuenta Por Pagar"
        verbose_name_plural = "Cuentas Por Pagar"
        constraints = [
            # Una factura de proveedor origina una sola cuenta por pagar.
            models.UniqueConstraint(fields=["factura_proveedor"], name="uq_cxp_factura_proveedor"),
        ]

    def __str__(self):
        return str(self.id)

    def admite_pago_de_la_empresa(self, empresa_id):
        """#1889, como ``CuentaPorCobrar.admite_cobro_de_la_empresa`` (EC-1111): la CxP entra
        en un pago de ``empresa_id`` sólo si ella Y su factura de proveedor son de esa empresa.
        Única definición de la regla: la usan las líneas del pago por API,
        ``PagoService.aplicar_pago`` y el inline del admin. Toca ``factura_proveedor``: quien
        la use en un bucle debe traerla con ``select_related``."""
        return self.empresa_id == empresa_id and self.factura_proveedor.empresa_id == empresa_id

    @staticmethod
    def mensaje_otra_empresa(cxp_id):
        """El 400 de ``admite_pago_de_la_empresa`` (#1889), el mismo en todos los caminos:
        nombra la línea por su CxP, nunca con datos (folio) de la otra empresa."""
        return f"La CxP {cxp_id} no pertenece a la misma empresa que el pago."

class Cobro(CancelacionFinanzasMixin, models.Model):
    class OpcionesReferencia(models.TextChoices):
        SPEI = 'SPEI', 'SPEI'
        CHEQUE = 'Cheque', 'Cheque'
        AUTORIZACION = 'Autorizacion TPV', 'Autorizacion TPV'

    class Estatus(models.TextChoices):
        BORRADOR = 'Borrador', 'Borrador'
        APLICADO = 'Aplicado', 'Aplicado'
        CANCELADO = 'Cancelado', 'Cancelado'

    empresa = models.ForeignKey('nucleo.Empresa', on_delete=models.PROTECT, related_name="cobros")
    cliente = models.ForeignKey('terceros.Cliente', on_delete=models.PROTECT, related_name="cobros")
    cuenta_bancaria = models.ForeignKey(CuentaBancaria, on_delete=models.PROTECT, related_name="cobros")
    # Sucursal del cobro (EC-874): la de las facturas de sus líneas, todas de una
    # misma sucursal (si se manda, debe coincidir). Nula mientras el Borrador no tiene
    # líneas; en Borrador se recalcula al cambiarlas.
    sucursal = models.ForeignKey('nucleo.Sucursal', on_delete=models.PROTECT, related_name="cobros", null=True, blank=True)

    fecha_cobro = models.DateField(default=timezone.localdate)
    metodo_pago = models.CharField(max_length=30, choices=MetodoPago.choices, default=MetodoPago.EFECTIVO)
    referencia = models.CharField(max_length=30, choices=OpcionesReferencia.choices, default=OpcionesReferencia.SPEI)
    referencia_operacion = models.CharField(max_length=100, null=True, blank=True)

    total_cobrado = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    # Moneda del cobro = la de la cuenta bancaria (la fija el servidor). El tipo de
    # cambio (MXN por unidad) va al REP; en MXN siempre es 1.
    moneda = models.ForeignKey('nucleo.Moneda', on_delete=models.PROTECT, related_name="cobros", null=True, blank=True)
    tipo_cambio = models.DecimalField(max_digits=18, decimal_places=6, default=1)
    # Serie ``COBROS`` de la sucursal del cobro (EC-874); se asigna al aplicar (#644).
    folio = models.CharField(max_length=30, null=True, blank=True)
    estatus = models.CharField(max_length=30, choices=Estatus.choices, default=Estatus.APLICADO)
    observaciones = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    activo = models.BooleanField(default=True)
    # REP (complemento de pago, CFDI tipo P) timbrado con Facturama.
    rep_uuid = models.CharField(max_length=36, null=True, blank=True, unique=True)
    rep_facturama_id = models.CharField(max_length=60, null=True, blank=True)
    rep_fecha_timbrado = models.DateTimeField(null=True, blank=True)
    # Cancelación del REP: en espera de aceptación del receptor, o ya cancelado (trazabilidad).
    rep_cancelacion_solicitada = models.BooleanField(default=False)
    # Motivo SAT de la última solicitud de cancelación del REP (EC-806); ver ``Factura``.
    rep_cancelacion_motivo = models.CharField(
        max_length=2, choices=MotivoCancelacionSat.choices, null=True, blank=True
    )
    # Reserva de la cancelación del REP ante el SAT (EC-806); ver ``Factura``.
    rep_cancelacion_en_curso_desde = models.DateTimeField(null=True, blank=True)
    rep_cancelado_uuid = models.CharField(max_length=36, null=True, blank=True)
    rep_fecha_cancelacion = models.DateTimeField(null=True, blank=True)
    rep_pendiente = models.BooleanField(default=False)

    class Meta:
        db_table = "cobros"
        verbose_name = "Cobro"
        verbose_name_plural = "Cobros"
        # Folio único por empresa; los NULL (Borrador, cobros viejos) no chocan (#663).
        constraints = [models.UniqueConstraint(fields=["empresa", "folio"], name="uq_cobro_empresa_folio")]

    def __str__(self):
        return str(self.id)

    # #1552: moneda del cobro = la guardada o, si es ``null`` (cobros viejos), la de su
    # cuenta. El mismo criterio en el listado, ``cobros/resumen/``, el filtro y el dashboard.
    @staticmethod
    def q_moneda(moneda_id, prefijo=""):
        return models.Q(**{f"{prefijo}moneda_id": moneda_id}) | models.Q(
            **{f"{prefijo}moneda__isnull": True, f"{prefijo}cuenta_bancaria__moneda_id": moneda_id}
        )

    @staticmethod
    def codigo_moneda_efectiva():
        return Coalesce("moneda__codigo_iso", "cuenta_bancaria__moneda__codigo_iso")

    @staticmethod
    def id_moneda_efectiva():
        return Coalesce("moneda_id", "cuenta_bancaria__moneda_id")


# Fase 1 CxC (1.9): el 400 de la API, el de ``aplicar_cobro`` y el de la restricción de la BD.
MENSAJE_IMPORTE_COBRO_POSITIVO = "Cada importe aplicado debe ser mayor a 0."


class CobroDetalle(models.Model):
    cobro = models.ForeignKey(Cobro, on_delete=models.CASCADE, related_name="cobro_detalles")
    cxc = models.ForeignKey(CuentaPorCobrar, on_delete=models.PROTECT, related_name="cobro_detalles")

    importe_aplicado = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    observaciones = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "cobro_detalle"
        verbose_name = "Cobro Detalle"
        verbose_name_plural = "Renglones de cobro"
        # Fase 1 CxC (1.9): lo que la API y ``aplicar_cobro`` ya rechazan (#586), también en la BD.
        constraints = [
            models.CheckConstraint(
                condition=models.Q(importe_aplicado__gt=0),
                name="ck_cobro_detalle_importe_positivo",
                violation_error_message=MENSAJE_IMPORTE_COBRO_POSITIVO,
            ),
            models.UniqueConstraint(
                fields=["cobro", "cxc"],
                name="uq_cobro_detalle_cobro_cxc",
                violation_error_message="La cuenta por cobrar ya está en otra línea de este cobro.",
            ),
        ]

    def __str__(self):
        return str(self.id)

class Pago(CancelacionFinanzasMixin, models.Model):
    class Estatus(models.TextChoices):
        BORRADOR = 'Borrador', 'Borrador'
        APLICADO = 'Aplicado', 'Aplicado'
        CANCELADO = 'Cancelado', 'Cancelado'

    empresa = models.ForeignKey('nucleo.Empresa', on_delete=models.PROTECT, related_name="pagos")
    proveedor = models.ForeignKey('terceros.Proveedor', on_delete=models.PROTECT, related_name="pagos")
    cuenta_bancaria = models.ForeignKey(CuentaBancaria, on_delete=models.PROTECT, related_name="pagos")
    # Sucursal del pago (EC-874): la de las facturas de proveedor de sus líneas, todas
    # de una misma sucursal (si se manda, debe coincidir). Nula si se crea sin líneas.
    sucursal = models.ForeignKey('nucleo.Sucursal', on_delete=models.PROTECT, related_name="pagos", null=True, blank=True)
    fecha_pago = models.DateField(default=timezone.localdate)
    metodo_pago = models.CharField(max_length=30, choices=MetodoPago.choices, default=MetodoPago.TRANSFERENCIA)
    referencia_operacion = models.CharField(max_length=100, null=True, blank=True)
    referencia = models.CharField(max_length=100, null=True, blank=True)
    total_pagado = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    estatus = models.CharField(max_length=30, choices=Estatus.choices, default=Estatus.APLICADO)
    observaciones = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False, null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True, null=True, blank=True)
    activo = models.BooleanField(default=True)

    class Meta:
        db_table = "pagos"
        verbose_name = "Pago"
        verbose_name_plural = "Pagos"
    
    def __str__(self):
        return str(self.id)

class PagoDetalle(models.Model):
    pago = models.ForeignKey(Pago, on_delete=models.CASCADE, related_name="pago_detalles")
    cxp = models.ForeignKey(CuentaPorPagar, on_delete=models.PROTECT, related_name="pago_detalles")
    importe_aplicado = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    observaciones = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False, null=True, blank=True)

    class Meta:
        db_table = "pago_detalle"
        verbose_name = "Pago Detalle"
        verbose_name_plural = "Renglones de pago"

    
    def __str__(self):
        return str(self.id)

class MovimientoBancario(CancelacionFinanzasMixin, models.Model):
    class OrigenOpciones(models.TextChoices):
            MANUAL = 'Manual', 'Manual'
            SPEI = 'SPEI', 'SPEI'
            API = 'API', 'API'
            CSV = 'CSV', 'CSV'
            CONCILIACION = 'Conciliacion', 'Conciliacion'

    class TipoMovimiento(models.TextChoices):
            CARGO = 'Cargo', 'Cargo'
            ABONO = 'Abono', 'Abono'

    class Estatus(models.TextChoices):
            PENDIENTE = 'Pendiente', 'Pendiente'
            CONCILIADO = 'Conciliado', 'Conciliado'
            CANCELADO = 'Cancelado', 'Cancelado'

    cuenta_bancaria = models.ForeignKey(CuentaBancaria, on_delete=models.PROTECT, related_name="movimientos_bancarios")
    pago = models.ForeignKey(Pago, on_delete=models.PROTECT, related_name="movimientos_bancarios", null=True, blank=True)
    cobro = models.ForeignKey(Cobro, on_delete=models.PROTECT, related_name="movimientos_bancarios", null=True, blank=True)
    # Contra qué va este movimiento cuando no nace de un cobro ni de un pago
    # (una comisión, un depósito suelto). Sin ella el motor cae a los conceptos
    # CONTRAPARTIDA_MB_*, que conviene que sean cuentas transitorias para que
    # nada aterrice en resultados sin que alguien lo clasifique.
    cuenta_contable_contrapartida = models.ForeignKey(
        CuentaContable, on_delete=models.PROTECT, related_name="movimientos_bancarios",
        null=True, blank=True,
    )
    fecha = models.DateField(default=timezone.localdate)
    fecha_aplicacion = models.DateField(null=True, blank=True)
    concepto = models.CharField(max_length=255, null=True, blank=True)
    referencia = models.CharField(max_length=100, null=True, blank=True)
    importe = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    saldo = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    origen = models.CharField(max_length=20, choices=OrigenOpciones.choices, default=OrigenOpciones.MANUAL)
    tipo_movimiento = models.CharField(max_length=10, choices=TipoMovimiento.choices, default=TipoMovimiento.CARGO)
    estatus = models.CharField(max_length=20, choices=Estatus.choices, default=Estatus.PENDIENTE)
    observaciones = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False, null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True, null=True, blank=True)
    activo = models.BooleanField(default=True)


    # La bitácora (``auditoria/bitacora.py``) acota por empresa: la de su cuenta bancaria.
    @property
    def empresa_id(self):
        return self.cuenta_bancaria.empresa_id if self.cuenta_bancaria_id else None

    @property
    def sucursal_id(self):
        return None

    class Meta:
        db_table = "movimientos_bancarios"
        verbose_name = "Movimiento Bancario"
        verbose_name_plural = "Movimientos Bancarios"

    def __str__(self):
        return str(self.id)

class PolizaDetalle(models.Model):
    # CASCADE: una línea sin póliza no significa nada -- ni siquiera tiene
    # empresa propia --. Con SET_NULL, borrar la póliza dejaba sus renglones
    # huérfanos en poliza_detalle, con cuenta, cargo y abono intactos. Los
    # demás FKs siguen en SET_NULL: son referencias, no el documento padre.
    poliza = models.ForeignKey(Poliza, on_delete=models.CASCADE, related_name="poliza_detalles", null=True)
    # PROTECT (#1605): con SET_NULL, borrar una cuenta contable dejaba sin cuenta
    # los renglones de las pólizas que la usan --contabilizadas incluidas--, los
    # reportes perdían esos cargos y abonos, y ``contabilizar/`` ya no aceptaba la
    # póliza. Como las demás referencias a la cuenta (subcuentas, configuración,
    # cuentas y movimientos bancarios), el borrado responde 409; la cuenta se da
    # de baja con ``activo``.
    cuenta_contable = models.ForeignKey(CuentaContable, on_delete=models.PROTECT, related_name="poliza_detalles", null=True)
    centro_costo = models.ForeignKey(CentroCosto, on_delete=models.SET_NULL, related_name="poliza_detalles", null=True)
    
    factura = models.ForeignKey(Factura, on_delete=models.SET_NULL, related_name="poliza_detalles", null=True, blank=True)
    factura_proveedor = models.ForeignKey(FacturaProveedor, on_delete=models.SET_NULL, related_name="poliza_detalles", null=True, blank=True)
    pago = models.ForeignKey(Pago, on_delete=models.SET_NULL, related_name="poliza_detalles", null=True, blank=True)
    cobro = models.ForeignKey(Cobro, on_delete=models.SET_NULL, related_name="poliza_detalles", null=True, blank=True)
    movimiento_bancario = models.ForeignKey(MovimientoBancario, on_delete=models.SET_NULL, related_name="poliza_detalles", null=True, blank=True)
    cargo = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    abono = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    referencia = models.CharField(max_length=200, null=True, blank=True)
    observaciones = models.TextField(null=True, blank=True)
    orden = models.IntegerField(null=True, blank=True)

    class Meta:
        db_table = "poliza_detalle"
        # El plural sale en el 409 de ``BorradoProtegidoComo409Mixin`` (#1605):
        # "tiene renglones de póliza ligados".
        verbose_name = "Renglón de póliza"
        verbose_name_plural = "Renglones de póliza"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(cargo__gte=0, abono__gte=0)
                & (models.Q(cargo=0) | models.Q(abono=0))
                & ~models.Q(cargo=0, abono=0),
                name="ck_poliza_detalle_cargo_xor_abono",
            ),
        ]

    def __str__(self):
        return str(self.id)

class ConciliacionBancaria(CancelacionFinanzasMixin, models.Model):
    class Estatus(models.TextChoices):
        BORRADOR = 'Borrador', 'Borrador'
        CERRADA = 'Cerrada', 'Cerrada'
        CANCELADA = 'Cancelada', 'Cancelada'

    cuenta_bancaria = models.ForeignKey(CuentaBancaria, on_delete=models.PROTECT, related_name="conciliaciones_bancarias")
    fecha_inicio = models.DateField(null=True, blank=True)
    fecha_final = models.DateField(null=True, blank=True)
    saldo_estado_cuenta = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    saldo_libros = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    estatus = models.CharField(max_length=20, choices=Estatus.choices, default=Estatus.BORRADOR)
    observaciones = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False, null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True, null=True, blank=True)


    # La bitácora (``auditoria/bitacora.py``) acota por empresa: la de su cuenta bancaria.
    @property
    def empresa_id(self):
        return self.cuenta_bancaria.empresa_id if self.cuenta_bancaria_id else None

    @property
    def sucursal_id(self):
        return None

    class Meta:
        db_table = "conciliaciones_bancarias"
        verbose_name = "Conciliacion Bancaria"
        verbose_name_plural = "Conciliaciones Bancarias"
    
    def __str__(self):
        return str(self.id)

    @property
    def diferencia(self):
        return self.saldo_estado_cuenta - self.saldo_libros

class ConciliacionDetalle(models.Model):
    conciliacion = models.ForeignKey(ConciliacionBancaria, on_delete=models.CASCADE, related_name="conciliacion_detalles")
    movimiento_bancario = models.ForeignKey(MovimientoBancario, on_delete=models.PROTECT, related_name="conciliacion_detalles")
    observaciones = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False, null=True, blank=True)

    class Meta:
        db_table = "conciliacion_detalle"
        verbose_name = "Conciliacion Detalle"
        verbose_name_plural = "Renglones de conciliación"

    def __str__(self):
        return str(self.id)

class NotaCredito(CancelacionFinanzasMixin, models.Model):
    class Estatus(models.TextChoices):
        BORRADOR = 'Borrador', 'Borrador'
        EMITIDA = 'Emitida', 'Emitida'
        CANCELADA = 'Cancelada', 'Cancelada'

    factura = models.ForeignKey(Factura, on_delete=models.PROTECT, related_name="nota_creditos")
    cliente = models.ForeignKey('terceros.Cliente', on_delete=models.PROTECT, related_name="nota_creditos")
    # Fecha de emisión: se fija al crear. Con ``auto_now`` se reescribía en cada
    # save(), así que cancelar la nota la movía al día de hoy. Mismo arreglo que
    # en ``Factura``/``FacturaProveedor``.
    fecha_emision = models.DateField(auto_now_add=True, null=True, blank=True)
    folio = models.CharField(max_length=30, null=True, blank=True)
    motivo = models.CharField(max_length=255, null=True, blank=True)
    subtotal = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    impuestos = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    estatus = models.CharField(max_length=30, choices=Estatus.choices, default=Estatus.BORRADOR)
    observaciones = models.TextField(null=True, blank=True)
    # CFDI de egreso timbrado con Facturama (``POST /notas-credito/{id}/timbrar/``).
    cfdi_uuid = models.CharField(max_length=36, null=True, blank=True, unique=True)
    facturama_id = models.CharField(max_length=60, null=True, blank=True)
    cfdi_fecha_timbrado = models.DateTimeField(null=True, blank=True)
    cfdi_pendiente = models.BooleanField(default=False)
    cfdi_pendiente_desde = models.DateTimeField(null=True, blank=True)  # #901
    # Cancelación del CFDI de egreso ante el SAT (auditoría 14 dic 2026), igual que en
    # ``Factura``: ``cancelar/`` lo cancela con Facturama y solo con ``canceled`` cancela la
    # nota en el ERP. ``solicitada``: falta que el receptor acepte; ``motivo``: el que fija el
    # reintento; ``en_curso_desde``: la reserva mientras la llamada a Facturama está en vuelo.
    # ``db_default``: un INSERT que omite la columna (el código anterior a estos campos, entre la
    # migración y el deploy) recibe ``false`` en vez de fallar por NOT NULL.
    cfdi_cancelado = models.BooleanField(default=False, db_default=False)
    cfdi_cancelacion_solicitada = models.BooleanField(default=False, db_default=False)
    cfdi_cancelacion_motivo = models.CharField(
        max_length=2, choices=MotivoCancelacionSat.choices, null=True, blank=True
    )
    cfdi_cancelacion_en_curso_desde = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False, null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True, null=True, blank=True)

    @property
    def cfdi_vigente(self):
        """Tiene (o pudo tener, si el timbrado no se confirmó) un CFDI de egreso que el SAT no
        ha cancelado: su factura no se cancela mientras tanto (``Q_CFDI_VIGENTE`` para filtrar)."""
        return bool(self.cfdi_uuid or self.cfdi_pendiente) and not self.cfdi_cancelado

    # ``cfdi_vigente`` como filtro.
    Q_CFDI_VIGENTE = (models.Q(cfdi_uuid__isnull=False) | models.Q(cfdi_pendiente=True)) & models.Q(cfdi_cancelado=False)

    # La bitácora (``auditoria/bitacora.py``) acota por empresa/sucursal: las de su factura.
    @property
    def empresa_id(self):
        return self.factura.empresa_id if self.factura_id else None

    @property
    def sucursal_id(self):
        return self.factura.sucursal_id if self.factura_id else None

    class Meta:
        db_table = "notas_creditos"
        verbose_name = "Nota Credito"
        verbose_name_plural = "Notas de crédito"
    
    def __str__(self):
        return str(self.id)

class NotaCreditoDetalle(models.Model):
    nota_credito = models.ForeignKey(NotaCredito, on_delete=models.CASCADE, related_name="nota_credito_detalles")
    factura_detalle = models.ForeignKey(FacturaDetalle, on_delete=models.PROTECT, related_name="nota_credito_detalles")
    cantidad = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    precio_unitario = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    impuesto = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    subtotal = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=18, decimal_places=2, default=0)

    class Meta:
        db_table = "nota_credito_detalle"
        verbose_name = "Nota Credito Detalle"
        verbose_name_plural = "Renglones de nota de crédito"
    
    def __str__(self):
        return str(self.id)

class AlertaMora(models.Model):
    class TipoCuenta(models.TextChoices):
        COBRAR = 'Cobrar', 'Cobrar'
        PAGAR = 'Pagar', 'Pagar'

    class Nivel(models.TextChoices):
        LEVE = 'Leve', 'Leve'
        MODERADA = 'Moderada', 'Moderada'
        GRAVE = 'Grave', 'Grave'
        CRITICA = 'Critica', 'Critica'

    empresa = models.ForeignKey('nucleo.Empresa', on_delete=models.PROTECT, related_name="alertas_mora")
    tipo_cuenta = models.CharField(max_length=10, choices=TipoCuenta.choices)
    cuenta_por_cobrar = models.ForeignKey(CuentaPorCobrar, on_delete=models.CASCADE, related_name="alertas", null=True, blank=True)
    cuenta_por_pagar = models.ForeignKey(CuentaPorPagar, on_delete=models.CASCADE, related_name="alertas", null=True, blank=True)

    dias_mora = models.PositiveIntegerField()
    nivel = models.CharField(max_length=20, choices=Nivel.choices)
    fecha_generada = models.DateTimeField(default=timezone.now)
    notificado = models.BooleanField(default=False)
    fecha_notificado = models.DateTimeField(null=True, blank=True)
    observaciones = models.TextField(null=True, blank=True)

    class Meta:
        db_table = "alertas_mora"
        verbose_name = "Alerta de Mora"
        verbose_name_plural = "Alertas de Mora"
        constraints = [
            models.UniqueConstraint(
                fields=("cuenta_por_cobrar",),
                condition=models.Q(cuenta_por_cobrar__isnull=False),
                name="uq_alerta_mora_cxc",
            ),
            models.UniqueConstraint(
                fields=("cuenta_por_pagar",),
                condition=models.Q(cuenta_por_pagar__isnull=False),
                name="uq_alerta_mora_cxp",
            ),
        ]

    def __str__(self):
        cuenta = self.cuenta_por_cobrar or self.cuenta_por_pagar
        return f"{self.tipo_cuenta} - {self.nivel} ({self.dias_mora})d"

#there will be only one syncfy user by company (multi-tenant)
class SyncfyUser(models.Model):
    empresa = models.ForeignKey('nucleo.Empresa', on_delete=models.PROTECT, related_name="syncfy_users")
    id_user = models.CharField(max_length=64, unique=True)

    class Meta:
        db_table = "syncfy_users"
        verbose_name = "Syncfy user"
        verbose_name_plural = "Syncfy users"

class SyncfyWebhookNotification(models.Model):

    class Status(models.TextChoices):
        RECEIVED = "received", "Received"
        PROCESSING = "processing", "Processing"
        PROCESSED = "processed", "Processed"
        FAILED = "failed", "Failed"

    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
    )

    rid = models.UUIDField(
        null=True,
        blank=True,
        db_index=True,
    )

    # SHA-256 del body HTTP original.
    # Sirve para detectar exactamente la misma notificación.
    body_hash = models.CharField(
        max_length=64,
        unique=True,
        db_index=True,
    )

    # Body completo recibido de Syncfy.
    payload = models.JSONField()

    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.RECEIVED,
        db_index=True,
    )

    error_message = models.TextField(
        blank=True,
    )

    attempts = models.PositiveIntegerField(
        default=0,
    )

    received_at = models.DateTimeField(
        auto_now_add=True,
    )

    processed_at = models.DateTimeField(
        null=True,
        blank=True,
    )

    class Meta:
        db_table = "syncfy_webhook_notifications"
        ordering = ["-received_at"]


class SyncfyWebhookEvent(models.Model):

    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
    )

    notification = models.ForeignKey(
        SyncfyWebhookNotification,
        on_delete=models.CASCADE,
        related_name="events",
    )

    # header.event.eid
    event_id = models.UUIDField(
        db_index=True,
    )

    # header.event.name
    event_name = models.CharField(
        max_length=100,
        db_index=True,
    )

    # header.event.version
    event_version = models.CharField(
        max_length=20,
        blank=True,
    )

    # header.event.at
    event_at = models.DateTimeField(
        null=True,
        blank=True,
    )

    id_environment = models.CharField(
        max_length=100,
        blank=True,
    )

    id_external = models.CharField(
        max_length=255,
        blank=True,
    )

    id_user = models.CharField(
        max_length=100,
        blank=True,
    )

    id_credential = models.CharField(
        max_length=100,
        blank=True,
        db_index=True,
    )

    # payload específico del evento.
    payload = models.JSONField()

    created_at = models.DateTimeField(
        auto_now_add=True,
    )

    class Meta:
        db_table = "syncfy_webhook_events"

        ordering = ["created_at"]

        constraints = [
            models.UniqueConstraint(
                fields=["notification", "event_id"],
                name="unique_syncfy_event_per_notification",
            ),
        ]

        indexes = [
            models.Index(
                fields=["event_name", "id_credential"],
            ),
            models.Index(
                fields=["event_name", "created_at"],
            ),
        ]


class ClaveIdempotencia(models.Model):
    """``Idempotency-Key`` ya usada en un alta de finanzas (EC-1031).

    Una fila por (empresa, usuario, endpoint, clave): la restricción única es también
    el candado entre dos peticiones simultáneas con la misma clave (la segunda espera
    a que la primera confirme o revierta). Se escribe en la misma transacción que el
    documento, así que sólo existe si el alta se confirmó. ``huella`` es el SHA-256
    del body tal como llegó; ``objeto_id`` es el ``id`` del documento creado, según
    ``endpoint``: cobro, pago, factura (``onboarding/``, ``registrar-pendiente-cobro/``,
    ``desde-pedido/``), factura de proveedor, nota de crédito, surtido, embarque,
    traspaso, etc.; con él se rearma la respuesta al repetir.
    Caduca a los 30 días: ``manage.py purgar_claves_idempotencia`` (#1823) borra las
    vencidas y debe programarse una vez al día.
    """

    empresa = models.ForeignKey("nucleo.Empresa", on_delete=models.CASCADE, related_name="+")
    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    endpoint = models.CharField(max_length=50)
    clave = models.UUIDField()
    huella = models.CharField(max_length=64)
    objeto_id = models.BigIntegerField(null=True, blank=True)
    status_code = models.PositiveSmallIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "finanzas_claves_idempotencia"
        verbose_name = "Clave de idempotencia"
        verbose_name_plural = "Claves de idempotencia"
        constraints = [
            models.UniqueConstraint(
                fields=["empresa", "usuario", "endpoint", "clave"],
                name="uq_clave_idempotencia",
            ),
        ]

    def __str__(self):
        return f"{self.endpoint} {self.clave}"

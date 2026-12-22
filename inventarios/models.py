from django.db import models
from nucleo.models import Empresa, Sucursal
from catalogo.models import Producto, ProductoVariante
from ventas.models import Pedido, Entrega, Devolucion, PedidoDetalle, PedidoDetalleTalla
from nucleo.models import StatusLifecycleModel
from simple_history.models import HistoricalRecords

class TipoAlmacen(models.TextChoices):
    MATERIA_PRIMA = "MP", "Materia Prima"
    PRODUCTO_TERMINADO = "PT", "Producto Terminado"
    EN_PROCESO = "PROCESO", "En Proceso"
    CUARENTENA = "CUARENTENA", "Cuarentena"
    DEVOLUCION = "DEVOLUCION", "Devolucion"
    TRANSITO = "TRANSITO", "Transito"

#: Código del almacén PRODUCTO TERMINADO de cada sucursal (uno por sucursal por
#: ``uq_almacen_sucursal_codigo``): de él sale todo pedido (#694) y solo en él se
#: reciben las compras de producto terminado (EC-1123). No se identifica por
#: ``tipo_almacen``: APARTADOS, EMBARQUE, etc. también son ``PT``.
ALMACEN_SURTIDO = "ALM-00"


def es_almacen_producto_terminado(almacen):
    """``True`` si ``almacen`` es el PRODUCTO TERMINADO (``ALM-00``) de su sucursal."""
    return almacen is not None and almacen.codigo == ALMACEN_SURTIDO


class TipoUbicacion(models.TextChoices):
    INVENTARIO = "INVENTARIO", "Inventario"
    RECIBO = "RECIBO", "Recibo"
    PICKING = "PICKING", "Picking"
    RESERVA = "RESERVA", "Reserva"
    STAGING = "STAGING", "Staging"
    EMBARQUE = "EMBARQUE", "Embarque"
    CUARENTENA = "CUARENTENA", "Cuarentena"
    DEVOLUCION = "DEVOLUCION", "Devolucion"

class EstatusUbicacion(models.TextChoices):
    ACTIVO = "ACTIVO", "Activo"
    INACTIVO = "INACTIVO", "Inactivo"
    BLOQUEADO = "BLOQUEADO", "Bloqueado"

class TipoMovimiento(models.TextChoices):
    ENTRADA = "ENTRADA", "Entrada"
    SALIDA = "SALIDA", "Salida"
    AJUSTE = "AJUSTE", "Ajuste"
    TRANSFERENCIA = "TRANSFERENCIA", "Transferencia"

class Almacen(models.Model):
    id_almacen = models.BigAutoField(primary_key=True)
    empresa = models.ForeignKey(Empresa, on_delete=models.PROTECT, related_name="almacenes", null=True, blank=True)
    sucursal = models.ForeignKey(Sucursal, on_delete=models.PROTECT, related_name="almacenes", null=True, blank=True)
    codigo = models.CharField(max_length=50, default='')
    nombre = models.CharField(max_length=255, default='')
    estatus = models.CharField(max_length=20, default='ACTIVO', choices=[('ACTIVO', 'Activo'), ('INACTIVO', 'Inactivo')])
    tipo_almacen = models.CharField(max_length=20, choices=TipoAlmacen.choices, default=TipoAlmacen.MATERIA_PRIMA)
    
    requiere_ubicacion = models.BooleanField(default=False)
    permite_entrada = models.BooleanField(default=False)
    permite_salida = models.BooleanField(default=False)
    permite_transferencia = models.BooleanField(default=False)
    
    created_at = models.DateTimeField(auto_now_add=True, null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True, null=True, blank=True)

    class Meta:
        db_table = "almacenes"
        verbose_name = "Almacen"
        verbose_name_plural = "Almacenes"
        constraints = [
            models.UniqueConstraint(fields=['sucursal', 'codigo'], name='uq_almacen_sucursal_codigo')
        ]
        indexes = [
            models.Index(fields=['empresa', 'estatus'])
        ]

    def __str__(self):
        return f"{self.nombre}"

class Ubicacion(models.Model):
    id_ubicacion = models.BigAutoField(primary_key=True)
    almacen = models.ForeignKey(Almacen, on_delete=models.CASCADE, related_name="ubicaciones", null=True, blank=True)
    tipo_ubicacion = models.CharField(max_length=20, choices=TipoUbicacion.choices, default=TipoUbicacion.RESERVA)
    estatus = models.CharField(max_length=20, choices=EstatusUbicacion.choices, default=EstatusUbicacion.ACTIVO)
    
    pasillo = models.CharField(max_length=50, default='')
    rack = models.CharField(max_length=50, default='')
    nivel = models.CharField(max_length=50, default='')
    posicion = models.CharField(max_length=50, default='')
    
    orden_recorrido = models.PositiveIntegerField(default=0)
    
    bloqueada_entrada = models.BooleanField(default=False)
    bloqueada_salida = models.BooleanField(default=False)
    permite_mezcla_productos = models.BooleanField(default=False)
    permite_mezcla_lotes = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True, null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True, null=True, blank=True)

    class Meta:
        db_table = "ubicaciones"
        verbose_name = "Ubicacion"
        verbose_name_plural = "Ubicaciones"
        constraints = [
            models.UniqueConstraint(fields=['almacen', 'pasillo', 'rack', 'nivel', 'posicion'], name='uq_ubicacion_coords')
        ]

    def __str__(self):
        almacen_nombre = self.almacen.nombre if self.almacen_id else "(sin almacén)"
        return f"{almacen_nombre} - {self.pasillo}-{self.rack}-{self.nivel}-{self.posicion}"

class Lote(models.Model):
    producto = models.ForeignKey(Producto, on_delete=models.CASCADE, related_name="lotes", null=True, blank=True)
    # Número de lote del proveedor (#1122); único por producto.
    codigo = models.CharField(max_length=60, null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["producto", "codigo"], name="uq_lote_producto_codigo")]

    def __str__(self):
        return self.codigo or str(self.id)

class Serie(models.Model):
    producto = models.ForeignKey(Producto, on_delete=models.CASCADE, related_name="series", null=True, blank=True)
    # Número de serie de la pieza (#1122); único por producto.
    codigo = models.CharField(max_length=60, null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["producto", "codigo"], name="uq_serie_producto_codigo")]

    def __str__(self):
        return self.codigo or str(self.id)

class MotivoAjuste(models.TextChoices):
    """Catálogo de motivos de ajuste: contabilidad los suma por clave."""
    CONTEO = "CONTEO", "Conteo físico"
    MERMA = "MERMA", "Merma"
    DANO = "DANO", "Daño"
    CADUCIDAD = "CADUCIDAD", "Caducidad"
    ROBO = "ROBO", "Robo o extravío"
    ERROR_CAPTURA = "ERROR_CAPTURA", "Error de captura"
    CARGA_INICIAL = "CARGA_INICIAL", "Carga inicial"
    OTRO = "OTRO", "Otro"


class AjusteInventario(StatusLifecycleModel):
    empresa = models.ForeignKey(Empresa, on_delete=models.PROTECT, related_name="ajustes_inventario")
    sucursal = models.ForeignKey(Sucursal, on_delete=models.PROTECT, related_name="ajustes_inventario")
    almacen = models.ForeignKey(Almacen, on_delete=models.PROTECT, related_name="ajustes_inventario")

    fecha_ajuste = models.DateTimeField(auto_now_add=True, null=True, blank=True)
    usuario = models.ForeignKey('usuarios.Usuario', on_delete=models.PROTECT)
    motivo = models.CharField(max_length=100)
    # Clave del catálogo (``MotivoAjuste``); ``motivo`` queda como texto libre.
    motivo_clave = models.CharField(max_length=20, choices=MotivoAjuste.choices, default=MotivoAjuste.OTRO)
    observaciones = models.TextField(max_length=150, null=True, blank=True)

    history = HistoricalRecords()

    class Meta:
        db_table = "ajustes_inventario"
        verbose_name = "Ajuste Inventario"
        verbose_name_plural = "Ajustes Inventario"

    def __str__(self):
        return str(self.id)

class AjusteDetalle(models.Model):
    ajuste = models.ForeignKey(AjusteInventario, on_delete=models.CASCADE)
    producto = models.ForeignKey(Producto, on_delete=models.CASCADE)
    ubicacion = models.ForeignKey(Ubicacion, on_delete=models.CASCADE)
    lote = models.ForeignKey(Lote, on_delete=models.CASCADE)
    serie = models.ForeignKey(Serie, on_delete=models.CASCADE)

    cantidad_sistema = models.DecimalField(max_digits=18, decimal_places=4)
    cantidad_fisica = models.DecimalField(max_digits=18, decimal_places=4)
    diferencia = models.DecimalField(max_digits=18, decimal_places=4)

    class Meta:
        db_table = "ajuste_detalle"
        verbose_name = "Ajuste detalle"
        verbose_name_plural = "Ajustes Detalle"
    
    def __str__(self):
        return str(self.id)

class Existencia(models.Model):
    producto = models.ForeignKey(Producto, on_delete=models.PROTECT, null=True, blank=True)
    producto_variante = models.ForeignKey(ProductoVariante, on_delete=models.PROTECT, related_name="existencia", null=True, blank=True)
    # SKU de muestra (fuera de catálogo): existencia propia, sin producto ni variante.
    variante_produccion = models.ForeignKey(
        "catalogo.VarianteProductoProduccion", on_delete=models.PROTECT, related_name="existencias", null=True, blank=True
    )
    almacen = models.ForeignKey(Almacen, on_delete=models.PROTECT, related_name="existencia")
    ubicacion = models.ForeignKey(Ubicacion, on_delete=models.PROTECT, related_name="existencia", null=True, blank=True)
    stock = models.IntegerField(default=0)
    cantidad = models.DecimalField(max_digits=18, decimal_places=4)
    fecha_actualizacion = models.DateTimeField(auto_now=True, null=True, blank=True)

    class Meta:
        db_table = "existencias"
        verbose_name = "Existencia"
        verbose_name_plural = "Existencia"

    def __str__(self):
        producto = self.producto or getattr(self.producto_variante, "producto", None) or self.variante_produccion
        nombre = getattr(producto, "nombre", None) or "Sin producto"
        return f"{nombre} - {self.almacen.nombre}"

class MovimientoInventario(StatusLifecycleModel):
    empresa = models.ForeignKey(Empresa, on_delete=models.PROTECT, related_name="movimientos_inventario")
    sucursal = models.ForeignKey(Sucursal, on_delete=models.PROTECT, related_name="movimientos_inventario")
    pedido = models.ForeignKey(Pedido, on_delete=models.CASCADE, related_name="movimientos_inventario", null=True, blank=True)
    entrega = models.ForeignKey(Entrega, on_delete=models.CASCADE, related_name="movimientos_inventario", null=True, blank=True)
    devolucion = models.ForeignKey(Devolucion, on_delete=models.CASCADE, related_name="movimientos_inventario", null=True, blank=True)
    ajuste_inventario = models.ForeignKey(AjusteInventario, on_delete=models.CASCADE, related_name="movimientos_inventario", null=True, blank=True)
    
    tipo_movimiento = models.CharField(max_length=50, choices=TipoMovimiento.choices, default=TipoMovimiento.ENTRADA)
    fecha_movimiento = models.DateTimeField(auto_now_add=True, null=True, blank=True)
    usuario = models.ForeignKey('usuarios.Usuario', on_delete=models.PROTECT)
    observaciones = models.TextField(max_length=150, null=True, blank=True)

    recepcion = models.ForeignKey('compras.Recepcion', on_delete=models.CASCADE, null=True, blank=True)
    transferencia = models.ForeignKey('wms.Transferencia', on_delete=models.CASCADE, null=True, blank=True)
    op = models.ForeignKey('produccion.OrdenProduccion', on_delete=models.CASCADE, null=True, blank=True)
    # Salida del despacho de WMS (#1250): la distingue de una salida manual del pedido.
    despacho = models.ForeignKey('wms.Despacho', on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name="movimientos_inventario")
    # Reintegro / redescuento generado por una factura: su documento de origen (#804).
    factura = models.ForeignKey('finanzas.Factura', on_delete=models.SET_NULL, null=True, blank=True, related_name="movimientos_inventario")

    class Meta:
        db_table = "movimientos_inventario"
        verbose_name = "Movimiento Inventario"
        verbose_name_plural = "Movimientos Inventario"
        indexes = [
            # Listado de movimientos (EC-1038): empresa activa, más reciente primero
            # (``fecha_movimiento DESC NULLS LAST, id DESC``, el orden por defecto).
            models.Index(
                models.F("empresa"), models.F("fecha_movimiento").desc(nulls_last=True), models.F("id").desc(),
                name="ix_movinv_empresa_fecha",
            ),
        ]

    def __str__(self):
        return str(self.id)
    
class MovimientoInventarioDetalle(models.Model):
    movimiento_inventario = models.ForeignKey(MovimientoInventario, on_delete=models.CASCADE, related_name="detalles")
    producto = models.ForeignKey(Producto, on_delete=models.PROTECT, related_name="movimiento_inventario_detalle", null=True, blank=True)
    producto_variante = models.ForeignKey('catalogo.ProductoVariante', on_delete=models.CASCADE, related_name='transferencia_detalle', blank=True, null=True)
    variante_produccion = models.ForeignKey(
        'catalogo.VarianteProductoProduccion', on_delete=models.PROTECT, related_name='movimiento_inventario_detalle', blank=True, null=True
    )
    ubicacion_origen = models.ForeignKey(Ubicacion, on_delete=models.PROTECT, related_name="movimiento_inventario_detalle_origen", null=True, blank=True)
    ubicacion_destino = models.ForeignKey(Ubicacion, on_delete=models.PROTECT, related_name="movimiento_inventario_detalle_destino", null=True, blank=True)
    # Almacén de la existencia afectada (#803, EC-821): lo llenan ventas,
    # factura, consumo y recálculo de OP y entrada/salida manual, haya o no
    # ubicación. Si hay ubicación, ésta manda en reportes y auxiliar.
    almacen = models.ForeignKey(Almacen, on_delete=models.PROTECT, related_name="movimiento_inventario_detalle", null=True, blank=True)
    lote = models.ForeignKey(Lote, on_delete=models.PROTECT, related_name="movimiento_inventario_detalle", null=True, blank=True)
    serie = models.ForeignKey(Serie, on_delete=models.PROTECT, related_name="movimiento_inventario_detalle", null=True, blank=True)
    
    cantidad = models.DecimalField(max_digits=18, decimal_places=8, default=0)
    costo_unitario = models.DecimalField(max_digits=18, decimal_places=8, default=0)
    # Existencia de la fila afectada (ubicación, o el almacén si el renglón no la
    # trae) justo antes y después del movimiento, guardada al moverla. Nulo en
    # movimientos anteriores a este campo y en transferencias (afectan dos lados).
    cantidad_antes = models.DecimalField(max_digits=18, decimal_places=4, null=True, blank=True)
    cantidad_despues = models.DecimalField(max_digits=18, decimal_places=4, null=True, blank=True)

    class Meta:
        db_table = "movimiento_inventario_detalle"
        verbose_name = "Movimiento Inventario Detalle"
        verbose_name_plural = "Movimientos Inventario Detalle"

    def __str__(self):
        return str(self.id)

class inventario_reservas(models.Model):
    class Estado(models.TextChoices):
        ACTIVA = "ACTIVA", "Activa"
        APLICADA = "APLICADA", "Aplicada"
        LIBERADA = "LIBERADA", "Liberada"
        CANCELADA = "CANCELADA", "Cancelada"

    empresa = models.ForeignKey(Empresa, on_delete=models.PROTECT, related_name="inventario_reservas")
    sucursal = models.ForeignKey(Sucursal, on_delete=models.PROTECT, related_name="inventario_reservas")
    pedido_detalle = models.ForeignKey(PedidoDetalle, on_delete=models.CASCADE, related_name="inventario_reservas")
    pedido_detalle_talla = models.ForeignKey(PedidoDetalleTalla, on_delete=models.CASCADE, related_name="inventario_reservas")
    existencia = models.ForeignKey("Existencia", on_delete=models.PROTECT, related_name="inventario_reservas", null=True, blank=True)
    almacen = models.ForeignKey(Almacen, on_delete=models.PROTECT, related_name="inventario_reservas", null=True, blank=True)
    ubicacion = models.ForeignKey(Ubicacion, on_delete=models.PROTECT, related_name="inventario_reservas", null=True, blank=True)
    picking = models.ForeignKey("wms.Picking", on_delete=models.CASCADE, related_name="reservas_inventario", null=True, blank=True)
    transferencia = models.ForeignKey("wms.Transferencia", on_delete=models.CASCADE, related_name="reservas_inventario", null=True, blank=True)

    cantidad = models.DecimalField(max_digits=18, decimal_places=4)
    estado = models.CharField(max_length=20, choices=Estado.choices, default=Estado.ACTIVA)
    observaciones = models.TextField(max_length=150, null=True, blank=True)
    
    fecha_reserva = models.DateTimeField(auto_now_add=True, null=True, blank=True)
    fecha_aplicacion = models.DateTimeField(null=True, blank=True)
    fecha_devolucion = models.DateTimeField(null=True, blank=True)
    usuario = models.ForeignKey('usuarios.Usuario', on_delete=models.PROTECT)
    class Meta:
        db_table = "inventario_reservas"
        verbose_name = "Inventario Reserva"
        verbose_name_plural = "Inventario Reservas"

    def __str__(self):
        return str(self.id)
   


class CostoInventario(models.Model):
    """Costo promedio ponderado vigente de un artículo en una empresa (#809).

    Un renglón por artículo: producto sin variante, variante de catálogo o SKU de
    muestra (``variante_produccion``). Lo mueve sólo ``inventarios.services.costeo``.
    """

    empresa = models.ForeignKey(Empresa, on_delete=models.PROTECT, related_name="costos_inventario")
    producto = models.ForeignKey(Producto, on_delete=models.PROTECT, related_name="costos_inventario", null=True, blank=True)
    producto_variante = models.ForeignKey(
        ProductoVariante, on_delete=models.PROTECT, related_name="costos_inventario", null=True, blank=True
    )
    variante_produccion = models.ForeignKey(
        "catalogo.VarianteProductoProduccion", on_delete=models.PROTECT, related_name="costos_inventario", null=True, blank=True
    )
    costo_promedio = models.DecimalField(max_digits=18, decimal_places=8, default=0)
    actualizado_en = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "costos_inventario"
        verbose_name = "Costo de inventario"
        verbose_name_plural = "Costos de inventario"
        constraints = [
            models.UniqueConstraint(
                fields=["empresa", "variante_produccion"],
                condition=models.Q(variante_produccion__isnull=False),
                name="uq_costo_inv_variante_produccion",
            ),
            models.UniqueConstraint(
                fields=["empresa", "producto_variante"],
                condition=models.Q(producto_variante__isnull=False, variante_produccion__isnull=True),
                name="uq_costo_inv_producto_variante",
            ),
            models.UniqueConstraint(
                fields=["empresa", "producto"],
                condition=models.Q(producto_variante__isnull=True, variante_produccion__isnull=True),
                name="uq_costo_inv_producto",
            ),
        ]

    def __str__(self):
        return f"{self.pk}: {self.costo_promedio}"


class HistorialCostoInventario(models.Model):
    """Cada cambio del costo promedio: cuándo, de cuánto a cuánto y qué entrada lo movió (#809)."""

    costo_inventario = models.ForeignKey(CostoInventario, on_delete=models.CASCADE, related_name="historial")
    fecha = models.DateTimeField(auto_now_add=True)
    origen = models.CharField(max_length=30)
    costo_anterior = models.DecimalField(max_digits=18, decimal_places=8)
    costo_nuevo = models.DecimalField(max_digits=18, decimal_places=8)
    existencia_previa = models.DecimalField(max_digits=18, decimal_places=4)
    cantidad_entrada = models.DecimalField(max_digits=18, decimal_places=4)
    costo_entrada = models.DecimalField(max_digits=18, decimal_places=8)
    movimiento_detalle = models.ForeignKey(
        MovimientoInventarioDetalle, on_delete=models.SET_NULL, related_name="historial_costos", null=True, blank=True
    )

    class Meta:
        db_table = "historial_costos_inventario"
        verbose_name = "Historial de costo de inventario"
        verbose_name_plural = "Historial de costos de inventario"
        ordering = ["-fecha", "-id"]
        indexes = [models.Index(fields=["costo_inventario", "-fecha"], name="ix_hist_costo_inv_fecha")]

    def __str__(self):
        return f"{self.costo_anterior} -> {self.costo_nuevo}"

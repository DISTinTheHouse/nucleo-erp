from django.contrib.postgres.indexes import OpClass
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models.functions import Now, Upper
from nucleo.indices import GinIndexSoloPostgres
from django.conf import settings
from nucleo.models import StatusLifecycleModel
from nucleo.models import Empresa, SatRegimenFiscal, SatUsoCfdi, SatFormaPago, SatMetodoPago, Moneda, Sucursal
from simple_history.models import HistoricalRecords

class Cliente(StatusLifecycleModel):
    empresa = models.ForeignKey(Empresa, on_delete=models.PROTECT, related_name="clientes", null=True, blank=True)
    vendedores = models.ManyToManyField(settings.AUTH_USER_MODEL, related_name="clientes_asignados", blank=True)
    razon_social = models.CharField(max_length=255, blank=True)
    nombre = models.CharField(max_length=150)
    telefono = models.CharField(max_length=20, blank=True)
    correo = models.EmailField(max_length=254, blank=True)
    rfc = models.CharField(max_length=13, blank=True)
    sat_regimen_fiscal = models.ForeignKey(SatRegimenFiscal, on_delete=models.CASCADE, related_name="clientes", null=True, blank=True)
    direccion_fiscal = models.CharField(max_length=255, blank=True)
    colonia = models.CharField(max_length=120, blank=True)
    codigo_postal = models.CharField(max_length=10, blank=True)
    ciudad = models.CharField(max_length=120, blank=True)
    estado = models.CharField(max_length=120, blank=True)
    giro_empresarial = models.CharField(max_length=150, blank=True)
    activo = models.BooleanField(default=True)

    sat_uso_cfdi = models.ForeignKey(SatUsoCfdi, on_delete=models.CASCADE, related_name="clientes", null=True, blank=True)

    clave = models.CharField(max_length=20, blank=True, null=True)
    numero_exterior = models.CharField(max_length=20, blank=True, null=True)
    numero_interior = models.CharField(max_length=20, blank=True, null=True)
    delegacion = models.CharField(max_length=120, blank=True, null=True)
    contacto = models.CharField(max_length=150, blank=True, null=True)
    telefono_2 = models.CharField(max_length=20, blank=True, null=True)
    pais = models.CharField(max_length=3, default="MEX", blank=True, null=True)
    curp = models.CharField(max_length=18, blank=True, null=True)
    pais_cel = models.CharField(max_length=5, blank=True, null=True)
    celular = models.CharField(max_length=20, blank=True, null=True)
    web = models.URLField(max_length=255, blank=True, null=True)
    sucursal = models.ForeignKey(Sucursal, on_delete=models.PROTECT, related_name="clientes", null=True, blank=True)
    # Id del cliente en Facturama (``terceros/facturama.py``).
    facturama_id = models.CharField(max_length=60, null=True, blank=True)

    dias_credito = models.PositiveIntegerField(default=0, validators=[MaxValueValidator(365)])
    limite_credito = models.DecimalField(max_digits=14, decimal_places=2, default=0, validators=[MinValueValidator(0)])
    # Alta del cliente (EC-817). NULL-able: los clientes de antes de este campo
    # la toman de su registro ``+`` del historial (migración 0024); los que son
    # anteriores al historial (django-simple-history) no tienen y quedan NULL.
    # ``db_default``: un INSERT que omite la columna (el código anterior a este
    # campo, entre la migración y el deploy) también recibe la hora del alta.
    created_at = models.DateTimeField(auto_now_add=True, null=True, db_default=Now())
    history = HistoricalRecords()

    class Meta:
        db_table = "clientes"
        verbose_name = "Cliente"
        verbose_name_plural = "Clientes"
        indexes = [
            # ``clientes/kpis/`` cuenta las altas del mes dentro de una empresa.
            # (``empresa_id`` ya tiene el índice de su FK.)
            models.Index(fields=["created_at"], name="clientes_created_at_idx"),
            # Trigram GIN para el buscador global (``/api/v1/search/``): acelera
            # el ``icontains`` sobre los tres campos de texto del cliente. Estos
            # mismos índices sirven a la búsqueda de Cotización, que no tiene
            # folio y sólo se busca a través de ``cliente__nombre`` /
            # ``cliente__razon_social``.
            #
            # Son de EXPRESIÓN sobre ``UPPER(col)``, no sobre la columna: en
            # PostgreSQL Django compila ``icontains`` como
            # ``UPPER("col"::text) LIKE UPPER(%s)`` —no ``ILIKE`` — y un índice
            # sobre la columna cruda no sirve a ese predicado (verificado con
            # EXPLAIN y ``enable_seqscan = off``). Sólo existen en PostgreSQL:
            # ver ``nucleo.indices``.
            GinIndexSoloPostgres(
                OpClass(Upper("nombre"), name="gin_trgm_ops"),
                name="clientes_nombre_upper_trgm",
            ),
            GinIndexSoloPostgres(
                OpClass(Upper("razon_social"), name="gin_trgm_ops"),
                name="clientes_rsocial_upper_trgm",
            ),
            GinIndexSoloPostgres(
                OpClass(Upper("correo"), name="gin_trgm_ops"),
                name="clientes_correo_upper_trgm",
            ),
        ]

    def __str__(self):
        return str(self.id)

    def save(self, *args, **kwargs):
        # #1022: sin clave es NULL, nunca "" (el orden nulls-last los junta al final).
        if self.clave is not None:
            self.clave = self.clave.strip() or None
        super().save(*args, **kwargs)


class Proveedor(StatusLifecycleModel):
    class TipoProveedor(models.TextChoices):
        GENERAL = "General", "General"
        COMPRAS = "Compras", "Compras"
        IMPUESTOS = "Impuestos", "Impuestos"
        DATOS_BANCARIOS = "Datos Bancarios", "Datos Bancarios"
        VARIOS = "Varios", "Varios"
        PRODUCCION = "Produccion", "Produccion"

    empresa = models.ForeignKey(Empresa, on_delete=models.CASCADE, related_name="proveedores", null=True, blank=True)
    nombre = models.CharField(max_length=150)
    sat_regimen_fiscal = models.ForeignKey(SatRegimenFiscal, on_delete=models.CASCADE, related_name="proveedores")
    sat_forma_pago = models.ForeignKey(SatFormaPago, on_delete=models.CASCADE, related_name="proveedores")
    sat_metodo_pago = models.ForeignKey(SatMetodoPago, on_delete=models.CASCADE, related_name="proveedores")
    activo = models.BooleanField(default=True)
    fecha_alta = models.DateTimeField(auto_now_add=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True, null=True)
    #catalogo de proveedores
    codigo = models.CharField(max_length=30)
    razon_social = models.CharField(max_length=180)
    direccion = models.CharField(max_length=255, blank=True, null=True)
    colonia = models.CharField(max_length=120, blank=True, null=True)
    ciudad = models.CharField(max_length=120, blank=True, null=True)
    codigo_postal = models.CharField(max_length=10, blank=True, null=True)
    # Teléfono, contacto y correo: opcionales, vacíos si no se conocen.
    telefono = models.CharField(max_length=30, blank=True)
    estado = models.CharField(max_length=120, blank=True, null=True)
    fax = models.CharField(max_length=30, blank=True, null=True) #opcional
    contacto_principal = models.CharField(max_length=120, blank=True)
    observaciones = models.TextField(max_length=255, blank=True, null=True)
    curp = models.CharField(max_length=18, blank=True, null=True)
    rfc = models.CharField(max_length=20)
    email = models.EmailField(max_length=120, blank=True)
    tipo = models.CharField(max_length=50, choices=TipoProveedor.choices, default=TipoProveedor.GENERAL)
    # Maquilero (centro de confección externo): puede ser ``centro_confeccion``
    # de una OP. El listado filtra con ``?es_maquilero=true``.
    es_maquilero = models.BooleanField(default=False, db_index=True)
    # Qué nos surte o hace; un proveedor puede tener varias. ``db_default``: el
    # código anterior sigue insertando mientras la migración ya corrió.
    es_proveedor_mp = models.BooleanField("Compras de materia prima", default=False, db_default=False)
    es_proveedor_pt = models.BooleanField("Compras de producto terminado", default=False, db_default=False)
    es_bordador = models.BooleanField("Centro de bordado", default=False, db_default=False)
    es_internacional = models.BooleanField("Compras internacionales", default=False, db_default=False)
    # Qué se le compra en el extranjero; solo con ``es_internacional``.
    internacional_telas = models.BooleanField(default=False, db_default=False)
    internacional_avios = models.BooleanField(default=False, db_default=False)
    internacional_prendas = models.BooleanField(default=False, db_default=False)
    pais = models.CharField("País", max_length=60, blank=True, default="", db_default="")
    tax_id = models.CharField("Tax ID", max_length=40, blank=True, default="", db_default="")
    #condiciones
    lista_precios = models.PositiveSmallIntegerField(default=1)
    descuento_monto = models.DecimalField(max_digits=12,decimal_places=2, default=0)
    descuento_porcentaje = models.DecimalField(max_digits=5,decimal_places=2, default=0)
    plazo_dias = models.PositiveIntegerField(default=0, help_text="Plazo de crédito acordado con el proveedor.")
    aplicar_a = models.CharField(max_length=50, blank=True)
    limite_credito = models.DecimalField(max_digits=14, decimal_places=2, default=0.00)
    cuenta_contable = models.CharField(max_length=20, blank=True)
    moneda = models.ForeignKey(Moneda, on_delete=models.CASCADE, related_name="proveedores")

    dias_credito = models.IntegerField(default=0)
    #acumulados
    plazo_real_dias = models.PositiveIntegerField(default=0, help_text="Promedio real de días utilizados para pagar.")
    fecha_ultima_compra = models.DateField(null=True,blank=True)
    fecha_ultimo_pago = models.DateField(null=True,blank=True)
    saldo_anterior = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    fecha_baja = models.DateField(null=True,blank=True)
    saldo_actual = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    saldo_acumulado = models.DecimalField(max_digits=15, decimal_places=2, default=0)

    history = HistoricalRecords()

    class Meta:
        db_table = "proveedores"
        verbose_name = "Proveedor"
        verbose_name_plural = "Proveedores"
        constraints = [
            models.UniqueConstraint(fields=["empresa", "codigo"], name="uq_proveedor_empresa_codigo"),
        ]

    @staticmethod
    def siguiente_codigo(empresa):
        """PROV00001, PROV00002... por empresa. Llamar dentro de una transacción:
        bloquea la empresa para que dos altas simultáneas no tomen el mismo número.
        Cuenta también los dados de baja, para no reutilizar su código."""
        Empresa.objects.select_for_update().filter(pk=empresa.pk).first()
        ultimo = max(
            (int(c[4:]) for c in Proveedor.objects.filter(
                empresa=empresa, codigo__iregex=r"^PROV[0-9]+$"
            ).values_list("codigo", flat=True)),
            default=0,
        )
        return f"PROV{ultimo + 1:05d}"
    
    def __str__(self):
        return str(self.id)

class DireccionCliente(StatusLifecycleModel):
    destinatario = models.CharField(max_length=150)
    empresa_envio = models.CharField(max_length=150)
    telefono_envio = models.CharField(max_length=20)
    celular_envio = models.CharField(max_length=20)
    direccion_envio = models.CharField(max_length=255)
    colonia_envio = models.CharField(max_length=120)
    codigo_postal = models.CharField(max_length=10)
    ciudad_envio = models.CharField(max_length=120)
    estado_envio = models.CharField(max_length=120)
    referencias = models.TextField(blank=True, null=True)
    cliente = models.ForeignKey(Cliente, on_delete=models.CASCADE, related_name="direcciones")
    empresa = models.ForeignKey(Empresa, on_delete=models.CASCADE, related_name="direcciones_clientes")
    is_default = models.BooleanField(default=False)
    activo = models.BooleanField(default=True, blank=True)

    history = HistoricalRecords()

    class Meta:
        db_table = "direcciones_cliente"
        verbose_name = "Direccion Cliente"
        verbose_name_plural = "Direcciones Clientes"
        constraints = [
            # #1956: a lo más una predeterminada activa por cliente.
            models.UniqueConstraint(
                fields=["cliente"], condition=models.Q(is_default=True, activo=True),
                name="uq_direccion_default_por_cliente",
            ),
        ]

    def soft_delete(self):
        """La baja pierde la marca de predeterminada (#1956): no se asciende otra en su lugar
        y, si se restaura, no compite con la que se haya elegido después."""
        self.activo = False
        self.is_default = False
        self.save(update_fields=["activo", "is_default"])

    def restore(self):
        """Vuelve sin la marca, también una dada de baja antes de #1956."""
        self.activo = True
        self.is_default = False
        self.save(update_fields=["activo", "is_default"])

class Transportista(models.Model):
    empresa = models.ForeignKey(Empresa, on_delete=models.CASCADE, related_name="transportistas")

    class Meta:
        db_table = "transportistas"
        verbose_name = "Transportista"
        verbose_name_plural = "Transportistas"

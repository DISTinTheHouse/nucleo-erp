from django.contrib.postgres.indexes import OpClass
from django.core.validators import MinLengthValidator
from django.db import models
from django.db.models.functions import Upper
from nucleo.indices import GinIndexSoloPostgres, IndexSoloPostgres
from nucleo.models import Empresa, UnidadMedida, Impuesto, SatClaveProdServ, SatClaveUnidad, StatusLifecycleModel
from simple_history.models import HistoricalRecords

class TipoProducto(models.Model):
    """Qué es el producto: MP, PT, SERVICIO, COMPRAS. Global (igual para toda empresa);
    lo administra el superusuario. Vive en ``Producto``, no en la variante: color y
    talla no cambian el tipo."""
    codigo = models.CharField(max_length=50, unique=True)
    nombre = models.CharField(max_length=100, blank=True, default="")
    activo = models.BooleanField(default=True)

    history = HistoricalRecords()

    class Meta:
        db_table = "tipo_producto"
        verbose_name = "Tipo Producto"
        verbose_name_plural = "Tipos Producto"

    def __str__(self):
        return self.codigo

class CategoriaProducto(models.Model):
    class Linea(models.TextChoices):
        """Línea comercial. Agrupa categorías; no cambia SKU, tallas ni procesos."""
        INDUSTRIAL = "INDUSTRIAL", "Industrial"
        EMPRESARIAL = "EMPRESARIAL", "Empresarial"
        ROPA_FRIO = "ROPA_FRIO", "Ropa de frío"
        EJECUTIVO = "EJECUTIVO", "Ejecutivo"
        SERVICIOS = "SERVICIOS", "Servicios"
        EPP = "EPP", "EPP"
        OTROS = "OTROS", "Otros"

    empresa = models.ForeignKey(Empresa, on_delete=models.CASCADE, related_name="categorias_producto")
    nombre = models.CharField(max_length=100)
    # Vacía = materia prima (TELAS, AVIOS).
    linea = models.CharField(max_length=20, choices=Linea.choices, blank=True, default="")
    codigo = models.CharField(max_length=3)
    descripcion = models.CharField(max_length=150)
    unidad_medida = models.ForeignKey(
        UnidadMedida, on_delete=models.SET_NULL, related_name="categorias_producto", null=True, blank=True,
    )
    activo = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    tallas = models.ManyToManyField(
        "Talla",
        through="CategoriaProductoTalla",
        related_name="categorias_producto",
        blank=True,
    )

    history = HistoricalRecords()

    class Meta:
        db_table = "categorias_producto"
        verbose_name = "Categoria Producto"
        verbose_name_plural = "Categorias Producto"

    def __str__(self):
        return self.nombre

class Color(models.Model):
    nombre = models.CharField(max_length=50)
    codigo = models.CharField(max_length=3)
    codigo_hex = models.CharField(max_length=7)
    pantone = models.CharField(max_length=20, blank=True, default="")
    # Clave del color en los SKU del catálogo oficial de Proscai (``MAR``, ``M/R``): los
    # 3 caracteres que siguen al ``cod_proscai`` del producto. Casi nunca es ``codigo``
    # (``MAR`` contra ``703``). Nula = sin clave: el onboarding no arma SKU oficial (EC-1057).
    cod_proscai = models.CharField(
        max_length=3, null=True, blank=True, validators=[MinLengthValidator(3)],
    )
    activo = models.BooleanField(default=True)

    history = HistoricalRecords()

    class Meta:
        db_table = "colores"
        constraints = [
            # Una clave por color: el SKU oficial se lee de vuelta por ella (``sku_base_proscai``).
            models.UniqueConstraint(
                fields=["cod_proscai"], condition=models.Q(cod_proscai__isnull=False), name="uq_color_cod_proscai",
            ),
        ]
        verbose_name = "Color"
        verbose_name_plural = "Colores"
    
    def __str__(self):
        return self.nombre

class Talla(models.Model):
    nombre = models.CharField(max_length=50)
    # Clave de la talla en los SKU del catálogo oficial de Proscai: lo que sigue al color.
    # Casi siempre es ``nombre``; no en ``2XCH`` (``2XC``). Nula = sin clave (EC-1057).
    cod_proscai = models.CharField(max_length=10, null=True, blank=True)
    activo = models.BooleanField(default=True)

    history = HistoricalRecords()

    class Meta:
        db_table = "tallas"
        constraints = [
            models.UniqueConstraint(
                fields=["cod_proscai"], condition=models.Q(cod_proscai__isnull=False), name="uq_talla_cod_proscai",
            ),
        ]
        verbose_name = "Talla"
        verbose_name_plural = "Tallas"

    def __str__(self):
        return self.nombre

class CategoriaProductoTalla(models.Model):
    categoria_producto = models.ForeignKey(CategoriaProducto, on_delete=models.CASCADE, related_name="tallas_permitidas")
    talla = models.ForeignKey(Talla, on_delete=models.CASCADE, related_name="categorias_permitidas")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "categorias_producto_tallas"
        verbose_name = "Talla por Categoria"
        verbose_name_plural = "Tallas por Categoria"
        constraints = [
            models.UniqueConstraint(fields=["categoria_producto", "talla"], name="uq_categoria_producto_talla"),
        ]

    def __str__(self):
        return f"{self.categoria_producto.nombre} - {self.talla.nombre}"

class Producto(models.Model):
    empresa = models.ForeignKey(Empresa, on_delete=models.CASCADE, related_name="productos")
    categoria_producto = models.ForeignKey(CategoriaProducto, on_delete=models.CASCADE, related_name="productos", null=True, blank=True)
    unidad_medida = models.ForeignKey(UnidadMedida, on_delete=models.CASCADE, related_name="productos", null=True, blank=True)
    impuesto = models.ForeignKey(Impuesto, on_delete=models.CASCADE, related_name="productos", null=True, blank=True)
    sat_prodserv = models.ForeignKey(SatClaveProdServ, on_delete=models.CASCADE, related_name="productos", null=True, blank=True)
    sat_unidad = models.ForeignKey(SatClaveUnidad, on_delete=models.CASCADE, related_name="productos", null=True, blank=True)
    nombre = models.CharField(max_length=100)
    descripcion = models.CharField(max_length=150, blank=True, default="")
    activo = models.BooleanField(default=True)
    # Obligatorio; PROTECT: borrar un tipo en uso ya no borra sus productos.
    tipo = models.ForeignKey(
        TipoProducto, on_delete=models.PROTECT, related_name="productos", limit_choices_to={"activo": True},
        null=True, blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    # campos para costo
    # costo_base = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    precio_base = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    cod_proscai = models.CharField(max_length=50, blank=True, default="")
    codigo = models.CharField(max_length=5, null=True, blank=True)
    # Catálogo oficial de compras (MP y PT): lo marca la carga del Excel oficial.
    # ``db_default`` agrega la columna sin reescribir la tabla.
    es_compras = models.BooleanField("Es de compras", default=False, db_default=False)

    history = HistoricalRecords()

    # Claves SAT de la prenda terminada si el alta no trae las suyas: sin ellas
    # la factura no se timbra. No aplica a materia prima (línea vacía) ni a
    # SERVICIOS, que necesitan otra clave.
    SAT_PRENDA_DEFECTO = ("53102700", "H87")  # Uniformes / Pieza

    def _completar_claves_sat(self):
        categoria = self.categoria_producto
        if categoria is None or categoria.linea in ("", CategoriaProducto.Linea.SERVICIOS):
            return
        if self.sat_prodserv_id is None:
            self.sat_prodserv = SatClaveProdServ.objects.filter(codigo=self.SAT_PRENDA_DEFECTO[0]).first()
        if self.sat_unidad_id is None:
            self.sat_unidad = SatClaveUnidad.objects.filter(codigo=self.SAT_PRENDA_DEFECTO[1]).first()

    def save(self, *args, **kwargs):
        if self._state.adding:
            self._completar_claves_sat()
        super().save(*args, **kwargs)

    @staticmethod
    def identificador_de(codigo, cod_proscai):
        """Código del producto en documentos y etiquetas (``IdentificationNumber`` del
        CFDI, etiquetas RFID y su buscador): ``codigo`` y, si está vacío, ``cod_proscai``.

        Va al revés que ``clave_material_de`` a propósito (#1689, EC-1056): en el
        catálogo de desarrollo ``codigo`` es el correlativo único de las altas y
        ``cod_proscai`` una referencia que se repite, así que el documento y la etiqueta
        llevan ``codigo``; en el oficial ``codigo`` va vacío y queda ``cod_proscai``
        (EC-1057). Recorta espacios y da ``""`` sin ninguno: cada llamador pone su
        respaldo. Para filas de ``values()``; con la instancia, ``identificador``."""
        return (codigo or "").strip() or (cod_proscai or "").strip()

    @staticmethod
    def clave_material_de(codigo, cod_proscai):
        """Clave del material en compras y producción (necesidades, pre-órdenes,
        resurtido, disponibilidad, hoja de la OP): ``cod_proscai`` y, si está vacío,
        ``codigo``. Es la clave de Proscai, la que reconoce el operario (EC-1056); por
        eso va al revés que ``identificador_de``. Recorta espacios y da ``""`` sin
        ninguno. Para filas de ``values()``; con la instancia, ``clave_material``."""
        return (cod_proscai or "").strip() or (codigo or "").strip()

    @property
    def identificador(self):
        return self.identificador_de(self.codigo, self.cod_proscai)

    @property
    def clave_material(self):
        return self.clave_material_de(self.codigo, self.cod_proscai)

    class Meta:
        db_table = "productos"
        verbose_name = "Producto"
        verbose_name_plural = "Productos"
        indexes = [
            # Buscador global (``/api/v1/search/``). Índices de EXPRESIÓN sobre
            # ``UPPER(col)``: Django compila ``istartswith``/``icontains`` como
            # ``UPPER("col"::text) LIKE UPPER(%s)``, que ni un índice sobre la
            # columna cruda ni el ``_like`` de un campo ``unique`` pueden servir.
            # Mismo patrón que ``ventas.Pedido`` (ver ``nucleo/api/search.py``).
            # Sólo existen en PostgreSQL: ver
            # ``nucleo.indices``.
            # - ``nombre`` (NOMBRE, subcadena, vía ``producto__nombre``): GIN trigram.
            #   OJO: hoy el buscador sólo consulta este campo dentro de un OR que
            #   cruza ``variantes_producto`` y ``productos``, y ese OR no puede usar
            #   índices de una sola tabla (ver la entrada ``producto`` en
            #   ``nucleo/api/search.py``).
            GinIndexSoloPostgres(
                OpClass(Upper("nombre"), name="gin_trgm_ops"),
                name="productos_nombre_upper_trgm",
            ),
            # - ``cod_proscai`` (subcadena): GIN trigram para ``producto-variante/?q=`` y
            #   ``selector/?q=``, que buscan también por el código del producto en una
            #   subconsulta propia de ``productos``.
            GinIndexSoloPostgres(
                OpClass(Upper("cod_proscai"), name="gin_trgm_ops"),
                name="productos_codpro_upper_trgm",
            ),
        ]
    
    def __str__(self):
        return self.nombre

class ProductoVariante(models.Model):
    producto = models.ForeignKey(Producto, on_delete=models.CASCADE, related_name="variantes")
    nombre = models.CharField(max_length=150, blank=True, default="")
    empresa = models.ForeignKey(Empresa, on_delete=models.CASCADE, related_name="variantes")
    color = models.ForeignKey(Color, on_delete=models.CASCADE, related_name="variantes")
    talla = models.ForeignKey(Talla, on_delete=models.CASCADE, related_name="variantes", null=True, blank=True)
    # Único por empresa, no global: el SKU se arma con datos que se repiten
    # entre empresas (código de categoría, color, talla) (#765).
    sku = models.CharField(max_length=50, db_index=True)
    cod_proscai = models.CharField(max_length=50, blank=True, default="")
    precio_base = models.DecimalField(max_digits=10, decimal_places=2)
    activo = models.BooleanField(default=True)

    history = HistoricalRecords()

    class Meta:
        db_table = "variantes_producto"
        constraints = [
            models.UniqueConstraint(fields=["empresa", "sku"], name="uq_variante_empresa_sku"),
        ]
        verbose_name = "Variante Producto"
        verbose_name_plural = "Variantes Producto"
        indexes = [
            # Buscador global (``/api/v1/search/``). Índices de EXPRESIÓN sobre
            # ``UPPER(col)``: Django compila ``istartswith``/``icontains`` como
            # ``UPPER("col"::text) LIKE UPPER(%s)``, que ni un índice sobre la
            # columna cruda ni el ``_like`` de un campo ``unique`` pueden servir.
            # Mismo patrón que ``ventas.Pedido`` (ver ``nucleo/api/search.py``).
            # Sólo existen en PostgreSQL: ver
            # ``nucleo.indices``.
            # - ``sku`` (CÓDIGO, prefijo): btree ``text_pattern_ops``.
            # - ``nombre`` (NOMBRE, subcadena): GIN trigram.
            IndexSoloPostgres(
                OpClass(Upper("sku"), name="text_pattern_ops"),
                name="variantes_sku_upper_like",
            ),
            GinIndexSoloPostgres(
                OpClass(Upper("nombre"), name="gin_trgm_ops"),
                name="variantes_nombre_upper_trgm",
            ),
            # - ``sku`` y ``cod_proscai`` (subcadena): GIN trigram para
            #   ``producto-variante/?q=`` y ``selector/?q=``. Con el catálogo oficial
            #   (~53 mil variantes) recorrer la tabla con ``UPPER(...) LIKE`` costaba
            #   ~0.3 s por consulta; con estos índices y los de ``nombre``, milisegundos
            #   a partir de 3 caracteres (con menos, pg_trgm no tiene trigramas que usar).
            GinIndexSoloPostgres(
                OpClass(Upper("sku"), name="gin_trgm_ops"),
                name="variantes_sku_upper_trgm",
            ),
            GinIndexSoloPostgres(
                OpClass(Upper("cod_proscai"), name="gin_trgm_ops"),
                name="variantes_codpro_upper_trgm",
            ),
        ]

    @property
    def nombre_completo(self):
        partes = [self.producto.nombre, self.color.nombre]
        if self.talla_id:
            partes.append(self.talla.nombre)
        return " - ".join(partes)

    @staticmethod
    def clave_material_de(sku, cod_proscai):
        """Clave de la variante cuando es el color de una materia prima (BOM, consumo,
        pre-orden, necesidades): ``cod_proscai`` y, si está vacío, ``sku``. Es el código
        de artículo de Proscai, el mismo criterio que ``Producto.clave_material_de``."""
        return (cod_proscai or "").strip() or (sku or "").strip()

    @staticmethod
    def nombre_material_de(producto_nombre, color_nombre):
        """El material con su color (``"SHIFON - NEGRO"``), como ``nombre_completo``
        sin talla. Para filas de ``values()``."""
        return " - ".join(p for p in (producto_nombre, color_nombre) if p)

    def save(self, *args, **kwargs):
        self.nombre = self.nombre_completo
        super().save(*args, **kwargs)

    def __str__(self):
        return self.nombre_completo

class VarianteProductoProduccion(StatusLifecycleModel):
    """SKU de producción nacido de una muestra (``PedidoDetalle.producto_nombre_externo``),
    antes de que exista -- o sin que nunca llegue a existir -- su equivalente en el
    catálogo real (``catalogo.Producto``/``ProductoVariante``).

    Vive en tabla separada a propósito (ver ``DOCS/arquitectura/dbdiagram.io.md``,
    sección CATALOGO): un listado o búsqueda de catálogo NO debe traer muestras que
    tal vez nunca se vendan de nuevo. ``aplica_catalogo`` = se promovió a catálogo
    real al generarlo (``variante-onboarding`` con ``alta_catalogo``); su producto
    queda en ``producto_base``.
    """
    empresa = models.ForeignKey(Empresa, on_delete=models.CASCADE, related_name="variantes_produccion")
    # Nullable: se crea desde el detalle del pedido especial, antes de que exista
    # una OP (``produccion.api.views.PedidoEspecialViewSet.variante_onboarding``).
    op = models.ForeignKey('produccion.OrdenProduccion', on_delete=models.CASCADE, null=True, blank=True, related_name="variantes_produccion")
    # Línea de muestra que originó este SKU -- de aquí sale el "ya existe SKU"
    # que consume ``PedidoEspecialDetailSerializer`` sin reconsultar nada más.
    pedido_detalle = models.ForeignKey('ventas.PedidoDetalle', on_delete=models.CASCADE, null=True, blank=True, related_name="variantes_produccion")
    producto_base = models.ForeignKey(Producto, on_delete=models.CASCADE, null=True, blank=True, related_name="variantes_produccion")
    color = models.ForeignKey(Color, on_delete=models.CASCADE, null=True, blank=True, related_name="variantes_produccion")
    talla = models.ForeignKey(Talla, on_delete=models.CASCADE, null=True, blank=True, related_name="variantes_produccion")

    nombre = models.CharField(max_length=150, blank=True, default="")
    sku = models.CharField(max_length=50, unique=True, null=True, blank=True)
    aplica_catalogo = models.BooleanField(default=False)

    history = HistoricalRecords()

    class Meta:
        db_table = "variantes_producto_produccion"
        verbose_name = "Variante Producto Produccion"
        verbose_name_plural = "Variantes Producto Produccion"
        constraints = [
            models.UniqueConstraint(
                fields=["pedido_detalle", "talla"],
                name="uq_variante_produccion_pedido_detalle_talla",
            )
        ]




class CategoriaProductoProceso(models.Model):
    """Matriz de compatibilidad prenda/proceso (EC-572).

    Una fila = la ``categoria_producto`` admite ``proceso``; si trae ``ubicacion``
    sólo admite el proceso en esa ubicación (vacía = en cualquiera). Una categoría
    con alguna fila activa solo admite los procesos que tiene; una categoría sin
    filas activas no se restringe (EC-575, ver ``catalogo.compatibilidad``).
    """

    class Proceso(models.TextChoices):
        BORDADO = "bordado", "Bordado"
        REFLEJANTE = "reflejante", "Reflejante"
        CORTE_MANGA = "corte_manga", "Corte de manga"

    empresa = models.ForeignKey(Empresa, on_delete=models.CASCADE, related_name="categoria_producto_procesos")
    categoria_producto = models.ForeignKey(CategoriaProducto, on_delete=models.CASCADE, related_name="procesos_permitidos")
    proceso = models.CharField(max_length=20, choices=Proceso.choices)
    ubicacion = models.CharField(max_length=100, blank=True, default="")
    activo = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "categorias_producto_procesos"
        verbose_name = "Proceso por Categoria"
        verbose_name_plural = "Procesos por Categoria"
        constraints = [
            models.UniqueConstraint(
                fields=["categoria_producto", "proceso", "ubicacion"],
                condition=models.Q(activo=True),
                name="uq_categoria_proceso_ubicacion_activo",
            ),
        ]

    def __str__(self):
        return f"{self.categoria_producto_id} - {self.proceso} {self.ubicacion}".strip()

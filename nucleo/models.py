import zlib

from django.contrib.postgres.indexes import OpClass
from django.db import connection, models, transaction
from django.db.models.functions import Upper
from nucleo.indices import GinIndexSoloPostgres, sin_acentos
from nucleo.choices import StatusChoices

class StatusLifecycleModel(models.Model):
    activo = models.BooleanField(default=True)

    class Meta:
        abstract = True

    def restore(self):
        self.activo = True
        self.save(update_fields=['activo'])

    def soft_delete(self):
        self.activo = False
        self.save(update_fields=['activo'])

# =========================
# CATÁLOGOS BASE (globales)
# =========================

class Moneda(StatusLifecycleModel):
    # Relación opcional con Empresa.
    # Si es NULL, es una moneda GLOBAL (del sistema).
    # Si tiene valor, es una moneda privada de esa empresa.
    empresa = models.ForeignKey('Empresa', on_delete=models.CASCADE, null=True, blank=True, related_name='monedas_privadas')
    
    codigo_iso = models.CharField(max_length=3)  # Quitamos unique=True global
    nombre = models.CharField(max_length=60)
    simbolo = models.CharField(max_length=10, blank=True, null=True)
    decimales = models.PositiveSmallIntegerField(default=2)
    activo = models.BooleanField(default=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "monedas"
        verbose_name = "Moneda"
        verbose_name_plural = "Monedas"
        ordering = ["codigo_iso"]
        constraints = [
            # Evitar duplicados dentro de la misma empresa
            models.UniqueConstraint(fields=['empresa', 'codigo_iso'], name='unique_moneda_empresa'),
            # Evitar duplicados en globales (empresa=null)
            # Nota: En algunos DBs (Postgres), null!=null, por lo que esto requiere validación en serializer o índice parcial.
            # Para simplificar y compatibilidad, lo manejaremos fuertemente en Serializer/Clean.
        ]

    def __str__(self):
        return self.codigo_iso

class Impuesto(models.Model):
    class Tipo(models.TextChoices):
        TRASLADADO = "trasladado", "Trasladado"
        RETENCION = "retencion", "Retención"

    codigo = models.CharField(max_length=20, unique=True)  # IVA16, ISR10, etc.
    nombre = models.CharField(max_length=100)
    tasa = models.DecimalField(max_digits=8, decimal_places=6, default=0)  # 0.160000
    tipo = models.CharField(max_length=20, choices=Tipo.choices, default=Tipo.TRASLADADO)
    activo = models.BooleanField(default=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "impuestos"
        verbose_name = "Impuesto"
        verbose_name_plural = "Impuestos"
        ordering = ["codigo"]

    def __str__(self):
        return f"{self.codigo}"

class UnidadMedida(models.Model):
    clave = models.CharField(max_length=10, unique=True)  # PZA, MTR, KG
    nombre = models.CharField(max_length=100)
    activo = models.BooleanField(default=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "unidades_medida"
        verbose_name = "Unidad de Medida"
        verbose_name_plural = "Unidades de Medida"
        ordering = ["clave"]

    def __str__(self):
        return self.clave

# =========================
# 0) NÚCLEO / MULTI-TENANT
# =========================

class Empresa(StatusLifecycleModel):
    id_empresa = models.BigAutoField(primary_key=True)

    codigo = models.SlugField(max_length=32, unique=True)  # tenant key para URLs/prefijos
    razon_social = models.CharField(max_length=255)
    nombre_comercial = models.CharField(max_length=255, blank=True, null=True)
    rfc = models.CharField(max_length=13, blank=True, null=True)

    email_contacto = models.EmailField(blank=True, null=True)
    telefono = models.CharField(max_length=30, blank=True, null=True)
    sitio_web = models.URLField(blank=True, null=True)

    moneda_base = models.ForeignKey(
        Moneda, on_delete=models.PROTECT, related_name="empresas", blank=True, null=True
    )
    timezone = models.CharField(max_length=64, default="America/Mexico_City")
    idioma = models.CharField(max_length=16, default="es-MX")

    activo = models.BooleanField(default=True)

    logo_url = models.URLField(blank=True, null=True)
    config_json = models.JSONField(default=dict, blank=True)

    # Domicilio fiscal (#1053). No es el lugar de expedición del CFDI (ése es el
    # CP de la sucursal). API: /api/v1/nucleo/empresa-actual/domicilio-fiscal/.
    fiscal_calle = models.CharField(max_length=255, blank=True, default="")
    fiscal_numero_exterior = models.CharField(max_length=30, blank=True, default="")
    fiscal_numero_interior = models.CharField(max_length=30, blank=True, default="")
    fiscal_colonia = models.CharField(max_length=120, blank=True, default="")
    fiscal_localidad = models.CharField(max_length=120, blank=True, default="")
    fiscal_municipio = models.CharField(max_length=120, blank=True, default="")
    fiscal_estado = models.CharField(max_length=120, blank=True, default="")
    fiscal_pais = models.CharField(max_length=3, blank=True, default="MEX")
    fiscal_codigo_postal = models.CharField(max_length=5, blank=True, default="")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    deleted_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        db_table = "empresas"
        verbose_name = "Empresa"
        verbose_name_plural = "Empresas"
        indexes = [
            models.Index(fields=["codigo"]),
            models.Index(fields=["activo"]),
        ]

    def __str__(self):
        return self.codigo or f"Empresa {self.pk}"

class Sucursal(StatusLifecycleModel):
    id_sucursal = models.BigAutoField(primary_key=True)

    empresa = models.ForeignKey(Empresa, on_delete=models.PROTECT, related_name="sucursales")
    codigo = models.CharField(max_length=50)  # unique por empresa
    nombre = models.CharField(max_length=255)

    telefono = models.CharField(max_length=30, blank=True, null=True)
    email = models.EmailField(blank=True, null=True)

    direccion_linea1 = models.CharField(max_length=255, blank=True, null=True)
    direccion_linea2 = models.CharField(max_length=255, blank=True, null=True)
    ciudad = models.CharField(max_length=100, blank=True, null=True)
    estado = models.CharField(max_length=100, blank=True, null=True)
    cp = models.CharField(max_length=20, blank=True, null=True)
    pais = models.CharField(max_length=100, blank=True, null=True)

    lat = models.DecimalField(max_digits=10, decimal_places=7, blank=True, null=True)
    lng = models.DecimalField(max_digits=10, decimal_places=7, blank=True, null=True)

    activo = models.BooleanField(default=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "sucursales"
        verbose_name = "Sucursal"
        verbose_name_plural = "Sucursales"
        constraints = [
            models.UniqueConstraint(fields=["empresa", "codigo"], name="uq_sucursal_empresa_codigo"),
            models.UniqueConstraint(fields=["empresa", "nombre"], name="uq_sucursal_empresa_nombre"),
        ]
        indexes = [
            models.Index(fields=["empresa", "codigo"]),
            models.Index(fields=["empresa", "activo"]),
        ]

    def __str__(self):
        return f"{self.empresa.codigo} - {self.nombre}"

class Departamento(StatusLifecycleModel):
    id_departamento = models.BigAutoField(primary_key=True)

    empresa = models.ForeignKey(Empresa, on_delete=models.PROTECT, related_name="departamentos")
    sucursal = models.ForeignKey(Sucursal, on_delete=models.PROTECT, related_name="departamentos")

    codigo = models.CharField(max_length=50)  # <- obligatorio
    nombre = models.CharField(max_length=255)
    activo = models.BooleanField(default=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "departamentos"
        verbose_name = "Departamento"
        verbose_name_plural = "Departamentos"
        constraints = [
            models.UniqueConstraint(fields=["sucursal", "codigo"], name="uq_departamento_sucursal_codigo"),
            # opcional recomendado:
            # models.UniqueConstraint(fields=["sucursal", "nombre"], name="uq_departamento_sucursal_nombre"),
        ]
        indexes = [
            models.Index(fields=["empresa", "activo"]),
        ]

    def __str__(self):
        return f"{self.sucursal.nombre} - {self.nombre}"
    
    def perform_destroy(self, instance):
        instance.soft_delete()

ANIO = "{anio}"  # marcador de año en prefijo/sufijo de SerieFolio (#1142)


# #1957: espacio del candado consultivo de los folios que se toman con ``tomar_folio_libre``
# (WMS usa el 1245, notas de crédito el 1890 y facturas el 1904).
CANDADO_FOLIOS = 1957
# Folios que se revisan por consulta al saltar ocupados, y consultas antes de rendirse.
LOTE_FOLIOS_OCUPADOS = 500
MAX_LOTES_FOLIOS_OCUPADOS = 100


class SerieFolio(StatusLifecycleModel):
    id_serie_folio = models.BigAutoField(primary_key=True)

    empresa = models.ForeignKey(Empresa, on_delete=models.PROTECT, related_name="series_folios")
    sucursal = models.ForeignKey(Sucursal, on_delete=models.PROTECT, related_name="series_folios")

    tipo_documento = models.CharField(max_length=50)  # PEDIDO, FACTURA, OC, OP, etc.
    serie = models.CharField(max_length=20)
    folio_actual = models.PositiveIntegerField(default=0)

    folio_inicial = models.PositiveIntegerField(blank=True, null=True)
    folio_final = models.PositiveIntegerField(blank=True, null=True)

    prefijo = models.CharField(max_length=20, blank=True, null=True)  # acepta {anio} (#1142)
    sufijo = models.CharField(max_length=20, blank=True, null=True)  # acepta {anio} (#1142)
    
    # Configuración de formato
    relleno_ceros = models.PositiveSmallIntegerField(default=6, help_text="Ceros a la izquierda. 0 para desactivar.")
    separador = models.CharField(max_length=5, default='-', blank=True, help_text="Caracter entre serie, folio y año")
    
    # Configuración de Año
    incluir_anio = models.BooleanField(default=False, help_text="Incluir el año al final del folio (ej: -24)")
    reiniciar_anual = models.BooleanField(default=False, help_text="Reiniciar el consecutivo al cambiar de año")
    ultimo_anio = models.PositiveSmallIntegerField(blank=True, null=True, help_text="Último año registrado (2 dígitos)")

    activo = models.BooleanField(default=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "series_folios"
        verbose_name = "Serie/Folio"
        verbose_name_plural = "Series/Folios"
        constraints = [
            models.UniqueConstraint(
                fields=["sucursal", "tipo_documento", "serie"],
                name="uq_serie_folio_sucursal_tipo_serie",
            ),
        ]
        indexes = [
            models.Index(fields=["empresa", "tipo_documento"]),
            models.Index(fields=["sucursal", "tipo_documento"]),
        ]

    def __str__(self):
        return f"{self.tipo_documento} {self.serie}"

    def get_siguiente_folio(self):
        import datetime
        anio_actual = int(datetime.datetime.now().strftime('%y'))  # 24, 25, 26
        if self.reiniciar_anual and self.ultimo_anio != anio_actual:
            nuevo_consecutivo = self.folio_inicial or 1
        else:
            if self.folio_actual and self.folio_actual > 0:
                nuevo_consecutivo = self.folio_actual + 1
            else:
                nuevo_consecutivo = self.folio_inicial or 1
        if self.folio_final is not None and nuevo_consecutivo > self.folio_final:
            raise ValueError("Rango de folios agotado")
        if self.relleno_ceros > 0:
            numero_str = str(nuevo_consecutivo).zfill(self.relleno_ceros)
        else:
            numero_str = str(nuevo_consecutivo)
        # ``{anio}`` en prefijo o sufijo = año en curso a 4 dígitos (#1142): antes
        # se capturaba "2026" literal y en 2027 seguiría diciendo 2026.
        anio_completo = datetime.datetime.now().strftime('%Y')
        partes = []
        if self.prefijo:
            partes.append(self.prefijo.replace(ANIO, anio_completo))
        partes.append(self.serie)
        partes.append(numero_str)
        if self.incluir_anio:
            partes.append(str(anio_actual))
        if self.sufijo:
            partes.append(self.sufijo.replace(ANIO, anio_completo))
        folio_formateado = self.separador.join(partes)
        return folio_formateado, nuevo_consecutivo, anio_actual

    def tomar_folio_libre(self, modelo, campo="folio"):
        """``(folio, consecutivo)`` siguiente de la serie que ningún ``modelo`` tiene ya en
        ``campo`` (#1957), y guarda la serie en él. Dos sucursales con la misma serie
        generan los mismos folios: la segunda chocaba con los de la primera o los repetía.

        Donde ``campo`` es único en toda la base (OC, recepción, OP...) se revisa en toda la
        base; si no, en la empresa de la serie. Va dentro de la transacción del alta y con la
        serie bloqueada: toma un candado de ese alcance hasta el final, para que dos altas
        no elijan el mismo folio. 2 consultas más el guardado si el siguiente está libre.
        ``ValueError`` con el rango agotado, como ``get_siguiente_folio``."""
        tabla = modelo._meta.db_table
        en_toda_la_base = modelo._meta.get_field(campo).unique
        alcance = tabla if en_toda_la_base else f"{tabla}:{self.empresa_id}"
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(%s, %s)", [CANDADO_FOLIOS, zlib.crc32(alcance.encode()) - 2**31]
            )
        existentes = modelo._base_manager.all()
        if not en_toda_la_base:
            existentes = existentes.filter(empresa_id=self.empresa_id)
        cuantos = 1  # lo normal: el siguiente está libre
        for _ in range(MAX_LOTES_FOLIOS_OCUPADOS):
            candidatos = []
            while len(candidatos) < cuantos:
                try:
                    folio, consecutivo, anio = self.get_siguiente_folio()
                except ValueError:
                    if not candidatos:
                        raise
                    break
                self.folio_actual, self.ultimo_anio = consecutivo, anio
                candidatos.append((folio, consecutivo))
            ocupados = set(
                existentes.filter(**{f"{campo}__in": [f for f, _ in candidatos]}).values_list(campo, flat=True)
            )
            for folio, consecutivo in candidatos:
                if folio not in ocupados:
                    self.folio_actual = consecutivo
                    self.save(update_fields=["folio_actual", "ultimo_anio", "updated_at"])
                    return folio, consecutivo
            cuantos = LOTE_FOLIOS_OCUPADOS
        raise ValueError("La serie choca con folios ya usados; usa otra serie o ajusta su folio inicial")

    def con_los_mismos_folios(self):
        """Otras series activas de la empresa que generan los mismos folios que esta para el
        mismo tipo de documento, en otra sucursal (#1957). Con rangos que no se enciman
        (1-5000 y 5001-10000) no chocan. 1 consulta; ninguna si esta no está activa."""
        if not self.activo:
            return []

        def folio_uno(serie):
            return SerieFolio(
                prefijo=serie.prefijo, serie=serie.serie, sufijo=serie.sufijo, separador=serie.separador,
                relleno_ceros=serie.relleno_ceros, incluir_anio=serie.incluir_anio,
            ).get_siguiente_folio()[0]

        def se_enciman(a, b):
            fin_a, fin_b = a.folio_final or float("inf"), b.folio_final or float("inf")
            return (a.folio_inicial or 1) <= fin_b and (b.folio_inicial or 1) <= fin_a

        otras = SerieFolio.objects.filter(
            empresa_id=self.empresa_id, activo=True, tipo_documento__iexact=self.tipo_documento,
        ).exclude(sucursal_id=self.sucursal_id).exclude(pk=self.pk).select_related("sucursal")
        propio = folio_uno(self)
        return [o for o in otras.order_by("pk") if folio_uno(o) == propio and se_enciman(self, o)]

    @classmethod
    def resolve(cls, empresa_id, sucursal_id, tipos_documento, *, lock=False):
        """Busca SerieFolio activa probando uno o varios ``tipo_documento`` en orden.

        ``tipos_documento`` puede ser ``str`` o lista/tupla (fallback ordenado).
        ``lock=True`` agrega ``select_for_update()``: requiere TX activa (consumos).
        ``lock=False`` es para previews sin persistencia.
        """
        from django.utils.functional import Promise

        if isinstance(tipos_documento, (str, Promise)):
            candidatos = [tipos_documento]
        else:
            candidatos = [t for t in tipos_documento if t]

        qs = cls.objects.filter(empresa=empresa_id, sucursal=sucursal_id, activo=True)
        if lock:
            qs = qs.select_for_update()

        for tipo in candidatos:
            sf = (
                qs.filter(tipo_documento__iexact=tipo)
                .order_by("id_serie_folio")
                .first()
            )
            if sf is not None:
                return sf
        return None

    @classmethod
    @transaction.atomic
    def consumir_siguiente_folio_detallado(
        cls,
        empresa_id,
        sucursal_id,
        tipos_documento,
        *,
        descripcion_documento=None,
        unico_en=None,
        campo_folio="folio",
    ):
        """Igual que ``consumir_siguiente_folio`` pero devuelve ``(folio, consecutivo)``.

        Quien además guarda el consecutivo en su propia tabla --``Poliza`` lo
        hace en ``folio_consecutivo``-- lo necesita, y derivarlo del folio
        formateado obligaría a volver a parsear prefijo, separador y relleno.
        """
        from django.core.exceptions import ValidationError as DjangoValidationError

        serie_folio = cls.resolve(empresa_id, sucursal_id, tipos_documento, lock=True)
        if serie_folio is None:
            from django.utils.functional import Promise

            if isinstance(tipos_documento, (str, Promise)):
                candidatos = [tipos_documento]
            else:
                candidatos = [t for t in tipos_documento if t]
            documento = descripcion_documento or " / ".join(str(t) for t in candidatos)
            raise DjangoValidationError(
                f"No se encontró una serie de folio activa para {documento} en la "
                "empresa y sucursal indicadas. Configure la serie antes de generar "
                "el documento."
            )

        try:
            if unico_en is not None:
                return serie_folio.tomar_folio_libre(unico_en, campo_folio)
            folio_formateado, nuevo_consecutivo, anio_actual = serie_folio.get_siguiente_folio()
        except ValueError as e:
            raise DjangoValidationError(str(e))

        serie_folio.folio_actual = nuevo_consecutivo
        serie_folio.ultimo_anio = anio_actual
        serie_folio.save(update_fields=["folio_actual", "ultimo_anio", "updated_at"])
        return folio_formateado, nuevo_consecutivo

    @classmethod
    def consumir_siguiente_folio(
        cls,
        empresa_id,
        sucursal_id,
        tipos_documento,
        *,
        descripcion_documento=None,
        unico_en=None,
        campo_folio="folio",
    ):
        """Resolve + lock TX + consume folio y persiste el consecutivo.

        ``unico_en`` (#1957): modelo del documento, con su folio en ``campo_folio``; salta
        los folios que ya tiene otro (ver ``tomar_folio_libre``).

        Lanza ``django.core.exceptions.ValidationError`` si:
        - No existe ninguna SerieFolio activa para esos tipos_documento
        - El rango de folios está agotado (ValueError de get_siguiente_folio)
        """
        folio_formateado, _ = cls.consumir_siguiente_folio_detallado(
            empresa_id,
            sucursal_id,
            tipos_documento,
            descripcion_documento=descripcion_documento,
            unico_en=unico_en,
            campo_folio=campo_folio,
        )
        return folio_formateado

    @classmethod
    def preview_siguiente_folio(cls, empresa_id, sucursal_id, tipos_documento):
        """Preview del siguiente folio sin lock ni persistencia. Devuelve str, o None sin
        serie o con el rango agotado. Cualquier otro error sube al llamador (#1874), que
        decide si lo registra: antes se tragaba y parecía "sin serie"."""
        serie_folio = cls.resolve(empresa_id, sucursal_id, tipos_documento, lock=False)
        if serie_folio is None:
            return None
        try:
            folio_formateado, _, _ = serie_folio.get_siguiente_folio()
        except ValueError:  # "Rango de folios agotado": no hay siguiente que mostrar
            return None
        return folio_formateado

    def incrementar_folio(self):
        """Incrementa folio en la instancia actual y devuelve (folio, consecutivo, anio).

        ⚠️ Para nuevos desarrollos preferir ``SerieFolio.consumir_siguiente_folio()``
        que incluye lookup por empresa/sucursal, ``select_for_update`` y TX atómica.
        Este método se conserva para compatibilidad con código existente.
        """
        folio_formateado, nuevo_consecutivo, anio_actual = self.get_siguiente_folio()
        self.folio_actual = nuevo_consecutivo
        self.ultimo_anio = anio_actual
        self.save()
        return folio_formateado, nuevo_consecutivo, anio_actual

# =========================
# CATÁLOGOS SAT (Globales)
# =========================

class SatUsoCfdi(models.Model):
    id_sat_uso_cfdi = models.BigAutoField(primary_key=True)
    codigo = models.CharField(max_length=10, unique=True)  # G01, G03
    descripcion = models.CharField(max_length=255)
    aplica_fisica = models.BooleanField(default=False)
    aplica_moral = models.BooleanField(default=False)
    activo = models.BooleanField(default=True)

    class Meta:
        db_table = "sat_uso_cfdi"
        verbose_name = "SAT Uso CFDI"
        verbose_name_plural = "SAT Usos CFDI"

    def __str__(self):
        return f"{self.codigo} - {self.descripcion}"

class SatMetodoPago(models.Model):
    id_sat_metodo_pago = models.BigAutoField(primary_key=True)
    codigo = models.CharField(max_length=10, unique=True)
    descripcion = models.CharField(max_length=255)
    activo = models.BooleanField(default=True)

    class Meta:
        db_table = "sat_metodo_pago"
        verbose_name = "SAT Método de Pago"
        verbose_name_plural = "SAT Métodos de Pago"

    def __str__(self):
        return f"{self.codigo} - {self.descripcion}"

class SatFormaPago(models.Model):
    id_sat_forma_pago = models.BigAutoField(primary_key=True)
    codigo = models.CharField(max_length=10, unique=True)
    descripcion = models.CharField(max_length=255)
    bancarizado = models.BooleanField(default=False)
    activo = models.BooleanField(default=True)

    class Meta:
        db_table = "sat_forma_pago"
        verbose_name = "SAT Forma de Pago"
        verbose_name_plural = "SAT Formas de Pago"

    def __str__(self):
        return f"{self.codigo} - {self.descripcion}"

class SatClaveProdServ(models.Model):
    id_sat_prodserv = models.BigAutoField(primary_key=True)
    codigo = models.CharField(max_length=20, unique=True)
    descripcion = models.CharField(max_length=255)
    activo = models.BooleanField(default=True)

    class Meta:
        db_table = "sat_clave_prodserv"
        verbose_name = "SAT Clave Prod/Serv"
        verbose_name_plural = "SAT Claves Prod/Serv"
        indexes = [
            # ``sat/prod-serv/?q=`` (#1661): ``icontains`` en código o descripción
            # recorría las 52 mil filas (~120 ms por consulta, dos con ``?limit=``).
            # GIN trigram sobre ``UPPER`` de cada columna, como los del catálogo (ver
            # ``nucleo.indices``): el ``OR`` de las dos usa un ``BitmapOr``.
            # La descripción se busca sin acentos (#1833) con ``sin_acentos``, la misma
            # expresión del filtro: su GIN es ``sat_prodserv_desc_sa_trgm``. El de
            # ``UPPER(descripcion)`` se conserva para la búsqueda del admin.
            GinIndexSoloPostgres(OpClass(Upper("codigo"), name="gin_trgm_ops"), name="sat_prodserv_codigo_up_trgm"),
            GinIndexSoloPostgres(OpClass(Upper("descripcion"), name="gin_trgm_ops"), name="sat_prodserv_desc_up_trgm"),
            GinIndexSoloPostgres(
                OpClass(sin_acentos("descripcion"), name="gin_trgm_ops"), name="sat_prodserv_desc_sa_trgm",
            ),
        ]

    def __str__(self):
        return f"{self.codigo} - {self.descripcion}"

class SatClaveUnidad(models.Model):
    id_sat_unidad = models.BigAutoField(primary_key=True)
    codigo = models.CharField(max_length=10, unique=True)
    descripcion = models.CharField(max_length=255)
    activo = models.BooleanField(default=True)

    class Meta:
        db_table = "sat_clave_unidad"
        verbose_name = "SAT Clave Unidad"
        verbose_name_plural = "SAT Claves Unidad"

    def __str__(self):
        return f"{self.codigo} - {self.descripcion}"

class SatRegimenFiscal(models.Model):
    id_sat_regimen_fiscal = models.BigAutoField(primary_key=True)
    codigo = models.CharField(max_length=10, unique=True)  # 601, 626...
    descripcion = models.CharField(max_length=255)
    aplica_fisica = models.BooleanField(default=False)
    aplica_moral = models.BooleanField(default=False)
    activo = models.BooleanField(default=True)

    class Meta:
        db_table = "sat_regimen_fiscal"
        verbose_name = "SAT Régimen Fiscal"
        verbose_name_plural = "SAT Regímenes Fiscales"

    def __str__(self):
        return f"{self.codigo} - {self.descripcion}"

    #: Tipo de persona por el largo del RFC: 12 caracteres es moral, 13 física.
    TIPO_PERSONA_POR_LARGO_RFC = {12: "moral", 13: "fisica"}

    def aplica_a_rfc(self, rfc):
        """#1897: ``False`` si el régimen no aplica al tipo de persona del RFC (13 caracteres:
        física; 12: moral), según ``aplica_fisica``/``aplica_moral`` (``c_RegimenFiscal`` del
        SAT). ``True`` si aplica o si no se puede saber: un RFC vacío o de otro largo, o un
        régimen sin ninguna de las dos banderas. Única definición de la regla: el alta y la
        edición del cliente y ``importar-csf`` la usan."""
        tipo = self.TIPO_PERSONA_POR_LARGO_RFC.get(len((rfc or "").strip()))
        if tipo is None or not (self.aplica_fisica or self.aplica_moral):
            return True
        return self.aplica_fisica if tipo == "fisica" else self.aplica_moral

# =========================
# CONFIGURACIÓN FISCAL
# =========================

def get_upload_path_cer(instance, filename):
    return f"sat/csd/{instance.empresa.codigo}/cer_{filename}"

# Sin campo que la use desde EC-685; se conserva porque la importa la migración 0005.
def get_upload_path_key(instance, filename):
    return f"sat/csd/{instance.empresa.codigo}/key_{filename}"

class EmpresaSatConfig(models.Model):
    id_empresa_sat_config = models.BigAutoField(primary_key=True)
    empresa = models.OneToOneField(Empresa, on_delete=models.CASCADE, related_name="sat_config")
    regimen_fiscal = models.ForeignKey(SatRegimenFiscal, on_delete=models.PROTECT, related_name="empresas_config", blank=True, null=True)

    # Archivos físicos. La llave privada, su contraseña y los PEM del CSD no se
    # guardan aquí (EC-685): el timbrado usa el CSD cargado en Facturama.
    archivo_cer = models.FileField(upload_to=get_upload_path_cer, blank=True, null=True, help_text="Certificado (.cer)")

    no_certificado = models.CharField(max_length=50, blank=True, null=True)
    fecha_expiracion = models.DateTimeField(blank=True, null=True)
    
    validado = models.BooleanField(default=False)
    mensaje_error = models.TextField(blank=True, null=True)

    activo = models.BooleanField(default=True)

    class Meta:
        db_table = "empresa_sat_config"
        verbose_name = "Configuración SAT Empresa"
        verbose_name_plural = "Configuraciones SAT Empresa"

    def __str__(self):
        return f"Config SAT - {self.empresa.razon_social}"

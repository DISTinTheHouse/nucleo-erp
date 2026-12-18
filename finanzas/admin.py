from django.contrib import admin
from django.core.exceptions import ValidationError
from django.forms.models import BaseInlineFormSet

from finanzas.services import cancelacion_auditoria as canc
from finanzas.services.factura_proveedor_montos import completar_linea, recalcular_encabezado
from finanzas.models import (
    AlertaMora,
    Banco,
    CentroCosto,
    Cobro,
    CobroDetalle,
    ConciliacionBancaria,
    ConciliacionDetalle,
    CuentaBancaria,
    CuentaContable,
    CuentaPorCobrar,
    CuentaPorPagar,
    Factura,
    FacturaDetalle,
    FacturaProveedor,
    FacturaProveedorDetalle,
    MovimientoBancario,
    NotaCredito,
    NotaCreditoDetalle,
    Pago,
    PagoDetalle,
    Poliza,
    PolizaDetalle,
)


@admin.register(CuentaContable)
class CuentaContableAdmin(admin.ModelAdmin):
    list_display = ("codigo", "nombre", "empresa", "tipo", "nivel", "cuenta_padre", "acepta_movimientos", "activo")
    list_filter = ("empresa", "tipo", "nivel", "acepta_movimientos", "activo")
    search_fields = ("codigo", "nombre", "empresa__codigo", "empresa__razon_social")
    ordering = ("empresa", "codigo")
    autocomplete_fields = ("empresa", "cuenta_padre")
    list_select_related = ("empresa", "cuenta_padre")


@admin.register(CentroCosto)
class CentroCostoAdmin(admin.ModelAdmin):
    list_display = ("codigo", "nombre", "empresa", "activo")
    list_filter = ("empresa", "activo")
    search_fields = ("codigo", "nombre", "descripcion", "empresa__codigo", "empresa__razon_social")
    ordering = ("empresa", "codigo")
    autocomplete_fields = ("empresa",)
    list_select_related = ("empresa",)


class PolizaDetalleInline(admin.TabularInline):
    model = PolizaDetalle
    fk_name = "poliza"
    extra = 0
    fields = ("cuenta_contable", "centro_costo", "cargo", "abono", "referencia", "orden")
    autocomplete_fields = ("cuenta_contable", "centro_costo")


@admin.register(Poliza)
class PolizaAdmin(admin.ModelAdmin):
    list_display = ("folio", "empresa", "sucursal", "centro_costo", "tipo", "estatus", "fecha", "usuario_creacion", "activo")
    list_filter = ("empresa", "sucursal", "tipo", "estatus", "activo")
    search_fields = ("folio", "concepto", "empresa__codigo", "empresa__razon_social", "sucursal__codigo", "sucursal__nombre")
    date_hierarchy = "fecha"
    ordering = ("-fecha", "-folio_consecutivo")
    autocomplete_fields = ("empresa", "sucursal", "centro_costo", "usuario_creacion")
    list_select_related = ("empresa", "sucursal", "centro_costo", "usuario_creacion")
    inlines = (PolizaDetalleInline,)


@admin.register(PolizaDetalle)
class PolizaDetalleAdmin(admin.ModelAdmin):
    """Vista plana de las líneas, además del inline en Póliza -- útil para
    buscar un cargo/abono suelto sin conocer de antemano su póliza."""
    list_display = ("id", "poliza", "cuenta_contable", "centro_costo", "cargo", "abono", "orden")
    list_filter = ("poliza__empresa", "cuenta_contable")
    search_fields = ("poliza__folio", "cuenta_contable__codigo", "cuenta_contable__nombre", "referencia")
    ordering = ("poliza", "orden", "id")
    autocomplete_fields = ("poliza", "cuenta_contable", "centro_costo", "factura", "factura_proveedor", "pago", "cobro", "movimiento_bancario")
    list_select_related = ("poliza", "cuenta_contable", "centro_costo")


class FacturaDetalleInline(admin.TabularInline):
    model = FacturaDetalle
    extra = 0
    autocomplete_fields = ("pedido_detalle", "producto")


@admin.register(FacturaDetalle)
class FacturaDetalleAdmin(admin.ModelAdmin):
    """Registrado aparte (no solo como inline): NotaCreditoDetalle referencia
    una línea de factura puntual y necesita poder buscarla por autocomplete."""
    list_display = ("id", "factura", "producto", "cantidad", "precio_unitario", "total")
    list_filter = ("factura__empresa", "producto")
    search_fields = ("factura__folio", "producto__nombre", "producto__codigo")
    ordering = ("-id",)
    autocomplete_fields = ("factura", "pedido_detalle", "producto")
    list_select_related = ("factura", "pedido_detalle", "producto")


@admin.register(Factura)
class FacturaAdmin(admin.ModelAdmin):
    list_display = ("folio", "empresa", "sucursal", "cliente", "pedido", "estatus", "cfdi_uuid", "moneda", "total", "activo", "fecha_emision")
    list_filter = ("empresa", "sucursal", "moneda", "estatus", "activo")
    search_fields = (
        "folio",
        "cfdi_uuid",
        "cliente__rfc",
        "cliente__razon_social",
        "cliente__nombre",
        "pedido__folio",
        "empresa__codigo",
        "empresa__razon_social",
    )
    date_hierarchy = "fecha_emision"
    ordering = ("-fecha_emision", "-id")
    autocomplete_fields = ("empresa", "sucursal", "cliente", "pedido", "serie_folio", "moneda")
    list_select_related = ("empresa", "sucursal", "cliente", "pedido", "serie_folio", "moneda")
    # Emitir, timbrar y el tipo de cambio van por la API, con CxC y póliza (#669).
    readonly_fields = (
        "estatus", "tipo_cambio", "cfdi_uuid", "facturama_id", "cfdi_fecha_timbrado",
        "cfdi_pendiente", "cfdi_cancelado", "cfdi_cancelacion_solicitada", "cfdi_cancelacion_motivo",
        "cfdi_cancelacion_en_curso_desde",
    )
    inlines = (FacturaDetalleInline,)


class FacturaProveedorDetalleFormSet(BaseInlineFormSet):
    def clean(self):
        super().clean()
        vivas = [
            f for f in self.forms
            if getattr(f, "cleaned_data", None) and not f.cleaned_data.get("DELETE")
        ]
        if not vivas:
            raise ValidationError("La factura de proveedor necesita al menos una línea.")


class FacturaProveedorDetalleInline(admin.TabularInline):
    model = FacturaProveedorDetalle
    formset = FacturaProveedorDetalleFormSet
    extra = 1
    min_num = 1
    autocomplete_fields = ("oc_detalle", "recepcion_detalle", "producto")


@admin.register(FacturaProveedor)
class FacturaProveedorAdmin(admin.ModelAdmin):
    list_display = ("folio", "empresa", "sucursal", "proveedor", "oc", "recepcion", "estatus", "moneda", "total", "activo", "fecha_emision")
    list_filter = ("empresa", "sucursal", "moneda", "estatus", "activo")
    search_fields = (
        "folio",
        "proveedor__rfc",
        "proveedor__razon_social",
        "proveedor__nombre",
        "oc__folio",
        "empresa__codigo",
        "empresa__razon_social",
    )
    date_hierarchy = "fecha_emision"
    ordering = ("-fecha_emision", "-id")
    autocomplete_fields = ("empresa", "sucursal", "proveedor", "oc", "recepcion", "moneda")
    list_select_related = ("empresa", "sucursal", "proveedor", "oc", "recepcion", "moneda")
    inlines = (FacturaProveedorDetalleInline,)
    # Los montos del encabezado se derivan de las líneas (#385): no se capturan.
    readonly_fields = ("subtotal", "descuento", "impuestos", "total")

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        # Completa subtotal/total de las líneas que se dejaron en 0 y reescribe
        # el encabezado con la suma de las líneas guardadas.
        factura = form.instance
        for linea in factura.factura_proveedor_detalles.all():
            try:
                subtotal, total = completar_linea(
                    linea.cantidad, linea.precio_unitario, linea.descuento, linea.impuesto,
                    subtotal=linea.subtotal or None, total=linea.total or None,
                )
            except ValueError:  # total capturado que no cuadra: se recalcula
                subtotal, total = completar_linea(
                    linea.cantidad, linea.precio_unitario, linea.descuento, linea.impuesto,
                    subtotal=linea.subtotal or None,
                )
            if (linea.subtotal, linea.total) != (subtotal, total):
                linea.subtotal, linea.total = subtotal, total
                linea.save(update_fields=["subtotal", "total"])
        # Con CxP viva el total ya respalda una cuenta: no se reescribe aquí
        # (mismo criterio que ``ensure_invoice_edit_keeps_account`` en la API).
        tiene_cxp_viva = CuentaPorPagar.objects.filter(factura_proveedor=factura).exclude(
            estatus=CuentaPorPagar.EstatusCxP.CANCELADA
        ).exists()
        if not tiene_cxp_viva:
            recalcular_encabezado(factura)


@admin.register(Banco)
class BancoAdmin(admin.ModelAdmin):
    list_display = ("nombre", "codigo", "swift", "empresa", "activo")
    list_filter = ("empresa", "activo")
    search_fields = ("nombre", "codigo", "swift", "empresa__codigo", "empresa__razon_social")
    ordering = ("nombre",)
    autocomplete_fields = ("empresa",)
    list_select_related = ("empresa",)


@admin.register(CuentaBancaria)
class CuentaBancariaAdmin(admin.ModelAdmin):
    list_display = ("alias", "banco", "empresa", "moneda", "numero_cuenta", "saldo_actual", "activo")
    list_filter = ("empresa", "banco", "moneda", "activo")
    search_fields = ("alias", "titular", "numero_cuenta", "clabe", "numero_cliente", "banco__nombre", "empresa__codigo", "empresa__razon_social")
    ordering = ("empresa", "alias")
    autocomplete_fields = ("empresa", "banco", "moneda")
    list_select_related = ("empresa", "banco", "moneda")
    # Open Banking (token/refresh_token) no está en uso todavía (ver comentario
    # en el modelo) -- fuera del admin para no exponer credenciales de API por
    # esta vía el día que sí se pueblen.
    exclude = ("token", "refresh_token")


@admin.register(CuentaPorCobrar)
class CuentaPorCobrarAdmin(admin.ModelAdmin):
    list_display = ("id", "empresa", "cliente", "factura", "total", "saldo", "estatus", "fecha_emision", "fecha_vencimiento")
    list_filter = ("empresa", "estatus")
    search_fields = ("cliente__rfc", "cliente__razon_social", "cliente__nombre", "factura__folio", "referencia")
    date_hierarchy = "fecha_emision"
    ordering = ("-fecha_emision", "-id")
    autocomplete_fields = ("empresa", "cliente", "factura")
    list_select_related = ("empresa", "cliente", "factura")


@admin.register(CuentaPorPagar)
class CuentaPorPagarAdmin(admin.ModelAdmin):
    list_display = ("id", "empresa", "proveedor", "factura_proveedor", "total", "saldo", "estatus", "fecha_emision", "fecha_vencimiento")
    list_filter = ("empresa", "estatus")
    search_fields = ("proveedor__rfc", "proveedor__razon_social", "proveedor__nombre", "factura_proveedor__folio")
    date_hierarchy = "fecha_emision"
    ordering = ("-fecha_emision", "-id")
    autocomplete_fields = ("empresa", "proveedor", "factura_proveedor")
    list_select_related = ("empresa", "proveedor", "factura_proveedor")


class CobroDetalleFormSet(BaseInlineFormSet):
    """EC-1111: el admin tampoco liga una CxC de otra empresa (la suya efectiva o la de
    su factura) al cobro; misma regla que la API (``admite_cobro_de_la_empresa``)."""

    def clean(self):
        super().clean()
        empresa_id = self.instance.empresa_id
        for form in self.forms:
            datos = getattr(form, "cleaned_data", None) or {}
            cxc = datos.get("cxc")
            if cxc is None or datos.get("DELETE") or empresa_id is None:
                continue  # sin empresa en el cobro ya lo rechaza su propio formulario
            if not cxc.admite_cobro_de_la_empresa(empresa_id):
                form.add_error("cxc", CuentaPorCobrar.mensaje_otra_empresa(cxc.pk))


class AuditaCambiosAdminMixin:
    """Fase 1 CxC (1.3, N-06): cada edición desde el admin deja su ``AuditoriaEvento`` con
    los campos que cambiaron, antes y después. Antes se liberaba un REP sin rastro."""

    def save_model(self, request, obj, form, change):
        campos = [f.attname for f in obj._meta.concrete_fields if f.name in form.changed_data] if change else []
        antes = type(obj).objects.filter(pk=obj.pk).values(*campos).first() if campos else None
        super().save_model(request, obj, form, change)
        if antes:
            canc.auditar_cambio(obj, request, antes, {campo: getattr(obj, campo) for campo in campos})


class LineasSoloEnBorradorInlineMixin:
    """Fase 1 CxC (1.3): las líneas de un cobro o una nota que ya no está en Borrador
    (ya movió saldos, banco y póliza) se ven pero no se agregan, editan ni borran."""

    @staticmethod
    def _en_borrador(obj):
        return obj is None or obj.estatus == "Borrador"

    def has_add_permission(self, request, obj=None):
        return self._en_borrador(obj) and super().has_add_permission(request, obj)

    def has_change_permission(self, request, obj=None):
        return self._en_borrador(obj) and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return self._en_borrador(obj) and super().has_delete_permission(request, obj)


class CobroDetalleInline(LineasSoloEnBorradorInlineMixin, admin.TabularInline):
    model = CobroDetalle
    formset = CobroDetalleFormSet
    extra = 0
    autocomplete_fields = ("cxc",)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        # EC-1111: la factura en el mismo SELECT de cada CxC; la validación del formset la
        # lee y, sin esto, era una consulta a ``facturas`` por línea.
        if db_field.name == "cxc":
            kwargs["queryset"] = CuentaPorCobrar.objects.select_related("factura")
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


#: Fase 1 CxC (1.3, C-05, N-06): estatus, cancelación y cancelación del REP los ponen los
#: servicios (aplicar, cancelar, timbrar o cancelar el REP), como en ``FacturaAdmin``.
COBRO_SIEMPRE_SOLO_LECTURA = (
    "estatus", "motivo_cancelacion", "fecha_cancelacion", "cancelado_por",
    "rep_cancelacion_solicitada", "rep_cancelacion_motivo", "rep_cancelacion_en_curso_desde",
    "rep_cancelado_uuid", "rep_fecha_cancelacion",
)
#: Lo que un cobro aplicado o cancelado ya usó: su saldo, su movimiento, su póliza y su REP
#: (receptor, fecha y forma de pago, número de operación, importe y moneda).
COBRO_NO_BORRADOR_SOLO_LECTURA = (
    "folio", "empresa", "cliente", "cuenta_bancaria", "sucursal", "fecha_cobro", "metodo_pago",
    "referencia", "referencia_operacion", "total_cobrado", "moneda", "tipo_cambio", "activo",
)
#: Un REP sin confirmar (``rep_pendiente`` sin UUID) lo libera un administrador después de
#: revisar Facturama (``PENDIENTE_REP``): solo en ese caso se editan, y queda auditado.
COBRO_REP_LIBERABLE = ("rep_pendiente", "rep_uuid", "rep_facturama_id", "rep_fecha_timbrado")


@admin.register(Cobro)
class CobroAdmin(AuditaCambiosAdminMixin, admin.ModelAdmin):
    list_display = ("id", "empresa", "cliente", "cuenta_bancaria", "fecha_cobro", "metodo_pago", "total_cobrado", "estatus", "activo")
    list_filter = ("empresa", "metodo_pago", "estatus", "activo")
    search_fields = ("cliente__rfc", "cliente__razon_social", "cliente__nombre", "referencia_operacion")
    date_hierarchy = "fecha_cobro"
    ordering = ("-fecha_cobro", "-id")
    autocomplete_fields = ("empresa", "cliente", "cuenta_bancaria")
    list_select_related = ("empresa", "cliente", "cuenta_bancaria")
    inlines = (CobroDetalleInline,)

    def get_readonly_fields(self, request, obj=None):
        campos = list(COBRO_SIEMPRE_SOLO_LECTURA)
        if obj is not None and obj.estatus != Cobro.Estatus.BORRADOR:
            campos += COBRO_NO_BORRADOR_SOLO_LECTURA
        if obj is None or not (obj.rep_pendiente and not obj.rep_uuid):
            campos += COBRO_REP_LIBERABLE
        return campos

    def save_model(self, request, obj, form, change):
        # El estatus es de solo lectura y el del modelo por omisión es Aplicado: un alta
        # desde aquí quedaba «Aplicada» sin mover saldos, banco ni póliza. Nace en Borrador
        # y se aplica por la API.
        if not change:
            obj.estatus = Cobro.Estatus.BORRADOR
        super().save_model(request, obj, form, change)


class PagoDetalleFormSet(BaseInlineFormSet):
    """#1889: el admin tampoco liga al pago una CxP de otra empresa (la suya o la de su
    factura de proveedor); misma regla que la API (``admite_pago_de_la_empresa``)."""

    def clean(self):
        super().clean()
        empresa_id = self.instance.empresa_id
        for form in self.forms:
            datos = getattr(form, "cleaned_data", None) or {}
            cxp = datos.get("cxp")
            if cxp is None or datos.get("DELETE") or empresa_id is None:
                continue  # sin empresa en el pago ya lo rechaza su propio formulario
            if not cxp.admite_pago_de_la_empresa(empresa_id):
                form.add_error("cxp", CuentaPorPagar.mensaje_otra_empresa(cxp.pk))


class PagoDetalleInline(admin.TabularInline):
    model = PagoDetalle
    formset = PagoDetalleFormSet
    extra = 0
    autocomplete_fields = ("cxp",)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        # #1889: la factura de proveedor en el mismo SELECT de cada CxP; la validación del
        # formset la lee y, sin esto, sería una consulta a ``facturas_proveedores`` por línea.
        if db_field.name == "cxp":
            kwargs["queryset"] = CuentaPorPagar.objects.select_related("factura_proveedor")
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


@admin.register(Pago)
class PagoAdmin(admin.ModelAdmin):
    list_display = ("id", "empresa", "proveedor", "cuenta_bancaria", "fecha_pago", "metodo_pago", "total_pagado", "estatus", "activo")
    list_filter = ("empresa", "metodo_pago", "estatus", "activo")
    search_fields = ("proveedor__rfc", "proveedor__razon_social", "proveedor__nombre", "referencia_operacion")
    date_hierarchy = "fecha_pago"
    ordering = ("-fecha_pago", "-id")
    autocomplete_fields = ("empresa", "proveedor", "cuenta_bancaria")
    list_select_related = ("empresa", "proveedor", "cuenta_bancaria")
    inlines = (PagoDetalleInline,)


@admin.register(MovimientoBancario)
class MovimientoBancarioAdmin(admin.ModelAdmin):
    list_display = ("id", "cuenta_bancaria", "fecha", "tipo_movimiento", "importe", "saldo", "origen", "estatus")
    list_filter = ("cuenta_bancaria__empresa", "tipo_movimiento", "origen", "estatus")
    search_fields = ("concepto", "referencia", "cuenta_bancaria__alias")
    date_hierarchy = "fecha"
    ordering = ("-fecha", "-id")
    autocomplete_fields = ("cuenta_bancaria", "pago", "cobro")
    list_select_related = ("cuenta_bancaria", "pago", "cobro")


class ConciliacionDetalleInline(admin.TabularInline):
    model = ConciliacionDetalle
    extra = 0
    autocomplete_fields = ("movimiento_bancario",)


@admin.register(ConciliacionBancaria)
class ConciliacionBancariaAdmin(admin.ModelAdmin):
    list_display = ("id", "cuenta_bancaria", "fecha_inicio", "fecha_final", "saldo_estado_cuenta", "saldo_libros", "estatus")
    list_filter = ("cuenta_bancaria__empresa", "estatus")
    search_fields = ("cuenta_bancaria__alias",)
    date_hierarchy = "fecha_final"
    ordering = ("-fecha_final", "-id")
    autocomplete_fields = ("cuenta_bancaria",)
    list_select_related = ("cuenta_bancaria",)
    inlines = (ConciliacionDetalleInline,)


class NotaCreditoDetalleInline(LineasSoloEnBorradorInlineMixin, admin.TabularInline):
    model = NotaCreditoDetalle
    extra = 0
    autocomplete_fields = ("factura_detalle",)


#: Fase 1 CxC (1.3, N-06): como en ``FacturaAdmin`` y en la API (``NotaCreditoSerializer``):
#: estatus, CFDI y cancelación los ponen emitir, timbrar, ``conciliar-cfdi/`` y cancelar.
NOTA_SIEMPRE_SOLO_LECTURA = (
    "estatus", "cfdi_uuid", "facturama_id", "cfdi_fecha_timbrado", "cfdi_pendiente", "cfdi_pendiente_desde",
    "cfdi_cancelado", "cfdi_cancelacion_solicitada", "cfdi_cancelacion_motivo", "cfdi_cancelacion_en_curso_desde",
    "motivo_cancelacion", "fecha_cancelacion", "cancelado_por",
)
#: Una nota emitida o cancelada ya rebajó su CxC y generó su póliza con estos datos.
NOTA_NO_BORRADOR_SOLO_LECTURA = ("folio", "factura", "cliente", "motivo", "subtotal", "impuestos", "total")


@admin.register(NotaCredito)
class NotaCreditoAdmin(AuditaCambiosAdminMixin, admin.ModelAdmin):
    list_display = ("id", "folio", "factura", "cliente", "motivo", "total", "estatus", "fecha_emision")
    list_filter = ("estatus",)
    search_fields = ("folio", "motivo", "cliente__rfc", "cliente__razon_social", "cliente__nombre", "factura__folio")
    date_hierarchy = "fecha_emision"
    ordering = ("-fecha_emision", "-id")
    autocomplete_fields = ("factura", "cliente")
    list_select_related = ("factura", "cliente")
    inlines = (NotaCreditoDetalleInline,)

    def get_readonly_fields(self, request, obj=None):
        campos = list(NOTA_SIEMPRE_SOLO_LECTURA)
        if obj is not None and obj.estatus != NotaCredito.Estatus.BORRADOR:
            campos += NOTA_NO_BORRADOR_SOLO_LECTURA
        return campos


@admin.register(AlertaMora)
class AlertaMoraAdmin(admin.ModelAdmin):
    list_display = ("id", "empresa", "tipo_cuenta", "nivel", "dias_mora", "notificado", "fecha_generada")
    list_filter = ("empresa", "tipo_cuenta", "nivel", "notificado")
    search_fields = ("cuenta_por_cobrar__cliente__nombre", "cuenta_por_pagar__proveedor__nombre")
    date_hierarchy = "fecha_generada"
    ordering = ("-fecha_generada",)
    autocomplete_fields = ("empresa", "cuenta_por_cobrar", "cuenta_por_pagar")
    list_select_related = ("empresa", "cuenta_por_cobrar", "cuenta_por_pagar")

from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import (
    AlertaMoraViewSet,
    BancoViewSet,
    CentroCostoViewSet,
    ConfiguracionContableViewSet,
    ParametrosContabilidadViewSet,
    ClienteViewSetContabilidad,
    CobroViewSet,
    ConciliacionBancariaViewSet,
    CuentaBancariaViewSet,
    CuentaContableViewSet,
    CuentaPorCobrarViewSet,
    CuentaPorPagarViewSet,
    DashboardFinancieroViewSet,
    ReporteContableViewSet,
    FacturaProveedorViewSet,
    FacturaViewSet,
    MovimientoBancarioViewSet,
    NotaCreditoViewSet,
    PagoViewSet,
    PolizaViewSet,
    FacturamaProductsViewSet,
    FacturamaCfdiEmisionViewSet,
    FacturamaEstadoView,
    SyncfySessionViewSet,
)
from finanzas.webhooks.views import SyncfyWebhookView

router = DefaultRouter()
router.register(r'bancos', BancoViewSet, basename='banco')
router.register(r'cuentas-bancarias', CuentaBancariaViewSet, basename='cuenta-bancaria')
router.register(r'cuentas-contables', CuentaContableViewSet, basename='cuenta-contable')
router.register(r'cuentas-por-cobrar', CuentaPorCobrarViewSet, basename='cuenta-por-cobrar')
router.register(r'clientes-contabilidad', ClienteViewSetContabilidad, basename='cliente-contabilidad')
router.register(r'centros-costo', CentroCostoViewSet, basename='centro-costo')
router.register(r'configuraciones-contables', ConfiguracionContableViewSet, basename='configuracion-contable')
router.register(r'parametros-contabilidad', ParametrosContabilidadViewSet, basename='parametros-contabilidad')
router.register(r'facturas', FacturaViewSet, basename='factura')
router.register(r'polizas', PolizaViewSet, basename='poliza')
router.register(r'facturas-proveedor', FacturaProveedorViewSet, basename='factura-proveedor')
router.register(r'cuentas-por-pagar', CuentaPorPagarViewSet, basename='cuenta-por-pagar')
router.register(r'cobros', CobroViewSet, basename='cobro')
router.register(r'pagos', PagoViewSet, basename='pago')
router.register(r'movimientos-bancarios', MovimientoBancarioViewSet, basename='movimiento-bancario')
router.register(r'conciliaciones-bancarias', ConciliacionBancariaViewSet, basename='conciliacion-bancaria')
router.register(r'notas-credito', NotaCreditoViewSet, basename='nota-credito')
router.register(r'alertas-mora', AlertaMoraViewSet, basename='alerta-mora')
router.register(r'dashboard', DashboardFinancieroViewSet, basename='finanzas-dashboard')
router.register(r'reportes-contables', ReporteContableViewSet, basename='reportes-contables')
router.register(r'facturama/productos', FacturamaProductsViewSet, basename='facturama-productos')
router.register(r'facturama/cfdi', FacturamaCfdiEmisionViewSet, basename='facturama-cfdi')
router.register(r'syncfy/sessions', SyncfySessionViewSet, basename='syncfy-sessions')

urlpatterns = [
    path('syncfy/webhook', SyncfyWebhookView.as_view(), name='syncfy-webhook'),
    path('facturama/estado/', FacturamaEstadoView.as_view(), name='facturama-estado'),
    path('', include(router.urls)),
]

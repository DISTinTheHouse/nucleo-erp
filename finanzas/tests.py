"""Verificación de los 4 defectos corregidos en ``finanzas``.

No correr con ``manage.py test``: crearía la BD de test en el Supabase de
producción, y el proyecto ya no usa SQLite. Los cambios se verifican contra
producción en solo lectura o dentro de una transacción con rollback (ver
``CLAUDE.md``, sección Pruebas); estos casos documentan el comportamiento esperado.
"""

import importlib
import json
import inspect
import threading
import time
import uuid
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from urllib.parse import urlencode
from unittest.mock import MagicMock, patch

from django.apps import apps as django_apps
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, OperationalError, connection, connections, transaction
from django.db.models import ProtectedError
from django.db.models.signals import post_delete
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from drf_spectacular.generators import SchemaGenerator
from rest_framework.exceptions import PermissionDenied
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.test import APIClient
from rest_framework.viewsets import ViewSetMixin

from catalogo.models import Producto, Talla, TipoProducto
from compras.models import OrdenCompra, OrdenCompraDetalle, Recepcion, RecepcionDetalle
from finanzas.api import views as finanzas_views
from finanzas.api.serializers import CuentaPorPagarSerializer, PolizaDetalleRelacionadoSerializer
from finanzas.api.views import (
    CobroViewSet,
    CuentaPorPagarViewSet,
    ErroresDeNegocioComo400Mixin,
    FacturaProveedorViewSet,
    NotaCreditoViewSet,
    PolizaViewSet,
)
from finanzas.exceptions import (
    CONCURRENT_OPERATION_MESSAGE,
    ConcurrentOperationError,
    ErrorDeNegocio,
)
from finanzas.models import (
    AlertaMora,
    Banco,
    CentroCosto,
    Cobro,
    CobroDetalle,
    ConciliacionBancaria,
    ConciliacionDetalle,
    CuentaBancaria,
    ConceptoContable,
    ConfiguracionContable,
    CuentaContable,
    CuentaPorCobrar,
    CuentaPorPagar,
    FacturaProveedorDetalle,
    Factura,
    FacturaDetalle,
    FacturaProveedor,
    MovimientoBancario,
    NotaCredito,
    NotaCreditoDetalle,
    Pago,
    PagoDetalle,
    ParametrosContabilidad,
    Poliza,
    PolizaDetalle,
)
from finanzas.services.alerta_mora_service import AlertaMoraService
from finanzas.services.facturama.exceptions import FacturamaAPIException
from finanzas.services.cuenta_por_pagar_service import CuentaPorPagarService
from finanzas.services.plan_contable_service import PlanContableService
from finanzas.services.factura_poliza_service import FacturaPolizaService
from finanzas.services.factura_vendedor import filtrar_por_vendedor
from finanzas.services.poliza_motor_service import PolizaMotorService
from finanzas.services.poliza_service import PolizaService
from inventarios.models import Almacen
from nucleo.models import (
    Empresa,
    Moneda,
    SatClaveProdServ,
    SatClaveUnidad,
    SatFormaPago,
    SatMetodoPago,
    SatRegimenFiscal,
    SerieFolio,
    Sucursal,
)
from terceros.models import Cliente, Proveedor
from usuarios.models import Usuario
from ventas.models import Cotizacion, Pedido, PedidoDetalle, PedidoDetalleTalla


def _tipo_producto():
    """Tipo de producto obligatorio (#871); PT tiene pk=3 como en producción."""
    return TipoProducto.objects.get_or_create(codigo="PT", defaults={"pk": 3, "nombre": "Producto terminado"})[0]


ONBOARDING_URL = "/api/v1/finanzas/facturas/onboarding/"
DESDE_PEDIDO_URL = "/api/v1/finanzas/facturas/desde-pedido/"
PENDIENTE_COBRO_URL = "/api/v1/finanzas/facturas/registrar-pendiente-cobro/"
CXC_URL = "/api/v1/finanzas/cuentas-por-cobrar/"
POLIZAS_URL = "/api/v1/finanzas/polizas/"
COBROS_URL = "/api/v1/finanzas/cobros/"
PAGOS_URL = "/api/v1/finanzas/pagos/"
NOTAS_CREDITO_URL = "/api/v1/finanzas/notas-credito/"
FACTURAS_PROVEEDOR_URL = "/api/v1/finanzas/facturas-proveedor/"


# Toda cancelación de finanzas exige ``motivo`` (#1356): body JSON o ``?motivo=`` en DELETE.
MOTIVO_PRUEBA = "Prueba de cancelación"
CLAVES_CANCELAR_FIN = ("CANCELAR-FIN-POLIZAS", "CANCELAR-FIN-COBROS", "CANCELAR-FIN-PAGOS", "CANCELAR-FIN-BANCOS")


class FinanzasBase(TestCase):
    @classmethod
    def _tenant(cls, codigo, codigo_sucursal, email, *, sucursal_activa=True):
        empresa = Empresa.objects.create(codigo=codigo, razon_social=f"{codigo} SA")
        sucursal = Sucursal.objects.create(
            empresa=empresa,
            codigo=codigo_sucursal,
            nombre=codigo_sucursal,
            activo=sucursal_activa,
        )
        cliente = Cliente.objects.create(
            empresa=empresa, nombre=f"Cliente {codigo}", correo=f"pagos@{codigo}.test"
        )
        usuario = Usuario.objects.create(
            username=email, email=email, empresa=empresa, sucursal_default=sucursal
        )
        pedido = Pedido.objects.create(
            empresa=empresa,
            sucursal=sucursal,
            cliente=cliente,
            moneda=cls.moneda,
            folio=f"PED-{codigo}",
            persona_pagos="Pagos",
            correo_facturas=email,
            telefono_pagos="8100000000",
            forma_pago="03",
            metodo_pago="PUE",
            uso_cfdi="G03",
        )
        producto = Producto.objects.create(empresa=empresa, nombre=f"Prod {codigo}", tipo=cls.tipo_producto)
        detalle = PedidoDetalle.objects.create(
            pedido=pedido, producto=producto, precio_unitario=Decimal("100.00")
        )
        talla_pedido = PedidoDetalleTalla.objects.create(
            pedido_detalle=detalle, talla=cls.talla, cantidad=3
        )
        SerieFolio.objects.create(
            empresa=empresa,
            sucursal=sucursal,
            tipo_documento="Factura",
            serie="A",
            folio_actual=0,
        )
        # Aplicar un cobro exige serie COBROS en la sucursal (#662).
        SerieFolio.objects.create(
            empresa=empresa, sucursal=sucursal, tipo_documento="COBROS", serie="COB", folio_actual=0,
        )
        return {
            "empresa": empresa,
            "sucursal": sucursal,
            "cliente": cliente,
            "usuario": usuario,
            "pedido": pedido,
            "producto": producto,
            "detalle": detalle,
            "talla_pedido": talla_pedido,
        }

    @classmethod
    def setUpTestData(cls):
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.talla = Talla.objects.create(nombre="M")
        cls.tipo_producto = _tipo_producto()
        cls.sat_regimen_fiscal = SatRegimenFiscal.objects.create(codigo="601", descripcion="General de Ley")
        cls.sat_forma_pago = SatFormaPago.objects.create(codigo="03", descripcion="Transferencia")
        cls.sat_metodo_pago = SatMetodoPago.objects.create(codigo="PUE", descripcion="Pago en una sola exhibición")
        cls.a = cls._tenant("acme", "MTY", "a@acme.test")
        cls.b = cls._tenant("globex", "GDL", "b@globex.test")
        from seguridad.models import Permiso, UsuarioPermiso

        # Cancelar exige además su ``CANCELAR-FIN-*`` (#1356, #1423); la regla de que sin
        # él responde 403 la cubren las pruebas ``test_sin_cancelar_fin_*``.
        for clave in ("E-FIN-FACTURAS", "R-CONTABILIDAD", *CLAVES_CANCELAR_FIN):
            permiso = Permiso.objects.get_or_create(clave=clave, defaults={"nombre": clave})[0]
            for t in (cls.a, cls.b):
                UsuarioPermiso.objects.create(
                    usuario=t["usuario"], permiso=permiso, tipo=UsuarioPermiso.TIPO_GRANT, empresa=t["empresa"],
                )

    def _client(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def _usuario_sin_cancelar(self, tenant=None):
        """Escribe en finanzas (``E-FIN-FACTURAS``) pero sin ningún ``CANCELAR-FIN-*``."""
        from seguridad.models import Permiso, UsuarioPermiso

        t = tenant or self.a
        correo = f"sin-cancelar@{t['empresa'].codigo}.test"
        user = Usuario.objects.create(
            username=correo, email=correo, empresa=t["empresa"], sucursal_default=t["sucursal"],
        )
        for clave in ("E-FIN-FACTURAS", "R-CONTABILIDAD"):
            UsuarioPermiso.objects.create(
                usuario=user, permiso=Permiso.objects.get(clave=clave),
                tipo=UsuarioPermiso.TIPO_GRANT, empresa=t["empresa"],
            )
        return user

    def _assert_403_sin_cancelar(self, resp, clave):
        self.assertEqual(resp.status_code, 403, resp.data)
        self.assertIn(clave, str(resp.data["detail"]))

    def _crear_cuentas_contables(self, empresa):
        cuenta_cargo = CuentaContable.objects.create(
            empresa=empresa, codigo="1050", nombre="Clientes",
            tipo=CuentaContable.CuentaTipo.ACTIVO,
        )
        cuenta_abono = CuentaContable.objects.create(
            empresa=empresa, codigo="4000", nombre="Ventas",
            tipo=CuentaContable.CuentaTipo.INGRESO,
        )
        centro_costo = CentroCosto.objects.create(empresa=empresa, codigo="CC01", nombre="General")
        return cuenta_cargo, cuenta_abono, centro_costo

    def _crear_cuenta_bancaria(self, empresa):
        banco = Banco.objects.create(empresa=empresa, nombre="Banco Test")
        return CuentaBancaria.objects.create(
            empresa=empresa, banco=banco, moneda=self.moneda, alias="Cuenta operativa",
        )

    def _crear_oc_recepcion_y_factura_proveedor(self, empresa, sucursal, usuario):
        proveedor = Proveedor.objects.create(
            empresa=empresa, nombre="Proveedor Test", moneda=self.moneda,
            sat_regimen_fiscal=self.sat_regimen_fiscal, sat_forma_pago=self.sat_forma_pago,
            sat_metodo_pago=self.sat_metodo_pago, codigo=Proveedor.siguiente_codigo(empresa), razon_social="Proveedor Test SA",
            telefono="8100000000", contacto_principal="Contacto", rfc="XAXX010101000",
            email="proveedor@test.mx",
        )
        producto = Producto.objects.create(empresa=empresa, nombre="Insumo Test", tipo=self.tipo_producto)
        oc = OrdenCompra.objects.create(
            empresa=empresa, sucursal=sucursal, proveedor=proveedor, moneda=self.moneda,
            usuario=usuario, fecha_oc=date.today(),
        )
        oc_detalle = OrdenCompraDetalle.objects.create(
            orden_compra=oc, producto=producto, sucursal=sucursal, cantidad=10, precio=Decimal("50.00"),
        )
        almacen = Almacen.objects.create(
            empresa=empresa, sucursal=sucursal, codigo=f"A-{oc.pk}", nombre="Almacen Test",
        )
        recepcion = Recepcion.objects.create(
            orden_compra=oc, empresa=empresa, sucursal=sucursal, proveedor=proveedor,
            almacen=almacen, usuario=usuario, folio=f"REC-{empresa.pk}-{oc.pk}",
            fecha_recepcion=timezone.now(),
        )
        recepcion_detalle = RecepcionDetalle.objects.create(
            recepcion=recepcion, orden_compra_detalle=oc_detalle, producto=producto,
            cantidad_recibida=10,
        )
        factura_proveedor = FacturaProveedor.objects.create(
            empresa=empresa, sucursal=sucursal, proveedor=proveedor, oc=oc,
            recepcion=recepcion, moneda=self.moneda,
        )
        return proveedor, producto, oc, oc_detalle, recepcion, recepcion_detalle, factura_proveedor


class Defecto1OnboardingAislamiento(FinanzasBase):
    """POST /facturas/onboarding/ debe acotar ``pedido`` y ``pedido_detalle`` a
    la empresa del usuario y bloquear la doble facturación, igual que
    ``desde_pedido``."""

    def _payload(self, pedido, talla_pedido, cantidad=3):
        return {
            "pedido": pedido.pk,
            "factura_detalles": [
                {"pedido_detalle_talla": talla_pedido.pk, "cantidad": cantidad}
            ],
        }

    def test_rechaza_pedido_de_otra_empresa(self):
        client = self._client(self.a["usuario"])
        resp = client.post(
            ONBOARDING_URL,
            self._payload(self.b["pedido"], self.b["talla_pedido"]),
            format="json",
        )
        # 400 por campo, igual que un id inexistente (#342): no revela que existe.
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("pedido", resp.data)
        self.assertFalse(Factura.objects.exists())

    def test_rechaza_pedido_detalle_de_otra_empresa(self):
        client = self._client(self.a["usuario"])
        payload = self._payload(self.a["pedido"], self.b["talla_pedido"])
        resp = client.post(ONBOARDING_URL, payload, format="json")
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("factura_detalles", resp.data)
        self.assertFalse(Factura.objects.exists())

    def test_bloquea_segunda_factura_de_las_mismas_piezas(self):
        client = self._client(self.a["usuario"])
        payload = self._payload(self.a["pedido"], self.a["talla_pedido"])
        primera = client.post(ONBOARDING_URL, payload, format="json")
        self.assertEqual(primera.status_code, 200, primera.data)

        segunda = client.post(ONBOARDING_URL, payload, format="json")
        self.assertEqual(segunda.status_code, 400, segunda.data)
        self.assertIn("factura_detalles", segunda.data)
        self.assertEqual(Factura.objects.count(), 1)

    def test_desde_pedido_ya_facturado_completo_devuelve_400(self):
        client = self._client(self.b["usuario"])
        primera = client.post(DESDE_PEDIDO_URL, {"pedido": self.b["pedido"].pk}, format="json")
        self.assertEqual(primera.status_code, 201, primera.data)

        segunda = client.post(DESDE_PEDIDO_URL, {"pedido": self.b["pedido"].pk}, format="json")
        self.assertEqual(segunda.status_code, 400, segunda.data)
        self.assertIn("pedido", segunda.data)
        self.assertEqual(Factura.objects.count(), 1)

    def test_acepta_pedido_propio(self):
        client = self._client(self.a["usuario"])
        resp = client.post(
            ONBOARDING_URL,
            self._payload(self.a["pedido"], self.a["talla_pedido"]),
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        factura = Factura.objects.get()
        self.assertEqual(factura.empresa_id, self.a["empresa"].pk)
        self.assertEqual(factura.pedido_id, self.a["pedido"].pk)
        self.assertEqual(factura.cliente_id, self.a["cliente"].pk)
        self.assertEqual(factura.subtotal, Decimal("300.00"))
        self.assertEqual(factura.impuestos, Decimal("48.00"))
        self.assertEqual(factura.total, Decimal("348.00"))

    def test_pedido_ausente_devuelve_400_no_500(self):
        client = self._client(self.a["usuario"])
        resp = client.post(
            ONBOARDING_URL,
            {"factura_detalles": [{"pedido_detalle_talla": self.a["talla_pedido"].pk, "cantidad": 1}]},
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("pedido", resp.data)

    def test_desde_pedido_sigue_rechazando_otra_empresa(self):
        """Referencia: no se alteró el aislamiento de ``desde_pedido``."""
        client = self._client(self.a["usuario"])
        resp = client.post(
            DESDE_PEDIDO_URL, {"pedido": self.b["pedido"].pk}, format="json"
        )
        self.assertEqual(resp.status_code, 404, resp.data)

    def test_rechaza_serie_folio_de_otra_empresa(self):
        """``serie_folio`` es el tercer FK escribible del serializer y también
        se resolvía contra el manager por defecto."""
        serie_ajena = SerieFolio.objects.get(sucursal=self.b["sucursal"], tipo_documento="Factura")
        payload = self._payload(self.a["pedido"], self.a["talla_pedido"])
        payload["serie_folio"] = serie_ajena.pk

        resp = self._client(self.a["usuario"]).post(
            ONBOARDING_URL, payload, format="json"
        )
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("serie_folio", resp.data)
        self.assertFalse(Factura.objects.exists())

    def test_rechaza_linea_de_otro_pedido_de_la_misma_empresa(self):
        """Acotar las líneas solo por empresa dejaba facturar renglones (y
        precios) de un pedido distinto al que se está facturando."""
        otro_pedido = Pedido.objects.create(
            empresa=self.a["empresa"],
            sucursal=self.a["sucursal"],
            cliente=self.a["cliente"],
            moneda=self.moneda,
            folio="PED-acme-2",
            persona_pagos="Pagos",
            correo_facturas="a@acme.test",
            telefono_pagos="8100000000",
            forma_pago="03",
            metodo_pago="PUE",
            uso_cfdi="G03",
        )
        linea_ajena = PedidoDetalleTalla.objects.create(
            pedido_detalle=PedidoDetalle.objects.create(
                pedido=otro_pedido,
                producto=self.a["producto"],
                precio_unitario=Decimal("999.00"),
            ),
            talla=self.talla,
            cantidad=1,
        )

        resp = self._client(self.a["usuario"]).post(
            ONBOARDING_URL,
            self._payload(self.a["pedido"], linea_ajena, cantidad=1),
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("factura_detalles", resp.data)
        self.assertFalse(Factura.objects.exists())

    def test_rechaza_factura_sin_lineas(self):
        """Una factura vacía se colaba con total 0.00 y, por el guard de doble
        facturación, dejaba el pedido inhabilitado para siempre."""
        serie = SerieFolio.objects.get(sucursal=self.a["sucursal"], tipo_documento="Factura")
        client = self._client(self.a["usuario"])

        resp = client.post(
            ONBOARDING_URL,
            {"pedido": self.a["pedido"].pk, "factura_detalles": []},
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("factura_detalles", resp.data)
        self.assertFalse(Factura.objects.exists())

        # El rechazo ocurre antes de consumir folio.
        serie.refresh_from_db()
        self.assertEqual(serie.folio_actual, 0)

        # Y el pedido sigue siendo facturable.
        posterior = client.post(
            DESDE_PEDIDO_URL, {"pedido": self.a["pedido"].pk}, format="json"
        )
        self.assertEqual(posterior.status_code, 201, posterior.data)


class FacturacionParcialPorTalla(FinanzasBase):
    """Un pedido se factura en parcialidades, por piezas de cada talla, sin
    pasar de lo pendiente."""

    def _facturar(self, cantidad, talla_pedido=None):
        return self._client(self.a["usuario"]).post(
            ONBOARDING_URL,
            {
                "pedido": self.a["pedido"].pk,
                "factura_detalles": [
                    {
                        "pedido_detalle_talla": (talla_pedido or self.a["talla_pedido"]).pk,
                        "cantidad": cantidad,
                    }
                ],
            },
            format="json",
        )

    def test_parcialidades_hasta_agotar_lo_pendiente(self):
        self.assertEqual(self._facturar(1).status_code, 200)
        self.assertEqual(self._facturar(2).status_code, 200)

        excedida = self._facturar(1)
        self.assertEqual(excedida.status_code, 400, excedida.data)
        self.assertIn("factura_detalles", excedida.data)
        self.assertEqual(Factura.objects.count(), 2)

    def test_no_permite_facturar_mas_de_lo_pendiente(self):
        self.assertEqual(self._facturar(2).status_code, 200)
        resp = self._facturar(2)
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("pendientes 1, solicitadas 2", str(resp.data["factura_detalles"]))

    def test_renglon_guarda_talla_e_iva_del_pedido(self):
        resp = self._facturar(2)
        self.assertEqual(resp.status_code, 200, resp.data)
        factura = Factura.objects.get()
        self.assertEqual(factura.subtotal, Decimal("200.00"))
        self.assertEqual(factura.impuestos, Decimal("32.00"))
        self.assertEqual(factura.total, Decimal("232.00"))

        renglon = factura.factura_detalles.get()
        self.assertEqual(renglon.pedido_detalle_talla_id, self.a["talla_pedido"].pk)
        self.assertEqual(renglon.pedido_detalle_id, self.a["detalle"].pk)
        self.assertEqual(renglon.producto_id, self.a["producto"].pk)
        self.assertEqual(renglon.porcentaje_impuesto, Decimal("16.00"))
        self.assertEqual(resp.data["factura_detalles"][0]["talla_nombre"], "M")

    def test_precio_propio_de_la_talla_tiene_prioridad(self):
        talla_xl = PedidoDetalleTalla.objects.create(
            pedido_detalle=self.a["detalle"],
            talla=Talla.objects.create(nombre="XL"),
            cantidad=2,
            precio_unitario=Decimal("120.00"),
        )
        resp = self._facturar(2, talla_pedido=talla_xl)
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(Factura.objects.get().subtotal, Decimal("240.00"))

    def test_desde_pedido_factura_solo_lo_pendiente(self):
        self.assertEqual(self._facturar(1).status_code, 200)
        resp = self._client(self.a["usuario"]).post(
            DESDE_PEDIDO_URL, {"pedido": self.a["pedido"].pk}, format="json"
        )
        self.assertEqual(resp.status_code, 201, resp.data)
        factura = Factura.objects.get(pk=resp.data["id"])
        self.assertEqual(factura.factura_detalles.get().cantidad, Decimal("2"))

    def test_factura_cancelada_libera_sus_piezas(self):
        self.assertEqual(self._facturar(3).status_code, 200)
        Factura.objects.update(estatus=Factura.FacturaStatus.CANCELADA)
        self.assertEqual(self._facturar(3).status_code, 200)

    def test_factura_eliminada_libera_sus_piezas(self):
        self.assertEqual(self._facturar(3).status_code, 200)
        Factura.objects.get().soft_delete()
        self.assertEqual(self._facturar(3).status_code, 200)

    def test_renglon_previo_sin_talla_cuenta_como_facturado(self):
        factura = Factura.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], cliente=self.a["cliente"],
            moneda=self.moneda, pedido=self.a["pedido"], folio="F-LEGADO",
        )
        FacturaDetalle.objects.create(
            factura=factura, pedido_detalle=self.a["detalle"], producto=self.a["producto"],
            cantidad=Decimal("2"),
        )
        self.assertEqual(self._facturar(2).status_code, 400)
        self.assertEqual(self._facturar(1).status_code, 200)

    def test_factura_por_monto_bloquea_la_facturacion_por_piezas(self):
        Factura.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], cliente=self.a["cliente"],
            moneda=self.moneda, pedido=self.a["pedido"], folio="F-MONTO",
        )
        resp = self._facturar(1)
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("pedido", resp.data)

    def test_rechaza_cantidades_invalidas_sin_consumir_folio(self):
        serie = SerieFolio.objects.get(sucursal=self.a["sucursal"], tipo_documento="Factura")
        for cantidad in ("0", "1.5", "-1"):
            with self.subTest(cantidad=cantidad):
                resp = self._facturar(cantidad)
                self.assertEqual(resp.status_code, 400, resp.data)
        self.assertFalse(Factura.objects.exists())
        serie.refresh_from_db()
        self.assertEqual(serie.folio_actual, 0)

    def test_rechaza_talla_repetida(self):
        linea = {"pedido_detalle_talla": self.a["talla_pedido"].pk, "cantidad": 1}
        resp = self._client(self.a["usuario"]).post(
            ONBOARDING_URL,
            {"pedido": self.a["pedido"].pk, "factura_detalles": [linea, linea]},
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertFalse(Factura.objects.exists())

    def test_rechaza_renglon_sin_producto_de_catalogo(self):
        externa = PedidoDetalleTalla.objects.create(
            pedido_detalle=PedidoDetalle.objects.create(
                pedido=self.a["pedido"], producto_nombre_externo="Gorra externa",
                precio_unitario=Decimal("50.00"),
            ),
            talla=self.talla,
            cantidad=1,
        )
        resp = self._facturar(1, talla_pedido=externa)
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertFalse(Factura.objects.exists())

    def test_rechaza_linea_sin_talla(self):
        resp = self._client(self.a["usuario"]).post(
            ONBOARDING_URL,
            {
                "pedido": self.a["pedido"].pk,
                "factura_detalles": [{"pedido_detalle": self.a["detalle"].pk, "cantidad": 1}],
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertFalse(Factura.objects.exists())

    def test_onboarding_con_pedido_devuelve_piezas_por_talla(self):
        self.assertEqual(self._facturar(1).status_code, 200)
        resp = self._client(self.a["usuario"]).get(
            ONBOARDING_URL, {"pedido": self.a["pedido"].pk}
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.data["total_piezas_pedidas"], 3)
        self.assertEqual(resp.data["total_piezas_facturadas"], 1)
        self.assertEqual(resp.data["total_piezas_pendientes"], 2)
        talla = resp.data["tallas"][0]
        self.assertEqual(talla["pedido_detalle_talla"], self.a["talla_pedido"].pk)
        self.assertEqual(talla["talla_nombre"], "M")
        self.assertEqual(talla["cantidad_pendiente"], 2)

    def test_onboarding_con_pedido_de_otra_empresa_devuelve_404(self):
        resp = self._client(self.a["usuario"]).get(
            ONBOARDING_URL, {"pedido": self.b["pedido"].pk}
        )
        self.assertEqual(resp.status_code, 404, resp.data)

    def test_onboarding_pedido_invalido_devuelve_400(self):
        resp = self._client(self.a["usuario"]).get(ONBOARDING_URL, {"pedido": "abc"})
        self.assertEqual(resp.status_code, 400, resp.data)

    def test_onboarding_sin_pedido_sigue_listando_facturas(self):
        self.assertEqual(self._facturar(1).status_code, 200)
        resp = self._client(self.a["usuario"]).get(ONBOARDING_URL)
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(len(resp.data), 1)
        self.assertIn("folio", resp.data[0])


class FacturaDesglose(FinanzasBase):
    """GET /facturas/{id}/desglose/: la factura completa con las piezas de
    cada talla, acotada a la empresa del usuario."""

    def _url(self, factura_id):
        return f"/api/v1/finanzas/facturas/{factura_id}/desglose/"

    def _facturar(self, lineas):
        resp = self._client(self.a["usuario"]).post(
            ONBOARDING_URL,
            {
                "pedido": self.a["pedido"].pk,
                "factura_detalles": [
                    {"pedido_detalle_talla": talla.pk, "cantidad": cantidad}
                    for talla, cantidad in lineas
                ],
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        return resp.data["id"]

    def test_desglosa_conceptos_por_producto_y_talla(self):
        talla_xl = PedidoDetalleTalla.objects.create(
            pedido_detalle=self.a["detalle"],
            talla=Talla.objects.create(nombre="XL"),
            cantidad=4,
            precio_unitario=Decimal("120.00"),
        )
        factura_id = self._facturar([(self.a["talla_pedido"], 2), (talla_xl, 1)])

        resp = self._client(self.a["usuario"]).get(self._url(factura_id))
        self.assertEqual(resp.status_code, 200, resp.data)
        data = resp.data

        self.assertEqual(data["emisor"]["empresa"], self.a["empresa"].pk)
        self.assertEqual(data["receptor"]["cliente"], self.a["cliente"].pk)
        self.assertEqual(data["pedido"]["folio"], "PED-acme")
        self.assertEqual(data["pedido"]["metodo_pago"], "PUE")
        self.assertEqual(data["moneda"]["codigo_iso"], "MXN")

        self.assertEqual(len(data["conceptos"]), 1)
        concepto = data["conceptos"][0]
        self.assertEqual(concepto["producto"]["id"], self.a["producto"].pk)
        # #1688: el catálogo oficial se identifica por ``cod_proscai``.
        self.assertEqual(concepto["producto"]["cod_proscai"], self.a["producto"].cod_proscai)
        self.assertEqual(concepto["cantidad"], 3)
        self.assertEqual(concepto["subtotal"], "320.00")
        self.assertEqual(concepto["impuesto"], "51.20")
        self.assertEqual(concepto["total"], "371.20")

        tallas = {t["talla_nombre"]: t for t in concepto["tallas"]}
        self.assertEqual(tallas["M"]["cantidad"], 2)
        self.assertEqual(tallas["M"]["precio_unitario"], "100.00")
        self.assertEqual(tallas["M"]["porcentaje_impuesto"], "16.00")
        self.assertEqual(tallas["M"]["cantidad_pedida"], 3)
        self.assertEqual(tallas["M"]["cantidad_pendiente_pedido"], 1)
        self.assertEqual(tallas["XL"]["cantidad"], 1)
        self.assertEqual(tallas["XL"]["precio_unitario"], "120.00")
        self.assertEqual(tallas["XL"]["cantidad_pendiente_pedido"], 3)

        self.assertEqual(data["importes"]["total_piezas"], 3)
        self.assertEqual(data["importes"]["total"], "371.20")
        self.assertEqual(
            data["avance_pedido"],
            {"piezas_pedidas": 7, "piezas_facturadas": 3, "piezas_pendientes": 4},
        )

    def test_lista_las_parcialidades_del_pedido(self):
        primera = self._facturar([(self.a["talla_pedido"], 1)])
        segunda = self._facturar([(self.a["talla_pedido"], 2)])

        resp = self._client(self.a["usuario"]).get(self._url(segunda))
        self.assertEqual(resp.status_code, 200, resp.data)
        parcialidades = resp.data["parcialidades"]
        self.assertEqual([p["id"] for p in parcialidades], [primera, segunda])
        self.assertEqual([p["es_esta_factura"] for p in parcialidades], [False, True])
        self.assertEqual(resp.data["avance_pedido"]["piezas_pendientes"], 0)

    def test_factura_de_otra_empresa_devuelve_404(self):
        factura_id = self._facturar([(self.a["talla_pedido"], 1)])
        resp = self._client(self.b["usuario"]).get(self._url(factura_id))
        self.assertEqual(resp.status_code, 404, resp.data)

    def test_avance_sin_cfdi_cancelado_pero_las_piezas_siguen_apartadas(self):
        # #1302: el avance no cuenta la factura con el CFDI cancelado ante el SAT,
        # pero sus piezas siguen apartadas hasta cancelarla también en el ERP.
        primera = self._facturar([(self.a["talla_pedido"], 2)])
        Factura.objects.filter(pk=primera).update(cfdi_cancelado=True)
        segunda = self._facturar([(self.a["talla_pedido"], 1)])

        resp = self._client(self.a["usuario"]).get(self._url(segunda))
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(
            resp.data["avance_pedido"],
            {"piezas_pedidas": 3, "piezas_facturadas": 1, "piezas_pendientes": 2},
        )
        from finanzas.services.factura_service import FacturaService

        piezas = FacturaService.piezas_por_facturar(self.a["pedido"])
        self.assertEqual(piezas[0]["cantidad_pendiente"], 0)

    def test_factura_sin_pedido_ni_renglones(self):
        factura = Factura.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], cliente=self.a["cliente"],
            moneda=self.moneda, folio="F-MONTO", total=Decimal("100.00"),
        )
        resp = self._client(self.a["usuario"]).get(self._url(factura.pk))
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertIsNone(resp.data["pedido"])
        self.assertIsNone(resp.data["avance_pedido"])
        self.assertEqual(resp.data["conceptos"], [])
        self.assertEqual(resp.data["parcialidades"], [])
        self.assertEqual(resp.data["receptor"]["correo_facturas"], "pagos@acme.test")

    def test_renglon_previo_sin_talla(self):
        factura = Factura.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], cliente=self.a["cliente"],
            moneda=self.moneda, pedido=self.a["pedido"], folio="F-LEGADO",
        )
        FacturaDetalle.objects.create(
            factura=factura, pedido_detalle=self.a["detalle"], producto=self.a["producto"],
            cantidad=Decimal("3"), precio_unitario=Decimal("100.00"),
        )
        resp = self._client(self.a["usuario"]).get(self._url(factura.pk))
        self.assertEqual(resp.status_code, 200, resp.data)
        talla = resp.data["conceptos"][0]["tallas"][0]
        self.assertIsNone(talla["talla_nombre"])
        self.assertIsNone(talla["cantidad_pendiente_pedido"])
        self.assertEqual(talla["cantidad"], 3)
        self.assertEqual(resp.data["avance_pedido"]["piezas_pendientes"], 0)

    def test_incluye_cobranza(self):
        factura_id = self._facturar([(self.a["talla_pedido"], 1)])
        factura = Factura.objects.get(pk=factura_id)
        CuentaPorCobrar.objects.create(
            empresa=self.a["empresa"], cliente=self.a["cliente"], factura=factura,
            total=factura.total, saldo=factura.total,
        )
        resp = self._client(self.a["usuario"]).get(self._url(factura_id))
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(len(resp.data["cobranza"]), 1)
        self.assertEqual(resp.data["cobranza"][0]["saldo"], "116.00")


class Defecto2PolizaDetalleSerializer(FinanzasBase):
    """``PolizaDetalleRelacionadoSerializer`` ya no revienta por ``source``
    redundante, y sigue devolviendo los mismos enteros."""

    def _crear_cuentas(self, empresa):
        CuentaContable.objects.create(
            empresa=empresa, codigo="1050", nombre="Clientes",
            tipo=CuentaContable.CuentaTipo.ACTIVO,
        )
        CuentaContable.objects.create(
            empresa=empresa, codigo="4000", nombre="Ventas",
            tipo=CuentaContable.CuentaTipo.INGRESO,
        )
        CuentaContable.objects.create(
            empresa=empresa, codigo="2080", nombre="IVA trasladado",
            tipo=CuentaContable.CuentaTipo.PASIVO,
        )
        return CentroCosto.objects.create(
            empresa=empresa, codigo="CC01", nombre="General"
        )

    def test_serializer_se_instancia_sin_error(self):
        campos = list(PolizaDetalleRelacionadoSerializer().fields)
        self.assertIn("cuenta_contable_id", campos)
        self.assertIn("centro_costo_id", campos)

    def test_devuelve_los_enteros_correctos(self):
        empresa = self.a["empresa"]
        centro_costo = self._crear_cuentas(empresa)
        cuenta = CuentaContable.objects.filter(empresa=empresa, codigo="1050").get()
        poliza = Poliza.objects.create(
            empresa=empresa, sucursal=self.a["sucursal"], centro_costo=centro_costo,
            folio="POL-000001", folio_consecutivo=1,
        )
        detalle = PolizaDetalle.objects.create(
            poliza=poliza, cuenta_contable=cuenta, centro_costo=centro_costo,
            cargo=Decimal("116.00"), abono=Decimal("0.00"), orden=1,
        )

        data = PolizaDetalleRelacionadoSerializer(detalle).data
        self.assertEqual(data["cuenta_contable_id"], cuenta.pk)
        self.assertEqual(data["centro_costo_id"], centro_costo.pk)
        self.assertIsInstance(data["cuenta_contable_id"], int)
        self.assertIsInstance(data["centro_costo_id"], int)
        self.assertEqual(data["cuenta_contable_codigo"], "1050")
        self.assertEqual(data["centro_costo_nombre"], "General")

    def test_detalle_de_cxc_responde_200_con_polizas(self):
        """El escenario que antes daba 500: CxC creada por
        ``registrar-pendiente-cobro`` (que siempre genera póliza)."""
        empresa = self.a["empresa"]
        self._crear_cuentas(empresa)
        for concepto, codigo in (
            (ConceptoContable.CLIENTES, "1050"),
            (ConceptoContable.INGRESO_VENTAS, "4000"),
            (ConceptoContable.IVA_TRASLADADO, "2080"),
        ):
            ConfiguracionContable.objects.create(
                empresa=empresa, concepto=concepto,
                cuenta_contable=CuentaContable.objects.get(empresa=empresa, codigo=codigo),
            )
        ParametrosContabilidad.objects.create(empresa=empresa, contabilizacion_automatica=True)
        client = self._client(self.a["usuario"])

        creada = client.post(
            PENDIENTE_COBRO_URL,
            {
                "cliente": self.a["cliente"].pk,
                "moneda": self.moneda.pk,
                "folio": "F-001",
                "subtotal": "100.00",
                "descuento": "0.00",
                "impuestos": "16.00",
                "total": "116.00",
            },
            format="json",
        )
        self.assertEqual(creada.status_code, 201, creada.data)
        cxc_id = creada.data["cuenta_por_cobrar"]["id"]

        detalle = client.get(f"{CXC_URL}{cxc_id}/")
        self.assertEqual(detalle.status_code, 200, detalle.data)
        self.assertTrue(detalle.data["polizas"], "la póliza debe venir serializada")
        renglon = detalle.data["polizas"][0]["detalles"][0]
        self.assertIsInstance(renglon["cuenta_contable_id"], int)
        self.assertIsInstance(renglon["centro_costo_id"], int)


class Defecto3FechaEmision(FinanzasBase):
    """``fecha_emision``/``fecha`` se fijan al crear y ya no se reescriben."""

    CAMPOS = [
        (Factura, "fecha_emision"),
        (CuentaPorCobrar, "fecha_emision"),
        (FacturaProveedor, "fecha_emision"),
        (CuentaPorPagar, "fecha_emision"),
        (Poliza, "fecha"),
    ]

    def test_los_cinco_campos_se_fijan_al_crear_y_no_se_reescriben(self):
        """El invariante es que la fecha se fije al crear y ``save()`` no la toque.

        Antes se exigía ``auto_now_add``, que la fija pero además impide
        *elegirla*: toda fila queda fechada el día de su captura. Eso es
        justamente lo que no sirve para la fecha contable --una factura de ayer
        contabilizada hoy pertenece al periodo de la factura--, así que estos
        campos usan ``default`` y el serializer decide si los expone.
        """
        for modelo, nombre in self.CAMPOS:
            with self.subTest(modelo=modelo.__name__):
                campo = modelo._meta.get_field(nombre)
                self.assertFalse(campo.auto_now, f"{modelo.__name__}.{nombre} sigue en auto_now")
                self.assertTrue(
                    campo.auto_now_add or campo.has_default(),
                    f"{modelo.__name__}.{nombre} no se fija solo al crear",
                )

    def test_factura_no_reescribe_fecha_emision_en_save(self):
        factura = Factura.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"],
            cliente=self.a["cliente"], moneda=self.moneda, folio="F-100",
        )
        antigua = date(2020, 1, 15)
        Factura.objects.filter(pk=factura.pk).update(fecha_emision=antigua)
        factura.refresh_from_db()

        factura.observaciones = "editada"
        factura.save()
        factura.refresh_from_db()

        self.assertEqual(factura.fecha_emision, antigua)

    def test_cuenta_por_cobrar_no_reescribe_fecha_emision_en_save(self):
        factura = Factura.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"],
            cliente=self.a["cliente"], moneda=self.moneda, folio="F-101",
        )
        cxc = CuentaPorCobrar.objects.create(
            cliente=self.a["cliente"], factura=factura,
            total=Decimal("100.00"), saldo=Decimal("100.00"),
        )
        antigua = date(2019, 6, 30)
        CuentaPorCobrar.objects.filter(pk=cxc.pk).update(fecha_emision=antigua)
        cxc.refresh_from_db()

        # El ciclo real de una CxC: se abona y cambia de estatus.
        cxc.saldo = Decimal("0.00")
        cxc.estatus = CuentaPorCobrar.EstatusCxC.PAGADA
        cxc.save()
        cxc.refresh_from_db()

        self.assertEqual(cxc.fecha_emision, antigua)

    def test_poliza_no_reescribe_fecha_en_save(self):
        centro_costo = CentroCosto.objects.create(
            empresa=self.a["empresa"], codigo="CC01", nombre="General"
        )
        poliza = Poliza.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"],
            centro_costo=centro_costo, folio="POL-000001", folio_consecutivo=1,
        )
        antigua = date(2021, 3, 1)
        Poliza.objects.filter(pk=poliza.pk).update(fecha=antigua)
        poliza.refresh_from_db()

        poliza.concepto = "reclasificado"
        poliza.save()
        poliza.refresh_from_db()

        self.assertEqual(poliza.fecha, antigua)

    def test_fecha_emision_sigue_siendo_read_only_en_el_serializer(self):
        """No hay cambio de contrato: sigue siendo de solo lectura."""
        from finanzas.api.serializers import CuentaPorCobrarSerializer, FacturaSerializer

        self.assertTrue(FacturaSerializer().fields["fecha_emision"].read_only)
        self.assertTrue(CuentaPorCobrarSerializer().fields["fecha_emision"].read_only)


class Defecto4SucursalDefault(FinanzasBase):
    """``desde_pedido`` y ``onboarding`` sin ``sucursal_default`` responden 400
    limpio (antes 500)."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        # Usuario de la empresa A sin sucursal_default.
        cls.sin_sucursal = Usuario.objects.create(
            username="sin@acme.test", email="sin@acme.test", empresa=cls.a["empresa"]
        )
        # Tenant cuya única sucursal está inactiva -> no hay respaldo posible.
        cls.c = cls._tenant("initech", "QRO", "c@initech.test", sucursal_activa=False)
        cls.c_sin_sucursal = Usuario.objects.create(
            username="sin@initech.test", email="sin@initech.test", empresa=cls.c["empresa"]
        )
        # Escribir en finanzas exige ``E-FIN-FACTURAS`` en la empresa del usuario.
        from seguridad.models import Permiso, UsuarioPermiso

        permiso = Permiso.objects.get(clave="E-FIN-FACTURAS")
        for user in (cls.sin_sucursal, cls.c_sin_sucursal):
            UsuarioPermiso.objects.create(
                usuario=user, permiso=permiso, tipo=UsuarioPermiso.TIPO_GRANT, empresa=user.empresa,
            )
        # El respaldo solo es una sucursal que el usuario ve (#753).
        cls.sin_sucursal.sucursales.add(cls.a["sucursal"])

    def test_sin_sucursal_default_usa_el_respaldo_y_factura(self):
        client = self._client(self.sin_sucursal)
        resp = client.post(
            DESDE_PEDIDO_URL, {"pedido": self.a["pedido"].pk}, format="json"
        )
        self.assertEqual(resp.status_code, 201, resp.data)
        factura = Factura.objects.get()
        self.assertEqual(factura.sucursal_id, self.a["sucursal"].pk)

    def test_sin_sucursal_disponible_devuelve_400(self):
        client = self._client(self.c_sin_sucursal)
        resp = client.post(
            DESDE_PEDIDO_URL, {"pedido": self.c["pedido"].pk}, format="json"
        )
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("sucursal", resp.data)
        self.assertFalse(Factura.objects.exists())

    def test_mismo_contrato_400_que_registrar_pendiente_cobro(self):
        client = self._client(self.c_sin_sucursal)
        desde_pedido = client.post(
            DESDE_PEDIDO_URL, {"pedido": self.c["pedido"].pk}, format="json"
        )
        pendiente = client.post(
            PENDIENTE_COBRO_URL,
            {
                "cliente": self.c["cliente"].pk,
                "moneda": self.moneda.pk,
                "subtotal": "100.00",
                "total": "100.00",
            },
            format="json",
        )
        self.assertEqual(desde_pedido.status_code, pendiente.status_code)
        self.assertEqual(
            str(desde_pedido.data["sucursal"][0]), str(pendiente.data["sucursal"][0])
        )

    def test_sucursal_default_de_otra_empresa_no_se_usa(self):
        """``_get_default_sucursal`` valida la empresa: aporta aislamiento."""
        usuario = Usuario.objects.create(
            username="cruzado@acme.test",
            email="cruzado@acme.test",
            empresa=self.a["empresa"],
            sucursal_default=self.b["sucursal"],
        )
        from seguridad.models import Permiso, UsuarioPermiso

        UsuarioPermiso.objects.create(
            usuario=usuario, permiso=Permiso.objects.get(clave="E-FIN-FACTURAS"),
            tipo=UsuarioPermiso.TIPO_GRANT, empresa=self.a["empresa"],
        )
        usuario.sucursales.add(self.a["sucursal"])  # el respaldo solo es una sucursal que ve (#753)
        client = self._client(usuario)
        resp = client.post(
            DESDE_PEDIDO_URL, {"pedido": self.a["pedido"].pk}, format="json"
        )
        self.assertEqual(resp.status_code, 201, resp.data)
        factura = Factura.objects.get()
        self.assertEqual(factura.sucursal_id, self.a["sucursal"].pk)
        self.assertNotEqual(factura.sucursal_id, self.b["sucursal"].pk)

    def test_onboarding_sin_sucursal_default_usa_el_respaldo(self):
        """``store_factura`` leía ``sucursal_default`` por su cuenta: sin ella
        el folio no resolvía y el error escapaba como 500."""
        client = self._client(self.sin_sucursal)
        resp = client.post(
            ONBOARDING_URL,
            {
                "pedido": self.a["pedido"].pk,
                "factura_detalles": [
                    {"pedido_detalle_talla": self.a["talla_pedido"].pk, "cantidad": 3}
                ],
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        factura = Factura.objects.get()
        self.assertEqual(factura.sucursal_id, self.a["sucursal"].pk)

    def test_onboarding_sin_sucursal_disponible_devuelve_400(self):
        client = self._client(self.c_sin_sucursal)
        resp = client.post(
            ONBOARDING_URL,
            {
                "pedido": self.c["pedido"].pk,
                "factura_detalles": [
                    {"pedido_detalle_talla": self.c["talla_pedido"].pk, "cantidad": 1}
                ],
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("sucursal", resp.data)
        self.assertFalse(Factura.objects.exists())


class Defecto5PendienteCobroDobleFacturacion(FinanzasBase):
    """``registrar_pendiente_cobro`` aceptaba un ``pedido`` ya facturado: no
    aplicaba el guard de doble facturación ni bloqueaba el Pedido."""

    def test_rechaza_pedido_ya_facturado(self):
        client = self._client(self.a["usuario"])
        primera = client.post(
            DESDE_PEDIDO_URL, {"pedido": self.a["pedido"].pk}, format="json"
        )
        self.assertEqual(primera.status_code, 201, primera.data)

        segunda = client.post(
            PENDIENTE_COBRO_URL,
            {
                "cliente": self.a["cliente"].pk,
                "moneda": self.moneda.pk,
                "pedido": self.a["pedido"].pk,
                "folio": "F-DUP",
                "subtotal": "100.00",
                "total": "100.00",
            },
            format="json",
        )
        self.assertEqual(segunda.status_code, 400, segunda.data)
        self.assertIn("pedido", segunda.data)
        self.assertEqual(
            Factura.objects.filter(pedido=self.a["pedido"], activo=True).count(), 1
        )

    def test_sin_pedido_sigue_registrando(self):
        """No regresión: el guard solo aplica cuando viene ``pedido``."""
        empresa = self.a["empresa"]
        CuentaContable.objects.create(
            empresa=empresa, codigo="1050", nombre="Clientes",
            tipo=CuentaContable.CuentaTipo.ACTIVO,
        )
        CuentaContable.objects.create(
            empresa=empresa, codigo="4000", nombre="Ventas",
            tipo=CuentaContable.CuentaTipo.INGRESO,
        )
        CentroCosto.objects.create(empresa=empresa, codigo="CC01", nombre="General")

        resp = self._client(self.a["usuario"]).post(
            PENDIENTE_COBRO_URL,
            {
                "cliente": self.a["cliente"].pk,
                "moneda": self.moneda.pk,
                "folio": "F-001",
                "subtotal": "100.00",
                "total": "100.00",
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(Factura.objects.count(), 1)


class Defecto6AltaLineasHijas(FinanzasBase):
    """Alta de líneas hijas en los 5 documentos de finanzas. Solo ``create()``;
    ``update()`` de renglones queda fuera (ver DOCS/negocio/bloqueo-lineas-hijas-finanzas.md)."""

    # -- Póliza -----------------------------------------------------------

    def test_poliza_crea_detalles_anidados(self):
        empresa = self.a["empresa"]
        cuenta_cargo, cuenta_abono, centro_costo = self._crear_cuentas_contables(empresa)
        client = self._client(self.a["usuario"])

        resp = client.post(
            POLIZAS_URL,
            {
                "sucursal": self.a["sucursal"].pk,
                "centro_costo": centro_costo.pk,
                "tipo": Poliza.PolizaTipo.DIARIO.value,
                "poliza_detalles": [
                    {"cuenta_contable": cuenta_cargo.pk, "centro_costo": centro_costo.pk, "cargo": "100.00", "abono": "0.00", "orden": 1},
                    {"cuenta_contable": cuenta_abono.pk, "centro_costo": centro_costo.pk, "cargo": "0.00", "abono": "100.00", "orden": 2},
                ],
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.data)
        poliza = Poliza.objects.get(pk=resp.data["id"])
        self.assertEqual(poliza.poliza_detalles.count(), 2)
        self.assertEqual(resp.data["total_cargos"], "100.00")
        self.assertEqual(resp.data["total_abonos"], "100.00")

    def test_poliza_rechaza_cuenta_contable_de_otra_empresa(self):
        empresa_a = self.a["empresa"]
        _, _, centro_costo = self._crear_cuentas_contables(empresa_a)
        cuenta_ajena, _, _ = self._crear_cuentas_contables(self.b["empresa"])
        client = self._client(self.a["usuario"])

        resp = client.post(
            POLIZAS_URL,
            {
                "sucursal": self.a["sucursal"].pk,
                "centro_costo": centro_costo.pk,
                "poliza_detalles": [
                    {"cuenta_contable": cuenta_ajena.pk, "cargo": "100.00", "abono": "0.00"},
                ],
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("cuenta_contable", resp.data)
        self.assertFalse(PolizaDetalle.objects.filter(poliza__empresa=empresa_a).exists())

    def test_poliza_update_no_escribe_detalles(self):
        """PATCH con poliza_detalles no crea/edita líneas."""
        empresa = self.a["empresa"]
        cuenta_cargo, _, centro_costo = self._crear_cuentas_contables(empresa)
        poliza = Poliza.objects.create(empresa=empresa, sucursal=self.a["sucursal"], centro_costo=centro_costo)
        client = self._client(self.a["usuario"])

        resp = client.patch(
            f"{POLIZAS_URL}{poliza.pk}/",
            {"poliza_detalles": [{"cuenta_contable": cuenta_cargo.pk, "cargo": "50.00"}]},
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(poliza.poliza_detalles.count(), 0)

    # -- Cobro --------------------------------------------------------------

    def test_cobro_crea_detalle_y_aplica_saldo(self):
        empresa = self.a["empresa"]
        cuenta_bancaria = self._crear_cuenta_bancaria(empresa)
        factura = Factura.objects.create(
            empresa=empresa, sucursal=self.a["sucursal"], cliente=self.a["cliente"], moneda=self.moneda,
        )
        cxc = CuentaPorCobrar.objects.create(
            empresa=empresa, cliente=self.a["cliente"], factura=factura,
            total=Decimal("100.00"), saldo=Decimal("100.00"),
        )
        client = self._client(self.a["usuario"])

        resp = client.post(
            COBROS_URL,
            {
                "cliente": self.a["cliente"].pk,
                "cuenta_bancaria": cuenta_bancaria.pk,
                "total_cobrado": "100.00",
                "cobro_detalles": [{"cxc": cxc.pk, "importe_aplicado": "100.00"}],
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.data)
        cobro = Cobro.objects.get(pk=resp.data["id"])
        self.assertEqual(cobro.cobro_detalles.count(), 1)
        self.assertEqual(cobro.estatus, Cobro.Estatus.APLICADO)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("0.00"))
        self.assertEqual(cxc.estatus, CuentaPorCobrar.EstatusCxC.PAGADA)

    def test_cobro_rechaza_cxc_de_otra_empresa(self):
        empresa_a = self.a["empresa"]
        cuenta_bancaria = self._crear_cuenta_bancaria(empresa_a)
        factura_b = Factura.objects.create(
            empresa=self.b["empresa"], sucursal=self.b["sucursal"], cliente=self.b["cliente"], moneda=self.moneda,
        )
        cxc_ajena = CuentaPorCobrar.objects.create(
            empresa=self.b["empresa"], cliente=self.b["cliente"], factura=factura_b,
            total=Decimal("100.00"), saldo=Decimal("100.00"),
        )
        client = self._client(self.a["usuario"])

        resp = client.post(
            COBROS_URL,
            {
                "cliente": self.a["cliente"].pk,
                "cuenta_bancaria": cuenta_bancaria.pk,
                "total_cobrado": "100.00",
                "cobro_detalles": [{"cxc": cxc_ajena.pk, "importe_aplicado": "100.00"}],
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("cobro_detalles", resp.data)

    # -- Pago -----------------------------------------------------------------

    def test_pago_crea_detalle_y_aplica_saldo(self):
        empresa = self.a["empresa"]
        cuenta_bancaria = self._crear_cuenta_bancaria(empresa)
        _, _, _, _, _, _, factura_proveedor = self._crear_oc_recepcion_y_factura_proveedor(
            empresa, self.a["sucursal"], self.a["usuario"]
        )
        # La factura se deja Registrada: la API ya no permite una CxP viva sobre una
        # factura que no lo está, así que ese estado armado por ORM es inalcanzable
        # y el guard de aplicar_pago lo rechaza. La prueba cubre las líneas y el
        # saldo, no el estatus de la factura.
        factura_proveedor.estatus = FacturaProveedor.FacturaProveedorStatus.REGISTRADA
        factura_proveedor.save()
        cxp = CuentaPorPagar.objects.create(
            empresa=empresa, proveedor=factura_proveedor.proveedor, factura_proveedor=factura_proveedor,
            total=Decimal("50.00"), saldo=Decimal("50.00"),
        )
        client = self._client(self.a["usuario"])

        resp = client.post(
            PAGOS_URL,
            {
                "proveedor": factura_proveedor.proveedor.pk,
                "cuenta_bancaria": cuenta_bancaria.pk,
                "total_pagado": "50.00",
                "pago_detalles": [{"cxp": cxp.pk, "importe_aplicado": "50.00"}],
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.data)
        pago = Pago.objects.get(pk=resp.data["id"])
        self.assertEqual(pago.pago_detalles.count(), 1)
        cxp.refresh_from_db()
        self.assertEqual(cxp.saldo, Decimal("0.00"))
        self.assertEqual(cxp.estatus, CuentaPorPagar.EstatusCxP.PAGADA)

    # -- Nota de crédito --------------------------------------------------------

    def test_nota_credito_crea_detalle(self):
        empresa = self.a["empresa"]
        factura = Factura.objects.create(
            empresa=empresa, sucursal=self.a["sucursal"], cliente=self.a["cliente"], moneda=self.moneda,
            total=Decimal("116.00"),
        )
        cxc = CuentaPorCobrar.objects.create(
            empresa=empresa, cliente=self.a["cliente"], factura=factura,
            total=Decimal("116.00"), saldo=Decimal("116.00"),
        )
        factura_detalle = FacturaDetalle.objects.create(
            factura=factura, pedido_detalle=self.a["detalle"], producto=self.a["producto"],
            cantidad=1, precio_unitario=Decimal("100.00"), total=Decimal("116.00"),
        )
        client = self._client(self.a["usuario"])

        resp = client.post(
            NOTAS_CREDITO_URL,
            {
                "factura": factura.pk,
                "cliente": self.a["cliente"].pk,
                "estatus": NotaCredito.Estatus.EMITIDA.value,
                "subtotal": "116.00", "total": "116.00",
                "nota_credito_detalles": [
                    {"factura_detalle": factura_detalle.pk, "cantidad": 1, "subtotal": "116.00", "total": "116.00"},
                ],
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.data)
        nota = NotaCredito.objects.get(pk=resp.data["id"])
        self.assertEqual(nota.nota_credito_detalles.count(), 1)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("0.00"))

    def test_nota_credito_rechaza_factura_detalle_de_otra_factura(self):
        empresa = self.a["empresa"]
        factura = Factura.objects.create(
            empresa=empresa, sucursal=self.a["sucursal"], cliente=self.a["cliente"], moneda=self.moneda,
        )
        otra_factura = Factura.objects.create(
            empresa=empresa, sucursal=self.a["sucursal"], cliente=self.a["cliente"], moneda=self.moneda,
        )
        detalle_ajeno = FacturaDetalle.objects.create(
            factura=otra_factura, pedido_detalle=self.a["detalle"], producto=self.a["producto"],
            cantidad=1, total=Decimal("50.00"),
        )
        client = self._client(self.a["usuario"])

        resp = client.post(
            NOTAS_CREDITO_URL,
            {
                "factura": factura.pk,
                "cliente": self.a["cliente"].pk,
                "subtotal": "50.00", "total": "50.00",
                "nota_credito_detalles": [
                    {"factura_detalle": detalle_ajeno.pk, "cantidad": 1, "subtotal": "50.00", "total": "50.00"},
                ],
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("factura_detalle", resp.data)

    # -- Factura de proveedor ----------------------------------------------

    def test_factura_proveedor_crea_detalle(self):
        empresa = self.a["empresa"]
        (
            proveedor, producto, oc, oc_detalle, recepcion, recepcion_detalle, _,
        ) = self._crear_oc_recepcion_y_factura_proveedor(empresa, self.a["sucursal"], self.a["usuario"])
        client = self._client(self.a["usuario"])

        resp = client.post(
            FACTURAS_PROVEEDOR_URL,
            {
                "proveedor": proveedor.pk,
                "sucursal": self.a["sucursal"].pk,
                "oc": oc.pk,
                "recepcion": recepcion.pk,
                "moneda": self.moneda.pk,
                "factura_proveedor_detalles": [
                    {
                        "oc_detalle": oc_detalle.pk,
                        "recepcion_detalle": recepcion_detalle.pk,
                        "producto": producto.pk,
                        "cantidad": "10",
                        "precio_unitario": "50.00",
                        "subtotal": "500.00", "total": "500.00",
                    },
                ],
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.data)
        factura_proveedor = FacturaProveedor.objects.get(pk=resp.data["id"])
        self.assertEqual(factura_proveedor.factura_proveedor_detalles.count(), 1)

    def test_factura_proveedor_rechaza_detalle_de_otra_oc(self):
        empresa = self.a["empresa"]
        (
            proveedor, producto, oc, _oc_detalle, recepcion, recepcion_detalle, _,
        ) = self._crear_oc_recepcion_y_factura_proveedor(empresa, self.a["sucursal"], self.a["usuario"])
        _, _, otra_oc, otro_oc_detalle, _, _, _ = self._crear_oc_recepcion_y_factura_proveedor(
            empresa, self.a["sucursal"], self.a["usuario"]
        )
        client = self._client(self.a["usuario"])

        resp = client.post(
            FACTURAS_PROVEEDOR_URL,
            {
                "proveedor": proveedor.pk,
                "sucursal": self.a["sucursal"].pk,
                "oc": oc.pk,
                "recepcion": recepcion.pk,
                "moneda": self.moneda.pk,
                "factura_proveedor_detalles": [
                    {
                        "oc_detalle": otro_oc_detalle.pk,
                        "recepcion_detalle": recepcion_detalle.pk,
                        "producto": producto.pk,
                        "cantidad": "10",
                        "subtotal": "500.00", "total": "500.00",
                    },
                ],
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("oc_detalle", resp.data)


class Defecto7ErroresDeNegocioYTransacciones(FinanzasBase):
    """Regresión de los arreglos de plomería de errores y de transacciones.

    Cada bloque anota el arreglo que blinda. Todos fallan si ese arreglo se
    revierte: es justo lo que faltó en 5898286, cuyos 10 tests pasaban igual con
    el bug puesto.
    """

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        # Únicos fixtures nuevos: los dos perfiles que la base no tenía y que
        # las pruebas de ``empresa`` server-side necesitan.
        cls.superusuario = Usuario.objects.create_superuser(
            username="root@test.mx", email="root@test.mx", password="x",
        )
        cls.admin_empresa = Usuario.objects.create(
            username="admin@acme.test", email="admin@acme.test",
            empresa=cls.a["empresa"], sucursal_default=cls.a["sucursal"],
            is_admin_empresa=True,
        )

    # -- helpers locales ----------------------------------------------------

    def _cxc(self, monto="100.00"):
        empresa = self.a["empresa"]
        factura = Factura.objects.create(
            empresa=empresa, sucursal=self.a["sucursal"],
            cliente=self.a["cliente"], moneda=self.moneda,
        )
        return CuentaPorCobrar.objects.create(
            empresa=empresa, cliente=self.a["cliente"], factura=factura,
            total=Decimal(monto), saldo=Decimal(monto),
        )

    def _cxp(self, tenant, monto="100.00"):
        proveedor, _, _, _, _, _, factura_proveedor = self._crear_oc_recepcion_y_factura_proveedor(
            tenant["empresa"], tenant["sucursal"], tenant["usuario"],
        )
        cxp = CuentaPorPagar.objects.create(
            empresa=tenant["empresa"], proveedor=proveedor,
            factura_proveedor=factura_proveedor,
            total=Decimal(monto), saldo=Decimal(monto),
        )
        return proveedor, cxp

    def _poliza_cuadrada(self, client, centro_costo, cargo, abono):
        return client.post(
            POLIZAS_URL,
            {
                "sucursal": self.a["sucursal"].pk,
                "centro_costo": centro_costo.pk,
                "tipo": Poliza.PolizaTipo.DIARIO.value,
                "poliza_detalles": [
                    {"cuenta_contable": cargo.pk, "cargo": "100.00", "abono": "0.00"},
                    {"cuenta_contable": abono.pk, "cargo": "0.00", "abono": "100.00"},
                ],
            },
            format="json",
        )

    def _asserta_error_de_campo(self, resp, campo, fragmento=None):
        """El cuerpo de error siempre es ``{"campo": ["mensaje", ...]}``."""
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn(campo, resp.data)
        self.assertIsInstance(resp.data[campo], list, resp.data)
        self.assertTrue(resp.data[campo], resp.data)
        if fragmento is not None:
            self.assertIn(fragmento, str(resp.data[campo][0]))

    # == 2. PATCH con líneas anidadas se ignora, no revienta =================
    # Blinda: CreateOnlyNestedLinesMixin en CobroSerializer y PagoSerializer.
    # Sin el mixin, DRF levanta AssertionError en raise_errors_on_nested_writes
    # y estas pruebas fallan con 500.

    def test_cobro_borrador_patch_reemplaza_lineas(self):  # EC-541
        cuenta_bancaria = self._crear_cuenta_bancaria(self.a["empresa"])
        cxc = self._cxc()
        cobro = Cobro.objects.create(
            empresa=self.a["empresa"], cliente=self.a["cliente"],
            cuenta_bancaria=cuenta_bancaria, total_cobrado=Decimal("0.00"),
            estatus=Cobro.Estatus.BORRADOR.value, observaciones="antes",
        )
        client = self._client(self.a["usuario"])
        url = f"{COBROS_URL}{cobro.pk}/"

        resp = client.patch(
            url,
            {"observaciones": "despues", "cobro_detalles": [{"cxc": cxc.pk, "importe_aplicado": "10.00"}]},
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        cobro.refresh_from_db()
        self.assertEqual(cobro.observaciones, "despues")
        self.assertEqual([str(d.importe_aplicado) for d in cobro.cobro_detalles.all()], ["10.00"])
        self.assertTrue(cobro.folio or cobro.folio is None)  # folio solo si hay serie COBROS

        resp = client.patch(url, {"cobro_detalles": [{"cxc": cxc.pk, "importe_aplicado": "25.00"}]}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual([str(d.importe_aplicado) for d in cobro.cobro_detalles.all()], ["25.00"])

        resp = client.patch(url, {"observaciones": "x"}, format="json")  # sin la llave: no toca líneas
        self.assertEqual(cobro.cobro_detalles.count(), 1)

    def test_cobro_borrador_patch_muchas_lineas_es_rapido(self):  # EC-541
        cuenta_bancaria = self._crear_cuenta_bancaria(self.a["empresa"])
        cobro = Cobro.objects.create(
            empresa=self.a["empresa"], cliente=self.a["cliente"],
            cuenta_bancaria=cuenta_bancaria, total_cobrado=Decimal("0.00"),
            estatus=Cobro.Estatus.BORRADOR.value,
        )
        # 30 CxC distintas: repetir una en el borrador es 400 desde #1556.
        lineas = [{"cxc": self._cxc().pk, "importe_aplicado": "1.00"} for _ in range(30)]
        inicio = time.perf_counter()
        resp = self._client(self.a["usuario"]).patch(
            f"{COBROS_URL}{cobro.pk}/", {"cobro_detalles": lineas}, format="json"
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(cobro.cobro_detalles.count(), 30)
        self.assertLess(time.perf_counter() - inicio, 2.0)

    def test_cobro_borrador_patch_lineas_cxc_ajena_400(self):  # EC-541
        cuenta_bancaria = self._crear_cuenta_bancaria(self.a["empresa"])
        cobro = Cobro.objects.create(
            empresa=self.a["empresa"], cliente=self.a["cliente"],
            cuenta_bancaria=cuenta_bancaria, total_cobrado=Decimal("0.00"),
            estatus=Cobro.Estatus.BORRADOR.value,
        )
        resp = self._client(self.a["usuario"]).patch(
            f"{COBROS_URL}{cobro.pk}/",
            {"cobro_detalles": [{"cxc": 999999, "importe_aplicado": "10.00"}]},
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(cobro.cobro_detalles.count(), 0)

    def test_cobro_aplicado_patch_con_lineas_responde_400(self):  # EC-541, #573
        cuenta_bancaria = self._crear_cuenta_bancaria(self.a["empresa"])
        cxc = self._cxc()
        cobro = Cobro.objects.create(
            empresa=self.a["empresa"], cliente=self.a["cliente"],
            cuenta_bancaria=cuenta_bancaria, total_cobrado=Decimal("0.00"),
            estatus=Cobro.Estatus.APLICADO.value,
        )
        resp = self._client(self.a["usuario"]).patch(
            f"{COBROS_URL}{cobro.pk}/",
            {"cobro_detalles": [{"cxc": cxc.pk, "importe_aplicado": "10.00"}]},
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(cobro.cobro_detalles.count(), 0)

    def test_pago_patch_ignora_lineas_y_actualiza_encabezado(self):
        cuenta_bancaria = self._crear_cuenta_bancaria(self.a["empresa"])
        proveedor, cxp = self._cxp(self.a)
        pago = Pago.objects.create(
            empresa=self.a["empresa"], proveedor=proveedor,
            cuenta_bancaria=cuenta_bancaria, total_pagado=Decimal("0.00"),
            estatus=Pago.Estatus.BORRADOR.value, observaciones="antes",
        )
        client = self._client(self.a["usuario"])

        resp = client.patch(
            f"{PAGOS_URL}{pago.pk}/",
            {
                "observaciones": "despues",
                "pago_detalles": [{"cxp": cxp.pk, "importe_aplicado": "10.00"}],
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        pago.refresh_from_db()
        self.assertEqual(pago.pago_detalles.count(), 0)
        self.assertEqual(pago.observaciones, "despues")

    def test_nota_credito_patch_ignora_lineas(self):
        empresa = self.a["empresa"]
        factura = Factura.objects.create(
            empresa=empresa, sucursal=self.a["sucursal"],
            cliente=self.a["cliente"], moneda=self.moneda,
        )
        factura_detalle = FacturaDetalle.objects.create(
            factura=factura, pedido_detalle=self.a["detalle"], producto=self.a["producto"],
            cantidad=1, total=Decimal("50.00"),
        )
        nota = NotaCredito.objects.create(
            factura=factura, cliente=self.a["cliente"], subtotal=Decimal("50.00"), total=Decimal("50.00"),
            estatus=NotaCredito.Estatus.BORRADOR.value, motivo="antes",
        )
        client = self._client(self.a["usuario"])

        resp = client.patch(
            f"{NOTAS_CREDITO_URL}{nota.pk}/",
            {
                "motivo": "despues",
                "nota_credito_detalles": [
                    {"factura_detalle": factura_detalle.pk, "cantidad": 1, "subtotal": "50.00", "total": "50.00"},
                ],
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        nota.refresh_from_db()
        self.assertEqual(nota.nota_credito_detalles.count(), 0)
        self.assertEqual(nota.motivo, "despues")

    def test_factura_proveedor_patch_ignora_lineas(self):
        (
            _, producto, _, oc_detalle, _, recepcion_detalle, factura_proveedor,
        ) = self._crear_oc_recepcion_y_factura_proveedor(
            self.a["empresa"], self.a["sucursal"], self.a["usuario"],
        )
        client = self._client(self.a["usuario"])

        resp = client.patch(
            f"{FACTURAS_PROVEEDOR_URL}{factura_proveedor.pk}/",
            {
                "observaciones": "despues",
                "factura_proveedor_detalles": [
                    {
                        "oc_detalle": oc_detalle.pk,
                        "recepcion_detalle": recepcion_detalle.pk,
                        "producto": producto.pk,
                        "cantidad": "1.00",
                    },
                ],
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        factura_proveedor.refresh_from_db()
        self.assertEqual(factura_proveedor.factura_proveedor_detalles.count(), 0)
        self.assertEqual(factura_proveedor.observaciones, "despues")

    # == 3. Póliza: contabilizar y cancelar ==================================
    # Blinda: quitar ``updated_at`` de ``update_fields`` en PolizaService.
    # Con el campo inexistente, Django levanta ValueError y ambas dan 500.

    def test_poliza_contabilizar_cambia_estatus(self):
        cargo, abono, centro_costo = self._crear_cuentas_contables(self.a["empresa"])
        client = self._client(self.a["usuario"])
        creada = self._poliza_cuadrada(client, centro_costo, cargo, abono)
        self.assertEqual(creada.status_code, 201, creada.data)

        resp = client.post(f"{POLIZAS_URL}{creada.data['id']}/contabilizar/", {}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        poliza = Poliza.objects.get(pk=creada.data["id"])
        self.assertEqual(poliza.estatus, Poliza.PolizaStatus.CONTABILIZADA.value)

    def test_poliza_cancelar_cambia_estatus(self):
        cargo, abono, centro_costo = self._crear_cuentas_contables(self.a["empresa"])
        client = self._client(self.a["usuario"])
        creada = self._poliza_cuadrada(client, centro_costo, cargo, abono)

        resp = client.post(f"{POLIZAS_URL}{creada.data['id']}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        poliza = Poliza.objects.get(pk=creada.data["id"])
        self.assertEqual(poliza.estatus, Poliza.PolizaStatus.CANCELADA.value)

    # == 4 y 6. Reglas de negocio: 400 con cuerpo en forma de lista ==========
    # Blinda: ErroresDeNegocioComo400Mixin + ErrorDeNegocio en los servicios.
    # Sin la traducción, la ValidationError de Django escapa como 500.

    def test_cobro_importe_mayor_al_saldo_devuelve_400(self):
        cuenta_bancaria = self._crear_cuenta_bancaria(self.a["empresa"])
        cxc = self._cxc("100.00")
        client = self._client(self.a["usuario"])

        resp = client.post(
            COBROS_URL,
            {
                "cliente": self.a["cliente"].pk,
                "cuenta_bancaria": cuenta_bancaria.pk,
                "total_cobrado": "500.00",
                "cobro_detalles": [{"cxc": cxc.pk, "importe_aplicado": "500.00"}],
            },
            format="json",
        )
        self._asserta_error_de_campo(resp, "cobro_detalles", "excede saldo")
        self.assertEqual(Cobro.objects.count(), 0)

    def test_cobro_suma_distinta_al_total_devuelve_400(self):
        cuenta_bancaria = self._crear_cuenta_bancaria(self.a["empresa"])
        cxc = self._cxc("100.00")
        client = self._client(self.a["usuario"])

        resp = client.post(
            COBROS_URL,
            {
                "cliente": self.a["cliente"].pk,
                "cuenta_bancaria": cuenta_bancaria.pk,
                "total_cobrado": "100.00",
                "cobro_detalles": [{"cxc": cxc.pk, "importe_aplicado": "50.00"}],
            },
            format="json",
        )
        self._asserta_error_de_campo(resp, "total_cobrado", "debe coincidir con total_cobrado")

    def test_pago_sin_lineas_devuelve_400(self):
        cuenta_bancaria = self._crear_cuenta_bancaria(self.a["empresa"])
        proveedor, _ = self._cxp(self.a)
        client = self._client(self.a["usuario"])

        resp = client.post(
            PAGOS_URL,
            {
                "proveedor": proveedor.pk,
                "cuenta_bancaria": cuenta_bancaria.pk,
                "total_pagado": "100.00",
            },
            format="json",
        )
        self._asserta_error_de_campo(resp, "pago_detalles", "al menos un detalle")
        self.assertEqual(Pago.objects.count(), 0)

    def test_contabilizar_poliza_descuadrada_devuelve_400(self):
        cargo, _, centro_costo = self._crear_cuentas_contables(self.a["empresa"])
        client = self._client(self.a["usuario"])
        creada = client.post(
            POLIZAS_URL,
            {
                "sucursal": self.a["sucursal"].pk,
                "centro_costo": centro_costo.pk,
                "poliza_detalles": [{"cuenta_contable": cargo.pk, "cargo": "100.00", "abono": "0.00"}],
            },
            format="json",
        )
        self.assertEqual(creada.status_code, 201, creada.data)

        resp = client.post(f"{POLIZAS_URL}{creada.data['id']}/contabilizar/", {}, format="json")

        self._asserta_error_de_campo(resp, "poliza_detalles", "debe ser igual a la")
        poliza = Poliza.objects.get(pk=creada.data["id"])
        self.assertEqual(poliza.estatus, Poliza.PolizaStatus.BORRADOR.value)

    def test_validacion_del_viewset_tambien_viene_en_lista(self):
        """Las dos fuentes de error —viewset y servicio— comparten forma."""
        _, _, centro_costo = self._crear_cuentas_contables(self.a["empresa"])
        cuenta_ajena, _, _ = self._crear_cuentas_contables(self.b["empresa"])
        client = self._client(self.a["usuario"])

        resp = client.post(
            POLIZAS_URL,
            {
                "sucursal": self.a["sucursal"].pk,
                "centro_costo": centro_costo.pk,
                "poliza_detalles": [{"cuenta_contable": cuenta_ajena.pk, "cargo": "100.00"}],
            },
            format="json",
        )
        self._asserta_error_de_campo(resp, "cuenta_contable", "no pertenece a la misma empresa")

    # == 5 y 9. El estrechamiento y la cobertura por construcción ============
    # Blinda: ``isinstance(exc, ErrorDeNegocio)`` en el mixin y las bases
    # FinanzasBase*ViewSet. No hay endpoint que levante una ValidationError de
    # Django no-de-negocio sin añadir código de producción, así que el
    # estrechamiento se prueba en la propia frontera.

    def test_mixin_convierte_error_de_negocio_a_400(self):
        viewset = CobroViewSet()
        viewset.headers = {}

        resp = viewset.handle_exception(
            ErrorDeNegocio({"cobro_detalles": ["Importe excede saldo."]})
        )

        self.assertEqual(resp.status_code, 400)
        self.assertIn("cobro_detalles", resp.data)
        self.assertIsInstance(resp.data["cobro_detalles"], list)

    def test_mixin_deja_pasar_la_validation_error_de_django(self):
        viewset = CobroViewSet()
        viewset.headers = {}

        with self.assertRaises(DjangoValidationError):
            viewset.handle_exception(
                DjangoValidationError({"campo": ["Dato corrupto en base."]})
            )

    def test_todos_los_viewsets_de_finanzas_traducen_el_error_de_negocio(self):
        # Se filtra por herencia y no por sufijo del nombre: hay viewsets que no
        # terminan en "ViewSet" (``ClienteViewSetContabilidad``) y un filtro por
        # nombre los dejaría fuera del barrido sin avisar.
        # ``dict.fromkeys`` deduplica: ``ClienteViewSet`` es un alias de
        # ``ClienteViewSetContabilidad`` y ``getmembers`` lo devuelve dos veces.
        viewsets_finanzas = list(dict.fromkeys(
            clase
            for _, clase in inspect.getmembers(finanzas_views, inspect.isclass)
            if clase.__module__ == finanzas_views.__name__
            and issubclass(clase, ViewSetMixin)
            and not clase.__name__.startswith("FinanzasBase")
        ))
        self.assertEqual(len(viewsets_finanzas), 23, sorted(c.__name__ for c in viewsets_finanzas))
        sin_cubrir = [
            c.__name__ for c in viewsets_finanzas
            if not issubclass(c, ErroresDeNegocioComo400Mixin)
        ]
        self.assertEqual(sin_cubrir, [])

    def test_un_viewset_sin_servicios_tambien_traduce(self):
        """FacturaProveedorViewSet no llevaba el mixin antes de las bases."""
        viewset = FacturaProveedorViewSet()
        viewset.headers = {}

        resp = viewset.handle_exception(ErrorDeNegocio({"oc": ["Regla de negocio."]}))

        self.assertEqual(resp.status_code, 400)
        self.assertIn("oc", resp.data)

    # == 7. Tenencia por línea: 400 y CERO filas =============================
    # Blinda: ``@transaction.atomic`` en PolizaViewSet.perform_create y en
    # FacturaProveedorViewSet.perform_create. Sin él el encabezado ya está
    # confirmado y queda huérfano pese al 400.

    def test_poliza_con_linea_ajena_no_deja_encabezado_huerfano(self):
        _, _, centro_costo = self._crear_cuentas_contables(self.a["empresa"])
        cuenta_ajena, _, _ = self._crear_cuentas_contables(self.b["empresa"])
        client = self._client(self.a["usuario"])
        polizas_antes = Poliza.objects.count()

        resp = client.post(
            POLIZAS_URL,
            {
                "sucursal": self.a["sucursal"].pk,
                "centro_costo": centro_costo.pk,
                "poliza_detalles": [{"cuenta_contable": cuenta_ajena.pk, "cargo": "100.00"}],
            },
            format="json",
        )

        self._asserta_error_de_campo(resp, "cuenta_contable")
        self.assertEqual(Poliza.objects.count(), polizas_antes)
        self.assertEqual(PolizaDetalle.objects.count(), 0)

    def test_poliza_con_segunda_linea_ajena_revierte_la_primera(self):
        cargo, _, centro_costo = self._crear_cuentas_contables(self.a["empresa"])
        cuenta_ajena, _, _ = self._crear_cuentas_contables(self.b["empresa"])
        client = self._client(self.a["usuario"])
        polizas_antes = Poliza.objects.count()

        resp = client.post(
            POLIZAS_URL,
            {
                "sucursal": self.a["sucursal"].pk,
                "centro_costo": centro_costo.pk,
                "poliza_detalles": [
                    {"cuenta_contable": cargo.pk, "cargo": "100.00", "abono": "0.00"},
                    {"cuenta_contable": cuenta_ajena.pk, "cargo": "0.00", "abono": "100.00"},
                ],
            },
            format="json",
        )

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(Poliza.objects.count(), polizas_antes)
        self.assertEqual(PolizaDetalle.objects.count(), 0)

    def test_factura_proveedor_con_linea_invalida_no_deja_encabezado_huerfano(self):
        (
            proveedor, _, oc, oc_detalle, recepcion, recepcion_detalle, _,
        ) = self._crear_oc_recepcion_y_factura_proveedor(
            self.a["empresa"], self.a["sucursal"], self.a["usuario"],
        )
        producto_ajeno = Producto.objects.create(tipo=_tipo_producto(), empresa=self.b["empresa"], nombre="Insumo ajeno")
        client = self._client(self.a["usuario"])
        facturas_antes = FacturaProveedor.objects.count()

        resp = client.post(
            FACTURAS_PROVEEDOR_URL,
            {
                "sucursal": self.a["sucursal"].pk,
                "proveedor": proveedor.pk,
                "oc": oc.pk,
                "recepcion": recepcion.pk,
                "moneda": self.moneda.pk,
                "folio": "FP-HUERFANA",
                "factura_proveedor_detalles": [
                    {
                        "oc_detalle": oc_detalle.pk,
                        "recepcion_detalle": recepcion_detalle.pk,
                        "producto": producto_ajeno.pk,
                        "cantidad": "1.00",
                    },
                ],
            },
            format="json",
        )

        self._asserta_error_de_campo(resp, "producto", "no pertenece a la misma empresa")
        self.assertEqual(FacturaProveedor.objects.count(), facturas_antes)
        self.assertFalse(FacturaProveedor.objects.filter(folio="FP-HUERFANA").exists())

    def test_pago_con_cxp_de_otra_empresa_se_rechaza(self):
        cuenta_bancaria = self._crear_cuenta_bancaria(self.a["empresa"])
        proveedor_propio, _ = self._cxp(self.a)
        _, cxp_ajena = self._cxp(self.b)
        client = self._client(self.a["usuario"])
        pagos_antes = Pago.objects.count()

        resp = client.post(
            PAGOS_URL,
            {
                "proveedor": proveedor_propio.pk,
                "cuenta_bancaria": cuenta_bancaria.pk,
                "total_pagado": "100.00",
                "estatus": Pago.Estatus.BORRADOR.value,
                "pago_detalles": [{"cxp": cxp_ajena.pk, "importe_aplicado": "100.00"}],
            },
            format="json",
        )

        # EC-874: responde igual que un id inexistente; antes decía "no pertenece a la
        # misma empresa" y confirmaba que la CxP existe.
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertNotIn("no pertenece", str(resp.data))
        self.assertIn("cxp", resp.data["pago_detalles"][0])
        self.assertEqual(Pago.objects.count(), pagos_antes)

    # == 8. ``empresa`` la resuelve el servidor ==============================
    # Blinda: EmpresaResueltaEnServidorMixin.

    def test_usuario_normal_no_manda_empresa_y_cae_en_la_suya(self):
        cargo, _, centro_costo = self._crear_cuentas_contables(self.a["empresa"])
        client = self._client(self.a["usuario"])

        resp = client.post(
            POLIZAS_URL,
            {
                "sucursal": self.a["sucursal"].pk,
                "centro_costo": centro_costo.pk,
                "poliza_detalles": [{"cuenta_contable": cargo.pk, "cargo": "1.00"}],
            },
            format="json",
        )

        self.assertEqual(resp.status_code, 201, resp.data)
        poliza = Poliza.objects.get(pk=resp.data["id"])
        self.assertEqual(poliza.empresa_id, self.a["empresa"].pk)

    def test_empresa_ajena_en_el_payload_se_ignora(self):
        cargo, _, centro_costo = self._crear_cuentas_contables(self.a["empresa"])
        client = self._client(self.admin_empresa)

        resp = client.post(
            POLIZAS_URL,
            {
                "empresa": self.b["empresa"].pk,
                "sucursal": self.a["sucursal"].pk,
                "centro_costo": centro_costo.pk,
                "poliza_detalles": [{"cuenta_contable": cargo.pk, "cargo": "1.00"}],
            },
            format="json",
        )

        self.assertEqual(resp.status_code, 201, resp.data)
        poliza = Poliza.objects.get(pk=resp.data["id"])
        self.assertEqual(poliza.empresa_id, self.a["empresa"].pk)
        self.assertFalse(Poliza.objects.filter(empresa=self.b["empresa"]).exists())

    def test_superusuario_no_crea_en_otra_empresa(self):
        # EC-798: el superusuario opera sólo en su empresa activa.
        cargo, _, centro_costo = self._crear_cuentas_contables(self.b["empresa"])
        client = self._client(self.superusuario)

        resp = client.post(
            POLIZAS_URL,
            {
                "empresa": self.b["empresa"].pk,
                "sucursal": self.b["sucursal"].pk,
                "centro_costo": centro_costo.pk,
                "poliza_detalles": [{"cuenta_contable": cargo.pk, "cargo": "1.00"}],
            },
            format="json",
        )

        self.assertIn(resp.status_code, (400, 403), resp.data)
        self.assertFalse(Poliza.objects.filter(empresa=self.b["empresa"]).exists())

    def test_patch_no_reasigna_la_empresa(self):
        _, _, centro_costo = self._crear_cuentas_contables(self.a["empresa"])
        poliza = Poliza.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], centro_costo=centro_costo,
        )
        client = self._client(self.a["usuario"])

        resp = client.patch(
            f"{POLIZAS_URL}{poliza.pk}/",
            {"empresa": self.b["empresa"].pk, "concepto": "editado"},
            format="json",
        )

        self.assertEqual(resp.status_code, 200, resp.data)
        poliza.refresh_from_db()
        self.assertEqual(poliza.empresa_id, self.a["empresa"].pk)
        self.assertEqual(poliza.concepto, "editado")


class Defecto8NotaCreditoCancelarRevierteCxC(FinanzasBase):
    """Cancelar una nota de crédito emitida devuelve el importe a la CxC.

    Antes, ``cancelar`` sólo cambiaba el estatus: el saldo de la CxC quedaba
    rebajado para siempre. Cobro y Pago sí revierten al cancelar.
    """

    def _factura_con_cxc(self, total="1000.00"):
        empresa = self.a["empresa"]
        factura = Factura.objects.create(
            empresa=empresa, sucursal=self.a["sucursal"],
            cliente=self.a["cliente"], moneda=self.moneda, total=Decimal(total),
        )
        cxc = CuentaPorCobrar.objects.create(
            empresa=empresa, cliente=self.a["cliente"], factura=factura,
            total=Decimal(total), saldo=Decimal(total),
        )
        return factura, cxc

    def test_cancelar_nota_emitida_devuelve_el_saldo_y_recalcula_estatus(self):
        factura, cxc = self._factura_con_cxc("1000.00")
        client = self._client(self.a["usuario"])

        resp = client.post(
            NOTAS_CREDITO_URL,
            {
                "factura": factura.pk, "cliente": self.a["cliente"].pk,
                "estatus": NotaCredito.Estatus.EMITIDA.value, "subtotal": "250.00", "total": "250.00",
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.data)
        nota_id = resp.data["id"]
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("750.00"))
        self.assertEqual(cxc.estatus, CuentaPorCobrar.EstatusCxC.PARCIAL)

        resp = client.post(f"{NOTAS_CREDITO_URL}{nota_id}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.data["estatus"], NotaCredito.Estatus.CANCELADA.value)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("1000.00"))
        self.assertEqual(cxc.estatus, CuentaPorCobrar.EstatusCxC.PENDIENTE)

    def test_cancelar_nota_que_dejo_la_cxc_pagada_la_regresa_a_pendiente(self):
        factura, cxc = self._factura_con_cxc("500.00")
        client = self._client(self.a["usuario"])
        resp = client.post(
            NOTAS_CREDITO_URL,
            {
                "factura": factura.pk, "cliente": self.a["cliente"].pk,
                "estatus": NotaCredito.Estatus.EMITIDA.value, "subtotal": "500.00", "total": "500.00",
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.data)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("0.00"))
        self.assertEqual(cxc.estatus, CuentaPorCobrar.EstatusCxC.PAGADA)

        client.post(f"{NOTAS_CREDITO_URL}{resp.data['id']}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")

        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("500.00"))
        self.assertEqual(cxc.estatus, CuentaPorCobrar.EstatusCxC.PENDIENTE)

    def test_cancelar_nota_en_borrador_no_acredita_nada(self):
        factura, cxc = self._factura_con_cxc("1000.00")
        nota = NotaCredito.objects.create(
            factura=factura, cliente=self.a["cliente"], subtotal=Decimal("300.00"), total=Decimal("300.00"),
            estatus=NotaCredito.Estatus.BORRADOR.value,
        )
        client = self._client(self.a["usuario"])

        resp = client.post(f"{NOTAS_CREDITO_URL}{nota.pk}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        nota.refresh_from_db()
        self.assertEqual(nota.estatus, NotaCredito.Estatus.CANCELADA.value)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("1000.00"))
        self.assertEqual(cxc.estatus, CuentaPorCobrar.EstatusCxC.PENDIENTE)

    def test_cancelar_dos_veces_no_revierte_dos_veces(self):
        factura, cxc = self._factura_con_cxc("1000.00")
        client = self._client(self.a["usuario"])
        resp = client.post(
            NOTAS_CREDITO_URL,
            {
                "factura": factura.pk, "cliente": self.a["cliente"].pk,
                "estatus": NotaCredito.Estatus.EMITIDA.value, "subtotal": "400.00", "total": "400.00",
            },
            format="json",
        )
        nota_id = resp.data["id"]
        client.post(f"{NOTAS_CREDITO_URL}{nota_id}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")

        resp = client.post(f"{NOTAS_CREDITO_URL}{nota_id}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")

        # Repetir la cancelación da 400 y no reescribe el rastro (#1356).
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("ya está cancelado", str(resp.data["estatus"]))
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("1000.00"))

    def test_cancelar_nota_de_otra_empresa_sigue_fuera_de_alcance(self):
        empresa_b = self.b["empresa"]
        factura = Factura.objects.create(
            empresa=empresa_b, sucursal=self.b["sucursal"],
            cliente=self.b["cliente"], moneda=self.moneda, total=Decimal("100.00"),
        )
        cxc = CuentaPorCobrar.objects.create(
            empresa=empresa_b, cliente=self.b["cliente"], factura=factura,
            total=Decimal("100.00"), saldo=Decimal("100.00"),
        )
        nota = NotaCredito.objects.create(
            factura=factura, cliente=self.b["cliente"], subtotal=Decimal("100.00"), total=Decimal("100.00"),
            estatus=NotaCredito.Estatus.EMITIDA.value,
        )
        client = self._client(self.a["usuario"])

        resp = client.post(f"{NOTAS_CREDITO_URL}{nota.pk}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")

        self.assertEqual(resp.status_code, 404)
        nota.refresh_from_db()
        cxc.refresh_from_db()
        self.assertEqual(nota.estatus, NotaCredito.Estatus.EMITIDA.value)
        self.assertEqual(cxc.saldo, Decimal("100.00"))


class Defecto9NotaCreditoFechaEmisionYCxCFaltante(FinanzasBase):
    """``fecha_emision`` deja de moverse y emitir sin CxC deja de pasar en silencio.

    ``fecha_emision`` era ``auto_now``: cancelar la nota la reescribía al día
    de hoy. Y ``aplicar_nota_credito`` hacía ``return`` cuando la factura no
    tenía CxC, así que la emisión respondía 201 sin acreditar nada.
    """

    def _factura(self, total="1000.00"):
        return Factura.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"],
            cliente=self.a["cliente"], moneda=self.moneda, total=Decimal(total),
        )

    def _factura_con_cxc(self, total="1000.00"):
        factura = self._factura(total)
        cxc = CuentaPorCobrar.objects.create(
            empresa=self.a["empresa"], cliente=self.a["cliente"], factura=factura,
            total=Decimal(total), saldo=Decimal(total),
        )
        return factura, cxc

    def test_1537_nota_sin_desglose_o_que_no_cuadra_da_400(self):
        factura, cxc = self._factura_con_cxc("1000.00")
        client = self._client(self.a["usuario"])
        for extra in ({}, {"subtotal": "100.00", "impuestos": "10.00"}):
            with self.subTest(extra=extra):
                resp = client.post(NOTAS_CREDITO_URL, {
                    "factura": factura.pk, "cliente": self.a["cliente"].pk,
                    "estatus": NotaCredito.Estatus.EMITIDA.value, "total": "116.00", **extra,
                }, format="json")
                self.assertEqual(resp.status_code, 400, resp.data)
                # Regla entre los tres importes: ``non_field_errors``, no ``total`` (#1618).
                self.assertEqual(list(resp.data), ["non_field_errors"], resp.data)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("1000.00"))
        # Un Borrador viejo sin desglose tampoco se puede emitir.
        nota = NotaCredito.objects.create(factura=factura, cliente=self.a["cliente"], total=Decimal("50.00"))
        resp = client.patch(f"{NOTAS_CREDITO_URL}{nota.pk}/", {"estatus": "Emitida"}, format="json")
        self.assertEqual(resp.status_code, 400, resp.data)
        resp = client.post(NOTAS_CREDITO_URL, {
            "factura": factura.pk, "cliente": self.a["cliente"].pk, "estatus": NotaCredito.Estatus.EMITIDA.value,
            "subtotal": "100.00", "impuestos": "16.00", "total": "116.00",
        }, format="json")
        self.assertEqual(resp.status_code, 201, resp.data)

    def _emitir(self, client, factura, total):
        return client.post(
            NOTAS_CREDITO_URL,
            {
                "factura": factura.pk, "cliente": self.a["cliente"].pk,
                "estatus": NotaCredito.Estatus.EMITIDA.value, "subtotal": total, "total": total,
            },
            format="json",
        )

    def test_fecha_emision_se_estampa_al_emitir(self):
        factura, _ = self._factura_con_cxc()
        resp = self._emitir(self._client(self.a["usuario"]), factura, "100.00")

        self.assertEqual(resp.status_code, 201, resp.data)
        nota = NotaCredito.objects.get(pk=resp.data["id"])
        self.assertEqual(nota.fecha_emision, timezone.localdate())

    def test_cancelar_no_mueve_la_fecha_de_emision(self):
        factura, _ = self._factura_con_cxc()
        client = self._client(self.a["usuario"])
        resp = self._emitir(client, factura, "100.00")
        nota = NotaCredito.objects.get(pk=resp.data["id"])
        # La nota se emitió hace un mes; ``auto_now`` reescribía este valor en
        # cada save(), incluido el de cancelar.
        ayer = timezone.localdate() - timedelta(days=30)
        NotaCredito.objects.filter(pk=nota.pk).update(fecha_emision=ayer)

        resp = client.post(f"{NOTAS_CREDITO_URL}{nota.pk}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        nota.refresh_from_db()
        self.assertEqual(nota.estatus, NotaCredito.Estatus.CANCELADA.value)
        self.assertEqual(nota.fecha_emision, ayer)

    def test_editar_una_nota_no_mueve_la_fecha_de_emision(self):
        factura = self._factura()
        nota = NotaCredito.objects.create(
            factura=factura, cliente=self.a["cliente"], subtotal=Decimal("50.00"), total=Decimal("50.00"),
            estatus=NotaCredito.Estatus.BORRADOR.value, motivo="antes",
        )
        ayer = timezone.localdate() - timedelta(days=30)
        NotaCredito.objects.filter(pk=nota.pk).update(fecha_emision=ayer)

        resp = self._client(self.a["usuario"]).patch(
            f"{NOTAS_CREDITO_URL}{nota.pk}/", {"motivo": "despues"}, format="json",
        )

        self.assertEqual(resp.status_code, 200, resp.data)
        nota.refresh_from_db()
        self.assertEqual(nota.motivo, "despues")
        self.assertEqual(nota.fecha_emision, ayer)

    def test_emitir_sin_cxc_es_rechazado(self):
        factura = self._factura()

        resp = self._emitir(self._client(self.a["usuario"]), factura, "100.00")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("factura", resp.data)
        self.assertIsInstance(resp.data["factura"], list)
        self.assertEqual(NotaCredito.objects.count(), 0)

    def test_patch_a_emitida_sin_cxc_es_rechazado(self):
        factura = self._factura()
        nota = NotaCredito.objects.create(
            factura=factura, cliente=self.a["cliente"], subtotal=Decimal("100.00"), total=Decimal("100.00"),
            estatus=NotaCredito.Estatus.BORRADOR.value,
        )

        resp = self._client(self.a["usuario"]).patch(
            f"{NOTAS_CREDITO_URL}{nota.pk}/",
            {"estatus": NotaCredito.Estatus.EMITIDA.value},
            format="json",
        )

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["factura"], list)
        nota.refresh_from_db()
        self.assertEqual(nota.estatus, NotaCredito.Estatus.BORRADOR.value)

    def test_emitir_con_cxc_sigue_aplicando(self):
        factura, cxc = self._factura_con_cxc("1000.00")

        resp = self._emitir(self._client(self.a["usuario"]), factura, "400.00")

        self.assertEqual(resp.status_code, 201, resp.data)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("600.00"))
        self.assertEqual(cxc.estatus, CuentaPorCobrar.EstatusCxC.PARCIAL)

    def test_emitir_por_encima_del_saldo_sigue_rechazado(self):
        factura, cxc = self._factura_con_cxc("100.00")

        resp = self._emitir(self._client(self.a["usuario"]), factura, "999.00")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["total"], list)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("100.00"))


class NotaCreditoTimbraAntesDeGuardar(Defecto9NotaCreditoFechaEmisionYCxCFaltante):
    """Emitir una nota (create o PATCH) la aplica y luego timbra. Sin datos para el CFDI no se
    guarda nada; un rechazo de Facturama cancela la nota (POST) o la regresa a Borrador (PATCH)."""

    SVC = "finanzas.services.factura_timbrado_service"

    def _post(self, estatus="Emitida"):
        factura, cxc = self._factura_con_cxc()
        client = self._client(self.a["usuario"])
        resp = client.post(
            NOTAS_CREDITO_URL,
            {"factura": factura.pk, "cliente": self.a["cliente"].pk, "estatus": estatus, "subtotal": "100.00", "total": "100.00"},
            format="json",
        )
        return client, cxc, resp

    def _timbra(self, **kw):
        return patch(f"{self.SVC}.FacturamaService", **{"return_value.create_cfdi_emision": MagicMock(**kw)})

    def _con_facturama(self):
        return override_settings(FACTURAMA_EMPRESA_CODIGO=self.a["empresa"].codigo)

    def test_rechazo_de_facturama_revierte_nota_y_cxc(self):
        err = FacturamaAPIException("rechazo", status_code=400, details={"Message": "RFC inválido"})
        with self._con_facturama(), patch(f"{self.SVC}.construir_payload_nota_credito", return_value={}), \
                self._timbra(side_effect=err):
            _, cxc, resp = self._post()
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(NotaCredito.objects.get().estatus, "Cancelada")
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("1000.00"))

    def test_timeout_deja_reserva_y_no_revierte(self):
        err = FacturamaAPIException("timeout", status_code=None, details={})
        with self._con_facturama(), patch(f"{self.SVC}.construir_payload_nota_credito", return_value={}), \
                self._timbra(side_effect=err):
            _, cxc, resp = self._post()
        self.assertEqual(resp.status_code, 400, resp.data)
        nota = NotaCredito.objects.get()
        self.assertEqual((nota.estatus, nota.cfdi_pendiente), ("Emitida", True))
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("900.00"))

    def test_cancelar_nota_timbrada_sin_cancelar_su_cfdi_o_pendiente_no_la_toca(self):
        """Auditoría 14 dic 2026: ``cancelar/`` cancela primero el CFDI de egreso ante el SAT. Si no
        puede (la empresa no timbra con Facturama aquí) o el timbre está sin confirmar, 400 y la
        nota sigue Emitida con la CxC sin tocar: nunca se cancela solo en el ERP."""
        factura, cxc = self._factura_con_cxc()
        CuentaPorCobrar.objects.filter(pk=cxc.pk).update(saldo=Decimal("900.00"))
        timbrada = NotaCredito.objects.create(
            factura=factura, cliente=self.a["cliente"],
            estatus="Emitida", subtotal=Decimal("100.00"), total=Decimal("100.00"), cfdi_uuid="U-9",
        )
        pendiente = NotaCredito.objects.create(
            factura=factura, cliente=self.a["cliente"],
            estatus="Emitida", subtotal=Decimal("100.00"), total=Decimal("100.00"), cfdi_pendiente=True,
        )
        client = self._client(self.a["usuario"])
        for nota, clave in ((timbrada, "cfdi"), (pendiente, "cfdi")):
            r = client.post(
                f"{NOTAS_CREDITO_URL}{nota.pk}/cancelar/", {"motivo": MOTIVO_PRUEBA, "motivo_sat": "02"}, format="json",
            )
            self.assertEqual(r.status_code, 400, r.data)
            self.assertIn(clave, r.data)
            nota.refresh_from_db()
            self.assertEqual((nota.estatus, nota.cfdi_cancelado), ("Emitida", False))
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("900.00"))

    def test_emitida_no_edita_importes_ni_factura_cancelada_no_emite(self):
        client, _, resp = self._post()
        r = client.patch(f"{NOTAS_CREDITO_URL}{resp.data['id']}/", {"subtotal": "10.00", "total": "10.00"}, format="json")
        self.assertEqual(r.status_code, 400, r.data)
        r = client.patch(f"{NOTAS_CREDITO_URL}{resp.data['id']}/", {"observaciones": "ok"}, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        factura, _ = self._factura_con_cxc()
        Factura.objects.filter(pk=factura.pk).update(estatus="Cancelada")
        r = client.post(
            NOTAS_CREDITO_URL,
            {"factura": factura.pk, "cliente": self.a["cliente"].pk, "estatus": "Emitida", "subtotal": "10.00", "total": "10.00"},
            format="json",
        )
        self.assertEqual(r.status_code, 400, r.data)

    def test_timbre_exitoso_guarda_uuid_y_aplica(self):
        ok = {"Id": "fid", "Complement": {"TaxStamp": {"Uuid": "U-1", "Date": "2026-01-01T10:00:00"}}}
        with self._con_facturama(), patch(f"{self.SVC}.construir_payload_nota_credito", return_value={}), \
                self._timbra(return_value=ok):
            _, cxc, resp = self._post()
        self.assertEqual(resp.status_code, 201, resp.data)
        nota = NotaCredito.objects.get()
        self.assertEqual((nota.cfdi_uuid, nota.facturama_id), ("U-1", "fid"))
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("900.00"))

    def test_borrador_no_llama_a_facturama(self):
        with self._con_facturama(), self._timbra() as mock:
            _, _, resp = self._post("Borrador")
        self.assertEqual(resp.status_code, 201, resp.data)
        mock.assert_not_called()

    def test_patch_a_emitida_con_rechazo_revierte(self):
        _, _, resp = self._post("Borrador")
        client = self._client(self.a["usuario"])
        err = FacturamaAPIException("rechazo", status_code=400, details={"Message": "x"})
        with self._con_facturama(), patch(f"{self.SVC}.construir_payload_nota_credito", return_value={}), \
                self._timbra(side_effect=err):
            r = client.patch(f"{NOTAS_CREDITO_URL}{resp.data['id']}/", {"estatus": "Emitida"}, format="json")
        self.assertEqual(r.status_code, 400, r.data)
        nota = NotaCredito.objects.get()
        self.assertEqual(nota.estatus, "Borrador")
        # El cuerpo tal como llega al frontend: el motivo en ``cfdi`` e ``id`` entero (#724).
        self.assertEqual(r.json(), {
            "cfdi": ["Facturama rechazó el CFDI: x"],
            "nota_credito": {"id": nota.pk, "estatus": "Borrador"},
        })
        from finanzas.services.nota_credito_poliza_service import ORIGEN
        self.assertFalse(Poliza.objects.filter(origen_tipo=ORIGEN, origen_id=nota.pk).exists())

    def test_rechazo_dice_que_nota_quedo(self):
        err = FacturamaAPIException("rechazo", status_code=400, details={"Message": "x"})
        with self._con_facturama(), patch(f"{self.SVC}.construir_payload_nota_credito", return_value={}),                 self._timbra(side_effect=err):
            _, _, resp = self._post()
        nota = NotaCredito.objects.get()
        self.assertEqual(resp.data["nota_credito"]["id"], nota.pk)
        self.assertEqual(resp.data["nota_credito"]["estatus"], "Cancelada")

    def test_sin_datos_para_el_cfdi_no_guarda_nada(self):
        from finanzas.exceptions import ErrorDeNegocio
        falta = ErrorDeNegocio({"cfdi": "La factura no está timbrada."})
        with self._con_facturama(), patch(f"{self.SVC}.construir_payload_nota_credito", side_effect=falta),                 self._timbra() as mock:
            _, cxc, resp = self._post()
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertFalse(NotaCredito.objects.exists())
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("1000.00"))
        mock.assert_not_called()

    def test_emitir_sin_permiso_de_timbrar_es_403(self):
        from seguridad.models import UsuarioPermiso
        UsuarioPermiso.objects.filter(usuario=self.a["usuario"], permiso__clave="E-FIN-FACTURAS").delete()
        with self._con_facturama(), self._timbra() as mock:
            _, _, resp = self._post()
        self.assertEqual(resp.status_code, 403, resp.data)
        self.assertFalse(NotaCredito.objects.exists())
        mock.assert_not_called()

    def test_sin_permiso_no_crea_ni_cancela(self):
        """#752: toda escritura de notas exige E-FIN-FACTURAS, timbre o no."""
        from seguridad.models import UsuarioPermiso
        UsuarioPermiso.objects.filter(usuario=self.a["usuario"], permiso__clave="E-FIN-FACTURAS").delete()
        _, _, resp = self._post(estatus="Borrador")
        self.assertEqual(resp.status_code, 403, resp.data)
        self.assertFalse(NotaCredito.objects.exists())

    def test_factura_dada_de_baja_no_acepta_nota(self):
        """#736: una factura con activo=false no recibe crédito."""
        factura, cxc = self._factura_con_cxc()
        Factura.objects.filter(pk=factura.pk).update(activo=False)
        resp = self._client(self.a["usuario"]).post(
            NOTAS_CREDITO_URL,
            {"factura": factura.pk, "cliente": self.a["cliente"].pk, "estatus": "Emitida", "subtotal": "100.00", "total": "100.00"},
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("factura", resp.data)
        self.assertFalse(NotaCredito.objects.exists())

    def test_poliza_que_no_se_puede_generar_no_timbra_ni_guarda(self):
        """#749: el fallo contable se detecta antes del timbre, sin guardar nada."""
        from finanzas.exceptions import ErrorDeNegocio
        falta = ErrorDeNegocio({"configuracion_contable": "Faltan cuentas configuradas."})
        with self._con_facturama(), patch(f"{self.SVC}.construir_payload_nota_credito", return_value={}),                 patch("finanzas.api.views.NotaCreditoPolizaService.validar", side_effect=falta),                 self._timbra() as mock:
            _, cxc, resp = self._post()
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("configuracion_contable", resp.data)
        self.assertFalse(NotaCredito.objects.exists())
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("1000.00"))
        mock.assert_not_called()

    def test_segundo_preparar_que_falla_responde_con_la_nota(self):
        """#751: si otra petición cambió la nota antes del timbre, el 400 trae
        ``nota_credito`` y la nota sin CFDI se revierte como en un rechazo."""
        from finanzas.exceptions import ErrorDeNegocio
        cambio = ErrorDeNegocio({"factura": "La factura está cancelada o su cancelación está en proceso."})
        with self._con_facturama(), patch(f"{self.SVC}.construir_payload_nota_credito", return_value={}),                 patch(f"{self.SVC}.FacturaTimbradoService._timbrar_nota", side_effect=cambio),                 self._timbra():
            _, cxc, resp = self._post()
        self.assertEqual(resp.status_code, 400, resp.data)
        nota = NotaCredito.objects.get()
        self.assertEqual(resp.data["nota_credito"], {"id": nota.pk, "estatus": "Cancelada"})
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("1000.00"))


class Defecto10NotaCreditoDobleAplicacionConcurrente(FinanzasBase):
    """Emitir/cancelar la misma nota dos veces a la vez ya no duplica el crédito.

    ``perform_update`` leía el estatus previo (``anterior``) del objeto cargado
    fuera de cualquier lock, y ``cancelar_nota_credito`` evaluaba su guard de
    doble cancelación igual. Dos peticiones simultáneas (dos pestañas, un
    reintento, la API directa) leían ambas el estado viejo, concluían las dos
    que eran la primera y aplicaban/revertían el importe dos veces sobre la CxC.

    Ahora la fila de la nota se bloquea (``select_for_update``) *antes* de leer
    el estatus que decide, en el mismo orden nota -> CxC que ya usaba el
    servicio, así que la segunda petición espera y ve el estado ya cambiado.

    Limitación de estos tests: SQLite ignora ``select_for_update()``, así que no
    se puede reproducir la carrera con hilos reales. Se simula de forma
    determinista lo único que el lock arregla —la lectura obsoleta— haciendo que
    la segunda petición entre con la instancia que cargó *antes* de que la
    primera confirmara. Con el código anterior estos tests fallan (el saldo se
    mueve dos veces); con el lock la relectura ve el estado real.
    """

    def _factura_con_cxc(self, total="1000.00"):
        empresa = self.a["empresa"]
        factura = Factura.objects.create(
            empresa=empresa, sucursal=self.a["sucursal"],
            cliente=self.a["cliente"], moneda=self.moneda, total=Decimal(total),
        )
        cxc = CuentaPorCobrar.objects.create(
            empresa=empresa, cliente=self.a["cliente"], factura=factura,
            total=Decimal(total), saldo=Decimal(total),
        )
        return factura, cxc

    def _nota_borrador(self, factura, total="250.00"):
        return NotaCredito.objects.create(
            factura=factura, cliente=self.a["cliente"], subtotal=Decimal(total), total=Decimal(total),
            estatus=NotaCredito.Estatus.BORRADOR.value,
        )

    def _emitir(self, client, nota):
        return client.patch(
            f"{NOTAS_CREDITO_URL}{nota.pk}/",
            {"estatus": NotaCredito.Estatus.EMITIDA.value},
            format="json",
        )

    def test_emitir_dos_veces_seguidas_no_aplica_el_credito_dos_veces(self):
        factura, cxc = self._factura_con_cxc("1000.00")
        nota = self._nota_borrador(factura, "250.00")
        client = self._client(self.a["usuario"])

        resp = self._emitir(client, nota)
        self.assertEqual(resp.status_code, 200, resp.data)
        cxc.refresh_from_db()
        saldo_tras_la_primera = cxc.saldo
        self.assertEqual(saldo_tras_la_primera, Decimal("750.00"))

        resp = self._emitir(client, nota)

        self.assertEqual(resp.status_code, 200, resp.data)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, saldo_tras_la_primera)

    def test_emision_concurrente_simulada_no_aplica_el_credito_dos_veces(self):
        factura, cxc = self._factura_con_cxc("1000.00")
        nota = self._nota_borrador(factura, "250.00")
        client = self._client(self.a["usuario"])
        # Instancia tal como la cargó la petición B antes de que A confirmara:
        # para ella la nota sigue en Borrador.
        obsoleta = NotaCredito.objects.get(pk=nota.pk)
        self.assertEqual(obsoleta.estatus, NotaCredito.Estatus.BORRADOR.value)

        self.assertEqual(self._emitir(client, nota).status_code, 200)
        cxc.refresh_from_db()
        saldo_tras_la_primera = cxc.saldo
        self.assertEqual(saldo_tras_la_primera, Decimal("750.00"))

        with patch.object(NotaCreditoViewSet, "get_object", return_value=obsoleta):
            resp = self._emitir(client, nota)

        self.assertEqual(resp.status_code, 200, resp.data)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, saldo_tras_la_primera)
        self.assertEqual(cxc.estatus, CuentaPorCobrar.EstatusCxC.PARCIAL)
        nota.refresh_from_db()
        self.assertEqual(nota.estatus, NotaCredito.Estatus.EMITIDA.value)

    def test_cancelacion_concurrente_simulada_no_revierte_dos_veces(self):
        factura, cxc = self._factura_con_cxc("1000.00")
        nota = self._nota_borrador(factura, "250.00")
        client = self._client(self.a["usuario"])
        self.assertEqual(self._emitir(client, nota).status_code, 200)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("750.00"))
        # Instancia de la petición B: cargada cuando la nota aún estaba Emitida.
        obsoleta = NotaCredito.objects.get(pk=nota.pk)
        self.assertEqual(obsoleta.estatus, NotaCredito.Estatus.EMITIDA.value)

        resp = client.post(f"{NOTAS_CREDITO_URL}{nota.pk}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        cxc.refresh_from_db()
        saldo_tras_la_primera = cxc.saldo
        self.assertEqual(saldo_tras_la_primera, Decimal("1000.00"))

        with patch.object(NotaCreditoViewSet, "get_object", return_value=obsoleta):
            resp = client.post(
                f"{NOTAS_CREDITO_URL}{nota.pk}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json",
            )

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.data["estatus"], NotaCredito.Estatus.CANCELADA.value)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, saldo_tras_la_primera)
        self.assertEqual(cxc.estatus, CuentaPorCobrar.EstatusCxC.PENDIENTE)

    def test_emision_y_cancelacion_normales_no_cambian(self):
        factura, cxc = self._factura_con_cxc("1000.00")
        nota = self._nota_borrador(factura, "250.00")
        ayer = timezone.localdate() - timedelta(days=30)
        NotaCredito.objects.filter(pk=nota.pk).update(fecha_emision=ayer)
        client = self._client(self.a["usuario"])

        resp = self._emitir(client, nota)
        self.assertEqual(resp.status_code, 200, resp.data)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("750.00"))
        self.assertEqual(cxc.estatus, CuentaPorCobrar.EstatusCxC.PARCIAL)

        resp = client.post(f"{NOTAS_CREDITO_URL}{nota.pk}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("1000.00"))
        nota.refresh_from_db()
        self.assertEqual(nota.estatus, NotaCredito.Estatus.CANCELADA.value)
        self.assertEqual(nota.fecha_emision, ayer)

    def test_el_lock_no_afecta_al_rechazo_por_total_mayor_al_saldo(self):
        factura, cxc = self._factura_con_cxc("100.00")
        nota = self._nota_borrador(factura, "300.00")

        resp = self._emitir(self._client(self.a["usuario"]), nota)

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("total", resp.data)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("100.00"))
        nota.refresh_from_db()
        self.assertEqual(nota.estatus, NotaCredito.Estatus.BORRADOR.value)

    def test_emitir_una_nota_borrada_a_la_vez_responde_404_y_no_la_resucita(self):
        # Si la fila desaparece entre get_object() y el lock, continuar con la
        # instancia obsoleta hacía que save() la reinsertara con el mismo pk
        # (UPDATE de 0 filas -> INSERT) y aplicara el crédito igualmente.
        factura, cxc = self._factura_con_cxc("1000.00")
        nota = self._nota_borrador(factura, "250.00")
        obsoleta = NotaCredito.objects.get(pk=nota.pk)
        NotaCredito.objects.filter(pk=nota.pk).delete()

        with patch.object(NotaCreditoViewSet, "get_object", return_value=obsoleta):
            resp = self._emitir(self._client(self.a["usuario"]), nota)

        self.assertEqual(resp.status_code, 404, resp.data)
        self.assertEqual(NotaCredito.objects.count(), 0)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("1000.00"))

    def test_cancelar_una_nota_borrada_a_la_vez_responde_404(self):
        # El servicio salía en silencio y la vista respondía 200 serializando el
        # objeto en memoria: el cliente veía éxito sin cancelación ni devolución.
        factura, cxc = self._factura_con_cxc("1000.00")
        nota = self._nota_borrador(factura, "250.00")
        client = self._client(self.a["usuario"])
        self.assertEqual(self._emitir(client, nota).status_code, 200)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("750.00"))
        obsoleta = NotaCredito.objects.get(pk=nota.pk)
        NotaCredito.objects.filter(pk=nota.pk).delete()

        with patch.object(NotaCreditoViewSet, "get_object", return_value=obsoleta):
            resp = client.post(
                f"{NOTAS_CREDITO_URL}{nota.pk}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json",
            )

        self.assertEqual(resp.status_code, 404, resp.data)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("750.00"))

    def test_editar_una_nota_de_otra_empresa_sigue_fuera_de_alcance(self):
        factura = Factura.objects.create(
            empresa=self.b["empresa"], sucursal=self.b["sucursal"],
            cliente=self.b["cliente"], moneda=self.moneda, total=Decimal("100.00"),
        )
        cxc = CuentaPorCobrar.objects.create(
            empresa=self.b["empresa"], cliente=self.b["cliente"], factura=factura,
            total=Decimal("100.00"), saldo=Decimal("100.00"),
        )
        nota = NotaCredito.objects.create(
            factura=factura, cliente=self.b["cliente"], subtotal=Decimal("50.00"), total=Decimal("50.00"),
            estatus=NotaCredito.Estatus.BORRADOR.value,
        )

        resp = self._emitir(self._client(self.a["usuario"]), nota)

        self.assertEqual(resp.status_code, 404)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("100.00"))
        nota.refresh_from_db()
        self.assertEqual(nota.estatus, NotaCredito.Estatus.BORRADOR.value)


class Defecto11NotaCreditoTransicionesDeEstatus(FinanzasBase):
    """El ``estatus`` deja de ser un campo que el cliente pueda mover a mano.

    ``estatus`` es escribible (``fields = "__all__"``) y ``perform_update`` sólo
    bloqueaba editar una nota ya Cancelada, así que dos rutas SECUENCIALES —que
    el lock de concurrencia no cubre— corrompían el saldo de la CxC:

    * ``Emitida -> Borrador`` no revertía nada, y la siguiente emisión volvía a
      descontar el total: la misma doble aplicación, sin concurrencia.
    * ``PATCH estatus="Cancelada"`` cancelaba saltándose
      ``cancelar_nota_credito``, así que el importe nunca regresaba a la CxC, y
      encima dejaba la nota inservible (ya no se puede editar por cancelada y la
      acción ``cancelar`` sale por su guard de doble cancelación).

    Y ``perform_destroy`` leía el estatus fuera de todo bloqueo y sin
    transacción: un borrado concurrente con una emisión borraba el documento y
    dejaba la CxC rebajada sin nada que lo respalde.

    Ninguna de las dos transiciones malas es alcanzable desde la UI (sólo manda
    ``PATCH {estatus: "Emitida"}`` sobre borradores), así que estos 400 son un
    blindaje del API, no un cambio visible en el flujo del usuario.
    """

    def _factura_con_cxc(self, total="1000.00"):
        empresa = self.a["empresa"]
        factura = Factura.objects.create(
            empresa=empresa, sucursal=self.a["sucursal"],
            cliente=self.a["cliente"], moneda=self.moneda, total=Decimal(total),
        )
        cxc = CuentaPorCobrar.objects.create(
            empresa=empresa, cliente=self.a["cliente"], factura=factura,
            total=Decimal(total), saldo=Decimal(total),
        )
        return factura, cxc

    def _nota_borrador(self, factura, total="250.00"):
        return NotaCredito.objects.create(
            factura=factura, cliente=self.a["cliente"], subtotal=Decimal(total), total=Decimal(total),
            estatus=NotaCredito.Estatus.BORRADOR.value, motivo="antes",
        )

    def _patch_estatus(self, client, nota, estatus):
        return client.patch(
            f"{NOTAS_CREDITO_URL}{nota.pk}/", {"estatus": estatus}, format="json",
        )

    def test_bajar_una_nota_emitida_a_borrador_es_rechazado(self):
        factura, cxc = self._factura_con_cxc("1000.00")
        nota = self._nota_borrador(factura, "250.00")
        client = self._client(self.a["usuario"])
        self._patch_estatus(client, nota, NotaCredito.Estatus.EMITIDA.value)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("750.00"))

        resp = self._patch_estatus(client, nota, NotaCredito.Estatus.BORRADOR.value)

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["estatus"], list)
        self.assertIn("Cancélala", str(resp.data["estatus"][0]))
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("750.00"))
        nota.refresh_from_db()
        self.assertEqual(nota.estatus, NotaCredito.Estatus.EMITIDA.value)

    def test_el_rodeo_emitida_borrador_emitida_ya_no_aplica_dos_veces(self):
        # El bug completo: el paso intermedio a Borrador era el que dejaba a la
        # nota "sin emitir" para el backend sin haber devuelto nada a la CxC.
        factura, cxc = self._factura_con_cxc("1000.00")
        nota = self._nota_borrador(factura, "250.00")
        client = self._client(self.a["usuario"])
        self._patch_estatus(client, nota, NotaCredito.Estatus.EMITIDA.value)
        cxc.refresh_from_db()
        saldo_tras_emitir = cxc.saldo
        self.assertEqual(saldo_tras_emitir, Decimal("750.00"))

        self._patch_estatus(client, nota, NotaCredito.Estatus.BORRADOR.value)
        self._patch_estatus(client, nota, NotaCredito.Estatus.EMITIDA.value)

        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, saldo_tras_emitir)

    def test_cancelar_una_emitida_por_patch_de_estatus_es_rechazado(self):
        factura, cxc = self._factura_con_cxc("1000.00")
        nota = self._nota_borrador(factura, "250.00")
        client = self._client(self.a["usuario"])
        self._patch_estatus(client, nota, NotaCredito.Estatus.EMITIDA.value)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("750.00"))

        resp = self._patch_estatus(client, nota, NotaCredito.Estatus.CANCELADA.value)

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["estatus"], list)
        self.assertIn("cancelar", str(resp.data["estatus"][0]))
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("750.00"))
        nota.refresh_from_db()
        self.assertEqual(nota.estatus, NotaCredito.Estatus.EMITIDA.value)

        # La puerta buena sigue abierta y sí devuelve el importe.
        resp = client.post(f"{NOTAS_CREDITO_URL}{nota.pk}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("1000.00"))
        self.assertEqual(cxc.estatus, CuentaPorCobrar.EstatusCxC.PENDIENTE)

    def test_cancelar_un_borrador_por_patch_de_estatus_tambien_es_rechazado(self):
        # Aquí no hay saldo que arruinar (un borrador nunca tocó la CxC), pero
        # la cancelación tiene una sola puerta: el cliente no puede saber si la
        # nota sigue en Borrador, y ese es justo el estado que se lee obsoleto.
        factura, cxc = self._factura_con_cxc("1000.00")
        nota = self._nota_borrador(factura, "250.00")
        client = self._client(self.a["usuario"])

        resp = self._patch_estatus(client, nota, NotaCredito.Estatus.CANCELADA.value)

        self.assertEqual(resp.status_code, 400, resp.data)
        nota.refresh_from_db()
        self.assertEqual(nota.estatus, NotaCredito.Estatus.BORRADOR.value)

        resp = client.post(f"{NOTAS_CREDITO_URL}{nota.pk}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        nota.refresh_from_db()
        self.assertEqual(nota.estatus, NotaCredito.Estatus.CANCELADA.value)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("1000.00"))

    def test_reemitir_una_nota_ya_emitida_sigue_siendo_un_200_idempotente(self):
        # La UI ofrece "Emitir" según el estatus del renglón cacheado: con la
        # lista desactualizada manda Emitida sobre una Emitida. No es una
        # transición (el estatus no cambia) y debe seguir respondiendo 200.
        factura, cxc = self._factura_con_cxc("1000.00")
        nota = self._nota_borrador(factura, "250.00")
        client = self._client(self.a["usuario"])
        self._patch_estatus(client, nota, NotaCredito.Estatus.EMITIDA.value)
        cxc.refresh_from_db()
        saldo_tras_emitir = cxc.saldo

        resp = self._patch_estatus(client, nota, NotaCredito.Estatus.EMITIDA.value)

        self.assertEqual(resp.status_code, 200, resp.data)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, saldo_tras_emitir)

    def test_el_ciclo_de_vida_legitimo_completo_sigue_funcionando(self):
        factura, cxc = self._factura_con_cxc("1000.00")
        client = self._client(self.a["usuario"])

        resp = client.post(
            NOTAS_CREDITO_URL,
            {
                "factura": factura.pk, "cliente": self.a["cliente"].pk,
                "estatus": NotaCredito.Estatus.BORRADOR.value, "subtotal": "250.00", "total": "250.00",
                "motivo": "antes",
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.data)
        nota = NotaCredito.objects.get(pk=resp.data["id"])
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("1000.00"))

        # Editar la cabecera de un borrador, sin tocar el estatus, sigue siendo
        # una edición legítima.
        resp = client.patch(
            f"{NOTAS_CREDITO_URL}{nota.pk}/", {"motivo": "despues"}, format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        nota.refresh_from_db()
        self.assertEqual(nota.motivo, "despues")
        self.assertEqual(nota.estatus, NotaCredito.Estatus.BORRADOR.value)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("1000.00"))

        resp = self._patch_estatus(client, nota, NotaCredito.Estatus.EMITIDA.value)
        self.assertEqual(resp.status_code, 200, resp.data)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("750.00"))
        self.assertEqual(cxc.estatus, CuentaPorCobrar.EstatusCxC.PARCIAL)

        resp = client.post(f"{NOTAS_CREDITO_URL}{nota.pk}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("1000.00"))
        self.assertEqual(cxc.estatus, CuentaPorCobrar.EstatusCxC.PENDIENTE)
        nota.refresh_from_db()
        self.assertEqual(nota.estatus, NotaCredito.Estatus.CANCELADA.value)

    def test_eliminar_un_borrador_sigue_funcionando(self):
        factura, cxc = self._factura_con_cxc("1000.00")
        nota = self._nota_borrador(factura, "250.00")

        resp = self._client(self.a["usuario"]).delete(f"{NOTAS_CREDITO_URL}{nota.pk}/")

        self.assertEqual(resp.status_code, 204)
        self.assertEqual(NotaCredito.objects.count(), 0)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("1000.00"))

    def test_eliminar_una_nota_emitida_sigue_rechazado(self):
        factura, cxc = self._factura_con_cxc("1000.00")
        nota = self._nota_borrador(factura, "250.00")
        client = self._client(self.a["usuario"])
        self._patch_estatus(client, nota, NotaCredito.Estatus.EMITIDA.value)

        resp = client.delete(f"{NOTAS_CREDITO_URL}{nota.pk}/")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(NotaCredito.objects.filter(pk=nota.pk).count(), 1)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("750.00"))

    def test_borrado_concurrente_con_una_emision_no_descuadra_la_cxc(self):
        # B carga la nota en Borrador y decide borrarla; A la emite y confirma
        # antes. Sin lock ni relectura, B pasaba su guard con el estatus viejo y
        # borraba el documento: la CxC quedaba rebajada 250 sin nada detrás.
        factura, cxc = self._factura_con_cxc("1000.00")
        nota = self._nota_borrador(factura, "250.00")
        client = self._client(self.a["usuario"])
        obsoleta = NotaCredito.objects.get(pk=nota.pk)
        self.assertEqual(obsoleta.estatus, NotaCredito.Estatus.BORRADOR.value)

        self._patch_estatus(client, nota, NotaCredito.Estatus.EMITIDA.value)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("750.00"))

        with patch.object(NotaCreditoViewSet, "get_object", return_value=obsoleta):
            resp = client.delete(f"{NOTAS_CREDITO_URL}{nota.pk}/")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(NotaCredito.objects.filter(pk=nota.pk).count(), 1)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("750.00"))

    def test_eliminar_una_nota_borrada_a_la_vez_responde_404(self):
        factura, _ = self._factura_con_cxc("1000.00")
        nota = self._nota_borrador(factura, "250.00")
        obsoleta = NotaCredito.objects.get(pk=nota.pk)
        NotaCredito.objects.filter(pk=nota.pk).delete()

        with patch.object(NotaCreditoViewSet, "get_object", return_value=obsoleta):
            resp = self._client(self.a["usuario"]).delete(
                f"{NOTAS_CREDITO_URL}{nota.pk}/"
            )

        self.assertEqual(resp.status_code, 404)

    def test_eliminar_una_nota_de_otra_empresa_sigue_fuera_de_alcance(self):
        factura = Factura.objects.create(
            empresa=self.b["empresa"], sucursal=self.b["sucursal"],
            cliente=self.b["cliente"], moneda=self.moneda, total=Decimal("100.00"),
        )
        nota = NotaCredito.objects.create(
            factura=factura, cliente=self.b["cliente"], total=Decimal("50.00"),
            estatus=NotaCredito.Estatus.BORRADOR.value,
        )

        resp = self._client(self.a["usuario"]).delete(f"{NOTAS_CREDITO_URL}{nota.pk}/")

        self.assertEqual(resp.status_code, 404)
        self.assertEqual(NotaCredito.objects.filter(pk=nota.pk).count(), 1)


class AdminFinanzasSmokeTests(TestCase):
    """El registro en el admin (finanzas/admin.py) no lo cubre ningún otro
    test: ``manage.py check`` valida que ``autocomplete_fields`` apunte a un
    ModelAdmin registrado, pero no que el changelist realmente renderice (un
    campo mal escrito en ``list_display``/``search_fields`` sólo revienta en
    request). Recorre TODO lo que finanzas tenga registrado en el admin, así
    que un modelo nuevo queda cubierto sin tocar este test."""

    @classmethod
    def setUpTestData(cls):
        cls.superuser = Usuario.objects.create(
            username="admin_finanzas",
            email="admin_finanzas@test.mx",
            is_superuser=True,
            is_staff=True,
            is_active=True,
        )

    def test_changelist_de_cada_modelo_de_finanzas_renderiza(self):
        from django.contrib import admin as django_admin
        from django.urls import reverse

        self.client.force_login(self.superuser)
        modelos_finanzas = [
            model for model in django_admin.site._registry
            if model._meta.app_label == "finanzas"
        ]
        self.assertTrue(modelos_finanzas, "no hay ningún modelo de finanzas registrado en el admin")

        for model in modelos_finanzas:
            url = reverse(f"admin:finanzas_{model._meta.model_name}_changelist")
            with self.subTest(modelo=model._meta.model_name):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 200, f"{model._meta.model_name}: {resp.status_code}")

    def test_add_de_cada_modelo_de_finanzas_renderiza(self):
        """Cubre autocomplete_fields/inlines mal referenciados: el form de
        alta es donde Django los resuelve, el changelist no los toca."""
        from django.contrib import admin as django_admin
        from django.urls import reverse

        self.client.force_login(self.superuser)
        modelos_finanzas = [
            model for model in django_admin.site._registry
            if model._meta.app_label == "finanzas"
        ]

        for model in modelos_finanzas:
            url = reverse(f"admin:finanzas_{model._meta.model_name}_add")
            with self.subTest(modelo=model._meta.model_name):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 200, f"{model._meta.model_name}: {resp.status_code}")


class Defecto12BorradoSinLineasHuerfanas(FinanzasBase):
    """Borrar una póliza o una nota de crédito se lleva también sus líneas.

    ``PolizaDetalle.poliza`` era ``SET_NULL``: borrar la póliza dejaba sus
    renglones en ``poliza_detalle`` con cuenta, cargo y abono intactos pero sin
    padre -- y sin empresa, porque la línea no tiene columna propia --. Un
    reporte agrupado por cuenta los habría sumado. ``NotaCreditoDetalle`` ya
    era ``CASCADE``; sus pruebas blindan que siga así.
    """

    def _poliza_con_lineas(self, estatus, tenant=None):
        tenant = tenant or self.a
        cargo, abono, centro_costo = self._crear_cuentas_contables(tenant["empresa"])
        poliza = Poliza.objects.create(
            empresa=tenant["empresa"], sucursal=tenant["sucursal"],
            centro_costo=centro_costo, estatus=estatus,
        )
        PolizaDetalle.objects.create(
            poliza=poliza, cuenta_contable=cargo, centro_costo=centro_costo,
            cargo=Decimal("100.00"), orden=1,
        )
        PolizaDetalle.objects.create(
            poliza=poliza, cuenta_contable=abono, centro_costo=centro_costo,
            abono=Decimal("100.00"), orden=2,
        )
        return poliza

    def _nota_con_linea(self, estatus):
        factura = Factura.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"],
            cliente=self.a["cliente"], moneda=self.moneda, total=Decimal("116.00"),
        )
        factura_detalle = FacturaDetalle.objects.create(
            factura=factura, pedido_detalle=self.a["detalle"], producto=self.a["producto"],
            cantidad=1, precio_unitario=Decimal("100.00"), total=Decimal("116.00"),
        )
        nota = NotaCredito.objects.create(
            factura=factura, cliente=self.a["cliente"], total=Decimal("116.00"),
            estatus=estatus,
        )
        NotaCreditoDetalle.objects.create(
            nota_credito=nota, factura_detalle=factura_detalle,
            cantidad=1, total=Decimal("116.00"),
        )
        return nota

    def _asserta_sin_polizas_huerfanas(self):
        self.assertEqual(PolizaDetalle.objects.filter(poliza__isnull=True).count(), 0)

    # -- Póliza --------------------------------------------------------------

    def test_borrar_poliza_en_borrador_elimina_sus_lineas(self):
        poliza = self._poliza_con_lineas(Poliza.PolizaStatus.BORRADOR.value)
        self.assertEqual(PolizaDetalle.objects.count(), 2)

        resp = self._client(self.a["usuario"]).delete(f"{POLIZAS_URL}{poliza.pk}/")

        self.assertEqual(resp.status_code, 204)
        self.assertFalse(Poliza.objects.filter(pk=poliza.pk).exists())
        self.assertEqual(PolizaDetalle.objects.count(), 0)
        self._asserta_sin_polizas_huerfanas()

    def test_borrar_poliza_cancelada_se_rechaza_y_la_conserva(self):
        """#1562: solo se borra un Borrador; la Cancelada queda visible con sus datos."""
        from auditoria.models import AuditoriaEvento

        poliza = self._poliza_con_lineas(Poliza.PolizaStatus.CANCELADA.value)
        Poliza.objects.filter(pk=poliza.pk).update(motivo_cancelacion="Captura duplicada")
        client = self._client(self.a["usuario"])

        resp = client.delete(f"{POLIZAS_URL}{poliza.pk}/")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(
            resp.data, ["Solo se puede eliminar una póliza en Borrador; la cancelada se conserva con su motivo."])
        self.assertEqual(poliza.poliza_detalles.count(), 2)
        detalle = client.get(f"{POLIZAS_URL}{poliza.pk}/")
        self.assertEqual(detalle.status_code, 200, detalle.data)
        self.assertEqual(detalle.data["motivo_cancelacion"], "Captura duplicada")
        self.assertFalse(AuditoriaEvento.objects.filter(accion="BAJA", tabla="polizas").exists())

    def test_borrar_poliza_fuera_de_la_api_tambien_elimina_sus_lineas(self):
        # El admin y los borrados en cascada (empresa, sucursal, centro de costo,
        # usuario) no pasan por perform_destroy: la regla vive en el FK.
        poliza = self._poliza_con_lineas(Poliza.PolizaStatus.BORRADOR.value)

        Poliza.objects.filter(pk=poliza.pk).delete()

        self.assertEqual(PolizaDetalle.objects.count(), 0)
        self._asserta_sin_polizas_huerfanas()

    def test_borrar_poliza_contabilizada_sigue_rechazado(self):
        poliza = self._poliza_con_lineas(Poliza.PolizaStatus.CONTABILIZADA.value)

        resp = self._client(self.a["usuario"]).delete(f"{POLIZAS_URL}{poliza.pk}/")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertTrue(Poliza.objects.filter(pk=poliza.pk).exists())
        self.assertEqual(poliza.poliza_detalles.count(), 2)

    def test_borrar_poliza_de_otra_empresa_sigue_fuera_de_alcance(self):
        poliza = self._poliza_con_lineas(Poliza.PolizaStatus.BORRADOR.value, tenant=self.b)

        resp = self._client(self.a["usuario"]).delete(f"{POLIZAS_URL}{poliza.pk}/")

        self.assertEqual(resp.status_code, 404)
        self.assertEqual(poliza.poliza_detalles.count(), 2)

    def test_borrado_que_falla_a_mitad_no_deja_la_poliza_a_medias(self):
        poliza = self._poliza_con_lineas(Poliza.PolizaStatus.BORRADOR.value)
        lineas_al_fallar = []

        def falla_tras_borrar(sender, instance, **kwargs):
            # Para cuando se borra el encabezado las líneas ya salieron.
            lineas_al_fallar.append(PolizaDetalle.objects.filter(poliza_id=instance.pk).count())
            raise RuntimeError("fallo a mitad del borrado")

        post_delete.connect(falla_tras_borrar, sender=Poliza, dispatch_uid="falla_tras_borrar")
        self.addCleanup(post_delete.disconnect, sender=Poliza, dispatch_uid="falla_tras_borrar")
        with self.assertRaises(RuntimeError):
            # Punto de guardado propio: sin él, el rollback arrastraría la
            # transacción envolvente de TestCase.
            with transaction.atomic():
                self._client(self.a["usuario"]).delete(f"{POLIZAS_URL}{poliza.pk}/")

        self.assertEqual(lineas_al_fallar, [0])
        self.assertTrue(Poliza.objects.filter(pk=poliza.pk).exists())
        self.assertEqual(poliza.poliza_detalles.count(), 2)

    # -- Nota de crédito ------------------------------------------------------

    def test_borrar_nota_en_borrador_elimina_sus_lineas(self):
        nota = self._nota_con_linea(NotaCredito.Estatus.BORRADOR.value)
        self.assertEqual(NotaCreditoDetalle.objects.count(), 1)

        resp = self._client(self.a["usuario"]).delete(f"{NOTAS_CREDITO_URL}{nota.pk}/")

        self.assertEqual(resp.status_code, 204)
        self.assertFalse(NotaCredito.objects.filter(pk=nota.pk).exists())
        self.assertEqual(NotaCreditoDetalle.objects.count(), 0)

    def test_borrar_nota_cancelada_elimina_sus_lineas(self):
        nota = self._nota_con_linea(NotaCredito.Estatus.CANCELADA.value)

        resp = self._client(self.a["usuario"]).delete(f"{NOTAS_CREDITO_URL}{nota.pk}/")

        self.assertEqual(resp.status_code, 204)
        self.assertEqual(NotaCreditoDetalle.objects.count(), 0)

    def test_borrar_nota_emitida_sigue_rechazado_y_conserva_sus_lineas(self):
        nota = self._nota_con_linea(NotaCredito.Estatus.EMITIDA.value)

        resp = self._client(self.a["usuario"]).delete(f"{NOTAS_CREDITO_URL}{nota.pk}/")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertTrue(NotaCredito.objects.filter(pk=nota.pk).exists())
        self.assertEqual(nota.nota_credito_detalles.count(), 1)


class FacturaProveedorMontosDerivadosTests(FinanzasBase):
    """#385: una factura de proveedor lleva al menos una línea y los montos del
    encabezado se derivan de ellas (API y admin)."""

    def setUp(self):
        (
            self.proveedor, self.producto, self.oc, self.oc_detalle, self.recepcion, self.recepcion_detalle, _,
        ) = self._crear_oc_recepcion_y_factura_proveedor(self.a["empresa"], self.a["sucursal"], self.a["usuario"])
        self.client_api = self._client(self.a["usuario"])

    def _linea(self, **extra):
        linea = {
            "oc_detalle": self.oc_detalle.pk, "recepcion_detalle": self.recepcion_detalle.pk,
            "producto": self.producto.pk, "cantidad": "2.00", "precio_unitario": "100.00",
            "impuesto": "32.00", "descuento": "0",
        }
        linea.update(extra)
        return linea

    def _payload(self, lineas=None, **extra):
        payload = {
            "sucursal": self.a["sucursal"].pk, "proveedor": self.proveedor.pk, "oc": self.oc.pk,
            "recepcion": self.recepcion.pk, "moneda": self.moneda.pk,
            "factura_proveedor_detalles": [self._linea()] if lineas is None else lineas,
        }
        payload.update(extra)
        return payload

    def _post(self, **kwargs):
        return self.client_api.post(FACTURAS_PROVEEDOR_URL, self._payload(**kwargs), format="json")

    def test_superusuario_sin_empresa_en_el_cuerpo_usa_la_suya(self):
        root = Usuario.objects.create_superuser(
            username="root-fp@test.mx", email="root-fp@test.mx", password="x",
            empresa=self.a["empresa"],
        )
        resp = self._client(root).post(FACTURAS_PROVEEDOR_URL, self._payload(), format="json")

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data["empresa"], self.a["empresa"].pk)

    def test_superusuario_sin_empresa_propia_es_rechazado(self):
        # EC-798: sin empresa activa, el superusuario no opera (403 como cualquiera).
        root = Usuario.objects.create_superuser(
            username="root-fp2@test.mx", email="root-fp2@test.mx", password="x",
        )
        resp = self._client(root).post(FACTURAS_PROVEEDOR_URL, self._payload(), format="json")

        self.assertEqual(resp.status_code, 403, resp.data)

    def test_rechaza_crear_sin_lineas_y_no_deja_encabezado(self):
        antes = FacturaProveedor.objects.count()

        for lineas in ([], None):
            payload = self._payload(lineas=[])
            if lineas is None:
                payload.pop("factura_proveedor_detalles")
            resp = self.client_api.post(FACTURAS_PROVEEDOR_URL, payload, format="json")
            self.assertEqual(resp.status_code, 400, resp.data)
            self.assertIn("factura_proveedor_detalles", resp.data)

        self.assertEqual(FacturaProveedor.objects.count(), antes)

    def test_deriva_los_montos_del_encabezado_de_las_lineas(self):
        resp = self._post(lineas=[
            self._linea(),  # 200 + 32 = 232
            self._linea(cantidad="1.00", precio_unitario="50.00", descuento="5.00", impuesto="7.20"),  # 50 - 5 + 7.20
        ])

        self.assertEqual(resp.status_code, 201, resp.data)
        factura = FacturaProveedor.objects.get(pk=resp.data["id"])
        self.assertEqual(
            (factura.subtotal, factura.descuento, factura.impuestos, factura.total),
            (Decimal("250.00"), Decimal("5.00"), Decimal("39.20"), Decimal("284.20")),
        )
        self.assertEqual(factura.subtotal - factura.descuento + factura.impuestos, factura.total)
        lineas = list(factura.factura_proveedor_detalles.order_by("id"))
        self.assertEqual((lineas[0].subtotal, lineas[0].total), (Decimal("200.00"), Decimal("232.00")))

    def test_acepta_montos_de_encabezado_que_cuadran_y_la_cxp_nace_del_total_derivado(self):
        resp = self._post(
            estatus="Registrada", subtotal="200.00", descuento="0", impuestos="32.00", total="232.00",
        )

        self.assertEqual(resp.status_code, 201, resp.data)
        cxp = CuentaPorPagar.objects.get(factura_proveedor_id=resp.data["id"])
        self.assertEqual(cxp.total, Decimal("232.00"))

    def test_rechaza_encabezado_que_no_cuadra_con_las_lineas(self):
        antes = FacturaProveedor.objects.count()

        resp = self._post(total="999.00")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("total", resp.data)
        self.assertEqual(FacturaProveedor.objects.count(), antes)

    def test_rechaza_linea_con_total_incoherente(self):
        resp = self._post(lineas=[self._linea(subtotal="200.00", total="999.00")])

        self.assertEqual(resp.status_code, 400, resp.data)

    def test_update_no_edita_montos_derivados_pero_si_el_resto(self):
        factura_id = self._post(estatus="Borrador").data["id"]
        url = f"{FACTURAS_PROVEEDOR_URL}{factura_id}/"

        resp = self.client_api.patch(url, {"total": "1.00"}, format="json")
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("total", resp.data)
        resp = self.client_api.patch(url, {"subtotal": "1.00", "impuestos": "0"}, format="json")
        self.assertEqual(resp.status_code, 400, resp.data)

        # Reenviar el mismo monto, o cambiar otro campo, sí pasa.
        resp = self.client_api.patch(url, {"total": "232.00", "observaciones": "ok"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(FacturaProveedor.objects.get(pk=factura_id).total, Decimal("232.00"))

    def test_factura_vieja_sin_lineas_conserva_sus_montos_editables(self):
        """Las líneas no se pueden agregar por la API, así que una factura vieja
        sin líneas se puede seguir corrigiendo a mano."""
        factura = FacturaProveedor.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], proveedor=self.proveedor, oc=self.oc,
            recepcion=self.recepcion, moneda=self.moneda, total=Decimal("300.00"),
        )

        resp = self.client_api.patch(f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/", {"total": "350.00"}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)

    # --- admin -----------------------------------------------------------------

    def test_admin_exige_al_menos_una_linea(self):
        from django.forms.models import inlineformset_factory

        from finanzas.admin import FacturaProveedorDetalleFormSet

        Formset = inlineformset_factory(
            FacturaProveedor, FacturaProveedorDetalle, formset=FacturaProveedorDetalleFormSet,
            fields=["oc_detalle"], extra=1,
        )
        vacio = {
            "factura_proveedor_detalles-TOTAL_FORMS": "1", "factura_proveedor_detalles-INITIAL_FORMS": "0",
            "factura_proveedor_detalles-MIN_NUM_FORMS": "0", "factura_proveedor_detalles-MAX_NUM_FORMS": "1000",
            "factura_proveedor_detalles-0-oc_detalle": "",
        }
        factura = FacturaProveedor(empresa=self.a["empresa"])

        formset = Formset(vacio, instance=factura, prefix="factura_proveedor_detalles")

        self.assertFalse(formset.is_valid())
        self.assertIn("al menos una línea", str(formset.non_form_errors()))

        con_linea = dict(vacio, **{"factura_proveedor_detalles-0-oc_detalle": str(self.oc_detalle.pk)})
        self.assertTrue(Formset(con_linea, instance=factura, prefix="factura_proveedor_detalles").is_valid())

    def test_admin_recalcula_el_encabezado_desde_las_lineas(self):
        from django.contrib.admin.sites import AdminSite

        from finanzas.admin import FacturaProveedorAdmin

        factura = FacturaProveedor.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], proveedor=self.proveedor, oc=self.oc,
            recepcion=self.recepcion, moneda=self.moneda, total=Decimal("1.00"),
        )
        FacturaProveedorDetalle.objects.create(
            factura_proveedor=factura, oc_detalle=self.oc_detalle, recepcion_detalle=self.recepcion_detalle,
            producto=self.producto, cantidad=Decimal("2"), precio_unitario=Decimal("100"), impuesto=Decimal("32"),
        )
        model_admin = FacturaProveedorAdmin(FacturaProveedor, AdminSite())
        form = MagicMock(instance=factura)

        with patch("django.contrib.admin.ModelAdmin.save_related"):
            model_admin.save_related(MagicMock(), form, [], False)

        factura.refresh_from_db()
        self.assertEqual((factura.subtotal, factura.impuestos, factura.total), (Decimal("200"), Decimal("32"), Decimal("232")))
        self.assertEqual(factura.factura_proveedor_detalles.get().total, Decimal("232"))
        self.assertEqual(
            set(model_admin.readonly_fields), {"subtotal", "descuento", "impuestos", "total"},
        )


class FacturaProveedorRecepcionFacturableTests(FinanzasBase):
    """#1659: no se registra factura de proveedor sobre una recepción cancelada ni sobre
    una que Calidad ya revisó sin aprobar nada (RC-00079: todo rechazado, factura 201).
    Mientras la recepción está en Calidad se puede, como hasta ahora."""

    def setUp(self):
        (
            self.proveedor, self.producto, self.oc, self.oc_detalle, self.recepcion, self.recepcion_detalle,
            self.factura,
        ) = self._crear_oc_recepcion_y_factura_proveedor(self.a["empresa"], self.a["sucursal"], self.a["usuario"])
        self.client_api = self._client(self.a["usuario"])

    def _post(self):
        return self.client_api.post(FACTURAS_PROVEEDOR_URL, {
            "sucursal": self.a["sucursal"].pk, "proveedor": self.proveedor.pk, "oc": self.oc.pk,
            "recepcion": self.recepcion.pk, "moneda": self.moneda.pk,
            "factura_proveedor_detalles": [{
                "oc_detalle": self.oc_detalle.pk, "recepcion_detalle": self.recepcion_detalle.pk,
                "producto": self.producto.pk, "cantidad": "2.00", "precio_unitario": "100.00",
                "impuesto": "0", "descuento": "0",
            }],
        }, format="json")

    def _estatus(self, estatus):
        Recepcion.objects.filter(pk=self.recepcion.pk).update(estatus=estatus)

    def _inspeccion(self, rechazada, estado="rechazada"):
        from compras.models import CalidadInspeccion, CalidadInspeccionDetalle
        from hr.models import Empleado, Puesto
        from nucleo.models import Departamento

        empresa, sucursal = self.a["empresa"], self.a["sucursal"]
        inspector = Empleado.objects.create(
            empresa=empresa, sucursal=sucursal,
            departamento=Departamento.objects.create(empresa=empresa, sucursal=sucursal, codigo="CAL", nombre="Calidad"),
            puesto=Puesto.objects.create(empresa=empresa, nombre="Inspector"),
            numero_empleado="EMP-1659", nombre="Ana", apellido_paterno="Lopez", fecha_ingreso=timezone.localdate(),
        )
        inspeccion = CalidadInspeccion.objects.create(
            recepcion=self.recepcion, inspector=inspector, fecha=timezone.localdate(), estado=estado,
        )
        recibida = self.recepcion_detalle.cantidad_recibida
        CalidadInspeccionDetalle.objects.create(
            calidad_inspeccion=inspeccion, recepcion_detalle=self.recepcion_detalle, cantidad_inspeccionada=recibida,
            cantidad_aprobada=recibida - rechazada, cantidad_rechazada=rechazada, resultado="rechazo",
        )
        return inspeccion

    def test_calidad_rechazo_todo_responde_400_en_recepcion(self):
        self._inspeccion(rechazada=self.recepcion_detalle.cantidad_recibida)
        self._estatus(Recepcion.EstatusRecepcion.CERRADA)
        antes = FacturaProveedor.objects.count()
        resp = self._post()
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"recepcion": [
            "Calidad no aprobó ninguna pieza de esta recepción; no hay nada por facturar."]})
        self.assertEqual(FacturaProveedor.objects.count(), antes)

    def test_recepcion_cancelada_responde_400(self):
        self._estatus(Recepcion.EstatusRecepcion.CANCELADA)
        resp = self._post()
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"recepcion": ["La recepción está cancelada; no se puede facturar."]})

    def test_con_algo_aprobado_se_registra(self):
        self._inspeccion(rechazada=self.recepcion_detalle.cantidad_recibida - 1)
        self._estatus(Recepcion.EstatusRecepcion.CERRADA)
        self.assertEqual(self._post().status_code, 201)

    def test_en_calidad_se_registra_como_hasta_ahora(self):
        for estatus in (Recepcion.EstatusRecepcion.BORRADOR, Recepcion.EstatusRecepcion.EN_CALIDAD):
            with self.subTest(estatus=estatus):
                self._estatus(estatus)
                self.assertEqual(self._post().status_code, 201)

    def test_una_inspeccion_anulada_no_cuenta_como_rechazo(self):
        self._inspeccion(rechazada=self.recepcion_detalle.cantidad_recibida, estado="anulada")
        self._estatus(Recepcion.EstatusRecepcion.CERRADA)
        self.assertEqual(self._post().status_code, 201)

    def test_editar_una_factura_ya_registrada_no_revalida_su_recepcion(self):
        self._inspeccion(rechazada=self.recepcion_detalle.cantidad_recibida)
        self._estatus(Recepcion.EstatusRecepcion.CERRADA)
        url = f"{FACTURAS_PROVEEDOR_URL}{self.factura.pk}/"
        resp = self.client_api.patch(url, {"recepcion": self.recepcion.pk, "folio": "F-EDIT"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)


class AccountsPayableOriginationAndGuardsTests(FinanzasBase):
    """EC-133: la CxP nace del registro de la factura de proveedor, el alta
    manual ya no la descuadra, y con pagos aplicados no se edita ni se borra."""

    ACCOUNTS_URL = "/api/v1/finanzas/cuentas-por-pagar/"
    MIGRATION = "finanzas.migrations.0013_cxp_unique_invoice_without_vencida"

    def _purchase_documents(self):
        proveedor, _, oc, _, recepcion, _, factura = self._crear_oc_recepcion_y_factura_proveedor(
            self.a["empresa"], self.a["sucursal"], self.a["usuario"],
        )
        return proveedor, oc, recepcion, factura

    def _invoice(self, total="1160.00", fecha_vencimiento=None,
                 estatus=FacturaProveedor.FacturaProveedorStatus.REGISTRADA):
        # Registrada por omisión: es el único estatus del que puede colgar una CxP.
        proveedor, _, _, factura = self._purchase_documents()
        factura.total = Decimal(total)
        factura.fecha_vencimiento = fecha_vencimiento
        factura.estatus = estatus
        factura.save()
        return proveedor, factura

    def _account(self, total="1000.00", estatus=FacturaProveedor.FacturaProveedorStatus.REGISTRADA):
        proveedor, factura = self._invoice(total, estatus=estatus)
        cxp = CuentaPorPagar.objects.create(
            empresa=self.a["empresa"], proveedor=proveedor, factura_proveedor=factura,
            total=Decimal(total), saldo=Decimal(total),
        )
        return proveedor, factura, cxp

    def _pay(self, proveedor, cxp, importe, estatus=None):
        cuenta = self._crear_cuenta_bancaria(self.a["empresa"])
        payload = {
            "proveedor": proveedor.pk,
            "cuenta_bancaria": cuenta.pk,
            "total_pagado": importe,
            "pago_detalles": [{"cxp": cxp.pk, "importe_aplicado": importe}],
        }
        if estatus is not None:
            payload["estatus"] = estatus
        resp = self._client(self.a["usuario"]).post(PAGOS_URL, payload, format="json")
        self.assertEqual(resp.status_code, 201, resp.data)
        return Pago.objects.get(pk=resp.data["id"])

    def _post_invoice(self, **overrides):
        proveedor, oc, recepcion, factura_previa = self._purchase_documents()
        oc_detalle = oc.ordencompradetalle_set.first()
        recepcion_detalle = recepcion.recepciondetalle_set.first()
        total = overrides.get("total", "1160.00")
        payload = {
            "sucursal": self.a["sucursal"].pk,
            "proveedor": proveedor.pk,
            "oc": oc.pk,
            "recepcion": recepcion.pk,
            "moneda": self.moneda.pk,
            "total": total,
            "fecha_vencimiento": "2026-10-15",
            "estatus": FacturaProveedor.FacturaProveedorStatus.REGISTRADA.value,
            # #385: una factura de proveedor lleva al menos una línea y el
            # encabezado se deriva de ellas.
            "factura_proveedor_detalles": [{
                "oc_detalle": oc_detalle.pk, "recepcion_detalle": recepcion_detalle.pk,
                "producto": oc_detalle.producto_id, "cantidad": "1.00", "total": total,
            }],
        }
        payload.update(overrides)
        return self._client(self.a["usuario"]).post(FACTURAS_PROVEEDOR_URL, payload, format="json")

    def _post_account(self, data):
        return self._client(self.a["usuario"]).post(self.ACCOUNTS_URL, data, format="json")

    def _patch(self, url, data):
        return self._client(self.a["usuario"]).patch(url, data, format="json")

    def _cancelar_factura(self, factura):
        """Desde #1356 una factura de proveedor se cancela con ``POST cancelar/`` y motivo; el
        ``PATCH`` a ``Cancelada`` responde 400 y una Registrada ya no se borra."""
        return self._client(self.a["usuario"]).post(
            f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json"
        )

    # -- Origen automático ------------------------------------------------------

    def test_creating_invoice_as_registered_generates_one_account(self):
        resp = self._post_invoice()

        self.assertEqual(resp.status_code, 201, resp.data)
        factura = FacturaProveedor.objects.get(pk=resp.data["id"])
        cxp = CuentaPorPagar.objects.get(factura_proveedor=factura)
        self.assertEqual(cxp.empresa_id, factura.empresa_id)
        self.assertEqual(cxp.proveedor_id, factura.proveedor_id)
        self.assertEqual(cxp.total, Decimal("1160.00"))
        self.assertEqual(cxp.saldo, Decimal("1160.00"))
        self.assertEqual(cxp.estatus, CuentaPorPagar.EstatusCxP.PENDIENTE)
        self.assertEqual(cxp.fecha_vencimiento, date(2026, 10, 15))

    def test_creating_draft_invoice_generates_nothing(self):
        resp = self._post_invoice(estatus=FacturaProveedor.FacturaProveedorStatus.BORRADOR.value)

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertFalse(CuentaPorPagar.objects.exists())

    def test_registering_draft_invoice_generates_account(self):
        _, factura = self._invoice(
            "500.00", fecha_vencimiento=date(2026, 11, 30),
            estatus=FacturaProveedor.FacturaProveedorStatus.BORRADOR,
        )

        resp = self._patch(f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/", {"estatus": "Registrada"})

        self.assertEqual(resp.status_code, 200, resp.data)
        cxp = CuentaPorPagar.objects.get(factura_proveedor=factura)
        self.assertEqual((cxp.total, cxp.saldo), (Decimal("500.00"), Decimal("500.00")))
        self.assertEqual(cxp.estatus, CuentaPorPagar.EstatusCxP.PENDIENTE)
        self.assertEqual(cxp.fecha_vencimiento, date(2026, 11, 30))

    def test_zero_total_invoice_generates_zero_pending_account(self):
        _, factura = self._invoice("0.00", estatus=FacturaProveedor.FacturaProveedorStatus.BORRADOR)

        resp = self._patch(f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/", {"estatus": "Registrada"})

        self.assertEqual(resp.status_code, 200, resp.data)
        cxp = CuentaPorPagar.objects.get(factura_proveedor=factura)
        self.assertEqual((cxp.total, cxp.saldo), (Decimal("0.00"), Decimal("0.00")))
        self.assertEqual(cxp.estatus, CuentaPorPagar.EstatusCxP.PENDIENTE)

    def test_registering_again_neither_duplicates_nor_updates_account(self):
        _, factura = self._invoice("500.00", estatus=FacturaProveedor.FacturaProveedorStatus.BORRADOR)
        url = f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/"

        for data in (
            {"estatus": "Registrada"},
            {"estatus": "Registrada"},
            {"observaciones": "re-guardada"},
        ):
            resp = self._patch(url, data)
            self.assertEqual(resp.status_code, 200, resp.data)

        # Por la API la factura ya no sale de Registrada ni cambia de total con su
        # CxP (ver test_invoice_with_account_cannot_leave_registration). La
        # generación sigue siendo idempotente para quien la invoque con la factura
        # ya desalineada por otra vía.
        FacturaProveedor.objects.filter(pk=factura.pk).update(total=Decimal("999.00"))
        factura.refresh_from_db()
        CuentaPorPagarService.generate_for_invoice(factura)

        accounts = CuentaPorPagar.objects.filter(factura_proveedor=factura)
        self.assertEqual(accounts.count(), 1)
        self.assertEqual(accounts.get().total, Decimal("500.00"))
        self.assertEqual(accounts.get().saldo, Decimal("500.00"))

    # -- Alta manual ------------------------------------------------------------

    def test_manual_create_is_born_balanced_ignoring_saldo_and_estatus(self):
        proveedor, factura = self._invoice("300.00")

        resp = self._post_account({
            "proveedor": proveedor.pk, "factura_proveedor": factura.pk,
            "total": "300.00", "saldo": "1.00", "estatus": "Pagada",
        })

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data["saldo"], "300.00")
        self.assertEqual(resp.data["estatus"], CuentaPorPagar.EstatusCxP.PENDIENTE.value)

    def test_manual_create_rejects_total_mismatch(self):
        proveedor, factura = self._invoice("300.00")

        resp = self._post_account({
            "proveedor": proveedor.pk, "factura_proveedor": factura.pk, "total": "299.99",
        })

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["total"], list)
        self.assertFalse(CuentaPorPagar.objects.exists())

    def test_manual_create_without_total_compares_as_zero(self):
        proveedor, factura = self._invoice("300.00")

        resp = self._post_account({"proveedor": proveedor.pk, "factura_proveedor": factura.pk})

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["total"], list)

    def test_manual_create_rejects_proveedor_mismatch(self):
        _, factura = self._invoice("300.00")
        other_proveedor, _, _, _ = self._purchase_documents()

        resp = self._post_account({
            "proveedor": other_proveedor.pk, "factura_proveedor": factura.pk, "total": "300.00",
        })

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["proveedor"], list)

    def test_manual_create_rejects_unregistered_invoice(self):
        # Misma regla que la generación automática: sólo una factura Registrada
        # origina CxP, aunque proveedor y total cuadren.
        for estatus in (
            FacturaProveedor.FacturaProveedorStatus.BORRADOR,
            FacturaProveedor.FacturaProveedorStatus.CANCELADA,
        ):
            with self.subTest(estatus=estatus):
                proveedor, factura = self._invoice("300.00", estatus=estatus)

                resp = self._post_account({
                    "proveedor": proveedor.pk, "factura_proveedor": factura.pk, "total": "300.00",
                })

                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertIsInstance(resp.data["factura_proveedor"], list)

        self.assertFalse(CuentaPorPagar.objects.exists())

    def test_manual_create_rejects_second_account_for_invoice(self):
        proveedor, factura, _ = self._account("1000.00")

        resp = self._post_account({
            "proveedor": proveedor.pk, "factura_proveedor": factura.pk, "total": "1000.00",
        })

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["factura_proveedor"], list)
        self.assertEqual(CuentaPorPagar.objects.filter(factura_proveedor=factura).count(), 1)

    def test_concurrent_duplicate_is_a_400_not_a_500(self):
        # Simula la carrera: la validación no ve la otra CxP y el duplicado llega
        # a la base, donde lo detiene uq_cxp_factura_proveedor.
        proveedor, factura, _ = self._account("1000.00")

        with patch.object(CuentaPorPagarSerializer, "_validate_single_account_per_invoice"):
            resp = self._post_account({
                "proveedor": proveedor.pk, "factura_proveedor": factura.pk, "total": "1000.00",
            })

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["factura_proveedor"], list)
        self.assertEqual(CuentaPorPagar.objects.filter(factura_proveedor=factura).count(), 1)

    def test_moving_account_to_invoice_that_has_one_is_rejected(self):
        _, _, cxp = self._account()
        _, other_invoice, _ = self._account()

        resp = self._patch(f"{self.ACCOUNTS_URL}{cxp.pk}/", {"factura_proveedor": other_invoice.pk})

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["factura_proveedor"], list)

    # -- Candado con pagos aplicados ---------------------------------------------

    def test_frozen_fields_rejected_with_applied_payment(self):
        proveedor, _, cxp = self._account("1000.00")
        self._pay(proveedor, cxp, "400.00")
        url = f"{self.ACCOUNTS_URL}{cxp.pk}/"

        for field, value in (("total", "2000.00"), ("saldo", "1000.00"), ("estatus", "Pendiente")):
            with self.subTest(field=field):
                resp = self._patch(url, {field: value})
                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertIsInstance(resp.data[field], list)

        cxp.refresh_from_db()
        self.assertEqual(cxp.total, Decimal("1000.00"))
        self.assertEqual(cxp.saldo, Decimal("600.00"))
        self.assertEqual(cxp.estatus, CuentaPorPagar.EstatusCxP.PARCIAL)

    def test_resending_current_values_and_editing_free_fields_is_allowed(self):
        proveedor, _, cxp = self._account("1000.00")
        self._pay(proveedor, cxp, "400.00")

        resp = self._patch(f"{self.ACCOUNTS_URL}{cxp.pk}/", {
            "total": "1000.00", "saldo": "600.00",
            "estatus": CuentaPorPagar.EstatusCxP.PARCIAL.value,
            "fecha_vencimiento": "2026-12-31", "observaciones": "renegociada",
        })

        self.assertEqual(resp.status_code, 200, resp.data)
        cxp.refresh_from_db()
        self.assertEqual(cxp.fecha_vencimiento, date(2026, 12, 31))
        self.assertEqual(cxp.observaciones, "renegociada")

    def test_frozen_fields_editable_without_applied_payment(self):
        proveedor, _, cxp = self._account("1000.00")
        # Un pago en borrador todavía no descontó nada: no congela.
        self._pay(proveedor, cxp, "400.00", estatus=Pago.Estatus.BORRADOR.value)

        resp = self._patch(
            f"{self.ACCOUNTS_URL}{cxp.pk}/",
            {"saldo": "900.00", "estatus": CuentaPorPagar.EstatusCxP.PARCIAL.value},
        )

        self.assertEqual(resp.status_code, 200, resp.data)
        cxp.refresh_from_db()
        self.assertEqual(cxp.saldo, Decimal("900.00"))
        self.assertEqual(cxp.estatus, CuentaPorPagar.EstatusCxP.PARCIAL)

    def test_cancelling_the_payment_lifts_the_freeze(self):
        proveedor, _, cxp = self._account("1000.00")
        pago = self._pay(proveedor, cxp, "400.00")
        resp = self._client(self.a["usuario"]).post(f"{PAGOS_URL}{pago.pk}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)

        resp = self._patch(f"{self.ACCOUNTS_URL}{cxp.pk}/", {"saldo": "900.00"})

        self.assertEqual(resp.status_code, 200, resp.data)

    def test_vencida_is_no_longer_an_accepted_estatus(self):
        _, _, cxp = self._account("1000.00")

        resp = self._patch(f"{self.ACCOUNTS_URL}{cxp.pk}/", {"estatus": "Vencida"})

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["estatus"], list)
        # Al crear, estatus no es escribible: se ignora y la CxP nace Pendiente.
        proveedor, factura = self._invoice("50.00")
        resp = self._post_account({
            "proveedor": proveedor.pk, "factura_proveedor": factura.pk,
            "total": "50.00", "estatus": "Vencida",
        })
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data["estatus"], CuentaPorPagar.EstatusCxP.PENDIENTE.value)

    # -- Factura con CxP: edición -------------------------------------------------

    def test_invoice_with_account_rejects_total_and_proveedor_change(self):
        proveedor, factura, cxp = self._account("1000.00")
        other_proveedor, _, _, _ = self._purchase_documents()
        url = f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/"

        for data, field in (
            ({"total": "999.00"}, "total"),
            ({"proveedor": other_proveedor.pk}, "proveedor"),
        ):
            with self.subTest(field=field):
                resp = self._patch(url, data)
                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertIsInstance(resp.data[field], list)

        factura.refresh_from_db()
        self.assertEqual((factura.total, factura.proveedor_id), (Decimal("1000.00"), proveedor.pk))
        cxp.refresh_from_db()
        self.assertEqual((cxp.total, cxp.proveedor_id), (Decimal("1000.00"), proveedor.pk))

    def test_invoice_with_account_rejects_moneda_change(self):
        # La CxP no guarda moneda: la lee de su factura (moneda_id/moneda_codigo del
        # serializer), así que cambiarla movería su moneda sin tocar los importes.
        _, factura, _ = self._account("1000.00")
        otra_moneda = Moneda.objects.create(codigo_iso="USD", nombre="Dolar")

        resp = self._patch(f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/", {"moneda": otra_moneda.pk})

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["moneda"], list)
        factura.refresh_from_db()
        self.assertEqual(factura.moneda_id, self.moneda.pk)

    def test_cancelled_account_frees_its_invoice(self):
        # Una CxP cancelada ya no respalda nada: deja de retener a su factura.
        _, factura, cxp = self._account("1000.00")
        resp = self._patch(
            f"{self.ACCOUNTS_URL}{cxp.pk}/",
            {"motivo": MOTIVO_PRUEBA, "estatus": CuentaPorPagar.EstatusCxP.CANCELADA.value},
        )
        self.assertEqual(resp.status_code, 200, resp.data)

        url = f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/"
        resp = self._patch(url, {"total": "999.00"})
        self.assertEqual(resp.status_code, 200, resp.data)
        resp = self._cancelar_factura(factura)  # cancelar va por POST cancelar/ (#1356)
        self.assertEqual(resp.status_code, 200, resp.data)

        factura.refresh_from_db()
        self.assertEqual((factura.total, factura.estatus), (Decimal("999.00"), "Cancelada"))

    # -- Revivificación al re-registrar ------------------------------------------

    def test_reregistering_invoice_revives_its_cancelled_account_in_place(self):
        proveedor, factura, cxp = self._account("1000.00")
        self._patch(
            f"{self.ACCOUNTS_URL}{cxp.pk}/",
            {"motivo": MOTIVO_PRUEBA, "estatus": CuentaPorPagar.EstatusCxP.CANCELADA.value},
        )
        cxp.refresh_from_db()
        original_fecha_emision = cxp.fecha_emision
        CuentaPorPagar.objects.filter(pk=cxp.pk).update(observaciones="nota vieja")
        other_proveedor, _, _, _ = self._purchase_documents()
        FacturaProveedor.objects.filter(pk=factura.pk).update(
            estatus=FacturaProveedor.FacturaProveedorStatus.BORRADOR,
            total=Decimal("500.00"),
            proveedor=other_proveedor,
            fecha_vencimiento=date(2027, 3, 1),
        )
        factura.refresh_from_db()

        resp = self._patch(f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/", {"estatus": "Registrada"})

        self.assertEqual(resp.status_code, 200, resp.data)
        accounts = CuentaPorPagar.objects.filter(factura_proveedor=factura)
        self.assertEqual(accounts.count(), 1)
        revived = accounts.get()
        self.assertEqual(revived.pk, cxp.pk)
        self.assertEqual(
            (revived.total, revived.saldo, revived.proveedor_id, revived.fecha_vencimiento,
             revived.estatus, revived.fecha_ultimo_pago),
            (Decimal("500.00"), Decimal("500.00"), other_proveedor.pk, date(2027, 3, 1),
             CuentaPorPagar.EstatusCxP.PENDIENTE, None),
        )
        # Lo que la revivificación no debe tocar.
        self.assertEqual(revived.fecha_emision, original_fecha_emision)
        self.assertEqual(revived.observaciones, "nota vieja")
        self.assertEqual(revived.empresa_id, self.a["empresa"].pk)

        # La factura vuelve a estar retenida por su CxP ahora viva.
        resp = self._patch(f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/", {"total": "1.00"})
        self.assertEqual(resp.status_code, 400, resp.data)
        resp = self._patch(f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/", {"proveedor": proveedor.pk})
        self.assertEqual(resp.status_code, 400, resp.data)
        resp = self._patch(f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/", {"moneda": self.moneda.pk})
        self.assertEqual(resp.status_code, 200, resp.data)  # sin cambio real: mismo valor
        otra_moneda = Moneda.objects.create(codigo_iso="USD", nombre="Dolar")
        resp = self._patch(f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/", {"moneda": otra_moneda.pk})
        self.assertEqual(resp.status_code, 400, resp.data)
        resp = self._patch(f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/", {"estatus": "Borrador"})
        self.assertEqual(resp.status_code, 400, resp.data)
        resp = self._patch(f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/", {"estatus": "Cancelada"})
        self.assertEqual(resp.status_code, 400, resp.data)

    def test_reregistering_invoice_leaves_a_draft_pago_on_the_revived_account_untouched(self):
        proveedor, factura, cxp = self._account("1000.00")
        pago = self._pay(proveedor, cxp, "300.00", estatus=Pago.Estatus.BORRADOR.value)
        self._patch(
            f"{self.ACCOUNTS_URL}{cxp.pk}/",
            {"motivo": MOTIVO_PRUEBA, "estatus": CuentaPorPagar.EstatusCxP.CANCELADA.value},
        )
        FacturaProveedor.objects.filter(pk=factura.pk).update(
            estatus=FacturaProveedor.FacturaProveedorStatus.BORRADOR,
        )
        factura.refresh_from_db()

        resp = self._patch(f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/", {"estatus": "Registrada"})

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertTrue(PagoDetalle.objects.filter(pago=pago, cxp=cxp).exists())
        pago.refresh_from_db()
        self.assertEqual(pago.estatus, Pago.Estatus.BORRADOR)
        cxp.refresh_from_db()
        self.assertEqual((cxp.saldo, cxp.estatus), (Decimal("1000.00"), CuentaPorPagar.EstatusCxP.PENDIENTE))

    def test_reregistering_invoice_with_pending_partial_or_paid_account_does_not_revive(self):
        for estatus in (
            CuentaPorPagar.EstatusCxP.PENDIENTE,
            CuentaPorPagar.EstatusCxP.PARCIAL,
            CuentaPorPagar.EstatusCxP.PAGADA,
        ):
            with self.subTest(estatus=estatus):
                _, factura, cxp = self._account(
                    "1000.00", estatus=FacturaProveedor.FacturaProveedorStatus.BORRADOR,
                )
                CuentaPorPagar.objects.filter(pk=cxp.pk).update(estatus=estatus, saldo=Decimal("700.00"))

                resp = self._patch(f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/", {"estatus": "Registrada"})

                self.assertEqual(resp.status_code, 200, resp.data)
                cxp.refresh_from_db()
                self.assertEqual((cxp.estatus, cxp.saldo), (estatus, Decimal("700.00")))
                self.assertEqual(
                    CuentaPorPagar.objects.filter(factura_proveedor=factura).count(), 1,
                )

    def test_reregistering_invoice_refuses_to_revive_account_with_applied_payment(self):
        # No alcanzable por la API (aplicar_pago mueve la CxP a Parcial/Pagada, y
        # con pagos aplicados no se puede cancelar), pero el guard defensivo cubre
        # el dato inconsistente si llegara por otra vía (admin, SQL directo).
        proveedor, factura, cxp = self._account("1000.00")
        pago = self._pay(proveedor, cxp, "1000.00")
        CuentaPorPagar.objects.filter(pk=cxp.pk).update(
            estatus=CuentaPorPagar.EstatusCxP.CANCELADA,
        )
        FacturaProveedor.objects.filter(pk=factura.pk).update(
            estatus=FacturaProveedor.FacturaProveedorStatus.BORRADOR,
        )
        factura.refresh_from_db()

        resp = self._patch(f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/", {"estatus": "Registrada"})

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["factura_proveedor"], list)
        cxp.refresh_from_db()
        self.assertEqual(cxp.estatus, CuentaPorPagar.EstatusCxP.CANCELADA)
        self.assertEqual(cxp.saldo, Decimal("0.00"))
        pago.refresh_from_db()
        self.assertEqual(pago.estatus, Pago.Estatus.APLICADO)

    # -- Cancelada es terminal ---------------------------------------------------

    def _cancel_account_and_invoice(self):
        # El único camino por la API para cancelar una factura con CxP: primero la
        # CxP (que deja de retenerla) y luego la factura.
        proveedor, factura, cxp = self._account("1000.00")
        resp = self._patch(
            f"{self.ACCOUNTS_URL}{cxp.pk}/",
            {"motivo": MOTIVO_PRUEBA, "estatus": CuentaPorPagar.EstatusCxP.CANCELADA.value},
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        resp = self._cancelar_factura(factura)
        self.assertEqual(resp.status_code, 200, resp.data)
        return proveedor, factura, cxp

    def test_cancelled_invoice_cannot_leave_cancellation(self):
        _, factura = self._invoice(
            "1000.00", estatus=FacturaProveedor.FacturaProveedorStatus.CANCELADA,
        )
        url = f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/"

        for data in (
            {"estatus": "Registrada"},
            {"estatus": "Borrador"},
            {"estatus": "Registrada", "total": "1.00", "observaciones": "revivida"},
        ):
            with self.subTest(data=data):
                resp = self._patch(url, data)

                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertIsInstance(resp.data["estatus"], list)

        factura.refresh_from_db()
        self.assertEqual(
            (factura.estatus, factura.total),
            (FacturaProveedor.FacturaProveedorStatus.CANCELADA, Decimal("1000.00")),
        )
        self.assertNotEqual(factura.observaciones, "revivida")
        self.assertFalse(CuentaPorPagar.objects.filter(factura_proveedor=factura).exists())

    def test_registering_cancelled_invoice_does_not_revive_its_cancelled_account(self):
        _, factura, cxp = self._cancel_account_and_invoice()

        resp = self._patch(f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/", {"estatus": "Registrada"})

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["estatus"], list)
        factura.refresh_from_db()
        self.assertEqual(factura.estatus, FacturaProveedor.FacturaProveedorStatus.CANCELADA)
        cxp.refresh_from_db()
        self.assertEqual(cxp.estatus, CuentaPorPagar.EstatusCxP.CANCELADA)
        self.assertEqual(CuentaPorPagar.objects.filter(factura_proveedor=factura).count(), 1)

    def test_cancelled_invoice_without_status_change_is_not_a_transition(self):
        # Reenviar el mismo estatus (un PUT que manda la fila completa) no es salir
        # de Cancelada.
        _, factura = self._invoice(
            "1000.00", estatus=FacturaProveedor.FacturaProveedorStatus.CANCELADA,
        )

        resp = self._patch(f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/", {"estatus": "Cancelada"})

        self.assertEqual(resp.status_code, 200, resp.data)

    def _cancelled_invoice_with_header(self):
        proveedor, factura = self._invoice(
            "1000.00", fecha_vencimiento=date(2026, 10, 15),
            estatus=FacturaProveedor.FacturaProveedorStatus.CANCELADA,
        )
        FacturaProveedor.objects.filter(pk=factura.pk).update(folio="FP-1", observaciones="original")
        factura.refresh_from_db()
        return proveedor, factura

    def test_cancelled_invoice_header_is_immutable(self):
        _, factura = self._cancelled_invoice_with_header()
        other_proveedor, _, _, _ = self._purchase_documents()
        otra_moneda = Moneda.objects.create(codigo_iso="USD", nombre="Dolar")
        url = f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/"

        for data in (
            {"total": "999.00"},
            {"proveedor": other_proveedor.pk},
            {"moneda": otra_moneda.pk},
            {"folio": "FP-2"},
            {"fecha_vencimiento": "2027-01-31"},
            {"observaciones": "editada"},
        ):
            with self.subTest(data=data):
                resp = self._patch(url, data)

                self.assertEqual(resp.status_code, 400, resp.data)
                field = next(iter(data))
                self.assertIsInstance(resp.data[field], list)

        # Si la petición trae varios cambios, se reportan todos.
        resp = self._patch(url, {"total": "999.00", "folio": "FP-2"})
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(set(resp.data), {"total", "folio"})

        factura.refresh_from_db()
        self.assertEqual(
            (factura.total, factura.proveedor_id, factura.moneda_id, factura.folio,
             factura.fecha_vencimiento, factura.observaciones),
            (Decimal("1000.00"), factura.proveedor_id, self.moneda.pk, "FP-1",
             date(2026, 10, 15), "original"),
        )
        self.assertNotEqual(factura.proveedor_id, other_proveedor.pk)

    def test_cancelled_invoice_accepts_an_identical_resend(self):
        # Mismo criterio que los guards de la CxP: sólo cuenta como edición un valor
        # distinto del vigente.
        proveedor, factura = self._cancelled_invoice_with_header()

        resp = self._patch(f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/", {
            "total": "1000.00",
            "proveedor": proveedor.pk,
            "moneda": self.moneda.pk,
            "folio": "FP-1",
            "fecha_vencimiento": "2026-10-15",
            "observaciones": "original",
            "estatus": "Cancelada",
        })

        self.assertEqual(resp.status_code, 200, resp.data)

    def test_cancelled_invoice_treats_blank_and_null_as_the_same_value(self):
        # Un formulario que manda "" en un campo de texto vacío no está editando.
        _, factura = self._invoice(
            "1000.00", estatus=FacturaProveedor.FacturaProveedorStatus.CANCELADA,
        )
        FacturaProveedor.objects.filter(pk=factura.pk).update(folio=None, observaciones=None)

        resp = self._patch(
            f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/",
            {"folio": "", "observaciones": "", "estatus": "Cancelada"},
        )

        self.assertEqual(resp.status_code, 200, resp.data)
        factura.refresh_from_db()
        # Tampoco reescribe el null guardado.
        self.assertEqual((factura.folio, factura.observaciones), (None, None))

    def test_cancelled_invoice_still_rejects_filling_or_clearing_a_text_field(self):
        _, factura = self._invoice(
            "1000.00", estatus=FacturaProveedor.FacturaProveedorStatus.CANCELADA,
        )
        FacturaProveedor.objects.filter(pk=factura.pk).update(folio="FP-1", observaciones=None)
        url = f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/"

        for data in ({"folio": ""}, {"folio": None}, {"observaciones": "nueva"}):
            with self.subTest(data=data):
                resp = self._patch(url, data)

                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertIsInstance(resp.data[next(iter(data))], list)

        factura.refresh_from_db()
        self.assertEqual((factura.folio, factura.observaciones), ("FP-1", None))

    def test_draft_invoice_without_account_still_edits_its_header(self):
        _, factura = self._invoice(
            "1000.00", estatus=FacturaProveedor.FacturaProveedorStatus.BORRADOR,
        )

        resp = self._patch(
            f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/",
            {"total": "999.00", "folio": "FP-9", "observaciones": "editada"},
        )

        self.assertEqual(resp.status_code, 200, resp.data)
        factura.refresh_from_db()
        self.assertEqual((factura.total, factura.folio), (Decimal("999.00"), "FP-9"))

    def test_draft_round_trip_through_the_api_still_revives_the_cancelled_account(self):
        # El camino que sigue abierto: Registrada -> Borrador -> Registrada, con la
        # CxP cancelada de por medio y la factura nunca cancelada.
        _, factura, cxp = self._account("1000.00")
        url = f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/"
        resp = self._patch(
            f"{self.ACCOUNTS_URL}{cxp.pk}/",
            {"motivo": MOTIVO_PRUEBA, "estatus": CuentaPorPagar.EstatusCxP.CANCELADA.value},
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        resp = self._patch(url, {"estatus": "Borrador"})
        self.assertEqual(resp.status_code, 200, resp.data)

        resp = self._patch(url, {"estatus": "Registrada"})

        self.assertEqual(resp.status_code, 200, resp.data)
        accounts = CuentaPorPagar.objects.filter(factura_proveedor=factura)
        self.assertEqual(accounts.count(), 1)
        revived = accounts.get()
        self.assertEqual(revived.pk, cxp.pk)
        self.assertEqual(
            (revived.estatus, revived.total, revived.saldo),
            (CuentaPorPagar.EstatusCxP.PENDIENTE, Decimal("1000.00"), Decimal("1000.00")),
        )

    def test_account_of_cancelled_invoice_cannot_be_revived(self):
        # La puerta lateral: sin esto, la factura quedaba Cancelada con CxP viva.
        for estatus in (
            CuentaPorPagar.EstatusCxP.PENDIENTE,
            CuentaPorPagar.EstatusCxP.PARCIAL,
            CuentaPorPagar.EstatusCxP.PAGADA,
        ):
            with self.subTest(estatus=estatus):
                _, factura, cxp = self._cancel_account_and_invoice()

                resp = self._patch(f"{self.ACCOUNTS_URL}{cxp.pk}/", {"estatus": estatus.value})

                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertIsInstance(resp.data["estatus"], list)
                cxp.refresh_from_db()
                self.assertEqual(cxp.estatus, CuentaPorPagar.EstatusCxP.CANCELADA)

    def test_account_of_draft_invoice_cannot_be_revived(self):
        # La misma puerta lateral con la factura en Borrador: la CxP sólo vuelve a
        # vivir cuando la factura se re-registra.
        for estatus in (
            CuentaPorPagar.EstatusCxP.PENDIENTE,
            CuentaPorPagar.EstatusCxP.PARCIAL,
            CuentaPorPagar.EstatusCxP.PAGADA,
        ):
            with self.subTest(estatus=estatus):
                _, factura, cxp = self._account("1000.00")
                invoice_url = f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/"
                account_url = f"{self.ACCOUNTS_URL}{cxp.pk}/"
                resp = self._patch(account_url, {"motivo": MOTIVO_PRUEBA, "estatus": CuentaPorPagar.EstatusCxP.CANCELADA.value})
                self.assertEqual(resp.status_code, 200, resp.data)
                resp = self._patch(invoice_url, {"estatus": "Borrador"})
                self.assertEqual(resp.status_code, 200, resp.data)

                resp = self._patch(account_url, {"estatus": estatus.value})

                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertIsInstance(resp.data["estatus"], list)
                cxp.refresh_from_db()
                self.assertEqual(cxp.estatus, CuentaPorPagar.EstatusCxP.CANCELADA)

                # La vía buena sigue abierta: re-registrar la factura la revive.
                resp = self._patch(invoice_url, {"estatus": "Registrada"})

                self.assertEqual(resp.status_code, 200, resp.data)
                cxp.refresh_from_db()
                self.assertEqual(cxp.estatus, CuentaPorPagar.EstatusCxP.PENDIENTE)

    def test_cancelled_account_of_cancelled_invoice_keeps_other_edits(self):
        _, _, cxp = self._cancel_account_and_invoice()

        resp = self._patch(
            f"{self.ACCOUNTS_URL}{cxp.pk}/",
            {"motivo": MOTIVO_PRUEBA, "estatus": CuentaPorPagar.EstatusCxP.CANCELADA.value, "observaciones": "nota"},
        )

        self.assertEqual(resp.status_code, 200, resp.data)
        cxp.refresh_from_db()
        self.assertEqual(
            (cxp.estatus, cxp.observaciones), (CuentaPorPagar.EstatusCxP.CANCELADA, "nota"),
        )

    def test_cancelled_account_of_registered_invoice_can_still_be_reactivated(self):
        _, _, cxp = self._account("1000.00")
        url = f"{self.ACCOUNTS_URL}{cxp.pk}/"
        resp = self._patch(url, {"motivo": MOTIVO_PRUEBA, "estatus": CuentaPorPagar.EstatusCxP.CANCELADA.value})
        self.assertEqual(resp.status_code, 200, resp.data)

        resp = self._patch(url, {"estatus": CuentaPorPagar.EstatusCxP.PENDIENTE.value})

        self.assertEqual(resp.status_code, 200, resp.data)
        cxp.refresh_from_db()
        self.assertEqual(cxp.estatus, CuentaPorPagar.EstatusCxP.PENDIENTE)

    # -- Aplicar un pago no revive la CxP -----------------------------------------

    def _post_pago(self, proveedor, cxp, importe, estatus=None):
        cuenta = self._crear_cuenta_bancaria(self.a["empresa"])
        payload = {
            "proveedor": proveedor.pk,
            "cuenta_bancaria": cuenta.pk,
            "total_pagado": importe,
            "pago_detalles": [{"cxp": cxp.pk, "importe_aplicado": importe}],
        }
        if estatus is not None:
            payload["estatus"] = estatus
        return self._client(self.a["usuario"]).post(PAGOS_URL, payload, format="json")

    def _cancel_account_and_move_invoice_to(self, cxp, factura, invoice_status):
        resp = self._patch(
            f"{self.ACCOUNTS_URL}{cxp.pk}/",
            {"motivo": MOTIVO_PRUEBA, "estatus": CuentaPorPagar.EstatusCxP.CANCELADA.value},
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        if invoice_status == "Cancelada":
            resp = self._cancelar_factura(factura)  # cancelar va por POST cancelar/ (#1356)
        else:
            resp = self._patch(f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/", {"estatus": invoice_status})
        self.assertEqual(resp.status_code, 200, resp.data)

    def _assert_account_still_cancelled(self, cxp, saldo, fecha_ultimo_pago=None):
        cxp.refresh_from_db()
        self.assertEqual(
            (cxp.estatus, cxp.saldo, cxp.fecha_ultimo_pago),
            (CuentaPorPagar.EstatusCxP.CANCELADA, Decimal(saldo), fecha_ultimo_pago),
        )

    def test_applied_payment_cannot_revive_account_of_unregistered_invoice(self):
        for invoice_status in ("Cancelada", "Borrador"):
            with self.subTest(invoice_status=invoice_status):
                proveedor, factura, cxp = self._account("1000.00")
                self._cancel_account_and_move_invoice_to(cxp, factura, invoice_status)
                pagos_antes = Pago.objects.count()

                resp = self._post_pago(proveedor, cxp, "400.00")

                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertIsInstance(resp.data["pago_detalles"], list)
                self._assert_account_still_cancelled(cxp, "1000.00")
                self.assertEqual(Pago.objects.count(), pagos_antes)

    def test_applying_a_draft_payment_cannot_revive_account_of_unregistered_invoice(self):
        # El pago en Borrador que sigue apuntando a la CxP cancelada: aplicarlo por
        # PATCH pasa por el mismo servicio.
        for invoice_status in ("Cancelada", "Borrador"):
            with self.subTest(invoice_status=invoice_status):
                proveedor, factura, cxp = self._account("1000.00")
                pago = self._pay(proveedor, cxp, "400.00", estatus=Pago.Estatus.BORRADOR.value)
                self._cancel_account_and_move_invoice_to(cxp, factura, invoice_status)

                resp = self._patch(f"{PAGOS_URL}{pago.pk}/", {"estatus": Pago.Estatus.APLICADO.value})

                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertIsInstance(resp.data["pago_detalles"], list)
                self._assert_account_still_cancelled(cxp, "1000.00")
                pago.refresh_from_db()
                self.assertEqual(pago.estatus, Pago.Estatus.BORRADOR)

    def test_payment_deleted_then_reapplied_cannot_revive_account(self):
        proveedor, factura, cxp = self._account("1000.00")
        pago = self._pay(proveedor, cxp, "400.00")
        resp = self._client(self.a["usuario"]).delete(f"{PAGOS_URL}{pago.pk}/?motivo=Prueba")
        self.assertEqual(resp.status_code, 204, resp.data)
        self._cancel_account_and_move_invoice_to(cxp, factura, "Cancelada")

        cxp.refresh_from_db()
        # El primer pago ya fijó la fecha, y cancelarlo no la limpia.
        fecha_primer_pago = cxp.fecha_ultimo_pago

        resp = self._post_pago(proveedor, cxp, "400.00")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["pago_detalles"], list)
        self._assert_account_still_cancelled(cxp, "1000.00", fecha_primer_pago)

    def test_payment_to_live_account_of_unregistered_invoice_is_rejected(self):
        # Estado que la API ya no permite (una CxP viva sólo cuelga de una factura
        # Registrada); se arma por ORM porque es justo el que el guard cierra.
        for invoice_status in (
            FacturaProveedor.FacturaProveedorStatus.BORRADOR,
            FacturaProveedor.FacturaProveedorStatus.CANCELADA,
        ):
            with self.subTest(invoice_status=invoice_status):
                proveedor, _, cxp = self._account("1000.00", estatus=invoice_status)
                pagos_antes = Pago.objects.count()

                resp = self._post_pago(proveedor, cxp, "400.00")

                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertIsInstance(resp.data["pago_detalles"], list)
                cxp.refresh_from_db()
                self.assertEqual(
                    (cxp.estatus, cxp.saldo, cxp.fecha_ultimo_pago),
                    (CuentaPorPagar.EstatusCxP.PENDIENTE, Decimal("1000.00"), None),
                )
                self.assertEqual(Pago.objects.count(), pagos_antes)

    def test_live_account_of_unregistered_invoice_cannot_move_to_another_live_status(self):
        # La misma regla compartida por el PATCH de la CxP: cancelarla sí se permite.
        proveedor, _, cxp = self._account(
            "1000.00", estatus=FacturaProveedor.FacturaProveedorStatus.BORRADOR,
        )
        url = f"{self.ACCOUNTS_URL}{cxp.pk}/"

        resp = self._patch(url, {"estatus": CuentaPorPagar.EstatusCxP.PARCIAL.value})

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["estatus"], list)
        cxp.refresh_from_db()
        self.assertEqual(cxp.estatus, CuentaPorPagar.EstatusCxP.PENDIENTE)

        resp = self._patch(url, {"motivo": MOTIVO_PRUEBA, "estatus": CuentaPorPagar.EstatusCxP.CANCELADA.value})

        self.assertEqual(resp.status_code, 200, resp.data)

    def test_payment_to_live_account_of_registered_invoice_still_applies(self):
        proveedor, _, cxp = self._account("1000.00")

        for importe, saldo, estatus in (
            ("400.00", "600.00", CuentaPorPagar.EstatusCxP.PARCIAL),
            ("600.00", "0.00", CuentaPorPagar.EstatusCxP.PAGADA),
        ):
            with self.subTest(importe=importe):
                resp = self._post_pago(proveedor, cxp, importe)

                self.assertEqual(resp.status_code, 201, resp.data)
                cxp.refresh_from_db()
                self.assertEqual((cxp.saldo, cxp.estatus), (Decimal(saldo), estatus))

    def test_live_account_still_holds_its_invoice(self):
        _, factura, cxp = self._account("1000.00")
        url = f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/"

        for estatus in (
            CuentaPorPagar.EstatusCxP.PENDIENTE,
            CuentaPorPagar.EstatusCxP.PARCIAL,
            CuentaPorPagar.EstatusCxP.PAGADA,
        ):
            with self.subTest(estatus=estatus):
                CuentaPorPagar.objects.filter(pk=cxp.pk).update(estatus=estatus)

                resp = self._patch(url, {"total": "999.00"})

                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertIsInstance(resp.data["total"], list)

        factura.refresh_from_db()
        self.assertEqual(factura.total, Decimal("1000.00"))

    def test_invoice_whose_account_has_applied_payment_rejects_total_change(self):
        proveedor, factura, cxp = self._account("1000.00")
        self._pay(proveedor, cxp, "400.00")

        resp = self._patch(f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/", {"total": "400.00"})

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["total"], list)
        factura.refresh_from_db()
        self.assertEqual(factura.total, Decimal("1000.00"))

    def test_invoice_with_account_cannot_leave_registration(self):
        _, factura, cxp = self._account("1000.00")
        url = f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/"

        resp = self._patch(url, {"estatus": FacturaProveedor.FacturaProveedorStatus.BORRADOR.value})
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["estatus"], list)
        # Cancelar ya no va por PATCH (#1356): el 400 manda a POST cancelar/.
        resp = self._patch(url, {"estatus": FacturaProveedor.FacturaProveedorStatus.CANCELADA.value})
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("POST cancelar/", str(resp.data["estatus"]))

        # Si la petición trae varios cambios bloqueados, se reportan todos.
        resp = self._patch(url, {"estatus": "Borrador", "total": "999.00"})
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["estatus"], list)
        self.assertIsInstance(resp.data["total"], list)

        factura.refresh_from_db()
        self.assertEqual((factura.estatus, factura.total), ("Registrada", Decimal("1000.00")))
        cxp.refresh_from_db()
        self.assertEqual((cxp.total, cxp.saldo), (Decimal("1000.00"), Decimal("1000.00")))
        self.assertEqual(cxp.estatus, CuentaPorPagar.EstatusCxP.PENDIENTE)

    def test_invoice_with_account_keeps_free_fields_and_current_values_editable(self):
        proveedor, factura, _ = self._account("1000.00")

        # total, proveedor y estatus reenviados con su valor vigente no cuentan como
        # cambio; "1000" y "1000.00" son el mismo importe.
        resp = self._patch(f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/", {
            "folio": "FP-001", "observaciones": "corregida", "fecha_vencimiento": "2026-12-31",
            "total": "1000", "proveedor": proveedor.pk, "estatus": "Registrada",
            "moneda": self.moneda.pk,
        })

        self.assertEqual(resp.status_code, 200, resp.data)
        factura.refresh_from_db()
        self.assertEqual(
            (factura.folio, factura.observaciones, factura.fecha_vencimiento),
            ("FP-001", "corregida", date(2026, 12, 31)),
        )
        self.assertEqual(CuentaPorPagar.objects.filter(factura_proveedor=factura).count(), 1)

    def test_invoice_without_account_stays_fully_editable(self):
        # Registrada y sin CxP, como las facturas anteriores a EC-133.
        _, factura = self._invoice("1000.00")
        other_proveedor, _, _, _ = self._purchase_documents()
        url = f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/"

        otra_moneda = Moneda.objects.create(codigo_iso="USD", nombre="Dolar")
        # Proveedor y moneda siguen siendo los de la OC (verificación de Compras, 11 dic):
        # se corrige la OC y la factura la sigue; sin CxP, nada la retiene.
        OrdenCompra.objects.filter(pk=factura.oc_id).update(proveedor=other_proveedor, moneda=otra_moneda)

        for data in (
            {"total": "999.00"},
            {"proveedor": other_proveedor.pk},
            {"moneda": otra_moneda.pk},
            {"estatus": "Borrador"},
        ):
            with self.subTest(data=data):
                resp = self._patch(url, data)
                self.assertEqual(resp.status_code, 200, resp.data)
        # Cancelar ya no va por PATCH (#1356): el 400 manda a POST cancelar/.
        resp = self._patch(url, {"estatus": "Cancelada"})
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("POST cancelar/", str(resp.data["estatus"]))
        resp = self._cancelar_factura(factura)
        self.assertEqual(resp.status_code, 200, resp.data)

        factura.refresh_from_db()
        self.assertEqual(
            (factura.total, factura.proveedor_id, factura.moneda_id, factura.estatus),
            (Decimal("999.00"), other_proveedor.pk, otra_moneda.pk, "Cancelada"),
        )
        self.assertFalse(CuentaPorPagar.objects.exists())

    def test_registering_invoice_that_already_has_account_is_allowed(self):
        # Entrar a Registrada no es un cambio bloqueado: la generación devuelve la
        # CxP existente sin crear otra.
        _, factura, cxp = self._account(
            "1000.00", estatus=FacturaProveedor.FacturaProveedorStatus.BORRADOR,
        )

        resp = self._patch(f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/", {"estatus": "Registrada"})

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(
            list(CuentaPorPagar.objects.filter(factura_proveedor=factura).values_list("pk", flat=True)),
            [cxp.pk],
        )

    def test_invoice_guard_compares_against_the_locked_row(self):
        # get_object() carga la factura antes del lock. Aquí la petición la leyó con
        # total 999 y, antes de bloquearla, otra la retotalizó a 1000 y la registró.
        # Contra la instancia vieja "999" no sería un cambio; contra la fila
        # releída bajo el lock sí lo es. SQLite ignora select_for_update: se ejerce
        # la relectura, no la espera real del bloqueo.
        _, factura, _ = self._account("1000.00")
        stale = FacturaProveedor.objects.get(pk=factura.pk)
        stale.total = Decimal("999.00")

        with patch.object(FacturaProveedorViewSet, "get_object", return_value=stale):
            resp = self._patch(f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/", {"total": "999.00"})

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["total"], list)
        factura.refresh_from_db()
        self.assertEqual(factura.total, Decimal("1000.00"))

    # -- Borrado ----------------------------------------------------------------

    def test_deleting_account_with_applied_payment_is_rejected(self):
        proveedor, _, cxp = self._account("1000.00")
        self._pay(proveedor, cxp, "400.00")

        resp = self._client(self.a["usuario"]).delete(f"{self.ACCOUNTS_URL}{cxp.pk}/?motivo=Prueba")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data, list)
        self.assertTrue(CuentaPorPagar.objects.filter(pk=cxp.pk).exists())
        self.assertEqual(PagoDetalle.objects.filter(cxp=cxp).count(), 1)

    def test_deleting_account_without_applied_payment_is_allowed(self):
        _, _, cxp = self._account()

        resp = self._client(self.a["usuario"]).delete(f"{self.ACCOUNTS_URL}{cxp.pk}/?motivo=Prueba")

        self.assertEqual(resp.status_code, 204)
        self.assertFalse(CuentaPorPagar.objects.filter(pk=cxp.pk).exists())

    def test_deleting_invoice_whose_account_has_applied_payment_is_rejected(self):
        proveedor, factura, cxp = self._account("1000.00")
        self._pay(proveedor, cxp, "400.00")

        # Una Registrada no se borra (#1356), y cancelarla con un pago aplicado tampoco procede.
        resp = self._client(self.a["usuario"]).delete(f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/")
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("POST cancelar/", str(resp.data["estatus"]))
        resp = self._cancelar_factura(factura)

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("pagos aplicados", str(resp.data))
        self.assertTrue(FacturaProveedor.objects.filter(pk=factura.pk).exists())
        self.assertTrue(CuentaPorPagar.objects.filter(pk=cxp.pk).exists())
        self.assertEqual(PagoDetalle.objects.filter(cxp=cxp).count(), 1)

    def test_cancelling_invoice_without_applied_payment_cancels_its_account(self):
        # Desde #1356 una Registrada no se borra: se cancela, y su CxP con el mismo motivo (#1399).
        _, factura, cxp = self._account()

        resp = self._client(self.a["usuario"]).delete(f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/")
        self.assertEqual(resp.status_code, 400, resp.data)
        resp = self._cancelar_factura(factura)

        self.assertEqual(resp.status_code, 200, resp.data)
        factura.refresh_from_db()
        cxp.refresh_from_db()
        self.assertEqual(factura.estatus, FacturaProveedor.FacturaProveedorStatus.CANCELADA)
        self.assertEqual((cxp.estatus, cxp.motivo_cancelacion), (CuentaPorPagar.EstatusCxP.CANCELADA, MOTIVO_PRUEBA))

    def _cancelled_payment(self):
        proveedor, factura, cxp = self._account("1000.00")
        pago = self._pay(proveedor, cxp, "400.00")
        resp = self._client(self.a["usuario"]).post(f"{PAGOS_URL}{pago.pk}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        return factura, cxp, pago

    def test_cancelling_invoice_with_cancelled_payment_cancels_both_documents(self):
        factura, cxp, pago = self._cancelled_payment()

        resp = self._cancelar_factura(factura)  # una Registrada no se borra (#1356)

        self.assertEqual(resp.status_code, 200, resp.data)
        factura.refresh_from_db()
        cxp.refresh_from_db()
        self.assertEqual(factura.estatus, FacturaProveedor.FacturaProveedorStatus.CANCELADA)
        self.assertEqual(cxp.estatus, CuentaPorPagar.EstatusCxP.CANCELADA)
        self.assertTrue(pago.pago_detalles.filter(cxp=cxp).exists())

    def test_deleting_account_with_cancelled_payment_cancels_instead_of_deleting(self):
        _, cxp, pago = self._cancelled_payment()

        resp = self._client(self.a["usuario"]).delete(f"{self.ACCOUNTS_URL}{cxp.pk}/?motivo=Prueba")

        self.assertEqual(resp.status_code, 204)
        cxp.refresh_from_db()
        self.assertEqual(cxp.estatus, CuentaPorPagar.EstatusCxP.CANCELADA)
        self.assertTrue(pago.pago_detalles.filter(cxp=cxp).exists())

    # -- F0: transiciones de estatus del pago --------------------------------

    def _saldo_banco(self, pago):
        pago.cuenta_bancaria.refresh_from_db()
        return pago.cuenta_bancaria.saldo_actual

    def test_patch_a_cancelado_revierte_saldos_y_banco_del_pago(self):
        proveedor, _, cxp = self._account("1000.00")
        pago = self._pay(proveedor, cxp, "400.00")
        saldo_banco_aplicado = self._saldo_banco(pago)

        resp = self._patch(f"{PAGOS_URL}{pago.pk}/", {"estatus": Pago.Estatus.CANCELADO.value, "motivo": MOTIVO_PRUEBA})

        self.assertEqual(resp.status_code, 200, resp.data)
        pago.refresh_from_db()
        cxp.refresh_from_db()
        self.assertEqual(pago.estatus, Pago.Estatus.CANCELADO)
        self.assertEqual(cxp.saldo, Decimal("1000.00"))
        self.assertEqual(self._saldo_banco(pago), saldo_banco_aplicado + Decimal("400.00"))
        self.assertEqual(
            pago.movimientos_bancarios.get().estatus, MovimientoBancario.Estatus.CANCELADO
        )

    def test_pago_aplicado_no_puede_regresar_a_borrador(self):
        proveedor, _, cxp = self._account("1000.00")
        pago = self._pay(proveedor, cxp, "400.00")

        resp = self._patch(f"{PAGOS_URL}{pago.pk}/", {"estatus": Pago.Estatus.BORRADOR.value})

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("estatus", resp.data)
        pago.refresh_from_db()
        cxp.refresh_from_db()
        self.assertEqual(pago.estatus, Pago.Estatus.APLICADO)
        self.assertEqual(cxp.saldo, Decimal("600.00"))

    def test_cancelar_un_pago_en_borrador_no_toca_saldos_ni_banco(self):
        proveedor, _, cxp = self._account("1000.00")
        pago = self._pay(proveedor, cxp, "400.00", estatus=Pago.Estatus.BORRADOR.value)
        saldo_banco = self._saldo_banco(pago)

        resp = self._client(self.a["usuario"]).post(f"{PAGOS_URL}{pago.pk}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        pago.refresh_from_db()
        cxp.refresh_from_db()
        self.assertEqual(pago.estatus, Pago.Estatus.CANCELADO)
        self.assertEqual(cxp.saldo, Decimal("1000.00"))
        self.assertEqual(self._saldo_banco(pago), saldo_banco)

    def test_borrar_un_pago_aplicado_lo_cancela_y_sigue_visible(self):
        proveedor, _, cxp = self._account("1000.00")
        pago = self._pay(proveedor, cxp, "400.00")

        resp = self._client(self.a["usuario"]).delete(f"{PAGOS_URL}{pago.pk}/?motivo=Prueba")

        self.assertEqual(resp.status_code, 204)
        pago.refresh_from_db()
        cxp.refresh_from_db()
        self.assertEqual(pago.estatus, Pago.Estatus.CANCELADO)
        # #1396: queda Cancelado y visible, con su motivo, igual que con ``POST cancelar/``.
        self.assertTrue(pago.activo)
        self.assertEqual(pago.motivo_cancelacion, "Prueba")
        self.assertEqual(cxp.saldo, Decimal("1000.00"))
        detalle = self._client(self.a["usuario"]).get(f"{PAGOS_URL}{pago.pk}/")
        self.assertEqual((detalle.status_code, detalle.data["estatus"]), (200, Pago.Estatus.CANCELADO))

    # -- Migración 0013 ---------------------------------------------------------

    def test_migration_remaps_vencida_by_balance_and_is_a_noop_without_rows(self):
        migration = importlib.import_module(self.MIGRATION)
        _, _, paid = self._account("100.00")
        _, _, pending = self._account("100.00")
        _, _, partial = self._account("100.00")
        CuentaPorPagar.objects.filter(pk=paid.pk).update(saldo=Decimal("0.00"), estatus="Vencida")
        CuentaPorPagar.objects.filter(pk=pending.pk).update(estatus="Vencida")
        CuentaPorPagar.objects.filter(pk=partial.pk).update(saldo=Decimal("40.00"), estatus="Vencida")

        with patch("builtins.print") as printed:
            migration.remap_vencida_by_balance(django_apps, None)
            # La segunda pasada ya no encuentra filas: no imprime ni cambia nada.
            migration.remap_vencida_by_balance(django_apps, None)

        statuses = dict(CuentaPorPagar.objects.values_list("pk", "estatus"))
        self.assertEqual(statuses[paid.pk], "Pagada")
        self.assertEqual(statuses[pending.pk], "Pendiente")
        self.assertEqual(statuses[partial.pk], "Parcial")
        self.assertEqual(printed.call_count, 3)

    def test_migration_stops_on_duplicate_invoices_without_deleting(self):
        migration = importlib.import_module(self.MIGRATION)
        # Sin duplicados es un no-op.
        migration.fail_on_duplicate_invoices(django_apps, None)

        model = MagicMock()
        model.objects.values.return_value.annotate.return_value.filter.return_value = [
            {"factura_proveedor_id": 7, "accounts": 2},
        ]
        fake_apps = MagicMock()
        fake_apps.get_model.return_value = model

        with self.assertRaises(RuntimeError) as ctx:
            migration.fail_on_duplicate_invoices(fake_apps, None)

        self.assertIn("[7]", str(ctx.exception))
        self.assertFalse(any("delete" in str(call) for call in model.mock_calls))

    # -- Vencimiento en el alta manual ------------------------------------------

    def test_manual_create_copies_invoice_due_date_when_absent(self):
        proveedor, factura = self._invoice("300.00", fecha_vencimiento=date(2026, 12, 15))

        resp = self._post_account({
            "proveedor": proveedor.pk, "factura_proveedor": factura.pk, "total": "300.00",
        })

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data["fecha_vencimiento"], "2026-12-15")
        cxp = CuentaPorPagar.objects.get(factura_proveedor=factura)
        self.assertEqual(cxp.fecha_vencimiento, date(2026, 12, 15))

    def test_manual_create_keeps_client_due_date(self):
        proveedor, factura = self._invoice("300.00", fecha_vencimiento=date(2026, 12, 15))

        resp = self._post_account({
            "proveedor": proveedor.pk, "factura_proveedor": factura.pk, "total": "300.00",
            "fecha_vencimiento": "2027-01-31",
        })

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data["fecha_vencimiento"], "2027-01-31")

    def test_manual_create_explicit_null_due_date_falls_back_to_invoice(self):
        # Un null explícito cuenta como ausente: un campo de fecha vacío en el
        # formulario no debe dejar la CxP sin vencimiento.
        proveedor, factura = self._invoice("300.00", fecha_vencimiento=date(2026, 12, 15))

        resp = self._post_account({
            "proveedor": proveedor.pk, "factura_proveedor": factura.pk, "total": "300.00",
            "fecha_vencimiento": None,
        })

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data["fecha_vencimiento"], "2026-12-15")

    def test_manual_create_without_due_date_anywhere_stays_null(self):
        proveedor, factura = self._invoice("300.00", fecha_vencimiento=None)

        resp = self._post_account({
            "proveedor": proveedor.pk, "factura_proveedor": factura.pk, "total": "300.00",
        })

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertIsNone(resp.data["fecha_vencimiento"])

    # -- Re-apuntar la CxP a otra factura o proveedor ----------------------------

    def _aligned_invoice_for(self, proveedor, total,
                             estatus=FacturaProveedor.FacturaProveedorStatus.REGISTRADA,
                             moneda=None):
        # Factura sin CxP del mismo proveedor y total: el cruce contra la factura
        # pasa, así que sólo el candado puede frenar el cambio.
        _, oc, recepcion, _ = self._purchase_documents()
        return FacturaProveedor.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], proveedor=proveedor,
            oc=oc, recepcion=recepcion, moneda=moneda or self.moneda, total=Decimal(total),
            estatus=estatus,
        )

    def test_moving_paid_account_to_another_invoice_is_frozen(self):
        proveedor, factura, cxp = self._account("1000.00")
        self._pay(proveedor, cxp, "400.00")
        target = self._aligned_invoice_for(proveedor, "1000.00")

        resp = self._patch(f"{self.ACCOUNTS_URL}{cxp.pk}/", {"factura_proveedor": target.pk})

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["factura_proveedor"], list)
        cxp.refresh_from_db()
        self.assertEqual(cxp.factura_proveedor_id, factura.pk)

    def test_changing_paid_account_proveedor_is_frozen_even_if_aligned(self):
        proveedor, factura, cxp = self._account("1000.00")
        self._pay(proveedor, cxp, "400.00")
        other_proveedor, _, _, _ = self._purchase_documents()
        # La factura ya dice el otro proveedor: el cruce pasa y sólo queda el candado.
        FacturaProveedor.objects.filter(pk=factura.pk).update(proveedor=other_proveedor)

        resp = self._patch(f"{self.ACCOUNTS_URL}{cxp.pk}/", {"proveedor": other_proveedor.pk})

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("pagos aplicados", str(resp.data["proveedor"]))
        cxp.refresh_from_db()
        self.assertEqual(cxp.proveedor_id, proveedor.pk)

    def test_unpaid_account_cannot_be_patched_out_of_alignment(self):
        _, factura, cxp = self._account("1000.00")
        other_proveedor, _, _, _ = self._purchase_documents()
        url = f"{self.ACCOUNTS_URL}{cxp.pk}/"

        for data, field in (
            ({"proveedor": other_proveedor.pk}, "proveedor"),
            ({"total": "9999.00", "saldo": "9999.00"}, "total"),
        ):
            with self.subTest(field=field):
                resp = self._patch(url, data)
                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertIsInstance(resp.data[field], list)

        foreign_invoice = self._aligned_invoice_for(other_proveedor, "1000.00")
        resp = self._patch(url, {"factura_proveedor": foreign_invoice.pk})
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["proveedor"], list)

        cxp.refresh_from_db()
        self.assertEqual(cxp.factura_proveedor_id, factura.pk)
        self.assertEqual((cxp.total, cxp.saldo), (Decimal("1000.00"), Decimal("1000.00")))

    def test_moving_account_to_unregistered_invoice_is_rejected(self):
        # Misma regla que el alta manual, ahora al re-apuntar una CxP existente.
        proveedor, factura, cxp = self._account("1000.00")

        for estatus in (
            FacturaProveedor.FacturaProveedorStatus.BORRADOR,
            FacturaProveedor.FacturaProveedorStatus.CANCELADA,
        ):
            with self.subTest(estatus=estatus):
                target = self._aligned_invoice_for(proveedor, "1000.00", estatus=estatus)

                resp = self._patch(
                    f"{self.ACCOUNTS_URL}{cxp.pk}/", {"factura_proveedor": target.pk},
                )

                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertIsInstance(resp.data["factura_proveedor"], list)

        cxp.refresh_from_db()
        self.assertEqual(cxp.factura_proveedor_id, factura.pk)

    def test_moving_account_to_invoice_of_another_moneda_is_rejected(self):
        # La CxP no guarda moneda: la lee de su factura. Moverla a una factura de
        # otra moneda la redenominaría dejando los importes igual.
        proveedor, factura, cxp = self._account("1000.00")
        otra_moneda = Moneda.objects.create(codigo_iso="USD", nombre="Dolar")
        target = self._aligned_invoice_for(proveedor, "1000.00", moneda=otra_moneda)

        resp = self._patch(f"{self.ACCOUNTS_URL}{cxp.pk}/", {"factura_proveedor": target.pk})

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["moneda"], list)
        cxp.refresh_from_db()
        self.assertEqual(cxp.factura_proveedor_id, factura.pk)

    def test_manual_create_when_invoice_changes_before_lock_is_a_400(self):
        # Hasta que la CxP existe, nada congela la factura: entre la validación y el
        # lock otra petición pudo retotalizarla. El cruce se repite con la fila
        # bloqueada. SQLite ignora select_for_update: se ejerce la relectura, no la
        # espera real del bloqueo.
        proveedor, factura = self._invoice("300.00")
        original_validate = CuentaPorPagarSerializer.validate

        def validate_then_retotal_invoice(serializer, attrs):
            attrs = original_validate(serializer, attrs)
            FacturaProveedor.objects.filter(pk=factura.pk).update(total=Decimal("5000.00"))
            return attrs

        with patch.object(CuentaPorPagarSerializer, "validate", validate_then_retotal_invoice):
            resp = self._post_account({
                "proveedor": proveedor.pk, "factura_proveedor": factura.pk, "total": "300.00",
            })

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["total"], list)
        self.assertFalse(CuentaPorPagar.objects.exists())

    def test_manual_create_against_an_unchanged_invoice_still_succeeds(self):
        proveedor, factura = self._invoice("300.00")

        resp = self._post_account({
            "proveedor": proveedor.pk, "factura_proveedor": factura.pk, "total": "300.00",
        })

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(CuentaPorPagar.objects.get().factura_proveedor_id, factura.pk)

    def test_moving_account_when_target_changes_before_lock_is_a_400(self):
        # Mismo hueco que el alta, al re-apuntar: la factura destino todavía no tiene
        # CxP, así que nada la congela entre la validación y el lock.
        proveedor, factura, cxp = self._account("1000.00")
        target = self._aligned_invoice_for(proveedor, "1000.00")
        original_validate = CuentaPorPagarSerializer.validate

        def validate_then_retotal_target(serializer, attrs):
            attrs = original_validate(serializer, attrs)
            FacturaProveedor.objects.filter(pk=target.pk).update(total=Decimal("5000.00"))
            return attrs

        with patch.object(CuentaPorPagarSerializer, "validate", validate_then_retotal_target):
            resp = self._patch(f"{self.ACCOUNTS_URL}{cxp.pk}/", {"factura_proveedor": target.pk})

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["total"], list)
        cxp.refresh_from_db()
        self.assertEqual(cxp.factura_proveedor_id, factura.pk)

    def test_moving_account_when_target_leaves_registration_before_lock_is_a_400(self):
        # La validación ve la factura destino Registrada y, antes del lock, otra
        # petición la regresa a Borrador. Se vuelve a comprobar con la fila
        # bloqueada. SQLite ignora select_for_update: se ejerce la relectura, no la
        # espera real del bloqueo.
        proveedor, factura, cxp = self._account("1000.00")
        target = self._aligned_invoice_for(proveedor, "1000.00")
        original_validate = CuentaPorPagarSerializer.validate

        def validate_then_unregister_target(serializer, attrs):
            attrs = original_validate(serializer, attrs)
            FacturaProveedor.objects.filter(pk=target.pk).update(
                estatus=FacturaProveedor.FacturaProveedorStatus.BORRADOR,
            )
            return attrs

        with patch.object(CuentaPorPagarSerializer, "validate", validate_then_unregister_target):
            resp = self._patch(f"{self.ACCOUNTS_URL}{cxp.pk}/", {"factura_proveedor": target.pk})

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["factura_proveedor"], list)
        cxp.refresh_from_db()
        self.assertEqual(cxp.factura_proveedor_id, factura.pk)

    def test_unpaid_account_can_move_to_an_aligned_invoice(self):
        proveedor, _, cxp = self._account("1000.00")
        target = self._aligned_invoice_for(proveedor, "1000.00")

        resp = self._patch(f"{self.ACCOUNTS_URL}{cxp.pk}/", {"factura_proveedor": target.pk})

        self.assertEqual(resp.status_code, 200, resp.data)
        cxp.refresh_from_db()
        self.assertEqual(cxp.factura_proveedor_id, target.pk)

    def test_resending_unchanged_values_on_misaligned_account_is_allowed(self):
        # Una CxP ya desalineada (la factura cambió de total tras registrarse) sigue
        # editable en lo que no la ata a la factura.
        proveedor, factura, cxp = self._account("1000.00")
        FacturaProveedor.objects.filter(pk=factura.pk).update(total=Decimal("999.00"))

        resp = self._patch(f"{self.ACCOUNTS_URL}{cxp.pk}/", {
            "proveedor": proveedor.pk, "factura_proveedor": factura.pk,
            "total": "1000.00", "observaciones": "sin cambios de fondo",
        })

        self.assertEqual(resp.status_code, 200, resp.data)

    # -- Factura bloqueada en el alta manual -------------------------------------

    def test_manual_create_when_invoice_vanishes_before_lock_is_a_400(self):
        # El lock de la factura cierra la carrera con su borrado. SQLite ignora
        # select_for_update, así que aquí sólo se ejerce la rama en la que la
        # factura ya no existe al bloquearla; el orden de bloqueo real sólo se
        # puede comprobar en Postgres.
        proveedor, factura = self._invoice("300.00")
        original_validate = CuentaPorPagarSerializer.validate

        def validate_then_delete_invoice(serializer, attrs):
            attrs = original_validate(serializer, attrs)
            FacturaProveedor.objects.filter(pk=factura.pk).delete()
            return attrs

        with patch.object(CuentaPorPagarSerializer, "validate", validate_then_delete_invoice):
            resp = self._post_account({
                "proveedor": proveedor.pk, "factura_proveedor": factura.pk, "total": "300.00",
            })

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["factura_proveedor"], list)
        self.assertFalse(CuentaPorPagar.objects.exists())

    def test_manual_create_when_invoice_leaves_registration_before_lock_is_a_400(self):
        # La validación ve la factura Registrada y, antes del lock, otra petición la
        # regresa a Borrador (sin CxP todavía, nada se lo impide). El estatus se
        # vuelve a comprobar con la factura bloqueada. SQLite ignora
        # select_for_update: se ejerce la relectura, no la espera real del bloqueo.
        proveedor, factura = self._invoice("300.00")
        original_validate = CuentaPorPagarSerializer.validate

        def validate_then_unregister_invoice(serializer, attrs):
            attrs = original_validate(serializer, attrs)
            FacturaProveedor.objects.filter(pk=factura.pk).update(
                estatus=FacturaProveedor.FacturaProveedorStatus.BORRADOR,
            )
            return attrs

        with patch.object(CuentaPorPagarSerializer, "validate", validate_then_unregister_invoice):
            resp = self._post_account({
                "proveedor": proveedor.pk, "factura_proveedor": factura.pk, "total": "300.00",
            })

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["factura_proveedor"], list)
        self.assertFalse(CuentaPorPagar.objects.exists())

    # -- Filas borradas entre get_object() y el lock -----------------------------

    def test_patching_invoice_deleted_before_lock_is_404(self):
        _, factura = self._invoice("500.00")
        stale = FacturaProveedor.objects.get(pk=factura.pk)
        FacturaProveedor.objects.filter(pk=factura.pk).delete()

        with patch.object(FacturaProveedorViewSet, "get_object", return_value=stale):
            resp = self._patch(f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/", {"observaciones": "x"})

        self.assertEqual(resp.status_code, 404)
        # Sin el NotFound, save() habría reinsertado la factura con el mismo pk.
        self.assertFalse(FacturaProveedor.objects.filter(pk=factura.pk).exists())

    def test_deleting_invoice_deleted_before_lock_is_404(self):
        _, factura = self._invoice("500.00")
        stale = FacturaProveedor.objects.get(pk=factura.pk)
        FacturaProveedor.objects.filter(pk=factura.pk).delete()

        with patch.object(FacturaProveedorViewSet, "get_object", return_value=stale):
            resp = self._client(self.a["usuario"]).delete(f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/")

        self.assertEqual(resp.status_code, 404)

    def test_patching_account_deleted_before_lock_is_404(self):
        _, _, cxp = self._account()
        stale = CuentaPorPagar.objects.get(pk=cxp.pk)
        CuentaPorPagar.objects.filter(pk=cxp.pk).delete()

        with patch.object(CuentaPorPagarViewSet, "get_object", return_value=stale):
            resp = self._patch(f"{self.ACCOUNTS_URL}{cxp.pk}/", {"observaciones": "x"})

        self.assertEqual(resp.status_code, 404)
        self.assertFalse(CuentaPorPagar.objects.filter(pk=cxp.pk).exists())

    # -- IntegrityError en la edición --------------------------------------------

    def test_update_duplicate_race_is_a_400(self):
        proveedor, factura, cxp = self._account("1000.00")
        target = self._aligned_invoice_for(proveedor, "1000.00")
        CuentaPorPagar.objects.create(
            empresa=self.a["empresa"], proveedor=proveedor, factura_proveedor=target,
            total=Decimal("1000.00"), saldo=Decimal("1000.00"),
        )

        with patch.object(CuentaPorPagarSerializer, "_validate_single_account_per_invoice"):
            resp = self._patch(f"{self.ACCOUNTS_URL}{cxp.pk}/", {"factura_proveedor": target.pk})

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["factura_proveedor"], list)
        cxp.refresh_from_db()
        self.assertEqual(cxp.factura_proveedor_id, factura.pk)

    def test_unrelated_integrity_error_on_update_is_not_disguised_as_duplicate(self):
        _, _, cxp = self._account()

        with patch.object(
            CuentaPorPagarSerializer, "update", side_effect=IntegrityError("otra restricción")
        ):
            with self.assertRaises(IntegrityError):
                self._patch(f"{self.ACCOUNTS_URL}{cxp.pk}/", {"observaciones": "x"})

    # -- Esquema OpenAPI ----------------------------------------------------------

    def test_openapi_request_schemas_match_runtime_writability(self):
        schema = SchemaGenerator().get_schema(request=None, public=True)
        components = schema["components"]["schemas"]
        create_fields = components["CuentaPorPagarCreateRequest"]["properties"]
        update_fields = components["CuentaPorPagarRequest"]["properties"]
        patch_fields = components["PatchedCuentaPorPagarRequest"]["properties"]

        for field in ("saldo", "estatus"):
            with self.subTest(field=field):
                self.assertNotIn(field, create_fields)
                self.assertIn(field, update_fields)
                self.assertIn(field, patch_fields)

    def test_sin_cancelar_fin_pagos_no_cancela_cxp_pago_ni_factura(self):
        # #1356/#1423: además de ``E-FIN-FACTURAS``, cancelar exige ``CANCELAR-FIN-PAGOS``.
        _, factura, cxp = self._account("1000.00")
        proveedor, _, cxp_pagada = self._account("500.00")
        pago = self._pay(proveedor, cxp_pagada, "100.00")
        antes = (cxp.estatus, factura.estatus, pago.estatus)
        client = self._client(self._usuario_sin_cancelar())
        for nombre, llamar in (
            ("cxp", lambda: client.patch(f"{self.ACCOUNTS_URL}{cxp.pk}/", {
                "estatus": CuentaPorPagar.EstatusCxP.CANCELADA.value, "motivo": MOTIVO_PRUEBA}, format="json")),
            ("factura", lambda: client.post(
                f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")),
            ("pago", lambda: client.post(f"{PAGOS_URL}{pago.pk}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")),
            ("pago-delete", lambda: client.delete(f"{PAGOS_URL}{pago.pk}/?motivo=Prueba")),
        ):
            with self.subTest(nombre):
                self._assert_403_sin_cancelar(llamar(), "CANCELAR-FIN-PAGOS")
        cxp.refresh_from_db()
        factura.refresh_from_db()
        pago.refresh_from_db()
        self.assertEqual((cxp.estatus, factura.estatus, pago.estatus), antes)


class ConcurrencyConflictMappingTests(FinanzasBase):
    """Choques con otra transacción: 409, nunca un 500 sin mapear.

    Qué cubre esta suite y qué no. SQLite ignora ``select_for_update`` (con o sin
    NOWAIT), así que aquí no se pueden reproducir ni la contención real de un
    bloqueo NOWAIT (55P03) ni un deadlock real (40P01). Se prueba lo alcanzable:

    - que el guard de borrado pide sus bloqueos con ``nowait=True``;
    - que traduce el 55P03 del driver a ``ConcurrentOperationError`` y deja pasar
      cualquier otro error de base de datos;
    - que la frontera HTTP de finanzas convierte 40P01 y 55P03 en 409 y no enmascara
      los demás ``OperationalError``.

    El comportamiento real bajo contención (que el NOWAIT de verdad no espere y que
    Postgres aborte el deadlock con 40P01) sólo se puede verificar en Postgres.
    """

    ACCOUNTS_URL = "/api/v1/finanzas/cuentas-por-pagar/"
    GUARD_MODULE = "finanzas.services.cuenta_por_pagar_service"

    @staticmethod
    def _driver_error(sqlstate):
        # Django relanza el error del driver ``from`` el original: el SQLSTATE queda
        # en ``__cause__``, como con psycopg.
        cause = Exception("error del driver")
        cause.sqlstate = sqlstate
        error = OperationalError("error de base de datos")
        error.__cause__ = cause
        return error

    def _account(self):
        proveedor, _, _, _, _, _, factura = self._crear_oc_recepcion_y_factura_proveedor(
            self.a["empresa"], self.a["sucursal"], self.a["usuario"],
        )
        return CuentaPorPagar.objects.create(
            empresa=self.a["empresa"], proveedor=proveedor, factura_proveedor=factura,
            total=Decimal("100.00"), saldo=Decimal("100.00"),
        )

    def _delete_account(self, cxp):
        return self._client(self.a["usuario"]).delete(f"{self.ACCOUNTS_URL}{cxp.pk}/?motivo=Prueba")

    def _guard_lock_mocks(self, failing, sqlstate):
        # Sustituye los modelos que usa el guard: la consulta de bloqueo de
        # ``failing`` lanza el error del driver y la otra devuelve filas vacías.
        payment_lines, accounts = MagicMock(), MagicMock()
        for mock, name in ((payment_lines, "lines"), (accounts, "accounts")):
            locked = mock.objects.select_for_update.return_value.filter.return_value.only.return_value
            if name == failing:
                locked.__iter__.side_effect = self._driver_error(sqlstate)
            else:
                locked.__iter__.return_value = iter([])
        return payment_lines, accounts

    # -- Frontera HTTP (C) --------------------------------------------------------

    def test_deadlock_and_lock_contention_map_to_409(self):
        cxp = self._account()

        for sqlstate in ("40P01", "55P03"):
            with self.subTest(sqlstate=sqlstate):
                with patch.object(
                    CuentaPorPagarViewSet, "perform_destroy", side_effect=self._driver_error(sqlstate)
                ):
                    resp = self._delete_account(cxp)

                self.assertEqual(resp.status_code, 409, resp.data)
                self.assertEqual(resp.data, [CONCURRENT_OPERATION_MESSAGE])
                self.assertEqual(resp["X-Error-Code"], "operacion_concurrente")  # #1639

    def test_other_database_errors_are_not_masked(self):
        cxp = self._account()

        with patch.object(
            CuentaPorPagarViewSet, "perform_destroy", side_effect=self._driver_error("08006")
        ):
            with self.assertRaises(OperationalError):
                self._delete_account(cxp)

    def test_concurrent_operation_error_maps_to_409_with_its_message(self):
        cxp = self._account()

        with patch.object(
            CuentaPorPagarViewSet, "perform_destroy",
            side_effect=ConcurrentOperationError("mensaje del servicio"),
        ):
            resp = self._delete_account(cxp)

        self.assertEqual(resp.status_code, 409, resp.data)
        self.assertEqual(resp.data, ["mensaje del servicio"])
        self.assertEqual(resp["X-Error-Code"], "operacion_concurrente")  # #1639

    # -- Guard de borrado con NOWAIT (A) ------------------------------------------

    def test_delete_guard_locks_with_nowait_and_maps_contention_to_409(self):
        cxp = self._account()

        for failing in ("lines", "accounts"):
            with self.subTest(failing=failing):
                payment_lines, accounts = self._guard_lock_mocks(failing, "55P03")
                with patch(f"{self.GUARD_MODULE}.PagoDetalle", payment_lines), \
                        patch(f"{self.GUARD_MODULE}.CuentaPorPagar", accounts):
                    resp = self._delete_account(cxp)

                self.assertEqual(resp.status_code, 409, resp.data)
                self.assertIn("otra operación", str(resp.data[0]))
                payment_lines.objects.select_for_update.assert_called_once_with(nowait=True)
                if failing == "accounts":
                    accounts.objects.select_for_update.assert_called_once_with(nowait=True)
                self.assertTrue(CuentaPorPagar.objects.filter(pk=cxp.pk).exists())

    def test_delete_guard_leaves_a_deadlock_to_the_http_mapping(self):
        cxp = self._account()
        payment_lines, accounts = self._guard_lock_mocks("lines", "40P01")

        with patch(f"{self.GUARD_MODULE}.PagoDetalle", payment_lines), \
                patch(f"{self.GUARD_MODULE}.CuentaPorPagar", accounts):
            resp = self._delete_account(cxp)

        # El guard sólo traduce el 55P03; el 40P01 lo mapea la frontera HTTP.
        self.assertEqual(resp.status_code, 409, resp.data)
        self.assertEqual(resp.data, [CONCURRENT_OPERATION_MESSAGE])
        self.assertTrue(CuentaPorPagar.objects.filter(pk=cxp.pk).exists())


class CuentaContableCodigoUnicoTests(FinanzasBase):
    """EC-139: ``codigo`` es único por empresa, salvo el código en blanco.

    El alcance de la unicidad sale de la empresa que resuelve el servidor, nunca
    de la que venga en el cuerpo: ``empresa`` es de sólo lectura para el usuario
    normal (``EmpresaResueltaEnServidorMixin``).
    """

    URL = "/api/v1/finanzas/cuentas-contables/"

    def _cuenta(self, empresa, codigo, nombre="Caja"):
        return CuentaContable.objects.create(empresa=empresa, codigo=codigo, nombre=nombre)

    def _post(self, data, user=None):
        return self._client(user or self.a["usuario"]).post(self.URL, data, format="json")

    def _patch(self, cuenta, data, user=None):
        return self._client(user or self.a["usuario"]).patch(
            f"{self.URL}{cuenta.pk}/", data, format="json"
        )

    def test_codigo_duplicado_en_la_misma_empresa_devuelve_400(self):
        self._cuenta(self.a["empresa"], "1101")

        resp = self._post({"codigo": "1101", "nombre": "Caja chica", "tipo": "Activo"})

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["codigo"], list)
        self.assertEqual(CuentaContable.objects.filter(codigo="1101").count(), 1)

    def test_el_mismo_codigo_en_otra_empresa_si_se_permite(self):
        self._cuenta(self.b["empresa"], "1101")

        resp = self._post({"codigo": "1101", "nombre": "Caja", "tipo": "Activo"})

        self.assertEqual(resp.status_code, 201, resp.data)
        creada = CuentaContable.objects.get(pk=resp.data["id"])
        self.assertEqual(creada.empresa_id, self.a["empresa"].pk)

    def test_la_empresa_del_cuerpo_no_define_el_alcance(self):
        # La empresa ajena del payload se ignora (campo de sólo lectura): la
        # cuenta nace en la empresa del usuario y no choca con la de la otra.
        self._cuenta(self.b["empresa"], "1101")

        resp = self._post({
            "codigo": "1101", "nombre": "Caja", "tipo": "Activo",
            "empresa": self.b["empresa"].pk,
        })

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(
            CuentaContable.objects.get(pk=resp.data["id"]).empresa_id, self.a["empresa"].pk,
        )

    def test_superusuario_con_empresa_explicita_choca_en_esa_empresa(self):
        superusuario = Usuario.objects.create_superuser(
            username="root-ec139@test.mx", email="root-ec139@test.mx", password="x",
            empresa=self.b["empresa"],  # EC-798: choca en su empresa activa
        )
        self._cuenta(self.b["empresa"], "1101")

        resp = self._post(
            {"codigo": "1101", "nombre": "Caja", "tipo": "Activo", "empresa": self.b["empresa"].pk},
            user=superusuario,
        )

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["codigo"], list)

    def test_dos_cuentas_con_codigo_en_blanco_siguen_permitidas(self):
        primera = self._post({"nombre": "Sin codigo", "tipo": "Activo"})
        self.assertEqual(primera.status_code, 201, primera.data)

        segunda = self._post({"codigo": "", "nombre": "Otra sin codigo", "tipo": "Activo"})

        self.assertEqual(segunda.status_code, 201, segunda.data)
        self.assertEqual(CuentaContable.objects.filter(codigo="").count(), 2)

    def test_patch_que_conserva_su_propio_codigo_no_choca_consigo_misma(self):
        cuenta = self._cuenta(self.a["empresa"], "1101")

        with self.subTest("reenvia su codigo"):
            resp = self._patch(cuenta, {"codigo": "1101", "nombre": "Caja general"})
            self.assertEqual(resp.status_code, 200, resp.data)

        with self.subTest("edita otro campo"):
            resp = self._patch(cuenta, {"nombre": "Caja principal"})
            self.assertEqual(resp.status_code, 200, resp.data)

        cuenta.refresh_from_db()
        self.assertEqual((cuenta.codigo, cuenta.nombre), ("1101", "Caja principal"))

    def test_patch_hacia_un_codigo_ya_usado_devuelve_400(self):
        self._cuenta(self.a["empresa"], "1101")
        otra = self._cuenta(self.a["empresa"], "1102", nombre="Bancos")

        resp = self._patch(otra, {"codigo": "1101"})

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["codigo"], list)
        otra.refresh_from_db()
        self.assertEqual(otra.codigo, "1102")

    def test_patch_que_vacia_el_codigo_no_choca_con_otro_en_blanco(self):
        self._cuenta(self.a["empresa"], "")
        cuenta = self._cuenta(self.a["empresa"], "1101")

        resp = self._patch(cuenta, {"codigo": ""})

        self.assertEqual(resp.status_code, 200, resp.data)
        cuenta.refresh_from_db()
        self.assertEqual(cuenta.codigo, "")


class CentroCostoBajaLogicaTests(FinanzasBase):
    """EC-140: el catálogo da de baja, no borra.

    ``Poliza.centro_costo`` era CASCADE: un borrado físico se llevaba por
    delante las pólizas que lo usaban, contabilizadas incluidas, saltándose el
    guard de ``PolizaViewSet.perform_destroy``.
    """

    URL = "/api/v1/finanzas/centros-costo/"

    def _centro(self, empresa, codigo="CC-01", nombre="Administración"):
        return CentroCosto.objects.create(empresa=empresa, codigo=codigo, nombre=nombre)

    def _delete(self, centro, user=None):
        return self._client(user or self.a["usuario"]).delete(f"{self.URL}{centro.pk}/")

    def _patch(self, centro, data, user=None):
        return self._client(user or self.a["usuario"]).patch(
            f"{self.URL}{centro.pk}/", data, format="json"
        )

    def test_delete_da_de_baja_sin_borrar_la_fila(self):
        centro = self._centro(self.a["empresa"])

        resp = self._delete(centro)

        self.assertEqual(resp.status_code, 204)
        self.assertEqual(resp.data, None)
        centro.refresh_from_db()
        self.assertFalse(centro.activo)
        # Lo demás queda intacto: la baja sólo toca ``activo``.
        self.assertEqual((centro.codigo, centro.nombre), ("CC-01", "Administración"))

    def test_una_baja_se_revierte_con_patch(self):
        centro = self._centro(self.a["empresa"])
        self.assertEqual(self._delete(centro).status_code, 204)

        resp = self._patch(centro, {"activo": True})

        self.assertEqual(resp.status_code, 200, resp.data)
        centro.refresh_from_db()
        self.assertTrue(centro.activo)

    def test_la_baja_no_se_lleva_las_polizas_que_lo_usan(self):
        # La prueba que fija el arreglo: antes, el DELETE borraba la póliza.
        cargo, abono, centro = self._crear_cuentas_contables(self.a["empresa"])
        poliza = Poliza.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], centro_costo=centro,
            folio="POL-000001", folio_consecutivo=1,
            estatus=Poliza.PolizaStatus.CONTABILIZADA.value,
        )
        detalle = PolizaDetalle.objects.create(
            poliza=poliza, cuenta_contable=cargo, centro_costo=centro,
            cargo=Decimal("116.00"), abono=Decimal("0.00"), orden=1,
        )

        resp = self._delete(centro)

        self.assertEqual(resp.status_code, 204)
        poliza.refresh_from_db()
        self.assertEqual(poliza.centro_costo_id, centro.pk)
        self.assertEqual(poliza.estatus, Poliza.PolizaStatus.CONTABILIZADA.value)
        self.assertTrue(PolizaDetalle.objects.filter(pk=detalle.pk).exists())

    def test_un_borrado_fisico_ya_no_arrastra_la_poliza(self):
        # La baja lógica no cubre el admin ni una consulta directa: ahí sigue
        # habiendo borrado físico, y con CASCADE se llevaba la póliza. Con
        # SET_NULL la póliza sobrevive y sólo pierde su centro de costo.
        cargo, _, centro = self._crear_cuentas_contables(self.a["empresa"])
        poliza = Poliza.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], centro_costo=centro,
            folio="POL-000001", folio_consecutivo=1,
            estatus=Poliza.PolizaStatus.CONTABILIZADA.value,
        )
        detalle = PolizaDetalle.objects.create(
            poliza=poliza, cuenta_contable=cargo, centro_costo=centro,
            cargo=Decimal("116.00"), abono=Decimal("0.00"), orden=1,
        )

        CentroCosto.objects.filter(pk=centro.pk).delete()

        poliza.refresh_from_db()
        self.assertIsNone(poliza.centro_costo_id)
        self.assertEqual(poliza.estatus, Poliza.PolizaStatus.CONTABILIZADA.value)
        detalle.refresh_from_db()
        self.assertIsNone(detalle.centro_costo_id)
        self.assertEqual(detalle.cargo, Decimal("116.00"))

    def test_no_se_da_de_baja_un_centro_de_otra_empresa(self):
        ajeno = self._centro(self.b["empresa"], codigo="CC-99")

        resp = self._delete(ajeno)

        self.assertEqual(resp.status_code, 404, resp.data)
        ajeno.refresh_from_db()
        self.assertTrue(ajeno.activo)

    def test_sin_centro_activo_la_factura_pendiente_de_cobro_se_registra(self):
        # El centro de costo es opcional en la póliza: no bloquea la factura.
        _, _, centro = self._crear_cuentas_contables(self.a["empresa"])
        self.assertEqual(self._delete(centro).status_code, 204)

        resp = self._client(self.a["usuario"]).post(
            PENDIENTE_COBRO_URL,
            {
                "cliente": self.a["cliente"].pk,
                "moneda": self.moneda.pk,
                "folio": "F-001",
                "subtotal": "100.00",
                "descuento": "0.00",
                "impuestos": "0.00",
                "total": "100.00",
            },
            format="json",
        )

        self.assertEqual(resp.status_code, 201, resp.data)


class CentroCostoCodigoUnicoTests(FinanzasBase):
    """EC-140: ``codigo`` es único por empresa, salvo el código en blanco.

    Mismo criterio que ``CuentaContableCodigoUnicoTests`` (EC-139): el alcance
    de la unicidad sale de la empresa que resuelve el servidor, nunca de la que
    venga en el cuerpo.
    """

    URL = "/api/v1/finanzas/centros-costo/"

    def _centro(self, empresa, codigo, nombre="Administración"):
        return CentroCosto.objects.create(empresa=empresa, codigo=codigo, nombre=nombre)

    def _post(self, data, user=None):
        return self._client(user or self.a["usuario"]).post(self.URL, data, format="json")

    def _patch(self, centro, data, user=None):
        return self._client(user or self.a["usuario"]).patch(
            f"{self.URL}{centro.pk}/", data, format="json"
        )

    def test_codigo_duplicado_en_la_misma_empresa_devuelve_400(self):
        self._centro(self.a["empresa"], "CC-01")

        resp = self._post({"codigo": "CC-01", "nombre": "Administración 2"})

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["codigo"], list)
        self.assertEqual(CentroCosto.objects.filter(codigo="CC-01").count(), 1)

    def test_el_mismo_codigo_en_otra_empresa_si_se_permite(self):
        self._centro(self.b["empresa"], "CC-01")

        resp = self._post({"codigo": "CC-01", "nombre": "Administración"})

        self.assertEqual(resp.status_code, 201, resp.data)
        creado = CentroCosto.objects.get(pk=resp.data["id"])
        self.assertEqual(creado.empresa_id, self.a["empresa"].pk)

    def test_la_empresa_del_cuerpo_no_define_el_alcance(self):
        # La empresa ajena del payload se ignora (campo de sólo lectura): el
        # centro nace en la empresa del usuario y no choca con la de la otra.
        self._centro(self.b["empresa"], "CC-01")

        resp = self._post({
            "codigo": "CC-01", "nombre": "Administración", "empresa": self.b["empresa"].pk,
        })

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(
            CentroCosto.objects.get(pk=resp.data["id"]).empresa_id, self.a["empresa"].pk,
        )

    def test_superusuario_con_empresa_explicita_choca_en_esa_empresa(self):
        superusuario = Usuario.objects.create_superuser(
            username="root-ec140@test.mx", email="root-ec140@test.mx", password="x",
            empresa=self.b["empresa"],  # EC-798: choca en su empresa activa
        )
        self._centro(self.b["empresa"], "CC-01")

        resp = self._post(
            {"codigo": "CC-01", "nombre": "Administración", "empresa": self.b["empresa"].pk},
            user=superusuario,
        )

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["codigo"], list)

    def test_dos_centros_con_codigo_en_blanco_siguen_permitidos(self):
        primero = self._post({"nombre": "Sin codigo"})
        self.assertEqual(primero.status_code, 201, primero.data)

        segundo = self._post({"codigo": "", "nombre": "Otro sin codigo"})

        self.assertEqual(segundo.status_code, 201, segundo.data)
        self.assertEqual(CentroCosto.objects.filter(codigo="").count(), 2)

    def test_patch_que_conserva_su_propio_codigo_no_choca_consigo_mismo(self):
        centro = self._centro(self.a["empresa"], "CC-01")

        with self.subTest("reenvia su codigo"):
            resp = self._patch(centro, {"codigo": "CC-01", "nombre": "Administración general"})
            self.assertEqual(resp.status_code, 200, resp.data)

        with self.subTest("edita otro campo"):
            resp = self._patch(centro, {"nombre": "Administración central"})
            self.assertEqual(resp.status_code, 200, resp.data)

        centro.refresh_from_db()
        self.assertEqual((centro.codigo, centro.nombre), ("CC-01", "Administración central"))

    def test_patch_hacia_un_codigo_ya_usado_devuelve_400(self):
        self._centro(self.a["empresa"], "CC-01")
        otro = self._centro(self.a["empresa"], "CC-02", nombre="Producción")

        resp = self._patch(otro, {"codigo": "CC-01"})

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["codigo"], list)
        otro.refresh_from_db()
        self.assertEqual(otro.codigo, "CC-02")

    def test_patch_que_vacia_el_codigo_no_choca_con_otro_en_blanco(self):
        self._centro(self.a["empresa"], "")
        centro = self._centro(self.a["empresa"], "CC-01")

        resp = self._patch(centro, {"codigo": ""})

        self.assertEqual(resp.status_code, 200, resp.data)
        centro.refresh_from_db()
        self.assertEqual(centro.codigo, "")

    # -- El código que libera una baja se puede reutilizar -------------------------

    def _dar_de_baja(self, centro):
        resp = self._client(self.a["usuario"]).delete(f"{self.URL}{centro.pk}/")
        self.assertEqual(resp.status_code, 204)
        centro.refresh_from_db()
        self.assertFalse(centro.activo)
        return centro

    def test_el_codigo_de_un_centro_dado_de_baja_se_reutiliza(self):
        dado_de_baja = self._dar_de_baja(self._centro(self.a["empresa"], "CC-01"))

        resp = self._post({"codigo": "CC-01", "nombre": "Administración nueva"})

        self.assertEqual(resp.status_code, 201, resp.data)
        nuevo = CentroCosto.objects.get(pk=resp.data["id"])
        # Conviven: la baja conserva su código y el alta estrena el mismo.
        self.assertNotEqual(nuevo.pk, dado_de_baja.pk)
        self.assertEqual(
            list(
                CentroCosto.objects.filter(empresa=self.a["empresa"], codigo="CC-01")
                .order_by("id").values_list("id", "activo")
            ),
            [(dado_de_baja.pk, False), (nuevo.pk, True)],
        )

    def test_dos_centros_activos_con_el_mismo_codigo_siguen_rechazados(self):
        self._centro(self.a["empresa"], "CC-01")

        resp = self._post({"codigo": "CC-01", "nombre": "Administración 2"})

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["codigo"], list)

    def test_reactivar_una_baja_cuyo_codigo_ya_esta_ocupado_devuelve_400(self):
        # El caso límite: reactivar dejaría dos filas activas con el mismo código,
        # que es justo lo que prohíbe la constraint. Se reporta en ``codigo``,
        # aunque el campo que la petición cambia sea ``activo``.
        dado_de_baja = self._dar_de_baja(self._centro(self.a["empresa"], "CC-01"))
        self.assertEqual(
            self._post({"codigo": "CC-01", "nombre": "Administración nueva"}).status_code, 201,
        )

        resp = self._patch(dado_de_baja, {"activo": True})

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIsInstance(resp.data["codigo"], list)
        dado_de_baja.refresh_from_db()
        self.assertFalse(dado_de_baja.activo)

    def test_reactivar_una_baja_con_su_codigo_libre_si_se_permite(self):
        dado_de_baja = self._dar_de_baja(self._centro(self.a["empresa"], "CC-01"))

        resp = self._patch(dado_de_baja, {"activo": True})

        self.assertEqual(resp.status_code, 200, resp.data)
        dado_de_baja.refresh_from_db()
        self.assertTrue(dado_de_baja.activo)

    def test_un_alta_inactiva_no_choca_con_el_codigo_de_una_activa(self):
        # Una fila inactiva no reserva su código, así que tampoco lo disputa.
        activo = self._centro(self.a["empresa"], "CC-01")

        resp = self._post({"codigo": "CC-01", "nombre": "Histórica", "activo": False})

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertNotEqual(resp.data["id"], activo.pk)
        self.assertFalse(CentroCosto.objects.get(pk=resp.data["id"]).activo)

    def test_la_poliza_sigue_leyendo_el_nombre_de_su_propio_centro(self):
        # Se fija el efecto de la desnormalización, no se corrige: el renglón lee
        # el nombre de la fila a la que apunta, no del código reutilizado.
        cargo, _, centro = self._crear_cuentas_contables(self.a["empresa"])
        CentroCosto.objects.filter(pk=centro.pk).update(codigo="CC-01", nombre="Antigua")
        poliza = Poliza.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], centro_costo=centro,
            folio="POL-000001", folio_consecutivo=1,
            estatus=Poliza.PolizaStatus.CONTABILIZADA.value,
        )
        detalle = PolizaDetalle.objects.create(
            poliza=poliza, cuenta_contable=cargo, centro_costo=centro,
            cargo=Decimal("116.00"), abono=Decimal("0.00"), orden=1,
        )
        centro.refresh_from_db()
        self._dar_de_baja(centro)
        nuevo = self._post({"codigo": "CC-01", "nombre": "Nueva"})
        self.assertEqual(nuevo.status_code, 201, nuevo.data)

        data = PolizaDetalleRelacionadoSerializer(detalle).data

        self.assertEqual(data["centro_costo_id"], centro.pk)
        self.assertEqual(data["centro_costo_nombre"], "Antigua")


class ConciliacionSaldoLibrosTests(FinanzasBase):
    """``saldo_libros`` es el saldo de la cuenta al cierre de ``fecha_final``.

    La fórmula anterior restaba y volvía a sumar los mismos totales del rango,
    así que siempre devolvía ``cuenta.saldo_actual``: ninguna conciliación de un
    periodo pasado cuadraba y ``cerrar`` las rechazaba todas.
    """

    URL = "/api/v1/finanzas/conciliaciones-bancarias/preparar/"
    CIERRE = date(2026, 1, 31)

    def _cuenta(self, saldo_actual="150000.00"):
        cuenta = self._crear_cuenta_bancaria(self.a["empresa"])
        CuentaBancaria.objects.filter(pk=cuenta.pk).update(saldo_actual=Decimal(saldo_actual))
        cuenta.refresh_from_db()
        return cuenta

    def _movimiento(self, cuenta, fecha, importe, tipo, estatus=None):
        return MovimientoBancario.objects.create(
            cuenta_bancaria=cuenta,
            fecha=fecha,
            importe=Decimal(importe),
            tipo_movimiento=tipo,
            estatus=estatus or MovimientoBancario.Estatus.PENDIENTE,
            concepto=f"{tipo} {importe}",
        )

    def _preparar(self, cuenta, saldo_estado_cuenta="0.00", fecha_inicio=date(2026, 1, 1),
                  fecha_final=None, user=None):
        payload = {
            "cuenta_bancaria": cuenta.pk,
            "fecha_inicio": str(fecha_inicio),
            "fecha_final": str(fecha_final or self.CIERRE),
            "saldo_estado_cuenta": saldo_estado_cuenta,
        }
        return self._client(user or self.a["usuario"]).post(self.URL, payload, format="json")

    def test_un_cargo_posterior_al_cierre_se_deshace(self):
        # 150,000 hoy, pero en enero aún no se había hecho el cargo de febrero.
        cuenta = self._cuenta("150000.00")
        self._movimiento(cuenta, date(2026, 2, 10), "20000.00", MovimientoBancario.TipoMovimiento.CARGO)

        resp = self._preparar(cuenta, saldo_estado_cuenta="170000.00")

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data["saldo_libros"], "170000.00")
        self.assertEqual(resp.data["diferencia"], "0.00")

    def test_un_abono_posterior_al_cierre_se_deshace(self):
        cuenta = self._cuenta("150000.00")
        self._movimiento(cuenta, date(2026, 2, 10), "40000.00", MovimientoBancario.TipoMovimiento.ABONO)

        resp = self._preparar(cuenta)

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data["saldo_libros"], "110000.00")

    def test_un_movimiento_cancelado_posterior_no_se_deshace(self):
        cuenta = self._cuenta("150000.00")
        self._movimiento(
            cuenta, date(2026, 2, 10), "20000.00", MovimientoBancario.TipoMovimiento.CARGO,
            estatus=MovimientoBancario.Estatus.CANCELADO,
        )

        resp = self._preparar(cuenta)

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data["saldo_libros"], "150000.00")

    def test_los_movimientos_del_rango_no_mueven_el_saldo_al_cierre(self):
        # Lo de enero ya está dentro del saldo al 31 de enero: no se deshace.
        cuenta = self._cuenta("150000.00")
        self._movimiento(cuenta, date(2026, 1, 15), "40000.00", MovimientoBancario.TipoMovimiento.ABONO)
        self._movimiento(cuenta, date(2026, 1, 20), "10000.00", MovimientoBancario.TipoMovimiento.CARGO)

        resp = self._preparar(cuenta)

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data["saldo_libros"], "150000.00")
        self.assertEqual(resp.data["total_abonos_rango"], "40000.00")
        self.assertEqual(resp.data["total_cargos_rango"], "10000.00")

    def test_el_movimiento_del_dia_del_cierre_cuenta_como_anterior(self):
        cuenta = self._cuenta("150000.00")
        self._movimiento(cuenta, self.CIERRE, "20000.00", MovimientoBancario.TipoMovimiento.CARGO)

        resp = self._preparar(cuenta)

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data["saldo_libros"], "150000.00")

    def test_muchos_movimientos_posteriores_dan_el_mismo_saldo_que_uno_a_uno(self):
        # El cálculo pasó de recorrer fila por fila a agregarse en la base: el
        # número tiene que ser el mismo, y el del día del cierre sigue fuera.
        cuenta = self._cuenta("150000.00")
        esperado = Decimal("150000.00")
        for anio in (2026, 2027, 2028):
            for mes in (2, 6, 11):
                self._movimiento(
                    cuenta, date(anio, mes, 5), "1250.50", MovimientoBancario.TipoMovimiento.ABONO,
                )
                esperado -= Decimal("1250.50")
                self._movimiento(
                    cuenta, date(anio, mes, 20), "300.25", MovimientoBancario.TipoMovimiento.CARGO,
                )
                esperado += Decimal("300.25")
                self._movimiento(
                    cuenta, date(anio, mes, 25), "9999.99", MovimientoBancario.TipoMovimiento.ABONO,
                    estatus=MovimientoBancario.Estatus.CANCELADO,
                )
        # En la fecha de cierre y antes: no se deshacen.
        self._movimiento(cuenta, self.CIERRE, "700.00", MovimientoBancario.TipoMovimiento.ABONO)
        self._movimiento(cuenta, date(2026, 1, 3), "800.00", MovimientoBancario.TipoMovimiento.CARGO)

        resp = self._preparar(cuenta)

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data["saldo_libros"], str(esperado.quantize(Decimal("0.01"))))
        # 9 pares posteriores: 9 x (-1250.50 + 300.25) = -8552.25 sobre 150000.
        self.assertEqual(resp.data["saldo_libros"], "141447.75")

    def test_sin_movimientos_posteriores_el_saldo_es_el_vivo(self):
        cuenta = self._cuenta("150000.00")
        self._movimiento(cuenta, date(2026, 1, 15), "40000.00", MovimientoBancario.TipoMovimiento.ABONO)

        resp = self._preparar(cuenta)

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data["saldo_libros"], "150000.00")

    def test_cerrar_acepta_una_conciliacion_cuadrada_y_rechaza_una_descuadrada(self):
        cuenta = self._cuenta("150000.00")
        self._movimiento(cuenta, date(2026, 2, 10), "20000.00", MovimientoBancario.TipoMovimiento.CARGO)
        client = self._client(self.a["usuario"])

        descuadrada = self._preparar(cuenta, saldo_estado_cuenta="150000.00")
        self.assertEqual(descuadrada.status_code, 201, descuadrada.data)
        resp = client.post(
            f"/api/v1/finanzas/conciliaciones-bancarias/{descuadrada.data['id']}/cerrar/",
            {}, format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("diferencia", resp.data)

        cuadrada = self._preparar(cuenta, saldo_estado_cuenta="170000.00")
        self.assertEqual(cuadrada.status_code, 201, cuadrada.data)
        resp = client.post(
            f"/api/v1/finanzas/conciliaciones-bancarias/{cuadrada.data['id']}/cerrar/",
            {}, format="json",
        )

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.data["estatus"], ConciliacionBancaria.Estatus.CERRADA.value)

    def test_sin_cancelar_fin_bancos_no_cancela_el_movimiento(self):
        cuenta = self._crear_cuenta_bancaria(self.a["empresa"])
        mb = self._movimiento(cuenta, timezone.localdate(), Decimal("50.00"), MovimientoBancario.TipoMovimiento.ABONO)
        antes = mb.estatus
        client = self._client(self._usuario_sin_cancelar())
        for nombre, llamar in (
            ("cancelar", lambda: client.post(
                f"{MOVIMIENTOS_URL}{mb.pk}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")),
            ("delete", lambda: client.delete(f"{MOVIMIENTOS_URL}{mb.pk}/?motivo=Prueba")),
        ):
            with self.subTest(nombre):
                self._assert_403_sin_cancelar(llamar(), "CANCELAR-FIN-BANCOS")
                mb.refresh_from_db()
                self.assertEqual(mb.estatus, antes)


class EstatusDeListadosFinanzasTests(FinanzasBase):
    """#1586, #1591, #1595: ``?estatus=`` de los listados de finanzas se valida contra el
    catálogo del modelo (400 si no existe; antes 200 vacío) y admite varios separados por
    coma, como OC y recepciones (EC-782)."""

    BASE = "/api/v1/finanzas/"
    LISTADOS = {
        "cuentas-por-cobrar/": ("Pendiente", "Parcial", "Pagada", "Cancelada"),
        "facturas/": ("Borrador", "Emitida", "Cancelada"),
        "polizas/": ("Borrador", "Contabilizada", "Cancelada"),
        "facturas-proveedor/": ("Borrador", "Registrada", "Cancelada"),
        "cuentas-por-pagar/": ("Pendiente", "Parcial", "Pagada", "Cancelada"),
        "cobros/": ("Borrador", "Aplicado", "Cancelado"),
        "pagos/": ("Borrador", "Aplicado", "Cancelado"),
        "movimientos-bancarios/": ("Pendiente", "Conciliado", "Cancelado"),
        "conciliaciones-bancarias/": ("Borrador", "Cerrada", "Cancelada"),
        "notas-credito/": ("Borrador", "Emitida", "Cancelada"),
    }

    def test_estatus_inexistente_es_400_en_cada_listado(self):
        client = self._client(self.a["usuario"])
        for ruta, validos in self.LISTADOS.items():
            mensaje = f"Estatus inexistente. Usa {', '.join(validos)}."
            for valor in ("Nope", validos[0].lower(), f"{validos[0]},Nope"):
                with self.subTest(ruta=ruta, valor=valor):
                    resp = client.get(f"{self.BASE}{ruta}", {"estatus": valor})
                    self.assertEqual(resp.status_code, 400, resp.content[:300])
                    self.assertEqual(resp.json(), {"estatus": [mensaje]})
            # Solo comas y espacios es un filtro vacío: no filtra, como vacío (#1636).
            for valor in ("", "  ", ",", " , , ", validos[0], ",".join(validos[:2]), f" {validos[0]} , {validos[1]} "):
                with self.subTest(ruta=ruta, valor=valor):
                    self.assertEqual(client.get(f"{self.BASE}{ruta}", {"estatus": valor}).status_code, 200)

    def test_filtra_uno_o_varios_estatus(self):
        empresa, cliente = self.a["empresa"], self.a["cliente"]

        def cxc_con_estatus(estatus):
            factura = Factura.objects.create(
                empresa=empresa, sucursal=self.a["sucursal"], cliente=cliente, moneda=self.moneda)
            return CuentaPorCobrar.objects.create(
                empresa=empresa, cliente=cliente, factura=factura, total=Decimal("10.00"),
                saldo=Decimal("10.00"), estatus=estatus)

        cxc = {estatus: cxc_con_estatus(estatus) for estatus in ("Pendiente", "Parcial", "Pagada")}
        client = self._client(self.a["usuario"])

        def ids(valor):
            resp = client.get(f"{self.BASE}cuentas-por-cobrar/", {"estatus": valor})
            self.assertEqual(resp.status_code, 200, resp.content[:300])
            filas = resp.data["results"] if isinstance(resp.data, dict) else resp.data
            return {fila["id"] for fila in filas}

        self.assertEqual(ids("Parcial"), {cxc["Parcial"].pk})
        self.assertEqual(ids("Pendiente,Pagada"), {cxc["Pendiente"].pk, cxc["Pagada"].pk})
        self.assertEqual(ids(""), set(c.pk for c in cxc.values()))
        self.assertEqual(ids(" , "), set(c.pk for c in cxc.values()))


class OpenApiFiltrosFinanzasTests(TestCase):
    """#1587, #1596: el OpenAPI publica los filtros que ``cuentas-por-cobrar/`` y
    ``facturas-proveedor/`` leen a mano, y ya no publica ``search`` donde no tiene efecto
    (vistas sin ``search_fields``); una vista que lo lee a mano lo declara."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        import contextlib
        import io

        from drf_spectacular.generators import SchemaGenerator

        # Las advertencias del generador (de otras vistas) van a stderr: no se mezclan con la corrida.
        with contextlib.redirect_stderr(io.StringIO()):
            cls.schema = SchemaGenerator().get_schema(request=None, public=True)

    def _parametros(self, ruta):
        return {p["name"] for p in self.schema["paths"][ruta]["get"].get("parameters", [])}

    def test_filtros_de_cxc_y_facturas_de_proveedor(self):
        casos = {
            "/api/v1/finanzas/cuentas-por-cobrar/": {
                "fecha_inicio", "fecha_fin", "cliente", "vendedor", "estatus", "saldo_pendiente", "vencidas",
                "cobrable", "folio", "moneda", "factura", "sucursal", "ordering", "limit", "offset",
            },
            "/api/v1/finanzas/facturas-proveedor/": {
                "ligero", "responsable", "proveedor", "moneda", "oc", "recepcion", "salida_maquila", "sin_cxp",
                "estatus", "activo", "folio", "fecha_inicio", "fecha_fin", "ordering", "limit", "offset",  # activo: #1664
            },
        }
        for ruta, esperados in casos.items():
            with self.subTest(ruta=ruta):
                self.assertEqual(self._parametros(ruta), esperados)

    def test_filtros_de_catalogos_polizas_y_cxp(self):
        """#1612, #1631: los listados publican los filtros que leen a mano."""
        casos = {
            "/api/v1/finanzas/bancos/": {"nombre", "codigo", "swift", "activo", "ordering"},
            "/api/v1/finanzas/cuentas-bancarias/": {"banco", "moneda", "alias", "numero_cuenta", "activo", "ordering"},
            "/api/v1/finanzas/cuentas-contables/": {
                "codigo", "nombre", "tipo", "nivel", "acepta_movimientos", "activo", "ordering",
            },
            "/api/v1/finanzas/centros-costo/": {"codigo", "nombre", "activo", "ordering"},
            "/api/v1/finanzas/clientes-contabilidad/": {"nombre", "activo", "ordering", "limit", "offset"},
            "/api/v1/finanzas/polizas/": {
                "ligero", "usuario_creacion", "fecha_inicio", "fecha_fin", "tipo", "estatus", "folio", "sucursal",
                "centro_costo", "origen_tipo", "origen_id", "cuenta_contable", "ordering", "limit", "offset",
            },
            "/api/v1/finanzas/cuentas-por-pagar/": {
                "responsable", "fecha_inicio", "fecha_fin", "proveedor", "estatus", "saldo_pendiente", "vencidas",
                "folio", "moneda", "factura_proveedor", "sucursal", "ordering", "limit", "offset",
            },
        }
        for ruta, esperados in casos.items():
            with self.subTest(ruta=ruta):
                self.assertEqual(self._parametros(ruta), esperados)
        tipo = next(
            p for p in self.schema["paths"]["/api/v1/finanzas/cuentas-contables/"]["get"]["parameters"]
            if p["name"] == "tipo"
        )
        self.assertCountEqual(tipo["schema"]["enum"], ["Activo", "Pasivo", "Capital", "Ingreso", "Gasto", "Costo"])

    def test_search_solo_donde_busca(self):
        self.assertNotIn("search", self._parametros("/api/v1/finanzas/facturas/"))
        self.assertIn("search", self._parametros("/api/v1/produccion/variantes-produccion/"))
        self.assertIn("search", self._parametros("/api/v1/terceros/clientes/"))

    def test_limit_y_offset_solo_en_los_listados_paginables(self):
        """EC-1025: ``?limit=&offset=`` opcional en los listados largos de finanzas y
        producción, documentado como arreglo (sin ``limit``) o página (con él). Las
        acciones que responden arreglos, el detalle y los demás listados no paginan, y
        el mixin no cambia la descripción de ninguna operación."""
        paginables = [f"/api/v1/finanzas/{r}/" for r in (
            "clientes-contabilidad", "cuentas-por-cobrar", "facturas", "polizas", "facturas-proveedor",
            "cuentas-por-pagar", "cobros", "pagos", "movimientos-bancarios", "conciliaciones-bancarias",
            "notas-credito",
        )] + [f"/api/v1/produccion/{r}/" for r in (
            "orden-bordado", "orden-reflejante", "orden-corte-manga", "pedidos-especiales", "pre-ordenes",
            "salidas-maquila",
        )]
        for ruta in paginables:
            with self.subTest(ruta=ruta):
                self.assertLessEqual({"limit", "offset"}, self._parametros(ruta))
        for ruta in (
            "/api/v1/finanzas/facturas/onboarding/", "/api/v1/finanzas/cobros/resumen/",
            "/api/v1/finanzas/cobros/{id}/", "/api/v1/finanzas/alertas-mora/", "/api/v1/finanzas/bancos/",
            "/api/v1/produccion/pre-ordenes/resumen/", "/api/v1/produccion/orden-bordado/onboarding/",
            "/api/v1/produccion/pedidos-especiales/{id}/", "/api/v1/produccion/salidas-maquila/{id}/",
        ):
            with self.subTest(ruta=ruta):
                self.assertFalse({"limit", "offset"} & self._parametros(ruta))
        # Una POST que responde un arreglo (variantes dadas de alta) no se documenta como página.
        alta = self.schema["paths"]["/api/v1/produccion/pedidos-especiales/{id}/alta-catalogo/"]["post"]
        self.assertFalse({"limit", "offset"} & {p["name"] for p in alta.get("parameters", [])})
        self.assertNotIn("Paginated", str(alta["responses"]))

        componentes = self.schema["components"]["schemas"]

        def formas(ruta):
            respuesta = self.schema["paths"][ruta]["get"]["responses"]["200"]
            return componentes[respuesta["content"]["application/json"]["schema"]["$ref"].rsplit("/", 1)[-1]]["oneOf"]

        # Movimientos: un solo serializer (cobros tiene además su forma ligera desde #1663).
        arreglo, pagina = formas("/api/v1/finanzas/movimientos-bancarios/")
        self.assertEqual(arreglo["type"], "array")
        self.assertEqual(set(pagina["properties"]), {"count", "next", "previous", "results"})
        self.assertEqual(pagina["properties"]["results"], arreglo)
        # #1663: cobros, pagos y notas, completas o ligeras, en arreglo o en página.
        for ruta, nombre in (("cobros", "Cobros"), ("pagos", "Pagos"), ("notas-credito", "NotasCredito")):
            with self.subTest(ruta=ruta):
                self.assertEqual(
                    [f.get("type") or f["$ref"].rsplit("/", 1)[-1] for f in formas(f"/api/v1/finanzas/{ruta}/")],
                    ["array", "array", f"{nombre}PaginaCompleta", f"{nombre}PaginaLigera"],
                )
        # La explicación del mixin es un comentario: como docstring, drf-spectacular la
        # tomaba como descripción de cada operación de esos viewsets (PATCH incluidos).
        con_texto_del_mixin = [
            (ruta, metodo) for ruta, operaciones in self.schema["paths"].items()
            for metodo, operacion in operaciones.items()
            if isinstance(operacion, dict) and "opcional en el listado" in operacion.get("description", "")
        ]
        self.assertEqual(con_texto_del_mixin, [])


class ConciliacionFiltroFechasTests(FinanzasBase):
    """#1580: fechas del filtro validadas (400); #1581: una fecha NULL del periodo es extremo abierto."""

    URL = "/api/v1/finanzas/conciliaciones-bancarias/"

    def setUp(self):
        self.cuenta = self._crear_cuenta_bancaria(self.a["empresa"])
        self.client_a = self._client(self.a["usuario"])

    def _conciliacion(self, inicio, final):
        return ConciliacionBancaria.objects.create(cuenta_bancaria=self.cuenta, fecha_inicio=inicio, fecha_final=final)

    def _ids(self, **params):
        resp = self.client_a.get(self.URL, params)
        self.assertEqual(resp.status_code, 200, resp.data)
        return {fila["id"] for fila in resp.data}

    def test_fecha_mal_formada_es_400(self):
        for nombre, clave in (("fecha_inicio", "fecha_inicio"), ("fecha_desde", "fecha_inicio"),
                              ("fecha_fin", "fecha_fin"), ("fecha_hasta", "fecha_fin")):
            for valor in ("2026-02-30", "x", "20260101"):
                with self.subTest(nombre=nombre, valor=valor):
                    resp = self.client_a.get(self.URL, {nombre: valor})
                    self.assertEqual(resp.status_code, 400, resp.data)
                    self.assertEqual(resp.json(), {clave: ["Usa el formato AAAA-MM-DD."]})

    def test_rango_invertido_es_400(self):
        resp = self.client_a.get(self.URL, {"fecha_inicio": "2026-03-01", "fecha_fin": "2026-01-01"})
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(resp.json(), {"fecha_fin": ["No puede ser anterior a fecha_inicio."]})
        resp = self.client_a.get(self.URL, {"fecha_desde": "2026-03-01", "fecha_hasta": "2026-01-01"})
        self.assertEqual(resp.status_code, 400, resp.data)

    def test_traslape_y_alias_se_conservan(self):
        enero = self._conciliacion(date(2026, 1, 1), date(2026, 1, 31))
        febrero = self._conciliacion(date(2026, 2, 1), date(2026, 2, 28))
        marzo = self._conciliacion(date(2026, 3, 1), date(2026, 3, 31))
        self.assertEqual(self._ids(fecha_inicio="2026-01-15", fecha_fin="2026-02-10"), {enero.pk, febrero.pk})
        self.assertEqual(self._ids(fecha_desde="2026-02-28", fecha_hasta="2026-03-01"), {febrero.pk, marzo.pk})
        self.assertEqual(self._ids(fecha_inicio="2026-03-01", fecha_fin="2026-03-01"), {marzo.pk})
        self.assertEqual(self._ids(), {enero.pk, febrero.pk, marzo.pk})

    def test_fechas_nulas_son_extremo_abierto(self):
        sin_final = self._conciliacion(date(2026, 1, 1), None)
        sin_inicio = self._conciliacion(None, date(2026, 1, 31))
        sin_fechas = self._conciliacion(None, None)
        self.assertEqual(self._ids(fecha_inicio="2026-02-01"), {sin_final.pk, sin_fechas.pk})
        self.assertEqual(self._ids(fecha_fin="2025-12-31"), {sin_inicio.pk, sin_fechas.pk})
        self.assertEqual(
            self._ids(fecha_inicio="2026-01-10", fecha_fin="2026-01-20"), {sin_final.pk, sin_inicio.pk, sin_fechas.pk})
        self.assertEqual(self._ids(fecha_inicio="2026-02-01", fecha_fin="2026-02-28"), {sin_final.pk, sin_fechas.pk})

    def test_otra_empresa_no_aparece_con_filtro(self):
        ajena = ConciliacionBancaria.objects.create(
            cuenta_bancaria=self._crear_cuenta_bancaria(self.b["empresa"]), fecha_inicio=None, fecha_final=None)
        self.assertNotIn(ajena.pk, self._ids(fecha_inicio="2026-01-01"))


class ConciliacionPrepararIdempotenteTests(FinanzasBase):
    """Preparar dos veces el mismo periodo reutiliza el borrador."""

    URL = "/api/v1/finanzas/conciliaciones-bancarias/preparar/"
    INICIO = date(2026, 1, 1)
    CIERRE = date(2026, 1, 31)

    def _cuenta(self):
        cuenta = self._crear_cuenta_bancaria(self.a["empresa"])
        CuentaBancaria.objects.filter(pk=cuenta.pk).update(saldo_actual=Decimal("100000.00"))
        cuenta.refresh_from_db()
        return cuenta

    def _movimiento(self, cuenta, fecha, importe, estatus=None):
        return MovimientoBancario.objects.create(
            cuenta_bancaria=cuenta, fecha=fecha, importe=Decimal(importe),
            tipo_movimiento=MovimientoBancario.TipoMovimiento.ABONO,
            estatus=estatus or MovimientoBancario.Estatus.PENDIENTE,
        )

    def _preparar(self, cuenta, saldo_estado_cuenta="0.00", fecha_final=None):
        return self._client(self.a["usuario"]).post(
            self.URL,
            {
                "cuenta_bancaria": cuenta.pk,
                "fecha_inicio": str(self.INICIO),
                "fecha_final": str(fecha_final or self.CIERRE),
                "saldo_estado_cuenta": saldo_estado_cuenta,
            },
            format="json",
        )

    def test_preparar_dos_veces_el_mismo_periodo_deja_un_solo_borrador(self):
        cuenta = self._cuenta()
        primera = self._preparar(cuenta, saldo_estado_cuenta="1.00")
        self.assertEqual(primera.status_code, 201, primera.data)

        segunda = self._preparar(cuenta, saldo_estado_cuenta="2.00")

        self.assertEqual(segunda.status_code, 201, segunda.data)
        self.assertEqual(segunda.data["id"], primera.data["id"])
        self.assertEqual(ConciliacionBancaria.objects.count(), 1)
        # El borrador se recalcula con lo que trae la segunda petición.
        conciliacion = ConciliacionBancaria.objects.get()
        self.assertEqual(conciliacion.saldo_estado_cuenta, Decimal("2.00"))
        self.assertEqual(conciliacion.estatus, ConciliacionBancaria.Estatus.BORRADOR)

    def test_al_reutilizar_las_lineas_reflejan_los_movimientos_actuales(self):
        cuenta = self._cuenta()
        viejo = self._movimiento(cuenta, date(2026, 1, 10), "500.00")
        primera = self._preparar(cuenta)
        self.assertEqual(primera.status_code, 201, primera.data)
        self.assertEqual(ConciliacionDetalle.objects.count(), 1)
        nuevo = self._movimiento(cuenta, date(2026, 1, 20), "700.00")
        MovimientoBancario.objects.filter(pk=viejo.pk).update(
            estatus=MovimientoBancario.Estatus.CANCELADO,
        )

        segunda = self._preparar(cuenta)

        self.assertEqual(segunda.status_code, 201, segunda.data)
        self.assertEqual(
            sorted(
                ConciliacionDetalle.objects.filter(
                    conciliacion_id=segunda.data["id"]
                ).values_list("movimiento_bancario_id", flat=True)
            ),
            [nuevo.pk],
        )
        self.assertEqual(
            [m["id"] for m in segunda.data["movimientos_pendientes"]], [nuevo.pk],
        )

    def test_no_se_reutiliza_un_borrador_de_otro_periodo_ni_de_otra_cuenta(self):
        cuenta = self._cuenta()
        otra_cuenta = self._crear_cuenta_bancaria(self.a["empresa"])
        primera = self._preparar(cuenta)
        self.assertEqual(primera.status_code, 201, primera.data)

        otro_periodo = self._preparar(cuenta, fecha_final=date(2026, 2, 28))
        otra = self._preparar(otra_cuenta)

        self.assertEqual(otro_periodo.status_code, 201, otro_periodo.data)
        self.assertEqual(otra.status_code, 201, otra.data)
        self.assertEqual(
            len({primera.data["id"], otro_periodo.data["id"], otra.data["id"]}), 3,
        )
        self.assertEqual(ConciliacionBancaria.objects.count(), 3)

    def test_una_conciliacion_cerrada_o_cancelada_no_se_reutiliza(self):
        for estatus in (
            ConciliacionBancaria.Estatus.CERRADA,
            ConciliacionBancaria.Estatus.CANCELADA,
        ):
            with self.subTest(estatus=estatus):
                cuenta = self._cuenta()
                primera = self._preparar(cuenta)
                self.assertEqual(primera.status_code, 201, primera.data)
                ConciliacionBancaria.objects.filter(pk=primera.data["id"]).update(estatus=estatus)

                segunda = self._preparar(cuenta)

                self.assertEqual(segunda.status_code, 201, segunda.data)
                self.assertNotEqual(segunda.data["id"], primera.data["id"])
                self.assertEqual(
                    ConciliacionBancaria.objects.filter(cuenta_bancaria=cuenta).count(), 2,
                )


class PdfFusionFacturaProveedorTests(FinanzasBase):
    """``adjuntar-pdf`` + ``pdf-fusionado`` de ``FacturaProveedorViewSet`` (EC-397)."""

    def _factura(self):
        *_, factura = self._crear_oc_recepcion_y_factura_proveedor(
            self.a["empresa"], self.a["sucursal"], self.a["usuario"],
        )
        return factura

    def _pdf_falso(self, nombre="factura.pdf"):
        # Bytes mínimos pero reales de un PDF de una página — suficiente para
        # que pypdf lo lea sin reventar; no se usa reportlab aquí para no
        # acoplar el test a cómo se arma el PDF de prueba.
        contenido = (
            b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
            b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
            b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]>>endobj\n"
            b"xref\n0 4\n0000000000 65535 f \n"
            b"trailer<</Size 4/Root 1 0 R>>\nstartxref\n0\n%%EOF"
        )
        return SimpleUploadedFile(nombre, contenido, content_type="application/pdf")

    def test_pdf_fusionado_sin_adjunto_es_400(self):
        factura = self._factura()
        client = self._client(self.a["usuario"])
        resp = client.get(f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/pdf-fusionado/")
        self.assertEqual(resp.status_code, 400)

    def test_adjuntar_pdf_rechaza_archivo_que_no_es_pdf(self):
        factura = self._factura()
        client = self._client(self.a["usuario"])
        archivo = SimpleUploadedFile("factura.txt", b"no es un pdf", content_type="text/plain")
        resp = client.post(
            f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/adjuntar-pdf/", {"archivo": archivo}, format="multipart",
        )
        self.assertEqual(resp.status_code, 400, resp.data)
        factura.refresh_from_db()
        self.assertFalse(factura.pdf_adjunto)

    def test_adjuntar_pdf_de_otra_empresa_es_404(self):
        factura = self._factura()
        client_b = self._client(self.b["usuario"])
        resp = client_b.post(
            f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/adjuntar-pdf/", {"archivo": self._pdf_falso()}, format="multipart",
        )
        self.assertEqual(resp.status_code, 404)

    def test_adjuntar_y_fusionar_pdf_de_principio_a_fin(self):
        factura = self._factura()
        client = self._client(self.a["usuario"])

        subida = client.post(
            f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/adjuntar-pdf/", {"archivo": self._pdf_falso()}, format="multipart",
        )
        self.assertEqual(subida.status_code, 200, subida.data)
        self.assertTrue(subida.data["tiene_pdf_adjunto"])
        factura.refresh_from_db()
        self.assertTrue(bytes(factura.pdf_adjunto).startswith(b"%PDF"))
        self.assertEqual(factura.pdf_adjunto_nombre, "factura.pdf")

        detalle = client.get(f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/")
        self.assertTrue(detalle.data["tiene_pdf_adjunto"])
        self.assertNotIn("pdf_adjunto", detalle.data)

        fusion = client.get(f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/pdf-fusionado/")
        self.assertEqual(fusion.status_code, 200)
        self.assertEqual(fusion["Content-Type"], "application/pdf")
        self.assertTrue(fusion.content.startswith(b"%PDF"))

        from pypdf import PdfReader
        import io
        lector = PdfReader(io.BytesIO(fusion.content))
        # OC (1 página) + Recepción (1 página) + factura adjunta (1 página).
        self.assertEqual(len(lector.pages), 3)

    def test_fusion_no_consulta_por_renglon_de_sm(self):
        """EC-990: el nombre de un renglón de SM sin producto sale de la SM, que viene
        en la misma consulta de los renglones."""
        from produccion.models import OrdenProduccion, SalidaMaquila, SalidaMaquilaDetalle

        factura = self._factura()
        client = self._client(self.a["usuario"])
        subida = client.post(
            f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/adjuntar-pdf/", {"archivo": self._pdf_falso()}, format="multipart",
        )
        self.assertEqual(subida.status_code, 200, subida.data)
        base = {"empresa": self.a["empresa"], "sucursal": self.a["sucursal"]}
        sm = SalidaMaquila.objects.create(
            **base, op=OrdenProduccion.objects.create(**base, folio_op="OP-PDF-990"),
            centro_confeccion=factura.recepcion.proveedor or factura.oc.proveedor, folio="SM-PDF-990",
            fecha_envio=timezone.localdate(), total_piezas=6, total=6,
        )

        def agregar(cuantos):
            for _ in range(cuantos):
                RecepcionDetalle.objects.create(
                    recepcion=factura.recepcion, cantidad_recibida=1,
                    salida_maquila_detalle=SalidaMaquilaDetalle.objects.create(
                        salida=sm, descripcion="Bata muestra", cantidad=1, precio_unitario=1, importe=1),
                )

        def consultas():
            with CaptureQueriesContext(connection) as ctx:
                resp = client.get(f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/pdf-fusionado/")
            self.assertEqual(resp.status_code, 200)
            return len(ctx)

        agregar(1)
        con_uno = consultas()
        agregar(5)
        self.assertEqual(consultas(), con_uno)

    def test_listado_trae_oc_recepcion_y_no_hace_n_mas_1(self):
        factura = self._factura()
        client = self._client(self.a["usuario"])
        client.post(
            f"{FACTURAS_PROVEEDOR_URL}{factura.pk}/adjuntar-pdf/", {"archivo": self._pdf_falso()}, format="multipart",
        )
        with CaptureQueriesContext(connection) as una:
            resp = client.get(FACTURAS_PROVEEDOR_URL)
        self.assertEqual(resp.status_code, 200, resp.data)
        fila = next(f for f in resp.data["results"] if f["id"] == factura.pk) if "results" in resp.data \
            else next(f for f in resp.data if f["id"] == factura.pk)
        self.assertEqual(fila["oc_folio"], factura.oc.folio)
        self.assertEqual(fila["recepcion_folio"], factura.recepcion.folio)
        self.assertTrue(fila["tiene_pdf_adjunto"])
        self.assertNotIn("pdf_adjunto", fila)

        self._crear_oc_recepcion_y_factura_proveedor(
            self.a["empresa"], self.a["sucursal"], self.a["usuario"],
        )
        with CaptureQueriesContext(connection) as dos:
            client.get(FACTURAS_PROVEEDOR_URL)
        self.assertEqual(len(una), len(dos))


class FacturamaAccesoTests(TestCase):
    """Candado de la cuenta única de Facturama (``facturama/acceso.py``).

    Antes cualquier usuario autenticado de cualquier empresa podía timbrar con el
    RFC de la empresa dueña, tocar su catálogo o bajar el XML de cualquier CFDI.
    El servicio se sustituye por un mock: ninguna prueba sale a Facturama.
    """

    PRODUCTOS = "/api/v1/finanzas/facturama/productos/"
    CFDI = "/api/v1/finanzas/facturama/cfdi/"
    CFDI_XML = "/api/v1/finanzas/facturama/cfdi/xml/issued/abc123/"

    @classmethod
    def setUpTestData(cls):
        from seguridad.models import Permiso, UsuarioPermiso

        cls.duena = Empresa.objects.create(codigo="duena", razon_social="Dueña SA")
        cls.otra = Empresa.objects.create(codigo="otra", razon_social="Otra SA")
        cls.superusuario = Usuario.objects.create_superuser(
            username="root@fac.test", email="root@fac.test", password="x",
        )
        cls.admin_duena = Usuario.objects.create(
            username="admin@duena.test", email="admin@duena.test",
            empresa=cls.duena, is_admin_empresa=True,
        )
        cls.admin_otra = Usuario.objects.create(
            username="admin@otra.test", email="admin@otra.test",
            empresa=cls.otra, is_admin_empresa=True,
        )
        cls.usuario_duena = Usuario.objects.create(
            username="user@duena.test", email="user@duena.test", empresa=cls.duena,
        )
        cls.usuario_con_grant = Usuario.objects.create(
            username="grant@duena.test", email="grant@duena.test", empresa=cls.duena,
        )
        permiso = Permiso.objects.create(clave="R-FIN-FACTURAMA", nombre="Facturama")
        UsuarioPermiso.objects.create(
            usuario=cls.usuario_con_grant, permiso=permiso,
            tipo=UsuarioPermiso.TIPO_GRANT, empresa=cls.duena,
        )
        from nucleo.models import Moneda, Sucursal
        from terceros.models import Cliente

        Factura.objects.create(
            empresa=cls.duena, sucursal=Sucursal.objects.create(empresa=cls.duena, nombre="S"),
            cliente=Cliente.objects.create(empresa=cls.duena, nombre="C"),
            moneda=Moneda.objects.create(codigo_iso="MXN", nombre="Peso"), facturama_id="abc123",
        )

    def setUp(self):
        self.client = APIClient()
        self.servicio = MagicMock()
        self.servicio.get_products.return_value = []
        self.servicio.get_cfdi_file.return_value = {"Content": "PD94"}
        for viewset in (
            finanzas_views.FacturamaProductsViewSet,
            finanzas_views.FacturamaCfdiEmisionViewSet,
        ):
            parche = patch.object(viewset, "service_class", return_value=self.servicio)
            parche.start()
            self.addCleanup(parche.stop)

    def _get(self, usuario, url):
        self.client.force_authenticate(user=usuario)
        return self.client.get(url)

    def test_anonimo_no_entra(self):
        self.assertIn(self.client.get(self.PRODUCTOS).status_code, (401, 403))
        self.servicio.get_products.assert_not_called()

    def test_sin_empresa_configurada_solo_superusuario(self):
        with self.settings(FACTURAMA_EMPRESA_CODIGO=""):
            self.assertEqual(self._get(self.admin_duena, self.PRODUCTOS).status_code, 403)
            self.assertEqual(self._get(self.superusuario, self.PRODUCTOS).status_code, 200)

    def test_admin_de_otra_empresa_no_usa_la_cuenta(self):
        with self.settings(FACTURAMA_EMPRESA_CODIGO="duena"):
            self.assertEqual(self._get(self.admin_otra, self.PRODUCTOS).status_code, 403)
            self.client.force_authenticate(user=self.admin_otra)
            self.assertEqual(self.client.post(self.CFDI, {}, format="json").status_code, 403)
        self.servicio.get_products.assert_not_called()
        self.servicio.get_cfdi_file.assert_not_called()
        self.servicio.create_cfdi_emision.assert_not_called()

    def test_usuario_de_la_duena_sin_permiso_no_entra(self):
        with self.settings(FACTURAMA_EMPRESA_CODIGO="duena"):
            self.assertEqual(self._get(self.usuario_duena, self.PRODUCTOS).status_code, 403)

    def test_admin_y_grant_de_la_duena_si_entran(self):
        with self.settings(FACTURAMA_EMPRESA_CODIGO="duena"):
            self.assertEqual(self._get(self.admin_duena, self.PRODUCTOS).status_code, 200)
            self.assertEqual(self._get(self.usuario_con_grant, self.PRODUCTOS).status_code, 200)

    def test_descarga_cfdi_solo_de_registros_de_la_empresa_sin_permiso_facturama(self):
        # #606: sin R-FIN-FACTURAMA se descarga el CFDI de la propia empresa...
        self.assertEqual(self._get(self.usuario_duena, self.CFDI_XML).status_code, 200)
        self.servicio.get_cfdi_file.assert_called_once_with(
            file_format="xml", cfdi_type="issued", cfdi_id="abc123"
        )
        # ...pero no el de otra empresa, ni ids sin registro (nómina, recibidos).
        self.servicio.get_cfdi_file.reset_mock()
        self.assertEqual(self._get(self.admin_otra, self.CFDI_XML).status_code, 404)
        otro = "/api/v1/finanzas/facturama/cfdi/xml/payroll/zzz/"
        self.assertEqual(self._get(self.admin_duena, otro).status_code, 404)
        self.assertEqual(self._get(self.usuario_duena, otro.replace("cfdi/xml", "cfdi/acuse/pdf")).status_code, 404)
        self.servicio.get_cfdi_file.assert_not_called()

    def test_listar_cfdis_con_permiso_de_contabilidad_sin_r_fin_facturama(self):
        from seguridad.models import Permiso, UsuarioPermiso

        self.servicio.list_cfdis.return_value = [{"Id": "abc123"}]
        self.servicio.get_cfdi.return_value = {"Id": "abc123"}
        conta = Usuario.objects.create(username="conta@duena.test", email="conta@duena.test", empresa=self.duena)
        with self.settings(FACTURAMA_EMPRESA_CODIGO="duena"):
            self.assertEqual(self._get(conta, self.CFDI).status_code, 403)
            UsuarioPermiso.objects.create(
                usuario=conta, permiso=Permiso.objects.create(clave="R-CONTABILIDAD-FACTURACION", nombre="Fact"),
                tipo=UsuarioPermiso.TIPO_GRANT, empresa=self.duena,
            )
            r = self._get(conta, self.CFDI + "?rfc=XAXX010101000&otro=1")
            self.assertEqual(r.status_code, 200)
            self.servicio.list_cfdis.assert_called_once_with(rfc="XAXX010101000")  # filtros en lista blanca
            self.assertEqual(self._get(conta, self.CFDI + "abc123/").status_code, 200)
            self.assertEqual(self._get(self.admin_otra, self.CFDI).status_code, 403)

    def test_alta_de_cliente_solo_se_sube_a_facturama_desde_la_duena(self):
        from nucleo.models import SatUsoCfdi
        from terceros import facturama

        # Completo para Facturama (#659): si la otra empresa no lo sube es por el
        # candado de la cuenta, no porque le falte algún dato.
        completo = {
            "razon_social": "CLI SA DE CV", "rfc": "URE180429TM6", "correo": "pagos@cli.test",
            "codigo_postal": "64000",
            "sat_regimen_fiscal": SatRegimenFiscal.objects.create(codigo="601", descripcion="General").pk,
            "sat_uso_cfdi": SatUsoCfdi.objects.create(codigo="G03", descripcion="Gastos").pk,
        }
        with self.settings(FACTURAMA_EMPRESA_CODIGO="duena"), patch(
            "terceros.facturama.FacturamaService"
        ) as servicio:
            servicio.return_value.client.post.return_value = {"Id": "x"}
            alta_facturama = servicio.return_value.client.post
            self.client.force_authenticate(user=self.admin_otra)
            r = self.client.post(
                "/api/v1/terceros/clientes/", {**completo, "nombre": "Cliente otra"}, format="json",
            )
            self.assertEqual(r.status_code, 201, r.content)
            self.assertEqual(facturama.faltantes(Cliente.objects.get(pk=r.data["id"])), [])
            self.assertIs(r.data["facturama_sincronizado"], False)
            alta_facturama.assert_not_called()

            self.client.force_authenticate(user=self.admin_duena)
            r = self.client.post(
                "/api/v1/terceros/clientes/", {**completo, "nombre": "Cliente dueña"}, format="json",
            )
            self.assertEqual(r.status_code, 201, r.content)
            self.assertTrue(r.data["facturama_sincronizado"])
            alta_facturama.assert_called_once()

    def test_paginas_core_de_facturama_solo_superusuario(self):
        for url in ("/core/terceros/validar-rfc/", "/core/terceros/crear-cliente/"):
            self.client.force_login(self.admin_duena)
            self.assertEqual(self.client.get(url).status_code, 403, url)
            self.client.force_login(self.superusuario)
            self.assertEqual(self.client.get(url).status_code, 200, url)


FACTURAS_URL = "/api/v1/finanzas/facturas/"


class FacturasAislamientoY500Tests(FinanzasBase):
    """#337/#342: pedido, serie y talla de otra empresa se rechazan sin revelar
    que existen. #340: entradas corregibles → 4xx, nunca 500."""

    def _payload(self, pedido_id, talla_id, cantidad=1):
        return {"pedido": pedido_id, "factura_detalles": [{"pedido_detalle_talla": talla_id, "cantidad": cantidad}]}

    def _factura_a(self):
        resp = self._client(self.a["usuario"]).post(
            ONBOARDING_URL, self._payload(self.a["pedido"].pk, self.a["talla_pedido"].pk), format="json"
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        return Factura.objects.get(pk=resp.data["id"])

    # --- #342: enumeración --------------------------------------------------

    def test_pedido_ajeno_e_inexistente_responden_igual(self):
        client = self._client(self.a["usuario"])
        ajeno = client.post(ONBOARDING_URL, self._payload(self.b["pedido"].pk, self.b["talla_pedido"].pk), format="json")
        inexistente = client.post(ONBOARDING_URL, self._payload(999999, self.b["talla_pedido"].pk), format="json")

        self.assertEqual(ajeno.status_code, inexistente.status_code)
        self.assertEqual(
            str(ajeno.data["pedido"]).replace(str(self.b["pedido"].pk), "X"),
            str(inexistente.data["pedido"]).replace("999999", "X"),
        )

    def test_talla_ajena_e_inexistente_responden_igual(self):
        client = self._client(self.a["usuario"])
        ajena = client.post(ONBOARDING_URL, self._payload(self.a["pedido"].pk, self.b["talla_pedido"].pk), format="json")
        inexistente = client.post(ONBOARDING_URL, self._payload(self.a["pedido"].pk, 999999), format="json")

        self.assertEqual(ajena.status_code, 400)
        self.assertEqual(
            str(ajena.data).replace(str(self.b["talla_pedido"].pk), "X"),
            str(inexistente.data).replace("999999", "X"),
        )
        self.assertFalse(Factura.objects.exists())

    # --- #337: PATCH y lectura ----------------------------------------------

    def test_patch_con_pedido_o_serie_de_otra_empresa_no_persiste(self):
        factura = self._factura_a()
        serie_b = SerieFolio.objects.get(empresa=self.b["empresa"], tipo_documento="Factura")
        client = self._client(self.a["usuario"])

        for body in ({"pedido": self.b["pedido"].pk}, {"serie_folio": serie_b.pk}):
            with self.subTest(body=body):
                resp = client.patch(f"{FACTURAS_URL}{factura.pk}/", body, format="json")

                self.assertEqual(resp.status_code, 400, resp.data)
        factura.refresh_from_db()
        self.assertEqual(factura.pedido_id, self.a["pedido"].pk)
        self.assertNotEqual(factura.serie_folio_id, serie_b.pk)

    def test_lectura_no_expone_un_pedido_ajeno_ya_ligado(self):
        factura = self._factura_a()
        Factura.objects.filter(pk=factura.pk).update(pedido=self.b["pedido"])
        client = self._client(self.a["usuario"])

        desglose = client.get(f"{FACTURAS_URL}{factura.pk}/desglose/").data
        detalle = client.get(f"{FACTURAS_URL}{factura.pk}/").data

        self.assertIsNone(desglose["pedido"])
        self.assertIsNone(desglose["avance_pedido"])
        self.assertNotEqual(desglose["receptor"]["correo_facturas"], self.b["pedido"].correo_facturas)
        self.assertNotEqual(detalle["correo_facturas"], self.b["pedido"].correo_facturas)

    # --- #340: 500 → 4xx ----------------------------------------------------

    def test_linea_sin_cantidad_responde_400(self):
        resp = self._client(self.a["usuario"]).post(
            ONBOARDING_URL,
            {"pedido": self.a["pedido"].pk, "factura_detalles": [{"pedido_detalle_talla": self.a["talla_pedido"].pk}]},
            format="json",
        )

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("factura_detalles", resp.data)

    def test_sin_serie_de_factura_responde_400_sin_crear_nada(self):
        SerieFolio.objects.filter(empresa=self.a["empresa"]).delete()
        client = self._client(self.a["usuario"])

        onboarding = client.post(ONBOARDING_URL, self._payload(self.a["pedido"].pk, self.a["talla_pedido"].pk), format="json")
        desde_pedido = client.post(DESDE_PEDIDO_URL, {"pedido": self.a["pedido"].pk}, format="json")

        for resp in (onboarding, desde_pedido):
            self.assertEqual(resp.status_code, 400, resp.data)
            self.assertIn("serie_folio", resp.data)
        self.assertFalse(Factura.objects.exists())

    def test_post_y_put_genericos_responden_405(self):
        factura = self._factura_a()
        client = self._client(self.a["usuario"])
        body = self._payload(self.a["pedido"].pk, self.a["talla_pedido"].pk)

        self.assertEqual(client.post(FACTURAS_URL, body, format="json").status_code, 405)
        self.assertEqual(client.put(f"{FACTURAS_URL}{factura.pk}/", body, format="json").status_code, 405)
        self.assertEqual(Factura.objects.count(), 1)


class FacturasReglasDeEstadoTests(FinanzasBase):
    """#338: PATCH solo cambia fecha_vencimiento/observaciones. #339: solo se
    elimina en Borrador. #341: el alta ignora serie_folio/activo/fecha_emision."""

    def _factura(self, **extra):
        body = {"pedido": self.a["pedido"].pk,
                "factura_detalles": [{"pedido_detalle_talla": self.a["talla_pedido"].pk, "cantidad": 1}], **extra}
        resp = self._client(self.a["usuario"]).post(ONBOARDING_URL, body, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        return Factura.objects.get(pk=resp.data["id"])

    def _patch(self, factura, body):
        return self._client(self.a["usuario"]).patch(f"{FACTURAS_URL}{factura.pk}/", body, format="json")

    def _emitir(self, factura):
        Factura.objects.filter(pk=factura.pk).update(estatus=Factura.FacturaStatus.EMITIDA)
        factura.refresh_from_db()
        return factura

    # --- #338 -----------------------------------------------------------------

    def test_reactivar_una_factura_eliminada_responde_400(self):
        factura = self._factura()
        self.assertEqual(self._client(self.a["usuario"]).delete(f"{FACTURAS_URL}{factura.pk}/").status_code, 204)

        resp = self._patch(factura, {"activo": True})

        self.assertIn(resp.status_code, (400, 404), resp.data)
        factura.refresh_from_db()
        self.assertFalse(factura.activo)

    def test_emitida_no_cambia_pedido_ni_renglones(self):
        factura = self._emitir(self._factura())

        for body in ({"pedido": None},
                     {"factura_detalles": [{"pedido_detalle_talla": self.a["talla_pedido"].pk, "cantidad": 1}]}):
            with self.subTest(body=list(body)):
                self.assertEqual(self._patch(factura, body).status_code, 400)
        factura.refresh_from_db()
        self.assertEqual(factura.pedido_id, self.a["pedido"].pk)

    def test_emitida_edita_vencimiento_y_notas_e_ignora_fecha_emision(self):
        factura = self._emitir(self._factura())
        emision = factura.fecha_emision

        resp = self._patch(factura, {"fecha_vencimiento": "2026-12-31", "observaciones": "OK", "fecha_emision": "2020-01-01"})

        self.assertEqual(resp.status_code, 200, resp.data)
        factura.refresh_from_db()
        self.assertEqual(str(factura.fecha_vencimiento), "2026-12-31")
        self.assertEqual(factura.observaciones, "OK")
        self.assertEqual(factura.fecha_emision, emision)

    def test_cancelada_no_se_edita(self):
        factura = self._factura()
        Factura.objects.filter(pk=factura.pk).update(estatus=Factura.FacturaStatus.CANCELADA)

        self.assertEqual(self._patch(factura, {"observaciones": "x"}).status_code, 400)

    # --- #339 -----------------------------------------------------------------

    def test_eliminar_solo_en_borrador(self):
        emitida = self._emitir(self._factura())
        client = self._client(self.a["usuario"])

        resp = client.delete(f"{FACTURAS_URL}{emitida.pk}/")

        self.assertEqual(resp.status_code, 400, resp.data)
        emitida.refresh_from_db()
        self.assertTrue(emitida.activo)

    def test_pendiente_de_cobro_emitida_no_se_elimina_y_su_cxc_queda(self):
        self._crear_cuentas_contables(self.a["empresa"])
        CuentaContable.objects.create(
            empresa=self.a["empresa"], codigo="2080", nombre="IVA trasladado",
            tipo=CuentaContable.CuentaTipo.PASIVO,
        )
        resp = self._client(self.a["usuario"]).post(
            PENDIENTE_COBRO_URL,
            {"cliente": self.a["cliente"].pk, "moneda": self.moneda.pk,
             "subtotal": "10.00", "impuestos": "1.60", "total": "11.60"},
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.data)
        factura = Factura.objects.get(pk=resp.data.get("id") or resp.data["factura"]["id"])

        borrado = self._client(self.a["usuario"]).delete(f"{FACTURAS_URL}{factura.pk}/")

        self.assertEqual(borrado.status_code, 400, borrado.data)
        factura.refresh_from_db()
        self.assertTrue(factura.activo)
        self.assertTrue(CuentaPorCobrar.objects.filter(factura=factura, saldo__gt=0).exists())

    # --- #341 -----------------------------------------------------------------

    def test_alta_ignora_serie_activo_y_fecha_emision(self):
        serie_pedido = SerieFolio.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], tipo_documento="Pedido", serie="P",
        )
        serie_factura = SerieFolio.objects.get(empresa=self.a["empresa"], tipo_documento="Factura")

        factura = self._factura(serie_folio=serie_pedido.pk, activo=False, fecha_emision="2020-01-01")

        self.assertTrue(factura.activo)
        self.assertEqual(factura.serie_folio_id, serie_factura.pk)
        self.assertEqual(factura.fecha_emision, timezone.localdate())


class FacturaListadoLigeroTests(FinanzasBase):
    """``GET /facturas/`` (y ``onboarding/`` sin ``?pedido=``) devuelve la tabla
    con campos planos, sin renglones y con un número fijo de consultas."""

    LISTADO_URL = "/api/v1/finanzas/facturas/"

    def _facturar(self, cantidad=3, talla_pedido=None):
        resp = self._client(self.a["usuario"]).post(
            ONBOARDING_URL,
            {
                "pedido": self.a["pedido"].pk,
                "factura_detalles": [
                    {
                        "pedido_detalle_talla": (talla_pedido or self.a["talla_pedido"]).pk,
                        "cantidad": cantidad,
                    }
                ],
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        return resp.data["id"]

    def _listar(self, url=None, params=None, user=None):
        resp = self._client(user or self.a["usuario"]).get(url or self.LISTADO_URL, params or {})
        self.assertEqual(resp.status_code, 200, resp.data)
        return resp.data

    def test_campos_de_la_tabla(self):
        vendedor = Usuario.objects.create(
            username="vende@acme.test", email="vende@acme.test", empresa=self.a["empresa"],
            first_name="Ana", last_name="Ruiz",
        )
        cotizacion = Cotizacion.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], cliente=self.a["cliente"],
            moneda=self.moneda, vendedor=vendedor,
        )
        Pedido.objects.filter(pk=self.a["pedido"].pk).update(cotizacion=cotizacion)
        self._facturar(cantidad=2)

        fila = self._listar()[0]
        self.assertEqual(set(fila), {
            "id", "folio", "estatus", "activo", "fecha_emision", "fecha_vencimiento", "pedido",
            "pedido_folio", "cliente", "cliente_nombre", "vendedor", "vendedor_nombre",
            "cantidad", "precio_unitario", "subtotal", "impuestos", "total", "moneda",
            "moneda_nombre", "cfdi_uuid", "cfdi_cancelacion_solicitada", "cfdi_cancelacion_motivo",
            "cfdi_cancelado", "cfdi_pendiente",
        })
        self.assertEqual(fila["pedido_folio"], "PED-acme")
        self.assertEqual(fila["cliente_nombre"], "Cliente acme")
        self.assertEqual(fila["vendedor"], vendedor.pk)
        self.assertEqual(fila["vendedor_nombre"], "Ana Ruiz")
        self.assertEqual(fila["cantidad"], 2)
        self.assertEqual(fila["precio_unitario"], "100.00")
        self.assertEqual(fila["subtotal"], "200.00")
        self.assertEqual(fila["total"], "232.00")
        self.assertEqual(fila["moneda_nombre"], "MXN")

    def test_flags_cfdi_reflejan_la_factura(self):
        FLAGS = ("cfdi_cancelacion_solicitada", "cfdi_cancelado", "cfdi_pendiente")
        base = dict.fromkeys(FLAGS, False)
        self._facturar()
        fila = self._listar()[0]
        self.assertEqual({f: fila[f] for f in FLAGS}, base)
        for flag in FLAGS:
            with self.subTest(flag):
                factura = Factura.objects.create(
                    empresa=self.a["empresa"], sucursal=self.a["sucursal"], cliente=self.a["cliente"],
                    moneda=self.moneda, folio=f"F-{flag}", **{flag: True},
                )
                fila = next(f for f in self._listar() if f["id"] == factura.pk)
                self.assertEqual({f: fila[f] for f in FLAGS}, {**base, flag: True})

    def test_sin_vendedor_ni_pedido(self):
        Factura.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], cliente=self.a["cliente"],
            moneda=self.moneda, folio="F-MONTO",
        )
        fila = self._listar()[0]
        self.assertIsNone(fila["pedido"])
        self.assertIsNone(fila["pedido_folio"])
        self.assertIsNone(fila["vendedor"])
        self.assertIsNone(fila["vendedor_nombre"])
        self.assertEqual(fila["cantidad"], 0)
        self.assertIsNone(fila["precio_unitario"])

    def test_precio_nulo_si_hay_varios_precios(self):
        talla_xl = PedidoDetalleTalla.objects.create(
            pedido_detalle=self.a["detalle"], talla=Talla.objects.create(nombre="XL"),
            cantidad=2, precio_unitario=Decimal("120.00"),
        )
        resp = self._client(self.a["usuario"]).post(
            ONBOARDING_URL,
            {
                "pedido": self.a["pedido"].pk,
                "factura_detalles": [
                    {"pedido_detalle_talla": self.a["talla_pedido"].pk, "cantidad": 1},
                    {"pedido_detalle_talla": talla_xl.pk, "cantidad": 2},
                ],
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        fila = self._listar()[0]
        self.assertEqual(fila["cantidad"], 3)
        self.assertIsNone(fila["precio_unitario"])
        self.assertEqual(fila["subtotal"], "340.00")

    def test_consultas_fijas_sin_importar_cuantas_facturas(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        self._facturar(cantidad=1)
        client = self._client(self.a["usuario"])
        with CaptureQueriesContext(connection) as una:
            client.get(self.LISTADO_URL)
        self._facturar(cantidad=1)
        self._facturar(cantidad=1)
        with CaptureQueriesContext(connection) as tres:
            data = client.get(self.LISTADO_URL).data
        self.assertEqual(len(data), 3)
        self.assertGreater(len(una.captured_queries), 0)
        self.assertEqual(len(una.captured_queries), len(tres.captured_queries))

    def test_filtro_saldo_pendiente_no_duplica_piezas(self):
        factura_id = self._facturar(cantidad=2)
        factura = Factura.objects.get(pk=factura_id)
        # Una sola CxC por factura (``uq_cxc_factura``, #369).
        CuentaPorCobrar.objects.create(
            empresa=self.a["empresa"], cliente=self.a["cliente"], factura=factura,
            total=Decimal("100.00"), saldo=Decimal("100.00"),
        )
        data = self._listar(params={"saldo_pendiente": "true"})
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["cantidad"], 2)

    def test_filtro_saldo_pendiente_excluye_cxc_cancelada(self):
        factura = Factura.objects.get(pk=self._facturar(cantidad=1))
        CuentaPorCobrar.objects.create(
            empresa=self.a["empresa"], cliente=self.a["cliente"], factura=factura,
            total=Decimal("100.00"), saldo=Decimal("100.00"), estatus=CuentaPorCobrar.EstatusCxC.CANCELADA,
        )
        self.assertEqual(self._listar(params={"saldo_pendiente": "true"}), [])

    def test_onboarding_sin_pedido_usa_el_mismo_listado(self):
        self._facturar(cantidad=1)
        self.assertEqual(self._listar(url=ONBOARDING_URL), self._listar())

    def test_no_lista_facturas_de_otra_empresa(self):
        self._facturar(cantidad=1)
        self.assertEqual(self._listar(user=self.b["usuario"]), [])

    def test_el_detalle_sigue_completo(self):
        factura_id = self._facturar(cantidad=1)
        detalle = self._client(self.a["usuario"]).get(f"{self.LISTADO_URL}{factura_id}/").data
        self.assertIn("factura_detalles", detalle)
        self.assertEqual(len(detalle["factura_detalles"]), 1)


class FacturasActivoEnListadoYDesgloseTests(FinanzasBase):
    """#351: el listado ligero y el desglose exponen ``activo``. Desde #1664 la eliminada
    solo llega al listado con ``?activo=false``."""

    def _filas(self, resp):
        data = resp.data
        return data["results"] if isinstance(data, dict) and "results" in data else data

    def test_factura_eliminada_se_distingue_en_listado_y_desglose(self):
        client = self._client(self.a["usuario"])
        crea = client.post(ONBOARDING_URL, {
            "pedido": self.a["pedido"].pk,
            "factura_detalles": [{"pedido_detalle_talla": self.a["talla_pedido"].pk, "cantidad": 1}],
        }, format="json")
        self.assertEqual(crea.status_code, 200, crea.data)
        factura_id = crea.data["id"]
        self.assertTrue(client.get(f"{FACTURAS_URL}{factura_id}/desglose/").data["activo"])

        self.assertEqual(client.delete(f"{FACTURAS_URL}{factura_id}/").status_code, 204)

        for url in (FACTURAS_URL, ONBOARDING_URL):
            with self.subTest(url=url):
                self.assertNotIn(factura_id, [f["id"] for f in self._filas(client.get(url))])
                fila = next(f for f in self._filas(client.get(url, {"activo": "false"})) if f["id"] == factura_id)
                self.assertIs(fila["activo"], False)
        self.assertIs(client.get(f"{FACTURAS_URL}{factura_id}/desglose/").data["activo"], False)


class PolizaCimientosTests(FinanzasBase):
    """Fecha contable fijable, folio atómico por serie, contrapóliza enganchable
    y una póliza contabilizada que ya no se puede editar."""

    def _poliza(self, empresa, sucursal, **extra):
        return Poliza.objects.create(empresa=empresa, sucursal=sucursal, **extra)

    # --- Fecha contable -----------------------------------------------------

    def test_la_fecha_contable_se_puede_fijar_al_crear(self):
        """Con ``auto_now_add`` toda póliza quedaba fechada el día de captura."""
        contable = date(2026, 1, 15)
        poliza = self._poliza(self.a["empresa"], self.a["sucursal"], fecha=contable)
        poliza.refresh_from_db()
        self.assertEqual(poliza.fecha, contable)

    def test_sin_fecha_explicita_usa_el_dia_de_hoy(self):
        poliza = self._poliza(self.a["empresa"], self.a["sucursal"])
        poliza.refresh_from_db()
        self.assertEqual(poliza.fecha, timezone.localdate())

    def test_created_at_y_updated_at_existen_y_se_mueven(self):
        """Sin ellos, ``PolizaService`` no podía incluirlos en update_fields."""
        poliza = self._poliza(self.a["empresa"], self.a["sucursal"])
        self.assertIsNotNone(poliza.created_at)
        primera = poliza.updated_at

        poliza.concepto = "reclasificado"
        poliza.save(update_fields=["concepto", "updated_at"])
        poliza.refresh_from_db()
        self.assertGreaterEqual(poliza.updated_at, primera)

    def test_str_no_revienta_sin_folio(self):
        """``folio`` es nullable y el POST manual no lo exige: ``return self.folio``
        lanzaba TypeError en el admin y en los logs."""
        poliza = self._poliza(self.a["empresa"], self.a["sucursal"])
        self.assertEqual(str(poliza), f"Póliza {poliza.pk}")
        poliza.folio = "POL-000009"
        self.assertEqual(str(poliza), "POL-000009")

    # --- Folio --------------------------------------------------------------

    def test_folio_consecutivo_y_autoprovision_de_la_serie(self):
        from nucleo.models import SerieFolio
        from finanzas.utils.folios import generate_poliza_folio

        empresa, sucursal = self.a["empresa"], self.a["sucursal"]
        self.assertFalse(
            SerieFolio.objects.filter(sucursal=sucursal, tipo_documento="Poliza").exists()
        )

        primero, consec_1 = generate_poliza_folio(empresa, sucursal)
        segundo, consec_2 = generate_poliza_folio(empresa, sucursal)

        self.assertEqual(primero, "POL-000001")
        self.assertEqual(segundo, "POL-000002")
        self.assertEqual((consec_1, consec_2), (1, 2))
        # La serie de Factura que crea ``_tenant`` no se toca.
        self.assertEqual(
            SerieFolio.objects.get(sucursal=sucursal, tipo_documento="Factura").folio_actual, 0
        )

    def test_folio_reusa_una_serie_de_poliza_ya_configurada(self):
        from nucleo.models import SerieFolio
        from finanzas.utils.folios import generate_poliza_folio

        SerieFolio.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"],
            tipo_documento="POLIZA", serie="DIARIO", folio_actual=40, relleno_ceros=4,
        )
        folio, consecutivo = generate_poliza_folio(self.a["empresa"], self.a["sucursal"])
        self.assertEqual((folio, consecutivo), ("DIARIO-0041", 41))
        self.assertEqual(SerieFolio.objects.filter(tipo_documento__iexact="poliza").count(), 1)

    def test_folio_reabre_una_serie_desactivada(self):
        """``resolve`` solo ve las activas, pero la fila sigue ocupando la
        combinación única: sin reabrirla el folio quedaba inalcanzable."""
        from nucleo.models import SerieFolio
        from finanzas.utils.folios import generate_poliza_folio

        SerieFolio.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"],
            tipo_documento="Poliza", serie="POL", folio_actual=7, activo=False,
        )
        folio, consecutivo = generate_poliza_folio(self.a["empresa"], self.a["sucursal"])
        self.assertEqual((folio, consecutivo), ("POL-000008", 8))

    def test_el_folio_es_independiente_por_sucursal(self):
        from finanzas.utils.folios import generate_poliza_folio

        _, consec_a = generate_poliza_folio(self.a["empresa"], self.a["sucursal"])
        _, consec_b = generate_poliza_folio(self.b["empresa"], self.b["sucursal"])
        self.assertEqual((consec_a, consec_b), (1, 1))

    # --- Folio único por empresa (#1573) -----------------------------------

    def _otra_sucursal(self):
        return Sucursal.objects.create(empresa=self.a["empresa"], codigo="S73", nombre="Sucursal 1573")

    def test_las_sucursales_de_la_empresa_comparten_el_consecutivo(self):
        from nucleo.models import SerieFolio
        from finanzas.utils.folios import generate_poliza_folio

        empresa, sucursal, otra = self.a["empresa"], self.a["sucursal"], self._otra_sucursal()
        folios = [generate_poliza_folio(empresa, suc)[0] for suc in (sucursal, otra, sucursal, otra)]
        self.assertEqual(folios, ["POL-000001", "POL-000002", "POL-000003", "POL-000004"])
        self.assertEqual(
            SerieFolio.objects.filter(empresa=empresa, tipo_documento__iexact="poliza").count(), 1)

    def test_usa_la_serie_activa_mas_antigua_de_la_empresa(self):
        from nucleo.models import SerieFolio
        from finanzas.utils.folios import generate_poliza_folio

        otra = self._otra_sucursal()
        SerieFolio.objects.create(
            empresa=self.a["empresa"], sucursal=otra, tipo_documento="Poliza", serie="POL", folio_actual=5)
        SerieFolio.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], tipo_documento="Poliza", serie="POL",
            folio_actual=9)
        self.assertEqual(generate_poliza_folio(self.a["empresa"], self.a["sucursal"]), ("POL-000006", 6))

    def test_salta_los_folios_que_ya_usa_otra_poliza_de_la_empresa(self):
        from nucleo.models import SerieFolio
        from finanzas.utils.folios import generate_poliza_folio

        for folio in ("POL-000001", "POL-000002"):
            self._poliza(self.a["empresa"], self.a["sucursal"], folio=folio)
        # Otra empresa con el mismo folio no cuenta.
        self._poliza(self.b["empresa"], self.b["sucursal"], folio="POL-000003")
        self.assertEqual(generate_poliza_folio(self.a["empresa"], self._otra_sucursal()), ("POL-000003", 3))
        self.assertEqual(
            SerieFolio.objects.get(empresa=self.a["empresa"], tipo_documento__iexact="poliza").folio_actual, 3)

    def test_la_base_rechaza_un_folio_repetido_en_la_empresa(self):
        self._poliza(self.a["empresa"], self.a["sucursal"], folio="POL-000001")
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self._poliza(self.a["empresa"], self._otra_sucursal(), folio="POL-000001")
        # Otra empresa sí puede tenerlo, y sin folio no choca.
        self._poliza(self.b["empresa"], self.b["sucursal"], folio="POL-000001")
        self._poliza(self.a["empresa"], self.a["sucursal"])
        self._poliza(self.a["empresa"], self.a["sucursal"])

    def test_el_alta_manual_asigna_el_folio_y_no_acepta_el_del_cliente(self):
        client = self._client(self.a["usuario"])
        datos = {"sucursal": self.a["sucursal"].pk, "concepto": "Manual", "folio": "MIO-1", "folio_consecutivo": 99}
        primera = client.post(POLIZAS_URL, datos, format="json")
        segunda = client.post(POLIZAS_URL, {**datos, "sucursal": self._otra_sucursal().pk}, format="json")
        self.assertEqual((primera.status_code, segunda.status_code), (201, 201), (primera.data, segunda.data))
        self.assertEqual(
            [(r.data["folio"], r.data["folio_consecutivo"]) for r in (primera, segunda)],
            [("POL-000001", 1), ("POL-000002", 2)],
        )
        resp = client.patch(f"{POLIZAS_URL}{primera.data['id']}/", {"folio": "POL-000002"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(Poliza.objects.get(pk=primera.data["id"]).folio, "POL-000001")

    def test_migracion_deja_los_folios_listos_para_la_restriccion(self):
        import importlib

        from django.apps import apps as global_apps
        from nucleo.models import SerieFolio

        migracion = importlib.import_module("finanzas.migrations.0057_poliza_folio_unico_por_empresa")
        with connection.cursor() as cursor:
            cursor.execute("ALTER TABLE polizas DROP CONSTRAINT uq_poliza_empresa_folio")
        otra = self._otra_sucursal()
        primera, segunda, tercera = (
            self._poliza(self.a["empresa"], suc, folio="POL-000001") for suc in (self.a["sucursal"], otra, otra)
        )
        ajena = self._poliza(self.b["empresa"], self.b["sucursal"], folio="POL-000001")
        principal = SerieFolio.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], tipo_documento="Poliza", serie="POL",
            folio_actual=3)
        SerieFolio.objects.create(
            empresa=self.a["empresa"], sucursal=otra, tipo_documento="POLIZA", serie="POL", folio_actual=7)

        migracion.folios_unicos_por_empresa(global_apps, None)

        folios = dict(Poliza.objects.values_list("pk", "folio"))
        self.assertEqual(
            [folios[p.pk] for p in (primera, segunda, tercera, ajena)],
            ["POL-000001", f"POL-000001-{segunda.pk}", f"POL-000001-{tercera.pk}", "POL-000001"],
        )
        principal.refresh_from_db()
        self.assertEqual(principal.folio_actual, 7)
        with connection.cursor() as cursor:
            # Las FK de Django son diferidas: sin esto Postgres no deja alterar la tabla.
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
            cursor.execute("ALTER TABLE polizas ADD CONSTRAINT uq_poliza_empresa_folio UNIQUE (empresa_id, folio)")

    def test_consumir_siguiente_folio_sigue_devolviendo_solo_el_folio(self):
        """El shim que ya usaban Factura, OC y producción no cambia de forma."""
        from finanzas.utils.folios import generate_factura_folio

        self.assertEqual(generate_factura_folio(self.a["empresa"], self.a["sucursal"]), "A-000001")

    # --- Contrapóliza -------------------------------------------------------

    def test_una_poliza_solo_admite_una_reversa(self):
        original = self._poliza(self.a["empresa"], self.a["sucursal"], folio="POL-1")
        self._poliza(self.a["empresa"], self.a["sucursal"], folio="POL-2", poliza_reversa_de=original)

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self._poliza(
                    self.a["empresa"], self.a["sucursal"], folio="POL-3",
                    poliza_reversa_de=original,
                )

    def test_no_se_puede_borrar_el_original_dejando_viva_su_reversa(self):
        original = self._poliza(self.a["empresa"], self.a["sucursal"], folio="POL-1")
        self._poliza(self.a["empresa"], self.a["sucursal"], folio="POL-2", poliza_reversa_de=original)

        with self.assertRaises(ProtectedError):
            original.delete()

    # --- Edición de una póliza cerrada --------------------------------------

    def test_no_se_puede_editar_una_poliza_contabilizada(self):
        """Antes un PATCH podía cambiarle hasta el ``estatus``, saltándose el
        service que es quien exige el cuadre."""
        poliza = self._poliza(
            self.a["empresa"], self.a["sucursal"], folio="POL-1",
            estatus=Poliza.PolizaStatus.CONTABILIZADA,
        )
        resp = self._client(self.a["usuario"]).patch(
            f"{POLIZAS_URL}{poliza.pk}/", {"concepto": "editado"}, format="json"
        )
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("estatus", resp.data)
        poliza.refresh_from_db()
        self.assertIsNone(poliza.concepto)

    def test_no_se_puede_editar_una_poliza_cancelada(self):
        poliza = self._poliza(
            self.a["empresa"], self.a["sucursal"], folio="POL-1",
            estatus=Poliza.PolizaStatus.CANCELADA,
        )
        resp = self._client(self.a["usuario"]).patch(
            f"{POLIZAS_URL}{poliza.pk}/", {"concepto": "editado"}, format="json"
        )
        self.assertEqual(resp.status_code, 400, resp.data)

    def test_una_poliza_en_borrador_si_se_edita(self):
        poliza = self._poliza(self.a["empresa"], self.a["sucursal"], folio="POL-1")
        resp = self._client(self.a["usuario"]).patch(
            f"{POLIZAS_URL}{poliza.pk}/", {"concepto": "editado"}, format="json"
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        poliza.refresh_from_db()
        self.assertEqual(poliza.concepto, "editado")


class PolizaCicloEC1006Tests(FinanzasBase):
    """Alta, contabilización, cancelación y reportes de pólizas manuales
    (#1560, #1561, #1563, #1564)."""

    def setUp(self):
        self.cargo, self.abono, self.centro = self._crear_cuentas_contables(self.a["empresa"])
        self.client_a = self._client(self.a["usuario"])

    def _poliza(self, estatus=Poliza.PolizaStatus.BORRADOR, lineas=True, fecha=None, **extra):
        poliza = Poliza.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], centro_costo=self.centro,
            estatus=estatus, fecha=fecha or timezone.localdate(), **extra,
        )
        if lineas:
            PolizaDetalle.objects.create(poliza=poliza, cuenta_contable=self.cargo, cargo=Decimal("100.00"), orden=1)
            PolizaDetalle.objects.create(poliza=poliza, cuenta_contable=self.abono, abono=Decimal("100.00"), orden=2)
        return poliza

    def _contabilizar(self, poliza):
        return self.client_a.post(f"{POLIZAS_URL}{poliza.pk}/contabilizar/", {}, format="json")

    def _cancelar(self, poliza, motivo=MOTIVO_PRUEBA):
        return self.client_a.post(f"{POLIZAS_URL}{poliza.pk}/cancelar/", {"motivo": motivo}, format="json")

    # -- #1563: importes de cada línea en el alta ----------------------------

    def test_alta_con_importes_invalidos_responde_400_en_la_linea(self):
        casos = [("100.00", "100.00"), ("0.00", "0.00"), ("-100.00", "0.00"), ("0.00", "-5.00"), (None, None)]
        for cargo, abono in casos:
            with self.subTest(cargo=cargo, abono=abono):
                linea = {"cuenta_contable": self.cargo.pk}
                if cargo is not None:
                    linea.update(cargo=cargo, abono=abono)
                resp = self.client_a.post(POLIZAS_URL, {
                    "sucursal": self.a["sucursal"].pk,
                    "poliza_detalles": [
                        {"cuenta_contable": self.abono.pk, "abono": "10.00"},
                        linea,
                    ],
                }, format="json")
                self.assertEqual(resp.status_code, 400, resp.data)
                # DRF 3.18 (``LIST_SERIALIZER_ERRORS_AS_DICT``): solo las líneas con error,
                # por índice; en el JSON que recibe el frontend las llaves son texto.
                errores = resp.json()["poliza_detalles"]
                self.assertEqual(set(errores), {"1"}, errores)  # la primera línea es válida
                self.assertTrue(set(errores["1"]) & {"cargo", "abono"}, errores)
        self.assertFalse(Poliza.objects.exists())

    def test_alta_con_lineas_validas_sigue_respondiendo_201(self):
        resp = self.client_a.post(POLIZAS_URL, {
            "sucursal": self.a["sucursal"].pk,
            "poliza_detalles": [
                {"cuenta_contable": self.cargo.pk, "cargo": "100.00", "abono": "0.00"},
                {"cuenta_contable": self.abono.pk, "abono": "100.00"},
            ],
        }, format="json")
        self.assertEqual(resp.status_code, 201, resp.data)

    # -- #1564: reglas al contabilizar ---------------------------------------

    def test_contabilizar_sin_lineas_responde_400(self):
        poliza = self._poliza(lineas=False)
        resp = self._contabilizar(poliza)
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("poliza_detalles", resp.data)
        poliza.refresh_from_db()
        self.assertEqual(poliza.estatus, Poliza.PolizaStatus.BORRADOR)

    def test_contabilizar_rechaza_cuentas_que_el_motor_rechaza(self):
        otra_empresa, _, _ = self._crear_cuentas_contables(self.b["empresa"])
        casos = {
            "agrupacion": {"acepta_movimientos": False},
            "baja": {"activo": False},
        }
        for nombre, cambios in casos.items():
            with self.subTest(nombre):
                poliza = self._poliza()
                CuentaContable.objects.filter(pk=self.cargo.pk).update(**cambios)
                resp = self._contabilizar(poliza)
                CuentaContable.objects.filter(pk=self.cargo.pk).update(acepta_movimientos=True, activo=True)
                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertIn("Línea 1", str(resp.data["poliza_detalles"]))
                poliza.refresh_from_db()
                self.assertEqual(poliza.estatus, Poliza.PolizaStatus.BORRADOR)
        for nombre, cuenta in (("sin cuenta", None), ("otra empresa", otra_empresa)):
            with self.subTest(nombre):
                poliza = self._poliza()
                poliza.poliza_detalles.filter(orden=2).update(cuenta_contable=cuenta)
                resp = self._contabilizar(poliza)
                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertIn("Línea 2", str(resp.data["poliza_detalles"]))

    def test_contabilizar_rechaza_centros_de_costo_dados_de_baja(self):
        baja = CentroCosto.objects.create(empresa=self.a["empresa"], codigo="CC99", nombre="Baja", activo=False)
        en_linea = self._poliza()
        en_linea.poliza_detalles.filter(orden=1).update(centro_costo=baja)
        en_poliza = self._poliza()
        Poliza.objects.filter(pk=en_poliza.pk).update(centro_costo=baja)

        resp_linea = self._contabilizar(en_linea)
        resp_poliza = self._contabilizar(en_poliza)

        self.assertEqual(resp_linea.status_code, 400, resp_linea.data)
        self.assertIn("CC99", str(resp_linea.data["poliza_detalles"]))
        self.assertEqual(resp_poliza.status_code, 400, resp_poliza.data)
        self.assertIn("centro_costo", resp_poliza.data)

    def test_contabilizar_valida_con_consultas_fijas(self):
        def consultas(poliza):
            with CaptureQueriesContext(connection) as ctx:
                resp = self._contabilizar(poliza)
            self.assertEqual(resp.status_code, 200, resp.data)
            return len(ctx)

        chica = self._poliza()
        grande = self._poliza()
        for orden in range(3, 9):
            PolizaDetalle.objects.create(poliza=grande, cuenta_contable=self.cargo, cargo=Decimal("1.00"), orden=orden)
            PolizaDetalle.objects.create(poliza=grande, cuenta_contable=self.abono, abono=Decimal("1.00"), orden=orden)
        self.assertEqual(consultas(chica), consultas(grande))

    def test_la_contrapoliza_no_revisa_cuentas_dadas_de_baja_despues(self):
        poliza = self._poliza()
        self.assertEqual(self._contabilizar(poliza).status_code, 200)
        CuentaContable.objects.filter(pk=self.cargo.pk).update(activo=False)

        resp = self._cancelar(poliza)

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertIsNotNone(resp.data["contrapoliza_id"])

    # -- #1560: bloqueo y estatus actual --------------------------------------

    def _con_estatus_cambiado_tras_leer(self, poliza, estatus_nuevo):
        """``get_object`` regresa la póliza leída y luego otra petición cambia su estatus:
        reproduce la carrera sin hilos."""
        original = PolizaViewSet.get_object

        def get_object(viewset):
            leida = original(viewset)
            Poliza.objects.filter(pk=poliza.pk).update(estatus=estatus_nuevo)
            return leida

        return patch.object(PolizaViewSet, "get_object", get_object)

    def test_las_operaciones_bloquean_la_fila(self):
        poliza = self._poliza()
        with CaptureQueriesContext(connection) as ctx:
            self._contabilizar(poliza)
        self.assertTrue(any("FOR UPDATE" in q["sql"] for q in ctx.captured_queries))

    def test_cancelar_una_poliza_recien_contabilizada_genera_su_contrapoliza(self):
        poliza = self._poliza()
        with self._con_estatus_cambiado_tras_leer(poliza, Poliza.PolizaStatus.CONTABILIZADA):
            resp = self._cancelar(poliza)

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertIsNotNone(resp.data["contrapoliza_id"])
        self.assertTrue(Poliza.objects.filter(poliza_reversa_de=poliza).exists())

    def test_contabilizar_una_poliza_recien_cancelada_responde_400(self):
        poliza = self._poliza()
        with self._con_estatus_cambiado_tras_leer(poliza, Poliza.PolizaStatus.CANCELADA):
            resp = self._contabilizar(poliza)

        self.assertEqual(resp.status_code, 400, resp.data)
        poliza.refresh_from_db()
        self.assertEqual(poliza.estatus, Poliza.PolizaStatus.CANCELADA)

    def test_una_segunda_cancelacion_simultanea_no_reescribe_el_motivo(self):
        poliza = self._poliza(estatus=Poliza.PolizaStatus.CONTABILIZADA)
        self.assertEqual(self._cancelar(poliza, "Primera").status_code, 200)
        Poliza.objects.filter(pk=poliza.pk).update(estatus=Poliza.PolizaStatus.CONTABILIZADA)

        with self._con_estatus_cambiado_tras_leer(poliza, Poliza.PolizaStatus.CANCELADA):
            resp = self._cancelar(poliza, "Segunda")

        self.assertEqual(resp.status_code, 400, resp.data)
        poliza.refresh_from_db()
        self.assertEqual(poliza.motivo_cancelacion, "Primera")
        self.assertEqual(Poliza.objects.filter(poliza_reversa_de=poliza).count(), 1)

    def test_patch_no_regresa_a_borrador_una_poliza_recien_contabilizada(self):
        poliza = self._poliza()
        with self._con_estatus_cambiado_tras_leer(poliza, Poliza.PolizaStatus.CONTABILIZADA):
            resp = self.client_a.patch(f"{POLIZAS_URL}{poliza.pk}/", {"concepto": "tarde"}, format="json")

        self.assertEqual(resp.status_code, 400, resp.data)
        poliza.refresh_from_db()
        self.assertEqual((poliza.estatus, poliza.concepto), (Poliza.PolizaStatus.CONTABILIZADA, None))

    def test_delete_no_borra_una_poliza_recien_contabilizada(self):
        poliza = self._poliza()
        with self._con_estatus_cambiado_tras_leer(poliza, Poliza.PolizaStatus.CONTABILIZADA):
            resp = self.client_a.delete(f"{POLIZAS_URL}{poliza.pk}/")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertTrue(Poliza.objects.filter(pk=poliza.pk).exists())

    # -- #1561: reportes ------------------------------------------------------

    def _balanza(self):
        hoy = str(timezone.localdate())
        return self.client_a.get(f"{REPORTES_URL}balanza/", {"fecha_inicio": hoy, "fecha_fin": hoy})

    def test_una_cancelada_desde_borrador_no_cuenta_en_los_reportes(self):
        poliza = self._poliza()
        self.assertEqual(self._cancelar(poliza).status_code, 200)
        hoy = str(timezone.localdate())

        balanza = self._balanza()
        diario = self.client_a.get(f"{REPORTES_URL}libro-diario/", {"fecha_inicio": hoy, "fecha_fin": hoy})
        auxiliar = self.client_a.get(
            f"{REPORTES_URL}auxiliar/", {"cuenta": self.cargo.pk, "fecha_inicio": hoy, "fecha_fin": hoy})

        self.assertEqual(balanza.status_code, 200, balanza.data)
        self.assertEqual((balanza.data["total_cargos"], balanza.data["total_abonos"]), ("0.00", "0.00"))
        self.assertEqual(diario.data["renglones"], [])
        self.assertEqual(auxiliar.data["movimientos"], [])

    def test_una_cancelada_contabilizada_sigue_contando_con_su_contrapoliza(self):
        poliza = self._poliza()
        self.assertEqual(self._contabilizar(poliza).status_code, 200)
        self.assertEqual(self._cancelar(poliza).status_code, 200)

        resp = self._balanza()

        self.assertEqual((resp.data["total_cargos"], resp.data["total_abonos"]), ("200.00", "200.00"))
        self.assertTrue(resp.data["cuadre_correcto"])


CONFIG_CONTABLE_URL = "/api/v1/finanzas/configuraciones-contables/"
PARAMETROS_CONTABILIDAD_URL = "/api/v1/finanzas/parametros-contabilidad/"


class PlanContableTests(FinanzasBase):
    """Concepto -> cuenta por empresa, el interruptor de contabilización y el
    comando de siembra."""

    @classmethod
    def _cuenta(cls, empresa, codigo, tipo=CuentaContable.CuentaTipo.ACTIVO, **extra):
        return CuentaContable.objects.create(
            empresa=empresa, codigo=codigo, nombre=f"Cuenta {codigo}", tipo=tipo, **extra
        )

    def _config(self, empresa, concepto, cuenta, **extra):
        return ConfiguracionContable.objects.create(
            empresa=empresa, concepto=concepto, cuenta_contable=cuenta, **extra
        )

    # --- API de configuración ----------------------------------------------

    def test_alta_de_una_configuracion(self):
        cuenta = self._cuenta(self.a["empresa"], "1120")
        resp = self._client(self.a["usuario"]).post(
            CONFIG_CONTABLE_URL,
            {"concepto": ConceptoContable.CLIENTES, "cuenta_contable": cuenta.pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data["cuenta_codigo"], "1120")
        fila = ConfiguracionContable.objects.get()
        self.assertEqual(fila.empresa_id, self.a["empresa"].pk)

    def test_rechaza_cuenta_de_otra_empresa(self):
        ajena = self._cuenta(self.b["empresa"], "1120")
        resp = self._client(self.a["usuario"]).post(
            CONFIG_CONTABLE_URL,
            {"concepto": ConceptoContable.CLIENTES, "cuenta_contable": ajena.pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("cuenta_contable", resp.data)
        self.assertFalse(ConfiguracionContable.objects.exists())

    def test_rechaza_cuenta_de_agrupacion(self):
        """Una cuenta que no acepta movimientos no puede recibir un asiento."""
        cuenta = self._cuenta(self.a["empresa"], "1000", acepta_movimientos=False)
        resp = self._client(self.a["usuario"]).post(
            CONFIG_CONTABLE_URL,
            {"concepto": ConceptoContable.CLIENTES, "cuenta_contable": cuenta.pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("cuenta_contable", resp.data)

    def test_rechaza_cuenta_dada_de_baja(self):
        cuenta = self._cuenta(self.a["empresa"], "1120", activo=False)
        resp = self._client(self.a["usuario"]).post(
            CONFIG_CONTABLE_URL,
            {"concepto": ConceptoContable.CLIENTES, "cuenta_contable": cuenta.pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.data)

    def test_rechaza_centro_de_costo_de_otra_empresa(self):
        cuenta = self._cuenta(self.a["empresa"], "1120")
        centro_ajeno = CentroCosto.objects.create(empresa=self.b["empresa"], codigo="CC01")
        resp = self._client(self.a["usuario"]).post(
            CONFIG_CONTABLE_URL,
            {
                "concepto": ConceptoContable.CLIENTES,
                "cuenta_contable": cuenta.pk,
                "centro_costo": centro_ajeno.pk,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("centro_costo", resp.data)

    def test_un_concepto_no_admite_dos_cuentas_activas(self):
        cuenta = self._cuenta(self.a["empresa"], "1120")
        otra = self._cuenta(self.a["empresa"], "1121")
        self._config(self.a["empresa"], ConceptoContable.CLIENTES, cuenta)

        resp = self._client(self.a["usuario"]).post(
            CONFIG_CONTABLE_URL,
            {"concepto": ConceptoContable.CLIENTES, "cuenta_contable": otra.pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("concepto", resp.data)

    def test_la_baja_libera_el_concepto(self):
        """La constraint sólo mira las activas: una baja no lo secuestra."""
        cuenta = self._cuenta(self.a["empresa"], "1120")
        otra = self._cuenta(self.a["empresa"], "1121")
        fila = self._config(self.a["empresa"], ConceptoContable.CLIENTES, cuenta)
        client = self._client(self.a["usuario"])

        self.assertEqual(client.delete(f"{CONFIG_CONTABLE_URL}{fila.pk}/").status_code, 204)
        fila.refresh_from_db()
        self.assertFalse(fila.activo)

        resp = client.post(
            CONFIG_CONTABLE_URL,
            {"concepto": ConceptoContable.CLIENTES, "cuenta_contable": otra.pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.data)

    def test_misma_clave_en_empresas_distintas(self):
        self._config(
            self.a["empresa"], ConceptoContable.CLIENTES, self._cuenta(self.a["empresa"], "1120")
        )
        resp = self._client(self.b["usuario"]).post(
            CONFIG_CONTABLE_URL,
            {
                "concepto": ConceptoContable.CLIENTES,
                "cuenta_contable": self._cuenta(self.b["empresa"], "1120").pk,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.data)

    def test_aislamiento_entre_empresas(self):
        fila = self._config(
            self.a["empresa"], ConceptoContable.CLIENTES, self._cuenta(self.a["empresa"], "1120")
        )
        client_b = self._client(self.b["usuario"])
        self.assertEqual(client_b.get(CONFIG_CONTABLE_URL).data, [])
        self.assertEqual(client_b.get(f"{CONFIG_CONTABLE_URL}{fila.pk}/").status_code, 404)

    def test_catalogo_de_conceptos(self):
        resp = self._client(self.a["usuario"]).get(f"{CONFIG_CONTABLE_URL}conceptos/")
        self.assertEqual(resp.status_code, 200, resp.data)
        claves = {c["clave"] for c in resp.data}
        self.assertIn(ConceptoContable.CLIENTES, claves)
        self.assertIn(ConceptoContable.IVA_TRASLADADO, claves)

    def test_estado_dice_que_falta(self):
        self._config(
            self.a["empresa"], ConceptoContable.CLIENTES, self._cuenta(self.a["empresa"], "1120")
        )
        resp = self._client(self.a["usuario"]).get(f"{CONFIG_CONTABLE_URL}estado/")
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertFalse(resp.data["contabilizacion_automatica"])
        por_clave = {c["clave"]: c for c in resp.data["conceptos"]}
        self.assertTrue(por_clave[ConceptoContable.CLIENTES]["configurado"])
        self.assertEqual(por_clave[ConceptoContable.CLIENTES]["cuenta_codigo"], "1120")
        self.assertFalse(por_clave[ConceptoContable.IVA_TRASLADADO]["configurado"])
        # Auditoría 14 dic 2026: lo que falta para poder encenderla, en palabras del usuario.
        self.assertIn("Ingresos por ventas", resp.data["faltan_para_encender"])
        self.assertNotIn("Clientes (cuentas por cobrar)", resp.data["faltan_para_encender"])

    # --- Interruptor --------------------------------------------------------

    def _plan_para_encender(self, empresa, *, sin=()):
        """Una cuenta usable por cada concepto que usa el motor (ver ``CONCEPTOS_PARA_ENCENDER``)."""
        from finanzas.services.plan_contable_service import CONCEPTOS_PARA_ENCENDER

        for i, concepto in enumerate(CONCEPTOS_PARA_ENCENDER):
            if concepto not in sin:
                self._config(empresa, concepto, self._cuenta(empresa, f"9{i:03d}"))

    def _encender(self, usuario):
        return self._client(usuario).post(
            PARAMETROS_CONTABILIDAD_URL, {"contabilizacion_automatica": True}, format="json"
        )

    def test_la_contabilizacion_nace_apagada(self):
        """Sin fila de parámetros, apagada. Es lo que permite desplegar el
        motor en producción sin que genere un solo asiento."""
        self.assertFalse(PlanContableService.contabilizacion_activa(self.a["empresa"].pk))

    def test_encender_la_contabilizacion(self):
        """Auditoría 14 dic 2026: encenderla sin plan de cuentas haría fallar el primer documento.
        La API lo impide y dice todo lo que falta de una vez."""
        empresa = self.a["empresa"]
        self._config(empresa, ConceptoContable.CLIENTES, self._cuenta(empresa, "1120"))

        resp = self._encender(self.a["usuario"])

        self.assertEqual(resp.status_code, 400, resp.data)
        mensaje = str(resp.data["contabilizacion_automatica"])
        for falta in ("Ingresos por ventas", "IVA trasladado", "Devoluciones y rebajas sobre ventas"):
            self.assertIn(falta, mensaje)
        self.assertNotIn("Clientes (cuentas por cobrar)", mensaje)
        self.assertFalse(PlanContableService.contabilizacion_activa(empresa.pk))
        self.assertFalse(ParametrosContabilidad.objects.filter(empresa=empresa).exists())

        self._plan_para_encender(empresa, sin=(ConceptoContable.CLIENTES,))
        resp = self._encender(self.a["usuario"])

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertTrue(PlanContableService.contabilizacion_activa(empresa.pk))

    def test_una_cuenta_inactiva_o_acumulativa_no_cuenta_como_configurada(self):
        empresa = self.a["empresa"]
        self._plan_para_encender(empresa, sin=(ConceptoContable.CLIENTES, ConceptoContable.IVA_TRASLADADO))
        self._config(empresa, ConceptoContable.CLIENTES, self._cuenta(empresa, "1120", activo=False))
        self._config(
            empresa, ConceptoContable.IVA_TRASLADADO, self._cuenta(empresa, "2160", acepta_movimientos=False)
        )

        self.assertEqual(
            PlanContableService.faltantes_para_encender(empresa.pk),
            ["Clientes (cuentas por cobrar)", "IVA trasladado"],
        )

    def test_encender_exige_una_cuenta_para_cada_banco(self):
        """Sin la cuenta ``Bancos`` por omisión, cada cuenta bancaria necesita la suya."""
        empresa = self.a["empresa"]
        self._plan_para_encender(empresa)
        bancaria = self._crear_cuenta_bancaria(empresa)

        resp = self._encender(self.a["usuario"])

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("Cuenta operativa", str(resp.data["contabilizacion_automatica"]))

        bancaria.cuenta_contable = self._cuenta(empresa, "1021")
        bancaria.save(update_fields=["cuenta_contable"])
        self.assertEqual(PlanContableService.faltantes_para_encender(empresa.pk), [])

        bancaria.cuenta_contable = None
        bancaria.save(update_fields=["cuenta_contable"])
        self._config(empresa, ConceptoContable.BANCOS, self._cuenta(empresa, "1020"))
        self.assertEqual(self._encender(self.a["usuario"]).status_code, 201)

    def test_con_moneda_extranjera_exige_las_cuentas_cambiarias(self):
        empresa = self.a["empresa"]
        self._plan_para_encender(empresa)
        self._config(empresa, ConceptoContable.BANCOS, self._cuenta(empresa, "1020"))
        bancaria = self._crear_cuenta_bancaria(empresa)
        bancaria.moneda = Moneda.objects.create(codigo_iso="USD", nombre="Dólar")
        bancaria.save(update_fields=["moneda"])

        self.assertEqual(
            PlanContableService.faltantes_para_encender(empresa.pk),
            ["Utilidad cambiaria", "Pérdida cambiaria"],
        )

        self._config(empresa, ConceptoContable.UTILIDAD_CAMBIARIA, self._cuenta(empresa, "7010"))
        self._config(empresa, ConceptoContable.PERDIDA_CAMBIARIA, self._cuenta(empresa, "7020"))
        self.assertEqual(self._encender(self.a["usuario"]).status_code, 201)

    def test_encenderla_por_patch_tambien_exige_el_plan_y_apagarla_no(self):
        empresa = self.a["empresa"]
        fila = ParametrosContabilidad.objects.create(empresa=empresa, contabilizacion_automatica=False)
        client = self._client(self.a["usuario"])
        url = f"{PARAMETROS_CONTABILIDAD_URL}{fila.pk}/"

        resp = client.patch(url, {"contabilizacion_automatica": True}, format="json")
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("contabilizacion_automatica", resp.data)
        fila.refresh_from_db()
        self.assertFalse(fila.contabilizacion_automatica)

        # Mover la fecha de inicio con la contabilización apagada no enciende nada: se permite.
        resp = client.patch(url, {"fecha_inicio_contabilizacion": "2027-01-01"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)

        # Una empresa que ya la tenía encendida sin plan puede apagarla o mover su fecha.
        ParametrosContabilidad.objects.filter(pk=fila.pk).update(contabilizacion_automatica=True)
        self.assertEqual(
            client.patch(url, {"fecha_inicio_contabilizacion": "2027-02-01"}, format="json").status_code, 200
        )
        resp = client.patch(url, {"contabilizacion_automatica": False}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertFalse(PlanContableService.contabilizacion_activa(empresa.pk))

    def test_el_piso_de_fecha_deja_fuera_los_documentos_viejos(self):
        ParametrosContabilidad.objects.create(
            empresa=self.a["empresa"],
            contabilizacion_automatica=True,
            fecha_inicio_contabilizacion=date(2026, 1, 1),
        )
        activa = PlanContableService.contabilizacion_activa
        self.assertFalse(activa(self.a["empresa"].pk, fecha=date(2025, 12, 31)))
        self.assertTrue(activa(self.a["empresa"].pk, fecha=date(2026, 1, 1)))
        self.assertTrue(activa(self.a["empresa"].pk, fecha=date(2026, 6, 1)))

    def test_el_interruptor_es_por_empresa(self):
        ParametrosContabilidad.objects.create(
            empresa=self.a["empresa"], contabilizacion_automatica=True
        )
        self.assertTrue(PlanContableService.contabilizacion_activa(self.a["empresa"].pk))
        self.assertFalse(PlanContableService.contabilizacion_activa(self.b["empresa"].pk))

    # --- Resolución de cuentas ---------------------------------------------

    def test_resuelve_varios_conceptos_en_una_consulta(self):
        empresa = self.a["empresa"]
        self._config(empresa, ConceptoContable.CLIENTES, self._cuenta(empresa, "1120"))
        self._config(
            empresa, ConceptoContable.INGRESO_VENTAS,
            self._cuenta(empresa, "4100", CuentaContable.CuentaTipo.INGRESO),
        )
        pares = [(ConceptoContable.CLIENTES, ""), (ConceptoContable.INGRESO_VENTAS, "")]

        with self.assertNumQueries(1):
            mapa = PlanContableService.mapa(empresa.pk, pares)

        self.assertEqual(mapa[(ConceptoContable.CLIENTES, "")].cuenta_contable.codigo, "1120")
        self.assertEqual(mapa[(ConceptoContable.INGRESO_VENTAS, "")].cuenta_contable.codigo, "4100")

    def test_exigir_acumula_todos_los_faltantes(self):
        """Configurar el plan descubriendo una cuenta ausente por vez sería un
        suplicio: el error las nombra todas de una."""
        empresa = self.a["empresa"]
        self._config(empresa, ConceptoContable.CLIENTES, self._cuenta(empresa, "1120"))

        with self.assertRaises(ErrorDeNegocio) as ctx:
            PlanContableService.exigir(empresa.pk, [
                (ConceptoContable.CLIENTES, ""),
                (ConceptoContable.INGRESO_VENTAS, ""),
                (ConceptoContable.IVA_TRASLADADO, ""),
            ])

        mensaje = str(ctx.exception.message_dict["configuracion_contable"])
        self.assertIn("Ingresos por ventas", mensaje)
        self.assertIn("IVA trasladado", mensaje)
        self.assertNotIn("Clientes", mensaje)

    def test_la_clave_cae_a_la_regla_por_omision(self):
        """Nómina: una empresa manda todas sus percepciones a una sola cuenta
        con una fila, y afina sólo las que lo ameriten."""
        empresa = self.a["empresa"]
        generica = self._cuenta(empresa, "5100", CuentaContable.CuentaTipo.GASTO)
        extra = self._cuenta(empresa, "5110", CuentaContable.CuentaTipo.GASTO)
        self._config(empresa, ConceptoContable.PERCEPCION_NOMINA, generica, clave="")
        self._config(empresa, ConceptoContable.PERCEPCION_NOMINA, extra, clave="PER010")

        mapa = PlanContableService.mapa(empresa.pk, [
            (ConceptoContable.PERCEPCION_NOMINA, "PER001"),
            (ConceptoContable.PERCEPCION_NOMINA, "PER010"),
        ])
        self.assertEqual(
            mapa[(ConceptoContable.PERCEPCION_NOMINA, "PER001")].cuenta_contable.codigo, "5100"
        )
        self.assertEqual(
            mapa[(ConceptoContable.PERCEPCION_NOMINA, "PER010")].cuenta_contable.codigo, "5110"
        )

    def test_una_configuracion_dada_de_baja_no_resuelve(self):
        empresa = self.a["empresa"]
        self._config(
            empresa, ConceptoContable.CLIENTES, self._cuenta(empresa, "1120"), activo=False
        )
        self.assertEqual(PlanContableService.mapa(empresa.pk, [(ConceptoContable.CLIENTES, "")]), {})

    def test_validar_cuenta_atrapa_la_baja_posterior(self):
        """El serializer valida al configurar; la cuenta pudo morir después."""
        empresa = self.a["empresa"]
        cuenta = self._cuenta(empresa, "1120")
        PlanContableService.validar_cuenta(cuenta, empresa.pk)

        cuenta.activo = False
        with self.assertRaises(ErrorDeNegocio):
            PlanContableService.validar_cuenta(cuenta, empresa.pk)

        cuenta.activo = True
        cuenta.acepta_movimientos = False
        with self.assertRaises(ErrorDeNegocio):
            PlanContableService.validar_cuenta(cuenta, empresa.pk)

    # --- Cuenta de bancos ---------------------------------------------------

    def test_la_cuenta_del_banco_gana_al_concepto(self):
        empresa = self.a["empresa"]
        propia = self._cuenta(empresa, "1021")
        self._config(empresa, ConceptoContable.BANCOS, self._cuenta(empresa, "1020"))
        bancaria = self._crear_cuenta_bancaria(empresa)
        bancaria.cuenta_contable = propia
        bancaria.save(update_fields=["cuenta_contable"])

        self.assertEqual(PlanContableService.cuenta_de_banco(bancaria).codigo, "1021")

    def test_sin_cuenta_propia_usa_el_concepto_bancos(self):
        empresa = self.a["empresa"]
        self._config(empresa, ConceptoContable.BANCOS, self._cuenta(empresa, "1020"))
        self.assertEqual(
            PlanContableService.cuenta_de_banco(self._crear_cuenta_bancaria(empresa)).codigo, "1020"
        )

    def test_sin_ninguna_de_las_dos_falla_con_mensaje(self):
        with self.assertRaises(ErrorDeNegocio) as ctx:
            PlanContableService.cuenta_de_banco(self._crear_cuenta_bancaria(self.a["empresa"]))
        self.assertIn("cuenta_contable", ctx.exception.message_dict)

    def test_la_api_rechaza_ligar_una_cuenta_contable_ajena(self):
        ajena = self._cuenta(self.b["empresa"], "1020")
        bancaria = self._crear_cuenta_bancaria(self.a["empresa"])
        resp = self._client(self.a["usuario"]).patch(
            f"/api/v1/finanzas/cuentas-bancarias/{bancaria.pk}/",
            {"cuenta_contable": ajena.pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("cuenta_contable", resp.data)

    # --- Comando de siembra -------------------------------------------------

    def test_el_comando_siembra_y_es_idempotente(self):
        from django.core.management import call_command

        empresa = self.a["empresa"]
        call_command("sembrar_plan_contable", empresa=empresa.pk, verbosity=0)
        cuentas = CuentaContable.objects.filter(empresa=empresa).count()
        configs = ConfiguracionContable.objects.filter(empresa=empresa).count()
        self.assertGreater(cuentas, 0)
        self.assertEqual(configs, len(ConceptoContable.choices))

        call_command("sembrar_plan_contable", empresa=empresa.pk, verbosity=0)
        self.assertEqual(CuentaContable.objects.filter(empresa=empresa).count(), cuentas)
        self.assertEqual(ConfiguracionContable.objects.filter(empresa=empresa).count(), configs)

    def test_sembrar_no_enciende_la_contabilizacion(self):
        from django.core.management import call_command

        call_command("sembrar_plan_contable", empresa=self.a["empresa"].pk, verbosity=0)
        self.assertFalse(PlanContableService.contabilizacion_activa(self.a["empresa"].pk))

    def test_dry_run_no_escribe(self):
        from django.core.management import call_command

        call_command(
            "sembrar_plan_contable", empresa=self.a["empresa"].pk, dry_run=True, verbosity=0
        )
        self.assertFalse(ConfiguracionContable.objects.exists())

    def test_el_comando_no_pisa_una_configuracion_existente(self):
        from django.core.management import call_command

        empresa = self.a["empresa"]
        mia = self._cuenta(empresa, "9999")
        self._config(empresa, ConceptoContable.CLIENTES, mia)

        call_command("sembrar_plan_contable", empresa=empresa.pk, verbosity=0)

        fila = ConfiguracionContable.objects.get(
            empresa=empresa, concepto=ConceptoContable.CLIENTES, activo=True
        )
        self.assertEqual(fila.cuenta_contable_id, mia.pk)


class CuentaPorCobrarUnicaPorFacturaTests(FinanzasBase):
    """#369: ``uq_cxc_factura`` existe en la BD."""

    def test_segunda_cxc_de_la_misma_factura_se_rechaza(self):
        from django.db import IntegrityError, transaction

        factura = Factura.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], cliente=self.a["cliente"], moneda=self.moneda,
        )
        datos = dict(empresa=self.a["empresa"], cliente=self.a["cliente"], factura=factura,
                     total=Decimal("10.00"), saldo=Decimal("10.00"))
        CuentaPorCobrar.objects.create(**datos)

        with self.assertRaises(IntegrityError), transaction.atomic():
            CuentaPorCobrar.objects.create(**datos)


class F0CobroEstatusYGuardsTests(FinanzasBase):
    """F0 del plan de pólizas: un cobro solo avanza, revierte de verdad al cancelarse
    y no admite CxC ni facturas canceladas. La póliza se cuelga de estos hechos."""

    def _cxc(self, total="100.00", *, estatus=None, factura_estatus=None):
        empresa = self.a["empresa"]
        factura = Factura.objects.create(
            empresa=empresa, sucursal=self.a["sucursal"], cliente=self.a["cliente"], moneda=self.moneda,
        )
        if factura_estatus is not None:
            Factura.objects.filter(pk=factura.pk).update(estatus=factura_estatus)
        cxc = CuentaPorCobrar.objects.create(
            empresa=empresa, cliente=self.a["cliente"], factura=factura,
            total=Decimal(total), saldo=Decimal(total),
        )
        if estatus is not None:
            CuentaPorCobrar.objects.filter(pk=cxc.pk).update(estatus=estatus)
        return cxc

    def _cobrar(self, cxc, importe="100.00", *, cuenta=None, **extra):
        cuenta = cuenta or self._crear_cuenta_bancaria(self.a["empresa"])
        payload = {
            "cliente": self.a["cliente"].pk,
            "cuenta_bancaria": cuenta.pk,
            "total_cobrado": importe,
            "cobro_detalles": [{"cxc": cxc.pk, "importe_aplicado": importe}],
            **extra,
        }
        return self._client(self.a["usuario"]).post(COBROS_URL, payload, format="json")

    def _patch(self, cobro, data):
        return self._client(self.a["usuario"]).patch(f"{COBROS_URL}{cobro.pk}/", data, format="json")

    def _banco(self, cobro):
        cobro.cuenta_bancaria.refresh_from_db()
        return cobro.cuenta_bancaria.saldo_actual

    def test_no_se_puede_cobrar_una_cxc_cancelada(self):
        cxc = self._cxc(estatus=CuentaPorCobrar.EstatusCxC.CANCELADA)

        resp = self._cobrar(cxc)

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("cobro_detalles", resp.data)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("100.00"))
        self.assertEqual(cxc.estatus, CuentaPorCobrar.EstatusCxC.CANCELADA)

    def test_no_se_puede_cobrar_una_factura_cancelada(self):
        cxc = self._cxc(factura_estatus=Factura.FacturaStatus.CANCELADA)

        resp = self._cobrar(cxc)

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("cobro_detalles", resp.data)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("100.00"))

    def test_motivo_por_causa_en_cxc_y_al_cobrar(self):
        """#1328-#1330: cada causa con su motivo en la CxC, su mensaje al cobrar
        (factura cancelada incluida) y el filtro ``cobrable`` con la misma regla."""
        from finanzas.services.cobro_service import _mensaje_no_cobrable
        from finanzas.services.cuentas_en_mensajes import nombre_de_cuenta

        M = CuentaPorCobrar.MotivoNoCobrable
        casos = [
            (M.CXC_CANCELADA, {}, {"estatus": CuentaPorCobrar.EstatusCxC.CANCELADA}),
            (M.FACTURA_CANCELADA, {"estatus": Factura.FacturaStatus.CANCELADA}, {}),
            (M.CFDI_CANCELADO, {"cfdi_cancelado": True}, {}),
            (M.CANCELACION_SOLICITADA, {"cfdi_cancelacion_solicitada": True}, {}),
            (M.CANCELACION_EN_CURSO, {"cfdi_cancelacion_en_curso_desde": timezone.now()}, {}),
            (M.CFDI_PENDIENTE, {"cfdi_pendiente": True}, {}),
            (M.SALDO_CERO, {}, {"saldo": Decimal("0.00")}),
        ]
        cliente = self._client(self.a["usuario"])
        cobrable = self._cxc()
        for motivo, factura, cxc_campos in casos:
            with self.subTest(motivo):
                cxc = self._cxc()
                Factura.objects.filter(pk=cxc.factura_id).update(**factura)
                CuentaPorCobrar.objects.filter(pk=cxc.pk).update(**cxc_campos)
                fila = cliente.get(f"{CXC_URL}{cxc.pk}/").data
                self.assertEqual(
                    (fila["cobrable"], fila["motivo_no_cobrable"], fila["motivo_no_cobrable_display"]),
                    (False, motivo.value, motivo.label),
                )
                data = cliente.get(CXC_URL, {"cobrable": "true"}).data
                ids = [c["id"] for c in (data["results"] if isinstance(data, dict) else data)]
                self.assertNotIn(cxc.pk, ids)
                self.assertIn(cobrable.pk, ids)
                if motivo != M.SALDO_CERO:
                    resp = self._cobrar(cxc)
                    self.assertEqual(resp.status_code, 400, resp.data)
                    nombre = nombre_de_cuenta("CxC", cxc.pk, cxc.factura, self.a["empresa"].pk)  # #1623
                    self.assertIn(_mensaje_no_cobrable(motivo, nombre), str(resp.data["cobro_detalles"]))
        fila = cliente.get(f"{CXC_URL}{cobrable.pk}/").data
        self.assertEqual((fila["cobrable"], fila["motivo_no_cobrable"]), (True, None))

    def test_no_se_puede_cobrar_dos_veces_una_cxc_liquidada(self):
        cxc = self._cxc()
        self.assertEqual(self._cobrar(cxc).status_code, 201)

        resp = self._cobrar(cxc)

        self.assertEqual(resp.status_code, 400, resp.data)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("0.00"))

    def test_patch_a_cancelado_revierte_saldo_y_banco(self):
        cxc = self._cxc()
        resp = self._cobrar(cxc, "60.00")
        cobro = Cobro.objects.get(pk=resp.data["id"])
        banco_aplicado = self._banco(cobro)

        resp = self._patch(cobro, {"estatus": Cobro.Estatus.CANCELADO.value, "motivo": MOTIVO_PRUEBA})

        self.assertEqual(resp.status_code, 200, resp.data)
        cobro.refresh_from_db()
        cxc.refresh_from_db()
        self.assertEqual(cobro.estatus, Cobro.Estatus.CANCELADO)
        self.assertEqual(cxc.saldo, Decimal("100.00"))
        self.assertEqual(cxc.estatus, CuentaPorCobrar.EstatusCxC.PENDIENTE)
        self.assertEqual(self._banco(cobro), banco_aplicado - Decimal("60.00"))
        self.assertEqual(
            cobro.movimientos_bancarios.get().estatus, MovimientoBancario.Estatus.CANCELADO
        )

    def test_cobro_aplicado_no_puede_regresar_a_borrador(self):
        cxc = self._cxc()
        cobro = Cobro.objects.get(pk=self._cobrar(cxc, "60.00").data["id"])

        resp = self._patch(cobro, {"estatus": Cobro.Estatus.BORRADOR.value})

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("estatus", resp.data)
        cobro.refresh_from_db()
        cxc.refresh_from_db()
        self.assertEqual(cobro.estatus, Cobro.Estatus.APLICADO)
        self.assertEqual(cxc.saldo, Decimal("40.00"))

    def test_un_borrador_se_aplica_una_sola_vez(self):
        cxc = self._cxc()
        resp = self._cobrar(cxc, "60.00", estatus=Cobro.Estatus.BORRADOR.value)
        cobro = Cobro.objects.get(pk=resp.data["id"])
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("100.00"))

        self.assertEqual(self._patch(cobro, {"estatus": "Aplicado"}).status_code, 200)
        self.assertEqual(self._patch(cobro, {"estatus": "Borrador"}).status_code, 400)
        self.assertEqual(self._patch(cobro, {"estatus": "Aplicado"}).status_code, 200)

        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("40.00"))

    def test_cancelar_cobro_no_cambia_el_saldo_de_una_cxc_cancelada(self):
        # #603: la factura se cancela con el cobro ya aplicado; el saldo queda como estaba.
        cxc = self._cxc()
        cobro = Cobro.objects.get(pk=self._cobrar(cxc, "40.00").data["id"])
        CuentaPorCobrar.objects.filter(pk=cxc.pk).update(estatus=CuentaPorCobrar.EstatusCxC.CANCELADA)

        resp = self._client(self.a["usuario"]).post(f"{COBROS_URL}{cobro.pk}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("60.00"))
        self.assertEqual(cxc.estatus, CuentaPorCobrar.EstatusCxC.CANCELADA)

    def test_cobro_con_rep_no_se_cancela_por_ningun_camino(self):
        # #604: rep_uuid (#577) y rep_pendiente (#597) -> 400 "rep" y nada cambia.
        cliente = self._client(self.a["usuario"])
        for campos in ({"rep_uuid": "REP-UUID"}, {"rep_pendiente": True}):
            cxc = self._cxc()
            cobro = Cobro.objects.get(pk=self._cobrar(cxc, "60.00").data["id"])
            Cobro.objects.filter(pk=cobro.pk).update(**campos)
            banco = self._banco(cobro)
            url = f"{COBROS_URL}{cobro.pk}/"
            caminos = {
                "cancelar": lambda: cliente.post(url + "cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json"),
                "patch": lambda: cliente.patch(url, {"estatus": "Cancelado", "motivo": MOTIVO_PRUEBA}, format="json"),
                "delete": lambda: cliente.delete(url + "?motivo=Prueba"),
            }
            for nombre, llamar in caminos.items():
                with self.subTest(campos=campos, camino=nombre):
                    resp = llamar()
                    self.assertEqual(resp.status_code, 400, resp.data)
                    self.assertIn("rep", resp.data)
                    cobro.refresh_from_db()
                    cxc.refresh_from_db()
                    self.assertEqual(cobro.estatus, Cobro.Estatus.APLICADO)
                    self.assertTrue(cobro.activo)
                    self.assertEqual(cxc.saldo, Decimal("40.00"))
                    self.assertEqual(self._banco(cobro), banco)

    def _cancelar_rep(self, respuesta=None, error=None, motivo_sat="02", cobro=None, consulta=None, **campos):
        """``motivo_sat=None`` no lo manda en el body; con ``cobro`` reintenta sobre ese.
        ``consulta``: respuesta (o excepción) de ``get_cfdi``; el mock queda en ``self.get_cfdi_rep``."""
        if cobro is None:
            cobro = Cobro.objects.get(pk=self._cobrar(self._cxc(), "60.00").data["id"])
            Cobro.objects.filter(pk=cobro.pk).update(
                **{"rep_uuid": f"REP-UUID-{cobro.pk}", "rep_facturama_id": "REP-ID", **campos}
            )
        datos = {"motivo": MOTIVO_PRUEBA} if motivo_sat is None else {"motivo_sat": motivo_sat, "motivo": MOTIVO_PRUEBA}
        with self.settings(FACTURAMA_EMPRESA_CODIGO=self.a["empresa"].codigo), patch(
            "finanzas.services.factura_timbrado_service.FacturamaService"
        ) as servicio:
            servicio.return_value.cancel_cfdi.return_value = respuesta
            servicio.return_value.cancel_cfdi.side_effect = error
            if isinstance(consulta, Exception):
                servicio.return_value.get_cfdi.side_effect = consulta
            else:
                servicio.return_value.get_cfdi.return_value = consulta
            resp = self._client(self.a["usuario"]).post(
                f"{COBROS_URL}{cobro.pk}/cancelar-rep/", datos, format="json"
            )
        self.get_cfdi_rep = servicio.return_value.get_cfdi
        cobro.refresh_from_db()
        return resp, cobro, servicio.return_value.cancel_cfdi

    def test_cancelar_rep_limpia_el_rep_y_deja_cancelar_el_cobro(self):
        resp, cobro, cancel = self._cancelar_rep({"Status": "canceled"}, rep_pendiente=True)

        self.assertEqual(resp.status_code, 200, resp.data)
        cancel.assert_called_once_with("REP-ID", "02")
        self.assertEqual((cobro.rep_uuid, cobro.rep_facturama_id, cobro.rep_pendiente), (None, None, False))
        self.assertEqual(self._client(self.a["usuario"]).post(f"{COBROS_URL}{cobro.pk}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json").status_code, 200)

    def test_cancelar_rep_si_el_sat_no_cancela_no_se_toca_nada(self):
        casos = {
            "requested": ({"Status": "requested"}, None, "cancelacion_pendiente"),
            "rejected": ({"Status": "rejected"}, None, "rep"),
            "facturama 4xx": (None, FacturamaAPIException("error", status_code=400, details={"Message": "No"}), "rep"),
        }
        for nombre, (respuesta, error, clave) in casos.items():
            with self.subTest(nombre):
                resp, cobro, _ = self._cancelar_rep(respuesta, error)
                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertIn(clave, resp.data)
                self.assertEqual(cobro.rep_uuid, f"REP-UUID-{cobro.pk}")

    def test_cancelar_rep_sin_rep_confirmado_no_llama_a_facturama(self):
        resp, cobro, cancel = self._cancelar_rep({"Status": "canceled"}, rep_uuid=None, rep_facturama_id=None)

        self.assertEqual(resp.status_code, 400, resp.data)
        cancel.assert_not_called()

    def test_cancelar_rep_conserva_el_uuid_cancelado(self):
        resp, cobro, _ = self._cancelar_rep({"Status": "canceled"})

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.data["rep_cancelado_uuid"], f"REP-UUID-{cobro.pk}")
        self.assertIsNotNone(cobro.rep_fecha_cancelacion)

    def test_cancelar_rep_pending_guarda_la_solicitud_y_5xx_es_incierto(self):
        resp, cobro, _ = self._cancelar_rep({"Status": "pending"})
        self.assertIn("cancelacion_pendiente", resp.data)
        self.assertTrue(cobro.rep_cancelacion_solicitada)
        self.assertEqual(cobro.rep_uuid, f"REP-UUID-{cobro.pk}")

        resp, cobro, _ = self._cancelar_rep(None, FacturamaAPIException("caído", status_code=503))
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("rep_incierto", resp.data)

    def test_cancelar_rep_exige_un_motivo_sat_valido(self):  # EC-806
        for motivo in (None, "", "01", "04", "99"):
            with self.subTest(motivo=motivo):
                resp, cobro, cancel = self._cancelar_rep({"Status": "canceled"}, motivo_sat=motivo)
                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertIn("motivo_sat", resp.data)
                cancel.assert_not_called()
                self.assertEqual(cobro.rep_uuid, f"REP-UUID-{cobro.pk}")
                self.assertIsNone(cobro.rep_cancelacion_motivo)

    def test_cancelar_rep_manda_el_motivo_elegido_y_lo_guarda(self):  # EC-806
        for motivo in ("02", "03"):
            with self.subTest(motivo=motivo):
                resp, cobro, cancel = self._cancelar_rep({"Status": "canceled"}, motivo_sat=motivo)
                self.assertEqual(resp.status_code, 200, resp.data)
                cancel.assert_called_once_with("REP-ID", motivo)
                self.assertEqual(cobro.rep_cancelacion_motivo, motivo)
                self.assertEqual(resp.data["rep_cancelacion_motivo"], motivo)

    def test_cancelar_rep_pendiente_reenvia_el_mismo_motivo(self):  # EC-806
        resp, cobro, _ = self._cancelar_rep({"Status": "pending"}, motivo_sat="03")
        self.assertIn("cancelacion_pendiente", resp.data)
        self.assertEqual((cobro.rep_cancelacion_solicitada, cobro.rep_cancelacion_motivo), (True, "03"))

        resp, cobro, cancel = self._cancelar_rep({"Status": "pending"}, motivo_sat="02", cobro=cobro)
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("motivo 03", str(resp.data["motivo_sat"]))
        cancel.assert_not_called()

        resp, cobro, cancel = self._cancelar_rep({"Status": "canceled"}, motivo_sat=None, cobro=cobro)
        self.assertEqual(resp.status_code, 200, resp.data)
        cancel.assert_called_once_with("REP-ID", "03")
        self.assertEqual(cobro.rep_cancelacion_motivo, "03")

    def _vencer_reserva_rep(self, cobro):
        Cobro.objects.filter(pk=cobro.pk).update(
            rep_cancelacion_en_curso_desde=timezone.now() - timedelta(minutes=5)
        )

    def test_cancelar_rep_incierto_deja_la_reserva_y_fija_el_motivo(self):  # EC-806
        resp, cobro, _ = self._cancelar_rep(None, FacturamaAPIException("caído", status_code=503), motivo_sat="03")
        self.assertIn("rep_incierto", resp.data)
        self.assertIsNotNone(cobro.rep_cancelacion_en_curso_desde)
        self.assertEqual(cobro.rep_cancelacion_motivo, "03")

        # Dentro de la ventana, otra petición espera aunque traiga el mismo motivo.
        resp, cobro, cancel = self._cancelar_rep({"Status": "canceled"}, motivo_sat="03", cobro=cobro)
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("en curso", str(resp.data["rep"]))
        cancel.assert_not_called()

        self._vencer_reserva_rep(cobro)
        resp, cobro, cancel = self._cancelar_rep({"Status": "canceled"}, motivo_sat="02", cobro=cobro)
        self.assertIn("motivo 03", str(resp.data["motivo_sat"]))
        cancel.assert_not_called()

        resp, cobro, cancel = self._cancelar_rep({"Status": "canceled"}, motivo_sat=None, cobro=cobro)
        self.assertEqual(resp.status_code, 200, resp.data)
        cancel.assert_called_once_with("REP-ID", "03")
        self.assertIsNone(cobro.rep_cancelacion_en_curso_desde)

    def test_cancelar_rep_rechazo_de_facturama_libera_la_reserva_y_el_motivo(self):  # EC-806
        error = FacturamaAPIException("error", status_code=400, details={"Message": "No"})
        resp, cobro, _ = self._cancelar_rep(None, error, motivo_sat="03")
        self.assertIn("rep", resp.data)
        self.assertEqual((cobro.rep_cancelacion_en_curso_desde, cobro.rep_cancelacion_motivo), (None, None))

        resp, cobro, cancel = self._cancelar_rep({"Status": "canceled"}, motivo_sat="02", cobro=cobro)
        self.assertEqual(resp.status_code, 200, resp.data)
        cancel.assert_called_once_with("REP-ID", "02")

    def test_cancelar_rep_rechaza_una_segunda_peticion_mientras_otra_esta_en_vuelo(self):  # EC-806
        cobro = Cobro.objects.get(pk=self._cobrar(self._cxc(), "60.00").data["id"])
        Cobro.objects.filter(pk=cobro.pk).update(rep_uuid=f"REP-UUID-{cobro.pk}", rep_facturama_id="REP-ID")
        cliente = self._client(self.a["usuario"])
        url = f"{COBROS_URL}{cobro.pk}/cancelar-rep/"
        segunda = {}

        def cancelar(*args):
            segunda["resp"] = cliente.post(url, {"motivo_sat": "02", "motivo": MOTIVO_PRUEBA}, format="json")
            return {"Status": "canceled"}

        with self.settings(FACTURAMA_EMPRESA_CODIGO=self.a["empresa"].codigo), patch(
            "finanzas.services.factura_timbrado_service.FacturamaService"
        ) as servicio:
            servicio.return_value.cancel_cfdi.side_effect = cancelar
            resp = cliente.post(url, {"motivo_sat": "03", "motivo": MOTIVO_PRUEBA}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(segunda["resp"].status_code, 400, segunda["resp"].data)
        self.assertIn("en curso", str(segunda["resp"].data["rep"]))
        servicio.return_value.cancel_cfdi.assert_called_once_with("REP-ID", "03")
        cobro.refresh_from_db()
        self.assertEqual(cobro.rep_cancelacion_motivo, "03")

    def test_cancelar_rep_respuesta_tardia_cancelada_no_pisa_la_reserva(self):  # EC-806
        nueva = timezone.now() + timedelta(seconds=5)
        estado = {}

        def cancelar(facturama_id, motivo):
            Cobro.objects.filter(rep_facturama_id=facturama_id).update(
                rep_cancelacion_en_curso_desde=nueva, rep_cancelacion_motivo="02"
            )
            return {"Status": "canceled"}

        resp, cobro, _ = self._cancelar_rep(None, cancelar, motivo_sat="03")
        estado["uuid"] = f"REP-UUID-{cobro.pk}"

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual((cobro.rep_uuid, cobro.rep_cancelado_uuid), (None, estado["uuid"]))
        self.assertEqual((cobro.rep_cancelacion_en_curso_desde, cobro.rep_cancelacion_motivo), (nueva, "02"))

    def test_cancelar_rep_rechazo_sobre_un_rep_ya_registrado_cancelado_libera_la_reserva(self):  # EC-806
        def cancelar(facturama_id, motivo):
            # Otra petición guardó la cancelación del REP (limpia ``rep_facturama_id``) mientras esta esperaba.
            Cobro.objects.filter(rep_facturama_id=facturama_id).update(rep_uuid=None, rep_facturama_id=None)
            raise FacturamaAPIException("error", status_code=400, details={"Message": "Ya cancelado"})

        vencida = timezone.now() - timedelta(minutes=5)
        resp, cobro, _ = self._cancelar_rep(
            None, cancelar, motivo_sat=None, rep_cancelacion_en_curso_desde=vencida, rep_cancelacion_motivo="03"
        )

        self.assertIn("rep", resp.data)
        self.assertIsNone(cobro.rep_cancelacion_en_curso_desde)

    def test_cancelar_rep_rechazo_con_reserva_heredada_consulta_el_estado(self):  # EC-806
        rechazo = FacturamaAPIException("error", status_code=400, details={"Message": "Ya cancelado"})
        vencida = timezone.now() - timedelta(minutes=5)
        heredada = {"rep_cancelacion_en_curso_desde": vencida, "rep_cancelacion_motivo": "03"}
        casos = {
            "active": {"Status": "active"},
            "falla": FacturamaAPIException("caído", status_code=503),
            "sin objeto": None,
        }
        for nombre, consulta in casos.items():
            with self.subTest(nombre):
                resp, cobro, cancel = self._cancelar_rep(None, rechazo, motivo_sat=None, consulta=consulta, **heredada)
                self.assertIn("rep", resp.data)
                self.get_cfdi_rep.assert_called_once_with("REP-ID")
                self.assertEqual(
                    (cobro.rep_cancelacion_en_curso_desde, cobro.rep_cancelacion_motivo, cobro.rep_uuid),
                    (vencida, "03", f"REP-UUID-{cobro.pk}"),
                )

        resp, cobro, cancel = self._cancelar_rep(None, rechazo, motivo_sat=None, consulta={"Status": "canceled"}, **heredada)
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual((cobro.rep_uuid, cobro.rep_cancelado_uuid), (None, f"REP-UUID-{cobro.pk}"))
        self.assertIsNone(cobro.rep_cancelacion_en_curso_desde)

    def test_cancelar_rep_rechazo_con_reserva_fresca_no_consulta(self):  # EC-806
        rechazo = FacturamaAPIException("error", status_code=400, details={"Message": "No"})
        resp, cobro, _ = self._cancelar_rep(None, rechazo, motivo_sat="03", consulta={"Status": "canceled"})
        self.assertIn("rep", resp.data)
        self.get_cfdi_rep.assert_not_called()
        self.assertEqual((cobro.rep_cancelacion_en_curso_desde, cobro.rep_cancelacion_motivo), (None, None))

    def test_cancelar_rep_rechazo_tras_un_intento_sin_respuesta_conserva_el_motivo(self):  # EC-806
        resp, cobro, _ = self._cancelar_rep(None, FacturamaAPIException("caído", status_code=503), motivo_sat="03")
        self._vencer_reserva_rep(cobro)
        error = FacturamaAPIException("error", status_code=400, details={"Message": "En proceso"})
        resp, cobro, cancel = self._cancelar_rep(None, error, motivo_sat=None, cobro=cobro)
        self.assertIn("rep", resp.data)
        cancel.assert_called_once_with("REP-ID", "03")
        self.assertEqual(cobro.rep_cancelacion_motivo, "03")
        self.assertIsNotNone(cobro.rep_cancelacion_en_curso_desde)

        resp, cobro, cancel = self._cancelar_rep({"Status": "canceled"}, motivo_sat="02", cobro=cobro)
        self.assertIn("motivo 03", str(resp.data["motivo_sat"]))
        cancel.assert_not_called()

    def test_patch_del_cobro_ignora_motivo_y_reserva_de_cancelacion(self):  # EC-806
        cobro = Cobro.objects.get(pk=self._cobrar(self._cxc(), "60.00", estatus=Cobro.Estatus.BORRADOR.value).data["id"])
        resp = self._client(self.a["usuario"]).patch(
            f"{COBROS_URL}{cobro.pk}/",
            {"rep_cancelacion_motivo": "03", "rep_cancelacion_en_curso_desde": timezone.now().isoformat()},
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        cobro.refresh_from_db()
        self.assertEqual((cobro.rep_cancelacion_motivo, cobro.rep_cancelacion_en_curso_desde), (None, None))

    def test_cancelar_rep_solicitada_sin_motivo_guardado_es_02(self):  # EC-806
        resp, cobro, cancel = self._cancelar_rep({"Status": "canceled"}, motivo_sat="03", rep_cancelacion_solicitada=True)
        self.assertIn("motivo 02", str(resp.data["motivo_sat"]))
        cancel.assert_not_called()

        resp, cobro, cancel = self._cancelar_rep({"Status": "canceled"}, motivo_sat=None, cobro=cobro)
        self.assertEqual(resp.status_code, 200, resp.data)
        cancel.assert_called_once_with("REP-ID", "02")

    def test_cancelar_rep_sin_uuid_pero_con_id_de_facturama_se_destraba(self):
        resp, cobro, cancel = self._cancelar_rep({"Status": "canceled"}, rep_uuid=None, rep_pendiente=True)

        self.assertEqual(resp.status_code, 200, resp.data)
        cancel.assert_called_once_with("REP-ID", "02")
        self.assertFalse(cobro.rep_pendiente)

    def test_descarga_del_rep_sin_permiso_de_facturama_y_acotada_a_la_empresa(self):
        cobro = Cobro.objects.get(pk=self._cobrar(self._cxc(), "60.00").data["id"])
        url = f"{COBROS_URL}{cobro.pk}/rep/"
        cliente = self._client(self.a["usuario"])
        with patch("finanzas.api.views.FacturamaService") as servicio:
            servicio.return_value.get_cfdi_file.return_value = {"Content": "UERG", "ContentType": "application/pdf"}
            self.assertEqual(cliente.get(url).status_code, 400)  # sin REP timbrado
            Cobro.objects.filter(pk=cobro.pk).update(rep_uuid="U", rep_facturama_id="REP-ID")
            resp = cliente.get(url, {"formato": "xml"})
            self.assertEqual(cliente.get(url, {"formato": "doc"}).status_code, 400)
            self.assertEqual(self._client(self.b["usuario"]).get(url).status_code, 404)
        self.assertEqual((resp.status_code, resp.data["Content"]), (200, "UERG"))
        servicio.return_value.get_cfdi_file.assert_called_once_with("xml", "issued", "REP-ID")

    def test_cancelar_un_borrador_no_toca_saldos_ni_banco(self):
        cxc = self._cxc()
        resp = self._cobrar(cxc, "60.00", estatus=Cobro.Estatus.BORRADOR.value)
        cobro = Cobro.objects.get(pk=resp.data["id"])
        banco = self._banco(cobro)

        resp = self._client(self.a["usuario"]).post(f"{COBROS_URL}{cobro.pk}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        cobro.refresh_from_db()
        cxc.refresh_from_db()
        self.assertEqual(cobro.estatus, Cobro.Estatus.CANCELADO)
        self.assertEqual(cxc.saldo, Decimal("100.00"))
        self.assertEqual(self._banco(cobro), banco)

    def test_borrar_un_cobro_aplicado_lo_cancela_y_sigue_visible(self):
        cxc = self._cxc()
        cobro = Cobro.objects.get(pk=self._cobrar(cxc, "60.00").data["id"])

        resp = self._client(self.a["usuario"]).delete(f"{COBROS_URL}{cobro.pk}/?motivo=Prueba")

        self.assertEqual(resp.status_code, 204)
        cobro.refresh_from_db()
        cxc.refresh_from_db()
        self.assertEqual(cobro.estatus, Cobro.Estatus.CANCELADO)
        # #1396: queda Cancelado y visible, con su motivo, igual que con ``POST cancelar/``.
        self.assertTrue(cobro.activo)
        self.assertEqual(cobro.motivo_cancelacion, "Prueba")
        self.assertEqual(cxc.saldo, Decimal("100.00"))
        detalle = self._client(self.a["usuario"]).get(f"{COBROS_URL}{cobro.pk}/")
        self.assertEqual((detalle.status_code, detalle.data["estatus"]), (200, Cobro.Estatus.CANCELADO))

    # EC-537: moneda del cobro = la de su cuenta; fuera de MXN exige tipo de cambio y el REP lo usa.
    @property
    def usd(self):
        return Moneda.objects.get_or_create(codigo_iso="USD", defaults={"nombre": "Dolar"})[0]

    def _cobrar_usd(self, **extra):
        empresa = self.a["empresa"]
        factura = Factura.objects.create(
            empresa=empresa, sucursal=self.a["sucursal"], cliente=self.a["cliente"], moneda=self.usd,
        )
        cxc = CuentaPorCobrar.objects.create(
            empresa=empresa, cliente=self.a["cliente"], factura=factura, total=Decimal("100.00"), saldo=Decimal("100.00"),
        )
        cuenta = self._crear_cuenta_bancaria(empresa)
        CuentaBancaria.objects.filter(pk=cuenta.pk).update(moneda=self.usd)
        cuenta.refresh_from_db()
        return self._cobrar(cxc, "100.00", cuenta=cuenta, **extra)

    def test_cobro_toma_folio_de_la_serie_cobros(self):
        primero = self._cobrar(self._cxc(), "10.00")
        segundo = self._cobrar(self._cxc(), "10.00")

        self.assertEqual((primero.data["folio"], segundo.data["folio"]), ("COB-000001", "COB-000002"))

    def test_cobro_sin_serie_cobros_no_se_aplica(self):  # #662
        SerieFolio.objects.filter(sucursal=self.a["sucursal"], tipo_documento="COBROS").delete()

        resp = self._cobrar(self._cxc(), "10.00")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("folio", resp.data)

    def test_folio_repetido_en_la_empresa_no_se_aplica(self):  # #663
        self._cobrar(self._cxc(), "10.00")
        SerieFolio.objects.filter(sucursal=self.a["sucursal"], tipo_documento="COBROS").update(folio_actual=0)

        resp = self._cobrar(self._cxc(), "10.00")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("folio", resp.data)

    def test_cobro_en_mxn_toma_la_moneda_de_la_cuenta_y_fuerza_tipo_cambio_1(self):
        resp = self._cobrar(self._cxc(), "50.00", tipo_cambio="17.5")

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data["moneda"], self.moneda.pk)
        self.assertEqual(Decimal(resp.data["tipo_cambio"]), 1)

    def test_cobro_en_usd_exige_tipo_cambio(self):
        resp = self._cobrar_usd()

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("tipo_cambio", resp.data)
        self.assertEqual(Cobro.objects.count(), 0)

    def test_cobro_en_usd_guarda_tipo_cambio(self):
        resp = self._cobrar_usd(tipo_cambio="17.250000")

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data["moneda"], self.usd.pk)
        self.assertEqual(Decimal(resp.data["tipo_cambio"]), Decimal("17.25"))

    def test_cuenta_en_otra_moneda_que_la_factura_se_rechaza(self):
        cxc = self._cxc()
        Factura.objects.filter(pk=cxc.factura_id).update(moneda=self.usd)

        resp = self._cobrar(cxc)

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("cuenta_bancaria", resp.data)

    def test_rep_en_usd_lleva_moneda_y_tipo_de_cambio(self):
        from types import SimpleNamespace
        from finanzas.services.facturama import cfdi_payload

        cobro = Cobro.objects.get(pk=self._cobrar_usd(tipo_cambio="17.25").data["id"])
        Factura.objects.update(cfdi_uuid="UUID-USD")
        ppd = SimpleNamespace(metodo_pago="PPD", cliente_rfc="XAXX010101000", empresa_id=self.a["empresa"].pk)
        self.a["sucursal"].__class__.objects.filter(pk=self.a["sucursal"].pk).update(cp="64000")
        with patch.object(Factura, "pedido", ppd, create=True), patch.object(cfdi_payload, "_receptor", return_value={}):
            payload = cfdi_payload.construir_payload_rep(cobro)
        pago = payload["Complemento"]["Payments"][0]
        self.assertEqual(pago["Currency"], "USD")
        self.assertEqual(pago["ExchangeRate"], 17.25)
        self.assertEqual(pago["RelatedDocuments"][0]["Currency"], "USD")

    def test_rep_rechaza_factura_con_cancelacion_en_proceso(self):
        from types import SimpleNamespace
        from finanzas.services.facturama import cfdi_payload

        cobro = Cobro.objects.get(pk=self._cobrar_usd(tipo_cambio="17.25").data["id"])
        ppd = SimpleNamespace(metodo_pago="PPD", cliente_rfc="XAXX010101000", empresa_id=self.a["empresa"].pk)
        # EC-806: también con la cancelación reservada (en vuelo o sin respuesta de Facturama).
        for campos in ({"cfdi_cancelacion_solicitada": True}, {"cfdi_cancelacion_en_curso_desde": timezone.now()}):
            with self.subTest(campos=list(campos)):
                Factura.objects.update(
                    **{"cfdi_uuid": "UUID-USD", "cfdi_cancelacion_solicitada": False,
                       "cfdi_cancelacion_en_curso_desde": None, **campos}
                )
                with patch.object(Factura, "pedido", ppd, create=True), patch.object(cfdi_payload, "_receptor", return_value={}):
                    with self.assertRaisesMessage(ErrorDeNegocio, "cancelación está en proceso"):
                        cfdi_payload.construir_payload_rep(cobro)

    def test_cancelar_sin_motivo_o_con_mas_de_500_responde_400(self):
        # #1356: el motivo es obligatorio por cualquier camino; #1399: más de 500 ya no se corta.
        cobro = Cobro.objects.get(pk=self._cobrar(self._cxc(), "60.00").data["id"])
        client = self._client(self.a["usuario"])
        url = f"{COBROS_URL}{cobro.pk}/"
        for nombre, llamar in (
            ("cancelar", lambda: client.post(url + "cancelar/", {}, format="json")),
            ("cancelar-largo", lambda: client.post(url + "cancelar/", {"motivo": "x" * 501}, format="json")),
            ("patch", lambda: client.patch(url, {"estatus": "Cancelado"}, format="json")),
            ("delete", lambda: client.delete(url)),
        ):
            with self.subTest(nombre):
                resp = llamar()
                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertIn("motivo", resp.data)
                cobro.refresh_from_db()
                self.assertEqual(cobro.estatus, Cobro.Estatus.APLICADO)

    def test_sin_cancelar_fin_cobros_no_cancela_el_cobro(self):
        cobro = Cobro.objects.get(pk=self._cobrar(self._cxc(), "60.00").data["id"])
        client = self._client(self._usuario_sin_cancelar())
        url = f"{COBROS_URL}{cobro.pk}/"
        for nombre, llamar in (
            ("cancelar", lambda: client.post(url + "cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")),
            ("patch", lambda: client.patch(url, {"estatus": "Cancelado", "motivo": MOTIVO_PRUEBA}, format="json")),
            ("delete", lambda: client.delete(url + "?motivo=Prueba")),
        ):
            with self.subTest(nombre):
                self._assert_403_sin_cancelar(llamar(), "CANCELAR-FIN-COBROS")
                cobro.refresh_from_db()
                self.assertEqual(cobro.estatus, Cobro.Estatus.APLICADO)


class F0CuentaPorCobrarSoloLecturaTests(FinanzasBase):
    """Saldo y estatus de la CxC los mueven los servicios, no el cliente HTTP."""

    def _cxc(self):
        factura = Factura.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], cliente=self.a["cliente"], moneda=self.moneda,
        )
        return CuentaPorCobrar.objects.create(
            empresa=self.a["empresa"], cliente=self.a["cliente"], factura=factura,
            total=Decimal("100.00"), saldo=Decimal("100.00"),
        )

    def test_no_hay_alta_manual_de_cxc(self):
        resp = self._client(self.a["usuario"]).post(CXC_URL, {"total": "100.00"}, format="json")

        self.assertEqual(resp.status_code, 405)

    def test_patch_no_cambia_saldo_ni_estatus(self):
        cxc = self._cxc()

        resp = self._client(self.a["usuario"]).patch(
            f"{CXC_URL}{cxc.pk}/", {"saldo": "0.00", "estatus": "Pagada"}, format="json"
        )

        self.assertEqual(resp.status_code, 200, resp.data)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("100.00"))
        self.assertEqual(cxc.estatus, CuentaPorCobrar.EstatusCxC.PENDIENTE)

    def test_patch_rechaza_cambiar_el_total(self):
        cxc = self._cxc()

        resp = self._client(self.a["usuario"]).patch(f"{CXC_URL}{cxc.pk}/", {"total": "5.00"}, format="json")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("total", resp.data)


class F0PolizaDetalleCargoXorAbonoTests(FinanzasBase):
    """El constraint vivía fuera de ``Meta`` y no se aplicaba."""

    def setUp(self):
        empresa = self.a["empresa"]
        self.cuenta, _, centro = self._crear_cuentas_contables(empresa)
        self.poliza = Poliza.objects.create(empresa=empresa, sucursal=self.a["sucursal"], centro_costo=centro)

    def _linea(self, **montos):
        return PolizaDetalle(poliza=self.poliza, cuenta_contable=self.cuenta, **montos)

    def test_acepta_solo_cargo_o_solo_abono(self):
        self._linea(cargo=Decimal("10.00"), abono=Decimal("0.00")).save()
        self._linea(cargo=Decimal("0.00"), abono=Decimal("10.00")).save()

    def test_rechaza_cargo_y_abono_a_la_vez(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            self._linea(cargo=Decimal("10.00"), abono=Decimal("5.00")).save()

    def test_rechaza_renglon_en_ceros(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            self._linea(cargo=Decimal("0.00"), abono=Decimal("0.00")).save()

    def test_rechaza_importes_negativos(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            self._linea(cargo=Decimal("-10.00"), abono=Decimal("0.00")).save()


class MotorPolizasBase(FinanzasBase):
    """Plan contable mínimo y contabilización encendida para probar el motor."""

    def setUp(self):
        self.empresa = self.a["empresa"]
        self.sucursal = self.a["sucursal"]
        self.clientes = self._cuenta("1120", CuentaContable.CuentaTipo.ACTIVO)
        self.ventas = self._cuenta("4100", CuentaContable.CuentaTipo.INGRESO)
        self.iva = self._cuenta("2170", CuentaContable.CuentaTipo.PASIVO)
        self._config(ConceptoContable.CLIENTES, self.clientes)
        self._config(ConceptoContable.INGRESO_VENTAS, self.ventas)
        self._config(ConceptoContable.IVA_TRASLADADO, self.iva)
        self.factura = Factura.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.a["cliente"], moneda=self.moneda,
        )
        self._encender()

    def _cuenta(self, codigo, tipo):
        return CuentaContable.objects.create(
            empresa=self.empresa, codigo=codigo, nombre=f"Cuenta {codigo}", tipo=tipo
        )

    def _config(self, concepto, cuenta):
        return ConfiguracionContable.objects.create(
            empresa=self.empresa, concepto=concepto, cuenta_contable=cuenta
        )

    def _encender(self, **extra):
        ParametrosContabilidad.objects.update_or_create(
            empresa=self.empresa, defaults={"contabilizacion_automatica": True, **extra}
        )

    def _lineas(self, total="116.00", neto="100.00", iva="16.00"):
        return [
            {"concepto": ConceptoContable.CLIENTES, "cargo": total, "factura": self.factura},
            {"concepto": ConceptoContable.INGRESO_VENTAS, "abono": neto, "factura": self.factura},
            {"concepto": ConceptoContable.IVA_TRASLADADO, "abono": iva, "factura": self.factura},
        ]

    def _generar(self, origen_id=None, fecha=None, lineas=None):
        return PolizaMotorService.generar(
            empresa_id=self.empresa.pk,
            sucursal_id=self.sucursal.pk,
            origen_tipo="Factura",
            origen_id=origen_id or self.factura.pk,
            fecha=fecha or date(2026, 3, 1),
            tipo=Poliza.PolizaTipo.INGRESO,
            concepto="Factura de prueba",
            lineas=lineas or self._lineas(),
            usuario=self.a["usuario"],
        )


class F1MotorDePolizasTests(MotorPolizasBase):
    """Motor de pólizas automáticas y contrapóliza."""

    # -- generar -----------------------------------------------------------

    def test_genera_una_poliza_contabilizada_y_cuadrada(self):
        poliza = self._generar()

        self.assertEqual(poliza.estatus, Poliza.PolizaStatus.CONTABILIZADA)
        self.assertEqual(poliza.fecha, date(2026, 3, 1))
        self.assertTrue(poliza.folio)
        self.assertEqual(PolizaService.calcular_sumas(poliza), (Decimal("116.00"), Decimal("116.00")))
        cuentas = list(poliza.poliza_detalles.order_by("orden").values_list("cuenta_contable_id", flat=True))
        self.assertEqual(cuentas, [self.clientes.pk, self.ventas.pk, self.iva.pk])
        self.assertEqual(poliza.poliza_detalles.first().factura_id, self.factura.pk)

    def test_sin_origen_falla_y_no_toma_una_poliza_manual(self):
        """#1574: sin ``origen_tipo``/``origen_id`` no nace una póliza automática sin origen,
        ni se devuelve una manual (``NULL``) como si fuera la del documento."""
        manual = Poliza.objects.create(empresa=self.empresa, sucursal=self.sucursal, concepto="Manual")
        for origen_tipo, origen_id in ((None, self.factura.pk), ("", self.factura.pk), ("Factura", None)):
            with self.subTest(origen_tipo=origen_tipo, origen_id=origen_id):
                with self.assertRaisesMessage(ValueError, "requiere origen_tipo y origen_id"):
                    PolizaMotorService.generar(
                        empresa_id=self.empresa.pk, sucursal_id=self.sucursal.pk, origen_tipo=origen_tipo,
                        origen_id=origen_id, fecha=date(2026, 3, 1), tipo=Poliza.PolizaTipo.INGRESO,
                        concepto="Factura de prueba", lineas=self._lineas(), usuario=self.a["usuario"],
                    )
        self.assertEqual(list(Poliza.objects.values_list("pk", flat=True)), [manual.pk])

    def test_no_genera_renglones_en_ceros(self):
        poliza = self._generar(lineas=self._lineas("100.00", "100.00", "0.00"))

        self.assertEqual(poliza.poliza_detalles.count(), 2)

    def test_es_idempotente_por_documento(self):
        primera = self._generar()
        segunda = self._generar()

        self.assertEqual(primera.pk, segunda.pk)
        self.assertEqual(Poliza.objects.filter(origen_tipo="Factura").count(), 1)

    def test_con_el_interruptor_apagado_no_genera(self):
        self._encender(contabilizacion_automatica=False)

        self.assertIsNone(self._generar())
        self.assertFalse(Poliza.objects.exists())

    def test_respeta_la_fecha_de_inicio(self):
        self._encender(fecha_inicio_contabilizacion=date(2026, 6, 1))

        self.assertIsNone(self._generar(fecha=date(2026, 5, 31)))
        self.assertIsNotNone(self._generar(fecha=date(2026, 6, 1)))

    def test_cuenta_faltante_reporta_todos_los_conceptos_y_no_deja_nada(self):
        ConfiguracionContable.objects.filter(
            concepto__in=[ConceptoContable.INGRESO_VENTAS, ConceptoContable.IVA_TRASLADADO]
        ).delete()

        with self.assertRaises(ErrorDeNegocio) as ctx:
            self._generar()

        mensaje = str(ctx.exception.message_dict)
        self.assertIn("Ingresos por ventas", mensaje)
        self.assertIn("IVA trasladado", mensaje)
        self.assertFalse(Poliza.objects.exists())

    def test_rechaza_una_cuenta_de_agrupacion(self):
        CuentaContable.objects.filter(pk=self.ventas.pk).update(acepta_movimientos=False)

        with self.assertRaises(ErrorDeNegocio):
            self._generar()
        self.assertFalse(Poliza.objects.exists())

    def test_rechaza_un_asiento_descuadrado_y_no_deja_nada(self):
        with self.assertRaises(ErrorDeNegocio):
            self._generar(lineas=self._lineas(total="116.00", neto="100.00", iva="10.00"))
        self.assertFalse(Poliza.objects.exists())

    def test_costo_fijo_de_consultas_por_poliza(self):
        self._generar()  # abre la serie de folios
        # 16 fijas: +3 desde la bitácora de documentos (SAVEPOINT, INSERT del alta, RELEASE);
        # el folio por empresa (#1573) bloquea la serie una vez, revisa que el folio esté libre
        # y lo consume, sin el SAVEPOINT ni el segundo ``resolve`` de antes (-2).
        with self.assertNumQueries(16):
            self._generar(origen_id=self.factura.pk + 1000)

    # -- contrapóliza ------------------------------------------------------

    def test_contrapoliza_invierte_cada_renglon_y_cancela_la_original(self):
        original = self._generar()

        reversa = PolizaService.cancelar(original, self.a["usuario"])

        original.refresh_from_db()
        self.assertEqual(original.estatus, Poliza.PolizaStatus.CANCELADA)
        self.assertEqual(reversa.estatus, Poliza.PolizaStatus.CONTABILIZADA)
        self.assertEqual(reversa.poliza_reversa_de_id, original.pk)
        self.assertEqual(reversa.fecha, timezone.localdate())
        invertidas = {
            (d.cuenta_contable_id, d.cargo, d.abono) for d in reversa.poliza_detalles.all()
        }
        esperadas = {
            (d.cuenta_contable_id, d.abono, d.cargo) for d in original.poliza_detalles.all()
        }
        self.assertEqual(invertidas, esperadas)
        self.assertEqual(reversa.poliza_detalles.first().factura_id, self.factura.pk)

    def test_cancelar_dos_veces_no_duplica_la_contrapoliza(self):
        original = self._generar()

        primera = PolizaService.cancelar(original, self.a["usuario"])
        segunda = PolizaService.cancelar(original, self.a["usuario"])

        self.assertEqual(primera.pk, segunda.pk)
        self.assertEqual(Poliza.objects.filter(poliza_reversa_de=original).count(), 1)

    def test_el_documento_cancelado_puede_volver_a_contabilizarse(self):
        original = self._generar()
        PolizaService.cancelar(original, self.a["usuario"])

        self.assertEqual(self._generar().pk, original.pk)

    def test_cancelar_un_borrador_no_genera_contrapoliza(self):
        borrador = Poliza.objects.create(empresa=self.empresa, sucursal=self.sucursal)

        self.assertIsNone(PolizaService.cancelar(borrador))

        borrador.refresh_from_db()
        self.assertEqual(borrador.estatus, Poliza.PolizaStatus.CANCELADA)
        self.assertEqual(Poliza.objects.count(), 1)

    def test_endpoint_cancelar_devuelve_la_contrapoliza(self):
        original = self._generar()

        resp = self._client(self.a["usuario"]).post(f"{POLIZAS_URL}{original.pk}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.data["estatus"], Poliza.PolizaStatus.CANCELADA)
        reversa = Poliza.objects.get(poliza_reversa_de=original)
        self.assertEqual(resp.data["contrapoliza_id"], reversa.pk)

    def test_listado_lee_las_lineas_con_consultas_fijas(self):
        for i in range(5):
            self._generar(origen_id=self.factura.pk + i + 1)
        cliente = self._client(self.a["usuario"])
        cliente.get(POLIZAS_URL)  # calienta sesión y permisos

        with CaptureQueriesContext(connection) as pocas:
            self.assertEqual(cliente.get(POLIZAS_URL).status_code, 200)
        for i in range(10):
            self._generar(origen_id=self.factura.pk + i + 100)
        with CaptureQueriesContext(connection) as muchas:
            self.assertEqual(cliente.get(POLIZAS_URL).status_code, 200)

        self.assertEqual(len(pocas), len(muchas))

    def test_sin_cancelar_fin_polizas_no_cancela_la_poliza(self):
        poliza = self._generar()
        antes = poliza.estatus
        resp = self._client(self._usuario_sin_cancelar()).post(
            f"{POLIZAS_URL}{poliza.pk}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json"
        )
        self._assert_403_sin_cancelar(resp, "CANCELAR-FIN-POLIZAS")
        poliza.refresh_from_db()
        self.assertEqual(poliza.estatus, antes)


class PolizaListadoEC1006Tests(FinanzasBase):
    """``?ordering=`` sin filas repetidas (#1565) y el listado ligero de pólizas (#1566)."""

    def setUp(self):
        self.cargo, self.abono, self.centro = self._crear_cuentas_contables(self.a["empresa"])
        self.client_a = self._client(self.a["usuario"])

    def _poliza(self, lineas, **extra_linea):
        poliza = Poliza.objects.create(empresa=self.a["empresa"], sucursal=self.a["sucursal"], centro_costo=self.centro)
        for i in range(lineas):
            cuenta, campo = (self.cargo, "cargo") if i % 2 == 0 else (self.abono, "abono")
            PolizaDetalle.objects.create(
                poliza=poliza, cuenta_contable=cuenta, orden=i, **{campo: Decimal("50.00")},
                **(extra_linea if i == 0 else {}),
            )
        return poliza

    def _ids(self, resp):
        self.assertEqual(resp.status_code, 200, resp.data)
        return [p["id"] for p in resp.data]

    # -- #1565 ----------------------------------------------------------------

    def test_ordering_por_las_lineas_no_repite_polizas(self):
        for lineas in (0, 2, 3):
            self._poliza(lineas)
        for orden in ("poliza_detalles", "-poliza_detalles", "poliza_detalles__cargo"):
            with self.subTest(orden):
                ids = self._ids(self.client_a.get(POLIZAS_URL, {"ordering": orden}))
                self.assertEqual(len(ids), 3)
                self.assertEqual(len(set(ids)), 3)

    def test_los_demas_campos_de_ordering_siguen_funcionando(self):
        a = self._poliza(2)
        b = self._poliza(2)
        Poliza.objects.filter(pk=a.pk).update(concepto="B")
        Poliza.objects.filter(pk=b.pk).update(concepto="A")
        self.assertEqual(self._ids(self.client_a.get(POLIZAS_URL, {"ordering": "concepto"})), [b.pk, a.pk])
        self.assertEqual(self._ids(self.client_a.get(POLIZAS_URL, {"ordering": "-concepto"})), [a.pk, b.pk])

    def test_las_lineas_salen_por_orden_y_luego_por_id(self):
        """Las líneas en el orden de ``PolizaService`` (``orden``, ``id``; sin ``orden`` al
        final) en el listado, su página y el detalle. Sin ``ORDER BY`` salían en el orden
        físico de la tabla y el listado y su página podían diferir."""
        poliza = Poliza.objects.create(empresa=self.a["empresa"], sucursal=self.a["sucursal"], centro_costo=self.centro)

        def linea(orden, cuenta, **importe):
            return PolizaDetalle.objects.create(poliza=poliza, cuenta_contable=cuenta, orden=orden, **importe).pk

        sin_orden = linea(None, self.abono, abono=Decimal("10.00"))
        segunda = linea(2, self.abono, abono=Decimal("40.00"))
        primera = linea(1, self.cargo, cargo=Decimal("50.00"))
        empate = linea(2, self.cargo, cargo=Decimal("0.01"))
        esperado = [primera, segunda, empate, sin_orden]
        respuestas = {
            "listado": self.client_a.get(POLIZAS_URL),
            "página": self.client_a.get(POLIZAS_URL, {"limit": 1}),
            "detalle": self.client_a.get(f"{POLIZAS_URL}{poliza.pk}/"),
        }
        for nombre, resp in respuestas.items():
            with self.subTest(nombre):
                self.assertEqual(resp.status_code, 200, resp.data)
                data = resp.json()
                data = data["results"][0] if nombre == "página" else data[0] if nombre == "listado" else data
                self.assertEqual([d["id"] for d in data["poliza_detalles"]], esperado)

    def test_ningun_listado_de_finanzas_ordena_por_sus_lineas(self):
        """La regla vive en la base: cobros, pagos y notas de crédito tampoco aceptan sus líneas."""
        from finanzas.api.views import (
            CobroViewSet, FacturaProveedorViewSet, NotaCreditoViewSet, PagoViewSet, PolizaViewSet,
        )
        for viewset, campo in ((CobroViewSet, "cobro_detalles"), (PagoViewSet, "pago_detalles"),
                               (NotaCreditoViewSet, "nota_credito_detalles"), (PolizaViewSet, "poliza_detalles"),
                               (FacturaProveedorViewSet, "factura_proveedor_detalles")):
            with self.subTest(viewset.__name__):
                from rest_framework.request import Request
                from rest_framework.test import APIRequestFactory, force_authenticate

                peticion = APIRequestFactory().get("/")
                force_authenticate(peticion, user=self.a["usuario"])
                vista = viewset()
                vista.action, vista.format_kwarg = "list", None
                vista.request = Request(peticion)
                vista.request.user = self.a["usuario"]
                campos = vista.ordering_fields
                self.assertTrue(campos)
                self.assertFalse([c for c in campos if c.split("__")[0] == campo], campos)

    # -- #1566 ----------------------------------------------------------------

    def test_ligero_conserva_totales_y_quita_las_lineas(self):
        cuadrada = self._poliza(2)
        descuadrada = self._poliza(3)
        vacia = self._poliza(0)
        completo = {p["id"]: p for p in self.client_a.get(POLIZAS_URL).data}

        resp = self.client_a.get(POLIZAS_URL, {"ligero": "1"})

        self.assertEqual(resp.status_code, 200, resp.data)
        ligero = {p["id"]: p for p in resp.data}
        self.assertEqual(set(ligero), {cuadrada.pk, descuadrada.pk, vacia.pk})
        for pk, fila in ligero.items():
            self.assertNotIn("poliza_detalles", fila)
            esperado = {k: v for k, v in completo[pk].items() if k != "poliza_detalles"}
            self.assertEqual({k: v for k, v in fila.items() if k != "tiene_documentos_ligados"}, esperado)
        self.assertEqual((ligero[descuadrada.pk]["total_cargos"], ligero[descuadrada.pk]["total_abonos"]),
                         ("100.00", "50.00"))
        self.assertFalse(ligero[descuadrada.pk]["cuadre_correcto"])
        self.assertEqual(ligero[vacia.pk]["total_cargos"], "0.00")

    def test_ligero_indica_documentos_ligados(self):
        factura = Factura.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], cliente=self.a["cliente"], moneda=self.moneda)
        con = self._poliza(2, factura=factura)
        sin = self._poliza(2)

        filas = {p["id"]: p for p in self.client_a.get(POLIZAS_URL, {"ligero": "true"}).data}

        self.assertIs(filas[con.pk]["tiene_documentos_ligados"], True)
        self.assertIs(filas[sin.pk]["tiene_documentos_ligados"], False)

    def test_ligero_invalido_responde_400_y_sin_ligero_no_cambia(self):
        poliza = self._poliza(2)
        self.assertEqual(self.client_a.get(POLIZAS_URL, {"ligero": "talvez"}).status_code, 400)
        fila = self.client_a.get(POLIZAS_URL).data[0]
        self.assertEqual(len(fila["poliza_detalles"]), 2)
        self.assertNotIn("tiene_documentos_ligados", fila)
        detalle = self.client_a.get(f"{POLIZAS_URL}{poliza.pk}/", {"ligero": "1"}).data
        self.assertEqual(len(detalle["poliza_detalles"]), 2)

    def test_ligero_con_consultas_fijas_y_sin_leer_lineas(self):
        self.client_a.get(POLIZAS_URL, {"ligero": "1"})  # calienta sesión y permisos

        def consultas():
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self.client_a.get(POLIZAS_URL, {"ligero": "1"}).status_code, 200)
            return ctx

        for _ in range(2):
            self._poliza(2)
        pocas = consultas()
        for _ in range(8):
            self._poliza(4)
        muchas = consultas()
        self.assertEqual(len(pocas), len(muchas))
        self.assertFalse([q for q in muchas.captured_queries if q["sql"].lstrip().startswith('SELECT "poliza_detalle"')])


    # -- #1575 ----------------------------------------------------------------

    def test_lectura_incluye_nombre_y_codigo_de_sucursal_sin_consultas_por_fila(self):
        poliza = self._poliza(2)
        suc = self.a["sucursal"]
        detalle = self.client_a.get(f"{POLIZAS_URL}{poliza.pk}/").data
        self.assertEqual((detalle["sucursal_nombre"], detalle["sucursal_codigo"]), (suc.nombre, suc.codigo))
        for params in ({}, {"ligero": "1"}):
            with self.subTest(params):
                fila = self.client_a.get(POLIZAS_URL, params).data[0]
                self.assertEqual((fila["sucursal_nombre"], fila["sucursal_codigo"]), (suc.nombre, suc.codigo))

        def consultas():
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self.client_a.get(POLIZAS_URL).status_code, 200)
            return len(ctx)

        pocas = consultas()
        for _ in range(5):
            self._poliza(2)
        self.assertEqual(pocas, consultas())

class F2PolizaDeFacturaTests(MotorPolizasBase):
    """La factura de venta contabiliza con el motor: Clientes / Ventas / IVA."""

    def _factura(self, **extra):
        datos = dict(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.a["cliente"], moneda=self.moneda,
            folio="F-100", subtotal=Decimal("100.00"), descuento=Decimal("0.00"),
            impuestos=Decimal("16.00"), total=Decimal("116.00"),
        )
        datos.update(extra)
        return Factura.objects.create(**datos)

    def test_genera_cargo_a_clientes_y_abonos_a_ventas_e_iva(self):
        factura = self._factura()

        poliza = FacturaPolizaService.generar(factura, self.a["usuario"])

        self.assertEqual(poliza.tipo, Poliza.PolizaTipo.INGRESO)
        self.assertEqual(poliza.fecha, factura.fecha_emision)
        self.assertEqual(poliza.origen_id, factura.pk)
        renglones = {
            d.cuenta_contable_id: (d.cargo, d.abono) for d in poliza.poliza_detalles.all()
        }
        self.assertEqual(renglones, {
            self.clientes.pk: (Decimal("116.00"), Decimal("0.00")),
            self.ventas.pk: (Decimal("0.00"), Decimal("100.00")),
            self.iva.pk: (Decimal("0.00"), Decimal("16.00")),
        })

    def test_el_descuento_baja_el_ingreso_neto(self):
        factura = self._factura(
            subtotal=Decimal("100.00"), descuento=Decimal("10.00"),
            impuestos=Decimal("14.40"), total=Decimal("104.40"),
        )

        poliza = FacturaPolizaService.generar(factura)

        self.assertEqual(
            poliza.poliza_detalles.get(cuenta_contable=self.ventas).abono, Decimal("90.00")
        )

    def test_sin_impuestos_no_hay_renglon_de_iva(self):
        factura = self._factura(impuestos=Decimal("0.00"), total=Decimal("100.00"))

        poliza = FacturaPolizaService.generar(factura)

        self.assertEqual(poliza.poliza_detalles.count(), 2)

    def test_con_el_interruptor_apagado_no_genera(self):
        self._encender(contabilizacion_automatica=False)

        self.assertIsNone(FacturaPolizaService.generar(self._factura()))

    def test_previsualizar_no_guarda_y_funciona_con_el_interruptor_apagado(self):
        self._encender(contabilizacion_automatica=False)
        factura = self._factura()

        resp = self._client(self.a["usuario"]).get(f"/api/v1/finanzas/facturas/{factura.pk}/previsualizar-poliza/")

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertTrue(resp.data["cuadre_correcto"])
        self.assertEqual(resp.data["total_cargos"], "116.00")
        self.assertEqual([r["cuenta_codigo"] for r in resp.data["renglones"]], ["1120", "4100", "2170"])
        self.assertFalse(Poliza.objects.exists())

    def test_previsualizar_de_otra_empresa_responde_404(self):
        factura = self._factura()

        resp = self._client(self.b["usuario"]).get(f"/api/v1/finanzas/facturas/{factura.pk}/previsualizar-poliza/")

        self.assertEqual(resp.status_code, 404)


class F3PolizaDeCobroYPagoTests(MotorPolizasBase):
    """Cobro: Banco / Clientes. Pago: Proveedores / Banco. Cancelar genera la contrapóliza."""

    def setUp(self):
        super().setUp()
        self.banco_contable = self._cuenta("1020", CuentaContable.CuentaTipo.ACTIVO)
        self.proveedores = self._cuenta("2110", CuentaContable.CuentaTipo.PASIVO)
        self._config(ConceptoContable.PROVEEDORES, self.proveedores)
        self.cuenta_bancaria = self._crear_cuenta_bancaria(self.empresa)
        self.cuenta_bancaria.cuenta_contable = self.banco_contable
        self.cuenta_bancaria.save()

    def _cobrar(self, importe="100.00"):
        cxc = CuentaPorCobrar.objects.create(
            empresa=self.empresa, cliente=self.a["cliente"], factura=self.factura,
            total=Decimal("1000.00"), saldo=Decimal("1000.00"),
        )
        resp = self._client(self.a["usuario"]).post(COBROS_URL, {
            "cliente": self.a["cliente"].pk, "cuenta_bancaria": self.cuenta_bancaria.pk,
            "total_cobrado": importe, "fecha_cobro": "2026-03-05",
            "cobro_detalles": [{"cxc": cxc.pk, "importe_aplicado": importe}],
        }, format="json")
        return resp

    def _pagar(self, importe="100.00"):
        proveedor, _, _, _, _, _, factura = self._crear_oc_recepcion_y_factura_proveedor(
            self.empresa, self.sucursal, self.a["usuario"]
        )
        FacturaProveedor.objects.filter(pk=factura.pk).update(
            total=Decimal("1000.00"), estatus=FacturaProveedor.FacturaProveedorStatus.REGISTRADA
        )
        cxp = CuentaPorPagar.objects.create(
            empresa=self.empresa, proveedor=proveedor, factura_proveedor=factura,
            total=Decimal("1000.00"), saldo=Decimal("1000.00"),
        )
        return self._client(self.a["usuario"]).post(PAGOS_URL, {
            "proveedor": proveedor.pk, "cuenta_bancaria": self.cuenta_bancaria.pk,
            "total_pagado": importe, "fecha_pago": "2026-03-06",
            "pago_detalles": [{"cxp": cxp.pk, "importe_aplicado": importe}],
        }, format="json"), factura

    def _renglones(self, poliza):
        return {d.cuenta_contable_id: (d.cargo, d.abono) for d in poliza.poliza_detalles.all()}

    def _cxp_registrada(self):
        proveedor, _, _, _, _, _, factura = self._crear_oc_recepcion_y_factura_proveedor(
            self.empresa, self.sucursal, self.a["usuario"]
        )
        FacturaProveedor.objects.filter(pk=factura.pk).update(
            total=Decimal("100.00"), estatus=FacturaProveedor.FacturaProveedorStatus.REGISTRADA
        )
        cxp = CuentaPorPagar.objects.create(
            empresa=self.empresa, proveedor=proveedor, factura_proveedor=factura,
            total=Decimal("100.00"), saldo=Decimal("100.00"),
        )
        return proveedor, factura, cxp

    def _post_pago(self, proveedor, total, detalles):
        return self._client(self.a["usuario"]).post(PAGOS_URL, {
            "proveedor": proveedor.pk, "cuenta_bancaria": self.cuenta_bancaria.pk, "estatus": "Aplicado",
            "total_pagado": total, "fecha_pago": "2026-03-06", "pago_detalles": detalles,
        }, format="json")

    def _saldo_banco(self):
        return CuentaBancaria.objects.get(pk=self.cuenta_bancaria.pk).saldo_actual

    def test_1546_cxp_repetida_en_el_pago_da_400_sin_mover_saldos(self):
        proveedor, _, cxp = self._cxp_registrada()
        saldo_banco = self._saldo_banco()

        resp = self._post_pago(proveedor, "120.00", [
            {"cxp": cxp.pk, "importe_aplicado": "60.00"}, {"cxp": cxp.pk, "importe_aplicado": "60.00"},
        ])

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("pago_detalles", resp.data)
        cxp.refresh_from_db()
        self.assertEqual(cxp.saldo, Decimal("100.00"))
        self.assertEqual(self._saldo_banco(), saldo_banco)

    def test_1545_cxp_en_otra_moneda_que_la_cuenta_da_400(self):
        proveedor, factura, cxp = self._cxp_registrada()
        usd = Moneda.objects.create(codigo_iso="USD", nombre="Dolar 1545")
        FacturaProveedor.objects.filter(pk=factura.pk).update(moneda=usd)
        saldo_banco = self._saldo_banco()

        resp = self._post_pago(proveedor, "100.00", [{"cxp": cxp.pk, "importe_aplicado": "100.00"}])

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("cuenta_bancaria", resp.data)
        cxp.refresh_from_db()
        self.assertEqual(cxp.saldo, Decimal("100.00"))
        self.assertEqual(self._saldo_banco(), saldo_banco)

    # -- cobro ---------------------------------------------------------------

    def test_el_cobro_asienta_banco_contra_clientes(self):
        resp = self._cobrar()

        self.assertEqual(resp.status_code, 201, resp.data)
        poliza = Poliza.objects.get(origen_tipo="Cobro", origen_id=resp.data["id"])
        self.assertEqual(poliza.tipo, Poliza.PolizaTipo.INGRESO)
        self.assertEqual(poliza.fecha, date(2026, 3, 5))
        self.assertEqual(poliza.sucursal_id, self.sucursal.pk)
        self.assertEqual(self._renglones(poliza), {
            self.banco_contable.pk: (Decimal("100.00"), Decimal("0.00")),
            self.clientes.pk: (Decimal("0.00"), Decimal("100.00")),
        })
        self.assertEqual(poliza.poliza_detalles.first().cobro_id, resp.data["id"])

    def test_cobro_con_interruptor_apagado_no_genera_poliza(self):
        self._encender(contabilizacion_automatica=False)

        self.assertEqual(self._cobrar().status_code, 201)

        self.assertFalse(Poliza.objects.exists())

    def test_cobro_sin_cuenta_contable_del_banco_da_400_y_no_deja_nada(self):
        CuentaBancaria.objects.filter(pk=self.cuenta_bancaria.pk).update(cuenta_contable=None)

        resp = self._cobrar()

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertFalse(Cobro.objects.exists())
        self.assertFalse(Poliza.objects.exists())

    def test_cancelar_el_cobro_genera_la_contrapoliza(self):
        cobro_id = self._cobrar().data["id"]
        original = Poliza.objects.get(origen_tipo="Cobro", origen_id=cobro_id)

        resp = self._client(self.a["usuario"]).post(f"{COBROS_URL}{cobro_id}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        original.refresh_from_db()
        self.assertEqual(original.estatus, Poliza.PolizaStatus.CANCELADA)
        reversa = Poliza.objects.get(poliza_reversa_de=original)
        self.assertEqual(self._renglones(reversa), {
            self.banco_contable.pk: (Decimal("0.00"), Decimal("100.00")),
            self.clientes.pk: (Decimal("100.00"), Decimal("0.00")),
        })

    def test_cancelar_por_patch_tambien_genera_la_contrapoliza(self):
        cobro_id = self._cobrar().data["id"]

        resp = self._client(self.a["usuario"]).patch(f"{COBROS_URL}{cobro_id}/", {"estatus": "Cancelado", "motivo": MOTIVO_PRUEBA}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(Poliza.objects.filter(poliza_reversa_de__isnull=False).count(), 1)

    def test_cancelar_un_cobro_en_borrador_no_genera_poliza(self):
        cxc = CuentaPorCobrar.objects.create(
            empresa=self.empresa, cliente=self.a["cliente"], factura=self.factura,
            total=Decimal("100.00"), saldo=Decimal("100.00"),
        )
        resp = self._client(self.a["usuario"]).post(COBROS_URL, {
            "cliente": self.a["cliente"].pk, "cuenta_bancaria": self.cuenta_bancaria.pk,
            "total_cobrado": "100.00", "estatus": "Borrador",
            "cobro_detalles": [{"cxc": cxc.pk, "importe_aplicado": "100.00"}],
        }, format="json")

        self._client(self.a["usuario"]).post(f"{COBROS_URL}{resp.data['id']}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")

        self.assertFalse(Poliza.objects.exists())

    # -- pago ----------------------------------------------------------------

    def test_el_pago_asienta_proveedores_contra_banco(self):
        resp, factura = self._pagar()

        self.assertEqual(resp.status_code, 201, resp.data)
        poliza = Poliza.objects.get(origen_tipo="Pago", origen_id=resp.data["id"])
        self.assertEqual(poliza.tipo, Poliza.PolizaTipo.EGRESO)
        self.assertEqual(poliza.fecha, date(2026, 3, 6))
        self.assertEqual(poliza.sucursal_id, factura.sucursal_id)
        self.assertEqual(self._renglones(poliza), {
            self.proveedores.pk: (Decimal("100.00"), Decimal("0.00")),
            self.banco_contable.pk: (Decimal("0.00"), Decimal("100.00")),
        })

    def test_cancelar_el_pago_genera_la_contrapoliza(self):
        resp, _ = self._pagar()
        original = Poliza.objects.get(origen_tipo="Pago", origen_id=resp.data["id"])

        self._client(self.a["usuario"]).post(f"{PAGOS_URL}{resp.data['id']}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")

        original.refresh_from_db()
        self.assertEqual(original.estatus, Poliza.PolizaStatus.CANCELADA)
        reversa = Poliza.objects.get(poliza_reversa_de=original)
        self.assertEqual(self._renglones(reversa), {
            self.proveedores.pk: (Decimal("0.00"), Decimal("100.00")),
            self.banco_contable.pk: (Decimal("100.00"), Decimal("0.00")),
        })

    def test_pago_con_interruptor_apagado_no_genera_poliza(self):
        self._encender(contabilizacion_automatica=False)

        resp, _ = self._pagar()

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertFalse(Poliza.objects.exists())


MOVIMIENTOS_URL = "/api/v1/finanzas/movimientos-bancarios/"


class F4PolizaDeNotaFacturaProveedorYMovimientoTests(MotorPolizasBase):
    """Nota de crédito, factura de proveedor y movimiento bancario manual."""

    def setUp(self):
        super().setUp()
        self.devoluciones = self._cuenta("4150", CuentaContable.CuentaTipo.INGRESO)
        self.compras = self._cuenta("1150", CuentaContable.CuentaTipo.ACTIVO)
        self.iva_acreditable = self._cuenta("1190", CuentaContable.CuentaTipo.ACTIVO)
        self.proveedores = self._cuenta("2110", CuentaContable.CuentaTipo.PASIVO)
        self.banco_contable = self._cuenta("1020", CuentaContable.CuentaTipo.ACTIVO)
        for concepto, cuenta in (
            (ConceptoContable.DEVOLUCIONES_VENTAS, self.devoluciones),
            (ConceptoContable.COMPRAS_INVENTARIO, self.compras),
            (ConceptoContable.IVA_ACREDITABLE, self.iva_acreditable),
            (ConceptoContable.PROVEEDORES, self.proveedores),
        ):
            self._config(concepto, cuenta)
        self.cuenta_bancaria = self._crear_cuenta_bancaria(self.empresa)
        self.cuenta_bancaria.cuenta_contable = self.banco_contable
        self.cuenta_bancaria.save()

    def _renglones(self, poliza):
        return {d.cuenta_contable_id: (d.cargo, d.abono) for d in poliza.poliza_detalles.all()}

    # -- nota de crédito -----------------------------------------------------

    def _nota(self, estatus="Emitida"):
        Factura.objects.filter(pk=self.factura.pk).update(total=Decimal("116.00"))
        CuentaPorCobrar.objects.create(
            empresa=self.empresa, cliente=self.a["cliente"], factura=self.factura,
            total=Decimal("116.00"), saldo=Decimal("116.00"),
        )
        return self._client(self.a["usuario"]).post(NOTAS_CREDITO_URL, {
            "factura": self.factura.pk, "cliente": self.a["cliente"].pk, "estatus": estatus,
            "subtotal": "100.00", "impuestos": "16.00", "total": "116.00",
        }, format="json")

    def test_la_nota_emitida_asienta_devolucion_e_iva_contra_clientes(self):
        resp = self._nota()

        self.assertEqual(resp.status_code, 201, resp.data)
        poliza = Poliza.objects.get(origen_tipo="NotaCredito", origen_id=resp.data["id"])
        self.assertEqual(poliza.tipo, Poliza.PolizaTipo.DIARIO)
        self.assertEqual(poliza.sucursal_id, self.sucursal.pk)
        self.assertEqual(self._renglones(poliza), {
            self.devoluciones.pk: (Decimal("100.00"), Decimal("0.00")),
            self.iva.pk: (Decimal("16.00"), Decimal("0.00")),
            self.clientes.pk: (Decimal("0.00"), Decimal("116.00")),
        })

    def test_la_nota_en_borrador_no_genera_poliza(self):
        self.assertEqual(self._nota("Borrador").status_code, 201)

        self.assertFalse(Poliza.objects.exists())

    def test_cancelar_la_nota_genera_la_contrapoliza(self):
        nota_id = self._nota().data["id"]
        original = Poliza.objects.get(origen_tipo="NotaCredito", origen_id=nota_id)

        resp = self._client(self.a["usuario"]).post(f"{NOTAS_CREDITO_URL}{nota_id}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        original.refresh_from_db()
        self.assertEqual(original.estatus, Poliza.PolizaStatus.CANCELADA)
        self.assertEqual(Poliza.objects.filter(poliza_reversa_de=original).count(), 1)

    def test_nota_sin_cuenta_de_devoluciones_da_400_y_no_deja_nada(self):
        ConfiguracionContable.objects.filter(concepto=ConceptoContable.DEVOLUCIONES_VENTAS).delete()

        resp = self._nota()

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertFalse(NotaCredito.objects.exists())
        self.assertFalse(Poliza.objects.exists())

    # -- factura de proveedor ------------------------------------------------

    def _factura_proveedor(self, **extra):
        proveedor, producto, oc, oc_detalle, recepcion, recepcion_detalle, _ = (
            self._crear_oc_recepcion_y_factura_proveedor(self.empresa, self.sucursal, self.a["usuario"])
        )
        payload = {
            "proveedor": proveedor.pk, "sucursal": self.sucursal.pk, "oc": oc.pk,
            "recepcion": recepcion.pk, "moneda": self.moneda.pk, "estatus": "Registrada",
            "subtotal": "500.00", "descuento": "0.00", "impuestos": "80.00", "total": "580.00",
            "factura_proveedor_detalles": [{
                "oc_detalle": oc_detalle.pk, "recepcion_detalle": recepcion_detalle.pk,
                "producto": producto.pk, "cantidad": "10", "precio_unitario": "50.00",
                "impuesto": "80.00", "total": "580.00",
            }],
            **extra,
        }
        return self._client(self.a["usuario"]).post(FACTURAS_PROVEEDOR_URL, payload, format="json")

    def test_la_factura_de_proveedor_registrada_asienta_compra_e_iva_contra_proveedores(self):
        resp = self._factura_proveedor()

        self.assertEqual(resp.status_code, 201, resp.data)
        poliza = Poliza.objects.get(origen_tipo="FacturaProveedor", origen_id=resp.data["id"])
        self.assertEqual(self._renglones(poliza), {
            self.compras.pk: (Decimal("500.00"), Decimal("0.00")),
            self.iva_acreditable.pk: (Decimal("80.00"), Decimal("0.00")),
            self.proveedores.pk: (Decimal("0.00"), Decimal("580.00")),
        })
        self.assertEqual(poliza.poliza_detalles.first().factura_proveedor_id, resp.data["id"])

    def test_la_factura_de_proveedor_en_borrador_no_genera_y_al_registrarla_si(self):
        resp = self._factura_proveedor(estatus="Borrador")
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertFalse(Poliza.objects.exists())

        resp = self._client(self.a["usuario"]).patch(
            f"{FACTURAS_PROVEEDOR_URL}{resp.data['id']}/", {"estatus": "Registrada"}, format="json"
        )

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(Poliza.objects.filter(origen_tipo="FacturaProveedor").count(), 1)

    def test_factura_de_proveedor_con_interruptor_apagado_no_genera(self):
        self._encender(contabilizacion_automatica=False)

        self.assertEqual(self._factura_proveedor().status_code, 201)

        self.assertFalse(Poliza.objects.exists())

    # -- movimiento bancario manual -----------------------------------------

    def _movimiento(self, tipo, importe="250.00", **extra):
        return self._client(self.a["usuario"]).post(MOVIMIENTOS_URL, {
            "cuenta_bancaria": self.cuenta_bancaria.pk, "tipo_movimiento": tipo, "importe": importe,
            "fecha": "2026-03-07", "concepto": "Comisión", **extra,
        }, format="json")

    def test_un_retiro_asienta_contrapartida_contra_banco(self):
        gastos = self._cuenta("6200", CuentaContable.CuentaTipo.GASTO)

        resp = self._movimiento("Cargo", cuenta_contable_contrapartida=gastos.pk)

        self.assertEqual(resp.status_code, 201, resp.data)
        poliza = Poliza.objects.get(origen_tipo="MovimientoBancario", origen_id=resp.data["id"])
        self.assertEqual(poliza.tipo, Poliza.PolizaTipo.EGRESO)
        self.assertEqual(poliza.fecha, date(2026, 3, 7))
        self.assertEqual(self._renglones(poliza), {
            gastos.pk: (Decimal("250.00"), Decimal("0.00")),
            self.banco_contable.pk: (Decimal("0.00"), Decimal("250.00")),
        })

    def test_un_deposito_usa_el_concepto_de_contrapartida_si_no_trae_cuenta(self):
        por_identificar = self._cuenta("2180", CuentaContable.CuentaTipo.PASIVO)
        self._config(ConceptoContable.CONTRAPARTIDA_MB_ABONO, por_identificar)

        resp = self._movimiento("Abono")

        self.assertEqual(resp.status_code, 201, resp.data)
        poliza = Poliza.objects.get(origen_tipo="MovimientoBancario", origen_id=resp.data["id"])
        self.assertEqual(poliza.tipo, Poliza.PolizaTipo.INGRESO)
        self.assertEqual(self._renglones(poliza), {
            self.banco_contable.pk: (Decimal("250.00"), Decimal("0.00")),
            por_identificar.pk: (Decimal("0.00"), Decimal("250.00")),
        })

    def test_movimiento_sin_contrapartida_configurada_da_400_y_no_deja_nada(self):
        resp = self._movimiento("Cargo")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertFalse(MovimientoBancario.objects.exists())
        self.assertFalse(Poliza.objects.exists())

    def test_cancelar_el_movimiento_genera_la_contrapoliza(self):
        gastos = self._cuenta("6200", CuentaContable.CuentaTipo.GASTO)
        movimiento_id = self._movimiento("Cargo", cuenta_contable_contrapartida=gastos.pk).data["id"]
        original = Poliza.objects.get(origen_tipo="MovimientoBancario", origen_id=movimiento_id)

        resp = self._client(self.a["usuario"]).post(f"{MOVIMIENTOS_URL}{movimiento_id}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        original.refresh_from_db()
        self.assertEqual(original.estatus, Poliza.PolizaStatus.CANCELADA)
        self.assertEqual(Poliza.objects.filter(poliza_reversa_de=original).count(), 1)

    def test_el_movimiento_de_un_cobro_no_duplica_la_poliza(self):
        cxc = CuentaPorCobrar.objects.create(
            empresa=self.empresa, cliente=self.a["cliente"], factura=self.factura,
            total=Decimal("100.00"), saldo=Decimal("100.00"),
        )

        resp = self._client(self.a["usuario"]).post(COBROS_URL, {
            "cliente": self.a["cliente"].pk, "cuenta_bancaria": self.cuenta_bancaria.pk,
            "total_cobrado": "100.00",
            "cobro_detalles": [{"cxc": cxc.pk, "importe_aplicado": "100.00"}],
        }, format="json")

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(Poliza.objects.count(), 1)
        self.assertEqual(Poliza.objects.get().origen_tipo, "Cobro")


class F7AlertasDeMoraTests(FinanzasBase):
    """Una alerta por cuenta, en los hitos de 30, 60, 90 y 120 días vencida."""

    HOY = date(2026, 6, 30)

    def _cxc(self, dias_vencida, saldo="100.00", estatus=None, empresa=None):
        empresa = empresa or self.a
        factura = Factura.objects.create(
            empresa=empresa["empresa"], sucursal=empresa["sucursal"], cliente=empresa["cliente"],
            moneda=self.moneda,
        )
        cxc = CuentaPorCobrar.objects.create(
            empresa=empresa["empresa"], cliente=empresa["cliente"], factura=factura,
            total=Decimal("100.00"), saldo=Decimal(saldo),
            fecha_vencimiento=self.HOY - timedelta(days=dias_vencida),
        )
        if estatus:
            CuentaPorCobrar.objects.filter(pk=cxc.pk).update(estatus=estatus)
        return cxc

    def _generar(self, empresa=None):
        return AlertaMoraService.generar_alertas(empresa=empresa, fecha_hoy=self.HOY)

    def _nivel(self, cxc):
        alerta = AlertaMora.objects.filter(cuenta_por_cobrar=cxc).first()
        return alerta and alerta.nivel

    def test_los_hitos_son_30_60_90_y_120_dias(self):
        casos = {29: None, 30: "Leve", 59: "Leve", 60: "Moderada", 89: "Moderada",
                 90: "Grave", 119: "Grave", 120: "Critica", 400: "Critica"}
        cuentas = {dias: self._cxc(dias) for dias in casos}

        self._generar()

        for dias, esperado in casos.items():
            with self.subTest(dias=dias):
                self.assertEqual(self._nivel(cuentas[dias]), esperado)

    def test_guarda_los_dias_de_mora(self):
        cxc = self._cxc(45)

        self._generar()

        self.assertEqual(AlertaMora.objects.get(cuenta_por_cobrar=cxc).dias_mora, 45)

    def test_pagadas_canceladas_y_sin_saldo_no_alertan(self):
        self._cxc(100, estatus="Pagada")
        self._cxc(100, estatus="Cancelada")
        self._cxc(100, saldo="0.00")

        self.assertEqual(self._generar(), 0)

    def test_tambien_alerta_las_cuentas_por_pagar(self):
        proveedor, _, _, _, _, _, factura = self._crear_oc_recepcion_y_factura_proveedor(
            self.a["empresa"], self.a["sucursal"], self.a["usuario"]
        )
        cxp = CuentaPorPagar.objects.create(
            empresa=self.a["empresa"], proveedor=proveedor, factura_proveedor=factura,
            total=Decimal("100.00"), saldo=Decimal("100.00"),
            fecha_vencimiento=self.HOY - timedelta(days=95),
        )

        self._generar()

        alerta = AlertaMora.objects.get(cuenta_por_pagar=cxp)
        self.assertEqual((alerta.tipo_cuenta, alerta.nivel), ("Pagar", "Grave"))

    def test_correr_dos_veces_o_sin_empresa_no_duplica(self):
        cxc = self._cxc(40)

        self._generar()
        self._generar(self.a["empresa"])
        total = self._generar()

        self.assertEqual(total, 1)
        self.assertEqual(AlertaMora.objects.filter(cuenta_por_cobrar=cxc).count(), 1)

    def test_conserva_notificado_y_lo_reinicia_al_subir_de_nivel(self):
        cxc = self._cxc(40)
        self._generar()
        AlertaMora.objects.update(notificado=True, fecha_notificado=timezone.now())

        self._generar()  # mismo nivel
        self.assertTrue(AlertaMora.objects.get().notificado)

        CuentaPorCobrar.objects.filter(pk=cxc.pk).update(fecha_vencimiento=self.HOY - timedelta(days=65))
        self._generar()  # sube a Moderada
        alerta = AlertaMora.objects.get()
        self.assertEqual(alerta.nivel, "Moderada")
        self.assertFalse(alerta.notificado)
        self.assertIsNone(alerta.fecha_notificado)

    def test_borra_la_alerta_de_una_cuenta_que_ya_se_pago(self):
        cxc = self._cxc(40)
        self._generar()

        CuentaPorCobrar.objects.filter(pk=cxc.pk).update(saldo=Decimal("0.00"), estatus="Pagada")
        self.assertEqual(self._generar(), 0)

    def test_con_empresa_solo_toca_esa_empresa(self):
        propia, ajena = self._cxc(40), self._cxc(40, empresa=self.b)
        self._generar()

        CuentaPorCobrar.objects.filter(pk__in=[propia.pk, ajena.pk]).update(saldo=Decimal("0.00"))
        self._generar(self.a["empresa"])

        self.assertEqual(list(AlertaMora.objects.values_list("cuenta_por_cobrar_id", flat=True)), [ajena.pk])

    def test_la_base_impide_dos_alertas_para_la_misma_cuenta(self):
        cxc = self._cxc(40)
        datos = dict(empresa=self.a["empresa"], tipo_cuenta="Cobrar", cuenta_por_cobrar=cxc,
                     dias_mora=40, nivel="Leve")
        AlertaMora.objects.create(**datos)

        with self.assertRaises(IntegrityError), transaction.atomic():
            AlertaMora.objects.create(**datos)

    def test_numero_fijo_de_consultas(self):
        for dias in (40, 70):
            self._cxc(dias)
        self._generar()
        with CaptureQueriesContext(connection) as pocas:
            self._generar()
        for dias in range(31, 51):
            self._cxc(dias)
        with CaptureQueriesContext(connection) as muchas:
            self._generar()
        # Las nuevas se insertan en un solo lote: las consultas no crecen con las cuentas.
        self.assertLessEqual(len(muchas), len(pocas) + 1)

    # -- plazo de crédito del cliente ----------------------------------------

    def _facturar(self, **extra):
        return self._client(self.a["usuario"]).post(PENDIENTE_COBRO_URL, {
            "cliente": self.a["cliente"].pk, "moneda": self.moneda.pk, "folio": "F-900",
            "subtotal": "100.00", "descuento": "0.00", "impuestos": "0.00", "total": "100.00", **extra,
        }, format="json")

    def test_sin_vencimiento_usa_los_dias_de_credito_del_cliente(self):
        Cliente.objects.filter(pk=self.a["cliente"].pk).update(dias_credito=30)

        resp = self._facturar()

        self.assertEqual(resp.status_code, 201, resp.data)
        esperado = timezone.localdate() + timedelta(days=30)
        self.assertEqual(Factura.objects.get().fecha_vencimiento, esperado)
        self.assertEqual(CuentaPorCobrar.objects.get().fecha_vencimiento, esperado)

    def test_un_vencimiento_explicito_manda_sobre_el_plazo_del_cliente(self):
        Cliente.objects.filter(pk=self.a["cliente"].pk).update(dias_credito=30)

        self._facturar(fecha_vencimiento="2026-12-01")

        self.assertEqual(CuentaPorCobrar.objects.get().fecha_vencimiento, date(2026, 12, 1))

    def test_sin_dias_de_credito_ni_vencimiento_queda_sin_fecha(self):
        self._facturar()

        self.assertIsNone(CuentaPorCobrar.objects.get().fecha_vencimiento)


class AlertasMoraGenerarEmpresaTests(FinanzasBase):
    """EC-849: ``POST alertas-mora/generar/`` genera sólo para la empresa activa; la
    empresa del body o del query (``empresa`` / ``empresa_id``) ya no se lee."""

    URL = "/api/v1/finanzas/alertas-mora/generar/"

    def _cxc_vencida(self, tenant):
        factura = Factura.objects.create(
            empresa=tenant["empresa"], sucursal=tenant["sucursal"], cliente=tenant["cliente"], moneda=self.moneda,
        )
        return CuentaPorCobrar.objects.create(
            empresa=tenant["empresa"], cliente=tenant["cliente"], factura=factura,
            total=Decimal("100.00"), saldo=Decimal("100.00"),
            fecha_vencimiento=timezone.localdate() - timedelta(days=45),
        )

    def test_empresa_de_otra_en_body_o_query_genera_solo_para_la_propia(self):
        cxc_a, cxc_b = self._cxc_vencida(self.a), self._cxc_vencida(self.b)
        b = self.b["empresa"].pk
        root = Usuario.objects.create(
            username="root-ec849-mora", email="root-mora@ec849.test", is_superuser=True, empresa=self.a["empresa"],
        )
        admin = Usuario.objects.create(
            username="admin-ec849-mora", email="admin-mora@ec849.test", is_admin_empresa=True,
            empresa=self.a["empresa"],
        )
        casos = (
            ("", {"empresa": b}), ("", {"empresa_id": b}),
            (f"?empresa={b}", {}), (f"?empresa_id={b}", {}),
        )
        for user in (root, admin):
            for query, body in casos:
                AlertaMora.objects.all().delete()
                with self.subTest(user=user.username, query=query, body=body):
                    resp = self._client(user).post(f"{self.URL}{query}", body, format="json")
                    self.assertEqual(resp.status_code, 200, resp.data)
                    self.assertEqual(resp.data, {"alertas_generadas": 1})
                    self.assertTrue(AlertaMora.objects.filter(cuenta_por_cobrar=cxc_a).exists())
                    self.assertFalse(AlertaMora.objects.filter(cuenta_por_cobrar=cxc_b).exists())
                    self.assertFalse(AlertaMora.objects.filter(empresa=self.b["empresa"]).exists())

    def test_sin_empresa_sigue_siendo_403(self):
        # ``generar_alertas(None)`` recorrería todas las empresas: sin empresa no se genera nada.
        self._cxc_vencida(self.a)
        root = Usuario.objects.create(username="root-ec849-sin", email="root-sin@ec849.test", is_superuser=True)
        resp = self._client(root).post(f"{self.URL}?empresa_id={self.a['empresa'].pk}", {}, format="json")
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(AlertaMora.objects.exists())


class F5CancelarFacturaTests(MotorPolizasBase):
    """``POST /facturas/{id}/cancelar/``: factura y CxC canceladas, contrapóliza del día."""

    def setUp(self):
        super().setUp()
        from seguridad.models import Permiso, UsuarioPermiso

        self.permiso_cancelar = Permiso.objects.get_or_create(clave="E-FIN-FACTURAS", defaults={"nombre": "Facturas"})[0]
        UsuarioPermiso.objects.get_or_create(
            usuario=self.a["usuario"], permiso=self.permiso_cancelar,
            tipo=UsuarioPermiso.TIPO_GRANT, empresa=self.empresa,
        )
        self.banco_contable = self._cuenta("1020", CuentaContable.CuentaTipo.ACTIVO)
        self.cuenta_bancaria = self._crear_cuenta_bancaria(self.empresa)
        self.cuenta_bancaria.cuenta_contable = self.banco_contable
        self.cuenta_bancaria.save()

    def _emitida(self, folio="F-500"):
        resp = self._client(self.a["usuario"]).post(PENDIENTE_COBRO_URL, {
            "cliente": self.a["cliente"].pk, "moneda": self.moneda.pk, "folio": folio,
            "subtotal": "100.00", "descuento": "0.00", "impuestos": "16.00", "total": "116.00",
        }, format="json")
        self.assertEqual(resp.status_code, 201, resp.data)
        return Factura.objects.get(pk=resp.data["factura"]["id"]), resp.data["poliza"]

    def _cancelar(self, factura, user=None, **datos):
        datos.setdefault("motivo", "Prueba de cancelación")  # obligatorio desde #1356
        return self._client(user or self.a["usuario"]).post(
            f"/api/v1/finanzas/facturas/{factura.pk}/cancelar/", datos, format="json"
        )

    def test_sin_el_permiso_cancelar_responde_403_y_no_toca_la_factura(self):
        """#515: estar autenticado en la empresa no basta."""
        from seguridad.models import UsuarioPermiso

        factura, _ = self._emitida()
        UsuarioPermiso.objects.filter(usuario=self.a["usuario"]).delete()

        resp = self._cancelar(factura)

        self.assertEqual(resp.status_code, 403, resp.data)
        factura.refresh_from_db()
        self.assertEqual(factura.estatus, Factura.FacturaStatus.EMITIDA)

    def test_cancelar_una_emitida_cancela_factura_cxc_y_crea_la_contrapoliza_de_hoy(self):
        factura, _ = self._emitida()
        original = Poliza.objects.get(origen_tipo="Factura", origen_id=factura.pk)

        resp = self._cancelar(factura, motivo="Error de captura")

        self.assertEqual(resp.status_code, 200, resp.data)
        factura.refresh_from_db()
        self.assertEqual(factura.estatus, Factura.FacturaStatus.CANCELADA)
        self.assertIn("Error de captura", factura.observaciones)
        self.assertEqual(
            CuentaPorCobrar.objects.get(factura=factura).estatus, CuentaPorCobrar.EstatusCxC.CANCELADA
        )
        original.refresh_from_db()
        self.assertEqual(original.estatus, Poliza.PolizaStatus.CANCELADA)
        reversa = Poliza.objects.get(poliza_reversa_de=original)
        self.assertEqual(resp.data["contrapoliza_id"], reversa.pk)
        self.assertEqual(reversa.fecha, timezone.localdate())
        self.assertEqual(
            {d.cuenta_contable_id: (d.cargo, d.abono) for d in reversa.poliza_detalles.all()},
            {
                self.clientes.pk: (Decimal("0.00"), Decimal("116.00")),
                self.ventas.pk: (Decimal("100.00"), Decimal("0.00")),
                self.iva.pk: (Decimal("16.00"), Decimal("0.00")),
            },
        )

    def test_con_cobros_aplicados_responde_400_y_se_cancela_despues_del_cobro(self):
        """Auditoría 14 dic 2026 (F-00119): con un cobro aplicado la factura se cancelaba y lo
        cobrado quedaba como saldo a favor en Clientes sin que nadie lo decidiera. Ahora se
        cancela primero el cobro (su importe regresa a la CxC, con su contrapóliza) y luego la
        factura; Clientes queda en cero y cada reversa existe una sola vez."""
        factura, _ = self._emitida()
        cxc = CuentaPorCobrar.objects.get(factura=factura)
        cobro = self._client(self.a["usuario"]).post(COBROS_URL, {
            "cliente": self.a["cliente"].pk, "cuenta_bancaria": self.cuenta_bancaria.pk,
            "total_cobrado": "50.00", "cobro_detalles": [{"cxc": cxc.pk, "importe_aplicado": "50.00"}],
        }, format="json")
        self.assertEqual(cobro.status_code, 201, cobro.data)
        folio_cobro = Cobro.objects.get(pk=cobro.data["id"]).folio or f"cobro #{cobro.data['id']}"

        resp = self._cancelar(factura)

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn(f"cancela los cobros {folio_cobro}", resp.data["estatus"][0])
        self.assertIn("no convierte lo cobrado en saldo a favor", resp.data["estatus"][0])
        factura.refresh_from_db()
        self.assertEqual(factura.estatus, Factura.FacturaStatus.EMITIDA)
        cxc.refresh_from_db()
        self.assertEqual((cxc.estatus, cxc.saldo), (CuentaPorCobrar.EstatusCxC.PARCIAL, Decimal("66.00")))
        self.assertFalse(Poliza.objects.filter(poliza_reversa_de__isnull=False).exists())

        cancelado = self._client(self.a["usuario"]).post(
            f"{COBROS_URL}{cobro.data['id']}/cancelar/", {"motivo": "Se cancela la factura"}, format="json")
        self.assertEqual(cancelado.status_code, 200, cancelado.data)
        resp = self._cancelar(factura)

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(Cobro.objects.get(pk=cobro.data["id"]).estatus, Cobro.Estatus.CANCELADO)
        cxc.refresh_from_db()
        self.assertEqual(cxc.estatus, CuentaPorCobrar.EstatusCxC.CANCELADA)
        # Clientes: +116 de la factura, -50 del cobro, +50 de su contrapóliza, -116 de la de la
        # factura = 0. Una contrapóliza por documento.
        saldo_clientes = sum(
            d.cargo - d.abono for d in PolizaDetalle.objects.filter(cuenta_contable=self.clientes)
        )
        self.assertEqual(saldo_clientes, Decimal("0.00"))
        self.assertEqual(Poliza.objects.filter(poliza_reversa_de__isnull=False).count(), 2)

    def test_no_se_puede_cobrar_una_factura_cancelada(self):
        factura, _ = self._emitida()
        cxc = CuentaPorCobrar.objects.get(factura=factura)
        self._cancelar(factura)

        resp = self._client(self.a["usuario"]).post(COBROS_URL, {
            "cliente": self.a["cliente"].pk, "cuenta_bancaria": self.cuenta_bancaria.pk,
            "total_cobrado": "10.00", "cobro_detalles": [{"cxc": cxc.pk, "importe_aplicado": "10.00"}],
        }, format="json")

        self.assertEqual(resp.status_code, 400, resp.data)

    def test_con_nota_de_credito_emitida_responde_400(self):
        factura, _ = self._emitida()
        NotaCredito.objects.create(
            factura=factura, cliente=self.a["cliente"], estatus=NotaCredito.Estatus.EMITIDA,
            subtotal=Decimal("10.00"), total=Decimal("10.00"),
        )

        resp = self._cancelar(factura)

        self.assertEqual(resp.status_code, 400, resp.data)
        factura.refresh_from_db()
        self.assertEqual(factura.estatus, Factura.FacturaStatus.EMITIDA)

    def _factura_con_piezas(self, cantidad="3", descontado="3"):
        """Factura emitida de ``cantidad`` piezas; el pedido descontó ``descontado`` de una ubicación."""
        from auditoria.models import AuditoriaEvento
        from inventarios.models import Existencia, Ubicacion

        factura, _ = self._emitida()
        pedido = self.a["pedido"]
        factura.pedido = pedido
        factura.save(update_fields=["pedido"])
        FacturaDetalle.objects.create(
            factura=factura, pedido_detalle=self.a["detalle"], pedido_detalle_talla=self.a["talla_pedido"],
            producto=self.a["detalle"].producto, cantidad=Decimal(cantidad),
        )
        almacen = Almacen.objects.create(empresa=self.empresa, sucursal=self.sucursal, codigo="PT", nombre="PT")
        ubicacion = Ubicacion.objects.create(almacen=almacen)
        existencia = Existencia.objects.create(
            producto=self.a["detalle"].producto, producto_variante=self.a["talla_pedido"].variante,
            almacen=almacen, ubicacion=ubicacion, cantidad=Decimal("10"), stock=10,
        )
        item = {
            "producto_id": existencia.producto_id, "producto_variante_id": existencia.producto_variante_id,
            "almacen_id": almacen.pk, "ubicacion_id": ubicacion.pk, "delta": f"-{descontado}",
        }
        AuditoriaEvento.objects.create(
            empresa=self.empresa, modulo="inventarios", accion="SALIDA", tabla="existencias",
            id_registro=str(pedido.pk), despues_json={"items": [item], "pedido_id": pedido.pk},
        )
        return factura, existencia

    def test_cancelar_devuelve_las_piezas_facturadas_a_existencia(self):
        from inventarios.models import MovimientoInventario

        factura, existencia = self._factura_con_piezas()

        self.assertEqual(self._cancelar(factura).status_code, 200)

        existencia.refresh_from_db()
        self.assertEqual(existencia.cantidad, Decimal("13"))
        mov = MovimientoInventario.objects.get(pedido=self.a["pedido"], tipo_movimiento="ENTRADA")
        self.assertEqual(mov.detalles.get().cantidad, Decimal("3"))

    def test_cancelar_no_devuelve_mas_de_lo_que_el_pedido_descontó(self):
        factura, existencia = self._factura_con_piezas(cantidad="3", descontado="1")

        self._cancelar(factura)

        existencia.refresh_from_db()
        self.assertEqual(existencia.cantidad, Decimal("11"))

    def test_cancelar_ignora_eventos_ajenos_con_id_registro_coincidente(self):
        """#514: la salida manual de un almacén con el mismo pk que el pedido no cuenta."""
        from auditoria.models import AuditoriaEvento

        factura, existencia = self._factura_con_piezas()
        pedido = self.a["pedido"]
        ajeno = {
            "producto_id": existencia.producto_id, "producto_variante_id": existencia.producto_variante_id,
            "ubicacion_id": existencia.ubicacion_id, "delta": "-5",
        }
        AuditoriaEvento.objects.create(
            empresa=self.empresa, modulo="inventarios", accion="SALIDA", tabla="existencias",
            id_registro=str(pedido.pk), despues_json={"items": [ajeno], "almacen_id": existencia.almacen_id},
        )

        self.assertEqual(self._cancelar(factura).status_code, 200)

        existencia.refresh_from_db()
        self.assertEqual(existencia.cantidad, Decimal("13"))

    def test_cancelar_dos_veces_no_devuelve_dos_veces(self):
        factura, existencia = self._factura_con_piezas()

        self._cancelar(factura)
        self._cancelar(factura)

        existencia.refresh_from_db()
        self.assertEqual(existencia.cantidad, Decimal("13"))

    def test_un_borrador_se_cancela_sin_poliza(self):
        factura = Factura.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.a["cliente"], moneda=self.moneda,
        )

        resp = self._cancelar(factura)

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertIsNone(resp.data["contrapoliza_id"])
        factura.refresh_from_db()
        self.assertEqual(factura.estatus, Factura.FacturaStatus.CANCELADA)
        self.assertFalse(Poliza.objects.exists())

    def test_cancelar_dos_veces_no_duplica_la_contrapoliza(self):
        factura, _ = self._emitida()

        self.assertEqual(self._cancelar(factura).status_code, 200)
        segunda = self._cancelar(factura)

        self.assertEqual(segunda.status_code, 200, segunda.data)
        self.assertEqual(Poliza.objects.filter(poliza_reversa_de__isnull=False).count(), 1)

    def test_con_el_interruptor_apagado_cancela_sin_poliza(self):
        self._encender(contabilizacion_automatica=False)
        factura, poliza = self._emitida()
        self.assertIsNone(poliza)

        resp = self._cancelar(factura)

        self.assertEqual(resp.status_code, 200, resp.data)
        factura.refresh_from_db()
        self.assertEqual(factura.estatus, Factura.FacturaStatus.CANCELADA)
        self.assertFalse(Poliza.objects.exists())

    def test_factura_de_otra_empresa_responde_404(self):
        factura, _ = self._emitida()

        self.assertEqual(self._cancelar(factura, self.b["usuario"]).status_code, 404)

    def test_el_pedido_puede_volver_a_facturarse_tras_cancelar(self):
        factura, _ = self._emitida()
        Factura.objects.filter(pk=factura.pk).update(pedido=self.a["pedido"])
        self._cancelar(factura)

        resp = self._client(self.a["usuario"]).post(PENDIENTE_COBRO_URL, {
            "cliente": self.a["cliente"].pk, "moneda": self.moneda.pk, "folio": "F-501",
            "pedido": self.a["pedido"].pk, "subtotal": "100.00", "descuento": "0.00",
            "impuestos": "16.00", "total": "116.00",
        }, format="json")

        self.assertEqual(resp.status_code, 201, resp.data)

    def _refacturar(self):
        return self._client(self.a["usuario"]).post(
            "/api/v1/finanzas/facturas/desde-pedido/", {"pedido": self.a["pedido"].pk}, format="json"
        )

    def test_refacturar_tras_cancelar_vuelve_a_descontar_las_piezas(self):
        """#513: cancelar y reemitir no deja stock fantasma."""
        from inventarios.models import MovimientoInventario

        factura, existencia = self._factura_con_piezas()
        self._cancelar(factura)
        existencia.refresh_from_db()
        self.assertEqual(existencia.cantidad, Decimal("13"))

        resp = self._refacturar()

        self.assertEqual(resp.status_code, 201, resp.data)
        existencia.refresh_from_db()
        self.assertEqual(existencia.cantidad, Decimal("10"))
        mov = MovimientoInventario.objects.get(pedido=self.a["pedido"], tipo_movimiento="SALIDA")
        self.assertEqual(mov.detalles.get().cantidad, Decimal("3"))

    def test_cancelar_el_borrador_refacturado_lo_regresa_y_se_puede_repetir_el_ciclo(self):
        factura, existencia = self._factura_con_piezas()
        self._cancelar(factura)
        nueva = Factura.objects.get(pk=self._refacturar().data["id"])

        self._cancelar(nueva)
        existencia.refresh_from_db()
        self.assertEqual(existencia.cantidad, Decimal("13"))

        self.assertEqual(self._refacturar().status_code, 201)
        existencia.refresh_from_db()
        self.assertEqual(existencia.cantidad, Decimal("10"))

    def test_la_primera_factura_no_descuenta_porque_la_cotizacion_ya_lo_hizo(self):
        from inventarios.models import MovimientoInventario

        factura, existencia = self._factura_con_piezas()
        Factura.objects.filter(pk=factura.pk).update(activo=False)

        resp = self._refacturar()

        self.assertEqual(resp.status_code, 201, resp.data)
        existencia.refresh_from_db()
        self.assertEqual(existencia.cantidad, Decimal("10"))
        self.assertFalse(MovimientoInventario.objects.filter(tipo_movimiento="SALIDA").exists())

    def test_cancelar_un_borrador_que_no_redescontó_no_toca_la_existencia(self):
        factura, existencia = self._factura_con_piezas()
        Factura.objects.filter(pk=factura.pk).update(estatus=Factura.FacturaStatus.BORRADOR)

        self.assertEqual(self._cancelar(factura).status_code, 200)

        existencia.refresh_from_db()
        self.assertEqual(existencia.cantidad, Decimal("10"))

    def test_refacturar_sin_existencia_suficiente_responde_400_y_no_crea_la_factura(self):
        factura, existencia = self._factura_con_piezas()
        self._cancelar(factura)
        existencia.refresh_from_db()
        existencia.cantidad = Decimal("1")
        existencia.save(update_fields=["cantidad"])
        antes = Factura.objects.count()

        resp = self._refacturar()

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(Factura.objects.count(), antes)
        existencia.refresh_from_db()
        self.assertEqual(existencia.cantidad, Decimal("1"))


REPORTES_URL = "/api/v1/finanzas/reportes-contables/"


class F9ReportesContablesTests(MotorPolizasBase):
    """Libro diario, auxiliar, balanza y rastro, sobre pólizas generadas por el motor."""

    def setUp(self):
        super().setUp()
        self.banco = self._cuenta("1020", CuentaContable.CuentaTipo.ACTIVO)
        self.cuenta_bancaria = self._crear_cuenta_bancaria(self.empresa)
        self.cuenta_bancaria.cuenta_contable = self.banco
        self.cuenta_bancaria.save()

    def _factura_en(self, fecha, folio, neto="100.00", iva="16.00"):
        total = str(Decimal(neto) + Decimal(iva))
        factura = Factura.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.a["cliente"], moneda=self.moneda,
            folio=folio, subtotal=Decimal(neto), impuestos=Decimal(iva), total=Decimal(total),
            fecha_emision=fecha,
        )
        return FacturaPolizaService.generar(factura, self.a["usuario"]), factura

    def _get(self, ruta, user=None, **params):
        return self._client(user or self.a["usuario"]).get(f"{REPORTES_URL}{ruta}/", params)

    PERIODO = {"fecha_inicio": "2026-03-01", "fecha_fin": "2026-03-31"}

    # -- libro diario --------------------------------------------------------

    def test_libro_diario_lista_los_renglones_del_periodo_con_totales(self):
        self._factura_en(date(2026, 3, 5), "F-1")
        self._factura_en(date(2026, 4, 5), "F-2")  # fuera del periodo

        resp = self._get("libro-diario", **self.PERIODO)

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(len(resp.data["renglones"]), 3)
        self.assertEqual((resp.data["total_cargos"], resp.data["total_abonos"]), ("116.00", "116.00"))
        primero = resp.data["renglones"][0]
        self.assertEqual((primero["cuenta_codigo"], primero["cargo"], primero["origen_tipo"]), ("1120", "116.00", "Factura"))

    def test_libro_diario_incluye_la_cancelada_y_su_contrapoliza_pero_no_borradores(self):
        poliza, _ = self._factura_en(date(2026, 3, 5), "F-1")
        PolizaService.cancelar(poliza, self.a["usuario"])
        Poliza.objects.create(empresa=self.empresa, sucursal=self.sucursal, fecha=date(2026, 3, 6))

        resp = self._get("libro-diario", fecha_inicio="2026-03-01", fecha_fin=str(timezone.localdate()))

        self.assertEqual(len(resp.data["renglones"]), 6)  # 3 de la original + 3 de la contrapóliza
        self.assertEqual({r["estatus"] for r in resp.data["renglones"]}, {"Cancelada", "Contabilizada"})
        self.assertEqual(resp.data["total_cargos"], resp.data["total_abonos"])

    def test_libro_diario_filtra_por_tipo_y_pagina(self):
        self._factura_en(date(2026, 3, 5), "F-1")

        solo_egreso = self._get("libro-diario", tipo="Egreso", **self.PERIODO)
        pagina = self._get("libro-diario", limit=2, offset=1, **self.PERIODO)

        self.assertEqual(solo_egreso.data["renglones"], [])
        self.assertEqual(len(pagina.data["renglones"]), 2)
        self.assertEqual(pagina.data["total_cargos"], "116.00")  # el total es del periodo, no de la página

    # -- auxiliar ------------------------------------------------------------

    def test_auxiliar_da_saldo_inicial_movimientos_y_saldo_corrido(self):
        self._factura_en(date(2026, 2, 10), "F-0", neto="200.00", iva="32.00")   # saldo inicial 232
        self._factura_en(date(2026, 3, 5), "F-1")
        self._factura_en(date(2026, 3, 20), "F-2", neto="50.00", iva="8.00")

        resp = self._get("auxiliar", cuenta=self.clientes.pk, **self.PERIODO)

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.data["cuenta"]["naturaleza"], "Deudora")
        self.assertEqual(resp.data["saldo_inicial"], "232.00")
        self.assertEqual([m["saldo"] for m in resp.data["movimientos"]], ["348.00", "406.00"])
        self.assertEqual((resp.data["total_cargos"], resp.data["saldo_final"]), ("174.00", "406.00"))

    def test_auxiliar_de_cuenta_acreedora_invierte_el_signo(self):
        self._factura_en(date(2026, 3, 5), "F-1")

        resp = self._get("auxiliar", cuenta=self.ventas.pk, **self.PERIODO)

        self.assertEqual(resp.data["cuenta"]["naturaleza"], "Acreedora")
        self.assertEqual((resp.data["saldo_inicial"], resp.data["saldo_final"]), ("0.00", "100.00"))
        self.assertEqual(resp.data["movimientos"][0]["saldo"], "100.00")

    def test_auxiliar_exige_cuenta_de_la_empresa(self):
        ajena = CuentaContable.objects.create(
            empresa=self.b["empresa"], codigo="9999", nombre="Ajena", tipo=CuentaContable.CuentaTipo.ACTIVO
        )

        self.assertEqual(self._get("auxiliar", **self.PERIODO).status_code, 400)
        self.assertEqual(self._get("auxiliar", cuenta=ajena.pk, **self.PERIODO).status_code, 400)

    # -- balanza -------------------------------------------------------------

    def test_balanza_por_cuenta_y_cuadra(self):
        self._factura_en(date(2026, 2, 10), "F-0", neto="200.00", iva="32.00")
        self._factura_en(date(2026, 3, 5), "F-1")

        resp = self._get("balanza", **self.PERIODO)

        self.assertEqual(resp.status_code, 200, resp.data)
        por_codigo = {c["codigo"]: c for c in resp.data["cuentas"]}
        self.assertEqual(list(por_codigo), ["1120", "2170", "4100"])
        clientes = por_codigo["1120"]
        self.assertEqual((clientes["saldo_inicial"], clientes["cargos"], clientes["abonos"], clientes["saldo_final"]),
                         ("232.00", "116.00", "0.00", "348.00"))
        ventas = por_codigo["4100"]
        self.assertEqual((ventas["naturaleza"], ventas["saldo_inicial"], ventas["saldo_final"]),
                         ("Acreedora", "200.00", "300.00"))
        self.assertEqual((resp.data["total_cargos"], resp.data["total_abonos"]), ("116.00", "116.00"))
        self.assertTrue(resp.data["cuadre_correcto"])

    def test_la_cancelacion_deja_el_saldo_en_cero(self):
        poliza, _ = self._factura_en(date(2026, 3, 5), "F-1")
        PolizaService.cancelar(poliza, self.a["usuario"])

        resp = self._get("balanza", fecha_inicio="2026-03-01", fecha_fin=str(timezone.localdate()))

        self.assertEqual({c["saldo_final"] for c in resp.data["cuentas"]}, {"0.00"})

    # -- validación, aislamiento y rastro -----------------------------------

    def test_fechas_requeridas_y_validas(self):
        self.assertEqual(self._get("balanza").status_code, 400)
        self.assertEqual(self._get("balanza", fecha_inicio="ayer", fecha_fin="2026-03-31").status_code, 400)
        self.assertEqual(self._get("balanza", fecha_inicio="2026-04-01", fecha_fin="2026-03-31").status_code, 400)

    def test_cada_empresa_ve_solo_lo_suyo_y_el_superusuario_la_suya(self):
        self._factura_en(date(2026, 3, 5), "F-1")

        ajena = self._get("libro-diario", user=self.b["usuario"], **self.PERIODO)
        root = Usuario.objects.create(username="root-f9", email="root@f9.test", is_superuser=True)
        sin_empresa = self._get("libro-diario", user=root, empresa=self.empresa.pk, **self.PERIODO)
        root.empresa = self.empresa
        root.save()
        con_empresa = self._get("libro-diario", user=root, **self.PERIODO)

        self.assertEqual(ajena.data["renglones"], [])
        # EC-798: ``?empresa=`` no le abre otra empresa al superusuario.
        self.assertNotEqual(sin_empresa.status_code, 200)
        self.assertEqual(len(con_empresa.data["renglones"]), 3)

    def test_empresa_de_otra_en_el_query_se_ignora(self):
        # EC-849: ``?empresa=`` / ``?empresa_id=`` ya no se leen; el superusuario y el
        # admin de A, aun pidiendo B, reciben sólo lo de A.
        self._factura_en(date(2026, 3, 5), "F-1")
        b = self.b["empresa"]
        cuenta_b = CuentaContable.objects.create(
            empresa=b, codigo="9999", nombre="Cuenta de B", tipo=CuentaContable.CuentaTipo.ACTIVO,
        )
        poliza_b = Poliza.objects.create(
            empresa=b, sucursal=self.b["sucursal"], fecha=date(2026, 3, 10),
            estatus=Poliza.PolizaStatus.CONTABILIZADA,
        )
        PolizaDetalle.objects.create(
            poliza=poliza_b, cuenta_contable=cuenta_b, cargo=Decimal("999.00"), abono=Decimal("0.00"), orden=1,
        )
        # B sí ve su póliza: el dato existe y no es que el reporte esté vacío.
        self.assertEqual(
            self._get("libro-diario", user=self.b["usuario"], **self.PERIODO).data["total_cargos"], "999.00",
        )
        root = Usuario.objects.create(
            username="root-ec849", email="root@ec849.test", is_superuser=True, empresa=self.empresa,
        )
        admin = Usuario.objects.create(
            username="admin-ec849", email="admin@ec849.test", is_admin_empresa=True, empresa=self.empresa,
        )
        for user in (root, admin):
            propio = {
                ruta: self._get(ruta, user=user, **self.PERIODO).data for ruta in ("libro-diario", "balanza")
            }
            self.assertEqual(len(propio["libro-diario"]["renglones"]), 3)
            self.assertEqual(propio["libro-diario"]["total_cargos"], "116.00")
            self.assertNotIn("9999", {c["codigo"] for c in propio["balanza"]["cuentas"]})
            for param in ({"empresa": b.pk}, {"empresa_id": b.pk}):
                for ruta in ("libro-diario", "balanza"):
                    with self.subTest(user=user.username, ruta=ruta, param=param):
                        resp = self._get(ruta, user=user, **param, **self.PERIODO)
                        self.assertEqual(resp.status_code, 200)
                        self.assertEqual(resp.data, propio[ruta])

    def test_rastro_de_un_documento_trae_su_poliza_y_la_contrapoliza(self):
        poliza, factura = self._factura_en(date(2026, 3, 5), "F-1")
        PolizaService.cancelar(poliza, self.a["usuario"])
        self._factura_en(date(2026, 3, 6), "F-2")

        resp = self._client(self.a["usuario"]).get(POLIZAS_URL, {"origen_tipo": "Factura", "origen_id": factura.pk})

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(len(resp.data), 2)
        self.assertEqual({p["estatus"] for p in resp.data}, {"Cancelada", "Contabilizada"})
        self.assertEqual({p["poliza_reversa_de"] for p in resp.data}, {None, poliza.pk})

    def test_las_consultas_no_crecen_con_las_polizas(self):
        self._factura_en(date(2026, 3, 5), "F-1")
        cliente = self._client(self.a["usuario"])
        cuenta = self.clientes.pk

        def consultas():
            with CaptureQueriesContext(connection) as c:
                cliente.get(f"{REPORTES_URL}libro-diario/", self.PERIODO)
                cliente.get(f"{REPORTES_URL}balanza/", self.PERIODO)
                cliente.get(f"{REPORTES_URL}auxiliar/", {"cuenta": cuenta, **self.PERIODO})
            return len(c)

        consultas()
        pocas = consultas()
        for i in range(15):
            self._factura_en(date(2026, 3, 6), f"F-{i + 10}")

        self.assertEqual(pocas, consultas())



class LecturasFinanzasPermisoTests(FinanzasBase):
    """#636: las lecturas de finanzas exigen R-CONTABILIDAD; no cambia nada más."""

    RUTAS = ("cobros", "facturas", "cuentas-por-cobrar", "polizas", "bancos", "alertas-mora", "dashboard", "reportes-contables/balanza")

    def test_sin_r_contabilidad_las_lecturas_responden_403(self):
        from seguridad.models import UsuarioPermiso

        UsuarioPermiso.objects.filter(usuario=self.a["usuario"], permiso__clave="R-CONTABILIDAD").delete()
        for ruta in self.RUTAS:
            with self.subTest(ruta):
                self.assertEqual(self._client(self.a["usuario"]).get(f"/api/v1/finanzas/{ruta}/").status_code, 403)

    def test_con_r_contabilidad_las_lecturas_siguen_igual(self):
        resp = self._client(self.a["usuario"]).get("/api/v1/finanzas/cobros/")
        self.assertEqual(resp.status_code, 200)


class CuentaBancariaSinCredencialesTests(FinanzasBase):
    """EC-710: la API de cuentas bancarias no devuelve ni acepta los tokens de Open
    Banking, y no deja escribir el saldo ni los datos de sincronización."""

    URL = "/api/v1/finanzas/cuentas-bancarias/"
    TOKENS = ("token", "refresh_token")
    # Lo que el front lee de la cuenta (``CuentaBancaria`` en erp-nextjs-v1).
    CAMPOS_DEL_FRONT = {
        "id", "empresa", "banco", "moneda", "banco_nombre", "moneda_codigo", "alias", "titular",
        "sucursal_bancaria", "numero_cuenta", "clabe", "numero_cliente", "convenio", "fecha_apertura",
        "saldo_actual", "observaciones", "activo", "created_at", "updated_at",
    }
    # Viajan en la respuesta pero el front no los declara: ``cuenta_contable`` lo
    # usa el backend (plan contable) y los de Open Banking son de solo lectura.
    CAMPOS_SOLO_BACKEND = {"cuenta_contable", "api_provider", "ultima_sincronizacion"}
    # Igualdad exacta, no subconjunto: el serializer usa ``exclude``, así que un
    # campo nuevo del modelo (p. ej. otro secreto de Open Banking, #850) saldría
    # solo en la API. Esta prueba falla para obligar a decidir si se expone.
    CONTRATO = CAMPOS_DEL_FRONT | CAMPOS_SOLO_BACKEND
    # Campos que el cliente no debe poder escribir, con valores que se notarían.
    PROHIBIDOS = {
        "token": "tok-del-cliente",
        "refresh_token": "ref-del-cliente",
        "saldo_actual": "999999.99",
        "api_provider": "proveedor-del-cliente",
        "ultima_sincronizacion": "2026-01-01T00:00:00Z",
    }

    def setUp(self):
        self.cuenta = self._crear_cuenta_bancaria(self.a["empresa"])
        CuentaBancaria.objects.filter(pk=self.cuenta.pk).update(
            token="tok-guardado", refresh_token="ref-guardado", api_provider="prov-guardado",
            saldo_actual=Decimal("100.00"),
        )

    def _detalle(self, cuenta=None):
        return f"{self.URL}{(cuenta or self.cuenta).pk}/"

    def _sin_tokens(self, datos):
        for campo in self.TOKENS:
            self.assertNotIn(campo, datos)

    def test_listado_y_detalle_no_traen_los_tokens_y_conservan_el_contrato(self):
        client = self._client(self.a["usuario"])
        listado = client.get(self.URL)
        self.assertEqual(listado.status_code, 200)
        fila = next(c for c in listado.data if c["id"] == self.cuenta.pk)
        detalle = client.get(self._detalle())
        self.assertEqual(detalle.status_code, 200)
        for datos in (fila, detalle.data):
            self._sin_tokens(datos)
            self.assertEqual(set(datos), self.CONTRATO)
        self.assertEqual(detalle.data["saldo_actual"], "100.00")

    def test_el_superusuario_crea_en_su_empresa_sin_escribir_campos_de_solo_lectura(self):
        # EC-798: ``empresa`` ya no es escribible ni para el superusuario; usa la activa.
        root = Usuario.objects.create(
            username="root-ec710", email="root@ec710.test", is_superuser=True, empresa=self.b["empresa"],
        )
        banco = Banco.objects.create(empresa=self.b["empresa"], nombre="Banco B")
        payload = {
            "empresa": self.b["empresa"].pk, "banco": banco.pk, "moneda": self.moneda.pk,
            "alias": "De root", **self.PROHIBIDOS,
        }
        resp = self._client(root).post(self.URL, payload, format="json")
        self.assertEqual(resp.status_code, 201, resp.data)
        self._sin_tokens(resp.data)
        self.assertEqual(resp.data["empresa"], self.b["empresa"].pk)

        cuenta = CuentaBancaria.objects.get(pk=resp.data["id"])
        self.assertEqual(cuenta.empresa_id, self.b["empresa"].pk)
        self.assertEqual(cuenta.saldo_actual, Decimal("0.00"))
        self.assertIsNone(cuenta.token)
        self.assertIsNone(cuenta.refresh_token)
        self.assertIsNone(cuenta.api_provider)
        self.assertIsNone(cuenta.ultima_sincronizacion)

    def test_alta_ignora_los_campos_de_solo_lectura_y_no_devuelve_tokens(self):
        banco = Banco.objects.create(empresa=self.a["empresa"], nombre="Banco Alta")
        # Payload del formulario del front (``CuentaBancariaCreate``) más los prohibidos.
        payload = {
            "banco": banco.pk, "moneda": self.moneda.pk, "alias": "Nueva", "titular": None,
            "sucursal_bancaria": None, "numero_cuenta": "0123456789", "clabe": None,
            "numero_cliente": None, "convenio": None, "fecha_apertura": None, "observaciones": None,
            **self.PROHIBIDOS,
        }
        resp = self._client(self.a["usuario"]).post(self.URL, payload, format="json")
        self.assertEqual(resp.status_code, 201, resp.data)
        self._sin_tokens(resp.data)
        self.assertEqual(resp.data["saldo_actual"], "0.00")

        cuenta = CuentaBancaria.objects.get(pk=resp.data["id"])
        self.assertEqual(cuenta.empresa_id, self.a["empresa"].pk)
        self.assertEqual(cuenta.alias, "Nueva")
        self.assertEqual(cuenta.saldo_actual, Decimal("0.00"))
        self.assertIsNone(cuenta.token)
        self.assertIsNone(cuenta.refresh_token)
        self.assertIsNone(cuenta.api_provider)
        self.assertIsNone(cuenta.ultima_sincronizacion)

    def test_edicion_ignora_los_campos_de_solo_lectura_y_no_devuelve_tokens(self):
        client = self._client(self.a["usuario"])
        for metodo in ("patch", "put"):
            with self.subTest(metodo=metodo):
                payload = {"alias": f"Editada {metodo}", **self.PROHIBIDOS}
                if metodo == "put":
                    payload.update(banco=self.cuenta.banco_id, moneda=self.moneda.pk)
                resp = getattr(client, metodo)(self._detalle(), payload, format="json")
                self.assertEqual(resp.status_code, 200, resp.data)
                self._sin_tokens(resp.data)

                cuenta = CuentaBancaria.objects.get(pk=self.cuenta.pk)
                self.assertEqual(cuenta.alias, f"Editada {metodo}")
                self.assertEqual(cuenta.token, "tok-guardado")
                self.assertEqual(cuenta.refresh_token, "ref-guardado")
                self.assertEqual(cuenta.api_provider, "prov-guardado")
                self.assertEqual(cuenta.saldo_actual, Decimal("100.00"))
                self.assertIsNone(cuenta.ultima_sincronizacion)

    def test_activar_y_desactivar_sigue_funcionando(self):
        client = self._client(self.a["usuario"])
        for activo in (False, True):
            with self.subTest(activo=activo):
                resp = client.patch(self._detalle(), {"activo": activo}, format="json")
                self.assertEqual(resp.status_code, 200, resp.data)
                self._sin_tokens(resp.data)
                self.assertIs(CuentaBancaria.objects.get(pk=self.cuenta.pk).activo, activo)

    def test_otra_empresa_no_ve_ni_edita_la_cuenta(self):
        client = self._client(self.b["usuario"])
        self.assertNotIn(self.cuenta.pk, [c["id"] for c in client.get(self.URL).data])
        self.assertEqual(client.get(self._detalle()).status_code, 404)
        resp = client.patch(self._detalle(), {"alias": "Ajena"}, format="json")
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(CuentaBancaria.objects.get(pk=self.cuenta.pk).alias, "Cuenta operativa")


class EmitirFacturaTests(MotorPolizasBase):
    """``POST /facturas/{id}/emitir/``: Borrador -> Emitida con CxC y póliza, por acción del usuario."""

    def setUp(self):
        super().setUp()
        from seguridad.models import Permiso, UsuarioPermiso

        permiso = Permiso.objects.get_or_create(clave="E-FIN-FACTURAS", defaults={"nombre": "Facturas"})[0]
        UsuarioPermiso.objects.get_or_create(
            usuario=self.a["usuario"], permiso=permiso,
            tipo=UsuarioPermiso.TIPO_GRANT, empresa=self.empresa,
        )

    def _borrador(self):
        resp = self._client(self.a["usuario"]).post(ONBOARDING_URL, {
            "pedido": self.a["pedido"].pk,
            "factura_detalles": [{"pedido_detalle_talla": self.a["talla_pedido"].pk, "cantidad": 1}],
        }, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        return Factura.objects.get(pk=resp.data["id"])

    def _emitir(self, factura, user=None):
        return self._client(user or self.a["usuario"]).post(f"{FACTURAS_URL}{factura.pk}/emitir/", {}, format="json")

    def test_crear_la_factura_no_la_emite_ni_crea_cxc(self):
        factura = self._borrador()

        self.assertEqual(factura.estatus, Factura.FacturaStatus.BORRADOR)
        self.assertFalse(CuentaPorCobrar.objects.filter(factura=factura).exists())

    def test_emitir_pasa_a_emitida_y_crea_cxc_pendiente_y_poliza(self):
        factura = self._borrador()
        Cliente.objects.filter(pk=self.a["cliente"].pk).update(dias_credito=30)

        resp = self._emitir(factura)

        self.assertEqual(resp.status_code, 200, resp.data)
        factura.refresh_from_db()
        self.assertEqual(factura.estatus, Factura.FacturaStatus.EMITIDA)
        self.assertEqual(factura.fecha_emision, timezone.localdate())
        cxc = CuentaPorCobrar.objects.get(factura=factura)
        self.assertEqual(cxc.estatus, CuentaPorCobrar.EstatusCxC.PENDIENTE)
        self.assertEqual(cxc.saldo, factura.total)
        self.assertEqual(cxc.total, factura.total)
        self.assertEqual(cxc.fecha_vencimiento, timezone.localdate() + timedelta(days=30))
        self.assertEqual(resp.data["cuenta_por_cobrar"]["id"], cxc.pk)
        self.assertTrue(Poliza.objects.filter(origen_tipo="Factura", origen_id=factura.pk).exists())

    def test_emitir_dos_veces_responde_400_y_no_duplica_la_cxc(self):
        factura = self._borrador()
        self.assertEqual(self._emitir(factura).status_code, 200)

        resp = self._emitir(factura)

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(CuentaPorCobrar.objects.filter(factura=factura).count(), 1)

    def test_una_cancelada_no_se_emite(self):
        factura = self._borrador()
        Factura.objects.filter(pk=factura.pk).update(estatus=Factura.FacturaStatus.CANCELADA)

        self.assertEqual(self._emitir(factura).status_code, 400)
        self.assertFalse(CuentaPorCobrar.objects.filter(factura=factura).exists())

    def test_sin_permiso_responde_403_y_no_toca_la_factura(self):
        from seguridad.models import UsuarioPermiso

        factura = self._borrador()
        UsuarioPermiso.objects.filter(usuario=self.a["usuario"]).delete()

        self.assertEqual(self._emitir(factura).status_code, 403)
        factura.refresh_from_db()
        self.assertEqual(factura.estatus, Factura.FacturaStatus.BORRADOR)

    def test_factura_de_otra_empresa_responde_404(self):
        factura = self._borrador()

        self.assertEqual(self._emitir(factura, user=self.b["usuario"]).status_code, 404)

    def test_la_emitida_se_puede_cobrar(self):
        factura = self._borrador()
        self._emitir(factura)
        cxc = CuentaPorCobrar.objects.get(factura=factura)
        cuenta = self._crear_cuenta_bancaria(self.empresa)
        cuenta.cuenta_contable = self._cuenta("1020", CuentaContable.CuentaTipo.ACTIVO)
        cuenta.save()

        resp = self._client(self.a["usuario"]).post(COBROS_URL, {
            "cliente": self.a["cliente"].pk, "cuenta_bancaria": cuenta.pk,
            "total_cobrado": str(cxc.saldo),
            "cobro_detalles": [{"cxc": cxc.pk, "importe_aplicado": str(cxc.saldo)}],
        }, format="json")

        self.assertEqual(resp.status_code, 201, resp.data)
        cxc.refresh_from_db()
        self.assertEqual(cxc.estatus, CuentaPorCobrar.EstatusCxC.PAGADA)


RESPUESTA_TIMBRADO = {
    "Id": "J6MjEYRjnLnV6aMCK8dV-w2",
    "Complement": {"TaxStamp": {"Uuid": "fe3c73d5-7881-49e0-80a3-e6c7e2eece40", "Date": "2026-10-19T12:00:00"}},
}
# El CFDI de egreso de una nota: otro UUID. Con el de la factura, el ERP lo toma por el CFDI de la
# factura que Facturama devolvió de nuevo (auditoría 14 dic 2026) y no lo guarda en la nota.
RESPUESTA_TIMBRADO_NC = {
    "Id": "Nc7kPq2Rr4Ss6Tt8Uu0Vw-e1",
    "Complement": {"TaxStamp": {"Uuid": "0a1b2c3d-0000-4000-8000-00000000e001", "Date": "2026-10-19T12:30:00"}},
}


@override_settings(FACTURAMA_EMPRESA_CODIGO="acme")
class TimbrarFacturaTests(EmitirFacturaTests):
    """``POST /facturas/{id}/timbrar/`` con Facturama mockeado."""

    def setUp(self):
        super().setUp()
        Sucursal.objects.filter(pk=self.sucursal.pk).update(cp="64000")
        Cliente.objects.filter(pk=self.a["cliente"].pk).update(
            rfc="URE180429TM6", razon_social="UNIVERSIDAD ROBOTICA ESPAÑOLA",
            sat_regimen_fiscal=self.sat_regimen_fiscal, codigo_postal="86991",
        )
        Producto.objects.filter(pk=self.a["producto"].pk).update(
            sat_prodserv=SatClaveProdServ.objects.create(codigo="53102700", descripcion="Uniformes"),
            sat_unidad=SatClaveUnidad.objects.create(codigo="H87", descripcion="Pieza"),
        )
        patcher = patch("finanzas.services.factura_timbrado_service.FacturamaService")
        self.facturama = patcher.start().return_value
        self.addCleanup(patcher.stop)
        self.facturama.create_cfdi_emision.return_value = RESPUESTA_TIMBRADO

    def _timbrar(self, factura):
        return self._client(self.a["usuario"]).post(f"{FACTURAS_URL}{factura.pk}/timbrar/", {}, format="json")

    def test_timbra_guarda_uuid_y_no_toca_el_estatus(self):
        factura = self._borrador()

        resp = self._timbrar(factura)

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.data["cfdi_uuid"], "fe3c73d5-7881-49e0-80a3-e6c7e2eece40")
        factura.refresh_from_db()
        self.assertEqual(factura.estatus, Factura.FacturaStatus.BORRADOR)
        payload = self.facturama.create_cfdi_emision.call_args.args[0]
        self.assertEqual(payload["Receiver"]["Rfc"], "URE180429TM6")
        self.assertEqual(payload["Items"][0]["Taxes"][0]["Rate"], 0.16)
        # Ya timbrada: no se vuelve a mandar.
        self.assertEqual(self._timbrar(factura).status_code, 400)
        self.assertEqual(self.facturama.create_cfdi_emision.call_count, 1)

    def test_faltan_datos_400_sin_llamar_a_facturama(self):
        Cliente.objects.filter(pk=self.a["cliente"].pk).update(rfc="")
        factura = self._borrador()

        resp = self._timbrar(factura)

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("RFC", str(resp.data["cfdi"]))
        self.facturama.create_cfdi_emision.assert_not_called()

    def test_reserva_pendiente_ya_esta_en_db_al_llamar_a_facturama(self):
        """#601: si la plataforma mata el proceso en la llamada, el reintento queda bloqueado."""
        factura = self._borrador()
        vistos = []

        def espiar(payload):
            vistos.append(Factura.objects.get(pk=factura.pk).cfdi_pendiente)
            raise KeyboardInterrupt  # simula el proceso muerto: nada se guarda después

        self.facturama.create_cfdi_emision.side_effect = espiar
        with self.assertRaises(KeyboardInterrupt):
            self._timbrar(factura)
        self.assertEqual(vistos, [True])
        self.facturama.create_cfdi_emision.side_effect = None
        resp = self._timbrar(factura)
        self.assertEqual(resp.status_code, 400)
        self.assertIn("conciliar-cfdi/", str(resp.data["cfdi"]))  # c61b6e06: apunta a la acción

    def test_rechazo_de_facturama_responde_400_con_su_mensaje(self):
        factura = self._borrador()
        self.facturama.create_cfdi_emision.side_effect = FacturamaAPIException(
            "error", status_code=400, details={"Message": "No válida", "ModelState": {"Receiver.Rfc": ["RFC no registrado"]}},
        )

        resp = self._timbrar(factura)

        self.assertEqual(resp.status_code, 400)
        self.assertIn("RFC no registrado", str(resp.data["cfdi"]))
        factura.refresh_from_db()
        self.assertIsNone(factura.cfdi_uuid)

    def _timbrada(self):
        factura = self._borrador()
        self.assertEqual(self._timbrar(factura).status_code, 200)
        return factura

    def _cancelar(self, factura, motivo_sat="02", **datos):
        """``motivo_sat=None`` no lo manda en el body. ``motivo`` es obligatorio desde #1356."""
        if motivo_sat is not None:
            datos["motivo_sat"] = motivo_sat
        datos.setdefault("motivo", "Prueba de cancelación")
        return self._client(self.a["usuario"]).post(f"{FACTURAS_URL}{factura.pk}/cancelar/", datos, format="json")

    def test_cancelar_una_timbrada_cancela_el_cfdi_y_la_factura(self):
        factura = self._timbrada()
        self.facturama.cancel_cfdi.return_value = {"Status": "canceled"}

        self.assertEqual(self._cancelar(factura).status_code, 200)

        self.facturama.cancel_cfdi.assert_called_once_with("J6MjEYRjnLnV6aMCK8dV-w2", "02")
        factura.refresh_from_db()
        self.assertEqual(factura.estatus, Factura.FacturaStatus.CANCELADA)

    def test_si_el_sat_no_cancela_la_factura_no_se_toca(self):
        factura = self._timbrada()
        self.facturama.cancel_cfdi.return_value = {"Status": "requested"}

        resp = self._cancelar(factura)

        self.assertEqual(resp.status_code, 400)
        self.assertIn("receptor", str(resp.data["cancelacion_pendiente"]))
        factura.refresh_from_db()
        self.assertEqual(factura.estatus, Factura.FacturaStatus.BORRADOR)

    def test_si_falla_el_erp_tras_cancelar_en_el_sat_el_reintento_no_vuelve_a_llamar(self):
        factura = self._timbrada()
        self._emitir(factura)
        self.facturama.cancel_cfdi.return_value = {"Status": "canceled"}
        with patch(
            "finanzas.services.factura_cancelacion_service.FacturaPolizaService.cancelar",
            side_effect=RuntimeError("contrapóliza rota"),
        ):
            with self.assertRaises(RuntimeError):
                self._cancelar(factura)
        factura.refresh_from_db()
        self.assertEqual(factura.estatus, Factura.FacturaStatus.EMITIDA)
        self.assertTrue(factura.cfdi_cancelado)
        rastro, eventos = self._rastro(factura)  # EC-972: sin cancelación en el ERP, sin rastro
        self.assertEqual(rastro, ("", None, None))
        self.assertFalse(eventos.exists())

        self.assertEqual(self._cancelar(factura).status_code, 200)

        self.assertEqual(self.facturama.cancel_cfdi.call_count, 1)
        factura.refresh_from_db()
        self.assertEqual(factura.estatus, Factura.FacturaStatus.CANCELADA)
        rastro, eventos = self._rastro(factura)
        self.assertEqual(rastro[0], "Prueba de cancelación")
        self.assertEqual(eventos.count(), 1)

    def test_si_el_receptor_rechaza_la_cancelacion_se_libera_la_solicitud(self):
        factura = self._timbrada()
        for respuesta, solicitada in (({"Status": "pending"}, True), ({"Status": "active"}, False)):
            self.facturama.cancel_cfdi.return_value = respuesta
            self.assertEqual(self._cancelar(factura).status_code, 400)
            factura.refresh_from_db()
            self.assertEqual(factura.cfdi_cancelacion_solicitada, solicitada)

    def test_cancelar_una_timbrada_exige_un_motivo_sat_valido(self):  # EC-806
        factura = self._timbrada()
        self.facturama.cancel_cfdi.return_value = {"Status": "canceled"}
        for motivo in (None, "", "01", "04", "99"):
            with self.subTest(motivo=motivo):
                resp = self._cancelar(factura, motivo_sat=motivo)
                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertIn("motivo_sat", resp.data)
        self.facturama.cancel_cfdi.assert_not_called()
        factura.refresh_from_db()
        self.assertEqual((factura.estatus, factura.cfdi_cancelado), (Factura.FacturaStatus.BORRADOR, False))

    def test_cancelar_manda_el_motivo_elegido_y_lo_expone(self):  # EC-806
        factura = self._timbrada()
        self.facturama.cancel_cfdi.return_value = {"Status": "canceled"}

        resp = self._cancelar(factura, motivo_sat="03", motivo="no se entregó")

        self.assertEqual(resp.status_code, 200, resp.data)
        self.facturama.cancel_cfdi.assert_called_once_with("J6MjEYRjnLnV6aMCK8dV-w2", "03")
        self.assertEqual(resp.data["cfdi_cancelacion_motivo"], "03")
        factura.refresh_from_db()
        self.assertEqual(factura.cfdi_cancelacion_motivo, "03")
        self.assertIn("Cancelada: no se entregó", factura.observaciones)
        listado = self._client(self.a["usuario"]).get(FACTURAS_URL).data
        fila = next(f for f in listado if f["id"] == factura.pk)
        self.assertEqual(fila["cfdi_cancelacion_motivo"], "03")

    def test_reintento_pendiente_reenvia_el_mismo_motivo(self):  # EC-806
        factura = self._timbrada()
        self.facturama.cancel_cfdi.return_value = {"Status": "pending"}
        self.assertIn("cancelacion_pendiente", self._cancelar(factura, motivo_sat="03").data)
        factura.refresh_from_db()
        self.assertEqual((factura.cfdi_cancelacion_solicitada, factura.cfdi_cancelacion_motivo), (True, "03"))

        resp = self._cancelar(factura, motivo_sat="02")
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("motivo 03", str(resp.data["motivo_sat"]))
        self.assertEqual(self.facturama.cancel_cfdi.call_count, 1)

        self.facturama.cancel_cfdi.return_value = {"Status": "canceled"}
        self.assertEqual(self._cancelar(factura, motivo_sat=None).status_code, 200)
        self.assertEqual(self.facturama.cancel_cfdi.call_args.args, ("J6MjEYRjnLnV6aMCK8dV-w2", "03"))
        factura.refresh_from_db()
        self.assertEqual((factura.estatus, factura.cfdi_cancelacion_motivo), (Factura.FacturaStatus.CANCELADA, "03"))

    def test_si_el_receptor_rechaza_se_puede_pedir_con_otro_motivo(self):  # EC-806
        factura = self._timbrada()
        self.facturama.cancel_cfdi.return_value = {"Status": "pending"}
        self._cancelar(factura, motivo_sat="03")
        self.facturama.cancel_cfdi.return_value = {"Status": "active"}
        self._cancelar(factura, motivo_sat=None)
        self.facturama.cancel_cfdi.return_value = {"Status": "canceled"}

        self.assertEqual(self._cancelar(factura, motivo_sat="02").status_code, 200)

        self.assertEqual(self.facturama.cancel_cfdi.call_args.args, ("J6MjEYRjnLnV6aMCK8dV-w2", "02"))

    def test_sin_cfdi_no_exige_motivo_sat_pero_lo_valida(self):  # EC-806
        factura = self._borrador()
        self.assertEqual(self._cancelar(factura, motivo_sat="99").status_code, 400)
        self.assertEqual(self._cancelar(factura, motivo_sat=None).status_code, 200)
        self.facturama.cancel_cfdi.assert_not_called()

    def test_factura_cancelada_con_cfdi_vigente_usa_el_motivo_y_guarda_la_nota(self):  # EC-764, EC-806
        factura = self._timbrada()
        Factura.objects.filter(pk=factura.pk).update(estatus=Factura.FacturaStatus.CANCELADA, observaciones="Previa")
        self.facturama.cancel_cfdi.return_value = {"Status": "canceled"}

        resp = self._cancelar(factura, motivo_sat=None)
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("motivo_sat", resp.data)

        resp = self._cancelar(factura, motivo_sat="03", motivo="Duplicada")
        self.assertEqual(resp.status_code, 200, resp.data)
        self.facturama.cancel_cfdi.assert_called_once_with("J6MjEYRjnLnV6aMCK8dV-w2", "03")
        nota = "Previa\nCFDI cancelado ante el SAT: Duplicada"
        self.assertEqual(resp.data["observaciones"], nota)
        factura.refresh_from_db()
        self.assertEqual((factura.cfdi_cancelado, factura.cfdi_cancelacion_motivo, factura.observaciones), (True, "03", nota))

    def test_incierto_deja_la_reserva_y_fija_el_motivo(self):  # EC-806
        factura = self._timbrada()
        self.facturama.cancel_cfdi.side_effect = FacturamaAPIException("caído", status_code=503)
        resp = self._cancelar(factura, motivo_sat="03")
        self.assertIn("no se sabe", str(resp.data["cfdi"]))
        factura.refresh_from_db()
        self.assertIsNotNone(factura.cfdi_cancelacion_en_curso_desde)
        self.assertEqual(factura.cfdi_cancelacion_motivo, "03")

        self.facturama.cancel_cfdi.side_effect = None
        self.facturama.cancel_cfdi.return_value = {"Status": "canceled"}
        resp = self._cancelar(factura, motivo_sat="03")
        self.assertIn("en curso", str(resp.data["cfdi"]))
        self.assertEqual(self.facturama.cancel_cfdi.call_count, 1)

        Factura.objects.filter(pk=factura.pk).update(cfdi_cancelacion_en_curso_desde=timezone.now() - timedelta(minutes=5))
        self.assertIn("motivo 03", str(self._cancelar(factura, motivo_sat="02").data["motivo_sat"]))
        self.assertEqual(self._cancelar(factura, motivo_sat=None).status_code, 200)
        self.assertEqual(self.facturama.cancel_cfdi.call_args.args, ("J6MjEYRjnLnV6aMCK8dV-w2", "03"))
        factura.refresh_from_db()
        self.assertEqual((factura.cfdi_cancelado, factura.cfdi_cancelacion_en_curso_desde), (True, None))

    def test_rechazo_de_facturama_libera_la_reserva_y_el_motivo(self):  # EC-806
        factura = self._timbrada()
        self.facturama.cancel_cfdi.side_effect = FacturamaAPIException("error", status_code=400, details={"Message": "No"})
        resp = self._cancelar(factura, motivo_sat="03")
        self.assertIn("Facturama no canceló", str(resp.data["cfdi"]))
        factura.refresh_from_db()
        self.assertEqual((factura.cfdi_cancelacion_en_curso_desde, factura.cfdi_cancelacion_motivo), (None, None))

        self.facturama.cancel_cfdi.side_effect = None
        self.facturama.cancel_cfdi.return_value = {"Status": "canceled"}
        self.assertEqual(self._cancelar(factura, motivo_sat="02").status_code, 200)
        self.assertEqual(self.facturama.cancel_cfdi.call_args.args, ("J6MjEYRjnLnV6aMCK8dV-w2", "02"))

    def test_rechazo_con_solicitud_previa_conserva_el_motivo(self):  # EC-806
        factura = self._timbrada()
        self.facturama.cancel_cfdi.return_value = {"Status": "pending"}
        self._cancelar(factura, motivo_sat="03")
        self.facturama.cancel_cfdi.side_effect = FacturamaAPIException("error", status_code=400, details={"Message": "No"})
        self._cancelar(factura, motivo_sat=None)
        factura.refresh_from_db()
        self.assertEqual(
            (factura.cfdi_cancelacion_solicitada, factura.cfdi_cancelacion_motivo, factura.cfdi_cancelacion_en_curso_desde),
            (True, "03", None),
        )

    def test_rechaza_una_segunda_peticion_mientras_otra_esta_en_vuelo(self):  # EC-806
        factura = self._timbrada()
        segunda = {}

        def cancelar(*args):
            segunda["resp"] = self._cancelar(factura, motivo_sat="02")
            return {"Status": "canceled"}

        self.facturama.cancel_cfdi.side_effect = cancelar

        self.assertEqual(self._cancelar(factura, motivo_sat="03").status_code, 200)

        self.assertEqual(segunda["resp"].status_code, 400, segunda["resp"].data)
        self.assertIn("en curso", str(segunda["resp"].data["cfdi"]))
        self.facturama.cancel_cfdi.assert_called_once_with("J6MjEYRjnLnV6aMCK8dV-w2", "03")
        factura.refresh_from_db()
        self.assertEqual((factura.cfdi_cancelado, factura.cfdi_cancelacion_motivo), (True, "03"))

    def test_cfdi_sin_id_de_facturama_no_se_da_por_cancelado(self):  # EC-806
        factura = self._timbrada()
        Factura.objects.filter(pk=factura.pk).update(facturama_id=None)

        resp = self._cancelar(factura, motivo_sat="02")
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("id de Facturama", str(resp.data["cfdi"]))
        factura.refresh_from_db()
        self.assertEqual((factura.estatus, factura.cfdi_cancelado), (Factura.FacturaStatus.BORRADOR, False))

        # Ya Cancelada en el ERP: tampoco se marca el CFDI ni se escribe la nota.
        Factura.objects.filter(pk=factura.pk).update(estatus=Factura.FacturaStatus.CANCELADA, observaciones="Previa")
        resp = self._cancelar(factura, motivo_sat="02", motivo="Duplicada")
        self.assertEqual(resp.status_code, 400, resp.data)
        factura.refresh_from_db()
        self.assertEqual((factura.cfdi_cancelado, factura.observaciones), (False, "Previa"))
        self.facturama.cancel_cfdi.assert_not_called()

    def _respuesta_tardia(self, factura, resultado, **campos):
        """Mientras esta petición espera a Facturama, otra reserva después (respuesta más lenta
        que la ventana): se simula reescribiendo la reserva antes de contestar ``resultado``."""
        nueva = timezone.now() + timedelta(seconds=5)

        def cancelar(*args):
            Factura.objects.filter(pk=factura.pk).update(
                cfdi_cancelacion_en_curso_desde=nueva, cfdi_cancelacion_motivo="02", **campos
            )
            if isinstance(resultado, Exception):
                raise resultado
            return resultado

        self.facturama.cancel_cfdi.side_effect = cancelar
        return nueva

    def test_respuesta_tardia_cancelada_no_pisa_la_reserva_y_no_se_pierde(self):  # EC-806
        factura = self._timbrada()
        nueva = self._respuesta_tardia(factura, {"Status": "canceled"})

        self.assertEqual(self._cancelar(factura, motivo_sat="03").status_code, 200)

        factura.refresh_from_db()
        self.assertTrue(factura.cfdi_cancelado)
        self.assertEqual((factura.cfdi_cancelacion_en_curso_desde, factura.cfdi_cancelacion_motivo), (nueva, "02"))

    def test_respuesta_tardia_pendiente_marca_la_solicitud_sin_pisar_la_reserva(self):  # EC-806
        factura = self._timbrada()
        nueva = self._respuesta_tardia(factura, {"Status": "pending"})

        self.assertIn("cancelacion_pendiente", self._cancelar(factura, motivo_sat="03").data)

        factura.refresh_from_db()
        self.assertTrue(factura.cfdi_cancelacion_solicitada)
        self.assertEqual((factura.cfdi_cancelacion_en_curso_desde, factura.cfdi_cancelacion_motivo), (nueva, "02"))

    def test_respuesta_tardia_rechazada_no_toca_nada(self):  # EC-806
        error = FacturamaAPIException("error", status_code=400, details={"Message": "No"})
        factura = self._timbrada()
        for resultado in ({"Status": "active"}, error):
            with self.subTest(resultado=resultado):
                Factura.objects.filter(pk=factura.pk).update(
                    cfdi_cancelacion_en_curso_desde=None, cfdi_cancelacion_motivo=None, cfdi_cancelacion_solicitada=False
                )
                nueva = self._respuesta_tardia(factura, resultado, cfdi_cancelacion_solicitada=True)

                self.assertEqual(self._cancelar(factura, motivo_sat="03").status_code, 400)

                factura.refresh_from_db()
                self.assertEqual(
                    (factura.cfdi_cancelacion_en_curso_desde, factura.cfdi_cancelacion_motivo,
                     factura.cfdi_cancelacion_solicitada, factura.cfdi_cancelado),
                    (nueva, "02", True, False),
                )

    def test_rechazo_sobre_un_cfdi_ya_registrado_cancelado_libera_la_reserva(self):  # EC-806
        factura = self._timbrada()
        vencida = timezone.now() - timedelta(minutes=5)
        Factura.objects.filter(pk=factura.pk).update(
            cfdi_cancelacion_en_curso_desde=vencida, cfdi_cancelacion_motivo="03"
        )

        def cancelar(*args):
            # Otra petición guarda la cancelación mientras esta espera; Facturama dice "ya cancelado".
            Factura.objects.filter(pk=factura.pk).update(cfdi_cancelado=True)
            raise FacturamaAPIException("error", status_code=400, details={"Message": "Ya cancelado"})

        self.facturama.cancel_cfdi.side_effect = cancelar
        self._cancelar(factura, motivo_sat=None)

        factura.refresh_from_db()
        self.assertEqual((factura.cfdi_cancelado, factura.cfdi_cancelacion_en_curso_desde), (True, None))

    def test_rechazo_con_reserva_heredada_consulta_el_estado(self):  # EC-806
        factura = self._timbrada()
        vencida = timezone.now() - timedelta(minutes=5)
        self.facturama.cancel_cfdi.side_effect = FacturamaAPIException(
            "error", status_code=400, details={"Message": "Ya cancelado"}
        )
        casos = {
            "active": {"Status": "active"},
            "falla": FacturamaAPIException("caído", status_code=503),
            "sin objeto": None,
        }
        for nombre, consulta in casos.items():
            with self.subTest(nombre):
                Factura.objects.filter(pk=factura.pk).update(
                    cfdi_cancelacion_en_curso_desde=vencida, cfdi_cancelacion_motivo="03"
                )
                self.facturama.get_cfdi.reset_mock()
                if isinstance(consulta, Exception):
                    self.facturama.get_cfdi.side_effect, self.facturama.get_cfdi.return_value = consulta, None
                else:
                    self.facturama.get_cfdi.side_effect, self.facturama.get_cfdi.return_value = None, consulta

                resp = self._cancelar(factura, motivo_sat=None)

                self.assertIn("Facturama no canceló", str(resp.data["cfdi"]))
                self.facturama.get_cfdi.assert_called_once_with("J6MjEYRjnLnV6aMCK8dV-w2")
                factura.refresh_from_db()
                self.assertEqual(
                    (factura.cfdi_cancelacion_en_curso_desde, factura.cfdi_cancelacion_motivo, factura.cfdi_cancelado),
                    (vencida, "03", False),
                )
                # El motivo sigue fijo.
                self.assertIn("motivo 03", str(self._cancelar(factura, motivo_sat="02").data["motivo_sat"]))

        self.facturama.get_cfdi.side_effect, self.facturama.get_cfdi.return_value = None, {"Status": "canceled"}
        resp = self._cancelar(factura, motivo_sat=None)

        self.assertEqual(resp.status_code, 200, resp.data)
        factura.refresh_from_db()
        self.assertEqual(
            (factura.cfdi_cancelado, factura.cfdi_cancelacion_en_curso_desde, factura.estatus),
            (True, None, Factura.FacturaStatus.CANCELADA),
        )

    def test_rechazo_con_reserva_fresca_libera_sin_consultar(self):  # EC-806
        factura = self._timbrada()
        self.facturama.cancel_cfdi.side_effect = FacturamaAPIException("error", status_code=400, details={"Message": "No"})
        self.facturama.get_cfdi.return_value = {"Status": "canceled"}

        self.assertEqual(self._cancelar(factura, motivo_sat="03").status_code, 400)

        self.facturama.get_cfdi.assert_not_called()
        factura.refresh_from_db()
        self.assertEqual((factura.cfdi_cancelado, factura.cfdi_cancelacion_en_curso_desde), (False, None))

    def test_rechazo_tras_un_intento_sin_respuesta_conserva_el_motivo(self):  # EC-806
        factura = self._timbrada()
        self.facturama.cancel_cfdi.side_effect = FacturamaAPIException("caído", status_code=503)
        self._cancelar(factura, motivo_sat="03")
        vencida = timezone.now() - timedelta(minutes=5)
        Factura.objects.filter(pk=factura.pk).update(cfdi_cancelacion_en_curso_desde=vencida)
        self.facturama.cancel_cfdi.side_effect = FacturamaAPIException("error", status_code=400, details={"Message": "En proceso"})

        resp = self._cancelar(factura, motivo_sat=None)

        self.assertIn("Facturama no canceló", str(resp.data["cfdi"]))
        factura.refresh_from_db()
        self.assertEqual((factura.cfdi_cancelacion_motivo, factura.cfdi_cancelacion_en_curso_desde), ("03", vencida))
        self.assertIn("motivo 03", str(self._cancelar(factura, motivo_sat="02").data["motivo_sat"]))

    def test_nota_de_credito_y_rep_bloqueados_con_la_cancelacion_en_curso(self):  # EC-806
        from finanzas.services.nota_credito_service import NotaCreditoService

        factura = self._timbrada()
        durante = {}

        def cancelar(*args):
            with self.assertRaisesMessage(ErrorDeNegocio, "en proceso"):
                NotaCreditoService.validar_factura(Factura.objects.get(pk=factura.pk))
            durante["bloqueada"] = Factura.objects.get(pk=factura.pk).cancelada_o_en_cancelacion
            raise FacturamaAPIException("caído", status_code=503)

        self.facturama.cancel_cfdi.side_effect = cancelar
        self._cancelar(factura, motivo_sat="03")

        self.assertTrue(durante["bloqueada"])
        # Sin respuesta, el CFDI pudo quedar cancelado: sigue bloqueada.
        with self.assertRaisesMessage(ErrorDeNegocio, "en proceso"):
            NotaCreditoService.validar_factura(Factura.objects.get(pk=factura.pk))

    def test_reserva_sin_historial_y_nota_en_la_misma_fila_que_el_resultado(self):  # EC-806
        factura = self._timbrada()
        Factura.objects.filter(pk=factura.pk).update(estatus=Factura.FacturaStatus.CANCELADA, observaciones="Previa")
        antes = Factura.history.filter(id=factura.pk).count()
        self.facturama.cancel_cfdi.return_value = {"Status": "canceled"}

        self.assertEqual(self._cancelar(factura, motivo_sat="03", motivo="Duplicada").status_code, 200)

        filas = list(Factura.history.filter(id=factura.pk).order_by("-history_id")[: Factura.history.filter(id=factura.pk).count() - antes])
        self.assertEqual(len(filas), 1)
        self.assertTrue(filas[0].cfdi_cancelado)
        self.assertEqual(filas[0].observaciones, "Previa\nCFDI cancelado ante el SAT: Duplicada")

    def test_patch_de_la_factura_ignora_motivo_y_reserva_de_cancelacion(self):  # EC-806
        factura = self._borrador()
        resp = self._client(self.a["usuario"]).patch(
            f"{FACTURAS_URL}{factura.pk}/",
            {
                "observaciones": "Nota de control",
                "cfdi_cancelacion_motivo": "03",
                "cfdi_cancelacion_en_curso_desde": timezone.now().isoformat(),
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        factura.refresh_from_db()
        self.assertEqual(factura.observaciones, "Nota de control")  # la escritura sí se aplicó
        self.assertEqual((factura.cfdi_cancelacion_motivo, factura.cfdi_cancelacion_en_curso_desde), (None, None))

    def test_solicitada_sin_motivo_guardado_es_02(self):  # EC-806: marcada por el código previo
        factura = self._timbrada()
        Factura.objects.filter(pk=factura.pk).update(cfdi_cancelacion_solicitada=True)
        self.facturama.cancel_cfdi.return_value = {"Status": "canceled"}

        self.assertIn("motivo 02", str(self._cancelar(factura, motivo_sat="03").data["motivo_sat"]))
        self.assertEqual(self._cancelar(factura, motivo_sat=None).status_code, 200)

        self.facturama.cancel_cfdi.assert_called_once_with("J6MjEYRjnLnV6aMCK8dV-w2", "02")

    def test_facturama_se_llama_fuera_de_toda_transaccion(self):  # EC-806, como el REP (#627)
        factura = self._timbrada()
        profundidad = {}

        def cancelar(*args):
            profundidad["llamada"] = len(connection.atomic_blocks)
            return {"Status": "canceled"}

        self.facturama.cancel_cfdi.side_effect = cancelar
        profundidad["prueba"] = len(connection.atomic_blocks)

        self.assertEqual(self._cancelar(factura).status_code, 200)

        self.assertEqual(profundidad["llamada"], profundidad["prueba"])

    # EC-972: el rastro de #1356 (motivo/fecha/quién + AuditoriaEvento) va en la transacción
    # de la cancelación en el ERP, no en una que envuelva la llamada a Facturama.

    def _rastro(self, factura):
        from auditoria.models import AuditoriaEvento

        factura.refresh_from_db()
        eventos = AuditoriaEvento.objects.filter(tabla="facturas", id_registro=str(factura.pk), accion="CANCELAR")
        return (factura.motivo_cancelacion, factura.fecha_cancelacion, factura.cancelado_por_id), eventos

    def test_pendiente_o_incierto_no_escribe_el_rastro(self):  # EC-972
        factura = self._timbrada()
        for resultado in ({"Status": "requested"}, {"Status": "pending"}, FacturamaAPIException("caído", status_code=503)):
            with self.subTest(resultado=resultado):
                if isinstance(resultado, Exception):
                    self.facturama.cancel_cfdi.side_effect = resultado
                else:
                    self.facturama.cancel_cfdi.return_value = resultado

                resp = self._cancelar(factura, motivo="No se entregó")

                self.assertEqual(resp.status_code, 400, resp.data)
                llave = "cfdi" if isinstance(resultado, Exception) else "cancelacion_pendiente"
                self.assertIn(llave, resp.data)

                rastro, eventos = self._rastro(factura)
                self.assertEqual(rastro, ("", None, None))
                self.assertFalse(eventos.exists())
                self.assertEqual(factura.estatus, Factura.FacturaStatus.BORRADOR)
                self.assertNotIn("No se entregó", factura.observaciones or "")
        self.assertEqual(self.facturama.cancel_cfdi.call_count, 3)  # los tres llegaron a Facturama
        # Lo que sí se guarda (EC-806): la solicitud ante el SAT, la reserva y el motivo fijado.
        self.assertTrue(factura.cfdi_cancelacion_solicitada)
        self.assertIsNotNone(factura.cfdi_cancelacion_en_curso_desde)
        self.assertEqual(factura.cfdi_cancelacion_motivo, "02")

    def test_cancelar_escribe_el_rastro_en_la_transaccion_del_erp(self):  # EC-972
        factura = self._timbrada()
        self.assertEqual(self._emitir(factura).status_code, 200)
        self.facturama.cancel_cfdi.return_value = {"Status": "canceled"}
        visto, orden = {}, []
        original = finanzas_views.canc.registrar_cancelacion
        contrapoliza = FacturaPolizaService.cancelar

        def espiar_poliza(*args, **kwargs):
            orden.append("contrapoliza")
            return contrapoliza(*args, **kwargs)

        def espiar(doc, *args, **kwargs):
            orden.append("rastro")
            # Lo llama ``_cancelar_en_erp`` antes de salir de su ``atomic``, no la vista después.
            visto["dentro_de"] = {marco.function for marco in inspect.stack()}
            visto["estatus"] = Factura.objects.get(pk=doc.pk).estatus  # ya cancelada, mismo atomic
            visto["cxc"] = CuentaPorCobrar.objects.get(factura=doc).estatus
            return original(doc, *args, **kwargs)

        with patch.object(finanzas_views.canc, "registrar_cancelacion", side_effect=espiar), patch(
            "finanzas.services.factura_cancelacion_service.FacturaPolizaService.cancelar", side_effect=espiar_poliza,
        ):
            resp = self._cancelar(factura, motivo_sat="03", motivo="No se entregó")

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertIn("_cancelar_en_erp", visto["dentro_de"])
        self.assertEqual(orden, ["contrapoliza", "rastro"])
        self.assertEqual(visto["estatus"], Factura.FacturaStatus.CANCELADA)
        self.assertEqual(visto["cxc"], CuentaPorCobrar.EstatusCxC.CANCELADA)
        (motivo, fecha, cancelado_por), eventos = self._rastro(factura)
        self.assertEqual((motivo, cancelado_por), ("No se entregó", self.a["usuario"].pk))
        self.assertIsNotNone(fecha)
        self.assertIn("Cancelada: No se entregó", factura.observaciones)
        (evento,) = eventos
        self.assertEqual(evento.antes_json["estatus"], Factura.FacturaStatus.EMITIDA)
        self.assertEqual(evento.despues_json["estatus"], Factura.FacturaStatus.CANCELADA)
        self.assertEqual(evento.despues_json["motivo_sat"], "03")
        self.assertEqual(evento.despues_json["contrapoliza_id"], resp.data["contrapoliza_id"])
        self.assertEqual(resp.data["motivo_cancelacion"], "No se entregó")

    def test_si_falla_el_rastro_tras_cancelar_en_el_sat_el_reintento_lo_completa(self):  # EC-972
        factura = self._timbrada()
        self.assertEqual(self._emitir(factura).status_code, 200)
        self.facturama.cancel_cfdi.return_value = {"Status": "canceled"}
        with patch.object(finanzas_views.canc, "registrar_cancelacion", side_effect=RuntimeError("rastro roto")):
            with self.assertRaises(RuntimeError):
                self._cancelar(factura)

        rastro, eventos = self._rastro(factura)
        self.assertTrue(factura.cfdi_cancelado)
        self.assertEqual(factura.estatus, Factura.FacturaStatus.EMITIDA)  # la cancelación en el ERP se deshizo
        self.assertEqual(CuentaPorCobrar.objects.get(factura=factura).estatus, CuentaPorCobrar.EstatusCxC.PENDIENTE)
        self.assertEqual(rastro, ("", None, None))
        self.assertFalse(eventos.exists())

        self.assertEqual(self._cancelar(factura, motivo="Reintento").status_code, 200)

        self.assertEqual(self.facturama.cancel_cfdi.call_count, 1)
        rastro, eventos = self._rastro(factura)
        self.assertEqual(factura.estatus, Factura.FacturaStatus.CANCELADA)
        self.assertEqual(rastro[0], "Reintento")
        self.assertEqual(eventos.count(), 1)

    def test_cancelar_el_cfdi_de_una_ya_cancelada_lo_audita_solo_con_canceled(self):  # EC-972, #567
        from auditoria.models import AuditoriaEvento

        factura = self._timbrada()
        Factura.objects.filter(pk=factura.pk).update(estatus=Factura.FacturaStatus.CANCELADA)
        eventos = AuditoriaEvento.objects.filter(tabla="facturas", id_registro=str(factura.pk))

        self.facturama.cancel_cfdi.return_value = {"Status": "pending"}
        self.assertIn("cancelacion_pendiente", self._cancelar(factura, motivo_sat="03", motivo="Duplicada").data)
        self.assertFalse(eventos.exists())

        self.facturama.cancel_cfdi.return_value = {"Status": "canceled"}
        self.assertEqual(self._cancelar(factura, motivo_sat=None, motivo="Duplicada").status_code, 200)

        (evento,) = eventos
        self.assertEqual((evento.accion, evento.usuario_id), ("CANCELAR_CFDI", self.a["usuario"].pk))
        self.assertEqual(evento.despues_json["motivo"], "Duplicada")
        self.assertEqual(evento.despues_json["motivo_sat"], "03")  # el fijado, aunque el reintento no lo mande
        self.assertEqual(evento.despues_json["cfdi_uuid"], "fe3c73d5-7881-49e0-80a3-e6c7e2eece40")
        rastro, _ = self._rastro(factura)
        self.assertEqual(rastro, ("", None, None))  # no reescribe el rastro de la cancelación en el ERP

    def test_cancelada_por_otra_peticion_antes_del_lock_responde_200_con_la_fila_real(self):  # EC-972
        from finanzas.services import factura_cancelacion_service

        factura = self._timbrada()
        self.assertEqual(self._emitir(factura).status_code, 200)
        self.facturama.cancel_cfdi.return_value = {"Status": "canceled"}
        original = factura_cancelacion_service.exigir_sin_relacionados_vigentes
        primera = {}

        def otra_peticion_en_medio(f):
            # Primera validación, sin lock: otra petición cancela la factura completa en ese hueco.
            if not primera:
                primera["en_curso"] = True  # antes de la llamada: la primera petición pasa por aquí
                primera["resp"] = self._cancelar(factura, motivo_sat="03", motivo="Primera")
            return original(f)

        with patch.object(factura_cancelacion_service, "exigir_sin_relacionados_vigentes", side_effect=otra_peticion_en_medio):
            resp = self._cancelar(factura, motivo_sat="03", motivo="Segunda")

        self.assertEqual(primera["resp"].status_code, 200, primera["resp"].data)
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(self.facturama.cancel_cfdi.call_count, 1)  # solo la primera llegó al SAT
        factura.refresh_from_db()
        for campo in ("estatus", "observaciones", "motivo_cancelacion", "cfdi_cancelado", "cfdi_cancelacion_motivo"):
            self.assertEqual(resp.data[campo], getattr(factura, campo), campo)
        self.assertEqual(resp.data["estatus"], Factura.FacturaStatus.CANCELADA)
        self.assertEqual(resp.data["motivo_cancelacion"], "Primera")
        self.assertEqual(resp.data["cancelado_por"], self.a["usuario"].pk)
        self.assertEqual(resp.data["contrapoliza_id"], primera["resp"].data["contrapoliza_id"])
        self.assertIsNotNone(resp.data["contrapoliza_id"])
        self.assertNotIn("Segunda", factura.observaciones)
        _, eventos = self._rastro(factura)
        self.assertEqual(eventos.count(), 1)  # el de la primera; la segunda no deja rastro

    def test_cfdi_cancelado_y_aun_emitida_no_admite_nota_ni_rep(self):  # EC-972
        """Estado de reintento: el SAT canceló y la parte del ERP falló. Nada se cuelga de la
        factura hasta que el reintento la cancela."""
        from finanzas.services.facturama import cfdi_payload
        from finanzas.services.nota_credito_service import NotaCreditoService

        factura = self._timbrada()
        self.assertEqual(self._emitir(factura).status_code, 200)
        # Borrador: un cobro aplicado ya impide cancelar la factura (auditoría 14 dic 2026); para
        # armar el REP basta con sus líneas.
        cobro = Cobro.objects.create(
            empresa=self.empresa, cliente=self.a["cliente"], cuenta_bancaria=self._crear_cuenta_bancaria(self.empresa),
            metodo_pago="Transferencia", total_cobrado=Decimal("10.00"), estatus=Cobro.Estatus.BORRADOR,
        )
        CobroDetalle.objects.create(cobro=cobro, cxc=CuentaPorCobrar.objects.get(factura=factura), importe_aplicado=Decimal("10.00"))
        self.facturama.cancel_cfdi.return_value = {"Status": "canceled"}
        with patch(
            "finanzas.services.factura_cancelacion_service.FacturaPolizaService.cancelar",
            side_effect=RuntimeError("contrapóliza rota"),
        ):
            with self.assertRaises(RuntimeError):
                self._cancelar(factura)
        factura.refresh_from_db()
        self.assertEqual((factura.estatus, factura.cfdi_cancelado), (Factura.FacturaStatus.EMITIDA, True))

        with self.assertRaisesMessage(ErrorDeNegocio, "en proceso"):  # emitir y timbrar la nota
            NotaCreditoService.validar_factura(factura)
        with self.assertRaisesMessage(ErrorDeNegocio, "en proceso"):  # timbrar-rep/
            cfdi_payload.construir_payload_rep(cobro)

        self.assertEqual(self._cancelar(factura).status_code, 200)
        self.assertEqual(self.facturama.cancel_cfdi.call_count, 1)
        factura.refresh_from_db()
        self.assertEqual(factura.estatus, Factura.FacturaStatus.CANCELADA)

    def test_envia_pdf_y_xml_del_cfdi_al_correo_de_la_factura(self):
        from django.core import mail

        factura = self._timbrada()
        self.facturama.get_cfdi_file.return_value = {"Content": "UERG"}

        resp = self._client(self.a["usuario"]).post(f"{FACTURAS_URL}{factura.pk}/enviar-cfdi/", {}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.data["enviado_a"], "a@acme.test")
        (correo,) = mail.outbox
        self.assertEqual([a[0] for a in correo.attachments], [f"{factura.folio}.pdf", f"{factura.folio}.xml"])

    def test_sin_cfdi_no_se_envia(self):
        factura = self._borrador()

        resp = self._client(self.a["usuario"]).post(f"{FACTURAS_URL}{factura.pk}/enviar-cfdi/", {}, format="json")

        self.assertEqual(resp.status_code, 400)

    def test_cfdi_cancelado_no_se_envia(self):
        factura = self._timbrada()
        Factura.objects.filter(pk=factura.pk).update(cfdi_cancelado=True)

        resp = self._client(self.a["usuario"]).post(f"{FACTURAS_URL}{factura.pk}/enviar-cfdi/", {}, format="json")

        self.assertEqual(resp.status_code, 400)
        self.assertIn("cfdi", resp.data)

    def _enviar_cfdi(self, factura):
        return self._client(self.a["usuario"]).post(f"{FACTURAS_URL}{factura.pk}/enviar-cfdi/", {}, format="json")

    def test_enviar_cfdi_sin_permiso_responde_403(self):
        from seguridad.models import UsuarioPermiso

        factura = self._timbrada()
        UsuarioPermiso.objects.filter(usuario=self.a["usuario"]).delete()

        self.assertEqual(self._enviar_cfdi(factura).status_code, 403)

    def test_enviar_cfdi_de_factura_cancelada_o_eliminada_responde_400(self):
        factura = self._timbrada()
        for cambio, original in (
            ({"estatus": Factura.FacturaStatus.CANCELADA}, {"estatus": factura.estatus}),
            ({"activo": False}, {"activo": True}),
        ):
            Factura.objects.filter(pk=factura.pk).update(**cambio)
            self.assertEqual(self._enviar_cfdi(factura).status_code, 400, cambio)
            Factura.objects.filter(pk=factura.pk).update(**original)

    def test_enviar_cfdi_sin_contenido_o_con_smtp_caido_responde_400(self):
        from smtplib import SMTPException

        factura = self._timbrada()
        self.facturama.get_cfdi_file.return_value = {}
        self.assertEqual(self._enviar_cfdi(factura).status_code, 400)

        self.facturama.get_cfdi_file.return_value = {"Content": "UERG"}
        with patch("django.core.mail.EmailMessage.send", side_effect=SMTPException("caído")):
            self.assertEqual(self._enviar_cfdi(factura).status_code, 400)

        # Auditoría 14 dic 2026: el usuario veía «[Errno 111] Connection refused»; el detalle va al log.
        with patch(
            "django.core.mail.EmailMessage.send", side_effect=ConnectionRefusedError(111, "Connection refused")
        ), self.assertLogs("finanzas.services.factura_timbrado_service", "WARNING") as log:
            resp = self._enviar_cfdi(factura)
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("el servidor de correo no respondió", str(resp.data["email"]))
        self.assertNotIn("Errno", str(resp.data))
        self.assertIn("Connection refused", log.output[0])
        self.assertNotIn("a@acme.test", log.output[0])

    def _nota_emitida(self, factura):
        return NotaCredito.objects.create(
            factura=factura, cliente=self.a["cliente"], folio="NC-1", motivo="Descuento",
            subtotal=Decimal("50.00"), impuestos=Decimal("8.00"), total=Decimal("58.00"),
            estatus=NotaCredito.Estatus.EMITIDA.value,
        )

    def _timbrar_nota(self, nota):
        return self._client(self.a["usuario"]).post(f"{NOTAS_CREDITO_URL}{nota.pk}/timbrar/", {}, format="json")

    def test_timbra_la_nota_como_egreso_relacionado_a_la_factura(self):
        factura = self._timbrada()
        factura.refresh_from_db()
        nota = self._nota_emitida(factura)
        self.facturama.create_cfdi_emision.return_value = RESPUESTA_TIMBRADO_NC
        llamadas = self.facturama.create_cfdi_emision.call_count  # la del timbre de la factura

        # Emitida sin póliza (alta interrumpida antes del timbre): lo contable se valida antes de
        # timbrar, como al emitir (#749). Sin la cuenta de devoluciones no llega a Facturama.
        resp = self._timbrar_nota(nota)
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("configuracion_contable", resp.data)
        self.assertEqual(self.facturama.create_cfdi_emision.call_count, llamadas)

        self._config(ConceptoContable.DEVOLUCIONES_VENTAS, self._cuenta("4210", CuentaContable.CuentaTipo.INGRESO))
        resp = self._timbrar_nota(nota)

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.data["cfdi_uuid"], "0a1b2c3d-0000-4000-8000-00000000e001")
        # La póliza que faltaba se genera con el CFDI, una sola vez.
        self.assertEqual(Poliza.objects.filter(origen_tipo="NotaCredito", origen_id=nota.pk).count(), 1)
        payload = self.facturama.create_cfdi_emision.call_args.args[0]
        self.assertEqual((payload["CfdiType"], payload["PaymentMethod"], payload["Receiver"]["CfdiUse"]), ("E", "PUE", "G02"))
        self.assertEqual(payload["Relations"], {"Type": "01", "Cfdis": [{"Uuid": factura.cfdi_uuid}]})
        (item,) = payload["Items"]
        self.assertEqual((item["Subtotal"], item["Taxes"][0]["Total"], item["Total"]), (50.0, 8.0, 58.0))

    def test_nota_de_una_factura_sin_timbrar_responde_400(self):
        nota = self._nota_emitida(self._borrador())

        resp = self._timbrar_nota(nota)

        self.assertEqual(resp.status_code, 400)
        self.assertIn("no está timbrada", str(resp.data["cfdi"]))
        self.facturama.create_cfdi_emision.assert_not_called()


class AgregarObservacionTests(SimpleTestCase):
    """``agregar_observacion``: la misma nota para cancelar en el ERP y cancelar solo el CFDI (EC-806)."""

    def test_agrega_en_una_linea_nueva_y_sin_nota_no_cambia(self):
        from finanzas.services.factura_timbrado_service import agregar_observacion

        self.assertEqual(agregar_observacion("Previa", "Cancelada: x"), "Previa\nCancelada: x")
        self.assertEqual(agregar_observacion(None, "Cancelada: x"), "Cancelada: x")
        self.assertEqual(agregar_observacion("", "Cancelada: x"), "Cancelada: x")
        self.assertEqual(agregar_observacion("Previa", ""), "Previa")
        self.assertIsNone(agregar_observacion(None, ""))


class CancelCfdiFacturamaTests(SimpleTestCase):
    """``FacturamaService.cancel_cfdi``: lo que sale a Facturama por motivo (EC-806)."""

    def test_manda_el_motivo_y_nunca_uuid_replacement(self):
        from finanzas.services.facturama.service import FacturamaService

        for motivo in ("02", "03"):
            with self.subTest(motivo=motivo), patch(
                "finanzas.services.facturama.service.FacturamaClient"
            ) as cliente:
                FacturamaService().cancel_cfdi("ID-1", motivo)
                cliente.return_value.delete.assert_called_once_with(
                    "/cfdi/ID-1", params={"type": "issued", "motive": motivo}
                )

    def test_sin_motivo_o_con_uno_no_soportado_no_llama(self):
        from finanzas.services.facturama.service import FacturamaService

        with patch("finanzas.services.facturama.service.FacturamaClient") as cliente:
            with self.assertRaises(TypeError):
                FacturamaService().cancel_cfdi("ID-1")
            for motivo in ("01", "04", "", None):
                with self.subTest(motivo=motivo), self.assertRaises(ValueError):
                    FacturamaService().cancel_cfdi("ID-1", motivo)
            cliente.return_value.delete.assert_not_called()


@override_settings(FACTURAMA_EMPRESA_CODIGO="acme")
class ConciliarCfdiTests(TimbrarFacturaTests):
    """``POST /facturas/{id}/conciliar-cfdi/`` con Facturama mockeado (#758, #900-#905)."""

    UUID = "11111111-2222-3333-4444-555555555555"

    def _pendiente(self, **campos):
        factura = self._borrador()
        Factura.objects.filter(pk=factura.pk).update(cfdi_pendiente=True, facturama_id=None, **campos)
        factura.refresh_from_db()
        return factura

    def _conciliar(self, factura, usuario=None):
        return self._client(usuario or self.a["usuario"]).post(f"{FACTURAS_URL}{factura.pk}/conciliar-cfdi/", {}, format="json")

    def _cfdi(self, factura, **cambios):
        return dict({"Id": "FAC-1", "Uuid": self.UUID, "CfdiType": "I", "Folio": factura.folio,
                     "Status": "active", "Total": str(factura.total), "Date": "2026-11-01T10:00:00"}, **cambios)

    def test_por_rfc_folio_y_total_lo_timbra(self):
        factura = self._pendiente()
        self.facturama.list_cfdis.return_value = [self._cfdi(factura)]
        resp = self._conciliar(factura)
        self.assertEqual((resp.status_code, resp.data["resultado"], resp.data["aviso"]), (200, "timbrado", None))
        factura.refresh_from_db()
        self.assertEqual((factura.cfdi_uuid, factura.cfdi_pendiente), (self.UUID, False))

    def test_sin_cfdi_lo_libera(self):
        factura = self._pendiente()
        self.facturama.list_cfdis.return_value = []
        resp = self._conciliar(factura)
        self.assertEqual(resp.data["resultado"], "liberado")
        factura.refresh_from_db()
        self.assertEqual((factura.cfdi_uuid, factura.cfdi_pendiente), (None, False))

    def test_dos_candidatos_400(self):
        factura = self._pendiente()
        self.facturama.list_cfdis.return_value = [self._cfdi(factura), self._cfdi(factura, Id="FAC-2", Uuid="otro")]
        self.assertEqual(self._conciliar(factura).status_code, 400)

    def test_paginas_agotadas_no_libera(self):  # #900
        factura = self._pendiente()
        self.facturama.list_cfdis.return_value = [self._cfdi(factura, Folio="X", Uuid=f"u{i}") for i in range(10)]
        resp = self._conciliar(factura)
        self.assertEqual(resp.status_code, 400)
        self.assertIn("No se pudo confirmar", str(resp.data["cfdi"]))
        factura.refresh_from_db()
        self.assertTrue(factura.cfdi_pendiente)

    def test_ventana_desde_la_reserva_no_desde_updated_at(self):  # #901
        factura = self._pendiente(cfdi_pendiente_desde=timezone.now())
        self.facturama.list_cfdis.return_value = []
        self.assertEqual(self._conciliar(factura).status_code, 400)
        Factura.objects.filter(pk=factura.pk).update(cfdi_pendiente_desde=timezone.now() - timedelta(hours=1))
        Factura.objects.get(pk=factura.pk).save()  # un PATCH cualquiera mueve updated_at
        self.assertEqual(self._conciliar(factura).data["resultado"], "liberado")

    def test_cancelada_con_cfdi_avisa(self):  # #902
        factura = self._pendiente(estatus=Factura.FacturaStatus.CANCELADA)
        self.facturama.list_cfdis.return_value = [self._cfdi(factura)]
        resp = self._conciliar(factura)
        self.assertEqual(resp.data["resultado"], "timbrado")
        self.assertIn("vigente ante el SAT", resp.data["aviso"])

    def test_datos_mal_formados_no_dan_500(self):  # #903
        factura = self._pendiente()
        self.facturama.list_cfdis.return_value = [self._cfdi(factura, Total="N/A"), {k: v for k, v in self._cfdi(factura).items() if k != "Id"}]
        self.assertEqual(self._conciliar(factura).data["resultado"], "liberado")
        self.facturama.list_cfdis.return_value = {"error": "x"}
        self.assertEqual(self._conciliar(self._pendiente()).status_code, 400)

    def test_cancelar_con_pendiente_manda_a_conciliar(self):  # #904
        factura = self._pendiente()
        resp = self._client(self.a["usuario"]).post(f"{FACTURAS_URL}{factura.pk}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("conciliar-cfdi/", str(resp.data["cfdi"]))

    def test_sin_pendiente_400(self):
        self.assertEqual(self._conciliar(self._borrador()).status_code, 400)

    def test_otra_empresa_404(self):
        factura = self._pendiente()
        self.assertEqual(self._conciliar(factura, usuario=self.b["usuario"]).status_code, 404)


class FacturaTipoCambioTests(MotorPolizasBase):
    """#668/#669: tipo de cambio de la factura de venta fuera de MXN."""

    @property
    def usd(self):
        return Moneda.objects.get_or_create(codigo_iso="USD", defaults={"nombre": "Dolar"})[0]

    def _usd(self, **extra):
        return Factura.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.a["cliente"], moneda=self.usd,
            folio="F-USD", subtotal=Decimal("100.00"), impuestos=Decimal("16.00"), total=Decimal("116.00"), **extra
        )

    def _pendiente(self, moneda, **extra):
        return self._client(self.a["usuario"]).post(PENDIENTE_COBRO_URL, {
            "cliente": self.a["cliente"].pk, "moneda": moneda.pk,
            "subtotal": "100.00", "impuestos": "16.00", "total": "116.00", **extra,
        }, format="json")

    def _patch(self, factura, body):
        return self._client(self.a["usuario"]).patch(f"{FACTURAS_URL}{factura.pk}/", body, format="json")

    def test_pendiente_de_cobro_en_usd_sin_tipo_de_cambio_responde_400(self):
        resp = self._pendiente(self.usd)

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("tipo_cambio", resp.data)
        self.assertFalse(Factura.objects.filter(moneda=self.usd).exists())

    def test_pendiente_de_cobro_en_usd_sin_captura_toma_el_oficial_de_banxico(self):  # EC-585
        from unittest import mock

        with mock.patch("finanzas.services.banxico.tipo_cambio_oficial", return_value=Decimal("18.2345")):
            resp = self._pendiente(self.usd)
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(Factura.objects.get(pk=resp.data["factura"]["id"]).tipo_cambio, Decimal("18.2345"))

    def test_pendiente_de_cobro_en_usd_guarda_el_tipo_de_cambio_y_la_poliza_va_en_pesos(self):
        resp = self._pendiente(self.usd, tipo_cambio="17.5")

        self.assertEqual(resp.status_code, 201, resp.data)
        factura = Factura.objects.get(pk=resp.data["factura"]["id"])
        self.assertEqual(factura.tipo_cambio, Decimal("17.5"))
        poliza = Poliza.objects.get(origen_tipo="Factura", origen_id=factura.pk)
        self.assertEqual(poliza.poliza_detalles.get(cuenta_contable=self.clientes).cargo, Decimal("2030.00"))

    def test_pendiente_de_cobro_en_mxn_no_guarda_tipo_de_cambio(self):
        resp = self._pendiente(self.moneda, tipo_cambio="17.5")

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertIsNone(Factura.objects.get(pk=resp.data["factura"]["id"]).tipo_cambio)

    def test_sin_tipo_de_cambio_la_poliza_no_va_a_1_a_1(self):
        with self.assertRaises(ErrorDeNegocio) as ctx:
            FacturaPolizaService.lineas(self._usd())

        self.assertIn("tipo_cambio", ctx.exception.message_dict)

    def test_patch_tipo_de_cambio_solo_en_borrador_y_sin_timbrar(self):
        factura = self._usd()
        self.assertEqual(self._patch(factura, {"tipo_cambio": "18"}).status_code, 200)

        Factura.objects.filter(pk=factura.pk).update(cfdi_uuid="fe3c73d5-7881-49e0-80a3-e6c7e2eece40")
        resp = self._patch(factura, {"tipo_cambio": "19"})
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("tipo_cambio", resp.data)

        Factura.objects.filter(pk=factura.pk).update(cfdi_uuid=None, estatus=Factura.FacturaStatus.EMITIDA)
        self.assertEqual(self._patch(factura, {"tipo_cambio": "19"}).status_code, 400)
        factura.refresh_from_db()
        self.assertEqual(factura.tipo_cambio, Decimal("18"))

    def test_patch_tipo_de_cambio_en_mxn_no_se_guarda(self):
        resp = self._patch(self.factura, {"tipo_cambio": "17.5"})

        self.assertEqual(resp.status_code, 200, resp.data)
        self.factura.refresh_from_db()
        self.assertIsNone(self.factura.tipo_cambio)

    def test_timbrar_sin_tipo_de_cambio_lo_reporta_en_su_campo(self):
        from finanzas.services.facturama.cfdi_payload import construir_payload_cfdi

        with self.assertRaises(ErrorDeNegocio) as ctx:
            construir_payload_cfdi(self._usd())

        self.assertIn("tipo_cambio", ctx.exception.message_dict)
        self.assertIn("cfdi", ctx.exception.message_dict)

    def test_sin_contabilizacion_la_poliza_no_exige_tipo_de_cambio(self):  # #676
        from finanzas.services.nota_credito_poliza_service import NotaCreditoPolizaService

        factura = self._usd()
        nota = NotaCredito.objects.create(
            factura=factura, cliente=self.a["cliente"], total=Decimal("58.00"), impuestos=Decimal("8.00"),
            subtotal=Decimal("50.00"), estatus=NotaCredito.Estatus.EMITIDA.value, motivo="devolución",
        )
        ParametrosContabilidad.objects.filter(empresa=self.empresa).update(contabilizacion_automatica=False)

        self.assertIsNone(FacturaPolizaService.generar(factura))
        self.assertIsNone(NotaCreditoPolizaService.generar(nota))

        self._encender()
        with self.assertRaises(ErrorDeNegocio):
            NotaCreditoPolizaService.generar(nota)


class LecturaJerarquicaBase(FinanzasBase):
    """EC-746: ``R-CONTABILIDAD`` lee todo Finanzas; un código de sección, sólo su sección."""

    SECCIONES = ("R-CONTABILIDAD-FACTURACION", "R-CONTABILIDAD-CXC", "R-CONTABILIDAD-CLIENTES")

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from seguridad.models import Permiso

        for clave in cls.SECCIONES:
            Permiso.objects.get_or_create(clave=clave, defaults={"nombre": clave})
        cls.registros = {t: cls._registros(t) for t in ("a", "b")}

    @classmethod
    def _registros(cls, clave_tenant):
        t = getattr(cls, clave_tenant)
        factura = Factura.objects.create(
            empresa=t["empresa"], sucursal=t["sucursal"], cliente=t["cliente"], moneda=cls.moneda,
        )
        cxc = CuentaPorCobrar.objects.create(
            empresa=t["empresa"], cliente=t["cliente"], factura=factura,
            total=Decimal("100.00"), saldo=Decimal("100.00"),
        )
        banco = Banco.objects.create(empresa=t["empresa"], nombre=f"Banco {clave_tenant}")
        cuenta = CuentaBancaria.objects.create(
            empresa=t["empresa"], banco=banco, moneda=cls.moneda, alias=f"Operativa {clave_tenant}",
        )
        cobro = Cobro.objects.create(
            empresa=t["empresa"], cliente=t["cliente"], cuenta_bancaria=cuenta, total_cobrado=Decimal("40.00"),
        )
        return {
            "facturas": factura.pk,
            "cuentas-por-cobrar": cxc.pk,
            "cobros": cobro.pk,
            "clientes-contabilidad": t["cliente"].pk,
            "cuenta": cuenta,
            "cobro": cobro,
        }

    def _usuario_con(self, sufijo, claves, *, tenant=None):
        from seguridad.models import Permiso, UsuarioPermiso

        t = tenant or self.a
        user = Usuario.objects.create(
            username=f"ec746-{sufijo}@{t['empresa'].codigo}.test",
            email=f"ec746-{sufijo}@{t['empresa'].codigo}.test",
            empresa=t["empresa"],
            sucursal_default=t["sucursal"],
        )
        for clave in claves:
            UsuarioPermiso.objects.create(
                usuario=user, permiso=Permiso.objects.get(clave=clave),
                tipo=UsuarioPermiso.TIPO_GRANT, empresa=t["empresa"],
            )
        return user


class LecturaJerarquicaFinanzasTests(LecturaJerarquicaBase):
    URL = "/api/v1/finanzas/"
    # Ruta -> código de la sección que la lee además de ``R-CONTABILIDAD``.
    RUTAS_DE_SECCION = {
        "facturas": "R-CONTABILIDAD-FACTURACION",
        "cuentas-por-cobrar": "R-CONTABILIDAD-CXC",
        "cobros": "R-CONTABILIDAD-CXC",
        "clientes-contabilidad": "R-CONTABILIDAD-CLIENTES",
    }
    RUTAS_SOLO_MODULO = ("cuentas-bancarias", "notas-credito", "dashboard", "cuentas-por-pagar")

    def _get(self, user, ruta, pk=None):
        url = f"{self.URL}{ruta}/" if pk is None else f"{self.URL}{ruta}/{pk}/"
        return self._client(user).get(url)

    def test_seccion_se_lee_con_el_modulo_o_con_su_codigo(self):
        for ruta, codigo in self.RUTAS_DE_SECCION.items():
            for claves in (["R-CONTABILIDAD"], [codigo]):
                user = self._usuario_con(f"{ruta}-{claves[0].lower()}", claves)
                with self.subTest(ruta=ruta, claves=claves):
                    self.assertEqual(self._get(user, ruta).status_code, 200)
                    self.assertEqual(self._get(user, ruta, self.registros["a"][ruta]).status_code, 200)

    def test_seccion_ajena_o_sin_codigo_responde_403(self):
        for ruta, codigo in self.RUTAS_DE_SECCION.items():
            ajenas = [[c] for c in self.SECCIONES if c != codigo]
            for claves in ajenas + [[]]:
                sufijo = claves[0].lower() if claves else "nada"
                user = self._usuario_con(f"{ruta}-x-{sufijo}", claves)
                with self.subTest(ruta=ruta, claves=claves):
                    self.assertEqual(self._get(user, ruta).status_code, 403)
                    self.assertEqual(self._get(user, ruta, self.registros["a"][ruta]).status_code, 403)

    def test_fuera_de_las_secciones_solo_lee_el_modulo(self):
        modulo = self._usuario_con("modulo", ["R-CONTABILIDAD"])
        for ruta in self.RUTAS_SOLO_MODULO:
            with self.subTest(ruta=ruta, claves="R-CONTABILIDAD"):
                self.assertEqual(self._get(modulo, ruta).status_code, 200)
            for codigo in self.SECCIONES:
                user = self._usuario_con(f"solo-{ruta}-{codigo.lower()}", [codigo])
                with self.subTest(ruta=ruta, claves=codigo):
                    self.assertEqual(self._get(user, ruta).status_code, 403)

    def test_acciones_de_lectura_de_la_factura_con_su_seccion(self):
        pk = self.registros["a"]["facturas"]
        fact = self._client(self._usuario_con("acc-fact", ["R-CONTABILIDAD-FACTURACION"]))
        cxc = self._client(self._usuario_con("acc-cxc", ["R-CONTABILIDAD-CXC"]))
        # ``desglose`` trae la cobranza y las notas de crédito de la factura: se lee
        # con la sección de facturación (excepción documentada), no con la de CxC.
        self.assertEqual(fact.get(f"{self.URL}facturas/{pk}/desglose/").status_code, 200)
        self.assertEqual(fact.get(ONBOARDING_URL).status_code, 200)
        self.assertNotEqual(fact.get(f"{self.URL}facturas/{pk}/cfdi/").status_code, 403)
        self.assertEqual(cxc.get(f"{self.URL}facturas/{pk}/desglose/").status_code, 403)

    def test_previsualizar_poliza_sigue_solo_con_el_modulo(self):
        """El asiento contable es de Contabilidad: la sección de facturación no lo abre (pendiente)."""
        url = f"{self.URL}facturas/{self.registros['a']['facturas']}/previsualizar-poliza/"
        fact = self._client(self._usuario_con("prev-fact", ["R-CONTABILIDAD-FACTURACION"]))
        modulo = self._client(self._usuario_con("prev-mod", ["R-CONTABILIDAD"]))
        self.assertEqual(fact.get(url).status_code, 403)
        self.assertNotEqual(modulo.get(url).status_code, 403)

    def test_rep_del_cobro_se_lee_con_la_seccion_de_cxc(self):
        cxc = self._usuario_con("rep", ["R-CONTABILIDAD-CXC"])
        resp = self._client(cxc).get(f"{self.URL}cobros/{self.registros['a']['cobros']}/rep/")
        self.assertEqual(resp.status_code, 400)  # pasa el permiso; el cobro no tiene REP
        self.assertIn("rep", resp.data)

    def test_escrituras_no_cambian(self):
        a = self.registros["a"]
        cobro_post = {
            "cliente": self.a["cliente"].pk, "cuenta_bancaria": a["cuenta"].pk, "total_cobrado": "10.00",
        }
        for claves in (["R-CONTABILIDAD-CXC"], ["R-CONTABILIDAD-FACTURACION"], ["R-CONTABILIDAD"]):
            client = self._client(self._usuario_con(f"esc-{claves[0].lower()}", claves))
            with self.subTest(claves=claves):
                resp = client.post(f"{self.URL}cobros/", cobro_post, format="json")
                self.assertEqual(resp.status_code, 403)
                self.assertEqual(str(resp.data["detail"]), "No tienes permiso para registrar o cancelar cobros.")
                resp = client.patch(f"{self.URL}cuentas-por-cobrar/{a['cuentas-por-cobrar']}/", {}, format="json")
                self.assertEqual(resp.status_code, 403)
                resp = client.patch(f"{self.URL}facturas/{a['facturas']}/", {}, format="json")
                self.assertEqual(resp.status_code, 403)
                self.assertEqual(client.post(f"{self.URL}cobros/{a['cobros']}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json").status_code, 403)
        self.assertEqual(Cobro.objects.filter(empresa=self.a["empresa"]).count(), 1)

    def test_otra_empresa_404_en_detalle_y_fuera_del_listado(self):
        b = self.registros["b"]
        for ruta, codigo in self.RUTAS_DE_SECCION.items():
            user = self._usuario_con(f"tenant-{ruta}", [codigo])
            with self.subTest(ruta=ruta):
                self.assertEqual(self._get(user, ruta, b[ruta]).status_code, 404)
                data = self._get(user, ruta).data
                filas = data["results"] if isinstance(data, dict) and "results" in data else data
                ids = {fila["id"] for fila in filas}
                self.assertIn(self.registros["a"][ruta], ids)
                self.assertNotIn(b[ruta], ids)


class CobroCamposCuentaBancariaTests(LecturaJerarquicaBase):
    """EC-746: el cobro trae la moneda y el estado de su cuenta, para quien no lee ``cuentas-bancarias/``."""

    def test_listado_y_detalle_traen_moneda_y_activo_de_la_cuenta(self):
        a = self.registros["a"]
        usd = Moneda.objects.create(codigo_iso="USD", nombre="Dólar")
        banco = Banco.objects.create(empresa=self.a["empresa"], nombre="Banco USD")
        cuenta_usd = CuentaBancaria.objects.create(
            empresa=self.a["empresa"], banco=banco, moneda=usd, alias="Dólares", activo=False,
        )
        cobro_usd = Cobro.objects.create(
            empresa=self.a["empresa"], cliente=self.a["cliente"], cuenta_bancaria=cuenta_usd,
            total_cobrado=Decimal("5.00"),
        )
        client = self._client(self._usuario_con("campos", ["R-CONTABILIDAD-CXC"]))
        filas = {f["id"]: f for f in client.get(COBROS_URL).data}
        esperado = {a["cobros"]: ("MXN", True), cobro_usd.pk: ("USD", False)}
        for pk, (codigo, activo) in esperado.items():
            detalle = client.get(f"{COBROS_URL}{pk}/").data
            for fuente, fila in (("listado", filas[pk]), ("detalle", detalle)):
                with self.subTest(cobro=pk, fuente=fuente):
                    self.assertEqual(fila["cuenta_bancaria_moneda_codigo"], codigo)
                    self.assertIs(fila["cuenta_bancaria_activo"], activo)

    def test_moneda_sin_codigo_llega_como_null(self):
        sin_codigo = Moneda.objects.create(codigo_iso="", nombre="Sin código")
        banco = Banco.objects.create(empresa=self.a["empresa"], nombre="Banco sin código")
        cuenta = CuentaBancaria.objects.create(
            empresa=self.a["empresa"], banco=banco, moneda=sin_codigo, alias="Sin código",
        )
        cobro = Cobro.objects.create(
            empresa=self.a["empresa"], cliente=self.a["cliente"], cuenta_bancaria=cuenta,
            total_cobrado=Decimal("3.00"),
        )
        client = self._client(self._usuario_con("sin-codigo", ["R-CONTABILIDAD-CXC"]))
        filas = {f["id"]: f for f in client.get(COBROS_URL).data}
        self.assertIsNone(filas[cobro.pk]["cuenta_bancaria_moneda_codigo"])
        self.assertIsNone(client.get(f"{COBROS_URL}{cobro.pk}/").data["cuenta_bancaria_moneda_codigo"])
        self.assertEqual(filas[self.registros["a"]["cobros"]]["cuenta_bancaria_moneda_codigo"], "MXN")
        # Y el resumen no la lista: sólo monedas con código.
        monedas = [m["moneda_codigo"] for m in client.get(f"{COBROS_URL}resumen/").json()["por_moneda"]]
        self.assertEqual(monedas, ["MXN"])

    def test_los_campos_no_agregan_consultas_por_fila(self):
        client = self._client(self._usuario_con("n1", ["R-CONTABILIDAD-CXC"]))

        def consultas():
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(client.get(COBROS_URL).status_code, 200)
            return len(ctx.captured_queries)

        una = consultas()
        for _ in range(3):
            Cobro.objects.create(
                empresa=self.a["empresa"], cliente=self.a["cliente"], cuenta_bancaria=self.registros["a"]["cuenta"],
                total_cobrado=Decimal("1.00"),
            )
        self.assertEqual(consultas(), una)


class CobrosResumenTests(LecturaJerarquicaBase):
    """EC-746: ``GET cobros/resumen/``, el ``cobros_periodo`` del dashboard por moneda."""

    URL = f"{COBROS_URL}resumen/"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.hoy = timezone.localdate()
        cls.usd = Moneda.objects.create(codigo_iso="USD", nombre="Dólar")
        cls.eur = Moneda.objects.create(codigo_iso="EUR", nombre="Euro")
        banco_a = Banco.objects.create(empresa=cls.a["empresa"], nombre="Banco USD")
        # Inactiva y sin cobros: su moneda sale igual, en cero.
        CuentaBancaria.objects.create(
            empresa=cls.a["empresa"], banco=banco_a, moneda=cls.usd, alias="Dólares", activo=False,
        )
        banco_b = Banco.objects.create(empresa=cls.b["empresa"], nombre="Banco EUR")
        cuenta_eur_b = CuentaBancaria.objects.create(
            empresa=cls.b["empresa"], banco=banco_b, moneda=cls.eur, alias="Euros",
        )
        Cobro.objects.create(
            empresa=cls.b["empresa"], cliente=cls.b["cliente"], cuenta_bancaria=cuenta_eur_b,
            total_cobrado=Decimal("999.00"),
        )
        # Además del cobro de 40.00 de ``_registros`` (hoy, Aplicado, MXN):
        cuenta_a = cls.registros["a"]["cuenta"]

        def cobro(total, **extra):
            return Cobro.objects.create(
                empresa=cls.a["empresa"], cliente=cls.a["cliente"], cuenta_bancaria=cuenta_a,
                total_cobrado=Decimal(total), **extra,
            )

        cobro("10.01")
        cobro("500.00", estatus=Cobro.Estatus.CANCELADO)
        cobro("300.00", estatus=Cobro.Estatus.BORRADOR)
        cobro("700.00", fecha_cobro=cls.hoy.replace(day=1) - timedelta(days=1))  # mes anterior

    def _resumen(self, user, query=""):
        return self._client(user).get(f"{self.URL}{query}")

    def test_forma_monedas_en_cero_y_periodo_por_defecto(self):
        resp = self._resumen(self._usuario_con("forma", ["R-CONTABILIDAD-CXC"]))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {
            "periodo": {"fecha_inicio": self.hoy.replace(day=1).isoformat(), "fecha_fin": self.hoy.isoformat()},
            "por_moneda": [
                {"moneda_id": self.moneda.pk, "moneda_codigo": "MXN", "cantidad": 2, "monto_total": "50.01"},
                {"moneda_id": self.usd.pk, "moneda_codigo": "USD", "cantidad": 0, "monto_total": "0.00"},
            ],
        })

    def test_periodo_explicito_y_alias(self):
        user = self._usuario_con("periodo", ["R-CONTABILIDAD-CXC"])
        inicio = (self.hoy.replace(day=1) - timedelta(days=1)).replace(day=1)
        for query in (
            f"?fecha_inicio={inicio}&fecha_fin={self.hoy}",
            f"?fecha_desde={inicio}&fecha_hasta={self.hoy}",
        ):
            with self.subTest(query=query):
                data = self._resumen(user, query).json()
                self.assertEqual(data["periodo"], {"fecha_inicio": inicio.isoformat(), "fecha_fin": self.hoy.isoformat()})
                self.assertEqual(data["por_moneda"][0]["cantidad"], 3)
                self.assertEqual(data["por_moneda"][0]["monto_total"], "750.01")
        self.assertEqual(self._resumen(user, "?fecha_inicio=2026-13-01").status_code, 400)

    def test_rango_invertido_es_400(self):
        user = self._usuario_con("invertido", ["R-CONTABILIDAD-CXC"])
        for query in (
            f"?fecha_inicio={self.hoy}&fecha_fin={self.hoy - timedelta(days=1)}",
            f"?fecha_desde={self.hoy}&fecha_hasta={self.hoy - timedelta(days=1)}",
            # Sin fecha_fin el fin es hoy: un inicio futuro también queda invertido.
            f"?fecha_inicio={self.hoy + timedelta(days=1)}",
        ):
            with self.subTest(query=query):
                resp = self._resumen(user, query)
                self.assertEqual(resp.status_code, 400)
                self.assertIn("fecha_fin", resp.data)
        mismo_dia = self._resumen(user, f"?fecha_inicio={self.hoy}&fecha_fin={self.hoy}")
        self.assertEqual(mismo_dia.status_code, 200)

    def test_igual_al_cobros_periodo_del_dashboard(self):
        client = self._client(self._usuario_con("dash", ["R-CONTABILIDAD"]))
        inicio = (self.hoy.replace(day=1) - timedelta(days=40)).isoformat()
        for query in ("", f"?fecha_inicio={inicio}&fecha_fin={self.hoy}"):
            for fila in client.get(f"{self.URL}{query}").json()["por_moneda"]:
                sep = "&" if query else "?"
                dash = client.get(f"/api/v1/finanzas/dashboard/{query}{sep}moneda_id={fila['moneda_id']}").json()
                with self.subTest(query=query, moneda=fila["moneda_codigo"]):
                    self.assertEqual(
                        (fila["cantidad"], fila["monto_total"]),
                        (dash["cobros_periodo"]["cantidad"], dash["cobros_periodo"]["monto_total"]),
                    )

    def _cuenta(self, tenant, moneda, alias):
        banco = Banco.objects.create(empresa=tenant["empresa"], nombre=f"Banco {alias}")
        return CuentaBancaria.objects.create(empresa=tenant["empresa"], banco=banco, moneda=moneda, alias=alias)

    def test_monedas_con_el_mismo_codigo_se_suman_y_moneda_id_es_null(self):
        # ``self.moneda`` es la MXN global (empresa=None); ésta, una MXN privada de la empresa.
        mxn_privada = Moneda.objects.create(codigo_iso="MXN", nombre="Peso privado", empresa=self.a["empresa"])
        Cobro.objects.create(
            empresa=self.a["empresa"], cliente=self.a["cliente"],
            cuenta_bancaria=self._cuenta(self.a, mxn_privada, "MXN privada"), total_cobrado=Decimal("9.99"),
        )
        # Otra USD (privada) sin cobros: la USD sale una sola vez, en cero.
        usd_privada = Moneda.objects.create(codigo_iso="USD", nombre="Dólar privado", empresa=self.a["empresa"])
        self._cuenta(self.a, usd_privada, "USD privada")
        # La MXN privada de la otra empresa, con un cobro, no aparece ni suma.
        mxn_b = Moneda.objects.create(codigo_iso="MXN", nombre="Peso de B", empresa=self.b["empresa"])
        Cobro.objects.create(
            empresa=self.b["empresa"], cliente=self.b["cliente"],
            cuenta_bancaria=self._cuenta(self.b, mxn_b, "MXN de B"), total_cobrado=Decimal("777.00"),
        )
        user = self._usuario_con("mismo-codigo", ["R-CONTABILIDAD"])
        data = self._resumen(user).json()
        self.assertEqual(data["por_moneda"], [
            {"moneda_id": None, "moneda_codigo": "MXN", "cantidad": 3, "monto_total": "60.00"},
            {"moneda_id": None, "moneda_codigo": "USD", "cantidad": 0, "monto_total": "0.00"},
        ])
        # Por código es la suma del dashboard sobre cada moneda_id de ese código.
        client = self._client(user)
        cantidad, monto = 0, Decimal("0")
        for moneda in (self.moneda, mxn_privada):
            dash = client.get(f"/api/v1/finanzas/dashboard/?moneda_id={moneda.pk}").json()["cobros_periodo"]
            cantidad += dash["cantidad"]
            monto += Decimal(dash["monto_total"])
        self.assertEqual((cantidad, f"{monto:.2f}"), (3, "60.00"))
        # La otra empresa suma su MXN privada con la global (cobro de _registros), sin lo de A.
        data_b = self._resumen(self._usuario_con("mismo-codigo-b", ["R-CONTABILIDAD-CXC"], tenant=self.b)).json()
        mxn_de_b = next(m for m in data_b["por_moneda"] if m["moneda_codigo"] == "MXN")
        self.assertIsNone(mxn_de_b["moneda_id"])  # la global (de _registros) y la privada de B
        self.assertEqual((mxn_de_b["cantidad"], mxn_de_b["monto_total"]), (2, "817.00"))

    def test_una_sola_moneda_por_codigo_lleva_su_id(self):
        data = self._resumen(self._usuario_con("un-id", ["R-CONTABILIDAD-CXC"])).json()
        self.assertEqual(
            [(m["moneda_codigo"], m["moneda_id"]) for m in data["por_moneda"]],
            [("MXN", self.moneda.pk), ("USD", self.usd.pk)],
        )

    def test_no_cuenta_cobros_ni_monedas_de_otra_empresa(self):
        data = self._resumen(self._usuario_con("tenant", ["R-CONTABILIDAD-CXC"])).json()
        self.assertEqual([m["moneda_codigo"] for m in data["por_moneda"]], ["MXN", "USD"])
        self.assertEqual(data["por_moneda"][0]["monto_total"], "50.01")
        # Y la otra empresa sólo ve lo suyo, aunque la MXN sea la misma moneda.
        data_b = self._resumen(self._usuario_con("tenant-b", ["R-CONTABILIDAD-CXC"], tenant=self.b)).json()
        self.assertEqual(
            [(m["moneda_codigo"], m["cantidad"], m["monto_total"]) for m in data_b["por_moneda"]],
            [("EUR", 1, "999.00"), ("MXN", 1, "40.00")],
        )

    def test_respeta_el_alcance_por_sucursal_del_listado(self):
        from finanzas.models import CobroDetalle

        otra = Sucursal.objects.create(empresa=self.a["empresa"], codigo="SLP", nombre="SLP")
        factura = Factura.objects.create(
            empresa=self.a["empresa"], sucursal=otra, cliente=self.a["cliente"], moneda=self.moneda,
        )
        cxc = CuentaPorCobrar.objects.create(
            empresa=self.a["empresa"], cliente=self.a["cliente"], factura=factura,
            total=Decimal("80.00"), saldo=Decimal("0.00"),
        )
        ajeno = Cobro.objects.create(  # EC-874: con líneas, la sucursal es la de su factura
            empresa=self.a["empresa"], cliente=self.a["cliente"], cuenta_bancaria=self.registros["a"]["cuenta"],
            total_cobrado=Decimal("80.00"), sucursal=otra,
        )
        CobroDetalle.objects.create(cobro=ajeno, cxc=cxc, importe_aplicado=Decimal("80.00"))
        acotado = self._usuario_con("suc", ["R-CONTABILIDAD-CXC"])
        self.assertEqual(self._resumen(acotado).json()["por_moneda"][0]["monto_total"], "50.01")
        self.assertNotIn(ajeno.pk, {f["id"] for f in self._client(acotado).get(COBROS_URL).data})
        admin = self._usuario_con("suc-admin", [])
        admin.is_admin_empresa = True
        admin.save()
        self.assertEqual(self._resumen(admin).json()["por_moneda"][0]["monto_total"], "130.01")

    DASHBOARD_URL = "/api/v1/finanzas/dashboard/"

    def test_sin_empresa_200_vacio_en_el_resumen_y_el_dashboard(self):
        # EC-849: sin empresa activa (superusuario incluido) la forma de siempre en cero,
        # nunca el agregado de todas las empresas; ``?empresa_id=`` tampoco abre una.
        root = Usuario.objects.create(username="ec849-root@x.test", email="ec849-root@x.test", is_superuser=True)
        periodo = {"fecha_inicio": self.hoy.replace(day=1).isoformat(), "fecha_fin": self.hoy.isoformat()}
        en_cero = {"cantidad": 0, "monto": "0.00"}
        dashboard_vacio = {
            "periodo": periodo,
            "cuentas_por_cobrar": {
                "total_documentos": 0, "saldo_total": "0.00", "vencida": en_cero,
                "por_vencer_7_dias": en_cero, "top_clientes": [],
            },
            "cuentas_por_pagar": {
                "total_documentos": 0, "saldo_total": "0.00", "vencida": en_cero, "top_proveedores": [],
            },
            "cobros_periodo": {"cantidad": 0, "monto_total": "0.00", "por_dia": {}},
            "pagos_periodo": {"cantidad": 0, "monto_total": "0.00", "por_dia": {}},
            "bancos": {"saldos_por_moneda": {}, "cuentas": []},
            "alertas_mora": {"total": 0, "leve": 0, "moderada": 0, "grave": 0, "critica": 0},
        }
        # Un usuario con el módulo al que se le quitó la empresa, igual.
        sin_empresa = self._usuario_con("sin-empresa", ["R-CONTABILIDAD"])
        sin_empresa.empresa = None
        sin_empresa.save()
        # Con el permiso global: uno por empresa deja de contar al quitarle la empresa (403).
        from seguridad.models import UsuarioPermiso

        UsuarioPermiso.objects.filter(usuario=sin_empresa).update(empresa=None)
        for user, query in (
            (root, ""), (root, f"?empresa_id={self.a['empresa'].pk}"), (root, f"?empresa={self.b['empresa'].pk}"),
            (sin_empresa, ""), (sin_empresa, f"?empresa_id={self.a['empresa'].pk}"),
        ):
            client = self._client(user)
            with self.subTest(user=user.username, query=query):
                resumen = client.get(f"{self.URL}{query}")
                self.assertEqual(resumen.status_code, 200)
                self.assertEqual(resumen.json(), {"periodo": periodo, "por_moneda": []})
                dashboard = client.get(f"{self.DASHBOARD_URL}{query}")
                self.assertEqual(dashboard.status_code, 200)
                self.assertEqual(dashboard.json(), dashboard_vacio)
        # Con empresa activa ve la suya.
        root.empresa = self.a["empresa"]
        root.save()
        self.assertEqual(self._resumen(root).json()["por_moneda"][0]["monto_total"], "50.01")
        dashboard = self._client(root).get(self.DASHBOARD_URL).json()
        self.assertEqual(dashboard["cobros_periodo"]["monto_total"], "50.01")

    def test_parametros_invalidos_400_en_el_dashboard_como_en_el_resumen(self):
        # EC-849: antes el dashboard daba 500 con una fecha o ``moneda_id`` mal formados y
        # 200 con el rango invertido. Se valida antes de mirar la empresa: también sin ella.
        con_empresa = Usuario.objects.create(
            username="ec849-param@x.test", email="ec849-param@x.test", is_superuser=True, empresa=self.a["empresa"],
        )
        sin_empresa = Usuario.objects.create(
            username="ec849-param-sin@x.test", email="ec849-param-sin@x.test", is_superuser=True,
        )
        ayer, manana = self.hoy - timedelta(days=1), self.hoy + timedelta(days=1)
        casos = [
            ("?fecha_inicio=abc", "fecha_inicio", "Usa el formato AAAA-MM-DD."),
            ("?fecha_desde=2026-13-01", "fecha_inicio", "Usa el formato AAAA-MM-DD."),
            ("?fecha_fin=31/12/2026", "fecha_fin", "Usa el formato AAAA-MM-DD."),
            ("?fecha_hasta=abc", "fecha_fin", "Usa el formato AAAA-MM-DD."),
            (f"?fecha_inicio={self.hoy}&fecha_fin={ayer}", "fecha_fin", "No puede ser anterior a fecha_inicio."),
            (f"?fecha_desde={self.hoy}&fecha_hasta={ayer}", "fecha_fin", "No puede ser anterior a fecha_inicio."),
            (f"?fecha_inicio={manana}", "fecha_fin", "No puede ser anterior a fecha_inicio."),
        ]
        solo_dashboard = [
            ("?moneda_id=abc", "moneda_id", "Debe ser un entero válido."),
            ("?moneda=1.5", "moneda_id", "Debe ser un entero válido."),
            ("?moneda_id=-1", "moneda_id", "Debe ser un entero válido."),
        ]
        for user in (con_empresa, sin_empresa):
            client = self._client(user)
            for url, lista in ((self.URL, casos), (self.DASHBOARD_URL, casos + solo_dashboard)):
                for query, campo, mensaje in lista:
                    with self.subTest(user=user.username, url=url, query=query):
                        resp = client.get(f"{url}{query}")
                        self.assertEqual(resp.status_code, 400)
                        self.assertEqual(resp.json()[campo], [mensaje])
            # Válidos: mismo día y una moneda numérica (la de A filtra; inexistente, en cero).
            mismo_dia = client.get(f"{self.DASHBOARD_URL}?fecha_inicio={self.hoy}&fecha_fin={self.hoy}")
            self.assertEqual(mismo_dia.status_code, 200)
            self.assertEqual(client.get(f"{self.DASHBOARD_URL}?moneda_id={self.moneda.pk}").status_code, 200)

    def test_periodo_del_dashboard_y_del_resumen_tras_ec1016(self):
        """Comparten ``_fecha_param`` con los listados: el período por omisión y los dos
        nombres siguen igual, y el formato exacto también aplica aquí."""
        root = Usuario.objects.create(
            username="ec1016-periodo@x.test", email="ec1016-periodo@x.test", is_superuser=True,
            empresa=self.a["empresa"],
        )
        client = self._client(root)
        anterior = (self.hoy.replace(day=1) - timedelta(days=1)).replace(day=1)
        casos = {
            # Por omisión: del día 1 del mes a hoy (sin el cobro de 700 del mes anterior).
            "": "50.01",
            "?fecha_inicio=&fecha_fin=": "50.01",
            "?fecha_inicio=%20&fecha_fin=%20": "50.01",
            f"?fecha_inicio={anterior}&fecha_fin={self.hoy}": "750.01",
            f"?fecha_desde={anterior}&fecha_hasta={self.hoy}": "750.01",
            f"?fecha_inicio=%20&fecha_desde={anterior}": "750.01",
        }
        for query, total in casos.items():
            with self.subTest(query=query):
                resumen = client.get(f"{self.URL}{query}").json()
                self.assertEqual(resumen["por_moneda"][0]["monto_total"], total)
                dashboard = client.get(f"{self.DASHBOARD_URL}{query}").json()
                self.assertEqual(dashboard["cobros_periodo"]["monto_total"], total)
        for url in (self.URL, self.DASHBOARD_URL):
            with self.subTest(url=url):
                resp = client.get(f"{url}?fecha_inicio=20260101")
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(resp.json(), {"fecha_inicio": ["Usa el formato AAAA-MM-DD."]})

    def _superusuario_y_admin_de_a(self, sufijo):
        root = Usuario.objects.create(
            username=f"ec849-{sufijo}-root@x.test", email=f"ec849-{sufijo}-root@x.test",
            is_superuser=True, empresa=self.a["empresa"],
        )
        admin = self._usuario_con(f"{sufijo}-admin", [])
        admin.is_admin_empresa = True
        admin.save()
        return root, admin

    def test_empresa_id_de_otra_empresa_se_ignora_en_el_resumen_y_el_dashboard(self):
        # EC-849: ``?empresa_id=`` / ``?empresa=`` ya no se leen; ni el superusuario ni el
        # admin de A ven lo de B (EUR 999.00, MXN 40.00), sólo lo de A.
        b = self.b["empresa"].pk
        for user in self._superusuario_y_admin_de_a("ajena"):
            client = self._client(user)
            resumen_a = client.get(self.URL).json()
            dashboard_a = client.get(self.DASHBOARD_URL).json()
            self.assertEqual(
                [(m["moneda_codigo"], m["monto_total"]) for m in resumen_a["por_moneda"]],
                [("MXN", "50.01"), ("USD", "0.00")],
            )
            self.assertEqual(dashboard_a["cobros_periodo"]["monto_total"], "50.01")
            for query in (f"?empresa_id={b}", f"?empresa={b}", f"?empresa={b}&empresa_id={b}"):
                with self.subTest(user=user.username, query=query):
                    resumen = client.get(f"{self.URL}{query}")
                    self.assertEqual(resumen.status_code, 200)
                    self.assertEqual(resumen.json(), resumen_a)
                    dashboard = client.get(f"{self.DASHBOARD_URL}{query}")
                    self.assertEqual(dashboard.status_code, 200)
                    self.assertEqual(dashboard.json(), dashboard_a)

    def test_empresa_id_no_numerico_o_inexistente_se_ignora_tambien_en_el_dashboard(self):
        # Antes de EC-849 era 400 "Empresa no encontrada."; ahora el parámetro no se lee.
        for user in self._superusuario_y_admin_de_a("invalida"):
            client = self._client(user)
            for url in (self.URL, self.DASHBOARD_URL):
                sin_parametro = client.get(url).json()
                for valor in ("abc", "1.5", "999999999", ""):
                    with self.subTest(user=user.username, url=url, empresa_id=valor):
                        resp = client.get(f"{url}?empresa_id={valor}")
                        self.assertEqual(resp.status_code, 200)
                        self.assertEqual(resp.json(), sin_parametro)

    def test_permiso_de_seccion(self):
        for claves in (["R-CONTABILIDAD-FACTURACION"], ["R-CONTABILIDAD-CLIENTES"], []):
            with self.subTest(claves=claves):
                user = self._usuario_con(f"p-{len(claves)}-{''.join(claves).lower()}", claves)
                self.assertEqual(self._resumen(user).status_code, 403)

    def test_consultas_constantes(self):
        user = self._usuario_con("coste", ["R-CONTABILIDAD-CXC"])

        def consultas():
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self._resumen(user).status_code, 200)
            return len(ctx.captured_queries)

        antes = consultas()
        for _ in range(5):
            Cobro.objects.create(
                empresa=self.a["empresa"], cliente=self.a["cliente"], cuenta_bancaria=self.registros["a"]["cuenta"],
                total_cobrado=Decimal("1.00"),
            )
        self.assertEqual(consultas(), antes)


class CxcDetallePolizasTests(LecturaJerarquicaBase):
    """EC-746: el detalle de CxC se lee con ``R-CONTABILIDAD-CXC``, pero sus pólizas (cuentas
    contables, centros de costo, cargos y abonos) son de Contabilidad: llegan vacías sin
    ``R-CONTABILIDAD``. Superusuario y admin de empresa las reciben siempre."""

    def setUp(self):
        super().setUp()
        a = self.registros["a"]
        empresa = self.a["empresa"]
        cuenta_cargo, _, centro_costo = self._crear_cuentas_contables(empresa)
        poliza = Poliza.objects.create(
            empresa=empresa, sucursal=self.a["sucursal"], centro_costo=centro_costo,
            folio="POL-EC746", folio_consecutivo=1,
        )
        PolizaDetalle.objects.create(
            poliza=poliza, cuenta_contable=cuenta_cargo, centro_costo=centro_costo,
            factura_id=a["facturas"], cargo=Decimal("100.00"), abono=Decimal("0.00"), orden=1,
        )
        self.url = f"/api/v1/finanzas/cuentas-por-cobrar/{a['cuentas-por-cobrar']}/"

    def _polizas(self, user):
        resp = self._client(user).get(self.url)
        self.assertEqual(resp.status_code, 200, resp.data)
        return resp.data["polizas"]

    def test_con_solo_la_seccion_de_cxc_llegan_vacias(self):
        self.assertEqual(self._polizas(self._usuario_con("pol-cxc", ["R-CONTABILIDAD-CXC"])), [])

    def test_con_el_modulo_llegan_con_sus_lineas(self):
        polizas = self._polizas(self._usuario_con("pol-mod", ["R-CONTABILIDAD"]))
        self.assertEqual([p["folio"] for p in polizas], ["POL-EC746"])
        self.assertEqual(len(polizas[0]["detalles"]), 1)

    def test_admin_de_empresa_y_superusuario_las_reciben(self):
        admin = self._usuario_con("pol-admin", [])
        admin.is_admin_empresa = True
        admin.save(update_fields=["is_admin_empresa"])
        root = self._usuario_con("pol-root", [])
        root.is_superuser = True
        root.save(update_fields=["is_superuser"])
        for user in (admin, root):
            with self.subTest(user=user.username):
                self.assertEqual([p["folio"] for p in self._polizas(user)], ["POL-EC746"])

    def test_los_permisos_se_resuelven_una_vez_por_peticion(self):
        """``PermisoFinanzas`` y ``get_polizas`` comparten el conjunto ya resuelto."""
        # La caché por petición vive en ``nucleo.permisos.permisos_de_la_peticion``: el
        # espía va sobre el ``permisos_efectivos`` que esa función llama.
        from nucleo import permisos as nucleo_permisos

        user = self._usuario_con("pol-una-vez", ["R-CONTABILIDAD"])
        with patch.object(
            nucleo_permisos, "permisos_efectivos", wraps=nucleo_permisos.permisos_efectivos
        ) as espia:
            self.assertEqual([p["folio"] for p in self._polizas(user)], ["POL-EC746"])
        self.assertEqual(espia.call_count, 1)

    def test_el_resto_del_detalle_no_cambia_con_la_seccion(self):
        """La factura embebida sigue viniendo completa: es el seguimiento de la propia CxC."""
        resp = self._client(self._usuario_con("pol-fact", ["R-CONTABILIDAD-CXC"])).get(self.url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["factura"]["id"], self.registros["a"]["facturas"])


CUENTAS_CONTABLES_URL = "/api/v1/finanzas/cuentas-contables/"
CUENTAS_BANCARIAS_URL = "/api/v1/finanzas/cuentas-bancarias/"
CUENTAS_POR_PAGAR_URL = "/api/v1/finanzas/cuentas-por-pagar/"


class FkSinEmpresaEC846Tests(FinanzasBase):
    """EC-846: los FK de encabezado se validan contra la empresa activa y fallan
    cerrado. Uno de otra empresa o SIN empresa (``Cliente``/``Proveedor`` huérfanos)
    responde 400; sólo la ``Moneda`` global (empresa null) es válida para todas."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.cliente_huerfano = Cliente.objects.create(empresa=None, nombre="Cliente sin empresa")

    def setUp(self):
        (
            self.prov_a, _, self.oc_a, self.oc_det_a, self.rec_a, self.rec_det_a, self.fp_a,
        ) = self._crear_oc_recepcion_y_factura_proveedor(self.a["empresa"], self.a["sucursal"], self.a["usuario"])
        (
            self.prov_b, _, self.oc_b, _, self.rec_b, _, self.fp_b,
        ) = self._crear_oc_recepcion_y_factura_proveedor(self.b["empresa"], self.b["sucursal"], self.b["usuario"])
        self.prov_huerfano = Proveedor.objects.create(
            empresa=None, nombre="Proveedor sin empresa", moneda=self.moneda,
            sat_regimen_fiscal=self.sat_regimen_fiscal, sat_forma_pago=self.sat_forma_pago,
            sat_metodo_pago=self.sat_metodo_pago, codigo="PNULL", razon_social="Sin empresa SA",
            telefono="8100000000", contacto_principal="Nadie", rfc="XAXX010101000",
            email="huerfano@test.mx",
        )
        self.cta_a = self._crear_cuenta_bancaria(self.a["empresa"])
        self.cta_b = self._crear_cuenta_bancaria(self.b["empresa"])

    def _post(self, url, data, user=None):
        return self._client(user or self.a["usuario"]).post(url, data, format="json")

    def _assert_400(self, resp, campo):
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn(campo, resp.data)

    # -- Cuenta contable: cuenta_padre (alta y edición) -------------------------

    def test_cuenta_contable_padre(self):
        padre_a = CuentaContable.objects.create(empresa=self.a["empresa"], codigo="1100", nombre="Activo")
        padre_b = CuentaContable.objects.create(empresa=self.b["empresa"], codigo="1100", nombre="Activo")
        datos = {"codigo": "1101", "nombre": "Caja", "tipo": "Activo"}

        self._assert_400(self._post(CUENTAS_CONTABLES_URL, {**datos, "cuenta_padre": padre_b.pk}), "cuenta_padre")
        resp = self._post(CUENTAS_CONTABLES_URL, {**datos, "cuenta_padre": padre_a.pk})
        self.assertEqual(resp.status_code, 201, resp.data)

        resp = self._client(self.a["usuario"]).patch(
            f"{CUENTAS_CONTABLES_URL}{resp.data['id']}/", {"cuenta_padre": padre_b.pk}, format="json"
        )
        self._assert_400(resp, "cuenta_padre")

    # -- Póliza: sucursal y centro_costo ----------------------------------------

    def test_poliza_sucursal_y_centro_de_costo(self):
        cargo, abono, centro = self._crear_cuentas_contables(self.a["empresa"])
        centro_b = CentroCosto.objects.create(empresa=self.b["empresa"], codigo="CC09", nombre="B")

        def poliza(**encabezado):
            payload = {
                "sucursal": self.a["sucursal"].pk, "centro_costo": centro.pk,
                "tipo": Poliza.PolizaTipo.DIARIO.value,
                "poliza_detalles": [
                    {"cuenta_contable": cargo.pk, "cargo": "10.00", "abono": "0.00", "orden": 1},
                    {"cuenta_contable": abono.pk, "cargo": "0.00", "abono": "10.00", "orden": 2},
                ],
            }
            payload.update(encabezado)
            return self._post(POLIZAS_URL, payload)

        self._assert_400(poliza(sucursal=self.b["sucursal"].pk), "sucursal")
        self._assert_400(poliza(centro_costo=centro_b.pk), "centro_costo")
        self.assertFalse(Poliza.objects.exists())
        resp = poliza()
        self.assertEqual(resp.status_code, 201, resp.data)

    # -- Factura de proveedor: proveedor, oc y recepcion ------------------------

    def _factura_proveedor(self, **encabezado):
        payload = {
            "sucursal": self.a["sucursal"].pk, "proveedor": self.prov_a.pk, "oc": self.oc_a.pk,
            "recepcion": self.rec_a.pk, "moneda": self.moneda.pk,
            "factura_proveedor_detalles": [{
                "oc_detalle": self.oc_det_a.pk, "recepcion_detalle": self.rec_det_a.pk,
                "producto": self.oc_det_a.producto_id, "cantidad": "1.00", "precio_unitario": "50.00",
                "impuesto": "0", "descuento": "0",
            }],
        }
        payload.update(encabezado)
        return self._post(FACTURAS_PROVEEDOR_URL, payload)

    def test_factura_proveedor_fks_del_encabezado(self):
        antes = FacturaProveedor.objects.count()
        self._assert_400(self._factura_proveedor(proveedor=self.prov_b.pk), "proveedor")
        self._assert_400(self._factura_proveedor(proveedor=self.prov_huerfano.pk), "proveedor")
        self._assert_400(self._factura_proveedor(oc=self.oc_b.pk), "oc")
        self._assert_400(self._factura_proveedor(recepcion=self.rec_b.pk), "recepcion")
        self.assertEqual(FacturaProveedor.objects.count(), antes)
        resp = self._factura_proveedor()
        self.assertEqual(resp.status_code, 201, resp.data)

    # -- Cuenta bancaria: banco y moneda (la global sí vale) --------------------

    def _cuenta_bancaria(self, **campos):
        payload = {"banco": self.cta_a.banco_id, "moneda": self.moneda.pk, "alias": "Nueva"}
        payload.update(campos)
        return self._post(CUENTAS_BANCARIAS_URL, payload)

    def test_cuenta_bancaria_banco_y_moneda(self):
        privada_a = Moneda.objects.create(codigo_iso="USD", nombre="Dólar A", empresa=self.a["empresa"])
        privada_b = Moneda.objects.create(codigo_iso="USD", nombre="Dólar B", empresa=self.b["empresa"])

        self._assert_400(self._cuenta_bancaria(banco=self.cta_b.banco_id), "banco")
        self._assert_400(self._cuenta_bancaria(moneda=privada_b.pk), "moneda")
        self.assertIsNone(self.moneda.empresa_id)  # ``self.moneda`` es la global.
        resp = self._cuenta_bancaria()
        self.assertEqual(resp.status_code, 201, resp.data)
        resp = self._cuenta_bancaria(moneda=privada_a.pk, alias="USD")
        self.assertEqual(resp.status_code, 201, resp.data)

    # -- CxP: factura_proveedor y proveedor ------------------------------------

    def test_cxp_factura_proveedor_y_proveedor(self):
        FacturaProveedor.objects.filter(pk=self.fp_a.pk).update(
            estatus=FacturaProveedor.FacturaProveedorStatus.REGISTRADA, total=Decimal("300.00"),
        )
        datos = {"proveedor": self.prov_a.pk, "factura_proveedor": self.fp_a.pk, "total": "300.00"}

        self._assert_400(
            self._post(CUENTAS_POR_PAGAR_URL, {**datos, "factura_proveedor": self.fp_b.pk}), "factura_proveedor"
        )
        self._assert_400(self._post(CUENTAS_POR_PAGAR_URL, {**datos, "proveedor": self.prov_b.pk}), "proveedor")
        # El proveedor huérfano es el de la factura: sólo la regla de empresa puede
        # rechazarlo (no el cruce proveedor-factura de ``_validate_matches_invoice``).
        FacturaProveedor.objects.filter(pk=self.fp_a.pk).update(proveedor=self.prov_huerfano)
        self._assert_400(
            self._post(CUENTAS_POR_PAGAR_URL, {**datos, "proveedor": self.prov_huerfano.pk}), "proveedor"
        )
        FacturaProveedor.objects.filter(pk=self.fp_a.pk).update(proveedor=self.prov_a)
        self.assertFalse(CuentaPorPagar.objects.exists())
        resp = self._post(CUENTAS_POR_PAGAR_URL, datos)
        self.assertEqual(resp.status_code, 201, resp.data)

    # -- Cobro: cliente y cuenta_bancaria ---------------------------------------

    def _cobro(self, user=None, **encabezado):
        if not hasattr(self, "cxc_a"):
            self.cxc_a = self._cxc(self.a["empresa"])
        payload = {
            "cliente": self.a["cliente"].pk, "cuenta_bancaria": self.cta_a.pk, "total_cobrado": "10.00",
            "cobro_detalles": [{"cxc": self.cxc_a.pk, "importe_aplicado": "10.00"}],
        }
        payload.update(encabezado)
        return self._post(COBROS_URL, payload, user=user)

    def test_cobro_cliente_y_cuenta_bancaria(self):
        self._assert_400(self._cobro(cliente=self.b["cliente"].pk), "cliente")
        self._assert_400(self._cobro(cliente=self.cliente_huerfano.pk), "cliente")
        self._assert_400(self._cobro(cuenta_bancaria=self.cta_b.pk), "cuenta_bancaria")
        self.assertFalse(Cobro.objects.exists())
        resp = self._cobro()
        self.assertEqual(resp.status_code, 201, resp.data)

    # -- Pago: proveedor y cuenta_bancaria --------------------------------------

    def _pago(self, user=None, **encabezado):
        if not hasattr(self, "cxp_a"):
            FacturaProveedor.objects.filter(pk=self.fp_a.pk).update(
                estatus=FacturaProveedor.FacturaProveedorStatus.REGISTRADA, total=Decimal("100.00"),
            )
            self.cxp_a = CuentaPorPagar.objects.create(
                empresa=self.a["empresa"], proveedor=self.prov_a, factura_proveedor=self.fp_a,
                total=Decimal("100.00"), saldo=Decimal("100.00"),
            )
        payload = {
            "proveedor": self.prov_a.pk, "cuenta_bancaria": self.cta_a.pk, "total_pagado": "10.00",
            "pago_detalles": [{"cxp": self.cxp_a.pk, "importe_aplicado": "10.00"}],
        }
        payload.update(encabezado)
        return self._post(PAGOS_URL, payload, user=user)

    def test_pago_proveedor_y_cuenta_bancaria(self):
        self._assert_400(self._pago(proveedor=self.prov_b.pk), "proveedor")
        self._assert_400(self._pago(proveedor=self.prov_huerfano.pk), "proveedor")
        self._assert_400(self._pago(cuenta_bancaria=self.cta_b.pk), "cuenta_bancaria")
        self.assertFalse(Pago.objects.exists())
        resp = self._pago()
        self.assertEqual(resp.status_code, 201, resp.data)

    def test_superusuario_con_empresa_activa_valida_igual(self):
        root = Usuario.objects.create_superuser(
            username="root-ec846@test.mx", email="root-ec846@test.mx", password="x",
            empresa=self.a["empresa"],
        )
        self._assert_400(self._pago(user=root, proveedor=self.prov_huerfano.pk), "proveedor")
        self._assert_400(self._pago(user=root, proveedor=self.prov_b.pk), "proveedor")
        self._assert_400(self._cobro(user=root, cliente=self.cliente_huerfano.pk), "cliente")
        self._assert_400(self._cuenta_bancaria_como(root, banco=self.cta_b.banco_id), "banco")
        resp = self._pago(user=root)
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(Pago.objects.get().empresa_id, self.a["empresa"].pk)

    def _cuenta_bancaria_como(self, user, **campos):
        payload = {"banco": self.cta_a.banco_id, "moneda": self.moneda.pk, "alias": "Root"}
        payload.update(campos)
        return self._post(CUENTAS_BANCARIAS_URL, payload, user=user)

    # -- Nota de crédito: factura y cliente -------------------------------------

    def _factura(self, tenant, cliente=None):
        return Factura.objects.create(
            empresa=tenant["empresa"], sucursal=tenant["sucursal"], cliente=cliente or tenant["cliente"],
            moneda=self.moneda, total=Decimal("116.00"),
        )

    def _nota(self, factura, cliente):
        return self._post(NOTAS_CREDITO_URL, {
            "factura": factura.pk, "cliente": cliente.pk,
            "subtotal": "100.00", "impuestos": "16.00", "total": "116.00",
        })

    def test_nota_de_credito_factura_y_cliente(self):
        self._assert_400(self._nota(self._factura(self.b), self.b["cliente"]), "factura")
        # Factura heredada de un cliente sin empresa: el cliente ya no pasa.
        factura_huerfana = self._factura(self.a, cliente=self.cliente_huerfano)
        self._assert_400(self._nota(factura_huerfana, self.cliente_huerfano), "cliente")
        self.assertFalse(NotaCredito.objects.exists())
        resp = self._nota(self._factura(self.a), self.a["cliente"])
        self.assertEqual(resp.status_code, 201, resp.data)

    # -- CxC: cliente en la edición ----------------------------------------------

    def _cxc(self, empresa):
        return CuentaPorCobrar.objects.create(
            empresa=empresa, cliente=self.a["cliente"], factura=self._factura(self.a),
            total=Decimal("116.00"), saldo=Decimal("116.00"),
        )

    def test_cxc_patch_cliente(self):
        cxc = self._cxc(self.a["empresa"])
        url = f"{CXC_URL}{cxc.pk}/"
        client = self._client(self.a["usuario"])
        self._assert_400(client.patch(url, {"cliente": self.b["cliente"].pk}, format="json"), "cliente")
        self._assert_400(client.patch(url, {"cliente": self.cliente_huerfano.pk}, format="json"), "cliente")
        cxc.refresh_from_db()
        self.assertEqual(cxc.cliente_id, self.a["cliente"].pk)
        resp = client.patch(url, {"cliente": self.a["cliente"].pk}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)

    def test_cxc_antigua_sin_empresa_se_valida_contra_su_factura(self):
        cxc = self._cxc(None)
        url = f"{CXC_URL}{cxc.pk}/"
        client = self._client(self.a["usuario"])
        self._assert_400(client.patch(url, {"cliente": self.cliente_huerfano.pk}, format="json"), "cliente")
        resp = client.patch(url, {"cliente": self.a["cliente"].pk}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)

    def test_cxc_sigue_sin_alta_manual(self):
        resp = self._post(CXC_URL, {"cliente": self.a["cliente"].pk, "total": "1.00"})
        self.assertEqual(resp.status_code, 405, resp.data)


class FkEmpresaHelpersEC846Tests(SimpleTestCase):
    """Los guards fallan cerrado aunque ningún llamador de hoy llegue con nulos."""

    def setUp(self):
        self.empresa = SimpleNamespace(pk=1)
        self.user = SimpleNamespace(empresa=self.empresa, is_superuser=False)

    def test_validate_fk_empresa(self):
        validar = finanzas_views._validate_fk_empresa
        validar(self.user, SimpleNamespace(empresa_id=1), "cliente", self.empresa)
        validar(self.user, None, "cliente", self.empresa)
        for ajena in (2, None):
            with self.subTest(empresa_id=ajena), self.assertRaises(DRFValidationError) as ctx:
                validar(self.user, SimpleNamespace(empresa_id=ajena), "cliente", self.empresa)
            self.assertIn("cliente", ctx.exception.detail)
        # Sólo con ``permite_global`` vale un null (la Moneda global); otra empresa nunca.
        validar(self.user, SimpleNamespace(empresa_id=None), "moneda", self.empresa, permite_global=True)
        with self.assertRaises(DRFValidationError):
            validar(self.user, SimpleNamespace(empresa_id=2), "moneda", self.empresa, permite_global=True)
        # Sin empresa contra la cual validar ya no pasa en silencio.
        with self.assertRaises(PermissionDenied):
            validar(self.user, SimpleNamespace(empresa_id=1), "cliente", None)

    def test_exigir_de_la_empresa_del_usuario(self):
        exigir = finanzas_views._exigir_de_la_empresa_del_usuario
        exigir(self.user, 1)
        for user, empresa_id in ((self.user, 2), (self.user, None), (SimpleNamespace(empresa=None), 1)):
            with self.subTest(empresa_id=empresa_id), self.assertRaises(PermissionDenied):
                exigir(user, empresa_id)

    def test_linea_sin_empresa_resoluble_se_rechaza(self):
        validar = finanzas_views._validate_related_parent_empresa
        validar(SimpleNamespace(empresa_id=1), "producto", self.empresa)
        validar(SimpleNamespace(factura=SimpleNamespace(empresa_id=1)), "factura_detalle", self.empresa)
        for linea in (SimpleNamespace(empresa_id=2), SimpleNamespace(empresa_id=None), SimpleNamespace()):
            with self.subTest(linea=linea), self.assertRaises(DRFValidationError):
                validar(linea, "producto", self.empresa)


class DatosPdfBase(FinanzasBase):
    """EC-904: datos que el PDF de cada documento de Finanzas toma del detalle.

    Los conteos de consultas comparan una respuesta con pocas filas (o líneas) contra
    otra con más: si crecen con las filas hay N+1, sin depender del número absoluto.
    """

    def _consultas(self, client, url):
        with CaptureQueriesContext(connection) as ctx:
            resp = client.get(url)
        self.assertEqual(resp.status_code, 200, getattr(resp, "data", resp))
        return resp, len(ctx)

    def _filas(self, data):
        return data["results"] if isinstance(data, dict) and "results" in data else data


class PolizaDatosPdfTests(DatosPdfBase):
    """Póliza: código y nombre de la cuenta en cada línea, sin N+1."""

    def setUp(self):
        self.cuenta_cargo, self.cuenta_abono, self.centro_costo = self._crear_cuentas_contables(self.a["empresa"])
        self.client_a = self._client(self.a["usuario"])

    def _poliza(self, n, lineas=2):
        poliza = Poliza.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], centro_costo=self.centro_costo,
            folio=f"POL-{n:06d}", folio_consecutivo=n,
        )
        for i in range(lineas):
            cuenta = self.cuenta_cargo if i % 2 == 0 else self.cuenta_abono
            PolizaDetalle.objects.create(
                poliza=poliza, cuenta_contable=cuenta, centro_costo=self.centro_costo,
                cargo=Decimal("10.00") if i % 2 == 0 else Decimal("0"),
                abono=Decimal("0") if i % 2 == 0 else Decimal("10.00"), orden=i,
            )
        return poliza

    def test_detalle_y_listado_traen_codigo_y_nombre_de_la_cuenta(self):
        poliza = self._poliza(1)
        detalle = self.client_a.get(f"{POLIZAS_URL}{poliza.pk}/").data
        listado = {p["id"]: p for p in self._filas(self.client_a.get(POLIZAS_URL).data)}
        for fuente, data in (("detalle", detalle), ("listado", listado[poliza.pk])):
            with self.subTest(fuente=fuente):
                lineas = sorted(data["poliza_detalles"], key=lambda l: l["orden"])
                self.assertEqual(
                    [(l["cuenta_contable"], l["cuenta_contable_codigo"], l["cuenta_contable_nombre"]) for l in lineas],
                    [(self.cuenta_cargo.pk, "1050", "Clientes"), (self.cuenta_abono.pk, "4000", "Ventas")],
                )

    def test_linea_sin_cuenta_trae_null(self):
        poliza = self._poliza(1)
        PolizaDetalle.objects.filter(poliza=poliza).update(cuenta_contable=None)
        linea = self.client_a.get(f"{POLIZAS_URL}{poliza.pk}/").data["poliza_detalles"][0]
        self.assertIsNone(linea["cuenta_contable_codigo"])
        self.assertIsNone(linea["cuenta_contable_nombre"])

    def test_consultas_constantes(self):
        pocas = self._poliza(1, lineas=1)
        _, retrieve_pocas = self._consultas(self.client_a, f"{POLIZAS_URL}{pocas.pk}/")
        _, list_pocas = self._consultas(self.client_a, POLIZAS_URL)
        muchas = self._poliza(2, lineas=6)
        for n in range(3, 6):
            self._poliza(n, lineas=4)
        _, retrieve_muchas = self._consultas(self.client_a, f"{POLIZAS_URL}{muchas.pk}/")
        resp, list_muchas = self._consultas(self.client_a, POLIZAS_URL)
        self.assertEqual(len(self._filas(resp.data)), 5)
        self.assertEqual(retrieve_muchas, retrieve_pocas)
        self.assertEqual(list_muchas, list_pocas)


class PagoDatosPdfTests(DatosPdfBase):
    """Pago: moneda de su cuenta bancaria y folio de la factura de proveedor por línea."""

    def setUp(self):
        self.client_a = self._client(self.a["usuario"])
        self.proveedor, _, _, _, _, _, self.fp = self._crear_oc_recepcion_y_factura_proveedor(
            self.a["empresa"], self.a["sucursal"], self.a["usuario"],
        )

    def _cxp(self, folio):
        # Cada CxP en su propia factura de proveedor (copia de la base, otro folio).
        fp = FacturaProveedor.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], proveedor=self.proveedor,
            oc=self.fp.oc, recepcion=self.fp.recepcion, moneda=self.moneda, folio=folio,
        )
        return CuentaPorPagar.objects.create(
            empresa=self.a["empresa"], proveedor=self.proveedor, factura_proveedor=fp,
            total=Decimal("100.00"), saldo=Decimal("100.00"),
        )

    def _pago(self, cuenta, lineas):
        pago = Pago.objects.create(
            empresa=self.a["empresa"], proveedor=self.proveedor, cuenta_bancaria=cuenta,
            sucursal=self.a["sucursal"], total_pagado=Decimal("10.00") * lineas,
        )
        for i in range(lineas):
            PagoDetalle.objects.create(pago=pago, cxp=self._cxp(f"FP-{pago.pk}-{i}"), importe_aplicado=Decimal("10.00"))
        return pago

    def test_detalle_y_listado_traen_moneda_de_la_cuenta_y_folio_por_linea(self):
        usd = Moneda.objects.create(codigo_iso="USD", nombre="Dólar")
        banco = Banco.objects.create(empresa=self.a["empresa"], nombre="Banco USD")
        cuenta_usd = CuentaBancaria.objects.create(empresa=self.a["empresa"], banco=banco, moneda=usd, alias="USD")
        pago = self._pago(cuenta_usd, 2)
        detalle = self.client_a.get(f"{PAGOS_URL}{pago.pk}/").data
        listado = {p["id"]: p for p in self._filas(self.client_a.get(PAGOS_URL).data)}
        esperados = sorted(f"FP-{pago.pk}-{i}" for i in range(2))
        for fuente, data in (("detalle", detalle), ("listado", listado[pago.pk])):
            with self.subTest(fuente=fuente):
                self.assertEqual(data["moneda"], usd.pk)
                self.assertEqual(data["moneda_nombre"], "USD")
                self.assertNotIn("tipo_cambio", data)
                self.assertEqual(sorted(l["factura_proveedor_folio"] for l in data["pago_detalles"]), esperados)
                self.assertTrue(all(isinstance(l["cxp"], int) for l in data["pago_detalles"]))

    def test_consultas_constantes(self):
        cuenta = self._crear_cuenta_bancaria(self.a["empresa"])
        pocas = self._pago(cuenta, 1)
        _, retrieve_pocas = self._consultas(self.client_a, f"{PAGOS_URL}{pocas.pk}/")
        _, list_pocas = self._consultas(self.client_a, PAGOS_URL)
        muchas = self._pago(cuenta, 4)
        for _ in range(3):
            self._pago(self._crear_cuenta_bancaria(self.a["empresa"]), 2)
        _, retrieve_muchas = self._consultas(self.client_a, f"{PAGOS_URL}{muchas.pk}/")
        resp, list_muchas = self._consultas(self.client_a, PAGOS_URL)
        self.assertEqual(len(self._filas(resp.data)), 5)
        self.assertEqual(retrieve_muchas, retrieve_pocas)
        self.assertEqual(list_muchas, list_pocas)


class FacturaProveedorDatosPdfTests(DatosPdfBase):
    """Factura de proveedor: nombre y código del producto por línea, sin N+1."""

    def setUp(self):
        self.client_a = self._client(self.a["usuario"])
        (self.proveedor, self.producto, self.oc, self.oc_detalle, self.recepcion,
         self.recepcion_detalle, self.fp) = self._crear_oc_recepcion_y_factura_proveedor(
            self.a["empresa"], self.a["sucursal"], self.a["usuario"],
        )

    def _factura(self, lineas):
        fp = FacturaProveedor.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], proveedor=self.proveedor,
            oc=self.oc, recepcion=self.recepcion, moneda=self.moneda,
        )
        for i in range(lineas):
            producto = Producto.objects.create(
                empresa=self.a["empresa"], nombre=f"Insumo {fp.pk}-{i}", codigo=f"C{i}", tipo=self.tipo_producto,
            )
            FacturaProveedorDetalle.objects.create(
                factura_proveedor=fp, oc_detalle=self.oc_detalle, recepcion_detalle=self.recepcion_detalle,
                producto=producto, cantidad=1, precio_unitario=Decimal("10.00"),
                subtotal=Decimal("10.00"), total=Decimal("10.00"),
            )
        return fp

    def test_detalle_y_listado_traen_nombre_y_codigo_del_producto(self):
        fp = self._factura(2)
        detalle = self.client_a.get(f"{FACTURAS_PROVEEDOR_URL}{fp.pk}/").data
        listado = {f["id"]: f for f in self._filas(self.client_a.get(FACTURAS_PROVEEDOR_URL).data)}
        for fuente, data in (("detalle", detalle), ("listado", listado[fp.pk])):
            with self.subTest(fuente=fuente):
                self.assertEqual(
                    sorted((l["producto_nombre"], l["producto_codigo"]) for l in data["factura_proveedor_detalles"]),
                    [(f"Insumo {fp.pk}-0", "C0"), (f"Insumo {fp.pk}-1", "C1")],
                )
                self.assertNotIn("cfdi_uuid", data)

    def test_producto_sin_codigo_trae_null(self):
        FacturaProveedorDetalle.objects.create(
            factura_proveedor=self.fp, oc_detalle=self.oc_detalle, recepcion_detalle=self.recepcion_detalle,
            producto=self.producto, cantidad=1, precio_unitario=Decimal("10.00"),
        )
        linea = self.client_a.get(f"{FACTURAS_PROVEEDOR_URL}{self.fp.pk}/").data["factura_proveedor_detalles"][0]
        self.assertEqual(linea["producto_nombre"], "Insumo Test")
        self.assertIsNone(linea["producto_codigo"])

    def test_producto_oficial_trae_cod_proscai(self):
        # #1688: sin ``codigo`` (catálogo oficial), el identificador es ``cod_proscai``.
        Producto.objects.filter(pk=self.producto.pk).update(codigo=None, cod_proscai="B00066")
        FacturaProveedorDetalle.objects.create(
            factura_proveedor=self.fp, oc_detalle=self.oc_detalle, recepcion_detalle=self.recepcion_detalle,
            producto=self.producto, cantidad=1, precio_unitario=Decimal("10.00"),
        )
        linea = self.client_a.get(f"{FACTURAS_PROVEEDOR_URL}{self.fp.pk}/").data["factura_proveedor_detalles"][0]
        self.assertEqual((linea["producto_codigo"], linea["producto_cod_proscai"]), (None, "B00066"))

    def test_consultas_constantes(self):
        pocas = self._factura(1)
        _, retrieve_pocas = self._consultas(self.client_a, f"{FACTURAS_PROVEEDOR_URL}{pocas.pk}/")
        _, list_pocas = self._consultas(self.client_a, FACTURAS_PROVEEDOR_URL)
        muchas = self._factura(5)
        for _ in range(3):
            self._factura(3)
        _, retrieve_muchas = self._consultas(self.client_a, f"{FACTURAS_PROVEEDOR_URL}{muchas.pk}/")
        resp, list_muchas = self._consultas(self.client_a, FACTURAS_PROVEEDOR_URL)
        self.assertEqual(len(self._filas(resp.data)), 6)
        self.assertEqual(retrieve_muchas, retrieve_pocas)
        self.assertEqual(list_muchas, list_pocas)


class FacturaProveedorLigeroEC1015Tests(DatosPdfBase):
    """EC-1015: ``?ligero=1`` cambia las partidas del listado por ``num_partidas``."""

    LINEAS = "factura_proveedor_detalles"
    # Cambian entre dos documentos gemelos o entre dos escrituras iguales.
    VOLATILES = {"id", "factura_proveedor", "created_at", "updated_at", "fecha_cancelacion"}

    def setUp(self):
        self.empresa, self.sucursal = self.a["empresa"], self.a["sucursal"]
        self.client_a = self._client(self.a["usuario"])
        (self.proveedor, self.producto, self.oc, self.oc_detalle, self.recepcion,
         self.recepcion_detalle, self.vacia) = self._crear_oc_recepcion_y_factura_proveedor(
            self.empresa, self.sucursal, self.a["usuario"],
        )
        FacturaProveedor.objects.filter(pk=self.vacia.pk).update(
            folio="AA-0", fecha_emision=date(2026, 3, 1), total=Decimal("30.00"))
        # El orden por número de partidas no coincide con el de omisión (por fecha).
        self.con_tres = self._factura(3, folio="AA-3", fecha_emision=date(2026, 2, 1), total=Decimal("10.00"))
        self.con_una = self._factura(1, folio="AA-1", fecha_emision=date(2026, 1, 1), total=Decimal("20.00"))

    def _factura(self, lineas=0, **datos):
        fp = FacturaProveedor.objects.create(**{
            "empresa": self.empresa, "sucursal": self.sucursal, "proveedor": self.proveedor, "oc": self.oc,
            "recepcion": self.recepcion, "moneda": self.moneda, **datos,
        })
        for i in range(lineas):
            # Desde la segunda van sin producto, como las de una SM de OB/OR: también cuentan.
            FacturaProveedorDetalle.objects.create(
                factura_proveedor=fp, producto=None if i else self.producto, descripcion=f"Línea {i}",
                cantidad=1, precio_unitario=Decimal("10.00"), subtotal=Decimal("10.00"), total=Decimal("10.00"),
            )
        return fp

    def _sm(self):
        from produccion.models import OrdenProduccion, SalidaMaquila

        base = {"empresa": self.empresa, "sucursal": self.sucursal}
        n = SalidaMaquila.objects.count() + 1
        return SalidaMaquila.objects.create(
            **base, op=OrdenProduccion.objects.create(**base, folio_op=f"OP-EC1015-{n}"),
            centro_confeccion=self.proveedor, folio=f"SM-EC1015-{n}", fecha_envio=timezone.localdate(),
        )

    def _superusuario(self, empresa):
        correo = f"ec1015-{getattr(empresa, 'pk', 'sin-empresa')}@acme.test"
        return Usuario.objects.get_or_create(
            email=correo, defaults={"username": correo, "is_superuser": True, "empresa": empresa})[0]

    def _listas(self, client=None, **params):
        """Ids y filas del listado ligero, tras comprobar contra el completo (mismos
        filtros) que solo cambian las partidas por ``num_partidas``, en el mismo orden."""
        client = client or self.client_a
        completo = client.get(FACTURAS_PROVEEDOR_URL, params)
        ligero = client.get(FACTURAS_PROVEEDOR_URL, {**params, "ligero": "1"})
        self.assertEqual((completo.status_code, ligero.status_code), (200, 200), (completo.data, ligero.data))
        esperado = []
        for fila in completo.json():
            lineas = fila.pop(self.LINEAS)
            esperado.append({**fila, "num_partidas": len(lineas)})
        self.assertEqual(ligero.json(), esperado)
        return [f["id"] for f in esperado], ligero.json()

    def _estable(self, data):
        """``data`` sin los campos de ``VOLATILES``, también en las partidas."""
        if isinstance(data, list):
            return [self._estable(d) for d in data]
        if isinstance(data, dict):
            return {k: self._estable(v) for k, v in data.items() if k not in self.VOLATILES}
        return data

    def _assert_misma_respuesta(self, normal, con_ligero, estatus=200):
        self.assertEqual((normal.status_code, con_ligero.status_code), (estatus, estatus),
                         (normal.content[:300], con_ligero.content[:300]))
        self.assertEqual(self._estable(con_ligero.json()), self._estable(normal.json()))
        self.assertIn(self.LINEAS, con_ligero.json())
        self.assertNotIn("num_partidas", con_ligero.json())

    def test_solo_cambia_las_partidas_por_num_partidas(self):
        ids, filas = self._listas()
        self.assertEqual(ids, [self.vacia.pk, self.con_tres.pk, self.con_una.pk])
        # 0, varias y 1, sin duplicar facturas; entero también en cero.
        self.assertEqual([f["num_partidas"] for f in filas], [0, 3, 1])
        self.assertTrue(all(type(f["num_partidas"]) is int for f in filas))
        for valor in ("true", "si", "TRUE"):
            with self.subTest(valor=valor):
                self.assertEqual(self.client_a.get(FACTURAS_PROVEEDOR_URL, {"ligero": valor}).json(), filas)

    def test_sin_ligero_o_falso_responde_lo_mismo(self):
        normal = self.client_a.get(FACTURAS_PROVEEDOR_URL)
        self.assertEqual(
            {f["id"]: len(f[self.LINEAS]) for f in normal.json()},
            {self.vacia.pk: 0, self.con_tres.pk: 3, self.con_una.pk: 1},
        )
        self.assertFalse([f for f in normal.json() if "num_partidas" in f])
        for valor in ("", "0", "false", "no"):
            with self.subTest(valor=valor):
                resp = self.client_a.get(FACTURAS_PROVEEDOR_URL, {"ligero": valor})
                self.assertEqual((resp.status_code, resp.content), (200, normal.content))

    def test_valor_invalido_es_400(self):
        for client in (self.client_a, self._client(self._superusuario(None))):
            for valor in ("quizas", "2", "-1"):
                with self.subTest(valor=valor):
                    resp = client.get(FACTURAS_PROVEEDOR_URL, {"ligero": valor})
                    self.assertEqual((resp.status_code, resp.json()), (400, {"ligero": ["Debe ser true o false."]}))

    def test_el_detalle_ignora_ligero(self):
        url = f"{FACTURAS_PROVEEDOR_URL}{self.con_tres.pk}/"
        normal = self.client_a.get(url)
        self.assertEqual(len(normal.json()[self.LINEAS]), 3)
        for valor in ("1", "quizas"):
            with self.subTest(valor=valor):
                resp = self.client_a.get(url, {"ligero": valor})
                self.assertEqual((resp.status_code, resp.content), (200, normal.content))

    def test_las_escrituras_ignoran_ligero(self):
        datos = {
            "sucursal": self.sucursal.pk, "proveedor": self.proveedor.pk, "oc": self.oc.pk,
            "recepcion": self.recepcion.pk, "moneda": self.moneda.pk,
        }
        linea = {
            "oc_detalle": self.oc_detalle.pk, "recepcion_detalle": self.recepcion_detalle.pk,
            "producto": self.producto.pk, "cantidad": "1.00", "precio_unitario": "10.00",
        }
        for query in ("?ligero=1", "?ligero=quizas"):
            with self.subTest(query=query):
                altas = [
                    self.client_a.post(f"{FACTURAS_PROVEEDOR_URL}{q}", {**datos, self.LINEAS: [linea]}, format="json")
                    for q in ("", query)
                ]
                self._assert_misma_respuesta(*altas, estatus=201)
                url = f"{FACTURAS_PROVEEDOR_URL}{altas[0].json()['id']}/"
                self._assert_misma_respuesta(*[
                    self.client_a.put(f"{url}{q}", datos, format="json") for q in ("", query)])
                self._assert_misma_respuesta(*[
                    self.client_a.patch(f"{url}{q}", {"observaciones": "ok"}, format="json") for q in ("", query)])
                borrado = self.client_a.delete(f"{url}{query}")
                self.assertEqual(borrado.status_code, 204, borrado.content)

    def test_cancelar_y_ajustar_maquila_ignoran_ligero(self):
        sm = self._sm()
        for query in ("?ligero=1", "?ligero=quizas"):
            with self.subTest(query=query):
                gemelas = [self._factura(2, folio="GEMELA") for _ in range(2)]
                self._assert_misma_respuesta(*[
                    self.client_a.post(f"{FACTURAS_PROVEEDOR_URL}{fp.pk}/cancelar/{q}",
                                       {"motivo": MOTIVO_PRUEBA}, format="json")
                    for fp, q in zip(gemelas, ("", query))
                ])
                maquila = self._factura(1, oc=None, salida_maquila=sm)
                cuerpo = {"lineas": [{"id": maquila.factura_proveedor_detalles.get().pk, "precio_unitario": "12.00"}]}
                self._assert_misma_respuesta(*[
                    self.client_a.post(f"{FACTURAS_PROVEEDOR_URL}{maquila.pk}/ajustar-maquila/{q}",
                                       cuerpo, format="json")
                    for q in ("", query)
                ])

    def test_filtros_y_alias_dan_las_mismas_filas_en_el_mismo_orden(self):
        proveedor, _, oc, _, recepcion, _, sobrante = self._crear_oc_recepcion_y_factura_proveedor(
            self.empresa, self.sucursal, self.a["usuario"],
        )
        sobrante.delete()
        usd = Moneda.objects.create(codigo_iso="USD", nombre="Dólar")
        sm = self._sm()
        # Distinta a las demás en todo lo que se filtra.
        otra = self._factura(
            2, proveedor=proveedor, oc=oc, recepcion=recepcion, moneda=usd, salida_maquila=sm, folio="ZZ-9",
            estatus=FacturaProveedor.FacturaProveedorStatus.REGISTRADA, fecha_emision=date(2020, 1, 15),
            total=Decimal("5.00"),
        )
        base = [self.vacia.pk, self.con_tres.pk, self.con_una.pk]
        solo_otra = {
            "proveedor": proveedor.pk, "proveedor_id": proveedor.pk, "estatus": "Registrada", "folio": "zz",
            "moneda": usd.pk, "moneda_id": usd.pk, "oc": oc.pk, "orden_compra": oc.pk, "orden_compra_id": oc.pk,
            "recepcion": recepcion.pk, "recepcion_id": recepcion.pk, "salida_maquila": sm.pk,
            "fecha_fin": "2020-12-31", "fecha_hasta": "2020-12-31",
        }
        casos = [({k: v}, [otra.pk]) for k, v in solo_otra.items()] + [
            ({}, base + [otra.pk]),
            ({"fecha_inicio": "2026-01-01"}, base),
            ({"fecha_desde": "2026-01-01"}, base),
            ({"proveedor": self.proveedor.pk, "folio": "AA", "fecha_desde": "2026-02-01"}, base[:2]),
            ({"ordering": "fecha_emision"}, [otra.pk] + base[::-1]),
            ({"ordering": "total"}, [otra.pk, self.con_tres.pk, self.con_una.pk, self.vacia.pk]),
            ({"ordering": "-id"}, sorted(base + [otra.pk], reverse=True)),
        ]
        for params, esperado in casos:
            with self.subTest(params=params):
                self.assertEqual(self._listas(**params)[0], esperado)

    def test_ordering_no_acepta_num_partidas_ni_duplica_facturas(self):
        """``ordering`` sale de los campos del serializer: ``num_partidas`` no se suma y
        las partidas, que ya no están, tampoco. Queda el orden de omisión."""
        normal = self._listas()[1]
        for campo in ("num_partidas", "-num_partidas", self.LINEAS):
            with self.subTest(campo=campo):
                resp = self.client_a.get(FACTURAS_PROVEEDOR_URL, {"ligero": "1", "ordering": campo})
                self.assertEqual((resp.status_code, resp.json()), (200, normal))

    def test_alcance_por_empresa(self):
        ajena = self._crear_oc_recepcion_y_factura_proveedor(
            self.b["empresa"], self.b["sucursal"], self.b["usuario"],
        )[-1]
        propias = [self.vacia.pk, self.con_tres.pk, self.con_una.pk]
        for nombre, usuario, esperado in (
            ("usuario de A", self.a["usuario"], propias),
            ("usuario de B", self.b["usuario"], [ajena.pk]),
            ("superusuario en A", self._superusuario(self.empresa), propias),
            ("superusuario en B", self._superusuario(self.b["empresa"]), [ajena.pk]),
            ("superusuario sin empresa", self._superusuario(None), []),
        ):
            with self.subTest(nombre=nombre):
                self.assertEqual(self._listas(self._client(usuario))[0], esperado)

    def test_sin_empresa_no_ve_facturas(self):
        from seguridad.models import UsuarioPermiso

        admin = Usuario.objects.create(username="ec1015@x.test", email="ec1015@x.test", is_admin_empresa=True)
        normal = self.a["usuario"]
        Usuario.objects.filter(pk=normal.pk).update(empresa=None)
        # Con el permiso global: uno por empresa deja de contar al quitarle la empresa (403).
        UsuarioPermiso.objects.filter(usuario=normal, permiso__clave="R-CONTABILIDAD").update(empresa=None)
        for nombre, usuario in (("admin", admin), ("normal", Usuario.objects.get(pk=normal.pk))):
            with self.subTest(nombre=nombre):
                self.assertEqual(self._listas(self._client(usuario)), ([], []))

    def test_consultas(self):
        """Una consulta menos que el listado completo, sin leer partidas ni productos,
        sin el PDF y sin crecer con las filas."""
        FacturaProveedor.objects.filter(pk=self.con_una.pk).update(pdf_adjunto=b"%PDF-1.4")
        url = f"{FACTURAS_PROVEEDOR_URL}?ligero=1"
        self.client_a.get(url)  # calienta lo que se guarda en el usuario autenticado
        _, completo = self._consultas(self.client_a, FACTURAS_PROVEEDOR_URL)
        _, pocas = self._consultas(self.client_a, url)
        self.assertEqual(pocas, completo - 1)
        for n in range(4):
            self._factura(n)
            # Con quién canceló y SM propios: en ``null``, perder esos JOIN no se notaría.
            correo = f"ec1015-cancela-{n}@acme.test"
            self._factura(
                n, salida_maquila=self._sm(), estatus=FacturaProveedor.FacturaProveedorStatus.CANCELADA,
                cancelado_por=Usuario.objects.create(username=correo, email=correo, empresa=self.empresa),
            )
        _, completo_muchas = self._consultas(self.client_a, FACTURAS_PROVEEDOR_URL)
        self.assertEqual(completo_muchas, completo)
        with CaptureQueriesContext(connection) as ctx:
            resp = self.client_a.get(url)
        self.assertEqual((len(resp.json()), len(ctx)), (11, pocas))
        self.assertEqual(len({f["cancelado_por_nombre"] for f in resp.json()} - {None}), 4)
        self.assertEqual(len({f["salida_maquila_folio"] for f in resp.json()} - {None}), 4)
        sqls = [q["sql"] for q in ctx]
        # Las partidas solo se cuentan, dentro de la consulta de facturas.
        con_partidas = [s for s in sqls if '"factura_proveedor_detalle"' in s]
        self.assertEqual(len(con_partidas), 1, con_partidas)
        self.assertIn('FROM "facturas_proveedor"', con_partidas[0])
        self.assertNotIn('"cantidad"', con_partidas[0])
        self.assertFalse([s for s in sqls if f'"{Producto._meta.db_table}"' in s])
        self.assertFalse([s for s in sqls if '"pdf_adjunto",' in s])
        self.assertTrue(next(f for f in resp.json() if f["id"] == self.con_una.pk)["tiene_pdf_adjunto"])

    def test_openapi_documenta_ligero_solo_en_el_listado(self):
        esquema = SchemaGenerator().get_schema(request=None, public=True)
        rutas, componentes = esquema["paths"], esquema["components"]["schemas"]

        def parametros(ruta, metodo):
            return {p["name"]: p for p in rutas[ruta][metodo].get("parameters", [])}

        def componente(ref):
            return componentes[ref["$ref"].rsplit("/", 1)[-1]]

        ligero = parametros(FACTURAS_PROVEEDOR_URL, "get")["ligero"]
        self.assertEqual((ligero["in"], ligero["schema"]["type"]), ("query", "boolean"))
        self.assertFalse(ligero.get("required", False))
        self.assertNotIn("ligero", parametros(FACTURAS_PROVEEDOR_URL, "post"))
        self.assertNotIn("ligero", parametros(f"{FACTURAS_PROVEEDOR_URL}{{id}}/", "get"))

        # La respuesta son filas completas o ligeras, cada una como arreglo (sin ``limit``)
        # o como página ``{count, next, previous, results}`` (con ``limit``, EC-1025).
        respuesta = rutas[FACTURAS_PROVEEDOR_URL]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
        formas = componente(respuesta)["oneOf"]
        arreglos = [f for f in formas if f.get("type") == "array"]
        paginas = [componente(f) for f in formas if "$ref" in f]
        self.assertEqual((len(arreglos), len(paginas)), (2, 2))
        completa, ligera = (componente(f["items"])["properties"] for f in arreglos)
        self.assertEqual(set(completa) - set(ligera), {self.LINEAS})
        self.assertEqual(set(ligera) - set(completa), {"num_partidas"})
        self.assertEqual(ligera["num_partidas"]["type"], "integer")
        for pagina, filas in zip(paginas, arreglos):
            self.assertEqual(set(pagina["properties"]), {"count", "next", "previous", "results"})
            self.assertEqual(pagina["properties"]["results"], filas)


class LineasCobroPagoEC1005Tests(FinanzasBase):
    """#1553: datos de la factura de cada línea solo si es de la empresa del documento;
    #1556: la misma CxC/CxP no se repite en un borrador."""

    def setUp(self):
        self.client_a = self._client(self.a["usuario"])
        self.cuenta = self._crear_cuenta_bancaria(self.a["empresa"])

    def _cxc(self, folio, factura_empresa=None):
        tenant = factura_empresa or self.a
        factura = Factura.objects.create(
            empresa=tenant["empresa"], sucursal=tenant["sucursal"], cliente=tenant["cliente"],
            moneda=self.moneda, folio=folio, total=Decimal("100.00"),
        )
        return CuentaPorCobrar.objects.create(
            empresa=self.a["empresa"], cliente=self.a["cliente"], factura=factura,
            total=Decimal("100.00"), saldo=Decimal("100.00"),
        )

    def _cxp(self, tenant=None):
        tenant = tenant or self.a
        proveedor, *_, factura_proveedor = self._crear_oc_recepcion_y_factura_proveedor(
            tenant["empresa"], tenant["sucursal"], tenant["usuario"])
        return CuentaPorPagar.objects.create(
            empresa=self.a["empresa"], proveedor=proveedor, factura_proveedor=factura_proveedor,
            total=Decimal("100.00"), saldo=Decimal("100.00"),
        )

    @staticmethod
    def _filas(data):
        return data["results"] if isinstance(data, dict) and "results" in data else data

    # -- #1553 ----------------------------------------------------------------

    def test_cobro_no_muestra_la_factura_de_otra_empresa(self):
        # Admin de empresa: sin acotar por sucursal, ve el cobro aunque la factura sea ajena.
        self.a["usuario"].is_admin_empresa = True
        self.a["usuario"].save(update_fields=["is_admin_empresa"])
        propia, ajena = self._cxc("F-PROPIA"), self._cxc("F-AJENA", factura_empresa=self.b)
        cobro = Cobro.objects.create(
            empresa=self.a["empresa"], cliente=self.a["cliente"], cuenta_bancaria=self.cuenta,
            sucursal=self.a["sucursal"], total_cobrado=Decimal("20.00"))
        for cxc in (propia, ajena):
            CobroDetalle.objects.create(cobro=cobro, cxc=cxc, importe_aplicado=Decimal("10.00"))

        detalle = self.client_a.get(f"{COBROS_URL}{cobro.pk}/").data
        listado = self._filas(self.client_a.get(COBROS_URL).data)[0]

        for fuente, data in (("detalle", detalle), ("listado", listado)):
            with self.subTest(fuente):
                por_cxc = {l["cxc"]: l for l in data["cobro_detalles"]}
                self.assertEqual((por_cxc[propia.pk]["factura_id"], por_cxc[propia.pk]["factura_folio"]),
                                 (propia.factura_id, "F-PROPIA"))
                self.assertEqual((por_cxc[ajena.pk]["factura_id"], por_cxc[ajena.pk]["factura_folio"]), (None, None))

    def test_pago_no_muestra_la_factura_de_proveedor_de_otra_empresa(self):
        propia, ajena = self._cxp(), self._cxp(self.b)
        CuentaPorPagar.objects.filter(pk=ajena.pk).update(proveedor=propia.proveedor)
        pago = Pago.objects.create(
            empresa=self.a["empresa"], proveedor=propia.proveedor, cuenta_bancaria=self.cuenta,
            total_pagado=Decimal("20.00"))
        for cxp in (propia, ajena):
            PagoDetalle.objects.create(pago=pago, cxp=cxp, importe_aplicado=Decimal("10.00"))

        data = self.client_a.get(f"{PAGOS_URL}{pago.pk}/").data

        por_cxp = {l["cxp"]: l for l in data["pago_detalles"]}
        self.assertEqual(por_cxp[propia.pk]["factura_proveedor_folio"], propia.factura_proveedor.folio)
        self.assertIsNone(por_cxp[ajena.pk]["factura_proveedor_folio"])

    def test_listado_de_cobros_sin_consultas_por_linea(self):
        def consultas():
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self.client_a.get(COBROS_URL).status_code, 200)
            return len(ctx)

        def cobro(n):
            c = Cobro.objects.create(empresa=self.a["empresa"], cliente=self.a["cliente"], sucursal=self.a["sucursal"],
                                     cuenta_bancaria=self.cuenta, total_cobrado=Decimal("10.00") * n)
            for i in range(n):
                CobroDetalle.objects.create(cobro=c, cxc=self._cxc(f"F-{c.pk}-{i}"), importe_aplicado=Decimal("10.00"))

        self.client_a.get(COBROS_URL)  # calienta sesión y permisos
        cobro(1)
        pocas = consultas()
        for _ in range(4):
            cobro(3)
        self.assertEqual(pocas, consultas())

    # -- #1556 ----------------------------------------------------------------

    def _post_cobro(self, cxcs):
        return self.client_a.post(COBROS_URL, {
            "cliente": self.a["cliente"].pk, "cuenta_bancaria": self.cuenta.pk, "estatus": "Borrador",
            "total_cobrado": str(Decimal("10.00") * len(cxcs)),
            "cobro_detalles": [{"cxc": c.pk, "importe_aplicado": "10.00"} for c in cxcs],
        }, format="json")

    def test_borrador_de_cobro_con_cxc_repetida_responde_400(self):
        cxc = self._cxc("F-1")
        resp = self._post_cobro([cxc, cxc])
        self.assertEqual(resp.status_code, 400, resp.data)
        # Por el folio de la factura (#1623), con el texto del servicio (#1625).
        self.assertEqual(resp.data["cobro_detalles"], ["La CxC de la factura F-1 aparece más de una vez en el cobro."])
        self.assertFalse(Cobro.objects.exists())

    def test_patch_con_cxc_repetida_conserva_las_lineas(self):
        uno, dos = self._cxc("F-1"), self._cxc("F-2")
        creado = self._post_cobro([uno, dos])
        self.assertEqual(creado.status_code, 201, creado.data)

        resp = self.client_a.patch(f"{COBROS_URL}{creado.data['id']}/", {
            "cobro_detalles": [{"cxc": uno.pk, "importe_aplicado": "10.00"}] * 2,
        }, format="json")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("cobro_detalles", resp.data)
        lineas = CobroDetalle.objects.filter(cobro_id=creado.data["id"]).values_list("cxc_id", flat=True)
        self.assertEqual(sorted(lineas), sorted([uno.pk, dos.pk]))

    def test_borrador_de_pago_con_cxp_repetida_responde_400(self):
        cxp = self._cxp()
        resp = self.client_a.post(PAGOS_URL, {
            "proveedor": cxp.proveedor_id, "cuenta_bancaria": self.cuenta.pk, "estatus": "Borrador",
            "total_pagado": "20.00",
            "pago_detalles": [{"cxp": cxp.pk, "importe_aplicado": "10.00"}] * 2,
        }, format="json")
        self.assertEqual(resp.status_code, 400, resp.data)
        # Factura sin folio: el id de la CxP de respaldo (#1623).
        self.assertEqual(resp.data["pago_detalles"], [f"La CxP {cxp.pk} aparece más de una vez en el pago."])
        self.assertFalse(Pago.objects.exists())


class CobroDatosPdfTests(DatosPdfBase):
    """Cobro: id y folio de la factura de cada línea (vía su CxC), sin saldo."""

    def setUp(self):
        self.client_a = self._client(self.a["usuario"])
        self.cuenta = self._crear_cuenta_bancaria(self.a["empresa"])

    def _cxc(self, folio):
        factura = Factura.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], cliente=self.a["cliente"],
            moneda=self.moneda, folio=folio, total=Decimal("100.00"),
        )
        return CuentaPorCobrar.objects.create(
            empresa=self.a["empresa"], cliente=self.a["cliente"], factura=factura,
            total=Decimal("100.00"), saldo=Decimal("100.00"),
        )

    def _cobro(self, lineas):
        cobro = Cobro.objects.create(
            empresa=self.a["empresa"], cliente=self.a["cliente"], cuenta_bancaria=self.cuenta,
            sucursal=self.a["sucursal"], total_cobrado=Decimal("10.00") * lineas,
        )
        for i in range(lineas):
            CobroDetalle.objects.create(cobro=cobro, cxc=self._cxc(f"A-{cobro.pk}-{i}"), importe_aplicado=Decimal("10.00"))
        return cobro

    def test_detalle_y_listado_traen_id_y_folio_de_la_factura(self):
        cobro = self._cobro(2)
        esperado = sorted(
            (d.cxc.factura_id, d.cxc.factura.folio) for d in cobro.cobro_detalles.select_related("cxc__factura")
        )
        detalle = self.client_a.get(f"{COBROS_URL}{cobro.pk}/").data
        listado = {c["id"]: c for c in self._filas(self.client_a.get(COBROS_URL).data)}
        for fuente, data in (("detalle", detalle), ("listado", listado[cobro.pk])):
            with self.subTest(fuente=fuente):
                lineas = data["cobro_detalles"]
                self.assertEqual(sorted((l["factura_id"], l["factura_folio"]) for l in lineas), esperado)
                self.assertTrue(all("saldo" not in l for l in lineas))

    def test_consultas_constantes(self):
        pocas = self._cobro(1)
        _, retrieve_pocas = self._consultas(self.client_a, f"{COBROS_URL}{pocas.pk}/")
        _, list_pocas = self._consultas(self.client_a, COBROS_URL)
        muchas = self._cobro(4)
        for _ in range(3):
            self._cobro(2)
        _, retrieve_muchas = self._consultas(self.client_a, f"{COBROS_URL}{muchas.pk}/")
        resp, list_muchas = self._consultas(self.client_a, COBROS_URL)
        self.assertEqual(len(self._filas(resp.data)), 5)
        self.assertEqual(retrieve_muchas, retrieve_pocas)
        self.assertEqual(list_muchas, list_pocas)


class NotaCreditoDatosPdfTests(DatosPdfBase):
    """Nota de crédito: moneda, tipo de cambio y UUID de su factura; producto y talla por línea."""

    def setUp(self):
        from ventas.models import PedidoServicioExtra

        self.client_a = self._client(self.a["usuario"])
        self.servicio = PedidoServicioExtra.objects.create(pedido=self.a["pedido"], nombre="Flete", monto=Decimal("50"))

    def _factura(self, folio, moneda=None, tipo_cambio=None, uuid=None):
        factura = Factura.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], cliente=self.a["cliente"],
            pedido=self.a["pedido"], moneda=moneda or self.moneda, folio=folio,
            tipo_cambio=tipo_cambio, cfdi_uuid=uuid,
        )
        pieza = FacturaDetalle.objects.create(
            factura=factura, pedido_detalle=self.a["detalle"], pedido_detalle_talla=self.a["talla_pedido"],
            producto=self.a["producto"], cantidad=Decimal("2"), precio_unitario=Decimal("100.00"),
        )
        servicio = FacturaDetalle.objects.create(
            factura=factura, pedido_servicio_extra=self.servicio, cantidad=Decimal("1"),
            precio_unitario=Decimal("50.00"),
        )
        return factura, pieza, servicio

    def _nota(self, factura, renglones):
        nota = NotaCredito.objects.create(factura=factura, cliente=self.a["cliente"], folio=f"NC-{factura.folio}")
        for renglon in renglones:
            NotaCreditoDetalle.objects.create(
                nota_credito=nota, factura_detalle=renglon, cantidad=Decimal("1"), precio_unitario=Decimal("10.00"),
            )
        return nota

    def test_detalle_y_listado_traen_moneda_tipo_cambio_uuid_y_lineas(self):
        usd = Moneda.objects.create(codigo_iso="USD", nombre="Dólar")
        factura, pieza, servicio = self._factura(
            "F-USD", moneda=usd, tipo_cambio=Decimal("17.25"), uuid="11111111-2222-3333-4444-555555555555",
        )
        nota = self._nota(factura, [pieza, servicio])
        detalle = self.client_a.get(f"{NOTAS_CREDITO_URL}{nota.pk}/").data
        listado = {n["id"]: n for n in self._filas(self.client_a.get(NOTAS_CREDITO_URL).data)}
        for fuente, data in (("detalle", detalle), ("listado", listado[nota.pk])):
            with self.subTest(fuente=fuente):
                self.assertEqual(data["moneda"], usd.pk)
                self.assertEqual(data["moneda_nombre"], "USD")
                self.assertEqual(data["tipo_cambio"], "17.250000")
                self.assertEqual(data["factura_uuid"], "11111111-2222-3333-4444-555555555555")
                self.assertEqual(data["factura_folio"], "F-USD")
                lineas = {l["factura_detalle"]: l for l in data["nota_credito_detalles"]}
                self.assertEqual(
                    (lineas[pieza.pk]["producto_nombre"], lineas[pieza.pk]["talla_nombre"]), ("Prod acme", "M"),
                )
                self.assertEqual(
                    (lineas[servicio.pk]["producto_nombre"], lineas[servicio.pk]["talla_nombre"]), ("Flete", None),
                )

    def test_tipo_cambio_uno_en_mxn_y_null_sin_capturar(self):
        mxn, _, _ = self._factura("F-MXN")
        usd_sin_tc, _, _ = self._factura("F-USD-SIN", moneda=Moneda.objects.create(codigo_iso="USD", nombre="Dólar"))
        for factura, esperado in ((mxn, "1.000000"), (usd_sin_tc, None)):
            nota = self._nota(factura, [])
            data = self.client_a.get(f"{NOTAS_CREDITO_URL}{nota.pk}/").data
            with self.subTest(factura=factura.folio):
                self.assertEqual(data["tipo_cambio"], esperado)
                self.assertIsNone(data["factura_uuid"])

    def test_consultas_constantes(self):
        factura, pieza, servicio = self._factura("F-1")
        pocas = self._nota(factura, [pieza])
        _, retrieve_pocas = self._consultas(self.client_a, f"{NOTAS_CREDITO_URL}{pocas.pk}/")
        _, list_pocas = self._consultas(self.client_a, NOTAS_CREDITO_URL)
        muchas = self._nota(factura, [pieza, servicio, pieza, servicio])
        for n in range(2, 5):
            otra, p, s = self._factura(f"F-{n}")
            self._nota(otra, [p, s])
        _, retrieve_muchas = self._consultas(self.client_a, f"{NOTAS_CREDITO_URL}{muchas.pk}/")
        resp, list_muchas = self._consultas(self.client_a, NOTAS_CREDITO_URL)
        self.assertEqual(len(self._filas(resp.data)), 5)
        self.assertEqual(retrieve_muchas, retrieve_pocas)
        self.assertEqual(list_muchas, list_pocas)


class FacturaDatosFiscalesPdfTests(DatosPdfBase):
    """Factura de cliente: receptor fiscal y forma/método/uso de CFDI en el detalle,
    con la misma regla que ``desglose/`` (``FacturaService.datos_fiscales``)."""

    CAMPOS_PAGO = ("forma_pago", "forma_pago_nombre", "metodo_pago", "metodo_pago_nombre", "uso_cfdi", "uso_cfdi_nombre")

    def setUp(self):
        from nucleo.models import SatUsoCfdi

        self.client_a = self._client(self.a["usuario"])
        self.uso_cliente = SatUsoCfdi.objects.create(codigo="G01", descripcion="Adquisición de mercancías")
        Cliente.objects.filter(pk=self.a["cliente"].pk).update(
            sat_uso_cfdi=self.uso_cliente, sat_regimen_fiscal=self.sat_regimen_fiscal,
            razon_social="ACME SA", rfc="AAA010101AAA", codigo_postal="64000",
        )

    def _factura(self, pedido="propio", folio="F-1", renglones=1):
        factura = Factura.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], cliente=self.a["cliente"],
            pedido=self.a["pedido"] if pedido == "propio" else pedido, moneda=self.moneda, folio=folio,
        )
        for i in range(renglones):
            FacturaDetalle.objects.create(
                factura=factura, pedido_detalle=self.a["detalle"], pedido_detalle_talla=self.a["talla_pedido"],
                producto=self.a["producto"], cantidad=Decimal("1"), precio_unitario=Decimal("100.00"),
            )
        return factura

    def _detalle(self, factura):
        resp = self.client_a.get(f"{FACTURAS_URL}{factura.pk}/")
        self.assertEqual(resp.status_code, 200, resp.data)
        return resp.data

    def _desglose(self, factura):
        resp = self.client_a.get(f"{FACTURAS_URL}{factura.pk}/desglose/")
        self.assertEqual(resp.status_code, 200, resp.data)
        return resp.data

    def test_detalle_trae_receptor_y_datos_de_pago_del_pedido(self):
        factura = self._factura()
        data = self._detalle(factura)
        self.assertEqual(data["receptor"], self._desglose(factura)["receptor"])
        self.assertEqual(data["receptor"]["rfc"], "AAA010101AAA")
        self.assertEqual(data["receptor"]["regimen_fiscal"], {"codigo": "601", "descripcion": "General de Ley"})
        self.assertEqual(
            {c: data[c] for c in self.CAMPOS_PAGO},
            {
                "forma_pago": "03", "forma_pago_nombre": "03 - TRANSFERENCIA",
                "metodo_pago": "PUE", "metodo_pago_nombre": "PUE - PAGO EN UNA SOLA EXHIBICIÓN",
                "uso_cfdi": "G03", "uso_cfdi_nombre": "G03 - GASTOS EN GENERAL (OTROS)",
            },
        )
        desglose = self._desglose(factura)["pedido"]
        self.assertEqual({c: desglose[c] for c in self.CAMPOS_PAGO}, {c: data[c] for c in self.CAMPOS_PAGO})

    def test_uso_cfdi_cae_al_del_cliente_si_el_pedido_no_trae(self):
        Pedido.objects.filter(pk=self.a["pedido"].pk).update(uso_cfdi="")
        factura = self._factura()
        esperado = ("G01", "G01 - ADQUISICIÓN DE MERCANCIAS")
        data = self._detalle(factura)
        self.assertEqual((data["uso_cfdi"], data["uso_cfdi_nombre"]), esperado)
        desglose = self._desglose(factura)["pedido"]
        self.assertEqual((desglose["uso_cfdi"], desglose["uso_cfdi_nombre"]), esperado)

    def test_uso_cfdi_del_cliente_fuera_de_las_opciones_del_pedido_usa_la_descripcion_sat(self):
        from finanzas.services.factura_service import FacturaService
        from nucleo.models import SatUsoCfdi

        Cliente.objects.filter(pk=self.a["cliente"].pk).update(
            sat_uso_cfdi=SatUsoCfdi.objects.create(codigo="ZZZ", descripcion="Uso raro"),
        )
        factura = Factura.objects.select_related("cliente__sat_uso_cfdi").get(pk=self._factura(pedido=None).pk)
        _, pago = FacturaService.datos_fiscales(factura, None)
        self.assertEqual((pago["uso_cfdi"], pago["uso_cfdi_nombre"]), ("ZZZ", "Uso raro"))

    def test_sin_pedido_no_hay_forma_ni_metodo_y_el_uso_es_el_del_cliente(self):
        factura = self._factura(pedido=None, renglones=0)
        data = self._detalle(factura)
        self.assertEqual(
            {c: data[c] for c in self.CAMPOS_PAGO},
            {
                "forma_pago": None, "forma_pago_nombre": None, "metodo_pago": None, "metodo_pago_nombre": None,
                "uso_cfdi": "G01", "uso_cfdi_nombre": "G01 - ADQUISICIÓN DE MERCANCIAS",
            },
        )
        self.assertEqual(data["receptor"]["razon_social"], "ACME SA")
        self.assertIsNone(self._desglose(factura)["pedido"])

    def test_sin_uso_en_pedido_ni_cliente_es_cadena_vacia(self):
        # Como ``desglose/`` antes de EC-904 (el ``uso_cfdi`` vacío del pedido), no ``null``.
        Pedido.objects.filter(pk=self.a["pedido"].pk).update(uso_cfdi="")
        Cliente.objects.filter(pk=self.a["cliente"].pk).update(sat_uso_cfdi=None)
        factura = self._factura()
        data = self._detalle(factura)
        desglose = self._desglose(factura)["pedido"]
        for fuente, datos in (("detalle", data), ("desglose", desglose)):
            with self.subTest(fuente=fuente):
                self.assertEqual((datos["uso_cfdi"], datos["uso_cfdi_nombre"]), ("", ""))

    def test_recorta_espacios_como_el_timbrado(self):
        Pedido.objects.filter(pk=self.a["pedido"].pk).update(
            uso_cfdi=" G03 ", cliente_rfc="BB010101BBB ", cliente_razon_social=" Pedido SA ",
            cliente_codigo_postal=" 64100",
        )
        factura = self._factura()
        esperado = {"rfc": "BB010101BBB", "razon_social": "Pedido SA", "codigo_postal": "64100"}
        data, desglose = self._detalle(factura), self._desglose(factura)
        for fuente, receptor, pago in (("detalle", data["receptor"], data), ("desglose", desglose["receptor"], desglose["pedido"])):
            with self.subTest(fuente=fuente):
                self.assertEqual({k: receptor[k] for k in esperado}, esperado)
                self.assertEqual(
                    (pago["uso_cfdi"], pago["uso_cfdi_nombre"]), ("G03", "G03 - GASTOS EN GENERAL (OTROS)"),
                )

    def test_mismo_receptor_que_el_timbrado(self):
        from finanzas.services.facturama.cfdi_payload import _receptor

        for uso_pedido in ("G03", ""):
            with self.subTest(uso_pedido=uso_pedido):
                Pedido.objects.filter(pk=self.a["pedido"].pk).update(uso_cfdi=uso_pedido, cliente_rfc=" aaa010101aaa")
                factura = Factura.objects.get(pk=self._factura(folio=f"F-{uso_pedido or 'X'}").pk)
                timbrado = _receptor(factura, {})
                data = self._detalle(factura)
                self.assertEqual(data["uso_cfdi"], timbrado["CfdiUse"])
                self.assertEqual(data["receptor"]["rfc"].upper(), timbrado["Rfc"])
                self.assertEqual(data["receptor"]["razon_social"], timbrado["Name"])
                self.assertEqual(data["receptor"]["codigo_postal"], timbrado["TaxZipCode"])
                self.assertEqual(data["receptor"]["regimen_fiscal"]["codigo"], timbrado["FiscalRegime"])

    def test_pedido_de_otra_empresa_no_se_lee(self):
        from finanzas.services.factura_service import FacturaService

        Pedido.objects.filter(pk=self.b["pedido"].pk).update(
            cliente_rfc="BBB010101BBB", cliente_razon_social="Ajena SA", uso_cfdi="I01",
        )
        factura = self._factura(pedido=self.b["pedido"], renglones=0)
        self.assertIsNone(FacturaService.pedido_de_la_factura(factura))
        data = self._detalle(factura)
        self.assertEqual(data["receptor"]["rfc"], "AAA010101AAA")
        self.assertEqual(data["receptor"]["razon_social"], "ACME SA")
        self.assertIsNone(data["forma_pago"])
        self.assertEqual(data["uso_cfdi"], "G01")
        self.assertIsNone(self._desglose(factura)["pedido"])

    def test_solo_el_detalle_cambia(self):
        factura = self._factura()
        CuentaPorCobrar.objects.create(
            empresa=self.a["empresa"], cliente=self.a["cliente"], factura=factura,
            total=Decimal("116.00"), saldo=Decimal("116.00"),
        )
        listado = {f["id"]: f for f in self._filas(self.client_a.get(FACTURAS_URL).data)}
        cxc = self._filas(self.client_a.get(CXC_URL).data)[0]
        anidada = self.client_a.get(f"{CXC_URL}{cxc['id']}/").data["factura"]
        for fuente, data in (("listado", listado[factura.pk]), ("cxc", anidada)):
            with self.subTest(fuente=fuente):
                self.assertNotIn("receptor", data)
                self.assertNotIn("uso_cfdi", data)

    def test_consultas_constantes_en_el_detalle(self):
        pocos = self._factura(folio="F-1", renglones=1)
        _, con_pocos = self._consultas(self.client_a, f"{FACTURAS_URL}{pocos.pk}/")
        muchos = self._factura(folio="F-2", renglones=6)
        _, con_muchos = self._consultas(self.client_a, f"{FACTURAS_URL}{muchos.pk}/")
        self.assertEqual(con_muchos, con_pocos)


class RespuestasDeEscrituraSinCamposPdfTests(DatosPdfBase):
    """EC-904: los campos del PDF viven solo en list/retrieve. Create, update y las
    acciones (``cancelar``, ``contabilizar``, ``timbrar``, ``timbrar-rep``,
    ``cancelar-rep``, ``conciliar-cfdi``) responden con la forma de siempre y su
    serialización no crece con las líneas (después de mutar, el frontend relee el
    detalle).

    Las consultas se cuentan solo dentro de ``to_representation`` del serializer de
    la respuesta: el trabajo del servicio sí crece con las líneas (inserta o revierte
    cada una) y no es lo que se mide. Las llamadas a Facturama se simulan en el
    servicio de timbrado: aquí solo importa cómo se serializa la respuesta.
    """

    # Campos del PDF por documento: (cabecera, línea).
    NUEVOS = {
        "poliza": (set(), {"cuenta_contable_codigo", "cuenta_contable_nombre"}),
        "pago": ({"moneda", "moneda_nombre"}, {"factura_proveedor_folio"}),
        "cobro": (set(), {"factura_id", "factura_folio"}),
        "nota": ({"moneda", "moneda_nombre", "tipo_cambio", "factura_uuid"}, {"producto_nombre", "talla_nombre"}),
        "factura_proveedor": (set(), {"producto_nombre", "producto_codigo"}),
    }

    def setUp(self):
        self.client_a = self._client(self.a["usuario"])

    def _serializado(self, serializer_cls, llamar):
        """Respuesta de ``llamar()`` y consultas hechas al serializar con ``serializer_cls``."""
        original = serializer_cls.to_representation
        consultas = []

        def espia(serializer, instance):
            with CaptureQueriesContext(connection) as ctx:
                data = original(serializer, instance)
            consultas.append(len(ctx))
            return data

        with patch.object(serializer_cls, "to_representation", espia):
            resp = llamar()
        self.assertIn(resp.status_code, (200, 201), getattr(resp, "data", resp))
        self.assertTrue(consultas, "la respuesta no pasó por el serializer esperado")
        return resp, sum(consultas)

    def _comparar(self, doc, serializer_cls, campo_lineas, escenario, acciones):
        """``escenario(n)`` arma el documento con ``n`` líneas; cada acción es
        ``(nombre, llamar(documento) -> respuesta, extraer(data) -> dict)``. Con 1 y
        con 4 líneas: sin campos del PDF y las mismas consultas al serializar."""
        from finanzas.api import serializers as s

        cls = getattr(s, serializer_cls)
        cabecera, linea = self.NUEVOS[doc]
        conteos = {}
        for n in (1, 4):
            documento = escenario(n)
            for nombre, llamar, extraer in acciones:
                resp, consultas = self._serializado(cls, lambda: llamar(documento))
                data = extraer(resp.data)
                lineas = data[campo_lineas]
                with self.subTest(doc=doc, accion=nombre, lineas=n):
                    self.assertFalse(cabecera & set(data), data)
                    for renglon in lineas:
                        self.assertFalse(linea & set(renglon), renglon)
                if n == 1:
                    conteos[nombre] = (consultas, len(lineas))
                    continue
                with self.subTest(doc=doc, accion=nombre, consultas="constantes"):
                    self.assertEqual(len(lineas), conteos[nombre][1] * 4)
                    self.assertEqual(consultas, conteos[nombre][0], f"{doc} {nombre}")

    # -- póliza ----------------------------------------------------------------

    def test_poliza(self):
        cargo, abono, centro_costo = self._crear_cuentas_contables(self.a["empresa"])

        def escenario(n):
            lineas = []
            for _ in range(n):
                lineas += [
                    {"cuenta_contable": cargo.pk, "cargo": "10.00", "abono": "0.00"},
                    {"cuenta_contable": abono.pk, "cargo": "0.00", "abono": "10.00"},
                ]
            return {"lineas": lineas, "id": None}

        def crear(doc):
            resp = self.client_a.post(POLIZAS_URL, {
                "sucursal": self.a["sucursal"].pk, "centro_costo": centro_costo.pk,
                "tipo": Poliza.PolizaTipo.DIARIO.value, "poliza_detalles": doc["lineas"],
            }, format="json")
            doc["id"] = resp.data["id"]
            return resp

        self._comparar("poliza", "PolizaSerializer", "poliza_detalles", escenario, [
            ("create", crear, lambda d: d),
            ("update", lambda doc: self.client_a.patch(
                f"{POLIZAS_URL}{doc['id']}/", {"concepto": "otro"}, format="json"), lambda d: d),
            ("contabilizar", lambda doc: self.client_a.post(f"{POLIZAS_URL}{doc['id']}/contabilizar/"), lambda d: d),
            ("cancelar", lambda doc: self.client_a.post(f"{POLIZAS_URL}{doc['id']}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json"), lambda d: d),
        ])

    # -- cobro -----------------------------------------------------------------

    def test_cobro(self):
        cuenta = self._crear_cuenta_bancaria(self.a["empresa"])

        def escenario(n):
            cxcs = []
            for i in range(n):
                factura = Factura.objects.create(
                    empresa=self.a["empresa"], sucursal=self.a["sucursal"], cliente=self.a["cliente"],
                    moneda=self.moneda, folio=f"A-{n}-{i}",
                )
                cxcs.append(CuentaPorCobrar.objects.create(
                    empresa=self.a["empresa"], cliente=self.a["cliente"], factura=factura,
                    total=Decimal("100.00"), saldo=Decimal("100.00"),
                ))
            return {"cxcs": cxcs, "id": None}

        def crear(doc):
            resp = self.client_a.post(COBROS_URL, {
                "cliente": self.a["cliente"].pk, "cuenta_bancaria": cuenta.pk,
                "total_cobrado": str(Decimal("10.00") * len(doc["cxcs"])), "estatus": "Borrador",
                "cobro_detalles": [{"cxc": c.pk, "importe_aplicado": "10.00"} for c in doc["cxcs"]],
            }, format="json")
            doc["id"] = resp.data["id"]
            return resp

        def accion(url, metodo):
            def llamar(doc):
                with patch(f"finanzas.api.views.FacturaTimbradoService.{metodo}"):
                    return self.client_a.post(
                        f"{COBROS_URL}{doc['id']}/{url}/", {"motivo_sat": "02", "motivo": MOTIVO_PRUEBA}, format="json"
                    )
            return llamar

        self._comparar("cobro", "CobroSerializer", "cobro_detalles", escenario, [
            ("create", crear, lambda d: d),
            ("update", lambda doc: self.client_a.patch(
                f"{COBROS_URL}{doc['id']}/", {"estatus": "Aplicado"}, format="json"), lambda d: d),
            ("timbrar-rep", accion("timbrar-rep", "timbrar_rep"), lambda d: d),
            ("cancelar-rep", accion("cancelar-rep", "cancelar_rep"), lambda d: d),
            ("cancelar", lambda doc: self.client_a.post(f"{COBROS_URL}{doc['id']}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json"), lambda d: d),
        ])

    # -- pago ------------------------------------------------------------------

    def test_pago(self):
        cuenta = self._crear_cuenta_bancaria(self.a["empresa"])
        proveedor, _, oc, _, recepcion, _, _ = self._crear_oc_recepcion_y_factura_proveedor(
            self.a["empresa"], self.a["sucursal"], self.a["usuario"],
        )

        def escenario(n):
            cxps = []
            for i in range(n):
                fp = FacturaProveedor.objects.create(
                    empresa=self.a["empresa"], sucursal=self.a["sucursal"], proveedor=proveedor, oc=oc,
                    recepcion=recepcion, moneda=self.moneda, folio=f"FP-{n}-{i}", total=Decimal("100.00"),
                    estatus=FacturaProveedor.FacturaProveedorStatus.REGISTRADA,
                )
                cxps.append(CuentaPorPagar.objects.create(
                    empresa=self.a["empresa"], proveedor=proveedor, factura_proveedor=fp,
                    total=Decimal("100.00"), saldo=Decimal("100.00"),
                ))
            return {"cxps": cxps, "id": None}

        def crear(doc):
            resp = self.client_a.post(PAGOS_URL, {
                "proveedor": proveedor.pk, "cuenta_bancaria": cuenta.pk,
                "total_pagado": str(Decimal("10.00") * len(doc["cxps"])),
                "pago_detalles": [{"cxp": c.pk, "importe_aplicado": "10.00"} for c in doc["cxps"]],
            }, format="json")
            doc["id"] = resp.data["id"]
            return resp

        self._comparar("pago", "PagoSerializer", "pago_detalles", escenario, [
            ("create", crear, lambda d: d),
            ("update", lambda doc: self.client_a.patch(
                f"{PAGOS_URL}{doc['id']}/", {"observaciones": "otra"}, format="json"), lambda d: d),
            ("cancelar", lambda doc: self.client_a.post(f"{PAGOS_URL}{doc['id']}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json"), lambda d: d),
        ])

    # -- nota de crédito -------------------------------------------------------

    def test_nota_credito(self):
        from seguridad.models import Permiso, UsuarioPermiso

        # ``timbrar`` exige E-FIN-FACTURAS, que la base ya concede a este usuario.
        self.assertTrue(UsuarioPermiso.objects.filter(
            usuario=self.a["usuario"], permiso=Permiso.objects.get(clave="E-FIN-FACTURAS"),
        ).exists())

        def escenario(n):
            factura = Factura.objects.create(
                empresa=self.a["empresa"], sucursal=self.a["sucursal"], cliente=self.a["cliente"],
                pedido=self.a["pedido"], moneda=self.moneda, folio=f"F-NC-{n}", total=Decimal("1000.00"),
            )
            CuentaPorCobrar.objects.create(
                empresa=self.a["empresa"], cliente=self.a["cliente"], factura=factura,
                total=Decimal("1000.00"), saldo=Decimal("1000.00"),
            )
            renglones = [
                FacturaDetalle.objects.create(
                    factura=factura, pedido_detalle=self.a["detalle"], pedido_detalle_talla=self.a["talla_pedido"],
                    producto=self.a["producto"], cantidad=Decimal("1"), precio_unitario=Decimal("100.00"),
                )
                for _ in range(n)
            ]
            return {"factura": factura, "renglones": renglones, "id": None}

        def crear(doc):
            resp = self.client_a.post(NOTAS_CREDITO_URL, {
                "factura": doc["factura"].pk, "cliente": self.a["cliente"].pk,
                "estatus": NotaCredito.Estatus.EMITIDA.value, "subtotal": "10.00", "total": "10.00",
                "nota_credito_detalles": [
                    {"factura_detalle": r.pk, "cantidad": "1", "precio_unitario": "1.00"} for r in doc["renglones"]
                ],
            }, format="json")
            doc["id"] = resp.data["id"]
            return resp

        def timbrar(doc):
            with patch("finanzas.api.views.FacturaTimbradoService.timbrar_nota_credito"):
                return self.client_a.post(f"{NOTAS_CREDITO_URL}{doc['id']}/timbrar/")

        def conciliar(doc):
            with patch("finanzas.api.views.FacturaTimbradoService.conciliar_cfdi", return_value=("sin_cambio", None)):
                return self.client_a.post(f"{NOTAS_CREDITO_URL}{doc['id']}/conciliar-cfdi/")

        self._comparar("nota", "NotaCreditoSerializer", "nota_credito_detalles", escenario, [
            ("create", crear, lambda d: d),
            ("update", lambda doc: self.client_a.patch(
                f"{NOTAS_CREDITO_URL}{doc['id']}/", {"observaciones": "otra"}, format="json"), lambda d: d),
            ("timbrar", timbrar, lambda d: d),
            ("conciliar-cfdi", conciliar, lambda d: d["nota_credito"]),
            ("cancelar", lambda doc: self.client_a.post(f"{NOTAS_CREDITO_URL}{doc['id']}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json"), lambda d: d),
        ])

    # -- factura de proveedor --------------------------------------------------

    def test_factura_proveedor(self):
        proveedor, producto, oc, oc_detalle, recepcion, recepcion_detalle, _ = (
            self._crear_oc_recepcion_y_factura_proveedor(self.a["empresa"], self.a["sucursal"], self.a["usuario"])
        )

        def crear(doc):
            resp = self.client_a.post(FACTURAS_PROVEEDOR_URL, {
                "sucursal": self.a["sucursal"].pk, "proveedor": proveedor.pk, "oc": oc.pk,
                "recepcion": recepcion.pk, "moneda": self.moneda.pk,
                "factura_proveedor_detalles": [
                    {"oc_detalle": oc_detalle.pk, "recepcion_detalle": recepcion_detalle.pk,
                     "producto": producto.pk, "cantidad": "1.00", "precio_unitario": "1.00"}
                    for _ in range(doc["n"])
                ],
            }, format="json")
            doc["id"] = resp.data["id"]
            return resp

        self._comparar(
            "factura_proveedor", "FacturaProveedorSerializer", "factura_proveedor_detalles",
            lambda n: {"n": n, "id": None},
            [
                ("create", crear, lambda d: d),
                ("update", lambda doc: self.client_a.patch(
                    f"{FACTURAS_PROVEEDOR_URL}{doc['id']}/", {"observaciones": "otra"}, format="json"), lambda d: d),
            ],
        )


class SucursalCobrosPagosTests(FinanzasBase):
    """EC-874: un cobro o pago es de una sola sucursal, la de las facturas de sus líneas,
    y de ella salen su folio y su póliza. Dos sucursales de la misma empresa: MTY (serie
    COBROS ``COB``) y SLT (serie ``C2``)."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from seguridad.models import UsuarioPermiso

        empresa = cls.a["empresa"]
        cls.mty = cls.a["sucursal"]
        cls.slt = Sucursal.objects.create(empresa=empresa, codigo="SLT", nombre="SLT")
        SerieFolio.objects.create(empresa=empresa, sucursal=cls.slt, tipo_documento="COBROS", serie="C2", folio_actual=0)
        cls.solo_mty = cls.a["usuario"]  # no admin; su única sucursal es MTY (sucursal_default)

        def usuario(email, default, m2m):
            u = Usuario.objects.create(username=email, email=email, empresa=empresa, sucursal_default=default)
            u.sucursales.set(m2m)
            for up in UsuarioPermiso.objects.filter(usuario=cls.solo_mty):
                UsuarioPermiso.objects.create(usuario=u, permiso=up.permiso, tipo=up.tipo, empresa=up.empresa)
            return u

        cls.ambas = usuario("ambas@acme.test", cls.mty, [cls.mty, cls.slt])
        cls.solo_slt = usuario("slt@acme.test", cls.slt, [])
        cls.sin_default = usuario("sin-default@acme.test", None, [cls.mty])
        cls.su = Usuario.objects.create(
            username="su-874@acme.test", email="su-874@acme.test", empresa=empresa, is_superuser=True,
        )

    # -- ayudas ---------------------------------------------------------------

    def _cxc(self, sucursal, total="100.00", tenant=None):
        t = tenant or self.a
        factura = Factura.objects.create(empresa=t["empresa"], sucursal=sucursal, cliente=t["cliente"], moneda=self.moneda)
        return CuentaPorCobrar.objects.create(
            empresa=t["empresa"], cliente=t["cliente"], factura=factura, total=Decimal(total), saldo=Decimal(total),
        )

    def _cxp(self, sucursal, tenant=None):
        t = tenant or self.a
        proveedor, *_, factura = self._crear_oc_recepcion_y_factura_proveedor(t["empresa"], sucursal, t["usuario"])
        FacturaProveedor.objects.filter(pk=factura.pk).update(
            total=Decimal("50.00"), estatus=FacturaProveedor.FacturaProveedorStatus.REGISTRADA,
        )
        cxp = CuentaPorPagar.objects.create(
            empresa=t["empresa"], proveedor=proveedor, factura_proveedor=factura, total=Decimal("50.00"), saldo=Decimal("50.00"),
        )
        return proveedor, cxp

    def _cobro(self, user, cxcs, importe="10.00", **extra):
        """El cuerpo de ``buildCobroPayload`` del frontend: sin ``sucursal``."""
        cuenta = self._crear_cuenta_bancaria(self.a["empresa"])
        payload = {
            "cliente": self.a["cliente"].pk, "cuenta_bancaria": cuenta.pk,
            "metodo_pago": "Transferencia", "referencia": "SPEI",
            "total_cobrado": str(Decimal(importe) * len(cxcs)),
            "cobro_detalles": [{"cxc": c.pk, "importe_aplicado": importe, "observaciones": None} for c in cxcs],
            **extra,
        }
        return self._client(user).post(COBROS_URL, payload, format="json")

    def _borrador_vacio(self, user, **extra):
        return self._cobro(user, [], estatus="Borrador", total_cobrado="0.00", **extra)

    def _pago(self, user, cxps, **extra):
        """El cuerpo de ``buildPagoPayload`` del frontend: sin ``sucursal``."""
        cuenta = self._crear_cuenta_bancaria(self.a["empresa"])
        payload = {
            "proveedor": cxps[0][0].pk, "cuenta_bancaria": cuenta.pk, "metodo_pago": "Transferencia",
            "total_pagado": f"{50 * len(cxps)}.00", "estatus": "Aplicado",
            "pago_detalles": [{"cxp": cxp.pk, "importe_aplicado": "50.00", "observaciones": None} for _, cxp in cxps],
            **extra,
        }
        return self._client(user).post(PAGOS_URL, payload, format="json")

    def _ids(self, user, url=COBROS_URL):
        data = self._client(user).get(url).data
        return {fila["id"] for fila in (data["results"] if isinstance(data, dict) else data)}

    # -- cobros: sucursal y folio ----------------------------------------------

    def test_cobro_toma_sucursal_y_serie_de_sus_facturas(self):
        resp = self._cobro(self.ambas, [self._cxc(self.slt)])

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(
            (resp.data["sucursal"], resp.data["sucursal_nombre"], resp.data["sucursal_codigo"], resp.data["folio"]),
            (self.slt.pk, "SLT", "SLT", "C2-000001"),
        )

    def test_payload_del_frontend_en_una_sola_sucursal(self):
        cobro = self._cobro(self.solo_mty, [self._cxc(self.mty)])
        pago = self._pago(self.solo_mty, [self._cxp(self.mty)])

        self.assertEqual((cobro.status_code, cobro.data["sucursal"], cobro.data["folio"]), (201, self.mty.pk, "COB-000001"))
        self.assertEqual((pago.status_code, pago.data["sucursal"], pago.data["sucursal_codigo"]), (201, self.mty.pk, "MTY"))

    def test_cobro_con_facturas_de_dos_sucursales_400(self):
        resp = self._cobro(self.ambas, [self._cxc(self.mty), self._cxc(self.slt)])

        self.assertEqual(resp.status_code, 400, resp.data)
        # El front lee una lista de strings (#1647).
        self.assertEqual(resp.json()["sucursal"], ["Las facturas son de varias sucursales: haz un cobro por sucursal."])
        self.assertEqual(Cobro.objects.count(), 0)

    def test_sucursal_enviada_distinta_de_las_facturas_400(self):
        resp = self._cobro(self.ambas, [self._cxc(self.mty)], sucursal=self.slt.pk)

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(resp.json()["sucursal"], ["La sucursal del cobro no coincide con la de sus facturas."])
        self.assertEqual(Cobro.objects.count(), 0)

    def test_sucursal_enviada_igual_a_la_de_las_facturas(self):
        resp = self._cobro(self.ambas, [self._cxc(self.slt)], sucursal=self.slt.pk)

        self.assertEqual((resp.status_code, resp.data["sucursal"]), (201, self.slt.pk), resp.data)

    def test_borrador_sin_lineas_queda_sin_sucursal_y_lo_ve_la_empresa(self):
        resp = self._borrador_vacio(self.sin_default)  # antes: 400 "Indica la sucursal."

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertIsNone(resp.data["sucursal"])
        self.assertIsNone(resp.data["sucursal_nombre"])
        self.assertIsNone(resp.data["sucursal_codigo"])
        for user in (self.solo_mty, self.solo_slt, self.sin_default):
            with self.subTest(user=user.email):
                self.assertIn(resp.data["id"], self._ids(user))
                self.assertEqual(self._client(user).get(f"{COBROS_URL}{resp.data['id']}/").status_code, 200)

    def test_borrador_sin_lineas_ignora_la_sucursal_enviada(self):
        resp = self._borrador_vacio(self.ambas, sucursal=self.slt.pk)

        self.assertEqual((resp.status_code, resp.data["sucursal"]), (201, None), resp.data)
        self.assertIsNone(Cobro.objects.get(pk=resp.data["id"]).sucursal_id)

    def test_borrador_recalcula_la_sucursal_al_cambiar_lineas(self):
        client = self._client(self.ambas)
        cobro_id = self._cobro(self.ambas, [self._cxc(self.mty)], estatus="Borrador").data["id"]
        url = f"{COBROS_URL}{cobro_id}/"

        a_slt = client.patch(url, {"cobro_detalles": [{"cxc": self._cxc(self.slt).pk, "importe_aplicado": "10.00"}]}, format="json")
        vacio = client.patch(url, {"cobro_detalles": []}, format="json")

        self.assertEqual((a_slt.status_code, a_slt.data["sucursal"]), (200, self.slt.pk), a_slt.data)
        self.assertEqual((vacio.status_code, vacio.data["sucursal"]), (200, None), vacio.data)

    def test_borrador_vacio_luego_lineas_de_otra_sucursal_y_aplicar(self):
        """Antes: quedaba con la sucursal_default (MTY) y no se podía aplicar nunca."""
        client = self._client(self.ambas)
        cobro_id = self._borrador_vacio(self.ambas).data["id"]

        resp = client.patch(f"{COBROS_URL}{cobro_id}/", {
            "estatus": "Aplicado", "total_cobrado": "10.00",
            "cobro_detalles": [{"cxc": self._cxc(self.slt).pk, "importe_aplicado": "10.00"}],
        }, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual((resp.data["sucursal"], resp.data["folio"]), (self.slt.pk, "C2-000001"))
        self.assertIn(cobro_id, self._ids(self.solo_slt))
        self.assertNotIn(cobro_id, self._ids(self.solo_mty))

    def test_patch_con_cxc_de_una_sucursal_no_visible_400(self):
        cobro_id = self._cobro(self.solo_mty, [self._cxc(self.mty)], estatus="Borrador").data["id"]

        resp = self._client(self.solo_mty).patch(
            f"{COBROS_URL}{cobro_id}/",
            {"cobro_detalles": [{"cxc": self._cxc(self.slt).pk, "importe_aplicado": "10.00"}]},
            format="json",
        )

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("cobro_detalles", resp.data)
        cobro = Cobro.objects.get(pk=cobro_id)
        self.assertEqual((cobro.sucursal_id, cobro.cobro_detalles.get().cxc.factura.sucursal_id), (self.mty.pk, self.mty.pk))

    def test_patch_de_borrador_con_sucursal_distinta_de_las_lineas_nuevas_400(self):
        client = self._client(self.ambas)
        cobro_id = self._cobro(self.ambas, [self._cxc(self.mty)], estatus="Borrador").data["id"]

        resp = client.patch(f"{COBROS_URL}{cobro_id}/", {
            "sucursal": self.mty.pk,
            "cobro_detalles": [{"cxc": self._cxc(self.slt).pk, "importe_aplicado": "10.00"}],
        }, format="json")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(Cobro.objects.get(pk=cobro_id).sucursal_id, self.mty.pk)

    def test_patch_sin_lineas_no_cambia_la_sucursal(self):  # #1096
        cobro_id = self._cobro(self.ambas, [self._cxc(self.mty)], estatus="Borrador").data["id"]

        resp = self._client(self.ambas).patch(f"{COBROS_URL}{cobro_id}/", {"sucursal": self.slt.pk}, format="json")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("sucursal", resp.data)
        self.assertEqual(Cobro.objects.get(pk=cobro_id).sucursal_id, self.mty.pk)

    def test_aplicar_exige_la_sucursal_del_cobro(self):
        """Sin sucursal (o con otra) no se aplica; ya no hay respaldo de la primera línea."""
        from finanzas.exceptions import ErrorDeNegocio
        from finanzas.services.cobro_service import CobroService

        cuenta = self._crear_cuenta_bancaria(self.a["empresa"])
        for sucursal in (None, self.mty):
            with self.subTest(sucursal=sucursal):
                cobro = Cobro.objects.create(
                    empresa=self.a["empresa"], cliente=self.a["cliente"], cuenta_bancaria=cuenta,
                    total_cobrado=Decimal("10.00"), estatus=Cobro.Estatus.BORRADOR, sucursal=sucursal,
                )
                CobroDetalle.objects.create(cobro=cobro, cxc=self._cxc(self.slt), importe_aplicado=Decimal("10.00"))

                with self.assertRaises(ErrorDeNegocio) as ctx:
                    CobroService.aplicar_cobro(cobro)

                self.assertIn("sucursal", ctx.exception.message_dict)
                cobro.refresh_from_db()
                self.assertIsNone(cobro.folio)

    # -- póliza ----------------------------------------------------------------

    def test_polizas_de_cobro_y_pago_usan_la_sucursal_del_documento(self):
        """La del documento, no la de la factura de la primera línea (aquí distintas a
        propósito, armadas por ORM)."""
        from finanzas.services.cobro_poliza_service import CobroPolizaService
        from finanzas.services.pago_poliza_service import PagoPolizaService

        cuenta = self._crear_cuenta_bancaria(self.a["empresa"])
        cobro = Cobro.objects.create(
            empresa=self.a["empresa"], cliente=self.a["cliente"], cuenta_bancaria=cuenta,
            total_cobrado=Decimal("10.00"), sucursal=self.slt,
        )
        CobroDetalle.objects.create(cobro=cobro, cxc=self._cxc(self.mty), importe_aplicado=Decimal("10.00"))
        proveedor, cxp = self._cxp(self.mty)
        pago = Pago.objects.create(
            empresa=self.a["empresa"], proveedor=proveedor, cuenta_bancaria=cuenta,
            total_pagado=Decimal("50.00"), sucursal=self.slt,
        )
        PagoDetalle.objects.create(pago=pago, cxp=cxp, importe_aplicado=Decimal("50.00"))

        with patch.object(PlanContableService, "contabilizacion_activa", return_value=True), \
                patch.object(PlanContableService, "cuenta_de_banco", return_value=None), \
                patch.object(PolizaMotorService, "generar") as generar:
            CobroPolizaService.generar(cobro)
            PagoPolizaService.generar(pago)

        self.assertEqual([c.kwargs["sucursal_id"] for c in generar.call_args_list], [self.slt.pk, self.slt.pk])

    # -- pagos ---------------------------------------------------------------------

    def test_no_admin_paga_cxp_de_una_sucursal_que_no_tiene(self):
        """Regresión de #1072: era 400 "No tienes acceso a esa sucursal." Las CxP y los
        pagos van por empresa."""
        resp = self._pago(self.solo_mty, [self._cxp(self.slt)])

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual((resp.data["sucursal"], resp.data["sucursal_nombre"]), (self.slt.pk, "SLT"))
        self.assertIn(resp.data["id"], self._ids(self.solo_mty, PAGOS_URL))

    def test_pago_con_facturas_de_dos_sucursales_400(self):
        resp = self._pago(self.su, [self._cxp(self.mty), self._cxp(self.slt)])

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(resp.json()["sucursal"], ["Las facturas son de varias sucursales: haz un pago por sucursal."])
        self.assertEqual(Pago.objects.count(), 0)

    def test_pago_con_sucursal_enviada_distinta_400(self):
        resp = self._pago(self.solo_mty, [self._cxp(self.slt)], sucursal=self.mty.pk)

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(resp.json()["sucursal"], ["La sucursal del pago no coincide con la de sus facturas."])
        self.assertEqual(Pago.objects.count(), 0)

    def test_pago_sin_lineas_queda_sin_sucursal(self):
        """Antes: la ``sucursal_default`` o 400 "Indica la sucursal." sin ella."""
        proveedor, _ = self._cxp(self.mty)
        cuenta = self._crear_cuenta_bancaria(self.a["empresa"])

        resp = self._client(self.sin_default).post(PAGOS_URL, {
            "proveedor": proveedor.pk, "cuenta_bancaria": cuenta.pk, "metodo_pago": "Transferencia",
            "total_pagado": "0.00", "estatus": "Borrador", "sucursal": self.slt.pk,
        }, format="json")

        self.assertEqual((resp.status_code, resp.data["sucursal"], resp.data["sucursal_nombre"]), (201, None, None), resp.data)

    def test_pago_con_cxp_de_otra_empresa_responde_como_inexistente(self):
        proveedor, _ = self._cxp(self.mty)
        _, cxp_b = self._cxp(self.b["sucursal"], tenant=self.b)

        ajena = self._pago(self.solo_mty, [(proveedor, cxp_b)])
        inexistente = self._pago(self.solo_mty, [(proveedor, SimpleNamespace(pk=cxp_b.pk + 10_000))])

        self.assertEqual((ajena.status_code, inexistente.status_code), (400, 400), ajena.data)
        self.assertNotIn("no pertenece", str(ajena.data))
        self.assertEqual(
            str(ajena.data["pago_detalles"][0]["cxp"][0]).replace(str(cxp_b.pk), "N"),
            str(inexistente.data["pago_detalles"][0]["cxp"][0]).replace(str(cxp_b.pk + 10_000), "N"),
        )

    # -- listados sin consultas por fila ---------------------------------------------

    def test_listado_de_pagos_sin_consultas_por_fila(self):
        def consultas():
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self._client(self.solo_mty).get(PAGOS_URL).status_code, 200)
            return len(ctx.captured_queries)

        self._pago(self.su, [self._cxp(self.mty)])
        una = consultas()
        for sucursal in (self.mty, self.slt, self.slt):
            self.assertEqual(self._pago(self.su, [self._cxp(sucursal)]).status_code, 201)

        self.assertEqual(consultas(), una)

    def test_resolver_la_sucursal_cuesta_una_consulta(self):
        """EC-874: las sucursales de las líneas y su empresa salen de una sola consulta
        (antes, una para los ids y otra para cargar la sucursal)."""
        from finanzas.scope import sucursales_de_cxcs, sucursales_de_cxps

        cxcs = [self._cxc(self.mty), self._cxc(self.mty), self._cxc(self.slt)]
        cxps = [self._cxp(self.mty)[1], self._cxp(self.slt)[1]]

        with self.assertNumQueries(1):
            de_cxcs = sucursales_de_cxcs([c.pk for c in cxcs])
        with self.assertNumQueries(1):
            de_cxps = sucursales_de_cxps([c.pk for c in cxps])
        with self.assertNumQueries(0):
            vacio = sucursales_de_cxcs([])

        self.assertEqual(sorted((s.pk, s.empresa_id) for s in de_cxcs), sorted([(self.mty.pk, self.a["empresa"].pk), (self.slt.pk, self.a["empresa"].pk)]))
        self.assertEqual(sorted(s.pk for s in de_cxps), sorted([self.mty.pk, self.slt.pk]))
        self.assertEqual(vacio, [])

    def test_listado_de_cobros_con_sucursal_sin_consultas_por_fila(self):
        def consultas():
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self._client(self.ambas).get(COBROS_URL).status_code, 200)
            return len(ctx.captured_queries)

        self._cobro(self.ambas, [self._cxc(self.mty)])
        una = consultas()
        for sucursal in (self.slt, self.slt, self.mty):
            self.assertEqual(self._cobro(self.ambas, [self._cxc(sucursal)]).status_code, 201)
        self._borrador_vacio(self.ambas)

        self.assertEqual(consultas(), una)

    # -- aislamiento, superusuario y sucursales inactivas -------------------------------

    def test_sucursal_de_otra_empresa_400(self):
        ajena = self.b["sucursal"].pk
        for user in (self.ambas, self.su):
            with self.subTest(user=user.email):
                cobro = self._cobro(user, [self._cxc(self.mty)], sucursal=ajena)
                pago = self._pago(user, [self._cxp(self.mty)], sucursal=ajena)
                self.assertEqual((cobro.status_code, pago.status_code), (400, 400))
                self.assertIn("sucursal", cobro.data)
                self.assertIn("sucursal", pago.data)
        self.assertEqual((Cobro.objects.count(), Pago.objects.count()), (0, 0))

    def test_cxc_de_otra_empresa_400(self):
        for user in (self.ambas, self.su):
            with self.subTest(user=user.email):
                resp = self._cobro(user, [self._cxc(self.b["sucursal"], tenant=self.b)])
                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertIn("cobro_detalles", resp.data)
        self.assertEqual(Cobro.objects.count(), 0)

    def test_superusuario_en_su_empresa_activa_sin_filtro_de_sucursal(self):
        de_slt = self._cobro(self.su, [self._cxc(self.slt)])
        de_mty = self._cobro(self.su, [self._cxc(self.mty)])
        cuenta_b = self._crear_cuenta_bancaria(self.b["empresa"])
        de_b = Cobro.objects.create(
            empresa=self.b["empresa"], cliente=self.b["cliente"], cuenta_bancaria=cuenta_b,
            sucursal=self.b["sucursal"], total_cobrado=Decimal("0.00"), estatus=Cobro.Estatus.BORRADOR,
        )

        self.assertEqual((de_slt.status_code, de_mty.status_code), (201, 201), (de_slt.data, de_mty.data))
        self.assertEqual((de_slt.data["sucursal"], de_mty.data["sucursal"]), (self.slt.pk, self.mty.pk))
        ids = self._ids(self.su)
        self.assertTrue({de_slt.data["id"], de_mty.data["id"]} <= ids)
        self.assertNotIn(de_b.pk, ids)
        self.assertEqual(self._client(self.su).get(f"{COBROS_URL}{de_b.pk}/").status_code, 404)

    def test_sucursal_enviada_inactiva_se_compara_como_cualquier_otra(self):
        """La enviada nunca se asigna, solo se compara: inactiva y de las facturas → 201;
        inactiva y distinta → 400 por no coincidir."""
        inactiva = Sucursal.objects.create(empresa=self.a["empresa"], codigo="OFF", nombre="Cerrada", activo=False)
        SerieFolio.objects.create(empresa=self.a["empresa"], sucursal=inactiva, tipo_documento="COBROS", serie="OF", folio_actual=0)

        cobro = self._cobro(self.su, [self._cxc(inactiva)], sucursal=inactiva.pk)
        pago = self._pago(self.su, [self._cxp(inactiva)], sucursal=inactiva.pk)
        cobro_otra = self._cobro(self.su, [self._cxc(self.mty)], sucursal=inactiva.pk)
        pago_otra = self._pago(self.su, [self._cxp(self.mty)], sucursal=inactiva.pk)

        self.assertEqual((cobro.status_code, pago.status_code), (201, 201), (cobro.data, pago.data))
        self.assertEqual((cobro.data["sucursal"], pago.data["sucursal"]), (inactiva.pk, inactiva.pk))
        self.assertEqual((cobro_otra.status_code, pago_otra.status_code), (400, 400))
        self.assertEqual(cobro_otra.json()["sucursal"], ["La sucursal del cobro no coincide con la de sus facturas."])
        self.assertEqual(pago_otra.json()["sucursal"], ["La sucursal del pago no coincide con la de sus facturas."])

    def test_editar_reenviando_la_sucursal_inactiva_actual(self):
        """PATCH y PUT que reenvían la sucursal (inactiva) que el documento ya tiene."""
        inactiva = Sucursal.objects.create(empresa=self.a["empresa"], codigo="OFF", nombre="Cerrada", activo=False)
        client = self._client(self.su)
        cobro = self._cobro(self.su, [self._cxc(inactiva)], estatus="Borrador").data
        pago = self._pago(self.su, [self._cxp(inactiva)], estatus="Borrador").data
        url_c, url_p = f"{COBROS_URL}{cobro['id']}/", f"{PAGOS_URL}{pago['id']}/"
        cxc_nueva = self._cxc(inactiva)

        respuestas = {
            "cobro PATCH": client.patch(url_c, {"sucursal": inactiva.pk, "observaciones": "x"}, format="json"),
            "cobro PATCH con líneas": client.patch(url_c, {
                "sucursal": inactiva.pk, "cobro_detalles": [{"cxc": cxc_nueva.pk, "importe_aplicado": "10.00"}],
            }, format="json"),
            "cobro PUT": client.put(url_c, {
                "cliente": cobro["cliente"], "cuenta_bancaria": cobro["cuenta_bancaria"], "sucursal": inactiva.pk,
                "estatus": "Borrador", "total_cobrado": "10.00", "observaciones": "y",
            }, format="json"),
            "pago PATCH": client.patch(url_p, {"sucursal": inactiva.pk, "observaciones": "x"}, format="json"),
            "pago PUT": client.put(url_p, {
                "proveedor": pago["proveedor"], "cuenta_bancaria": pago["cuenta_bancaria"], "sucursal": inactiva.pk,
                "estatus": "Borrador", "total_pagado": "50.00", "observaciones": "y",
            }, format="json"),
        }

        for nombre, resp in respuestas.items():
            with self.subTest(nombre):
                self.assertEqual((resp.status_code, resp.data["sucursal"]), (200, inactiva.pk), resp.data)
        self.assertEqual(Cobro.objects.get(pk=cobro["id"]).observaciones, "y")
        self.assertEqual(Pago.objects.get(pk=pago["id"]).observaciones, "y")

    def test_aplicar_pago_exige_su_sucursal(self):
        """Pagos armados por ORM (la vista ya no deja crearlos así): varias sucursales, sin
        sucursal y con otra. No se aplican ni mueven saldos ni banco."""
        from finanzas.exceptions import ErrorDeNegocio
        from finanzas.services.pago_service import PagoService

        cuenta = self._crear_cuenta_bancaria(self.a["empresa"])
        casos = {
            "varias sucursales": (self.mty, [self.mty, self.slt]),
            "sin sucursal": (None, [self.mty]),
            "otra sucursal": (self.mty, [self.slt]),
        }
        for nombre, (sucursal, de_lineas) in casos.items():
            with self.subTest(nombre):
                cxps = [self._cxp(s) for s in de_lineas]
                pago = Pago.objects.create(
                    empresa=self.a["empresa"], proveedor=cxps[0][0], cuenta_bancaria=cuenta, sucursal=sucursal,
                    total_pagado=Decimal("50.00") * len(cxps), estatus=Pago.Estatus.BORRADOR,
                )
                for _, cxp in cxps:
                    PagoDetalle.objects.create(pago=pago, cxp=cxp, importe_aplicado=Decimal("50.00"))

                with self.assertRaises(ErrorDeNegocio) as ctx:
                    PagoService.aplicar_pago(pago)

                self.assertIn("sucursal", ctx.exception.message_dict)
                pago.refresh_from_db()
                self.assertEqual(pago.estatus, Pago.Estatus.BORRADOR)
                self.assertEqual(
                    [str(CuentaPorPagar.objects.get(pk=cxp.pk).saldo) for _, cxp in cxps], ["50.00"] * len(cxps),
                )
                self.assertFalse(MovimientoBancario.objects.filter(pago=pago).exists())

    def test_migracion_0048_deja_sin_sucursal_solo_los_borradores_vacios(self):
        """Borrador vacío con sucursal → null; Borrador con líneas y Cancelado vacío, igual.
        Dos veces seguidas: la segunda no cambia nada."""
        migracion = importlib.import_module("finanzas.migrations.0048_borrador_sin_lineas_sin_sucursal")
        cuenta = self._crear_cuenta_bancaria(self.a["empresa"])

        def cobro(estatus, lineas):
            c = Cobro.objects.create(
                empresa=self.a["empresa"], cliente=self.a["cliente"], cuenta_bancaria=cuenta, sucursal=self.mty,
                estatus=estatus, total_cobrado=Decimal("10.00") if lineas else Decimal("0.00"),
            )
            if lineas:
                CobroDetalle.objects.create(cobro=c, cxc=self._cxc(self.mty), importe_aplicado=Decimal("10.00"))
            return c

        vacio, con_lineas = cobro(Cobro.Estatus.BORRADOR, False), cobro(Cobro.Estatus.BORRADOR, True)
        cancelado, aplicado = cobro(Cobro.Estatus.CANCELADO, False), cobro(Cobro.Estatus.APLICADO, True)

        for corrida in (1, 2):
            with self.subTest(corrida=corrida):
                migracion.quitar_sucursal(django_apps, None)
                self.assertEqual(
                    {c.pk: Cobro.objects.get(pk=c.pk).sucursal_id for c in (vacio, con_lineas, cancelado, aplicado)},
                    {vacio.pk: None, con_lineas.pk: self.mty.pk, cancelado.pk: self.mty.pk, aplicado.pk: self.mty.pk},
                )

    def test_sucursal_inactiva_de_las_facturas_se_acepta(self):
        """Un cobro o pago salda una deuda que ya existe: la sucursal de las facturas
        cuenta aunque esté dada de baja. El folio sale de su serie."""
        inactiva = Sucursal.objects.create(empresa=self.a["empresa"], codigo="OFF", nombre="Cerrada", activo=False)
        SerieFolio.objects.create(empresa=self.a["empresa"], sucursal=inactiva, tipo_documento="COBROS", serie="OF", folio_actual=0)

        cobro = self._cobro(self.su, [self._cxc(inactiva)])
        pago = self._pago(self.su, [self._cxp(inactiva)])

        self.assertEqual(cobro.status_code, 201, cobro.data)
        self.assertEqual(pago.status_code, 201, pago.data)
        self.assertEqual(
            (cobro.data["sucursal"], cobro.data["sucursal_nombre"], cobro.data["folio"], pago.data["sucursal"]),
            (inactiva.pk, "Cerrada", "OF-000001", inactiva.pk),
        )


class CanceladoPorNombreFinanzasTests(TestCase):
    """EC-971: ``cancelado_por_nombre`` junto a ``cancelado_por`` en los documentos de
    Finanzas (listado y detalle), ``null`` sin cancelar, sin consultas por fila y sin
    exponer más datos del usuario."""

    URL = "/api/v1/finanzas/"

    @classmethod
    def setUpTestData(cls):
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.empresa = Empresa.objects.create(codigo="ec971", razon_social="EC971 SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="E97", nombre="Matriz")
        cls.usuario = Usuario.objects.create(
            username="ec971@acme.test", email="ec971@acme.test", first_name="Ana", last_name="López",
            empresa=cls.empresa, sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.sin_nombre = Usuario.objects.create(
            username="sin-nombre-971@acme.test", email="sin-nombre-971@acme.test",
            empresa=cls.empresa, sucursal_default=cls.sucursal,
        )
        cls.cuenta = cls._cuenta(cls.empresa)
        cls.otra_empresa = Empresa.objects.create(codigo="ec971b", razon_social="EC971B SA")
        cls.otra_cuenta = cls._cuenta(cls.otra_empresa)
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente 971")
        cls.proveedor = Proveedor.objects.create(
            empresa=cls.empresa, nombre="Proveedor 971", moneda=cls.moneda, rfc="XAXX010101000",
            sat_regimen_fiscal=SatRegimenFiscal.objects.get_or_create(
                codigo="601", defaults={"descripcion": "General de Ley"})[0],
            sat_forma_pago=SatFormaPago.objects.get_or_create(
                codigo="03", defaults={"descripcion": "Transferencia"})[0],
            sat_metodo_pago=SatMetodoPago.objects.get_or_create(
                codigo="PUE", defaults={"descripcion": "Pago en una sola exhibición"})[0],
        )
        cls.oc = OrdenCompra.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, proveedor=cls.proveedor, moneda=cls.moneda,
            usuario=cls.usuario, fecha_oc=date.today(),
        )
        cls.recepcion = Recepcion.objects.create(
            orden_compra=cls.oc, empresa=cls.empresa, sucursal=cls.sucursal, proveedor=cls.proveedor,
            almacen=Almacen.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, codigo="A971", nombre="Alm 971"),
            usuario=cls.usuario, folio="REC-971", fecha_recepcion=timezone.now(),
        )
        cls.factura = cls._factura()

    @classmethod
    def _factura(cls):
        return Factura.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, cliente=cls.cliente, moneda=cls.moneda,
        )

    @classmethod
    def _cuenta(cls, empresa):
        banco = Banco.objects.create(empresa=empresa, nombre="Banco 971")
        return CuentaBancaria.objects.create(empresa=empresa, banco=banco, moneda=cls.moneda, alias="Cta 971")

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(self.usuario)

    def _cancelar(self, doc, usuario, estatus):
        doc.estatus = estatus
        doc.motivo_cancelacion, doc.fecha_cancelacion, doc.cancelado_por = "Error de captura", timezone.now(), usuario
        doc.save()
        return doc

    def _movimiento(self, cuenta=None, cancelado_por=None):
        mb = MovimientoBancario.objects.create(cuenta_bancaria=cuenta or self.cuenta, importe=Decimal("10"))
        if cancelado_por is not None:
            self._cancelar(mb, cancelado_por, MovimientoBancario.Estatus.CANCELADO)
        return mb

    def _get(self, ruta):
        resp = self.client.get(f"{self.URL}{ruta}")
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        return resp.json()

    @staticmethod
    def _filas(data):
        return data["results"] if isinstance(data, dict) and "results" in data else data

    def _fila(self, ruta, pk):
        filas = [f for f in self._filas(self._get(ruta)) if f["id"] == pk]
        self.assertEqual(len(filas), 1)
        return filas[0]

    def test_movimiento_cancelado_trae_el_nombre_en_listado_y_detalle(self):
        mb = self._movimiento(cancelado_por=self.usuario)
        for data in (self._get(f"movimientos-bancarios/{mb.pk}/"), self._fila("movimientos-bancarios/", mb.pk)):
            self.assertEqual((data["cancelado_por"], data["cancelado_por_nombre"]), (self.usuario.pk, "Ana López"))

    def test_sin_cancelar_es_null(self):
        mb = self._movimiento()
        for data in (self._get(f"movimientos-bancarios/{mb.pk}/"), self._fila("movimientos-bancarios/", mb.pk)):
            self.assertIsNone(data["cancelado_por"])
            self.assertIsNone(data["cancelado_por_nombre"])

    def test_sin_nombre_cae_al_correo(self):
        mb = self._movimiento(cancelado_por=self.sin_nombre)
        self.assertEqual(self._get(f"movimientos-bancarios/{mb.pk}/")["cancelado_por_nombre"], self.sin_nombre.email)

    def test_usuario_borrado_deja_null(self):
        efimero = Usuario.objects.create(username="efimero-971@acme.test", email="efimero-971@acme.test",
                                         first_name="Efí", empresa=self.empresa)
        mb = self._movimiento(cancelado_por=efimero)
        efimero.delete()
        data = self._get(f"movimientos-bancarios/{mb.pk}/")
        self.assertEqual((data["cancelado_por"], data["cancelado_por_nombre"]), (None, None))

    def test_no_expone_otros_datos_del_usuario(self):
        mb = self._movimiento(cancelado_por=self.usuario)
        data = self._get(f"movimientos-bancarios/{mb.pk}/")
        self.assertEqual({k for k in data if k.startswith("cancelado_por")}, {"cancelado_por", "cancelado_por_nombre"})
        # Con nombre completo, ni el correo ni el username viajan en la respuesta.
        self.assertNotIn(self.usuario.email, str(data))
        self.assertNotIn(self.usuario.username, str(data))

    def test_conciliacion_y_poliza(self):
        conciliacion = self._cancelar(
            ConciliacionBancaria.objects.create(cuenta_bancaria=self.cuenta),
            self.usuario, ConciliacionBancaria.Estatus.CANCELADA,
        )
        poliza = self._cancelar(
            Poliza.objects.create(empresa=self.empresa, sucursal=self.sucursal, concepto="EC-971"),
            self.usuario, Poliza.PolizaStatus.CANCELADA,
        )
        self.assertEqual(self._fila("conciliaciones-bancarias/", conciliacion.pk)["cancelado_por_nombre"], "Ana López")
        self.assertEqual(self._get(f"conciliaciones-bancarias/{conciliacion.pk}/")["cancelado_por_nombre"], "Ana López")
        self.assertEqual(self._fila("polizas/", poliza.pk)["cancelado_por_nombre"], "Ana López")
        self.assertEqual(self._get(f"polizas/{poliza.pk}/")["cancelado_por_nombre"], "Ana López")

    def test_otra_empresa_no_se_ve(self):
        ajeno = self._movimiento(cuenta=self.otra_cuenta, cancelado_por=self.usuario)
        self.assertEqual(self.client.get(f"{self.URL}movimientos-bancarios/{ajeno.pk}/").status_code, 404)
        self.assertNotIn(ajeno.pk, [f["id"] for f in self._filas(self._get("movimientos-bancarios/"))])

    def test_listados_sin_consulta_por_fila(self):
        """Mismo número de consultas con uno o cuatro documentos cancelados por usuarios distintos."""
        usuarios = [self.usuario, self.sin_nombre] + [
            Usuario.objects.create(username=f"u{i}-971@acme.test", email=f"u{i}-971@acme.test",
                                   first_name=f"U{i}", empresa=self.empresa)
            for i in range(2)
        ]

        def conciliacion(u):
            return self._cancelar(ConciliacionBancaria.objects.create(cuenta_bancaria=self.cuenta),
                                  u, ConciliacionBancaria.Estatus.CANCELADA)

        def poliza(u):
            return self._cancelar(Poliza.objects.create(empresa=self.empresa, sucursal=self.sucursal),
                                  u, Poliza.PolizaStatus.CANCELADA)

        def cobro(u):
            return self._cancelar(
                Cobro.objects.create(empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente,
                                     cuenta_bancaria=self.cuenta),
                u, Cobro.Estatus.CANCELADO,
            )

        def pago(u):
            return self._cancelar(
                Pago.objects.create(empresa=self.empresa, sucursal=self.sucursal, proveedor=self.proveedor,
                                    cuenta_bancaria=self.cuenta),
                u, Pago.Estatus.CANCELADO,
            )

        def nota(u):
            return self._cancelar(NotaCredito.objects.create(factura=self.factura, cliente=self.cliente),
                                  u, NotaCredito.Estatus.CANCELADA)

        def factura_proveedor(u):
            return self._cancelar(
                FacturaProveedor.objects.create(
                    empresa=self.empresa, sucursal=self.sucursal, proveedor=self.proveedor, oc=self.oc,
                    recepcion=self.recepcion, moneda=self.moneda,
                ),
                u, FacturaProveedor.FacturaProveedorStatus.CANCELADA,
            )

        casos = (
            ("movimientos-bancarios/", lambda u: self._movimiento(cancelado_por=u)),
            ("conciliaciones-bancarias/", conciliacion),
            ("polizas/", poliza),
            ("cobros/", cobro),
            ("pagos/", pago),
            ("notas-credito/", nota),
            ("facturas-proveedor/", factura_proveedor),
        )
        for ruta, crear in casos:
            with self.subTest(ruta=ruta):
                crear(usuarios[0])
                with CaptureQueriesContext(connection) as uno:
                    self._get(ruta)
                for u in usuarios[1:]:
                    crear(u)
                with CaptureQueriesContext(connection) as cuatro:
                    filas = self._filas(self._get(ruta))
                self.assertEqual(len(cuatro), len(uno), [q["sql"] for q in cuatro.captured_queries])
                self.assertEqual(sum(1 for f in filas if f["cancelado_por_nombre"]), 4)

    def test_todo_serializer_con_cancelado_por_trae_el_nombre(self):
        from finanzas.api import serializers as s

        con_cancelado_por = []
        for nombre, clase in inspect.getmembers(s, inspect.isclass):
            if not (issubclass(clase, s.serializers.ModelSerializer) and clase.__module__ == s.__name__):
                continue
            campos = clase().fields
            if "cancelado_por" in campos:
                con_cancelado_por.append(nombre)
                self.assertIn("cancelado_por_nombre", campos, nombre)
                self.assertTrue(campos["cancelado_por_nombre"].read_only, nombre)
        self.assertGreaterEqual(len(con_cancelado_por), 8, con_cancelado_por)

    def test_factura_y_cxc_detalle(self):
        """Detalle de factura y la factura anidada en el detalle de CxC."""
        factura = self._cancelar(self._factura(), self.usuario, Factura.FacturaStatus.CANCELADA)
        cxc = CuentaPorCobrar.objects.create(empresa=self.empresa, cliente=self.cliente, factura=factura)
        self.assertEqual(self._get(f"facturas/{factura.pk}/")["cancelado_por_nombre"], "Ana López")
        self.assertEqual(self._get(f"cuentas-por-cobrar/{cxc.pk}/")["factura"]["cancelado_por_nombre"], "Ana López")
        self.assertIsNone(self._get(f"facturas/{self.factura.pk}/")["cancelado_por_nombre"])

    def test_cancelar_por_la_api_responde_el_nombre(self):
        """Cancelación real (``POST cancelar/``), no campos escritos a mano."""
        mb = self._movimiento()
        resp = self.client.post(f"{self.URL}movimientos-bancarios/{mb.pk}/cancelar/",
                                {"motivo": "Duplicado"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        data = resp.json()
        self.assertEqual((data["estatus"], data["motivo_cancelacion"], data["cancelado_por"], data["cancelado_por_nombre"]),
                         ("Cancelado", "Duplicado", self.usuario.pk, "Ana López"))
        self.assertEqual(self._get(f"movimientos-bancarios/{mb.pk}/")["cancelado_por_nombre"], "Ana López")

    def test_escrituras_de_factura_proveedor_no_unen_al_usuario(self):
        """``cancelado_por`` se une sólo al leer: el PATCH no trae la fila del usuario."""
        fp = FacturaProveedor.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, proveedor=self.proveedor, oc=self.oc,
            recepcion=self.recepcion, moneda=self.moneda,
        )
        with CaptureQueriesContext(connection) as consultas:
            resp = self.client.patch(f"{self.URL}facturas-proveedor/{fp.pk}/", {}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        union = '"facturas_proveedor"."cancelado_por_id" = "usuarios"."id"'
        self.assertFalse([q["sql"] for q in consultas.captured_queries if union in q["sql"]])
        with CaptureQueriesContext(connection) as lectura:
            self._get(f"facturas-proveedor/{fp.pk}/")
        self.assertTrue([q["sql"] for q in lectura.captured_queries if union in q["sql"]])


class CxPTienePagosEC974Tests(FinanzasBase):
    """EC-974: ``tiene_pagos`` dice, con la misma regla que el ``DELETE``, si la CxP
    se borra (``false``) o se cancela con motivo (``true``). Cuenta cualquier pago
    ligado, sin importar su estatus."""

    URL = CUENTAS_POR_PAGAR_URL

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from seguridad.models import Permiso, UsuarioPermiso

        permiso = Permiso.objects.get_or_create(
            clave="CANCELAR-FIN-PAGOS", defaults={"nombre": "CANCELAR-FIN-PAGOS"}
        )[0]
        for t in (cls.a, cls.b):
            UsuarioPermiso.objects.create(
                usuario=t["usuario"], permiso=permiso, tipo=UsuarioPermiso.TIPO_GRANT, empresa=t["empresa"],
            )

    def _cxp(self, tenant=None, total="1000.00"):
        t = tenant or self.a
        proveedor, _, _, _, _, _, factura = self._crear_oc_recepcion_y_factura_proveedor(
            t["empresa"], t["sucursal"], t["usuario"],
        )
        factura.total = Decimal(total)
        factura.estatus = FacturaProveedor.FacturaProveedorStatus.REGISTRADA
        factura.save()
        cxp = CuentaPorPagar.objects.create(
            empresa=t["empresa"], proveedor=proveedor, factura_proveedor=factura,
            total=Decimal(total), saldo=Decimal(total),
        )
        return proveedor, cxp

    def _pagar(self, proveedor, cxp, estatus=None, importe="400.00"):
        payload = {
            "proveedor": proveedor.pk,
            "cuenta_bancaria": self._crear_cuenta_bancaria(self.a["empresa"]).pk,
            "total_pagado": importe,
            "pago_detalles": [{"cxp": cxp.pk, "importe_aplicado": importe}],
        }
        if estatus is not None:
            payload["estatus"] = estatus
        resp = self._client(self.a["usuario"]).post(PAGOS_URL, payload, format="json")
        self.assertEqual(resp.status_code, 201, resp.data)
        return Pago.objects.get(pk=resp.data["id"])

    def _cxp_con_pago(self, estatus):
        proveedor, cxp = self._cxp()
        if estatus == Pago.Estatus.CANCELADO:
            pago = self._pagar(proveedor, cxp)
            resp = self._client(self.a["usuario"]).post(
                f"{PAGOS_URL}{pago.pk}/cancelar/", {"motivo": "Error de captura"}, format="json"
            )
            self.assertEqual(resp.status_code, 200, resp.data)
        else:
            pago = self._pagar(proveedor, cxp, estatus=estatus)
        pago.refresh_from_db()
        self.assertEqual(pago.estatus, estatus)
        return cxp

    def _detalle(self, cxp):
        resp = self._client(self.a["usuario"]).get(f"{self.URL}{cxp.pk}/")
        self.assertEqual(resp.status_code, 200, resp.data)
        return resp.data["tiene_pagos"]

    def _en_listado(self, cxp):
        resp = self._client(self.a["usuario"]).get(self.URL)
        self.assertEqual(resp.status_code, 200, resp.data)
        filas = resp.data["results"] if isinstance(resp.data, dict) else resp.data
        return {f["id"]: f["tiene_pagos"] for f in filas}[cxp.pk]

    def _delete(self, cxp, motivo=None):
        url = f"{self.URL}{cxp.pk}/" + (f"?{urlencode({'motivo': motivo})}" if motivo else "")
        return self._client(self.a["usuario"]).delete(url)

    def test_false_sin_pagos(self):
        _, cxp = self._cxp()
        self.assertIs(self._detalle(cxp), False)
        self.assertIs(self._en_listado(cxp), False)

    def test_true_con_pago_aplicado_cancelado_o_borrador(self):
        for estatus in (Pago.Estatus.APLICADO, Pago.Estatus.CANCELADO, Pago.Estatus.BORRADOR):
            with self.subTest(estatus=estatus):
                cxp = self._cxp_con_pago(estatus)
                self.assertIs(self._detalle(cxp), True)
                self.assertIs(self._en_listado(cxp), True)

    def test_respuesta_de_escritura_trae_el_campo(self):
        _, cxp = self._cxp()
        resp = self._client(self.a["usuario"]).patch(
            f"{self.URL}{cxp.pk}/", {"fecha_vencimiento": "2026-12-31"}, format="json"
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertIs(resp.data["tiene_pagos"], False)

    def test_false_coincide_con_delete_que_borra(self):
        _, cxp = self._cxp()
        self.assertIs(self._detalle(cxp), False)
        resp = self._delete(cxp)
        self.assertEqual(resp.status_code, 204)
        self.assertFalse(CuentaPorPagar.objects.filter(pk=cxp.pk).exists())

    def test_true_coincide_con_delete_que_pide_motivo_y_cancela(self):
        for estatus in (Pago.Estatus.CANCELADO, Pago.Estatus.BORRADOR):
            with self.subTest(estatus=estatus):
                cxp = self._cxp_con_pago(estatus)
                self.assertIs(self._detalle(cxp), True)
                resp = self._delete(cxp)
                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertIn("motivo", resp.data)
                cxp.refresh_from_db()
                self.assertNotEqual(cxp.estatus, CuentaPorPagar.EstatusCxP.CANCELADA)

                resp = self._delete(cxp, motivo="Proveedor equivocado")
                self.assertEqual(resp.status_code, 204)
                cxp.refresh_from_db()
                self.assertEqual(cxp.estatus, CuentaPorPagar.EstatusCxP.CANCELADA)
                self.assertIs(self._detalle(cxp), True)

    def test_true_con_pago_aplicado_el_delete_sigue_rechazado(self):
        """Sin cambio de comportamiento: con un pago Aplicado el ``DELETE`` responde
        400 (hay que cancelar el pago primero), ni borra ni cancela."""
        cxp = self._cxp_con_pago(Pago.Estatus.APLICADO)
        resp = self._delete(cxp, motivo="x")
        self.assertEqual(resp.status_code, 400, resp.data)
        cxp.refresh_from_db()
        self.assertNotEqual(cxp.estatus, CuentaPorPagar.EstatusCxP.CANCELADA)

    def test_listado_con_consultas_constantes(self):
        cliente = self._client(self.a["usuario"])
        proveedor, cxp = self._cxp()
        self._pagar(proveedor, cxp, estatus=Pago.Estatus.BORRADOR)
        with CaptureQueriesContext(connection) as una:
            self.assertEqual(cliente.get(self.URL).status_code, 200)
        for _ in range(3):
            proveedor, cxp = self._cxp()
            self._pagar(proveedor, cxp, estatus=Pago.Estatus.BORRADOR)
        self._cxp()
        with CaptureQueriesContext(connection) as cinco:
            resp = cliente.get(self.URL)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(cinco), len(una), [q["sql"] for q in cinco])

    def test_otra_empresa_no_se_lista_y_su_detalle_es_404(self):
        _, ajena = self._cxp(tenant=self.b)
        cliente = self._client(self.a["usuario"])
        resp = cliente.get(self.URL)
        filas = resp.data["results"] if isinstance(resp.data, dict) else resp.data
        self.assertNotIn(ajena.pk, [f["id"] for f in filas])
        self.assertEqual(cliente.get(f"{self.URL}{ajena.pk}/").status_code, 404)
        self.assertEqual(cliente.delete(f"{self.URL}{ajena.pk}/?motivo=x").status_code, 404)
        self.assertTrue(CuentaPorPagar.objects.filter(pk=ajena.pk).exists())


class RelacionesEnListadosBase(DatosPdfBase):
    """EC-1014: campos de relaciones en los listados de Finanzas."""

    FACTURAS_URL = "/api/v1/finanzas/facturas/"
    CXP_URL = "/api/v1/finanzas/cuentas-por-pagar/"

    def setUp(self):
        self.empresa, self.sucursal = self.a["empresa"], self.a["sucursal"]
        self.client_a = self._client(self.a["usuario"])
        self._serie = 0

    def _n(self):
        self._serie += 1
        return self._serie

    def _usuario(self, nombre="", apellido="", empresa=None):
        correo = f"ec1014-{self._n()}@acme.test"
        return Usuario.objects.create(
            username=correo, email=correo, first_name=nombre, last_name=apellido, empresa=empresa or self.empresa,
        )

    def _fila(self, url, pk, client=None):
        resp = (client or self.client_a).get(url)
        self.assertEqual(resp.status_code, 200, resp.data)
        return next(f for f in self._filas(resp.data) if f["id"] == pk)

    def _superusuario(self, empresa=None):
        usuario = self._usuario(empresa=empresa)
        Usuario.objects.filter(pk=usuario.pk).update(is_superuser=True)
        return Usuario.objects.get(pk=usuario.pk)

    def _assert_consultas_constantes(self, url, crear, n=4):
        """Mismas consultas con 1 fila que con ``n`` más, cada una con relaciones propias."""
        crear()
        self.client_a.get(url)  # calienta lo que se guarda en el usuario autenticado
        resp, pocas = self._consultas(self.client_a, url)
        filas = len(self._filas(resp.data))
        for _ in range(n):
            crear()
        resp, muchas = self._consultas(self.client_a, url)
        self.assertEqual(len(self._filas(resp.data)), filas + n)
        self.assertEqual(muchas, pocas)
        return pocas


class VendedorEnListadosBase(RelacionesEnListadosBase):
    """Facturas con su CxC para probar la regla de vendedor (EC-1014, EC-1016)."""

    def _cliente(self, *vendedores, empresa=None):
        cliente = Cliente.objects.create(empresa=empresa or self.empresa, nombre=f"Cliente {self._n()}")
        cliente.vendedores.add(*vendedores)
        return cliente

    def _cxc(self, *, cotizacion_de=None, cliente=None, empresa_cotizacion=None, empresa_pedido=None, **factura):
        cliente = cliente or self._cliente()
        pedido = None
        if cotizacion_de is not None or empresa_pedido is not None:
            cotizacion = Cotizacion.objects.create(
                empresa=empresa_cotizacion or self.empresa, sucursal=self.sucursal, cliente=cliente,
                moneda=self.moneda, vendedor=cotizacion_de,
            )
            pedido = Pedido.objects.create(
                empresa=self.empresa, sucursal=self.sucursal, cliente=cliente,
                moneda=self.moneda, folio=f"PED-EC1014-{self._n()}", cotizacion=cotizacion,
            )
            if empresa_pedido is not None:
                # ``save()`` rechaza el cruce: por ``update()``, como un dato viejo.
                Pedido.objects.filter(pk=pedido.pk).update(empresa=empresa_pedido)
        datos = {"subtotal": Decimal("100.00"), "impuestos": Decimal("16.00"), "total": Decimal("116.00"), **factura}
        f = Factura.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=cliente, moneda=self.moneda,
            folio=f"F-EC1014-{self._n()}", pedido=pedido, **datos,
        )
        return CuentaPorCobrar.objects.create(
            empresa=self.empresa, cliente=cliente, factura=f, total=f.total, saldo=f.total,
        )


class VendedorFacturasYCxcEC1014Tests(VendedorEnListadosBase):
    """Una sola regla de vendedor para ``facturas/`` y ``cuentas-por-cobrar/``, y los
    importes y el UUID de la factura en el listado de CxC."""

    # #1585: ``descuento`` también, con la misma regla de la factura de otra empresa.
    NUEVOS = {"subtotal", "descuento", "impuestos", "factura_cfdi_uuid", "vendedor", "vendedor_nombre"}

    def _assert_vendedor(self, cxc, vendedor, nombre):
        """El mismo vendedor en los dos listados."""
        esperado = (vendedor.pk if vendedor else None, nombre)
        for url, pk in ((CXC_URL, cxc.pk), (self.FACTURAS_URL, cxc.factura_id)):
            with self.subTest(url=url):
                fila = self._fila(url, pk)
                self.assertEqual((fila["vendedor"], fila["vendedor_nombre"]), esperado)

    # -- regla de vendedor -------------------------------------------------

    def test_el_de_la_cotizacion_antes_que_el_del_cliente(self):
        ana = self._usuario("Ana", "Ruiz")
        cxc = self._cxc(cotizacion_de=ana, cliente=self._cliente(self._usuario("Luis", "Paz")))
        self._assert_vendedor(cxc, ana, "Ana Ruiz")

    def test_sin_cotizacion_el_de_menor_id_del_cliente(self):
        primero, segundo = self._usuario("Eva", "Sol"), self._usuario("Ivo", "Mar")
        self._assert_vendedor(self._cxc(cliente=self._cliente(segundo, primero)), primero, "Eva Sol")

    def test_cotizacion_sin_vendedor_usa_el_del_cliente(self):
        luis = self._usuario("Luis", "Paz")
        cxc = self._cxc(empresa_pedido=self.empresa, cliente=self._cliente(luis))
        self._assert_vendedor(cxc, luis, "Luis Paz")

    def test_sin_nombre_va_el_correo(self):
        de_cotizacion, de_cliente = self._usuario(), self._usuario()
        self._assert_vendedor(self._cxc(cotizacion_de=de_cotizacion), de_cotizacion, de_cotizacion.email)
        self._assert_vendedor(self._cxc(cliente=self._cliente(de_cliente)), de_cliente, de_cliente.email)

    def test_sin_vendedor_es_null(self):
        self._assert_vendedor(self._cxc(), None, None)

    def test_usa_el_cliente_de_la_factura_y_no_el_de_la_cxc(self):
        correcto, otro = self._usuario("Eva", "Sol"), self._usuario("Ivo", "Mar")
        cxc = self._cxc(cliente=self._cliente(correcto))
        CuentaPorCobrar.objects.filter(pk=cxc.pk).update(cliente=self._cliente(otro))
        self._assert_vendedor(cxc, correcto, "Eva Sol")

    def test_pedido_o_cotizacion_de_otra_empresa_cae_al_cliente_o_null(self):
        ajeno, luis = self._usuario("Otro", "Vendedor"), self._usuario("Luis", "Paz")
        casos = {"pedido": {"empresa_pedido": self.b["empresa"]}, "cotizacion": {"empresa_cotizacion": self.b["empresa"]}}
        for nombre, cruce in casos.items():
            with self.subTest(cruce=nombre):
                con_respaldo = self._cxc(cotizacion_de=ajeno, cliente=self._cliente(luis), **cruce)
                self._assert_vendedor(con_respaldo, luis, "Luis Paz")
                self._assert_vendedor(self._cxc(cotizacion_de=ajeno, **cruce), None, None)

    def test_cliente_de_otra_empresa_no_da_vendedor(self):
        ajeno = self._cliente(self._usuario("Otro", "Vendedor"), empresa=self.b["empresa"])
        self._assert_vendedor(self._cxc(cliente=ajeno), None, None)

    def test_cliente_de_otra_empresa_no_da_vendedor_aunque_tenga_otros_validos(self):
        """La empresa se revisa en el cliente de la factura, no en otro del mismo vendedor."""
        vendedor = self._usuario("Otro", "Vendedor")
        self._cliente(vendedor)
        Cliente.objects.filter(pk=self._cliente(vendedor).pk).update(empresa=None)
        ajeno = self._cliente(vendedor, empresa=self.b["empresa"])
        self._assert_vendedor(self._cxc(cliente=ajeno), None, None)

    def test_cotizacion_o_cliente_sin_empresa_no_es_cruce(self):
        ana, luis = self._usuario("Ana", "Ruiz"), self._usuario("Luis", "Paz")
        por_cotizacion = self._cxc(cotizacion_de=ana)
        Cotizacion.objects.filter(pk=por_cotizacion.factura.pedido.cotizacion_id).update(empresa=None)
        por_cliente = self._cxc(cliente=self._cliente(luis))
        Cliente.objects.filter(pk=por_cliente.factura.cliente_id).update(empresa=None)
        self._assert_vendedor(por_cotizacion, ana, "Ana Ruiz")
        self._assert_vendedor(por_cliente, luis, "Luis Paz")

    def test_los_listados_no_traen_los_json_del_vendedor(self):
        self._cxc(cotizacion_de=self._usuario("Ana", "Ruiz"))
        pesados = {
            CXC_URL: ('"programacion_conf"', '"aprobado_snapshot"', '"preferencias_json"'),
            # ``facturas/`` ya leía su pedido (``pedido_folio``); cotización y usuario, no hacen falta.
            self.FACTURAS_URL: ('"aprobado_snapshot"', '"preferencias_json"'),
        }
        for url, columnas in pesados.items():
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self.client_a.get(url).status_code, 200)
            for columna in columnas:
                with self.subTest(url=url, columna=columna):
                    self.assertFalse([q["sql"] for q in ctx if columna in q["sql"]])

    def test_vendedor_que_cambio_de_empresa_activa_se_conserva(self):
        ana, luis = self._usuario("Ana", "Ruiz"), self._usuario("Luis", "Paz")
        por_cotizacion = self._cxc(cotizacion_de=ana)
        por_cliente = self._cxc(cliente=self._cliente(luis))
        Usuario.objects.filter(pk__in=[ana.pk, luis.pk]).update(empresa=self.b["empresa"])
        self._assert_vendedor(por_cotizacion, ana, "Ana Ruiz")
        self._assert_vendedor(por_cliente, luis, "Luis Paz")

    # -- importes, UUID y empresa ------------------------------------------

    def test_importes_guardados_y_uuid(self):
        uuid = "11111111-2222-3333-4444-555555555555"
        # Con descuento, ``subtotal`` va como está guardado: no se recalcula.
        con_uuid = self._cxc(cfdi_uuid=uuid, descuento=Decimal("10.00"), total=Decimal("106.00"))
        fila = self._fila(CXC_URL, con_uuid.pk)
        self.assertEqual((fila["subtotal"], fila["impuestos"], fila["total"]), ("100.00", "16.00", "106.00"))
        # #1585: con ``descuento`` la fila cuadra: 100.00 - 10.00 + 16.00 = 106.00.
        self.assertEqual(fila["descuento"], "10.00")
        self.assertEqual(self._fila(CXC_URL, self._cxc().pk)["descuento"], "0.00")
        self.assertEqual(fila["factura_cfdi_uuid"], uuid)
        self.assertIsNone(self._fila(CXC_URL, self._cxc().pk)["factura_cfdi_uuid"])

    def test_cxc_sin_empresa_propia_usa_la_de_su_factura(self):
        ana = self._usuario("Ana", "Ruiz")
        cxc = self._cxc(cotizacion_de=ana)
        CuentaPorCobrar.objects.filter(pk=cxc.pk).update(empresa=None)
        fila = self._fila(CXC_URL, cxc.pk)
        self.assertEqual((fila["subtotal"], fila["impuestos"], fila["vendedor"]), ("100.00", "16.00", ana.pk))

    def test_factura_de_otra_empresa_deja_null_los_campos_de_la_factura(self):
        cxc = self._cxc(cotizacion_de=self._usuario("Ana", "Ruiz"), cfdi_uuid="uuid-ajeno",
                        cliente=self._cliente(self._usuario("Luis", "Paz")))
        Factura.objects.filter(pk=cxc.factura_id).update(empresa=self.b["empresa"])
        # Sin alcance por sucursal (superusuario) y con él, la fila sale sin datos ajenos.
        for client in (self.client_a, self._client(self._superusuario())):
            fila = self._fila(CXC_URL, cxc.pk, client)
            self.assertEqual({k: fila[k] for k in self.NUEVOS}, dict.fromkeys(self.NUEVOS))

    def test_superusuario_solo_ve_su_empresa_activa(self):
        cxc = self._cxc(cotizacion_de=self._usuario("Ana", "Ruiz"))
        self.assertEqual(self._fila(CXC_URL, cxc.pk, self._client(self._superusuario()))["vendedor_nombre"], "Ana Ruiz")
        ajeno = self._client(self._superusuario(self.b["empresa"])).get(CXC_URL)
        self.assertNotIn(cxc.pk, [f["id"] for f in self._filas(ajeno.data)])

    # -- contrato y consultas ----------------------------------------------

    def test_contrato_listado_detalle_y_escritura(self):
        from finanzas.api.serializers import CuentaPorCobrarDetalleSerializer, CuentaPorCobrarSerializer

        base = set(CuentaPorCobrarSerializer().fields)
        self.assertFalse(base & self.NUEVOS)
        cxc = self._cxc(cotizacion_de=self._usuario("Ana", "Ruiz"))
        url = f"{CXC_URL}{cxc.pk}/"
        self.assertEqual(set(self._fila(CXC_URL, cxc.pk)), base | self.NUEVOS)
        self.assertEqual(set(self.client_a.get(url).data), set(CuentaPorCobrarDetalleSerializer().fields))
        resp = self.client_a.patch(
            url, {"observaciones": "ok", "subtotal": "1.00", "impuestos": "1.00", "factura_cfdi_uuid": "x",
                  "vendedor": self.a["usuario"].pk, "vendedor_nombre": "x"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(set(resp.data), base)
        resp = self.client_a.put(
            url, {"cliente": cxc.cliente_id, "total": "116.00", "subtotal": "1.00", "impuestos": "1.00",
                  "factura_cfdi_uuid": "x", "vendedor": self.a["usuario"].pk, "vendedor_nombre": "x"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(set(resp.data), base)
        cxc.factura.refresh_from_db()
        self.assertEqual((cxc.factura.subtotal, cxc.factura.cfdi_uuid), (Decimal("100.00"), None))
        self.assertEqual(self._fila(CXC_URL, cxc.pk)["vendedor_nombre"], "Ana Ruiz")

    def test_filtros_no_duplican_filas(self):
        cliente = self._cliente(*[self._usuario() for _ in range(3)])
        cxc = self._cxc(cliente=cliente)
        # No coincide con ningún filtro: otro cliente, vendedor, folio y moneda, y sin saldo.
        otra = self._cxc()
        Factura.objects.filter(pk=otra.factura_id).update(
            moneda=Moneda.objects.create(codigo_iso="USD", nombre="Dólar"))
        CuentaPorCobrar.objects.filter(pk=otra.pk).update(saldo=Decimal("0.00"))
        self.assertCountEqual([f["id"] for f in self._filas(self.client_a.get(CXC_URL).data)], [cxc.pk, otra.pk])
        for params in ({"cobrable": "true"}, {"saldo_pendiente": "true"}, {"folio": cxc.factura.folio},
                       {"moneda": self.moneda.pk}, {"cliente": cliente.pk}, {"cliente_id": cliente.pk},
                       {"vendedor": min(cliente.vendedores.values_list("pk", flat=True))}):
            with self.subTest(params=params):
                filas = self._filas(self.client_a.get(CXC_URL, params).data)
                self.assertEqual([f["id"] for f in filas], [cxc.pk])

    def test_consultas_constantes(self):
        def crear():
            # Una con cotización y otra con el vendedor del cliente: ambas rutas.
            self._cxc(cotizacion_de=self._usuario("Ana", "Ruiz"), cliente=self._cliente(self._usuario()))

        for url in (CXC_URL, self.FACTURAS_URL):
            with self.subTest(url=url):
                self._assert_consultas_constantes(url, crear)

    def test_consultas_constantes_con_el_vendedor_del_cliente(self):
        for url in (CXC_URL, self.FACTURAS_URL):
            with self.subTest(url=url):
                self._assert_consultas_constantes(
                    url, lambda: self._cxc(cliente=self._cliente(self._usuario(), self._usuario())))


class FiltroVendedorEC1016Tests(VendedorEnListadosBase):
    """``?vendedor=`` en facturas, CxC y notas de crédito: devuelve exactamente las filas
    cuyo ``vendedor`` serializado es ese id."""

    LISTADOS = (FACTURAS_URL, CXC_URL, NOTAS_CREDITO_URL)

    def _documentos(self, cxc=None, **datos):
        """``{url: id}`` de una factura con su CxC y su nota de crédito."""
        cxc = cxc or self._cxc(**datos)
        nota = NotaCredito.objects.create(
            factura=cxc.factura, cliente=cxc.factura.cliente, folio=f"NC-EC1016-{self._n()}")
        return {FACTURAS_URL: cxc.factura_id, CXC_URL: cxc.pk, NOTAS_CREDITO_URL: nota.pk}

    def _listar(self, url, client=None, **params):
        resp = (client or self.client_a).get(url, params)
        self.assertEqual(resp.status_code, 200, resp.data)
        return self._filas(resp.data)

    def _ids(self, url, client=None, **params):
        return [f["id"] for f in self._listar(url, client, **params)]

    def _documentos_de_b(self, vendedor):
        b = self.b
        b["cliente"].vendedores.add(vendedor)
        factura = Factura.objects.create(
            empresa=b["empresa"], sucursal=b["sucursal"], cliente=b["cliente"], moneda=self.moneda, folio="F-B")
        return self._documentos(CuentaPorCobrar.objects.create(
            empresa=b["empresa"], cliente=b["cliente"], factura=factura, total=Decimal("1"), saldo=Decimal("1")))

    # -- paridad con el serializer -----------------------------------------

    def test_paridad_con_el_vendedor_serializado(self):
        ana, luis, eva, ivo = (self._usuario(n) for n in ("Ana", "Luis", "Eva", "Ivo"))
        otra = self.b["empresa"]
        cot_sin_empresa = self._cxc(cotizacion_de=ana, cliente=self._cliente(luis))
        Cotizacion.objects.filter(pk=cot_sin_empresa.factura.pedido.cotizacion_id).update(empresa=None)
        cli_sin_empresa = self._cxc(cliente=self._cliente(luis))
        Cliente.objects.filter(pk=cli_sin_empresa.factura.cliente_id).update(empresa=None)
        casos = {
            "cotización antes que cliente": (self._documentos(cotizacion_de=ana, cliente=self._cliente(luis)), ana),
            "sin pedido, el del cliente": (self._documentos(cliente=self._cliente(luis)), luis),
            "cotización sin vendedor": (
                self._documentos(empresa_pedido=self.empresa, cliente=self._cliente(luis)), luis),
            "varios del cliente: menor id": (self._documentos(cliente=self._cliente(ivo, eva)), eva),
            "sin vendedor": (self._documentos(), None),
            "pedido de otra empresa": (
                self._documentos(cotizacion_de=ana, empresa_pedido=otra, cliente=self._cliente(luis)), luis),
            "cotización de otra empresa": (
                self._documentos(cotizacion_de=ana, empresa_cotizacion=otra, cliente=self._cliente(luis)), luis),
            "cotización de otra empresa, sin respaldo": (
                self._documentos(cotizacion_de=ana, empresa_cotizacion=otra), None),
            "cliente de otra empresa": (self._documentos(cliente=self._cliente(luis, empresa=otra)), None),
            "cotización sin empresa": (self._documentos(cot_sin_empresa), ana),
            "cliente sin empresa": (self._documentos(cli_sin_empresa), luis),
        }
        for url in self.LISTADOS:
            serializado = {f["id"]: f["vendedor"] for f in self._listar(url)}
            self.assertEqual(
                serializado, {ids[url]: (v.pk if v else None) for ids, v in casos.values()})
            for vendedor in (ana, luis, eva, ivo):
                with self.subTest(url=url, vendedor=vendedor.first_name):
                    filas = self._listar(url, vendedor=vendedor.pk)
                    self.assertCountEqual(
                        [f["id"] for f in filas], [pk for pk, v in serializado.items() if v == vendedor.pk])
                    self.assertLessEqual({f["vendedor"] for f in filas}, {vendedor.pk})

    def test_cxc_con_cliente_editado_filtra_por_el_de_la_factura(self):
        correcto, otro = self._usuario("Eva"), self._usuario("Ivo")
        cxc = self._cxc(cliente=self._cliente(correcto))
        CuentaPorCobrar.objects.filter(pk=cxc.pk).update(cliente=self._cliente(otro))
        self.assertEqual(self._ids(CXC_URL, vendedor=correcto.pk), [cxc.pk])
        self.assertEqual(self._ids(CXC_URL, vendedor=otro.pk), [])

    def test_vendedor_que_cambio_de_empresa_activa_se_sigue_encontrando(self):
        ana = self._usuario("Ana")
        ids = self._documentos(cotizacion_de=ana)
        Usuario.objects.filter(pk=ana.pk).update(empresa=self.b["empresa"])
        for url in self.LISTADOS:
            with self.subTest(url=url):
                self.assertEqual(self._ids(url, vendedor=ana.pk), [ids[url]])

    def test_se_combina_con_los_demas_filtros_sin_duplicar(self):
        ana = self._usuario("Ana")
        cliente = self._cliente(self._usuario(), self._usuario())
        ids = self._documentos(cotizacion_de=ana, cliente=cliente)
        self._documentos(cotizacion_de=ana)  # mismo vendedor, otro cliente
        self._documentos(cliente=cliente)  # mismo cliente, otro vendedor
        for url in self.LISTADOS:
            with self.subTest(url=url):
                self.assertEqual(self._ids(url, vendedor=ana.pk, cliente=cliente.pk), [ids[url]])
        for url in (FACTURAS_URL, CXC_URL):
            with self.subTest(url=url, filtro="saldo_pendiente"):
                self.assertEqual(
                    self._ids(url, vendedor=ana.pk, cliente=cliente.pk, saldo_pendiente="true"), [ids[url]])

    # -- empresa y sucursal ------------------------------------------------

    def test_cxc_con_factura_de_otra_empresa_no_sale_ni_muestra_su_vendedor(self):
        ana, luis = self._usuario("Ana"), self._usuario("Luis")
        por_cotizacion = self._cxc(cotizacion_de=ana)
        por_cliente = self._cxc(cliente=self._cliente(luis))
        ajenas = (por_cotizacion, por_cliente)
        for cxc in ajenas:
            Factura.objects.filter(pk=cxc.factura_id).update(empresa=self.b["empresa"])
        # La regla, por sí sola, sí resolvería un vendedor: todo lo demás es de B.
        Pedido.objects.filter(pk=por_cotizacion.factura.pedido_id).update(empresa=self.b["empresa"])
        Cotizacion.objects.filter(pk=por_cotizacion.factura.pedido.cotizacion_id).update(empresa=self.b["empresa"])
        Cliente.objects.filter(pk=por_cliente.factura.cliente_id).update(empresa=self.b["empresa"])
        for vendedor, cxc in ((ana, por_cotizacion), (luis, por_cliente)):
            self.assertIn(cxc, filtrar_por_vendedor(CuentaPorCobrar.objects.all(), vendedor.pk, "factura__"))
        propia = self._cxc(cotizacion_de=ana)
        for client in (self.client_a, self._client(self._superusuario())):
            sin_filtro = {f["id"]: f["vendedor"] for f in self._listar(CXC_URL, client)}
            self.assertEqual(sin_filtro, {**{c.pk: None for c in ajenas}, propia.pk: ana.pk})
            self.assertEqual(self._ids(CXC_URL, client, vendedor=ana.pk), [propia.pk])
            self.assertEqual(self._ids(CXC_URL, client, vendedor=luis.pk), [])

    def test_cxc_sin_empresa_propia_si_sale(self):
        ana = self._usuario("Ana")
        cxc = self._cxc(cotizacion_de=ana)
        CuentaPorCobrar.objects.filter(pk=cxc.pk).update(empresa=None)
        self.assertEqual(self._ids(CXC_URL, vendedor=ana.pk), [cxc.pk])

    def test_respeta_el_alcance_por_sucursal(self):
        ana = self._usuario("Ana")
        visible, oculta = self._documentos(cotizacion_de=ana), self._documentos(cotizacion_de=ana)
        sucursal = Sucursal.objects.create(empresa=self.empresa, codigo="QRO", nombre="Querétaro")
        Factura.objects.filter(pk=oculta[FACTURAS_URL]).update(sucursal=sucursal)
        superusuario = self._client(self._superusuario())
        for url in self.LISTADOS:
            with self.subTest(url=url):
                self.assertEqual(self._ids(url, vendedor=ana.pk), [visible[url]])
                self.assertCountEqual(
                    self._ids(url, superusuario, vendedor=ana.pk), [visible[url], oculta[url]])

    def test_vendedor_inexistente_o_de_otra_empresa_da_lista_vacia(self):
        ajeno = self.b["usuario"]
        de_b = self._documentos_de_b(ajeno)
        self._documentos(cotizacion_de=self._usuario("Ana"))
        self._documentos()  # sin vendedor: tampoco coincide con un id
        client_b = self._client(ajeno)
        for url in self.LISTADOS:
            for vendedor in (ajeno.pk, 0, 999999999, 2**63 - 1):
                with self.subTest(url=url, vendedor=vendedor):
                    self.assertEqual(self._listar(url, vendedor=vendedor), [])
            self.assertEqual(self._ids(url, client_b, vendedor=ajeno.pk), [de_b[url]])

    # -- dónde aplica ------------------------------------------------------

    def test_el_detalle_ignora_vendedor(self):
        ids = self._documentos(cotizacion_de=self._usuario("Ana"))
        for url in self.LISTADOS:
            detalle = f"{url}{ids[url]}/"
            esperado = self.client_a.get(detalle).data
            for vendedor in ("999999999", "abc"):
                with self.subTest(url=url, vendedor=vendedor):
                    resp = self.client_a.get(detalle, {"vendedor": vendedor})
                    self.assertEqual(resp.status_code, 200, resp.data)
                    self.assertEqual(resp.data, esperado)

    def test_onboarding_con_pedido_ignora_vendedor_y_sin_pedido_filtra_como_el_listado(self):
        ana = self._usuario("Ana")
        ids = self._documentos(cotizacion_de=ana)
        self._documentos(cotizacion_de=self._usuario("Luis"))
        params = {"pedido": self.a["pedido"].pk}
        esperado = self.client_a.get(ONBOARDING_URL, params)
        self.assertEqual(esperado.status_code, 200, esperado.data)
        for vendedor in ("999999999", "abc"):
            resp = self.client_a.get(ONBOARDING_URL, {**params, "vendedor": vendedor})
            self.assertEqual((resp.status_code, resp.data), (200, esperado.data))

        filas = self._listar(ONBOARDING_URL, vendedor=ana.pk)
        self.assertEqual([f["id"] for f in filas], [ids[FACTURAS_URL]])
        self.assertEqual(filas, self._listar(FACTURAS_URL, vendedor=ana.pk))
        self.assertEqual(self.client_a.get(ONBOARDING_URL, {"vendedor": "abc"}).status_code, 400)

    # -- notas de crédito --------------------------------------------------

    def test_notas_traen_vendedor_solo_en_el_listado(self):
        ana, sin_nombre = self._usuario("Ana", "Ruiz"), self._usuario()
        casos = (
            (self._documentos(cotizacion_de=ana), (ana.pk, "Ana Ruiz")),
            (self._documentos(cliente=self._cliente(sin_nombre)), (sin_nombre.pk, sin_nombre.email)),
            (self._documentos(), (None, None)),
        )
        for ids, esperado in casos:
            fila = self._fila(NOTAS_CREDITO_URL, ids[NOTAS_CREDITO_URL])
            self.assertEqual((fila["vendedor"], fila["vendedor_nombre"]), esperado)
        url = f"{NOTAS_CREDITO_URL}{ids[NOTAS_CREDITO_URL]}/"
        detalle = self.client_a.get(url).data
        self.assertEqual(set(fila) - set(detalle), {"vendedor", "vendedor_nombre"})
        self.assertFalse(set(detalle) - set(fila))
        resp = self.client_a.patch(url, {"observaciones": "ok", "vendedor": ana.pk}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertFalse({"vendedor", "vendedor_nombre"} & set(resp.data))

    def test_notas_no_traen_los_json_del_pedido_ni_la_cotizacion(self):
        self._documentos(cotizacion_de=self._usuario("Ana"))
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(len(self._listar(NOTAS_CREDITO_URL)), 1)
        for columna in ('"programacion_conf"', '"aprobado_snapshot"'):
            self.assertFalse([q["sql"] for q in ctx if columna in q["sql"]])

    # -- consultas ---------------------------------------------------------

    def test_consultas_constantes_con_y_sin_filtro(self):
        ana = self._usuario("Ana")

        def crear():
            # Las dos rutas de la regla para el mismo vendedor, y una fila que se excluye.
            self._documentos(cotizacion_de=ana)
            self._documentos(cliente=self._cliente(ana, self._usuario()))
            self._documentos(cotizacion_de=self._usuario("Luis"))

        crear()
        for url in self.LISTADOS:
            self.client_a.get(url)  # calienta lo que se guarda en el usuario autenticado
        con_filtro = {url: f"{url}?vendedor={ana.pk}" for url in self.LISTADOS}
        pocas = {u: self._consultas(self.client_a, u)[1] for par in con_filtro.items() for u in par}
        for _ in range(3):
            crear()
        for url, filtrada in con_filtro.items():
            with self.subTest(url=url):
                for u, filas in ((url, 12), (filtrada, 8)):
                    resp, muchas = self._consultas(self.client_a, u)
                    self.assertEqual(len(self._filas(resp.data)), filas)
                    self.assertEqual(muchas, pocas[u])
                self.assertEqual(pocas[filtrada], pocas[url])

    def test_el_filtro_no_agrega_columnas_ni_une_usuarios(self):
        for modelo, prefijo in ((Factura, ""), (CuentaPorCobrar, "factura__"), (NotaCredito, "factura__")):
            with self.subTest(modelo=modelo.__name__):
                qs = filtrar_por_vendedor(modelo.objects.all(), 1, prefijo)
                self.assertFalse(qs.query.annotation_select)
                # El único ``usuarios`` es el ``FROM`` de la subconsulta del cliente.
                self.assertNotIn('JOIN "usuarios"', str(qs.query))


class FiltrosInvalidosEC1016Tests(VendedorEnListadosBase):
    """Filtros mal formados → 400, también para quien no tiene empresa."""

    CON_VENDEDOR = (FACTURAS_URL, CXC_URL, NOTAS_CREDITO_URL)
    # Todos los listados que usan ``_aplicar_filtros_fecha``.
    CON_FECHAS = (
        FACTURAS_URL, CXC_URL, NOTAS_CREDITO_URL, POLIZAS_URL, FACTURAS_PROVEEDOR_URL,
        CUENTAS_POR_PAGAR_URL, COBROS_URL, PAGOS_URL, MOVIMIENTOS_URL,
    )
    FORMATO = "Usa el formato AAAA-MM-DD."
    RANGO = "No puede ser anterior a fecha_inicio."

    def _clientes(self):
        sin_empresa = Usuario.objects.create(
            username="ec1016-sin@x.test", email="ec1016-sin@x.test", is_superuser=True)
        return {"con empresa": self.client_a, "sin empresa": self._client(sin_empresa)}

    def _assert_400(self, client, url, params, campo, mensaje):
        resp = client.get(url, params)
        self.assertEqual(resp.status_code, 400, resp.data)
        # Un mensaje en lista, la forma de DRF (#1627).
        self.assertEqual(resp.json(), {campo: [mensaje]})

    def test_ids_invalidos(self):
        invalidos = ("abc", "1.5", "-1", "+1", "1_0", "٣", "1,2", "9" * 20, str(2**63))
        for usuario, client in self._clientes().items():
            for url in self.CON_VENDEDOR:
                for param, campo in (("vendedor", "vendedor"), ("cliente", "cliente"), ("cliente_id", "cliente")):
                    for valor in invalidos:
                        with self.subTest(usuario=usuario, url=url, param=param, valor=valor):
                            self._assert_400(client, url, {param: valor}, campo, "Debe ser un entero válido.")

    def test_ids_vacios_no_filtran_y_el_alias_sirve_si_cliente_va_vacio(self):
        cxc, otra = self._cxc(), self._cxc()
        for vacio in ("", " "):
            for param in ("vendedor", "cliente", "cliente_id"):
                with self.subTest(param=param, vacio=vacio):
                    filas = self._filas(self.client_a.get(CXC_URL, {param: vacio}).data)
                    self.assertCountEqual([f["id"] for f in filas], [cxc.pk, otra.pk])
            filas = self._filas(
                self.client_a.get(CXC_URL, {"cliente": vacio, "cliente_id": cxc.cliente_id}).data)
            self.assertEqual([f["id"] for f in filas], [cxc.pk])
        for url in self.CON_VENDEDOR:
            for valor in (0, 2**63 - 1):
                with self.subTest(url=url, cliente=valor):
                    resp = self.client_a.get(url, {"cliente": valor})
                    self.assertEqual((resp.status_code, self._filas(resp.data)), (200, []))

    def test_el_detalle_valida_ids_pero_ignora_los_filtros_del_listado(self):
        """#1526: el detalle solo respeta empresa y sucursal; un filtro del listado que
        no coincide (cliente, fechas, estatus) ya no da 404. Un id mal formado sigue en 400."""
        cxc = self._cxc()
        url = f"{CXC_URL}{cxc.pk}/"
        self._assert_400(self.client_a, url, {"cliente": "abc"}, "cliente", "Debe ser un entero válido.")
        for params in (
            {"cliente": cxc.cliente_id + 999999},
            {"fecha_desde": "2099-01-01"},
            {"fecha_desde": "abc"},
            {"estatus": "Pagada"},
            {"saldo_pendiente": "false"},
        ):
            with self.subTest(params=params):
                resp = self.client_a.get(url, params)
                self.assertEqual(resp.status_code, 200, resp.data)
                self.assertEqual(resp.data["id"], cxc.pk)
        # El listado sí sigue filtrando.
        resp = self.client_a.get(CXC_URL, {"cliente": cxc.cliente_id + 999999})
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn(cxc.pk, [f["id"] for f in self._filas(resp.data)])

    def test_fechas_invalidas_y_rango_invertido_en_los_nueve_listados(self):
        casos = [
            ({"fecha_inicio": "abc"}, "fecha_inicio", self.FORMATO),
            ({"fecha_desde": "2026-13-01"}, "fecha_inicio", self.FORMATO),
            ({"fecha_desde": "2026-01-01T00:00:00"}, "fecha_inicio", self.FORMATO),
            ({"fecha_fin": "31/12/2026"}, "fecha_fin", self.FORMATO),
            ({"fecha_hasta": "2026-02-30"}, "fecha_fin", self.FORMATO),
            # ISO válidas, pero no ``AAAA-MM-DD``.
            ({"fecha_inicio": "20260101"}, "fecha_inicio", self.FORMATO),
            ({"fecha_desde": "2026-W01-1"}, "fecha_inicio", self.FORMATO),
            ({"fecha_hasta": "2026-1-5"}, "fecha_fin", self.FORMATO),
            # Si el nombre principal va vacío, el alias también se valida.
            ({"fecha_inicio": " ", "fecha_desde": "abc"}, "fecha_inicio", self.FORMATO),
            ({"fecha_inicio": "2026-02-01", "fecha_fin": "2026-01-31"}, "fecha_fin", self.RANGO),
            ({"fecha_desde": "2026-02-01", "fecha_hasta": "2026-01-31"}, "fecha_fin", self.RANGO),
            ({"fecha_inicio": "2026-02-01", "fecha_hasta": "2026-01-31"}, "fecha_fin", self.RANGO),
        ]
        for usuario, client in self._clientes().items():
            for url in self.CON_FECHAS:
                for params, campo, mensaje in casos:
                    with self.subTest(usuario=usuario, url=url, params=params):
                        self._assert_400(client, url, params, campo, mensaje)
                for params in ({}, {"fecha_desde": "", "fecha_hasta": " "}, {"fecha_inicio": "2026-01-01"},
                               {"fecha_fin": "2026-01-01"},
                               {"fecha_desde": "2026-01-01", "fecha_hasta": "2026-01-01"}):
                    with self.subTest(usuario=usuario, url=url, validos=params):
                        self.assertEqual(client.get(url, params).status_code, 200)

    def test_el_nombre_principal_gana_y_vacio_cede_a_su_alias(self):
        vieja, nueva = (self._cxc(fecha_emision=d) for d in (date(2026, 1, 1), date(2026, 3, 1)))
        for cxc in (vieja, nueva):
            CuentaPorCobrar.objects.filter(pk=cxc.pk).update(fecha_emision=cxc.factura.fecha_emision)
            nota = NotaCredito.objects.create(factura=cxc.factura, cliente=cxc.cliente)
            NotaCredito.objects.filter(pk=nota.pk).update(fecha_emision=cxc.factura.fecha_emision)
            cxc.ids = {FACTURAS_URL: cxc.factura_id, CXC_URL: cxc.pk, NOTAS_CREDITO_URL: nota.pk}
        casos = [
            ({"fecha_inicio": " ", "fecha_desde": "2026-02-01"}, nueva),
            ({"fecha_fin": " ", "fecha_hasta": "2026-02-01"}, vieja),
            ({"fecha_inicio": "2026-02-01", "fecha_desde": "2026-01-01"}, nueva),
            ({"fecha_fin": "2026-02-01", "fecha_hasta": "2026-03-01"}, vieja),
            # Con el principal válido, el alias no se lee: ni siquiera se valida.
            ({"fecha_inicio": " 2026-02-01 ", "fecha_desde": "abc"}, nueva),
            ({"fecha_fin": "2026-02-01", "fecha_hasta": "abc"}, vieja),
            ({"cliente": " ", "cliente_id": nueva.cliente_id}, nueva),
            ({"cliente": vieja.cliente_id, "cliente_id": nueva.cliente_id}, vieja),
            ({"cliente": vieja.cliente_id, "cliente_id": "abc"}, vieja),
        ]
        for url in self.CON_VENDEDOR:
            for params, esperada in casos:
                with self.subTest(url=url, params=params):
                    resp = self.client_a.get(url, params)
                    self.assertEqual(resp.status_code, 200, resp.data)
                    self.assertEqual([f["id"] for f in self._filas(resp.data)], [esperada.ids[url]])

    def test_sin_fechas_no_se_limita_al_mes_en_curso(self):
        hoy = timezone.localdate()
        dias = (hoy - timedelta(days=800), hoy, hoy + timedelta(days=60))
        ids = {FACTURAS_URL: [], CXC_URL: [], NOTAS_CREDITO_URL: []}
        for dia in dias:
            cxc = self._cxc(fecha_emision=dia)
            CuentaPorCobrar.objects.filter(pk=cxc.pk).update(fecha_emision=dia)
            nota = NotaCredito.objects.create(factura=cxc.factura, cliente=cxc.cliente)
            NotaCredito.objects.filter(pk=nota.pk).update(fecha_emision=dia)
            for url, pk in ((FACTURAS_URL, cxc.factura_id), (CXC_URL, cxc.pk), (NOTAS_CREDITO_URL, nota.pk)):
                ids[url].append(pk)
        for url, esperado in ids.items():
            for params in ({}, {"fecha_inicio": "", "fecha_hasta": " "}):
                with self.subTest(url=url, params=params):
                    filas = self._filas(self.client_a.get(url, params).data)
                    self.assertCountEqual([f["id"] for f in filas], esperado)

    def test_el_rango_valido_incluye_los_extremos(self):
        _, _, centro_costo = self._crear_cuentas_contables(self.empresa)
        ids = {FACTURAS_URL: [], CXC_URL: [], NOTAS_CREDITO_URL: [], POLIZAS_URL: []}
        for dia in (date(2026, 1, d) for d in (1, 2, 3, 4)):
            cxc = self._cxc(fecha_emision=dia)
            CuentaPorCobrar.objects.filter(pk=cxc.pk).update(fecha_emision=dia)
            nota = NotaCredito.objects.create(factura=cxc.factura, cliente=cxc.cliente)
            NotaCredito.objects.filter(pk=nota.pk).update(fecha_emision=dia)
            poliza = Poliza.objects.create(
                empresa=self.empresa, sucursal=self.sucursal, centro_costo=centro_costo,
                folio=f"POL-{dia}", folio_consecutivo=dia.day, fecha=dia)
            for url, pk in ((FACTURAS_URL, cxc.factura_id), (CXC_URL, cxc.pk), (NOTAS_CREDITO_URL, nota.pk),
                            (POLIZAS_URL, poliza.pk)):
                ids[url].append(pk)
        for url, (uno, dos, tres, cuatro) in ids.items():
            for params, esperado in (
                ({"fecha_desde": "2026-01-02", "fecha_hasta": "2026-01-03"}, [tres, dos]),
                ({"fecha_inicio": "2026-01-03"}, [cuatro, tres]),
                ({"fecha_fin": "2026-01-01"}, [uno]),
            ):
                with self.subTest(url=url, params=params):
                    filas = self._filas(self.client_a.get(url, params).data)
                    self.assertEqual([f["id"] for f in filas], esperado)


class ResponsableProveedorBase(RelacionesEnListadosBase):
    """CxP con su factura de proveedor, con o sin OC/SM (EC-1014, EC-1021)."""

    def setUp(self):
        super().setUp()
        self.proveedor, _, _, _, self.recepcion, _, _ = self._crear_oc_recepcion_y_factura_proveedor(
            self.empresa, self.sucursal, self.a["usuario"],
        )

    def _oc(self, usuario, empresa=None):
        return OrdenCompra.objects.create(
            empresa=empresa or self.empresa, sucursal=self.sucursal, proveedor=self.proveedor,
            moneda=self.moneda, usuario=usuario, fecha_oc=date.today(),
        )

    def _sm(self):
        from produccion.models import OrdenProduccion, SalidaMaquila

        base = {"empresa": self.empresa, "sucursal": self.sucursal}
        n = self._n()
        return SalidaMaquila.objects.create(
            **base, op=OrdenProduccion.objects.create(**base, folio_op=f"OP-EC1014-{n}"),
            centro_confeccion=self.proveedor, folio=f"SM-EC1014-{n}", fecha_envio=timezone.localdate(),
        )

    def _cxp(self, **factura):
        fp = FacturaProveedor.objects.create(**{
            "empresa": self.empresa, "sucursal": self.sucursal, "proveedor": self.proveedor,
            "recepcion": self.recepcion, "moneda": self.moneda, "subtotal": Decimal("100.00"),
            "impuestos": Decimal("16.00"), "total": Decimal("116.00"), **factura,
        })
        return CuentaPorPagar.objects.create(
            empresa=self.empresa, proveedor=self.proveedor, factura_proveedor=fp, total=fp.total, saldo=fp.total,
        )


class ResponsableProveedorEC1014Tests(ResponsableProveedorBase):
    """``responsable`` en CxP y facturas de proveedor, e importes de la factura en CxP."""

    NUEVOS_FP = {"responsable", "responsable_nombre"}
    NUEVOS_CXP = NUEVOS_FP | {"subtotal", "descuento", "impuestos"}

    def _assert_responsable(self, cxp, usuario, nombre, client=None):
        """El mismo en el listado y el detalle de los dos endpoints."""
        client = client or self.client_a
        esperado = (usuario.pk if usuario else None, nombre)
        for url, pk in ((self.CXP_URL, cxp.pk), (FACTURAS_PROVEEDOR_URL, cxp.factura_proveedor_id)):
            for vista, data in (
                ("listado", self._fila(url, pk, client)), ("detalle", client.get(f"{url}{pk}/").data),
            ):
                with self.subTest(url=url, vista=vista):
                    self.assertEqual((data["responsable"], data["responsable_nombre"]), esperado)

    def test_oc_normal_con_nombre_o_correo(self):
        ana, sin_nombre = self._usuario("Ana", "Ruiz"), self._usuario()
        self._assert_responsable(self._cxp(oc=self._oc(ana)), ana, "Ana Ruiz")
        self._assert_responsable(self._cxp(oc=self._oc(sin_nombre)), sin_nombre, sin_nombre.email)

    def test_maquila_sin_responsable_aunque_tenga_oc(self):
        self._assert_responsable(self._cxp(salida_maquila=self._sm()), None, None)
        con_oc = self._cxp(salida_maquila=self._sm(), oc=self._oc(self._usuario("Ana", "Ruiz")))
        self._assert_responsable(con_oc, None, None)

    def test_sin_oc_ni_sm_es_null(self):
        self._assert_responsable(self._cxp(), None, None)

    def test_oc_de_otra_empresa_es_null(self):
        oc = self._oc(self._usuario("Ana", "Ruiz"), empresa=self.b["empresa"])
        self._assert_responsable(self._cxp(oc=oc), None, None)

    def test_responsable_que_cambio_de_empresa_activa_se_conserva(self):
        ana = self._usuario("Ana", "Ruiz")
        cxp = self._cxp(oc=self._oc(ana))
        Usuario.objects.filter(pk=ana.pk).update(empresa=self.b["empresa"])
        self._assert_responsable(cxp, ana, "Ana Ruiz")

    def test_superusuario_solo_ve_su_empresa_activa(self):
        ana = self._usuario("Ana", "Ruiz")
        cxp = self._cxp(oc=self._oc(ana))
        self._assert_responsable(cxp, ana, "Ana Ruiz", self._client(self._superusuario()))
        ajeno = self._client(self._superusuario(self.b["empresa"]))
        self.assertEqual(ajeno.get(f"{self.CXP_URL}{cxp.pk}/").status_code, 404)
        self.assertEqual(ajeno.get(f"{FACTURAS_PROVEEDOR_URL}{cxp.factura_proveedor_id}/").status_code, 404)

    def test_cxp_trae_los_importes_guardados(self):
        # Con descuento, ``subtotal`` va como está guardado: no se recalcula.
        # #1635: ``descuento`` también, para que la fila cuadre: 100 - 10 + 16 = 106.
        cxp = self._cxp(descuento=Decimal("10.00"), total=Decimal("106.00"))
        for data in (self._fila(self.CXP_URL, cxp.pk), self.client_a.get(f"{self.CXP_URL}{cxp.pk}/").data):
            self.assertEqual(
                (data["subtotal"], data["descuento"], data["impuestos"], data["total"]),
                ("100.00", "10.00", "16.00", "106.00"),
            )

    def test_cxp_con_factura_de_otra_empresa_deja_null_los_campos(self):
        # Factura y OC de la misma empresa ajena: la OC sola no basta para mostrarlos.
        cxp = self._cxp(oc=self._oc(self._usuario("Ana", "Ruiz"), empresa=self.b["empresa"]))
        FacturaProveedor.objects.filter(pk=cxp.factura_proveedor_id).update(empresa=self.b["empresa"])
        for data in (self._fila(self.CXP_URL, cxp.pk), self.client_a.get(f"{self.CXP_URL}{cxp.pk}/").data):
            self.assertEqual({k: data[k] for k in self.NUEVOS_CXP}, dict.fromkeys(self.NUEVOS_CXP))

    def test_contrato_cxp(self):
        base = set(CuentaPorPagarSerializer().fields)
        self.assertFalse(base & self.NUEVOS_CXP)
        ana = self._usuario("Ana", "Ruiz")
        cxp = self._cxp(oc=self._oc(ana))
        url = f"{self.CXP_URL}{cxp.pk}/"
        self.assertEqual(set(self._fila(self.CXP_URL, cxp.pk)), base | self.NUEVOS_CXP)
        self.assertEqual(set(self.client_a.get(url).data), base | self.NUEVOS_CXP)
        resp = self.client_a.patch(
            url, {"observaciones": "ok", "subtotal": "1.00", "descuento": "1.00", "impuestos": "1.00",
                  "responsable": self.a["usuario"].pk, "responsable_nombre": "x"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(set(resp.data), base)
        self._assert_responsable(cxp, ana, "Ana Ruiz")
        self.assertEqual(self.client_a.get(url).data["subtotal"], "100.00")

    def test_contrato_cxp_post_y_put(self):
        from finanzas.api.serializers import CuentaPorPagarCreateSerializer

        ana = self._usuario("Ana", "Ruiz")
        fp = FacturaProveedor.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, proveedor=self.proveedor, oc=self._oc(ana),
            recepcion=self.recepcion, moneda=self.moneda, subtotal=Decimal("100.00"),
            impuestos=Decimal("16.00"), total=Decimal("116.00"),
            estatus=FacturaProveedor.FacturaProveedorStatus.REGISTRADA,
        )
        datos = {
            "proveedor": self.proveedor.pk, "factura_proveedor": fp.pk, "total": "116.00", "subtotal": "1.00",
            "impuestos": "1.00", "responsable": self.a["usuario"].pk, "responsable_nombre": "x",
        }
        # El alta usa su propio serializer: sus claves son las del base.
        base = set(CuentaPorPagarSerializer().fields)
        self.assertEqual(set(CuentaPorPagarCreateSerializer().fields), base)
        self.assertFalse(base & self.NUEVOS_CXP)
        alta = self.client_a.post(self.CXP_URL, datos, format="json")
        self.assertEqual(alta.status_code, 201, alta.data)
        resp = self.client_a.put(f"{self.CXP_URL}{alta.data['id']}/", datos, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        for data in (alta.data, resp.data):
            self.assertEqual(set(data), base)
        fp.refresh_from_db()
        self.assertEqual((fp.subtotal, fp.impuestos), (Decimal("100.00"), Decimal("16.00")))
        self._assert_responsable(CuentaPorPagar.objects.get(pk=alta.data["id"]), ana, "Ana Ruiz")

    def test_contrato_factura_de_proveedor_post_y_put(self):
        from finanzas.api.serializers import FacturaProveedorSerializer

        base = set(FacturaProveedorSerializer().fields)
        self.assertFalse(base & self.NUEVOS_FP)
        ana = self._usuario("Ana", "Ruiz")
        proveedor, producto, oc, oc_detalle, recepcion, recepcion_detalle, _ = (
            self._crear_oc_recepcion_y_factura_proveedor(self.empresa, self.sucursal, ana)
        )
        datos = {
            "sucursal": self.sucursal.pk, "proveedor": proveedor.pk, "oc": oc.pk, "recepcion": recepcion.pk,
            "moneda": self.moneda.pk, "responsable": self.a["usuario"].pk, "responsable_nombre": "x",
        }
        linea = {
            "oc_detalle": oc_detalle.pk, "recepcion_detalle": recepcion_detalle.pk, "producto": producto.pk,
            "cantidad": "1.00", "precio_unitario": "10.00",
        }
        alta = self.client_a.post(
            FACTURAS_PROVEEDOR_URL, {**datos, "factura_proveedor_detalles": [linea]}, format="json")
        self.assertEqual(alta.status_code, 201, alta.data)
        url = f"{FACTURAS_PROVEEDOR_URL}{alta.data['id']}/"
        resp = self.client_a.put(url, datos, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        for data in (alta.data, resp.data):
            self.assertEqual(set(data), base)
        detalle = self.client_a.get(url).data
        self.assertEqual((detalle["responsable"], detalle["responsable_nombre"]), (ana.pk, "Ana Ruiz"))

    def test_contrato_factura_de_proveedor(self):
        from finanzas.api.serializers import FacturaProveedorSerializer

        base = set(FacturaProveedorSerializer().fields)
        self.assertFalse(base & self.NUEVOS_FP)
        ana = self._usuario("Ana", "Ruiz")
        cxp = self._cxp(oc=self._oc(ana))
        pk = cxp.factura_proveedor_id
        url = f"{FACTURAS_PROVEEDOR_URL}{pk}/"
        self.assertEqual(set(self._fila(FACTURAS_PROVEEDOR_URL, pk)), base | self.NUEVOS_FP)
        self.assertEqual(set(self.client_a.get(url).data), base | self.NUEVOS_FP)
        resp = self.client_a.patch(
            url, {"observaciones": "ok", "responsable": self.a["usuario"].pk, "responsable_nombre": "x"},
            format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        # En un PATCH, DRF omite los campos con ``default=None`` sin relación (ya era así).
        self.assertEqual(set(resp.data), base - {"salida_maquila_folio"})
        self._assert_responsable(cxp, ana, "Ana Ruiz")

    def test_cancelar_y_ajustar_maquila_responden_el_responsable(self):
        """Las dos acciones ya respondían con el serializer de lectura."""
        ana = self._usuario("Ana", "Ruiz")
        fp = self._cxp(oc=self._oc(ana)).factura_proveedor
        resp = self.client_a.post(f"{FACTURAS_PROVEEDOR_URL}{fp.pk}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual((resp.data["responsable"], resp.data["responsable_nombre"]), (ana.pk, "Ana Ruiz"))

        maquila = self._cxp(salida_maquila=self._sm(), oc=self._oc(ana)).factura_proveedor
        linea = FacturaProveedorDetalle.objects.create(
            factura_proveedor=maquila, cantidad=1, precio_unitario=Decimal("10.00"),
            subtotal=Decimal("10.00"), total=Decimal("10.00"),
        )
        resp = self.client_a.post(
            f"{FACTURAS_PROVEEDOR_URL}{maquila.pk}/ajustar-maquila/",
            {"lineas": [{"id": linea.pk, "precio_unitario": "12.00"}]}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual((resp.data["responsable"], resp.data["responsable_nombre"]), (None, None))

    def test_consultas_constantes(self):
        for url in (self.CXP_URL, FACTURAS_PROVEEDOR_URL):
            with self.subTest(url=url):
                self._assert_consultas_constantes(
                    url, lambda: self._cxp(oc=self._oc(self._usuario("Ana", "Ruiz"))))

    def test_el_pdf_no_viaja_en_los_listados(self):
        self._cxp(oc=self._oc(self._usuario()), pdf_adjunto=b"%PDF-1.4")
        for url in (self.CXP_URL, FACTURAS_PROVEEDOR_URL):
            with self.subTest(url=url), CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self.client_a.get(url).status_code, 200)
            self.assertFalse([q["sql"] for q in ctx if '"pdf_adjunto",' in q["sql"]])


class PolizaOrigenEC1014Tests(RelacionesEnListadosBase):
    """``origen_folio`` y ``usuario_creacion_nombre`` en pólizas."""

    # #1575: ``sucursal_nombre``/``sucursal_codigo``, de solo lectura como los otros dos.
    NUEVOS = {"usuario_creacion_nombre", "origen_folio", "sucursal_nombre", "sucursal_codigo"}
    TABLAS = {
        "Factura": "facturas", "FacturaProveedor": "facturas_proveedor", "NotaCredito": "notas_creditos",
        "Cobro": "cobros", "Pago": "pagos", "MovimientoBancario": "movimientos_bancarios",
    }

    def setUp(self):
        super().setUp()
        self.contextos = {}

    def _contexto(self, t):
        """Proveedor, OC, recepción y cuenta bancaria de la empresa de ``t``."""
        if t["empresa"].pk not in self.contextos:
            proveedor, _, oc, _, recepcion, _, _ = self._crear_oc_recepcion_y_factura_proveedor(
                t["empresa"], t["sucursal"], t["usuario"],
            )
            self.contextos[t["empresa"].pk] = (
                proveedor, oc, recepcion, self._crear_cuenta_bancaria(t["empresa"]),
            )
        return self.contextos[t["empresa"].pk]

    def _documento(self, tipo, valor, t=None):
        t = t or self.a
        proveedor, oc, recepcion, cuenta = self._contexto(t)
        base = {"empresa": t["empresa"], "sucursal": t["sucursal"]}
        if tipo == "FacturaProveedor":
            return FacturaProveedor.objects.create(
                **base, proveedor=proveedor, oc=oc, recepcion=recepcion, moneda=self.moneda, folio=valor)
        if tipo == "Cobro":
            return Cobro.objects.create(**base, cliente=t["cliente"], cuenta_bancaria=cuenta, folio=valor)
        if tipo == "Pago":
            # ``referencia`` no cuenta: se muestra la referencia de operación.
            return Pago.objects.create(
                **base, proveedor=proveedor, cuenta_bancaria=cuenta, referencia_operacion=valor, referencia="NO-USAR")
        if tipo == "MovimientoBancario":
            return MovimientoBancario.objects.create(cuenta_bancaria=cuenta, referencia=valor, importe=1)
        factura = Factura.objects.create(
            **base, cliente=t["cliente"], moneda=self.moneda, folio=valor if tipo == "Factura" else "F-DE-NOTA")
        if tipo == "Factura":
            return factura
        return NotaCredito.objects.create(factura=factura, cliente=t["cliente"], folio=valor)

    def _poliza(self, tipo=None, origen_id=None, **extra):
        return Poliza.objects.create(**{
            "empresa": self.empresa, "sucursal": self.sucursal, "folio": f"POL-EC1014-{self._n()}",
            "origen_tipo": tipo, "origen_id": origen_id, **extra,
        })

    def _assert_origen(self, poliza, esperado, client=None):
        client = client or self.client_a
        self.assertEqual(self._fila(POLIZAS_URL, poliza.pk, client)["origen_folio"], esperado)
        self.assertEqual(client.get(f"{POLIZAS_URL}{poliza.pk}/").data["origen_folio"], esperado)

    def test_cubre_todos_los_tipos_que_genera_el_motor(self):
        from finanzas.services.poliza_origen_service import ORIGENES

        self.assertEqual(set(ORIGENES), set(self.TABLAS))

    def test_cada_tipo_muestra_su_folio_o_referencia(self):
        for tipo in self.TABLAS:
            with self.subTest(tipo=tipo):
                doc = self._documento(tipo, f"VALOR-{tipo}")
                self._assert_origen(self._poliza(tipo, doc.pk), f"VALOR-{tipo}")

    def test_valor_nulo_o_vacio_es_null_y_nunca_el_id(self):
        for tipo in self.TABLAS:
            for valor in (None, ""):
                with self.subTest(tipo=tipo, valor=valor):
                    self._assert_origen(self._poliza(tipo, self._documento(tipo, valor).pk), None)

    def test_documento_de_otra_empresa_es_null(self):
        for tipo in self.TABLAS:
            with self.subTest(tipo=tipo):
                doc = self._documento(tipo, "AJENO", self.b)
                poliza = self._poliza(tipo, doc.pk)
                self._assert_origen(poliza, None)
                self._assert_origen(poliza, None, self._client(self._superusuario()))

    def test_manual_tipo_desconocido_y_documento_borrado_son_null(self):
        factura = self._documento("Factura", "F-BORRADA")
        borrada = self._poliza("Factura", factura.pk)
        factura.delete()
        for nombre, poliza in {
            "manual": self._poliza(), "desconocido": self._poliza("Otro", 1),
            "sin id": self._poliza("Factura", None), "borrado": borrada,
        }.items():
            with self.subTest(caso=nombre):
                self._assert_origen(poliza, None)

    def test_contrapoliza_automatica_hereda_el_origen_y_la_manual_no(self):
        contabilizada = {"estatus": Poliza.PolizaStatus.CONTABILIZADA}
        doc = self._documento("Factura", "F-100")
        automatica = self._poliza("Factura", doc.pk, **contabilizada)
        manual = self._poliza(**contabilizada)
        self._assert_origen(PolizaService.cancelar(automatica, self.a["usuario"]), "F-100")
        self._assert_origen(automatica, "F-100")
        self._assert_origen(PolizaService.cancelar(manual, self.a["usuario"]), None)

    def test_usuario_creacion_nombre(self):
        sin_nombre, mudado = self._usuario(), self._usuario("Eva", "Sol")
        casos = (
            (self._usuario("Ana", "Ruiz"), "Ana Ruiz"), (sin_nombre, sin_nombre.email),
            (mudado, "Eva Sol"), (None, None),
        )
        Usuario.objects.filter(pk=mudado.pk).update(empresa=self.b["empresa"])
        for usuario, nombre in casos:
            with self.subTest(nombre=nombre):
                poliza = self._poliza(usuario_creacion=usuario)
                self.assertEqual(self._fila(POLIZAS_URL, poliza.pk)["usuario_creacion_nombre"], nombre)
                detalle = self.client_a.get(f"{POLIZAS_URL}{poliza.pk}/").data
                self.assertEqual(detalle["usuario_creacion_nombre"], nombre)

    def test_superusuario_solo_ve_su_empresa_activa(self):
        poliza = self._poliza("Factura", self._documento("Factura", "F-200").pk)
        self._assert_origen(poliza, "F-200", self._client(self._superusuario()))
        ajeno = self._client(self._superusuario(self.b["empresa"]))
        self.assertEqual(ajeno.get(f"{POLIZAS_URL}{poliza.pk}/").status_code, 404)

    def test_el_mapa_no_mezcla_empresas(self):
        """El servicio con pólizas de varias empresas: cada documento, solo en la suya."""
        from finanzas.services.poliza_origen_service import folios_de_origen

        propio, ajeno = self._documento("Factura", "F-A"), self._documento("Factura", "F-B", self.b)
        polizas = [
            self._poliza("Factura", propio.pk),
            self._poliza("Factura", ajeno.pk, empresa=self.b["empresa"], sucursal=self.b["sucursal"]),
        ]
        cruzada = Poliza(empresa=self.empresa, origen_tipo="Factura", origen_id=ajeno.pk)
        with self.assertNumQueries(1):
            folios = folios_de_origen([*polizas, cruzada])
        self.assertEqual([folios.get((p.empresa_id, p.origen_tipo, p.origen_id)) for p in [*polizas, cruzada]],
                         ["F-A", "F-B", None])

    def test_contrato_listado_detalle_y_escritura(self):
        from finanzas.api.serializers import PolizaSerializer

        base = set(PolizaSerializer().fields)
        self.assertFalse(base & self.NUEVOS)
        poliza = self._poliza("Factura", self._documento("Factura", "F-300").pk)
        url = f"{POLIZAS_URL}{poliza.pk}/"
        self.assertEqual(set(self._fila(POLIZAS_URL, poliza.pk)), base | self.NUEVOS)
        self.assertEqual(set(self.client_a.get(url).data), base | self.NUEVOS)
        resp = self.client_a.patch(
            url, {"concepto": "ok", "origen_folio": "x", "usuario_creacion_nombre": "x", "sucursal_nombre": "x"},
            format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(set(resp.data), base)
        self._assert_origen(poliza, "F-300")

    def test_contrato_post_y_put(self):
        from finanzas.api.serializers import PolizaSerializer

        base = set(PolizaSerializer().fields)
        self.assertFalse(base & self.NUEVOS)
        datos = {"sucursal": self.sucursal.pk, "concepto": "Manual", "origen_folio": "x", "usuario_creacion_nombre": "x"}
        alta = self.client_a.post(POLIZAS_URL, datos, format="json")
        self.assertEqual(alta.status_code, 201, alta.data)
        url = f"{POLIZAS_URL}{alta.data['id']}/"
        resp = self.client_a.put(url, datos, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        for data in (alta.data, resp.data):
            self.assertEqual(set(data), base)
        detalle = self.client_a.get(url).data
        self.assertEqual((detalle["origen_folio"], detalle["usuario_creacion_nombre"]), (None, "a@acme.test"))

    def test_una_consulta_por_tipo_y_solo_de_los_presentes(self):
        self._poliza(usuario_creacion=self._usuario("Ana", "Ruiz"))
        self.client_a.get(POLIZAS_URL)
        _, sin_origen = self._consultas(self.client_a, POLIZAS_URL)
        for presentes, tipo in enumerate(self.TABLAS, start=1):
            with self.subTest(tipo=tipo):
                def crear():
                    self._poliza(tipo, self._documento(tipo, f"V-{self._n()}").pk,
                                 usuario_creacion=self._usuario("Ana", "Ruiz"))

                crear()
                _, una = self._consultas(self.client_a, POLIZAS_URL)
                for _ in range(3):
                    crear()
                with CaptureQueriesContext(connection) as ctx:
                    self.assertEqual(self.client_a.get(POLIZAS_URL).status_code, 200)
                self.assertEqual(len(ctx), una)
                self.assertEqual(una, sin_origen + presentes)
                consultadas = {
                    t for t, tabla in self.TABLAS.items() if any(f'FROM "{tabla}"' in q["sql"] for q in ctx)
                }
                self.assertEqual(consultadas, set(list(self.TABLAS)[:presentes]))


class FiltroResponsableEC1021Tests(ResponsableProveedorBase):
    """``?responsable=`` en CxP y facturas de proveedor (ligero o no): devuelve exactamente
    las filas cuyo ``responsable`` serializado es ese id."""

    # (url, params extra): la factura de proveedor en sus dos modos de listado.
    LISTADOS = (
        (CUENTAS_POR_PAGAR_URL, {}), (FACTURAS_PROVEEDOR_URL, {}), (FACTURAS_PROVEEDOR_URL, {"ligero": "1"}),
    )

    def setUp(self):
        super().setUp()
        # Solo las facturas de cada prueba: la que deja ``_crear_oc_recepcion_y_factura_proveedor``
        # no tiene CxP y descuadraría la comparación entre los dos listados.
        FacturaProveedor.objects.filter(empresa=self.empresa).delete()

    def _pk(self, url, cxp):
        return cxp.pk if url == CUENTAS_POR_PAGAR_URL else cxp.factura_proveedor_id

    def _listar(self, url, client=None, **params):
        resp = (client or self.client_a).get(url, params)
        self.assertEqual(resp.status_code, 200, resp.data)
        return self._filas(resp.data)

    def _ids(self, url, client=None, **params):
        return sorted(f["id"] for f in self._listar(url, client, **params))

    def _de_empresa_b(self, usuario):
        """CxP de la empresa B, con factura y OC de B cuyo usuario es ``usuario``."""
        b = self.b
        proveedor, _, _, _, recepcion, _, _ = self._crear_oc_recepcion_y_factura_proveedor(
            b["empresa"], b["sucursal"], b["usuario"])
        oc = OrdenCompra.objects.create(
            empresa=b["empresa"], sucursal=b["sucursal"], proveedor=proveedor, moneda=self.moneda,
            usuario=usuario, fecha_oc=date.today(),
        )
        fp = FacturaProveedor.objects.create(
            empresa=b["empresa"], sucursal=b["sucursal"], proveedor=proveedor, oc=oc, recepcion=recepcion,
            moneda=self.moneda, total=Decimal("1.00"),
        )
        return CuentaPorPagar.objects.create(
            empresa=b["empresa"], proveedor=proveedor, factura_proveedor=fp, total=fp.total, saldo=fp.total)

    def test_paridad_con_el_responsable_serializado(self):
        ana, luis, ivo = (self._usuario(n) for n in ("Ana", "Luis", "Ivo"))
        otra = self.b["empresa"]
        factura_ajena = self._cxp(oc=self._oc(ana, empresa=otra))
        FacturaProveedor.objects.filter(pk=factura_ajena.factura_proveedor_id).update(empresa=otra)
        casos = {
            "OC normal": (self._cxp(oc=self._oc(ana)), ana),
            "otra OC del mismo usuario": (self._cxp(oc=self._oc(ana)), ana),
            "OC de otro usuario": (self._cxp(oc=self._oc(luis)), luis),
            "maquila con OC": (self._cxp(salida_maquila=self._sm(), oc=self._oc(ana)), None),
            "maquila sin OC": (self._cxp(salida_maquila=self._sm()), None),
            "sin OC ni SM": (self._cxp(), None),
            "OC de otra empresa": (self._cxp(oc=self._oc(ana, empresa=otra)), None),
            # Solo CxP: su factura no sale en el listado de facturas de la empresa A.
            "CxP con factura de otra empresa": (factura_ajena, None),
        }
        for url, extra in self.LISTADOS:
            esperado = {
                self._pk(url, cxp): (u.pk if u else None) for cxp, u in casos.values()
                if url == CUENTAS_POR_PAGAR_URL or cxp is not factura_ajena
            }
            serializado = {f["id"]: f["responsable"] for f in self._listar(url, **extra)}
            self.assertEqual(serializado, esperado)
            for usuario in (ana, luis, ivo):
                with self.subTest(url=url, extra=extra, usuario=usuario.first_name):
                    filas = self._listar(url, responsable=usuario.pk, **extra)
                    self.assertCountEqual(
                        [f["id"] for f in filas], [pk for pk, r in serializado.items() if r == usuario.pk])
                    self.assertLessEqual({f["responsable"] for f in filas}, {usuario.pk})

    def test_coincide_y_sin_coincidencias_es_lista_vacia(self):
        ana, luis = self._usuario("Ana"), self._usuario("Luis")
        cxp = self._cxp(oc=self._oc(ana))
        self._cxp(oc=self._oc(luis))
        for url, extra in self.LISTADOS:
            with self.subTest(url=url, extra=extra):
                self.assertEqual(self._ids(url, responsable=ana.pk, **extra), [self._pk(url, cxp)])
                sin_filas = self._usuario("Eva")
                for valor in (sin_filas.pk, 0, 2**63 - 1):
                    self.assertEqual(self._ids(url, responsable=valor, **extra), [])

    def test_maquila_con_oc_del_usuario_no_coincide(self):
        ana = self._usuario("Ana")
        self._cxp(salida_maquila=self._sm(), oc=self._oc(ana))
        for url, extra in self.LISTADOS:
            with self.subTest(url=url, extra=extra):
                self.assertEqual(self._ids(url, responsable=ana.pk, **extra), [])

    def test_oc_de_otra_empresa_no_coincide(self):
        ana = self._usuario("Ana")
        self._cxp(oc=self._oc(ana, empresa=self.b["empresa"]))
        for url, extra in self.LISTADOS:
            with self.subTest(url=url, extra=extra):
                self.assertEqual(self._ids(url, responsable=ana.pk, **extra), [])

    def test_cxp_con_factura_de_otra_empresa_no_revela_al_responsable(self):
        ana = self._usuario("Ana")
        cxp = self._cxp(oc=self._oc(ana, empresa=self.b["empresa"]))
        FacturaProveedor.objects.filter(pk=cxp.factura_proveedor_id).update(empresa=self.b["empresa"])
        self.assertEqual(self._ids(CUENTAS_POR_PAGAR_URL, responsable=ana.pk), [])

    def test_usuario_de_otra_empresa_no_revela_sus_filas(self):
        de_b = self._usuario("Bea", empresa=self.b["empresa"])
        cxp_b = self._de_empresa_b(de_b)
        client_b = self._client(self.b["usuario"])
        for url, extra in self.LISTADOS:
            with self.subTest(url=url, extra=extra):
                # Desde A, el usuario de B no trae nada, aunque B sí tenga filas suyas.
                self.assertEqual(self._ids(url, responsable=de_b.pk, **extra), [])
                self.assertEqual(self._ids(url, client_b, responsable=de_b.pk, **extra), [self._pk(url, cxp_b)])
        # Y desde B, un responsable de A tampoco revela las filas de A.
        ana = self._usuario("Ana")
        self._cxp(oc=self._oc(ana))
        for url, extra in self.LISTADOS:
            with self.subTest(url=url, extra=extra, desde="B"):
                self.assertEqual(self._ids(url, client_b, responsable=ana.pk, **extra), [])

    def test_responsable_que_cambio_de_empresa_activa_se_sigue_encontrando(self):
        ana = self._usuario("Ana")
        cxp = self._cxp(oc=self._oc(ana))
        Usuario.objects.filter(pk=ana.pk).update(empresa=self.b["empresa"])
        for url, extra in self.LISTADOS:
            with self.subTest(url=url, extra=extra):
                self.assertEqual(self._ids(url, responsable=ana.pk, **extra), [self._pk(url, cxp)])

    def test_ligero_conserva_num_partidas(self):
        ana = self._usuario("Ana")
        fp = self._cxp(oc=self._oc(ana)).factura_proveedor
        FacturaProveedorDetalle.objects.create(
            factura_proveedor=fp, cantidad=1, precio_unitario=Decimal("10.00"),
            subtotal=Decimal("10.00"), total=Decimal("10.00"),
        )
        filas = self._listar(FACTURAS_PROVEEDOR_URL, responsable=ana.pk, ligero="1")
        self.assertEqual([(f["id"], f["num_partidas"]) for f in filas], [(fp.pk, 1)])
        self.assertNotIn("factura_proveedor_detalles", filas[0])

    def test_se_combina_con_los_demas_filtros(self):
        ana = self._usuario("Ana")
        cxp = self._cxp(oc=self._oc(ana), folio="EC1021-SI")
        self._cxp(oc=self._oc(ana), folio="EC1021-NO")
        for url, extra in self.LISTADOS:
            with self.subTest(url=url, extra=extra):
                self.assertEqual(
                    self._ids(url, responsable=ana.pk, folio="EC1021-SI", **extra), [self._pk(url, cxp)])

    def test_invalido_es_400_tambien_sin_empresa(self):
        sin_empresa = Usuario.objects.create(
            username="ec1021-sin@x.test", email="ec1021-sin@x.test", is_superuser=True)
        clientes = {"con empresa": self.client_a, "sin empresa": self._client(sin_empresa)}
        for usuario, client in clientes.items():
            for url, extra in self.LISTADOS:
                for valor in ("abc", "1.5", "-1", "+1", "٣", "9" * 20, str(2**63)):
                    with self.subTest(usuario=usuario, url=url, extra=extra, valor=valor):
                        resp = client.get(url, {"responsable": valor, **extra})
                        self.assertEqual(resp.status_code, 400, resp.data)
                        self.assertEqual(resp.json(), {"responsable": ["Debe ser un entero válido."]})

    def test_vacio_no_filtra(self):
        cxp, otra = self._cxp(oc=self._oc(self._usuario())), self._cxp()
        for url, extra in self.LISTADOS:
            for vacio in ("", " "):
                with self.subTest(url=url, extra=extra, vacio=repr(vacio)):
                    self.assertEqual(
                        self._ids(url, responsable=vacio, **extra), sorted([self._pk(url, cxp), self._pk(url, otra)]))

    def test_el_detalle_ignora_el_filtro(self):
        cxp = self._cxp(oc=self._oc(self._usuario()))
        for url in (CUENTAS_POR_PAGAR_URL, FACTURAS_PROVEEDOR_URL):
            for valor in ("999999999", "abc"):
                with self.subTest(url=url, valor=valor):
                    resp = self.client_a.get(f"{url}{self._pk(url, cxp)}/", {"responsable": valor})
                    self.assertEqual(resp.status_code, 200, resp.data)

    def test_consultas_constantes_con_el_filtro(self):
        ana = self._usuario("Ana")
        for url, extra in self.LISTADOS:
            query = "&".join(f"{k}={v}" for k, v in {"responsable": ana.pk, **extra}.items())
            with self.subTest(url=url, extra=extra):
                self._assert_consultas_constantes(f"{url}?{query}", lambda: self._cxp(oc=self._oc(ana)))


class FiltroUsuarioCreacionPolizaEC1021Tests(RelacionesEnListadosBase):
    """``?usuario_creacion=`` en pólizas (ligero o no): quien la dio de alta, el mismo
    usuario de ``usuario_creacion_nombre``."""

    LISTADOS = ({}, {"ligero": "1"})

    def _poliza(self, usuario=None, empresa=None, **extra):
        empresa = empresa or self.empresa
        sucursal = self.sucursal if empresa == self.empresa else self.b["sucursal"]
        return Poliza.objects.create(
            empresa=empresa, sucursal=sucursal, folio=f"POL-EC1021-{self._n()}", usuario_creacion=usuario, **extra)

    def _ids(self, client=None, **params):
        resp = (client or self.client_a).get(POLIZAS_URL, params)
        self.assertEqual(resp.status_code, 200, resp.data)
        return sorted(f["id"] for f in self._filas(resp.data))

    def test_paridad_con_usuario_creacion_nombre(self):
        ana, luis, ivo = self._usuario("Ana", "Ruiz"), self._usuario("Luis"), self._usuario("Ivo")
        polizas = [self._poliza(ana), self._poliza(ana), self._poliza(luis), self._poliza()]
        nombres = {ana.pk: "Ana Ruiz", luis.pk: "Luis", ivo.pk: None}
        for extra in self.LISTADOS:
            for usuario in (ana, luis, ivo):
                with self.subTest(extra=extra, usuario=usuario.first_name):
                    resp = self.client_a.get(POLIZAS_URL, {"usuario_creacion": usuario.pk, **extra})
                    self.assertEqual(resp.status_code, 200, resp.data)
                    filas = self._filas(resp.data)
                    self.assertEqual(
                        sorted(f["id"] for f in filas),
                        sorted(p.pk for p in polizas if p.usuario_creacion_id == usuario.pk))
                    self.assertLessEqual({f["usuario_creacion_nombre"] for f in filas}, {nombres[usuario.pk]})

    def test_sin_coincidencias_es_lista_vacia(self):
        self._poliza(self._usuario())
        for extra in self.LISTADOS:
            for valor in (self._usuario().pk, 0, 2**63 - 1):
                with self.subTest(extra=extra, valor=valor):
                    self.assertEqual(self._ids(usuario_creacion=valor, **extra), [])

    def test_usuario_de_otra_empresa_no_revela_sus_polizas(self):
        de_b = self._usuario("Bea", empresa=self.b["empresa"])
        poliza_b = self._poliza(de_b, empresa=self.b["empresa"])
        client_b = self._client(self.b["usuario"])
        ana = self._usuario("Ana")
        self._poliza(ana)
        for extra in self.LISTADOS:
            with self.subTest(extra=extra):
                self.assertEqual(self._ids(usuario_creacion=de_b.pk, **extra), [])
                self.assertEqual(self._ids(client_b, usuario_creacion=de_b.pk, **extra), [poliza_b.pk])
                self.assertEqual(self._ids(client_b, usuario_creacion=ana.pk, **extra), [])

    def test_se_combina_con_los_demas_filtros(self):
        ana = self._usuario("Ana")
        poliza = self._poliza(ana, tipo=Poliza.PolizaTipo.INGRESO)
        self._poliza(ana, tipo=Poliza.PolizaTipo.DIARIO)
        for extra in self.LISTADOS:
            with self.subTest(extra=extra):
                self.assertEqual(self._ids(usuario_creacion=ana.pk, tipo="Ingreso", **extra), [poliza.pk])

    def test_invalido_es_400_tambien_sin_empresa(self):
        sin_empresa = Usuario.objects.create(
            username="ec1021-pol@x.test", email="ec1021-pol@x.test", is_superuser=True)
        for client in (self.client_a, self._client(sin_empresa)):
            for extra in self.LISTADOS:
                for valor in ("abc", "1.5", "-1", "٣", "9" * 20):
                    with self.subTest(extra=extra, valor=valor):
                        resp = client.get(POLIZAS_URL, {"usuario_creacion": valor, **extra})
                        self.assertEqual(resp.status_code, 400, resp.data)
                        self.assertEqual(resp.json(), {"usuario_creacion": ["Debe ser un entero válido."]})

    def test_vacio_no_filtra_y_el_detalle_lo_ignora(self):
        polizas = sorted(p.pk for p in (self._poliza(self._usuario()), self._poliza()))
        for vacio in ("", " "):
            self.assertEqual(self._ids(usuario_creacion=vacio), polizas)
        for valor in ("999999999", "abc"):
            resp = self.client_a.get(f"{POLIZAS_URL}{polizas[0]}/", {"usuario_creacion": valor})
            self.assertEqual(resp.status_code, 200, resp.data)

    def test_consultas_constantes_con_el_filtro(self):
        ana = self._usuario("Ana")
        for extra in self.LISTADOS:
            query = "&".join(f"{k}={v}" for k, v in {"usuario_creacion": ana.pk, **extra}.items())
            with self.subTest(extra=extra):
                self._assert_consultas_constantes(f"{POLIZAS_URL}?{query}", lambda: self._poliza(ana))


class BanxicoTipoCambioTests(SimpleTestCase):
    """EC-585: FIX publicado en el DOF (SF60653), el último hasta un día antes."""

    def _llamar(self, datos=None, token="t", error=None):
        from datetime import date
        from unittest import mock

        from django.core.cache import cache

        from finanzas.services import banxico

        cache.clear()
        resp = mock.Mock()
        resp.json.return_value = {"bmx": {"series": [{"datos": datos or []}]}}
        if error:
            resp.raise_for_status.side_effect = error
        with mock.patch.object(banxico, "config", return_value=token),                 mock.patch.object(banxico.requests, "get", return_value=resp) as get:
            valor = banxico.tipo_cambio_oficial(date(2026, 12, 1))
        return valor, get

    def test_toma_el_ultimo_publicado_hasta_el_dia_anterior(self):
        valor, get = self._llamar([{"fecha": "27/11/2026", "dato": "18.1000"},
                                   {"fecha": "30/11/2026", "dato": "18.2345"}, {"fecha": "30/11/2026", "dato": "N/E"}])
        self.assertEqual(valor, Decimal("18.2345"))
        self.assertIn("/SF60653/datos/2026-11-20/2026-11-30", get.call_args.args[0])
        self.assertEqual(get.call_args.kwargs["headers"], {"Bmx-Token": "t"})

    def test_sin_token_o_si_falla_devuelve_none(self):
        import requests

        self.assertEqual(self._llamar(token="")[0], None)
        self.assertEqual(self._llamar(error=requests.HTTPError("500"))[0], None)
        self.assertEqual(self._llamar([{"dato": "N/E"}])[0], None)


class DiferenciaCambiariaCobroTests(SimpleTestCase):
    """EC-585: el cobro en USD abona Clientes al tipo de cambio de cada factura y la
    diferencia contra el del cobro va a Utilidad o Pérdida cambiaria (sin BD)."""

    def _cobro(self, iso, total, tc, lineas):
        from types import SimpleNamespace as NS
        detalles = [
            NS(importe_aplicado=Decimal(imp), cxc=NS(factura=NS(tipo_cambio_mxn=lambda t=tc_f: Decimal(t))))
            for imp, tc_f in lineas
        ]
        return NS(
            pk=1, empresa_id=1, sucursal_id=1, folio="C-1", referencia_operacion="", fecha_cobro=None,
            moneda=NS(codigo_iso=iso), total_cobrado=Decimal(total), tipo_cambio=Decimal(tc),
            cliente=NS(nombre="Cliente"), cuenta_bancaria=None,
            cobro_detalles=NS(select_related=lambda *a: detalles),
        )

    def _lineas(self, cobro):
        from unittest import mock

        from finanzas.services import cobro_poliza_service as mod
        with mock.patch.object(mod.PlanContableService, "contabilizacion_activa", return_value=True),                 mock.patch.object(mod.PlanContableService, "cuenta_de_banco", return_value="BANCO"),                 mock.patch.object(mod.PolizaMotorService, "sucursal_id", return_value=1),                 mock.patch.object(mod.PolizaMotorService, "generar", side_effect=lambda **kw: kw["lineas"]):
            return {(l.get("concepto") or l["cuenta"]): (l.get("cargo", 0), l.get("abono", 0))
                    for l in mod.CobroPolizaService.generar(cobro)}

    def test_dolar_sube_utilidad_cambiaria(self):
        lineas = self._lineas(self._cobro("USD", "100", "18", [("100", "17")]))
        self.assertEqual(lineas["BANCO"], (Decimal("1800.00"), 0))
        self.assertEqual(lineas[ConceptoContable.CLIENTES], (0, Decimal("1700.00")))
        self.assertEqual(lineas[ConceptoContable.UTILIDAD_CAMBIARIA], (0, Decimal("100.00")))
        self.assertNotIn(ConceptoContable.PERDIDA_CAMBIARIA, lineas)

    def test_dolar_baja_perdida_cambiaria_y_lo_no_aplicado_al_tc_del_cobro(self):
        lineas = self._lineas(self._cobro("USD", "150", "16", [("60", "17"), ("40", "18")]))
        # Clientes: 60*17 + 40*18 + 50*16 = 2540; banco 150*16 = 2400.
        self.assertEqual(lineas[ConceptoContable.CLIENTES], (0, Decimal("2540.00")))
        self.assertEqual(lineas[ConceptoContable.PERDIDA_CAMBIARIA], (Decimal("140.00"), 0))
        self.assertNotIn(ConceptoContable.UTILIDAD_CAMBIARIA, lineas)

    def test_mismo_tipo_de_cambio_o_mxn_sin_linea_cambiaria(self):
        for cobro in (self._cobro("USD", "100", "17", [("100", "17")]), self._cobro("MXN", "500", "1", [])):
            with self.subTest(moneda=cobro.moneda.codigo_iso):
                lineas = self._lineas(cobro)
                self.assertEqual(set(lineas), {"BANCO", ConceptoContable.CLIENTES})


class FiltrosIdEC1005Tests(FinanzasBase):
    """#1554: un id con solo espacios cuenta como vacío (alias incluido) y ``?banco=`` se
    valida; #1555: cobros filtra de verdad por sucursal, moneda, factura y CxC."""

    def setUp(self):
        self.client_a = self._client(self.a["usuario"])
        self.cuenta = self._crear_cuenta_bancaria(self.a["empresa"])

    def _ids(self, url, params):
        resp = self.client_a.get(url, params)
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.data["results"] if isinstance(resp.data, dict) and "results" in resp.data else resp.data
        return sorted(f["id"] for f in data)

    def _cxc(self, folio):
        factura = Factura.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], cliente=self.a["cliente"],
            moneda=self.moneda, folio=folio, total=Decimal("100.00"),
        )
        return CuentaPorCobrar.objects.create(
            empresa=self.a["empresa"], cliente=self.a["cliente"], factura=factura,
            total=Decimal("100.00"), saldo=Decimal("100.00"),
        )

    def _cobro(self, cxcs, cuenta=None, **extra):
        extra.setdefault("sucursal", self.a["sucursal"])
        cobro = Cobro.objects.create(
            empresa=self.a["empresa"], cliente=self.a["cliente"], cuenta_bancaria=cuenta or self.cuenta,
            total_cobrado=Decimal("10.00") * len(cxcs), **extra,
        )
        for cxc in cxcs:
            CobroDetalle.objects.create(cobro=cobro, cxc=cxc, importe_aplicado=Decimal("10.00"))
        return cobro

    # -- #1554 ----------------------------------------------------------------

    def test_un_id_con_solo_espacios_cuenta_como_vacio_y_usa_el_alias(self):
        uno = self._cobro([self._cxc("F-1")])
        otra_cuenta = self._crear_cuenta_bancaria(self.a["empresa"])
        dos = self._cobro([self._cxc("F-2")], cuenta=otra_cuenta)
        todos = sorted([uno.pk, dos.pk])

        self.assertEqual(self._ids(COBROS_URL, {"cliente": " "}), todos)
        self.assertEqual(self._ids(COBROS_URL, {"cuenta_bancaria": " "}), todos)
        self.assertEqual(self._ids(COBROS_URL, {"cuenta_bancaria": " ", "cuenta_bancaria_id": otra_cuenta.pk}), [dos.pk])

    def test_listados_con_espacios_no_responden_500(self):
        casos = (
            (PAGOS_URL, "proveedor"), (PAGOS_URL, "cuenta_bancaria"),
            (CUENTAS_BANCARIAS_URL, "moneda"), (CUENTAS_BANCARIAS_URL, "banco"),
            (CXC_URL, "moneda"), (CXC_URL, "factura"), (FACTURAS_URL, "moneda"), (FACTURAS_URL, "pedido"),
            (CUENTAS_POR_PAGAR_URL, "proveedor"), (CUENTAS_POR_PAGAR_URL, "factura_proveedor"),
            (FACTURAS_PROVEEDOR_URL, "recepcion"), (FACTURAS_PROVEEDOR_URL, "salida_maquila"),
            (POLIZAS_URL, "sucursal"), (POLIZAS_URL, "origen_id"),
            (MOVIMIENTOS_URL, "cobro"), (NOTAS_CREDITO_URL, "factura"),
            ("/api/v1/finanzas/conciliaciones-bancarias/", "cuenta_bancaria"),
            ("/api/v1/finanzas/alertas-mora/", "cuenta_por_cobrar"),
        )
        for url, param in casos:
            with self.subTest(url=url, param=param):
                self.assertEqual(self.client_a.get(url, {param: " "}).status_code, 200)

    def test_banco_no_numerico_responde_400(self):
        resp = self.client_a.get(CUENTAS_BANCARIAS_URL, {"banco": "abc"})
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"banco": ["Debe ser un entero válido."]})  # mensaje de #1517
        self.assertEqual(self._ids(CUENTAS_BANCARIAS_URL, {"banco": self.cuenta.banco_id}), [self.cuenta.pk])

    def test_dashboard_usa_el_alias_si_moneda_va_con_espacios(self):
        usd = Moneda.objects.create(codigo_iso="USD", nombre="Dolar")
        url = "/api/v1/finanzas/dashboard/"
        con_alias = self.client_a.get(url, {"moneda": " ", "moneda_id": usd.pk})
        directo = self.client_a.get(url, {"moneda": usd.pk})
        self.assertEqual(con_alias.status_code, 200, con_alias.content)
        self.assertEqual(con_alias.json(), directo.json())

    # -- #1555 ----------------------------------------------------------------

    def test_cobros_filtra_por_sucursal_moneda_factura_y_cxc(self):
        from nucleo.models import Sucursal

        otra_sucursal = Sucursal.objects.create(
            empresa=self.a["empresa"], codigo="S2", nombre="Sucursal 2")
        self.a["usuario"].sucursales.add(self.a["sucursal"], otra_sucursal)
        usd = Moneda.objects.create(codigo_iso="USD", nombre="Dolar")
        cxc_1, cxc_2 = self._cxc("F-1"), self._cxc("F-2")
        en_sucursal = self._cobro([cxc_1, cxc_2], sucursal=self.a["sucursal"])
        en_otra = self._cobro([cxc_2], sucursal=otra_sucursal, moneda=usd)
        sin_moneda = self._cobro([self._cxc("F-3")])  # moneda null: usa la de su cuenta (MXN)

        self.assertEqual(self._ids(COBROS_URL, {"sucursal": otra_sucursal.pk}), [en_otra.pk])
        self.assertEqual(self._ids(COBROS_URL, {"sucursal_id": self.a["sucursal"].pk}), sorted([en_sucursal.pk, sin_moneda.pk]))
        self.assertEqual(self._ids(COBROS_URL, {"moneda": usd.pk}), [en_otra.pk])
        self.assertEqual(self._ids(COBROS_URL, {"moneda_id": self.moneda.pk}), sorted([en_sucursal.pk, sin_moneda.pk]))
        # Dos líneas del mismo cobro no lo repiten.
        self.assertEqual(self._ids(COBROS_URL, {"factura": cxc_2.factura_id}), sorted([en_sucursal.pk, en_otra.pk]))
        self.assertEqual(self._ids(COBROS_URL, {"cxc": cxc_1.pk}), [en_sucursal.pk])
        self.assertEqual(self._ids(COBROS_URL, {"cuenta_por_cobrar": cxc_2.pk}), sorted([en_sucursal.pk, en_otra.pk]))

    def test_un_filtro_que_el_listado_no_aplica_no_se_valida(self):
        """Antes ``?sucursal=abc`` en pagos respondía 400 aunque ``?sucursal=5`` no filtraba."""
        self.assertEqual(self.client_a.get(PAGOS_URL, {"sucursal": "abc"}).status_code, 200)
        self.assertEqual(self.client_a.get(COBROS_URL, {"sucursal": "abc"}).status_code, 400)

    # -- #1646 ----------------------------------------------------------------

    def test_un_id_en_cero_filtra_y_devuelve_la_lista_vacia(self):
        """#1646: ``?sucursal=0`` (o cualquier id en 0) devolvía la lista completa: el
        ``if sucursal:`` descartaba el 0 que el parámetro sí acepta. Ahora 0 filtra."""
        self.a["usuario"].sucursales.add(self.a["sucursal"])
        self._cobro([self._cxc("F-1")])
        con_datos = {
            COBROS_URL: ("cliente", "cuenta_bancaria", "sucursal", "moneda", "factura", "cxc"),
            CXC_URL: ("cliente", "sucursal", "moneda", "factura"),
            FACTURAS_URL: ("cliente", "moneda", "pedido"),
            CUENTAS_BANCARIAS_URL: ("banco", "moneda"),
        }
        for url, params in con_datos.items():
            self.assertNotEqual(self._ids(url, {}), [], url)  # sin filtro sí hay filas
            for param in params:
                with self.subTest(url=url, param=param):
                    self.assertEqual(self._ids(url, {param: 0}), [])
        sin_500 = (
            (PAGOS_URL, "proveedor"), (CUENTAS_POR_PAGAR_URL, "sucursal"), (CUENTAS_POR_PAGAR_URL, "moneda"),
            (FACTURAS_PROVEEDOR_URL, "proveedor"), (POLIZAS_URL, "sucursal"), (POLIZAS_URL, "centro_costo"),
            (MOVIMIENTOS_URL, "cuenta_bancaria"), (NOTAS_CREDITO_URL, "factura"),
            ("/api/v1/finanzas/conciliaciones-bancarias/", "cuenta_bancaria"),
            ("/api/v1/finanzas/alertas-mora/", "cuenta_por_cobrar"),
        )
        for url, param in sin_500:
            with self.subTest(url=url, param=param):
                self.assertEqual(self._ids(url, {param: 0}), [])

    def test_dashboard_con_moneda_en_cero_no_suma_todas_las_monedas(self):  # #1646
        self._cxc("F-1")
        url = "/api/v1/finanzas/dashboard/"
        todas = self.client_a.get(url).json()
        cero = self.client_a.get(url, {"moneda": 0}).json()
        self.assertEqual(todas["cuentas_por_cobrar"]["total_documentos"], 1)
        self.assertEqual(cero["cuentas_por_cobrar"]["total_documentos"], 0)
        self.assertEqual(cero["bancos"]["cuentas"], [])


class FinanzasIssues1517a1529Tests(FinanzasBase):
    """#1517 ids no numéricos → 400; #1518 datos de otra empresa en null; #1519 OC en
    factura de maquila; #1520 origen de póliza por empresa; #1521 CxP cancelada no es
    pendiente; #1528 ordering por partidas; #1529 partidas en orden estable."""

    def test_filtros_por_id_no_numericos_responden_400(self):  # #1517
        c = self._client(self.a["usuario"])
        for url, param in ((CXC_URL, "cliente"), (FACTURAS_URL, "cliente"), (FACTURAS_PROVEEDOR_URL, "oc"),
                           ("/api/v1/finanzas/cuentas-por-pagar/", "proveedor"), (POLIZAS_URL, "origen_id")):
            with self.subTest(url=url, param=param):
                resp = c.get(url, {param: "abc"})
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn(param, resp.json())

    def test_cxc_no_muestra_datos_de_una_factura_de_otra_empresa(self):  # #1518
        ajena = Factura.objects.create(
            empresa=self.b["empresa"], sucursal=self.b["sucursal"], cliente=self.b["cliente"], moneda=self.moneda,
            folio="F-AJENA", subtotal=Decimal("10"), impuestos=Decimal("0"), total=Decimal("10"),
        )
        cxc = CuentaPorCobrar.objects.create(
            empresa=self.a["empresa"], cliente=self.a["cliente"], factura=ajena, total=10, saldo=10,
        )
        data = self._client(self.a["usuario"]).get(f"{CXC_URL}{cxc.pk}/").json()
        for campo in ("factura_folio", "moneda_id", "moneda_codigo", "factura"):
            self.assertIsNone(data.get(campo), campo)

    def test_factura_de_maquila_no_acepta_oc(self):  # #1519
        from types import SimpleNamespace

        from finanzas.api.serializers import FacturaProveedorSerializer

        ser = FacturaProveedorSerializer(instance=SimpleNamespace(salida_maquila_id=7))
        with self.assertRaises(DRFValidationError):
            ser.validate_oc(object())
        self.assertIsNone(ser.validate_oc(None))
        self.assertEqual(FacturaProveedorSerializer(instance=SimpleNamespace(salida_maquila_id=None)).validate_oc(1), 1)

    def test_origen_de_poliza_unico_por_empresa(self):  # #1520
        datos = dict(origen_tipo="Factura", origen_id=999, tipo=Poliza.PolizaTipo.DIARIO, concepto="x")
        Poliza.objects.create(empresa=self.a["empresa"], sucursal=self.a["sucursal"], **datos)
        Poliza.objects.create(empresa=self.b["empresa"], sucursal=self.b["sucursal"], **datos)  # antes: IntegrityError
        with self.assertRaises(IntegrityError), transaction.atomic():
            Poliza.objects.create(empresa=self.a["empresa"], sucursal=self.a["sucursal"], **datos)

    def _factura_proveedor_con_partidas(self, n):
        *_, fp = self._crear_oc_recepcion_y_factura_proveedor(self.a["empresa"], self.a["sucursal"], self.a["usuario"])
        fp.factura_proveedor_detalles.all().delete()
        for i in range(n):
            FacturaProveedorDetalle.objects.create(
                factura_proveedor=fp, descripcion=f"P{i}", cantidad=1, precio_unitario=1)
        return fp

    def test_cxp_cancelada_no_es_saldo_pendiente(self):  # #1521
        fp = self._factura_proveedor_con_partidas(0)
        CuentaPorPagar.objects.filter(factura_proveedor=fp).delete()
        cxp = CuentaPorPagar.objects.create(
            empresa=self.a["empresa"], proveedor=fp.proveedor, factura_proveedor=fp, total=10, saldo=10,
            estatus=CuentaPorPagar.EstatusCxP.CANCELADA,
        )
        resp = self._client(self.a["usuario"]).get("/api/v1/finanzas/cuentas-por-pagar/", {"saldo_pendiente": "true"})
        self.assertEqual(resp.status_code, 200, resp.content)
        datos = resp.json()
        ids = [r["id"] for r in (datos["results"] if isinstance(datos, dict) else datos)]
        self.assertNotIn(cxp.pk, ids)

    def test_ordering_por_partidas_no_repite_y_partidas_en_orden(self):  # #1528, #1529
        fp = self._factura_proveedor_con_partidas(3)
        c = self._client(self.a["usuario"])
        resp = c.get(FACTURAS_PROVEEDOR_URL, {"ordering": "factura_proveedor_detalles"})
        self.assertEqual(resp.status_code, 200, resp.content)
        datos = resp.json()
        ids = [r["id"] for r in (datos["results"] if isinstance(datos, dict) else datos)]
        self.assertEqual(len(ids), len(set(ids)))
        # Los ordenamientos de siempre (campos del serializer) se conservan.
        from finanzas.api.views import FacturaProveedorViewSet

        from rest_framework.request import Request
        from rest_framework.test import APIRequestFactory

        peticion = Request(APIRequestFactory().get(FACTURAS_PROVEEDOR_URL))
        peticion.user = self.a["usuario"]
        vista = FacturaProveedorViewSet(request=peticion, format_kwarg=None, kwargs={}, action="list")
        campos = vista.ordering_fields
        for campo in ("folio", "fecha_emision", "total", "proveedor__nombre"):
            self.assertIn(campo, campos)
        self.assertFalse([c for c in campos if c.startswith("factura_proveedor_detalles")])
        partidas = c.get(f"{FACTURAS_PROVEEDOR_URL}{fp.pk}/").json()["factura_proveedor_detalles"]
        self.assertEqual([p["id"] for p in partidas], sorted(p["id"] for p in partidas))



class MonedaCuentaBancariaEC1005Tests(FinanzasBase):
    """#1552: la moneda de una cuenta con operaciones queda fija (API y admin), y los
    cobros usan su moneda guardada o, si es ``null``, la de su cuenta."""

    def setUp(self):
        self.client_a = self._client(self.a["usuario"])
        self.cuenta = self._crear_cuenta_bancaria(self.a["empresa"])
        self.usd = Moneda.objects.create(codigo_iso="USD", nombre="Dolar")

    def _cobro(self, **extra):
        datos = dict(empresa=self.a["empresa"], cliente=self.a["cliente"], cuenta_bancaria=self.cuenta,
                     sucursal=self.a["sucursal"], total_cobrado=Decimal("100.00"), estatus=Cobro.Estatus.APLICADO)
        datos.update(extra)
        return Cobro.objects.create(**datos)

    def _patch_moneda(self):
        return self.client_a.patch(f"{CUENTAS_BANCARIAS_URL}{self.cuenta.pk}/", {"moneda": self.usd.pk}, format="json")

    def test_sin_operaciones_la_moneda_si_cambia(self):
        resp = self._patch_moneda()
        self.assertEqual(resp.status_code, 200, resp.data)
        self.cuenta.refresh_from_db()
        self.assertEqual(self.cuenta.moneda_id, self.usd.pk)

    def test_con_cobros_pagos_o_movimientos_la_moneda_no_cambia(self):
        proveedor = self._crear_oc_recepcion_y_factura_proveedor(
            self.a["empresa"], self.a["sucursal"], self.a["usuario"])[0]
        operaciones = {
            "cobro": lambda: self._cobro(estatus=Cobro.Estatus.BORRADOR),
            "pago": lambda: Pago.objects.create(
                empresa=self.a["empresa"], proveedor=proveedor, cuenta_bancaria=self.cuenta,
                total_pagado=Decimal("1.00")),
            "movimiento": lambda: MovimientoBancario.objects.create(
                cuenta_bancaria=self.cuenta, concepto="Depósito"),
        }
        for nombre, crear in operaciones.items():
            with self.subTest(nombre):
                with transaction.atomic():
                    crear()
                    resp = self._patch_moneda()
                    self.assertEqual(resp.status_code, 400, resp.data)
                    self.assertIn("moneda", resp.data)
                    self.cuenta.refresh_from_db()
                    self.assertEqual(self.cuenta.moneda_id, self.moneda.pk)
                    transaction.set_rollback(True)

    def test_con_operaciones_se_edita_lo_demas(self):
        self._cobro()
        resp = self.client_a.patch(f"{CUENTAS_BANCARIAS_URL}{self.cuenta.pk}/",
                                   {"alias": "Nuevo", "moneda": self.moneda.pk}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)

    def test_el_admin_aplica_la_misma_regla(self):
        from django.core.exceptions import ValidationError as DjangoValidationError

        self._cobro()
        self.cuenta.moneda = self.usd
        with self.assertRaises(DjangoValidationError) as ctx:
            self.cuenta.full_clean()
        self.assertIn("moneda", ctx.exception.message_dict)

    def test_cobros_exponen_y_agrupan_por_su_moneda(self):
        en_usd = self._cobro(moneda=self.usd, total_cobrado=Decimal("7.00"))
        sin_moneda = self._cobro(moneda=None, total_cobrado=Decimal("5.00"))  # usa la de la cuenta (MXN)
        cuenta_usd = CuentaBancaria.objects.create(
            empresa=self.a["empresa"], banco=self.cuenta.banco, moneda=self.usd, alias="USD")

        listado = self.client_a.get(COBROS_URL).data
        filas = {c["id"]: c for c in (listado["results"] if isinstance(listado, dict) else listado)}
        resumen = self.client_a.get(f"{COBROS_URL}resumen/").data["por_moneda"]
        dashboard_usd = self.client_a.get("/api/v1/finanzas/dashboard/", {"moneda_id": self.usd.pk}).json()

        self.assertEqual(filas[en_usd.pk]["moneda_codigo"], "USD")
        self.assertEqual(filas[sin_moneda.pk]["moneda_codigo"], "MXN")
        por_codigo = {f["moneda_codigo"]: f for f in resumen}
        self.assertEqual((por_codigo["USD"]["cantidad"], por_codigo["USD"]["monto_total"]), (1, "7.00"))
        self.assertEqual((por_codigo["MXN"]["cantidad"], por_codigo["MXN"]["monto_total"]), (1, "5.00"))
        self.assertIsNotNone(cuenta_usd.pk)
        self.assertEqual(dashboard_usd["cobros_periodo"]["cantidad"], 1)


class CatalogosFinanzasContratoTests(FinanzasBase):
    """EC-1011: contrato de los catálogos de Finanzas y del filtro de pólizas por cuenta
    (#1605, #1606, #1607, #1608, #1609, #1610, #1611, #1612, #1614)."""

    BANCOS = "/api/v1/finanzas/bancos/"
    CENTROS = "/api/v1/finanzas/centros-costo/"
    CLIENTES = "/api/v1/finanzas/clientes-contabilidad/"

    def setUp(self):
        self.api = self._client(self.a["usuario"])

    @staticmethod
    def _filas(data):
        return data["results"] if isinstance(data, dict) and "results" in data else data

    def _ids(self, url, **params):
        resp = self.api.get(url, params)
        self.assertEqual(resp.status_code, 200, resp.data)
        return [fila["id"] for fila in self._filas(resp.data)]

    def _cuenta(self, codigo, **extra):
        return CuentaContable.objects.create(empresa=self.a["empresa"], codigo=codigo, nombre=f"Cuenta {codigo}", **extra)

    # --- Filtros de cuentas contables y de los catálogos (#1606, #1608) ---

    def test_nivel_no_entero_responde_400_y_el_entero_filtra(self):
        uno = self._cuenta("1")
        dos = self._cuenta("11", nivel=2, cuenta_padre=uno)
        for valor in ("abc", "1.5", "-1", "٢"):
            with self.subTest(nivel=valor):
                resp = self.api.get(CUENTAS_CONTABLES_URL, {"nivel": valor})
                self.assertEqual((resp.status_code, resp.json()), (400, {"nivel": ["Debe ser un entero válido."]}))
        self.assertEqual(self._ids(CUENTAS_CONTABLES_URL, nivel="2"), [dos.pk])
        self.assertCountEqual(self._ids(CUENTAS_CONTABLES_URL, nivel=" "), [uno.pk, dos.pk])

    def test_tipo_fuera_del_catalogo_responde_400(self):
        caja = self._cuenta("1101", tipo="Activo")
        self._cuenta("4000", tipo="Ingreso")
        for valor in ("xyz", "activo"):
            with self.subTest(tipo=valor):
                resp = self.api.get(CUENTAS_CONTABLES_URL, {"tipo": valor})
                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertEqual(list(resp.json()), ["tipo"])
                self.assertIn("Activo, Pasivo, Capital, Ingreso, Gasto, Costo", resp.json()["tipo"][0])
        self.assertEqual(self._ids(CUENTAS_CONTABLES_URL, tipo="Activo"), [caja.pk])
        self.assertEqual(len(self._ids(CUENTAS_CONTABLES_URL, tipo=" ")), 2)

    def test_activo_de_solo_espacios_no_filtra_en_los_cinco_catalogos(self):
        e = self.a["empresa"]
        self._cuenta("1")
        self._cuenta("2", activo=False)
        CentroCosto.objects.create(empresa=e, codigo="CC1", nombre="Vivo")
        CentroCosto.objects.create(empresa=e, codigo="CC2", nombre="De baja", activo=False)
        banco = Banco.objects.create(empresa=e, nombre="Vivo")
        Banco.objects.create(empresa=e, nombre="De baja", activo=False)
        CuentaBancaria.objects.create(empresa=e, banco=banco, moneda=self.moneda, alias="Viva")
        CuentaBancaria.objects.create(empresa=e, banco=banco, moneda=self.moneda, alias="De baja", activo=False)
        Cliente.objects.create(empresa=e, nombre="Cliente de baja", activo=False)
        for url in (CUENTAS_CONTABLES_URL, self.CENTROS, self.BANCOS, CUENTAS_BANCARIAS_URL, self.CLIENTES):
            with self.subTest(url=url):
                sin_filtro = self._ids(url)
                bajas = self._ids(url, activo="false")
                self.assertTrue(bajas)
                if url == self.CLIENTES:  # sin ``activo``, solo activos
                    self.assertFalse(set(bajas) & set(sin_filtro))
                else:
                    self.assertLessEqual(set(bajas), set(sin_filtro))
                for valor in (" ", "  \t"):
                    self.assertEqual(self._ids(url, activo=valor), sin_filtro)
        # ``acepta_movimientos`` sigue la misma regla.
        self.assertEqual(
            self._ids(CUENTAS_CONTABLES_URL, acepta_movimientos=" "), self._ids(CUENTAS_CONTABLES_URL),
        )

    # --- Altas vacías y ``created_at`` (#1609, #1610) ---

    def test_alta_sin_nombre_responde_400_en_bancos_cuentas_y_centros(self):
        for url in (self.BANCOS, CUENTAS_CONTABLES_URL, self.CENTROS):
            for cuerpo in ({}, {"nombre": ""}, {"nombre": "   "}):
                with self.subTest(url=url, cuerpo=cuerpo):
                    resp = self.api.post(url, cuerpo, format="json")
                    self.assertEqual(resp.status_code, 400, resp.data)
                    self.assertEqual(list(resp.data), ["nombre"])
        resp = self.api.post(self.BANCOS, {"nombre": None}, format="json")
        self.assertEqual((resp.status_code, list(resp.data)), (400, ["nombre"]))
        self.assertFalse(Banco.objects.filter(empresa=self.a["empresa"]).exists())
        self.assertFalse(CuentaContable.objects.filter(empresa=self.a["empresa"]).exists())
        self.assertFalse(CentroCosto.objects.filter(empresa=self.a["empresa"]).exists())

    def test_banco_viejo_sin_nombre_se_edita_y_su_str_es_texto(self):
        viejo = Banco.objects.create(empresa=self.a["empresa"], nombre=None, codigo="002")
        resp = self.api.patch(f"{self.BANCOS}{viejo.pk}/", {"swift": "BNMXMXMM"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(str(viejo), "002")
        sin_nada = Banco.objects.create(empresa=self.a["empresa"])
        self.assertEqual(str(sin_nada), f"Banco {sin_nada.pk}")
        self.assertEqual(str(Banco()), "Banco")

    def test_created_at_no_se_escribe_desde_el_cliente(self):
        antiguo = "2001-01-01T00:00:00Z"
        resp = self.api.post(self.BANCOS, {"nombre": "Banorte", "created_at": antiguo}, format="json")
        self.assertEqual(resp.status_code, 201, resp.data)
        banco = Banco.objects.get(pk=resp.data["id"])
        self.assertNotEqual(banco.created_at.year, 2001)
        cuenta = CuentaBancaria.objects.create(empresa=self.a["empresa"], banco=banco, moneda=self.moneda, alias="Op")
        original = cuenta.created_at
        resp = self.api.patch(f"{CUENTAS_BANCARIAS_URL}{cuenta.pk}/", {"created_at": antiguo}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        cuenta.refresh_from_db()
        self.assertEqual(cuenta.created_at, original)

    def test_ningun_serializer_de_finanzas_escribe_created_at(self):
        """#1610: la regla vive en el modelo (``editable=False``), así que la cumple
        cualquier serializer, también uno nuevo con ``fields = "__all__"``."""
        import finanzas.api.serializers as modulo
        from rest_framework import serializers as drf

        revisados = 0
        for nombre, clase in inspect.getmembers(modulo, inspect.isclass):
            modelo = getattr(getattr(clase, "Meta", None), "model", None)
            if not (issubclass(clase, drf.ModelSerializer) and clase.__module__ == modulo.__name__ and modelo):
                continue
            campo = clase().fields.get("created_at")
            if campo is None:
                continue
            revisados += 1
            with self.subTest(serializer=nombre):
                self.assertTrue(campo.read_only)
        self.assertGreater(revisados, 10)

    # --- Otra empresa = inexistente (#1611) ---

    def test_banco_o_cuenta_contable_de_otra_empresa_responden_como_inexistentes(self):
        banco_a = Banco.objects.create(empresa=self.a["empresa"], nombre="Propio")
        banco_b = Banco.objects.create(empresa=self.b["empresa"], nombre="Ajeno")
        cuenta_b = CuentaContable.objects.create(empresa=self.b["empresa"], codigo="1102", nombre="Bancos")

        def error(campo, valor, **cuerpo):
            resp = self.api.post(
                CUENTAS_BANCARIAS_URL, {"moneda": self.moneda.pk, "alias": "x", campo: valor, **cuerpo}, format="json",
            )
            self.assertEqual(resp.status_code, 400, resp.data)
            self.assertEqual(list(resp.data), [campo])
            return resp.data[campo][0].replace(str(valor), "<id>")

        self.assertEqual(error("banco", banco_b.pk), error("banco", 999999999))
        self.assertEqual(
            error("cuenta_contable", cuenta_b.pk, banco=banco_a.pk),
            error("cuenta_contable", 999999999, banco=banco_a.pk),
        )
        self.assertFalse(CuentaBancaria.objects.filter(empresa=self.a["empresa"]).exists())

    # --- Árbol del plan de cuentas (#1607) ---

    def test_cuenta_padre_no_admite_ciclos(self):
        a = self._cuenta("1")
        b = self._cuenta("11", nivel=2, cuenta_padre=a)
        c = self._cuenta("111", nivel=3, cuenta_padre=b)
        for padre in (a, c):  # ella misma y una subcuenta de su subcuenta
            with self.subTest(padre=padre.codigo):
                resp = self.api.patch(f"{CUENTAS_CONTABLES_URL}{a.pk}/", {"cuenta_padre": padre.pk}, format="json")
                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertEqual(list(resp.data), ["cuenta_padre"])
        a.refresh_from_db()
        self.assertIsNone(a.cuenta_padre_id)

    def test_nivel_coherente_con_la_cuenta_padre(self):
        a = self._cuenta("1")
        b = self._cuenta("11", nivel=2, cuenta_padre=a)
        # Sin ``nivel``, se deriva de la padre; uno distinto responde 400.
        resp = self.api.post(CUENTAS_CONTABLES_URL, {"codigo": "112", "nombre": "D", "cuenta_padre": b.pk}, format="json")
        self.assertEqual((resp.status_code, resp.data["nivel"]), (201, 3))
        resp = self.api.post(
            CUENTAS_CONTABLES_URL, {"codigo": "113", "nombre": "E", "cuenta_padre": b.pk, "nivel": 1}, format="json",
        )
        self.assertEqual((resp.status_code, list(resp.data)), (400, ["nivel"]))
        self.assertIn("Debe ser 3", resp.data["nivel"][0])
        # Moverla bajo otra padre sin mandar nivel lo recalcula.
        suelta = self._cuenta("9", nivel=4)
        resp = self.api.patch(f"{CUENTAS_CONTABLES_URL}{suelta.pk}/", {"cuenta_padre": a.pk}, format="json")
        self.assertEqual((resp.status_code, resp.data["nivel"]), (200, 2))
        # Una cuenta con subcuentas no cambia de nivel si ellas quedan fuera del suyo.
        resp = self.api.patch(f"{CUENTAS_CONTABLES_URL}{a.pk}/", {"nivel": 3}, format="json")
        self.assertEqual((resp.status_code, list(resp.data)), (400, ["nivel"]))
        self.assertIn("Debe ser 1", resp.data["nivel"][0])
        # Sin padre ni subcuentas, cualquier nivel desde 1 (el front lo captura).
        hoja = self._cuenta("8")
        self.assertEqual(self.api.patch(f"{CUENTAS_CONTABLES_URL}{hoja.pk}/", {"nivel": 4}, format="json").status_code, 200)
        self.assertEqual(self.api.patch(f"{CUENTAS_CONTABLES_URL}{hoja.pk}/", {"nivel": 0}, format="json").status_code, 400)

    def test_cuenta_vieja_con_nivel_incoherente_se_edita_si_no_toca_el_arbol(self):
        padre = self._cuenta("1", nivel=5)
        hija = self._cuenta("11", nivel=1, cuenta_padre=padre)
        # El formulario del front reenvía el nivel que ya tenía: no cambia, no se revisa.
        resp = self.api.patch(f"{CUENTAS_CONTABLES_URL}{hija.pk}/", {"nombre": "B2", "nivel": 1}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)

    # --- Borrado protegido (#1605) ---

    def test_borrar_una_cuenta_usada_en_polizas_responde_409_y_no_toca_las_lineas(self):
        usada = self._cuenta("5101")
        libre = self._cuenta("5102")
        poliza = Poliza.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], folio="POL-1", folio_consecutivo=1,
        )
        linea = PolizaDetalle.objects.create(
            poliza=poliza, cuenta_contable=usada, cargo=Decimal("10.00"), abono=Decimal("0"), orden=0,
        )
        resp = self.api.delete(f"{CUENTAS_CONTABLES_URL}{usada.pk}/")
        self.assertEqual(resp.status_code, 409, resp.data)
        self.assertIn("renglones de póliza", str(resp.data["detail"]))
        linea.refresh_from_db()
        self.assertEqual(linea.cuenta_contable_id, usada.pk)
        self.assertEqual(self.api.delete(f"{CUENTAS_CONTABLES_URL}{libre.pk}/").status_code, 204)

    # --- Orden de clientes-contabilidad (#1612) ---

    def test_clientes_contabilidad_ordena_por_nombre_con_desempate_por_id(self):
        e = self.a["empresa"]
        for nombre in ("Zeta", "Alfa", "Alfa", "Beta"):
            Cliente.objects.create(empresa=e, nombre=nombre)
        with CaptureQueriesContext(connection) as ctx:
            ids = self._ids(self.CLIENTES)
        esperados = list(
            Cliente.objects.filter(empresa=e, activo=True).order_by("nombre", "id").values_list("id", flat=True)
        )
        self.assertEqual(ids, esperados)
        listado = [q["sql"] for q in ctx.captured_queries if 'FROM "clientes"' in q["sql"] and "COUNT(" not in q["sql"]]
        self.assertTrue(listado)
        self.assertIn('ORDER BY "clientes"."nombre" ASC, "clientes"."id" ASC', listado[0])

    # --- Pólizas por cuenta contable (#1614) ---

    def test_polizas_filtran_por_cuenta_contable_de_sus_lineas(self):
        e, s = self.a["empresa"], self.a["sucursal"]
        caja, ventas, nueva = self._cuenta("1101"), self._cuenta("4000"), self._cuenta("9999")
        con_dos = Poliza.objects.create(empresa=e, sucursal=s, folio="POL-1", folio_consecutivo=1)
        for orden in (0, 1):
            PolizaDetalle.objects.create(
                poliza=con_dos, cuenta_contable=caja, cargo=Decimal("5.00"), abono=Decimal("0"), orden=orden,
            )
        PolizaDetalle.objects.create(
            poliza=con_dos, cuenta_contable=ventas, cargo=Decimal("0"), abono=Decimal("10.00"), orden=2,
        )
        otra = Poliza.objects.create(empresa=e, sucursal=s, folio="POL-2", folio_consecutivo=2)
        PolizaDetalle.objects.create(
            poliza=otra, cuenta_contable=ventas, cargo=Decimal("1.00"), abono=Decimal("0"), orden=0,
        )
        # Una vez cada póliza, aunque tenga dos líneas en la cuenta; también en el listado ligero.
        self.assertEqual(self._ids(POLIZAS_URL, cuenta_contable=caja.pk), [con_dos.pk])
        self.assertEqual(self._ids(POLIZAS_URL, cuenta_contable_id=caja.pk, ligero="true"), [con_dos.pk])
        self.assertCountEqual(self._ids(POLIZAS_URL, cuenta_contable=ventas.pk), [con_dos.pk, otra.pk])
        self.assertEqual(self._ids(POLIZAS_URL, cuenta_contable=nueva.pk), [])
        resp = self.api.get(POLIZAS_URL, {"cuenta_contable": "abc"})
        self.assertEqual((resp.status_code, resp.json()), (400, {"cuenta_contable": ["Debe ser un entero válido."]}))
        # El filtro no agrega consultas: es una subconsulta de la misma.
        with CaptureQueriesContext(connection) as sin_filtro:
            self.api.get(POLIZAS_URL)
        with CaptureQueriesContext(connection) as con_filtro:
            self.api.get(POLIZAS_URL, {"cuenta_contable": ventas.pk})
        self.assertEqual(len(con_filtro.captured_queries), len(sin_filtro.captured_queries))


class NotaCreditoImportesTests(FinanzasBase):
    """Importes de la nota de crédito: el error del desglose sale en ``non_field_errors``
    (#1618), solo se revalida si algo cambia o se emite (#1619) y ninguno puede ser
    negativo ni el total cero al emitir (#1620)."""

    def setUp(self):
        self.factura = Factura.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"],
            cliente=self.a["cliente"], moneda=self.moneda, total=Decimal("1000.00"),
        )
        self.cxc = CuentaPorCobrar.objects.create(
            empresa=self.a["empresa"], cliente=self.a["cliente"], factura=self.factura,
            total=Decimal("1000.00"), saldo=Decimal("1000.00"),
        )
        self.client_a = self._client(self.a["usuario"])

    def _nota(self, subtotal, impuestos, total, estatus=NotaCredito.Estatus.BORRADOR):
        return NotaCredito.objects.create(
            factura=self.factura, cliente=self.a["cliente"], subtotal=Decimal(subtotal),
            impuestos=Decimal(impuestos), total=Decimal(total), estatus=estatus,
        )

    def _post(self, subtotal, impuestos, total, estatus=NotaCredito.Estatus.EMITIDA):
        return self.client_a.post(NOTAS_CREDITO_URL, {
            "factura": self.factura.pk, "cliente": self.a["cliente"].pk, "estatus": estatus,
            "subtotal": subtotal, "impuestos": impuestos, "total": total,
        }, format="json")

    def _patch(self, nota, cuerpo):
        return self.client_a.patch(f"{NOTAS_CREDITO_URL}{nota.pk}/", cuerpo, format="json")

    def _saldo(self):
        self.cxc.refresh_from_db()
        return self.cxc.saldo

    def test_desglose_que_no_cuadra_sale_en_non_field_errors(self):
        nota = self._nota("100.00", "16.00", "116.00")

        resp = self._patch(nota, {"impuestos": "10.00"})

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(resp.data, {"non_field_errors": [
            "subtotal (100.00) + impuestos (10.00) debe ser igual a total (116.00)."
        ]})
        nota.refresh_from_db()
        self.assertEqual(nota.impuestos, Decimal("16.00"))
        # Corregir los dos importes juntos sí pasa.
        resp = self._patch(nota, {"impuestos": "10.00", "total": "110.00"})
        self.assertEqual(resp.status_code, 200, resp.data)

    def test_timbrar_una_nota_vieja_que_no_cuadra_responde_non_field_errors(self):
        nota = self._nota("0.00", "0.00", "100.00", estatus=NotaCredito.Estatus.EMITIDA)

        resp = self.client_a.post(f"{NOTAS_CREDITO_URL}{nota.pk}/timbrar/", {}, format="json")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(list(resp.data), ["non_field_errors"], resp.data)

    def test_reenviar_estatus_o_importes_sin_cambio_no_revalida_el_desglose(self):
        # Emitida antes de #1549, sin desglose: sus importes ya no se corrigen (#615).
        nota = self._nota("0.00", "0.00", "100.00", estatus=NotaCredito.Estatus.EMITIDA)
        for cuerpo in (
            {"observaciones": "uno", "estatus": "Emitida"},
            {"observaciones": "dos", "estatus": "Emitida", "subtotal": "0.00", "impuestos": "0", "total": "100"},
        ):
            with self.subTest(cuerpo=cuerpo):
                resp = self._patch(nota, cuerpo)
                self.assertEqual(resp.status_code, 200, resp.data)
                nota.refresh_from_db()
                self.assertEqual(nota.observaciones, cuerpo["observaciones"])
        # Cambiar un importe de una Emitida sigue siendo el error de #615, no el del desglose.
        resp = self._patch(nota, {"impuestos": "16.00"})
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(list(resp.data), ["impuestos"], resp.data)

    def test_borrador_viejo_se_edita_pero_no_se_emite_sin_cuadrar(self):
        nota = self._nota("0.00", "0.00", "50.00")

        self.assertEqual(self._patch(nota, {"observaciones": "x", "estatus": "Borrador"}).status_code, 200)
        resp = self._patch(nota, {"estatus": "Emitida"})
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(list(resp.data), ["non_field_errors"], resp.data)
        nota.refresh_from_db()
        self.assertEqual(nota.estatus, NotaCredito.Estatus.BORRADOR)
        self.assertEqual(self._saldo(), Decimal("1000.00"))
        # Con el desglose corregido se emite.
        resp = self._patch(nota, {"subtotal": "50.00", "estatus": "Emitida"})
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(self._saldo(), Decimal("950.00"))

    def test_importe_negativo_responde_400_en_su_campo(self):
        for estatus in (NotaCredito.Estatus.BORRADOR, NotaCredito.Estatus.EMITIDA):
            with self.subTest(estatus=estatus):
                # Cuadra (-10 + 126 = 116), pero el subtotal es negativo.
                resp = self._post("-10.00", "126.00", "116.00", estatus=estatus)
                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertEqual(resp.data, {"subtotal": ["No puede ser negativo."]})

        resp = self._post("-100.00", "-16.00", "-116.00")
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(resp.data, {c: ["No puede ser negativo."] for c in ("subtotal", "impuestos", "total")})
        self.assertFalse(NotaCredito.objects.filter(factura=self.factura).exists())
        self.assertEqual(self._saldo(), Decimal("1000.00"))

        nota = self._nota("100.00", "16.00", "116.00")
        resp = self._patch(nota, {"impuestos": "-16.00", "total": "84.00"})
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(resp.data, {"impuestos": ["No puede ser negativo."]})

    def test_total_cero_se_guarda_en_borrador_pero_no_se_emite(self):
        resp = self._post("0.00", "0.00", "0.00", estatus=NotaCredito.Estatus.BORRADOR)
        self.assertEqual(resp.status_code, 201, resp.data)

        resp = self._post("0.00", "0.00", "0.00")
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(resp.data, {"total": ["El total debe ser mayor a 0 para emitir la nota."]})
        resp = self._patch(NotaCredito.objects.get(factura=self.factura), {"estatus": "Emitida"})
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(list(resp.data), ["total"], resp.data)
        self.assertEqual(self._saldo(), Decimal("1000.00"))


class PagosYCobrosEC1013Tests(FinanzasBase):
    """Pagos con cuenta inactiva (#1621), sucursal en CxP y CxC (#1622), errores por el
    folio de la factura (#1623), facturas de proveedor sin CxP (#1624) y un solo texto
    para la cuenta repetida (#1625)."""

    def setUp(self):
        self.client_a = self._client(self.a["usuario"])
        self.cuenta = self._crear_cuenta_bancaria(self.a["empresa"])

    def _cxp(self, folio="FP-1", total="100.00", tenant=None):
        tenant = tenant or self.a
        proveedor, *_, factura = self._crear_oc_recepcion_y_factura_proveedor(
            tenant["empresa"], tenant["sucursal"], tenant["usuario"])
        FacturaProveedor.objects.filter(pk=factura.pk).update(
            folio=folio, total=Decimal(total), estatus=FacturaProveedor.FacturaProveedorStatus.REGISTRADA,
        )
        return CuentaPorPagar.objects.create(
            empresa=self.a["empresa"], proveedor=proveedor, factura_proveedor_id=factura.pk,
            total=Decimal(total), saldo=Decimal(total),
        )

    def _cxc(self, folio="F-1", total="100.00"):
        factura = Factura.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], cliente=self.a["cliente"],
            moneda=self.moneda, folio=folio, total=Decimal(total),
        )
        return CuentaPorCobrar.objects.create(
            empresa=self.a["empresa"], cliente=self.a["cliente"], factura=factura,
            total=Decimal(total), saldo=Decimal(total),
        )

    def _pago(self, cxps, importe="10.00", estatus="Aplicado", cuenta=None):
        return self.client_a.post(PAGOS_URL, {
            "proveedor": cxps[0].proveedor_id, "cuenta_bancaria": (cuenta or self.cuenta).pk, "estatus": estatus,
            "total_pagado": str(Decimal(importe) * len(cxps)), "fecha_pago": "2026-03-06",
            "pago_detalles": [{"cxp": c.pk, "importe_aplicado": importe} for c in cxps],
        }, format="json")

    def _cobro(self, cxcs, importe="10.00", estatus="Aplicado"):
        return self.client_a.post(COBROS_URL, {
            "cliente": self.a["cliente"].pk, "cuenta_bancaria": self.cuenta.pk, "estatus": estatus,
            "total_cobrado": str(Decimal(importe) * len(cxcs)), "fecha_cobro": "2026-03-06",
            "cobro_detalles": [{"cxc": c.pk, "importe_aplicado": importe} for c in cxcs],
        }, format="json")

    @staticmethod
    def _filas(data):
        return data["results"] if isinstance(data, dict) and "results" in data else data

    # -- #1621 ---------------------------------------------------------------
    def test_1621_pago_con_cuenta_inactiva_responde_400(self):
        cxp = self._cxp()
        inactiva = CuentaBancaria.objects.create(
            empresa=self.a["empresa"], banco=self.cuenta.banco, moneda=self.moneda, alias="Cuenta dada de baja",
            activo=False,
        )

        resp = self._pago([cxp], cuenta=inactiva)

        # Como una cuenta de otra empresa o inexistente (igual que en cobros).
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(list(resp.data), ["cuenta_bancaria"], resp.data)
        self.assertFalse(Pago.objects.exists())

    def test_1621_borrador_cuya_cuenta_se_desactivo_no_se_aplica(self):
        cxp = self._cxp()
        creado = self._pago([cxp], estatus="Borrador")
        self.assertEqual(creado.status_code, 201, creado.data)
        CuentaBancaria.objects.filter(pk=self.cuenta.pk).update(activo=False)
        saldo_banco = CuentaBancaria.objects.get(pk=self.cuenta.pk).saldo_actual

        resp = self.client_a.patch(f"{PAGOS_URL}{creado.data['id']}/", {"estatus": "Aplicado"}, format="json")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(resp.data, {"cuenta_bancaria": ["La cuenta bancaria está inactiva."]})
        cxp.refresh_from_db()
        self.assertEqual(cxp.saldo, Decimal("100.00"))
        self.assertEqual(CuentaBancaria.objects.get(pk=self.cuenta.pk).saldo_actual, saldo_banco)
        self.assertFalse(MovimientoBancario.objects.filter(pago_id=creado.data["id"]).exists())
        self.assertEqual(Pago.objects.get(pk=creado.data["id"]).estatus, Pago.Estatus.BORRADOR)

    # -- #1622 ---------------------------------------------------------------
    def test_1622_cxp_y_cxc_traen_la_sucursal_de_su_factura(self):
        cxp, cxc = self._cxp(), self._cxc()
        sucursal = self.a["sucursal"]
        esperado = {"sucursal_id": sucursal.pk, "sucursal_nombre": sucursal.nombre, "sucursal_codigo": sucursal.codigo}
        for url, obj in ((CUENTAS_POR_PAGAR_URL, cxp), (CXC_URL, cxc)):
            with self.subTest(url=url):
                fila = self._filas(self.client_a.get(url).data)[0]
                detalle = self.client_a.get(f"{url}{obj.pk}/").data
                for datos in (fila, detalle):
                    self.assertEqual({c: datos[c] for c in esperado}, esperado)
                # ``?sucursal=``: la de la factura; otra no trae nada; no entero → 400.
                self.assertEqual(len(self._filas(self.client_a.get(url, {"sucursal": sucursal.pk}).data)), 1)
                self.assertEqual(self._filas(self.client_a.get(url, {"sucursal": self.b["sucursal"].pk}).data), [])
                resp = self.client_a.get(url, {"sucursal": "abc"})
                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertEqual(resp.json(), {"sucursal": ["Debe ser un entero válido."]})

    def test_1622_factura_de_otra_empresa_deja_la_sucursal_en_null(self):
        cxp = self._cxp(tenant=self.b)  # #1518: CxP de A con factura de B
        fila = self._filas(self.client_a.get(CUENTAS_POR_PAGAR_URL).data)[0]
        self.assertEqual(fila["id"], cxp.pk)
        self.assertEqual(
            (fila["sucursal_id"], fila["sucursal_nombre"], fila["sucursal_codigo"]), (None, None, None))

    def test_1622_listado_de_cxp_sin_consultas_por_fila(self):
        self._cxp("FP-1")
        self.client_a.get(CUENTAS_POR_PAGAR_URL)  # calienta sesión y permisos
        with CaptureQueriesContext(connection) as una:
            self.client_a.get(CUENTAS_POR_PAGAR_URL)
        self._cxp("FP-2")
        self._cxp("FP-3")
        with CaptureQueriesContext(connection) as tres:
            data = self._filas(self.client_a.get(CUENTAS_POR_PAGAR_URL).data)
        self.assertEqual(len(data), 3)
        self.assertGreater(len(una), 0)
        self.assertEqual(len(tres), len(una))

    # -- #1623 y #1625 -------------------------------------------------------
    def test_1623_importe_excedido_nombra_la_factura(self):
        resp = self._pago([self._cxp("FP-7")], importe="150.00")
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(resp.data, {"pago_detalles": ["Importe 150.00 excede saldo 100.00 de la CxP de la factura FP-7."]})

        resp = self._cobro([self._cxc("F-7")], importe="150.00")
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(resp.data, {"cobro_detalles": ["Importe 150.00 excede saldo 100.00 de la CxC de la factura F-7."]})

    def test_1625_cuenta_repetida_con_el_mismo_texto_al_validar_y_al_aplicar(self):
        uno, dos = self._cxc("F-1"), self._cxc("F-2")
        creado = self._cobro([uno, dos], estatus="Borrador")
        self.assertEqual(creado.status_code, 201, creado.data)
        al_validar = self._cobro([uno, uno], estatus="Borrador").data["cobro_detalles"]
        # Un Borrador anterior a #1556 con la CxC repetida: lo detecta el servicio al aplicar.
        CobroDetalle.objects.filter(cobro_id=creado.data["id"], cxc=dos).update(cxc=uno)

        resp = self.client_a.patch(f"{COBROS_URL}{creado.data['id']}/", {"estatus": "Aplicado"}, format="json")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(resp.data["cobro_detalles"], al_validar)
        self.assertEqual(al_validar, ["La CxC de la factura F-1 aparece más de una vez en el cobro."])

        cxp = self._cxp("FP-1")
        resp = self._pago([cxp, cxp])
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(resp.data["pago_detalles"], ["La CxP de la factura FP-1 aparece más de una vez en el pago."])

    def test_1625_varias_repetidas_se_enumeran(self):
        uno, dos = self._cxc("F-1"), self._cxc("F-2")
        resp = self._cobro([uno, dos, uno, dos], estatus="Borrador")
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(resp.data["cobro_detalles"], [
            "La CxC de la factura F-1 y la CxC de la factura F-2 aparecen más de una vez en el cobro."
        ])

    # -- #1624 ---------------------------------------------------------------
    def test_1624_facturas_de_proveedor_sin_cxp(self):
        con_cxp = self._cxp("FP-1").factura_proveedor
        cancelada = self._cxp("FP-2")
        CuentaPorPagar.objects.filter(pk=cancelada.pk).update(estatus=CuentaPorPagar.EstatusCxP.CANCELADA)
        sin_cxp = self._cxp("FP-3").factura_proveedor
        CuentaPorPagar.objects.filter(factura_proveedor=sin_cxp).delete()

        def ids(**params):
            resp = self.client_a.get(FACTURAS_PROVEEDOR_URL, params)
            self.assertEqual(resp.status_code, 200, resp.data)
            return sorted(f["id"] for f in self._filas(resp.data))

        # Una CxP Cancelada también cuenta: el alta de otra se rechaza (``uq_cxp_factura_proveedor``).
        self.assertEqual(ids(sin_cxp="true"), [sin_cxp.pk])
        self.assertEqual(ids(sin_cxp="false"), sorted([con_cxp.pk, cancelada.factura_proveedor_id]))
        self.assertEqual(ids(sin_cxp=" "), ids())
        resp = self.client_a.get(FACTURAS_PROVEEDOR_URL, {"sin_cxp": "quizas"})
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(resp.json(), {"sin_cxp": ["Debe ser true o false."]})
        # Una sola consulta más barata o igual: el filtro es un ``NOT EXISTS`` en la misma.
        with CaptureQueriesContext(connection) as sin_filtro:
            self.client_a.get(FACTURAS_PROVEEDOR_URL)
        with CaptureQueriesContext(connection) as con_filtro:
            self.client_a.get(FACTURAS_PROVEEDOR_URL, {"sin_cxp": "true"})
        self.assertGreater(len(con_filtro), 0)
        self.assertLessEqual(len(con_filtro), len(sin_filtro))


class IdempotencyKeyAltasEC1031Tests(FinanzasBase):
    """EC-1031: ``Idempotency-Key`` opcional en ``POST cobros/`` y ``POST pagos/``."""

    def setUp(self):
        self.cuenta = self._crear_cuenta_bancaria(self.a["empresa"])

    def _cxc(self, total="100.00"):
        factura = Factura.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], cliente=self.a["cliente"], moneda=self.moneda,
        )
        return CuentaPorCobrar.objects.create(
            empresa=self.a["empresa"], cliente=self.a["cliente"], factura=factura,
            total=Decimal(total), saldo=Decimal(total),
        )

    def _body_cobro(self, cxc, importe="40.00", estatus=None):
        body = {
            "cliente": self.a["cliente"].pk, "cuenta_bancaria": self.cuenta.pk, "total_cobrado": importe,
            "cobro_detalles": [{"cxc": cxc.pk, "importe_aplicado": importe}],
        }
        if estatus:
            body["estatus"] = estatus
        return body

    def _post(self, url, body, clave=None, user=None):
        headers = {} if clave is None else {"Idempotency-Key": str(clave)}
        return self._client(user or self.a["usuario"]).post(url, body, format="json", headers=headers)

    def _cxp(self):
        proveedor, *_, factura = self._crear_oc_recepcion_y_factura_proveedor(
            self.a["empresa"], self.a["sucursal"], self.a["usuario"])
        return CuentaPorPagar.objects.create(
            empresa=self.a["empresa"], proveedor=proveedor, factura_proveedor=factura,
            total=Decimal("100.00"), saldo=Decimal("100.00"),
        )

    # -- sin encabezado --------------------------------------------------------

    def test_sin_encabezado_cada_post_crea_un_cobro_como_antes(self):
        from finanzas.models import ClaveIdempotencia
        cxc = self._cxc()
        body = self._body_cobro(cxc, estatus=Cobro.Estatus.BORRADOR)

        r1, r2 = self._post(COBROS_URL, body), self._post(COBROS_URL, body)

        self.assertEqual((r1.status_code, r2.status_code), (201, 201), (r1.data, r2.data))
        self.assertNotEqual(r1.data["id"], r2.data["id"])
        self.assertFalse(ClaveIdempotencia.objects.exists())

    # -- primera vez y repetición ---------------------------------------------

    def test_cobro_aplicado_repetido_con_la_misma_clave_no_cobra_dos_veces(self):
        cxc = self._cxc()
        clave = uuid.uuid4()
        body = self._body_cobro(cxc)

        primero = self._post(COBROS_URL, body, clave)
        repetido = self._post(COBROS_URL, body, clave)

        self.assertEqual(primero.status_code, 201, primero.data)
        self.assertEqual(repetido.status_code, 201, repetido.data)
        self.assertEqual(repetido.data, primero.data)
        self.assertEqual(Cobro.objects.filter(empresa=self.a["empresa"]).count(), 1)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("60.00"))  # se aplicó una sola vez

    def test_cobro_borrador_con_clave_y_repeticion(self):
        cxc = self._cxc()
        clave = uuid.uuid4()
        body = self._body_cobro(cxc, estatus=Cobro.Estatus.BORRADOR)

        primero = self._post(COBROS_URL, body, clave)
        repetido = self._post(COBROS_URL, body, clave)

        self.assertEqual(primero.status_code, 201, primero.data)
        self.assertEqual(primero.data["estatus"], Cobro.Estatus.BORRADOR)
        self.assertIsNone(primero.data["folio"])
        self.assertEqual((repetido.status_code, repetido.data), (201, primero.data))
        self.assertEqual(Cobro.objects.filter(empresa=self.a["empresa"]).count(), 1)
        self.assertEqual(CobroDetalle.objects.filter(cobro_id=primero.data["id"]).count(), 1)

    def test_pago_repetido_con_la_misma_clave_no_crea_otro(self):
        cxp = self._cxp()
        clave = uuid.uuid4()
        body = {
            "proveedor": cxp.proveedor_id, "cuenta_bancaria": self.cuenta.pk, "total_pagado": "30.00",
            "estatus": Pago.Estatus.BORRADOR,
            "pago_detalles": [{"cxp": cxp.pk, "importe_aplicado": "30.00"}],
        }

        primero = self._post(PAGOS_URL, body, clave)
        repetido = self._post(PAGOS_URL, body, clave)

        self.assertEqual(primero.status_code, 201, primero.data)
        self.assertEqual((repetido.status_code, repetido.data), (201, primero.data))
        self.assertEqual(Pago.objects.filter(empresa=self.a["empresa"]).count(), 1)

    def test_repeticion_no_valida_otra_vez_ni_crea_aunque_el_saldo_ya_no_alcance(self):
        cxc = self._cxc(total="40.00")
        clave = uuid.uuid4()
        body = self._body_cobro(cxc)  # aplica los 40 y deja la CxC en 0
        primero = self._post(COBROS_URL, body, clave)

        repetido = self._post(COBROS_URL, body, clave)

        self.assertEqual((repetido.status_code, repetido.data), (201, primero.data))
        self.assertEqual(Cobro.objects.filter(empresa=self.a["empresa"]).count(), 1)

    def test_repeticion_en_carrera_resuelve_por_la_restriccion_unica(self):
        """La perdedora de una carrera ve la reserva ya confirmada al insertar: la
        rama ``IntegrityError`` responde el documento y no crea otro."""
        from finanzas.models import ClaveIdempotencia
        from finanzas.api.idempotencia import huella_del_body
        cxc = self._cxc()
        body = self._body_cobro(cxc, estatus=Cobro.Estatus.BORRADOR)
        primero = self._post(COBROS_URL, body)
        clave = uuid.uuid4()
        ClaveIdempotencia.objects.create(
            empresa=self.a["empresa"], usuario=self.a["usuario"], endpoint="finanzas.cobros", clave=clave,
            huella=huella_del_body(body), objeto_id=primero.data["id"], status_code=201,
        )

        resp = self._post(COBROS_URL, body, clave)

        self.assertEqual((resp.status_code, resp.data), (201, primero.data))
        self.assertEqual(Cobro.objects.filter(empresa=self.a["empresa"]).count(), 1)

    # -- errores ----------------------------------------------------------------

    def test_misma_clave_con_otro_body_es_400_y_no_crea(self):
        cxc = self._cxc()
        clave = uuid.uuid4()
        self._post(COBROS_URL, self._body_cobro(cxc, "40.00", Cobro.Estatus.BORRADOR), clave)

        resp = self._post(COBROS_URL, self._body_cobro(cxc, "50.00", Cobro.Estatus.BORRADOR), clave)

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(resp.json(), {"idempotency_key": [
            "Este cobro ya se registró con otros datos. Revisa el listado antes de registrar otro."]})
        self.assertEqual(resp["X-Error-Code"], "idempotency_mismatch")  # #1639
        self.assertEqual(Cobro.objects.filter(empresa=self.a["empresa"]).count(), 1)

    def test_mensajes_del_pago_hablan_de_pago(self):
        cxp = self._cxp()
        clave = uuid.uuid4()
        body = {
            "proveedor": cxp.proveedor_id, "cuenta_bancaria": self.cuenta.pk, "total_pagado": "30.00",
            "estatus": Pago.Estatus.BORRADOR, "pago_detalles": [{"cxp": cxp.pk, "importe_aplicado": "30.00"}],
        }
        primero = self._post(PAGOS_URL, body, clave)

        otro_body = self._post(PAGOS_URL, {**body, "total_pagado": "31.00"}, clave)
        mal_formada = self._post(PAGOS_URL, body, "no-es-uuid")
        Pago.objects.filter(pk=primero.data["id"]).delete()
        borrado = self._post(PAGOS_URL, body, clave)

        self.assertEqual((otro_body.status_code, otro_body.json()), (400, {"idempotency_key": [
            "Este pago ya se registró con otros datos. Revisa el listado antes de registrar otro."]}))
        self.assertEqual((mal_formada.status_code, mal_formada.json()), (400, {"idempotency_key": [
            "No se pudo registrar el pago. Recarga la página e inténtalo de nuevo."]}))
        self.assertEqual((borrado.status_code, borrado.json()), (409, {
            "detail": "El pago registrado con este envío ya fue eliminado."}))
        # #1639: el código estable de cada uno, en el encabezado; el cuerpo no cambia.
        self.assertEqual(
            [r["X-Error-Code"] for r in (otro_body, mal_formada, borrado)],
            ["idempotency_mismatch", "idempotency_key_invalid", "idempotency_conflict"],
        )

    def test_clave_que_no_es_uuid_es_400_y_no_crea(self):
        cxc = self._cxc()
        resp = self._post(COBROS_URL, self._body_cobro(cxc, estatus=Cobro.Estatus.BORRADOR), "no-es-uuid")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(
            [str(m) for m in resp.data["idempotency_key"]],
            ["No se pudo registrar el cobro. Recarga la página e inténtalo de nuevo."],
        )
        self.assertEqual(resp["X-Error-Code"], "idempotency_key_invalid")  # #1639
        self.assertFalse(Cobro.objects.exists())

    def test_los_demas_errores_no_traen_codigo_y_cors_lo_expone(self):
        """#1639: ``X-Error-Code`` solo en los errores del alta idempotente y el 409 de
        concurrencia; un 400 de validación del alta no lo trae. CORS lo expone: el front
        vive en otro origen."""
        from django.conf import settings

        self.assertIn("X-Error-Code", settings.CORS_EXPOSE_HEADERS)
        cxc = self._cxc(total="10.00")
        rechazada = self._post(COBROS_URL, self._body_cobro(cxc, "40.00"), uuid.uuid4())  # excede el saldo
        self.assertEqual(rechazada.status_code, 400, rechazada.data)
        self.assertNotIn("X-Error-Code", rechazada)

    def test_alta_rechazada_no_consume_la_clave(self):
        from finanzas.models import ClaveIdempotencia
        cxc = self._cxc(total="10.00")
        clave = uuid.uuid4()

        rechazada = self._post(COBROS_URL, self._body_cobro(cxc, "40.00"), clave)  # excede el saldo
        corregida = self._post(COBROS_URL, self._body_cobro(cxc, "10.00"), clave)

        self.assertEqual(rechazada.status_code, 400, rechazada.data)
        self.assertEqual(corregida.status_code, 201, corregida.data)
        self.assertEqual(ClaveIdempotencia.objects.get(clave=clave).objeto_id, corregida.data["id"])

    def test_documento_borrado_despues_responde_409_y_no_lo_recrea(self):
        cxc = self._cxc()
        clave = uuid.uuid4()
        body = self._body_cobro(cxc, estatus=Cobro.Estatus.BORRADOR)
        primero = self._post(COBROS_URL, body, clave)
        Cobro.objects.filter(pk=primero.data["id"]).delete()

        resp = self._post(COBROS_URL, body, clave)

        self.assertEqual((resp.status_code, resp.json()), (409, {
            "detail": "El cobro registrado con este envío ya fue eliminado."}))
        self.assertFalse(Cobro.objects.exists())

    # -- alcance ---------------------------------------------------------------

    def test_la_misma_clave_de_otro_usuario_de_la_empresa_crea_su_propio_cobro(self):
        otro = self._usuario_sin_cancelar()
        cxc = self._cxc()
        clave = uuid.uuid4()
        body = self._body_cobro(cxc, estatus=Cobro.Estatus.BORRADOR)

        r1 = self._post(COBROS_URL, body, clave)
        r2 = self._post(COBROS_URL, body, clave, user=otro)

        self.assertEqual((r1.status_code, r2.status_code), (201, 201), (r1.data, r2.data))
        self.assertNotEqual(r1.data["id"], r2.data["id"])

    def test_la_misma_clave_en_otra_empresa_no_devuelve_el_cobro_ajeno(self):
        cxc = self._cxc()
        clave = uuid.uuid4()
        self._post(COBROS_URL, self._body_cobro(cxc, estatus=Cobro.Estatus.BORRADOR), clave)
        cuenta_b = self._crear_cuenta_bancaria(self.b["empresa"])

        resp = self._post(COBROS_URL, {
            "cliente": self.b["cliente"].pk, "cuenta_bancaria": cuenta_b.pk, "total_cobrado": "40.00",
            "estatus": Cobro.Estatus.BORRADOR,
        }, clave, user=self.b["usuario"])

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(Cobro.objects.get(pk=resp.data["id"]).empresa_id, self.b["empresa"].pk)

    def test_repeticion_de_un_cobro_cancelado_despues_responde_201_con_su_estado_actual(self):
        cxc = self._cxc()
        clave = uuid.uuid4()
        body = self._body_cobro(cxc)
        primero = self._post(COBROS_URL, body, clave)
        self.assertEqual(primero.data["estatus"], Cobro.Estatus.APLICADO)
        cancelado = self._client(self.a["usuario"]).post(
            f"{COBROS_URL}{primero.data['id']}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json")
        self.assertEqual(cancelado.status_code, 200, cancelado.data)

        repetido = self._post(COBROS_URL, body, clave)

        self.assertEqual(repetido.status_code, 201, repetido.data)
        self.assertEqual((repetido.data["id"], repetido.data["estatus"]), (primero.data["id"], Cobro.Estatus.CANCELADO))
        self.assertEqual(Cobro.objects.filter(empresa=self.a["empresa"]).count(), 1)

    def test_repeticion_de_un_cobro_que_ya_no_ve_por_sucursal_es_404_como_el_detalle(self):
        cxc = self._cxc()  # factura de la sucursal MTY de ``a``
        clave = uuid.uuid4()
        body = self._body_cobro(cxc, estatus=Cobro.Estatus.BORRADOR)
        primero = self._post(COBROS_URL, body, clave)
        self.assertEqual(primero.status_code, 201, primero.data)
        # Pierde MTY: ahora sólo ve otra sucursal de la misma empresa.
        otra = Sucursal.objects.create(empresa=self.a["empresa"], codigo="SAL", nombre="SAL")
        usuario = self.a["usuario"]
        usuario.sucursal_default = otra
        usuario.save(update_fields=["sucursal_default"])

        repetido = self._post(COBROS_URL, body, clave)
        detalle = self._client(usuario).get(f"{COBROS_URL}{primero.data['id']}/")

        self.assertEqual(detalle.status_code, 404)
        self.assertEqual((repetido.status_code, repetido.json()), (404, detalle.json()))
        self.assertEqual(Cobro.objects.filter(empresa=self.a["empresa"]).count(), 1)

    def test_la_misma_clave_en_cobros_y_pagos_no_se_cruza(self):
        cxc, cxp = self._cxc(), self._cxp()
        clave = uuid.uuid4()

        cobro = self._post(COBROS_URL, self._body_cobro(cxc, estatus=Cobro.Estatus.BORRADOR), clave)
        pago = self._post(PAGOS_URL, {
            "proveedor": cxp.proveedor_id, "cuenta_bancaria": self.cuenta.pk, "total_pagado": "30.00",
            "estatus": Pago.Estatus.BORRADOR, "pago_detalles": [{"cxp": cxp.pk, "importe_aplicado": "30.00"}],
        }, clave)

        self.assertEqual((cobro.status_code, pago.status_code), (201, 201), (cobro.data, pago.data))
        self.assertTrue(Pago.objects.filter(pk=pago.data["id"]).exists())

    def test_preflight_cors_acepta_el_encabezado(self):
        from django.conf import settings
        origen = settings.FRONTEND_ORIGINS_PRODUCCION[0]
        for url in (COBROS_URL, PAGOS_URL):
            with self.subTest(url):
                resp = APIClient().options(
                    url, HTTP_ORIGIN=origen, HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
                    HTTP_ACCESS_CONTROL_REQUEST_HEADERS="content-type,idempotency-key",
                )
                self.assertEqual(resp["Access-Control-Allow-Origin"], origen)
                permitidos = resp["Access-Control-Allow-Headers"].split(", ")
                self.assertIn("idempotency-key", permitidos)
                self.assertIn("authorization", permitidos)  # los de siempre siguen


class IdempotencyKeyConcurrenciaEC1031Tests(TransactionTestCase):
    """EC-1031 con dos conexiones a Postgres (un hilo cada una): dos ``POST cobros/``
    con la misma ``Idempotency-Key``. El hilo ``A`` se detiene dentro de su alta, con
    la reserva de la clave hecha y sin confirmar; ``B`` arranca entonces y su reserva
    choca con la de ``A`` en el índice único.

    Todas las esperas tienen tope (``ESPERA``) y ``A`` se suelta siempre en ``finally``:
    la prueba no puede colgar la suite."""

    # Como las clases de concurrencia de ``compras``: TransactionTestCase vacía las
    # tablas al terminar; ``serialized_rollback`` repone el contenido inicial para que
    # ``--keepdb`` y las clases siguientes no encuentren la base vacía.
    serialized_rollback = True
    ESPERA = 10
    PAUSA = 0.6

    def setUp(self):
        super().setUp()
        moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        self.empresa = Empresa.objects.create(codigo="idem", razon_social="Idem SA")
        sucursal = Sucursal.objects.create(empresa=self.empresa, codigo="MTY", nombre="MTY")
        self.cliente = Cliente.objects.create(empresa=self.empresa, nombre="Cliente idem", correo="c@idem.test")
        self.usuario = Usuario.objects.create(
            username="idem@idem.test", email="idem@idem.test", empresa=self.empresa,
            sucursal_default=sucursal, is_admin_empresa=True,
        )
        banco = Banco.objects.create(empresa=self.empresa, nombre="Banco idem")
        self.cuenta = CuentaBancaria.objects.create(empresa=self.empresa, banco=banco, moneda=moneda, alias="Operativa")
        self.body = {"cliente": self.cliente.pk, "cuenta_bancaria": self.cuenta.pk, "total_cobrado": "10.00",
                     "estatus": Cobro.Estatus.BORRADOR}
        self.clave = str(uuid.uuid4())

    def _fixture_teardown(self):
        super()._fixture_teardown()
        for alias in self._databases_names(include_mirrors=False):
            contenido = getattr(connections[alias], "_test_serialized_contents", None)
            if contenido:
                connections[alias].creation.deserialize_db_from_string(contenido)

    def _en_hilo(self, nombre, resultados):
        def correr():
            try:
                api = APIClient()
                api.force_authenticate(self.usuario)
                resultados[f"{nombre}_inicio"] = time.perf_counter()
                resultados[nombre] = api.post(COBROS_URL, self.body, format="json",
                                              headers={"Idempotency-Key": self.clave})
                resultados[f"{nombre}_fin"] = time.perf_counter()
            finally:
                connection.close()
        hilo = threading.Thread(target=correr, name=nombre, daemon=True)
        hilo.start()
        return hilo

    def _detener_a(self, dentro, soltar, momentos, *, revertir=False):
        """Envuelve ``perform_create``: en el hilo ``A``, ya creado el cobro (y la
        reserva hecha), avisa con ``dentro`` y espera ``soltar``; anota ``liberado``
        antes de salir, todavía dentro de su transacción. Con ``revertir`` falla
        después, y toda la transacción de ``A`` (reserva incluida) se revierte."""
        original = CobroViewSet.perform_create

        def envuelto(viewset, serializer):
            original(viewset, serializer)
            if threading.current_thread().name == "A":
                dentro.set()
                soltar.wait(self.ESPERA)
                momentos["liberado"] = time.perf_counter()
                if revertir:
                    raise DRFValidationError({"detalle": "Falla simulada."})

        return patch.object(CobroViewSet, "perform_create", envuelto)

    def _correr_carrera(self, *, revertir=False, soltar_tras_b=False):
        dentro, soltar, momentos, resultados = threading.Event(), threading.Event(), {}, {}
        with self._detener_a(dentro, soltar, momentos, revertir=revertir):
            a = self._en_hilo("A", resultados)
            b = None
            try:
                self.assertTrue(dentro.wait(self.ESPERA), "A no llegó a su alta.")
                b = self._en_hilo("B", resultados)
                if soltar_tras_b:
                    b.join(self.ESPERA)
                else:
                    time.sleep(self.PAUSA)  # B ya está esperando en la reserva
            finally:
                soltar.set()
                a.join(self.ESPERA)
                if b is not None:
                    b.join(self.ESPERA)
        self.assertFalse(a.is_alive() or (b is not None and b.is_alive()), "Un hilo no terminó.")
        return resultados, momentos

    def test_la_segunda_espera_a_la_primera_y_repite_su_respuesta(self):
        resultados, momentos = self._correr_carrera()

        a, b = resultados["A"], resultados["B"]
        self.assertEqual((a.status_code, b.status_code), (201, 201), (a.content, b.content))
        self.assertEqual(b.json(), a.json())
        self.assertEqual(Cobro.objects.filter(empresa=self.empresa).count(), 1)
        # B arrancó con A detenida y sólo terminó después de que A confirmó.
        self.assertLess(resultados["B_inicio"], momentos["liberado"])
        self.assertGreater(resultados["B_fin"], momentos["liberado"])

    def test_si_la_primera_revierte_la_segunda_crea_el_cobro(self):
        resultados, momentos = self._correr_carrera(revertir=True)

        a, b = resultados["A"], resultados["B"]
        self.assertEqual((a.status_code, b.status_code), (400, 201), (a.content, b.content))
        self.assertEqual(list(Cobro.objects.filter(empresa=self.empresa).values_list("pk", flat=True)),
                         [b.json()["id"]])
        self.assertLess(resultados["B_inicio"], momentos["liberado"])
        self.assertGreater(resultados["B_fin"], momentos["liberado"])
        from finanzas.models import ClaveIdempotencia
        self.assertEqual(ClaveIdempotencia.objects.get().objeto_id, b.json()["id"])

    def test_la_espera_por_la_reserva_tiene_tope_y_responde_409_reintentable(self):
        with patch.object(CobroViewSet, "lock_timeout_reserva_ms", 300):
            resultados, momentos = self._correr_carrera(soltar_tras_b=True)

        a, b = resultados["A"], resultados["B"]
        self.assertEqual((a.status_code, b.status_code), (201, 409), (a.content, b.content))
        self.assertEqual(b.json(), [CONCURRENT_OPERATION_MESSAGE])
        self.assertEqual(b["X-Error-Code"], "operacion_concurrente")  # #1639: reintentable
        # B se rindió sin esperar a que A terminara.
        self.assertLess(resultados["B_fin"], momentos["liberado"])
        self.assertEqual(Cobro.objects.filter(empresa=self.empresa).count(), 1)
        # El reintento de B, ya confirmado A, repite su respuesta.
        api = APIClient()
        api.force_authenticate(self.usuario)
        otra = api.post(COBROS_URL, self.body, format="json", headers={"Idempotency-Key": self.clave})
        self.assertEqual((otra.status_code, otra.json()), (201, a.json()))


# -- EC-1025: velocidad sin perder información -------------------------------------------


class VelocidadSinPerderInformacionEC1025Tests(FinanzasBase):
    """EC-1025: los endpoints responden lo mismo con menos consultas. Fija lo que la
    optimización garantiza: consultas que no crecen con los renglones, columnas pesadas
    (el PDF de la factura de proveedor, los tokens cifrados de la cuenta) que no se leen,
    el alcance por sucursal sin viaje aparte, la regla de empresa de las CxC en el
    dashboard y la paginación opcional de los listados."""

    BASE = "/api/v1/finanzas/"
    PAGINABLES = (
        "clientes-contabilidad/", "cuentas-por-cobrar/", "facturas/", "polizas/", "polizas/?ligero=true",
        "facturas-proveedor/", "facturas-proveedor/?ligero=true", "cuentas-por-pagar/", "cobros/", "pagos/",
        "movimientos-bancarios/", "conciliaciones-bancarias/", "notas-credito/",
    )

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        t = cls.a
        cls.admin = Usuario.objects.create(
            username="ec1025-admin@acme.test", email="ec1025-admin@acme.test", empresa=t["empresa"],
            sucursal_default=t["sucursal"], is_admin_empresa=True,
        )
        cls.centro = CentroCosto.objects.create(empresa=t["empresa"], codigo="CC1025", nombre="General")
        cls.cuenta_contable = CuentaContable.objects.create(
            empresa=t["empresa"], codigo="1050-1025", nombre="Clientes", tipo=CuentaContable.CuentaTipo.ACTIVO,
        )

    def _documentos(self, i, renglones=1, sucursal=None):
        """Una cadena completa de la empresa A en ``sucursal`` (por omisión la de A):
        factura con ``renglones``, su CxC, cobro, nota de crédito, póliza y alerta;
        factura de proveedor con PDF, su CxP y pago; los movimientos del banco (cuenta
        con tokens) y su conciliación."""
        t, D, hoy = self.a, Decimal, date.today()
        e, s, u = t["empresa"], sucursal or t["sucursal"], t["usuario"]
        cuenta = CuentaBancaria.objects.create(
            empresa=e, banco=Banco.objects.create(empresa=e, nombre=f"Banco {i}"), moneda=self.moneda,
            alias=f"Cuenta {i}", token=f"tok-{i}", refresh_token=f"ref-{i}",
        )
        factura = Factura.objects.create(
            empresa=e, sucursal=s, cliente=t["cliente"], moneda=self.moneda, pedido=t["pedido"],
            fecha_emision=hoy - timedelta(days=40), fecha_vencimiento=hoy - timedelta(days=10),
            folio=f"F1025-{i}", subtotal=D(100 * renglones), impuestos=D(16 * renglones),
            total=D(116 * renglones), estatus="Emitida",
        )
        detalles = [
            FacturaDetalle.objects.create(
                factura=factura, producto=t["producto"], pedido_detalle=t["detalle"],
                pedido_detalle_talla=t["talla_pedido"], cantidad=D("1"), precio_unitario=D("100"),
                porcentaje_impuesto=D("16"), impuesto=D("16"), subtotal=D("100"), total=D("116"),
            )
            for _ in range(renglones)
        ]
        cxc = CuentaPorCobrar.objects.create(
            empresa=e, cliente=t["cliente"], factura=factura, fecha_emision=factura.fecha_emision,
            fecha_vencimiento=factura.fecha_vencimiento, total=factura.total, saldo=factura.total - D("50"),
            estatus="Parcial",
        )
        cobro = Cobro.objects.create(
            empresa=e, cliente=t["cliente"], cuenta_bancaria=cuenta, sucursal=s, fecha_cobro=hoy,
            metodo_pago="Transferencia", total_cobrado=D("50"), moneda=self.moneda, folio=f"COB1025-{i}",
            estatus="Aplicado",
        )
        CobroDetalle.objects.create(cobro=cobro, cxc=cxc, importe_aplicado=D("50"))
        mov_cobro = MovimientoBancario.objects.create(
            cuenta_bancaria=cuenta, cobro=cobro, fecha=hoy, concepto=f"Cobro {i}", importe=D("50"),
            tipo_movimiento="Abono", estatus="Conciliado",
        )
        poliza = Poliza.objects.create(
            empresa=e, sucursal=s, centro_costo=self.centro, folio=f"I-1025-{i}", folio_consecutivo=1025 + i,
            tipo="Ingreso", fecha=hoy, concepto=f"Cobro {i}", estatus="Contabilizada", usuario_creacion=u,
            origen_tipo="cobro", origen_id=cobro.pk,
        )
        for orden, (cargo, abono) in enumerate(((D("50"), D("0")), (D("0"), D("50"))), start=1):
            PolizaDetalle.objects.create(
                poliza=poliza, cuenta_contable=self.cuenta_contable, centro_costo=self.centro, factura=factura,
                cobro=cobro, cargo=cargo, abono=abono, orden=orden,
            )
        nc = NotaCredito.objects.create(
            factura=factura, cliente=t["cliente"], fecha_emision=hoy, folio=f"NC1025-{i}", motivo="01",
            subtotal=D("100"), impuestos=D("16"), total=D("116"), estatus="Emitida",
        )
        NotaCreditoDetalle.objects.create(
            nota_credito=nc, factura_detalle=detalles[0], cantidad=D("1"), precio_unitario=D("100"),
            impuesto=D("16"), subtotal=D("100"), total=D("116"),
        )
        AlertaMora.objects.create(empresa=e, tipo_cuenta="Cobrar", cuenta_por_cobrar=cxc, dias_mora=10, nivel="Leve")

        proveedor, insumo, _, oc_detalle, _, recepcion_detalle, fp = self._crear_oc_recepcion_y_factura_proveedor(
            e, s, u)
        FacturaProveedor.objects.filter(pk=fp.pk).update(
            folio=f"FP1025-{i}", subtotal=D("500"), impuestos=D("80"), total=D("580"), estatus="Registrada",
            fecha_emision=hoy - timedelta(days=30), fecha_vencimiento=hoy - timedelta(days=5),
            pdf_adjunto=b"%PDF-1.4 " + b"x" * 4096,
        )
        FacturaProveedorDetalle.objects.create(
            factura_proveedor=fp, oc_detalle=oc_detalle, recepcion_detalle=recepcion_detalle, producto=insumo,
            descripcion="Insumo", cantidad=D("5"), precio_unitario=D("100"), impuesto=D("80"),
            subtotal=D("500"), total=D("580"),
        )
        cxp = CuentaPorPagar.objects.create(
            empresa=e, proveedor=proveedor, factura_proveedor=fp, fecha_emision=hoy - timedelta(days=30),
            fecha_vencimiento=hoy - timedelta(days=5), total=D("580"), saldo=D("280"), estatus="Parcial",
        )
        pago = Pago.objects.create(
            empresa=e, proveedor=proveedor, cuenta_bancaria=cuenta, sucursal=s, fecha_pago=hoy,
            total_pagado=D("300"), estatus="Aplicado",
        )
        PagoDetalle.objects.create(pago=pago, cxp=cxp, importe_aplicado=D("300"))
        mov_pago = MovimientoBancario.objects.create(
            cuenta_bancaria=cuenta, pago=pago, fecha=hoy, concepto=f"Pago {i}", importe=D("300"),
            tipo_movimiento="Cargo", estatus="Conciliado",
        )
        conciliacion = ConciliacionBancaria.objects.create(
            cuenta_bancaria=cuenta, fecha_inicio=hoy - timedelta(days=30), fecha_final=hoy,
            saldo_estado_cuenta=D("-250"), saldo_libros=D("-250"), estatus="Cerrada",
        )
        for mov in (mov_cobro, mov_pago):
            ConciliacionDetalle.objects.create(conciliacion=conciliacion, movimiento_bancario=mov)
        return {
            "cuenta": cuenta, "factura": factura, "cxc": cxc, "cobro": cobro, "nc": nc, "poliza": poliza,
            "fp": fp, "cxp": cxp, "pago": pago, "mov_cobro": mov_cobro, "conciliacion": conciliacion,
        }

    def _get_con_sql(self, client, url):
        """``(respuesta, [sql])`` del GET, después de una petición de calentamiento."""
        client.get(self.BASE + url)
        with CaptureQueriesContext(connection) as ctx:
            resp = client.get(self.BASE + url)
        self.assertEqual(resp.status_code, 200, (url, resp.content[:300]))
        return resp, [q["sql"] for q in ctx.captured_queries]

    def test_detalle_de_cxc_no_crece_con_los_renglones_de_la_factura(self):
        # La factura anidada lee su pedido, y cada renglón su producto o servicio y su
        # talla, en bloque: antes ~3 consultas por renglón (13 con tres renglones).
        uno, cinco = self._documentos(1, renglones=1), self._documentos(2, renglones=5)
        for user in (self.admin, self.a["usuario"]):
            client = self._client(user)
            resp_uno, sql_uno = self._get_con_sql(client, f"cuentas-por-cobrar/{uno['cxc'].pk}/")
            resp_cinco, sql_cinco = self._get_con_sql(client, f"cuentas-por-cobrar/{cinco['cxc'].pk}/")
            with self.subTest(user=user.email):
                self.assertEqual(len(sql_uno), len(sql_cinco))
                self.assertLessEqual(len(sql_cinco), 4)
                renglones = resp_cinco.data["factura"]["factura_detalles"]
                self.assertEqual((len(resp_uno.data["factura"]["factura_detalles"]), len(renglones)), (1, 5))
                self.assertEqual(
                    {(r["producto_nombre"], r["talla_nombre"]) for r in renglones},
                    {(self.a["producto"].nombre, self.talla.nombre)},
                )
                self.assertEqual(resp_cinco.data["factura"]["cliente_nombre"], self.a["cliente"].nombre)

    def test_pagos_no_leen_el_pdf_de_la_factura_de_proveedor(self):
        # La línea del pago sólo publica el folio de su factura de proveedor: el PDF
        # (``bytea``, hasta 10 MB) no se lee. Los tokens de la cuenta bancaria sí:
        # mientras sean nulos, diferirlos cuesta más de lo que ahorra (ver
        # ``CuentaBancaria.token``). Lo que se publica sigue igual.
        docs = self._documentos(1)
        client = self._client(self.admin)
        for url in ("pagos/", f"pagos/{docs['pago'].pk}/"):
            _, sql = self._get_con_sql(client, url)
            with self.subTest(url=url):
                self.assertEqual([q for q in sql if '."pdf_adjunto"' in q], [])
        pago = client.get(f"{self.BASE}pagos/{docs['pago'].pk}/").data
        self.assertEqual(pago["cuenta_bancaria_alias"], "Cuenta 1")
        self.assertEqual(pago["pago_detalles"][0]["factura_proveedor_folio"], "FP1025-1")
        self.assertEqual(client.get(f"{self.BASE}pagos/").data[0]["pago_detalles"][0]["factura_proveedor_folio"], "FP1025-1")

    def test_quien_no_es_admin_solo_paga_sus_permisos_y_no_ve_otra_sucursal(self):
        # El alcance por sucursal va como subconsulta (``sucursales_permitidas_q``): quien
        # no es admin ya no hace un viaje aparte por sus sucursales; su única consulta de
        # más es la de sus permisos. Y sigue sin ver lo de otra sucursal.
        propios = self._documentos(1)
        otra = Sucursal.objects.create(empresa=self.a["empresa"], codigo="OTRA", nombre="Otra")
        ajenos = self._documentos(2, sucursal=otra)
        admin, usuario = self._client(self.admin), self._client(self.a["usuario"])
        casos = {
            "facturas/": "factura", "cuentas-por-cobrar/": "cxc", "cobros/": "cobro", "notas-credito/": "nc",
            "alertas-mora/": None, "cobros/resumen/": None,
        }
        for url, clave in casos.items():
            _, sql_admin = self._get_con_sql(admin, url)
            resp, sql_usuario = self._get_con_sql(usuario, url)
            with self.subTest(url=url):
                self.assertEqual(len(sql_usuario), len(sql_admin) + 1)
                if clave:
                    ids = {fila["id"] for fila in resp.data}
                    self.assertIn(propios[clave].pk, ids)
                    self.assertNotIn(ajenos[clave].pk, ids)
                    self.assertIn(ajenos[clave].pk, {fila["id"] for fila in admin.get(self.BASE + url).data})
        alertas = {fila["cuenta_por_cobrar"] for fila in usuario.get(f"{self.BASE}alertas-mora/").data}
        self.assertEqual(alertas, {propios["cxc"].pk})
        for clave, url in (("cxc", "cuentas-por-cobrar/{}/"), ("cobro", "cobros/{}/"), ("factura", "facturas/{}/")):
            with self.subTest(detalle=clave):
                self.assertEqual(usuario.get(self.BASE + url.format(ajenos[clave].pk)).status_code, 404)
                self.assertEqual(usuario.get(self.BASE + url.format(propios[clave].pk)).status_code, 200)

    def test_alcance_de_cobros_por_subconsulta_es_el_de_los_ids(self):
        # ``cobros_por_sucursal`` arma la regla de #1078/EC-874 con la subconsulta; debe
        # dar exactamente lo mismo que con los ids de ``sucursales_permitidas()``.
        from finanzas.scope import cobros_de_sucursales, cobros_por_sucursal

        e, mty = self.a["empresa"], self.a["sucursal"]
        slt = Sucursal.objects.create(empresa=e, codigo="SLT", nombre="SLT")
        cuenta = self._crear_cuenta_bancaria(e)

        def cxc(sucursal):
            factura = Factura.objects.create(empresa=e, sucursal=sucursal, cliente=self.a["cliente"], moneda=self.moneda)
            return CuentaPorCobrar.objects.create(
                empresa=e, cliente=self.a["cliente"], factura=factura, total=Decimal("10"), saldo=Decimal("10"),
            )

        def cobro(sucursal, *lineas, estatus="Aplicado"):
            c = Cobro.objects.create(
                empresa=e, cliente=self.a["cliente"], cuenta_bancaria=cuenta, sucursal=sucursal,
                total_cobrado=Decimal("10") * len(lineas), estatus=estatus,
            )
            for linea in lineas:
                CobroDetalle.objects.create(cobro=c, cxc=cxc(linea), importe_aplicado=Decimal("10"))
            return c.pk

        cobros = {
            "mty": cobro(mty, mty), "slt": cobro(slt, slt), "mty_con_linea_slt": cobro(mty, mty, slt),
            "borrador_vacio": cobro(None, estatus="Borrador"), "sin_sucursal_con_lineas": cobro(None, mty),
            "slt_con_linea_mty": cobro(slt, mty),
        }

        def usuario(nombre, default, m2m=()):
            u = Usuario.objects.create(username=f"{nombre}@acme.test", email=f"{nombre}@acme.test", empresa=e,
                                       sucursal_default=default)
            u.sucursales.set(m2m)
            return u

        esperados = {
            usuario("solo-mty", mty): {"mty", "borrador_vacio"},
            usuario("ambas", mty, [mty, slt]): {"mty", "slt", "mty_con_linea_slt", "borrador_vacio", "slt_con_linea_mty"},
            usuario("solo-slt", slt): {"slt", "borrador_vacio"},
            usuario("sin-default", None, [mty]): {"mty", "borrador_vacio"},
            usuario("sin-sucursales", None): {"borrador_vacio"},
            self.admin: set(cobros),
        }
        todos = Cobro.objects.filter(pk__in=cobros.values())
        for user, esperado in esperados.items():
            with self.subTest(user=user.email):
                with self.assertNumQueries(1):
                    por_subconsulta = set(cobros_por_sucursal(todos, user).values_list("pk", flat=True))
                ids = None if user.is_admin_empresa else user.sucursales_permitidas()
                self.assertEqual(por_subconsulta, set(cobros_de_sucursales(todos, ids).values_list("pk", flat=True)))
                self.assertEqual(por_subconsulta, {cobros[n] for n in esperado})

    def test_dashboard_cuenta_las_cxc_por_su_empresa_como_el_listado(self):
        # Regla del listado de CxC (``q_de_la_empresa``, EC-846): la CxC es de su empresa;
        # la de su factura sólo cuenta si la CxC no tiene (datos antiguos). Antes el
        # dashboard también sumaba en B la CxC de A cuya factura era de B (y su cliente
        # salía en el ``top_clientes`` de B).
        D = Decimal
        admin_b = Usuario.objects.create(
            username="ec1025-admin@globex.test", email="ec1025-admin@globex.test", empresa=self.b["empresa"],
            sucursal_default=self.b["sucursal"], is_admin_empresa=True,
        )

        def factura_b():
            return Factura.objects.create(
                empresa=self.b["empresa"], sucursal=self.b["sucursal"], cliente=self.b["cliente"], moneda=self.moneda,
            )

        de_a = CuentaPorCobrar.objects.create(
            empresa=self.a["empresa"], cliente=self.a["cliente"], factura=factura_b(), total=D("70"), saldo=D("70"),
        )
        antigua_de_b = CuentaPorCobrar.objects.create(
            empresa=None, cliente=self.b["cliente"], factura=factura_b(), total=D("30"), saldo=D("30"),
        )
        casos = ((self.admin, de_a, self.a["cliente"], "70.00"), (admin_b, antigua_de_b, self.b["cliente"], "30.00"))
        for user, cxc, cliente, saldo in casos:
            client = self._client(user)
            with self.subTest(empresa=user.empresa.codigo):
                dashboard = client.get(f"{self.BASE}dashboard/").json()["cuentas_por_cobrar"]
                self.assertEqual((dashboard["total_documentos"], dashboard["saldo_total"]), (1, saldo))
                self.assertEqual(
                    dashboard["top_clientes"],
                    [{"cliente_id": cliente.pk, "cliente_nombre": cliente.nombre, "saldo": saldo, "cantidad": 1}],
                )
                self.assertEqual([f["id"] for f in client.get(f"{self.BASE}cuentas-por-cobrar/").data], [cxc.pk])

    def test_listados_paginan_con_limit_y_sin_el_responden_igual(self):
        self._documentos(1)
        self._documentos(2)
        Cliente.objects.create(empresa=self.a["empresa"], nombre="Cliente 1025", correo="c1025@acme.test")
        client = self._client(self.admin)
        for url in self.PAGINABLES:
            sep = "&" if "?" in url else "?"
            with self.subTest(url=url):
                completo, sql_completo = self._get_con_sql(client, url)
                filas = completo.json()
                self.assertIsInstance(filas, list)
                self.assertGreaterEqual(len(filas), 2)
                pagina, sql_pagina = self._get_con_sql(client, f"{url}{sep}limit=1")
                pagina = pagina.json()
                self.assertEqual((pagina["count"], pagina["results"], pagina["previous"]), (len(filas), filas[:1], None))
                self.assertIsNotNone(pagina["next"])
                self.assertLessEqual(len(sql_pagina), len(sql_completo) + 1)  # + el COUNT
                self.assertEqual(client.get(f"{self.BASE}{url}{sep}limit=1&offset=1").json()["results"], filas[1:2])
                for malo in ("limit=0", "limit=abc", "limit=1&offset=-1"):
                    self.assertEqual(client.get(f"{self.BASE}{url}{sep}{malo}").status_code, 400, malo)
        # Las acciones que responden arreglos no paginan.
        for url in ("facturas/onboarding/", "cobros/resumen/", "alertas-mora/"):
            with self.subTest(url=url):
                self.assertEqual(client.get(f"{self.BASE}{url}?limit=1").json(), client.get(self.BASE + url).json())


class ListadoLigeroCobrosPagosNotasTests(FinanzasBase):
    """#1663: ``?ligero=1`` en cobros, pagos y notas de crédito, como pólizas (#1566) y
    facturas de proveedor (EC-1015): cada fila trae ``num_partidas`` en lugar de sus
    líneas, el resto igual y en el mismo orden; una sola consulta sin importar las filas."""

    CASOS = (
        (COBROS_URL, "cobro_detalles"),
        (PAGOS_URL, "pago_detalles"),
        (NOTAS_CREDITO_URL, "nota_credito_detalles"),
    )

    def setUp(self):
        self.client_a = self._client(self.a["usuario"])
        self.a["usuario"].sucursales.add(self.a["sucursal"])
        self.cuenta = self._crear_cuenta_bancaria(self.a["empresa"])
        for lineas in (0, 1, 3):
            self._cobro(lineas)
            self._pago(lineas)
            self._nota(lineas)

    def _factura(self):
        n = Factura.objects.count() + 1
        return Factura.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], cliente=self.a["cliente"],
            moneda=self.moneda, folio=f"F-1663-{n}", total=Decimal("100.00"),
        )

    def _cobro(self, lineas):
        cobro = Cobro.objects.create(
            empresa=self.a["empresa"], cliente=self.a["cliente"], cuenta_bancaria=self.cuenta,
            sucursal=self.a["sucursal"], total_cobrado=Decimal("10.00") * lineas,
        )
        for _ in range(lineas):
            cxc = CuentaPorCobrar.objects.create(
                empresa=self.a["empresa"], cliente=self.a["cliente"], factura=self._factura(),
                total=Decimal("100.00"), saldo=Decimal("100.00"),
            )
            CobroDetalle.objects.create(cobro=cobro, cxc=cxc, importe_aplicado=Decimal("10.00"))

    def _pago(self, lineas):
        proveedor, *_, factura_proveedor = self._crear_oc_recepcion_y_factura_proveedor(
            self.a["empresa"], self.a["sucursal"], self.a["usuario"])
        pago = Pago.objects.create(
            empresa=self.a["empresa"], proveedor=proveedor, cuenta_bancaria=self.cuenta,
            sucursal=self.a["sucursal"], total_pagado=Decimal("10.00") * lineas,
        )
        cxp = CuentaPorPagar.objects.create(
            empresa=self.a["empresa"], proveedor=proveedor, factura_proveedor=factura_proveedor,
            total=Decimal("100.00"), saldo=Decimal("100.00"),
        )
        for _ in range(lineas):
            PagoDetalle.objects.create(pago=pago, cxp=cxp, importe_aplicado=Decimal("10.00"))

    def _nota(self, lineas):
        factura = self._factura()
        nota = NotaCredito.objects.create(
            factura=factura, cliente=self.a["cliente"], subtotal=Decimal("50.00"), total=Decimal("50.00"),
            estatus=NotaCredito.Estatus.BORRADOR.value,
        )
        for _ in range(lineas):
            detalle = FacturaDetalle.objects.create(
                factura=factura, pedido_detalle=self.a["detalle"], producto=self.a["producto"],
                cantidad=1, total=Decimal("50.00"),
            )
            NotaCreditoDetalle.objects.create(
                nota_credito=nota, factura_detalle=detalle, cantidad=1, subtotal=Decimal("50.00"),
                total=Decimal("50.00"),
            )

    def test_ligero_cambia_las_lineas_por_num_partidas_y_nada_mas(self):
        for url, lineas in self.CASOS:
            for params in ({}, {"limit": 2, "offset": 1}, {"ordering": "id"}):
                with self.subTest(url=url, params=params):
                    completo = self.client_a.get(url, params)
                    ligero = self.client_a.get(url, {**params, "ligero": "1"})
                    self.assertEqual((completo.status_code, ligero.status_code), (200, 200), ligero.content[:300])
                    filas_c, filas_l = completo.json(), ligero.json()
                    if "results" in filas_c:
                        self.assertEqual(filas_l["count"], filas_c["count"])
                        filas_c, filas_l = filas_c["results"], filas_l["results"]
                    esperado = []
                    for fila in filas_c:
                        esperado.append({**{k: v for k, v in fila.items() if k != lineas},
                                         "num_partidas": len(fila[lineas])})
                    self.assertEqual(filas_l, esperado)
            self.assertEqual(sorted(f["num_partidas"] for f in self.client_a.get(url, {"ligero": "true"}).json()),
                             [0, 1, 3])

    def test_ligero_es_una_consulta_y_no_crece_con_las_filas(self):
        for url, _ in self.CASOS:
            with self.subTest(url=url):
                with CaptureQueriesContext(connection) as ligero:
                    self.client_a.get(url, {"ligero": "1"})
                with CaptureQueriesContext(connection) as completo:
                    self.client_a.get(url)
                self.assertLess(len(ligero), len(completo))
        self._cobro(2)
        self._pago(2)
        self._nota(2)
        for url, _ in self.CASOS:
            with self.subTest(url=url, filas="más"):
                with CaptureQueriesContext(connection) as mas:
                    self.client_a.get(url, {"ligero": "1"})
                with CaptureQueriesContext(connection) as menos:
                    self.client_a.get(url, {"ligero": "1", "limit": 1})
                self.assertEqual(len(mas) + 1, len(menos))  # + el COUNT de la página

    def test_ligero_invalido_responde_400(self):
        for url, _ in self.CASOS:
            with self.subTest(url=url):
                resp = self.client_a.get(url, {"ligero": "quizas"})
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn("ligero", resp.json())

    def test_el_detalle_ignora_ligero(self):
        for url, lineas in self.CASOS:
            with self.subTest(url=url):
                pk = self.client_a.get(url).json()[0]["id"]
                data = self.client_a.get(f"{url}{pk}/", {"ligero": "1"}).json()
                self.assertIn(lineas, data)
                self.assertNotIn("num_partidas", data)

    def test_notas_ligeras_conservan_el_vendedor(self):
        fila = self.client_a.get(NOTAS_CREDITO_URL, {"ligero": "1"}).json()[0]
        self.assertIn("vendedor", fila)
        self.assertIn("vendedor_nombre", fila)


class FacturasEliminadasFueraDelListadoTests(FinanzasBase):
    """#1664: el listado de facturas (cliente y proveedor) ya no trae las eliminadas
    (``activo=False``), que el frontend descartaba; ``?activo=false`` las trae y el
    detalle no se acota."""

    def setUp(self):
        self.client_a = self._client(self.a["usuario"])
        self.a["usuario"].sucursales.add(self.a["sucursal"])

    def _ids(self, url, **params):
        resp = self.client_a.get(url, params)
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        return sorted(f["id"] for f in (data["results"] if isinstance(data, dict) else data))

    def _facturas(self):
        def nueva(folio):
            return Factura.objects.create(
                empresa=self.a["empresa"], sucursal=self.a["sucursal"], cliente=self.a["cliente"],
                moneda=self.moneda, folio=folio, total=Decimal("10.00"),
            )
        vigente, eliminada = nueva("F-VIGENTE"), nueva("F-ELIMINADA")
        eliminada.soft_delete()
        return vigente, eliminada

    def _facturas_proveedor(self):
        *_, vigente = self._crear_oc_recepcion_y_factura_proveedor(
            self.a["empresa"], self.a["sucursal"], self.a["usuario"])
        *_, eliminada = self._crear_oc_recepcion_y_factura_proveedor(
            self.a["empresa"], self.a["sucursal"], self.a["usuario"])
        FacturaProveedor.objects.filter(pk=eliminada.pk).update(activo=False)
        return vigente, eliminada

    def test_listados_sin_eliminadas_y_con_activo_false_solo_ellas(self):
        for url, crear in ((FACTURAS_URL, self._facturas), (FACTURAS_PROVEEDOR_URL, self._facturas_proveedor)):
            with self.subTest(url=url):
                vigente, eliminada = crear()
                self.assertEqual(self._ids(url), [vigente.pk])
                self.assertEqual(self._ids(url, activo="true"), [vigente.pk])
                self.assertEqual(self._ids(url, activo="false"), [eliminada.pk])
                self.assertEqual(self._ids(url, activo=" "), [vigente.pk])  # vacío no filtra (#1608)
                self.assertEqual(self._ids(url, limit=10), [vigente.pk])
                if url == FACTURAS_PROVEEDOR_URL:
                    self.assertEqual(self._ids(url, ligero="1"), [vigente.pk])
                resp = self.client_a.get(url, {"activo": "quizas"})
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn("activo", resp.json())
                # El detalle de una eliminada sigue respondiendo.
                self.assertEqual(self.client_a.get(f"{url}{eliminada.pk}/").status_code, 200)


class TotalDeLaCxCIgualAlDeSuFacturaTests(FinanzasBase):
    """#1637: ``CuentaPorCobrar.total`` es el ``total`` de su factura. Un ``CheckConstraint``
    no cruza tablas: lo copian los caminos que crean CxC, la API no deja editar ninguno de
    los dos totales y ``CuentaPorCobrar.clean`` lo exige en el admin. La emisión
    (``FacturaEmisionService``) la cubre ``EmitirFacturaTests``."""

    def _registrar(self):
        resp = self._client(self.a["usuario"]).post(PENDIENTE_COBRO_URL, {
            "cliente": self.a["cliente"].pk, "moneda": self.moneda.pk, "folio": "F-1637",
            "subtotal": "100.00", "descuento": "10.00", "impuestos": "14.40", "total": "104.40",
        }, format="json")
        self.assertEqual(resp.status_code, 201, resp.data)
        return CuentaPorCobrar.objects.select_related("factura").get()

    def test_registrar_pendiente_cobro_copia_el_total_con_descuento(self):
        cxc = self._registrar()
        self.assertEqual((cxc.total, cxc.saldo, cxc.factura.total), (Decimal("104.40"),) * 3)

    def test_la_api_no_cambia_ninguno_de_los_dos_totales(self):
        cxc = self._registrar()
        client = self._client(self.a["usuario"])
        # Los importes de la factura son de solo lectura: se ignoran.
        resp = client.patch(f"{FACTURAS_URL}{cxc.factura_id}/", {"subtotal": "1.00", "total": "1.00"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        resp = client.patch(f"{CXC_URL}{cxc.pk}/", {"total": "1.00"}, format="json")
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(list(resp.data), ["total"])
        cxc.refresh_from_db()
        cxc.factura.refresh_from_db()
        self.assertEqual((cxc.total, cxc.factura.total), (Decimal("104.40"), Decimal("104.40")))

    def test_el_admin_exige_el_total_de_la_factura(self):
        from django.forms import modelform_factory

        cxc = self._registrar()
        mensaje = {"total": [CuentaPorCobrar.MENSAJE_TOTAL_DE_LA_FACTURA]}
        # Alta: con otro total no; con el de la factura, sí.
        with self.assertRaises(DjangoValidationError) as ctx:
            CuentaPorCobrar(cliente=cxc.cliente, factura=cxc.factura, total=Decimal("1.00")).clean()
        self.assertEqual(ctx.exception.message_dict, mensaje)
        CuentaPorCobrar(cliente=cxc.cliente, factura=cxc.factura, total=Decimal("104.4")).clean()
        # Edición desde el formulario del admin (``full_clean``): otro total no.
        formulario = modelform_factory(CuentaPorCobrar, fields=("total", "observaciones"))
        form = formulario(data={"total": "1.00", "observaciones": ""}, instance=cxc)
        self.assertFalse(form.is_valid())
        self.assertEqual(form.errors, mensaje)
        # Una fila antigua que no cuadra: editar otro campo no exige corregirla, y
        # llevarla al total de la factura sí se puede.
        CuentaPorCobrar.objects.filter(pk=cxc.pk).update(total=Decimal("99.00"))
        antigua = CuentaPorCobrar.objects.get(pk=cxc.pk)
        self.assertTrue(formulario(data={"total": "99.00", "observaciones": "nota"}, instance=antigua).is_valid())
        self.assertTrue(formulario(data={"total": "104.40", "observaciones": ""}, instance=antigua).is_valid())


class HotfixGoLiveFacturasTests(FinanzasBase):
    """Hotfix go-live: ``Idempotency-Key`` opcional en el alta por piezas
    (``POST facturas/onboarding/``, sección 3) y la muestra sin producto de catálogo,
    que sigue sin facturarse de forma explícita y sin efectos (1B, pendiente de decisión)."""

    def _post(self, cantidad, clave=None, talla=None, extra=()):
        lineas = [{"pedido_detalle_talla": (talla or self.a["talla_pedido"]).pk, "cantidad": cantidad}, *extra]
        headers = {"Idempotency-Key": str(clave)} if clave else {}
        return self._client(self.a["usuario"]).post(
            ONBOARDING_URL, {"pedido": self.a["pedido"].pk, "factura_detalles": lineas},
            format="json", headers=headers,
        )

    def _folio_actual(self):
        return SerieFolio.objects.get(empresa=self.a["empresa"], tipo_documento="Factura").folio_actual

    def test_parcialidad_repetida_con_la_misma_clave_no_crea_otra_factura(self):
        clave = uuid.uuid4()
        folio_antes = self._folio_actual()
        primera, repetida = self._post(1, clave), self._post(1, clave)

        self.assertEqual((primera.status_code, repetida.status_code), (200, 200), repetida.data)
        self.assertEqual((repetida.data["id"], repetida.data["folio"]), (primera.data["id"], primera.data["folio"]))
        self.assertEqual(Factura.objects.filter(pedido=self.a["pedido"]).count(), 1)
        self.assertEqual(self._folio_actual(), folio_antes + 1)
        # Sin clave (u otra clave) es otra parcialidad legítima.
        otra = self._post(1)
        self.assertEqual(otra.status_code, 200, otra.data)
        self.assertNotEqual(otra.data["folio"], primera.data["folio"])
        self.assertEqual(Factura.objects.filter(pedido=self.a["pedido"]).count(), 2)

    def test_misma_clave_con_otras_piezas_es_400_y_no_crea_nada(self):
        clave = uuid.uuid4()
        self.assertEqual(self._post(1, clave).status_code, 200)
        resp = self._post(2, clave)
        self.assertEqual(resp.status_code, 400, resp.data)
        # El front muestra el texto tal cual: en femenino.
        self.assertEqual(
            [str(m) for m in resp.data["idempotency_key"]],
            ["Esta factura ya se registró con otros datos. Revisa el listado antes de registrar otra."],
        )
        self.assertEqual(resp["X-Error-Code"], "idempotency_mismatch")
        self.assertEqual(Factura.objects.filter(pedido=self.a["pedido"]).count(), 1)

    def test_clave_mal_formada_responde_en_femenino_y_no_crea_nada(self):
        resp = self._post(1, "no-es-uuid")
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(
            [str(m) for m in resp.data["idempotency_key"]],
            ["No se pudo registrar la factura. Recarga la página e inténtalo de nuevo."],
        )
        self.assertFalse(Factura.objects.filter(pedido=self.a["pedido"]).exists())

    def test_muestra_sin_producto_de_catalogo_es_400_explicito_sin_efectos(self):
        """1B: el renglón de muestra (sin producto de catálogo) no tiene de dónde sacar sus
        claves SAT. Ni el alta por piezas ni ``desde-pedido`` lo omiten en silencio ni le
        inventan claves: 400 con el renglón, sin factura y sin consumir folio. Lo demás del
        pedido se sigue facturando aparte."""
        muestra = PedidoDetalleTalla.objects.create(
            pedido_detalle=PedidoDetalle.objects.create(
                pedido=self.a["pedido"], producto_nombre_externo="Muestra bordada", precio_unitario=Decimal("50.00"),
            ),
            talla=self.talla, cantidad=1,
        )
        mensaje = f"La talla {muestra.pk}: el renglón del pedido no tiene producto de catálogo y no puede facturarse."
        folio_antes = self._folio_actual()

        resp = self._post(1, extra=[{"pedido_detalle_talla": muestra.pk, "cantidad": 1}])
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual([str(m) for m in resp.data["factura_detalles"]], [mensaje])
        resp = self._client(self.a["usuario"]).post(DESDE_PEDIDO_URL, {"pedido": self.a["pedido"].pk}, format="json")
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual([str(m) for m in resp.data["factura_detalles"]], [mensaje])
        self.assertFalse(Factura.objects.filter(pedido=self.a["pedido"]).exists())
        self.assertEqual(self._folio_actual(), folio_antes)

        resp = self._post(3)
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(Factura.objects.filter(pedido=self.a["pedido"]).count(), 1)


class ColorEnOnboardingPiezasTests(FinanzasBase):
    """EC-1093: ``GET /facturas/onboarding/?pedido=`` trae ``color_nombre`` por pieza,
    el color del renglón del pedido; ``None`` sin color (p. ej. una muestra)."""

    def _tallas(self):
        resp = self._client(self.a["usuario"]).get(ONBOARDING_URL, {"pedido": self.a["pedido"].pk})
        self.assertEqual(resp.status_code, 200, resp.data)
        return {t["pedido_detalle_talla"]: t for t in resp.data["tallas"]}

    def _muestra(self, color=None):
        return PedidoDetalleTalla.objects.create(
            pedido_detalle=PedidoDetalle.objects.create(
                pedido=self.a["pedido"], producto_nombre_externo="Muestra bordada",
                color=color, precio_unitario=Decimal("50.00"),
            ),
            talla=self.talla, cantidad=1,
        )

    def test_color_del_renglon_y_none_sin_color(self):
        from catalogo.models import Color

        marino = Color.objects.create(nombre="Marino", codigo="703", codigo_hex="#000080")
        PedidoDetalle.objects.filter(pk=self.a["detalle"].pk).update(color=marino)
        muestra_sin_color = self._muestra()
        muestra_con_color = self._muestra(color=marino)

        tallas = self._tallas()
        self.assertEqual(tallas[self.a["talla_pedido"].pk]["color_nombre"], "Marino")
        sin_color = tallas[muestra_sin_color.pk]
        self.assertIsNone(sin_color["color_nombre"])
        self.assertEqual(sin_color["producto_nombre"], "Muestra bordada")
        self.assertEqual(tallas[muestra_con_color.pk]["color_nombre"], "Marino")

    def test_color_no_suma_consultas_por_pieza(self):
        from catalogo.models import Color

        client = self._client(self.a["usuario"])
        params = {"pedido": self.a["pedido"].pk}
        with CaptureQueriesContext(connection) as una:
            self.assertEqual(client.get(ONBOARDING_URL, params).status_code, 200)
        for i in range(3):
            self._muestra(color=Color.objects.create(nombre=f"C{i}", codigo=f"C{i}", codigo_hex="#000000"))
        with CaptureQueriesContext(connection) as cuatro:
            resp = client.get(ONBOARDING_URL, params)
        self.assertEqual(len(resp.data["tallas"]), 4)
        self.assertEqual(len(cuatro.captured_queries), len(una.captured_queries))


class FacturaProveedorTopeRecibidoYDuplicadosTests(FinanzasBase):
    """Verificación de Compras (11 dic 2026): ``POST facturas-proveedor/`` aceptaba 20 piezas
    sobre una recepción de 15 ya facturada (CxP 751), un folio repetido en la misma
    recepción, una factura MXN sobre una OC en USD y, tras un timeout, otra factura y otra
    CxP (754/755). Ahora: cada partida de recepción se factura hasta lo recibido sumando las
    facturas vivas (el borrador cuenta, la cancelada libera), el folio no se repite entre las
    facturas vivas de la recepción, proveedor y moneda son los de la OC y ``Idempotency-Key``
    responde la factura ya creada."""

    def setUp(self):
        (
            self.proveedor, self.producto, self.oc, self.oc_detalle, self.recepcion, self.recepcion_detalle, _,
        ) = self._crear_oc_recepcion_y_factura_proveedor(self.a["empresa"], self.a["sucursal"], self.a["usuario"])
        self.client_api = self._client(self.a["usuario"])  # recibida: 10

    def _linea(self, cantidad="10", **extra):
        linea = {
            "oc_detalle": self.oc_detalle.pk, "recepcion_detalle": self.recepcion_detalle.pk,
            "producto": self.producto.pk, "cantidad": cantidad, "precio_unitario": "50.00",
        }
        linea.update(extra)
        return linea

    def _payload(self, lineas=None, **extra):
        payload = {
            "sucursal": self.a["sucursal"].pk, "proveedor": self.proveedor.pk, "oc": self.oc.pk,
            "recepcion": self.recepcion.pk, "moneda": self.moneda.pk,
            "factura_proveedor_detalles": lineas if lineas is not None else [self._linea()],
        }
        payload.update(extra)
        return payload

    def _post(self, payload=None, **headers):
        return self.client_api.post(FACTURAS_PROVEEDOR_URL, payload or self._payload(), format="json", headers=headers)

    def _cancelar(self, factura_id):
        resp = self.client_api.post(
            f"{FACTURAS_PROVEEDOR_URL}{factura_id}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json"
        )
        self.assertEqual(resp.status_code, 200, resp.data)

    def _error_cantidad(self, resp, indice=0):
        self.assertEqual(resp.status_code, 400, resp.data)
        return resp.json()["factura_proveedor_detalles"][str(indice)]["cantidad"][0]

    def _facturas(self):
        return FacturaProveedor.objects.filter(recepcion=self.recepcion).exclude(factura_proveedor_detalles=None)

    def test_no_factura_mas_de_lo_recibido(self):
        resp = self._post(self._payload([self._linea("11")]))
        self.assertEqual(self._error_cantidad(resp), "No puede exceder lo recibido (10).")
        self.assertFalse(self._facturas().exists())

    def test_descuenta_lo_ya_facturado_y_no_duplica_la_cxp(self):
        registrada = FacturaProveedor.FacturaProveedorStatus.REGISTRADA.value
        resp = self._post(self._payload([self._linea("6")], estatus=registrada, folio="F-1"))
        self.assertEqual(resp.status_code, 201, resp.data)

        resp = self._post(self._payload([self._linea("5")], estatus=registrada, folio="F-2"))
        self.assertEqual(
            self._error_cantidad(resp), "Solo quedan 4 por facturar (recibido 10, ya facturado 6)."
        )
        resp = self._post(self._payload([self._linea("4")], estatus=registrada, folio="F-2"))
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(self._facturas().count(), 2)
        self.assertEqual(CuentaPorPagar.objects.filter(factura_proveedor__recepcion=self.recepcion).count(), 2)

        # La partida ya está facturada completa: un reintento sin clave tampoco pasa.
        resp = self._post(self._payload([self._linea("4")], estatus=registrada, folio="F-3"))
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(CuentaPorPagar.objects.filter(factura_proveedor__recepcion=self.recepcion).count(), 2)

    def test_el_borrador_cuenta_y_la_cancelada_libera(self):
        resp = self._post()
        self.assertEqual((resp.status_code, resp.data["estatus"]), (201, "Borrador"), resp.data)
        self.assertEqual(self._post(self._payload([self._linea("1")])).status_code, 400)

        self._cancelar(resp.data["id"])
        self.assertEqual(self._post().status_code, 201)

    def test_dos_renglones_de_la_misma_partida_se_suman(self):
        resp = self._post(self._payload([self._linea("6"), self._linea("5")]))
        self.assertEqual(self._error_cantidad(resp, 1), (
            "Solo quedan 4 por facturar (recibido 10, ya facturado 0, en otros renglones de esta factura 6)."
        ))
        self.assertNotIn("0", resp.json()["factura_proveedor_detalles"])
        self.assertFalse(self._facturas().exists())

    def test_cantidad_cero_o_negativa(self):
        for cantidad in ("0", "-1"):
            with self.subTest(cantidad=cantidad):
                resp = self._post(self._payload([self._linea(cantidad)]))
                self.assertEqual(self._error_cantidad(resp), "La cantidad debe ser mayor a 0.")
        self.assertFalse(self._facturas().exists())

    def test_folio_repetido_en_la_recepcion(self):
        resp = self._post(self._payload([self._linea("2")], folio="A-100"))
        self.assertEqual(resp.status_code, 201, resp.data)

        resp = self._post(self._payload([self._linea("2")], folio="a-100"))
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(resp.data["folio"], ["La recepción ya tiene una factura vigente con el folio a-100."])
        self.assertEqual(self._facturas().count(), 1)

        # Sin folio no hay con qué comparar; una cancelada libera el suyo.
        self.assertEqual(self._post(self._payload([self._linea("2")])).status_code, 201)
        cancelada = FacturaProveedor.objects.get(folio="A-100").pk
        self._cancelar(cancelada)
        resp = self._post(self._payload([self._linea("2")], folio="A-100"))
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertNotEqual(resp.data["id"], cancelada)

    def test_el_mismo_folio_en_otra_recepcion_se_acepta(self):
        # Un mismo CFDI puede amparar dos entregas: una factura por recepción.
        self.assertEqual(self._post(self._payload([self._linea("2")], folio="CFDI-9")).status_code, 201)
        otra = Recepcion.objects.create(
            orden_compra=self.oc, empresa=self.a["empresa"], sucursal=self.a["sucursal"], proveedor=self.proveedor,
            almacen=self.recepcion.almacen, usuario=self.a["usuario"], folio="REC-OTRA", fecha_recepcion=timezone.now(),
        )
        otra_partida = RecepcionDetalle.objects.create(
            recepcion=otra, orden_compra_detalle=self.oc_detalle, producto=self.producto, cantidad_recibida=3,
        )
        resp = self._post(self._payload(
            [self._linea("3", recepcion_detalle=otra_partida.pk)], recepcion=otra.pk, folio="CFDI-9",
        ))
        self.assertEqual(resp.status_code, 201, resp.data)

    def test_editar_a_un_folio_repetido(self):
        uno = self._post(self._payload([self._linea("2")], folio="X-1")).data["id"]
        dos = self._post(self._payload([self._linea("2")], folio="X-2")).data["id"]

        resp = self.client_api.patch(f"{FACTURAS_PROVEEDOR_URL}{dos}/", {"folio": "X-1"}, format="json")
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("folio", resp.data)
        for factura, folio in ((dos, "X-2"), (uno, "x-1")):  # reenviar el suyo no es repetir
            resp = self.client_api.patch(f"{FACTURAS_PROVEEDOR_URL}{factura}/", {"folio": folio}, format="json")
            self.assertEqual(resp.status_code, 200, resp.data)

    def test_proveedor_y_moneda_de_la_oc(self):
        usd = Moneda.objects.create(codigo_iso="USD", nombre="Dolar")
        otro_proveedor, _, _, _, _, _, _ = self._crear_oc_recepcion_y_factura_proveedor(
            self.a["empresa"], self.a["sucursal"], self.a["usuario"],
        )
        for campo, valor, mensaje in (
            ("moneda", usd.pk, "Debe ser la moneda de la orden de compra."),
            ("proveedor", otro_proveedor.pk, "Debe ser el proveedor de la orden de compra."),
        ):
            with self.subTest(campo=campo):
                resp = self._post(self._payload([self._linea("2")], **{campo: valor}))
                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertEqual(resp.data[campo], [mensaje])
        self.assertFalse(self._facturas().exists())

        factura = self._post(self._payload([self._linea("2")])).data["id"]
        resp = self.client_api.patch(f"{FACTURAS_PROVEEDOR_URL}{factura}/", {"moneda": usd.pk}, format="json")
        self.assertEqual(resp.status_code, 400, resp.data)
        resp = self.client_api.patch(f"{FACTURAS_PROVEEDOR_URL}{factura}/", {"moneda": self.moneda.pk}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)

    def test_idempotency_key_reintento_responde_la_misma_factura(self):
        clave = str(uuid.uuid4())
        payload = self._payload(estatus=FacturaProveedor.FacturaProveedorStatus.REGISTRADA.value, folio="T-1")
        primera = self._post(payload, **{"Idempotency-Key": clave})
        self.assertEqual(primera.status_code, 201, primera.data)

        repetida = self._post(payload, **{"Idempotency-Key": clave})
        self.assertEqual(repetida.status_code, 201, repetida.data)
        self.assertEqual(repetida.data["id"], primera.data["id"])
        self.assertEqual(repetida.data["factura_proveedor_detalles"], primera.data["factura_proveedor_detalles"])
        self.assertEqual(self._facturas().count(), 1)
        self.assertEqual(CuentaPorPagar.objects.filter(factura_proveedor__recepcion=self.recepcion).count(), 1)

        otro_body = self._post({**payload, "folio": "T-2"}, **{"Idempotency-Key": clave})
        self.assertEqual(otro_body.status_code, 400, otro_body.data)
        self.assertEqual(otro_body["X-Error-Code"], "idempotency_mismatch")
        self.assertEqual(self._post(payload, **{"Idempotency-Key": "no-es-uuid"})["X-Error-Code"],
                         "idempotency_key_invalid")
        self.assertEqual(self._facturas().count(), 1)

    def test_el_tope_no_suma_consultas_por_renglon(self):
        from finanzas.services.factura_proveedor_recepcion import validar_alta_contra_recepcion

        otra = RecepcionDetalle.objects.create(
            recepcion=self.recepcion, orden_compra_detalle=self.oc_detalle, producto=self.producto,
            cantidad_recibida=5,
        )

        def consultas(partidas):
            lineas = [{"recepcion_detalle": p, "cantidad": Decimal("1")} for p in partidas]
            with transaction.atomic(), CaptureQueriesContext(connection) as ctx:
                validar_alta_contra_recepcion(self.recepcion, "F-1", lineas)
            return len(ctx.captured_queries)

        self.assertEqual(consultas([self.recepcion_detalle]), consultas([self.recepcion_detalle, otra, otra]))


class FacturaProveedorAltaConcurrenteTests(TransactionTestCase):
    """Dos sesiones dan de alta a la vez la factura de la misma recepción (verificación de
    Compras, 11 dic: las dos respondían 201). Dos conexiones a Postgres, un hilo cada una:
    ``A`` se detiene dentro de su alta con la recepción bloqueada y sin confirmar; llega
    ``B``. Todas las esperas tienen tope y ``A`` se suelta siempre en ``finally``."""

    serialized_rollback = True
    ESPERA = 10
    PAUSA = 0.6

    def _fixture_teardown(self):
        super()._fixture_teardown()
        for alias in self._databases_names(include_mirrors=False):
            contenido = getattr(connections[alias], "_test_serialized_contents", None)
            if contenido:
                connections[alias].creation.deserialize_db_from_string(contenido)

    def setUp(self):
        super().setUp()
        from inventarios.models import Almacen

        self.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        self.empresa = Empresa.objects.create(codigo="fp-conc", razon_social="FP Concurrencia SA")
        self.sucursal = Sucursal.objects.create(empresa=self.empresa, codigo="MTY", nombre="MTY")
        self.usuario = Usuario.objects.create(
            username="fp-conc@test.mx", email="fp-conc@test.mx", empresa=self.empresa,
            sucursal_default=self.sucursal, is_admin_empresa=True,
        )
        proveedor = Proveedor.objects.create(
            empresa=self.empresa, nombre="Proveedor", moneda=self.moneda, codigo="PRV-CONC",
            razon_social="Proveedor SA", telefono="8100000000", contacto_principal="Contacto", rfc="XAXX010101000",
            email="proveedor@test.mx",
            sat_regimen_fiscal=SatRegimenFiscal.objects.create(codigo="601", descripcion="General de Ley"),
            sat_forma_pago=SatFormaPago.objects.create(codigo="03", descripcion="Transferencia"),
            sat_metodo_pago=SatMetodoPago.objects.create(codigo="PUE", descripcion="Pago en una sola exhibición"),
        )
        producto = Producto.objects.create(empresa=self.empresa, nombre="Insumo", tipo=_tipo_producto())
        oc = OrdenCompra.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, proveedor=proveedor, moneda=self.moneda,
            usuario=self.usuario, fecha_oc=date.today(),
        )
        oc_detalle = OrdenCompraDetalle.objects.create(
            orden_compra=oc, producto=producto, sucursal=self.sucursal, cantidad=15, precio=Decimal("10.00"),
        )
        almacen = Almacen.objects.create(empresa=self.empresa, sucursal=self.sucursal, codigo="A-FP", nombre="Almacén")
        self.recepcion = Recepcion.objects.create(
            orden_compra=oc, empresa=self.empresa, sucursal=self.sucursal, proveedor=proveedor, almacen=almacen,
            usuario=self.usuario, folio="RC-CONC", fecha_recepcion=timezone.now(),
        )
        partida = RecepcionDetalle.objects.create(
            recepcion=self.recepcion, orden_compra_detalle=oc_detalle, producto=producto, cantidad_recibida=15,
        )
        self.body = {
            "sucursal": self.sucursal.pk, "proveedor": proveedor.pk, "oc": oc.pk, "recepcion": self.recepcion.pk,
            "moneda": self.moneda.pk, "estatus": FacturaProveedor.FacturaProveedorStatus.REGISTRADA.value,
            "factura_proveedor_detalles": [{
                "oc_detalle": oc_detalle.pk, "recepcion_detalle": partida.pk, "producto": producto.pk,
                "cantidad": "15", "precio_unitario": "10.00",
            }],
        }

    def _en_hilo(self, nombre, resultados, clave, folio):
        def correr():
            try:
                api = APIClient()
                api.force_authenticate(self.usuario)
                headers = {"Idempotency-Key": clave} if clave else {}
                resultados[nombre] = api.post(
                    FACTURAS_PROVEEDOR_URL, {**self.body, "folio": folio}, format="json", headers=headers,
                )
                resultados[f"{nombre}_fin"] = time.perf_counter()
            finally:
                connection.close()

        hilo = threading.Thread(target=correr, name=nombre, daemon=True)
        hilo.start()
        return hilo

    def _carrera(self, clave_a=None, clave_b=None, folio_b="F-B"):
        """``B`` manda otro folio por omisión: si falla, es por la cantidad, no por el folio."""
        original = finanzas_views.validar_alta_contra_recepcion
        dentro, soltar, momentos, resultados = threading.Event(), threading.Event(), {}, {}

        def envuelto(*args, **kwargs):
            original(*args, **kwargs)
            if threading.current_thread().name == "A":
                dentro.set()
                soltar.wait(self.ESPERA)
                momentos["liberado"] = time.perf_counter()

        with patch.object(finanzas_views, "validar_alta_contra_recepcion", envuelto):
            a = self._en_hilo("A", resultados, clave_a, "F-A")
            b = None
            try:
                self.assertTrue(dentro.wait(self.ESPERA), "A no llegó a su alta.")
                b = self._en_hilo("B", resultados, clave_b, folio_b)
                time.sleep(self.PAUSA)  # B ya espera el candado de la recepción o la reserva de la clave
            finally:
                soltar.set()
                a.join(self.ESPERA)
                if b is not None:
                    b.join(self.ESPERA)
        self.assertFalse(a.is_alive() or (b is not None and b.is_alive()), "Un hilo no terminó.")
        return resultados, momentos

    def test_dos_sesiones_sin_clave_no_facturan_dos_veces(self):
        resultados, momentos = self._carrera()

        a, b = resultados["A"], resultados["B"]
        self.assertEqual((a.status_code, b.status_code), (201, 400), (a.content, b.content))
        self.assertEqual(
            b.json()["factura_proveedor_detalles"]["0"]["cantidad"],
            ["Solo quedan 0 por facturar (recibido 15, ya facturado 15)."],
        )
        self.assertGreater(resultados["B_fin"], momentos["liberado"])  # B esperó el candado de A
        self.assertEqual(FacturaProveedor.objects.filter(recepcion=self.recepcion).count(), 1)
        self.assertEqual(CuentaPorPagar.objects.filter(factura_proveedor__recepcion=self.recepcion).count(), 1)

    def test_misma_clave_al_mismo_tiempo_una_sola_factura(self):
        clave = str(uuid.uuid4())
        resultados, _ = self._carrera(clave, clave, folio_b="F-A")  # el mismo body que A

        a, b = resultados["A"], resultados["B"]
        self.assertEqual((a.status_code, b.status_code), (201, 201), (a.content, b.content))
        self.assertEqual(b.json()["id"], a.json()["id"])
        self.assertEqual(FacturaProveedor.objects.filter(recepcion=self.recepcion).count(), 1)
        self.assertEqual(CuentaPorPagar.objects.filter(factura_proveedor__recepcion=self.recepcion).count(), 1)


# -- Auditoría Facturama 14 dic 2026: notas de crédito, cancelaciones con cobros y REP ----


class FacturamaComoSandbox:
    """``create_cfdi_emision`` falso con lo que la auditoría del 14 dic 2026 vio en el sandbox: el
    mismo comprobante enviado otra vez regresa el CFDI ya emitido (el mismo UUID); uno distinto,
    un CFDI nuevo. El CFDI ``n`` tiene el UUID ``uuid(n)`` y el id ``FID-n``."""

    def __init__(self):
        self.emitidos = {}
        self.candado = threading.Lock()

    @staticmethod
    def uuid(n):
        return f"5bf42a12-0000-4000-8000-{n:012d}"

    @classmethod
    def respuesta(cls, n):
        return {"Id": f"FID-{n}", "Complement": {"TaxStamp": {"Uuid": cls.uuid(n), "Date": "2026-12-14T10:00:00"}}}

    def __call__(self, payload):
        with self.candado:
            clave = json.dumps(payload, sort_keys=True, default=str)
            if clave not in self.emitidos:
                self.emitidos[clave] = self.respuesta(len(self.emitidos) + 1)
            return self.emitidos[clave]


TIMEOUT_FACTURAMA = FacturamaAPIException("Timeout de lectura", status_code=None, details={})


@override_settings(FACTURAMA_EMPRESA_CODIGO="acme")
class AuditoriaFacturamaBase(MotorPolizasBase):
    """Empresa que timbra con Facturama (mockeado como el sandbox), contabilización encendida con
    las cuentas de facturas, notas de crédito y cobros, y una cuenta bancaria con su cuenta."""

    def setUp(self):
        super().setUp()
        Sucursal.objects.filter(pk=self.sucursal.pk).update(cp="64000")
        Cliente.objects.filter(pk=self.a["cliente"].pk).update(
            rfc="URE180429TM6", razon_social="UNIVERSIDAD ROBOTICA ESPAÑOLA",
            sat_regimen_fiscal=self.sat_regimen_fiscal, codigo_postal="86991",
        )
        Producto.objects.filter(pk=self.a["producto"].pk).update(
            sat_prodserv=SatClaveProdServ.objects.create(codigo="53102700", descripcion="Uniformes"),
            sat_unidad=SatClaveUnidad.objects.create(codigo="H87", descripcion="Pieza"),
        )
        patcher = patch("finanzas.services.factura_timbrado_service.FacturamaService")
        self.facturama = patcher.start().return_value
        self.addCleanup(patcher.stop)
        self.sandbox = FacturamaComoSandbox()
        self.facturama.create_cfdi_emision.side_effect = self.sandbox
        self.devoluciones = self._cuenta("4210", CuentaContable.CuentaTipo.INGRESO)
        self._config(ConceptoContable.DEVOLUCIONES_VENTAS, self.devoluciones)
        self.banco_contable = self._cuenta("1020", CuentaContable.CuentaTipo.ACTIVO)
        self.cuenta_bancaria = self._crear_cuenta_bancaria(self.empresa)
        self.cuenta_bancaria.cuenta_contable = self.banco_contable
        self.cuenta_bancaria.save()

    def _api(self):
        return self._client(self.a["usuario"])

    def _factura(self):
        """Factura timbrada (CFDI 1 del sandbox) y emitida por 116.00, con su CxC."""
        resp = self._api().post(ONBOARDING_URL, {
            "pedido": self.a["pedido"].pk,
            "factura_detalles": [{"pedido_detalle_talla": self.a["talla_pedido"].pk, "cantidad": 1}],
        }, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        factura = Factura.objects.get(pk=resp.data["id"])
        for accion in ("timbrar", "emitir"):
            resp = self._api().post(f"{FACTURAS_URL}{factura.pk}/{accion}/", {}, format="json")
            self.assertEqual(resp.status_code, 200, resp.data)
        factura.refresh_from_db()
        cxc = CuentaPorCobrar.objects.get(factura=factura)
        self.assertEqual((factura.total, cxc.saldo), (Decimal("116.00"), Decimal("116.00")))
        return factura, cxc

    def _nota(self, factura, *, clave=None, folio=None, subtotal="50.00", impuestos="8.00", total="58.00",
              estatus="Emitida"):
        datos = {"factura": factura.pk, "cliente": self.a["cliente"].pk, "estatus": estatus, "motivo": "Descuento",
                 "subtotal": subtotal, "impuestos": impuestos, "total": total}
        if folio is not None:
            datos["folio"] = folio
        headers = {"Idempotency-Key": clave} if clave else {}
        return self._api().post(NOTAS_CREDITO_URL, datos, format="json", headers=headers)

    def _nota_timbrada(self, factura, folio="NC-1"):
        resp = self._nota(factura, folio=folio)
        self.assertEqual(resp.status_code, 201, resp.data)
        nota = NotaCredito.objects.get(pk=resp.data["id"])
        self.assertIsNotNone(nota.cfdi_uuid)
        return nota

    def _cancelar_nota(self, nota, motivo_sat="02", **datos):
        if motivo_sat is not None:
            datos["motivo_sat"] = motivo_sat
        datos.setdefault("motivo", MOTIVO_PRUEBA)
        return self._api().post(f"{NOTAS_CREDITO_URL}{nota.pk}/cancelar/", datos, format="json")

    def _cancelar_factura(self, factura, motivo_sat="02"):
        return self._api().post(
            f"{FACTURAS_URL}{factura.pk}/cancelar/", {"motivo_sat": motivo_sat, "motivo": MOTIVO_PRUEBA}, format="json"
        )

    def _cobrar(self, cxc, importe):
        resp = self._api().post(COBROS_URL, {
            "cliente": self.a["cliente"].pk, "cuenta_bancaria": self.cuenta_bancaria.pk,
            "total_cobrado": importe, "cobro_detalles": [{"cxc": cxc.pk, "importe_aplicado": importe}],
        }, format="json")
        self.assertEqual(resp.status_code, 201, resp.data)
        cobro = Cobro.objects.get(pk=resp.data["id"])
        self.assertEqual(cobro.estatus, Cobro.Estatus.APLICADO)
        return cobro

    def _polizas(self, origen_tipo, origen_id):
        """``(pólizas, contrapólizas)`` del documento."""
        propias = Poliza.objects.filter(origen_tipo=origen_tipo, origen_id=origen_id, poliza_reversa_de__isnull=True)
        reversas = Poliza.objects.filter(poliza_reversa_de__origen_tipo=origen_tipo, poliza_reversa_de__origen_id=origen_id)
        return propias.count(), reversas.count()

    def _saldo(self, cxc):
        cxc.refresh_from_db()
        return cxc.saldo

    def _reportes_cuadran(self, saldo_clientes):
        """Balanza, libro diario y auxiliar de Clientes con todo lo contabilizado hasta hoy."""
        periodo = {"fecha_inicio": "2020-01-01", "fecha_fin": str(timezone.localdate())}
        balanza = self._api().get(f"{REPORTES_URL}balanza/", periodo)
        self.assertEqual(balanza.status_code, 200, balanza.data)
        self.assertTrue(balanza.data["cuadre_correcto"], balanza.data)
        self.assertEqual(balanza.data["total_cargos"], balanza.data["total_abonos"])
        diario = self._api().get(f"{REPORTES_URL}libro-diario/", {**periodo, "limit": 500})
        self.assertEqual(diario.status_code, 200, diario.data)
        self.assertEqual(diario.data["total_cargos"], diario.data["total_abonos"])
        auxiliar = self._api().get(f"{REPORTES_URL}auxiliar/", {**periodo, "cuenta": self.clientes.pk})
        self.assertEqual(auxiliar.status_code, 200, auxiliar.data)
        self.assertEqual(Decimal(auxiliar.data["saldo_final"]), Decimal(saldo_clientes))


class NotaCreditoDuplicadaAuditoriaTests(AuditoriaFacturamaBase):
    """Bloqueo A: ``POST notas-credito/`` repetido o en paralelo ya no deja dos notas sobre el mismo
    CFDI, ni la CxC descontada dos veces, ni un 500 en HTML con la nota colgada."""

    def test_folio_repetido_responde_400_y_no_crea_otra_nota(self):
        factura, cxc = self._factura()
        self.assertEqual(self._nota(factura, folio="NC-QA-D1").status_code, 201)

        resp = self._nota(factura, folio="nc-qa-d1")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("Ya existe una nota de crédito con el folio nc-qa-d1", str(resp.data["folio"]))
        self.assertEqual(NotaCredito.objects.filter(factura=factura).count(), 1)
        self.assertEqual(self._saldo(cxc), Decimal("58.00"))
        self.assertEqual(self.facturama.create_cfdi_emision.call_count, 2)  # factura y la primera nota

    def test_uuid_de_otra_nota_no_se_guarda_y_la_cxc_baja_una_vez(self):
        """El caso de la auditoría: Facturama devolvió a la segunda nota el CFDI de la primera.
        Antes: 500 en HTML, la nota aplicada, con el timbre pendiente y sin póliza."""
        factura, cxc = self._factura()
        primera = self._nota_timbrada(factura, folio="NC-1")
        self.facturama.create_cfdi_emision.side_effect = lambda payload: FacturamaComoSandbox.respuesta(2)

        resp = self._nota(factura, folio="NC-2")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("la nota de crédito NC-1", str(resp.data["cfdi"]))
        self.assertIn("no quedó timbrado", str(resp.data["cfdi"]))
        self.assertEqual(resp.data["nota_credito"]["estatus"], NotaCredito.Estatus.CANCELADA)
        segunda = NotaCredito.objects.get(pk=resp.data["nota_credito"]["id"])
        self.assertEqual(
            (segunda.cfdi_uuid, segunda.facturama_id, segunda.cfdi_pendiente), (None, None, False)
        )
        primera.refresh_from_db()
        self.assertEqual(primera.cfdi_uuid, FacturamaComoSandbox.uuid(2))
        self.assertEqual(self._saldo(cxc), Decimal("58.00"))  # solo la primera
        self.assertEqual(self._polizas("NotaCredito", primera.pk), (1, 0))
        self.assertEqual(self._polizas("NotaCredito", segunda.pk), (0, 0))
        self._reportes_cuadran("58.00")

    def test_patch_que_emite_con_uuid_ajeno_regresa_a_borrador(self):
        factura, cxc = self._factura()
        self._nota_timbrada(factura, folio="NC-1")
        borrador = self._nota(factura, folio="NC-2", estatus="Borrador")
        self.assertEqual(borrador.status_code, 201, borrador.data)
        self.facturama.create_cfdi_emision.side_effect = lambda payload: FacturamaComoSandbox.respuesta(2)

        resp = self._api().patch(f"{NOTAS_CREDITO_URL}{borrador.data['id']}/", {"estatus": "Emitida"}, format="json")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("no quedó timbrado", str(resp.data["cfdi"]))
        nota = NotaCredito.objects.get(pk=borrador.data["id"])
        self.assertEqual((nota.estatus, nota.cfdi_uuid, nota.cfdi_pendiente), ("Borrador", None, False))
        self.assertEqual(self._saldo(cxc), Decimal("58.00"))

    def test_choque_en_el_indice_unico_por_una_carrera_tampoco_responde_500(self):
        """Otra petición guarda el mismo UUID entre la consulta y el ``UPDATE``: el índice único
        decide y se resuelve igual que el duplicado visto en la consulta."""
        from finanzas.services import factura_timbrado_service

        factura, cxc = self._factura()
        primera = self._nota_timbrada(factura, folio="NC-1")
        self.facturama.create_cfdi_emision.side_effect = lambda payload: FacturamaComoSandbox.respuesta(2)
        original, consultas = factura_timbrado_service._dueno_del_uuid, []

        def no_lo_ve_la_primera_vez(*args):
            consultas.append(args)
            return None if len(consultas) == 1 else original(*args)

        with patch.object(factura_timbrado_service, "_dueno_del_uuid", side_effect=no_lo_ve_la_primera_vez):
            resp = self._nota(factura, folio="NC-2")

        self.assertEqual(len(consultas), 2)  # la consulta que no lo vio y la de después del choque
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("la nota de crédito NC-1", str(resp.data["cfdi"]))
        self.assertEqual(resp.data["nota_credito"]["estatus"], NotaCredito.Estatus.CANCELADA)
        primera.refresh_from_db()
        self.assertEqual(primera.cfdi_uuid, FacturamaComoSandbox.uuid(2))
        self.assertEqual(self._saldo(cxc), Decimal("58.00"))

    def test_conciliar_no_le_asigna_el_cfdi_de_otra_nota(self):
        """Facturama contestó sin UUID pero con el id del CFDI de la primera nota (el que ya tenía
        ese comprobante); al conciliar, ese CFDI no se le asigna también a la segunda."""
        factura, cxc = self._factura()
        self._nota_timbrada(factura, folio="NC-1")
        self.facturama.create_cfdi_emision.side_effect = lambda payload: {"Id": "FID-2"}
        resp = self._nota(factura, folio="NC-2")
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("no confirmó", str(resp.data["cfdi"]))
        segunda = NotaCredito.objects.get(pk=resp.data["nota_credito"]["id"])
        self.assertEqual((segunda.cfdi_pendiente, segunda.facturama_id), (True, "FID-2"))
        NotaCredito.objects.filter(pk=segunda.pk).update(cfdi_pendiente_desde=timezone.now() - timedelta(minutes=10))
        self.facturama.get_cfdi.return_value = FacturamaComoSandbox.respuesta(2)

        resp = self._api().post(f"{NOTAS_CREDITO_URL}{segunda.pk}/conciliar-cfdi/", {}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.data["resultado"], "liberado")
        self.assertIn("la nota de crédito NC-1", resp.data["aviso"])
        segunda.refresh_from_db()
        self.assertEqual((segunda.cfdi_uuid, segunda.facturama_id, segunda.cfdi_pendiente), (None, None, False))
        # Sin CFDI se cancela solo en el ERP: la CxC regresa una vez y la póliza tiene su contrapóliza.
        self.assertEqual(self._cancelar_nota(segunda).status_code, 200)
        self.facturama.cancel_cfdi.assert_not_called()
        self.assertEqual(self._saldo(cxc), Decimal("58.00"))
        self.assertEqual(self._polizas("NotaCredito", segunda.pk), (1, 1))

    def test_timeout_al_crear_y_reintento_con_la_misma_clave_no_vuelve_a_timbrar(self):
        factura, cxc = self._factura()
        clave = str(uuid.uuid4())
        self.facturama.create_cfdi_emision.side_effect = TIMEOUT_FACTURAMA

        primera = self._nota(factura, clave=clave, folio="NC-7")

        self.assertEqual(primera.status_code, 400, primera.data)
        self.assertIn("no confirmó", str(primera.data["cfdi"]))
        self.assertEqual(primera.data["nota_credito"]["estatus"], NotaCredito.Estatus.EMITIDA)
        nota = NotaCredito.objects.get(pk=primera.data["nota_credito"]["id"])
        self.assertTrue(nota.cfdi_pendiente)
        llamadas = self.facturama.create_cfdi_emision.call_count

        repetida = self._nota(factura, clave=clave, folio="NC-7")

        self.assertEqual(repetida.status_code, 201, repetida.data)
        self.assertEqual((repetida.data["id"], repetida.data["cfdi_pendiente"]), (nota.pk, True))
        self.assertEqual(self.facturama.create_cfdi_emision.call_count, llamadas)  # no se timbra a ciegas
        self.assertEqual(NotaCredito.objects.filter(factura=factura).count(), 1)
        self.assertEqual(self._saldo(cxc), Decimal("58.00"))
        self.assertEqual(self._polizas("NotaCredito", nota.pk), (1, 0))

        otro_body = self._nota(factura, clave=clave, folio="NC-8")
        self.assertEqual(otro_body.status_code, 400, otro_body.data)
        self.assertIn("idempotency_key", otro_body.data)

    def test_alta_interrumpida_antes_del_timbre_se_termina_con_la_misma_clave(self):
        """El proceso se cae entre la transacción del alta y Facturama: la nota quedó Emitida y
        aplicada, sin CFDI, sin reserva y sin póliza. El reintento con la misma clave termina ESA
        nota: la timbra una vez y genera su póliza; no crea otra ni descuenta otra vez."""
        factura, cxc = self._factura()
        clave = str(uuid.uuid4())
        with patch.object(NotaCreditoViewSet, "_completar_emision", side_effect=RuntimeError("proceso caído")):
            with self.assertRaises(RuntimeError):
                self._nota(factura, clave=clave, folio="NC-9")
        nota = NotaCredito.objects.get(factura=factura)
        self.assertEqual((nota.estatus, nota.cfdi_uuid, nota.cfdi_pendiente), ("Emitida", None, False))
        self.assertEqual(self._polizas("NotaCredito", nota.pk), (0, 0))
        self.assertEqual(self._saldo(cxc), Decimal("58.00"))

        resp = self._nota(factura, clave=clave, folio="NC-9")

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual((resp.data["id"], resp.data["cfdi_uuid"]), (nota.pk, FacturamaComoSandbox.uuid(2)))
        self.assertEqual(self.facturama.create_cfdi_emision.call_count, 2)  # factura y nota, una vez cada una
        self.assertEqual(NotaCredito.objects.filter(factura=factura).count(), 1)
        self.assertEqual(self._saldo(cxc), Decimal("58.00"))
        self.assertEqual(self._polizas("NotaCredito", nota.pk), (1, 0))
        # Un tercer envío ya no hace nada más.
        self.assertEqual(self._nota(factura, clave=clave, folio="NC-9").status_code, 201)
        self.assertEqual(self.facturama.create_cfdi_emision.call_count, 2)
        self.assertEqual(self._polizas("NotaCredito", nota.pk), (1, 0))

    def test_sin_folio_toma_el_de_la_serie_de_notas_y_salta_los_capturados(self):
        SerieFolio.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, tipo_documento="Nota de Crédito", serie="C", folio_actual=0,
        )
        factura, cxc = self._factura()
        capturada = self._nota(factura, folio="C-000002", estatus="Borrador", subtotal="10.00", impuestos="1.60",
                               total="11.60")
        self.assertEqual(capturada.status_code, 201, capturada.data)

        folios = []
        for _ in range(2):
            resp = self._nota(factura, subtotal="10.00", impuestos="1.60", total="11.60")
            self.assertEqual(resp.status_code, 201, resp.data)
            folios.append(resp.data["folio"])

        self.assertEqual(folios, ["C-000001", "C-000003"])
        payloads = [c.args[0] for c in self.facturama.create_cfdi_emision.call_args_list[1:]]
        self.assertEqual([p["Items"][0]["Description"].split(":")[0] for p in payloads],
                         ["Nota de crédito C-000001", "Nota de crédito C-000003"])
        self.assertEqual(len({p["Items"][0]["Description"] for p in payloads}), 2)
        self.assertEqual(self._saldo(cxc), Decimal("92.80"))

    def test_una_serie_c_de_otro_tipo_no_se_usa_para_notas(self):
        # «NC» es una abreviatura: no basta para saber que la serie es de notas de crédito.
        for tipo in ("Factura", "NC"):
            SerieFolio.objects.create(
                empresa=self.empresa, sucursal=self.sucursal, tipo_documento=tipo, serie="C", folio_actual=0,
            )
        factura, _ = self._factura()

        with CaptureQueriesContext(connection) as ctx:
            resp = self._nota(factura)

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertIsNone(resp.data["folio"])
        # Los diez tipos de nota se prueban en una sola consulta, no en una por tipo.
        busquedas = [q["sql"] for q in ctx.captured_queries
                     if 'FROM "series_folios"' in q["sql"] and "NOTA_CREDITO" in q["sql"]]
        self.assertEqual(len(busquedas), 1, busquedas)

    def test_la_serie_de_notas_capturada_en_mayusculas_con_acento_se_usa(self):
        # El front guarda el tipo en mayúsculas; ``UPPER`` con locale C no convierte la «é».
        SerieFolio.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, tipo_documento="NOTA DE CRÉDITO", serie="C", folio_actual=0,
        )
        factura, _ = self._factura()

        resp = self._nota(factura)

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data["folio"], "C-000001")


class CancelarFacturaConRelacionadosAuditoriaTests(AuditoriaFacturamaBase):
    """Bloqueo B: una factura con cobros aplicados, REP vigentes o notas de crédito vigentes no se
    cancela; se cancelan antes, en el orden del SAT, y cada reversa queda una sola vez."""

    def _con_rep(self, cobro, **campos):
        Cobro.objects.filter(pk=cobro.pk).update(
            **{"rep_uuid": f"REP-UUID-{cobro.pk}", "rep_facturama_id": "REP-ID", **campos}
        )
        cobro.refresh_from_db()
        return cobro

    def test_con_rep_vigente_responde_400_sin_llamar_al_sat(self):
        factura, cxc = self._factura()
        cobro = self._con_rep(self._cobrar(cxc, "50.00"))

        resp = self._cancelar_factura(factura)

        self.assertEqual(resp.status_code, 400, resp.data)
        mensaje = resp.data["estatus"][0]
        self.assertIn(f"cancela ante el SAT el REP de {cobro.folio} (UUID {cobro.rep_uuid})", mensaje)
        self.assertIn(f"cancela los cobros {cobro.folio}", mensaje)
        self.assertLess(mensaje.index("REP"), mensaje.index("cancela los cobros"))
        self.facturama.cancel_cfdi.assert_not_called()
        factura.refresh_from_db()
        self.assertEqual(
            (factura.estatus, factura.cfdi_cancelado, factura.cfdi_cancelacion_en_curso_desde),
            (Factura.FacturaStatus.EMITIDA, False, None),
        )
        self.assertEqual(self._saldo(cxc), Decimal("66.00"))

    def test_rep_sin_confirmar_o_con_cancelacion_esperando_al_receptor_tambien_bloquea(self):
        factura, cxc = self._factura()
        sin_confirmar = self._cobrar(cxc, "10.00")
        Cobro.objects.filter(pk=sin_confirmar.pk).update(rep_pendiente=True)
        esperando = self._con_rep(self._cobrar(cxc, "10.00"), rep_cancelacion_solicitada=True)

        resp = self._cancelar_factura(factura)

        self.assertEqual(resp.status_code, 400, resp.data)
        mensaje = resp.data["estatus"][0]
        self.assertIn(f"confirma el REP con timbrado sin confirmar de {sin_confirmar.folio}", mensaje)
        self.assertIn(f"{esperando.folio} (UUID {esperando.rep_uuid}, cancelación esperando al receptor)", mensaje)
        self.facturama.cancel_cfdi.assert_not_called()

    def test_en_orden_rep_cobro_nota_y_factura_todo_queda_cancelado_una_vez(self):
        factura, cxc = self._factura()
        cobro = self._con_rep(self._cobrar(cxc, "50.00"))
        nota = self._nota_timbrada(factura)
        self.assertEqual(self._saldo(cxc), Decimal("8.00"))
        self.facturama.cancel_cfdi.return_value = {"Status": "canceled"}

        bloqueada = self._cancelar_factura(factura)
        self.assertEqual(bloqueada.status_code, 400, bloqueada.data)
        self.assertIn(f"cancela las notas de crédito {nota.folio}", bloqueada.data["estatus"][0])

        rep = self._api().post(f"{COBROS_URL}{cobro.pk}/cancelar-rep/", {"motivo_sat": "02", "motivo": MOTIVO_PRUEBA},
                               format="json")
        self.assertEqual(rep.status_code, 200, rep.data)
        # Sin REP sigue el cobro aplicado: la factura todavía no se cancela.
        self.assertEqual(self._cancelar_factura(factura).status_code, 400)
        self.assertEqual(
            self._api().post(f"{COBROS_URL}{cobro.pk}/cancelar/", {"motivo": MOTIVO_PRUEBA}, format="json").status_code,
            200,
        )
        self.assertEqual(self._saldo(cxc), Decimal("58.00"))
        self.assertEqual(self._cancelar_nota(nota).status_code, 200)
        self.assertEqual(self._saldo(cxc), Decimal("116.00"))

        resp = self._cancelar_factura(factura)

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(
            [c.args for c in self.facturama.cancel_cfdi.call_args_list],
            [("REP-ID", "02"), ("FID-2", "02"), ("FID-1", "02")],  # REP, nota de crédito y factura
        )
        factura.refresh_from_db()
        cxc.refresh_from_db()
        self.assertEqual((factura.estatus, factura.cfdi_cancelado), (Factura.FacturaStatus.CANCELADA, True))
        self.assertEqual(cxc.estatus, CuentaPorCobrar.EstatusCxC.CANCELADA)
        cobro.refresh_from_db()
        self.assertEqual((cobro.estatus, cobro.rep_uuid, cobro.rep_cancelado_uuid),
                         (Cobro.Estatus.CANCELADO, None, f"REP-UUID-{cobro.pk}"))
        for origen, pk in (("Factura", factura.pk), ("Cobro", cobro.pk), ("NotaCredito", nota.pk)):
            self.assertEqual(self._polizas(origen, pk), (1, 1), origen)
        self._reportes_cuadran("0.00")

    def test_cobro_aplicado_entre_la_primera_validacion_y_el_candado_tambien_se_detecta(self):
        """La validación con la factura bloqueada (antes de reservar ante el SAT) ve el cobro que otra
        sesión aplicó después de la validación sin candado."""
        from finanzas.services import factura_cancelacion_service

        factura, cxc = self._factura()
        original, cobros = factura_cancelacion_service.exigir_sin_relacionados_vigentes, []

        def otra_sesion_cobra(f):
            original(f)
            if not cobros:
                cobros.append(self._cobrar(cxc, "20.00"))

        with patch.object(factura_cancelacion_service, "exigir_sin_relacionados_vigentes", side_effect=otra_sesion_cobra):
            resp = self._cancelar_factura(factura)

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn(f"cancela los cobros {cobros[0].folio}", resp.data["estatus"][0])
        self.facturama.cancel_cfdi.assert_not_called()
        factura.refresh_from_db()
        self.assertEqual((factura.estatus, factura.cfdi_cancelacion_en_curso_desde), (Factura.FacturaStatus.EMITIDA, None))
        self.assertEqual(self._saldo(cxc), Decimal("96.00"))

    def test_ya_cancelada_en_el_erp_con_rep_vigente_no_cancela_su_cfdi(self):
        """El estado que dejó la QA (F-00119): factura cancelada con el cobro y su REP vigentes."""
        factura, cxc = self._factura()
        cobro = self._con_rep(self._cobrar(cxc, "50.00"))
        Factura.objects.filter(pk=factura.pk).update(estatus=Factura.FacturaStatus.CANCELADA)

        resp = self._cancelar_factura(factura)

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn(cobro.rep_uuid, resp.data["estatus"][0])
        self.facturama.cancel_cfdi.assert_not_called()


class CancelarNotaCreditoTimbradaAuditoriaTests(AuditoriaFacturamaBase):
    """Bloqueo C: ``cancelar/`` de una nota timbrada cancela su CFDI de egreso ante el SAT con
    Facturama y solo con ``canceled`` la cancela en el ERP: la CxC regresa una vez, con su
    contrapóliza, y queda el rastro del UUID, el motivo SAT y quién canceló."""

    def setUp(self):
        super().setUp()
        self.factura, self.cxc = self._factura()
        self.nota = self._nota_timbrada(self.factura)
        self.assertEqual((self.nota.facturama_id, self._saldo(self.cxc)), ("FID-2", Decimal("58.00")))

    def test_cancela_ante_el_sat_y_luego_en_el_erp_una_sola_vez(self):
        self.facturama.cancel_cfdi.return_value = {"Status": "canceled"}

        resp = self._cancelar_nota(self.nota, motivo_sat="02")

        self.assertEqual(resp.status_code, 200, resp.data)
        self.facturama.cancel_cfdi.assert_called_once_with("FID-2", "02")
        self.nota.refresh_from_db()
        self.assertEqual(
            (self.nota.estatus, self.nota.cfdi_cancelado, self.nota.cfdi_cancelacion_motivo, self.nota.cfdi_uuid),
            (NotaCredito.Estatus.CANCELADA, True, "02", FacturamaComoSandbox.uuid(2)),
        )
        self.assertEqual((self.nota.motivo_cancelacion, self.nota.cancelado_por_id), (MOTIVO_PRUEBA, self.a["usuario"].pk))
        self.assertEqual((resp.data["cfdi_cancelado"], resp.data["cfdi_cancelacion_solicitada"]), (True, False))
        self.cxc.refresh_from_db()
        self.assertEqual((self.cxc.saldo, self.cxc.estatus), (Decimal("116.00"), CuentaPorCobrar.EstatusCxC.PENDIENTE))
        self.assertEqual(self._polizas("NotaCredito", self.nota.pk), (1, 1))

        otra = self._cancelar_nota(self.nota)

        self.assertEqual(otra.status_code, 400, otra.data)
        self.assertEqual(self.facturama.cancel_cfdi.call_count, 1)
        self.assertEqual(self._saldo(self.cxc), Decimal("116.00"))
        self.assertEqual(self._polizas("NotaCredito", self.nota.pk), (1, 1))
        self._reportes_cuadran("116.00")

    def test_sin_motivo_sat_responde_400_sin_llamar_a_facturama(self):
        resp = self._cancelar_nota(self.nota, motivo_sat=None)

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("motivo_sat", resp.data)
        self.facturama.cancel_cfdi.assert_not_called()
        self.nota.refresh_from_db()
        self.assertEqual((self.nota.estatus, self.nota.cfdi_cancelacion_en_curso_desde), ("Emitida", None))

    def test_pendiente_de_aceptacion_no_cancela_en_el_erp_y_el_reintento_termina(self):
        self.facturama.cancel_cfdi.return_value = {"Status": "pending"}

        resp = self._cancelar_nota(self.nota, motivo_sat="02")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("cancelacion_pendiente", resp.data)
        self.nota.refresh_from_db()
        self.assertEqual(
            (self.nota.estatus, self.nota.cfdi_cancelacion_solicitada, self.nota.cfdi_cancelado),
            ("Emitida", True, False),
        )
        self.assertEqual(self._saldo(self.cxc), Decimal("58.00"))
        self.assertEqual(self._polizas("NotaCredito", self.nota.pk), (1, 0))

        otro_motivo = self._cancelar_nota(self.nota, motivo_sat="03")
        self.assertEqual(otro_motivo.status_code, 400, otro_motivo.data)
        self.assertIn("motivo_sat", otro_motivo.data)
        self.assertEqual(self.facturama.cancel_cfdi.call_count, 1)

        self.facturama.cancel_cfdi.return_value = {"Status": "canceled"}
        resp = self._cancelar_nota(self.nota, motivo_sat=None)  # el reintento reusa el 02

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual([c.args for c in self.facturama.cancel_cfdi.call_args_list], [("FID-2", "02"), ("FID-2", "02")])
        self.nota.refresh_from_db()
        self.assertEqual((self.nota.estatus, self.nota.cfdi_cancelado), (NotaCredito.Estatus.CANCELADA, True))
        self.assertEqual(self._saldo(self.cxc), Decimal("116.00"))
        self.assertEqual(self._polizas("NotaCredito", self.nota.pk), (1, 1))

    def test_timeout_al_cancelar_deja_la_reserva_y_no_toca_la_cxc(self):
        self.facturama.cancel_cfdi.side_effect = TIMEOUT_FACTURAMA

        resp = self._cancelar_nota(self.nota, motivo_sat="02")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("no se sabe si se canceló", str(resp.data["cfdi"]))
        self.nota.refresh_from_db()
        self.assertEqual(self.nota.estatus, "Emitida")
        self.assertIsNotNone(self.nota.cfdi_cancelacion_en_curso_desde)
        self.assertEqual(self.nota.cfdi_cancelacion_motivo, "02")
        self.assertEqual(self._saldo(self.cxc), Decimal("58.00"))

        en_curso = self._cancelar_nota(self.nota, motivo_sat="02")
        self.assertEqual(en_curso.status_code, 400, en_curso.data)
        self.assertIn("en curso", str(en_curso.data["cfdi"]))
        self.assertEqual(self.facturama.cancel_cfdi.call_count, 1)

        NotaCredito.objects.filter(pk=self.nota.pk).update(
            cfdi_cancelacion_en_curso_desde=timezone.now() - timedelta(minutes=10)
        )
        self.assertIn("motivo_sat", self._cancelar_nota(self.nota, motivo_sat="03").data)
        self.facturama.cancel_cfdi.side_effect = None
        self.facturama.cancel_cfdi.return_value = {"Status": "canceled"}

        resp = self._cancelar_nota(self.nota, motivo_sat="02")

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(self._saldo(self.cxc), Decimal("116.00"))
        self.assertEqual(self._polizas("NotaCredito", self.nota.pk), (1, 1))
        self.nota.refresh_from_db()
        self.assertIsNone(self.nota.cfdi_cancelacion_en_curso_desde)

    def test_rechazo_del_sat_libera_la_reserva_y_la_nota_sigue_aplicada(self):
        self.facturama.cancel_cfdi.side_effect = FacturamaAPIException(
            "rechazo", status_code=400, details={"Message": "CFDI no cancelable"}
        )

        resp = self._cancelar_nota(self.nota, motivo_sat="03")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("CFDI no cancelable", str(resp.data["cfdi"]))
        self.nota.refresh_from_db()
        self.assertEqual(
            (self.nota.estatus, self.nota.cfdi_cancelado, self.nota.cfdi_cancelacion_en_curso_desde,
             self.nota.cfdi_cancelacion_motivo),
            ("Emitida", False, None, None),
        )
        self.assertEqual(self._saldo(self.cxc), Decimal("58.00"))

    def test_cancelada_en_el_erp_con_cfdi_vigente_solo_cancela_ante_el_sat(self):
        """Estado previo a esta corrección (o conciliado después de cancelar, #902): ya se devolvió la
        CxC; el reintento solo cancela el CFDI y no devuelve ni contabiliza otra vez."""
        NotaCredito.objects.filter(pk=self.nota.pk).update(estatus=NotaCredito.Estatus.CANCELADA)
        CuentaPorCobrar.objects.filter(pk=self.cxc.pk).update(saldo=Decimal("116.00"))
        self.facturama.cancel_cfdi.return_value = {"Status": "canceled"}

        resp = self._cancelar_nota(self.nota, motivo_sat="02")

        self.assertEqual(resp.status_code, 200, resp.data)
        self.facturama.cancel_cfdi.assert_called_once_with("FID-2", "02")
        self.nota.refresh_from_db()
        self.assertTrue(self.nota.cfdi_cancelado)
        self.assertIn("CFDI cancelado ante el SAT", self.nota.observaciones)
        self.assertEqual(self._saldo(self.cxc), Decimal("116.00"))
        self.assertEqual(self._polizas("NotaCredito", self.nota.pk), (1, 0))

    def test_dos_sesiones_a_la_vez_solo_una_llega_al_sat_y_la_cxc_regresa_una_vez(self):
        segunda = {}

        def sat(*args):
            segunda["resp"] = self._cancelar_nota(self.nota, motivo_sat="02")
            return {"Status": "canceled"}

        self.facturama.cancel_cfdi.side_effect = sat

        resp = self._cancelar_nota(self.nota, motivo_sat="02")

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(segunda["resp"].status_code, 400, segunda["resp"].data)
        self.assertIn("en curso", str(segunda["resp"].data["cfdi"]))
        self.facturama.cancel_cfdi.assert_called_once()
        self.assertEqual(self._saldo(self.cxc), Decimal("116.00"))
        self.assertEqual(self._polizas("NotaCredito", self.nota.pk), (1, 1))

    def test_la_factura_no_se_cancela_mientras_la_cancelacion_de_su_nota_espera_al_receptor(self):
        self.facturama.cancel_cfdi.return_value = {"Status": "pending"}
        self.assertIn("cancelacion_pendiente", self._cancelar_nota(self.nota).data)

        resp = self._cancelar_factura(self.factura)

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn(f"cancela las notas de crédito {self.nota.folio}", resp.data["estatus"][0])
        self.assertEqual(self.facturama.cancel_cfdi.call_count, 1)


class UnicidadComo409Tests(AuditoriaFacturamaBase):
    """Un choque con un índice único dentro de una vista de finanzas responde 409 en JSON con
    ``X-Error-Code: registro_duplicado``, no la página HTML del 500."""

    def test_indice_unico_responde_409_json(self):
        factura, _ = self._factura()
        nota = self._nota_timbrada(factura)

        def guarda_un_uuid_repetido(*args, **kwargs):
            NotaCredito.objects.create(
                factura=factura, cliente=self.a["cliente"], cfdi_uuid=nota.cfdi_uuid,
                subtotal=Decimal("1.00"), total=Decimal("1.00"),
            )

        with patch("finanzas.api.views.NotaCreditoService.reservar_folio", side_effect=guarda_un_uuid_repetido):
            resp = self._nota(factura, folio="NC-3")

        self.assertEqual(resp.status_code, 409, resp.content)
        self.assertEqual(resp["Content-Type"], "application/json")
        self.assertEqual(resp.json(), ["Otra operación registró este mismo dato al mismo tiempo. Recarga y revisa antes de volver a intentar."])
        self.assertEqual(resp["X-Error-Code"], "registro_duplicado")
        self.assertEqual(NotaCredito.objects.filter(factura=factura).count(), 1)


class NotaCreditoConcurrenteAuditoriaTests(TransactionTestCase):
    """Bloqueo A con dos conexiones a Postgres (un hilo cada una), como EC-1031.

    Todas las esperas tienen tope y los hilos se sueltan siempre en ``finally``: la prueba no
    puede colgar la suite."""

    serialized_rollback = True
    ESPERA = 10
    PAUSA = 0.6

    def setUp(self):
        super().setUp()
        moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        self.empresa = Empresa.objects.create(codigo="ncconc", razon_social="Notas concurrentes SA")
        sucursal = Sucursal.objects.create(empresa=self.empresa, codigo="MTY", nombre="MTY")
        self.cliente = Cliente.objects.create(empresa=self.empresa, nombre="Cliente", correo="c@ncconc.test")
        self.usuario = Usuario.objects.create(
            username="nc@ncconc.test", email="nc@ncconc.test", empresa=self.empresa,
            sucursal_default=sucursal, is_admin_empresa=True,
        )
        self.factura = Factura.objects.create(
            empresa=self.empresa, sucursal=sucursal, cliente=self.cliente, moneda=moneda, total=Decimal("1000.00"),
            estatus=Factura.FacturaStatus.EMITIDA, cfdi_uuid="0f0f0f0f-0000-4000-8000-000000000001",
            facturama_id="FACT-ID",
        )
        self.cxc = CuentaPorCobrar.objects.create(
            empresa=self.empresa, cliente=self.cliente, factura=self.factura,
            total=Decimal("1000.00"), saldo=Decimal("1000.00"),
        )

    def _fixture_teardown(self):
        super()._fixture_teardown()
        for alias in self._databases_names(include_mirrors=False):
            contenido = getattr(connections[alias], "_test_serialized_contents", None)
            if contenido:
                connections[alias].creation.deserialize_db_from_string(contenido)

    def _body(self, folio):
        return {"factura": self.factura.pk, "cliente": self.cliente.pk, "estatus": "Emitida",
                "subtotal": "100.00", "total": "100.00", "folio": folio}

    def _en_hilo(self, nombre, resultados, body, clave=None):
        def correr():
            try:
                api = APIClient()
                api.force_authenticate(self.usuario)
                headers = {"Idempotency-Key": clave} if clave else {}
                resultados[f"{nombre}_inicio"] = time.perf_counter()
                resultados[nombre] = api.post(NOTAS_CREDITO_URL, body, format="json", headers=headers)
                resultados[f"{nombre}_fin"] = time.perf_counter()
            except Exception as exc:  # el hilo no debe morir sin dejar rastro
                resultados[nombre] = exc
            finally:
                connection.close()

        hilo = threading.Thread(target=correr, name=nombre, daemon=True)
        hilo.start()
        return hilo

    def _carrera(self, body_a, body_b, clave_a=None, clave_b=None):
        """``A`` se detiene ya aplicada su nota, dentro de su transacción (con el candado del folio
        y, si trae clave, la reserva de la clave); ``B`` arranca entonces."""
        from finanzas.services.nota_credito_service import NotaCreditoService

        dentro, soltar, momentos, resultados = threading.Event(), threading.Event(), {}, {}
        original = NotaCreditoService.aplicar_nota_credito

        def aplicar(nota, usuario=None, poliza=True):
            original(nota, usuario, poliza)
            if threading.current_thread().name == "A":
                dentro.set()
                soltar.wait(self.ESPERA)
                momentos["liberado"] = time.perf_counter()

        with patch.object(NotaCreditoService, "aplicar_nota_credito", side_effect=aplicar):
            a = self._en_hilo("A", resultados, body_a, clave_a)
            b = None
            try:
                self.assertTrue(dentro.wait(self.ESPERA), "A no llegó a aplicar su nota.")
                b = self._en_hilo("B", resultados, body_b, clave_b)
                time.sleep(self.PAUSA)  # B ya espera el candado
            finally:
                soltar.set()
                a.join(self.ESPERA)
                if b is not None:
                    b.join(self.ESPERA)
        self.assertFalse(a.is_alive() or (b is not None and b.is_alive()), "Un hilo no terminó.")
        return resultados, momentos

    def test_dos_altas_con_el_mismo_folio_a_la_vez_solo_una_aplica(self):
        resultados, momentos = self._carrera(self._body("NC-QA-D1"), self._body("NC-QA-D1"))

        a, b = resultados["A"], resultados["B"]
        self.assertEqual((a.status_code, b.status_code), (201, 400), (a.content, b.content))
        self.assertIn("NC-QA-D1", str(b.json()["folio"]))
        self.assertEqual(NotaCredito.objects.filter(factura=self.factura).count(), 1)
        self.cxc.refresh_from_db()
        self.assertEqual(self.cxc.saldo, Decimal("900.00"))
        # B esperó el candado del folio hasta que A confirmó.
        self.assertLess(resultados["B_inicio"], momentos["liberado"])
        self.assertGreater(resultados["B_fin"], momentos["liberado"])

    def test_misma_clave_a_la_vez_una_sola_nota(self):
        clave = str(uuid.uuid4())
        resultados, momentos = self._carrera(self._body("NC-5"), self._body("NC-5"), clave, clave)

        a, b = resultados["A"], resultados["B"]
        self.assertEqual((a.status_code, b.status_code), (201, 201), (a.content, b.content))
        self.assertEqual(b.json()["id"], a.json()["id"])
        self.assertEqual(NotaCredito.objects.filter(factura=self.factura).count(), 1)
        self.cxc.refresh_from_db()
        self.assertEqual(self.cxc.saldo, Decimal("900.00"))

    @override_settings(FACTURAMA_EMPRESA_CODIGO="ncconc")
    def test_facturama_devuelve_el_mismo_uuid_a_dos_altas_simultaneas(self):
        """Dos notas distintas llegan a Facturama al mismo tiempo y reciben el mismo CFDI: una lo
        guarda; la otra lo detecta (en la consulta o en el índice único), se cancela y devuelve su
        importe. Nunca un 500."""
        barrera = threading.Barrier(2, timeout=self.ESPERA)
        respuesta = FacturamaComoSandbox.respuesta(7)

        def timbrar(payload):
            barrera.wait()  # las dos peticiones están en Facturama a la vez
            return respuesta

        resultados = {}
        with patch("finanzas.services.factura_timbrado_service.construir_payload_nota_credito", return_value={}), \
                patch("finanzas.services.factura_timbrado_service.FacturamaService") as servicio:
            servicio.return_value.create_cfdi_emision.side_effect = timbrar
            hilos = [self._en_hilo(n, resultados, self._body(f"NC-{n}")) for n in ("A", "B")]
            for hilo in hilos:
                hilo.join(self.ESPERA)
        self.assertFalse(any(h.is_alive() for h in hilos), "Un hilo no terminó.")

        codigos = sorted(resultados[n].status_code for n in ("A", "B"))
        self.assertEqual(codigos, [201, 400], [resultados[n].content for n in ("A", "B")])
        rechazada = next(resultados[n] for n in ("A", "B") if resultados[n].status_code == 400)
        self.assertIn("no quedó timbrado", str(rechazada.json()["cfdi"]))
        notas = NotaCredito.objects.filter(factura=self.factura)
        self.assertEqual(sorted(notas.values_list("estatus", flat=True)), ["Cancelada", "Emitida"])
        self.assertEqual(list(notas.exclude(cfdi_uuid=None).values_list("cfdi_uuid", flat=True)),
                         [FacturamaComoSandbox.uuid(7)])
        self.assertFalse(notas.filter(cfdi_pendiente=True).exists())
        self.cxc.refresh_from_db()
        self.assertEqual(self.cxc.saldo, Decimal("900.00"))


# -- #1822, #1823, #1824 y mensajes del REP sin confirmar -------------------------------------


class FacturaAltasIdempotentesTests(MotorPolizasBase):
    """#1822: ``registrar-pendiente-cobro/`` y ``desde-pedido/`` aceptan ``Idempotency-Key``. El
    reintento tras un timeout responde la factura que sí se creó, en vez de crear otra (con su CxC
    y su póliza) o de responder 400."""

    def _headers(self, clave):
        return {"Idempotency-Key": clave} if clave else {}

    def _pendiente(self, clave, **extra):
        body = {
            "cliente": self.a["cliente"].pk, "moneda": self.moneda.pk,
            "subtotal": "100.00", "descuento": "0.00", "impuestos": "16.00", "total": "116.00", **extra,
        }
        return self._client(self.a["usuario"]).post(
            PENDIENTE_COBRO_URL, body, format="json", headers=self._headers(clave)
        )

    def _desde_pedido(self, clave):
        return self._client(self.a["usuario"]).post(
            DESDE_PEDIDO_URL, {"pedido": self.a["pedido"].pk}, format="json", headers=self._headers(clave)
        )

    def test_pendiente_de_cobro_repetido_responde_la_misma_factura_cxc_y_poliza(self):
        clave = str(uuid.uuid4())
        antes = Factura.objects.count()
        primera = self._pendiente(clave)
        self.assertEqual(primera.status_code, 201, primera.data)
        self.assertIsNotNone(primera.data["poliza"])

        repetida = self._pendiente(clave)

        self.assertEqual(repetida.status_code, 201, repetida.data)
        self.assertEqual(repetida.data["factura"]["id"], primera.data["factura"]["id"])
        self.assertEqual(repetida.data["factura"]["folio"], primera.data["factura"]["folio"])
        self.assertEqual(repetida.data["cuenta_por_cobrar"], primera.data["cuenta_por_cobrar"])
        self.assertEqual(repetida.data["poliza"], primera.data["poliza"])
        factura_id = primera.data["factura"]["id"]
        self.assertEqual(Factura.objects.count(), antes + 1)
        self.assertEqual(CuentaPorCobrar.objects.filter(factura_id=factura_id).count(), 1)
        self.assertEqual(Poliza.objects.filter(origen_tipo="Factura", origen_id=factura_id).count(), 1)

        otro_body = self._pendiente(clave, subtotal="200.00", impuestos="32.00", total="232.00")
        self.assertEqual(otro_body.status_code, 400, otro_body.data)
        self.assertEqual(otro_body["X-Error-Code"], "idempotency_mismatch")
        self.assertEqual(Factura.objects.count(), antes + 1)

    def test_pendiente_de_cobro_sin_clave_sigue_como_antes(self):
        antes = Factura.objects.count()
        self.assertEqual(self._pendiente(None).status_code, 201)
        self.assertEqual(self._pendiente(None).status_code, 201)
        self.assertEqual(Factura.objects.count(), antes + 2)

    def test_un_alta_rechazada_no_aparta_la_clave(self):
        clave = str(uuid.uuid4())
        rechazada = self._pendiente(clave, cliente=999999)
        self.assertEqual(rechazada.status_code, 400, rechazada.data)

        corregida = self._pendiente(clave)
        self.assertEqual(corregida.status_code, 201, corregida.data)

    def test_desde_pedido_repetido_responde_la_factura_creada(self):
        from finanzas.models import ClaveIdempotencia

        clave = str(uuid.uuid4())
        primera = self._desde_pedido(clave)
        self.assertEqual(primera.status_code, 201, primera.data)

        repetida = self._desde_pedido(clave)

        self.assertEqual(repetida.status_code, 201, repetida.data)
        self.assertEqual(repetida.data["id"], primera.data["id"])
        self.assertEqual(repetida.data["folio"], primera.data["folio"])
        self.assertEqual(Factura.objects.filter(pedido=self.a["pedido"]).count(), 1)
        # Sin la clave, el reintento sigue respondiendo el 400 de siempre.
        self.assertEqual(self._desde_pedido(None).status_code, 400)
        self.assertEqual(
            ClaveIdempotencia.objects.get(clave=clave).endpoint, "finanzas.facturas.desde-pedido"
        )

    def test_la_misma_clave_en_otra_alta_es_otro_envio(self):
        """Cada alta guarda sus claves aparte: ``onboarding/`` conserva ``finanzas.facturas`` (las
        claves que ya existen siguen valiendo) y las otras dos tienen la suya."""
        from finanzas.models import ClaveIdempotencia

        clave = str(uuid.uuid4())
        self.assertEqual(self._desde_pedido(clave).status_code, 201)
        self.assertEqual(self._pendiente(clave).status_code, 201)
        onboarding = self._client(self.b["usuario"]).post(ONBOARDING_URL, {
            "pedido": self.b["pedido"].pk,
            "factura_detalles": [{"pedido_detalle_talla": self.b["talla_pedido"].pk, "cantidad": 1}],
        }, format="json", headers=self._headers(clave))
        self.assertEqual(onboarding.status_code, 200, onboarding.data)

        self.assertEqual(
            sorted(ClaveIdempotencia.objects.filter(clave=clave).values_list("endpoint", flat=True)),
            ["finanzas.facturas", "finanzas.facturas.desde-pedido", "finanzas.facturas.registrar-pendiente-cobro"],
        )


class FacturasOpenApiTests(TestCase):
    """#1824: el schema ya no anuncia ``POST /facturas/`` (responde 405); las altas que sí existen
    publican ``Idempotency-Key`` (#1822)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        import contextlib
        import io

        with contextlib.redirect_stderr(io.StringIO()):
            cls.schema = SchemaGenerator().get_schema(request=None, public=True)

    def test_facturas_sin_post_generico(self):
        rutas = self.schema["paths"]
        self.assertIn("get", rutas["/api/v1/finanzas/facturas/"])
        self.assertNotIn("post", rutas["/api/v1/finanzas/facturas/"])

    def test_altas_de_factura_y_nota_con_idempotency_key(self):
        for ruta in (ONBOARDING_URL, DESDE_PEDIDO_URL, PENDIENTE_COBRO_URL, NOTAS_CREDITO_URL):
            with self.subTest(ruta=ruta):
                parametros = {p["name"] for p in self.schema["paths"][ruta]["post"].get("parameters", [])}
                self.assertIn("Idempotency-Key", parametros)


class PurgarClavesIdempotenciaTests(FinanzasBase):
    """#1823: las claves vencidas se borran con un comando; el documento que crearon no se toca."""

    def _clave(self, dias, endpoint="finanzas.cobros"):
        from finanzas.models import ClaveIdempotencia

        fila = ClaveIdempotencia.objects.create(
            empresa=self.a["empresa"], usuario=self.a["usuario"], endpoint=endpoint,
            clave=uuid.uuid4(), huella="h", objeto_id=1, status_code=201,
        )
        ClaveIdempotencia.objects.filter(pk=fila.pk).update(created_at=timezone.now() - timedelta(days=dias))
        return fila

    def _purgar(self, **opciones):
        import io

        from django.core.management import call_command

        salida = io.StringIO()
        call_command("purgar_claves_idempotencia", stdout=salida, **opciones)
        return salida.getvalue()

    def test_dry_run_solo_cuenta(self):
        from finanzas.models import ClaveIdempotencia

        self._clave(45)
        self._clave(31, "finanzas.facturas")
        self._clave(2)

        salida = self._purgar(dry_run=True)

        self.assertIn("Se borrarían 2 claves", salida)
        self.assertIn("finanzas.facturas: 1", salida)
        self.assertEqual(ClaveIdempotencia.objects.count(), 3)

    def test_borra_solo_las_vencidas(self):
        from finanzas.models import ClaveIdempotencia

        vieja, reciente = self._clave(45), self._clave(2)

        salida = self._purgar()

        self.assertIn("Se borraron 1 claves", salida)
        self.assertEqual(list(ClaveIdempotencia.objects.values_list("pk", flat=True)), [reciente.pk])
        self.assertFalse(ClaveIdempotencia.objects.filter(pk=vieja.pk).exists())

        self._purgar(dias=1)
        self.assertFalse(ClaveIdempotencia.objects.exists())

    def test_retencion_minima_de_un_dia(self):
        from django.core.management.base import CommandError

        with self.assertRaises(CommandError):
            self._purgar(dias=0)


class RepSinConfirmarAuditoriaTests(AuditoriaFacturamaBase):
    """Auditoría 14 dic 2026: un REP con timbrado sin confirmar no se vuelve a timbrar a ciegas, y
    el mensaje dice qué hacer en vez de «en proceso»."""

    def test_timbrar_rep_pendiente_no_llama_a_facturama(self):
        factura, cxc = self._factura()
        cobro = self._cobrar(cxc, "50.00")
        Cobro.objects.filter(pk=cobro.pk).update(rep_pendiente=True)
        llamadas = self.facturama.create_cfdi_emision.call_count

        resp = self._api().post(f"{COBROS_URL}{cobro.pk}/timbrar-rep/", {}, format="json")

        self.assertEqual(resp.status_code, 400, resp.data)
        mensaje = str(resp.data["rep"])
        self.assertIn("revisa en Facturama si el REP existe", mensaje)
        self.assertIn("No lo vuelvas a timbrar", mensaje)
        self.assertEqual(self.facturama.create_cfdi_emision.call_count, llamadas)
        cobro.refresh_from_db()
        self.assertEqual((cobro.rep_pendiente, cobro.rep_uuid), (True, None))


# -- Auditoría 14 dic 2026: cuadre al centavo, diagnóstico de solo lectura y regularización ---


class CuadreAlCentavoAuditoriaTests(MotorPolizasBase):
    """POL-000008 quedó contabilizada con 99.99 contra 100.00: ``contabilizar/`` toleraba un
    centavo. Las manuales cuadran al centavo y el motor ya no genera una descuadrada con los
    importes que ``registrar-pendiente-cobro/`` y las notas de crédito aceptan."""

    def setUp(self):
        super().setUp()
        self.devoluciones = self._cuenta("4150", CuentaContable.CuentaTipo.INGRESO)
        self._config(ConceptoContable.DEVOLUCIONES_VENTAS, self.devoluciones)

    def _renglones(self, poliza):
        return {d.cuenta_contable_id: (d.cargo, d.abono) for d in poliza.poliza_detalles.all()}

    def _manual(self, cargo, abono):
        resp = self._client(self.a["usuario"]).post(POLIZAS_URL, {
            "sucursal": self.sucursal.pk,
            "poliza_detalles": [
                {"cuenta_contable": self.clientes.pk, "cargo": cargo, "abono": "0.00"},
                {"cuenta_contable": self.ventas.pk, "cargo": "0.00", "abono": abono},
            ],
        }, format="json")
        self.assertEqual(resp.status_code, 201, resp.data)
        return resp.data["id"]

    def test_una_poliza_manual_con_un_centavo_de_diferencia_no_se_contabiliza(self):
        poliza_id = self._manual("100.00", "99.99")
        client = self._client(self.a["usuario"])

        self.assertFalse(client.get(f"{POLIZAS_URL}{poliza_id}/").data["cuadre_correcto"])
        resp = client.post(f"{POLIZAS_URL}{poliza_id}/validar-cuadre/", {}, format="json")
        self.assertEqual(resp.status_code, 400, resp.data)
        resp = client.post(f"{POLIZAS_URL}{poliza_id}/contabilizar/", {}, format="json")
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("poliza_detalles", resp.data)
        self.assertEqual(Poliza.objects.get(pk=poliza_id).estatus, Poliza.PolizaStatus.BORRADOR)

        cuadrada = self._manual("100.00", "100.00")
        self.assertEqual(client.post(f"{POLIZAS_URL}{cuadrada}/contabilizar/", {}, format="json").status_code, 200)

    def test_pendiente_de_cobro_con_un_centavo_de_diferencia_genera_poliza_cuadrada(self):
        resp = self._client(self.a["usuario"]).post(PENDIENTE_COBRO_URL, {
            "cliente": self.a["cliente"].pk, "moneda": self.moneda.pk,
            "subtotal": "86.20", "descuento": "0.00", "impuestos": "13.79", "total": "100.00",
        }, format="json")

        self.assertEqual(resp.status_code, 201, resp.data)
        poliza = Poliza.objects.get(pk=resp.data["poliza"]["id"])
        self.assertEqual(self._renglones(poliza), {
            self.clientes.pk: (Decimal("100.00"), Decimal("0.00")),
            self.ventas.pk: (Decimal("0.00"), Decimal("86.21")),
            self.iva.pk: (Decimal("0.00"), Decimal("13.79")),
        })

    def test_nota_con_un_centavo_de_diferencia_genera_poliza_cuadrada(self):
        Factura.objects.filter(pk=self.factura.pk).update(total=Decimal("116.00"))
        CuentaPorCobrar.objects.create(
            empresa=self.empresa, cliente=self.a["cliente"], factura=self.factura,
            total=Decimal("116.00"), saldo=Decimal("116.00"),
        )
        resp = self._client(self.a["usuario"]).post(NOTAS_CREDITO_URL, {
            "factura": self.factura.pk, "cliente": self.a["cliente"].pk, "estatus": "Emitida",
            "subtotal": "50.00", "impuestos": "8.00", "total": "58.01",
        }, format="json")

        self.assertEqual(resp.status_code, 201, resp.data)
        poliza = Poliza.objects.get(origen_tipo="NotaCredito", origen_id=resp.data["id"])
        self.assertEqual(self._renglones(poliza), {
            self.devoluciones.pk: (Decimal("50.01"), Decimal("0.00")),
            self.iva.pk: (Decimal("8.00"), Decimal("0.00")),
            self.clientes.pk: (Decimal("0.00"), Decimal("58.01")),
        })

    def test_la_balanza_ya_no_esconde_un_centavo(self):
        poliza = Poliza.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, folio="POL-000008", folio_consecutivo=8,
            estatus=Poliza.PolizaStatus.CONTABILIZADA,
        )
        PolizaDetalle.objects.create(poliza=poliza, cuenta_contable=self.clientes, cargo=Decimal("100.00"))
        PolizaDetalle.objects.create(poliza=poliza, cuenta_contable=self.ventas, abono=Decimal("99.99"))

        resp = self._client(self.a["usuario"]).get(
            f"{REPORTES_URL}balanza/", {"fecha_inicio": "2020-01-01", "fecha_fin": str(timezone.localdate())}
        )

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual((resp.data["total_cargos"], resp.data["total_abonos"]), ("100.00", "99.99"))
        self.assertFalse(resp.data["cuadre_correcto"])


class DiagnosticoFinanzasTests(MotorPolizasBase):
    """``diagnosticar_finanzas`` encuentra lo que vio la auditoría y no escribe nada."""

    def _diagnosticar(self, *args, **opciones):
        import io

        from django.core.management import call_command

        salida = io.StringIO()
        call_command("diagnosticar_finanzas", *args, stdout=salida, **opciones)
        return salida.getvalue()

    def _cobro(self, cxc, importe, **extra):
        cobro = Cobro.objects.create(
            empresa=self.empresa, cliente=self.a["cliente"], cuenta_bancaria=self._crear_cuenta_bancaria(self.empresa),
            metodo_pago="Transferencia", total_cobrado=Decimal(importe), **extra,
        )
        CobroDetalle.objects.create(cobro=cobro, cxc=cxc, importe_aplicado=Decimal(importe))
        return cobro

    def _factura_con_cxc(self, folio, total="116.00", saldo=None, **extra):
        factura = Factura.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.a["cliente"], moneda=self.moneda,
            folio=folio, subtotal=Decimal("100.00"), impuestos=Decimal("16.00"), total=Decimal(total),
            estatus=Factura.FacturaStatus.EMITIDA, **extra,
        )
        cxc = CuentaPorCobrar.objects.create(
            empresa=self.empresa, cliente=self.a["cliente"], factura=factura,
            total=Decimal(total), saldo=Decimal(saldo or total),
        )
        return factura, cxc

    def _escenario_de_la_auditoria(self):
        """Los datos de la auditoría, escritos directo en la base como los dejaron los bugs."""
        pol = Poliza.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, folio="POL-000008", folio_consecutivo=8,
            estatus=Poliza.PolizaStatus.CONTABILIZADA,
        )
        PolizaDetalle.objects.create(poliza=pol, cuenta_contable=self.clientes, cargo=Decimal("99.99"))
        PolizaDetalle.objects.create(poliza=pol, cuenta_contable=self.ventas, abono=Decimal("100.00"))
        PolizaDetalle.objects.create(poliza=None, cuenta_contable=self.clientes, cargo=Decimal("5.00"))
        _, cxc_ok = self._factura_con_cxc("F-OK")
        self._cobro(cxc_ok, "16.00", folio=None)  # aplicado sin folio; la CxC no se movió
        # F-00119: cancelada con un cobro aplicado y su REP vigente; la CxC cancelada conserva saldo.
        f119, cxc119 = self._factura_con_cxc("F-00119", total="1160.00", saldo="660.00")
        Factura.objects.filter(pk=f119.pk).update(estatus=Factura.FacturaStatus.CANCELADA, cfdi_cancelado=True)
        CuentaPorCobrar.objects.filter(pk=cxc119.pk).update(estatus=CuentaPorCobrar.EstatusCxC.CANCELADA)
        self._cobro(cxc119, "500.00", folio="COB-00034", rep_uuid="5bf42a12-a16c-4a1b-b682-4fa4e0fa3b25")
        # NC-QA-D1 dos veces: una timbrada y otra Emitida sin CFDI; la segunda tomó el UUID de la factura.
        f117, _ = self._factura_con_cxc("F-00117", cfdi_uuid="e3ca7bbb-b06f-4f29-92f0-5653b7d0d343")
        NotaCredito.objects.create(factura=f117, cliente=self.a["cliente"], folio="NC-QA-D1", total=Decimal("290.00"),
                                   estatus=NotaCredito.Estatus.EMITIDA, cfdi_uuid="73459580-ac0a-4b4d-882c-794c7ded4abc")
        NotaCredito.objects.create(factura=f117, cliente=self.a["cliente"], folio="nc-qa-d1", total=Decimal("290.00"),
                                   estatus=NotaCredito.Estatus.EMITIDA, cfdi_pendiente=True)
        NotaCredito.objects.create(factura=f117, cliente=self.a["cliente"], folio="NC-9", total=Decimal("1.00"),
                                   estatus=NotaCredito.Estatus.CANCELADA,
                                   cfdi_uuid="E3CA7BBB-B06F-4F29-92F0-5653B7D0D343".replace("E3CA", "AAAA"))
        Factura.objects.filter(pk=self.factura.pk).update(cfdi_pendiente=True, folio="F-PEND")
        return cxc_ok

    def test_encuentra_lo_que_vio_la_auditoria(self):
        self._escenario_de_la_auditoria()

        salida = self._diagnosticar(empresa=[self.empresa.pk], muestras=0)

        for esperado in (
            "[CRÍTICO] Contabilización ENCENDIDA sin todas las cuentas",
            "POL-000008",
            "cargos 99.99, abonos 100.00 (diferencia -0.01)",
            "[CRÍTICO] Balanza de todo lo contabilizado: NO cuadra",
            "Renglones de póliza sin póliza (no cuentan en los reportes; cargos 5.00, abonos 0.00): 1",
            "[REVISAR] Cobros aplicados sin folio",
            "Cobro COB-00034 aplica 500.00 a la factura cancelada F-00119",
            "REP 5bf42a12-a16c-4a1b-b682-4fa4e0fa3b25 del cobro COB-00034 relaciona la factura cancelada F-00119",
            "CxC #",  # F-00117: total 116, dos notas de 290 emitidas -> aplicado de más
            "(aplicado de más)",
            "CxC canceladas que conservan saldo (suma 660.00",
            "Nota NC-9 cancelada en el ERP con CFDI",
            "Folio NC-QA-D1: 2 notas",
            "Factura F-PEND",
            "Nota nc-qa-d1",
            "Resumen:",
            "No se modificó nada.",
        ):
            self.assertIn(esperado, salida)

    def test_uuid_en_dos_documentos(self):
        factura, _ = self._factura_con_cxc("F-1", cfdi_uuid="0a1b2c3d-0000-4000-8000-00000000e001")
        NotaCredito.objects.create(factura=factura, cliente=self.a["cliente"], folio="NC-1",
                                   estatus=NotaCredito.Estatus.EMITIDA, cfdi_uuid="0A1B2C3D-0000-4000-8000-00000000E001")

        salida = self._diagnosticar(empresa=[self.empresa.pk])

        self.assertIn("Un mismo UUID guardado en varios documentos: 1", salida)
        self.assertIn("Factura F-1, Nota NC-1", salida)

    def test_no_escribe_nada_y_corre_en_solo_lectura(self):
        cxc = self._escenario_de_la_auditoria()
        CuentaPorCobrar.objects.filter(pk=cxc.pk).update(saldo=Decimal("1.00"))
        antes = (Poliza.objects.count(), PolizaDetalle.objects.count(), Cobro.objects.count(),
                 list(CuentaPorCobrar.objects.order_by("pk").values_list("saldo", "estatus")))

        datos = json.loads(self._diagnosticar(empresa=[self.empresa.pk], como_json=True))

        hallazgos = {h["clave"]: h for h in datos["empresas"][0]["hallazgos"]}
        self.assertEqual(hallazgos["polizas_descuadradas"]["cantidad"], 1)
        self.assertEqual(hallazgos["cxc_saldo_distinto"]["cantidad"], 2)
        self.assertEqual(antes, (Poliza.objects.count(), PolizaDetalle.objects.count(), Cobro.objects.count(),
                                 list(CuentaPorCobrar.objects.order_by("pk").values_list("saldo", "estatus"))))

        # Una revisión que intentara escribir choca con la transacción de solo lectura.
        from django.db import InternalError

        from finanzas.management.commands import diagnosticar_finanzas

        def escribe(diagnostico):
            CuentaPorCobrar.objects.filter(pk=cxc.pk).update(saldo=Decimal("2.00"))

        with patch.object(diagnosticar_finanzas.Diagnostico, "contabilizacion", escribe):
            with self.assertRaisesMessage(InternalError, "read-only transaction"):
                self._diagnosticar(empresa=[self.empresa.pk])
        # Después del diagnóstico la conexión vuelve a escribir.
        CuentaPorCobrar.objects.filter(pk=cxc.pk).update(saldo=Decimal("3.00"))

    def test_empresa_sin_hallazgos(self):
        salida = self._diagnosticar(empresa=[self.b["empresa"].pk])

        self.assertNotIn("[CRÍTICO]", salida)
        self.assertIn("Contabilización apagada: no se genera ninguna póliza", salida)
        self.assertIn("Resumen: 0 hallazgos críticos, 1 por revisar", salida)

    def test_empresa_inexistente(self):
        from django.core.management.base import CommandError

        with self.assertRaises(CommandError):
            self._diagnosticar(empresa=[999999])


class RegularizarSaldosCxcTests(FinanzasBase):
    """``regularizar_saldos_cxc``: por omisión solo lista; aplicar exige cada CxC y el motivo."""

    def setUp(self):
        self.empresa = self.a["empresa"]
        self.factura = Factura.objects.create(
            empresa=self.empresa, sucursal=self.a["sucursal"], cliente=self.a["cliente"], moneda=self.moneda,
            total=Decimal("116.00"), estatus=Factura.FacturaStatus.EMITIDA,
        )
        self.cxc = CuentaPorCobrar.objects.create(
            empresa=self.empresa, cliente=self.a["cliente"], factura=self.factura,
            total=Decimal("116.00"), saldo=Decimal("116.00"),
        )
        cobro = Cobro.objects.create(
            empresa=self.empresa, cliente=self.a["cliente"], cuenta_bancaria=self._crear_cuenta_bancaria(self.empresa),
            metodo_pago="Transferencia", total_cobrado=Decimal("16.00"), folio="COB-1",
        )
        CobroDetalle.objects.create(cobro=cobro, cxc=self.cxc, importe_aplicado=Decimal("16.00"))
        NotaCredito.objects.create(factura=self.factura, cliente=self.a["cliente"], total=Decimal("10.00"),
                                   estatus=NotaCredito.Estatus.EMITIDA)

    def _regularizar(self, **opciones):
        import io

        from django.core.management import call_command

        salida = io.StringIO()
        call_command("regularizar_saldos_cxc", empresa=self.empresa.pk, stdout=salida, **opciones)
        return salida.getvalue()

    def test_dry_run_lista_y_no_escribe(self):
        salida = self._regularizar()

        self.assertIn(f"CxC #{self.cxc.pk}", salida)
        self.assertIn("saldo 116.00 Pendiente -> 90.00 Parcial", salida)
        self.assertIn("[dry-run] 1 CxC por regularizar", salida)
        self.cxc.refresh_from_db()
        self.assertEqual((self.cxc.saldo, self.cxc.estatus), (Decimal("116.00"), "Pendiente"))

    def test_aplicar_exige_cxc_y_motivo(self):
        from django.core.management.base import CommandError

        with self.assertRaisesMessage(CommandError, "--cxc"):
            self._regularizar(aplicar=True, motivo="ok")
        with self.assertRaisesMessage(CommandError, "--motivo"):
            self._regularizar(aplicar=True, cxc=[self.cxc.pk])
        otra = CuentaPorCobrar.objects.create(
            empresa=self.b["empresa"], cliente=self.b["cliente"], total=Decimal("1.00"), saldo=Decimal("1.00"),
            factura=Factura.objects.create(empresa=self.b["empresa"], sucursal=self.b["sucursal"],
                                           cliente=self.b["cliente"], moneda=self.moneda),
        )
        with self.assertRaisesMessage(CommandError, "no son de la empresa"):
            self._regularizar(aplicar=True, cxc=[otra.pk], motivo="ok")

    def test_aplicar_corrige_una_vez_y_deja_rastro(self):
        from auditoria.models import AuditoriaEvento

        salida = self._regularizar(aplicar=True, cxc=[self.cxc.pk], motivo="Autorizado por contabilidad")

        self.assertIn("Se corrigieron 1 CxC.", salida)
        self.cxc.refresh_from_db()
        self.assertEqual((self.cxc.saldo, self.cxc.estatus), (Decimal("90.00"), "Parcial"))
        evento = AuditoriaEvento.objects.get(accion="REGULARIZAR_SALDO_CXC", id_registro=str(self.cxc.pk))
        self.assertEqual(evento.antes_json, {"saldo": "116.00", "estatus": "Pendiente"})
        self.assertEqual(evento.despues_json["saldo"], "90.00")
        self.assertEqual(evento.despues_json["motivo"], "Autorizado por contabilidad")

        otra_vez = self._regularizar(aplicar=True, cxc=[self.cxc.pk], motivo="Autorizado por contabilidad")
        self.assertIn("ya está bien; se omite", otra_vez)
        self.assertEqual(AuditoriaEvento.objects.filter(accion="REGULARIZAR_SALDO_CXC").count(), 1)
        self.assertIn("[dry-run] 0 CxC por regularizar", self._regularizar())

    def test_una_cxc_cancelada_no_se_toca(self):
        CuentaPorCobrar.objects.filter(pk=self.cxc.pk).update(estatus=CuentaPorCobrar.EstatusCxC.CANCELADA)

        salida = self._regularizar(aplicar=True, cxc=[self.cxc.pk], motivo="ok")

        self.assertIn("está cancelada; conserva su saldo", salida)
        self.cxc.refresh_from_db()
        self.assertEqual(self.cxc.saldo, Decimal("116.00"))


class NotaCreditoMigracion0062Tests(FinanzasBase):
    """Migración 0062: entre ``migrate`` y el deploy sigue sirviendo el código anterior, que da de
    alta notas sin las columnas nuevas. ``db_default`` les pone ``false`` en vez de fallar por
    NOT NULL (como ``Cliente.created_at``, EC-817)."""

    def test_migracion_deja_el_default_en_la_base(self):
        from importlib import import_module

        from django.db import models
        from django.db.migrations.operations import AddField

        migracion = import_module("finanzas.migrations.0062_nota_credito_cancelacion_cfdi").Migration
        booleanos = {op.name: op.field for op in migracion.operations
                     if isinstance(op, AddField) and isinstance(op.field, models.BooleanField)}
        self.assertEqual(set(booleanos), {"cfdi_cancelado", "cfdi_cancelacion_solicitada"})
        for nombre, campo in booleanos.items():
            self.assertTrue(campo.has_db_default(), nombre)

    def test_insert_que_omite_las_columnas_nuevas_recibe_false(self):
        factura = Factura.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], cliente=self.a["cliente"],
            moneda=self.moneda, total=Decimal("100.00"),
        )
        base = NotaCredito.objects.create(
            factura=factura, cliente=self.a["cliente"], subtotal=Decimal("10.00"), total=Decimal("10.00"),
        )
        nuevas = {"cfdi_cancelado", "cfdi_cancelacion_solicitada", "cfdi_cancelacion_motivo",
                  "cfdi_cancelacion_en_curso_desde"}
        pk = NotaCredito._meta.pk
        columnas = [f.column for f in NotaCredito._meta.concrete_fields if f is not pk and f.name not in nuevas]
        lista = ", ".join(connection.ops.quote_name(c) for c in columnas)
        tabla = connection.ops.quote_name(NotaCredito._meta.db_table)
        id_ = connection.ops.quote_name(pk.column)
        with connection.cursor() as cursor:
            cursor.execute(
                f"INSERT INTO {tabla} ({lista}) SELECT {lista} FROM {tabla} WHERE {id_} = %s RETURNING {id_}",
                [base.pk],
            )
            nuevo = cursor.fetchone()[0]

        self.assertEqual(
            NotaCredito.objects.filter(pk=nuevo).values_list("cfdi_cancelado", "cfdi_cancelacion_solicitada").get(),
            (False, False),
        )

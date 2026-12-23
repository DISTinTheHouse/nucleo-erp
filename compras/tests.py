"""Tests del scope multi-tenant de ``RecepcionViewSet``.

Decisión vigente (#834): el superusuario queda acotado a ``user.empresa``,
igual que el listado de OC; sin empresa no ve recepciones.

No correr con ``manage.py test``: crearía la BD de test en el Supabase de
producción, y el proyecto ya no usa SQLite. Los cambios se verifican contra
producción en solo lectura o dentro de una transacción con rollback (ver
``CLAUDE.md``, sección Pruebas); estos casos documentan el comportamiento esperado.
"""

import copy
from io import StringIO
import threading
import time
import uuid
from datetime import date, timedelta
from decimal import Decimal
from unittest import mock

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import OperationalError, connection, connections, transaction
from django.db.models import F
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from auditoria.models import AuditoriaEvento
from catalogo.models import CategoriaProducto, Color, Producto, ProductoVariante, TipoProducto
from compras.api.views import CalidadInspeccionViewSet, OrdenCompraViewSet, RecepcionViewSet
from compras.models import (
    CalidadInspeccion,
    CalidadInspeccionDetalle,
    OrdenCompra,
    OrdenCompraDetalle,
    OrdenCompraRutaCritica,
    Recepcion,
    RecepcionDetalle,
    RecepcionRFIDEncuadre,
    RecepcionRFIDLectura,
)
from finanzas.models import FacturaProveedor, FacturaProveedorDetalle
from hr.models import Empleado, Puesto
from inventarios.models import (
    Almacen, Existencia, MovimientoInventario, MovimientoInventarioDetalle, TipoAlmacen, Ubicacion,
)
from nucleo.models import Departamento, Empresa, Moneda, SatFormaPago, SatMetodoPago, SatRegimenFiscal, SerieFolio, Sucursal
from nucleo.permisos import CODIGOS_PEDIDO_NEUTRO, CODIGOS_RECEPCION_DETALLE, CODIGOS_RECEPCIONES
from terceros.models import Proveedor
from usuarios.models import Usuario


def _tipo_producto():
    """Tipo de producto obligatorio (#871); PT tiene pk=3 como en producción."""
    return TipoProducto.objects.get_or_create(codigo="PT", defaults={"pk": 3, "nombre": "Producto terminado"})[0]


def _conceder(usuario, *claves):
    """GRANT directo de ``claves`` al usuario en su empresa activa."""
    from seguridad.models import Permiso, UsuarioPermiso

    for clave in claves:
        permiso, _ = Permiso.objects.get_or_create(clave=clave, defaults={"nombre": clave})
        UsuarioPermiso.objects.create(
            usuario=usuario, permiso=permiso, tipo=UsuarioPermiso.TIPO_GRANT, empresa=usuario.empresa,
        )


def _rol_departamento(usuario, clave_departamento):
    """Rol activo de ``clave_departamento`` (p. ej. ``COMPRAS``) para ``usuario`` en su
    empresa activa: la regla de importes de compras (#1847) se resuelve por departamento."""
    from seguridad.models import Rol, UsuarioRol

    rol = Rol.objects.create(
        empresa=usuario.empresa, codigo=f"R-{clave_departamento}-{usuario.pk}", nombre=clave_departamento,
        estatus=Rol.Estatus.ACTIVO, clave_departamento=clave_departamento,
    )
    UsuarioRol.objects.create(usuario=usuario, rol=rol, empresa=usuario.empresa)
    return rol


RECEPCIONES_URL = "/api/v1/compras/recepciones/"


class RecepcionViewSetScopeTenantTests(TestCase):
    @classmethod
    def _tenant(cls, codigo, email):
        empresa = Empresa.objects.create(codigo=codigo, razon_social=f"{codigo} SA")
        sucursal = Sucursal.objects.create(
            empresa=empresa, codigo=codigo[:3].upper(), nombre=codigo
        )
        almacen = Almacen.objects.create(
            empresa=empresa, sucursal=sucursal, codigo="ALM", nombre=f"Almacen {codigo}"
        )
        usuario = Usuario.objects.create(
            username=email, email=email, empresa=empresa, sucursal_default=sucursal
        )
        _conceder(usuario, "R-WMS-RECEPCIONES")  # #1510
        recepcion = Recepcion.objects.create(
            empresa=empresa,
            sucursal=sucursal,
            almacen=almacen,
            usuario=usuario,
            folio=f"RC-{codigo}",
            fecha_recepcion=timezone.now(),
        )
        return {"empresa": empresa, "usuario": usuario, "recepcion": recepcion}

    @classmethod
    def setUpTestData(cls):
        cls.a = cls._tenant("acme-rc", "a@acme-rc.test")
        cls.b = cls._tenant("globex-rc", "b@globex-rc.test")

        cls.sin_empresa = Usuario.objects.create(
            username="huerfano-rc", email="huerfano@nowhere-rc.test"
        )
        cls.superuser = Usuario.objects.create(
            username="root-rc", email="root@nowhere-rc.test", is_superuser=True
        )
        cls.superuser_con_empresa = Usuario.objects.create(
            username="root-rc-a",
            email="root-a@acme-rc.test",
            empresa=cls.a["empresa"],
            is_superuser=True,
        )

    def _ids(self, user, url=RECEPCIONES_URL):
        client = APIClient()
        client.force_authenticate(user=user)
        resp = client.get(url)
        self.assertEqual(resp.status_code, 200)
        return [row["id"] for row in resp.json()]

    # --- superusuario acotado a su empresa (#834) ------------------------------

    def test_superuser_con_empresa_asignada_solo_ve_las_de_su_empresa(self):
        self.assertEqual(self._ids(self.superuser_con_empresa), [self.a["recepcion"].pk])

    def test_superuser_con_empresa_no_hace_retrieve_de_otra_empresa(self):
        client = APIClient()
        client.force_authenticate(user=self.superuser_con_empresa)
        resp = client.get(f"{RECEPCIONES_URL}{self.b['recepcion'].pk}/")
        self.assertEqual(resp.status_code, 404)

    def test_superuser_sin_empresa_no_ve_recepciones(self):
        self.assertEqual(self._ids(self.superuser), [])

    # --- no regresión en las ramas que ya eran correctas ----------------------

    def test_usuario_normal_sigue_acotado_a_su_empresa(self):
        self.assertEqual(self._ids(self.a["usuario"]), [self.a["recepcion"].pk])

    def test_usuario_normal_no_hace_retrieve_de_otra_empresa(self):
        client = APIClient()
        client.force_authenticate(user=self.a["usuario"])
        resp = client.get(f"{RECEPCIONES_URL}{self.b['recepcion'].pk}/")
        self.assertEqual(resp.status_code, 404)

    def test_usuario_sin_empresa_no_ve_ninguna_recepcion(self):
        # #1510: los códigos son de la empresa activa; sin empresa no hay ninguno.
        client = APIClient()
        client.force_authenticate(user=self.sin_empresa)
        self.assertEqual(client.get(RECEPCIONES_URL).status_code, 403)

    def test_filtro_tipo_origen_sigue_vivo(self):
        url = f"{RECEPCIONES_URL}?tipo_origen=OP"
        self.assertEqual(self._ids(self.a["usuario"], url), [])


class RecepcionLecturaPorCodigoTests(TestCase):
    """#1510: leer recepciones exige el código de una pantalla que las lee.

    Antes bastaba la sesión. La lista, ``filtros/``, ``resumen/`` y ``kpis/`` se leen
    desde Recepciones de WMS o de Compras; el detalle, además, desde la OC, la OP y sus
    salidas a maquila, bordado, reflejante, el detalle del pedido y la bitácora. El código
    de módulo (``R-WMS``, ``R-COMPRAS``) no abre la sección, como en el frontend.
    """

    LECTURAS_LISTA = ("", "filtros/", "resumen/", "kpis/")

    @classmethod
    def setUpTestData(cls):
        cls.t = RecepcionViewSetScopeTenantTests._tenant("acme-1510", "a@acme-1510.test")

    def _usuario(self, *claves, **extra):
        n = Usuario.objects.count()
        usuario = Usuario.objects.create(
            username=f"u{n}@1510.test", email=f"u{n}@1510.test", empresa=self.t["empresa"], **extra,
        )
        _conceder(usuario, *claves)
        return usuario

    def _status(self, usuario, ruta):
        client = APIClient()
        client.force_authenticate(user=usuario)
        return client.get(f"{RECEPCIONES_URL}{ruta}").status_code

    def _detalle(self):
        return f"{self.t['recepcion'].pk}/"

    def test_sin_codigo_de_la_seccion_es_403_en_toda_lectura(self):
        usuario = self._usuario("R-WMS", "R-COMPRAS", "R-CRM-COTIZACIONES")
        for ruta in (*self.LECTURAS_LISTA, self._detalle()):
            with self.subTest(ruta=ruta):
                self.assertEqual(self._status(usuario, ruta), 403)

    def test_codigos_de_la_lista_leen_lista_y_detalle(self):
        for codigo in CODIGOS_RECEPCIONES:
            usuario = self._usuario(codigo)
            for ruta in (*self.LECTURAS_LISTA, self._detalle()):
                with self.subTest(codigo=codigo, ruta=ruta):
                    self.assertEqual(self._status(usuario, ruta), 200)

    def test_codigos_del_detalle_no_abren_la_lista(self):
        for codigo in sorted(set(CODIGOS_RECEPCION_DETALLE) - set(CODIGOS_RECEPCIONES)):
            usuario = self._usuario(codigo)
            with self.subTest(codigo=codigo):
                self.assertEqual(self._status(usuario, self._detalle()), 200)
                for ruta in self.LECTURAS_LISTA:
                    self.assertEqual(self._status(usuario, ruta), 403, ruta)

    def test_admin_de_empresa_y_superusuario_no_necesitan_codigos(self):
        for usuario in (self._usuario(is_admin_empresa=True), self._usuario(is_superuser=True)):
            for ruta in (*self.LECTURAS_LISTA, self._detalle()):
                with self.subTest(usuario=usuario.username, ruta=ruta):
                    self.assertEqual(self._status(usuario, ruta), 200)

    def test_deny_gana_al_codigo_de_un_rol(self):
        from seguridad.models import Permiso, UsuarioPermiso

        usuario = self._usuario("R-WMS-RECEPCIONES")
        UsuarioPermiso.objects.filter(usuario=usuario).update(tipo=UsuarioPermiso.TIPO_DENY)
        self.assertTrue(Permiso.objects.filter(clave="R-WMS-RECEPCIONES").exists())
        self.assertEqual(self._status(usuario, ""), 403)

    def test_onboarding_sigue_con_su_codigo(self):
        # Compras lee la lista, pero el alta sigue pidiendo el de WMS (#1295).
        self.assertEqual(self._status(self._usuario("R-COMPRAS-RECEP"), "onboarding/"), 403)

    def test_codigos_del_detalle_son_los_de_las_pantallas_que_lo_abren(self):
        # ``routePermissions.ts``: ``/wms/receipts``, ``/wms/quality-inspections`` y
        # ``/wms/rfid-reconciliations`` (R-WMS-RECEPCIONES), ``/procurement/purchase-order-receipts``
        # (R-COMPRAS-RECEP), ``/procurement/purchase-orders`` (R-COMPRAS-OC),
        # ``/manufacturing/production-orders`` y ``/maquila-outputs`` (R-PRODUCCION-OP),
        # ``/embroidery`` (-OB), ``/reflective-orders`` (-OR), ``/orders`` y ``/system``.
        self.assertEqual(len(CODIGOS_RECEPCION_DETALLE), len(set(CODIGOS_RECEPCION_DETALLE)))
        self.assertEqual(
            set(CODIGOS_RECEPCION_DETALLE),
            {*CODIGOS_RECEPCIONES, *CODIGOS_PEDIDO_NEUTRO, "R-CORE", "R-CORE-REPORTES"},
        )
        for codigo in ("R-COMPRAS-OC", "R-PRODUCCION-OP", "R-PRODUCCION-OB", "R-PRODUCCION-OR"):
            self.assertIn(codigo, CODIGOS_RECEPCION_DETALLE)


class RecepcionMovimientoFormalVarianteTests(TestCase):
    """El movimiento formal de Calidad conserva la variante de cada renglón.

    Antes se probaba sobre ``RecepcionViewSet._actualizar_existencias``/
    ``_crear_movimiento_formal_recepcion``. Esos métodos ya no existen: el
    abono a Existencia y el ``MovimientoInventario`` se movieron a
    ``CalidadInspeccionViewSet._abonar_renglon``/``_crear_movimiento_formal``
    (ver DOCS/arquitectura/flujo-recepcion-calidad-compras.md). Se prueba
    directo sobre esos métodos, igual que antes.
    """

    @classmethod
    def setUpTestData(cls):
        empresa = Empresa.objects.create(codigo="acme-rv", razon_social="acme-rv SA")
        sucursal = Sucursal.objects.create(empresa=empresa, codigo="ARV", nombre="acme-rv")
        cls.almacen = Almacen.objects.create(empresa=empresa, sucursal=sucursal, codigo="ALM", nombre="Almacen")
        cls.ubicacion = Ubicacion.objects.create(almacen=cls.almacen, pasillo="1")
        usuario = Usuario.objects.create(username="u@acme-rv.test", email="u@acme-rv.test", empresa=empresa)
        color = Color.objects.create(nombre="Negro", codigo="NEG", codigo_hex="#000000")
        cls.producto_pt = Producto.objects.create(tipo=_tipo_producto(), empresa=empresa, nombre="Playera")
        cls.variante = ProductoVariante.objects.create(
            producto=cls.producto_pt, empresa=empresa, color=color, sku="PLA-NEG", precio_base="1",
        )
        cls.producto_mp = Producto.objects.create(tipo=_tipo_producto(), empresa=empresa, nombre="Hilo")
        cls.recepcion = Recepcion.objects.create(
            empresa=empresa, sucursal=sucursal, almacen=cls.almacen, usuario=usuario,
            folio="RC-RV-1", fecha_recepcion=timezone.now(),
        )

    def test_detalle_guarda_la_variante_y_conserva_lo_demas(self):
        # Renglón de OP: siempre trae variante. Renglón de OC: nunca (mismo
        # caso que antes, ahora como ``RecepcionDetalle`` ya existente en vez
        # de un ``detalle_payload`` crudo).
        detalle_pt = RecepcionDetalle.objects.create(
            recepcion=self.recepcion, producto=self.producto_pt, producto_variante=self.variante,
            ubicacion=self.ubicacion, cantidad_recibida=Decimal("5"),
        )
        detalle_mp = RecepcionDetalle.objects.create(
            recepcion=self.recepcion, producto=self.producto_mp, producto_variante=None,
            cantidad_recibida=Decimal("3"),
        )

        view = CalidadInspeccionViewSet()
        movimientos = [
            view._abonar_renglon(self.recepcion, detalle_pt, Decimal("5")),
            view._abonar_renglon(self.recepcion, detalle_mp, Decimal("3")),
        ]
        movimiento = view._crear_movimiento_formal(self.recepcion, movimientos)

        detalles = {
            d.producto_id: d
            for d in MovimientoInventarioDetalle.objects.filter(movimiento_inventario=movimiento)
        }
        self.assertEqual(len(detalles), 2)
        con_variante = detalles[self.producto_pt.pk]
        self.assertEqual(con_variante.producto_variante_id, self.variante.pk)
        self.assertEqual(con_variante.cantidad, Decimal("5"))
        self.assertEqual((con_variante.ubicacion_origen_id, con_variante.ubicacion_destino_id), (None, self.ubicacion.pk))
        sin_variante = detalles[self.producto_mp.pk]
        self.assertIsNone(sin_variante.producto_variante_id)
        self.assertEqual(sin_variante.cantidad, Decimal("3"))
        self.assertEqual((sin_variante.ubicacion_origen_id, sin_variante.ubicacion_destino_id), (None, None))

        # El stock se mueve igual que antes: una existencia por renglón.
        self.assertEqual(
            Existencia.objects.get(producto_variante=self.variante, ubicacion=self.ubicacion, almacen=self.almacen).cantidad,
            Decimal("5"),
        )
        self.assertEqual(
            Existencia.objects.get(producto=self.producto_mp, producto_variante=None, almacen=self.almacen).cantidad,
            Decimal("3"),
        )


RECEPCION_ONBOARDING_URL = "/api/v1/compras/recepciones/onboarding/"


class RecepcionOnboardingAlmacenScopeTests(TestCase):
    """``POST /recepciones/onboarding/``: a qué almacén se puede recibir.

    Convención de compras (acotada por empresa, no por sucursales del usuario):
    la orden (OC/OP) debe ser de la empresa del usuario, y el almacén debe ser de
    la MISMA empresa y sucursal que la orden. Toda la validación corre antes de
    la primera escritura; un rechazo no deja recepción, movimiento ni stock.
    """

    @classmethod
    def setUpTestData(cls):
        moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        regimen = SatRegimenFiscal.objects.create(codigo="601", descripcion="General de Ley")
        forma = SatFormaPago.objects.create(codigo="03", descripcion="Transferencia")
        metodo = SatMetodoPago.objects.create(codigo="PUE", descripcion="Pago en una sola exhibición")

        cls.empresa = Empresa.objects.create(codigo="acme-ra", razon_social="acme-ra SA")
        cls.otra_empresa = Empresa.objects.create(codigo="globex-ra", razon_social="globex-ra SA")
        cls.suc_1 = Sucursal.objects.create(empresa=cls.empresa, codigo="AR1", nombre="acme-ra 1")
        cls.suc_2 = Sucursal.objects.create(empresa=cls.empresa, codigo="AR2", nombre="acme-ra 2")
        suc_otra = Sucursal.objects.create(empresa=cls.otra_empresa, codigo="GR1", nombre="globex-ra 1")
        SerieFolio.objects.create(empresa=cls.empresa, sucursal=cls.suc_1, tipo_documento="RECEPCION", serie="RC")

        cls.almacen = Almacen.objects.create(empresa=cls.empresa, sucursal=cls.suc_1, codigo="A1", nombre="A1")
        cls.almacen_otra_sucursal = Almacen.objects.create(
            empresa=cls.empresa, sucursal=cls.suc_2, codigo="A2", nombre="A2",
        )
        cls.almacen_otra_empresa = Almacen.objects.create(
            empresa=cls.otra_empresa, sucursal=suc_otra, codigo="G1", nombre="G1",
        )
        cls.almacen_sin_empresa = Almacen.objects.create(sucursal=cls.suc_1, codigo="SE", nombre="Sin empresa")
        cls.almacen_sin_sucursal = Almacen.objects.create(empresa=cls.empresa, codigo="SS", nombre="Sin sucursal")
        # EC-1123: el PRODUCTO TERMINADO es el ``ALM-00``; APARTADOS también es tipo PT.
        cls.almacen_pt = Almacen.objects.create(
            empresa=cls.empresa, sucursal=cls.suc_1, codigo="ALM-00", nombre="PRODUCTO TERMINADO",
            tipo_almacen=TipoAlmacen.PRODUCTO_TERMINADO,
        )
        cls.almacen_apartados = Almacen.objects.create(
            empresa=cls.empresa, sucursal=cls.suc_1, codigo="ALM-150", nombre="APARTADOS",
            tipo_almacen=TipoAlmacen.PRODUCTO_TERMINADO,
        )

        # Admin: el onboarding exige R-/C-WMS-RECEPCIONES (#1295); el admin pasa.
        cls.usuario = Usuario.objects.create(
            username="u@acme-ra.test", email="u@acme-ra.test", empresa=cls.empresa, is_admin_empresa=True,
        )
        cls.usuario.sucursales.add(cls.suc_1)
        proveedor = Proveedor.objects.create(
            empresa=cls.empresa, nombre="Proveedor", moneda=moneda, sat_regimen_fiscal=regimen,
            sat_forma_pago=forma, sat_metodo_pago=metodo, codigo="PROV-RA", razon_social="Proveedor SA",
            telefono="8100000000", contacto_principal="Contacto", rfc="XAXX010101000", email="p@acme-ra.test",
        )
        cls.oc = OrdenCompra.objects.create(
            empresa=cls.empresa, sucursal=cls.suc_1, proveedor=proveedor, moneda=moneda, usuario=cls.usuario,
            fecha_oc=timezone.now().date(), estatus=OrdenCompra.EstatusOrdenCompra.AUTORIZADA,
        )
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Tela")
        cls.oc_detalle = OrdenCompraDetalle.objects.create(
            orden_compra=cls.oc, producto=cls.producto, sucursal=cls.suc_1, cantidad=100,
        )

    def _recibir(self, user, almacen, cantidad="1", serie_codigo="RC"):
        client = APIClient()
        client.force_authenticate(user=user)
        return client.post(
            RECEPCION_ONBOARDING_URL,
            {
                "recepcion": {"orden_compra": self.oc.pk, "almacen": almacen.pk, "serie_codigo": serie_codigo},
                "detalle": [{"orden_compra_detalle": self.oc_detalle.pk, "cantidad_recibida": cantidad}],
            },
            format="json",
        )

    def _huella(self):
        return (
            Recepcion.objects.count(),
            MovimientoInventario.objects.count(),
            sorted(Existencia.objects.values_list("almacen_id", "cantidad")),
            SerieFolio.objects.get(empresa=self.empresa).folio_actual,
        )

    def _assert_rechazo_sin_escrituras(self, user, almacen, campo, mensaje):
        antes = self._huella()
        resp = self._recibir(user, almacen)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {campo: [mensaje]})  # forma de DRF en toda llave (#1296)
        self.assertEqual(self._huella(), antes)

    # --- almacén fuera de la empresa/sucursal de la orden ------------------------

    def test_almacen_de_otra_empresa_es_rechazado(self):
        self._assert_rechazo_sin_escrituras(
            self.usuario, self.almacen_otra_empresa, "almacen", "El almacén no pertenece a la empresa de la orden.",
        )

    def test_almacen_de_otra_sucursal_de_la_empresa_es_rechazado(self):
        self._assert_rechazo_sin_escrituras(
            self.usuario, self.almacen_otra_sucursal, "almacen", "El almacén no pertenece a la sucursal de la orden.",
        )

    def test_almacen_sin_empresa_es_rechazado(self):
        # Antes la guarda era ``... and almacen.empresa_id and ...``: sin empresa se saltaba.
        self._assert_rechazo_sin_escrituras(
            self.usuario, self.almacen_sin_empresa, "almacen", "El almacén no pertenece a la empresa de la orden.",
        )

    def test_almacen_sin_sucursal_es_rechazado(self):
        # Misma guarda gemela: ``... and almacen.sucursal_id and ...`` se saltaba.
        self._assert_rechazo_sin_escrituras(
            self.usuario, self.almacen_sin_sucursal, "almacen", "El almacén no pertenece a la sucursal de la orden.",
        )

    # --- compras de producto terminado solo en ALM-00 (EC-1123) -----------------

    MENSAJE_COMPRA_PT = "Las compras de producto terminado solo se reciben en el almacén PRODUCTO TERMINADO."

    def _como_compra_pt(self):
        OrdenCompra.objects.filter(pk=self.oc.pk).update(tipo_compra=OrdenCompra.TipoCompra.PRODUCTO_TERMINADO)

    def test_compra_pt_se_recibe_en_alm00(self):
        self._como_compra_pt()
        resp = self._recibir(self.usuario, self.almacen_pt)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(Recepcion.objects.get(pk=resp.json()["recepcion"]["id"]).almacen_id, self.almacen_pt.pk)

    def test_compra_pt_en_otro_almacen_tipo_pt_es_400_sin_folio(self):
        # ``tipo_almacen`` no basta: APARTADOS también es PT.
        self._como_compra_pt()
        self._assert_rechazo_sin_escrituras(self.usuario, self.almacen_apartados, "almacen", self.MENSAJE_COMPRA_PT)

    def test_compra_pt_en_almacen_mp_es_400_sin_folio(self):
        self._como_compra_pt()
        self._assert_rechazo_sin_escrituras(self.usuario, self.almacen, "almacen", self.MENSAJE_COMPRA_PT)

    def test_compra_pt_sigue_validando_empresa_antes(self):
        # El ALM-00 de otra empresa sigue siendo «no pertenece a la empresa».
        self._como_compra_pt()
        self._assert_rechazo_sin_escrituras(
            self.usuario, self.almacen_otra_empresa, "almacen", "El almacén no pertenece a la empresa de la orden.",
        )

    def test_compra_mp_se_recibe_en_cualquier_almacen_de_la_sucursal(self):
        for almacen in (self.almacen, self.almacen_apartados, self.almacen_pt):
            with self.subTest(almacen=almacen.codigo):
                resp = self._recibir(self.usuario, almacen)
                self.assertEqual(resp.status_code, 200, resp.content)

    def test_op_no_cambia_se_recibe_fuera_de_alm00(self):
        from catalogo.models import Talla
        from nucleo.models import UnidadMedida
        from produccion.models import ListaMaterialBom, OrdenProduccion, OrdenProduccionDetalle
        tipo = _tipo_producto()
        color = Color.objects.create(nombre="Negro 1123", codigo="N23", codigo_hex="#000000")
        variante = ProductoVariante.objects.create(
            producto=Producto.objects.create(tipo=tipo, empresa=self.empresa, nombre="Playera 1123"),
            empresa=self.empresa, color=color, talla=Talla.objects.create(nombre="M-1123"),
            sku="PLA-1123-M", precio_base="1",
        )
        op = OrdenProduccion.objects.create(empresa=self.empresa, sucursal=self.suc_1, folio_op="OP-1123")
        renglon = OrdenProduccionDetalle.objects.create(
            op=op, cantidad=5, producto_variante=variante,
            unidad=UnidadMedida.objects.create(clave="PZA-1123", nombre="Pieza"),
            bom=ListaMaterialBom.objects.create(empresa=self.empresa, producto_variante=variante, activo=True),
        )
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        resp = client.post(
            RECEPCION_ONBOARDING_URL,
            {
                "recepcion": {"orden_produccion": op.pk, "almacen": self.almacen.pk, "serie_codigo": "RC"},
                "detalle": [{"orden_produccion_detalle": renglon.pk, "cantidad_recibida": "1"}],
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)

    def test_onboarding_get_expone_tipo_y_producto_terminado_sin_consultas_extra(self):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        with CaptureQueriesContext(connection) as ctx:
            resp = client.get(RECEPCION_ONBOARDING_URL)
        self.assertEqual(resp.status_code, 200, resp.content)
        almacenes = {a["codigo"]: a for a in resp.json()["catalogos"]["almacenes"]}
        self.assertEqual(
            set(almacenes["ALM-00"]),
            {"id_almacen", "codigo", "nombre", "sucursal_id", "requiere_ubicacion", "tipo_almacen",
             "es_producto_terminado"},
        )
        self.assertEqual(
            {c: (a["tipo_almacen"], a["es_producto_terminado"]) for c, a in almacenes.items()},
            {"A1": ("MP", False), "A2": ("MP", False), "SS": ("MP", False), "ALM-00": ("PT", True),
             "ALM-150": ("PT", False)},
        )
        # Una sola consulta a ``almacenes``: los campos nuevos salen del mismo ``.values()``.
        self.assertEqual(sum('FROM "almacenes"' in q["sql"] for q in ctx.captured_queries), 1)

    def test_almacen_inactivo_es_rechazado_sin_folio(self):
        # Antes se recibía en un almacén dado de baja (el GET solo ofrece activos).
        inactivo = Almacen.objects.create(
            empresa=self.empresa, sucursal=self.suc_1, codigo="IN", nombre="Inactivo", estatus="INACTIVO",
        )
        self._assert_rechazo_sin_escrituras(self.usuario, inactivo, "almacen", "El almacén está inactivo.")

    # --- quién puede recibir ---------------------------------------------------

    def test_usuario_sin_empresa_es_rechazado(self):
        sin_empresa = Usuario.objects.create(username="n@acme-ra.test", email="n@acme-ra.test", is_admin_empresa=True)
        sin_empresa.sucursales.add(self.suc_1)
        self._assert_rechazo_sin_escrituras(
            sin_empresa, self.almacen, "empresa", "El usuario no tiene empresa asignada.",
        )

    def test_superusuario_sin_empresa_es_rechazado(self):
        # Mismo alcance que el GET de onboarding y el listado (#875): antes se
        # saltaba la pertenencia de la OC/OP y recibía contra cualquier empresa.
        root = Usuario.objects.create(username="r@acme-ra.test", email="r@acme-ra.test", is_superuser=True)
        self._assert_rechazo_sin_escrituras(
            root, self.almacen, "empresa", "El usuario no tiene empresa asignada.",
        )

    def test_convencion_de_compras_no_exige_sucursal_asignada_al_usuario(self):
        # Compras acota por empresa; el almacén queda atado a la sucursal de la
        # orden, no a ``user.sucursales``. Se fija el comportamiento actual.
        solo_suc_2 = Usuario.objects.create(
            username="s2@acme-ra.test", email="s2@acme-ra.test", empresa=self.empresa, is_admin_empresa=True,
        )
        solo_suc_2.sucursales.add(self.suc_2)
        resp = self._recibir(solo_suc_2, self.almacen)
        self.assertEqual(resp.status_code, 200, resp.content)

    def test_recepcion_legitima_registra_el_conteo_y_pasa_a_calidad(self):
        # Recepción ya no toca Existencia/MovimientoInventario: solo cuenta.
        # Ver DOCS/arquitectura/flujo-recepcion-calidad-compras.md.
        resp = self._recibir(self.usuario, self.almacen, "5")
        self.assertEqual(resp.status_code, 200, resp.content)
        recepcion = Recepcion.objects.get(pk=resp.json()["recepcion"]["id"])
        self.assertEqual((recepcion.almacen_id, recepcion.empresa_id, recepcion.sucursal_id),
                         (self.almacen.pk, self.empresa.pk, self.suc_1.pk))
        self.assertEqual(recepcion.estatus, Recepcion.EstatusRecepcion.EN_CALIDAD)
        detalle = RecepcionDetalle.objects.get(recepcion=recepcion)
        self.assertEqual((detalle.producto_id, detalle.cantidad_recibida), (self.producto.pk, Decimal("5")))
        self.assertFalse(Existencia.objects.filter(almacen=self.almacen, producto=self.producto).exists())
        self.assertFalse(MovimientoInventario.objects.filter(recepcion=recepcion).exists())

    # --- serie de folios (#1291, #1292) ----------------------------------------

    def test_serie_elegida_que_la_sucursal_no_tiene_es_400(self):
        # Antes se cambiaba sin avisar por la RC de la sucursal (#1292).
        antes = self._huella()
        resp = self._recibir(self.usuario, self.almacen, serie_codigo="RT")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"serie_codigo": ["La serie RT no está activa en la sucursal acme-ra 1."]})
        self.assertEqual(self._huella(), antes)

    def test_sin_serie_usa_la_de_la_sucursal(self):
        resp = self._recibir(self.usuario, self.almacen, serie_codigo="")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertTrue(resp.json()["recepcion"]["folio"].startswith("RC"))

    def test_series_recepcion_sin_tope_y_por_sucursal(self):
        # Más de las 50 que cortaba el GET (#1291): RC/RT/RZ en 20 sucursales (la serie
        # es única por sucursal y tipo, ``uq_serie_folio_sucursal_tipo_serie``).
        for i in range(20):
            sucursal = Sucursal.objects.create(empresa=self.empresa, codigo=f"S{i:02d}", nombre=f"acme-ra S{i:02d}")
            for serie in ("RC", "RT", "RZ"):
                SerieFolio.objects.create(
                    empresa=self.empresa, sucursal=sucursal, tipo_documento="RECEPCION", serie=serie)
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        series = client.get(RECEPCION_ONBOARDING_URL).json()["catalogos"]["series_recepcion"]
        self.assertEqual(len(series), 61)
        series = client.get(RECEPCION_ONBOARDING_URL, {"sucursal_id": self.suc_1.pk}).json()["catalogos"]["series_recepcion"]
        self.assertEqual([s["sucursal_id"] for s in series], [self.suc_1.pk])

    # --- permiso de WMS (#1295) -------------------------------------------------

    def test_sin_permiso_de_wms_es_403(self):
        sin_permiso = Usuario.objects.create(username="w@acme-ra.test", email="w@acme-ra.test", empresa=self.empresa)
        client = APIClient()
        client.force_authenticate(user=sin_permiso)
        self.assertEqual(client.get(RECEPCION_ONBOARDING_URL).status_code, 403)
        antes = self._huella()
        self.assertEqual(self._recibir(sin_permiso, self.almacen).status_code, 403)
        self.assertEqual(self._huella(), antes)

    def test_con_permiso_de_wms_recibe(self):
        from seguridad.models import Permiso, UsuarioPermiso
        con_permiso = Usuario.objects.create(username="c@acme-ra.test", email="c@acme-ra.test", empresa=self.empresa)
        for clave in ("R-WMS-RECEPCIONES", "C-WMS-RECEPCIONES"):
            UsuarioPermiso.objects.create(
                usuario=con_permiso, permiso=Permiso.objects.create(clave=clave, nombre=clave),
                tipo=UsuarioPermiso.TIPO_GRANT,
            )
        client = APIClient()
        client.force_authenticate(user=con_permiso)
        self.assertEqual(client.get(RECEPCION_ONBOARDING_URL).status_code, 200)
        self.assertEqual(self._recibir(con_permiso, self.almacen).status_code, 200)


class RecepcionOnboardingRenglonesTests(TestCase):
    """EC-894: ``POST /recepciones/onboarding/`` exige renglones con cantidad > 0.

    Con ``detalle: []`` se creaba la recepción En calidad sin renglones, se
    consumía el folio y la OC pasaba a Parcialmente recibida sin nada recibido.
    Todo rechazo es 400 sin escrituras: ni recepción, ni folio, ni estatus de
    la OC/OP. Se cubren ambos orígenes (OC y OP).
    """

    MSG_SIN_RENGLONES = "La recepción debe tener al menos un renglón con cantidad recibida."

    # #1628: el índice del renglón va en la llave; el mensaje ya no lo repite.
    MSG_CANTIDAD = "Debe ser mayor a 0."
    MSG_EXCEDE = "Excede la cantidad pendiente por recibir."

    @classmethod
    def setUpTestData(cls):
        from catalogo.models import Talla
        from nucleo.models import UnidadMedida
        from produccion.models import ListaMaterialBom, OrdenProduccion, OrdenProduccionDetalle

        moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        regimen = SatRegimenFiscal.objects.create(codigo="601", descripcion="General de Ley")
        forma = SatFormaPago.objects.create(codigo="03", descripcion="Transferencia")
        metodo = SatMetodoPago.objects.create(codigo="PUE", descripcion="Pago en una sola exhibición")

        cls.empresa = Empresa.objects.create(codigo="ec894", razon_social="EC894 SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="E94", nombre="EC894 1")
        cls.serie = SerieFolio.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, tipo_documento="RECEPCION", serie="RC",
        )
        cls.almacen = Almacen.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, codigo="A94", nombre="A94")
        cls.usuario = Usuario.objects.create(username="u@ec894.test", email="u@ec894.test", empresa=cls.empresa)
        _conceder(cls.usuario, "R-WMS-RECEPCIONES", "C-WMS-RECEPCIONES")  # #1295, #1412
        proveedor = Proveedor.objects.create(
            empresa=cls.empresa, nombre="Proveedor", moneda=moneda, sat_regimen_fiscal=regimen,
            sat_forma_pago=forma, sat_metodo_pago=metodo, codigo="PROV-894", razon_social="Proveedor SA",
            telefono="8100000000", contacto_principal="Contacto", rfc="XAXX010101000", email="p@ec894.test",
        )
        tipo = _tipo_producto()

        # Origen OC: renglones de 100 y de 5.
        cls.oc = OrdenCompra.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, proveedor=proveedor, moneda=moneda, usuario=cls.usuario,
            fecha_oc=timezone.now().date(), estatus=OrdenCompra.EstatusOrdenCompra.AUTORIZADA,
        )
        cls.producto = Producto.objects.create(tipo=tipo, empresa=cls.empresa, nombre="Tela 894")
        cls.oc_detalle = OrdenCompraDetalle.objects.create(
            orden_compra=cls.oc, producto=cls.producto, sucursal=cls.sucursal, cantidad=100,
        )
        cls.oc_detalle_2 = OrdenCompraDetalle.objects.create(
            orden_compra=cls.oc, producto=Producto.objects.create(tipo=tipo, empresa=cls.empresa, nombre="Hilo 894"),
            sucursal=cls.sucursal, cantidad=5,
        )

        # Origen OP: renglones de 10 y de 3 de producto terminado.
        color = Color.objects.create(nombre="Negro 894", codigo="N94", codigo_hex="#000000")
        playera = Producto.objects.create(tipo=tipo, empresa=cls.empresa, nombre="Playera 894")
        unidad = UnidadMedida.objects.create(clave="PZA-894", nombre="Pieza")
        cls.op = OrdenProduccion.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, folio_op="OP-894-1")
        renglones_op = []
        for talla, cantidad in (("M-894", 10), ("G-894", 3)):
            variante = ProductoVariante.objects.create(
                producto=playera, empresa=cls.empresa, color=color,
                talla=Talla.objects.create(nombre=talla), sku=f"PLA-894-{talla}", precio_base="1",
            )
            renglones_op.append(OrdenProduccionDetalle.objects.create(
                op=cls.op, cantidad=cantidad, producto_variante=variante, unidad=unidad,
                bom=ListaMaterialBom.objects.create(empresa=cls.empresa, producto_variante=variante, activo=True),
            ))
        cls.op_detalle, cls.op_detalle_2 = renglones_op

    # --- helpers --------------------------------------------------------------

    def _post(self, origen, detalle):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        if origen == "oc":
            encabezado = {"orden_compra": self.oc.pk}
        else:
            encabezado = {"orden_produccion": self.op.pk}
        encabezado.update({"almacen": self.almacen.pk, "serie_codigo": "RC"})
        return client.post(
            RECEPCION_ONBOARDING_URL, {"recepcion": encabezado, "detalle": detalle}, format="json",
        )

    def _renglon(self, origen, cantidad, segundo=False):
        if origen == "oc":
            detalle = self.oc_detalle_2 if segundo else self.oc_detalle
            return {"orden_compra_detalle": detalle.pk, "cantidad_recibida": cantidad}
        detalle = self.op_detalle_2 if segundo else self.op_detalle
        return {"orden_produccion_detalle": detalle.pk, "cantidad_recibida": cantidad}

    def _huella(self):
        self.oc.refresh_from_db()
        self.op.refresh_from_db()
        self.serie.refresh_from_db()
        return (
            Recepcion.objects.count(),
            RecepcionDetalle.objects.count(),
            self.serie.folio_actual,
            self.oc.estatus,
            self.op.estatus_op,
        )

    def _assert_400_sin_escrituras(self, origen, detalle, cuerpo):
        antes = self._huella()
        resp = self._post(origen, detalle)
        self.assertEqual(resp.status_code, 400, resp.content)
        body = resp.json()
        self.assertEqual(body, cuerpo)

        # #1590: forma de DRF 3.18. Los errores de un renglón van por su índice
        # (``{"detalle": {"<i>": {"<campo>": [...]}}}``) y todo mensaje es una lista de strings.
        def hojas(valor):
            if isinstance(valor, dict):
                for v in valor.values():
                    yield from hojas(v)
            else:
                yield valor

        for hoja in hojas(body):
            self.assertTrue(isinstance(hoja, list) and all(isinstance(m, str) for m in hoja), body)
        self.assertEqual(self._huella(), antes)

    # --- detalle vacío ----------------------------------------------------------

    def test_detalle_vacio_es_400_sin_escrituras(self):
        for origen in ("oc", "op"):
            with self.subTest(origen=origen):
                self._assert_400_sin_escrituras(origen, [], {"detalle": [self.MSG_SIN_RENGLONES]})

    # --- cantidad no positiva ---------------------------------------------------

    def test_cantidad_cero_o_negativa_es_400_sin_escrituras(self):
        for origen in ("oc", "op"):
            for cantidad in ("0", "-1", "0.0000"):
                with self.subTest(origen=origen, cantidad=cantidad):
                    self._assert_400_sin_escrituras(
                        origen, [self._renglon(origen, cantidad)],
                        {"detalle": {"0": {"cantidad_recibida": [self.MSG_CANTIDAD]}}},
                    )

    def test_segundo_renglon_en_cero_es_400_sin_escrituras(self):
        for origen in ("oc", "op"):
            with self.subTest(origen=origen):
                self._assert_400_sin_escrituras(
                    origen,
                    [self._renglon(origen, "1"), self._renglon(origen, "0", segundo=True)],
                    {"detalle": {"1": {"cantidad_recibida": [self.MSG_CANTIDAD]}}},
                )

    def test_cantidad_minima_representable_se_acepta(self):
        # 0.0001 es > 0 (EC-894). Desde #1880 una fracción de OC solo pasa como el pendiente
        # exacto de su renglón: el saldo de 0.0001 lo deja una recepción anterior.
        self._recepcion_previa_oc("99.9999")
        resp = self._post("oc", [self._renglon("oc", "0.0001")])
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(
            RecepcionDetalle.objects.get(recepcion_id=resp.json()["recepcion"]["id"]).cantidad_recibida,
            Decimal("0.0001"),
        )

    # --- piezas enteras en la OC (#1880) --------------------------------------------

    MSG_PIEZAS_ENTERAS = "Solo se aceptan piezas enteras."

    def _recepcion_previa_oc(self, cantidad, detalle=None):
        """Saldo fraccionario heredado: una recepción anterior hecha por ORM, como las que
        el backend aceptaba antes de #1880 (o lo que deja un rechazo de Calidad)."""
        detalle = detalle or self.oc_detalle
        recepcion = Recepcion.objects.create(
            tipo_origen=Recepcion.TipoOrigen.ORDEN_COMPRA, orden_compra=self.oc, empresa=self.empresa,
            sucursal=self.sucursal, almacen=self.almacen, usuario=self.usuario,
            folio=f"RC-1880-{Recepcion.objects.count() + 1}", fecha_recepcion=timezone.now(),
            estatus=Recepcion.EstatusRecepcion.EN_CALIDAD,
        )
        RecepcionDetalle.objects.create(
            recepcion=recepcion, orden_compra_detalle=detalle, producto=detalle.producto,
            cantidad_recibida=Decimal(cantidad),
        )

    def _recibido_en_la_respuesta(self, resp):
        self.assertEqual(resp.status_code, 200, resp.content)
        return list(
            RecepcionDetalle.objects.filter(recepcion_id=resp.json()["recepcion"]["id"])
            .order_by("id").values_list("orden_compra_detalle_id", "cantidad_recibida")
        )

    def test_1880_fraccion_en_un_renglon_de_oc_es_400_sin_escrituras(self):
        # RC-00088: 0.5 sobre un pendiente entero. Mismo mensaje que surtido y empaque.
        for cantidad in ("0.5", "1.25", "99.9999", 2.5):
            with self.subTest(cantidad=cantidad):
                self._assert_400_sin_escrituras(
                    "oc", [self._renglon("oc", cantidad)],
                    {"detalle": {"0": {"cantidad_recibida": [self.MSG_PIEZAS_ENTERAS]}}},
                )

    def test_1880_el_error_va_en_el_renglon_fraccionario(self):
        self._assert_400_sin_escrituras(
            "oc", [self._renglon("oc", "10"), self._renglon("oc", "1.5", segundo=True)],
            {"detalle": {"1": {"cantidad_recibida": [self.MSG_PIEZAS_ENTERAS]}}},
        )

    def test_1880_piezas_enteras_pasan_con_o_sin_ceros_decimales(self):
        resp = self._post("oc", [self._renglon("oc", "3.0000"), self._renglon("oc", 2, segundo=True)])
        self.assertEqual(
            self._recibido_en_la_respuesta(resp),
            [(self.oc_detalle.pk, Decimal("3")), (self.oc_detalle_2.pk, Decimal("2"))],
        )

    def test_1880_el_pendiente_exacto_fraccionario_se_recibe_completo(self):
        # Lo que mandan "Todo" y "Recibir todo" (EC-900): el pendiente con sus decimales.
        # Piezas enteras siguen pasando sobre un pendiente fraccionario; otra fracción no, y
        # el mensaje dice cuál es el pendiente que sí se puede recibir.
        self._recepcion_previa_oc("89.5")  # pendiente 10.5
        self._assert_400_sin_escrituras(
            "oc", [self._renglon("oc", "5.5")],
            {"detalle": {"0": {"cantidad_recibida": [
                f"{self.MSG_PIEZAS_ENTERAS} El pendiente fraccionario se recibe completo: 10.5."]}}},
        )
        self.assertEqual(
            self._recibido_en_la_respuesta(self._post("oc", [self._renglon("oc", "10")])),
            [(self.oc_detalle.pk, Decimal("10"))],
        )
        # Queda 0.5: se recibe completo, como lo manda el front ("0.5", sin ceros).
        self.assertEqual(
            self._recibido_en_la_respuesta(self._post("oc", [self._renglon("oc", "0.5")])),
            [(self.oc_detalle.pk, Decimal("0.5"))],
        )
        self.assertEqual(
            self._post("oc", [self._renglon("oc", "1")]).json(),
            {"detalle": {"0": {"orden_compra_detalle": ["El producto ya fue recibido completamente."]}}},
        )

    def test_1880_renglon_repetido_cuenta_por_su_suma(self):
        # Otra ubicación o lote del mismo renglón (#1173): 10 + 0.5 cierra el pendiente de
        # 10.5; 0.5 + 0.5 suma una pieza, pero en fracciones que no son el pendiente (5).
        self._recepcion_previa_oc("89.5")
        self.assertEqual(
            self._recibido_en_la_respuesta(
                self._post("oc", [self._renglon("oc", "10"), self._renglon("oc", "0.5")])
            ),
            [(self.oc_detalle.pk, Decimal("10")), (self.oc_detalle.pk, Decimal("0.5"))],
        )
        self._assert_400_sin_escrituras(
            "oc", [self._renglon("oc", "0.5", segundo=True), self._renglon("oc", "0.5", segundo=True)],
            {"detalle": {"0": {"cantidad_recibida": [self.MSG_PIEZAS_ENTERAS]}}},
        )

    def test_1880_la_op_conserva_su_regla(self):
        # La regla es de la recepción contra OC; la OP no cambia (ni la SM de OB/OR, con sus
        # 2 decimales, #1308).
        resp = self._post("op", [self._renglon("op", "1.5")])
        self.assertEqual(resp.status_code, 200, resp.content)

    # --- excede lo pendiente ------------------------------------------------------

    def test_cantidad_mayor_a_lo_pendiente_es_400_sin_escrituras(self):
        casos = {"oc": "100.0001", "op": "11"}
        for origen, cantidad in casos.items():
            with self.subTest(origen=origen):
                self._assert_400_sin_escrituras(
                    origen, [self._renglon(origen, cantidad)],
                    {"detalle": {"0": {"cantidad_recibida": [self.MSG_EXCEDE]}}},
                )

    def test_segundo_renglon_excede_lo_pendiente_es_400_sin_escrituras(self):
        # El primer renglón es válido; el segundo pide más de su pendiente (5 en
        # la OC, 3 en la OP). No debe quedar escrito ni el primero.
        casos = {"oc": "6", "op": "4"}
        for origen, cantidad in casos.items():
            with self.subTest(origen=origen):
                self._assert_400_sin_escrituras(
                    origen,
                    [self._renglon(origen, "1"), self._renglon(origen, cantidad, segundo=True)],
                    {"detalle": {"1": {"cantidad_recibida": [self.MSG_EXCEDE]}}},
                )

    # --- almacén que exige ubicación (#1629) ----------------------------------------

    MSG_EXIGE_UBICACION = "El almacén exige ubicación en cada renglón."

    def _exigir_ubicacion(self):
        Almacen.objects.filter(pk=self.almacen.pk).update(requiere_ubicacion=True)
        return Ubicacion.objects.create(almacen=self.almacen, pasillo="1629")

    def test_1629_renglon_sin_ubicacion_es_regla_del_almacen_sin_escrituras(self):
        # Antes llegaba en ``detalle.<i>.ubicacion`` (solo el primer renglón), aunque el
        # formulario no captura ubicación: es regla del almacén, con su llave (#1629).
        self._exigir_ubicacion()
        for origen in ("oc", "op"):
            for renglon in (self._renglon(origen, "1"), {**self._renglon(origen, "1"), "ubicacion": None}):
                with self.subTest(origen=origen, renglon=renglon):
                    self._assert_400_sin_escrituras(origen, [renglon], {"almacen": [self.MSG_EXIGE_UBICACION]})

    def test_1629_basta_un_renglon_sin_ubicacion(self):
        # El mismo renglón de origen en dos partes (#1173): una con ubicación y otra sin ella.
        ubicacion = self._exigir_ubicacion()
        for origen in ("oc", "op"):
            with self.subTest(origen=origen):
                self._assert_400_sin_escrituras(
                    origen,
                    [{**self._renglon(origen, "1"), "ubicacion": ubicacion.pk}, self._renglon(origen, "1")],
                    {"almacen": [self.MSG_EXIGE_UBICACION]},
                )

    def test_1629_se_valida_antes_de_foliar(self):
        # Como las demás reglas del almacén (EC-1123): ni el candado de la serie ni INSERT.
        self._exigir_ubicacion()
        with CaptureQueriesContext(connection) as ctx:
            resp = self._post("oc", [self._renglon("oc", "1")])
        self.assertEqual(resp.status_code, 400, resp.content)
        escrituras = [
            q["sql"][:60] for q in ctx.captured_queries
            if f'"{SerieFolio._meta.db_table}"' in q["sql"] or q["sql"].startswith(("INSERT", "UPDATE"))
        ]
        self.assertEqual(escrituras, [])

    def test_1629_con_ubicacion_en_cada_renglon_se_recibe_y_la_guarda(self):
        ubicacion = self._exigir_ubicacion()
        for origen in ("oc", "op"):
            with self.subTest(origen=origen):
                resp = self._post(origen, [
                    {**self._renglon(origen, "1"), "ubicacion": ubicacion.pk},
                    {**self._renglon(origen, "1", segundo=True), "ubicacion": ubicacion.pk},
                ])
                self.assertEqual(resp.status_code, 200, resp.content)
                self.assertEqual(
                    list(RecepcionDetalle.objects.filter(recepcion_id=resp.json()["recepcion"]["id"])
                         .values_list("ubicacion_id", flat=True)),
                    [ubicacion.pk, ubicacion.pk],
                )

    def test_1629_ubicacion_de_otro_almacen_sigue_en_su_renglon(self):
        # Ahí el dato inválido sí es del renglón.
        self._exigir_ubicacion()
        otro = Almacen.objects.create(empresa=self.empresa, sucursal=self.sucursal, codigo="A1629", nombre="A1629")
        ajena = Ubicacion.objects.create(almacen=otro, pasillo="1629")
        for origen in ("oc", "op"):
            with self.subTest(origen=origen):
                self._assert_400_sin_escrituras(
                    origen, [{**self._renglon(origen, "1"), "ubicacion": ajena.pk}],
                    {"detalle": {"0": {"ubicacion": ["La ubicación no pertenece al almacén seleccionado."]}}},
                )

    def test_1629_almacen_sin_requiere_ubicacion_no_la_exige(self):
        ubicacion = Ubicacion.objects.create(almacen=self.almacen, pasillo="1629")
        for origen in ("oc", "op"):
            with self.subTest(origen=origen):
                resp = self._post(origen, [
                    self._renglon(origen, "1"),
                    {**self._renglon(origen, "1", segundo=True), "ubicacion": ubicacion.pk},
                ])
                self.assertEqual(resp.status_code, 200, resp.content)

    # --- regresión: recepción válida ----------------------------------------------

    def test_recepcion_valida_de_oc_pasa_a_calidad(self):
        folio_antes = self.serie.folio_actual
        resp = self._post("oc", [self._renglon("oc", "40")])
        self.assertEqual(resp.status_code, 200, resp.content)
        recepcion = Recepcion.objects.get(pk=resp.json()["recepcion"]["id"])
        self.assertEqual(recepcion.estatus, Recepcion.EstatusRecepcion.EN_CALIDAD)
        self.assertEqual(
            list(RecepcionDetalle.objects.filter(recepcion=recepcion).values_list("orden_compra_detalle_id", "cantidad_recibida")),
            [(self.oc_detalle.pk, Decimal("40"))],
        )
        self.serie.refresh_from_db()
        self.assertEqual(self.serie.folio_actual, folio_antes + 1)
        self.oc.refresh_from_db()
        self.assertEqual(self.oc.estatus, OrdenCompra.EstatusOrdenCompra.PARCIALMENTE_RECIBIDA)

    def test_recepcion_valida_de_op_pasa_a_calidad(self):
        resp = self._post("op", [self._renglon("op", "4")])
        self.assertEqual(resp.status_code, 200, resp.content)
        recepcion = Recepcion.objects.get(pk=resp.json()["recepcion"]["id"])
        self.assertEqual(
            (recepcion.tipo_origen, recepcion.op_id, recepcion.estatus),
            (Recepcion.TipoOrigen.ORDEN_PRODUCCION, self.op.pk, Recepcion.EstatusRecepcion.EN_CALIDAD),
        )
        self.assertEqual(
            list(RecepcionDetalle.objects.filter(recepcion=recepcion).values_list("orden_produccion_detalle_id", "cantidad_recibida")),
            [(self.op_detalle.pk, Decimal("4"))],
        )

    # --- origen sin nada que recibir y encabezado (#1640, #1641, #1642) ---------------

    def test_oc_sin_renglones_responde_bajo_orden_compra(self):
        # Sin nada que recibir es error del documento, no del paso de renglones (#1640).
        OrdenCompraDetalle.objects.filter(orden_compra=self.oc).delete()
        self._assert_400_sin_escrituras(
            "oc", [self._renglon("oc", "1")],
            {"orden_compra": ["La orden de compra no tiene productos para recibir."]},
        )

    def test_op_con_renglones_dados_de_baja_responde_bajo_orden_produccion(self):
        # La OP cuenta solo sus renglones activos; la OC no tiene baja lógica (#1641).
        from produccion.models import OrdenProduccionDetalle

        OrdenProduccionDetalle.objects.filter(op=self.op).update(activo=False)
        self._assert_400_sin_escrituras(
            "op", [self._renglon("op", "1")],
            {"orden_produccion": ["La orden de producción no tiene productos para recibir."]},
        )

    def test_error_del_encabezado_siempre_es_objeto(self):
        # #1642: ``recepcion`` nunca llega como lista.
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        renglon = [self._renglon("oc", "1")]
        uno = {"recepcion": {"non_field_errors": ["Debes enviar exactamente uno de orden_compra u orden_produccion."]}}
        casos = {
            "sin_origen": ({"recepcion": {"almacen": self.almacen.pk}, "detalle": renglon}, uno),
            "con_los_dos": ({"recepcion": {"orden_compra": self.oc.pk, "orden_produccion": self.op.pk,
                                           "almacen": self.almacen.pk}, "detalle": renglon}, uno),
            "sin_encabezado": ({"detalle": renglon}, None),
            "encabezado_nulo": ({"recepcion": None, "detalle": renglon}, None),
            "campo_del_encabezado": ({"recepcion": {"orden_compra": self.oc.pk}, "detalle": renglon}, None),
        }
        antes = self._huella()
        for caso, (cuerpo, esperado) in casos.items():
            with self.subTest(caso=caso):
                resp = client.post(RECEPCION_ONBOARDING_URL, cuerpo, format="json")
                self.assertEqual(resp.status_code, 400, resp.content)
                if esperado is not None:
                    self.assertEqual(resp.json(), esperado)
                self.assertIsInstance(resp.json()["recepcion"], dict)
        self.assertEqual(self._huella(), antes)

    # --- restricción en BD ----------------------------------------------------------

    def test_la_bd_rechaza_un_renglon_sin_cantidad_positiva(self):
        from django.db import IntegrityError, transaction

        recepcion = Recepcion.objects.create(
            tipo_origen="OC", orden_compra=self.oc, empresa=self.empresa, sucursal=self.sucursal,
            almacen=self.almacen, usuario=self.usuario, folio="RC-894-BD", fecha_recepcion=timezone.now(),
        )
        for cantidad in (Decimal("0"), Decimal("-1")):
            with self.subTest(cantidad=cantidad), self.assertRaises(IntegrityError), transaction.atomic():
                RecepcionDetalle.objects.create(
                    recepcion=recepcion, orden_compra_detalle=self.oc_detalle, producto=self.producto,
                    cantidad_recibida=cantidad,
                )


ORDENES_URL = "/api/v1/compras/ordenes/"


class OrdenCompraAislamientoEmpresaTests(TestCase):
    """OC (onboarding / PUT / aceptar): las FKs escritas son de la empresa de la orden.

    Compras acota por empresa (no por sucursales del usuario). La regla aplica a
    todos, superusuario incluido; toda la validación corre antes de la primera
    escritura. ``moneda`` es un catálogo híbrido: vale una global
    (``empresa`` nula) o una privada de la misma empresa.
    """

    @classmethod
    def setUpTestData(cls):
        regimen = SatRegimenFiscal.objects.create(codigo="601", descripcion="General de Ley")
        forma = SatFormaPago.objects.create(codigo="03", descripcion="Transferencia")
        metodo = SatMetodoPago.objects.create(codigo="PUE", descripcion="Pago en una sola exhibición")
        cls.moneda_global = Moneda.objects.create(codigo_iso="USD", nombre="Dólar")

        def tenant(codigo):
            empresa = Empresa.objects.create(codigo=codigo, razon_social=f"{codigo} SA")
            sucursal = Sucursal.objects.create(empresa=empresa, codigo=codigo[:3].upper(), nombre=codigo)
            moneda = Moneda.objects.create(codigo_iso=codigo[:3].upper(), nombre=codigo, empresa=empresa)
            empresa.moneda_base = moneda
            empresa.save(update_fields=["moneda_base"])
            proveedor = Proveedor.objects.create(
                empresa=empresa, nombre=f"Proveedor {codigo}", moneda=moneda, sat_regimen_fiscal=regimen,
                sat_forma_pago=forma, sat_metodo_pago=metodo, codigo=f"PROV-{codigo}", razon_social="Prov SA",
                telefono="8100000000", contacto_principal="Contacto", rfc="XAXX010101000", email=f"p@{codigo}.test",
            )
            producto = Producto.objects.create(tipo=_tipo_producto(), empresa=empresa, nombre=f"Insumo {codigo}")
            # Autorizar exige almacén destino (#1853, EC-796).
            almacen = Almacen.objects.create(empresa=empresa, sucursal=sucursal, codigo="ALM", nombre=f"Almacen {codigo}")
            return {"empresa": empresa, "sucursal": sucursal, "moneda": moneda, "proveedor": proveedor,
                    "producto": producto, "almacen": almacen}

        cls.a = tenant("acme-oc")
        cls.b = tenant("globex-oc")
        cls.usuario = Usuario.objects.create(
            username="u@acme-oc.test", email="u@acme-oc.test", empresa=cls.a["empresa"],
            sucursal_default=cls.a["sucursal"],
        )
        # #1412: alta y edición exigen C-/E-COMPRAS-OC; aceptar, serie activa (#1142, #1264).
        _conceder(cls.usuario, "A-COMPRAS-OC", "C-COMPRAS-OC", "E-COMPRAS-OC")
        SerieFolio.objects.create(
            empresa=cls.a["empresa"], sucursal=cls.a["sucursal"], tipo_documento="ORDEN_COMPRA", serie="OC",
        )
        cls.superuser = Usuario.objects.create(
            username="root@acme-oc.test", email="root@acme-oc.test", empresa=cls.a["empresa"],
            sucursal_default=cls.a["sucursal"], is_superuser=True,
        )

    def setUp(self):
        self.oc = OrdenCompra.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], proveedor=self.a["proveedor"],
            moneda=self.a["moneda"], usuario=self.usuario, fecha_oc=timezone.now().date(),
            estatus=OrdenCompra.EstatusOrdenCompra.POR_AUTORIZAR,
        )
        OrdenCompraDetalle.objects.create(
            orden_compra=self.oc, producto=self.a["producto"], sucursal=self.a["sucursal"], cantidad=3,
        )

    # --- helpers ---------------------------------------------------------------

    def _client(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def _linea(self, producto, cantidad=2):
        return {"producto": producto.pk, "cantidad": cantidad, "precio": "10.00"}

    def _huella(self):
        oc = OrdenCompra.objects.get(pk=self.oc.pk)
        return (
            OrdenCompra.objects.count(),
            (oc.sucursal_id, oc.proveedor_id, oc.moneda_id, oc.estatus, oc.folio),
            sorted(OrdenCompraDetalle.objects.values_list("orden_compra_id", "producto_id", "cantidad")),
        )

    def _campos_ajenos(self):
        return (
            ("sucursal", self.b["sucursal"].pk, "La sucursal no pertenece a la empresa de la orden."),
            ("proveedor", self.b["proveedor"].pk, "El proveedor no pertenece a la empresa de la orden."),
            ("moneda", self.b["moneda"].pk, "La moneda no está disponible para la empresa de la orden."),
        )

    def _assert_rechazo(self, resp, campo, mensaje, antes):
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {campo: mensaje})
        self.assertEqual(self._huella(), antes)

    # --- encabezado: create / edit / PUT ------------------------------------------

    def test_sin_moneda_la_oc_toma_la_del_proveedor(self):
        Proveedor.objects.filter(pk=self.a["proveedor"].pk).update(moneda=self.moneda_global)
        api = self._client(self.usuario)
        prov = next(
            p for p in api.get(f"{ORDENES_URL}onboarding/").json()["busqueda"]["proveedores"]
            if p["id"] == self.a["proveedor"].pk
        )
        self.assertEqual((prov["moneda_id"], prov["moneda__codigo_iso"]), (self.moneda_global.pk, "USD"))
        # #809 (379d5f0): fuera de MXN el tipo de cambio es obligatorio.
        cuerpo = {
            "orden_compra": {"proveedor": self.a["proveedor"].pk, "tipo_cambio": "17.50"},
            "detalle": [self._linea(self.a["producto"])],
        }
        resp = api.post(f"{ORDENES_URL}onboarding/", cuerpo, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(OrdenCompra.objects.latest("pk").moneda_id, self.moneda_global.pk)
        # Al editar, ``moneda: null`` conserva la guardada (#824).
        oc = OrdenCompra.objects.latest("pk")
        resp = api.post(f"{ORDENES_URL}onboarding/", {"orden_compra_id": oc.pk, "orden_compra": {"moneda": None}}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        oc.refresh_from_db()
        self.assertEqual(oc.moneda_id, self.moneda_global.pk)
        # Moneda privada de otra empresa en el proveedor: ni se ofrece ni se usa (#825).
        Proveedor.objects.filter(pk=self.a["proveedor"].pk).update(moneda=self.b["moneda"])
        prov = next(
            p for p in api.get(f"{ORDENES_URL}onboarding/").json()["busqueda"]["proveedores"]
            if p["id"] == self.a["proveedor"].pk
        )
        self.assertIsNone(prov["moneda_id"])
        resp = api.post(f"{ORDENES_URL}onboarding/", {"orden_compra": {"proveedor": self.a["proveedor"].pk, "tipo_cambio": "17.50"}, "detalle": [self._linea(self.a["producto"])]}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(OrdenCompra.objects.latest("pk").moneda_id, self.a["moneda"].pk)
        Proveedor.objects.filter(pk=self.a["proveedor"].pk).update(moneda=self.moneda_global)
        # La moneda elegida en el body manda sobre la del proveedor.
        cuerpo["orden_compra"]["moneda"] = self.a["moneda"].pk
        resp = api.post(f"{ORDENES_URL}onboarding/", cuerpo, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(OrdenCompra.objects.latest("pk").moneda_id, self.a["moneda"].pk)


    def test_onboarding_crea_rechaza_fk_de_otra_empresa_incluso_al_superusuario(self):
        antes = self._huella()
        base = {"sucursal": self.a["sucursal"].pk, "proveedor": self.a["proveedor"].pk, "moneda": self.a["moneda"].pk}
        for user in (self.usuario, self.superuser):
            for campo, valor, mensaje in self._campos_ajenos():
                resp = self._client(user).post(
                    f"{ORDENES_URL}onboarding/",
                    {"orden_compra": {**base, campo: valor}, "detalle": [self._linea(self.a["producto"])]},
                    format="json",
                )
                self._assert_rechazo(resp, campo, mensaje, antes)

    def test_onboarding_solo_sucursales_asignadas(self):
        otra = Sucursal.objects.create(empresa=self.a["empresa"], codigo="ZZZ", nombre="No asignada")
        get = self._client(self.usuario).get(f"{ORDENES_URL}onboarding/")
        self.assertEqual([s["id_sucursal"] for s in get.data["catalogos"]["sucursales"]], [self.a["sucursal"].pk])
        root = self._client(self.superuser).get(f"{ORDENES_URL}onboarding/")
        self.assertIn(otra.pk, [s["id_sucursal"] for s in root.data["catalogos"]["sucursales"]])
        base = {"sucursal": otra.pk, "proveedor": self.a["proveedor"].pk, "moneda": self.a["moneda"].pk}
        resp = self._client(self.usuario).post(
            f"{ORDENES_URL}onboarding/", {"orden_compra": base, "detalle": [self._linea(self.a["producto"])]}, format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("sucursal", resp.data)

    def test_onboarding_edita_rechaza_fk_de_otra_empresa(self):
        antes = self._huella()
        for user in (self.usuario, self.superuser):
            for campo, valor, mensaje in self._campos_ajenos():
                resp = self._client(user).post(
                    f"{ORDENES_URL}onboarding/",
                    {"orden_compra_id": self.oc.pk, "orden_compra": {campo: valor}},
                    format="json",
                )
                self._assert_rechazo(resp, campo, mensaje, antes)

    def test_put_rechaza_fk_de_otra_empresa(self):
        antes = self._huella()
        for user in (self.usuario, self.superuser):
            for campo, valor, mensaje in self._campos_ajenos():
                resp = self._client(user).put(
                    f"{ORDENES_URL}{self.oc.pk}/", {"orden_compra": {campo: valor}}, format="json",
                )
                self._assert_rechazo(resp, campo, mensaje, antes)

    # --- renglones ---------------------------------------------------------------

    def test_renglon_con_producto_de_otra_empresa_es_rechazado(self):
        antes = self._huella()
        lineas = [self._linea(self.a["producto"]), self._linea(self.b["producto"])]
        mensaje = "El producto del renglón #2 no pertenece a la empresa de la orden."
        base = {"sucursal": self.a["sucursal"].pk, "proveedor": self.a["proveedor"].pk}
        for user in (self.usuario, self.superuser):
            client = self._client(user)
            crea = client.post(f"{ORDENES_URL}onboarding/", {"orden_compra": base, "detalle": lineas}, format="json")
            self._assert_rechazo(crea, "detalle", mensaje, antes)
            edita = client.post(
                f"{ORDENES_URL}onboarding/", {"orden_compra_id": self.oc.pk, "detalle": lineas}, format="json",
            )
            self._assert_rechazo(edita, "detalle", mensaje, antes)
            put = client.put(f"{ORDENES_URL}{self.oc.pk}/", {"detalle": lineas}, format="json")
            self._assert_rechazo(put, "detalle", mensaje, antes)

    # --- aceptar -----------------------------------------------------------------

    def test_aceptar_rechaza_proveedor_de_otra_empresa(self):
        antes = self._huella()
        for user in (self.usuario, self.superuser):
            resp = self._client(user).post(
                f"{ORDENES_URL}{self.oc.pk}/aceptar/", {"proveedor": self.b["proveedor"].pk}, format="json",
            )
            self._assert_rechazo(resp, "proveedor", "El proveedor no pertenece a la empresa de la orden.", antes)

    def test_aceptar_y_cancelar_sin_a_compras_oc_devuelven_403(self):
        # #1320: el front sólo muestra «Confirmar» y «Cancelar» con A-COMPRAS-OC.
        sin_permiso = Usuario.objects.create(
            username="s@acme-oc.test", email="s@acme-oc.test", empresa=self.a["empresa"],
            sucursal_default=self.a["sucursal"],
        )
        antes = self._huella()
        for accion, body in (("aceptar", {}), ("cancelar", {"motivo_cancelacion": "Sin stock"})):
            with self.subTest(accion=accion):
                resp = self._client(sin_permiso).post(f"{ORDENES_URL}{self.oc.pk}/{accion}/", body, format="json")

                self.assertEqual(resp.status_code, 403, resp.content)
                self.assertEqual(self._huella(), antes)

    def test_aceptar_superusuario_sin_empresa_sigue_siendo_404(self):
        # ``get_object`` ya acota por ``user.empresa``: sin empresa, 404 antes de
        # la guarda; cerrarla no cambia nada.
        root = Usuario.objects.create(username="root2@acme-oc.test", email="root2@acme-oc.test", is_superuser=True)
        resp = self._client(root).post(f"{ORDENES_URL}{self.oc.pk}/aceptar/", {}, format="json")
        self.assertEqual(resp.status_code, 404)

    # --- flujos legítimos --------------------------------------------------------

    def test_moneda_global_o_propia_se_acepta(self):
        client = self._client(self.usuario)
        for moneda in (self.moneda_global, self.a["moneda"]):
            resp = client.put(
                f"{ORDENES_URL}{self.oc.pk}/", {"orden_compra": {"moneda": moneda.pk, "tipo_cambio": "17.50"}}, format="json"
            )
            self.assertEqual(resp.status_code, 200, resp.content)
            self.oc.refresh_from_db()
            self.assertEqual(self.oc.moneda_id, moneda.pk)

    def test_crear_editar_y_aceptar_legitimos_siguen_funcionando(self):
        client = self._client(self.usuario)
        crea = client.post(
            f"{ORDENES_URL}onboarding/",
            {"orden_compra": {"proveedor": self.a["proveedor"].pk, "tipo_cambio": "17.50",
                              "almacen": self.a["almacen"].pk},
             "detalle": [self._linea(self.a["producto"], 4)]},
            format="json",
        )
        self.assertEqual(crea.status_code, 200, crea.content)
        oc = OrdenCompra.objects.get(pk=crea.json()["orden_compra"]["id"])
        self.assertEqual(
            (oc.empresa_id, oc.sucursal_id, oc.proveedor_id, oc.moneda_id),
            (self.a["empresa"].pk, self.a["sucursal"].pk, self.a["proveedor"].pk, self.a["moneda"].pk),
        )

        edita = client.post(
            f"{ORDENES_URL}onboarding/",
            {"orden_compra_id": oc.pk, "orden_compra": {"referencia": "R-1"},
             "detalle": [self._linea(self.a["producto"], 6)]},
            format="json",
        )
        self.assertEqual(edita.status_code, 200, edita.content)
        put = client.put(
            f"{ORDENES_URL}{oc.pk}/",
            {"orden_compra": {"sucursal": self.a["sucursal"].pk, "proveedor": self.a["proveedor"].pk},
             "detalle": [self._linea(self.a["producto"], 7)]},
            format="json",
        )
        self.assertEqual(put.status_code, 200, put.content)
        self.assertEqual(
            list(OrdenCompraDetalle.objects.filter(orden_compra=oc).values_list("producto_id", "cantidad")),
            [(self.a["producto"].pk, 7)],
        )

        acepta = client.post(f"{ORDENES_URL}{oc.pk}/aceptar/", {"proveedor": self.a["proveedor"].pk}, format="json")
        self.assertEqual(acepta.status_code, 200, acepta.content)
        oc.refresh_from_db()
        self.assertEqual(oc.estatus, OrdenCompra.EstatusOrdenCompra.AUTORIZADA)
        self.assertIsNotNone(oc.folio)


Estatus = OrdenCompra.EstatusOrdenCompra


class OrdenCompraCancelacionTests(TestCase):
    """``POST ordenes/{id}/cancelar/``, la terminalidad de CANCELADA y el DELETE.

    Cancelar anula la OC ante el proveedor y la deja visible; el DELETE es la
    baja de una OC capturada por error. SQLite ignora ``select_for_update``: la
    relectura bajo el lock se ejerce con un ``get_object`` obsoleto simulado, no
    con dos transacciones reales.
    """

    MOTIVO_REQUERIDO = {"motivo_cancelacion": "El motivo de cancelación es requerido."}
    NO_CANCELABLE = {"estatus": "La orden ya no puede cancelarse."}

    @classmethod
    def setUpTestData(cls):
        regimen = SatRegimenFiscal.objects.create(codigo="601", descripcion="General de Ley")
        forma = SatFormaPago.objects.create(codigo="03", descripcion="Transferencia")
        metodo = SatMetodoPago.objects.create(codigo="PUE", descripcion="Pago en una sola exhibición")
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")

        def tenant(codigo):
            empresa = Empresa.objects.create(codigo=codigo, razon_social=f"{codigo} SA")
            sucursal = Sucursal.objects.create(empresa=empresa, codigo=codigo[:3].upper(), nombre=codigo)
            proveedor = Proveedor.objects.create(
                empresa=empresa, nombre=f"Proveedor {codigo}", moneda=cls.moneda, sat_regimen_fiscal=regimen,
                sat_forma_pago=forma, sat_metodo_pago=metodo, codigo=f"PROV-{codigo}", razon_social="Prov SA",
                telefono="8100000000", contacto_principal="Contacto", rfc="XAXX010101000", email=f"p@{codigo}.test",
            )
            almacen = Almacen.objects.create(empresa=empresa, sucursal=sucursal, codigo="ALM", nombre="Almacen")
            producto = Producto.objects.create(tipo=_tipo_producto(), empresa=empresa, nombre=f"Insumo {codigo}")
            usuario = Usuario.objects.create(
                username=f"u@{codigo}.test", email=f"u@{codigo}.test", empresa=empresa, sucursal_default=sucursal,
            )
            # #1408: los códigos que hoy exigen las vistas (alta, edición, baja, autorizar/
            # cancelar la OC y recibirla).
            _conceder(usuario, "A-COMPRAS-OC", "C-COMPRAS-OC", "E-COMPRAS-OC", "D-COMPRAS-OC",
                      "R-WMS-RECEPCIONES", "C-WMS-RECEPCIONES")
            return {
                "empresa": empresa, "sucursal": sucursal, "proveedor": proveedor,
                "almacen": almacen, "producto": producto, "usuario": usuario,
            }

        cls.a = tenant("acme-cx")
        cls.b = tenant("globex-cx")
        SerieFolio.objects.create(
            empresa=cls.a["empresa"], sucursal=cls.a["sucursal"], tipo_documento="RECEPCION", serie="RC",
        )
        # #1408: el alta de OC exige serie activa en la sucursal.
        SerieFolio.objects.create(
            empresa=cls.a["empresa"], sucursal=cls.a["sucursal"], tipo_documento="ORDEN_COMPRA", serie="OC",
        )
        cls.sin_empresa = Usuario.objects.create(username="n@nowhere-cx.test", email="n@nowhere-cx.test")
        # Sin empresa activa no hay códigos (#1510): en recepciones la regla #511 (sin
        # empresa, lista vacía y sin 400) la prueba un superusuario sin empresa.
        cls.su_sin_empresa = Usuario.objects.create(
            username="su@nowhere-cx.test", email="su@nowhere-cx.test", is_superuser=True,
        )

    # --- helpers ---------------------------------------------------------------

    def _client(self, user=None):
        client = APIClient()
        client.force_authenticate(user=user or self.a["usuario"])
        return client

    def _oc(self, estatus, motivo=None):
        oc = OrdenCompra.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], proveedor=self.a["proveedor"],
            moneda=self.moneda, usuario=self.a["usuario"], fecha_oc=timezone.now().date(),
            estatus=estatus, motivo_cancelacion=motivo,
        )
        OrdenCompraDetalle.objects.create(
            orden_compra=oc, producto=self.a["producto"], sucursal=self.a["sucursal"], cantidad=10,
        )
        return oc

    def _lista_para_autorizar(self, oc):
        """Autorizar exige precio mayor a 0 y almacén destino (#1853, EC-796)."""
        OrdenCompra.objects.filter(pk=oc.pk).update(almacen=self.a["almacen"])
        OrdenCompraDetalle.objects.filter(orden_compra=oc).update(precio=10)
        return oc

    def _recepcion(self, oc, estatus=Recepcion.EstatusRecepcion.RECIBIDA, activo=True):
        return Recepcion.objects.create(
            orden_compra=oc, empresa=self.a["empresa"], sucursal=self.a["sucursal"],
            proveedor=self.a["proveedor"], almacen=self.a["almacen"], usuario=self.a["usuario"],
            folio=f"RC-CX-{Recepcion.objects.count() + 1}", fecha_recepcion=timezone.now(),
            estatus=estatus, activo=activo,
        )

    def _factura(self, oc, estatus, activo=True, recepcion=None):
        # ``FacturaProveedor.recepcion`` es NOT NULL; por omisión se cuelga de
        # una recepción cancelada para que solo la factura pueda bloquear.
        if recepcion is None:
            recepcion = self._recepcion(oc, estatus=Recepcion.EstatusRecepcion.CANCELADA)
        return FacturaProveedor.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], proveedor=self.a["proveedor"],
            oc=oc, recepcion=recepcion, moneda=self.moneda, estatus=estatus, activo=activo,
        )

    def _cancelar(self, oc, motivo="Proveedor sin stock", user=None, **extra):
        body = {} if motivo is None else {"motivo_cancelacion": motivo}
        return self._client(user).post(f"{ORDENES_URL}{oc.pk}/cancelar/", body, format="json", **extra)

    def _estado(self, oc):
        oc = OrdenCompra.objects.get(pk=oc.pk)
        return (oc.estatus, oc.motivo_cancelacion, oc.activo)

    def _eventos(self, oc, accion):
        return AuditoriaEvento.objects.filter(
            modulo="compras", accion=accion, tabla="ordenes_compra", id_registro=str(oc.pk),
        )

    def _assert_rechazo(self, resp, esperado, oc, antes, status_code=400):
        self.assertEqual(resp.status_code, status_code, resp.content)
        if esperado is not None:
            self.assertEqual(resp.json(), esperado)
        self.assertEqual(self._estado(oc), antes)
        self.assertFalse(AuditoriaEvento.objects.filter(modulo="compras").exists())

    # --- cancelar una recepción (#1307) -----------------------------------------

    def _cancelar_recepcion(self, rc, motivo="Captura duplicada", user=None):
        return self._client(user).post(f"{RECEPCIONES_URL}{rc.pk}/cancelar/", {"motivo": motivo}, format="json")

    def test_cancelar_recepcion_en_calidad_reabre_la_oc_y_deja_cancelarla(self):
        admin = Usuario.objects.create(username="adm@acme-cx.test", email="adm@acme-cx.test",
                                       empresa=self.a["empresa"], is_admin_empresa=True)
        oc = self._oc(Estatus.PARCIALMENTE_RECIBIDA)
        rc = self._recepcion(oc, estatus=Recepcion.EstatusRecepcion.EN_CALIDAD)
        RecepcionDetalle.objects.create(recepcion=rc, orden_compra_detalle=oc.ordencompradetalle_set.get(),
                                        producto=self.a["producto"], cantidad_recibida=4)
        self.assertEqual(self._cancelar(oc).status_code, 400)  # con recepción viva
        r = self._cancelar_recepcion(rc, user=admin)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(Recepcion.objects.get(pk=rc.pk).estatus, Recepcion.EstatusRecepcion.CANCELADA)
        self.assertEqual(OrdenCompra.objects.get(pk=oc.pk).estatus, Estatus.AUTORIZADA)
        self.assertEqual(self._cancelar(oc).status_code, 200)

    def test_cancelar_recepcion_despues_de_calidad_o_ajena_no_procede(self):
        admin = Usuario.objects.create(username="adm2@acme-cx.test", email="adm2@acme-cx.test",
                                       empresa=self.a["empresa"], is_admin_empresa=True)
        oc = self._oc(Estatus.RECIBIDA)
        for estatus in (Recepcion.EstatusRecepcion.CERRADA, Recepcion.EstatusRecepcion.RECIBIDA):
            with self.subTest(estatus=estatus):
                rc = self._recepcion(oc, estatus=estatus)
                r = self._cancelar_recepcion(rc, user=admin)
                self.assertEqual(r.status_code, 400, r.content)
                self.assertIn("estatus", r.json())
                self.assertEqual(Recepcion.objects.get(pk=rc.pk).estatus, estatus)
        rc = self._recepcion(oc, estatus=Recepcion.EstatusRecepcion.EN_CALIDAD)
        self._factura(oc, FacturaProveedor.FacturaProveedorStatus.BORRADOR, recepcion=rc)
        r = self._cancelar_recepcion(rc, user=admin)
        self.assertEqual(r.status_code, 400, r.content)  # factura de OC: no es de maquila
        self.assertIn("facturas_proveedores", r.json())
        ajeno = Usuario.objects.create(username="adm@globex-cx.test", email="adm@globex-cx.test",
                                       empresa=self.b["empresa"], is_admin_empresa=True)
        self.assertEqual(self._cancelar_recepcion(rc, user=ajeno).status_code, 404)
        self.assertFalse(AuditoriaEvento.objects.filter(tabla="recepciones").exists())

    # --- cancelar: caminos permitidos ------------------------------------------

    def test_cancela_desde_cada_estatus_permitido(self):
        for estatus in (Estatus.BORRADOR, Estatus.POR_AUTORIZAR, Estatus.AUTORIZADA):
            with self.subTest(estatus=estatus):
                oc = self._oc(estatus)
                resp = self._cancelar(oc, "  Proveedor sin stock  ")
                self.assertEqual(resp.status_code, 200, resp.content)
                self.assertEqual(self._estado(oc), (Estatus.CANCELADA, "Proveedor sin stock", True))
                body = resp.json()
                self.assertEqual((body["id"], body["estatus"]), (oc.pk, Estatus.CANCELADA))
                self.assertEqual(body["estatus_label"], "Cancelada")
                self.assertEqual(body["motivo_cancelacion"], "Proveedor sin stock")
                # Misma forma que el retrieve.
                for campo in ("detalles", "recepciones", "pedido_vinculado", "documentos"):
                    self.assertIn(campo, body)

    def test_cancelar_escribe_evento_de_auditoria(self):
        oc = self._oc(Estatus.AUTORIZADA)
        resp = self._cancelar(oc)
        self.assertEqual(resp.status_code, 200, resp.content)
        evento = self._eventos(oc, "CANCELAR").get()
        self.assertEqual((evento.empresa_id, evento.usuario_id), (self.a["empresa"].pk, self.a["usuario"].pk))
        self.assertEqual(evento.antes_json, {"estatus": Estatus.AUTORIZADA, "motivo_cancelacion": None})
        self.assertEqual(
            evento.despues_json, {"estatus": Estatus.CANCELADA, "motivo_cancelacion": "Proveedor sin stock"},
        )

    # ``AuditoriaEvento.ip`` es ``inet`` en Postgres; SQLite no reproduce el
    # fallo del cast, así que se afirma el valor guardado. ``IS_VERCEL`` hace que
    # ``get_client_ip`` lea el ``X-Forwarded-For``, como en producción.
    @override_settings(IS_VERCEL=True)
    def test_auditoria_guarda_solo_ips_validas(self):
        casos = (
            ({"HTTP_X_FORWARDED_FOR": "1.2.3.4, 10.0.0.1"}, "1.2.3.4"),
            ({"HTTP_X_FORWARDED_FOR": "foo"}, None),
            ({"REMOTE_ADDR": ""}, None),
        )
        for extra, esperado in casos:
            with self.subTest(extra=extra):
                oc = self._oc(Estatus.AUTORIZADA)
                self.assertEqual(self._cancelar(oc, **extra).status_code, 200)
                self.assertEqual(self._eventos(oc, "CANCELAR").get().ip, esperado)

                oc = self._oc(Estatus.BORRADOR)
                self.assertEqual(self._client().delete(f"{ORDENES_URL}{oc.pk}/", **extra).status_code, 204)
                self.assertEqual(self._eventos(oc, "DELETE").get().ip, esperado)

    # ``test_auditoria_de_la_recepcion_guarda_solo_ips_validas`` se quitó de
    # aquí: recepciones/onboarding/ ya no crea AuditoriaEvento (ni toca
    # Existencia) — eso vive ahora en CalidadInspeccionViewSet, que reusa la
    # misma validación de IP (``_ip_auditoria``) pero no tiene cobertura
    # propia todavía. Gap conocido, no se inventó un fixture de Empleado sin
    # poder correrlo.

    def test_oc_cancelada_sigue_visible_en_list_y_detail(self):
        oc = self._oc(Estatus.AUTORIZADA)
        self.assertEqual(self._cancelar(oc).status_code, 200)
        client = self._client()

        listado = client.get(ORDENES_URL)
        self.assertEqual(listado.status_code, 200)
        fila = next(row for row in listado.json() if row["id"] == oc.pk)
        self.assertEqual((fila["estatus"], fila["motivo_cancelacion"], fila["activo"]),
                         (Estatus.CANCELADA, "Proveedor sin stock", True))

        detalle = client.get(f"{ORDENES_URL}{oc.pk}/")
        self.assertEqual(detalle.status_code, 200)
        self.assertEqual(detalle.json()["motivo_cancelacion"], "Proveedor sin stock")

    def test_recepcion_cancelada_o_dada_de_baja_no_bloquea(self):
        oc = self._oc(Estatus.AUTORIZADA)
        self._recepcion(oc, estatus=Recepcion.EstatusRecepcion.CANCELADA)
        self._recepcion(oc, activo=False)
        self.assertEqual(self._cancelar(oc).status_code, 200)

    def test_factura_cancelada_no_bloquea(self):
        oc = self._oc(Estatus.AUTORIZADA)
        self._factura(oc, FacturaProveedor.FacturaProveedorStatus.CANCELADA)
        self.assertEqual(self._cancelar(oc).status_code, 200)

    # --- cancelar: rechazos ------------------------------------------------------

    def test_rechaza_estatus_4_5_y_6(self):
        for estatus in (Estatus.PARCIALMENTE_RECIBIDA, Estatus.RECIBIDA, Estatus.CANCELADA):
            with self.subTest(estatus=estatus):
                # Re-cancelar no pisa el motivo original.
                oc = self._oc(estatus, motivo="original" if estatus == Estatus.CANCELADA else None)
                antes = self._estado(oc)
                self._assert_rechazo(self._cancelar(oc), self.NO_CANCELABLE, oc, antes)

    def test_rechaza_con_recepcion_activa_aunque_el_estatus_lo_permita(self):
        for estatus in (Estatus.AUTORIZADA, Estatus.POR_AUTORIZAR):
            with self.subTest(estatus=estatus):
                oc = self._oc(estatus)
                self._recepcion(oc, estatus=Recepcion.EstatusRecepcion.BORRADOR)
                antes = self._estado(oc)
                resp = self._cancelar(oc)
                self._assert_rechazo(
                    resp, {"recepciones": "La orden tiene recepciones registradas y no puede cancelarse."}, oc, antes,
                )

    def test_rechaza_con_factura_viva_aunque_el_estatus_lo_permita(self):
        casos = (
            (FacturaProveedor.FacturaProveedorStatus.BORRADOR, True),
            (FacturaProveedor.FacturaProveedorStatus.REGISTRADA, True),
            # Dar de baja la factura no cancela la CxP que generó al registrarse.
            (FacturaProveedor.FacturaProveedorStatus.REGISTRADA, False),
        )
        for estatus_factura, activo in casos:
            with self.subTest(estatus_factura=estatus_factura, activo=activo):
                oc = self._oc(Estatus.AUTORIZADA)
                self._factura(oc, estatus_factura, activo=activo)
                antes = self._estado(oc)
                resp = self._cancelar(oc)
                self._assert_rechazo(
                    resp,
                    {"facturas_proveedores": "La orden tiene facturas de proveedor sin cancelar y no puede cancelarse."},
                    oc,
                    antes,
                )

    def test_motivo_faltante_o_vacio_es_400(self):
        oc = self._oc(Estatus.AUTORIZADA)
        antes = self._estado(oc)
        for motivo in (None, "", "   ", 123):
            with self.subTest(motivo=motivo):
                self._assert_rechazo(self._cancelar(oc, motivo), self.MOTIVO_REQUERIDO, oc, antes)

    def test_oc_de_otra_empresa_o_usuario_sin_empresa_es_404(self):
        oc = self._oc(Estatus.AUTORIZADA)
        antes = self._estado(oc)
        for user in (self.b["usuario"], self.sin_empresa):
            with self.subTest(user=user.email):
                self._assert_rechazo(self._cancelar(oc, user=user), None, oc, antes, status_code=404)

    def test_oc_dada_de_baja_es_404(self):
        oc = self._oc(Estatus.POR_AUTORIZAR)
        OrdenCompra.objects.filter(pk=oc.pk).update(activo=False)
        self._assert_rechazo(self._cancelar(oc), None, oc, self._estado(oc), status_code=404)

    def test_cancelar_relee_el_estatus_bajo_el_lock(self):
        # ``get_object`` devuelve la OC como estaba antes de que una recepción
        # concurrente la pasara a RECIBIDA; la decisión debe usar la fila actual.
        oc = self._oc(Estatus.AUTORIZADA)
        obsoleta = copy.copy(OrdenCompra.objects.get(pk=oc.pk))
        OrdenCompra.objects.filter(pk=oc.pk).update(estatus=Estatus.RECIBIDA)
        antes = self._estado(oc)
        with mock.patch.object(OrdenCompraViewSet, "get_object", return_value=obsoleta):
            resp = self._cancelar(oc)
        self._assert_rechazo(resp, self.NO_CANCELABLE, oc, antes)

    # --- CANCELADA es terminal ---------------------------------------------------

    def test_put_rechaza_oc_cancelada(self):
        oc = self._oc(Estatus.CANCELADA, motivo="original")
        antes = self._estado(oc)
        resp = self._client().put(f"{ORDENES_URL}{oc.pk}/", {"orden_compra": {"referencia": "R-1"}}, format="json")
        self._assert_rechazo(resp, {"estatus": "La orden está cancelada y no puede modificarse."}, oc, antes)

    def test_onboarding_edicion_rechaza_oc_cancelada(self):
        oc = self._oc(Estatus.CANCELADA, motivo="original")
        antes = self._estado(oc)
        resp = self._client().post(
            f"{ORDENES_URL}onboarding/", {"orden_compra_id": oc.pk, "orden_compra": {"referencia": "R-1"}},
            format="json",
        )
        self._assert_rechazo(resp, {"estatus": "La orden ya no puede editarse."}, oc, antes)

    def test_aceptar_rechaza_oc_cancelada(self):
        oc = self._oc(Estatus.CANCELADA, motivo="original")
        antes = self._estado(oc)
        resp = self._client().post(f"{ORDENES_URL}{oc.pk}/aceptar/", {}, format="json")
        self._assert_rechazo(resp, {"estatus": "La orden ya no puede aceptarse."}, oc, antes)

    def test_aceptar_relee_el_estatus_bajo_el_lock(self):
        # Antes el estatus se leía de ``get_object`` fuera del lock: una OC
        # cancelada entre esa lectura y el ``select_for_update`` se aceptaba.
        oc = self._oc(Estatus.POR_AUTORIZAR)
        obsoleta = copy.copy(OrdenCompra.objects.get(pk=oc.pk))
        OrdenCompra.objects.filter(pk=oc.pk).update(estatus=Estatus.CANCELADA, motivo_cancelacion="concurrente")
        antes = self._estado(oc)
        with mock.patch.object(OrdenCompraViewSet, "get_object", return_value=obsoleta):
            resp = self._client().post(f"{ORDENES_URL}{oc.pk}/aceptar/", {}, format="json")
        self._assert_rechazo(resp, {"estatus": "La orden ya no puede aceptarse."}, oc, antes)

    def test_aceptar_avisa_a_almacen_y_produccion(self):
        """#1317: la OC autorizada avisa a Almacén (WMS) al confirmar; con
        pre-orden, Producción recibe ``pre_orden_oc_autorizada`` (``AVISOS``)."""
        from produccion.services.pre_orden_service import AVISOS

        admin = Usuario.objects.create(username="acep@acme-cx.test", email="acep@acme-cx.test",
                                       empresa=self.a["empresa"], is_admin_empresa=True)
        oc = self._lista_para_autorizar(self._oc(Estatus.POR_AUTORIZAR))
        with mock.patch("notificaciones.services.notificacion_service.crear_notificacion_por_rol") as avisar:
            with self.captureOnCommitCallbacks(execute=True):
                resp = self._client(admin).post(
                    f"{ORDENES_URL}{oc.pk}/aceptar/", {"proveedor": self.a["proveedor"].pk}, format="json",
                )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(avisar.call_count, 1)
        kwargs = avisar.call_args.kwargs
        self.assertEqual((kwargs["tipo"], kwargs["clave_departamento"]), ("oc_autorizada", "WMS"))
        self.assertEqual(kwargs["data"]["orden_compra_id"], oc.pk)
        self.assertIn("oc_autorizada", AVISOS)

    def test_aceptar_sin_renglones_sigue_rechazandose(self):
        oc = self._oc(Estatus.POR_AUTORIZAR)
        OrdenCompraDetalle.objects.filter(orden_compra=oc).delete()
        antes = self._estado(oc)
        resp = self._client().post(f"{ORDENES_URL}{oc.pk}/aceptar/", {}, format="json")
        self._assert_rechazo(resp, {"detalle": "Agrega al menos un producto antes de aceptar."}, oc, antes)

    def test_aceptar_sin_contabilidad_no_devuelve_importes(self):
        """#1332: ``aceptar/`` filtra importes por rol, como ``retrieve``/``cancelar``."""
        oc = self._lista_para_autorizar(self._oc(Estatus.POR_AUTORIZAR))
        OrdenCompra.objects.filter(pk=oc.pk).update(folio="OC-CX-1")
        resp = self._client().post(f"{ORDENES_URL}{oc.pk}/aceptar/", {}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()["orden_compra"]
        self.assertEqual(data["estatus"], Estatus.AUTORIZADA)
        for campo in ("subtotal", "impuestos", "total", "gran_total"):
            self.assertNotIn(campo, data)

    # --- aceptar exige precio, almacén y tipo de cambio (#1853, verificación 11 dic) --

    def _folio_actual_oc(self):
        return SerieFolio.objects.get(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], tipo_documento="ORDEN_COMPRA",
        ).folio_actual

    def _assert_no_autoriza(self, oc, esperado):
        antes, folio_serie = self._estado(oc), self._folio_actual_oc()
        resp = self._client().post(f"{ORDENES_URL}{oc.pk}/aceptar/", {}, format="json")
        self._assert_rechazo(resp, esperado, oc, antes)
        # El 400 va antes de asignar folio: ni la OC ni la serie avanzan.
        self.assertIsNone(OrdenCompra.objects.get(pk=oc.pk).folio)
        self.assertEqual(self._folio_actual_oc(), folio_serie)

    def test_aceptar_exige_precio_en_todos_los_renglones(self):
        """OC-00025-2026 se autorizó con precios en $0: la mercancía entraba sin costo."""
        oc = self._lista_para_autorizar(self._oc(Estatus.POR_AUTORIZAR))
        OrdenCompraDetalle.objects.filter(orden_compra=oc).update(precio=0)
        # Se nombra por la descripción del renglón si la tiene; si no, por el producto.
        OrdenCompraDetalle.objects.create(
            orden_compra=oc, producto=self.a["producto"], descripcion="Tela azul", sucursal=self.a["sucursal"],
            cantidad=2, precio=0,
        )
        OrdenCompraDetalle.objects.create(
            orden_compra=oc, producto=self.a["producto"], sucursal=self.a["sucursal"], cantidad=1, precio=5,
        )
        self._assert_no_autoriza(oc, {"detalle": (
            "Captura el precio (mayor a 0) de todos los productos antes de autorizar: Insumo acme-cx, Tela azul.")})

        OrdenCompraDetalle.objects.filter(orden_compra=oc).update(precio=10)
        resp = self._client().post(f"{ORDENES_URL}{oc.pk}/aceptar/", {}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(OrdenCompra.objects.get(pk=oc.pk).estatus, Estatus.AUTORIZADA)

    def test_aceptar_exige_almacen_destino(self):
        oc = self._lista_para_autorizar(self._oc(Estatus.POR_AUTORIZAR))
        OrdenCompra.objects.filter(pk=oc.pk).update(almacen=None)
        self._assert_no_autoriza(oc, {"almacen": "Asigna el almacén destino antes de autorizar la orden."})

    def test_sin_renglones_sigue_siendo_el_primer_error(self):
        """El conteo de renglones reemplazó al ``exists()`` en el mismo lugar: sin renglones
        ni proveedor, el error sigue siendo el de renglones."""
        oc = self._oc(Estatus.POR_AUTORIZAR)
        OrdenCompraDetalle.objects.filter(orden_compra=oc).delete()
        OrdenCompra.objects.filter(pk=oc.pk).update(proveedor=None)
        self._assert_no_autoriza(oc, {"detalle": "Agrega al menos un producto antes de aceptar."})

    def test_aceptar_en_moneda_extranjera_exige_tipo_cambio(self):
        """Una OC en USD sin tipo de cambio (vieja o de necesidades) no se autoriza: el
        tipo de cambio convierte su precio al costo en pesos del inventario (#809)."""
        usd = Moneda.objects.create(codigo_iso="USD", nombre="Dólar")
        oc = self._lista_para_autorizar(self._oc(Estatus.POR_AUTORIZAR))
        OrdenCompra.objects.filter(pk=oc.pk).update(moneda=usd, tipo_cambio=None)
        self._assert_no_autoriza(oc, {"tipo_cambio": "La orden está en USD: captura el tipo de cambio (pesos por USD)."})

        OrdenCompra.objects.filter(pk=oc.pk).update(tipo_cambio="17.25")
        resp = self._client().post(f"{ORDENES_URL}{oc.pk}/aceptar/", {}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        oc.refresh_from_db()
        self.assertEqual((oc.estatus, oc.tipo_cambio), (Estatus.AUTORIZADA, Decimal("17.25")))
        self.assertTrue(oc.folio)

    def test_recepcion_rechaza_oc_cancelada_y_no_la_ofrece(self):
        oc = self._oc(Estatus.CANCELADA, motivo="original")
        detalle = OrdenCompraDetalle.objects.get(orden_compra=oc)
        antes = self._estado(oc)
        client = self._client()
        resp = client.post(
            RECEPCION_ONBOARDING_URL,
            {
                "recepcion": {"orden_compra": oc.pk, "almacen": self.a["almacen"].pk, "serie_codigo": "RC"},
                "detalle": [{"orden_compra_detalle": detalle.pk, "cantidad_recibida": "1"}],
            },
            format="json",
        )
        # Forma de DRF, lista por llave (#1189, #1296).
        self._assert_rechazo(resp, {"estatus": ["La orden de compra no está disponible para recepción."]}, oc, antes)
        self.assertFalse(Recepcion.objects.filter(orden_compra=oc).exists())

        ofrecidas = client.get(RECEPCION_ONBOARDING_URL).json()["busqueda"]["ordenes_compra"]
        self.assertNotIn(oc.pk, [row["id"] for row in ofrecidas])

    def test_recepcion_ofrece_y_filtra_por_tipo_compra(self):
        mp = self._oc(Estatus.AUTORIZADA)
        pt = self._oc(Estatus.AUTORIZADA)
        OrdenCompra.objects.filter(pk=pt.pk).update(tipo_compra=OrdenCompra.TipoCompra.PRODUCTO_TERMINADO)
        client = self._client()

        def ofrecidas(**params):
            resp = client.get(RECEPCION_ONBOARDING_URL, params)
            self.assertEqual(resp.status_code, 200)
            return {r["id"]: r["tipo_compra"] for r in resp.json()["busqueda"]["ordenes_compra"]}

        self.assertEqual(ofrecidas(), {mp.pk: "MP", pt.pk: "PT"})
        self.assertEqual(ofrecidas(tipo_compra="PT"), {pt.pk: "PT"})
        self.assertEqual(ofrecidas(tipo_compra="mp"), {mp.pk: "MP"})
        self.assertEqual(client.get(RECEPCION_ONBOARDING_URL, {"tipo_compra": "XX"}).status_code, 400)

    def test_onboarding_get_descuenta_lo_rechazado_por_calidad_del_recibido(self):
        """#511: el GET calcula el pendiente con la misma regla que el POST."""
        oc = self._oc(Estatus.AUTORIZADA)
        linea = OrdenCompraDetalle.objects.get(orden_compra=oc)
        recepcion = self._recepcion(oc)
        rd = RecepcionDetalle.objects.create(
            recepcion=recepcion, orden_compra_detalle=linea, producto=self.a["producto"],
            cantidad_recibida=linea.cantidad,
        )
        empresa, sucursal = self.a["empresa"], self.a["sucursal"]
        departamento = Departamento.objects.create(empresa=empresa, sucursal=sucursal, codigo="CAL", nombre="Calidad")
        inspector = Empleado.objects.create(
            empresa=empresa, sucursal=sucursal, departamento=departamento,
            puesto=Puesto.objects.create(empresa=empresa, nombre="Inspector"),
            numero_empleado="EMP-9", nombre="Ana", apellido_paterno="Lopez", fecha_ingreso=timezone.localdate(),
        )
        inspeccion = CalidadInspeccion.objects.create(
            recepcion=recepcion, inspector=inspector, fecha=timezone.localdate(), estado="rechazada",
        )
        CalidadInspeccionDetalle.objects.create(
            calidad_inspeccion=inspeccion, recepcion_detalle=rd, cantidad_inspeccionada=linea.cantidad,
            cantidad_aprobada=linea.cantidad - 1, cantidad_rechazada=1, resultado="rechazo", motivo_rechazo="x",
        )

        resp = self._client().get(RECEPCION_ONBOARDING_URL)

        fila = next(r for r in resp.json()["busqueda"]["ordenes_compra"] if r["id"] == oc.pk)
        renglon = fila["detalle"][0]
        self.assertEqual(Decimal(renglon["cantidad_pendiente"]), Decimal(1))
        self.assertEqual(Decimal(renglon["cantidad_recibida"]), Decimal(linea.cantidad) - 1)

    def test_onboarding_get_orden_compra_id_trae_solo_esa_orden(self):
        a = self._oc(Estatus.AUTORIZADA)
        self._oc(Estatus.AUTORIZADA)
        client = self._client()

        resp = client.get(RECEPCION_ONBOARDING_URL, {"orden_compra_id": a.pk})

        self.assertEqual([r["id"] for r in resp.json()["busqueda"]["ordenes_compra"]], [a.pk])
        self.assertEqual(client.get(RECEPCION_ONBOARDING_URL, {"orden_compra_id": "x"}).status_code, 400)

    def test_onboarding_get_no_ofrece_oc_sin_proveedor(self):
        """#1643: el POST siempre rechaza una OC sin proveedor; el GET no la ofrece
        (ni en la lista, ni por id, ni en ``?vista=lista``)."""
        con = self._oc(Estatus.AUTORIZADA)
        sin = self._oc(Estatus.AUTORIZADA)
        OrdenCompra.objects.filter(pk=sin.pk).update(proveedor=None)
        client = self._client()

        for params in ({}, {"vista": "lista"}):
            resp = client.get(RECEPCION_ONBOARDING_URL, params)
            self.assertEqual(resp.status_code, 200, resp.content)
            self.assertEqual([r["id"] for r in resp.json()["busqueda"]["ordenes_compra"]], [con.pk], params)
        resp = client.get(RECEPCION_ONBOARDING_URL, {"orden_compra_id": sin.pk})
        self.assertEqual(resp.json()["busqueda"]["ordenes_compra"], [])

    def test_tipo_compra_es_filtro_del_listado_y_no_del_detalle(self):
        oc = self._oc(Estatus.AUTORIZADA)
        recepcion = self._recepcion(oc)
        client = self._client()

        # Retrieve: el query param no cambia la respuesta.
        for valor in ("XX", "PT"):
            resp = client.get(f"{RECEPCIONES_URL}{recepcion.pk}/", {"tipo_compra": valor})
            self.assertEqual(resp.status_code, 200, resp.content)
        # Listado: filtra y valida.
        self.assertEqual(client.get(RECEPCIONES_URL, {"tipo_compra": "XX"}).status_code, 400)
        # Sin empresa: 403 sin códigos (#1510); el superusuario sin empresa, 200 vacío
        # aunque el valor sea inválido (#511).
        c = APIClient()
        c.force_authenticate(user=self.sin_empresa)
        self.assertEqual(c.get(RECEPCIONES_URL, {"tipo_compra": "XX"}).status_code, 403)
        c.force_authenticate(user=self.su_sin_empresa)
        resp = c.get(RECEPCIONES_URL, {"tipo_compra": "XX"})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json(), [])

    # --- PUT con recepciones o facturas reales ------------------------------------

    def _put_reemplaza_renglones(self, oc):
        return self._client().put(
            f"{ORDENES_URL}{oc.pk}/",
            {"detalle": [{"producto": self.a["producto"].pk, "cantidad": 5, "precio": "1.00"}]},
            format="json",
        )

    def test_put_rechaza_oc_con_recepcion_aunque_el_estatus_lo_permita(self):
        # El estatus dice AUTORIZADA (p. ej. regresado desde el admin), pero la
        # recepción existe: reemplazar renglones borraría su detalle en cascada.
        oc = self._oc(Estatus.AUTORIZADA)
        linea = OrdenCompraDetalle.objects.get(orden_compra=oc)
        recepcion = self._recepcion(oc, estatus=Recepcion.EstatusRecepcion.CANCELADA)
        rd = RecepcionDetalle.objects.create(
            recepcion=recepcion, orden_compra_detalle=linea, producto=self.a["producto"], cantidad_recibida=2,
        )
        antes = self._estado(oc)
        resp = self._put_reemplaza_renglones(oc)
        self._assert_rechazo(
            resp, {"recepciones": "La orden tiene recepciones registradas y no puede modificarse."}, oc, antes,
        )
        self.assertTrue(OrdenCompraDetalle.objects.filter(pk=linea.pk).exists())
        self.assertTrue(RecepcionDetalle.objects.filter(pk=rd.pk).exists())

    def test_put_rechaza_oc_con_factura_aunque_el_estatus_lo_permita(self):
        # La factura se cuelga de la recepción de otra OC para que solo ella bloquee.
        otra = self._oc(Estatus.AUTORIZADA)
        oc = self._oc(Estatus.AUTORIZADA)
        linea = OrdenCompraDetalle.objects.get(orden_compra=oc)
        recepcion_otra = self._recepcion(otra)
        rd = RecepcionDetalle.objects.create(
            recepcion=recepcion_otra, orden_compra_detalle=OrdenCompraDetalle.objects.get(orden_compra=otra),
            producto=self.a["producto"], cantidad_recibida=1,
        )
        factura = self._factura(oc, FacturaProveedor.FacturaProveedorStatus.CANCELADA, recepcion=recepcion_otra)
        fd = FacturaProveedorDetalle.objects.create(
            factura_proveedor=factura, oc_detalle=linea, recepcion_detalle=rd, producto=self.a["producto"],
        )
        antes = self._estado(oc)
        resp = self._put_reemplaza_renglones(oc)
        self._assert_rechazo(
            resp, {"facturas_proveedores": "La orden tiene facturas de proveedor y no puede modificarse."}, oc, antes,
        )
        self.assertTrue(OrdenCompraDetalle.objects.filter(pk=linea.pk).exists())
        self.assertTrue(FacturaProveedorDetalle.objects.filter(pk=fd.pk).exists())

    # --- motivo_cancelacion no es escribible ---------------------------------------

    def test_motivo_no_se_escribe_por_put_ni_onboarding(self):
        client = self._client()
        oc = self._oc(Estatus.POR_AUTORIZAR)

        put = client.put(
            f"{ORDENES_URL}{oc.pk}/",
            {"orden_compra": {"referencia": "R-1", "motivo_cancelacion": "x"}, "motivo_cancelacion": "y"},
            format="json",
        )
        self.assertEqual(put.status_code, 200, put.content)
        edita = client.post(
            f"{ORDENES_URL}onboarding/",
            {"orden_compra_id": oc.pk, "orden_compra": {"referencia": "R-2", "motivo_cancelacion": "x"},
             "motivo_cancelacion": "y"},
            format="json",
        )
        self.assertEqual(edita.status_code, 200, edita.content)
        oc.refresh_from_db()
        self.assertEqual((oc.referencia, oc.motivo_cancelacion), ("R-2", None))

        crea = client.post(
            f"{ORDENES_URL}onboarding/",
            {"orden_compra": {"proveedor": self.a["proveedor"].pk, "motivo_cancelacion": "x"},
             "motivo_cancelacion": "y",
             "detalle": [{"producto": self.a["producto"].pk, "cantidad": 1, "precio": "1.00"}]},
            format="json",
        )
        self.assertEqual(crea.status_code, 200, crea.content)
        nueva = OrdenCompra.objects.get(pk=crea.json()["orden_compra"]["id"])
        self.assertIsNone(nueva.motivo_cancelacion)
        self.assertEqual(nueva.estatus, Estatus.POR_AUTORIZAR)

    # --- DELETE (baja por error de captura) ------------------------------------------

    def _eliminar(self, oc, user=None):
        return self._client(user).delete(f"{ORDENES_URL}{oc.pk}/")

    def test_delete_permitido_en_borrador_y_por_autorizar(self):
        for estatus in (Estatus.BORRADOR, Estatus.POR_AUTORIZAR):
            with self.subTest(estatus=estatus):
                oc = self._oc(estatus)
                resp = self._eliminar(oc)
                self.assertEqual(resp.status_code, 204, resp.content)
                self.assertEqual(self._estado(oc), (estatus, None, False))
                evento = self._eventos(oc, "DELETE").get()
                self.assertEqual(evento.usuario_id, self.a["usuario"].pk)
                self.assertEqual(evento.despues_json, {"estatus": estatus, "activo": False})

    def test_delete_actualiza_updated_at(self):
        oc = self._oc(Estatus.BORRADOR)
        antes = timezone.now() - timedelta(days=1)
        OrdenCompra.objects.filter(pk=oc.pk).update(updated_at=antes)
        self.assertEqual(self._eliminar(oc).status_code, 204)
        self.assertGreater(OrdenCompra.objects.get(pk=oc.pk).updated_at, antes)

    def test_delete_rechaza_otros_estatus(self):
        mensaje = {"estatus": "Solo se puede eliminar una orden en borrador o pendiente de confirmar."}
        for estatus in (Estatus.AUTORIZADA, Estatus.PARCIALMENTE_RECIBIDA, Estatus.RECIBIDA, Estatus.CANCELADA):
            with self.subTest(estatus=estatus):
                oc = self._oc(estatus)
                self._assert_rechazo(self._eliminar(oc), mensaje, oc, self._estado(oc))

    def test_delete_rechaza_con_cualquier_recepcion(self):
        # A diferencia de cancelar, aun una recepción cancelada o dada de baja
        # prueba que la OC existió.
        for kwargs in ({}, {"estatus": Recepcion.EstatusRecepcion.CANCELADA}, {"activo": False}):
            with self.subTest(**kwargs):
                oc = self._oc(Estatus.POR_AUTORIZAR)
                self._recepcion(oc, **kwargs)
                self._assert_rechazo(
                    self._eliminar(oc),
                    {"recepciones": "La orden tiene recepciones registradas y no puede eliminarse."},
                    oc,
                    self._estado(oc),
                )

    def test_delete_rechaza_con_cualquier_factura(self):
        # La factura exige una recepción (NOT NULL), que ya bloquearía por sí
        # sola; para ejercer esta guarda se cuelga de la recepción de otra OC.
        otra = self._oc(Estatus.AUTORIZADA)
        for estatus_factura in FacturaProveedor.FacturaProveedorStatus.values:
            with self.subTest(estatus_factura=estatus_factura):
                oc = self._oc(Estatus.POR_AUTORIZAR)
                self._factura(oc, estatus_factura, recepcion=self._recepcion(otra))
                self._assert_rechazo(
                    self._eliminar(oc),
                    {"facturas_proveedores": "La orden tiene facturas de proveedor y no puede eliminarse."},
                    oc,
                    self._estado(oc),
                )

    def test_delete_de_otra_empresa_es_404(self):
        oc = self._oc(Estatus.BORRADOR)
        self._assert_rechazo(
            self._eliminar(oc, user=self.b["usuario"]), {"detail": "Orden de compra no encontrada."},
            oc, self._estado(oc), status_code=404,
        )

    # --- necesidades de pre-orden al eliminar o cancelar (EC-1143) -------------------

    def _necesidades_en_oc(self, n=2, estatus_pre=None):
        """OC consolidada por ``desde-necesidades/`` (nace en Borrador) con ``n``
        necesidades ``en_oc`` de una pre-orden en ``estatus_pre`` (abierta por omisión)."""
        from compras.models import NecesidadCompra
        from produccion.models import PreOrdenProduccion

        pre = PreOrdenProduccion.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], estatus=PreOrdenProduccion.Estatus.EN_COMPRA,
        )
        necesidades = [
            NecesidadCompra.objects.create(
                empresa=self.a["empresa"], sucursal=self.a["sucursal"], producto=self.a["producto"],
                cantidad=Decimal("5"), pre_orden=pre,
            ).pk
            for _ in range(n)
        ]
        oc_id = self._desde_necesidades(necesidades)
        if estatus_pre is not None:
            PreOrdenProduccion.objects.filter(pk=pre.pk).update(estatus=estatus_pre)
        return OrdenCompra.objects.get(pk=oc_id), necesidades

    def _desde_necesidades(self, necesidades):
        resp = self._client().post(
            f"{ORDENES_URL}desde-necesidades/",
            {"proveedor": self.a["proveedor"].pk, "necesidades": necesidades}, format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        return resp.json()["orden_compra"]["id"]

    def _necesidades(self, ids):
        from compras.models import NecesidadCompra

        return list(
            NecesidadCompra.objects.filter(pk__in=ids).order_by("pk")
            .values_list("estatus", "orden_compra_id", "orden_compra_detalle_id")
        )

    def test_delete_libera_necesidades_con_pre_orden_abierta(self):
        for estatus in (Estatus.BORRADOR, Estatus.POR_AUTORIZAR):
            with self.subTest(estatus=estatus):
                oc, necesidades = self._necesidades_en_oc()
                OrdenCompra.objects.filter(pk=oc.pk).update(estatus=estatus)

                resp = self._eliminar(oc)

                self.assertEqual(resp.status_code, 204, resp.content)
                self.assertEqual(self._estado(oc), (estatus, None, False))
                self.assertEqual(self._necesidades(necesidades), [("pendiente", None, None)] * 2)
                self.assertEqual(self._eventos(oc, "DELETE").get().despues_json, {
                    "estatus": estatus, "activo": False, "necesidades_pendientes": 2, "necesidades_canceladas": 0,
                })

    def test_delete_cancela_necesidades_con_pre_orden_cerrada(self):
        from compras.models import NecesidadCompra
        from produccion.models import PreOrdenProduccion

        E = PreOrdenProduccion.Estatus
        # Convertida: la necesidad sigue en_oc. Cancelada: la pre-orden ya la dejó huérfana.
        for estatus_pre, estatus_necesidad in ((E.CONVERTIDA, "en_oc"), (E.CANCELADA, "huerfana")):
            with self.subTest(estatus_pre=estatus_pre):
                oc, necesidades = self._necesidades_en_oc(estatus_pre=estatus_pre)
                NecesidadCompra.objects.filter(pk__in=necesidades).update(estatus=estatus_necesidad)
                detalle = OrdenCompraDetalle.objects.get(orden_compra=oc).pk

                self.assertEqual(self._eliminar(oc).status_code, 204)

                # Mismo criterio que ``liberar_necesidades_oc``: la cancelada conserva su OC.
                self.assertEqual(self._necesidades(necesidades), [("cancelada", oc.pk, detalle)] * 2)
                despues = self._eventos(oc, "DELETE").get().despues_json
                self.assertEqual((despues["necesidades_pendientes"], despues["necesidades_canceladas"]), (0, 2))

    def test_necesidades_liberadas_por_delete_se_consolidan_en_otra_oc(self):
        oc, necesidades = self._necesidades_en_oc()
        self.assertEqual(self._eliminar(oc).status_code, 204)

        nueva = self._desde_necesidades(necesidades)

        self.assertNotEqual(nueva, oc.pk)
        self.assertEqual(
            {(est, oc_id) for est, oc_id, _ in self._necesidades(necesidades)}, {("en_oc", nueva)},
        )

    def test_cancelar_libera_necesidades(self):
        from produccion.models import PreOrdenProduccion

        abiertas_oc, abiertas = self._necesidades_en_oc()
        cerradas_oc, cerradas = self._necesidades_en_oc(estatus_pre=PreOrdenProduccion.Estatus.CONVERTIDA)
        detalle = OrdenCompraDetalle.objects.get(orden_compra=cerradas_oc).pk

        for oc in (abiertas_oc, cerradas_oc):
            self.assertEqual(self._cancelar(oc).status_code, 200)

        self.assertEqual(self._necesidades(abiertas), [("pendiente", None, None)] * 2)
        self.assertEqual(self._necesidades(cerradas), [("cancelada", cerradas_oc.pk, detalle)] * 2)

    def test_delete_rechazado_no_toca_necesidades(self):
        casos = {
            "autorizada": lambda oc: OrdenCompra.objects.filter(pk=oc.pk).update(estatus=Estatus.AUTORIZADA),
            "con_recepcion": lambda oc: self._recepcion(oc, estatus=Recepcion.EstatusRecepcion.CANCELADA),
        }
        for nombre, preparar in casos.items():
            with self.subTest(nombre):
                oc, necesidades = self._necesidades_en_oc()
                preparar(oc)
                antes = self._necesidades(necesidades)

                self.assertEqual(self._eliminar(oc).status_code, 400)

                self.assertEqual(self._necesidades(necesidades), antes)
                self.assertTrue(OrdenCompra.objects.get(pk=oc.pk).activo)

    def test_delete_que_falla_despues_de_liberar_revierte_todo(self):
        oc, necesidades = self._necesidades_en_oc()
        antes = self._necesidades(necesidades)
        vistas = []

        def auditoria_que_falla(*args, **kwargs):
            # La auditoría va al final de la transacción: para entonces la baja y la
            # liberación ya se escribieron (si no, esto no es lo que se revierte).
            vistas.append((self._necesidades(necesidades), OrdenCompra.objects.get(pk=oc.pk).activo))
            raise RuntimeError("falla al auditar")

        with mock.patch.object(
            OrdenCompraViewSet, "_auditar_orden_compra", side_effect=auditoria_que_falla,
        ), self.assertRaises(RuntimeError):
            self._eliminar(oc)

        self.assertEqual(vistas, [([("pendiente", None, None)] * 2, False)])
        self.assertEqual(self._necesidades(necesidades), antes)
        self.assertTrue(OrdenCompra.objects.get(pk=oc.pk).activo)

    # --- sobrante, recálculo y auditoría de cancelar (EC-1143) -------------------------

    def _con_sobrante(self, necesidad_id, sobrante):
        from compras.models import NecesidadCompra

        NecesidadCompra.objects.filter(pk=necesidad_id).update(sobrante=Decimal(sobrante))

    def _liberar_por(self, accion, oc):
        resp = self._eliminar(oc) if accion == "DELETE" else self._cancelar(oc)
        self.assertIn(resp.status_code, (200, 204), resp.content)

    def test_liberar_descuenta_el_sobrante(self):
        from compras.models import NecesidadCompra

        for accion in ("DELETE", "CANCELAR"):
            with self.subTest(accion=accion):
                NecesidadCompra.objects.filter(estatus="pendiente").update(estatus="cancelada")
                oc, (con_sobrante, sin_sobrante) = self._necesidades_en_oc()
                self._con_sobrante(con_sobrante, "2")

                self._liberar_por(accion, oc)

                self.assertEqual(
                    list(NecesidadCompra.objects.filter(pk__in=[con_sobrante, sin_sobrante]).order_by("pk")
                         .values_list("estatus", "cantidad", "sobrante", "orden_compra_id")),
                    [("pendiente", Decimal("3"), Decimal("0"), None), ("pendiente", Decimal("5"), Decimal("0"), None)],
                )
                agrupadas = self._client().get("/api/v1/compras/necesidades/agrupadas/")
                self.assertEqual(agrupadas.status_code, 200, agrupadas.content)
                self.assertEqual([f["total_requerido"] for f in agrupadas.json()], [8])
                self.assertEqual(
                    sorted(n["cantidad"] for n in agrupadas.json()[0]["necesidades"]), [3, 5],
                )

    def test_liberar_cancela_la_necesidad_sin_faltante(self):
        from compras.models import NecesidadCompra

        for accion in ("DELETE", "CANCELAR"):
            for sobrante in ("5", "6"):  # igual a ``cantidad`` (5) y mayor
                with self.subTest(accion=accion, sobrante=sobrante):
                    oc, (sin_faltante, con_faltante) = self._necesidades_en_oc()
                    self._con_sobrante(sin_faltante, sobrante)

                    self._liberar_por(accion, oc)

                    self.assertEqual(
                        list(NecesidadCompra.objects.filter(pk__in=[sin_faltante, con_faltante]).order_by("pk")
                             .values_list("estatus", "orden_compra_id")),
                        [("cancelada", oc.pk), ("pendiente", None)],
                    )
                    evento = self._eventos(oc, accion).get()
                    self.assertEqual(
                        (evento.despues_json["necesidades_pendientes"], evento.despues_json["necesidades_canceladas"]),
                        (1, 1),
                    )

    def test_liberar_recalcula_las_pre_ordenes_al_confirmar(self):
        for accion in ("DELETE", "CANCELAR"):
            with self.subTest(accion=accion):
                oc, necesidades = self._necesidades_en_oc()
                pre_orden = OrdenCompra.objects.get(pk=oc.pk).necesidades.values_list("pre_orden_id", flat=True)[0]

                with mock.patch("produccion.services.pre_orden_service.recalcular_ids") as recalcular:
                    with self.captureOnCommitCallbacks(execute=False) as callbacks:
                        self._liberar_por(accion, oc)
                    recalcular.assert_not_called()  # no antes de confirmar
                    for callback in callbacks:
                        callback()

                recalcular.assert_called_once_with([pre_orden])

    def test_oc_sin_necesidades_no_programa_recalculo(self):
        for accion in ("DELETE", "CANCELAR"):
            with self.subTest(accion=accion):
                oc = self._oc(Estatus.BORRADOR)
                with mock.patch("produccion.services.pre_orden_service.recalcular_ids") as recalcular, \
                        self.captureOnCommitCallbacks(execute=True):
                    self._liberar_por(accion, oc)
                recalcular.assert_not_called()

    def test_cancelar_audita_las_necesidades(self):
        oc, _ = self._necesidades_en_oc()

        self._liberar_por("CANCELAR", oc)

        self.assertEqual(self._eventos(oc, "CANCELAR").get().despues_json, {
            "estatus": Estatus.CANCELADA, "motivo_cancelacion": "Proveedor sin stock",
            "necesidades_pendientes": 2, "necesidades_canceladas": 0,
        })



class CalidadDetalleResultadoSinDefault1881Tests(SimpleTestCase):
    """#1881: ``CalidadInspeccionDetalle.resultado`` tenía ``default='aprobado'``, que no
    está en sus choices: un alta por ORM sin ``resultado`` quedaba con un valor que el
    front no reconoce y el admin mostraba ``Cuarentena`` sin que nadie la eligiera."""

    def test_resultado_no_tiene_default_y_se_exige(self):
        campo = CalidadInspeccionDetalle._meta.get_field("resultado")
        self.assertFalse(campo.has_default())
        detalle = CalidadInspeccionDetalle(cantidad_inspeccionada=1, cantidad_aprobada=1)
        with self.assertRaises(DjangoValidationError) as ctx:
            detalle.clean_fields(exclude={"calidad_inspeccion", "recepcion_detalle"})
        self.assertIn("resultado", ctx.exception.message_dict)

    def test_ningun_default_queda_fuera_de_sus_choices(self):
        """Invariante de todo el proyecto: un default fijo de un campo con choices es uno
        de ellos (o ``None``/``""`` donde el campo los admite)."""
        from django.apps import apps
        from django.db.models.fields import NOT_PROVIDED

        fuera = []
        for modelo in apps.get_models():
            for campo in modelo._meta.concrete_fields:
                if not campo.choices or campo.default is NOT_PROVIDED or callable(campo.default):
                    continue
                if campo.default is None and campo.null or campo.default == "" and campo.blank:
                    continue
                if campo.default not in {valor for valor, _ in campo.flatchoices}:
                    fuera.append(f"{modelo._meta.label}.{campo.name}={campo.default!r}")
        self.assertEqual(fuera, [])


class OrdenCompraFaltantesAutorizar1882Tests(TestCase):
    """#1882: el detalle de la OC y las respuestas de alta y edición traen
    ``faltantes_autorizar``, lo que ``aceptar/`` le pediría hoy, en su orden: ``[]`` se
    puede autorizar, ``null`` ya no aplica por su estatus. Antes el faltante (p. ej. el
    almacén) aparecía hasta autorizar, uno por intento. Guardar sin ellos sigue permitido."""

    setUpTestData = classmethod(OrdenCompraCancelacionTests.setUpTestData.__func__)
    _client = OrdenCompraCancelacionTests._client
    _oc = OrdenCompraCancelacionTests._oc
    _lista_para_autorizar = OrdenCompraCancelacionTests._lista_para_autorizar
    #: Faltante → clave del ``400`` de ``aceptar/``.
    CLAVE_DEL_400 = {
        "renglones": "detalle", "proveedor": "proveedor", "precio": "detalle",
        "almacen": "almacen", "tipo_cambio": "tipo_cambio",
    }

    def _faltantes(self, oc):
        resp = self._client().get(f"{ORDENES_URL}{oc.pk}/")
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        return resp.json()["faltantes_autorizar"]

    def test_el_detalle_dice_lo_que_falta_y_aceptar_falla_con_el_primero(self):
        usd = Moneda.objects.create(codigo_iso="USD", nombre="Dólar 1882")
        BORRADOR = OrdenCompra.EstatusOrdenCompra.BORRADOR

        def sin_proveedor(oc):
            OrdenCompra.objects.filter(pk=oc.pk).update(proveedor=None)

        def sin_renglones(oc):
            OrdenCompraDetalle.objects.filter(orden_compra=oc).delete()

        def en_usd(oc):
            self._lista_para_autorizar(oc)
            OrdenCompra.objects.filter(pk=oc.pk).update(moneda=usd)

        casos = (
            ("recién capturada", lambda oc: None, ["precio", "almacen"]),
            ("sin proveedor", sin_proveedor, ["proveedor", "precio", "almacen"]),
            ("sin renglones", sin_renglones, ["renglones", "almacen"]),
            ("en USD sin tipo de cambio", en_usd, ["tipo_cambio"]),
            ("completa", self._lista_para_autorizar, []),
        )
        for nombre, preparar, esperado in casos:
            with self.subTest(nombre):
                oc = self._oc(BORRADOR)
                preparar(oc)
                self.assertEqual(self._faltantes(oc), esperado)
                resp = self._client().post(f"{ORDENES_URL}{oc.pk}/aceptar/", {}, format="json")
                if esperado:
                    self.assertEqual(resp.status_code, 400, resp.content[:300])
                    self.assertEqual(list(resp.json()), [self.CLAVE_DEL_400[esperado[0]]])
                else:
                    self.assertEqual(resp.status_code, 200, resp.content[:300])
                    # Ya autorizada, no aplica.
                    self.assertIsNone(self._faltantes(oc))

    def test_null_fuera_de_borrador_y_por_autorizar(self):
        E = OrdenCompra.EstatusOrdenCompra
        for estatus in (E.BORRADOR, E.POR_AUTORIZAR):
            with self.subTest(estatus=estatus):
                self.assertEqual(self._faltantes(self._oc(estatus)), ["precio", "almacen"])
        for estatus in set(E) - {E.BORRADOR, E.POR_AUTORIZAR}:
            with self.subTest(estatus=estatus):
                self.assertIsNone(self._faltantes(self._oc(estatus)))

    def test_alta_y_edicion_lo_devuelven_al_guardar(self):
        cuerpo = {
            "orden_compra": {"proveedor": self.a["proveedor"].pk},
            "detalle": [{"producto": self.a["producto"].pk, "cantidad": 2, "precio": "10.00"}],
        }
        resp = self._client().post(f"{ORDENES_URL}onboarding/", cuerpo, format="json")
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        self.assertEqual(resp.json()["orden_compra"]["faltantes_autorizar"], ["almacen"])
        oc_id = resp.json()["orden_compra"]["id"]

        resp = self._client().put(
            f"{ORDENES_URL}{oc_id}/", {"orden_compra": {"almacen": self.a["almacen"].pk}}, format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        self.assertEqual(resp.json()["orden_compra"]["faltantes_autorizar"], [])

        resp = self._client().post(
            f"{ORDENES_URL}onboarding/",
            {"orden_compra_id": oc_id, "orden_compra": {"almacen": None},
             "detalle": [{"producto": self.a["producto"].pk, "cantidad": 2, "precio": "0"}]},
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        self.assertEqual(resp.json()["orden_compra"]["faltantes_autorizar"], ["precio", "almacen"])

    def test_sin_consultas_por_renglon(self):
        """Del detalle precargado y de la consulta de la OC: no crece con los renglones."""
        def contar(n):
            oc = self._oc(OrdenCompra.EstatusOrdenCompra.BORRADOR)
            for _ in range(n - 1):
                OrdenCompraDetalle.objects.create(
                    orden_compra=oc, producto=self.a["producto"], sucursal=self.a["sucursal"], cantidad=1,
                )
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self._faltantes(oc), ["precio", "almacen"])
            return len(ctx.captured_queries)

        self.assertEqual(contar(1), contar(6))


class OrdenCompraListadoFaltantesAutorizarEC1142Tests(TestCase):
    """EC-1142: el listado de OC trae ``faltantes_autorizar`` con el mismo contrato que el
    detalle (#1882), para que el front deshabilite "Confirmar" por fila con su motivo.
    Los conteos de renglones van anotados en la consulta de la página: el número de
    consultas no crece con las OC."""

    setUpTestData = classmethod(OrdenCompraCancelacionTests.setUpTestData.__func__)
    _client = OrdenCompraCancelacionTests._client
    _oc = OrdenCompraCancelacionTests._oc
    _lista_para_autorizar = OrdenCompraCancelacionTests._lista_para_autorizar

    def _listado(self, **params):
        resp = self._client().get(ORDENES_URL, params)
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        data = resp.json()
        filas = data["results"] if isinstance(data, dict) else data
        return {fila["id"]: fila["faltantes_autorizar"] for fila in filas}

    def _detalle(self, oc):
        resp = self._client().get(f"{ORDENES_URL}{oc.pk}/")
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        return resp.json()["faltantes_autorizar"]

    def test_mismo_contrato_y_valor_que_el_detalle(self):
        E = OrdenCompra.EstatusOrdenCompra
        usd = Moneda.objects.create(codigo_iso="USD", nombre="Dólar EC-1142")

        def sin_proveedor_ni_renglones(oc):
            OrdenCompra.objects.filter(pk=oc.pk).update(proveedor=None)
            OrdenCompraDetalle.objects.filter(orden_compra=oc).delete()

        def en_usd_sin_tipo_cambio(oc):
            self._lista_para_autorizar(oc)
            OrdenCompra.objects.filter(pk=oc.pk).update(moneda=usd, tipo_cambio=None)

        def un_renglon_en_cero(oc):
            self._lista_para_autorizar(oc)
            OrdenCompraDetalle.objects.create(
                orden_compra=oc, producto=self.a["producto"], sucursal=self.a["sucursal"], cantidad=1, precio=0,
            )

        def todo_falta(oc):
            OrdenCompra.objects.filter(pk=oc.pk).update(proveedor=None, moneda=usd, tipo_cambio=None)
            OrdenCompraDetalle.objects.filter(orden_compra=oc).delete()

        casos = [
            ("completa", E.BORRADOR, self._lista_para_autorizar, []),
            ("por autorizar completa", E.POR_AUTORIZAR, self._lista_para_autorizar, []),
            ("recién capturada", E.BORRADOR, lambda oc: None, ["precio", "almacen"]),
            ("sin proveedor ni renglones", E.POR_AUTORIZAR, sin_proveedor_ni_renglones,
             ["renglones", "proveedor", "almacen"]),
            ("USD sin tipo de cambio", E.BORRADOR, en_usd_sin_tipo_cambio, ["tipo_cambio"]),
            ("un renglón en 0", E.BORRADOR, un_renglon_en_cero, ["precio"]),
            ("todo falta, en su orden", E.BORRADOR, todo_falta,
             ["renglones", "proveedor", "almacen", "tipo_cambio"]),
        ]
        casos += [
            (f"estatus {estatus}", estatus, lambda oc: None, None)
            for estatus in set(E) - {E.BORRADOR, E.POR_AUTORIZAR}
        ]
        ocs = []
        for nombre, estatus, preparar, esperado in casos:
            oc = self._oc(estatus)
            preparar(oc)
            ocs.append((nombre, oc, esperado))

        listado = self._listado()
        for nombre, oc, esperado in ocs:
            with self.subTest(nombre):
                self.assertEqual(listado[oc.pk], esperado)
                self.assertEqual(self._detalle(oc), listado[oc.pk])

    def test_paginado_y_sin_otra_empresa(self):
        propia = self._oc(OrdenCompra.EstatusOrdenCompra.BORRADOR)
        ajena = OrdenCompra.objects.create(
            empresa=self.b["empresa"], sucursal=self.b["sucursal"], proveedor=self.b["proveedor"],
            moneda=self.moneda, usuario=self.b["usuario"], fecha_oc=timezone.now().date(),
            estatus=OrdenCompra.EstatusOrdenCompra.BORRADOR,
        )
        listado = self._listado(limit=10)
        self.assertEqual(listado, {propia.pk: ["precio", "almacen"]})
        self.assertNotIn(ajena.pk, listado)

    def test_consultas_no_crecen_con_las_ocs(self):
        def contar(**params):
            with CaptureQueriesContext(connection) as ctx:
                self._listado(**params)
            return len(ctx.captured_queries)

        self._lista_para_autorizar(self._oc(OrdenCompra.EstatusOrdenCompra.BORRADOR))
        una, una_paginada = contar(), contar(limit=50)
        for estatus in (OrdenCompra.EstatusOrdenCompra.BORRADOR, OrdenCompra.EstatusOrdenCompra.POR_AUTORIZAR,
                        OrdenCompra.EstatusOrdenCompra.AUTORIZADA) * 2:
            oc = self._oc(estatus)
            OrdenCompraDetalle.objects.create(
                orden_compra=oc, producto=self.a["producto"], sucursal=self.a["sucursal"], cantidad=1, precio=0,
            )
        self.assertEqual(contar(), una)
        self.assertEqual(contar(limit=50), una_paginada)

    def test_esquema_del_listado_publica_el_campo_con_su_enum(self):
        from drf_spectacular.generators import SchemaGenerator

        esquema = SchemaGenerator().get_schema(request=None, public=True)
        componentes = esquema["components"]["schemas"]

        def resolver(nodo):
            while "$ref" in nodo:
                nodo = componentes[nodo["$ref"].rsplit("/", 1)[-1]]
            return nodo

        respuesta = resolver(
            esquema["paths"]["/api/v1/compras/ordenes/"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
        )
        fila = resolver(respuesta["properties"]["results"]["items"] if "properties" in respuesta else respuesta["items"])
        campo = fila["properties"]["faltantes_autorizar"]
        self.assertTrue(campo["nullable"])
        # drf-spectacular saca el enum a un componente (``$ref``).
        self.assertEqual(
            resolver(campo["items"])["enum"], ["renglones", "proveedor", "precio", "almacen", "tipo_cambio"],
        )
        self.assertEqual(
            campo,
            resolver(componentes["OrdenCompraRetrieve"])["properties"]["faltantes_autorizar"],
        )


class OrdenCompraTipoCambioMxn1857Tests(TestCase):
    """#1857: en una OC en MXN un ``tipo_cambio`` con valor es 400 en el alta y la edición
    (``onboarding/`` y ``PUT``), sin escribir nada; antes se guardaba ``null`` y la
    respuesta era de éxito. Sin él (o ``null``/``""``) pasa y queda ``null``, también al
    pasar una OC de USD a MXN. Fuera de MXN sigue siendo obligatorio (#809)."""

    ERROR = {"tipo_cambio": "La orden está en MXN: no lleva tipo de cambio."}
    setUpTestData = classmethod(OrdenCompraCancelacionTests.setUpTestData.__func__)
    _client = OrdenCompraCancelacionTests._client
    _oc = OrdenCompraCancelacionTests._oc

    def _alta(self, **encabezado):
        cuerpo = {
            "orden_compra": {"proveedor": self.a["proveedor"].pk, **encabezado},
            "detalle": [{"producto": self.a["producto"].pk, "cantidad": 2, "precio": "10.00"}],
        }
        return self._client().post(f"{ORDENES_URL}onboarding/", cuerpo, format="json")

    def test_alta_en_mxn_con_tipo_cambio_es_400_y_no_crea_nada(self):
        antes = OrdenCompra.objects.count()
        for valor in ("17.50", "1", 1):
            with self.subTest(tipo_cambio=valor):
                resp = self._alta(tipo_cambio=valor)
                self.assertEqual(resp.status_code, 400, resp.content[:300])
                self.assertEqual(resp.json(), self.ERROR)
                self.assertEqual(OrdenCompra.objects.count(), antes)

    def test_alta_en_mxn_sin_tipo_cambio_o_vacio_queda_null(self):
        for encabezado in ({}, {"tipo_cambio": None}, {"tipo_cambio": ""}):
            with self.subTest(encabezado=encabezado):
                resp = self._alta(**encabezado)
                self.assertEqual(resp.status_code, 200, resp.content[:300])
                oc = OrdenCompra.objects.get(pk=resp.json()["orden_compra"]["id"])
                self.assertIsNone(oc.tipo_cambio)

    def test_edicion_en_mxn_con_tipo_cambio_es_400_sin_cambios(self):
        oc = self._oc(OrdenCompra.EstatusOrdenCompra.BORRADOR)
        for metodo, url, cuerpo in (
            ("put", f"{ORDENES_URL}{oc.pk}/", {"orden_compra": {"tipo_cambio": "17.50", "referencia": "R-1857"}}),
            ("post", f"{ORDENES_URL}onboarding/",
             {"orden_compra_id": oc.pk, "orden_compra": {"tipo_cambio": "17.50", "referencia": "R-1857"}}),
        ):
            with self.subTest(metodo=metodo):
                resp = getattr(self._client(), metodo)(url, cuerpo, format="json")
                self.assertEqual(resp.status_code, 400, resp.content[:300])
                self.assertEqual(resp.json(), self.ERROR)
                oc.refresh_from_db()
                self.assertEqual((oc.tipo_cambio, oc.referencia), (None, None))

    def test_de_usd_a_mxn_sin_tipo_cambio_lo_limpia(self):
        usd = Moneda.objects.create(codigo_iso="USD", nombre="Dólar 1857")
        oc = self._oc(OrdenCompra.EstatusOrdenCompra.BORRADOR)
        OrdenCompra.objects.filter(pk=oc.pk).update(moneda=usd, tipo_cambio=Decimal("17.50"))
        resp = self._client().put(f"{ORDENES_URL}{oc.pk}/", {"orden_compra": {"moneda": self.moneda.pk}}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        oc.refresh_from_db()
        self.assertEqual((oc.moneda_id, oc.tipo_cambio), (self.moneda.pk, None))
        # Fuera de MXN sigue siendo obligatorio (#809).
        resp = self._client().put(f"{ORDENES_URL}{oc.pk}/", {"orden_compra": {"moneda": usd.pk}}, format="json")
        self.assertEqual(resp.status_code, 400, resp.content[:300])
        self.assertIn("tipo_cambio", resp.json())


class HistorialOCProveedorTests(TestCase):
    """EC-399 ``historial-ordenes-compra``: #311 (empresa), #312 (montos),
    #313 (validación y contrato), #314 (queries)."""

    @classmethod
    def setUpTestData(cls):
        from compras.models import OrdenCompra
        from nucleo.models import Moneda, SatFormaPago, SatMetodoPago, SatRegimenFiscal, Sucursal

        regimen = SatRegimenFiscal.objects.create(codigo="601", descripcion="General")
        forma = SatFormaPago.objects.create(codigo="03", descripcion="Transferencia")
        metodo = SatMetodoPago.objects.create(codigo="PUE", descripcion="Una exhibición")
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.otra = Empresa.objects.create(codigo="globex", razon_social="GLOBEX SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="MTY")
        cls.sucursal_otra = Sucursal.objects.create(empresa=cls.otra, codigo="GDL", nombre="GDL")

        def proveedor(codigo):
            return Proveedor.objects.create(
                empresa=cls.empresa, nombre=codigo, moneda=cls.moneda, sat_regimen_fiscal=regimen,
                sat_forma_pago=forma, sat_metodo_pago=metodo, codigo=codigo, razon_social=codigo,
                telefono="8100000000", contacto_principal="Ana", rfc="XAXX010101000", email=f"{codigo}@p.test",
            )

        cls.proveedor = proveedor("P1")
        cls.proveedor_vacio = proveedor("P2")
        cls.admin = Usuario.objects.create(username="admin", email="a@acme.test", empresa=cls.empresa, is_admin_empresa=True)
        cls.almacenista = Usuario.objects.create(username="alm", email="alm@acme.test", empresa=cls.empresa)
        cls.root = Usuario.objects.create(username="root", email="r@acme.test", empresa=cls.empresa, is_superuser=True)

        E = OrdenCompra.EstatusOrdenCompra
        cls.oc_autorizada = cls._oc(cls.empresa, cls.sucursal, E.AUTORIZADA, "100.50", "2026-03-10")
        cls.oc_cancelada = cls._oc(cls.empresa, cls.sucursal, E.CANCELADA, "50.00", "2026-03-11")
        # Par cruzado: OC de otra empresa con un proveedor de ACME (datos previos al candado de escritura).
        cls.oc_cruzada = cls._oc(cls.otra, cls.sucursal_otra, E.AUTORIZADA, "999.00", "2026-03-12")

    @classmethod
    def _oc(cls, empresa, sucursal, estatus, gran_total, fecha):
        from compras.models import OrdenCompra
        return OrdenCompra.objects.create(
            empresa=empresa, sucursal=sucursal, proveedor=cls.proveedor, moneda=cls.moneda,
            estatus=estatus, gran_total=gran_total, fecha_oc=fecha, usuario=cls.admin,
        )

    def _get(self, user, query="", proveedor=None):
        client = APIClient()
        client.force_authenticate(user=user)
        p = proveedor or self.proveedor
        return client.get(f"/api/v1/terceros/proveedores/{p.pk}/historial-ordenes-compra/{query}")

    def test_oc_de_otra_empresa_no_aparece(self):
        for user in (self.admin, self.root):
            with self.subTest(user=user.username):
                data = self._get(user).json()

                self.assertEqual(data["count"], 2)
                self.assertNotIn(self.oc_cruzada.pk, [r["id"] for r in data["results"]])
                self.assertEqual(data["resumen"]["total_ordenes"], 2)
                self.assertEqual(data["resumen"]["monto_por_moneda"], [{"moneda": "MXN", "total": "100.50"}])

    def test_por_estatus_usa_el_entero(self):
        data = self._get(self.admin).json()

        self.assertEqual(data["resumen"]["por_estatus"], {
            str(self.oc_autorizada.estatus): 1, str(self.oc_cancelada.estatus): 1,
        })

    def test_sin_permiso_de_contabilidad_no_ve_montos(self):
        historial = self._get(self.almacenista).json()
        client = APIClient()
        client.force_authenticate(user=self.almacenista)
        listado = client.get("/api/v1/compras/ordenes/").json()
        filas = listado["results"] if isinstance(listado, dict) else listado

        self.assertNotIn("gran_total", historial["results"][0])
        self.assertNotIn("monto_por_moneda", historial["resumen"])
        self.assertTrue(filas)
        self.assertNotIn("gran_total", filas[0])

    def test_con_permiso_de_contabilidad_ve_montos_en_el_listado(self):
        client = APIClient()
        client.force_authenticate(user=self.admin)
        listado = client.get("/api/v1/compras/ordenes/").json()
        filas = listado["results"] if isinstance(listado, dict) else listado

        self.assertIn("gran_total", filas[0])

    def test_parametros_invalidos_responden_400(self):
        for query in (
            "?fecha_inicio=2026-02-30", "?fecha_inicio=abc", "?fecha_final=2026-13-01",
            "?estatus=99", "?estatus=abc", "?fecha_inicio=2026-03-12&fecha_final=2026-03-10",
        ):
            with self.subTest(query=query):
                self.assertEqual(self._get(self.admin, query).status_code, 400)

    def test_proveedor_sin_oc(self):
        resp = self._get(self.admin, proveedor=self.proveedor_vacio)

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["count"], 0)
        self.assertEqual(resp.json()["resumen"], {"total_ordenes": 0, "por_estatus": {}, "monto_por_moneda": []})

    def test_queries_no_crecen_con_las_filas(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        def queries():
            with CaptureQueriesContext(connection) as ctx:
                self._get(self.admin)
            return len(ctx)

        antes = queries()
        for dia in range(1, 6):
            self._oc(self.empresa, self.sucursal, self.oc_autorizada.estatus, "1.00", f"2026-04-0{dia}")

        self.assertEqual(queries(), antes)

    def _ids_listado(self, user, query=""):
        client = APIClient()
        client.force_authenticate(user=user)
        data = client.get(f"/api/v1/compras/ordenes/{query}").json()
        return [r["id"] for r in (data["results"] if isinstance(data, dict) else data)]

    def test_sin_contabilidad_las_queries_no_crecen_con_las_filas(self):
        """#836: el permiso se evalúa una vez por petición, no por fila."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        def queries():
            with CaptureQueriesContext(connection) as listado:
                self._ids_listado(self.almacenista)
            with CaptureQueriesContext(connection) as historial:
                self._get(self.almacenista)
            return len(listado), len(historial)

        antes = queries()
        for dia in range(1, 6):
            self._oc(self.empresa, self.sucursal, self.oc_autorizada.estatus, "1.00", f"2026-04-0{dia}")

        self.assertEqual(queries(), antes)

    def test_ordenar_por_importe_sin_contabilidad_se_ignora(self):
        """#837: ordenar por un importe oculto deja el orden por defecto."""
        por_defecto = self._ids_listado(self.almacenista)
        for query in ("?ordering=gran_total", "?ordering=-gran_total", "?ordering=subtotal"):
            with self.subTest(query=query):
                self.assertEqual(self._ids_listado(self.almacenista, query), por_defecto)
        # Quien sí ve importes conserva el ordenamiento.
        self.assertEqual(
            self._ids_listado(self.admin, "?ordering=gran_total"),
            [self.oc_cancelada.pk, self.oc_autorizada.pk],
        )
        self.assertEqual(
            self._ids_listado(self.almacenista, "?ordering=fecha_oc"),
            [self.oc_autorizada.pk, self.oc_cancelada.pk],
        )

    def test_search_filtra_el_listado(self):
        """#839: ``?search=`` ya no se ignora en OC ni en proveedores."""
        self.assertEqual(self._ids_listado(self.admin, "?search=zzz-no-existe"), [])
        self.assertEqual(
            sorted(self._ids_listado(self.admin, "?search=P1")),
            sorted([self.oc_autorizada.pk, self.oc_cancelada.pk]),
        )
        client = APIClient()
        client.force_authenticate(user=self.admin)
        data = client.get("/api/v1/terceros/proveedores/?search=P2").json()
        filas = data["results"] if isinstance(data, dict) else data
        self.assertEqual([f["id"] for f in filas], [self.proveedor_vacio.pk])

    def test_paginacion_opcional_filtros_y_desempate(self):
        """#863: ``?limit=`` pagina con ``count``; sin él, lista completa."""
        client = APIClient()
        client.force_authenticate(user=self.admin)
        pagina = client.get("/api/v1/compras/ordenes/?limit=1&ordering=fecha_oc").json()

        self.assertEqual(pagina["count"], 2)
        self.assertEqual([r["id"] for r in pagina["results"]], [self.oc_autorizada.pk])
        self.assertIsNotNone(pagina["next"])
        self.assertIsInstance(client.get("/api/v1/compras/ordenes/").json(), list)
        self.assertEqual(
            self._ids_listado(self.admin, f"?estatus={self.oc_cancelada.estatus}"), [self.oc_cancelada.pk],
        )
        self.assertEqual(client.get("/api/v1/compras/ordenes/?estatus=99").status_code, 400)
        self.assertEqual(client.get("/api/v1/compras/ordenes/?proveedor=x").status_code, 400)

    def test_limit_y_offset_invalidos_responden_400(self):
        """#950: un ``?limit=`` que no es entero positivo ya no devuelve la lista
        completa sin paginar; ``offset`` negativo o no entero, tampoco se ignora."""
        client = APIClient()
        client.force_authenticate(user=self.admin)
        for params in ("limit=abc", "limit=0", "limit=-1", "limit=1.5", "limit=1&offset=-1", "limit=1&offset=x"):
            with self.subTest(params=params):
                resp = client.get(f"/api/v1/compras/ordenes/?{params}")
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(set(resp.json()), {params.split("&")[-1].split("=")[0]})
        # Vacío cuenta como ausente: lista completa; ``limit`` sobre el tope se recorta.
        self.assertIsInstance(client.get("/api/v1/compras/ordenes/?limit=").json(), list)
        self.assertEqual(client.get("/api/v1/compras/ordenes/?limit=9999").json()["count"], 2)
        self.assertEqual(client.get("/api/v1/compras/ordenes/?limit=1&offset=").json()["count"], 2)

    def test_onboarding_avisa_si_la_lista_se_recorto(self):
        """#838: ``*_truncado`` indica si faltan elementos por el tope."""
        client = APIClient()
        client.force_authenticate(user=self.admin)
        recortada = client.get("/api/v1/compras/ordenes/onboarding/?proveedor_limit=1").json()["busqueda"]
        completa = client.get("/api/v1/compras/ordenes/onboarding/?proveedor_limit=2").json()["busqueda"]

        self.assertEqual(len(recortada["proveedores"]), 1)
        self.assertTrue(recortada["proveedores_truncado"])
        self.assertEqual(len(completa["proveedores"]), 2)
        self.assertFalse(completa["proveedores_truncado"])
        self.assertFalse(completa["variantes_truncado"])

    def test_onboarding_desempata_por_id_los_nombres_repetidos(self):
        """#1721: con nombres repetidos en el tope, el recorte deja siempre los de menor
        ``id``. Antes ordenaba solo por ``nombre`` y el empate lo decidía la tabla."""
        base = self.proveedor

        def ids_al_reves(modelo):
            # Se insertan del mayor ``id`` al menor: en la tabla el orden ya no es el del ``id``.
            inicio = (modelo.objects.order_by("-pk").values_list("pk", flat=True).first() or 0) + 1000
            return [inicio + i for i in (2, 1, 0)]

        proveedores = sorted((
            Proveedor.objects.create(
                pk=pk, empresa=self.empresa, nombre="A repetido", moneda=self.moneda,
                sat_regimen_fiscal=base.sat_regimen_fiscal, sat_forma_pago=base.sat_forma_pago,
                sat_metodo_pago=base.sat_metodo_pago, codigo=f"R{pk}", razon_social=f"R{pk}",
                telefono="8100000000", contacto_principal="Ana", rfc="XAXX010101000", email=f"r{pk}@p.test",
            )
            for pk in ids_al_reves(Proveedor)
        ), key=lambda p: p.pk)
        productos = sorted((
            Producto.objects.create(pk=pk, tipo=_tipo_producto(), empresa=self.empresa, nombre="A repetido")
            for pk in ids_al_reves(Producto)
        ), key=lambda p: p.pk)
        client = APIClient()
        client.force_authenticate(user=self.admin)
        for tope in (1, 2):
            with self.subTest(tope=tope):
                busqueda = client.get(
                    "/api/v1/compras/ordenes/onboarding/",
                    {"proveedor_limit": tope, "producto_limit": tope},
                ).json()["busqueda"]
                self.assertEqual([p["id"] for p in busqueda["proveedores"]], [p.pk for p in proveedores[:tope]])
                self.assertEqual([p["id"] for p in busqueda["productos"]], [p.pk for p in productos[:tope]])
                self.assertTrue(busqueda["proveedores_truncado"])
                self.assertTrue(busqueda["productos_truncado"])


class OrdenCompraPutPlanoYFechaLocalTests(TestCase):
    """#329: PUT con encabezado plano valida igual que el anidado (400, no 500).
    #330: ``fecha_oc`` y ``hoy`` usan el día local, no el de UTC."""

    @classmethod
    def setUpTestData(cls):
        regimen = SatRegimenFiscal.objects.create(codigo="601", descripcion="General")
        forma = SatFormaPago.objects.create(codigo="03", descripcion="Transferencia")
        metodo = SatMetodoPago.objects.create(codigo="PUE", descripcion="Una exhibición")
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="MTY")
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.proveedor = Proveedor.objects.create(
            empresa=cls.empresa, nombre="P1", moneda=cls.moneda, sat_regimen_fiscal=regimen,
            sat_forma_pago=forma, sat_metodo_pago=metodo, codigo="P1", razon_social="P1",
            telefono="8100000000", contacto_principal="Ana", rfc="XAXX010101000", email="p1@p.test",
        )
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Tela")
        cls.usuario = Usuario.objects.create(
            username="compras", email="c@acme.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )

    def setUp(self):
        self.client_api = APIClient()
        self.client_api.force_authenticate(user=self.usuario)
        self.oc = OrdenCompra.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, proveedor=self.proveedor, moneda=self.moneda,
            usuario=self.usuario, fecha_oc="2026-10-01", estatus=OrdenCompra.EstatusOrdenCompra.POR_AUTORIZAR,
        )

    def _put(self, body):
        body = {"proveedor": self.proveedor.pk, "detalles": [{"producto": self.producto.pk, "cantidad": 1, "precio": 10}], **body}
        return self.client_api.put(f"{ORDENES_URL}{self.oc.pk}/", body, format="json")

    def test_put_plano_con_valores_invalidos_responde_400(self):
        for campo, valor in (("fecha_vencimiento", "no-es-fecha"), ("porcentaje_iva", "abc")):
            with self.subTest(campo=campo):
                resp = self._put({campo: valor})

                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn(campo, resp.json())

    def test_put_plano_con_fecha_vacia_no_responde_500(self):
        self.assertIn(self._put({"fecha_vencimiento": ""}).status_code, (200, 400))

    def test_put_plano_valido_aplica_los_valores(self):
        resp = self._put({"fecha_vencimiento": "2026-12-01", "porcentaje_iva": "8.00"})

        self.assertEqual(resp.status_code, 200, resp.content)
        self.oc.refresh_from_db()
        self.assertEqual(str(self.oc.fecha_vencimiento), "2026-12-01")
        self.assertEqual(self.oc.porcentaje_iva, Decimal("8.00"))

    def test_fecha_oc_usa_el_dia_local(self):
        # 2026-10-08 01:30 UTC = 2026-10-07 19:30 en Ciudad de México.
        noche_local = timezone.datetime(2026, 10, 8, 1, 30, tzinfo=timezone.UTC)
        with mock.patch("django.utils.timezone.now", return_value=noche_local):
            resp = self.client_api.post(
                f"{ORDENES_URL}onboarding/",
                {"orden_compra": {"proveedor": self.proveedor.pk},
                 "detalle": [{"producto": self.producto.pk, "cantidad": 1, "precio": "10.00"}]},
                format="json",
            )

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["orden_compra"]["fecha_oc"], "2026-10-07")


class RecepcionKpisTests(TestCase):
    """``GET /recepciones/kpis/`` (EC-434): los 4 KPIs son reales."""

    URL = "/api/v1/compras/recepciones/kpis/"

    @classmethod
    def setUpTestData(cls):
        regimen = SatRegimenFiscal.objects.create(codigo="601", descripcion="General de Ley")
        forma = SatFormaPago.objects.create(codigo="03", descripcion="Transferencia")
        metodo = SatMetodoPago.objects.create(codigo="PUE", descripcion="Pago en una sola exhibición")
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.otra = Empresa.objects.create(codigo="globex", razon_social="GLOBEX SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="MTY")
        cls.proveedor = Proveedor.objects.create(
            empresa=cls.empresa, nombre="Proveedor Test", moneda=cls.moneda, sat_regimen_fiscal=regimen,
            sat_forma_pago=forma, sat_metodo_pago=metodo, codigo="PROV-1", razon_social="Prov SA",
            telefono="8100000000", contacto_principal="Contacto", rfc="XAXX010101000", email="p@acme.test",
        )
        cls.almacen = Almacen.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, codigo="ALM", nombre="Almacen")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Insumo Test")
        # Ve montos (admin de empresa): estos tests fijan los cálculos.
        cls.usuario = Usuario.objects.create(
            username="u@acme.test", email="u@acme.test", empresa=cls.empresa, sucursal_default=cls.sucursal,
            is_admin_empresa=True,
        )
        cls.sin_empresa = Usuario.objects.create(username="se", email="se@nowhere.test")

        departamento = Departamento.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, codigo="CAL", nombre="Calidad",
        )
        puesto = Puesto.objects.create(empresa=cls.empresa, nombre="Inspector")
        cls.inspector = Empleado.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, departamento=departamento, puesto=puesto,
            numero_empleado="EMP-1", nombre="Juan", apellido_paterno="Perez",
            fecha_ingreso=timezone.localdate(),
        )

        # OC #1: AUTORIZADA, ordenó 10 @ $5.00, recibió 6 -> parcial, cumplimiento 60%.
        cls.oc1 = OrdenCompra.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, proveedor=cls.proveedor, moneda=cls.moneda,
            usuario=cls.usuario, fecha_oc=timezone.now().date(),
            estatus=OrdenCompra.EstatusOrdenCompra.PARCIALMENTE_RECIBIDA,
        )
        cls.oc1_det = OrdenCompraDetalle.objects.create(
            orden_compra=cls.oc1, producto=cls.producto, sucursal=cls.sucursal, cantidad=10, precio=Decimal("5.00"),
        )
        cls.rec1 = Recepcion.objects.create(
            orden_compra=cls.oc1, empresa=cls.empresa, sucursal=cls.sucursal, proveedor=cls.proveedor,
            almacen=cls.almacen, usuario=cls.usuario, folio="RC-1", fecha_recepcion=timezone.now(),
            estatus=Recepcion.EstatusRecepcion.RECIBIDA,
        )
        cls.rec1_det = RecepcionDetalle.objects.create(
            recepcion=cls.rec1, orden_compra_detalle=cls.oc1_det, producto=cls.producto, cantidad_recibida=6,
        )

        # OC #2: RECIBIDA completa, 5 @ $10.00, recibido 5 -> cumplimiento 100%.
        cls.oc2 = OrdenCompra.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, proveedor=cls.proveedor, moneda=cls.moneda,
            usuario=cls.usuario, fecha_oc=timezone.now().date(),
            estatus=OrdenCompra.EstatusOrdenCompra.RECIBIDA,
        )
        oc2_det = OrdenCompraDetalle.objects.create(
            orden_compra=cls.oc2, producto=cls.producto, sucursal=cls.sucursal, cantidad=5, precio=Decimal("10.00"),
        )
        rec2 = Recepcion.objects.create(
            orden_compra=cls.oc2, empresa=cls.empresa, sucursal=cls.sucursal, proveedor=cls.proveedor,
            almacen=cls.almacen, usuario=cls.usuario, folio="RC-2", fecha_recepcion=timezone.now(),
            estatus=Recepcion.EstatusRecepcion.RECIBIDA,
        )
        rec2_det = RecepcionDetalle.objects.create(
            recepcion=rec2, orden_compra_detalle=oc2_det, producto=cls.producto, cantidad_recibida=5,
        )

        # Factura de la OC #1: facturado a $6.00 (vs pactado $5.00) -> diferencia +$1 x 6 = $6.
        factura = FacturaProveedor.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, proveedor=cls.proveedor, oc=cls.oc1, recepcion=cls.rec1,
            moneda=cls.moneda, estatus=FacturaProveedor.FacturaProveedorStatus.REGISTRADA,
        )
        FacturaProveedorDetalle.objects.create(
            factura_proveedor=factura, oc_detalle=cls.oc1_det, recepcion_detalle=cls.rec1_det,
            producto=cls.producto, cantidad=6, precio_unitario=Decimal("6.00"),
        )

        # Calidad rechaza 2 de lo recibido en la OC #1 -> valor = 2 * $5.00 = $10.
        inspeccion = CalidadInspeccion.objects.create(
            recepcion=cls.rec1, inspector=cls.inspector, fecha=timezone.localdate(), estado="aprobada_condicion",
        )
        CalidadInspeccionDetalle.objects.create(
            calidad_inspeccion=inspeccion, recepcion_detalle=cls.rec1_det,
            cantidad_inspeccionada=6, cantidad_aprobada=4, cantidad_rechazada=2,
            resultado="rechazo", motivo_rechazo="Material defectuoso",
        )

    def _get(self, user=None):
        client = APIClient()
        client.force_authenticate(user=user or self.usuario)
        return client.get(self.URL)

    def _sin_contabilidad(self):
        usuario = Usuario.objects.create(
            username="almacen@acme.test", email="almacen@acme.test", empresa=self.empresa,
            sucursal_default=self.sucursal,
        )
        _conceder(usuario, "R-COMPRAS-RECEP")  # leer los KPIs (#1510), sin contabilidad
        return usuario

    def test_sin_permiso_de_contabilidad_no_ve_montos(self):
        """#377: mismos campos ocultos que el listado de OC."""
        data = self._get(self._sin_contabilidad()).json()

        self.assertEqual(data["diferencia_precio"], {"disponible": False, "motivo": "Sin permiso de contabilidad."})
        self.assertNotIn("valor_rechazado", data["material_rechazado"])
        self.assertNotIn("por_moneda", data["material_rechazado"])
        self.assertTrue(all("valor_linea" not in f for f in data["material_rechazado"]["drill_down"]))
        self.assertIn("cantidad_rechazada", data["material_rechazado"])
        self.assertIn("pct", data["cumplimiento_cantidad"])

    def test_listado_filtra_por_almacen_orden_compra_y_tipo_compra(self):
        """#889: ``?almacen=``/``?orden_compra=`` en recepciones y ``?tipo_compra=`` en OC."""
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        url = "/api/v1/compras/recepciones/"

        def ids(base, query):
            resp = client.get(f"{base}?{query}")
            self.assertEqual(resp.status_code, 200, (query, resp.content))
            data = resp.json()
            return {r["id"] for r in (data["results"] if isinstance(data, dict) else data)}

        self.assertEqual(ids(url, f"orden_compra={self.oc1.pk}"), {self.rec1.pk})
        self.assertEqual(len(ids(url, f"almacen={self.almacen.pk}")), 2)
        otro = Almacen.objects.create(empresa=self.empresa, sucursal=self.sucursal, codigo="ALM2", nombre="Otro")
        self.assertEqual(ids(url, f"almacen={otro.pk}"), set())
        self.assertEqual(ids(url, f"orden_compra={self.oc1.pk}&limit=1&search=RC"), {self.rec1.pk})
        # EC-829: solo dígitos ASCII; ``int()`` leía ``1_0`` como 10 y ``٣`` como 3.
        for query in ("almacen=x", "orden_compra=1.5", "almacen=1_0", "orden_compra=%D9%A3", "almacen=%2B5"):
            self.assertEqual(client.get(f"{url}?{query}").status_code, 400, query)

        ordenes = "/api/v1/compras/ordenes/"
        OrdenCompra.objects.filter(pk=self.oc2.pk).update(tipo_compra=OrdenCompra.TipoCompra.PRODUCTO_TERMINADO)
        self.assertEqual(ids(ordenes, "tipo_compra=PT"), {self.oc2.pk})
        self.assertEqual(ids(ordenes, "tipo_compra=mp"), {self.oc1.pk})
        self.assertEqual(client.get(f"{ordenes}?tipo_compra=XX").status_code, 400)

        # Sin empresa: lista vacía, sin 400 (#511). En recepciones, sin empresa no hay
        # códigos (#1510): 403, y la regla la cumple el superusuario sin empresa.
        sin_empresa = APIClient()
        sin_empresa.force_authenticate(user=self.sin_empresa)
        self.assertEqual(sin_empresa.get(f"{url}?almacen=x").status_code, 403)
        self.assertEqual(sin_empresa.get(f"{ordenes}?tipo_compra=XX").json(), [])
        su = APIClient()
        su.force_authenticate(user=Usuario.objects.create(username="su-se", email="su-se@nowhere.test", is_superuser=True))
        self.assertEqual(su.get(f"{url}?almacen=x").json(), [])

    def test_cumplimiento_cantidad(self):
        resp = self._get()

        self.assertEqual(resp.status_code, 200, resp.content)
        kpi = resp.data["cumplimiento_cantidad"]
        self.assertTrue(kpi["disponible"])
        self.assertEqual(kpi["cantidad_ordenada"], Decimal("15"))  # 10 + 5
        # Recibido NETO (#381): 6 + 5 menos 2 rechazados por Calidad.
        self.assertEqual(kpi["cantidad_recibida"], Decimal("9"))
        self.assertAlmostEqual(kpi["pct"], 60.0, places=1)
        self.assertFalse(kpi["mezcla_unidades"])
        self.assertEqual(len(kpi["drill_down"]), 1)
        self.assertEqual(kpi["drill_down"][0]["oc_id"], self.oc1.pk)
        self.assertEqual(kpi["drill_down"][0]["cantidad_recibida"], Decimal("4"))
        self.assertFalse(kpi["drill_down_truncado"])

    def test_recepciones_parciales(self):
        resp = self._get()

        kpi = resp.data["recepciones_parciales"]
        self.assertEqual(kpi["ocs_parciales"], 1)
        self.assertEqual(kpi["ocs_recibidas_o_parciales"], 2)
        self.assertEqual(kpi["pct"], 50.0)

    def test_diferencia_precio(self):
        resp = self._get()

        kpi = resp.data["diferencia_precio"]
        self.assertTrue(kpi["disponible"])
        mxn = kpi["por_moneda"][0]
        self.assertEqual(mxn["moneda"], "MXN")
        self.assertEqual(mxn["costo_facturado"], Decimal("36.00"))  # 6 * 6.00
        self.assertEqual(mxn["costo_pactado_oc"], Decimal("30.00"))  # 6 * 5.00
        self.assertEqual(mxn["diferencia"], Decimal("6.00"))
        self.assertEqual(len(kpi["drill_down"]), 1)
        self.assertEqual(kpi["lineas_evaluadas"], 1)
        # #384: el drill-down no expone nombres de lookup de Django.
        self.assertEqual(
            set(kpi["drill_down"][0]),
            {"id", "factura_id", "factura_folio", "producto", "moneda", "precio_facturado", "precio_pactado",
             "diferencia_linea"},
        )

    def _factura_extra(self, **kwargs):
        factura = FacturaProveedor.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, proveedor=self.proveedor, oc=self.oc1,
            recepcion=self.rec1, moneda=self.moneda, **kwargs,
        )
        FacturaProveedorDetalle.objects.create(
            factura_proveedor=factura, oc_detalle=self.oc1_det, recepcion_detalle=self.rec1_det,
            producto=self.producto, cantidad=6, precio_unitario=Decimal("100.00"),
        )
        return factura

    def test_diferencia_precio_ignora_borradores_e_inactivas(self):
        """#379: solo facturas Registradas y activas."""
        self._factura_extra(estatus=FacturaProveedor.FacturaProveedorStatus.BORRADOR)
        self._factura_extra(estatus=FacturaProveedor.FacturaProveedorStatus.REGISTRADA, activo=False)

        kpi = self._get().data["diferencia_precio"]

        self.assertEqual(kpi["por_moneda"][0]["costo_facturado"], Decimal("36.00"))
        self.assertEqual(kpi["lineas_evaluadas"], 1)

    def test_diferencia_precio_sin_lineas_se_distingue_de_diferencia_cero(self):
        """#383: ``lineas_evaluadas`` = 0 cuando no hubo nada que evaluar."""
        FacturaProveedor.objects.filter(empresa=self.empresa).update(
            estatus=FacturaProveedor.FacturaProveedorStatus.BORRADOR
        )

        kpi = self._get().data["diferencia_precio"]

        self.assertEqual(kpi["lineas_evaluadas"], 0)
        self.assertEqual(kpi["por_moneda"], [])

    def test_material_rechazado(self):
        resp = self._get()

        kpi = resp.data["material_rechazado"]
        self.assertTrue(kpi["disponible"])
        self.assertEqual(kpi["cantidad_rechazada"], Decimal("2"))
        self.assertEqual(kpi["por_moneda"], [{"moneda": "MXN", "valor_rechazado": Decimal("10.00")}])  # 2 * 5.00
        self.assertEqual(kpi["drill_down"][0]["motivo_rechazo"], "Material defectuoso")
        self.assertEqual(kpi["drill_down"][0]["recepcion_folio"], "RC-1")
        self.assertEqual(kpi["drill_down"][0]["producto"], "Insumo Test")

    # --- helpers para armar más datos --------------------------------------

    def _oc(self, empresa=None, sucursal=None, proveedor=None, moneda=None, estatus=None, fecha_oc=None, usuario=None):
        return OrdenCompra.objects.create(
            empresa=empresa or self.empresa, sucursal=sucursal or self.sucursal,
            proveedor=proveedor or self.proveedor, moneda=moneda or self.moneda,
            usuario=usuario or self.usuario, fecha_oc=fecha_oc or timezone.now().date(),
            estatus=estatus or OrdenCompra.EstatusOrdenCompra.AUTORIZADA,
        )

    def _linea_recibida(self, oc, producto=None, cantidad=10, recibida=10, precio="5.00", folio=None,
                        tipo_origen=None, rechazada=0, resultado="rechazo", empresa=None, sucursal=None, almacen=None):
        """OC detalle + recepción + renglón recibido (+ rechazo de Calidad si ``rechazada``)."""
        producto = producto or self.producto
        det = OrdenCompraDetalle.objects.create(
            orden_compra=oc, producto=producto, sucursal=sucursal or self.sucursal, cantidad=cantidad,
            precio=Decimal(precio),
        )
        rec = Recepcion.objects.create(
            orden_compra=None if tipo_origen == Recepcion.TipoOrigen.ORDEN_PRODUCCION else oc,
            tipo_origen=tipo_origen or Recepcion.TipoOrigen.ORDEN_COMPRA,
            empresa=empresa or self.empresa, sucursal=sucursal or self.sucursal, proveedor=oc.proveedor,
            almacen=almacen or self.almacen, usuario=oc.usuario,
            folio=folio or f"RC-X{Recepcion.objects.count() + 100}", fecha_recepcion=timezone.now(),
            estatus=Recepcion.EstatusRecepcion.RECIBIDA,
        )
        rec_det = RecepcionDetalle.objects.create(
            recepcion=rec,
            orden_compra_detalle=None if tipo_origen == Recepcion.TipoOrigen.ORDEN_PRODUCCION else det,
            producto=producto, cantidad_recibida=recibida,
        )
        if rechazada:
            inspeccion = CalidadInspeccion.objects.create(
                recepcion=rec, inspector=self.inspector, fecha=timezone.localdate(), estado="rechazada",
            )
            CalidadInspeccionDetalle.objects.create(
                calidad_inspeccion=inspeccion, recepcion_detalle=rec_det, cantidad_inspeccionada=recibida,
                cantidad_aprobada=recibida - rechazada, cantidad_rechazada=rechazada, resultado=resultado,
                motivo_rechazo="Prueba",
            )
        return det, rec, rec_det

    def _documentos_de_otra_empresa(self):
        sucursal = Sucursal.objects.create(empresa=self.otra, codigo="GDL", nombre="GDL")
        almacen = Almacen.objects.create(empresa=self.otra, sucursal=sucursal, codigo="ALG", nombre="Almacen G")
        usuario = Usuario.objects.create(username="ug", email="ug@globex.test", empresa=self.otra)
        producto = Producto.objects.create(tipo=_tipo_producto(), empresa=self.otra, nombre="Insumo G")
        oc = self._oc(empresa=self.otra, sucursal=sucursal, usuario=usuario, estatus=OrdenCompra.EstatusOrdenCompra.PARCIALMENTE_RECIBIDA)
        return self._linea_recibida(
            oc, producto=producto, cantidad=100, recibida=100, rechazada=40, folio="RC-GLOBEX",
            empresa=self.otra, sucursal=sucursal, almacen=almacen,
        )

    # --- #384/#380: aislamiento y superusuario -------------------------------

    def test_otra_empresa_no_contamina_los_totales(self):
        self._documentos_de_otra_empresa()

        data = self._get().data

        # Si hubiera fuga cross-tenant los totales cambiarían.
        self.assertEqual(data["cumplimiento_cantidad"]["cantidad_ordenada"], Decimal("15"))
        self.assertEqual(data["cumplimiento_cantidad"]["cantidad_recibida"], Decimal("9"))
        self.assertEqual(data["material_rechazado"]["cantidad_rechazada"], Decimal("2"))
        self.assertEqual(data["recepciones_parciales"]["ocs_recibidas_o_parciales"], 2)

    def test_usuario_sin_empresa_no_ve_nada(self):
        # #1510: sin empresa no hay códigos, 403; el superusuario sin empresa no ve nada.
        self.assertEqual(self._get(self.sin_empresa).status_code, 403)
        resp = self._get(Usuario.objects.create(username="su-se", email="su-se@nowhere.test", is_superuser=True))

        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.data["cumplimiento_cantidad"]["disponible"])

    def test_superusuario_con_empresa_solo_ve_su_empresa_como_el_listado(self):
        self._documentos_de_otra_empresa()
        root = Usuario.objects.create(
            username="root", email="root@acme.test", empresa=self.empresa, is_superuser=True, is_staff=True,
        )

        data = self._get(root).data

        self.assertEqual(data["cumplimiento_cantidad"]["cantidad_ordenada"], Decimal("15"))
        self.assertEqual(data["material_rechazado"]["cantidad_rechazada"], Decimal("2"))
        self.assertTrue(data["puede_ver_importes"])

    def test_superusuario_sin_empresa_no_recibe_ceros_como_disponibles(self):
        self._documentos_de_otra_empresa()
        root = Usuario.objects.create(username="root2", email="root2@nowhere.test", is_superuser=True, is_staff=True)

        data = self._get(root).data

        self.assertFalse(data["cumplimiento_cantidad"]["disponible"])
        self.assertFalse(data["puede_ver_importes"])  # #860

    # --- #357/#384/#390: parámetros -------------------------------------------

    def _get_q(self, query, user=None):
        client = APIClient()
        client.force_authenticate(user=user or self.usuario)
        return client.get(self.URL + query)

    def test_parametro_no_soportado_responde_400(self):
        resp = self._get_q("?almacen=999&meta_cumplimiento=95")

        self.assertEqual(resp.status_code, 400)
        self.assertIn("almacen", str(resp.data["parametros"]))
        self.assertIn("meta_cumplimiento", str(resp.data["parametros"]))

    def test_parametros_invalidos_responden_400(self):
        for query in ("?sucursal=x", "?fecha_desde=2026-99-01", "?fecha_desde=2026-02-01&fecha_hasta=2026-01-01"):
            self.assertEqual(self._get_q(query).status_code, 400, query)

    def test_filtros_de_sucursal_proveedor_y_fechas_se_aplican(self):
        otra_suc = Sucursal.objects.create(empresa=self.empresa, codigo="GDL", nombre="GDL")
        resp = self._get_q(f"?sucursal={otra_suc.pk}")
        self.assertEqual(resp.data["cumplimiento_cantidad"]["cantidad_ordenada"], 0)
        self.assertEqual(resp.data["filtros"]["sucursal"], otra_suc.pk)

        resp = self._get_q(f"?sucursal={self.sucursal.pk}&proveedor={self.proveedor.pk}")
        self.assertEqual(resp.data["cumplimiento_cantidad"]["cantidad_ordenada"], Decimal("15"))

        manana = (timezone.now().date() + timedelta(days=1)).isoformat()
        self.assertEqual(self._get_q(f"?fecha_desde={manana}").data["cumplimiento_cantidad"]["cantidad_ordenada"], 0)
        hoy = timezone.now().date().isoformat()
        self.assertEqual(
            self._get_q(f"?fecha_desde={hoy}&fecha_hasta={hoy}").data["cumplimiento_cantidad"]["cantidad_ordenada"],
            Decimal("15"),
        )

    # --- #381: neto y unidades ------------------------------------------------

    def test_rechazo_y_nueva_recepcion_sobre_la_misma_linea(self):
        """Tras rechazar 2 y recibir de nuevo 2, la OC 1 queda en 6 netas, no en 8 brutas."""
        RecepcionDetalle.objects.create(
            recepcion=self.rec1, orden_compra_detalle=self.oc1_det, producto=self.producto, cantidad_recibida=2,
        )

        kpi = self._get().data["cumplimiento_cantidad"]

        self.assertEqual(kpi["cantidad_recibida"], Decimal("11"))  # (6 + 2 - 2) + 5
        self.assertEqual(kpi["drill_down"][0]["cantidad_recibida"], Decimal("6"))

    def test_oc_parcial_con_recibido_bruto_completo_sigue_en_el_drill_down(self):
        """Como OC 126 del issue: 4 ordenadas, 4 recibidas, 2 rechazadas."""
        oc = self._oc(estatus=OrdenCompra.EstatusOrdenCompra.PARCIALMENTE_RECIBIDA)
        self._linea_recibida(oc, cantidad=4, recibida=4, rechazada=2)

        folios = [f["oc_id"] for f in self._get().data["cumplimiento_cantidad"]["drill_down"]]

        self.assertIn(oc.pk, folios)

    def test_cantidades_de_unidades_distintas_no_se_suman(self):
        from nucleo.models import UnidadMedida

        metros = UnidadMedida.objects.create(clave="MTR", nombre="Metro")
        piezas = UnidadMedida.objects.create(clave="PZA", nombre="Pieza")
        tela = Producto.objects.create(tipo=_tipo_producto(), empresa=self.empresa, nombre="Tela", unidad_medida=metros)
        boton = Producto.objects.create(tipo=_tipo_producto(), empresa=self.empresa, nombre="Botón", unidad_medida=piezas)
        oc = self._oc()
        self._linea_recibida(oc, producto=tela, cantidad=1000, recibida=500, rechazada=30)
        self._linea_recibida(oc, producto=boton, cantidad=10, recibida=10, rechazada=1)

        data = self._get().data

        cumplimiento = data["cumplimiento_cantidad"]
        self.assertTrue(cumplimiento["mezcla_unidades"])
        self.assertIsNone(cumplimiento["pct"])
        self.assertIsNone(cumplimiento["cantidad_ordenada"])
        por_unidad = {u["unidad"]: u for u in cumplimiento["por_unidad"]}
        self.assertEqual(por_unidad["MTR"]["cantidad_recibida"], Decimal("470"))
        self.assertEqual(por_unidad["PZA"]["cantidad_recibida"], Decimal("9"))
        self.assertIn(None, {u["unidad"] for u in cumplimiento["por_unidad"]})  # productos sin unidad
        rechazado = data["material_rechazado"]
        self.assertTrue(rechazado["mezcla_unidades"])
        self.assertIsNone(rechazado["cantidad_rechazada"])
        self.assertEqual({u["unidad"] for u in rechazado["por_unidad"]}, {"MTR", "PZA", None})

    # --- #382: qué es un rechazo ----------------------------------------------

    def test_rechazos_de_recepciones_de_produccion_no_cuentan(self):
        oc = self._oc()
        self._linea_recibida(
            oc, cantidad=5, recibida=5, rechazada=5, tipo_origen=Recepcion.TipoOrigen.ORDEN_PRODUCCION,
        )

        kpi = self._get().data["material_rechazado"]

        self.assertEqual(kpi["cantidad_rechazada"], Decimal("2"))
        self.assertEqual(kpi["drill_down_total"], 1)

    def test_solo_resultado_rechazo_cuenta_como_rechazado(self):
        oc = self._oc()
        self._linea_recibida(oc, cantidad=5, recibida=5, rechazada=3, resultado="liberado")
        self._linea_recibida(oc, cantidad=5, recibida=5, rechazada=4, resultado="concesion lazzar")

        kpi = self._get().data["material_rechazado"]

        self.assertEqual(kpi["cantidad_rechazada"], Decimal("2"))

    # --- #378: monedas ---------------------------------------------------------

    def test_valor_rechazado_y_diferencia_de_precio_se_separan_por_moneda(self):
        usd = Moneda.objects.create(codigo_iso="USD", nombre="Dólar")
        oc = self._oc(moneda=usd, estatus=OrdenCompra.EstatusOrdenCompra.PARCIALMENTE_RECIBIDA)
        det, rec, rec_det = self._linea_recibida(oc, cantidad=10, recibida=10, precio="2.00", rechazada=3)
        factura = FacturaProveedor.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, proveedor=self.proveedor, oc=oc, recepcion=rec,
            moneda=usd, estatus=FacturaProveedor.FacturaProveedorStatus.REGISTRADA,
        )
        FacturaProveedorDetalle.objects.create(
            factura_proveedor=factura, oc_detalle=det, recepcion_detalle=rec_det, producto=self.producto,
            cantidad=10, precio_unitario=Decimal("3.00"),
        )

        data = self._get().data

        valor = {m["moneda"]: m["valor_rechazado"] for m in data["material_rechazado"]["por_moneda"]}
        self.assertEqual(valor, {"MXN": Decimal("10.00"), "USD": Decimal("6.00")})
        precio = {m["moneda"]: m for m in data["diferencia_precio"]["por_moneda"]}
        self.assertEqual(precio["MXN"]["diferencia"], Decimal("6.00"))
        self.assertEqual(precio["USD"]["diferencia"], Decimal("10.00"))

    def test_factura_en_moneda_distinta_a_su_oc_no_se_compara(self):
        usd = Moneda.objects.create(codigo_iso="USD", nombre="Dólar")
        FacturaProveedor.objects.filter(empresa=self.empresa).update(moneda=usd)

        kpi = self._get().data["diferencia_precio"]

        self.assertEqual(kpi["lineas_evaluadas"], 0)
        self.assertEqual(kpi["lineas_moneda_distinta"], 1)
        self.assertEqual(kpi["por_moneda"], [])

    # --- #384: drill-downs truncados -------------------------------------------

    def test_drill_down_truncado_se_indica_y_el_orden_es_estable(self):
        oc = self._oc()
        for i in range(22):
            self._linea_recibida(oc, cantidad=5, recibida=5, rechazada=1, folio=f"RC-T{i:02d}")

        kpi = self._get().data["material_rechazado"]

        self.assertEqual(kpi["drill_down_total"], 23)  # 22 + el de setUp
        self.assertTrue(kpi["drill_down_truncado"])
        self.assertEqual(len(kpi["drill_down"]), 20)
        # Primero el de 2 piezas; los de 1 pieza van por id descendente (desempate).
        self.assertEqual(kpi["drill_down"][0]["cantidad_rechazada"], Decimal("2"))
        ids = [f["id"] for f in kpi["drill_down"][1:]]
        self.assertEqual(ids, sorted(ids, reverse=True))


class OrdenCompraKpisTests(TestCase):
    """``GET /ordenes/kpis/`` (EC-432): 3 de 4 KPIs son reales; ciclo_compra
    queda ``disponible: False`` -- el flujo Requisición → Solicitud de compra
    no se usa hoy, así que no hay fecha de requisición contra qué medir."""

    URL = "/api/v1/compras/ordenes/kpis/"

    @classmethod
    def setUpTestData(cls):
        regimen = SatRegimenFiscal.objects.create(codigo="601", descripcion="General de Ley")
        forma = SatFormaPago.objects.create(codigo="03", descripcion="Transferencia")
        metodo = SatMetodoPago.objects.create(codigo="PUE", descripcion="Pago en una sola exhibición")
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="MTY")
        cls.proveedor = Proveedor.objects.create(
            empresa=cls.empresa, nombre="Proveedor Test", moneda=cls.moneda, sat_regimen_fiscal=regimen,
            sat_forma_pago=forma, sat_metodo_pago=metodo, codigo="PROV-1", razon_social="Prov SA",
            telefono="8100000000", contacto_principal="Contacto", rfc="XAXX010101000", email="p@acme.test",
        )
        # Ve montos (admin de empresa): estos tests fijan los cálculos.
        cls.usuario = Usuario.objects.create(
            username="u@acme.test", email="u@acme.test", empresa=cls.empresa, sucursal_default=cls.sucursal,
            is_admin_empresa=True,
        )
        cls.sin_empresa = Usuario.objects.create(username="se", email="se@nowhere.test")

        tela = CategoriaProducto.objects.create(empresa=cls.empresa, nombre="Tela", codigo="TEL", descripcion="")
        hilo = CategoriaProducto.objects.create(empresa=cls.empresa, nombre="Hilo", codigo="HIL", descripcion="")
        cls.prod_tela = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Tela Azul", categoria_producto=tela)
        cls.prod_hilo = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Hilo Blanco", categoria_producto=hilo)

        hoy = timezone.now().date()

        # OC abierta (AUTORIZADA), no vencida.
        cls.oc_abierta = OrdenCompra.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, proveedor=cls.proveedor, moneda=cls.moneda,
            usuario=cls.usuario, fecha_oc=hoy, estatus=OrdenCompra.EstatusOrdenCompra.AUTORIZADA,
            gran_total=Decimal("1000.00"), fecha_entrega_estimada=hoy + timedelta(days=5),
        )
        OrdenCompraDetalle.objects.create(
            orden_compra=cls.oc_abierta, producto=cls.prod_tela, sucursal=cls.sucursal,
            cantidad=10, precio=Decimal("50.00"), importe=Decimal("500.00"),
        )
        OrdenCompraDetalle.objects.create(
            orden_compra=cls.oc_abierta, producto=cls.prod_hilo, sucursal=cls.sucursal,
            cantidad=10, precio=Decimal("50.00"), importe=Decimal("500.00"),
        )

        # OC vencida sin recibir (PARCIALMENTE_RECIBIDA, fecha ya pasada).
        cls.oc_vencida = OrdenCompra.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, proveedor=cls.proveedor, moneda=cls.moneda,
            usuario=cls.usuario, fecha_oc=hoy - timedelta(days=20),
            estatus=OrdenCompra.EstatusOrdenCompra.PARCIALMENTE_RECIBIDA,
            gran_total=Decimal("300.00"), fecha_entrega_estimada=hoy - timedelta(days=3),
        )
        OrdenCompraDetalle.objects.create(
            orden_compra=cls.oc_vencida, producto=cls.prod_tela, sucursal=cls.sucursal,
            cantidad=5, precio=Decimal("60.00"), importe=Decimal("300.00"),
        )

        # OC recibida (cerrada): no cuenta como abierta ni como vencida.
        OrdenCompra.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, proveedor=cls.proveedor, moneda=cls.moneda,
            usuario=cls.usuario, fecha_oc=hoy - timedelta(days=30),
            estatus=OrdenCompra.EstatusOrdenCompra.RECIBIDA,
            gran_total=Decimal("999.00"), fecha_entrega_estimada=hoy - timedelta(days=25),
        )

    def _get(self, user=None):
        client = APIClient()
        client.force_authenticate(user=user or self.usuario)
        return client.get(self.URL)

    def _sin_contabilidad(self):
        return Usuario.objects.create(
            username="almacen@acme.test", email="almacen@acme.test", empresa=self.empresa,
            sucursal_default=self.sucursal,
        )

    def test_sin_permiso_de_contabilidad_no_ve_montos(self):
        """#373: mismos campos ocultos que el listado de OC."""
        data = self._get(self._sin_contabilidad()).json()

        self.assertNotIn("monto", data["ocs_abiertas"])
        self.assertTrue(all("monto" not in f for f in data["ocs_abiertas"]["por_estatus"]))
        self.assertIn("total", data["ocs_abiertas"])
        self.assertEqual(data["gasto_por_categoria"], {"disponible": False, "motivo": "Sin permiso de contabilidad."})

    def test_ocs_abiertas(self):
        resp = self._get()

        self.assertEqual(resp.status_code, 200, resp.content)
        kpi = resp.data["ocs_abiertas"]
        self.assertTrue(kpi["disponible"])
        self.assertEqual(kpi["total"], 2)  # abierta + vencida (ambas en estatus abierto)
        self.assertEqual(kpi["por_moneda"], [{"moneda": "MXN", "total": 2, "monto": Decimal("1300.00")}])
        self.assertNotIn("monto", kpi)

    def test_ocs_vencidas_sin_recibir(self):
        resp = self._get()

        kpi = resp.data["ocs_vencidas_sin_recibir"]
        self.assertTrue(kpi["disponible"])
        self.assertEqual(kpi["total"], 1)
        self.assertEqual(kpi["drill_down"][0]["oc_id"], self.oc_vencida.pk)
        self.assertEqual(kpi["drill_down"][0]["dias_vencida"], 3)

    def test_parametros_no_soportados_responden_400(self):
        """#950: ``ordenes/kpis/`` no acepta filtros; un parámetro → 400, como
        ``recepciones/kpis/``, también sin empresa."""
        for user in (self.usuario, self.sin_empresa):
            for params in ("parametro_inventado=1", "sucursal=1", "fecha_desde=2026-01-01"):
                with self.subTest(user=user.username, params=params):
                    client = APIClient()
                    client.force_authenticate(user=user)
                    resp = client.get(f"{self.URL}?{params}")
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertIn("parametros", resp.json())
        self.assertEqual(self._get().status_code, 200)

    def test_ciclo_compra_no_disponible(self):
        resp = self._get()
        self.assertFalse(resp.data["ciclo_compra"]["disponible"])

    def test_gasto_por_categoria(self):
        resp = self._get()

        categorias = {c["categoria"]: c["monto"] for c in resp.data["gasto_por_categoria"]["categorias"]}
        self.assertEqual(categorias["Tela"], Decimal("800.00"))  # 500 (abierta) + 300 (vencida)
        self.assertEqual(categorias["Hilo"], Decimal("500.00"))

    def test_montos_de_oc_en_otra_moneda_no_se_suman(self):
        """#374: una OC en USD va en su propia fila, no dentro del total MXN."""
        usd = Moneda.objects.create(codigo_iso="USD", nombre="Dólar")
        oc = OrdenCompra.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, proveedor=self.proveedor, moneda=usd,
            usuario=self.usuario, fecha_oc=timezone.now().date(),
            estatus=OrdenCompra.EstatusOrdenCompra.PARCIALMENTE_RECIBIDA, gran_total=Decimal("94838.16"),
        )
        OrdenCompraDetalle.objects.create(
            orden_compra=oc, producto=self.prod_tela, sucursal=self.sucursal,
            cantidad=1, precio=Decimal("94838.16"), importe=Decimal("94838.16"),
        )

        data = self._get().data

        abiertas = {m["moneda"]: m for m in data["ocs_abiertas"]["por_moneda"]}
        self.assertEqual(abiertas["MXN"]["monto"], Decimal("1300.00"))
        self.assertEqual(abiertas["USD"]["monto"], Decimal("94838.16"))
        self.assertEqual(data["ocs_abiertas"]["total"], 3)
        por_estatus = {(f["estatus"], f["moneda"]): f["monto"] for f in data["ocs_abiertas"]["por_estatus"]}
        self.assertEqual(por_estatus[(4, "USD")], Decimal("94838.16"))
        self.assertEqual(por_estatus[(4, "MXN")], Decimal("300.00"))
        gasto = {(c["categoria"], c["moneda"]): c["monto"] for c in data["gasto_por_categoria"]["categorias"]}
        self.assertEqual(gasto[("Tela", "MXN")], Decimal("800.00"))
        self.assertEqual(gasto[("Tela", "USD")], Decimal("94838.16"))

    def test_usuario_sin_empresa_no_ve_nada(self):
        resp = self._get(self.sin_empresa)

        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.data["ocs_abiertas"]["disponible"])
        self.assertFalse(resp.data["puede_ver_importes"])

    def test_superusuario_sin_empresa_no_recibe_ceros_como_disponibles(self):
        # #861: mismo criterio que recepciones y proveedores (#834).
        root = Usuario.objects.create(username="root", email="root@nowhere.test", is_superuser=True, is_staff=True)

        data = self._get(root).data

        self.assertFalse(data["ocs_abiertas"]["disponible"])
        self.assertEqual(data["ocs_abiertas"]["motivo"], "Usuario sin empresa asignada.")
        self.assertFalse(data["puede_ver_importes"])



class OrdenCompraPedidosSeriesRendimientoTests(TestCase):
    """OC: referencia opcional, varios pedidos, serie de folio por tipo de compra
    (MP -> ORDEN_COMPRA/OC, PT -> ORDEN_COMPRA_PT/O) y alta/edición/aceptación sin N+1."""

    @classmethod
    def setUpTestData(cls):
        from ventas.models import Pedido
        regimen = SatRegimenFiscal.objects.create(codigo="601", descripcion="General")
        forma = SatFormaPago.objects.create(codigo="03", descripcion="Transferencia")
        metodo = SatMetodoPago.objects.create(codigo="PUE", descripcion="Una exhibición")
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.otra = Empresa.objects.create(codigo="globex", razon_social="Globex SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="MTY")
        cls.proveedor = Proveedor.objects.create(
            empresa=cls.empresa, nombre="P1", moneda=cls.moneda, sat_regimen_fiscal=regimen,
            sat_forma_pago=forma, sat_metodo_pago=metodo, codigo="P1", razon_social="P1",
            telefono="8100000000", contacto_principal="Ana", rfc="XAXX010101000", email="p1@p.test",
        )
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Tela")
        # PT se compra por SKU (#792): una variante comprable para las O.
        cls.variante_pt = ProductoVariante.objects.create(
            producto=Producto.objects.create(
                empresa=cls.empresa, nombre="Camisa", tipo=_tipo_producto(),
            ),
            empresa=cls.empresa, color=Color.objects.create(nombre="Negro", codigo="NEG", codigo_hex="#000000"),
            sku="CAM-PT", precio_base="1",
        )
        cls.usuario = Usuario.objects.create(
            username="compras", email="c@acme.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        from terceros.models import Cliente
        cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente")
        cliente_ajeno = Cliente.objects.create(empresa=cls.otra, nombre="Cliente X")
        cls.pedidos = [
            Pedido.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, cliente=cliente, moneda=cls.moneda, folio=f"PED-{i}")
            for i in range(3)
        ]
        cls.pedido_ajeno = Pedido.objects.create(
            empresa=cls.otra, sucursal=Sucursal.objects.create(empresa=cls.otra, codigo="GX", nombre="GX"),
            cliente=cliente_ajeno, moneda=cls.moneda, folio="PED-X",
        )
        SerieFolio.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, tipo_documento="ORDEN_COMPRA", serie="OC", relleno_ceros=4,
        )
        SerieFolio.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, tipo_documento="ORDEN_COMPRA_PT", serie="O", relleno_ceros=4,
        )
        # Autorizar exige almacén destino (#1853, EC-796).
        cls.almacen = Almacen.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, codigo="ALM", nombre="Almacen")

    def setUp(self):
        self.client_api = APIClient()
        self.client_api.force_authenticate(user=self.usuario)

    def _renglones(self, n=1):
        return [{"producto": self.producto.pk, "cantidad": 2, "precio": "10.00"} for _ in range(n)]

    def _crear(self, header=None, n=1):
        detalle = self._renglones(n)
        if (header or {}).get("tipo_compra") == "PT":
            detalle = [{"producto_variante": self.variante_pt.pk, "cantidad": 2, "precio": "10.00"} for _ in range(n)]
        body = {"orden_compra": {"proveedor": self.proveedor.pk, **(header or {})}, "detalle": detalle}
        return self.client_api.post(f"{ORDENES_URL}onboarding/", body, format="json")

    def test_referencia_es_opcional(self):
        resp = self._crear()

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertIsNone(resp.json()["orden_compra"]["referencia"])
        self.assertEqual(self._crear({"referencia": ""}).status_code, 200)

    def test_una_oc_surte_varios_pedidos(self):
        ids = [p.pk for p in self.pedidos]
        resp = self._crear({"pedidos": ids})

        self.assertEqual(resp.status_code, 200, resp.content)
        oc = resp.json()["orden_compra"]
        self.assertEqual(oc["pedidos"], ids)
        self.assertEqual([p["folio"] for p in oc["pedidos_vinculados"]], ["PED-0", "PED-1", "PED-2"])
        self.assertEqual(oc["pedido"], ids[0])  # el FK legado refleja el primero
        detalle = self.client_api.get(f"{ORDENES_URL}{oc['id']}/").json()
        self.assertEqual(detalle["pedidos"], ids)
        listado = self.client_api.get(ORDENES_URL).json()
        filas = listado["results"] if isinstance(listado, dict) else listado
        self.assertEqual(filas[0]["pedidos"], ids)

    def test_pedido_unico_legado_se_refleja_en_pedidos(self):
        oc = self._crear({"pedido": self.pedidos[1].pk}).json()["orden_compra"]

        self.assertEqual(oc["pedido"], self.pedidos[1].pk)
        self.assertEqual(oc["pedidos"], [self.pedidos[1].pk])

    def test_editar_reemplaza_y_vacia_los_pedidos(self):
        oc = self._crear({"pedidos": [self.pedidos[0].pk, self.pedidos[1].pk]}).json()["orden_compra"]
        resp = self.client_api.put(
            f"{ORDENES_URL}{oc['id']}/", {"pedidos": [self.pedidos[2].pk]}, format="json",
        )
        self.assertEqual(resp.json()["orden_compra"]["pedidos"], [self.pedidos[2].pk])
        # Sin ``pedidos`` en el body no se tocan.
        resp = self.client_api.put(f"{ORDENES_URL}{oc['id']}/", {"observaciones": "x"}, format="json")
        self.assertEqual(resp.json()["orden_compra"]["pedidos"], [self.pedidos[2].pk])
        resp = self.client_api.put(f"{ORDENES_URL}{oc['id']}/", {"pedidos": []}, format="json")
        self.assertEqual(resp.json()["orden_compra"]["pedidos"], [])
        self.assertIsNone(resp.json()["orden_compra"]["pedido"])

    def test_pedido_de_otra_empresa_se_rechaza(self):
        resp = self._crear({"pedidos": [self.pedidos[0].pk, self.pedido_ajeno.pk]})

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("pedidos", resp.json())
        self.assertEqual(OrdenCompra.objects.count(), 0)

    def test_oc_legada_con_solo_fk_pedido_se_lista_en_pedidos(self):
        oc = OrdenCompra.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, proveedor=self.proveedor, moneda=self.moneda,
            usuario=self.usuario, fecha_oc="2026-10-01", pedido=self.pedidos[0],
        )
        self.assertEqual(self.client_api.get(f"{ORDENES_URL}{oc.pk}/").json()["pedidos"], [self.pedidos[0].pk])

    def _aceptar(self, header=None):
        oc = self._crear({"almacen": self.almacen.pk, **(header or {})}).json()["orden_compra"]
        resp = self.client_api.post(f"{ORDENES_URL}{oc['id']}/aceptar/", {}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()["orden_compra"]

    def test_folio_por_tipo_de_compra(self):
        self.assertEqual(self._aceptar()["folio"], "OC-0001")
        self.assertEqual(self._aceptar({"tipo_compra": "MP"})["folio"], "OC-0002")
        pt = self._aceptar({"tipo_compra": "PT"})
        self.assertEqual(pt["folio"], "O-0001")
        self.assertEqual(pt["tipo_compra"], "PT")
        self.assertEqual(self._aceptar({"tipo_compra": "PT"})["folio"], "O-0002")
        self.assertEqual(self._aceptar()["folio"], "OC-0003")

    def test_folio_usa_las_series_con_el_nombre_real_de_la_bd(self):
        """#502: en la BD las series se llaman "Orden de Compra" / "Orden de Compra PT"."""
        SerieFolio.objects.filter(tipo_documento__in=["ORDEN_COMPRA", "ORDEN_COMPRA_PT"]).update(
            tipo_documento="Orden de Compra"
        )
        SerieFolio.objects.filter(serie="O").update(tipo_documento="Orden de Compra PT")

        self.assertEqual(self._aceptar()["folio"], "OC-0001")
        self.assertEqual(self._aceptar({"tipo_compra": "PT"})["folio"], "O-0001")

    def test_onboarding_con_folio_no_cambia_el_tipo_ni_borra_el_folio(self):
        """#504: la edición por onboarding respeta las mismas reglas que el PUT."""
        oc = self._aceptar()
        # El PUT regresa la OC a POR_AUTORIZAR conservando el folio: ya es editable por onboarding.
        self.client_api.put(f"{ORDENES_URL}{oc['id']}/", {"observaciones": "y"}, format="json")
        body = {"orden_compra_id": oc["id"], "orden_compra": {"tipo_compra": "PT"}}
        resp = self.client_api.post(f"{ORDENES_URL}onboarding/", body, format="json")

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("tipo_compra", resp.json())

        body = {"orden_compra_id": oc["id"], "orden_compra": {"observaciones": "x"}}
        resp = self.client_api.post(f"{ORDENES_URL}onboarding/", body, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(OrdenCompra.objects.get(pk=oc["id"]).folio, "OC-0001")

    def test_el_primer_pedido_siempre_coincide_con_pedido_aunque_vengan_desordenados(self):
        """#503: ``pedidos[0]`` == ``pedido`` y el orden es estable."""
        ids = [self.pedidos[2].pk, self.pedidos[0].pk, self.pedidos[1].pk]
        oc = self._crear({"pedidos": ids}).json()["orden_compra"]

        esperado = [ids[0]] + sorted(ids[1:])
        self.assertEqual(oc["pedido"], ids[0])
        self.assertEqual(oc["pedidos"], esperado)
        self.assertEqual(self.client_api.get(f"{ORDENES_URL}{oc['id']}/").json()["pedidos"], esperado)

    def test_pt_sin_serie_es_400_sin_folio_de_respaldo(self):
        """#1142/#1264: ya no hay folio de respaldo (``O-{empresa}-{id}``); sin serie PT
        activa, aceptar responde 400 y la OC queda como estaba."""
        SerieFolio.objects.filter(tipo_documento="ORDEN_COMPRA_PT").delete()
        oc = self._crear({"tipo_compra": "PT", "almacen": self.almacen.pk}).json()["orden_compra"]
        resp = self.client_api.post(f"{ORDENES_URL}{oc['id']}/aceptar/", {}, format="json")

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"folio": [
            "La sucursal no tiene serie de folios activa para Orden de Compra PT. Configúrala en Series y folios."]})
        self.assertEqual(OrdenCompra.objects.filter(pk=oc["id"]).values_list("folio", "estatus").get(),
                         (oc["folio"], oc["estatus"]))

    def test_tipo_compra_invalido_responde_400(self):
        self.assertEqual(self._crear({"tipo_compra": "XX"}).status_code, 400)

    def test_con_folio_no_se_puede_cambiar_el_tipo_de_compra(self):
        oc = self._aceptar()
        resp = self.client_api.put(f"{ORDENES_URL}{oc['id']}/", {"tipo_compra": "PT"}, format="json")

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("tipo_compra", resp.json())

    def test_totales_y_renglones_se_guardan_igual(self):
        resp = self._crear({"porcentaje_iva": "16.00"}, n=3)

        oc = resp.json()["orden_compra"]
        self.assertEqual(len(resp.json()["detalle"]), 3)
        self.assertEqual((oc["subtotal"], oc["total_iva"], oc["gran_total"], oc["total_piezas"]),
                         ("60.00", "9.60", "69.60", 6))
        # Los renglones nuevos siguen dejando historial.
        self.assertEqual(OrdenCompraDetalle.history.filter(orden_compra_id=oc["id"]).count(), 3)

    def _queries(self, fn):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as ctx:
            resp = fn()
        self.assertEqual(resp.status_code, 200, resp.content)
        return len(ctx)

    def test_queries_de_alta_y_aceptar_no_crecen_con_los_renglones(self):
        ids = [p.pk for p in self.pedidos]
        chico = self._queries(lambda: self._crear({"pedidos": ids}, n=2))
        grande = self._queries(lambda: self._crear({"pedidos": ids}, n=20))
        self.assertEqual(chico, grande)
        # Antes de la optimización: ~47 con 10 renglones. 23 hoy: el ``codigo_iso`` de
        # la moneda para ``tipo_cambio`` (379d5f0, #809) y el evento ``crear`` en la
        # bitácora (savepoint + INSERT + release; 28e6211). Medido igual con 2 y 20.
        self.assertLessEqual(grande, 23)

        def aceptar(n):
            oc_id = self._crear({"almacen": self.almacen.pk}, n=n).json()["orden_compra"]["id"]
            return self._queries(lambda: self.client_api.post(f"{ORDENES_URL}{oc_id}/aceptar/", {}, format="json"))

        aceptar_chico, aceptar_grande = aceptar(2), aceptar(20)
        self.assertEqual(aceptar_chico, aceptar_grande)
        # Costo fijo de 18: los 12 de la optimización más el evento de estatus en la
        # bitácora (3; 28e6211), ``necesidades.exists()`` de las pre-órdenes (1; d155e00) y el
        # candado y la revisión del folio (2; #1957).
        self.assertLessEqual(aceptar_grande, 18)

    def test_queries_de_edicion_no_crecen_con_los_pedidos(self):
        oc_id = self._crear({}, n=5).json()["orden_compra"]["id"]
        body = {"orden_compra_id": oc_id, "orden_compra": {"pedidos": [self.pedidos[0].pk]}, "detalle": self._renglones(5)}
        una = self._queries(lambda: self.client_api.post(f"{ORDENES_URL}onboarding/", body, format="json"))
        body["orden_compra"]["pedidos"] = [p.pk for p in self.pedidos]
        varias = self._queries(lambda: self.client_api.post(f"{ORDENES_URL}onboarding/", body, format="json"))
        self.assertLessEqual(varias, una + 2)


class OrdenCompraRutaCriticaTests(TestCase):
    """``ordenes/{id}/ruta-critica/``: fecha real de recibo + comentario, solo informativos."""

    @classmethod
    def setUpTestData(cls):
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")

        def tenant(codigo):
            empresa = Empresa.objects.create(codigo=codigo, razon_social=f"{codigo} SA")
            sucursal = Sucursal.objects.create(empresa=empresa, codigo=codigo[:3].upper(), nombre=codigo)
            usuario = Usuario.objects.create(
                username=f"a@{codigo}.test", email=f"a@{codigo}.test", empresa=empresa, sucursal_default=sucursal,
            )
            return empresa, sucursal, usuario

        cls.empresa, cls.sucursal, cls.usuario = tenant("acme-rc")
        cls.otra, cls.otra_sucursal, _ = tenant("globex-rc")

    def _oc(self, empresa=None, sucursal=None):
        return OrdenCompra.objects.create(
            empresa=empresa or self.empresa, sucursal=sucursal or self.sucursal, moneda=self.moneda,
            usuario=self.usuario, fecha_oc=timezone.localdate(), folio=f"OC-{OrdenCompra.objects.count()}",
        )

    def setUp(self):
        from seguridad.models import Permiso, UsuarioPermiso

        permiso = Permiso.objects.create(clave="E-COMPRAS-OC", nombre="Órdenes de compra")
        UsuarioPermiso.objects.create(
            usuario=self.usuario, permiso=permiso, tipo=UsuarioPermiso.TIPO_GRANT, empresa=self.empresa,
        )
        self.api = APIClient()
        self.api.force_authenticate(user=self.usuario)

    def _url(self, oc):
        return f"/api/v1/compras/ordenes/{oc.pk}/ruta-critica/"

    def test_patch_sin_permiso_es_403_y_get_sigue_abierto(self):
        oc = self._oc()
        sin_permiso = Usuario.objects.create(
            username="b@acme-rc.test", email="b@acme-rc.test", empresa=self.empresa,
            sucursal_default=self.sucursal,
        )
        api = APIClient()
        api.force_authenticate(user=sin_permiso)

        self.assertEqual(api.get(self._url(oc)).status_code, 200)
        self.assertEqual(api.patch(self._url(oc), {"comentarios": "x"}, format="json").status_code, 403)
        self.assertFalse(OrdenCompraRutaCritica.objects.exists())

    def test_get_sin_captura_devuelve_defaults_y_no_escribe(self):
        oc = self._oc()
        resp = self.api.get(self._url(oc))

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json(), {"oc_id": oc.pk, "fecha_real_recibo": None, "comentarios": None, "updated_at": None})
        self.assertFalse(OrdenCompraRutaCritica.objects.exists())

    def test_patch_guarda_audita_quien_y_no_toca_la_oc(self):
        oc = self._oc()
        antes = OrdenCompra.objects.filter(pk=oc.pk).values().get()
        historial = oc.history.count()

        resp = self.api.patch(
            self._url(oc), {"fecha_real_recibo": "2026-10-14", "comentarios": "  Llegó completo  "}, format="json",
        )

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["fecha_real_recibo"], "2026-10-14")
        self.assertEqual(resp.json()["comentarios"], "Llegó completo")
        self.assertEqual(OrdenCompra.objects.filter(pk=oc.pk).values().get(), antes)
        self.assertEqual(oc.history.count(), historial)
        self.assertFalse(Recepcion.objects.exists())
        evento = AuditoriaEvento.objects.get(accion="RUTA_CRITICA")
        self.assertEqual(evento.usuario, self.usuario)
        self.assertEqual(evento.id_registro, str(oc.pk))
        self.assertEqual(evento.despues_json["fecha_real_recibo"], "2026-10-14")
        self.assertIsNone(evento.antes_json["fecha_real_recibo"])

    def test_sin_cambios_no_audita_y_se_puede_limpiar(self):
        oc = self._oc()
        self.api.patch(self._url(oc), {"comentarios": "uno"}, format="json")
        self.api.patch(self._url(oc), {"comentarios": "uno"}, format="json")
        self.assertEqual(AuditoriaEvento.objects.filter(accion="RUTA_CRITICA").count(), 1)

        resp = self.api.patch(self._url(oc), {"comentarios": ""}, format="json")
        self.assertIsNone(resp.json()["comentarios"])
        self.assertEqual(AuditoriaEvento.objects.filter(accion="RUTA_CRITICA").count(), 2)

    def test_fecha_invalida_es_400(self):
        oc = self._oc()
        resp = self.api.patch(self._url(oc), {"fecha_real_recibo": "no-es-fecha"}, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(AuditoriaEvento.objects.filter(accion="RUTA_CRITICA").exists())

    def test_aislamiento_entre_empresas(self):
        ajena = self._oc(self.otra, self.otra_sucursal)

        self.assertEqual(self.api.get(self._url(ajena)).status_code, 404)
        self.assertEqual(self.api.patch(self._url(ajena), {"comentarios": "x"}, format="json").status_code, 404)
        self.assertFalse(OrdenCompraRutaCritica.objects.exists())

    def test_consultas_constantes(self):
        oc = self._oc()
        with self.assertNumQueries(2):
            self.api.get(self._url(oc))


class OrdenCompraVariantesPTTests(TestCase):
    """OC de PT por SKU: validación contra ``tipo_compra`` (#792), variante en
    las lecturas (#793), encuadre RFID por variante (#794) y límites por lista
    del onboarding (#795)."""

    @classmethod
    def setUpTestData(cls):
        from catalogo.models import Talla
        regimen = SatRegimenFiscal.objects.create(codigo="601", descripcion="General")
        forma = SatFormaPago.objects.create(codigo="03", descripcion="Transferencia")
        metodo = SatMetodoPago.objects.create(codigo="PUE", descripcion="Una exhibición")
        moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.empresa = Empresa.objects.create(codigo="acme-pt", razon_social="ACME SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="PT", nombre="PT")
        # Las compras PT solo se encuadran en el PRODUCTO TERMINADO (``ALM-00``, EC-1123).
        cls.almacen = Almacen.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, codigo="ALM-00", nombre="PRODUCTO TERMINADO",
            tipo_almacen=TipoAlmacen.PRODUCTO_TERMINADO,
        )
        cls.almacen_apartados = Almacen.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, codigo="ALM-150", nombre="APARTADOS",
            tipo_almacen=TipoAlmacen.PRODUCTO_TERMINADO,
        )
        cls.almacen_mp = Almacen.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, codigo="A", nombre="A")
        cls.proveedor = Proveedor.objects.create(
            empresa=cls.empresa, nombre="P1", moneda=moneda, sat_regimen_fiscal=regimen,
            sat_forma_pago=forma, sat_metodo_pago=metodo, codigo="P1", razon_social="P1",
            telefono="8100000000", contacto_principal="Ana", rfc="XAXX010101000", email="p1@p.test",
        )
        pt = _tipo_producto()
        color = Color.objects.create(nombre="Negro", codigo="NEG", codigo_hex="#000000")
        cls.producto = Producto.objects.create(empresa=cls.empresa, nombre="Camisa", tipo=pt)
        cls.ch, cls.g = [
            ProductoVariante.objects.create(
                producto=cls.producto, empresa=cls.empresa, color=color, talla=Talla.objects.create(nombre=t),
                sku=f"CAM-{t}", precio_base="1",
            )
            for t in ("CH", "G")
        ]
        cls.baja = ProductoVariante.objects.create(
            producto=cls.producto, empresa=cls.empresa, color=color, sku="CAM-X", precio_base="1", activo=False,
        )
        cls.usuario = Usuario.objects.create(
            username="pt", email="pt@acme.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )

    def setUp(self):
        self.api = APIClient()
        self.api.force_authenticate(user=self.usuario)

    def _crear(self, tipo, detalle):
        body = {"orden_compra": {"proveedor": self.proveedor.pk, "tipo_compra": tipo}, "detalle": detalle}
        return self.api.post(f"{ORDENES_URL}onboarding/", body, format="json")

    def _oc_pt(self):
        resp = self._crear("PT", [
            {"producto_variante": self.ch.pk, "cantidad": 10},
            {"producto_variante": self.g.pk, "cantidad": 10},
        ])
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def test_mp_con_sku_es_400(self):
        resp = self._crear("MP", [{"producto_variante": self.ch.pk, "cantidad": 1}])
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("detalle", resp.json())

    def test_pt_sin_sku_es_400_salvo_renglon_legado(self):
        resp = self._crear("PT", [{"producto": self.producto.pk, "cantidad": 1}])
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("detalle", resp.json())
        # OC legada (renglón sin variante de ese producto): editarla lo conserva.
        oc = OrdenCompra.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, proveedor=self.proveedor, moneda=self.proveedor.moneda,
            usuario=self.usuario, fecha_oc=timezone.now().date(), tipo_compra="PT",
        )
        OrdenCompraDetalle.objects.create(orden_compra=oc, producto=self.producto, sucursal=self.sucursal, cantidad=2)
        body = {"orden_compra_id": oc.pk, "orden_compra": {}, "detalle": [
            {"producto": self.producto.pk, "cantidad": 3}, {"producto_variante": self.g.pk, "cantidad": 1},
        ]}
        resp = self.api.post(f"{ORDENES_URL}onboarding/", body, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)

    def test_variante_inactiva_es_400(self):
        resp = self._crear("PT", [{"producto_variante": self.baja.pk, "cantidad": 1}])
        self.assertEqual(resp.status_code, 400, resp.content)

    def test_pasar_a_mp_con_renglones_por_sku_es_400(self):
        oc = self._oc_pt()["orden_compra"]
        resp = self.api.put(f"{ORDENES_URL}{oc['id']}/", {"tipo_compra": "MP"}, format="json")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("tipo_compra", resp.json())

    def test_lecturas_traen_sku_y_talla(self):
        data = self._oc_pt()
        self.assertEqual([(d["producto_variante_sku"], d["producto_variante_talla"]) for d in data["detalle"]],
                         [("CAM-CH", "CH"), ("CAM-G", "G")])
        detalles = self.api.get(f"{ORDENES_URL}{data['orden_compra']['id']}/").json()["detalles"]
        self.assertEqual([d["producto_variante_color"] for d in detalles], ["Negro", "Negro"])

    def test_rfid_asigna_el_tag_al_renglon_de_su_talla(self):
        # EC-982: una pieza por EPC; la talla sale de la etiqueta impresa.
        from wms.models import EtiquetaRFIDDetalle, EtiquetaRFIDImpresion

        impresion = EtiquetaRFIDImpresion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, producto=self.producto, producto_variante=self.g, cantidad=3,
        )
        epcs = [f"0A0B0C0D0E0F00000000000{i}" for i in range(3)]
        for epc in epcs:
            EtiquetaRFIDDetalle.objects.create(impresion=impresion, epc=epc, barcode_value="CAM-G")
        oc_id = self._oc_pt()["orden_compra"]["id"]
        url = "/api/v1/compras/recepcion-rfid-encuadres/"
        enc = self.api.post(url, {"tipo_origen": "OC", "orden_compra": oc_id, "almacen": self.almacen.pk}, format="json").json()
        for epc in epcs:
            resp = self.api.post(f"{url}{enc['id']}/lecturas/", {"epc": epc}, format="json")
            self.assertEqual(resp.status_code, 201, resp.content)
        resumen = self.api.get(f"{url}{enc['id']}/").json()["resumen"]
        self.assertEqual([(d["producto_variante_talla"], d["leido"]) for d in resumen["detalle"]],
                         [("CH", "0"), ("G", "3.0000")])

    URL_ENCUADRES = "/api/v1/compras/recepcion-rfid-encuadres/"

    def test_encuadre_de_compra_pt_en_alm00(self):
        oc_id = self._oc_pt()["orden_compra"]["id"]
        resp = self.api.post(
            self.URL_ENCUADRES, {"tipo_origen": "OC", "orden_compra": oc_id, "almacen": self.almacen.pk}, format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(resp.json()["almacen"], self.almacen.pk)

    def test_encuadre_de_compra_pt_fuera_de_alm00_es_400(self):
        # EC-1123: antes se creaba y al recibir fallaba con «El encuadre es de otro almacén.».
        oc_id = self._oc_pt()["orden_compra"]["id"]
        for almacen in (self.almacen_apartados, self.almacen_mp):
            with self.subTest(almacen=almacen.codigo):
                resp = self.api.post(
                    self.URL_ENCUADRES, {"tipo_origen": "OC", "orden_compra": oc_id, "almacen": almacen.pk},
                    format="json",
                )
                self.assertEqual(resp.status_code, 400, resp.content)
                # Misma forma que los demás 400 de ``almacen`` de este alta (texto plano).
                self.assertEqual(resp.json(), {
                    "almacen": "Las compras de producto terminado solo se reciben en el almacén PRODUCTO TERMINADO."})
        self.assertFalse(RecepcionRFIDEncuadre.objects.filter(orden_compra_id=oc_id).exists())

    def test_encuadre_en_almacen_sin_sucursal_o_inactivo_es_400(self):
        # Antes ambos pasaban y luego la recepción no podía ligar el encuadre.
        sin_sucursal = Almacen.objects.create(empresa=self.empresa, codigo="SS", nombre="Sin sucursal")
        inactivo = Almacen.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, codigo="IN", nombre="Inactivo", estatus="INACTIVO",
        )
        oc = OrdenCompra.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, proveedor=self.proveedor, moneda=self.proveedor.moneda,
            usuario=self.usuario, fecha_oc=timezone.localdate(), tipo_compra="MP",
        )
        casos = {
            "sin sucursal": (sin_sucursal, "Debe pertenecer a la misma sucursal de la orden."),
            "inactivo": (inactivo, "El almacén está inactivo."),
        }
        for caso, (almacen, mensaje) in casos.items():
            with self.subTest(caso=caso):
                resp = self.api.post(
                    self.URL_ENCUADRES, {"tipo_origen": "OC", "orden_compra": oc.pk, "almacen": almacen.pk},
                    format="json",
                )
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(resp.json(), {"almacen": mensaje})
        self.assertFalse(RecepcionRFIDEncuadre.objects.filter(orden_compra=oc).exists())

    def test_encuadre_de_compra_mp_no_cambia(self):
        oc = OrdenCompra.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, proveedor=self.proveedor, moneda=self.proveedor.moneda,
            usuario=self.usuario, fecha_oc=timezone.localdate(), tipo_compra="MP",
        )
        resp = self.api.post(
            self.URL_ENCUADRES, {"tipo_origen": "OC", "orden_compra": oc.pk, "almacen": self.almacen_mp.pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.content)

    def test_rfid_codigo_tag_obsoleto_sigue_partiendo_por_espacios(self):
        # Contrato anterior (``"EPC SKU"``): se conserva hasta que el frontend use ``epc``.
        oc_id = self._oc_pt()["orden_compra"]["id"]
        url = "/api/v1/compras/recepcion-rfid-encuadres/"
        enc = self.api.post(url, {"tipo_origen": "OC", "orden_compra": oc_id, "almacen": self.almacen.pk}, format="json").json()
        for i in range(3):
            resp = self.api.post(f"{url}{enc['id']}/lecturas/", {"codigo_tag": f"CAM-G EPC{i}"}, format="json")
            self.assertEqual(resp.status_code, 201, resp.content)
            self.assertIsNone(resp.json()["epc"])
            self.assertIsNone(resp.json()["etiqueta"])
        resumen = self.api.get(f"{url}{enc['id']}/").json()["resumen"]
        self.assertEqual([(d["producto_variante_talla"], d["leido"]) for d in resumen["detalle"]],
                         [("CH", "0"), ("G", "3.0000")])

    def test_onboarding_limita_y_busca_por_lista(self):
        busqueda = self.api.get(f"{ORDENES_URL}onboarding/", {
            "tipo_compra": "PT", "variante_q": "CAM-G", "producto_limit": 1, "proveedor_limit": 1,
        }).json()["busqueda"]
        self.assertEqual([v["sku"] for v in busqueda["variantes"]], ["CAM-G"])
        self.assertEqual((len(busqueda["proveedores"]), len(busqueda["productos"])), (1, 1))


class _EncuadreRFIDEPCFixture:
    """Dos empresas con etiquetas impresas y una OC de la empresa ``a`` con dos
    renglones (CH y G) y un encuadre pendiente (EC-982, también EC-998)."""

    URL = "/api/v1/compras/recepcion-rfid-encuadres/"
    EPC_G = "11112222333344445555AAAA"
    EPC_PRODUCTO = "11112222333344445555BBBB"
    EPC_B = "99998888777766665555CCCC"

    @classmethod
    def setUpTestData(cls):
        from catalogo.models import Talla
        from wms.models import EtiquetaRFIDDetalle, EtiquetaRFIDImpresion

        regimen = SatRegimenFiscal.objects.create(codigo="601", descripcion="General")
        forma = SatFormaPago.objects.create(codigo="03", descripcion="Transferencia")
        metodo = SatMetodoPago.objects.create(codigo="PUE", descripcion="Una exhibición")
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        color = Color.objects.create(nombre="Negro", codigo="NEG", codigo_hex="#000000")
        tallas = {t: Talla.objects.create(nombre=t) for t in ("CH", "G")}
        tipo = _tipo_producto()
        cls.t = {}
        for clave in ("a", "b"):
            empresa = Empresa.objects.create(codigo=f"ec982-{clave}", razon_social=f"EC982 {clave} SA")
            sucursal = Sucursal.objects.create(empresa=empresa, codigo=f"E9{clave}", nombre=f"Suc {clave}")
            # Segunda sucursal: las etiquetas se imprimen en una y se reciben en otra.
            otra_sucursal = Sucursal.objects.create(empresa=empresa, codigo=f"E9{clave}2", nombre=f"Suc {clave} 2")
            producto = Producto.objects.create(empresa=empresa, nombre=f"Camisa {clave}", tipo=tipo)
            variantes = {
                t: ProductoVariante.objects.create(
                    producto=producto, empresa=empresa, color=color, talla=talla,
                    sku=f"C982{clave}-{t}", precio_base="1",
                )
                for t, talla in tallas.items()
            }
            cls.t[clave] = {
                "empresa": empresa, "sucursal": sucursal, "otra_sucursal": otra_sucursal,
                "producto": producto, "variantes": variantes,
                "almacen": Almacen.objects.create(empresa=empresa, sucursal=sucursal, codigo="A", nombre="A"),
                "proveedor": Proveedor.objects.create(
                    empresa=empresa, nombre=f"P982{clave}", moneda=cls.moneda, sat_regimen_fiscal=regimen,
                    sat_forma_pago=forma, sat_metodo_pago=metodo, codigo=f"P982{clave}", razon_social="P",
                    telefono="8100000000", contacto_principal="Ana", rfc="XAXX010101000",
                    email=f"p982{clave}@p.test",
                ),
                "usuario": Usuario.objects.create(
                    username=f"ec982-{clave}", email=f"ec982-{clave}@ec982.test", empresa=empresa,
                    sucursal_default=sucursal, is_admin_empresa=True,
                ),
            }
        a, b = cls.t["a"], cls.t["b"]

        def etiqueta(t, epc, sucursal, variante=None):
            impresion = EtiquetaRFIDImpresion.objects.create(
                empresa=t["empresa"], sucursal=sucursal, producto=t["producto"], producto_variante=variante,
            )
            return EtiquetaRFIDDetalle.objects.create(impresion=impresion, epc=epc, barcode_value="X")

        cls.etiqueta_g = etiqueta(a, cls.EPC_G, a["otra_sucursal"], a["variantes"]["G"])
        cls.etiqueta_producto = etiqueta(a, cls.EPC_PRODUCTO, a["sucursal"])
        cls.etiqueta_b = etiqueta(b, cls.EPC_B, b["sucursal"], b["variantes"]["G"])

    def setUp(self):
        self.api = APIClient()
        self.api.force_authenticate(user=self.t["a"]["usuario"])
        t = self.t["a"]
        self.oc = OrdenCompra.objects.create(
            empresa=t["empresa"], sucursal=t["sucursal"], proveedor=t["proveedor"], moneda=self.moneda,
            usuario=t["usuario"], fecha_oc=timezone.localdate(), tipo_compra="PT",
        )
        self.renglon_ch, self.renglon_g = [
            OrdenCompraDetalle.objects.create(
                orden_compra=self.oc, producto=t["producto"], producto_variante=t["variantes"][talla],
                sucursal=t["sucursal"], cantidad=5,
            )
            for talla in ("CH", "G")
        ]
        self.encuadre = RecepcionRFIDEncuadre.objects.create(
            tipo_origen="OC", orden_compra=self.oc, empresa=t["empresa"], sucursal=t["sucursal"],
            proveedor=t["proveedor"], almacen=t["almacen"], usuario=t["usuario"], fecha_recepcion=timezone.now(),
        )

    def _leer(self, body):
        return self.api.post(f"{self.URL}{self.encuadre.pk}/lecturas/", body, format="json")

    def _leer_ok(self, body):
        resp = self._leer(body)
        self.assertEqual(resp.status_code, 201, resp.content)
        return resp.json()


class EncuadreRFIDLecturaEPCTests(_EncuadreRFIDEPCFixture, TestCase):
    """EC-982: ``lecturas/`` por ``epc`` resuelto con la etiqueta impresa por el
    ERP; ``codigo_tag`` queda obsoleto, con largo máximo y resolución determinista."""

    def test_epc_con_variante_va_al_renglon_de_su_talla(self):
        # Impresa en otra sucursal de la empresa: no hay filtro por sucursal.
        data = self._leer_ok({"epc": self.EPC_G})
        variante = self.t["a"]["variantes"]["G"]
        self.assertEqual(
            (data["epc"], data["codigo_tag"], data["etiqueta"], data["producto_variante"], data["producto"],
             data["orden_compra_detalle"], data["metadata"]["source"], data["metadata"]["resolved"]),
            (self.EPC_G, self.EPC_G, self.etiqueta_g.pk, variante.pk, variante.producto_id,
             self.renglon_g.pk, "EPC", True),
        )
        self.assertNotIn("motivo", data["metadata"])
        detalle = self.api.get(f"{self.URL}{self.encuadre.pk}/").json()
        self.assertEqual([(d["producto_variante_talla"], d["leido"]) for d in detalle["resumen"]["detalle"]],
                         [("CH", "0"), ("G", "1.0000")])
        self.assertEqual(detalle["lecturas"][0]["epc"], self.EPC_G)

    def test_epc_con_variante_inactiva_se_asigna_por_la_etiqueta(self):
        ProductoVariante.objects.filter(pk=self.t["a"]["variantes"]["G"].pk).update(activo=False)
        data = self._leer_ok({"epc": self.EPC_G})
        self.assertEqual(data["orden_compra_detalle"], self.renglon_g.pk)

    def test_epc_solo_con_producto_usa_la_regla_por_producto(self):
        # Sin variante: el primer renglón del producto, como un código de producto.
        data = self._leer_ok({"epc": self.EPC_PRODUCTO})
        self.assertEqual(
            (data["etiqueta"], data["producto"], data["producto_variante"], data["orden_compra_detalle"]),
            (self.etiqueta_producto.pk, self.t["a"]["producto"].pk, None, self.renglon_ch.pk),
        )

    def test_epc_en_op_va_al_renglon_de_su_variante(self):
        from nucleo.models import UnidadMedida
        from produccion.models import ListaMaterialBom, OrdenProduccion, OrdenProduccionDetalle

        t = self.t["a"]
        unidad = UnidadMedida.objects.create(clave="PZA-982", nombre="Pieza")
        op = OrdenProduccion.objects.create(empresa=t["empresa"], sucursal=t["sucursal"], folio_op="OP-982")
        renglones = {
            talla: OrdenProduccionDetalle.objects.create(
                op=op, producto_variante=t["variantes"][talla], cantidad=4, unidad=unidad,
                bom=ListaMaterialBom.objects.create(
                    empresa=t["empresa"], producto_variante=t["variantes"][talla], activo=True,
                ),
            )
            for talla in ("CH", "G")
        }
        self.encuadre = RecepcionRFIDEncuadre.objects.create(
            tipo_origen="OP", op=op, empresa=t["empresa"], sucursal=t["sucursal"], almacen=t["almacen"],
            usuario=t["usuario"], fecha_recepcion=timezone.now(),
        )
        data = self._leer_ok({"epc": self.EPC_G})
        self.assertEqual((data["orden_produccion_detalle"], data["orden_compra_detalle"]),
                         (renglones["G"].op_detalle_id, None))

    def test_epc_desconocido_se_guarda_sin_asignar(self):
        data = self._leer_ok({"epc": "dead-beef:0000 1111 2222 3333"})
        self.assertEqual(
            (data["epc"], data["codigo_tag"], data["etiqueta"], data["producto"], data["orden_compra_detalle"],
             data["metadata"]["resolved"], data["metadata"]["motivo"]),
            ("DEADBEEF0000111122223333", "DEADBEEF0000111122223333", None, None, None,
             False, "epc_no_registrado"),
        )
        resumen = self.api.get(f"{self.URL}{self.encuadre.pk}/").json()["resumen"]
        self.assertEqual(resumen["total_sin_asignar"], "1.0000")

    def test_epc_de_otra_empresa_es_como_uno_desconocido(self):
        data = self._leer_ok({"epc": self.EPC_B})
        self.assertEqual(
            (data["etiqueta"], data["producto"], data["producto_variante"], data["orden_compra_detalle"],
             data["metadata"]["motivo"]),
            (None, None, None, None, "epc_no_registrado"),
        )

    def test_ambos_o_ninguno_es_400(self):
        for body in ({}, {"epc": self.EPC_G, "codigo_tag": "C982a-G"}):
            with self.subTest(body=body):
                resp = self._leer(body)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn("epc", resp.json())
        self.assertFalse(self.encuadre.lecturas.exists())

    def test_epc_vacio_o_sin_hex_es_400(self):
        for epc in ("", "  ", "- : -"):
            with self.subTest(epc=epc):
                self.assertEqual(self._leer({"epc": epc}).status_code, 400)

    def test_epc_repetido_con_y_sin_relleno_es_400(self):
        self._leer_ok({"epc": self.EPC_G})
        for forma in (self.EPC_G, self.EPC_G.lower(), f"{self.EPC_G}00000000", "11:11-2222 3333444455 55AAAA"):
            with self.subTest(forma=forma):
                resp = self._leer({"epc": forma})
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(resp.json(), {"epc": "Este tag ya fue leído en este encuadre."})
        self.assertEqual(self.encuadre.lecturas.count(), 1)

    def test_epc_desconocido_repetido_es_400(self):
        self._leer_ok({"epc": "ABCDEF0123456789"})
        self.assertEqual(self._leer({"epc": "abcdef0123456789"}).status_code, 400)

    def test_codigo_tag_repetido_sigue_en_su_campo(self):
        self._leer_ok({"codigo_tag": "C982a-G"})
        self.assertEqual(self._leer({"codigo_tag": "C982a-G"}).json(),
                         {"codigo_tag": "Este tag ya fue leído en este encuadre."})

    def test_largo_mayor_al_del_modelo_es_400(self):
        for campo in ("codigo_tag", "epc"):
            with self.subTest(campo=campo):
                resp = self._leer({campo: "A" * 121})
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn(campo, resp.json())
        self.assertEqual(self._leer({"codigo_tag": "Z" * 120}).status_code, 201)

    @staticmethod
    def _al_final_del_heap(modelo, pk):
        # Un UPDATE escribe una tupla nueva al final: un seq scan o un bitmap scan
        # sin orden por pk devuelve primero la otra fila aunque esta tenga el id menor.
        modelo.objects.filter(pk=pk).update(nombre=F("nombre"))

    def test_codigo_tag_con_varias_coincidencias_es_determinista(self):
        # Gana la variante de id menor, sin importar el orden de las partes. La que
        # pierde va primero en el heap y en el índice de ``sku`` (``AA`` < ``ZZ``):
        # cualquier orden que no sea por pk la elegiría a ella.
        t = self.t["a"]
        gana = ProductoVariante.objects.create(
            producto=t["producto"], empresa=t["empresa"], sku="ZZ982", nombre="gana", precio_base="1", color=t["variantes"]["CH"].color,
        )
        ProductoVariante.objects.create(
            producto=t["producto"], empresa=t["empresa"], sku="AA982", nombre="pierde", precio_base="1", color=t["variantes"]["CH"].color,
        )
        self._al_final_del_heap(ProductoVariante, gana.pk)
        for i, codigo in enumerate(("AA982 ZZ982", "ZZ982,AA982")):
            with self.subTest(codigo=codigo):
                data = self._leer_ok({"codigo_tag": f"{codigo} T{i}"})
                self.assertEqual(data["producto_variante"], gana.pk)

    def test_codigo_de_producto_repetido_en_dos_productos_es_determinista(self):
        t = self.t["a"]
        tipo = t["producto"].tipo
        primero = Producto.objects.create(empresa=t["empresa"], nombre="Tela 1", tipo=tipo, codigo="T982")
        Producto.objects.create(empresa=t["empresa"], nombre="Tela 2", tipo=tipo, cod_proscai="T982")
        self._al_final_del_heap(Producto, primero.pk)
        data = self._leer_ok({"codigo_tag": "T982"})
        self.assertEqual(data["producto"], primero.pk)

    def test_epc_desconocido_con_y_sin_relleno_es_la_misma_pieza(self):
        epc = "ABCDEF0123456789ABCDEF01"
        for primero, segundo in ((f"{epc}00000000", epc), (epc, f"{epc}00000000"), (epc, f"00000000{epc}")):
            with self.subTest(primero=primero, segundo=segundo):
                self.encuadre.lecturas.all().delete()
                self._leer_ok({"epc": primero})
                resp = self._leer({"epc": segundo})
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(resp.json(), {"epc": "Este tag ya fue leído en este encuadre."})
                self.assertEqual(self.encuadre.lecturas.count(), 1)

    def test_epc_leido_antes_de_registrar_su_impresion_no_cuenta_doble(self):
        from wms.models import EtiquetaRFIDDetalle, EtiquetaRFIDImpresion

        t = self.t["a"]
        epc = "0123456789ABCDEF01234567"
        # El FX lo reporta con relleno a 128 bits antes de que exista la impresión.
        primera = self._leer_ok({"epc": f"{epc}00000000"})
        self.assertEqual(primera["metadata"]["motivo"], "epc_no_registrado")
        impresion = EtiquetaRFIDImpresion.objects.create(
            empresa=t["empresa"], sucursal=t["sucursal"], producto=t["producto"],
            producto_variante=t["variantes"]["G"],
        )
        EtiquetaRFIDDetalle.objects.create(impresion=impresion, epc=epc, barcode_value="X")
        resp = self._leer({"epc": epc})
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"epc": "Este tag ya fue leído en este encuadre."})
        self.assertEqual(self.encuadre.lecturas.count(), 1)

    def test_epc_de_una_etiqueta_ya_ligada_es_repetido(self):
        # La lectura ya ligada a la etiqueta cuenta aunque su codigo_tag no sea el EPC.
        RecepcionRFIDLectura.objects.create(
            encuadre=self.encuadre, codigo_tag="ligada-a-mano", etiqueta=self.etiqueta_g, cantidad_leida=Decimal("1"),
        )
        resp = self._leer({"epc": self.EPC_G})
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("epc", resp.json())

    def test_etiqueta_sin_producto_se_guarda_sin_asignar_con_motivo(self):
        from wms.models import EtiquetaRFIDDetalle, EtiquetaRFIDImpresion

        t = self.t["a"]
        impresion = EtiquetaRFIDImpresion.objects.create(empresa=t["empresa"], sucursal=t["sucursal"])
        etiqueta = EtiquetaRFIDDetalle.objects.create(impresion=impresion, epc="FEDCBA9876543210FEDCBA98", barcode_value="X")
        data = self._leer_ok({"epc": etiqueta.epc})
        self.assertEqual(
            (data["etiqueta"], data["producto"], data["orden_compra_detalle"],
             data["metadata"]["resolved"], data["metadata"]["motivo"]),
            (etiqueta.pk, None, None, False, "etiqueta_sin_producto"),
        )

    def test_lectura_por_epc_no_crece_en_consultas(self):
        with CaptureQueriesContext(connection) as por_codigo:
            self._leer_ok({"codigo_tag": "C982a-G"})
        with CaptureQueriesContext(connection) as por_epc:
            self._leer_ok({"epc": self.EPC_G})
        # Las 2 fijas de "pieza única por orden" (#1453, ``_exigir_epc_libre_en_la_orden``)
        # van en los dos caminos desde #1484.
        self.assertLessEqual(len(por_epc), len(por_codigo) + 2)

    def test_codigo_tag_de_otro_encuadre_vigente_de_la_misma_orden(self):
        """#1484: por ``codigo_tag`` (obsoleto) tampoco se cuenta en dos encuadres."""
        t = self.t["a"]
        otro = RecepcionRFIDEncuadre.objects.create(
            tipo_origen="OC", orden_compra=self.oc, empresa=t["empresa"], sucursal=t["sucursal"],
            proveedor=t["proveedor"], almacen=t["almacen"], usuario=t["usuario"], fecha_recepcion=timezone.now(),
        )
        resp = self.api.post(f"{self.URL}{otro.pk}/lecturas/", {"codigo_tag": "C982a-G"}, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        resp = self._leer({"codigo_tag": "C982a-G"})
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(
            resp.json(), {"codigo_tag": f"Esta pieza ya se leyó en el encuadre {otro.pk} de la misma orden."})
        RecepcionRFIDEncuadre.objects.filter(pk=otro.pk).update(estatus=RecepcionRFIDEncuadre.Estatus.CANCELADO)
        self._leer_ok({"codigo_tag": "C982a-G"})


class EncuadreRFIDLecturasLoteTests(_EncuadreRFIDEPCFixture, TestCase):
    """EC-998: ``lecturas/`` con ``{"epcs": [...]}``. Repetidos y piezas de otro
    encuadre vigente de la misma orden se rechazan por pieza y el resto se guarda;
    los errores de estructura rechazan la tanda y no guardan nada."""

    REPETIDO = "Este tag ya fue leído en este encuadre."
    DESCONOCIDO = "ABCDEF0123456789ABCDEF01"
    CAMPOS_CREADA = {
        "id", "codigo_tag", "epc", "orden_compra_detalle", "orden_produccion_detalle",
        "producto_nombre", "producto_variante_nombre", "metadata", "created_at",
    }

    def _lote(self, epcs, encuadre=None, **extra):
        encuadre = encuadre or self.encuadre
        return self.api.post(f"{self.URL}{encuadre.pk}/lecturas/", {"epcs": epcs, **extra}, format="json")

    def _lote_ok(self, epcs, encuadre=None):
        resp = self._lote(epcs, encuadre)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def _otro_encuadre(self, estatus=RecepcionRFIDEncuadre.Estatus.PENDIENTE):
        t = self.t["a"]
        return RecepcionRFIDEncuadre.objects.create(
            tipo_origen="OC", orden_compra=self.oc, empresa=t["empresa"], sucursal=t["sucursal"],
            proveedor=t["proveedor"], almacen=t["almacen"], usuario=t["usuario"], fecha_recepcion=timezone.now(),
            estatus=estatus,
        )

    def test_todas_validas_se_resuelven_como_una_por_una(self):
        epcs = [self.EPC_G, self.EPC_PRODUCTO, self.DESCONOCIDO, self.EPC_B]
        data = self._lote_ok(epcs)
        self.assertEqual(data["rechazadas"], [])
        self.assertEqual([set(c) for c in data["creadas"]], [self.CAMPOS_CREADA] * 4)
        # Lo mismo que cada EPC por ``{epc}`` en otro encuadre de la misma OC (cancelado
        # el de la tanda, para que la pieza quede libre).
        RecepcionRFIDEncuadre.objects.filter(pk=self.encuadre.pk).update(estatus=RecepcionRFIDEncuadre.Estatus.CANCELADO)
        self.encuadre = self._otro_encuadre()
        campos = sorted(self.CAMPOS_CREADA - {"id", "created_at"})
        for epc, creada in zip(epcs, data["creadas"]):
            with self.subTest(epc=epc):
                una = self._leer_ok({"epc": epc})
                self.assertEqual({c: creada[c] for c in campos}, {c: una[c] for c in campos})
        guardadas = list(RecepcionRFIDLectura.objects.filter(pk__in=[c["id"] for c in data["creadas"]]).order_by("id"))
        self.assertEqual([g.etiqueta_id for g in guardadas],
                         [self.etiqueta_g.pk, self.etiqueta_producto.pk, None, None])

    def test_tanda_en_op_va_al_renglon_de_su_variante(self):
        from nucleo.models import UnidadMedida
        from produccion.models import ListaMaterialBom, OrdenProduccion, OrdenProduccionDetalle

        t = self.t["a"]
        unidad = UnidadMedida.objects.create(clave="PZA-998", nombre="Pieza")
        op = OrdenProduccion.objects.create(empresa=t["empresa"], sucursal=t["sucursal"], folio_op="OP-998")
        renglones = {
            talla: OrdenProduccionDetalle.objects.create(
                op=op, producto_variante=t["variantes"][talla], cantidad=4, unidad=unidad,
                bom=ListaMaterialBom.objects.create(empresa=t["empresa"], producto_variante=t["variantes"][talla], activo=True),
            )
            for talla in ("CH", "G")
        }
        encuadre = RecepcionRFIDEncuadre.objects.create(
            tipo_origen="OP", op=op, empresa=t["empresa"], sucursal=t["sucursal"], almacen=t["almacen"],
            usuario=t["usuario"], fecha_recepcion=timezone.now(),
        )
        data = self._lote_ok([self.EPC_G, self.EPC_PRODUCTO], encuadre)
        self.assertEqual(
            [(c["orden_produccion_detalle"], c["orden_compra_detalle"]) for c in data["creadas"]],
            [(renglones["G"].op_detalle_id, None), (renglones["CH"].op_detalle_id, None)],
        )

    def test_repetidos_en_la_tanda_en_cualquier_forma(self):
        epcs = [
            self.EPC_G, self.EPC_G.lower(), f"{self.EPC_G}00000000", "11:11-2222 3333444455 55AAAA",
            self.DESCONOCIDO, f"00000000{self.DESCONOCIDO}",
        ]
        data = self._lote_ok(epcs)
        self.assertEqual([c["codigo_tag"] for c in data["creadas"]], [self.EPC_G, self.DESCONOCIDO])
        self.assertEqual(
            data["rechazadas"],
            [{"epc": e, "motivo": "repetido_en_tanda", "mensaje": self.REPETIDO} for e in (epcs[1:4] + epcs[5:])],
        )
        self.assertEqual(self.encuadre.lecturas.count(), 2)

    def test_epc_con_espacios_se_resuelve_y_se_regresa_tal_cual(self):
        epcs = [f"  {self.EPC_G}\t", f" {self.EPC_G} ", " - : ", self.EPC_PRODUCTO]
        resp = self._lote(epcs)
        # Solo espacios y separadores: EPC vacío, la tanda completa.
        self.assertEqual(resp.json(), {"epcs": {"2": ["EPC vacío."]}})
        epcs.pop(2)
        data = self._lote_ok(epcs)
        self.assertEqual([c["codigo_tag"] for c in data["creadas"]], [self.EPC_G, self.EPC_PRODUCTO])
        self.assertEqual(data["creadas"][0]["metadata"]["epc_leido"], self.EPC_G)
        self.assertEqual(data["rechazadas"], [
            {"epc": f" {self.EPC_G} ", "motivo": "repetido_en_tanda", "mensaje": self.REPETIDO},
        ])
        data = self._lote_ok([f"\n{self.EPC_PRODUCTO} "])
        self.assertEqual(data["rechazadas"][0]["epc"], f"\n{self.EPC_PRODUCTO} ")

    def test_ya_leidas_en_el_encuadre_se_rechazan_y_el_resto_se_guarda(self):
        self._leer_ok({"epc": self.EPC_G})
        self._leer_ok({"epc": f"{self.DESCONOCIDO}00000000"})
        data = self._lote_ok([f"{self.EPC_G}00000000", self.EPC_PRODUCTO, self.DESCONOCIDO])
        self.assertEqual([c["codigo_tag"] for c in data["creadas"]], [self.EPC_PRODUCTO])
        self.assertEqual(data["rechazadas"], [
            {"epc": f"{self.EPC_G}00000000", "motivo": "repetido_en_encuadre", "mensaje": self.REPETIDO},
            {"epc": self.DESCONOCIDO, "motivo": "repetido_en_encuadre", "mensaje": self.REPETIDO},
        ])
        self.assertEqual(self.encuadre.lecturas.count(), 3)

    def test_etiqueta_ya_ligada_en_el_encuadre_es_repetida(self):
        RecepcionRFIDLectura.objects.create(
            encuadre=self.encuadre, codigo_tag="ligada-a-mano", etiqueta=self.etiqueta_g, cantidad_leida=Decimal("1"),
        )
        data = self._lote_ok([self.EPC_G])
        self.assertEqual((data["creadas"], [r["motivo"] for r in data["rechazadas"]]), ([], ["repetido_en_encuadre"]))

    def test_pieza_de_otro_encuadre_vigente_de_la_misma_orden(self):
        E = RecepcionRFIDEncuadre.Estatus
        for estatus in (E.PENDIENTE, E.ACEPTADO):
            with self.subTest(estatus=estatus):
                RecepcionRFIDLectura.objects.all().delete()
                otro = self._otro_encuadre()
                self._lote_ok([self.EPC_G, self.DESCONOCIDO], otro)
                RecepcionRFIDEncuadre.objects.filter(pk=otro.pk).update(estatus=estatus)
                data = self._lote_ok([f"{self.EPC_G}00000000", self.EPC_PRODUCTO, self.DESCONOCIDO.lower()])
                self.assertEqual([c["codigo_tag"] for c in data["creadas"]], [self.EPC_PRODUCTO])
                mensaje = f"Esta pieza ya se leyó en el encuadre {otro.pk} de la misma orden."
                self.assertEqual(data["rechazadas"], [
                    {"epc": f"{self.EPC_G}00000000", "motivo": "en_otro_encuadre", "mensaje": mensaje, "encuadre": otro.pk},
                    {"epc": self.DESCONOCIDO.lower(), "motivo": "en_otro_encuadre", "mensaje": mensaje, "encuadre": otro.pk},
                ])

    def test_pieza_de_un_encuadre_cancelado_entra(self):
        otro = self._otro_encuadre()
        self._lote_ok([self.EPC_G], otro)
        RecepcionRFIDEncuadre.objects.filter(pk=otro.pk).update(estatus=RecepcionRFIDEncuadre.Estatus.CANCELADO)
        data = self._lote_ok([self.EPC_G])
        self.assertEqual((len(data["creadas"]), data["rechazadas"]), (1, []))

    def test_errores_de_estructura_no_guardan_nada(self):
        casos = {
            "lista vacía": ({"epcs": []}, "epcs"),
            "no es lista": ({"epcs": self.EPC_G}, "epcs"),
            "epc vacío": ({"epcs": [self.EPC_G, " - : "]}, "epcs"),
            "nulo": ({"epcs": [self.EPC_G, None]}, "epcs"),
            "largo": ({"epcs": [self.EPC_G, "A" * 121]}, "epcs"),
            "con epc": ({"epcs": [self.EPC_G], "epc": self.EPC_PRODUCTO}, "epcs"),
            "con codigo_tag": ({"epcs": [self.EPC_G], "codigo_tag": "C982a-G"}, "epcs"),
            "de más": ({"epcs": [f"{i:024X}" for i in range(1, 202)]}, "epcs"),
        }
        for nombre, (body, campo) in casos.items():
            with self.subTest(caso=nombre):
                resp = self.api.post(f"{self.URL}{self.encuadre.pk}/lecturas/", body, format="json")
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn(campo, resp.json())
        self.assertEqual(
            self.api.post(f"{self.URL}{self.encuadre.pk}/lecturas/", {"epcs": [self.EPC_G, ""]}, format="json").json(),
            {"epcs": {"1": ["Este campo no puede estar en blanco."]}},
        )
        self.assertFalse(RecepcionRFIDLectura.objects.exists())

    def test_tope_de_200(self):
        data = self._lote_ok([f"{i:024X}" for i in range(1, 201)])
        self.assertEqual((len(data["creadas"]), data["rechazadas"]), (200, []))
        resp = self._lote([f"{i:024X}" for i in range(1000, 1201)])
        self.assertEqual(resp.json(), {"epcs": ["Máximo 200 EPC por tanda."]})
        self.assertEqual(self.encuadre.lecturas.count(), 200)

    def test_encuadre_no_pendiente_rechaza_la_tanda(self):
        E = RecepcionRFIDEncuadre.Estatus
        for estatus in (E.ACEPTADO, E.CANCELADO):
            with self.subTest(estatus=estatus):
                RecepcionRFIDEncuadre.objects.filter(pk=self.encuadre.pk).update(estatus=estatus)
                resp = self._lote([self.EPC_G])
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(resp.json(), {"estatus": "Solo se puede escanear un encuadre pendiente."})
        self.assertFalse(RecepcionRFIDLectura.objects.exists())

    def test_choque_de_unicidad_por_otro_camino_queda_como_repetida(self):
        # Una lectura que la verificación no vio (escrita fuera del candado): el
        # INSERT choca con ``uq_recepcion_rfid_lectura_encuadre_tag``, esa pieza pasa
        # a repetida y el resto se guarda.
        from unittest import mock

        from compras.api.views import RecepcionRFIDEncuadreViewSet

        RecepcionRFIDLectura.objects.create(encuadre=self.encuadre, codigo_tag=self.EPC_G, cantidad_leida=Decimal("1"))
        with mock.patch.object(RecepcionRFIDEncuadreViewSet, "_ya_en_el_encuadre", return_value=(set(), set())):
            data = self._lote_ok([self.EPC_PRODUCTO, self.EPC_G, self.DESCONOCIDO])
        self.assertEqual([c["codigo_tag"] for c in data["creadas"]], [self.EPC_PRODUCTO, self.DESCONOCIDO])
        self.assertEqual(data["rechazadas"], [{"epc": self.EPC_G, "motivo": "repetido_en_encuadre", "mensaje": self.REPETIDO}])
        self.assertEqual(self.encuadre.lecturas.count(), 3)

    def test_consultas_fijas_sin_importar_el_tamano(self):
        from wms.models import EtiquetaRFIDDetalle, EtiquetaRFIDImpresion

        t = self.t["a"]
        impresion = EtiquetaRFIDImpresion.objects.create(
            empresa=t["empresa"], sucursal=t["sucursal"], producto=t["producto"], producto_variante=t["variantes"]["CH"],
        )
        registrados = [f"E998{i:020X}" for i in range(150)]
        EtiquetaRFIDDetalle.objects.bulk_create(
            [EtiquetaRFIDDetalle(impresion=impresion, epc=e, barcode_value="X") for e in registrados]
        )
        otro = self._otro_encuadre()
        self._lote_ok(registrados[100:110], otro)  # piezas en otro encuadre vigente
        self._lote_ok(registrados[110:120])  # ya en el encuadre

        def tanda(registrados_, desconocidos):
            return registrados_ + [f"D998{i:020X}" for i in desconocidos] + registrados_[:2]

        with CaptureQueriesContext(connection) as chica:
            self._lote_ok(tanda(registrados[0:2] + registrados[100:101] + registrados[110:111], range(2)))
        with CaptureQueriesContext(connection) as grande:
            data = self._lote_ok(tanda(registrados[2:100] + registrados[101:110] + registrados[111:120], range(2, 60)))
        self.assertEqual(len(data["creadas"]), 98 + 58)
        self.assertEqual(len(grande), len(chica))
        # get_object, candado del encuadre, etiquetas, renglones, repetidos en el
        # encuadre, candado de la OC, otros encuadres, INSERT (+ los SAVEPOINT de
        # ``atomic`` y del INSERT).
        self.assertEqual(len([q for q in grande if "SAVEPOINT" not in q["sql"]]), 8)

    def test_un_epc_sigue_igual(self):
        data = self._leer_ok({"epc": self.EPC_G})
        self.assertEqual(set(data), {
            "id", "codigo_tag", "epc", "etiqueta", "orden_compra_detalle", "orden_produccion_detalle",
            "producto", "producto_nombre", "producto_variante", "producto_variante_nombre",
            "cantidad_leida", "metadata", "created_at",
        })
        self.assertEqual(self._leer({"epc": self.EPC_G}).json(), {"epc": self.REPETIDO})

    def test_otra_empresa_es_404_tambien_para_el_superusuario(self):
        tb = self.t["b"]
        oc_b = OrdenCompra.objects.create(
            empresa=tb["empresa"], sucursal=tb["sucursal"], proveedor=tb["proveedor"], moneda=self.moneda,
            usuario=tb["usuario"], fecha_oc=timezone.localdate(), tipo_compra="PT",
        )
        ajeno = RecepcionRFIDEncuadre.objects.create(
            tipo_origen="OC", orden_compra=oc_b, empresa=tb["empresa"], sucursal=tb["sucursal"],
            proveedor=tb["proveedor"], almacen=tb["almacen"], usuario=tb["usuario"],
        )
        self.assertEqual(self._lote([self.EPC_B], ajeno).status_code, 404)
        superusuario = Usuario.objects.create(
            username="ec998-su", email="ec998-su@ec998.test", empresa=self.t["a"]["empresa"], is_superuser=True,
        )
        self.api.force_authenticate(superusuario)
        self.assertEqual(self._lote([self.EPC_B], ajeno).status_code, 404)
        self.assertEqual(self._lote_ok([self.EPC_G])["rechazadas"], [])
        self.assertFalse(ajeno.lecturas.exists())


class EncuadreRFIDLecturasConcurrenciaTests(_EncuadreRFIDEPCFixture, TransactionTestCase):
    """EC-998, concurrencia de verdad (dos conexiones a Postgres, un hilo cada una):
    dos tandas sobre encuadres de la misma OC se forman en el candado de la orden,
    y una tanda contra ``aceptar/`` en el del encuadre.

    El hilo que llega primero se detiene con los candados tomados y anota
    ``liberado`` al terminar la pausa, todavía dentro de su transacción (el COMMIT
    viene después). El segundo arranca antes de ``liberado`` y solo puede tomar el
    candado (o terminar) después del COMMIT: sus momentos quedan siempre después
    de ``liberado`` si esperó, sin depender de cuánto tarde la respuesta HTTP."""

    # TransactionTestCase vacía las tablas al terminar: con ``serialized_rollback``
    # Django guarda el contenido inicial y aquí se repone también al final, para
    # que ``--keepdb`` y las clases siguientes no encuentren la base vacía.
    serialized_rollback = True
    PAUSA = 0.6

    def setUp(self):
        type(self).setUpTestData()
        super().setUp()

    def _fixture_teardown(self):
        super()._fixture_teardown()
        for alias in self._databases_names(include_mirrors=False):
            contenido = getattr(connections[alias], "_test_serialized_contents", None)
            if contenido:
                connections[alias].creation.deserialize_db_from_string(contenido)

    def _otro_encuadre(self):
        t = self.t["a"]
        return RecepcionRFIDEncuadre.objects.create(
            tipo_origen="OC", orden_compra=self.oc, empresa=t["empresa"], sucursal=t["sucursal"],
            proveedor=t["proveedor"], almacen=t["almacen"], usuario=t["usuario"], fecha_recepcion=timezone.now(),
        )

    # ``perf_counter``: en Windows ``monotonic`` avanza cada ~15 ms y dos momentos
    # seguidos (``liberado`` y el fin de la tanda) salían iguales.
    def _en_hilo(self, nombre, funcion, resultados):
        def correr():
            try:
                resultados[f"{nombre}_inicio"] = time.perf_counter()
                resultados[nombre] = funcion()
                resultados[f"{nombre}_fin"] = time.perf_counter()
            finally:
                connection.close()
        hilo = threading.Thread(target=correr, name=nombre)
        hilo.start()
        return hilo

    def _post(self, url, body=None):
        api = APIClient()
        api.force_authenticate(self.t["a"]["usuario"])
        return api.post(url, body or {}, format="json")

    def _pausar_en(self, metodo, hilo_que_pausa, tomado, momentos):
        """Envuelve ``metodo`` del viewset: en cualquier hilo anota en
        ``momentos[(metodo, hilo)]`` cuándo regresó (ya con el candado). En el hilo
        ``hilo_que_pausa`` además avisa con ``tomado``, se detiene ``PAUSA`` segundos
        con el candado tomado y anota ``momentos[("liberado", hilo)]`` al terminar,
        antes del COMMIT."""
        from compras.api.views import RecepcionRFIDEncuadreViewSet

        original = getattr(RecepcionRFIDEncuadreViewSet, metodo)

        def envuelto(*args, **kwargs):
            resultado = original(*args, **kwargs)
            hilo = threading.current_thread().name
            momentos[(metodo, hilo)] = time.perf_counter()
            if hilo == hilo_que_pausa:
                tomado.set()
                time.sleep(self.PAUSA)
                momentos[("liberado", hilo)] = time.perf_counter()
            return resultado

        return mock.patch.object(RecepcionRFIDEncuadreViewSet, metodo, staticmethod(envuelto)
                                 if isinstance(RecepcionRFIDEncuadreViewSet.__dict__[metodo], staticmethod) else envuelto)

    def test_dos_tandas_de_la_misma_orden_no_cuentan_la_pieza_dos_veces(self):
        otro = self._otro_encuadre()
        comunes = [self.EPC_G, self.EPC_PRODUCTO, "ABCDEF0123456789ABCDEF01"]
        tomado, momentos, resultados = threading.Event(), {}, {}
        with self._pausar_en("_bloquear_orden", "A", tomado, momentos):
            a = self._en_hilo("A", lambda: self._post(
                f"{self.URL}{self.encuadre.pk}/lecturas/", {"epcs": comunes + ["AAAA0000000000000000000A"]}), resultados)
            self.assertTrue(tomado.wait(10))
            b = self._en_hilo("B", lambda: self._post(
                f"{self.URL}{otro.pk}/lecturas/", {"epcs": [f"{comunes[0]}00000000"] + comunes[1:] + ["BBBB0000000000000000000B"]}),
                resultados)
            a.join(15)
            b.join(15)
        self.assertEqual((resultados["A"].status_code, resultados["B"].status_code), (200, 200))
        # B arrancó con A en pausa y obtuvo el candado de la OC hasta que A confirmó.
        self.assertLess(resultados["B_inicio"], momentos[("liberado", "A")])
        self.assertGreater(momentos[("_bloquear_orden", "B")], momentos[("liberado", "A")])
        data_a, data_b = resultados["A"].json(), resultados["B"].json()
        self.assertEqual((len(data_a["creadas"]), data_a["rechazadas"]), (4, []))
        self.assertEqual([c["codigo_tag"] for c in data_b["creadas"]], ["BBBB0000000000000000000B"])
        self.assertEqual({(r["motivo"], r["encuadre"]) for r in data_b["rechazadas"]},
                         {("en_otro_encuadre", self.encuadre.pk)})
        self.assertEqual(len(data_b["rechazadas"]), 3)
        self.assertEqual((self.encuadre.lecturas.count(), otro.lecturas.count()), (4, 1))

    def test_tanda_que_llega_primero_entra_antes_de_aceptar(self):
        tomado, momentos, resultados = threading.Event(), {}, {}
        epcs = [self.EPC_G, self.EPC_PRODUCTO, "ABCDEF0123456789ABCDEF01"]
        with (
            self._pausar_en("_bloquear_orden", "tanda", tomado, momentos),
            self._pausar_en("_bloquear", None, tomado, momentos),
        ):
            tanda = self._en_hilo("tanda", lambda: self._post(
                f"{self.URL}{self.encuadre.pk}/lecturas/", {"epcs": epcs}), resultados)
            self.assertTrue(tomado.wait(10))
            aceptar = self._en_hilo("aceptar", lambda: self._post(f"{self.URL}{self.encuadre.pk}/aceptar/"), resultados)
            tanda.join(15)
            aceptar.join(15)
        self.assertEqual((resultados["tanda"].status_code, resultados["aceptar"].status_code), (200, 200))
        # aceptar/ arrancó con la tanda en pausa, esperó el candado del encuadre y
        # contó las tres lecturas.
        self.assertLess(resultados["aceptar_inicio"], momentos[("liberado", "tanda")])
        self.assertGreater(momentos[("_bloquear", "aceptar")], momentos[("liberado", "tanda")])
        evento = AuditoriaEvento.objects.get(accion="ACEPTAR", id_registro=str(self.encuadre.pk))
        self.assertEqual(evento.despues_json["lecturas"], 3)
        self.assertEqual(resultados["aceptar"].json()["estatus"], "ACEPTADO")

    def test_aceptar_que_llega_primero_rechaza_la_tanda_completa(self):
        tomado, momentos, resultados = threading.Event(), {}, {}
        with self._pausar_en("_auditar", "aceptar", tomado, momentos):
            aceptar = self._en_hilo("aceptar", lambda: self._post(f"{self.URL}{self.encuadre.pk}/aceptar/"), resultados)
            self.assertTrue(tomado.wait(10))
            tanda = self._en_hilo("tanda", lambda: self._post(
                f"{self.URL}{self.encuadre.pk}/lecturas/", {"epcs": [self.EPC_G, self.EPC_PRODUCTO]}), resultados)
            aceptar.join(15)
            tanda.join(15)
        self.assertEqual(resultados["aceptar"].status_code, 200)
        self.assertEqual(resultados["tanda"].status_code, 400, resultados["tanda"].content)
        self.assertEqual(resultados["tanda"].json(), {"estatus": "Solo se puede escanear un encuadre pendiente."})
        # La tanda arrancó con aceptar/ en pausa y solo pudo leer el estatus (y
        # terminar) después de su COMMIT.
        self.assertLess(resultados["tanda_inicio"], momentos[("liberado", "aceptar")])
        self.assertGreater(resultados["tanda_fin"], momentos[("liberado", "aceptar")])
        self.assertFalse(self.encuadre.lecturas.exists())


class ComprasDashboardRetiradoTests(TestCase):
    """EC-784: ``GET /compras/dashboard/`` se retiró (ignoraba ``puede_ver_importes``,
    al superusuario sin empresa le mostraba todas y sumaba monedas en
    ``top_proveedores``). El dashboard de Compras lo servirá ``ordenes/kpis/``."""

    def test_la_ruta_ya_no_existe(self):
        empresa = Empresa.objects.create(codigo="ec784-dash", razon_social="EC784 Dashboard SA")
        usuarios = (
            Usuario.objects.create(username="dash-u", email="dash-u@ec784.test", empresa=empresa),
            Usuario.objects.create(username="dash-su", email="dash-su@ec784.test", is_superuser=True),
        )
        for usuario in usuarios:
            with self.subTest(usuario=usuario.username):
                api = APIClient()
                api.force_authenticate(usuario)
                self.assertEqual(api.get("/api/v1/compras/dashboard/").status_code, 404)


class FiltroImportesOrdenCompraTests(TestCase):
    """EC-784: ``filtrar_campos_contabilidad_orden_compra`` falla cerrado. Un valor que
    ``deepcopy`` no puede copiar hacía que devolviera la OC sin filtrar; ahora quita
    los importes igual y no toca el original. Con permiso, la devuelve tal cual."""

    def test_falla_cerrado_y_no_modifica_el_original(self):
        import threading

        from compras.services.orden_compra_view_service import filtrar_campos_contabilidad_orden_compra

        empresa = Empresa.objects.create(codigo="ec784-oc", razon_social="EC784 OC SA")
        sin_permiso = Usuario.objects.create(username="oc-sin", email="oc-sin@ec784.test", empresa=empresa)
        con_permiso = Usuario.objects.create(
            username="oc-admin", email="oc-admin@ec784.test", empresa=empresa, is_admin_empresa=True,
        )
        data = {
            "id": 1, "folio": "OC-1", "gran_total": "116.00", "subtotal": "100.00", "no_copiable": threading.Lock(),
            "detalles": [{"id": 2, "cantidad": "1", "precio": "100.00", "importe": "100.00"}],
            "recepciones": [{"id": 3, "detalles": [{"id": 4, "cantidad": "1"}]}],
        }
        filtrado = filtrar_campos_contabilidad_orden_compra(data, sin_permiso)
        for campo in ("gran_total", "subtotal"):
            self.assertNotIn(campo, filtrado)
        self.assertNotIn("precio", filtrado["detalles"][0])
        self.assertNotIn("importe", filtrado["detalles"][0])
        self.assertEqual((filtrado["folio"], filtrado["detalles"][0]["cantidad"]), ("OC-1", "1"))
        self.assertEqual(filtrado["recepciones"][0]["detalles"][0]["id"], 4)
        # El original queda intacto.
        self.assertEqual((data["gran_total"], data["detalles"][0]["precio"]), ("116.00", "100.00"))
        self.assertIs(filtrar_campos_contabilidad_orden_compra(data, con_permiso), data)


class _OrdenesModoServidorBase:
    """Fixtures de EC-782 en compras: una OC por estatus en ACME, MXN y USD, una OC
    sin proveedor y una de otra empresa."""

    URL = "/api/v1/compras/ordenes/"

    @classmethod
    def setUpTestData(cls):
        regimen = SatRegimenFiscal.objects.create(codigo="601", descripcion="General de Ley")
        forma = SatFormaPago.objects.create(codigo="03", descripcion="Transferencia")
        metodo = SatMetodoPago.objects.create(codigo="PUE", descripcion="Pago en una sola exhibición")
        cls.mxn = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.usd = Moneda.objects.create(codigo_iso="USD", nombre="Dólar")
        cls.empresa = Empresa.objects.create(codigo="acme-oc782", razon_social="ACME OC SA")
        cls.otra = Empresa.objects.create(codigo="globex-oc782", razon_social="Globex OC SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="AOC", nombre="Matriz")
        cls.sucursal_otra = Sucursal.objects.create(empresa=cls.otra, codigo="GOC", nombre="Globex")
        datos = dict(
            sat_regimen_fiscal=regimen, sat_forma_pago=forma, sat_metodo_pago=metodo,
            telefono="8100000000", contacto_principal="Contacto", rfc="XAXX010101000",
        )
        cls.proveedor = Proveedor.objects.create(
            empresa=cls.empresa, nombre="Telas Norte", moneda=cls.mxn, codigo="PRV-782", razon_social="Telas SA",
            email="t@acme.test", **datos,
        )
        cls.proveedor_otra = Proveedor.objects.create(
            empresa=cls.otra, nombre="Secreto", moneda=cls.mxn, codigo="PRV-G782", razon_social="Secreto SA",
            email="s@globex.test", **datos,
        )
        cls.admin = Usuario.objects.create(
            username="adm@acme-oc782.test", email="adm@acme-oc782.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.almacenista = Usuario.objects.create(
            username="alm@acme-oc782.test", email="alm@acme-oc782.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal,
        )
        cls.admin_otra = Usuario.objects.create(
            username="adm@globex-oc782.test", email="adm@globex-oc782.test", empresa=cls.otra,
            sucursal_default=cls.sucursal_otra, is_admin_empresa=True,
        )
        E = OrdenCompra.EstatusOrdenCompra
        hoy = timezone.localdate()
        cls.ocs = {}
        for estatus, total, moneda, entrega in (
            (E.BORRADOR, "100", cls.mxn, None),
            (E.POR_AUTORIZAR, "200", cls.mxn, None),
            (E.AUTORIZADA, "300", cls.mxn, hoy + timedelta(days=9)),
            (E.PARCIALMENTE_RECIBIDA, "400", cls.mxn, hoy + timedelta(days=5)),
            (E.RECIBIDA, "500", cls.usd, None),
            (E.CANCELADA, "99999", cls.mxn, None),
        ):
            cls.ocs[estatus] = cls._oc(estatus, total, moneda, entrega)
        # Otra parcial sin fecha (al final de "en curso") y una sin proveedor.
        cls.oc_parcial_sin_fecha = cls._oc(E.PARCIALMENTE_RECIBIDA, "50", cls.usd, None)
        cls.oc_sin_proveedor = cls._oc(E.AUTORIZADA, "10", cls.mxn, None, proveedor=None)
        cls.oc_otra = OrdenCompra.objects.create(
            empresa=cls.otra, sucursal=cls.sucursal_otra, proveedor=cls.proveedor_otra, moneda=cls.mxn,
            usuario=cls.admin_otra, fecha_oc=hoy, estatus=E.AUTORIZADA, gran_total=Decimal("777"),
        )

    @classmethod
    def _oc(cls, estatus, total, moneda, entrega, proveedor="default"):
        return OrdenCompra.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, moneda=moneda, usuario=cls.admin,
            proveedor=cls.proveedor if proveedor == "default" else proveedor,
            fecha_oc=timezone.localdate(), estatus=estatus, gran_total=Decimal(total),
            fecha_entrega_estimada=entrega,
        )

    def _get(self, url, params=None, user=None):
        client = APIClient()
        client.force_authenticate(user=user or self.admin)
        return client.get(url, params or {})

    def _ids(self, params, user=None, url=None):
        resp = self._get(url or self.URL, params, user)
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        return sorted(r["id"] for r in (data["results"] if isinstance(data, dict) else data))


class EstatusMultivalorListadosComprasTests(_OrdenesModoServidorBase, TestCase):
    """EC-782: ``?estatus=`` de OC y recepciones acepta uno o varios separados por coma
    (``filtrar_listado_compras``); un solo entero sigue igual."""

    def test_ordenes(self):
        E = OrdenCompra.EstatusOrdenCompra
        self.assertEqual(self._ids({"estatus": "3"}), sorted([self.ocs[E.AUTORIZADA].pk, self.oc_sin_proveedor.pk]))
        self.assertEqual(
            self._ids({"estatus": "3,4"}),
            sorted([self.ocs[E.AUTORIZADA].pk, self.oc_sin_proveedor.pk, self.ocs[E.PARCIALMENTE_RECIBIDA].pk,
                    self.oc_parcial_sin_fecha.pk]),
        )
        self.assertEqual(self._ids({"estatus": " 5 , 6 ,"}), sorted([self.ocs[E.RECIBIDA].pk, self.ocs[E.CANCELADA].pk]))
        # Paginado también; y otra empresa no se cuela.
        self.assertEqual(self._get(self.URL, {"estatus": "3,4", "limit": 2}).json()["count"], 4)
        self.assertEqual(self._ids({"estatus": "3,4"}, self.admin_otra), [self.oc_otra.pk])

    def test_ordenes_invalidos(self):
        for valor, mensaje in (("99", "Estatus inexistente."), ("3,99", "Estatus inexistente."),
                               ("abc", "Debe ser un entero válido."), ("3,x", "Debe ser un entero válido."),
                               (",", "Debe ser un entero válido.")):
            with self.subTest(valor=valor):
                resp = self._get(self.URL, {"estatus": valor})
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(resp.json(), {"estatus": [mensaje]})

    def test_recepciones(self):
        almacen = Almacen.objects.create(empresa=self.empresa, sucursal=self.sucursal, codigo="A-782", nombre="MP")
        R = Recepcion.EstatusRecepcion
        recepciones = {
            estatus: Recepcion.objects.create(
                empresa=self.empresa, sucursal=self.sucursal, almacen=almacen, usuario=self.admin,
                folio=f"RC-782-{estatus}", fecha_recepcion=timezone.now(), estatus=estatus,
            )
            for estatus in (R.BORRADOR, R.RECIBIDA, R.CANCELADA)
        }
        self.assertEqual(self._ids({"estatus": "2"}, url=RECEPCIONES_URL), [recepciones[R.RECIBIDA].pk])
        self.assertEqual(
            self._ids({"estatus": "1,6"}, url=RECEPCIONES_URL),
            sorted([recepciones[R.BORRADOR].pk, recepciones[R.CANCELADA].pk]),
        )
        self.assertEqual(self._get(RECEPCIONES_URL, {"estatus": "9"}).status_code, 400)
        self.assertEqual(self._get(RECEPCIONES_URL, {"estatus": "1,x"}).status_code, 400)


class OrdenCompraConProveedorTests(_OrdenesModoServidorBase, TestCase):
    """EC-782: ``?con_proveedor=`` para el selector de OC de facturas de proveedor."""

    def test_filtro(self):
        todas = self._ids({})
        con = self._ids({"con_proveedor": "true"})
        self.assertNotIn(self.oc_sin_proveedor.pk, con)
        self.assertEqual(sorted(con + [self.oc_sin_proveedor.pk]), todas)
        self.assertEqual(self._ids({"con_proveedor": "false"}), [self.oc_sin_proveedor.pk])
        # El selector: con proveedor y sin canceladas.
        self.assertEqual(len(self._ids({"con_proveedor": "true", "estatus": "1,2,3,4,5"})), 6)
        self.assertEqual(self._get(self.URL, {"con_proveedor": "tal-vez"}).status_code, 400)


class OrdenCompraPedidosVinculadosEstatusTests(_OrdenesModoServidorBase, TestCase):
    """EC-782: ``pedidos_vinculados`` trae ``estatus``, ``activo`` y ``cliente_nombre``
    del pedido, sin consultas extra."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from terceros.models import Cliente
        from ventas.models import Pedido

        cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente 782")

        def pedido(folio, **extra):
            return Pedido.objects.create(
                empresa=cls.empresa, sucursal=cls.sucursal, cliente=cliente, moneda=cls.mxn, folio=folio,
                persona_pagos="P", correo_facturas="p@acme.test", telefono_pagos="8100000000",
                forma_pago="03", metodo_pago="PUE", uso_cfdi="G03", cliente_nombre="Cliente 782", **extra,
            )

        cls.vigente = pedido("P-V782", estatus=3)
        cls.cancelado = pedido("P-C782", estatus=Pedido.ESTATUS_CANCELADO)
        cls.baja = pedido("P-B782", estatus=3, activo=False)
        cls.oc = cls.ocs[OrdenCompra.EstatusOrdenCompra.AUTORIZADA]
        cls.oc.pedido = cls.vigente
        cls.oc.save(update_fields=["pedido"])
        cls.oc.pedidos.set([cls.vigente, cls.cancelado, cls.baja])

    def test_listado_y_detalle(self):
        esperado = [
            {"id": self.vigente.pk, "folio": "P-V782", "estatus": 3, "activo": True, "cliente_nombre": "Cliente 782"},
            {"id": self.cancelado.pk, "folio": "P-C782", "estatus": 5, "activo": True, "cliente_nombre": "Cliente 782"},
            {"id": self.baja.pk, "folio": "P-B782", "estatus": 3, "activo": False, "cliente_nombre": "Cliente 782"},
        ]
        detalle = self._get(f"{self.URL}{self.oc.pk}/").json()
        self.assertEqual(detalle["pedidos_vinculados"], esperado)
        fila = next(r for r in self._get(self.URL).json() if r["id"] == self.oc.pk)
        self.assertEqual(fila["pedidos_vinculados"], esperado)
        self.assertEqual(fila["pedidos"], [p["id"] for p in esperado])

    def test_legado_solo_fk(self):
        oc = self.ocs[OrdenCompra.EstatusOrdenCompra.BORRADOR]
        oc.pedido = self.cancelado
        oc.save(update_fields=["pedido"])
        detalle = self._get(f"{self.URL}{oc.pk}/").json()
        self.assertEqual([(p["id"], p["estatus"]) for p in detalle["pedidos_vinculados"]], [(self.cancelado.pk, 5)])

    def test_sin_consultas_extra(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        self._get(self.URL)
        with CaptureQueriesContext(connection) as antes:
            self._get(self.URL)
        for oc in self.ocs.values():
            oc.pedidos.add(self.vigente, self.cancelado)
        with CaptureQueriesContext(connection) as despues:
            self._get(self.URL)
        self.assertEqual(len(despues), len(antes))


class OrdenCompraKpisDashboardTests(_OrdenesModoServidorBase, TestCase):
    """EC-782: ``kpis/`` cubre el dashboard de Compras sin cambiar sus claves previas."""

    URL_KPIS = "/api/v1/compras/ordenes/kpis/"

    def test_claves_previas_intactas(self):
        data = self._get(self.URL_KPIS).json()
        self.assertLessEqual(
            {"generado_en", "ocs_abiertas", "ocs_vencidas_sin_recibir", "ciclo_compra", "gasto_por_categoria",
             "puede_ver_importes"},
            set(data),
        )
        self.assertEqual(data["ocs_abiertas"]["total"], 6)  # 1, 2, 3 (x2), 4 (x2)

    def test_grupos_y_valor(self):
        data = self._get(self.URL_KPIS).json()
        self.assertEqual(data["ocs_por_grupo"], {
            "disponible": True, "activas": 7, "por_autorizar": 2, "autorizadas_o_completadas": 5,
            "en_curso": 2, "recibidas": 1, "canceladas": 1,
        })
        valor = {f["moneda"]: f for f in data["valor_ocs_activas"]["por_moneda"]}
        self.assertEqual(data["valor_ocs_activas"]["total"], 7)
        self.assertEqual((valor["MXN"]["total"], Decimal(str(valor["MXN"]["monto"]))), (5, Decimal("1010")))
        self.assertEqual((valor["USD"]["total"], Decimal(str(valor["USD"]["monto"]))), (2, Decimal("550")))

    def test_top_por_moneda(self):
        E = OrdenCompra.EstatusOrdenCompra
        monedas = {m["moneda"]: m["ocs"] for m in self._get(self.URL_KPIS).json()["top_ocs_por_moneda"]["monedas"]}
        # Sin la cancelada de 99,999; las 5 mayores de MXN y las 2 de USD.
        self.assertEqual([o["id"] for o in monedas["MXN"]], [
            self.ocs[E.PARCIALMENTE_RECIBIDA].pk, self.ocs[E.AUTORIZADA].pk, self.ocs[E.POR_AUTORIZAR].pk,
            self.ocs[E.BORRADOR].pk, self.oc_sin_proveedor.pk,
        ])
        self.assertEqual([o["id"] for o in monedas["USD"]], [self.ocs[E.RECIBIDA].pk, self.oc_parcial_sin_fecha.pk])
        primera = monedas["MXN"][0]
        self.assertEqual(
            (primera["moneda_codigo"], primera["proveedor_nombre"], Decimal(str(primera["gran_total"]))),
            ("MXN", "Telas Norte", Decimal("400")),
        )
        self.assertIsNone(monedas["MXN"][4]["proveedor_nombre"])

    def test_en_curso_por_entrega_mas_proxima(self):
        E = OrdenCompra.EstatusOrdenCompra
        drill = self._get(self.URL_KPIS).json()["ocs_en_curso_proxima_entrega"]["drill_down"]
        self.assertEqual([o["id"] for o in drill], [self.ocs[E.PARCIALMENTE_RECIBIDA].pk, self.oc_parcial_sin_fecha.pk])
        self.assertEqual(drill[0]["proveedor_nombre"], "Telas Norte")
        self.assertIsNone(drill[1]["fecha_entrega_estimada"])

    def test_en_curso_marca_el_tope(self):
        """Mismas llaves que los demás drill-downs (``marcar_tope``): tope de 8."""
        bloque = self._get(self.URL_KPIS).json()["ocs_en_curso_proxima_entrega"]
        self.assertEqual((bloque["drill_down_total"], bloque["drill_down_truncado"]), (2, False))
        for i in range(7):
            self._oc(OrdenCompra.EstatusOrdenCompra.PARCIALMENTE_RECIBIDA, "1", self.mxn, None)
        bloque = self._get(self.URL_KPIS).json()["ocs_en_curso_proxima_entrega"]
        self.assertEqual(len(bloque["drill_down"]), 8)
        self.assertEqual((bloque["drill_down_total"], bloque["drill_down_truncado"]), (9, True))

    def test_sin_permiso_sin_importes(self):
        data = self._get(self.URL_KPIS, user=self.almacenista).json()
        self.assertFalse(data["puede_ver_importes"])
        self.assertTrue(all("monto" not in f for f in data["valor_ocs_activas"]["por_moneda"]))
        self.assertEqual(data["valor_ocs_activas"]["total"], 7)
        self.assertEqual(data["top_ocs_por_moneda"], {"disponible": False, "motivo": "Sin permiso de contabilidad."})
        # Conteos y "en curso" no llevan importes.
        self.assertEqual(data["ocs_por_grupo"]["activas"], 7)
        self.assertEqual(len(data["ocs_en_curso_proxima_entrega"]["drill_down"]), 2)

    def test_otra_empresa_y_sin_empresa(self):
        data = self._get(self.URL_KPIS, user=self.admin_otra).json()
        self.assertEqual(data["ocs_por_grupo"]["activas"], 1)
        self.assertEqual([o["id"] for m in data["top_ocs_por_moneda"]["monedas"] for o in m["ocs"]], [self.oc_otra.pk])
        self.assertNotIn("Telas Norte", str(data))
        sin_empresa = Usuario.objects.create(username="se@oc782.test", email="se@oc782.test")
        data = self._get(self.URL_KPIS, user=sin_empresa).json()
        motivo = {"disponible": False, "motivo": "Usuario sin empresa asignada."}
        for clave in ("ocs_por_grupo", "valor_ocs_activas", "top_ocs_por_moneda", "ocs_en_curso_proxima_entrega"):
            self.assertEqual(data[clave], motivo)

    def test_numero_de_consultas(self):
        """``ocs_abiertas``, ``ocs_por_grupo`` y ``valor_ocs_activas`` salen de UNA consulta
        agrupada por estatus y moneda: 6 en total para un admin (antes 9). Las demás:
        vencidas (conteo + drill-down), gasto por categoría, top por moneda y en curso."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        self._get(self.URL_KPIS)
        with CaptureQueriesContext(connection) as ctx:
            self._get(self.URL_KPIS)
        self.assertEqual(len(ctx), 6, [q["sql"][:120] for q in ctx.captured_queries])

    def test_acepta_format_y_rechaza_filtros(self):
        """``validar_parametros`` deja pasar ``?format=`` de DRF en todos los ``kpis/``."""
        self.assertEqual(self._get(self.URL_KPIS, {"format": "json"}).status_code, 200)
        self.assertEqual(self._get(RECEPCIONES_URL + "kpis/", {"format": "json"}).status_code, 200)
        self.assertEqual(self._get(self.URL_KPIS, {"sucursal": "1"}).status_code, 400)

    def test_consultas_no_crecen_con_las_filas(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        self._get(self.URL_KPIS)
        with CaptureQueriesContext(connection) as antes:
            self._get(self.URL_KPIS)
        for i in range(6):
            self._oc(OrdenCompra.EstatusOrdenCompra.PARCIALMENTE_RECIBIDA, str(i + 1), self.usd, None)
        with CaptureQueriesContext(connection) as despues:
            self._get(self.URL_KPIS)
        self.assertEqual(len(despues), len(antes))


class _EncuadresRFIDFixture:
    """Encuadres RFID de OC y de OP con 0, 1 y varias lecturas, recibido parcial,
    rechazo de Calidad y una recepción cancelada que no debe contar (EC-778)."""

    URL_ENCUADRES = "/api/v1/compras/recepcion-rfid-encuadres/"

    @classmethod
    def setUpTestData(cls):
        from catalogo.models import Talla
        from nucleo.models import UnidadMedida
        from produccion.models import ListaMaterialBom

        regimen = SatRegimenFiscal.objects.create(codigo="601", descripcion="General")
        forma = SatFormaPago.objects.create(codigo="03", descripcion="Transferencia")
        metodo = SatMetodoPago.objects.create(codigo="PUE", descripcion="Una exhibición")
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.unidad = UnidadMedida.objects.create(clave="PZA-778", nombre="Pieza")
        color = Color.objects.create(nombre="Negro", codigo="NEG", codigo_hex="#000000")
        tallas = [Talla.objects.create(nombre=t) for t in ("CH", "M", "G")]
        tipo = _tipo_producto()
        cls.folios = 0
        cls.t = {}
        for clave in ("a", "b"):
            empresa = Empresa.objects.create(codigo=f"ec778-{clave}", razon_social=f"EC778 {clave} SA")
            sucursal = Sucursal.objects.create(empresa=empresa, codigo=f"E7{clave}", nombre=f"Suc {clave}")
            departamento = Departamento.objects.create(
                empresa=empresa, sucursal=sucursal, codigo="CAL", nombre="Calidad",
            )
            producto = Producto.objects.create(empresa=empresa, nombre=f"Playera {clave}", tipo=tipo)
            variantes = [
                ProductoVariante.objects.create(
                    producto=producto, empresa=empresa, color=color, talla=talla,
                    sku=f"PLA-{clave}-{talla.nombre}", precio_base="1",
                )
                for talla in tallas
            ]
            cls.t[clave] = {
                "empresa": empresa,
                "sucursal": sucursal,
                "almacen": Almacen.objects.create(
                    empresa=empresa, sucursal=sucursal, codigo="ALM", nombre=f"Almacén {clave}",
                ),
                "proveedor": Proveedor.objects.create(
                    empresa=empresa, nombre=f"Proveedor {clave}", moneda=cls.moneda, sat_regimen_fiscal=regimen,
                    sat_forma_pago=forma, sat_metodo_pago=metodo, codigo=f"P778{clave}", razon_social="P",
                    telefono="8100000000", contacto_principal="Ana", rfc="XAXX010101000",
                    email=f"p778{clave}@p.test",
                ),
                "usuario": Usuario.objects.create(
                    username=f"rfid778-{clave}", email=f"rfid778-{clave}@ec778.test", empresa=empresa,
                    sucursal_default=sucursal, is_admin_empresa=True,
                ),
                "producto": producto,
                "variantes": variantes,
                "bom": ListaMaterialBom.objects.create(empresa=empresa, producto_variante=variantes[0], activo=True),
                "inspector": Empleado.objects.create(
                    empresa=empresa, sucursal=sucursal, departamento=departamento,
                    puesto=Puesto.objects.create(empresa=empresa, nombre="Inspector"),
                    numero_empleado=f"EMP-778{clave}", nombre="Ana", apellido_paterno="Lopez",
                    fecha_ingreso=timezone.localdate(),
                ),
            }

        # OC con dos renglones: recibido 4 del primero, 1 rechazado por Calidad
        # y 5 en una recepción cancelada que no cuenta.
        cls.oc1, (cls.r1, r2) = cls._oc("a", [10, 10])
        rd = cls._recibir("a", cls.r1, 4, orden_compra=cls.oc1)
        cls._rechazar("a", rd, 1)
        cls._recibir("a", cls.r1, 5, orden_compra=cls.oc1, estatus=Recepcion.EstatusRecepcion.CANCELADA)
        cls.e_oc_varias = cls._encuadre("a", orden_compra=cls.oc1)
        cls._leer(cls.e_oc_varias, cls.r1, 2)
        cls._leer(cls.e_oc_varias, r2, 1)
        cls._leer(cls.e_oc_varias, None, 1)  # tag sin resolver: suma a total_sin_asignar
        cls.e_oc_vacio = cls._encuadre("a", orden_compra=cls.oc1)  # misma OC, cero lecturas
        # OP con dos renglones: recibido 6 del primero y 2 rechazados.
        cls.op1, (d1, d2) = cls._op("a", [20, 5])
        rd = cls._recibir("a", d1, 6, op=cls.op1)
        cls._rechazar("a", rd, 2)
        cls.e_op_una = cls._encuadre("a", op=cls.op1)
        cls._leer(cls.e_op_una, d2, 1)
        oc2, (r3,) = cls._oc("a", [3])
        cls.e_oc_una = cls._encuadre("a", orden_compra=oc2)
        cls._leer(cls.e_oc_una, r3, 1)
        # Otra empresa.
        oc_b, (rb,) = cls._oc("b", [7])
        cls.e_b = cls._encuadre("b", orden_compra=oc_b)
        cls._leer(cls.e_b, rb, 1)
        # Orden del listado: -created_at, -id.
        cls.ids_a = [cls.e_oc_una.pk, cls.e_op_una.pk, cls.e_oc_vacio.pk, cls.e_oc_varias.pk]

    @classmethod
    def _oc(cls, clave, cantidades):
        t = cls.t[clave]
        oc = OrdenCompra.objects.create(
            empresa=t["empresa"], sucursal=t["sucursal"], proveedor=t["proveedor"], moneda=cls.moneda,
            usuario=t["usuario"], fecha_oc=timezone.localdate(), tipo_compra="PT",
        )
        renglones = [
            OrdenCompraDetalle.objects.create(
                orden_compra=oc, producto=t["producto"], producto_variante=t["variantes"][i],
                sucursal=t["sucursal"], cantidad=cantidad,
            )
            for i, cantidad in enumerate(cantidades)
        ]
        return oc, renglones

    @classmethod
    def _op(cls, clave, cantidades):
        from produccion.models import OrdenProduccion, OrdenProduccionDetalle

        t = cls.t[clave]
        cls.folios += 1
        op = OrdenProduccion.objects.create(
            empresa=t["empresa"], sucursal=t["sucursal"], folio_op=f"OP-778-{clave}-{cls.folios}",
        )
        renglones = [
            OrdenProduccionDetalle.objects.create(
                op=op, bom=t["bom"], cantidad=cantidad, unidad=cls.unidad, producto_variante=t["variantes"][i],
            )
            for i, cantidad in enumerate(cantidades)
        ]
        return op, renglones

    @classmethod
    def _recibir(cls, clave, renglon, cantidad, orden_compra=None, op=None,
                 estatus=Recepcion.EstatusRecepcion.RECIBIDA):
        t = cls.t[clave]
        cls.folios += 1
        recepcion = Recepcion.objects.create(
            tipo_origen="OC" if orden_compra else "OP", orden_compra=orden_compra, op=op,
            empresa=t["empresa"], sucursal=t["sucursal"], proveedor=t["proveedor"] if orden_compra else None,
            almacen=t["almacen"], usuario=t["usuario"], folio=f"RC-778-{cls.folios}",
            fecha_recepcion=timezone.now(), estatus=estatus,
        )
        return RecepcionDetalle.objects.create(
            recepcion=recepcion, producto=t["producto"], cantidad_recibida=cantidad,
            orden_compra_detalle=renglon if orden_compra else None,
            orden_produccion_detalle=renglon if op else None,
        )

    @classmethod
    def _rechazar(cls, clave, recepcion_detalle, cantidad):
        inspeccion = CalidadInspeccion.objects.create(
            recepcion=recepcion_detalle.recepcion, inspector=cls.t[clave]["inspector"],
            fecha=timezone.localdate(), estado="rechazada",
        )
        CalidadInspeccionDetalle.objects.create(
            calidad_inspeccion=inspeccion, recepcion_detalle=recepcion_detalle,
            cantidad_inspeccionada=recepcion_detalle.cantidad_recibida,
            cantidad_aprobada=recepcion_detalle.cantidad_recibida - cantidad,
            cantidad_rechazada=cantidad, resultado="rechazo", motivo_rechazo="x",
        )

    @classmethod
    def _encuadre(cls, clave, orden_compra=None, op=None):
        t = cls.t[clave]
        return RecepcionRFIDEncuadre.objects.create(
            tipo_origen="OC" if orden_compra else "OP", orden_compra=orden_compra, op=op,
            empresa=t["empresa"], sucursal=t["sucursal"], proveedor=t["proveedor"] if orden_compra else None,
            almacen=t["almacen"], usuario=t["usuario"], fecha_recepcion=timezone.now(),
        )

    @classmethod
    def _leer(cls, encuadre, renglon, n):
        """``n`` lecturas del renglón (OC u OP según el encuadre); sin renglón, tags sin resolver."""
        variante = renglon.producto_variante if renglon is not None else None
        inicio = encuadre.lecturas.count()
        for i in range(inicio, inicio + n):
            RecepcionRFIDLectura.objects.create(
                encuadre=encuadre, codigo_tag=f"TAG-{encuadre.pk}-{i}",
                orden_compra_detalle=renglon if renglon is not None and encuadre.orden_compra_id else None,
                orden_produccion_detalle=renglon if renglon is not None and encuadre.op_id else None,
                producto=variante.producto if variante else None, producto_variante=variante,
                cantidad_leida=Decimal("1"),
            )

    def _agregar_lote(self, n_encuadres=3, n_lecturas=5):
        """Más encuadres (OC y OP alternados) con varias lecturas cada uno."""
        for i in range(n_encuadres):
            if i % 2:
                op, renglones = self._op("a", [8, 8])
                encuadre = self._encuadre("a", op=op)
            else:
                oc, renglones = self._oc("a", [8, 8, 8])
                encuadre = self._encuadre("a", orden_compra=oc)
                self._recibir("a", renglones[0], 2, orden_compra=oc)
            for j in range(n_lecturas):
                self._leer(encuadre, renglones[j % len(renglones)], 1)

    def _api(self, clave="a"):
        api = APIClient()
        api.force_authenticate(self.t[clave]["usuario"])
        return api


class RecepcionRFIDEncuadreConsultasTests(_EncuadresRFIDFixture, TestCase):
    """EC-778: el listado y el detalle de encuadres RFID no crecen en consultas con
    el número de encuadres ni de lecturas, y el resumen en bloque del listado es el
    mismo que el que el detalle calcula encuadre por encuadre."""

    # Listado (fila ligera, EC-981): encuadres con lo leído anotado; renglones
    # de OC y de OP; recibido + rechazado de cada lado; lo leído por renglón de
    # la página para ``completo`` (#1464). Detalle: encuadre, lecturas,
    # renglones, recibido y rechazado.
    CONSULTAS_LISTADO = 8
    CONSULTAS_DETALLE = 5

    def test_listado_no_crece_con_encuadres_ni_lecturas(self):
        api = self._api()
        with self.assertNumQueries(self.CONSULTAS_LISTADO):
            self.assertEqual(len(api.get(self.URL_ENCUADRES).json()), 4)
        self._agregar_lote(n_encuadres=4, n_lecturas=6)
        with self.assertNumQueries(self.CONSULTAS_LISTADO):
            self.assertEqual(len(api.get(self.URL_ENCUADRES).json()), 8)

    def test_detalle_no_crece_con_lecturas(self):
        api = self._api()
        for encuadre in (self.e_oc_vacio, self.e_oc_una, self.e_oc_varias, self.e_op_una):
            with self.subTest(encuadre=encuadre.pk), self.assertNumQueries(self.CONSULTAS_DETALLE):
                self.assertEqual(api.get(f"{self.URL_ENCUADRES}{encuadre.pk}/").status_code, 200)
        self._leer(self.e_oc_varias, self.r1, 12)
        with self.assertNumQueries(self.CONSULTAS_DETALLE):
            self.assertEqual(api.get(f"{self.URL_ENCUADRES}{self.e_oc_varias.pk}/").status_code, 200)

    def test_aceptar_no_crece_con_lecturas(self):
        api = self._api()
        with CaptureQueriesContext(connection) as pocas:
            self.assertEqual(api.post(f"{self.URL_ENCUADRES}{self.e_oc_una.pk}/aceptar/").status_code, 200)
        with CaptureQueriesContext(connection) as muchas:
            self.assertEqual(api.post(f"{self.URL_ENCUADRES}{self.e_oc_varias.pk}/aceptar/").status_code, 200)
        self.assertEqual(len(muchas), len(pocas))

    def test_listado_igual_al_detalle_de_cada_encuadre(self):
        """OC y OP, con y sin lecturas. La fila del listado es el detalle sin
        ``lecturas[]`` ni ``resumen``, con los totales del resumen (EC-981); el
        detalle trae las lecturas en orden de captura (id)."""
        self._agregar_lote(n_encuadres=3, n_lecturas=4)
        api = self._api()
        listado = api.get(self.URL_ENCUADRES).json()
        self.assertEqual(len(listado), 7)
        totales = ("total_esperado", "total_leido", "total_sin_asignar", "completo")
        for fila in listado:
            with self.subTest(encuadre=fila["id"]):
                detalle = api.get(f"{self.URL_ENCUADRES}{fila['id']}/").json()
                ids_lecturas = [l["id"] for l in detalle["lecturas"]]
                self.assertEqual(ids_lecturas, sorted(ids_lecturas))
                resumen = detalle.pop("resumen")
                del detalle["lecturas"]
                self.assertEqual({k: v for k, v in fila.items() if k not in totales}, detalle)
                self.assertEqual({k: fila[k] for k in totales}, {k: resumen[k] for k in totales})

    def test_resumen_resta_recibido_y_rechazo_sin_cancelados(self):
        api = self._api()
        listado = {e: api.get(f"{self.URL_ENCUADRES}{e}/").json() for e in self.ids_a}
        oc = listado[self.e_oc_varias.pk]["resumen"]
        self.assertEqual(
            [(d["ordenado"], d["ya_recibido"], d["esperado"], d["leido"], d["diferencia"]) for d in oc["detalle"]],
            [("10", "3.0000", "7.0000", "2.0000", "5.0000"), ("10", "0", "10", "1.0000", "9.0000")],
        )
        self.assertEqual(
            (oc["total_esperado"], oc["total_leido"], oc["total_sin_asignar"], oc["completo"]),
            ("17.0000", "4.0000", "1.0000", False),
        )
        vacio = listado[self.e_oc_vacio.pk]
        self.assertEqual(vacio["lecturas"], [])
        self.assertEqual([d["esperado"] for d in vacio["resumen"]["detalle"]], ["7.0000", "10"])
        self.assertEqual((vacio["resumen"]["total_leido"], vacio["resumen"]["total_sin_asignar"]), ("0", "0"))
        op = listado[self.e_op_una.pk]
        self.assertEqual(
            [(d["ordenado"], d["ya_recibido"], d["esperado"], d["leido"]) for d in op["resumen"]["detalle"]],
            [("20.00", "4.0000", "16.0000", "0"), ("5.00", "0", "5.00", "1.0000")],
        )
        self.assertEqual([(l["producto_nombre"], l["producto_variante_nombre"]) for l in op["lecturas"]],
                         [("Playera a", self.t["a"]["variantes"][1].nombre)])

    def test_completo_por_renglon_sin_contar_lo_no_asignado(self):
        """#1464: lecturas sin asignar, o de más en un renglón, no completan el
        encuadre; ``completo`` solo cuando cada renglón llega a su esperado, igual
        en listado y detalle."""
        oc, (a, b) = self._oc("a", [5, 5])
        encuadre = self._encuadre("a", orden_compra=oc)
        api = self._api()

        def completo():
            fila = next(e for e in api.get(self.URL_ENCUADRES).json() if e["id"] == encuadre.pk)
            resumen = api.get(f"{self.URL_ENCUADRES}{encuadre.pk}/").json()["resumen"]
            self.assertEqual(fila["completo"], resumen["completo"])
            return resumen["completo"]

        self._leer(encuadre, None, 10)  # 10 tags sin resolver: total_leido = total_esperado
        self.assertFalse(completo())
        self._leer(encuadre, a, 10)  # A leído de más, B en cero
        self.assertFalse(completo())
        self._leer(encuadre, b, 5)
        self.assertTrue(completo())

    def test_aislamiento_por_empresa(self):
        api = self._api()
        self.assertEqual([e["id"] for e in api.get(self.URL_ENCUADRES).json()], self.ids_a)
        self.assertEqual(api.get(f"{self.URL_ENCUADRES}{self.e_b.pk}/").status_code, 404)
        resp = api.post(f"{self.URL_ENCUADRES}{self.e_b.pk}/lecturas/", {"codigo_tag": "PLA-b-CH"}, format="json")
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(api.post(f"{self.URL_ENCUADRES}{self.e_b.pk}/aceptar/").status_code, 404)
        self.e_b.refresh_from_db()
        self.assertEqual((self.e_b.lecturas.count(), self.e_b.estatus), (1, "PENDIENTE"))
        self.assertEqual([e["id"] for e in self._api("b").get(self.URL_ENCUADRES).json()], [self.e_b.pk])

        sin_empresa = APIClient()
        sin_empresa.force_authenticate(Usuario.objects.create(username="sin778", email="sin778@ec778.test"))
        # Sin empresa ni permisos: el ``R-WMS-RECEPCIONES`` de los GET (#1451) responde
        # 403 antes del alcance.
        self.assertEqual(sin_empresa.get(self.URL_ENCUADRES).status_code, 403)
        # EC-798 (2ad952c): el superusuario ve solo su empresa activa; sin empresa, nada.
        root = APIClient()
        root.force_authenticate(Usuario.objects.create(username="su778", email="su778@ec778.test", is_superuser=True))
        self.assertEqual(root.get(self.URL_ENCUADRES).json(), [])
        root_a = APIClient()
        root_a.force_authenticate(Usuario.objects.create(
            username="su778a", email="su778a@ec778.test", is_superuser=True, empresa=self.t["a"]["empresa"],
        ))
        self.assertEqual([e["id"] for e in root_a.get(self.URL_ENCUADRES).json()], self.ids_a)
        self.assertEqual(root_a.get(f"{self.URL_ENCUADRES}{self.e_b.pk}/").status_code, 404)


class RecepcionRFIDEncuadreResumenYLecturasTests(_EncuadresRFIDFixture, TestCase):
    """EC-998: ``resumen/`` y ``?sin_lecturas=1`` dan el mismo ``resumen`` que el
    detalle sin traer las lecturas; ``GET {id}/lecturas/`` las pagina; ``aceptar/``
    y ``cancelar/`` responden solo la cabecera. Todo en el alcance de la empresa activa."""

    # get_object, renglones, recibido, rechazado y lo leído agrupado por renglón.
    CONSULTAS_RESUMEN = 5
    CABECERA = {
        "id", "tipo_origen", "orden_compra", "orden_compra_folio", "op", "op_folio",
        "recepcion", "recepcion_folio", "recepcion_estatus", "empresa", "sucursal", "proveedor", "proveedor_nombre",
        "almacen", "almacen_nombre", "usuario", "usuario_nombre", "serie_codigo", "fecha_recepcion",
        "remision", "factura_referencia", "observaciones", "estatus", "estatus_label",
        "activo", "created_at", "updated_at",
        "aceptado_por", "aceptado_por_nombre", "fecha_aceptacion", "motivo_cancelacion", "fecha_cancelacion",
        "cancelado_por", "cancelado_por_nombre",
    }

    def _url(self, encuadre, accion=""):
        return f"{self.URL_ENCUADRES}{encuadre.pk}/{accion}"

    def _encuadres_a(self):
        return (self.e_oc_varias, self.e_oc_vacio, self.e_op_una, self.e_oc_una)

    def test_resumen_y_sin_lecturas_iguales_al_detalle(self):
        api = self._api()
        for encuadre in self._encuadres_a():
            with self.subTest(encuadre=encuadre.pk):
                detalle = api.get(self._url(encuadre)).json()
                self.assertEqual(api.get(self._url(encuadre, "resumen/")).json(), detalle["resumen"])
                sin = api.get(self._url(encuadre), {"sin_lecturas": "1"}).json()
                self.assertNotIn("lecturas", sin)
                self.assertEqual(sin, {k: v for k, v in detalle.items() if k != "lecturas"})
        for valor in ("true", "SI"):
            self.assertNotIn("lecturas", api.get(self._url(self.e_oc_una), {"sin_lecturas": valor}).json())
        for valor in ("", "0", "no"):
            self.assertIn("lecturas", api.get(self._url(self.e_oc_una), {"sin_lecturas": valor}).json())

    def test_resumen_no_trae_las_lecturas(self):
        api = self._api()
        self._leer(self.e_oc_varias, self.r1, 30)
        for url, params in ((self._url(self.e_oc_varias, "resumen/"), {}),
                            (self._url(self.e_oc_varias), {"sin_lecturas": "1"})):
            with self.subTest(url=url, params=params):
                with CaptureQueriesContext(connection) as ctx:
                    self.assertEqual(api.get(url, params).status_code, 200)
                self.assertEqual(len(ctx), self.CONSULTAS_RESUMEN)
                de_lecturas = [q["sql"] for q in ctx if '"recepcion_rfid_lectura"' in q["sql"]]
                self.assertEqual(len(de_lecturas), 1)
                self.assertIn("GROUP BY", de_lecturas[0])

    def test_lecturas_paginadas(self):
        api = self._api()
        detalle = api.get(self._url(self.e_oc_varias)).json()["lecturas"]
        self.assertEqual(api.get(self._url(self.e_oc_varias, "lecturas/")).json(), detalle)
        pagina = api.get(self._url(self.e_oc_varias, "lecturas/"), {"limit": 2, "offset": 1}).json()
        self.assertEqual((pagina["count"], pagina["results"]), (len(detalle), detalle[1:3]))
        self.assertIsNotNone(pagina["previous"])
        self.assertEqual(api.get(self._url(self.e_oc_vacio, "lecturas/"), {"limit": 5}).json()["results"], [])
        self.assertEqual(api.get(self._url(self.e_oc_varias, "lecturas/"), {"limit": "x"}).status_code, 400)

    def test_lecturas_sin_ordering_ni_search(self):
        """#1501: siempre por ``id`` ascendente y el OpenAPI ya no publica ``ordering``/``search``."""
        from drf_spectacular.generators import SchemaGenerator

        api = self._api()
        detalle = api.get(self._url(self.e_oc_varias, "lecturas/")).json()
        filtrado = api.get(self._url(self.e_oc_varias, "lecturas/"), {"ordering": "-id", "search": "zzz"})
        self.assertEqual(filtrado.status_code, 200, filtrado.content)
        self.assertEqual(filtrado.json(), detalle)
        operacion = SchemaGenerator().get_schema(request=None, public=True)["paths"][
            "/api/v1/compras/recepcion-rfid-encuadres/{id}/lecturas/"
        ]["get"]
        self.assertEqual({p["name"] for p in operacion["parameters"]}, {"id", "limit", "offset"})

    def test_lecturas_paginadas_no_crecen_con_las_lecturas(self):
        api = self._api()
        with CaptureQueriesContext(connection) as pocas:
            api.get(self._url(self.e_oc_varias, "lecturas/"), {"limit": 50})
        self._leer(self.e_oc_varias, self.r1, 20)
        with CaptureQueriesContext(connection) as muchas:
            api.get(self._url(self.e_oc_varias, "lecturas/"), {"limit": 50})
        self.assertEqual(len(muchas), len(pocas))

    def test_aceptar_y_cancelar_responden_la_cabecera(self):
        api = self._api()
        aceptado = api.post(self._url(self.e_oc_varias, "aceptar/"))
        self.assertEqual(aceptado.status_code, 200, aceptado.content)
        self.assertEqual(set(aceptado.json()), self.CABECERA)
        self.assertEqual((aceptado.json()["estatus"], aceptado.json()["estatus_label"]), ("ACEPTADO", "Aceptado"))
        self.assertIsNotNone(aceptado.json()["fecha_aceptacion"])
        cancelado = api.post(self._url(self.e_oc_varias, "cancelar/"), {"motivo": "Escaneo duplicado"}, format="json")
        self.assertEqual(cancelado.status_code, 200, cancelado.content)
        self.assertEqual(set(cancelado.json()), self.CABECERA)
        self.assertEqual(
            (cancelado.json()["estatus"], cancelado.json()["motivo_cancelacion"], cancelado.json()["aceptado_por"]),
            ("CANCELADO", "Escaneo duplicado", self.t["a"]["usuario"].pk),
        )
        # La bitácora sigue contando las lecturas, ahora sin traerlas.
        evento = AuditoriaEvento.objects.get(accion="ACEPTAR", id_registro=str(self.e_oc_varias.pk))
        self.assertEqual(evento.despues_json["lecturas"], 4)

    def test_cancelar_no_crece_con_lecturas(self):
        api = self._api()
        with CaptureQueriesContext(connection) as pocas:
            api.post(self._url(self.e_oc_una, "cancelar/"), {"motivo": "x"}, format="json")
        self._leer(self.e_oc_varias, self.r1, 20)
        with CaptureQueriesContext(connection) as muchas:
            api.post(self._url(self.e_oc_varias, "cancelar/"), {"motivo": "x"}, format="json")
        self.assertEqual(len(muchas), len(pocas))

    def test_otra_empresa_es_404_tambien_para_el_superusuario(self):
        superusuario = Usuario.objects.create(
            username="ec998-su-778", email="ec998-su-778@ec998.test", empresa=self.t["a"]["empresa"],
            is_superuser=True,
        )
        for usuario in (self.t["a"]["usuario"], superusuario):
            api = APIClient()
            api.force_authenticate(usuario)
            for url, params in ((self._url(self.e_b, "resumen/"), {}), (self._url(self.e_b, "lecturas/"), {}),
                                (self._url(self.e_b), {"sin_lecturas": "1"})):
                with self.subTest(usuario=usuario.username, url=url):
                    self.assertEqual(api.get(url, params).status_code, 404)
            self.assertEqual(api.get(self._url(self.e_oc_una, "resumen/")).status_code, 200)

    def test_lecturas_y_resumen_piden_el_permiso_de_lectura(self):
        usuario = Usuario.objects.create(
            username="ec998-sin", email="ec998-sin@ec998.test", empresa=self.t["a"]["empresa"],
        )
        api = APIClient()
        api.force_authenticate(usuario)
        for accion in ("resumen/", "lecturas/"):
            with self.subTest(accion=accion):
                self.assertEqual(api.get(self._url(self.e_oc_una, accion)).status_code, 403)
        _conceder(usuario, "R-WMS-RECEPCIONES")
        for accion in ("resumen/", "lecturas/"):
            with self.subTest(accion=accion, permiso=True):
                self.assertEqual(api.get(self._url(self.e_oc_una, accion)).status_code, 200)
        # Leer no basta para escribir.
        self.assertEqual(
            api.post(self._url(self.e_oc_una, "lecturas/"), {"epcs": ["ABCDEF0123456789"]}, format="json").status_code,
            403,
        )


class RecepcionRFIDEncuadreBloqueoTests(_EncuadresRFIDFixture, TestCase):
    """EC-981: ``aceptar/``, ``cancelar/`` y ``lecturas/`` deciden con el estatus de
    la fila bloqueada, no con el que leyó ``get_object()``. La carrera se simula
    como en ``test_aceptar_relee_el_estatus_bajo_el_lock`` de OC: ``get_object``
    devuelve la copia vieja y la base ya tiene el cambio confirmado en medio."""

    def _viejo(self, encuadre):
        return copy.copy(RecepcionRFIDEncuadre.objects.select_related(
            "orden_compra", "op", "almacen", "proveedor", "sucursal", "aceptado_por", "cancelado_por",
        ).get(pk=encuadre.pk))

    def _post(self, encuadre, accion, data=None, viejo=None):
        from compras.api.views import RecepcionRFIDEncuadreViewSet

        url = f"{self.URL_ENCUADRES}{encuadre.pk}/{accion}/"
        if viejo is None:
            return self._api().post(url, data or {}, format="json")
        with mock.patch.object(RecepcionRFIDEncuadreViewSet, "get_object", return_value=viejo):
            return self._api().post(url, data or {}, format="json")

    def _cancelar_en_base(self, encuadre):
        RecepcionRFIDEncuadre.objects.filter(pk=encuadre.pk).update(
            estatus="CANCELADO", motivo_cancelacion="concurrente", fecha_cancelacion=timezone.now(),
            cancelado_por=self.t["a"]["usuario"],
        )

    def test_aceptar_no_pisa_una_cancelacion_confirmada_en_medio(self):
        encuadre = self.e_oc_una
        viejo = self._viejo(encuadre)
        self._cancelar_en_base(encuadre)
        eventos = AuditoriaEvento.objects.filter(id_registro=str(encuadre.pk), accion="ACEPTAR")

        resp = self._post(encuadre, "aceptar", viejo=viejo)

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"estatus": "Solo se puede aceptar un encuadre pendiente."})
        encuadre.refresh_from_db()
        self.assertEqual(
            (encuadre.estatus, encuadre.motivo_cancelacion, encuadre.aceptado_por_id, encuadre.fecha_aceptacion),
            ("CANCELADO", "concurrente", None, None),
        )
        self.assertFalse(eventos.exists())

    def test_cancelar_escribe_y_responde_la_fila_bloqueada(self):
        """Aceptado en medio (aceptado → cancelado sigue permitido sin recepción):
        la respuesta y la auditoría traen el estado real, no el de ``get_object``."""
        encuadre = self.e_oc_una
        viejo = self._viejo(encuadre)
        usuario = self.t["a"]["usuario"]
        RecepcionRFIDEncuadre.objects.filter(pk=encuadre.pk).update(
            estatus="ACEPTADO", aceptado_por=usuario, fecha_aceptacion=timezone.now(),
        )

        resp = self._post(encuadre, "cancelar", {"motivo": "Escaneo duplicado"}, viejo=viejo)

        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual((data["estatus"], data["aceptado_por"], data["motivo_cancelacion"]),
                         ("CANCELADO", usuario.pk, "Escaneo duplicado"))
        # Solo la cabecera (EC-998): sin ``lecturas[]`` ni ``resumen``.
        self.assertNotIn("lecturas", data)
        self.assertNotIn("resumen", data)
        evento = AuditoriaEvento.objects.get(id_registro=str(encuadre.pk), accion="CANCELAR")
        self.assertEqual(evento.antes_json, {"estatus": "ACEPTADO"})

    def test_lecturas_rechaza_encuadre_aceptado_o_cancelado_en_medio(self):
        for estatus in ("ACEPTADO", "CANCELADO"):
            with self.subTest(estatus=estatus):
                encuadre = self._encuadre("a", orden_compra=self.oc1)
                viejo = self._viejo(encuadre)
                RecepcionRFIDEncuadre.objects.filter(pk=encuadre.pk).update(estatus=estatus)

                resp = self._post(encuadre, "lecturas", {"codigo_tag": "PLA-a-CH"}, viejo=viejo)

                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(resp.json(), {"estatus": "Solo se puede escanear un encuadre pendiente."})
                self.assertFalse(encuadre.lecturas.exists())

    def test_las_tres_acciones_bloquean_la_fila_antes_de_escribir(self):
        casos = [
            ("lecturas", {"codigo_tag": "PLA-a-CH"}, 'FOR UPDATE'),
            ("aceptar", {}, 'FOR UPDATE OF "recepcion_rfid_encuadre"'),
            ("cancelar", {"motivo": "x"}, 'FOR UPDATE OF "recepcion_rfid_encuadre"'),
        ]
        encuadre = self.e_oc_vacio
        for accion, data, candado in casos:
            with self.subTest(accion=accion):
                with CaptureQueriesContext(connection) as ctx:
                    resp = self._post(encuadre, accion, data)
                self.assertIn(resp.status_code, (200, 201), resp.content)
                sql = [q["sql"] for q in ctx.captured_queries]
                bloqueo = next(i for i, q in enumerate(sql) if candado in q and "recepcion_rfid_encuadre" in q)
                escritura = next(i for i, q in enumerate(sql) if q.lstrip().upper().startswith(("INSERT", "UPDATE")))
                self.assertLess(bloqueo, escritura)

    def test_tag_repetido_por_integrityerror_es_400_como_el_repetido(self):
        """El mismo tag escrito entre el ``exists()`` y el INSERT (otro camino que no
        toma el candado, o un doble envío del lector) llega a la constraint única:
        el mismo 400 que un tag repetido, no un 500."""
        from django.db.models.query import QuerySet

        encuadre = self.e_oc_vacio
        # El otro envío ya escribió el tag, pero el ``exists()`` de este no lo vio.
        RecepcionRFIDLectura.objects.create(encuadre=encuadre, codigo_tag="PLA-a-CH", cantidad_leida=Decimal("1"))
        real_exists = QuerySet.exists

        def exists_sin_ver_la_otra_lectura(qs):
            return False if qs.model is RecepcionRFIDLectura else real_exists(qs)

        with mock.patch.object(QuerySet, "exists", autospec=True, side_effect=exists_sin_ver_la_otra_lectura):
            resp = self._post(encuadre, "lecturas", {"codigo_tag": "PLA-a-CH"})
        repetido = self._post(encuadre, "lecturas", {"codigo_tag": "PLA-a-CH"})

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"codigo_tag": "Este tag ya fue leído en este encuadre."})
        self.assertEqual((repetido.status_code, repetido.json()), (400, resp.json()))
        self.assertEqual(encuadre.lecturas.filter(codigo_tag="PLA-a-CH").count(), 1)
        # La transacción sigue sana: la siguiente lectura entra.
        self.assertEqual(self._post(encuadre, "lecturas", {"codigo_tag": "PLA-a-M"}).status_code, 201)

    def test_tag_repetido_se_reconoce_por_diag_y_por_texto_de_respaldo(self):
        """Con psycopg 3 manda ``diag.constraint_name``, sin depender del idioma del
        mensaje; sin ``diag`` (otro driver) se busca el nombre en el texto."""
        from types import SimpleNamespace

        from django.db import IntegrityError

        from compras.api.views import RecepcionRFIDEncuadreViewSet as VS

        def error(texto, constraint=None):
            exc = IntegrityError(texto)
            if constraint is not None:
                causa = Exception(texto)
                causa.diag = SimpleNamespace(constraint_name=constraint)
                exc.__cause__ = causa
            return exc

        casos = [
            (error("llave duplicada viola restricción de unicidad", VS.UNIQUE_TAG), True),
            (error(f"menciona {VS.UNIQUE_TAG} pero es otra", "fk_lectura_producto"), False),
            (error(f'duplicate key value violates unique constraint "{VS.UNIQUE_TAG}"'), True),
            (error("violates foreign key constraint"), False),
        ]
        for exc, esperado in casos:
            with self.subTest(exc=str(exc)):
                self.assertIs(VS._es_tag_repetido(exc), esperado)

    def test_integrityerror_real_trae_diag_con_la_constraint(self):
        from django.db import IntegrityError, transaction

        from compras.api.views import RecepcionRFIDEncuadreViewSet as VS

        RecepcionRFIDLectura.objects.create(encuadre=self.e_oc_vacio, codigo_tag="DUP", cantidad_leida=Decimal("1"))
        with self.assertRaises(IntegrityError) as ctx, transaction.atomic():
            RecepcionRFIDLectura.objects.create(encuadre=self.e_oc_vacio, codigo_tag="DUP", cantidad_leida=Decimal("1"))
        self.assertEqual(ctx.exception.__cause__.diag.constraint_name, VS.UNIQUE_TAG)

    def test_otra_integrityerror_no_se_disfraza_de_tag_repetido(self):
        from django.db import IntegrityError

        with mock.patch.object(RecepcionRFIDLectura.objects, "create", side_effect=IntegrityError("fk_x")):
            with self.assertRaises(IntegrityError):
                self._post(self.e_oc_vacio, "lecturas", {"codigo_tag": "PLA-a-CH"})

    def test_aceptar_despues_de_cancelar_conserva_la_cancelacion(self):
        encuadre = self.e_oc_una
        self.assertEqual(self._post(encuadre, "cancelar", {"motivo": "Error"}).status_code, 200)
        resp = self._post(encuadre, "aceptar")
        self.assertEqual(resp.status_code, 400, resp.content)
        encuadre.refresh_from_db()
        self.assertEqual((encuadre.estatus, encuadre.motivo_cancelacion, encuadre.aceptado_por_id),
                         ("CANCELADO", "Error", None))


class RecepcionRFIDEncuadreListadoTests(_EncuadresRFIDFixture, TestCase):
    """EC-981: listado ligero, paginado, con filtros, búsqueda y orden, siempre
    dentro de la empresa activa."""

    def _ids(self, params=None, clave="a"):
        resp = self._api(clave).get(self.URL_ENCUADRES, params or {})
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        return [e["id"] for e in (data["results"] if isinstance(data, dict) else data)]

    def _error(self, params):
        resp = self._api().get(self.URL_ENCUADRES, params)
        self.assertEqual(resp.status_code, 400, resp.content)
        return resp.json()

    def test_fila_sin_lecturas_ni_resumen_y_detalle_intacto(self):
        fila = next(e for e in self._api().get(self.URL_ENCUADRES).json() if e["id"] == self.e_oc_varias.pk)
        self.assertNotIn("lecturas", fila)
        self.assertNotIn("resumen", fila)
        self.assertEqual(
            (fila["orden_compra_folio"], fila["proveedor_nombre"], fila["almacen_nombre"], fila["estatus"]),
            (self.oc1.folio, "Proveedor a", "Almacén a", "PENDIENTE"),
        )
        self.assertEqual(
            (fila["total_esperado"], fila["total_leido"], fila["total_sin_asignar"], fila["completo"]),
            ("17.0000", "4.0000", "1.0000", False),
        )
        vacio = next(e for e in self._api().get(self.URL_ENCUADRES).json() if e["id"] == self.e_oc_vacio.pk)
        self.assertEqual((vacio["total_leido"], vacio["total_sin_asignar"]), ("0", "0"))
        detalle = self._api().get(f"{self.URL_ENCUADRES}{self.e_oc_varias.pk}/").json()
        self.assertEqual(len(detalle["lecturas"]), 4)
        self.assertEqual(detalle["resumen"]["total_esperado"], "17.0000")

    def test_paginacion_opcional(self):
        self.assertEqual(self._ids(), self.ids_a)  # sin ?limit=, el arreglo de siempre
        resp = self._api().get(self.URL_ENCUADRES, {"limit": 3}).json()
        self.assertEqual((resp["count"], len(resp["results"])), (4, 3))
        self.assertIsNotNone(resp["next"])
        self.assertEqual(self._ids({"limit": 3, "offset": 3}), self.ids_a[3:])
        self.assertIn("limit", self._error({"limit": 0}))

    def test_paginado_no_crece_con_encuadres(self):
        api = self._api()
        with CaptureQueriesContext(connection) as pocas:
            api.get(self.URL_ENCUADRES, {"limit": 50})
        self._agregar_lote(n_encuadres=4, n_lecturas=6)
        with CaptureQueriesContext(connection) as muchas:
            self.assertEqual(api.get(self.URL_ENCUADRES, {"limit": 50}).json()["count"], 8)
        self.assertEqual(len(muchas), len(pocas))

    def test_renglones_del_listado_sin_joins(self):
        """El total esperado del listado lee solo ``id``/orden/``cantidad`` de los
        renglones (EC-981); el detalle conserva su consulta completa."""
        with CaptureQueriesContext(connection) as ctx:
            self._api().get(self.URL_ENCUADRES)
        renglones = [q["sql"] for q in ctx.captured_queries
                     if 'FROM "orden_compra_detalle"' in q["sql"] or 'FROM "ordenes_produccion_detalles"' in q["sql"]]
        self.assertEqual(len(renglones), 2, renglones)
        for sql in renglones:
            self.assertNotIn("JOIN", sql.upper())

    def test_filtro_estatus(self):
        RecepcionRFIDEncuadre.objects.filter(pk=self.e_oc_vacio.pk).update(estatus="ACEPTADO")
        RecepcionRFIDEncuadre.objects.filter(pk=self.e_op_una.pk).update(estatus="CANCELADO")
        self.assertEqual(self._ids({"estatus": "PENDIENTE"}), [self.e_oc_una.pk, self.e_oc_varias.pk])
        self.assertEqual(self._ids({"estatus": "aceptado,CANCELADO"}), [self.e_op_una.pk, self.e_oc_vacio.pk])
        self.assertIn("estatus", self._error({"estatus": "BORRADOR"}))
        self.assertIn("estatus", self._error({"estatus": ","}))

    def test_filtros_de_origen_y_fecha(self):
        self.assertEqual(self._ids({"tipo_origen": "op"}), [self.e_op_una.pk])
        self.assertIn("tipo_origen", self._error({"tipo_origen": "SM"}))
        self.assertEqual(self._ids({"orden_compra": self.oc1.pk}), [self.e_oc_vacio.pk, self.e_oc_varias.pk])
        self.assertEqual(self._ids({"op": self.op1.pk}), [self.e_op_una.pk])
        self.assertEqual(self._ids({"proveedor": self.t["a"]["proveedor"].pk}),
                         [self.e_oc_una.pk, self.e_oc_vacio.pk, self.e_oc_varias.pk])
        self.assertEqual(self._ids({"almacen": self.t["a"]["almacen"].pk}), self.ids_a)
        self.assertIn("proveedor", self._error({"proveedor": "x"}))
        hoy = timezone.localdate()
        self.assertEqual(self._ids({"fecha_desde": hoy.isoformat(), "fecha_hasta": hoy.isoformat()}), self.ids_a)
        self.assertEqual(self._ids({"fecha_desde": (hoy + timedelta(days=1)).isoformat()}), [])
        self.assertIn("fecha_desde", self._error({"fecha_desde": "ayer"}))

    def test_busqueda_por_folio_proveedor_y_remision(self):
        RecepcionRFIDEncuadre.objects.filter(pk=self.e_oc_vacio.pk).update(remision="REM-981")
        self.assertEqual(self._ids({"search": self.op1.folio_op}), [self.e_op_una.pk])
        self.assertEqual(self._ids({"search": "proveedor a"}),
                         [self.e_oc_una.pk, self.e_oc_vacio.pk, self.e_oc_varias.pk])
        self.assertEqual(self._ids({"search": "rem-981"}), [self.e_oc_vacio.pk])
        # ``?search=`` (y los filtros) no aplican al detalle ni a sus acciones.
        detalle = self._api().get(f"{self.URL_ENCUADRES}{self.e_oc_una.pk}/", {"search": "zzz", "estatus": "CANCELADO"})
        self.assertEqual(detalle.status_code, 200)

    def test_ordenamiento(self):
        self.assertEqual(self._ids({"ordering": "created_at"}), self.ids_a[::-1])
        RecepcionRFIDEncuadre.objects.filter(pk=self.e_op_una.pk).update(fecha_aceptacion=timezone.now())
        # NULL al final también en DESC.
        self.assertEqual(self._ids({"ordering": "-fecha_aceptacion"})[0], self.e_op_una.pk)
        self.assertEqual(self._ids({"ordering": "fecha_aceptacion"})[0], self.e_op_una.pk)
        # Fuera de la lista blanca se ignora (orden por defecto).
        self.assertEqual(self._ids({"ordering": "usuario__password"}), self.ids_a)

    def test_filtros_y_busqueda_no_cruzan_empresas(self):
        b = self.t["b"]
        self.assertEqual(self._ids({"proveedor": b["proveedor"].pk}), [])
        self.assertEqual(self._ids({"almacen": b["almacen"].pk}), [])
        self.assertEqual(self._ids({"sucursal": b["sucursal"].pk}), [])
        self.assertEqual(self._ids({"orden_compra": self.e_b.orden_compra_id}), [])
        self.assertEqual(self._ids({"search": "Proveedor b"}), [])
        self.assertEqual(self._api().get(self.URL_ENCUADRES, {"limit": 10, "search": "Proveedor"}).json()["count"], 3)
        self.assertEqual(self._ids({"search": "Proveedor"}, clave="b"), [self.e_b.pk])
        self.assertEqual(self._ids({"estatus": "PENDIENTE", "limit": 10}, clave="b"), [self.e_b.pk])


class RecepcionRFIDEncuadreSinRecepcionTests(_EncuadresRFIDFixture, TestCase):
    """EC-1026: ``?sin_recepcion=`` en el listado de encuadres y la recepción ligada
    (``recepcion_folio``/``recepcion_estatus``) en listado, detalle y cabecera."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        # e_oc_una queda ligado a una recepción En calidad de su OC.
        oc2 = cls.e_oc_una.orden_compra
        cls.recepcion = cls._recibir(
            "a", oc2.ordencompradetalle_set.get(), 1, orden_compra=oc2,
            estatus=Recepcion.EstatusRecepcion.EN_CALIDAD,
        ).recepcion
        RecepcionRFIDEncuadre.objects.filter(pk=cls.e_oc_una.pk).update(recepcion=cls.recepcion)
        cls.libres_a = [i for i in cls.ids_a if i != cls.e_oc_una.pk]

    def _get(self, params=None, clave="a"):
        resp = self._api(clave).get(self.URL_ENCUADRES, params or {})
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        return data["results"] if isinstance(data, dict) else data

    def _ids(self, params=None, clave="a"):
        return [e["id"] for e in self._get(params, clave)]

    def test_sin_recepcion_true_false_y_sin_parametro(self):
        self.assertEqual(self._ids(), self.ids_a)
        self.assertEqual(self._ids({"sin_recepcion": ""}), self.ids_a)
        for valor in ("true", "1", "TRUE"):
            with self.subTest(valor=valor):
                self.assertEqual(self._ids({"sin_recepcion": valor}), self.libres_a)
        for valor in ("false", "0"):
            with self.subTest(valor=valor):
                self.assertEqual(self._ids({"sin_recepcion": valor}), [self.e_oc_una.pk])

    def test_sin_recepcion_invalido_es_400(self):
        for valor in ("si", "2", "null"):
            with self.subTest(valor=valor):
                resp = self._api().get(self.URL_ENCUADRES, {"sin_recepcion": valor})
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(resp.json(), {"sin_recepcion": ["Debe ser true o false."]})  # lista, como `estatus` (#1627)

    def test_se_combina_con_los_demas_filtros_y_la_paginacion(self):
        """El caso de Nueva Recepción (EC-985): aceptados, de la OC y el almacén, sin ligar."""
        RecepcionRFIDEncuadre.objects.filter(pk__in=self.ids_a).update(estatus="ACEPTADO")
        oc2 = self.e_oc_una.orden_compra_id
        almacen = self.t["a"]["almacen"].pk
        base = {"estatus": "ACEPTADO", "orden_compra": oc2, "almacen": almacen}
        self.assertEqual(self._ids({**base, "sin_recepcion": "true"}), [])
        self.assertEqual(self._ids({**base, "sin_recepcion": "false"}), [self.e_oc_una.pk])
        libre = self._encuadre("a", orden_compra=self.e_oc_una.orden_compra)
        RecepcionRFIDEncuadre.objects.filter(pk=libre.pk).update(estatus="ACEPTADO")
        self.assertEqual(self._ids({**base, "sin_recepcion": "true"}), [libre.pk])
        pagina = self._api().get(self.URL_ENCUADRES, {"sin_recepcion": "true", "limit": 2}).json()
        self.assertEqual((pagina["count"], len(pagina["results"])), (4, 2))
        self.assertEqual(self._ids({"sin_recepcion": "true", "orden_compra": self.oc1.pk}),
                         [self.e_oc_vacio.pk, self.e_oc_varias.pk])

    def test_no_cruza_empresas(self):
        self.assertNotIn(self.e_b.pk, self._ids({"sin_recepcion": "true"}))
        self.assertEqual(self._ids({"sin_recepcion": "true"}, clave="b"), [self.e_b.pk])
        self.assertEqual(self._ids({"sin_recepcion": "false"}, clave="b"), [])

    def test_recepcion_folio_y_estatus_en_listado_detalle_y_cabecera(self):
        api = self._api()
        filas = {e["id"]: e for e in self._get()}
        ligado = (self.recepcion.pk, self.recepcion.folio, Recepcion.EstatusRecepcion.EN_CALIDAD)
        campos = ("recepcion", "recepcion_folio", "recepcion_estatus")
        self.assertEqual(tuple(filas[self.e_oc_una.pk][c] for c in campos), ligado)
        self.assertEqual(tuple(filas[self.e_oc_vacio.pk][c] for c in campos), (None, None, None))
        for url in (f"{self.URL_ENCUADRES}{self.e_oc_una.pk}/", f"{self.URL_ENCUADRES}{self.e_oc_una.pk}/?sin_lecturas=1"):
            with self.subTest(url=url):
                self.assertEqual(tuple(api.get(url).json()[c] for c in campos), ligado)
        detalle = api.get(f"{self.URL_ENCUADRES}{self.e_oc_vacio.pk}/").json()
        self.assertEqual(tuple(detalle[c] for c in campos), (None, None, None))
        # Cabecera de aceptar/ (EC-998): también los trae.
        cabecera = api.post(f"{self.URL_ENCUADRES}{self.e_oc_vacio.pk}/aceptar/").json()
        self.assertEqual(tuple(cabecera[c] for c in campos), (None, None, None))
        # El estatus sigue el de la recepción.
        Recepcion.objects.filter(pk=self.recepcion.pk).update(estatus=Recepcion.EstatusRecepcion.CERRADA)
        self.assertEqual(api.get(f"{self.URL_ENCUADRES}{self.e_oc_una.pk}/").json()["recepcion_estatus"],
                         Recepcion.EstatusRecepcion.CERRADA)

    def _ligar_nuevo(self, origen):
        """Encuadre nuevo de una OC u OP propia, ligado a su propia recepción."""
        if origen == "oc":
            orden, (renglon,) = self._oc("a", [5])
            encuadre = self._encuadre("a", orden_compra=orden)
            recepcion = self._recibir("a", renglon, 1, orden_compra=orden).recepcion
        else:
            orden, (renglon,) = self._op("a", [5])
            encuadre = self._encuadre("a", op=orden)
            recepcion = self._recibir("a", renglon, 1, op=orden).recepcion
        RecepcionRFIDEncuadre.objects.filter(pk=encuadre.pk).update(recepcion=recepcion)

    def _consultas(self, params=None):
        with CaptureQueriesContext(connection) as capturadas:
            resp = self._api().get(self.URL_ENCUADRES, params or {})
        self.assertEqual(resp.status_code, 200, resp.content)
        return len(capturadas), len(resp.json())

    def test_listado_no_crece_en_consultas_con_recepciones_ligadas(self):
        """Las páginas comparadas mezclan OC y OP (el resumen consulta cada lado
        por separado), así que el número es el mismo con y sin filtro; y no crece
        al ligar más encuadres: un N+1 de ``recepcion_folio``/``recepcion_estatus``
        sumaría una consulta por fila ligada."""
        self._ligar_nuevo("op")  # ligados: e_oc_una (OC) + uno de OP
        base, filas = self._consultas()
        self.assertEqual(filas, 5)
        self.assertEqual(self._consultas({"sin_recepcion": "false"}), (base, 2))
        self.assertEqual(self._consultas({"sin_recepcion": "true"}), (base, 3))  # e_oc_* y e_op_una
        for origen in ("oc", "op", "oc", "op"):
            self._ligar_nuevo(origen)
        self.assertEqual(self._consultas({"sin_recepcion": "false"}), (base, 6))
        self.assertEqual(self._consultas(), (base, 9))

    JOIN_RECEPCION = '"recepcion_rfid_encuadre"."recepcion_id" = "recepciones"."id"'

    def _joins_a_recepcion(self, metodo, url, data=None):
        with CaptureQueriesContext(connection) as capturadas:
            resp = getattr(self._api(), metodo)(url, data, format="json") if data else getattr(self._api(), metodo)(url)
        self.assertLess(resp.status_code, 300, resp.content)
        return [q["sql"] for q in capturadas if self.JOIN_RECEPCION in q["sql"]]

    def test_escaneo_y_resumen_no_unen_recepciones(self):
        """``lecturas/`` corre una vez por pieza: no paga el JOIN de la recepción
        ligada; las que la responden, sí (en sus consultas de siempre, sin viajes extra)."""
        # Ligado y Pendiente a propósito: con ``recepcion_id`` el JOIN se notaría.
        RecepcionRFIDEncuadre.objects.filter(pk=self.e_oc_varias.pk).update(recepcion=self.recepcion)
        url = f"{self.URL_ENCUADRES}{self.e_oc_varias.pk}/"
        sin_join = {
            "POST lecturas/ (codigo_tag)": ("post", f"{url}lecturas/", {"codigo_tag": "PLA-a-CH"}),
            "GET lecturas/": ("get", f"{url}lecturas/", None),
            "GET resumen/": ("get", f"{url}resumen/", None),
        }
        for nombre, (metodo, ruta, data) in sin_join.items():
            with self.subTest(accion=nombre):
                self.assertEqual(self._joins_a_recepcion(metodo, ruta, data), [])
        con_join = {"GET listado": ("get", self.URL_ENCUADRES, None), "GET detalle": ("get", url, None),
                    "POST aceptar/": ("post", f"{url}aceptar/", None)}
        for nombre, (metodo, ruta, data) in con_join.items():
            with self.subTest(accion=nombre):
                self.assertTrue(self._joins_a_recepcion(metodo, ruta, data))  # aceptar/: get_object y el bloqueo


class RecepcionEncuadreRFIDLigaTests(TestCase):
    """#1441 / EC-1026: ``recepcion.encuadre_rfid`` en ``POST recepciones/onboarding/``.
    Liga el encuadre aceptado de la misma OC/OP y la empresa; cualquier rechazo es
    400 ``{"encuadre_rfid": [...]}`` sin crear la recepción. Cancelar la recepción
    libera el encuadre para ligarlo de nuevo."""

    NO_ENCONTRADO = "Encuadre RFID no encontrado."
    NO_ACEPTADO = "Solo se recibe con un encuadre aceptado."
    YA_LIGADO = "El encuadre ya está ligado a otra recepción."
    OTRA_ORDEN = "El encuadre es de otra orden."

    # Misma OC (100 y 5 piezas), OP (10 y 3), serie RC y usuario con permisos de recepciones.
    # El classmethod sin ligar (``__dict__``), para que ``cls`` sea esta clase.
    _setup_onboarding = RecepcionOnboardingRenglonesTests.__dict__["setUpTestData"]
    _huella = RecepcionOnboardingRenglonesTests._huella

    @classmethod
    def setUpTestData(cls):
        cls._setup_onboarding()
        cls.admin = Usuario.objects.create(
            username="adm@ec1026.test", email="adm@ec1026.test", empresa=cls.empresa, is_admin_empresa=True,
        )
        cls.empresa_b = Empresa.objects.create(codigo="ec1026-b", razon_social="EC1026 B SA")
        sucursal_b = Sucursal.objects.create(empresa=cls.empresa_b, codigo="E26", nombre="EC1026 B")
        cls.otra = {
            "empresa": cls.empresa_b, "sucursal": sucursal_b,
            "almacen": Almacen.objects.create(empresa=cls.empresa_b, sucursal=sucursal_b, codigo="B26", nombre="B26"),
            "usuario": Usuario.objects.create(username="u@ec1026-b.test", email="u@ec1026-b.test", empresa=cls.empresa_b),
        }

    def _encuadre(self, orden_compra=None, op=None, estatus=RecepcionRFIDEncuadre.Estatus.ACEPTADO, tenant=None):
        t = tenant or {"empresa": self.empresa, "sucursal": self.sucursal, "almacen": self.almacen, "usuario": self.usuario}
        return RecepcionRFIDEncuadre.objects.create(
            tipo_origen="OC" if orden_compra else "OP", orden_compra=orden_compra, op=op, estatus=estatus,
            fecha_recepcion=timezone.now(), **t,
        )

    def _post(self, origen, encuadre_id, cantidad="1"):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        if origen == "oc":
            encabezado = {"orden_compra": self.oc.pk}
            detalle = {"orden_compra_detalle": self.oc_detalle.pk, "cantidad_recibida": cantidad}
        else:
            encabezado = {"orden_produccion": self.op.pk}
            detalle = {"orden_produccion_detalle": self.op_detalle.pk, "cantidad_recibida": cantidad}
        encabezado.update({"almacen": self.almacen.pk, "serie_codigo": "RC", "encuadre_rfid": encuadre_id})
        return client.post(RECEPCION_ONBOARDING_URL, {"recepcion": encabezado, "detalle": [detalle]}, format="json")

    def _recibir_ok(self, origen, encuadre):
        resp = self._post(origen, encuadre.pk)
        self.assertEqual(resp.status_code, 200, resp.content)
        recepcion = Recepcion.objects.get(pk=resp.json()["recepcion"]["id"])
        encuadre.refresh_from_db()
        self.assertEqual(encuadre.recepcion_id, recepcion.pk)
        return recepcion

    def _assert_rechazo(self, origen, encuadre_id, mensaje):
        antes = self._huella()
        ligado_antes = (
            RecepcionRFIDEncuadre.objects.filter(pk=encuadre_id).values_list("recepcion_id", flat=True).first()
        )
        resp = self._post(origen, encuadre_id)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"encuadre_rfid": [mensaje]})
        # Ni recepción, ni renglones, ni folio, ni estatus de la OC/OP; el encuadre, igual.
        self.assertEqual(self._huella(), antes)
        self.assertEqual(
            RecepcionRFIDEncuadre.objects.filter(pk=encuadre_id).values_list("recepcion_id", flat=True).first(),
            ligado_antes,
        )

    def _cancelar(self, recepcion):
        client = APIClient()
        client.force_authenticate(user=self.admin)
        return client.post(f"{RECEPCIONES_URL}{recepcion.pk}/cancelar/", {"motivo": "Captura duplicada"}, format="json")

    # --- liga correcta ------------------------------------------------------------

    def test_liga_encuadre_de_oc(self):
        encuadre = self._encuadre(orden_compra=self.oc)
        recepcion = self._recibir_ok("oc", encuadre)
        self.assertEqual(recepcion.estatus, Recepcion.EstatusRecepcion.EN_CALIDAD)
        self.assertEqual(encuadre.estatus, RecepcionRFIDEncuadre.Estatus.ACEPTADO)

    def test_liga_encuadre_de_op(self):
        encuadre = self._encuadre(op=self.op)
        recepcion = self._recibir_ok("op", encuadre)
        self.assertEqual(recepcion.op_id, self.op.pk)

    def test_sin_encuadre_rfid_no_liga_nada(self):
        encuadre = self._encuadre(orden_compra=self.oc)
        resp = self._post("oc", None)
        self.assertEqual(resp.status_code, 200, resp.content)
        encuadre.refresh_from_db()
        self.assertIsNone(encuadre.recepcion_id)

    def test_el_listado_y_detalle_muestran_la_recepcion_ligada(self):
        encuadre = self._encuadre(orden_compra=self.oc)
        recepcion = self._recibir_ok("oc", encuadre)
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        url = "/api/v1/compras/recepcion-rfid-encuadres/"
        fila = client.get(url, {"sin_recepcion": "false"}).json()[0]
        detalle = client.get(f"{url}{encuadre.pk}/").json()
        for data in (fila, detalle):
            self.assertEqual(
                (data["recepcion"], data["recepcion_folio"], data["recepcion_estatus"]),
                (recepcion.pk, recepcion.folio, Recepcion.EstatusRecepcion.EN_CALIDAD),
            )
        self.assertEqual(client.get(url, {"sin_recepcion": "true"}).json(), [])

    # --- los cuatro 400 -------------------------------------------------------------

    def test_no_encontrado(self):
        self._assert_rechazo("oc", 999_999_999, self.NO_ENCONTRADO)

    def test_no_aceptado(self):
        E = RecepcionRFIDEncuadre.Estatus
        for estatus in (E.PENDIENTE, E.CANCELADO):
            with self.subTest(estatus=estatus):
                self._assert_rechazo("oc", self._encuadre(orden_compra=self.oc, estatus=estatus).pk, self.NO_ACEPTADO)

    def test_ya_ligado(self):
        encuadre = self._encuadre(orden_compra=self.oc)
        self._recibir_ok("oc", encuadre)
        self._assert_rechazo("oc", encuadre.pk, self.YA_LIGADO)

    def test_de_otra_orden(self):
        otra_oc = OrdenCompra.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, proveedor=self.oc.proveedor, moneda=self.oc.moneda,
            usuario=self.usuario, fecha_oc=timezone.localdate(), estatus=OrdenCompra.EstatusOrdenCompra.AUTORIZADA,
        )
        casos = {
            "OC distinta": ("oc", self._encuadre(orden_compra=otra_oc)),
            "encuadre de OP, recepción de OC": ("oc", self._encuadre(op=self.op)),
            "encuadre de OC, recepción de OP": ("op", self._encuadre(orden_compra=self.oc)),
        }
        for caso, (origen, encuadre) in casos.items():
            with self.subTest(caso=caso):
                self._assert_rechazo(origen, encuadre.pk, self.OTRA_ORDEN)

    def test_encuadre_de_otra_empresa_no_se_liga(self):
        # Misma OC: solo el alcance por empresa lo rechaza, igual que uno inexistente.
        ajeno = self._encuadre(orden_compra=self.oc, tenant=self.otra)
        self._assert_rechazo("oc", ajeno.pk, self.NO_ENCONTRADO)
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        url = "/api/v1/compras/recepcion-rfid-encuadres/"
        self.assertNotIn(ajeno.pk, [e["id"] for e in client.get(url, {"sin_recepcion": "true"}).json()])
        self.assertEqual(client.get(f"{url}{ajeno.pk}/").status_code, 404)

    # --- dos recepciones, un encuadre ----------------------------------------------

    def test_segunda_recepcion_con_el_mismo_encuadre_es_ya_ligado(self):
        encuadre = self._encuadre(op=self.op)
        primera = self._recibir_ok("op", encuadre)
        self._assert_rechazo("op", encuadre.pk, self.YA_LIGADO)
        encuadre.refresh_from_db()
        self.assertEqual(encuadre.recepcion_id, primera.pk)

    # --- cancelar libera ------------------------------------------------------------

    def test_cancelar_la_recepcion_libera_el_encuadre_y_se_vuelve_a_ligar(self):
        for origen in ("oc", "op"):
            with self.subTest(origen=origen):
                encuadre = self._encuadre(**({"orden_compra": self.oc} if origen == "oc" else {"op": self.op}))
                recepcion = self._recibir_ok(origen, encuadre)
                resp = self._cancelar(recepcion)
                self.assertEqual(resp.status_code, 200, resp.content)
                encuadre.refresh_from_db()
                self.assertEqual(
                    (encuadre.recepcion_id, encuadre.estatus), (None, RecepcionRFIDEncuadre.Estatus.ACEPTADO),
                )
                evento = AuditoriaEvento.objects.get(
                    modulo="compras", accion="CANCELAR", tabla=Recepcion._meta.db_table, id_registro=str(recepcion.pk),
                )
                self.assertEqual(evento.despues_json["encuadres_rfid_liberados"], [encuadre.pk])
                nueva = self._recibir_ok(origen, encuadre)
                self.assertNotEqual(nueva.pk, recepcion.pk)


class RecepcionRetrieveOrigenTallaTests(TestCase):
    """EC-879: folio del origen y talla en el retrieve de recepciones.

    ``orden_compra_folio`` y ``op_folio`` siempre vienen; el que no corresponde a
    ``tipo_origen`` es ``null``. Cada renglón trae ``producto_variante_talla``
    (``null`` sin variante o sin talla). El número de consultas no crece con los
    renglones, ni en ``GET /recepciones/{id}/`` ni en las recepciones anidadas de
    ``GET /ordenes/{id}/``.
    """

    @classmethod
    def setUpTestData(cls):
        from catalogo.models import Talla
        from produccion.models import OrdenProduccion

        cls.empresa = Empresa.objects.create(codigo="acme-879", razon_social="acme-879 SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="A79", nombre="acme-879")
        cls.almacen = Almacen.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, codigo="ALM", nombre="Almacen 879"
        )
        cls.usuario = Usuario.objects.create(
            username="u@acme-879.test", email="u@acme-879.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal,
        )
        _conceder(cls.usuario, "A-COMPRAS-OC", "R-COMPRAS-RECEP")  # R-: leer recepciones (#1510)
        moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso 879")
        cls.oc = OrdenCompra.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, moneda=moneda, usuario=cls.usuario,
            fecha_oc=timezone.localdate(), folio="OC-879-1",
            estatus=OrdenCompra.EstatusOrdenCompra.AUTORIZADA,
        )
        cls.op = OrdenProduccion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, folio_op="OP-879-1",
        )
        color = Color.objects.create(nombre="Negro 879", codigo="N79", codigo_hex="#000000")
        cls.producto_pt = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera 879")
        cls.producto_mp = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Hilo 879")
        cls.variantes = [
            ProductoVariante.objects.create(
                producto=cls.producto_pt, empresa=cls.empresa, color=color,
                talla=Talla.objects.create(nombre=nombre), sku=f"PLA-879-{nombre}", precio_base="1",
            )
            for nombre in ("CH", "M", "G", "XG", "2XG")
        ]
        cls.variante_sin_talla = ProductoVariante.objects.create(
            producto=cls.producto_pt, empresa=cls.empresa, color=color, sku="PLA-879-ST", precio_base="1",
        )
        cls.folios = 0

    @classmethod
    def _recepcion(cls, orden_compra=None, op=None, estatus=Recepcion.EstatusRecepcion.BORRADOR):
        cls.folios += 1
        return Recepcion.objects.create(
            tipo_origen="OC" if orden_compra else "OP", orden_compra=orden_compra, op=op,
            empresa=cls.empresa, sucursal=cls.sucursal, almacen=cls.almacen, usuario=cls.usuario,
            folio=f"RC-879-{cls.folios}", fecha_recepcion=timezone.now(), estatus=estatus,
        )

    def _renglon(self, recepcion, variante=None):
        return RecepcionDetalle.objects.create(
            recepcion=recepcion, producto=self.producto_pt if variante else self.producto_mp,
            producto_variante=variante, cantidad_recibida=Decimal("1"),
        )

    def _get(self, url):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        with CaptureQueriesContext(connection) as ctx:
            resp = client.get(url)
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        return resp.json(), len(ctx)

    def _retrieve(self, recepcion):
        return self._get(f"{RECEPCIONES_URL}{recepcion.pk}/")

    def test_origen_oc_trae_folio_de_la_oc_y_op_folio_nulo(self):
        recepcion = self._recepcion(orden_compra=self.oc)
        data, _ = self._retrieve(recepcion)
        self.assertEqual(data["tipo_origen"], "OC")
        self.assertEqual(data["orden_compra_folio"], "OC-879-1")
        self.assertIsNone(data["op_folio"])

    def test_origen_op_trae_folio_op_y_orden_compra_folio_nulo(self):
        recepcion = self._recepcion(op=self.op)
        data, _ = self._retrieve(recepcion)
        self.assertEqual(data["tipo_origen"], "OP")
        self.assertEqual(data["op_folio"], "OP-879-1")
        self.assertIsNone(data["orden_compra_folio"])

    def test_oc_sin_folio_devuelve_null(self):
        # ``OrdenCompra.folio`` es nulable (se asigna al aceptar).
        oc = OrdenCompra.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, moneda=self.oc.moneda, usuario=self.usuario,
            fecha_oc=timezone.localdate(),
        )
        data, _ = self._retrieve(self._recepcion(orden_compra=oc))
        self.assertIsNone(data["orden_compra_folio"])
        self.assertIsNone(data["op_folio"])

    def test_talla_por_renglon(self):
        recepcion = self._recepcion(op=self.op)
        con_talla = self._renglon(recepcion, self.variantes[1])
        sin_variante = self._renglon(recepcion)
        sin_talla = self._renglon(recepcion, self.variante_sin_talla)
        data, _ = self._retrieve(recepcion)
        tallas = {d["id"]: d["producto_variante_talla"] for d in data["detalles"]}
        self.assertEqual(tallas, {con_talla.pk: "M", sin_variante.pk: None, sin_talla.pk: None})

    def test_consultas_del_retrieve_no_crecen_con_los_renglones(self):
        una = self._recepcion(op=self.op)
        self._renglon(una, self.variantes[0])
        varias = self._recepcion(op=self.op)
        for variante in self.variantes:
            self._renglon(varias, variante)
        self._renglon(varias)

        _, consultas_una = self._retrieve(una)
        data, consultas_varias = self._retrieve(varias)
        self.assertEqual(len(data["detalles"]), 6)
        self.assertEqual(consultas_una, consultas_varias)

    def test_retrieve_de_la_oc_trae_talla_anidada_sin_consultas_extra(self):
        url = f"/api/v1/compras/ordenes/{self.oc.pk}/"
        primera = self._recepcion(orden_compra=self.oc)
        self._renglon(primera, self.variantes[0])
        _, consultas_una = self._get(url)

        self._renglon(primera)
        segunda = self._recepcion(orden_compra=self.oc)
        for variante in self.variantes[1:]:
            self._renglon(segunda, variante)
        data, consultas_varias = self._get(url)

        self.assertEqual(consultas_una, consultas_varias)
        tallas = sorted(
            (d["producto_variante_talla"] or "") for r in data["recepciones"] for d in r["detalles"]
        )
        self.assertEqual(tallas, ["", "2XG", "CH", "G", "M", "XG"])

    def test_listado_trae_op_folio_sin_consultas_extra(self):
        de_op = self._recepcion(op=self.op)
        de_oc = self._recepcion(orden_compra=self.oc)
        filas, consultas_dos = self._get(RECEPCIONES_URL)
        por_id = {f["id"]: f for f in filas}
        self.assertEqual((por_id[de_op.pk]["op_folio"], por_id[de_op.pk]["orden_compra_folio"]), ("OP-879-1", None))
        self.assertEqual((por_id[de_oc.pk]["op_folio"], por_id[de_oc.pk]["orden_compra_folio"]), (None, "OC-879-1"))
        for _ in range(3):
            self._recepcion(op=self.op)
        filas, consultas_cinco = self._get(RECEPCIONES_URL)
        self.assertEqual(len(filas), 5)
        self.assertEqual(consultas_dos, consultas_cinco)

    def test_renglon_igual_en_el_retrieve_de_la_recepcion_y_en_el_de_la_oc(self):
        # Ambos retrieves sirven el mismo serializer de renglón: mismas llaves y valores.
        ubicacion = Ubicacion.objects.create(almacen=self.almacen, pasillo="9")
        recepcion = self._recepcion(orden_compra=self.oc)
        self._renglon(recepcion, self.variantes[2])
        self._renglon(recepcion)
        RecepcionDetalle.objects.create(
            recepcion=recepcion, producto=self.producto_pt, producto_variante=self.variante_sin_talla,
            ubicacion=ubicacion, cantidad_recibida=Decimal("2.5"),
        )
        de_recepcion, _ = self._retrieve(recepcion)
        de_oc, _ = self._get(f"/api/v1/compras/ordenes/{self.oc.pk}/")
        (anidada,) = [r for r in de_oc["recepciones"] if r["id"] == recepcion.pk]
        self.assertEqual(len(de_recepcion["detalles"]), 3)
        self.assertEqual(de_recepcion["detalles"], anidada["detalles"])

    def test_cancelar_oc_trae_talla_anidada_sin_consultas_extra(self):
        # ``cancelar`` solo rechaza recepciones activas no canceladas: una OC cuyas
        # recepciones están CANCELADA se cancela y su respuesta (forma del
        # retrieve) las anida con sus renglones.
        cancelada = Recepcion.EstatusRecepcion.CANCELADA

        def oc_con_renglones(variantes):
            oc = OrdenCompra.objects.create(
                empresa=self.empresa, sucursal=self.sucursal, moneda=self.oc.moneda, usuario=self.usuario,
                fecha_oc=timezone.localdate(), estatus=OrdenCompra.EstatusOrdenCompra.AUTORIZADA,
            )
            recepcion = self._recepcion(orden_compra=oc, estatus=cancelada)
            for variante in variantes:
                self._renglon(recepcion, variante)
            return oc

        def cancelar(oc):
            client = APIClient()
            client.force_authenticate(user=self.usuario)
            with CaptureQueriesContext(connection) as ctx:
                resp = client.post(
                    f"/api/v1/compras/ordenes/{oc.pk}/cancelar/", {"motivo_cancelacion": "EC-879"}, format="json",
                )
            self.assertEqual(resp.status_code, 200, resp.content[:300])
            return resp.json(), len(ctx)

        _, consultas_una = cancelar(oc_con_renglones(self.variantes[:1]))
        data, consultas_varias = cancelar(oc_con_renglones([*self.variantes, None]))

        self.assertEqual(consultas_una, consultas_varias)
        tallas = sorted((d["producto_variante_talla"] or "") for r in data["recepciones"] for d in r["detalles"])
        self.assertEqual(tallas, ["", "2XG", "CH", "G", "M", "XG"])


class RecepcionSalidaMaquilaTests(TestCase):
    """Recepción de SM en WMS y factura de maquila (#1217, #1232-#1242).

    Reglas que se documentan aquí (``compras/services/maquila.py``):

    - SM de OP: se recibe a lo más lo pendiente de la SM por ``op_detalle``; puede
      ser parcial y la SM queda Enviada hasta completar sus piezas (#1232).
    - Las piezas de una SM Enviada quedan apartadas: la OP directa no las recibe
      (#1234) y el onboarding las informa en ``cantidad_en_maquila``.
    - Cada recepción de SM crea su factura de maquila en Borrador con líneas
      (#1242); la de OB/OR, por la SM completa y sin renglones de recepción.
    - SM de OB/OR: ``detalle`` no vacío o transportista ajeno → 400 (#1240).
    - ``busqueda.salidas_maquila`` sin ``total`` si no hay R-PRODUCCION-COSTOS
      (#1235) y sin SM de OP no recibible (#1236).
    - ``?tipo_origen=SM`` incluye las recepciones de SM de OP (#1238); listado y
      detalle exponen la SM y su origen (#1237).
    """

    setUpTestData = RecepcionOnboardingRenglonesTests.__dict__["setUpTestData"]

    def setUp(self):
        from produccion.models import SalidaMaquila, SalidaMaquilaDetalle

        self.maquilero = Proveedor.objects.filter(empresa=self.empresa).first()
        Proveedor.objects.filter(pk=self.maquilero.pk).update(es_maquilero=True, activo=True)
        self.sm = SalidaMaquila.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, op=self.op, centro_confeccion=self.maquilero,
            folio="SM-T1", fecha_envio=timezone.localdate(), total_piezas=4, total=20,
        )
        self.smd = SalidaMaquilaDetalle.objects.create(
            salida=self.sm, op_detalle=self.op_detalle, descripcion="Costura", cantidad=4,
            precio_unitario=5, importe=20,
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.usuario)
        Usuario.objects.filter(pk=self.usuario.pk).update(is_admin_empresa=True)
        self.usuario.refresh_from_db()

    def _post(self, recepcion, detalle):
        cuerpo = {"recepcion": {"almacen": self.almacen.pk, "serie_codigo": "RC", **recepcion}, "detalle": detalle}
        return self.client.post(RECEPCION_ONBOARDING_URL, cuerpo, format="json")

    def _recibir_sm(self, cantidad, op_detalle=None):
        return self._post({"salida_maquila": self.sm.pk},
                          [{"orden_produccion_detalle": (op_detalle or self.op_detalle).pk, "cantidad_recibida": cantidad}])

    def test_parcial_deja_la_sm_enviada_y_factura_lo_recibido(self):
        r = self._recibir_sm(1)
        self.assertEqual(r.status_code, 200, r.data)
        self.sm.refresh_from_db()
        self.assertEqual(self.sm.estatus, "ENVIADA")
        factura = FacturaProveedor.objects.get(salida_maquila=self.sm)
        self.assertIsNone(factura.oc_id)
        self.assertEqual(factura.estatus, FacturaProveedor.FacturaProveedorStatus.BORRADOR)
        self.assertEqual(factura.total, Decimal("5.00"))
        linea = factura.factura_proveedor_detalles.get()
        self.assertEqual((linea.cantidad, linea.salida_maquila_detalle_id), (Decimal("1.00"), self.smd.pk))

    def test_completar_la_sm_la_marca_recibida_con_una_factura_por_recepcion(self):
        self.assertEqual(self._recibir_sm(1).status_code, 200)
        self.assertEqual(self._recibir_sm(3).status_code, 200)
        self.sm.refresh_from_db()
        self.assertEqual(self.sm.estatus, "RECIBIDA")
        self.assertIsNotNone(self.sm.fecha_recepcion)
        totales = list(FacturaProveedor.objects.filter(salida_maquila=self.sm).order_by("id").values_list("total", flat=True))
        self.assertEqual(totales, [Decimal("5.00"), Decimal("15.00")])

    def test_no_recibe_mas_que_las_piezas_de_la_sm(self):
        r = self._recibir_sm(5)  # la OP tiene 10, la SM solo 4
        self.assertEqual(r.status_code, 400)
        self.assertFalse(Recepcion.objects.filter(salida_maquila=self.sm).exists())

    def test_almacen_que_exige_ubicacion_sin_ella_es_400_del_almacen(self):
        # #1629: la SM de OP va por el mismo camino que la OP; ni recepción ni factura.
        Almacen.objects.filter(pk=self.almacen.pk).update(requiere_ubicacion=True)
        r = self._recibir_sm(1)
        self.assertEqual(r.status_code, 400, r.content)
        self.assertEqual(r.json(), {"almacen": ["El almacén exige ubicación en cada renglón."]})
        self.assertFalse(Recepcion.objects.filter(salida_maquila=self.sm).exists())
        self.assertFalse(FacturaProveedor.objects.filter(salida_maquila=self.sm).exists())

    def test_renglon_que_no_va_en_la_sm(self):
        r = self._recibir_sm(1, op_detalle=self.op_detalle_2)
        self.assertEqual(r.status_code, 400)
        self.assertIn("No va en la SM", str(r.data["detalle"]))

    def test_la_op_directa_no_recibe_piezas_en_maquila(self):
        # 10 de la OP, 4 en maquila: la OP directa recibe a lo más 6.
        r = self._post({"orden_produccion": self.op.pk},
                       [{"orden_produccion_detalle": self.op_detalle.pk, "cantidad_recibida": 7}])
        self.assertEqual(r.status_code, 400)
        r = self._post({"orden_produccion": self.op.pk},
                       [{"orden_produccion_detalle": self.op_detalle.pk, "cantidad_recibida": 6}])
        self.assertEqual(r.status_code, 200, r.data)
        r = self._post({"orden_produccion": self.op.pk},
                       [{"orden_produccion_detalle": self.op_detalle.pk, "cantidad_recibida": 1}])
        self.assertEqual(r.status_code, 400)
        self.assertIn("SM-T1", str(r.data["detalle"]))
        # La SM sigue recibible por sus 4 piezas.
        self.assertEqual(self._recibir_sm(4).status_code, 200)

    def test_onboarding_get_informa_piezas_en_maquila_y_pendientes(self):
        self._recibir_sm(1)
        r = self.client.get(RECEPCION_ONBOARDING_URL)
        sm = next(s for s in r.data["busqueda"]["salidas_maquila"] if s["id"] == self.sm.pk)
        self.assertEqual(sm["piezas_pendientes"], "3.00")  # texto, como ``cantidad_pendiente``
        op = next(o for o in r.data["busqueda"]["ordenes_produccion"] if o["id"] == self.op.pk)
        renglon = next(d for d in op["detalle"] if d["id"] == self.op_detalle.pk)
        self.assertEqual(Decimal(renglon["cantidad_en_maquila"]), Decimal("3"))
        self.assertEqual(Decimal(renglon["cantidad_pendiente"]), Decimal("6"))
        # Tope al recibir con la SM: lo pendiente de esa SM en el renglón.
        self.assertEqual(renglon["salidas_maquila"], [{"id": self.sm.pk, "folio": "SM-T1", "cantidad_pendiente": "3.00"}])

    def test_muestra_de_fabricacion_especial_se_recibe_con_su_sm(self):
        """Renglón de OP con ``variante_produccion`` (sin catálogo): el onboarding
        trae su nombre/SKU y la recepción guarda la variante de producción, no un
        producto."""
        from catalogo.models import VarianteProductoProduccion
        from produccion.models import OrdenProduccionDetalle

        muestra = VarianteProductoProduccion.objects.create(empresa=self.empresa, nombre="Bata muestra", sku="MP-T1-M")
        OrdenProduccionDetalle.objects.filter(pk=self.op_detalle.pk).update(producto_variante=None, variante_produccion=muestra)
        r = self.client.get(RECEPCION_ONBOARDING_URL, {"q": "MP-T1"})
        op = next(o for o in r.data["busqueda"]["ordenes_produccion"] if o["id"] == self.op.pk)
        renglon = next(d for d in op["detalle"] if d["id"] == self.op_detalle.pk)
        self.assertEqual((renglon["producto_nombre"], renglon["sku"], renglon["variante_produccion_id"]),
                         ("Bata muestra", "MP-T1-M", muestra.pk))

        self.assertEqual(self._recibir_sm(2).status_code, 200)
        rd = RecepcionDetalle.objects.get(recepcion__salida_maquila=self.sm)
        self.assertEqual((rd.producto_id, rd.variante_produccion_id), (None, muestra.pk))
        self.assertEqual(FacturaProveedor.objects.get(salida_maquila=self.sm).total, Decimal("10.00"))

    def test_onboarding_get_sin_permiso_de_costos_no_trae_total(self):
        Usuario.objects.filter(pk=self.usuario.pk).update(is_admin_empresa=False)
        self.usuario.refresh_from_db()
        self.usuario.sucursales.add(self.sucursal)
        _conceder(self.usuario, "R-WMS-RECEPCIONES")  # leer el onboarding (#1295), sin costos
        r = self.client.get(RECEPCION_ONBOARDING_URL)
        filas = r.data["busqueda"]["salidas_maquila"]
        self.assertTrue(filas)
        self.assertTrue(all("total" not in f for f in filas))

    def test_onboarding_get_excluye_sm_de_op_no_recibible(self):
        from produccion.models import OrdenProduccion

        OrdenProduccion.objects.filter(pk=self.op.pk).update(estatus_op=OrdenProduccion.EstatusOrdenProduccion.COMPLETADO)
        r = self.client.get(RECEPCION_ONBOARDING_URL)
        self.assertNotIn(self.sm.pk, [s["id"] for s in r.data["busqueda"]["salidas_maquila"]])

    def test_tipo_origen_sm_incluye_las_de_op_y_expone_la_sm(self):
        self._recibir_sm(4)
        rc = Recepcion.objects.get(salida_maquila=self.sm)
        self.assertEqual(rc.tipo_origen, Recepcion.TipoOrigen.ORDEN_PRODUCCION)
        r = self.client.get(RECEPCIONES_URL, {"tipo_origen": "SM"})
        filas = r.data["results"] if isinstance(r.data, dict) else r.data
        fila = next(f for f in filas if f["id"] == rc.pk)
        self.assertEqual((fila["salida_maquila_folio"], fila["salida_maquila_origen"]), ("SM-T1", "OP"))
        r = self.client.get(f"{RECEPCIONES_URL}{rc.pk}/")
        self.assertEqual(r.data["salida_maquila"], self.sm.pk)
        self.assertEqual(r.data["salida_maquila_origen_folio"], self.op.folio_op)

    def test_misma_sm_cancelada_o_de_otra_empresa(self):
        from produccion.models import SalidaMaquila

        SalidaMaquila.objects.filter(pk=self.sm.pk).update(estatus="CANCELADA")
        self.assertEqual(self._recibir_sm(1).status_code, 400)
        otra = Empresa.objects.create(codigo="otra-sm", razon_social="Otra SA")
        Usuario.objects.filter(pk=self.usuario.pk).update(empresa=otra)
        self.usuario.refresh_from_db()
        r = self._recibir_sm(1)
        self.assertEqual(r.status_code, 400)

    def test_salida_maquila_con_orden_compra(self):
        r = self._post({"salida_maquila": self.sm.pk, "orden_compra": self.oc.pk},
                       [{"orden_produccion_detalle": self.op_detalle.pk, "cantidad_recibida": 1}])
        self.assertEqual(r.status_code, 400)

    def test_factura_de_maquila_se_ajusta_en_borrador_y_se_registra(self):
        self._recibir_sm(4)
        factura = FacturaProveedor.objects.get(salida_maquila=self.sm)
        linea = factura.factura_proveedor_detalles.get()
        url = f"/api/v1/finanzas/facturas-proveedor/{factura.pk}/"
        r = self.client.post(f"{url}ajustar-maquila/", {"lineas": [{"id": linea.pk, "impuesto": "3.20"}]}, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(Decimal(r.data["total"]), Decimal("23.20"))
        r = self.client.get(url)
        self.assertIsNone(r.data["oc_folio"])
        self.assertEqual(r.data["salida_maquila_folio"], "SM-T1")

    def test_factura_de_maquila_va_en_mxn_sin_tipo_de_cambio_y_su_cxp_igual(self):
        """#1854: nace en MXN, donde el tipo de cambio no se guarda (vale 1); su CxP copia los dos."""
        from finanzas.models import CuentaPorPagar

        self._recibir_sm(4)
        factura = FacturaProveedor.objects.get(salida_maquila=self.sm)
        self.assertEqual((factura.moneda.codigo_iso, factura.tipo_cambio), ("MXN", None))
        r = self.client.patch(
            f"/api/v1/finanzas/facturas-proveedor/{factura.pk}/", {"estatus": "Registrada"}, format="json",
        )
        self.assertEqual(r.status_code, 200, r.data)
        self.assertIsNone(r.data["tipo_cambio"])
        cxp = CuentaPorPagar.objects.get(factura_proveedor=factura)
        self.assertEqual((cxp.moneda_id, cxp.tipo_cambio), (factura.moneda_id, None))


class RecepcionSalidaMaquilaServicioTests(TestCase):
    """SM de OB: se cuentan las piezas por renglón de la SM, sin inventario; la
    factura es por lo que regresó. Parcial: la SM sigue Enviada salvo
    ``cerrar_salida_maquila``, y lo que no regresó queda en ``piezas_faltantes``."""

    @classmethod
    def setUpTestData(cls):
        from produccion.models import OrdenesBordado, SalidaMaquila, SalidaMaquilaDetalle
        from terceros.models import Cliente, Transportista
        from ventas.models import Pedido

        moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        regimen = SatRegimenFiscal.objects.create(codigo="601", descripcion="General de Ley")
        forma = SatFormaPago.objects.create(codigo="03", descripcion="Transferencia")
        metodo = SatMetodoPago.objects.create(codigo="PUE", descripcion="Pago en una sola exhibición")
        cls.empresa = Empresa.objects.create(codigo="smob", razon_social="SMOB SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="SOB", nombre="SMOB 1")
        SerieFolio.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, tipo_documento="RECEPCION", serie="RC")
        cls.almacen = Almacen.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, codigo="AOB", nombre="AOB")
        cls.usuario = Usuario.objects.create(username="u@smob.test", email="u@smob.test", empresa=cls.empresa,
                                             is_admin_empresa=True)
        maquilero = Proveedor.objects.create(
            empresa=cls.empresa, nombre="Maquilero", moneda=moneda, sat_regimen_fiscal=regimen,
            sat_forma_pago=forma, sat_metodo_pago=metodo, codigo="MAQ-OB", razon_social="Maquilero SA",
            telefono="8100000000", contacto_principal="Contacto", rfc="XAXX010101000", email="m@smob.test",
            es_maquilero=True,
        )
        cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente OB")
        pedido = Pedido.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, cliente=cliente, moneda=moneda,
            persona_pagos="Pagos", correo_facturas="p@smob.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        ob = OrdenesBordado.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, pedido=pedido, folio_bordado="OB-T1")
        cls.sm = SalidaMaquila.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, ob=ob, centro_confeccion=maquilero,
            folio="SM-OB1", fecha_envio=timezone.localdate(), total_piezas=2, total=30,
        )
        cls.smd = SalidaMaquilaDetalle.objects.create(salida=cls.sm, descripcion="Bata", cantidad=2, precio_unitario=15, importe=30)
        otra = Empresa.objects.create(codigo="smob-2", razon_social="Otra SA")
        cls.transportista_ajeno = Transportista.objects.create(empresa=otra)

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(user=self.usuario)

    def _post(self, detalle=(), **extra):
        cuerpo = {"recepcion": {"almacen": self.almacen.pk, "serie_codigo": "RC", "salida_maquila": self.sm.pk, **extra},
                  "detalle": list(detalle)}
        return self.client.post(RECEPCION_ONBOARDING_URL, cuerpo, format="json")

    def test_recibe_completa_sin_inventario_y_factura_con_lineas(self):
        movimientos = MovimientoInventario.objects.count()
        r = self._post()
        self.assertEqual(r.status_code, 200, r.data)
        self.sm.refresh_from_db()
        self.assertEqual(self.sm.estatus, "RECIBIDA")
        rc = Recepcion.objects.get(salida_maquila=self.sm)
        self.assertEqual(rc.tipo_origen, Recepcion.TipoOrigen.SALIDA_MAQUILA)
        # Sin renglones en el POST se recibe todo lo pendiente.
        renglon = rc.recepciondetalle_set.get()
        self.assertEqual((renglon.salida_maquila_detalle_id, renglon.cantidad_recibida), (self.smd.pk, Decimal("2")))
        self.assertEqual(MovimientoInventario.objects.count(), movimientos)
        factura = FacturaProveedor.objects.get(salida_maquila=self.sm)
        self.assertEqual((factura.total, factura.recepcion_id, factura.oc_id), (Decimal("30.00"), rc.pk, None))
        linea = factura.factura_proveedor_detalles.get()
        self.assertIsNone(linea.producto_id)
        self.assertEqual(linea.descripcion, "Bata")

    def test_almacen_que_exige_ubicacion_no_aplica_a_la_sm_de_ob(self):
        # #1629: la SM de OB/OR no mueve inventario ni lleva ubicación.
        Almacen.objects.filter(pk=self.almacen.pk).update(requiere_ubicacion=True)
        r = self._post()
        self.assertEqual(r.status_code, 200, r.data)
        self.assertTrue(Recepcion.objects.filter(salida_maquila=self.sm).exists())

    def test_encuadre_rfid_con_sm_de_ob_es_400(self):
        """#1599: un encuadre es de una OC u OP; con una SM de OB/OR se ignoraba en
        silencio (aun con un id inexistente). Ahora 400 y no se recibe nada."""
        for encuadre_id in (999999, 1):
            with self.subTest(encuadre_id=encuadre_id):
                r = self._post(encuadre_rfid=encuadre_id)
                self.assertEqual(r.status_code, 400, r.data)
                self.assertEqual(r.json(), {"encuadre_rfid": [
                    "Un encuadre RFID es de una OC u OP; no aplica a una SM de bordado o reflejante."]})
        self.assertFalse(Recepcion.objects.filter(salida_maquila=self.sm).exists())
        self.sm.refresh_from_db()
        self.assertEqual(self.sm.estatus, "ENVIADA")

    def test_renglon_de_op_o_excedido_es_400(self):
        for renglon in ({"orden_produccion_detalle": 1, "cantidad_recibida": 1},
                        {"salida_maquila_detalle": self.smd.pk, "cantidad_recibida": 3}):
            self.assertEqual(self._post(detalle=[renglon]).status_code, 400)
        self.assertFalse(Recepcion.objects.filter(salida_maquila=self.sm).exists())

    def test_sm_sin_piezas_pendientes_responde_bajo_salida_maquila(self):
        """#1640: es error del documento de origen, no del paso de renglones."""
        rc = Recepcion.objects.create(
            tipo_origen=Recepcion.TipoOrigen.SALIDA_MAQUILA, salida_maquila=self.sm, empresa=self.empresa,
            sucursal=self.sucursal, almacen=self.almacen, usuario=self.usuario, fecha_recepcion=timezone.now(),
            estatus=Recepcion.EstatusRecepcion.CERRADA, activo=True,
        )
        RecepcionDetalle.objects.create(recepcion=rc, salida_maquila_detalle=self.smd, cantidad_recibida=Decimal("2"))
        r = self._post()
        self.assertEqual(r.status_code, 400, r.data)
        self.assertEqual(r.json(), {"salida_maquila": ["La SM SM-OB1 no tiene piezas pendientes."]})
        self.assertEqual(Recepcion.objects.filter(salida_maquila=self.sm).count(), 1)

    def test_onboarding_get_trae_los_renglones_de_la_sm(self):
        r = self.client.get(RECEPCION_ONBOARDING_URL)
        fila = next(s for s in r.data["busqueda"]["salidas_maquila"] if s["id"] == self.sm.pk)
        self.assertEqual([(d["id"], d["cantidad_pendiente"]) for d in fila["detalle"]], [(self.smd.pk, "2.00")])

    def test_parcial_sigue_enviada_y_cerrar_deja_el_faltante(self):
        uno = [{"salida_maquila_detalle": self.smd.pk, "cantidad_recibida": 1}]
        self.assertEqual(self._post(detalle=uno).status_code, 200)
        self.sm.refresh_from_db()
        self.assertEqual(self.sm.estatus, "ENVIADA")
        self.assertEqual(FacturaProveedor.objects.get(salida_maquila=self.sm).total, Decimal("15.00"))

        # Con 3 enviadas, la segunda recepción cierra la SM con 1 faltante.
        self.sm.detalles.update(cantidad=3)
        type(self.sm).objects.filter(pk=self.sm.pk).update(total_piezas=3)
        self.assertEqual(self._post(detalle=uno, cerrar_salida_maquila=True).status_code, 200)
        self.sm.refresh_from_db()
        self.assertEqual(self.sm.estatus, "RECIBIDA")
        r = self.client.get(f"/api/v1/produccion/salidas-maquila/{self.sm.pk}/")
        if r.status_code == 200:  # lectura con R-PRODUCCION-OP
            self.assertEqual((r.data["piezas_recibidas"], r.data["piezas_faltantes"]), ("2", "1"))

    def test_mas_de_2_decimales_es_400(self):
        """#1308: la SM va a centavos; 4 decimales dejarían un residuo que la API
        muestra como 0.00 y ya no se podría recibir."""
        r = self._post(detalle=[{"salida_maquila_detalle": self.smd.pk, "cantidad_recibida": "1.995"}])
        self.assertEqual(r.status_code, 400)
        self.assertIn("2 decimales", str(r.data))
        self.assertFalse(Recepcion.objects.filter(salida_maquila=self.sm).exists())

    def test_tope_y_cierre_con_el_pendiente_exacto(self):
        """#1308: un residuo menor a un centavo (de antes de la validación) se ve
        como 0.00 pero cuenta: la SM no se completa y sin renglones se recibe."""
        from compras.services.maquila import pendiente_por_renglon_sm

        rc = Recepcion.objects.create(
            tipo_origen=Recepcion.TipoOrigen.SALIDA_MAQUILA, salida_maquila=self.sm, empresa=self.empresa,
            sucursal=self.sucursal, almacen=self.almacen, usuario=self.usuario, fecha_recepcion=timezone.now(),
            estatus=Recepcion.EstatusRecepcion.CERRADA, activo=True,
        )
        RecepcionDetalle.objects.create(recepcion=rc, salida_maquila_detalle=self.smd, cantidad_recibida=Decimal("1.995"))
        self.assertEqual(pendiente_por_renglon_sm(self.sm.pk), {self.smd.pk: Decimal("0.005")})
        r = self.client.get(RECEPCION_ONBOARDING_URL)
        fila = next(s for s in r.data["busqueda"]["salidas_maquila"] if s["id"] == self.sm.pk)
        self.assertEqual(fila["detalle"][0]["cantidad_pendiente"], "0.00")  # solo para mostrar
        # 0.01 excede el residuo real; sin renglones se recibe exacto y se completa.
        self.assertEqual(self._post(detalle=[{"salida_maquila_detalle": self.smd.pk, "cantidad_recibida": "0.01"}]).status_code, 400)
        self.assertEqual(self._post().status_code, 200, "sin renglones recibe el residuo")
        self.sm.refresh_from_db()
        self.assertEqual(self.sm.estatus, "RECIBIDA")
        self.assertEqual(pendiente_por_renglon_sm(self.sm.pk), {self.smd.pk: Decimal("0")})

    def _cancelar_rc(self, recepcion, motivo="Captura duplicada"):
        return self.client.post(f"{RECEPCIONES_URL}{recepcion.pk}/cancelar/", {"motivo": motivo}, format="json")

    def test_cancelar_recepcion_cancela_la_factura_y_reabre_la_sm(self):
        """#1307: antes de calidad (la de OB/OR no pasa por calidad), la factura de
        maquila en Borrador se cancela y lo recibido vuelve a estar pendiente."""
        self.assertEqual(self._post().status_code, 200)
        rc = Recepcion.objects.get(salida_maquila=self.sm)
        r = self._cancelar_rc(rc)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["estatus"], Recepcion.EstatusRecepcion.CANCELADA)
        self.sm.refresh_from_db()
        self.assertEqual((self.sm.estatus, self.sm.fecha_recepcion), ("ENVIADA", None))
        self.assertEqual(FacturaProveedor.objects.get(recepcion=rc).estatus, "Cancelada")
        evento = AuditoriaEvento.objects.get(modulo="compras", accion="CANCELAR", tabla="recepciones")
        self.assertEqual(evento.despues_json["motivo"], "Captura duplicada")
        # Se puede volver a recibir todo, con su factura nueva.
        self.assertEqual(self._post().status_code, 200)
        self.assertEqual(FacturaProveedor.objects.filter(salida_maquila=self.sm, estatus="Borrador").count(), 1)
        # Ya cancelada: 400.
        self.assertEqual(self._cancelar_rc(rc).status_code, 400)

    def test_cancelar_recepcion_con_factura_registrada_o_sin_permiso(self):
        self.assertEqual(self._post().status_code, 200)
        rc = Recepcion.objects.get(salida_maquila=self.sm)
        no_admin = Usuario.objects.create(username="n@smob.test", email="n@smob.test", empresa=self.empresa)
        self.client.force_authenticate(user=no_admin)
        self.assertEqual(self._cancelar_rc(rc).status_code, 403)
        self.client.force_authenticate(user=self.usuario)
        self.assertEqual(self._cancelar_rc(rc, motivo="  ").status_code, 400)
        FacturaProveedor.objects.filter(recepcion=rc).update(estatus="Registrada")
        r = self._cancelar_rc(rc)
        self.assertEqual(r.status_code, 400)
        self.assertIn("facturas_proveedores", r.data)
        rc.refresh_from_db()
        self.sm.refresh_from_db()
        self.assertEqual((rc.estatus, self.sm.estatus), (Recepcion.EstatusRecepcion.CERRADA, "RECIBIDA"))

    def test_transportista_de_otra_empresa_es_400(self):
        r = self._post(transportista=self.transportista_ajeno.pk)
        self.assertEqual(r.status_code, 400)
        self.assertIn("transportista", r.data)

    def test_dos_veces_es_400(self):
        self.assertEqual(self._post().status_code, 200)
        self.assertEqual(self._post().status_code, 400)

    def test_pdf_fusionado_sin_oc(self):
        import io

        from django.core.files.uploadedfile import SimpleUploadedFile
        from reportlab.pdfgen import canvas

        self._post()
        factura = FacturaProveedor.objects.get(salida_maquila=self.sm)
        buffer = io.BytesIO()
        hoja = canvas.Canvas(buffer)
        hoja.drawString(50, 50, "factura")
        hoja.save()
        url = f"/api/v1/finanzas/facturas-proveedor/{factura.pk}/"
        self.client.post(f"{url}adjuntar-pdf/", {"archivo": SimpleUploadedFile("f.pdf", buffer.getvalue(), "application/pdf")},
                         format="multipart")
        r = self.client.get(f"{url}pdf-fusionado/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("SM-RC-Factura", r["Content-Disposition"])

    def test_cerrar_sigue_en_400(self):
        r = self.client.post(f"/api/v1/produccion/salidas-maquila/{self.sm.pk}/cerrar/")
        self.assertIn(r.status_code, (400, 403))


class TallasEnOrdenCanonicoRecepcionesTests(TestCase):
    """#1828: en ``GET /recepciones/onboarding/`` los renglones de cada OP y de cada SM de
    OB/OR van por línea (pedido, producto y color, en el orden de captura) y, dentro, con
    las tallas de chica a grande (orden canónico de EC-1080), no por ``id``; un renglón sin
    talla, al final de su línea. Cada OP y cada SM conservan sus renglones y cifras."""

    CAPTURA = ["G", "CES", "CH", "2XCH", "M"]
    CANONICO = ["2XCH", "CH", "M", "G", "CES"]

    @classmethod
    def setUpTestData(cls):
        from catalogo.models import Talla
        from nucleo.models import UnidadMedida
        from produccion.models import (
            ListaMaterialBom, OrdenBordadoDetalle, OrdenesBordado, OrdenProduccion, OrdenProduccionDetalle,
            SalidaMaquila, SalidaMaquilaDetalle,
        )
        from terceros.models import Cliente
        from ventas.models import Pedido, PedidoDetalle

        moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.empresa = Empresa.objects.create(codigo="tallas-rc", razon_social="Tallas RC SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="TRC", nombre="Matriz")
        cls.usuario = Usuario.objects.create(
            username="u@tallas-rc.test", email="u@tallas-rc.test", empresa=cls.empresa, is_admin_empresa=True,
        )
        maquilero = Proveedor.objects.create(
            empresa=cls.empresa, nombre="Maquilero", moneda=moneda, es_maquilero=True,
            sat_regimen_fiscal=SatRegimenFiscal.objects.create(codigo="601", descripcion="General de Ley"),
            sat_forma_pago=SatFormaPago.objects.create(codigo="03", descripcion="Transferencia"),
            sat_metodo_pago=SatMetodoPago.objects.create(codigo="PUE", descripcion="Pago en una sola exhibición"),
        )
        pedido = Pedido.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, moneda=moneda,
            cliente=Cliente.objects.create(empresa=cls.empresa, nombre="Cliente RC"),
            persona_pagos="Pagos", correo_facturas="p@tallas-rc.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        tallas = {n: Talla.objects.create(nombre=n) for n in cls.CAPTURA}
        tipo = _tipo_producto()
        lineas = {
            nombre: PedidoDetalle.objects.create(
                pedido=pedido, producto=Producto.objects.create(tipo=tipo, empresa=cls.empresa, nombre=nombre),
                color=Color.objects.create(nombre=f"Color {codigo}", codigo=codigo, codigo_hex="#000000"),
            )
            for nombre, codigo in (("Camisola", "AZR"), ("Pantalón", "ROR"))
        }

        # SM de OB: renglones intercalados entre líneas y en desorden de talla; uno sin talla.
        ob = OrdenesBordado.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, pedido=pedido, folio_bordado="OB-RC",
        )
        cls.sm = SalidaMaquila.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, ob=ob, centro_confeccion=maquilero,
            folio="SM-RC", fecha_envio=timezone.localdate(), total_piezas=66,
        )
        captura = [("Pantalón", n) for n in cls.CAPTURA] + [("Camisola", n) for n in cls.CAPTURA]
        captura = captura[::2] + [("Camisola", None)] + captura[1::2]
        cls.sm_renglones = {}
        for i, (nombre, n) in enumerate(captura, start=1):
            linea = lineas[nombre]
            ob_detalle = OrdenBordadoDetalle.objects.create(
                ob=ob, pedido_detalle=linea, producto=linea.producto, color=linea.color,
                talla=tallas[n] if n else None, cantidad=i,
            )
            smd = SalidaMaquilaDetalle.objects.create(
                salida=cls.sm, ob_detalle=ob_detalle, descripcion="Bordado", cantidad=i, precio_unitario=1, importe=i,
            )
            cls.sm_renglones[smd.pk] = (nombre, n, f"{i}.00")

        # Dos OP con las mismas líneas: en la 1 se capturó primero el pantalón, en la 2 la camisola.
        unidad = UnidadMedida.objects.create(clave="PZA-RC", nombre="Pieza")
        variantes = {
            (nombre, n): ProductoVariante.objects.create(
                producto=linea.producto, empresa=cls.empresa, color=linea.color, talla=tallas[n],
                sku=f"{nombre[:3]}-RC-{n}", precio_base="1",
            )
            for nombre, linea in lineas.items() for n in cls.CAPTURA
        }
        cls.op_renglones = {}

        def op(folio, renglones):
            orden = OrdenProduccion.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, folio_op=folio)
            for nombre, n in renglones:
                cantidad = len(cls.op_renglones) + 1
                d = OrdenProduccionDetalle.objects.create(
                    op=orden, bom=ListaMaterialBom.objects.create(empresa=cls.empresa), cantidad=cantidad,
                    unidad=unidad, producto_variante=variantes[(nombre, n)],
                )
                cls.op_renglones[d.pk] = (nombre, n, Decimal(cantidad))
            return orden

        cls.op = op("OP-RC-1", [(nombre, n) for n in cls.CAPTURA for nombre in ("Pantalón", "Camisola")])
        cls.op2 = op("OP-RC-2", [("Camisola", "M"), ("Camisola", "CH"), ("Pantalón", "G"), ("Pantalón", "2XCH")])

    def _busqueda(self):
        """``busqueda`` del onboarding; con la caché del orden fría hace las mismas
        consultas que con ella caliente: la talla ya viene cargada y ordenar no lee el
        catálogo."""
        from django.core.cache import cache

        client = APIClient()
        client.force_authenticate(self.usuario)

        def consultas():
            with CaptureQueriesContext(connection) as ctx:
                r = client.get(RECEPCION_ONBOARDING_URL)
            self.assertEqual(r.status_code, 200, r.data)
            return len(ctx), r.data["busqueda"]

        consultas()
        caliente, _ = consultas()
        cache.delete("catalogo:orden_tallas")
        fria, busqueda = consultas()
        self.assertEqual(fria, caliente)
        return busqueda

    def test_renglones_de_cada_op_por_linea_y_talla(self):
        ops = {o["id"]: o["detalle"] for o in self._busqueda()["ordenes_produccion"]}
        self.assertEqual(
            [self.op_renglones[d["id"]][:2] for d in ops[self.op.pk]],
            [("Pantalón", n) for n in self.CANONICO] + [("Camisola", n) for n in self.CANONICO],
        )
        # Cada OP conserva el orden de sus líneas aunque compartan producto y color.
        self.assertEqual(
            [self.op_renglones[d["id"]][:2] for d in ops[self.op2.pk]],
            [("Camisola", "CH"), ("Camisola", "M"), ("Pantalón", "2XCH"), ("Pantalón", "G")],
        )
        # Mismos renglones con sus cifras: solo cambia el orden.
        for detalle in (ops[self.op.pk], ops[self.op2.pk]):
            for d in detalle:
                cantidad = self.op_renglones[d["id"]][2]
                self.assertEqual((Decimal(d["cantidad_ordenada"]), Decimal(d["cantidad_pendiente"])), (cantidad, cantidad))
        self.assertEqual(len(ops[self.op.pk]) + len(ops[self.op2.pk]), len(self.op_renglones))

    def test_renglones_de_la_sm_de_ob_por_linea_y_talla(self):
        (sm,) = [s for s in self._busqueda()["salidas_maquila"] if s["id"] == self.sm.pk]
        self.assertEqual(
            [self.sm_renglones[d["id"]][:2] for d in sm["detalle"]],
            [("Pantalón", n) for n in self.CANONICO] + [("Camisola", n) for n in self.CANONICO + [None]],
        )
        self.assertEqual(
            {d["id"]: d["cantidad_pendiente"] for d in sm["detalle"]},
            {pk: cantidad for pk, (_, _, cantidad) in self.sm_renglones.items()},
        )


class RecepcionConEncuadreRFIDTests(TestCase):
    """#1441: recibir con un encuadre RFID aceptado lo liga a la recepción. #1598: el
    encuadre debe ser del mismo almacén (400 sin escrituras si no). #1600: el detalle
    de la recepción dice con qué encuadre se recibió, sin consultas por renglón."""

    setUpTestData = RecepcionOnboardingRenglonesTests.__dict__["setUpTestData"]
    _huella = RecepcionOnboardingRenglonesTests._huella

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(user=self.usuario)

    def _encuadre(self, almacen=None):
        return RecepcionRFIDEncuadre.objects.create(
            tipo_origen="OC", orden_compra=self.oc, empresa=self.empresa, sucursal=self.sucursal,
            almacen=almacen or self.almacen, usuario=self.usuario, fecha_recepcion=timezone.now(),
            estatus=RecepcionRFIDEncuadre.Estatus.ACEPTADO,
        )

    def _recibir(self, encuadre=None, cantidad="1"):
        encabezado = {"orden_compra": self.oc.pk, "almacen": self.almacen.pk, "serie_codigo": "RC"}
        if encuadre is not None:
            encabezado["encuadre_rfid"] = encuadre.pk
        return self.client.post(RECEPCION_ONBOARDING_URL, {
            "recepcion": encabezado,
            "detalle": [{"orden_compra_detalle": self.oc_detalle.pk, "cantidad_recibida": cantidad}],
        }, format="json")

    def _detalle(self, recepcion_id):
        resp = self.client.get(f"{RECEPCIONES_URL}{recepcion_id}/")
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        return resp.json()

    def test_liga_el_encuadre_y_el_detalle_lo_expone(self):
        encuadre = self._encuadre()
        resp = self._recibir(encuadre)
        self.assertIn(resp.status_code, (200, 201), resp.content[:300])
        recepcion = Recepcion.objects.get(orden_compra=self.oc)
        encuadre.refresh_from_db()
        self.assertEqual(encuadre.recepcion_id, recepcion.pk)
        self.assertEqual(self._detalle(recepcion.pk)["encuadre_rfid"], encuadre.pk)

    def test_sin_encuadre_el_detalle_trae_null(self):
        resp = self._recibir()
        self.assertIn(resp.status_code, (200, 201), resp.content[:300])
        self.assertIsNone(self._detalle(Recepcion.objects.get(orden_compra=self.oc).pk)["encuadre_rfid"])

    def test_encuadre_de_otro_almacen_es_400_sin_escrituras(self):
        otro = Almacen.objects.create(empresa=self.empresa, sucursal=self.sucursal, codigo="B94", nombre="B94")
        encuadre = self._encuadre(almacen=otro)
        antes = self._huella()
        resp = self._recibir(encuadre)
        self.assertEqual(resp.status_code, 400, resp.content[:300])
        self.assertEqual(resp.json(), {"encuadre_rfid": ["El encuadre es de otro almacén."]})
        self.assertEqual(self._huella(), antes)  # ni recepción, ni folio, ni estatus de la OC
        encuadre.refresh_from_db()
        self.assertIsNone(encuadre.recepcion_id)

    def test_el_detalle_no_suma_consultas_por_el_encuadre(self):
        def consultas(recepcion_id):
            with CaptureQueriesContext(connection) as ctx:
                self._detalle(recepcion_id)
            return len(ctx)

        self._recibir(cantidad="1")
        sin = Recepcion.objects.get(orden_compra=self.oc)
        encuadre = self._encuadre()
        self._recibir(encuadre, cantidad="2")
        con = Recepcion.objects.exclude(pk=sin.pk).get(orden_compra=self.oc)
        self.assertEqual(consultas(sin.pk), consultas(con.pk))


class RecepcionPuedeCancelarTests(TestCase):
    """``puede_cancelar`` del retrieve y ``POST recepciones/{id}/cancelar/`` (EC-926).

    Ambos usan ``compras.services.cancelacion_recepcion``: cada caso consulta el
    retrieve y luego intenta cancelar, y exige que coincidan. También cubre los
    campos persistentes de la cancelación (motivo, fecha y usuario).
    """

    @classmethod
    def setUpTestData(cls):
        from produccion.models import OrdenProduccion, SalidaMaquila

        regimen = SatRegimenFiscal.objects.create(codigo="601", descripcion="General de Ley")
        forma = SatFormaPago.objects.create(codigo="03", descripcion="Transferencia")
        metodo = SatMetodoPago.objects.create(codigo="PUE", descripcion="Pago en una sola exhibición")
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")

        def tenant(codigo):
            empresa = Empresa.objects.create(codigo=codigo, razon_social=f"{codigo} SA")
            sucursal = Sucursal.objects.create(empresa=empresa, codigo=codigo[:3].upper(), nombre=codigo)
            proveedor = Proveedor.objects.create(
                empresa=empresa, nombre=f"Proveedor {codigo}", moneda=cls.moneda, sat_regimen_fiscal=regimen,
                sat_forma_pago=forma, sat_metodo_pago=metodo, codigo=f"PROV-{codigo}", razon_social="Prov SA",
                telefono="8100000000", contacto_principal="Contacto", rfc="XAXX010101000", email=f"p@{codigo}.test",
                es_maquilero=True,
            )
            almacen = Almacen.objects.create(empresa=empresa, sucursal=sucursal, codigo="ALM", nombre="Almacen")
            admin = Usuario.objects.create(
                username=f"adm@{codigo}.test", email=f"adm@{codigo}.test", empresa=empresa,
                is_admin_empresa=True, first_name="Ana", last_name="Admin",
            )
            return {"empresa": empresa, "sucursal": sucursal, "proveedor": proveedor, "almacen": almacen, "admin": admin}

        cls.a = tenant("acme-pc")
        cls.b = tenant("globex-pc")
        empresa, sucursal = cls.a["empresa"], cls.a["sucursal"]
        cls.no_admin = Usuario.objects.create(username="u@acme-pc.test", email="u@acme-pc.test", empresa=empresa)
        _conceder(cls.no_admin, "R-WMS-RECEPCIONES")  # lee la recepción (#1510), no la cancela
        cls.superusuario = Usuario.objects.create(
            username="su@acme-pc.test", email="su@acme-pc.test", empresa=empresa, is_superuser=True,
        )
        cls.oc = OrdenCompra.objects.create(
            empresa=empresa, sucursal=sucursal, proveedor=cls.a["proveedor"], moneda=cls.moneda,
            usuario=cls.a["admin"], fecha_oc=timezone.localdate(), estatus=Estatus.PARCIALMENTE_RECIBIDA,
        )
        cls.op = OrdenProduccion.objects.create(empresa=empresa, sucursal=sucursal, folio_op="OP-PC-1")
        cls.op_completada = OrdenProduccion.objects.create(
            empresa=empresa, sucursal=sucursal, folio_op="OP-PC-2",
            estatus_op=OrdenProduccion.EstatusOrdenProduccion.COMPLETADO,
        )
        cls.sm = SalidaMaquila.objects.create(
            empresa=empresa, sucursal=sucursal, op=cls.op, centro_confeccion=cls.a["proveedor"],
            folio="SM-PC-1", fecha_envio=timezone.localdate(), total_piezas=1, total=10,
        )
        departamento = Departamento.objects.create(empresa=empresa, sucursal=sucursal, codigo="CAL", nombre="Calidad")
        cls.inspector = Empleado.objects.create(
            empresa=empresa, sucursal=sucursal, departamento=departamento,
            puesto=Puesto.objects.create(empresa=empresa, nombre="Inspector"),
            numero_empleado="EMP-PC", nombre="Ana", apellido_paterno="Lopez", fecha_ingreso=timezone.localdate(),
        )

    # --- helpers ---------------------------------------------------------------

    def _rc(self, estatus=Recepcion.EstatusRecepcion.EN_CALIDAD, tipo_origen="OC", **extra):
        E = Recepcion.TipoOrigen
        origen = {
            E.ORDEN_COMPRA: {"orden_compra": self.oc, "proveedor": self.a["proveedor"]},
            E.ORDEN_PRODUCCION: {"op": self.op},
            E.SALIDA_MAQUILA: {"salida_maquila": self.sm, "proveedor": self.a["proveedor"]},
        }[tipo_origen]
        return Recepcion.objects.create(
            tipo_origen=tipo_origen, empresa=self.a["empresa"], sucursal=self.a["sucursal"],
            almacen=self.a["almacen"], usuario=self.a["admin"], folio=f"RC-PC-{Recepcion.objects.count() + 1}",
            fecha_recepcion=timezone.now(), estatus=estatus, **{**origen, **extra},
        )

    def _factura(self, rc, estatus, **extra):
        return FacturaProveedor.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], proveedor=self.a["proveedor"],
            recepcion=rc, moneda=self.moneda, estatus=estatus, **extra,
        )

    def _client(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def _retrieve(self, rc, user=None):
        return self._client(user or self.a["admin"]).get(f"{RECEPCIONES_URL}{rc.pk}/")

    def _cancelar(self, rc, user=None, motivo="Captura duplicada"):
        return self._client(user or self.a["admin"]).post(
            f"{RECEPCIONES_URL}{rc.pk}/cancelar/", {"motivo": motivo}, format="json",
        )

    def _assert_coinciden(self, rc, esperado, user=None, status_code=200, clave=None):
        """``puede_cancelar`` del retrieve == resultado de ``cancelar/``."""
        r = self._retrieve(rc, user)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIs(r.data["puede_cancelar"], esperado)
        resp = self._cancelar(rc, user)
        self.assertEqual(resp.status_code, 200 if esperado else status_code, resp.content)
        if clave:
            self.assertEqual(list(resp.json()), [clave])
            self.assertIsInstance(resp.json()[clave], str)  # forma plana, sin lista
        return resp

    # --- la regla: retrieve y cancelar coinciden ---------------------------------

    def test_en_calidad_de_cada_origen_se_puede_cancelar(self):
        for tipo in ("OC", "OP", "SM"):
            with self.subTest(tipo=tipo):
                self._assert_coinciden(self._rc(tipo_origen=tipo), True)

    def test_superusuario_de_la_empresa_activa(self):
        self._assert_coinciden(self._rc(), True, user=self.superusuario)

    def test_no_admin_no_puede(self):
        self._assert_coinciden(self._rc(), False, user=self.no_admin, status_code=403, clave="detail")

    def test_cerrada_solo_si_es_de_sm(self):
        self._assert_coinciden(self._rc(Recepcion.EstatusRecepcion.CERRADA, tipo_origen="SM"), True)
        for tipo in ("OC", "OP"):
            with self.subTest(tipo=tipo):
                self._assert_coinciden(
                    self._rc(Recepcion.EstatusRecepcion.CERRADA, tipo_origen=tipo), False, status_code=400,
                    clave="estatus",
                )

    def test_otros_estatus_no(self):
        E = Recepcion.EstatusRecepcion
        for estatus in (E.BORRADOR, E.RECIBIDA, E.PARCIAL, E.CANCELADA):
            with self.subTest(estatus=estatus):
                self._assert_coinciden(self._rc(estatus), False, status_code=400, clave="estatus")

    def test_con_inspeccion_o_movimiento_no(self):
        rc = self._rc()
        CalidadInspeccion.objects.create(
            recepcion=rc, inspector=self.inspector, fecha=timezone.localdate(), estado="pendiente",
        )
        self._assert_coinciden(rc, False, status_code=400, clave="estatus")
        rc = self._rc()
        MovimientoInventario.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], usuario=self.a["admin"], recepcion=rc,
        )
        self._assert_coinciden(rc, False, status_code=400, clave="estatus")

    def test_op_completada_no(self):
        rc = self._rc(tipo_origen="OP", op=self.op_completada)
        resp = self._assert_coinciden(rc, False, status_code=400, clave="op")
        self.assertIn("OP-PC-2", resp.json()["op"])

    def test_factura_viva_no_y_la_de_maquila_en_borrador_si(self):
        F = FacturaProveedor.FacturaProveedorStatus
        rc = self._rc()
        self._factura(rc, F.BORRADOR)  # factura de OC: no es de maquila
        self._assert_coinciden(rc, False, status_code=400, clave="facturas_proveedores")
        rc = self._rc(tipo_origen="SM")
        self._factura(rc, F.REGISTRADA, salida_maquila=self.sm, activo=False)  # dada de baja también cuenta
        self._assert_coinciden(rc, False, status_code=400, clave="facturas_proveedores")
        rc = self._rc(tipo_origen="SM")
        self._factura(rc, F.CANCELADA)
        maquila = self._factura(rc, F.BORRADOR, salida_maquila=self.sm)
        self._assert_coinciden(rc, True)
        maquila.refresh_from_db()
        self.assertEqual(maquila.estatus, F.CANCELADA)

    def test_otra_empresa_es_404(self):
        rc = self._rc()
        self.assertEqual(self._retrieve(rc, self.b["admin"]).status_code, 404)
        self.assertEqual(self._cancelar(rc, self.b["admin"]).status_code, 404)
        self.assertEqual(Recepcion.objects.get(pk=rc.pk).estatus, Recepcion.EstatusRecepcion.EN_CALIDAD)

    def test_puede_cancelar_no_va_en_el_listado(self):
        self._rc()
        r = self._client(self.a["admin"]).get(RECEPCIONES_URL)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("puede_cancelar", r.json()[0])
        self.assertIn("motivo_cancelacion", r.json()[0])

    def test_respuesta_de_cancelar_trae_puede_cancelar(self):
        """#1541: la respuesta de ``cancelar/`` conserva la forma de ``RecepcionSerializer``
        y suma ``puede_cancelar``, el mismo que da el retrieve después (``false``)."""
        for user in (self.a["admin"], self.superusuario):
            with self.subTest(user=user.email):
                rc = self._rc()
                data = self._cancelar(rc, user).json()
                self.assertIs(data["puede_cancelar"], False)
                self.assertIs(self._retrieve(rc, user).data["puede_cancelar"], False)
                for campo in ("orden_compra", "op", "activo", "estatus", "cancelado_por_nombre"):
                    self.assertIn(campo, data)

    def test_tipo_origen_no_afecta_cancelar(self):
        """#1536: ``?tipo_origen=`` es del listado; ``cancelar/`` no lo lee (antes, ``404``)."""
        rc = self._rc()
        resp = self._client(self.a["admin"]).post(
            f"{RECEPCIONES_URL}{rc.pk}/cancelar/?tipo_origen=OP", {"motivo": "Duplicada"}, format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(Recepcion.objects.get(pk=rc.pk).estatus, Recepcion.EstatusRecepcion.CANCELADA)

    # --- motivo y campos persistentes ------------------------------------------

    def test_motivo_mas_largo_que_el_campo_es_400(self):
        rc = self._rc()
        resp = self._cancelar(rc, motivo="x" * 501)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(list(resp.json()), ["motivo"])
        self.assertIsInstance(resp.json()["motivo"], str)
        self.assertEqual(Recepcion.objects.get(pk=rc.pk).estatus, Recepcion.EstatusRecepcion.EN_CALIDAD)
        self.assertEqual(self._cancelar(rc, motivo="  " + "y" * 500 + "  ").status_code, 200)
        self.assertEqual(Recepcion.objects.get(pk=rc.pk).motivo_cancelacion, "y" * 500)

    def test_cancelar_guarda_y_expone_motivo_fecha_y_usuario(self):
        rc = self._rc()
        motivo = "Se capturó dos veces la misma remisión del proveedor; la buena es la siguiente. " * 2
        antes = timezone.now()
        resp = self._cancelar(rc, motivo=f"  {motivo}  ")
        self.assertEqual(resp.status_code, 200, resp.content)
        rc.refresh_from_db()
        self.assertEqual(rc.motivo_cancelacion, motivo.strip())  # completo (más de 100)
        self.assertGreaterEqual(rc.fecha_cancelacion, antes)
        self.assertEqual(rc.cancelado_por_id, self.a["admin"].pk)
        self.assertEqual(rc.history.first().history_change_reason, motivo.strip()[:100])
        for data in (resp.json(), self._retrieve(rc).json()):
            self.assertEqual(data["motivo_cancelacion"], motivo.strip())
            self.assertEqual(data["cancelado_por"], self.a["admin"].pk)
            self.assertEqual(data["cancelado_por_nombre"], "Ana Admin")
            self.assertIsNotNone(data["fecha_cancelacion"])
        self.assertIs(self._retrieve(rc).data["puede_cancelar"], False)
        sin_cancelar = self._retrieve(self._rc()).json()
        self.assertEqual(
            [sin_cancelar[k] for k in ("motivo_cancelacion", "fecha_cancelacion", "cancelado_por", "cancelado_por_nombre")],
            [None, None, None, None],
        )

    def test_campos_de_cancelacion_son_de_solo_lectura(self):
        from compras.api.serializers import RecepcionRetrieveSerializer, RecepcionSerializer

        for serializer in (RecepcionSerializer, RecepcionRetrieveSerializer):
            campos = serializer().fields
            for nombre in ("motivo_cancelacion", "fecha_cancelacion", "cancelado_por", "cancelado_por_nombre"):
                with self.subTest(serializer=serializer.__name__, campo=nombre):
                    self.assertTrue(campos[nombre].read_only)

    # --- consultas -------------------------------------------------------------

    def test_listado_no_suma_consultas_por_fila_cancelada(self):
        client = self._client(self.a["admin"])
        self._cancelar(self._rc())
        with CaptureQueriesContext(connection) as una:
            self.assertEqual(client.get(RECEPCIONES_URL).status_code, 200)
        for _ in range(3):
            self._cancelar(self._rc())
        with CaptureQueriesContext(connection) as varias:
            self.assertEqual(len(client.get(RECEPCIONES_URL).json()), 4)
        self.assertEqual(len(varias), len(una))

    def test_retrieve_consultas_acotadas(self):
        """``puede_cancelar`` no suma consultas: sus bloqueos van anotados con
        ``Exists`` en la consulta del retrieve (EC-926). Recepción + renglones."""
        rc = self._rc()
        with self.assertNumQueries(2):
            r = self._retrieve(rc)
        self.assertIs(r.data["puede_cancelar"], True)
        # +1 para el no-admin: resuelve sus códigos de lectura una vez por petición (#1510).
        with self.assertNumQueries(3):
            self.assertIs(self._retrieve(rc, self.no_admin).data["puede_cancelar"], False)
        cerrada = self._rc(Recepcion.EstatusRecepcion.CERRADA)
        with self.assertNumQueries(2):
            self.assertIs(self._retrieve(cerrada).data["puede_cancelar"], False)

    def test_borrar_al_usuario_que_cancelo_deja_cancelado_por_en_nulo(self):
        otro_admin = Usuario.objects.create(
            username="adm2@acme-pc.test", email="adm2@acme-pc.test", empresa=self.a["empresa"], is_admin_empresa=True,
        )
        rc = self._rc()
        self.assertEqual(self._cancelar(rc, otro_admin).status_code, 200)
        otro_admin.delete()  # antes PROTECT: ProtectedError
        rc.refresh_from_db()
        self.assertEqual((rc.estatus, rc.cancelado_por_id), (Recepcion.EstatusRecepcion.CANCELADA, None))
        self.assertEqual(rc.motivo_cancelacion, "Captura duplicada")
        self.assertIsNone(self._retrieve(rc).data["cancelado_por_nombre"])


class RecepcionCancelacionBackfillTests(TestCase):
    """``compras/migrations/0033``: motivo, fecha y usuario desde el evento ``CANCELAR``."""

    def test_recupera_del_evento_y_corta_el_motivo_largo(self):
        import importlib

        from django.apps import apps

        recuperar = importlib.import_module("compras.migrations.0033_recepcion_cancelacion_datos").recuperar
        empresa = Empresa.objects.create(codigo="bf-926", razon_social="BF SA")
        sucursal = Sucursal.objects.create(empresa=empresa, codigo="BF", nombre="BF")
        almacen = Almacen.objects.create(empresa=empresa, sucursal=sucursal, codigo="ALM", nombre="Almacen")
        usuario = Usuario.objects.create(username="u@bf-926.test", email="u@bf-926.test", empresa=empresa)

        def cancelada(folio):
            return Recepcion.objects.create(
                tipo_origen="OC", empresa=empresa, sucursal=sucursal, almacen=almacen, usuario=usuario, folio=folio,
                fecha_recepcion=timezone.now(), estatus=Recepcion.EstatusRecepcion.CANCELADA,
            )

        con_evento, sin_evento = cancelada("RC-BF-1"), cancelada("RC-BF-2")
        motivo = "m" * 520
        evento = AuditoriaEvento.objects.create(
            empresa=empresa, usuario=usuario, modulo="compras", accion="CANCELAR", tabla="recepciones",
            id_registro=str(con_evento.pk), antes_json={"estatus": 4}, despues_json={"estatus": 6, "motivo": motivo},
        )
        # Otro módulo o tabla con el mismo id no cuenta.
        AuditoriaEvento.objects.create(
            empresa=empresa, usuario=usuario, modulo="compras", accion="CANCELAR", tabla="ordenes_compra",
            id_registro=str(sin_evento.pk), despues_json={"motivo": "De una OC"},
        )

        with mock.patch("builtins.print"):
            self.assertEqual(recuperar(apps, None), (1, 1))
        con_evento.refresh_from_db()
        sin_evento.refresh_from_db()
        self.assertEqual(con_evento.motivo_cancelacion, "m" * 500)
        self.assertEqual(con_evento.fecha_cancelacion, evento.created_at)
        self.assertEqual(con_evento.cancelado_por_id, usuario.pk)
        self.assertEqual(
            (sin_evento.motivo_cancelacion, sin_evento.fecha_cancelacion, sin_evento.cancelado_por_id), (None, None, None),
        )
        with mock.patch("builtins.print"):
            self.assertEqual(recuperar(apps, None), (0, 0))  # no pisa lo ya escrito


class DevolucionProveedorCanceladoPorNombreTests(TestCase):
    """EC-966: ``cancelado_por_nombre`` de la devolución a proveedor con la regla de
    Recepciones (nombre completo o correo; ``null`` sin cancelar), sin consultas por fila.
    Empresa, proveedor, almacén y OC de ``OrdenCompraCancelacionTests``."""

    URL = "/api/v1/compras/devoluciones-proveedor/"

    @classmethod
    def setUpTestData(cls):
        OrdenCompraCancelacionTests.setUpTestData.__func__(cls)
        _conceder(cls.a["usuario"], "R-WMS-RECEPCIONES")
        empresa, sucursal = cls.a["empresa"], cls.a["sucursal"]
        cls.con_nombre = Usuario.objects.create(
            username="ana@acme-cx.test", email="ana@acme-cx.test", first_name="Ana", last_name="López",
            empresa=empresa,
        )
        cls.sin_nombre = Usuario.objects.create(username="sn@acme-cx.test", email="sn@acme-cx.test", empresa=empresa)
        oc = OrdenCompraCancelacionTests._oc(cls, Estatus.AUTORIZADA)
        cls.recepcion = OrdenCompraCancelacionTests._recepcion(cls, oc)
        departamento = Departamento.objects.create(empresa=empresa, sucursal=sucursal, codigo="CAL", nombre="Calidad")
        inspector = Empleado.objects.create(
            empresa=empresa, sucursal=sucursal, departamento=departamento,
            puesto=Puesto.objects.create(empresa=empresa, nombre="Inspector"),
            numero_empleado="EMP-966", nombre="Ana", apellido_paterno="Lopez", fecha_ingreso=timezone.localdate(),
        )
        cls.inspeccion = CalidadInspeccion.objects.create(
            recepcion=cls.recepcion, inspector=inspector, fecha=timezone.localdate(), estado="rechazada",
        )

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(self.a["usuario"])

    def _devolucion(self, cancelado_por=None):
        from compras.models import DevolucionProveedor

        extra = {}
        if cancelado_por is not None:
            extra = {
                "estatus": DevolucionProveedor.Estatus.CANCELADA, "motivo_cancelacion": "x",
                "fecha_cancelacion": timezone.now(), "cancelado_por": cancelado_por,
            }
        return DevolucionProveedor.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], calidad_inspeccion=self.inspeccion,
            recepcion=self.recepcion, proveedor=self.a["proveedor"], almacen=self.a["almacen"],
            motivo="Rechazo", usuario=self.a["usuario"], **extra,
        )

    def _listado(self):
        resp = self.client.get(self.URL)
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        data = resp.json()
        return {f["id"]: f for f in (data["results"] if isinstance(data, dict) and "results" in data else data)}

    def _nombre(self, dev):
        resp = self.client.get(f"{self.URL}{dev.pk}/")
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        detalle = resp.json()["cancelado_por_nombre"]
        self.assertEqual(self._listado()[dev.pk]["cancelado_por_nombre"], detalle)
        return detalle

    def test_nombre_correo_o_null(self):
        self.assertEqual(self._nombre(self._devolucion(self.con_nombre)), "Ana López")
        self.assertEqual(self._nombre(self._devolucion(self.sin_nombre)), "sn@acme-cx.test")
        self.assertIsNone(self._nombre(self._devolucion()))

    def test_listado_no_crece_con_canceladas(self):
        def consultas():
            with CaptureQueriesContext(connection) as ctx:
                filas = self._listado()
            return len(ctx.captured_queries), len(filas)

        self._devolucion(self.con_nombre)
        una, _ = consultas()
        for n in range(3):
            usuario = Usuario.objects.create(
                username=f"c{n}@acme-cx.test", email=f"c{n}@acme-cx.test", first_name=f"C{n}",
                empresa=self.a["empresa"],
            )
            self._devolucion(usuario)
        self.assertEqual(consultas(), (una, 4))


class DevolucionProveedorContratoTests(TestCase):
    """EC-973: ``pendientes/`` con el artículo y sin inspecciones anuladas, la bandera
    ``tiene_devolucion_pendiente`` y el filtro ``?devolucion_pendiente=`` de calidad
    (misma regla, acotados a la empresa) y el listado de devoluciones paginado y con
    búsqueda. Empresas, proveedor, almacén y OC de ``OrdenCompraCancelacionTests``."""

    URL = "/api/v1/compras/devoluciones-proveedor/"
    CALIDAD_URL = "/api/v1/compras/calidad-inspecciones/"

    @classmethod
    def setUpTestData(cls):
        from catalogo.models import Talla

        OrdenCompraCancelacionTests.setUpTestData.__func__(cls)
        for clave in ("R-WMS-RECEPCIONES", "C-WMS-RECEPCIONES"):
            _conceder(cls.a["usuario"], clave)
            _conceder(cls.b["usuario"], clave)
        cls.variante = ProductoVariante.objects.create(
            producto=cls.a["producto"], empresa=cls.a["empresa"], sku="INS-973-M",
            color=Color.objects.create(nombre="Azul 973", codigo="A73", codigo_hex="#0000ff"),
            talla=Talla.objects.create(nombre="M-973"), precio_base="1",
        )
        cls.inspectores = {}
        for clave in ("a", "b"):
            t = getattr(cls, clave)
            departamento = Departamento.objects.create(
                empresa=t["empresa"], sucursal=t["sucursal"], codigo="CAL", nombre="Calidad")
            cls.inspectores[clave] = Empleado.objects.create(
                empresa=t["empresa"], sucursal=t["sucursal"], departamento=departamento,
                puesto=Puesto.objects.create(empresa=t["empresa"], nombre="Inspector"),
                numero_empleado=f"EMP-973-{clave}", nombre="Ana", apellido_paterno="Lopez",
                fecha_ingreso=timezone.localdate(),
            )

    def _client(self, user=None):
        client = APIClient()
        client.force_authenticate(user or self.a["usuario"])
        return client

    def _inspeccion(self, resultado="rechazo", tenant="a", estado="rechazada", variante=True):
        """Inspección de una recepción de 10 piezas: 6 aprobadas y 4 con ``resultado``."""
        t = getattr(self, tenant)
        recepcion = Recepcion.objects.create(
            empresa=t["empresa"], sucursal=t["sucursal"], proveedor=t["proveedor"], almacen=t["almacen"],
            usuario=t["usuario"], folio=f"RC-973-{Recepcion.objects.count() + 1}", fecha_recepcion=timezone.now(),
            estatus=Recepcion.EstatusRecepcion.RECIBIDA,
        )
        renglon = RecepcionDetalle.objects.create(
            recepcion=recepcion, producto=t["producto"], cantidad_recibida=10,
            producto_variante=self.variante if variante and tenant == "a" else None,
        )
        inspeccion = CalidadInspeccion.objects.create(
            recepcion=recepcion, inspector=self.inspectores[tenant], fecha=timezone.localdate(), estado=estado,
        )
        CalidadInspeccionDetalle.objects.create(
            calidad_inspeccion=inspeccion, recepcion_detalle=renglon, cantidad_inspeccionada=10,
            cantidad_aprobada=6, cantidad_rechazada=4 if resultado == "rechazo" else 0, resultado=resultado,
        )
        return inspeccion

    def _devolucion(self, inspeccion, cantidad, folio=None, estatus=None, tenant="a"):
        from compras.models import DevolucionProveedor, DevolucionProveedorDetalle

        t = getattr(self, tenant)
        dev = DevolucionProveedor.objects.create(
            empresa=t["empresa"], sucursal=t["sucursal"], calidad_inspeccion=inspeccion,
            recepcion=inspeccion.recepcion, proveedor=t["proveedor"], almacen=t["almacen"], motivo="Rechazo",
            usuario=t["usuario"], folio=folio or f"DVP-973-{DevolucionProveedor.objects.count() + 1}",
            estatus=estatus or DevolucionProveedor.Estatus.APLICADA,
        )
        detalle = inspeccion.detalles.get()
        DevolucionProveedorDetalle.objects.create(
            devolucion=dev, calidad_detalle=detalle, recepcion_detalle=detalle.recepcion_detalle,
            producto=detalle.recepcion_detalle.producto, cantidad=cantidad, costo_unitario=0, importe=0,
        )
        return dev

    def _pendientes(self, inspeccion, user=None):
        resp = self._client(user).get(f"{self.URL}pendientes/", {"calidad_inspeccion": inspeccion.pk})
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        return resp.json()

    def _inspecciones(self, user=None, **params):
        resp = self._client(user).get(self.CALIDAD_URL, params)
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        return {i["id"]: i["tiene_devolucion_pendiente"] for i in resp.json()}

    # --- pendientes/ -------------------------------------------------------------

    def test_pendientes_trae_nombre_sku_talla_y_color(self):
        inspeccion = self._inspeccion()
        detalle = inspeccion.detalles.get()

        with CaptureQueriesContext(connection) as ctx:
            filas = self._pendientes(inspeccion)

        self.assertEqual(len(filas), 1)
        fila = filas[0]
        self.assertEqual(Decimal(fila.pop("cantidad_pendiente")), Decimal("4"))
        self.assertEqual(fila, {
            "calidad_detalle": detalle.pk, "recepcion_detalle": detalle.recepcion_detalle_id,
            "resultado": "rechazo", "producto": self.a["producto"].pk, "producto_nombre": "Insumo acme-cx",
            "producto_variante_sku": "INS-973-M", "producto_variante_talla": "M-973",
            "producto_variante_color": "Azul 973",
        })
        # Sin variante (materia prima): nombre del producto; SKU, talla y color null.
        sin_variante = self._pendientes(self._inspeccion("cuarentena", variante=False))[0]
        self.assertEqual(
            [sin_variante[k] for k in ("producto_nombre", "producto_variante_sku", "producto_variante_talla",
                                        "producto_variante_color")],
            ["Insumo acme-cx", None, None, None],
        )
        self.assertEqual(Decimal(sin_variante["cantidad_pendiente"]), Decimal("4"))
        # Sin consultas por renglón: más renglones, mismas consultas.
        otro = RecepcionDetalle.objects.create(
            recepcion=inspeccion.recepcion, producto=self.a["producto"], producto_variante=self.variante,
            cantidad_recibida=5,
        )
        CalidadInspeccionDetalle.objects.create(
            calidad_inspeccion=inspeccion, recepcion_detalle=otro, cantidad_inspeccionada=5,
            cantidad_rechazada=5, resultado="rechazo",
        )
        with CaptureQueriesContext(connection) as ctx2:
            self.assertEqual(len(self._pendientes(inspeccion)), 2)
        self.assertEqual(len(ctx2.captured_queries), len(ctx.captured_queries))

    def test_pendientes_descuenta_devuelto_y_excluye_anulada(self):
        from compras.models import DevolucionProveedor

        inspeccion = self._inspeccion()
        self._devolucion(inspeccion, "1.5")
        self._devolucion(inspeccion, "2", estatus=DevolucionProveedor.Estatus.CANCELADA)  # no cuenta
        self.assertEqual(Decimal(self._pendientes(inspeccion)[0]["cantidad_pendiente"]), Decimal("2.5"))

        CalidadInspeccion.objects.filter(pk=inspeccion.pk).update(estado=CalidadInspeccion.ESTADO_ANULADA)
        self.assertEqual(self._pendientes(inspeccion), [])

    def test_post_acepta_lo_que_ofrece_pendientes(self):
        inspeccion = self._inspeccion()
        fila = self._pendientes(inspeccion)[0]
        resp = self._client().post(self.URL, {
            "calidad_inspeccion": inspeccion.pk, "motivo": "Defecto",
            "detalles": [{"calidad_detalle": fila["calidad_detalle"], "cantidad": fila["cantidad_pendiente"]}],
        }, format="json")
        self.assertEqual(resp.status_code, 201, resp.content[:300])
        # Devuelto completo: sin renglones, bandera false y fuera del filtro.
        self.assertEqual(self._pendientes(inspeccion), [])
        self.assertIs(self._inspecciones()[inspeccion.pk], False)
        self.assertNotIn(inspeccion.pk, self._inspecciones(devolucion_pendiente="true"))
        self.assertIn(inspeccion.pk, self._inspecciones(devolucion_pendiente="false"))

    def test_entradas_no_numericas_son_400(self):
        """#1402: ids no enteros en filtros y ``pendientes/`` y cantidades no finitas → 400."""
        for campo in ("recepcion", "calidad_inspeccion", "orden_compra", "proveedor"):
            with self.subTest(campo=campo):
                resp = self._client().get(self.URL, {campo: "abc"})
                self.assertEqual(resp.status_code, 400, resp.content[:300])
                self.assertEqual(resp.json(), {campo: ["Debe ser un entero válido."]})
        resp = self._client().get(f"{self.URL}pendientes/", {"calidad_inspeccion": "abc"})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json(), {"calidad_inspeccion": ["Debe ser un entero válido."]})

        inspeccion = self._inspeccion()
        detalle = inspeccion.detalles.get()
        self.assertEqual(
            [d["id"] for d in self._client().get(self.URL, {"calidad_inspeccion": inspeccion.pk}).json()], [])
        for cantidad in ("NaN", "sNaN", "Infinity", "-Infinity", "abc"):
            with self.subTest(cantidad=cantidad):
                resp = self._client().post(self.URL, {
                    "calidad_inspeccion": inspeccion.pk, "motivo": "Defecto",
                    "detalles": [{"calidad_detalle": detalle.pk, "cantidad": cantidad}],
                }, format="json")
                self.assertEqual(resp.status_code, 400, resp.content[:300])
                self.assertEqual(resp.json(), {"detalles": "Cada renglón lleva calidad_detalle y cantidad."})

    def test_sin_proveedor_ni_oc_no_se_devuelve(self):
        """#1477: lo rechazado de una recepción sin proveedor ni OC (p. ej. de una OP)."""
        inspeccion = self._inspeccion()
        Recepcion.objects.filter(pk=inspeccion.recepcion_id).update(proveedor=None)
        self.assertEqual(self._pendientes(inspeccion), [])
        self.assertIs(self._inspecciones()[inspeccion.pk], False)
        resp = self._client().post(
            self.URL, {"calidad_inspeccion": inspeccion.pk, "motivo": "Defecto"}, format="json")
        self.assertEqual(resp.status_code, 400, resp.content[:300])
        self.assertIn("calidad_inspeccion", resp.json())

    def test_renglon_de_oc_sin_costo_es_400(self):
        """#1471: con OC, un renglón sin ``orden_compra_detalle`` no se devuelve en 0."""
        inspeccion = self._inspeccion()
        oc = OrdenCompraCancelacionTests._oc(self, Estatus.AUTORIZADA)
        Recepcion.objects.filter(pk=inspeccion.recepcion_id).update(orden_compra=oc)
        resp = self._client().post(
            self.URL, {"calidad_inspeccion": inspeccion.pk, "motivo": "Defecto"}, format="json")
        self.assertEqual(resp.status_code, 400, resp.content[:300])
        self.assertIn("no está ligado a la orden de compra", resp.json()["detalles"])

    # --- bandera y filtro de calidad -------------------------------------------

    def test_bandera_y_filtro_con_la_regla_de_pendientes(self):
        pendiente = self._inspeccion()
        cuarentena = self._inspeccion("cuarentena")
        parcial = self._inspeccion()
        self._devolucion(parcial, "1")
        devuelta = self._inspeccion()
        self._devolucion(devuelta, "4")
        liberada = self._inspeccion("liberado", estado="aprobada")
        anulada = self._inspeccion(estado=CalidadInspeccion.ESTADO_ANULADA)

        self.assertEqual(self._pendientes(devuelta), [])
        self.assertEqual(Decimal(self._pendientes(parcial)[0]["cantidad_pendiente"]), Decimal("3"))
        self.assertEqual(self._inspecciones(), {
            pendiente.pk: True, cuarentena.pk: True, parcial.pk: True,
            devuelta.pk: False, liberada.pk: False, anulada.pk: False,
        })
        self.assertEqual(
            set(self._inspecciones(devolucion_pendiente="true")), {pendiente.pk, cuarentena.pk, parcial.pk})
        self.assertEqual(
            set(self._inspecciones(devolucion_pendiente="false")), {devuelta.pk, liberada.pk, anulada.pk})
        # Detalle: misma bandera; el filtro no aplica fuera del listado.
        for inspeccion, esperado in ((pendiente, True), (devuelta, False)):
            resp = self._client().get(f"{self.CALIDAD_URL}{inspeccion.pk}/", {"devolucion_pendiente": "true"})
            self.assertEqual(resp.status_code, 200, resp.content[:300])
            self.assertIs(resp.json()["tiene_devolucion_pendiente"], esperado)
        resp = self._client().get(self.CALIDAD_URL, {"devolucion_pendiente": "quizas"})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json(), {"devolucion_pendiente": ["Debe ser true o false."]})

    def test_bandera_en_la_respuesta_de_onboarding(self):
        """La respuesta del POST ``onboarding/`` serializa la inspección sin anotar:
        la bandera sale del cálculo de respaldo, con la misma regla."""
        for resultado, rechazada, esperado in (("rechazo", 4, True), ("liberado", 0, False)):
            with self.subTest(resultado=resultado):
                recepcion = Recepcion.objects.create(
                    empresa=self.a["empresa"], sucursal=self.a["sucursal"], proveedor=self.a["proveedor"],
                    almacen=self.a["almacen"], usuario=self.a["usuario"],
                    folio=f"RC-973-OB-{resultado}", fecha_recepcion=timezone.now(),
                    estatus=Recepcion.EstatusRecepcion.EN_CALIDAD,
                )
                renglon = RecepcionDetalle.objects.create(
                    recepcion=recepcion, producto=self.a["producto"], cantidad_recibida=10)
                resp = self._client().post(f"{self.CALIDAD_URL}onboarding/", {
                    "recepcion": recepcion.pk, "inspector": self.inspectores["a"].pk,
                    "detalle": [{"recepcion_detalle": renglon.pk, "cantidad_aprobada": str(10 - rechazada),
                                 "cantidad_rechazada": str(rechazada), "resultado": resultado}],
                }, format="json")
                self.assertEqual(resp.status_code, 200, resp.content[:300])
                self.assertIs(resp.json()["calidad_inspeccion"]["tiene_devolucion_pendiente"], esperado)

    def test_filtro_acotado_a_la_empresa(self):
        propia = self._inspeccion()
        ajena = self._inspeccion(tenant="b")
        self.assertEqual(set(self._inspecciones(devolucion_pendiente="true")), {propia.pk})
        self.assertEqual(self._inspecciones(self.b["usuario"], devolucion_pendiente="true"), {ajena.pk: True})
        self.assertEqual(self._client().get(f"{self.CALIDAD_URL}{ajena.pk}/").status_code, 404)
        resp = self._client().get(f"{self.URL}pendientes/", {"calidad_inspeccion": ajena.pk})
        self.assertEqual(resp.status_code, 400)
        # Sin empresa: 403 sin ``R-WMS-RECEPCIONES`` (EC-990); el superusuario no ve nada.
        self.assertEqual(self._client(self.sin_empresa).get(self.CALIDAD_URL).status_code, 403)
        Usuario.objects.filter(pk=self.sin_empresa.pk).update(is_superuser=True)
        self.sin_empresa.refresh_from_db()
        self.assertEqual(self._inspecciones(self.sin_empresa, devolucion_pendiente="true"), {})

    def test_bandera_sin_n_mas_1(self):
        def consultas():
            with CaptureQueriesContext(connection) as ctx:
                filas = self._inspecciones()
            return len(ctx.captured_queries), len(filas)

        self._devolucion(self._inspeccion(), "1")
        una, _ = consultas()
        self._devolucion(self._inspeccion("cuarentena"), "1")
        self._inspeccion()
        self._inspeccion("liberado", estado="aprobada")
        self.assertEqual(consultas(), (una, 4))

    # --- listado de devoluciones -------------------------------------------------

    def test_listado_paginado_y_con_busqueda(self):
        inspeccion = self._inspeccion()
        todos = ["DVP-973-A", "DVP-973-B", "DVP-973-C"]
        for folio in todos:
            self._devolucion(inspeccion, "1", folio=folio)
        self._devolucion(self._inspeccion(tenant="b"), "1", folio="DVP-973-X", tenant="b")

        # Sin ``?limit=``: la lista completa, como antes.
        resp = self._client().get(self.URL)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.json()), 3)

        resp = self._client().get(self.URL, {"limit": 2})
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        pagina = resp.json()
        self.assertEqual(set(pagina), {"count", "next", "previous", "results"})
        self.assertEqual((pagina["count"], len(pagina["results"]), pagina["previous"]), (3, 2, None))
        self.assertIn("offset=2", pagina["next"])
        self.assertEqual(len(self._client().get(self.URL, {"limit": 2, "offset": 2}).json()["results"]), 1)
        self.assertEqual(self._client().get(self.URL, {"limit": 0}).status_code, 400)

        for termino, esperados in (("973-B", ["DVP-973-B"]), (inspeccion.recepcion.folio, todos),
                                   ("Proveedor acme", todos), ("DVP-973-X", [])):
            with self.subTest(search=termino):
                data = self._client().get(self.URL, {"search": termino, "limit": 50}).json()
                self.assertEqual(sorted(d["folio"] for d in data["results"]), esperados)
                self.assertEqual(data["count"], len(esperados))

        data = self._client().get(self.URL, {"ordering": "folio", "limit": 50}).json()
        self.assertEqual([d["folio"] for d in data["results"]], todos)
        # ``?search=`` no saca el detalle (``BusquedaSoloListadoFilter``).
        resp = self._client().get(f"{self.URL}{data['results'][0]['id']}/", {"search": "nada"})
        self.assertEqual(resp.status_code, 200)

    # --- #1409, #1419, #1420, #1421 ----------------------------------------------

    def test_errores_nombran_el_articulo_no_el_id(self):
        """#1421: el 400 de ``detalles`` nombra el renglón por su artículo, no por el
        id de ``CalidadInspeccionDetalle``; nada se escribe. #1409: ``cantidad_pendiente``
        con 4 decimales fijos."""
        from compras.models import DevolucionProveedor

        inspeccion = self._inspeccion()
        detalle = inspeccion.detalles.get()
        self.assertEqual(self._pendientes(inspeccion)[0]["cantidad_pendiente"], "4.0000")
        liberado = CalidadInspeccionDetalle.objects.create(
            calidad_inspeccion=inspeccion, cantidad_inspeccionada=5, cantidad_aprobada=5, resultado="liberado",
            recepcion_detalle=RecepcionDetalle.objects.create(
                recepcion=inspeccion.recepcion, producto=self.a["producto"], cantidad_recibida=5),
        )
        ajeno = self._inspeccion().detalles.get()
        for calidad_detalle, cantidad, mensaje in (
            (detalle.pk, "9", "Insumo acme-cx (SKU INS-973-M, talla M-973, color Azul 973): "
                              "se pueden devolver hasta 4."),
            (detalle.pk, "0", "Insumo acme-cx (SKU INS-973-M, talla M-973, color Azul 973): "
                              "se pueden devolver hasta 4."),
            (liberado.pk, "1", "Insumo acme-cx: no es rechazo ni cuarentena de esta inspección."),
            (ajeno.pk, "1", "Uno de los renglones no pertenece a esta inspección."),
        ):
            with self.subTest(calidad_detalle=calidad_detalle, cantidad=cantidad):
                resp = self._client().post(self.URL, {
                    "calidad_inspeccion": inspeccion.pk, "motivo": "Defecto",
                    "detalles": [{"calidad_detalle": calidad_detalle, "cantidad": cantidad}],
                }, format="json")
                self.assertEqual(resp.status_code, 400, resp.content[:300])
                self.assertEqual(resp.json(), {"detalles": mensaje})
        self.assertFalse(DevolucionProveedor.objects.exists())

    def test_alta_con_total_en_la_bitacora_y_articulo_en_el_detalle(self):
        """#1420: la bitácora registra el total real en el alta. #1409: el detalle trae
        nombre, SKU, talla y color como ``pendientes/``, sin consultas por renglón."""
        from auditoria.models import BitacoraDocumento

        _rol_departamento(self.a["usuario"], "COMPRAS")  # ve el total (#1847)
        inspeccion = self._inspeccion()
        oc = OrdenCompra.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], proveedor=self.a["proveedor"],
            moneda=self.moneda, usuario=self.a["usuario"], fecha_oc=timezone.now().date(), estatus=Estatus.AUTORIZADA,
        )
        linea = OrdenCompraDetalle.objects.create(
            orden_compra=oc, producto=self.a["producto"], sucursal=self.a["sucursal"], cantidad=10,
            precio=Decimal("12.50"), importe=Decimal("125.00"),
        )
        RecepcionDetalle.objects.filter(pk=inspeccion.detalles.get().recepcion_detalle_id).update(
            orden_compra_detalle=linea)

        resp = self._client().post(
            self.URL, {"calidad_inspeccion": inspeccion.pk, "motivo": "Defecto"}, format="json")
        self.assertEqual(resp.status_code, 201, resp.content[:300])
        data = resp.json()
        self.assertEqual(data["total"], "50.00")  # 4 × 12.50
        alta = BitacoraDocumento.objects.get(
            tipo_documento="devolucion_proveedor", documento_id=str(data["id"]), accion="crear")
        self.assertEqual(alta.total, Decimal("50.00"))
        renglon = data["detalles"][0]
        self.assertEqual(
            [renglon[k] for k in ("producto_nombre", "producto_variante_sku", "producto_variante_talla",
                                  "producto_variante_color", "cantidad", "importe")],
            ["Insumo acme-cx", "INS-973-M", "M-973", "Azul 973", "4.0000", "50.00"],
        )

        def consultas():
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self._client().get(self.URL).status_code, 200)
            return len(ctx.captured_queries)

        una = consultas()
        self._devolucion(self._inspeccion(), "1")
        self._devolucion(self._inspeccion(variante=False), "2")
        self.assertEqual(consultas(), una)

    def test_ordena_por_el_nombre_que_muestra(self):
        """#1419, #1865: ``proveedor_nombre`` es el nombre del proveedor, como en la OC, la
        recepción y la inspección, y se ordena con ``?ordering=proveedor__nombre``; la razón
        social viaja en ``proveedor_razon_social`` y se ordena con ``proveedor__razon_social``
        (aquí, al revés que el nombre)."""
        segundo = Proveedor.objects.get(pk=self.a["proveedor"].pk)
        segundo.pk, segundo._state.adding = None, True
        segundo.codigo, segundo.nombre, segundo.razon_social = "PROV-1419", "AAA comercial", "ZZZ SA"
        segundo.email = "p1419@acme-cx.test"
        segundo.save()
        Proveedor.objects.filter(pk=self.a["proveedor"].pk).update(nombre="ZZZ comercial", razon_social="AAA SA")
        self._devolucion(self._inspeccion(), "1", folio="DVP-1419-A")
        dev = self._devolucion(self._inspeccion(), "1", folio="DVP-1419-Z")
        type(dev).objects.filter(pk=dev.pk).update(proveedor=segundo)

        casos = (
            ("proveedor__nombre", "proveedor_nombre", ["AAA comercial", "ZZZ comercial"]),
            ("-proveedor__nombre", "proveedor_nombre", ["ZZZ comercial", "AAA comercial"]),
            ("proveedor__razon_social", "proveedor_razon_social", ["AAA SA", "ZZZ SA"]),
            ("-proveedor__razon_social", "proveedor_razon_social", ["ZZZ SA", "AAA SA"]),
        )
        for orden, llave, esperado in casos:
            with self.subTest(ordering=orden):
                resp = self._client().get(self.URL, {"ordering": orden})
                self.assertEqual(resp.status_code, 200, resp.content[:300])
                self.assertEqual([d[llave] for d in resp.json()], esperado)
        # Mismo proveedor, misma llave que su OC (``proveedor_nombre`` = ``nombre``).
        detalle = self._client().get(f"{self.URL}{dev.pk}/").json()
        self.assertEqual(
            (detalle["proveedor_nombre"], detalle["proveedor_razon_social"]), ("AAA comercial", "ZZZ SA"),
        )

    # --- EC-975: almacén y sucursal por nombre; otra empresa ------------------------

    def _consultas(self, url):
        with CaptureQueriesContext(connection) as ctx:
            resp = self._client().get(url)
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        return resp.json(), len(ctx.captured_queries)

    def test_detalle_y_listado_traen_almacen_y_sucursal_sin_consultas_extra(self):
        """EC-975 (para el PDF de EC-976): ``almacen_nombre`` y ``sucursal_nombre`` como
        en recepciones, del ``select_related``: las consultas del detalle y del listado
        no cambian ni crecen con las filas."""
        dev = self._devolucion(self._inspeccion(), "1")
        esperado = {"almacen": self.a["almacen"].pk, "almacen_nombre": self.a["almacen"].nombre,
                    "sucursal_nombre": self.a["sucursal"].nombre}

        data, detalle = self._consultas(f"{self.URL}{dev.pk}/")
        self.assertEqual({k: data[k] for k in esperado}, esperado)
        filas, una = self._consultas(self.URL)
        self.assertEqual({k: filas[0][k] for k in esperado}, esperado)
        # Permiso de lectura aparte (mismo usuario, la misma llamada que ``initial``): el
        # endpoint hace las mismas 2 de antes de EC-975 (documentos + renglones); sin
        # ``sucursal``/``almacen`` en el ``select_related`` serían 2 más por documento.
        with CaptureQueriesContext(connection) as permiso:
            self.assertTrue(self.a["usuario"].tiene_permiso("R-WMS-RECEPCIONES"))
        # #1847: y la regla de importes de compras (los roles del usuario), una vez por petición.
        from compras.services.orden_compra_view_service import puede_ver_contabilidad
        with CaptureQueriesContext(connection) as regla:
            self.assertFalse(puede_ver_contabilidad(self.a["usuario"]))
        propias = 2 + len(regla)
        self.assertEqual((detalle, una), (len(permiso) + propias, len(permiso) + propias))

        self._devolucion(self._inspeccion(), "1")
        self._devolucion(self._inspeccion(variante=False), "2")
        filas, tres = self._consultas(self.URL)
        self.assertEqual(len(filas), 3)
        self.assertEqual({(f["almacen_nombre"], f["sucursal_nombre"]) for f in filas},
                         {(esperado["almacen_nombre"], esperado["sucursal_nombre"])})
        self.assertEqual(tres, una)

    def test_detalle_de_otra_empresa_es_404(self):
        """La devolución de otra empresa no se ve ni se cancela (404) y no cambia."""
        from compras.models import DevolucionProveedor

        ajena = self._devolucion(self._inspeccion(tenant="b"), "1", tenant="b")
        self.assertEqual(self._client().get(f"{self.URL}{ajena.pk}/").status_code, 404)
        self.assertEqual(self._client().get(self.URL).json(), [])
        resp = self._client().post(f"{self.URL}{ajena.pk}/cancelar/", {"motivo": "No"}, format="json")
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(DevolucionProveedor.objects.get(pk=ajena.pk).estatus, DevolucionProveedor.Estatus.APLICADA)
        # Su empresa sí la ve.
        self.assertEqual(self._client(self.b["usuario"]).get(f"{self.URL}{ajena.pk}/").status_code, 200)


class DevolucionProveedorAltaYCancelacion1407Tests(TestCase):
    """#1407: alta y cancelación de devoluciones a proveedor (#1357) que
    ``DevolucionProveedorContratoTests`` no cubre: un renglón parcial y luego el
    resto, renglones repetidos contra el pendiente, inspección anulada, de otra
    empresa o inexistente, los movimientos de delta 0 (SALIDA al alta, ENTRADA al
    cancelar) y la cancelación con motivo y auditoría. Usa su fixture."""

    URL = DevolucionProveedorContratoTests.URL
    _client = DevolucionProveedorContratoTests._client
    _inspeccion = DevolucionProveedorContratoTests._inspeccion
    _pendientes = DevolucionProveedorContratoTests._pendientes

    @classmethod
    def setUpTestData(cls):
        DevolucionProveedorContratoTests.setUpTestData.__func__(cls)
        # Folios de la serie: sin ella son la hora con microsegundos y dos altas
        # seguidas podrían repetirlo (``folio`` es único).
        SerieFolio.objects.create(
            empresa=cls.a["empresa"], sucursal=cls.a["sucursal"], tipo_documento="DEVOLUCION_PROVEEDOR", serie="DVP",
        )

    def _alta(self, inspeccion_id, detalles=None):
        datos = {"calidad_inspeccion": inspeccion_id, "motivo": "Defecto"}
        if detalles is not None:
            datos["detalles"] = detalles
        return self._client().post(self.URL, datos, format="json")

    def _cancelar(self, dev_id, motivo="Error de captura"):
        datos = {} if motivo is None else {"motivo": motivo}
        return self._client().post(f"{self.URL}{dev_id}/cancelar/", datos, format="json")

    def test_oc_en_dolares_devuelve_al_tipo_de_cambio_de_la_entrada(self):
        """#1472: la devolución se valúa con el tipo de cambio con que entró lo recibido,
        porque una OC con recepciones ya no se edita (su ``tipo_cambio`` no cambia entre la
        recepción y la devolución). Si algún día se permite, esta prueba avisa."""
        from compras.api.views import CalidadInspeccionViewSet

        a = self.a
        _rol_departamento(a["usuario"], "COMPRAS")  # ve el costo de la devolución (#1847)
        usd = Moneda.objects.create(codigo_iso="USD", nombre="Dólar 1472")
        oc = OrdenCompra.objects.create(
            empresa=a["empresa"], sucursal=a["sucursal"], proveedor=a["proveedor"], moneda=usd,
            tipo_cambio=Decimal("17.00"), usuario=a["usuario"], fecha_oc=timezone.now().date(),
            estatus=OrdenCompra.EstatusOrdenCompra.AUTORIZADA,
        )
        linea = OrdenCompraDetalle.objects.create(
            orden_compra=oc, producto=a["producto"], sucursal=a["sucursal"], cantidad=10, precio=10, importe=100,
        )
        recepcion = Recepcion.objects.create(
            orden_compra=oc, empresa=a["empresa"], sucursal=a["sucursal"], proveedor=a["proveedor"],
            almacen=a["almacen"], usuario=a["usuario"], folio="RC-1472", fecha_recepcion=timezone.now(),
            estatus=Recepcion.EstatusRecepcion.RECIBIDA,
        )
        renglon = RecepcionDetalle.objects.create(
            recepcion=recepcion, producto=a["producto"], cantidad_recibida=10, orden_compra_detalle=linea,
        )
        inspeccion = CalidadInspeccion.objects.create(
            recepcion=recepcion, inspector=self.inspectores["a"], fecha=timezone.localdate(), estado="rechazada",
        )
        CalidadInspeccionDetalle.objects.create(
            calidad_inspeccion=inspeccion, recepcion_detalle=renglon, cantidad_inspeccionada=10,
            cantidad_aprobada=0, cantidad_rechazada=10, resultado="rechazo",
        )
        # La entrada, como la valúa Calidad: 10 USD × 17.00.
        entrada = CalidadInspeccionViewSet()._costos_de_entrada(
            recepcion, [{"recepcion_detalle_id": renglon.pk, "orden_compra_detalle_id": linea.pk}])
        self.assertEqual(entrada[renglon.pk], Decimal("170.00"))

        # Con recepciones, la OC ya no cambia su tipo de cambio.
        resp = self._client().put(f"{ORDENES_URL}{oc.pk}/", {"orden_compra": {"tipo_cambio": "18.50"}}, format="json")
        self.assertEqual(resp.status_code, 400, resp.content[:300])
        oc.refresh_from_db()
        self.assertEqual(oc.tipo_cambio, Decimal("17.00"))

        # La devolución sale al costo de la entrada: la cancela exactamente.
        resp = self._alta(inspeccion.pk)
        self.assertEqual(resp.status_code, 201, resp.content[:300])
        self.assertEqual(Decimal(resp.json()["total"]), Decimal("1700.00"))
        (detalle,) = resp.json()["detalles"]
        self.assertEqual(Decimal(detalle["costo_unitario"]), entrada[renglon.pk])

    def test_parcial_y_luego_el_resto_sin_detalles(self):
        """Un renglón parcial y luego, sin ``detalles``, todo lo que falta. Ya sin
        pendiente, el alta es 400 y no escribe nada."""
        from compras.models import DevolucionProveedor

        inspeccion = self._inspeccion()
        cd = inspeccion.detalles.get().pk

        resp = self._alta(inspeccion.pk, [{"calidad_detalle": cd, "cantidad": "1.5"}])
        self.assertEqual(resp.status_code, 201, resp.content[:300])
        self.assertEqual([(r["calidad_detalle"], r["cantidad"]) for r in resp.json()["detalles"]], [(cd, "1.5000")])
        self.assertEqual(self._pendientes(inspeccion)[0]["cantidad_pendiente"], "2.5000")

        resp = self._alta(inspeccion.pk)  # sin ``detalles``: todo lo pendiente
        self.assertEqual(resp.status_code, 201, resp.content[:300])
        self.assertEqual([(r["calidad_detalle"], r["cantidad"]) for r in resp.json()["detalles"]], [(cd, "2.5000")])
        self.assertEqual(self._pendientes(inspeccion), [])

        resp = self._alta(inspeccion.pk)
        self.assertEqual(resp.status_code, 400, resp.content[:300])
        self.assertEqual(resp.json(), {"detalles": "No hay nada rechazado ni en cuarentena pendiente de devolver."})
        self.assertEqual(DevolucionProveedor.objects.filter(calidad_inspeccion=inspeccion).count(), 2)

    def test_renglones_repetidos_se_suman_contra_el_pendiente(self):
        """El mismo renglón dos veces cuenta por la suma: 3 + 2 pasa de los 4
        pendientes (400, nada se escribe); 3 + 1 queda en un solo renglón de 4."""
        from compras.models import DevolucionProveedor

        inspeccion = self._inspeccion()
        cd = inspeccion.detalles.get().pk

        def renglones(*cantidades):
            return [{"calidad_detalle": cd, "cantidad": c} for c in cantidades]

        resp = self._alta(inspeccion.pk, renglones("3", "2"))
        self.assertEqual(resp.status_code, 400, resp.content[:300])
        self.assertEqual(resp.json(), {"detalles": (
            "Insumo acme-cx (SKU INS-973-M, talla M-973, color Azul 973): se pueden devolver hasta 4.")})
        self.assertFalse(DevolucionProveedor.objects.exists())

        resp = self._alta(inspeccion.pk, renglones("3", "1"))
        self.assertEqual(resp.status_code, 201, resp.content[:300])
        self.assertEqual([(r["calidad_detalle"], r["cantidad"]) for r in resp.json()["detalles"]], [(cd, "4.0000")])
        self.assertEqual(self._pendientes(inspeccion), [])

    def test_inspeccion_anulada_ajena_o_inexistente_es_400(self):
        """Anulada: 400 aunque tenga renglones rechazados. De otra empresa,
        inexistente o no entera: 400 "Inspección no encontrada." (no 500 ni 404).
        Nada se escribe."""
        from compras.models import DevolucionProveedor

        resp = self._alta(self._inspeccion(estado=CalidadInspeccion.ESTADO_ANULADA).pk)
        self.assertEqual(resp.status_code, 400, resp.content[:300])
        self.assertEqual(resp.json(), {"calidad_inspeccion": "La inspección está anulada."})

        ajena = self._inspeccion(tenant="b")
        for pk in (ajena.pk, ajena.pk + 1000, "abc"):
            with self.subTest(calidad_inspeccion=pk):
                resp = self._alta(pk)
                self.assertEqual(resp.status_code, 400, resp.content[:300])
                self.assertEqual(resp.json(), {"calidad_inspeccion": "Inspección no encontrada."})
        self.assertFalse(DevolucionProveedor.objects.exists())

    def test_alta_y_cancelacion_con_movimientos_de_delta_0(self):
        """Lo rechazado nunca entró a ``Existencia``: el alta deja una SALIDA y la
        cancelación una ENTRADA, ligadas a la recepción, con la existencia de antes
        igual a la de después, y el stock no cambia. Cancelar pide motivo, guarda
        quién y cuándo, audita el movimiento, devuelve el pendiente y no se repite."""
        from compras.models import DevolucionProveedor

        inspeccion = self._inspeccion()
        existencia = Existencia.objects.create(
            producto=self.a["producto"], producto_variante=self.variante, almacen=self.a["almacen"],
            cantidad=Decimal("7"),
        )

        def renglon(mov, tipo):
            self.assertEqual(
                (mov.tipo_movimiento, mov.recepcion_id, mov.empresa_id),
                (tipo, inspeccion.recepcion_id, self.a["empresa"].pk),
            )
            r = mov.detalles.get()
            self.assertEqual(
                (r.producto_id, r.producto_variante_id, r.cantidad, r.cantidad_antes, r.cantidad_despues),
                (self.a["producto"].pk, self.variante.pk, Decimal("4"), Decimal("7"), Decimal("7")),
            )

        resp = self._alta(inspeccion.pk)
        self.assertEqual(resp.status_code, 201, resp.content[:300])
        dev_id, salida_id = resp.json()["id"], resp.json()["movimiento_inventario"]
        renglon(MovimientoInventario.objects.get(pk=salida_id), "SALIDA")

        resp = self._cancelar(dev_id, motivo=None)
        self.assertEqual(resp.status_code, 400, resp.content[:300])
        self.assertEqual(resp.json(), {"motivo": "Indica el motivo de la cancelación."})
        self.assertEqual(DevolucionProveedor.objects.get(pk=dev_id).estatus, DevolucionProveedor.Estatus.APLICADA)

        resp = self._cancelar(dev_id)
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        data = resp.json()
        self.assertEqual(
            (data["estatus"], data["motivo_cancelacion"], data["movimiento_inventario"]),
            (DevolucionProveedor.Estatus.CANCELADA, "Error de captura", salida_id),
        )
        self.assertIsNotNone(data["fecha_cancelacion"])
        self.assertEqual(DevolucionProveedor.objects.get(pk=dev_id).cancelado_por_id, self.a["usuario"].pk)
        evento = AuditoriaEvento.objects.get(
            modulo="compras", accion="CANCELAR", tabla=DevolucionProveedor._meta.db_table, id_registro=str(dev_id),
        )
        self.assertEqual(
            (evento.usuario_id, evento.antes_json, evento.despues_json["estatus"], evento.despues_json["motivo"]),
            (self.a["usuario"].pk, {"estatus": "aplicada"}, "cancelada", "Error de captura"),
        )
        renglon(MovimientoInventario.objects.get(pk=evento.despues_json["movimiento_inventario_id"]), "ENTRADA")
        existencia.refresh_from_db()
        self.assertEqual(existencia.cantidad, Decimal("7"))
        # La cancelada ya no cuenta como devuelta: vuelve a estar pendiente.
        self.assertEqual(self._pendientes(inspeccion)[0]["cantidad_pendiente"], "4.0000")

        resp = self._cancelar(dev_id)
        self.assertEqual(resp.status_code, 400, resp.content[:300])
        self.assertEqual(resp.json(), {"estatus": "La devolución ya está cancelada."})
        self.assertEqual(MovimientoInventario.objects.filter(recepcion_id=inspeccion.recepcion_id).count(), 2)

    def test_1866_kardex_y_reportes_con_el_folio_de_la_devolucion(self):
        """#1866: la SALIDA de una devolución y la ENTRADA de su cancelación salen en el
        kardex (``documento``/``folio_referencia``), el reporte por periodo y el listado de
        movimientos (``origen_*``) con el folio y el id de la devolución, no los de la
        recepción de la que también cuelgan: dos devoluciones de la misma recepción se
        distinguen y ``?referencia=`` con el folio de una encuentra solo sus movimientos."""
        from compras.models import DevolucionProveedor

        inspeccion = self._inspeccion()
        cd = inspeccion.detalles.get().pk
        primera = self._alta(inspeccion.pk, [{"calidad_detalle": cd, "cantidad": "1"}]).json()
        segunda = self._alta(inspeccion.pk).json()
        self.assertEqual(self._cancelar(primera["id"]).status_code, 200)
        cancelacion = DevolucionProveedor.objects.get(pk=primera["id"]).movimiento_cancelacion_id
        self.assertIsNotNone(cancelacion)
        self.assertNotEqual(primera["folio"], segunda["folio"])
        movimientos = {
            primera["movimiento_inventario"]: (primera["id"], primera["folio"]),
            cancelacion: (primera["id"], primera["folio"]),
            segunda["movimiento_inventario"]: (segunda["id"], segunda["folio"]),
        }
        admin = Usuario.objects.create(
            username="admin-1866@acme-cx.test", email="admin-1866@acme-cx.test", empresa=self.a["empresa"],
            sucursal_default=self.a["sucursal"], is_admin_empresa=True,
        )
        api = APIClient()
        api.force_authenticate(admin)
        url = "/api/v1/inventarios/movimientos/"

        resp = api.get(f"{url}auxiliar/", {"producto_variante": self.variante.pk})
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        kardex = {f["movimiento_inventario_id"]: f for f in resp.json()["results"]}
        for mov, (dev_id, folio) in movimientos.items():
            with self.subTest(kardex=mov):
                fila = kardex[mov]
                self.assertEqual(
                    (fila["documento"], fila["folio_referencia"], fila["origen_tipo"], fila["origen_folio"],
                     fila["origen_id"], fila["efecto"]),
                    ("DEVOLUCION_PROVEEDOR", folio, "DEVOLUCION", folio, dev_id, "SIN_CAMBIO"),
                )

        hoy = timezone.localdate().isoformat()
        for dev in (primera, segunda):
            with self.subTest(referencia=dev["folio"]):
                resp = api.get(
                    f"{url}reporte-movimientos-periodo/",
                    {"fecha_inicio": hoy, "fecha_final": hoy, "referencia": dev["folio"]},
                )
                self.assertEqual(resp.status_code, 200, resp.content[:300])
                filas = resp.json()["results"]
                self.assertEqual(
                    {f["movimiento_inventario_id"] for f in filas},
                    {m for m, (dev_id, _) in movimientos.items() if dev_id == dev["id"]},
                )
                self.assertEqual(
                    {(f["origen_tipo"], f["origen_folio"], f["origen_id"], f["almacen_id"], f["cantidad_signed"])
                     for f in filas},
                    {("DEVOLUCION", dev["folio"], dev["id"], self.a["almacen"].pk, "0.0000")},
                )
                # Documental: no suma ni resta piezas (antes la cancelación sumaba +N).
                self.assertEqual(resp.json()["resumen"]["neto_piezas"], "0.0000")

        resp = api.get(url)
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        listado = {f["id"]: (f["origen_tipo"], f["origen_folio"], f["origen_id"]) for f in resp.json()}
        self.assertEqual(
            {mov: listado[mov] for mov in movimientos},
            {mov: ("DEVOLUCION", folio, dev_id) for mov, (dev_id, folio) in movimientos.items()},
        )

    def test_recepcion_inactiva_no_admite_devolucion(self):
        """EC-990: como en Calidad, su inspección no existe para ``pendientes/`` ni para
        el alta. Con la recepción activa todo sigue igual, y las devoluciones que ya
        existían se siguen leyendo y cancelando."""
        from compras.models import DevolucionProveedor

        activa, inactiva = self._inspeccion(), self._inspeccion()
        previa = self._alta(inactiva.pk, [{"calidad_detalle": inactiva.detalles.get().pk, "cantidad": "1"}])
        self.assertEqual(previa.status_code, 201, previa.content[:300])
        dev_id = previa.json()["id"]
        Recepcion.objects.filter(pk=inactiva.recepcion_id).update(activo=False)
        antes = (DevolucionProveedor.objects.count(), MovimientoInventario.objects.count())

        for resp in (
            self._client().get(f"{self.URL}pendientes/", {"calidad_inspeccion": inactiva.pk}),
            self._alta(inactiva.pk),
        ):
            self.assertEqual(resp.status_code, 400, resp.content[:300])
            self.assertEqual(resp.json(), {"calidad_inspeccion": "Inspección no encontrada."})
        self.assertEqual((DevolucionProveedor.objects.count(), MovimientoInventario.objects.count()), antes)

        self.assertEqual([f["cantidad_pendiente"] for f in self._pendientes(activa)], ["4.0000"])
        self.assertEqual(self._alta(activa.pk).status_code, 201)

        self.assertIn(dev_id, [d["id"] for d in self._client().get(self.URL).json()])
        self.assertEqual(self._client().get(f"{self.URL}{dev_id}/").status_code, 200)
        resp = self._cancelar(dev_id)
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        self.assertEqual(resp.json()["estatus"], DevolucionProveedor.Estatus.CANCELADA)


class CalidadDatosRecepcionTests(TestCase):
    """EC-990: lo que Calidad cruzaba con el listado de recepciones.

    - La inspección (lista, detalle y POST) trae los datos de su recepción; el folio
      de origen de una OP recibida con SM es el de la SM (``origen_folio``).
    - El renglón de la recepción trae ``producto_variante_color``, también en el
      detalle de la OC. Los de SM de OB/OR no llevan talla ni color.
    - Las consultas no crecen con las inspecciones ni con los renglones.
    - Leer calidad exige ``R-WMS-RECEPCIONES``; la inspección de una recepción
      inactiva no existe, como la recepción.

    Empresas, proveedor, almacén y permisos de ``OrdenCompraCancelacionTests``.
    """

    CALIDAD_URL = "/api/v1/compras/calidad-inspecciones/"
    ONBOARDING_URL = f"{CALIDAD_URL}onboarding/"
    CAMPOS_RECEPCION = (
        "tipo_origen", "origen_folio", "proveedor_nombre", "almacen_nombre", "recepcion_estatus", "orden_compra",
    )

    @classmethod
    def setUpTestData(cls):
        from catalogo.models import Talla, VarianteProductoProduccion
        from produccion.models import (
            OrdenBordadoDetalle, OrdenesBordado, OrdenProduccion, SalidaMaquila, SalidaMaquilaDetalle,
        )
        from terceros.models import Cliente
        from ventas.models import Pedido, PedidoDetalle

        OrdenCompraCancelacionTests.setUpTestData.__func__(cls)
        empresa, sucursal = cls.a["empresa"], cls.a["sucursal"]
        base = {"empresa": empresa, "sucursal": sucursal}
        color = Color.objects.create(nombre="Azul 990", codigo="A90", codigo_hex="#0000ff")
        talla = Talla.objects.create(nombre="M-990")
        cls.variante = ProductoVariante.objects.create(
            producto=cls.a["producto"], empresa=empresa, sku="INS-990-M", color=color, talla=talla, precio_base="1",
        )
        cls.muestra = VarianteProductoProduccion.objects.create(
            empresa=empresa, nombre="Bata muestra", sku="MP-990-M", color=color, talla=talla,
        )
        cls.inspectores = {}
        for clave in ("a", "b"):
            t = getattr(cls, clave)
            cls.inspectores[clave] = Empleado.objects.create(
                empresa=t["empresa"], sucursal=t["sucursal"],
                departamento=Departamento.objects.create(
                    empresa=t["empresa"], sucursal=t["sucursal"], codigo="CAL", nombre="Calidad"),
                puesto=Puesto.objects.create(empresa=t["empresa"], nombre="Inspector"),
                numero_empleado=f"EMP-990-{clave}", nombre="Ana", apellido_paterno="Lopez",
                fecha_ingreso=timezone.localdate(),
            )
        cls.oc = OrdenCompra.objects.create(
            **base, moneda=cls.moneda, usuario=cls.a["usuario"], proveedor=cls.a["proveedor"],
            fecha_oc=timezone.localdate(), folio="OC-990",
            estatus=OrdenCompra.EstatusOrdenCompra.PARCIALMENTE_RECIBIDA,
        )
        cls.op = OrdenProduccion.objects.create(**base, folio_op="OP-990")
        cls.pedido = Pedido.objects.create(
            **base, cliente=Cliente.objects.create(empresa=empresa, nombre="Cliente 990"), moneda=cls.moneda,
            persona_pagos="Pagos", correo_facturas="p@990.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        cls.oc.pedidos.add(cls.pedido)
        ob = OrdenesBordado.objects.create(**base, pedido=cls.pedido, folio_bordado="OB-990")

        def sm(folio, **origen):
            return SalidaMaquila.objects.create(
                **base, **origen, centro_confeccion=cls.a["proveedor"], folio=folio,
                fecha_envio=timezone.localdate(), total_piezas=6, total=6,
            )

        cls.sm_op = sm("SM-990-OP", op=cls.op)
        cls.sm_ob = sm("SM-990-OB", ob=ob)
        # Muestra de la OB: sin producto, pero con talla y color en su renglón de la OB.
        cls.smds = [
            SalidaMaquilaDetalle.objects.create(
                salida=cls.sm_ob, descripcion=f"Bata {i}", cantidad=1, precio_unitario=1, importe=1,
                ob_detalle=OrdenBordadoDetalle.objects.create(
                    ob=ob, cantidad=1, talla=talla, color=color,
                    pedido_detalle=PedidoDetalle.objects.create(
                        pedido=cls.pedido, producto_nombre_externo=f"Bata {i}"),
                ),
            )
            for i in range(4)
        ]
        # Por caso: campos de la recepción y artículo del renglón (``None``: renglón de SM).
        catalogo = {"producto": cls.a["producto"], "producto_variante": cls.variante}
        cls.casos = {
            "oc": ({"tipo_origen": "OC", "orden_compra": cls.oc}, catalogo),
            "op": ({"tipo_origen": "OP", "op": cls.op, "proveedor": None}, catalogo),
            "op_con_sm": ({"tipo_origen": "OP", "op": cls.op, "salida_maquila": cls.sm_op}, catalogo),
            "muestra": ({"tipo_origen": "OP", "op": cls.op, "proveedor": None}, {"variante_produccion": cls.muestra}),
            "materia_prima": ({"tipo_origen": "OC", "orden_compra": cls.oc}, {"producto": cls.a["producto"]}),
            "sm_sin_producto": ({"tipo_origen": "SM", "salida_maquila": cls.sm_ob}, None),
        }

    # --- helpers ---------------------------------------------------------------

    def _client(self, user=None):
        client = APIClient()
        client.force_authenticate(user or self.a["usuario"])
        return client

    def _usuario(self, nombre, *claves, **kwargs):
        kwargs.setdefault("empresa", self.a["empresa"])
        usuario = Usuario.objects.create(username=f"{nombre}@990.test", email=f"{nombre}@990.test", **kwargs)
        _conceder(usuario, *claves)
        return usuario

    def _get(self, url, user=None):
        client = self._client(user)
        with CaptureQueriesContext(connection) as ctx:
            resp = client.get(url)
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        return resp.json(), [q["sql"] for q in ctx.captured_queries]

    def _recepcion(self, caso="oc", renglones=1, **extra):
        origen, articulo = self.casos[caso]
        campos = {
            "empresa": self.a["empresa"], "sucursal": self.a["sucursal"], "proveedor": self.a["proveedor"],
            "almacen": self.a["almacen"], "usuario": self.a["usuario"],
            "folio": f"RC-990-{Recepcion.objects.count() + 1}", "fecha_recepcion": timezone.now(),
            "estatus": Recepcion.EstatusRecepcion.CERRADA,
        }
        recepcion = Recepcion.objects.create(**{**campos, **origen, **extra})
        for i in range(renglones):
            RecepcionDetalle.objects.create(
                recepcion=recepcion, cantidad_recibida=2,
                **({"salida_maquila_detalle": self.smds[i]} if articulo is None else articulo),
            )
        return recepcion

    def _recepcion_ajena(self, estatus=Recepcion.EstatusRecepcion.CERRADA):
        recepcion = Recepcion.objects.create(
            empresa=self.b["empresa"], sucursal=self.b["sucursal"], proveedor=self.b["proveedor"],
            almacen=self.b["almacen"], usuario=self.b["usuario"], fecha_recepcion=timezone.now(),
            folio=f"RC-990-B-{Recepcion.objects.count() + 1}", estatus=estatus,
        )
        RecepcionDetalle.objects.create(recepcion=recepcion, producto=self.b["producto"], cantidad_recibida=2)
        return recepcion

    def _pendiente(self, caso="oc", renglones=1):
        return self._recepcion(caso, renglones, estatus=Recepcion.EstatusRecepcion.EN_CALIDAD)

    def _inspeccionar(self, recepcion, tenant="a"):
        inspeccion = CalidadInspeccion.objects.create(
            recepcion=recepcion, inspector=self.inspectores[tenant], fecha=timezone.localdate(), estado="aprobada",
        )
        for renglon in recepcion.recepciondetalle_set.order_by("id"):
            CalidadInspeccionDetalle.objects.create(
                calidad_inspeccion=inspeccion, recepcion_detalle=renglon, cantidad_inspeccionada=2,
                cantidad_aprobada=2, resultado="liberado",
            )
        return inspeccion

    def _inspeccion(self, caso="oc", renglones=1):
        return self._inspeccionar(self._recepcion(caso, renglones))

    def _post(self, recepcion, user=None):
        """Inspecciona toda la recepción como rechazada (sin abonar inventario)."""
        client = self._client(user)
        body = {"recepcion": recepcion.pk, "inspector": self.inspectores["a"].pk, "detalle": [
            {"recepcion_detalle": pk, "cantidad_aprobada": "0", "cantidad_rechazada": "2", "resultado": "rechazo"}
            for pk in recepcion.recepciondetalle_set.order_by("id").values_list("pk", flat=True)
        ]}
        with CaptureQueriesContext(connection) as ctx:
            resp = client.post(self.ONBOARDING_URL, body, format="json")
        return resp, [q["sql"] for q in ctx.captured_queries]

    def _consultas_de_pedidos(self, sqls):
        tabla = OrdenCompra.pedidos.through._meta.db_table
        return sum(f'FROM "{tabla}"' in sql for sql in sqls)

    # --- datos de la recepción -------------------------------------------------

    def test_inspeccion_trae_los_datos_de_su_recepcion(self):
        proveedor, cerrada = "Proveedor acme-cx", Recepcion.EstatusRecepcion.CERRADA.value
        esperado = {  # tipo, folio de origen, proveedor, OC y nombre del renglón
            "oc": ("OC", "OC-990", proveedor, self.oc.pk, "Insumo acme-cx"),
            "op": ("OP", "OP-990", None, None, "Insumo acme-cx"),
            # Con SM el origen es la SM, no su OP (decisión de EC-990).
            "op_con_sm": ("OP", "SM-990-OP", proveedor, None, "Insumo acme-cx"),
            "muestra": ("OP", "OP-990", None, None, "Bata muestra"),
            "materia_prima": ("OC", "OC-990", proveedor, self.oc.pk, "Insumo acme-cx"),
            "sm_sin_producto": ("SM", "SM-990-OB", proveedor, None, "Bata 0"),
        }
        self.assertEqual(set(esperado), set(self.casos))
        inspecciones = {caso: self._inspeccion(caso) for caso in esperado}
        lista = {fila["id"]: fila for fila in self._get(self.CALIDAD_URL)[0]}
        for caso, (tipo, folio, nombre_proveedor, oc, articulo) in esperado.items():
            detalle, _ = self._get(f"{self.CALIDAD_URL}{inspecciones[caso].pk}/")
            for forma, data in (("lista", lista[inspecciones[caso].pk]), ("detalle", detalle)):
                with self.subTest(caso=caso, forma=forma):
                    self.assertEqual({k: data.get(k, "falta") for k in self.CAMPOS_RECEPCION}, {
                        "tipo_origen": tipo, "origen_folio": folio, "proveedor_nombre": nombre_proveedor,
                        "almacen_nombre": "Almacen", "recepcion_estatus": cerrada, "orden_compra": oc,
                    })
                    self.assertEqual([d["producto_nombre"] for d in data["detalles"]], [articulo])

    def test_post_responde_los_mismos_datos_que_el_detalle(self):
        for caso, folio in (("oc", "OC-990"), ("op_con_sm", "SM-990-OP"), ("muestra", "OP-990")):
            with self.subTest(caso=caso):
                resp, _ = self._post(self._pendiente(caso, renglones=2))
                self.assertEqual(resp.status_code, 200, resp.content[:300])
                data = resp.json()["calidad_inspeccion"]
                self.assertEqual(
                    (data.get("origen_folio"), data.get("recepcion_estatus")),
                    (folio, Recepcion.EstatusRecepcion.CERRADA.value),
                )
                self.assertEqual(data, self._get(f"{self.CALIDAD_URL}{data['id']}/")[0])

    def test_revertir_responde_el_estatus_actual_de_la_recepcion(self):
        inspeccion = self._inspeccion()
        # Sin aprobado: esta inspección hecha a mano no tiene ENTRADA ligada y con
        # aprobado ``revertir/`` respondería 400 (EC-1040); aquí solo cuenta la respuesta.
        inspeccion.detalles.update(cantidad_aprobada=0)
        resp = self._client(self._usuario("admin-rev", is_admin_empresa=True)).post(
            f"{self.CALIDAD_URL}{inspeccion.pk}/revertir/", {"motivo": "Prueba EC-990"}, format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        data = resp.json()
        self.assertEqual(data["recepcion_estatus"], Recepcion.EstatusRecepcion.EN_CALIDAD.value)
        self.assertEqual(data["calidad_inspeccion"].get("recepcion_estatus"), data["recepcion_estatus"])

    # --- color del renglón -----------------------------------------------------

    def test_color_por_renglon_en_la_recepcion_y_en_la_oc(self):
        esperado = {
            "oc": ("M-990", "Azul 990"),
            "muestra": ("M-990", "Azul 990"),
            "materia_prima": (None, None),
            # El renglón de la OB sí tiene talla y color; a propósito no se toman de ahí.
            "sm_sin_producto": (None, None),
        }
        for caso, valores in esperado.items():
            with self.subTest(caso=caso):
                (fila,) = self._get(f"{RECEPCIONES_URL}{self._recepcion(caso).pk}/")[0]["detalles"]
                self.assertEqual(
                    (fila["producto_variante_talla"], fila.get("producto_variante_color", "falta")), valores)

        oc, _ = self._get(f"/api/v1/compras/ordenes/{self.oc.pk}/")
        colores = [d.get("producto_variante_color", "falta") for r in oc["recepciones"] for d in r["detalles"]]
        self.assertCountEqual(colores, ["Azul 990", None])

    # --- consultas -------------------------------------------------------------

    def test_consultas_de_inspecciones_no_crecen(self):
        for caso in self.casos:
            with self.subTest(caso=caso):
                _, una = self._get(f"{self.CALIDAD_URL}{self._inspeccion(caso, 1).pk}/")
                data, varias = self._get(f"{self.CALIDAD_URL}{self._inspeccion(caso, 4).pk}/")
                self.assertEqual(len(data["detalles"]), 4)
                self.assertEqual(len(una), len(varias))

        for url in (self.CALIDAD_URL, f"{self.CALIDAD_URL}?limit=50"):
            with self.subTest(url=url):
                _, antes = self._get(url)
                for caso in self.casos:
                    self._inspeccion(caso, 3)
                self.assertEqual(len(self._get(url)[1]), len(antes))

    def test_post_no_lee_por_renglon_y_calcula_los_pedidos_una_vez(self):
        sin_altas = {}
        for renglones in (1, 4):
            resp, sqls = self._post(self._pendiente("oc", renglones))
            self.assertEqual(resp.status_code, 200, resp.content[:300])
            data = resp.json()["calidad_inspeccion"]
            self.assertEqual(len(data["detalles"]), renglones)
            self.assertEqual([p["id"] for p in data["pedidos"]], [self.pedido.pk])
            self.assertEqual(data["pedido_id"], self.pedido.pk)
            self.assertEqual(self._consultas_de_pedidos(sqls), 1)
            # Cada renglón sí se da de alta; lo demás no depende de cuántos son.
            sin_altas[renglones] = [sql for sql in sqls if not sql.startswith("INSERT")]
        self.assertEqual(len(sin_altas[1]), len(sin_altas[4]))

    def test_detalle_calcula_los_pedidos_una_vez(self):
        data, sqls = self._get(f"{self.CALIDAD_URL}{self._inspeccion().pk}/")
        self.assertEqual([p["id"] for p in data["pedidos"]], [self.pedido.pk])
        self.assertEqual(self._consultas_de_pedidos(sqls), 1)

    def test_consultas_del_detalle_de_recepcion_no_crecen(self):
        for caso in self.casos:
            with self.subTest(caso=caso):
                _, una = self._get(f"{RECEPCIONES_URL}{self._recepcion(caso, 1).pk}/")
                data, varias = self._get(f"{RECEPCIONES_URL}{self._recepcion(caso, 4).pk}/")
                self.assertEqual(len(data["detalles"]), 4)
                self.assertEqual(len(una), len(varias))

    def test_consultas_del_detalle_de_oc_no_crecen(self):
        url = f"/api/v1/compras/ordenes/{self.oc.pk}/"
        self._recepcion("oc", 1)
        _, una = self._get(url)
        self._recepcion("oc", 4)
        self._recepcion("materia_prima", 2)
        # Una muestra en una OC no es un flujo real: solo cubre el JOIN de su color.
        RecepcionDetalle.objects.create(
            recepcion=self._recepcion("oc", 0), variante_produccion=self.muestra, cantidad_recibida=1)
        data, varias = self._get(url)
        self.assertEqual(sum(len(r["detalles"]) for r in data["recepciones"]), 8)
        self.assertEqual(len(una), len(varias))

    # --- permiso, empresa y recepción inactiva ---------------------------------

    def test_leer_calidad_exige_r_wms_recepciones(self):
        urls = (self.CALIDAD_URL, f"{self.CALIDAD_URL}{self._inspeccion().pk}/", self.ONBOARDING_URL)
        casos = (
            (self._usuario("sin"), 403),
            # Registrar no da lectura, como en recepciones y encuadres.
            (self._usuario("solo-c", "C-WMS-RECEPCIONES"), 403),
            (self._usuario("con-r", "R-WMS-RECEPCIONES"), 200),
            (self._usuario("admin", is_admin_empresa=True), 200),
            (self._usuario("super", is_superuser=True), 200),
        )
        for usuario, estatus in casos:
            for url in urls:
                with self.subTest(usuario=usuario.username, url=url):
                    resp = self._client(usuario).get(url)
                    self.assertEqual(resp.status_code, estatus, resp.content[:300])

    def test_el_post_sigue_exigiendo_solo_c_wms_recepciones(self):
        resp, _ = self._post(self._pendiente(), self._usuario("post-r", "R-WMS-RECEPCIONES"))
        self.assertEqual(resp.status_code, 403, resp.content[:300])
        resp, _ = self._post(self._pendiente(), self._usuario("post-c", "C-WMS-RECEPCIONES"))
        self.assertEqual(resp.status_code, 200, resp.content[:300])

    def test_metodo_no_declarado_sigue_en_405(self):
        # Antes de #1505, ``LecturaPorCodigo`` respondía 403, también al superusuario.
        detalle = f"{self.CALIDAD_URL}{self._inspeccion().pk}/"
        for usuario in (self._usuario("405-sin"), self._usuario("405-super", is_superuser=True)):
            for metodo, url in (("get", f"{detalle}revertir/"), ("delete", detalle), ("options", self.CALIDAD_URL)):
                with self.subTest(usuario=usuario.username, metodo=metodo):
                    self.assertEqual(getattr(self._client(usuario), metodo)(url).status_code, 405)

    def test_el_detalle_de_recepcion_pide_el_codigo_de_una_pantalla_que_lo_abre(self):
        # #1510: lo abren también Compras, Producción, el pedido y la bitácora, cada
        # quien con el código de su pantalla; sin ninguno es 403.
        url = f"{RECEPCIONES_URL}{self._recepcion().pk}/"
        self.assertEqual(self._client(self._usuario("rec-sin")).get(url).status_code, 403)
        for codigo in ("R-WMS-RECEPCIONES", "R-COMPRAS-OC", "R-PRODUCCION-OP", "R-CORE"):
            with self.subTest(codigo=codigo):
                self._get(url, self._usuario(f"rec-{codigo.lower()}", codigo))

    def test_otra_empresa_no_se_ve_ni_con_superusuario(self):
        propia, pendiente = self._inspeccion(), self._pendiente()
        ajena = self._inspeccionar(self._recepcion_ajena(), tenant="b")
        pendiente_ajena = self._recepcion_ajena(Recepcion.EstatusRecepcion.EN_CALIDAD)
        oc_ajena = OrdenCompra.objects.create(
            empresa=self.b["empresa"], sucursal=self.b["sucursal"], moneda=self.moneda, usuario=self.b["usuario"],
            fecha_oc=timezone.localdate(),
        )
        for usuario in (self.a["usuario"], self._usuario("super-a", is_superuser=True)):
            with self.subTest(usuario=usuario.username):
                self.assertEqual([i["id"] for i in self._get(self.CALIDAD_URL, usuario)[0]], [propia.pk])
                onboarding, _ = self._get(self.ONBOARDING_URL, usuario)
                self.assertEqual([r["id"] for r in onboarding["recepciones_pendientes"]], [pendiente.pk])
                for url in (
                    f"{self.CALIDAD_URL}{ajena.pk}/", f"{RECEPCIONES_URL}{ajena.recepcion_id}/",
                    f"/api/v1/compras/ordenes/{oc_ajena.pk}/",
                ):
                    self.assertEqual(self._client(usuario).get(url).status_code, 404, url)
                resp, _ = self._post(pendiente_ajena, usuario)
                self.assertEqual(resp.status_code, 400, resp.content[:300])
                self.assertIn("recepcion", resp.json())

    def test_sin_empresa_no_ve_inspecciones(self):
        inspeccion = self._inspeccion()
        usuario = self._usuario("super-sin", empresa=None, is_superuser=True)
        self.assertEqual(self._get(self.CALIDAD_URL, usuario)[0], [])
        self.assertEqual(self._client(usuario).get(f"{self.CALIDAD_URL}{inspeccion.pk}/").status_code, 404)
        self.assertEqual(self._client(usuario).get(self.ONBOARDING_URL).status_code, 400)

    def test_recepcion_inactiva_no_existe_en_calidad(self):
        activa, inactiva = self._inspeccion(), self._inspeccion()
        pendiente, pendiente_inactiva = self._pendiente(), self._pendiente()
        Recepcion.objects.filter(pk__in=(inactiva.recepcion_id, pendiente_inactiva.pk)).update(activo=False)

        self.assertEqual([i["id"] for i in self._get(self.CALIDAD_URL)[0]], [activa.pk])
        self.assertEqual(self._get(f"{self.CALIDAD_URL}?limit=10")[0]["count"], 1)
        onboarding, _ = self._get(self.ONBOARDING_URL)
        self.assertEqual([r["id"] for r in onboarding["recepciones_pendientes"]], [pendiente.pk])
        admin = self._client(self._usuario("admin-inactiva", is_admin_empresa=True))
        self.assertEqual(admin.get(f"{self.CALIDAD_URL}{inactiva.pk}/").status_code, 404)
        self.assertEqual(admin.get(f"{RECEPCIONES_URL}{inactiva.recepcion_id}/").status_code, 404)
        # ``revertir/`` busca en el mismo queryset (antes, 400).
        resp = admin.post(f"{self.CALIDAD_URL}{inactiva.pk}/revertir/", {"motivo": "Prueba"}, format="json")
        self.assertEqual(resp.status_code, 404, resp.content[:300])
        inactiva.refresh_from_db()
        self.assertEqual(inactiva.estado, "aprobada")


class CalidadRecepcionDesactivadaConcurrenciaTests(TransactionTestCase):
    """EC-990, con dos conexiones a Postgres: la recepción se desactiva durante el
    alta de una devolución o de una inspección, o su reversa. Las tres la bloquean antes
    de escribir, así que otra transacción solo puede desactivarla antes (y se ve
    inactiva) o después del COMMIT. Usa la fixture de ``DevolucionProveedorContratoTests``."""

    URL = DevolucionProveedorContratoTests.URL
    CALIDAD_URL = DevolucionProveedorContratoTests.CALIDAD_URL
    _client = DevolucionProveedorContratoTests._client
    _inspeccion = DevolucionProveedorContratoTests._inspeccion

    # Igual que ``EncuadreRFIDLecturasConcurrenciaTests``: repone el contenido inicial
    # al terminar, para que ``--keepdb`` no deje la base vacía.
    serialized_rollback = True
    PAUSA = 0.6

    def setUp(self):
        DevolucionProveedorContratoTests.setUpTestData.__func__(type(self))
        super().setUp()

    def _fixture_teardown(self):
        super()._fixture_teardown()
        for alias in self._databases_names(include_mirrors=False):
            contenido = getattr(connections[alias], "_test_serialized_contents", None)
            if contenido:
                connections[alias].creation.deserialize_db_from_string(contenido)

    def _intentar_desactivar(self, recepcion_id):
        """Desactiva la recepción desde otra conexión; ``False`` si está bloqueada."""
        resultado = []

        def correr():
            try:
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute("SET LOCAL lock_timeout = '300ms'")
                    Recepcion.objects.filter(pk=recepcion_id).update(activo=False)
                resultado.append(True)
            except OperationalError:
                resultado.append(False)
            finally:
                connection.close()

        hilo = threading.Thread(target=correr)
        hilo.start()
        hilo.join(10)
        self.assertEqual(len(resultado), 1, "La otra conexión no terminó.")
        return resultado[0]

    def _alta_devolucion(self, inspeccion):
        return self._client().post(
            self.URL, {"calidad_inspeccion": inspeccion.pk, "motivo": "Defecto"}, format="json")

    def test_devolucion_rechaza_la_recepcion_desactivada_tras_validar(self):
        """La otra transacción la desactiva después de la validación y confirma
        mientras el alta espera el candado: 400, sin devolución ni SALIDA."""
        from compras.models import DevolucionProveedor
        from compras.services import devolucion_proveedor as servicio

        inspeccion = self._inspeccion()
        crear, tomado, hilos = servicio.crear, threading.Event(), []

        def desactivar():
            try:
                with transaction.atomic():
                    Recepcion.objects.filter(pk=inspeccion.recepcion_id).update(activo=False)
                    tomado.set()
                    time.sleep(self.PAUSA)
            finally:
                connection.close()

        def crear_con_desactivacion_en_curso(**kwargs):
            hilos.append(threading.Thread(target=desactivar))
            hilos[0].start()
            self.assertTrue(tomado.wait(10))
            return crear(**kwargs)

        with mock.patch.object(servicio, "crear", crear_con_desactivacion_en_curso):
            resp = self._alta_devolucion(inspeccion)
        hilos[0].join(10)

        self.assertEqual(resp.status_code, 400, resp.content[:300])
        self.assertEqual(resp.json(), {"calidad_inspeccion": "Inspección no encontrada."})
        self.assertFalse(DevolucionProveedor.objects.exists())
        self.assertFalse(MovimientoInventario.objects.exists())

    def test_devolucion_bloquea_la_recepcion_hasta_confirmar(self):
        from compras.services import devolucion_proveedor as servicio

        inspeccion = self._inspeccion()
        pendientes, intentos = servicio.pendientes, []

        def pendientes_con_intento(pk):
            intentos.append(self._intentar_desactivar(inspeccion.recepcion_id))
            return pendientes(pk)

        with mock.patch.object(servicio, "pendientes", pendientes_con_intento):
            resp = self._alta_devolucion(inspeccion)
        self.assertEqual(intentos, [False])
        self.assertEqual(resp.status_code, 201, resp.content[:300])
        self.assertTrue(self._intentar_desactivar(inspeccion.recepcion_id))

    def test_alta_de_inspeccion_responde_lo_guardado(self):
        """La respuesta se arma con la recepción aún bloqueada: no puede desactivarse
        entre guardar y releer (antes, 500 con la inspección ya guardada)."""
        t = self.a
        recepcion = Recepcion.objects.create(
            empresa=t["empresa"], sucursal=t["sucursal"], proveedor=t["proveedor"], almacen=t["almacen"],
            usuario=t["usuario"], folio="RC-990-CONC", fecha_recepcion=timezone.now(),
            estatus=Recepcion.EstatusRecepcion.EN_CALIDAD,
        )
        renglon = RecepcionDetalle.objects.create(recepcion=recepcion, producto=t["producto"], cantidad_recibida=2)
        get_queryset, intentos = CalidadInspeccionViewSet.get_queryset, []

        def get_queryset_con_intento(view):
            intentos.append(self._intentar_desactivar(recepcion.pk))
            return get_queryset(view)

        with mock.patch.object(CalidadInspeccionViewSet, "get_queryset", get_queryset_con_intento):
            client = self._client()
            client.raise_request_exception = False  # que un error sea 500, como en producción
            resp = client.post(f"{self.CALIDAD_URL}onboarding/", {
                "recepcion": recepcion.pk, "inspector": self.inspectores["a"].pk,
                "detalle": [{"recepcion_detalle": renglon.pk, "cantidad_aprobada": "2.00",
                             "cantidad_rechazada": "0.00", "resultado": "liberado"}],
            }, format="json")
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        self.assertEqual(intentos, [False])
        inspeccion = CalidadInspeccion.objects.get(recepcion=recepcion)
        data = resp.json()["calidad_inspeccion"]
        self.assertEqual((data["id"], data["estado"]), (inspeccion.pk, "aprobada"))
        self.assertEqual(data["recepcion_estatus"], Recepcion.EstatusRecepcion.CERRADA.value)
        self.assertEqual(Existencia.objects.get(almacen=t["almacen"]).cantidad, Decimal("2"))
        self.assertTrue(self._intentar_desactivar(recepcion.pk))

    def test_revertir_responde_lo_guardado(self):
        """Como el alta: la reversa arma su respuesta con la recepción aún bloqueada
        (antes, 500 con la reversa ya guardada)."""
        inspeccion = self._inspeccion()
        # Sin aprobado: esta inspección hecha a mano no tiene ENTRADA ligada y con
        # aprobado ``revertir/`` respondería 400 (EC-1040); aquí solo cuenta la respuesta.
        inspeccion.detalles.update(cantidad_aprobada=0)
        Recepcion.objects.filter(pk=inspeccion.recepcion_id).update(estatus=Recepcion.EstatusRecepcion.CERRADA)
        admin = Usuario.objects.create(
            username="rev@990.test", email="rev@990.test", empresa=self.a["empresa"], is_admin_empresa=True)
        get_queryset, intentos = CalidadInspeccionViewSet.get_queryset, []

        def get_queryset_con_intento(view):
            # La primera llamada es ``get_object``, antes de la transacción; la segunda, la relectura.
            intentos.append(None if not intentos else self._intentar_desactivar(inspeccion.recepcion_id))
            return get_queryset(view)

        with mock.patch.object(CalidadInspeccionViewSet, "get_queryset", get_queryset_con_intento):
            client = self._client(admin)
            client.raise_request_exception = False
            resp = client.post(
                f"{self.CALIDAD_URL}{inspeccion.pk}/revertir/", {"motivo": "Liberada por error"}, format="json")
        inspeccion.refresh_from_db()
        self.assertEqual(inspeccion.estado, CalidadInspeccion.ESTADO_ANULADA)
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        self.assertEqual(intentos, [None, False])
        data = resp.json()
        self.assertEqual(set(data), {
            "calidad_inspeccion", "recepcion_estatus", "orden_compra_estatus", "movimiento_id",
            "movimiento_inventario_id",
        })
        en_calidad = Recepcion.EstatusRecepcion.EN_CALIDAD.value
        self.assertEqual(
            (data["recepcion_estatus"], data["calidad_inspeccion"]["recepcion_estatus"],
             data["calidad_inspeccion"]["estado"], data["calidad_inspeccion"]["motivo_anulacion"]),
            (en_calidad, en_calidad, "anulada", "Liberada por error"),
        )
        self.assertEqual(Recepcion.objects.get(pk=inspeccion.recepcion_id).estatus, en_calidad)
        self.assertTrue(self._intentar_desactivar(inspeccion.recepcion_id))


class RecepcionListadoServidorTests(TestCase):
    """EC-1017: búsqueda, filtros, ``filtros/`` y ``resumen/`` del listado de recepciones.

    - ``search`` también busca en el folio de cualquier pedido ligado, la remisión y la
      factura; ``?pedido=``, ``?con_pedido=``, ``?con_proveedor=`` y ``?con_rechazos=``.
    - "Pedido ligado" y "con rechazos" son lo que ya muestra la fila (``pedidos`` y
      ``piezas_rechazadas``).
    - ``filtros/`` y ``resumen/``: empresa del usuario y ``activo=True``, sin filtros.

    Empresas, proveedor, almacén y permisos de ``OrdenCompraCancelacionTests``.
    """

    FILTROS_URL = f"{RECEPCIONES_URL}filtros/"
    RESUMEN_URL = f"{RECEPCIONES_URL}resumen/"

    @classmethod
    def setUpTestData(cls):
        from produccion.models import (
            OrdenesBordado, OrdenesReflejante, OrdenProduccion, OrdenProduccionPedido, SalidaMaquila,
        )
        from terceros.models import Cliente
        from ventas.models import Pedido

        OrdenCompraCancelacionTests.setUpTestData.__func__(cls)
        cls.clientes = {
            t: Cliente.objects.create(empresa=getattr(cls, t)["empresa"], nombre=f"Cliente 1017 {t}") for t in "ab"
        }
        base = {"empresa": cls.a["empresa"], "sucursal": cls.a["sucursal"]}

        def pedido(folio, tenant="a"):
            t = getattr(cls, tenant)
            return Pedido.objects.create(
                empresa=t["empresa"], sucursal=t["sucursal"], cliente=cls.clientes[tenant], moneda=cls.moneda,
                folio=folio, persona_pagos="Pagos", correo_facturas="p@1017.test", telefono_pagos="8100000000",
                forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
            )

        cls.pedidos = {
            clave: pedido(f"PED-{clave.upper()}")
            for clave in ("principal", "segundo", "solo_m2m", "op_principal", "op_extra", "ob", "reflejante",
                          "sin_recepcion", "de_inactiva")
        }
        cls.pedido_ajeno = pedido("PED-AJENO", "b")
        p = cls.pedidos

        cls.oc = cls._crear_oc("a", "OC-1017-1", pedido=p["principal"])
        cls.oc.pedidos.add(p["principal"], p["segundo"])
        cls.oc_m2m = cls._crear_oc("a", "OC-1017-2")  # sin FK: solo ``pedidos``
        cls.oc_m2m.pedidos.add(p["solo_m2m"])
        cls.oc_sin = cls._crear_oc("a", "OC-1017-3")
        cls.oc_inactiva = cls._crear_oc("a", "OC-1017-4", pedido=p["de_inactiva"])
        cls.oc_ajena = cls._crear_oc("b", "OC-1017-B", pedido=cls.pedido_ajeno)
        cls.oc_ajena.pedidos.add(cls.pedido_ajeno)
        cls.op = OrdenProduccion.objects.create(**base, folio_op="OP-1017", pedido=p["op_principal"])
        for clave in ("op_principal", "op_extra"):
            OrdenProduccionPedido.objects.get_or_create(op=cls.op, pedido=p[clave])
        cls.op_sin = OrdenProduccion.objects.create(**base, folio_op="OP-1017-SIN")

        def sm(folio, **origen):
            return SalidaMaquila.objects.create(
                **base, **origen, centro_confeccion=cls.a["proveedor"], folio=folio,
                fecha_envio=timezone.localdate(), total_piezas=1, total=1,
            )

        sm_ob = sm("SM-1017-OB", ob=OrdenesBordado.objects.create(**base, pedido=p["ob"], folio_bordado="OB-1017"))
        sm_or = sm("SM-1017-OR", orden_r=OrdenesReflejante.objects.create(
            **base, pedido=p["reflejante"], folio_reflejante="OR-1017"))
        sm_op = sm("SM-1017-OP", op=cls.op)

        E = Recepcion.EstatusRecepcion
        cls.inspector = Empleado.objects.create(
            empresa=cls.a["empresa"], sucursal=cls.a["sucursal"],
            departamento=Departamento.objects.create(**base, codigo="CAL", nombre="Calidad"),
            puesto=Puesto.objects.create(empresa=cls.a["empresa"], nombre="Inspector"),
            numero_empleado="EMP-1017", nombre="Ana", apellido_paterno="Lopez", fecha_ingreso=timezone.localdate(),
        )
        cls.r = {
            "oc": cls._crear_recepcion(
                "a", "oc", E.PARCIAL, orden_compra=cls.oc, remision="REM-77/A", factura_referencia="FAC-9001"),
            "oc_m2m": cls._crear_recepcion("a", "oc_m2m", E.RECIBIDA, orden_compra=cls.oc_m2m),
            "oc_sin": cls._crear_recepcion("a", "oc_sin", E.BORRADOR, orden_compra=cls.oc_sin),
            "op": cls._crear_recepcion("a", "op", E.EN_CALIDAD, tipo_origen="OP", op=cls.op, proveedor=None),
            "op_sin": cls._crear_recepcion("a", "op_sin", E.CERRADA, tipo_origen="OP", op=cls.op_sin, proveedor=None),
            "op_con_sm": cls._crear_recepcion(
                "a", "op_con_sm", E.EN_CALIDAD, tipo_origen="OP", op=cls.op, salida_maquila=sm_op, proveedor=None),
            "sm_ob": cls._crear_recepcion("a", "sm_ob", E.CERRADA, tipo_origen="SM", salida_maquila=sm_ob),
            "sm_or": cls._crear_recepcion("a", "sm_or", E.CANCELADA, tipo_origen="SM", salida_maquila=sm_or),
        }
        cls.inactiva = cls._crear_recepcion("a", "inactiva", E.PARCIAL, orden_compra=cls.oc_inactiva, activo=False)
        cls.ajena = cls._crear_recepcion(
            "b", "ajena", E.PARCIAL, orden_compra=cls.oc_ajena, remision="REM-77/A", factura_referencia="FAC-9001")

    # --- helpers ---------------------------------------------------------------

    @classmethod
    def _crear_oc(cls, tenant, folio, **extra):
        t = getattr(cls, tenant)
        return OrdenCompra.objects.create(
            empresa=t["empresa"], sucursal=t["sucursal"], proveedor=t["proveedor"], moneda=cls.moneda,
            usuario=t["usuario"], fecha_oc=timezone.localdate(), folio=folio,
            estatus=OrdenCompra.EstatusOrdenCompra.PARCIALMENTE_RECIBIDA, **extra,
        )

    @classmethod
    def _crear_recepcion(cls, tenant, clave, estatus, **extra):
        t = getattr(cls, tenant)
        recepcion = Recepcion.objects.create(**{
            "empresa": t["empresa"], "sucursal": t["sucursal"], "proveedor": t["proveedor"],
            "almacen": t["almacen"], "usuario": t["usuario"], "folio": f"RC-1017-{clave}",
            "fecha_recepcion": timezone.now(), "estatus": estatus, **extra,
        })
        for _ in range(2):
            RecepcionDetalle.objects.create(recepcion=recepcion, producto=t["producto"], cantidad_recibida=5)
        return recepcion

    def _inspeccionar(self, clave, rechazadas, estado="aprobada"):
        """Inspección con ``rechazadas`` piezas, una cantidad por renglón."""
        recepcion = self.r[clave]
        inspeccion = CalidadInspeccion.objects.create(
            recepcion=recepcion, inspector=self.inspector, fecha=timezone.localdate(), estado=estado,
        )
        for renglon, cantidad in zip(recepcion.recepciondetalle_set.order_by("id"), rechazadas):
            CalidadInspeccionDetalle.objects.create(
                calidad_inspeccion=inspeccion, recepcion_detalle=renglon, cantidad_inspeccionada=5,
                cantidad_aprobada=5 - cantidad, cantidad_rechazada=cantidad, resultado="liberado",
            )
        return inspeccion

    def _client(self, user=None):
        client = APIClient()
        client.force_authenticate(user or self.a["usuario"])
        return client

    def _filas(self, user=None, **params):
        """Filas del listado; con y sin paginar son las mismas, sin repetidas y con su ``count``."""
        client = self._client(user)
        completa = client.get(RECEPCIONES_URL, params)
        self.assertEqual(completa.status_code, 200, (params, completa.content[:300]))
        pagina = client.get(RECEPCIONES_URL, {**params, "limit": 100}).json()
        filas = completa.json()
        ids = [f["id"] for f in filas]
        self.assertEqual(len(ids), len(set(ids)), params)
        self.assertEqual((pagina["count"], [f["id"] for f in pagina["results"]]), (len(ids), ids), params)
        return filas

    def _claves(self, **params):
        """Claves de ``self.r`` que regresa el listado con ``params``."""
        por_id = {r.pk: clave for clave, r in self.r.items()}
        return {por_id[f["id"]] for f in self._filas(**params)}

    # --- search ----------------------------------------------------------------

    def test_search_por_folio_de_cualquier_pedido_ligado(self):
        casos = {
            "principal": {"oc", "op", "op_con_sm"},  # también es parte de PED-OP_PRINCIPAL
            "ped-principal": {"oc"}, "ped-segundo": {"oc"}, "ped-solo_m2m": {"oc_m2m"},
            "ped-op_principal": {"op", "op_con_sm"}, "ped-op_extra": {"op", "op_con_sm"},
            "ped-ob": {"sm_ob"}, "ped-reflejante": {"sm_or"},
            "ped-sin_recepcion": set(), "ped-de_inactiva": set(),
        }
        for texto, esperado in casos.items():
            with self.subTest(search=texto):
                self.assertEqual(self._claves(search=texto), esperado)

    def test_search_por_remision_y_factura(self):
        self.assertEqual(self._claves(search="rem-77/a"), {"oc"})
        self.assertEqual(self._claves(search="9001"), {"oc"})

    def test_search_conserva_los_campos_de_antes(self):
        casos = {
            "RC-1017-op_sin": {"op_sin"}, "OC-1017-3": {"oc_sin"}, "OP-1017-SIN": {"op_sin"},
            "SM-1017-OB": {"sm_ob"}, "Proveedor acme": {"oc", "oc_m2m", "oc_sin", "sm_ob", "sm_or"},
        }
        for texto, esperado in casos.items():
            with self.subTest(search=texto):
                self.assertEqual(self._claves(search=texto), esperado)

    def test_search_no_duplica_ni_altera_count(self):
        # "PED-" coincide con los 2 pedidos de la OC y con los 2 de la OP: una fila por recepción.
        con_pedido = {"oc", "oc_m2m", "op", "op_con_sm", "sm_ob", "sm_or"}
        self.assertEqual(self._claves(search="PED-"), con_pedido)
        client = self._client()
        paginas = [
            client.get(RECEPCIONES_URL, {"search": "PED-", "limit": 4, "offset": offset}).json() for offset in (0, 4)
        ]
        self.assertEqual([p["count"] for p in paginas], [6, 6])
        self.assertEqual(
            sorted(f["id"] for p in paginas for f in p["results"]), sorted(self.r[c].pk for c in con_pedido),
        )

    def test_search_varias_palabras_en_campos_o_pedidos_distintos(self):
        self.assertEqual(self._claves(search="PED-PRINCIPAL PED-SEGUNDO"), {"oc"})
        self.assertEqual(self._claves(search="PED-SEGUNDO 9001"), {"oc"})
        self.assertEqual(self._claves(search="PED-SEGUNDO PED-OB"), set())

    def test_los_parametros_del_listado_no_afectan_el_detalle(self):
        client = self._client()
        for params in (
            {"search": "nada", "pedido": "x", "con_pedido": "false", "con_rechazos": "true"},
            {"tipo_origen": "OP"}, {"tipo_origen": "XX"},  # #1536: antes 404 y 400
        ):
            with self.subTest(params=params):
                resp = client.get(f"{RECEPCIONES_URL}{self.r['oc'].pk}/", params)
                self.assertEqual(resp.status_code, 200, resp.content[:300])

    def test_tipo_origen_invalido_es_400_solo_en_el_listado(self):
        resp = self._client().get(RECEPCIONES_URL, {"tipo_origen": "XX"})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(list(resp.json()), ["tipo_origen"])
        self.assertEqual(self._client(self.su_sin_empresa).get(RECEPCIONES_URL, {"tipo_origen": "XX"}).json(), [])

    def test_pedido_solo_en_la_fk_de_la_oc_o_la_op(self):
        """#1536: el pedido solo en ``orden_compra.pedido`` u ``op.pedido``, sin
        ``OrdenCompra.pedidos`` ni ``OrdenProduccionPedido``."""
        from produccion.models import OrdenProduccion, OrdenProduccionPedido
        from ventas.models import Pedido

        base = {"empresa": self.a["empresa"], "sucursal": self.a["sucursal"]}
        pedidos = {
            clave: Pedido.objects.create(
                **base, cliente=self.clientes["a"], moneda=self.moneda, folio=f"PED-FK-{clave.upper()}",
                persona_pagos="Pagos", correo_facturas="p@1017.test", telefono_pagos="8100000000",
                forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
            )
            for clave in ("oc", "op")
        }
        oc =self._crear_oc("a", "OC-1017-FK", pedido=pedidos["oc"])
        op = OrdenProduccion.objects.create(**base, folio_op="OP-1017-FK", pedido=pedidos["op"])
        self.assertFalse(oc.pedidos.exists())
        self.assertFalse(OrdenProduccionPedido.objects.filter(op=op).exists())
        E = Recepcion.EstatusRecepcion
        rc = {
            "oc": self._crear_recepcion("a", "fk_oc", E.PARCIAL, orden_compra=oc),
            "op": self._crear_recepcion("a", "fk_op", E.EN_CALIDAD, tipo_origen="OP", op=op, proveedor=None),
        }

        filas = {f["id"]: f for f in self._filas()}
        for clave in ("oc", "op"):
            with self.subTest(origen=clave):
                pedido, recepcion = pedidos[clave], rc[clave]
                self.assertEqual(filas[recepcion.pk]["pedidos"], [{"id": pedido.pk, "folio": pedido.folio}])
                self.assertEqual([f["id"] for f in self._filas(search=pedido.folio)], [recepcion.pk])
                self.assertEqual([f["id"] for f in self._filas(pedido=pedido.pk)], [recepcion.pk])
                self.assertIn(recepcion.pk, {f["id"] for f in self._filas(con_pedido="true")})
                self.assertNotIn(recepcion.pk, {f["id"] for f in self._filas(con_pedido="false")})
        opciones = self._client().get(self.FILTROS_URL).json()["pedidos"]
        for pedido in pedidos.values():
            self.assertIn({"id": pedido.pk, "folio": pedido.folio}, opciones)

    # --- filtros ---------------------------------------------------------------

    def test_pedido_y_con_pedido_son_los_pedidos_de_la_fila(self):
        ligados = {f["id"]: {p["id"] for p in f["pedidos"]} for f in self._filas()}
        self.assertEqual(ligados[self.r["oc"].pk], {self.pedidos["principal"].pk, self.pedidos["segundo"].pk})
        for clave, pedido in self.pedidos.items():
            with self.subTest(pedido=clave):
                self.assertEqual(
                    {f["id"] for f in self._filas(pedido=pedido.pk)},
                    {pk for pk, de_la_fila in ligados.items() if pedido.pk in de_la_fila},
                )
        self.assertEqual(self._claves(pedido=self.pedidos["segundo"].pk), {"oc"})
        self.assertEqual(self._claves(pedido=self.pedidos["op_extra"].pk), {"op", "op_con_sm"})
        self.assertEqual(self._claves(con_pedido="false"), {"oc_sin", "op_sin"})
        self.assertEqual(self._claves(con_pedido="true"), set(self.r) - {"oc_sin", "op_sin"})
        self.assertEqual(self._claves(con_pedido="false", pedido=self.pedidos["ob"].pk), set())

    def test_con_proveedor(self):
        internas = {"op", "op_sin", "op_con_sm"}
        self.assertEqual(self._claves(con_proveedor="false"), internas)
        self.assertEqual(self._claves(con_proveedor="true"), set(self.r) - internas)

    def test_con_rechazos_segun_la_ultima_inspeccion_no_anulada(self):
        self._inspeccionar("oc", (0, 2))  # un renglón rechazado
        self._inspeccionar("oc_m2m", (0, 0))  # sin rechazos
        self._inspeccionar("op", (3, 0))
        self._inspeccionar("op", (0, 0))  # la última ya no rechaza
        self._inspeccionar("op_con_sm", (1, 0))
        self._inspeccionar("op_con_sm", (0, 0), estado=CalidadInspeccion.ESTADO_ANULADA)  # no cuenta
        self._inspeccionar("sm_ob", (4, 0), estado=CalidadInspeccion.ESTADO_ANULADA)  # la única, anulada
        self._inspeccionar("sm_or", ())  # sin renglones: ``piezas_rechazadas`` null

        con = {"oc", "op_con_sm"}
        self.assertEqual(self._claves(con_rechazos="true"), con)
        self.assertEqual(self._claves(con_rechazos="false"), set(self.r) - con)
        por_id = {r.pk: clave for clave, r in self.r.items()}
        self.assertEqual({por_id[f["id"]] for f in self._filas() if (f["piezas_rechazadas"] or 0) > 0}, con)

    def test_filtros_se_combinan_con_los_de_antes(self):
        self.assertEqual(self._claves(tipo_origen="SM"), {"op_con_sm", "sm_ob", "sm_or"})
        self.assertEqual(self._claves(tipo_origen="SM", con_pedido="true", con_proveedor="false"), {"op_con_sm"})
        self.assertEqual(self._claves(tipo_origen="SM", con_proveedor="true", estatus="6"), {"sm_or"})
        self.assertEqual(self._claves(tipo_origen="OP", search="PED-", con_proveedor="false"), {"op", "op_con_sm"})
        self.assertEqual(self._claves(tipo_origen="OC", ordering="folio"), {"oc", "oc_m2m", "oc_sin"})

    def test_parametros_vacios_cuentan_como_ausentes(self):
        vacios = {n: "" for n in ("pedido", "con_pedido", "con_proveedor", "con_rechazos", "search")}
        self.assertEqual(self._claves(**vacios), set(self.r))

    def test_parametros_invalidos_son_400(self):
        client = self._client()
        sin_empresa = self._client(self.su_sin_empresa)  # sin empresa no hay códigos (#1510)
        casos = [("pedido", v) for v in ("x", "0", "-1", "1.5", "1,2", "٣", "9" * 25)]
        casos += [(n, v) for n in ("con_pedido", "con_proveedor", "con_rechazos") for v in ("tal-vez", "2", "si")]
        for nombre, valor in casos:
            with self.subTest(parametro=nombre, valor=valor):
                resp = client.get(RECEPCIONES_URL, {nombre: valor})
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(list(resp.json()), [nombre])
                # Sin empresa: lista vacía, sin 400 (#511).
                self.assertEqual(sin_empresa.get(RECEPCIONES_URL, {nombre: valor}).json(), [])

    # --- filtros/ y resumen/ ---------------------------------------------------

    def test_filtros_trae_pedidos_y_proveedores_con_recepcion(self):
        resp = self._client().get(self.FILTROS_URL)
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        data = resp.json()
        self.assertEqual(set(data), {"pedidos", "proveedores"})
        self.assertEqual([p["folio"] for p in data["pedidos"]], [
            "PED-OB", "PED-OP_EXTRA", "PED-OP_PRINCIPAL", "PED-PRINCIPAL", "PED-REFLEJANTE", "PED-SEGUNDO",
            "PED-SOLO_M2M",
        ])
        self.assertEqual(data["proveedores"], [{"id": self.a["proveedor"].pk, "nombre": "Proveedor acme-cx"}])
        # Las opciones son exactamente los pedidos de las filas, con la misma forma.
        de_las_filas = {(p["id"], p["folio"]) for f in self._filas() for p in f["pedidos"]}
        self.assertEqual({(p["id"], p["folio"]) for p in data["pedidos"]}, de_las_filas)
        self.assertEqual(len(data["pedidos"]), len(de_las_filas))

    def test_filtros_pedido_sin_folio_va_al_final(self):
        self.pedidos["ob"].folio = None
        self.pedidos["ob"].save(update_fields=["folio"])
        pedidos = self._client().get(self.FILTROS_URL).json()["pedidos"]
        self.assertEqual(pedidos[-1], {"id": self.pedidos["ob"].pk, "folio": None})

    def test_filtros_sin_proveedores_de_recepciones_inactivas(self):
        otro = copy.copy(self.a["proveedor"])
        otro.pk, otro._state.adding = None, True
        otro.codigo, otro.nombre = "PROV-1017", "Solo inactiva"
        otro.save(force_insert=True)
        Recepcion.objects.filter(pk=self.inactiva.pk).update(proveedor=otro)
        nombres = [p["nombre"] for p in self._client().get(self.FILTROS_URL).json()["proveedores"]]
        self.assertEqual(nombres, ["Proveedor acme-cx"])

    def test_resumen_cuenta_por_pestana(self):
        data = self._client().get(self.RESUMEN_URL).json()
        self.assertIsNotNone(data.pop("generado_en"))
        self.assertEqual(data, {"pendientes": 4, "completas": 3, "canceladas": 1})
        for pestana, estatus in (("pendientes", "1,3,4"), ("completas", "2,5"), ("canceladas", "6")):
            with self.subTest(pestana=pestana):
                self.assertEqual(data[pestana], len(self._filas(estatus=estatus)))

    def test_filtros_y_resumen_ignoran_los_parametros_del_listado(self):
        client = self._client()
        for url in (self.FILTROS_URL, self.RESUMEN_URL):
            for params in (
                {"tipo_origen": "OC", "estatus": "6", "search": "nada", "con_pedido": "false", "limit": "1"},
                {"tipo_origen": "XX", "pedido": "x", "con_rechazos": "x", "limit": "0"},
            ):
                with self.subTest(url=url, params=params):
                    sin, con = client.get(url), client.get(url, params)
                    self.assertEqual((sin.status_code, con.status_code), (200, 200))
                    sin, con = sin.json(), con.json()
                    for data in (sin, con):
                        data.pop("generado_en", None)
                    self.assertEqual(con, sin)

    # --- alcance ---------------------------------------------------------------

    def test_aislamiento_entre_empresas(self):
        superusuario = Usuario.objects.create(
            username="su@1017.test", email="su@1017.test", empresa=self.b["empresa"], is_superuser=True,
        )
        for user in (self.b["usuario"], superusuario):
            with self.subTest(user=user.email):
                for params in ({}, {"search": "PED-"}, {"search": "REM-77"}, {"pedido": self.pedido_ajeno.pk},
                               {"con_pedido": "true"}, {"con_proveedor": "true"}, {"con_rechazos": "false"}):
                    self.assertEqual([f["id"] for f in self._filas(user, **params)], [self.ajena.pk], params)
                self.assertEqual(self._filas(user, pedido=self.pedidos["principal"].pk), [])
                client = self._client(user)
                self.assertEqual(client.get(self.FILTROS_URL).json(), {
                    "pedidos": [{"id": self.pedido_ajeno.pk, "folio": "PED-AJENO"}],
                    "proveedores": [{"id": self.b["proveedor"].pk, "nombre": "Proveedor globex-cx"}],
                })
                resumen = client.get(self.RESUMEN_URL).json()
                self.assertEqual([resumen[k] for k in ("pendientes", "completas", "canceladas")], [1, 0, 0])
        self.assertEqual(self._filas(pedido=self.pedido_ajeno.pk), [])
        self.assertEqual(self._filas(search="PED-AJENO"), [])

    def test_sin_empresa_vacio_y_sin_sesion_rechazado(self):
        # Sin empresa no hay códigos (#1510): 403; el superusuario sin empresa, vacío.
        for url in (RECEPCIONES_URL, self.FILTROS_URL, self.RESUMEN_URL):
            self.assertEqual(self._client(self.sin_empresa).get(url).status_code, 403, url)
        client = self._client(self.su_sin_empresa)
        self.assertEqual(client.get(self.FILTROS_URL).json(), {"pedidos": [], "proveedores": []})
        resumen = client.get(self.RESUMEN_URL).json()
        self.assertEqual([resumen[k] for k in ("pendientes", "completas", "canceladas")], [0, 0, 0])
        for url in (self.FILTROS_URL, self.RESUMEN_URL):
            self.assertIn(APIClient().get(url).status_code, (401, 403))

    # --- consultas -------------------------------------------------------------

    def test_consultas_no_crecen_con_las_filas(self):
        pedido = self.pedidos["segundo"].pk
        peticiones = [
            (RECEPCIONES_URL, {}),
            (RECEPCIONES_URL, {"limit": 100}),
            (RECEPCIONES_URL, {"limit": 100, "search": "PED-"}),
            (RECEPCIONES_URL, {"limit": 100, "pedido": pedido, "con_pedido": "true", "con_proveedor": "true",
                               "con_rechazos": "true"}),
            (self.FILTROS_URL, {}),
            (self.RESUMEN_URL, {}),
        ]

        def medir():
            client, total = self._client(), []
            for url, params in peticiones:
                with CaptureQueriesContext(connection) as ctx:
                    self.assertEqual(client.get(url, params).status_code, 200)
                total.append(len(ctx))
            return total

        self._inspeccionar("oc", (1, 1))
        medir()  # deja ``user.empresa`` en caché
        antes = medir()
        for i in range(6):
            oc = self._crear_oc("a", f"OC-1017-N{i}", pedido=self.pedidos["principal"])
            oc.pedidos.add(self.pedidos["principal"], self.pedidos["segundo"])
            clave = f"nueva_{i}"
            self.r[clave] = self._crear_recepcion("a", clave, Recepcion.EstatusRecepcion.PARCIAL, orden_compra=oc)
            self._inspeccionar(clave, (1, 0))
        self.assertEqual(medir(), antes)
        # Ni la búsqueda ni los filtros agregan viajes al listado paginado.
        self.assertEqual(antes[2], antes[1])
        self.assertLessEqual(antes[3], antes[1])
        # ``filtros/`` y ``resumen/``: +1 porque el usuario (no admin) resuelve sus códigos
        # de lectura una vez por petición (#1510); fija, no crece con las filas.
        self.assertEqual(antes[4:], [3, 2])


class CalidadInspeccionListadoServidorTests(TestCase):
    """EC-1018: búsqueda, filtros, orden, ``filtros/`` y ``resumen/`` de las inspecciones.

    Una inspección por cada recepción de ``RecepcionListadoServidorTests`` (todos los
    orígenes, también una OP recibida con SM), más la de una recepción inactiva y la de
    otra empresa.
    """

    URL = "/api/v1/compras/calidad-inspecciones/"
    FILTROS_URL = f"{URL}filtros/"
    RESUMEN_URL = f"{URL}resumen/"
    ORDENES_NUEVOS = (
        "recepcion_folio", "pedido_folio", "origen_folio", "proveedor_nombre", "inspector_nombre",
        "piezas_aprobadas", "piezas_rechazadas",
    )
    _crear_oc = classmethod(RecepcionListadoServidorTests._crear_oc.__func__)
    _crear_recepcion = classmethod(RecepcionListadoServidorTests._crear_recepcion.__func__)
    _client = RecepcionListadoServidorTests._client

    @classmethod
    def setUpTestData(cls):
        RecepcionListadoServidorTests.setUpTestData.__func__(cls)
        _conceder(cls.a["usuario"], "R-WMS-RECEPCIONES")
        _conceder(cls.b["usuario"], "R-WMS-RECEPCIONES")

        cls.otro_proveedor = copy.copy(cls.a["proveedor"])
        cls.otro_proveedor.pk, cls.otro_proveedor._state.adding = None, True
        cls.otro_proveedor.codigo, cls.otro_proveedor.nombre = "PROV-1018", "Zeta textiles"
        cls.otro_proveedor.razon_social = "Zeta SA"
        cls.otro_proveedor.save(force_insert=True)
        cls.r["sm_ob"].proveedor = cls.otro_proveedor
        cls.r["sm_ob"].save(update_fields=["proveedor"])

        def empleado(tenant, numero, nombre, apellido, **extra):
            t = getattr(cls, tenant)
            base = {"empresa": t["empresa"], "sucursal": t["sucursal"]}
            return Empleado.objects.create(
                **base, departamento=Departamento.objects.create(**base, codigo=numero, nombre=numero),
                puesto=Puesto.objects.create(empresa=t["empresa"], nombre=f"Puesto {numero}"),
                numero_empleado=numero, nombre=nombre, apellido_paterno=apellido,
                fecha_ingreso=timezone.localdate(), **extra,
            )

        cls.ana = cls.inspector
        cls.beto = empleado("a", "E1018", "Beto", "Ruiz", activo=False)  # de baja, con historial
        cls.sin_historial = empleado("a", "E1018S", "Carla", "Soto")
        cls.ajeno = empleado("b", "E1018B", "Dora", "Vega")

        # Por recepción: día de marzo, estado, inspector y (aprobadas, rechazadas) por renglón.
        datos = {
            "oc": (1, "aprobada", cls.ana, ((3, 2), (5, 0))),  # aprobada con piezas rechazadas
            "oc_m2m": (2, "rechazada", cls.ana, ((0, 5), (0, 5))),
            "oc_sin": (3, "aprobada_condicion", cls.beto, ((4, 1), (2, 3))),
            "op": (3, "aprobada", cls.beto, ((5, 0), (5, 0))),
            "op_sin": (4, "anulada", cls.ana, ((4, 1), (5, 0))),
            "op_con_sm": (5, "aprobada", cls.ana, ((5, 0), (4, 0))),
            "sm_ob": (6, "pendiente", cls.beto, ()),  # sin renglones
            "sm_or": (7, "aprobada", cls.beto, ((1, 0), (0, 0))),
        }
        cls.i = {clave: cls._crear_inspeccion(cls.r[clave], *valores) for clave, valores in datos.items()}
        cls.de_inactiva = cls._crear_inspeccion(cls.inactiva, 1, "aprobada", cls.sin_historial, ((0, 5),))
        cls.de_ajena = cls._crear_inspeccion(cls.ajena, 1, "aprobada", cls.ajeno, ((0, 5),))

    @classmethod
    def _crear_inspeccion(cls, recepcion, dia, estado, inspector, cantidades):
        inspeccion = CalidadInspeccion.objects.create(
            recepcion=recepcion, inspector=inspector, fecha=date(2026, 3, dia), estado=estado,
        )
        for renglon, (aprobadas, rechazadas) in zip(recepcion.recepciondetalle_set.order_by("id"), cantidades):
            CalidadInspeccionDetalle.objects.create(
                calidad_inspeccion=inspeccion, recepcion_detalle=renglon, resultado="liberado",
                cantidad_inspeccionada=aprobadas + rechazadas, cantidad_aprobada=aprobadas,
                cantidad_rechazada=rechazadas,
            )
        return inspeccion

    # --- helpers ---------------------------------------------------------------

    def _filas(self, user=None, **params):
        """Filas con y sin paginar: las mismas, sin repetidas, y su total es el ``count``
        y el de ``resumen/``."""
        client = self._client(user)
        completa = client.get(self.URL, params)
        self.assertEqual(completa.status_code, 200, (params, completa.content[:300]))
        filas = completa.json()
        self.assertIsInstance(filas, list)
        ids = [f["id"] for f in filas]
        self.assertEqual(len(ids), len(set(ids)), params)
        pagina = client.get(self.URL, {**params, "limit": 100}).json()
        self.assertEqual((pagina["count"], [f["id"] for f in pagina["results"]]), (len(ids), ids), params)
        resumen = client.get(self.RESUMEN_URL, params)
        self.assertEqual(resumen.status_code, 200, (params, resumen.content[:300]))
        self.assertEqual(resumen.json()["inspeccionadas"], len(ids), params)
        return filas

    def _claves(self, **params):
        por_id = {i.pk: clave for clave, i in self.i.items()}
        return {por_id[f["id"]] for f in self._filas(**params)}

    def _opciones(self, user=None, **params):
        resp = self._client(user).get(self.FILTROS_URL, params)
        self.assertEqual(resp.status_code, 200, (params, resp.content[:300]))
        return resp.json()

    def _usuario(self, nombre, *claves, **kwargs):
        kwargs.setdefault("empresa", self.a["empresa"])
        usuario = Usuario.objects.create(username=f"{nombre}@1018.test", email=f"{nombre}@1018.test", **kwargs)
        _conceder(usuario, *claves)
        return usuario

    # --- sin parámetros nuevos -------------------------------------------------

    def test_sin_parametros_nuevos_la_respuesta_no_cambia(self):
        campos = {
            "id", "recepcion", "recepcion_folio", "tipo_origen", "origen_folio", "proveedor_nombre",
            "almacen_nombre", "recepcion_estatus", "orden_compra", "pedido_id", "pedido_folio", "pedidos",
            "inspector", "inspector_nombre", "fecha", "estado", "estado_label", "observaciones", "detalles",
            "motivo_anulacion", "fecha_anulacion", "anulada_por", "anulada_por_nombre",
            "tiene_devolucion_pendiente",
            "auditoria_externa",  # casilla «Auditoría externa» del onboarding (aditivo, sin consultas)
        }
        por_defecto = ["sm_or", "sm_ob", "op_con_sm", "op_sin", "op", "oc_sin", "oc_m2m", "oc"]
        esperado = [self.i[c].pk for c in por_defecto]
        filas = self._filas()
        self.assertEqual([f["id"] for f in filas], esperado)
        for params in ({}, {"ordering": "piezas_aprobadas"}, {"ordering": "pedido_folio"}):
            for fila in self._filas(**params):
                self.assertEqual(set(fila), campos)
        pagina = self._client().get(self.URL, {"limit": 3, "offset": 3}).json()
        self.assertEqual(set(pagina), {"count", "next", "previous", "results"})
        self.assertEqual([f["id"] for f in pagina["results"]], esperado[3:6])
        # Los parámetros y los órdenes desconocidos se siguen ignorando.
        for params in ({"resultado": "liberado", "mes": "2026-03"}, {"ordering": "inspector__curp"}):
            self.assertEqual([f["id"] for f in self._filas(**params)], esperado)

    def test_devolucion_pendiente_no_cambia(self):
        CalidadInspeccionDetalle.objects.filter(calidad_inspeccion=self.i["oc_m2m"]).update(resultado="rechazo")
        # Además del rechazo, los renglones ``liberado`` con piezas rechazadas de recepciones
        # con OC (``oc`` y ``oc_sin``) también tienen qué devolver (verificación de Compras,
        # 11 dic 2026); ``op_sin`` está anulada y las demás no rechazan nada.
        pendientes = {"oc_m2m", "oc", "oc_sin"}
        for valor, esperado in (("true", pendientes), ("false", set(self.i) - pendientes)):
            self.assertEqual(self._claves(devolucion_pendiente=valor), esperado)
        self.assertEqual(self._claves(devolucion_pendiente="true", estado="aprobada"), {"oc"})
        self.assertEqual(
            self._opciones(devolucion_pendiente="true")["estados"], ["aprobada", "rechazada", "aprobada_condicion"])
        for url in (self.URL, self.FILTROS_URL, self.RESUMEN_URL):
            resp = self._client().get(url, {"devolucion_pendiente": "quizas"})
            self.assertEqual(
                (resp.status_code, resp.json()), (400, {"devolucion_pendiente": ["Debe ser true o false."]}))

    def test_los_parametros_no_afectan_el_detalle_ni_revertir(self):
        params = {"search": "nada", "pedido": "x", "estado": "x", "con_rechazos": "true", "ordering": "pedido_folio"}
        detalle = f"{self.URL}{self.i['op'].pk}/"
        client = self._client()
        self.assertEqual(client.get(detalle, params).json(), client.get(detalle).json())
        admin = self._client(self._usuario("admin-rev", is_admin_empresa=True))
        consulta = "&".join(f"{k}={v}" for k, v in params.items())
        # Llega a la regla de negocio (ya está anulada), no a un 404 ni al 400 del filtro.
        resp = admin.post(
            f"{self.URL}{self.i['op_sin'].pk}/revertir/?{consulta}", {"motivo": "Prueba"}, format="json")
        self.assertEqual((resp.status_code, list(resp.json())), (400, ["estado"]), resp.content[:300])

    # --- search ----------------------------------------------------------------

    def test_search(self):
        acme = {"oc", "oc_m2m", "oc_sin", "sm_or"}
        casos = {
            # Los cuatro campos de antes.
            "RC-1017-op_sin": {"op_sin"}, "oc-1017-3": {"oc_sin"}, "Proveedor acme": acme, "Zeta SA": {"sm_ob"},
            # OP y SM: la OP recibida con SM sale por los dos folios.
            "OP-1017-SIN": {"op_sin"}, "SM-1017-OB": {"sm_ob"}, "SM-1017-OR": {"sm_or"},
            "SM-1017-OP": {"op_con_sm"},
            # Cualquier pedido ligado.
            "ped-principal": {"oc"}, "ped-segundo": {"oc"}, "ped-solo_m2m": {"oc_m2m"},
            "ped-op_principal": {"op", "op_con_sm"}, "ped-op_extra": {"op", "op_con_sm"},
            "ped-ob": {"sm_ob"}, "ped-reflejante": {"sm_or"},
            "PED-": {"oc", "oc_m2m", "op", "op_con_sm", "sm_ob", "sm_or"},
            "ped-ajeno": set(), "ped-de_inactiva": set(),
            # Inspector: nombre y apellido paterno.
            "beto": {"oc_sin", "op", "sm_ob", "sm_or"}, "lopez": {"oc", "oc_m2m", "op_sin", "op_con_sm"},
            "Ana Lopez": {"oc", "oc_m2m", "op_sin", "op_con_sm"}, "Ana Ruiz": set(),
            # Cada palabra, en otro campo o en otro pedido.
            "PED-PRINCIPAL PED-SEGUNDO": {"oc"}, "ruiz PED-OP_EXTRA": {"op"}, "PED-SEGUNDO PED-OB": set(),
        }
        for texto, esperado in casos.items():
            with self.subTest(search=texto):
                self.assertEqual(self._claves(search=texto), esperado)
        # ``OP-1017`` está en la OP de ``op``, ``op_sin`` y también en la de ``op_con_sm``.
        self.assertEqual(self._claves(search="OP-1017"), {"op", "op_sin", "op_con_sm"})

    def test_search_del_nombre_completo_entre_comillas(self):
        # ``_claves`` también compara el total de ``resumen/``.
        self.assertEqual(self._claves(search='"Ana Lopez"'), {"oc", "oc_m2m", "op_sin", "op_con_sm"})
        self.assertEqual(self._claves(search='"ana lopez" PED-SEGUNDO'), {"oc"})
        self.assertEqual(self._claves(search='"Lopez Ana"'), set())
        self.assertEqual([i["id"] for i in self._opciones(search='"Ana Lopez"')["inspectores"]], [self.ana.pk])
        # Se combina con el orden, que usa la misma expresión.
        filas = self._filas(search='"Beto Ruiz"', ordering="inspector_nombre")
        self.assertEqual([f["id"] for f in filas], [self.i[c].pk for c in ("oc_sin", "op", "sm_ob", "sm_or")])

    def test_search_con_caracter_nulo(self):
        client, sin_empresa = self._client(), self._client(self._sin_empresa())
        for url in (self.URL, self.FILTROS_URL, self.RESUMEN_URL):
            with self.subTest(url=url):
                resp = client.get(url, {"search": "a\x00b"})
                self.assertEqual((resp.status_code, list(resp.json())), (400, ["search"]))
                self.assertEqual(resp.json()["search"], ["Caracteres nulos no están permitidos."])  # el de DRF, en lista (#1627)
                self.assertEqual(sin_empresa.get(url, {"search": "a\x00b"}).status_code, 200)

    # --- filtros ---------------------------------------------------------------

    def test_fechas_inclusivas(self):
        self.assertEqual(self._claves(fecha_desde="2026-03-03", fecha_hasta="2026-03-04"), {"oc_sin", "op", "op_sin"})
        self.assertEqual(self._claves(fecha_desde="2026-03-06"), {"sm_ob", "sm_or"})
        self.assertEqual(self._claves(fecha_hasta="2026-03-01"), {"oc"})

    def test_pedido_y_con_pedido_son_los_pedidos_de_la_fila(self):
        ligados = {f["id"]: {p["id"] for p in f["pedidos"]} for f in self._filas()}
        for clave, pedido in self.pedidos.items():
            with self.subTest(pedido=clave):
                self.assertEqual(
                    {f["id"] for f in self._filas(pedido=pedido.pk)},
                    {pk for pk, de_la_fila in ligados.items() if pedido.pk in de_la_fila},
                )
        self.assertEqual(self._claves(pedido=self.pedidos["segundo"].pk), {"oc"})
        self.assertEqual(self._claves(pedido=self.pedidos["op_extra"].pk), {"op", "op_con_sm"})
        self.assertEqual(self._claves(con_pedido="0"), {"oc_sin", "op_sin"})
        self.assertEqual(self._claves(con_pedido="1"), set(self.i) - {"oc_sin", "op_sin"})
        self.assertEqual(self._claves(con_pedido="false", pedido=self.pedidos["ob"].pk), set())

    def test_tipo_origen_es_el_de_la_fila(self):
        # La OP recibida con SM sale en OP, no en SM (en recepciones sale en las dos).
        casos = {"OC": {"oc", "oc_m2m", "oc_sin"}, "OP": {"op", "op_sin", "op_con_sm"}, "SM": {"sm_ob", "sm_or"}}
        for tipo, esperado in casos.items():
            with self.subTest(tipo_origen=tipo):
                self.assertEqual(self._claves(tipo_origen=tipo), esperado)
                self.assertEqual({f["tipo_origen"] for f in self._filas(tipo_origen=tipo)}, {tipo})

    def test_proveedor_e_inspector(self):
        internas = {"op", "op_sin", "op_con_sm"}
        self.assertEqual(self._claves(proveedor=self.otro_proveedor.pk), {"sm_ob"})
        self.assertEqual(self._claves(con_proveedor="false"), internas)
        self.assertEqual(self._claves(con_proveedor="true"), set(self.i) - internas)
        self.assertEqual(self._claves(con_proveedor="false", proveedor=self.otro_proveedor.pk), set())
        self.assertEqual(self._claves(inspector=self.beto.pk), {"oc_sin", "op", "sm_ob", "sm_or"})

    def test_estado(self):
        casos = {
            "pendiente": {"sm_ob"}, "aprobada": {"oc", "op", "op_con_sm", "sm_or"}, "rechazada": {"oc_m2m"},
            "aprobada_condicion": {"oc_sin"}, "anulada": {"op_sin"},
        }
        self.assertEqual(set(casos), {valor for valor, _ in CalidadInspeccion.ESTADO_CHOICES})
        for estado, esperado in casos.items():
            with self.subTest(estado=estado):
                self.assertEqual(self._claves(estado=estado), esperado)

    def test_con_rechazos_es_de_cada_inspeccion_tambien_anulada(self):
        con = {"oc", "oc_m2m", "oc_sin", "op_sin"}  # ``op_sin`` está anulada
        self.assertEqual(self._claves(con_rechazos="true"), con)
        self.assertEqual(self._claves(con_rechazos="false"), set(self.i) - con)
        # Reinspeccionada sin rechazos: la anulada conserva los suyos.
        self.i["otra"] = self._crear_inspeccion(self.r["op_sin"], 8, "aprobada", self.ana, ((5, 0), (5, 0)))
        self.assertEqual(self._claves(con_rechazos="true"), con)
        self.assertIn("otra", self._claves(con_rechazos="false"))

    def test_los_filtros_se_combinan(self):
        self.assertEqual(
            self._claves(tipo_origen="OP", con_pedido="true", inspector=self.ana.pk, con_rechazos="false",
                         search="SM-1017", fecha_desde="2026-03-05"),
            {"op_con_sm"},
        )
        self.assertEqual(self._claves(estado="aprobada", con_rechazos="true"), {"oc"})

    def test_parametros_vacios_cuentan_como_ausentes(self):
        nombres = ("fecha_desde", "fecha_hasta", "pedido", "con_pedido", "tipo_origen", "proveedor",
                   "con_proveedor", "inspector", "estado", "con_rechazos", "devolucion_pendiente", "search")
        vacios = {n: "" for n in nombres}
        self.assertEqual(self._claves(**vacios), set(self.i))
        self.assertEqual(self._opciones(**vacios), self._opciones())

    def test_id_inexistente_o_de_otra_empresa_no_trae_filas(self):
        casos = {
            "pedido": self.pedido_ajeno.pk, "proveedor": self.b["proveedor"].pk, "inspector": self.ajeno.pk,
        }
        for nombre, ajeno in casos.items():
            for valor in (ajeno, 2**63 - 1):
                with self.subTest(parametro=nombre, valor=valor):
                    self.assertEqual(self._filas(**{nombre: valor}), [])

    def test_pedido_de_otra_empresa_ligado_por_error(self):
        # Ni el filtro, ni la búsqueda, ni las opciones usan pedidos de otra empresa.
        self.oc_sin.pedidos.add(self.pedido_ajeno)
        self.assertEqual(self._filas(pedido=self.pedido_ajeno.pk), [])
        self.assertEqual(self._filas(search="PED-AJENO"), [])
        self.assertNotIn("PED-AJENO", [p["folio"] for p in self._opciones()["pedidos"]])
        # Tampoco cuenta como ligado, sea del M2M o el principal; con otro propio, sí.
        sin_pedido = {"oc_sin", "op_sin"}
        type(self.op_sin).objects.filter(pk=self.op_sin.pk).update(pedido=self.pedido_ajeno)
        self.oc_m2m.pedidos.add(self.pedido_ajeno)
        self.assertEqual(self._claves(con_pedido="false"), sin_pedido)
        self.assertEqual(self._claves(con_pedido="true"), set(self.i) - sin_pedido)
        # La fila no cambia: lo sigue mostrando.
        fila = next(f for f in self._filas() if f["id"] == self.i["oc_sin"].pk)
        self.assertEqual(fila["pedidos"], [{"id": self.pedido_ajeno.pk, "folio": "PED-AJENO"}])

    def test_proveedor_con_historial_que_pasa_a_otra_empresa(self):
        pk, filtro = self.otro_proveedor.pk, {"proveedor": self.otro_proveedor.pk}
        proveedores = type(self.otro_proveedor).objects.filter(pk=pk)
        # Sin empresa sigue contando; de otra empresa, no.
        for empresa, filas in ((None, {"sm_ob"}), (self.b["empresa"], set())):
            with self.subTest(empresa=empresa):
                proveedores.update(empresa=empresa)
                self.assertEqual(self._claves(**filtro), filas)
                ids = {p["id"] for p in self._opciones()["proveedores"]}
                self.assertEqual(ids, {self.a["proveedor"].pk} | ({pk} if filas else set()))
        self.assertEqual(self._claves(), set(self.i))  # sin el filtro, la fila sigue

    def test_inspector_con_historial_que_pasa_a_otra_empresa(self):
        Empleado.objects.filter(pk=self.beto.pk).update(empresa=self.b["empresa"])
        self.assertEqual(self._filas(inspector=self.beto.pk), [])
        self.assertEqual([i["id"] for i in self._opciones()["inspectores"]], [self.ana.pk])
        self.assertEqual(self._claves(), set(self.i))
        # Tampoco lo trae la empresa nueva: sus inspecciones son de la otra.
        self.assertEqual(self._filas(self.b["usuario"], inspector=self.beto.pk), [])

    def test_parametros_invalidos_son_400_con_un_mensaje(self):
        casos = [(n, v) for n in ("pedido", "proveedor", "inspector") for v in ("x", "0", "-1", "1.5", "1,2", "9" * 25)]
        casos += [(n, v) for n in ("con_pedido", "con_proveedor", "con_rechazos") for v in ("tal-vez", "2", "si")]
        casos += [(n, v) for n in ("fecha_desde", "fecha_hasta") for v in (
            "ayer", "2026-13-01", "2026-02-30", "20260301", "2026-3-1", "2026-W10-1", "٢٠٢٦-٠٣-٠١",
        )]
        casos += [("tipo_origen", v) for v in ("XX", "oc", "OC,OP")]
        casos += [("estado", v) for v in ("liberado", "Aprobada", "aprobada,anulada")]
        client, sin_empresa = self._client(), self._client(self._sin_empresa())
        for nombre, valor in casos:
            for url in (self.URL, self.FILTROS_URL, self.RESUMEN_URL):
                with self.subTest(parametro=nombre, valor=valor, url=url):
                    resp = client.get(url, {nombre: valor})
                    self.assertEqual(resp.status_code, 400)
                    self.assertEqual(list(resp.json()), [nombre])
                    # Un mensaje en lista, la forma de DRF (#1627).
                    self.assertIsInstance(resp.json()[nombre], list)
                    self.assertEqual(len(resp.json()[nombre]), 1)
                    self.assertEqual(sin_empresa.get(url, {nombre: valor}).status_code, 200)
        for url in (self.URL, self.FILTROS_URL, self.RESUMEN_URL):
            resp = client.get(url, {"fecha_desde": "2026-03-02", "fecha_hasta": "2026-03-01"})
            self.assertEqual((resp.status_code, list(resp.json())), (400, ["fecha_desde"]))

    # --- ordering --------------------------------------------------------------

    def _folios_alfanumericos(self):
        """Solo letras mayúsculas y dígitos: el orden no depende de la collation."""
        from produccion.models import OrdenProduccion, SalidaMaquila
        from ventas.models import Pedido

        for modelo, campo in ((Recepcion, "folio"), (OrdenCompra, "folio"), (OrdenProduccion, "folio_op"),
                              (SalidaMaquila, "folio"), (Pedido, "folio")):
            for pk, folio in modelo.objects.values_list("pk", campo):
                limpio = "".join(c for c in folio or "" if c.isalnum()).upper()
                modelo.objects.filter(pk=pk).update(**{campo: limpio or None})

    @staticmethod
    def _valor(fila, orden):
        if orden == "piezas_aprobadas" and fila["estado"] == "anulada":
            return Decimal(0)
        if orden.startswith("piezas_"):
            campo = {"piezas_aprobadas": "cantidad_aprobada", "piezas_rechazadas": "cantidad_rechazada"}[orden]
            return sum((Decimal(d[campo]) for d in fila["detalles"]), Decimal(0))
        return fila[orden]

    def test_cada_orden_nuevo_es_el_de_la_fila_y_estable_entre_paginas(self):
        self._folios_alfanumericos()
        filas = self._filas()
        for orden in self.ORDENES_NUEVOS:
            for signo in ("", "-"):
                with self.subTest(ordering=f"{signo}{orden}"):
                    # Nulos al final en ambas direcciones; el ``id`` sigue la dirección.
                    con = [f for f in filas if self._valor(f, orden) is not None]
                    sin = [f for f in filas if self._valor(f, orden) is None]
                    esperado = [
                        *sorted(con, key=lambda f: (self._valor(f, orden), f["id"]), reverse=bool(signo)),
                        *sorted(sin, key=lambda f: f["id"], reverse=bool(signo)),
                    ]
                    client, obtenido = self._client(), []
                    for offset in (0, 3, 6):
                        pagina = client.get(
                            self.URL, {"ordering": f"{signo}{orden}", "limit": 3, "offset": offset}).json()
                        self.assertEqual(pagina["count"], len(filas))
                        obtenido += pagina["results"]
                    self.assertEqual([f["id"] for f in obtenido], [f["id"] for f in esperado])

    def test_los_ordenes_de_antes_no_cambian(self):
        filas = self._filas()
        for orden, campo in (("id", "id"), ("fecha", "fecha"), ("estado", "estado")):
            for signo in ("", "-"):
                esperado = sorted(filas, key=lambda f: (f[campo], f["id"]), reverse=bool(signo))
                self.assertEqual(
                    [f["id"] for f in self._filas(ordering=f"{signo}{orden}")], [f["id"] for f in esperado])
        self.assertEqual(self._filas(ordering="-recepcion__folio"), self._filas(ordering="-recepcion_folio"))

    def test_pedido_folio_es_el_primer_pedido_visible(self):
        self._folios_alfanumericos()
        por_id = {i.pk: clave for clave, i in self.i.items()}
        # El M2M de ``oc_m2m`` no tiene principal: cuenta su primer pedido.
        self.oc_m2m.pedidos.add(self.pedidos["sin_recepcion"])
        self.pedidos["solo_m2m"].folio, self.pedidos["sin_recepcion"].folio = "ZZZ", "AAA"
        # El principal de ``oc`` no tiene folio: va al final, sin tomar el del segundo.
        self.pedidos["principal"].folio = None
        for clave in ("solo_m2m", "sin_recepcion", "principal"):
            self.pedidos[clave].save(update_fields=["folio"])
        orden = [por_id[f["id"]] for f in self._filas(ordering="pedido_folio")]
        self.assertEqual(orden[4:], ["oc_m2m", "oc", "oc_sin", "op_sin"])

    def test_pedido_folio_de_una_op_sin_principal(self):
        from produccion.models import OrdenProduccion, OrdenProduccionPedido

        self._folios_alfanumericos()
        OrdenProduccionPedido.objects.filter(op=self.op_sin).delete()
        OrdenProduccionPedido.objects.create(op=self.op_sin, pedido=self.pedidos["sin_recepcion"])
        OrdenProduccion.objects.filter(pk=self.op_sin.pk).update(pedido=None)
        type(self.pedidos["ob"]).objects.filter(pk=self.pedidos["sin_recepcion"].pk).update(folio="AAA")
        primera = self._filas(ordering="pedido_folio")[0]
        self.assertEqual((primera["id"], primera["pedido_folio"]), (self.i["op_sin"].pk, "AAA"))

    def test_origen_folio_sin_folio_no_toma_el_de_otro_documento(self):
        self._folios_alfanumericos()
        Recepcion.objects.filter(pk=self.r["oc"].pk).update(op=self.op)
        OrdenCompra.objects.filter(pk=self.oc.pk).update(folio=None)
        for signo in ("", "-"):
            ultima = self._filas(ordering=f"{signo}origen_folio")[-1]
            self.assertEqual((ultima["id"], ultima["origen_folio"]), (self.i["oc"].pk, None))

    # --- filtros/ --------------------------------------------------------------

    def test_filtros_sin_parametros(self):
        data = self._opciones()
        self.assertEqual(set(data), {"pedidos", "tipos_origen", "proveedores", "estados", "inspectores"})
        filas = self._filas()
        self.assertEqual(
            sorted((p["id"], p["folio"]) for p in data["pedidos"]),
            sorted({(p["id"], p["folio"]) for f in filas for p in f["pedidos"]}),
        )
        self.assertEqual([p["folio"] for p in data["pedidos"]], sorted(p["folio"] for p in data["pedidos"]))
        self.assertEqual(data["tipos_origen"], ["OC", "OP", "SM"])
        self.assertEqual(data["proveedores"], [
            {"id": self.a["proveedor"].pk, "nombre": "Proveedor acme-cx"},
            {"id": self.otro_proveedor.pk, "nombre": "Zeta textiles"},
        ])
        self.assertEqual(data["estados"], ["pendiente", "aprobada", "rechazada", "aprobada_condicion", "anulada"])
        # Con el dado de baja; sin quien solo tiene una inspección de recepción inactiva.
        self.assertEqual(data["inspectores"], [
            {"id": self.ana.pk, "nombre": "Ana Lopez", "numero_empleado": "EMP-1017"},
            {"id": self.beto.pk, "nombre": "Beto Ruiz", "numero_empleado": "E1018"},
        ])

    def test_filtros_solo_trae_los_valores_presentes(self):
        self.assertEqual(self._opciones(search="RC-1017-oc_m2m"), {
            "pedidos": [{"id": self.pedidos["solo_m2m"].pk, "folio": "PED-SOLO_M2M"}],
            "tipos_origen": ["OC"],
            "proveedores": [{"id": self.a["proveedor"].pk, "nombre": "Proveedor acme-cx"}],
            "estados": ["rechazada"],
            "inspectores": [{"id": self.ana.pk, "nombre": "Ana Lopez", "numero_empleado": "EMP-1017"}],
        })

    def test_filtros_pedido_sin_folio_va_al_final(self):
        self.pedidos["ob"].folio = None
        self.pedidos["ob"].save(update_fields=["folio"])
        self.assertEqual(self._opciones()["pedidos"][-1], {"id": self.pedidos["ob"].pk, "folio": None})

    def test_filtros_cada_lista_ignora_solo_su_propio_filtro(self):
        """Cada lista es la de las filas con los demás filtros y ``search``."""
        propios = {
            "pedidos": ("pedido", "con_pedido"), "tipos_origen": ("tipo_origen",),
            "proveedores": ("proveedor", "con_proveedor"), "estados": ("estado",), "inspectores": ("inspector",),
        }
        valores = {
            "pedidos": lambda f: {p["id"] for p in f["pedidos"]},
            "tipos_origen": lambda f: {f["tipo_origen"]},
            "proveedores": lambda f: {self.r[claves[f["id"]]].proveedor_id} - {None},
            "estados": lambda f: {f["estado"]},
            "inspectores": lambda f: {f["inspector"]},
        }
        claves = {i.pk: clave for clave, i in self.i.items()}
        combinaciones = (
            {"pedido": self.pedidos["op_extra"].pk}, {"con_pedido": "false"},
            {"pedido": self.pedidos["op_extra"].pk, "con_pedido": "false"},
            {"tipo_origen": "SM"}, {"proveedor": self.otro_proveedor.pk}, {"con_proveedor": "false"},
            {"proveedor": self.otro_proveedor.pk, "con_proveedor": "false"},
            {"estado": "anulada"}, {"inspector": self.beto.pk}, {"con_rechazos": "true"},
            {"fecha_desde": "2026-03-03", "fecha_hasta": "2026-03-05"},
            {"tipo_origen": "OP", "inspector": self.ana.pk, "estado": "aprobada", "search": "PED-"},
            {"con_proveedor": "true", "tipo_origen": "OC", "con_rechazos": "true", "inspector": self.ana.pk},
        )
        for params in combinaciones:
            data = self._opciones(**params)
            for lista, propio in propios.items():
                with self.subTest(params=params, lista=lista):
                    filas = self._filas(**{k: v for k, v in params.items() if k not in propio})
                    esperado = set().union(*(valores[lista](f) for f in filas))
                    obtenido = [o["id"] if isinstance(o, dict) else o for o in data[lista]]
                    self.assertEqual(len(obtenido), len(set(obtenido)))
                    self.assertEqual(set(obtenido), esperado)

    def test_filtros_y_resumen_ignoran_paginacion_y_orden(self):
        client = self._client()
        for params in ({"limit": "1", "offset": "5", "ordering": "-piezas_aprobadas"},
                       {"limit": "0", "offset": "x", "ordering": "nada"}):
            self.assertEqual(self._opciones(**params), self._opciones())
            data = client.get(self.RESUMEN_URL, params).json()
            self.assertIsNotNone(data.pop("generado_en"))
            self.assertEqual(data, {"inspeccionadas": len(self.i)})  # con la anulada

    # --- permisos y alcance ----------------------------------------------------

    def _sin_empresa(self):
        return self._usuario("su-sin", empresa=None, is_superuser=True)

    def test_permisos_de_filtros_y_resumen(self):
        casos = (
            (self._usuario("sin"), 403),
            (self._usuario("solo-c", "C-WMS-RECEPCIONES"), 403),
            (self._usuario("con-r", "R-WMS-RECEPCIONES"), 200),
            (self._usuario("admin", is_admin_empresa=True), 200),
            (self._usuario("super", is_superuser=True), 200),
        )
        for url in (self.FILTROS_URL, self.RESUMEN_URL):
            for usuario, estatus in casos:
                with self.subTest(url=url, usuario=usuario.username):
                    self.assertEqual(self._client(usuario).get(url).status_code, estatus)
            self.assertIn(APIClient().get(url).status_code, (401, 403))

    def test_aislamiento_entre_empresas(self):
        superusuario = self._usuario("su-b", empresa=self.b["empresa"], is_superuser=True)
        for user in (self.b["usuario"], superusuario):
            for params in ({}, {"search": "PED-"}, {"search": "dora"}, {"pedido": self.pedido_ajeno.pk},
                           {"con_pedido": "true"}, {"con_rechazos": "true"}, {"inspector": self.ajeno.pk}):
                with self.subTest(user=user.email, params=params):
                    self.assertEqual([f["id"] for f in self._filas(user, **params)], [self.de_ajena.pk])
            self.assertEqual(self._filas(user, pedido=self.pedidos["principal"].pk), [])
            self.assertEqual(self._opciones(user), {
                "pedidos": [{"id": self.pedido_ajeno.pk, "folio": "PED-AJENO"}],
                "tipos_origen": ["OC"],
                "proveedores": [{"id": self.b["proveedor"].pk, "nombre": "Proveedor globex-cx"}],
                "estados": ["aprobada"],
                "inspectores": [{"id": self.ajeno.pk, "nombre": "Dora Vega", "numero_empleado": "E1018B"}],
            })

    def test_sin_empresa_todo_vacio(self):
        user = self._sin_empresa()
        self.assertEqual(self._filas(user), [])
        self.assertEqual(self._opciones(user), {
            "pedidos": [], "tipos_origen": [], "proveedores": [], "estados": [], "inspectores": [],
        })

    # --- consultas -------------------------------------------------------------

    def test_consultas_no_crecen_con_las_filas(self):
        todos = {
            "search": "PED-", "pedido": self.pedidos["segundo"].pk, "con_pedido": "true", "con_proveedor": "true",
            "tipo_origen": "OC", "con_rechazos": "true", "inspector": self.ana.pk, "estado": "aprobada",
        }
        peticiones = [
            (self.URL, {}), (self.URL, {"limit": 100}), (self.URL, {"limit": 100, **todos}),
            *((self.URL, {"limit": 100, "ordering": orden}) for orden in self.ORDENES_NUEVOS),
            (self.FILTROS_URL, {}), (self.FILTROS_URL, todos), (self.RESUMEN_URL, {}), (self.RESUMEN_URL, todos),
        ]
        usuario = self._usuario("consultas", is_admin_empresa=True)  # sin la consulta del permiso

        def medir():
            client, total = self._client(usuario), []
            for url, params in peticiones:
                with CaptureQueriesContext(connection) as ctx:
                    self.assertEqual(client.get(url, params).status_code, 200)
                total.append(len(ctx))
            return total

        medir()  # deja ``user.empresa`` en caché
        antes = medir()
        for n in range(6):
            oc = self._crear_oc("a", f"OC-1018-N{n}", pedido=self.pedidos["principal"])
            oc.pedidos.add(self.pedidos["principal"], self.pedidos["segundo"])
            recepcion = self._crear_recepcion("a", f"nueva_{n}", Recepcion.EstatusRecepcion.CERRADA, orden_compra=oc)
            self._crear_inspeccion(recepcion, 9, "aprobada", self.ana, ((4, 1), (5, 0)))
        self.assertEqual(medir(), antes)
        # Ningún orden agrega viajes; los filtros tampoco (con solo OC no se lee la tabla de las OP).
        self.assertEqual(set(antes[3:10]), {antes[1]})
        self.assertLessEqual(antes[2], antes[1])
        self.assertEqual(antes[10:], [5, 5, 1, 1])

    def test_filtros_con_busqueda_larga_busca_una_sola_vez(self):
        client = self._client(self._usuario("larga", is_admin_empresa=True))
        client.get(self.FILTROS_URL)  # deja ``user.empresa`` en caché
        # Mismas filas con 3 palabras que con 4: las opciones y sus filtros no cambian.
        for extra in ({}, {"tipo_origen": "OC", "inspector": self.ana.pk}, {"con_pedido": "false"},
                      {"devolucion_pendiente": "false"}):
            respuestas = []
            for search, consultas in (("PED- RC- 1017", 5), ("PED- RC- 1017 C", 6)):
                with self.subTest(search=search, extra=extra):
                    with CaptureQueriesContext(connection) as ctx:
                        respuestas.append(client.get(self.FILTROS_URL, {"search": search, **extra}).json())
                    self.assertEqual(len(ctx), consultas)
            self.assertEqual(respuestas[0], respuestas[1])
        self.assertTrue(respuestas[0]["pedidos"])
        self.assertEqual(self._opciones(search="a b c zzz"), {
            "pedidos": [], "tipos_origen": [], "proveedores": [], "estados": [], "inspectores": [],
        })


class OnboardingRecepcionesEC987Tests(TestCase):
    """EC-987: onboarding de recepciones y de encuadres RFID (comparten la respuesta)."""

    URLS = (RECEPCION_ONBOARDING_URL, "/api/v1/compras/recepcion-rfid-encuadres/onboarding/")

    setUpTestData = RecepcionOnboardingRenglonesTests.__dict__["setUpTestData"]

    def setUp(self):
        self.usuario.sucursales.add(self.sucursal)
        self.client = APIClient()
        self.client.force_authenticate(user=self.usuario)

    def _get(self, url=RECEPCION_ONBOARDING_URL, **params):
        resp = self.client.get(url, params)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    # ── almacen_id ────────────────────────────────────────────────────
    def test_almacen_id_invalido_es_400(self):
        for url in self.URLS:
            for valor in ("abc", "1.5", "0", "-1"):
                with self.subTest(url=url, valor=valor):
                    resp = self.client.get(url, {"almacen_id": valor})
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertEqual(resp.json(), {"almacen_id": ["Debe ser un id numérico mayor a 0."]})
            with self.subTest(url=url, caso="vacío"):
                self.assertEqual(self._get(url, almacen_id="")["catalogos"]["ubicaciones"], [])

    # ── helpers de OP ─────────────────────────────────────────────────
    def _op(self, folio, *cantidades, activo=True, **campos):
        """OP recibible con un renglón por cantidad. Regresa ``(op, [renglones])``."""
        from produccion.models import OrdenProduccion, OrdenProduccionDetalle

        op = OrdenProduccion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, folio_op=folio, **campos,
        )
        return op, [
            OrdenProduccionDetalle.objects.create(
                op=op, cantidad=cantidad, producto_variante=self.op_detalle.producto_variante,
                unidad=self.op_detalle.unidad, bom=self.op_detalle.bom, activo=activo,
            )
            for cantidad in cantidades
        ]

    def _recibir(self, renglon, cantidad, estatus=Recepcion.EstatusRecepcion.RECIBIDA, **campos):
        self.folios = getattr(self, "folios", 0) + 1
        recepcion = Recepcion.objects.create(
            tipo_origen="OP", op=renglon.op, empresa=self.empresa, sucursal=self.sucursal,
            almacen=self.almacen, usuario=self.usuario, folio=f"RC-987-{self.folios}",
            fecha_recepcion=timezone.now(), estatus=estatus, **campos,
        )
        return RecepcionDetalle.objects.create(
            recepcion=recepcion, producto=renglon.producto_variante.producto,
            orden_produccion_detalle=renglon, cantidad_recibida=cantidad,
        )

    def _rechazar(self, recibido, cantidad, estado="rechazada"):
        if not hasattr(self, "inspector"):
            departamento = Departamento.objects.create(
                empresa=self.empresa, sucursal=self.sucursal, codigo="CAL", nombre="Calidad",
            )
            self.inspector = Empleado.objects.create(
                empresa=self.empresa, sucursal=self.sucursal, departamento=departamento,
                puesto=Puesto.objects.create(empresa=self.empresa, nombre="Inspector"),
                numero_empleado="EMP-987", nombre="Ana", apellido_paterno="Lopez",
                fecha_ingreso=timezone.localdate(),
            )
        inspeccion = CalidadInspeccion.objects.create(
            recepcion=recibido.recepcion, inspector=self.inspector, fecha=timezone.localdate(), estado=estado,
        )
        CalidadInspeccionDetalle.objects.create(
            calidad_inspeccion=inspeccion, recepcion_detalle=recibido,
            cantidad_inspeccionada=recibido.cantidad_recibida,
            cantidad_aprobada=recibido.cantidad_recibida - cantidad, cantidad_rechazada=cantidad,
            resultado="rechazo", motivo_rechazo="x",
        )

    def _sm(self, folio, *renglones, **campos):
        """SM de OP con ``(renglón, cantidad)``."""
        from produccion.models import SalidaMaquila, SalidaMaquilaDetalle

        maquilero = Proveedor.objects.filter(empresa=self.empresa).first()
        sm = SalidaMaquila.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, op=renglones[0][0].op, centro_confeccion=maquilero,
            folio=folio, fecha_envio=timezone.localdate(), total_piezas=sum(c for _, c in renglones), **campos,
        )
        for renglon, cantidad in renglones:
            SalidaMaquilaDetalle.objects.create(
                salida=sm, op_detalle=renglon, descripcion="Costura", cantidad=cantidad,
            )
        return sm

    def _op_recibida(self, folio, **campos):
        op, (renglon,) = self._op(folio, 1, **campos)
        self._recibir(renglon, 1)
        return op

    def _ids(self, datos, lista="ordenes_produccion"):
        return [fila["id"] for fila in datos["busqueda"][lista]]

    # ── OP por recibir ────────────────────────────────────────────────
    def test_que_op_se_ofrecen(self):
        """El filtro en SQL, caso por caso, y contra los renglones que trae la respuesta."""
        cancelada = Recepcion.EstatusRecepcion.CANCELADA
        casos = {"sin recibir": (self._op("SIN", 5)[0], True)}

        op, (a, _) = self._op("PARCIAL", 5, 5)
        self._recibir(a, 5)
        casos["falta un renglón"] = (op, True)

        op, (a, b) = self._op("COMPLETA", 5, 5)
        self._recibir(a, 2)
        self._recibir(a, 3)
        self._recibir(b, 5)
        casos["completa en varias recepciones"] = (op, False)

        op, (a, _) = self._op("DE-MAS", 5, 5)
        self._recibir(a, 10)
        casos["de más en un renglón no cubre al otro"] = (op, True)

        op, (a,) = self._op("RECHAZO", 5)
        self._rechazar(self._recibir(a, 5), 1)
        casos["lo rechazado vuelve a estar pendiente"] = (op, True)

        op, (a,) = self._op("RECHAZO-ANULADO", 5)
        self._rechazar(self._recibir(a, 5), 1, estado=CalidadInspeccion.ESTADO_ANULADA)
        casos["inspección anulada"] = (op, False)

        op, (a,) = self._op("REC-CANCELADA", 5)
        self._rechazar(self._recibir(a, 5, estatus=cancelada), 5)
        casos["recepción cancelada"] = (op, True)

        op, (a,) = self._op("CANCELADA-Y-OTRA", 5)
        # Lo rechazado en la cancelada tampoco cuenta.
        self._rechazar(self._recibir(a, 5, estatus=cancelada), 5)
        self._recibir(a, 5)
        casos["recepción cancelada y otra completa"] = (op, False)

        op, (a,) = self._op("REC-INACTIVA", 5)
        self._recibir(a, 5, activo=False)
        casos["recepción inactiva"] = (op, True)

        casos["sin renglones"] = (self._op("VACIA")[0], False)
        casos["renglón inactivo"] = (self._op("R-INACTIVO", 5, activo=False)[0], False)
        casos["renglón en 0"] = (self._op("CERO", 0)[0], False)

        op, (a,) = self._op("TODO-EN-SM", 5)
        self._sm("SM-1", (a, 5))
        casos["todo en maquila"] = (op, True)

        op, (a,) = self._op("SM-PARCIAL", 5)
        self._recibir(a, 2, salida_maquila=self._sm("SM-2", (a, 5)))
        casos["SM recibida en parte"] = (op, True)

        op, (a,) = self._op("SM-COMPLETA", 5)
        self._recibir(a, 5, salida_maquila=self._sm("SM-3", (a, 5)))
        casos["SM recibida completa"] = (op, False)

        op, (a,) = self._op("SM-SOBRE-RECIBIDA", 5)
        self._recibir(a, 5)
        self._sm("SM-4", (a, 2))
        casos["recibida pero con piezas en otra SM"] = (op, True)

        for nombre, campos in (("cancelada", {"estatus": "CANCELADA"}), ("inactiva", {"activo": False})):
            op, (a,) = self._op(f"SM-{nombre}", 5)
            self._recibir(a, 5)
            self._sm(f"SM-{nombre}", (a, 2), **campos)
            casos[f"recibida con una SM {nombre}"] = (op, False)

        for url in self.URLS:
            datos = self._get(url)
            ofrecidas = self._ids(datos)
            for nombre, (op, se_ofrece) in casos.items():
                with self.subTest(url=url, caso=nombre):
                    self.assertEqual(op.pk in ofrecidas, se_ofrece)
            for fila in datos["busqueda"]["ordenes_produccion"]:
                with self.subTest(url=url, op=fila["folio"]):
                    self.assertTrue(any(
                        Decimal(r["cantidad_pendiente"]) > 0 or r["salidas_maquila"] for r in fila["detalle"]
                    ))
            # Las mismas OP en la vista ligera, que no trae renglones.
            self.assertEqual(self._ids(self._get(url, vista="lista")), ofrecidas)

    def test_las_op_se_filtran_antes_del_tope(self):
        manana = timezone.now() + timedelta(days=1)
        for n in range(3):
            self._op_recibida(f"RECIBIDA-{n}", fecha_inicio=manana)
        with mock.patch("compras.api.views.TOPE_ORDENES_ONBOARDING", 2):
            for url in self.URLS:
                for params in ({}, {"vista": "lista"}, {"q": "894"}):
                    with self.subTest(url=url, params=params):
                        datos = self._get(url, **params)
                        self.assertEqual(self._ids(datos), [self.op.pk])
                        self.assertIs(datos["busqueda"]["ordenes_produccion_truncado"], False)

    def test_q_busca_op_sin_repetir_ni_perder_ninguna(self):
        """Varios renglones que coinciden no repiten la OP ni ocupan lugar en el tope, y
        cada campo encuentra la suya sin distinguir mayúsculas."""
        from catalogo.models import Talla, VarianteProductoProduccion
        from produccion.models import OrdenProduccionDetalle
        from terceros.models import Cliente
        from ventas.models import Pedido

        def variante(nombre, sku):
            producto = Producto.objects.create(tipo=_tipo_producto(), empresa=self.empresa, nombre=nombre)
            return ProductoVariante.objects.create(
                producto=producto, empresa=self.empresa, color=self.op_detalle.producto_variante.color,
                talla=Talla.objects.create(nombre=f"T-{sku}"), sku=sku, precio_base="1",
            )

        def cambiar(renglon, **campos):
            OrdenProduccionDetalle.objects.filter(pk=renglon.pk).update(**campos)

        # Tres renglones de cada OP coinciden con "chaleco" (nombre) y con "chq" (SKU).
        chaleco = variante("Chaleco Táctico", "CHQ-1")
        ops = []
        for n in range(3):
            op, renglones = self._op(f"VARIOS-{n}", 2, 2, 2)
            for renglon in renglones:
                cambiar(renglon, producto_variante=chaleco)
            ops.append(op.pk)
        # Sólo coincide el último renglón; el otro es de otro producto.
        mixta, (_, ultimo) = self._op("MIXTA", 2, 2)
        cambiar(ultimo, producto_variante=chaleco)
        # Sólo coincide un renglón inactivo (la búsqueda no mira ``activo``); lo pendiente es el otro.
        inactiva, (_, baja) = self._op("CON-BAJA", 2, 2)
        cambiar(baja, producto_variante=chaleco, activo=False)
        muestra, (renglon,) = self._op("MUESTRA", 2)
        cambiar(renglon, producto_variante=None, variante_produccion=VarianteProductoProduccion.objects.create(
            empresa=self.empresa, nombre="Bata especial", sku="MZ-77",
        ))
        # Coincide, pero no tiene nada por recibir.
        recibida, (renglon,) = self._op("RECIBIDA-Q", 2)
        cambiar(renglon, producto_variante=chaleco)
        self._recibir(renglon, 2)
        pedido = Pedido.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, folio="PED-XYZ", estatus=3,
            cliente=Cliente.objects.create(empresa=self.empresa, nombre="Cliente"),
            moneda=Moneda.objects.get(codigo_iso="MXN"), persona_pagos="Pagos", correo_facturas="p@ec987.test",
            telefono_pagos="8100000000", forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        con_pedido = self._op("CON-PEDIDO", 2, pedido=pedido)[0]

        con_chaleco = sorted([*ops, mixta.pk, inactiva.pk])
        casos = {
            "chaleco TÁC": con_chaleco, "chq-1": con_chaleco,
            "bata ESP": [muestra.pk], "mz-7": [muestra.pk],
            "ped-xy": [con_pedido.pk], "mixt": [mixta.pk], "varios-": sorted(ops),
            "nada-de-esto": [],
        }
        for url in self.URLS:
            for params in ({}, {"vista": "lista"}):
                for q, esperadas in casos.items():
                    with self.subTest(url=url, q=q, **params):
                        datos = self._get(url, q=q, **params)
                        self.assertEqual(sorted(self._ids(datos)), esperadas)  # lista: ve repetidas
                        self.assertIs(datos["busqueda"]["ordenes_produccion_truncado"], False)
                # 5 OP con 11 renglones que coinciden: el tope cuenta OP, no renglones.
                for tope, truncado in ((5, False), (4, True)):
                    with (
                        self.subTest(url=url, tope=tope, **params),
                        mock.patch("compras.api.views.TOPE_ORDENES_ONBOARDING", tope),
                    ):
                        datos = self._get(url, q="chaleco", **params)
                        self.assertEqual(len(set(self._ids(datos))), tope)
                        self.assertEqual(len(self._ids(datos)), tope)
                        self.assertIs(datos["busqueda"]["ordenes_produccion_truncado"], truncado)

    def test_op_completada_entre_el_filtro_y_los_renglones_no_sale(self):
        """Otra recepción la completa después del filtro en SQL y antes de leer sus
        cantidades: la vista completa la descarta con los renglones que ya cargó."""
        from compras.api import views

        op, (renglon,) = self._op("CARRERA", 5)
        otra, (renglon_otra,) = self._op("CARRERA-SM", 5)
        self._recibir(renglon_otra, 5)
        self._sm("SM-CARRERA", (renglon_otra, 2))  # sin pendiente directo, pero con SM: se queda
        recortar = views.recortar

        def recortar_y_completar(qs, tope):
            filas = recortar(qs, tope)
            if qs.model is type(op):
                self.assertIn(op, filas[0])
                self._recibir(renglon, 5)
            return filas

        for url in self.URLS:
            with self.subTest(url=url), mock.patch.object(views, "recortar", recortar_y_completar):
                sid = transaction.savepoint()
                with CaptureQueriesContext(connection) as ctx:
                    ids = self._ids(self._get(url))
                self.assertNotIn(op.pk, ids)
                self.assertTrue({self.op.pk, otra.pk} <= set(ids))
                # Ni una consulta más por OP descartada.
                renglones = [q for q in ctx if 'FROM "ordenes_produccion_detalles"' in q["sql"].split("WHERE")[0]]
                self.assertEqual(len(renglones), 1)
                transaction.savepoint_rollback(sid)

    # ── avisos de recorte ─────────────────────────────────────────────
    def test_oc_sin_nada_por_recibir_no_ocupa_lugar(self):
        """#1540: las OC se filtran por pendiente antes del tope, como las OP."""
        vacia = OrdenCompra.objects.get(pk=self.oc.pk)
        vacia.pk, vacia.folio, vacia._state.adding = None, "OC-VACIA", True
        vacia.save()
        recibida = OrdenCompra.objects.get(pk=self.oc.pk)
        recibida.pk, recibida.folio, recibida._state.adding = None, "OC-CERO", True
        recibida.save()
        for renglon in OrdenCompraDetalle.objects.filter(orden_compra=self.oc):
            renglon.pk, renglon.orden_compra, renglon.cantidad, renglon._state.adding = None, recibida, 0, True
            renglon.save()
        with mock.patch("compras.api.views.TOPE_ORDENES_ONBOARDING", 1):
            busqueda = self._get()["busqueda"]
        self.assertEqual([oc["id"] for oc in busqueda["ordenes_compra"]], [self.oc.pk])
        self.assertIs(busqueda["ordenes_compra_truncado"], False)

    def test_truncado_solo_si_quedaron_filas_fuera(self):
        def banderas(**params):
            busqueda = self._get(**params)["busqueda"]
            return tuple(
                (len(busqueda[lista]), busqueda[f"{lista}_truncado"])
                for lista in ("ordenes_compra", "ordenes_produccion", "salidas_maquila")
            )

        self._sm("SM-A", (self.op_detalle, 1))
        with (
            mock.patch("compras.api.views.TOPE_ORDENES_ONBOARDING", 1),
            mock.patch("compras.api.views.TOPE_SM_ONBOARDING", 1),
        ):
            self.assertEqual(banderas(), ((1, False), (1, False), (1, False)))
            self._op("OTRA-OP", 1)
            # La OP de la SM viene aunque pase del tope (#1543).
            self.assertEqual(banderas(), ((1, False), (2, True), (1, False)))
            self._sm("SM-B", (self.op_detalle, 1))
            self.assertEqual(banderas(), ((1, False), (2, True), (1, True)))
            renglones = list(OrdenCompraDetalle.objects.filter(orden_compra=self.oc))
            otra = OrdenCompra.objects.get(pk=self.oc.pk)
            otra.pk, otra.folio, otra._state.adding = None, "OC-OTRA", True
            otra.save()
            for renglon in renglones:  # con algo por recibir (#1540)
                renglon.pk, renglon.orden_compra, renglon._state.adding = None, otra, True
                renglon.save()
            self.assertEqual(banderas(), ((1, True), (2, True), (1, True)))
            # ``q`` acota OC y OP antes del tope; las SM no tienen búsqueda.
            self.assertEqual(banderas(q="OTRA"), ((1, False), (2, False), (1, True)))
            # En la vista ligera no hay SM que recortar.
            self.assertEqual(banderas(vista="lista"), ((1, True), (1, True), (0, False)))

    # ── vista=lista ───────────────────────────────────────────────────
    def test_vista_lista_sin_detalle_ni_sm(self):
        self._sm("SM-A", (self.op_detalle, 1))
        for url in self.URLS:
            with self.subTest(url=url):
                completa, ligera = self._get(url), self._get(url, vista="lista")
                self.assertEqual(set(ligera), set(completa))
                self.assertEqual(ligera["catalogos"], completa["catalogos"])
                self.assertEqual(set(ligera["busqueda"]), set(completa["busqueda"]))
                self.assertEqual(len(completa["busqueda"]["salidas_maquila"]), 1)
                self.assertEqual(ligera["busqueda"]["salidas_maquila"], [])
                for lista in ("ordenes_compra", "ordenes_produccion"):
                    filas = completa["busqueda"][lista]
                    self.assertTrue(filas and all(fila.pop("detalle") for fila in filas))
                    self.assertEqual(ligera["busqueda"][lista], filas)

    def test_vista_desconocida_es_la_completa(self):
        for url in self.URLS:
            for vista in ("detalle", "LISTA", "x", ""):
                with self.subTest(url=url, vista=vista):
                    self.assertEqual(self._get(url, vista=vista), self._get(url))

    def test_vista_lista_conserva_permiso_y_alcance(self):
        sin_codigo = Usuario.objects.create(username="ec987-x", email="ec987-x@ec987.test", empresa=self.empresa)
        otra = Empresa.objects.create(codigo="ec987-o", razon_social="Otra SA")
        ajeno = Usuario.objects.create(
            username="ec987-y", email="ec987-y@ec987.test", empresa=otra, is_superuser=True,
        )
        for url in self.URLS:
            with self.subTest(url=url):
                self.client.force_authenticate(user=sin_codigo)
                self.assertEqual(self.client.get(url, {"vista": "lista"}).status_code, 403)
                self.client.force_authenticate(user=ajeno)
                datos = self._get(url, vista="lista")
                self.assertEqual((self._ids(datos), self._ids(datos, "ordenes_compra")), ([], []))

    def test_consultas_fijas_y_lo_que_ahorra_vista_lista(self):
        def consultas(url, **params):
            # Usuario recién leído: sin relaciones en caché.
            self.client.force_authenticate(user=Usuario.objects.get(pk=self.usuario.pk))
            with CaptureQueriesContext(connection) as ctx:
                self._get(url, **params)
            return len(ctx)

        self._sm("SM-A", (self.op_detalle, 1))
        for vuelta in range(2):
            for url in self.URLS:
                with self.subTest(url=url, vuelta=vuelta):
                    self.assertEqual((consultas(url), consultas(url, vista="lista")), (14, 6))
            for n in range(3):
                self._op(f"MAS-{vuelta}-{n}", 2, 3)
                self._op_recibida(f"REC-{vuelta}-{n}")

    # ── q con byte nulo (#1577) ───────────────────────────────────────
    def test_q_con_byte_nulo_es_400(self):
        for url in self.URLS:
            for params in ({}, {"vista": "lista"}):
                with self.subTest(url=url, **params):
                    resp = self.client.get(url, {"q": "a\x00b", **params})
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertEqual(resp.json(), {"q": ["No se permiten caracteres nulos."]})

    # ── una orden por id (#1578) ──────────────────────────────────────
    def test_orden_produccion_id_trae_solo_esa_op_y_sus_sm(self):
        otra, (renglon,) = self._op("OTRA-1578", 5)
        sm_otra = self._sm("SM-OTRA-1578", (renglon, 2))
        sm_propia = self._sm("SM-PROPIA-1578", (self.op_detalle, 1))
        for url in self.URLS:
            for op, sm in ((self.op, sm_propia), (otra, sm_otra)):
                with self.subTest(url=url, op=op.folio_op):
                    datos = self._get(url, orden_produccion_id=op.pk)
                    self.assertEqual(self._ids(datos), [op.pk])
                    self.assertTrue(datos["busqueda"]["ordenes_produccion"][0]["detalle"])
                    self.assertEqual(self._ids(datos, "salidas_maquila"), [sm.pk])
                    self.assertEqual(self._ids(datos, "ordenes_compra"), [])
                    ligera = self._get(url, orden_produccion_id=op.pk, vista="lista")
                    self.assertEqual(self._ids(ligera), [op.pk])
                    self.assertNotIn("detalle", ligera["busqueda"]["ordenes_produccion"][0])
                    self.assertEqual(ligera["busqueda"]["salidas_maquila"], [])

    def test_orden_compra_id_no_trae_op_ni_sm(self):
        self._sm("SM-1578", (self.op_detalle, 1))
        for url in self.URLS:
            with self.subTest(url=url):
                datos = self._get(url, orden_compra_id=self.oc.pk)
                self.assertEqual(self._ids(datos, "ordenes_compra"), [self.oc.pk])
                self.assertTrue(datos["busqueda"]["ordenes_compra"][0]["detalle"])
                for lista in ("ordenes_produccion", "salidas_maquila"):
                    self.assertEqual(datos["busqueda"][lista], [])
                    self.assertIs(datos["busqueda"][f"{lista}_truncado"], False)
                # Los dos: cada uno acota su lista.
                ambos = self._get(url, orden_compra_id=self.oc.pk, orden_produccion_id=self.op.pk)
                self.assertEqual(
                    (self._ids(ambos, "ordenes_compra"), self._ids(ambos), len(ambos["busqueda"]["salidas_maquila"])),
                    ([self.oc.pk], [self.op.pk], 1),
                )

    def test_orden_por_id_respeta_lo_recibible_y_el_alcance(self):
        recibida = self._op_recibida("RECIBIDA-1578")
        otra = Empresa.objects.create(codigo="ec1578-o", razon_social="Otra 1578 SA")
        ajeno = Usuario.objects.create(
            username="ec1578-y", email="ec1578-y@ec1578.test", empresa=otra, is_superuser=True,
        )
        for url in self.URLS:
            with self.subTest(url=url, caso="sin nada por recibir"):
                self.assertEqual(self._ids(self._get(url, orden_produccion_id=recibida.pk)), [])
            with self.subTest(url=url, caso="no existe"):
                self.assertEqual(self._ids(self._get(url, orden_produccion_id=999999999)), [])
            with self.subTest(url=url, caso="otra empresa"):
                self.client.force_authenticate(user=ajeno)
                datos = self._get(url, orden_produccion_id=self.op.pk, orden_compra_id=self.oc.pk)
                self.assertEqual((self._ids(datos), self._ids(datos, "ordenes_compra")), ([], []))
                self.client.force_authenticate(user=self.usuario)

    def test_orden_por_id_invalido_es_400(self):
        for url in self.URLS:
            for nombre in ("orden_compra_id", "orden_produccion_id"):
                for valor in ("x", "1.5", "0", "-1"):
                    with self.subTest(url=url, nombre=nombre, valor=valor):
                        resp = self.client.get(url, {nombre: valor})
                        self.assertEqual(resp.status_code, 400, resp.content)
                        self.assertEqual(list(resp.json()), [nombre])
                with self.subTest(url=url, nombre=nombre, caso="vacío"):
                    self.assertEqual(self._get(url, **{nombre: ""}), self._get(url))

    def test_consultas_con_orden_por_id(self):
        def consultas(url, **params):
            self.client.force_authenticate(user=Usuario.objects.get(pk=self.usuario.pk))
            with CaptureQueriesContext(connection) as ctx:
                self._get(url, **params)
            return len(ctx)

        self._sm("SM-1578", (self.op_detalle, 1))
        for url in self.URLS:
            with self.subTest(url=url):
                completa = consultas(url)
                self.assertLess(consultas(url, orden_compra_id=self.oc.pk), completa)
                self.assertLessEqual(consultas(url, orden_produccion_id=self.op.pk), completa)


class RecepcionVariasFacturasTests(TestCase):
    """``facturas_referencia``: varios folios de factura del proveedor en una recepción.
    Solo folios (no crea facturas en CxP). ``factura_referencia`` sigue funcionando."""

    setUpTestData = classmethod(RecepcionOnboardingAlmacenScopeTests.setUpTestData.__func__)
    URL = "/api/v1/compras/recepciones/"

    def _api(self):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        return client

    def _recibir(self, **cabecera):
        return self._api().post(RECEPCION_ONBOARDING_URL, {
            "recepcion": {"orden_compra": self.oc.pk, "almacen": self.almacen.pk, "serie_codigo": "RC", **cabecera},
            "detalle": [{"orden_compra_detalle": self.oc_detalle.pk, "cantidad_recibida": "1"}],
        }, format="json")

    def _id(self, resp):
        self.assertEqual(resp.status_code, 200, resp.content)  # el onboarding responde 200
        return resp.json()["recepcion"]["id"]

    def test_varios_folios_en_detalle_y_listado(self):
        from finanzas.models import FacturaProveedor

        pk = self._id(self._recibir(facturas_referencia=[" F-001 ", "F-002"]))
        detalle = self._api().get(f"{self.URL}{pk}/").json()
        self.assertEqual(detalle["facturas_referencia"], ["F-001", "F-002"])
        self.assertEqual(detalle["factura_referencia"], "F-001")
        fila = next(f for f in self._api().get(self.URL).json() if f["id"] == pk)
        self.assertEqual(fila["facturas_referencia"], ["F-001", "F-002"])
        self.assertFalse(FacturaProveedor.objects.exists())  # solo folios

    def test_repetidos_o_vacios_rechazan_sin_escribir(self):
        for folios in (["F-1", "f-1"], ["F-1", " "]):
            with self.subTest(folios=folios):
                resp = self._recibir(facturas_referencia=folios)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn("facturas_referencia", str(resp.content))
        self.assertFalse(Recepcion.objects.exists())

    def test_factura_referencia_sola_sigue_igual(self):
        pk = self._id(self._recibir(factura_referencia="F-UNA"))
        detalle = self._api().get(f"{self.URL}{pk}/").json()
        self.assertEqual((detalle["factura_referencia"], detalle["facturas_referencia"]), ("F-UNA", ["F-UNA"]))

    def test_listado_no_suma_consultas(self):
        self._id(self._recibir(facturas_referencia=["F-A"]))
        with CaptureQueriesContext(connection) as uno:
            self._api().get(self.URL)
        self._id(self._recibir(facturas_referencia=["F-B", "F-C"]))
        with CaptureQueriesContext(connection) as dos:
            self._api().get(self.URL)
        self.assertEqual(len(uno), len(dos))


class CalidadReversaMovimientoPropioTests(TestCase):
    """EC-1040: ``revertir/`` saca solo la ENTRADA que abonó su inspección
    (``CalidadInspeccion.movimiento_inventario``), nunca "la última ENTRADA de la
    recepción": esa podía ser la cancelación de una devolución (delta 0, sin
    ubicación) o la de una inspección anterior ya revertida.

    Hay una existencia sin ubicación con saldo de la misma variante (la "trampa"):
    con la regla vieja la reversa le restaba lo devuelto en silencio. Lo aprobado
    entra a la ubicación del renglón."""

    CALIDAD_URL = DevolucionProveedorContratoTests.CALIDAD_URL
    DEVOLUCIONES_URL = DevolucionProveedorContratoTests.URL
    TRAMPA = Decimal("50")

    @classmethod
    def setUpTestData(cls):
        DevolucionProveedorAltaYCancelacion1407Tests.setUpTestData.__func__(cls)
        a = cls.a
        cls.admin = Usuario.objects.create(
            username="admin@1040.test", email="admin@1040.test", empresa=a["empresa"],
            sucursal_default=a["sucursal"], is_admin_empresa=True,
        )
        cls.ubicacion = Ubicacion.objects.create(almacen=a["almacen"], pasillo="1040")

    def setUp(self):
        a = self.a
        self.oc = OrdenCompra.objects.create(
            empresa=a["empresa"], sucursal=a["sucursal"], proveedor=a["proveedor"], moneda=self.moneda,
            usuario=a["usuario"], fecha_oc=timezone.now().date(), estatus=OrdenCompra.EstatusOrdenCompra.AUTORIZADA,
        )
        linea = OrdenCompraDetalle.objects.create(
            orden_compra=self.oc, producto=a["producto"], sucursal=a["sucursal"], cantidad=10, precio=10, importe=100,
        )
        self.recepcion = Recepcion.objects.create(
            empresa=a["empresa"], sucursal=a["sucursal"], proveedor=a["proveedor"], almacen=a["almacen"],
            usuario=a["usuario"], orden_compra=self.oc, tipo_origen=Recepcion.TipoOrigen.ORDEN_COMPRA,
            folio="RC-1040", fecha_recepcion=timezone.now(), estatus=Recepcion.EstatusRecepcion.EN_CALIDAD,
        )
        self.renglon = RecepcionDetalle.objects.create(
            recepcion=self.recepcion, producto=a["producto"], producto_variante=self.variante,
            ubicacion=self.ubicacion, orden_compra_detalle=linea, cantidad_recibida=10,
        )
        self.trampa = Existencia.objects.create(
            producto=a["producto"], producto_variante=self.variante, almacen=a["almacen"], ubicacion=None,
            cantidad=self.TRAMPA, stock=int(self.TRAMPA),
        )

    # --- helpers ---------------------------------------------------------------

    def _client(self):
        client = APIClient()
        client.force_authenticate(self.admin)
        return client

    def _inspeccionar(self, aprobada):
        rechazada = 10 - aprobada
        resp = self._client().post(f"{self.CALIDAD_URL}onboarding/", {
            "recepcion": self.recepcion.pk, "inspector": self.inspectores["a"].pk, "detalle": [{
                "recepcion_detalle": self.renglon.pk, "cantidad_aprobada": str(aprobada),
                "cantidad_rechazada": str(rechazada), "resultado": "rechazo" if rechazada else "liberado",
            }],
        }, format="json")
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        return CalidadInspeccion.objects.get(pk=resp.json()["calidad_inspeccion"]["id"])

    def _devolver_y_cancelar(self, inspeccion, cantidad):
        from compras.models import DevolucionProveedor

        cd = inspeccion.detalles.get().pk
        resp = self._client().post(self.DEVOLUCIONES_URL, {
            "calidad_inspeccion": inspeccion.pk, "motivo": "Defecto",
            "detalles": [{"calidad_detalle": cd, "cantidad": str(cantidad)}],
        }, format="json")
        self.assertEqual(resp.status_code, 201, resp.content[:300])
        dev_id = resp.json()["id"]
        resp = self._client().post(f"{self.DEVOLUCIONES_URL}{dev_id}/cancelar/", {"motivo": "Error"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        return DevolucionProveedor.objects.get(pk=dev_id)

    def _revertir(self, inspeccion):
        return self._client().post(
            f"{self.CALIDAD_URL}{inspeccion.pk}/revertir/", {"motivo": "Liberada por error"}, format="json",
        )

    def _en_ubicacion(self):
        fila = Existencia.objects.filter(
            producto_variante=self.variante, almacen=self.a["almacen"], ubicacion=self.ubicacion,
        ).first()
        return fila.cantidad if fila else Decimal("0")

    def _saldos(self):
        self.trampa.refresh_from_db()
        return self._en_ubicacion(), self.trampa.cantidad

    def _movimientos(self):
        return list(MovimientoInventario.objects.filter(recepcion=self.recepcion).order_by("pk")
                    .values_list("pk", "tipo_movimiento"))

    def _salidas_de_reversa(self):
        return MovimientoInventario.objects.filter(
            recepcion=self.recepcion, tipo_movimiento="SALIDA", observaciones__startswith="Reversa de calidad",
        )

    # --- alta y cancelación guardan su movimiento ------------------------------

    def test_alta_guarda_su_entrada_y_la_cancelacion_la_suya(self):
        inspeccion = self._inspeccionar(aprobada=6)
        entrada = MovimientoInventario.objects.get(recepcion=self.recepcion, tipo_movimiento="ENTRADA")
        self.assertEqual(inspeccion.movimiento_inventario_id, entrada.pk)

        dev = self._devolver_y_cancelar(inspeccion, 4)
        cancelacion = MovimientoInventario.objects.filter(
            recepcion=self.recepcion, tipo_movimiento="ENTRADA").exclude(pk=entrada.pk).get()
        self.assertEqual(dev.movimiento_cancelacion_id, cancelacion.pk)
        self.assertNotEqual(dev.movimiento_inventario_id, cancelacion.pk)

    def test_rechazo_total_no_guarda_movimiento(self):
        inspeccion = self._inspeccionar(aprobada=0)
        self.assertIsNone(inspeccion.movimiento_inventario_id)
        self.assertEqual(self._movimientos(), [])

    # --- reversa ---------------------------------------------------------------

    def test_rechazo_total_con_devolucion_cancelada_revierte_sin_tocar_existencias(self):
        """El caso de EC-1040 (recepción 1224): antes 400 "entraron N"."""
        inspeccion = self._inspeccionar(aprobada=0)
        self._devolver_y_cancelar(inspeccion, 10)
        antes = self._movimientos()

        resp = self._revertir(inspeccion)
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        self.assertIsNone(resp.json()["movimiento_inventario_id"])
        self.assertIsNone(resp.json()["movimiento_id"])
        self.assertEqual(self._movimientos(), antes)  # ningún movimiento nuevo
        self.assertEqual(self._saldos(), (Decimal("0"), self.TRAMPA))
        inspeccion.refresh_from_db()
        self.recepcion.refresh_from_db()
        self.assertEqual(inspeccion.estado, CalidadInspeccion.ESTADO_ANULADA)
        self.assertEqual(self.recepcion.estatus, Recepcion.EstatusRecepcion.EN_CALIDAD)

    def test_parcial_con_devolucion_cancelada_saca_solo_lo_aprobado(self):
        """Recepciones 38/39: antes restaba lo devuelto de la existencia sin ubicación."""
        inspeccion = self._inspeccionar(aprobada=6)
        dev = self._devolver_y_cancelar(inspeccion, 4)
        self.assertEqual(self._saldos(), (Decimal("6"), self.TRAMPA))

        resp = self._revertir(inspeccion)
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        self.assertEqual(self._saldos(), (Decimal("0"), self.TRAMPA))
        salida = self._salidas_de_reversa().get()
        self.assertEqual(resp.json()["movimiento_inventario_id"], salida.pk)
        self.assertEqual(
            list(salida.detalles.values_list("ubicacion_origen_id", "cantidad")),
            [(self.ubicacion.pk, Decimal("6"))],
        )
        # La ENTRADA de la cancelación sigue igual.
        cancelacion = MovimientoInventarioDetalle.objects.get(movimiento_inventario=dev.movimiento_cancelacion_id)
        self.assertEqual((cancelacion.cantidad, cancelacion.ubicacion_destino_id), (Decimal("4"), None))

    def test_varias_devoluciones_canceladas_saca_solo_lo_aprobado(self):
        inspeccion = self._inspeccionar(aprobada=6)
        for cantidad in (1, 2, 1):
            self._devolver_y_cancelar(inspeccion, cantidad)
        self.assertEqual(
            MovimientoInventario.objects.filter(recepcion=self.recepcion, tipo_movimiento="ENTRADA").count(), 4,
        )

        resp = self._revertir(inspeccion)
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        self.assertEqual(self._saldos(), (Decimal("0"), self.TRAMPA))
        self.assertEqual(
            list(self._salidas_de_reversa().get().detalles.values_list("cantidad", flat=True)), [Decimal("6")],
        )

    def test_devolucion_aplicada_sigue_bloqueando(self):
        """#1377: con una devolución aplicada, 400 y nada cambia."""
        inspeccion = self._inspeccionar(aprobada=6)
        cd = inspeccion.detalles.get().pk
        resp = self._client().post(self.DEVOLUCIONES_URL, {
            "calidad_inspeccion": inspeccion.pk, "motivo": "Defecto",
            "detalles": [{"calidad_detalle": cd, "cantidad": "4"}],
        }, format="json")
        self.assertEqual(resp.status_code, 201, resp.content[:300])
        antes = self._movimientos()

        resp = self._revertir(inspeccion)
        self.assertEqual(resp.status_code, 400, resp.content[:300])
        self.assertEqual(resp.json(), {"devoluciones_proveedor": (
            "La inspección tiene devoluciones a proveedor aplicadas: cancélalas primero.")})
        self.assertEqual(self._movimientos(), antes)
        self.assertEqual(self._saldos(), (Decimal("6"), self.TRAMPA))
        inspeccion.refresh_from_db()
        self.assertNotEqual(inspeccion.estado, CalidadInspeccion.ESTADO_ANULADA)

    def test_segunda_reversa_no_vuelve_a_sacar_la_primera_entrada(self):
        """Reversa → nueva inspección → reversa: la segunda saca solo lo de la nueva.
        Con la regla vieja, una nueva sin aprobado volvía a sacar la ENTRADA de la primera."""
        Existencia.objects.create(
            producto=self.a["producto"], producto_variante=self.variante, almacen=self.a["almacen"],
            ubicacion=self.ubicacion, cantidad=0, stock=0,
        )
        for segunda in (0, 3):
            with self.subTest(segunda_aprobada=segunda):
                CalidadInspeccion.objects.filter(recepcion=self.recepcion).update(
                    estado=CalidadInspeccion.ESTADO_ANULADA)
                self.recepcion.refresh_from_db()
                self.recepcion.estatus = Recepcion.EstatusRecepcion.EN_CALIDAD
                self.recepcion.save(update_fields=["estatus"])
                # Saldo de otras recepciones en la misma ubicación: la regla vieja lo tomaba.
                Existencia.objects.filter(ubicacion=self.ubicacion).update(cantidad=20, stock=20)

                primera = self._inspeccionar(aprobada=6)
                self.assertEqual(self._revertir(primera).status_code, 200)
                self.assertEqual(self._saldos(), (Decimal("20"), self.TRAMPA))

                nueva = self._inspeccionar(aprobada=segunda)
                self.assertEqual(self._saldos(), (Decimal(20 + segunda), self.TRAMPA))
                salidas = self._salidas_de_reversa().count()

                resp = self._revertir(nueva)
                self.assertEqual(resp.status_code, 200, resp.content[:300])
                self.assertEqual(self._saldos(), (Decimal("20"), self.TRAMPA))
                self.assertEqual(self._salidas_de_reversa().count(), salidas + (1 if segunda else 0))

    def test_aprobada_sin_movimiento_ligado_es_400_y_no_cambia_nada(self):
        """Inspección creada por código viejo entre el migrate y el deploy: aprobó pero
        su FK quedó en null. Anularla sin sacar nada dejaría lo aprobado en almacén."""
        inspeccion = self._inspeccionar(aprobada=6)
        CalidadInspeccion.objects.filter(pk=inspeccion.pk).update(movimiento_inventario=None)
        antes = self._movimientos()

        resp = self._revertir(inspeccion)
        self.assertEqual(resp.status_code, 400, resp.content[:300])
        self.assertEqual(list(resp.json()), ["movimiento_inventario"])
        self.assertEqual(self._movimientos(), antes)
        self.assertEqual(self._saldos(), (Decimal("6"), self.TRAMPA))
        inspeccion.refresh_from_db()
        self.recepcion.refresh_from_db()
        self.assertNotEqual(inspeccion.estado, CalidadInspeccion.ESTADO_ANULADA)
        self.assertEqual(self.recepcion.estatus, Recepcion.EstatusRecepcion.CERRADA)

        # El comando de recuperación la liga y entonces sí se revierte.
        from django.core.management import call_command

        call_command("rellenar_movimientos_calidad", stdout=StringIO())
        resp = self._revertir(inspeccion)
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        self.assertEqual(self._saldos(), (Decimal("0"), self.TRAMPA))

    def test_tras_revertir_se_cancelan_la_recepcion_y_la_oc(self):
        inspeccion = self._inspeccionar(aprobada=0)
        self._devolver_y_cancelar(inspeccion, 10)
        self.assertEqual(self._revertir(inspeccion).status_code, 200)

        resp = self._client().post(f"{RECEPCIONES_URL}{self.recepcion.pk}/cancelar/", {"motivo": "Error"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        self.recepcion.refresh_from_db()
        self.assertEqual(self.recepcion.estatus, Recepcion.EstatusRecepcion.CANCELADA)

        resp = self._client().post(
            f"{ORDENES_URL}{self.oc.pk}/cancelar/", {"motivo_cancelacion": "Error"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        self.oc.refresh_from_db()
        self.assertEqual(self.oc.estatus, OrdenCompra.EstatusOrdenCompra.CANCELADA)

    # --- #1710: solo se descarta lo que la reversa compensó ----------------------

    def _entradas_sin_reversa(self):
        from compras.services.cancelacion_recepcion import _entradas_sin_reversa

        return set(_entradas_sin_reversa(self.recepcion).values_list("pk", flat=True))

    def _entrada_suelta(self, antes, despues):
        """ENTRADA ligada a la recepción que ninguna inspección abonó ni revirtió."""
        mov = MovimientoInventario.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], tipo_movimiento="ENTRADA",
            usuario=self.a["usuario"], recepcion=self.recepcion,
        )
        MovimientoInventarioDetalle.objects.create(
            movimiento_inventario=mov, producto=self.a["producto"], producto_variante=self.variante,
            cantidad=Decimal("5"), cantidad_antes=antes, cantidad_despues=despues,
        )
        return mov

    def _cancelar_recepcion(self):
        return self._client().post(f"{RECEPCIONES_URL}{self.recepcion.pk}/cancelar/", {"motivo": "Error"}, format="json")

    def test_1710_la_anulada_no_descarta_la_entrada_de_otra_inspeccion(self):
        """Con la regla vieja, una inspección anulada descartaba también la entrada de la
        siguiente inspección; hoy solo ``_inspecciones_vivas`` evitaba cancelar."""
        primera = self._inspeccionar(aprobada=6)
        self.assertEqual(self._revertir(primera).status_code, 200)
        segunda = self._inspeccionar(aprobada=4)

        self.assertEqual(self._entradas_sin_reversa(), {segunda.movimiento_inventario_id})

        self.assertEqual(self._revertir(segunda).status_code, 200)
        self.assertEqual(self._entradas_sin_reversa(), set())
        resp = self._cancelar_recepcion()
        self.assertEqual(resp.status_code, 200, resp.content[:300])

    def test_1710_entrada_sin_reversa_bloquea_aunque_haya_una_anulada(self):
        inspeccion = self._inspeccionar(aprobada=6)
        self.assertEqual(self._revertir(inspeccion).status_code, 200)
        for antes, despues in ((Decimal("0"), Decimal("5")), (None, None)):  # sin foto: se cuenta
            with self.subTest(antes=antes):
                suelta = self._entrada_suelta(antes, despues)
                try:
                    self.assertEqual(self._entradas_sin_reversa(), {suelta.pk})

                    resp = self._cancelar_recepcion()
                    self.assertEqual(resp.status_code, 400, resp.content[:300])
                    self.assertEqual(resp.json(), {"estatus": (
                        "La recepción ya pasó por calidad y no puede cancelarse: lo aprobado ya es existencia.")})
                    self.assertFalse(
                        self._client().get(f"{RECEPCIONES_URL}{self.recepcion.pk}/").json()["puede_cancelar"])
                finally:
                    suelta.delete()

    def test_1710_delta_cero_de_la_devolucion_no_bloquea(self):
        """Cancelar una devolución deja una ENTRADA de delta 0: no es existencia."""
        inspeccion = self._inspeccionar(aprobada=0)
        dev = self._devolver_y_cancelar(inspeccion, 10)
        self.assertIsNotNone(dev.movimiento_cancelacion_id)
        self.assertEqual(self._revertir(inspeccion).status_code, 200)

        self.assertEqual(self._entradas_sin_reversa(), set())
        self.assertTrue(self._client().get(f"{RECEPCIONES_URL}{self.recepcion.pk}/").json()["puede_cancelar"])


def _backfill_1040():
    """Módulo de la migración 0040 (su nombre empieza con dígito: no se importa normal)."""
    import importlib

    return importlib.import_module("compras.migrations.0040_backfill_movimientos_calidad_devolucion")


class BackfillMovimientosCalidad1040Tests(TestCase):
    """EC-1040: la migración 0040 llena ``CalidadInspeccion.movimiento_inventario``
    y ``DevolucionProveedor.movimiento_cancelacion`` con las formas reales de la BD:
    ENTRADA de calidad con foto nula (inspecciones 1-17), cancelaciones de devolución
    más nuevas que la entrada de calidad (recepciones 38/39), rechazo total (33),
    anuladas (23/24/32) y devoluciones aplicadas (20). Lo que no cuadra falla."""

    @classmethod
    def setUpTestData(cls):
        DevolucionProveedorContratoTests.setUpTestData.__func__(cls)

    def setUp(self):
        from django.apps import apps

        self.apps = apps
        self.bf = _backfill_1040()

    # --- fixtures con la forma de la BD ---------------------------------------

    def _recepcion(self):
        a = self.a
        recepcion = Recepcion.objects.create(
            empresa=a["empresa"], sucursal=a["sucursal"], proveedor=a["proveedor"], almacen=a["almacen"],
            usuario=a["usuario"], folio=f"RC-BF-{Recepcion.objects.count() + 1}", fecha_recepcion=timezone.now(),
            estatus=Recepcion.EstatusRecepcion.CERRADA,
        )
        RecepcionDetalle.objects.create(recepcion=recepcion, producto=a["producto"], cantidad_recibida=10)
        return recepcion

    def _inspeccion(self, recepcion, estado="aprobada"):
        return CalidadInspeccion.objects.create(
            recepcion=recepcion, inspector=self.inspectores["a"], fecha=timezone.localdate(), estado=estado,
        )

    def _entrada(self, recepcion, antes=None, despues=None, observaciones="", renglones=1):
        mov = MovimientoInventario.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], usuario=self.a["usuario"],
            tipo_movimiento="ENTRADA", recepcion=recepcion, observaciones=observaciones,
        )
        for _ in range(renglones):
            MovimientoInventarioDetalle.objects.create(
                movimiento_inventario=mov, producto=self.a["producto"], cantidad=4,
                cantidad_antes=antes, cantidad_despues=despues,
            )
        return mov

    def _evento_calidad(self, inspeccion, movimiento_id=None):
        despues = {"recepcion_id": inspeccion.recepcion_id, "calidad_inspeccion_id": inspeccion.pk, "items": []}
        if movimiento_id is not None:
            despues["movimiento_inventario_id"] = movimiento_id
        AuditoriaEvento.objects.create(
            empresa=self.a["empresa"], modulo="inventarios", accion="ENTRADA", tabla="existencias",
            id_registro=str(inspeccion.recepcion.almacen_id), antes_json={}, despues_json=despues,
        )

    def _devolucion(self, inspeccion, cancelacion=None, evento=True):
        """Devolución con su SALIDA de delta 0; con ``cancelacion`` (una ENTRADA), cancelada."""
        from compras.models import DevolucionProveedor

        recepcion = inspeccion.recepcion
        salida = MovimientoInventario.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], usuario=self.a["usuario"],
            tipo_movimiento="SALIDA", recepcion=recepcion,
        )
        dev = DevolucionProveedor.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], calidad_inspeccion=inspeccion,
            recepcion=recepcion, almacen=self.a["almacen"], motivo="Rechazo", usuario=self.a["usuario"],
            folio=f"DVP-BF-{DevolucionProveedor.objects.count() + 1}", movimiento_inventario=salida,
            estatus=DevolucionProveedor.Estatus.CANCELADA if cancelacion else DevolucionProveedor.Estatus.APLICADA,
        )
        if cancelacion and evento:
            AuditoriaEvento.objects.create(
                empresa=self.a["empresa"], modulo="compras", accion="CANCELAR", tabla="devoluciones_proveedor",
                id_registro=str(dev.pk), antes_json={"estatus": "aplicada"},
                despues_json={"estatus": "cancelada", "motivo": "x", "movimiento_inventario_id": cancelacion.pk},
            )
        return dev

    def _cancelacion(self, recepcion):
        """ENTRADA de delta 0 de una cancelación de devolución (foto completa e igual)."""
        return self._entrada(recepcion, antes=Decimal("7"), despues=Decimal("7"), observaciones="Cancelación de devolución")

    def _falla(self, *fragmentos):
        with self.assertRaises(self.bf.BackfillError) as ctx:
            self.bf.calcular(self.apps)
        for fragmento in fragmentos:
            self.assertIn(fragmento, str(ctx.exception))

    # --- mapeo -----------------------------------------------------------------

    def test_mapea_las_formas_reales_y_se_revierte(self):
        # Rechazo total con devolución cancelada (inspección 33): sin evento, solo la cancelación.
        r_total = self._recepcion()
        total = self._inspeccion(r_total, estado="rechazada")
        c_total = self._cancelacion(r_total)
        d_total = self._devolucion(total, cancelacion=c_total)

        # Aprobación parcial con foto nula (inspecciones 1/2) y dos cancelaciones más nuevas.
        r_parcial = self._recepcion()
        parcial = self._inspeccion(r_parcial, estado="aprobada_condicion")
        calidad = self._entrada(r_parcial)  # antes/después nulos
        self._evento_calidad(parcial)
        c1, c2 = self._cancelacion(r_parcial), self._cancelacion(r_parcial)
        d1 = self._devolucion(parcial, cancelacion=c1)
        d2 = self._devolucion(parcial, cancelacion=c2)
        aplicada = self._devolucion(parcial)  # devolución 20: sigue aplicada

        # Foto completa con delta (inspecciones 18+) y anulada (23/24/32: su SALIDA de reversa no cuenta).
        r_foto = self._recepcion()
        foto = self._inspeccion(r_foto)
        e_foto = self._entrada(r_foto, antes=Decimal("0"), despues=Decimal("4"))
        self._evento_calidad(foto)
        r_anulada = self._recepcion()
        anulada = self._inspeccion(r_anulada, estado=CalidadInspeccion.ESTADO_ANULADA)
        e_anulada = self._entrada(r_anulada, antes=Decimal("0"), despues=Decimal("4"))
        self._evento_calidad(anulada)
        MovimientoInventario.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], usuario=self.a["usuario"],
            tipo_movimiento="SALIDA", recepcion=r_anulada, observaciones="Reversa de calidad",
        )

        # Evento que sí trae el movimiento y coincide.
        r_con_id = self._recepcion()
        con_id = self._inspeccion(r_con_id)
        e_con_id = self._entrada(r_con_id, antes=Decimal("1"), despues=Decimal("5"))
        self._evento_calidad(con_id, movimiento_id=e_con_id.pk)

        inspecciones, devoluciones = self.bf.calcular(self.apps)
        self.assertEqual(inspecciones, {
            total.pk: None, parcial.pk: calidad.pk, foto.pk: e_foto.pk, anulada.pk: e_anulada.pk,
            con_id.pk: e_con_id.pk,
        })
        self.assertEqual(devoluciones, {d_total.pk: c_total.pk, d1.pk: c1.pk, d2.pk: c2.pk, aplicada.pk: None})

        from compras.models import DevolucionProveedor

        self.bf.aplicar(self.apps, None)
        self.assertEqual(
            dict(CalidadInspeccion.objects.values_list("pk", "movimiento_inventario_id")), inspecciones,
        )
        self.assertEqual(
            dict(DevolucionProveedor.objects.values_list("pk", "movimiento_cancelacion_id")), devoluciones,
        )

        self.bf.revertir(self.apps, None)
        self.assertFalse(CalidadInspeccion.objects.filter(movimiento_inventario__isnull=False).exists())
        self.assertFalse(DevolucionProveedor.objects.filter(movimiento_cancelacion__isnull=False).exists())

    # --- fallas ruidosas ---------------------------------------------------------

    def test_evento_y_candidata_no_coinciden(self):
        r = self._recepcion()
        insp = self._inspeccion(r)
        e = self._entrada(r, antes=Decimal("0"), despues=Decimal("4"))
        self._evento_calidad(insp, movimiento_id=e.pk + 1000)
        self._falla(f"inspección {insp.pk}", f"la candidata es {e.pk}")

    def test_dos_candidatas(self):
        r = self._recepcion()
        insp = self._inspeccion(r)
        e1, e2 = self._entrada(r), self._entrada(r, antes=Decimal("0"), despues=Decimal("2"))
        self._evento_calidad(insp)
        self._falla(f"inspección {insp.pk}", f"[{e1.pk}, {e2.pk}]")

    def test_entrada_sin_evento(self):
        """Sin evento no debe haber candidata: no se deja null en silencio."""
        r = self._recepcion()
        insp = self._inspeccion(r, estado="rechazada")
        e = self._entrada(r)
        self._falla(f"inspección {insp.pk}: sin evento", str(e.pk))

    def _reversa(self, inspeccion, salida=True):
        """SALIDA "Reversa de calidad" y su evento ``compras/REVERTIR`` (payload real)."""
        mov = None
        if salida:
            mov = MovimientoInventario.objects.create(
                empresa=self.a["empresa"], sucursal=self.a["sucursal"], usuario=self.a["usuario"],
                tipo_movimiento="SALIDA", recepcion=inspeccion.recepcion,
                observaciones=f"Reversa de calidad {inspeccion.pk}: x",
            )
        AuditoriaEvento.objects.create(
            empresa=self.a["empresa"], modulo="compras", accion="REVERTIR", tabla="calidad_inspecciones",
            id_registro=str(inspeccion.pk), antes_json={"estado": "liberada", "recepcion_estatus": 5},
            despues_json={"estado": "anulada", "motivo": "x", "recepcion_id": inspeccion.recepcion_id,
                          "movimiento_inventario_id": getattr(mov, "pk", None)},
        )
        return mov

    def test_anulada_y_viva_en_la_misma_recepcion(self):
        """Reversa y reinspección: la SALIDA de la reversa separa la ENTRADA de la
        anulada de la de la viva, también con una devolución cancelada en medio y con
        una anulada sin aprobado (su reversa no sacó nada)."""
        r = self._recepcion()
        primera = self._inspeccion(r, estado=CalidadInspeccion.ESTADO_ANULADA)
        e1 = self._entrada(r)  # foto nula, como las inspecciones 1-17
        self._evento_calidad(primera)
        self._reversa(primera)
        segunda = self._inspeccion(r, estado=CalidadInspeccion.ESTADO_ANULADA)  # rechazo total
        self._reversa(segunda, salida=False)
        viva = self._inspeccion(r, estado="aprobada_condicion")
        e3 = self._entrada(r, antes=Decimal("0"), despues=Decimal("4"))
        self._evento_calidad(viva)
        cancelacion = self._cancelacion(r)
        dev = self._devolucion(viva, cancelacion=cancelacion)

        inspecciones, devoluciones = self.bf.calcular(self.apps)
        self.assertEqual(inspecciones, {primera.pk: e1.pk, segunda.pk: None, viva.pk: e3.pk})
        self.assertEqual(devoluciones, {dev.pk: cancelacion.pk})

    def test_varias_inspecciones_sin_reversa_que_las_separe(self):
        r = self._recepcion()
        i1 = self._inspeccion(r, estado=CalidadInspeccion.ESTADO_ANULADA)
        self._inspeccion(r)
        self._falla(f"inspección anulada {i1.pk} de la recepción {r.pk} con 0 eventos REVERTIR")

    def test_dos_inspecciones_vivas(self):
        r = self._recepcion()
        i1, i2 = self._inspeccion(r), self._inspeccion(r)
        self._falla(f"recepción {r.pk}: inspecciones vivas [{i1.pk}, {i2.pk}]")

    def test_anulada_que_aprobo_y_cuya_reversa_no_saco_nada(self):
        r = self._recepcion()
        i1 = self._inspeccion(r, estado=CalidadInspeccion.ESTADO_ANULADA)
        self._entrada(r)
        self._evento_calidad(i1)
        self._reversa(i1, salida=False)
        self._inspeccion(r)
        self._falla(f"inspección anulada {i1.pk}: aprobó")

    # --- comando de recuperación -------------------------------------------------

    def test_comando_dry_run_lista_y_no_escribe(self):
        from django.core.management import call_command

        r = self._recepcion()
        insp = self._inspeccion(r)
        e = self._entrada(r, antes=Decimal("0"), despues=Decimal("4"))
        self._evento_calidad(insp)
        out = StringIO()
        call_command("rellenar_movimientos_calidad", "--dry-run", stdout=out)
        self.assertIn(f"({insp.pk}, {e.pk})", out.getvalue())
        insp.refresh_from_db()
        self.assertIsNone(insp.movimiento_inventario_id)

    def test_comando_rellena_solo_nulos_y_es_idempotente(self):
        from django.core.management import call_command

        r1, r2 = self._recepcion(), self._recepcion()
        ya, nula = self._inspeccion(r1), self._inspeccion(r2)
        e1 = self._entrada(r1, antes=Decimal("0"), despues=Decimal("4"))
        e2 = self._entrada(r2, antes=Decimal("0"), despues=Decimal("4"))
        self._evento_calidad(ya)
        self._evento_calidad(nula)
        CalidadInspeccion.objects.filter(pk=ya.pk).update(movimiento_inventario=e1)

        out = StringIO()
        call_command("rellenar_movimientos_calidad", stdout=out)
        self.assertIn(f"({nula.pk}, {e2.pk})", out.getvalue())
        self.assertNotIn(f"({ya.pk},", out.getvalue())
        self.assertEqual(
            dict(CalidadInspeccion.objects.filter(pk__in=[ya.pk, nula.pk]).values_list("pk", "movimiento_inventario")),
            {ya.pk: e1.pk, nula.pk: e2.pk},
        )
        out = StringIO()
        call_command("rellenar_movimientos_calidad", stdout=out)
        self.assertIn("Inspecciones rellenadas: ninguna", out.getvalue())

    def test_comando_falla_con_ids_si_algo_no_cuadra(self):
        from django.core.management import CommandError, call_command

        r = self._recepcion()
        insp = self._inspeccion(r)
        e = self._entrada(r, antes=Decimal("0"), despues=Decimal("4"))
        self._evento_calidad(insp)
        otra = self._entrada(self._recepcion(), antes=Decimal("0"), despues=Decimal("1"))
        CalidadInspeccion.objects.filter(pk=insp.pk).update(movimiento_inventario=otra)  # no coincide
        nula_r = self._recepcion()
        nula = self._inspeccion(nula_r)
        self._entrada(nula_r, antes=Decimal("0"), despues=Decimal("4"))
        self._evento_calidad(nula)
        with self.assertRaises(CommandError) as ctx:
            call_command("rellenar_movimientos_calidad", stdout=StringIO())
        self.assertIn(f"inspección {insp.pk}: tiene {otra.pk}, la regla da {e.pk}", str(ctx.exception))
        nula.refresh_from_db()
        self.assertIsNone(nula.movimiento_inventario_id)  # nada se escribió

    def test_devolucion_cancelada_sin_evento(self):
        r = self._recepcion()
        insp = self._inspeccion(r, estado="rechazada")
        dev = self._devolucion(insp, cancelacion=self._cancelacion(r), evento=False)
        self._falla(f"devolución cancelada {dev.pk}")

    def test_aplicar_no_escribe_nada_si_falla(self):
        r = self._recepcion()
        ok = self._inspeccion(r)
        self._evento_calidad(ok)
        self._entrada(r, antes=Decimal("0"), despues=Decimal("4"))
        r2 = self._recepcion()
        self._inspeccion(r2)
        self._inspeccion(r2)
        with self.assertRaises(self.bf.BackfillError):
            self.bf.aplicar(self.apps, None)
        self.assertFalse(CalidadInspeccion.objects.filter(movimiento_inventario__isnull=False).exists())


class OpReabiertaPorCalidadTests(TestCase):
    """#1787: ``RecepcionViewSet._actualizar_estatus_op`` (tras un rechazo o una
    reversa de Calidad) regresaba la OP Completada a Revisión sin limpiar
    ``fecha_fin``: quedaba abierta con la fecha del primer cierre y, al completarla
    otra vez, la conservaba. Ahora reabre como la cancelación de la recepción
    (#1326): Revisión y sin ``fecha_fin``; el cierre siguiente sella la fecha nueva."""

    @classmethod
    def setUpTestData(cls):
        from catalogo.models import Talla
        from nucleo.models import UnidadMedida
        from produccion.models import ListaMaterialBom, OrdenProduccion, OrdenProduccionDetalle

        cls.empresa = Empresa.objects.create(codigo="i1787", razon_social="I1787 SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="I87", nombre="I1787 1")
        almacen = Almacen.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, codigo="A87", nombre="A87")
        cls.usuario = Usuario.objects.create(username="u@i1787.test", email="u@i1787.test", empresa=cls.empresa)
        departamento = Departamento.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, codigo="CAL87", nombre="Calidad",
        )
        cls.inspector = Empleado.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, departamento=departamento,
            puesto=Puesto.objects.create(empresa=cls.empresa, nombre="Inspector"),
            numero_empleado="EMP-1787", nombre="Ana", apellido_paterno="Lopez", fecha_ingreso=timezone.localdate(),
        )
        playera = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera 1787")
        variante = ProductoVariante.objects.create(
            producto=playera, empresa=cls.empresa,
            color=Color.objects.create(nombre="Negro 1787", codigo="N87", codigo_hex="#000000"),
            talla=Talla.objects.create(nombre="M-1787"), sku="PLA-1787-M", precio_base="1",
        )
        cls.op = OrdenProduccion.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, folio_op="OP-1787-1")
        renglon = OrdenProduccionDetalle.objects.create(
            op=cls.op, cantidad=10, producto_variante=variante,
            unidad=UnidadMedida.objects.create(clave="PZA-1787", nombre="Pieza"),
            bom=ListaMaterialBom.objects.create(empresa=cls.empresa, producto_variante=variante, activo=True),
        )
        # La recepción que cerró la OP: las 10 piezas.
        recepcion = Recepcion.objects.create(
            tipo_origen=Recepcion.TipoOrigen.ORDEN_PRODUCCION, op=cls.op, empresa=cls.empresa,
            sucursal=cls.sucursal, almacen=almacen, usuario=cls.usuario, folio="RC-1787",
            fecha_recepcion=timezone.now(), estatus=Recepcion.EstatusRecepcion.CERRADA,
        )
        cls.recibido = RecepcionDetalle.objects.create(
            recepcion=recepcion, orden_produccion_detalle=renglon, producto=playera, producto_variante=variante,
            cantidad_recibida=10,
        )

    def _completada(self, fecha_fin):
        from produccion.models import OrdenProduccion

        OrdenProduccion.objects.filter(pk=self.op.pk).update(
            estatus_op=OrdenProduccion.EstatusOrdenProduccion.COMPLETADO, fecha_fin=fecha_fin,
        )
        return OrdenProduccion.objects.get(pk=self.op.pk)

    def _rechazo(self, piezas):
        inspeccion = CalidadInspeccion.objects.create(
            recepcion=self.recibido.recepcion, inspector=self.inspector, fecha=timezone.localdate(),
            estado="rechazada",
        )
        CalidadInspeccionDetalle.objects.create(
            calidad_inspeccion=inspeccion, recepcion_detalle=self.recibido, cantidad_inspeccionada=10,
            cantidad_aprobada=10 - piezas, cantidad_rechazada=piezas, resultado="rechazo", motivo_rechazo="Prueba",
        )

    def test_el_rechazo_reabre_sin_fecha_fin_y_el_nuevo_cierre_la_sella(self):
        from produccion.models import OrdenProduccion
        from produccion.services import estatus_op_service

        E = OrdenProduccion.EstatusOrdenProduccion
        primer_cierre = timezone.now() - timedelta(days=17)
        op = self._completada(primer_cierre)
        self._rechazo(4)  # 4 piezas vuelven a estar pendientes

        RecepcionViewSet()._actualizar_estatus_op(op)

        op.refresh_from_db()
        self.assertEqual((op.estatus_op, op.fecha_fin), (E.REVISION, None))
        # Completarla otra vez (``estatus/``) sella la fecha nueva, no la del primer cierre.
        estatus_op_service.cambiar_estatus(op.pk, OrdenProduccion.objects.all(), self.usuario, E.COMPLETADO)
        op.refresh_from_db()
        self.assertEqual(op.estatus_op, E.COMPLETADO)
        self.assertGreater(op.fecha_fin, primer_cierre)

    def test_sin_pendiente_conserva_estatus_y_fecha_fin(self):
        from produccion.models import OrdenProduccion

        cierre = timezone.now() - timedelta(days=3)
        op = self._completada(cierre)

        RecepcionViewSet()._actualizar_estatus_op(op)  # todo recibido, nada rechazado

        op.refresh_from_db()
        self.assertEqual(
            (op.estatus_op, op.fecha_fin), (OrdenProduccion.EstatusOrdenProduccion.COMPLETADO, cierre),
        )


class DevolucionProveedorImportes1847Tests(TestCase):
    """#1847: los importes de la devolución a proveedor (``total``; ``costo_unitario`` e
    ``importe`` por renglón) son el costo de la OC y siguen su regla
    (``puede_ver_contabilidad``). Con solo ``R-WMS-RECEPCIONES`` viajaban en la respuesta
    aunque el front los ocultara. Sin la regla: sin esas llaves, ``puede_ver_importes:
    false`` y ``?ordering=total`` se ignora, en el listado, el detalle, el alta y
    ``cancelar/``. Fixture de ``DevolucionProveedorContratoTests``."""

    URL = DevolucionProveedorContratoTests.URL
    _client = DevolucionProveedorContratoTests._client
    _inspeccion = DevolucionProveedorContratoTests._inspeccion
    _devolucion = DevolucionProveedorContratoTests._devolucion

    @classmethod
    def setUpTestData(cls):
        DevolucionProveedorContratoTests.setUpTestData.__func__(cls)
        cls.almacen_user = cls.a["usuario"]  # R-/C-WMS-RECEPCIONES, sin departamento de compras
        cls.comprador = Usuario.objects.create(
            username="comprador@1847.test", email="comprador@1847.test", empresa=cls.a["empresa"],
            sucursal_default=cls.a["sucursal"],
        )
        _conceder(cls.comprador, "R-WMS-RECEPCIONES", "C-WMS-RECEPCIONES")
        _rol_departamento(cls.comprador, "COMPRAS")

    def _con_importes(self, total, costo):
        from compras.models import DevolucionProveedor, DevolucionProveedorDetalle

        dev = self._devolucion(self._inspeccion(), "2")
        DevolucionProveedor.objects.filter(pk=dev.pk).update(total=Decimal(total))
        DevolucionProveedorDetalle.objects.filter(devolucion=dev).update(
            costo_unitario=Decimal(costo), importe=Decimal(total))
        return dev

    def _sin_importes(self, data):
        self.assertIs(data["puede_ver_importes"], False)
        self.assertNotIn("total", data)
        for renglon in data["detalles"]:
            self.assertNotIn("costo_unitario", renglon)
            self.assertNotIn("importe", renglon)
            self.assertEqual(renglon["cantidad"], "2.0000")  # lo demás no cambia

    def test_listado_y_detalle_sin_la_regla_no_traen_importes(self):
        dev = self._con_importes("25.00", "12.50")

        for data in (
            self._client(self.almacen_user).get(f"{self.URL}{dev.pk}/").json(),
            self._client(self.almacen_user).get(self.URL).json()[0],
            self._client(self.almacen_user).get(self.URL, {"limit": 5}).json()["results"][0],
        ):
            self._sin_importes(data)

        for data in (
            self._client(self.comprador).get(f"{self.URL}{dev.pk}/").json(),
            self._client(self.comprador).get(self.URL).json()[0],
        ):
            self.assertIs(data["puede_ver_importes"], True)
            self.assertEqual(Decimal(data["total"]), Decimal("25.00"))
            self.assertEqual(Decimal(data["detalles"][0]["costo_unitario"]), Decimal("12.50"))
            self.assertEqual(Decimal(data["detalles"][0]["importe"]), Decimal("25.00"))

    def test_alta_y_cancelar_sin_la_regla_tampoco(self):
        inspeccion = self._inspeccion()

        alta = self._client(self.almacen_user).post(
            self.URL, {"calidad_inspeccion": inspeccion.pk, "motivo": "Defecto",
                       "detalles": [{"calidad_detalle": inspeccion.detalles.get().pk, "cantidad": "2"}]},
            format="json",
        )
        self.assertEqual(alta.status_code, 201, alta.content[:300])
        self._sin_importes(alta.json())

        cancelada = self._client(self.almacen_user).post(
            f"{self.URL}{alta.json()['id']}/cancelar/", {"motivo": "Error"}, format="json")
        self.assertEqual(cancelada.status_code, 200, cancelada.content[:300])
        self._sin_importes(cancelada.json())

    def test_ordenar_por_total_sin_la_regla_se_ignora(self):
        devs = [self._con_importes(total, "1") for total in ("30.00", "10.00", "20.00")]
        por_defecto = [d.pk for d in reversed(devs)]  # ``-fecha, -id``

        def ids(user, orden):
            return [f["id"] for f in self._client(user).get(self.URL, {"ordering": orden}).json()]

        self.assertEqual(ids(self.almacen_user, "total"), por_defecto)
        self.assertEqual(ids(self.almacen_user, "-total"), por_defecto)
        self.assertEqual(ids(self.comprador, "total"), [devs[1].pk, devs[2].pk, devs[0].pk])
        self.assertEqual(ids(self.comprador, "-total"), [devs[0].pk, devs[2].pk, devs[1].pk])

    def test_la_regla_no_suma_consultas_por_fila(self):
        self._con_importes("5.00", "1")
        client = self._client(self.almacen_user)
        with CaptureQueriesContext(connection) as una:
            self.assertEqual(client.get(self.URL).status_code, 200)
        for _ in range(3):
            self._con_importes("5.00", "1")
        with CaptureQueriesContext(connection) as cuatro:
            self.assertEqual(len(client.get(self.URL).json()), 4)
        self.assertEqual(len(cuatro), len(una))


class NecesidadesAgrupadasMonedaUltimoCostoTests(TestCase):
    """EC-1093: ``GET /compras/necesidades/agrupadas/`` trae ``ultimo_costo_moneda``,
    la moneda (``codigo_iso``) de la OC de la que sale ``ultimo_costo``. El costo no
    se convierte: una OC en USD da el precio en dólares y ``"USD"``."""

    URL = "/api/v1/compras/necesidades/agrupadas/"

    @classmethod
    def setUpTestData(cls):
        from produccion.models import PreOrdenProduccion

        cls.mxn = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.usd = Moneda.objects.create(codigo_iso="USD", nombre="Dólar")
        regimen = SatRegimenFiscal.objects.create(codigo="601", descripcion="General de Ley")
        forma = SatFormaPago.objects.create(codigo="03", descripcion="Transferencia")
        metodo = SatMetodoPago.objects.create(codigo="PUE", descripcion="Pago en una sola exhibición")
        cls.empresa = Empresa.objects.create(codigo="ec1093", razon_social="EC1093 SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="E1093", nombre="EC1093")
        # Admin: ve importes (#1849); la regla con roles la prueban las de #1849.
        cls.usuario = Usuario.objects.create(
            username="u@ec1093.test", email="u@ec1093.test", empresa=cls.empresa, is_admin_empresa=True,
        )
        cls.proveedor = Proveedor.objects.create(
            empresa=cls.empresa, nombre="Proveedor 1093", moneda=cls.mxn, sat_regimen_fiscal=regimen,
            sat_forma_pago=forma, sat_metodo_pago=metodo, codigo="PROV-1093", razon_social="Proveedor 1093 SA",
            telefono="8100000000", contacto_principal="Contacto", rfc="XAXX010101000", email="p@ec1093.test",
        )
        cls.pre_orden = PreOrdenProduccion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, estatus=PreOrdenProduccion.Estatus.EN_COMPRA,
        )
        cls.tipo = _tipo_producto()

    def _material(self, nombre, producto=None, variante=None):
        from compras.models import NecesidadCompra

        producto = producto or Producto.objects.create(tipo=self.tipo, empresa=self.empresa, nombre=nombre)
        NecesidadCompra.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, producto=producto, cantidad=Decimal("5"),
            pre_orden=self.pre_orden, producto_variante=variante,
        )
        return producto

    def _comprado(self, producto, moneda, precio, dias_atras=0, variante=None):
        oc = OrdenCompra.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, proveedor=self.proveedor, moneda=moneda,
            tipo_cambio=None if moneda == self.mxn else Decimal("17.5"), usuario=self.usuario,
            fecha_oc=timezone.localdate() - timedelta(days=dias_atras),
            estatus=OrdenCompra.EstatusOrdenCompra.AUTORIZADA,
        )
        OrdenCompraDetalle.objects.create(
            orden_compra=oc, producto=producto, producto_variante=variante, sucursal=self.sucursal, cantidad=1,
            precio=Decimal(precio),
        )

    def _filas(self):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        resp = client.get(self.URL)
        self.assertEqual(resp.status_code, 200, resp.content)
        return {f["material"]: f for f in resp.json()}

    def test_moneda_de_la_oc_del_ultimo_costo_sin_convertir(self):
        en_usd = self._material("Hilo importado")
        self._comprado(en_usd, self.usd, "3.25")
        en_mxn = self._material("Tela nacional")
        self._comprado(en_mxn, self.mxn, "120.00")
        # La última compra manda: antes en USD, hoy en MXN.
        cambio = self._material("Botón")
        self._comprado(cambio, self.usd, "0.10", dias_atras=10)
        self._comprado(cambio, self.mxn, "1.80")
        sin_compras = self._material("Etiqueta nueva")

        filas = self._filas()
        self.assertEqual(
            (filas[en_usd.pk]["ultimo_costo"], filas[en_usd.pk]["ultimo_costo_moneda"]), (3.25, "USD"),
        )
        self.assertEqual(
            (filas[en_mxn.pk]["ultimo_costo"], filas[en_mxn.pk]["ultimo_costo_moneda"]), (120.0, "MXN"),
        )
        self.assertEqual(
            (filas[cambio.pk]["ultimo_costo"], filas[cambio.pk]["ultimo_costo_moneda"]), (1.8, "MXN"),
        )
        self.assertIsNone(filas[sin_compras.pk]["ultimo_costo"])
        self.assertIsNone(filas[sin_compras.pk]["ultimo_costo_moneda"])

    def test_sku_de_resurtido_usa_la_ultima_compra_de_su_variante(self):
        """Por variante: A comprada hoy en USD, B hace una semana en MXN y C nunca (cae a
        la del producto). La fila sin variante del mismo producto usa la del producto."""
        from catalogo.models import Talla

        color = Color.objects.create(nombre="Negro 1093", codigo="N93", codigo_hex="#000000")
        producto = Producto.objects.create(tipo=self.tipo, empresa=self.empresa, nombre="Playera 1093")
        a, b, c = (
            ProductoVariante.objects.create(
                producto=producto, empresa=self.empresa, color=color,
                talla=Talla.objects.create(nombre=f"{t}-1093"), sku=f"PL1093{t}", precio_base=1,
            )
            for t in ("CH", "M", "G")
        )
        self._comprado(producto, self.usd, "3.00", variante=a)
        self._comprado(producto, self.mxn, "50.00", dias_atras=7, variante=b)
        for variante in (a, b, c, None):
            self._material("", producto=producto, variante=variante)

        client = APIClient()
        client.force_authenticate(user=self.usuario)
        filas = {f["variante"]: f for f in client.get(self.URL).json() if f["material"] == producto.pk}
        costo = {v: (f["ultimo_costo"], f["ultimo_costo_moneda"]) for v, f in filas.items()}
        self.assertEqual(costo, {
            a.pk: (3.0, "USD"),
            b.pk: (50.0, "MXN"),
            c.pk: (3.0, "USD"),     # nunca comprada: la última del producto (A, hoy)
            None: (3.0, "USD"),     # material sin variante: la última del producto
        })

    def test_moneda_no_suma_consultas_por_material(self):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        self._comprado(self._material("M1"), self.usd, "1.00")
        with CaptureQueriesContext(connection) as uno:
            self.assertEqual(client.get(self.URL).status_code, 200)
        for i, moneda in enumerate((self.mxn, self.usd, self.mxn)):
            self._comprado(self._material(f"M{i + 2}"), moneda, "2.00")
        with CaptureQueriesContext(connection) as cuatro:
            resp = client.get(self.URL)
        self.assertEqual(len(resp.json()), 4)
        self.assertEqual(len(cuatro.captured_queries), len(uno.captured_queries))

    def test_material_codigo_es_la_clave_de_proscai(self):
        """#1689: ``material_codigo`` (listado y ``agrupadas/``) es ``Producto.clave_material``:
        ``cod_proscai`` aunque ``codigo`` sea distinto y, si está vacío o sólo trae
        espacios, ``codigo``."""
        esperado = {}
        for nombre, codigo, cod_proscai, clave in [
            ("Tela 1689", "60001", "1FE00-NEG", "1FE00-NEG"),
            ("Hilo 1689", "60002", "   ", "60002"),
            ("Botón 1689", None, "1FE00-AZU", "1FE00-AZU"),
            ("Etiqueta 1689", None, "", ""),
        ]:
            producto = Producto.objects.create(
                tipo=self.tipo, empresa=self.empresa, nombre=nombre, codigo=codigo, cod_proscai=cod_proscai,
            )
            esperado[self._material(nombre, producto=producto).pk] = clave
        client = APIClient()
        client.force_authenticate(user=self.usuario)

        listado = client.get("/api/v1/compras/necesidades/").json()

        self.assertEqual({f["material"]: f["material_codigo"] for f in listado}, esperado)
        self.assertEqual({m: f["material_codigo"] for m, f in self._filas().items()}, esperado)

    def _con_rol(self, nombre, clave_departamento):
        from seguridad.models import Rol, UsuarioRol

        user = Usuario.objects.create(username=f"{nombre}@ec1093.test", email=f"{nombre}@ec1093.test", empresa=self.empresa)
        rol = Rol.objects.create(
            empresa=self.empresa, codigo=f"R-{nombre}", nombre=nombre, estatus=Rol.Estatus.ACTIVO,
            clave_departamento=clave_departamento,
        )
        UsuarioRol.objects.create(usuario=user, rol=rol, empresa=self.empresa)
        return user

    def test_1849_ultimo_costo_sigue_la_regla_de_importes_de_la_oc(self):
        """El último costo es el ``precio`` de un renglón de OC: sin la regla de la OC sale
        ``null`` (con su moneda) y ``puede_ver_importes: false``; el proveedor habitual no
        es un importe y se queda."""
        material = self._material("Hilo 1849")
        self._comprado(material, self.usd, "3.25")
        casos = (
            (self._con_rol("almacen", "WMS"), (None, None, False)),
            (self._con_rol("comprador", "COMPRAS"), (3.25, "USD", True)),
            (self.usuario, (3.25, "USD", True)),  # admin de empresa
        )
        for user, esperado in casos:
            with self.subTest(user=user.email):
                client = APIClient()
                client.force_authenticate(user=user)
                resp = client.get(self.URL)
                self.assertEqual(resp.status_code, 200, resp.content)
                fila = {f["material"]: f for f in resp.json()}[material.pk]
                self.assertEqual((fila["ultimo_costo"], fila["ultimo_costo_moneda"], fila["puede_ver_importes"]), esperado)
                self.assertEqual(fila["proveedor_habitual"], {"id": self.proveedor.pk, "nombre": self.proveedor.nombre})

    def test_1849_la_regla_no_suma_consultas_por_material(self):
        client = APIClient()
        client.force_authenticate(user=self._con_rol("almacen2", "WMS"))
        self._comprado(self._material("N1"), self.usd, "1.00")
        with CaptureQueriesContext(connection) as uno:
            self.assertEqual(client.get(self.URL).status_code, 200)
        for i in range(3):
            self._comprado(self._material(f"N{i + 2}"), self.mxn, "2.00")
        with CaptureQueriesContext(connection) as cuatro:
            resp = client.get(self.URL)
        self.assertEqual(len(resp.json()), 4)
        self.assertTrue(all(f["ultimo_costo"] is None for f in resp.json()))
        self.assertEqual(len(cuatro.captured_queries), len(uno.captured_queries))


class ComprasAltaIdempotenteTests(TestCase):
    """``Idempotency-Key`` en las altas de Compras que crean documento con folio (#1850;
    verificación de Compras, 11 dic 2026): un timeout del front con reintento creaba otro
    encabezado de OC (1346/1347) u otra recepción (RC-00086/RC-00087). Es el mecanismo de
    finanzas (EC-1031): misma clave y mismo body responden el documento ya creado; sin la
    clave, el alta de siempre."""

    @classmethod
    def setUpTestData(cls):
        from produccion.models import PreOrdenProduccion

        regimen = SatRegimenFiscal.objects.create(codigo="601", descripcion="General de Ley")
        forma = SatFormaPago.objects.create(codigo="03", descripcion="Transferencia")
        metodo = SatMetodoPago.objects.create(codigo="PUE", descripcion="Pago en una sola exhibición")
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.empresa = Empresa.objects.create(codigo="acme-idem", razon_social="acme-idem SA", moneda_base=cls.moneda)
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="AID", nombre="acme-idem")
        for tipo, serie in (("ORDEN_COMPRA", "OC"), ("RECEPCION", "RC")):
            SerieFolio.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, tipo_documento=tipo, serie=serie)
        cls.almacen = Almacen.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, codigo="A1", nombre="A1")
        cls.proveedor = Proveedor.objects.create(
            empresa=cls.empresa, nombre="Proveedor", moneda=cls.moneda, sat_regimen_fiscal=regimen,
            sat_forma_pago=forma, sat_metodo_pago=metodo, codigo="PROV-IDEM", razon_social="Proveedor SA",
            telefono="8100000000", contacto_principal="Contacto", rfc="XAXX010101000", email="p@acme-idem.test",
        )
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Tela")
        # Admin: pasa los códigos de alta de OC (#1412) y de recepción (#1295).
        cls.usuario = Usuario.objects.create(
            username="u@acme-idem.test", email="u@acme-idem.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.usuario.sucursales.add(cls.sucursal)
        cls.pre_orden = PreOrdenProduccion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, estatus=PreOrdenProduccion.Estatus.EN_COMPRA,
        )

    def setUp(self):
        self.api = APIClient()
        self.api.force_authenticate(user=self.usuario)

    def _post(self, url, body, clave=None):
        headers = {} if clave is None else {"Idempotency-Key": str(clave)}
        return self.api.post(url, body, format="json", headers=headers)

    def _body_oc(self, cantidad=4):
        return {
            "orden_compra": {"proveedor": self.proveedor.pk, "almacen": self.almacen.pk},
            "detalle": [{"producto": self.producto.pk, "cantidad": cantidad, "precio": "10.00"}],
        }

    def _oc_autorizada(self):
        oc = OrdenCompra.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, proveedor=self.proveedor, moneda=self.moneda,
            usuario=self.usuario, fecha_oc=timezone.now().date(), almacen=self.almacen,
            estatus=OrdenCompra.EstatusOrdenCompra.AUTORIZADA, folio="OC-IDEM-1",
        )
        detalle = OrdenCompraDetalle.objects.create(
            orden_compra=oc, producto=self.producto, sucursal=self.sucursal, cantidad=10, precio=10,
        )
        return oc, detalle

    def _body_recepcion(self, oc, detalle, cantidad="3"):
        return {
            "recepcion": {"orden_compra": oc.pk, "almacen": self.almacen.pk},
            "detalle": [{"orden_compra_detalle": detalle.pk, "cantidad_recibida": cantidad}],
        }

    def _huella_recepciones(self):
        return (
            Recepcion.objects.count(), RecepcionDetalle.objects.count(), MovimientoInventario.objects.count(),
            sorted(Existencia.objects.values_list("almacen_id", "cantidad")),
            SerieFolio.objects.get(empresa=self.empresa, tipo_documento="RECEPCION").folio_actual,
        )

    # --- alta de OC (``ordenes/onboarding/``) ------------------------------------

    def test_oc_reintento_con_la_misma_clave_responde_la_misma_orden(self):
        clave = uuid.uuid4()
        primero = self._post(f"{ORDENES_URL}onboarding/", self._body_oc(), clave)
        self.assertEqual(primero.status_code, 200, primero.content)

        repetido = self._post(f"{ORDENES_URL}onboarding/", self._body_oc(), clave)

        self.assertEqual(repetido.status_code, 200, repetido.content)
        self.assertEqual(repetido.json(), primero.json())
        self.assertEqual(OrdenCompra.objects.filter(empresa=self.empresa).count(), 1)
        self.assertEqual(OrdenCompraDetalle.objects.filter(orden_compra__empresa=self.empresa).count(), 1)

    def test_oc_misma_clave_con_otro_body_es_400_y_no_crea(self):
        clave = uuid.uuid4()
        self._post(f"{ORDENES_URL}onboarding/", self._body_oc(4), clave)

        resp = self._post(f"{ORDENES_URL}onboarding/", self._body_oc(5), clave)

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"idempotency_key": [
            "Esta orden de compra ya se registró con otros datos. Revisa el listado antes de registrar otra."]})
        self.assertEqual(resp["X-Error-Code"], "idempotency_mismatch")
        self.assertEqual(
            list(OrdenCompraDetalle.objects.filter(orden_compra__empresa=self.empresa).values_list("cantidad", flat=True)),
            [4],
        )

    def test_oc_alta_rechazada_no_aparta_la_clave(self):
        """El 400 revierte la reserva: la misma clave sirve para el envío corregido."""
        clave = uuid.uuid4()
        malo = self._body_oc()
        malo["detalle"][0]["cantidad"] = 0
        self.assertEqual(self._post(f"{ORDENES_URL}onboarding/", malo, clave).status_code, 400)
        self.assertFalse(OrdenCompra.objects.filter(empresa=self.empresa).exists())

        resp = self._post(f"{ORDENES_URL}onboarding/", self._body_oc(), clave)

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(OrdenCompra.objects.filter(empresa=self.empresa).count(), 1)

    def test_oc_clave_mal_formada_es_400(self):
        resp = self._post(f"{ORDENES_URL}onboarding/", self._body_oc(), "no-es-uuid")

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"idempotency_key": [
            "No se pudo registrar la orden de compra. Recarga la página e inténtalo de nuevo."]})
        self.assertEqual(resp["X-Error-Code"], "idempotency_key_invalid")
        self.assertFalse(OrdenCompra.objects.filter(empresa=self.empresa).exists())

    def test_oc_sin_clave_sigue_igual(self):
        """Contrato: sin ``Idempotency-Key`` cada POST es un alta (el front debe mandarla)."""
        for _ in range(2):
            self.assertEqual(self._post(f"{ORDENES_URL}onboarding/", self._body_oc()).status_code, 200)
        self.assertEqual(OrdenCompra.objects.filter(empresa=self.empresa).count(), 2)

    def test_oc_eliminada_no_se_recrea_con_la_misma_clave(self):
        """La OC del primer envío se eliminó (baja lógica): el reintento es el 409 definitivo
        de EC-1031, no otra OC."""
        clave = uuid.uuid4()
        primero = self._post(f"{ORDENES_URL}onboarding/", self._body_oc(), clave)
        oc_id = primero.json()["orden_compra"]["id"]
        self.assertEqual(self.api.delete(f"{ORDENES_URL}{oc_id}/").status_code, 204)

        resp = self._post(f"{ORDENES_URL}onboarding/", self._body_oc(), clave)

        self.assertEqual(resp.status_code, 409, resp.content)
        self.assertEqual(resp.json(), {"detail": "La orden de compra registrada con este envío ya fue eliminada."})
        self.assertEqual(resp["X-Error-Code"], "idempotency_conflict")
        self.assertEqual(list(OrdenCompra.objects.filter(empresa=self.empresa).values_list("id", "activo")), [(oc_id, False)])

    def test_altas_sin_ruta_de_coleccion(self):
        """La base sin ``create``: el router no publica ``POST`` en las colecciones."""
        for url in (ORDENES_URL, RECEPCIONES_URL):
            self.assertEqual(self._post(url, {}, uuid.uuid4()).status_code, 405, url)

    # --- OC desde necesidades ---------------------------------------------------

    def test_desde_necesidades_reintento_con_la_misma_clave(self):
        from compras.models import NecesidadCompra

        necesidad = NecesidadCompra.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, producto=self.producto, cantidad=Decimal("5"),
            pre_orden=self.pre_orden,
        )
        body = {"proveedor": self.proveedor.pk, "necesidades": [necesidad.pk]}
        clave = uuid.uuid4()
        primero = self._post(f"{ORDENES_URL}desde-necesidades/", body, clave)
        self.assertEqual(primero.status_code, 201, primero.content)

        repetido = self._post(f"{ORDENES_URL}desde-necesidades/", body, clave)

        self.assertEqual(repetido.status_code, 201, repetido.content)
        self.assertEqual(repetido.json()["orden_compra"]["id"], primero.json()["orden_compra"]["id"])
        # #1882: nace sin precios ni almacén y la respuesta (también la repetida) ya lo dice.
        for resp in (primero, repetido):
            self.assertEqual(resp.json()["orden_compra"]["faltantes_autorizar"], ["precio", "almacen"])
        self.assertEqual(OrdenCompra.objects.filter(empresa=self.empresa).count(), 1)
        # Sin clave el reintento ya no duplicaba (la necesidad dejó de estar pendiente), pero
        # respondía un 400 que no dice si la primera se aplicó.
        sin_clave = self._post(f"{ORDENES_URL}desde-necesidades/", body)
        self.assertEqual(sin_clave.json(), {"necesidades": "Solo se consolidan necesidades pendientes."})

    # --- alta de recepción (``recepciones/onboarding/``) -------------------------

    def test_recepcion_reintento_con_la_misma_clave_no_recibe_dos_veces(self):
        oc, detalle = self._oc_autorizada()
        clave = uuid.uuid4()
        primero = self._post(RECEPCION_ONBOARDING_URL, self._body_recepcion(oc, detalle), clave)
        self.assertEqual(primero.status_code, 200, primero.content)
        despues_del_alta = self._huella_recepciones()

        repetido = self._post(RECEPCION_ONBOARDING_URL, self._body_recepcion(oc, detalle), clave)

        self.assertEqual(repetido.status_code, 200, repetido.content)
        self.assertEqual(repetido.json()["recepcion"]["id"], primero.json()["recepcion"]["id"])
        self.assertEqual(repetido.json()["detalle"], primero.json()["detalle"])
        # Ni otra recepción, ni otro folio, ni otro movimiento de inventario.
        self.assertEqual(self._huella_recepciones(), despues_del_alta)
        self.assertEqual(Recepcion.objects.filter(orden_compra=oc).count(), 1)

    def test_recepcion_misma_clave_con_otro_body_es_400(self):
        oc, detalle = self._oc_autorizada()
        clave = uuid.uuid4()
        self._post(RECEPCION_ONBOARDING_URL, self._body_recepcion(oc, detalle, "3"), clave)
        antes = self._huella_recepciones()

        resp = self._post(RECEPCION_ONBOARDING_URL, self._body_recepcion(oc, detalle, "4"), clave)

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"idempotency_key": [
            "Esta recepción ya se registró con otros datos. Revisa el listado antes de registrar otra."]})
        self.assertEqual(resp["X-Error-Code"], "idempotency_mismatch")
        self.assertEqual(self._huella_recepciones(), antes)

    def test_la_clave_es_por_accion(self):
        """La misma clave en el alta de OC y en la de recepción no choca: va por acción."""
        oc, detalle = self._oc_autorizada()
        clave = uuid.uuid4()
        self.assertEqual(self._post(f"{ORDENES_URL}onboarding/", self._body_oc(), clave).status_code, 200)
        resp = self._post(RECEPCION_ONBOARDING_URL, self._body_recepcion(oc, detalle), clave)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(Recepcion.objects.filter(orden_compra=oc).count(), 1)

    # --- eliminar OC (``DELETE ordenes/{id}/``, #1850) ------------------------------

    def _oc_borrador(self, folio):
        return OrdenCompra.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, proveedor=self.proveedor, moneda=self.moneda,
            usuario=self.usuario, fecha_oc=timezone.now().date(), almacen=self.almacen,
            estatus=OrdenCompra.EstatusOrdenCompra.BORRADOR, folio=folio,
        )

    def _eliminar(self, oc_id, clave=None):
        headers = {} if clave is None else {"Idempotency-Key": str(clave)}
        return self.api.delete(f"{ORDENES_URL}{oc_id}/", headers=headers)

    def test_eliminar_oc_reintento_con_la_misma_clave_responde_204(self):
        """Sin la clave, el reintento tras una respuesta perdida es un 404 que no dice si la
        baja se aplicó; con ella, el mismo 204 sin otra auditoría."""
        oc = self._oc_borrador("OC-IDEM-B1")
        clave = uuid.uuid4()
        self.assertEqual(self._eliminar(oc.pk, clave).status_code, 204)
        eventos = AuditoriaEvento.objects.filter(empresa=self.empresa).count()

        repetido = self._eliminar(oc.pk, clave)

        self.assertEqual(repetido.status_code, 204, repetido.content)
        self.assertEqual(repetido.content, b"")
        self.assertEqual(AuditoriaEvento.objects.filter(empresa=self.empresa).count(), eventos)
        self.assertFalse(OrdenCompra.objects.get(pk=oc.pk).activo)
        sin_clave = self._eliminar(oc.pk)
        self.assertEqual((sin_clave.status_code, sin_clave.json()), (404, {"detail": "Orden de compra no encontrada."}))

    def test_eliminar_oc_misma_clave_en_otra_orden_es_400(self):
        """La clave queda ligada a la OC de la URL: sobre otra es otro envío y no la borra."""
        primera, segunda = self._oc_borrador("OC-IDEM-B2"), self._oc_borrador("OC-IDEM-B3")
        clave = uuid.uuid4()
        self.assertEqual(self._eliminar(primera.pk, clave).status_code, 204)

        resp = self._eliminar(segunda.pk, clave)

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"idempotency_key": [
            "Esta orden de compra ya se registró con otros datos. Revisa el listado antes de registrar otra."]})
        self.assertEqual(resp["X-Error-Code"], "idempotency_mismatch")
        self.assertTrue(OrdenCompra.objects.get(pk=segunda.pk).activo)

    def test_eliminar_oc_rechazada_no_aparta_la_clave(self):
        """Ni el 400 que se lanza ni el 404 que la baja responde sin lanzar apartan la clave:
        la misma sirve cuando la baja procede."""
        from finanzas.models import ClaveIdempotencia

        oc = self._oc_borrador("OC-IDEM-B4")
        OrdenCompra.objects.filter(pk=oc.pk).update(estatus=OrdenCompra.EstatusOrdenCompra.AUTORIZADA)
        clave = uuid.uuid4()
        self.assertEqual(self._eliminar(oc.pk, clave).status_code, 400)
        inexistente = self._eliminar(oc.pk + 1000, uuid.uuid4())
        self.assertEqual(
            (inexistente.status_code, inexistente.json()), (404, {"detail": "Orden de compra no encontrada."})
        )
        self.assertFalse(ClaveIdempotencia.objects.filter(empresa=self.empresa).exists())

        OrdenCompra.objects.filter(pk=oc.pk).update(estatus=OrdenCompra.EstatusOrdenCompra.BORRADOR)
        self.assertEqual(self._eliminar(oc.pk, clave).status_code, 204)
        self.assertFalse(OrdenCompra.objects.get(pk=oc.pk).activo)


class CalidadInspeccionIdempotenteTests(TestCase):
    """#1850: ``Idempotency-Key`` en ``POST calidad-inspecciones/onboarding/``. Sin la clave,
    el reintento tras una respuesta perdida respondía 400 "La recepción no está en espera de
    calidad", que no dice si la primera se aplicó. Con ella, la misma respuesta (200)
    sin otra inspección ni otra entrada al inventario. Fixture de
    ``CalidadReversaMovimientoPropioTests`` (recepción en calidad de 10 piezas)."""

    CALIDAD_URL = CalidadReversaMovimientoPropioTests.CALIDAD_URL
    TRAMPA = CalidadReversaMovimientoPropioTests.TRAMPA

    @classmethod
    def setUpTestData(cls):
        CalidadReversaMovimientoPropioTests.setUpTestData.__func__(cls)

    def setUp(self):
        CalidadReversaMovimientoPropioTests.setUp(self)
        self.api = APIClient()
        self.api.force_authenticate(self.admin)

    def _body(self, aprobada=6):
        rechazada = 10 - aprobada
        return {
            "recepcion": self.recepcion.pk, "inspector": self.inspectores["a"].pk, "detalle": [{
                "recepcion_detalle": self.renglon.pk, "cantidad_aprobada": str(aprobada),
                "cantidad_rechazada": str(rechazada), "resultado": "rechazo" if rechazada else "liberado",
            }],
        }

    def _post(self, body, clave=None):
        headers = {} if clave is None else {"Idempotency-Key": str(clave)}
        return self.api.post(f"{self.CALIDAD_URL}onboarding/", body, format="json", headers=headers)

    def _escrito(self):
        return (
            CalidadInspeccion.objects.count(), MovimientoInventario.objects.count(),
            AuditoriaEvento.objects.filter(empresa=self.a["empresa"]).count(),
            sorted(Existencia.objects.values_list("pk", "cantidad")),
        )

    def test_reintento_con_la_misma_clave_responde_la_misma_inspeccion(self):
        for aprobada in (6, 0):  # con ENTRADA (y su evento) y sin ninguna
            with self.subTest(aprobada=aprobada):
                CalidadInspeccion.objects.filter(recepcion=self.recepcion).delete()
                Recepcion.objects.filter(pk=self.recepcion.pk).update(estatus=Recepcion.EstatusRecepcion.EN_CALIDAD)
                clave = uuid.uuid4()
                primero = self._post(self._body(aprobada), clave)
                self.assertEqual(primero.status_code, 200, primero.content)
                antes = self._escrito()

                repetido = self._post(self._body(aprobada), clave)

                self.assertEqual(repetido.status_code, 200, repetido.content)
                self.assertEqual(repetido.json(), primero.json())
                self.assertEqual(primero.json()["movimiento_id"] is None, aprobada == 0)
                self.assertEqual(primero.json()["movimiento_inventario_id"] is None, aprobada == 0)
                self.assertEqual(self._escrito(), antes)

    def test_sin_clave_el_reintento_sigue_siendo_400(self):
        self.assertEqual(self._post(self._body()).status_code, 200)

        resp = self._post(self._body())

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"estatus": "La recepción no está en espera de calidad."})

    def test_misma_clave_con_otro_body_es_400_y_no_escribe(self):
        clave = uuid.uuid4()
        self.assertEqual(self._post(self._body(6), clave).status_code, 200)
        antes = self._escrito()

        resp = self._post(self._body(5), clave)

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"idempotency_key": [
            "Esta inspección ya se registró con otros datos. Revisa el listado antes de registrar otra."]})
        self.assertEqual(resp["X-Error-Code"], "idempotency_mismatch")
        self.assertEqual(self._escrito(), antes)

    def test_la_repeticion_responde_el_estado_actual(self):
        """Revertida después del alta: el reintento responde la inspección anulada, no otra."""
        clave = uuid.uuid4()
        primero = self._post(self._body(6), clave)
        inspeccion = CalidadInspeccion.objects.get(pk=primero.json()["calidad_inspeccion"]["id"])
        revertir = self.api.post(
            f"{self.CALIDAD_URL}{inspeccion.pk}/revertir/", {"motivo": "Liberada por error"}, format="json",
        )
        self.assertEqual(revertir.status_code, 200, revertir.content)

        repetido = self._post(self._body(6), clave)

        self.assertEqual(repetido.status_code, 200, repetido.content)
        self.assertEqual(repetido.json()["calidad_inspeccion"]["id"], inspeccion.pk)
        self.assertEqual(repetido.json()["calidad_inspeccion"]["estado"], CalidadInspeccion.ESTADO_ANULADA)
        self.assertEqual(repetido.json()["movimiento_id"], primero.json()["movimiento_id"])
        self.assertEqual(CalidadInspeccion.objects.filter(recepcion=self.recepcion).count(), 1)

    def test_rechazada_no_aparta_la_clave(self):
        clave = uuid.uuid4()
        malo = self._body(6)
        malo["detalle"][0]["cantidad_rechazada"] = "5"  # 11 de 10 recibidas
        self.assertEqual(self._post(malo, clave).status_code, 400)

        resp = self._post(self._body(6), clave)

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(CalidadInspeccion.objects.filter(recepcion=self.recepcion).count(), 1)

    def test_la_clave_no_salta_el_permiso(self):
        """Sin ``C-`` de recepciones: 403 antes de reservar la clave."""
        from finanzas.models import ClaveIdempotencia

        sin_permiso = Usuario.objects.create(
            username="sinperm@1850.test", email="sinperm@1850.test", empresa=self.a["empresa"],
            sucursal_default=self.a["sucursal"],
        )
        api = APIClient()
        api.force_authenticate(sin_permiso)
        resp = api.post(
            f"{self.CALIDAD_URL}onboarding/", self._body(), format="json", headers={"Idempotency-Key": str(uuid.uuid4())}
        )
        self.assertEqual(resp.status_code, 403, resp.content)
        self.assertFalse(ClaveIdempotencia.objects.exists())


class CalidadTotalesYRechazoParcialTests(TestCase):
    """Verificación de Compras (11 dic 2026), por el flujo real de la API:

    - Hallazgo 6: inspeccionar menos de lo recibido cerraba la recepción (RC-00083: 0
      aprobadas + 2 rechazadas de 3) y la pieza restante no entraba al inventario ni
      quedaba para devolver. Ahora aprobada + rechazada deben sumar lo recibido.
    - Hallazgo 5: aprobar 5 y rechazar 1 del mismo SKU (el front lo manda como
      ``liberado`` con ``cantidad_rechazada``) dejaba la pieza rechazada sin poder
      devolverse: "No hay nada rechazado ni en cuarentena pendiente de devolver."

    Fixture de ``DevolucionProveedorAltaYCancelacion1407Tests`` (serie DVP incluida)."""

    CALIDAD_URL = DevolucionProveedorContratoTests.CALIDAD_URL
    DEVOLUCIONES_URL = DevolucionProveedorContratoTests.URL

    @classmethod
    def setUpTestData(cls):
        DevolucionProveedorAltaYCancelacion1407Tests.setUpTestData.__func__(cls)
        a = cls.a
        cls.admin = Usuario.objects.create(
            username="admin@parcial.test", email="admin@parcial.test", empresa=a["empresa"],
            sucursal_default=a["sucursal"], is_admin_empresa=True,
        )

    def setUp(self):
        self.api = APIClient()
        self.api.force_authenticate(self.admin)

    def _recepcion_en_calidad(self, recibida):
        a = self.a
        oc = OrdenCompra.objects.create(
            empresa=a["empresa"], sucursal=a["sucursal"], proveedor=a["proveedor"], moneda=self.moneda,
            usuario=a["usuario"], fecha_oc=timezone.now().date(), estatus=OrdenCompra.EstatusOrdenCompra.AUTORIZADA,
        )
        linea = OrdenCompraDetalle.objects.create(
            orden_compra=oc, producto=a["producto"], sucursal=a["sucursal"], cantidad=10, precio=10, importe=100,
        )
        recepcion = Recepcion.objects.create(
            empresa=a["empresa"], sucursal=a["sucursal"], proveedor=a["proveedor"], almacen=a["almacen"],
            usuario=a["usuario"], orden_compra=oc, tipo_origen=Recepcion.TipoOrigen.ORDEN_COMPRA,
            folio=f"RC-PARCIAL-{Recepcion.objects.count() + 1}", fecha_recepcion=timezone.now(),
            estatus=Recepcion.EstatusRecepcion.EN_CALIDAD,
        )
        renglon = RecepcionDetalle.objects.create(
            recepcion=recepcion, producto=a["producto"], orden_compra_detalle=linea, cantidad_recibida=recibida,
        )
        return recepcion, renglon

    def _inspeccionar(self, recepcion, renglon, aprobada, rechazada, resultado):
        return self.api.post(f"{self.CALIDAD_URL}onboarding/", {
            "recepcion": recepcion.pk, "inspector": self.inspectores["a"].pk, "detalle": [{
                "recepcion_detalle": renglon.pk, "cantidad_aprobada": str(aprobada),
                "cantidad_rechazada": str(rechazada), "resultado": resultado,
            }],
        }, format="json")

    def _existencia(self):
        return sum(Existencia.objects.filter(
            producto=self.a["producto"], almacen=self.a["almacen"]).values_list("cantidad", flat=True), Decimal("0"))

    # --- hallazgo 6: lo inspeccionado debe sumar lo recibido ----------------------

    def test_no_cierra_si_lo_inspeccionado_no_suma_lo_recibido(self):
        recepcion, renglon = self._recepcion_en_calidad(3)

        resp = self._inspeccionar(recepcion, renglon, 0, 2, "rechazo")

        self.assertEqual(resp.status_code, 400, resp.content[:300])
        self.assertEqual(resp.json(), {"detalle": (
            f"El renglón {renglon.pk} inspecciona menos de lo recibido: aprobada + rechazada deben sumar 3.")})
        recepcion.refresh_from_db()
        self.assertEqual(recepcion.estatus, Recepcion.EstatusRecepcion.EN_CALIDAD)
        self.assertFalse(CalidadInspeccion.objects.filter(recepcion=recepcion).exists())

        # Con las 3 piezas cierra como siempre.
        resp = self._inspeccionar(recepcion, renglon, 0, 3, "rechazo")
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        recepcion.refresh_from_db()
        self.assertEqual(recepcion.estatus, Recepcion.EstatusRecepcion.CERRADA)

    def test_las_validaciones_previas_siguen(self):
        recepcion, renglon = self._recepcion_en_calidad(3)
        for aprobada, rechazada, mensaje in (
            (2, 2, f"El renglón {renglon.pk} inspecciona más de lo recibido."),
            (0, 0, f"El renglón {renglon.pk} necesita cantidad_aprobada o cantidad_rechazada mayor a 0."),
        ):
            with self.subTest(aprobada=aprobada, rechazada=rechazada):
                resp = self._inspeccionar(recepcion, renglon, aprobada, rechazada, "liberado")
                self.assertEqual((resp.status_code, resp.json()), (400, {"detalle": mensaje}))

    def test_con_mas_de_dos_decimales_se_compara_truncado(self):
        """Calidad guarda 2 decimales y la recepción 4: lo recibido se compara truncado a
        2, para no dejar sin inspeccionar un renglón que no puede sumar exacto."""
        recepcion, renglon = self._recepcion_en_calidad(Decimal("2.3456"))

        menos = self._inspeccionar(recepcion, renglon, "2.33", "0", "liberado")
        self.assertEqual(menos.status_code, 400, menos.content[:300])
        self.assertEqual(menos.json(), {"detalle": (
            f"El renglón {renglon.pk} inspecciona menos de lo recibido: aprobada + rechazada deben sumar 2.34.")})

        resp = self._inspeccionar(recepcion, renglon, "2.34", "0", "liberado")
        self.assertEqual(resp.status_code, 200, resp.content[:300])

    # --- hallazgo 5: rechazo parcial dentro de un renglón liberado ------------------

    def test_rechazo_parcial_en_un_renglon_liberado_se_puede_devolver(self):
        for resultado in ("liberado", "concesion_cc", "concesion lazzar"):
            with self.subTest(resultado=resultado):
                recepcion, renglon = self._recepcion_en_calidad(6)
                antes = self._existencia()
                resp = self._inspeccionar(recepcion, renglon, 5, 1, resultado)
                self.assertEqual(resp.status_code, 200, resp.content[:300])
                inspeccion_id = resp.json()["calidad_inspeccion"]["id"]
                # Solo lo aprobado entra al inventario; la pieza rechazada queda para devolver.
                self.assertEqual(self._existencia() - antes, Decimal("5"))

                pendientes = self.api.get(
                    f"{self.DEVOLUCIONES_URL}pendientes/", {"calidad_inspeccion": inspeccion_id}).json()
                self.assertEqual([(p["resultado"], p["cantidad_pendiente"]) for p in pendientes],
                                 [(resultado, "1.0000")])
                listado = self.api.get(self.CALIDAD_URL, {"devolucion_pendiente": "true"}).json()
                self.assertIn(inspeccion_id, {i["id"] for i in listado})

                dev = self.api.post(self.DEVOLUCIONES_URL, {
                    "calidad_inspeccion": inspeccion_id, "motivo": "Defecto"}, format="json")
                self.assertEqual(dev.status_code, 201, dev.content[:300])
                self.assertEqual([d["cantidad"] for d in dev.json()["detalles"]], ["1.0000"])
                self.assertEqual(Decimal(dev.json()["total"]), Decimal("10.00"))  # 1 × $10 de la OC
                # La SALIDA es de delta 0: lo rechazado nunca entró.
                self.assertEqual(self._existencia() - antes, Decimal("5"))
                self.assertEqual(self.api.get(
                    f"{self.DEVOLUCIONES_URL}pendientes/", {"calidad_inspeccion": inspeccion_id}).json(), [])

    def test_liberado_sin_rechazo_sigue_sin_devolucion(self):
        recepcion, renglon = self._recepcion_en_calidad(6)
        resp = self._inspeccionar(recepcion, renglon, 6, 0, "liberado")
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        inspeccion_id = resp.json()["calidad_inspeccion"]["id"]

        self.assertEqual(self.api.get(
            f"{self.DEVOLUCIONES_URL}pendientes/", {"calidad_inspeccion": inspeccion_id}).json(), [])
        dev = self.api.post(self.DEVOLUCIONES_URL, {"calidad_inspeccion": inspeccion_id, "motivo": "x"}, format="json")
        self.assertEqual(dev.json(), {"detalles": "No hay nada rechazado ni en cuarentena pendiente de devolver."})


class CalidadAuditoriaExternaTests(TestCase):
    """Casilla «Auditoría externa» del onboarding de calidad: confirma la auditoría y acepta
    toda la mercancía. Sin ``detalle`` libera lo recibido de cada renglón; con él, todo
    debe ir ``liberado`` y sin rechazo. El inspector sigue siendo obligatorio.

    Fixture de ``CalidadTotalesYRechazoParcialTests``."""

    CALIDAD_URL = CalidadTotalesYRechazoParcialTests.CALIDAD_URL
    _recepcion_en_calidad = CalidadTotalesYRechazoParcialTests._recepcion_en_calidad
    _inspeccionar = CalidadTotalesYRechazoParcialTests._inspeccionar
    _existencia = CalidadTotalesYRechazoParcialTests._existencia

    @classmethod
    def setUpTestData(cls):
        CalidadTotalesYRechazoParcialTests.setUpTestData.__func__(cls)

    def setUp(self):
        self.api = APIClient()
        self.api.force_authenticate(self.admin)

    def _auditoria(self, recepcion, **extra):
        return self.api.post(f"{self.CALIDAD_URL}onboarding/", {
            "recepcion": recepcion.pk, "inspector": self.inspectores["a"].pk, "auditoria_externa": True, **extra,
        }, format="json")

    def _sin_escribir(self, recepcion):
        recepcion.refresh_from_db()
        self.assertEqual(recepcion.estatus, Recepcion.EstatusRecepcion.EN_CALIDAD)
        self.assertFalse(CalidadInspeccion.objects.filter(recepcion=recepcion).exists())

    def test_sin_renglones_acepta_todo_lo_recibido(self):
        recepcion, renglon = self._recepcion_en_calidad(6)
        # Segundo renglón con 4 decimales: se acepta truncado a 2, como compara la regla.
        otro = RecepcionDetalle.objects.create(
            recepcion=recepcion, producto=self.a["producto"], orden_compra_detalle=renglon.orden_compra_detalle,
            cantidad_recibida=Decimal("2.3456"),
        )
        antes = self._existencia()

        resp = self._auditoria(recepcion)

        self.assertEqual(resp.status_code, 200, resp.content[:300])
        cuerpo = resp.json()
        inspeccion = cuerpo["calidad_inspeccion"]
        self.assertIs(inspeccion["auditoria_externa"], True)
        self.assertEqual(inspeccion["estado"], "aprobada")
        self.assertEqual(
            [(d["recepcion_detalle"], d["cantidad_aprobada"], d["cantidad_rechazada"], d["resultado"])
             for d in inspeccion["detalles"]],
            [(renglon.pk, "6.00", "0.00", "liberado"), (otro.pk, "2.34", "0.00", "liberado")],
        )
        self.assertIsNotNone(cuerpo["movimiento_inventario_id"])
        self.assertEqual(self._existencia() - antes, Decimal("8.34"))
        recepcion.refresh_from_db()
        self.assertEqual(recepcion.estatus, Recepcion.EstatusRecepcion.CERRADA)
        self.assertTrue(CalidadInspeccion.objects.get(pk=inspeccion["id"]).auditoria_externa)
        # Detalle y listado la traen igual.
        self.assertIs(self.api.get(f"{self.CALIDAD_URL}{inspeccion['id']}/").json()["auditoria_externa"], True)

    def test_detalle_vacio_es_como_sin_renglones(self):
        recepcion, renglon = self._recepcion_en_calidad(3)

        resp = self._auditoria(recepcion, detalle=[])

        self.assertEqual(resp.status_code, 200, resp.content[:300])
        self.assertEqual([(d["cantidad_aprobada"], d["resultado"]) for d in resp.json()["calidad_inspeccion"]["detalles"]],
                         [("3.00", "liberado")])

    def test_con_renglones_todos_liberados_pasa(self):
        recepcion, renglon = self._recepcion_en_calidad(4)

        resp = self._auditoria(recepcion, detalle=[{
            "recepcion_detalle": renglon.pk, "cantidad_aprobada": "4", "cantidad_rechazada": "0", "resultado": "liberado",
        }])

        self.assertEqual(resp.status_code, 200, resp.content[:300])
        self.assertIs(resp.json()["calidad_inspeccion"]["auditoria_externa"], True)

    def test_no_admite_rechazo_ni_otro_resultado(self):
        recepcion, renglon = self._recepcion_en_calidad(4)
        mensaje = (
            f"Con auditoría externa se acepta toda la mercancía: el renglón {renglon.pk} debe ir liberado "
            "y sin cantidad rechazada. Quita la casilla para rechazar."
        )
        for aprobada, rechazada, resultado in ((3, 1, "liberado"), (0, 4, "rechazo"), (4, 0, "concesion_cc"),
                                               (4, 0, "cuarentena")):
            with self.subTest(resultado=resultado, rechazada=rechazada):
                resp = self._auditoria(recepcion, detalle=[{
                    "recepcion_detalle": renglon.pk, "cantidad_aprobada": str(aprobada),
                    "cantidad_rechazada": str(rechazada), "resultado": resultado,
                }])
                self.assertEqual((resp.status_code, resp.json()), (400, {"detalle": mensaje}))
                self._sin_escribir(recepcion)

    def test_las_reglas_de_siempre_siguen_con_la_casilla(self):
        recepcion, renglon = self._recepcion_en_calidad(4)
        # Menos de lo recibido: la regla de suma (verificación del 11 dic) aplica igual.
        resp = self._auditoria(recepcion, detalle=[{
            "recepcion_detalle": renglon.pk, "cantidad_aprobada": "3", "cantidad_rechazada": "0", "resultado": "liberado",
        }])
        self.assertEqual(resp.status_code, 400, resp.content[:300])
        self._sin_escribir(recepcion)
        # El inspector sigue siendo obligatorio.
        resp = self.api.post(f"{self.CALIDAD_URL}onboarding/", {
            "recepcion": recepcion.pk, "auditoria_externa": True}, format="json")
        self.assertEqual(resp.status_code, 400, resp.content[:300])
        self.assertIn("inspector", resp.json())
        self._sin_escribir(recepcion)
        # Una recepción ya cerrada no admite otra inspección.
        self.assertEqual(self._auditoria(recepcion).status_code, 200)
        resp = self._auditoria(recepcion)
        self.assertEqual((resp.status_code, resp.json()), (400, {"estatus": "La recepción no está en espera de calidad."}))

    def test_sin_casilla_todo_sigue_igual(self):
        from compras.api.serializers import CalidadInspeccionInputSerializer

        recepcion, renglon = self._recepcion_en_calidad(5)
        # ``detalle`` sigue obligatorio sin la casilla, con el mensaje de DRF.
        resp = self.api.post(f"{self.CALIDAD_URL}onboarding/", {
            "recepcion": recepcion.pk, "inspector": self.inspectores["a"].pk}, format="json")
        self.assertEqual(resp.status_code, 400, resp.content[:300])
        self.assertEqual(resp.json(), {"detalle": [str(
            CalidadInspeccionInputSerializer().fields["detalle"].error_messages["required"])]})
        self._sin_escribir(recepcion)
        # Con ``false`` explícito o sin mandarla, la inspección queda sin la marca y admite rechazos.
        resp = self._inspeccionar(recepcion, renglon, 4, 1, "liberado")
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        self.assertIs(resp.json()["calidad_inspeccion"]["auditoria_externa"], False)

    def test_mismas_consultas_que_capturar_los_renglones(self):
        """Prioridad 1 (velocidad): sin renglones no agrega consultas al alta."""
        manual, renglon = self._recepcion_en_calidad(6)
        auditoria, _ = self._recepcion_en_calidad(6)
        with CaptureQueriesContext(connection) as capturado_manual:
            self.assertEqual(self._inspeccionar(manual, renglon, 6, 0, "liberado").status_code, 200)
        with CaptureQueriesContext(connection) as capturado_auditoria:
            self.assertEqual(self._auditoria(auditoria).status_code, 200)
        self.assertLessEqual(len(capturado_auditoria), len(capturado_manual))


class OrdenCompraRenglonesConColorTests(TestCase):
    """EC-1155: la OC de materia prima que nace de necesidades con color se puede
    preciar y autorizar (de un renglón con variante se editan precio y cantidad, no la
    variante), y editar una OC no suelta las necesidades de sus renglones."""

    @classmethod
    def setUpTestData(cls):
        from nucleo.models import UnidadMedida
        from produccion.models import PreOrdenProduccion

        cls.empresa = Empresa.objects.create(codigo="acme-col", razon_social="ACME Color SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="COL", nombre="COL")
        cls.almacen = Almacen.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, codigo="MP", nombre="MP")
        for tipo, serie in (
            ("ORDEN_COMPRA", "OC"), ("ORDEN_COMPRA_PT", "O"), ("RECEPCION", "RC"), ("ORDEN_PRODUCCION", "OP"),
        ):
            SerieFolio.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, tipo_documento=tipo, serie=serie)
        cls.proveedor = Proveedor.objects.create(
            empresa=cls.empresa, nombre="Telas", codigo="P1", razon_social="Telas SA",
            moneda=Moneda.objects.create(codigo_iso="MXN", nombre="Peso"),
            sat_regimen_fiscal=SatRegimenFiscal.objects.create(codigo="601", descripcion="General"),
            sat_forma_pago=SatFormaPago.objects.create(codigo="03", descripcion="Transferencia"),
            sat_metodo_pago=SatMetodoPago.objects.create(codigo="PUE", descripcion="Una exhibición"),
        )
        cls.metro = UnidadMedida.objects.create(clave="mtr", nombre="Metro")
        UnidadMedida.objects.create(clave="pz", nombre="Pieza")
        mp = TipoProducto.objects.get_or_create(codigo="MP", defaults={"nombre": "Materia prima"})[0]
        cls.negro, cls.gris = [
            Color.objects.create(nombre=nombre, codigo=nombre[:3], codigo_hex="#000000") for nombre in ("NEGRO", "GRIS")
        ]
        cls.tela = Producto.objects.create(tipo=mp, empresa=cls.empresa, nombre="SHIFON", unidad_medida=cls.metro)
        cls.hilo = Producto.objects.create(tipo=mp, empresa=cls.empresa, nombre="HILO", unidad_medida=cls.metro)
        cls.tela_negra, cls.tela_gris = [
            ProductoVariante.objects.create(
                producto=cls.tela, empresa=cls.empresa, color=color, sku=f"SHI-{color.codigo}", precio_base="1",
            )
            for color in (cls.negro, cls.gris)
        ]
        cls.playera = ProductoVariante.objects.create(
            producto=Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="PLAYERA"),
            empresa=cls.empresa, color=cls.negro, sku="PLA-NEG", precio_base="1",
        )
        cls.usuario = Usuario.objects.create(
            username="col", email="col@acme.test", empresa=cls.empresa, sucursal_default=cls.sucursal,
            is_admin_empresa=True,
        )
        cls.pre = PreOrdenProduccion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, origen="resurtido",
            estatus=PreOrdenProduccion.Estatus.EN_COMPRA,
        )

    def setUp(self):
        self.api = APIClient()
        self.api.force_authenticate(user=self.usuario)

    def _desde_necesidades(self, *materiales, cantidad="5"):
        """OC de necesidades de ``materiales`` (una variante o, sin color, el producto)."""
        from compras.models import NecesidadCompra

        ids = [
            NecesidadCompra.objects.create(
                empresa=self.empresa, sucursal=self.sucursal, pre_orden=self.pre, cantidad=Decimal(cantidad),
                producto=getattr(m, "producto", m), producto_variante=m if isinstance(m, ProductoVariante) else None,
            ).pk
            for m in materiales
        ]
        resp = self.api.post(
            f"{ORDENES_URL}desde-necesidades/", {"proveedor": self.proveedor.pk, "necesidades": ids}, format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        return resp.json()["orden_compra"]["id"]

    def _linea(self, material, cantidad=5, precio="45.50", **extra):
        """Un renglón como lo manda el frontend: ``producto_variante`` o ``producto``, sin id."""
        llave = "producto_variante" if isinstance(material, ProductoVariante) else "producto"
        return {llave: material.pk, "cantidad": cantidad, "precio": precio, "descripcion": "Tela", **extra}

    def _editar(self, oc_id, *lineas, via="put", header=None):
        header = {"almacen": self.almacen.pk, **(header or {})}
        if via == "put":  # encabezado plano y ``detalles``: el cuerpo del frontend
            return self.api.put(f"{ORDENES_URL}{oc_id}/", {**header, "detalles": list(lineas)}, format="json")
        return self.api.post(
            f"{ORDENES_URL}onboarding/",
            {"orden_compra_id": oc_id, "orden_compra": header, "detalle": list(lineas)}, format="json",
        )

    def _renglones(self, oc_id):
        return list(
            OrdenCompraDetalle.objects.filter(orden_compra_id=oc_id).order_by("id")
            .values_list("producto_id", "producto_variante_id", "cantidad", "precio")
        )

    # --- variante en una OC de materia prima -------------------------------------------

    def test_oc_de_necesidades_con_color_se_precia_y_autoriza(self):
        for via in ("put", "onboarding"):
            with self.subTest(via=via):
                oc_id = self._desde_necesidades(self.tela_negra)
                resp = self._editar(oc_id, self._linea(self.tela_negra, 8), via=via)
                self.assertEqual(resp.status_code, 200, resp.content)
                self.assertEqual(resp.json()["orden_compra"]["faltantes_autorizar"], [])
                self.assertEqual(
                    self._renglones(oc_id), [(self.tela.pk, self.tela_negra.pk, 8, Decimal("45.50"))],
                )
                resp = self.api.post(f"{ORDENES_URL}{oc_id}/aceptar/", {}, format="json")
                self.assertEqual(resp.status_code, 200, resp.content)

    def test_cambiar_la_variante_de_un_renglon_es_400(self):
        solo_negra = (self.tela_negra,)
        casos = {
            "a otra variante": (solo_negra, [self._linea(self.tela_gris)], "El renglón #1 trae SKU"),
            "quitarla": (solo_negra, [self._linea(self.tela)], "El renglón #1 cambia la variante"),
            "a otra de la orden": (
                (self.tela_negra, self.tela_gris), [self._linea(self.tela_negra), self._linea(self.tela_negra)],
                "El renglón #2 cambia la variante",
            ),
            "ponerla en el renglón sin color": (
                (self.tela_negra, self.tela), [self._linea(self.tela_negra), self._linea(self.tela_negra)],
                "El renglón #2 cambia la variante",
            ),
        }
        for caso, (materiales, lineas, mensaje) in casos.items():
            oc_id = self._desde_necesidades(*materiales)
            antes = self._renglones(oc_id)
            for via in ("put", "onboarding"):
                with self.subTest(caso=caso, via=via):
                    resp = self._editar(oc_id, *lineas, via=via)
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertIn(mensaje, resp.json()["detalle"])
                    self.assertEqual(self._renglones(oc_id), antes)

    def test_agregar_variante_nueva_a_oc_de_mp_es_400(self):
        oc_id = self._desde_necesidades(self.tela_negra)
        resp = self._editar(oc_id, self._linea(self.tela_negra), self._linea(self.tela_gris))
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"detalle": (
            "El renglón #2 trae SKU: en una OC de materia prima los renglones van por producto.")})

    def test_oc_manual_de_mp_con_variante_sigue_en_400(self):
        resp = self.api.post(f"{ORDENES_URL}onboarding/", {
            "orden_compra": {"proveedor": self.proveedor.pk, "tipo_compra": "MP"},
            "detalle": [self._linea(self.tela_negra)],
        }, format="json")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"detalle": (
            "El renglón #1 trae SKU: en una OC de materia prima los renglones van por producto.")})
        self.assertFalse(OrdenCompra.objects.exists())

    def test_pasar_de_pt_a_mp_reenviando_los_sku_sigue_en_400(self):
        """La excepción es de una OC que ya era de materia prima."""
        resp = self.api.post(f"{ORDENES_URL}onboarding/", {
            "orden_compra": {"proveedor": self.proveedor.pk, "tipo_compra": "PT"},
            "detalle": [self._linea(self.playera)],
        }, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        oc_id = resp.json()["orden_compra"]["id"]
        resp = self._editar(oc_id, self._linea(self.playera), header={"tipo_compra": "MP"})
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("trae SKU", resp.json()["detalle"])

    # --- la edición conserva los renglones y sus necesidades --------------------------------

    def _ligas(self, oc_id):
        """``{(producto, variante) de la necesidad: id de su renglón}``."""
        from compras.models import NecesidadCompra

        return {
            (n.producto_id, n.producto_variante_id): n.orden_compra_detalle_id
            for n in NecesidadCompra.objects.filter(orden_compra_id=oc_id)
        }

    def _recibir_todo(self, oc_id):
        lineas = OrdenCompraDetalle.objects.filter(orden_compra_id=oc_id).order_by("id")
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.api.post(RECEPCION_ONBOARDING_URL, {
                "recepcion": {"orden_compra": oc_id, "almacen": self.almacen.pk, "serie_codigo": "RC"},
                "detalle": [{"orden_compra_detalle": d.pk, "cantidad_recibida": str(d.cantidad)} for d in lineas],
            }, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        return Recepcion.objects.get(orden_compra_id=oc_id)

    def test_editar_conserva_las_necesidades_y_se_marcan_recibidas(self):
        """Precio, cantidad, un renglón de más y otro de menos; con y sin color."""
        from compras.models import NecesidadCompra

        for via in ("put", "onboarding"):
            with self.subTest(via=via):
                oc_id = self._desde_necesidades(self.tela_negra, self.tela_gris, self.hilo)
                ligas = self._ligas(oc_id)
                self.assertNotIn(None, ligas.values())
                # En otro orden, con precio y cantidad nuevos, y uno agregado sin color.
                resp = self._editar(
                    oc_id, self._linea(self.hilo, 7), self._linea(self.tela_gris, 6), self._linea(self.tela_negra, 9),
                    self._linea(self.tela, 2), via=via,
                )
                self.assertEqual(resp.status_code, 200, resp.content)
                self.assertEqual(self._ligas(oc_id), ligas)
                self.assertEqual({d["id"] for d in resp.json()["detalle"]} & set(ligas.values()), set(ligas.values()))
                # Quitar el agregado y repetir los demás tampoco las suelta.
                resp = self._editar(
                    oc_id, self._linea(self.tela_negra, 9), self._linea(self.tela_gris, 6), self._linea(self.hilo, 7),
                    via=via,
                )
                self.assertEqual(resp.status_code, 200, resp.content)
                self.assertEqual(self._ligas(oc_id), ligas)
                self.assertEqual(len(self._renglones(oc_id)), 3)
                self.assertEqual(self.api.post(f"{ORDENES_URL}{oc_id}/aceptar/", {}, format="json").status_code, 200)
                self._recibir_todo(oc_id)
                self.assertEqual(
                    set(NecesidadCompra.objects.filter(orden_compra_id=oc_id).values_list("estatus", "cantidad_recibida")),
                    {("recibida", Decimal("5"))},
                )

    def test_quitar_un_renglon_regresa_su_necesidad_a_pendiente(self):
        """Como al cancelar la OC: sin OC ni renglón, se puede pedir en otra. Las de los
        demás renglones siguen ligadas."""
        for via in ("put", "onboarding"):
            with self.subTest(via=via):
                oc_id = self._desde_necesidades(self.tela_negra, self.hilo)
                ligas = self._ligas(oc_id)
                quitada = self.pre.necesidades.get(orden_compra_id=oc_id, producto=self.tela)
                # Lo que ya no hacía falta no se vuelve a pedir.
                self.pre.necesidades.filter(pk=quitada.pk).update(sobrante=2)

                with mock.patch("produccion.services.pre_orden_service.recalcular_ids") as recalcular, \
                        self.captureOnCommitCallbacks(execute=True):
                    resp = self._editar(oc_id, self._linea(self.hilo, 9), via=via)
                self.assertEqual(resp.status_code, 200, resp.content)
                recalcular.assert_called_once_with([self.pre.pk])

                quitada.refresh_from_db()
                self.assertEqual(
                    (quitada.estatus, quitada.orden_compra_id, quitada.orden_compra_detalle_id, quitada.cantidad,
                     quitada.sobrante),
                    ("pendiente", None, None, Decimal("3"), Decimal("0")),
                )
                self.assertEqual(self._ligas(oc_id), {(self.hilo.pk, None): ligas[(self.hilo.pk, None)]})
                self.assertEqual(
                    self.pre.necesidades.get(orden_compra_id=oc_id).estatus, "en_oc",
                )
                # Otra vez en necesidades de compra, y se pide en otra OC.
                agrupadas = self.api.get("/api/v1/compras/necesidades/agrupadas/").json()
                self.assertEqual(
                    [(f["variante"], [n["id"] for n in f["necesidades"]]) for f in agrupadas],
                    [(self.tela_negra.pk, [quitada.pk])],
                )
                resp = self.api.post(f"{ORDENES_URL}desde-necesidades/", {
                    "proveedor": self.proveedor.pk, "necesidades": [quitada.pk]}, format="json")
                self.assertEqual(resp.status_code, 201, resp.content)

    def test_quitar_un_renglon_con_pre_orden_cerrada_cancela_su_necesidad(self):
        from produccion.models import PreOrdenProduccion

        oc_id = self._desde_necesidades(self.tela_negra, self.hilo)
        quitada = self.pre.necesidades.get(producto=self.tela)
        PreOrdenProduccion.objects.filter(pk=self.pre.pk).update(estatus=PreOrdenProduccion.Estatus.CONVERTIDA)
        self.assertEqual(self._editar(oc_id, self._linea(self.hilo)).status_code, 200)
        quitada.refresh_from_db()
        self.assertEqual(quitada.estatus, "cancelada")
        self.assertEqual(self.pre.necesidades.get(producto=self.hilo).estatus, "en_oc")

    def test_quitar_un_renglon_sin_necesidad_no_toca_ninguna(self):
        oc_id = self._desde_necesidades(self.tela_negra)
        self._editar(oc_id, self._linea(self.tela_negra), self._linea(self.hilo, 4))
        antes = list(self.pre.necesidades.values())
        with mock.patch("produccion.services.pre_orden_service.recalcular_ids") as recalcular, \
                self.captureOnCommitCallbacks(execute=True):
            resp = self._editar(oc_id, self._linea(self.tela_negra))
        self.assertEqual(resp.status_code, 200, resp.content)
        recalcular.assert_not_called()
        self.assertEqual(self._renglones(oc_id), [(self.tela.pk, self.tela_negra.pk, 5, Decimal("45.50"))])
        self.assertEqual(list(self.pre.necesidades.values()), antes)

    def test_renglones_repetidos_se_casan_por_id_o_por_su_necesidad(self):
        oc_id = self._desde_necesidades(self.hilo)
        ligado = self._ligas(oc_id)[(self.hilo.pk, None)]
        libre = OrdenCompraDetalle.objects.create(
            orden_compra_id=oc_id, producto=self.hilo, sucursal=self.sucursal, cantidad=1, precio=1,
        ).pk

        def cantidades():
            return dict(OrdenCompraDetalle.objects.filter(orden_compra_id=oc_id).values_list("id", "cantidad"))

        # Con ``id``, cada uno el suyo aunque cambien de orden; sin él, en el orden guardado.
        self._editar(oc_id, self._linea(self.hilo, 20, id=libre), self._linea(self.hilo, 10, id=ligado))
        self.assertEqual(cantidades(), {ligado: 10, libre: 20})
        self._editar(oc_id, self._linea(self.hilo, 11), self._linea(self.hilo, 21))
        self.assertEqual(cantidades(), {ligado: 11, libre: 21})
        # Un ``id`` que no es de la orden se ignora.
        self.assertEqual(self._editar(oc_id, self._linea(self.hilo, 12, id=0), self._linea(self.hilo, 22)).status_code, 200)
        self.assertEqual(cantidades(), {ligado: 12, libre: 22})
        # Queda uno: el que tiene la necesidad, aunque se haya creado después.
        nuevo = OrdenCompraDetalle.objects.create(
            orden_compra_id=oc_id, producto=self.hilo, sucursal=self.sucursal, cantidad=3, precio=1,
        ).pk
        self.pre.necesidades.filter(orden_compra_id=oc_id).update(orden_compra_detalle=nuevo)
        self._editar(oc_id, self._linea(self.hilo, 30))
        self.assertEqual(cantidades(), {nuevo: 30})
        self.assertEqual(self._ligas(oc_id), {(self.hilo.pk, None): nuevo})

    def test_historial_solo_de_los_renglones_que_cambian(self):
        oc_id = self._desde_necesidades(self.tela_negra, self.hilo)
        self._editar(oc_id, self._linea(self.tela_negra), self._linea(self.hilo))

        def historial():
            return list(OrdenCompraDetalle.history.filter(orden_compra_id=oc_id).order_by("history_id")
                        .values_list("producto_id", "history_type"))

        antes = historial()
        self._editar(oc_id, self._linea(self.tela_negra, 6), self._linea(self.hilo))
        self.assertEqual(historial(), antes + [(self.tela.pk, "~")])

    def test_oc_de_pt_editada_conserva_sus_renglones(self):
        resp = self.api.post(f"{ORDENES_URL}onboarding/", {
            "orden_compra": {"proveedor": self.proveedor.pk, "tipo_compra": "PT"},
            "detalle": [self._linea(self.playera)],
        }, format="json")
        oc_id, renglon = resp.json()["orden_compra"]["id"], resp.json()["detalle"][0]["id"]
        resp = self._editar(oc_id, self._linea(self.playera, 9, "7.00"))
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual([(d["id"], d["cantidad"], d["precio"]) for d in resp.json()["detalle"]], [(renglon, 9, "7.00")])
        self.assertEqual(resp.json()["orden_compra"]["subtotal"], "63.00")

    def test_consultas_de_la_edicion_no_crecen_con_los_renglones(self):
        def consultas(n):
            resp = self.api.post(f"{ORDENES_URL}onboarding/", {
                "orden_compra": {"proveedor": self.proveedor.pk}, "detalle": [self._linea(self.hilo)] * n,
            }, format="json")
            oc_id = resp.json()["orden_compra"]["id"]
            # Todos cambian, uno se quita y otro se agrega.
            lineas = [self._linea(self.hilo, 8)] * (n - 1) + [self._linea(self.tela)]
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self._editar(oc_id, *lineas).status_code, 200)
            return len(ctx)

        self.assertEqual(consultas(3), consultas(20))

    # --- cadena completa ----------------------------------------------------------------

    def test_cadena_del_bom_con_color_a_la_op(self):
        # Tela sin color de sobra: no cubre el color ni la consume la OP.
        sin_color = Existencia.objects.create(producto=self.tela, almacen=self.almacen, cantidad=1000, stock=1000)
        self._cadena(self.tela_negra)
        sin_color.refresh_from_db()
        self.assertEqual(sin_color.cantidad, Decimal("1000"))

    def test_cadena_del_bom_sin_color_a_la_op(self):
        self._cadena(None)

    def _cadena(self, variante):
        """BOM -> pre-orden -> necesidad -> OC -> precio -> autorizar -> recibir -> Calidad
        -> existencia -> la pre-orden queda Lista sola -> la OP la consume."""
        from compras.models import NecesidadCompra
        from produccion.models import (
            BomDetalle, ConsumoProduccionDetalle, ListaMaterialBom, PreOrdenProduccion, PreOrdenProduccionDetalle,
        )

        bom = ListaMaterialBom.objects.create(empresa=self.empresa, producto_variante=self.playera)
        BomDetalle.objects.create(
            bom=bom, componente=self.tela, componente_variante=variante, cantidad=2, unidad=self.metro,
        )
        pre = PreOrdenProduccion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, origen="resurtido",
            estatus=PreOrdenProduccion.Estatus.FALTAN_MATERIALES,
        )
        PreOrdenProduccionDetalle.objects.create(
            pre_orden=pre, tipo_linea="fabricado", producto_variante=self.playera, cantidad=5,
        )
        pre_url = f"/api/v1/produccion/pre-ordenes/{pre.pk}/"
        resp = self.api.post(f"{pre_url}confirmar-existencias/", {}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        necesidad = NecesidadCompra.objects.get(pre_orden=pre)
        self.assertEqual((necesidad.producto_variante, necesidad.cantidad), (variante, Decimal("10")))

        resp = self.api.post(f"{ORDENES_URL}desde-necesidades/", {
            "proveedor": self.proveedor.pk, "necesidades": [necesidad.pk]}, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        oc_id = resp.json()["orden_compra"]["id"]
        self.assertEqual(self._editar(oc_id, self._linea(variante or self.tela, 10)).status_code, 200)
        self.assertEqual(self.api.post(f"{ORDENES_URL}{oc_id}/aceptar/", {}, format="json").status_code, 200)

        recepcion = self._recibir_todo(oc_id)
        departamento = Departamento.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, codigo="CAL", nombre="Calidad")
        inspector = Empleado.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, departamento=departamento, numero_empleado="1",
            puesto=Puesto.objects.create(empresa=self.empresa, nombre="Inspector"), nombre="Ana",
            apellido_paterno="Lopez", fecha_ingreso=timezone.localdate(),
        )
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.api.post("/api/v1/compras/calidad-inspecciones/onboarding/", {
                "recepcion": recepcion.pk, "inspector": inspector.pk, "auditoria_externa": True}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)

        existencia = Existencia.objects.get(producto=self.tela, producto_variante=variante)
        self.assertEqual(existencia.cantidad, Decimal("10"))
        necesidad.refresh_from_db()
        self.assertEqual((necesidad.estatus, necesidad.cantidad_recibida), ("recibida", Decimal("10")))
        # Sola, sin que nadie abra su detalle.
        pre.refresh_from_db()
        self.assertEqual(pre.estatus, PreOrdenProduccion.Estatus.LISTA)

        resp = self.api.post(f"{pre_url}crear-op/", {}, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        existencia.refresh_from_db()
        self.assertEqual(existencia.cantidad, Decimal("0"))
        consumo = ConsumoProduccionDetalle.objects.get(consumo_produccion__op_id=resp.json()["op_id"])
        self.assertEqual((consumo.producto_variante, consumo.cantidad), (variante, Decimal("10")))

    # --- material en Calidad --------------------------------------------------------------

    def _pre_con_material(self, piezas=5):
        """Pre-orden de ``piezas`` que piden 2 de tela negra cada una, ya confirmada:
        ``(pre-orden, OC autorizada de su necesidad)``."""
        from produccion.models import BomDetalle, ListaMaterialBom, PreOrdenProduccion, PreOrdenProduccionDetalle

        bom, creado = ListaMaterialBom.objects.get_or_create(empresa=self.empresa, producto_variante=self.playera)
        if creado:
            BomDetalle.objects.create(
                bom=bom, componente=self.tela, componente_variante=self.tela_negra, cantidad=2, unidad=self.metro,
            )
        pre = PreOrdenProduccion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, origen="resurtido",
            estatus=PreOrdenProduccion.Estatus.FALTAN_MATERIALES,
        )
        PreOrdenProduccionDetalle.objects.create(
            pre_orden=pre, tipo_linea="fabricado", producto_variante=self.playera, cantidad=piezas,
        )
        self._confirmar(pre)
        return pre

    def _confirmar(self, pre):
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.api.post(f"/api/v1/produccion/pre-ordenes/{pre.pk}/confirmar-existencias/", {}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        pre.refresh_from_db()

    def _oc_autorizada(self, *pres):
        """OC de las necesidades pendientes de ``pres``, con precio y autorizada."""
        from compras.models import NecesidadCompra

        necesidades = NecesidadCompra.objects.filter(pre_orden__in=pres, estatus="pendiente")
        cantidad = int(sum(n.cantidad for n in necesidades))
        resp = self.api.post(f"{ORDENES_URL}desde-necesidades/", {
            "proveedor": self.proveedor.pk, "necesidades": [n.pk for n in necesidades]}, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        oc_id = resp.json()["orden_compra"]["id"]
        self.assertEqual(self._editar(oc_id, self._linea(self.tela_negra, cantidad)).status_code, 200)
        self.assertEqual(self.api.post(f"{ORDENES_URL}{oc_id}/aceptar/", {}, format="json").status_code, 200)
        return oc_id

    def _recibir(self, oc_id, cantidad):
        linea = OrdenCompraDetalle.objects.get(orden_compra_id=oc_id)
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.api.post(RECEPCION_ONBOARDING_URL, {
                "recepcion": {"orden_compra": oc_id, "almacen": self.almacen.pk, "serie_codigo": "RC"},
                "detalle": [{"orden_compra_detalle": linea.pk, "cantidad_recibida": str(cantidad)}],
            }, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        return RecepcionDetalle.objects.filter(orden_compra_detalle=linea).latest("pk")

    def _inspeccionar(self, renglon, aprobada, rechazada=0, resultado=None):
        departamento, _ = Departamento.objects.get_or_create(
            empresa=self.empresa, sucursal=self.sucursal, codigo="CAL", defaults={"nombre": "Calidad"})
        puesto, _ = Puesto.objects.get_or_create(empresa=self.empresa, nombre="Inspector")
        inspector, _ = Empleado.objects.get_or_create(
            empresa=self.empresa, sucursal=self.sucursal, departamento=departamento, puesto=puesto, numero_empleado="1",
            defaults={"nombre": "Ana", "apellido_paterno": "Lopez", "fecha_ingreso": timezone.localdate()},
        )
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.api.post("/api/v1/compras/calidad-inspecciones/onboarding/", {
                "recepcion": renglon.recepcion_id, "inspector": inspector.pk, "detalle": [{
                    "recepcion_detalle": renglon.pk, "cantidad_aprobada": str(aprobada),
                    "cantidad_rechazada": str(rechazada),
                    "resultado": resultado or ("rechazo" if rechazada else "liberado"),
                    "motivo_rechazo": "Manchada" if rechazada else "",
                }]}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)

    def _necesidades(self, pre):
        return list(pre.necesidades.order_by("id").values_list("estatus", "cantidad", "cantidad_recibida"))

    def test_material_en_calidad_no_se_vuelve_a_pedir(self):
        pre = self._pre_con_material()
        renglon = self._recibir(self._oc_autorizada(pre), 10)
        recibida = [("recibida", Decimal("10"), Decimal("10"))]
        pre.refresh_from_db()
        self.assertEqual((pre.estatus, self._necesidades(pre)), ("en_compra", recibida))

        self._confirmar(pre)
        self.assertEqual((pre.estatus, self._necesidades(pre)), ("en_compra", recibida))

        self._inspeccionar(renglon, 10)
        pre.refresh_from_db()
        self.assertEqual((pre.estatus, self._necesidades(pre)), ("lista", recibida))

    def test_en_calidad_solo_cubre_a_la_necesidad_que_sigue_ahi(self):
        """Un renglón de dos pre-órdenes: lo aprobado es de la primera, lo que está en
        Calidad de la segunda. Si se consume lo aprobado, solo la primera vuelve a pedir."""
        from produccion.services.pre_orden_service import _en_calidad

        primera = self._pre_con_material()
        segunda = self._pre_con_material()
        oc_id = self._oc_autorizada(primera, segunda)
        self._inspeccionar(self._recibir(oc_id, 10), 10)
        self._recibir(oc_id, 10)
        self.assertEqual(
            (_en_calidad(primera), _en_calidad(segunda)), ({}, {segunda.necesidades.get(): Decimal("10")}))

        Existencia.objects.filter(producto_variante=self.tela_negra).update(cantidad=0, stock=0)
        self._confirmar(primera)
        self._confirmar(segunda)
        self.assertEqual([n[0] for n in self._necesidades(primera)], ["recibida", "pendiente"])
        self.assertEqual([n[0] for n in self._necesidades(segunda)], ["recibida"])

    # --- SKU de producto terminado en una OC de necesidades ----------------------------------

    def test_oc_mp_anterior_con_sku_de_pt_se_precia_solo_como_pt(self):
        """Una OC de antes de que los SKU de PT nacieran en una OC PT."""
        oc_id = self._desde_necesidades(self.playera)
        OrdenCompra.objects.filter(pk=oc_id).update(tipo_compra="MP")
        antes = self._renglones(oc_id)
        for via in ("put", "onboarding"):
            with self.subTest(via=via):
                resp = self._editar(oc_id, self._linea(self.playera), via=via)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(resp.json(), {"detalle": (
                    "El renglón #1 trae SKU: en una OC de materia prima los renglones van por producto.")})
                self.assertEqual(self._renglones(oc_id), antes)
        ligas = self._ligas(oc_id)
        resp = self._editar(oc_id, self._linea(self.playera), header={"tipo_compra": "PT"})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self._ligas(oc_id), ligas)
        self.assertEqual(self.api.post(f"{ORDENES_URL}{oc_id}/aceptar/", {}, format="json").status_code, 200)
        # EC-1123: fuera de ALM-00 no se recibe.
        renglon = OrdenCompraDetalle.objects.get(orden_compra_id=oc_id)
        resp = self.api.post(RECEPCION_ONBOARDING_URL, {
            "recepcion": {"orden_compra": oc_id, "almacen": self.almacen.pk, "serie_codigo": "RC"},
            "detalle": [{"orden_compra_detalle": renglon.pk, "cantidad_recibida": "5"}],
        }, format="json")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("almacen", resp.json())

    def test_oc_con_color_y_sku_de_pt_solo_rechaza_el_sku(self):
        oc_id = self._desde_necesidades(self.tela_negra)
        OrdenCompraDetalle.objects.create(
            orden_compra_id=oc_id, producto=self.playera.producto, producto_variante=self.playera,
            sucursal=self.sucursal, cantidad=5,
        )
        resp = self._editar(oc_id, self._linea(self.tela_negra), self._linea(self.playera))
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("El renglón #2 trae SKU", resp.json()["detalle"])
        self.assertEqual(self._editar(oc_id, self._linea(self.tela_negra)).status_code, 200)

    # --- rechazo de Calidad ---------------------------------------------------------------

    def _estatus_oc(self, oc_id):
        return OrdenCompra.objects.get(pk=oc_id).estatus

    def test_rechazo_total_regresa_la_necesidad_a_la_oc(self):
        pre = self._pre_con_material()
        oc_id = self._oc_autorizada(pre)
        self._inspeccionar(self._recibir(oc_id, 10), 0, 10)
        en_oc = [("en_oc", Decimal("10"), Decimal("0"))]
        self.assertEqual(self._estatus_oc(oc_id), Estatus.AUTORIZADA)
        self._confirmar(pre)
        self.assertEqual((pre.estatus, self._necesidades(pre)), ("en_compra", en_oc))
        # La reposición la completa.
        reposicion = self._recibir(oc_id, 10)
        self._confirmar(pre)
        self.assertEqual((pre.estatus, len(self._necesidades(pre))), ("en_compra", 1))
        self._inspeccionar(reposicion, 10)
        pre.refresh_from_db()
        self.assertEqual(
            (pre.estatus, self._necesidades(pre)), ("lista", [("recibida", Decimal("10"), Decimal("10"))]))

    def test_rechazo_parcial_resta_solo_lo_rechazado(self):
        pre = self._pre_con_material()
        oc_id = self._oc_autorizada(pre)
        self._inspeccionar(self._recibir(oc_id, 10), 6, 4)
        self.assertEqual(self._estatus_oc(oc_id), Estatus.PARCIALMENTE_RECIBIDA)
        self.assertEqual(self._necesidades(pre), [("en_oc", Decimal("10"), Decimal("6"))])
        self._confirmar(pre)
        self.assertEqual((pre.estatus, len(self._necesidades(pre))), ("en_compra", 1))
        # Llega la reposición: en Calidad sigue cubierta y al aprobarla queda Lista.
        reposicion = self._recibir(oc_id, 4)
        self._confirmar(pre)
        self.assertEqual(
            (pre.estatus, self._necesidades(pre)), ("en_compra", [("recibida", Decimal("10"), Decimal("10"))]))
        self._inspeccionar(reposicion, 4)
        pre.refresh_from_db()
        self.assertEqual((pre.estatus, len(self._necesidades(pre))), ("lista", 1))

    # --- cambio de sucursal ---------------------------------------------------------------

    def test_cambiar_de_sucursal_con_necesidades_ligadas_es_400(self):
        otra = Sucursal.objects.create(empresa=self.empresa, codigo="OTR", nombre="Otra")
        almacen = Almacen.objects.create(empresa=self.empresa, sucursal=otra, codigo="MP2", nombre="MP2")
        self.usuario.sucursales.set([self.sucursal, otra])
        a_otra = {"sucursal": otra.pk, "almacen": almacen.pk}
        for via in ("put", "onboarding"):
            with self.subTest(via=via):
                oc_id = self._desde_necesidades(self.tela_negra, self.hilo)
                lineas = [self._linea(self.tela_negra), self._linea(self.hilo)]
                ligas = self._ligas(oc_id)
                resp = self._editar(oc_id, *lineas, via=via, header=a_otra)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(list(resp.json()), ["sucursal"])
                self.assertIn("necesidades de compra de la sucursal COL", resp.json()["sucursal"])
                self.assertEqual(OrdenCompra.objects.get(pk=oc_id).sucursal_id, self.sucursal.pk)
                self.assertEqual(self._ligas(oc_id), ligas)
                # Reenviar la misma sucursal, como hace el frontend, no es un cambio.
                resp = self._editar(oc_id, *lineas, via=via, header={"sucursal": self.sucursal.pk})
                self.assertEqual(resp.status_code, 200, resp.content)

                resp = self.api.post(f"{ORDENES_URL}onboarding/", {
                    "orden_compra": {"proveedor": self.proveedor.pk}, "detalle": [self._linea(self.hilo)],
                }, format="json")
                sin_necesidades = resp.json()["orden_compra"]["id"]
                resp = self._editar(sin_necesidades, self._linea(self.hilo), via=via, header=a_otra)
                self.assertEqual(resp.status_code, 200, resp.content)
                self.assertEqual(OrdenCompra.objects.get(pk=sin_necesidades).sucursal_id, otra.pk)

    # --- tipo de compra de las OC de necesidades -------------------------------------------

    def _crear_ocs(self, *materiales, clave=None):
        """``(respuesta, {material: id de su necesidad}, reintento)`` de ``desde-necesidades/``."""
        from compras.models import NecesidadCompra

        ids = {
            m: NecesidadCompra.objects.create(
                empresa=self.empresa, sucursal=self.sucursal, pre_orden=self.pre, cantidad=Decimal("5"),
                producto=getattr(m, "producto", m), producto_variante=m if isinstance(m, ProductoVariante) else None,
            ).pk
            for m in materiales
        }
        encabezados = {"HTTP_IDEMPOTENCY_KEY": clave} if clave else {}

        def enviar():
            resp = self.api.post(f"{ORDENES_URL}desde-necesidades/", {
                "proveedor": self.proveedor.pk, "necesidades": list(ids.values())}, format="json", **encabezados)
            self.assertEqual(resp.status_code, 201, resp.content)
            return resp.json()

        return enviar(), ids, enviar

    def _oc_por_necesidad(self, ids):
        from compras.models import NecesidadCompra

        por_id = dict(NecesidadCompra.objects.filter(pk__in=ids.values()).values_list("pk", "orden_compra_id"))
        return {m: por_id[pk] for m, pk in ids.items()}

    def test_necesidades_de_pt_nacen_en_una_oc_pt_que_se_recibe_en_alm00(self):
        data, ids, _ = self._crear_ocs(self.playera)
        oc = data["orden_compra"]
        self.assertEqual((oc["tipo_compra"], [o["id"] for o in data["ordenes_compra"]]), ("PT", [oc["id"]]))
        ligas = self._ligas(oc["id"])
        alm00 = Almacen.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, codigo="ALM-00", nombre="PRODUCTO TERMINADO",
            tipo_almacen=TipoAlmacen.PRODUCTO_TERMINADO,
        )
        # Precio y cantidad, sin tocar el tipo: la necesidad sigue ligada.
        resp = self._editar(oc["id"], self._linea(self.playera, 6), header={"almacen": alm00.pk, "tipo_compra": "PT"})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self._ligas(oc["id"]), ligas)
        self.assertNotIn(None, ligas.values())
        resp = self.api.post(f"{ORDENES_URL}{oc['id']}/aceptar/", {}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertTrue(resp.json()["orden_compra"]["folio"].startswith("O-"))

        def recibir(almacen):
            with self.captureOnCommitCallbacks(execute=True):
                return self.api.post(RECEPCION_ONBOARDING_URL, {
                    "recepcion": {"orden_compra": oc["id"], "almacen": almacen.pk, "serie_codigo": "RC"},
                    "detalle": [{"orden_compra_detalle": ligas[(self.playera.producto_id, self.playera.pk)],
                                 "cantidad_recibida": "6"}],
                }, format="json")

        self.assertEqual(recibir(self.almacen).status_code, 400)
        resp = recibir(alm00)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self.pre.necesidades.get(pk=ids[self.playera]).estatus, "recibida")

    def test_necesidades_de_mp_nacen_en_una_oc_mp(self):
        """Con color, sin color y un PT sin variante (que una OC de PT no admite)."""
        data, ids, _ = self._crear_ocs(self.tela_negra, self.hilo, self.playera.producto)
        self.assertEqual([o["tipo_compra"] for o in data["ordenes_compra"]], ["MP"])
        self.assertEqual(set(self._oc_por_necesidad(ids).values()), {data["orden_compra"]["id"]})
        self.assertEqual(len(self._renglones(data["orden_compra"]["id"])), 3)

    def test_lote_mixto_crea_una_oc_por_tipo(self):
        data, ids, _ = self._crear_ocs(self.playera, self.tela_negra, self.hilo)
        mp, pt = data["ordenes_compra"]
        self.assertEqual((mp["tipo_compra"], pt["tipo_compra"], data["orden_compra"]["id"]), ("MP", "PT", mp["id"]))
        self.assertEqual(
            self._oc_por_necesidad(ids), {self.playera: pt["id"], self.tela_negra: mp["id"], self.hilo: mp["id"]})
        self.assertEqual((mp["total_piezas"], pt["total_piezas"]), (10, 5))
        ligas_mp, ligas_pt = self._ligas(mp["id"]), self._ligas(pt["id"])
        self.assertNotIn(None, {*ligas_mp.values(), *ligas_pt.values()})
        # Cada una se precia por su lado y conserva sus necesidades.
        self.assertEqual(self._editar(mp["id"], self._linea(self.tela_negra), self._linea(self.hilo)).status_code, 200)
        self.assertEqual(self._editar(pt["id"], self._linea(self.playera, 9)).status_code, 200)
        self.assertEqual((self._ligas(mp["id"]), self._ligas(pt["id"])), (ligas_mp, ligas_pt))
        eventos = self.pre.eventos.filter(evento="oc_creada").count()
        self.assertEqual(eventos, 2)

    def test_reintento_de_un_lote_mixto_responde_las_mismas_oc(self):
        data, ids, reintentar = self._crear_ocs(self.playera, self.tela_negra, clave=str(uuid.uuid4()))
        creadas = [o["id"] for o in data["ordenes_compra"]]
        self.assertEqual([o["id"] for o in reintentar()["ordenes_compra"]], creadas)
        self.assertEqual(OrdenCompra.objects.count(), 2)
        # Pedida después en otra OC, la necesidad no la mete en la respuesta del reintento.
        otra = OrdenCompra.objects.get(pk=creadas[1])
        OrdenCompra.objects.filter(pk=otra.pk).update(created_at=otra.created_at + timedelta(minutes=5))
        self.assertEqual([o["id"] for o in reintentar()["ordenes_compra"]], creadas[:1])

    def test_reintento_con_la_primera_oc_eliminada_responde_la_que_sigue_viva(self):
        """#1947: antes, un 409 de "ya fue eliminada" que no decía que la de PT seguía viva."""
        clave = str(uuid.uuid4())
        data, ids, reintentar = self._crear_ocs(self.playera, self.tela_negra, clave=clave)
        mp, pt = [o["id"] for o in data["ordenes_compra"]]

        def eliminar(oc_id):
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.api.delete(f"{ORDENES_URL}{oc_id}/").status_code, 204)

        eliminar(mp)
        repetida = reintentar()  # 201, como el alta
        self.assertEqual((repetida["orden_compra"]["id"], [o["id"] for o in repetida["ordenes_compra"]]), (pt, [pt]))
        self.assertEqual(OrdenCompra.objects.count(), 2)
        # Eliminadas las dos, sí es un 409.
        eliminar(pt)
        resp = self.api.post(f"{ORDENES_URL}desde-necesidades/", {
            "proveedor": self.proveedor.pk, "necesidades": list(ids.values())}, format="json", HTTP_IDEMPOTENCY_KEY=clave)
        self.assertEqual(resp.status_code, 409, resp.content)
        self.assertIn("ya fue eliminada", resp.json()["detail"])

    def test_lote_mixto_es_atomico(self):
        from compras.models import NecesidadCompra

        with mock.patch("produccion.services.pre_orden_service.eventos_oc", side_effect=[None, RuntimeError]):
            with self.assertRaises(RuntimeError):
                self._crear_ocs(self.playera, self.tela_negra)
        self.assertFalse(OrdenCompra.objects.exists())
        self.assertEqual(set(NecesidadCompra.objects.values_list("estatus", flat=True)), {"pendiente"})

    # --- cerrar saldo ---------------------------------------------------------------------

    def _cerrar_saldo(self, oc_id):
        with self.captureOnCommitCallbacks(execute=True):
            return self.api.post(f"{ORDENES_URL}{oc_id}/cerrar-saldo/", {"motivo": "No repone"}, format="json")

    def test_cerrar_saldo_reabre_lo_que_falto_aunque_se_confirme_antes(self):
        pre = self._pre_con_material()
        oc_id = self._oc_autorizada(pre)
        self._inspeccionar(self._recibir(oc_id, 10), 6, 4)
        self._confirmar(pre)
        # Lo aprobado ya es existencia: no es sobrante.
        self.assertEqual(pre.necesidades.get().sobrante, Decimal("0"))
        self.assertEqual(self._cerrar_saldo(oc_id).status_code, 200)
        esperadas = [("recibida", Decimal("6"), Decimal("6")), ("pendiente", Decimal("4"), Decimal("0"))]
        pre.refresh_from_db()
        self.assertEqual((pre.estatus, self._necesidades(pre)), ("en_compra", esperadas))
        # Confirmar otra vez no duplica ni quita nada.
        self._confirmar(pre)
        self.assertEqual(self._necesidades(pre), esperadas)

    def _entra_por_otra_via(self, cantidad):
        """Existencia de tela negra que no viene de la OC."""
        Existencia.objects.create(
            almacen=self.almacen, producto=self.tela, producto_variante=self.tela_negra,
            ubicacion=Ubicacion.objects.create(almacen=self.almacen, pasillo="OTRA"),
            cantidad=cantidad,
        )

    def test_cerrar_saldo_solo_pide_lo_que_todavia_falta(self):
        """#1953: lo que ya se cubrió por otra vía no vuelve a Pendiente. De 10 se reciben 6."""
        from produccion.services.pre_orden_service import recalcular_ids

        for otra_via, estatus, pendientes in ((4, "lista", []), (3, "en_compra", [Decimal("1")])):
            with self.subTest(otra_via=otra_via), transaction.atomic():
                pre = self._pre_con_material()
                oc_id = self._oc_autorizada(pre)
                self._inspeccionar(self._recibir(oc_id, 6), 6)
                self._entra_por_otra_via(otra_via)
                recalcular_ids([pre.pk])
                self.assertEqual(self._cerrar_saldo(oc_id).status_code, 200)
                pre.refresh_from_db()
                self.assertEqual((pre.estatus, self._necesidades(pre)), (estatus, [
                    ("recibida", Decimal("6"), Decimal("6")), *[("pendiente", c, Decimal("0")) for c in pendientes]]))
                # Es justo lo que pediría confirmar existencias.
                antes = self._necesidades(pre)
                self._confirmar(pre)
                self.assertEqual(self._necesidades(pre), antes)
                transaction.set_rollback(True)

    def test_cerrar_saldo_de_compra_directa_conserva_lo_recibido_en_el_avance(self):
        """#1953: la compra directa de un SKU sigue liberándose completa, haya la existencia
        que haya. #1958: el avance del renglón suma sus necesidades, no solo la última."""
        from compras.models import NecesidadCompra
        from produccion.models import PreOrdenProduccion, PreOrdenProduccionDetalle

        pre = PreOrdenProduccion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, origen="resurtido",
            estatus=PreOrdenProduccion.Estatus.EN_COMPRA,
        )
        renglon = PreOrdenProduccionDetalle.objects.create(
            pre_orden=pre, tipo_linea="compra", producto_variante=self.tela_negra, cantidad=10,
        )

        def avance():
            resp = self.api.get(f"/api/v1/produccion/pre-ordenes/{pre.pk}/")
            self.assertEqual(resp.status_code, 200, resp.content)
            a = resp.json()["detalles"][0]["avance"]
            return a["estado"], a["orden_compra"], a["cantidad_recibida"], a["cantidad_pendiente"]

        self.assertEqual(avance(), ("pendiente", None, 0, 10))
        NecesidadCompra.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pre_orden=pre, pre_orden_detalle=renglon,
            producto=self.tela, producto_variante=self.tela_negra, cantidad=Decimal("10"),
        )
        self.assertEqual(avance(), ("por_comprar", None, 0, 10))
        primera = self._oc_autorizada(pre)
        self._entra_por_otra_via(50)
        self._inspeccionar(self._recibir(primera, 4), 4)
        self.assertEqual(avance(), ("en_compra", primera, 4, 6))
        self.assertEqual(self._cerrar_saldo(primera).status_code, 200)
        self.assertEqual(self._necesidades(pre), [
            ("recibida", Decimal("4"), Decimal("4")), ("pendiente", Decimal("6"), Decimal("0"))])
        self.assertEqual(avance(), ("por_comprar", primera, 4, 6))
        segunda = self._oc_autorizada(pre)
        self.assertEqual(avance(), ("en_compra", segunda, 4, 6))
        self._inspeccionar(self._recibir(segunda, 6), 6)
        self.assertEqual(avance(), ("recibido", segunda, 10, 0))

    def test_recepcion_parcial_en_calidad_y_aprobada_no_genera_sobrante(self):
        pre = self._pre_con_material()
        oc_id = self._oc_autorizada(pre)
        renglon = self._recibir(oc_id, 6)
        en_oc = [("en_oc", Decimal("10"), Decimal("6"))]
        for paso in ("en Calidad", "aprobada"):
            with self.subTest(paso=paso):
                self._confirmar(pre)
                self.assertEqual(self._necesidades(pre), en_oc)
                self.assertEqual(pre.necesidades.get().sobrante, Decimal("0"))
            if paso == "en Calidad":
                self._inspeccionar(renglon, 6)

    def test_cerrar_saldo_con_todo_rechazado_regresa_la_necesidad(self):
        from compras.models import DevolucionProveedor

        pre = self._pre_con_material()
        oc_id = self._oc_autorizada(pre)
        # Autorizada sin recepciones: no se cierra.
        resp = self._cerrar_saldo(oc_id)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(list(resp.json()), ["estatus"])

        renglon = self._recibir(oc_id, 10)
        # Nada rechazado todavía: sigue en Calidad.
        self.assertEqual(self._cerrar_saldo(oc_id).status_code, 400)
        self._inspeccionar(renglon, 0, 10)
        inspeccion = CalidadInspeccion.objects.get(recepcion=renglon.recepcion_id)
        resp = self.api.post("/api/v1/compras/devoluciones-proveedor/", {
            "calidad_inspeccion": inspeccion.pk, "motivo": "Manchada",
            "detalles": [{"calidad_detalle": inspeccion.detalles.get().pk, "cantidad": "10"}],
        }, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)

        def registros():
            return (
                list(Recepcion.objects.filter(orden_compra_id=oc_id).values()),
                list(RecepcionDetalle.objects.filter(recepcion=renglon.recepcion_id).values()),
                list(CalidadInspeccion.objects.filter(pk=inspeccion.pk).values()),
                list(inspeccion.detalles.values()), list(DevolucionProveedor.objects.values()),
            )

        antes = registros()
        resp = self._cerrar_saldo(oc_id)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual((resp.json()["estatus"], resp.json()["saldo_cerrado"]), (Estatus.RECIBIDA, True))
        self.assertEqual(registros(), antes)
        pendiente = pre.necesidades.get(estatus="pendiente")
        self.assertEqual((pendiente.cantidad, pendiente.orden_compra_id), (Decimal("10"), None))
        pre.refresh_from_db()
        self.assertEqual(pre.estatus, "en_compra")
        from auditoria.models import BitacoraDocumento
        self.assertEqual(
            BitacoraDocumento.objects.get(documento_id=str(oc_id), estatus_codigo="SALDO_CERRADO").estatus_anterior,
            "Autorizada",
        )
        # Confirmar no la duplica.
        self._confirmar(pre)
        self.assertEqual(pre.necesidades.filter(estatus="pendiente").count(), 1)

    def test_oc_en_otra_sucursal_puede_regresar_a_la_de_sus_necesidades(self):
        """Una OC movida a otra sucursal antes de que se rechazara el cambio."""
        otra = Sucursal.objects.create(empresa=self.empresa, codigo="OTR", nombre="Otra")
        tercera = Sucursal.objects.create(empresa=self.empresa, codigo="TER", nombre="Tercera")
        for via in ("put", "onboarding"):
            with self.subTest(via=via):
                oc_id = self._desde_necesidades(self.tela_negra)
                ligas = self._ligas(oc_id)
                OrdenCompra.objects.filter(pk=oc_id).update(sucursal=otra)
                linea = self._linea(self.tela_negra)
                resp = self._editar(oc_id, linea, via=via, header={"sucursal": tercera.pk, "almacen": None})
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn("de la sucursal COL y solo puede estar en esa", resp.json()["sucursal"])
                resp = self._editar(oc_id, linea, via=via, header={"sucursal": self.sucursal.pk})
                self.assertEqual(resp.status_code, 200, resp.content)
                self.assertEqual(OrdenCompra.objects.get(pk=oc_id).sucursal_id, self.sucursal.pk)
                self.assertEqual(self._ligas(oc_id), ligas)

    def test_rechazo_deja_huerfana_la_necesidad_de_una_pre_orden_cancelada(self):
        for aprobada, rechazada in ((0, 10), (6, 4)):
            with self.subTest(aprobada=aprobada):
                Existencia.objects.all().delete()
                pre = self._pre_con_material()
                renglon = self._recibir(self._oc_autorizada(pre), 10)
                self.assertEqual(self._necesidades(pre)[0][0], "recibida")
                resp = self.api.post(f"/api/v1/produccion/pre-ordenes/{pre.pk}/cancelar/", {}, format="json")
                self.assertEqual(resp.status_code, 200, resp.content)
                self.assertEqual(self._necesidades(pre)[0][0], "recibida")

                self._inspeccionar(renglon, aprobada, rechazada)
                self.assertEqual(self._necesidades(pre), [("huerfana", Decimal("10"), Decimal(aprobada))])
                pre.refresh_from_db()
                self.assertEqual(pre.estatus, "cancelada")

    # --- cuarentena: pendiente de Calidad, no rechazo ------------------------------------------

    def _revertir_calidad(self, renglon):
        inspeccion = CalidadInspeccion.objects.exclude(estado="anulada").get(recepcion=renglon.recepcion_id)
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.api.post(
                f"/api/v1/compras/calidad-inspecciones/{inspeccion.pk}/revertir/", {"motivo": "Se decide"}, format="json",
            )
        self.assertEqual(resp.status_code, 200, resp.content)

    def _todo_en_cuarentena(self):
        pre = self._pre_con_material()
        oc_id = self._oc_autorizada(pre)
        renglon = self._recibir(oc_id, 10)
        self._inspeccionar(renglon, 0, 10, "cuarentena")
        return pre, oc_id, renglon

    def _assert_cerrar_pendiente_de_calidad(self, oc_id):
        resp = self._cerrar_saldo(oc_id)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(list(resp.json()), ["recepciones"])
        self.assertIn("pendiente de Calidad", resp.json()["recepciones"])

    def test_cuarentena_sigue_cubierta_y_no_se_cierra(self):
        pre, oc_id, _ = self._todo_en_cuarentena()
        recibida = [("recibida", Decimal("10"), Decimal("10"))]
        pre.refresh_from_db()
        self.assertEqual((pre.estatus, self._necesidades(pre)), ("en_compra", recibida))
        self.assertEqual(self._estatus_oc(oc_id), Estatus.RECIBIDA)
        self._assert_cerrar_pendiente_de_calidad(oc_id)
        self._confirmar(pre)
        self.assertEqual((pre.estatus, self._necesidades(pre)), ("en_compra", recibida))
        # El progreso de la OC y lo que ofrece la recepción siguen la misma regla.
        self.assertEqual(self.api.get(f"{ORDENES_URL}{oc_id}/").json()["piezas_recibidas"], "10.0000")
        ofrecidas = self.api.get(RECEPCION_ONBOARDING_URL).json()["busqueda"]["ordenes_compra"]
        self.assertNotIn(oc_id, [o["id"] for o in ofrecidas])

    def test_cuarentena_liberada_entra_como_una_aprobacion(self):
        pre, oc_id, renglon = self._todo_en_cuarentena()
        self._revertir_calidad(renglon)
        self._inspeccionar(renglon, 10)
        pre.refresh_from_db()
        self.assertEqual(
            (pre.estatus, self._necesidades(pre)), ("lista", [("recibida", Decimal("10"), Decimal("10"))]))
        self.assertEqual(Existencia.objects.get(producto_variante=self.tela_negra).cantidad, Decimal("10"))
        self.assertEqual(self._estatus_oc(oc_id), Estatus.RECIBIDA)

    def test_cuarentena_que_termina_en_rechazo_se_cierra(self):
        pre, oc_id, renglon = self._todo_en_cuarentena()
        self._revertir_calidad(renglon)
        self._inspeccionar(renglon, 0, 10)
        self.assertEqual(self._estatus_oc(oc_id), Estatus.AUTORIZADA)
        self.assertEqual(self._cerrar_saldo(oc_id).status_code, 200)
        self.assertEqual(
            self._necesidades(pre),
            [("recibida", Decimal("0"), Decimal("0")), ("pendiente", Decimal("10"), Decimal("0"))])

    def test_rechazo_y_cuarentena_solo_resta_lo_rechazado(self):
        pre = self._pre_con_material()
        oc_id = self._oc_autorizada(pre)
        self._inspeccionar(self._recibir(oc_id, 4), 0, 4)
        apartado = self._recibir(oc_id, 6)
        self._inspeccionar(apartado, 0, 6, "cuarentena")
        en_oc = [("en_oc", Decimal("10"), Decimal("6"))]
        self.assertEqual((self._estatus_oc(oc_id), self._necesidades(pre)), (Estatus.PARCIALMENTE_RECIBIDA, en_oc))
        self._confirmar(pre)
        self.assertEqual((pre.estatus, self._necesidades(pre)), ("en_compra", en_oc))
        self.assertEqual(pre.necesidades.get().sobrante, Decimal("0"))
        self._assert_cerrar_pendiente_de_calidad(oc_id)
        # Se liberan 2 de las 6: faltan 8.
        self._revertir_calidad(apartado)
        self._inspeccionar(apartado, 2, 4)
        self.assertEqual(self._cerrar_saldo(oc_id).status_code, 200)
        self.assertEqual(
            self._necesidades(pre),
            [("recibida", Decimal("2"), Decimal("2")), ("pendiente", Decimal("8"), Decimal("0"))])

    def test_stock_digital_cuenta_la_cuarentena_en_calidad(self):
        from ventas.services.stock_digital import renglones_oc

        _pre, oc_id, _ = self._todo_en_cuarentena()
        fila = renglones_oc(self.empresa.pk).get(orden_compra_id=oc_id)
        self.assertEqual((fila.recibido, fila.en_calidad, fila.pendiente), (Decimal("0"), Decimal("10"), Decimal("10")))

    # --- cuarentena devuelta al proveedor: rechazo definitivo ----------------------------------

    DEVOLUCIONES_URL = "/api/v1/compras/devoluciones-proveedor/"

    def _devolver(self, renglon, cantidad):
        inspeccion = CalidadInspeccion.objects.exclude(estado="anulada").get(recepcion=renglon.recepcion_id)
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.api.post(self.DEVOLUCIONES_URL, {
                "calidad_inspeccion": inspeccion.pk, "motivo": "Tono distinto",
                "detalles": [{"calidad_detalle": inspeccion.detalles.get().pk, "cantidad": str(cantidad)}],
            }, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        return resp.json()["id"]

    def test_folios_ocupados_se_saltan(self):
        """#1957: las series vuelven a 0, como las de otra sucursal (u otra empresa) con la misma
        configuración. Antes OC y recepción respondían 409 y la devolución 500, en cada intento."""
        from compras.models import DevolucionProveedor
        from nucleo.models import SerieFolio

        SerieFolio.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, tipo_documento="DEVOLUCION_PROVEEDOR", serie="DV")
        folios = []
        for _ in range(2):
            SerieFolio.objects.filter(empresa=self.empresa).update(folio_actual=0)
            pre = self._pre_con_material(5 * (len(folios) + 1))
            oc_id = self._oc_autorizada(pre)
            renglon = self._recibir(oc_id, 10)
            self._inspeccionar(renglon, 6, 4)
            dev = DevolucionProveedor.objects.get(pk=self._devolver(renglon, 4))
            folios.append([OrdenCompra.objects.get(pk=oc_id).folio, renglon.recepcion.folio, dev.folio])
        for primero, segundo in zip(*folios):
            with self.subTest(primero=primero, segundo=segundo):
                self.assertIn("1", primero)
                self.assertEqual(segundo, primero.replace("1", "2", 1))

    def _cancelar_devolucion(self, dev_id):
        with self.captureOnCommitCallbacks(execute=True):
            return self.api.post(f"{self.DEVOLUCIONES_URL}{dev_id}/cancelar/", {"motivo": "No salió"}, format="json")

    def _assert_oc(self, oc_id, pre, estatus, recibidas, necesidades, por_recibir):
        """Estatus, progreso, oferta de recepción y necesidades: la misma cuenta."""
        self.assertEqual(self._estatus_oc(oc_id), estatus)
        self.assertEqual(self.api.get(f"{ORDENES_URL}{oc_id}/").json()["piezas_recibidas"], recibidas)
        self.assertEqual(self._necesidades(pre), necesidades)
        ofrecidas = self.api.get(RECEPCION_ONBOARDING_URL).json()["busqueda"]["ordenes_compra"]
        pendiente = {o["id"]: Decimal(str(o["detalle"][0]["cantidad_pendiente"])) for o in ofrecidas}.get(oc_id, 0)
        self.assertEqual(pendiente, por_recibir)

    def test_cuarentena_devuelta_reabre_la_oc_y_admite_reposicion(self):
        pre, oc_id, renglon = self._todo_en_cuarentena()
        self._devolver(renglon, 10)
        en_oc = [("en_oc", Decimal("10"), Decimal("0"))]
        self._assert_oc(oc_id, pre, Estatus.AUTORIZADA, "0.0000", en_oc, 10)
        # Sigue ligada a la OC, que la va a reponer: confirmar no la duplica.
        self._confirmar(pre)
        self.assertEqual((pre.estatus, self._necesidades(pre)), ("en_compra", en_oc))
        self._inspeccionar(self._recibir(oc_id, 10), 10)
        self._assert_oc(oc_id, pre, Estatus.RECIBIDA, "10.0000", [("recibida", Decimal("10"), Decimal("10"))], 0)
        pre.refresh_from_db()
        self.assertEqual(pre.estatus, "lista")

    def test_cuarentena_devuelta_permite_cerrar_el_saldo(self):
        pre, oc_id, renglon = self._todo_en_cuarentena()
        self._assert_cerrar_pendiente_de_calidad(oc_id)
        dev_id = self._devolver(renglon, 10)
        self.assertEqual(self._cerrar_saldo(oc_id).status_code, 200)
        cerrada = [("recibida", Decimal("0"), Decimal("0")), ("pendiente", Decimal("10"), Decimal("0"))]
        self._assert_oc(oc_id, pre, Estatus.RECIBIDA, "0.0000", cerrada, 0)
        # Cerrada ya no se revierte su calidad: esa cuarentena no tendría salida.
        resp = self._cancelar_devolucion(dev_id)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(list(resp.json()), ["orden_compra"])
        self._assert_oc(oc_id, pre, Estatus.RECIBIDA, "0.0000", cerrada, 0)

    def test_cancelar_la_devolucion_regresa_a_cuarentena(self):
        pre, oc_id, renglon = self._todo_en_cuarentena()
        dev_id = self._devolver(renglon, 10)
        self.assertEqual(self._estatus_oc(oc_id), Estatus.AUTORIZADA)
        self.assertEqual(self._cancelar_devolucion(dev_id).status_code, 200)
        recibida = [("recibida", Decimal("10"), Decimal("10"))]
        self._assert_oc(oc_id, pre, Estatus.RECIBIDA, "10.0000", recibida, 0)
        self._confirmar(pre)
        self.assertEqual((pre.estatus, self._necesidades(pre)), ("en_compra", recibida))
        self._assert_cerrar_pendiente_de_calidad(oc_id)
        # Y se puede liberar, como cualquier cuarentena.
        self._revertir_calidad(renglon)
        self._inspeccionar(renglon, 10)
        pre.refresh_from_db()
        self.assertEqual(pre.estatus, "lista")

    def test_devolucion_parcial_solo_rechaza_lo_devuelto(self):
        from ventas.services.stock_digital import renglones_oc

        pre, oc_id, renglon = self._todo_en_cuarentena()
        primera = self._devolver(renglon, 4)
        parcial = [("en_oc", Decimal("10"), Decimal("6"))]
        self._assert_oc(oc_id, pre, Estatus.PARCIALMENTE_RECIBIDA, "6.0000", parcial, 4)
        fila = renglones_oc(self.empresa.pk).get(orden_compra_id=oc_id)
        self.assertEqual((fila.recibido, fila.en_calidad, fila.pendiente), (Decimal("0"), Decimal("6"), Decimal("10")))
        self._confirmar(pre)
        self.assertEqual(self._necesidades(pre), parcial)
        self.assertEqual(pre.necesidades.get().sobrante, Decimal("0"))
        self._assert_cerrar_pendiente_de_calidad(oc_id)
        # Se devuelve el resto y se cancela la primera: ahora son 4 en cuarentena.
        self._devolver(renglon, 6)
        self._assert_oc(oc_id, pre, Estatus.AUTORIZADA, "0.0000", [("en_oc", Decimal("10"), Decimal("0"))], 10)
        self.assertEqual(self._cancelar_devolucion(primera).status_code, 200)
        self._assert_oc(
            oc_id, pre, Estatus.PARCIALMENTE_RECIBIDA, "4.0000", [("en_oc", Decimal("10"), Decimal("4"))], 6)
        self._assert_cerrar_pendiente_de_calidad(oc_id)

    def test_devolver_cuarentena_de_una_oc_ya_cerrada_regresa_la_necesidad(self):
        """OC cerrada con cuarentena antes de que ``cerrar-saldo/`` lo impidiera."""
        pre, oc_id, renglon = self._todo_en_cuarentena()
        OrdenCompra.objects.filter(pk=oc_id).update(saldo_cerrado=True)
        self._devolver(renglon, 4)
        self._assert_oc(
            oc_id, pre, Estatus.RECIBIDA, "6.0000",
            [("recibida", Decimal("6"), Decimal("6")), ("pendiente", Decimal("4"), Decimal("0"))], 0)

    def test_devolver_un_rechazo_no_recalcula_la_oc(self):
        pre = self._pre_con_material()
        oc_id = self._oc_autorizada(pre)
        renglon = self._recibir(oc_id, 10)
        self._inspeccionar(renglon, 6, 4)
        antes = OrdenCompra.objects.filter(pk=oc_id).values().get(), self._necesidades(pre)
        dev_id = self._devolver(renglon, 4)
        self.assertEqual((OrdenCompra.objects.filter(pk=oc_id).values().get(), self._necesidades(pre)), antes)
        self.assertEqual(self._cancelar_devolucion(dev_id).status_code, 200)
        self.assertEqual((OrdenCompra.objects.filter(pk=oc_id).values().get(), self._necesidades(pre)), antes)

    def test_cuarentena_devuelta_reabre_la_op_completada(self):
        from produccion.models import ListaMaterialBom, OrdenProduccion, OrdenProduccionDetalle

        E = OrdenProduccion.EstatusOrdenProduccion
        op = OrdenProduccion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, folio_op="OP-Q", estatus_op=E.REVISION)
        detalle = OrdenProduccionDetalle.objects.create(
            op=op, cantidad=10, producto_variante=self.playera, unidad=self.metro,
            bom=ListaMaterialBom.objects.create(empresa=self.empresa, producto_variante=self.playera),
        )
        renglon = RecepcionDetalle.objects.create(
            recepcion=Recepcion.objects.create(
                tipo_origen="OP", op=op, empresa=self.empresa, sucursal=self.sucursal, almacen=self.almacen,
                proveedor=self.proveedor, usuario=self.usuario, folio="RC-Q", fecha_recepcion=timezone.now(),
                estatus=Recepcion.EstatusRecepcion.EN_CALIDAD,
            ),
            producto=self.playera.producto, orden_produccion_detalle=detalle, cantidad_recibida=10,
        )
        self._inspeccionar(renglon, 0, 10, "cuarentena")
        OrdenProduccion.objects.filter(pk=op.pk).update(estatus_op=E.COMPLETADO, fecha_fin=timezone.now())
        dev_id = self._devolver(renglon, 4)
        op.refresh_from_db()
        self.assertEqual((op.estatus_op, op.fecha_fin), (E.REVISION, None))
        # Cancelarla no la completa: cerrar la OP es decisión del usuario.
        self.assertEqual(self._cancelar_devolucion(dev_id).status_code, 200)
        op.refresh_from_db()
        self.assertEqual(op.estatus_op, E.REVISION)

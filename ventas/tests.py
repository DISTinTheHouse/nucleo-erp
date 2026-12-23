"""Tests del scope multi-tenant de ``PedidoViewSet``.

No correr con ``manage.py test``: crearía la BD de test en el Supabase de
producción, y el proyecto ya no usa SQLite. Los cambios se verifican contra
producción en solo lectura o dentro de una transacción con rollback (ver
``CLAUDE.md``, sección Pruebas); estos casos documentan el comportamiento esperado.
"""

import time
import uuid
from types import SimpleNamespace
from unittest.mock import patch
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, connection, transaction
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.test import APIClient

from auditoria.models import AuditoriaEvento
from catalogo.models import CategoriaProducto, Color, Producto, ProductoVariante, Talla, TipoProducto, VarianteProductoProduccion
from inventarios.models import MovimientoInventario
from notificaciones.models import Notificacion
from finanzas.models import CuentaPorCobrar, Factura, FacturaDetalle
from inventarios.models import (
    Almacen,
    Existencia,
    MovimientoInventarioDetalle,
    TipoAlmacen,
    TipoMovimiento,
    Ubicacion,
    inventario_reservas,
)
from ventas.api.views import ACCIONES_BLOQUEO_MESA_CONTROL, CotizacionViewSet, PedidoViewSet
from nucleo.models import Empresa, Moneda, SerieFolio, Sucursal
from nucleo.permisos import CODIGOS_PEDIDO_NEUTRO, CODIGOS_PEDIDOS, CODIGOS_PEDIDOS_LISTADO
from produccion.models import (
    BordadoAvances,
    OrdenBordadoDetalle,
    OrdenesBordado,
    OrdenesCorteManga,
    OrdenesReflejante,
    OrdenProduccion,
    OrdenProduccionPedido,
    OrdenProduccionRutaCritica,
)
from seguridad.models import Permiso, Rol, RolPermiso, UsuarioPermiso, UsuarioRol
from terceros.models import Cliente, DireccionCliente
from usuarios.models import Usuario
from wms.models import Despacho, DespachoDetalle, Packing, PackingDetalle, Picking, PickingDetalle
from ventas.models import (
    Cotizacion,
    CotizacionDetalle,
    CotizacionServicioExtra,
    CotizacionDetalleTalla,
    Oportunidad,
    OportunidadSeguimiento,
    Pedido,
    PedidoDetalle,
    PedidoDetalleTalla,
    PedidoServicioExtra,
)
from ventas.services.subtotales import recalcular_pedido
from ventas.services.trazabilidad_service import BLOQUES_DE_PEDIDO_DOCUMENTOS
from ventas.servicios_bordado import TipoServicioBordado, validar_tipos_servicio_array
from ventas.utils.helpers import _save_cotizacion_detalle


#: Lecturas del CRM (#1020, e960112): ``LecturaPorCodigo`` exige uno de estos
#: códigos en list/retrieve/kpis/embudo. Son las claves R-* que tienen los roles
#: reales "Ventas" y "Mesa-de-control"; los fixtures los imitan.
CLAVES_LECTURA_VENTAS = ("R-CRM", "R-CRM-CLIENTES", "R-CRM-COTIZACIONES", "R-CRM-PEDIDOS")
CLAVES_LECTURA_MESA = ("R-MESACONTROL", "R-MESACONTROL-COTI", "R-MESACONTROL-CLIENTES", "R-MESACONTROL-PEDIDOS")


def _permiso(clave):
    return Permiso.objects.get_or_create(clave=clave, defaults={"nombre": clave})[0]


def _con_claves(rol, claves):
    """Le da a ``rol`` esas claves del catálogo (solo vive en la BD)."""
    for clave in claves:
        RolPermiso.objects.get_or_create(rol=rol, permiso=_permiso(clave))
    return rol


def _grant_sin_empresa(usuario, claves):
    """GRANT con ``empresa=NULL``: la única forma de que un usuario sin empresa
    activa tenga permisos (#1038). Sirve para probar que, pasado el permiso, el
    alcance por empresa sigue sin devolverle filas."""
    for clave in claves:
        UsuarioPermiso.objects.create(
            usuario=usuario, permiso=_permiso(clave), tipo=UsuarioPermiso.TIPO_GRANT, empresa=None
        )


def _lectura_pedidos(*usuarios, clave="R-CRM-PEDIDOS"):
    """GRANT de ``clave`` en la empresa de cada usuario (sin empresa, ``empresa=NULL``,
    #1038): las lecturas de ``/ventas/pedidos/`` piden el código de una pantalla de
    pedidos (#1740) a quien no es superusuario ni admin de empresa. Para las pruebas
    que miden otra cosa (alcance, importes, filtros) con un usuario sin rol."""
    for usuario in usuarios:
        UsuarioPermiso.objects.create(
            usuario=usuario, permiso=_permiso(clave), tipo=UsuarioPermiso.TIPO_GRANT, empresa=usuario.empresa
        )


def _tipo_producto():
    """Tipo de producto obligatorio (#871); PT tiene pk=3 como en producción."""
    return TipoProducto.objects.get_or_create(codigo="PT", defaults={"pk": 3, "nombre": "Producto terminado"})[0]


PEDIDOS_URL = "/api/v1/ventas/pedidos/"
PEDIDO_DETALLE_URL = "/api/v1/ventas/pedido-detalle/"
PEDIDO_DETALLE_TALLA_URL = "/api/v1/ventas/pedido-detalle-talla/"
COTIZACIONES_URL = "/api/v1/ventas/cotizaciones/"
COTIZACION_DETALLE_URL = "/api/v1/ventas/cotizacion-detalle/"
COTIZACION_ONBOARDING_URL = "/api/v1/ventas/cotizaciones/onboarding/"
CLIENTES_URL = "/api/v1/terceros/clientes/"
MESA_CONTROL_URL = "/api/v1/ventas/mesa-control/"


def pedido_editar_mesa_control_url(pedido_id):
    return f"/api/v1/ventas/pedidos/{pedido_id}/editar-mesa-control/"


def pedido_editar_mesa_control_contexto_url(pedido_id):
    return f"/api/v1/ventas/pedidos/{pedido_id}/editar-mesa-control-contexto/"


class PedidoViewSetScopeTenantTests(TestCase):
    """``PedidoViewSet.get_queryset()``: quién ve qué pedidos.

    El branch de interés: un usuario **sin empresa** que **no** es superuser no
    entraba en ninguna condición y se llevaba los pedidos de todas las empresas.
    """

    @classmethod
    def _tenant(cls, codigo, codigo_sucursal, email):
        empresa = Empresa.objects.create(codigo=codigo, razon_social=f"{codigo} SA")
        sucursal = Sucursal.objects.create(
            empresa=empresa, codigo=codigo_sucursal, nombre=codigo_sucursal
        )
        cliente = Cliente.objects.create(empresa=empresa, nombre=f"Cliente {codigo}")
        usuario = Usuario.objects.create(
            username=email, email=email, empresa=empresa, sucursal_default=sucursal
        )
        _lectura_pedidos(usuario)  # #1740: aquí se prueba el alcance, no el código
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
        return {"empresa": empresa, "usuario": usuario, "pedido": pedido}

    @classmethod
    def setUpTestData(cls):
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.a = cls._tenant("acme", "MTY", "a@acme.test")
        cls.b = cls._tenant("globex", "GDL", "b@globex.test")

        cls.sin_empresa = Usuario.objects.create(
            username="huerfano", email="huerfano@nowhere.test"
        )
        # Con el código (#1740; sin empresa, #1038), el alcance sigue sin darle filas.
        _lectura_pedidos(cls.sin_empresa)
        cls.superuser = Usuario.objects.create(
            username="root", email="root@nowhere.test", is_superuser=True
        )
        cls.admin_a = Usuario.objects.create(
            username="admin_a",
            email="admin@acme.test",
            empresa=cls.a["empresa"],
            is_admin_empresa=True,
        )

    def _ids(self, user, url=PEDIDOS_URL):
        client = APIClient()
        client.force_authenticate(user=user)
        resp = client.get(url)
        self.assertEqual(resp.status_code, 200)
        return [row["id"] for row in resp.json()]

    # --- el branch roto -------------------------------------------------------

    def test_usuario_sin_empresa_y_sin_superuser_no_ve_ningun_pedido(self):
        """Antes caía fuera de toda condición y recibía los pedidos de todas."""
        self.assertEqual(self._ids(self.sin_empresa), [])

    def test_usuario_sin_empresa_tampoco_puede_hacer_retrieve(self):
        client = APIClient()
        client.force_authenticate(user=self.sin_empresa)
        resp = client.get(f"{PEDIDOS_URL}{self.a['pedido'].pk}/")
        self.assertEqual(resp.status_code, 404)

    def test_usuario_sin_empresa_no_esquiva_el_scope_con_el_filtro_q(self):
        """El filtro ``q``/``folio`` no debe reabrir lo que el scope cerró."""
        folio = self.a["pedido"].folio
        self.assertEqual(self._ids(self.sin_empresa, f"{PEDIDOS_URL}?q={folio}"), [])

    # --- no regresión en las ramas que ya eran correctas ----------------------

    def test_usuario_con_empresa_sigue_viendo_solo_la_suya(self):
        self.assertEqual(self._ids(self.a["usuario"]), [self.a["pedido"].pk])
        self.assertEqual(self._ids(self.b["usuario"]), [self.b["pedido"].pk])

    def test_admin_empresa_sigue_viendo_los_de_su_empresa(self):
        self.assertEqual(self._ids(self.admin_a), [self.a["pedido"].pk])

    def test_superuser_sin_empresa_activa_no_ve_ningun_pedido(self):
        """EC-798: el superusuario opera en su empresa activa, como todos."""
        self.assertEqual(self._ids(self.superuser), [])

    def test_superuser_ve_solo_su_empresa_activa(self):
        Usuario.objects.filter(pk=self.superuser.pk).update(empresa=self.a["pedido"].empresa)
        self.superuser.refresh_from_db()
        self.assertEqual(self._ids(self.superuser), [self.a["pedido"].pk])

    def test_filtro_q_sigue_funcionando_dentro_del_scope(self):
        folio = self.a["pedido"].folio
        self.assertEqual(
            self._ids(self.a["usuario"], f"{PEDIDOS_URL}?q={folio}"),
            [self.a["pedido"].pk],
        )
        self.assertEqual(
            self._ids(self.b["usuario"], f"{PEDIDOS_URL}?q={folio}"), []
        )


class PedidoMisPedidosFilterTests(TestCase):
    """``?mis_pedidos=true``: pedidos cuya cotización de origen creó el usuario.

    La cadena es ``pedido.cotizacion.vendedor``; ambos eslabones son NULL-ables,
    así que los pedidos sin cotización (o con cotización sin vendedor) quedan
    fuera por la semántica INNER JOIN del filtro — es el comportamiento buscado.

    Los dos vendedores viven a propósito en la **misma** empresa: así el filtro
    de empresa que ya existía no puede dar un falso verde.
    """

    @classmethod
    def _pedido(cls, folio, cotizacion=None):
        return Pedido.objects.create(
            empresa=cls.empresa,
            sucursal=cls.sucursal,
            cliente=cls.cliente,
            moneda=cls.moneda,
            cotizacion=cotizacion,
            folio=folio,
            persona_pagos="Pagos",
            correo_facturas="pagos@acme.test",
            telefono_pagos="8100000000",
            forma_pago="03",
            metodo_pago="PUE",
            uso_cfdi="G03",
        )

    @classmethod
    def _cotizacion(cls, vendedor):
        return Cotizacion.objects.create(
            empresa=cls.empresa,
            sucursal=cls.sucursal,
            cliente=cls.cliente,
            moneda=cls.moneda,
            vendedor=vendedor,
        )

    @classmethod
    def setUpTestData(cls):
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.sucursal = Sucursal.objects.create(
            empresa=cls.empresa, codigo="MTY", nombre="MTY"
        )
        cls.cliente = Cliente.objects.create(
            empresa=cls.empresa, nombre="Cliente ACME"
        )

        cls.vendedor_a = Usuario.objects.create(
            username="vendedor_a", email="vendedor.a@acme.test", empresa=cls.empresa
        )
        cls.vendedor_b = Usuario.objects.create(
            username="vendedor_b", email="vendedor.b@acme.test", empresa=cls.empresa
        )
        _lectura_pedidos(cls.vendedor_a, cls.vendedor_b)  # el código de "Mis pedidos" (#1740)

        cls.pedido_a = cls._pedido("PED-A", cotizacion=cls._cotizacion(cls.vendedor_a))
        cls.pedido_b = cls._pedido("PED-B", cotizacion=cls._cotizacion(cls.vendedor_b))
        # Tercer pedido creado directo, sin cotización de origen.
        cls.pedido_sin_cotizacion = cls._pedido("PED-SIN", cotizacion=None)

    def _ids(self, user, url=PEDIDOS_URL):
        client = APIClient()
        client.force_authenticate(user=user)
        resp = client.get(url)
        self.assertEqual(resp.status_code, 200)
        return [row["id"] for row in resp.json()]

    # --- el filtro nuevo ------------------------------------------------------

    def test_mis_pedidos_true_solo_devuelve_los_del_usuario_autenticado(self):
        self.assertEqual(
            self._ids(self.vendedor_a, f"{PEDIDOS_URL}?mis_pedidos=true"),
            [self.pedido_a.pk],
        )
        self.assertEqual(
            self._ids(self.vendedor_b, f"{PEDIDOS_URL}?mis_pedidos=true"),
            [self.pedido_b.pk],
        )

    def test_mis_pedidos_true_excluye_el_pedido_sin_cotizacion(self):
        """``cotizacion`` es NULL-able: ese pedido no es de nadie."""
        self.assertNotIn(
            self.pedido_sin_cotizacion.pk,
            self._ids(self.vendedor_a, f"{PEDIDOS_URL}?mis_pedidos=true"),
        )

    def test_mis_pedidos_acepta_1_y_mayusculas(self):
        for valor in ("1", "True", "TRUE"):
            with self.subTest(valor=valor):
                self.assertEqual(
                    self._ids(self.vendedor_a, f"{PEDIDOS_URL}?mis_pedidos={valor}"),
                    [self.pedido_a.pk],
                )

    # --- no regresión del comportamiento previo -------------------------------

    def test_sin_el_parametro_se_devuelven_todos_los_de_la_empresa(self):
        self.assertCountEqual(
            self._ids(self.vendedor_a),
            [self.pedido_a.pk, self.pedido_b.pk, self.pedido_sin_cotizacion.pk],
        )

    def test_valores_que_no_activan_el_filtro_se_ignoran(self):
        todos = [self.pedido_a.pk, self.pedido_b.pk, self.pedido_sin_cotizacion.pk]
        for valor in ("false", "foo", "0", ""):
            with self.subTest(valor=valor):
                self.assertCountEqual(
                    self._ids(self.vendedor_a, f"{PEDIDOS_URL}?mis_pedidos={valor}"),
                    todos,
                )

    def test_mis_pedidos_se_combina_con_el_filtro_q(self):
        """Ambos filtros viven en el mismo ``get_queryset``; deben componerse."""
        self.assertEqual(
            self._ids(
                self.vendedor_a, f"{PEDIDOS_URL}?mis_pedidos=true&q={self.pedido_a.folio}"
            ),
            [self.pedido_a.pk],
        )
        # El folio de B existe, pero no es del vendedor A.
        self.assertEqual(
            self._ids(
                self.vendedor_a, f"{PEDIDOS_URL}?mis_pedidos=true&q={self.pedido_b.folio}"
            ),
            [],
        )


class PedidoDetalleScopeTenantTests(TestCase):
    """``PedidoDetalleViewSet``/``PedidoDetalleTallaViewSet``: aislamiento tenant.

    Sin ``get_queryset`` estos ViewSets servían los renglones de **todas** las
    empresas (list/retrieve/patch). El scope se resuelve por la cadena de FK al
    ``Pedido`` — misma convención empresa-only que ``PedidoViewSet``.
    """

    @classmethod
    def _tenant(cls, codigo, codigo_sucursal, email):
        empresa = Empresa.objects.create(codigo=codigo, razon_social=f"{codigo} SA")
        sucursal = Sucursal.objects.create(
            empresa=empresa, codigo=codigo_sucursal, nombre=codigo_sucursal
        )
        cliente = Cliente.objects.create(empresa=empresa, nombre=f"Cliente {codigo}")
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
        producto = Producto.objects.create(tipo=_tipo_producto(), empresa=empresa, nombre=f"Prod {codigo}")
        detalle = PedidoDetalle.objects.create(pedido=pedido, producto=producto)
        talla_row = PedidoDetalleTalla.objects.create(
            pedido_detalle=detalle, talla=cls.talla, cantidad=5
        )
        return {
            "usuario": usuario,
            "pedido": pedido,
            "producto": producto,
            "detalle": detalle,
            "talla_row": talla_row,
        }

    @classmethod
    def setUpTestData(cls):
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.talla = Talla.objects.create(nombre="M")
        cls.a = cls._tenant("acme", "MTY", "a@acme.test")
        cls.b = cls._tenant("globex", "GDL", "b@globex.test")
        cls.sin_empresa = Usuario.objects.create(
            username="huerfano", email="huerfano@nowhere.test"
        )
        cls.superuser = Usuario.objects.create(
            username="root", email="root@nowhere.test", is_superuser=True
        )

    def _client(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def _ids(self, user, url):
        resp = self._client(user).get(url)
        self.assertEqual(resp.status_code, 200)
        return [row["id"] for row in resp.json()]

    # --- PedidoDetalle --------------------------------------------------------

    def test_detalle_list_scoped_por_empresa(self):
        # ``assertCountEqual``: el endpoint no define ``ordering`` (ni el ViewSet ni
        # el modelo), así que el orden de la lista depende de la BD. Comparar por
        # membresía+cardinalidad evita que se vuelva flaky cuando un tenant tenga
        # varios renglones.
        self.assertCountEqual(
            self._ids(self.a["usuario"], PEDIDO_DETALLE_URL), [self.a["detalle"].pk]
        )
        self.assertCountEqual(
            self._ids(self.b["usuario"], PEDIDO_DETALLE_URL), [self.b["detalle"].pk]
        )

    def test_detalle_retrieve_cross_tenant_es_404(self):
        resp = self._client(self.a["usuario"]).get(
            f"{PEDIDO_DETALLE_URL}{self.b['detalle'].pk}/"
        )
        self.assertEqual(resp.status_code, 404)

    def test_detalle_patch_cross_tenant_es_404(self):
        """PATCH cross-tenant no debe poder modificar el renglón de otra empresa."""
        resp = self._client(self.a["usuario"]).patch(
            f"{PEDIDO_DETALLE_URL}{self.b['detalle'].pk}/",
            {"precio_unitario": "999.99"},
            format="json",
        )
        self.assertEqual(resp.status_code, 404)

    # --- PedidoDetalle: aislamiento del path de ESCRITURA (FK ``pedido``) ------

    def test_detalle_post_pedido_cross_tenant_es_rechazado(self):
        """POST creando un renglón hacia el pedido de OTRA empresa -> 400.

        Vector distinto al retrieve/patch por id: aquí el id del renglón no
        existe todavía; el usuario inyecta la línea vía la FK ``pedido``.
        """
        resp = self._client(self.a["usuario"]).post(
            PEDIDO_DETALLE_URL,
            {"pedido": self.b["pedido"].pk, "producto": self.a["producto"].pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("pedido", resp.json())

    def test_detalle_patch_reasignar_pedido_cross_tenant_es_rechazado(self):
        """PATCH del renglón PROPIO moviéndolo al pedido de otra empresa -> 400.

        El renglón sí es visible (es de A), pero reasignar ``pedido`` a B lo
        sacaría del scope de A; debe rechazarse y no persistir el cambio.
        """
        detalle_a = self.a["detalle"]
        resp = self._client(self.a["usuario"]).patch(
            f"{PEDIDO_DETALLE_URL}{detalle_a.pk}/",
            {"pedido": self.b["pedido"].pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 400)
        detalle_a.refresh_from_db()
        self.assertEqual(detalle_a.pedido_id, self.a["pedido"].pk)

    def test_detalle_post_mismo_tenant_ok(self):
        """No es falso positivo: POST hacia el pedido propio -> 201."""
        resp = self._client(self.a["usuario"]).post(
            PEDIDO_DETALLE_URL,
            {"pedido": self.a["pedido"].pk, "producto": self.a["producto"].pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 201)

    def test_detalle_categoria_de_otra_empresa_es_rechazada(self):
        """#1036: ``categoria_producto`` se valida como ``producto`` (POST y PATCH)."""
        ajena = CategoriaProducto.objects.create(
            empresa=self.b["pedido"].empresa, nombre="Ajena", codigo="AJE", descripcion="x",
        )
        client = self._client(self.a["usuario"])
        resp = client.post(
            PEDIDO_DETALLE_URL,
            {"pedido": self.a["pedido"].pk, "producto": self.a["producto"].pk, "categoria_producto": ajena.pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("categoria_producto", resp.data)
        resp = client.patch(
            f"{PEDIDO_DETALLE_URL}{self.a['detalle'].pk}/", {"categoria_producto": ajena.pk}, format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.data)
        self.a["detalle"].refresh_from_db()
        self.assertIsNone(self.a["detalle"].categoria_producto_id)

    def test_alta_de_pedido_y_cotizacion_sin_empresa_es_400_explicito(self):
        """#1036: sin empresa activa, 400 en ``empresa`` antes de validar el body; la
        cotización se creaba con ``empresa=None``."""
        client = self._client(self.sin_empresa)
        # Onboarding de cotizaciones, igual (#1313).
        for url in ("/api/v1/ventas/pedidos/", "/api/v1/ventas/cotizaciones/", COTIZACION_ONBOARDING_URL):
            resp = client.post(url, {}, format="json")
            self.assertEqual(resp.status_code, 400, url)
            self.assertEqual(resp.data, {"empresa": ["El usuario no tiene empresa activa."]}, url)

    def test_header_de_mesa_control_rechaza_moneda_privada_de_otra_empresa(self):
        """#1036: ``editar-mesa-control`` valida ``moneda`` como el alta del pedido."""
        from types import SimpleNamespace

        from ventas.api.serializers import PedidoMesaControlHeaderSerializer

        ajena = Moneda.objects.create(codigo_iso="ZZA", nombre="Ajena", empresa=self.b["pedido"].empresa)
        propia = Moneda.objects.create(codigo_iso="ZZP", nombre="Propia", empresa=self.a["pedido"].empresa)
        serializer = PedidoMesaControlHeaderSerializer(context={"request": SimpleNamespace(user=self.a["usuario"])})
        self.assertEqual(serializer.validate_moneda(self.moneda), self.moneda)  # global
        self.assertEqual(serializer.validate_moneda(propia), propia)
        with self.assertRaises(DRFValidationError):
            serializer.validate_moneda(ajena)

    def test_detalle_sin_empresa_no_ve_nada(self):
        self.assertEqual(self._ids(self.sin_empresa, PEDIDO_DETALLE_URL), [])
        resp = self._client(self.sin_empresa).get(
            f"{PEDIDO_DETALLE_URL}{self.a['detalle'].pk}/"
        )
        self.assertEqual(resp.status_code, 404)

    def test_detalle_superuser_sin_empresa_no_ve_nada(self):
        """EC-798: solo la empresa activa, superusuario incluido."""
        self.assertEqual(self._ids(self.superuser, PEDIDO_DETALLE_URL), [])

    # --- PedidoDetalleTalla ---------------------------------------------------

    def test_talla_list_scoped_por_empresa(self):
        # ``assertCountEqual``: sin ``ordering`` el orden de la lista lo decide la
        # BD; comparamos por membresía+cardinalidad. Ver nota en
        # ``test_detalle_list_scoped_por_empresa``.
        self.assertCountEqual(
            self._ids(self.a["usuario"], PEDIDO_DETALLE_TALLA_URL),
            [self.a["talla_row"].pk],
        )
        self.assertCountEqual(
            self._ids(self.b["usuario"], PEDIDO_DETALLE_TALLA_URL),
            [self.b["talla_row"].pk],
        )

    def test_talla_retrieve_cross_tenant_es_404(self):
        resp = self._client(self.a["usuario"]).get(
            f"{PEDIDO_DETALLE_TALLA_URL}{self.b['talla_row'].pk}/"
        )
        self.assertEqual(resp.status_code, 404)

    def test_talla_patch_cross_tenant_es_404(self):
        resp = self._client(self.a["usuario"]).patch(
            f"{PEDIDO_DETALLE_TALLA_URL}{self.b['talla_row'].pk}/",
            {"cantidad": 999},
            format="json",
        )
        self.assertEqual(resp.status_code, 404)

    # --- PedidoDetalleTalla: aislamiento de ESCRITURA (FK ``pedido_detalle``) --

    def test_talla_post_pedido_detalle_cross_tenant_es_rechazado(self):
        """POST colgando una talla del renglón de OTRA empresa -> 400."""
        resp = self._client(self.a["usuario"]).post(
            PEDIDO_DETALLE_TALLA_URL,
            {
                "pedido_detalle": self.b["detalle"].pk,
                "talla": self.talla.pk,
                "cantidad": 3,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("pedido_detalle", resp.json())

    def test_talla_patch_reasignar_pedido_detalle_cross_tenant_es_rechazado(self):
        """PATCH de la talla propia reasignando ``pedido_detalle`` a B -> 400."""
        talla_a = self.a["talla_row"]
        resp = self._client(self.a["usuario"]).patch(
            f"{PEDIDO_DETALLE_TALLA_URL}{talla_a.pk}/",
            {"pedido_detalle": self.b["detalle"].pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 400)
        talla_a.refresh_from_db()
        self.assertEqual(talla_a.pedido_detalle_id, self.a["detalle"].pk)

    def test_talla_post_mismo_tenant_ok(self):
        """No es falso positivo: POST colgando del renglón propio -> 201."""
        resp = self._client(self.a["usuario"]).post(
            PEDIDO_DETALLE_TALLA_URL,
            {
                "pedido_detalle": self.a["detalle"].pk,
                "talla": self.talla.pk,
                "cantidad": 3,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201)

    def test_talla_sin_empresa_no_ve_nada(self):
        self.assertEqual(self._ids(self.sin_empresa, PEDIDO_DETALLE_TALLA_URL), [])

    def test_talla_superuser_sin_empresa_no_ve_nada(self):
        """EC-798: solo la empresa activa, superusuario incluido."""
        self.assertEqual(self._ids(self.superuser, PEDIDO_DETALLE_TALLA_URL), [])


class TiposServicioBordadoValidacionTests(TestCase):
    """``bordado_config.tipos_servicio``: validación en el alta de cotización.

    El defecto que cubren estos tests: ``validar_tipos_servicio_array`` lanza la
    ``ValidationError`` de **Django**, pero ``ventas/utils/helpers.py`` sólo
    atrapaba la de **DRF**. Al no ser la misma clase, la excepción escapaba del
    ``except`` y salía del view como error no manejado —HTTP 500— en lugar del
    400 que corresponde a un valor inválido enviado por el cliente.
    """

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.sucursal = Sucursal.objects.create(
            empresa=cls.empresa, codigo="MTY", nombre="MTY"
        )
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente ACME")
        cls.talla = Talla.objects.create(nombre="M")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera")
        cls.vendedor = Usuario.objects.create(
            username="vendedor@acme.test",
            email="vendedor@acme.test",
            empresa=cls.empresa,
            sucursal_default=cls.sucursal,
        )

    def _payload(self, tipos_servicio):
        """Alta mínima de cotización con una talla bordada.

        ``oportunidad`` viaja explícito porque el modelo lo declara ``null=True``
        sin ``blank=True``: DRF lo marca requerido aunque acepte ``None``.
        """
        bordado_config = {"ubicaciones": [], "puntadas": 1000}
        if tipos_servicio is not None:
            bordado_config["tipos_servicio"] = tipos_servicio
        return {
            "cotizacion": {
                "cliente": self.cliente.pk,
                "sucursal": self.sucursal.pk,
                "moneda": self.moneda.pk,
                "oportunidad": None,
                "tipo_pedido": 1,
            },
            "detalle": [
                {
                    "producto": self.producto.pk,
                    "precio_unitario": "10.00",
                    "tallas": [
                        {
                            "talla": self.talla.pk,
                            "cantidad": 2,
                            "lleva_bordado": True,
                            "bordado_config": bordado_config,
                        }
                    ],
                }
            ],
        }

    def _post(self, tipos_servicio):
        client = APIClient()
        client.force_authenticate(user=self.vendedor)
        return client.post(
            COTIZACION_ONBOARDING_URL, self._payload(tipos_servicio), format="json"
        )

    # --- el validador aislado -------------------------------------------------

    def test_validador_acepta_arreglo_valido(self):
        valores = [
            TipoServicioBordado.NUEVO_PONCHADO.value,
            TipoServicioBordado.DTF.value,
        ]
        self.assertEqual(validar_tipos_servicio_array(valores), valores)

    def test_validador_acepta_arreglo_vacio_y_none(self):
        self.assertEqual(validar_tipos_servicio_array([]), [])
        self.assertEqual(validar_tipos_servicio_array(None), [])

    def test_validador_lanza_la_validation_error_de_django(self):
        """La clase que lanza es la de Django, NO la de DRF.

        Es justo lo que hacía inútil el ``except`` del caller. Si algún día se
        cambia a la de DRF, este test avisa para revisar helpers.py.
        """
        with self.assertRaises(DjangoValidationError):
            validar_tipos_servicio_array(["NO_EXISTE"])
        self.assertNotIsInstance(DjangoValidationError("x"), DRFValidationError)

    def test_validador_rechaza_duplicados_y_no_lista(self):
        with self.assertRaises(DjangoValidationError):
            validar_tipos_servicio_array(["DTF", "DTF"])
        with self.assertRaises(DjangoValidationError):
            validar_tipos_servicio_array("DTF")

    # --- el caller: debe relanzar como error de DRF ---------------------------

    def test_save_cotizacion_detalle_relanza_como_validation_error_de_drf(self):
        """Regresión directa del defecto: la excepción que sale es la de DRF.

        Antes salía la de Django y DRF no la convertía en 400.
        """
        cotizacion = Cotizacion.objects.create(
            empresa=self.empresa, vendedor=self.vendedor, estatus=1
        )
        rows = self._payload(["NO_EXISTE"])["detalle"]
        with self.assertRaises(DRFValidationError):
            _save_cotizacion_detalle(cotizacion, rows, self.empresa, self.vendedor)

    # --- extremo a extremo por HTTP -------------------------------------------

    def test_valor_invalido_responde_400_y_no_500(self):
        resp = self._post(["NO_EXISTE"])
        self.assertEqual(resp.status_code, 400)

    def test_el_400_nombra_el_valor_invalido_y_los_aceptados(self):
        cuerpo = str(self._post(["NO_EXISTE"]).json())
        self.assertIn("NO_EXISTE", cuerpo)
        for valor in TipoServicioBordado.values:
            self.assertIn(valor, cuerpo)

    def test_duplicados_responden_400(self):
        self.assertEqual(self._post(["DTF", "DTF"]).status_code, 400)

    def test_arreglo_valido_se_acepta_y_se_persiste(self):
        valores = [
            TipoServicioBordado.SUBLIMADO.value,
            TipoServicioBordado.REVELADO.value,
        ]
        resp = self._post(valores)
        self.assertEqual(resp.status_code, 201)
        fila = CotizacionDetalleTalla.objects.get()
        self.assertEqual(fila.bordado_config["tipos_servicio"], valores)

    def test_arreglo_vacio_se_acepta(self):
        resp = self._post([])
        self.assertEqual(resp.status_code, 201)
        fila = CotizacionDetalleTalla.objects.get()
        self.assertEqual(fila.bordado_config["tipos_servicio"], [])

    def test_bordado_config_sin_la_clave_sigue_siendo_valido(self):
        """La validación sólo aplica si el cliente manda ``tipos_servicio``."""
        resp = self._post(None)
        self.assertEqual(resp.status_code, 201)
        fila = CotizacionDetalleTalla.objects.get()
        self.assertNotIn("tipos_servicio", fila.bordado_config)


class RequiereProduccionMuestraTests(TestCase):
    """``requiere_produccion`` (Cotizacion/Pedido) se deriva de si el renglón
    trae ``producto_nombre_externo`` (muestra sin catálogo) o no — nunca lo
    manda el cliente, lo calcula el servidor en cada guardado."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.sucursal = Sucursal.objects.create(
            empresa=cls.empresa, codigo="MTY", nombre="MTY"
        )
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente ACME")
        cls.talla = Talla.objects.create(nombre="M")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera")
        cls.vendedor = Usuario.objects.create(
            username="vendedor_muestra@acme.test",
            email="vendedor_muestra@acme.test",
            empresa=cls.empresa,
            sucursal_default=cls.sucursal,
        )

    def _cotizacion(self):
        return Cotizacion.objects.create(
            empresa=self.empresa, vendedor=self.vendedor, estatus=1
        )

    def test_muestra_sin_catalogo_activa_requiere_produccion(self):
        cotizacion = self._cotizacion()
        _save_cotizacion_detalle(
            cotizacion,
            [
                {
                    "producto_nombre_externo": "Gorra bordada muestra cliente X",
                    "precio_unitario": "50.00",
                    "tallas": [{"talla": self.talla.pk, "cantidad": 1}],
                }
            ],
            self.empresa,
            self.vendedor,
        )
        fila = CotizacionDetalleTalla.objects.get()
        self.assertTrue(fila.requiere_produccion)

    def test_producto_de_catalogo_no_activa_requiere_produccion(self):
        cotizacion = self._cotizacion()
        _save_cotizacion_detalle(
            cotizacion,
            [
                {
                    "producto": self.producto.pk,
                    "precio_unitario": "50.00",
                    "tallas": [{"talla": self.talla.pk, "cantidad": 1}],
                }
            ],
            self.empresa,
            self.vendedor,
        )
        fila = CotizacionDetalleTalla.objects.get()
        self.assertFalse(fila.requiere_produccion)

    def test_onboarding_end_to_end_marca_requiere_produccion(self):
        client = APIClient()
        client.force_authenticate(user=self.vendedor)
        payload = {
            "cotizacion": {
                "cliente": self.cliente.pk,
                "sucursal": self.sucursal.pk,
                "moneda": self.moneda.pk,
                "oportunidad": None,
                "tipo_pedido": 2,
            },
            "detalle": [
                {
                    "producto_nombre_externo": "Playera muestra bordado logo",
                    "precio_unitario": "50.00",
                    "tallas": [{"talla": self.talla.pk, "cantidad": 1}],
                }
            ],
        }
        resp = client.post(COTIZACION_ONBOARDING_URL, payload, format="json")
        self.assertEqual(resp.status_code, 201)
        fila = CotizacionDetalleTalla.objects.get()
        self.assertTrue(fila.requiere_produccion)
        self.assertIsNone(fila.cotizacion_detalle.producto_id)


class PedidoMesaControlUpdateTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.empresa_b = Empresa.objects.create(
            codigo="globex", razon_social="Globex SA"
        )
        cls.sucursal = Sucursal.objects.create(
            empresa=cls.empresa, codigo="MTY", nombre="Matriz"
        )
        cls.sucursal_b = Sucursal.objects.create(
            empresa=cls.empresa_b, codigo="GDL", nombre="GDL"
        )
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.cliente = Cliente.objects.create(
            empresa=cls.empresa,
            nombre="Cliente ACME",
            razon_social="Cliente ACME SA",
        )
        cls.almacen = Almacen.objects.create(
            empresa=cls.empresa,
            sucursal=cls.sucursal,
            codigo="ALM-PT",
            nombre="Almacen PT",
            tipo_almacen=TipoAlmacen.PRODUCTO_TERMINADO,
            permite_salida=True,
        )
        cls.talla_m = Talla.objects.create(nombre="M")
        cls.talla_l = Talla.objects.create(nombre="L")
        cls.producto_a = Producto.objects.create(
            tipo=_tipo_producto(),
            empresa=cls.empresa, nombre="Playera Industrial", codigo="PLAY"
        )
        cls.producto_b = Producto.objects.create(
            tipo=_tipo_producto(),
            empresa=cls.empresa, nombre="Chamarra Softshell", codigo="CHAM"
        )
        cls.admin_mesa = Usuario.objects.create(
            username="mesa_admin",
            email="mesa_admin@acme.test",
            empresa=cls.empresa,
            sucursal_default=cls.sucursal,
            is_admin_empresa=True,
        )
        cls.usuario_sin_permiso = Usuario.objects.create(
            username="vendedor",
            email="vendedor@acme.test",
            empresa=cls.empresa,
            sucursal_default=cls.sucursal,
        )
        cls.mesa_no_admin = Usuario.objects.create(
            username="mesa_operativa",
            email="mesa_operativa@acme.test",
            empresa=cls.empresa,
            sucursal_default=cls.sucursal,
        )
        cls.admin_otra_empresa = Usuario.objects.create(
            username="mesa_globex",
            email="mesa_globex@globex.test",
            empresa=cls.empresa_b,
            sucursal_default=cls.sucursal_b,
            is_admin_empresa=True,
        )
        cls.rol_mesa_control = Rol.objects.create(
            empresa=cls.empresa,
            codigo="MESACONTROL-0002",
            nombre="Mesa-de-control",
            estatus=Rol.Estatus.ACTIVO,
            clave_departamento=None,
        )
        _con_claves(cls.rol_mesa_control, CLAVES_LECTURA_MESA)
        UsuarioRol.objects.create(
            usuario=cls.mesa_no_admin,
            rol=cls.rol_mesa_control,
            empresa=cls.empresa,
        )

        cls.cotizacion = Cotizacion.objects.create(
            empresa=cls.empresa,
            sucursal=cls.sucursal,
            cliente=cls.cliente,
            moneda=cls.moneda,
            tipo_pedido=1,
            estatus=3,
            persona_pagos="Pagos Iniciales",
            correo_facturas="facturas@acme.test",
            telefono_pagos="8100000000",
            forma_pago="03",
            metodo_pago="PUE",
            uso_cfdi="G03",
            subtotal="100.00",
            gran_total="116.00",
        )
        _save_cotizacion_detalle(
            cls.cotizacion,
            [
                {
                    "producto": cls.producto_a.pk,
                    "precio_lista": "100.00",
                    "precio_unitario": "95.00",
                    "costo_unitario": "70.00",
                    "tallas": [{"talla": cls.talla_m.pk, "cantidad": 2}],
                }
            ],
            cls.empresa,
            cls.admin_mesa,
        )
        CotizacionServicioExtra.objects.create(
            cotizacion=cls.cotizacion,
            nombre="Servicio inicial",
            monto="20.00",
            cantidad=1,
            visible_en_factura=True,
        )

        cls.pedido = Pedido.objects.create(
            empresa=cls.empresa,
            sucursal=cls.sucursal,
            cliente=cls.cliente,
            cotizacion=cls.cotizacion,
            moneda=cls.moneda,
            tipo_pedido=1,
            estatus=3,
            folio="P-000001",
            folio_consecutivo=1,
            persona_pagos="Pagos Iniciales",
            correo_facturas="facturas@acme.test",
            telefono_pagos="8100000000",
            forma_pago="03",
            metodo_pago="PUE",
            uso_cfdi="G03",
            subtotal="100.00",
            gran_total="116.00",
        )
        pedido_det = PedidoDetalle.objects.create(
            pedido=cls.pedido,
            producto=cls.producto_a,
            precio_lista="100.00",
            precio_unitario="95.00",
            costo_unitario="70.00",
            subtotal_linea="0.00",
        )
        PedidoDetalleTalla.objects.create(
            pedido_detalle=pedido_det,
            talla=cls.talla_m,
            cantidad=2,
            precio_unitario="95.00",
            subtotal_talla="0.00",
        )
        PedidoServicioExtra.objects.create(
            pedido=cls.pedido,
            nombre="Servicio inicial",
            monto="20.00",
            cantidad=1,
            visible_en_factura=True,
        )

        cls.pedido_sin_cotizacion = Pedido.objects.create(
            empresa=cls.empresa,
            sucursal=cls.sucursal,
            cliente=cls.cliente,
            moneda=cls.moneda,
            tipo_pedido=1,
            estatus=3,
            folio="P-000002",
            folio_consecutivo=2,
            persona_pagos="Pagos",
            correo_facturas="pagos@acme.test",
            telefono_pagos="8100000011",
            forma_pago="03",
            metodo_pago="PUE",
            uso_cfdi="G03",
        )

    def _client(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def _payload(self):
        pedido_detalle = self.pedido.detalles.first()
        talla_existente = pedido_detalle.tallas.first()
        return {
            "pedido": {
                "sucursal": self.sucursal.pk,
                "cliente": self.cliente.pk,
                "moneda": self.moneda.pk,
                "tipo_pedido": 2,
                "recompra": True,
                "chat_online": False,
                "pedido_online": True,
                "prospeccion": False,
                "recomendacion": False,
                "amazon": False,
                "google": True,
                "publicidad": False,
                "mercado_libre": False,
                "redes_sociales": True,
                "otro": False,
                "mailing": False,
                "persona_pagos": "Pagos Mesa",
                "correo_facturas": "mesa@acme.test",
                "telefono_pagos": "8111111111",
                "oc": "OC-MESA-01",
                "forma_pago": "03",
                "metodo_pago": "PUE",
                "uso_cfdi": "G03",
                "cliente_razon_social": "Cliente ACME SA",
                "cliente_nombre": "Cliente ACME",
                "cliente_rfc": "XAXX010101000",
                "cliente_regimen_fiscal": None,
                "cliente_direccion_fiscal": "Av. Siempre Viva 123",
                "cliente_colonia": "Centro",
                "cliente_codigo_postal": "64000",
                "cliente_ciudad": "Monterrey",
                "cliente_estado": "Nuevo Leon",
                "cliente_giro_empresarial": "Industria",
                "anticipo_total": False,
                "anticipo_parcial": True,
                "vendedor_autoriza": True,
                "pago_antes_embarque": False,
                "por_confirmar": False,
                "otra_cantidad": False,
                "monto": "25.00",
                "empaque_ecologico": True,
                "embarque_parcial": False,
                "comentarios_parcialidad": "Sin parcialidades",
                "destinatario": "Recibo General",
                "empresa_envio": "Paqueteria Demo",
                "telefono_envio": "8222222222",
                "celular_envio": "8333333333",
                "direccion_envio": "Calle Entrega 456",
                "colonia_envio": "Obrera",
                "codigo_postal": "64100",
                "ciudad_envio": "Monterrey",
                "estado_envio": "Nuevo Leon",
                "referencias": "Puerta 3",
                "envio": "15.00",
                "programa_bordados": "0.00",
                "bordado_pantalones_extras": "0.00",
                "bordado_logotipo": False,
                "serigrafia": "10.00",
                "reflejante": "5.00",
                "observaciones": "Actualizado por mesa",
                "flete": "12.00",
                "seguros": "3.00",
                "anticipo": "0.00",
                "subtotal": "250.00",
                "descuento_global": "0.00",
                "ieps": "0.00",
                "iva": 16,
                "gran_total": "290.00",
            },
            "detalle": [
                {
                    "id": pedido_detalle.pk,
                    "producto": self.producto_a.pk,
                    "precio_lista": "150.00",
                    "precio_unitario": "125.00",
                    "costo_unitario": "82.00",
                    "tallas": [
                        {
                            "talla": talla_existente.talla_id,
                            "cantidad": 3,
                            "lleva_bordado": True,
                            "bordado_config": {"ubicaciones": [{"codigo": "PE"}]},
                        },
                    ],
                }
            ],
            "servicios_extras": [
                {
                    "nombre": "Urgencia",
                    "monto": "50.00",
                    "cantidad": 2,
                    "visible_en_factura": False,
                }
            ],
        }

    def test_sku_sin_variante_del_catalogo_oficial_usa_sus_claves_proscai(self):
        """#1686, #1756: el catálogo oficial no tiene ``codigo``. Sin variante, el SKU se
        arma como el alta oficial de variantes (``cod_proscai`` + clave Proscai del color
        + clave Proscai de la talla), no con ``Color.codigo`` ni el nombre de la talla.
        Si falta el ``cod_proscai`` o alguna clave, ``None``: no se inventa uno. El
        catálogo de desarrollo (con ``codigo``) sigue igual."""
        Talla.objects.filter(pk=self.talla_m.pk).update(cod_proscai="M")  # L, sin clave
        con_clave = Color.objects.create(nombre="Arena 1756", codigo="703", cod_proscai="ARE", codigo_hex="#ccc")
        sin_clave = Color.objects.create(nombre="Azul 1756", codigo="704", codigo_hex="#00f")
        oficial, sin_codigo, desarrollo = (
            Producto.objects.create(
                tipo=_tipo_producto(), empresa=self.empresa, nombre=nombre, codigo=codigo, cod_proscai=cod_proscai,
            )
            for nombre, codigo, cod_proscai in (
                ("Oficial 1756", None, "B00066"), ("Sin código 1686", None, ""), ("Desarrollo 1756", "DEV", ""),
            )
        )
        renglones = ((oficial, con_clave), (oficial, sin_clave), (sin_codigo, con_clave), (desarrollo, con_clave))
        filas = [
            {"producto": producto.pk, "color": color.pk, "precio_lista": "1", "precio_unitario": "1",
             "tallas": [{"talla": self.talla_m.pk, "cantidad": 1}, {"talla": self.talla_l.pk, "cantidad": 1}]}
            for producto, color in renglones
        ]
        _save_cotizacion_detalle(self.cotizacion, filas, self.empresa, self.admin_mesa)
        skus = {
            (producto, color, talla): sku
            for producto, color, talla, sku in CotizacionDetalleTalla.objects.filter(
                cotizacion_detalle__cotizacion=self.cotizacion,
            ).values_list("cotizacion_detalle__producto_id", "cotizacion_detalle__color_id", "talla_id", "sku")
        }
        m, l = self.talla_m.pk, self.talla_l.pk
        self.assertEqual(skus, {
            # El SKU que daría ``producto-variante/onboarding/`` para ese color y talla.
            (oficial.pk, con_clave.pk, m): "B00066AREM",
            (oficial.pk, con_clave.pk, l): None,
            (oficial.pk, sin_clave.pk, m): None,
            (oficial.pk, sin_clave.pk, l): None,
            (sin_codigo.pk, con_clave.pk, m): None,
            (sin_codigo.pk, con_clave.pk, l): None,
            (desarrollo.pk, con_clave.pk, m): "DEV703M",
            (desarrollo.pk, con_clave.pk, l): "DEV703L",
        })

    def test_usuario_sin_permiso_recibe_error(self):
        response = self._client(self.usuario_sin_permiso).post(
            pedido_editar_mesa_control_url(self.pedido.pk),
            self._payload(),
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("permiso", response.json())

    def test_admin_de_otra_empresa_recibe_404(self):
        response = self._client(self.admin_otra_empresa).post(
            pedido_editar_mesa_control_url(self.pedido.pk),
            self._payload(),
            format="json",
        )
        self.assertEqual(response.status_code, 404)

    def test_falla_si_el_pedido_no_tiene_cotizacion_relacionada(self):
        response = self._client(self.admin_mesa).post(
            pedido_editar_mesa_control_url(self.pedido_sin_cotizacion.pk),
            self._payload(),
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("pedido", response.json())

    def test_conserva_un_producto_dado_de_baja_ya_ligado(self):
        # #1738: la línea reenviada con su mismo producto se guarda aunque esté inactivo,
        # en el pedido y en la cotización que se sincroniza.
        Producto.objects.filter(pk=self.producto_a.pk).update(activo=False)
        response = self._client(self.admin_mesa).post(
            pedido_editar_mesa_control_url(self.pedido.pk), self._payload(), format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            list(PedidoDetalle.objects.filter(pedido=self.pedido).values_list("producto_id", flat=True)),
            [self.producto_a.pk],
        )
        self.assertEqual(
            list(CotizacionDetalle.objects.filter(cotizacion=self.cotizacion).values_list("producto_id", flat=True)),
            [self.producto_a.pk],
        )

    def test_no_cambia_una_linea_a_un_producto_dado_de_baja(self):
        Producto.objects.filter(pk=self.producto_b.pk).update(activo=False)
        payload = self._payload()
        payload["detalle"][0]["producto"] = self.producto_b.pk
        response = self._client(self.admin_mesa).post(
            pedido_editar_mesa_control_url(self.pedido.pk), payload, format="json",
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json(), {"detalle": f"Producto inválido: {self.producto_b.pk}"})

    def test_recomprar_con_producto_dado_de_baja_no_crea_cotizacion(self):
        # #1737: antes creaba un borrador imposible de guardar (y no se puede borrar).
        url = f"/api/v1/ventas/pedidos/{self.pedido.pk}/recomprar/"
        Producto.objects.filter(pk=self.producto_a.pk).update(activo=False)
        antes = Cotizacion.objects.count()
        response = self._client(self.admin_mesa).post(url, {}, format="json")
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(
            response.json()["productos_inactivos"], [{"id": self.producto_a.pk, "nombre": "Playera Industrial"}],
        )
        self.assertEqual(Cotizacion.objects.count(), antes)
        Producto.objects.filter(pk=self.producto_a.pk).update(activo=True)
        self.assertEqual(self._client(self.admin_mesa).post(url, {}, format="json").status_code, 201)

    def test_contexto_reporta_pedido_editable_sin_bloqueos(self):
        response = self._client(self.admin_mesa).get(
            pedido_editar_mesa_control_contexto_url(self.pedido.pk)
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["editable"])
        self.assertEqual(body["modo"], "estricto_contable_operativo")
        self.assertTrue(body["requiere_ids_detalle"])
        self.assertEqual(body["bloqueos"], [])

    def test_usuario_mesa_control_no_admin_si_puede_abrir_contexto(self):
        response = self._client(self.mesa_no_admin).get(
            pedido_editar_mesa_control_contexto_url(self.pedido.pk)
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["editable"])

    def test_editar_mesa_control_consulta_los_roles_una_vez(self):
        """EC-784: el permiso de mesa de control, el filtro de importes y los
        documentos del pedido comparten las claves de departamento del usuario."""
        Cotizacion.objects.filter(pk=self.cotizacion.pk).update(vendedor=self.mesa_no_admin)
        client = self._client(self.mesa_no_admin)
        with CaptureQueriesContext(connection) as consultas:
            response = client.post(
                pedido_editar_mesa_control_url(self.pedido.pk), self._payload(), format="json",
            )
        self.assertEqual(response.status_code, 200, response.content)
        roles = sum('"usuarios_roles"' in q["sql"] for q in consultas.captured_queries)
        self.assertEqual(roles, 1)

    def test_edicion_mesa_control_actualiza_pedido_y_cotizacion_sin_inventario(self):
        Cotizacion.objects.filter(pk=self.cotizacion.pk).update(vendedor=self.mesa_no_admin)
        response = self._client(self.admin_mesa).post(
            pedido_editar_mesa_control_url(self.pedido.pk),
            self._payload(),
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["sincronizado"])
        self.assertEqual(response.json()["modo"], "estricto_contable_operativo")

        self.pedido.refresh_from_db()
        self.cotizacion.refresh_from_db()

        self.assertEqual(self.pedido.tipo_pedido, 2)
        self.assertEqual(self.pedido.persona_pagos, "Pagos Mesa")
        self.assertEqual(self.pedido.oc, "OC-MESA-01")
        # #1832: de los renglones (3 × 125), no el ``subtotal`` del payload (250).
        self.assertEqual(str(self.pedido.subtotal), "375.00")
        self.assertEqual(self.pedido.folio, "P-000001")

        self.assertEqual(self.cotizacion.tipo_pedido, 2)
        self.assertEqual(self.cotizacion.persona_pagos, "Pagos Mesa")
        self.assertEqual(self.cotizacion.oc, "OC-MESA-01")
        self.assertEqual(str(self.cotizacion.subtotal), "375.00")
        self.assertEqual(self.cotizacion.estatus, 3)
        self.assertIsNotNone(self.cotizacion.aprobado_snapshot)
        n = Notificacion.objects.get(tipo="cotizacion_editada_mesa")
        self.assertEqual(n.usuario_id, self.mesa_no_admin.pk)
        self.assertEqual(n.data, {"cotizacion_id": self.cotizacion.pk, "pedido_id": self.pedido.pk})

        pedido_detalle = self.pedido.detalles.get()
        self.assertEqual(pedido_detalle.producto_id, self.producto_a.pk)
        self.assertEqual(pedido_detalle.tallas.count(), 1)
        self.assertEqual(pedido_detalle.tallas.get().cantidad, 3)

        cot_detalle = self.cotizacion.cotizaciondetalle.get()
        self.assertEqual(cot_detalle.producto_id, self.producto_a.pk)
        self.assertEqual(cot_detalle.tallas.count(), 1)
        self.assertEqual(cot_detalle.tallas.get().cantidad, 3)
        self.assertTrue(
            cot_detalle.tallas.filter(
                talla=self.talla_m, lleva_bordado=True
            ).exists()
        )

        pedido_servicio = self.pedido.servicios_extras.get()
        self.assertEqual(pedido_servicio.nombre, "Urgencia")
        self.assertEqual(pedido_servicio.cantidad, 2)
        self.assertFalse(pedido_servicio.visible_en_factura)

        cot_servicio = self.cotizacion.servicios_extras.get()
        self.assertEqual(cot_servicio.nombre, "Urgencia")
        self.assertEqual(cot_servicio.cantidad, 2)
        self.assertFalse(cot_servicio.visible_en_factura)

        snapshot = self.cotizacion.aprobado_snapshot or {}
        self.assertEqual(snapshot.get("cotizacion", {}).get("oc"), "OC-MESA-01")
        self.assertEqual(len(snapshot.get("detalles") or []), 1)
        self.assertEqual(len(snapshot.get("servicios_extras") or []), 1)

        self.assertEqual(MovimientoInventario.objects.count(), 0)
        self.assertEqual(
            AuditoriaEvento.objects.filter(modulo="inventarios").count(), 0
        )

    def test_edicion_mesa_control_muestra_activa_requiere_produccion(self):
        payload = self._payload()
        payload["detalle"][0].pop("producto", None)
        payload["detalle"][0]["producto_nombre_externo"] = "Muestra especial cliente"
        response = self._client(self.admin_mesa).post(
            pedido_editar_mesa_control_url(self.pedido.pk),
            payload,
            format="json",
        )
        self.assertEqual(response.status_code, 200)

        pedido_talla = self.pedido.detalles.get().tallas.get()
        self.assertTrue(pedido_talla.requiere_produccion)

        cot_talla = self.cotizacion.cotizaciondetalle.get().tallas.get()
        self.assertTrue(cot_talla.requiere_produccion)

    def test_edicion_mesa_control_responde_sku_produccion_por_talla(self):
        """``sku_produccion`` viaja también en el ``pedido`` de esta respuesta,
        no sólo en el ``GET`` del detalle."""
        detalle = self.pedido.detalles.get()
        PedidoDetalle.objects.filter(pk=detalle.pk).update(
            producto=None, producto_nombre_externo="Muestra especial cliente"
        )
        VarianteProductoProduccion.objects.create(
            empresa=self.empresa, pedido_detalle=detalle, talla=self.talla_m,
            nombre="Muestra especial cliente", sku=f"MP{detalle.pk}-NEG-M",
        )
        payload = self._payload()
        payload["detalle"][0].pop("producto", None)
        payload["detalle"][0]["producto_nombre_externo"] = "Muestra especial cliente"
        response = self._client(self.admin_mesa).post(
            pedido_editar_mesa_control_url(self.pedido.pk),
            payload,
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.json())
        talla = response.json()["pedido"]["detalles"][0]["tallas"][0]
        self.assertEqual(talla["sku_produccion"], f"MP{detalle.pk}-NEG-M")

    def test_bloquea_edicion_si_hay_factura_emitida_ligada(self):
        factura = Factura.objects.create(
            empresa=self.empresa,
            sucursal=self.sucursal,
            cliente=self.cliente,
            pedido=self.pedido,
            moneda=self.moneda,
            folio="FAC-0001",
            subtotal="100.00",
            descuento="0.00",
            impuestos="16.00",
            total="116.00",
            estatus=Factura.FacturaStatus.EMITIDA,
        )
        FacturaDetalle.objects.create(
            factura=factura,
            pedido_detalle=self.pedido.detalles.get(),
            producto=self.producto_a,
            cantidad="2.00",
            precio_unitario="95.00",
            descuento="0.00",
            impuesto="0.00",
            subtotal="190.00",
            total="190.00",
        )
        response = self._client(self.admin_mesa).post(
            pedido_editar_mesa_control_url(self.pedido.pk),
            self._payload(),
            format="json",
        )
        self.assertEqual(response.status_code, 409)
        self.assertFalse(response.json()["editable"])
        self.assertEqual(response.json()["codigo"], "pedido_con_bloqueos")
        self.assertIn("bloqueos", response.json())
        self.assertEqual(response.json()["bloqueos"][0]["tipo"], "factura_emitida")

    def test_bloquea_edicion_si_hay_picking_activo(self):
        picking = Picking.objects.create(
            folio="PK-001",
            empresa=self.empresa,
            sucursal=self.sucursal,
            pedido=self.pedido,
            operador=self.admin_mesa,
            almacen=self.almacen,
            prioridad=Picking.Prioridad.MEDIA,
            tipo=Picking.TipoPicking.ORDER_PICKING,
            estado=Picking.Estado.EN_PROCESO,
            usuario=self.admin_mesa,
        )
        detalle = self.pedido.detalles.get()
        PickingDetalle.objects.create(
            picking=picking,
            pedido_detalle=detalle,
            pedido_detalle_talla=detalle.tallas.get(),
            producto=self.producto_a,
            cantidad_solicitada="2.0000",
            cantidad_asignada="1.0000",
            cantidad_surtida="0.0000",
            estado=PickingDetalle.EstadoLinea.PENDIENTE,
        )
        response = self._client(self.admin_mesa).post(
            pedido_editar_mesa_control_url(self.pedido.pk),
            self._payload(),
            format="json",
        )
        self.assertEqual(response.status_code, 409)
        self.assertFalse(response.json()["editable"])
        self.assertIn("bloqueos", response.json())
        tipos = {item["tipo"] for item in response.json()["bloqueos"]}
        self.assertIn("picking_activo", tipos)

    def test_picking_cancelado_no_bloquea_edicion(self):
        """Cancelar el picking (#1348) es la acción que pide el bloqueo: sus líneas ya
        no bloquean, y un renglón que se conserva conserva también sus líneas."""
        picking = Picking.objects.create(
            folio="PK-CAN",
            empresa=self.empresa,
            sucursal=self.sucursal,
            pedido=self.pedido,
            operador=self.admin_mesa,
            almacen=self.almacen,
            prioridad=Picking.Prioridad.MEDIA,
            tipo=Picking.TipoPicking.ORDER_PICKING,
            estado=Picking.Estado.CANCELADO,
            usuario=self.admin_mesa,
        )
        detalle = self.pedido.detalles.get()
        linea = PickingDetalle.objects.create(
            picking=picking,
            pedido_detalle=detalle,
            pedido_detalle_talla=detalle.tallas.get(),
            producto=self.producto_a,
            cantidad_solicitada="2.0000",
            cantidad_asignada="1.0000",
            cantidad_surtida="0.0000",
            estado=PickingDetalle.EstadoLinea.CANCELADA,
        )
        client = self._client(self.admin_mesa)
        contexto = client.get(pedido_editar_mesa_control_contexto_url(self.pedido.pk)).json()
        self.assertTrue(contexto["editable"])
        self.assertEqual(contexto["bloqueos"], [])
        response = client.post(
            pedido_editar_mesa_control_url(self.pedido.pk), self._payload(), format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(PickingDetalle.objects.filter(pk=linea.pk).exists())

    # --- EC-776: bloqueos en una consulta y acotados a la empresa del pedido ---

    def _factura_emitida_ligada(self, empresa, sucursal, folio):
        factura = Factura.objects.create(
            empresa=empresa,
            sucursal=sucursal,
            cliente=self.cliente,
            pedido=self.pedido,
            moneda=self.moneda,
            folio=folio,
            subtotal="100.00",
            descuento="0.00",
            impuestos="16.00",
            total="116.00",
            estatus=Factura.FacturaStatus.EMITIDA,
        )
        FacturaDetalle.objects.create(
            factura=factura,
            pedido_detalle=self.pedido.detalles.get(),
            producto=self.producto_a,
            cantidad="2.00",
            precio_unitario="95.00",
            descuento="0.00",
            impuesto="0.00",
            subtotal="190.00",
            total="190.00",
        )
        return factura

    def _picking_activo(self, folio, empresa=None, sucursal=None):
        return Picking.objects.create(
            folio=folio,
            empresa=empresa or self.empresa,
            sucursal=sucursal or self.sucursal,
            pedido=self.pedido,
            operador=self.admin_mesa,
            almacen=self.almacen,
            prioridad=Picking.Prioridad.MEDIA,
            tipo=Picking.TipoPicking.ORDER_PICKING,
            estado=Picking.Estado.EN_PROCESO,
            usuario=self.admin_mesa,
        )

    def test_contexto_conserva_las_dos_formas_de_bloqueo_y_su_orden(self):
        factura = self._factura_emitida_ligada(self.empresa, self.sucursal, "FAC-0001")
        orden = OrdenesBordado.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pedido=self.pedido, folio_bordado="OB-1",
        )
        # Dos pickings: el mismo tipo se repite, por ``id``.
        picking_1 = self._picking_activo("PK-001")
        picking_2 = self._picking_activo("PK-002")

        response = self._client(self.admin_mesa).get(
            pedido_editar_mesa_control_contexto_url(self.pedido.pk)
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(
            list(body),
            [
                "pedido_id", "folio", "editable", "modo", "requiere_ids_detalle",
                "permite_eliminar_renglones", "permite_eliminar_tallas",
                "permite_eliminar_servicios_extras", "requiere_cancelacion_previa",
                "codigo", "mensaje", "bloqueos", "tipos_bloqueo",
            ],
        )
        self.assertFalse(body["editable"])
        self.assertEqual(body["codigo"], "pedido_con_bloqueos")
        self.assertEqual(
            [list(b) for b in body["bloqueos"]],
            [["tipo", "id", "folio", "estatus", "accion_requerida"]] * 4
            + [["tipo", "accion_requerida"]],
        )
        self.assertEqual(
            [{k: v for k, v in b.items() if k != "accion_requerida"} for b in body["bloqueos"]],
            [
                {"tipo": "factura_emitida", "id": factura.pk, "folio": "FAC-0001", "estatus": "Emitida"},
                {"tipo": "orden_bordado_activa", "id": orden.pk, "folio": "OB-1", "estatus": orden.estatus_bordado},
                {"tipo": "picking_activo", "id": picking_1.pk, "folio": "PK-001", "estatus": "En proceso"},
                {"tipo": "picking_activo", "id": picking_2.pk, "folio": "PK-002", "estatus": "En proceso"},
                {"tipo": "factura_detalle_ligado"},
            ],
        )
        # ``estatus`` conserva el tipo de su columna: texto en factura y picking,
        # entero en las órdenes de producción.
        self.assertIsInstance(body["bloqueos"][0]["estatus"], str)
        self.assertIsInstance(body["bloqueos"][1]["estatus"], int)
        self.assertIsInstance(body["bloqueos"][2]["estatus"], str)
        # ``tipos_bloqueo`` va en paralelo 1:1, con duplicados.
        self.assertEqual(body["tipos_bloqueo"], [b["tipo"] for b in body["bloqueos"]])
        self.assertEqual(body["tipos_bloqueo"].count("picking_activo"), 2)

    def _assert_vinculo_ajeno_oculta_documento_y_bloquea(self, tipo_documento, tipo_vinculo, filas_ajenas):
        """Documento de otra empresa ligado a un renglón del pedido (dato heredado,
        como la factura 34 -> pedido 255 de la BD): no se lista con id/folio/estatus,
        pero su vínculo de renglón sí bloquea, y el POST que quitaría el renglón
        responde 409 sin borrar nada en ninguna de las dos empresas."""
        detalle = self.pedido.detalles.get()
        antes_ajenas = filas_ajenas()

        response = self._client(self.admin_mesa).get(
            pedido_editar_mesa_control_contexto_url(self.pedido.pk)
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body["editable"])
        self.assertEqual(body["codigo"], "pedido_con_bloqueos")
        self.assertNotIn(tipo_documento, body["tipos_bloqueo"])
        self.assertFalse([b for b in body["bloqueos"] if "id" in b])
        self.assertEqual(
            body["bloqueos"],
            [{"tipo": tipo_vinculo, "accion_requerida": ACCIONES_BLOQUEO_MESA_CONTROL[tipo_vinculo]}],
        )
        self.assertEqual(body["tipos_bloqueo"], [tipo_vinculo])

        # El payload cambia el renglón por uno nuevo: sin el bloqueo, el renglón
        # ligado se borraría (PROTECT -> 500, CASCADE -> filas ajenas borradas).
        payload = self._payload()
        payload["detalle"][0].pop("id")
        payload["detalle"][0]["producto"] = self.producto_b.pk
        response = self._client(self.admin_mesa).post(
            pedido_editar_mesa_control_url(self.pedido.pk), payload, format="json"
        )
        self.assertEqual(response.status_code, 409, response.json())
        self.assertEqual(response.json()["tipos_bloqueo"], [tipo_vinculo])
        self.assertEqual(list(self.pedido.detalles.values_list("id", flat=True)), [detalle.pk])
        self.assertEqual(detalle.tallas.count(), 1)
        self.assertEqual(filas_ajenas(), antes_ajenas)

    def test_factura_de_otra_empresa_no_se_lista_pero_su_renglon_bloquea(self):
        factura = self._factura_emitida_ligada(self.empresa_b, self.sucursal_b, "FAC-AJENA")
        self._assert_vinculo_ajeno_oculta_documento_y_bloquea(
            "factura_emitida",
            "factura_detalle_ligado",
            lambda: list(FacturaDetalle.objects.filter(factura=factura).values_list("id", "pedido_detalle_id")),
        )

    def test_picking_de_otra_empresa_no_se_lista_pero_su_renglon_bloquea(self):
        picking = self._picking_activo("PK-AJENO", empresa=self.empresa_b, sucursal=self.sucursal_b)
        detalle = self.pedido.detalles.get()
        PickingDetalle.objects.create(
            picking=picking,
            pedido_detalle=detalle,
            pedido_detalle_talla=detalle.tallas.get(),
            producto=self.producto_a,
            cantidad_solicitada="2.0000",
            cantidad_asignada="1.0000",
            cantidad_surtida="0.0000",
            estado=PickingDetalle.EstadoLinea.PENDIENTE,
        )
        self._assert_vinculo_ajeno_oculta_documento_y_bloquea(
            "picking_activo",
            "picking_detalle_ligado",
            lambda: list(PickingDetalle.objects.filter(picking=picking).values_list("id", "pedido_detalle_id")),
        )

    def _assert_linea_de_servicio_extra_bloquea(self, empresa, sucursal, estatus):
        """Factura cuya única línea factura un servicio extra (#744, PROTECT): no se
        lista si no es emitida de la empresa del pedido, pero su línea bloquea, y el
        POST que quitaría el servicio responde 409 (antes 500) sin borrar nada."""
        servicio = self.pedido.servicios_extras.get()
        factura = Factura.objects.create(
            empresa=empresa, sucursal=sucursal, cliente=self.cliente, pedido=self.pedido,
            moneda=self.moneda, folio="FAC-SRV", subtotal="20.00", descuento="0.00",
            impuestos="0.00", total="20.00", estatus=estatus,
        )
        linea = FacturaDetalle.objects.create(
            factura=factura, pedido_servicio_extra=servicio, cantidad="1.00",
            precio_unitario="20.00", descuento="0.00", impuesto="0.00", subtotal="20.00", total="20.00",
        )

        response = self._client(self.admin_mesa).get(
            pedido_editar_mesa_control_contexto_url(self.pedido.pk)
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body["editable"])
        self.assertFalse([b for b in body["bloqueos"] if "id" in b])
        self.assertEqual(
            body["bloqueos"],
            [{"tipo": "factura_detalle_ligado", "accion_requerida": ACCIONES_BLOQUEO_MESA_CONTROL["factura_detalle_ligado"]}],
        )
        self.assertEqual(body["tipos_bloqueo"], ["factura_detalle_ligado"])

        # Sin servicios extras en el payload: sin el bloqueo se borraría el servicio.
        payload = self._payload()
        payload["servicios_extras"] = []
        response = self._client(self.admin_mesa).post(
            pedido_editar_mesa_control_url(self.pedido.pk), payload, format="json"
        )
        self.assertEqual(response.status_code, 409, response.json())
        self.assertEqual(response.json()["tipos_bloqueo"], ["factura_detalle_ligado"])
        self.assertEqual(list(self.pedido.servicios_extras.values_list("id", flat=True)), [servicio.pk])
        self.assertTrue(FacturaDetalle.objects.filter(pk=linea.pk, pedido_servicio_extra=servicio).exists())
        self.pedido.refresh_from_db()
        self.assertNotEqual(self.pedido.persona_pagos, "Pagos Mesa")

    def test_factura_de_otra_empresa_sobre_servicio_extra_bloquea(self):
        self._assert_linea_de_servicio_extra_bloquea(
            self.empresa_b, self.sucursal_b, Factura.FacturaStatus.EMITIDA
        )

    def test_factura_borrador_sobre_servicio_extra_bloquea(self):
        self._assert_linea_de_servicio_extra_bloquea(
            self.empresa, self.sucursal, Factura.FacturaStatus.BORRADOR
        )

    def test_nota_de_credito_sobre_servicio_extra_se_reporta(self):
        """La nota sobre una línea de servicio extra también es ``nota_credito_ligada``
        (antes solo se veía la línea como ``factura_detalle_ligado``)."""
        from finanzas.models import NotaCredito, NotaCreditoDetalle

        servicio = self.pedido.servicios_extras.get()
        factura = Factura.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente, pedido=self.pedido,
            moneda=self.moneda, folio="FAC-SRV", subtotal="20.00", descuento="0.00",
            impuestos="0.00", total="20.00", estatus=Factura.FacturaStatus.BORRADOR,
        )
        linea = FacturaDetalle.objects.create(
            factura=factura, pedido_servicio_extra=servicio, cantidad="1.00",
            precio_unitario="20.00", descuento="0.00", impuesto="0.00", subtotal="20.00", total="20.00",
        )
        nota = NotaCredito.objects.create(factura=factura, cliente=self.cliente, folio="NC-SRV")
        NotaCreditoDetalle.objects.create(nota_credito=nota, factura_detalle=linea, cantidad="1.00", total="20.00")

        response = self._client(self.admin_mesa).get(
            pedido_editar_mesa_control_contexto_url(self.pedido.pk)
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body["editable"])
        self.assertEqual(
            body["bloqueos"],
            [
                {"tipo": "factura_detalle_ligado", "accion_requerida": ACCIONES_BLOQUEO_MESA_CONTROL["factura_detalle_ligado"]},
                {"tipo": "nota_credito_ligada", "accion_requerida": ACCIONES_BLOQUEO_MESA_CONTROL["nota_credito_ligada"]},
            ],
        )

        payload = self._payload()
        payload["servicios_extras"] = []
        response = self._client(self.admin_mesa).post(
            pedido_editar_mesa_control_url(self.pedido.pk), payload, format="json"
        )
        self.assertEqual(response.status_code, 409, response.json())
        self.assertEqual(response.json()["tipos_bloqueo"], ["factura_detalle_ligado", "nota_credito_ligada"])
        self.assertEqual(list(self.pedido.servicios_extras.values_list("id", flat=True)), [servicio.pk])
        self.assertTrue(NotaCreditoDetalle.objects.filter(nota_credito=nota, factura_detalle=linea).exists())

    def test_linea_de_factura_solo_con_talla_bloquea(self):
        """Línea de factura con ``pedido_detalle_talla`` y sin ``pedido_detalle``: el
        POST que cambia esa talla por otra la borraría (PROTECT -> 500)."""
        detalle = self.pedido.detalles.get()
        talla = detalle.tallas.get()
        factura = Factura.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente, pedido=self.pedido,
            moneda=self.moneda, folio="FAC-TALLA", subtotal="95.00", descuento="0.00",
            impuestos="0.00", total="95.00", estatus=Factura.FacturaStatus.BORRADOR,
        )
        linea = FacturaDetalle.objects.create(
            factura=factura, pedido_detalle_talla=talla, cantidad="1.00",
            precio_unitario="95.00", descuento="0.00", impuesto="0.00", subtotal="95.00", total="95.00",
        )

        response = self._client(self.admin_mesa).get(
            pedido_editar_mesa_control_contexto_url(self.pedido.pk)
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body["editable"])
        self.assertEqual(
            body["bloqueos"],
            [{"tipo": "factura_detalle_ligado", "accion_requerida": ACCIONES_BLOQUEO_MESA_CONTROL["factura_detalle_ligado"]}],
        )

        payload = self._payload()
        payload["detalle"][0]["tallas"][0]["talla"] = self.talla_l.pk
        response = self._client(self.admin_mesa).post(
            pedido_editar_mesa_control_url(self.pedido.pk), payload, format="json"
        )
        self.assertEqual(response.status_code, 409, response.json())
        self.assertEqual(response.json()["tipos_bloqueo"], ["factura_detalle_ligado"])
        self.assertEqual(list(detalle.tallas.values_list("id", flat=True)), [talla.pk])
        self.assertTrue(FacturaDetalle.objects.filter(pk=linea.pk, pedido_detalle_talla=talla).exists())

    def test_contexto_consultas_constantes(self):
        url = pedido_editar_mesa_control_contexto_url(self.pedido.pk)

        def medir(user):
            with CaptureQueriesContext(connection) as ctx:
                response = self._client(user).get(url)
            self.assertEqual(response.status_code, 200)
            return len(ctx), response.json()

        self._factura_emitida_ligada(self.empresa, self.sucursal, "FAC-0001")
        self._picking_activo("PK-001")
        self._picking_activo("PK-002")
        # Pedido + bloqueos (una consulta). Sin prefetch de renglones; quien no es
        # admin suma la consulta de roles de ``_require_mesa_control``.
        pocos_admin, body = medir(self.admin_mesa)
        pocos_mesa, _ = medir(self.mesa_no_admin)
        self.assertEqual((pocos_admin, pocos_mesa), (2, 3))
        self.assertEqual(len(body["bloqueos"]), 4)

        # Más documentos de cada tipo y más renglones ligados: mismas consultas.
        detalle = self.pedido.detalles.get()
        for i in range(3, 7):
            picking = self._picking_activo(f"PK-00{i}")
            PickingDetalle.objects.create(
                picking=picking,
                pedido_detalle=detalle,
                pedido_detalle_talla=detalle.tallas.get(),
                producto=self.producto_a,
                cantidad_solicitada="1.0000",
                cantidad_asignada="0.0000",
                cantidad_surtida="0.0000",
                estado=PickingDetalle.EstadoLinea.PENDIENTE,
            )
        for i in range(3):
            OrdenesBordado.objects.create(
                empresa=self.empresa, sucursal=self.sucursal, pedido=self.pedido, folio_bordado=f"OB-{i}",
            )
        muchos_admin, body = medir(self.admin_mesa)
        muchos_mesa, _ = medir(self.mesa_no_admin)
        self.assertEqual(len(body["bloqueos"]), 1 + 6 + 3 + 2)
        self.assertEqual((muchos_admin, muchos_mesa), (pocos_admin, pocos_mesa))

    def test_edicion_exitosa_guarda_y_responde_el_pedido_completo(self):
        """EC-776: el 200 de ``editar-mesa-control`` sin el prefetch del pedido base.
        Guarda los cambios y responde el pedido con sus renglones, tallas y servicios
        (el prefetch de la respuesta se conserva). No depende de filas previas de la BD."""
        detalle = self.pedido.detalles.get()
        talla = detalle.tallas.get()
        payload = self._payload()

        with CaptureQueriesContext(connection) as ctx:
            response = self._client(self.admin_mesa).post(
                pedido_editar_mesa_control_url(self.pedido.pk), payload, format="json"
            )
        self.assertEqual(response.status_code, 200, response.json())

        # Lo que EC-776 cambió en el POST, sin fijar el resto del flujo: lo previo a
        # la primera escritura (pedido base, bloqueos de fila y bloqueos de edición).
        sqls = [q["sql"] for q in ctx.captured_queries]
        primera_escritura = next(
            i for i, sql in enumerate(sqls) if sql.lstrip().upper().startswith(("UPDATE", "INSERT", "DELETE"))
        )
        lectura = sqls[:primera_escritura]
        candado = next(
            i for i, sql in enumerate(lectura) if sql.startswith('SELECT "pedidos".') and "FOR UPDATE" in sql
        )
        # El pedido base de ``get_object()`` no carga renglones, tallas, variantes
        # de producción ni servicios extras antes del ``select_for_update``.
        for tabla in ("pedido_detalle", "pedido_detalle_talla", "variantes_producto_produccion", "pedido_servicios_extras"):
            self.assertFalse([sql for sql in lectura[:candado] if f'FROM "{tabla}"' in sql], tabla)
        # Los bloqueos salen en UNA consulta: ninguna otra lectura va a las tablas
        # de documentos ni de renglones ligados.
        bloqueos = [sql for sql in lectura if 'AS "reserva_talla_activa"' in sql]
        self.assertEqual(len(bloqueos), 1)
        for tabla in ("facturas", "orden_bordado", "orden_reflejante", "orden_corte_manga",
                      "ordenes_produccion", "picking", "factura_detalle", "picking_detalle"):
            self.assertEqual(
                [sql for sql in lectura if f'"{tabla}"' in sql and sql not in bloqueos], [], tabla
            )
        body = response.json()
        self.assertEqual(list(body), ["pedido", "cotizacion", "sincronizado", "modo"])
        self.assertTrue(body["sincronizado"])
        self.assertEqual(body["modo"], "estricto_contable_operativo")

        pedido = body["pedido"]
        for campo in ("id", "folio", "detalles", "servicios_extras", "documentos", "programacion_conf"):
            self.assertIn(campo, pedido)
        self.assertEqual(
            (pedido["id"], pedido["folio"], pedido["persona_pagos"], pedido["oc"], pedido["subtotal"]),
            (self.pedido.pk, "P-000001", "Pagos Mesa", "OC-MESA-01", "375.00"),  # 3 × 125 (#1832)
        )
        self.assertEqual(len(pedido["detalles"]), 1)
        renglon = pedido["detalles"][0]
        # El renglón se edita en su lugar (``requiere_ids_detalle``), no se recrea.
        self.assertEqual((renglon["id"], renglon["producto"]), (detalle.pk, self.producto_a.pk))
        self.assertEqual(len(renglon["tallas"]), 1)
        self.assertEqual(
            {k: renglon["tallas"][0][k] for k in ("id", "talla", "cantidad")},
            {"id": talla.pk, "talla": self.talla_m.pk, "cantidad": 3},
        )
        self.assertIn("sku_produccion", renglon["tallas"][0])
        self.assertEqual(
            [(s["nombre"], s["cantidad"], s["visible_en_factura"]) for s in pedido["servicios_extras"]],
            [("Urgencia", 2, False)],
        )
        self.assertEqual(body["cotizacion"]["id"], self.cotizacion.pk)
        self.assertEqual(body["cotizacion"]["oc"], "OC-MESA-01")

        self.pedido.refresh_from_db()
        self.assertEqual((self.pedido.persona_pagos, self.pedido.oc), ("Pagos Mesa", "OC-MESA-01"))
        self.assertEqual(
            list(PedidoDetalleTalla.objects.filter(pedido_detalle__pedido=self.pedido).values_list("id", "cantidad")),
            [(talla.pk, 3)],
        )
        self.assertEqual(
            list(self.pedido.servicios_extras.values_list("nombre", "cantidad")), [("Urgencia", 2)]
        )
        self.cotizacion.refresh_from_db()
        self.assertEqual(self.cotizacion.oc, "OC-MESA-01")

    PROGRAMACION_VIGENTE = {
        "programaciones": [
            {
                "destino": "BORDADO",
                "cantidad": 2,
                "fecha": "2026-09-15T10:00:00+00:00",
                "usuario_id": 1,
                "usuario_nombre": "Mesa Original",
            }
        ]
    }
    PROGRAMACION_AJENA = {
        "programaciones": [
            {
                "destino": "SERIGRAFIA",
                "cantidad": 999,
                "fecha": "2000-01-01T00:00:00Z",
                "usuario_id": 424242,
                "usuario_nombre": "Suplantado",
            }
        ]
    }

    def test_editar_mesa_control_no_escribe_programacion_conf(self):
        """Un formulario abierto antes de programar no revierte la programación."""
        Pedido.objects.filter(pk=self.pedido.pk).update(
            programacion_conf=self.PROGRAMACION_VIGENTE
        )
        payload = self._payload()
        payload["pedido"]["programacion_conf"] = self.PROGRAMACION_AJENA

        response = self._client(self.admin_mesa).post(
            pedido_editar_mesa_control_url(self.pedido.pk), payload, format="json"
        )
        self.assertEqual(response.status_code, 200, response.json())
        self.assertEqual(
            response.json()["pedido"]["programacion_conf"], self.PROGRAMACION_VIGENTE
        )

        self.pedido.refresh_from_db()
        self.assertEqual(self.pedido.programacion_conf, self.PROGRAMACION_VIGENTE)
        # Los campos legítimos del flujo sí se escriben.
        self.assertEqual(self.pedido.persona_pagos, "Pagos Mesa")

    def test_editar_mesa_control_no_deja_menos_piezas_que_lo_programado(self):
        """#918: el payload deja 3 piezas; con 4 programadas es 400 y no guarda nada."""
        def programar(cantidad):
            conf = {"programaciones": [{**self.PROGRAMACION_VIGENTE["programaciones"][0], "cantidad": cantidad}]}
            Pedido.objects.filter(pk=self.pedido.pk).update(programacion_conf=conf)

        programar(4)
        response = self._client(self.admin_mesa).post(
            pedido_editar_mesa_control_url(self.pedido.pk), self._payload(), format="json"
        )
        self.assertEqual(response.status_code, 400, response.json())
        self.assertIn("detalle", response.json())
        self.pedido.refresh_from_db()
        self.assertNotEqual(self.pedido.persona_pagos, "Pagos Mesa")
        self.assertEqual(self.pedido.detalles.first().tallas.first().cantidad, 2)

        programar(3)
        response = self._client(self.admin_mesa).post(
            pedido_editar_mesa_control_url(self.pedido.pk), self._payload(), format="json"
        )
        self.assertEqual(response.status_code, 200, response.json())

    def test_patch_generico_no_escribe_programacion_conf(self):
        Pedido.objects.filter(pk=self.pedido.pk).update(
            programacion_conf=self.PROGRAMACION_VIGENTE
        )
        response = self._client(self.admin_mesa).patch(
            f"/api/v1/ventas/pedidos/{self.pedido.pk}/",
            {"programacion_conf": self.PROGRAMACION_AJENA, "oc": "OC-PATCH-01"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.json())
        self.assertEqual(response.json()["programacion_conf"], self.PROGRAMACION_VIGENTE)

        self.pedido.refresh_from_db()
        self.assertEqual(self.pedido.programacion_conf, self.PROGRAMACION_VIGENTE)
        self.assertEqual(self.pedido.oc, "OC-PATCH-01")

    def test_edicion_rechaza_talla_incompatible_con_la_matriz(self):
        """EC-575: el payload pone bordado en una categoría configurada solo para
        reflejante; 400 y el pedido queda como estaba."""
        from catalogo.models import CategoriaProductoProceso

        categoria = CategoriaProducto.objects.create(empresa=self.empresa, nombre="Playera", codigo="PLA", descripcion="x")
        Producto.objects.filter(pk=self.producto_a.pk).update(categoria_producto=categoria)
        CategoriaProductoProceso.objects.create(
            empresa=self.empresa, categoria_producto=categoria, proceso="reflejante"
        )
        response = self._client(self.admin_mesa).post(
            pedido_editar_mesa_control_url(self.pedido.pk), self._payload(), format="json"
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json(), {"compatibilidad_proceso": ["La categoría «Playera» no admite Bordado."]})
        talla = PedidoDetalleTalla.objects.get(pedido_detalle__pedido=self.pedido)
        self.assertEqual((talla.cantidad, talla.lleva_bordado), (2, False))
        self.pedido.refresh_from_db()
        self.assertNotEqual(self.pedido.oc, "OC-MESA-01")


class MesaControlListScopeTests(TestCase):
    """``MesaControlViewSet.get_queryset()``: quién ve el listado en revisión.

    El branch de interés: el guard sólo admitía ``is_superuser`` /
    ``is_admin_empresa``, así que un usuario operativo de mesa de control podía
    ejecutar las acciones POST (``_require_mesa_control``) pero recibía una tabla
    vacía. Al abrirlo hay que evitar además el sub-scope por ``vendedor`` de
    ``ventas.scope``, que dejaría fuera justo lo que debe revisar.
    """

    @classmethod
    def _cotizacion(cls, empresa, sucursal, cliente, estatus, vendedor=None):
        return Cotizacion.objects.create(
            empresa=empresa,
            sucursal=sucursal,
            cliente=cliente,
            moneda=cls.moneda,
            vendedor=vendedor,
            tipo_pedido=1,
            estatus=estatus,
            persona_pagos="Pagos",
            correo_facturas="facturas@acme.test",
            telefono_pagos="8100000000",
            forma_pago="03",
            metodo_pago="PUE",
            uso_cfdi="G03",
            subtotal="100.00",
            gran_total="116.00",
        )

    @classmethod
    def setUpTestData(cls):
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.empresa = Empresa.objects.create(codigo="acme-mc", razon_social="ACME SA")
        cls.empresa_b = Empresa.objects.create(
            codigo="globex-mc", razon_social="Globex SA"
        )
        cls.sucursal = Sucursal.objects.create(
            empresa=cls.empresa, codigo="MTY", nombre="Matriz"
        )
        cls.sucursal_b = Sucursal.objects.create(
            empresa=cls.empresa_b, codigo="GDL", nombre="GDL"
        )
        cls.cliente = Cliente.objects.create(
            empresa=cls.empresa, nombre="Cliente ACME", razon_social="Cliente ACME SA"
        )
        cls.cliente_b = Cliente.objects.create(
            empresa=cls.empresa_b, nombre="Cliente Globex", razon_social="Globex SA"
        )

        cls.vendedor = Usuario.objects.create(
            username="vendedor_mc",
            email="vendedor_mc@acme.test",
            empresa=cls.empresa,
        )
        cls.mesa_no_admin = Usuario.objects.create(
            username="mesa_mc",
            email="mesa_mc@acme.test",
            empresa=cls.empresa,
        )
        cls.admin_empresa = Usuario.objects.create(
            username="admin_mc",
            email="admin_mc@acme.test",
            empresa=cls.empresa,
            is_admin_empresa=True,
        )
        cls.mesa_sin_empresa = Usuario.objects.create(
            username="mesa_sin_empresa",
            email="mesa_sin_empresa@acme.test",
            empresa=None,
        )
        cls.mesa_otra_empresa = Usuario.objects.create(
            username="mesa_globex",
            email="mesa_globex@globex.test",
            empresa=cls.empresa_b,
        )

        cls.rol_mesa = Rol.objects.create(
            empresa=cls.empresa,
            codigo="MESACONTROL-0002",
            nombre="Mesa-de-control",
            estatus=Rol.Estatus.ACTIVO,
            clave_departamento=None,
        )
        cls.rol_mesa_b = Rol.objects.create(
            empresa=cls.empresa_b,
            codigo="MESACONTROL-0002",
            nombre="Mesa-de-control",
            estatus=Rol.Estatus.ACTIVO,
            clave_departamento=None,
        )
        _con_claves(cls.rol_mesa, CLAVES_LECTURA_MESA)
        _con_claves(cls.rol_mesa_b, CLAVES_LECTURA_MESA)
        # El vendedor lee cotizaciones (rol Ventas) pero no es de mesa de control.
        rol_ventas = _con_claves(
            Rol.objects.create(empresa=cls.empresa, codigo="ventas-mc", nombre="Ventas", estatus=Rol.Estatus.ACTIVO),
            CLAVES_LECTURA_VENTAS,
        )
        UsuarioRol.objects.create(usuario=cls.vendedor, rol=rol_ventas, empresa=cls.empresa)
        UsuarioRol.objects.create(
            usuario=cls.mesa_no_admin, rol=cls.rol_mesa, empresa=cls.empresa
        )
        UsuarioRol.objects.create(
            usuario=cls.mesa_sin_empresa, rol=cls.rol_mesa, empresa=cls.empresa
        )
        UsuarioRol.objects.create(
            usuario=cls.mesa_otra_empresa, rol=cls.rol_mesa_b, empresa=cls.empresa_b
        )

        # Las dos que mesa de control debe ver: de otro vendedor, no suyas.
        cls.cot_en_revision = cls._cotizacion(
            cls.empresa, cls.sucursal, cls.cliente, 2, vendedor=cls.vendedor
        )
        cls.cot_cambios = cls._cotizacion(
            cls.empresa, cls.sucursal, cls.cliente, 5, vendedor=cls.vendedor
        )
        # Fuera del listado por estatus.
        cls.cot_autorizada = cls._cotizacion(
            cls.empresa, cls.sucursal, cls.cliente, 3, vendedor=cls.vendedor
        )
        # Fuera del listado por empresa.
        cls.cot_otra_empresa = cls._cotizacion(
            cls.empresa_b, cls.sucursal_b, cls.cliente_b, 2
        )

    def _ids(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        resp = client.get(MESA_CONTROL_URL)
        self.assertEqual(resp.status_code, 200)
        return {row["id"] for row in resp.json()}

    # --- el branch roto -------------------------------------------------------

    def test_mesa_control_no_admin_ve_las_cotizaciones_de_su_empresa(self):
        """Antes el guard lo dejaba fuera y recibía ``200 []``."""
        self.assertEqual(
            self._ids(self.mesa_no_admin),
            {self.cot_en_revision.pk, self.cot_cambios.pk},
        )

    def test_mesa_control_no_admin_no_queda_acotado_a_sus_propias_cotizaciones(self):
        """El sub-scope por ``vendedor`` de ``ventas.scope`` no debe aplicar."""
        self.assertNotIn(self.mesa_no_admin.pk, {self.vendedor.pk})
        self.assertIn(self.cot_en_revision.pk, self._ids(self.mesa_no_admin))

    # --- aislamiento multi-tenant y estatus -----------------------------------

    def test_mesa_control_no_admin_no_ve_otras_empresas(self):
        self.assertNotIn(self.cot_otra_empresa.pk, self._ids(self.mesa_no_admin))
        self.assertNotIn(self.cot_en_revision.pk, self._ids(self.mesa_otra_empresa))
        self.assertEqual(self._ids(self.mesa_otra_empresa), {self.cot_otra_empresa.pk})

    def test_mesa_control_no_admin_no_ve_otros_estatus(self):
        self.assertNotIn(self.cot_autorizada.pk, self._ids(self.mesa_no_admin))

    def test_mesa_control_sin_empresa_no_ve_nada(self):
        """Se falla cerrado aunque tenga el rol asignado: sin empresa activa el
        rol no le da permisos (#1038) y es 403; con un GRANT sin empresa pasa el
        permiso, pero el alcance sigue sin devolverle filas."""
        client = APIClient()
        client.force_authenticate(user=self.mesa_sin_empresa)
        self.assertEqual(client.get(MESA_CONTROL_URL).status_code, 403)
        _grant_sin_empresa(self.mesa_sin_empresa, CLAVES_LECTURA_MESA)
        self.assertEqual(self._ids(self.mesa_sin_empresa), set())

    # --- no regresión en las ramas que ya eran correctas ----------------------

    def test_admin_empresa_sigue_viendo_las_de_su_empresa(self):
        self.assertEqual(
            self._ids(self.admin_empresa),
            {self.cot_en_revision.pk, self.cot_cambios.pk},
        )

    def test_usuario_sin_rol_mesa_control_sigue_sin_ver_nada(self):
        self.assertEqual(self._ids(self.vendedor), set())

    # --- acciones de detalle por /mesa-control/ (#1730) -----------------------

    ACCIONES_MESA = ("autorizar", "rechazar", "aceptar-cambios", "rechazar-cambios")

    def _accion(self, user, cotizacion, accion=None, data=None):
        """Detalle (``accion=None``) o acción de detalle por ``/mesa-control/{pk}/``:
        ``get_object()`` va por ``_alcance_mesa``, no por ``CotizacionViewSet``."""
        client = APIClient()
        client.force_authenticate(user=user)
        url = f"{MESA_CONTROL_URL}{cotizacion.pk}/" + (f"{accion}/" if accion else "")
        if accion in (None, "comentarios"):
            return client.get(url)
        return client.post(url, data or {}, format="json")

    def test_operador_no_admin_usa_las_acciones_de_detalle_en_toda_su_empresa(self):
        """Las dos cotizaciones son de otro vendedor: el operador de Mesa no admin las
        alcanza por ``/mesa-control/`` (toda su empresa) y cada acción aplica su regla."""
        detalle = self._accion(self.mesa_no_admin, self.cot_en_revision)
        self.assertEqual(detalle.status_code, 200, detalle.content)
        self.assertEqual(detalle.json()["id"], self.cot_en_revision.pk)
        comentarios = self._accion(self.mesa_no_admin, self.cot_cambios, "comentarios")
        self.assertEqual((comentarios.status_code, comentarios.json()), (200, []))
        # Pasan el rol y el alcance y llegan a la regla de estatus de la acción.
        for accion, cotizacion, mensaje in (
            ("autorizar", self.cot_cambios, "La cotización debe estar EN REVISION para ser autorizada."),
            ("aceptar-cambios", self.cot_en_revision, "La cotización no tiene cambios pendientes."),
            ("rechazar-cambios", self.cot_en_revision, "La cotización no tiene cambios pendientes."),
        ):
            with self.subTest(accion=accion):
                resp = self._accion(self.mesa_no_admin, cotizacion, accion)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(resp.json(), {"cotizacion": mensaje})
        # ``enviar-revision`` es del vendedor o un admin: alcanza la cotización, pero no es suya.
        resp = self._accion(self.mesa_no_admin, self.cot_en_revision, "enviar-revision")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(set(resp.json()), {"permiso"})
        rechazo = self._accion(self.mesa_no_admin, self.cot_en_revision, "rechazar", {"comentario": "Falta el logo"})
        self.assertEqual(rechazo.status_code, 200, rechazo.content)
        self.cot_en_revision.refresh_from_db()
        self.assertEqual((self.cot_en_revision.estatus, self.cot_en_revision.motivo_rechazo), (4, "Falta el logo"))

    def test_sin_rol_de_mesa_se_niegan_las_acciones_de_detalle(self):
        """Un vendedor sin el rol de Mesa (aunque sea el de la cotización) y un operador
        de Mesa sin empresa activa: las acciones de Mesa son 400 ``permiso`` y lo demás
        no encuentra la cotización. Nada cambia."""
        for user in (self.vendedor, self.mesa_sin_empresa):
            for accion in self.ACCIONES_MESA:
                with self.subTest(user=user.username, accion=accion):
                    resp = self._accion(user, self.cot_en_revision, accion, {"comentario": "x"})
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertEqual(set(resp.json()), {"permiso"})
            for accion in ("comentarios", "enviar-revision"):
                with self.subTest(user=user.username, accion=accion):
                    self.assertEqual(self._accion(user, self.cot_en_revision, accion).status_code, 404)
        self.assertEqual(self._accion(self.vendedor, self.cot_en_revision).status_code, 404)
        # Sin empresa activa sus roles no le dan permisos de lectura (#1038).
        self.assertEqual(self._accion(self.mesa_sin_empresa, self.cot_en_revision).status_code, 403)
        self.cot_en_revision.refresh_from_db()
        self.assertEqual(self.cot_en_revision.estatus, 2)

    def test_cotizacion_de_otra_empresa_es_404_en_cada_accion(self):
        for accion in (None, "comentarios", "enviar-revision", *self.ACCIONES_MESA):
            with self.subTest(accion=accion):
                resp = self._accion(self.mesa_no_admin, self.cot_otra_empresa, accion, {"comentario": "x"})
                self.assertEqual(resp.status_code, 404, resp.content)
        self.cot_otra_empresa.refresh_from_db()
        self.assertEqual(self.cot_otra_empresa.estatus, 2)


class CotizacionOnboardingCodProscaiTests(TestCase):
    """GET onboarding: cada producto trae su ``cod_proscai`` y ``producto_q`` también busca
    por él. Los nombres del catálogo oficial no traen el código y se repiten."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="acme SA")
        cls.admin = Usuario.objects.create(
            username="admin@acme.test", email="admin@acme.test", empresa=cls.empresa, is_admin_empresa=True,
        )
        talla = Talla.objects.create(nombre="CH")
        color = Color.objects.create(nombre="Arena", codigo="204", codigo_hex="#ccc")
        cls.oficial, cls.homonimo = (
            Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="PANTALON DAMA", cod_proscai=cod)
            for cod in ("B00066", "B00067")
        )
        for producto in (cls.oficial, cls.homonimo):
            ProductoVariante.objects.create(
                producto=producto, empresa=cls.empresa, color=color, talla=talla,
                sku=f"{producto.cod_proscai}ARECH", precio_base=1,
            )

    def _productos(self, **params):
        client = APIClient()
        client.force_authenticate(user=self.admin)
        resp = client.get(COTIZACION_ONBOARDING_URL, params)
        self.assertEqual(resp.status_code, 200)
        return resp.json()["busqueda"]["productos"]

    def test_cada_producto_trae_su_cod_proscai(self):
        self.assertEqual(
            {p["id"]: p["cod_proscai"] for p in self._productos()},
            {self.oficial.pk: "B00066", self.homonimo.pk: "B00067"},
        )

    def test_producto_q_busca_por_cod_proscai_sin_importar_mayusculas(self):
        self.assertEqual([p["id"] for p in self._productos(producto_q="b00066")], [self.oficial.pk])

    def test_producto_q_sigue_buscando_por_nombre(self):
        self.assertEqual(
            sorted(p["id"] for p in self._productos(producto_q="pantalon")), sorted([self.oficial.pk, self.homonimo.pk]),
        )


class CotizacionOnboardingTopeProductosTests(TestCase):
    """GET onboarding (EC-1044): tope OPCIONAL de productos con ``productos_truncado``,
    ``limit`` como alias que ya no topa clientes, ``producto_ids`` para resolver lo ya
    elegido, ``solo=productos`` y ``codigo``/``activo`` en cada producto. Sin
    parámetros la respuesta sigue trayendo todo, como la usa el front hoy."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="acme SA")
        cls.otra = Empresa.objects.create(codigo="otra", razon_social="otra SA")
        cls.admin = Usuario.objects.create(
            username="admin@acme.test", email="admin@acme.test", empresa=cls.empresa, is_admin_empresa=True,
        )
        cls.clientes = [Cliente.objects.create(empresa=cls.empresa, nombre=f"Cliente {i}") for i in range(3)]
        cls.talla = Talla.objects.create(nombre="CH")
        cls.color = Color.objects.create(nombre="Arena", codigo="204", codigo_hex="#ccc")
        # Sin dígitos en los textos buscables: ``producto_q`` numérico no debe
        # coincidir por casualidad con un pk o un precio.
        cls.bata = cls._producto("BATA", precio=Decimal("439"))
        cls.abrigo_b = cls._producto("ABRIGO")
        cls.abrigo_a = cls._producto("ABRIGO")  # homónimo: desempata por ``id``
        cls.camisa = cls._producto("CAMISA", codigo="CMA", cod_proscai="PRX-Q")
        cls.inactivo = cls._producto("ZAPATO", activo=False)
        cls.sin_variantes = cls._producto("GORRA", variante_activa=False)
        cls.ajeno = cls._producto("ABRIGO", empresa=cls.otra)
        cls.orden_completo = [cls.abrigo_b.pk, cls.abrigo_a.pk, cls.bata.pk, cls.camisa.pk]

    @classmethod
    def _producto(cls, nombre, *, empresa=None, precio=Decimal("100"), codigo=None, cod_proscai="",
                  activo=True, variante_activa=True):
        empresa = empresa or cls.empresa
        producto = Producto.objects.create(
            tipo=_tipo_producto(), empresa=empresa, nombre=nombre, precio_base=precio,
            codigo=codigo, cod_proscai=cod_proscai, activo=activo,
        )
        ProductoVariante.objects.create(
            producto=producto, empresa=empresa, color=cls.color, talla=cls.talla,
            sku=f"SKU-{producto.pk}", precio_base=precio, activo=variante_activa,
        )
        return producto

    def _get(self, url=COTIZACION_ONBOARDING_URL, **params):
        client = APIClient()
        client.force_authenticate(user=self.admin)
        return client.get(url, params)

    def _busqueda(self, **params):
        resp = self._get(**params)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()["busqueda"]

    def _ids(self, busqueda):
        return [p["id"] for p in busqueda["productos"]]

    def test_sin_parametros_regresa_todo_como_antes(self):
        datos = self._get().json()
        self.assertEqual(set(datos), {"vendedor", "catalogos", "busqueda"})
        busqueda = datos["busqueda"]
        self.assertEqual(
            set(busqueda), {"clientes", "productos", "productos_truncado", "direcciones_envio"},
        )
        # Sólo activos con variante activa, de la empresa, por nombre y luego id.
        self.assertEqual(self._ids(busqueda), self.orden_completo)
        self.assertIs(busqueda["productos_truncado"], False)
        self.assertEqual(sorted(c["id"] for c in busqueda["clientes"]), sorted(c.pk for c in self.clientes))

    def test_cada_producto_trae_codigo_y_activo(self):
        producto = next(p for p in self._busqueda()["productos"] if p["id"] == self.camisa.pk)
        self.assertEqual(
            set(producto),
            {"id", "codigo", "cod_proscai", "nombre", "descripcion", "precio_base", "activo",
             "categoria_producto", "variantes"},
        )
        self.assertEqual((producto["codigo"], producto["activo"]), ("CMA", True))
        self.assertEqual([v["sku"] for v in producto["variantes"]], [f"SKU-{self.camisa.pk}"])

    def test_producto_limit_topa_y_avisa(self):
        recortada = self._busqueda(producto_limit=2)
        self.assertEqual(self._ids(recortada), self.orden_completo[:2])
        self.assertIs(recortada["productos_truncado"], True)
        # Justo el tope: no quedó nada fuera.
        exacta = self._busqueda(producto_limit=4)
        self.assertEqual(self._ids(exacta), self.orden_completo)
        self.assertIs(exacta["productos_truncado"], False)

    def test_limit_es_alias_y_no_topa_clientes(self):
        busqueda = self._busqueda(limit=1)
        self.assertEqual(self._ids(busqueda), self.orden_completo[:1])
        self.assertIs(busqueda["productos_truncado"], True)
        self.assertEqual(len(busqueda["clientes"]), 3)
        # ``producto_limit`` manda sobre ``limit``.
        self.assertEqual(self._ids(self._busqueda(limit=1, producto_limit=3)), self.orden_completo[:3])

    def test_all_cero_y_menos_uno_regresan_todo(self):
        for valor in ("all", "ALL", "0", "-1"):
            for nombre in ("producto_limit", "limit"):
                with self.subTest(**{nombre: valor}):
                    busqueda = self._busqueda(**{nombre: valor})
                    self.assertEqual(self._ids(busqueda), self.orden_completo)
                    self.assertIs(busqueda["productos_truncado"], False)

    def test_producto_q_busca_por_codigo_y_cod_proscai(self):
        self.assertEqual(self._ids(self._busqueda(producto_q="cma")), [self.camisa.pk])
        self.assertEqual(self._ids(self._busqueda(producto_q="prx-q")), [self.camisa.pk])
        self.assertEqual(self._ids(self._busqueda(producto_q="abrigo")), [self.abrigo_b.pk, self.abrigo_a.pk])

    def test_producto_q_ya_no_coincide_por_pk_ni_precio(self):
        self.assertEqual(self._ids(self._busqueda(producto_q=str(self.bata.pk))), [])
        self.assertEqual(self._ids(self._busqueda(producto_q="439")), [])

    def test_producto_ids_incluye_inactivos_y_sin_variantes_sin_q_ni_tope(self):
        ids = [self.inactivo.pk, self.sin_variantes.pk, self.bata.pk, self.ajeno.pk]
        busqueda = self._busqueda(
            producto_ids=",".join(map(str, ids)), producto_q="nada", producto_limit=1,
        )
        productos = {p["id"]: p for p in busqueda["productos"]}
        # El de otra empresa no viene: igual que un id inexistente. Orden por nombre.
        self.assertEqual(list(productos), [self.bata.pk, self.sin_variantes.pk, self.inactivo.pk])
        self.assertIs(busqueda["productos_truncado"], False)
        self.assertIs(productos[self.inactivo.pk]["activo"], False)
        self.assertEqual(len(productos[self.inactivo.pk]["variantes"]), 1)
        self.assertIs(productos[self.sin_variantes.pk]["activo"], True)
        self.assertEqual(productos[self.sin_variantes.pk]["variantes"], [])

    def test_producto_ids_de_otra_empresa_no_regresa_nada(self):
        self.assertEqual(self._ids(self._busqueda(producto_ids=str(self.ajeno.pk))), [])

    def test_producto_ids_invalido_responde_400(self):
        for valor in ("1,x", "1,,2", "-3", ",".join(["1"] * 501)):
            with self.subTest(producto_ids=valor[:20]):
                resp = self._get(producto_ids=valor)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(set(resp.json()), {"producto_ids"})

    def test_producto_ids_presente_y_vacio_no_regresa_nada(self):
        # #1733: "resuelve estos 0 ids" es ninguno, no el catálogo completo.
        for valor in ("", " "):
            for extra in ({}, {"solo": "productos"}):
                with self.subTest(producto_ids=repr(valor), **extra):
                    busqueda = self._busqueda(producto_ids=valor, **extra)
                    self.assertEqual(self._ids(busqueda), [])
                    self.assertIs(busqueda["productos_truncado"], False)

    def test_producto_limit_invalido_responde_400(self):
        # #1732: antes se cambiaba por 20 (o ``1_0`` por 10) sin avisar.
        for nombre in ("producto_limit", "limit"):
            for valor in ("abc", "1_0", "１０", "2.5"):
                with self.subTest(**{nombre: valor}):
                    resp = self._get(**{nombre: valor})
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertEqual(set(resp.json()), {nombre})
        # ``producto_limit`` manda: el alias no se lee.
        self.assertEqual(self._ids(self._busqueda(producto_limit=2, limit="abc")), self.orden_completo[:2])

    def test_direcciones_solo_de_clientes_visibles(self):
        # #1720: un vendedor no admin no recibe direcciones de un cliente ajeno.
        from terceros.models import DireccionCliente

        vendedor = Usuario.objects.create(
            username="vende@acme.test", email="vende@acme.test", empresa=self.empresa,
        )
        propio, ajeno = self.clientes[0], self.clientes[1]
        propio.vendedores.add(vendedor)
        for cliente in (propio, ajeno):
            DireccionCliente.objects.create(
                empresa=self.empresa, cliente=cliente, destinatario=f"Dest {cliente.pk}",
                direccion_envio="Calle 1", codigo_postal="64000",
            )
        client = APIClient()
        client.force_authenticate(user=vendedor)

        def direcciones(user_client, cliente):
            resp = user_client.get(COTIZACION_ONBOARDING_URL, {"cliente_id": cliente.pk, "producto_limit": 1})
            self.assertEqual(resp.status_code, 200, resp.content)
            return resp.json()["busqueda"]["direcciones_envio"]

        self.assertEqual(len(direcciones(client, propio)), 1)
        self.assertEqual(direcciones(client, ajeno), [])
        admin = APIClient()
        admin.force_authenticate(user=self.admin)
        self.assertEqual(len(direcciones(admin, ajeno)), 1)

    def test_solo_productos(self):
        resp = self._get(solo="productos", producto_q="abrigo", producto_limit=1)
        self.assertEqual(set(resp.json()), {"busqueda"})
        self.assertEqual(set(resp.json()["busqueda"]), {"productos", "productos_truncado"})
        self.assertIs(resp.json()["busqueda"]["productos_truncado"], True)
        self.assertEqual(self._ids(resp.json()["busqueda"]), [self.abrigo_b.pk])

        por_ids = self._get(solo="productos", producto_ids=f"{self.inactivo.pk},{self.camisa.pk}").json()
        self.assertEqual(set(por_ids), {"busqueda"})
        self.assertEqual(set(por_ids["busqueda"]), {"productos", "productos_truncado"})
        self.assertEqual(self._ids(por_ids["busqueda"]), [self.camisa.pk, self.inactivo.pk])

        # Otro valor de ``solo`` se ignora: respuesta completa.
        self.assertIn("catalogos", self._get(solo="clientes").json())

    def test_solo_contexto_no_consulta_productos(self):
        """#1734: clientes, catálogos y direcciones sin el truco de ``producto_limit=1``."""
        def tablas_y_datos(**params):
            with CaptureQueriesContext(connection) as ctx:
                resp = self._get(cliente_id=self.clientes[0].pk, **params)
            self.assertEqual(resp.status_code, 200, resp.content)
            sql = " ".join(q["sql"] for q in ctx.captured_queries)
            return len(ctx.captured_queries), sql, resp.json()

        n_normal, _, normal = tablas_y_datos(producto_limit=1)
        for extra in ({}, {"producto_limit": "0"}, {"producto_q": "abrigo"}, {"producto_ids": str(self.bata.pk)}):
            with self.subTest(**extra):
                n_contexto, sql, contexto = tablas_y_datos(solo="contexto", **extra)
                self.assertNotIn('"productos"', sql)
                self.assertNotIn('"variantes_producto"', sql)
                self.assertLessEqual(n_contexto, n_normal - 2)
                self.assertEqual(contexto["busqueda"]["productos"], [])
                self.assertIs(contexto["busqueda"]["productos_truncado"], False)
                # El resto, igual que el modo normal.
                normal["busqueda"]["productos"], normal["busqueda"]["productos_truncado"] = [], False
                self.assertEqual(contexto, normal)

    def test_solo_contexto_ignora_parametros_de_productos_invalidos(self):
        """#1757: con ``solo=contexto`` no se consultan productos, así que sus parámetros
        no se leen y uno inválido ya no responde 400. Sin ``solo`` o con
        ``solo=productos`` siguen respondiendo 400 con la clave del parámetro."""
        esperado = self._get(solo="contexto").json()
        invalidos = (
            ("producto_ids", "abc"),
            ("producto_ids", "1,,2"),
            ("producto_ids", ",".join(str(i) for i in range(1, 502))),  # más de 500
            ("producto_limit", "abc"),
            ("limit", "abc"),
            ("producto_q", "a\x00b"),
        )
        for nombre, valor in invalidos:
            with self.subTest(nombre=nombre, valor=valor[:12]):
                resp = self._get(solo="contexto", **{nombre: valor})
                self.assertEqual(resp.status_code, 200, resp.content)
                self.assertEqual(resp.json(), esperado)
                for solo in ("", "productos"):
                    resp = self._get(solo=solo, **{nombre: valor})
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertEqual(set(resp.json()), {nombre})

    def test_texto_con_nul_responde_400(self):
        for nombre in ("producto_q", "cliente_q"):
            with self.subTest(nombre=nombre):
                resp = self._get(**{nombre: "a\x00b"})
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(set(resp.json()), {nombre})

    def test_producto_ids_repetido_regresa_todos(self):
        client = APIClient()
        client.force_authenticate(user=self.admin)
        url = f"{COTIZACION_ONBOARDING_URL}?producto_ids={self.bata.pk}&producto_ids={self.camisa.pk},{self.inactivo.pk}"
        self.assertEqual(
            self._ids(client.get(url).json()["busqueda"]), [self.bata.pk, self.camisa.pk, self.inactivo.pk],
        )

    def test_producto_limit_con_espacios_cuenta_como_ausente(self):
        for nombre in ("producto_limit", "limit"):
            with self.subTest(nombre=nombre):
                busqueda = self._busqueda(**{nombre: " "})
                self.assertEqual(self._ids(busqueda), self.orden_completo)
                self.assertIs(busqueda["productos_truncado"], False)

    def test_1722_mesa_control_ya_no_publica_onboarding(self):
        """#1722: ``mesa-control/onboarding/`` era una copia heredada de
        ``cotizaciones/onboarding/`` que nadie usaba. Ya no existe (GET 404 por el detalle,
        POST 405, como ``tablero/``) y la de cotizaciones responde igual que antes al mismo
        usuario de Mesa de Control."""
        url = "/api/v1/ventas/mesa-control/onboarding/"
        self.assertEqual(self._get(url=url, solo="productos", producto_limit=2).status_code, 404)
        client = APIClient()
        client.force_authenticate(user=self.admin)
        antes = Cotizacion.objects.count()
        self.assertEqual(client.post(url, {"cotizacion": {"cliente": self.clientes[0].pk}}, format="json").status_code, 405)
        self.assertEqual(Cotizacion.objects.count(), antes)
        self.assertEqual(self._ids(self._busqueda(solo="productos", producto_limit=2)), self.orden_completo[:2])

    def test_consultas_no_crecen_con_los_productos(self):
        def contar(**params):
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self._get(**params).status_code, 200)
            return len(ctx.captured_queries)

        antes = [contar(), contar(solo="productos"), contar(producto_ids=f"{self.bata.pk},{self.inactivo.pk}")]
        for i in range(5):
            self._producto(f"EXTRA {i}")
        extras = ",".join(str(p.pk) for p in Producto.objects.filter(nombre__startswith="EXTRA"))
        despues = [contar(), contar(solo="productos"), contar(producto_ids=extras)]
        self.assertEqual(antes, despues)
        # ``solo=productos`` se salta clientes y catálogos.
        self.assertLess(antes[1], antes[0])


class CotizacionOnboardingOrdenTallasTests(TestCase):
    """GET onboarding: dentro de cada producto/color las tallas de ``variantes``
    siguen el orden canónico (``catalogo.tallas.talla_sort_key``), no ``talla_id``;
    el orden de colores no cambia (los productos van por nombre, EC-1044)."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="acme SA")
        cls.admin = Usuario.objects.create(
            username="admin@acme.test",
            email="admin@acme.test",
            empresa=cls.empresa,
            is_admin_empresa=True,
        )
        # Alta en orden "sucio": los ids de talla no siguen el orden canónico.
        tallas = {
            nombre: Talla.objects.create(nombre=nombre)
            for nombre in ["CH", "UNI", "30", "2XG", "M", "2XCH", "3", "XCH", "22"]
        }
        cls.rojo = Color.objects.create(nombre="Rojo", codigo="ROJ", codigo_hex="#f00")
        cls.azul = Color.objects.create(nombre="Azul", codigo="AZU", codigo_hex="#00f")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera")
        otro = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Pantalón")
        variantes = [
            (cls.producto, cls.rojo, ["UNI", "M", "2XCH", "CH", "3", "30", "22"]),
            (cls.producto, cls.azul, ["2XG", "XCH", "CH"]),
            (otro, cls.rojo, ["30", "22"]),
        ]
        for producto, color, nombres in variantes:
            for nombre in nombres:
                ProductoVariante.objects.create(
                    producto=producto,
                    empresa=cls.empresa,
                    color=color,
                    talla=tallas[nombre],
                    sku=f"{producto.pk}-{color.codigo}-{nombre}",
                    precio_base=100,
                )
        cls.otro = otro

    def _productos(self):
        client = APIClient()
        client.force_authenticate(user=self.admin)
        resp = client.get(COTIZACION_ONBOARDING_URL)
        self.assertEqual(resp.status_code, 200)
        return {p["id"]: p for p in resp.json()["busqueda"]["productos"]}

    def test_tallas_por_color_en_orden_canonico_y_colores_en_su_orden(self):
        variantes = self._productos()[self.producto.pk]["variantes"]
        self.assertEqual(
            [(v["color"]["id"], v["talla"]["nombre"]) for v in variantes],
            [(self.rojo.pk, n) for n in ["2XCH", "CH", "M", "22", "30", "3", "UNI"]]
            + [(self.azul.pk, n) for n in ["XCH", "CH", "2XG"]],
        )

    def test_orden_de_productos_por_nombre(self):
        # EC-1044: por ``nombre`` y luego ``id`` (antes por ``id``), para que el tope
        # opcional sea determinista; las tallas de cada producto no cambian.
        productos = self._productos()
        self.assertEqual(list(productos), [self.otro.pk, self.producto.pk])
        self.assertEqual(
            [v["talla"]["nombre"] for v in productos[self.otro.pk]["variantes"]],
            ["22", "30"],
        )


def pedido_programar_url(pedido_id):
    return f"/api/v1/ventas/pedidos/{pedido_id}/programar/"


def _error_de_renglon(errores, indice):
    """Error del renglón ``indice`` de un ``ListSerializer`` (EC-812).

    DRF 3.18 (``requirements.txt``) los devuelve como dict por índice
    (``LIST_SERIALIZER_ERRORS_AS_DICT``, que en JSON queda con llaves de texto);
    3.16 como lista con un dict por renglón.
    """
    if isinstance(errores, dict):
        return errores.get(str(indice), errores.get(indice, {}))
    return errores[indice]


class PedidoProgramarTests(TestCase):
    """``PATCH /pedidos/{id}/programar/``: escribe sólo ``programacion_conf``."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.empresa_b = Empresa.objects.create(codigo="globex", razon_social="Globex SA")
        cls.sucursal = Sucursal.objects.create(
            empresa=cls.empresa, codigo="MTY", nombre="Matriz"
        )
        cls.sucursal_b = Sucursal.objects.create(
            empresa=cls.empresa_b, codigo="GDL", nombre="GDL"
        )
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.cliente = Cliente.objects.create(
            empresa=cls.empresa, nombre="Cliente ACME", razon_social="Cliente ACME SA"
        )
        cls.almacen = Almacen.objects.create(
            empresa=cls.empresa,
            sucursal=cls.sucursal,
            codigo="ALM-PT",
            nombre="Almacen PT",
            tipo_almacen=TipoAlmacen.PRODUCTO_TERMINADO,
            permite_salida=True,
        )
        cls.talla_m = Talla.objects.create(nombre="M")
        cls.talla_l = Talla.objects.create(nombre="L")
        cls.producto = Producto.objects.create(
            tipo=_tipo_producto(),
            empresa=cls.empresa, nombre="Playera Industrial", codigo="PLAY"
        )
        cls.admin_mesa = Usuario.objects.create(
            username="mesa_admin",
            email="mesa_admin@acme.test",
            empresa=cls.empresa,
            sucursal_default=cls.sucursal,
            is_admin_empresa=True,
        )
        cls.mesa_no_admin = Usuario.objects.create(
            username="mesa_operativa",
            email="mesa_operativa@acme.test",
            first_name="Laura",
            last_name="Mesa",
            empresa=cls.empresa,
            sucursal_default=cls.sucursal,
        )
        rol_mesa_control = Rol.objects.create(
            empresa=cls.empresa,
            codigo="MESACONTROL-0002",
            nombre="Mesa-de-control",
            estatus=Rol.Estatus.ACTIVO,
            clave_departamento=None,
        )
        UsuarioRol.objects.create(
            usuario=cls.mesa_no_admin, rol=rol_mesa_control, empresa=cls.empresa
        )
        cls.vendedor = Usuario.objects.create(
            username="vendedor",
            email="vendedor@acme.test",
            empresa=cls.empresa,
            sucursal_default=cls.sucursal,
        )
        cls.admin_otra_empresa = Usuario.objects.create(
            username="mesa_globex",
            email="mesa_globex@globex.test",
            empresa=cls.empresa_b,
            sucursal_default=cls.sucursal_b,
            is_admin_empresa=True,
        )

        cls.cotizacion = Cotizacion.objects.create(
            empresa=cls.empresa,
            sucursal=cls.sucursal,
            cliente=cls.cliente,
            moneda=cls.moneda,
            estatus=3,
        )
        # 120 piezas: 2 renglones x tallas (50 + 30) y (40). Lleva los tres
        # servicios (bordado/reflejante/corte de manga) para que las pruebas
        # de ``programar`` puedan programar cualquier destino de la lista
        # blanca sin chocar con la validación de "destinos_aplicables"
        # (ver ``PedidoDestinosAplicablesTests`` para esa validación en sí).
        cls.pedido = cls._pedido("P-000001", cotizacion=cls.cotizacion)
        det_a = PedidoDetalle.objects.create(pedido=cls.pedido, producto=cls.producto)
        PedidoDetalleTalla.objects.create(
            pedido_detalle=det_a, talla=cls.talla_m, cantidad=50,
            lleva_bordado=True, lleva_reflejante=True, lleva_corte_manga=True,
        )
        PedidoDetalleTalla.objects.create(
            pedido_detalle=det_a, talla=cls.talla_l, cantidad=30,
            lleva_bordado=True, lleva_reflejante=True, lleva_corte_manga=True,
        )
        det_b = PedidoDetalle.objects.create(pedido=cls.pedido, producto=cls.producto)
        PedidoDetalleTalla.objects.create(
            pedido_detalle=det_b, talla=cls.talla_m, cantidad=40,
            lleva_bordado=True, lleva_reflejante=True, lleva_corte_manga=True,
        )

        cls.pedido_sin_tallas = cls._pedido("P-000002")

    @classmethod
    def _pedido(cls, folio, cotizacion=None):
        # Confirmado por mesa de control: solo se programa un pedido confirmado y
        # no cancelado (EC-750, ``test_sin_confirmar_o_cancelado_no_se_programa``).
        return Pedido.objects.create(
            empresa=cls.empresa,
            sucursal=cls.sucursal,
            cliente=cls.cliente,
            cotizacion=cotizacion,
            moneda=cls.moneda,
            estatus=3,
            fecha_confirmacion=timezone.now(),
            folio=folio,
            persona_pagos="Pagos",
            correo_facturas="pagos@acme.test",
            telefono_pagos="8100000000",
            forma_pago="03",
            metodo_pago="PUE",
            uso_cfdi="G03",
        )

    def _patch(self, user, payload, pedido=None):
        client = APIClient()
        client.force_authenticate(user=user)
        return client.patch(
            pedido_programar_url((pedido or self.pedido).pk), payload, format="json"
        )

    def _get(self, user, pedido=None):
        client = APIClient()
        client.force_authenticate(user=user)
        return client.get(pedido_programar_url((pedido or self.pedido).pk))

    def _con_existencia(self, cantidad=120, **clave):
        """Existencia en el ALM-00 de la sucursal del pedido, que programar exige. Por
        omisión, las 120 piezas del pedido base: ``self.producto`` no tiene variantes,
        así que su clave de stock es el producto."""
        alm00, _ = Almacen.objects.get_or_create(
            empresa=self.empresa, sucursal=self.sucursal, codigo="ALM-00",
            defaults={"nombre": "PRODUCTO TERMINADO", "tipo_almacen": TipoAlmacen.PRODUCTO_TERMINADO,
                      "permite_entrada": True, "permite_salida": True},
        )
        Existencia.objects.create(almacen=alm00, cantidad=cantidad, **(clave or {"producto": self.producto}))
        return alm00

    def test_sin_confirmar_o_cancelado_no_se_programa(self):
        """EC-750: ``GET`` y ``PATCH`` responden 400 si el pedido no está
        confirmado o está CANCELADO, y el ``PATCH`` no guarda nada. El caso
        CANCELADO con ``activo=True`` es dato inconsistente o heredado: el flujo
        real lo da de baja (``test_cancelado_por_cancelar_no_se_encuentra``)."""
        payload = {"programaciones": [{"destino": "EMBARQUE", "cantidad": 10}]}
        casos = (
            ({"fecha_confirmacion": None}, "fecha_confirmacion",
             "Confirma el pedido antes de programarlo."),
            ({"estatus": Pedido.ESTATUS_CANCELADO}, "estatus",
             "El pedido está CANCELADO; no se puede programar."),
        )
        for cambios, campo, mensaje in casos:
            with self.subTest(campo=campo):
                Pedido.objects.filter(pk=self.pedido.pk).update(
                    **{"fecha_confirmacion": timezone.now(), "estatus": 3, **cambios}
                )

                resp = self._get(self.admin_mesa)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(resp.json(), {campo: mensaje})

                resp = self._patch(self.admin_mesa, payload)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(resp.json(), {campo: mensaje})
                self.pedido.refresh_from_db()
                self.assertEqual(self.pedido.programacion_conf, {})

    def test_pedido_programado_no_pierde_la_confirmacion(self):
        """EC-750: ``PATCH /pedidos/{id}/`` no vacía ``fecha_confirmacion`` de un
        pedido con programación; uno sin programar sí se desconfirma."""
        self._con_existencia()
        client = APIClient()
        client.force_authenticate(user=self.admin_mesa)

        def desconfirmar(pedido):
            return client.patch(f"{PEDIDOS_URL}{pedido.pk}/", {"fecha_confirmacion": None}, format="json")

        ok = self._patch(self.admin_mesa, {"programaciones": [{"destino": "EMBARQUE", "cantidad": 10}]})
        self.assertEqual(ok.status_code, 200, ok.content)
        resp = desconfirmar(self.pedido)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"fecha_confirmacion": (
            "El pedido ya está programado; quita la programación antes de vaciar la confirmación."
        )})
        self.pedido.refresh_from_db()
        self.assertIsNotNone(self.pedido.fecha_confirmacion)
        self.assertEqual(len(self.pedido.programacion_conf["programaciones"]), 1)

        for pedido in (self.pedido_sin_tallas, self.pedido):
            with self.subTest(pedido=pedido.folio):
                if pedido is self.pedido:  # primero se quita la programación
                    self.assertEqual(self._patch(self.admin_mesa, {"programaciones": []}).status_code, 200)
                resp = desconfirmar(pedido)
                self.assertEqual(resp.status_code, 200, resp.content)
                pedido.refresh_from_db()
                self.assertIsNone(pedido.fecha_confirmacion)

    def test_cancelado_por_cancelar_no_se_encuentra(self):
        """Un pedido cancelado por ``cancelar/`` queda con ``activo=False`` y sale
        del alcance: ``GET`` y ``PATCH programar/`` responden 404 y no se guarda nada."""
        pedido = self._pedido("P-CANC-750")
        client = APIClient()
        client.force_authenticate(user=self.admin_mesa)
        resp = client.post(f"{PEDIDOS_URL}{pedido.pk}/cancelar/", {"motivo": "Cliente canceló"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)

        self.assertEqual(self._get(self.admin_mesa, pedido=pedido).status_code, 404)
        resp = self._patch(self.admin_mesa, {"programaciones": []}, pedido=pedido)
        self.assertEqual(resp.status_code, 404, resp.content)
        pedido.refresh_from_db()
        self.assertEqual((pedido.estatus, pedido.activo, pedido.programacion_conf), (Pedido.ESTATUS_CANCELADO, False, {}))

    def test_get_contexto_con_stock_en_alm00(self):
        alm00 = Almacen.objects.create(empresa=self.empresa, sucursal=self.sucursal, codigo="ALM-00",
                                       nombre="PRODUCTO TERMINADO", tipo_almacen=TipoAlmacen.PRODUCTO_TERMINADO)
        color = Color.objects.create(nombre="Negro", codigo="NEG", codigo_hex="#000")
        variante = ProductoVariante.objects.create(producto=self.producto, empresa=self.empresa, color=color,
                                                   talla=self.talla_m, sku="PLAY-M", precio_base="1")
        PedidoDetalleTalla.objects.filter(pedido_detalle__pedido=self.pedido, cantidad=50).update(variante=variante)
        Existencia.objects.create(producto=self.producto, producto_variante=variante, almacen=alm00, cantidad=20)
        Existencia.objects.create(producto=self.producto, producto_variante=variante, almacen=self.almacen, cantidad=999)
        otra_sucursal = Sucursal.objects.create(empresa=self.empresa, codigo="GDL", nombre="Guadalajara")
        alm00_otra = Almacen.objects.create(empresa=self.empresa, sucursal=otra_sucursal, codigo="ALM-00",
                                            nombre="PT GDL", tipo_almacen=TipoAlmacen.PRODUCTO_TERMINADO)
        Existencia.objects.create(producto=self.producto, producto_variante=variante, almacen=alm00_otra, cantidad=500)
        client = APIClient()
        client.force_authenticate(user=self.mesa_no_admin)
        resp = client.get(pedido_programar_url(self.pedido.pk))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["total_piezas"], 120)
        # #1805: la sucursal del pedido, la misma de la que sale ``stock_disponible``.
        self.assertEqual(resp.data["sucursal"], self.sucursal.pk)
        self.assertEqual(resp.data["destinos_aplicables"], ["BORDADO", "REFLEJANTE", "CORTE_MANGA", "EMBARQUE", "APARTADO"])
        con_stock = next(r for r in resp.data["renglones"] if r["variante_id"] == variante.pk)
        # Solo cuenta ALM-00, no el otro almacén PT.
        self.assertEqual((con_stock["stock_disponible"], con_stock["faltante"]), (20, 30))
        # Sin variante y su producto sí tiene variantes: talla sin resolver (#731).
        sin_variante = next(r for r in resp.data["renglones"] if r["variante_id"] is None)
        self.assertEqual((sin_variante["stock_disponible"], sin_variante["faltante"]), (None, None))

    def _get_contexto(self, pedido=None):
        client = APIClient()
        client.force_authenticate(user=self.mesa_no_admin)
        resp = client.get(pedido_programar_url((pedido or self.pedido).pk))
        self.assertEqual(resp.status_code, 200)
        return resp.data

    def _escenario_stock(self):
        """ALM-00 de la sucursal del pedido, otro almacén de la misma sucursal y el
        ALM-00 de otra sucursal de la misma empresa. Tallas: M 50 con variante, L 30 sin
        variante de ese mismo producto (que sí tiene variantes, #731) y M 40 de otro
        producto que no tiene ninguna. Devuelve almacenes, variante y ese otro producto."""
        alm00 = Almacen.objects.create(empresa=self.empresa, sucursal=self.sucursal, codigo="ALM-00",
                                       nombre="PRODUCTO TERMINADO", tipo_almacen=TipoAlmacen.PRODUCTO_TERMINADO)
        otra_sucursal = Sucursal.objects.create(empresa=self.empresa, codigo="GDL", nombre="Guadalajara")
        alm00_otra = Almacen.objects.create(empresa=self.empresa, sucursal=otra_sucursal, codigo="ALM-00",
                                            nombre="PT GDL", tipo_almacen=TipoAlmacen.PRODUCTO_TERMINADO)
        color = Color.objects.create(nombre="Negro", codigo="NEG", codigo_hex="#000")
        variante = ProductoVariante.objects.create(producto=self.producto, empresa=self.empresa, color=color,
                                                   talla=self.talla_m, sku="PLAY-M", precio_base="1")
        PedidoDetalleTalla.objects.filter(pedido_detalle__pedido=self.pedido, cantidad=50).update(variante=variante)
        sin_variantes = Producto.objects.create(tipo=_tipo_producto(), empresa=self.empresa, nombre="Mandil liso", codigo="MAND")
        PedidoDetalle.objects.filter(tallas__pedido_detalle__pedido=self.pedido, tallas__cantidad=40).update(
            producto=sin_variantes)
        return alm00, alm00_otra, variante, sin_variantes

    def _reservar(self, existencia, cantidad, estado=inventario_reservas.Estado.ACTIVA, pedido=None):
        pedido = pedido or self.pedido
        talla = PedidoDetalleTalla.objects.filter(pedido_detalle__pedido=pedido).first()
        inventario_reservas.objects.create(
            empresa=self.empresa, sucursal=existencia.almacen.sucursal, pedido_detalle=talla.pedido_detalle,
            pedido_detalle_talla=talla, existencia=existencia, almacen=existencia.almacen,
            cantidad=cantidad, estado=estado, usuario=self.admin_mesa,
        )

    def test_get_contexto_pedido_detalle_id_en_cada_renglon(self):
        esperados = list(
            PedidoDetalleTalla.objects.filter(pedido_detalle__pedido=self.pedido)
            .order_by("pedido_detalle_id", "id").values_list("id", "pedido_detalle_id")
        )
        renglones = self._get_contexto()["renglones"]
        self.assertEqual([(r["pedido_detalle_talla_id"], r["pedido_detalle_id"]) for r in renglones], esperados)
        self.assertEqual(len({r["pedido_detalle_id"] for r in renglones}), 2)

    def test_get_contexto_stock_por_variante_y_por_producto_con_reservas(self):
        alm00, alm00_otra, variante, sin_variantes = self._escenario_stock()
        por_variante = Existencia.objects.create(producto=self.producto, producto_variante=variante,
                                                 almacen=alm00, cantidad=60)
        por_producto = Existencia.objects.create(producto=sin_variantes, almacen=alm00, cantidad=45)
        # No cuentan: otro almacén de la sucursal y el ALM-00 de otra sucursal (#727).
        Existencia.objects.create(producto=sin_variantes, almacen=self.almacen, cantidad=999)
        Existencia.objects.create(producto=self.producto, producto_variante=variante, almacen=alm00_otra, cantidad=500)
        variante_otra = Existencia.objects.create(producto=self.producto, producto_variante=variante,
                                                  almacen=alm00_otra, cantidad=700)
        Existencia.objects.create(producto=sin_variantes, almacen=alm00_otra, cantidad=700)
        # Stock por producto del que sí tiene variantes: no se usa para su talla sin variante.
        Existencia.objects.create(producto=self.producto, almacen=alm00, cantidad=300)

        otro = self._pedido("P-000003")
        PedidoDetalleTalla.objects.create(
            pedido_detalle=PedidoDetalle.objects.create(pedido=otro, producto=self.producto),
            talla=self.talla_m, cantidad=1,
        )
        # Restan: ACTIVA de otro pedido, por variante y por producto.
        self._reservar(por_variante, 15, pedido=otro)
        self._reservar(por_producto, 10, pedido=otro)
        # No restan: otros estados, el propio pedido y el ALM-00 de otra sucursal.
        self._reservar(por_variante, 5, inventario_reservas.Estado.APLICADA, pedido=otro)
        self._reservar(por_producto, 5, inventario_reservas.Estado.LIBERADA, pedido=otro)
        self._reservar(por_variante, 7)
        self._reservar(por_producto, 7)
        self._reservar(variante_otra, 20, pedido=otro)

        renglones = self._get_contexto()["renglones"]
        stock = {(r["variante_id"], r["cantidad"]): (r["stock_disponible"], r["faltante"]) for r in renglones}
        self.assertEqual(stock, {
            (variante.pk, 50): (45, 5),   # 60 - 15
            (None, 30): (None, None),     # producto con variantes, talla sin resolver (#731)
            (None, 40): (35, 5),          # producto sin variantes: 45 - 10
        })

    def test_get_contexto_suma_existencias_de_la_variante_con_y_sin_producto(self):
        alm00, _, variante, _ = self._escenario_stock()
        Existencia.objects.create(producto=self.producto, producto_variante=variante, almacen=alm00, cantidad=20)
        Existencia.objects.create(producto=None, producto_variante=variante, almacen=alm00, cantidad=15)
        con_variante = next(r for r in self._get_contexto()["renglones"] if r["variante_id"] == variante.pk)
        self.assertEqual((con_variante["stock_disponible"], con_variante["faltante"]), (35, 15))

    def test_get_contexto_variantes_de_otra_empresa_no_cuentan(self):
        # El guardado sólo resuelve variantes de la empresa del pedido: con variantes
        # únicamente en otra empresa, el producto se trata como sin variantes.
        alm00, _, _, sin_variantes = self._escenario_stock()
        ProductoVariante.objects.create(
            producto=sin_variantes, empresa=self.empresa_b, sku="MAND-GLOBEX", precio_base="1",
            color=Color.objects.create(nombre="Blanco", codigo="BLA", codigo_hex="#fff"), talla=self.talla_m,
        )
        Existencia.objects.create(producto=sin_variantes, almacen=alm00, cantidad=12)
        renglon = next(r for r in self._get_contexto()["renglones"] if r["cantidad"] == 40)
        self.assertEqual((renglon["stock_disponible"], renglon["faltante"]), (12, 28))

    def test_get_contexto_muestra_y_sin_producto_quedan_null(self):
        alm00, _, _, _ = self._escenario_stock()
        Existencia.objects.create(producto=self.producto, almacen=alm00, cantidad=100)
        muestras = [
            PedidoDetalle.objects.create(pedido=self.pedido, producto_nombre_externo="Muestra sin catálogo"),
            PedidoDetalle.objects.create(pedido=self.pedido, producto=self.producto,
                                         producto_nombre_externo="Muestra con producto"),
        ]
        sin_producto = PedidoDetalle.objects.create(pedido=self.pedido)
        for det in muestras + [sin_producto]:
            PedidoDetalleTalla.objects.create(pedido_detalle=det, talla=self.talla_m, cantidad=3)
        renglones = {r["pedido_detalle_id"]: r for r in self._get_contexto()["renglones"]}
        for det in muestras + [sin_producto]:
            self.assertEqual((renglones[det.pk]["stock_disponible"], renglones[det.pk]["faltante"]), (None, None))
        self.assertEqual([renglones[det.pk]["es_muestra"] for det in muestras + [sin_producto]], [True, True, False])

    def test_get_contexto_queries_fijas(self):
        # Los tres tipos de renglón: con variante, sin variante de un producto con
        # variantes y sin variante de un producto que no tiene ninguna.
        alm00, _, variante, sin_variantes = self._escenario_stock()
        Existencia.objects.create(producto=self.producto, producto_variante=variante, almacen=alm00, cantidad=10)
        Existencia.objects.create(producto=sin_variantes, almacen=alm00, cantidad=10)
        client = APIClient()
        client.force_authenticate(user=self.mesa_no_admin)
        url = pedido_programar_url(self.pedido.pk)
        # Permiso, pedido, tallas, lo surtido (agrupado), existencias y reservas.
        with self.assertNumQueries(6):
            client.get(url)
        # Más renglones de cada tipo no agregan queries.
        det = PedidoDetalle.objects.create(pedido=self.pedido, producto=self.producto)
        PedidoDetalleTalla.objects.create(pedido_detalle=det, talla=self.talla_m, cantidad=2, variante=variante)
        PedidoDetalleTalla.objects.create(pedido_detalle=det, talla=self.talla_l, cantidad=2)
        det_sin = PedidoDetalle.objects.create(pedido=self.pedido, producto=sin_variantes)
        PedidoDetalleTalla.objects.create(pedido_detalle=det_sin, talla=self.talla_l, cantidad=2)
        with self.assertNumQueries(6):
            client.get(url)

    def _pedido_reparto(self, *partidas):
        """Pedido nuevo con una partida por elemento: ``(producto, [(talla, cantidad,
        variante), ...], nombre_externo)``. Devuelve el pedido."""
        pedido = self._pedido(f"P-REP-{Pedido.objects.count()}")
        for producto, tallas, externo in partidas:
            det = PedidoDetalle.objects.create(pedido=pedido, producto=producto, producto_nombre_externo=externo)
            for talla, cantidad, variante in tallas:
                PedidoDetalleTalla.objects.create(pedido_detalle=det, talla=talla, cantidad=cantidad, variante=variante)
        return pedido

    @staticmethod
    def _stock_renglones(data):
        return [(r["talla"], r["cantidad"], r["stock_disponible"], r["faltante"]) for r in data["renglones"]]

    def test_get_contexto_reparte_stock_de_producto_sin_variantes_entre_tallas(self):
        alm00, _, _, sin_variantes = self._escenario_stock()
        Existencia.objects.create(producto=sin_variantes, almacen=alm00, cantidad=15)
        ch, g = Talla.objects.create(nombre="CH"), Talla.objects.create(nombre="G")
        pedido = self._pedido_reparto(
            (sin_variantes, [(ch, 10, None), (self.talla_m, 10, None), (g, 10, None)], None))
        self.assertEqual(self._stock_renglones(self._get_contexto(pedido)), [
            ("CH", 10, 15, 0), ("M", 10, 5, 5), ("G", 10, 0, 10),
        ])

    def test_get_contexto_reparte_stock_de_la_misma_variante_entre_partidas(self):
        alm00, _, variante, _ = self._escenario_stock()
        Existencia.objects.create(producto=self.producto, producto_variante=variante, almacen=alm00, cantidad=12)
        pedido = self._pedido_reparto(
            (self.producto, [(self.talla_m, 10, variante)], None),
            (self.producto, [(self.talla_m, 10, variante)], None),
        )
        renglones = self._get_contexto(pedido)["renglones"]
        self.assertEqual(len({r["pedido_detalle_id"] for r in renglones}), 2)
        self.assertEqual(self._stock_renglones({"renglones": renglones}), [("M", 10, 12, 0), ("M", 10, 2, 8)])

    def test_get_contexto_reparto_ignora_renglones_null(self):
        # Muestra del mismo producto sin variantes y talla sin resolver de un producto
        # con variantes (#731): quedan null y no consumen el stock de la clave.
        alm00, _, _, sin_variantes = self._escenario_stock()
        Existencia.objects.create(producto=sin_variantes, almacen=alm00, cantidad=15)
        Existencia.objects.create(producto=self.producto, almacen=alm00, cantidad=100)
        pedido = self._pedido_reparto(
            (sin_variantes, [(self.talla_m, 5, None)], "Muestra del mandil"),
            (sin_variantes, [(self.talla_m, 10, None)], None),
            (self.producto, [(self.talla_l, 8, None)], None),
            (sin_variantes, [(self.talla_l, 10, None)], None),
        )
        self.assertEqual(self._stock_renglones(self._get_contexto(pedido)), [
            ("M", 5, None, None), ("M", 10, 15, 0), ("L", 8, None, None), ("L", 10, 5, 5),
        ])

    def test_get_contexto_reparto_muestra_con_la_misma_variante_no_consume(self):
        # La muestra va primero y apunta a la variante de la partida normal: queda
        # null y la partida recibe el stock completo.
        alm00, _, variante, _ = self._escenario_stock()
        Existencia.objects.create(producto=self.producto, producto_variante=variante, almacen=alm00, cantidad=12)
        pedido = self._pedido_reparto(
            (self.producto, [(self.talla_m, 10, variante)], "Muestra de la playera"),
            (self.producto, [(self.talla_m, 10, variante)], None),
        )
        self.assertEqual(self._stock_renglones(self._get_contexto(pedido)), [("M", 10, None, None), ("M", 10, 12, 0)])

    def test_get_contexto_reparto_descuenta_reservas_de_otros_pedidos_antes(self):
        alm00, _, variante, _ = self._escenario_stock()
        existencia = Existencia.objects.create(producto=self.producto, producto_variante=variante,
                                               almacen=alm00, cantidad=20)
        pedido = self._pedido_reparto(
            (self.producto, [(self.talla_m, 10, variante)], None),
            (self.producto, [(self.talla_m, 10, variante)], None),
        )
        self._reservar(existencia, 8)          # de otro pedido (self.pedido): resta
        self._reservar(existencia, 6, pedido=pedido)  # del propio pedido: no resta
        self.assertEqual(self._stock_renglones(self._get_contexto(pedido)), [("M", 10, 12, 0), ("M", 10, 2, 8)])

    def test_get_contexto_reparto_otra_empresa_404(self):
        alm00, _, variante, _ = self._escenario_stock()
        Existencia.objects.create(producto=self.producto, producto_variante=variante, almacen=alm00, cantidad=12)
        pedido = self._pedido_reparto(
            (self.producto, [(self.talla_m, 10, variante)], None),
            (self.producto, [(self.talla_m, 10, variante)], None),
        )
        client = APIClient()
        client.force_authenticate(user=self.admin_otra_empresa)
        self.assertEqual(client.get(pedido_programar_url(pedido.pk)).status_code, 404)

    def test_patch_conserva_sello_de_parcialidades_sin_cambio(self):
        self._con_existencia()
        previa = {"destino": "EMBARQUE", "cantidad": 10}
        self._patch(self.mesa_no_admin, {"programaciones": [previa]})
        sello = self._programacion_db()["programaciones"][0]
        self._patch(self.admin_mesa, {"programaciones": [previa, {"destino": "APARTADO", "cantidad": 5}]})
        guardadas = self._programacion_db()["programaciones"]
        self.assertEqual((guardadas[0]["usuario_id"], guardadas[0]["fecha"]), (self.mesa_no_admin.pk, sello["fecha"]))
        self.assertEqual(guardadas[1]["usuario_id"], self.admin_mesa.pk)

    def test_get_contexto_solo_mesa_control_y_su_empresa(self):
        for user, esperado in ((self.vendedor, 400), (self.admin_otra_empresa, 404)):
            client = APIClient()
            client.force_authenticate(user=user)
            self.assertEqual(client.get(pedido_programar_url(self.pedido.pk)).status_code, esperado)

    def _programacion_db(self, pedido=None):
        pedido = pedido or self.pedido
        pedido.refresh_from_db(fields=["programacion_conf"])
        return pedido.programacion_conf

    def test_reemplazo_total_con_sello_del_servidor(self):
        self._con_existencia()
        Pedido.objects.filter(pk=self.pedido.pk).update(
            programacion_conf={"programaciones": [{"destino": "APARTADO", "cantidad": 5}]}
        )
        antes = timezone.now()
        response = self._patch(
            self.admin_mesa,
            {
                "programaciones": [
                    {"destino": "BORDADO", "cantidad": 50},
                    {"destino": "EMBARQUE", "cantidad": 70},
                ]
            },
        )
        despues = timezone.now()
        self.assertEqual(response.status_code, 200, response.json())

        programaciones = self._programacion_db()["programaciones"]
        self.assertEqual(
            [(p["destino"], p["cantidad"]) for p in programaciones],
            [("BORDADO", 50), ("EMBARQUE", 70)],
        )
        for p in programaciones:
            self.assertEqual(
                set(p),
                {"destino", "cantidad", "comentarios", "fecha", "usuario_id", "usuario_nombre"},
            )
            self.assertEqual(p["usuario_id"], self.admin_mesa.pk)
            # Sin nombre capturado: cae al email (precedente de inventarios).
            self.assertEqual(p["usuario_nombre"], "mesa_admin@acme.test")
            fecha = datetime.fromisoformat(p["fecha"])
            self.assertTrue(antes <= fecha <= despues)

    def test_usuario_nombre_usa_nombre_completo_si_existe(self):
        self._con_existencia()
        response = self._patch(
            self.mesa_no_admin, {"programaciones": [{"destino": "REFLEJANTE", "cantidad": 10}]}
        )
        self.assertEqual(response.status_code, 200, response.json())
        p = self._programacion_db()["programaciones"][0]
        self.assertEqual(p["usuario_id"], self.mesa_no_admin.pk)
        self.assertEqual(p["usuario_nombre"], "Laura Mesa")

    def test_respuesta_devuelve_programacion_persistida(self):
        self._con_existencia()
        response = self._patch(
            self.admin_mesa, {"programaciones": [{"destino": "CORTE_MANGA", "cantidad": 3}]}
        )
        self.assertEqual(response.status_code, 200, response.json())
        body = response.json()
        self.assertEqual(body["pedido_id"], self.pedido.pk)
        self.assertEqual(body["programacion_conf"], self._programacion_db())
        self.assertEqual(body["total_piezas"], 120)

    def test_total_piezas_incluye_lineas_de_muestra_sin_sku(self):
        """Una línea de MUESTRA (``producto_nombre_externo``, sin catálogo/SKU)
        cuenta para lo que mesa de control puede programar (#912): un pedido de
        solo muestras también se programa. El tope sigue siendo el total. Sin su
        SKU de producción (``sku_muestra``) queda pendiente de SKU y no se programa.
        """
        pedido = self._pedido("P-000003")
        det_catalogo = PedidoDetalle.objects.create(pedido=pedido, producto=self.producto)
        PedidoDetalleTalla.objects.create(
            pedido_detalle=det_catalogo, talla=self.talla_m, cantidad=50,
            lleva_bordado=True, lleva_reflejante=True, lleva_corte_manga=True,
        )
        det_muestra = PedidoDetalle.objects.create(
            pedido=pedido, producto_nombre_externo="Gorra edición especial sin SKU"
        )
        talla_muestra = PedidoDetalleTalla.objects.create(
            pedido_detalle=det_muestra, talla=self.talla_l, cantidad=20,
            lleva_bordado=True, lleva_reflejante=True, lleva_corte_manga=True,
        )
        pendiente = self._patch(
            self.admin_mesa, {"programaciones": [{"destino": "BORDADO", "cantidad": 70}]}, pedido=pedido
        )
        self.assertEqual(pendiente.status_code, 400, pendiente.json())
        self.assertIn("pendientes de SKU", str(pendiente.json()["programaciones"]))
        PedidoDetalleTalla.objects.filter(pk=talla_muestra.pk).update(sku_muestra="GORRA-ESP-L")

        # Con su SKU de producción y existencia en ALM-00 (programar la exige), las 20
        # piezas de muestra cuentan: 50 + 20 = 70.
        sku = VarianteProductoProduccion.objects.create(
            empresa=self.empresa, pedido_detalle=det_muestra, talla=self.talla_l,
            nombre="Gorra edición especial sin SKU", sku="GORRA-ESP-L",
        )
        self._con_existencia(50)
        self._con_existencia(20, variante_produccion=sku)
        ok = self._patch(
            self.admin_mesa, {"programaciones": [{"destino": "BORDADO", "cantidad": 70}]}, pedido=pedido
        )
        self.assertEqual(ok.status_code, 200, ok.json())
        self.assertEqual(ok.json()["total_piezas"], 70)

        excedido = self._patch(
            self.admin_mesa, {"programaciones": [{"destino": "BORDADO", "cantidad": 71}]}, pedido=pedido
        )
        self.assertEqual(excedido.status_code, 400, excedido.json())
        self.assertIn("71", str(excedido.json()["programaciones"]))
        self.assertIn("70", str(excedido.json()["programaciones"]))

    def test_parcialidades_expone_el_mismo_arreglo_en_list_y_retrieve(self):
        self._con_existencia()
        response = self._patch(
            self.admin_mesa,
            {
                "programaciones": [
                    {"destino": "BORDADO", "cantidad": 50, "comentarios": "urge"},
                    {"destino": "EMBARQUE", "cantidad": 70},
                ]
            },
        )
        self.assertEqual(response.status_code, 200, response.json())
        esperado = self._programacion_db()["programaciones"]
        self.assertEqual(len(esperado), 2)

        client = APIClient()
        client.force_authenticate(user=self.admin_mesa)

        detalle = client.get(f"{PEDIDOS_URL}{self.pedido.pk}/")
        self.assertEqual(detalle.status_code, 200, detalle.content)
        self.assertEqual(detalle.json()["parcialidades"], esperado)

        listado = client.get(PEDIDOS_URL)
        self.assertEqual(listado.status_code, 200, listado.content)
        fila = next(p for p in listado.json() if p["id"] == self.pedido.pk)
        self.assertEqual(fila["parcialidades"], esperado)
        self.assertEqual(fila["total_parcialidades"], 2)

    def test_listado_manda_la_programacion_una_sola_vez(self):
        """#1741: cada fila del listado trae la programación sólo en ``parcialidades``
        (y su ``total_parcialidades``), sin repetirla en ``programacion_conf``. El
        detalle y ``GET``/``PATCH programar/`` siguen trayendo ``programacion_conf``."""
        self._con_existencia()
        guardado = self._patch(self.admin_mesa, {"programaciones": [{"destino": "BORDADO", "cantidad": 50}]})
        self.assertEqual(guardado.status_code, 200, guardado.json())
        conf = self._programacion_db()
        self.assertEqual(guardado.json()["programacion_conf"], conf)

        client = APIClient()
        client.force_authenticate(user=self.admin_mesa)
        listado = client.get(PEDIDOS_URL)
        self.assertEqual(listado.status_code, 200, listado.content)
        for fila in listado.json():
            self.assertNotIn("programacion_conf", fila)
            self.assertIn("total_parcialidades", fila)
        fila = next(p for p in listado.json() if p["id"] == self.pedido.pk)
        self.assertEqual((fila["parcialidades"], fila["total_parcialidades"]), (conf["programaciones"], 1))

        detalle = client.get(f"{PEDIDOS_URL}{self.pedido.pk}/")
        self.assertEqual(detalle.status_code, 200, detalle.content)
        self.assertEqual(detalle.json()["programacion_conf"], conf)
        self.assertEqual(self._get(self.admin_mesa).json()["programacion_conf"], conf)

    def test_parcialidades_vacio_si_no_tiene_programacion(self):
        client = APIClient()
        client.force_authenticate(user=self.admin_mesa)
        detalle = client.get(f"{PEDIDOS_URL}{self.pedido_sin_tallas.pk}/")
        self.assertEqual(detalle.status_code, 200, detalle.content)
        self.assertEqual(detalle.json()["parcialidades"], [])

    def test_acepta_todos_los_destinos_de_la_lista_blanca(self):
        self._con_existencia()
        destinos = ["BORDADO", "REFLEJANTE", "CORTE_MANGA", "EMBARQUE", "APARTADO"]
        response = self._patch(
            self.admin_mesa,
            {"programaciones": [{"destino": d, "cantidad": 1} for d in destinos]},
        )
        self.assertEqual(response.status_code, 200, response.json())
        self.assertEqual(
            [p["destino"] for p in self._programacion_db()["programaciones"]], destinos
        )

    def test_rechaza_destino_fuera_de_lista_blanca(self):
        for destino in ["SERIGRAFIA", "bordado", "Corte de manga", "APARTADOS", ""]:
            with self.subTest(destino=destino):
                response = self._patch(
                    self.admin_mesa,
                    {"programaciones": [{"destino": destino, "cantidad": 1}]},
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn("destino", _error_de_renglon(response.json()["programaciones"], 0))
        self.assertEqual(self._programacion_db(), {})

    def test_rechaza_cantidad_cero_o_negativa(self):
        for cantidad in [0, -5]:
            with self.subTest(cantidad=cantidad):
                response = self._patch(
                    self.admin_mesa,
                    {"programaciones": [{"destino": "BORDADO", "cantidad": cantidad}]},
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn("cantidad", _error_de_renglon(response.json()["programaciones"], 0))
        self.assertEqual(self._programacion_db(), {})

    def test_rechaza_suma_mayor_al_total_de_piezas(self):
        response = self._patch(
            self.admin_mesa,
            {
                "programaciones": [
                    {"destino": "BORDADO", "cantidad": 100},
                    {"destino": "EMBARQUE", "cantidad": 21},
                ]
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("programaciones", response.json())
        self.assertIn("121", str(response.json()["programaciones"]))
        self.assertIn("120", str(response.json()["programaciones"]))
        self.assertEqual(self._programacion_db(), {})

    def test_acepta_suma_igual_al_total_de_piezas(self):
        self._con_existencia()
        response = self._patch(
            self.admin_mesa,
            {
                "programaciones": [
                    {"destino": "BORDADO", "cantidad": 100},
                    {"destino": "EMBARQUE", "cantidad": 20},
                ]
            },
        )
        self.assertEqual(response.status_code, 200, response.json())

    def test_pedido_sin_tallas_rechaza_cualquier_cantidad(self):
        response = self._patch(
            self.admin_mesa,
            {"programaciones": [{"destino": "BORDADO", "cantidad": 1}]},
            pedido=self.pedido_sin_tallas,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self._programacion_db(self.pedido_sin_tallas), {})

    def test_lista_vacia_limpia_la_programacion(self):
        Pedido.objects.filter(pk=self.pedido.pk).update(
            programacion_conf={"programaciones": [{"destino": "BORDADO", "cantidad": 5}]}
        )
        response = self._patch(self.admin_mesa, {"programaciones": []})
        self.assertEqual(response.status_code, 200, response.json())
        self.assertEqual(self._programacion_db(), {"programaciones": []})

    def test_rechaza_estructura_invalida(self):
        for payload in [{}, {"programaciones": {"destino": "BORDADO"}}, {"programaciones": None}]:
            with self.subTest(payload=payload):
                response = self._patch(self.admin_mesa, payload)
                self.assertEqual(response.status_code, 400)
        self.assertEqual(self._programacion_db(), {})

    def test_ignora_sello_enviado_por_el_cliente(self):
        self._con_existencia()
        response = self._patch(
            self.admin_mesa,
            {
                "programaciones": [
                    {
                        "destino": "BORDADO",
                        "cantidad": 5,
                        "fecha": "2000-01-01T00:00:00Z",
                        "usuario": "otro",
                        "usuario_id": self.vendedor.pk,
                        "usuario_nombre": "Suplantado",
                        "extra": "basura",
                    }
                ]
            },
        )
        self.assertEqual(response.status_code, 200, response.json())
        p = self._programacion_db()["programaciones"][0]
        self.assertEqual(
            set(p),
            {"destino", "cantidad", "comentarios", "fecha", "usuario_id", "usuario_nombre"},
        )
        self.assertEqual(p["usuario_id"], self.admin_mesa.pk)
        self.assertEqual(p["usuario_nombre"], "mesa_admin@acme.test")
        self.assertNotEqual(p["fecha"], "2000-01-01T00:00:00Z")

    def test_otra_empresa_recibe_404_y_no_escribe(self):
        response = self._patch(
            self.admin_otra_empresa,
            {"programaciones": [{"destino": "BORDADO", "cantidad": 1}]},
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self._programacion_db(), {})

    def test_usuario_sin_mesa_de_control_recibe_400(self):
        response = self._patch(
            self.vendedor, {"programaciones": [{"destino": "BORDADO", "cantidad": 1}]}
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("permiso", response.json())
        self.assertEqual(self._programacion_db(), {})

    def test_sin_autenticar_no_escribe(self):
        response = APIClient().patch(
            pedido_programar_url(self.pedido.pk),
            {"programaciones": [{"destino": "BORDADO", "cantidad": 1}]},
            format="json",
        )
        self.assertIn(response.status_code, (401, 403))
        self.assertEqual(self._programacion_db(), {})

    def test_solo_acepta_get_y_patch(self):
        client = APIClient()
        client.force_authenticate(user=self.admin_mesa)
        payload = {"programaciones": [{"destino": "BORDADO", "cantidad": 1}]}
        url = pedido_programar_url(self.pedido.pk)
        self.assertEqual(client.post(url, payload, format="json").status_code, 405)
        self.assertEqual(client.put(url, payload, format="json").status_code, 405)

    def test_no_aplica_bloqueos_de_edicion_estricta(self):
        self._con_existencia()
        picking = Picking.objects.create(
            folio="PK-001",
            empresa=self.empresa,
            sucursal=self.sucursal,
            pedido=self.pedido,
            operador=self.admin_mesa,
            almacen=self.almacen,
            prioridad=Picking.Prioridad.MEDIA,
            tipo=Picking.TipoPicking.ORDER_PICKING,
            estado=Picking.Estado.EN_PROCESO,
            usuario=self.admin_mesa,
        )
        detalle = self.pedido.detalles.first()
        PickingDetalle.objects.create(
            picking=picking,
            pedido_detalle=detalle,
            pedido_detalle_talla=detalle.tallas.first(),
            producto=self.producto,
            cantidad_solicitada="50.0000",
            cantidad_asignada="10.0000",
            cantidad_surtida="0.0000",
            estado=PickingDetalle.EstadoLinea.PENDIENTE,
        )
        OrdenesBordado.objects.create(
            empresa=self.empresa,
            sucursal=self.sucursal,
            pedido=self.pedido,
            folio_bordado="OB-1",
        )
        # Precondición: editar-mesa-control sí vería este pedido como bloqueado.
        from ventas.api.views import PedidoViewSet

        self.assertTrue(PedidoViewSet()._get_bloqueos_edicion_estricta(self.pedido))

        response = self._patch(
            self.admin_mesa, {"programaciones": [{"destino": "BORDADO", "cantidad": 50}]}
        )
        self.assertEqual(response.status_code, 200, response.json())
        self.assertEqual(self._programacion_db()["programaciones"][0]["cantidad"], 50)

    def test_no_sincroniza_la_cotizacion(self):
        self._con_existencia()
        response = self._patch(
            self.admin_mesa, {"programaciones": [{"destino": "BORDADO", "cantidad": 5}]}
        )
        self.assertEqual(response.status_code, 200, response.json())
        self.cotizacion.refresh_from_db(fields=["programacion_conf"])
        self.assertEqual(self.cotizacion.programacion_conf, {})

    def test_no_toca_otros_campos_ni_renglones(self):
        self._con_existencia()
        tallas_antes = list(
            PedidoDetalleTalla.objects.filter(pedido_detalle__pedido=self.pedido)
            .order_by("pk")
            .values_list("pk", "cantidad")
        )
        response = self._patch(
            self.admin_mesa, {"programaciones": [{"destino": "BORDADO", "cantidad": 5}]}
        )
        self.assertEqual(response.status_code, 200, response.json())
        self.pedido.refresh_from_db()
        self.assertEqual(self.pedido.persona_pagos, "Pagos")
        self.assertEqual(self.pedido.estatus, 3)
        self.assertEqual(
            list(
                PedidoDetalleTalla.objects.filter(pedido_detalle__pedido=self.pedido)
                .order_by("pk")
                .values_list("pk", "cantidad")
            ),
            tallas_antes,
        )

    # --- Programar exige existencia en ALM-00 (regla de Mesa de Control) ---------

    def _tallas(self):
        """Tallas del pedido base en orden de captura: M 50 y L 30 (línea A), M 40 (línea B)."""
        return list(
            PedidoDetalleTalla.objects.filter(pedido_detalle__pedido=self.pedido).order_by("pedido_detalle_id", "id")
        )

    def _picking_surtido(self, talla, cantidad, destino):
        """Picking vivo que ya surtió ``cantidad`` piezas de ``talla`` hacia ``destino``: con
        su TR, esas piezas ya salieron de ALM-00."""
        picking = Picking.objects.create(
            folio=f"PK-{talla.pk}-{destino}", empresa=self.empresa, sucursal=self.sucursal, pedido=self.pedido,
            operador=self.admin_mesa, almacen=self.almacen, prioridad=Picking.Prioridad.MEDIA,
            tipo=Picking.TipoPicking.ORDER_PICKING, estado=Picking.Estado.EN_PROCESO, usuario=self.admin_mesa,
            programacion_destino=destino,
        )
        PickingDetalle.objects.create(
            picking=picking, pedido_detalle=talla.pedido_detalle, pedido_detalle_talla=talla, producto=self.producto,
            cantidad_solicitada=cantidad, cantidad_asignada=cantidad, cantidad_surtida=cantidad,
            estado=PickingDetalle.EstadoLinea.SURTIDA,
        )

    def test_sin_existencia_no_programa_e_informa_los_faltantes(self):
        """Sin existencia en ALM-00, 400 con cada SKU (aquí, el producto sin variantes)
        requerido, disponible y faltante, y no se guarda nada."""
        resp = self._patch(self.admin_mesa, {"programaciones": [{"destino": "EMBARQUE", "cantidad": 10}]})

        self.assertEqual(resp.status_code, 400, resp.content)
        m, l, m2 = self._tallas()
        self.assertEqual(resp.json(), {
            "programaciones": (
                "Sin existencia suficiente en ALM-00 para programar. EMBARQUE: programas 10 pzs por surtir y "
                "solo hay existencia para 0. Faltan: Playera Industrial (M) 50 pzs, Playera Industrial (L) 30 pzs, "
                "Playera Industrial (M) 40 pzs."
            ),
            "existencias": [
                {"pedido_detalle_talla_id": t.pk, "pedido_detalle_id": t.pedido_detalle_id, "sku": None,
                 "producto": "Playera Industrial", "talla": t.talla.nombre, "requerido": n, "disponible": 0,
                 "faltante": n}
                for t, n in ((m, 50), (l, 30), (m2, 40))
            ],
        })
        self.assertEqual(self._programacion_db(), {})

    def test_existencia_parcial_programa_hasta_lo_cubierto(self):
        """60 piezas para 120: se programan 60, no 61. El stock se reparte en el orden de
        captura, como en el GET: M 50 completa, L 10 de 30 y la otra M nada."""
        self._con_existencia(60)
        ok = self._patch(self.admin_mesa, {"programaciones": [{"destino": "EMBARQUE", "cantidad": 60}]})
        self.assertEqual(ok.status_code, 200, ok.content)

        resp = self._patch(self.admin_mesa, {"programaciones": [{"destino": "EMBARQUE", "cantidad": 61}]})

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(
            [(e["talla"], e["requerido"], e["disponible"], e["faltante"]) for e in resp.json()["existencias"]],
            [("L", 30, 10, 20), ("M", 40, 0, 40)],
        )
        self.assertEqual([p["cantidad"] for p in self._programacion_db()["programaciones"]], [60])
        self.assertEqual(
            [(r["talla"], r["stock_disponible"], r["faltante"]) for r in self._get(self.admin_mesa).json()["renglones"]],
            [("M", 60, 0), ("L", 10, 20), ("M", 0, 40)],
        )

    def test_bajar_vaciar_o_comentar_no_exige_existencia(self):
        """Una programación guardada sin existencia (anterior a la regla) se puede comentar,
        bajar o quitar: solo subir pide existencia."""
        Pedido.objects.filter(pk=self.pedido.pk).update(
            programacion_conf={"programaciones": [{"destino": "EMBARQUE", "cantidad": 100}]}
        )
        for programaciones in (
            [{"destino": "EMBARQUE", "cantidad": 100, "comentarios": "mismas piezas"}],
            [{"destino": "EMBARQUE", "cantidad": 50}],
            [],
        ):
            with self.subTest(programaciones=programaciones):
                resp = self._patch(self.admin_mesa, {"programaciones": programaciones})
                self.assertEqual(resp.status_code, 200, resp.content)

        resp = self._patch(self.admin_mesa, {"programaciones": [{"destino": "EMBARQUE", "cantidad": 1}]})
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(self._programacion_db(), {"programaciones": []})

    def test_cada_servicio_se_cubre_con_las_tallas_que_lo_llevan(self):
        """Lo programado a un servicio se cubre con tallas que lo llevan, y dos servicios no
        se apoyan en las mismas piezas. Con 80 piezas: M 50 (sin servicios) y L 30
        (bordado y reflejante) quedan cubiertas; la otra M 40 (bordado y reflejante), no."""
        m, l, m2 = self._tallas()
        PedidoDetalleTalla.objects.filter(pk=m.pk).update(
            lleva_bordado=False, lleva_reflejante=False, lleva_corte_manga=False
        )
        PedidoDetalleTalla.objects.filter(pk__in=[l.pk, m2.pk]).update(lleva_corte_manga=False)
        self._con_existencia(80)
        casos = (
            ([("BORDADO", 31)], "BORDADO: programas 31 pzs por surtir y solo hay existencia para 30"),
            ([("BORDADO", 20), ("REFLEJANTE", 20)],
             "BORDADO + REFLEJANTE: programas 40 pzs por surtir y solo hay existencia para 30"),
            ([("BORDADO", 15), ("REFLEJANTE", 15), ("EMBARQUE", 51)],
             "En total: programas 81 pzs por surtir y solo hay existencia para 80"),
        )
        for programaciones, mensaje in casos:
            with self.subTest(programaciones=programaciones):
                resp = self._patch(self.admin_mesa, {
                    "programaciones": [{"destino": d, "cantidad": c} for d, c in programaciones]})
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn(mensaje, resp.json()["programaciones"])
                self.assertEqual(
                    [e["pedido_detalle_talla_id"] for e in resp.json()["existencias"]], [m2.pk]
                )

        ok = self._patch(self.admin_mesa, {"programaciones": [
            {"destino": "BORDADO", "cantidad": 15}, {"destino": "REFLEJANTE", "cantidad": 15},
            {"destino": "EMBARQUE", "cantidad": 50},
        ]})
        self.assertEqual(ok.status_code, 200, ok.content)

    def test_lo_surtido_no_pide_existencia(self):
        """Lo que almacén ya surtió salió de ALM-00 con su TR y no pide existencia otra vez.
        M 50 ya va surtida a EMBARQUE; con 30 piezas en ALM-00 se sube a 80, no a 81."""
        m, _, _ = self._tallas()
        self._picking_surtido(m, 50, "EMBARQUE")
        Pedido.objects.filter(pk=self.pedido.pk).update(
            programacion_conf={"programaciones": [{"destino": "EMBARQUE", "cantidad": 50}]}
        )
        self._con_existencia(30)
        self.assertEqual(
            [(r["talla"], r["surtido"], r["stock_disponible"], r["faltante"])
             for r in self._get(self.admin_mesa).json()["renglones"]],
            [("M", 50, 30, 0), ("L", 0, 30, 0), ("M", 0, 0, 40)],
        )

        resp = self._patch(self.admin_mesa, {"programaciones": [{"destino": "EMBARQUE", "cantidad": 81}]})
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("EMBARQUE: programas 31 pzs por surtir y solo hay existencia para 30",
                      resp.json()["programaciones"])
        ok = self._patch(self.admin_mesa, {"programaciones": [{"destino": "EMBARQUE", "cantidad": 80}]})
        self.assertEqual(ok.status_code, 200, ok.content)

    def test_lo_surtido_sin_destino_cuenta_contra_el_total(self):
        """Un picking viejo sin destino ya sacó piezas de ALM-00 y el WMS las cuenta contra
        el total programado (``validar_tope_programado``): con 10 surtidas sin destino,
        programar las 120 piezas pide existencia para 110, no para 120."""
        m, _, m2 = self._tallas()
        self._picking_surtido(m, 10, None)
        alm00 = self._con_existencia(109)

        resp = self._patch(self.admin_mesa, {"programaciones": [{"destino": "EMBARQUE", "cantidad": 120}]})
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("EMBARQUE: programas 110 pzs por surtir y solo hay existencia para 109",
                      resp.json()["programaciones"])
        self.assertEqual(
            [(e["pedido_detalle_talla_id"], e["requerido"], e["disponible"], e["faltante"])
             for e in resp.json()["existencias"]],
            [(m2.pk, 40, 39, 1)],
        )

        Existencia.objects.filter(almacen=alm00, producto=self.producto).update(cantidad=110)
        ok = self._patch(self.admin_mesa, {"programaciones": [{"destino": "EMBARQUE", "cantidad": 120}]})
        self.assertEqual(ok.status_code, 200, ok.content)

    def test_validar_existencia_no_agrega_consultas_por_talla(self):
        self._con_existencia(240)

        def consultas():
            Pedido.objects.filter(pk=self.pedido.pk).update(programacion_conf={})
            with CaptureQueriesContext(connection) as ctx:
                resp = self._patch(self.mesa_no_admin, {"programaciones": [{"destino": "EMBARQUE", "cantidad": 10}]})
            self.assertEqual(resp.status_code, 200, resp.content)
            return len(ctx)

        consultas()  # calienta lo que se resuelve una sola vez (permiso de mesa de control)
        antes = consultas()
        det = PedidoDetalle.objects.create(pedido=self.pedido, producto=self.producto)
        for talla in (self.talla_m, self.talla_l):
            PedidoDetalleTalla.objects.create(pedido_detalle=det, talla=talla, cantidad=5)
        self.assertEqual(consultas(), antes)


class PedidoVincularSkuMuestraTests(TestCase):
    """``POST /pedidos/{id}/vincular-sku-muestra/``: copia el SKU de
    producción de una muestra a la talla del pedido y, si hay cotización de
    origen, a su talla espejo."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme2", razon_social="ACME2 SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY2", nombre="Matriz")
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.cliente = Cliente.objects.create(
            empresa=cls.empresa, nombre="Cliente", razon_social="Cliente SA"
        )
        cls.talla = Talla.objects.create(nombre="M")
        cls.color = Color.objects.create(nombre="Azul", codigo="AZL", codigo_hex="#00F")
        cls.mesa = Usuario.objects.create(
            username="mesa2", email="mesa2@acme2.test",
            empresa=cls.empresa, sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.vendedor = Usuario.objects.create(
            username="vend2", email="vend2@acme2.test",
            empresa=cls.empresa, sucursal_default=cls.sucursal,
        )

        cls.cotizacion = Cotizacion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, cliente=cls.cliente,
            moneda=cls.moneda, vendedor=cls.vendedor,
        )
        cot_det = CotizacionDetalle.objects.create(
            cotizacion=cls.cotizacion, producto_nombre_externo="Gorra muestra", color=cls.color,
        )
        cls.cot_talla = CotizacionDetalleTalla.objects.create(
            cotizacion_detalle=cot_det, talla=cls.talla, cantidad=5,
        )

        cls.pedido = Pedido.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, cliente=cls.cliente,
            cotizacion=cls.cotizacion, moneda=cls.moneda, folio="P-900001",
            persona_pagos="Pagos", correo_facturas="pagos@acme2.test",
            telefono_pagos="8100000000", forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        ped_det = PedidoDetalle.objects.create(
            pedido=cls.pedido, producto_nombre_externo="Gorra muestra", color=cls.color,
        )
        cls.ped_talla = PedidoDetalleTalla.objects.create(
            pedido_detalle=ped_det, talla=cls.talla, cantidad=5,
        )

        cls.variante = VarianteProductoProduccion.objects.create(
            empresa=cls.empresa, pedido_detalle=ped_det, talla=cls.talla,
            color=cls.color, nombre="Gorra muestra", sku="MP1-AZL-M",
        )

    def _url(self, pedido=None):
        return f"{PEDIDOS_URL}{(pedido or self.pedido).pk}/vincular-sku-muestra/"

    def _post(self, user, talla_id=None):
        client = APIClient()
        client.force_authenticate(user=user)
        return client.post(
            self._url(), {"pedido_detalle_talla_id": talla_id or self.ped_talla.pk}, format="json"
        )

    def test_copia_sku_al_pedido_y_a_la_cotizacion_sin_tocar_muestra(self):
        resp = self._post(self.mesa)
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual(resp.json()["sku_muestra"], "MP1-AZL-M")

        self.ped_talla.refresh_from_db()
        self.assertEqual(self.ped_talla.sku_muestra, "MP1-AZL-M")
        self.assertEqual(self.ped_talla.pedido_detalle.producto_nombre_externo, "Gorra muestra")

        self.cot_talla.refresh_from_db()
        self.assertEqual(self.cot_talla.sku_muestra, "MP1-AZL-M")

    def test_sin_variante_generada_responde_400(self):
        PedidoDetalleTalla.objects.filter(pk=self.ped_talla.pk).update(sku_muestra=None)
        self.variante.delete()
        resp = self._post(self.mesa)
        self.assertEqual(resp.status_code, 400, resp.json())

    def test_requiere_mesa_control(self):
        resp = self._post(self.vendedor)
        self.assertEqual(resp.status_code, 400, resp.json())
        self.assertIn("permiso", resp.json())

    def test_talla_de_otro_pedido_responde_400(self):
        otro_pedido = Pedido.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente,
            moneda=self.moneda, folio="P-900002",
            persona_pagos="Pagos", correo_facturas="pagos@acme2.test",
            telefono_pagos="8100000000", forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        resp = self.client_post_otro(otro_pedido)
        self.assertEqual(resp.status_code, 400, resp.json())

    def test_cotizacion_sin_color_tambien_recibe_el_sku(self):
        # #436: la muestra se cotiza sin color; el color lo asigna producción en el pedido.
        CotizacionDetalle.objects.filter(pk=self.cot_talla.cotizacion_detalle_id).update(color=None)
        resp = self._post(self.mesa)
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertTrue(resp.json()["cotizacion_actualizada"])
        self.cot_talla.refresh_from_db()
        self.assertEqual(self.cot_talla.sku_muestra, "MP1-AZL-M")

    def test_avisa_si_no_hubo_linea_en_la_cotizacion(self):
        CotizacionDetalleTalla.objects.filter(pk=self.cot_talla.pk).delete()
        resp = self._post(self.mesa)
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertFalse(resp.json()["cotizacion_actualizada"])

    def test_id_no_numerico_responde_400(self):
        for valor in ("abc", [1, 2]):
            resp = self._post(self.mesa, talla_id=valor)
            self.assertEqual(resp.status_code, 400, resp.json())

    def test_pedido_cancelado_responde_400(self):
        Pedido.objects.filter(pk=self.pedido.pk).update(estatus=Pedido.ESTATUS_CANCELADO)
        resp = self._post(self.mesa)
        self.assertEqual(resp.status_code, 400, resp.json())
        self.ped_talla.refresh_from_db()
        self.assertIsNone(self.ped_talla.sku_muestra)

    def test_linea_que_ya_no_es_muestra_responde_400(self):
        PedidoDetalle.objects.filter(pk=self.ped_talla.pedido_detalle_id).update(producto_nombre_externo=None)
        resp = self._post(self.mesa)
        self.assertEqual(resp.status_code, 400, resp.json())

    def client_post_otro(self, otro_pedido):
        client = APIClient()
        client.force_authenticate(user=self.mesa)
        return client.post(
            self._url(otro_pedido), {"pedido_detalle_talla_id": self.ped_talla.pk}, format="json"
        )


class PedidoDetalleSkuProduccionTests(TestCase):
    """``sku_produccion`` de cada talla en ``GET /pedidos/{id}/``.

    Es el ``sku`` de la ``VarianteProductoProduccion`` activa de esa
    (línea, talla) -- el mismo que copiaría ``vincular-sku-muestra`` -- y
    ``None`` si la línea no es muestra, no hay variante activa o no tiene SKU.
    """

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme3", razon_social="ACME3 SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY3", nombre="Matriz")
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.cliente = Cliente.objects.create(
            empresa=cls.empresa, nombre="Cliente", razon_social="Cliente SA"
        )
        cls.talla_m = Talla.objects.create(nombre="M")
        cls.talla_l = Talla.objects.create(nombre="L")
        cls.color = Color.objects.create(nombre="Azul", codigo="AZL", codigo_hex="#00F")
        cls.admin = Usuario.objects.create(
            username="mesa3", email="mesa3@acme3.test",
            empresa=cls.empresa, sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.pedido = Pedido.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, cliente=cls.cliente,
            moneda=cls.moneda, folio="P-900101",
            persona_pagos="Pagos", correo_facturas="pagos@acme3.test",
            telefono_pagos="8100000000", forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        SerieFolio.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, tipo_documento="PEDIDO", serie="P"
        )

    def _linea(self, nombre="Gorra muestra", tallas=None):
        detalle = PedidoDetalle.objects.create(
            pedido=self.pedido, producto_nombre_externo=nombre, color=self.color
        )
        for talla in tallas or (self.talla_m,):
            PedidoDetalleTalla.objects.create(pedido_detalle=detalle, talla=talla, cantidad=5)
        return detalle

    def _variante(self, detalle, talla=None, **campos):
        talla = talla or self.talla_m
        campos.setdefault("sku", f"MP{detalle.pk}-AZL-{talla.nombre}")
        return VarianteProductoProduccion.objects.create(
            empresa=self.empresa, pedido_detalle=detalle, talla=talla,
            color=self.color, nombre="Gorra muestra", **campos,
        )

    def _get(self):
        client = APIClient()
        client.force_authenticate(user=self.admin)
        resp = client.get(f"{PEDIDOS_URL}{self.pedido.pk}/")
        self.assertEqual(resp.status_code, 200)
        return resp

    def _skus(self, detalle):
        """``{talla_nombre: sku_produccion}`` de la línea en el detalle del pedido."""
        linea = next(d for d in self._get().json()["detalles"] if d["id"] == detalle.pk)
        for talla in linea["tallas"]:
            self.assertIn("sku_produccion", talla)
        return {talla["talla_nombre"]: talla["sku_produccion"] for talla in linea["tallas"]}

    def test_muestra_con_variante_activa(self):
        detalle = self._linea()
        variante = self._variante(detalle)
        self.assertEqual(self._skus(detalle), {"M": variante.sku})

    def test_talla_sin_variante_es_none(self):
        detalle = self._linea(tallas=(self.talla_m, self.talla_l))
        variante = self._variante(detalle, self.talla_m)
        self.assertEqual(self._skus(detalle), {"M": variante.sku, "L": None})

    def test_variante_inactiva_es_none(self):
        detalle = self._linea()
        self._variante(detalle, activo=False)
        self.assertEqual(self._skus(detalle), {"M": None})

    def test_variante_sin_sku_es_none(self):
        for sku in ("", None):
            with self.subTest(sku=sku):
                detalle = self._linea()
                self._variante(detalle, sku=sku)
                self.assertEqual(self._skus(detalle), {"M": None})

    def test_linea_que_no_es_muestra_es_none_aunque_tenga_variante(self):
        for nombre in (None, ""):
            with self.subTest(nombre=nombre):
                detalle = self._linea(nombre=nombre)
                self._variante(detalle)
                self.assertEqual(self._skus(detalle), {"M": None})

    def test_nombre_externo_de_solo_espacios_cuenta_como_muestra(self):
        """Mismo criterio que producción (``_detalles_especiales_qs``): esa
        línea aparece en ``pedidos-especiales`` y puede recibir SKU."""
        detalle = self._linea(nombre="   ")
        variante = self._variante(detalle)
        self.assertEqual(self._skus(detalle), {"M": variante.sku})

    def test_queries_constantes_sin_importar_lineas_ni_tallas(self):
        self._variante(self._linea())
        with CaptureQueriesContext(connection) as chico:
            self._get()
        for _ in range(4):
            detalle = self._linea(tallas=(self.talla_m, self.talla_l))
            self._variante(detalle, self.talla_m)
            self._variante(detalle, self.talla_l)
        with CaptureQueriesContext(connection) as grande:
            self._get()
        self.assertEqual(len(chico), len(grande))

    # --- respuestas que no pasan por el prefetch del viewset ------------------

    def _client(self):
        client = APIClient()
        client.force_authenticate(user=self.admin)
        return client

    def _patch(self):
        """PATCH del pedido -> (respuesta, nº de consultas sobre las variantes)."""
        with CaptureQueriesContext(connection) as ctx:
            resp = self._client().patch(
                f"{PEDIDOS_URL}{self.pedido.pk}/", {"observaciones": "x"}, format="json"
            )
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp, sum("variantes_producto_produccion" in q["sql"] for q in ctx)

    def test_patch_responde_sku_sin_consultas_por_linea(self):
        """DRF vacía el prefetch tras guardar: el PATCH responde con una sola
        consulta de variantes para todo el pedido, no una por línea."""
        self._variante(self._linea())
        _, chico = self._patch()
        esperado = {}
        for _ in range(4):
            detalle = self._linea(tallas=(self.talla_m, self.talla_l))
            variante = self._variante(detalle, self.talla_m)
            esperado[detalle.pk] = {"M": variante.sku, "L": None}
        resp, grande = self._patch()
        self.assertEqual(chico, grande)
        lineas = {d["id"]: d for d in resp.json()["detalles"]}
        for detalle_id, skus in esperado.items():
            self.assertEqual(
                {t["talla_nombre"]: t["sku_produccion"] for t in lineas[detalle_id]["tallas"]},
                skus,
            )

    def test_alta_de_pedido_responde_sin_renglones(self):
        """El alta no escribe renglones (``detalles`` es de sólo lectura): no
        hay talla que lleve el campo, y tampoco debe tronar sin prefetch."""
        resp = self._client().post(
            PEDIDOS_URL,
            {
                "sucursal": self.sucursal.pk, "cliente": self.cliente.pk, "moneda": self.moneda.pk,
                "persona_pagos": "Pagos", "correo_facturas": "pagos@acme3.test",
                "telefono_pagos": "8100000000", "forma_pago": "03", "metodo_pago": "PUE",
                "uso_cfdi": "G03",
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(resp.json()["detalles"], [])

    def test_autorizar_cotizacion_responde_sku_produccion_none(self):
        """El pedido recién creado aún no pasó por producción: el campo viaja en ``null``."""
        cotizacion = Cotizacion.objects.create(
            empresa=self.empresa, vendedor=self.admin, sucursal=self.sucursal,
            cliente=self.cliente, moneda=self.moneda, estatus=2,
            persona_pagos="Pagos", correo_facturas="pagos@acme3.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        cot_det = CotizacionDetalle.objects.create(
            cotizacion=cotizacion, producto_nombre_externo="Gorra muestra", color=self.color,
        )
        CotizacionDetalleTalla.objects.create(cotizacion_detalle=cot_det, talla=self.talla_m, cantidad=5)
        resp = self._client().post(f"{COTIZACIONES_URL}{cotizacion.pk}/autorizar/")
        self.assertEqual(resp.status_code, 201, resp.content)
        tallas = resp.json()["pedido"]["detalles"][0]["tallas"]
        self.assertEqual([t["sku_produccion"] for t in tallas], [None])

    def test_sin_prefetch_una_consulta_para_todo_el_pedido(self):
        from ventas.services.sku_produccion_service import (
            cargar_variantes_produccion,
            skus_produccion_por_talla,
        )

        esperado = {}
        for _ in range(3):
            detalle = self._linea(tallas=(self.talla_m, self.talla_l))
            esperado[detalle.pk] = {self.talla_m.pk: self._variante(detalle, self.talla_m).sku}
        detalles = list(PedidoDetalle.objects.filter(pedido=self.pedido))
        with self.assertNumQueries(1):
            cargar_variantes_produccion(detalles)
        with self.assertNumQueries(0):
            self.assertEqual({d.pk: skus_produccion_por_talla(d) for d in detalles}, esperado)

    def test_sin_prefetch_una_linea_suelta_hace_una_consulta(self):
        from ventas.services.sku_produccion_service import skus_produccion_por_talla

        detalle = self._linea(tallas=(self.talla_m, self.talla_l))
        variante = self._variante(detalle, self.talla_l)
        detalle = PedidoDetalle.objects.get(pk=detalle.pk)
        with self.assertNumQueries(1):
            self.assertEqual(skus_produccion_por_talla(detalle), {self.talla_l.pk: variante.sku})

    def test_serializer_de_talla_sin_contexto_resuelve_el_sku(self):
        """Usado fuera de ``get_tallas`` (sin la llave de contexto) no devuelve
        un ``None`` indistinguible de "no hay SKU"."""
        from ventas.api.serializers import PedidoDetalleTallaReadSerializer

        detalle = self._linea(tallas=(self.talla_m, self.talla_l))
        variante = self._variante(detalle, self.talla_m)
        tallas = PedidoDetalleTalla.objects.filter(pedido_detalle=detalle).order_by("id")
        data = PedidoDetalleTallaReadSerializer(tallas, many=True).data
        self.assertEqual([t["sku_produccion"] for t in data], [variante.sku, None])


class PedidoDestinosAplicablesTests(TestCase):
    """``destinos_aplicables`` (detalle) + su validación en ``programar``.

    Un pedido sólo debería poder programarse hacia un servicio que
    realmente lleva (BORDADO/REFLEJANTE/CORTE_MANGA); EMBARQUE/APARTADO son
    logística genérica y siempre aplican.
    """

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme-da", razon_social="ACME DA SA")
        cls.sucursal = Sucursal.objects.create(
            empresa=cls.empresa, codigo="MTY", nombre="Matriz"
        )
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente ACME")
        cls.talla = Talla.objects.create(nombre="M")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera")
        cls.admin_mesa = Usuario.objects.create(
            username="mesa_admin_da",
            email="mesa_admin_da@acme.test",
            empresa=cls.empresa,
            sucursal_default=cls.sucursal,
            is_admin_empresa=True,
        )

        def _pedido(folio):
            # Confirmado: ``programar`` exige pedido confirmado y no cancelado (EC-750).
            return Pedido.objects.create(
                empresa=cls.empresa,
                sucursal=cls.sucursal,
                cliente=cls.cliente,
                moneda=cls.moneda,
                estatus=3,
                fecha_confirmacion=timezone.now(),
                folio=folio,
                persona_pagos="Pagos",
                correo_facturas="pagos@acme.test",
                telefono_pagos="8112345678",
                forma_pago="03",
                metodo_pago="PUE",
                uso_cfdi="G03",
            )

        # Sólo lleva corte de manga.
        cls.pedido_corte = _pedido("P-CM-001")
        det = PedidoDetalle.objects.create(pedido=cls.pedido_corte, producto=cls.producto)
        PedidoDetalleTalla.objects.create(
            pedido_detalle=det, talla=cls.talla, cantidad=10, lleva_corte_manga=True
        )

        # No lleva ningún servicio especial.
        cls.pedido_generico = _pedido("P-GEN-001")
        det_gen = PedidoDetalle.objects.create(pedido=cls.pedido_generico, producto=cls.producto)
        PedidoDetalleTalla.objects.create(pedido_detalle=det_gen, talla=cls.talla, cantidad=10)

        # Programar exige existencia en ALM-00. Programar no reserva, así que las 10
        # piezas alcanzan para validar cualquiera de los dos pedidos.
        alm00 = Almacen.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, codigo="ALM-00",
                                       nombre="PRODUCTO TERMINADO", tipo_almacen=TipoAlmacen.PRODUCTO_TERMINADO)
        Existencia.objects.create(producto=cls.producto, almacen=alm00, cantidad=10)

    def _patch(self, pedido, payload):
        client = APIClient()
        client.force_authenticate(user=self.admin_mesa)
        return client.patch(pedido_programar_url(pedido.pk), payload, format="json")

    def _detalle(self, pedido):
        client = APIClient()
        client.force_authenticate(user=self.admin_mesa)
        return client.get(f"{PEDIDOS_URL}{pedido.pk}/")

    def test_detalle_expone_solo_los_destinos_que_lleva_mas_logistica(self):
        body = self._detalle(self.pedido_corte).json()
        self.assertEqual(set(body["destinos_aplicables"]), {"CORTE_MANGA", "EMBARQUE", "APARTADO"})

    def test_pedido_sin_servicios_especiales_solo_ofrece_logistica(self):
        body = self._detalle(self.pedido_generico).json()
        self.assertEqual(set(body["destinos_aplicables"]), {"EMBARQUE", "APARTADO"})

    def test_programar_el_servicio_que_si_lleva_funciona(self):
        response = self._patch(
            self.pedido_corte, {"programaciones": [{"destino": "CORTE_MANGA", "cantidad": 5}]}
        )
        self.assertEqual(response.status_code, 200, response.json())

    def test_programar_logistica_siempre_funciona_aunque_no_tenga_ese_servicio(self):
        response = self._patch(
            self.pedido_generico, {"programaciones": [{"destino": "EMBARQUE", "cantidad": 10}]}
        )
        self.assertEqual(response.status_code, 200, response.json())

    def test_programar_un_servicio_que_no_lleva_se_rechaza(self):
        response = self._patch(
            self.pedido_corte, {"programaciones": [{"destino": "BORDADO", "cantidad": 5}]}
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("BORDADO", response.json()["programaciones"])
        self.pedido_corte.refresh_from_db()
        self.assertEqual(self.pedido_corte.programacion_conf, {})

    def test_mezcla_de_aplicable_y_no_aplicable_rechaza_todo(self):
        response = self._patch(
            self.pedido_corte,
            {
                "programaciones": [
                    {"destino": "CORTE_MANGA", "cantidad": 5},
                    {"destino": "REFLEJANTE", "cantidad": 5},
                ]
            },
        )
        self.assertEqual(response.status_code, 400)
        self.pedido_corte.refresh_from_db()
        self.assertEqual(self.pedido_corte.programacion_conf, {})


class PedidoMovimientoInventarioVarianteTests(TestCase):
    """El movimiento formal del pedido conserva la variante de cada existencia.

    Se recorre la misma cadena que ``autorizar`` (descuento) y
    ``aceptar-cambios`` (reintegro): ``_discount_existencias_pedido`` /
    ``_restore_existencias_pedido`` mueven el stock, y
    ``_registrar_movimiento_inventario_pedido`` crea el detalle.
    """

    @classmethod
    def setUpTestData(cls):
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.empresa = Empresa.objects.create(codigo="acme-pv", razon_social="acme-pv SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="APV", nombre="acme-pv")
        cls.almacen = Almacen.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, codigo="ALM", nombre="Almacen",
            permite_salida=True,  # la venta solo descuenta de almacenes con salida (#421)
        )
        cls.ub1 = Ubicacion.objects.create(almacen=cls.almacen, pasillo="1")
        cls.ub2 = Ubicacion.objects.create(almacen=cls.almacen, pasillo="2")
        cls.usuario = Usuario.objects.create(
            username="u@acme-pv.test", email="u@acme-pv.test", empresa=cls.empresa,
        )
        cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente")
        cls.pedido = Pedido.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, cliente=cliente, moneda=cls.moneda,
            folio="PED-PV", persona_pagos="Pagos", correo_facturas="u@acme-pv.test",
            telefono_pagos="8100000000", forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        color = Color.objects.create(nombre="Negro", codigo="NEG", codigo_hex="#000000")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera")
        cls.variante = ProductoVariante.objects.create(
            producto=cls.producto, empresa=cls.empresa, color=color, sku="PLA-NEG", precio_base="1",
        )
        cls.producto_sin_tallas = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Gorra")

    def setUp(self):
        # Dos existencias de la misma variante: un renglón del plan consume de
        # ambas y debe generar un detalle POR existencia, cada uno con su variante.
        self.ex_var_1 = Existencia.objects.create(
            producto=self.producto, producto_variante=self.variante, almacen=self.almacen,
            ubicacion=self.ub1, cantidad=Decimal("3"),
        )
        self.ex_var_2 = Existencia.objects.create(
            producto=self.producto, producto_variante=self.variante, almacen=self.almacen,
            ubicacion=self.ub2, cantidad=Decimal("2"),
        )
        self.ex_sin_var = Existencia.objects.create(
            producto=self.producto_sin_tallas, almacen=self.almacen, cantidad=Decimal("10"),
        )

    def _detalles(self, movimiento):
        return {
            (d.producto_id, d.ubicacion_origen_id): d
            for d in MovimientoInventarioDetalle.objects.filter(movimiento_inventario=movimiento)
        }

    def test_descuento_y_reintegro_guardan_la_variante_de_cada_existencia(self):
        view = CotizacionViewSet()
        plan = [
            {"producto": self.producto, "producto_id": self.producto.pk,
             "producto_variante_id": self.variante.pk, "cantidad": Decimal("4")},
            {"producto": self.producto_sin_tallas, "producto_id": self.producto_sin_tallas.pk,
             "producto_variante_id": None, "cantidad": Decimal("6")},
        ]

        # --- descuento (autorizar) ---
        consumos = view._discount_existencias_pedido(plan=plan, empresa=self.empresa, sucursal=self.sucursal)
        salida = view._registrar_movimiento_inventario_pedido(
            pedido=self.pedido, user=self.usuario, items=consumos,
            tipo_movimiento=TipoMovimiento.SALIDA, observaciones="descuento",
        )
        view._registrar_auditoria_inventario_pedido(
            pedido=self.pedido, user=self.usuario, items=consumos, accion="SALIDA",
        )
        detalles = self._detalles(salida)
        self.assertEqual(len(detalles), 3)  # granularidad: uno por existencia
        for ubicacion_id, cantidad in ((self.ub1.pk, "3"), (self.ub2.pk, "1")):
            d = detalles[(self.producto.pk, ubicacion_id)]
            self.assertEqual(d.producto_variante_id, self.variante.pk)
            self.assertEqual(d.cantidad, Decimal(cantidad))
            self.assertIsNone(d.ubicacion_destino_id)
        d_sin = detalles[(self.producto_sin_tallas.pk, None)]
        self.assertIsNone(d_sin.producto_variante_id)
        self.assertEqual(d_sin.cantidad, Decimal("6"))
        for ex, esperado in ((self.ex_var_1, "0"), (self.ex_var_2, "1"), (self.ex_sin_var, "4")):
            ex.refresh_from_db()
            self.assertEqual(ex.cantidad, Decimal(esperado))

        # --- reintegro (aceptar-cambios) ---
        entradas = view._restore_existencias_pedido(
            pedido=self.pedido,
            plan=[{"producto": self.producto, "producto_id": self.producto.pk,
                   "producto_variante_id": self.variante.pk, "cantidad": Decimal("2")}],
        )
        entrada = view._registrar_movimiento_inventario_pedido(
            pedido=self.pedido, user=self.usuario, items=entradas,
            tipo_movimiento=TipoMovimiento.ENTRADA, observaciones="reintegro",
        )
        detalle_entrada = MovimientoInventarioDetalle.objects.get(movimiento_inventario=entrada)
        self.assertEqual(detalle_entrada.producto_variante_id, self.variante.pk)
        self.assertEqual(detalle_entrada.cantidad, Decimal("2"))
        # Una ENTRADA guarda la ubicación en destino, como las demás entradas (EC-590).
        self.assertEqual(detalle_entrada.ubicacion_destino_id, self.ub1.pk)
        self.assertIsNone(detalle_entrada.ubicacion_origen_id)
        self.ex_var_1.refresh_from_db()
        self.assertEqual(self.ex_var_1.cantidad, Decimal("2"))


class ServicioExtraCantidadCopiaTests(TestCase):
    """``cantidad`` de los servicios extra sobrevive a cada copia cotización <-> pedido.

    Caso real: cotización 108 -> pedido 237 perdió ``cantidad`` (4/15/15 -> 1)
    en ``autorizar`` mientras ``gran_total`` se copiaba íntegro, así que el
    pedido ya no cuadraba con sus propios renglones.
    """

    SERVICIOS = (("Flete", "350.00", 1), ("Bordado", "500.00", 4), ("Etiqueta", "20.00", 15), ("Bolsa", "60.00", 15))

    @classmethod
    def setUpTestData(cls):
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.empresa = Empresa.objects.create(codigo="acme-se", razon_social="acme-se SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="ASE", nombre="acme-se")
        SerieFolio.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, tipo_documento="PEDIDO", serie="P")
        cls.admin = Usuario.objects.create(
            username="admin@acme-se.test", email="admin@acme-se.test",
            empresa=cls.empresa, is_admin_empresa=True,
        )
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente")

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(user=self.admin)
        # 350*1 + 500*4 + 20*15 + 60*15 = 3,550; sin renglones -> gran_total = 3,550 * 1.16
        self.cotizacion = Cotizacion.objects.create(
            empresa=self.empresa, vendedor=self.admin, sucursal=self.sucursal,
            cliente=self.cliente, moneda=self.moneda, estatus=2,
            persona_pagos="Pagos", correo_facturas="pagos@acme-se.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
            subtotal="0.00", gran_total="4118.00",
        )
        for nombre, monto, cantidad in self.SERVICIOS:
            CotizacionServicioExtra.objects.create(
                cotizacion=self.cotizacion, nombre=nombre, monto=monto, cantidad=cantidad,
            )

    def _cantidades(self, qs):
        return [(s.nombre, s.cantidad) for s in qs.order_by("id")]

    def _esperadas(self):
        return [(nombre, cantidad) for nombre, _, cantidad in self.SERVICIOS]

    def _autorizar(self):
        resp = self.client.post(f"/api/v1/ventas/cotizaciones/{self.cotizacion.pk}/autorizar/")
        self.assertEqual(resp.status_code, 201, resp.content)
        return Pedido.objects.get(pk=resp.data["pedido"]["id"])

    def test_autorizar_conserva_cantidad_y_cuadra_con_gran_total(self):
        pedido = self._autorizar()
        servicios = PedidoServicioExtra.objects.filter(pedido=pedido)
        self.assertEqual(self._cantidades(servicios), self._esperadas())
        suma = sum(s.monto * s.cantidad for s in servicios)
        self.assertEqual(suma, Decimal("3550.00"))
        self.assertEqual((pedido.subtotal + suma) * Decimal("1.16"), pedido.gran_total)

    def test_aceptar_cambios_conserva_cantidad(self):
        pedido = self._autorizar()
        Cotizacion.objects.filter(pk=self.cotizacion.pk).update(estatus=5)
        CotizacionServicioExtra.objects.filter(cotizacion=self.cotizacion, nombre="Bordado").update(cantidad=7)

        resp = self.client.post(f"/api/v1/ventas/cotizaciones/{self.cotizacion.pk}/aceptar-cambios/")
        self.assertEqual(resp.status_code, 200, resp.content)
        n = Notificacion.objects.get(tipo="cotizacion_cambios_aceptados")
        self.assertEqual(n.usuario_id, self.cotizacion.vendedor_id)
        self.assertEqual(n.data, {"cotizacion_id": self.cotizacion.pk, "pedido_id": pedido.pk})
        esperadas = [(n, 7 if n == "Bordado" else c) for n, c in self._esperadas()]
        self.assertEqual(self._cantidades(PedidoServicioExtra.objects.filter(pedido=pedido)), esperadas)

    def test_aceptar_cambios_conserva_claves_sat(self):
        # EC-791: la cotización no guarda claves SAT; se conservan las del pedido.
        from nucleo.models import SatClaveProdServ, SatClaveUnidad

        prodserv = SatClaveProdServ.objects.create(codigo="80141600", descripcion="Ventas")
        unidad = SatClaveUnidad.objects.create(codigo="E48", descripcion="Servicio")
        pedido = self._autorizar()
        PedidoServicioExtra.objects.filter(pedido=pedido).update(sat_prodserv=prodserv, sat_unidad=unidad)
        Cotizacion.objects.filter(pk=self.cotizacion.pk).update(estatus=5)

        resp = self.client.post(f"/api/v1/ventas/cotizaciones/{self.cotizacion.pk}/aceptar-cambios/")
        self.assertEqual(resp.status_code, 200, resp.content)
        claves = PedidoServicioExtra.objects.filter(pedido=pedido).values_list("sat_prodserv_id", "sat_unidad_id")
        self.assertEqual(set(claves), {(prodserv.pk, unidad.pk)})

    def test_snapshot_aprobado_guarda_cantidad(self):
        # ``rechazar-cambios`` reconstruye los servicios desde este snapshot.
        self._autorizar()
        self.cotizacion.refresh_from_db()
        self.assertEqual(
            [(s["nombre"], s["cantidad"]) for s in self.cotizacion.aprobado_snapshot["servicios_extras"]],
            self._esperadas(),
        )

    def test_snapshot_no_anida_el_anterior(self):
        """EC-801: re-autorizar no guarda el snapshot previo dentro del nuevo."""
        self._autorizar()
        Cotizacion.objects.filter(pk=self.cotizacion.pk).update(estatus=5)
        resp = self.client.post(f"/api/v1/ventas/cotizaciones/{self.cotizacion.pk}/aceptar-cambios/")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.cotizacion.refresh_from_db()
        self.assertNotIn("aprobado_snapshot", self.cotizacion.aprobado_snapshot["cotizacion"])

    def test_recomprar_conserva_cantidad(self):
        pedido = self._autorizar()
        resp = self.client.post(f"{PEDIDOS_URL}{pedido.pk}/recomprar/")
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(
            [(s["nombre"], s["cantidad"]) for s in resp.data["servicios_extras"]], self._esperadas()
        )
        nueva = Cotizacion.objects.get(pk=resp.data["cotizacion"]["id"])
        self.assertEqual(
            self._cantidades(CotizacionServicioExtra.objects.filter(cotizacion=nueva)), self._esperadas()
        )


class RechazarCambiosCotizacionTests(TestCase):
    """#267: ``rechazar-cambios`` tronaba 500 al restaurar el snapshot.

    ``setattr(cotizacion, "moneda", 7)`` (el id crudo que guarda el snapshot)
    lo rechaza el descriptor de FK de Django con ``ValueError`` en cuanto una
    sola FK del encabezado no es nula — o sea, casi siempre. Además se perdía
    ``producto_nombre_externo`` en los renglones de muestra al recrearlos.
    """

    @classmethod
    def setUpTestData(cls):
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.moneda_otra = Moneda.objects.create(codigo_iso="USD", nombre="Dólar")
        cls.empresa = Empresa.objects.create(codigo="acme-rc", razon_social="acme-rc SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="ARC", nombre="acme-rc")
        cls.admin = Usuario.objects.create(
            username="admin@acme-rc.test", email="admin@acme-rc.test",
            empresa=cls.empresa, is_admin_empresa=True,
        )
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera")
        # ``autorizar`` exige una Serie/Folio activa de PEDIDO en la sucursal.
        SerieFolio.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, tipo_documento="PEDIDO", serie="P"
        )

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(user=self.admin)
        # Encabezado con TODAS las FK que rechazar-cambios restaura no nulas
        # (vendedor, sucursal, cliente, moneda): es justo la condición que
        # hacía tronar el setattr original.
        self.cotizacion = Cotizacion.objects.create(
            empresa=self.empresa, vendedor=self.admin, sucursal=self.sucursal,
            cliente=self.cliente, moneda=self.moneda, estatus=2,
            persona_pagos="Pagos", correo_facturas="pagos@acme-rc.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
            subtotal="50.00", gran_total="58.00",
        )
        CotizacionDetalle.objects.create(
            cotizacion=self.cotizacion, producto=self.producto,
            precio_unitario="50.00", subtotal_linea="50.00",
        )
        # Renglón de muestra: sin producto de catálogo, solo el nombre libre.
        self.muestra = CotizacionDetalle.objects.create(
            cotizacion=self.cotizacion, producto=None,
            producto_nombre_externo="Playera muestra cliente",
            precio_unitario="0.00", subtotal_linea="0.00",
        )

    def _autorizar(self):
        resp = self.client.post(f"/api/v1/ventas/cotizaciones/{self.cotizacion.pk}/autorizar/")
        self.assertEqual(resp.status_code, 201, resp.content)

    def test_autorizar_linea_sin_color_con_variantes_responde_400(self):
        color = Color.objects.create(nombre="Gris", codigo="GRI", codigo_hex="#888")
        ProductoVariante.objects.create(producto=self.producto, empresa=self.producto.empresa, color=color,
                                        talla=Talla.objects.create(nombre="XG"), sku="SKU-731", precio_base="1")
        resp = self.client.post(f"/api/v1/ventas/cotizaciones/{self.cotizacion.pk}/autorizar/")
        self.assertEqual(resp.status_code, 400, resp.content)
        # ``{"color": "texto"}``, como el resto de los errores del backend.
        self.assertEqual(resp.json(), {"color": f"Elige el color de: {self.producto.nombre}."})
        self.assertFalse(Pedido.objects.filter(cotizacion=self.cotizacion).exists())

    def test_autorizar_responde_pedido_nuevo_sin_consultar_documentos_vacios(self):
        resp = self.client.post(f"/api/v1/ventas/cotizaciones/{self.cotizacion.pk}/autorizar/")
        self.assertEqual(resp.status_code, 201, resp.content)
        pedido = resp.json()["pedido"]
        self.assertEqual([d["tipo"] for d in pedido["documentos"]], ["cotizacion"])
        self.assertEqual(pedido["folios_picking"], [])
        self.assertEqual(pedido["tracker_picking"]["total_asignado"], "0")
        # Lo mismo que daría el detalle del pedido.
        detalle = self.client.get(f"/api/v1/ventas/pedidos/{pedido['id']}/").json()
        for campo in ("documentos", "folios_picking", "tracker_picking", "destinos_aplicables"):
            self.assertEqual(pedido[campo], detalle[campo], campo)

    def test_patch_clasificar_responde_igual_que_el_detalle(self):
        self._autorizar()
        pedido = Pedido.objects.get(cotizacion=self.cotizacion)
        resp = self.client.patch(f"/api/v1/ventas/pedidos/{pedido.pk}/", {"clasificacion": "C"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        detalle = self.client.get(f"/api/v1/ventas/pedidos/{pedido.pk}/").json()
        for campo in ("documentos", "tracker_picking", "destinos_aplicables", "detalles", "clasificacion"):
            self.assertEqual(resp.json()[campo], detalle[campo], campo)

    def test_autorizar_sin_sucursal_responde_400(self):
        Cotizacion.objects.filter(pk=self.cotizacion.pk).update(sucursal=None)
        resp = self.client.post(f"/api/v1/ventas/cotizaciones/{self.cotizacion.pk}/autorizar/")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("sucursal", resp.json())
        self.assertFalse(Pedido.objects.filter(cotizacion=self.cotizacion).exists())

    def _forzar_cambios_solicitados(self, **cambios):
        # Simula que mesa de control editó la cotización ya autorizada
        # (estatus -> 5), sin pasar por la ventana real de edición — mismo
        # atajo que ``ServicioExtraCantidadCopiaTests``.
        Cotizacion.objects.filter(pk=self.cotizacion.pk).update(estatus=5, **cambios)

    def test_rechazar_cambios_no_truena_y_restaura_fks_no_nulas(self):
        self._autorizar()
        self.cotizacion.refresh_from_db()
        aprobado = {
            "moneda_id": self.cotizacion.moneda_id,
            "vendedor_id": self.cotizacion.vendedor_id,
            "sucursal_id": self.cotizacion.sucursal_id,
            "cliente_id": self.cotizacion.cliente_id,
        }
        # Precondición del bug: sin esto, el snapshot no tiene FK no nula que
        # dispare el ValueError original.
        self.assertTrue(all(v is not None for v in aprobado.values()))

        self._forzar_cambios_solicitados(moneda=self.moneda_otra)

        resp = self.client.post(f"/api/v1/ventas/cotizaciones/{self.cotizacion.pk}/rechazar-cambios/")
        self.assertEqual(resp.status_code, 200, resp.content)  # antes: 500
        n = Notificacion.objects.get(tipo="cotizacion_cambios_rechazados")
        self.assertEqual(n.usuario_id, self.cotizacion.vendedor_id)

        self.cotizacion.refresh_from_db()
        self.assertEqual(self.cotizacion.estatus, 3)
        self.assertEqual(
            {
                "moneda_id": self.cotizacion.moneda_id,
                "vendedor_id": self.cotizacion.vendedor_id,
                "sucursal_id": self.cotizacion.sucursal_id,
                "cliente_id": self.cotizacion.cliente_id,
            },
            aprobado,
        )

    def test_snapshot_con_importes_sigue_restaurando(self):
        """#1837: el snapshot sale de ``CotizacionSerializer``, que ahora trae también
        ``importe_sin_iva``; ``rechazar-cambios`` sólo restaura campos del modelo."""
        self._autorizar()
        self.cotizacion.refresh_from_db()
        snap = self.cotizacion.aprobado_snapshot["cotizacion"]
        self.assertEqual((snap["gran_total"], snap["importe_sin_iva"], snap["importe_iva"]), ("58.00", "50.00", "8.00"))
        self._forzar_cambios_solicitados(gran_total="99.00", flete="10.00")

        resp = self.client.post(f"/api/v1/ventas/cotizaciones/{self.cotizacion.pk}/rechazar-cambios/")
        self.assertEqual(resp.status_code, 200, resp.content)
        cotizacion = resp.json()["cotizacion"]
        self.assertEqual(
            (cotizacion["gran_total"], cotizacion["flete"], cotizacion["importe_sin_iva"], cotizacion["importe_iva"]),
            ("58.00", "0.00", 50.0, "8.00"),
        )
        self.cotizacion.refresh_from_db()
        self.assertEqual((self.cotizacion.estatus, str(self.cotizacion.gran_total)), (3, "58.00"))

    def test_rechazar_cambios_conserva_producto_nombre_externo_en_muestras(self):
        self._autorizar()
        self._forzar_cambios_solicitados()

        resp = self.client.post(f"/api/v1/ventas/cotizaciones/{self.cotizacion.pk}/rechazar-cambios/")
        self.assertEqual(resp.status_code, 200, resp.content)

        # Los renglones viejos se borran y se recrean: el pk cambia, el
        # contenido no debería perderse.
        muestra = CotizacionDetalle.objects.get(cotizacion=self.cotizacion, producto__isnull=True)
        self.assertNotEqual(muestra.pk, self.muestra.pk)
        self.assertEqual(muestra.producto_nombre_externo, "Playera muestra cliente")

    def test_rechazar_cambios_restaura_categoria_producto(self):
        cat = CategoriaProducto.objects.create(empresa=self.empresa, nombre="Chamarras")
        CotizacionDetalle.objects.filter(pk=self.muestra.pk).update(categoria_producto=cat)
        self._autorizar()
        CotizacionDetalle.objects.filter(cotizacion=self.cotizacion).update(categoria_producto=None)
        self._forzar_cambios_solicitados()

        resp = self.client.post(f"/api/v1/ventas/cotizaciones/{self.cotizacion.pk}/rechazar-cambios/")
        self.assertEqual(resp.status_code, 200, resp.content)

        muestra = CotizacionDetalle.objects.get(cotizacion=self.cotizacion, producto__isnull=True)
        self.assertEqual(muestra.categoria_producto_id, cat.pk)

    def test_rechazar_cambios_con_categoria_desactivada_no_truena(self):
        cat = CategoriaProducto.objects.create(empresa=self.empresa, nombre="Vieja")
        CotizacionDetalle.objects.filter(pk=self.muestra.pk).update(categoria_producto=cat)
        self._autorizar()
        self._forzar_cambios_solicitados()
        CategoriaProducto.objects.filter(pk=cat.pk).update(activo=False)

        resp = self.client.post(f"/api/v1/ventas/cotizaciones/{self.cotizacion.pk}/rechazar-cambios/")
        self.assertEqual(resp.status_code, 200, resp.content)
        muestra = CotizacionDetalle.objects.get(cotizacion=self.cotizacion, producto__isnull=True)
        self.assertIsNone(muestra.categoria_producto_id)

    def test_guardar_lineas_sin_categoria_en_la_fila_conserva_la_previa(self):
        # #427: editar-mesa-control parte del pedido, que no trae categoría.
        cat = CategoriaProducto.objects.create(empresa=self.empresa, nombre="Chamarras")
        CotizacionDetalle.objects.filter(pk=self.muestra.pk).update(categoria_producto=cat)
        fila = {"producto_nombre_externo": "Playera muestra cliente", "precio_unitario": "0.00", "tallas": []}

        _save_cotizacion_detalle(self.cotizacion, [dict(fila)], self.empresa, self.admin)
        nueva = CotizacionDetalle.objects.get(cotizacion=self.cotizacion)
        self.assertEqual(nueva.categoria_producto_id, cat.pk)

        # Con la clave explícita (aunque sea nula) manda lo que llega.
        _save_cotizacion_detalle(self.cotizacion, [{**fila, "categoria_producto": None}], self.empresa, self.admin)
        self.assertIsNone(CotizacionDetalle.objects.get(cotizacion=self.cotizacion).categoria_producto_id)


class PermisoCreditoClienteTests(TestCase):
    """#462: dias_credito y limite_credito exigen ``E-CRM-CLIENTES-CREDITO``."""

    @classmethod
    def setUpTestData(cls):
        from seguridad.models import Permiso, UsuarioPermiso

        cls.empresa = Empresa.objects.create(codigo="acme-pc", razon_social="acme-pc SA")
        cls.vendedor = Usuario.objects.create(username="v@pc.test", email="v@pc.test", empresa=cls.empresa)
        cls.finanzas = Usuario.objects.create(username="f@pc.test", email="f@pc.test", empresa=cls.empresa)
        permiso = Permiso.objects.create(clave="E-CRM-CLIENTES-CREDITO", nombre="Crédito de clientes")
        UsuarioPermiso.objects.create(usuario=cls.finanzas, permiso=permiso, tipo=UsuarioPermiso.TIPO_GRANT)
        # Alta y edición de clientes (#1896): los dos los tienen; el crédito es aparte.
        for clave in ("C-CRM-CLIENTES", "E-CRM-CLIENTES"):
            permiso = Permiso.objects.create(clave=clave, nombre=clave)
            for usuario in (cls.vendedor, cls.finanzas):
                UsuarioPermiso.objects.create(usuario=usuario, permiso=permiso, tipo=UsuarioPermiso.TIPO_GRANT)
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente")
        cls.cliente.vendedores.add(cls.vendedor, cls.finanzas)

    def _client(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def _patch(self, user, **datos):
        return self._client(user).patch(f"/api/v1/terceros/clientes/{self.cliente.pk}/", datos, format="json")

    def test_sin_permiso_no_puede_cambiar_el_credito(self):
        resp = self._patch(self.vendedor, dias_credito=30)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("dias_credito", resp.json())
        self.assertEqual(self._patch(self.vendedor, limite_credito="100.00").status_code, 400)

    def test_sin_permiso_puede_editar_lo_demas_y_reenviar_el_credito_igual(self):
        resp = self._patch(self.vendedor, nombre="Otro", dias_credito=0, limite_credito="0.00")
        self.assertEqual(resp.status_code, 200, resp.content)

    def test_sin_permiso_no_puede_dar_de_alta_con_credito(self):
        resp = self._client(self.vendedor).post(
            "/api/v1/terceros/clientes/", {"nombre": "Nuevo", "dias_credito": 90}, format="json"
        )
        self.assertEqual(resp.status_code, 400, resp.content)

    def test_con_permiso_puede_cambiarlo(self):
        resp = self._patch(self.finanzas, dias_credito=30, limite_credito="1000.00")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.cliente.refresh_from_db()
        self.assertEqual(self.cliente.dias_credito, 30)


class RangosCreditoYMontoTests(TestCase):
    """#461: ``dias_credito`` 0-365, ``limite_credito`` y ``monto_estimado`` no negativos."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme-rg", razon_social="acme-rg SA")
        cls.admin = Usuario.objects.create(
            username="a@acme-rg.test", email="a@acme-rg.test", empresa=cls.empresa, is_admin_empresa=True
        )
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente")

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(user=self.admin)

    def _patch(self, **datos):
        return self.client.patch(f"/api/v1/terceros/clientes/{self.cliente.pk}/", datos, format="json")

    def test_dias_credito_fuera_de_0_365_es_400(self):
        self.assertEqual(self._patch(dias_credito=366).status_code, 400)
        self.assertEqual(self._patch(dias_credito=5000000).status_code, 400)
        self.assertEqual(self._patch(dias_credito=365).status_code, 200)

    def test_limite_credito_negativo_es_400(self):
        self.assertEqual(self._patch(limite_credito="-1.00").status_code, 400)
        self.assertEqual(self._patch(limite_credito="0.00").status_code, 200)

    def test_monto_estimado_negativo_es_400(self):
        resp = self.client.post("/api/v1/ventas/oportunidades/", {"titulo": "N", "monto_estimado": "-5.00"}, format="json")
        self.assertEqual(resp.status_code, 400, resp.content)
        resp = self.client.post("/api/v1/ventas/oportunidades/", {"titulo": "N", "monto_estimado": "5.00"}, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)


class CategoriaProductoCotizacionTests(TestCase):
    """#426 / #429: ``categoria_producto`` de la línea, contra la empresa y su estado."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme-cp", razon_social="acme-cp SA")
        cls.otra = Empresa.objects.create(codigo="otra-cp", razon_social="otra-cp SA")
        cls.admin = Usuario.objects.create(
            username="a@acme-cp.test", email="a@acme-cp.test", empresa=cls.empresa, is_admin_empresa=True
        )
        cls.root = Usuario.objects.create(
            username="root@cp.test", email="root@cp.test", empresa=cls.empresa, is_superuser=True
        )
        sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="ACP", nombre="acme-cp")
        cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente")
        cls.cotizacion = Cotizacion.objects.create(
            empresa=cls.empresa, vendedor=cls.admin, sucursal=sucursal, cliente=cliente, estatus=1,
        )
        cls.propia = CategoriaProducto.objects.create(empresa=cls.empresa, nombre="Propia", codigo="PRO")
        cls.ajena = CategoriaProducto.objects.create(empresa=cls.otra, nombre="Ajena", codigo="AJE")

    def _fila(self, categoria):
        return {
            "producto_nombre_externo": "Muestra", "precio_unitario": "10.00",
            "categoria_producto": categoria.pk, "tallas": [],
        }

    def test_helper_rechaza_categoria_de_otra_empresa_tambien_a_superusuario(self):
        for user in (self.admin, self.root):
            with self.assertRaises(DRFValidationError):
                _save_cotizacion_detalle(self.cotizacion, [self._fila(self.ajena)], self.empresa, user)

    def test_muestra_solo_acepta_tallas_de_su_categoria(self):
        from catalogo.models import CategoriaProductoTalla
        ch, uno = Talla.objects.create(nombre="CH"), Talla.objects.create(nombre="1")
        CategoriaProductoTalla.objects.create(categoria_producto=self.propia, talla=ch)
        fila = lambda talla: {**self._fila(self.propia), "tallas": [{"talla": talla.pk, "cantidad": 1}]}
        with self.assertRaisesMessage(DRFValidationError, "no corresponde a la categoría"):
            _save_cotizacion_detalle(self.cotizacion, [fila(uno)], self.empresa, self.admin)
        _save_cotizacion_detalle(self.cotizacion, [fila(ch)], self.empresa, self.admin)
        self.assertTrue(CotizacionDetalleTalla.objects.filter(talla=ch).exists())

    def test_cotizacion_detalle_rechaza_categoria_ajena(self):
        det = CotizacionDetalle.objects.create(
            cotizacion=self.cotizacion, producto_nombre_externo="Muestra",
            precio_unitario="10.00", subtotal_linea="10.00",
        )
        for user in (self.admin, self.root):
            client = APIClient()
            client.force_authenticate(user=user)
            resp = client.patch(
                f"/api/v1/ventas/cotizacion-detalle/{det.pk}/", {"categoria_producto": self.ajena.pk}, format="json"
            )
            self.assertEqual(resp.status_code, 400, resp.content)
        det.refresh_from_db()
        self.assertIsNone(det.categoria_producto_id)
    def test_categoria_desactivada_ya_guardada_no_impide_volver_a_guardar(self):
        CotizacionDetalle.objects.create(
            cotizacion=self.cotizacion, producto_nombre_externo="Muestra", categoria_producto=self.propia,
            precio_unitario="10.00", subtotal_linea="10.00",
        )
        CategoriaProducto.objects.filter(pk=self.propia.pk).update(activo=False)

        _save_cotizacion_detalle(self.cotizacion, [self._fila(self.propia)], self.empresa, self.admin)
        self.assertEqual(
            CotizacionDetalle.objects.get(cotizacion=self.cotizacion).categoria_producto_id, self.propia.pk
        )

    def test_categoria_desactivada_nueva_se_rechaza(self):
        CategoriaProducto.objects.filter(pk=self.propia.pk).update(activo=False)
        with self.assertRaises(DRFValidationError):
            _save_cotizacion_detalle(self.cotizacion, [self._fila(self.propia)], self.empresa, self.admin)

    def test_cotizacion_detalle_acepta_la_inactiva_que_ya_tenia(self):
        det = CotizacionDetalle.objects.create(
            cotizacion=self.cotizacion, producto_nombre_externo="Muestra", categoria_producto=self.propia,
            precio_unitario="10.00", subtotal_linea="10.00",
        )
        CategoriaProducto.objects.filter(pk=self.propia.pk).update(activo=False)
        client = APIClient()
        client.force_authenticate(user=self.admin)
        url = f"/api/v1/ventas/cotizacion-detalle/{det.pk}/"
        self.assertEqual(client.patch(url, {"categoria_producto": self.propia.pk}, format="json").status_code, 200)
        otra = CategoriaProducto.objects.create(empresa=self.empresa, nombre="Off", codigo="OFF", activo=False)
        self.assertEqual(client.patch(url, {"categoria_producto": otra.pk}, format="json").status_code, 400)


# Pk que no existe en ninguna tabla del test: el rechazo de una FK de OTRA empresa
# debe ser byte a byte el mismo que DRF da para este pk (salvo el número).
PK_INEXISTENTE = 999999


class FkCrossTenantEscrituraTests(TestCase):
    """#249: las FKs laterales de Pedido/Cotización y sus renglones, en ESCRITURA.

    ``get_queryset`` sólo aísla LECTURAS; con ``fields='__all__'`` cada FK es un
    ``PrimaryKeyRelatedField`` sobre ``Model.objects.all()`` y aceptaba el pk de
    cualquier empresa. Cada FK se compara contra la empresa del DOCUMENTO dueño
    (no sólo contra la del usuario), también para superusuarios, y el rechazo es
    indistinguible del de un pk inexistente para no revelar que existe en otra
    empresa.
    """

    @classmethod
    def _tenant(cls, codigo, codigo_sucursal, email):
        empresa = Empresa.objects.create(codigo=codigo, razon_social=f"{codigo} SA")
        sucursal = Sucursal.objects.create(
            empresa=empresa, codigo=codigo_sucursal, nombre=codigo_sucursal
        )
        cliente = Cliente.objects.create(empresa=empresa, nombre=f"Cliente {codigo}")
        direccion = DireccionCliente.objects.create(
            empresa=empresa,
            cliente=cliente,
            destinatario="Almacen",
            empresa_envio=codigo,
            telefono_envio="8100000000",
            celular_envio="8100000000",
            direccion_envio="Calle 1",
            colonia_envio="Centro",
            codigo_postal="64000",
            ciudad_envio="Monterrey",
            estado_envio="NL",
        )
        usuario = Usuario.objects.create(
            username=email, email=email, empresa=empresa, sucursal_default=sucursal
        )
        admin = Usuario.objects.create(
            username=f"admin.{email}",
            email=f"admin.{email}",
            empresa=empresa,
            is_admin_empresa=True,
        )
        serie = SerieFolio.objects.create(
            empresa=empresa,
            sucursal=sucursal,
            tipo_documento="PEDIDO",
            serie=codigo.upper()[:3],
            folio_actual=100,
        )
        moneda_privada = Moneda.objects.create(
            empresa=empresa, codigo_iso="USD", nombre=f"Dolar {codigo}"
        )
        oportunidad = Oportunidad.objects.create(empresa=empresa, titulo="Oportunidad")
        producto = Producto.objects.create(tipo=_tipo_producto(), empresa=empresa, nombre=f"Prod {codigo}")
        variante = ProductoVariante.objects.create(
            producto=producto,
            empresa=empresa,
            color=cls.color,
            talla=cls.talla,
            sku=f"SKU-{codigo}",
            precio_base=Decimal("10.00"),
        )
        cotizacion = Cotizacion.objects.create(
            empresa=empresa,
            vendedor=usuario,
            sucursal=sucursal,
            cliente=cliente,
            moneda=cls.moneda,
        )
        cotizacion_detalle = CotizacionDetalle.objects.create(
            cotizacion=cotizacion, producto=producto
        )
        pedido = Pedido.objects.create(
            empresa=empresa,
            sucursal=sucursal,
            cliente=cliente,
            cotizacion=cotizacion,
            moneda=cls.moneda,
            serie_folio=serie,
            folio=f"PED-{codigo}",
            persona_pagos="Pagos",
            correo_facturas=email,
            telefono_pagos="8100000000",
            forma_pago="03",
            metodo_pago="PUE",
            uso_cfdi="G03",
        )
        detalle = PedidoDetalle.objects.create(pedido=pedido, producto=producto)
        talla_row = PedidoDetalleTalla.objects.create(
            pedido_detalle=detalle, talla=cls.talla, cantidad=5, variante=variante
        )
        return {
            "empresa": empresa,
            "sucursal": sucursal,
            "cliente": cliente,
            "direccion": direccion,
            "usuario": usuario,
            "admin": admin,
            "serie": serie,
            "moneda_privada": moneda_privada,
            "oportunidad": oportunidad,
            "producto": producto,
            "variante": variante,
            "cotizacion": cotizacion,
            "cotizacion_detalle": cotizacion_detalle,
            "pedido": pedido,
            "detalle": detalle,
            "talla_row": talla_row,
        }

    @classmethod
    def setUpTestData(cls):
        # ``moneda`` global (``empresa=NULL``): la comparten todas las empresas.
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.talla = Talla.objects.create(nombre="M")
        cls.color = Color.objects.create(nombre="Negro", codigo="NEG", codigo_hex="#000000")
        cls.a = cls._tenant("acme", "MTY", "a@acme.test")
        cls.b = cls._tenant("globex", "GDL", "b@globex.test")
        # EC-798: el superusuario opera en su empresa activa (B); A le es ajena.
        cls.superuser = Usuario.objects.create(
            username="root", email="root@nowhere.test", is_superuser=True,
            empresa=cls.b["pedido"].empresa,
        )

    def _client(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def _assert_rechazo_como_inexistente(self, enviar, pk_ajeno):
        """``enviar(pk)`` hace la petición; el pk ajeno debe rechazarse igual que uno inexistente.

        Compara los BYTES de la respuesta: si el ajeno diera un mensaje propio
        ("no pertenece a tu empresa"), confirmaría que el pk existe en otra.
        """
        inexistente = enviar(PK_INEXISTENTE)
        self.assertEqual(inexistente.status_code, 400, inexistente.content)
        ajeno = enviar(pk_ajeno)
        self.assertEqual(ajeno.status_code, 400, ajeno.content)
        self.assertEqual(
            ajeno.content,
            inexistente.content.replace(
                str(PK_INEXISTENTE).encode(), str(pk_ajeno).encode()
            ),
        )

    # --- payloads mínimos ------------------------------------------------------

    def _pedido_payload(self, t, **extra):
        data = {
            "sucursal": t["sucursal"].pk,
            "cliente": t["cliente"].pk,
            "moneda": self.moneda.pk,
            "persona_pagos": "Pagos",
            "correo_facturas": "pagos@test.test",
            "telefono_pagos": "8100000000",
            "forma_pago": "03",
            "metodo_pago": "PUE",
            "uso_cfdi": "G03",
        }
        data.update(extra)
        return data

    def _cotizacion_payload(self, t, **extra):
        # ``oportunidad`` explícito: ``null=True`` sin ``blank=True`` la vuelve
        # requerida (aunque acepte ``None``) en el ModelSerializer.
        data = {
            "sucursal": t["sucursal"].pk,
            "cliente": t["cliente"].pk,
            "moneda": self.moneda.pk,
            "oportunidad": None,
            "tipo_pedido": 1,
        }
        data.update(extra)
        return data

    # --- Pedido: PATCH/PUT con FKs de otra empresa -----------------------------

    def test_pedido_patch_fk_de_otra_empresa_es_400_y_no_persiste(self):
        pedido = self.a["pedido"]
        url = f"{PEDIDOS_URL}{pedido.pk}/"
        client = self._client(self.a["usuario"])
        for campo, clave in (
            ("sucursal", "sucursal"),
            ("cliente", "cliente"),
            ("cotizacion", "cotizacion"),
            ("serie_folio", "serie"),
            ("moneda", "moneda_privada"),
        ):
            with self.subTest(campo=campo):
                self._assert_rechazo_como_inexistente(
                    lambda pk: client.patch(url, {campo: pk}, format="json"),
                    self.b[clave].pk,
                )
                original = getattr(self.a["pedido"], f"{campo}_id")
                pedido.refresh_from_db()
                self.assertEqual(getattr(pedido, f"{campo}_id"), original)

    def test_pedido_put_con_cliente_de_otra_empresa_es_400(self):
        # El PUT completo trae forma/método de pago y uso CFDI: quien no ve
        # contabilidad recibe 403 antes de validar (#537, EC-571), así que el
        # aislamiento de la FK se prueba con quien sí puede escribirlos.
        client = self._client(self.a["admin"])
        url = f"{PEDIDOS_URL}{self.a['pedido'].pk}/"
        self._assert_rechazo_como_inexistente(
            lambda pk: client.put(
                url, self._pedido_payload(self.a, cliente=pk), format="json"
            ),
            self.b["cliente"].pk,
        )

    def test_pedido_patch_con_fks_propias_y_moneda_global_sigue_200(self):
        resp = self._client(self.a["usuario"]).patch(
            f"{PEDIDOS_URL}{self.a['pedido'].pk}/",
            {
                "sucursal": self.a["sucursal"].pk,
                "cliente": self.a["cliente"].pk,
                "cotizacion": self.a["cotizacion"].pk,
                "serie_folio": self.a["serie"].pk,
                "moneda": self.moneda.pk,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)

    def test_pedido_moneda_privada_propia_se_acepta(self):
        resp = self._client(self.a["usuario"]).patch(
            f"{PEDIDOS_URL}{self.a['pedido'].pk}/",
            {"moneda": self.a["moneda_privada"].pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)

    def test_pedido_errores_de_varias_fks_se_reportan_juntos(self):
        """Una FK ajena no 'pasa' mientras otra falla: ambos errores salen juntos.

        Si la ajena se validara en ``validate()`` (que no corre cuando ya hay
        errores de campo), su ausencia junto a un pk inexistente delataría que
        existe.
        """
        resp = self._client(self.a["usuario"]).patch(
            f"{PEDIDOS_URL}{self.a['pedido'].pk}/",
            {"cliente": self.b["cliente"].pk, "sucursal": PK_INEXISTENTE},
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(set(resp.json()), {"cliente", "sucursal"})

    # --- Pedido: POST y consumo de folios ---------------------------------------

    def test_pedido_post_serie_propia_con_sucursal_ajena_es_400_sin_consumir_folio(self):
        serie = self.a["serie"]
        client = self._client(self.a["usuario"])
        self._assert_rechazo_como_inexistente(
            lambda pk: client.post(
                PEDIDOS_URL,
                self._pedido_payload(self.a, sucursal=pk, serie_folio=serie.pk),
                format="json",
            ),
            self.b["sucursal"].pk,
        )
        serie.refresh_from_db()
        self.assertEqual(serie.folio_actual, 100)
        self.assertEqual(Pedido.objects.filter(empresa=self.a["empresa"]).count(), 1)

    def test_pedido_post_serie_ajena_es_400_sin_consumir_su_folio(self):
        serie_b = self.b["serie"]
        client = self._client(self.a["usuario"])
        self._assert_rechazo_como_inexistente(
            lambda pk: client.post(
                PEDIDOS_URL, self._pedido_payload(self.a, serie_folio=pk), format="json"
            ),
            serie_b.pk,
        )
        serie_b.refresh_from_db()
        self.assertEqual(serie_b.folio_actual, 100)

    def test_pedido_post_cliente_o_cotizacion_ajenos_es_400(self):
        client = self._client(self.a["usuario"])
        for campo in ("cliente", "cotizacion"):
            with self.subTest(campo=campo):
                self._assert_rechazo_como_inexistente(
                    lambda pk: client.post(
                        PEDIDOS_URL,
                        self._pedido_payload(self.a, **{campo: pk}),
                        format="json",
                    ),
                    self.b[campo].pk,
                )
        self.assertEqual(SerieFolio.objects.get(pk=self.a["serie"].pk).folio_actual, 100)

    def test_pedido_post_mismo_tenant_sigue_201_y_consume_su_folio(self):
        resp = self._client(self.a["usuario"]).post(
            PEDIDOS_URL,
            self._pedido_payload(
                self.a, serie_folio=self.a["serie"].pk, cotizacion=self.a["cotizacion"].pk
            ),
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        serie = SerieFolio.objects.get(pk=self.a["serie"].pk)
        self.assertEqual(serie.folio_actual, 101)
        self.assertEqual(resp.json()["serie_folio"], serie.pk)

    def test_folio_ocupado_por_otro_pedido_de_la_empresa_se_salta(self):
        """#1957: la serie vuelve a 100, como la de otra sucursal con la misma configuración; el
        alta directa y la de autorizar una cotización repetían el folio sin aviso. El de otra
        empresa no estorba."""
        a = self.a

        def alta():
            SerieFolio.objects.filter(pk=a["serie"].pk).update(folio_actual=100)
            resp = self._client(a["usuario"]).post(
                PEDIDOS_URL, self._pedido_payload(a, serie_folio=a["serie"].pk), format="json")
            self.assertEqual(resp.status_code, 201, resp.content)
            return Pedido.objects.get(pk=resp.json()["id"])

        primero, segundo = alta(), alta()
        self.assertEqual((primero.folio_consecutivo, segundo.folio_consecutivo), (101, 102))
        self.assertNotEqual(primero.folio, segundo.folio)
        # El camino de ``autorizar/``.
        SerieFolio.objects.filter(pk=a["serie"].pk).update(folio_actual=100, tipo_documento="PEDIDO")
        Pedido.objects.filter(pk=segundo.pk).update(folio=None, folio_consecutivo=None, serie_folio=None)
        segundo.refresh_from_db()
        with transaction.atomic():
            CotizacionViewSet()._asignar_folio_pedido(segundo, a["empresa"])
        self.assertEqual(segundo.folio_consecutivo, 102)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Pedido.objects.filter(pk=segundo.pk).update(folio=primero.folio, serie_folio=None)

    def test_asignar_folio_no_usa_una_serie_de_otra_empresa(self):
        """Defensa en profundidad: aunque llegue un pedido con serie ajena, no la consume."""
        a = self.a
        pedido = Pedido.objects.create(
            empresa=a["empresa"],
            sucursal=a["sucursal"],
            cliente=a["cliente"],
            moneda=self.moneda,
            serie_folio=self.b["serie"],
            persona_pagos="Pagos",
            correo_facturas="pagos@test.test",
            telefono_pagos="8100000000",
            forma_pago="03",
            metodo_pago="PUE",
            uso_cfdi="G03",
        )
        with self.assertRaises(DRFValidationError):
            PedidoViewSet()._asignar_folio(pedido, a["empresa"])
        self.assertEqual(SerieFolio.objects.get(pk=self.b["serie"].pk).folio_actual, 100)

    # --- Pedido: superusuario ---------------------------------------------------

    def test_superuser_no_mezcla_empresas_en_un_pedido(self):
        client = self._client(self.superuser)
        url = f"{PEDIDOS_URL}{self.b['pedido'].pk}/"
        self._assert_rechazo_como_inexistente(
            lambda pk: client.patch(url, {"cliente": pk}, format="json"),
            self.a["cliente"].pk,
        )

    def test_superuser_no_edita_pedido_de_otra_empresa(self):
        """EC-798: fuera de su empresa activa el pedido no existe para él (404)."""
        resp = self._client(self.superuser).patch(
            f"{PEDIDOS_URL}{self.a['pedido'].pk}/",
            {"cliente": self.a["cliente"].pk, "sucursal": self.a["sucursal"].pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 404, resp.content)

    # --- PedidoDetalle / PedidoDetalleTalla ---------------------------------------

    def test_detalle_post_con_producto_o_direccion_ajenos_es_400(self):
        client = self._client(self.a["usuario"])
        for campo, clave in (("producto", "producto"), ("direccion_envio_cliente", "direccion")):
            with self.subTest(campo=campo):
                self._assert_rechazo_como_inexistente(
                    lambda pk: client.post(
                        PEDIDO_DETALLE_URL,
                        {"pedido": self.a["pedido"].pk, campo: pk},
                        format="json",
                    ),
                    self.b[clave].pk,
                )
        self.assertEqual(PedidoDetalle.objects.filter(pedido=self.a["pedido"]).count(), 1)

    def test_detalle_patch_con_producto_o_direccion_ajenos_es_400(self):
        detalle = self.a["detalle"]
        url = f"{PEDIDO_DETALLE_URL}{detalle.pk}/"
        client = self._client(self.a["usuario"])
        for campo, clave in (("producto", "producto"), ("direccion_envio_cliente", "direccion")):
            with self.subTest(campo=campo):
                self._assert_rechazo_como_inexistente(
                    lambda pk: client.patch(url, {campo: pk}, format="json"),
                    self.b[clave].pk,
                )
        detalle.refresh_from_db()
        self.assertEqual(detalle.producto_id, self.a["producto"].pk)
        self.assertIsNone(detalle.direccion_envio_cliente_id)

    def test_detalle_mismo_tenant_sigue_funcionando(self):
        client = self._client(self.a["usuario"])
        resp = client.post(
            PEDIDO_DETALLE_URL,
            {
                "pedido": self.a["pedido"].pk,
                "producto": self.a["producto"].pk,
                "direccion_envio_cliente": self.a["direccion"].pk,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        resp = client.patch(
            f"{PEDIDO_DETALLE_URL}{self.a['detalle'].pk}/",
            {"direccion_envio_cliente": self.a["direccion"].pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)

    def test_talla_post_y_patch_con_variante_ajena_es_400(self):
        client = self._client(self.a["usuario"])
        self._assert_rechazo_como_inexistente(
            lambda pk: client.post(
                PEDIDO_DETALLE_TALLA_URL,
                {
                    "pedido_detalle": self.a["detalle"].pk,
                    "talla": self.talla.pk,
                    "cantidad": 1,
                    "variante": pk,
                },
                format="json",
            ),
            self.b["variante"].pk,
        )
        talla_row = self.a["talla_row"]
        self._assert_rechazo_como_inexistente(
            lambda pk: client.patch(
                f"{PEDIDO_DETALLE_TALLA_URL}{talla_row.pk}/", {"variante": pk}, format="json"
            ),
            self.b["variante"].pk,
        )
        talla_row.refresh_from_db()
        self.assertEqual(talla_row.variante_id, self.a["variante"].pk)

    def test_talla_mismo_tenant_sigue_funcionando(self):
        resp = self._client(self.a["usuario"]).post(
            PEDIDO_DETALLE_TALLA_URL,
            {
                "pedido_detalle": self.a["detalle"].pk,
                "talla": self.talla.pk,
                "cantidad": 1,
                "variante": self.a["variante"].pk,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.content)

    def test_superuser_detalle_se_valida_contra_la_empresa_del_pedido(self):
        client = self._client(self.superuser)
        # Legítimo: renglón en el pedido de B con producto de B.
        resp = client.post(
            PEDIDO_DETALLE_URL,
            {"pedido": self.b["pedido"].pk, "producto": self.b["producto"].pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        # Mezcla: pedido de B con producto de A.
        resp = client.post(
            PEDIDO_DETALLE_URL,
            {"pedido": self.b["pedido"].pk, "producto": self.a["producto"].pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(set(resp.json()), {"producto"})

    def test_superuser_no_mueve_un_renglon_a_otra_empresa_con_su_producto(self):
        """PATCH que sólo cambia el padre: el producto que ya tenía queda ajeno al nuevo pedido."""
        detalle = self.a["detalle"]
        resp = self._client(self.superuser).patch(
            f"{PEDIDO_DETALLE_URL}{detalle.pk}/",
            {"pedido": self.b["pedido"].pk},
            format="json",
        )
        # EC-798: el renglón es de A, fuera de su empresa activa → 404.
        self.assertEqual(resp.status_code, 404, resp.content)
        detalle.refresh_from_db()
        self.assertEqual(detalle.pedido_id, self.a["pedido"].pk)

    def test_superuser_no_mueve_una_talla_a_otra_empresa_con_su_variante(self):
        talla_row = self.a["talla_row"]
        resp = self._client(self.superuser).patch(
            f"{PEDIDO_DETALLE_TALLA_URL}{talla_row.pk}/",
            {"pedido_detalle": self.b["detalle"].pk},
            format="json",
        )
        # EC-798: la talla es de A, fuera de su empresa activa → 404.
        self.assertEqual(resp.status_code, 404, resp.content)
        talla_row.refresh_from_db()
        self.assertEqual(talla_row.pedido_detalle_id, self.a["detalle"].pk)

    # --- Cotización -------------------------------------------------------------

    FKS_COTIZACION = (
        ("sucursal", "sucursal"),
        ("cliente", "cliente"),
        ("oportunidad", "oportunidad"),
        ("moneda", "moneda_privada"),
        ("vendedor", "usuario"),
    )

    def test_cotizacion_post_con_fks_ajenas_es_400(self):
        client = self._client(self.a["usuario"])
        for campo, clave in self.FKS_COTIZACION:
            with self.subTest(campo=campo):
                self._assert_rechazo_como_inexistente(
                    lambda pk: client.post(
                        COTIZACIONES_URL,
                        self._cotizacion_payload(self.a, **{campo: pk}),
                        format="json",
                    ),
                    self.b[clave].pk,
                )
        self.assertEqual(Cotizacion.objects.filter(empresa=self.a["empresa"]).count(), 1)

    def test_cotizacion_patch_con_fks_ajenas_es_400_y_no_persiste(self):
        cotizacion = self.a["cotizacion"]
        url = f"{COTIZACIONES_URL}{cotizacion.pk}/"
        client = self._client(self.a["usuario"])
        for campo, clave in self.FKS_COTIZACION:
            with self.subTest(campo=campo):
                self._assert_rechazo_como_inexistente(
                    lambda pk: client.patch(url, {campo: pk}, format="json"),
                    self.b[clave].pk,
                )
        cotizacion.refresh_from_db()
        self.assertEqual(cotizacion.cliente_id, self.a["cliente"].pk)
        self.assertEqual(cotizacion.sucursal_id, self.a["sucursal"].pk)
        self.assertEqual(cotizacion.vendedor_id, self.a["usuario"].pk)
        self.assertEqual(cotizacion.moneda_id, self.moneda.pk)
        self.assertIsNone(cotizacion.oportunidad_id)

    def test_cotizacion_mismo_tenant_sigue_funcionando(self):
        client = self._client(self.a["usuario"])
        resp = client.post(
            COTIZACIONES_URL,
            self._cotizacion_payload(
                self.a,
                oportunidad=self.a["oportunidad"].pk,
                moneda=self.a["moneda_privada"].pk,
            ),
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        resp = client.patch(
            f"{COTIZACIONES_URL}{self.a['cotizacion'].pk}/",
            {"moneda": self.moneda.pk, "vendedor": self.a["usuario"].pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)

    def test_admin_reasigna_vendedor_de_su_empresa(self):
        resp = self._client(self.a["admin"]).patch(
            f"{COTIZACIONES_URL}{self.a['cotizacion'].pk}/",
            {"vendedor": self.a["admin"].pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)

    # --- CotizacionDetalle ------------------------------------------------------

    def test_cotizacion_detalle_post_hacia_cotizacion_ajena_es_400(self):
        client = self._client(self.a["usuario"])
        self._assert_rechazo_como_inexistente(
            lambda pk: client.post(
                COTIZACION_DETALLE_URL,
                {"cotizacion": pk, "producto": self.a["producto"].pk},
                format="json",
            ),
            self.b["cotizacion"].pk,
        )
        self.assertEqual(
            CotizacionDetalle.objects.filter(cotizacion=self.b["cotizacion"]).count(), 1
        )

    def test_cotizacion_detalle_patch_mover_a_cotizacion_ajena_es_400(self):
        detalle = self.a["cotizacion_detalle"]
        client = self._client(self.a["usuario"])
        self._assert_rechazo_como_inexistente(
            lambda pk: client.patch(
                f"{COTIZACION_DETALLE_URL}{detalle.pk}/", {"cotizacion": pk}, format="json"
            ),
            self.b["cotizacion"].pk,
        )
        detalle.refresh_from_db()
        self.assertEqual(detalle.cotizacion_id, self.a["cotizacion"].pk)

    def test_cotizacion_detalle_producto_o_direccion_ajenos_es_400(self):
        client = self._client(self.a["usuario"])
        url = f"{COTIZACION_DETALLE_URL}{self.a['cotizacion_detalle'].pk}/"
        for campo, clave in (("producto", "producto"), ("direccion_envio_cliente", "direccion")):
            with self.subTest(campo=campo, metodo="post"):
                self._assert_rechazo_como_inexistente(
                    lambda pk: client.post(
                        COTIZACION_DETALLE_URL,
                        {"cotizacion": self.a["cotizacion"].pk, campo: pk},
                        format="json",
                    ),
                    self.b[clave].pk,
                )
            with self.subTest(campo=campo, metodo="patch"):
                self._assert_rechazo_como_inexistente(
                    lambda pk: client.patch(url, {campo: pk}, format="json"),
                    self.b[clave].pk,
                )

    def test_cotizacion_detalle_mismo_tenant_sigue_funcionando(self):
        resp = self._client(self.a["usuario"]).post(
            COTIZACION_DETALLE_URL,
            {
                "cotizacion": self.a["cotizacion"].pk,
                "producto": self.a["producto"].pk,
                "direccion_envio_cliente": self.a["direccion"].pk,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.content)

    def test_superuser_cotizacion_detalle_se_valida_contra_la_cotizacion(self):
        client = self._client(self.superuser)
        resp = client.post(
            COTIZACION_DETALLE_URL,
            {"cotizacion": self.b["cotizacion"].pk, "producto": self.b["producto"].pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        resp = client.post(
            COTIZACION_DETALLE_URL,
            {"cotizacion": self.b["cotizacion"].pk, "producto": self.a["producto"].pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.content)

    # --- Onboarding de cotización (anida ``CotizacionSerializer``) ---------------

    def _onboarding_payload(self, t, **cotizacion):
        return {
            "cotizacion": self._cotizacion_payload(t, **cotizacion),
            "detalle": [
                {
                    "producto": t["producto"].pk,
                    "precio_unitario": "10.00",
                    "tallas": [{"talla": self.talla.pk, "cantidad": 2}],
                }
            ],
        }

    def test_onboarding_con_cliente_ajeno_es_400(self):
        client = self._client(self.a["usuario"])
        self._assert_rechazo_como_inexistente(
            lambda pk: client.post(
                COTIZACION_ONBOARDING_URL,
                self._onboarding_payload(self.a, cliente=pk),
                format="json",
            ),
            self.b["cliente"].pk,
        )

    def test_onboarding_mismo_tenant_sigue_201(self):
        resp = self._client(self.a["usuario"]).post(
            COTIZACION_ONBOARDING_URL, self._onboarding_payload(self.a), format="json"
        )
        self.assertEqual(resp.status_code, 201, resp.content)

    def test_onboarding_superuser_edita_cotizacion_con_fks_de_su_empresa(self):
        """Con ``cotizacion_id`` la referencia es la empresa de ESA cotización."""
        client = self._client(self.superuser)
        payload = self._onboarding_payload(self.b)
        payload["cotizacion_id"] = self.b["cotizacion"].pk
        resp = client.post(COTIZACION_ONBOARDING_URL, payload, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)

        payload = self._onboarding_payload(self.b, cliente=self.a["cliente"].pk)
        payload["cotizacion_id"] = self.b["cotizacion"].pk
        resp = client.post(COTIZACION_ONBOARDING_URL, payload, format="json")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(set(resp.json()["cotizacion"]), {"cliente"})

    # --- terceros: resumen comercial del cliente ------------------------------

    def test_resumen_comercial_no_incluye_documentos_de_otra_empresa(self):
        """Datos ya contaminados: un pedido/cotización de A apuntando al cliente de B."""
        cliente_b = self.b["cliente"]
        Pedido.objects.filter(pk=self.a["pedido"].pk).update(cliente=cliente_b)
        Cotizacion.objects.filter(pk=self.a["cotizacion"].pk).update(cliente=cliente_b)

        resp = self._client(self.b["admin"]).get(f"{CLIENTES_URL}{cliente_b.pk}/")
        self.assertEqual(resp.status_code, 200, resp.content)
        resumen = resp.json()["resumen_comercial"]
        self.assertEqual(resumen["total_pedidos"], 1)
        self.assertEqual(resumen["total_cotizaciones"], 1)
        self.assertEqual(
            [p["id"] for p in resumen["pedidos_recientes"]], [self.b["pedido"].pk]
        )


class PedidoKpisTests(TestCase):
    """``GET /pedidos/kpis/`` (EC-420): solo ``pedidos_activos`` es real, y
    siempre acotado a "mis pedidos" (``cotizacion.vendedor``) -- otif,
    lead_time_promedio y pedidos_en_riesgo van ``disponible: False`` porque
    Entrega/Envio no registran fecha ni cantidad, y el pedido no tiene fecha
    compromiso."""

    URL = "/api/v1/ventas/pedidos/kpis/"

    @classmethod
    def _pedido(cls, folio, cotizacion, estatus, gran_total="0"):
        return Pedido.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, cliente=cls.cliente, moneda=cls.moneda,
            cotizacion=cotizacion, folio=folio, estatus=estatus, gran_total=Decimal(gran_total),
            persona_pagos="Pagos", correo_facturas="pagos@acme.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )

    @classmethod
    def _cotizacion(cls, vendedor):
        return Cotizacion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, cliente=cls.cliente, moneda=cls.moneda,
            vendedor=vendedor,
        )

    @classmethod
    def setUpTestData(cls):
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="MTY")
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente ACME")
        cls.vendedor_a = Usuario.objects.create(
            username="vendedor_a", email="vendedor.a@acme.test", empresa=cls.empresa
        )
        cls.vendedor_b = Usuario.objects.create(
            username="vendedor_b", email="vendedor.b@acme.test", empresa=cls.empresa
        )
        # Rol de Ventas: ``valor`` y el drill-down con importes exigen contabilidad
        # (EC-784); sin ella se prueban en ``ImportesPedidoPorPerfilTests``.
        # Con el código de su pantalla, como el rol real de Ventas (#1740).
        rol_ventas = _con_claves(Rol.objects.create(
            empresa=cls.empresa, codigo="VENTAS-KPIS", nombre="Ventas",
            estatus=Rol.Estatus.ACTIVO, clave_departamento="VENTAS",
        ), ("R-CRM-PEDIDOS",))
        for vendedor in (cls.vendedor_a, cls.vendedor_b):
            UsuarioRol.objects.create(usuario=vendedor, rol=rol_ventas, empresa=cls.empresa)
        cls.sin_empresa = Usuario.objects.create(username="se", email="se@nowhere.test")
        _lectura_pedidos(cls.sin_empresa)  # sin empresa (#1038): se prueba el KPI vacío, no el código

        cot_a = cls._cotizacion(cls.vendedor_a)
        cot_b = cls._cotizacion(cls.vendedor_b)
        # Del vendedor A: una autorizada y una en proceso (activas), una
        # cancelada (no cuenta) y una borrador (no cuenta).
        cls.autorizada = cls._pedido("PED-1", cot_a, estatus=3, gran_total="1000.00")
        cls.en_proceso = cls._pedido("PED-2", cot_a, estatus=4, gran_total="500.00")
        cls._pedido("PED-3", cot_a, estatus=5, gran_total="9999.00")  # cancelado
        cls._pedido("PED-4", cot_a, estatus=1, gran_total="9999.00")  # borrador
        # Del vendedor B: no debe aparecer en los KPIs de A.
        cls._pedido("PED-5", cot_b, estatus=3, gran_total="7777.00")

    def _get(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client.get(self.URL)

    def test_pedidos_activos_solo_cuenta_lo_mio_autorizado_o_en_proceso(self):
        resp = self._get(self.vendedor_a)

        self.assertEqual(resp.status_code, 200, resp.data)
        activos = resp.data["pedidos_activos"]
        self.assertTrue(activos["disponible"])
        self.assertEqual(activos["total"], 2)
        self.assertEqual(activos["por_moneda"], [{"moneda": "MXN", "total": 2, "valor": Decimal("1500.00")}])
        self.assertEqual(
            {d["id"] for d in activos["drill_down"]}, {self.autorizada.pk, self.en_proceso.pk},
        )
        self.assertEqual({d["moneda"] for d in activos["drill_down"]}, {"MXN"})
        self.assertFalse(activos["drill_down_truncado"])

    def test_pedidos_en_otra_moneda_no_se_suman(self):
        """#370: el pedido en USD va en su propia fila."""
        usd = Moneda.objects.create(codigo_iso="USD", nombre="Dólar")
        cot = self._cotizacion(self.vendedor_a)
        pedido = self._pedido("PED-USD", cot, estatus=3, gran_total="6179.32")
        Pedido.objects.filter(pk=pedido.pk).update(moneda=usd)

        activos = self._get(self.vendedor_a).data["pedidos_activos"]

        valores = {m["moneda"]: m for m in activos["por_moneda"]}
        self.assertEqual(valores["MXN"]["valor"], Decimal("1500.00"))
        self.assertEqual(valores["USD"]["valor"], Decimal("6179.32"))
        self.assertEqual(activos["total"], 3)
        self.assertEqual({d["moneda"] for d in activos["drill_down"]}, {"MXN", "USD"})

    def test_otif_y_lead_time_declaran_no_disponible(self):
        # ``pedidos_en_riesgo`` ya se calcula (EC-818, b5460e3): solo quedan estos dos.
        resp = self._get(self.vendedor_a)

        self.assertFalse(resp.data["otif"]["disponible"])
        self.assertFalse(resp.data["lead_time_promedio"]["disponible"])
        self.assertTrue(resp.data["pedidos_en_riesgo"]["disponible"])

    def test_pedidos_en_riesgo_el_dia_compromiso_no_cuenta_como_vencido(self):  # #1344
        # El front manda la fecha compromiso como la medianoche de México de ese día.
        hoy = timezone.localdate()
        dias = {"ayer": -1, "hoy": 0, "en_7": 7, "en_8": 8}
        pedidos = {}
        for i, (nombre, delta) in enumerate(dias.items()):
            pedido = self._pedido(f"PED-R{i}", self._cotizacion(self.vendedor_a), estatus=3)
            medianoche = timezone.make_aware(datetime.combine(hoy + timedelta(days=delta), datetime.min.time()))
            Pedido.objects.filter(pk=pedido.pk).update(fecha_confirmacion=medianoche)
            pedidos[nombre] = pedido.pk

        riesgo = self._get(self.vendedor_a).data["pedidos_en_riesgo"]

        self.assertEqual((riesgo["vencidos"], riesgo["por_vencer"], riesgo["total"]), (1, 2, 3))
        self.assertEqual(
            {d["id"]: d["vencido"] for d in riesgo["drill_down"]},
            {pedidos["ayer"]: True, pedidos["hoy"]: False, pedidos["en_7"]: False},
        )

    def test_otro_vendedor_no_ve_nada_del_vendedor_a(self):
        resp = self._get(self.vendedor_b)

        self.assertEqual(resp.data["pedidos_activos"]["total"], 1)

    def test_usuario_sin_empresa_no_ve_nada(self):
        resp = self._get(self.sin_empresa)

        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.data["pedidos_activos"]["disponible"])


class PedidoLecturaPorCodigoTests(TestCase):
    """#1740: las lecturas de ``/ventas/pedidos/`` piden el código de la pantalla del
    frontend que las hace, como cotizaciones y clientes (#1020). Antes cualquier usuario
    con empresa leía los pedidos de toda su empresa, sus KPIs y la exportación sin
    ningún código. ``programar``, su contexto de Mesa de Control y las escrituras
    siguen con su propia regla."""

    LECTURAS_DE_PEDIDOS = ("kpis/", "kpis-mesa/", "opciones/", "exportar/")
    LECTURAS_DEL_DETALLE = ("", "cotizacion/", "trazabilidad/", "documentos/", "stock-detalle/")

    @classmethod
    def _pedido(cls, empresa, sucursal, cliente, folio):
        cotizacion = Cotizacion.objects.create(
            empresa=empresa, sucursal=sucursal, cliente=cliente, moneda=cls.moneda,
        )
        return Pedido.objects.create(
            empresa=empresa, sucursal=sucursal, cliente=cliente, moneda=cls.moneda, cotizacion=cotizacion,
            folio=folio, estatus=3, persona_pagos="Pagos", correo_facturas="pagos@acme.test",
            telefono_pagos="8100000000", forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )

    @classmethod
    def setUpTestData(cls):
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.empresa = Empresa.objects.create(codigo="acme-1740", razon_social="ACME SA")
        sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="MTY")
        cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente ACME")
        otra = Empresa.objects.create(codigo="otra-1740", razon_social="Otra SA")
        otra_sucursal = Sucursal.objects.create(empresa=otra, codigo="GDL", nombre="GDL")
        otro_cliente = Cliente.objects.create(empresa=otra, nombre="Cliente Otra")
        cls.pedido = cls._pedido(cls.empresa, sucursal, cliente, "P-1740")
        cls.pedido_otra = cls._pedido(otra, otra_sucursal, otro_cliente, "P-OTRA")
        cls.sin_codigo = Usuario.objects.create(
            username="sin-codigo", email="sin-codigo@1740.test", empresa=cls.empresa
        )

    def _usuario(self, *claves, **extra):
        usuario = Usuario.objects.create(
            username=f"u{Usuario.objects.count()}", email=f"u{Usuario.objects.count()}@1740.test",
            empresa=self.empresa, **extra,
        )
        for clave in claves:
            UsuarioPermiso.objects.create(
                usuario=usuario, permiso=_permiso(clave), tipo=UsuarioPermiso.TIPO_GRANT, empresa=self.empresa
            )
        return usuario

    def _get(self, user, ruta):
        client = APIClient()
        client.force_authenticate(user=user)
        return client.get(f"{PEDIDOS_URL}{ruta}")

    def _lecturas(self, pedido_id):
        return ("", *(self.LECTURAS_DE_PEDIDOS), *(f"{pedido_id}/{r}" for r in self.LECTURAS_DEL_DETALLE))

    def test_sin_codigo_cada_lectura_es_403(self):
        for ruta in self._lecturas(self.pedido.pk):
            with self.subTest(ruta=ruta):
                resp = self._get(self.sin_codigo, ruta)
                self.assertEqual(resp.status_code, 403, resp.content)
                self.assertEqual(str(resp.data["detail"]), "No tienes permiso para consultar esta información.")

    def test_cada_codigo_del_listado_abre_el_listado_de_su_empresa(self):
        for clave in CODIGOS_PEDIDOS_LISTADO:
            with self.subTest(clave=clave):
                resp = self._get(self._usuario(clave), "")
                self.assertEqual(resp.status_code, 200, resp.content)
                self.assertEqual([p["id"] for p in resp.data], [self.pedido.pk])

    def test_cada_codigo_de_orders_id_abre_el_detalle(self):
        for clave in CODIGOS_PEDIDO_NEUTRO:
            usuario = self._usuario(clave)
            for ruta in self.LECTURAS_DEL_DETALLE:
                with self.subTest(clave=clave, ruta=ruta):
                    resp = self._get(usuario, f"{self.pedido.pk}/{ruta}")
                    self.assertEqual(resp.status_code, 200, resp.content)

    def test_kpis_opciones_y_exportar_con_codigo_de_pedidos(self):
        for clave in CODIGOS_PEDIDOS:
            usuario = self._usuario(clave)
            for ruta in self.LECTURAS_DE_PEDIDOS:
                with self.subTest(clave=clave, ruta=ruta):
                    self.assertEqual(self._get(usuario, ruta).status_code, 200)

    def test_los_selectores_solo_abren_el_listado(self):
        """La OC, el resurtido de pre-órdenes, facturación/CxC y los movimientos de
        inventario eligen un pedido del listado: con eso no se abren los KPIs, los
        filtros ni la exportación de pedidos, ni el detalle si su pantalla no abre
        ``/orders/[id]`` (la OC sí)."""
        for clave in ("R-COMPRAS-OC", "C-PRODUCCION-OP", "R-CONTABILIDAD-FACTURACION", "R-CONFIGURACION"):
            usuario = self._usuario(clave)
            with self.subTest(clave=clave):
                self.assertEqual(self._get(usuario, "").status_code, 200)
                for ruta in self.LECTURAS_DE_PEDIDOS:
                    self.assertEqual(self._get(usuario, ruta).status_code, 403, ruta)
                detalle = self._get(usuario, f"{self.pedido.pk}/").status_code
                self.assertEqual(detalle, 200 if clave in CODIGOS_PEDIDO_NEUTRO else 403)

    def test_sin_empresa_no_hay_codigos(self):
        """Los códigos son por empresa: sin empresa activa, 403 (antes ``kpis/`` daba 200 vacío)."""
        sin_empresa = Usuario.objects.create(username="se-1740", email="se@1740.test")
        for ruta in ("", "kpis/"):
            with self.subTest(ruta=ruta):
                self.assertEqual(self._get(sin_empresa, ruta).status_code, 403)

    def test_un_deny_quita_el_codigo(self):
        usuario = self._usuario("R-CRM-PEDIDOS")
        UsuarioPermiso.objects.create(
            usuario=usuario, permiso=_permiso("R-CRM-PEDIDOS"), tipo=UsuarioPermiso.TIPO_DENY, empresa=self.empresa
        )
        self.assertEqual(self._get(usuario, "").status_code, 403)

    def test_admin_y_superusuario_leen_sin_codigos(self):
        for usuario in (self._usuario(is_admin_empresa=True), self._usuario(is_superuser=True)):
            for ruta in self._lecturas(self.pedido.pk):
                with self.subTest(usuario=usuario.username, ruta=ruta):
                    self.assertEqual(self._get(usuario, ruta).status_code, 200)

    def test_con_codigo_no_lee_otra_empresa(self):
        usuario = self._usuario(*dict.fromkeys((*CODIGOS_PEDIDOS_LISTADO, *CODIGOS_PEDIDO_NEUTRO)))
        self.assertNotIn(self.pedido_otra.pk, [p["id"] for p in self._get(usuario, "").data])
        for ruta in self.LECTURAS_DEL_DETALLE:
            with self.subTest(ruta=ruta):
                self.assertEqual(self._get(usuario, f"{self.pedido_otra.pk}/{ruta}").status_code, 404)

    def test_programar_y_su_contexto_siguen_con_la_regla_de_mesa_de_control(self):
        """Sin el rol de Mesa de Control, 400 ``permiso`` como antes, no el 403 de lectura;
        un código de pedidos tampoco los abre."""
        for usuario in (self.sin_codigo, self._usuario(*CODIGOS_PEDIDOS)):
            for ruta in ("programar/", "editar-mesa-control-contexto/"):
                with self.subTest(usuario=usuario.username, ruta=ruta):
                    resp = self._get(usuario, f"{self.pedido.pk}/{ruta}")
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertIn("permiso", resp.data)


class PedidoRetenidoPorNombreTests(TestCase):
    """EC-953: ``retenido_por_nombre`` en el detalle y en ``retener/``/``liberar/``:
    nombre completo (o correo sin nombre) de quien retuvo, ``null`` si no está retenido,
    sin consultas extra en el detalle."""

    @classmethod
    def setUpTestData(cls):
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.empresa = Empresa.objects.create(codigo="ec953", razon_social="EC953 SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="MTY")
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente 1")
        cls.mesa = Usuario.objects.create(
            username="mesa953", email="mesa@ec953.test", first_name="Ana", last_name="Mesa",
            empresa=cls.empresa, sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.mesa_sin_nombre = Usuario.objects.create(
            username="mesa953b", email="sin-nombre@ec953.test",
            empresa=cls.empresa, sucursal_default=cls.sucursal, is_admin_empresa=True,
        )

    def setUp(self):
        self.pedido = Pedido.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente, moneda=self.moneda,
            persona_pagos="Pagos", correo_facturas="p@ec953.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03", estatus=3,
        )
        self.url = f"{PEDIDOS_URL}{self.pedido.pk}/"

    def _client(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def _detalle(self, user):
        with CaptureQueriesContext(connection) as ctx:
            resp = self._client(user).get(self.url)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.data, len(ctx.captured_queries)

    def test_detalle_null_sin_retener(self):
        data, _ = self._detalle(self.mesa)
        self.assertIn("retenido_por_nombre", data)
        self.assertIsNone(data["retenido_por_nombre"])

    def test_retener_y_liberar_exponen_el_nombre(self):
        _, consultas_libre = self._detalle(self.mesa)

        resp = self._client(self.mesa).post(f"{self.url}retener/", {"motivo": "Crédito"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.data["retenido_por"], self.mesa.pk)
        self.assertEqual(resp.data["retenido_por_nombre"], "Ana Mesa")
        # Solo se agrega la llave; el resto del contrato queda igual.
        self.assertEqual(set(resp.data), {
            "id", "folio", "retenido", "motivo_retencion", "fecha_retencion", "retenido_por",
            "retenido_por_nombre",
        })

        data, consultas_retenido = self._detalle(self.mesa)
        self.assertEqual((data["retenido"], data["retenido_por_nombre"]), (True, "Ana Mesa"))
        # ``retenido_por`` viaja en el ``select_related`` del detalle: sin consulta extra.
        self.assertEqual(consultas_retenido, consultas_libre)

        resp = self._client(self.mesa).post(f"{self.url}liberar/", {}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual((resp.data["retenido_por"], resp.data["retenido_por_nombre"]), (None, None))
        data, _ = self._detalle(self.mesa)
        self.assertEqual((data["retenido"], data["retenido_por_nombre"]), (False, None))

    def test_null_si_no_esta_retenido_aunque_quede_retenido_por(self):
        """Fila inconsistente (admin, ``update()``): sin ``retenido`` no hay nombre."""
        from ventas.services.retencion_service import retenido_por_nombre

        Pedido.objects.filter(pk=self.pedido.pk).update(retenido=False, retenido_por=self.mesa)
        data, _ = self._detalle(self.mesa)
        self.assertEqual((data["retenido"], data["retenido_por_nombre"]), (False, None))
        self.pedido.refresh_from_db()
        self.assertIsNone(retenido_por_nombre(self.pedido))

    def test_sin_nombre_cae_al_correo(self):
        resp = self._client(self.mesa_sin_nombre).post(f"{self.url}retener/", {"motivo": "Esperar"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.data["retenido_por_nombre"], "sin-nombre@ec953.test")
        data, _ = self._detalle(self.mesa)
        self.assertEqual(data["retenido_por_nombre"], "sin-nombre@ec953.test")


class PedidoReglasEstatusTests(TestCase):
    """#250: CANCELADO es terminal, solo mesa de control cancela (``/cancelar/``), no se
    cancela con picking/factura/órdenes vivas, y bloquea picking y facturación."""

    @classmethod
    def setUpTestData(cls):
        from inventarios.models import Almacen

        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="MTY")
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente 1")
        cls.vendedor = Usuario.objects.create(
            username="vendedor", email="v@acme.test", empresa=cls.empresa, sucursal_default=cls.sucursal,
        )
        cls.mesa = Usuario.objects.create(
            username="mesa", email="m@acme.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.almacen = Almacen.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, codigo="A1", nombre="A1")

    def setUp(self):
        self.pedido = Pedido.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente, moneda=self.moneda,
            persona_pagos="Pagos", correo_facturas="p@acme.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03", estatus=3,
        )
        self.url = f"{PEDIDOS_URL}{self.pedido.pk}/"

    def _client(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def _estatus(self, user, estatus):
        return self._client(user).patch(self.url, {"estatus": estatus}, format="json")

    def _cancelar(self, user, motivo="Cliente canceló la compra"):
        # ``motivo`` es obligatorio desde EC-583.
        return self._client(user).post(f"{self.url}cancelar/", {"motivo": motivo}, format="json")

    def test_solo_mesa_de_control_cancela(self):
        self.assertEqual(self._cancelar(self.vendedor).status_code, 400)
        self.pedido.refresh_from_db()
        self.assertEqual((self.pedido.estatus, self.pedido.activo), (3, True))

        self.assertEqual(self._cancelar(self.mesa).status_code, 200)
        self.pedido.refresh_from_db()
        self.assertEqual((self.pedido.estatus, self.pedido.activo), (5, False))
        # #1118 (5eb29df): el detalle lee el cancelado, con su motivo; para otra
        # empresa sigue siendo 404 (``pedidos_visibles``).
        detalle = self._client(self.mesa).get(self.url)
        self.assertEqual(detalle.status_code, 200, detalle.content)
        self.assertEqual(
            (detalle.data["estatus"], detalle.data["motivo_cancelacion"]), (5, "Cliente canceló la compra"),
        )
        otra = Empresa.objects.create(codigo="globex-250", razon_social="GLOBEX SA")
        ajeno = Usuario.objects.create(
            username="mesa-globex", email="m@globex-250.test", empresa=otra, is_admin_empresa=True,
        )
        self.assertEqual(self._client(ajeno).get(self.url).status_code, 404)

    def test_cancelar_sin_motivo_responde_400_y_no_cambia_nada(self):
        """EC-583: ``motivo`` es obligatorio; vacío o solo espacios también se rechaza."""
        for motivo in (None, "", "   "):
            with self.subTest(motivo=motivo):
                body = {} if motivo is None else {"motivo": motivo}
                resp = self._client(self.mesa).post(f"{self.url}cancelar/", body, format="json")

                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(resp.json(), {"motivo": "Indica el motivo de la cancelación."})
                self.pedido.refresh_from_db()
                self.assertEqual((self.pedido.estatus, self.pedido.activo), (3, True))
                self.assertFalse(
                    AuditoriaEvento.objects.filter(modulo="ventas", accion="CANCELAR", id_registro=str(self.pedido.pk)).exists()
                )

    def test_patch_no_cancela_ni_hay_delete(self):
        self.assertEqual(self._estatus(self.mesa, 5).status_code, 400)
        self.assertEqual(self._client(self.mesa).delete(self.url).status_code, 405)
        self.pedido.refresh_from_db()
        self.assertEqual((self.pedido.estatus, self.pedido.activo), (3, True))

    def test_cancelado_es_terminal(self):
        Pedido.objects.filter(pk=self.pedido.pk).update(estatus=5)

        resp = self._estatus(self.mesa, 3)

        self.assertEqual(resp.status_code, 400, resp.data)
        self.pedido.refresh_from_db()
        self.assertEqual(self.pedido.estatus, 5)

    def test_cambios_entre_1_y_4_siguen_como_hoy(self):
        for estatus in (1, 2, 4, 3):
            with self.subTest(estatus=estatus):
                self.assertEqual(self._estatus(self.vendedor, estatus).status_code, 200)

    def test_no_cancela_con_picking_factura_u_orden_viva(self):
        picking = Picking.objects.create(
            folio="PK-1", empresa=self.empresa, sucursal=self.sucursal, pedido=self.pedido,
            operador=self.vendedor, usuario=self.vendedor, almacen=self.almacen,
        )
        self.assertEqual(self._cancelar(self.mesa).status_code, 400)

        Picking.objects.filter(pk=picking.pk).update(estado=Picking.Estado.CANCELADO)
        factura = Factura.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente,
            moneda=self.moneda, pedido=self.pedido,
        )
        self.assertEqual(self._cancelar(self.mesa).status_code, 400)

        Factura.objects.filter(pk=factura.pk).update(estatus=Factura.FacturaStatus.CANCELADA)
        orden = OrdenesCorteManga.objects.create(
            pedido=self.pedido, empresa=self.empresa, sucursal=self.sucursal, folio_ocm="OCM-1",
        )
        resp = self._cancelar(self.mesa)
        self.assertEqual(resp.status_code, 400)
        self.assertIn("corte de manga", str(resp.data))

        OrdenesCorteManga.objects.filter(pk=orden.pk).update(estatus_corte=OrdenesCorteManga.EstatusCorte.CANCELADO)
        self.assertEqual(self._cancelar(self.mesa).status_code, 200)

    def test_cancelar_devuelve_inventario_y_libera_reservas(self):
        """EC-583: cancelar devuelve a cada existencia lo que el pedido descontó al
        autorizar (con movimiento ENTRADA), libera sus reservas ACTIVA y audita el
        motivo. Queries fijas sin importar cuántos renglones devuelva."""
        almacen = Almacen.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, codigo="A583", nombre="A583", permite_salida=True,
        )
        productos = [Producto.objects.create(tipo=_tipo_producto(), empresa=self.empresa, nombre=f"P583-{i}")
                     for i in range(2)]
        existencias = [Existencia.objects.create(producto=p, almacen=almacen, cantidad=Decimal("10"))
                       for p in productos]
        # El descuento de autorizar, con sus mismos helpers (deja la auditoría SALIDA).
        inventario = CotizacionViewSet()
        consumos = inventario._discount_existencias_pedido(
            plan=[{"producto": p, "producto_id": p.pk, "producto_variante_id": None, "cantidad": Decimal(c)}
                  for p, c in zip(productos, ("4", "3"))],
            empresa=self.empresa, sucursal=self.sucursal,
        )
        inventario._registrar_auditoria_inventario_pedido(
            pedido=self.pedido, user=self.mesa, items=consumos, accion="SALIDA",
        )
        detalle = PedidoDetalle.objects.create(pedido=self.pedido, producto=productos[0])
        talla = PedidoDetalleTalla.objects.create(
            pedido_detalle=detalle, talla=Talla.objects.create(nombre="M583"), cantidad=4,
        )
        reserva = inventario_reservas.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pedido_detalle=detalle, pedido_detalle_talla=talla,
            existencia=existencias[0], almacen=almacen, cantidad=2,
            estado=inventario_reservas.Estado.ACTIVA, usuario=self.mesa,
        )

        # 37 con inventario que devolver: los 24 de cancelar sin inventario más el
        # bloqueo de las existencias, su UPDATE en lote, el movimiento, su detalle y la
        # auditoría ENTRADA (5); el evento ``crear`` del movimiento en la bitácora
        # (savepoint + INSERT + release, 3; 28e6211) y el costeo promedio en bloque
        # (5; 379d5f0, #809: 3 cuando el artículo ya tiene costo). Medido igual con
        # 2 y con 8 productos (y 1 y 5 reservas): no crece con los renglones. Sin
        # cargar ``empresa`` ni ``sucursal`` (EC-803).
        with self.assertNumQueries(37):
            resp = self._cancelar(self.mesa)

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["reservas_liberadas"], 1)
        self.assertEqual(
            sorted((d["producto_id"], d["cantidad"]) for d in resp.json()["inventario_devuelto"]),
            sorted([(productos[0].pk, "4.0000"), (productos[1].pk, "3.0000")]),
        )
        for existencia in existencias:
            existencia.refresh_from_db()
            self.assertEqual(existencia.cantidad, Decimal("10"))
        movimiento = MovimientoInventario.objects.get(pedido=self.pedido, tipo_movimiento=TipoMovimiento.ENTRADA)
        self.assertEqual(
            sorted(MovimientoInventarioDetalle.objects.filter(movimiento_inventario=movimiento)
                   .values_list("producto_id", "cantidad", "almacen_id")),
            sorted([(productos[0].pk, Decimal("4"), almacen.pk), (productos[1].pk, Decimal("3"), almacen.pk)]),
        )
        reserva.refresh_from_db()
        self.assertEqual(reserva.estado, inventario_reservas.Estado.LIBERADA)
        self.assertIsNotNone(reserva.fecha_devolucion)
        auditoria = AuditoriaEvento.objects.get(modulo="ventas", accion="CANCELAR", id_registro=str(self.pedido.pk))
        self.assertEqual(auditoria.despues_json["motivo"], "Cliente canceló la compra")
        # EC-803: se guardan por ``_id`` la misma empresa y sucursal del pedido.
        auditoria_entrada = AuditoriaEvento.objects.get(
            modulo="inventarios", accion="ENTRADA", id_registro=str(self.pedido.pk)
        )
        self.assertEqual(
            (movimiento.empresa_id, movimiento.sucursal_id), (self.pedido.empresa_id, self.pedido.sucursal_id)
        )
        self.assertEqual(auditoria_entrada.empresa_id, self.pedido.empresa_id)
        self.assertEqual(auditoria.empresa_id, self.pedido.empresa_id)

    def test_cancelar_es_rapido(self):
        inicio = time.perf_counter()
        # 22: bloqueo, documentos vivos, lectura de la auditoría de inventario (sin nada
        # que devolver: no hay bloqueo, UPDATE ni movimiento), reservas y auditoría
        # (EC-583), sin cargar ``pedido.empresa`` para la auditoría (EC-803); más los
        # eventos ``estatus`` y ``baja`` del pedido en la bitácora (3 + 3; 28e6211); más
        # la cascada de #1357: OC ligadas y pre-órdenes vivas (2, sin UPDATE si no hay).
        # Medido igual con 0 y con 5 reservas.
        with self.assertNumQueries(24):
            self._cancelar(self.mesa)
        self.assertLess(time.perf_counter() - inicio, 0.5)

    def test_patch_no_cambia_activo(self):
        resp = self._client(self.mesa).patch(self.url, {"activo": False}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        self.pedido.refresh_from_db()
        self.assertTrue(self.pedido.activo)

    def test_cancelado_bloquea_picking_y_facturacion(self):
        from finanzas.exceptions import ErrorDeNegocio
        from finanzas.services.factura_service import FacturaService
        from wms.services.picking_pipeline.context import validar_contexto_picking

        Pedido.objects.filter(pk=self.pedido.pk).update(estatus=5)
        self.pedido.refresh_from_db()

        with self.assertRaises(DRFValidationError) as picking:
            validar_contexto_picking(self.pedido, self.almacen, self.almacen, self.vendedor, self.mesa)
        self.assertIn("pedido", picking.exception.detail)
        for llamada in (
            lambda: FacturaService.facturar_pendiente(self.pedido, self.empresa, self.sucursal),
            lambda: FacturaService._validar_lineas(self.pedido, []),
        ):
            with self.assertRaises(ErrorDeNegocio):
                llamada()

    def test_oc_abiertas_400_con_mensaje_y_lista_estructurada(self):
        """EC-973: el 400 por OC en borrador/por autorizar conserva ``ordenes_compra``
        (texto) y agrega ``ordenes_compra_bloqueantes`` ``[{id, folio, estatus}]``, con
        ``folio`` ``null`` si la OC no lo tiene. Las ligadas por FK y por M2M ``pedidos``
        cuentan; las autorizadas no bloquean ni se listan. No cambia nada."""
        from compras.models import OrdenCompra

        E = OrdenCompra.EstatusOrdenCompra
        base = {"empresa": self.empresa, "sucursal": self.sucursal, "moneda": self.moneda,
                "usuario": self.mesa, "fecha_oc": timezone.localdate()}
        borrador = OrdenCompra.objects.create(pedido=self.pedido, folio="OC-973", estatus=E.BORRADOR, **base)
        sin_folio = OrdenCompra.objects.create(estatus=E.POR_AUTORIZAR, **base)
        sin_folio.pedidos.set([self.pedido])
        OrdenCompra.objects.create(pedido=self.pedido, folio="OC-973-A", estatus=E.AUTORIZADA, **base)

        resp = self._cancelar(self.mesa)

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {
            "ordenes_compra": (
                f"Tiene OC en borrador o por autorizar: OC-973, #{sin_folio.pk}. "
                "Cancélalas o autorízalas primero."),
            "ordenes_compra_bloqueantes": [
                {"id": borrador.pk, "folio": "OC-973", "estatus": 1},
                {"id": sin_folio.pk, "folio": None, "estatus": 2},
            ],
        })
        self.pedido.refresh_from_db()
        self.assertEqual((self.pedido.estatus, self.pedido.activo), (3, True))
        self.assertFalse(OrdenCompra.objects.filter(pedido_cancelado=True).exists())

        # Sin OC abiertas procede y la respuesta de éxito no cambia.
        OrdenCompra.objects.filter(pk__in=[borrador.pk, sin_folio.pk]).update(estatus=E.CANCELADA)
        resp = self._cancelar(self.mesa)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(set(resp.json()), {
            "id", "folio", "estatus", "activo", "motivo", "inventario_devuelto", "reservas_liberadas",
            "pre_ordenes_canceladas", "ordenes_compra_marcadas",
        })
        self.assertEqual([o["folio"] for o in resp.json()["ordenes_compra_marcadas"]], ["OC-973-A"])

    def test_oc_abiertas_folio_vacio_sale_null_y_codigos_seguros(self):
        """EC-973: un folio ``""`` sale ``null`` en la lista (y ``#id`` en el texto), y
        ``get_codes``/``get_full_details`` no truenan con el ``detail`` crudo."""
        from compras.models import OrdenCompra
        from ventas.api.views import PedidoConOcAbiertas

        oc = OrdenCompra.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, moneda=self.moneda, usuario=self.mesa,
            fecha_oc=timezone.localdate(), pedido=self.pedido, folio="",
            estatus=OrdenCompra.EstatusOrdenCompra.BORRADOR,
        )
        resp = self._cancelar(self.mesa)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json()["ordenes_compra_bloqueantes"], [{"id": oc.pk, "folio": None, "estatus": 1}])
        self.assertIn(f"#{oc.pk}", resp.json()["ordenes_compra"])

        exc = PedidoConOcAbiertas([{"id": oc.pk, "folio": None, "estatus": 1}])
        self.assertEqual(exc.get_codes(), {
            "ordenes_compra": "ordenes_compra_abiertas", "ordenes_compra_bloqueantes": "ordenes_compra_abiertas"})
        completos = exc.get_full_details()
        self.assertEqual(completos["ordenes_compra"]["message"], exc.detail["ordenes_compra"])
        self.assertEqual(completos["ordenes_compra_bloqueantes"]["message"], [{"id": oc.pk, "folio": None, "estatus": 1}])


def pedido_trazabilidad_url(pedido_id):
    return f"/api/v1/ventas/pedidos/{pedido_id}/trazabilidad/"


class PedidoCancelarCascada1407Tests(TestCase):
    """#1407: la cascada de ``POST pedidos/{id}/cancelar/`` (#1357, #1403-#1405) que
    ``PedidoReglasEstatusTests`` no cubre: las OC autorizadas o en recepción quedan
    marcadas (``pedido_cancelado``, historial y bitácora), salvo las que cubren otro
    pedido vivo, y las pre-órdenes del pedido se cancelan liberando sus necesidades.
    Usa el fixture de ``PedidoReglasEstatusTests``."""

    setUp = PedidoReglasEstatusTests.setUp
    _client = PedidoReglasEstatusTests._client
    _cancelar = PedidoReglasEstatusTests._cancelar

    @classmethod
    def setUpTestData(cls):
        PedidoReglasEstatusTests.setUpTestData.__func__(cls)

    def _otro_pedido(self, estatus=3, **extra):
        return Pedido.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente, moneda=self.moneda,
            persona_pagos="Pagos", correo_facturas="p@acme.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03", estatus=estatus, **extra,
        )

    def _oc(self, estatus, folio, pedido=None, pedidos=(), **extra):
        from compras.models import OrdenCompra

        oc = OrdenCompra.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, moneda=self.moneda, usuario=self.mesa,
            fecha_oc=timezone.localdate(), estatus=estatus, folio=folio, pedido=pedido, **extra,
        )
        if pedidos:
            oc.pedidos.set(pedidos)
        return oc

    def test_oc_autorizadas_y_en_recepcion_quedan_marcadas_con_historial_y_bitacora(self):
        from auditoria.models import BitacoraDocumento
        from compras.models import OrdenCompra

        E = OrdenCompra.EstatusOrdenCompra
        autorizada = self._oc(E.AUTORIZADA, "OC-1407-A", pedido=self.pedido)
        parcial = self._oc(E.PARCIALMENTE_RECIBIDA, "OC-1407-P", pedidos=[self.pedido])  # por la M2M
        intactas = [
            self._oc(E.RECIBIDA, "OC-1407-R", pedido=self.pedido),
            self._oc(E.CANCELADA, "OC-1407-C", pedido=self.pedido),
            self._oc(E.AUTORIZADA, "OC-1407-B", pedido=self.pedido, activo=False),  # dada de baja
            self._oc(E.AUTORIZADA, "OC-1407-O", pedido=self._otro_pedido()),  # de otro pedido
        ]

        resp = self._cancelar(self.mesa)

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["ordenes_compra_marcadas"], [
            {"id": autorizada.pk, "folio": "OC-1407-A"}, {"id": parcial.pk, "folio": "OC-1407-P"},
        ])
        self.pedido.refresh_from_db()
        razon = f"Pedido {self.pedido.folio or self.pedido.pk} cancelado"
        for oc, estatus in ((autorizada, E.AUTORIZADA), (parcial, E.PARCIALMENTE_RECIBIDA)):
            with self.subTest(oc=oc.folio):
                oc.refresh_from_db()
                # El estatus no cambia: compras decide qué hacer con ella.
                self.assertEqual(
                    (oc.pedido_cancelado, oc.pedido_cancelado_origen_id, oc.estatus), (True, self.pedido.pk, estatus)
                )
                self.assertIsNotNone(oc.fecha_pedido_cancelado)
                # #1404: con renglón de historial (el ``update()`` no lo dejaba).
                historia = oc.history.order_by("-history_id").first()
                self.assertEqual(
                    (historia.history_type, historia.history_user_id, historia.history_change_reason,
                     historia.pedido_cancelado),
                    ("~", self.mesa.pk, razon, True),
                )
                renglon = BitacoraDocumento.objects.get(
                    tipo_documento="orden_compra", documento_id=str(oc.pk), estatus_codigo="PEDIDO_CANCELADO",
                )
                self.assertEqual(
                    (renglon.estatus_nuevo, renglon.origen_tipo, renglon.origen_id, renglon.usuario_id),
                    ("Pedido cancelado", "pedido", self.pedido.pk, self.mesa.pk),
                )
        for oc in intactas:
            with self.subTest(oc=oc.folio):
                oc.refresh_from_db()
                self.assertEqual(
                    (oc.pedido_cancelado, oc.fecha_pedido_cancelado, oc.pedido_cancelado_origen_id), (False, None, None)
                )
                self.assertFalse(BitacoraDocumento.objects.filter(
                    tipo_documento="orden_compra", documento_id=str(oc.pk), estatus_codigo="PEDIDO_CANCELADO",
                ).exists())

    def test_oc_que_cubre_otro_pedido_vivo_no_se_marca(self):
        """#1403: compras la sigue necesitando para el otro pedido (por la FK o por la
        M2M). Si el otro ya está cancelado, sí se marca."""
        from compras.models import OrdenCompra

        E = OrdenCompra.EstatusOrdenCompra
        vivo = self._otro_pedido()
        cancelado = self._otro_pedido(estatus=Pedido.ESTATUS_CANCELADO, activo=False)
        self._oc(E.AUTORIZADA, "OC-1403-1", pedido=vivo, pedidos=[self.pedido])
        self._oc(E.AUTORIZADA, "OC-1403-2", pedido=self.pedido, pedidos=[vivo])
        marcada = self._oc(E.AUTORIZADA, "OC-1403-3", pedido=self.pedido, pedidos=[cancelado])

        resp = self._cancelar(self.mesa)

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["ordenes_compra_marcadas"], [{"id": marcada.pk, "folio": "OC-1403-3"}])
        self.assertEqual(
            dict(OrdenCompra.objects.filter(folio__startswith="OC-1403").values_list("folio", "pedido_cancelado")),
            {"OC-1403-1": False, "OC-1403-2": False, "OC-1403-3": True},
        )

    def test_pre_ordenes_del_pedido_se_cancelan_y_liberan_sus_necesidades(self):
        from compras.models import NecesidadCompra
        from produccion.models import PreOrdenEvento, PreOrdenProduccion

        P, N = PreOrdenProduccion.Estatus, NecesidadCompra.Estatus
        producto = Producto.objects.create(tipo=_tipo_producto(), empresa=self.empresa, nombre="Tela 1407")
        del_pedido = dict(empresa=self.empresa, sucursal=self.sucursal, pedido=self.pedido)
        abierta = PreOrdenProduccion.objects.create(estatus=P.EN_COMPRA, **del_pedido)
        # #1405: convertida cuya OP ya no existe, y convertida con la OP cancelada.
        sin_op = PreOrdenProduccion.objects.create(estatus=P.CONVERTIDA, **del_pedido)
        op_cancelada = OrdenProduccion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, folio_op="OP-1407", pedido=self.pedido,
            estatus_op=OrdenProduccion.EstatusOrdenProduccion.CANCELADO,
        )
        con_op_cancelada = PreOrdenProduccion.objects.create(estatus=P.CONVERTIDA, op=op_cancelada, **del_pedido)
        ya_cancelada = PreOrdenProduccion.objects.create(estatus=P.CANCELADA, **del_pedido)
        ajena = PreOrdenProduccion.objects.create(
            estatus=P.EN_COMPRA, empresa=self.empresa, sucursal=self.sucursal, pedido=self._otro_pedido(),
        )

        def necesidad(pre, estatus):
            return NecesidadCompra.objects.create(
                empresa=self.empresa, sucursal=self.sucursal, producto=producto, cantidad=Decimal("5"),
                pre_orden=pre, pedido=pre.pedido, estatus=estatus,
            )

        necesidades = {
            necesidad(abierta, N.PENDIENTE).pk: N.CANCELADA,
            necesidad(abierta, N.PENDIENTE).pk: N.CANCELADA,
            necesidad(abierta, N.EN_OC).pk: N.HUERFANA,  # ya en una OC: compras decide
            necesidad(abierta, N.RECIBIDA).pk: N.RECIBIDA,
            necesidad(ajena, N.PENDIENTE).pk: N.PENDIENTE,
        }

        resp = self._cancelar(self.mesa, motivo="Cliente canceló")

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(sorted(resp.json()["pre_ordenes_canceladas"], key=lambda p: p["id"]), [
            {"id": abierta.pk, "necesidades_liberadas": 2, "necesidades_huerfanas": 1},
            {"id": sin_op.pk, "necesidades_liberadas": 0, "necesidades_huerfanas": 0},
            {"id": con_op_cancelada.pk, "necesidades_liberadas": 0, "necesidades_huerfanas": 0},
        ])
        self.assertEqual(
            dict(PreOrdenProduccion.objects.filter(
                pk__in=[abierta.pk, sin_op.pk, con_op_cancelada.pk, ya_cancelada.pk, ajena.pk],
            ).values_list("pk", "estatus")),
            {abierta.pk: P.CANCELADA, sin_op.pk: P.CANCELADA, con_op_cancelada.pk: P.CANCELADA,
             ya_cancelada.pk: P.CANCELADA, ajena.pk: P.EN_COMPRA},
        )
        self.assertEqual(
            dict(NecesidadCompra.objects.filter(pk__in=necesidades).values_list("pk", "estatus")), necesidades
        )
        evento = PreOrdenEvento.objects.get(pre_orden=abierta, evento=PreOrdenEvento.Evento.CANCELADA)
        self.assertEqual(
            (evento.usuario_id, evento.descripcion),
            (self.mesa.pk, "2 necesidad(es) liberada(s), 1 huérfana(s) en OC. Motivo: pedido cancelado: Cliente canceló"),
        )
        # La que ya estaba cancelada no se toca.
        self.assertFalse(PreOrdenEvento.objects.filter(pre_orden=ya_cancelada).exists())
        evento = AuditoriaEvento.objects.get(
            modulo="ventas", accion="CANCELAR", tabla="pedidos", id_registro=str(self.pedido.pk),
        )
        self.assertEqual(
            {p["id"] for p in evento.despues_json["pre_ordenes_canceladas"]},
            {abierta.pk, sin_op.pk, con_op_cancelada.pk},
        )



class PedidoTrazabilidadTests(TestCase):
    """``GET /pedidos/{id}/trazabilidad/``: paso actual, avance y semáforo.

    Todo derivado de producción, WMS y finanzas (ver
    ``ventas.services.trazabilidad_service``).
    """

    @classmethod
    def setUpTestData(cls):
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="Acme SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="MTY")
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente Acme")
        cls.usuario = Usuario.objects.create(
            username="op@acme.test", email="op@acme.test",
            empresa=cls.empresa, sucursal_default=cls.sucursal,
        )
        # Un operador de WMS: abre el pedido (``/orders/[id]``) desde su pantalla (#1740).
        _lectura_pedidos(cls.usuario, clave="R-WMS-PEDIDOS")
        cls.admin = Usuario.objects.create(
            username="admin@acme.test", email="admin@acme.test",
            empresa=cls.empresa, sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.talla = Talla.objects.create(nombre="M")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera")
        cls.almacen = Almacen.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, codigo="ALM", nombre="Almacen",
        )

    def setUp(self):
        self._folio = 0

    def _siguiente(self, prefijo):
        self._folio += 1
        return f"{prefijo}-{self._folio:05d}"

    def _pedido(self, cantidad=10, clasificacion="D", dias_confirmado=1, **flags):
        pedido = Pedido.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente,
            moneda=self.moneda, folio=self._siguiente("P"), estatus=3,
            clasificacion=clasificacion,
            fecha_confirmacion=timezone.now() - timedelta(days=dias_confirmado),
            persona_pagos="Pagos", correo_facturas="pagos@acme.test",
            telefono_pagos="8100000000", forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        detalle = PedidoDetalle.objects.create(pedido=pedido, producto=self.producto)
        PedidoDetalleTalla.objects.create(
            pedido_detalle=detalle, talla=self.talla, cantidad=cantidad, **flags
        )
        return pedido

    def _ob(self, pedido, cantidad=10, estatus=OrdenesBordado.EstatusBordado.BORDANDO, avance=0, **extra):
        ob = OrdenesBordado.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pedido=pedido,
            folio_bordado=self._siguiente("OB"), estatus_bordado=estatus, **extra,
        )
        OrdenBordadoDetalle.objects.create(
            ob=ob, pedido_detalle=pedido.detalles.get(), producto=self.producto, cantidad=cantidad,
        )
        if avance:
            BordadoAvances.objects.create(ob=ob, cantidad_bordada=avance, usuario=self.usuario)
        return ob

    def _picking(self, pedido, cantidad):
        picking = Picking.objects.create(
            folio=self._siguiente("PK"), empresa=self.empresa, sucursal=self.sucursal,
            pedido=pedido, operador=self.usuario, usuario=self.usuario, almacen=self.almacen,
        )
        detalle = pedido.detalles.get()
        return PickingDetalle.objects.create(
            picking=picking, pedido_detalle=detalle, pedido_detalle_talla=detalle.tallas.get(),
            producto=self.producto, cantidad_solicitada=cantidad, cantidad_asignada=cantidad,
        )

    def _empacar(self, picking_detalle, cantidad, despachar=False):
        picking = picking_detalle.picking
        packing = Packing.objects.create(
            folio=self._siguiente("PA"), empresa=self.empresa, sucursal=self.sucursal,
            pedido=picking.pedido, picking=picking, operador=self.usuario, usuario=self.usuario,
        )
        packing_detalle = PackingDetalle.objects.create(
            packing=packing, picking_detalle=picking_detalle, cantidad_empacada=cantidad,
        )
        if despachar:
            despacho = Despacho.objects.create(packing=packing)
            DespachoDetalle.objects.create(despacho=despacho, packing_detalle=packing_detalle)

    def _factura(self, pedido, total="1000", saldo="250", piezas=None):
        factura = Factura.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente,
            moneda=self.moneda, pedido=pedido, estatus=Factura.FacturaStatus.EMITIDA,
            total=Decimal(total),
        )
        if piezas:
            FacturaDetalle.objects.create(
                factura=factura, pedido_detalle=pedido.detalles.get(),
                producto=self.producto, cantidad=piezas,
            )
        CuentaPorCobrar.objects.create(
            empresa=self.empresa, cliente=self.cliente, factura=factura,
            total=Decimal(total), saldo=Decimal(saldo),
        )

    def _get(self, pedido, user=None):
        client = APIClient()
        client.force_authenticate(user=user or self.admin)
        return client.get(pedido_trazabilidad_url(pedido.pk))

    def _data(self, pedido, user=None):
        resp = self._get(pedido, user)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    @staticmethod
    def _paso(data, clave):
        return next(p for p in data["pasos"] if p["clave"] == clave)

    @classmethod
    def _proceso(cls, data, clave):
        return next(p for p in cls._paso(data, "maquila")["procesos"] if p["clave"] == clave)

    # --- forma ------------------------------------------------------------

    def test_todos_los_pasos_traen_las_mismas_llaves(self):
        data = self._data(self._pedido())
        self.assertEqual(
            [p["clave"] for p in data["pasos"]],
            ["confirmado", "programado", "surtido", "maquila", "empacado", "embarcado"],
        )
        for paso in data["pasos"]:
            self.assertTrue({"clave", "label", "estado", "pct", "hecho", "total"} <= set(paso))
        for proceso in self._paso(data, "maquila")["procesos"]:
            self.assertTrue(
                {"clave", "label", "estado", "pct", "hecho", "total", "sin_orden", "ordenes"}
                <= set(proceso)
            )

    def test_pedido_de_stock_sin_procesos(self):
        data = self._data(self._pedido(cantidad=10))
        self.assertEqual(data["pedido"]["total_piezas"], 10)
        self.assertEqual(self._paso(data, "maquila")["estado"], "no_aplica")
        self.assertEqual(data["resumen"]["paso_actual"], "confirmado")
        self.assertEqual(data["resumen"]["semaforo"], "verde")

    # --- maquila ----------------------------------------------------------

    def test_bordado_parcial_mide_piezas_bordadas(self):
        pedido = self._pedido(cantidad=10, lleva_bordado=True)
        ob = self._ob(pedido, cantidad=10, avance=4)
        data = self._data(pedido)
        bordado = self._proceso(data, "bordado")
        self.assertEqual(bordado["estado"], "en_proceso")
        self.assertEqual(bordado["pct"], 40.0)
        self.assertEqual(bordado["ordenes"][0]["folio"], ob.folio_bordado)
        self.assertEqual(self._paso(data, "maquila")["pct"], 40.0)
        self.assertEqual(data["resumen"]["paso_actual"], "maquila")

    def test_ob_finalizada_sin_avances_cuenta_completa(self):
        pedido = self._pedido(cantidad=10, lleva_bordado=True)
        self._ob(pedido, cantidad=10, estatus=OrdenesBordado.EstatusBordado.FINALIZADO)
        self.assertEqual(self._proceso(self._data(pedido), "bordado")["estado"], "completo")

    def test_ob_detenida_pone_amarillo(self):
        pedido = self._pedido(cantidad=10, lleva_bordado=True)
        ob = self._ob(pedido, estatus=OrdenesBordado.EstatusBordado.DETENIDO)
        data = self._data(pedido)
        self.assertEqual(self._proceso(data, "bordado")["estado"], "detenido")
        self.assertEqual(data["resumen"]["semaforo"], "amarillo")
        self.assertIn(f"{ob.folio_bordado} detenida", data["resumen"]["motivos"])

    def test_ob_dada_de_baja_no_cuenta(self):
        pedido = self._pedido(cantidad=10, lleva_bordado=True)
        self._ob(pedido, estatus=OrdenesBordado.EstatusBordado.FINALIZADO, activo=False)
        bordado = self._proceso(self._data(pedido), "bordado")
        self.assertEqual(bordado["pct"], 0.0)
        self.assertEqual(bordado["ordenes"], [])
        self.assertEqual(bordado["sin_orden"], 10)

    def test_piezas_sin_orden_generan_motivo(self):
        # D = 28-42 días; a 20 días ya pasó el 25% del plazo.
        pedido = self._pedido(cantidad=10, dias_confirmado=20, lleva_reflejante=True)
        data = self._data(pedido)
        self.assertEqual(self._proceso(data, "reflejante")["sin_orden"], 10)
        self.assertIn("10 pzs de reflejante sin orden de trabajo", data["resumen"]["motivos"])

    def test_op_avanza_por_hitos_de_ruta_critica(self):
        pedido = self._pedido()
        op = OrdenProduccion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pedido=pedido, folio_op="OP-1",
            estatus_op=OrdenProduccion.EstatusOrdenProduccion.BORDANDO,
        )
        # La trazabilidad lee ``OrdenProduccionPedido`` (#1086); la API lo crea con el principal.
        OrdenProduccionPedido.objects.create(op=op, pedido=pedido)
        OrdenProduccionRutaCritica.objects.create(
            op=op, kit_completo=True, fecha_trazo=timezone.localdate(),
        )
        op_proceso = self._proceso(self._data(pedido), "op")
        self.assertEqual(op_proceso["estado"], "en_proceso")
        self.assertEqual(op_proceso["pct"], 40.0)  # 2 de 5 (EC-1130: sin paquete técnico)

    # --- almacén y finanzas -----------------------------------------------

    def test_surtido_empacado_embarcado_y_facturado(self):
        pedido = self._pedido(cantidad=10)
        self._empacar(self._picking(pedido, 10), 6, despachar=True)
        self._factura(pedido, total="1000", saldo="250", piezas=5)
        data = self._data(pedido)
        self.assertEqual(self._paso(data, "surtido")["pct"], 100.0)
        self.assertEqual(self._paso(data, "empacado")["pct"], 60.0)
        self.assertEqual(self._paso(data, "embarcado")["pct"], 60.0)
        self.assertEqual(data["resumen"]["paso_actual"], "embarcado")
        self.assertEqual(data["resumen"]["facturado_pct"], 50.0)
        self.assertEqual(data["resumen"]["cobrado_pct"], 75.0)

    def test_facturado_sin_cfdi_cancelado_ante_el_sat(self):
        # #1302: un CFDI cancelado ante el SAT ya no es comprobante vigente; una
        # cancelación solo solicitada sí cuenta (el CFDI sigue vigente).
        pedido = self._pedido(cantidad=10)
        self._factura(pedido, piezas=5)
        Factura.objects.filter(pedido=pedido).update(cfdi_cancelado=True)
        self._factura(pedido, piezas=2)
        Factura.objects.filter(pedido=pedido, cfdi_cancelado=False).update(cfdi_cancelacion_solicitada=True)
        self.assertEqual(self._data(pedido)["resumen"]["facturado_pct"], 20.0)

    def test_cobrado_oculto_sin_permiso_de_contabilidad(self):
        pedido = self._pedido()
        self._factura(pedido, total="100", saldo="0")
        self.assertEqual(self._data(pedido, self.admin)["resumen"]["cobrado_pct"], 100.0)
        self.assertIsNone(self._data(pedido, self.usuario)["resumen"]["cobrado_pct"])

    def test_paso_actual_no_se_queda_en_programado(self):
        pedido = self._pedido(cantidad=10)  # sin programación
        self._empacar(self._picking(pedido, 10), 10)
        data = self._data(pedido)
        self.assertEqual(self._paso(data, "programado")["estado"], "pendiente")
        self.assertEqual(data["resumen"]["paso_actual"], "empacado")

    # --- semáforo ---------------------------------------------------------

    def test_embarcado_completo_es_terminado(self):
        pedido = self._pedido(cantidad=10)
        self._empacar(self._picking(pedido, 10), 10, despachar=True)
        self.assertEqual(self._data(pedido)["resumen"]["semaforo"], "terminado")

    def test_vencido_es_rojo(self):
        pedido = self._pedido(clasificacion="A", dias_confirmado=10)  # A = 2-5 días
        # El compromiso corre desde que se clasificó (a48b6f0c), no desde la confirmación.
        Pedido.objects.filter(pk=pedido.pk).update(fecha_clasificacion=timezone.localdate() - timedelta(days=10))
        data = self._data(pedido)
        self.assertEqual(data["resumen"]["semaforo"], "rojo")
        self.assertTrue(data["resumen"]["motivos"][0].startswith("Vencido desde"))
        self.assertLess(data["pedido"]["dias_restantes"], 0)

    def test_gris_sin_compromiso(self):
        cancelado = self._pedido()
        cancelado.estatus = Pedido.ESTATUS_CANCELADO
        cancelado.save(update_fields=["estatus"])
        for pedido in (cancelado, self._pedido(clasificacion=None), self._pedido(clasificacion="X")):
            self.assertEqual(self._data(pedido)["resumen"]["semaforo"], "gris")

    def test_compromiso_corre_desde_fecha_clasificacion(self):
        """a48b6f0c: el compromiso corre desde el día en que se clasificó; mover
        ``fecha_confirmacion`` no lo cambia, reclasificar sí."""
        pedido = self._pedido(clasificacion="A")
        pedido.fecha_confirmacion = timezone.now() + timedelta(days=3)
        pedido.save(update_fields=["fecha_confirmacion"])
        hoy = timezone.localdate()
        self.assertEqual(self._data(pedido)["pedido"]["fecha_compromiso"], (hoy + timedelta(days=5)).isoformat())
        pedido.clasificacion = "B"  # B = 5-8 días
        pedido.save(update_fields=["clasificacion"])
        self.assertEqual(self._data(pedido)["pedido"]["fecha_compromiso"], (hoy + timedelta(days=8)).isoformat())

    # --- scope y costo ----------------------------------------------------

    def test_pedido_de_otra_empresa_da_404(self):
        otra = Empresa.objects.create(codigo="globex", razon_social="Globex SA")
        intruso = Usuario.objects.create(username="b@globex.test", email="b@globex.test", empresa=otra)
        _lectura_pedidos(intruso)  # con el código (#1740), el alcance sigue dando 404
        self.assertEqual(self._get(self._pedido(), intruso).status_code, 404)

    def test_queries_constantes_sin_importar_ordenes(self):
        from ventas.services.trazabilidad_service import trazabilidad_pedido

        pedido = self._pedido(cantidad=30, lleva_bordado=True)
        with CaptureQueriesContext(connection) as vacio:
            trazabilidad_pedido(pedido)
        for _ in range(3):
            self._ob(pedido, cantidad=10, avance=5)
            self._empacar(self._picking(pedido, 10), 5, despachar=True)
        with CaptureQueriesContext(connection) as lleno:
            trazabilidad_pedido(pedido)
        self.assertEqual(len(vacio), len(lleno))


class PedidoDocumentosTests(TestCase):
    """``GET /pedidos/{id}/documentos/`` (vista 360, EC-916): cada bloque solo de
    la empresa del pedido, TR por ``Transferencia.picking``, ``moneda_codigo`` en
    facturas y cobros y el ``total`` de las SM solo con ``R-PRODUCCION-COSTOS``.

    Reusa los datos y helpers de ``PedidoTrazabilidadTests``; añade una empresa B
    cuyos documentos apuntan (como dato legado) a pedidos de la empresa A.
    """

    @classmethod
    def setUpTestData(cls):
        from nucleo.models import SatFormaPago, SatMetodoPago, SatRegimenFiscal
        from terceros.models import Proveedor

        PedidoTrazabilidadTests.setUpTestData.__func__(cls)
        cls.usd = Moneda.objects.create(codigo_iso="USD", nombre="Dolar")
        cls.empresa_b = Empresa.objects.create(codigo="beta", razon_social="Beta SA")
        cls.sucursal_b = Sucursal.objects.create(empresa=cls.empresa_b, codigo="GDL", nombre="GDL")
        cls.cliente_b = Cliente.objects.create(empresa=cls.empresa_b, nombre="Cliente Beta")
        cls.almacen_b = Almacen.objects.create(
            empresa=cls.empresa_b, sucursal=cls.sucursal_b, codigo="ALM-B", nombre="Almacen B",
        )
        cls.almacen2 = Almacen.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, codigo="APA", nombre="Apartados",
        )
        cls.costos = Usuario.objects.create(
            username="costos@acme.test", email="costos@acme.test",
            empresa=cls.empresa, sucursal_default=cls.sucursal,
        )
        for clave in ("R-PRODUCCION-COSTOS", "R-PRODUCCION-OP"):
            UsuarioPermiso.objects.create(
                usuario=cls.costos, permiso=_permiso(clave), tipo=UsuarioPermiso.TIPO_GRANT, empresa=cls.empresa,
            )
        cls.maquilero = Proveedor.objects.create(
            empresa=cls.empresa, nombre="Maquila SA", es_maquilero=True, moneda=cls.moneda,
            sat_regimen_fiscal=SatRegimenFiscal.objects.get_or_create(
                codigo="601", defaults={"descripcion": "General de Ley"})[0],
            sat_forma_pago=SatFormaPago.objects.get_or_create(
                codigo="03", defaults={"descripcion": "Transferencia"})[0],
            sat_metodo_pago=SatMetodoPago.objects.get_or_create(
                codigo="PUE", defaults={"descripcion": "Pago en una sola exhibición"})[0],
        )

    setUp = PedidoTrazabilidadTests.setUp
    _siguiente = PedidoTrazabilidadTests._siguiente
    _pedido = PedidoTrazabilidadTests._pedido
    _ob = PedidoTrazabilidadTests._ob

    # --- helpers -----------------------------------------------------------

    def _data(self, pedido, user=None):
        client = APIClient()
        client.force_authenticate(user=user or self.admin)
        resp = client.get(f"/api/v1/ventas/pedidos/{pedido.pk}/documentos/")
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def _factura(self, pedido, empresa=None, activo=True):
        empresa = empresa or self.empresa
        b = empresa == self.empresa_b
        factura = Factura.objects.create(
            empresa=empresa, sucursal=self.sucursal_b if b else self.sucursal,
            cliente=self.cliente_b if b else self.cliente, moneda=self.moneda, pedido=pedido,
            folio=self._siguiente("F"), estatus=Factura.FacturaStatus.EMITIDA, total=Decimal("100"),
            activo=activo,
        )
        CuentaPorCobrar.objects.create(
            empresa=empresa, cliente=factura.cliente, factura=factura,
            total=Decimal("100"), saldo=Decimal("100"),
        )
        return factura

    def _cobro(self, factura, empresa=None, moneda=None, **extra):
        from finanzas.models import Banco, Cobro, CobroDetalle, CuentaBancaria

        empresa = empresa or factura.empresa
        cuenta = CuentaBancaria.objects.create(
            empresa=empresa, banco=Banco.objects.create(empresa=empresa, nombre="Banco"), moneda=self.moneda,
        )
        # Con líneas, la sucursal del cobro es la de sus facturas (EC-874); sin ella
        # solo lo veía quien no está acotado por sucursal (#1078).
        extra.setdefault("sucursal", factura.sucursal)
        cobro = Cobro.objects.create(
            empresa=empresa, cliente=factura.cliente, cuenta_bancaria=cuenta, moneda=moneda,
            folio=self._siguiente("C"), **extra,
        )
        CobroDetalle.objects.create(
            cobro=cobro, cxc=factura.cuentas_por_cobrar.get(), importe_aplicado=Decimal("10"),
        )
        return cobro

    def _picking(self, pedido, empresa=None):
        b = empresa == self.empresa_b
        return Picking.objects.create(
            folio=self._siguiente("PK"), empresa=empresa or self.empresa,
            sucursal=self.sucursal_b if b else self.sucursal, pedido=pedido, operador=self.usuario,
            usuario=self.usuario, almacen=self.almacen_b if b else self.almacen,
        )

    def _tr(self, picking=None, observaciones="", empresa=None):
        from wms.models import Transferencia

        b = empresa == self.empresa_b
        tr = Transferencia.objects.create(
            empresa=empresa or self.empresa, sucursal=self.sucursal_b if b else self.sucursal,
            almacen_origen=self.almacen_b if b else self.almacen,
            almacen_destino=self.almacen_b if b else self.almacen2,
            folio=self._siguiente("TR"), usuario=self.usuario, observaciones=observaciones, picking=picking,
        )
        MovimientoInventario.objects.create(
            empresa=tr.empresa, sucursal=tr.sucursal, usuario=self.usuario, transferencia=tr,
        )
        return tr

    def _sm(self, pedido, total="123.45"):
        from produccion.models import SalidaMaquila

        return SalidaMaquila.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, ob=self._ob(pedido),
            centro_confeccion=self.maquilero, folio=self._siguiente("SM"),
            fecha_envio=timezone.localdate(), total=Decimal(total),
        )

    # --- facturas y cobros ---------------------------------------------------

    def test_oc_con_saldo_cerrado_se_distingue_sin_consultas_por_fila(self):
        """#1954: llega como "Recibida", igual que una completa; ``saldo_cerrado`` lo dice."""
        from compras.models import OrdenCompra

        pedido = self._pedido()

        def oc(cerrado):
            return OrdenCompra.objects.create(
                pedido=pedido, folio=self._siguiente("OC"), empresa=self.empresa, sucursal=self.sucursal,
                proveedor=self.maquilero, moneda=self.moneda, usuario=self.usuario, fecha_oc=timezone.localdate(),
                estatus=OrdenCompra.EstatusOrdenCompra.RECIBIDA, saldo_cerrado=cerrado,
            ).pk

        def consultar():
            with CaptureQueriesContext(connection) as consultas:
                data = self._data(pedido)
            return data, len(consultas)

        cerrada = oc(True)
        _, con_una = consultar()
        completa = oc(False)
        data, con_dos = consultar()
        self.assertEqual({o["id"]: o["saldo_cerrado"] for o in data["ordenes_compra"]}, {cerrada: True, completa: False})
        self.assertEqual({o["estatus_label"] for o in data["ordenes_compra"]}, {"Recibida"})
        self.assertEqual(con_una, con_dos)
        self.assertNotIn("saldo_cerrado", (data["cotizaciones"] or [{}])[0])

    def test_factura_y_cobro_de_otra_empresa_no_aparecen(self):
        """#1203: una factura de B que apunta al pedido de A no es de A."""
        pedido = self._pedido()
        propia = self._factura(pedido)
        cobro = self._cobro(propia)
        ajena = self._factura(pedido, empresa=self.empresa_b)
        self._cobro(ajena)
        data = self._data(pedido)
        self.assertEqual([f["id"] for f in data["facturas"]], [propia.pk])
        self.assertEqual([c["cobro_id"] for c in data["cobros"]], [cobro.pk])

    def test_cobro_de_otra_empresa_sobre_factura_propia_no_aparece(self):
        pedido = self._pedido()
        factura = self._factura(pedido)
        self._cobro(factura, empresa=self.empresa_b)
        self.assertEqual(self._data(pedido)["cobros"], [])

    def test_cobros_cancelados_inactivos_o_de_factura_inactiva_no_aparecen(self):
        from finanzas.models import Cobro

        pedido = self._pedido()
        factura = self._factura(pedido)
        vigente = self._cobro(factura)
        self._cobro(factura, estatus=Cobro.Estatus.CANCELADO)
        self._cobro(factura, activo=False)
        self._cobro(self._factura(pedido, activo=False))
        data = self._data(pedido)
        self.assertEqual([c["cobro_id"] for c in data["cobros"]], [vigente.pk])
        self.assertEqual([f["id"] for f in data["facturas"]], [factura.pk])

    def test_moneda_codigo_en_facturas_y_cobros(self):
        pedido = self._pedido()
        factura = self._factura(pedido)
        en_usd = self._cobro(factura, moneda=self.usd)
        sin_moneda = self._cobro(factura)  # cobro previo a EC-537: la de su cuenta
        data = self._data(pedido)
        self.assertEqual(data["facturas"][0]["moneda_codigo"], "MXN")
        monedas = {c["cobro_id"]: c["moneda_codigo"] for c in data["cobros"]}
        self.assertEqual(monedas, {en_usd.pk: "USD", sin_moneda.pk: "MXN"})

    def test_sin_contabilidad_facturas_y_cobros_en_null(self):
        pedido = self._pedido()
        self._cobro(self._factura(pedido))
        data = self._data(pedido, self.usuario)
        self.assertIsNone(data["facturas"])
        self.assertIsNone(data["cobros"])

    def _con_grants(self, username, *claves):
        """Usuario con ``claves`` y el código de una pantalla que abre ``/orders/[id]``
        (``R-WMS-PEDIDOS``): sin uno, ``documentos/`` responde 403 (#1740)."""
        user = Usuario.objects.create(
            username=username, email=username, empresa=self.empresa, sucursal_default=self.sucursal,
        )
        for clave in dict.fromkeys(("R-WMS-PEDIDOS", *claves)):
            UsuarioPermiso.objects.create(
                usuario=user, permiso=_permiso(clave), tipo=UsuarioPermiso.TIPO_GRANT, empresa=self.empresa,
            )
        return user

    def test_cada_seccion_con_el_permiso_de_su_modulo(self):
        """#1243: facturas con ``R-CONTABILIDAD-FACTURACION``, cobros con
        ``R-CONTABILIDAD-CXC`` (o ``R-CONTABILIDAD`` para ambas) y SM con
        ``R-PRODUCCION-OP``; sin el permiso, null (estos usuarios no tienen
        departamento con importes; con él, ver #1310)."""
        pedido = self._pedido(lleva_bordado=True)
        cobro = self._cobro(self._factura(pedido))
        sm = self._sm(pedido)

        data = self._data(pedido, self._con_grants("fact@acme.test", "R-CONTABILIDAD-FACTURACION"))
        self.assertEqual(len(data["facturas"]), 1)
        self.assertIsNone(data["cobros"])
        self.assertIsNone(data["salidas_maquila"])

        data = self._data(pedido, self._con_grants("cxc@acme.test", "R-CONTABILIDAD-CXC"))
        self.assertIsNone(data["facturas"])
        self.assertEqual([c["cobro_id"] for c in data["cobros"]], [cobro.pk])

        data = self._data(pedido, self._con_grants("conta@acme.test", "R-CONTABILIDAD"))
        self.assertEqual((len(data["facturas"]), len(data["cobros"])), (1, 1))

        # ``op@acme.test`` ya es ``self.usuario`` (fixture de trazabilidad).
        data = self._data(pedido, self._con_grants("produccion-op@acme.test", "R-PRODUCCION-OP"))
        self.assertEqual([s["id"] for s in data["salidas_maquila"]], [sm.pk])
        self.assertIsNone(data["salidas_maquila"][0]["total"])

        data = self._data(pedido, self.usuario)
        self.assertIsNone(data["salidas_maquila"])

    def test_no_resuelve_claves_de_departamento(self):
        """#1259: una sola resolución de permisos por petición (``permisos_efectivos``)."""
        pedido = self._pedido()
        self._cobro(self._factura(pedido))
        user = self._con_grants("solo@acme.test", "R-CONTABILIDAD")
        with patch("nucleo.importes.claves_departamento_usuario", side_effect=AssertionError("#1259")):
            self.assertEqual(len(self._data(pedido, user)["facturas"]), 1)

    def test_sm_movimientos_facturas_y_cobros_solo_de_sus_sucursales(self):
        """#1243: como en su módulo, quien no es admin solo ve lo de sus sucursales;
        un cobro con una línea de una factura de otra sucursal no se ve (#1078)."""
        from produccion.models import SalidaMaquila

        otra = Sucursal.objects.create(empresa=self.empresa, codigo="SLT", nombre="SLT")  # MTY es la del fixture
        pedido = self._pedido(lleva_bordado=True)
        sm = self._sm(pedido)
        sm_ajena = self._sm(pedido)
        SalidaMaquila.objects.filter(pk=sm_ajena.pk).update(sucursal=otra)
        factura = self._factura(pedido)
        ajena = self._factura(pedido)
        Factura.objects.filter(pk=ajena.pk).update(sucursal=otra)
        cobro = self._cobro(factura)
        cobro_ajeno = self._cobro(ajena)
        mov = MovimientoInventario.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, usuario=self.usuario, pedido=pedido,
        )
        mov_ajeno = MovimientoInventario.objects.create(
            empresa=self.empresa, sucursal=otra, usuario=self.usuario, pedido=pedido,
        )
        todo = ("R-CONTABILIDAD", "R-PRODUCCION-OP")

        data = self._data(pedido, self._con_grants("suc@acme.test", *todo))
        self.assertEqual([s["id"] for s in data["salidas_maquila"]], [sm.pk])
        self.assertEqual([f["id"] for f in data["facturas"]], [factura.pk])
        self.assertEqual([c["cobro_id"] for c in data["cobros"]], [cobro.pk])
        self.assertEqual([m["id"] for m in data["movimientos_inventario"]], [mov.pk])

        data = self._data(pedido, self.admin)
        self.assertEqual([s["id"] for s in data["salidas_maquila"]], [sm.pk, sm_ajena.pk])
        self.assertEqual([f["id"] for f in data["facturas"]], [factura.pk, ajena.pk])
        self.assertEqual([c["cobro_id"] for c in data["cobros"]], [cobro.pk, cobro_ajeno.pk])
        self.assertEqual([m["id"] for m in data["movimientos_inventario"]], [mov.pk, mov_ajeno.pk])

    def test_oc_de_todos_los_pedidos_que_surte(self):
        """#1263: la OC cuenta en cada pedido que surte (M2M ``pedidos``), no solo en
        su primero (FK ``pedido``); una OC vieja con solo la FK también."""
        from compras.models import OrdenCompra

        primero, segundo, tercero = self._pedido(), self._pedido(), self._pedido()
        base = {
            "empresa": self.empresa, "sucursal": self.sucursal, "moneda": self.moneda,
            "usuario": self.usuario, "fecha_oc": timezone.localdate(),
        }
        oc = OrdenCompra.objects.create(pedido=primero, folio=self._siguiente("OC"), **base)
        oc.pedidos.set([primero, segundo])
        solo_fk = OrdenCompra.objects.create(pedido=tercero, folio=self._siguiente("OC"), **base)

        for pedido, esperadas in ((primero, [oc.pk]), (segundo, [oc.pk]), (tercero, [solo_fk.pk])):
            self.assertEqual([o["id"] for o in self._data(pedido)["ordenes_compra"]], esperadas)
            client = APIClient()
            client.force_authenticate(user=self.admin)
            detalle = client.get(f"/api/v1/ventas/pedidos/{pedido.pk}/").json()
            self.assertEqual(
                [d["id"] for d in detalle["documentos"] if d["tipo"] == "orden_compra"], esperadas,
            )

    # --- movimientos de inventario ------------------------------------------

    def test_tr_ligada_por_fk_aparece_y_la_falsificada_no(self):
        pedido = self._pedido()
        picking = self._picking(pedido)
        propia = self._tr(picking=picking, observaciones=f"Traspaso del picking {picking.folio}")
        # Mismo texto que generaba el código, sin FK: en la misma empresa y en otra.
        self._tr(observaciones=f"Traslado del picking {picking.folio}")
        self._tr(observaciones=f"Traspaso del picking {picking.folio}", empresa=self.empresa_b)
        movimientos = self._data(pedido)["movimientos_inventario"]
        self.assertEqual([m["transferencia_folio"] for m in movimientos], [propia.folio])

    def test_tr_de_otra_empresa_ligada_al_picking_no_aparece(self):
        pedido = self._pedido()
        picking = self._picking(pedido)
        self._tr(picking=picking, empresa=self.empresa_b)
        self.assertEqual(self._data(pedido)["movimientos_inventario"], [])

    def test_movimiento_inactivo_o_de_otra_empresa_no_aparece(self):
        pedido = self._pedido()
        vigente = MovimientoInventario.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, usuario=self.usuario, pedido=pedido,
        )
        MovimientoInventario.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, usuario=self.usuario, pedido=pedido, activo=False,
        )
        MovimientoInventario.objects.create(
            empresa=self.empresa_b, sucursal=self.sucursal_b, usuario=self.usuario, pedido=pedido,
        )
        self.assertEqual([m["id"] for m in self._data(pedido)["movimientos_inventario"]], [vigente.pk])

    # --- salidas a maquila ---------------------------------------------------

    def test_total_de_sm_solo_con_permiso_de_costos(self):
        pedido = self._pedido(lleva_bordado=True)
        sm = self._sm(pedido)
        # Sin ``R-PRODUCCION-OP`` la sección entera es null (#1243): aquí se mide el total.
        sin = self._data(pedido, self._con_grants("op-sin-costos@acme.test", "R-PRODUCCION-OP"))["salidas_maquila"]
        self.assertEqual([s["id"] for s in sin], [sm.pk])
        self.assertIn("total", sin[0])
        self.assertIsNone(sin[0]["total"])
        for user in (self.costos, self.admin):
            con = self._data(pedido, user)["salidas_maquila"]
            self.assertEqual(Decimal(str(con[0]["total"])), Decimal("123.45"))

    # --- resto de bloques ----------------------------------------------------

    def test_bloques_de_otra_empresa_no_aparecen(self):
        """Datos legados de B que apuntan al pedido de A: ninguno sale."""
        from logistica.models import Envio
        from produccion.models import PreOrdenProduccion, SalidaMaquila
        from terceros.models import Transportista

        pedido = self._pedido(lleva_bordado=True)
        PreOrdenProduccion.objects.create(empresa=self.empresa_b, sucursal=self.sucursal_b, pedido=pedido)
        PreOrdenProduccion.objects.create(
            empresa=self.empresa_b, sucursal=self.sucursal_b,
        ).pedidos.add(pedido)
        picking_b = self._picking(pedido, empresa=self.empresa_b)
        packing_b = Packing.objects.create(
            folio=self._siguiente("PA"), empresa=self.empresa_b, sucursal=self.sucursal_b, pedido=pedido,
            picking=picking_b, operador=self.usuario, usuario=self.usuario,
        )
        Despacho.objects.create(packing=packing_b)
        Envio.objects.create(
            empresa=self.empresa_b, sucursal=self.sucursal_b, pedido=pedido,
            transportista=Transportista.objects.create(empresa=self.empresa_b),
        )
        sm = self._sm(pedido)
        SalidaMaquila.objects.filter(pk=sm.pk).update(empresa=self.empresa_b, sucursal=self.sucursal_b)

        data = self._data(pedido)
        for bloque in ("pre_ordenes", "salidas_maquila", "pickings", "despachos", "envios"):
            self.assertEqual(data[bloque], [], bloque)

    def test_bloques_propios_aparecen(self):
        from logistica.models import Envio
        from produccion.models import PreOrdenProduccion
        from terceros.models import Transportista

        pedido = self._pedido(lleva_bordado=True)
        PreOrdenProduccion.objects.create(empresa=self.empresa, sucursal=self.sucursal, pedido=pedido)
        picking = self._picking(pedido)
        packing = Packing.objects.create(
            folio=self._siguiente("PA"), empresa=self.empresa, sucursal=self.sucursal, pedido=pedido,
            picking=picking, operador=self.usuario, usuario=self.usuario,
        )
        Despacho.objects.create(packing=packing, guia="GUIA-1")
        Envio.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pedido=pedido,
            transportista=Transportista.objects.create(empresa=self.empresa),
        )
        self._sm(pedido)
        data = self._data(pedido)
        for bloque in ("pre_ordenes", "salidas_maquila", "pickings", "despachos", "envios"):
            self.assertEqual(len(data[bloque]), 1, bloque)
        self.assertEqual(data["despachos"][0]["guia"], "GUIA-1")
        self.assertEqual(data["despachos"][0]["packing_id"], packing.pk)  # EC-920
        self.assertEqual(data["despachos"][0]["packing_folio"], packing.folio)

    def test_despachos_traen_fecha_entrega(self):
        """EC-979: cada despacho trae ``fecha_entrega`` (null si no se entregó) para
        que Mesa de Control sepa cuál ya no se cancela; el de otra empresa que apunta
        al pedido no sale, entregado o no. Las consultas no crecen por despacho."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from django.utils.dateparse import parse_datetime

        pedido = self._pedido()

        def despacho(entregado, empresa=None):
            b = empresa == self.empresa_b
            packing = Packing.objects.create(
                folio=self._siguiente("PA"), empresa=empresa or self.empresa,
                sucursal=self.sucursal_b if b else self.sucursal, pedido=pedido,
                picking=self._picking(pedido, empresa=empresa), operador=self.usuario, usuario=self.usuario,
            )
            entrega = {"fecha_entrega": timezone.now(), "entregado_por": self.admin} if entregado else {}
            return Despacho.objects.create(packing=packing, guia=self._siguiente("G"), **entrega)

        pendiente = despacho(False)
        entregado = despacho(True)
        despacho(True, empresa=self.empresa_b)
        with CaptureQueriesContext(connection) as con_dos:
            data = self._data(pedido)
        filas = {d["id"]: d for d in data["despachos"]}
        self.assertEqual(sorted(filas), [pendiente.pk, entregado.pk])
        self.assertIsNone(filas[pendiente.pk]["fecha_entrega"])
        self.assertIsNotNone(filas[entregado.pk]["fecha_entrega"])
        self.assertEqual(
            parse_datetime(filas[entregado.pk]["fecha_entrega"]),
            entregado.fecha_entrega,
        )
        self.assertEqual(
            set(filas[pendiente.pk]),
            {"id", "guia", "envio_id", "packing_id", "estado", "motivo_cancelacion", "packing_folio", "fecha_entrega"},
        )

        for _ in range(3):
            despacho(True)
        with CaptureQueriesContext(connection) as con_cinco:
            self.assertEqual(len(self._data(pedido)["despachos"]), 5)
        self.assertEqual(len(con_cinco), len(con_dos))

    def test_detalle_del_pedido_no_lista_documentos_de_otra_empresa(self):
        """``documentos[]`` de ``GET /pedidos/{id}/`` (la lista que hoy pinta el
        front) sigue la misma regla: la factura, el envío y el movimiento de B que
        apuntan al pedido de A no salen; los de A sí."""
        from logistica.models import Envio
        from terceros.models import Transportista

        pedido = self._pedido()
        propia = self._factura(pedido)
        ajena = self._factura(pedido, empresa=self.empresa_b)
        envio_b = Envio.objects.create(
            empresa=self.empresa_b, sucursal=self.sucursal_b, pedido=pedido,
            transportista=Transportista.objects.create(empresa=self.empresa_b),
        )
        mov_a = MovimientoInventario.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, usuario=self.usuario, pedido=pedido,
        )
        mov_b = MovimientoInventario.objects.create(
            empresa=self.empresa_b, sucursal=self.sucursal_b, usuario=self.usuario, pedido=pedido,
        )
        client = APIClient()
        client.force_authenticate(user=self.admin)
        resp = client.get(f"/api/v1/ventas/pedidos/{pedido.pk}/")
        self.assertEqual(resp.status_code, 200, resp.content)
        docs = {(d["tipo"], d["id"]) for d in resp.json()["documentos"]}
        self.assertIn(("factura", propia.pk), docs)
        self.assertIn(("movimiento_inventario", mov_a.pk), docs)
        for ajeno in (("factura", ajena.pk), ("envio", envio_b.pk), ("movimiento_inventario", mov_b.pk)):
            self.assertNotIn(ajeno, docs)

    def test_trazabilidad_ignora_factura_de_otra_empresa(self):
        """#1203 también en ``trazabilidad/``: la factura de B no suma a lo
        facturado ni a lo cobrado del pedido de A."""
        pedido = self._pedido(cantidad=10)
        ajena = self._factura(pedido, empresa=self.empresa_b)
        FacturaDetalle.objects.create(
            factura=ajena, pedido_detalle=pedido.detalles.get(), producto=self.producto, cantidad=10,
        )
        CuentaPorCobrar.objects.filter(factura=ajena).update(saldo=Decimal("0"))
        client = APIClient()
        client.force_authenticate(user=self.admin)
        resumen = client.get(pedido_trazabilidad_url(pedido.pk)).json()["resumen"]
        self.assertEqual(resumen["facturado_pct"], 0.0)
        self.assertIsNone(resumen["cobrado_pct"])

    # --- forma y rendimiento -------------------------------------------------

    def test_contrato_solo_agrega_llaves(self):
        """EC-916 sumó ``moneda_codigo``; EC-920, los bloques de ``pedido.documentos``
        al final. Las llaves que ya existían no cambian."""
        pedido = self._pedido(lleva_bordado=True)
        picking = self._picking(pedido)
        self._tr(picking=picking)
        self._cobro(self._factura(pedido))
        self._sm(pedido)
        data = self._data(pedido)
        self.assertEqual(
            list(data),
            ["pre_ordenes", "salidas_maquila", "pickings", "movimientos_inventario", "despachos",
             "envios", "facturas", "cobros", "cotizaciones", "ordenes_compra", "ordenes_produccion",
             "ordenes_bordado", "ordenes_reflejante", "ordenes_corte_manga", "packings"],
        )
        self.assertEqual(
            set(data["facturas"][0]), {"id", "folio", "estatus", "fecha_emision", "total", "moneda_codigo"},
        )
        self.assertEqual(
            set(data["cobros"][0]),
            {"cobro_id", "importe_aplicado", "folio", "estatus", "fecha", "factura_folio", "moneda_codigo"},
        )
        self.assertEqual(
            set(data["salidas_maquila"][0]),
            {"id", "folio", "estatus", "fecha_envio", "fecha_recepcion", "total_piezas", "total",
             "centro_confeccion_nombre", "op_folio", "ob_folio", "or_folio"},
        )
        self.assertEqual(
            set(data["movimientos_inventario"][0]),
            {"id", "tipo_movimiento", "fecha_movimiento", "observaciones", "transferencia_folio",
             "origen", "destino"},
        )

    def test_consultas_no_crecen_con_los_documentos(self):
        pedido = self._pedido(lleva_bordado=True)
        with CaptureQueriesContext(connection) as uno:
            self._data(pedido)
        for _ in range(3):
            picking = self._picking(pedido)
            self._tr(picking=picking)
            self._cobro(self._factura(pedido))
            self._sm(pedido)
        with CaptureQueriesContext(connection) as varios:
            self._data(pedido)
        self.assertEqual(len(uno), len(varios))

    def test_consultas_no_crecen_para_un_usuario_no_admin(self):
        """Mismo control para el caso común: no admin, con contabilidad por
        departamento (CONTAVENTAS) y ``R-PRODUCCION-COSTOS`` por rol, que sí resuelve
        sus permisos en la petición."""
        rol = Rol.objects.create(
            empresa=self.empresa, codigo="conta-ventas-doc", nombre="Conta ventas",
            estatus=Rol.Estatus.ACTIVO, clave_departamento="CONTAVENTAS",
        )
        # Cada sección con el permiso de su módulo (#1243).
        _con_claves(rol, ["R-PRODUCCION-COSTOS", "R-PRODUCCION-OP", "R-CONTABILIDAD"])
        conta = Usuario.objects.create(
            username="conta@acme.test", email="conta@acme.test",
            empresa=self.empresa, sucursal_default=self.sucursal,
        )
        UsuarioRol.objects.create(usuario=conta, rol=rol, empresa=self.empresa)

        pedido = self._pedido(lleva_bordado=True)
        self._cobro(self._factura(pedido))
        self._sm(pedido)
        with CaptureQueriesContext(connection) as uno:
            data = self._data(pedido, conta)
        self.assertIsNotNone(data["facturas"])
        self.assertIsNotNone(data["salidas_maquila"][0]["total"])
        for _ in range(3):
            self._tr(picking=self._picking(pedido))
            self._cobro(self._factura(pedido))
            self._sm(pedido)
        with CaptureQueriesContext(connection) as varios:
            self._data(pedido, conta)
        self.assertEqual(len(uno), len(varios))

    # --- bloques que ya lista ``pedido.documentos`` (EC-920) -----------------

    #: ``{bloque: tipo}``, el mismo mapa del servicio.
    _BLOQUES_EC920 = dict(BLOQUES_DE_PEDIDO_DOCUMENTOS)

    def _documentos_de_produccion_y_compras(self, pedido, empresa=None, sucursal=None, **extra):
        """Cotización, OC, OP (principal y ligada por ``pedidos_ids``), OB, OR,
        OCM y packing del pedido, en ``empresa``/``sucursal``. ``{bloque: [ids]}``."""
        from compras.models import OrdenCompra

        empresa = empresa or self.empresa
        b = empresa == self.empresa_b
        sucursal = sucursal or (self.sucursal_b if b else self.sucursal)
        base = {"empresa": empresa, "sucursal": sucursal, **extra}
        # Cotización y packing no tienen ``activo``: ``extra`` solo va a las órdenes.
        cotizacion = Cotizacion.objects.create(
            empresa=empresa, sucursal=sucursal, cliente=self.cliente_b if b else self.cliente,
            moneda=self.moneda, vendedor=self.usuario,
        )
        Pedido.objects.filter(pk=pedido.pk).update(cotizacion=cotizacion)
        oc = OrdenCompra.objects.create(
            moneda=self.moneda, usuario=self.usuario, fecha_oc=timezone.localdate(), pedido=pedido,
            folio=self._siguiente("OC"), total=Decimal("999"), **base,
        )
        op = OrdenProduccion.objects.create(pedido=pedido, folio_op=self._siguiente("OP"), **base)
        OrdenProduccionPedido.objects.create(op=op, pedido=pedido)
        # OP de otro pedido que también cubre a éste (#1086).
        op_ligada = OrdenProduccion.objects.create(folio_op=self._siguiente("OP"), **base)
        OrdenProduccionPedido.objects.create(op=op_ligada, pedido=pedido)
        ob = OrdenesBordado.objects.create(pedido=pedido, folio_bordado=self._siguiente("OB"), **base)
        orden_r = OrdenesReflejante.objects.create(
            pedido=pedido, folio_reflejante=self._siguiente("OR"), **base,
        )
        ocm = OrdenesCorteManga.objects.create(pedido=pedido, folio_ocm=self._siguiente("OCM"), **base)
        picking = Picking.objects.create(
            folio=self._siguiente("PK"), pedido=pedido, operador=self.usuario, usuario=self.usuario,
            almacen=self.almacen_b if b else self.almacen, empresa=empresa, sucursal=sucursal,
        )
        packing = Packing.objects.create(
            folio=self._siguiente("PA"), pedido=pedido, picking=picking, operador=self.usuario,
            usuario=self.usuario, empresa=empresa, sucursal=sucursal,
        )
        return {
            "cotizaciones": [cotizacion.pk],
            "ordenes_compra": [oc.pk],
            "ordenes_produccion": sorted([op.pk, op_ligada.pk]),
            "ordenes_bordado": [ob.pk],
            "ordenes_reflejante": [orden_r.pk],
            "ordenes_corte_manga": [ocm.pk],
            "packings": [packing.pk],
        }

    def _ids(self, data):
        return {
            bloque: None if data[bloque] is None else [fila["id"] for fila in data[bloque]]
            for bloque in self._BLOQUES_EC920
        }

    def _detalle_documentos(self, pedido, user):
        """``{bloque: [ids]}`` de ``pedido.documentos`` en ``GET /pedidos/{id}/``."""
        client = APIClient()
        client.force_authenticate(user=user)
        resp = client.get(f"/api/v1/ventas/pedidos/{pedido.pk}/")
        self.assertEqual(resp.status_code, 200, resp.content)
        por_tipo = {tipo: bloque for bloque, tipo in self._BLOQUES_EC920.items()}
        ids = {bloque: [] for bloque in self._BLOQUES_EC920}
        for doc in resp.json()["documentos"]:
            if doc["tipo"] in por_tipo:
                ids[por_tipo[doc["tipo"]]].append(doc["id"])
        return {bloque: sorted(v) for bloque, v in ids.items()}

    def test_bloques_de_pedido_documentos_propios(self):
        pedido = self._pedido()
        esperados = self._documentos_de_produccion_y_compras(pedido)
        data = self._data(pedido)
        self.assertEqual(self._ids(data), esperados)
        ob = data["ordenes_bordado"][0]
        self.assertEqual(ob["estatus"], OrdenesBordado.EstatusBordado.SIN_TRABAJAR)
        self.assertEqual(ob["estatus_label"], OrdenesBordado.EstatusBordado.SIN_TRABAJAR.label)
        self.assertTrue(ob["folio"].startswith("OB-"))
        self.assertIsNotNone(ob["fecha"])
        self.assertEqual(data["ordenes_compra"][0]["fecha"], timezone.localdate().isoformat())
        self.assertIsNone(data["cotizaciones"][0]["folio"])  # el modelo no tiene folio

    def test_bloques_de_pedido_documentos_sin_importes(self):
        """La pestaña no necesita montos: ningún bloque nuevo los trae, ni para
        el admin (EC-784)."""
        pedido = self._pedido()
        self._documentos_de_produccion_y_compras(pedido)
        data = self._data(pedido)
        for bloque in self._BLOQUES_EC920:
            extra = {"saldo_cerrado"} if bloque == "ordenes_compra" else set()  # #1954
            self.assertEqual(
                set(data[bloque][0]), {"id", "folio", "estatus", "estatus_label", "fecha"} | extra, bloque)

    def test_bloques_de_pedido_documentos_de_otra_empresa_no_aparecen(self):
        """Datos legados de B ligados al pedido de A por cualquier camino (FK
        del documento, cotización del pedido, ``OrdenProduccionPedido``)."""
        pedido = self._pedido()
        self._documentos_de_produccion_y_compras(pedido, empresa=self.empresa_b)
        data = self._data(pedido)
        for bloque in self._BLOQUES_EC920:
            self.assertEqual(data[bloque], [], bloque)

    def test_bloques_de_pedido_documentos_inactivos_no_aparecen(self):
        pedido = self._pedido()
        self._documentos_de_produccion_y_compras(pedido, activo=False)
        data = self._data(pedido)
        for bloque in ("ordenes_compra", "ordenes_produccion", "ordenes_bordado",
                       "ordenes_reflejante", "ordenes_corte_manga"):
            self.assertEqual(data[bloque], [], bloque)

    def test_bloques_iguales_a_pedido_documentos(self):
        """Misma relación y mismo alcance que ``pedido.documentos``, para el
        admin y para un usuario sin acceso a la otra sucursal: las órdenes de
        bordado/reflejante/corte y el packing de esa sucursal no le salen en
        ninguno de los dos (#536). Una OC ligada solo por ``pedidos`` (M2M) sigue
        la misma regla que el detalle."""
        from compras.models import OrdenCompra

        otra_sucursal = Sucursal.objects.create(empresa=self.empresa, codigo="CDMX", nombre="CDMX")
        pedido = self._pedido()
        propios = self._documentos_de_produccion_y_compras(pedido)
        ajenos = self._documentos_de_produccion_y_compras(pedido, sucursal=otra_sucursal)
        OrdenCompra.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, moneda=self.moneda, usuario=self.usuario,
            fecha_oc=timezone.localdate(), folio=self._siguiente("OC"),
        ).pedidos.add(pedido)
        # Con el permiso de cotizaciones y OP, para comparar esos bloques (#1311).
        for clave in ("R-CRM-COTIZACIONES", "R-PRODUCCION-OP"):
            UsuarioPermiso.objects.create(
                usuario=self.usuario, permiso=_permiso(clave), tipo=UsuarioPermiso.TIPO_GRANT, empresa=self.empresa,
            )
        for user in (self.admin, self.usuario):
            self.assertEqual(self._ids(self._data(pedido, user)), self._detalle_documentos(pedido, user))
        sin_otra_sucursal = self._ids(self._data(pedido, self.usuario))
        con_todas = self._ids(self._data(pedido, self.admin))
        for bloque in ("ordenes_bordado", "ordenes_reflejante", "ordenes_corte_manga", "ordenes_produccion", "packings"):
            self.assertEqual(sin_otra_sucursal[bloque], propios[bloque], bloque)
            self.assertEqual(con_todas[bloque], sorted(propios[bloque] + ajenos[bloque]), bloque)

    def test_superusuario_con_empresa_activa(self):
        """Superusuario: la empresa activa, todas sus sucursales; nada de B, y
        un pedido de B es 404."""
        superuser = Usuario.objects.create(
            username="root@acme.test", email="root@acme.test", empresa=self.empresa, is_superuser=True,
        )
        otra_sucursal = Sucursal.objects.create(empresa=self.empresa, codigo="CDMX", nombre="CDMX")
        pedido = self._pedido()
        self._documentos_de_produccion_y_compras(pedido, empresa=self.empresa_b)
        en_otra = self._documentos_de_produccion_y_compras(pedido, sucursal=otra_sucursal)
        # Al final: la cotización del pedido es una sola, la última asignada (la propia).
        propios = self._documentos_de_produccion_y_compras(pedido)
        ids = self._ids(self._data(pedido, superuser))
        self.assertEqual(ids["cotizaciones"], propios["cotizaciones"])
        for bloque in set(self._BLOQUES_EC920) - {"cotizaciones"}:
            self.assertEqual(ids[bloque], sorted(propios[bloque] + en_otra[bloque]), bloque)

        pedido_b = Pedido.objects.create(
            empresa=self.empresa_b, sucursal=self.sucursal_b, cliente=self.cliente_b, moneda=self.moneda,
            folio=self._siguiente("P"),
        )
        client = APIClient()
        client.force_authenticate(user=superuser)
        self.assertEqual(client.get(f"/api/v1/ventas/pedidos/{pedido_b.pk}/documentos/").status_code, 404)

    def test_pickings_y_despachos_solo_de_las_sucursales_del_usuario(self):
        """La regla por sucursal de ``pedido.documentos`` (#536) también en
        ``pickings`` y ``despachos`` (un despacho, si su packing es visible): sin
        admin, ni el picking ni el despacho de otra sucursal, ni su ``packing_id``
        o ``packing_folio``. Admin y superusuario, todas las de la empresa."""
        superuser = Usuario.objects.create(
            username="root@acme.test", email="root@acme.test", empresa=self.empresa, is_superuser=True,
        )
        otra = Sucursal.objects.create(empresa=self.empresa, codigo="CDMX", nombre="CDMX")
        almacen_otra = Almacen.objects.create(
            empresa=self.empresa, sucursal=otra, codigo="ALM-CDMX", nombre="Almacen CDMX",
        )
        pedido = self._pedido()
        creados = {}
        for clave, sucursal, almacen in (("propio", self.sucursal, self.almacen), ("ajeno", otra, almacen_otra)):
            picking = Picking.objects.create(
                folio=self._siguiente("PK"), empresa=self.empresa, sucursal=sucursal, pedido=pedido,
                operador=self.usuario, usuario=self.usuario, almacen=almacen,
            )
            packing = Packing.objects.create(
                folio=self._siguiente("PA"), empresa=self.empresa, sucursal=sucursal, pedido=pedido,
                picking=picking, operador=self.usuario, usuario=self.usuario,
            )
            despacho = Despacho.objects.create(packing=packing, guia=self._siguiente("G"))
            creados[clave] = (picking, packing, despacho)
        picking, packing, despacho = creados["propio"]
        picking_ajeno, packing_ajeno, despacho_ajeno = creados["ajeno"]

        data = self._data(pedido, self.usuario)
        self.assertEqual([p["id"] for p in data["pickings"]], [picking.pk])
        self.assertEqual(
            [(d["id"], d["packing_id"], d["packing_folio"]) for d in data["despachos"]],
            [(despacho.pk, packing.pk, packing.folio)],
        )
        self.assertEqual([p["id"] for p in data["packings"]], [packing.pk])

        for user in (self.admin, superuser):
            data = self._data(pedido, user)
            self.assertEqual([p["id"] for p in data["pickings"]], [picking.pk, picking_ajeno.pk])
            self.assertEqual([d["id"] for d in data["despachos"]], [despacho.pk, despacho_ajeno.pk])
            self.assertEqual(
                [d["packing_id"] for d in data["despachos"]], [packing.pk, packing_ajeno.pk],
            )

    def test_cotizaciones_y_op_con_el_permiso_de_su_modulo(self):
        """#1311: sin el código de su módulo, null (como salidas de maquila);
        cotizaciones, además, solo las del vendedor para quien no es admin."""
        from nucleo.permisos import PermisosEfectivos
        from ventas.services.trazabilidad_service import documentos_pedido

        pedido = self._pedido()
        propios = self._documentos_de_produccion_y_compras(pedido)
        # Sin ningún código, null; el endpoint ya responde 403 antes de llegar aquí (#1740).
        data = documentos_pedido(pedido, user=self.usuario, permisos=PermisosEfectivos(todo=False, claves=frozenset()))
        self.assertIsNone(data["cotizaciones"])
        self.assertIsNone(data["ordenes_produccion"])
        # Quien abre ``/orders/[id]`` (aquí con ``R-WMS-PEDIDOS``) ve las cotizaciones del
        # pedido de las que es vendedor (la de este) y, sin ``R-PRODUCCION-OP``, no las OP.
        data = self._data(pedido, self.usuario)
        self.assertEqual([c["id"] for c in data["cotizaciones"]], propios["cotizaciones"])
        self.assertIsNone(data["ordenes_produccion"])
        self.assertEqual([o["id"] for o in data["ordenes_compra"]], propios["ordenes_compra"])

        con_permiso = self._con_grants("crm@acme.test", "R-CRM-COTIZACIONES", "R-PRODUCCION-OP")
        data = self._data(pedido, con_permiso)
        self.assertEqual(data["cotizaciones"], [])  # la cotización es de otro vendedor
        self.assertEqual(sorted(o["id"] for o in data["ordenes_produccion"]), propios["ordenes_produccion"])
        Cotizacion.objects.filter(pk__in=propios["cotizaciones"]).update(vendedor=con_permiso)
        self.assertEqual([c["id"] for c in self._data(pedido, con_permiso)["cotizaciones"]], propios["cotizaciones"])

    def test_departamento_con_importes_ve_facturas_y_cobros(self):
        """#1310: sin códigos ``R-CONTABILIDAD*``, un departamento que ve importes
        del pedido (``puede_ver_contabilidad``) también ve facturas y cobros."""
        pedido = self._pedido()
        cobro = self._cobro(self._factura(pedido))
        with patch("ventas.services.pedido_field_filter_service.puede_ver_contabilidad", return_value=True):
            data = self._data(pedido, self.usuario)
        self.assertEqual(len(data["facturas"]), 1)
        self.assertEqual([c["cobro_id"] for c in data["cobros"]], [cobro.pk])

    def test_error_de_un_tipo_no_se_traga(self):
        """#1312: un error al leer un tipo de documento falla, no lo deja vacío."""
        from ventas.services.pedido_documentos_service import documentos_visibles

        pedido = self._pedido()
        with patch("ventas.services.pedido_documentos_service._docs_relacionados", side_effect=RuntimeError("x")):
            with self.assertRaises(RuntimeError):
                list(documentos_visibles(pedido, alcance=(True, None)))

    def test_documentos_pedido_sin_usuario_falla_cerrado(self):
        """Sin usuario no hay alcance por sucursal que aplicar: no devuelve todo."""
        from ventas.services.trazabilidad_service import documentos_pedido

        pedido = self._pedido()
        with self.assertRaises(TypeError):
            documentos_pedido(pedido)
        with self.assertRaises(ValueError):
            documentos_pedido(pedido, user=None)

    def test_consultas_no_crecen_con_los_bloques_de_pedido_documentos(self):
        pedido = self._pedido()
        self._documentos_de_produccion_y_compras(pedido)
        with CaptureQueriesContext(connection) as uno:
            self._data(pedido, self.usuario)
        for _ in range(3):
            self._documentos_de_produccion_y_compras(pedido)
        with CaptureQueriesContext(connection) as varios:
            self._data(pedido, self.usuario)
        self.assertEqual(len(uno), len(varios))


class PedidoDetalleSkuBaseTests(TestCase):
    """``sku_base`` de cada renglón en ``GET /pedidos/{id}/``.

    ``producto.codigo + color.codigo`` (sin espacios, en mayúsculas) cuando el
    renglón tiene ambos códigos; ``None`` en cualquier otro caso.
    """

    @classmethod
    def setUpTestData(cls):
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="Acme SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="MTY")
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente Acme")
        cls.admin = Usuario.objects.create(
            username="admin@acme.test", email="admin@acme.test",
            empresa=cls.empresa, sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.talla = Talla.objects.create(nombre="M")
        cls.color = Color.objects.create(nombre="Marino", codigo="703", codigo_hex="#000080")
        cls.color_sin_codigo = Color.objects.create(nombre="Sin codigo", codigo="", codigo_hex="#FFFFFF")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera", codigo="6003")
        cls.producto_sin_codigo = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Legacy")
        cls.producto_codigo_vacio = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Vacio", codigo="")
        cls.producto_minusculas = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Min", codigo="ab 1")
        cls.pedido = Pedido.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, cliente=cls.cliente,
            moneda=cls.moneda, folio="P-00001",
            persona_pagos="Pagos", correo_facturas="pagos@acme.test",
            telefono_pagos="8100000000", forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )

    def _detalle(self, **campos):
        detalle = PedidoDetalle.objects.create(pedido=self.pedido, **campos)
        PedidoDetalleTalla.objects.create(pedido_detalle=detalle, talla=self.talla, cantidad=1)
        return detalle

    def _sku_base(self, detalle):
        client = APIClient()
        client.force_authenticate(user=self.admin)
        resp = client.get(f"{PEDIDOS_URL}{self.pedido.pk}/")
        self.assertEqual(resp.status_code, 200)
        linea = next(d for d in resp.json()["detalles"] if d["id"] == detalle.pk)
        self.assertIn("sku_base", linea)
        return linea["sku_base"]

    def test_producto_y_color_con_codigo(self):
        detalle = self._detalle(producto=self.producto, color=self.color)
        self.assertEqual(self._sku_base(detalle), "6003703")

    def test_normaliza_espacios_y_mayusculas(self):
        detalle = self._detalle(producto=self.producto_minusculas, color=self.color)
        self.assertEqual(self._sku_base(detalle), "AB1703")

    def test_muestra_sin_producto_es_none(self):
        detalle = self._detalle(producto_nombre_externo="Muestra bordada", color=self.color)
        self.assertIsNone(self._sku_base(detalle))

    def test_sin_color_es_none(self):
        detalle = self._detalle(producto=self.producto)
        self.assertIsNone(self._sku_base(detalle))

    def test_producto_con_codigo_nulo_es_none(self):
        detalle = self._detalle(producto=self.producto_sin_codigo, color=self.color)
        self.assertIsNone(self._sku_base(detalle))

    def test_producto_con_codigo_vacio_es_none(self):
        detalle = self._detalle(producto=self.producto_codigo_vacio, color=self.color)
        self.assertIsNone(self._sku_base(detalle))

    def test_color_con_codigo_vacio_es_none(self):
        detalle = self._detalle(producto=self.producto, color=self.color_sin_codigo)
        self.assertIsNone(self._sku_base(detalle))

    # --- Catálogo oficial de Proscai: sin ``producto.codigo`` ---

    def _detalle_oficial(self, skus, cod_proscai="B00066", color_codigo="204"):
        """Renglón de un PT oficial (``codigo`` nulo) con una talla y su variante por SKU.
        El color conserva su código propio, que no es el del SKU (``204`` vs ``ARE``)."""
        producto = Producto.objects.create(
            tipo=_tipo_producto(), empresa=self.empresa, nombre="Camisola", cod_proscai=cod_proscai,
        )
        color = Color.objects.create(nombre=f"Color {len(skus)}{skus[0]}", codigo=color_codigo, codigo_hex="#000000")
        detalle = PedidoDetalle.objects.create(pedido=self.pedido, producto=producto, color=color)
        for sku in skus:
            talla = Talla.objects.create(nombre=f"T-{sku}")
            variante = ProductoVariante.objects.create(
                producto=producto, empresa=self.empresa, color=color, talla=talla, sku=sku, precio_base=1,
            )
            PedidoDetalleTalla.objects.create(pedido_detalle=detalle, talla=talla, cantidad=1, variante=variante)
        return detalle

    def test_catalogo_oficial_sale_de_los_sku_de_sus_tallas(self):
        detalle = self._detalle_oficial(["B00066ARE2XC", "B00066ARECH"])
        self.assertEqual(self._sku_base(detalle), "B00066ARE")

    def test_catalogo_oficial_color_con_diagonal(self):
        detalle = self._detalle_oficial(["B00066M/R2XC"], color_codigo="470")
        self.assertEqual(self._sku_base(detalle), "B00066M/R")

    def test_catalogo_oficial_sku_de_otro_color_o_codigo_es_none(self):
        self.assertIsNone(self._sku_base(self._detalle_oficial(["B00066ARE2XC", "B00066BLACH"])))
        self.assertIsNone(self._sku_base(self._detalle_oficial(["X00001ARECH"], cod_proscai="B00069")))

    def test_catalogo_oficial_sin_variante_o_sin_color_es_none(self):
        producto = Producto.objects.create(tipo=_tipo_producto(), empresa=self.empresa, nombre="Oficial", cod_proscai="A00007")
        self.assertIsNone(self._sku_base(self._detalle(producto=producto, color=self.color)))
        self.assertIsNone(self._sku_base(self._detalle(producto=producto)))

    def test_catalogo_oficial_no_suma_consultas_por_renglon(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        client = APIClient()
        client.force_authenticate(user=self.admin)
        self._detalle_oficial(["B00066ARE2XC"])
        with CaptureQueriesContext(connection) as uno:
            self.assertEqual(client.get(f"{PEDIDOS_URL}{self.pedido.pk}/").status_code, 200)
        self._detalle_oficial(["B00067BLA2XC", "B00067BLACH"], cod_proscai="B00067")
        self._detalle_oficial(["B00068M/R2XC"], cod_proscai="B00068")
        with CaptureQueriesContext(connection) as tres:
            resp = client.get(f"{PEDIDOS_URL}{self.pedido.pk}/")
        self.assertEqual(
            sorted(d["sku_base"] for d in resp.json()["detalles"]), ["B00066ARE", "B00067BLA", "B00068M/R"],
        )
        self.assertEqual(len(tres.captured_queries), len(uno.captured_queries))


    def test_no_consulta_producto_ni_color_por_su_cuenta(self):
        """Con las FK ya cargadas, ``get_sku_base`` no hace ninguna consulta.

        Se llama directo (no vía el endpoint) para que la prueba no dependa de
        que otros campos calculados, como ``producto_nombre``/``color_nombre``,
        ya hayan resuelto ``producto``/``color`` antes.
        """
        from ventas.api.serializers import PedidoDetalleReadSerializer

        detalle = self._detalle(producto=self.producto, color=self.color)
        detalle = PedidoDetalle.objects.select_related("producto", "color").get(pk=detalle.pk)
        with self.assertNumQueries(0):
            sku_base = PedidoDetalleReadSerializer().get_sku_base(detalle)
        self.assertEqual(sku_base, "6003703")


class AceptarCambiosConDependenciasTests(TestCase):
    """#420: aceptar-cambios borraba y recreaba los renglones del pedido; con
    factura daba 500 y sin ella borraba en cascada picking, órdenes, reservas.
    Ahora responde 409 sin tocar nada si los renglones tienen algo ligado."""

    @classmethod
    def setUpTestData(cls):
        from inventarios.models import Almacen

        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.empresa = Empresa.objects.create(codigo="acme-ac", razon_social="acme-ac SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="AAC", nombre="acme-ac")
        SerieFolio.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, tipo_documento="PEDIDO", serie="P")
        cls.admin = Usuario.objects.create(
            username="admin@acme-ac.test", email="admin@acme-ac.test", empresa=cls.empresa, is_admin_empresa=True,
        )
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera")
        cls.talla = Talla.objects.create(nombre="CH")
        cls.almacen = Almacen.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, codigo="A1", nombre="A1")

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(user=self.admin)
        self.cotizacion = Cotizacion.objects.create(
            empresa=self.empresa, vendedor=self.admin, sucursal=self.sucursal, cliente=self.cliente,
            moneda=self.moneda, estatus=2, persona_pagos="Pagos", correo_facturas="p@acme-ac.test",
            telefono_pagos="8100000000", forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        resp = self.client.post(f"/api/v1/ventas/cotizaciones/{self.cotizacion.pk}/autorizar/")
        self.assertEqual(resp.status_code, 201, resp.content)
        self.pedido = Pedido.objects.get(pk=resp.data["pedido"]["id"])
        # Renglón de muestra (sin producto): aceptar no mueve inventario por él,
        # así la prueba aísla el borrado de renglones.
        self.detalle = PedidoDetalle.objects.create(pedido=self.pedido, producto_nombre_externo="Muestra")
        self.talla_pedido = PedidoDetalleTalla.objects.create(pedido_detalle=self.detalle, talla=self.talla, cantidad=5)
        Cotizacion.objects.filter(pk=self.cotizacion.pk).update(estatus=5)

    def _aceptar(self):
        return self.client.post(f"/api/v1/ventas/cotizaciones/{self.cotizacion.pk}/aceptar-cambios/")

    def _assert_bloqueado(self, resp):
        self.assertEqual(resp.status_code, 409, resp.content)
        self.assertTrue(resp.json()["dependencias"])
        self.assertTrue(PedidoDetalle.objects.filter(pk=self.detalle.pk).exists())
        self.assertTrue(PedidoDetalleTalla.objects.filter(pk=self.talla_pedido.pk).exists())
        self.cotizacion.refresh_from_db()
        self.assertEqual(self.cotizacion.estatus, 5)

    def test_sin_dependencias_funciona_como_antes(self):
        resp = self._aceptar()

        self.assertEqual(resp.status_code, 200, resp.content)
        self.cotizacion.refresh_from_db()
        self.assertEqual(self.cotizacion.estatus, 3)

    def test_con_factura_responde_409_no_500(self):
        factura = Factura.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente, moneda=self.moneda, pedido=self.pedido,
        )
        fd = FacturaDetalle.objects.create(
            factura=factura, pedido_detalle=self.detalle, pedido_detalle_talla=self.talla_pedido, producto=self.producto,
        )

        self._assert_bloqueado(self._aceptar())
        self.assertTrue(FacturaDetalle.objects.filter(pk=fd.pk).exists())

    def test_con_picking_no_lo_borra_en_cascada(self):
        picking = Picking.objects.create(
            folio="PK-1", empresa=self.empresa, sucursal=self.sucursal, pedido=self.pedido,
            operador=self.admin, usuario=self.admin, almacen=self.almacen,
        )
        pd = PickingDetalle.objects.create(
            picking=picking, pedido_detalle=self.detalle, pedido_detalle_talla=self.talla_pedido, cantidad_solicitada=5,
        )

        self._assert_bloqueado(self._aceptar())
        self.assertTrue(PickingDetalle.objects.filter(pk=pd.pk).exists())

    def test_con_orden_de_bordado_no_la_borra_en_cascada(self):
        from produccion.models import OrdenBordadoDetalle

        ob = OrdenesBordado.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pedido=self.pedido, folio_bordado="OB-1",
        )
        obd = OrdenBordadoDetalle.objects.create(ob=ob, pedido_detalle=self.detalle, producto=self.producto, cantidad=5)

        self._assert_bloqueado(self._aceptar())
        self.assertTrue(OrdenBordadoDetalle.objects.filter(pk=obd.pk).exists())

    def test_con_servicio_extra_facturado_responde_409_no_500(self):
        """EC-790: los servicios extras también se borran y recrean; una línea de
        factura ligada (aunque la factura esté cancelada) es PROTECT."""
        servicio = PedidoServicioExtra.objects.create(pedido=self.pedido, nombre="Flete", monto=Decimal("100"))
        factura = Factura.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente, moneda=self.moneda, pedido=self.pedido,
        )
        fd = FacturaDetalle.objects.create(factura=factura, pedido_servicio_extra=servicio)

        self._assert_bloqueado(self._aceptar())
        self.assertTrue(PedidoServicioExtra.objects.filter(pk=servicio.pk).exists())
        self.assertTrue(FacturaDetalle.objects.filter(pk=fd.pk).exists())


class DescuentoVentaAlmacenesConSalidaTests(TestCase):
    """#421: autorizar / aceptar-cambios descuentan solo de almacenes ACTIVOS con
    ``permite_salida`` (misma regla que el picking de WMS), nunca de materia prima."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme-ds", razon_social="acme-ds SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="ADS", nombre="acme-ds")
        cls.mp = Almacen.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, codigo="MP", nombre="CORTE")
        cls.pt = Almacen.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, codigo="PT", nombre="PRODUCTO TERMINADO",
            tipo_almacen="PT", permite_salida=True,
        )
        cls.pt_inactivo = Almacen.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, codigo="PT2", nombre="PT viejo",
            tipo_almacen="PT", permite_salida=True, estatus="INACTIVO",
        )
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera")

    def setUp(self):
        self.ex_mp = Existencia.objects.create(producto=self.producto, almacen=self.mp, cantidad=Decimal("100"))
        self.ex_pt = Existencia.objects.create(producto=self.producto, almacen=self.pt, cantidad=Decimal("5"))
        self.ex_inactivo = Existencia.objects.create(producto=self.producto, almacen=self.pt_inactivo, cantidad=Decimal("50"))

    def _descontar(self, cantidad):
        plan = [{"producto": self.producto, "producto_id": self.producto.pk,
                 "producto_variante_id": None, "cantidad": Decimal(cantidad)}]
        return CotizacionViewSet()._discount_existencias_pedido(plan=plan, empresa=self.empresa, sucursal=self.sucursal)

    def _cantidades(self):
        return [Existencia.objects.get(pk=e.pk).cantidad for e in (self.ex_mp, self.ex_pt, self.ex_inactivo)]

    def test_descuenta_solo_del_almacen_con_salida(self):
        consumos = self._descontar("3")

        self.assertEqual([c["almacen_id"] for c in consumos], [self.pt.pk])
        self.assertEqual(self._cantidades(), [Decimal("100"), Decimal("2"), Decimal("50")])

    def test_no_toma_materia_prima_ni_inactivos_aunque_alcancen(self):
        with self.assertRaises(DRFValidationError) as ctx:
            self._descontar("10")

        self.assertIn("salida permitida", str(ctx.exception.detail["inventario"]))
        self.assertEqual(self._cantidades(), [Decimal("100"), Decimal("5"), Decimal("50")])


OPORTUNIDADES_URL = "/api/v1/ventas/oportunidades/"


class OportunidadesBase(TestCase):
    """Empresa, usuarios y ayudas comunes de las pruebas del CRM."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="Acme SA")
        cls.otra = Empresa.objects.create(codigo="globex", razon_social="Globex SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="MTY")
        cls.ana = Usuario.objects.create(
            username="ana", email="ana@acme.test", empresa=cls.empresa, sucursal_default=cls.sucursal
        )
        cls.beto = Usuario.objects.create(username="beto", email="beto@acme.test", empresa=cls.empresa)
        cls.jefe = Usuario.objects.create(
            username="jefe", email="jefe@acme.test", empresa=cls.empresa, is_admin_empresa=True
        )
        cls.ajeno = Usuario.objects.create(username="ajeno", email="x@globex.test", empresa=cls.otra)
        cls.sin_empresa = Usuario.objects.create(username="nadie", email="n@x.test")
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente Acme")
        cls.cliente_ajeno = Cliente.objects.create(empresa=cls.otra, nombre="Cliente Globex")
        # Ana y Beto son de Ventas: solo a ellos se transfiere una oportunidad (#709).
        ventas = Rol.objects.create(empresa=cls.empresa, codigo="VENTAS-01", nombre="Ventas", estatus=Rol.Estatus.ACTIVO)
        _con_claves(ventas, CLAVES_LECTURA_VENTAS)
        for vendedor in (cls.ana, cls.beto):
            UsuarioRol.objects.create(usuario=vendedor, rol=ventas, empresa=cls.empresa)

    def _client(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def _op(self, vendedor=None, empresa=None, **extra):
        return Oportunidad.objects.create(
            empresa=empresa or self.empresa, vendedor=vendedor or self.ana, titulo="Uniformes", **extra
        )


class OportunidadesTests(OportunidadesBase):
    """CRM mínimo: oportunidades antes de la cotización."""

    # -- scope ---------------------------------------------------------------

    def test_el_vendedor_ve_solo_las_suyas_y_el_admin_todas(self):
        mia = self._op(self.ana)
        ajena = self._op(self.beto)

        def ids(user):
            resp = self._client(user).get(OPORTUNIDADES_URL)
            self.assertEqual(resp.status_code, 200, resp.data)
            return {o["id"] for o in resp.data}

        # Con permiso de lectura (#1020), el alcance sigue sin darles filas ajenas:
        # Ventas de otra empresa y un GRANT sin empresa (#1038).
        rol_globex = _con_claves(
            Rol.objects.create(empresa=self.otra, codigo="VENTAS-GX", nombre="Ventas", estatus=Rol.Estatus.ACTIVO),
            CLAVES_LECTURA_VENTAS,
        )
        UsuarioRol.objects.create(usuario=self.ajeno, rol=rol_globex, empresa=self.otra)
        _grant_sin_empresa(self.sin_empresa, CLAVES_LECTURA_VENTAS)

        self.assertEqual(ids(self.ana), {mia.pk})
        self.assertEqual(ids(self.jefe), {mia.pk, ajena.pk})
        self.assertEqual(ids(self.ajeno), set())
        self.assertEqual(ids(self.sin_empresa), set())

    def test_detalle_de_otro_vendedor_o_empresa_responde_404(self):
        de_beto = self._op(self.beto)
        de_otra_empresa = self._op(self.ajeno, empresa=self.otra)

        self.assertEqual(self._client(self.ana).get(f"{OPORTUNIDADES_URL}{de_beto.pk}/").status_code, 404)
        self.assertEqual(self._client(self.jefe).get(f"{OPORTUNIDADES_URL}{de_otra_empresa.pk}/").status_code, 404)

    # -- alta y edición ------------------------------------------------------

    def test_alta_fija_empresa_y_vendedor_del_servidor(self):
        resp = self._client(self.ana).post(
            OPORTUNIDADES_URL,
            {"titulo": "Playeras", "nombre_contacto": "Luis", "monto_estimado": "5000.00",
             "vendedor": self.beto.pk, "empresa": self.otra.pk},
            format="json",
        )

        self.assertEqual(resp.status_code, 201, resp.data)
        op = Oportunidad.objects.get(pk=resp.data["id"])
        self.assertEqual((op.empresa_id, op.vendedor_id), (self.empresa.pk, self.ana.pk))
        self.assertEqual(resp.data["estado"], "Nueva")

    def test_rechaza_un_cliente_de_otra_empresa(self):
        resp = self._client(self.ana).post(
            OPORTUNIDADES_URL, {"titulo": "X", "cliente": self.cliente_ajeno.pk}, format="json"
        )

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("cliente", resp.data)

    def test_perdida_exige_motivo(self):
        op = self._op()
        url = f"{OPORTUNIDADES_URL}{op.pk}/"

        sin_motivo = self._client(self.ana).patch(url, {"etapa": "Perdida"}, format="json")
        con_motivo = self._client(self.ana).patch(
            url, {"etapa": "Perdida", "motivo_perdida": "Precio"}, format="json"
        )

        self.assertEqual(sin_motivo.status_code, 400)
        self.assertIn("motivo_perdida", sin_motivo.data)
        self.assertEqual(con_motivo.status_code, 200, con_motivo.data)
        self.assertEqual(con_motivo.data["estado"], "Perdida")

    def test_borrar_da_de_baja_y_conserva_el_registro(self):
        op = self._op()

        self.assertEqual(self._client(self.ana).delete(f"{OPORTUNIDADES_URL}{op.pk}/").status_code, 204)

        op.refresh_from_db()
        self.assertFalse(op.activo)
        self.assertEqual(self._client(self.ana).get(OPORTUNIDADES_URL).data, [])

    # -- cotizar y estado calculado -----------------------------------------

    def test_cotizar_crea_cotizacion_borrador_ligada(self):
        self.cliente.vendedores.add(self.ana)
        op = self._op(cliente=self.cliente)

        resp = self._client(self.ana).post(f"{OPORTUNIDADES_URL}{op.pk}/cotizar/")

        self.assertEqual(resp.status_code, 201, resp.data)
        cotizacion = Cotizacion.objects.get(pk=resp.data["cotizacion_id"])
        self.assertEqual(
            (cotizacion.oportunidad_id, cotizacion.vendedor_id, cotizacion.cliente_id, cotizacion.estatus),
            (op.pk, self.ana.pk, self.cliente.pk, 1),
        )
        self.assertEqual(self._client(self.ana).get(f"{OPORTUNIDADES_URL}{op.pk}/").data["estado"], "Cotizada")

    def test_no_se_cotiza_con_un_cliente_que_el_usuario_no_ve(self):  # #1347
        # La cotización no enmascara al cliente: mostraría sus datos. Mismo 400 que ``validate_cliente``.
        op = self._op(self.ana, cliente=self.cliente)

        resp = self._client(self.ana).post(f"{OPORTUNIDADES_URL}{op.pk}/cotizar/")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(str(resp.data["cliente"]), "Cliente no encontrado.")
        self.assertFalse(Cotizacion.objects.filter(oportunidad=op).exists())
        # El admin de empresa sí ve al cliente y cotiza para el dueño.
        self.assertEqual(self._client(self.jefe).post(f"{OPORTUNIDADES_URL}{op.pk}/cotizar/").status_code, 201)

    def test_no_se_cotiza_una_perdida(self):
        op = self._op(etapa="Perdida", motivo_perdida="Precio")

        self.assertEqual(self._client(self.ana).post(f"{OPORTUNIDADES_URL}{op.pk}/cotizar/").status_code, 400)

    def test_no_se_cotiza_una_ganada(self):
        # #689: misma regla que ligar; ganada es pedido aceptado.
        op = self._op(cliente=self.cliente)
        Cotizacion.objects.create(empresa=self.empresa, vendedor=self.ana, cliente=self.cliente, oportunidad=op, estatus=3)

        resp = self._client(self.ana).post(f"{OPORTUNIDADES_URL}{op.pk}/cotizar/")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("etapa", resp.data)
        self.assertEqual(Cotizacion.objects.filter(oportunidad=op).count(), 1)

    def test_sin_vendedor_no_se_cotiza_ni_se_liga(self):
        # #690: la cotización quedaría sin vendedor y ningún vendedor la vería.
        op = Oportunidad.objects.create(empresa=self.empresa, titulo="Sin dueño", cliente=self.cliente)
        libre = Cotizacion.objects.create(empresa=self.empresa, vendedor=self.beto, cliente=self.cliente)
        cliente = self._client(self.jefe)

        resp = cliente.post(f"{OPORTUNIDADES_URL}{op.pk}/cotizar/")
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("vendedor", resp.data)
        resp = cliente.post(f"{OPORTUNIDADES_URL}{op.pk}/cotizaciones/", {"cotizaciones": [libre.pk]}, format="json")
        self.assertEqual(resp.status_code, 400, resp.data)
        libre.refresh_from_db()
        self.assertEqual((libre.oportunidad_id, libre.vendedor_id), (None, self.beto.pk))

    def test_transferir_solo_a_alguien_de_ventas(self):  # #709
        almacen = Usuario.objects.create(username="alm", email="alm@acme.test", empresa=self.empresa)
        op = self._op(self.ana)

        resp = self._client(self.jefe).post(f"{OPORTUNIDADES_URL}{op.pk}/transferir/", {"vendedor": almacen.pk}, format="json")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("vendedor", resp.data)
        op.refresh_from_db()
        self.assertEqual(op.vendedor, self.ana)

    def test_sin_cliente_no_se_cotiza(self):  # #707: igual que ligar
        op = self._op()

        resp = self._client(self.ana).post(f"{OPORTUNIDADES_URL}{op.pk}/cotizar/")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("cliente", resp.data)
        self.assertFalse(Cotizacion.objects.filter(oportunidad=op).exists())

    def test_vendedor_inactivo_no_recibe_cotizaciones(self):  # #708: como sin vendedor
        inactivo = Usuario.objects.create(
            username="ex", email="ex@acme.test", empresa=self.empresa, estatus=Usuario.Estatus.BLOQUEADO
        )
        op = self._op(inactivo, cliente=self.cliente)
        libre = Cotizacion.objects.create(empresa=self.empresa, vendedor=self.beto, cliente=self.cliente)
        cliente = self._client(self.jefe)

        resp = cliente.post(f"{OPORTUNIDADES_URL}{op.pk}/cotizar/")
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("vendedor", resp.data)
        resp = cliente.post(f"{OPORTUNIDADES_URL}{op.pk}/cotizaciones/", {"cotizaciones": [libre.pk]}, format="json")
        self.assertEqual(resp.status_code, 400, resp.data)
        libre.refresh_from_db()
        self.assertEqual((libre.oportunidad_id, libre.vendedor_id), (None, self.beto.pk))

    def test_con_cotizacion_autorizada_esta_ganada_y_ya_no_se_pierde(self):
        op = self._op()
        Cotizacion.objects.create(empresa=self.empresa, vendedor=self.ana, oportunidad=op, estatus=3)

        detalle = self._client(self.ana).get(f"{OPORTUNIDADES_URL}{op.pk}/")
        perder = self._client(self.ana).patch(
            f"{OPORTUNIDADES_URL}{op.pk}/", {"etapa": "Perdida", "motivo_perdida": "x"}, format="json"
        )

        self.assertEqual(detalle.data["estado"], "Ganada")
        self.assertEqual(perder.status_code, 400)

    def test_borrar_la_oportunidad_no_borra_la_cotizacion(self):
        op = self._op()
        cotizacion = Cotizacion.objects.create(empresa=self.empresa, vendedor=self.ana, oportunidad=op)

        op.delete()

        cotizacion.refresh_from_db()
        self.assertIsNone(cotizacion.oportunidad_id)

    # -- embudo, filtros y rendimiento --------------------------------------

    def test_embudo_cuenta_y_suma_por_estado(self):
        self._op(monto_estimado=Decimal("100.00"))
        self._op(etapa="Contactada", monto_estimado=Decimal("200.00"))
        self._op(etapa="Perdida", motivo_perdida="x", monto_estimado=Decimal("50.00"))
        cotizada = self._op(monto_estimado=Decimal("300.00"))
        Cotizacion.objects.create(empresa=self.empresa, vendedor=self.ana, oportunidad=cotizada)
        ganada = self._op(monto_estimado=Decimal("400.00"))
        Cotizacion.objects.create(empresa=self.empresa, vendedor=self.ana, oportunidad=ganada, estatus=3)
        self._op(self.beto, monto_estimado=Decimal("999.00"))  # de otro vendedor: no cuenta

        resp = self._client(self.ana).get(f"{OPORTUNIDADES_URL}embudo/")

        self.assertEqual(resp.status_code, 200, resp.data)
        por_estado = {e["estado"]: (e["cantidad"], e["monto"]) for e in resp.data["estados"]}
        self.assertEqual(por_estado, {
            "Nueva": (1, "100.00"), "Contactada": (1, "200.00"), "Cotizada": (1, "300.00"),
            "Ganada": (1, "400.00"), "Perdida": (1, "50.00"),
        })
        self.assertEqual(resp.data["total"], {"cantidad": 5, "monto": "1050.00"})

    def test_filtro_proximo_contacto_deja_solo_las_abiertas_vencidas(self):
        hoy = timezone.localdate()
        toca = self._op(proximo_contacto=hoy)
        self._op(proximo_contacto=hoy + timedelta(days=3))
        self._op(proximo_contacto=hoy - timedelta(days=1), etapa="Perdida", motivo_perdida="x")
        self._op()

        resp = self._client(self.ana).get(OPORTUNIDADES_URL, {"proximo_contacto_hasta": hoy.isoformat()})

        self.assertEqual([o["id"] for o in resp.data], [toca.pk])

    def test_filtros_invalidos_responden_400(self):
        cliente = self._client(self.ana)

        self.assertEqual(cliente.get(OPORTUNIDADES_URL, {"estado": "Rara"}).status_code, 400)
        self.assertEqual(cliente.get(OPORTUNIDADES_URL, {"proximo_contacto_hasta": "ayer"}).status_code, 400)

    def test_limit_pagina_y_sin_limit_regresa_la_lista(self):
        for _ in range(3):
            self._op()
        cliente = self._client(self.ana)

        self.assertEqual(len(cliente.get(OPORTUNIDADES_URL).data), 3)
        self.assertEqual(len(cliente.get(OPORTUNIDADES_URL, {"limit": 2}).data["results"]), 2)

    def test_el_listado_no_hace_consultas_por_fila(self):
        self._op(cliente=self.cliente)
        cliente = self._client(self.ana)
        cliente.get(OPORTUNIDADES_URL)

        with CaptureQueriesContext(connection) as pocas:
            cliente.get(OPORTUNIDADES_URL)
        for _ in range(10):
            op = self._op(cliente=self.cliente)
            Cotizacion.objects.create(empresa=self.empresa, vendedor=self.ana, oportunidad=op)
        with CaptureQueriesContext(connection) as muchas:
            cliente.get(OPORTUNIDADES_URL)

        self.assertEqual(len(pocas), len(muchas))


SEGUIMIENTOS_URL = "/api/v1/ventas/oportunidad-seguimientos/"


class OportunidadSeguimientosTests(OportunidadesBase):
    """Seguimientos con recordatorio, transferir y onboarding. Aditivo: no cambia lo anterior."""

    def _seg(self, oportunidad, **extra):
        datos = {"oportunidad": oportunidad, "vendedor": self.ana, "detalle": "Llamar", **extra}
        return OportunidadSeguimiento.objects.create(**datos)

    # -- lo que ya existía no cambia ----------------------------------------

    def test_la_respuesta_de_oportunidades_conserva_sus_campos(self):
        op = self._op(self.ana)

        data = self._client(self.ana).get(f"{OPORTUNIDADES_URL}{op.pk}/").data

        self.assertEqual(set(data), {
            "id", "cliente", "cliente_nombre", "cliente_razon_social", "vendedor", "vendedor_nombre",
            "nombre_contacto", "telefono", "correo", "titulo", "monto_estimado", "etapa", "estado",
            "motivo_perdida", "proximo_contacto", "notas", "created_at", "updated_at",
        })

    # -- seguimientos --------------------------------------------------------

    def test_crea_un_seguimiento_con_recordatorio(self):
        op = self._op(self.ana)

        resp = self._client(self.ana).post(SEGUIMIENTOS_URL, {
            "oportunidad": op.pk, "tipo": "Llamada", "detalle": "Confirmar muestra",
            "fecha_recordatorio": "2026-11-05", "vendedor": self.beto.pk,
        }, format="json")

        self.assertEqual(resp.status_code, 201, resp.data)
        seg = OportunidadSeguimiento.objects.get(pk=resp.data["id"])
        self.assertEqual((seg.vendedor_id, seg.tipo, seg.fecha_recordatorio, seg.completado),
                         (self.ana.pk, "Llamada", date(2026, 11, 5), False))

    def test_no_se_agrega_seguimiento_a_oportunidad_ajena(self):
        de_beto = self._op(self.beto)

        resp = self._client(self.ana).post(
            SEGUIMIENTOS_URL, {"oportunidad": de_beto.pk, "detalle": "x"}, format="json"
        )

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("oportunidad", resp.data)

    def test_cada_quien_ve_los_seguimientos_de_sus_oportunidades(self):
        mia, de_beto = self._op(self.ana), self._op(self.beto)
        s_mio, s_beto = self._seg(mia), self._seg(de_beto, vendedor=self.beto)

        ids = lambda user: {s["id"] for s in self._client(user).get(SEGUIMIENTOS_URL).data}

        self.assertEqual(ids(self.ana), {s_mio.pk})
        self.assertEqual(ids(self.jefe), {s_mio.pk, s_beto.pk})
        self.assertEqual(ids(self.ajeno), set())
        self.assertEqual(self._client(self.ana).get(f"{SEGUIMIENTOS_URL}{s_beto.pk}/").status_code, 404)

    def test_pendientes_por_fecha_de_recordatorio(self):
        op = self._op(self.ana)
        manana = self._seg(op, fecha_recordatorio=date(2026, 11, 2))
        ayer = self._seg(op, fecha_recordatorio=date(2026, 10, 30))
        sin_fecha = self._seg(op)
        self._seg(op, fecha_recordatorio=date(2026, 10, 1), completado=True)
        cliente = self._client(self.ana)

        todos = [s["id"] for s in cliente.get(SEGUIMIENTOS_URL, {"pendientes": "true"}).data]
        vencidos = [s["id"] for s in cliente.get(SEGUIMIENTOS_URL, {"pendientes": "true", "hasta": "2026-11-01"}).data]

        self.assertEqual(todos, [ayer.pk, manana.pk, sin_fecha.pk])
        self.assertEqual(vencidos, [ayer.pk])

    def test_hasta_hoy_y_fecha_invalida(self):
        op = self._op(self.ana)
        hoy = self._seg(op, fecha_recordatorio=timezone.localdate())
        self._seg(op, fecha_recordatorio=timezone.localdate() + timedelta(days=1))
        cliente = self._client(self.ana)

        resp = cliente.get(SEGUIMIENTOS_URL, {"pendientes": "true", "hasta": "hoy"})

        self.assertEqual([s["id"] for s in resp.data], [hoy.pk])
        self.assertEqual(cliente.get(SEGUIMIENTOS_URL, {"hasta": "ayer"}).status_code, 400)

    def test_los_pendientes_ignoran_oportunidades_perdidas(self):
        perdida = self._op(self.ana, etapa="Perdida", motivo_perdida="Precio")
        self._seg(perdida, fecha_recordatorio=date(2026, 10, 1))

        resp = self._client(self.ana).get(SEGUIMIENTOS_URL, {"pendientes": "true"})

        self.assertEqual(resp.data, [])

    def test_completar_y_reabrir(self):
        seg = self._seg(self._op(self.ana), fecha_recordatorio=date(2026, 11, 1))
        cliente = self._client(self.ana)

        resp = cliente.post(f"{SEGUIMIENTOS_URL}{seg.pk}/completar/")
        self.assertEqual(resp.status_code, 200, resp.data)
        seg.refresh_from_db()
        self.assertTrue(seg.completado)
        self.assertIsNotNone(seg.completado_at)

        resp = cliente.patch(f"{SEGUIMIENTOS_URL}{seg.pk}/", {"completado": False}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        seg.refresh_from_db()
        self.assertFalse(seg.completado)
        self.assertIsNone(seg.completado_at)

    def test_reprogramar_el_recordatorio_y_borrar(self):
        seg = self._seg(self._op(self.ana), fecha_recordatorio=date(2026, 11, 1))
        cliente = self._client(self.ana)

        resp = cliente.patch(f"{SEGUIMIENTOS_URL}{seg.pk}/", {"fecha_recordatorio": "2026-12-01"}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        seg.refresh_from_db()
        self.assertEqual(seg.fecha_recordatorio, date(2026, 12, 1))
        self.assertEqual(cliente.delete(f"{SEGUIMIENTOS_URL}{seg.pk}/").status_code, 204)
        self.assertFalse(OportunidadSeguimiento.objects.exists())

    def test_no_se_puede_mover_un_seguimiento_a_otra_oportunidad(self):
        seg = self._seg(self._op(self.ana))
        otra = self._op(self.ana)

        resp = self._client(self.ana).patch(f"{SEGUIMIENTOS_URL}{seg.pk}/", {"oportunidad": otra.pk}, format="json")

        self.assertEqual(resp.status_code, 400, resp.data)

    # -- transferir ----------------------------------------------------------

    def test_el_admin_transfiere_la_oportunidad(self):
        op = self._op(self.ana)

        resp = self._client(self.jefe).post(f"{OPORTUNIDADES_URL}{op.pk}/transferir/", {"vendedor": self.beto.pk}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        op.refresh_from_db()
        self.assertEqual(op.vendedor_id, self.beto.pk)
        self.assertEqual(self._client(self.ana).get(f"{OPORTUNIDADES_URL}{op.pk}/").status_code, 404)
        self.assertEqual(self._client(self.beto).get(f"{OPORTUNIDADES_URL}{op.pk}/").status_code, 200)

    def test_un_vendedor_no_puede_transferir(self):
        op = self._op(self.ana)

        resp = self._client(self.ana).post(f"{OPORTUNIDADES_URL}{op.pk}/transferir/", {"vendedor": self.beto.pk}, format="json")

        self.assertEqual(resp.status_code, 403)
        op.refresh_from_db()
        self.assertEqual(op.vendedor_id, self.ana.pk)

    def test_no_se_transfiere_a_un_usuario_de_otra_empresa_ni_inexistente(self):
        op = self._op(self.ana)
        url = f"{OPORTUNIDADES_URL}{op.pk}/transferir/"

        self.assertEqual(self._client(self.jefe).post(url, {"vendedor": self.ajeno.pk}, format="json").status_code, 400)
        self.assertEqual(self._client(self.jefe).post(url, {"vendedor": 99999}, format="json").status_code, 400)
        self.assertEqual(self._client(self.jefe).post(url, {}, format="json").status_code, 400)

    # -- onboarding ----------------------------------------------------------

    def test_onboarding_trae_todo_en_una_llamada(self):
        op = self._op(self.ana, cliente=self.cliente)
        self._seg(op, fecha_recordatorio=date(2026, 11, 9))
        self._seg(op, fecha_recordatorio=date(2026, 11, 3))
        self._seg(op, completado=True, fecha_recordatorio=date(2026, 10, 1))
        cot = Cotizacion.objects.create(empresa=self.empresa, vendedor=self.ana, oportunidad=op, estatus=3)

        resp = self._client(self.ana).get(f"{OPORTUNIDADES_URL}{op.pk}/onboarding/")

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.data["oportunidad"]["estado"], "Ganada")
        self.assertEqual(len(resp.data["seguimientos"]), 3)
        self.assertEqual(resp.data["pendientes"], 2)
        self.assertEqual(resp.data["proximo_recordatorio"], date(2026, 11, 3))
        self.assertEqual([c["id"] for c in resp.data["cotizaciones"]], [cot.pk])
        self.assertEqual(resp.data["cotizaciones"][0]["estatus_display"], "AUTORIZADA")
        self.assertIsNone(resp.data["cotizaciones"][0]["pedido_id"])
        self.assertEqual(resp.data["cartera"], [])

    def test_onboarding_de_otro_vendedor_responde_404(self):
        de_beto = self._op(self.beto)

        self.assertEqual(self._client(self.ana).get(f"{OPORTUNIDADES_URL}{de_beto.pk}/onboarding/").status_code, 404)

    def test_onboarding_sin_cliente_trae_cartera_vacia(self):
        op = self._op(self.ana)

        resp = self._client(self.ana).get(f"{OPORTUNIDADES_URL}{op.pk}/onboarding/")

        self.assertEqual((resp.data["seguimientos"], resp.data["pendientes"], resp.data["proximo_recordatorio"]), ([], 0, None))

    def test_onboarding_y_pendientes_hacen_consultas_fijas(self):
        op = self._op(self.ana, cliente=self.cliente)
        # Con al menos una fila: la visibilidad del cliente se resuelve una vez por
        # petición, y solo si hay algún seguimiento con cliente que mostrar.
        self._seg(op)
        cliente = self._client(self.ana)
        cliente.get(f"{OPORTUNIDADES_URL}{op.pk}/onboarding/")

        with CaptureQueriesContext(connection) as pocas:
            cliente.get(f"{OPORTUNIDADES_URL}{op.pk}/onboarding/")
            cliente.get(SEGUIMIENTOS_URL, {"pendientes": "true"})
        for _ in range(10):
            self._seg(op, fecha_recordatorio=date(2026, 11, 1))
            Cotizacion.objects.create(empresa=self.empresa, vendedor=self.ana, oportunidad=op)
        with CaptureQueriesContext(connection) as muchas:
            cliente.get(f"{OPORTUNIDADES_URL}{op.pk}/onboarding/")
            cliente.get(SEGUIMIENTOS_URL, {"pendientes": "true"})

        self.assertEqual(len(pocas), len(muchas))

    # -- contexto para la agenda --------------------------------------------

    CONTEXTO = ("oportunidad_titulo", "oportunidad_nombre_contacto", "oportunidad_cliente_nombre", "vendedor_nombre")

    def _contexto(self, fila):
        return tuple(fila[campo] for campo in self.CONTEXTO)

    def test_el_seguimiento_trae_el_contexto_de_su_oportunidad(self):
        lola = Usuario.objects.create(
            username="lola", email="lola@acme.test", empresa=self.empresa, first_name="Lola", last_name="Paz"
        )
        op = self._op(lola, cliente=self.cliente, nombre_contacto="Luis")
        self.cliente.vendedores.add(lola)  # el nombre del cliente solo sale si lo puede ver
        seg = self._seg(op, vendedor=lola)
        cliente = self._client(lola)
        url = f"{SEGUIMIENTOS_URL}{seg.pk}/"

        respuestas = {
            "lista": cliente.get(SEGUIMIENTOS_URL).data[0],
            "detalle": cliente.get(url).data,
            "alta": cliente.post(SEGUIMIENTOS_URL, {"oportunidad": op.pk, "detalle": "x"}, format="json").data,
            "edicion": cliente.patch(url, {"detalle": "y"}, format="json").data,
            "completar": cliente.post(f"{url}completar/").data,
            "onboarding": cliente.get(f"{OPORTUNIDADES_URL}{op.pk}/onboarding/").data["seguimientos"][0],
        }

        for origen, fila in respuestas.items():
            with self.subTest(origen=origen):
                self.assertEqual(self._contexto(fila), ("Uniformes", "Luis", "Cliente Acme", "Lola Paz"))

    def test_el_contexto_sin_cliente_ni_autor_no_truena(self):
        op = self._op(self.ana)  # sin cliente ni contacto; ana no tiene nombre capturado
        de_ana = self._seg(op)
        sin_autor = self._seg(op, vendedor=None)
        cliente = self._client(self.ana)

        filas = {s["id"]: s for s in cliente.get(SEGUIMIENTOS_URL).data}
        oportunidad = cliente.get(f"{OPORTUNIDADES_URL}{op.pk}/").data

        self.assertEqual(self._contexto(filas[de_ana.pk]), ("Uniformes", "", None, ""))
        self.assertEqual(self._contexto(filas[sin_autor.pk]), ("Uniformes", "", None, None))
        # Misma derivación que la oportunidad: el frontend ve el mismo valor en los dos lados.
        self.assertEqual(filas[de_ana.pk]["oportunidad_cliente_nombre"], oportunidad["cliente_nombre"])

    def test_vendedor_nombre_es_el_autor_no_el_duenio_de_la_oportunidad(self):
        lola = Usuario.objects.create(
            username="lola", email="lola@acme.test", empresa=self.empresa, first_name="Lola", last_name="Paz"
        )
        raul = Usuario.objects.create(
            username="raul", email="raul@acme.test", empresa=self.empresa, first_name="Raul", last_name="Sol",
            is_admin_empresa=True,
        )
        op = self._op(lola)
        seg = self._seg(op, vendedor=raul)
        cliente = self._client(lola)

        onboarding = cliente.get(f"{OPORTUNIDADES_URL}{op.pk}/onboarding/").data

        self.assertEqual(cliente.get(f"{SEGUIMIENTOS_URL}{seg.pk}/").data["vendedor_nombre"], "Raul Sol")
        self.assertEqual(onboarding["seguimientos"][0]["vendedor_nombre"], "Raul Sol")
        self.assertEqual(onboarding["oportunidad"]["vendedor_nombre"], "Lola Paz")

    def test_el_nombre_del_cliente_solo_sale_si_el_usuario_puede_verlo(self):
        op = self._op(self.ana, cliente=self.cliente)  # ana no tiene asignado a ese cliente
        seg = self._seg(op)

        def nombres(user):
            cliente = self._client(user)
            return (
                cliente.get(SEGUIMIENTOS_URL).data[0]["oportunidad_cliente_nombre"],
                cliente.get(f"{SEGUIMIENTOS_URL}{seg.pk}/").data["oportunidad_cliente_nombre"],
                cliente.get(f"{OPORTUNIDADES_URL}{op.pk}/onboarding/").data["seguimientos"][0][
                    "oportunidad_cliente_nombre"
                ],
            )

        self.assertEqual(nombres(self.ana), (None, None, None))
        self.assertEqual(nombres(self.jefe), ("Cliente Acme",) * 3)
        self.cliente.vendedores.add(self.ana)
        self.assertEqual(nombres(self.ana), ("Cliente Acme",) * 3)
        self.cliente.soft_delete()  # dado de baja: el vendedor deja de verlo; el admin, no
        self.assertEqual(nombres(self.ana), (None, None, None))
        self.assertEqual(nombres(self.jefe), ("Cliente Acme",) * 3)
        # EC-798 (0c9a960): el superusuario ve su empresa activa; sin empresa, nada.
        superusuario = Usuario.objects.create(
            username="root", email="root@x.test", is_superuser=True, empresa=self.empresa
        )
        self.assertEqual(nombres(superusuario), ("Cliente Acme",) * 3)
        sin_empresa = Usuario.objects.create(username="root2", email="root2@x.test", is_superuser=True)
        self.assertEqual(self._client(sin_empresa).get(SEGUIMIENTOS_URL).data, [])

    def test_el_listado_con_contexto_no_hace_consultas_por_fila(self):
        self.cliente.vendedores.add(self.ana)
        self._seg(self._op(self.ana, cliente=self.cliente))
        # Mesa de Control ve todos los clientes de la empresa sin tenerlos asignados.
        mesa = Usuario.objects.create(username="mesa", email="mesa@acme.test", empresa=self.empresa)
        rol = Rol.objects.create(
            empresa=self.empresa, codigo="MESACONTROL-0002", nombre="Mesa-de-control", estatus=Rol.Estatus.ACTIVO
        )
        UsuarioRol.objects.create(usuario=mesa, rol=rol, empresa=self.empresa)
        self._seg(self._op(mesa, cliente=self.cliente), vendedor=mesa)
        clientes = {
            "admin": self._client(self.jefe), "vendedor": self._client(self.ana), "mesa": self._client(mesa),
        }

        def medir():
            consultas, filas = {}, {}
            for quien, cliente in clientes.items():
                with CaptureQueriesContext(connection) as ctx:
                    filas[quien] = len(cliente.get(SEGUIMIENTOS_URL).data)
                consultas[quien] = len(ctx)
            return consultas, filas

        medir()
        pocas, _ = medir()
        for i in range(10):
            autor = Usuario.objects.create(username=f"v{i}", email=f"v{i}@acme.test", empresa=self.empresa)
            otro_cliente = Cliente.objects.create(empresa=self.empresa, nombre=f"Cliente {i}")
            otro_cliente.vendedores.add(self.ana)
            self._seg(self._op(autor, cliente=otro_cliente), vendedor=autor)
            self._seg(self._op(self.ana, cliente=otro_cliente))
            self._seg(self._op(mesa, cliente=Cliente.objects.create(empresa=self.empresa, nombre=f"Sin asignar {i}")))
        muchas, filas = medir()

        self.assertEqual(filas, {"admin": 32, "vendedor": 11, "mesa": 11})
        self.assertEqual(pocas, muchas)
        nombres = [s["oportunidad_cliente_nombre"] for s in clientes["mesa"].get(SEGUIMIENTOS_URL).data]
        self.assertNotIn(None, nombres)

    # -- filtro por dueño de la oportunidad ---------------------------------

    def _ids(self, user, **params):
        resp = self._client(user).get(SEGUIMIENTOS_URL, params)
        self.assertEqual(resp.status_code, 200, resp.data)
        return [s["id"] for s in resp.data]

    def test_oportunidad_vendedor_filtra_por_el_duenio_de_la_oportunidad(self):
        op_ana = self._op(self.ana)
        de_ana = self._seg(op_ana)
        del_jefe_en_la_de_ana = self._seg(op_ana, vendedor=self.jefe)
        de_beto = self._seg(self._op(self.beto), vendedor=self.beto)

        self.assertCountEqual(
            self._ids(self.jefe, oportunidad_vendedor=self.ana.pk), [de_ana.pk, del_jefe_en_la_de_ana.pk]
        )
        self.assertEqual(self._ids(self.jefe, oportunidad_vendedor=self.beto.pk), [de_beto.pk])
        self.assertEqual(self._ids(self.jefe, oportunidad_vendedor=self.jefe.pk), [])
        self.assertCountEqual(
            self._ids(self.ana, oportunidad_vendedor=self.ana.pk), [de_ana.pk, del_jefe_en_la_de_ana.pk]
        )
        # Sin el filtro todo sigue igual.
        self.assertEqual(len(self._ids(self.jefe)), 3)

    def test_oportunidad_vendedor_se_combina_con_los_pendientes_de_hoy(self):
        hoy = timezone.localdate()
        op_ana = self._op(self.ana)
        vencido = self._seg(op_ana, fecha_recordatorio=hoy - timedelta(days=2))
        de_hoy = self._seg(op_ana, vendedor=self.jefe, fecha_recordatorio=hoy)
        self._seg(op_ana, fecha_recordatorio=hoy + timedelta(days=3))
        self._seg(op_ana, fecha_recordatorio=hoy - timedelta(days=1), completado=True)
        self._seg(self._op(self.beto), vendedor=self.beto, fecha_recordatorio=hoy - timedelta(days=5))

        agenda = {"pendientes": "true", "hasta": "hoy"}

        self.assertEqual(self._ids(self.jefe, oportunidad_vendedor=self.ana.pk, **agenda), [vencido.pk, de_hoy.pk])
        self.assertEqual(self._ids(self.ana, oportunidad_vendedor=self.ana.pk, **agenda), [vencido.pk, de_hoy.pk])
        self.assertEqual(len(self._ids(self.jefe, **agenda)), 3)

    def test_oportunidad_vendedor_no_amplia_el_alcance(self):
        self._seg(self._op(self.ana))
        self._seg(self._op(self.beto), vendedor=self.beto)

        # Un vendedor no ve lo de otro por pedirlo, ni otra empresa lo de ésta.
        self.assertEqual(self._ids(self.ana, oportunidad_vendedor=self.beto.pk), [])
        for user in (self.ajeno, self.sin_empresa):
            with self.subTest(user=user.username):
                self.assertEqual(self._ids(user), [])
                self.assertEqual(self._ids(user, oportunidad_vendedor=self.ana.pk), [])
                self.assertEqual(self._ids(user, oportunidad_vendedor=user.pk), [])

    def test_oportunidad_vendedor_no_numerico_es_400(self):
        resp = self._client(self.jefe).get(SEGUIMIENTOS_URL, {"oportunidad_vendedor": "abc"})

        self.assertEqual(resp.status_code, 400)
        self.assertIn("oportunidad_vendedor", resp.data)

    def test_ordering_no_acepta_los_campos_de_contexto(self):
        primero = self._seg(self._op(self.ana, nombre_contacto="Abel"))
        segundo = self._seg(self._op(self.ana, nombre_contacto="Zoe", cliente=self.cliente))
        por_omision = [segundo.pk, primero.pk]

        for campo in (
            "vendedor__get_full_name", "-vendedor__get_full_name", "vendedor_nombre",
            "oportunidad__titulo", "oportunidad_titulo", "oportunidad__nombre_contacto",
            "oportunidad_nombre_contacto", "oportunidad__cliente__nombre", "oportunidad_cliente_nombre",
        ):
            with self.subTest(campo=campo):
                self.assertEqual(self._ids(self.ana, ordering=campo), por_omision)
        # Los de siempre siguen ordenando.
        self.assertEqual(self._ids(self.ana, ordering="id"), [primero.pk, segundo.pk])
        for campo in ("fecha_recordatorio", "-created_at", "completado", "tipo", "vendedor", "oportunidad"):
            with self.subTest(campo=campo):
                self._ids(self.ana, ordering=campo)


class OportunidadesValidacionesTests(OportunidadesBase):
    """Cliente visible, sucursal de la empresa y parámetros inválidos (400, no 500)."""

    def test_no_se_liga_un_cliente_que_el_vendedor_no_ve(self):
        resp = self._client(self.ana).post(OPORTUNIDADES_URL, {"titulo": "X", "cliente": self.cliente.pk})
        self.assertEqual(resp.status_code, 400)

        self.cliente.vendedores.add(self.ana)
        resp = self._client(self.ana).post(OPORTUNIDADES_URL, {"titulo": "X", "cliente": self.cliente.pk})
        self.assertEqual(resp.status_code, 201)

    def test_no_se_liga_un_cliente_dado_de_baja(self):
        self.cliente.vendedores.add(self.ana)
        self.cliente.soft_delete()

        resp = self._client(self.ana).post(OPORTUNIDADES_URL, {"titulo": "X", "cliente": self.cliente.pk})

        self.assertEqual(resp.status_code, 400)

    def test_onboarding_no_muestra_cartera_de_un_cliente_no_visible(self):
        op = self._op(self.ana, cliente=self.cliente)

        resp = self._client(self.ana).get(f"{OPORTUNIDADES_URL}{op.pk}/onboarding/")

        self.assertEqual(resp.data["cartera"], [])

    def test_cliente_nombre_no_sale_si_el_vendedor_no_ve_al_cliente(self):
        op = self._op(self.ana, cliente=self.cliente)
        url = f"{OPORTUNIDADES_URL}{op.pk}/"

        self.assertIsNone(self._client(self.ana).get(url).data["cliente_nombre"])
        self.assertIsNone(self._client(self.ana).get(OPORTUNIDADES_URL).data[0]["cliente_nombre"])
        self.assertIsNone(self._client(self.ana).get(f"{url}onboarding/").data["oportunidad"]["cliente_nombre"])
        self.assertEqual(self._client(self.jefe).get(url).data["cliente_nombre"], "Cliente Acme")

        self.cliente.vendedores.add(self.ana)
        self.assertEqual(self._client(self.ana).get(url).data["cliente_nombre"], "Cliente Acme")

    # -- razón social del cliente (EC-902) ------------------------------------

    def _cliente_rs(self, nombre, razon_social, asignado_a=()):
        cliente = Cliente.objects.create(empresa=self.empresa, nombre=nombre, razon_social=razon_social)
        cliente.vendedores.add(*asignado_a)
        return cliente

    def _mesa(self):
        """Mesa de Control: ve todos los clientes de la empresa por departamento, sin
        tenerlos asignados (``clientes_visibles``), y sus propias oportunidades."""
        mesa = Usuario.objects.create(username="mesa", email="mesa@acme.test", empresa=self.empresa)
        rol = Rol.objects.create(
            empresa=self.empresa, codigo="MESACONTROL-0002", nombre="Mesa-de-control", estatus=Rol.Estatus.ACTIVO
        )
        _con_claves(rol, ("R-CRM",))
        UsuarioRol.objects.create(usuario=mesa, rol=rol, empresa=self.empresa)
        return mesa

    def test_cliente_razon_social_sale_en_lista_detalle_onboarding_y_transferir(self):
        cliente = self._cliente_rs("Corto", "Corto SA de CV", asignado_a=[self.ana])
        op = self._op(self.ana, cliente=cliente)
        url = f"{OPORTUNIDADES_URL}{op.pk}/"
        ana = self._client(self.ana)

        respuestas = {
            "lista": ana.get(OPORTUNIDADES_URL).data[0],
            "detalle": ana.get(url).data,
            "onboarding": ana.get(f"{url}onboarding/").data["oportunidad"],
            "transferir": self._client(self.jefe).post(f"{url}transferir/", {"vendedor": self.beto.pk}).data,
        }

        for donde, fila in respuestas.items():
            with self.subTest(donde=donde):
                self.assertEqual(fila["cliente_razon_social"], "Corto SA de CV")
                # ``cliente_nombre`` sigue siendo el nombre corto.
                self.assertEqual(fila["cliente_nombre"], "Corto")

    def test_cliente_razon_social_es_null_sin_cliente_y_con_cliente_oculto(self):
        sin_cliente = self._op(self.ana)
        oculto = self._op(self.ana, cliente=self._cliente_rs("Oculto", "Oculto SA"))
        ana = self._client(self.ana)

        for op in (sin_cliente, oculto):
            url = f"{OPORTUNIDADES_URL}{op.pk}/"
            fila = next(o for o in ana.get(OPORTUNIDADES_URL).data if o["id"] == op.pk)
            for donde, datos in {
                "lista": fila, "detalle": ana.get(url).data, "onboarding": ana.get(f"{url}onboarding/").data["oportunidad"],
            }.items():
                with self.subTest(op=op.pk, donde=donde):
                    # La llave siempre viene, en ``null``.
                    self.assertIn("cliente_razon_social", datos)
                    self.assertIsNone(datos["cliente_razon_social"])
                    self.assertIsNone(datos["cliente_nombre"])

    def test_cliente_razon_social_lo_ven_admin_y_mesa_de_control(self):
        cliente = self._cliente_rs("Oculto", "Oculto SA")
        mesa = self._mesa()
        de_ana = self._op(self.ana, cliente=cliente)
        de_mesa = self._op(mesa, cliente=cliente)

        self.assertEqual(self._client(self.jefe).get(f"{OPORTUNIDADES_URL}{de_ana.pk}/").data["cliente_razon_social"], "Oculto SA")
        self.assertEqual(self._client(mesa).get(OPORTUNIDADES_URL).data[0]["cliente_razon_social"], "Oculto SA")
        self.assertEqual(self._client(mesa).get(f"{OPORTUNIDADES_URL}{de_mesa.pk}/").data["cliente_razon_social"], "Oculto SA")
        # Para Ana, el mismo cliente sigue oculto.
        self.assertIsNone(self._client(self.ana).get(f"{OPORTUNIDADES_URL}{de_ana.pk}/").data["cliente_razon_social"])

    def test_cliente_razon_social_no_agrega_consultas_por_fila(self):
        def consultas(user):
            with CaptureQueriesContext(connection) as ctx:
                resp = self._client(user).get(OPORTUNIDADES_URL)
            self.assertEqual(resp.status_code, 200)
            return len(ctx), len(resp.data)

        self._op(self.ana, cliente=self._cliente_rs("C0", "C0 SA", asignado_a=[self.ana]))
        consultas(self.ana)  # calienta cachés de permisos
        pocas = {"vendedor": consultas(self.ana)[0], "admin": consultas(self.jefe)[0]}
        for i in range(1, 8):
            asignado = [self.ana] if i % 2 else []
            self._op(self.ana, cliente=self._cliente_rs(f"C{i}", f"C{i} SA", asignado_a=asignado))
        muchas = {"vendedor": consultas(self.ana), "admin": consultas(self.jefe)}

        self.assertEqual({k: v[1] for k, v in muchas.items()}, {"vendedor": 8, "admin": 8})
        self.assertEqual(pocas, {k: v[0] for k, v in muchas.items()})

    def _escenario_orden(self):
        """Tres clientes de Ana (uno oculto para ella) y una oportunidad sin cliente.
        Nombre y razón social van en órdenes distintos para que no se confundan."""
        visible_a = self._cliente_rs("Alfa", "Zeta SA", asignado_a=[self.ana])
        oculto = self._cliente_rs("Beta", "Alfa SA")
        visible_c = self._cliente_rs("Gama", "Media SA", asignado_a=[self.ana])
        return {
            "a": self._op(self.ana, cliente=visible_a).pk,
            "b": self._op(self.ana, cliente=oculto).pk,
            "c": self._op(self.ana, cliente=visible_c).pk,
            "n": self._op(self.ana).pk,
        }

    def _orden(self, user, ordering):
        resp = self._client(user).get(OPORTUNIDADES_URL, {"ordering": ordering})
        self.assertEqual(resp.status_code, 200, ordering)
        return [o["id"] for o in resp.data]

    def test_ordering_por_campos_del_cliente_trata_al_oculto_como_null(self):
        ops = self._escenario_orden()

        def ids(*claves):
            return [ops[c] for c in claves]

        # ASC deja los NULL al final y DESC al principio (PostgreSQL); entre ellos, ``-id``.
        # Para Ana, "Beta"/"Alfa SA" (oculto) cuenta como la oportunidad sin cliente.
        esperado = {
            (self.ana, "cliente__razon_social,-id"): ids("c", "a", "n", "b"),
            (self.ana, "-cliente__razon_social,-id"): ids("n", "b", "a", "c"),
            (self.ana, "cliente__nombre,-id"): ids("a", "c", "n", "b"),
            (self.ana, "-cliente__nombre,-id"): ids("n", "b", "c", "a"),
            # El admin ve todos los clientes: orden de siempre.
            (self.jefe, "cliente__razon_social,-id"): ids("b", "c", "a", "n"),
            (self.jefe, "-cliente__razon_social,-id"): ids("n", "a", "c", "b"),
            (self.jefe, "cliente__nombre,-id"): ids("a", "b", "c", "n"),
            (self.jefe, "-cliente__nombre,-id"): ids("n", "c", "b", "a"),
        }
        for (user, ordering), ids_esperados in esperado.items():
            with self.subTest(user=user.username, ordering=ordering):
                self.assertEqual(self._orden(user, ordering), ids_esperados)

    def test_ordering_por_campos_del_cliente_con_mesa_de_control(self):
        # Mesa ve al cliente por departamento: pasa por el EXISTS y lo ordena como visible.
        mesa = self._mesa()
        zeta = self._op(mesa, cliente=self._cliente_rs("Alfa", "Zeta SA")).pk
        alfa = self._op(mesa, cliente=self._cliente_rs("Beta", "Alfa SA")).pk

        self.assertEqual(self._orden(mesa, "cliente__razon_social,-id"), [alfa, zeta])
        self.assertEqual(self._orden(mesa, "-cliente__razon_social,-id"), [zeta, alfa])
        self.assertEqual(self._orden(mesa, "cliente__nombre,-id"), [zeta, alfa])

    def test_ordering_por_razon_social_sigue_la_etiqueta_visible(self):
        # Sin razón social (vacía o en blanco) la etiqueta es el nombre: ordena entre las Z,
        # no al principio. Un cliente oculto sigue ordenando como NULL.
        alfa = self._op(self.ana, cliente=self._cliente_rs("Primero", "Alfa SA", asignado_a=[self.ana])).pk
        yate = self._op(self.ana, cliente=self._cliente_rs("Otro", "Yate SA", asignado_a=[self.ana])).pk
        zeta = self._op(self.ana, cliente=self._cliente_rs("Zeta", "", asignado_a=[self.ana])).pk
        zebra = self._op(self.ana, cliente=self._cliente_rs("Zebra", "   ", asignado_a=[self.ana])).pk
        zorro = self._op(self.ana, cliente=self._cliente_rs("Ultimo", "Zorro SA", asignado_a=[self.ana])).pk
        oculto = self._op(self.ana, cliente=self._cliente_rs("Aaa", "")).pk
        sin_cliente = self._op(self.ana).pk

        esperado = [alfa, yate, zebra, zeta, zorro]
        self.assertEqual(self._orden(self.ana, "cliente__razon_social,-id"), esperado + [sin_cliente, oculto])
        self.assertEqual(self._orden(self.ana, "-cliente__razon_social,-id"), [sin_cliente, oculto] + esperado[::-1])
        # El admin ve también al "oculto" ("Aaa" por su nombre): va primero.
        self.assertEqual(self._orden(self.jefe, "cliente__razon_social,-id"), [oculto] + esperado + [sin_cliente])
        # Lo que devuelve el campo no cambia: la razón social tal cual.
        filas = {o["id"]: o for o in self._client(self.ana).get(OPORTUNIDADES_URL).data}
        self.assertEqual((filas[zeta]["cliente_razon_social"], filas[zebra]["cliente_razon_social"]), ("", "   "))

    def test_ordering_por_cliente_sin_desempate_y_terminos_internos(self):
        ops = self._escenario_orden()
        # Sin ``-id`` también responde; los alias internos no son términos públicos.
        self.assertEqual(self._orden(self.ana, "cliente__razon_social")[:2], [ops["c"], ops["a"]])
        por_omision = self._orden(self.ana, "")
        for termino in ("orden_cliente_razon_social", "-orden_cliente_nombre", "cliente_razon_social"):
            with self.subTest(termino=termino):
                self.assertEqual(self._orden(self.ana, termino), por_omision)

    def test_ordering_por_cliente_no_agrega_consultas_por_fila(self):
        def consultas(user, ordering):
            with CaptureQueriesContext(connection) as ctx:
                resp = self._client(user).get(OPORTUNIDADES_URL, {"ordering": ordering} if ordering else {})
            self.assertEqual(resp.status_code, 200)
            return len(ctx)

        casos = [
            (user, ordering)
            for user in (self.ana, self.jefe)
            for ordering in (None, "titulo,-id", "cliente__razon_social,-id", "-cliente__nombre,-id")
        ]
        self._op(self.ana, cliente=self._cliente_rs("C0", "C0 SA", asignado_a=[self.ana]))
        consultas(self.ana, None)  # calienta cachés de permisos
        pocas = {caso: consultas(*caso) for caso in casos}
        for i in range(1, 8):
            asignado = [self.ana] if i % 2 else []
            self._op(self.ana, cliente=self._cliente_rs(f"C{i}", f"C{i} SA", asignado_a=asignado))
        muchas = {caso: consultas(*caso) for caso in casos}

        self.assertEqual(pocas, muchas)
        # Ordenar por el cliente no agrega viajes a la BD: el EXISTS va en la misma consulta.
        for user in (self.ana, self.jefe):
            self.assertEqual(muchas[(user, "cliente__razon_social,-id")], muchas[(user, None)])

    def test_exists_de_clientes_solo_al_ordenar_por_cliente_y_si_no_los_ve_todos(self):
        self._op(self.ana, cliente=self._cliente_rs("C0", "C0 SA", asignado_a=[self.ana]))

        def listado_con_exists(user, ordering):
            with CaptureQueriesContext(connection) as ctx:
                self._client(user).get(OPORTUNIDADES_URL, {"ordering": ordering} if ordering else {})
            listado = [q["sql"] for q in ctx.captured_queries if 'FROM "oportunidades"' in q["sql"]]
            self.assertEqual(len(listado), 1)
            return 'FROM "clientes"' in listado[0]

        self.assertFalse(listado_con_exists(self.ana, None))
        self.assertFalse(listado_con_exists(self.ana, "titulo,-id"))
        self.assertTrue(listado_con_exists(self.ana, "cliente__razon_social,-id"))
        self.assertTrue(listado_con_exists(self.ana, "-cliente__nombre"))
        self.assertFalse(listado_con_exists(self.jefe, "cliente__razon_social,-id"))

    def _busca(self, user, q, url=OPORTUNIDADES_URL):
        resp = self._client(user).get(url, {"q": q})
        self.assertEqual(resp.status_code, 200, q)
        return {o["id"] for o in resp.data}

    def test_q_busca_por_razon_social_y_nombre_del_cliente_visible(self):
        visible = self._op(self.ana, cliente=self._cliente_rs("Corto Visible", "Textiles Norte SA", asignado_a=[self.ana]))
        self._op(self.ana, cliente=self._cliente_rs("Otro", "Otra SA", asignado_a=[self.ana]))

        self.assertEqual(self._busca(self.ana, "textiles norte"), {visible.pk})
        self.assertEqual(self._busca(self.ana, "corto vis"), {visible.pk})
        # Título y contacto siguen igual.
        por_titulo = self._op(self.ana, nombre_contacto="Ximena")
        self.assertEqual(self._busca(self.ana, "ximena"), {por_titulo.pk})
        self.assertIn(visible.pk, self._busca(self.ana, "uniformes"))

    def test_q_no_encuentra_por_cliente_oculto_para_el_vendedor(self):
        oculto = self._op(self.ana, cliente=self._cliente_rs("Corto Oculto", "Secreta SA"))

        self.assertEqual(self._busca(self.ana, "secreta"), set())
        self.assertEqual(self._busca(self.ana, "corto oculto"), set())
        # El embudo usa los mismos filtros: tampoco cuenta la oportunidad.
        embudo = self._client(self.ana).get(f"{OPORTUNIDADES_URL}embudo/", {"q": "secreta"}).data
        self.assertEqual(embudo["total"]["cantidad"], 0)
        # Por su propio título sí sale: lo que se oculta es el cliente, no la oportunidad.
        self.assertEqual(self._busca(self.ana, "uniformes"), {oculto.pk})
        # Si se le asigna el cliente, ya lo encuentra.
        oculto.cliente.vendedores.add(self.ana)
        self.assertEqual(self._busca(self.ana, "secreta"), {oculto.pk})

    def test_q_por_cliente_para_quien_ve_todos_los_clientes(self):
        cliente = self._cliente_rs("Corto Oculto", "Secreta SA")
        de_ana = self._op(self.ana, cliente=cliente)
        mesa = self._mesa()
        de_mesa = self._op(mesa, cliente=cliente)

        self.assertEqual(self._busca(self.jefe, "secreta"), {de_ana.pk, de_mesa.pk})
        self.assertEqual(self._busca(self.jefe, "corto oculto"), {de_ana.pk, de_mesa.pk})
        self.assertEqual(self._busca(mesa, "secreta"), {de_mesa.pk})
        self.assertEqual(self._busca(mesa, "corto oculto"), {de_mesa.pk})

    def test_q_por_cliente_no_agrega_consultas_ni_exists_para_el_admin(self):
        self._op(self.ana, cliente=self._cliente_rs("C0", "C0 SA", asignado_a=[self.ana]))

        def medir(user):
            with CaptureQueriesContext(connection) as ctx:
                resp = self._client(user).get(OPORTUNIDADES_URL, {"q": "sa"})
            self.assertEqual(resp.status_code, 200)
            listado = [q["sql"] for q in ctx.captured_queries if 'FROM "oportunidades"' in q["sql"]]
            return len(ctx), 'FROM "clientes"' in listado[0]

        medir(self.ana)  # calienta cachés de permisos
        pocas = {"vendedor": medir(self.ana), "admin": medir(self.jefe)}
        for i in range(1, 8):
            asignado = [self.ana] if i % 2 else []
            self._op(self.ana, cliente=self._cliente_rs(f"C{i}", f"C{i} SA", asignado_a=asignado))
        muchas = {"vendedor": medir(self.ana), "admin": medir(self.jefe)}

        self.assertEqual(pocas, muchas)
        self.assertEqual(muchas, {"vendedor": (pocas["vendedor"][0], True), "admin": (pocas["admin"][0], False)})

    # -- quien ve todos los clientes sin ser admin (por departamento) --------
    # ``ve_clientes_sin_asignacion`` es solo superusuario y admin de empresa. Los que no
    # son admin y ven todos los clientes de la empresa lo hacen por departamento (Mesa de
    # Control, Contabilidad: ``DEPARTAMENTOS_TODOS_LOS_CLIENTES``) y pasan por el EXISTS.

    def _por_departamento(self, clave):
        user = Usuario.objects.create(username=f"u-{clave}", email=f"{clave.lower()}@acme.test", empresa=self.empresa)
        rol = Rol.objects.create(
            empresa=self.empresa, codigo=f"{clave}-0901", nombre=clave, estatus=Rol.Estatus.ACTIVO,
            clave_departamento=clave,
        )
        _con_claves(rol, ("R-CRM",))
        UsuarioRol.objects.create(usuario=user, rol=rol, empresa=self.empresa)
        return user

    def _revisar_ve_todos_por_departamento(self, clave):
        user = self._por_departamento(clave)
        # Ninguno de estos clientes está asignado al usuario.
        ops = {
            "a": self._op(user, cliente=self._cliente_rs("Alfa", "Zeta SA")).pk,
            "b": self._op(user, cliente=self._cliente_rs("Beta", "Alfa SA")).pk,
            "c": self._op(user, cliente=self._cliente_rs("Gama", "Media SA")).pk,
            "n": self._op(user).pk,
        }
        suyas = set(ops.values())

        def ids(*claves):
            return [ops[c] for c in claves]

        def del_admin(lista):
            return [i for i in lista if i in suyas]

        # Nombre y razón social, con valor y no en null.
        filas = {o["id"]: o for o in self._client(user).get(OPORTUNIDADES_URL).data}
        detalle = self._client(user).get(f"{OPORTUNIDADES_URL}{ops['b']}/").data
        for fila in (filas[ops["b"]], detalle):
            self.assertEqual((fila["cliente_nombre"], fila["cliente_razon_social"]), ("Beta", "Alfa SA"))

        # ``?q=`` por razón social y por nombre corto, igual que el admin.
        for q, esperado in (("alfa sa", {ops["b"]}), ("beta", {ops["b"]}), ("media", {ops["c"]}), ("gama", {ops["c"]})):
            with self.subTest(q=q):
                self.assertEqual(self._busca(user, q), esperado)
                self.assertEqual(self._busca(self.jefe, q) & suyas, esperado)

        # Orden por el valor real del cliente, no como NULL; el mismo que ve el admin.
        esperado = {
            "cliente__razon_social,-id": ids("b", "c", "a", "n"),
            "-cliente__razon_social,-id": ids("n", "a", "c", "b"),
            "cliente__nombre,-id": ids("a", "b", "c", "n"),
            "-cliente__nombre,-id": ids("n", "c", "b", "a"),
        }
        for ordering, ids_esperados in esperado.items():
            with self.subTest(ordering=ordering):
                self.assertEqual(self._orden(user, ordering), ids_esperados)
                self.assertEqual(del_admin(self._orden(self.jefe, ordering)), ids_esperados)

    def test_un_solo_objeto_hace_las_mismas_consultas_que_antes_del_campo(self):
        # Conteos de ``main`` antes de EC-902 (medidos con estas mismas peticiones). El
        # campo nuevo no agrega viajes: la consulta de visibilidad sigue siendo una.
        cliente = self._cliente_rs("N", "RS")
        casos = {
            "vendedor": (self.ana, {"detalle": 4, "onboarding": 8}),
            "mesa": (self._por_departamento("MESACONTROL"), {"detalle": 4, "onboarding": 9}),
            "contabilidad": (self._por_departamento("CONTABILIDAD"), {"detalle": 4, "onboarding": 9}),
            "admin": (self.jefe, {"detalle": 1, "onboarding": 7}),
        }
        for quien, (user, esperado) in casos.items():
            op = self._op(self.ana if quien == "admin" else user, cliente=cliente)
            url = f"{OPORTUNIDADES_URL}{op.pk}/"
            api = self._client(user)
            api.get(url)  # calienta cachés de permisos
            for nombre, ruta in (("detalle", url), ("onboarding", f"{url}onboarding/")):
                with self.subTest(quien=quien, nombre=nombre):
                    with CaptureQueriesContext(connection) as ctx:
                        resp = api.get(ruta)
                    self.assertEqual(resp.status_code, 200)
                    self.assertEqual(len(ctx), esperado[nombre])
                    visibilidad = [q for q in ctx.captured_queries if q["sql"].lstrip().startswith('SELECT "clientes"."id"')]
                    self.assertEqual(len(visibilidad), 0 if quien == "admin" else 1)

        # ``transferir`` solo lo hace el admin (403 para los demás), que no consulta visibilidad.
        op = self._op(self.ana, cliente=cliente)
        api = self._client(self.jefe)
        with CaptureQueriesContext(connection) as ctx:
            resp = api.post(f"{OPORTUNIDADES_URL}{op.pk}/transferir/", {"vendedor": self.beto.pk})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(ctx), 6)
        self.assertEqual(resp.data["cliente_razon_social"], "RS")

    def test_contabilidad_ve_nombre_busca_y_ordena_por_clientes_no_asignados(self):
        self._revisar_ve_todos_por_departamento("CONTABILIDAD")

    def test_mesa_de_control_ve_nombre_busca_y_ordena_por_clientes_no_asignados(self):
        self._revisar_ve_todos_por_departamento("MESACONTROL")

    def test_transferir_pasa_las_cotizaciones_al_nuevo_dueno(self):
        self.cliente.vendedores.add(self.ana)
        op = self._op(self.ana, cliente=self.cliente)
        resp = self._client(self.ana).post(f"{OPORTUNIDADES_URL}{op.pk}/cotizar/")
        cot = resp.data["cotizacion_id"]

        self._client(self.jefe).post(f"{OPORTUNIDADES_URL}{op.pk}/transferir/", {"vendedor": self.beto.pk})

        self.assertEqual(Cotizacion.objects.get(pk=cot).vendedor, self.beto)
        self.assertEqual(self._client(self.beto).get(f"/api/v1/ventas/cotizaciones/{cot}/").status_code, 200)

    def test_cotizar_como_admin_deja_la_cotizacion_al_dueno(self):
        op = self._op(self.ana, cliente=self.cliente)
        cot = self._client(self.jefe).post(f"{OPORTUNIDADES_URL}{op.pk}/cotizar/").data["cotizacion_id"]

        self.assertEqual(Cotizacion.objects.get(pk=cot).vendedor, self.ana)
        self.assertEqual(self._client(self.ana).get(f"/api/v1/ventas/cotizaciones/{cot}/").status_code, 200)

    def test_cotizar_rechaza_sucursal_de_otra_empresa(self):
        otra_sucursal = Sucursal.objects.create(empresa=self.otra, codigo="GDL", nombre="GDL")
        self.ana.sucursal_default = otra_sucursal
        self.ana.save()
        self.cliente.vendedores.add(self.ana)
        op = self._op(self.ana, cliente=self.cliente)

        resp = self._client(self.ana).post(f"{OPORTUNIDADES_URL}{op.pk}/cotizar/")

        self.assertEqual(resp.status_code, 400)
        self.assertIn("sucursal", resp.data)
        self.assertFalse(Cotizacion.objects.filter(oportunidad=op).exists())

    def test_parametros_no_numericos_responden_400(self):
        c = self._client(self.jefe)
        for url, params in (
            (OPORTUNIDADES_URL, {"cliente": "abc"}),
            (OPORTUNIDADES_URL, {"vendedor": "abc"}),
            (f"{OPORTUNIDADES_URL}embudo/", {"cliente": "abc"}),
            (SEGUIMIENTOS_URL, {"oportunidad": "abc"}),
        ):
            with self.subTest(url=url, params=params):
                self.assertEqual(c.get(url, params).status_code, 400)

    def test_transferir_con_vendedor_no_numerico_es_400(self):
        op = self._op(self.ana)

        resp = self._client(self.jefe).post(f"{OPORTUNIDADES_URL}{op.pk}/transferir/", {"vendedor": "abc"})

        self.assertEqual(resp.status_code, 400)

    def test_transferir_solo_acepta_un_id_valido(self):
        op = self._op(self.ana)
        url = f"{OPORTUNIDADES_URL}{op.pk}/transferir/"
        c = self._client(self.jefe)

        for valor in ("99999999999999999999999", 99999999999999999999999, " 1", "1_0", "-1", -1, 1.5, True, [1]):
            with self.subTest(valor=valor):
                resp = c.post(url, {"vendedor": valor}, format="json")
                self.assertEqual(resp.status_code, 400)
                self.assertIn("vendedor", resp.data)
        op.refresh_from_db()
        self.assertEqual(op.vendedor_id, self.ana.pk)
        # Sigue aceptando el id como número o como texto.
        self.assertEqual(c.post(url, {"vendedor": self.beto.pk}, format="json").status_code, 200)
        self.assertEqual(c.post(url, {"vendedor": str(self.ana.pk)}, format="json").status_code, 200)

    def test_parametros_numericos_solo_aceptan_digitos_y_dentro_de_rango(self):
        c = self._client(self.jefe)
        casos = (
            (OPORTUNIDADES_URL, "cliente"),
            (OPORTUNIDADES_URL, "vendedor"),
            (SEGUIMIENTOS_URL, "oportunidad"),
            (SEGUIMIENTOS_URL, "oportunidad_vendedor"),
        )
        invalidos = ("99999999999999999999999", "9" * 5000, " 1", "1 ", "1_0", "-1", "+1", "1.0", "١٢")
        for url, nombre in casos:
            for valor in invalidos:
                with self.subTest(url=url, nombre=nombre, valor=valor[:25]):
                    resp = c.get(url, {nombre: valor})
                    self.assertEqual(resp.status_code, 400)
                    self.assertIn(nombre, resp.data)
            for valor in ("0", "1", str(2**63 - 1)):
                with self.subTest(url=url, nombre=nombre, valor=valor):
                    self.assertEqual(c.get(url, {nombre: valor}).status_code, 200)

    def test_ordering_invalido_no_truena(self):
        self._op(self.ana)
        for campo in ("zzz", "estado", "-cliente_nombre", "vendedor__password"):
            with self.subTest(campo=campo):
                resp = self._client(self.jefe).get(OPORTUNIDADES_URL, {"ordering": campo})
                self.assertIn(resp.status_code, (200, 400))

    def test_ordering_por_nombre_de_vendedor_se_ignora_y_los_campos_reales_siguen(self):
        cara = self._op(self.ana, monto_estimado=Decimal("200.00"))
        barata = self._op(self.ana, monto_estimado=Decimal("100.00"))
        cliente = self._client(self.ana)

        def ids(campo):
            resp = cliente.get(OPORTUNIDADES_URL, {"ordering": campo})
            self.assertEqual(resp.status_code, 200, campo)
            return [o["id"] for o in resp.data]

        for campo in ("vendedor__get_full_name", "-vendedor__get_full_name", "vendedor_nombre"):
            with self.subTest(campo=campo):
                self.assertEqual(ids(campo), [barata.pk, cara.pk])  # el orden por omisión (-id)
        self.assertEqual(ids("monto_estimado"), [barata.pk, cara.pk])
        self.assertEqual(ids("-monto_estimado"), [cara.pk, barata.pk])
        self.assertEqual(ids("id"), [cara.pk, barata.pk])
        for campo in (
            "titulo", "proximo_contacto", "created_at", "updated_at", "etapa", "cliente", "cliente__nombre",
            "vendedor", "nombre_contacto", "telefono", "correo", "motivo_perdida", "notas",
        ):
            with self.subTest(campo=campo):
                ids(campo)


class SkuMuestraCotizacionTests(TestCase):
    """#449/#437/#438/#441: SKU de muestras en cotización, ``sku_muestra`` y
    respuestas de escritura del pedido."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme-sku", razon_social="ACME SKU SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="SKU", nombre="Matriz")
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente")
        cls.talla = Talla.objects.create(nombre="CH")
        cls.otra_talla = Talla.objects.create(nombre="GR")
        cls.color = Color.objects.create(nombre="Azul", codigo="802", codigo_hex="#00F")
        cls.admin = Usuario.objects.create(
            username="admin@acme-sku.test", email="admin@acme-sku.test",
            empresa=cls.empresa, sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.vendedor = Usuario.objects.create(
            username="vend@acme-sku.test", email="vend@acme-sku.test",
            empresa=cls.empresa, sucursal_default=cls.sucursal,
        )
        cls.cotizacion = Cotizacion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, cliente=cls.cliente,
            moneda=cls.moneda, vendedor=cls.admin,
        )
        cls.pedido = Pedido.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, cliente=cls.cliente,
            moneda=cls.moneda, folio="P-SKU01",
            persona_pagos="Pagos", correo_facturas="p@acme-sku.test",
            telefono_pagos="8100000000", forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )

    def _rows(self):
        return [{
            "producto_nombre_externo": "Gorra muestra",
            "color": self.color.pk,
            "precio_unitario": "10",
            "tallas": [{"talla": self.talla.pk, "cantidad": 2, "precio_unitario": "10"}],
        }]

    def _tallas_cotizacion(self):
        return CotizacionDetalleTalla.objects.filter(cotizacion_detalle__cotizacion=self.cotizacion)

    def test_linea_de_muestra_no_guarda_sku_de_concatenacion(self):
        _save_cotizacion_detalle(self.cotizacion, self._rows(), self.empresa, self.admin)
        self.assertEqual([t.sku for t in self._tallas_cotizacion()], [None])

    def test_editar_cotizacion_conserva_sku_muestra(self):
        _save_cotizacion_detalle(self.cotizacion, self._rows(), self.empresa, self.admin)
        self._tallas_cotizacion().update(sku_muestra="MP1-802-CH")
        _save_cotizacion_detalle(self.cotizacion, self._rows(), self.empresa, self.admin)
        self.assertEqual([t.sku_muestra for t in self._tallas_cotizacion()], ["MP1-802-CH"])

    def test_pedido_detalle_talla_patch_no_escribe_sku_muestra_ni_cambia_talla(self):
        det = PedidoDetalle.objects.create(
            pedido=self.pedido, producto_nombre_externo="Gorra muestra", color=self.color
        )
        dt = PedidoDetalleTalla.objects.create(
            pedido_detalle=det, talla=self.talla, cantidad=2, sku_muestra="MP1-802-CH"
        )
        client = APIClient()
        client.force_authenticate(user=self.vendedor)
        url = f"{PEDIDO_DETALLE_TALLA_URL}{dt.pk}/"
        resp = client.patch(url, {"sku_muestra": "LO-QUE-SEA", "cantidad": 3}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        dt.refresh_from_db()
        self.assertEqual((dt.sku_muestra, dt.cantidad), ("MP1-802-CH", 3))
        resp = client.patch(url, {"talla": self.otra_talla.pk}, format="json")
        self.assertEqual(resp.status_code, 400, resp.content)

    def test_patch_pedido_no_crece_con_los_renglones(self):
        client = APIClient()
        client.force_authenticate(user=self.admin)
        url = f"{PEDIDOS_URL}{self.pedido.pk}/"

        def consultas():
            with CaptureQueriesContext(connection) as ctx:
                resp = client.patch(url, {"observaciones": "x"}, format="json")
            self.assertEqual(resp.status_code, 200, resp.content)
            return len(ctx), resp

        for _ in range(1):
            det = PedidoDetalle.objects.create(
                pedido=self.pedido, producto_nombre_externo="Uno", color=self.color
            )
            PedidoDetalleTalla.objects.create(pedido_detalle=det, talla=self.talla, cantidad=1)
        base, _ = consultas()
        for i in range(4):
            det = PedidoDetalle.objects.create(
                pedido=self.pedido, producto_nombre_externo=f"Otro {i}", color=self.color
            )
            PedidoDetalleTalla.objects.create(pedido_detalle=det, talla=self.talla, cantidad=1)
        mas, resp = consultas()
        self.assertEqual(base, mas)
        ids = [d["id"] for d in resp.data["detalles"]]
        self.assertEqual(ids, sorted(ids))


class RechazoCotizacionComentarioTests(TestCase):
    """Mesa de control debe dar un motivo al rechazar; el vendedor lo ve y reenvía."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme-mc", razon_social="acme-mc SA")
        cls.mesa = Usuario.objects.create(
            username="mesa@acme-mc.test", email="mesa@acme-mc.test",
            empresa=cls.empresa, is_admin_empresa=True,
        )
        cls.vendedor = Usuario.objects.create(
            username="vend@acme-mc.test", email="vend@acme-mc.test", empresa=cls.empresa,
        )
        # El vendedor consulta su cotización: lectura del CRM (#1020).
        rol = _con_claves(
            Rol.objects.create(empresa=cls.empresa, codigo="ventas-rc", nombre="Ventas", estatus=Rol.Estatus.ACTIVO),
            CLAVES_LECTURA_VENTAS,
        )
        UsuarioRol.objects.create(usuario=cls.vendedor, rol=rol, empresa=cls.empresa)

    def setUp(self):
        self.cotizacion = Cotizacion.objects.create(
            empresa=self.empresa, vendedor=self.vendedor, estatus=2,
        )
        self.url = f"/api/v1/ventas/cotizaciones/{self.cotizacion.pk}/"

    def _como(self, user):
        c = APIClient()
        c.force_authenticate(user=user)
        return c

    def test_rechazar_sin_comentario_falla(self):
        for body in ({}, {"comentario": "   "}):
            resp = self._como(self.mesa).post(self.url + "rechazar/", body, format="json")
            self.assertEqual(resp.status_code, 400, resp.content)
        self.cotizacion.refresh_from_db()
        self.assertEqual(self.cotizacion.estatus, 2)

    def test_rechazar_guarda_motivo_y_lo_ve_el_vendedor(self):
        resp = self._como(self.mesa).post(
            self.url + "rechazar/", {"comentario": "Falta el RFC del cliente"}, format="json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.data["cotizacion"]["motivo_rechazo"], "Falta el RFC del cliente")
        detalle = self._como(self.vendedor).get(self.url)
        self.assertEqual(detalle.data["estatus"], 4)
        self.assertEqual(detalle.data["motivo_rechazo"], "Falta el RFC del cliente")

    def test_rechazar_notifica_al_vendedor(self):
        from notificaciones.models import Notificacion

        self._como(self.mesa).post(self.url + "rechazar/", {"comentario": "Precio mal"}, format="json")
        n = Notificacion.objects.get(usuario=self.vendedor, tipo="cotizacion_rechazada")
        self.assertIn(f"#{self.cotizacion.id}", n.mensaje)
        self.assertEqual(n.data["cotizacion_id"], self.cotizacion.id)
        self.assertEqual(n.data["motivo"], "Precio mal")
        self.assertFalse(Notificacion.objects.filter(usuario=self.mesa).exists())

    def test_rechazar_solo_en_revision(self):
        for estatus in (1, 4, 5):
            Cotizacion.objects.filter(pk=self.cotizacion.pk).update(estatus=estatus)
            resp = self._como(self.mesa).post(self.url + "rechazar/", {"comentario": "x"}, format="json")
            self.assertEqual(resp.status_code, 400, (estatus, resp.content))
            self.cotizacion.refresh_from_db()
            self.assertEqual(self.cotizacion.estatus, estatus)
        self.assertFalse(Notificacion.objects.filter(tipo="cotizacion_rechazada").exists())

    def test_rechazar_cotizacion_sin_empresa_no_truena(self):
        """Desde EC-798 (0c9a960) nadie alcanza por la API una cotización sin
        empresa: el superusuario sin empresa recibe 404. La protección contra el
        500 vive en ``crear_notificacion_usuario`` y se prueba directo."""
        from notificaciones.services.notificacion_service import crear_notificacion_usuario

        su = Usuario.objects.create(
            username="su@acme-mc.test", email="su@acme-mc.test", is_superuser=True, is_staff=True
        )
        Cotizacion.objects.filter(pk=self.cotizacion.pk).update(empresa=None)
        resp = self._como(su).post(self.url + "rechazar/", {"comentario": "x"}, format="json")
        self.assertEqual(resp.status_code, 404, resp.content)
        self.cotizacion.refresh_from_db()
        self.assertEqual(self.cotizacion.estatus, 2)

        notificacion = crear_notificacion_usuario(
            None, self.vendedor.pk, "Cotización rechazada", "x", "ventas", "cotizacion_rechazada",
        )
        self.assertIsNone(notificacion)
        self.assertFalse(Notificacion.objects.exists())

    def test_vendedor_reenvia_y_queda_historial(self):
        self._como(self.mesa).post(self.url + "rechazar/", {"comentario": "Precio mal"}, format="json")
        resp = self._como(self.vendedor).post(
            self.url + "enviar-revision/", {"comentario": "Ya corregí el precio"}, format="json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.cotizacion.refresh_from_db()
        self.assertEqual(self.cotizacion.estatus, 2)
        hist = self._como(self.vendedor).get(self.url + "comentarios/")
        self.assertEqual(hist.status_code, 200)
        self.assertEqual([c["tipo"] for c in hist.data], ["RECHAZO", "REENVIO"])
        self.assertEqual([c["comentario"] for c in hist.data], ["Precio mal", "Ya corregí el precio"])

    def test_editar_autorizada_avisa_a_mesa_al_entrar_a_cambios(self):
        """#1316: la cotización autorizada que pasa a Cambios solicitados avisa a
        Mesa de Control una vez (no en cada edición posterior)."""
        Cotizacion.objects.filter(pk=self.cotizacion.pk).update(estatus=3, autorizada_at=timezone.now())
        with patch("notificaciones.services.notificacion_service.crear_notificacion_por_rol") as avisar:
            resp = self._como(self.vendedor).patch(self.url, {"oc": "OC-1316"}, format="json")
            self.assertEqual(resp.status_code, 200, resp.content)
            self.cotizacion.refresh_from_db()
            self.assertEqual(self.cotizacion.estatus, 5)
            self.assertEqual(avisar.call_count, 1)
            kwargs = avisar.call_args.kwargs
            self.assertEqual((kwargs["tipo"], kwargs["codigo_rol"]), ("cotizacion_cambios_solicitados", "MESA-DE-CONTROL"))
            self.assertEqual(kwargs["data"]["cotizacion_id"], self.cotizacion.pk)
            # #1948: en Cambios solicitados ya no se edita.
            resp = self._como(self.vendedor).patch(self.url, {"oc": "OC-1316-B"}, format="json")
            self.assertEqual(resp.status_code, 400, resp.content)
            self.assertEqual(avisar.call_count, 1)

    def test_cambios_solicitados_no_se_envian_a_revision(self):  # #710
        Cotizacion.objects.filter(pk=self.cotizacion.pk).update(estatus=5)

        resp = self._como(self.vendedor).post(self.url + "enviar-revision/")

        self.assertEqual(resp.status_code, 400, resp.content)
        self.cotizacion.refresh_from_db()
        self.assertEqual(self.cotizacion.estatus, 5)

    def test_reenviar_sin_comentario_sigue_permitido(self):
        self._como(self.mesa).post(self.url + "rechazar/", {"comentario": "Precio mal"}, format="json")
        resp = self._como(self.vendedor).post(self.url + "enviar-revision/")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self.cotizacion.comentarios.count(), 1)

    def test_reenvio_relee_el_estatus_bajo_el_lock(self):  # #1334
        # ``get_object`` la ve Rechazada, pero otro envío ya la pasó a revisión:
        # no se duplican el comentario REENVIO ni el aviso.
        self._como(self.mesa).post(self.url + "rechazar/", {"comentario": "Precio mal"}, format="json")
        obsoleta = Cotizacion.objects.get(pk=self.cotizacion.pk)
        Cotizacion.objects.filter(pk=self.cotizacion.pk).update(estatus=2)
        with patch("ventas.api.views.CotizacionViewSet.get_object", return_value=obsoleta):
            resp = self._como(self.vendedor).post(
                self.url + "enviar-revision/", {"comentario": "Otra vez"}, format="json"
            )
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(self.cotizacion.comentarios.count(), 1)


class CotizacionOnboardingRendimientoTests(TestCase):
    """``POST /cotizaciones/onboarding/`` (guardar cotización, alta y edición).

    El número de queries NO debe crecer con renglones × tallas: catálogos y
    variantes se resuelven en lote y los renglones se insertan con ``bulk_create``.
    """

    N_PRODUCTOS = 6
    N_TALLAS = 5

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="perf", razon_social="Perf SA")
        cls.usuario = Usuario.objects.create(
            username="perf@perf.test", email="perf@perf.test",
            empresa=cls.empresa, is_admin_empresa=True,
        )
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente", razon_social="Cliente SA")
        cls.direccion = DireccionCliente.objects.create(
            empresa=cls.empresa, cliente=cls.cliente, destinatario="X", direccion_envio="Calle 1"
        )
        cls.tallas = [Talla.objects.create(nombre=n) for n in ["CH", "M", "G", "XG", "2XG"][: cls.N_TALLAS]]
        cls.color = Color.objects.create(nombre="Rojo", codigo="ROJ", codigo_hex="#f00")
        cls.productos = []
        for i in range(cls.N_PRODUCTOS):
            p = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre=f"Prod {i}", codigo=f"P{i}")
            cls.productos.append(p)
            # Sólo algunas combinaciones con variante (el resto cae al SKU armado).
            if i % 2 == 0:
                for t in cls.tallas:
                    ProductoVariante.objects.create(
                        producto=p, empresa=cls.empresa, color=cls.color, talla=t,
                        sku=f"P{i}-ROJ-{t.nombre}", precio_base=100,
                    )

    def _payload(self, cotizacion_id=None):
        detalle = [
            {
                "producto": p.pk,
                "color": self.color.pk,
                "direccion_envio_cliente": self.direccion.pk,
                "precio_unitario": "10.00",
                "tallas": [
                    {
                        "talla": t.pk,
                        "cantidad": 3,
                        "lleva_bordado": j == 0,
                        "bordado_config": {"posicion": "pecho"} if j == 0 else None,
                    }
                    for j, t in enumerate(self.tallas)
                ],
            }
            for p in self.productos
        ]
        payload = {
            "cotizacion": {"cliente": self.cliente.pk, "subtotal": "100.00", "gran_total": "116.00"},
            "detalle": detalle,
            "servicios_extras": [
                {"nombre": f"Extra {i}", "monto": "5.00", "cantidad": 1} for i in range(3)
            ],
        }
        if cotizacion_id:
            payload["cotizacion_id"] = cotizacion_id
        return payload

    def _post(self, payload):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        with CaptureQueriesContext(connection) as ctx:
            t0 = time.perf_counter()
            resp = client.post(COTIZACION_ONBOARDING_URL, payload, format="json")
            elapsed = (time.perf_counter() - t0) * 1000
        self.assertEqual(resp.status_code, 201, resp.content)
        return resp.json(), len(ctx), elapsed

    def test_guardar_cotizacion_rendimiento(self):
        data, q_alta, ms_alta = self._post(self._payload())
        cot_id = data["cotizacion"]["id"]
        data2, q_edit, ms_edit = self._post(self._payload(cot_id))
        print(
            f"\n[PERF onboarding] {self.N_PRODUCTOS}x{self.N_TALLAS} tallas: "
            f"alta={q_alta} queries {ms_alta:.0f}ms | edición={q_edit} queries {ms_edit:.0f}ms"
        )
        # Techo holgado (hoy 25/29): antes eran ~177/181 y crecían con el tamaño. El hotfix
        # go-live (2D) suma 2 fijas: la lectura y el UPDATE del encabezado desde los renglones.
        self.assertLessEqual(q_alta, 27)
        self.assertLessEqual(q_edit, 31)
        self.assertEqual(len(data2["detalles"]), self.N_PRODUCTOS)
        self.assertEqual(sum(len(d["tallas"]) for d in data2["detalles"]), self.N_PRODUCTOS * self.N_TALLAS)


class AutorizarCotizacionRendimientoTests(TestCase):
    """``POST /cotizaciones/{id}/autorizar/`` (aceptar pedido).

    El número de queries NO debe crecer con renglones × tallas: la copia a
    pedido, el descuento de inventario, el snapshot y la respuesta se resuelven
    en lote.
    """

    N_PRODUCTOS = 6
    N_TALLAS = 5

    @classmethod
    def setUpTestData(cls):
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.empresa = Empresa.objects.create(codigo="perf-au", razon_social="Perf SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="PAU", nombre="perf")
        SerieFolio.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, tipo_documento="PEDIDO", serie="P")
        cls.almacen = Almacen.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, codigo="PT", nombre="PT",
            tipo_almacen="PT", permite_salida=True,
        )
        cls.usuario = Usuario.objects.create(
            username="perf-au@perf.test", email="perf-au@perf.test",
            empresa=cls.empresa, is_admin_empresa=True,
        )
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente", razon_social="Cliente SA")
        cls.tallas = [Talla.objects.create(nombre=n) for n in ["CH", "M", "G", "XG", "2XG"][: cls.N_TALLAS]]
        cls.color = Color.objects.create(nombre="Rojo", codigo="ROJ", codigo_hex="#f00")
        cls.cotizacion = Cotizacion.objects.create(
            empresa=cls.empresa, vendedor=cls.usuario, sucursal=cls.sucursal,
            cliente=cls.cliente, moneda=cls.moneda, estatus=2,
            persona_pagos="Pagos", correo_facturas="p@perf.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
            subtotal="100.00", gran_total="116.00",
        )
        for i in range(cls.N_PRODUCTOS):
            p = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre=f"Prod {i}", codigo=f"P{i}")
            det = CotizacionDetalle.objects.create(
                cotizacion=cls.cotizacion, producto=p, color=cls.color,
                precio_unitario="10.00", subtotal_linea="30.00",
            )
            for t in cls.tallas:
                v = ProductoVariante.objects.create(
                    producto=p, empresa=cls.empresa, color=cls.color, talla=t,
                    sku=f"P{i}-ROJ-{t.nombre}", precio_base=100,
                )
                CotizacionDetalleTalla.objects.create(
                    cotizacion_detalle=det, talla=t, cantidad=3, variante=v,
                    precio_unitario="10.00", subtotal_talla="30.00",
                )
                Existencia.objects.create(
                    producto=p, producto_variante=v, almacen=cls.almacen, cantidad=Decimal("50"),
                )
        for i in range(3):
            CotizacionServicioExtra.objects.create(
                cotizacion=cls.cotizacion, nombre=f"Extra {i}", monto="5.00", cantidad=1,
            )

    def test_autorizar_consulta_los_roles_una_vez(self):
        """EC-784: con un usuario de mesa de control (no admin), el permiso y los
        documentos del pedido de la respuesta comparten sus claves de departamento."""
        mesa = Usuario.objects.create(username="perf-au-mesa@perf.test", email="perf-au-mesa@perf.test", empresa=self.empresa)
        rol = Rol.objects.create(
            empresa=self.empresa, codigo="MESA-AU", nombre="Mesa", estatus=Rol.Estatus.ACTIVO,
            clave_departamento="MESACONTROL",
        )
        UsuarioRol.objects.create(usuario=mesa, rol=rol, empresa=self.empresa)
        client = APIClient()
        client.force_authenticate(user=mesa)
        with CaptureQueriesContext(connection) as consultas:
            # Mesa de control (no admin) ve la cotización por su propio listado.
            resp = client.post(f"/api/v1/ventas/mesa-control/{self.cotizacion.pk}/autorizar/")
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(sum('"usuarios_roles"' in q["sql"] for q in consultas.captured_queries), 1)

    def test_autorizar_rendimiento(self):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        url = f"/api/v1/ventas/cotizaciones/{self.cotizacion.pk}/autorizar/"
        with CaptureQueriesContext(connection) as ctx:
            t0 = time.perf_counter()
            resp = client.post(url)
            elapsed = (time.perf_counter() - t0) * 1000
        self.assertEqual(resp.status_code, 201, resp.content)
        print(
            f"\n[PERF autorizar] {self.N_PRODUCTOS}x{self.N_TALLAS} tallas: "
            f"{len(ctx)} queries {elapsed:.0f}ms"
        )
        # Resultado intacto: renglones, tallas y servicios. Sin salida de inventario (#704).
        pedido = Pedido.objects.get(pk=resp.data["pedido"]["id"])
        self.assertEqual(pedido.detalles.count(), self.N_PRODUCTOS)
        self.assertEqual(
            PedidoDetalleTalla.objects.filter(pedido_detalle__pedido=pedido).count(),
            self.N_PRODUCTOS * self.N_TALLAS,
        )
        self.assertEqual(pedido.servicios_extras.count(), 3)
        self.assertEqual(
            sum(Existencia.objects.values_list("cantidad", flat=True)),
            Decimal("50") * self.N_PRODUCTOS * self.N_TALLAS,
        )
        self.assertFalse(MovimientoInventario.objects.filter(pedido=pedido).exists())
        # Techo holgado (hoy 59): antes eran 261 y crecían con renglones × tallas.
        self.assertLessEqual(len(ctx), 70)



class AutorizarCotizacionIdempotenteTests(TestCase):
    """#1850: ``Idempotency-Key`` en ``autorizar/`` (``/cotizaciones/`` y ``/mesa-control/``).

    Sin la clave, el reintento tras una respuesta perdida responde 400 "debe estar EN
    REVISION", que no dice si se generó el pedido. Con ella, la cotización y el mismo pedido
    (201), sin otro pedido, folio ni aviso al vendedor."""

    @classmethod
    def setUpTestData(cls):
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.empresa = Empresa.objects.create(codigo="idem-au", razon_social="Idem SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="IAU", nombre="idem")
        SerieFolio.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, tipo_documento="PEDIDO", serie="P")
        cls.admin = Usuario.objects.create(
            username="idem-au@idem.test", email="idem-au@idem.test", empresa=cls.empresa, is_admin_empresa=True,
        )
        # Mesa de control sin admin: ve la cotización por el listado de Mesa (estatus 2 y 5).
        cls.mesa = Usuario.objects.create(username="idem-au-mesa@idem.test", email="idem-au-mesa@idem.test", empresa=cls.empresa)
        rol = Rol.objects.create(
            empresa=cls.empresa, codigo="MESA-IAU", nombre="Mesa", estatus=Rol.Estatus.ACTIVO,
            clave_departamento="MESACONTROL",
        )
        UsuarioRol.objects.create(usuario=cls.mesa, rol=rol, empresa=cls.empresa)
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente", razon_social="Cliente SA")
        cls.talla = Talla.objects.create(nombre="M")
        cls.color = Color.objects.create(nombre="Rojo", codigo="ROJ", codigo_hex="#f00")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Prod", codigo="PIAU")
        cls.variante = ProductoVariante.objects.create(
            producto=cls.producto, empresa=cls.empresa, color=cls.color, talla=cls.talla, sku="PIAU-ROJ-M",
            precio_base=100,
        )

    def _cotizacion(self):
        cotizacion = Cotizacion.objects.create(
            empresa=self.empresa, vendedor=self.admin, sucursal=self.sucursal, cliente=self.cliente,
            moneda=self.moneda, estatus=2, persona_pagos="Pagos", correo_facturas="p@idem.test",
            telefono_pagos="8100000000", forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
            subtotal="100.00", gran_total="116.00",
        )
        detalle = CotizacionDetalle.objects.create(
            cotizacion=cotizacion, producto=self.producto, color=self.color, precio_unitario="10.00",
            subtotal_linea="30.00",
        )
        CotizacionDetalleTalla.objects.create(
            cotizacion_detalle=detalle, talla=self.talla, cantidad=3, variante=self.variante,
            precio_unitario="10.00", subtotal_talla="30.00",
        )
        return cotizacion

    def _autorizar(self, cotizacion, clave=None, ruta="cotizaciones", user=None):
        api = APIClient()
        api.force_authenticate(user or self.admin)
        headers = {"Idempotency-Key": str(clave)} if clave else {}
        return api.post(f"/api/v1/ventas/{ruta}/{cotizacion.pk}/autorizar/", headers=headers)

    def _escrito(self):
        return (
            Pedido.objects.filter(empresa=self.empresa).count(),
            SerieFolio.objects.get(empresa=self.empresa, tipo_documento="PEDIDO").folio_actual,
            Notificacion.objects.count(),
        )

    def test_reintento_con_la_misma_clave_responde_el_mismo_pedido(self):
        for ruta, user in (("cotizaciones", self.admin), ("mesa-control", self.mesa)):
            with self.subTest(ruta=ruta):
                cotizacion, clave = self._cotizacion(), uuid.uuid4()
                primero = self._autorizar(cotizacion, clave, ruta, user)
                self.assertEqual(primero.status_code, 201, primero.content)
                antes = self._escrito()

                repetido = self._autorizar(cotizacion, clave, ruta, user)

                self.assertEqual(repetido.status_code, 201, repetido.content)
                self.assertEqual(repetido.json(), primero.json())
                self.assertEqual(self._escrito(), antes)

    def test_una_sola_clave_para_las_dos_rutas(self):
        cotizacion, clave = self._cotizacion(), uuid.uuid4()
        primero = self._autorizar(cotizacion, clave, "mesa-control")
        self.assertEqual(primero.status_code, 201, primero.content)

        repetido = self._autorizar(cotizacion, clave, "cotizaciones")

        self.assertEqual(repetido.status_code, 201, repetido.content)
        self.assertEqual(repetido.json()["pedido"]["id"], primero.json()["pedido"]["id"])
        self.assertEqual(Pedido.objects.filter(cotizacion=cotizacion).count(), 1)

    def test_sin_clave_el_reintento_sigue_siendo_400(self):
        cotizacion = self._cotizacion()
        self.assertEqual(self._autorizar(cotizacion).status_code, 201)

        resp = self._autorizar(cotizacion)

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"cotizacion": "La cotización debe estar EN REVISION para ser autorizada."})

    def test_misma_clave_en_otra_cotizacion_es_400_y_no_la_autoriza(self):
        primera, segunda, clave = self._cotizacion(), self._cotizacion(), uuid.uuid4()
        self.assertEqual(self._autorizar(primera, clave).status_code, 201)

        resp = self._autorizar(segunda, clave)

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"idempotency_key": [
            "Esta autorización ya se registró con otros datos. Revisa el listado antes de registrar otra."]})
        self.assertEqual(resp["X-Error-Code"], "idempotency_mismatch")
        segunda.refresh_from_db()
        self.assertEqual(segunda.estatus, 2)
        self.assertFalse(Pedido.objects.filter(cotizacion=segunda).exists())

    def test_pedido_eliminado_es_409(self):
        cotizacion, clave = self._cotizacion(), uuid.uuid4()
        self.assertEqual(self._autorizar(cotizacion, clave).status_code, 201)
        Pedido.objects.filter(cotizacion=cotizacion).update(activo=False)

        resp = self._autorizar(cotizacion, clave)

        self.assertEqual(resp.status_code, 409, resp.content)
        self.assertEqual(resp.json(), {"detail": "El pedido que generó esta autorización ya fue eliminado."})
        self.assertEqual(resp["X-Error-Code"], "idempotency_conflict")

    def test_rechazada_no_aparta_la_clave(self):
        cotizacion, clave = self._cotizacion(), uuid.uuid4()
        Cotizacion.objects.filter(pk=cotizacion.pk).update(estatus=1)
        self.assertEqual(self._autorizar(cotizacion, clave).status_code, 400)

        Cotizacion.objects.filter(pk=cotizacion.pk).update(estatus=2)
        resp = self._autorizar(cotizacion, clave)

        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(Pedido.objects.filter(cotizacion=cotizacion).count(), 1)

    def test_la_clave_no_salta_mesa_de_control(self):
        from finanzas.models import ClaveIdempotencia

        vendedor = Usuario.objects.create(
            username="idem-au-vend@idem.test", email="idem-au-vend@idem.test", empresa=self.empresa,
        )
        resp = self._autorizar(self._cotizacion(), uuid.uuid4(), user=vendedor)

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("permiso", resp.json())
        self.assertFalse(ClaveIdempotencia.objects.exists())


class AutorizarCotizacionNotificaVendedorTests(TestCase):
    """Al autorizar, el vendedor recibe cotización # y folio del pedido (P-xxxx)."""

    @classmethod
    def setUpTestData(cls):
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.empresa = Empresa.objects.create(codigo="acme-nv", razon_social="acme-nv SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="ANV", nombre="acme-nv")
        SerieFolio.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, tipo_documento="PEDIDO", serie="P")
        cls.mesa = Usuario.objects.create(
            username="mesa@acme-nv.test", email="mesa@acme-nv.test",
            empresa=cls.empresa, is_admin_empresa=True,
        )
        cls.vendedor = Usuario.objects.create(
            username="vend@acme-nv.test", email="vend@acme-nv.test", empresa=cls.empresa,
        )
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente")

    def test_autorizar_notifica_al_vendedor_con_folio(self):
        from notificaciones.models import Notificacion

        cot = Cotizacion.objects.create(
            empresa=self.empresa, vendedor=self.vendedor, sucursal=self.sucursal,
            cliente=self.cliente, moneda=self.moneda, estatus=2,
            persona_pagos="Pagos", correo_facturas="p@acme-nv.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        c = APIClient()
        c.force_authenticate(user=self.mesa)
        resp = c.post(f"/api/v1/ventas/cotizaciones/{cot.pk}/autorizar/")
        self.assertEqual(resp.status_code, 201, resp.content)
        folio = resp.data["pedido"]["folio"]
        n = Notificacion.objects.get(usuario=self.vendedor, tipo="cotizacion_autorizada")
        self.assertIn(f"#{cot.id}", n.mensaje)
        self.assertIn(folio, n.mensaje)
        self.assertEqual(n.data, {"cotizacion_id": cot.id, "pedido_id": resp.data["pedido"]["id"], "pedido_folio": folio})


class CotizacionFlujoEndurecidoTests(TestCase):
    """#479/#480/#481: PATCH sin campos de flujo, motivo en el listado, comentario validado."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme-fl", razon_social="acme-fl SA")
        cls.mesa = Usuario.objects.create(
            username="mesa@acme-fl.test", email="mesa@acme-fl.test",
            empresa=cls.empresa, is_admin_empresa=True,
        )
        cls.vendedor = Usuario.objects.create(
            username="vend@acme-fl.test", email="vend@acme-fl.test", empresa=cls.empresa,
        )
        # El vendedor consulta el listado: lectura del CRM (#1020).
        rol = _con_claves(
            Rol.objects.create(empresa=cls.empresa, codigo="ventas-fl", nombre="Ventas", estatus=Rol.Estatus.ACTIVO),
            CLAVES_LECTURA_VENTAS,
        )
        UsuarioRol.objects.create(usuario=cls.vendedor, rol=rol, empresa=cls.empresa)

    def setUp(self):
        self.cotizacion = Cotizacion.objects.create(
            empresa=self.empresa, vendedor=self.vendedor, estatus=2,
        )
        self.url = f"/api/v1/ventas/cotizaciones/{self.cotizacion.pk}/"

    def _como(self, user):
        c = APIClient()
        c.force_authenticate(user=user)
        return c

    def test_patch_ignora_estatus_y_campos_de_flujo(self):
        # En Borrador: En revisión ya no se edita (#1948).
        Cotizacion.objects.filter(pk=self.cotizacion.pk).update(estatus=1)
        for payload in (
            {"estatus": 3}, {"estatus": 4}, {"estatus": 5},
            {"autorizada_at": "2026-01-01T00:00:00Z"},
            {"cambios_solicitados_at": "2026-01-01T00:00:00Z"},
            {"aprobado_snapshot": {"x": 1}},
        ):
            with self.subTest(payload=payload):
                resp = self._como(self.vendedor).patch(self.url, payload, format="json")
                self.assertEqual(resp.status_code, 200, resp.content)
                self.cotizacion.refresh_from_db()
                self.assertEqual(self.cotizacion.estatus, 1)
                self.assertIsNone(self.cotizacion.autorizada_at)
                self.assertIsNone(self.cotizacion.cambios_solicitados_at)
                self.assertIsNone(self.cotizacion.aprobado_snapshot)

    def test_vendedor_no_autoriza_por_patch_y_si_por_accion_de_mesa(self):
        self._como(self.vendedor).patch(self.url, {"estatus": 3}, format="json")
        resp = self._como(self.mesa).post(
            self.url + "rechazar/", {"comentario": "Falta RFC"}, format="json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)

    def test_listado_incluye_motivo_rechazo(self):
        self._como(self.mesa).post(self.url + "rechazar/", {"comentario": "Falta RFC"}, format="json")
        resp = self._como(self.vendedor).get("/api/v1/ventas/cotizaciones/")
        self.assertEqual(resp.status_code, 200, resp.content)
        filas = resp.data["results"] if isinstance(resp.data, dict) else resp.data
        fila = next(f for f in filas if f["id"] == self.cotizacion.pk)
        self.assertEqual(fila["motivo_rechazo"], "Falta RFC")

    def test_comentario_invalido_es_400_en_rechazar_y_enviar_revision(self):
        self.assertEqual(
            self._como(self.mesa).post(self.url + "rechazar/", ["x"], format="json").status_code, 400
        )
        for valor in (123, True, ["a"], {"a": 1}):
            with self.subTest(valor=valor):
                resp = self._como(self.mesa).post(
                    self.url + "rechazar/", {"comentario": valor}, format="json"
                )
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn("comentario", resp.data)
        Cotizacion.objects.filter(pk=self.cotizacion.pk).update(estatus=4)
        self.assertEqual(
            self._como(self.vendedor).post(self.url + "enviar-revision/", ["x"], format="json").status_code, 400
        )
        for valor in (123, True, ["a"], {"a": 1}):
            with self.subTest(valor=valor):
                resp = self._como(self.vendedor).post(
                    self.url + "enviar-revision/", {"comentario": valor}, format="json"
                )
                self.assertEqual(resp.status_code, 400, resp.content)
        self.cotizacion.refresh_from_db()
        self.assertEqual(self.cotizacion.estatus, 4)
        self.assertEqual(self.cotizacion.comentarios.count(), 0)


class CodigoPostalTelefonoVentasTests(TestCase):
    """EC-570 CL-01/CL-02 en cotización, pedido (PATCH) y editar-mesa-control:
    CP de 5 dígitos (salvo cliente XEXX010101000, también ``cliente_codigo_postal``
    del pedido) y teléfonos sin letras, sin romper PATCH parciales."""

    CP_INVALIDOS = ("ABCDE123", "1234", "123456")
    TELEFONOS = ("telefono_pagos", "telefono_envio", "celular_envio")

    @classmethod
    def setUpTestData(cls):
        # Mismo escenario que ``PedidoMesaControlUpdateTests`` (pedido con cotización
        # y renglón) sin heredar la clase, para no volver a correr sus tests.
        PedidoMesaControlUpdateTests.setUpTestData.__func__(cls)
        cls.extranjero = Cliente.objects.create(
            empresa=cls.empresa, nombre="Foreign Co", razon_social="Foreign Co", rfc="XEXX010101000"
        )
        cls.cotizacion_extranjero = Cotizacion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, cliente=cls.extranjero, moneda=cls.moneda, estatus=1
        )
        cls.pedido_extranjero = Pedido.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, cliente=cls.extranjero, moneda=cls.moneda,
            estatus=3, folio="P-000003", folio_consecutivo=3, persona_pagos="Pagos",
            correo_facturas="p@foreign.test", telefono_pagos="8100000000", forma_pago="03",
            metodo_pago="PUE", uso_cfdi="G03",
        )

    _payload = PedidoMesaControlUpdateTests._payload

    def setUp(self):
        self.api = APIClient()
        self.api.force_authenticate(self.admin_mesa)
        self.cotizacion_borrador = Cotizacion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente, moneda=self.moneda, estatus=1
        )

    def _patch(self, url, **datos):
        return self.api.patch(url, datos, format="json")

    def _cotizacion(self, cotizacion=None):
        return f"{COTIZACIONES_URL}{(cotizacion or self.cotizacion_borrador).pk}/"

    def _pedido(self, pedido=None):
        return f"{PEDIDOS_URL}{(pedido or self.pedido).pk}/"

    def test_cotizacion_cp(self):
        for cp in self.CP_INVALIDOS:
            with self.subTest(cp=cp):
                resp = self._patch(self._cotizacion(), codigo_postal=cp)
                self.assertEqual(resp.status_code, 400)
                self.assertIn("codigo_postal", resp.data)
        self.assertEqual(self._patch(self._cotizacion(), codigo_postal="01234").status_code, 200)
        self.cotizacion_borrador.refresh_from_db()
        self.assertEqual(self.cotizacion_borrador.codigo_postal, "01234")
        # Cliente extranjero: por el de la cotización o por el que se manda.
        self.assertEqual(self._patch(self._cotizacion(self.cotizacion_extranjero), codigo_postal="ABCDE123").status_code, 200)
        resp = self._patch(self._cotizacion(), cliente=self.extranjero.pk, codigo_postal="ABCDE123")
        self.assertEqual(resp.status_code, 200, resp.data)

    def test_cotizacion_telefonos(self):
        resp = self._patch(self._cotizacion(), **{campo: "+52 (81) 1234-5678" for campo in self.TELEFONOS})
        self.assertEqual(resp.status_code, 200, resp.data)
        resp = self._patch(self._cotizacion(), **{campo: "ABC DOS TELEFONOS" for campo in self.TELEFONOS})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(set(resp.data), set(self.TELEFONOS))
        self.assertEqual(self._patch(self._cotizacion(), telefono_pagos="", telefono_envio=None).status_code, 200)
        # Sin dígitos, o más largo que la columna (20): 400 de campo.
        resp = self._patch(self._cotizacion(), telefono_pagos="---", telefono_envio="+52 (81) 1234-5678 990")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(set(resp.data), {"telefono_pagos", "telefono_envio"})
        resp = self._patch(self._pedido(), telefono_pagos="()", celular_envio="+52 (81) 1234-5678 990")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(set(resp.data), {"telefono_pagos", "celular_envio"})

    def _onboarding_edicion(self, cotizacion, codigo_postal):
        # Payload sin ``cliente``: la cotización conserva el que ya tiene.
        return self.api.post(
            COTIZACION_ONBOARDING_URL,
            {
                "cotizacion_id": cotizacion.pk,
                "cotizacion": {"sucursal": self.sucursal.pk, "moneda": self.moneda.pk, "codigo_postal": codigo_postal},
                "detalle": [],
            },
            format="json",
        )

    def test_onboarding_editando_usa_el_cliente_guardado_para_la_excepcion(self):
        resp = self._onboarding_edicion(self.cotizacion_extranjero, "SW1A 1AA")
        self.assertEqual(resp.status_code, 201, resp.data)
        self.cotizacion_extranjero.refresh_from_db()
        self.assertEqual(
            (self.cotizacion_extranjero.cliente_id, self.cotizacion_extranjero.codigo_postal),
            (self.extranjero.pk, "SW1A 1AA"),
        )
        resp = self._onboarding_edicion(self.cotizacion_borrador, "SW1A 1AA")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("codigo_postal", resp.data["cotizacion"])

    def test_onboarding_no_toma_el_cliente_de_una_cotizacion_de_otra_empresa(self):
        ajena = Cotizacion.objects.create(
            empresa=self.empresa_b, sucursal=self.sucursal_b, moneda=self.moneda, estatus=1,
            cliente=Cliente.objects.create(empresa=self.empresa_b, nombre="Ext B", rfc="XEXX010101000"),
        )
        resp = self._onboarding_edicion(ajena, "SW1A 1AA")
        # Se rechaza por acceso antes de validar el CP (EC-571): la cotización
        # ajena no aporta su cliente ni filtra nada por la validación.
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(set(resp.data), {"cotizacion_id"})

    def test_cotizacion_patch_parcial_con_valores_heredados_invalidos(self):
        Cotizacion.objects.filter(pk=self.cotizacion_borrador.pk).update(
            codigo_postal="3400", telefono_pagos="sadfsd", celular_envio="sadfsd"
        )
        self.assertEqual(self._patch(self._cotizacion(), observaciones="Sin tocar CP").status_code, 200)

    def test_onboarding_valida_la_cotizacion_anidada(self):
        resp = self.api.post(
            COTIZACION_ONBOARDING_URL,
            {
                "cotizacion": {
                    "sucursal": self.sucursal.pk, "cliente": self.cliente.pk, "moneda": self.moneda.pk,
                    "codigo_postal": "ABCDE123", "telefono_envio": "ABC",
                },
                "detalle": [],
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("telefono_envio", resp.data["cotizacion"])
        self.assertFalse(Cotizacion.objects.filter(codigo_postal="ABCDE123").exists())

    def _onboarding_alta(self, **cotizacion):
        return self.api.post(
            COTIZACION_ONBOARDING_URL,
            {"cotizacion": {"sucursal": self.sucursal.pk, "moneda": self.moneda.pk, **cotizacion}, "detalle": []},
            format="json",
        )

    def test_1816_onboarding_alta_valida_el_cp_con_la_regla_de_clientes(self):
        """El alta por onboarding (la del front) rechaza el CP inválido aunque no haya
        otro error: 400 dentro de ``cotizacion`` y nada guardado. Sin cliente, la regla
        por defecto; con cliente extranjero, el CP de su país, como en clientes."""
        mensaje = {"cotizacion": {"codigo_postal": ["El código postal debe tener exactamente 5 dígitos."]}}
        antes = Cotizacion.objects.count()
        for cp in (*self.CP_INVALIDOS, "3400", "ABBBABB"):
            with self.subTest(cp=cp):
                resp = self._onboarding_alta(cliente=self.cliente.pk, codigo_postal=cp)
                self.assertEqual((resp.status_code, resp.data), (400, mensaje))
        self.assertEqual(self._onboarding_alta(codigo_postal="3400").data, mensaje)
        self.assertEqual(Cotizacion.objects.count(), antes)
        for cliente, cp in ((self.extranjero, "SW1A 1AA"), (self.cliente, "01234"), (None, "64000")):
            with self.subTest(cliente=cliente, cp=cp):
                resp = self._onboarding_alta(cliente=getattr(cliente, "pk", None), codigo_postal=cp)
                self.assertEqual(resp.status_code, 201, resp.data)
                self.assertEqual(Cotizacion.objects.get(pk=resp.data["cotizacion"]["id"]).codigo_postal, cp)

    def test_1816_cp_vacio_se_guarda_como_null(self):
        """``""`` (lo que manda el front sin CP) o solo espacios se guarda como null en el
        alta y la edición por onboarding, el ``POST`` y el ``PATCH``, también con cliente
        extranjero."""
        resp = self._onboarding_alta(cliente=self.cliente.pk, codigo_postal="")
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertIsNone(resp.data["cotizacion"]["codigo_postal"])
        creada = Cotizacion.objects.get(pk=resp.data["cotizacion"]["id"])
        self.assertIsNone(creada.codigo_postal)
        Cotizacion.objects.filter(pk=creada.pk).update(codigo_postal="64000")
        self.assertEqual(self._onboarding_edicion(creada, "   ").status_code, 201)
        creada.refresh_from_db()
        self.assertIsNone(creada.codigo_postal)
        for cotizacion in (self.cotizacion_borrador, self.cotizacion_extranjero):
            with self.subTest(cotizacion=cotizacion.pk):
                Cotizacion.objects.filter(pk=cotizacion.pk).update(codigo_postal="64000")
                resp = self._patch(self._cotizacion(cotizacion), codigo_postal="")
                self.assertEqual(resp.status_code, 200, resp.data)
                self.assertIsNone(resp.data["codigo_postal"])
                cotizacion.refresh_from_db()
                self.assertIsNone(cotizacion.codigo_postal)
        resp = self.api.post(
            COTIZACIONES_URL, {"sucursal": self.sucursal.pk, "cliente": self.cliente.pk, "codigo_postal": ""},
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertIsNone(Cotizacion.objects.get(pk=resp.data["id"]).codigo_postal)

    def test_1816_sin_cp_en_el_body_no_toca_el_guardado(self):
        """No se limpian datos: el ``PATCH`` y la edición por onboarding sin
        ``codigo_postal`` dejan el ``""`` o el valor viejo como están."""
        for viejo in ("", "3400"):
            with self.subTest(viejo=viejo):
                Cotizacion.objects.filter(pk=self.cotizacion_borrador.pk).update(codigo_postal=viejo)
                self.assertEqual(self._patch(self._cotizacion(), observaciones="Sin CP").status_code, 200)
                resp = self.api.post(
                    COTIZACION_ONBOARDING_URL,
                    {"cotizacion_id": self.cotizacion_borrador.pk, "cotizacion": {"observaciones": "Sin CP"}, "detalle": []},
                    format="json",
                )
                self.assertEqual(resp.status_code, 201, resp.data)
                self.cotizacion_borrador.refresh_from_db()
                self.assertEqual(self.cotizacion_borrador.codigo_postal, viejo)

    def test_pedido_cp_de_envio_y_fiscal(self):
        for campo in ("codigo_postal", "cliente_codigo_postal"):
            for cp in self.CP_INVALIDOS:
                with self.subTest(campo=campo, cp=cp):
                    resp = self._patch(self._pedido(), **{campo: cp})
                    self.assertEqual(resp.status_code, 400)
                    self.assertIn(campo, resp.data)
        resp = self._patch(self._pedido(), codigo_postal="01234", cliente_codigo_postal="06600")
        self.assertEqual(resp.status_code, 200, resp.data)
        self.pedido.refresh_from_db()
        self.assertEqual((self.pedido.codigo_postal, self.pedido.cliente_codigo_postal), ("01234", "06600"))
        resp = self._patch(self._pedido(self.pedido_extranjero), codigo_postal="ABCDE123", cliente_codigo_postal="SW1A")
        self.assertEqual(resp.status_code, 200, resp.data)

    def test_pedido_telefonos_y_patch_parcial(self):
        resp = self._patch(self._pedido(), **{campo: "81-1234-567x" for campo in self.TELEFONOS})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(set(resp.data), set(self.TELEFONOS))
        Pedido.objects.filter(pk=self.pedido.pk).update(
            codigo_postal="3400", cliente_codigo_postal="ABBBABB", telefono_pagos="ABC DOS TELEFONOS"
        )
        self.assertEqual(self._patch(self._pedido(), observaciones="Sin tocar CP").status_code, 200)

    def test_editar_mesa_control_valida_cp_y_telefonos(self):
        url = pedido_editar_mesa_control_url(self.pedido.pk)
        payload = self._payload()
        payload["pedido"].update(codigo_postal="ABCDE123", cliente_codigo_postal="1234", celular_envio="sadfsd")
        resp = self.api.post(url, payload, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(set(resp.data["pedido"]), {"celular_envio"})
        payload["pedido"]["celular_envio"] = "8333333333"
        resp = self.api.post(url, payload, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(set(resp.data["pedido"]), {"codigo_postal", "cliente_codigo_postal"})
        # Con cliente extranjero la misma captura pasa.
        payload["pedido"]["cliente"] = self.extranjero.pk
        resp = self.api.post(url, payload, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        self.pedido.refresh_from_db()
        self.assertEqual(self.pedido.cliente_codigo_postal, "1234")

    def test_1816_cp_vacio_del_pedido_se_guarda_como_null_y_la_cotizacion_tambien(self):
        """El ``""`` del pedido (``PATCH`` y editar-mesa-control, que manda ``""`` cuando el
        CP está vacío) se guarda como null, así que la copia a la cotización tampoco deja
        ``""``. Sin ``codigo_postal`` en el body, lo guardado no se toca."""
        Pedido.objects.filter(pk=self.pedido.pk).update(codigo_postal="64000")
        resp = self._patch(self._pedido(), codigo_postal="")
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertIsNone(resp.data["codigo_postal"])
        self.pedido.refresh_from_db()
        self.assertIsNone(self.pedido.codigo_postal)

        Pedido.objects.filter(pk=self.pedido.pk).update(codigo_postal="64000")
        Cotizacion.objects.filter(pk=self.cotizacion.pk).update(codigo_postal="64000")
        payload = self._payload()
        payload["pedido"]["codigo_postal"] = "   "
        resp = self.api.post(pedido_editar_mesa_control_url(self.pedido.pk), payload, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        self.pedido.refresh_from_db()
        self.cotizacion.refresh_from_db()
        self.assertEqual((self.pedido.codigo_postal, self.cotizacion.codigo_postal), (None, None))

        Pedido.objects.filter(pk=self.pedido.pk).update(codigo_postal="")
        self.assertEqual(self._patch(self._pedido(), observaciones="Sin CP").status_code, 200)
        self.pedido.refresh_from_db()
        self.assertEqual(self.pedido.codigo_postal, "")


class MontosCotizacionPedidoTests(TestCase):
    """EC-571 CO-03/CO-07: anticipo, flete y seguros >= 0 y anticipo <= gran_total
    en cotización (PATCH y onboarding), pedido (PATCH) y editar-mesa-control."""

    NEGATIVO = "Debe ser mayor o igual a 0"
    MAYOR = "El anticipo no puede ser mayor al total"

    @classmethod
    def setUpTestData(cls):
        # Escenario de ``PedidoMesaControlUpdateTests`` sin heredar sus tests.
        PedidoMesaControlUpdateTests.setUpTestData.__func__(cls)

    _payload = PedidoMesaControlUpdateTests._payload

    def setUp(self):
        self.api = APIClient()
        self.api.force_authenticate(self.admin_mesa)
        self.borrador = Cotizacion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente, moneda=self.moneda,
            estatus=1, vendedor=self.admin_mesa, gran_total="116.00",
        )

    def _patch(self, url, **datos):
        return self.api.patch(url, datos, format="json")

    def _url_cot(self):
        return f"{COTIZACIONES_URL}{self.borrador.pk}/"

    def _url_ped(self):
        return f"{PEDIDOS_URL}{self.pedido.pk}/"

    def test_negativos_rechazados_en_cada_serializer(self):
        negativos = {"anticipo": "-1.00", "flete": "-0.01", "seguros": "-5"}
        for url in (self._url_cot(), self._url_ped()):
            with self.subTest(url=url):
                resp = self._patch(url, **negativos)
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(
                    {k: [str(m) for m in v] for k, v in resp.data.items()},
                    {campo: [self.NEGATIVO] for campo in negativos},
                )
        payload = self._payload()
        payload["pedido"].update(flete="-1.00", seguros="-1.00")
        resp = self.api.post(pedido_editar_mesa_control_url(self.pedido.pk), payload, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(set(resp.data["pedido"]), {"flete", "seguros"})
        self.assertEqual(str(resp.data["pedido"]["flete"][0]), self.NEGATIVO)
        # Cero sigue permitido.
        self.assertEqual(self._patch(self._url_cot(), anticipo="0", flete="0", seguros="0").status_code, 200)

    OTROS_CARGOS = ("ieps", "envio", "programa_bordados", "bordado_pantalones_extras", "serigrafia", "reflejante")

    def test_otros_cargos_negativos_rechazados_en_la_cotizacion(self):
        """#1838: entran a la base del IVA como ``flete`` y ``seguros``; uno negativo
        descontaría sin el tope de ``descuento_global``. En el pedido también (#1832)."""
        antes = Cotizacion.objects.filter(pk=self.borrador.pk).values(*self.OTROS_CARGOS, "gran_total").get()
        resp = self._patch(self._url_cot(), **dict.fromkeys(self.OTROS_CARGOS, "-0.01"))
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(
            {k: [str(m) for m in v] for k, v in resp.data.items()},
            {campo: [self.NEGATIVO] for campo in self.OTROS_CARGOS},
        )
        self.assertEqual(
            Cotizacion.objects.filter(pk=self.borrador.pk).values(*self.OTROS_CARGOS, "gran_total").get(), antes,
        )
        self.assertEqual(self._patch(self._url_cot(), **dict.fromkeys(self.OTROS_CARGOS, "0")).status_code, 200)
        resp = self._patch(self._url_ped(), envio="-1.00")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual({k: [str(m) for m in v] for k, v in resp.data.items()}, {"envio": [self.NEGATIVO]})

    def test_anticipo_contra_el_total_recalculado_del_pedido(self):
        # #1832: como en la cotización, ni el ``gran_total`` del payload ni el guardado (116)
        # cuentan: el anticipo se compara contra el que recalcula el servidor, aquí 2 × 95
        # más el servicio de 20 = 210 × 1.16 = 243.60 (``TotalesPedidoDesdeRenglonesTests``).
        recalcular_pedido(self.pedido)  # el escenario guarda los renglones en 0
        url = self._url_ped()
        resp = self._patch(url, anticipo="243.61", gran_total="999.00")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual([str(m) for m in resp.data["anticipo"]], [self.MAYOR])
        self.assertEqual(self._patch(url, anticipo="243.60", gran_total="100.00").status_code, 200)
        # El ``gran_total`` del payload no baja el total: se ignora.
        resp = self._patch(url, gran_total="50.00")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.data["gran_total"], "243.60")

    def test_editar_mesa_control_compara_contra_el_total_recalculado(self):
        # #1832: ni el ``gran_total`` del payload (290) ni el guardado (116): el que sale de
        # los renglones y cargos del payload, 3 × 125 + servicio 100 + flete 12 + seguros 3
        # + envío 15 + serigrafía 10 + reflejante 5 = 520 × 1.16 = 603.20.
        url = pedido_editar_mesa_control_url(self.pedido.pk)
        payload = self._payload()
        payload["pedido"]["anticipo"] = "603.21"
        resp = self.api.post(url, payload, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual([str(m) for m in resp.data["pedido"]["anticipo"]], [self.MAYOR])
        payload["pedido"].pop("gran_total")
        payload["pedido"]["anticipo"] = "300.00"  # más que el payload y que lo guardado
        resp = self.api.post(url, payload, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.data["pedido"]["gran_total"], "603.20")

    def test_onboarding_compara_contra_la_cotizacion_que_edita(self):
        def onboarding(cotizacion, cotizacion_id=None):
            payload = {"cotizacion": {"sucursal": self.sucursal.pk, **cotizacion}, "detalle": []}
            if cotizacion_id:
                payload["cotizacion_id"] = cotizacion_id
            return self.api.post(COTIZACION_ONBOARDING_URL, payload, format="json")

        # Alta sin gran_total: se compara contra el default (0).
        resp = onboarding({"cliente": self.cliente.pk, "moneda": self.moneda.pk, "anticipo": "10.00"})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("anticipo", resp.data["cotizacion"])
        # Edición: contra el total que recalcula el servidor (sin renglones, 0), no
        # contra el guardado (116) ni contra el que mande el cliente (EC-1084).
        resp = onboarding({"anticipo": "100.00", "gran_total": "500.00"}, cotizacion_id=self.borrador.pk)
        self.assertEqual(resp.status_code, 400)
        self.assertIn("anticipo", resp.data["cotizacion"])
        resp = onboarding({"anticipo": "0.00"}, cotizacion_id=self.borrador.pk)
        self.assertEqual(resp.status_code, 201, resp.data)

    def test_patch_parcial_con_anticipo_heredado_invalido(self):
        Cotizacion.objects.filter(pk=self.borrador.pk).update(anticipo="999999.00")
        Pedido.objects.filter(pk=self.pedido.pk).update(anticipo="999999.00", flete="-1.00")
        self.assertEqual(self._patch(self._url_cot(), observaciones="Sin montos").status_code, 200)
        self.assertEqual(self._patch(self._url_ped(), observaciones="Sin montos").status_code, 200)
        self.assertEqual(Cotizacion.objects.get(pk=self.borrador.pk).anticipo, Decimal("999999.00"))
        # Si el payload trae el anticipo, error de campo normal.
        resp = self._patch(self._url_ped(), anticipo="999999.00")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("anticipo", resp.data)

    def test_cotizacion_con_anticipo_heredado_y_montos_en_el_payload(self):
        """EC-1084: si el PATCH o el onboarding traen algún monto del total (o el
        anticipo), el anticipo guardado se compara contra el total recalculado (aquí 0,
        sin renglones) y no se guarda nada."""
        Cotizacion.objects.filter(pk=self.borrador.pk).update(anticipo="999999.00")
        antes = Cotizacion.objects.filter(pk=self.borrador.pk).values().get()
        for datos in ({"flete": "1.00"}, {"iva": 0}, {"descuento_global": "0.00"}, {"ieps": "0.00"}):
            with self.subTest(**datos):
                resp = self._patch(self._url_cot(), observaciones="Con montos", **datos)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual([str(m) for m in resp.data["anticipo"]], [self.MAYOR])
                self.assertEqual(Cotizacion.objects.filter(pk=self.borrador.pk).values().get(), antes)
        # El onboarding siempre trae renglones (``detalle`` es obligatorio): siempre revisa.
        resp = self.api.post(
            COTIZACION_ONBOARDING_URL,
            {"cotizacion_id": self.borrador.pk, "cotizacion": {"sucursal": self.sucursal.pk}, "detalle": []},
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual([str(m) for m in resp.data["cotizacion"]["anticipo"]], [self.MAYOR])
        self.assertEqual(Cotizacion.objects.filter(pk=self.borrador.pk).values().get(), antes)

    def test_alta_de_cotizacion_revisa_el_anticipo_contra_el_total_recalculado(self):
        datos = {"sucursal": self.sucursal.pk, "cliente": self.cliente.pk, "moneda": self.moneda.pk,
                 "anticipo": "10.00", "gran_total": "500.00"}
        antes = Cotizacion.objects.count()
        resp = self.api.post(COTIZACIONES_URL, datos, format="json")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual([str(m) for m in resp.data["anticipo"]], [self.MAYOR])
        self.assertEqual(Cotizacion.objects.count(), antes)

    def test_usuarios_sin_contabilidad_siguen_igual(self):
        """#537: quien no ve contabilidad no recibe errores por montos que no manda,
        y mandar un monto válido sigue siendo 403."""
        Pedido.objects.filter(pk=self.pedido.pk).update(anticipo="999999.00")
        api = APIClient()
        api.force_authenticate(self.usuario_sin_permiso)
        self.assertEqual(api.patch(self._url_ped(), {"observaciones": "x"}, format="json").status_code, 200)
        self.assertEqual(api.patch(self._url_ped(), {"anticipo": "10.00"}, format="json").status_code, 403)

    def test_sin_contabilidad_es_403_con_cualquier_valor(self):
        """El 403 de #537 va antes de validar: valores válidos o inválidos dan la
        misma respuesta y no dejan deducir el gran_total oculto."""
        api = APIClient()
        api.force_authenticate(self.usuario_sin_permiso)
        respuestas = [
            api.patch(self._url_ped(), datos, format="json")
            for datos in ({"anticipo": "1.00"}, {"anticipo": "999999.00"}, {"anticipo": "-1"},
                          {"gran_total": "0.01"}, {"anticipo": "1.00", "telefono_envio": "ABC"})
        ]
        self.assertEqual({r.status_code for r in respuestas}, {403})
        self.assertEqual(respuestas[0].content, respuestas[1].content)
        self.assertEqual(respuestas[0].content, respuestas[2].content)
        # Un pedido de otra empresa sigue siendo 404, no 403.
        ajeno = APIClient()
        ajeno.force_authenticate(Usuario.objects.create(username="vend-b", email="vend-b@globex.test", empresa=self.empresa_b))
        self.assertEqual(ajeno.patch(self._url_ped(), {"anticipo": "1.00"}, format="json").status_code, 404)

    def test_onboarding_revisa_el_acceso_antes_que_los_montos(self):
        """Un vendedor no admin con la cotización de otro: "No tienes acceso" antes
        de validar el anticipo contra el total ajeno."""
        api = APIClient()
        api.force_authenticate(self.usuario_sin_permiso)
        for anticipo in ("1.00", "200.00"):  # el segundo excede el total guardado (116)
            with self.subTest(anticipo=anticipo):
                resp = api.post(
                    COTIZACION_ONBOARDING_URL,
                    {"cotizacion_id": self.borrador.pk,
                     "cotizacion": {"sucursal": self.sucursal.pk, "anticipo": anticipo}, "detalle": []},
                    format="json",
                )
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(set(resp.data), {"cotizacion_id"})
                self.assertEqual(str(resp.data["cotizacion_id"]), "No tienes acceso a esta cotización.")

    def test_respuestas_de_edicion_filtran_contabilidad(self):
        sin_conta = APIClient()
        sin_conta.force_authenticate(self.usuario_sin_permiso)
        resp = sin_conta.patch(self._url_ped(), {"observaciones": "x"}, format="json")
        self.assertEqual(resp.status_code, 200)
        for campo in ("importe_iva", "gran_total", "anticipo", "forma_pago"):
            self.assertNotIn(campo, resp.data)
        resp = self._patch(self._url_ped(), observaciones="y")
        self.assertEqual(resp.status_code, 200)
        for campo in ("importe_iva", "gran_total", "anticipo", "forma_pago"):
            self.assertIn(campo, resp.data)

    def test_reglas_de_montos_en_una_sola_funcion(self):
        from ventas.api.serializers import errores_montos

        valores = {"anticipo": Decimal("500"), "flete": Decimal("-1"), "seguros": Decimal("0"), "gran_total": Decimal("100")}
        self.assertEqual(
            errores_montos(valores),
            {"flete": [MontosCotizacionPedidoTests.NEGATIVO], "anticipo": [MontosCotizacionPedidoTests.MAYOR]},
        )
        # Solo los campos que vienen: sin anticipo ni gran_total no se compara el total.
        self.assertEqual(errores_montos(valores, {"seguros"}), {})
        self.assertEqual(set(errores_montos(valores, {"gran_total"})), {"anticipo"})
        # Un anticipo negativo no se reporta además como mayor al total.
        self.assertEqual(errores_montos({**valores, "anticipo": Decimal("-5")}, {"anticipo"}),
                         {"anticipo": [MontosCotizacionPedidoTests.NEGATIVO]})
        # EC-1084: el descuento sólo se revisa si viene; el tope, sólo con ``subtotal``.
        descuento = {"descuento_global": Decimal("150"), "gran_total": Decimal("100")}
        self.assertEqual(errores_montos(descuento, {"descuento_global"}), {})
        self.assertEqual(errores_montos({**descuento, "subtotal": Decimal("149.99")}, {"descuento_global"}),
                         {"descuento_global": ["El descuento global no puede ser mayor al subtotal"]})
        self.assertEqual(errores_montos({**descuento, "subtotal": Decimal("150")}, {"descuento_global"}), {})
        self.assertEqual(errores_montos({"descuento_global": Decimal("-1"), "subtotal": Decimal("0")},
                                        {"descuento_global"}),
                         {"descuento_global": [MontosCotizacionPedidoTests.NEGATIVO]})
        self.assertEqual(errores_montos({**descuento, "subtotal": Decimal("1")}), {})  # no viene: no se revisa


class TotalesCotizacionDesdeRenglonesTests(TestCase):
    """Hotfix go-live (2D): ``subtotal`` y ``gran_total`` de la cotización los calcula el
    servidor en el alta y la edición (onboarding y PATCH); los del cliente se ignoran.
    ``gran_total`` = (Σ renglones − descuento + Σ servicios extra + flete + seguros + otros
    cargos) × (1 + IVA)."""

    N_PRODUCTOS = 2
    N_TALLAS = 2

    @classmethod
    def setUpTestData(cls):
        CotizacionOnboardingRendimientoTests.setUpTestData.__func__(cls)

    def setUp(self):
        self.api = APIClient()
        self.api.force_authenticate(self.usuario)

    def _onboarding(self, cantidad=3, cotizacion_id=None, **cotizacion):
        """2 productos × 2 tallas × ``cantidad`` piezas a 10.00, más un servicio extra
        de 5.00 × 2."""
        payload = {
            "cotizacion": {"cliente": self.cliente.pk, "subtotal": "999.00", "gran_total": "1.00", **cotizacion},
            "detalle": [
                {
                    "producto": p.pk, "color": self.color.pk, "direccion_envio_cliente": self.direccion.pk,
                    "precio_unitario": "10.00",
                    "tallas": [{"talla": t.pk, "cantidad": cantidad} for t in self.tallas],
                }
                for p in self.productos
            ],
            "servicios_extras": [{"nombre": "Bordado", "monto": "5.00", "cantidad": 2}],
        }
        if cotizacion_id:
            payload["cotizacion_id"] = cotizacion_id
        resp = self.api.post(COTIZACION_ONBOARDING_URL, payload, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        return resp.json()["cotizacion"]

    def _guardado(self, cotizacion_id):
        return tuple(str(v) for v in Cotizacion.objects.filter(pk=cotizacion_id).values_list(
            "subtotal", "gran_total").get())

    def test_alta_y_edicion_por_onboarding_ignoran_los_importes_del_cliente(self):
        # Renglones 2 × 2 × 3 × 10 = 120; + servicio 10 + flete 7 + seguros 3 = 140; × 1.16.
        cotizacion = self._onboarding(flete="7.00", seguros="3.00")
        self.assertEqual((cotizacion["subtotal"], cotizacion["gran_total"]), ("120.00", "162.40"))
        self.assertEqual(self._guardado(cotizacion["id"]), ("120.00", "162.40"))
        self.assertEqual(cotizacion["importe_iva"], "22.40")
        # Edición con 5 piezas por talla: 200 + 10 + 7 + 3 = 220 × 1.16.
        editada = self._onboarding(cantidad=5, cotizacion_id=cotizacion["id"], flete="7.00", seguros="3.00")
        self.assertEqual((editada["subtotal"], editada["gran_total"]), ("200.00", "255.20"))
        self.assertEqual(self._guardado(cotizacion["id"]), ("200.00", "255.20"))

    def test_patch_recalcula_con_iva_cero_y_con_los_cargos(self):
        cotizacion = self._onboarding()
        url = f"{COTIZACIONES_URL}{cotizacion['id']}/"
        resp = self.api.patch(url, {"subtotal": "5.00", "gran_total": "5.00", "flete": "17.00"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        # 120 + 10 + 17 = 147 × 1.16.
        self.assertEqual((resp.json()["subtotal"], resp.json()["gran_total"]), ("120.00", "170.52"))
        resp = self.api.patch(url, {"iva": 0, "gran_total": "1.00"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual((resp.json()["subtotal"], resp.json()["gran_total"]), ("120.00", "147.00"))
        self.assertEqual(self._guardado(cotizacion["id"]), ("120.00", "147.00"))

    DESCUENTO_MAYOR = "El descuento global no puede ser mayor al subtotal"

    OTROS_CARGOS = ("ieps", "envio", "programa_bordados", "bordado_pantalones_extras", "serigrafia", "reflejante")

    def test_otros_cargos_entran_a_la_base_del_iva(self):
        """#1838: IEPS y los cargos viejos del encabezado suman a la base antes del IVA,
        como ``flete`` y ``seguros``; con ellos el ``gran_total`` del cliente también se
        ignora (antes se conservaba)."""
        # 120 − 10 + servicio 10 + flete 7 + seguros 3 + (1 + 2 + 3 + 4 + 5 + 6) = 151 × 1.16.
        cotizacion = self._onboarding(
            flete="7.00", seguros="3.00", descuento_global="10.00", ieps="1.00", envio="2.00",
            programa_bordados="3.00", bordado_pantalones_extras="4.00", serigrafia="5.00", reflejante="6.00",
        )
        self.assertEqual((cotizacion["subtotal"], cotizacion["gran_total"]), ("120.00", "175.16"))
        self.assertEqual(self._guardado(cotizacion["id"]), ("120.00", "175.16"))
        self.assertEqual(self._desglose(cotizacion["id"]), (Decimal("151.00"), Decimal("24.16"), Decimal("175.16")))
        # Cada uno por separado, por PATCH: 120 − 10 + 10 + 7 + 3 + 10 = 140 × 1.16.
        url = f"{COTIZACIONES_URL}{cotizacion['id']}/"
        for campo in self.OTROS_CARGOS:
            with self.subTest(campo=campo):
                datos = {**dict.fromkeys(self.OTROS_CARGOS, "0.00"), campo: "10.00", "gran_total": "500.00"}
                resp = self.api.patch(url, datos, format="json")
                self.assertEqual(resp.status_code, 200, resp.content)
                self.assertEqual((resp.json()["subtotal"], resp.json()["gran_total"]), ("120.00", "162.40"))
                self.assertEqual(self._guardado(cotizacion["id"]), ("120.00", "162.40"))
        # Todos en 0: la cuenta de siempre (120 − 10 + 10 + 7 + 3 = 130 × 1.16).
        resp = self.api.patch(url, dict.fromkeys(self.OTROS_CARGOS, "0.00"), format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual((resp.json()["subtotal"], resp.json()["gran_total"]), ("120.00", "150.80"))

    def test_otros_cargos_redondean_medio_centavo_hacia_arriba(self):
        # 120 − 30 + servicio 10 + envío 0.15 = 100.15; × 1.10 = 110.165 → 110.17 (al par, 110.16).
        cotizacion = self._onboarding(descuento_global="30.00", envio="0.15", iva=10)
        self.assertEqual(cotizacion["gran_total"], "110.17")
        self.assertEqual(self._desglose(cotizacion["id"]), (Decimal("100.15"), Decimal("10.02"), Decimal("110.17")))

    def test_anticipo_contra_el_total_con_otros_cargos(self):
        """Con un cargo, el anticipo se compara contra el total recalculado, no contra el del
        cliente: 120 + servicio 10 + serigrafía 10 = 140 × 1.16 = 162.40."""
        cotizacion = self._onboarding()
        url = f"{COTIZACIONES_URL}{cotizacion['id']}/"
        campos = ("anticipo", "serigrafia", "subtotal", "gran_total")
        antes = Cotizacion.objects.filter(pk=cotizacion["id"]).values(*campos).get()
        resp = self.api.patch(url, {"serigrafia": "10.00", "anticipo": "162.41", "gran_total": "500.00"}, format="json")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual([str(m) for m in resp.data["anticipo"]], [MontosCotizacionPedidoTests.MAYOR])
        self.assertEqual(Cotizacion.objects.filter(pk=cotizacion["id"]).values(*campos).get(), antes)
        resp = self.api.patch(url, {"serigrafia": "10.00", "anticipo": "162.40", "gran_total": "1.00"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual((resp.json()["anticipo"], resp.json()["gran_total"]), ("162.40", "162.40"))

    def test_anticipo_contra_el_total_recalculado(self):
        """El anticipo se compara contra el ``gran_total`` del servidor, no contra el del
        cliente: 120 − 60 + servicio 10 = 70 × 1.16 = 81.20."""
        cotizacion = self._onboarding()
        url = f"{COTIZACIONES_URL}{cotizacion['id']}/"
        antes = Cotizacion.objects.filter(pk=cotizacion["id"]).values(
            "anticipo", "descuento_global", "subtotal", "gran_total").get()
        resp = self.api.patch(
            url, {"descuento_global": "60.00", "anticipo": "150.00", "gran_total": "200.00"}, format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual([str(m) for m in resp.data["anticipo"]], [MontosCotizacionPedidoTests.MAYOR])
        self.assertEqual(Cotizacion.objects.filter(pk=cotizacion["id"]).values(
            "anticipo", "descuento_global", "subtotal", "gran_total").get(), antes)
        resp = self.api.patch(
            url, {"descuento_global": "60.00", "anticipo": "81.20", "gran_total": "1.00"}, format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual((resp.json()["anticipo"], resp.json()["gran_total"]), ("81.20", "81.20"))

    def _desglose(self, cotizacion_id):
        cuerpo = self.api.get(f"{COTIZACIONES_URL}{cotizacion_id}/").json()
        return Decimal(str(cuerpo["importe_sin_iva"])), Decimal(cuerpo["importe_iva"]), Decimal(cuerpo["gran_total"])

    def test_descuento_global_se_resta_antes_del_iva(self):
        """EC-1084: base = subtotal bruto − descuento + servicios + flete + seguros; el
        subtotal sigue bruto y el ``gran_total`` del cliente se ignora."""
        # 120 − 20 + servicio 10 + flete 7 + seguros 3 = 120 × 1.16.
        cotizacion = self._onboarding(flete="7.00", seguros="3.00", descuento_global="20.00")
        self.assertEqual(
            (cotizacion["subtotal"], cotizacion["descuento_global"], cotizacion["gran_total"]),
            ("120.00", "20.00", "139.20"),
        )
        self.assertEqual(self._guardado(cotizacion["id"]), ("120.00", "139.20"))
        self.assertEqual(cotizacion["importe_iva"], "19.20")
        sin_iva, iva, total = self._desglose(cotizacion["id"])
        self.assertEqual((sin_iva, iva), (Decimal("120.00"), Decimal("19.20")))
        self.assertEqual(sin_iva + iva, total)
        # PATCH: otro descuento y IVA 0. 120 − 35.50 + 10 + 7 + 3 = 104.50.
        resp = self.api.patch(
            f"{COTIZACIONES_URL}{cotizacion['id']}/",
            {"descuento_global": "35.50", "iva": 0, "gran_total": "1.00"}, format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual((resp.json()["subtotal"], resp.json()["gran_total"]), ("120.00", "104.50"))
        self.assertEqual(resp.json()["importe_iva"], "0.00")
        self.assertEqual(self._desglose(cotizacion["id"]), (Decimal("104.50"), Decimal("0.00"), Decimal("104.50")))

    def test_descuento_redondea_medio_centavo_hacia_arriba(self):
        # 120 − 29.85 + 10 = 100.15; × 1.10 = 110.165 → 110.17 (al par sería 110.16).
        cotizacion = self._onboarding(descuento_global="29.85", iva=10)
        self.assertEqual(cotizacion["gran_total"], "110.17")
        sin_iva, iva, total = self._desglose(cotizacion["id"])
        self.assertEqual((sin_iva, iva, total), (Decimal("100.15"), Decimal("10.02"), Decimal("110.17")))

    def test_descuento_igual_al_subtotal_se_acepta(self):
        cotizacion = self._onboarding(descuento_global="120.00")
        # Sólo queda el servicio extra: 10 × 1.16.
        self.assertEqual((cotizacion["subtotal"], cotizacion["gran_total"]), ("120.00", "11.60"))

    def test_patch_rechaza_descuento_negativo_o_mayor_al_subtotal(self):
        cotizacion = self._onboarding(descuento_global="10.00")
        url = f"{COTIZACIONES_URL}{cotizacion['id']}/"
        antes = self._guardado(cotizacion["id"])
        for descuento, mensaje in (("-1.00", MontosCotizacionPedidoTests.NEGATIVO), ("120.01", self.DESCUENTO_MAYOR)):
            with self.subTest(descuento=descuento):
                # El subtotal del cliente no cuenta: el tope es el bruto de los renglones.
                resp = self.api.patch(url, {"descuento_global": descuento, "subtotal": "9999.00"}, format="json")
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual([str(m) for m in resp.data["descuento_global"]], [mensaje])
                self.assertEqual(self._guardado(cotizacion["id"]), antes)
                self.assertEqual(Cotizacion.objects.get(pk=cotizacion["id"]).descuento_global, Decimal("10.00"))

    def test_onboarding_rechaza_descuento_negativo_o_mayor_al_subtotal(self):
        cotizacion = self._onboarding(descuento_global="10.00")
        total_cotizaciones = Cotizacion.objects.count()
        for descuento, mensaje in (("-1.00", MontosCotizacionPedidoTests.NEGATIVO), ("120.01", self.DESCUENTO_MAYOR)):
            for cotizacion_id in (None, cotizacion["id"]):
                with self.subTest(descuento=descuento, edicion=bool(cotizacion_id)):
                    payload = {
                        "cotizacion": {"cliente": self.cliente.pk, "descuento_global": descuento, "subtotal": "9999.00"},
                        "detalle": [
                            {
                                "producto": p.pk, "color": self.color.pk, "direccion_envio_cliente": self.direccion.pk,
                                "precio_unitario": "10.00",
                                "tallas": [{"talla": t.pk, "cantidad": 3} for t in self.tallas],
                            }
                            for p in self.productos
                        ],
                    }
                    if cotizacion_id:
                        payload["cotizacion_id"] = cotizacion_id
                    resp = self.api.post(COTIZACION_ONBOARDING_URL, payload, format="json")
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertEqual(
                        [str(m) for m in resp.data["cotizacion"]["descuento_global"]], [mensaje], resp.content,
                    )
                    self.assertEqual(Cotizacion.objects.count(), total_cotizaciones)
                    self.assertEqual(self._guardado(cotizacion["id"]), ("120.00", "139.20"))

    def test_bajar_renglones_por_debajo_del_descuento_se_rechaza(self):
        """El tope se revisa contra el subtotal recalculado, también cuando lo que cambia
        son los renglones y no el descuento."""
        cotizacion = self._onboarding(descuento_global="100.00")
        payload = {
            "cotizacion_id": cotizacion["id"],
            "cotizacion": {"cliente": self.cliente.pk},
            "detalle": [
                {
                    "producto": p.pk, "color": self.color.pk, "direccion_envio_cliente": self.direccion.pk,
                    "precio_unitario": "10.00", "tallas": [{"talla": t.pk, "cantidad": 1} for t in self.tallas],
                }
                for p in self.productos
            ],
        }
        resp = self.api.post(COTIZACION_ONBOARDING_URL, payload, format="json")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual([str(m) for m in resp.data["cotizacion"]["descuento_global"]], [self.DESCUENTO_MAYOR])
        self.assertEqual(CotizacionDetalleTalla.objects.filter(
            cotizacion_detalle__cotizacion_id=cotizacion["id"], cantidad=3).count(), 4)

    def test_el_recalculo_solo_agrega_su_lectura_y_su_update(self):
        """Contra una base con el recálculo desactivado: el recálculo agrega a lo sumo su
        lectura y su UPDATE, con o sin descuento, en el onboarding y en el PATCH."""
        desactivado = patch("ventas.services.subtotales.recalcular_totales_cotizacion", lambda c, **kw: False)

        def medir(accion, sin_recalculo):
            with CaptureQueriesContext(connection) as ctx:
                if sin_recalculo:
                    with desactivado:
                        accion()
                else:
                    accion()
            return len(ctx)

        def onboarding(**cotizacion):
            return lambda: self._onboarding(**cotizacion)

        def patch_cotizacion(datos):
            url = f"{COTIZACIONES_URL}{self._onboarding()['id']}/"

            def accion():
                resp = self.api.patch(url, datos, format="json")
                self.assertEqual(resp.status_code, 200, resp.content)
            return accion

        medir(onboarding(), sin_recalculo=True)  # calienta cachés
        casos = (
            ("onboarding", lambda: onboarding()),
            ("onboarding con descuento", lambda: onboarding(descuento_global="20.00")),
            ("patch", lambda: patch_cotizacion({"flete": "1.00"})),
            ("patch con descuento", lambda: patch_cotizacion({"descuento_global": "20.00"})),
        )
        for nombre, crear in casos:
            with self.subTest(nombre):
                extra = medir(crear(), sin_recalculo=False) - medir(crear(), sin_recalculo=True)
                self.assertGreaterEqual(extra, 1)  # el recálculo sí corre (y el parche sí lo quita)
                self.assertLessEqual(extra, 2)


class RecompraTotalesTests(TestCase):
    """EC-1084: ``recomprar`` saca el encabezado de la cotización nueva de sus renglones
    (``recalcular_totales_cotizacion``), no de los montos del pedido."""

    N_PRODUCTOS = 2
    N_TALLAS = 2

    @classmethod
    def setUpTestData(cls):
        CotizacionOnboardingRendimientoTests.setUpTestData.__func__(cls)
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="REC", nombre="Recompra")

    def setUp(self):
        self.api = APIClient()
        self.api.force_authenticate(self.usuario)

    def _pedido(self, **montos):
        """2 productos × 2 tallas × 3 piezas a 10.00 (120) y un servicio de 5.00 × 2; los
        importes guardados del pedido no cuadran a propósito."""
        pedido = Pedido.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente, moneda=self.moneda,
            folio=f"P-REC-{Pedido.objects.count()}", estatus=3,
            persona_pagos="Pagos", correo_facturas="pagos@perf.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
            **{"subtotal": "999.00", "gran_total": "1.00", **montos},
        )
        for producto in self.productos:
            detalle = PedidoDetalle.objects.create(
                pedido=pedido, producto=producto, color=self.color, direccion_envio_cliente=self.direccion,
                precio_unitario="10.00", subtotal_linea="0.00",
            )
            for talla in self.tallas:
                PedidoDetalleTalla.objects.create(pedido_detalle=detalle, talla=talla, cantidad=3)
        PedidoServicioExtra.objects.create(pedido=pedido, nombre="Bordado", monto="5.00", cantidad=2)
        return pedido

    def _recomprar(self, pedido):
        return self.api.post(f"{PEDIDOS_URL}{pedido.pk}/recomprar/")

    def test_totales_de_la_cotizacion_nueva_salen_de_sus_renglones(self):
        casos = (
            # 120 + servicio 10 + flete 7 = 137 × 1.16.
            ({"flete": "7.00"}, "158.92", "21.92"),
            # 120 − 20 + 10 + 7 = 117 × 1.16.
            ({"flete": "7.00", "descuento_global": "20.00"}, "135.72", "18.72"),
            # #1838: los otros cargos del pedido también. 120 + 10 + 7 + envío 5 + IEPS 3 = 145 × 1.16.
            ({"flete": "7.00", "envio": "5.00", "ieps": "3.00"}, "168.20", "23.20"),
        )
        for montos, gran_total, importe_iva in casos:
            with self.subTest(**montos):
                resp = self._recomprar(self._pedido(**montos))
                self.assertEqual(resp.status_code, 201, resp.content)
                cotizacion = resp.json()["cotizacion"]
                self.assertEqual(
                    (cotizacion["subtotal"], cotizacion["gran_total"], cotizacion["importe_iva"]),
                    ("120.00", gran_total, importe_iva),
                )
                guardada = Cotizacion.objects.get(pk=cotizacion["id"])
                self.assertEqual(
                    (str(guardada.subtotal), str(guardada.gran_total), str(guardada.descuento_global)),
                    ("120.00", gran_total, montos.get("descuento_global", "0.00")),
                )

    def test_descuento_mayor_al_subtotal_no_crea_nada(self):
        pedido = self._pedido(descuento_global="120.01")
        cotizaciones, detalles = Cotizacion.objects.count(), CotizacionDetalle.objects.count()
        resp = self._recomprar(pedido)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(
            [str(m) for m in resp.data["descuento_global"]], ["El descuento global no puede ser mayor al subtotal"],
        )
        self.assertEqual((Cotizacion.objects.count(), CotizacionDetalle.objects.count()), (cotizaciones, detalles))
        self.assertFalse(CotizacionServicioExtra.objects.filter(cotizacion__recompra=True).exists())

    def test_anticipo_mayor_al_total_recalculado_no_crea_nada(self):
        # 120 + servicio 10 = 130 × 1.16 = 150.80.
        pedido = self._pedido(anticipo="150.81")
        cotizaciones = Cotizacion.objects.count()
        resp = self._recomprar(pedido)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual([str(m) for m in resp.data["anticipo"]], [MontosCotizacionPedidoTests.MAYOR])
        self.assertEqual(Cotizacion.objects.count(), cotizaciones)
        Pedido.objects.filter(pk=pedido.pk).update(anticipo="150.80")
        self.assertEqual(self._recomprar(pedido).status_code, 201)

    def test_descuento_negativo_del_pedido_no_crea_nada(self):
        pedido = self._pedido(descuento_global="-50.00")
        cotizaciones, detalles = Cotizacion.objects.count(), CotizacionDetalle.objects.count()
        resp = self._recomprar(pedido)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual([str(m) for m in resp.data["descuento_global"]], [MontosCotizacionPedidoTests.NEGATIVO])
        self.assertEqual((Cotizacion.objects.count(), CotizacionDetalle.objects.count()), (cotizaciones, detalles))

    def test_el_recalculo_solo_agrega_su_lectura_y_su_update(self):
        def consultas(sin_recalculo):
            pedido = self._pedido(descuento_global="20.00")
            with CaptureQueriesContext(connection) as ctx:
                if sin_recalculo:
                    with patch("ventas.services.subtotales.recalcular_totales_cotizacion", lambda c, **kw: False):
                        resp = self._recomprar(pedido)
                else:
                    resp = self._recomprar(pedido)
            self.assertEqual(resp.status_code, 201, resp.content)
            return len(ctx)

        consultas(sin_recalculo=True)  # calienta la caché del orden de tallas (EC-1080)
        self.assertEqual(consultas(sin_recalculo=False) - consultas(sin_recalculo=True), 2)


class TotalesPedidoDesdeRenglonesTests(TestCase):
    """#1832: el encabezado del pedido (``subtotal``, ``gran_total``) lo calcula el servidor
    con la regla de la cotización (``recalcular_totales_pedido``) en cada camino que lo
    escribe: alta y PATCH de ``/pedidos/``, ``editar-mesa-control``, ``autorizar`` y
    ``aceptar-cambios`` de la cotización y los renglones sueltos (``/pedido-detalle/``,
    ``/pedido-detalle-talla/``). El ``subtotal`` y el ``gran_total`` del cliente se ignoran."""

    N_PRODUCTOS = 2
    N_TALLAS = 2
    MAYOR = MontosCotizacionPedidoTests.MAYOR
    NEGATIVO = MontosCotizacionPedidoTests.NEGATIVO
    DESCUENTO_MAYOR = "El descuento global no puede ser mayor al subtotal"

    @classmethod
    def setUpTestData(cls):
        RecompraTotalesTests.setUpTestData.__func__(cls)
        SerieFolio.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, tipo_documento="PEDIDO", serie="P")

    def setUp(self):
        self.api = APIClient()
        self.api.force_authenticate(self.usuario)

    def _pedido(self, **montos):
        """El de ``RecompraTotalesTests`` (renglones 120, servicio 5 × 2, encabezado guardado
        999/1) con sus importes por renglón al día, como los deja cada guardado (#1121)."""
        pedido = RecompraTotalesTests._pedido(self, **montos)
        recalcular_pedido(pedido)
        return pedido

    def _filas(self, cantidad=3):
        return [
            {"producto": p.pk, "color": self.color.pk, "direccion_envio_cliente": self.direccion.pk,
             "precio_unitario": "10.00", "tallas": [{"talla": t.pk, "cantidad": cantidad} for t in self.tallas]}
            for p in self.productos
        ]

    def _cotizacion(self, estatus, **montos):
        """Los renglones y el servicio de ``_pedido``, con el encabezado guardado sin cuadrar."""
        cotizacion = Cotizacion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente, moneda=self.moneda,
            estatus=estatus, vendedor=self.usuario, persona_pagos="Pagos", correo_facturas="pagos@perf.test",
            telefono_pagos="8100000000", forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
            **{"subtotal": "999.00", "gran_total": "1.00", **montos},
        )
        _save_cotizacion_detalle(cotizacion, self._filas(), self.empresa, self.usuario)
        CotizacionServicioExtra.objects.create(cotizacion=cotizacion, nombre="Bordado", monto="5.00", cantidad=2)
        return cotizacion

    def _totales(self, documento):
        return tuple(
            str(v) for v in type(documento).objects.filter(pk=documento.pk).values_list("subtotal", "gran_total").get()
        )

    def _patch(self, pedido, datos):
        return self.api.patch(f"{PEDIDOS_URL}{pedido.pk}/", datos, format="json")

    def test_patch_ignora_el_subtotal_y_el_total_del_cliente(self):
        pedido = self._pedido()
        # 120 + servicio 10 + flete 17 = 147 × 1.16.
        resp = self._patch(pedido, {"subtotal": "5.00", "gran_total": "5.00", "flete": "17.00"})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(
            (resp.data["subtotal"], resp.data["gran_total"], resp.data["importe_iva"]), ("120.00", "170.52", "23.52"),
        )
        self.assertEqual(self._totales(pedido), ("120.00", "170.52"))

    def test_descuento_otros_cargos_e_iva_con_la_regla_de_la_cotizacion(self):
        casos = (
            # 120 − 30 + 10 + 0.15 = 100.15 × 1.10 = 110.165: a centavos, mitad hacia arriba.
            ({"descuento_global": "30.00", "envio": "0.15", "iva": 10}, "110.17"),
            # 120 + 10 + seguros 2 + IEPS 3 + los otros cuatro cargos 4 = 139 × 1.16.
            ({"seguros": "2.00", "ieps": "3.00", "programa_bordados": "1.00", "bordado_pantalones_extras": "1.00",
              "serigrafia": "1.00", "reflejante": "1.00"}, "161.24"),
        )
        for datos, gran_total in casos:
            with self.subTest(**datos):
                pedido = self._pedido()
                resp = self._patch(pedido, datos)
                self.assertEqual(resp.status_code, 200, resp.content)
                self.assertEqual(self._totales(pedido), ("120.00", gran_total))

    def test_anticipo_contra_el_total_recalculado(self):
        pedido = self._pedido()
        # 130 × 1.16 = 150.80; no el total del payload (999) ni el guardado (1).
        resp = self._patch(pedido, {"anticipo": "150.81", "gran_total": "999.00"})
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual({k: [str(m) for m in v] for k, v in resp.data.items()}, {"anticipo": [self.MAYOR]})
        pedido.refresh_from_db()
        self.assertEqual((pedido.anticipo, str(pedido.subtotal), str(pedido.gran_total)), (0, "999.00", "1.00"))
        resp = self._patch(pedido, {"anticipo": "150.80", "gran_total": "1.00"})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self._totales(pedido), ("120.00", "150.80"))

    def test_descuento_contra_el_subtotal_recalculado(self):
        pedido = self._pedido()
        for descuento, mensaje in (("120.01", self.DESCUENTO_MAYOR), ("-1.00", self.NEGATIVO)):
            with self.subTest(descuento=descuento):
                resp = self._patch(pedido, {"descuento_global": descuento, "subtotal": "500.00"})
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(
                    {k: [str(m) for m in v] for k, v in resp.data.items()}, {"descuento_global": [mensaje]},
                )
                self.assertEqual(self._totales(pedido), ("999.00", "1.00"))
        resp = self._patch(pedido, {"descuento_global": "120.00"})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self._totales(pedido), ("120.00", "11.60"))  # (120 − 120 + 10) × 1.16

    def test_otros_cargos_negativos_rechazados(self):
        pedido = self._pedido()
        resp = self._patch(pedido, dict.fromkeys(MontosCotizacionPedidoTests.OTROS_CARGOS, "-0.01"))
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(
            {k: [str(m) for m in v] for k, v in resp.data.items()},
            {campo: [self.NEGATIVO] for campo in MontosCotizacionPedidoTests.OTROS_CARGOS},
        )
        self.assertEqual(self._totales(pedido), ("999.00", "1.00"))

    def test_patch_sin_montos_recalcula_sin_revisar_el_anticipo_guardado(self):
        # EC-571: un PATCH sin montos no se rechaza por lo guardado, pero sí deja el
        # encabezado al día.
        pedido = self._pedido(anticipo="999.00")
        resp = self._patch(pedido, {"observaciones": "Sin montos"})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self._totales(pedido), ("120.00", "150.80"))

    def test_alta_calcula_el_encabezado_sin_renglones(self):
        datos = {
            "sucursal": self.sucursal.pk, "cliente": self.cliente.pk, "moneda": self.moneda.pk,
            "persona_pagos": "P", "correo_facturas": "p@perf.test", "telefono_pagos": "8100000000",
            "forma_pago": "03", "metodo_pago": "PUE", "uso_cfdi": "G03",
            "flete": "1000.00", "subtotal": "50.00", "gran_total": "1.00",
        }
        antes = Pedido.objects.count()
        resp = self.api.post(PEDIDOS_URL, {**datos, "anticipo": "1160.01"}, format="json")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual([str(m) for m in resp.data["anticipo"]], [self.MAYOR])
        self.assertEqual(Pedido.objects.count(), antes)
        resp = self.api.post(PEDIDOS_URL, datos, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual((resp.data["subtotal"], resp.data["gran_total"]), ("0.00", "1160.00"))
        self.assertEqual(self._totales(Pedido.objects.get(pk=resp.data["id"])), ("0.00", "1160.00"))

    def _pedido_con_cotizacion(self):
        pedido = self._pedido()
        cotizacion = self._cotizacion(estatus=3)
        Pedido.objects.filter(pk=pedido.pk).update(cotizacion=cotizacion)
        return pedido, cotizacion

    def _payload_mesa(self, pedido, cantidad, **montos):
        return {
            "pedido": {
                "sucursal": self.sucursal.pk, "cliente": self.cliente.pk, "moneda": self.moneda.pk,
                "persona_pagos": "Pagos", "correo_facturas": "pagos@perf.test", "telefono_pagos": "8100000000",
                "forma_pago": "03", "metodo_pago": "PUE", "uso_cfdi": "G03", "flete": "7.00",
                "subtotal": "5.00", "gran_total": "5.00", **montos,
            },
            "detalle": [
                {**fila, "id": detalle.pk}
                for fila, detalle in zip(self._filas(cantidad), pedido.detalles.order_by("id"))
            ],
            "servicios_extras": [{"nombre": "Bordado", "monto": "5.00", "cantidad": 2}],
        }

    def test_editar_mesa_control_recalcula_el_pedido_y_la_cotizacion(self):
        pedido, cotizacion = self._pedido_con_cotizacion()
        resp = self.api.post(
            pedido_editar_mesa_control_url(pedido.pk), self._payload_mesa(pedido, cantidad=3), format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        # 120 + servicio 10 + flete 7 = 137 × 1.16, en el pedido y en la cotización que sincroniza.
        for documento in ("pedido", "cotizacion"):
            self.assertEqual(
                (resp.data[documento]["subtotal"], resp.data[documento]["gran_total"]), ("120.00", "158.92"),
            )
        self.assertEqual(self._totales(pedido), ("120.00", "158.92"))
        self.assertEqual(self._totales(cotizacion), ("120.00", "158.92"))
        cotizacion.refresh_from_db()
        snapshot = cotizacion.aprobado_snapshot["cotizacion"]
        self.assertEqual((snapshot["subtotal"], snapshot["gran_total"]), ("120.00", "158.92"))

    def test_editar_mesa_control_revisa_contra_los_totales_recalculados(self):
        pedido, cotizacion = self._pedido_con_cotizacion()
        url = pedido_editar_mesa_control_url(pedido.pk)
        # 5 piezas por talla: 200 + servicio 10 + flete 7 = 217 × 1.16 = 251.72.
        casos = (
            ({"anticipo": "251.73"}, "anticipo", self.MAYOR),
            ({"descuento_global": "200.01"}, "descuento_global", self.DESCUENTO_MAYOR),
            ({"envio": "-1.00"}, "envio", self.NEGATIVO),
        )
        for montos, campo, mensaje in casos:
            with self.subTest(campo=campo):
                resp = self.api.post(url, self._payload_mesa(pedido, cantidad=5, **montos), format="json")
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(
                    {k: [str(m) for m in v] for k, v in resp.data["pedido"].items()}, {campo: [mensaje]},
                )
                # Nada se guardó: ni los encabezados ni las piezas (siguen en 3).
                self.assertEqual(self._totales(pedido), ("999.00", "1.00"))
                self.assertEqual(self._totales(cotizacion), ("999.00", "1.00"))
                self.assertEqual(
                    set(PedidoDetalleTalla.objects.filter(pedido_detalle__pedido=pedido).values_list("cantidad", flat=True)),
                    {3},
                )
        resp = self.api.post(url, self._payload_mesa(pedido, cantidad=5, anticipo="251.72"), format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self._totales(pedido), ("200.00", "251.72"))

    def test_autorizar_y_aceptar_cambios_no_copian_el_encabezado_de_la_cotizacion(self):
        cotizacion = self._cotizacion(estatus=2)
        resp = self.api.post(f"{COTIZACIONES_URL}{cotizacion.pk}/autorizar/")
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual((resp.data["pedido"]["subtotal"], resp.data["pedido"]["gran_total"]), ("120.00", "150.80"))
        pedido = Pedido.objects.get(cotizacion=cotizacion)
        self.assertEqual(self._totales(pedido), ("120.00", "150.80"))
        # aceptar-cambios: 5 piezas por talla (200) + servicio 10 = 210 × 1.16.
        _save_cotizacion_detalle(cotizacion, self._filas(cantidad=5), self.empresa, self.usuario)
        Cotizacion.objects.filter(pk=cotizacion.pk).update(estatus=5)
        resp = self.api.post(f"{COTIZACIONES_URL}{cotizacion.pk}/aceptar-cambios/")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self._totales(pedido), ("200.00", "243.60"))

    def test_autorizar_revisa_el_anticipo_contra_el_total_recalculado(self):
        # El guardado de la cotización (999) lo admite; el recalculado (150.80) no.
        cotizacion = self._cotizacion(estatus=2, anticipo="150.81", gran_total="999.00")
        resp = self.api.post(f"{COTIZACIONES_URL}{cotizacion.pk}/autorizar/")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual({k: [str(m) for m in v] for k, v in resp.data.items()}, {"anticipo": [self.MAYOR]})
        self.assertFalse(Pedido.objects.filter(cotizacion=cotizacion).exists())
        cotizacion.refresh_from_db()
        self.assertEqual(cotizacion.estatus, 2)

    def test_renglones_sueltos_recalculan_el_renglon_y_el_encabezado(self):
        # Sin revisar el anticipo: estos endpoints nunca lo compararon.
        pedido = self._pedido(anticipo="999.00")
        talla = PedidoDetalleTalla.objects.filter(pedido_detalle__pedido=pedido).order_by("id").first()
        resp = self.api.patch(f"{PEDIDO_DETALLE_TALLA_URL}{talla.pk}/", {"cantidad": 5}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        talla.refresh_from_db()
        detalle = PedidoDetalle.objects.get(pk=talla.pedido_detalle_id)
        self.assertEqual((str(talla.subtotal_talla), str(detalle.subtotal_linea)), ("50.00", "80.00"))
        # 3 + 3 + 3 + 5 = 14 piezas × 10 = 140 + servicio 10 = 150 × 1.16.
        self.assertEqual(self._totales(pedido), ("140.00", "174.00"))
        resp = self.api.patch(f"{PEDIDO_DETALLE_URL}{detalle.pk}/", {"precio_unitario": "11.00"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        # Ese renglón (5 + 3) × 11 = 88 y el otro 60: 148 + 10 = 158 × 1.16.
        self.assertEqual(self._totales(pedido), ("148.00", "183.28"))
        # El descuento no puede quedar arriba del subtotal nuevo (4 × 11 + 60 = 104).
        Pedido.objects.filter(pk=pedido.pk).update(descuento_global="150.00")
        resp = self.api.patch(f"{PEDIDO_DETALLE_TALLA_URL}{talla.pk}/", {"cantidad": 1}, format="json")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(
            {k: [str(m) for m in v] for k, v in resp.data.items()}, {"descuento_global": [self.DESCUENTO_MAYOR]},
        )
        talla.refresh_from_db()
        self.assertEqual(talla.cantidad, 5)

    def test_mover_un_renglon_recalcula_los_dos_pedidos(self):
        origen, destino = self._pedido(), self._pedido()
        detalle = origen.detalles.order_by("id").first()
        resp = self.api.patch(f"{PEDIDO_DETALLE_URL}{detalle.pk}/", {"pedido": destino.pk}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self._totales(origen), ("60.00", "81.20"))  # (60 + 10) × 1.16
        self.assertEqual(self._totales(destino), ("180.00", "220.40"))  # (180 + 10) × 1.16

    def test_el_recalculo_solo_agrega_su_lectura_y_su_update(self):
        def consultas(peticion, sin_recalculo):
            with CaptureQueriesContext(connection) as ctx:
                if sin_recalculo:
                    with patch("ventas.services.subtotales.recalcular_totales_pedido", lambda p, **kw: False), \
                            patch("ventas.services.subtotales.recalcular_totales_cotizacion", lambda c, **kw: False):
                        resp = peticion()
                else:
                    resp = peticion()
            self.assertLess(resp.status_code, 300, resp.content)
            return len(ctx)

        def patch_pedido():
            pedido = self._pedido()
            return lambda: self._patch(pedido, {"flete": "1.00"})

        def mesa_control():
            pedido, _ = self._pedido_con_cotizacion()
            return lambda: self.api.post(
                pedido_editar_mesa_control_url(pedido.pk), self._payload_mesa(pedido, cantidad=3), format="json",
            )

        # PATCH: la lectura y el UPDATE del pedido. Mesa de Control: los mismos dos del pedido
        # y la lectura de la cotización, que ya recibió esos totales (sin UPDATE).
        for nombre, preparar, extra in (("patch", patch_pedido, 2), ("editar-mesa-control", mesa_control, 3)):
            with self.subTest(nombre):
                consultas(preparar(), sin_recalculo=True)  # calienta cachés (orden de tallas, EC-1080)
                self.assertEqual(
                    consultas(preparar(), sin_recalculo=False) - consultas(preparar(), sin_recalculo=True), extra,
                )


class PreciosPorTallaCotizacionTests(TestCase):
    """#1836: el precio propio de cada talla de la cotización. En el onboarding manda el
    ``precio_unitario`` de la talla si viene; si no, al editar, el que ya tenía esa talla
    en el mismo renglón (producto, nombre externo y color, como ``sku_muestra``) mientras
    el precio del renglón no cambie; si no, el del renglón. ``subtotal_talla``,
    ``subtotal_linea``, ``subtotal`` y ``gran_total`` salen de esos precios."""

    N_PRODUCTOS = 2
    N_TALLAS = 2

    @classmethod
    def setUpTestData(cls):
        RecompraTotalesTests.setUpTestData.__func__(cls)

    _pedido = RecompraTotalesTests._pedido

    def setUp(self):
        self.api = APIClient()
        self.api.force_authenticate(self.usuario)

    def _renglon(self, producto, precio="10.00", cantidad=3, precios_talla=()):
        """Renglón como lo manda el formulario: precio del renglón y una entrada por talla
        de ``self.tallas``, con el precio propio de ``precios_talla`` (mismo orden) si lo hay."""
        tallas = []
        for talla, precio_talla in zip(self.tallas, (*precios_talla, *[None] * len(self.tallas))):
            entrada = {"talla": talla.pk, "cantidad": cantidad}
            if precio_talla is not None:
                entrada["precio_unitario"] = precio_talla
            tallas.append(entrada)
        return {
            "producto": producto.pk, "color": self.color.pk, "direccion_envio_cliente": self.direccion.pk,
            "precio_unitario": precio, "tallas": tallas,
        }

    def _guardar(self, renglones, cotizacion_id=None):
        """Onboarding con un servicio extra de 5.00 × 2."""
        payload = {
            "cotizacion": {"cliente": self.cliente.pk},
            "detalle": renglones,
            "servicios_extras": [{"nombre": "Bordado", "monto": "5.00", "cantidad": 2}],
        }
        if cotizacion_id:
            payload["cotizacion_id"] = cotizacion_id
        resp = self.api.post(COTIZACION_ONBOARDING_URL, payload, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        return resp.json()

    def _tallas(self, cotizacion_id):
        """``(producto, precio del renglón, talla, precio, cantidad, subtotal_talla)`` por
        renglón y talla."""
        return [
            (producto, str(precio_renglon), talla, str(precio), cantidad, str(subtotal))
            for producto, precio_renglon, talla, precio, cantidad, subtotal in CotizacionDetalleTalla.objects.filter(
                cotizacion_detalle__cotizacion_id=cotizacion_id,
            ).order_by("cotizacion_detalle_id", "talla_id", "id").values_list(
                "cotizacion_detalle__producto_id", "cotizacion_detalle__precio_unitario", "talla_id",
                "precio_unitario", "cantidad", "subtotal_talla",
            )
        ]

    def _totales(self, cotizacion_id):
        return tuple(
            str(v) for v in Cotizacion.objects.filter(pk=cotizacion_id).values_list("subtotal", "gran_total").get()
        )

    def _cotizacion_de_recompra(self):
        """Recompra de un pedido con precio por talla: Prod 0 a 10.00 con CH a 12.00 y M a
        15.00 (81); Prod 1 a 10.00 en sus dos tallas (60). 141 + servicio 10 = 151 × 1.16."""
        pedido = self._pedido()
        p0, p1 = self.productos
        for producto, precios in ((p0, ("12.00", "15.00")), (p1, ("10.00", "10.00"))):
            for talla, precio in zip(self.tallas, precios):
                PedidoDetalleTalla.objects.filter(
                    pedido_detalle__pedido=pedido, pedido_detalle__producto=producto, talla=talla,
                ).update(precio_unitario=precio)
        resp = self.api.post(f"{PEDIDOS_URL}{pedido.pk}/recomprar/")
        self.assertEqual(resp.status_code, 201, resp.content)
        cotizacion = resp.json()["cotizacion"]
        self.assertEqual((cotizacion["subtotal"], cotizacion["gran_total"]), ("141.00", "175.16"))
        return cotizacion

    def test_editar_sin_tocar_precios_conserva_los_de_cada_talla(self):
        """El caso del issue: guardar la cotización de una recompra tal como la manda el
        formulario (precio del renglón, tallas sin precio) ya no aplana sus precios."""
        cotizacion = self._cotizacion_de_recompra()
        p0, p1 = self.productos
        ch, m = (t.pk for t in self.tallas)
        antes = self._tallas(cotizacion["id"])
        self.assertEqual(antes, [
            (p0.pk, "10.00", ch, "12.00", 3, "36.00"), (p0.pk, "10.00", m, "15.00", 3, "45.00"),
            (p1.pk, "10.00", ch, "10.00", 3, "30.00"), (p1.pk, "10.00", m, "10.00", 3, "30.00"),
        ])
        data = self._guardar([self._renglon(p0), self._renglon(p1)], cotizacion_id=cotizacion["id"])
        self.assertEqual(self._tallas(cotizacion["id"]), antes)
        self.assertEqual(self._totales(cotizacion["id"]), ("141.00", "175.16"))
        self.assertEqual((data["cotizacion"]["subtotal"], data["cotizacion"]["gran_total"]), ("141.00", "175.16"))
        self.assertEqual(
            sorted(d["subtotal_linea"] for d in data["detalles"]), ["60.00", "81.00"],
        )
        # Otras cantidades, mismos precios: 5 × (12 + 15) + 5 × 10 × 2 = 235; + 10 = 245 × 1.16.
        self._guardar([self._renglon(p0, cantidad=5), self._renglon(p1, cantidad=5)], cotizacion_id=cotizacion["id"])
        self.assertEqual([fila[3] for fila in self._tallas(cotizacion["id"])], ["12.00", "15.00", "10.00", "10.00"])
        self.assertEqual(self._totales(cotizacion["id"]), ("235.00", "284.20"))

    def test_cambiar_el_precio_del_renglon_lo_aplica_a_sus_tallas(self):
        cotizacion = self._cotizacion_de_recompra()
        p0, p1 = self.productos
        # Prod 0 a 11.00: sus dos tallas lo toman (66) + Prod 1 (60) = 126; + 10 = 136 × 1.16.
        self._guardar([self._renglon(p0, precio="11.00"), self._renglon(p1)], cotizacion_id=cotizacion["id"])
        self.assertEqual([fila[3] for fila in self._tallas(cotizacion["id"])], ["11.00", "11.00", "10.00", "10.00"])
        self.assertEqual(self._totales(cotizacion["id"]), ("126.00", "157.76"))
        # Salvo la talla que trae su precio: CH a 13.00 y M al del renglón (12.00).
        # 39 + 36 + 60 = 135; + 10 = 145 × 1.16.
        self._guardar(
            [self._renglon(p0, precio="12.00", precios_talla=("13.00",)), self._renglon(p1)],
            cotizacion_id=cotizacion["id"],
        )
        self.assertEqual([fila[3] for fila in self._tallas(cotizacion["id"])], ["13.00", "12.00", "10.00", "10.00"])
        self.assertEqual(self._totales(cotizacion["id"]), ("135.00", "168.20"))

    def test_precio_propio_de_la_talla_en_alta_y_edicion(self):
        p0, p1 = self.productos
        ch, m = (t.pk for t in self.tallas)
        # Alta: CH de Prod 0 a 12.50 y M al del renglón. 37.50 + 30 + 60 = 127.50; + 10 = 137.50 × 1.16.
        data = self._guardar([self._renglon(p0, precios_talla=("12.50",)), self._renglon(p1)])
        cot_id = data["cotizacion"]["id"]
        self.assertEqual(
            [(fila[3], fila[5]) for fila in self._tallas(cot_id)],
            [("12.50", "37.50"), ("10.00", "30.00"), ("10.00", "30.00"), ("10.00", "30.00")],
        )
        self.assertEqual(self._totales(cot_id), ("127.50", "159.50"))
        renglon = next(d for d in data["detalles"] if d["producto"] == p0.pk)
        self.assertEqual({t["talla"]: t["precio_unitario"] for t in renglon["tallas"]}, {ch: "12.50", m: "10.00"})
        # Edición: el precio que viene manda sobre el que tenía. 27 + 30 + 60 = 117; + 10 = 127 × 1.16.
        self._guardar([self._renglon(p0, precios_talla=("9.00",)), self._renglon(p1)], cotizacion_id=cot_id)
        self.assertEqual([fila[3] for fila in self._tallas(cot_id)], ["9.00", "10.00", "10.00", "10.00"])
        self.assertEqual(self._totales(cot_id), ("117.00", "147.32"))
        # Y sin precio en la siguiente edición se conserva (mismo renglón, mismo precio de renglón).
        self._guardar([self._renglon(p0), self._renglon(p1)], cotizacion_id=cot_id)
        self.assertEqual([fila[3] for fila in self._tallas(cot_id)], ["9.00", "10.00", "10.00", "10.00"])
        self.assertEqual(self._totales(cot_id), ("117.00", "147.32"))

    def test_precio_de_talla_invalido_es_400_sin_guardar(self):
        p0 = self.productos[0]
        antes = (Cotizacion.objects.count(), CotizacionDetalle.objects.count())
        for precio in ("abc", "123456789.00", "1.234"):
            with self.subTest(precio=precio):
                resp = self.api.post(
                    COTIZACION_ONBOARDING_URL,
                    {"cotizacion": {"cliente": self.cliente.pk}, "detalle": [self._renglon(p0, precios_talla=(precio,))]},
                    format="json",
                )
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(set(resp.json()), {"detalle"})
                self.assertEqual(list(resp.json()["detalle"]["0"]["tallas"]["0"]), ["precio_unitario"], resp.content)
                self.assertEqual((Cotizacion.objects.count(), CotizacionDetalle.objects.count()), antes)

    def test_renglones_iguales_con_precio_distinto_no_se_agrupan(self):
        """``_merge_detalle`` junta renglones idénticos sumando sus cantidades; con precio
        distinto ya no: antes se quedaba el del primero y el total cambiaba."""
        p0 = self.productos[0]
        ch = self.tallas[0].pk
        # Mismo producto, color, dirección y tallas, a 10.00 y a 12.00: 60 + 72 = 132; + 10 = 142 × 1.16.
        cot_id = self._guardar([self._renglon(p0), self._renglon(p0, precio="12.00")])["cotizacion"]["id"]
        self.assertEqual(
            sorted((fila[1], fila[3], fila[4]) for fila in self._tallas(cot_id)),
            [("10.00", "10.00", 3)] * 2 + [("12.00", "12.00", 3)] * 2,
        )
        self.assertEqual(self._totales(cot_id), ("132.00", "164.72"))
        # Iguales en todo, también en precio: se siguen agrupando (6 piezas por talla).
        cot_id = self._guardar([self._renglon(p0), self._renglon(p0)])["cotizacion"]["id"]
        self.assertEqual([(fila[3], fila[4]) for fila in self._tallas(cot_id)], [("10.00", 6), ("10.00", 6)])
        # La misma talla repetida en un renglón se suma, pero no con otro precio propio:
        # 6 piezas a 10.00 y 3 a 12.00 = 96; + 10 = 106 × 1.16.
        renglon = self._renglon(p0)
        renglon["tallas"] = [
            {"talla": ch, "cantidad": 2, "precio_unitario": "10.00"},
            {"talla": ch, "cantidad": 3, "precio_unitario": "12.00"},
            {"talla": ch, "cantidad": 1},
            {"talla": ch, "cantidad": 3},
        ]
        cot_id = self._guardar([renglon])["cotizacion"]["id"]
        piezas_por_precio = {}
        for fila in self._tallas(cot_id):
            piezas_por_precio[fila[3]] = piezas_por_precio.get(fila[3], 0) + fila[4]
        self.assertEqual(piezas_por_precio, {"10.00": 6, "12.00": 3})
        self.assertEqual(self._totales(cot_id), ("96.00", "122.96"))

    def _cotizacion_con_pedido(self):
        """Cotización autorizada y su pedido, los dos con Prod 0 a 10.00, CH a 12.00 y M a
        15.00 (3 piezas por talla)."""
        p0 = self.productos[0]
        cotizacion = Cotizacion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente, moneda=self.moneda,
            vendedor=self.usuario, estatus=3,
        )
        pedido = self._pedido()
        PedidoDetalle.objects.filter(pedido=pedido).exclude(producto=p0).delete()
        Pedido.objects.filter(pk=pedido.pk).update(cotizacion=cotizacion)
        pedido.refresh_from_db()
        detalle_pedido = PedidoDetalle.objects.get(pedido=pedido)
        detalle_cotizacion = CotizacionDetalle.objects.create(
            cotizacion=cotizacion, producto=p0, color=self.color, direccion_envio_cliente=self.direccion,
            precio_unitario="10.00",
        )
        for talla, precio in zip(self.tallas, ("12.00", "15.00")):
            PedidoDetalleTalla.objects.filter(pedido_detalle=detalle_pedido, talla=talla).update(precio_unitario=precio)
            CotizacionDetalleTalla.objects.create(
                cotizacion_detalle=detalle_cotizacion, talla=talla, cantidad=3, precio_unitario=precio,
            )
        return cotizacion, pedido, detalle_pedido

    def _filas_mesa(self, detalle_pedido):
        return [{
            "id": detalle_pedido.pk, "producto": self.productos[0].pk, "color": self.color.pk,
            "direccion_envio_cliente": self.direccion.pk, "precio_unitario": "10.00",
            "tallas": [{"talla": t.pk, "cantidad": 3} for t in self.tallas],
        }]

    def _precios_de(self, modelo, **filtro):
        return sorted(modelo.objects.filter(**filtro).values_list("talla_id", "precio_unitario"))

    def test_copia_de_mesa_de_control_lleva_los_precios_del_pedido(self):
        """``_aplicar_pedido_a_cotizacion`` copia a la cotización los precios por talla que
        tiene el pedido, no los que tenía la cotización ni el del renglón."""
        cotizacion, pedido, detalle_pedido = self._cotizacion_con_pedido()
        for talla, precio in zip(self.tallas, ("13.00", "16.00")):
            PedidoDetalleTalla.objects.filter(pedido_detalle=detalle_pedido, talla=talla).update(precio_unitario=precio)
        filas = self._filas_mesa(detalle_pedido)
        filas[0]["precio_unitario"] = Decimal("10.00")  # como lo deja el serializer
        vista = PedidoViewSet()
        vista.request = SimpleNamespace(user=self.usuario)
        with transaction.atomic():
            vista._aplicar_pedido_a_cotizacion(pedido, cotizacion, filas, [])
        ch, m = (t.pk for t in self.tallas)
        self.assertEqual(
            self._precios_de(CotizacionDetalleTalla, cotizacion_detalle__cotizacion=cotizacion),
            [(ch, Decimal("13.00")), (m, Decimal("16.00"))],
        )
        self.assertEqual(
            list(CotizacionDetalle.objects.filter(cotizacion=cotizacion).values_list("subtotal_linea", flat=True)),
            [Decimal("87.00")],
        )

    def test_editar_en_mesa_de_control_deja_la_cotizacion_como_el_pedido(self):
        """Por el endpoint: la cotización termina con los precios por talla del pedido,
        aunque antes tuviera otros (hoy ``_save_pedido_detalle`` pone el del renglón en
        las tallas del pedido, y la cotización lo sigue)."""
        cotizacion, pedido, detalle_pedido = self._cotizacion_con_pedido()
        payload = {
            "pedido": {
                "sucursal": self.sucursal.pk, "cliente": self.cliente.pk, "moneda": self.moneda.pk,
                "persona_pagos": "Pagos", "correo_facturas": "pagos@perf.test", "telefono_pagos": "8100000000",
                "forma_pago": "03", "metodo_pago": "PUE", "uso_cfdi": "G03",
                "codigo_postal": "64100", "cliente_codigo_postal": "64000",
            },
            "detalle": self._filas_mesa(detalle_pedido),
        }
        resp = self.api.post(pedido_editar_mesa_control_url(pedido.pk), payload, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(
            self._precios_de(CotizacionDetalleTalla, cotizacion_detalle__cotizacion=cotizacion),
            self._precios_de(PedidoDetalleTalla, pedido_detalle__pedido=pedido),
        )

    def test_consultas_de_la_edicion_no_crecen_con_los_renglones(self):
        p0, p1 = self.productos

        def consultas(renglones):
            cot_id = self._guardar(renglones)["cotizacion"]["id"]
            with CaptureQueriesContext(connection) as ctx:
                self._guardar(renglones, cotizacion_id=cot_id)
            return len(ctx)

        consultas([self._renglon(p0)])  # calienta cachés
        uno = consultas([self._renglon(p0, precios_talla=("12.00",))])
        dos = consultas([self._renglon(p0, precios_talla=("12.00", "13.00")), self._renglon(p1, precios_talla=("11.00",))])
        self.assertEqual(uno, dos)


class MontosEnviarRevisionAutorizarTests(TestCase):
    """EC-571: enviar-revision y autorizar revisan los montos guardados antes de
    cambiar de estatus."""

    @classmethod
    def setUpTestData(cls):
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.empresa = Empresa.objects.create(codigo="acme-mt", razon_social="acme-mt SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="AMT", nombre="acme-mt")
        SerieFolio.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, tipo_documento="PEDIDO", serie="P")
        cls.mesa = Usuario.objects.create(
            username="mesa@acme-mt.test", email="mesa@acme-mt.test", empresa=cls.empresa, is_admin_empresa=True,
        )
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera", codigo="PLA")
        cls.talla = Talla.objects.create(nombre="U")

    def setUp(self):
        self.api = APIClient()
        self.api.force_authenticate(self.mesa)

    def _cot(self, estatus, **montos):
        cot = Cotizacion.objects.create(
            empresa=self.empresa, vendedor=self.mesa, sucursal=self.sucursal, cliente=self.cliente,
            moneda=self.moneda, estatus=estatus, persona_pagos="Pagos", correo_facturas="p@acme-mt.test",
            telefono_pagos="8100000000", forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
            gran_total="1018.48", **montos,
        )
        # #1832: el pedido saca su encabezado de los renglones: 10 × 100.00 = 1000.
        detalle = CotizacionDetalle.objects.create(cotizacion=cot, producto=self.producto, precio_unitario="100.00")
        CotizacionDetalleTalla.objects.create(cotizacion_detalle=detalle, talla=self.talla, cantidad=10)
        return cot

    def test_enviar_revision(self):
        cot = self._cot(1, anticipo="999999.00")
        resp = self.api.post(f"{COTIZACIONES_URL}{cot.pk}/enviar-revision/")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual([str(m) for m in resp.data["anticipo"]], ["El anticipo no puede ser mayor al total"])
        cot.refresh_from_db()
        self.assertEqual(cot.estatus, 1)
        Cotizacion.objects.filter(pk=cot.pk).update(anticipo="1018.48")
        self.assertEqual(self.api.post(f"{COTIZACIONES_URL}{cot.pk}/enviar-revision/").status_code, 200)
        cot.refresh_from_db()
        self.assertEqual(cot.estatus, 2)

    def test_autorizar(self):
        cot = self._cot(2, flete="-5.00", seguros="-1.00")
        resp = self.api.post(f"{COTIZACIONES_URL}{cot.pk}/autorizar/")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(set(resp.data), {"flete", "seguros"})
        cot.refresh_from_db()
        self.assertEqual(cot.estatus, 2)
        self.assertFalse(Pedido.objects.filter(cotizacion=cot).exists())
        Cotizacion.objects.filter(pk=cot.pk).update(flete="0", seguros="0", anticipo="500.00")
        resp = self.api.post(f"{COTIZACIONES_URL}{cot.pk}/autorizar/")
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(Pedido.objects.get(cotizacion=cot).anticipo, Decimal("500.00"))

    def test_aceptar_cambios(self):
        cot = self._cot(2, anticipo="100.00")
        self.assertEqual(self.api.post(f"{COTIZACIONES_URL}{cot.pk}/autorizar/").status_code, 201)
        pedido = Pedido.objects.get(cotizacion=cot)
        Cotizacion.objects.filter(pk=cot.pk).update(estatus=5, anticipo="999999.00")
        resp = self.api.post(f"{COTIZACIONES_URL}{cot.pk}/aceptar-cambios/")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual([str(m) for m in resp.data["anticipo"]], ["El anticipo no puede ser mayor al total"])
        pedido.refresh_from_db()
        cot.refresh_from_db()
        self.assertEqual((pedido.anticipo, cot.estatus), (Decimal("100.00"), 5))
        Cotizacion.objects.filter(pk=cot.pk).update(anticipo="200.00")
        resp = self.api.post(f"{COTIZACIONES_URL}{cot.pk}/aceptar-cambios/")
        self.assertEqual(resp.status_code, 200, resp.content)
        pedido.refresh_from_db()
        self.assertEqual(pedido.anticipo, Decimal("200.00"))

    DESCUENTO_MAYOR = "El descuento global no puede ser mayor al subtotal"

    def test_descuento_global_en_enviar_revision_autorizar_y_aceptar_cambios(self):
        """EC-1084: las acciones revisan el descuento guardado contra el subtotal guardado
        (el bruto que calculó el servidor)."""
        casos = (
            ("enviar-revision", 1, 1),
            ("autorizar", 2, 2),
        )
        for accion, estatus, estatus_final in casos:
            for descuento, mensaje in (("-1.00", MontosCotizacionPedidoTests.NEGATIVO),
                                       ("1000.01", self.DESCUENTO_MAYOR)):
                with self.subTest(accion=accion, descuento=descuento):
                    cot = self._cot(estatus, subtotal="1000.00", descuento_global=descuento)
                    resp = self.api.post(f"{COTIZACIONES_URL}{cot.pk}/{accion}/")
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertEqual([str(m) for m in resp.data["descuento_global"]], [mensaje])
                    cot.refresh_from_db()
                    self.assertEqual(cot.estatus, estatus_final)
                    self.assertFalse(Pedido.objects.filter(cotizacion=cot).exists())
        cot = self._cot(2, subtotal="1000.00", descuento_global="122.00")
        self.assertEqual(self.api.post(f"{COTIZACIONES_URL}{cot.pk}/autorizar/").status_code, 201)
        Cotizacion.objects.filter(pk=cot.pk).update(estatus=5, descuento_global="1000.01")
        resp = self.api.post(f"{COTIZACIONES_URL}{cot.pk}/aceptar-cambios/")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual([str(m) for m in resp.data["descuento_global"]], [self.DESCUENTO_MAYOR])
        self.assertEqual(Pedido.objects.get(cotizacion=cot).descuento_global, Decimal("122.00"))

    def test_pedido_conserva_descuento_subtotal_y_total(self):
        # (1000 − 122) × 1.16 = 1018.48, el ``gran_total`` de ``_cot``. #1832: el pedido lo
        # recalcula de sus renglones (los de ``_cot``) y coincide.
        cot = self._cot(2, subtotal="1000.00", descuento_global="122.00")
        self.assertEqual(self.api.post(f"{COTIZACIONES_URL}{cot.pk}/autorizar/").status_code, 201)
        pedido = Pedido.objects.get(cotizacion=cot)
        self.assertEqual(
            (pedido.subtotal, pedido.descuento_global, pedido.gran_total),
            (Decimal("1000.00"), Decimal("122.00"), Decimal("1018.48")),
        )
        # aceptar-cambios vuelve a copiar el encabezado.
        Cotizacion.objects.filter(pk=cot.pk).update(estatus=5, descuento_global="100.00", gran_total="1044.00")
        self.assertEqual(self.api.post(f"{COTIZACIONES_URL}{cot.pk}/aceptar-cambios/").status_code, 200)
        pedido.refresh_from_db()
        self.assertEqual(
            (pedido.subtotal, pedido.descuento_global, pedido.gran_total),
            (Decimal("1000.00"), Decimal("100.00"), Decimal("1044.00")),
        )

    def test_alta_de_pedido_filtra_contabilidad_en_la_respuesta(self):
        vendedor = Usuario.objects.create(username="v@acme-mt.test", email="v@acme-mt.test", empresa=self.empresa)
        datos = {
            "sucursal": self.sucursal.pk, "cliente": self.cliente.pk, "moneda": self.moneda.pk,
            "persona_pagos": "P", "correo_facturas": "p@acme-mt.test", "telefono_pagos": "8100000000",
            "forma_pago": "03", "metodo_pago": "PUE", "uso_cfdi": "G03", "gran_total": "116.00",
        }
        for usuario, ve in ((vendedor, False), (self.mesa, True)):
            with self.subTest(ve_contabilidad=ve):
                api = APIClient()
                api.force_authenticate(usuario)
                resp = api.post(PEDIDOS_URL, datos, format="json")
                self.assertEqual(resp.status_code, 201, resp.content)
                for campo in ("importe_iva", "gran_total", "forma_pago"):
                    self.assertEqual(campo in resp.data, ve, campo)


class ImporteIvaTests(TestCase):
    """EC-571 CO-08: importe_iva = gran_total - importe_sin_iva, en los serializers
    de cotización y pedido, oculto donde se oculta importe_sin_iva."""

    @classmethod
    def setUpTestData(cls):
        PedidoMesaControlUpdateTests.setUpTestData.__func__(cls)
        _lectura_pedidos(cls.usuario_sin_permiso)  # el vendedor, con el código de su pantalla (#1740)

    def test_desglose(self):
        from ventas.api.serializers import importes_iva

        casos = [
            (Decimal("1018.48"), 16, Decimal("878.00"), "140.48"),
            (Decimal("948.88"), 16, Decimal("818.00"), "130.88"),
            # Con cargos: subtotal 878 + flete 100 + seguros 22 = 1000; IVA 160.
            (Decimal("1160.00"), 16, Decimal("1000.00"), "160.00"),
            (Decimal("100.00"), 0, Decimal("100.00"), "0.00"),
            (Decimal("10.01"), 16, Decimal("8.63"), "1.38"),
        ]
        for gran_total, iva, sin_iva, importe_iva in casos:
            with self.subTest(gran_total=gran_total):
                doc = Cotizacion(gran_total=gran_total, iva=iva)
                # importe_sin_iva sigue siendo Decimal; importe_iva es texto, como gran_total.
                self.assertEqual(importes_iva(doc), (sin_iva, importe_iva))
                self.assertEqual(importes_iva(doc)[0] + Decimal(importes_iva(doc)[1]), gran_total)

    def _api(self, user):
        api = APIClient()
        api.force_authenticate(user)
        return api

    def test_expuesto_en_cotizacion_y_pedido(self):
        Cotizacion.objects.filter(pk=self.cotizacion.pk).update(gran_total="1018.48")
        Pedido.objects.filter(pk=self.pedido.pk).update(gran_total="1018.48")
        api = self._api(self.admin_mesa)
        detalle = api.get(f"{COTIZACIONES_URL}{self.cotizacion.pk}/").data
        self.assertEqual((str(detalle["importe_sin_iva"]), str(detalle["importe_iva"])), ("878.00", "140.48"))
        listado = api.get(COTIZACIONES_URL).data
        filas = listado["results"] if isinstance(listado, dict) else listado
        fila = next(f for f in filas if f["id"] == self.cotizacion.pk)
        self.assertEqual(str(fila["importe_iva"]), "140.48")
        self.assertEqual(str(api.get(f"{PEDIDOS_URL}{self.pedido.pk}/").data["importe_iva"]), "140.48")
        # En el JSON, importe_iva es texto como gran_total; importe_sin_iva conserva su tipo.
        cuerpo = api.get(f"{COTIZACIONES_URL}{self.cotizacion.pk}/").json()
        self.assertEqual((cuerpo["gran_total"], cuerpo["importe_iva"], cuerpo["importe_sin_iva"]), ("1018.48", "140.48", 878.0))
        self.assertEqual(api.get(f"{PEDIDOS_URL}{self.pedido.pk}/").json()["importe_iva"], "140.48")
        resp = api.post(
            COTIZACION_ONBOARDING_URL,
            {
                # Hotfix go-live (2D): el total lo calcula el servidor (flete 1000 + IVA 16 %),
                # no el ``gran_total`` que manda el cliente.
                "cotizacion": {
                    "sucursal": self.sucursal.pk, "cliente": self.cliente.pk, "moneda": self.moneda.pk,
                    "flete": "1000.00", "gran_total": "1.00",
                },
                "detalle": [],
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(str(resp.data["cotizacion"]["gran_total"]), "1160.00")
        self.assertEqual(str(resp.data["cotizacion"]["importe_iva"]), "160.00")

    def test_alta_edicion_y_acciones_traen_importe_sin_iva(self):
        """#1837: el alta y la edición (onboarding, POST y PATCH) y las acciones de flujo
        responden con ``CotizacionSerializer``: traen ``importe_sin_iva`` (número, como el
        listado y el detalle) junto a ``importe_iva`` (texto), y suman ``gran_total``,
        también con IVA 0."""
        api = self._api(self.admin_mesa)

        def importes(cotizacion):
            self.assertEqual(
                Decimal(str(cotizacion["importe_sin_iva"])) + Decimal(cotizacion["importe_iva"]),
                Decimal(cotizacion["gran_total"]),
            )
            return cotizacion["importe_sin_iva"], cotizacion["importe_iva"]

        base = {"sucursal": self.sucursal.pk, "cliente": self.cliente.pk, "moneda": self.moneda.pk}
        resp = api.post(COTIZACION_ONBOARDING_URL, {"cotizacion": {**base, "flete": "1000.00"}, "detalle": []}, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        alta = resp.json()["cotizacion"]
        self.assertEqual(importes(alta), (1000.0, "160.00"))
        resp = api.post(
            COTIZACION_ONBOARDING_URL,
            {"cotizacion_id": alta["id"], "cotizacion": {**base, "flete": "500.00"}, "detalle": []},
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(importes(resp.json()["cotizacion"]), (500.0, "80.00"))

        resp = api.post(COTIZACIONES_URL, {**base, "flete": "200.00"}, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(importes(resp.json()), (200.0, "32.00"))
        pk = resp.json()["id"]
        resp = api.patch(f"{COTIZACIONES_URL}{pk}/", {"flete": "300.00", "iva": 0}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(importes(resp.json()), (300.0, "0.00"))

        resp = api.post(f"{COTIZACIONES_URL}{pk}/enviar-revision/", format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(importes(resp.json()["cotizacion"]), (300.0, "0.00"))
        resp = api.post(f"{COTIZACIONES_URL}{pk}/rechazar/", {"comentario": "Revisa el flete"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(importes(resp.json()["cotizacion"]), (300.0, "0.00"))

    def test_oculto_a_quien_no_ve_contabilidad(self):
        from ventas.services.pedido_field_filter_service import CAMPOS_CONTABILIDAD_PEDIDO

        self.assertIn("importe_iva", CAMPOS_CONTABILIDAD_PEDIDO)
        data = self._api(self.usuario_sin_permiso).get(f"{PEDIDOS_URL}{self.pedido.pk}/").data
        self.assertNotIn("importe_iva", data)
        self.assertNotIn("gran_total", data)

    def test_listado_oculta_importes_a_quien_no_ve_contabilidad(self):
        """#947: el listado de pedidos oculta lo mismo que el detalle, paginado o no;
        un rol de mesa de control y el admin de la empresa siguen viendo los importes."""
        from ventas.services.pedido_field_filter_service import CAMPOS_CONTABILIDAD_PEDIDO

        casos = ((self.usuario_sin_permiso, False), (self.mesa_no_admin, True), (self.admin_mesa, True))
        for usuario, ve in casos:
            for params in ({}, {"limit": 100}):
                with self.subTest(usuario=usuario.username, params=params):
                    datos = self._api(usuario).get(PEDIDOS_URL, params).data
                    filas = datos["results"] if isinstance(datos, dict) else datos
                    fila = next(f for f in filas if f["id"] == self.pedido.pk)
                    self.assertEqual(("gran_total" in fila, "subtotal" in fila), (ve, ve))
                    if not ve:
                        self.assertFalse(set(fila) & set(CAMPOS_CONTABILIDAD_PEDIDO))


class PedidoListadoFiltrosTests(TestCase):
    """#948: ``pedidos/`` ya no ignora ``?search=``, ``?cliente=``, ``?vendedor=``,
    ``?sucursal=`` ni ``?fecha_desde=``/``?fecha_hasta=``; inválidos → 400. Solo en el
    listado: el detalle no se filtra."""

    @classmethod
    def setUpTestData(cls):
        PedidoMesaControlUpdateTests.setUpTestData.__func__(cls)
        Cotizacion.objects.filter(pk=cls.cotizacion.pk).update(vendedor=cls.admin_mesa)
        cls.otro_cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Otro", razon_social="Otro SA")
        cls.otra_sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="SLT", nombre="Saltillo")
        # 23:30 del 15 de enero en México ya es 16 en UTC: el filtro va por el día local.
        Pedido.objects.filter(pk=cls.pedido_sin_cotizacion.pk).update(
            cliente=cls.otro_cliente, sucursal=cls.otra_sucursal, cliente_nombre="Otro",
            created_at=timezone.make_aware(datetime(2025, 1, 15, 23, 30)),
        )
        Pedido.objects.filter(pk=cls.pedido.pk).update(
            cliente_nombre="Cliente ACME", created_at=timezone.make_aware(datetime(2026, 3, 1, 10, 0)),
        )

    def _get(self, params):
        api = APIClient()
        api.force_authenticate(self.admin_mesa)
        return api.get(PEDIDOS_URL, params)

    def _ids(self, params):
        resp = self._get(params)
        self.assertEqual(resp.status_code, 200, resp.content)
        return sorted(f["id"] for f in resp.json())

    def test_filtros(self):
        a, b = self.pedido.pk, self.pedido_sin_cotizacion.pk
        casos = [
            ({}, [a, b]),
            ({"search": "zzz-no-existe"}, []),
            ({"search": "acme"}, [a]),
            ({"search": "P-000002"}, [b]),
            ({"q": "acme"}, [a]),
            ({"cliente": self.cliente.pk}, [a]),
            ({"cliente": self.otro_cliente.pk}, [b]),
            ({"cliente": 999999999}, []),
            ({"sucursal": self.otra_sucursal.pk}, [b]),
            ({"vendedor": self.admin_mesa.pk}, [a]),
            ({"vendedor": 999999999}, []),
            ({"fecha_desde": "2025-01-15", "fecha_hasta": "2025-01-15"}, [b]),
            ({"fecha_desde": "2025-01-16"}, [a]),
            ({"fecha_hasta": "2025-12-31"}, [b]),
            ({"fecha_desde": "2099-01-01", "fecha_hasta": "2099-12-31"}, []),
            ({"cliente": self.cliente.pk, "vendedor": self.admin_mesa.pk, "sucursal": self.sucursal.pk}, [a]),
        ]
        for params, esperado in casos:
            with self.subTest(params=params):
                self.assertEqual(self._ids(params), sorted(esperado))

    def test_q_encuentra_por_id_al_pedido_sin_folio(self):
        """#1864: un borrador sin folio se pinta "#<id>"; ``q`` con ese id (con o sin "#",
        con ceros a la izquierda) lo encuentra en el listado, ``kpis-mesa/`` y
        ``exportar/``. Lo demás de ``q`` (folio, OC, cliente) sigue igual."""
        pk = self.pedido_sin_cotizacion.pk
        Pedido.objects.filter(pk=pk).update(folio=None)
        api = APIClient()
        api.force_authenticate(self.admin_mesa)
        for q in (str(pk), f"#{pk}", f"# {pk}", f"#0{pk}", f"000{pk}"):
            with self.subTest(q=q):
                self.assertEqual(self._ids({"q": q}), [pk])
                self.assertEqual(api.get(f"{PEDIDOS_URL}kpis-mesa/", {"q": q}).json()["total"], 1)
                self.assertEqual([f["id"] for f in api.get(f"{PEDIDOS_URL}exportar/", {"q": q}).json()], [pk])
        self.assertEqual(self._ids({"q": "P-000001"}), [self.pedido.pk])
        self.assertEqual(self._ids({"q": "acme"}), [self.pedido.pk])

    def test_q_por_id_no_sale_del_alcance(self):
        """#1864: el id se compara encima del alcance: otra empresa, o ``mis_pedidos`` de
        otro vendedor, no traen el pedido aunque ``q`` sea su id."""
        ajeno = Pedido.objects.create(
            empresa=self.empresa_b, sucursal=self.sucursal_b, moneda=self.moneda, estatus=3,
            cliente=Cliente.objects.create(empresa=self.empresa_b, nombre="Cliente Globex"),
            persona_pagos="Pagos", correo_facturas="pagos@globex.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        self.assertEqual(self._ids({"q": f"#{ajeno.pk}"}), [])
        otra = APIClient()
        otra.force_authenticate(self.admin_otra_empresa)
        self.assertEqual([f["id"] for f in otra.get(PEDIDOS_URL, {"q": f"#{ajeno.pk}"}).json()], [ajeno.pk])
        # El vendedor no es dueño de la cotización de ``self.pedido`` (es de ``admin_mesa``).
        _lectura_pedidos(self.usuario_sin_permiso)
        vendedor = APIClient()
        vendedor.force_authenticate(self.usuario_sin_permiso)
        q = {"q": f"#{self.pedido.pk}"}
        self.assertEqual([f["id"] for f in vendedor.get(PEDIDOS_URL, q).json()], [self.pedido.pk])
        self.assertEqual(vendedor.get(PEDIDOS_URL, {**q, "mis_pedidos": "true"}).json(), [])

    def test_q_no_ascii_o_enorme_no_es_500_y_mismas_consultas(self):
        api = APIClient()
        api.force_authenticate(self.admin_mesa)
        for url in (PEDIDOS_URL, f"{PEDIDOS_URL}kpis-mesa/", f"{PEDIDOS_URL}exportar/"):
            for q in ("²", "١٢", "9" * 5000, "#" + "9" * 5000, "#"):
                with self.subTest(url=url, q=q[:10]):
                    self.assertEqual(api.get(url, {"q": q}).status_code, 200)
        self.assertEqual(self._ids({"q": "9" * 5000}), [])
        # Mismas consultas con un ``q`` de texto que con uno que también compara el id.
        api.get(PEDIDOS_URL, {"q": "acme"})
        with CaptureQueriesContext(connection) as texto:
            api.get(PEDIDOS_URL, {"q": "acme"})
        with self.assertNumQueries(len(texto)):
            api.get(PEDIDOS_URL, {"q": f"#{self.pedido.pk}"})

    def test_invalidos_responden_400(self):
        for params in ({"cliente": "abc"}, {"vendedor": "x"}, {"sucursal": "1.5"}, {"fecha_desde": "no-es-fecha"},
                       {"cliente": "1_0"}, {"vendedor": "٣"}, {"sucursal": "-1"},  # EC-829
                       {"fecha_desde": "2026-12-31", "fecha_hasta": "2026-01-01"}):
            with self.subTest(params=params):
                resp = self._get(params)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(set(resp.json()), {next(iter(params))})

    def test_el_detalle_no_se_filtra(self):
        api = APIClient()
        api.force_authenticate(self.admin_mesa)
        resp = api.get(f"{PEDIDOS_URL}{self.pedido.pk}/", {"cliente": 999999999, "fecha_desde": "2099-01-01"})
        self.assertEqual(resp.status_code, 200)

    def test_schema_publica_los_filtros(self):
        from drf_spectacular.generators import SchemaGenerator

        operacion = SchemaGenerator().get_schema(request=None, public=True)["paths"][PEDIDOS_URL]["get"]
        nombres = {p["name"] for p in operacion["parameters"]}
        self.assertLessEqual(
            {"q", "search", "cliente", "vendedor", "sucursal", "fecha_desde", "fecha_hasta", "estatus"}, nombres,
        )


class CotizacionListadoMonedaTests(TestCase):
    """EC-617: los listados de cotizaciones y de mesa de control traen ``moneda`` (id)
    y ``moneda_codigo`` en todas las filas; sin moneda, ambos salen ``null``."""

    @classmethod
    def setUpTestData(cls):
        PedidoMesaControlUpdateTests.setUpTestData.__func__(cls)
        cls.usd = Moneda.objects.create(codigo_iso="USD", nombre="Dólar")
        # Mesa de control lista EN REVISIÓN (2) y CAMBIOS SOLICITADOS (5).
        cls.cot_mxn = cls._cotizacion(cls.moneda, estatus=2)
        cls.cot_usd = cls._cotizacion(cls.usd, estatus=2)
        cls.cot_sin_moneda = cls._cotizacion(None, estatus=5)

    @classmethod
    def _cotizacion(cls, moneda, estatus):
        return Cotizacion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, cliente=cls.cliente, moneda=moneda, estatus=estatus,
        )

    def _filas(self, url, user=None):
        api = APIClient()
        api.force_authenticate(user or self.admin_mesa)
        resp = api.get(url)
        self.assertEqual(resp.status_code, 200)
        # El JSON, no ``resp.data``: lo que importa es que la llave llegue al front.
        listado = resp.json()
        filas = listado["results"] if isinstance(listado, dict) else listado
        return {f["id"]: f for f in filas}

    def _revisar(self, filas):
        for fila in filas.values():
            with self.subTest(cotizacion=fila["id"]):
                self.assertIn("moneda", fila)
                self.assertIn("moneda_codigo", fila)
        esperado = {
            self.cot_mxn.pk: (self.moneda.pk, "MXN"),
            self.cot_usd.pk: (self.usd.pk, "USD"),
            self.cot_sin_moneda.pk: (None, None),
        }
        for pk, (moneda, codigo) in esperado.items():
            with self.subTest(cotizacion=pk):
                self.assertEqual((filas[pk]["moneda"], filas[pk]["moneda_codigo"]), (moneda, codigo))

    def test_listado_de_cotizaciones(self):
        filas = self._filas(COTIZACIONES_URL)
        self.assertIn(self.cotizacion.pk, filas)
        self._revisar(filas)

    def test_listado_de_mesa_control(self):
        filas = self._filas(MESA_CONTROL_URL)
        # Sólo los estatus de mesa de control: la autorizada (3) no aparece.
        self.assertNotIn(self.cotizacion.pk, filas)
        self._revisar(filas)

    def test_listado_de_mesa_control_operador_no_admin(self):
        # ``mesa_no_admin`` no es admin ni superusuario: entra por la rama
        # ``base.filter(empresa=empresa)`` de ``MesaControlViewSet.get_queryset``,
        # no por ``cotizaciones_visibles``. Si no lo reconociera como mesa de
        # control, el listado saldría vacío y ``_revisar`` fallaría.
        self.assertFalse(self.mesa_no_admin.is_admin_empresa or self.mesa_no_admin.is_superuser)
        filas = self._filas(MESA_CONTROL_URL, self.mesa_no_admin)
        self.assertEqual(set(filas), {self.cot_mxn.pk, self.cot_usd.pk, self.cot_sin_moneda.pk})
        self._revisar(filas)

    def _sin_consultas_por_fila(self, url, user=None):
        self._filas(url, user)
        with CaptureQueriesContext(connection) as base:
            antes = self._filas(url, user)
        otras = [self._cotizacion(m, estatus=2) for m in (self.moneda, self.usd, None, self.usd)]
        with self.assertNumQueries(len(base)):
            despues = self._filas(url, user)
        self.assertEqual(len(despues), len(antes) + len(otras))

    def test_cotizaciones_sin_consultas_por_fila(self):
        self._sin_consultas_por_fila(COTIZACIONES_URL)

    def test_mesa_control_sin_consultas_por_fila(self):
        self._sin_consultas_por_fila(MESA_CONTROL_URL)

    def test_mesa_control_operador_no_admin_sin_consultas_por_fila(self):
        self._sin_consultas_por_fila(MESA_CONTROL_URL, self.mesa_no_admin)


class VentasOrderingServidorTests(TestCase):
    """EC-757 (reemplaza a EC-619, #949): cotizaciones, mesa de control y pedidos
    respetan ``?ordering=`` de su lista blanca (``ordering_fields``), con ``id`` como
    desempate en la dirección del primer campo. Lo que queda fuera de la lista
    (``get_*_display``, campos inexistentes, y en cotizaciones el ``gran_total``
    crudo) se ignora sin 500 y deja el orden por defecto: más reciente primero
    (``-created_at, -id``). El ``created_at`` va escalonado al revés del id para que
    ``-id`` o un orden ascendente se distingan del orden por defecto."""

    # En cotizaciones el importe se ordena con ``importe_sin_iva`` agrupado por moneda
    # (EC-811, ``CotizacionOrdenImporteTests``), no por ``gran_total`` suelto.
    IGNORADOS_COTIZACION = (
        "gran_total", "-gran_total", "moneda__codigo_iso",
        "get_estatus_display", "-get_tipo_pedido_display", "no_existe",
    )
    # Los importes de pedidos sí se aceptan para quien los ve (EC-782); a quien no, se
    # le ignoran (``PedidoListadoOrdenColumnasTests``).
    IGNORADOS_PEDIDO = ("get_estatus_display", "get_clasificacion_display", "no_existe")

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme-ord", razon_social="acme-ord SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="AOR", nombre="acme-ord")
        cls.mxn = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.usd = Moneda.objects.create(codigo_iso="USD", nombre="Dólar")
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente")
        cls.admin = Usuario.objects.create(
            username="adm@acme-ord.test", email="adm@acme-ord.test", empresa=cls.empresa, is_admin_empresa=True,
        )
        ahora = timezone.now()
        # (días atrás, gran_total, moneda): por id, la primera es la más reciente.
        datos = [(1, "30.00", cls.usd), (3, "10.00", cls.mxn), (2, "20.00", None)]
        cotizaciones, pedidos = [], []
        for i, (dias, total, moneda) in enumerate(datos):
            cot = Cotizacion.objects.create(
                empresa=cls.empresa, sucursal=cls.sucursal, cliente=cls.cliente, moneda=moneda,
                gran_total=total, estatus=2,
            )
            pedido = Pedido.objects.create(
                empresa=cls.empresa, sucursal=cls.sucursal, cliente=cls.cliente, moneda=cls.mxn,
                folio=f"P-ORD-{i}", persona_pagos="P", correo_facturas="p@acme-ord.test",
                telefono_pagos="8100000000", forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
            )
            Cotizacion.objects.filter(pk=cot.pk).update(created_at=ahora - timedelta(days=dias))
            Pedido.objects.filter(pk=pedido.pk).update(created_at=ahora - timedelta(days=dias))
            cotizaciones.append(cot)
            pedidos.append(pedido)
        # Orden por defecto: created_at descendente.
        cls.orden_cotizaciones = [cotizaciones[0].pk, cotizaciones[2].pk, cotizaciones[1].pk]
        cls.orden_pedidos = [pedidos[0].pk, pedidos[2].pk, pedidos[1].pk]
        cls.cotizacion = cotizaciones[0]

    def _get(self, url, ordering=None):
        api = APIClient(raise_request_exception=False)
        api.force_authenticate(self.admin)
        resp = api.get(url, {"ordering": ordering} if ordering else {})
        self.assertEqual(resp.status_code, 200, ordering)
        return resp.data

    def _ids(self, url, ordering=None):
        data = self._get(url, ordering)
        filas = data["results"] if isinstance(data, dict) else data
        return [f["id"] for f in filas]

    def _revisar(self, url, ignorados, por_defecto):
        self.assertEqual(self._ids(url), por_defecto)
        # Lista blanca: se respeta.
        respetados = {
            "created_at": por_defecto[::-1],
            "-created_at": por_defecto,
            "id": sorted(por_defecto),
            "-id": sorted(por_defecto, reverse=True),
        }
        for termino, esperado in respetados.items():
            with self.subTest(url=url, ordering=termino):
                self.assertEqual(self._ids(url, termino), esperado)
        # Fuera de la lista: orden por defecto, sin 500; junto a uno válido, solo cuenta el válido.
        for termino in ignorados:
            with self.subTest(url=url, ordering=termino):
                self.assertEqual(self._ids(url, termino), por_defecto)
                self.assertEqual(self._ids(url, f"{termino},created_at"), por_defecto[::-1])

    def test_cotizaciones(self):
        self._revisar(COTIZACIONES_URL, self.IGNORADOS_COTIZACION, self.orden_cotizaciones)

    def test_mesa_control(self):
        self._revisar(MESA_CONTROL_URL, self.IGNORADOS_COTIZACION, self.orden_cotizaciones)

    def test_detalle_de_cotizacion(self):
        for url in (COTIZACIONES_URL, MESA_CONTROL_URL):
            with self.subTest(url=url):
                data = self._get(f"{url}{self.cotizacion.pk}/", "get_estatus_display")
                self.assertEqual(data["id"], self.cotizacion.pk)

    def test_pedidos(self):
        self._revisar(PEDIDOS_URL, self.IGNORADOS_PEDIDO, self.orden_pedidos)

    def test_desempate_por_id(self):
        """Los tres registros tienen el mismo ``estatus``: decide el ``id``, en la
        dirección del primer campo (``OrdenamientoEstableFilter``)."""
        for url, ids in (
            (COTIZACIONES_URL, self.orden_cotizaciones),
            (MESA_CONTROL_URL, self.orden_cotizaciones),
            (PEDIDOS_URL, self.orden_pedidos),
        ):
            with self.subTest(url=url):
                self.assertEqual(self._ids(url, "estatus"), sorted(ids))
                self.assertEqual(self._ids(url, "-estatus"), sorted(ids, reverse=True))

    def test_backends_con_ordering_de_lista_blanca(self):
        from django_filters.rest_framework import DjangoFilterBackend
        from nucleo.listados import BusquedaSoloListadoFilter, OrdenamientoEstableFilter
        from ventas.api.views import MesaControlViewSet

        from ventas.api.cotizaciones_listado import OrdenamientoCotizacionesFilter
        from ventas.api.pedidos_listado import OrdenamientoPedidosFilter

        # Los globales sin el ``OrderingFilter`` de DRF, más el de lista blanca y desempate.
        # La búsqueda solo en el listado, no en el detalle (#1261).
        for viewset in (CotizacionViewSet, MesaControlViewSet):
            with self.subTest(viewset=viewset.__name__):
                self.assertEqual(
                    tuple(viewset.filter_backends),
                    (DjangoFilterBackend, BusquedaSoloListadoFilter, OrdenamientoCotizacionesFilter),
                )
                # Los importes de cotización no se le ocultan a nadie: el orden por
                # importe (agrupado por moneda, EC-811) sí entra; ``gran_total`` crudo no.
                self.assertIn("importe_sin_iva", viewset.ordering_fields)
                self.assertFalse({"gran_total", "subtotal"} & set(viewset.ordering_fields))
        self.assertTrue(issubclass(OrdenamientoCotizacionesFilter, OrdenamientoEstableFilter))
        # Pedidos (EC-782): el mismo desempate, y los importes solo para quien los ve
        # (#537: ordenar por un monto oculto dejaría deducirlo).
        self.assertEqual(
            tuple(PedidoViewSet.filter_backends),
            (DjangoFilterBackend, BusquedaSoloListadoFilter, OrdenamientoPedidosFilter),
        )
        self.assertTrue(issubclass(OrdenamientoPedidosFilter, OrdenamientoEstableFilter))
        self.assertLessEqual({"gran_total", "subtotal"}, set(PedidoViewSet.ordering_fields))

    def test_schema_con_parametro_ordering(self):
        from drf_spectacular.generators import SchemaGenerator

        # Mismo generador que ``/api/schema/`` (y que el test de esquema de finanzas).
        schema = SchemaGenerator().get_schema(request=None, public=True)

        def parametros(url):
            return {p["name"] for p in schema["paths"][url]["get"].get("parameters", [])}

        # Pedidos busca con ``?q=`` y con ``?search=`` (``search_fields``, #948).
        self.assertLessEqual({"ordering", "search", "limit", "offset"}, parametros(PEDIDOS_URL))
        # Cotizaciones y Mesa de Control buscan sólo con ``?q=`` (sin ``search_fields``):
        # ``search`` no tendría efecto y no se publica (#1587, #1596).
        for url in (COTIZACIONES_URL, MESA_CONTROL_URL):
            with self.subTest(url=url):
                self.assertLessEqual({"ordering", "q", "limit", "offset"}, parametros(url))
                self.assertNotIn("search", parametros(url))


class PedidoListadoPiezasVendedorTests(TestCase):
    """EC-571 PE-01: el listado de pedidos trae piezas (todas las tallas, muestras
    incluidas) y vendedor_nombre, sin consultas por fila."""

    @classmethod
    def setUpTestData(cls):
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.empresa = Empresa.objects.create(codigo="acme-pz", razon_social="acme-pz SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="APZ", nombre="acme-pz")
        cls.admin = Usuario.objects.create(
            username="adm@acme-pz.test", email="adm@acme-pz.test", empresa=cls.empresa, is_admin_empresa=True,
        )
        cls.ana = Usuario.objects.create(
            username="ana@acme-pz.test", email="ana@acme-pz.test", empresa=cls.empresa,
            first_name="Ana", last_name="López",
        )
        cls.sin_nombre = Usuario.objects.create(username="sn@acme-pz.test", email="sn@acme-pz.test", empresa=cls.empresa)
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente")
        cls.talla = Talla.objects.create(nombre="M")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera", codigo="PLY")

    def _pedido(self, folio, vendedor=None, tallas=()):
        cot = None
        if vendedor is not None:
            cot = Cotizacion.objects.create(
                empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente, moneda=self.moneda,
                vendedor=vendedor,
            )
        pedido = Pedido.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente, cotizacion=cot,
            moneda=self.moneda, folio=folio, persona_pagos="P", correo_facturas="p@acme-pz.test",
            telefono_pagos="8100000000", forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        for cantidad, muestra in tallas:
            det = PedidoDetalle.objects.create(
                pedido=pedido, producto=None if muestra else self.producto,
                producto_nombre_externo="Muestra especial" if muestra else None,
            )
            PedidoDetalleTalla.objects.create(pedido_detalle=det, talla=self.talla, cantidad=cantidad)
        return pedido

    def _listado(self):
        api = APIClient()
        api.force_authenticate(self.admin)
        resp = api.get(PEDIDOS_URL)
        self.assertEqual(resp.status_code, 200)
        filas = resp.data["results"] if isinstance(resp.data, dict) else resp.data
        return {f["id"]: f for f in filas}

    def test_piezas_y_vendedor(self):
        con_muestra = self._pedido("P-1", self.ana, tallas=[(2, False), (49, True)])
        vacio = self._pedido("P-2", self.sin_nombre)
        sin_cotizacion = self._pedido("P-3", tallas=[(5, False)])
        filas = self._listado()
        self.assertEqual(
            (filas[con_muestra.pk]["piezas"], filas[con_muestra.pk]["vendedor_nombre"]), (51, "Ana López")
        )
        self.assertEqual((filas[vacio.pk]["piezas"], filas[vacio.pk]["vendedor_nombre"]), (0, "sn@acme-pz.test"))
        self.assertEqual(
            (filas[sin_cotizacion.pk]["piezas"], filas[sin_cotizacion.pk]["vendedor_nombre"]), (5, None)
        )

    def test_sin_consultas_por_fila(self):
        self._pedido("P-1", self.ana, tallas=[(2, False)])
        self._listado()
        with CaptureQueriesContext(connection) as uno:
            self._listado()
        for i in range(5):
            self._pedido(f"P-{i + 10}", self.ana if i % 2 else self.sin_nombre, tallas=[(i + 1, i % 2 == 0)])
        with CaptureQueriesContext(connection) as varios:
            filas = self._listado()
        self.assertEqual(len(filas), 6)
        self.assertEqual(len(varios), len(uno))
        # #1805: cada fila trae el id de la sucursal del pedido, sin consulta extra.
        self.assertEqual({f["sucursal"] for f in filas.values()}, {self.sucursal.pk})
        # Solo las columnas del nombre del vendedor, no la fila completa de la cotización.
        sql_listado = " ".join(q["sql"] for q in varios.captured_queries if '"pedidos"' in q["sql"])
        self.assertNotIn("aprobado_snapshot", sql_listado)
        self.assertNotIn("password", sql_listado)

    def test_codigos_postales_de_envio_y_fiscal(self):
        """#1808: cada fila trae ``codigo_postal`` (el de envío capturado en el pedido, el
        de la columna C.P. de Mesa de Control) y ``cliente_codigo_postal`` (el fiscal
        congelado en el pedido, el del CFDI), tal como están guardados, en la misma
        consulta. No son importes: también los ve quien no ve importes."""
        ambos = self._pedido("P-1", tallas=[(3, False)])
        solo_fiscal = self._pedido("P-2")
        sin_cp = self._pedido("P-3")
        Pedido.objects.filter(pk=ambos.pk).update(codigo_postal="64000", cliente_codigo_postal="44100")
        Pedido.objects.filter(pk=solo_fiscal.pk).update(codigo_postal="", cliente_codigo_postal="01234")
        # El catálogo del cliente no cuenta: el listado lee lo congelado en el pedido.
        Cliente.objects.filter(pk=self.cliente.pk).update(codigo_postal="99999")
        esperado = {ambos.pk: ("64000", "44100"), solo_fiscal.pk: ("", "01234"), sin_cp.pk: (None, None)}

        def codigos(filas):
            return {pk: (f["codigo_postal"], f["cliente_codigo_postal"]) for pk, f in filas.items()}

        with self.assertNumQueries(1):
            filas = self._listado()
        self.assertEqual(codigos(filas), esperado)
        # Sin permiso de importes (EC-784) el listado le quita el subtotal, no los C.P.
        _lectura_pedidos(self.ana, clave="R-WMS-PEDIDOS")
        api = APIClient()
        api.force_authenticate(self.ana)
        respuesta = api.get(PEDIDOS_URL)
        self.assertEqual(respuesta.status_code, 200, respuesta.content)
        filas = {f["id"]: f for f in respuesta.json()}
        self.assertNotIn("subtotal", filas[ambos.pk])
        self.assertEqual(codigos(filas), esperado)

    def test_piezas_programables_sin_repetir_el_subquery(self):
        """EC-776: ``piezas_programables`` sale de la misma anotación que ``piezas``;
        el SQL calcula las piezas una vez (más la de muestras), no dos."""
        con_muestra = self._pedido("P-1", self.ana, tallas=[(2, False), (49, True)])
        vacio = self._pedido("P-2", self.sin_nombre)
        with self.assertNumQueries(1):
            filas = self._listado()
        for pedido, piezas in ((con_muestra, 51), (vacio, 0)):
            fila = filas[pedido.pk]
            self.assertEqual((fila["piezas"], fila["piezas_programables"]), (piezas, piezas))
            self.assertIsInstance(fila["piezas_programables"], int)
        # El orden de campos del listado no cambia.
        campos = list(filas[con_muestra.pk])
        self.assertEqual(campos[campos.index("piezas"):campos.index("piezas") + 4],
                         ["piezas", "piezas_programables", "piezas_muestra", "piezas_surtidas"])
        # Sin depender del SQL generado: el queryset del listado anota ``piezas`` pero
        # no ``piezas_programables``, que el serializer toma de ``piezas``.
        from rest_framework.request import Request
        from rest_framework.test import APIRequestFactory
        from ventas.api.serializers import PedidoListSerializer

        view = PedidoViewSet()
        view.action = "list"
        view.request = Request(APIRequestFactory().get(PEDIDOS_URL))
        view.request.user = self.admin
        anotaciones = view.get_queryset().query.annotations
        self.assertIn("piezas", anotaciones)
        self.assertNotIn("piezas_programables", anotaciones)
        self.assertEqual(PedidoListSerializer().fields["piezas_programables"].source, "piezas")


class MetodoPagoEtiquetaTests(TestCase):
    """EC-571 UX-01: la etiqueta de PUE dice EXHIBICIÓN; el valor sigue siendo PUE."""

    def test_etiqueta(self):
        for modelo in (Cotizacion, Pedido):
            with self.subTest(modelo=modelo.__name__):
                self.assertEqual(modelo.MetodoPago.PUE.value, "PUE")
                self.assertEqual(modelo.MetodoPago.PUE.label, "PUE - PAGO EN UNA SOLA EXHIBICIÓN")


class CompatibilidadPrendaProcesoVentasTests(TestCase):
    """EC-575: la matriz por categoría al guardar la cotización, en aceptar-cambios,
    en los endpoints de renglón y en el onboarding.

    Matriz de la empresa: «Playera» admite reflejante en HOMBROS/BRAZOS y bordado
    en cualquier ubicación; «Pantalón» solo corte de manga; «Libre» sin filas.
    """

    @classmethod
    def setUpTestData(cls):
        from catalogo.models import CategoriaProductoProceso

        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.empresa = Empresa.objects.create(codigo="ec575", razon_social="EC575 SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="S75", nombre="S75")
        cls.admin = Usuario.objects.create(
            username="ec575@x.test", email="ec575@x.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente", razon_social="Cliente SA")
        cls.talla = Talla.objects.create(nombre="M575")
        cls.color = Color.objects.create(nombre="Azul575", codigo="AZ5", codigo_hex="#00f")
        categoria = lambda nombre: CategoriaProducto.objects.create(
            empresa=cls.empresa, nombre=nombre, codigo=nombre[:3].upper(), descripcion="x"
        )
        cls.playera, cls.pantalon, cls.libre = categoria("Playera"), categoria("Pantalón"), categoria("Libre")
        # Una categoría sin tallas configuradas no acepta ninguna en las muestras
        # (#927): las tres admiten la talla de estas pruebas.
        from catalogo.models import CategoriaProductoTalla
        for cat in (cls.playera, cls.pantalon, cls.libre):
            CategoriaProductoTalla.objects.create(categoria_producto=cat, talla=cls.talla)
        producto = lambda nombre, cat: Producto.objects.create(
            tipo=_tipo_producto(),
            empresa=cls.empresa, nombre=nombre, codigo=nombre[:4], categoria_producto=cat
        )
        cls.p_playera = producto("Playera polo", cls.playera)
        cls.p_pantalon = producto("Pantalón cargo", cls.pantalon)
        cls.p_libre = producto("Libre gorra", cls.libre)
        for cat, proceso, ubicacion in (
            (cls.playera, "reflejante", "HOMBROS"), (cls.playera, "reflejante", "BRAZOS"),
            (cls.playera, "bordado", ""), (cls.pantalon, "corte_manga", ""),
        ):
            CategoriaProductoProceso.objects.create(
                empresa=cls.empresa, categoria_producto=cat, proceso=proceso, ubicacion=ubicacion
            )

    def setUp(self):
        self.api = APIClient()
        self.api.force_authenticate(self.admin)

    # --- helpers -----------------------------------------------------------
    # El onboarding exige ``*_config`` con cada ``lleva_*``; estos son los de por omisión.
    CONFIG_POR_OMISION = {
        "bordado": {"ubicaciones": [{"codigo": "A"}]},
        "reflejante": [{"posicion": "HOMBROS"}],
        "corte_manga": {"tipo": "1"},
    }

    def _guardar(self, cotizacion_id=None, producto=None, categoria=None, **talla):
        for proceso, config in self.CONFIG_POR_OMISION.items():
            if talla.get(f"lleva_{proceso}"):
                talla.setdefault(f"{proceso}_config", config)
        detalle = {"color": self.color.pk, "precio_unitario": "10.00",
                   "tallas": [{"talla": self.talla.pk, "cantidad": 2, **talla}]}
        if producto is not None:
            detalle["producto"] = producto.pk
        else:  # muestra: sin SKU, con la categoría de la línea
            detalle.update(producto_nombre_externo="Muestra 575", categoria_producto=categoria.pk)
        payload = {
            "cotizacion": {"cliente": self.cliente.pk, "sucursal": self.sucursal.pk,
                           "subtotal": "20.00", "gran_total": "23.20"},
            "detalle": [detalle],
        }
        if cotizacion_id:
            payload["cotizacion_id"] = cotizacion_id
        return self.api.post(COTIZACION_ONBOARDING_URL, payload, format="json")

    def _rechazo(self, resp, mensaje):
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"compatibilidad_proceso": [mensaje]})

    # --- regla por categoría (por el onboarding) ---------------------------
    def test_categoria_sin_filas_no_se_restringe(self):
        resp = self._guardar(producto=self.p_libre, lleva_reflejante=True,
                             reflejante_config=[{"posicion": "ESPALDA"}], lleva_corte_manga=True)
        self.assertEqual(resp.status_code, 201, resp.content)

    def test_categoria_configurada_sin_el_proceso_se_rechaza_y_no_guarda(self):
        antes = Cotizacion.objects.count()
        resp = self._guardar(producto=self.p_pantalon, lleva_bordado=True,
                             bordado_config={"ubicaciones": [{"codigo": "A"}]})
        self._rechazo(resp, "La categoría «Pantalón» no admite Bordado.")
        self.assertEqual(Cotizacion.objects.count(), antes)
        self.assertFalse(CotizacionDetalleTalla.objects.filter(cotizacion_detalle__cotizacion__empresa=self.empresa).exists())

    def test_solo_las_ubicaciones_listadas_sin_distinguir_mayusculas(self):
        self._rechazo(
            self._guardar(producto=self.p_playera, lleva_reflejante=True, reflejante_config=[{"posicion": "ESPALDA"}]),
            "La categoría «Playera» no admite Reflejante en «ESPALDA».",
        )
        resp = self._guardar(producto=self.p_playera, lleva_reflejante=True, reflejante_config=[{"posicion": "hombros"}])
        self.assertEqual(resp.status_code, 201, resp.content)

    def test_ubicacion_vacia_admite_cualquiera(self):
        resp = self._guardar(producto=self.p_playera, lleva_bordado=True,
                             bordado_config={"ubicaciones": [{"codigo": "K"}]})
        self.assertEqual(resp.status_code, 201, resp.content)

    def test_corte_de_manga_es_admitido_o_no(self):
        self.assertEqual(self._guardar(producto=self.p_pantalon, lleva_corte_manga=True,
                                       corte_manga_config={"tipo": "1"}).status_code, 201)
        self._rechazo(self._guardar(producto=self.p_playera, lleva_corte_manga=True, corte_manga_config={"tipo": "1"}),
                      "La categoría «Playera» no admite Corte de manga.")

    def test_edicion_incompatible_se_rechaza_y_conserva_lo_guardado(self):
        resp = self._guardar(producto=self.p_pantalon, lleva_corte_manga=True)
        cot_id = resp.json()["cotizacion"]["id"]
        self._rechazo(self._guardar(cot_id, producto=self.p_pantalon, lleva_bordado=True),
                      "La categoría «Pantalón» no admite Bordado.")
        talla = CotizacionDetalleTalla.objects.get(cotizacion_detalle__cotizacion_id=cot_id)
        self.assertEqual((talla.lleva_corte_manga, talla.lleva_bordado), (True, False))

    def test_muestra_de_cotizacion_usa_la_categoria_de_la_linea(self):
        self._rechazo(self._guardar(categoria=self.pantalon, lleva_bordado=True),
                      "La categoría «Pantalón» no admite Bordado.")
        self.assertEqual(self._guardar(categoria=self.libre, lleva_bordado=True).status_code, 201)

    def test_muestra_con_categoria_sin_tallas_se_rechaza_y_no_guarda(self):
        """#927: una categoría sin tallas configuradas no acepta ninguna (no es comodín)."""
        sin_tallas = CategoriaProducto.objects.create(
            empresa=self.empresa, nombre="Sin tallas", codigo="SIN", descripcion="x"
        )
        antes = Cotizacion.objects.count()
        resp = self._guardar(categoria=sin_tallas)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"detalle": "Partida 1: la categoría Sin tallas no tiene tallas configuradas."})
        self.assertEqual(Cotizacion.objects.count(), antes)

    # --- aceptar-cambios ---------------------------------------------------
    def test_aceptar_cambios_rechaza_antes_de_copiar(self):
        cot = Cotizacion.objects.create(
            empresa=self.empresa, vendedor=self.admin, sucursal=self.sucursal, cliente=self.cliente,
            moneda=self.moneda, estatus=5, persona_pagos="P", correo_facturas="p@x.test",
            telefono_pagos="8100000000", forma_pago="03", metodo_pago="PUE", uso_cfdi="G03", gran_total="23.20",
        )
        det = CotizacionDetalle.objects.create(cotizacion=cot, producto=self.p_pantalon, precio_unitario="10.00")
        CotizacionDetalleTalla.objects.create(cotizacion_detalle=det, talla=self.talla, cantidad=2, lleva_bordado=True)
        pedido = Pedido.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente, cotizacion=cot, moneda=self.moneda,
            persona_pagos="P", correo_facturas="p@x.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        self._rechazo(self.api.post(f"{COTIZACIONES_URL}{cot.pk}/aceptar-cambios/"),
                      "La categoría «Pantalón» no admite Bordado.")
        cot.refresh_from_db()
        self.assertEqual(cot.estatus, 5)
        self.assertFalse(PedidoDetalle.objects.filter(pedido=pedido).exists())

    # --- endpoints de renglón ----------------------------------------------
    def _pedido_con_talla(self, producto, confirmado=False, **talla):
        pedido = Pedido.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente, moneda=self.moneda,
            persona_pagos="P", correo_facturas="p@x.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
            fecha_confirmacion=timezone.now() if confirmado else None,
        )
        detalle = PedidoDetalle.objects.create(pedido=pedido, producto=producto, precio_unitario="10.00")
        return detalle, PedidoDetalleTalla.objects.create(pedido_detalle=detalle, talla=self.talla, cantidad=2, **talla)

    def test_pedido_detalle_talla_valida_solo_si_toca_procesos(self):
        detalle, talla = self._pedido_con_talla(self.p_pantalon, lleva_corte_manga=True)
        url = f"{PEDIDO_DETALLE_TALLA_URL}{talla.pk}/"
        self._rechazo(self.api.patch(url, {"lleva_bordado": True}, format="json"),
                      "La categoría «Pantalón» no admite Bordado.")
        # Una talla ya incompatible (escrita fuera de la API) no bloquea un PATCH ajeno.
        PedidoDetalleTalla.objects.filter(pk=talla.pk).update(lleva_bordado=True)
        self.assertEqual(self.api.patch(url, {"cantidad": 3}, format="json").status_code, 200)
        resp = self.api.post(PEDIDO_DETALLE_TALLA_URL, {
            "pedido_detalle": detalle.pk, "talla": Talla.objects.create(nombre="G575").pk, "cantidad": 1,
            "lleva_reflejante": True,
        }, format="json")
        self._rechazo(resp, "La categoría «Pantalón» no admite Reflejante.")

    def test_pedido_detalle_cambiar_producto_revalida_sus_tallas(self):
        detalle, _ = self._pedido_con_talla(self.p_libre, lleva_bordado=True)
        url = f"{PEDIDO_DETALLE_URL}{detalle.pk}/"
        self._rechazo(self.api.patch(url, {"producto": self.p_pantalon.pk}, format="json"),
                      "La categoría «Pantalón» no admite Bordado.")
        self.assertEqual(self.api.patch(url, {"precio_unitario": "11.00"}, format="json").status_code, 200)
        self.assertEqual(self.api.patch(url, {"producto": self.p_playera.pk}, format="json").status_code, 200)

    def test_cotizacion_detalle_cambiar_producto_o_categoria_revalida(self):
        resp = self._guardar(categoria=self.libre, lleva_bordado=True)
        cot = Cotizacion.objects.get(pk=resp.json()["cotizacion"]["id"])
        detalle = cot.cotizaciondetalle.get()
        url = f"{COTIZACION_DETALLE_URL}{detalle.pk}/"
        self._rechazo(self.api.patch(url, {"categoria_producto": self.pantalon.pk}, format="json"),
                      "La categoría «Pantalón» no admite Bordado.")
        self._rechazo(self.api.patch(url, {"producto": self.p_pantalon.pk}, format="json"),
                      "La categoría «Pantalón» no admite Bordado.")
        self.assertEqual(self.api.patch(url, {"precio_unitario": "12.00"}, format="json").status_code, 200)

    # --- enviar-revision, autorizar y programar con la regla por categoría --
    def _cot(self, estatus, producto, **talla):
        cot = Cotizacion.objects.create(
            empresa=self.empresa, vendedor=self.admin, sucursal=self.sucursal, cliente=self.cliente,
            moneda=self.moneda, estatus=estatus, persona_pagos="P", correo_facturas="p@x.test",
            telefono_pagos="8100000000", forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
            subtotal="20.00", gran_total="23.20",
        )
        det = CotizacionDetalle.objects.create(cotizacion=cot, producto=producto, precio_unitario="10.00")
        CotizacionDetalleTalla.objects.create(cotizacion_detalle=det, talla=self.talla, cantidad=2, **talla)
        return cot

    def test_enviar_revision_y_autorizar_con_la_regla_por_categoria(self):
        SerieFolio.objects.create(empresa=self.empresa, sucursal=self.sucursal, tipo_documento="PEDIDO", serie="P75")
        # Autorizar descuenta inventario: el caso libre necesita existencia.
        almacen = Almacen.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, codigo="A75", nombre="A75",
            permite_salida=True, permite_entrada=True,
        )
        Existencia.objects.create(producto=self.p_libre, almacen=almacen, stock=10, cantidad=Decimal("10"))
        for accion, estatus in (("enviar-revision", 1), ("autorizar", 2)):
            with self.subTest(accion=accion):
                libre = self._cot(estatus, self.p_libre, lleva_bordado=True)
                resp = self.api.post(f"{COTIZACIONES_URL}{libre.pk}/{accion}/")
                self.assertIn(resp.status_code, (200, 201), resp.content)
                sin_proceso = self._cot(estatus, self.p_pantalon, lleva_bordado=True)
                self._rechazo(self.api.post(f"{COTIZACIONES_URL}{sin_proceso.pk}/{accion}/"),
                              "La categoría «Pantalón» no admite Bordado.")
                sin_proceso.refresh_from_db()
                self.assertEqual(sin_proceso.estatus, estatus)

    def test_programar_con_la_regla_por_categoria(self):
        # Solo se programa un pedido confirmado (EC-750) y con existencia en ALM-00.
        alm00 = Almacen.objects.create(empresa=self.empresa, sucursal=self.sucursal, codigo="ALM-00",
                                       nombre="PRODUCTO TERMINADO", tipo_almacen=TipoAlmacen.PRODUCTO_TERMINADO)
        Existencia.objects.create(producto=self.p_libre, almacen=alm00, cantidad=2)
        payload = {"programaciones": [{"destino": "EMBARQUE", "cantidad": 1}]}
        _, libre = self._pedido_con_talla(self.p_libre, confirmado=True, lleva_bordado=True)
        resp = self.api.patch(f"{PEDIDOS_URL}{libre.pedido_detalle.pedido_id}/programar/", payload, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        _, sin_proceso = self._pedido_con_talla(self.p_pantalon, confirmado=True, lleva_bordado=True)
        self._rechazo(
            self.api.patch(f"{PEDIDOS_URL}{sin_proceso.pedido_detalle.pedido_id}/programar/", payload, format="json"),
            "La categoría «Pantalón» no admite Bordado.",
        )

    # --- PATCH que repite valores en una línea que ya no cumple la matriz ---
    def test_patch_con_los_mismos_valores_no_revalida(self):
        detalle, talla = self._pedido_con_talla(self.p_pantalon, lleva_bordado=True)  # ya incompatible
        resp = self.api.patch(f"{PEDIDO_DETALLE_URL}{detalle.pk}/",
                              {"producto": self.p_pantalon.pk, "precio_unitario": "11.00"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        resp = self.api.patch(f"{PEDIDO_DETALLE_TALLA_URL}{talla.pk}/",
                              {"pedido_detalle": detalle.pk, "lleva_bordado": True, "cantidad": 5}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)

        cot = self._cot(1, self.p_pantalon, lleva_bordado=True)
        cot_det = cot.cotizaciondetalle.get()
        resp = self.api.patch(f"{COTIZACION_DETALLE_URL}{cot_det.pk}/",
                              {"producto": self.p_pantalon.pk, "categoria_producto": None, "precio_unitario": "12.00"},
                              format="json")
        self.assertEqual(resp.status_code, 200, resp.content)

    # --- superusuario sin empresa -------------------------------------------
    def test_superusuario_sin_empresa_recibe_la_matriz_de_todas_las_empresas(self):
        from catalogo.models import CategoriaProductoProceso

        otra = Empresa.objects.create(codigo="ec575o", razon_social="Otra SA")
        cat_otra = CategoriaProducto.objects.create(empresa=otra, nombre="Chamarra", codigo="CHA", descripcion="x")
        CategoriaProductoProceso.objects.create(empresa=otra, categoria_producto=cat_otra, proceso="bordado", ubicacion="c")
        superuser = Usuario.objects.create(username="ec575-su@x.test", email="ec575-su@x.test", is_superuser=True)
        api = APIClient()
        api.force_authenticate(superuser)
        bloque = api.get(COTIZACION_ONBOARDING_URL).json()["catalogos"]["matriz_compatibilidad"]
        self.assertEqual(bloque[str(cat_otra.pk)], {"bordado": ["C"]})
        self.assertEqual(bloque[str(self.pantalon.pk)], {"corte_manga": ["*"]})
        # El admin de la empresa sigue viendo solo la suya.
        propio = self.api.get(COTIZACION_ONBOARDING_URL).json()["catalogos"]["matriz_compatibilidad"]
        self.assertNotIn(str(cat_otra.pk), propio)

    # --- onboarding --------------------------------------------------------
    def test_onboarding_trae_categoria_y_bloque_de_la_matriz(self):
        # El onboarding solo lista productos con alguna variante activa.
        ProductoVariante.objects.create(
            producto=self.p_playera, empresa=self.empresa, color=self.color, talla=self.talla,
            sku="PLAY-575", precio_base=100,
        )
        resp = self.api.get(COTIZACION_ONBOARDING_URL)
        self.assertEqual(resp.status_code, 200, resp.content)
        datos = resp.json()
        self.assertEqual(
            datos["catalogos"]["matriz_compatibilidad"],
            {
                str(self.playera.pk): {"bordado": ["*"], "reflejante": ["BRAZOS", "HOMBROS"]},
                str(self.pantalon.pk): {"corte_manga": ["*"]},
            },
        )
        productos = {p["id"]: p for p in datos["busqueda"]["productos"]}
        self.assertEqual(productos[self.p_playera.pk]["categoria_producto"], self.playera.pk)


class OportunidadLigarCotizacionesTests(OportunidadesBase):
    """Una oportunidad con varias cotizaciones: ligar y quitar las que ya existen."""

    def _cot(self, vendedor=None, cliente=None, **extra):
        return Cotizacion.objects.create(
            empresa=self.empresa, vendedor=vendedor or self.ana, cliente=cliente or self.cliente, **extra
        )

    def _url(self, op, cot=None):
        return f"{OPORTUNIDADES_URL}{op.pk}/cotizaciones/" + (f"{cot.pk}/" if cot else "")

    def test_liga_varias_y_las_regresa_ligadas(self):
        op = self._op(self.ana, cliente=self.cliente)
        a, b = self._cot(), self._cot()

        resp = self._client(self.ana).post(self._url(op), {"cotizaciones": [a.pk, b.pk]}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual({c["id"] for c in resp.data["ligadas"]}, {a.pk, b.pk})
        self.assertEqual(resp.data["disponibles"], [])
        self.assertEqual(Cotizacion.objects.filter(oportunidad=op).count(), 2)

    def test_get_trae_disponibles_del_mismo_cliente_sin_oportunidad(self):
        op = self._op(self.ana, cliente=self.cliente)
        libre = self._cot()
        self._cot(oportunidad=self._op(self.ana, cliente=self.cliente))
        self._cot(cliente=Cliente.objects.create(empresa=self.empresa, nombre="Otro"))

        resp = self._client(self.ana).get(self._url(op))

        self.assertEqual([c["id"] for c in resp.data["disponibles"]], [libre.pk])

    def test_no_liga_ajenas_de_otro_cliente_o_de_otra_oportunidad(self):
        op = self._op(self.ana, cliente=self.cliente)
        de_beto = self._cot(vendedor=self.beto)
        en_otra = self._cot(oportunidad=self._op(self.ana, cliente=self.cliente))
        otro_cliente = self._cot(cliente=Cliente.objects.create(empresa=self.empresa, nombre="Otro"))

        for cot in (de_beto, en_otra, otro_cliente):
            resp = self._client(self.ana).post(self._url(op), {"cotizaciones": [cot.pk]}, format="json")
            self.assertEqual(resp.status_code, 400, resp.data)
            self.assertIn("cotizaciones", resp.data)
        self.assertFalse(Cotizacion.objects.filter(oportunidad=op).exists())

    def test_ids_invalidos_o_lista_vacia_responden_400(self):
        op = self._op(self.ana, cliente=self.cliente)

        for body in ({"cotizaciones": []}, {"cotizaciones": ["x"]}, {}):
            self.assertEqual(self._client(self.ana).post(self._url(op), body, format="json").status_code, 400)

    def test_perdida_o_sin_cliente_no_liga(self):
        perdida = self._op(self.ana, cliente=self.cliente, etapa="Perdida", motivo_perdida="Precio")
        sin_cliente = self._op(self.ana)
        cot = self._cot()

        for op in (perdida, sin_cliente):
            resp = self._client(self.ana).post(self._url(op), {"cotizaciones": [cot.pk]}, format="json")
            self.assertEqual(resp.status_code, 400, resp.data)

    def test_quitar_la_desliga_sin_borrarla_y_una_autorizada_no(self):
        op = self._op(self.ana, cliente=self.cliente)
        borrador, autorizada = self._cot(oportunidad=op), self._cot(oportunidad=op, estatus=3)

        self.assertEqual(self._client(self.ana).delete(self._url(op, borrador)).status_code, 204)
        self.assertEqual(self._client(self.ana).delete(self._url(op, autorizada)).status_code, 400)
        self.assertEqual(self._client(self.ana).delete(self._url(op, borrador)).status_code, 404)
        borrador.refresh_from_db()
        self.assertIsNone(borrador.oportunidad_id)
        self.assertEqual(list(Cotizacion.objects.filter(oportunidad=op)), [autorizada])

    def test_otro_vendedor_responde_404(self):
        op = self._op(self.beto, cliente=self.cliente)

        self.assertEqual(self._client(self.ana).get(self._url(op)).status_code, 404)

    def test_autorizada_no_se_liga_ni_sale_disponible(self):
        # #678: ligarla ganaría la oportunidad de un clic y ya no se podría quitar.
        op = self._op(self.ana, cliente=self.cliente)
        autorizada = self._cot(estatus=3)

        self.assertEqual(self._client(self.ana).get(self._url(op)).data["disponibles"], [])
        resp = self._client(self.ana).post(self._url(op), {"cotizaciones": [autorizada.pk]}, format="json")
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertFalse(Cotizacion.objects.filter(oportunidad=op).exists())

    def test_ganada_no_acepta_mas_cotizaciones(self):
        op = self._op(self.ana, cliente=self.cliente)
        self._cot(oportunidad=op, estatus=3)

        resp = self._client(self.ana).post(self._url(op), {"cotizaciones": [self._cot().pk]}, format="json")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("etapa", resp.data)

    def test_admin_liga_la_de_otro_vendedor_y_pasa_al_dueno(self):
        # #679: como en transferir/cotizar, el dueño ve y abre las cotizaciones de su oportunidad.
        op = self._op(self.ana, cliente=self.cliente)
        de_beto = self._cot(vendedor=self.beto)

        resp = self._client(self.jefe).post(self._url(op), {"cotizaciones": [de_beto.pk]}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        de_beto.refresh_from_db()
        self.assertEqual(de_beto.vendedor, self.ana)
        self.assertEqual([c["id"] for c in self._client(self.ana).get(self._url(op)).data["ligadas"]], [de_beto.pk])

    def test_al_quitarla_sigue_siendo_del_dueno_de_la_oportunidad(self):
        # #688: decisión documentada; no se guarda el vendedor anterior.
        op = self._op(self.ana, cliente=self.cliente)
        de_beto = self._cot(vendedor=self.beto)
        self._client(self.jefe).post(self._url(op), {"cotizaciones": [de_beto.pk]}, format="json")

        self.assertEqual(self._client(self.jefe).delete(self._url(op, de_beto)).status_code, 204)

        de_beto.refresh_from_db()
        self.assertEqual((de_beto.oportunidad_id, de_beto.vendedor_id), (None, self.ana.pk))

    def test_body_que_no_es_objeto_responde_400(self):
        # #680: un arreglo, texto o número en el body era 500.
        op = self._op(self.ana, cliente=self.cliente)
        cot = self._cot()

        for body in ([cot.pk], "x", 5):
            resp = self._client(self.ana).post(self._url(op), body, format="json")
            self.assertEqual(resp.status_code, 400, resp.data)
        resp = self._client(self.jefe).post(f"{OPORTUNIDADES_URL}{op.pk}/transferir/", [self.beto.pk], format="json")
        self.assertEqual(resp.status_code, 400, resp.data)

    def test_si_otra_peticion_liga_una_en_medio_no_liga_ninguna(self):
        # #681: entre validar y actualizar, otra petición liga B a otra oportunidad.
        op, otra = self._op(self.ana, cliente=self.cliente), self._op(self.ana, cliente=self.cliente)
        a, b = self._cot(), self._cot()

        def atomic_con_carrera():
            Cotizacion.objects.filter(pk=b.pk).update(oportunidad=otra)
            return transaction.atomic()

        with patch("ventas.api.oportunidades.transaction", SimpleNamespace(atomic=atomic_con_carrera)):
            resp = self._client(self.ana).post(self._url(op), {"cotizaciones": [a.pk, b.pk]}, format="json")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertFalse(Cotizacion.objects.filter(oportunidad=op).exists())
        self.assertEqual(Cotizacion.objects.get(pk=b.pk).oportunidad, otra)

    def test_filas_traen_la_moneda(self):
        # #682: sin moneda el front no distingue MXN de USD.
        usd = Moneda.objects.create(codigo_iso="USD", nombre="Dólar")
        op = self._op(self.ana, cliente=self.cliente)
        self._cot(oportunidad=op, moneda=usd)
        self._cot()

        datos = self._client(self.ana).get(self._url(op)).data

        self.assertEqual([c["moneda"] for c in datos["ligadas"]], ["USD"])
        self.assertEqual([c["moneda"] for c in datos["disponibles"]], [None])

    # -- otra empresa (#683) ---------------------------------------------------

    def test_no_liga_cotizaciones_de_otra_empresa(self):
        op = self._op(self.ana, cliente=self.cliente)
        ajena = Cotizacion.objects.create(empresa=self.otra, vendedor=self.ajeno, cliente=self.cliente_ajeno)

        for user in (self.ana, self.jefe):
            self.assertNotIn(ajena.pk, [c["id"] for c in self._client(user).get(self._url(op)).data["disponibles"]])
            resp = self._client(user).post(self._url(op), {"cotizaciones": [ajena.pk]}, format="json")
            self.assertEqual(resp.status_code, 400, resp.data)
        ajena.refresh_from_db()
        self.assertIsNone(ajena.oportunidad_id)

    def test_oportunidad_de_otra_empresa_responde_404(self):
        op = self._op(self.ajeno, empresa=self.otra, cliente=self.cliente_ajeno)
        ligada = Cotizacion.objects.create(
            empresa=self.otra, vendedor=self.ajeno, cliente=self.cliente_ajeno, oportunidad=op
        )
        libre = Cotizacion.objects.create(empresa=self.otra, vendedor=self.ajeno, cliente=self.cliente_ajeno)

        for user in (self.ana, self.jefe):
            cliente = self._client(user)
            self.assertEqual(cliente.get(self._url(op)).status_code, 404)
            self.assertEqual(cliente.post(self._url(op), {"cotizaciones": [libre.pk]}, format="json").status_code, 404)
            self.assertEqual(cliente.delete(self._url(op, ligada)).status_code, 404)
        self.assertEqual(list(Cotizacion.objects.filter(oportunidad=op)), [ligada])

    def test_consultas_fijas(self):
        op = self._op(self.ana, cliente=self.cliente)
        cliente = self._client(self.ana)
        cliente.get(self._url(op))
        with CaptureQueriesContext(connection) as pocas:
            cliente.get(self._url(op))
        for _ in range(10):
            self._cot(oportunidad=op)
            self._cot()
        with CaptureQueriesContext(connection) as muchas:
            cliente.get(self._url(op))

        self.assertEqual(len(pocas), len(muchas))


class ImportesPedidoFixture:
    """Fixture de EC-784, compartido por las pruebas de importes de ventas, terceros
    (``resumen_comercial``) e IA (``get_last_cliente_compra``): un usuario por perfil
    de contabilidad, cada uno vendedor de un pedido propio, y una segunda empresa con
    su cliente y su pedido. Mixin, no ``TestCase``: se hereda junto con ``TestCase``."""

    @classmethod
    def _usuario(cls, nombre, empresa=None, clave=None, **extra):
        usuario = Usuario.objects.create(
            username=f"{nombre}-ec784", email=f"{nombre}@ec784.test", empresa=empresa, **extra
        )
        if clave:
            rol = Rol.objects.create(
                empresa=empresa, codigo=f"EC784-{nombre}", nombre=clave,
                estatus=Rol.Estatus.ACTIVO, clave_departamento=clave,
            )
            UsuarioRol.objects.create(usuario=usuario, rol=rol, empresa=empresa)
        return usuario

    @classmethod
    def _pedido(cls, empresa, sucursal, cliente, vendedor, folio, gran_total):
        cotizacion = Cotizacion.objects.create(
            empresa=empresa, sucursal=sucursal, cliente=cliente, moneda=cls.moneda, vendedor=vendedor,
        )
        return Pedido.objects.create(
            empresa=empresa, sucursal=sucursal, cliente=cliente, moneda=cls.moneda, cotizacion=cotizacion,
            folio=folio, estatus=3, subtotal=Decimal(gran_total), gran_total=Decimal(gran_total),
            persona_pagos="Pagos", correo_facturas="pagos@ec784.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )

    @classmethod
    def setUpTestData(cls):
        cls.moneda = Moneda.objects.create(codigo_iso="XEC", nombre="Moneda EC-784")
        cls.empresa = Empresa.objects.create(codigo="ec784", razon_social="EC784 SA")
        cls.otra = Empresa.objects.create(codigo="ec784-otra", razon_social="Otra EC784 SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="EC784", nombre="EC784")
        cls.sucursal_otra = Sucursal.objects.create(empresa=cls.otra, codigo="EC784O", nombre="EC784 otra")
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente EC784")
        cls.cliente_otra = Cliente.objects.create(empresa=cls.otra, nombre="Cliente otra EC784")

        cls.sin_permiso = cls._usuario("wms", cls.empresa, "WMS")
        cls.ventas = cls._usuario("ventas", cls.empresa, "VENTAS")
        cls.compras = cls._usuario("compras", cls.empresa, "COMPRAS")
        cls.contabilidad = cls._usuario("conta", cls.empresa, "CONTABILIDAD")
        cls.superusuario = cls._usuario("super", cls.empresa, is_superuser=True)
        cls.superusuario_sin_empresa = cls._usuario("super-se", is_superuser=True)
        cls.admin_empresa = cls._usuario("admin", cls.empresa, is_admin_empresa=True)
        # Perfiles que ven importes / que no, en el orden de los ``subTest``.
        cls.perfiles = (
            (cls.sin_permiso, False), (cls.ventas, True), (cls.compras, True),
            (cls.contabilidad, True), (cls.superusuario, True),
        )
        # Las lecturas de pedidos piden un código R-* (#1740); aquí se prueban importes.
        _lectura_pedidos(cls.sin_permiso, cls.ventas, cls.compras, cls.contabilidad)
        # Cada perfil es vendedor de un pedido propio, para que ``kpis/`` (que sólo
        # cuenta "mis pedidos") tenga algo que mostrar.
        cls.pedidos = {
            usuario.pk: cls._pedido(cls.empresa, cls.sucursal, cls.cliente, usuario, f"EC784-{i}", f"{i}00.00")
            for i, (usuario, _) in enumerate(cls.perfiles, start=1)
        }
        cls.pedido_otra = cls._pedido(
            cls.otra, cls.sucursal_otra, cls.cliente_otra, cls._usuario("ajeno", cls.otra, "VENTAS"),
            "EC784-OTRA", "999.00",
        )

    def _api(self, usuario):
        api = APIClient()
        api.force_authenticate(usuario)
        return api

    def _consultas_de_roles(self, peticion):
        """``(departamento, permisos)``: cuántas consultas de ``peticion()`` leen las claves
        de departamento del usuario (``usuarios_roles``) y cuántas sus permisos efectivos
        (``LecturaPorCodigo``, #1740: roles y overrides en un solo ``UNION`` con
        ``usuarios_permisos``)."""
        with CaptureQueriesContext(connection) as consultas:
            resp = peticion()
        self.assertLess(resp.status_code, 300, getattr(resp, "content", resp))
        de_roles = [q["sql"] for q in consultas.captured_queries if '"usuarios_roles"' in q["sql"]]
        permisos = sum('"usuarios_permisos"' in sql for sql in de_roles)
        return len(de_roles) - permisos, permisos


class ImportesPedidoPorPerfilTests(ImportesPedidoFixture, TestCase):
    """EC-784: una sola regla de importes del pedido —contabilidad de ventas O de
    compras— en el listado, el detalle y ``kpis/``. Ningún perfil cruza de empresa."""

    def test_regla_es_la_union_de_ventas_y_compras(self):
        from seguridad.role_identity import CLAVES_CONTABILIDAD_COMPRAS, CLAVES_CONTABILIDAD_VENTAS
        from ventas.services.pedido_field_filter_service import (
            CLAVES_IMPORTES_PEDIDO,
            puede_ver_contabilidad,
        )

        self.assertEqual(CLAVES_IMPORTES_PEDIDO, CLAVES_CONTABILIDAD_VENTAS | CLAVES_CONTABILIDAD_COMPRAS)
        for usuario, ve in (*self.perfiles, (self.superusuario_sin_empresa, True)):
            with self.subTest(usuario=usuario.username):
                self.assertEqual(puede_ver_contabilidad(usuario), ve)

    def test_claves_no_pasan_de_una_peticion_a_otra(self):
        """La caché de claves vive una petición: con el mismo objeto usuario
        (``force_authenticate`` lo reutiliza), cada petición consulta sus roles una vez."""
        api = self._api(self.compras)
        url = f"{PEDIDOS_URL}{self.pedidos[self.compras.pk].pk}/"
        self.assertEqual([self._consultas_de_roles(lambda: api.get(url)) for _ in range(2)], [(1, 1), (1, 1)])

    def test_rol_quitado_entre_peticiones_se_ve_en_la_siguiente(self):
        """Sin señales ni contadores: un rol quitado (incluso con un ``.delete()`` de
        queryset, que no dispara señales) ya no cuenta en la petición siguiente."""
        usuario = self.sin_permiso
        api = self._api(usuario)
        url = f"{PEDIDOS_URL}{self.pedidos[usuario.pk].pk}/"
        self.assertNotIn("gran_total", api.get(url).data)
        rol = Rol.objects.create(
            empresa=self.empresa, codigo="EC784-INV", nombre="Ventas", estatus=Rol.Estatus.ACTIVO,
            clave_departamento="VENTAS",
        )
        UsuarioRol.objects.create(usuario=usuario, rol=rol, empresa=self.empresa)
        self.assertIn("gran_total", api.get(url).data)
        UsuarioRol.objects.filter(usuario=usuario, rol=rol).delete()
        self.assertNotIn("gran_total", api.get(url).data)
        Rol.objects.filter(pk=rol.pk).update(estatus=Rol.Estatus.INACTIVO)
        UsuarioRol.objects.create(usuario=usuario, rol=rol, empresa=self.empresa)
        self.assertNotIn("gran_total", api.get(url).data)  # rol inactivo

    def test_fuera_de_una_peticion_cada_llamada_consulta(self):
        from seguridad.role_identity import claves_departamento_usuario

        with CaptureQueriesContext(connection) as consultas:
            for _ in range(3):
                self.assertEqual(claves_departamento_usuario(self.compras), {"COMPRAS"})
        self.assertEqual(sum('"usuarios_roles"' in q["sql"] for q in consultas.captured_queries), 3)

    def test_borrar_asignaciones_es_un_solo_delete(self):
        """Sin receptores de señales en ``UsuarioRol``, Django vuelve a borrar por
        queryset con un solo DELETE (``_set_roles`` lo hace en cada edición de roles)."""
        with CaptureQueriesContext(connection) as consultas:
            UsuarioRol.objects.filter(usuario=self.compras).delete()
        self.assertEqual([q["sql"].split()[0] for q in consultas.captured_queries], ["DELETE"])

    def test_claves_del_usuario_se_consultan_una_vez_por_peticion(self):
        """El alcance, la regla de lectura, la de escritura y los documentos del
        detalle comparten las claves de departamento: una sola consulta de roles. Las
        lecturas resuelven además el código de pantalla (#1740) en otra, fija; la
        escritura no lo pide."""
        pedido = self.pedidos[self.compras.pk]
        api = self._api(self.compras)
        url = f"{PEDIDOS_URL}{pedido.pk}/"
        for nombre, peticion, permisos in (
            ("listado", lambda: api.get(f"{PEDIDOS_URL}?q=EC784"), 1),
            ("kpis", lambda: api.get(f"{PEDIDOS_URL}kpis/"), 1),
            ("detalle", lambda: api.get(url), 1),
            ("patch", lambda: api.patch(url, {"oc": "OC-EC784"}, format="json"), 0),
        ):
            with self.subTest(peticion=nombre):
                self.assertEqual(self._consultas_de_roles(peticion), (1, permisos))

    def test_filtro_del_detalle_falla_cerrado(self):
        """Un valor que ``deepcopy`` no puede copiar hacía que el filtro devolviera
        todo sin filtrar; ahora quita los importes igual y no toca el original."""
        import threading

        from ventas.services.pedido_field_filter_service import filtrar_campos_contabilidad_pedido

        data = {
            "id": 1, "gran_total": "10.00", "forma_pago": "03", "no_copiable": threading.Lock(),
            "detalles": [{"id": 2, "precio_unitario": "5.00", "tallas": [{"id": 3, "subtotal_talla": "5.00"}]}],
            "servicios_extras": [{"id": 4, "monto": "1.00"}],
        }
        filtrado = filtrar_campos_contabilidad_pedido(data, self.sin_permiso)
        self.assertNotIn("gran_total", filtrado)
        self.assertNotIn("forma_pago", filtrado)
        self.assertNotIn("precio_unitario", filtrado["detalles"][0])
        self.assertNotIn("subtotal_talla", filtrado["detalles"][0]["tallas"][0])
        self.assertNotIn("monto", filtrado["servicios_extras"][0])
        self.assertEqual(filtrado["detalles"][0]["tallas"][0]["id"], 3)
        # El original queda intacto (el serializer puede volver a leerlo).
        self.assertEqual(data["gran_total"], "10.00")
        self.assertEqual(data["detalles"][0]["tallas"][0]["subtotal_talla"], "5.00")
        self.assertEqual(data["servicios_extras"][0]["monto"], "1.00")
        self.assertIs(filtrar_campos_contabilidad_pedido(data, self.ventas), data)

    def test_detalle_por_perfil(self):
        pedido = next(iter(self.pedidos.values()))
        for usuario, ve in self.perfiles:
            with self.subTest(usuario=usuario.username):
                resp = self._api(usuario).get(f"{PEDIDOS_URL}{pedido.pk}/")
                self.assertEqual(resp.status_code, 200, resp.content)
                for campo in ("subtotal", "gran_total", "importe_iva", "forma_pago"):
                    self.assertEqual(campo in resp.data, ve, campo)

    def _cotizacion_con_importes(self, cotizacion):
        """Importes en cada nivel de ``cotizacion``: cabecera, un renglón con una talla
        y un servicio extra. Devuelve el producto del renglón."""
        Cotizacion.objects.filter(pk=cotizacion.pk).update(
            subtotal="200.00", gran_total="232.00", forma_pago="03", uso_cfdi="G03",
        )
        producto = Producto.objects.create(
            tipo=_tipo_producto(), empresa=self.empresa, nombre="Prenda EC784", codigo="E784",
        )
        renglon = CotizacionDetalle.objects.create(
            cotizacion=cotizacion, producto=producto, precio_unitario="10.00", costo_unitario="4.00",
            subtotal_linea="20.00",
        )
        CotizacionDetalleTalla.objects.create(
            cotizacion_detalle=renglon, talla=Talla.objects.create(nombre="E7"), cantidad=2,
            precio_unitario="10.00", subtotal_talla="20.00",
        )
        CotizacionServicioExtra.objects.create(cotizacion=cotizacion, nombre="Extra EC784", monto="5.00", cantidad=1)
        return producto

    @staticmethod
    def _rutas_de_claves(valor, prefijo=""):
        """Rutas de todas las claves de ``valor`` (dicts y listas anidados)."""
        if isinstance(valor, dict):
            rutas = set()
            for clave, sub in valor.items():
                ruta = f"{prefijo}.{clave}" if prefijo else clave
                rutas |= {ruta} | ImportesPedidoPorPerfilTests._rutas_de_claves(sub, ruta)
            return rutas
        if isinstance(valor, list):
            return set().union(*(ImportesPedidoPorPerfilTests._rutas_de_claves(x, f"{prefijo}[]") for x in valor))
        return set()

    def test_cotizacion_del_pedido_por_perfil(self):
        """``GET /pedidos/{id}/cotizacion/`` (EC-787) sigue la regla de lectura de
        importes del pedido en la cabecera y en cada nivel anidado."""
        pedido = self.pedidos[self.ventas.pk]
        producto = self._cotizacion_con_importes(pedido.cotizacion)
        for usuario, ve in self.perfiles:
            with self.subTest(usuario=usuario.username):
                resp = self._api(usuario).get(f"{PEDIDOS_URL}{pedido.pk}/cotizacion/")
                self.assertEqual(resp.status_code, 200, resp.content)
                data = resp.data
                detalle = data["detalles"][0]
                talla = detalle["tallas"][0]
                servicio = data["servicios_extras"][0]
                for bloque, campo in (
                    (data, "gran_total"), (data, "subtotal"), (data, "forma_pago"),
                    (detalle, "precio_unitario"), (detalle, "subtotal_linea"),
                    (talla, "precio_unitario"), (talla, "subtotal_talla"), (servicio, "monto"),
                ):
                    self.assertEqual(campo in bloque, ve, campo)
                # Lo que no es importe sigue ahí.
                self.assertEqual((detalle["producto"], talla["cantidad"], servicio["nombre"]), (producto.pk, 2, "Extra EC784"))
        for usuario, _ in self.perfiles[:-1]:
            with self.subTest(otra_empresa=usuario.username):
                resp = self._api(usuario).get(f"{PEDIDOS_URL}{self.pedido_otra.pk}/cotizacion/")
                self.assertEqual(resp.status_code, 404)

    def test_cotizacion_del_pedido_no_trae_aprobado_snapshot(self):
        """EC-794: el snapshot de la cotización autorizada lleva todos sus importes y
        el filtro de contabilidad no entra en él. El endpoint no lo devuelve a ningún
        perfil; ``/cotizaciones/{id}/`` lo sigue devolviendo."""
        from ventas.api.serializers import CotizacionFullSerializer

        pedido = self.pedidos[self.ventas.pk]
        cotizacion = pedido.cotizacion
        self._cotizacion_con_importes(cotizacion)
        # El mismo constructor que ``autorizar``, ``aceptar-cambios`` y
        # ``editar-mesa-control``, dos veces, como en una cotización re-autorizada:
        # desde EC-801 (e4cd3c7) la segunda ya no anida la primera.
        vista = CotizacionViewSet()
        for _ in range(2):
            cotizacion.refresh_from_db()
            Cotizacion.objects.filter(pk=cotizacion.pk).update(
                estatus=3, autorizada_at=timezone.now(),
                aprobado_snapshot=vista._snapshot_cotizacion(cotizacion),
            )
        cotizacion.refresh_from_db()
        snapshot = cotizacion.aprobado_snapshot
        self.assertEqual(snapshot["cotizacion"]["gran_total"], "232.00")
        self.assertEqual(snapshot["detalles"][0]["tallas"][0]["precio_unitario"], "10.00")
        self.assertEqual(snapshot["servicios_extras"][0]["monto"], "5.00")
        self.assertNotIn("aprobado_snapshot", snapshot["cotizacion"])

        for usuario, ve in self.perfiles:
            with self.subTest(usuario=usuario.username):
                resp = self._api(usuario).get(f"{PEDIDOS_URL}{pedido.pk}/cotizacion/")
                self.assertEqual(resp.status_code, 200, resp.content)
                self.assertNotIn("aprobado_snapshot", resp.data)
                self.assertNotIn("aprobado_snapshot", resp.content.decode())
                # El resto de la respuesta no cambia.
                self.assertEqual(("gran_total" in resp.data), ve)
                self.assertEqual((resp.data["id"], resp.data["estatus"]), (cotizacion.pk, 3))
                self.assertIsNotNone(resp.data["autorizada_at"])

        # Con importes, la respuesta es la de ``CotizacionFullSerializer`` sin el
        # snapshot: las mismas claves en cada nivel anidado.
        completa = CotizacionFullSerializer(Cotizacion.objects.get(pk=cotizacion.pk)).data
        esperadas = {
            ruta for ruta in self._rutas_de_claves(completa)
            if ruta != "aprobado_snapshot" and not ruta.startswith("aprobado_snapshot.")
        }
        # Y la columna diferida no se vuelve a leer: ninguna consulta la pide. No se
        # fija el número de consultas, que cambia por motivos ajenos (roles, auth).
        with CaptureQueriesContext(connection) as consultas:
            resp = self._api(self.ventas).get(f"{PEDIDOS_URL}{pedido.pk}/cotizacion/")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self._rutas_de_claves(resp.data), esperadas)
        self.assertFalse(
            [q["sql"] for q in consultas.captured_queries if '"aprobado_snapshot"' in q["sql"]],
            "La respuesta leyó la columna diferida aprobado_snapshot",
        )

        resp = self._api(self.superusuario).get(f"{COTIZACIONES_URL}{cotizacion.pk}/")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.data["aprobado_snapshot"], snapshot)

    def test_cotizacion_del_pedido_es_404_sin_cotizacion_visible(self):
        """404 para un pedido sin cotización, para uno dado de baja y para uno cuya
        cotización es de otra empresa: ningún perfil, ni el superusuario, la ve."""
        sin_cotizacion = Pedido.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente, moneda=self.moneda,
            folio="EC794-SINCOT", estatus=3, gran_total=Decimal("1.00"),
        )
        inactivo = self._pedido(self.empresa, self.sucursal, self.cliente, self.ventas, "EC794-BAJA", "1.00")
        Pedido.objects.filter(pk=inactivo.pk).update(activo=False)
        cruzado = self._pedido(self.empresa, self.sucursal, self.cliente, self.ventas, "EC794-CRUZ", "1.00")
        Cotizacion.objects.filter(pk=cruzado.cotizacion_id).update(
            empresa=self.otra, sucursal=self.sucursal_otra, cliente=self.cliente_otra,
        )
        casos = (("sin_cotizacion", sin_cotizacion), ("inactivo", inactivo), ("cotizacion_de_otra_empresa", cruzado))
        for caso, pedido in casos:
            for usuario, _ in self.perfiles:
                with self.subTest(caso=caso, usuario=usuario.username):
                    resp = self._api(usuario).get(f"{PEDIDOS_URL}{pedido.pk}/cotizacion/")
                    self.assertEqual(resp.status_code, 404, resp.content)
        # El pedido cruzado sí es visible: el 404 es por la cotización, no por el pedido.
        self.assertEqual(self._api(self.ventas).get(f"{PEDIDOS_URL}{cruzado.pk}/").status_code, 200)

    def test_detalle_de_otra_empresa_es_404(self):
        for usuario, _ in self.perfiles[:-1]:
            with self.subTest(usuario=usuario.username):
                resp = self._api(usuario).get(f"{PEDIDOS_URL}{self.pedido_otra.pk}/")
                self.assertEqual(resp.status_code, 404)

    def _escritores(self):
        """(usuario, puede escribir importes/recomprar): VER es la unión ventas/compras,
        ESCRIBIR sigue siendo sólo contabilidad de ventas, como en main (EC-784)."""
        return (
            (self.sin_permiso, False), (self.ventas, True), (self.compras, False),
            (self.contabilidad, False), (self.superusuario, True), (self.admin_empresa, True),
        )

    def test_escribir_campos_contables_exige_contabilidad_de_ventas(self):
        pedido = self.pedidos[self.ventas.pk]
        for usuario, puede in self._escritores():
            with self.subTest(usuario=usuario.username):
                api = self._api(usuario)
                pedido.refresh_from_db()
                # Un valor distinto del guardado: reenviar el mismo no cuenta como escribir.
                otra = "01" if pedido.forma_pago != "01" else "03"
                resp = api.patch(f"{PEDIDOS_URL}{pedido.pk}/", {"forma_pago": otra}, format="json")
                self.assertEqual(resp.status_code, 200 if puede else 403, resp.content)
                if not puede:
                    resp = api.patch(f"{PEDIDOS_URL}{pedido.pk}/", {"gran_total": "1.00"}, format="json")
                    self.assertEqual(resp.status_code, 403, resp.content)
        pedido.refresh_from_db()
        # Ningún 403 guardó su 1.00; los PATCH aceptados dejan el total del servidor (#1832:
        # este pedido no tiene renglones ni cargos).
        self.assertEqual(pedido.gran_total, Decimal("0.00"))

    def _eco_contable(self, usuario, pedido):
        """Lo que un formulario reenviaría: los campos contables escribibles tal
        como los devolvió el GET del detalle a ``usuario``."""
        from ventas.services.pedido_field_filter_service import CAMPOS_CONTABILIDAD_PEDIDO

        detalle = self._api(usuario).get(f"{PEDIDOS_URL}{pedido.pk}/").data
        return {c: detalle[c] for c in CAMPOS_CONTABILIDAD_PEDIDO if c in detalle and c != "importe_iva"}

    def test_reenviar_importes_sin_cambio_no_exige_escribirlos(self):
        """Quien ve los importes pero no los escribe (Compras, Contabilidad) puede
        mandarlos de vuelta sin cambio junto con otro campo (EC-784)."""
        pedido = self.pedidos[self.ventas.pk]
        for usuario in (self.compras, self.contabilidad):
            with self.subTest(usuario=usuario.username):
                eco = self._eco_contable(usuario, pedido)
                self.assertIn("gran_total", eco)
                # Mismo valor en otro formato: se compara ya interpretado.
                eco["gran_total"] = str(Decimal(eco["gran_total"]).normalize())
                eco["oc"] = f"OC-{usuario.pk}"
                resp = self._api(usuario).patch(f"{PEDIDOS_URL}{pedido.pk}/", eco, format="json")
                self.assertEqual(resp.status_code, 200, resp.content)
                pedido.refresh_from_db()
                self.assertEqual(
                    (pedido.oc, pedido.gran_total, pedido.forma_pago, pedido.uso_cfdi),
                    (f"OC-{usuario.pk}", Decimal("0.00"), "03", "G03"),  # el total del servidor (#1832)
                )

    def test_cambiar_un_importe_sigue_exigiendo_contabilidad_de_ventas(self):
        pedido = self.pedidos[self.ventas.pk]
        cambios = ({"gran_total": "1.00"}, {"forma_pago": "01"}, {"uso_cfdi": "G01"}, {"anticipo_total": True})
        for usuario in (self.compras, self.contabilidad):
            for cambio in cambios:
                with self.subTest(usuario=usuario.username, cambio=cambio):
                    eco = {**self._eco_contable(usuario, pedido), **cambio}
                    resp = self._api(usuario).patch(f"{PEDIDOS_URL}{pedido.pk}/", eco, format="json")
                    self.assertEqual(resp.status_code, 403, resp.content)
                    self.assertIn(next(iter(cambio)), str(resp.data))
        resp = self._api(self.ventas).patch(f"{PEDIDOS_URL}{pedido.pk}/", {"forma_pago": "01"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        pedido.refresh_from_db()
        # El total, el del servidor (#1832: sin renglones ni cargos), no el 1.00 rechazado.
        self.assertEqual((pedido.forma_pago, pedido.gran_total), ("01", Decimal("0.00")))

    def test_quien_no_ve_importes_no_puede_adivinarlos(self):
        """A quien no ve los importes se le rechaza con sólo mandarlos, aunque
        acierte el valor guardado: un 200 al acertar los delataría."""
        pedido = self.pedidos[self.ventas.pk]
        resp = self._api(self.sin_permiso).patch(
            f"{PEDIDOS_URL}{pedido.pk}/", {"oc": "X", "gran_total": "200.00"}, format="json"
        )
        self.assertEqual(resp.status_code, 403, resp.content)

    def test_recomprar_exige_contabilidad_de_ventas(self):
        pedido = self.pedidos[self.ventas.pk]
        for usuario, puede in self._escritores():
            with self.subTest(usuario=usuario.username):
                antes = Cotizacion.objects.filter(vendedor=usuario).count()
                resp = self._api(usuario).post(f"{PEDIDOS_URL}{pedido.pk}/recomprar/")
                self.assertEqual(resp.status_code, 201 if puede else 403, resp.content)
                self.assertEqual(Cotizacion.objects.filter(vendedor=usuario).count(), antes + int(puede))

    def _filas(self, resp):
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.data["results"] if isinstance(resp.data, dict) else resp.data

    def test_listado_por_perfil_en_todas_sus_variantes(self):
        # ``?q=EC784`` acota a los pedidos de esta prueba (la BD no está vacía).
        variantes = (
            "?q=EC784", "?q=EC784&limit=50", "?q=EC784&mis_pedidos=true", "?q=EC784&estatus=3",
            "?q=EC784&programado=false&sin_clasificar=true", "?q=EC784&ordering=-folio",
        )
        for usuario, ve in self.perfiles:
            for params in variantes:
                with self.subTest(usuario=usuario.username, params=params):
                    filas = self._filas(self._api(usuario).get(f"{PEDIDOS_URL}{params}"))
                    self.assertTrue(filas)
                    for fila in filas:
                        self.assertEqual("subtotal" in fila, ve)
                        self.assertEqual("gran_total" in fila, ve)
                        self.assertIn("piezas", fila)  # el resto del shape no cambia

    def test_listado_no_cruza_de_empresa(self):
        for usuario, _ in self.perfiles[:-1]:
            with self.subTest(usuario=usuario.username):
                ids = {f["id"] for f in self._filas(self._api(usuario).get(f"{PEDIDOS_URL}?q=EC784"))}
                self.assertEqual(ids, {p.pk for p in self.pedidos.values()})

    def test_listado_sin_permiso_no_agrega_consultas(self):
        url = f"{PEDIDOS_URL}?q=EC784"
        self._api(self.ventas).get(url)  # calienta caches de ContentType, etc.
        with CaptureQueriesContext(connection) as con_importes:
            self._api(self.ventas).get(url)
        with CaptureQueriesContext(connection) as sin_importes:
            self._api(self.sin_permiso).get(url)
        self.assertEqual(len(sin_importes), len(con_importes))

    def test_kpis_por_perfil(self):
        for usuario, ve in self.perfiles:
            with self.subTest(usuario=usuario.username):
                resp = self._api(usuario).get(f"{PEDIDOS_URL}kpis/")
                self.assertEqual(resp.status_code, 200, resp.content)
                self.assertIs(resp.data["puede_ver_importes"], ve)
                activos = resp.data["pedidos_activos"]
                # El shape y los conteos no cambian: sólo faltan los importes.
                self.assertEqual(activos["total"], 1)
                self.assertEqual([f["total"] for f in activos["por_moneda"]], [1])
                self.assertEqual(
                    [f["id"] for f in activos["drill_down"]], [self.pedidos[usuario.pk].pk]
                )
                self.assertEqual(all("valor" in f for f in activos["por_moneda"]), ve)
                self.assertEqual(all("gran_total" in f for f in activos["drill_down"]), ve)
                self.assertTrue(all("folio" in f for f in activos["drill_down"]))

    def test_kpis_sin_permiso_no_ordena_por_importe(self):
        # El pedido más viejo pasa a ser el más grande; el nuevo es chico. Por
        # ``-gran_total`` el viejo iría primero y delataría cuál es el mayor.
        viejo = self.pedidos[self.sin_permiso.pk]
        Pedido.objects.filter(pk=viejo.pk).update(gran_total=Decimal("100000.00"))
        nuevo = self._pedido(
            self.empresa, viejo.sucursal, viejo.cliente, self.sin_permiso, "EC784-NUEVO", "1.00",
        )
        drill_down = self._api(self.sin_permiso).get(f"{PEDIDOS_URL}kpis/").data["pedidos_activos"]["drill_down"]
        self.assertEqual([f["id"] for f in drill_down], [nuevo.pk, viejo.pk])
        # Con permiso sigue el orden por importe.
        Pedido.objects.filter(pk__in=[viejo.pk, nuevo.pk]).update(cotizacion=self.pedidos[self.ventas.pk].cotizacion)
        drill_down = self._api(self.ventas).get(f"{PEDIDOS_URL}kpis/").data["pedidos_activos"]["drill_down"]
        self.assertEqual(
            [f["id"] for f in drill_down], [viejo.pk, self.pedidos[self.ventas.pk].pk, nuevo.pk],
        )  # 100000 > 200 > 1

    def test_kpis_sin_empresa_declara_sin_importes(self):
        sin_empresa = self._usuario("se")
        _lectura_pedidos(sin_empresa)  # sin empresa (#1038): se prueba el KPI vacío, no el código
        resp = self._api(sin_empresa).get(f"{PEDIDOS_URL}kpis/")
        self.assertEqual(resp.status_code, 200)
        self.assertIs(resp.data["puede_ver_importes"], False)
        self.assertFalse(resp.data["pedidos_activos"]["disponible"])

    def test_kpis_no_cuentan_pedidos_de_otra_empresa(self):
        # El superusuario sin empresa sólo ve los pedidos de los que es vendedor:
        # ninguno aquí, aunque haya pedidos de dos empresas.
        resp = self._api(self.superusuario_sin_empresa).get(f"{PEDIDOS_URL}kpis/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["pedidos_activos"]["total"], 0)


class _PedidosModoServidorBase:
    """Fixtures de EC-782: dos empresas, dos monedas y pedidos que cubren cada filtro.

    ``admin`` ve importes (admin de empresa); ``sin_importes`` es de la misma empresa
    sin roles, así que no los ve (``puede_ver_contabilidad``).
    """

    @classmethod
    def setUpTestData(cls):
        cls.mxn = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.usd = Moneda.objects.create(codigo_iso="USD", nombre="Dólar")
        cls.empresa = Empresa.objects.create(codigo="acme-782", razon_social="ACME 782 SA")
        cls.empresa_b = Empresa.objects.create(codigo="globex-782", razon_social="Globex 782 SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="A782", nombre="Matriz")
        cls.sucursal_b = Sucursal.objects.create(empresa=cls.empresa_b, codigo="B782", nombre="Globex")
        cls.admin = Usuario.objects.create(
            username="adm@acme-782.test", email="adm@acme-782.test", empresa=cls.empresa, is_admin_empresa=True,
        )
        cls.sin_importes = Usuario.objects.create(
            username="wms@acme-782.test", email="wms@acme-782.test", empresa=cls.empresa,
        )
        cls.admin_b = Usuario.objects.create(
            username="adm@globex-782.test", email="adm@globex-782.test", empresa=cls.empresa_b, is_admin_empresa=True,
        )
        cls.ana = Usuario.objects.create(
            username="ana@acme-782.test", email="ana@acme-782.test", empresa=cls.empresa,
            first_name="Ana", last_name="Zapata",
        )
        cls.beto = Usuario.objects.create(
            username="beto@acme-782.test", email="beto@acme-782.test", empresa=cls.empresa,
            first_name="Beto", last_name="Arce",
        )
        # El código de la pantalla de cada uno (#1740): WMS y los vendedores.
        _lectura_pedidos(cls.sin_importes, clave="R-WMS-PEDIDOS")
        _lectura_pedidos(cls.ana, cls.beto)
        cls.cliente_a = Cliente.objects.create(empresa=cls.empresa, nombre="Alfa", razon_social="Alfa SA")
        cls.cliente_b = Cliente.objects.create(empresa=cls.empresa, nombre="Beta", razon_social="")
        cls.cliente_globex = Cliente.objects.create(empresa=cls.empresa_b, nombre="Secreto", razon_social="Secreto SA")
        cls.talla = Talla.objects.create(nombre="M")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera", codigo="P782")

        confirmado_oct = timezone.make_aware(datetime(2026, 10, 20, 12, 0))
        # p1: MXN, Alfa, Ana, A, confirmado en octubre, 60 piezas (10 de muestra), 30 programadas.
        cls.p1 = cls._pedido(
            "P-782-1", cls.cliente_a, cls.mxn, vendedor=cls.ana, clasificacion="A", subtotal="5000", gran_total="5800",
            fecha_confirmacion=confirmado_oct, creado=datetime(2026, 9, 5, 10, 0), tallas=[(50, False), (10, True)],
            programaciones=[{"destino": "EMBARQUE", "cantidad": 20}, {"destino": "BORDADO", "cantidad": 10}],
        )
        # p2: USD, Beta, Beto, B, por confirmar, 5 piezas, todas de muestra, 5 programadas.
        cls.p2 = cls._pedido(
            "P-782-2", cls.cliente_b, cls.usd, vendedor=cls.beto, clasificacion="B", subtotal="20000", gran_total="23200",
            creado=datetime(2026, 10, 1, 9, 0), tallas=[(5, True)],
            programaciones=[{"destino": "EMBARQUE", "cantidad": 5}],
        )
        # p3: MXN, Alfa, sin cotización (sin vendedor), sin clasificar, por confirmar, 600 piezas.
        cls.p3 = cls._pedido(
            "P-782-3", cls.cliente_a, cls.mxn, subtotal="150000", gran_total="174000",
            creado=datetime(2026, 10, 31, 23, 30), tallas=[(600, False)],
        )
        # p4: cancelado, MXN, Beta, Ana, confirmado: fuera de los KPIs.
        cls.p4 = cls._pedido(
            "P-782-4", cls.cliente_b, cls.mxn, vendedor=cls.ana, clasificacion="A", subtotal="100", gran_total="116",
            fecha_confirmacion=confirmado_oct, creado=datetime(2026, 8, 1, 9, 0), estatus=Pedido.ESTATUS_CANCELADO,
        )
        # Otra empresa: nunca aparece.
        cls.p_globex = Pedido.objects.create(
            empresa=cls.empresa_b, sucursal=cls.sucursal_b, cliente=cls.cliente_globex, moneda=cls.mxn,
            folio="G-782-1", persona_pagos="P", correo_facturas="p@globex.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03", clasificacion="C", subtotal="999", gran_total="999",
            fecha_confirmacion=confirmado_oct, estatus=3,
        )

    @classmethod
    def _pedido(cls, folio, cliente, moneda, vendedor=None, clasificacion=None, subtotal="0", gran_total="0",
                fecha_confirmacion=None, creado=None, tallas=(), programaciones=None, estatus=3):
        cot = None
        if vendedor is not None:
            cot = Cotizacion.objects.create(
                empresa=cls.empresa, sucursal=cls.sucursal, cliente=cliente, moneda=moneda, vendedor=vendedor,
            )
        pedido = Pedido.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, cliente=cliente, cotizacion=cot, moneda=moneda,
            folio=folio, persona_pagos="P", correo_facturas="p@acme-782.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03", clasificacion=clasificacion, estatus=estatus,
            subtotal=Decimal(subtotal), gran_total=Decimal(gran_total), fecha_confirmacion=fecha_confirmacion,
            programacion_conf={"programaciones": programaciones} if programaciones else {},
        )
        for cantidad, muestra in tallas:
            det = PedidoDetalle.objects.create(
                pedido=pedido, producto=None if muestra else cls.producto,
                producto_nombre_externo="Muestra" if muestra else None,
            )
            PedidoDetalleTalla.objects.create(pedido_detalle=det, talla=cls.talla, cantidad=cantidad)
        if creado:
            Pedido.objects.filter(pk=pedido.pk).update(created_at=timezone.make_aware(creado))
        return pedido

    def _api(self, user):
        api = APIClient()
        api.force_authenticate(user)
        return api

    def _get(self, url, params=None, user=None):
        return self._api(user or self.admin).get(url, params or {})

    def _ids(self, params, user=None, url=PEDIDOS_URL):
        resp = self._get(url, params, user)
        self.assertEqual(resp.status_code, 200, resp.content)
        filas = resp.data["results"] if isinstance(resp.data, dict) else resp.data
        return [f["id"] for f in filas]


class PedidoListadoFiltrosColumnaTests(_PedidosModoServidorBase, TestCase):
    """EC-782: filtros de columna de Mesa de Control y Compras › Pedidos en el servidor."""

    def test_filtros(self):
        p1, p2, p3, p4 = self.p1.pk, self.p2.pk, self.p3.pk, self.p4.pk
        casos = [
            ({}, [p1, p2, p3, p4]),
            ({"moneda": self.usd.pk}, [p2]),
            ({"moneda": 999999999}, []),
            ({"clasificacion": "A"}, [p1, p4]),
            ({"clasificacion": "a,b"}, [p1, p2, p4]),
            ({"confirmado": "true"}, [p1, p4]),
            ({"confirmado": "false"}, [p2, p3]),
            ({"mes": "2026-10"}, [p2, p3]),  # p3: 31 oct 23:30 en México (ya 1 nov en UTC)
            ({"mes": "2026-09"}, [p1]),
            ({"mes_confirmacion": "2026-10"}, [p1, p4]),
            ({"mes_confirmacion": "sin_confirmar"}, [p2, p3]),
            ({"piezas_min": "1", "piezas_max": "51"}, [p2]),  # máximo exclusivo
            ({"piezas_min": "51", "piezas_max": "501"}, [p1]),
            ({"piezas_min": "501"}, [p3]),
            ({"piezas_max": "1"}, [p4]),
            ({"subtotal_max": "10000"}, [p1, p4]),
            ({"subtotal_min": "10000", "subtotal_max": "100000"}, [p2]),
            ({"gran_total_min": "100000"}, [p3]),
            ({"muestras": "con"}, [p1, p2]),
            ({"muestras": "solo"}, [p2]),
            ({"muestras": "sin"}, [p3, p4]),
            ({"con_muestras": "true"}, [p1, p2]),  # el filtro previo sigue igual
            ({"cliente": self.cliente_a.pk, "confirmado": "false", "moneda": self.mxn.pk}, [p3]),
            ({"vendedor": self.ana.pk, "estatus": "3"}, [p1]),
        ]
        for params, esperado in casos:
            with self.subTest(params=params):
                self.assertEqual(sorted(self._ids(params)), sorted(esperado))

    def test_invalidos_responden_400(self):
        for params in (
            {"moneda": "x"}, {"clasificacion": "Z"}, {"clasificacion": ","}, {"confirmado": "quizas"},
            {"mes": "2026-13"}, {"mes": "octubre"}, {"mes_confirmacion": "nunca"}, {"piezas_min": "abc"},
            {"mes": "0000-01"}, {"mes_confirmacion": "0000-01"},  # año 0: antes 500 (#1504)
            {"piezas_max": "NaN"}, {"subtotal_min": "1e"}, {"muestras": "todas"},
        ):
            with self.subTest(params=params):
                resp = self._get(PEDIDOS_URL, params)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(set(resp.json()), {next(iter(params))})

    def test_mes_invalido_responde_400_en_lista(self):
        """#1744: ``mes`` y ``mes_confirmacion`` responden el 400 en lista, como los demás
        filtros (``error_de_parametro``); antes era texto suelto."""
        for url in (PEDIDOS_URL, f"{PEDIDOS_URL}exportar/", f"{PEDIDOS_URL}kpis-mesa/"):
            for params, esperado in (
                ({"mes": "2026-13"}, {"mes": ["Formato AAAA-MM."]}),
                ({"mes_confirmacion": "nunca"}, {"mes_confirmacion": ["Formato AAAA-MM o sin_confirmar."]}),
            ):
                with self.subTest(url=url, params=params):
                    resp = self._get(url, params)
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertEqual(resp.json(), esperado)

    def test_importe_fuera_de_rango_responde_400(self):
        """Más dígitos o decimales que ``subtotal``/``gran_total`` (10, 2) → 400, no un
        500 de Postgres (``value overflows numeric format``)."""
        for url in (PEDIDOS_URL, f"{PEDIDOS_URL}exportar/", f"{PEDIDOS_URL}kpis-mesa/"):
            for params in ({"gran_total_max": "1e999999"}, {"gran_total_min": "-1e999999"},
                           {"subtotal_min": "100000000"}, {"subtotal_max": "1.234"}):
                with self.subTest(url=url, params=params):
                    resp = self._get(url, params)
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertEqual(set(resp.json()), {next(iter(params))})
                    # Un mensaje en lista, como ``piezas_*`` y los demás filtros (#1627).
                    self.assertIsInstance(resp.json()[next(iter(params))], list)
                    self.assertEqual(len(resp.json()[next(iter(params))]), 1)
        # El máximo representable sigue valiendo.
        self.assertEqual(self._get(PEDIDOS_URL, {"gran_total_max": "99999999.99"}).status_code, 200)

    def test_piezas_solo_enteros(self):
        """``piezas`` es entero: una fracción → 400, sin truncar (``piezas_max=0.5`` se
        volvía ``piezas < 0`` y dejaba fuera los pedidos de 0 piezas)."""
        for url in (PEDIDOS_URL, f"{PEDIDOS_URL}exportar/", f"{PEDIDOS_URL}kpis-mesa/"):
            for params in ({"piezas_max": "0.5"}, {"piezas_min": "1.5"}, {"piezas_min": "1.0"}, {"piezas_max": "1e3"},
                           {"piezas_min": "1_0"}, {"piezas_max": "+5"}, {"piezas_min": "٣"}):  # EC-829
                with self.subTest(url=url, params=params):
                    resp = self._get(url, params)
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertEqual(set(resp.json()), {next(iter(params))})
        self.assertEqual(self._ids({"piezas_max": "1"}), [self.p4.pk])
        self.assertEqual(sorted(self._ids({"piezas_min": " -5 "})), sorted([self.p1.pk, self.p2.pk, self.p3.pk, self.p4.pk]))
        # EC-829: solo espacios Unicode es ausente en las tres acciones (antes 400 en
        # pedidos/ y exportar/, 200 sin filtrar en kpis-mesa/).
        todos = sorted([self.p1.pk, self.p2.pk, self.p3.pk, self.p4.pk])
        for url in (PEDIDOS_URL, f"{PEDIDOS_URL}exportar/", f"{PEDIDOS_URL}kpis-mesa/"):
            with self.subTest(url=url):
                self.assertEqual(self._get(url, {"piezas_min": " "}).status_code, 200)
        self.assertEqual(sorted(self._ids({"piezas_min": " "})), todos)
        self.assertEqual(self._get(PEDIDOS_URL, {"piezas_min": " 5"}).status_code, 400)
        # EC-829: piezas_* admiten signo; los ids no.
        self.assertEqual(sorted(self._ids({"piezas_min": "-5"})), sorted([self.p1.pk, self.p2.pk, self.p3.pk, self.p4.pk]))
        self.assertEqual(self._get(PEDIDOS_URL, {"cliente": "-5"}).status_code, 400)

    def test_sin_permiso_de_importes_se_ignoran_los_rangos_de_importe(self):
        """Contar las filas de un rango dejaría deducir el importe oculto."""
        todos = sorted(self._ids({}, self.sin_importes))
        self.assertEqual(len(todos), 4)
        for params in ({"subtotal_max": "1"}, {"gran_total_min": "1000000"}, {"gran_total_min": "no-numero"}):
            with self.subTest(params=params):
                self.assertEqual(sorted(self._ids(params, self.sin_importes)), todos)
        # Los demás filtros sí le aplican.
        self.assertEqual(self._ids({"moneda": self.usd.pk}, self.sin_importes), [self.p2.pk])

    def test_otra_empresa_no_ve_nada(self):
        self.assertEqual(self._ids({"clasificacion": "A,B,C"}, self.admin_b), [self.p_globex.pk])
        self.assertEqual(self._ids({"clasificacion": "C"}), [])

    def test_el_detalle_no_se_filtra(self):
        resp = self._get(f"{PEDIDOS_URL}{self.p1.pk}/", {"moneda": 999999999, "muestras": "sin", "piezas_min": "9999"})
        self.assertEqual(resp.status_code, 200, resp.content)

    def test_sin_consultas_por_fila(self):
        params = {"muestras": "con", "piezas_min": "0", "confirmado": "true", "limit": 50}
        self._get(PEDIDOS_URL, params)
        with CaptureQueriesContext(connection) as antes:
            self._get(PEDIDOS_URL, params)
        for i in range(4):
            self._pedido(f"P-782-X{i}", self.cliente_a, self.mxn, vendedor=self.ana,
                         fecha_confirmacion=timezone.now(), tallas=[(i + 1, True)])
        with CaptureQueriesContext(connection) as despues:
            resp = self._get(PEDIDOS_URL, params)
        self.assertEqual(resp.data["count"], 5)
        self.assertEqual(len(despues), len(antes))

    def test_moneda_codigo_en_cada_fila(self):
        """EC-1149: el código ISO junto al id, paginado o no. No es un importe: también
        lo recibe quien no los ve."""
        esperado = {self.p1.pk: "MXN", self.p2.pk: "USD", self.p3.pk: "MXN", self.p4.pk: "MXN"}
        for user in (self.admin, self.sin_importes):
            for params in ({}, {"limit": 50}):
                with self.subTest(user=user.email, params=params):
                    data = self._get(PEDIDOS_URL, params, user).json()
                    filas = data["results"] if params else data
                    self.assertEqual({f["id"]: f["moneda_codigo"] for f in filas}, esperado)
                    self.assertEqual({f["id"]: f["moneda"] for f in filas}[self.p2.pk], self.usd.pk)
                    for importe in ("subtotal", "gran_total"):
                        self.assertEqual({importe in f for f in filas}, {user == self.admin})

    def test_moneda_codigo_nulo_y_en_el_schema(self):
        """``Pedido.moneda`` es obligatoria: el null sólo se prueba en el serializer."""
        from drf_spectacular.generators import SchemaGenerator
        from ventas.api.parcialidades import PedidoParcialidadSerializer
        from ventas.api.serializers import PedidoListSerializer

        componentes = SchemaGenerator().get_schema(request=None, public=True)["components"]["schemas"]
        for serializer, componente in (
            (PedidoListSerializer, "PedidoList"), (PedidoParcialidadSerializer, "PedidoParcialidad"),
        ):
            with self.subTest(componente=componente):
                campo = serializer().fields["moneda_codigo"]
                self.assertTrue(campo.read_only)
                self.assertIsNone(campo.get_attribute(SimpleNamespace(moneda_codigo=None)))
                esquema = componentes[componente]["properties"]["moneda_codigo"]
                self.assertEqual((esquema["type"], esquema["nullable"], esquema["readOnly"]), ("string", True, True))

    def test_schema_publica_los_filtros(self):
        from drf_spectacular.generators import SchemaGenerator

        operacion = SchemaGenerator().get_schema(request=None, public=True)["paths"][PEDIDOS_URL]["get"]
        nombres = {p["name"] for p in operacion["parameters"]}
        self.assertLessEqual({
            "moneda", "clasificacion", "confirmado", "mes", "mes_confirmacion", "piezas_min", "piezas_max",
            "subtotal_min", "subtotal_max", "gran_total_min", "gran_total_max", "muestras",
        }, nombres)


class PedidoListadoOrdenColumnasTests(_PedidosModoServidorBase, TestCase):
    """EC-782: ``?ordering=`` por piezas, piezas programadas, surtidas, vendedor e
    importes; los importes sólo para quien los ve."""

    def _orden(self, ordering, user=None, **extra):
        return self._ids({"ordering": ordering, **extra}, user)

    def test_fecha_confirmacion_deja_los_sin_confirmar_al_final(self):
        # #1194: en Postgres un DESC pone los NULL primero y tapaba las confirmaciones recientes.
        for ordering in ("fecha_confirmacion", "-fecha_confirmacion"):
            with self.subTest(ordering=ordering):
                ids = self._orden(ordering)
                self.assertEqual(set(ids[:2]), {self.p1.pk, self.p4.pk})  # los confirmados, en ambos sentidos
                self.assertEqual(set(ids[2:]), {self.p2.pk, self.p3.pk})

    def test_orden_por_columnas_anotadas(self):
        p1, p2, p3, p4 = self.p1.pk, self.p2.pk, self.p3.pk, self.p4.pk
        casos = [
            ("piezas", [p4, p2, p1, p3]),
            ("-piezas", [p3, p1, p2, p4]),
            # p1: 30, p2: 5, p3 y p4: 0 (desempate por id en la dirección del primer campo).
            ("-piezas_programadas", [p1, p2, p4, p3]),
            ("piezas_programadas", [p3, p4, p2, p1]),
            # Ana Zapata (p1, p4), Beto Arce (p2); sin vendedor (p3) al final en ambos sentidos.
            ("vendedor_nombre", [p1, p4, p2, p3]),
            ("-vendedor_nombre", [p2, p4, p1, p3]),
            ("subtotal", [p4, p1, p2, p3]),
            ("-gran_total", [p3, p2, p1, p4]),
        ]
        for ordering, esperado in casos:
            with self.subTest(ordering=ordering):
                self.assertEqual(self._orden(ordering), esperado)

    def test_piezas_surtidas_ordena(self):
        resp = self._get(PEDIDOS_URL, {"ordering": "-piezas_surtidas"})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertTrue(all(f["piezas_surtidas"] == 0 for f in resp.json()))

    def test_sin_permiso_de_importes_se_ignora_el_orden_por_importe(self):
        """Mismo orden que sin ``?ordering=`` (más reciente primero): ordenar por un
        importe oculto lo dejaría deducir (#837)."""
        por_defecto = self._ids({}, self.sin_importes)
        for ordering in ("gran_total", "-subtotal", "-gran_total,folio"):
            with self.subTest(ordering=ordering):
                esperado = por_defecto if "folio" not in ordering else self._orden("folio", self.sin_importes)
                self.assertEqual(self._orden(ordering, self.sin_importes), esperado)
        # Las demás columnas sí.
        self.assertEqual(self._orden("-piezas", self.sin_importes), self._orden("-piezas"))

    def test_paginas_sin_repetidos(self):
        vistos = []
        for offset in range(0, 4, 2):
            resp = self._get(PEDIDOS_URL, {"ordering": "piezas_programadas", "limit": 2, "offset": offset})
            self.assertEqual(resp.data["count"], 4)
            vistos += [f["id"] for f in resp.data["results"]]
        self.assertEqual(sorted(vistos), sorted([self.p1.pk, self.p2.pk, self.p3.pk, self.p4.pk]))

    def test_en_el_detalle_y_los_kpis_se_ignora(self):
        resp = self._get(f"{PEDIDOS_URL}{self.p1.pk}/", {"ordering": "-piezas_programadas"})
        self.assertEqual(resp.status_code, 200, resp.content)
        resp = self._get(f"{PEDIDOS_URL}kpis/", {"ordering": "vendedor_nombre"})
        self.assertEqual(resp.status_code, 200, resp.content)


class PedidoExportarTests(_PedidosModoServidorBase, TestCase):
    """EC-782: ``pedidos/exportar/`` = el conjunto filtrado completo, sin paginar,
    con las mismas reglas de alcance e importes que el listado."""

    URL = f"{PEDIDOS_URL}exportar/"

    def test_mismos_filtros_y_orden_que_el_listado(self):
        for params in ({}, {"confirmado": "false"}, {"muestras": "con", "ordering": "-piezas"}, {"search": "782-3"}):
            with self.subTest(params=params):
                listado = self._ids(params)
                resp = self._get(self.URL, {**params, "limit": 1})  # ``limit`` no pagina aquí
                self.assertEqual(resp.status_code, 200, resp.content)
                self.assertEqual([f["id"] for f in resp.json()], listado)

    def test_columnas(self):
        fila = next(f for f in self._get(self.URL).json() if f["id"] == self.p2.pk)
        self.assertEqual(fila["folio"], "P-782-2")
        self.assertEqual(fila["estatus_display"], "AUTORIZADA")
        self.assertEqual(fila["moneda_codigo"], "USD")
        self.assertEqual(fila["piezas"], 5)
        self.assertEqual(fila["vendedor_nombre"], "Beto Arce")
        self.assertEqual(Decimal(str(fila["gran_total"])), Decimal("23200"))

    def test_sin_permiso_no_trae_importes_ni_filtra_por_ellos(self):
        filas = self._get(self.URL, {"gran_total_min": "1000000", "ordering": "-gran_total"}, self.sin_importes).json()
        self.assertEqual(len(filas), 4)
        self.assertTrue(all("gran_total" not in f and "subtotal" not in f for f in filas))

    def test_otra_empresa(self):
        self.assertEqual([f["id"] for f in self._get(self.URL, user=self.admin_b).json()], [self.p_globex.pk])

    def test_una_sola_consulta(self):
        self._get(self.URL)
        with CaptureQueriesContext(connection) as ctx:
            self._get(self.URL, {"ordering": "-piezas_programadas", "muestras": "con"})
        self.assertEqual(len(ctx), 1)


class PedidoKpisMesaTests(_PedidosModoServidorBase, TestCase):
    """EC-782: ``pedidos/kpis-mesa/`` con los filtros del listado; ``total`` excluye
    cancelados y es ``confirmados`` + ``por_confirmar``."""

    URL = f"{PEDIDOS_URL}kpis-mesa/"

    def test_conteos_y_valor_por_moneda(self):
        data = self._get(self.URL).json()
        # p1 (confirmado), p2 y p3 (por confirmar); p4 cancelado fuera.
        self.assertEqual((data["total"], data["confirmados"], data["por_confirmar"]), (3, 1, 2))
        self.assertTrue(data["puede_ver_importes"])
        por_moneda = {f["moneda"]: f for f in data["por_moneda"]}
        self.assertEqual(por_moneda["MXN"]["total"], 2)
        self.assertEqual(Decimal(str(por_moneda["MXN"]["valor"])), Decimal("179800"))  # 5,800 + 174,000
        self.assertEqual(por_moneda["MXN"]["moneda_id"], self.mxn.pk)
        self.assertEqual(Decimal(str(por_moneda["USD"]["valor"])), Decimal("23200"))

    def test_coinciden_con_el_listado_filtrado(self):
        for params in ({}, {"cliente": self.cliente_a.pk}, {"muestras": "con"}, {"mes": "2026-10"},
                       {"search": "782-1"}, {"estatus": "5"}, {"piezas_min": "51"}):
            with self.subTest(params=params):
                filas = self._get(PEDIDOS_URL, params).json()
                vigentes = [f for f in filas if f["estatus"] != Pedido.ESTATUS_CANCELADO]
                data = self._get(self.URL, params).json()
                self.assertEqual(data["total"], len(vigentes))
                self.assertEqual(data["confirmados"], sum(1 for f in vigentes if f["fecha_confirmacion"]))
                self.assertEqual(data["total"], data["confirmados"] + data["por_confirmar"])

    def test_cancelados_cuadran_con_el_count_del_listado(self):
        """``total`` + ``cancelados`` = ``count`` del listado con los mismos filtros; los
        cancelados (estatus 5) no entran en ``total`` ni en ``por_moneda``."""
        # Cancelado en USD (moneda sin vigentes con estos filtros) y uno dado de baja
        # por ``POST /cancelar/`` (``activo=False``): solo con ``?estatus=5`` entra al
        # listado y a los KPIs (#1144), igual que el ``count``.
        self._pedido("P-782-C1", self.cliente_b, self.usd, estatus=Pedido.ESTATUS_CANCELADO, gran_total="999")
        baja = self._pedido("P-782-C2", self.cliente_b, self.mxn, estatus=Pedido.ESTATUS_CANCELADO)
        Pedido.objects.filter(pk=baja.pk).update(activo=False)
        casos = [
            ({}, (3, 2)),                                   # p1, p2, p3 + p4, C1
            ({"confirmado": "false"}, (2, 1)),              # p2, p3 + C1
            ({"confirmado": "true"}, (1, 1)),               # p1 + p4
            ({"cliente": self.cliente_b.pk, "moneda": self.mxn.pk}, (0, 1)),  # p4
            ({"estatus": "5"}, (0, 3)),                     # p4, C1 y C2 (dado de baja)
        ]
        for params, (total, cancelados) in casos:
            with self.subTest(params=params):
                count = self._get(PEDIDOS_URL, {**params, "limit": 1}).json()["count"]
                data = self._get(self.URL, params).json()
                self.assertEqual((data["total"], data["cancelados"]), (total, cancelados))
                self.assertEqual(data["total"] + data["cancelados"], count)
                self.assertEqual(data["total"], data["confirmados"] + data["por_confirmar"])
        data = self._get(self.URL, {"cliente": self.cliente_b.pk, "moneda": self.usd.pk}).json()
        # p2 vigente en USD; C1 (cancelado, $999) no suma al valor.
        self.assertEqual(Decimal(str(data["por_moneda"][0]["valor"])), Decimal("23200"))
        data = self._get(self.URL, {"estatus": "5"}).json()
        self.assertEqual(data["por_moneda"], [])
        self.assertEqual(self._get(self.URL, {"estatus": "5"}, self.sin_importes).json()["cancelados"], 3)

    def test_sin_permiso_sin_valor(self):
        data = self._get(self.URL, {"gran_total_min": "1000000"}, self.sin_importes).json()
        self.assertFalse(data["puede_ver_importes"])
        self.assertEqual(data["total"], 3)  # el rango de importe se ignora
        self.assertTrue(all("valor" not in f for f in data["por_moneda"]))

    def test_otra_empresa_y_sin_empresa(self):
        data = self._get(self.URL, user=self.admin_b).json()
        self.assertEqual((data["total"], data["confirmados"]), (1, 1))
        sin_empresa = Usuario.objects.create(username="se@782.test", email="se@782.test")
        _lectura_pedidos(sin_empresa)  # con el código (#1740), el alcance sigue vacío
        data = self._get(self.URL, user=sin_empresa).json()
        self.assertEqual((data["total"], data["por_moneda"], data["puede_ver_importes"]), (0, [], False))

    def test_invalidos_400(self):
        self.assertEqual(self._get(self.URL, {"clasificacion": "Z"}).status_code, 400)

    def test_kpis_de_mis_pedidos_no_cambian(self):
        """``kpis/`` (EC-420) sigue siendo "mis pedidos" y no lee filtros."""
        data = self._get(f"{PEDIDOS_URL}kpis/", {"cliente": self.cliente_b.pk}, self.ana).json()
        self.assertEqual(data["pedidos_activos"]["total"], 1)  # p1 (p4 cancelado)

    def test_una_consulta_sin_importar_las_filas(self):
        params = {"muestras": "con", "confirmado": "true"}
        self._get(self.URL, params)
        with CaptureQueriesContext(connection) as antes:
            self._get(self.URL, params)
        for i in range(3):
            self._pedido(f"P-782-K{i}", self.cliente_a, self.mxn, fecha_confirmacion=timezone.now(), tallas=[(1, True)])
        with CaptureQueriesContext(connection) as despues:
            data = self._get(self.URL, params).json()
        self.assertEqual(data["total"], 4)
        self.assertEqual(len(despues), len(antes))
        self.assertEqual(len(antes), 1)


class PedidoOpcionesFiltrosTests(_PedidosModoServidorBase, TestCase):
    """EC-782: ``pedidos/opciones/``, en una consulta sobre los pedidos visibles."""

    URL = f"{PEDIDOS_URL}opciones/"

    def test_opciones(self):
        data = self._get(self.URL).json()
        self.assertEqual(data["cliente"], [
            {"value": self.cliente_a.pk, "label": "Alfa SA"},
            {"value": self.cliente_b.pk, "label": "Beta"},  # sin razón social → nombre
        ])
        self.assertEqual(data["vendedor"], [
            {"value": self.ana.pk, "label": "Ana Zapata"},
            {"value": self.beto.pk, "label": "Beto Arce"},
        ])
        self.assertEqual([m["value"] for m in data["mes"]], ["2026-10", "2026-09", "2026-08"])
        self.assertEqual(data["mes"][0]["label"], "Octubre 2026")
        self.assertEqual(data["mes_confirmacion"], [
            {"value": "2026-10", "label": "Octubre 2026"},
            {"value": "sin_confirmar", "label": "Sin confirmar"},
        ])
        self.assertEqual([c["value"] for c in data["clasificacion"]], ["A", "B"])
        self.assertEqual(data["clasificacion"][0]["label"], "A - 2 a 5 días")

    def test_opciones_cliente_con_la_foto_de_su_pedido_mas_reciente(self):
        """#1763: la etiqueta del cliente, la de ``parcialidades/opciones/``: la foto de su
        pedido más reciente del conjunto (razón social y, sin ella, nombre) aunque el
        catálogo cambie después y, vacía, el catálogo (``test_opciones``: el fixture no
        tiene foto). Una opción por cliente; ``test_una_consulta`` sigue en 1."""
        Cliente.objects.filter(pk=self.cliente_a.pk).update(razon_social="Alfa Renombrada SA")
        Pedido.objects.filter(pk=self.p1.pk).update(cliente_razon_social="Alfa Foto Vieja SA")
        Pedido.objects.filter(pk=self.p3.pk).update(cliente_razon_social="Alfa Foto SA")
        Pedido.objects.filter(pk=self.p2.pk).update(cliente_razon_social="Beta Foto Vieja SA")
        # p4 (cancelado, también en el conjunto) es el más reciente de Beta.
        Pedido.objects.filter(pk=self.p4.pk).update(cliente_razon_social=" ", cliente_nombre="Beta Foto")
        self.assertEqual(self._get(self.URL).json()["cliente"], [
            {"value": self.cliente_a.pk, "label": "Alfa Foto SA"},
            {"value": self.cliente_b.pk, "label": "Beta Foto"},
        ])
        # Con ``mis_pedidos`` el conjunto de Beto es sólo p2.
        self.assertEqual(self._get(self.URL, {"mis_pedidos": "true"}, self.beto).json()["cliente"], [
            {"value": self.cliente_b.pk, "label": "Beta Foto Vieja SA"},
        ])

    def test_opciones_moneda(self):
        """#1762: ``moneda`` con la regla de ``parcialidades/opciones/``: ``value`` = id (el
        de ``?moneda=``), ``label`` = código y, si dos comparten código, con su nombre.
        Sólo las de los pedidos visibles; ``test_una_consulta`` sigue en 1."""
        self.assertEqual(self._get(self.URL).json()["moneda"], [
            {"value": self.mxn.pk, "label": "MXN"}, {"value": self.usd.pk, "label": "USD"},
        ])
        privada = Moneda.objects.create(codigo_iso="MXN", nombre="Peso ACME", empresa=self.empresa)
        priv = self._pedido("P-782-PRIV", self.cliente_a, privada)
        self.assertEqual(self._get(self.URL).json()["moneda"], [
            {"value": privada.pk, "label": "MXN (Peso ACME)"},
            {"value": self.mxn.pk, "label": "MXN (Peso)"},
            {"value": self.usd.pk, "label": "USD"},
        ])
        self.assertEqual(self._ids({"moneda": privada.pk}), [priv.pk])
        # La otra empresa sólo ve la suya, sin repetidos ni nombre.
        self.assertEqual(self._get(self.URL, user=self.admin_b).json()["moneda"], [{"value": self.mxn.pk, "label": "MXN"}])

    def test_opciones_incluyen_meses_y_clasificaciones_de_cancelados(self):
        # #1195: un cancelado queda ``activo=False``, pero el filtro «Cancelado» debe poder elegir su mes.
        cancelado = self._pedido(
            "P-782-C9", self.cliente_a, self.mxn, clasificacion="D", creado=datetime(2026, 6, 3, 9, 0),
            estatus=Pedido.ESTATUS_CANCELADO,
        )
        Pedido.objects.filter(pk=cancelado.pk).update(activo=False)
        data = self._get(self.URL).json()
        self.assertIn("2026-06", [m["value"] for m in data["mes"]])
        self.assertIn("D", [c["value"] for c in data["clasificacion"]])
        self.assertEqual(self._ids({"estatus": 5, "mes": "2026-06"}), [cancelado.pk])

    def test_solo_la_empresa_del_usuario(self):
        data = self._get(self.URL, user=self.admin_b).json()
        self.assertEqual(data["cliente"], [{"value": self.cliente_globex.pk, "label": "Secreto SA"}])
        self.assertEqual(data["vendedor"], [])
        self.assertEqual([c["value"] for c in data["clasificacion"]], ["C"])
        self.assertNotIn("Secreto SA", str(self._get(self.URL).json()))
        sin_empresa = Usuario.objects.create(username="se2@782.test", email="se2@782.test")
        _lectura_pedidos(sin_empresa)  # con el código (#1740), el alcance sigue vacío
        data = self._get(self.URL, user=sin_empresa).json()
        self.assertEqual((data["cliente"], data["mes"], data["mes_confirmacion"]), ([], [], []))

    def test_mis_pedidos_y_parametros_no_soportados(self):
        data = self._get(self.URL, {"mis_pedidos": "true"}, self.beto).json()
        self.assertEqual([c["value"] for c in data["cliente"]], [self.cliente_b.pk])
        resp = self._get(self.URL, {"cliente": self.cliente_a.pk})
        self.assertEqual(resp.status_code, 400)

    def test_una_consulta(self):
        self._get(self.URL)
        with CaptureQueriesContext(connection) as ctx:
            self._get(self.URL)
        self.assertEqual(len(ctx), 1)

    def test_acepta_los_parametros_de_drf(self):
        """``?format=json`` es de DRF (negociación de contenido), no un filtro: el
        listado y ``kpis-mesa/`` lo aceptan y ``opciones/`` respondía 400."""
        resp = self._get(self.URL, {"format": "json"})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["cliente"], self._get(self.URL).json()["cliente"])
        self.assertEqual(self._get(self.URL, {"format": "json", "otro": "1"}).status_code, 400)


class _CotizacionesModoServidorBase:
    """Datos de EC-811: dos empresas, un admin y dos vendedores en la A, un admin en
    la B y un usuario sin empresa. ``created_at`` va fijado por cotización para que el
    orden por defecto (más reciente primero) sea predecible."""

    URL = COTIZACIONES_URL

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="ec811-a", razon_social="EC811 A SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="811A", nombre="811A")
        cls.empresa_b = Empresa.objects.create(codigo="ec811-b", razon_social="EC811 B SA")
        cls.sucursal_b = Sucursal.objects.create(empresa=cls.empresa_b, codigo="811B", nombre="811B")
        cls.mxn = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.usd = Moneda.objects.create(codigo_iso="USD", nombre="Dólar")
        cls.acme = Cliente.objects.create(empresa=cls.empresa, nombre="acme", razon_social="ACME SA")
        cls.zeta = Cliente.objects.create(empresa=cls.empresa, nombre="Zeta comercial", razon_social="  ")
        cls.secreto = Cliente.objects.create(empresa=cls.empresa_b, nombre="secreto", razon_social="Secreto SA")
        cls.admin = Usuario.objects.create(
            username="adm@811.test", email="adm@811.test", empresa=cls.empresa, is_admin_empresa=True,
        )
        cls.ana = Usuario.objects.create(username="ana@811.test", email="ana@811.test", empresa=cls.empresa)
        cls.beto = Usuario.objects.create(username="beto@811.test", email="beto@811.test", empresa=cls.empresa)
        cls.admin_b = Usuario.objects.create(
            username="adm-b@811.test", email="adm-b@811.test", empresa=cls.empresa_b, is_admin_empresa=True,
        )
        cls.sin_empresa = Usuario.objects.create(username="se@811.test", email="se@811.test")
        # Lectura del CRM (#1020): los vendedores con el rol de Ventas; el usuario
        # sin empresa con un GRANT sin empresa, para que las pruebas sigan viendo
        # que el alcance por empresa no le devuelve nada.
        rol = _con_claves(
            Rol.objects.create(empresa=cls.empresa, codigo="ventas-811", nombre="Ventas", estatus=Rol.Estatus.ACTIVO),
            CLAVES_LECTURA_VENTAS,
        )
        for vendedor in (cls.ana, cls.beto):
            UsuarioRol.objects.create(usuario=vendedor, rol=rol, empresa=cls.empresa)
        _grant_sin_empresa(cls.sin_empresa, CLAVES_LECTURA_VENTAS)
        cls.base = timezone.make_aware(datetime(2026, 3, 10, 12, 0))
        cls.c = {}
        # nombre: (vendedor, cliente, moneda, estatus, gran_total, horas antes de ``base``)
        datos = {
            "ana_acme_mxn_1": ("ana", "acme", "mxn", 1, "100.00", 1),
            "ana_zeta_usd_2": ("ana", "zeta", "usd", 2, "50.00", 2),
            "ana_sin_cliente_3": ("ana", None, "mxn", 3, "10.00", 3),
            "beto_acme_none_3": ("beto", "acme", None, 3, "7.00", 4),
            "beto_zeta_mxn_4": ("beto", "zeta", "mxn", 4, "20.00", 5),
            "admin_acme_mxn_3": ("admin", "acme", "mxn", 3, "30.00", 6),
        }
        for nombre, (vendedor, cliente, moneda, estatus, total, horas) in datos.items():
            cls.c[nombre] = cls._cotizacion(
                cls.empresa, getattr(cls, vendedor), cliente and getattr(cls, cliente),
                moneda and getattr(cls, moneda), estatus, total, cls.base - timedelta(hours=horas),
            )
        cls.c["b_secreto_mxn_3"] = cls._cotizacion(
            cls.empresa_b, cls.admin_b, cls.secreto, cls.mxn, 3, "999.00", cls.base,
        )

    @classmethod
    def _cotizacion(cls, empresa, vendedor, cliente, moneda, estatus, total, creada):
        sucursal = cls.sucursal if empresa == cls.empresa else cls.sucursal_b
        cot = Cotizacion.objects.create(
            empresa=empresa, sucursal=sucursal, vendedor=vendedor, cliente=cliente, moneda=moneda,
            estatus=estatus, gran_total=Decimal(total),
        )
        Cotizacion.objects.filter(pk=cot.pk).update(created_at=creada)
        cot.refresh_from_db()
        return cot

    def _get(self, url=None, params=None, user=None):
        api = APIClient()
        api.force_authenticate(user or self.admin)
        return api.get(url or self.URL, params or {})

    def _ids(self, params=None, user=None, url=None):
        resp = self._get(url, params, user)
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        return [f["id"] for f in (data["results"] if isinstance(data, dict) else data)]

    def _pks(self, *nombres):
        return [self.c[n].pk for n in nombres]


class CotizacionListadoFiltrosTests(_CotizacionesModoServidorBase, TestCase):
    """EC-811: ``cliente``, ``vendedor``, fechas y ``estatus`` del catálogo, encima del alcance."""

    TODAS_A = (
        "ana_acme_mxn_1", "ana_zeta_usd_2", "ana_sin_cliente_3",
        "beto_acme_none_3", "beto_zeta_mxn_4", "admin_acme_mxn_3",
    )

    def test_sin_filtros_queda_igual(self):
        self.assertEqual(self._ids(), self._pks(*self.TODAS_A))

    def test_cliente_propio_y_sin_cliente(self):
        self.assertEqual(
            self._ids({"cliente": self.acme.pk}), self._pks("ana_acme_mxn_1", "beto_acme_none_3", "admin_acme_mxn_3"),
        )
        self.assertEqual(self._ids({"cliente": "sin_cliente"}), self._pks("ana_sin_cliente_3"))
        # Con el alcance del vendedor: solo las suyas.
        self.assertEqual(self._ids({"cliente": self.acme.pk}, self.ana), self._pks("ana_acme_mxn_1"))

    def test_cliente_ajeno_no_trae_filas(self):
        """Un id de otra empresa o inexistente da ``[]``, nunca 400 (sin oráculo)."""
        for cliente in (self.secreto.pk, 999999):
            with self.subTest(cliente=cliente):
                self.assertEqual(self._ids({"cliente": cliente}), [])
        # El admin de la B tampoco alcanza las de la A por el cliente de la A.
        self.assertEqual(self._ids({"cliente": self.acme.pk}, self.admin_b), [])

    def test_cliente_invalido_400(self):
        for valor in ("abc", "1,2", "Sin cliente", "1.5"):
            with self.subTest(cliente=valor):
                resp = self._get(params={"cliente": valor})
                self.assertEqual(resp.status_code, 400)
                self.assertIn("cliente", resp.json())

    def test_vendedor(self):
        self.assertEqual(self._ids({"vendedor": self.beto.pk}), self._pks("beto_acme_none_3", "beto_zeta_mxn_4"))
        # Un vendedor no ve las de otro aunque lo pida.
        self.assertEqual(self._ids({"vendedor": self.beto.pk}, self.ana), [])
        self.assertEqual(self._ids({"vendedor": self.admin_b.pk}), [])
        self.assertEqual(self._get(params={"vendedor": "x"}).status_code, 400)

    def test_fechas_inclusivas_en_la_medianoche_local(self):
        dia = date(2026, 4, 2)
        medianoche = timezone.make_aware(datetime(2026, 4, 2, 0, 0))
        bordes = {
            "antes": medianoche - timedelta(microseconds=1),
            "inicio": medianoche,
            "fin": medianoche + timedelta(days=1) - timedelta(microseconds=1),
            "despues": medianoche + timedelta(days=1),
        }
        pks = {
            nombre: self._cotizacion(self.empresa, self.admin, self.acme, self.mxn, 1, "1.00", cuando).pk
            for nombre, cuando in bordes.items()
        }
        ids = set(self._ids({"fecha_desde": dia.isoformat(), "fecha_hasta": dia.isoformat()}))
        self.assertEqual(ids, {pks["inicio"], pks["fin"]})
        self.assertEqual(
            set(self._ids({"fecha_desde": dia.isoformat()})) & set(pks.values()),
            {pks["inicio"], pks["fin"], pks["despues"]},
        )
        self.assertEqual(
            set(self._ids({"fecha_hasta": dia.isoformat()})) & set(pks.values()),
            {pks["antes"], pks["inicio"], pks["fin"]},
        )

    def test_fechas_invalidas_o_invertidas_400(self):
        for params in (
            {"fecha_desde": "basura"}, {"fecha_hasta": "2026-13-01"},
            {"fecha_desde": "2026-03-10", "fecha_hasta": "2026-03-09"},
        ):
            with self.subTest(params=params):
                self.assertEqual(self._get(params=params).status_code, 400)

    def test_estatus_del_catalogo(self):
        self.assertEqual(
            self._ids({"estatus": "1,3"}),
            self._pks("ana_acme_mxn_1", "ana_sin_cliente_3", "beto_acme_none_3", "admin_acme_mxn_3"),
        )
        for valor in ("9", "1,9", ",", "abc", "0"):
            with self.subTest(estatus=valor):
                resp = self._get(params={"estatus": valor})
                self.assertEqual(resp.status_code, 400)
                self.assertIn("estatus", resp.json())

    def test_sin_alcance_con_parametros_invalidos_sigue_en_200(self):
        params = {"estatus": "9", "cliente": "abc", "fecha_desde": "basura", "vendedor": "x"}
        resp = self._get(params=params, user=self.sin_empresa)
        self.assertEqual((resp.status_code, resp.json()), (200, []))

    def test_filtros_combinados_y_paginados(self):
        resp = self._get(params={"cliente": self.acme.pk, "estatus": "3", "limit": 1})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["count"], 2)
        self.assertEqual([f["id"] for f in data["results"]], self._pks("beto_acme_none_3"))

    def test_filtros_no_alcanzan_el_detalle(self):
        """El detalle no pasa por los filtros: un parámetro suelto no da 404."""
        pk = self.c["ana_acme_mxn_1"].pk
        resp = self._get(f"{self.URL}{pk}/", {"estatus": "3", "cliente": "sin_cliente"})
        self.assertEqual(resp.status_code, 200)

    def test_mesa_control_aplica_los_mismos_filtros_de_listado(self):
        """``/mesa-control/`` sigue en estatus [2, 5]; los filtros nuevos sólo acotan."""
        self.assertEqual(self._ids(url=MESA_CONTROL_URL), self._pks("ana_zeta_usd_2"))
        self.assertEqual(self._ids({"cliente": self.acme.pk}, url=MESA_CONTROL_URL), [])
        self.assertEqual(self._ids({"estatus": "1"}, url=MESA_CONTROL_URL), [])
        self.assertEqual(self._get(MESA_CONTROL_URL, {"estatus": "9"}).status_code, 400)


class CotizacionOpcionesTests(_CotizacionesModoServidorBase, TestCase):
    """EC-811: ``GET /cotizaciones/opciones/``: clientes del alcance y "Sin cliente"."""

    URL = f"{COTIZACIONES_URL}opciones/"

    def _opciones(self, user=None, params=None):
        resp = self._get(params=params, user=user)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def test_admin_ve_los_clientes_de_su_empresa_y_sin_cliente(self):
        self.assertEqual(self._opciones()["cliente"], [
            {"value": self.acme.pk, "label": "ACME SA", "nombre": "acme"},
            # Razón social en blanco: cae al nombre.
            {"value": self.zeta.pk, "label": "Zeta comercial", "nombre": "Zeta comercial"},
            {"value": "sin_cliente", "label": "Sin cliente"},
        ])

    def test_cada_cliente_lleva_su_contacto_recortado(self):
        """lazzar-erp#478: el buscador del filtro encuentra al cliente por su contacto,
        que la etiqueta (la razón social) ya no muestra."""
        Cliente.objects.filter(pk=self.acme.pk).update(nombre="  Gabriela Hernández ")
        opciones = {o["value"]: o for o in self._opciones()["cliente"]}
        self.assertEqual(opciones[self.acme.pk]["label"], "ACME SA")
        self.assertEqual(opciones[self.acme.pk]["nombre"], "Gabriela Hernández")
        self.assertNotIn("nombre", opciones["sin_cliente"])

    def test_sin_cliente_solo_si_existe_en_el_alcance(self):
        # Beto no tiene cotizaciones sin cliente: no aparece la opción.
        self.assertEqual(
            [o["value"] for o in self._opciones(self.beto)["cliente"]], [self.acme.pk, self.zeta.pk],
        )
        self.assertEqual(
            [o["value"] for o in self._opciones(self.ana)["cliente"]], [self.acme.pk, self.zeta.pk, "sin_cliente"],
        )

    def test_alcance_por_empresa_y_sin_empresa(self):
        self.assertEqual(
            self._opciones(self.admin_b)["cliente"],
            [{"value": self.secreto.pk, "label": "Secreto SA", "nombre": "secreto"}],
        )
        self.assertNotIn("Secreto", str(self._opciones()))
        self.assertEqual(self._opciones(self.sin_empresa), {"cliente": [], "vendedor": [], "moneda": []})

    def test_vendedor_solo_ve_clientes_de_sus_cotizaciones(self):
        solo_admin = Cliente.objects.create(empresa=self.empresa, nombre="Solo admin")
        self._cotizacion(self.empresa, self.admin, solo_admin, self.mxn, 1, "1.00", self.base)
        self.assertNotIn(solo_admin.pk, [o["value"] for o in self._opciones(self.ana)["cliente"]])
        self.assertIn(solo_admin.pk, [o["value"] for o in self._opciones()["cliente"]])

    def test_no_reacciona_a_filtros_y_rechaza_parametros(self):
        for params in ({"estatus": "1"}, {"cliente": self.acme.pk}, {"q": "acme"}, {"otro": "1"}):
            with self.subTest(params=params):
                self.assertEqual(self._get(params=params).status_code, 400)
        # ``?format=json`` es de DRF, no un filtro.
        self.assertEqual(self._opciones(params={"format": "json"}), self._opciones())

    def test_una_consulta_que_no_crece_con_las_filas(self):
        self._opciones()
        with CaptureQueriesContext(connection) as ctx:
            self._opciones()
        self.assertEqual(len(ctx), 1)
        for i in range(5):
            otro = Cliente.objects.create(empresa=self.empresa, nombre=f"Otro {i}")
            self._cotizacion(self.empresa, self.admin, otro, self.mxn, 1, "1.00", self.base)
        with self.assertNumQueries(1):
            self.assertEqual(len(self._opciones()["cliente"]), 8)


class CotizacionKpisTests(_CotizacionesModoServidorBase, TestCase):
    """EC-811: ``GET /cotizaciones/kpis/``: conteos por estatus y ``gran_total`` por
    moneda con los filtros del listado, en una consulta."""

    URL = f"{COTIZACIONES_URL}kpis/"

    def _kpis(self, params=None, user=None):
        resp = self._get(params=params, user=user)
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertIn("generado_en", data)
        return data

    def _moneda(self, moneda, total, gran_total):
        return {"moneda": moneda.codigo_iso if moneda else None, "total": total, "gran_total": gran_total}

    def test_agrupa_por_codigo_aunque_cada_empresa_tenga_su_moneda(self):
        """``Moneda`` es por empresa: dos "MXN" con distinto id son un solo grupo.

        Desde EC-798 (0c9a960) el superusuario solo ve su empresa activa, así que
        las dos "MXN" conviven dentro de la empresa A (la global y la propia) y lo
        de la empresa B (999.00 y la nueva de 1.00) no entra."""
        mxn_propia = Moneda.objects.create(codigo_iso="MXN", nombre="Peso A", empresa=self.empresa)
        self._cotizacion(self.empresa, self.admin, self.acme, mxn_propia, 3, "1.00", self.base)
        mxn_b = Moneda.objects.create(codigo_iso="MXN", nombre="Peso B", empresa=self.empresa_b)
        self._cotizacion(self.empresa_b, self.admin_b, self.secreto, mxn_b, 3, "1.00", self.base)
        superusuario = Usuario.objects.create(
            username="su@811.test", email="su@811.test", is_superuser=True, empresa=self.empresa,
        )
        data = self._kpis(user=superusuario)
        self.assertEqual(data["por_moneda"], [
            self._moneda(self.mxn, 5, "161.00"),
            self._moneda(self.usd, 1, "50.00"),
            self._moneda(None, 1, "7.00"),
        ])
        autorizadas = data["por_estatus"][2]
        self.assertEqual(autorizadas["por_moneda"], [self._moneda(self.mxn, 3, "41.00"), self._moneda(None, 1, "7.00")])
        for bloque in [*data["por_moneda"], *(m for e in data["por_estatus"] for m in e["por_moneda"])]:
            self.assertNotIn("moneda_id", bloque)

    def test_admin_por_estatus_y_por_moneda_con_moneda_nula(self):
        data = self._kpis()
        self.assertEqual(data["total"], 6)
        self.assertEqual(data["por_moneda"], [
            self._moneda(self.mxn, 4, "160.00"),
            self._moneda(self.usd, 1, "50.00"),
            self._moneda(None, 1, "7.00"),
        ])
        self.assertEqual(data["por_estatus"], [
            {"estatus": 1, "estatus_label": "BORRADOR", "total": 1, "por_moneda": [self._moneda(self.mxn, 1, "100.00")]},
            {"estatus": 2, "estatus_label": "EN REVISION", "total": 1, "por_moneda": [self._moneda(self.usd, 1, "50.00")]},
            {"estatus": 3, "estatus_label": "AUTORIZADA", "total": 3, "por_moneda": [
                self._moneda(self.mxn, 2, "40.00"), self._moneda(None, 1, "7.00"),
            ]},
            {"estatus": 4, "estatus_label": "RECHAZADA", "total": 1, "por_moneda": [self._moneda(self.mxn, 1, "20.00")]},
            {"estatus": 5, "estatus_label": "CAMBIOS SOLICITADOS", "total": 0, "por_moneda": []},
        ])

    def test_coincide_con_el_listado_con_los_mismos_filtros(self):
        for params in (
            {}, {"cliente": self.acme.pk}, {"cliente": "sin_cliente"}, {"estatus": "3,4"},
            {"vendedor": self.beto.pk}, {"q": "acme"}, {"fecha_desde": "2026-03-10", "fecha_hasta": "2026-03-10"},
        ):
            with self.subTest(params=params):
                data = self._kpis(params)
                self.assertEqual(data["total"], len(self._ids(params, url=COTIZACIONES_URL)))
                self.assertEqual(sum(e["total"] for e in data["por_estatus"]), data["total"])
                self.assertEqual(sum(m["total"] for m in data["por_moneda"]), data["total"])

    def test_respeta_los_filtros(self):
        data = self._kpis({"cliente": self.acme.pk})
        self.assertEqual(data["por_moneda"], [self._moneda(self.mxn, 2, "130.00"), self._moneda(None, 1, "7.00")])
        data = self._kpis({"estatus": "5"})
        self.assertEqual((data["total"], data["por_moneda"]), (0, []))
        self.assertEqual([e["total"] for e in data["por_estatus"]], [0, 0, 0, 0, 0])

    def test_vendedor_contra_admin_y_otra_empresa(self):
        ana = self._kpis(user=self.ana)
        self.assertEqual(ana["total"], 3)
        self.assertEqual(ana["por_moneda"], [self._moneda(self.mxn, 2, "110.00"), self._moneda(self.usd, 1, "50.00")])
        # Pedir las de otro vendedor no amplía el alcance.
        self.assertEqual(self._kpis({"vendedor": self.beto.pk}, self.ana)["total"], 0)
        otra = self._kpis(user=self.admin_b)
        self.assertEqual((otra["total"], otra["por_moneda"]), (1, [self._moneda(self.mxn, 1, "999.00")]))
        self.assertEqual(self._kpis({"cliente": self.acme.pk}, self.admin_b)["total"], 0)
        self.assertEqual(self._kpis({"cliente": self.secreto.pk})["total"], 0)

    def test_sin_empresa_en_cero_aun_con_parametros_invalidos(self):
        for params in ({}, {"estatus": "9", "cliente": "abc"}):
            with self.subTest(params=params):
                data = self._kpis(params, self.sin_empresa)
                self.assertEqual((data["total"], data["por_moneda"]), (0, []))
                self.assertEqual([e["total"] for e in data["por_estatus"]], [0, 0, 0, 0, 0])

    def test_parametros_invalidos_400(self):
        for params in (
            {"ordering": "id"}, {"limit": "10"}, {"offset": "0"}, {"otro": "1"},
            {"estatus": "9"}, {"cliente": "abc"}, {"fecha_desde": "basura"},
        ):
            with self.subTest(params=params):
                self.assertEqual(self._get(params=params).status_code, 400)
        self.assertEqual(self._get(params={"format": "json"}).status_code, 200)

    def test_una_consulta_que_no_crece_con_las_filas(self):
        self._kpis()
        with self.assertNumQueries(1):
            self._kpis()
        for i in range(6):
            self._cotizacion(self.empresa, self.ana, self.acme, (self.mxn, self.usd, None)[i % 3], 5, "1.00", self.base)
        with self.assertNumQueries(1):
            self.assertEqual(self._kpis()["total"], 12)


class CotizacionTableroTests(_CotizacionesModoServidorBase, TestCase):
    """EC-811: ``GET /cotizaciones/tablero/``: las primeras N de cada estatus con su
    total, idénticas (ids, orden y filas) a ``?estatus=N&limit=N`` del listado."""

    URL = f"{COTIZACIONES_URL}tablero/"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        # Columna 5 con más filas que ``por_columna``: un empate de ``created_at``
        # (decide ``-id``) y una sin ``created_at`` (va al final, ``nulls_last``).
        cls.col5 = []
        for i, horas in enumerate((10, 11, 11, 12, 13, 14, None)):
            creada = cls.base - timedelta(hours=horas) if horas is not None else None
            cot = cls._cotizacion(cls.empresa, cls.ana, cls.acme, cls.mxn, 5, f"{i + 1}.00", cls.base)
            Cotizacion.objects.filter(pk=cot.pk).update(created_at=creada)
            cls.col5.append(cot.pk)

    def _tablero(self, params=None, user=None):
        resp = self._get(params=params, user=user)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def _listado(self, params, user=None):
        resp = self._get(COTIZACIONES_URL, params, user)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def test_cinco_columnas_con_su_total_y_en_cero(self):
        data = self._tablero()
        self.assertEqual(data["por_columna"], 20)
        self.assertEqual(
            [(c["estatus"], c["estatus_label"], c["total"], len(c["results"])) for c in data["columnas"]],
            [(1, "BORRADOR", 1, 1), (2, "EN REVISION", 1, 1), (3, "AUTORIZADA", 3, 3),
             (4, "RECHAZADA", 1, 1), (5, "CAMBIOS SOLICITADOS", 7, 7)],
        )
        vacio = self._tablero({"cliente": "sin_cliente"})
        self.assertEqual([c["total"] for c in vacio["columnas"]], [0, 0, 1, 0, 0])
        self.assertEqual([c["results"] for c in vacio["columnas"] if c["estatus"] != 3], [[], [], [], []])

    def test_columnas_identicas_al_listado(self):
        """Mismos ids, mismo orden y mismas filas que ``?estatus=N&limit=N`` con los
        mismos filtros; ``total`` = ``count`` del listado."""
        for por_columna in (1, 3, 20):
            for filtros in ({}, {"cliente": self.acme.pk}, {"q": "acme"}, {"vendedor": self.ana.pk}):
                with self.subTest(por_columna=por_columna, filtros=filtros):
                    data = self._tablero({**filtros, "por_columna": por_columna})
                    for columna in data["columnas"]:
                        listado = self._listado({**filtros, "estatus": columna["estatus"], "limit": por_columna})
                        self.assertEqual(columna["results"], listado["results"])
                        self.assertEqual(columna["total"], listado["count"])

    def test_orden_de_la_columna_con_empates_y_nulos(self):
        col5 = next(c for c in self._tablero()["columnas"] if c["estatus"] == 5)
        # horas antes de ``base``: 10, 11, 11 (empate → -id), 12, 13, 14, NULL al final.
        esperado = [self.col5[0], self.col5[2], self.col5[1], self.col5[3], self.col5[4], self.col5[5], self.col5[6]]
        self.assertEqual([f["id"] for f in col5["results"]], esperado)

    def test_ver_mas_con_el_listado_sin_huecos_ni_duplicados(self):
        col5 = next(c for c in self._tablero({"por_columna": 3})["columnas"] if c["estatus"] == 5)
        ids = [f["id"] for f in col5["results"]]
        offset = 3
        while offset < col5["total"]:
            pagina = self._listado({"estatus": 5, "limit": 3, "offset": offset})
            ids += [f["id"] for f in pagina["results"]]
            offset += 3
        self.assertEqual(ids, [f["id"] for f in self._listado({"estatus": 5})])
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(ids), 7)

    def test_dos_consultas_que_no_crecen_con_las_filas(self):
        self._tablero()
        with self.assertNumQueries(2):
            self._tablero()
        for i in range(10):
            self._cotizacion(self.empresa, self.beto, self.zeta, self.usd, (i % 5) + 1, "1.00", self.base)
        with self.assertNumQueries(2):
            data = self._tablero({"por_columna": 100})
        self.assertEqual(sum(c["total"] for c in data["columnas"]), 23)

    def test_por_columna_y_parametros_invalidos_400(self):
        for params in (
            {"por_columna": "0"}, {"por_columna": "101"}, {"por_columna": "abc"}, {"por_columna": "-1"},
            {"ordering": "id"}, {"limit": "5"}, {"offset": "5"}, {"otro": "1"}, {"estatus": "9"},
        ):
            with self.subTest(params=params):
                self.assertEqual(self._get(params=params).status_code, 400)
        self.assertEqual(self._tablero({"por_columna": "100"})["por_columna"], 100)
        # EC-829: ``-1`` responde el mismo mensaje de rango que ``0``.
        self.assertEqual(self._get(params={"por_columna": "-1"}).json(), self._get(params={"por_columna": "0"}).json())
        self.assertEqual(self._tablero({"por_columna": "1", "format": "json"})["por_columna"], 1)

    def test_aislamiento(self):
        ana = self._tablero(user=self.ana)
        ids_ana = {f["id"] for c in ana["columnas"] for f in c["results"]}
        self.assertEqual(
            ids_ana, {*self._pks("ana_acme_mxn_1", "ana_zeta_usd_2", "ana_sin_cliente_3"), *self.col5},
        )
        self.assertEqual(
            sum(c["total"] for c in self._tablero({"vendedor": self.beto.pk}, self.ana)["columnas"]), 0,
        )
        otra = self._tablero(user=self.admin_b)
        self.assertEqual(
            [f["id"] for c in otra["columnas"] for f in c["results"]], self._pks("b_secreto_mxn_3"),
        )
        self.assertEqual(sum(c["total"] for c in self._tablero({"cliente": self.acme.pk}, self.admin_b)["columnas"]), 0)
        self.assertNotIn("Secreto", str(self._tablero()))
        # La única consulta es la del código de lectura (#1811): sin empresa el alcance
        # sale vacío sin consultar.
        with self.assertNumQueries(1):
            nada = self._tablero({"estatus": "9"}, self.sin_empresa)
        self.assertEqual([(c["total"], c["results"]) for c in nada["columnas"]], [(0, [])] * 5)


class CotizacionOpcionesTableroCodigoLecturaTests(_CotizacionesModoServidorBase, TestCase):
    """#1811: ``opciones/`` y ``tablero/`` piden el código de lectura del listado
    (``CODIGOS_COTIZACIONES``), como ``kpis/`` (#1020). Iban sin código: quien no lee el
    listado recibía sus catálogos y su tablero. En el front solo los pide
    ``/sales/quotes`` (``R-CRM-COTIZACIONES``), que en la misma pantalla ya lee el
    listado y ``kpis/``."""

    ACCIONES = ("opciones/", "tablero/")

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        # Vendedor de la empresa A con una cotización propia y solo el código de pedidos,
        # que no abre el listado de cotizaciones.
        cls.sin_codigo = Usuario.objects.create(username="nc@1811.test", email="nc@1811.test", empresa=cls.empresa)
        _lectura_pedidos(cls.sin_codigo)
        cls.propia = cls._cotizacion(cls.empresa, cls.sin_codigo, cls.acme, cls.mxn, 1, "1.00", cls.base)

    def _con_codigo(self, clave):
        usuario = Usuario.objects.create(
            username=f"{clave.lower()}@1811.test", email=f"{clave.lower()}@1811.test", empresa=self.empresa,
        )
        _lectura_pedidos(usuario, clave=clave)
        return usuario

    def test_sin_codigo_misma_respuesta_que_el_listado(self):
        listado = self._get(COTIZACIONES_URL, user=self.sin_codigo)
        self.assertEqual(listado.status_code, 403)
        self.assertEqual(listado.json(), {"detail": "No tienes permiso para consultar esta información."})
        for accion in self.ACCIONES:
            with self.subTest(accion=accion):
                resp = self._get(f"{COTIZACIONES_URL}{accion}", user=self.sin_codigo)
                self.assertEqual((resp.status_code, resp.json()), (403, listado.json()))

    def test_cualquiera_de_los_codigos_del_listado_basta(self):
        from nucleo.permisos import CODIGOS_COTIZACIONES

        for clave in CODIGOS_COTIZACIONES:
            usuario = self._con_codigo(clave)
            for accion in ("", "kpis/", *self.ACCIONES):
                with self.subTest(clave=clave, accion=accion):
                    self.assertEqual(self._get(f"{COTIZACIONES_URL}{accion}", user=usuario).status_code, 200)

    def test_admin_y_superusuario_pasan_sin_codigo(self):
        superusuario = Usuario.objects.create(
            username="su@1811.test", email="su@1811.test", is_superuser=True, empresa=self.empresa,
        )
        for user in (self.admin, superusuario):
            for accion in self.ACCIONES:
                with self.subTest(user=user.username, accion=accion):
                    self.assertEqual(self._get(f"{COTIZACIONES_URL}{accion}", user=user).status_code, 200)

    def test_el_codigo_no_amplia_el_alcance(self):
        """Con el código, el vendedor sigue viendo solo sus cotizaciones (la empresa
        entera es del admin) y nunca otra empresa."""
        _lectura_pedidos(self.sin_codigo, clave="R-CRM-COTIZACIONES")
        opciones = self._get(f"{COTIZACIONES_URL}opciones/", user=self.sin_codigo).json()
        self.assertEqual([o["value"] for o in opciones["cliente"]], [self.acme.pk])
        self.assertEqual([o["value"] for o in opciones["vendedor"]], [self.sin_codigo.pk])
        tablero = self._get(f"{COTIZACIONES_URL}tablero/", user=self.sin_codigo).json()
        self.assertEqual([f["id"] for c in tablero["columnas"] for f in c["results"]], [self.propia.pk])
        self.assertNotIn("Secreto", str(opciones) + str(tablero))

    def test_el_codigo_cuesta_una_consulta_que_no_crece_con_las_filas(self):
        """``LecturaPorCodigo`` resuelve los permisos en una consulta (0 para admin y
        superusuario): el vendedor paga 2 en ``opciones/`` y 3 en ``tablero/``, con una
        cotización o con once."""
        usuario = self._con_codigo("R-CRM-COTIZACIONES")
        self._cotizacion(self.empresa, usuario, self.acme, self.mxn, 1, "1.00", self.base)
        for _ in range(2):
            for accion, consultas in (("opciones/", 2), ("tablero/", 3)):
                with self.subTest(accion=accion), self.assertNumQueries(consultas):
                    self.assertEqual(self._get(f"{COTIZACIONES_URL}{accion}", user=usuario).status_code, 200)
            for i in range(10):
                otro = Cliente.objects.create(empresa=self.empresa, nombre=f"Otro 1811 {i}")
                self._cotizacion(self.empresa, usuario, otro, self.usd, (i % 5) + 1, "1.00", self.base)
        tablero = self._get(f"{COTIZACIONES_URL}tablero/", user=usuario).json()
        self.assertEqual(sum(c["total"] for c in tablero["columnas"]), 21)


class MesaControlSinAccionesModoServidorTests(_CotizacionesModoServidorBase, TestCase):
    """EC-811: ``tablero/`` no se publica en ``/mesa-control/`` (heredaría de
    ``CotizacionViewSet``); su listado no cambia y las acciones que ya heredaba
    siguen, salvo ``onboarding/``, retirada en #1722. ``kpis/`` sí, desde EC-1061
    (``MesaControlKpisTests``), y ``opciones/`` desde EC-1072 (``MesaControlOpcionesTests``)."""

    def test_acciones_nuevas_responden_404(self):
        for accion in ("tablero",):
            for user in (self.admin, self.admin_b):
                with self.subTest(accion=accion, user=user.username):
                    self.assertEqual(self._get(f"{MESA_CONTROL_URL}{accion}/", user=user).status_code, 404)
                    self.assertEqual(self._get(f"{COTIZACIONES_URL}{accion}/", user=user).status_code, 200)

    def test_no_estan_entre_sus_rutas(self):
        from ventas.api.views import MesaControlViewSet

        acciones = {a.__name__ for a in MesaControlViewSet.get_extra_actions()}
        self.assertNotIn("tablero", acciones)
        # Ni ``onboarding`` desde #1722 (``test_1722_mesa_control_ya_no_publica_onboarding``).
        self.assertNotIn("onboarding", acciones)
        # Las demás heredadas siguen, ``kpis`` propio (EC-1061) y ``opciones`` (EC-1072).
        self.assertLessEqual({"enviar_revision", "autorizar", "rechazar", "kpis", "opciones"}, acciones)
        self.assertLessEqual(
            {"opciones", "kpis", "tablero"}, {a.__name__ for a in CotizacionViewSet.get_extra_actions()},
        )

    def test_listado_y_detalle_de_mesa_sin_cambios(self):
        self.assertEqual(self._ids(url=MESA_CONTROL_URL), self._pks("ana_zeta_usd_2"))
        pk = self.c["ana_zeta_usd_2"].pk
        self.assertEqual(self._get(f"{MESA_CONTROL_URL}{pk}/").status_code, 200)


class _MesaControlModoServidorBase(_CotizacionesModoServidorBase):
    """Datos de EC-811 más una cotización en CAMBIOS SOLICITADOS (5) y operadores de
    mesa de control no admin en las dos empresas (EC-1061, EC-1072)."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        # Completa los cinco estatus en la empresa A, en otra moneda.
        cls.c["beto_zeta_usd_5"] = cls._cotizacion(
            cls.empresa, cls.beto, cls.zeta, cls.usd, 5, "25.00", cls.base - timedelta(hours=7),
        )
        # Operadores de mesa de control no admin, sin cotizaciones propias como vendedor.
        cls.mesa = Usuario.objects.create(username="mesa@1061.test", email="mesa@1061.test", empresa=cls.empresa)
        cls.mesa_b = Usuario.objects.create(username="mesa-b@1061.test", email="mesa-b@1061.test", empresa=cls.empresa_b)
        for usuario, empresa in ((cls.mesa, cls.empresa), (cls.mesa_b, cls.empresa_b)):
            rol = _con_claves(
                Rol.objects.create(
                    empresa=empresa, codigo="MESACONTROL-0002", nombre="Mesa-de-control", estatus=Rol.Estatus.ACTIVO,
                ),
                CLAVES_LECTURA_MESA,
            )
            UsuarioRol.objects.create(usuario=usuario, rol=rol, empresa=empresa)
        # De la empresa A, sin ningún rol: sin el permiso de lectura de Mesa.
        cls.sin_permiso = Usuario.objects.create(username="np@1061.test", email="np@1061.test", empresa=cls.empresa)


class MesaControlKpisTests(_MesaControlModoServidorBase, TestCase):
    """EC-1061: ``GET /mesa-control/kpis/``: el payload de ``/cotizaciones/kpis/``
    sobre el alcance del listado de Mesa de Control, sin su filtro de estatus [2, 5]."""

    URL = f"{MESA_CONTROL_URL}kpis/"

    def _kpis(self, params=None, user=None):
        resp = self._get(params=params, user=user)
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertIn("generado_en", data)
        return data

    def _moneda(self, moneda, total, gran_total):
        return {"moneda": moneda.codigo_iso if moneda else None, "total": total, "gran_total": gran_total}

    def _esperado_empresa_a(self):
        return {
            "total": 7,
            "por_estatus": [
                {"estatus": 1, "estatus_label": "BORRADOR", "total": 1, "por_moneda": [self._moneda(self.mxn, 1, "100.00")]},
                {"estatus": 2, "estatus_label": "EN REVISION", "total": 1, "por_moneda": [self._moneda(self.usd, 1, "50.00")]},
                {"estatus": 3, "estatus_label": "AUTORIZADA", "total": 3, "por_moneda": [
                    self._moneda(self.mxn, 2, "40.00"), self._moneda(None, 1, "7.00"),
                ]},
                {"estatus": 4, "estatus_label": "RECHAZADA", "total": 1, "por_moneda": [self._moneda(self.mxn, 1, "20.00")]},
                {"estatus": 5, "estatus_label": "CAMBIOS SOLICITADOS", "total": 1, "por_moneda": [
                    self._moneda(self.usd, 1, "25.00"),
                ]},
            ],
            "por_moneda": [
                self._moneda(self.mxn, 4, "160.00"),
                self._moneda(self.usd, 2, "75.00"),
                self._moneda(None, 1, "7.00"),
            ],
        }

    def _sin_fecha(self, data):
        return {k: v for k, v in data.items() if k != "generado_en"}

    def test_cuenta_los_cinco_estatus_con_autorizadas_y_por_moneda(self):
        for user in (self.admin, self.mesa):
            with self.subTest(user=user.username):
                self.assertEqual(self._sin_fecha(self._kpis(user=user)), self._esperado_empresa_a())

    def test_mesa_no_admin_ve_toda_la_empresa_no_solo_las_suyas(self):
        """``/cotizaciones/kpis/`` acota al operador a sus cotizaciones como vendedor
        (ninguna); ``/mesa-control/kpis/`` le da toda la empresa."""
        self.assertFalse(Cotizacion.objects.filter(vendedor=self.mesa).exists())
        self.assertEqual(self._kpis(user=self.mesa)["total"], 7)
        resp = self._get(f"{COTIZACIONES_URL}kpis/", user=self.mesa)
        self.assertEqual((resp.status_code, resp.json()["total"]), (200, 0))

    def test_nunca_cuenta_otra_empresa(self):
        esperado_b = (1, [self._moneda(self.mxn, 1, "999.00")])
        for user in (self.mesa_b, self.admin_b):
            with self.subTest(user=user.username):
                data = self._kpis(user=user)
                self.assertEqual((data["total"], data["por_moneda"]), esperado_b)
        self.assertNotIn("999.00", str(self._kpis(user=self.mesa)))
        self.assertEqual(self._kpis({"cliente": self.secreto.pk}, self.mesa)["total"], 0)

    def test_sin_permiso_de_lectura_misma_respuesta_que_el_listado(self):
        listado = self._get(MESA_CONTROL_URL, user=self.sin_permiso)
        kpis = self._get(user=self.sin_permiso)
        self.assertEqual(listado.status_code, 403)
        self.assertEqual((kpis.status_code, kpis.json()), (listado.status_code, listado.json()))

    def test_con_lectura_pero_sin_rol_de_mesa_en_cero_como_el_listado_vacio(self):
        """El vendedor lee cotizaciones pero no es de mesa: el listado es ``200 []``."""
        self.assertEqual(self._ids(user=self.ana, url=MESA_CONTROL_URL), [])
        data = self._kpis(user=self.ana)
        self.assertEqual((data["total"], data["por_moneda"]), (0, []))
        data = self._kpis(user=self.sin_empresa)
        self.assertEqual((data["total"], data["por_moneda"]), (0, []))

    def test_respeta_los_filtros_del_listado(self):
        self.assertEqual(self._kpis({"estatus": "3"}, self.mesa)["total"], 3)
        data = self._kpis({"cliente": self.zeta.pk}, self.mesa)
        self.assertEqual(data["por_moneda"], [self._moneda(self.mxn, 1, "20.00"), self._moneda(self.usd, 2, "75.00")])
        for params in ({"estatus": "9"}, {"ordering": "id"}, {"limit": "5"}, {"otro": "1"}):
            with self.subTest(params=params):
                self.assertEqual(self._get(params=params, user=self.mesa).status_code, 400)

    def test_consultas_que_no_crecen_con_las_filas(self):
        self._kpis(user=self.mesa)
        with CaptureQueriesContext(connection) as antes:
            self._kpis(user=self.mesa)
        for i in range(6):
            self._cotizacion(self.empresa, self.beto, self.acme, (self.mxn, self.usd, None)[i % 3], (i % 5) + 1, "1.00", self.base)
        with self.assertNumQueries(len(antes)):
            self.assertEqual(self._kpis(user=self.mesa)["total"], 13)

    def _sin_empresa(self, username, **flags):
        return Usuario.objects.create(username=username, email=username, empresa=None, **flags)

    def test_admin_o_superusuario_sin_empresa_en_cero_aun_con_filtros_invalidos(self):
        """Sin alcance se sale antes de validar los filtros, como ``/cotizaciones/``:
        ``kpis/`` en cero y el listado ``[]``, nunca 400."""
        for user in (
            self._sin_empresa("adm-se@1061.test", is_admin_empresa=True),
            self._sin_empresa("su-se@1061.test", is_superuser=True),
        ):
            for params in ({}, {"estatus": "9"}, {"estatus": "9", "cliente": "abc", "fecha_desde": "basura"}):
                with self.subTest(user=user.username, params=params):
                    data = self._kpis(params, user)
                    self.assertEqual((data["total"], data["por_moneda"]), (0, []))
                    self.assertEqual([e["total"] for e in data["por_estatus"]], [0, 0, 0, 0, 0])
                    resp = self._get(MESA_CONTROL_URL, params, user)
                    self.assertEqual((resp.status_code, resp.json()), (200, []))

    def test_con_alcance_un_filtro_invalido_sigue_en_400(self):
        for user in (self.admin, self.mesa):
            for url in (self.URL, MESA_CONTROL_URL):
                with self.subTest(user=user.username, url=url):
                    resp = self._get(url, {"estatus": "9"}, user)
                    self.assertEqual(resp.status_code, 400)
                    self.assertIn("estatus", resp.json())

    def test_alcance_por_rol(self):
        """Superusuario, admin y operador de mesa: toda la empresa; vendedor sin rol de
        mesa y operador sin empresa (con GRANT para pasar el permiso): nada."""
        superusuario = Usuario.objects.create(
            username="su@1061.test", email="su@1061.test", empresa=self.empresa, is_superuser=True,
        )
        mesa_sin_empresa = self._sin_empresa("mesa-se@1061.test")
        UsuarioRol.objects.create(
            usuario=mesa_sin_empresa, rol=Rol.objects.get(empresa=self.empresa, codigo="MESACONTROL-0002"),
            empresa=self.empresa,
        )
        _grant_sin_empresa(mesa_sin_empresa, CLAVES_LECTURA_MESA)
        en_revision = self._pks("ana_zeta_usd_2", "beto_zeta_usd_5")
        for user, total, ids in (
            (superusuario, 7, en_revision), (self.admin, 7, en_revision), (self.mesa, 7, en_revision),
            (self.ana, 0, []), (mesa_sin_empresa, 0, []),
        ):
            with self.subTest(user=user.username):
                self.assertEqual(self._kpis(user=user)["total"], total)
                self.assertEqual(self._ids(user=user, url=MESA_CONTROL_URL), ids)

    def test_regresion_listado_de_mesa_sigue_en_estatus_2_y_5(self):
        for user in (self.admin, self.mesa):
            with self.subTest(user=user.username):
                self.assertEqual(
                    self._ids(user=user, url=MESA_CONTROL_URL), self._pks("ana_zeta_usd_2", "beto_zeta_usd_5"),
                )
        self.assertEqual(self._ids({"estatus": "3"}, self.mesa, MESA_CONTROL_URL), [])

    def test_cotizaciones_kpis_sin_cambios(self):
        """``/cotizaciones/kpis/`` del admin: mismo payload que Mesa (mismo alcance de empresa)."""
        resp = self._get(f"{COTIZACIONES_URL}kpis/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._sin_fecha(resp.json()), self._esperado_empresa_a())


class CotizacionOrdenImporteTests(_CotizacionesModoServidorBase, TestCase):
    """EC-811 / #1817: ``?ordering=importe_sin_iva`` agrupa por el código de moneda
    recortado (``MONEDA_CODIGO``, como ``?moneda=``, ``opciones/`` y ``moneda_codigo``;
    collation ``C``) y dentro de cada moneda ordena por el importe; en descendente se
    invierten los códigos y el importe. Sin moneda (nula, vacía o en blanco) va AL
    FINAL en los dos sentidos. Desempate por ``id`` en la dirección del primer campo."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        eur = Moneda.objects.create(codigo_iso="EUR", nombre="Euro")
        # Minúsculas: collation ``C`` ("USD" < "aaa"); una lingüística las pondría antes.
        minusculas = Moneda.objects.create(codigo_iso="aaa", nombre="Prueba")
        # Código vacío o en blanco: sin moneda, como ``?moneda=sin_moneda``.
        vacia = Moneda.objects.create(codigo_iso="", nombre="Vacía")
        en_blanco = Moneda.objects.create(codigo_iso="   ", nombre="En blanco")
        # "US" y "US " son el mismo código recortado: un solo grupo, entre "MXN" y "USD".
        us = Moneda.objects.create(codigo_iso="US", nombre="US")
        us_con_espacio = Moneda.objects.create(codigo_iso="US ", nombre="US con espacio")
        for moneda, total, iva in (
            (cls.mxn, "116.00", 16),  # 100.00 sin IVA
            (cls.mxn, "100.00", 0),   # 100.00: empata con la anterior, decide el id
            (cls.mxn, "50.00", 16),
            (cls.usd, "10.00", 16),
            (eur, "999.00", 8),
            (minusculas, "1.00", 16),
            (vacia, "3.00", 16),
            (en_blanco, "4.00", 0),
            (None, "5.00", 16),
            (us, "5.00", 0),
            (us_con_espacio, "10.00", 0),
            (us, "20.00", 0),
        ):
            cot = cls._cotizacion(cls.empresa, cls.ana, cls.acme, moneda, 1, total, cls.base)
            Cotizacion.objects.filter(pk=cot.pk).update(iva=iva)

    @staticmethod
    def _moneda(fila):
        """El código como lo agrupa el servidor: recortado; vacío o en blanco = ``None``."""
        return (fila["moneda_codigo"] or "").strip(" ") or None

    @classmethod
    def _esperado(cls, filas, descendente):
        """Orden esperado: con moneda por (código, importe, ``id``) en el sentido pedido;
        sin moneda AL FINAL en los dos sentidos, por (importe, ``id``) en el mismo sentido.
        ``str`` de Python compara por punto de código, como la collation ``C``."""
        def importe(f):
            return Decimal(str(f["importe_sin_iva"]))

        con = sorted(
            (f for f in filas if cls._moneda(f) is not None),
            key=lambda f: (cls._moneda(f), importe(f), f["id"]), reverse=descendente,
        )
        sin = sorted(
            (f for f in filas if cls._moneda(f) is None), key=lambda f: (importe(f), f["id"]), reverse=descendente,
        )
        return [f["id"] for f in con + sin]

    def _filas(self, params=None, user=None):
        resp = self._get(params=params, user=user)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def test_ascendente_y_descendente(self):
        filas = self._filas()
        self.assertEqual(len(filas), 18)
        for termino, descendente in (("importe_sin_iva", False), ("-importe_sin_iva", True)):
            with self.subTest(ordering=termino):
                ids = [f["id"] for f in self._filas({"ordering": termino})]
                self.assertEqual(ids, self._esperado(filas, descendente))

    def test_grupos_de_moneda_y_desempate(self):
        for termino, grupos in (
            ("importe_sin_iva", ["EUR", "MXN", "US", "USD", "aaa", None]),
            ("-importe_sin_iva", ["aaa", "USD", "US", "MXN", "EUR", None]),
        ):
            with self.subTest(ordering=termino):
                filas = self._filas({"ordering": termino})
                codigos = []
                for f in filas:
                    if not codigos or codigos[-1] != self._moneda(f):
                        codigos.append(self._moneda(f))
                self.assertEqual(codigos, grupos)
        filas = self._filas({"ordering": "importe_sin_iva"})
        # "US " no forma su propio grupo: dentro de "US" decide el importe.
        self.assertEqual(
            [(f["moneda_codigo"], f["importe_sin_iva"]) for f in filas if self._moneda(f) == "US"],
            [("US", 5.0), ("US ", 10.0), ("US", 20.0)],
        )
        # Sin moneda (nula, "" y "   ") al final también en descendente, de mayor a menor.
        desc = self._filas({"ordering": "-importe_sin_iva"})
        self.assertEqual(
            [(f["moneda_codigo"], f["importe_sin_iva"]) for f in desc[-4:]],
            [(None, 6.03), (None, 4.31), ("   ", 4.0), ("", 2.59)],
        )
        # Los dos de 100.00 MXN: ascendente por id; descendente al revés.
        cien = [f["id"] for f in filas if f["moneda_codigo"] == "MXN" and Decimal(str(f["importe_sin_iva"])) == 100]
        self.assertEqual(cien, sorted(cien))
        self.assertEqual([f["id"] for f in desc if f["id"] in cien], sorted(cien, reverse=True))

    def test_estable_entre_paginas(self):
        completo = [f["id"] for f in self._filas({"ordering": "-importe_sin_iva"})]
        paginas = []
        for offset in range(0, len(completo), 4):
            data = self._filas({"ordering": "-importe_sin_iva", "limit": 4, "offset": offset})
            paginas += [f["id"] for f in data["results"]]
        self.assertEqual(paginas, completo)

    def test_combinado_con_otro_campo_y_filtros(self):
        filas = self._filas({"estatus": "1"})
        ids = [f["id"] for f in self._filas({"estatus": "1", "ordering": "importe_sin_iva,created_at"})]
        self.assertEqual(ids, self._esperado(filas, False))

    def test_vendedor_tambien_ordena_y_sin_consultas_extra(self):
        filas = self._filas(user=self.ana)
        ids = [f["id"] for f in self._filas({"ordering": "importe_sin_iva"}, self.ana)]
        self.assertEqual(ids, self._esperado(filas, False))
        self._filas()
        with CaptureQueriesContext(connection) as base:
            self._filas()
        with self.assertNumQueries(len(base)):
            self._filas({"ordering": "-importe_sin_iva"})

    def test_mesa_control_tambien(self):
        Cotizacion.objects.filter(empresa=self.empresa).update(estatus=2)
        filas = self._filas()
        for termino, descendente in (("importe_sin_iva", False), ("-importe_sin_iva", True)):
            with self.subTest(ordering=termino):
                mesa = self._ids_mesa({"ordering": termino})
                self.assertEqual([f["id"] for f in mesa], self._esperado(filas, descendente))
                # Sin moneda (nula, "" y "   ") al final; "US " (10.00) dentro del grupo "US".
                self.assertEqual([self._moneda(f) for f in mesa[-4:]], [None] * 4)
                self.assertEqual(
                    [f["importe_sin_iva"] for f in mesa if self._moneda(f) == "US"],
                    [20.0, 10.0, 5.0] if descendente else [5.0, 10.0, 20.0],
                )

    def _ids_mesa(self, params):
        resp = self._get(MESA_CONTROL_URL, params)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()


class CotizacionOrdenPiezasVendedorMonedaTests(_MesaControlModoServidorBase, TestCase):
    """EC-1081: ``?ordering=`` por ``piezas``, ``vendedor_nombre`` y ``moneda_codigo``
    en ``/cotizaciones/`` y ``/mesa-control/`` (que hereda la lista blanca), y
    ``codigo_postal`` en la fila. Sin valor (sin vendedor; sin moneda o código vacío)
    va al final en los dos sentidos; desempate por ``id`` en la dirección del primer
    campo. Etiquetas en minúsculas: el orden no depende de la collation de la base."""

    URLS = (COTIZACIONES_URL, MESA_CONTROL_URL)

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.talla = Talla.objects.create(nombre="EC1081")
        # Vendedor: "ana ruiz" (nombre completo); beto con nombre en blanco → su
        # correo; admin sin nombre → su correo.
        Usuario.objects.filter(pk=cls.ana.pk).update(first_name="ana", last_name="ruiz")
        Usuario.objects.filter(pk=cls.beto.pk).update(first_name="  ", last_name="")
        en_blanco = Moneda.objects.create(codigo_iso="   ", nombre="En blanco")
        cls.c["sin_vendedor_usd_2"] = cls._cotizacion(
            cls.empresa, None, cls.acme, cls.usd, 2, "1.00", cls.base - timedelta(hours=8),
        )
        cls.c["ana_blanco_5"] = cls._cotizacion(
            cls.empresa, cls.ana, cls.zeta, en_blanco, 5, "2.00", cls.base - timedelta(hours=9),
        )
        # Piezas: 10 (dos renglones), 50 y 50 (empate: decide el id), 7; las demás 0.
        cls._piezas(cls.c["ana_acme_mxn_1"], 4, 6)
        cls._piezas(cls.c["ana_zeta_usd_2"], 50)
        cls._piezas(cls.c["beto_zeta_mxn_4"], 50)
        cls._piezas(cls.c["beto_zeta_usd_5"], 7)
        cls._piezas(cls.c["b_secreto_mxn_3"], 999)
        Cotizacion.objects.filter(pk=cls.c["ana_acme_mxn_1"].pk).update(codigo_postal="06600")

    @classmethod
    def _piezas(cls, cot, *cantidades):
        for cantidad in cantidades:
            det = CotizacionDetalle.objects.create(cotizacion=cot, producto_nombre_externo="Gorra")
            CotizacionDetalleTalla.objects.create(cotizacion_detalle=det, talla=cls.talla, cantidad=cantidad)

    def setUp(self):
        # Mesa de Control lista los estatus 2 y 5: todas las de la empresa A entran.
        Cotizacion.objects.filter(empresa=self.empresa).exclude(estatus=5).update(estatus=2)

    def _filas(self, url, params=None, user=None):
        resp = self._get(url, params, user or (self.mesa if url == MESA_CONTROL_URL else self.admin))
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        return data["results"] if isinstance(data, dict) else data

    @staticmethod
    def _esperado(filas, clave, descendente):
        """Orden esperado: los que tienen valor por ``clave`` (luego ``id``), en el
        sentido pedido; los sin valor (``None``) al final, por ``id`` en el mismo sentido."""
        con = sorted((f for f in filas if clave(f) is not None), key=lambda f: (clave(f), f["id"]), reverse=descendente)
        sin = sorted((f for f in filas if clave(f) is None), key=lambda f: f["id"], reverse=descendente)
        return [f["id"] for f in con + sin]

    CLAVES = {
        "piezas": lambda f: f["piezas"],
        "vendedor_nombre": lambda f: f["vendedor_nombre"] or None,
        "moneda_codigo": lambda f: (f["moneda_codigo"] or "").strip() or None,
    }

    def test_asc_y_desc_en_los_dos_listados(self):
        for url in self.URLS:
            filas = self._filas(url)
            self.assertEqual(len(filas), 9)
            for campo, clave in self.CLAVES.items():
                for descendente in (False, True):
                    termino = f"-{campo}" if descendente else campo
                    with self.subTest(url=url, ordering=termino):
                        ids = [f["id"] for f in self._filas(url, {"ordering": termino})]
                        self.assertEqual(ids, self._esperado(filas, clave, descendente))

    def test_piezas_sin_tallas_cero_y_desempate(self):
        filas = self._filas(COTIZACIONES_URL, {"ordering": "piezas"})
        self.assertEqual([f["piezas"] for f in filas], [0, 0, 0, 0, 0, 7, 10, 50, 50])
        cincuenta = self._pks("ana_zeta_usd_2", "beto_zeta_mxn_4")
        self.assertEqual([f["id"] for f in filas if f["piezas"] == 50], sorted(cincuenta))
        desc = self._filas(COTIZACIONES_URL, {"ordering": "-piezas"})
        self.assertEqual([f["id"] for f in desc[:2]], sorted(cincuenta, reverse=True))
        self.assertEqual([f["piezas"] for f in desc[-5:]], [0] * 5)

    def test_sin_vendedor_y_sin_moneda_al_final_en_los_dos_sentidos(self):
        sin_vendedor = self.c["sin_vendedor_usd_2"].pk
        sin_moneda = self._pks("beto_acme_none_3", "ana_blanco_5")
        for termino in ("vendedor_nombre", "-vendedor_nombre"):
            with self.subTest(ordering=termino):
                filas = self._filas(COTIZACIONES_URL, {"ordering": termino})
                self.assertEqual(filas[-1]["id"], sin_vendedor)
                self.assertIsNone(filas[-1]["vendedor_nombre"])
        etiquetas = [f["vendedor_nombre"] for f in self._filas(COTIZACIONES_URL, {"ordering": "vendedor_nombre"})]
        self.assertEqual(etiquetas[0], "adm@811.test")
        self.assertIn("ana ruiz", etiquetas)
        self.assertIn("beto@811.test", etiquetas)
        for termino, orden_ids in (("moneda_codigo", sorted), ("-moneda_codigo", lambda x: sorted(x, reverse=True))):
            with self.subTest(ordering=termino):
                filas = self._filas(COTIZACIONES_URL, {"ordering": termino})
                self.assertEqual([f["id"] for f in filas[-2:]], orden_ids(sin_moneda))
        # Código en blanco cuenta como sin moneda (``MONEDA_CODIGO``, como ``?moneda=``).
        codigos = [(f["moneda_codigo"] or "").strip() for f in self._filas(COTIZACIONES_URL, {"ordering": "moneda_codigo"})]
        self.assertEqual(codigos, ["MXN"] * 4 + ["USD"] * 3 + ["", ""])

    def test_nombre_solo_con_espacios_ordena_por_su_correo(self):
        """Un nombre de puro tabulador o salto de línea se pinta como el correo (``strip()``)
        y ordena por el correo, no por el espacio en blanco."""
        Usuario.objects.filter(pk=self.admin.pk).update(first_name="\t", last_name="\n")
        for url in self.URLS:
            with self.subTest(url=url):
                filas = self._filas(url, {"ordering": "vendedor_nombre"})
                self.assertIn("adm@811.test", {f["vendedor_nombre"] for f in filas})
                self.assertEqual(
                    [f["id"] for f in filas], self._esperado(filas, self.CLAVES["vendedor_nombre"], False),
                )

    def test_alcance_del_vendedor(self):
        filas = self._filas(COTIZACIONES_URL, user=self.ana)
        self.assertEqual({f["vendedor_nombre"] for f in filas}, {"ana ruiz"})
        for campo, clave in self.CLAVES.items():
            with self.subTest(ordering=campo):
                ids = [f["id"] for f in self._filas(COTIZACIONES_URL, {"ordering": f"-{campo}"}, self.ana)]
                self.assertEqual(ids, self._esperado(filas, clave, True))
        # Nunca otra empresa: sus 999 piezas no aparecen.
        self.assertNotIn(self.c["b_secreto_mxn_3"].pk, [f["id"] for f in self._filas(COTIZACIONES_URL, {"ordering": "-piezas"})])

    def test_piezas_con_filtros_y_paginacion(self):
        for url in self.URLS:
            with self.subTest(url=url):
                params = {"ordering": "-piezas", "piezas_min": 0, "piezas_max": 51, "estatus": "2"}
                filas = self._filas(url, params)
                self.assertEqual({f["estatus"] for f in filas}, {2})
                self.assertEqual(
                    [f["id"] for f in filas], self._esperado(filas, self.CLAVES["piezas"], True),
                )
                paginas = []
                for offset in range(0, len(filas), 2):
                    resp = self._get(url, {**params, "limit": 2, "offset": offset},
                                     self.mesa if url == MESA_CONTROL_URL else self.admin)
                    self.assertEqual(resp.json()["count"], len(filas))
                    paginas += [f["id"] for f in resp.json()["results"]]
                self.assertEqual(paginas, [f["id"] for f in filas])
                filtradas = self._filas(url, {"ordering": "piezas", "piezas_min": 7})
                self.assertEqual([f["piezas"] for f in filtradas], [7, 10, 50, 50])

    def test_combinado_con_otro_campo(self):
        filas = self._filas(COTIZACIONES_URL)
        ids = [f["id"] for f in self._filas(COTIZACIONES_URL, {"ordering": "moneda_codigo,-piezas"})]
        moneda = self.CLAVES["moneda_codigo"]
        esperado = sorted(filas, key=lambda f: (moneda(f) is None, moneda(f) or "", -f["piezas"], f["id"]))
        self.assertEqual(ids, [f["id"] for f in esperado])

    def test_ordering_invalido_queda_el_orden_por_defecto(self):
        for url in self.URLS:
            por_defecto = [f["id"] for f in self._filas(url)]
            for termino in ("piezas_x", "orden_vendedor_nombre", "orden_moneda_codigo", "vendedor", "moneda", "get_estatus_display"):
                with self.subTest(url=url, ordering=termino):
                    self.assertEqual([f["id"] for f in self._filas(url, {"ordering": termino})], por_defecto)

    def test_ordering_en_el_detalle_no_falla(self):
        """``get_object()`` también pasa por el filtro: ``piezas`` sólo existe en ``list``."""
        pk = self.c["ana_acme_mxn_1"].pk
        for termino in ("piezas", "-vendedor_nombre", "moneda_codigo"):
            with self.subTest(ordering=termino):
                resp = self._get(f"{COTIZACIONES_URL}{pk}/", {"ordering": termino})
                self.assertEqual(resp.status_code, 200, resp.content)
                self.assertEqual(resp.json()["id"], pk)

    def test_codigo_postal_en_la_fila(self):
        pk = self.c["ana_acme_mxn_1"].pk
        for url in self.URLS:
            with self.subTest(url=url):
                filas = {f["id"]: f for f in self._filas(url)}
                self.assertEqual(filas[pk]["codigo_postal"], "06600")
                self.assertTrue(all("codigo_postal" in f for f in filas.values()))
                self.assertIsNone(filas[self.c["beto_zeta_mxn_4"].pk]["codigo_postal"])
        tablero = self._get(f"{COTIZACIONES_URL}tablero/").json()
        filas = [f for col in tablero["columnas"] for f in col["results"]]
        self.assertEqual({f["id"]: f["codigo_postal"] for f in filas}[pk], "06600")

    def test_consultas_no_crecen_con_filas_ni_con_el_orden(self):
        consultas = {}
        for url in self.URLS:
            self._filas(url)
            with CaptureQueriesContext(connection) as base:
                self._filas(url)
            consultas[url] = len(base)
            for termino in ("piezas", "-vendedor_nombre", "moneda_codigo"):
                with self.subTest(url=url, ordering=termino), self.assertNumQueries(consultas[url]):
                    self._filas(url, {"ordering": termino})
        for i in range(5):
            cot = self._cotizacion(
                self.empresa, self.beto, self.acme, self.mxn, 2, "1.00", self.base - timedelta(days=i + 1),
            )
            Cotizacion.objects.filter(pk=cot.pk).update(codigo_postal=f"0{i}000")
        for url in self.URLS:
            with self.subTest(url=url, filas="+5"), self.assertNumQueries(consultas[url]):
                self.assertEqual(len(self._filas(url, {"ordering": "-piezas"})), 14)


class CotizacionFiltrosBordesTests(_CotizacionesModoServidorBase, TestCase):
    """EC-811 (revisión): entradas límite de los filtros no dan 500 en el listado,
    ``kpis/`` ni ``tablero/``."""

    URLS = (COTIZACIONES_URL, f"{COTIZACIONES_URL}kpis/", f"{COTIZACIONES_URL}tablero/")

    def test_fecha_hasta_en_el_maximo_es_400(self):
        for url in self.URLS:
            with self.subTest(url=url):
                resp = self._get(url, {"fecha_hasta": "9999-12-31"})
                self.assertEqual(resp.status_code, 400)
                self.assertIn("fecha_hasta", resp.json())

    def test_fechas_extremas_validas(self):
        for url in self.URLS:
            for params in ({"fecha_hasta": "9999-12-30"}, {"fecha_desde": "9999-12-31"}, {"fecha_desde": "0001-01-01"}):
                with self.subTest(url=url, params=params):
                    self.assertEqual(self._get(url, params).status_code, 200)

    def test_q_con_digitos_unicode_no_se_toma_como_id(self):
        for url in self.URLS:
            for q in ("²", "①", "١٢"):
                with self.subTest(url=url, q=q):
                    self.assertEqual(self._get(url, {"q": q}).status_code, 200)
        # "١٢" (12 en arábigo-índico) no busca por id: solo texto, sin coincidencias.
        self.assertEqual(self._ids({"q": "١٢"}), [])
        pk = self.c["ana_acme_mxn_1"].pk
        self.assertEqual(self._ids({"q": str(pk)}), [pk])

    def test_q_con_gato_ceros_o_miles_de_digitos(self):
        """#1864: ``q`` acepta el "#<id>" que pinta el front, con ceros a la izquierda, y
        miles de dígitos ya no son 500 (``int()`` rechaza más de 4300). El id se compara
        encima del alcance: la de otro vendedor o de otra empresa no aparece."""
        pk = self.c["ana_acme_mxn_1"].pk
        for q in (f"#{pk}", f"# {pk}", f"#0{pk}", f"000{pk}"):
            with self.subTest(q=q):
                self.assertEqual(self._ids({"q": q}), [pk])
                self.assertEqual(self._ids({"q": q}, self.ana), [pk])
        for url in self.URLS:
            for q in ("9" * 5000, "#" + "9" * 5000, "0" * 5000 + str(pk)):
                with self.subTest(url=url, q=q[:10]):
                    self.assertEqual(self._get(url, {"q": q}).status_code, 200)
        self.assertEqual(self._ids({"q": "0" * 5000 + str(pk)}), [pk])
        self.assertEqual(self._ids({"q": f"#{self.c['beto_acme_none_3'].pk}"}, self.ana), [])
        self.assertEqual(self._ids({"q": f"#{self.c['b_secreto_mxn_3'].pk}"}), [])


class CotizacionEstatusFueraDeCatalogoTests(_CotizacionesModoServidorBase, TestCase):
    """EC-811 (revisión): ``estatus`` no tiene CheckConstraint; una fila con un valor
    fuera del catálogo no tumba ``kpis/`` ni ``tablero/``."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.rara = cls._cotizacion(cls.empresa, cls.ana, cls.acme, cls.usd, 1, "5.00", cls.base)
        Cotizacion.objects.filter(pk=cls.rara.pk).update(estatus=6)

    def test_kpis_cuenta_la_fila_en_total_y_moneda_pero_no_en_un_estatus(self):
        resp = self._get(f"{COTIZACIONES_URL}kpis/")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["total"], len(self._ids()))  # = ``count`` del listado
        self.assertEqual(data["total"], 7)
        self.assertEqual([e["estatus"] for e in data["por_estatus"]], [1, 2, 3, 4, 5])
        self.assertEqual(sum(e["total"] for e in data["por_estatus"]), 6)
        self.assertEqual(sum(m["total"] for m in data["por_moneda"]), 7)
        usd = next(m for m in data["por_moneda"] if m["moneda"] == "USD")
        self.assertEqual((usd["total"], usd["gran_total"]), (2, "55.00"))

    def test_tablero_la_omite(self):
        resp = self._get(f"{COTIZACIONES_URL}tablero/")
        self.assertEqual(resp.status_code, 200)
        columnas = resp.json()["columnas"]
        self.assertEqual([c["estatus"] for c in columnas], [1, 2, 3, 4, 5])
        self.assertNotIn(self.rara.pk, {f["id"] for c in columnas for f in c["results"]})
        self.assertEqual(sum(c["total"] for c in columnas), 6)
        # El listado la sigue trayendo, como antes.
        self.assertIn(self.rara.pk, self._ids())


class CotizacionImporteSinIvaSqlTests(TestCase):
    """EC-811 (revisión): ``cotizaciones_listado.IMPORTE_SIN_IVA`` (el orden por
    importe, en SQL) es la misma cuenta que ``serializers.importes_iva`` (lo que pinta
    el listado). Si alguna de las dos cambia, esta prueba falla.

    La única diferencia admitida es la de redondeo: ``importes_iva`` usa
    ``ROUND_HALF_EVEN`` y Postgres redondea la mitad hacia arriba, así que sólo
    difieren en un empate EXACTO de medio centavo, que sólo existe cuando
    ``100 + iva`` es múltiplo de 8 (IVA 4, 12, 20, 100…; nunca con 0, 8, 16 u 80).
    ``gran_total`` es NOT NULL (default 0): el caso ``None`` de ``importes_iva`` no
    llega desde la base; lo cubre el 0."""

    IVAS = (-1, 0, 3, 4, 8, 12, 15, 16, 20, 80, 100)
    IMPORTES = (
        "0.00", "0.01", "0.02", "0.05", "0.13", "0.99", "1.00", "1.16", "1.17", "1.25",
        "99.99", "100.00", "108.00", "116.00", "116.01", "180.00", "12345.67", "99999999.99",
    )

    @classmethod
    def setUpTestData(cls):
        empresa = Empresa.objects.create(codigo="ec811-iva", razon_social="EC811 IVA SA")
        Cotizacion.objects.bulk_create([
            Cotizacion(empresa=empresa, gran_total=Decimal(total), iva=iva)
            for iva in cls.IVAS for total in cls.IMPORTES
        ])

    def test_sql_igual_a_importes_iva(self):
        from ventas.api.cotizaciones_listado import IMPORTE_SIN_IVA
        from ventas.api.serializers import importes_iva

        filas = list(Cotizacion.objects.filter(empresa__codigo="ec811-iva").annotate(sql=IMPORTE_SIN_IVA))
        self.assertEqual(len(filas), len(self.IVAS) * len(self.IMPORTES))
        empates = 0
        for cot in filas:
            python = importes_iva(cot)[0]
            with self.subTest(gran_total=cot.gran_total, iva=cot.iva):
                if cot.iva > 0:
                    exacto_centavos = cot.gran_total * 100 * 100 / (100 + cot.iva)
                    empate = exacto_centavos % 1 == Decimal("0.5")
                else:
                    empate = False
                if empate:
                    # Única diferencia admitida: la mitad hacia arriba contra al par.
                    empates += 1
                    self.assertIn(cot.sql - python, (Decimal("0"), Decimal("0.01")))
                    self.assertEqual((100 + cot.iva) % 8, 0)
                else:
                    self.assertEqual(cot.sql, python)
        # El caso límite existe en la malla (p. ej. 0.13 con IVA 4): la prueba lo ejerce.
        self.assertGreater(empates, 0)

    def test_sin_empates_en_las_tasas_reales(self):
        """Con IVA 0, 8, 16 y 80 (las que hay en la base) SQL y Python coinciden siempre."""
        from ventas.api.cotizaciones_listado import IMPORTE_SIN_IVA
        from ventas.api.serializers import importes_iva

        for cot in Cotizacion.objects.filter(empresa__codigo="ec811-iva", iva__in=(0, 8, 16, 80)).annotate(sql=IMPORTE_SIN_IVA):
            with self.subTest(gran_total=cot.gran_total, iva=cot.iva):
                self.assertEqual(cot.sql, importes_iva(cot)[0])


class CotizacionParametrosFiltroTests(_CotizacionesModoServidorBase, TestCase):
    """EC-811 (revisión): ``PARAMETROS_FILTRO`` es la única lista de los filtros. Todo
    lo que lee ``filtrar`` debe estar en ella y lo deben aceptar ``kpis/`` y
    ``tablero/`` (si no, el listado filtra y ellas responden 400)."""

    def _leidos_por_filtrar(self):
        from django.http import QueryDict
        from rest_framework.request import Request
        from rest_framework.test import APIRequestFactory
        from ventas.api import cotizaciones_listado

        leidos = set()

        class Espia(QueryDict):
            def get(self, key, default=None):
                leidos.add(key)
                return super().get(key, default)

        request = Request(APIRequestFactory().get("/x/"))
        request._request.GET = Espia(mutable=True)
        cotizaciones_listado.filtrar(request, Cotizacion.objects.none())
        return leidos

    def test_filtrar_solo_lee_parametros_de_la_lista(self):
        from ventas.api import cotizaciones_listado

        leidos = self._leidos_por_filtrar()
        self.assertTrue(leidos)
        self.assertEqual(leidos, set(cotizaciones_listado.PARAMETROS_FILTRO))

    def test_kpis_y_tablero_aceptan_cada_filtro_que_lee_filtrar(self):
        valores = {
            "q": "acme", "estatus": "1,3", "cliente": str(self.acme.pk), "vendedor": str(self.ana.pk),
            "fecha_desde": "2026-03-01", "fecha_hasta": "2026-03-31",
            "moneda": "MXN", "piezas_min": "1", "piezas_max": "100",
            "importe_sin_iva_min": "1.50", "importe_sin_iva_max": "100",
        }
        leidos = self._leidos_por_filtrar()
        self.assertLessEqual(leidos, set(valores), "falta un valor de ejemplo para un filtro nuevo")
        for url in (f"{COTIZACIONES_URL}kpis/", f"{COTIZACIONES_URL}tablero/"):
            for nombre in sorted(leidos):
                with self.subTest(url=url, parametro=nombre):
                    resp = self._get(url, {nombre: valores[nombre]})
                    self.assertEqual(resp.status_code, 200, resp.content)

    def test_schema_documenta_los_mismos(self):
        from ventas.api import cotizaciones_listado
        from ventas.api.views import PARAMETROS_FILTRO_COTIZACIONES

        self.assertEqual({p.name for p in PARAMETROS_FILTRO_COTIZACIONES}, set(cotizaciones_listado.PARAMETROS_FILTRO))


class CotizacionOpcionesDeduplicadasTests(_CotizacionesModoServidorBase, TestCase):
    """EC-811 (revisión): ``opciones/`` deduplica los clientes antes de armar la
    etiqueta. Mismas opciones, etiquetas, orden y alcance que agregar sobre cada
    cotización, en una consulta que no crece con las cotizaciones."""

    URL = f"{COTIZACIONES_URL}opciones/"

    def _referencia(self, user):
        """Lo que respondía la versión anterior: una etiqueta por cotización visible,
        deduplicada en Python."""
        from nucleo.opciones_filtros import clave_orden
        from ventas.scope import cotizaciones_base, cotizaciones_visibles

        visibles = cotizaciones_visibles(cotizaciones_base(), user).select_related("cliente")
        clientes, sin_cliente = {}, False
        for cot in visibles:
            if cot.cliente is None:
                sin_cliente = True
                continue
            etiqueta = (cot.cliente.razon_social or "").strip() or cot.cliente.nombre or ""
            clientes[cot.cliente_id] = (etiqueta.strip(), (cot.cliente.nombre or "").strip())
        opciones = sorted(
            ({"value": pk, "label": label, "nombre": nombre} for pk, (label, nombre) in clientes.items()),
            key=lambda o: (clave_orden(o["label"]), o["value"]),
        )
        if sin_cliente:
            opciones.append({"value": "sin_cliente", "label": "Sin cliente"})
        return {"cliente": opciones}

    def test_igual_a_la_referencia_para_cada_alcance(self):
        # Varias cotizaciones del mismo cliente y un cliente de otra empresa ligado a
        # una cotización propia (dato anómalo que existe en la copia): se sigue viendo,
        # como en el listado.
        for _ in range(3):
            self._cotizacion(self.empresa, self.ana, self.acme, self.mxn, 1, "1.00", self.base)
        self._cotizacion(self.empresa, self.beto, self.secreto, self.mxn, 1, "1.00", self.base)
        for user in (self.admin, self.ana, self.beto, self.admin_b, self.sin_empresa):
            with self.subTest(user=user.username):
                resp = self._get(user=user)
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.json()["cliente"], self._referencia(user)["cliente"])

    def test_un_cliente_con_muchas_cotizaciones_es_una_opcion(self):
        for _ in range(5):
            self._cotizacion(self.empresa, self.admin, self.acme, self.usd, 2, "1.00", self.base)
        valores = [o["value"] for o in self._get().json()["cliente"]]
        self.assertEqual(valores.count(self.acme.pk), 1)

    def test_solo_sin_cliente(self):
        solo = Usuario.objects.create(username="solo@811.test", email="solo@811.test", empresa=self.empresa)
        _lectura_pedidos(solo, clave="R-CRM-COTIZACIONES")  # opciones/ pide el código del listado (#1811)
        self._cotizacion(self.empresa, solo, None, self.mxn, 1, "1.00", self.base)
        self._cotizacion(self.empresa, solo, None, self.mxn, 1, "1.00", self.base)
        self.assertEqual(self._get(user=solo).json()["cliente"], [{"value": "sin_cliente", "label": "Sin cliente"}])

    def test_una_consulta_aunque_crezcan_cotizaciones_y_clientes(self):
        self._get()
        with self.assertNumQueries(1):
            self._get()
        for i in range(10):
            otro = Cliente.objects.create(empresa=self.empresa, nombre=f"Más {i}")
            for _ in range(3):
                self._cotizacion(self.empresa, self.admin, otro, self.mxn, 1, "1.00", self.base)
        with self.assertNumQueries(1):
            self.assertEqual(len(self._get().json()["cliente"]), 13)


class CotizacionOpcionesVendedorMonedaTests(_CotizacionesModoServidorBase, TestCase):
    """EC-1072: ``opciones/`` agrega los catálogos ``vendedor`` y ``moneda`` junto a
    ``cliente``, sobre el mismo conjunto visible y en la misma consulta."""

    URL = f"{COTIZACIONES_URL}opciones/"

    def _opciones(self, user=None):
        resp = self._get(user=user)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def _referencia(self, user):
        """Vendedores y monedas de cada cotización visible, deduplicados en Python."""
        from nucleo.opciones_filtros import clave_orden
        from ventas.scope import cotizaciones_base, cotizaciones_visibles
        from ventas.utils.helpers import nombre_para_mostrar

        visibles = cotizaciones_visibles(cotizaciones_base(), user).select_related("vendedor", "moneda")
        vendedores, monedas, sin_vendedor, sin_moneda = {}, {}, False, False
        for cot in visibles:
            if cot.vendedor is None:
                sin_vendedor = True
            else:
                v = cot.vendedor
                vendedores[v.pk] = nombre_para_mostrar(v.first_name, v.last_name, v.email)
            codigo = (cot.moneda.codigo_iso or "").strip() if cot.moneda else ""
            if codigo:
                monedas[codigo] = codigo
            else:
                sin_moneda = True
        def ordenar(d):
            return sorted(
                ({"value": pk, "label": label} for pk, label in d.items()),
                key=lambda o: (clave_orden(o["label"]), o["value"]),
            )
        vendedor, moneda = ordenar(vendedores), ordenar(monedas)
        if sin_vendedor:
            vendedor.append({"value": "sin_vendedor", "label": "Sin vendedor"})
        if sin_moneda:
            moneda.append({"value": "sin_moneda", "label": "Sin moneda"})
        return {"vendedor": vendedor, "moneda": moneda}

    def test_forma_de_los_catalogos_del_admin(self):
        Usuario.objects.filter(pk=self.beto.pk).update(first_name="Beto", last_name="Zúñiga")
        data = self._opciones()
        self.assertEqual(list(data), ["cliente", "vendedor", "moneda"])
        # Sin nombre: el correo, como ``vendedor_nombre`` del listado.
        self.assertEqual(data["vendedor"], [
            {"value": self.admin.pk, "label": "adm@811.test"},
            {"value": self.ana.pk, "label": "ana@811.test"},
            {"value": self.beto.pk, "label": "Beto Zúñiga"},
        ])
        self.assertEqual(data["moneda"], [
            {"value": "MXN", "label": "MXN"},
            {"value": "USD", "label": "USD"},
            {"value": "sin_moneda", "label": "Sin moneda"},
        ])

    def test_vendedor_ve_solo_lo_de_sus_cotizaciones(self):
        self.assertEqual(self._opciones(self.ana)["vendedor"], [{"value": self.ana.pk, "label": "ana@811.test"}])
        # Ana no tiene cotizaciones sin moneda: no aparece la opción.
        self.assertEqual([o["value"] for o in self._opciones(self.ana)["moneda"]], ["MXN", "USD"])
        self.assertEqual([o["value"] for o in self._opciones(self.beto)["moneda"]], ["MXN", "sin_moneda"])

    def test_aislamiento_por_empresa_y_sin_empresa(self):
        data = self._opciones(self.admin_b)
        self.assertEqual(data["vendedor"], [{"value": self.admin_b.pk, "label": "adm-b@811.test"}])
        self.assertEqual(data["moneda"], [{"value": "MXN", "label": "MXN"}])
        self.assertNotIn("adm-b@811.test", str(self._opciones()))
        self.assertEqual(self._opciones(self.sin_empresa), {"cliente": [], "vendedor": [], "moneda": []})

    def test_sin_vendedor_solo_si_existe_en_el_alcance(self):
        self.assertNotIn("sin_vendedor", str(self._opciones()))
        self._cotizacion(self.empresa, None, self.acme, self.mxn, 1, "1.00", self.base)
        self.assertEqual(
            self._opciones()["vendedor"][-1], {"value": "sin_vendedor", "label": "Sin vendedor"},
        )
        # Un vendedor nunca ve la opción: su alcance son sus propias cotizaciones.
        for user in (self.ana, self.beto):
            with self.subTest(user=user.username):
                self.assertNotIn("sin_vendedor", str(self._opciones(user)))

    def test_monedas_con_el_mismo_codigo_son_una_opcion(self):
        """La global y la propia de la empresa con el mismo código: una sola "MXN",
        y ``?moneda=MXN`` trae las cotizaciones de las dos (como ``kpis/``)."""
        mxn_propia = Moneda.objects.create(codigo_iso="MXN", nombre="Peso A", empresa=self.empresa)
        propia = self._cotizacion(self.empresa, self.admin, self.acme, mxn_propia, 3, "1.00", self.base)
        self.assertEqual([o["value"] for o in self._opciones()["moneda"]], ["MXN", "USD", "sin_moneda"])
        ids = self._ids({"moneda": "MXN"}, url=COTIZACIONES_URL)
        self.assertIn(propia.pk, ids)
        self.assertIn(self.c["ana_acme_mxn_1"].pk, ids)

    def test_codigo_vacio_cuenta_como_sin_moneda(self):
        for codigo in ("", "  "):
            with self.subTest(codigo=repr(codigo)):
                # Una a la vez: borra la del caso anterior.
                Cotizacion.objects.filter(moneda__nombre="Sin código").delete()
                Moneda.objects.filter(nombre="Sin código").delete()
                rara = Moneda.objects.create(codigo_iso=codigo, nombre="Sin código", empresa=self.empresa)
                cot = self._cotizacion(self.empresa, self.ana, self.acme, rara, 1, "1.00", self.base)
                monedas = self._opciones(self.ana)["moneda"]
                self.assertEqual(monedas, [
                    {"value": "MXN", "label": "MXN"}, {"value": "USD", "label": "USD"},
                    {"value": "sin_moneda", "label": "Sin moneda"},
                ])
                self.assertEqual(self._ids({"moneda": "sin_moneda"}, self.ana, url=COTIZACIONES_URL), [cot.pk])

    def test_igual_a_la_referencia_para_cada_alcance(self):
        mxn_propia = Moneda.objects.create(codigo_iso="MXN", nombre="Peso A", empresa=self.empresa)
        self._cotizacion(self.empresa, self.beto, self.acme, mxn_propia, 2, "1.00", self.base)
        self._cotizacion(self.empresa, None, None, None, 1, "1.00", self.base)
        for user in (self.admin, self.ana, self.beto, self.admin_b, self.sin_empresa):
            with self.subTest(user=user.username):
                data = self._opciones(user)
                self.assertEqual({k: data[k] for k in ("vendedor", "moneda")}, self._referencia(user))

    def test_cada_opcion_filtra_el_listado(self):
        """El ``value`` de cada opción es el parámetro del listado y trae filas."""
        data = self._opciones()
        for catalogo in ("cliente", "vendedor", "moneda"):
            for opcion in data[catalogo]:
                with self.subTest(catalogo=catalogo, value=opcion["value"]):
                    self.assertTrue(self._ids({catalogo: opcion["value"]}, url=COTIZACIONES_URL))

    def test_sigue_en_una_consulta(self):
        self._opciones()
        for i in range(4):
            vendedor = Usuario.objects.create(username=f"v{i}@1072.test", email=f"v{i}@1072.test", empresa=self.empresa)
            moneda = Moneda.objects.create(codigo_iso=f"X{i}", nombre=f"Moneda {i}", empresa=self.empresa)
            self._cotizacion(self.empresa, vendedor, self.acme, moneda, 1, "1.00", self.base)
        with self.assertNumQueries(1):
            data = self._opciones()
        self.assertEqual((len(data["vendedor"]), len(data["moneda"])), (7, 7))


class CotizacionFiltrosMonedaPiezasImporteTests(_CotizacionesModoServidorBase, TestCase):
    """EC-1072: ``moneda``, ``piezas_min``/``piezas_max`` e
    ``importe_sin_iva_min``/``importe_sin_iva_max`` en el listado, ``kpis/``,
    ``tablero/`` y ``/mesa-control/``. Rangos como los de pedidos: mínimo inclusivo y
    máximo exclusivo. Importe = la columna "Importe sin IVA" del listado (IVA 16)."""

    TODAS_A = CotizacionListadoFiltrosTests.TODAS_A

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.talla = Talla.objects.create(nombre="EC1072")
        # Piezas: ana_acme_mxn_1 = 10 (dos renglones), ana_zeta_usd_2 = 50,
        # beto_zeta_mxn_4 = 51, b_secreto_mxn_3 = 10; las demás 0.
        cls._piezas(cls.c["ana_acme_mxn_1"], 4, 6)
        cls._piezas(cls.c["ana_zeta_usd_2"], 50)
        cls._piezas(cls.c["beto_zeta_mxn_4"], 51)
        cls._piezas(cls.c["b_secreto_mxn_3"], 10)

    @classmethod
    def _piezas(cls, cot, *cantidades):
        for cantidad in cantidades:
            det = CotizacionDetalle.objects.create(cotizacion=cot, producto_nombre_externo="Gorra")
            CotizacionDetalleTalla.objects.create(cotizacion_detalle=det, talla=cls.talla, cantidad=cantidad)

    def _filas(self, params, user=None, url=None):
        resp = self._get(url, params, user)
        self.assertEqual(resp.status_code, 200, resp.content)
        return {f["id"]: f for f in resp.json()}

    def test_moneda_por_codigo_y_sin_moneda(self):
        self.assertEqual(
            self._ids({"moneda": "MXN"}),
            self._pks("ana_acme_mxn_1", "ana_sin_cliente_3", "beto_zeta_mxn_4", "admin_acme_mxn_3"),
        )
        self.assertEqual(self._ids({"moneda": " USD "}), self._pks("ana_zeta_usd_2"))
        self.assertEqual(self._ids({"moneda": "sin_moneda"}), self._pks("beto_acme_none_3"))
        # Encima del alcance del vendedor.
        self.assertEqual(self._ids({"moneda": "USD"}, self.beto), [])
        self.assertEqual(self._ids({"moneda": "sin_moneda"}, self.ana), [])

    def test_moneda_ajena_o_inexistente_no_trae_filas(self):
        """Un código bien formado fuera del alcance da ``[]``, nunca 400 (sin oráculo)."""
        self.assertEqual(self._ids({"moneda": "USD"}, self.admin_b), [])
        self.assertEqual(self._ids({"moneda": "MXN"}, self.admin_b), self._pks("b_secreto_mxn_3"))
        for codigo in ("EUR", "mxn", "1"):
            with self.subTest(moneda=codigo):
                self.assertEqual(self._ids({"moneda": codigo}), [])

    def test_moneda_invalida_400(self):
        for valor in ("MXNN", "1.5", "-1", "Sin moneda", "M,X", "ÑÑ", "MX N"):
            with self.subTest(moneda=valor):
                resp = self._get(params={"moneda": valor})
                self.assertEqual(resp.status_code, 400)
                self.assertIn("moneda", resp.json())

    def test_piezas_minimo_inclusivo_maximo_exclusivo(self):
        self.assertEqual(
            self._ids({"piezas_min": 10}), self._pks("ana_acme_mxn_1", "ana_zeta_usd_2", "beto_zeta_mxn_4"),
        )
        self.assertEqual(
            self._ids({"piezas_max": 51}),
            self._pks("ana_acme_mxn_1", "ana_zeta_usd_2", "ana_sin_cliente_3", "beto_acme_none_3", "admin_acme_mxn_3"),
        )
        self.assertEqual(self._ids({"piezas_min": 10, "piezas_max": 51}), self._pks("ana_acme_mxn_1", "ana_zeta_usd_2"))
        # Un mínimo negativo es válido (como en pedidos) y no excluye nada.
        self.assertEqual(self._ids({"piezas_min": -5}), self._pks(*self.TODAS_A))
        # Sin tallas = 0 piezas: entran si 0 cae en el rango.
        self.assertEqual(
            self._ids({"piezas_min": 0, "piezas_max": 1}),
            self._pks("ana_sin_cliente_3", "beto_acme_none_3", "admin_acme_mxn_3"),
        )
        self.assertEqual(self._ids({"piezas_max": 0}), [])
        self.assertEqual(self._ids({"piezas_min": -5, "piezas_max": 11}), self._pks(
            "ana_acme_mxn_1", "ana_sin_cliente_3", "beto_acme_none_3", "admin_acme_mxn_3",
        ))

    def test_piezas_filtradas_coinciden_con_la_columna(self):
        filas = self._filas({"piezas_min": 1, "ordering": "-importe_sin_iva"})
        self.assertEqual({pk: f["piezas"] for pk, f in filas.items()}, {
            self.c["ana_acme_mxn_1"].pk: 10, self.c["ana_zeta_usd_2"].pk: 50, self.c["beto_zeta_mxn_4"].pk: 51,
        })

    def test_piezas_invalidas_400(self):
        for nombre in ("piezas_min", "piezas_max"):
            for valor in ("1.5", "abc", "+3"):
                with self.subTest(parametro=nombre, valor=valor):
                    resp = self._get(params={nombre: valor})
                    self.assertEqual(resp.status_code, 400)
                    self.assertIn(nombre, resp.json())

    def test_importe_sin_iva_minimo_inclusivo_maximo_exclusivo(self):
        # Sin IVA (16 %): 86.21, 43.10, 8.62, 6.03, 17.24, 25.86.
        self.assertEqual(
            self._ids({"importe_sin_iva_min": "17.24"}),
            self._pks("ana_acme_mxn_1", "ana_zeta_usd_2", "beto_zeta_mxn_4", "admin_acme_mxn_3"),
        )
        self.assertEqual(
            self._ids({"importe_sin_iva_max": "43.10"}),
            self._pks("ana_sin_cliente_3", "beto_acme_none_3", "beto_zeta_mxn_4", "admin_acme_mxn_3"),
        )
        filas = self._filas({"importe_sin_iva_min": "17.24", "importe_sin_iva_max": "43.10"})
        self.assertEqual(set(filas), set(self._pks("beto_zeta_mxn_4", "admin_acme_mxn_3")))
        for fila in filas.values():
            self.assertTrue(Decimal("17.24") <= Decimal(str(fila["importe_sin_iva"])) < Decimal("43.10"))

    def test_importe_sin_iva_respeta_otro_iva(self):
        cot = self._cotizacion(self.empresa, self.admin, self.acme, self.mxn, 1, "108.00", self.base)
        Cotizacion.objects.filter(pk=cot.pk).update(iva=8)  # 108 / 1.08 = 100.00
        self.assertIn(cot.pk, self._ids({"importe_sin_iva_min": "100", "importe_sin_iva_max": "100.01"}))
        self.assertNotIn(cot.pk, self._ids({"importe_sin_iva_max": "100"}))

    def test_importe_invalido_400(self):
        for nombre in ("importe_sin_iva_min", "importe_sin_iva_max"):
            for valor in ("abc", "1.234", "123456789012"):
                with self.subTest(parametro=nombre, valor=valor):
                    resp = self._get(params={nombre: valor})
                    self.assertEqual(resp.status_code, 400)
                    self.assertIn(nombre, resp.json())

    def test_aislamiento_por_empresa(self):
        for params in ({"piezas_min": 1}, {"importe_sin_iva_min": "0"}, {"moneda": "MXN"}):
            with self.subTest(params=params):
                self.assertEqual(self._ids(params, self.admin_b), self._pks("b_secreto_mxn_3"))
                self.assertNotIn(self.c["b_secreto_mxn_3"].pk, self._ids(params))

    def test_vendedor_sin_vendedor(self):
        sin = self._cotizacion(self.empresa, None, self.acme, self.mxn, 1, "1.00", self.base)
        self.assertEqual(self._ids({"vendedor": "sin_vendedor"}), [sin.pk])
        # El vendedor no la ve (no es suya) aunque la pida; la B tampoco.
        self.assertEqual(self._ids({"vendedor": "sin_vendedor"}, self.ana), [])
        self.assertEqual(self._ids({"vendedor": "sin_vendedor"}, self.admin_b), [])
        for valor in ("x", "Sin vendedor", "1.5", "+1"):
            with self.subTest(vendedor=valor):
                resp = self._get(params={"vendedor": valor})
                self.assertEqual(resp.status_code, 400)
                self.assertIn("vendedor", resp.json())

    def test_kpis_y_tablero_coinciden_con_el_listado(self):
        for params in (
            {"moneda": "MXN"}, {"moneda": "sin_moneda"}, {"piezas_min": 10, "piezas_max": 51},
            {"importe_sin_iva_min": "17.24"}, {"piezas_min": 1, "importe_sin_iva_max": "50", "moneda": "MXN"},
            {"vendedor": "sin_vendedor"},
        ):
            with self.subTest(params=params):
                ids = self._ids(params)
                kpis = self._get(f"{COTIZACIONES_URL}kpis/", params).json()
                self.assertEqual(kpis["total"], len(ids))
                tablero = self._get(f"{COTIZACIONES_URL}tablero/", params)
                self.assertEqual(tablero.status_code, 200, tablero.content)
                columnas = tablero.json()["columnas"]
                self.assertEqual(sum(c["total"] for c in columnas), len(ids))
                self.assertEqual({f["id"] for c in columnas for f in c["results"]}, set(ids))
                for fila in (f for c in columnas for f in c["results"]):
                    self.assertEqual(fila["piezas"], self._filas(params)[fila["id"]]["piezas"])

    def test_mesa_control_aplica_los_mismos_filtros(self):
        self.assertEqual(self._ids({"moneda": "USD"}, url=MESA_CONTROL_URL), self._pks("ana_zeta_usd_2"))
        self.assertEqual(self._ids({"moneda": "MXN"}, url=MESA_CONTROL_URL), [])
        self.assertEqual(self._ids({"piezas_min": 50}, url=MESA_CONTROL_URL), self._pks("ana_zeta_usd_2"))
        self.assertEqual(self._ids({"importe_sin_iva_min": "43.11"}, url=MESA_CONTROL_URL), [])
        self.assertEqual(self._get(MESA_CONTROL_URL, {"piezas_max": "x"}).status_code, 400)
        kpis = self._get(f"{MESA_CONTROL_URL}kpis/", {"piezas_min": 10}).json()
        self.assertEqual(kpis["total"], 3)

    def test_las_consultas_no_crecen_con_los_filtros(self):
        params = {"moneda": "MXN", "piezas_min": 1, "importe_sin_iva_max": "100"}
        self._ids()
        with CaptureQueriesContext(connection) as sin_filtros:
            self._ids()
        with CaptureQueriesContext(connection) as con_filtros:
            self._ids(params)
        self.assertEqual(len(con_filtros), len(sin_filtros))
        # La subconsulta de ``piezas`` del SELECT y la pasada agrupada del WHERE
        # (``filtrar_piezas``): ninguna se repite.
        sql = con_filtros.captured_queries[-1]["sql"]
        self.assertEqual(sql.count("SUM("), 2)


class MesaControlOpcionesTests(_MesaControlModoServidorBase, TestCase):
    """EC-1072: ``GET /mesa-control/opciones/``: los catálogos de
    ``/cotizaciones/opciones/`` sobre el alcance del listado de Mesa de Control
    (estatus [2, 5], toda la empresa para el operador), con el permiso de lectura del
    listado."""

    URL = f"{MESA_CONTROL_URL}opciones/"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        # Una en revisión en la B, para que su catálogo no quede vacío.
        cls.c["b_secreto_mxn_2"] = cls._cotizacion(
            cls.empresa_b, cls.admin_b, cls.secreto, cls.mxn, 2, "5.00", cls.base,
        )

    def _opciones(self, user=None, params=None):
        resp = self._get(params=params, user=user)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def _esperado_a(self):
        return {
            "cliente": [{"value": self.zeta.pk, "label": "Zeta comercial", "nombre": "Zeta comercial"}],
            "vendedor": [
                {"value": self.ana.pk, "label": "ana@811.test"},
                {"value": self.beto.pk, "label": "beto@811.test"},
            ],
            "moneda": [{"value": "USD", "label": "USD"}],
        }

    def test_solo_estatus_2_y_5_aunque_haya_otros(self):
        """ACME, el admin y MXN sólo están en cotizaciones 1, 3 y 4: no aparecen."""
        for user in (self.admin, self.mesa):
            with self.subTest(user=user.username):
                self.assertEqual(self._opciones(user), self._esperado_a())

    def test_mesa_no_admin_ve_toda_la_empresa(self):
        self.assertFalse(Cotizacion.objects.filter(vendedor=self.mesa).exists())
        self.assertEqual(len(self._opciones(self.mesa)["vendedor"]), 2)
        # ``/cotizaciones/opciones/`` lo acota a sus cotizaciones como vendedor (ninguna).
        resp = self._get(f"{COTIZACIONES_URL}opciones/", user=self.mesa)
        self.assertEqual((resp.status_code, resp.json()), (200, {"cliente": [], "vendedor": [], "moneda": []}))

    def test_sin_cliente_y_sin_moneda_solo_si_existen_en_el_alcance(self):
        self.assertNotIn("sin_cliente", str(self._opciones(self.mesa)))
        # Sin cliente y sin moneda, pero AUTORIZADA (3): sigue sin aparecer.
        self._cotizacion(self.empresa, self.admin, None, None, 3, "1.00", self.base)
        self.assertEqual(self._opciones(self.mesa), self._esperado_a())
        self._cotizacion(self.empresa, self.admin, None, None, 2, "1.00", self.base)
        data = self._opciones(self.mesa)
        self.assertEqual(data["cliente"][-1], {"value": "sin_cliente", "label": "Sin cliente"})
        self.assertEqual(data["moneda"][-1], {"value": "sin_moneda", "label": "Sin moneda"})
        self.assertEqual([o["value"] for o in data["vendedor"]], [self.admin.pk, self.ana.pk, self.beto.pk])
        # Mesa ve toda la empresa: una en revisión sin vendedor agrega "Sin vendedor".
        self.assertNotIn("sin_vendedor", str(data))
        sin = self._cotizacion(self.empresa, None, self.zeta, self.usd, 2, "1.00", self.base)
        self.assertEqual(self._opciones(self.mesa)["vendedor"][-1], {"value": "sin_vendedor", "label": "Sin vendedor"})
        self.assertEqual(self._ids({"vendedor": "sin_vendedor"}, self.mesa, url=MESA_CONTROL_URL), [sin.pk])

    def test_nunca_ve_otra_empresa(self):
        esperado_b = {
            "cliente": [{"value": self.secreto.pk, "label": "Secreto SA", "nombre": "secreto"}],
            "vendedor": [{"value": self.admin_b.pk, "label": "adm-b@811.test"}],
            "moneda": [{"value": "MXN", "label": "MXN"}],
        }
        for user in (self.mesa_b, self.admin_b):
            with self.subTest(user=user.username):
                self.assertEqual(self._opciones(user), esperado_b)
        for user in (self.mesa, self.admin):
            with self.subTest(user=user.username):
                texto = str(self._opciones(user))
                self.assertNotIn("Secreto", texto)
                self.assertNotIn("adm-b@811.test", texto)

    def test_sin_permiso_de_lectura_misma_respuesta_que_el_listado(self):
        listado = self._get(MESA_CONTROL_URL, user=self.sin_permiso)
        opciones = self._get(user=self.sin_permiso)
        self.assertEqual(listado.status_code, 403)
        self.assertEqual((opciones.status_code, opciones.json()), (listado.status_code, listado.json()))

    def test_rol_de_mesa_sin_codigo_de_lectura_es_403(self):
        """El departamento MESACONTROL lo hace operador (``es_mesa_control``) pero sin
        un código ``R-*`` no lee el listado: tampoco sus catálogos."""
        operador = Usuario.objects.create(username="mesa-nr@1072.test", email="mesa-nr@1072.test", empresa=self.empresa)
        rol = Rol.objects.create(
            empresa=self.empresa, codigo="MESACONTROL-0009", nombre="Mesa-de-control", estatus=Rol.Estatus.ACTIVO,
        )
        UsuarioRol.objects.create(usuario=operador, rol=rol, empresa=self.empresa)
        self.assertEqual(self._get(MESA_CONTROL_URL, user=operador).status_code, 403)
        self.assertEqual(self._get(user=operador).status_code, 403)

    def test_con_lectura_pero_sin_rol_de_mesa_vacio_como_el_listado(self):
        self.assertEqual(self._ids(user=self.ana, url=MESA_CONTROL_URL), [])
        vacio = {"cliente": [], "vendedor": [], "moneda": []}
        self.assertEqual(self._opciones(self.ana), vacio)
        self.assertEqual(self._opciones(self.sin_empresa), vacio)

    def test_no_reacciona_a_filtros_y_rechaza_parametros(self):
        for params in ({"estatus": "3"}, {"cliente": self.zeta.pk}, {"moneda": "USD"}, {"otro": "1"}):
            with self.subTest(params=params):
                resp = self._get(params=params, user=self.mesa)
                self.assertEqual(resp.status_code, 400)
                self.assertIn("parametros", resp.json())
        self.assertEqual(self._opciones(self.mesa, {"format": "json"}), self._esperado_a())

    def test_una_consulta(self):
        self._opciones(self.admin)
        with self.assertNumQueries(1):
            self._opciones(self.admin)
        for i in range(5):
            otro = Cliente.objects.create(empresa=self.empresa, nombre=f"Otro {i}")
            self._cotizacion(self.empresa, self.beto, otro, self.mxn, 2, "1.00", self.base)
        with self.assertNumQueries(1):
            self.assertEqual(len(self._opciones(self.admin)["cliente"]), 6)


class PedidoPreOrdenOpEstatusTests(TestCase):
    """EC-968: el ``pre_orden`` del detalle del pedido y cada ``pre_ordenes[]`` de
    ``documentos/`` traen ``op_estatus``/``op_estatus_display`` de la OP ligada
    (``null`` sin OP), con el mismo número de consultas con o sin OP."""

    setUpTestData = classmethod(PedidoTrazabilidadTests.setUpTestData.__func__)
    setUp = PedidoTrazabilidadTests.setUp
    _siguiente = PedidoTrazabilidadTests._siguiente
    _pedido = PedidoTrazabilidadTests._pedido

    def _con_pre_orden(self, estatus_op=None):
        from produccion.models import PreOrdenProduccion
        pedido = self._pedido()
        op = None
        if estatus_op is not None:
            op = OrdenProduccion.objects.create(
                empresa=self.empresa, sucursal=self.sucursal, pedido=pedido,
                folio_op=self._siguiente("OP"), estatus_op=estatus_op,
            )
        PreOrdenProduccion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pedido=pedido,
            estatus=PreOrdenProduccion.Estatus.CONVERTIDA if op else PreOrdenProduccion.Estatus.PENDIENTE_VALIDAR,
            op=op,
        )
        return pedido

    def _get(self, url):
        client = APIClient()
        client.force_authenticate(user=self.admin)
        with CaptureQueriesContext(connection) as ctx:
            resp = client.get(url)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json(), len(ctx.captured_queries)

    def _ambas(self, pedido):
        detalle, n_detalle = self._get(f"/api/v1/ventas/pedidos/{pedido.pk}/")
        docs, n_docs = self._get(f"/api/v1/ventas/pedidos/{pedido.pk}/documentos/")
        (fila,) = docs["pre_ordenes"]
        return detalle["pre_orden"], fila, (n_detalle, n_docs)

    def test_op_estatus_sin_op_activa_y_cancelada(self):
        E = OrdenProduccion.EstatusOrdenProduccion
        casos = ((None, None, None), (E.BORDANDO, 3, "En produccion"), (E.CANCELADO, 7, "Cancelado"))
        consultas = set()
        for estatus_op, codigo, etiqueta in casos:
            with self.subTest(estatus_op=estatus_op):
                resumen, fila, n = self._ambas(self._con_pre_orden(estatus_op))
                self.assertEqual((resumen["op_estatus"], resumen["op_estatus_display"]), (codigo, etiqueta))
                self.assertEqual((fila["op_estatus"], fila["op_estatus_display"]), (codigo, etiqueta))
                consultas.add(n)
        # Mismas consultas con y sin OP (la OP va en la misma subconsulta/consulta).
        self.assertEqual(len(consultas), 1, consultas)


class PedidoDocumentosPreOrdenOmitidaTests(TestCase):
    """#1437: en ``documentos/`` un pedido del resurtido que ``crear-op`` omitió (cancelado,
    de baja u otra sucursal) sigue viendo la pre-orden, pero sin la OP, que no es suya,
    con ``omitido`` y el ``motivo_omision`` que guardó ``crear-op`` (EC-980)."""

    setUpTestData = classmethod(PedidoTrazabilidadTests.setUpTestData.__func__)
    setUp = PedidoTrazabilidadTests.setUp
    _siguiente = PedidoTrazabilidadTests._siguiente
    _pedido = PedidoTrazabilidadTests._pedido

    def _fila(self, pedido):
        client = APIClient()
        client.force_authenticate(user=self.admin)
        with CaptureQueriesContext(connection) as ctx:
            resp = client.get(f"/api/v1/ventas/pedidos/{pedido.pk}/documentos/")
        self.assertEqual(resp.status_code, 200, resp.content)
        (fila,) = resp.json()["pre_ordenes"]
        return fila, len(ctx.captured_queries)

    def test_pedido_omitido_ve_la_pre_orden_sin_la_op(self):
        from produccion.models import OrdenProduccionPedido, PreOrdenProduccion

        principal, ligado, cancelado, legado = (self._pedido() for _ in range(4))
        Pedido.objects.filter(pk=cancelado.pk).update(estatus=Pedido.ESTATUS_CANCELADO)
        op = OrdenProduccion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pedido=principal, folio_op=self._siguiente("OP"),
            estatus_op=OrdenProduccion.EstatusOrdenProduccion.BORDANDO,
        )
        OrdenProduccionPedido.objects.create(op=op, pedido=ligado)
        pre = PreOrdenProduccion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, origen=PreOrdenProduccion.Origen.RESURTIDO,
            estatus=PreOrdenProduccion.Estatus.CONVERTIDA, op=op,
            pedidos_omitidos=[{"id": cancelado.pk, "folio": cancelado.folio, "motivo": "cancelado"}],
        )
        pre.pedidos.add(principal, ligado, cancelado, legado)

        consultas = set()
        for pedido, omitido, motivo in (
            (principal, False, None), (ligado, False, None),
            (cancelado, True, "cancelado"),
            (legado, True, None),  # convertida sin registro de omisiones: el motivo no se conoce
        ):
            with self.subTest(pedido=pedido.folio):
                fila, n = self._fila(pedido)
                consultas.add(n)
                self.assertEqual(fila["id"], pre.pk)
                self.assertEqual((fila["omitido"], fila["motivo_omision"]), (omitido, motivo))
                if omitido:
                    self.assertEqual(
                        (fila["op_id"], fila["op_folio"], fila["op_estatus"], fila["op_estatus_display"]),
                        (None, None, None, None))
                else:
                    self.assertEqual((fila["op_id"], fila["op_folio"]), (op.pk, op.folio_op))
        self.assertEqual(len(consultas), 1, consultas)

    def test_sin_op_no_es_omitido(self):
        from produccion.models import PreOrdenProduccion

        pedido = self._pedido()
        PreOrdenProduccion.objects.create(empresa=self.empresa, sucursal=self.sucursal, pedido=pedido)
        fila, _ = self._fila(pedido)
        self.assertEqual((fila["omitido"], fila["motivo_omision"], fila["op_id"]), (False, None, None))


STOCK_DIGITAL_URL = "/api/v1/ventas/stock-digital/"


class StockDigitalTests(TestCase):
    """``/ventas/stock-digital/``: solo lectura para Vendedores y Mesa de Control.

    ``PLA-SD-M``: 10 en ALM-00 (los 99 de otro almacén PT no cuentan); pedido
    autorizado de 4 con 1 surtida por picking (comprometido 3); pedido cancelado
    de 50 (no compromete); OP pendiente de 6 con 2 recibidas (en producción 4) y
    OC autorizada de 5 (en compra 5). Disponible hoy = 10 − 3 = 7; disponibilidad
    digital = 10 + 4 + 5 − 3 = 16. ``PLA-SD-L``: sin existencia y 2 comprometidas
    → faltante de 2. ``PLA-SD-XL``: sin movimientos, todo en 0.
    """

    @classmethod
    def setUpTestData(cls):
        from compras.models import OrdenCompra, OrdenCompraDetalle, Recepcion, RecepcionDetalle
        from nucleo.models import SatFormaPago, SatMetodoPago, SatRegimenFiscal, UnidadMedida
        from produccion.models import ListaMaterialBom, OrdenProduccionDetalle
        from terceros.models import Proveedor

        cls.empresa = Empresa.objects.create(codigo="acme-sd", razon_social="ACME SD SA")
        empresa_b = Empresa.objects.create(codigo="globex-sd", razon_social="Globex SD SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="SD1", nombre="Matriz")
        cls.sucursal_b = Sucursal.objects.create(empresa=empresa_b, codigo="SDB", nombre="Globex")
        moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente SD", razon_social="Cliente SD SA")
        alm_00 = Almacen.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, codigo="ALM-00", nombre="Producto terminado",
            tipo_almacen=TipoAlmacen.PRODUCTO_TERMINADO, permite_salida=True,
        )
        apartados = Almacen.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, codigo="ALM-APT", nombre="Apartados",
            tipo_almacen=TipoAlmacen.PRODUCTO_TERMINADO,
        )
        color = Color.objects.create(nombre="Negro", codigo="NEG", codigo_hex="#000000")
        producto = Producto.objects.create(
            tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera SD", codigo="PLASD",
        )

        def variante(talla, empresa=cls.empresa, prod=producto):
            return ProductoVariante.objects.create(
                producto=prod, empresa=empresa, color=color, talla=Talla.objects.create(nombre=talla),
                sku=f"PLA-SD-{talla}", precio_base="100",
            )

        cls.var_m, cls.var_l, cls.var_xl = variante("M"), variante("L"), variante("XL")
        cls.var_b = variante(
            "B", empresa_b, Producto.objects.create(tipo=_tipo_producto(), empresa=empresa_b, nombre="Ajena"),
        )
        Existencia.objects.create(almacen=alm_00, producto_variante=cls.var_m, cantidad="10")
        Existencia.objects.create(almacen=apartados, producto_variante=cls.var_m, cantidad="99")

        cls.admin = Usuario.objects.create(
            username="admin_sd", email="admin_sd@acme.test", empresa=cls.empresa, is_admin_empresa=True,
        )
        cls.vendedor = Usuario.objects.create(
            username="vend_sd", email="vend_sd@acme.test", empresa=cls.empresa, sucursal_default=cls.sucursal,
        )
        cls.almacenista = Usuario.objects.create(username="wms_sd", email="wms_sd@acme.test", empresa=cls.empresa)
        for usuario, codigo, claves in (
            (cls.vendedor, "VENTAS-SD", CLAVES_LECTURA_VENTAS),
            (cls.almacenista, "WMS-SD", ("R-WMS-PICKING",)),
        ):
            rol = Rol.objects.create(empresa=cls.empresa, codigo=codigo, nombre=codigo, estatus=Rol.Estatus.ACTIVO)
            UsuarioRol.objects.create(usuario=usuario, rol=_con_claves(rol, claves), empresa=cls.empresa)

        def pedido(folio, estatus, tallas):
            p = Pedido.objects.create(
                empresa=cls.empresa, sucursal=cls.sucursal, cliente=cliente, moneda=moneda,
                estatus=estatus, folio=folio, fecha_confirmacion=timezone.now(),
            )
            det = PedidoDetalle.objects.create(pedido=p, producto=producto)
            return p, [
                PedidoDetalleTalla.objects.create(pedido_detalle=det, talla=v.talla, variante=v, cantidad=c)
                for v, c in tallas
            ]

        cls.pedido, (talla_m, _) = pedido("P-SD-1", Pedido.ESTATUS_AUTORIZADA, [(cls.var_m, 4), (cls.var_l, 2)])
        pedido("P-SD-2", Pedido.ESTATUS_CANCELADO, [(cls.var_m, 50)])
        picking = Picking.objects.create(
            folio="PK-SD-1", empresa=cls.empresa, sucursal=cls.sucursal, pedido=cls.pedido,
            operador=cls.admin, almacen=alm_00, usuario=cls.admin,
        )
        cls.linea_m = PickingDetalle.objects.create(
            picking=picking, pedido_detalle=talla_m.pedido_detalle, pedido_detalle_talla=talla_m,
            producto_variante=cls.var_m, cantidad_solicitada=4, cantidad_asignada=1, cantidad_surtida=1,
        )

        unidad = UnidadMedida.objects.create(clave="PZA-SD", nombre="Pieza")
        bom = ListaMaterialBom.objects.create(empresa=cls.empresa, producto_variante=cls.var_m, activo=True)
        op = OrdenProduccion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, folio_op="OP-SD-1",
            estatus_op=OrdenProduccion.EstatusOrdenProduccion.PENDIENTE, fecha_entrega_estimada=date(2026, 12, 15),
        )
        op_det = OrdenProduccionDetalle.objects.create(
            op=op, bom=bom, cantidad=6, unidad=unidad, producto_variante=cls.var_m,
        )
        completada = OrdenProduccion.objects.create(  # ya entró: no cuenta
            empresa=cls.empresa, sucursal=cls.sucursal, folio_op="OP-SD-2",
            estatus_op=OrdenProduccion.EstatusOrdenProduccion.COMPLETADO,
        )
        OrdenProduccionDetalle.objects.create(
            op=completada, bom=bom, cantidad=500, unidad=unidad, producto_variante=cls.var_m,
        )
        recepcion = Recepcion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, almacen=alm_00, usuario=cls.admin, folio="RC-SD-1",
            fecha_recepcion=timezone.now(), tipo_origen=Recepcion.TipoOrigen.ORDEN_PRODUCCION, op=op,
            estatus=Recepcion.EstatusRecepcion.PARCIAL,
        )
        RecepcionDetalle.objects.create(
            recepcion=recepcion, producto=producto, producto_variante=cls.var_m, orden_produccion_detalle=op_det,
            cantidad_recibida=2,
        )

        proveedor = Proveedor.objects.create(
            empresa=cls.empresa, nombre="Proveedor SD", moneda=moneda,
            sat_regimen_fiscal=SatRegimenFiscal.objects.create(codigo="601", descripcion="General de Ley"),
            sat_forma_pago=SatFormaPago.objects.create(codigo="03", descripcion="Transferencia"),
            sat_metodo_pago=SatMetodoPago.objects.create(codigo="PUE", descripcion="Pago en una sola exhibición"),
            codigo="PROV-SD", razon_social="Proveedor SD SA", telefono="8100000000",
            contacto_principal="Contacto", rfc="XAXX010101000", email="p@acme-sd.test",
        )
        # Autorizada cuenta; el borrador todavía no es una compra.
        for estatus, cantidad in (
            (OrdenCompra.EstatusOrdenCompra.AUTORIZADA, 5), (OrdenCompra.EstatusOrdenCompra.BORRADOR, 80),
        ):
            oc = OrdenCompra.objects.create(
                empresa=cls.empresa, sucursal=cls.sucursal, proveedor=proveedor, moneda=moneda, usuario=cls.admin,
                fecha_oc=timezone.now().date(), estatus=estatus, fecha_entrega_estimada=date(2026, 12, 1),
            )
            OrdenCompraDetalle.objects.create(
                orden_compra=oc, producto=producto, producto_variante=cls.var_m, sucursal=cls.sucursal,
                cantidad=cantidad,
            )

    def _get(self, url, user=None):
        client = APIClient()
        client.force_authenticate(user or self.vendedor)
        return client.get(url)

    def _filas(self, url, user=None):
        resp = self._get(url, user)
        self.assertEqual(resp.status_code, 200, resp.content)
        return {f["variante_id"]: f for f in resp.data["results"]}

    def test_totales_por_sku(self):
        filas = self._filas(STOCK_DIGITAL_URL)
        # Por talla (EC-1080): ``M`` y luego las desconocidas ``L``, ``XL``; sin la otra empresa.
        self.assertEqual(list(filas), [self.var_m.pk, self.var_l.pk, self.var_xl.pk])
        m = filas[self.var_m.pk]
        self.assertEqual(
            {k: m[k] for k in ("existencia_real", "comprometido", "en_produccion", "en_compra",
                               "disponible_hoy", "disponible_digital")},
            {"existencia_real": 10, "comprometido": 3, "en_produccion": 4, "en_compra": 5,
             "disponible_hoy": 7, "disponible_digital": 16},
        )
        self.assertEqual(m["proxima_entrada"], date(2026, 12, 1))  # la más cercana de OP y OC
        l = filas[self.var_l.pk]
        self.assertEqual((l["existencia_real"], l["comprometido"], l["disponible_digital"]), (0, 2, -2))
        self.assertEqual(filas[self.var_xl.pk]["disponible_digital"], 0)

    def test_detalle_explica_de_donde_sale(self):
        resp = self._get(f"{STOCK_DIGITAL_URL}{self.var_m.pk}/")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual([e["almacen"] for e in resp.data["existencias"]], ["ALM-00"])
        (comp,) = resp.data["compromisos"]
        self.assertEqual((comp["folio"], comp["pedida"], comp["surtida"], comp["pendiente"]), ("P-SD-1", 4, 1, 3))
        (op,) = resp.data["entradas_produccion"]
        self.assertEqual((op["folio"], op["recibido"], op["pendiente"]), ("OP-SD-1", 2, 4))
        (oc,) = resp.data["entradas_compra"]
        self.assertEqual((oc["proveedor"], oc["pendiente"]), ("Proveedor SD", 5))
        fila = self._filas(f"{STOCK_DIGITAL_URL}?variantes={self.var_m.pk}")[self.var_m.pk]
        for clave in ("existencia_real", "comprometido", "en_produccion", "en_compra", "disponible_digital"):
            self.assertEqual(resp.data[clave], fila[clave], clave)

    # --- En tránsito interno: lo recibido fuera de ALM-00 que sigue ahí (#1648, #1650) ---

    def _almacen(self, codigo, tipo, estatus="ACTIVO", sucursal=None):
        return Almacen.objects.create(
            empresa=self.empresa, sucursal=sucursal or self.sucursal, codigo=codigo, nombre=codigo,
            tipo_almacen=tipo, estatus=estatus,
        )

    def _transito(self, params=""):
        """``en_transito_interno`` de ``PLA-SD-M`` (el listado y el detalle coinciden) y el
        desglose por almacén del detalle."""
        fila = self._filas(f"{STOCK_DIGITAL_URL}?variantes={self.var_m.pk}{params}")[self.var_m.pk]
        detalle = self._get(f"{STOCK_DIGITAL_URL}{self.var_m.pk}/?{params.lstrip('&')}").data
        self.assertEqual(fila["en_transito_interno"], detalle["en_transito_interno"])
        return fila["en_transito_interno"], [(e["almacen"], e["cantidad"]) for e in detalle["transito_interno"]]

    def test_en_transito_interno_no_cuenta_lo_surtido_a_pedidos(self):
        """#1648: lo que el picking pasó de ALM-00 a apartados, bordado o reflejantes ya
        se vendió (su compromiso se liberó). No llegó por recepción ni va en camino a
        ALM-00, sea cual sea el tipo del almacén: los 99 de ``ALM-APT`` (PT) son eso."""
        for codigo, tipo in (
            ("BOR-SD", TipoAlmacen.MATERIA_PRIMA), ("REF-SD", TipoAlmacen.PRODUCTO_TERMINADO),
            ("CUA-SD", TipoAlmacen.CUARENTENA),
        ):
            Existencia.objects.create(almacen=self._almacen(codigo, tipo), producto_variante=self.var_m, cantidad=7)
        self.assertEqual(self._transito(), (0, []))
        m = self._filas(STOCK_DIGITAL_URL)[self.var_m.pk]
        self.assertEqual((m["existencia_real"], m["disponible_hoy"], m["disponible_digital"]), (10, 7, 16))

    def test_en_transito_interno_es_lo_recibido_fuera_de_alm_00(self):
        """#1650: PT de la OC recibido en un almacén MP (como ALM-02 «AVIOS»): 4 recibidas
        − 1 rechazada = 3 en ese almacén. Ya no está en camino (en compra 5 − 3 = 2) ni en
        ALM-00: se ve aquí. Lo que ese almacén tenga de más no cuenta (tope: lo recibido).
        Al trasladar 2 a ALM-00 quedan 1 aquí y 12 de existencia real: no se cuenta dos veces."""
        avios = self._almacen("AVI-SD", TipoAlmacen.MATERIA_PRIMA)
        self._rechazo(self._recepcion_oc(4, almacen=avios), 1)
        existencia = Existencia.objects.create(almacen=avios, producto_variante=self.var_m, cantidad=3)
        self.assertEqual(self._transito(), (3, [("AVI-SD", 3)]))
        m = self._filas(STOCK_DIGITAL_URL)[self.var_m.pk]
        self.assertEqual((m["existencia_real"], m["en_compra"], m["disponible_digital"]), (10, 2, 13))

        Existencia.objects.filter(pk=existencia.pk).update(cantidad=50)
        self.assertEqual(self._transito(), (3, [("AVI-SD", 3)]))

        Existencia.objects.filter(pk=existencia.pk).update(cantidad=1)
        Existencia.objects.filter(almacen__codigo="ALM-00", producto_variante=self.var_m).update(cantidad=12)
        self.assertEqual(self._transito(), (1, [("AVI-SD", 1)]))
        m = self._filas(STOCK_DIGITAL_URL)[self.var_m.pk]
        self.assertEqual((m["existencia_real"], m["disponible_digital"]), (12, 15))

    def test_en_transito_interno_sin_liberar_o_cancelado_no_cuenta(self):
        """Lo que Calidad no ha liberado (Borrador, En calidad) sigue en ``en_compra``
        (#1649), no aquí; una recepción cancelada o inactiva no cuenta."""
        from compras.models import Recepcion

        E = Recepcion.EstatusRecepcion
        avios = self._almacen("AVI-SD", TipoAlmacen.MATERIA_PRIMA)
        renglon = self._recepcion_oc(4, almacen=avios)
        Existencia.objects.create(almacen=avios, producto_variante=self.var_m, cantidad=4)
        for cambios in ({"estatus": E.EN_CALIDAD}, {"estatus": E.BORRADOR}, {"estatus": E.CANCELADA},
                        {"activo": False}):
            Recepcion.objects.filter(pk=renglon.recepcion_id).update(**{"estatus": E.PARCIAL, "activo": True, **cambios})
            with self.subTest(**{k: str(v) for k, v in cambios.items()}):
                self.assertEqual(self._transito(), (0, []))
        Recepcion.objects.filter(pk=renglon.recepcion_id).update(estatus=E.EN_CALIDAD, activo=True)
        self.assertEqual(self._filas(STOCK_DIGITAL_URL)[self.var_m.pk]["en_compra"], 5)

    def test_almacen_de_transito_cuenta_completo(self):
        """Un almacén de tipo Tránsito cuenta todo lo que tiene, si está activo y en la sucursal pedida."""
        otra = Sucursal.objects.create(empresa=self.empresa, codigo="SD2", nombre="Norte")
        for codigo, estatus, sucursal, cantidad in (
            ("TRA-SD", "ACTIVO", self.sucursal, 7), ("TRA-INA-SD", "INACTIVO", self.sucursal, 30),
            ("TRA-N-SD", "ACTIVO", otra, 5),
        ):
            almacen = self._almacen(codigo, TipoAlmacen.TRANSITO, estatus=estatus, sucursal=sucursal)
            Existencia.objects.create(almacen=almacen, producto_variante=self.var_m, cantidad=cantidad)
        self.assertEqual(self._transito(), (12, [("TRA-SD", 7), ("TRA-N-SD", 5)]))
        self.assertEqual(self._transito(f"&sucursal={self.sucursal.pk}"), (7, [("TRA-SD", 7)]))

    def test_consultas_no_crecen_con_transito(self):
        def consultas(url):
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self._get(url).status_code, 200)
            return len(ctx.captured_queries)

        urls = (f"{STOCK_DIGITAL_URL}?page_size=3", f"{STOCK_DIGITAL_URL}?solo=existencia",
                f"{STOCK_DIGITAL_URL}{self.var_m.pk}/")
        antes = [consultas(url) for url in urls]
        for i, tipo in enumerate((TipoAlmacen.MATERIA_PRIMA, TipoAlmacen.TRANSITO, TipoAlmacen.PRODUCTO_TERMINADO)):
            almacen = self._almacen(f"T{i}-SD", tipo)
            self._rechazo(self._recepcion_oc(2, folio=f"RC-T{i}-SD", almacen=almacen), 1)
            for variante in (self.var_m, self.var_l, self.var_xl):
                Existencia.objects.create(almacen=almacen, producto_variante=variante, cantidad=3)
        self.assertEqual([consultas(url) for url in urls], antes)

    # --- ``?solo=`` pagina en la BD (#1664) ---

    def test_solo_pagina_en_la_bd(self):
        """Con ``solo`` la página sale de la BD con los SKUs que cumplen (``COUNT`` +
        ``LIMIT``), en el orden del listado: ya no se traen todos los ids del filtro."""
        url = f"{STOCK_DIGITAL_URL}?solo=comprometidos&page_size=1"
        primera = self._get(url).data
        self.assertEqual((primera["count"], [f["variante_id"] for f in primera["results"]]), (2, [self.var_m.pk]))
        (m,) = primera["results"]
        self.assertEqual((m["variante_id"], m["comprometido"], m["disponible_digital"]), (self.var_m.pk, 3, 16))
        self.assertEqual([f["variante_id"] for f in self._get(f"{url}&page=2").data["results"]], [self.var_l.pk])
        self.assertEqual(self._get(f"{url}&page=3").status_code, 404)
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self._get(url).status_code, 200)
        de_variantes = [q["sql"] for q in ctx.captured_queries if q["sql"].startswith('SELECT "variantes_producto"."id"')]
        self.assertTrue(de_variantes)
        # La página (``LIMIT``) o sus SKUs por id (``in_bulk``); ninguna trae todo el filtro.
        self.assertTrue(
            all(" LIMIT " in sql or ' WHERE "variantes_producto"."id" IN (' in sql for sql in de_variantes), de_variantes,
        )

    def test_ningun_solo_acepta_skus_sin_movimientos(self):
        # Con ``solo`` el listado solo mira los SKUs que traen totales: los demás nunca cumplen.
        from ventas.services import stock_digital as servicio

        for nombre, cumple in servicio.FILTROS_SOLO.items():
            self.assertFalse(cumple(servicio.TOTALES_VACIOS), nombre)

    def test_surtir_o_cancelar_libera_el_compromiso(self):
        PickingDetalle.objects.filter(pk=self.linea_m.pk).update(cantidad_asignada=4, cantidad_surtida=4)
        resp = self._get(f"{STOCK_DIGITAL_URL}{self.var_m.pk}/")
        self.assertEqual((resp.data["comprometido"], resp.data["compromisos"]), (0, []))
        Pedido.objects.filter(pk=self.pedido.pk).update(estatus=Pedido.ESTATUS_CANCELADO)
        self.assertEqual(self._get(f"{STOCK_DIGITAL_URL}{self.var_l.pk}/").data["comprometido"], 0)

    def test_filtros(self):
        def ids(params):
            return list(self._filas(f"{STOCK_DIGITAL_URL}?{params}"))

        self.assertEqual(ids("solo=faltantes"), [self.var_l.pk])
        self.assertEqual(ids("solo=comprometidos"), [self.var_m.pk, self.var_l.pk])
        self.assertEqual(ids("solo=entradas"), [self.var_m.pk])
        self.assertEqual(ids("q=sd-xl"), [self.var_xl.pk])
        # ``?q=`` también por nombre de la variante o del producto, nunca de otra empresa, y
        # junto con ``solo`` (sobre los SKUs que cumplen).
        ProductoVariante.objects.filter(pk=self.var_l.pk).update(nombre="Edición especial")
        self.assertEqual(ids("q=ESPECIAL"), [self.var_l.pk])
        self.assertEqual(ids("q=playera%20sd"), [self.var_m.pk, self.var_l.pk, self.var_xl.pk])
        self.assertEqual(ids("q=ajena"), [])
        self.assertEqual(ids("q=especial&solo=comprometidos"), [self.var_l.pk])
        self.assertEqual(ids("q=sd-xl&solo=comprometidos"), [])
        # Con ``solo`` los totales son los de toda la empresa activa, nunca los de otra.
        alm_b = Almacen.objects.create(
            empresa=self.var_b.empresa, sucursal=self.sucursal_b, codigo="ALM-00", nombre="PT B",
            tipo_almacen=TipoAlmacen.PRODUCTO_TERMINADO,
        )
        Existencia.objects.create(almacen=alm_b, producto_variante=self.var_b, cantidad=5)
        self.assertEqual(ids("solo=existencia"), [self.var_m.pk])
        self.assertEqual(ids(f"sucursal={self.sucursal.pk}&solo=existencia"), [self.var_m.pk])
        for params in ("solo=otro", f"sucursal={self.sucursal_b.pk}", "variantes=1,x", "talla=abc"):
            self.assertEqual(self._get(f"{STOCK_DIGITAL_URL}?{params}").status_code, 400, params)

    def test_sucursal_con_la_regla_de_mis_sucursales(self):
        """#1799: ``?sucursal=`` acepta lo mismo que ofrece ``mis-sucursales``: activa y,
        para quien no es admin, una de sus sucursales permitidas (M2M o por defecto)."""
        otra = Sucursal.objects.create(empresa=self.empresa, codigo="SD2", nombre="Norte")
        inactiva = Sucursal.objects.create(empresa=self.empresa, codigo="SD3", nombre="Cerrada", activo=False)
        lista = f"{STOCK_DIGITAL_URL}?sucursal="
        detalle = f"{STOCK_DIGITAL_URL}{self.var_m.pk}/?sucursal="
        # El vendedor: su sucursal por defecto sí; otra de la empresa no asignada, no.
        self.assertEqual(self._get(f"{lista}{self.sucursal.pk}").status_code, 200)
        for url in (lista, detalle):
            resp = self._get(f"{url}{otra.pk}")
            self.assertEqual(resp.status_code, 400, url)
            self.assertIn("sucursal", resp.data)
        # Asignada por el M2M, ya pasa.
        self.vendedor.sucursales.add(otra)
        self.assertEqual(self._get(f"{lista}{otra.pk}").status_code, 200)
        self.assertEqual(self._get(f"{detalle}{otra.pk}").status_code, 200)
        # El admin de empresa ve cualquier sucursal activa de su empresa, nunca una inactiva.
        self.assertEqual(self._get(f"{lista}{otra.pk}", self.admin).status_code, 200)
        self.vendedor.sucursales.add(inactiva)
        for user in (self.vendedor, self.admin):
            for url in (lista, detalle):
                self.assertEqual(self._get(f"{url}{inactiva.pk}", user).status_code, 400, (user, url))

    def test_permisos_alcance_y_solo_lectura(self):
        self.assertEqual(self._get(STOCK_DIGITAL_URL, self.almacenista).status_code, 403)
        self.assertEqual(self._get(f"{STOCK_DIGITAL_URL}{self.var_m.pk}/", self.almacenista).status_code, 403)
        self.assertEqual(self._get(STOCK_DIGITAL_URL, self.admin).status_code, 200)
        self.assertEqual(self._get(f"{STOCK_DIGITAL_URL}{self.var_b.pk}/").status_code, 404)  # otra empresa
        client = APIClient()
        client.force_authenticate(self.admin)
        # Método que la ruta no tiene: 405, no el 403 de ``LecturaPorCodigo`` (#1505).
        self.assertEqual(client.post(STOCK_DIGITAL_URL, {}).status_code, 405)
        for page_size in ("abc", "0", "201"):
            self.assertEqual(self._get(f"{STOCK_DIGITAL_URL}?page_size={page_size}").status_code, 400, page_size)
        # Sin empresa activa no se ve nada, tampoco con ``solo`` o ``q``.
        sin_empresa = Usuario.objects.create(username="root_sd", email="root_sd@acme.test", is_superuser=True)
        for params in ("", "?solo=existencia", "?q=pla&solo=comprometidos"):
            resp = self._get(f"{STOCK_DIGITAL_URL}{params}", sin_empresa)
            self.assertEqual((resp.status_code, resp.data["count"]), (200, 0), params)

    def test_consultas_no_crecen_con_los_skus(self):
        def consultas(params):
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self._get(f"{STOCK_DIGITAL_URL}?{params}").status_code, 200)
            return len(ctx.captured_queries)

        for extra in ("", "&q=pla-sd", "&solo=comprometidos", "&q=playera&solo=comprometidos"):
            self.assertEqual(consultas(f"page_size=1{extra}"), consultas(f"page_size=3{extra}"), extra)

    def test_orden_por_producto_color_y_talla_canonica(self):
        """EC-1080: producto y color por su código Proscai (el prefijo del SKU) y, dentro,
        tallas de chica a grande, no por el sufijo del SKU. Una talla desconocida (``CES``)
        va tras las conocidas y una variante sin talla al final; ``sku``/``pk`` desempatan.
        Igual entre páginas y con ``?variantes=``, sin consultas de más."""
        prod_a = Producto.objects.create(
            tipo=_tipo_producto(), empresa=self.empresa, nombre="Zeta (va primero por código)", cod_proscai="A00001",
        )
        prod_b = Producto.objects.create(
            tipo=_tipo_producto(), empresa=self.empresa, nombre="Alfa", cod_proscai="B00001",
        )
        gris = Color.objects.create(nombre="Gris", codigo="111", codigo_hex="#888888", cod_proscai="GRO")
        caqui = Color.objects.create(nombre="Caqui", codigo="999", codigo_hex="#C3B091", cod_proscai="CAQ")

        def v(prod, color, talla):
            t = Talla.objects.get_or_create(nombre=talla)[0] if talla else None
            sufijo = {"2XCH": "2XC"}.get(talla, talla or "SIN")
            return ProductoVariante.objects.create(
                producto=prod, empresa=self.empresa, color=color, talla=t,
                sku=f"{prod.cod_proscai}{color.cod_proscai}{sufijo}", precio_base="100",
            )

        # Creadas en desorden: el orden no sale de la captura.
        b_gro_m = v(prod_b, gris, "M")
        a_gro_xg, a_gro_ch, a_gro_2xch = v(prod_a, gris, "XG"), v(prod_a, gris, "CH"), v(prod_a, gris, "2XCH")
        a_caq_sin, a_caq_ces, a_caq_g, a_caq_xch = (
            v(prod_a, caqui, None), v(prod_a, caqui, "CES"), v(prod_a, caqui, "G"), v(prod_a, caqui, "XCH"),
        )
        a_gro_2xg, a_gro_m = v(prod_a, gris, "2XG"), v(prod_a, gris, "M")
        esperado = [
            a_caq_xch, a_caq_g, a_caq_ces, a_caq_sin,  # CAQ antes que GRO
            a_gro_2xch, a_gro_ch, a_gro_m, a_gro_xg, a_gro_2xg,
            b_gro_m,
        ]
        esperado = [x.pk for x in esperado]
        nuevos = set(esperado)

        def ids(url):
            resp = self._get(url)
            self.assertEqual(resp.status_code, 200, resp.content)
            return [f["variante_id"] for f in resp.data["results"]]

        # El catálogo: los de la fixture (``cod_proscai`` vacío) van antes; aquí los nuevos.
        self.assertEqual([i for i in ids(f"{STOCK_DIGITAL_URL}?page_size=200") if i in nuevos], esperado)
        # Entre páginas, sin huecos ni repetidos.
        paginado = []
        for pagina in range(1, 5):
            paginado += ids(f"{STOCK_DIGITAL_URL}?page_size=4&page={pagina}")
        self.assertEqual([i for i in paginado if i in nuevos], esperado)
        self.assertEqual(len(paginado), len(set(paginado)))
        # Con ``?variantes=`` (en desorden), el mismo orden.
        lista = ",".join(str(i) for i in reversed(esperado))
        self.assertEqual(ids(f"{STOCK_DIGITAL_URL}?variantes={lista}"), esperado)
        self.assertEqual(ids(f"{STOCK_DIGITAL_URL}?variantes={lista}&page_size=3&page=2"), esperado[3:6])
        # Mismas consultas con 1 o 10 SKUs en la página.
        with CaptureQueriesContext(connection) as uno:
            ids(f"{STOCK_DIGITAL_URL}?variantes={esperado[0]}")
        with CaptureQueriesContext(connection) as diez:
            ids(f"{STOCK_DIGITAL_URL}?variantes={lista}")
        self.assertEqual(len(uno), len(diez))

    # --- Rechazos de Calidad (#1424) y ``estatus_display`` (#1426), pruebas de #1467 ---

    def _recepcion_oc(self, recibida, folio="RC-SD-OC", estatus=None, almacen=None):
        """Recepción parcial de la OC autorizada (5 de ``PLA-SD-M``) con ``recibida`` piezas,
        en ``almacen`` (ALM-00 si no se da)."""
        from compras.models import OrdenCompra, OrdenCompraDetalle, Recepcion, RecepcionDetalle

        det = OrdenCompraDetalle.objects.select_related("orden_compra").get(
            orden_compra__empresa=self.empresa, orden_compra__estatus=OrdenCompra.EstatusOrdenCompra.AUTORIZADA,
        )
        recepcion = Recepcion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal,
            almacen=almacen or Almacen.objects.get(empresa=self.empresa, codigo="ALM-00"),
            usuario=self.admin, folio=folio, fecha_recepcion=timezone.now(),
            tipo_origen=Recepcion.TipoOrigen.ORDEN_COMPRA, orden_compra=det.orden_compra,
            proveedor=det.orden_compra.proveedor, estatus=estatus or Recepcion.EstatusRecepcion.PARCIAL,
        )
        return RecepcionDetalle.objects.create(
            recepcion=recepcion, producto=det.producto, producto_variante=self.var_m, orden_compra_detalle=det,
            cantidad_recibida=recibida,
        )

    def _rechazo(self, recepcion_detalle, rechazada, estado="rechazada"):
        """Inspección de Calidad de la recepción con ``rechazada`` piezas rechazadas."""
        from compras.models import CalidadInspeccion, CalidadInspeccionDetalle
        from hr.models import Empleado, Puesto
        from nucleo.models import Departamento

        inspector = Empleado.objects.filter(empresa=self.empresa).first() or Empleado.objects.create(
            empresa=self.empresa, sucursal=self.sucursal,
            departamento=Departamento.objects.create(
                empresa=self.empresa, sucursal=self.sucursal, codigo="CAL-SD", nombre="Calidad",
            ),
            puesto=Puesto.objects.create(empresa=self.empresa, nombre="Inspector SD"),
            numero_empleado="EMP-SD", nombre="Ana", apellido_paterno="Lopez", fecha_ingreso=timezone.localdate(),
        )
        inspeccion = CalidadInspeccion.objects.create(
            recepcion=recepcion_detalle.recepcion, inspector=inspector, fecha=timezone.localdate(), estado=estado,
        )
        CalidadInspeccionDetalle.objects.create(
            calidad_inspeccion=inspeccion, recepcion_detalle=recepcion_detalle,
            cantidad_inspeccionada=rechazada, cantidad_rechazada=rechazada, resultado="rechazo",
        )

    def _recepcion_op(self):
        from compras.models import RecepcionDetalle

        return RecepcionDetalle.objects.get(recepcion__folio="RC-SD-1")  # 2 de los 6 de OP-SD-1

    def test_rechazos_de_calidad_vuelven_a_por_recibir(self):
        """OP: 2 recibidas − 1 rechazada → en producción 6 − 1 = 5; la inspección anulada no resta.
        OC: 3 recibidas − 1 rechazada → en compra 5 − 2 = 3. Disponibilidad digital 10 + 5 + 3 − 3."""
        from compras.models import CalidadInspeccion

        self._rechazo(self._recepcion_op(), 1)
        self._rechazo(self._recepcion_op(), 1, estado=CalidadInspeccion.ESTADO_ANULADA)
        self._rechazo(self._recepcion_oc(3), 1)
        m = self._filas(STOCK_DIGITAL_URL)[self.var_m.pk]
        self.assertEqual((m["en_produccion"], m["en_compra"], m["disponible_digital"]), (5, 3, 15))
        detalle = self._get(f"{STOCK_DIGITAL_URL}{self.var_m.pk}/").data
        (op,) = detalle["entradas_produccion"]
        self.assertEqual((op["cantidad"], op["recibido"], op["pendiente"]), (6, 1, 5))
        (oc,) = detalle["entradas_compra"]
        self.assertEqual((oc["cantidad"], oc["recibido"], oc["pendiente"]), (5, 2, 3))
        for clave in ("en_produccion", "en_compra", "disponible_digital"):
            self.assertEqual(detalle[clave], m[clave], clave)

    def test_recepcion_cancelada_o_inactiva_no_cuenta_ni_sus_rechazos(self):
        from compras.models import Recepcion

        renglon = self._recepcion_oc(3)
        self._rechazo(renglon, 1)
        for cambios in ({"estatus": Recepcion.EstatusRecepcion.CANCELADA}, {"activo": False}):
            Recepcion.objects.filter(pk=renglon.recepcion_id).update(
                **{"estatus": Recepcion.EstatusRecepcion.PARCIAL, "activo": True, **cambios}
            )
            with self.subTest(**{k: str(v) for k, v in cambios.items()}):
                self.assertEqual(self._filas(STOCK_DIGITAL_URL)[self.var_m.pk]["en_compra"], 5)

    def test_pendiente_nunca_negativo(self):
        """Recibido de más: la OC sale de las entradas (pendiente 0, no −2); un rechazo la regresa."""
        renglon = self._recepcion_oc(7)
        self.assertEqual(self._filas(STOCK_DIGITAL_URL)[self.var_m.pk]["en_compra"], 0)
        self.assertEqual(self._get(f"{STOCK_DIGITAL_URL}{self.var_m.pk}/").data["entradas_compra"], [])
        self._rechazo(renglon, 4)  # neto 3 de 5
        self.assertEqual(self._filas(STOCK_DIGITAL_URL)[self.var_m.pk]["en_compra"], 2)

    def test_consultas_no_crecen_con_rechazos(self):
        def consultas(url):
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self._get(url).status_code, 200)
            return len(ctx.captured_queries)

        urls = (f"{STOCK_DIGITAL_URL}?page_size=3", f"{STOCK_DIGITAL_URL}{self.var_m.pk}/")
        antes = [consultas(url) for url in urls]
        self._rechazo(self._recepcion_op(), 1)
        self._rechazo(self._recepcion_oc(3), 1)
        self.assertEqual([consultas(url) for url in urls], antes)

    def test_estatus_display_en_tipo_oracion(self):
        """El código sigue en ``estatus``; ``estatus_display`` en tipo oración y con acentos."""
        from compras.models import OrdenCompra

        Pedido.objects.filter(pk=self.pedido.pk).update(estatus=Pedido.ESTATUS_EN_PROCESO)
        OrdenCompra.objects.filter(
            empresa=self.empresa, estatus=OrdenCompra.EstatusOrdenCompra.AUTORIZADA,
        ).update(estatus=OrdenCompra.EstatusOrdenCompra.PARCIALMENTE_RECIBIDA)
        E = OrdenProduccion.EstatusOrdenProduccion
        for estatus, etiqueta in ((E.PREPARACION, "Preparación"), (E.BORDANDO, "En producción"), (E.REVISION, "Revisión")):
            OrdenProduccion.objects.filter(folio_op="OP-SD-1").update(estatus_op=estatus)
            detalle = self._get(f"{STOCK_DIGITAL_URL}{self.var_m.pk}/").data
            (op,) = detalle["entradas_produccion"]
            self.assertEqual((op["estatus"], op["estatus_display"]), (estatus, etiqueta))
        (compromiso,) = detalle["compromisos"]
        self.assertEqual(
            (compromiso["estatus"], compromiso["estatus_display"]), (Pedido.ESTATUS_EN_PROCESO, "En proceso"),
        )
        (oc,) = detalle["entradas_compra"]
        self.assertEqual(
            (oc["estatus"], oc["estatus_display"]),
            (OrdenCompra.EstatusOrdenCompra.PARCIALMENTE_RECIBIDA, "Parcialmente recibida"),
        )

    # --- ``?variantes=`` (#1651, #1652) y recepciones en Calidad (#1649) ---

    def test_variantes_presente_y_vacio_no_trae_nada(self):
        """Sin el parámetro, el catálogo; presente y vacío, ninguno (como ``,,``)."""
        self.assertEqual(self._get(STOCK_DIGITAL_URL).data["count"], 3)
        for params in ("variantes=", "variantes=,,", "variantes=%20", "variantes=&solo=existencia"):
            resp = self._get(f"{STOCK_DIGITAL_URL}?{params}")
            self.assertEqual((resp.status_code, resp.data["count"]), (200, 0), params)

    def test_tope_de_variantes_sobre_ids_distintos(self):
        repetidos = ",".join([str(self.var_m.pk)] * 201)
        self.assertEqual(list(self._filas(f"{STOCK_DIGITAL_URL}?variantes={repetidos}")), [self.var_m.pk])
        distintos = ",".join(str(10**9 + i) for i in range(201))
        resp = self._get(f"{STOCK_DIGITAL_URL}?variantes={distintos}")
        self.assertEqual((resp.status_code, resp.data), (400, {"variantes": ["Máximo 200 ids."]}))
        resp = self._get(f"{STOCK_DIGITAL_URL}?variantes={repetidos},x")
        self.assertEqual((resp.status_code, list(resp.data)), (400, ["variantes"]))

    def test_recepcion_en_calidad_sigue_por_entrar(self):
        """Borrador o En calidad: llegó, pero sin ``Existencia`` hasta que Calidad la
        libera. Sigue en ``en_compra``/``en_produccion`` aunque la OC/OP ya se haya
        dado por recibida; al liberarla deja de contar ahí (#1649)."""
        from compras.models import OrdenCompra, Recepcion, RecepcionDetalle

        E = Recepcion.EstatusRecepcion
        renglon = self._recepcion_oc(3, estatus=E.EN_CALIDAD)
        m = self._filas(STOCK_DIGITAL_URL)[self.var_m.pk]
        self.assertEqual((m["en_compra"], m["disponible_digital"]), (5, 16))
        (oc,) = self._get(f"{STOCK_DIGITAL_URL}{self.var_m.pk}/").data["entradas_compra"]
        self.assertEqual((oc["recibido"], oc["en_calidad"], oc["pendiente"]), (0, 3, 5))

        # Recibida de más y en Calidad: cuenta lo que llegó, no lo pedido.
        RecepcionDetalle.objects.filter(pk=renglon.pk).update(cantidad_recibida=7)
        self.assertEqual(self._filas(STOCK_DIGITAL_URL)[self.var_m.pk]["en_compra"], 7)

        # La OC ya se dio por recibida: sigue contando lo que está en Calidad (también en Borrador).
        OrdenCompra.objects.filter(pk=renglon.recepcion.orden_compra_id).update(
            estatus=OrdenCompra.EstatusOrdenCompra.RECIBIDA,
        )
        for estatus in (E.EN_CALIDAD, E.BORRADOR):
            Recepcion.objects.filter(pk=renglon.recepcion_id).update(estatus=estatus)
            with self.subTest(estatus=estatus.label):
                self.assertEqual(self._filas(STOCK_DIGITAL_URL)[self.var_m.pk]["en_compra"], 7)
                (oc,) = self._get(f"{STOCK_DIGITAL_URL}{self.var_m.pk}/").data["entradas_compra"]
                self.assertEqual((oc["estatus_display"], oc["en_calidad"], oc["pendiente"]), ("Recibida", 7, 7))

        # Calidad la liberó: ya está en el inventario, la OC cerrada sale de las entradas.
        Recepcion.objects.filter(pk=renglon.recepcion_id).update(estatus=E.CERRADA)
        self.assertEqual(self._filas(STOCK_DIGITAL_URL)[self.var_m.pk]["en_compra"], 0)
        self.assertEqual(self._get(f"{STOCK_DIGITAL_URL}{self.var_m.pk}/").data["entradas_compra"], [])

        # OP Completada con lo recibido en Calidad: cuenta; la que no tiene nada ahí (OP-SD-2), no.
        rc_op = self._recepcion_op()
        Recepcion.objects.filter(pk=rc_op.recepcion_id).update(estatus=E.EN_CALIDAD)
        OrdenProduccion.objects.filter(folio_op="OP-SD-1").update(
            estatus_op=OrdenProduccion.EstatusOrdenProduccion.COMPLETADO,
        )
        self.assertEqual(self._filas(STOCK_DIGITAL_URL)[self.var_m.pk]["en_produccion"], 2)
        (op,) = self._get(f"{STOCK_DIGITAL_URL}{self.var_m.pk}/").data["entradas_produccion"]
        self.assertEqual((op["folio"], op["recibido"], op["en_calidad"], op["pendiente"]), ("OP-SD-1", 0, 2, 2))

    def test_consultas_no_crecen_con_recepciones_en_calidad(self):
        from compras.models import Recepcion

        def consultas(url):
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self._get(url).status_code, 200)
            return len(ctx.captured_queries)

        urls = (f"{STOCK_DIGITAL_URL}?page_size=3", f"{STOCK_DIGITAL_URL}?solo=entradas",
                f"{STOCK_DIGITAL_URL}{self.var_m.pk}/")
        antes = [consultas(url) for url in urls]
        self._recepcion_oc(3, estatus=Recepcion.EstatusRecepcion.EN_CALIDAD)
        self._recepcion_oc(1, folio="RC-SD-OC2", estatus=Recepcion.EstatusRecepcion.BORRADOR)
        self.assertEqual([consultas(url) for url in urls], antes)

    # --- Próxima entrada con folio y tipo (formato de lista de vendedores) ---

    def _proxima(self, variante=None):
        """``(fecha, folio, tipo)`` de la próxima entrada de ``variante``. Los tres caminos que
        la calculan dan lo mismo: la página del listado, ``?solo=`` (totales de toda la
        empresa) y el detalle."""
        variante = variante or self.var_m
        claves = ("proxima_entrada", "proxima_entrada_folio", "proxima_entrada_tipo")
        fila = self._filas(f"{STOCK_DIGITAL_URL}?variantes={variante.pk}")[variante.pk]
        proxima = tuple(fila[k] for k in claves)
        detalle = self._get(f"{STOCK_DIGITAL_URL}{variante.pk}/").data
        self.assertEqual(tuple(detalle[k] for k in claves), proxima)
        con_solo = self._filas(f"{STOCK_DIGITAL_URL}?variantes={variante.pk}&solo=entradas")
        self.assertEqual(tuple(con_solo[variante.pk][k] for k in claves) if con_solo else (None,) * 3, proxima)
        return proxima

    def test_proxima_entrada_con_folio_y_tipo(self):
        """La OP u OC con la fecha estimada más cercana, sin fecha al final; el mismo día,
        producción antes que compra. Sin entradas, las tres nulas."""
        from compras.models import OrdenCompra

        oc = OrdenCompra.objects.filter(estatus=OrdenCompra.EstatusOrdenCompra.AUTORIZADA, empresa=self.empresa)
        oc.update(folio="OC-SD-1")
        op = OrdenProduccion.objects.filter(folio_op="OP-SD-1")
        # La OC (1 dic) llega antes que la OP (15 dic).
        self.assertEqual(self._proxima(), (date(2026, 12, 1), "OC-SD-1", "compra"))
        self.assertEqual(self._proxima(self.var_xl), (None, None, None))
        oc.update(fecha_entrega_estimada=date(2026, 12, 20))
        self.assertEqual(self._proxima(), (date(2026, 12, 15), "OP-SD-1", "produccion"))
        oc.update(fecha_entrega_estimada=date(2026, 12, 15))
        self.assertEqual(self._proxima(), (date(2026, 12, 15), "OP-SD-1", "produccion"))
        # Sin fecha va al final: gana la OC aunque la OP sea de producción.
        op.update(fecha_entrega_estimada=None)
        self.assertEqual(self._proxima(), (date(2026, 12, 15), "OC-SD-1", "compra"))
        # Ninguna tiene fecha: la fecha es nula, pero el folio y el tipo dicen qué viene.
        oc.update(fecha_entrega_estimada=None)
        self.assertEqual(self._proxima(), (None, "OP-SD-1", "produccion"))

    def test_proxima_entrada_entre_varias_op(self):
        """Entre OP manda la fecha, no el folio; el mismo día, el folio menor. Igual en el
        listado (la primera de cada tipo sale en la misma consulta agrupada) y en el detalle."""
        from compras.models import OrdenCompra
        from nucleo.models import UnidadMedida
        from produccion.models import ListaMaterialBom, OrdenProduccionDetalle

        OrdenCompra.objects.filter(empresa=self.empresa).update(fecha_entrega_estimada=date(2027, 1, 31))
        op0 = OrdenProduccion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, folio_op="OP-SD-0",
            estatus_op=OrdenProduccion.EstatusOrdenProduccion.PREPARACION, fecha_entrega_estimada=date(2026, 12, 20),
        )
        OrdenProduccionDetalle.objects.create(
            op=op0, bom=ListaMaterialBom.objects.get(producto_variante=self.var_m), cantidad=3,
            unidad=UnidadMedida.objects.get(clave="PZA-SD"), producto_variante=self.var_m,
        )
        self.assertEqual(self._proxima(), (date(2026, 12, 15), "OP-SD-1", "produccion"))
        OrdenProduccion.objects.filter(pk=op0.pk).update(fecha_entrega_estimada=date(2026, 12, 15))
        self.assertEqual(self._proxima(), (date(2026, 12, 15), "OP-SD-0", "produccion"))

    # --- ``?agrupar=producto``: la página es de productos ---

    def _ids(self, url, user=None):
        resp = self._get(url, user)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.data["count"], [f["variante_id"] for f in resp.data["results"]]

    def test_agrupar_por_producto(self):
        """``count`` y ``page_size`` cuentan productos y cada página trae todos los SKUs de sus
        productos, en el orden del listado: ningún producto queda partido entre páginas."""
        gris = Color.objects.create(nombre="Gris AG", codigo="112", codigo_hex="#888888", cod_proscai="GRA")
        polo = Producto.objects.create(tipo=_tipo_producto(), empresa=self.empresa, nombre="Polo AG", cod_proscai="A00002")
        pantalon = Producto.objects.create(
            tipo=_tipo_producto(), empresa=self.empresa, nombre="Pantalón AG", cod_proscai="B00002",
        )

        def v(prod, talla):
            return ProductoVariante.objects.create(
                producto=prod, empresa=self.empresa, color=gris, talla=Talla.objects.get_or_create(nombre=talla)[0],
                sku=f"{prod.cod_proscai}GRA{talla}", precio_base="100",
            )

        polo_g, polo_ch, polo_m = v(polo, "G"), v(polo, "CH"), v(polo, "M")  # en desorden
        pantalon_m = v(pantalon, "M")
        fixture = [self.var_m.pk, self.var_l.pk, self.var_xl.pk]  # ``cod_proscai`` vacío: va primero
        polos = [polo_ch.pk, polo_m.pk, polo_g.pk]
        url = f"{STOCK_DIGITAL_URL}?agrupar=producto"

        paginas = [self._ids(f"{url}&page_size=1&page={n}") for n in (1, 2, 3)]
        self.assertEqual(paginas, [(3, fixture), (3, polos), (3, [pantalon_m.pk])])
        self.assertEqual(self._get(f"{url}&page_size=1&page=4").status_code, 404)
        # Juntas, las páginas son el listado de siempre; 20 productos por omisión.
        self.assertEqual(sum((ids for _, ids in paginas), []), self._ids(STOCK_DIGITAL_URL)[1])
        self.assertEqual(self._ids(url), (3, fixture + polos + [pantalon_m.pk]))
        self.assertEqual(self._ids(f"{url}&page_size=2&page=2"), (3, [pantalon_m.pk]))
        # Los filtros siguen siendo por SKU: solo los que pasan, y cuentan sus productos.
        self.assertEqual(polo_m.talla_id, self.var_m.talla_id)  # la misma «M»
        self.assertEqual(
            self._ids(f"{url}&talla={self.var_m.talla_id}&page_size=2"), (3, [self.var_m.pk, polo_m.pk]),
        )
        self.assertEqual(self._ids(f"{url}&solo=comprometidos"), (1, [self.var_m.pk, self.var_l.pk]))
        self.assertEqual(self._ids(f"{url}&q=polo%20ag"), (1, polos))
        self.assertEqual(self._ids(f"{url}&q=A00002GRAM"), (1, [polo_m.pk]))
        self.assertEqual(self._ids(f"{url}&variantes={pantalon_m.pk},{polo_g.pk}"), (2, [polo_g.pk, pantalon_m.pk]))
        self.assertEqual(self._ids(f"{url}&q=ajena"), (0, []))  # nunca otra empresa
        # Mismas filas y totales que sin agrupar (más ``entradas``, que solo vienen agrupando).
        agrupadas = {f["variante_id"]: f for f in self._get(url).data["results"]}
        fila_m = dict(agrupadas[self.var_m.pk])
        self.assertEqual(len(fila_m.pop("entradas")), 2)
        self.assertEqual(fila_m, self._filas(STOCK_DIGITAL_URL)[self.var_m.pk])
        # Sin empresa activa, nada.
        sin_empresa = Usuario.objects.create(username="root_ag", email="root_ag@acme.test", is_superuser=True)
        self.assertEqual(self._ids(url, sin_empresa), (0, []))

    def test_agrupar_valida_y_no_suma_consultas(self):
        otro = Producto.objects.create(tipo=_tipo_producto(), empresa=self.empresa, nombre="Otro AG", cod_proscai="C1")
        for talla in ("CH", "M"):
            ProductoVariante.objects.create(
                producto=otro, empresa=self.empresa, color=self.var_m.color,
                talla=Talla.objects.get_or_create(nombre=f"AG-{talla}")[0], sku=f"C1-{talla}", precio_base="100",
            )
        for params, clave in (("agrupar=talla", "agrupar"), ("agrupar=producto&page_size=51", "page_size"),
                              ("agrupar=producto&page_size=0", "page_size")):
            resp = self._get(f"{STOCK_DIGITAL_URL}?{params}")
            self.assertEqual(resp.status_code, 400, params)
            self.assertIn(clave, resp.data)
        # También calienta el orden de tallas, que se invalida al crear tallas.
        self.assertEqual(self._ids(f"{STOCK_DIGITAL_URL}?agrupar=PRODUCTO&page_size=50")[0], 2)

        def consultas(params):
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self._get(f"{STOCK_DIGITAL_URL}?agrupar=producto&{params}").status_code, 200)
            return len(ctx.captured_queries)

        # 1 producto con 3 SKUs contra 2 con 5.
        for extra in ("", "&q=a", "&solo=existencia"):
            self.assertEqual(consultas(f"page_size=1{extra}"), consultas(f"page_size=2{extra}"), extra)

    def test_agrupar_trae_entradas_por_orden(self):
        """Con ``agrupar=producto`` cada SKU trae las OP y OC que le traen piezas
        (``{tipo, id, folio, fecha_entrega_estimada, pendiente}``) en el orden de la próxima
        entrada: la primera es ``proxima_entrada``. Una orden con dos renglones del mismo SKU
        es una entrada; sus ``pendiente`` suman ``en_produccion`` + ``en_compra``, de las
        mismas consultas. Sin agrupar no vienen."""
        from compras.models import OrdenCompra
        from nucleo.models import UnidadMedida
        from produccion.models import ListaMaterialBom, OrdenProduccionDetalle

        oc = OrdenCompra.objects.get(estatus=OrdenCompra.EstatusOrdenCompra.AUTORIZADA, empresa=self.empresa)
        # El mismo día que OP-SD-1 (pendiente 6 − 2 recibidas = 4): producción va primero.
        OrdenCompra.objects.filter(pk=oc.pk).update(folio="OC-SD-1", fecha_entrega_estimada=date(2026, 12, 15))
        op1 = OrdenProduccion.objects.get(folio_op="OP-SD-1")
        url = f"{STOCK_DIGITAL_URL}?agrupar=producto"

        def consultas():
            with CaptureQueriesContext(connection) as ctx:
                filas = self._filas(url)
            return len(ctx.captured_queries), filas

        antes, _ = consultas()
        otra = Sucursal.objects.create(empresa=self.empresa, codigo="SD2", nombre="Otra SD")
        op3 = OrdenProduccion.objects.create(  # sin fecha: al final
            empresa=self.empresa, sucursal=otra, folio_op="OP-SD-3",
            estatus_op=OrdenProduccion.EstatusOrdenProduccion.PREPARACION,
        )
        unidad = UnidadMedida.objects.get(clave="PZA-SD")
        for variante, cantidad in ((self.var_m, 2), (self.var_m, 3), (self.var_l, 7)):
            OrdenProduccionDetalle.objects.create(
                op=op3, unidad=unidad, producto_variante=variante, cantidad=cantidad,
                bom=ListaMaterialBom.objects.get_or_create(
                    empresa=self.empresa, producto_variante=variante, defaults={"activo": True})[0],
            )
        despues, filas = consultas()
        self.assertEqual(despues, antes)

        def entrada(tipo, orden, folio, fecha, pendiente):
            return {"tipo": tipo, "id": orden.pk, "folio": folio, "fecha_entrega_estimada": fecha,
                    "pendiente": pendiente}

        m, l = filas[self.var_m.pk], filas[self.var_l.pk]
        self.assertEqual(m["entradas"], [
            entrada("produccion", op1, "OP-SD-1", date(2026, 12, 15), 4),
            entrada("compra", oc, "OC-SD-1", date(2026, 12, 15), 5),
            entrada("produccion", op3, "OP-SD-3", None, 5),
        ])
        self.assertEqual(sum(e["pendiente"] for e in m["entradas"]), m["en_produccion"] + m["en_compra"])
        self.assertEqual(
            (m["proxima_entrada"], m["proxima_entrada_folio"], m["proxima_entrada_tipo"]),
            (date(2026, 12, 15), "OP-SD-1", "produccion"),
        )
        self.assertEqual(l["entradas"], [entrada("produccion", op3, "OP-SD-3", None, 7)])
        self.assertEqual(l["en_produccion"], 7)
        self.assertEqual(filas[self.var_xl.pk]["entradas"], [])
        # Lo mismo con ``solo`` (totales de toda la empresa); con ``sucursal``, solo las suyas.
        con_solo = self._filas(f"{url}&solo=entradas")
        self.assertEqual((con_solo[self.var_m.pk]["entradas"], con_solo[self.var_l.pk]["entradas"]),
                         (m["entradas"], l["entradas"]))
        self.assertNotIn(self.var_xl.pk, con_solo)
        de_matriz = self._filas(f"{url}&sucursal={self.sucursal.pk}", self.admin)
        self.assertEqual(de_matriz[self.var_m.pk]["entradas"], m["entradas"][:2])
        self.assertEqual(de_matriz[self.var_l.pk]["entradas"], [])
        # Sin agrupar, las filas no cambian.
        self.assertNotIn("entradas", self._filas(STOCK_DIGITAL_URL)[self.var_m.pk])
        self.assertNotIn("entradas", self._filas(f"{STOCK_DIGITAL_URL}?solo=entradas")[self.var_m.pk])

    # --- ``?q=`` por palabras, como buscan los vendedores ---

    def test_q_por_palabras_en_sku_producto_o_color(self):
        """Cada palabra debe aparecer en el SKU, el nombre de la variante, el del producto o
        el del color, en cualquier orden: "blusa marino" y "oxford blusa" encuentran aunque
        ningún campo tenga la frase completa. Un color nunca abre otra empresa."""
        marino = Color.objects.create(nombre="Azul Marino", codigo="113", codigo_hex="#000080", cod_proscai="MAQ")
        oxford = Color.objects.create(nombre="Gris Oxford", codigo="114", codigo_hex="#555555", cod_proscai="OXQ")
        blusa = Producto.objects.create(
            tipo=_tipo_producto(), empresa=self.empresa, nombre="Blusa Oxford Dama", cod_proscai="D00001",
        )
        basica = Producto.objects.create(
            tipo=_tipo_producto(), empresa=self.empresa, nombre="Blusa Básica", cod_proscai="D00002",
        )

        def v(prod, color):
            return ProductoVariante.objects.create(
                producto=prod, empresa=self.empresa, color=color, talla=self.var_m.talla,
                sku=f"{prod.cod_proscai}{color.cod_proscai}M", precio_base="100",
            )

        blusa_marino, blusa_gris = v(blusa, marino), v(blusa, oxford)
        basica_marino, basica_gris = v(basica, marino), v(basica, oxford)
        # ``save()`` arma el nombre con producto, color y talla, pero renombrar un producto o
        # un color no lo actualiza (y una importación puede traer otro): sin él, cada palabra
        # tiene que caer en el SKU, el producto o el color.
        ProductoVariante.objects.filter(
            pk__in=[blusa_marino.pk, blusa_gris.pk, basica_marino.pk, basica_gris.pk],
        ).update(nombre="")

        def ids(q):
            return list(self._filas(f"{STOCK_DIGITAL_URL}?page_size=200&q={q}"))

        self.assertEqual(ids("blusa%20marino"), [blusa_marino.pk, basica_marino.pk])
        self.assertEqual(ids("marino%20blusa"), [blusa_marino.pk, basica_marino.pk])
        self.assertEqual(ids("%20%20BLUSA%20%20Marino%20"), [blusa_marino.pk, basica_marino.pk])
        # «oxford» en el producto (Blusa Oxford Dama) o en el color (Gris Oxford).
        self.assertEqual(ids("oxford%20blusa"), [blusa_marino.pk, blusa_gris.pk, basica_gris.pk])
        self.assertEqual(ids("blusa%20marino%20dama"), [blusa_marino.pk])
        self.assertEqual(ids("D00002%20marino"), [basica_marino.pk])  # SKU y color
        self.assertEqual(ids("blusa%20marino%20xyz"), [])  # todas deben aparecer
        # Y en el nombre de la variante (que es como se encuentran casi siempre).
        ProductoVariante.objects.filter(pk=basica_gris.pk).update(nombre="Edición Temporada")
        self.assertEqual(ids("temporada%20blusa"), [basica_gris.pk])
        # Una sola palabra también busca en el color; «Negro» también es el color de la
        # variante de la otra empresa, que no sale.
        self.assertEqual(ids("negro"), [self.var_m.pk, self.var_l.pk, self.var_xl.pk])
        # La frase completa sigue funcionando, y con ``agrupar`` cuentan sus productos.
        self.assertEqual(ids("playera%20sd"), [self.var_m.pk, self.var_l.pk, self.var_xl.pk])
        self.assertEqual(self._ids(f"{STOCK_DIGITAL_URL}?agrupar=producto&q=marino%20blusa")[0], 2)

    def test_q_por_palabras_limite_y_consultas(self):
        palabras = [f"p{i}" for i in range(10)]
        self.assertEqual(self._get(f"{STOCK_DIGITAL_URL}?q={'%20'.join(palabras)}").status_code, 200)
        self.assertEqual(self._get(f"{STOCK_DIGITAL_URL}?q={'%20'.join(palabras + ['P0', 'p1'])}").status_code, 200)
        resp = self._get(f"{STOCK_DIGITAL_URL}?q={'%20'.join(palabras + ['p10'])}")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("q", resp.data)

        def consultas(q):
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self._get(f"{STOCK_DIGITAL_URL}?q={q}").status_code, 200)
            return len(ctx.captured_queries)

        # Productos y colores de todas las palabras salen en una sola consulta.
        self.assertEqual(consultas("playera"), consultas("playera%20sd%20negro"))

    def test_solo_pasa_los_skus_en_un_solo_parametro(self):
        """``?solo=`` filtra la página con ``id = ANY(arreglo)``, un parámetro, no con
        ``IN (%s, %s, …)``: con miles de SKUs psycopg tardaba más en armar la consulta que la
        BD en resolverla. Si ninguno cumple, la página sale vacía."""
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self._ids(f"{STOCK_DIGITAL_URL}?solo=comprometidos"), (2, [self.var_m.pk, self.var_l.pk]))
        pagina = [q["sql"] for q in ctx.captured_queries if ' LIMIT ' in q["sql"] and 'FROM "variantes_producto"' in q["sql"]]
        self.assertTrue(pagina)
        self.assertTrue(all('"variantes_producto"."id" = ANY(' in sql for sql in pagina), pagina)
        vacia = Sucursal.objects.create(empresa=self.empresa, codigo="SD9", nombre="Sin movimientos")
        for agrupar in ("", "&agrupar=producto"):
            self.assertEqual(
                self._ids(f"{STOCK_DIGITAL_URL}?solo=existencia&sucursal={vacia.pk}{agrupar}", self.admin), (0, []),
            )


PARCIALIDADES_URL = "/api/v1/ventas/pedidos/parcialidades/"


def _aplanar_como_el_front(pedidos):
    """``flattenScheduledParcialidades`` del front: una fila por elemento-objeto de las
    ``parcialidades`` de cada pedido del listado (``programacion_conf.programaciones``,
    la única copia que trae desde #1741), ``indice`` entre los válidos."""
    filas = []
    for pedido in pedidos:
        programaciones = pedido.get("parcialidades")
        validas = [p for p in programaciones if isinstance(p, dict)] if isinstance(programaciones, list) else []
        for indice, p in enumerate(validas):
            filas.append({
                "id": f"{pedido['id']}-{indice}", "pedido_id": pedido["id"], "indice": indice,
                "total_parcialidades": len(validas), "destino": p.get("destino"), "cantidad": p.get("cantidad"),
                "comentarios": p.get("comentarios") if isinstance(p.get("comentarios"), str) else "",
                "folio": pedido["folio"], "oc": pedido["oc"], "estatus": pedido["estatus"],
                "estatus_display": pedido["estatus_display"], "cliente_id": pedido["cliente"],
                "cliente_razon_social": pedido["cliente_razon_social"], "clasificacion": pedido["clasificacion"],
                "clasificacion_display": pedido["clasificacion_display"],
                "fecha_entrega_min": pedido["fecha_entrega_min"], "fecha_entrega_max": pedido["fecha_entrega_max"],
                "created_at": pedido["created_at"], "fecha_confirmacion": pedido["fecha_confirmacion"],
                "moneda": pedido["moneda"], "moneda_codigo": pedido["moneda_codigo"],
                **({"subtotal": pedido["subtotal"]} if "subtotal" in pedido else {}),
            })
    return filas


class PedidoParcialidadesTests(TestCase):
    """``GET /ventas/pedidos/parcialidades/`` (EC-1048): pedidos programados (estatus 3
    y 4) por parcialidad, paginados, filtrados y ordenados en SQL sobre la vista
    ``pedido_parcialidades``."""

    @classmethod
    def _usuario(cls, nombre, empresa, clave_departamento=None, codigos=(), **extra):
        usuario = Usuario.objects.create(
            username=f"{nombre}-ec1048", email=f"{nombre}@ec1048.test", empresa=empresa, **extra,
        )
        if clave_departamento:
            rol = Rol.objects.create(
                empresa=empresa, codigo=f"EC1048-{nombre}", nombre=nombre,
                estatus=Rol.Estatus.ACTIVO, clave_departamento=clave_departamento,
            )
            _con_claves(rol, codigos)
            UsuarioRol.objects.create(usuario=usuario, rol=rol, empresa=empresa)
        return usuario

    @classmethod
    def _pedido(cls, folio, programaciones, *, empresa=None, cliente=None, estatus=Pedido.ESTATUS_AUTORIZADA,
                clasificacion=None, subtotal="0.00", creado=None, oc=None, **extra):
        empresa = empresa or cls.empresa
        cliente = cliente or cls.alfa
        pedido = Pedido.objects.create(
            empresa=empresa, sucursal=cls.sucursales[empresa.pk], cliente=cliente, moneda=cls.moneda,
            folio=folio, oc=oc, estatus=estatus, clasificacion=clasificacion,
            subtotal=Decimal(subtotal), gran_total=Decimal(subtotal),
            cliente_razon_social=cliente.razon_social, cliente_nombre=cliente.nombre,
            programacion_conf={"programaciones": programaciones} if programaciones is not None else {},
            persona_pagos="Pagos", correo_facturas="pagos@ec1048.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03", **extra,
        )
        if creado:
            # ``save()`` sella ``fecha_clasificacion`` con hoy; se fija al día de alta.
            Pedido.objects.filter(pk=pedido.pk).update(
                created_at=creado, fecha_clasificacion=timezone.localdate(creado) if clasificacion else None,
            )
        return pedido

    @staticmethod
    def _p(destino, cantidad, comentarios=None, fecha="2026-11-03T19:31:34.671301+00:00", usuario="Ana"):
        p = {"destino": destino, "cantidad": cantidad, "fecha": fecha, "usuario_id": 1, "usuario_nombre": usuario}
        if comentarios is not None:
            p["comentarios"] = comentarios
        return p

    @classmethod
    def setUpTestData(cls):
        tz = timezone.get_current_timezone()
        cls.moneda = Moneda.objects.create(codigo_iso="XPP", nombre="Moneda EC-1048")
        cls.empresa = Empresa.objects.create(codigo="ec1048", razon_social="EC1048 SA")
        cls.otra = Empresa.objects.create(codigo="ec1048-otra", razon_social="Otra EC1048 SA")
        cls.sucursales = {
            e.pk: Sucursal.objects.create(empresa=e, codigo=f"S{e.codigo}", nombre=e.codigo)
            for e in (cls.empresa, cls.otra)
        }
        cls.alfa = Cliente.objects.create(empresa=cls.empresa, nombre="Alfa", razon_social="Alfa Textil SA")
        cls.beta = Cliente.objects.create(empresa=cls.empresa, nombre="Beta", razon_social="Beta Uniformes SA")
        cls.ajeno = Cliente.objects.create(empresa=cls.otra, nombre="Ajeno", razon_social="Ajeno SA")

        cls.mesa = cls._usuario("mesa", cls.empresa, "MESACONTROL", ("R-MESACONTROL-PEDIDOS",))
        cls.sin_importes = cls._usuario("wms", cls.empresa, "WMS", ("R-MESACONTROL",))
        cls.sin_codigo = cls._usuario("nocodigo", cls.empresa, "WMS", ("R-WMS-PEDIDOS",))
        cls.mesa_otra = cls._usuario("mesa-otra", cls.otra, "MESACONTROL", ("R-MESACONTROL-PEDIDOS",))
        cls.super_sin_empresa = cls._usuario("super", None, is_superuser=True)

        cls.p1 = cls._pedido(
            "PED-001", [cls._p("BORDADO", 10, "urgente"), cls._p("EMBARQUE", 5, "")],
            clasificacion="A", subtotal="1000.00", oc="OC-ALFA-9", creado=datetime(2026, 10, 5, 12, tzinfo=tz),
        )
        cls.p2 = cls._pedido(
            "PED-002", [cls._p("APARTADO", 600, "   ", fecha="2026-12-01T05:00:00+00:00", usuario="Beto")],
            cliente=cls.beta, estatus=Pedido.ESTATUS_EN_PROCESO, clasificacion="D", subtotal="50000.00",
            creado=datetime(2026, 11, 10, 12, tzinfo=tz),
        )
        # Elementos que no son objeto no cuentan (``getProgramacionesValidas``); una
        # parcialidad sin ``fecha`` ni ``comentarios`` (datos viejos).
        cls.p3 = cls._pedido(
            "PED-003",
            ["basura", cls._p("CORTE_MANGA", 51), None,
             {"destino": "REFLEJANTE", "cantidad": 500}, cls._p("EMBARQUE", 1, "Cliente pidió cambio")],
            subtotal="20000.00", creado=datetime(2026, 11, 20, 12, tzinfo=tz),
        )
        # Fuera: estatus 1 y 5, borrado, sin programación, otra empresa.
        cls._pedido("PED-BOR", [cls._p("BORDADO", 1)], estatus=Pedido.ESTATUS_BORRADOR)
        cls._pedido("PED-CAN", [cls._p("BORDADO", 1)], estatus=Pedido.ESTATUS_CANCELADO)
        cls._pedido("PED-INA", [cls._p("BORDADO", 1)], activo=False)
        cls._pedido("PED-SIN", None)
        cls.p_otra = cls._pedido("PED-OTRA", [cls._p("BORDADO", 7)], empresa=cls.otra, cliente=cls.ajeno)

    def _get(self, usuario=None, url=PARCIALIDADES_URL, estado=200, **params):
        api = APIClient()
        api.force_authenticate(usuario or self.mesa)
        resp = api.get(url, params)
        self.assertEqual(resp.status_code, estado, getattr(resp, "data", resp))
        return resp.json()  # lo que recibe el cliente (fechas en texto)

    def _ids(self, usuario=None, **params):
        return [f["id"] for f in self._get(usuario, **params)["results"]]

    # --- Filas, alcance y permisos ------------------------------------------------

    def test_mismas_filas_que_el_listado_aplanado(self):
        listado = self._get(url=PEDIDOS_URL, estatus="3,4", programado="true")
        esperado = _aplanar_como_el_front(listado)
        datos = self._get()
        self.assertEqual(datos["count"], 6)
        self.assertEqual(datos["total_pedidos"], 3)
        filas = [{k: f[k] for k in esperado[0]} for f in datos["results"]]
        # Mismo orden por defecto que el listado: ``-created_at, -id`` y el arreglo.
        self.assertEqual(filas, esperado)
        p3 = [f for f in datos["results"] if f["pedido_id"] == self.p3.pk]
        self.assertEqual([f["destino"] for f in p3], ["CORTE_MANGA", "REFLEJANTE", "EMBARQUE"])
        sin_fecha = p3[1]
        self.assertEqual((sin_fecha["comentarios"], sin_fecha["fecha"], sin_fecha["usuario_nombre"]), ("", None, None))
        # La última programación es del pedido: se repite en todas sus filas.
        self.assertEqual({f["ultima_programacion_usuario"] for f in p3}, {"Ana"})

    def test_fila_con_la_foto_del_cliente(self):
        """#1763: la fila trae la razón social y el nombre congelados en el pedido, los del
        listado, aunque el catálogo cambie después."""
        Cliente.objects.filter(pk=self.alfa.pk).update(nombre="Alfa Nueva", razon_social="Alfa Renombrada SA")
        listado = {p["id"]: p for p in self._get(url=PEDIDOS_URL, estatus="3,4", programado="true")}
        filas = self._get(cliente=self.alfa.pk)["results"]
        self.assertEqual(len(filas), 5)
        for fila in filas:
            pedido = listado[fila["pedido_id"]]
            self.assertEqual(
                (fila["cliente_razon_social"], fila["cliente_nombre"]),
                (pedido["cliente_razon_social"], pedido["cliente_nombre"]),
            )
        self.assertEqual({(f["cliente_razon_social"], f["cliente_nombre"]) for f in filas}, {("Alfa Textil SA", "Alfa")})

    def test_ultima_programacion_es_la_fecha_mas_reciente_del_pedido(self):
        pedido = self._pedido("PED-ULT", [
            self._p("BORDADO", 1, fecha="2026-11-01T10:00:00+00:00", usuario="Viejo"),
            self._p("EMBARQUE", 1, fecha="2026-11-05T10:00:00+00:00", usuario="Nuevo"),
            self._p("APARTADO", 1, fecha="2026-11-05T10:00:00+00:00", usuario="Empate"),
            self._p("APARTADO", 1, fecha="no-es-fecha", usuario="Roto"),
        ])
        filas = [f for f in self._get(limit=500)["results"] if f["pedido_id"] == pedido.pk]
        self.assertEqual(len(filas), 4)
        for fila in filas:
            self.assertEqual(fila["ultima_programacion"][:19], "2026-11-05T04:00:00")  # hora de México
            self.assertEqual(fila["ultima_programacion_usuario"], "Nuevo")
        self.assertIsNone(filas[3]["fecha"])

    def test_aislamiento_por_empresa(self):
        self.assertEqual(self._ids(self.mesa_otra), [f"{self.p_otra.pk}-0"])
        datos = self._get(self.super_sin_empresa)
        self.assertEqual((datos["count"], datos["total_pedidos"], datos["results"]), (0, 0, []))
        self.assertNotIn(f"{self.p_otra.pk}-0", self._ids(limit=500))

    def test_codigo_de_lectura(self):
        self._get(self.sin_codigo, estado=403)
        self._get(self.sin_codigo, url=PARCIALIDADES_URL + "opciones/", estado=403)
        self.assertEqual(self._get(self.sin_importes)["count"], 6)
        self._get(self.sin_importes, url=PARCIALIDADES_URL + "opciones/")

    def test_no_choca_con_el_detalle_de_pedidos(self):
        self.assertEqual(self._get(url=f"{PEDIDOS_URL}{self.p1.pk}/")["folio"], "PED-001")

    # --- Paginación --------------------------------------------------------------

    def test_paginacion(self):
        todos = self._ids()
        self.assertEqual(len(todos), 6)
        pagina = self._get(limit=2, offset=2)
        self.assertEqual([f["id"] for f in pagina["results"]], todos[2:4])
        self.assertEqual((pagina["count"], pagina["total_pedidos"]), (6, 3))
        self.assertIn("offset=4", pagina["next"])
        self.assertIn("limit=500", self._get(limit=1000, offset=1)["previous"])  # tope
        for params in ({"limit": 0}, {"limit": "x"}, {"offset": -1}):
            with self.subTest(**params):
                self._get(estado=400, **params)

    def test_limite_por_defecto(self):
        pedido = self._pedido("PED-MUCHAS", [self._p("APARTADO", 1) for _ in range(55)])
        datos = self._get()
        self.assertEqual((datos["count"], datos["total_pedidos"], len(datos["results"])), (61, 4, 50))
        self.assertTrue(all(f["pedido_id"] == pedido.pk for f in datos["results"]))  # el más reciente
        self.assertEqual([f["indice"] for f in datos["results"]], list(range(50)))

    def test_consultas_no_crecen_con_las_filas(self):
        def consultas():
            with CaptureQueriesContext(connection) as ctx:
                self._get(limit=500)
            return len(ctx)

        antes = consultas()
        for i in range(5):
            self._pedido(f"PED-X{i}", [self._p("BORDADO", 2), self._p("EMBARQUE", 3)], clasificacion="B")
        self.assertEqual(consultas(), antes)

    def test_moneda_codigo_en_cada_fila(self):
        """EC-1149: el código ISO de la moneda del pedido, también para quien no ve importes."""
        dolar = Moneda.objects.create(codigo_iso="XDD", nombre="Dólar EC-1149")
        Pedido.objects.filter(pk=self.p1.pk).update(moneda=dolar)
        for usuario in (self.mesa, self.sin_importes):
            with self.subTest(usuario=usuario.email):
                filas = self._get(usuario)["results"]
                self.assertEqual(len(filas), 6)
                self.assertEqual(
                    {(f["pedido_id"], f["moneda"], f["moneda_codigo"]) for f in filas},
                    {(self.p1.pk, dolar.pk, "XDD"), (self.p2.pk, self.moneda.pk, "XPP"),
                     (self.p3.pk, self.moneda.pk, "XPP")},
                )
                self.assertEqual({"subtotal" in f for f in filas}, {usuario == self.mesa})

    # --- Filtros -----------------------------------------------------------------

    def test_filtros_del_pedido(self):
        p1, p2, p3 = self.p1.pk, self.p2.pk, self.p3.pk
        casos = [
            ({"cliente": self.beta.pk}, {p2}),
            ({"clasificacion": "a,d"}, {p1, p2}),
            ({"clasificacion": "D"}, {p2}),
            ({"mes": "2026-11"}, {p2, p3}),
            ({"mes": "2026-10"}, {p1}),
            ({"mes_entrega": "2026-10"}, {p1}),
            ({"mes_entrega": "sin_fecha"}, {p3}),
            # p2: 2026-12-01 05:00 UTC = 30 de noviembre, 23:00, en México.
            ({"mes_programacion": "2026-11"}, {p1, p2, p3}),
            ({"mes_programacion": "2026-12"}, set()),
            ({"subtotal_min": "20000"}, {p2, p3}),
            ({"subtotal_max": "20000"}, {p1}),
        ]
        for params, esperado in casos:
            with self.subTest(**params):
                filas = self._get(**params)["results"]
                self.assertEqual({f["pedido_id"] for f in filas}, esperado)
        # ``mes_entrega`` del pedido p1 sale de ``fecha_entrega_min``, la misma del listado.
        self.assertEqual(self._get(mes_entrega="2026-10")["results"][0]["fecha_entrega_min"][:7], "2026-10")

    def test_filtro_por_moneda(self):
        """#1762: ``?moneda=<id>`` (como el listado de pedidos) acota a los pedidos de esa
        moneda antes de expandir, así el rango de importe compara cifras de una sola
        moneda. No revela importes: aplica también a quien no los ve."""
        xpq = Moneda.objects.create(codigo_iso="XPQ", nombre="Otra moneda EC-1048")
        p4 = self._pedido("PED-XPQ", [self._p("BORDADO", 3)], subtotal="30000.00")
        Pedido.objects.filter(pk=p4.pk).update(moneda=xpq)
        p1, p2, p3 = self.p1.pk, self.p2.pk, self.p3.pk
        casos = [
            ({"moneda": xpq.pk}, {p4.pk}),
            ({"moneda": self.moneda.pk}, {p1, p2, p3}),
            ({"moneda": xpq.pk, "subtotal_min": "20000"}, {p4.pk}),
            ({"moneda": self.moneda.pk, "subtotal_min": "20000"}, {p2, p3}),
            ({"moneda": 999999999}, set()),
        ]
        for params, esperado in casos:
            with self.subTest(**params):
                self.assertEqual({f["pedido_id"] for f in self._get(limit=500, **params)["results"]}, esperado)
        self.assertEqual(self._ids(self.sin_importes, moneda=xpq.pk), [f"{p4.pk}-0"])
        # Sobre el alcance: la otra empresa sólo ve lo suyo en esa moneda.
        self.assertEqual(self._ids(self.mesa_otra, moneda=self.moneda.pk), [f"{self.p_otra.pk}-0"])
        self.assertEqual(self._get(estado=400, moneda="abc"), {"moneda": ["Debe ser un entero válido."]})

    def test_mes_programacion_sin_fecha(self):
        pedido = self._pedido("PED-SF", [{"destino": "EMBARQUE", "cantidad": 3}])
        self.assertEqual(self._ids(mes_programacion="sin_fecha"), [f"{pedido.pk}-0"])

    def test_filtros_de_la_parcialidad(self):
        p1, p2, p3 = self.p1.pk, self.p2.pk, self.p3.pk
        casos = [
            ({"destino": "EMBARQUE"}, [f"{p3}-2", f"{p1}-1"]),
            ({"destino": "BORDADO,APARTADO"}, [f"{p2}-0", f"{p1}-0"]),
            ({"parcialidades": "unica"}, [f"{p2}-0"]),
            ({"parcialidades": "varias"}, [f"{p3}-0", f"{p3}-1", f"{p3}-2", f"{p1}-0", f"{p1}-1"]),
            ({"comentarios": "con"}, [f"{p3}-2", f"{p1}-0"]),  # "   " no cuenta
            ({"comentarios": "sin"}, [f"{p3}-0", f"{p3}-1", f"{p2}-0", f"{p1}-1"]),
            ({"cantidad_min": 51}, [f"{p3}-0", f"{p3}-1", f"{p2}-0"]),
            ({"cantidad_min": 51, "cantidad_max": 501}, [f"{p3}-0", f"{p3}-1"]),
            ({"cantidad_max": 51}, [f"{p3}-2", f"{p1}-0", f"{p1}-1"]),
        ]
        for params, esperado in casos:
            with self.subTest(**params):
                self.assertEqual(self._ids(**params), esperado)

    def test_busqueda(self):
        p1, p3 = self.p1.pk, self.p3.pk
        casos = [
            ({"search": "ped-001"}, [f"{p1}-0", f"{p1}-1"]),
            ({"search": "oc-alfa"}, [f"{p1}-0", f"{p1}-1"]),
            ({"search": "uniformes"}, [f"{self.p2.pk}-0"]),
            ({"search": "urgente"}, [f"{p1}-0"]),
            ({"search": "manga"}, [f"{p3}-0"]),  # etiqueta "Corte de manga"
            ({"search": "embarque alfa"}, [f"{p3}-2", f"{p1}-1"]),  # todas las palabras
            ({"q": "pidió cambio"}, [f"{p3}-2"]),
            ({"q": "cambio pidió"}, []),  # ``q`` es la frase completa
        ]
        for params, esperado in casos:
            with self.subTest(**params):
                self.assertEqual(self._ids(**params), esperado)
        self._get(estado=400, q="a\x00b")

    def test_busqueda_por_rfc_de_la_foto_del_pedido(self):
        """#1871: ``q`` y ``search`` también buscan el RFC congelado en el pedido, como el
        ``?q=`` del listado de pedidos (``PedidoViewSet.CAMPOS_BUSQUEDA``)."""
        Pedido.objects.filter(pk=self.p1.pk).update(cliente_rfc="ATE010101AB1")
        p1 = [f"{self.p1.pk}-0", f"{self.p1.pk}-1"]
        casos = [
            ({"search": "ate0101"}, p1),
            ({"q": "ATE010101AB1"}, p1),
            ({"search": "ate010101ab1 urgente"}, [f"{self.p1.pk}-0"]),  # todas las palabras
            ({"q": "XAXX010101000"}, []),
        ]
        for params, esperado in casos:
            with self.subTest(**params):
                self.assertEqual(self._ids(**params), esperado)
        # El listado de pedidos encuentra el mismo pedido con el mismo texto.
        self.assertEqual([p["id"] for p in self._get(url=PEDIDOS_URL, q="ATE010101AB1")], [self.p1.pk])

    # --- Orden -------------------------------------------------------------------

    def test_orden_y_desempate(self):
        p1, p2, p3 = self.p1.pk, self.p2.pk, self.p3.pk
        self.assertEqual(
            self._ids(ordering="cantidad"),
            [f"{p3}-2", f"{p1}-1", f"{p1}-0", f"{p3}-0", f"{p3}-1", f"{p2}-0"],
        )
        # Mismo destino: desempata ``-created_at, -pedido_id, indice``.
        self.assertEqual(self._ids(ordering="-destino")[:3], [f"{p3}-1", f"{p3}-2", f"{p1}-1"])
        self.assertEqual(self._ids(ordering="folio"), [f"{p1}-0", f"{p1}-1", f"{p2}-0", f"{p3}-0", f"{p3}-1", f"{p3}-2"])
        self.assertEqual(self._ids(ordering="-subtotal")[0], f"{p2}-0")
        # NULL al final en ambos sentidos (p3 sin clasificación ni entrega).
        for campo in ("entrega", "-entrega", "clasificacion", "-clasificacion"):
            with self.subTest(ordering=campo):
                self.assertEqual(self._ids(ordering=campo)[-3:], [f"{p3}-0", f"{p3}-1", f"{p3}-2"])
        for campo in ("cliente", "programacion", "created_at", "-created_at,cantidad"):
            with self.subTest(ordering=campo):
                self.assertEqual(len(self._ids(ordering=campo)), 6)
        self._get(estado=400, ordering="id")
        self._get(estado=400, ordering="cantidad,nope")
        # #1782: más de un ``-`` es 400 (antes ``--cantidad`` ordenaba como ``-cantidad``).
        self._get(estado=400, ordering="--cantidad")

    def test_orden_por_cliente_con_la_etiqueta_del_filtro(self):
        """#1763: ``ordering=cliente`` usa la etiqueta de ``opciones/``: razón social de la
        foto del pedido, su nombre congelado y, con la foto vacía, el catálogo. Sin
        ninguno, al final en ambos sentidos."""
        p1, p2, p3 = self.p1.pk, self.p2.pk, self.p3.pk
        # p1 conserva su foto aunque el catálogo cambie; p3 no tiene razón social en la
        # foto (su nombre congelado); p2 no tiene foto (el catálogo).
        Cliente.objects.filter(pk=self.alfa.pk).update(razon_social="ZZZ Alfa Renombrada SA")
        Pedido.objects.filter(pk=p3).update(cliente_razon_social="  ", cliente_nombre="Zeta Foto")
        Pedido.objects.filter(pk=p2).update(cliente_razon_social=None, cliente_nombre="")
        sin_nombre = Cliente.objects.create(empresa=self.empresa, nombre="", razon_social="")
        vacio = self._pedido("PED-VACIO", [self._p("BORDADO", 1)], cliente=sin_nombre).pk
        self.assertEqual(
            self._ids(ordering="cliente"),
            [f"{p1}-0", f"{p1}-1", f"{p2}-0", f"{p3}-0", f"{p3}-1", f"{p3}-2", f"{vacio}-0"],
        )
        self.assertEqual(
            self._ids(ordering="-cliente"),
            [f"{p3}-0", f"{p3}-1", f"{p3}-2", f"{p2}-0", f"{p1}-0", f"{p1}-1", f"{vacio}-0"],
        )

    # --- Importes ----------------------------------------------------------------

    def test_sin_permiso_de_importes(self):
        filas = self._get(self.sin_importes)["results"]
        self.assertTrue(filas)
        self.assertTrue(all("subtotal" not in f for f in filas))
        self.assertIn("subtotal", self._get()["results"][0])
        # Filtros y orden por importe se ignoran: mismas filas y mismo orden.
        todos = self._ids(self.sin_importes)
        self.assertEqual(self._ids(self.sin_importes, subtotal_min="20000"), todos)
        self.assertEqual(self._ids(self.sin_importes, subtotal_max="x"), todos)
        self.assertEqual(self._ids(self.sin_importes, ordering="-subtotal"), todos)
        self.assertFalse(self._get(self.sin_importes, url=PARCIALIDADES_URL + "opciones/")["puede_ver_importes"])

    # --- Parámetros inválidos --------------------------------------------------------

    def test_parametros_invalidos(self):
        for params in (
            {"nope": "1"}, {"estatus": "3"}, {"programado": "true"}, {"cliente": "x"}, {"clasificacion": "Z"},
            {"mes": "2026-13"}, {"mes": "sin_fecha"}, {"mes_entrega": "2026/10"}, {"mes_programacion": "x"},
            {"destino": "PLAYA"}, {"destino": "embarque"}, {"parcialidades": "dos"}, {"comentarios": "si"},
            {"cantidad_min": "1.5"}, {"cantidad_max": "x"}, {"subtotal_min": "abc"},
        ):
            with self.subTest(**params):
                self._get(estado=400, **params)

    def test_meses_invalidos_responden_400_en_lista(self):
        for nombre in ("mes", "mes_entrega", "mes_programacion"):
            with self.subTest(nombre=nombre):
                error = self._get(estado=400, **{nombre: "2026/10"})
                self.assertEqual(list(error), [nombre])
                self.assertIsInstance(error[nombre], list)
                self.assertTrue(error[nombre][0].startswith("Formato AAAA-MM"))
                # ``opciones/`` no acepta parámetros: 400 en lista también.
                error = self._get(url=PARCIALIDADES_URL + "opciones/", estado=400, **{nombre: "2026-10"})
                self.assertIsInstance(error["parametros"], list)

    # --- Datos raros en el JSON -------------------------------------------------------

    def test_datos_raros_no_rompen_el_listado(self):
        """Fecha ISO inválida → NULL (no 500); cantidad en texto numérico → número;
        fecha sin desfase → hora de México; comentario de solo espacios Unicode → sin."""
        pedido = self._pedido("PED-RARO", [
            {"destino": "BORDADO", "cantidad": "10", "fecha": "2026-02-30T10:00:00+00:00", "usuario_nombre": "X",
             "comentarios": " 　 ﻿"},
            # 03:00 del 1-dic en México; leída como UTC sería 30-nov 21:00.
            {"destino": "EMBARQUE", "cantidad": " 7.9 ", "fecha": "2026-12-01T03:00:00", "usuario_nombre": "Local",
             "comentarios": "  "},
            {"destino": "APARTADO", "cantidad": "abc", "comentarios": " hola"},
        ])
        filas = [f for f in self._get(limit=500)["results"] if f["pedido_id"] == pedido.pk]
        self.assertEqual([f["cantidad"] for f in filas], [10, 7, None])
        self.assertIsNone(filas[0]["fecha"])
        self.assertEqual(filas[1]["fecha"], "2026-12-01T03:00:00-06:00")
        self.assertEqual({(f["ultima_programacion"], f["ultima_programacion_usuario"]) for f in filas},
                         {("2026-12-01T03:00:00-06:00", "Local")})
        ids = [f["id"] for f in filas]

        def del_pedido(**params):
            return [i for i in self._ids(limit=500, **params) if i in ids]

        self.assertEqual(del_pedido(mes_programacion="2026-12"), ids)
        self.assertEqual(del_pedido(mes_programacion="2026-11"), [])
        self.assertEqual(del_pedido(comentarios="sin"), ids[:2])
        self.assertEqual(del_pedido(comentarios="con"), ids[2:])
        self.assertEqual(del_pedido(cantidad_min=8), ids[:1])
        self.assertEqual(del_pedido(cantidad_max=8), ids[1:2])
        opciones = self._get(url=PARCIALIDADES_URL + "opciones/")
        self.assertIn({"value": "2026-12", "label": "Diciembre 2026"}, opciones["mes_programacion"])

    # --- Opciones ------------------------------------------------------------------

    def test_opciones(self):
        self._pedido("PED-SF", [{"destino": "EMBARQUE", "cantidad": 3}], cliente=self.beta)
        datos = self._get(url=PARCIALIDADES_URL + "opciones/")
        self.assertEqual(datos["cliente"], [
            {"value": self.alfa.pk, "label": "Alfa Textil SA"}, {"value": self.beta.pk, "label": "Beta Uniformes SA"},
        ])
        self.assertEqual([c["value"] for c in datos["clasificacion"]], ["A", "D"])
        self.assertEqual(datos["clasificacion"][0]["label"], "A - 2 a 5 días")
        self.assertEqual([m["value"] for m in datos["mes"]], [timezone.localdate().strftime("%Y-%m"), "2026-11", "2026-10"])
        self.assertEqual(datos["mes"][1]["label"], "Noviembre 2026")
        self.assertEqual(datos["mes_entrega"][-1], {"value": "sin_fecha", "label": "Sin fecha de entrega"})
        self.assertEqual(datos["mes_programacion"], [
            {"value": "2026-11", "label": "Noviembre 2026"}, {"value": "sin_fecha", "label": "Sin guardar"},
        ])
        self.assertEqual([d["value"] for d in datos["destino"]], ["BORDADO", "REFLEJANTE", "CORTE_MANGA", "EMBARQUE", "APARTADO"])
        self.assertEqual(datos["destino"][2]["label"], "Corte de manga")
        self.assertTrue(datos["puede_ver_importes"])
        self._get(url=PARCIALIDADES_URL + "opciones/", estado=400, cliente=1)
        vacio = self._get(self.super_sin_empresa, url=PARCIALIDADES_URL + "opciones/")
        self.assertEqual((vacio["cliente"], vacio["destino"], vacio["mes"]), ([], [], []))

    def test_opciones_cliente_con_la_foto_de_su_pedido_mas_reciente(self):
        """#1763: una opción por cliente, con la etiqueta de su pedido más reciente entre
        los que tienen parcialidades visibles (la de ``ordering=cliente``): la foto del
        pedido aunque el catálogo cambie después y, vacía, el catálogo. En la misma consulta."""
        url = PARCIALIDADES_URL + "opciones/"
        Cliente.objects.filter(pk=self.alfa.pk).update(nombre="Alfa Nueva", razon_social="Alfa Renombrada SA")
        self.assertEqual(self._get(url=url)["cliente"], [
            {"value": self.alfa.pk, "label": "Alfa Textil SA"}, {"value": self.beta.pk, "label": "Beta Uniformes SA"},
        ])
        # El pedido más reciente de Alfa trae otra foto: manda la suya, sin repetir el cliente.
        nuevo = self._pedido("PED-ALFA-2", [self._p("BORDADO", 1)])
        Pedido.objects.filter(pk=nuevo.pk).update(cliente_razon_social="Alfa Textil Nueva SA")
        # Más recientes, pero sin parcialidades visibles (borrador; sin programar): no cuentan.
        for folio, programaciones, estatus in (
            ("PED-ALFA-BOR", [self._p("BORDADO", 1)], Pedido.ESTATUS_BORRADOR),
            ("PED-ALFA-SIN", None, Pedido.ESTATUS_AUTORIZADA),
        ):
            fuera = self._pedido(folio, programaciones, estatus=estatus)
            Pedido.objects.filter(pk=fuera.pk).update(cliente_razon_social=f"{folio} SA")
        # Beta sin razón social en la foto: su nombre congelado.
        Pedido.objects.filter(pk=self.p2.pk).update(cliente_razon_social=" ", cliente_nombre="Beta Foto")
        with CaptureQueriesContext(connection) as ctx:
            datos = self._get(url=url)
        self.assertEqual(datos["cliente"], [
            {"value": self.alfa.pk, "label": "Alfa Textil Nueva SA"}, {"value": self.beta.pk, "label": "Beta Foto"},
        ])
        self.assertEqual(len([q for q in ctx.captured_queries if "pedido_parcialidades" in q["sql"]]), 1)
        # Foto vacía: el catálogo, razón social y, sin ella, nombre.
        Pedido.objects.filter(pk=self.p2.pk).update(cliente_razon_social=None, cliente_nombre="")
        self.assertEqual(self._get(url=url)["cliente"][1], {"value": self.beta.pk, "label": "Beta Uniformes SA"})
        Cliente.objects.filter(pk=self.beta.pk).update(razon_social="")
        self.assertEqual(self._get(url=url)["cliente"][1], {"value": self.beta.pk, "label": "Beta"})
        self.assertEqual(self._get(self.mesa_otra, url=url)["cliente"], [{"value": self.ajeno.pk, "label": "Ajeno SA"}])

    def test_opciones_moneda(self):
        """#1762: ``moneda`` en ``opciones/``: las monedas de las parcialidades visibles,
        ``value`` = id (el de ``?moneda=``) y ``label`` = código; si dos comparten código
        (la global y una de la empresa), la etiqueta lleva el nombre. En la misma consulta."""
        url = PARCIALIDADES_URL + "opciones/"
        self.assertEqual(self._get(url=url)["moneda"], [{"value": self.moneda.pk, "label": "XPP"}])
        privada = Moneda.objects.create(codigo_iso="XPP", nombre="Peso de la empresa", empresa=self.empresa)
        xpu = Moneda.objects.create(codigo_iso="XPU", nombre="Dólar EC-1048")
        for folio, moneda in (("PED-PRIV", privada), ("PED-XPU", xpu)):
            pedido = self._pedido(folio, [self._p("BORDADO", 1)])
            Pedido.objects.filter(pk=pedido.pk).update(moneda=moneda)
        # Fuera del conjunto (borrador): su moneda no se ofrece.
        borrador = self._pedido("PED-BOR-XPZ", [self._p("BORDADO", 1)], estatus=Pedido.ESTATUS_BORRADOR)
        Pedido.objects.filter(pk=borrador.pk).update(moneda=Moneda.objects.create(codigo_iso="XPZ", nombre="Z"))
        with CaptureQueriesContext(connection) as ctx:
            datos = self._get(url=url)
        self.assertEqual(datos["moneda"], [
            {"value": self.moneda.pk, "label": "XPP (Moneda EC-1048)"},
            {"value": privada.pk, "label": "XPP (Peso de la empresa)"},
            {"value": xpu.pk, "label": "XPU"},
        ])
        vista = [q["sql"] for q in ctx.captured_queries if "pedido_parcialidades" in q["sql"]]
        self.assertEqual(len(vista), 1)
        self.assertIn('"monedas"', vista[0])
        # Cada empresa, las suyas: la otra sólo tiene la global, sin nombre.
        self.assertEqual(self._get(self.mesa_otra, url=url)["moneda"], [{"value": self.moneda.pk, "label": "XPP"}])
        self.assertEqual(self._get(self.super_sin_empresa, url=url)["moneda"], [])


class RangoFechaEntregaSqlTests(TestCase):
    """``rango_fecha_entrega_sql`` (EC-1048) da lo mismo que ``rango_fecha_entrega``
    para cada clasificación, con y sin ``fecha_clasificacion`` y con fechas cerca de la
    medianoche (UTC vs. hora de México)."""

    def test_paridad_con_rango_fecha_entrega(self):
        from ventas.services.clasificacion_service import rango_fecha_entrega, rango_fecha_entrega_sql

        moneda = Moneda.objects.create(codigo_iso="XRF", nombre="Moneda rango")
        empresa = Empresa.objects.create(codigo="ec1048-rango", razon_social="Rango SA")
        sucursal = Sucursal.objects.create(empresa=empresa, codigo="RNG", nombre="Rango")
        cliente = Cliente.objects.create(empresa=empresa, nombre="Rango")
        from datetime import timezone as dt_timezone

        momentos = (
            # 03:00 UTC del 30 = 29 en México: la base local cambia de día.
            dict(fecha_clasificacion=None, fecha_confirmacion=datetime(2026, 11, 30, 3, tzinfo=dt_timezone.utc)),
            dict(fecha_clasificacion=None, fecha_confirmacion=None, created_at=datetime(2026, 12, 31, 23, 30, tzinfo=dt_timezone.utc)),
            dict(fecha_clasificacion=date(2026, 2, 27), fecha_confirmacion=datetime(2026, 1, 1, 12, tzinfo=dt_timezone.utc)),
            dict(fecha_clasificacion=None, fecha_confirmacion=None, created_at=None),
        )
        pks = []
        for clasificacion in [*Pedido.Clasificacion.values, None]:
            for momento in momentos:
                pedido = Pedido.objects.create(
                    empresa=empresa, sucursal=sucursal, cliente=cliente, moneda=moneda, clasificacion=clasificacion,
                    persona_pagos="Pagos", correo_facturas="pagos@ec1048.test", telefono_pagos="8100000000",
                    forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
                )
                Pedido.objects.filter(pk=pedido.pk).update(**momento)  # ``update`` no vuelve a sellar
                pks.append(pedido.pk)
        minimo, maximo = rango_fecha_entrega_sql()
        pedidos = Pedido.objects.filter(pk__in=pks).annotate(sql_min=minimo, sql_max=maximo)
        self.assertEqual(len(pedidos), len(pks))
        con_fecha = 0
        for pedido in pedidos:
            with self.subTest(clasificacion=pedido.clasificacion, pk=pedido.pk):
                esperado = rango_fecha_entrega(pedido)
                self.assertEqual((pedido.sql_min, pedido.sql_max), esperado)
                con_fecha += esperado[0] is not None
        self.assertEqual(con_fecha, 6 * 3)  # A–F con base; X, sin clasificación y sin base: NULL


class TallasAnidadasEnOrdenCanonicoTests(TestCase):
    """EC-1080: las tallas anidadas de pedido y cotización salen de chica a grande, no por
    ``id`` (captura). Una talla desconocida (``CES``) va tras las conocidas. Lo que se
    reordena es la respuesta: las filas, sus ``id`` y su contenido no cambian."""

    CAPTURA = ["G", "CES", "CH", "2XCH", "M"]
    CANONICO = ["2XCH", "CH", "M", "G", "CES"]

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="ord-anid", razon_social="Orden Anidadas SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="OAN", nombre="Matriz")
        moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente", razon_social="Cliente SA")
        color = Color.objects.create(nombre="Azul", codigo="AZL", codigo_hex="#00F")
        producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Camisola", codigo="CAM")
        tallas = {n: Talla.objects.get_or_create(nombre=n)[0] for n in cls.CAPTURA}
        variantes = {
            n: ProductoVariante.objects.create(
                producto=producto, empresa=cls.empresa, color=color, talla=t, sku=f"CAMAZL{n}", precio_base="100",
            )
            for n, t in tallas.items()
        }
        cls.admin = Usuario.objects.create(
            username="admin_oan", email="admin_oan@acme.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.cotizacion = Cotizacion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, cliente=cliente, moneda=moneda, vendedor=cls.admin,
        )
        cot_det = CotizacionDetalle.objects.create(cotizacion=cls.cotizacion, producto=producto, color=color)
        cls.pedido = Pedido.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, cliente=cliente, cotizacion=cls.cotizacion,
            moneda=moneda, folio="P-OAN-1", estatus=Pedido.ESTATUS_AUTORIZADA, fecha_confirmacion=timezone.now(),
        )
        ped_det = PedidoDetalle.objects.create(pedido=cls.pedido, producto=producto, color=color)
        for i, n in enumerate(cls.CAPTURA, start=1):
            CotizacionDetalleTalla.objects.create(
                cotizacion_detalle=cot_det, talla=tallas[n], variante=variantes[n], cantidad=i,
            )
            PedidoDetalleTalla.objects.create(
                pedido_detalle=ped_det, talla=tallas[n], variante=variantes[n], cantidad=i,
            )
        # La cantidad identifica la talla capturada: ``i`` es su posición de captura.
        cls.cantidades = [cls.CAPTURA.index(n) + 1 for n in cls.CANONICO]

    def _get(self, url):
        client = APIClient()
        client.force_authenticate(self.admin)
        resp = client.get(url)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def test_detalle_de_pedido(self):
        (renglon,) = self._get(f"{PEDIDOS_URL}{self.pedido.pk}/")["detalles"]
        self.assertEqual([t["talla_nombre"] for t in renglon["tallas"]], self.CANONICO)
        self.assertEqual([t["cantidad"] for t in renglon["tallas"]], self.cantidades)

    def test_detalle_de_cotizacion(self):
        (renglon,) = self._get(f"{COTIZACIONES_URL}{self.cotizacion.pk}/")["detalles"]
        self.assertEqual([t["talla_nombre"] for t in renglon["tallas"]], self.CANONICO)
        self.assertEqual([t["cantidad"] for t in renglon["tallas"]], self.cantidades)

    def test_programar_pedido(self):
        datos = self._get(f"{PEDIDOS_URL}{self.pedido.pk}/programar/")
        self.assertEqual([r["talla"] for r in datos["renglones"]], self.CANONICO)
        self.assertEqual([r["cantidad"] for r in datos["renglones"]], self.cantidades)

    def test_stock_detalle_del_pedido(self):
        (renglon,) = self._get(f"{PEDIDOS_URL}{self.pedido.pk}/stock-detalle/")
        self.assertEqual([t["talla"] for t in renglon["tallas"]], self.CANONICO)

    def test_consultas_no_crecen_con_las_tallas(self):
        """Mismas consultas con 1 talla que con 5 en el detalle de pedido y cotización y en
        ``programar``, con la caché del orden fría (ordenar no lee el catálogo)."""
        from django.core.cache import cache

        urls = (f"{PEDIDOS_URL}{self.pedido.pk}/", f"{COTIZACIONES_URL}{self.cotizacion.pk}/",
                f"{PEDIDOS_URL}{self.pedido.pk}/programar/")

        def consultas():
            conteo = []
            for url in urls:
                cache.delete("catalogo:orden_tallas")
                with CaptureQueriesContext(connection) as ctx:
                    self._get(url)
                conteo.append(len(ctx))
            return conteo

        con_cinco = consultas()
        PedidoDetalleTalla.objects.filter(pedido_detalle__pedido=self.pedido).exclude(talla__nombre="M").delete()
        CotizacionDetalleTalla.objects.filter(
            cotizacion_detalle__cotizacion=self.cotizacion).exclude(talla__nombre="M").delete()
        self.assertEqual(consultas(), con_cinco)

    def test_programar_reparte_el_stock_en_orden_de_captura(self):
        """El stock de un producto sin variantes (todas sus tallas comparten la clave) se
        reparte en el orden de captura; solo la respuesta va de chica a grande."""
        producto = Producto.objects.create(tipo=_tipo_producto(), empresa=self.empresa, nombre="Gorra", codigo="GOR")
        linea = PedidoDetalle.objects.create(pedido=self.pedido, producto=producto)
        g = PedidoDetalleTalla.objects.create(pedido_detalle=linea, talla=Talla.objects.get(nombre="G"), cantidad=5)
        ch = PedidoDetalleTalla.objects.create(pedido_detalle=linea, talla=Talla.objects.get(nombre="CH"), cantidad=5)
        alm_00 = Almacen.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, codigo="ALM-00", nombre="Producto terminado",
            tipo_almacen=TipoAlmacen.PRODUCTO_TERMINADO, permite_salida=True,
        )
        Existencia.objects.create(almacen=alm_00, producto=producto, cantidad="5")
        renglones = [r for r in self._get(f"{PEDIDOS_URL}{self.pedido.pk}/programar/")["renglones"]
                     if r["pedido_detalle_id"] == linea.pk]
        self.assertEqual([r["pedido_detalle_talla_id"] for r in renglones], [ch.pk, g.pk])
        self.assertEqual([(r["talla"], r["stock_disponible"], r["faltante"]) for r in renglones],
                         [("CH", 0, 5), ("G", 5, 0)])


class RecordatoriosCrmTests(OportunidadesBase):
    """EC-1133: los recordatorios del CRM llegan a la campana del dueño de la oportunidad."""

    CONTADOR = "/api/v1/notificaciones/sin-leer/count/"
    LISTA = "/api/v1/notificaciones/"

    def setUp(self):
        from django.core.cache import cache
        cache.clear()

    def _hoy(self):
        from django.utils import timezone
        return timezone.localdate()

    def _seg(self, oportunidad, dias=0, **extra):
        from datetime import timedelta
        datos = {"oportunidad": oportunidad, "vendedor": self.ana, "tipo": "Llamada", "detalle": "Llamar por la muestra",
                 "fecha_recordatorio": self._hoy() + timedelta(days=dias), **extra}
        return OportunidadSeguimiento.objects.create(**datos)

    def _campana(self, user):
        """Lo que pide el front (contador y lista); limpia el límite de 1 por minuto."""
        from django.core.cache import cache
        cache.clear()
        cliente = self._client(user)
        self.assertEqual(cliente.get(self.CONTADOR).status_code, 200)
        return cliente.get(self.LISTA, {"modulo": "ventas"}).json()

    def _crm(self, user):
        from notificaciones.models import Notificacion
        return list(Notificacion.objects.filter(usuario=user, tipo__startswith="crm_").order_by("id"))

    def test_seguimiento_de_hoy_llega_una_sola_vez_al_dueno(self):
        op = self._op(nombre_contacto="Laura")
        seg = self._seg(op)
        lista = self._campana(self.ana)
        self.assertEqual(len(lista), 1)
        n = lista[0]
        self.assertEqual((n["tipo"], n["modulo"], n["titulo"]), ("crm_recordatorio", "ventas", "Recordatorio: Llamada · Uniformes"))
        self.assertEqual(n["mensaje"], "Para hoy. Llamar por la muestra")
        self.assertEqual(n["data"], {
            "origen": "seguimiento", "oportunidad_id": op.pk, "seguimiento_id": seg.pk, "tipo_seguimiento": "Llamada",
            "fecha": self._hoy().isoformat(), "vencido": False,
        })
        self._campana(self.ana)
        self.assertEqual(len(self._crm(self.ana)), 1)
        seg.refresh_from_db()
        self.assertEqual(seg.recordatorio_notificado, seg.fecha_recordatorio)
        # Nadie más lo recibe: ni otro vendedor ni el admin de la empresa.
        self.assertEqual(self._crm(self.beto) + self._crm(self.jefe), [])

    def test_vencido_futuro_completado_perdida_y_otra_empresa(self):
        self._seg(self._op(), dias=-3, detalle="Vencido")
        self._seg(self._op(), dias=1, detalle="Mañana")
        self._seg(self._op(), completado=True, detalle="Hecho")
        self._seg(self._op(etapa=Oportunidad.Etapa.PERDIDA), detalle="Perdida")
        self._seg(self._op(activo=False), detalle="Baja")
        self._seg(self._op(empresa=self.otra), detalle="Otra empresa")
        self._campana(self.ana)
        avisos = self._crm(self.ana)
        self.assertEqual([n.data["vencido"] for n in avisos], [True])
        self.assertTrue(avisos[0].mensaje.startswith("Vencido desde el "))

    def test_cambiar_la_fecha_vuelve_a_avisar_cuando_llega(self):
        from datetime import timedelta
        seg = self._seg(self._op())
        self._campana(self.ana)
        # Lo pospone a mañana: hoy ya no avisa.
        OportunidadSeguimiento.objects.filter(pk=seg.pk).update(fecha_recordatorio=self._hoy() + timedelta(days=1))
        self._campana(self.ana)
        self.assertEqual(len(self._crm(self.ana)), 1)
        # Llega la nueva fecha (aquí: la regresa a hoy con otra fecha distinta a la avisada).
        OportunidadSeguimiento.objects.filter(pk=seg.pk).update(fecha_recordatorio=self._hoy() - timedelta(days=1))
        self._campana(self.ana)
        self.assertEqual(len(self._crm(self.ana)), 2)

    def test_dueno_es_el_vendedor_de_la_oportunidad_y_sin_el_el_autor(self):
        self._seg(self._op(vendedor=self.beto), vendedor=self.ana, detalle="De Beto")
        sin_dueno = Oportunidad.objects.create(empresa=self.empresa, titulo="Sin dueño")
        self._seg(sin_dueno, vendedor=self.ana, detalle="Mío")
        self._campana(self.ana)
        self._campana(self.beto)
        self.assertEqual([n.data["oportunidad_id"] for n in self._crm(self.ana)], [sin_dueno.pk])
        self.assertEqual(len(self._crm(self.beto)), 1)

    def test_proximo_contacto_de_la_oportunidad(self):
        op = self._op(proximo_contacto=self._hoy(), nombre_contacto="Laura")
        self._op(proximo_contacto=None)
        self._campana(self.ana)
        avisos = self._crm(self.ana)
        self.assertEqual([(n.titulo, n.mensaje) for n in avisos],
                         [("Próximo contacto · Uniformes", "Para hoy. Contacta a Uniformes (Laura).")])
        self.assertEqual(avisos[0].data["origen"], "oportunidad")
        op.refresh_from_db()
        self.assertEqual(op.proximo_contacto_notificado, op.proximo_contacto)
        self._campana(self.ana)
        self.assertEqual(len(self._crm(self.ana)), 1)

    def test_muchos_pendientes_van_en_un_resumen(self):
        from ventas.services.recordatorios_crm import LIMITE_INDIVIDUALES
        op = self._op()
        segs = [self._seg(op, dias=-1) for _ in range(LIMITE_INDIVIDUALES + 1)]
        self._campana(self.ana)
        avisos = self._crm(self.ana)
        self.assertEqual([n.tipo for n in avisos], ["crm_recordatorios"])
        self.assertEqual(avisos[0].titulo, f"Tienes {LIMITE_INDIVIDUALES + 1} recordatorios del CRM")
        self.assertEqual(sorted(avisos[0].data["seguimiento_ids"]), sorted(s.pk for s in segs))
        self.assertFalse(OportunidadSeguimiento.objects.filter(recordatorio_notificado__isnull=True).exists())

    def test_sin_empresa_no_falla(self):
        self.assertEqual(self._client(self.sin_empresa).get(self.CONTADOR).json()["count"], 0)

    def test_consultas_de_la_campana(self):
        """Sin pendientes: una consulta más la primera vez del minuto y ninguna después."""
        from django.core.cache import cache
        from unittest import mock
        cliente = self._client(self.ana)
        with mock.patch("ventas.services.recordatorios_crm.generar", return_value=0):
            with CaptureQueriesContext(connection) as base:
                cliente.get(self.CONTADOR)
        cache.clear()
        with CaptureQueriesContext(connection) as primera:
            cliente.get(self.CONTADOR)
        with CaptureQueriesContext(connection) as despues:
            cliente.get(self.CONTADOR)
        self.assertEqual((len(primera), len(despues)), (len(base) + 1, len(base)))

    def test_un_error_no_tumba_la_campana(self):
        from unittest import mock
        with mock.patch("ventas.services.recordatorios_crm.generar", side_effect=RuntimeError("x")):
            resp = self._client(self.ana).get(self.CONTADOR)
        self.assertEqual(resp.status_code, 200)

class CotizacionSinEdicion1948Tests(TestCase):
    """#1948: En revisión (2) y Cambios solicitados (5) no se editan por ninguna ruta, ni por
    un administrador o el superusuario; en los demás estatus todo sigue igual."""

    _payload = CotizacionOnboardingRendimientoTests._payload
    N_PRODUCTOS, N_TALLAS = 1, 1

    @classmethod
    def setUpTestData(cls):
        CotizacionOnboardingRendimientoTests.setUpTestData.__func__(cls)
        cls.superusuario = Usuario.objects.create(
            username="su@perf.test", email="su@perf.test", empresa=cls.empresa, is_superuser=True)
        cls.vendedor = Usuario.objects.create(username="ve@perf.test", email="ve@perf.test", empresa=cls.empresa)

    def setUp(self):
        resp = self._api(self.vendedor).post(COTIZACION_ONBOARDING_URL, self._payload(), format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        self.cot = Cotizacion.objects.get(pk=resp.json()["cotizacion"]["id"])
        self.renglon = CotizacionDetalle.objects.get(cotizacion=self.cot)

    def _api(self, user):
        api = APIClient()
        api.force_authenticate(user)
        return api

    def _estatus(self, estatus, **campos):
        Cotizacion.objects.filter(pk=self.cot.pk).update(estatus=estatus, **campos)

    def _ediciones(self, user):
        """(clave del 400, respuesta) de cada ruta que edita la cotización."""
        api = self._api(user)
        payload = self._payload(self.cot.pk)
        payload["detalle"][0]["precio_unitario"] = "99.00"
        renglon = {"cotizacion": self.cot.pk, "producto": self.productos[0].pk, "precio_unitario": "5.00"}
        return (
            ("cotizacion_id", api.post(COTIZACION_ONBOARDING_URL, payload, format="json")),
            ("cotizacion", api.patch(f"{COTIZACIONES_URL}{self.cot.pk}/", {"oc": "CAMBIO"}, format="json")),
            ("cotizacion", api.patch(
                f"{COTIZACION_DETALLE_URL}{self.renglon.pk}/", {"precio_unitario": "99.00"}, format="json")),
            ("cotizacion", api.post(COTIZACION_DETALLE_URL, renglon, format="json")),
        )

    def test_en_revision_y_con_cambios_solicitados_es_400_para_todos(self):
        for estatus in (2, 5):
            self._estatus(estatus)
            for user in (self.vendedor, self.usuario, self.superusuario):
                for i, (clave, resp) in enumerate(self._ediciones(user)):
                    with self.subTest(estatus=estatus, user=user.username, ruta=i):
                        self.assertEqual(resp.status_code, 400, resp.content)
                        self.assertEqual(list(resp.json()), [clave])
                        self.assertIn("no se puede editar", str(resp.json()[clave]))
            self.cot.refresh_from_db()
            self.assertEqual((self.cot.estatus, self.cot.oc), (estatus, Cotizacion._meta.get_field("oc").get_default()))
            self.assertEqual(
                list(CotizacionDetalle.objects.filter(cotizacion=self.cot).values_list("pk", "precio_unitario")),
                [(self.renglon.pk, Decimal("10.00"))])

    def test_los_demas_estatus_siguen_editables(self):
        editar = lambda: self._api(self.vendedor).patch(
            f"{COTIZACIONES_URL}{self.cot.pk}/", {"oc": "CAMBIO"}, format="json")
        guardar = lambda: self._api(self.vendedor).post(
            COTIZACION_ONBOARDING_URL, self._payload(self.cot.pk), format="json")
        for llamar, casos in (
            (editar, ((1, {}, 200, 1), (4, {}, 200, 4), (3, {"autorizada_at": timezone.now()}, 200, 5))),
            (guardar, ((1, {}, 201, 1), (4, {}, 201, 1), (3, {"autorizada_at": timezone.now()}, 201, 5))),
        ):
            for antes, campos, codigo, despues in casos:
                with self.subTest(antes=antes, codigo=codigo):
                    self._estatus(antes, **campos)
                    resp = llamar()
                    self.assertEqual(resp.status_code, codigo, resp.content)
                    self.cot.refresh_from_db()
                    self.assertEqual(self.cot.estatus, despues)

    def test_patch_relee_el_estatus_bajo_el_bloqueo(self):
        # Se leyó en Borrador y otra petición la envió a revisión antes de guardar: antes el
        # guardado la regresaba a Borrador.
        leida = Cotizacion.objects.get(pk=self.cot.pk)
        self._estatus(2)
        with patch("ventas.api.views.CotizacionViewSet.get_object", return_value=leida):
            resp = self._api(self.vendedor).patch(f"{COTIZACIONES_URL}{self.cot.pk}/", {"oc": "X"}, format="json")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.cot.refresh_from_db()
        self.assertEqual(self.cot.estatus, 2)

    def test_un_renglon_no_se_mueve_a_una_en_revision(self):
        otra = Cotizacion.objects.create(empresa=self.empresa, vendedor=self.vendedor, estatus=2)
        resp = self._api(self.vendedor).patch(
            f"{COTIZACION_DETALLE_URL}{self.renglon.pk}/", {"cotizacion": otra.pk}, format="json")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.renglon.refresh_from_db()
        self.assertEqual(self.renglon.cotizacion_id, self.cot.pk)

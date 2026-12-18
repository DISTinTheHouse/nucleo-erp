"""Tests del scope multi-tenant de ``MovimientoOperacionViewSet``.

``GET /api/v1/inventarios/movimientos/`` NO sirve ``inventarios.Movimiento
Inventario``: sirve ``auditoria.AuditoriaEvento`` filtrado por
``modulo="inventarios", tabla="existencias"`` (es la forma documentada en
``DOCUMENTACION_API.md``, e incluye los eventos que WMS registra al crear una
transferencia). Esos eventos cargan ``antes_json``/``despues_json`` con el
detalle de existencias, así que el aislamiento por empresa es obligatorio.

No correr con ``manage.py test``: crearía la BD de test en el Supabase de
producción, y el proyecto ya no usa SQLite. Los cambios se verifican contra
producción en solo lectura o dentro de una transacción con rollback (ver
``CLAUDE.md``, sección Pruebas); estos casos documentan el comportamiento esperado.
"""

from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from unittest import mock
from zoneinfo import ZoneInfo

from django.db import DatabaseError, connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient, APIRequestFactory

from auditoria.models import AuditoriaEvento
from catalogo.models import Color, Producto, ProductoVariante, Talla, TipoProducto, VarianteProductoProduccion
from compras.models import OrdenCompra, OrdenCompraDetalle, Recepcion, RecepcionDetalle
from inventarios.api import auxiliar as auxiliar_mod
from inventarios.api import reportes_periodo as reportes_periodo_mod
from inventarios.api.serializers import ExistenciaSerializer
from inventarios.models import (
    AjusteInventario,
    Almacen,
    CostoInventario,
    Existencia,
    HistorialCostoInventario,
    MovimientoInventario,
    MovimientoInventarioDetalle,
    TipoAlmacen,
    Ubicacion,
)
from nucleo.models import (
    Empresa,
    Moneda,
    SatFormaPago,
    SatMetodoPago,
    SatRegimenFiscal,
    Sucursal,
    UnidadMedida,
)
from produccion.models import ListaMaterialBom, OrdenProduccion, OrdenProduccionDetalle
from seguridad.models import Permiso, Rol, RolPermiso, UsuarioPermiso, UsuarioRol
from terceros.models import Proveedor
from usuarios.models import Usuario
from wms.models import Transferencia


def _tipo_producto():
    """Tipo de producto obligatorio (#871); PT tiene pk=3 como en producción."""
    tipo, creado = TipoProducto.objects.get_or_create(codigo="PT", defaults={"pk": 3, "nombre": "Producto terminado"})
    if creado:
        # El pk fijo no avanza la secuencia: sin esto, el siguiente tipo creado por
        # secuencia (p. ej. MP en ``ExistenciasPorAlmacenTests``) recibe el 3 en
        # cuanto la secuencia de la BD de pruebas llega ahí y choca con
        # ``tipo_producto_pkey``.
        from django.core.management.color import no_style

        with connection.cursor() as cursor:
            for sql in connection.ops.sequence_reset_sql(no_style(), [TipoProducto]):
                cursor.execute(sql)
    return tipo


MOVIMIENTOS_URL = "/api/v1/inventarios/movimientos/"


class MovimientoOperacionViewSetScopeTenantTests(TestCase):
    """``MovimientoOperacionViewSet.get_queryset()``: quién ve qué movimientos.

    El branch roto: la empresa salía de un query param OPCIONAL en vez del
    usuario autenticado, así que omitirlo devolvía los movimientos de TODAS las
    empresas. Desde EC-1038 la fuente es el ledger (``MovimientoInventario``), no
    la bitácora, y ``empresa_id``/``empresa`` ya no son filtros: el alcance sale
    sólo del usuario (empresa activa + sucursales permitidas).
    """

    @classmethod
    def _tenant(cls, codigo, email):
        empresa = Empresa.objects.create(codigo=codigo, razon_social=f"{codigo} SA")
        sucursal = Sucursal.objects.create(
            empresa=empresa, codigo=codigo[:3].upper(), nombre=codigo
        )
        # Sin ser admin (el admin no pasa por el código): sólo el código de lectura
        # (EC-1038), para que el alcance se pruebe con un usuario común.
        usuario = Usuario.objects.create(
            username=email, email=email, empresa=empresa, sucursal_default=sucursal
        )
        cls._dar_lectura(usuario, empresa)
        movimiento = MovimientoInventario.objects.create(
            empresa=empresa, sucursal=sucursal, usuario=usuario, tipo_movimiento="ENTRADA",
        )
        MovimientoInventarioDetalle.objects.create(movimiento_inventario=movimiento, cantidad=Decimal("5"))
        return {"empresa": empresa, "sucursal": sucursal, "usuario": usuario, "evento": movimiento}

    @staticmethod
    def _dar_lectura(usuario, empresa):
        """``R-CONFIGURACION`` por override; ``empresa=None`` vale para cualquier empresa
        (también para un usuario sin empresa activa)."""
        permiso, _ = Permiso.objects.get_or_create(clave="R-CONFIGURACION", defaults={"nombre": "R-CONFIGURACION"})
        UsuarioPermiso.objects.create(usuario=usuario, permiso=permiso, tipo=UsuarioPermiso.TIPO_GRANT, empresa=empresa)

    @classmethod
    def setUpTestData(cls):
        cls.a = cls._tenant("acme-inv", "a@acme-inv.test")
        cls.b = cls._tenant("globex-inv", "b@globex-inv.test")

        # Usuario común con el código de lectura (override sin empresa): pasa el permiso
        # y llega al alcance, que sin empresa activa no devuelve nada.
        cls.sin_empresa = Usuario.objects.create(
            username="huerfano-inv", email="huerfano@nowhere-inv.test"
        )
        cls._dar_lectura(cls.sin_empresa, None)
        # El mismo caso sin el código: lo detiene el permiso, antes del alcance.
        cls.sin_empresa_sin_codigo = Usuario.objects.create(
            username="huerfano-inv-2", email="huerfano2@nowhere-inv.test"
        )
        cls.superuser = Usuario.objects.create(
            username="root-inv", email="root@nowhere-inv.test", is_superuser=True
        )
        cls.superuser_con_empresa = Usuario.objects.create(
            username="root-inv-a",
            email="root-a@acme-inv.test",
            empresa=cls.a["empresa"],
            is_superuser=True,
        )
        # Acceso a una segunda empresa por el M2M ``empresas``: no da alcance (#538).
        cls.multi_empresa = Usuario.objects.create(
            username="multi-inv",
            email="multi@acme-inv.test",
            empresa=cls.a["empresa"],
            sucursal_default=cls.a["sucursal"],
        )
        cls._dar_lectura(cls.multi_empresa, cls.a["empresa"])
        cls.multi_empresa.empresas.add(cls.b["empresa"])

    def _ids(self, user, url=MOVIMIENTOS_URL):
        client = APIClient()
        client.force_authenticate(user=user)
        resp = client.get(url)
        self.assertEqual(resp.status_code, 200)
        return [row["id"] for row in resp.json()]

    def _rechaza_el_param(self, user, url, nombre):
        """#1708: ``empresa_id``/``empresa`` no son parámetros del listado (EC-1038): 400
        ``{"parametros": [...]}`` sin ninguna fila, ni propia ni ajena."""
        client = APIClient()
        client.force_authenticate(user=user)
        resp = client.get(url)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(list(resp.json()), ["parametros"])
        self.assertTrue(resp.json()["parametros"][0].startswith(f"Parámetros no soportados: {nombre}."))

    # --- el branch roto -------------------------------------------------------

    def test_usuario_de_empresa_a_no_ve_eventos_de_empresa_b(self):
        """Sin ningún query param: antes devolvía los de todas."""
        self.assertEqual(self._ids(self.a["usuario"]), [self.a["evento"].pk])

    def test_empresa_id_de_otra_empresa_no_abre_el_scope(self):
        """El param no es la fuente del tenant (EC-1038: ya ni siquiera es filtro; #1708: el
        listado lo rechaza)."""
        url = f"{MOVIMIENTOS_URL}?empresa_id={self.b['empresa'].pk}"
        self._rechaza_el_param(self.a["usuario"], url, "empresa_id")

    def test_empresa_alias_del_param_tampoco_abre_el_scope(self):
        url = f"{MOVIMIENTOS_URL}?empresa={self.b['empresa'].pk}"
        self._rechaza_el_param(self.a["usuario"], url, "empresa")

    def test_usuario_sin_empresa_no_ve_ningun_evento(self):
        self.assertEqual(self._ids(self.sin_empresa), [])

    def test_usuario_sin_empresa_ni_codigo_es_403(self):
        """El permiso va antes que el alcance: sin ``R-CONFIGURACION``, 403 (no ``[]``)."""
        client = APIClient()
        client.force_authenticate(user=self.sin_empresa_sin_codigo)
        self.assertEqual(client.get(MOVIMIENTOS_URL).status_code, 403)
        self.assertEqual(client.get(f"{MOVIMIENTOS_URL}{self.a['evento'].pk}/detalles/").status_code, 403)

    def test_retrieve_de_otra_empresa_devuelve_404(self):
        client = APIClient()
        client.force_authenticate(user=self.a["usuario"])
        resp = client.get(f"{MOVIMIENTOS_URL}{self.b['evento'].pk}/")
        self.assertEqual(resp.status_code, 404)

    def test_detalles_de_otra_empresa_no_expone_los_payloads(self):
        """``detalles`` sale del mismo alcance: no expone renglones ajenos."""
        client = APIClient()
        client.force_authenticate(user=self.a["usuario"])
        resp = client.get(f"{MOVIMIENTOS_URL}{self.b['evento'].pk}/detalles/")
        self.assertEqual(resp.status_code, 404)
        self.assertNotIn("detalle", resp.json())

    def test_detalles_no_encontrado_es_404_como_el_formal(self):
        """#1633: id inexistente, no numérico, de otra empresa o sin empresa → 404 con el
        mismo cuerpo que ``formal/{id}/detalles/``."""
        no_encontrado = {"movimiento": "Movimiento no encontrado."}
        client = APIClient()
        client.force_authenticate(user=self.a["usuario"])
        for pk in (self.b["evento"].pk, 999999999, "abc"):
            with self.subTest(pk=pk):
                resp = client.get(f"{MOVIMIENTOS_URL}{pk}/detalles/")
                self.assertEqual((resp.status_code, resp.json()), (404, no_encontrado))
        client.force_authenticate(user=self.sin_empresa)
        resp = client.get(f"{MOVIMIENTOS_URL}{self.a['evento'].pk}/detalles/")
        self.assertEqual((resp.status_code, resp.json()), (404, no_encontrado))
        # El propio sigue abriendo.
        client.force_authenticate(user=self.a["usuario"])
        self.assertEqual(client.get(f"{MOVIMIENTOS_URL}{self.a['evento'].pk}/detalles/").status_code, 200)

    # --- dentro del scope -----------------------------------------------------

    def test_empresa_id_propia_sigue_filtrando(self):
        """Con la propia, igual que con otra: el param no existe (EC-1038) y, desde #1708,
        el listado lo rechaza en vez de ignorarlo."""
        url = f"{MOVIMIENTOS_URL}?empresa_id={self.a['empresa'].pk}"
        self._rechaza_el_param(self.a["usuario"], url, "empresa_id")

    def test_multi_empresa_no_acota_a_una_que_no_es_la_activa(self):
        """El M2M ``empresas`` no da alcance (#538): pedir B con A activa no trae B (#1708: 400)."""
        url = f"{MOVIMIENTOS_URL}?empresa_id={self.b['empresa'].pk}"
        self._rechaza_el_param(self.multi_empresa, url, "empresa_id")

    def test_filtro_accion_sigue_vivo(self):
        """EC-1038: el filtro de tipo es ``?tipo=`` (``?accion=`` ya no filtra)."""
        MovimientoInventario.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], usuario=self.a["usuario"],
            tipo_movimiento="SALIDA",
        )
        url = f"{MOVIMIENTOS_URL}?tipo=ENTRADA"
        self.assertEqual(self._ids(self.a["usuario"], url), [self.a["evento"].pk])

    # --- no regresión en las ramas que ya eran correctas ----------------------

    def test_multi_empresa_solo_ve_su_empresa_activa(self):
        self.assertEqual(self._ids(self.multi_empresa), [self.a["evento"].pk])

    # El superusuario también se limita a su empresa activa (EC-798, #1131); sin
    # empresa no ve nada.
    def test_superuser_ve_solo_su_empresa_activa(self):
        self.assertEqual(self._ids(self.superuser_con_empresa), [self.a["evento"].pk])
        self.assertEqual(self._ids(self.superuser), [])

    def test_superuser_no_abre_otra_empresa_con_el_param(self):
        url = f"{MOVIMIENTOS_URL}?empresa_id={self.b['empresa'].pk}"
        self._rechaza_el_param(self.superuser_con_empresa, url, "empresa_id")

    def test_solo_devuelve_eventos_de_inventarios_sobre_existencias(self):
        """EC-1038: sólo movimientos activos del ledger; la bitácora ya no es la fuente."""
        AuditoriaEvento.objects.create(
            empresa=self.a["empresa"], usuario=self.a["usuario"],
            modulo="inventarios", accion="ENTRADA", tabla="existencias",
        )
        MovimientoInventario.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], usuario=self.a["usuario"],
            tipo_movimiento="ENTRADA", activo=False,
        )
        self.assertEqual(self._ids(self.a["usuario"]), [self.a["evento"].pk])


EXISTENCIAS_URL = "/api/v1/inventarios/existencias/"


class ExistenciaViewSetScopeTenantTests(TestCase):
    """``ExistenciaViewSet``: aislamiento por empresa/sucursal del almacén.

    ``Existencia`` no tiene ``empresa`` propia: la hereda de ``almacen.empresa``.
    El alcance es el mismo que el resto de ``inventarios`` (almacenes,
    ubicaciones y los reportes de esta misma clase): empresas del usuario
    (``empresa`` + M2M ``empresas``) Y sus ``sucursales``.

    Nota: las rutas de detalle (retrieve/PUT/PATCH/DELETE) hoy responden 404 a
    todos porque ``get_queryset`` devuelve un queryset recortado por ``limit``;
    se dejan así a propósito, las pruebas de detalle sólo fijan que lo ajeno
    siga siendo 404.
    """

    @classmethod
    def _tenant(cls, codigo):
        empresa = Empresa.objects.create(codigo=codigo, razon_social=f"{codigo} SA")
        sucursal = Sucursal.objects.create(empresa=empresa, codigo=codigo[:3].upper(), nombre=codigo)
        almacen = Almacen.objects.create(
            empresa=empresa, sucursal=sucursal, codigo=f"{codigo}-1", nombre=f"{codigo} 1",
        )
        ubicacion = Ubicacion.objects.create(almacen=almacen, pasillo="1")
        producto = Producto.objects.create(tipo=_tipo_producto(), empresa=empresa, nombre=f"Producto {codigo}")
        variante = ProductoVariante.objects.create(
            producto=producto, empresa=empresa, color=cls.color, sku=f"{codigo}-SKU", precio_base="1",
        )
        existencia = Existencia.objects.create(producto=producto, almacen=almacen, cantidad="10")
        regular = Usuario.objects.create(
            username=f"r@{codigo}.test", email=f"r@{codigo}.test", empresa=empresa,
        )
        admin = Usuario.objects.create(
            username=f"a@{codigo}.test", email=f"a@{codigo}.test", empresa=empresa, is_admin_empresa=True,
        )
        for usuario in (regular, admin):
            usuario.sucursales.add(sucursal)
        return {
            "empresa": empresa, "sucursal": sucursal, "almacen": almacen, "ubicacion": ubicacion,
            "producto": producto, "variante": variante, "existencia": existencia,
            "regular": regular, "admin": admin,
        }

    @classmethod
    def setUpTestData(cls):
        cls.color = Color.objects.create(nombre="Negro", codigo="NEG", codigo_hex="#000000")
        cls.a = cls._tenant("acme-ex")
        cls.b = cls._tenant("globex-ex")

        cls.sin_empresa = Usuario.objects.create(
            username="huerfano-ex", email="huerfano@nowhere-ex.test", is_admin_empresa=True,
        )
        # Sin empresa pero CON la sucursal de B: la sucursal sola no abre el alcance.
        cls.sin_empresa.sucursales.add(cls.b["sucursal"])
        # Con empresa activa A: el superusuario solo opera en ella (EC-798, #1131).
        cls.superuser = Usuario.objects.create(
            username="root-ex", email="root@nowhere-ex.test", is_superuser=True, empresa=cls.a["empresa"],
        )
        cls.multi_empresa = Usuario.objects.create(
            username="multi-ex", email="multi@acme-ex.test", empresa=cls.a["empresa"],
        )
        cls.multi_empresa.empresas.add(cls.b["empresa"])
        cls.multi_empresa.sucursales.add(cls.a["sucursal"], cls.b["sucursal"])

    def _client(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def _ids(self, user, params=None):
        resp = self._client(user).get(EXISTENCIAS_URL, params or {})
        self.assertEqual(resp.status_code, 200, resp.content)
        return sorted(row["id"] for row in resp.json())

    # --- lectura --------------------------------------------------------------

    def test_list_solo_devuelve_existencias_del_alcance_del_usuario(self):
        self.assertEqual(self._ids(self.a["regular"]), [self.a["existencia"].pk])
        self.assertEqual(self._ids(self.a["admin"]), [self.a["existencia"].pk])

    def test_filtros_de_almacen_o_empresa_ajenos_no_abren_el_alcance(self):
        for params in (
            {"almacen_id": self.b["almacen"].pk},
            {"empresa_id": self.b["empresa"].pk},
            {"producto_id": self.b["producto"].pk},
        ):
            self.assertEqual(self._ids(self.a["regular"], params), [], params)

    def test_usuario_sin_empresa_no_ve_nada(self):
        self.assertEqual(self._ids(self.sin_empresa), [])
        self.assertEqual(self._ids(self.sin_empresa, {"almacen_id": self.b["almacen"].pk}), [])

    def test_usuario_sin_sucursales_no_ve_nada(self):
        sin_sucursal = Usuario.objects.create(
            username="sinsuc-ex", email="sinsuc@acme-ex.test", empresa=self.a["empresa"],
        )
        self.assertEqual(self._ids(sin_sucursal), [])

    def test_multi_empresa_solo_ve_su_empresa_activa(self):
        """Solo la empresa activa (EC-816); el M2M ``empresas`` no amplía la lectura."""
        self.assertEqual(self._ids(self.multi_empresa), [self.a["existencia"].pk])
        self.assertEqual(
            self._ids(self.multi_empresa, {"empresa_id": self.b["empresa"].pk}), [],
        )

    def test_superusuario_ve_solo_su_empresa_activa(self):
        self.assertEqual(self._ids(self.superuser), [self.a["existencia"].pk])
        self.assertEqual(self._ids(self.superuser, {"almacen_id": self.b["almacen"].pk}), [])

    def test_detalle_update_y_delete_de_otra_empresa_son_404_y_no_tocan_la_fila(self):
        ajena = self.b["existencia"]
        for user in (self.a["regular"], self.a["admin"]):
            client = self._client(user)
            url = f"{EXISTENCIAS_URL}{ajena.pk}/"
            self.assertEqual(client.get(url).status_code, 404, user.email)
            if user.is_admin_empresa:
                self.assertEqual(client.patch(url, {"cantidad": "99"}, format="json").status_code, 404)
                self.assertEqual(
                    client.put(
                        url, {"almacen": self.b["almacen"].pk, "cantidad": "99"}, format="json",
                    ).status_code,
                    404,
                )
                self.assertEqual(client.delete(url).status_code, 404)
        ajena.refresh_from_db()
        self.assertEqual(str(ajena.cantidad), "10.0000")

    def test_detalle_propio_es_200_y_ordering_no_revienta(self):
        """#835: el 404 de la ajena sale del alcance, no del ``limit`` recortado
        en ``get_queryset``; el detalle propio y ``?ordering=`` funcionan."""
        propia = self.a["existencia"]
        for user in (self.a["admin"], self.superuser):
            with self.subTest(user=user.email):
                client = self._client(user)
                self.assertEqual(client.get(f"{EXISTENCIAS_URL}{propia.pk}/").status_code, 200)
                resp = client.get(EXISTENCIAS_URL, {"ordering": "cantidad"})
                self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(self._ids(self.superuser, {"limit": "1"})), 1)

    # --- acceso al almacén en create (antes del save) ---------------------------

    def _crear(self, user, **payload):
        return self._client(user).post(EXISTENCIAS_URL, {"cantidad": "1", **payload}, format="json")

    def test_admin_no_crea_en_almacen_de_otra_empresa_ni_deja_la_fila(self):
        resp = self._crear(self.a["admin"], almacen=self.b["almacen"].pk, producto=self.b["producto"].pk)
        self.assertEqual(resp.status_code, 403, resp.content)
        # Antes el save() corría primero y la fila se quedaba pese al 403.
        self.assertEqual(Existencia.objects.filter(almacen=self.b["almacen"]).count(), 1)

    def test_admin_sin_empresa_no_crea_aunque_tenga_la_sucursal(self):
        # Antes la guarda era ``user.empresa_id and ...``: sin empresa se saltaba.
        resp = self._crear(self.sin_empresa, almacen=self.b["almacen"].pk, producto=self.b["producto"].pk)
        self.assertEqual(resp.status_code, 403, resp.content)
        self.assertEqual(Existencia.objects.filter(almacen=self.b["almacen"]).count(), 1)

    def test_create_legitimo_y_superusuario_siguen_funcionando(self):
        propia = self._crear(self.a["admin"], almacen=self.a["almacen"].pk, producto=self.a["producto"].pk)
        self.assertEqual(propia.status_code, 201, propia.content)
        self.assertEqual(propia.json()["almacen"], self.a["almacen"].pk)
        root = self._crear(self.superuser, almacen=self.a["almacen"].pk, producto=self.a["producto"].pk)
        self.assertEqual(root.status_code, 201, root.content)
        # En un almacén de otra empresa no, ni siendo superusuario (#1131).
        ajena = self._crear(self.superuser, almacen=self.b["almacen"].pk, producto=self.b["producto"].pk)
        self.assertEqual(ajena.status_code, 403, ajena.content)

    # --- relacionados == empresa del almacén (todos, superusuario incluido) -----

    def test_create_con_relacionados_de_otra_empresa_es_rechazado(self):
        propio = {"almacen": self.a["almacen"].pk}
        for user in (self.a["admin"], self.superuser):
            for campo, ajeno in (
                ("producto", self.b["producto"]),
                ("producto_variante", self.b["variante"]),
                ("ubicacion", self.b["ubicacion"]),
            ):
                resp = self._crear(user, **propio, **{campo: ajeno.pk})
                self.assertEqual(resp.status_code, 400, (user.email, campo, resp.content))
                self.assertIn(campo, resp.json())
        self.assertEqual(Existencia.objects.filter(almacen=self.a["almacen"]).count(), 1)

    def test_update_con_relacionados_de_otra_empresa_es_rechazado(self):
        # Las rutas de detalle hoy son 404 para todos (ver docstring), así que
        # la regla del serializer se fija directo sobre él, en PATCH y PUT.
        propia = self.a["existencia"]
        request = APIRequestFactory().patch("/")
        request.user = self.superuser
        for data, partial in (
            ({"producto": self.b["producto"].pk}, True),
            ({"producto_variante": self.b["variante"].pk}, True),
            ({"almacen": self.b["almacen"].pk}, True),  # la otra mitad: el almacén cambia
            ({"almacen": self.a["almacen"].pk, "producto": self.b["producto"].pk, "cantidad": "1"}, False),
        ):
            serializer = ExistenciaSerializer(
                propia, data=data, partial=partial, context={"request": request},
            )
            self.assertFalse(serializer.is_valid(), data)
        ok = ExistenciaSerializer(
            propia, data={"producto_variante": self.a["variante"].pk}, partial=True,
            context={"request": request},
        )
        self.assertTrue(ok.is_valid(), ok.errors)

    def test_create_con_relacionados_de_la_misma_empresa_sigue_funcionando(self):
        resp = self._crear(
            self.a["admin"],
            almacen=self.a["almacen"].pk,
            producto_variante=self.a["variante"].pk,
            ubicacion=self.a["ubicacion"].pk,
        )
        self.assertEqual(resp.status_code, 201, resp.content)


class ExistenciasClasicoStockDesdeCantidad1820Tests(TestCase):
    """#1820: el listado y el detalle clásicos (``GET existencias/`` y ``{id}/``) dan
    ``stock`` = ``max(int(cantidad), 0)``, la regla de ``existencias/por-almacen/``
    (``existencias_por_almacen.PIEZAS``), y no el espejo ``Existencia.stock`` que las TR,
    los despachos y sus reintegros dejaron desfasado en filas viejas. ``?ordering=stock``
    ordena por ese mismo valor. La forma de la respuesta no cambia, la lectura no reescribe
    la columna y las escrituras la siguen guardando tal cual."""

    # Piezas esperadas de cada fila: ``(cantidad, espejo desfasado)`` -> stock.
    FILAS = {
        "siete": ("7", 0, 7),          # entró por TR y el espejo no se movió
        "tres": ("3", 99, 3),          # salió por TR y el espejo no bajó
        "fraccion": ("2.75", 0, 2),    # piezas enteras de la fracción
        "sobregiro": ("-2", 5, 0),     # nunca negativas
    }

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="ex-1820", razon_social="Ex 1820 SA")
        sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="E18", nombre="ex 1820")
        cls.almacen = Almacen.objects.create(empresa=cls.empresa, sucursal=sucursal, codigo="E18-1", nombre="Alm 1820")
        producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera 1820")
        cls.ex = {
            nombre: Existencia.objects.create(producto=producto, almacen=cls.almacen, cantidad=cantidad, stock=espejo)
            for nombre, (cantidad, espejo, _) in cls.FILAS.items()
        }
        cls.espejos = {cls.ex[nombre].pk: espejo for nombre, (_, espejo, _) in cls.FILAS.items()}
        cls.user = Usuario.objects.create(username="u@ex1820.test", email="u@ex1820.test", empresa=cls.empresa)
        cls.admin = Usuario.objects.create(
            username="a@ex1820.test", email="a@ex1820.test", empresa=cls.empresa, is_admin_empresa=True,
        )
        for usuario in (cls.user, cls.admin):
            usuario.sucursales.add(sucursal)

    def _client(self, user=None):
        client = APIClient()
        client.force_authenticate(user=user or self.user)
        return client

    def _get(self, url=EXISTENCIAS_URL, **params):
        resp = self._client().get(url, params)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def _ids(self, *nombres):
        return [self.ex[nombre].pk for nombre in nombres]

    def _espejos_en_bd(self):
        return dict(Existencia.objects.filter(almacen=self.almacen).values_list("pk", "stock"))

    def test_listado_y_detalle_calculan_stock_desde_cantidad(self):
        filas = {f["id"]: f for f in self._get()}
        for nombre, (_, _, piezas) in self.FILAS.items():
            with self.subTest(nombre):
                pk = self.ex[nombre].pk
                self.assertEqual(filas[pk]["stock"], piezas)
                self.assertEqual(self._get(f"{EXISTENCIAS_URL}{pk}/")["stock"], piezas)
        self.assertEqual(self._espejos_en_bd(), self.espejos)  # la lectura no reescribe nada

    def test_mismo_stock_que_por_almacen(self):
        clasico = {f["id"]: f["stock"] for f in self._get(almacen_id=self.almacen.pk)}
        pantalla = {f["id"]: f["stock"] for f in self._get(f"{EXISTENCIAS_URL}por-almacen/", almacen_id=self.almacen.pk)}
        self.assertEqual(clasico, pantalla)

    def test_ordering_por_stock_usa_las_piezas_calculadas(self):
        # Por la columna el orden ascendente sería siete/fraccion (0), sobregiro (5), tres (99).
        ascendente = self._ids("sobregiro", "fraccion", "tres", "siete")
        descendente = ascendente[::-1]
        for ordering, esperado in (
            ("stock", ascendente), ("-stock", descendente), ("almacen,-stock", descendente),
        ):
            with self.subTest(ordering=ordering):
                filas = self._get(ordering=ordering)
                self.assertEqual([f["id"] for f in filas], esperado)
                self.assertEqual([f["stock"] for f in filas], sorted((f["stock"] for f in filas), reverse=esperado == descendente))
        # El recorte por ``limit`` va después del orden: las de más piezas.
        self.assertEqual([f["id"] for f in self._get(ordering="-stock", limit="2")], self._ids("siete", "tres"))
        # Los demás campos ordenan como antes.
        self.assertEqual([f["id"] for f in self._get(ordering="cantidad")], ascendente)
        self.assertEqual([f["id"] for f in self._get(ordering="-id")], sorted(self.espejos, reverse=True))

    def test_la_forma_de_la_respuesta_no_cambia(self):
        for fila in (self._get()[0], self._get(f"{EXISTENCIAS_URL}{self.ex['siete'].pk}/")):
            self.assertEqual(set(fila), set(ExistenciaSerializer().fields))
            self.assertIsInstance(fila["stock"], int)

    def test_las_escrituras_guardan_stock_tal_cual_y_responden_las_piezas(self):
        """El ``stock`` del body se sigue guardando en la columna (no se tocan los datos ni
        los escritores del espejo); la respuesta, como la lectura, trae las piezas."""
        client = self._client(self.admin)
        alta = client.post(EXISTENCIAS_URL, {
            "almacen": self.almacen.pk, "producto": self.ex["siete"].producto_id, "cantidad": "4.5", "stock": 10,
        }, format="json")
        self.assertEqual(alta.status_code, 201, alta.content)
        self.assertEqual(alta.json()["stock"], 4)
        self.assertEqual(Existencia.objects.get(pk=alta.json()["id"]).stock, 10)
        url = f"{EXISTENCIAS_URL}{self.ex['tres'].pk}/"
        edicion = client.patch(url, {"cantidad": "8", "stock": 1}, format="json")
        self.assertEqual(edicion.status_code, 200, edicion.content)
        self.assertEqual(edicion.json()["stock"], 8)
        self.assertEqual(Existencia.objects.get(pk=self.ex["tres"].pk).stock, 1)
        self.assertEqual(client.get(url).json()["stock"], 8)

    def test_consultas_no_crecen_con_las_filas(self):
        def consultas(**params):
            with CaptureQueriesContext(connection) as ctx:
                self._get(**params)
            return len(ctx.captured_queries)

        pocas = {params: consultas(**dict(params)) for params in ((), (("ordering", "-stock"),))}
        producto = self.ex["siete"].producto
        Existencia.objects.bulk_create([
            Existencia(producto=producto, almacen=self.almacen, cantidad=str(i), stock=0) for i in range(30)
        ])
        for params, cuantas in pocas.items():
            with self.subTest(params=params):
                self.assertEqual(consultas(**dict(params)), cuantas)
        self.assertEqual(pocas[()], pocas[(("ordering", "-stock"),)])


OPERACIONES_URL = "/api/v1/inventarios/operaciones/"


class OperacionInventarioScopeTenantTests(TestCase):
    """``OperacionInventarioViewSet`` (entrada/salida/ajuste): aislamiento.

    Mismo alcance que ``ExistenciaViewSet`` (``almacenes_en_alcance``). El
    almacén fuera de alcance se trata como no encontrado (400 con el mensaje
    existente, igual que un pedido de otra empresa en ``_get_pedido``).
    """

    @classmethod
    def _tenant(cls, codigo):
        empresa = Empresa.objects.create(codigo=codigo, razon_social=f"{codigo} SA")
        sucursal = Sucursal.objects.create(empresa=empresa, codigo=codigo[:3].upper(), nombre=codigo)
        almacen = Almacen.objects.create(
            empresa=empresa, sucursal=sucursal, codigo=f"{codigo}-1", nombre=f"{codigo} 1",
        )
        ubicacion = Ubicacion.objects.create(almacen=almacen, pasillo="1")
        producto = Producto.objects.create(tipo=_tipo_producto(), empresa=empresa, nombre=f"Producto {codigo}")
        variante = ProductoVariante.objects.create(
            producto=producto, empresa=empresa, color=cls.color, sku=f"{codigo}-SKU", precio_base="1",
        )
        existencia = Existencia.objects.create(producto=producto, almacen=almacen, cantidad="10")
        admin = Usuario.objects.create(
            username=f"a@{codigo}.test", email=f"a@{codigo}.test", empresa=empresa, is_admin_empresa=True,
        )
        admin.sucursales.add(sucursal)
        return {
            "empresa": empresa, "sucursal": sucursal, "almacen": almacen, "ubicacion": ubicacion,
            "producto": producto, "variante": variante, "existencia": existencia, "admin": admin,
        }

    @classmethod
    def setUpTestData(cls):
        cls.color = Color.objects.create(nombre="Negro", codigo="NEG", codigo_hex="#000000")
        cls.a = cls._tenant("acme-op")
        cls.b = cls._tenant("globex-op")
        cls.superuser = Usuario.objects.create(
            username="root-op", email="root@nowhere-op.test", is_superuser=True, empresa=cls.a["empresa"],
        )

    def _post(self, user, tipo, almacen, items, **extra):
        client = APIClient()
        client.force_authenticate(user=user)
        return client.post(
            f"{OPERACIONES_URL}{tipo}/", {"almacen": almacen.pk, "items": items, **extra}, format="json",
        )

    def _huella(self):
        """Todo lo que una operación escribe: debe quedar intacto si se rechaza."""
        return (
            sorted(Existencia.objects.values_list("id", "cantidad")),
            MovimientoInventario.objects.count(),
            MovimientoInventarioDetalle.objects.count(),
            AjusteInventario.objects.count(),
            AuditoriaEvento.objects.filter(modulo="inventarios").count(),
        )

    def _assert_rechazo_sin_escrituras(self, resp, campo, status=400):
        self.assertEqual(resp.status_code, status, resp.content)
        self.assertIn(campo, resp.json())

    # --- alcance del almacén ----------------------------------------------------

    def test_almacen_de_otra_empresa_es_rechazado_en_las_tres_operaciones(self):
        antes = self._huella()
        for tipo, cantidad in (("entrada", "1"), ("salida", "1"), ("ajuste", "0")):
            resp = self._post(
                self.a["admin"], tipo, self.b["almacen"],
                [{"producto": self.b["producto"].pk, "cantidad": cantidad}],
            )
            self._assert_rechazo_sin_escrituras(resp, "almacen")
            self.assertEqual(resp.json(), {"almacen": "Almacén no encontrado."})
        self.assertEqual(self._huella(), antes)

    def test_usuario_sin_alcance_es_rechazado(self):
        sin_empresa = Usuario.objects.create(
            username="huerfano-op", email="huerfano@nowhere-op.test", is_admin_empresa=True,
        )
        sin_empresa.sucursales.add(self.b["sucursal"])  # la sucursal sola no abre el alcance
        sin_sucursal = Usuario.objects.create(
            username="sinsuc-op", email="sinsuc@acme-op.test",
            empresa=self.a["empresa"], is_admin_empresa=True,
        )
        antes = self._huella()
        for user, almacen, producto in (
            (sin_empresa, self.b["almacen"], self.b["producto"]),
            (sin_sucursal, self.a["almacen"], self.a["producto"]),
        ):
            resp = self._post(user, "entrada", almacen, [{"producto": producto.pk, "cantidad": "1"}])
            self._assert_rechazo_sin_escrituras(resp, "almacen")
        self.assertEqual(self._huella(), antes)

    # --- producto / variante / ubicación == empresa del almacén (todos) ----------

    def test_relacionados_de_otra_empresa_son_rechazados_incluso_al_superusuario(self):
        antes = self._huella()
        for user in (self.a["admin"], self.superuser):
            for item, campo in (
                ({"producto": self.b["producto"].pk}, "items"),
                ({"producto_variante": self.b["variante"].pk}, "items"),
                # #1590: la ubicación es del renglón: ``{"items": {"0": {"ubicacion": [...]}}}``.
                ({"producto": self.a["producto"].pk, "ubicacion": self.b["ubicacion"].pk}, "items"),
            ):
                for tipo in ("entrada", "ajuste"):
                    resp = self._post(user, tipo, self.a["almacen"], [{**item, "cantidad": "1"}])
                    self._assert_rechazo_sin_escrituras(resp, campo)
        self.assertEqual(self._huella(), antes)

    def test_linea_ajena_despues_de_una_valida_no_deja_escrituras(self):
        antes = self._huella()
        resp = self._post(
            self.a["admin"], "entrada", self.a["almacen"],
            [
                {"producto": self.a["producto"].pk, "cantidad": "5"},
                {"producto": self.b["producto"].pk, "cantidad": "5"},
            ],
        )
        self._assert_rechazo_sin_escrituras(resp, "items")
        # #1590: solo el renglón que falla, por su índice (desde 0), como DRF 3.18.
        self.assertEqual(resp.json()["items"], {"1": {"producto": [
            "producto no pertenece a la empresa del almacén."]}})
        self.assertEqual(self._huella(), antes)

    def test_errores_de_renglon_con_la_forma_de_drf(self):
        """#1590: los errores de un renglón van ``{"items": {"<i>": {"<campo>": [...]}}}``;
        los de la lista completa, como lista de mensajes. Con el alias ``detalle``, la llave
        del error es ``detalle``."""
        admin, almacen, producto = self.a["admin"], self.a["almacen"], self.a["producto"].pk
        bueno = {"producto": producto, "cantidad": "1"}
        casos = [
            ("entrada", [bueno, {"producto": producto, "cantidad": "x"}],
             {"items": {"1": {"cantidad": ["Cantidad inválida."]}}}),
            ("entrada", [bueno, {"cantidad": "1"}],
             {"items": {"1": {"non_field_errors": [
                 "producto, producto_variante o variante_produccion es requerido."]}}}),
            ("entrada", [{"producto": producto, "cantidad": "1", "ubicacion": self.b["ubicacion"].pk}],
             {"items": {"0": {"ubicacion": ["Ubicación inválida para el almacén."]}}}),
            ("salida", [bueno, {"producto": producto, "cantidad": "0"}],
             {"items": {"1": {"cantidad": ["cantidad debe ser > 0 para entradas/salidas."]}}}),
            ("ajuste", [{"producto": producto, "cantidad": "-1"}],
             {"items": {"0": {"cantidad": ["En ajuste, cantidad debe ser >= 0 (cantidad final)."]}}}),
            ("entrada", [], {"items": ["items debe ser una lista no vacía."]}),
        ]
        antes = self._huella()
        for tipo, items, esperado in casos:
            with self.subTest(tipo=tipo, items=items):
                resp = self._post(admin, tipo, almacen, items)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(resp.json(), esperado)
        client = APIClient()
        client.force_authenticate(admin)
        resp = client.post(f"{OPERACIONES_URL}entrada/", {
            "almacen": almacen.pk, "detalle": [{"producto": producto, "cantidad": "x"}]}, format="json")
        self.assertEqual(resp.json(), {"detalle": {"0": {"cantidad": ["Cantidad inválida."]}}})
        self.assertEqual(self._huella(), antes)

    # --- empresa/sucursal salen del almacén; el body no las puede contradecir ----

    def test_empresa_o_sucursal_del_body_en_conflicto_se_rechaza(self):
        antes = self._huella()
        item = [{"producto": self.a["producto"].pk, "cantidad": "1"}]
        for extra, campo in (
            ({"empresa": self.b["empresa"].pk}, "empresa"),
            ({"empresa_id": self.b["empresa"].pk}, "empresa"),
            ({"sucursal": self.b["sucursal"].pk}, "sucursal"),
            ({"sucursal_id": self.b["sucursal"].pk}, "sucursal"),
        ):
            for user in (self.a["admin"], self.superuser):
                resp = self._post(user, "ajuste", self.a["almacen"], item, **extra)
                self._assert_rechazo_sin_escrituras(resp, campo)
        self.assertEqual(self._huella(), antes)

    def test_empresa_y_sucursal_del_body_coincidentes_se_aceptan(self):
        resp = self._post(
            self.a["admin"], "entrada", self.a["almacen"],
            [{"producto": self.a["producto"].pk, "cantidad": "1"}],
            empresa=self.a["empresa"].pk, sucursal=self.a["sucursal"].pk,
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        movimiento = MovimientoInventario.objects.get(pk=resp.json()["movimiento_inventario_id"])
        self.assertEqual((movimiento.empresa_id, movimiento.sucursal_id), (self.a["empresa"].pk, self.a["sucursal"].pk))

    # --- atomicidad -----------------------------------------------------------

    def test_ajuste_que_falla_a_mitad_no_deja_el_ajuste_huerfano(self):
        # Cualquier fallo dentro de la escritura (p. ej. un desbordamiento
        # numérico en Postgres) debe revertir TODO, incluido el AjusteInventario
        # que antes se creaba fuera del ``transaction.atomic``.
        antes = self._huella()
        with mock.patch(
            "inventarios.api.views.AuditoriaEvento.objects.create", side_effect=DatabaseError("falla simulada"),
        ):
            with self.assertRaises(DatabaseError):
                self._post(
                    self.a["admin"], "ajuste", self.a["almacen"],
                    [{"producto": self.a["producto"].pk, "cantidad": "3"}],
                )
        self.assertEqual(self._huella(), antes)

    # --- movimiento formal: la variante de cada línea se conserva --------------

    def test_movimiento_formal_guarda_la_variante_de_cada_linea(self):
        variante, ubicacion = self.a["variante"], self.a["ubicacion"]
        # (tipo, cantidad enviada, cantidad del detalle, stock final, origen, destino)
        pasos = (
            ("entrada", "5", "5", "5.0000", None, ubicacion.pk),
            ("salida", "2", "2", "3.0000", ubicacion.pk, None),
            ("ajuste", "7", "7", "7.0000", ubicacion.pk, ubicacion.pk),
        )
        for tipo, enviada, en_detalle, stock, origen, destino in pasos:
            resp = self._post(
                self.a["admin"], tipo, self.a["almacen"],
                [{"producto_variante": variante.pk, "ubicacion": ubicacion.pk, "cantidad": enviada}],
            )
            self.assertEqual(resp.status_code, 200, (tipo, resp.content))
            detalle = MovimientoInventarioDetalle.objects.get(
                movimiento_inventario_id=resp.json()["movimiento_inventario_id"],
            )
            self.assertEqual(detalle.producto_variante_id, variante.pk, tipo)
            # Lo que ya se guardaba no cambia.
            self.assertEqual(detalle.producto_id, variante.producto_id, tipo)
            self.assertEqual(detalle.cantidad, Decimal(en_detalle), tipo)
            self.assertEqual((detalle.ubicacion_origen_id, detalle.ubicacion_destino_id), (origen, destino), tipo)
            existencia = Existencia.objects.get(producto_variante=variante, ubicacion=ubicacion)
            self.assertEqual(str(existencia.cantidad), stock, tipo)
            self.assertEqual(existencia.almacen_id, self.a["almacen"].pk, tipo)

    def test_linea_sin_variante_sigue_sin_variante_en_el_movimiento(self):
        resp = self._post(
            self.a["admin"], "entrada", self.a["almacen"], [{"producto": self.a["producto"].pk, "cantidad": "1"}],
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        detalle = MovimientoInventarioDetalle.objects.get(
            movimiento_inventario_id=resp.json()["movimiento_inventario_id"],
        )
        self.assertEqual((detalle.producto_id, detalle.producto_variante_id), (self.a["producto"].pk, None))

    def test_superusuario_opera_solo_en_su_empresa_activa(self):
        resp = self._post(
            self.superuser, "entrada", self.a["almacen"], [{"producto": self.a["producto"].pk, "cantidad": "4"}],
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.a["existencia"].refresh_from_db()
        self.assertEqual(str(self.a["existencia"].cantidad), "14.0000")
        # Un almacén de otra empresa no existe para él (#1131).
        ajena = self._post(
            self.superuser, "entrada", self.b["almacen"], [{"producto": self.b["producto"].pk, "cantidad": "4"}],
        )
        self.assertEqual(ajena.status_code, 400, ajena.content)
        self.b["existencia"].refresh_from_db()
        self.assertEqual(str(self.b["existencia"].cantidad), "10.0000")

    def test_entrada_salida_y_ajuste_legitimos_actualizan_el_stock(self):
        ex = self.a["existencia"]
        pasos = (("entrada", "5", "15.0000"), ("salida", "3", "12.0000"), ("ajuste", "7", "7.0000"))
        for tipo, cantidad, esperado in pasos:
            resp = self._post(
                self.a["admin"], tipo, self.a["almacen"], [{"producto": self.a["producto"].pk, "cantidad": cantidad}],
            )
            self.assertEqual(resp.status_code, 200, (tipo, resp.content))
            self.assertEqual(resp.json()["result"][0]["id"], ex.pk)
            ex.refresh_from_db()
            self.assertEqual(str(ex.cantidad), esperado, tipo)
        self.assertEqual(MovimientoInventario.objects.filter(empresa=self.a["empresa"]).count(), 3)
        self.assertEqual(AjusteInventario.objects.filter(almacen=self.a["almacen"]).count(), 1)
        # Variante + ubicación del mismo almacén: crea su propia existencia.
        resp = self._post(
            self.a["admin"], "entrada", self.a["almacen"],
            [{"producto_variante": self.a["variante"].pk, "ubicacion": self.a["ubicacion"].pk, "cantidad": "2"}],
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(
            str(Existencia.objects.get(producto_variante=self.a["variante"], ubicacion=self.a["ubicacion"]).cantidad),
            "2.0000",
        )


REPORTE_EXISTENCIAS_PRODUCCION_COMPRAS_URL = "/api/v1/inventarios/existencias/reporte-existencias-produccion-compras/"


class ReporteExistenciasProduccionComprasTests(TestCase):
    """``GET .../existencias/reporte-existencias-produccion-compras/``:
    disponible (almacenes de Producto Terminado) + en producción (detalle de
    OP activas) + pendiente de compra (OC no recibidas), agrupado por
    producto con desglose por talla en disponible/producción — mesa de
    control lo usa para decidir resurtido sin cruzar pantallas de producción
    y compras.

    Mismo alcance de almacenes que ``reporte-existencias-periodo``
    (``_build_report_almacenes_queryset``): empresas del usuario Y sus
    sucursales.
    """

    @classmethod
    def _catalogos_compartidos(cls):
        # Catálogos SAT y moneda no son propios de un tenant: se comparten
        # entre A y B para no duplicar setup irrelevante a lo que se prueba.
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        sat_regimen = SatRegimenFiscal.objects.create(codigo="601-RS", descripcion="General de Ley")
        sat_forma_pago = SatFormaPago.objects.create(codigo="99-RS", descripcion="Por definir")
        sat_metodo_pago = SatMetodoPago.objects.create(codigo="PUE-RS", descripcion="Pago en una exhibición")
        cls.proveedor = Proveedor.objects.create(
            nombre="Proveedor Tela", codigo="PROV-RS", razon_social="Proveedor Tela SA",
            telefono="8180000000", contacto_principal="Juan Perez", rfc="XAXX010101000",
            email="proveedor@resurtido.test", moneda=cls.moneda, sat_regimen_fiscal=sat_regimen,
            sat_forma_pago=sat_forma_pago, sat_metodo_pago=sat_metodo_pago,
        )

    @classmethod
    def _tenant(cls, codigo):
        empresa = Empresa.objects.create(codigo=codigo, razon_social=f"{codigo} SA")
        sucursal = Sucursal.objects.create(empresa=empresa, codigo=codigo[:3].upper(), nombre=codigo)
        almacen_pt = Almacen.objects.create(
            empresa=empresa, sucursal=sucursal, codigo=f"{codigo}-00", nombre="Producto Terminado",
            tipo_almacen=TipoAlmacen.PRODUCTO_TERMINADO,
        )
        almacen_mp = Almacen.objects.create(
            empresa=empresa, sucursal=sucursal, codigo=f"{codigo}-MP", nombre="Materia Prima",
            tipo_almacen=TipoAlmacen.MATERIA_PRIMA,
        )
        regular = Usuario.objects.create(
            username=f"mesa@{codigo}.test", email=f"mesa@{codigo}.test", empresa=empresa,
        )
        regular.sucursales.add(sucursal)

        producto = Producto.objects.create(tipo=_tipo_producto(), empresa=empresa, nombre=f"Playera {codigo}", codigo=codigo[:5])  # varchar(5) (EC-780)
        var_ch = ProductoVariante.objects.create(
            producto=producto, empresa=empresa, color=cls.color, talla=cls.talla_ch,
            sku=f"{codigo}-CH", precio_base="100",
        )
        var_m = ProductoVariante.objects.create(
            producto=producto, empresa=empresa, color=cls.color, talla=cls.talla_m,
            sku=f"{codigo}-M", precio_base="100",
        )
        Existencia.objects.create(almacen=almacen_pt, producto_variante=var_ch, cantidad="100")
        Existencia.objects.create(almacen=almacen_pt, producto_variante=var_m, cantidad="50")
        # No debe contar: existencia en almacén de MATERIA_PRIMA, no de PT.
        Existencia.objects.create(almacen=almacen_mp, producto_variante=var_ch, cantidad="999")

        bom = ListaMaterialBom.objects.create(empresa=empresa, producto_variante=var_ch, activo=True)

        op_activa = OrdenProduccion.objects.create(
            empresa=empresa, sucursal=sucursal, folio_op=f"OP-{codigo}-PEND",
            estatus_op=OrdenProduccion.EstatusOrdenProduccion.PENDIENTE,
            fecha_entrega_estimada="2026-11-01", observaciones="Resurtido",
        )
        OrdenProduccionDetalle.objects.create(op=op_activa, bom=bom, cantidad="20", unidad=cls.unidad, producto_variante=var_ch)
        OrdenProduccionDetalle.objects.create(op=op_activa, bom=bom, cantidad="10", unidad=cls.unidad, producto_variante=var_m)

        # No deben contar como "en producción": completada y cancelada.
        op_completa = OrdenProduccion.objects.create(
            empresa=empresa, sucursal=sucursal, folio_op=f"OP-{codigo}-COMP",
            estatus_op=OrdenProduccion.EstatusOrdenProduccion.COMPLETADO,
        )
        OrdenProduccionDetalle.objects.create(op=op_completa, bom=bom, cantidad="500", unidad=cls.unidad, producto_variante=var_ch)

        op_cancelada = OrdenProduccion.objects.create(
            empresa=empresa, sucursal=sucursal, folio_op=f"OP-{codigo}-CANC",
            estatus_op=OrdenProduccion.EstatusOrdenProduccion.CANCELADO,
        )
        OrdenProduccionDetalle.objects.create(op=op_cancelada, bom=bom, cantidad="700", unidad=cls.unidad, producto_variante=var_ch)

        def _oc(sufijo, estatus, cantidad, recibido=None):
            oc = OrdenCompra.objects.create(
                empresa=empresa, sucursal=sucursal, proveedor=cls.proveedor, moneda=cls.moneda, usuario=regular,
                folio=f"OC-{codigo}-{sufijo}", fecha_oc="2026-09-01", fecha_entrega_estimada="2026-11-15",
                estatus=estatus, observaciones=f"Insumo {sufijo}",
            )
            det = OrdenCompraDetalle.objects.create(
                orden_compra=oc, producto=producto, sucursal=sucursal, cantidad=cantidad, piezas=cantidad,
            )
            if recibido:
                recepcion = Recepcion.objects.create(
                    tipo_origen=Recepcion.TipoOrigen.ORDEN_COMPRA, orden_compra=oc, empresa=empresa,
                    sucursal=sucursal, proveedor=cls.proveedor, almacen=almacen_pt, usuario=regular,
                    fecha_recepcion=timezone.now(), folio=f"REC-{codigo}-{sufijo}",
                )
                RecepcionDetalle.objects.create(
                    recepcion=recepcion, orden_compra_detalle=det, producto=producto, cantidad_recibida=recibido,
                )
            return oc

        # Única que debe contar como "pendiente": 40 - 15 = 25.
        oc_parcial = _oc("PARCIAL", OrdenCompra.EstatusOrdenCompra.PARCIALMENTE_RECIBIDA, 40, 15)
        _oc("RECIBIDA", OrdenCompra.EstatusOrdenCompra.RECIBIDA, 40, 40)
        _oc("BORRADOR", OrdenCompra.EstatusOrdenCompra.BORRADOR, 999)
        _oc("CANCELADA", OrdenCompra.EstatusOrdenCompra.CANCELADA, 999)

        return {
            "empresa": empresa, "sucursal": sucursal, "almacen_pt": almacen_pt, "almacen_mp": almacen_mp,
            "producto": producto, "var_ch": var_ch, "var_m": var_m,
            "op_activa": op_activa, "op_completa": op_completa, "op_cancelada": op_cancelada,
            "oc_parcial": oc_parcial, "regular": regular,
        }

    @classmethod
    def setUpTestData(cls):
        cls.color = Color.objects.create(nombre="Negro", codigo="NRS", codigo_hex="#000000")
        cls.talla_ch = Talla.objects.create(nombre="CH-RS")
        cls.talla_m = Talla.objects.create(nombre="M-RS")
        cls.unidad = UnidadMedida.objects.create(clave="PZA-RS", nombre="Pieza")
        cls._catalogos_compartidos()
        cls.a = cls._tenant("acme-rs")
        cls.b = cls._tenant("globex-rs")
        cls.superuser = Usuario.objects.create(username="root-rs", email="root@nowhere-rs.test", is_superuser=True)

    def _client(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def _get(self, user, params=None):
        resp = self._client(user).get(REPORTE_EXISTENCIAS_PRODUCCION_COMPRAS_URL, params or {})
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()["resultados"]

    def _resultado(self, user, producto, params=None):
        for r in self._get(user, params):
            if r["producto_id"] == producto.pk:
                return r
        return None

    # --- disponible / producción --------------------------------------------

    def test_publica_cod_proscai(self):
        # #1688: el catálogo oficial no tiene ``codigo``; se identifica por ``cod_proscai``.
        Producto.objects.filter(pk=self.a["producto"].pk).update(codigo=None, cod_proscai="A00007")
        r = self._resultado(self.a["regular"], self.a["producto"])
        self.assertEqual((r["codigo"], r["cod_proscai"]), (None, "A00007"))

    def test_disponible_agrega_solo_almacenes_de_producto_terminado_por_talla(self):
        r = self._resultado(self.a["regular"], self.a["producto"])
        self.assertIsNotNone(r)
        self.assertEqual(r["disponible_por_talla"], {"CH-RS": "100.0000", "M-RS": "50.0000"})
        self.assertEqual(r["disponible_total"], "150.0000")

    def test_produccion_excluye_ordenes_completadas_y_canceladas(self):
        r = self._resultado(self.a["regular"], self.a["producto"])
        self.assertEqual(r["produccion_por_talla"], {"CH-RS": "20.0000", "M-RS": "10.0000"})
        self.assertEqual(r["produccion_total"], "30.0000")
        folios = {o["folio"] for o in r["ordenes_produccion"]}
        self.assertEqual(folios, {f"OP-acme-rs-PEND"})

    def test_total_por_talla_suma_disponible_mas_produccion(self):
        r = self._resultado(self.a["regular"], self.a["producto"])
        self.assertEqual(r["total_por_talla"], {"CH-RS": "120.0000", "M-RS": "60.0000"})

    def test_ordenes_produccion_incluyen_fecha_entrega_y_comentarios(self):
        r = self._resultado(self.a["regular"], self.a["producto"])
        entry = next(o for o in r["ordenes_produccion"] if o["folio"] == "OP-acme-rs-PEND")
        self.assertEqual(entry["estatus_display"], "Pendiente")
        self.assertEqual(entry["fecha_entrega_estimada"], "2026-11-01")
        self.assertEqual(entry["comentarios"], "Resurtido")

    # --- compras --------------------------------------------------------------

    def test_compras_pendiente_solo_cuenta_lo_no_recibido_de_ordenes_activas(self):
        r = self._resultado(self.a["regular"], self.a["producto"])
        self.assertEqual(r["compras_pendiente_cantidad"], "25.0000")
        folios = {o["folio"] for o in r["ordenes_compra"]}
        self.assertEqual(folios, {"OC-acme-rs-PARCIAL"})

    def test_orden_compra_incluye_fecha_entrega_y_comentarios(self):
        r = self._resultado(self.a["regular"], self.a["producto"])
        entry = next(o for o in r["ordenes_compra"] if o["folio"] == "OC-acme-rs-PARCIAL")
        self.assertEqual(entry["estatus_display"], "Parcialmente recibida")
        self.assertEqual(entry["fecha_entrega_estimada"], "2026-11-15")
        self.assertEqual(entry["comentarios"], "Insumo PARCIAL")

    def test_compras_por_talla_solo_de_renglones_con_variante(self):
        oc = OrdenCompra.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], proveedor=self.proveedor, moneda=self.moneda,
            usuario=self.a["regular"], folio="O-acme-rs-PT", fecha_oc="2026-09-01",
            estatus=OrdenCompra.EstatusOrdenCompra.AUTORIZADA,
        )
        OrdenCompraDetalle.objects.create(
            orden_compra=oc, producto=self.a["producto"], producto_variante=self.a["var_m"],
            sucursal=self.a["sucursal"], cantidad=7, piezas=7,
        )
        r = self._resultado(self.a["regular"], self.a["producto"])
        # 25 del renglón legado sin variante + 7 de la talla M.
        self.assertEqual(r["compras_pendiente_cantidad"], "32.0000")
        self.assertEqual(r["compras_por_talla"], {"M-RS": "7.0000"})
        # El SKU de la variante también encuentra lo que viene en la O.
        r = self._resultado(self.a["regular"], self.a["producto"], {"sku": "acme-rs-M"})
        self.assertEqual(r["compras_por_talla"], {"M-RS": "7.0000"})

    def test_tallas_de_chica_a_grande(self):
        """EC-1080: las llaves ``*_por_talla`` salen en orden canónico, no alfabético:
        letras de chica a grande, desconocidas (``CES``, ``CH-RS``, ``M-RS``) después y
        ``N/A`` (variante sin talla) al final."""
        a = self.a

        def variante(nombre):
            talla = Talla.objects.get_or_create(nombre=nombre)[0] if nombre else None
            return ProductoVariante.objects.create(
                producto=a["producto"], empresa=a["empresa"], color=self.color, talla=talla,
                sku=f"acme-rs-{nombre or 'SIN'}", precio_base="100",
            )

        nuevas = {n: variante(n) for n in ("G", None, "XCH", "CES")}
        for v in nuevas.values():
            Existencia.objects.create(almacen=a["almacen_pt"], producto_variante=v, cantidad="1")
        oc = OrdenCompra.objects.create(
            empresa=a["empresa"], sucursal=a["sucursal"], proveedor=self.proveedor, moneda=self.moneda,
            usuario=a["regular"], folio="O-acme-rs-ORD", fecha_oc="2026-09-01",
            estatus=OrdenCompra.EstatusOrdenCompra.AUTORIZADA,
        )
        for n in ("G", "XCH"):
            OrdenCompraDetalle.objects.create(
                orden_compra=oc, producto=a["producto"], producto_variante=nuevas[n],
                sucursal=a["sucursal"], cantidad=1, piezas=1,
            )
        r = self._resultado(a["regular"], a["producto"])
        esperado = ["XCH", "G", "CES", "CH-RS", "M-RS", "N/A"]
        for campo in ("disponible_por_talla", "produccion_por_talla", "total_por_talla"):
            self.assertEqual(list(r[campo]), esperado, campo)
        self.assertEqual(list(r["compras_por_talla"]), ["XCH", "G"])

    # --- alcance / filtros ------------------------------------------------

    def test_sin_almacenes_en_alcance_devuelve_vacio(self):
        sin_sucursal = Usuario.objects.create(
            username="sinsuc-rs", email="sinsuc@acme-rs.test", empresa=self.a["empresa"],
        )
        self.assertEqual(self._get(sin_sucursal), [])

    def test_filtro_por_producto_id_y_por_sku(self):
        otro_producto = Producto.objects.create(tipo=_tipo_producto(), empresa=self.a["empresa"], nombre="Otro", codigo="OTRRS")
        otra_var = ProductoVariante.objects.create(
            producto=otro_producto, empresa=self.a["empresa"], color=self.color, talla=self.talla_ch,
            sku="OTRO-RS-CH", precio_base="50",
        )
        Existencia.objects.create(almacen=self.a["almacen_pt"], producto_variante=otra_var, cantidad="5")

        resultados = self._get(self.a["regular"], {"producto_id": self.a["producto"].pk})
        self.assertEqual([r["producto_id"] for r in resultados], [self.a["producto"].pk])

        resultados = self._get(self.a["regular"], {"sku": "OTRO-RS"})
        self.assertEqual([r["producto_id"] for r in resultados], [otro_producto.pk])

    def test_aislamiento_multi_tenant_entre_empresas(self):
        self.assertEqual(
            [r["producto_id"] for r in self._get(self.a["regular"])], [self.a["producto"].pk],
        )
        self.assertEqual(
            [r["producto_id"] for r in self._get(self.b["regular"])], [self.b["producto"].pk],
        )

    def test_superusuario_ve_solo_su_empresa_activa(self):
        # #1035 (299e64f): el reporte acota al superusuario a su empresa activa
        # (``empresa_ids_lectura``); sin empresa, nada.
        root_a = Usuario.objects.create(
            username="root-rs-a", email="root-a@acme-rs.test", is_superuser=True, empresa=self.a["empresa"],
        )
        self.assertEqual({r["producto_id"] for r in self._get(root_a)}, {self.a["producto"].pk})
        self.assertEqual(list(self._get(self.superuser)), [])

    def test_almacen_invalido_es_400_con_la_clave_almacen(self):
        # EC-822: antes ``almacen=abc`` se ignoraba y salían todos los almacenes PT.
        valido = self.a["almacen_pt"].pk
        for malo in (
            {"almacen": "abc"}, {"almacen": "0"}, {"almacen": "-1"}, {"almacen_id": "abc"},
            {"almacen": "abc", "almacen_id": valido},
            {"almacen": "1_0"}, {"almacen": "٣"}, {"almacen": "+5"}, {"almacen": "1.0"},
        ):
            resp = self._client(self.a["regular"]).get(REPORTE_EXISTENCIAS_PRODUCCION_COMPRAS_URL, malo)
            self.assertEqual(resp.status_code, 400, malo)
            self.assertEqual(list(resp.json()), ["almacen"], malo)

    def test_almacen_valido_sigue_filtrando(self):
        for params in ({"almacen": self.a["almacen_pt"].pk}, {"almacen": "", "almacen_id": self.a["almacen_pt"].pk}):
            self.assertEqual([r["producto_id"] for r in self._get(self.a["regular"], params)], [self.a["producto"].pk])
        # Ajeno o inexistente: vacío, como antes.
        for almacen in (self.b["almacen_pt"].pk, 999999):
            self.assertEqual(self._get(self.a["regular"], {"almacen": almacen}), [])


class DetallesMovimientoFormalTests(TestCase):
    """``movimientos/formal/{id}/detalles/``: el id que da el reporte por periodo."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="det-for", razon_social="Det SA")
        cls.sucursal = Sucursal.objects.create(
            empresa=cls.empresa, codigo="DET", nombre="Det"
        )
        cls.otra = Empresa.objects.create(codigo="det-otra", razon_social="Otra SA")
        cls.otra_suc = Sucursal.objects.create(
            empresa=cls.otra, codigo="OTR", nombre="Otra"
        )
        cls.user = Usuario.objects.create(
            username="det@x.test", email="det@x.test",
            empresa=cls.empresa, sucursal_default=cls.sucursal,
        )
        cls.user.sucursales.add(cls.sucursal)
        # EC-1038: el detalle pide código de lectura; el usuario sigue sin ser admin.
        permiso, _ = Permiso.objects.get_or_create(clave="R-CONFIGURACION", defaults={"nombre": "R-CONFIGURACION"})
        UsuarioPermiso.objects.create(
            usuario=cls.user, permiso=permiso, tipo=UsuarioPermiso.TIPO_GRANT, empresa=cls.empresa,
        )
        cls.mov = MovimientoInventario.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, usuario=cls.user,
            tipo_movimiento="ENTRADA",
        )
        MovimientoInventarioDetalle.objects.create(
            movimiento_inventario=cls.mov, cantidad=Decimal("3"),
        )
        cls.ajeno = MovimientoInventario.objects.create(
            empresa=cls.otra, sucursal=cls.otra_suc, usuario=cls.user,
            tipo_movimiento="ENTRADA",
        )

    def _get(self, pk):
        client = APIClient()
        client.force_authenticate(user=self.user)
        return client.get(f"{MOVIMIENTOS_URL}formal/{pk}/detalles/")

    def test_devuelve_el_detalle(self):
        resp = self._get(self.mov.pk)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["detalle_count"], 1)
        self.assertEqual(resp.json()["detalle"][0]["cantidad"], "3.00000000")

    def test_movimiento_de_otra_empresa_es_404(self):
        self.assertEqual(self._get(self.ajeno.pk).status_code, 404)

    def test_transferencia_sin_ubicaciones_toma_los_almacenes_de_la_transferencia(self):
        # EC-820: antes salían null; mismas llaves que con ubicaciones.
        origen = Almacen.objects.create(empresa=self.empresa, sucursal=self.sucursal, codigo="DO", nombre="Origen")
        destino = Almacen.objects.create(empresa=self.empresa, sucursal=self.sucursal, codigo="DD", nombre="Destino")
        transferencia = Transferencia.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, almacen_origen=origen, almacen_destino=destino,
            folio="TR-DET", usuario=self.user,
        )
        mov = MovimientoInventario.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, usuario=self.user,
            tipo_movimiento="TRANSFERENCIA", transferencia=transferencia,
        )
        MovimientoInventarioDetalle.objects.create(movimiento_inventario=mov, cantidad=Decimal("2"))
        llaves = set(self._get(self.mov.pk).json()["detalle"][0])
        renglon = self._get(mov.pk).json()["detalle"][0]
        self.assertEqual(set(renglon), llaves)
        self.assertEqual((renglon["almacen_origen_id"], renglon["almacen_destino_id"]), (origen.pk, destino.pk))
        self.assertEqual((renglon["ubicacion_origen_id"], renglon["ubicacion_destino_id"]), (None, None))

    def test_movimiento_sin_ningun_almacen_sigue_en_null(self):
        renglon = self._get(self.mov.pk).json()["detalle"][0]
        self.assertEqual((renglon["almacen_origen_id"], renglon["almacen_destino_id"]), (None, None))

    def _almacen(self, codigo):
        return Almacen.objects.create(empresa=self.empresa, sucursal=self.sucursal, codigo=codigo, nombre=codigo)

    def _mov(self, tipo, detalles=1, **kwargs):
        mov = MovimientoInventario.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, usuario=self.user, tipo_movimiento=tipo, **kwargs,
        )
        detalle = None
        for _ in range(detalles):
            detalle = MovimientoInventarioDetalle.objects.create(movimiento_inventario=mov, cantidad=Decimal("1"))
        return mov, detalle

    def _almacenes(self, mov):
        return [(r["almacen_origen_id"], r["almacen_destino_id"]) for r in self._get(mov.pk).json()["detalle"]]

    def test_mismo_almacen_que_el_reporte_sin_ubicacion(self):
        # EC-820: misma precedencia que reporte-movimientos-periodo.
        alm, otro = self._almacen("DA"), self._almacen("DB")
        salida, d = self._mov("SALIDA")
        MovimientoInventarioDetalle.objects.filter(pk=d.pk).update(almacen=alm)
        self.assertEqual(self._almacenes(salida), [(alm.pk, None)])

        recepcion = Recepcion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, almacen=otro, usuario=self.user,
            folio="REC-DET", fecha_recepcion=timezone.now(),
        )
        entrada, _ = self._mov("ENTRADA", recepcion=recepcion)
        self.assertEqual(self._almacenes(entrada), [(None, otro.pk)])

        ajuste = AjusteInventario.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, almacen=alm, usuario=self.user, motivo="Conteo",
        )
        mov_ajuste, _ = self._mov("AJUSTE", ajuste_inventario=ajuste)
        self.assertEqual(self._almacenes(mov_ajuste), [(alm.pk, alm.pk)])

    def test_la_ubicacion_no_se_sobrescribe(self):
        alm, otro = self._almacen("DC"), self._almacen("DD")
        ubicacion = Ubicacion.objects.create(almacen=alm, pasillo="1")
        salida, d = self._mov("SALIDA")
        MovimientoInventarioDetalle.objects.filter(pk=d.pk).update(almacen=otro, ubicacion_origen=ubicacion)
        self.assertEqual(self._almacenes(salida), [(alm.pk, None)])

    def test_consultas_constantes_por_renglon(self):
        alm = self._almacen("DE")

        def consultas(mov):
            MovimientoInventarioDetalle.objects.filter(movimiento_inventario=mov).update(almacen=alm)
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self._get(mov.pk).status_code, 200)
            return len(ctx.captured_queries)

        self.assertEqual(consultas(self._mov("SALIDA", detalles=1)[0]), consultas(self._mov("SALIDA", detalles=6)[0]))


class AlmacenPermiteEntradaTests(TestCase):
    """EC-607: ``permite_entrada`` se lee en ``/inventarios/almacenes/`` (el selector
    del traslado de picking filtra con ella). Desde #1859 también se edita aquí."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="ec607-alm", razon_social="EC607 Almacenes SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTZ", nombre="Matriz")
        cls.usuario = Usuario.objects.create(
            username="ec607-alm", email="ec607-alm@example.com", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,  # escribir almacenes lo exige
        )
        cls.usuario.sucursales.add(cls.sucursal)
        cls.con_entrada = Almacen.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, codigo="APA", nombre="Apartados", permite_entrada=True
        )
        cls.sin_entrada = Almacen.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, codigo="PT", nombre="Terminado"
        )

    def setUp(self):
        self.api = APIClient()
        self.api.force_authenticate(self.usuario)

    def test_listado_y_detalle_exponen_permite_entrada(self):
        resp = self.api.get("/api/v1/inventarios/almacenes/")
        self.assertEqual(resp.status_code, 200, resp.content)
        filas = resp.json()
        filas = filas.get("results", filas) if isinstance(filas, dict) else filas
        self.assertEqual(
            {f["id_almacen"]: f["permite_entrada"] for f in filas},
            {self.con_entrada.pk: True, self.sin_entrada.pk: False},
        )
        resp = self.api.get(f"/api/v1/inventarios/almacenes/{self.sin_entrada.pk}/")
        self.assertIs(resp.json()["permite_entrada"], False)

    def test_patch_cambia_permite_entrada(self):
        resp = self.api.patch(
            f"/api/v1/inventarios/almacenes/{self.sin_entrada.pk}/",
            {"permite_entrada": True, "nombre": "Terminado 2"},
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertIs(resp.json()["permite_entrada"], True)
        self.sin_entrada.refresh_from_db()
        self.assertEqual((self.sin_entrada.nombre, self.sin_entrada.permite_entrada), ("Terminado 2", True))

    def test_alta_guarda_permite_entrada(self):
        resp = self.api.post(
            "/api/v1/inventarios/almacenes/",
            {"sucursal": self.sucursal.pk, "codigo": "NUEVO", "nombre": "Nuevo", "permite_entrada": True},
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertIs(Almacen.objects.get(pk=resp.json()["id_almacen"]).permite_entrada, True)


class AlmacenConfiguracionEscrituraTests(TestCase):
    """#1859: el alta y la edición de almacenes guardan y devuelven ``tipo_almacen``,
    ``permite_entrada``, ``permite_salida``, ``permite_transferencia`` y
    ``requiere_ubicacion`` (antes DRF los descartaba sin error y el almacén quedaba
    con los valores por omisión), con la misma validación de alcance."""

    URL = "/api/v1/inventarios/almacenes/"
    CONFIG = {
        "tipo_almacen": TipoAlmacen.PRODUCTO_TERMINADO, "permite_entrada": True, "permite_salida": True,
        "permite_transferencia": True, "requiere_ubicacion": True,
    }
    POR_OMISION = {
        "tipo_almacen": TipoAlmacen.MATERIA_PRIMA, "permite_entrada": False, "permite_salida": False,
        "permite_transferencia": False, "requiere_ubicacion": False,
    }

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="alm-1859", razon_social="Almacenes 1859 SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTZ", nombre="Matriz")
        otra = Empresa.objects.create(codigo="alm-1859-otra", razon_social="Otra 1859 SA")
        cls.ajena = Sucursal.objects.create(empresa=otra, codigo="AJE", nombre="Ajena")
        cls.almacen_ajeno = Almacen.objects.create(empresa=otra, sucursal=cls.ajena, codigo="AJE", nombre="Ajeno")
        cls.admin = Usuario.objects.create(
            username="alm-1859", email="alm-1859@x.test", empresa=cls.empresa, sucursal_default=cls.sucursal,
            is_admin_empresa=True,  # escribir almacenes lo exige
        )
        cls.almacen = Almacen.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, codigo="ALM-1", nombre="Uno")

    def setUp(self):
        self.api = APIClient()
        self.api.force_authenticate(self.admin)

    def _config(self, almacen_id):
        return Almacen.objects.filter(pk=almacen_id).values(*self.CONFIG).get()

    def _alta(self, **extra):
        return self.api.post(
            self.URL, {"sucursal": self.sucursal.pk, "codigo": "ALM-2", "nombre": "Dos", **extra}, format="json",
        )

    def test_alta_guarda_y_devuelve_la_configuracion(self):
        resp = self._alta(**self.CONFIG)
        self.assertEqual(resp.status_code, 201, resp.content)
        datos = resp.json()
        self.assertEqual({campo: datos[campo] for campo in self.CONFIG}, self.CONFIG)
        self.assertEqual(self._config(datos["id_almacen"]), self.CONFIG)
        self.assertEqual(datos["empresa"], self.empresa.pk)

    def test_alta_sin_la_configuracion_usa_los_valores_por_omision(self):
        resp = self._alta()
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual({campo: resp.json()[campo] for campo in self.POR_OMISION}, self.POR_OMISION)
        self.assertEqual(self._config(resp.json()["id_almacen"]), self.POR_OMISION)

    def test_patch_y_put_guardan_la_configuracion(self):
        url = f"{self.URL}{self.almacen.pk}/"
        resp = self.api.patch(url, self.CONFIG, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual({campo: resp.json()[campo] for campo in self.CONFIG}, self.CONFIG)
        self.assertEqual(self._config(self.almacen.pk), self.CONFIG)
        # El front edita con PUT.
        resp = self.api.put(
            url, {"sucursal": self.sucursal.pk, "codigo": "ALM-1", "nombre": "Uno", **self.POR_OMISION}, format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual({campo: resp.json()[campo] for campo in self.POR_OMISION}, self.POR_OMISION)
        self.assertEqual(self._config(self.almacen.pk), self.POR_OMISION)

    def test_put_sin_la_configuracion_la_conserva(self):
        # El formulario de hoy manda solo sucursal, código y nombre: no apaga nada.
        Almacen.objects.filter(pk=self.almacen.pk).update(**self.CONFIG)
        resp = self.api.put(
            f"{self.URL}{self.almacen.pk}/",
            {"sucursal": self.sucursal.pk, "codigo": "ALM-1", "nombre": "Uno bis"}, format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self._config(self.almacen.pk), self.CONFIG)

    def test_valor_invalido_es_400_sin_escribir(self):
        # EMBARQUE no es un tipo: el almacén de embarque se reconoce por su nombre (#1842).
        resp = self._alta(**{**self.CONFIG, "tipo_almacen": "EMBARQUE"})
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"tipo_almacen": ['"EMBARQUE" no es una elección válida.']})
        self.assertFalse(Almacen.objects.filter(codigo="ALM-2").exists())
        resp = self.api.patch(
            f"{self.URL}{self.almacen.pk}/", {"tipo_almacen": "PT", "permite_salida": "quizá"}, format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"permite_salida": ["Debe ser un booleano válido."]})
        self.assertEqual(self._config(self.almacen.pk), self.POR_OMISION)

    def test_almacen_embarque_desde_configuracion(self):
        """#1842: el WMS reconoce el almacén de embarque por su nombre, ``ACTIVO`` y con
        ``permite_entrada``; ya se puede dejar así desde este alta."""
        from wms.services.picking_pipeline.catalogs import almacenes_por_destino_de_sucursales

        # Sin ``permite_salida``: ventas toma existencias de todo almacén ACTIVO con ese
        # flag, y EMBARQUE guarda lo ya surtido.
        resp = self.api.post(self.URL, {
            "sucursal": self.sucursal.pk, "codigo": "EMB", "nombre": "EMBARQUE",
            "tipo_almacen": "PT", "permite_entrada": True,
        }, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        por_destino = almacenes_por_destino_de_sucursales(self.empresa.pk, {self.sucursal.pk})[self.sucursal.pk]
        self.assertEqual(por_destino["EMBARQUE"].pk, resp.json()["id_almacen"])

    def test_alcance_igual_con_la_configuracion(self):
        resp = self.api.post(
            self.URL, {"sucursal": self.ajena.pk, "codigo": "X-1859", "nombre": "X", **self.CONFIG}, format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"empresa": ["No tiene acceso a esta empresa"]})
        self.assertFalse(Almacen.objects.filter(codigo="X-1859").exists())
        resp = self.api.patch(f"{self.URL}{self.almacen_ajeno.pk}/", self.CONFIG, format="json")
        self.assertEqual(resp.status_code, 404, resp.content)
        self.assertEqual(self._config(self.almacen_ajeno.pk), self.POR_OMISION)

    def test_listado_con_la_configuracion_no_crece_en_consultas(self):
        def consultas():
            with CaptureQueriesContext(connection) as ctx:
                resp = self.api.get(self.URL)
            self.assertEqual(resp.status_code, 200, resp.content)
            for fila in resp.json():
                self.assertLessEqual(set(self.CONFIG), set(fila))
            return len(resp.json()), len(ctx.captured_queries)

        filas, pocas = consultas()
        Almacen.objects.bulk_create([
            Almacen(empresa=self.empresa, sucursal=self.sucursal, codigo=f"BULK-{i}", nombre=f"Bulk {i}", **self.CONFIG)
            for i in range(20)
        ])
        self.assertEqual(consultas(), (filas + 20, pocas))


class AlmacenUbicacionEscrituraAlcanceTests(TestCase):
    """#1702/#1706: alta y edición de almacenes y ubicaciones con la regla de su lectura.
    El admin de empresa escribe en todas las sucursales de su empresa activa aunque solo
    tenga ``sucursal_default`` (antes se revisaba solo el M2M); otra empresa, nunca."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="esc-1702", razon_social="Esc SA")
        cls.s1 = Sucursal.objects.create(empresa=cls.empresa, codigo="E1", nombre="Uno")
        cls.s2 = Sucursal.objects.create(empresa=cls.empresa, codigo="E2", nombre="Dos")
        otra = Empresa.objects.create(codigo="esc-otra", razon_social="Otra SA")
        cls.ajena = Sucursal.objects.create(empresa=otra, codigo="EO", nombre="Ajena")
        cls.almacen_ajeno = Almacen.objects.create(empresa=otra, sucursal=cls.ajena, codigo="EOA", nombre="Ajeno")
        cls.admin = Usuario.objects.create(
            username="esc-admin", email="esc-admin@x.test", empresa=cls.empresa, sucursal_default=cls.s1,
            is_admin_empresa=True,
        )

    def setUp(self):
        self.api = APIClient()
        self.api.force_authenticate(self.admin)

    def test_admin_con_solo_sucursal_default_crea_y_edita(self):
        for sucursal in (self.s1, self.s2):
            with self.subTest(sucursal.codigo):
                resp = self.api.post(
                    "/api/v1/inventarios/almacenes/",
                    {"sucursal": sucursal.pk, "codigo": f"A-{sucursal.codigo}", "nombre": "Nuevo"}, format="json",
                )
                self.assertEqual(resp.status_code, 201, resp.content)
                almacen_id = resp.json()["id_almacen"]
                resp = self.api.patch(f"/api/v1/inventarios/almacenes/{almacen_id}/", {"nombre": "Otro"}, format="json")
                self.assertEqual(resp.status_code, 200, resp.content)
                resp = self.api.post("/api/v1/inventarios/ubicaciones/", {"almacen": almacen_id, "pasillo": "1"}, format="json")
                self.assertEqual(resp.status_code, 201, resp.content)
                resp = self.api.patch(
                    f"/api/v1/inventarios/ubicaciones/{resp.json()['id_ubicacion']}/", {"rack": "02"}, format="json",
                )
                self.assertEqual(resp.status_code, 200, resp.content)

    def test_otra_empresa_sigue_rechazada(self):
        resp = self.api.post(
            "/api/v1/inventarios/almacenes/", {"sucursal": self.ajena.pk, "codigo": "X", "nombre": "X"}, format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.content)
        resp = self.api.post(
            "/api/v1/inventarios/ubicaciones/", {"almacen": self.almacen_ajeno.pk, "pasillo": "1"}, format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertFalse(Almacen.objects.filter(codigo="X").exists())
        self.assertFalse(Ubicacion.objects.filter(almacen=self.almacen_ajeno).exists())


class AuxiliarMovimientosTests(TestCase):
    """``GET movimientos/auxiliar/``: kardex de una variante."""

    URL = f"{MOVIMIENTOS_URL}auxiliar/"

    @classmethod
    def setUpTestData(cls):
        color = Color.objects.create(nombre="Negro", codigo="NEG", codigo_hex="#000000")
        cls.empresa = Empresa.objects.create(codigo="acme-aux", razon_social="acme SA")
        sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="AUX", nombre="aux")
        cls.alm1 = Almacen.objects.create(empresa=cls.empresa, sucursal=sucursal, codigo="A1", nombre="Uno")
        cls.alm2 = Almacen.objects.create(empresa=cls.empresa, sucursal=sucursal, codigo="A2", nombre="Dos")
        cls.ub1 = Ubicacion.objects.create(almacen=cls.alm1, pasillo="1")
        cls.ub2 = Ubicacion.objects.create(almacen=cls.alm2, pasillo="1")
        producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Camisa azul")
        cls.variante = ProductoVariante.objects.create(
            producto=producto, empresa=cls.empresa, color=color, sku="CAM-01", precio_base="1",
        )
        ProductoVariante.objects.create(
            producto=producto, empresa=cls.empresa, color=color, sku="CAM-02", precio_base="1",
        )
        cls.user = Usuario.objects.create(
            username="u@aux.test", email="u@aux.test", empresa=cls.empresa, is_admin_empresa=True,
            sucursal_default=sucursal,
        )
        cls.otra_sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="AUX2", nombre="aux 2")
        cls.alm3 = Almacen.objects.create(empresa=cls.empresa, sucursal=cls.otra_sucursal, codigo="A3", nombre="Tres")
        otra = Empresa.objects.create(codigo="globex-aux", razon_social="globex SA")
        cls.ajena = ProductoVariante.objects.create(
            producto=Producto.objects.create(tipo=_tipo_producto(), empresa=otra, nombre="Camisa ajena"),
            empresa=otra, color=color, sku="CAM-99", precio_base="1",
        )

        def mov(tipo, origen=None, destino=None, cantidad="0", costo="0", **extra):
            m = MovimientoInventario.objects.create(
                empresa=cls.empresa, sucursal=sucursal, tipo_movimiento=tipo, usuario=cls.user, **extra,
            )
            MovimientoInventarioDetalle.objects.create(
                movimiento_inventario=m, producto=producto, producto_variante=cls.variante,
                ubicacion_origen=origen, ubicacion_destino=destino, cantidad=cantidad, costo_unitario=costo,
            )

        mov("ENTRADA", destino=cls.ub1, cantidad="10", costo="5")
        mov("SALIDA", origen=cls.ub1, cantidad="3")
        mov("TRANSFERENCIA", origen=cls.ub1, destino=cls.ub2, cantidad="2")
        mov("AJUSTE", origen=cls.ub2, destino=cls.ub2, cantidad="5")  # cantidad final, no diferencia
        # Transferencia sin ubicaciones (picking) hacia un almacén de otra
        # sucursal: los almacenes salen de la transferencia (#801).
        transferencia = Transferencia.objects.create(
            empresa=cls.empresa, sucursal=sucursal, almacen_origen=cls.alm1, almacen_destino=cls.alm3,
            folio="TR-AUX", usuario=cls.user,
        )
        mov("TRANSFERENCIA", cantidad="1", transferencia=transferencia)
        Existencia.objects.create(producto=producto, producto_variante=cls.variante, almacen=cls.alm1, ubicacion=cls.ub1, cantidad="4")
        Existencia.objects.create(producto=producto, producto_variante=cls.variante, almacen=cls.alm2, ubicacion=cls.ub2, cantidad="5")
        Existencia.objects.create(producto=producto, producto_variante=cls.variante, almacen=cls.alm3, cantidad="1")

    def _get(self, user=None, **params):
        client = APIClient()
        client.force_authenticate(user=user or self.user)
        return client.get(self.URL, params)

    def test_busqueda_con_varias_coincidencias_regresa_opciones(self):
        data = self._get(q="camisa").json()
        self.assertIsNone(data["variante"])
        self.assertEqual({o["sku"] for o in data["opciones"]}, {"CAM-01", "CAM-02"})

    def test_sku_exacto_regresa_kardex(self):
        data = self._get(q="cam-01").json()
        self.assertEqual(data["variante"]["sku"], "CAM-01")
        filas = data["results"]
        self.assertEqual(
            [(f["tm"], f["almacen_codigo"], f["entradas"], f["salidas"], f["saldo"]) for f in filas],
            [
                ("ENTRADA", "A1", "10.0000", "0.0000", "10.0000"),
                ("SALIDA", "A1", "0.0000", "3.0000", "7.0000"),
                ("TRANSFERENCIA", "A1", "0.0000", "2.0000", "5.0000"),
                ("TRANSFERENCIA", "A2", "2.0000", "0.0000", "7.0000"),
                ("AJUSTE", "A2", "3.0000", "0.0000", "10.0000"),
                # La entrada a A3 es de otra sucursal: no se ve (#800).
                ("TRANSFERENCIA", "A1", "0.0000", "1.0000", "9.0000"),
            ],
        )
        self.assertEqual(filas[0]["costo_promedio"], "5.00")
        self.assertEqual(data["resumen"]["saldo_final"], data["resumen"]["existencia_actual"])

    def test_devolucion_a_proveedor_no_mueve_saldos(self):
        """#1709: la devolución a proveedor aplicada (SALIDA) y cancelada (ENTRADA) no cambia
        la existencia (``cantidad_antes == cantidad_despues``): sale en su almacén sin mover saldos."""
        sucursal = self.alm1.sucursal
        recepcion = Recepcion.objects.create(
            empresa=self.empresa, sucursal=sucursal, almacen=self.alm1, usuario=self.user,
            folio="REC-1709", fecha_recepcion=timezone.now(),
        )
        antes = self._get(producto_variante=self.variante.pk).json()
        for tipo in ("SALIDA", "ENTRADA"):
            m = MovimientoInventario.objects.create(
                empresa=self.empresa, sucursal=sucursal, tipo_movimiento=tipo, usuario=self.user, recepcion=recepcion,
            )
            MovimientoInventarioDetalle.objects.create(
                movimiento_inventario=m, producto=self.variante.producto, producto_variante=self.variante,
                cantidad="4", costo_unitario="0", cantidad_antes="9", cantidad_despues="9",
            )
        data = self._get(producto_variante=self.variante.pk).json()
        saldo = antes["results"][-1]["saldo"]
        self.assertEqual(
            [(f["tm"], f["almacen_codigo"], f["entradas"], f["salidas"], f["efecto"], f["saldo"]) for f in data["results"][-2:]],
            [("SALIDA", "A1", "0.0000", "0.0000", "SIN_CAMBIO", saldo), ("ENTRADA", "A1", "0.0000", "0.0000", "SIN_CAMBIO", saldo)],
        )
        self.assertEqual(data["resumen"]["total_registros"], antes["resumen"]["total_registros"] + 2)
        data["resumen"].pop("total_registros"), antes["resumen"].pop("total_registros")
        self.assertEqual(data["resumen"], antes["resumen"])
        por_almacen = self._get(producto_variante=self.variante.pk, almacen=self.alm1.pk).json()["resumen"]
        self.assertEqual(por_almacen["saldo_final"], por_almacen["existencia_actual"])

    def test_filtro_por_almacen(self):
        filas = self._get(producto_variante=self.variante.pk, almacen=self.alm2.pk).json()["results"]
        self.assertEqual([f["saldo"] for f in filas], ["2.0000", "5.0000"])

    def test_variante_de_otra_empresa(self):
        self.assertEqual(self._get(producto_variante=self.ajena.pk).status_code, 404)
        self.assertEqual(self._get(q="CAM-99").json()["opciones"], [])

    def test_transferencia_sin_ubicaciones_usa_almacenes_de_la_transferencia(self):
        superuser = Usuario.objects.create(
            username="su@aux.test", email="su@aux.test", is_superuser=True, empresa=self.empresa)
        filas = self._get(user=superuser, producto_variante=self.variante.pk).json()["results"]
        self.assertEqual(
            [(f["almacen_codigo"], f["efecto"]) for f in filas if f["folio_referencia"] == "TR-AUX"],
            [("A1", "SALIDA"), ("A3", "ENTRADA")],
        )

    def test_almacen_de_otra_sucursal_no_regresa_datos(self):
        data = self._get(producto_variante=self.variante.pk, almacen=self.alm3.pk).json()
        self.assertEqual(data["results"], [])
        self.assertEqual(data["resumen"]["existencia_actual"], "0.0000")

    def test_id_no_numerico_es_400(self):
        self.assertIn("almacen", self._get(producto_variante=self.variante.pk, almacen="A1").json())
        self.assertIn("producto_variante", self._get(producto_variante="CAM-01").json())

    def test_limite_recorta_a_los_mas_recientes(self):
        # #807: el saldo sale de toda la historia; la respuesta, solo los últimos N.
        completo = self._get(producto_variante=self.variante.pk).json()
        data = self._get(producto_variante=self.variante.pk, limite=2).json()
        self.assertTrue(data["results_truncado"])
        self.assertEqual(data["results"], completo["results"][-2:])
        self.assertFalse(completo["results_truncado"])

    def test_documento_factura_antes_que_pedido(self):
        # #804: el movimiento de una factura lleva su folio, no el del pedido.
        m = {k: None for k in (
            "movimiento_inventario__recepcion_id", "movimiento_inventario__transferencia_id",
            "movimiento_inventario__op_id", "movimiento_inventario__ajuste_inventario_id",
            # Devolución a proveedor (#1866), anotada con ``origen.nombres_valores()``.
            "o_devprov_id", "o_devprov_folio", "o_devprov_cancelada_id", "o_devprov_cancelada_folio",
        )}
        m.update({
            "movimiento_inventario__factura_id": 1, "movimiento_inventario__factura__folio": "F-1",
            "movimiento_inventario__pedido_id": 2, "movimiento_inventario__pedido__folio": "P-2",
        })
        self.assertEqual(auxiliar_mod._documento(m), ("FACTURA", "F-1"))

    def test_id_cero_es_400(self):
        # #815: ``almacen=0`` quitaba el filtro y ``producto_variante=0`` caía a ``q``.
        resp = self._get(producto_variante=self.variante.pk, almacen=0)
        self.assertEqual(resp.status_code, 400)
        self.assertIn("almacen", resp.json())
        resp = self._get(producto_variante=0, q="camisa")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("producto_variante", resp.json())

    def test_formatos_que_int_aceptaba_son_400_con_las_mismas_claves(self):
        # EC-829: ``1_0`` (10), ``٣`` (3) y ``+5`` llegaban como otro id. El front
        # (MovementLedgerView) lee las claves ``almacen`` y ``producto_variante``.
        for valor in ("1_0", "٣", "+5", " 5"):
            with self.subTest(valor=valor):
                resp = self._get(producto_variante=self.variante.pk, almacen=valor)
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(set(resp.json()), {"almacen"})
                resp = self._get(producto_variante=valor)
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(set(resp.json()), {"producto_variante"})
                resp = self._get(producto_variante=self.variante.pk, limite=valor)
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(set(resp.json()), {"limite"})

    def test_limite_invalido_es_400_aunque_q_no_resuelva_una_variante(self):
        # EC-829: ``limite`` se validaba solo con la variante resuelta.
        for params in ({"q": "camisa"}, {"q": "no-existe-ec829"}, {"producto_variante": 999999999}):
            with self.subTest(params=params):
                resp = self._get(**params, limite="1_0")
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(resp.json(), {"limite": ["Debe ser un entero válido."]})

    def test_limite_cero_o_negativo_es_400_sin_hablar_de_ids(self):
        for valor in ("0", "-1"):
            with self.subTest(valor=valor):
                resp = self._get(producto_variante=self.variante.pk, limite=valor)
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(resp.json(), {"limite": ["Debe ser un entero mayor a 0."]})

    def test_fecha_que_no_existe_es_400_no_500(self):
        # EC-822: ``parse_fechas`` (compartida con los reportes por periodo)
        # dejaba escapar el ``ValueError`` de ``parse_date``.
        for fechas, clave in (
            ({"fecha_inicio": "2026-02-30", "fecha_final": "2026-03-31"}, "fecha_inicio"),
            ({"fecha_inicio": "2026-01-01", "fecha_final": "2026-04-31"}, "fecha_final"),
        ):
            resp = self._get(producto_variante=self.variante.pk, **fechas)
            self.assertEqual(resp.status_code, 400, fechas)
            self.assertEqual(
                resp.json(), {clave: [f"{clave} no es una fecha válida: ese día no existe."]}, fechas,
            )

    def test_renglon_sin_ubicacion_usa_el_almacen_del_detalle(self):
        # #803: movimiento por pedido sobre una existencia sin ubicación.
        m = MovimientoInventario.objects.create(
            empresa=self.empresa, sucursal=self.alm2.sucursal, tipo_movimiento="SALIDA", usuario=self.user,
        )
        MovimientoInventarioDetalle.objects.create(
            movimiento_inventario=m, producto=self.variante.producto, producto_variante=self.variante,
            almacen=self.alm2, cantidad="1",
        )
        filas = self._get(producto_variante=self.variante.pk, almacen=self.alm2.pk).json()["results"]
        self.assertEqual((filas[-1]["almacen_id"], filas[-1]["salidas"]), (self.alm2.pk, "1.0000"))

    def test_opciones_recortadas_avisan_hay_mas(self):
        with mock.patch.object(auxiliar_mod, "LIMITE_OPCIONES", 1):
            data = self._get(q="camisa").json()
        self.assertEqual((len(data["opciones"]), data["hay_mas"]), (1, True))

    def test_ajuste_usa_la_diferencia_de_la_auditoria(self):
        # El saldo corrido de ub1 es 5, pero la existencia era 4 (stock sin
        # movimiento): la auditoría manda (#802).
        ajuste = AjusteInventario.objects.create(
            empresa=self.empresa, sucursal=self.alm1.sucursal, almacen=self.alm1, usuario=self.user, motivo="Conteo",
        )
        m = MovimientoInventario.objects.create(
            empresa=self.empresa, sucursal=self.alm1.sucursal, tipo_movimiento="AJUSTE",
            usuario=self.user, ajuste_inventario=ajuste,
        )
        MovimientoInventarioDetalle.objects.create(
            movimiento_inventario=m, producto_variante=self.variante,
            ubicacion_origen=self.ub1, ubicacion_destino=self.ub1, cantidad="0",
        )
        AuditoriaEvento.objects.create(
            empresa=self.empresa, usuario=self.user, modulo="inventarios", accion="AJUSTE",
            tabla="existencias", id_registro=str(self.alm1.pk),
            despues_json={"ajuste_id": ajuste.pk, "items": [
                {"producto_variante_id": self.variante.pk, "ubicacion_id": self.ub1.pk, "delta": "-4.0000"},
            ]},
        )
        fila = self._get(producto_variante=self.variante.pk).json()["results"][-1]
        self.assertEqual((fila["tm"], fila["salidas"]), ("AJUSTE", "4.0000"))

POR_ALMACEN_URL = f"{EXISTENCIAS_URL}por-almacen/"
POR_ALMACEN_RESUMEN_URL = f"{POR_ALMACEN_URL}resumen/"


class ExistenciasPorAlmacenTests(TestCase):
    """``GET existencias/por-almacen/`` y ``por-almacen/resumen/`` (EC-774):
    la pantalla de stock paginada en servidor. Replica lo que el front hace
    hoy en memoria (``StockView``/``StockColumns``/``StockFilter``).

    Almacén principal con ``max_stock`` = 100 y un renglón en cada borde de
    estado (> 80 % full, > 40 % ok, > 15 % low, resto critical).
    """

    @classmethod
    def setUpTestData(cls):
        negro = Color.objects.create(nombre="Negro EC774", codigo="N74", codigo_hex="#000000")
        rojo = Color.objects.create(nombre="Rojo EC774", codigo="R74", codigo_hex="#ff0000")
        pt = _tipo_producto()
        mp = TipoProducto.objects.get_or_create(codigo="MP", defaults={"nombre": "Materia prima"})[0]

        cls.empresa = Empresa.objects.create(codigo="ec774-a", razon_social="ec774 A SA")
        sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="E7A", nombre="ec774 a")
        cls.alm = Almacen.objects.create(empresa=cls.empresa, sucursal=sucursal, codigo="E7-1", nombre="Alm EC774")
        cls.alm_otro = Almacen.objects.create(empresa=cls.empresa, sucursal=sucursal, codigo="E7-2", nombre="Otro EC774")
        cls.alm_ceros = Almacen.objects.create(empresa=cls.empresa, sucursal=sucursal, codigo="E7-3", nombre="Ceros EC774")
        cls.u1 = Ubicacion.objects.create(almacen=cls.alm, pasillo="A", rack="1", nivel="2", posicion="3")
        cls.u2 = Ubicacion.objects.create(almacen=cls.alm, pasillo="B", rack="1", nivel="1", posicion="1")
        # Ubicación de OTRO almacén: el nombre completo lleva el almacén de la ubicación.
        cls.u_otro = Ubicacion.objects.create(almacen=cls.alm_otro, pasillo="Z", rack="9", nivel="9", posicion="9")

        playera = Producto.objects.create(tipo=pt, empresa=cls.empresa, nombre="Playera azul")
        chamarra = Producto.objects.create(tipo=mp, empresa=cls.empresa, nombre="Chamarra")
        tela = Producto.objects.create(tipo=pt, empresa=cls.empresa, nombre="Tela sin variante")
        v_playera = ProductoVariante.objects.create(
            producto=playera, empresa=cls.empresa, color=negro, sku="ZZEC774-PLA-01", precio_base="1",
        )
        v_chamarra = ProductoVariante.objects.create(
            producto=chamarra, empresa=cls.empresa, color=rojo, sku="ZZEC774-CHA-01", precio_base="1",
        )
        muestra = VarianteProductoProduccion.objects.create(
            empresa=cls.empresa, nombre="Muestra bordada", sku="ZZEC774-MUE-01", color=rojo,
        )

        def ex(stock, ubicacion=None, almacen=None, **fuente):
            return Existencia.objects.create(
                almacen=almacen or cls.alm, ubicacion=ubicacion, stock=stock, cantidad=f"{stock}.5", **fuente,
            )

        cls.e = {
            "full100": ex(100, cls.u1, producto=playera, producto_variante=v_playera),
            "ok80": ex(80, cls.u2, producto_variante=v_chamarra),        # 80 % exacto → ok
            "full81": ex(81, cls.u1, producto=tela),                     # sin variante: sku/color null
            "low40": ex(40, cls.u2, variante_produccion=muestra),        # 40 % exacto → low
            "ok41": ex(41, cls.u1, producto=playera, producto_variante=v_playera),
            "crit15": ex(15, cls.u2, producto_variante=v_chamarra),      # 15 % exacto → critical
            "low16": ex(16, cls.u1, variante_produccion=muestra),
            "crit0": ex(0, None, producto=playera, producto_variante=v_playera),
            "otra_ubic5": ex(5, cls.u_otro, producto_variante=v_chamarra),
        }
        # Otro almacén del mismo tenant: su stock no cuenta para el máximo.
        ex(1000, almacen=cls.alm_otro, producto=tela)
        cls.ceros = [ex(0, almacen=cls.alm_ceros, producto=tela), ex(0, almacen=cls.alm_ceros, producto=playera)]

        mx = timezone.get_default_timezone()
        fechas = {
            "full100": datetime(2026, 10, 15, 12, 0, tzinfo=mx),
            # 1-nov 05:00 UTC = 31-oct 23:00 en México: cuenta para octubre.
            "ok80": datetime(2026, 11, 1, 5, 0, tzinfo=dt_timezone.utc),
            "full81": datetime(2026, 11, 2, 9, 0, tzinfo=mx),
            "low40": datetime(2026, 9, 1, 0, 30, tzinfo=mx),
        }
        for clave, fecha in fechas.items():
            Existencia.objects.filter(pk=cls.e[clave].pk).update(fecha_actualizacion=fecha)
        # El resto queda sin fecha (``auto_now`` la llenó al crear): se limpia.
        Existencia.objects.filter(almacen=cls.alm).exclude(
            pk__in=[cls.e[c].pk for c in fechas]
        ).update(fecha_actualizacion=None)

        cls.user = Usuario.objects.create(username="u@ec774.test", email="u@ec774.test", empresa=cls.empresa)
        cls.user.sucursales.add(sucursal)

        otra = Empresa.objects.create(codigo="ec774-b", razon_social="ec774 B SA")
        suc_b = Sucursal.objects.create(empresa=otra, codigo="E7B", nombre="ec774 b")
        cls.alm_b = Almacen.objects.create(empresa=otra, sucursal=suc_b, codigo="E7B-1", nombre="Alm B EC774")
        prod_b = Producto.objects.create(tipo=pt, empresa=otra, nombre="Producto B")
        cls.e_b = Existencia.objects.create(almacen=cls.alm_b, producto=prod_b, stock=7, cantidad="7")
        cls.superuser = Usuario.objects.create(
            username="root-ec774", email="root@ec774.test", is_superuser=True, empresa=cls.empresa)

    def _get(self, params, user=None, url=POR_ALMACEN_URL):
        client = APIClient()
        client.force_authenticate(user=user or self.user)
        return client.get(url, params)

    def _ids(self, **params):
        resp = self._get({"almacen_id": self.alm.pk, **params})
        self.assertEqual(resp.status_code, 200, resp.content)
        return [fila["id"] for fila in resp.json()]

    def _set(self, *claves):
        return sorted(self.e[c].pk for c in claves)

    # --- almacen_id y alcance ---------------------------------------------------

    def test_almacen_id_obligatorio_y_entero_positivo(self):
        for url in (POR_ALMACEN_URL, POR_ALMACEN_RESUMEN_URL):
            for params in (
                {}, {"almacen_id": ""}, {"almacen_id": "x"}, {"almacen_id": "0"}, {"almacen_id": "-3"},
                {"almacen_id": "1_0"}, {"almacen_id": "٣"},  # EC-829
            ):
                resp = self._get(params, url=url)
                self.assertEqual(resp.status_code, 400, (url, params))
                self.assertIn("almacen_id", resp.json())

    def test_almacen_de_otra_empresa_da_vacio(self):
        params = {"almacen_id": self.alm_b.pk}
        self.assertEqual(self._get(params).json(), [])
        self.assertEqual(self._get({**params, "limit": 5}).json()["count"], 0)
        resumen = self._get(params, url=POR_ALMACEN_RESUMEN_URL).json()
        self.assertEqual(resumen["max_stock"], 0)
        self.assertEqual(
            resumen["kpis"],
            {"total_registros": 0, "skus_en_existencia": 0, "requiere_stock": 0, "total_stock": 0},
        )
        self.assertEqual(resumen["opciones"], {"nombre": [], "tipo": [], "color": [], "ubicacion": [], "mes": []})

    def test_almacen_inexistente_da_vacio(self):
        self.assertEqual(self._get({"almacen_id": 999999999}).json(), [])

    def test_superusuario_consulta_solo_almacenes_de_su_empresa(self):
        propio = self._get({"almacen_id": self.alm.pk}, user=self.superuser).json()
        self.assertTrue(propio)
        self.assertEqual(self._get({"almacen_id": self.alm_b.pk}, user=self.superuser).json(), [])
        resumen = self._get({"almacen_id": self.alm_b.pk}, user=self.superuser, url=POR_ALMACEN_RESUMEN_URL).json()
        self.assertEqual(resumen["kpis"]["total_registros"], 0)

    def test_solo_get(self):
        client = APIClient()
        client.force_authenticate(user=self.superuser)
        for url in (POR_ALMACEN_URL, POR_ALMACEN_RESUMEN_URL):
            self.assertEqual(client.post(f"{url}?almacen_id={self.alm.pk}", {}).status_code, 405)

    # --- paginación y forma -----------------------------------------------------

    def test_sin_limit_lista_completa_y_con_limit_sobre_drf(self):
        self.assertEqual(sorted(self._ids()), sorted(e.pk for e in self.e.values()))
        data = self._get({"almacen_id": self.alm.pk, "limit": 4, "offset": 4}).json()
        self.assertEqual(set(data), {"count", "next", "previous", "results"})
        self.assertEqual(data["count"], 9)
        self.assertEqual(len(data["results"]), 4)
        self.assertIsNotNone(data["next"])
        self.assertIsNotNone(data["previous"])

    def test_limit_se_topa_en_500(self):
        """``PaginacionOpcionalLimitOffset.max_limit``: con más de 500 filas,
        ``limit=9999`` trae una página de 500, no el almacén entero."""
        tela = Producto.objects.get(empresa=self.empresa, nombre="Tela sin variante")
        Existencia.objects.bulk_create(
            Existencia(almacen=self.alm_ceros, producto=tela, stock=1, cantidad="1") for _ in range(510)
        )
        data = self._get({"almacen_id": self.alm_ceros.pk, "limit": 9999}).json()
        self.assertEqual(data["count"], 512)
        self.assertEqual(len(data["results"]), 500)
        self.assertIsNotNone(data["next"])

    def test_forma_del_renglon(self):
        filas = {f["id"]: f for f in self._get({"almacen_id": self.alm.pk}).json()}
        self.assertEqual(
            filas[self.e["full100"].pk],
            {
                "id": self.e["full100"].pk,
                "producto_info": {"nombre": "Playera azul", "sku": "ZZEC774-PLA-01", "tipo": "PT", "color": "Negro EC774"},
                "ubicacion_info": {"id_ubicacion": self.u1.pk, "nombre_completo": "Alm EC774 - A-1-2-3"},
                "stock": 100,
                "cantidad": "100.5000",
                "fecha_actualizacion": "2026-10-15T12:00:00-06:00",
                "estado": "full",
            },
        )
        # Solo variante: el producto sale de la variante.
        self.assertEqual(
            filas[self.e["ok80"].pk]["producto_info"],
            {"nombre": "Chamarra", "sku": "ZZEC774-CHA-01", "tipo": "MP", "color": "Rojo EC774"},
        )
        # Producto sin variante: sin SKU ni color, como ``ExistenciaSerializer``.
        self.assertEqual(
            filas[self.e["full81"].pk]["producto_info"],
            {"nombre": "Tela sin variante", "sku": None, "tipo": "PT", "color": None},
        )
        # SKU de muestra: sin tipo.
        self.assertEqual(
            filas[self.e["low40"].pk]["producto_info"],
            {"nombre": "Muestra bordada", "sku": "ZZEC774-MUE-01", "tipo": None, "color": "Rojo EC774"},
        )
        self.assertIsNone(filas[self.e["crit0"].pk]["ubicacion_info"])
        self.assertIsNone(filas[self.e["crit0"].pk]["fecha_actualizacion"])
        self.assertEqual(
            filas[self.e["otra_ubic5"].pk]["ubicacion_info"]["nombre_completo"], "Otro EC774 - Z-9-9-9",
        )

    def test_coincide_con_el_listado_clasico(self):
        """Mismos valores que ``GET existencias/?limit=all`` para cada campo que lee la pantalla."""
        client = APIClient()
        client.force_authenticate(user=self.user)
        viejo = {
            f["id"]: f for f in client.get(EXISTENCIAS_URL, {"almacen_id": self.alm.pk, "limit": "all"}).json()
        }
        for fila in self._get({"almacen_id": self.alm.pk}).json():
            o = viejo[fila["id"]]
            self.assertEqual(
                fila["producto_info"], {k: o["producto_info"][k] for k in ("nombre", "sku", "tipo", "color")},
            )
            self.assertEqual(
                fila["ubicacion_info"] and fila["ubicacion_info"]["nombre_completo"],
                o["ubicacion_info"] and o["ubicacion_info"]["nombre_completo"],
            )
            for campo in ("stock", "cantidad", "fecha_actualizacion"):
                self.assertEqual(fila[campo], o[campo], campo)

    # --- búsqueda -----------------------------------------------------------------

    def test_busqueda_por_nombre_y_sku_de_las_tres_fuentes(self):
        casos = {
            "PLAYERA": ("full100", "ok41", "crit0"),        # nombre del producto de la fila
            "chamar": ("ok80", "crit15", "otra_ubic5"),     # nombre del producto de la variante
            "sin variante": ("full81",),                    # producto sin variante
            "bordada": ("low40", "low16"),                  # nombre de la muestra
            "zzec774-pla": ("full100", "ok41", "crit0"),    # SKU de variante
            "MUE-01": ("low40", "low16"),                   # SKU de muestra
        }
        for texto, esperadas in casos.items():
            self.assertEqual(sorted(self._ids(search=texto)), self._set(*esperadas), texto)
        # Ni color ni ubicación entran a la búsqueda.
        self.assertEqual(self._ids(search="Negro EC774"), [])

    # --- filtros ------------------------------------------------------------------

    def test_filtros_exactos_de_nombre_tipo_y_color(self):
        self.assertEqual(sorted(self._ids(nombre="Playera azul")), self._set("full100", "ok41", "crit0"))
        self.assertEqual(self._ids(nombre="playera azul"), [])  # exacto, como ``exactFilter``
        self.assertEqual(sorted(self._ids(nombre="Muestra bordada")), self._set("low40", "low16"))
        self.assertEqual(sorted(self._ids(tipo="MP")), self._set("ok80", "crit15", "otra_ubic5"))
        self.assertEqual(
            sorted(self._ids(color="Rojo EC774")), self._set("ok80", "crit15", "otra_ubic5", "low40", "low16"),
        )

    def test_filtro_de_ubicacion(self):
        self.assertEqual(sorted(self._ids(ubicacion=self.u2.pk)), self._set("ok80", "low40", "crit15"))
        for invalido in ("x", "0", "1_0", "٣"):  # EC-829: solo dígitos ASCII
            self.assertEqual(self._get({"almacen_id": self.alm.pk, "ubicacion": invalido}).status_code, 400)

    def test_filtro_de_rango_de_existencias(self):
        casos = {
            "cero": ("crit0",),
            "1-10": ("otra_ubic5",),
            "11-100": ("full100", "ok80", "full81", "low40", "ok41", "crit15", "low16"),
            "mas-100": (),
        }
        for rango, esperadas in casos.items():
            self.assertEqual(sorted(self._ids(existencias=rango)), self._set(*esperadas), rango)
        self.assertEqual(self._get({"almacen_id": self.alm.pk, "existencias": "10-20"}).status_code, 400)

    def test_filtro_de_mes_en_hora_de_mexico(self):
        self.assertEqual(sorted(self._ids(mes="2026-10")), self._set("full100", "ok80"))
        self.assertEqual(self._ids(mes="2026-11"), [self.e["full81"].pk])
        for invalido in ("2026-13", "2026-1", "oct", "0000-01"):  # año 0: antes 500 (#1504)
            resp = self._get({"almacen_id": self.alm.pk, "mes": invalido})
            self.assertEqual(resp.status_code, 400, invalido)
            # En lista, como los demás filtros (#1744); antes era texto suelto.
            self.assertEqual(resp.json(), {"mes": ["Formato AAAA-MM."]}, invalido)

    def test_estado_y_su_filtro_en_los_bordes(self):
        casos = {
            "full": ("full100", "full81"),
            "ok": ("ok80", "ok41"),
            "low": ("low40", "low16"),
            "critical": ("crit15", "crit0", "otra_ubic5"),
        }
        estados = {f["id"]: f["estado"] for f in self._get({"almacen_id": self.alm.pk}).json()}
        for estado, esperadas in casos.items():
            self.assertEqual(sorted(self._ids(estado=estado)), self._set(*esperadas), estado)
            for clave in esperadas:
                self.assertEqual(estados[self.e[clave].pk], estado, clave)
        self.assertEqual(self._get({"almacen_id": self.alm.pk, "estado": "Óptimo"}).status_code, 400)

    def test_max_stock_cero_todo_es_critico(self):
        filas = self._get({"almacen_id": self.alm_ceros.pk}).json()
        self.assertEqual({f["estado"] for f in filas}, {"critical"})
        resumen = self._get({"almacen_id": self.alm_ceros.pk}, url=POR_ALMACEN_RESUMEN_URL).json()
        self.assertEqual(resumen["max_stock"], 0)
        self.assertEqual(resumen["kpis"]["requiere_stock"], 2)
        self.assertEqual(resumen["kpis"]["skus_en_existencia"], 0)

    def test_filtros_se_combinan_con_busqueda(self):
        self.assertEqual(self._ids(search="chamarra", estado="ok"), [self.e["ok80"].pk])

    # --- ordenamiento -------------------------------------------------------------

    def test_orden_por_defecto_fecha_desc_nulos_al_final_y_desempate_id(self):
        con_fecha = [self.e[c].pk for c in ("full81", "ok80", "full100", "low40")]
        sin_fecha = sorted(
            (self.e[c].pk for c in ("ok41", "crit15", "low16", "crit0", "otra_ubic5")), reverse=True,
        )
        self.assertEqual(self._ids(), con_fecha + sin_fecha)

    def test_ordering_lista_blanca_y_desempate(self):
        # ``-stock``; sin empates en stock aquí, el desempate se prueba con tipo.
        self.assertEqual(
            self._ids(ordering="-stock"),
            self._ids_por(lambda e: -e.stock),
        )
        # ``tipo`` con empates: el desempate por ``id`` sigue la dirección del primero
        # y los NULL (muestras) van al final.
        orden = self._ids(ordering="tipo")
        tipos = {"MP": ("ok80", "crit15", "otra_ubic5"), "PT": ("full100", "full81", "ok41", "crit0")}
        esperado = self._set(*tipos["MP"]) + self._set(*tipos["PT"]) + self._set("low40", "low16")
        self.assertEqual(orden, esperado)
        desc = self._ids(ordering="-tipo")
        self.assertEqual(
            desc,
            sorted(self._set(*tipos["PT"]), reverse=True)
            + sorted(self._set(*tipos["MP"]), reverse=True)
            + sorted(self._set("low40", "low16"), reverse=True),
        )
        # sku y nombre por las anotaciones; SKU null (producto sin variante) al final.
        por_sku = self._ids(ordering="sku")
        self.assertEqual(por_sku[-1], self.e["full81"].pk)
        self.assertEqual(self._ids(ordering="nombre")[:3], self._set("ok80", "crit15", "otra_ubic5"))
        self.assertEqual(self._ids(ordering="ubicacion_nombre")[-1], self.e["crit0"].pk)
        # Fuera de la lista blanca: se ignora y queda el orden por defecto (sin 500).
        self.assertEqual(self._ids(ordering="producto__empresa__razon_social"), self._ids())
        self.assertEqual(self._ids(ordering="estado"), self._ids())

    def _ids_por(self, clave):
        return [e.pk for e in sorted(self.e.values(), key=lambda e: (clave(e), e.pk))]

    # --- resumen ------------------------------------------------------------------

    def test_resumen_kpis_y_opciones(self):
        resumen = self._get({"almacen_id": self.alm.pk}, url=POR_ALMACEN_RESUMEN_URL).json()
        stocks = [e.stock for e in self.e.values()]
        self.assertEqual(resumen["almacen_id"], self.alm.pk)
        self.assertEqual(resumen["max_stock"], 100)
        self.assertEqual(
            resumen["kpis"],
            {
                "total_registros": 9,
                "skus_en_existencia": 8,           # stock > 0
                "requiere_stock": 5,               # low + critical
                "total_stock": sum(stocks),
            },
        )
        opciones = resumen["opciones"]
        self.assertEqual(
            [o["value"] for o in opciones["nombre"]],
            ["Chamarra", "Muestra bordada", "Playera azul", "Tela sin variante"],
        )
        self.assertEqual([o["value"] for o in opciones["tipo"]], ["MP", "PT"])
        self.assertEqual([o["value"] for o in opciones["color"]], ["Negro EC774", "Rojo EC774"])
        self.assertEqual(
            opciones["ubicacion"],
            [
                {"value": self.u1.pk, "label": "Alm EC774 - A-1-2-3"},
                {"value": self.u2.pk, "label": "Alm EC774 - B-1-1-1"},
                {"value": self.u_otro.pk, "label": "Otro EC774 - Z-9-9-9"},
            ],
        )
        self.assertEqual(
            opciones["mes"],
            [
                {"value": "2026-11", "label": "Noviembre 2026"},
                {"value": "2026-10", "label": "Octubre 2026"},
                {"value": "2026-09", "label": "Septiembre 2026"},
            ],
        )

    def test_resumen_es_del_almacen_completo_e_ignora_filtros(self):
        url = POR_ALMACEN_RESUMEN_URL
        completo = self._get({"almacen_id": self.alm.pk}, url=url).json()
        filtrado = self._get({"almacen_id": self.alm.pk, "search": "playera", "estado": "full"}, url=url).json()
        self.assertEqual(completo, filtrado)

    # --- consultas ----------------------------------------------------------------

    def test_numero_de_consultas_constante(self):
        params = {"almacen_id": self.alm.pk, "limit": 3, "search": "a", "ordering": "nombre"}

        # Cada request: 1 del alcance del usuario (sus sucursales,
        # ``almacenes_en_alcance``; la empresa activa no consulta, EC-816) + 1 del
        # ``max_stock`` del almacén, que entra como constante a las demás.
        def medir():
            with self.assertNumQueries(1 + 1 + 2):   # count + página
                self._get(params)
            with self.assertNumQueries(1 + 1 + 1):   # sin limit: la lista
                self._get({"almacen_id": self.alm.pk})
            with self.assertNumQueries(1 + 1 + 1):   # todo el resumen
                self._get({"almacen_id": self.alm.pk}, url=POR_ALMACEN_RESUMEN_URL)

        medir()
        tela = Producto.objects.get(empresa=self.empresa, nombre="Tela sin variante")
        for stock in range(20):
            Existencia.objects.create(almacen=self.alm, ubicacion=self.u1, producto=tela, stock=stock, cantidad="1")
        medir()

    # --- hotfix go-live (1C): ``stock`` sale de ``cantidad`` ---------------------------

    def test_hotfix_stock_sale_de_cantidad_y_no_del_espejo(self):
        """Hotfix go-live (1C): ``stock`` (y con él el máximo, los estados, los KPI y el
        orden) son las piezas enteras de ``cantidad``, nunca negativas, no el espejo
        ``Existencia.stock`` que las TR, despachos y reintegros de WMS no actualizaban.
        La lectura no reescribe nada."""
        consultas = [
            (POR_ALMACEN_URL, {"almacen_id": self.alm.pk}),
            (POR_ALMACEN_URL, {"almacen_id": self.alm.pk, "ordering": "-stock"}),
            (POR_ALMACEN_URL, {"almacen_id": self.alm.pk, "estado": "low"}),
            (POR_ALMACEN_URL, {"almacen_id": self.alm.pk, "limit": 3, "ordering": "stock"}),
            (POR_ALMACEN_RESUMEN_URL, {"almacen_id": self.alm.pk}),
        ]
        antes = [self._get(params, url=url).json() for url, params in consultas]
        # El espejo se desfasa, como lo dejaban los movimientos de WMS: la respuesta no cambia.
        Existencia.objects.filter(almacen=self.alm).update(stock=0)
        self.assertEqual([self._get(params, url=url).json() for url, params in consultas], antes)
        self.assertFalse(Existencia.objects.filter(almacen=self.alm).exclude(stock=0).exists())

        # Sobregiro y fracción: 0 piezas y la parte entera.
        Existencia.objects.filter(pk=self.e["crit0"].pk).update(cantidad="-2")
        Existencia.objects.filter(pk=self.e["low16"].pk).update(cantidad="2.75")
        filas = {f["id"]: f for f in self._get({"almacen_id": self.alm.pk}).json()}
        self.assertEqual((filas[self.e["crit0"].pk]["stock"], filas[self.e["low16"].pk]["stock"]), (0, 2))
        for fila in filas.values():
            self.assertEqual(fila["stock"], max(int(Decimal(str(fila["cantidad"]))), 0))


# --- Reportes por periodo: existencias y movimientos (EC-814) -----------------

REPORTE_EXISTENCIAS_PERIODO_URL = f"{EXISTENCIAS_URL}reporte-existencias-periodo/"
REPORTE_MOVIMIENTOS_PERIODO_URL = f"{MOVIMIENTOS_URL}reporte-movimientos-periodo/"
PERIODO_REPORTE = {"fecha_inicio": "2026-01-01", "fecha_final": "2026-06-30"}
# Columna "Cantidad" del XLSX de movimientos: después de Origen, Folio y SKU (6d640bc2).
COLUMNA_CANTIDAD_XLSX_MOVIMIENTOS = 8


def _totales_resumen(resumen):
    """Los tres totales de ``resumen``; desde 6d640bc2 trae también ``por_tipo``,
    netos y desgloses, que estas pruebas no miden."""
    return {k: resumen[k] for k in ("total_movimientos", "total_registros", "total_cantidad")}


def _fecha_reporte(anio, mes, dia):
    return datetime(anio, mes, dia, 18, 0, tzinfo=dt_timezone.utc)


class ReportesPeriodoBase(TestCase):
    """Dos empresas, cada una con un almacén en su sucursal matriz (donde vive el
    usuario regular) y otro en una sucursal norte a la que el usuario NO tiene
    acceso. Una existencia de 10 en matriz y de 7 en norte; la auditoría suma +3
    dentro del periodo y -1 después; una entrada costeada a 5 dentro del periodo.
    """

    @staticmethod
    def _dar_permisos(usuario, empresa, *claves):
        rol = Rol.objects.create(
            empresa=empresa, codigo=f"rp-{usuario.username}", nombre="Reportes", estatus=Rol.Estatus.ACTIVO,
        )
        for clave in claves:
            permiso, _ = Permiso.objects.get_or_create(clave=clave, defaults={"nombre": clave})
            RolPermiso.objects.create(rol=rol, permiso=permiso)
        UsuarioRol.objects.create(usuario=usuario, rol=rol, empresa=empresa)

    @classmethod
    def _tenant(cls, codigo):
        empresa = Empresa.objects.create(codigo=codigo, razon_social=f"{codigo} SA")
        matriz = Sucursal.objects.create(empresa=empresa, codigo=f"{codigo[:2].upper()}M", nombre=f"Matriz {codigo}")
        norte = Sucursal.objects.create(empresa=empresa, codigo=f"{codigo[:2].upper()}N", nombre=f"Norte {codigo}")
        almacen = Almacen.objects.create(
            empresa=empresa, sucursal=matriz, codigo=f"{codigo}-PT", nombre=f"PRODUCTO TERMINADO {codigo}",
        )
        almacen_norte = Almacen.objects.create(
            empresa=empresa, sucursal=norte, codigo=f"{codigo}-NT", nombre=f"NORTE {codigo}",
        )
        ubicacion = Ubicacion.objects.create(almacen=almacen, pasillo="1", rack="A", nivel="1", posicion="1")
        usuario = Usuario.objects.create(
            username=f"u@{codigo}.test", email=f"u@{codigo}.test", empresa=empresa,
            first_name="Ana", last_name=codigo,
        )
        usuario.sucursales.add(matriz)
        # EC-822: los reportes exigen R-CORE-REPORTES.
        cls._dar_permisos(usuario, empresa, "R-CORE-REPORTES")
        producto = Producto.objects.create(tipo=_tipo_producto(), empresa=empresa, nombre=f"Playera {codigo}")
        variante = ProductoVariante.objects.create(
            producto=producto, empresa=empresa, color=cls.color, talla=cls.talla,
            sku=f"{codigo}-AZ-M", precio_base="1",
        )
        Existencia.objects.create(
            almacen=almacen, ubicacion=ubicacion, producto=producto, producto_variante=variante, cantidad="10",
        )
        Existencia.objects.create(almacen=almacen_norte, producto=producto, producto_variante=variante, cantidad="7")

        mov = MovimientoInventario.objects.create(
            empresa=empresa, sucursal=matriz, tipo_movimiento="ENTRADA", usuario=usuario,
        )
        detalle = MovimientoInventarioDetalle.objects.create(
            movimiento_inventario=mov, producto=producto, producto_variante=variante,
            ubicacion_destino=ubicacion, cantidad="10", costo_unitario="5",
        )
        MovimientoInventario.objects.filter(pk=mov.pk).update(fecha_movimiento=_fecha_reporte(2026, 2, 1))
        # EC-815 (b5460e3): el costo del reporte es el promedio ponderado al cierre
        # del periodo (``CostoInventario`` + su historial), no el del último
        # movimiento. Se siembra lo que habría dejado ``costear()`` con esa entrada;
        # ``fecha`` es ``auto_now_add`` y se lleva a la fecha de la entrada.
        costo = CostoInventario.objects.create(
            empresa=empresa, producto=producto, producto_variante=variante, costo_promedio="5",
        )
        cls._cambio_de_costo(costo, "0", "5", _fecha_reporte(2026, 2, 1), movimiento_detalle=detalle)

        for fecha, delta in ((_fecha_reporte(2026, 3, 1), "3"), (_fecha_reporte(2026, 8, 1), "-1")):
            evento = AuditoriaEvento.objects.create(
                empresa=empresa, usuario=usuario, modulo="inventarios", accion="ENTRADA",
                tabla="existencias", id_registro=str(almacen.pk),
                despues_json={"almacen_id": almacen.pk, "items": [
                    {"producto_id": producto.pk, "producto_variante_id": variante.pk, "delta": delta},
                ]},
            )
            AuditoriaEvento.objects.filter(pk=evento.pk).update(created_at=fecha)

        return {
            "empresa": empresa, "matriz": matriz, "norte": norte, "almacen": almacen,
            "almacen_norte": almacen_norte, "ubicacion": ubicacion, "usuario": usuario,
            "producto": producto, "variante": variante, "costo": costo,
        }

    @staticmethod
    def _cambio_de_costo(costo, anterior, nuevo, fecha, movimiento_detalle=None):
        cambio = HistorialCostoInventario.objects.create(
            costo_inventario=costo, origen="ENTRADA", costo_anterior=anterior, costo_nuevo=nuevo,
            existencia_previa="0", cantidad_entrada="10", costo_entrada=nuevo,
            movimiento_detalle=movimiento_detalle,
        )
        HistorialCostoInventario.objects.filter(pk=cambio.pk).update(fecha=fecha)
        return cambio

    @classmethod
    def setUpTestData(cls):
        cls.color = Color.objects.create(nombre="Azul RP", codigo="AZR", codigo_hex="#0000ff")
        cls.talla = Talla.objects.create(nombre="M-RP")
        cls.a = cls._tenant("acme-rp")
        cls.b = cls._tenant("globex-rp")
        # #1035 (299e64f): el superusuario ve todos los almacenes de su empresa
        # activa (sin recorte por sucursal) y nada de otra; sin empresa, nada.
        cls.superuser = Usuario.objects.create(
            username="root-rp", email="root@rp.test", is_superuser=True, empresa=cls.a["empresa"],
        )
        cls.superuser_sin_empresa = Usuario.objects.create(
            username="root-rp-se", email="root-se@rp.test", is_superuser=True,
        )

    def _get(self, user, url, params=None):
        client = APIClient()
        client.force_authenticate(user=user)
        return client.get(url, {**PERIODO_REPORTE, **(params or {})})

    def _texto_pdf(self, contenido):
        import io
        from pypdf import PdfReader
        return "\n".join(pagina.extract_text() for pagina in PdfReader(io.BytesIO(contenido)).pages)

    def _hoja(self, contenido):
        import io
        from openpyxl import load_workbook
        return load_workbook(io.BytesIO(contenido), read_only=True).active

    def _tabla_xlsx(self, contenido, primer_encabezado):
        filas = [list(f) for f in self._hoja(contenido).iter_rows(values_only=True)]
        inicio = next(i for i, f in enumerate(filas) if f and f[0] == primer_encabezado)
        return filas[inicio], [f for f in filas[inicio + 1:] if any(v is not None for v in f)]

    def _movimiento(self, tenant, tipo="ENTRADA", fecha=None, almacen=None, cantidad="2", **kwargs):
        """Movimiento de una línea sin ubicación (el almacén sale del documento
        o, con ``almacen``, de ``detalle.almacen``)."""
        mov = MovimientoInventario.objects.create(
            empresa=tenant["empresa"], sucursal=tenant["matriz"], tipo_movimiento=tipo,
            usuario=tenant["usuario"], **kwargs,
        )
        MovimientoInventarioDetalle.objects.create(
            movimiento_inventario=mov, producto=tenant["producto"], producto_variante=tenant["variante"],
            almacen=almacen, cantidad=cantidad, costo_unitario="4",
        )
        MovimientoInventario.objects.filter(pk=mov.pk).update(fecha_movimiento=fecha or _fecha_reporte(2026, 4, 1))
        return mov

    def _transferencia(self, tenant, origen, destino, folio, cantidad="3"):
        """Transferencia de picking: renglón sin ubicaciones (EC-820)."""
        transferencia = Transferencia.objects.create(
            empresa=tenant["empresa"], sucursal=tenant["matriz"], almacen_origen=origen, almacen_destino=destino,
            folio=folio, usuario=tenant["usuario"],
        )
        return self._movimiento(tenant, "TRANSFERENCIA", transferencia=transferencia, cantidad=cantidad)

    def _salida_por_despacho(self, tenant, folio, cantidad="1"):
        """Salida del despacho de un packing (``MovimientoInventario.despacho``): el
        despacho no escribe evento de existencias en la bitácora (#1019)."""
        from terceros.models import Cliente
        from ventas.models import Pedido
        from wms.models import Despacho, Packing, Picking

        empresa, matriz, usuario = tenant["empresa"], tenant["matriz"], tenant["usuario"]
        moneda, _ = Moneda.objects.get_or_create(codigo_iso="MXN", defaults={"nombre": "Peso"})
        pedido = Pedido.objects.create(
            empresa=empresa, sucursal=matriz, cliente=Cliente.objects.create(empresa=empresa, nombre=folio),
            moneda=moneda, folio=f"P-{folio}", estatus=3, persona_pagos="Pagos", correo_facturas="p@rp.test",
            telefono_pagos="8100000000", forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        picking = Picking.objects.create(
            folio=f"PK-{folio}", empresa=empresa, sucursal=matriz, pedido=pedido, operador=usuario,
            usuario=usuario, almacen=tenant["almacen"],
        )
        packing = Packing.objects.create(
            folio=f"PA-{folio}", empresa=empresa, sucursal=matriz, pedido=pedido, picking=picking,
            operador=usuario, usuario=usuario,
        )
        despacho = Despacho.objects.create(packing=packing, guia=folio)
        return self._movimiento(tenant, "SALIDA", almacen=tenant["almacen"], cantidad=cantidad, despacho=despacho)

    def _entrada_por_recepcion(self, tenant, folio):
        recepcion = Recepcion.objects.create(
            empresa=tenant["empresa"], sucursal=tenant["matriz"], almacen=tenant["almacen"],
            usuario=tenant["usuario"], folio=folio, fecha_recepcion=_fecha_reporte(2026, 4, 1),
        )
        return self._movimiento(tenant, recepcion=recepcion)

    def _entrada_por_ajuste(self, tenant):
        ajuste = AjusteInventario.objects.create(
            empresa=tenant["empresa"], sucursal=tenant["matriz"], almacen=tenant["almacen"],
            usuario=tenant["usuario"], motivo="Conteo",
        )
        return self._movimiento(tenant, ajuste_inventario=ajuste)


class ReporteExistenciasPeriodoTests(ReportesPeriodoBase):
    """``GET existencias/reporte-existencias-periodo/`` (cálculo en ``reportes_periodo``)."""

    def _filas(self, data):
        return [
            (
                f["almacen_codigo"], f["sku"], f["color"], f["talla"], f["existencia_inicial"], f["entradas"],
                f["salidas"], f["existencia_final"], f["costo_unitario_final"], f["costo_existencia_final"],
            )
            for f in data["results"]
        ]

    def test_usuario_ve_solo_los_almacenes_de_sus_sucursales(self):
        resp = self._get(self.a["usuario"], REPORTE_EXISTENCIAS_PERIODO_URL)
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(
            self._filas(data),
            [("acme-rp-PT", "acme-rp-AZ-M", "Azul RP", "M-RP", "8.0000", "3.0000", "0.0000", "11.0000", "5.00", "55.00")],
        )
        self.assertEqual(data["resumen"], {
            "existencia_inicial": "8.0000", "entradas": "3.0000", "salidas": "0.0000",
            "existencia_final": "11.0000", "costo_total_existencia_final": "55.00",
        })
        self.assertEqual([r["almacen_codigo"] for r in data["resumen_por_almacen"]], ["acme-rp-PT"])
        self.assertEqual((data["fecha_inicio"], data["fecha_final"]), ("2026-01-01", "2026-06-30"))

    def test_transferencias_y_despachos_salen_del_ledger(self):
        """#1019 (EC-823): la TR resta en el almacén de origen y suma en el de destino,
        en el periodo (entradas/salidas) o después del corte (existencia final). Su
        evento de auditoría no cuenta: no trae ``delta`` por almacén y las TR viejas ni
        lo tienen. La salida por despacho tampoco está en la bitácora: sale del ledger."""
        a = self.a
        self._transferencia(a, a["almacen_norte"], a["almacen"], folio="TR-RP-P", cantidad="4")
        self._salida_por_despacho(a, "DES-RP-1", cantidad="1")
        despues = self._transferencia(a, a["almacen"], a["almacen_norte"], folio="TR-RP-D", cantidad="2")
        MovimientoInventario.objects.filter(pk=despues.pk).update(fecha_movimiento=_fecha_reporte(2026, 8, 15))
        evento = AuditoriaEvento.objects.create(
            empresa=a["empresa"], usuario=a["usuario"], modulo="inventarios", accion="TRANSFERENCIA",
            tabla="existencias", id_registro="1",
            despues_json={"almacen_id": a["almacen"].pk, "items": [
                {"producto_id": a["producto"].pk, "producto_variante_id": a["variante"].pk, "delta": "50"},
            ]},
        )
        AuditoriaEvento.objects.filter(pk=evento.pk).update(created_at=_fecha_reporte(2026, 4, 1))

        data = self._get(self.superuser, REPORTE_EXISTENCIAS_PERIODO_URL).json()
        filas = [
            (f["almacen_codigo"], f["existencia_inicial"], f["entradas"], f["salidas"], f["existencia_final"])
            for f in data["results"]
        ]
        # PT: hoy 10; después del corte -1 (auditoría) y -2 (TR) → final 13; en el
        # periodo +3, +4 (TR) y -1 (despacho) → inicial 7. NT: hoy 7; +2 después →
        # final 5; -4 en el periodo → inicial 9.
        self.assertEqual(filas, [
            ("acme-rp-PT", "7.0000", "7.0000", "1.0000", "13.0000"),
            ("acme-rp-NT", "9.0000", "0.0000", "4.0000", "5.0000"),
        ])

    def test_superusuario_ve_todos_los_almacenes_de_su_empresa(self):
        data = self._get(self.superuser, REPORTE_EXISTENCIAS_PERIODO_URL).json()
        self.assertEqual(data["count"], 2)
        self.assertEqual({f[0] for f in self._filas(data)}, {"acme-rp-PT", "acme-rp-NT"})
        norte = [f for f in self._filas(data) if f[0] == "acme-rp-NT"]
        # El costo promedio es por artículo, no por almacén: norte también vale 5.
        self.assertEqual(norte, [("acme-rp-NT", "acme-rp-AZ-M", "Azul RP", "M-RP", "7.0000", "0.0000", "0.0000", "7.0000", "5.00", "35.00")])

        data = self._get(self.superuser_sin_empresa, REPORTE_EXISTENCIAS_PERIODO_URL).json()
        self.assertEqual((data["count"], data["results"]), (0, []))

    def test_almacen_o_empresa_ajenos_no_abren_el_alcance(self):
        for params in ({"almacen_id": self.b["almacen"].pk}, {"empresa": self.b["empresa"].pk}, {"almacen": self.a["almacen_norte"].pk}):
            data = self._get(self.a["usuario"], REPORTE_EXISTENCIAS_PERIODO_URL, params).json()
            self.assertEqual((data["count"], data["results"]), (0, []), params)
            self.assertEqual(data["resumen"]["existencia_final"], "0.0000")

    def test_fechas_requeridas_y_en_orden(self):
        resp = self._get(self.a["usuario"], REPORTE_EXISTENCIAS_PERIODO_URL, {"fecha_inicio": ""})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("fecha_inicio", resp.json())
        resp = self._get(self.a["usuario"], REPORTE_EXISTENCIAS_PERIODO_URL, {"fecha_final": "2025-12-31"})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("fecha_final", resp.json())

    def test_paginacion_recorta_el_reporte_completo(self):
        data = self._get(self.superuser, REPORTE_EXISTENCIAS_PERIODO_URL, {"page_size": 1, "page": 1}).json()
        self.assertEqual((data["count"], len(data["results"])), (2, 1))
        self.assertIsNotNone(data["next"])
        self.assertEqual(data["resumen"]["existencia_final"], "18.0000")  # 11 + 7 de su empresa

    def _costos(self):
        data = self._get(self.a["usuario"], REPORTE_EXISTENCIAS_PERIODO_URL).json()
        return [(f["costo_unitario_final"], f["costo_existencia_final"]) for f in data["results"]]

    def test_costo_promedio_vigente_al_cierre_del_periodo(self):
        """EC-815 (b5460e3): el costo es el promedio ponderado tal como estaba en
        ``fecha_final`` (``costos_promedio_al``), no el del último movimiento."""
        costo = self.a["costo"]
        # Un cambio dentro del periodo (5 -> 4) gana; uno posterior (4 -> 9) no cuenta.
        self._cambio_de_costo(costo, "5", "4", _fecha_reporte(2026, 5, 1))
        self._cambio_de_costo(costo, "4", "9", _fecha_reporte(2026, 7, 15))
        CostoInventario.objects.filter(pk=costo.pk).update(costo_promedio="9")
        self.assertEqual(self._costos(), [("4.00", "44.00")])

    def test_con_solo_cambios_posteriores_toma_el_costo_anterior(self):
        costo = self.a["costo"]
        costo.historial.all().delete()
        self._cambio_de_costo(costo, "3", "9", _fecha_reporte(2026, 7, 15))
        CostoInventario.objects.filter(pk=costo.pk).update(costo_promedio="9")
        self.assertEqual(self._costos(), [("3.00", "33.00")])

    def test_sin_historial_toma_el_costo_vigente(self):
        costo = self.a["costo"]
        costo.historial.all().delete()
        CostoInventario.objects.filter(pk=costo.pk).update(costo_promedio="6")
        self.assertEqual(self._costos(), [("6.00", "66.00")])

    def test_filtros_almacen_id_es_el_filtro_pedido(self):
        # Antes del EC-814 traía el almacén de la última fila cuando no se
        # filtraba por almacén; ahora ``null``.
        data = self._get(self.superuser, REPORTE_EXISTENCIAS_PERIODO_URL, {"page_size": 100}).json()
        self.assertEqual(data["count"], 2)
        self.assertEqual(data["filtros"], {"almacen_id": None})
        data = self._get(self.a["usuario"], REPORTE_EXISTENCIAS_PERIODO_URL, {"almacen_id": self.a["almacen"].pk}).json()
        self.assertEqual(data["filtros"], {"almacen_id": self.a["almacen"].pk})


class ReporteMovimientosPeriodoTests(ReportesPeriodoBase):
    """``GET movimientos/reporte-movimientos-periodo/``."""

    def test_entrada_toma_el_almacen_del_documento_cuando_no_hay_ubicacion(self):
        self._entrada_por_recepcion(self.a, "REC-RP-1")
        self._entrada_por_ajuste(self.a)
        data = self._get(self.a["usuario"], REPORTE_MOVIMIENTOS_PERIODO_URL, {"tipo_movimiento": "entrada"}).json()
        self.assertEqual(data["tipo_movimiento"], "ENTRADA")
        self.assertEqual(data["count"], 3)
        self.assertEqual({f["almacen_codigo"] for f in data["results"]}, {"acme-rp-PT"})
        self.assertEqual(
            _totales_resumen(data["resumen"]), {"total_movimientos": 3, "total_registros": 3, "total_cantidad": "14.0000"},
        )
        self.assertEqual(data["results"][0]["usuario_nombre"], "Ana acme-rp")

    def test_entrada_sin_n_mas_1_por_almacen_del_documento(self):
        def consultas():
            client = APIClient()
            client.force_authenticate(user=self.a["usuario"])
            with CaptureQueriesContext(connection) as ctx:
                resp = client.get(REPORTE_MOVIMIENTOS_PERIODO_URL, {**PERIODO_REPORTE, "tipo_movimiento": "ENTRADA"})
            self.assertEqual(resp.status_code, 200)
            return resp.json()["count"], len(ctx.captured_queries)

        self._entrada_por_recepcion(self.a, "REC-RP-N0")
        self._entrada_por_ajuste(self.a)
        filas_antes, antes = consultas()
        for i in range(1, 5):
            self._entrada_por_recepcion(self.a, f"REC-RP-N{i}")
            self._entrada_por_ajuste(self.a)
        filas_despues, despues = consultas()
        self.assertEqual((filas_antes, filas_despues), (3, 11))
        self.assertEqual(despues, antes)

    def test_usuario_de_otra_empresa_no_ve_los_movimientos(self):
        self._entrada_por_ajuste(self.a)
        data = self._get(self.b["usuario"], REPORTE_MOVIMIENTOS_PERIODO_URL, {"tipo_movimiento": "ENTRADA"}).json()
        self.assertEqual({f["almacen_codigo"] for f in data["results"]}, {"globex-rp-PT"})
        data = self._get(
            self.b["usuario"], REPORTE_MOVIMIENTOS_PERIODO_URL,
            {"tipo_movimiento": "ENTRADA", "almacen": self.a["almacen"].pk},
        ).json()
        self.assertEqual((data["count"], data["results"]), (0, []))
        self.assertEqual(data["filtros"]["almacen_id"], self.a["almacen"].pk)

    # --- EC-820: transferencias sin ubicación y ``detalle.almacen`` --------------

    def _filas_mov(self, user, tipo, **params):
        data = self._get(user, REPORTE_MOVIMIENTOS_PERIODO_URL, {"tipo_movimiento": tipo, **params}).json()
        return [(f["almacen_codigo"], f["cantidad"]) for f in data["results"]], data

    def test_transferencia_sin_ubicaciones_por_origen_destino_y_sin_filtro(self):
        apartados = Almacen.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["matriz"], codigo="acme-rp-AP", nombre="APARTADOS acme-rp",
        )
        self._transferencia(self.a, self.a["almacen"], apartados, folio="TR-RP-1")

        # Sin filtro: una sola fila (sin doble conteo), con el origen.
        filas, data = self._filas_mov(self.a["usuario"], "TRANSFERENCIA")
        self.assertEqual(filas, [("acme-rp-PT", "3.0000")])
        self.assertEqual(data["results"][0]["transferencia_folio"], "TR-RP-1")
        self.assertIsNone(data["results"][0]["ubicacion_id"])
        self.assertEqual(
            _totales_resumen(data["resumen"]), {"total_movimientos": 1, "total_registros": 1, "total_cantidad": "3.0000"},
        )
        # Por origen y por destino: la fila sale con el almacén pedido.
        self.assertEqual(self._filas_mov(self.a["usuario"], "TRANSFERENCIA", almacen=self.a["almacen"].pk)[0], [("acme-rp-PT", "3.0000")])
        self.assertEqual(self._filas_mov(self.a["usuario"], "TRANSFERENCIA", almacen=apartados.pk)[0], [("acme-rp-AP", "3.0000")])
        self.assertEqual(self._filas_mov(self.superuser, "TRANSFERENCIA")[0], [("acme-rp-PT", "3.0000")])

    def test_transferencia_con_el_otro_lado_fuera_de_alcance(self):
        a = self.a
        self._transferencia(a, a["almacen"], a["almacen_norte"], folio="TR-RP-SAL")
        self._transferencia(a, a["almacen_norte"], a["almacen"], folio="TR-RP-ENT", cantidad="4")
        self._transferencia(a, a["almacen_norte"], a["almacen_norte"], folio="TR-RP-AJENA", cantidad="5")

        # El usuario (solo matriz) ve el lado de matriz de las dos primeras.
        filas, _ = self._filas_mov(a["usuario"], "TRANSFERENCIA")
        self.assertEqual(sorted(filas), [("acme-rp-PT", "3.0000"), ("acme-rp-PT", "4.0000")])
        self.assertEqual(self._filas_mov(a["usuario"], "TRANSFERENCIA", almacen=a["almacen_norte"].pk)[0], [])
        # El superusuario ve todas, cada una con su origen.
        filas, _ = self._filas_mov(self.superuser, "TRANSFERENCIA")
        self.assertEqual(sorted(filas), [("acme-rp-NT", "4.0000"), ("acme-rp-NT", "5.0000"), ("acme-rp-PT", "3.0000")])

    def test_transferencia_con_almacen_de_otra_empresa_no_se_filtra(self):
        # Dato corrupto: movimiento de A cuyo destino es el almacén de B. El
        # respaldo por ``almacen_destino`` no debe abrirlo a B.
        self._transferencia(self.a, self.a["almacen"], self.b["almacen"], folio="TR-RP-X1")
        self._transferencia(self.a, self.a["almacen_norte"], self.b["almacen"], folio="TR-RP-X2")
        for params in ({}, {"almacen": self.b["almacen"].pk}):
            filas, data = self._filas_mov(self.b["usuario"], "TRANSFERENCIA", **params)
            self.assertEqual((filas, data["resumen"]["total_registros"]), ([], 0), params)
        self.assertEqual(self._filas_mov(self.a["usuario"], "TRANSFERENCIA")[0], [("acme-rp-PT", "3.0000")])

    def test_transferencia_con_ubicacion_gana_sobre_el_almacen_de_la_transferencia(self):
        # La ubicación (PT) y el almacén de la transferencia (OTRO/AP) difieren:
        # manda la ubicación, para filtrar y para mostrar. El lado sin
        # ubicación toma el almacén de la transferencia.
        a = self.a
        apartados = Almacen.objects.create(empresa=a["empresa"], sucursal=a["matriz"], codigo="acme-rp-AP", nombre="AP")
        otro = Almacen.objects.create(empresa=a["empresa"], sucursal=a["matriz"], codigo="acme-rp-OT", nombre="OT")
        solo_origen = self._transferencia(a, otro, apartados, folio="TR-RP-UO", cantidad="3")
        solo_origen.detalles.update(ubicacion_origen=a["ubicacion"])
        casos = {
            None: [("acme-rp-PT", "3.0000")],
            a["almacen"].pk: [("acme-rp-PT", "3.0000")],
            otro.pk: [],
            apartados.pk: [("acme-rp-AP", "3.0000")],
        }
        for almacen, esperado in casos.items():
            params = {"almacen": almacen} if almacen else {}
            self.assertEqual(self._filas_mov(a["usuario"], "TRANSFERENCIA", **params)[0], esperado, almacen)

        solo_origen.delete()
        solo_destino = self._transferencia(a, otro, apartados, folio="TR-RP-UD", cantidad="4")
        solo_destino.detalles.update(ubicacion_destino=a["ubicacion"])
        casos = {
            None: [("acme-rp-OT", "4.0000")],
            otro.pk: [("acme-rp-OT", "4.0000")],
            a["almacen"].pk: [("acme-rp-PT", "4.0000")],
            apartados.pk: [],
        }
        for almacen, esperado in casos.items():
            params = {"almacen": almacen} if almacen else {}
            filas, data = self._filas_mov(a["usuario"], "TRANSFERENCIA", **params)
            self.assertEqual(filas, esperado, almacen)
        # Con la ubicación del lado mostrado, la fila la trae.
        self.assertEqual(data["results"], [])
        data = self._filas_mov(a["usuario"], "TRANSFERENCIA", almacen=a["almacen"].pk)[1]
        self.assertEqual(data["results"][0]["ubicacion_id"], a["ubicacion"].pk)

    def test_ajuste_con_su_almacen_filtrado_y_fuera_de_alcance(self):
        def ajuste(almacen):
            aj = AjusteInventario.objects.create(
                empresa=self.a["empresa"], sucursal=self.a["matriz"], almacen=almacen,
                usuario=self.a["usuario"], motivo="Conteo",
            )
            return self._movimiento(self.a, "AJUSTE", ajuste_inventario=aj, cantidad="5")

        ajuste(self.a["almacen"])
        ajuste(self.a["almacen_norte"])
        filas, data = self._filas_mov(self.a["usuario"], "AJUSTE")
        self.assertEqual(filas, [("acme-rp-PT", "5.0000")])
        self.assertEqual(data["results"][0]["almacen_nombre"], "PRODUCTO TERMINADO acme-rp")
        self.assertEqual(data["results"][0]["motivo_ajuste"], "Conteo")
        self.assertEqual(self._filas_mov(self.a["usuario"], "AJUSTE", almacen=self.a["almacen"].pk)[0], [("acme-rp-PT", "5.0000")])
        # Norte: fuera del alcance del usuario; el superusuario sí lo ve.
        self.assertEqual(self._filas_mov(self.a["usuario"], "AJUSTE", almacen=self.a["almacen_norte"].pk)[0], [])
        self.assertEqual(sorted(self._filas_mov(self.superuser, "AJUSTE")[0]), [("acme-rp-NT", "5.0000"), ("acme-rp-PT", "5.0000")])
        self.assertEqual(self._filas_mov(self.b["usuario"], "AJUSTE", almacen=self.a["almacen"].pk)[0], [])

    def test_salida_y_entrada_por_detalle_almacen(self):
        # Movimientos por pedido sobre una existencia sin ubicación (#803).
        self._movimiento(self.a, "SALIDA", almacen=self.a["almacen"])
        self._movimiento(self.a, "SALIDA", almacen=self.a["almacen_norte"])
        self._movimiento(self.a, "ENTRADA", almacen=self.a["almacen"])

        self.assertEqual(self._filas_mov(self.a["usuario"], "SALIDA")[0], [("acme-rp-PT", "2.0000")])
        self.assertEqual(
            self._filas_mov(self.a["usuario"], "SALIDA", almacen=self.a["almacen"].pk)[0], [("acme-rp-PT", "2.0000")],
        )
        self.assertEqual(self._filas_mov(self.a["usuario"], "SALIDA", almacen=self.a["almacen_norte"].pk)[0], [])
        filas, _ = self._filas_mov(self.superuser, "SALIDA")
        self.assertEqual(sorted(filas), [("acme-rp-NT", "2.0000"), ("acme-rp-PT", "2.0000")])
        # La entrada de la base (por ubicación) más la de ``detalle.almacen``.
        filas, data = self._filas_mov(self.a["usuario"], "ENTRADA")
        self.assertEqual(filas, [("acme-rp-PT", "2.0000"), ("acme-rp-PT", "10.0000")])
        self.assertEqual(data["resumen"]["total_cantidad"], "12.0000")
        # Otra empresa no lo ve.
        self.assertEqual(self._filas_mov(self.b["usuario"], "SALIDA", almacen=self.a["almacen"].pk)[0], [])

    def test_la_ubicacion_gana_y_el_almacen_filtrado_es_el_mostrado(self):
        # Ubicación en norte (fuera de alcance) y ``detalle.almacen`` en matriz:
        # manda la ubicación, así que el usuario de matriz no la ve, y nunca
        # se muestra un almacén distinto al que pasó el filtro.
        ubicacion_norte = Ubicacion.objects.create(almacen=self.a["almacen_norte"], pasillo="9")
        mov = self._movimiento(self.a, "SALIDA", almacen=self.a["almacen"])
        mov.detalles.update(ubicacion_origen=ubicacion_norte)
        self.assertEqual(self._filas_mov(self.a["usuario"], "SALIDA")[0], [])
        self.assertEqual(self._filas_mov(self.superuser, "SALIDA")[0], [("acme-rp-NT", "2.0000")])

    def test_renglon_sin_almacen_sigue_fuera(self):
        # Sin ubicación, ``detalle.almacen`` ni documento: EC-821 lo rellena.
        self._movimiento(self.a, "SALIDA")
        self._movimiento(self.a, "ENTRADA")
        for user in (self.a["usuario"], self.superuser):
            self.assertEqual(self._filas_mov(user, "SALIDA")[0], [])
        # Solo las entradas por ubicación de la base; la de B no (#1035: el
        # superusuario solo ve su empresa activa, y sin empresa nada).
        self.assertEqual(self._filas_mov(self.a["usuario"], "ENTRADA")[0], [("acme-rp-PT", "10.0000")])
        self.assertEqual(self._filas_mov(self.superuser, "ENTRADA")[0], [("acme-rp-PT", "10.0000")])
        self.assertEqual(self._filas_mov(self.superuser_sin_empresa, "ENTRADA")[0], [])

    def test_sin_n_mas_1_con_transferencias_y_detalle_almacen(self):
        def consultas(tipo):
            with CaptureQueriesContext(connection) as ctx:
                data = self._get(self.a["usuario"], REPORTE_MOVIMIENTOS_PERIODO_URL, {"tipo_movimiento": tipo}).json()
            return data["count"], len(ctx.captured_queries)

        def agregar(i):
            self._transferencia(self.a, self.a["almacen"], self.a["almacen_norte"], folio=f"TR-RP-N{i}")
            self._movimiento(self.a, "SALIDA", almacen=self.a["almacen"])

        agregar(0)
        antes = {tipo: consultas(tipo) for tipo in ("TRANSFERENCIA", "SALIDA")}
        for i in range(1, 5):
            agregar(i)
        despues = {tipo: consultas(tipo) for tipo in ("TRANSFERENCIA", "SALIDA")}
        for tipo in antes:
            self.assertEqual((antes[tipo][0], despues[tipo][0]), (1, 5), tipo)
            self.assertEqual(despues[tipo][1], antes[tipo][1], tipo)

    def test_tipo_opcional_y_fechas_requeridas(self):
        # Sin tipo (o TODOS) son los cuatro tipos; un tipo desconocido es 400.
        resp = self._get(self.a["usuario"], REPORTE_MOVIMIENTOS_PERIODO_URL, {"tipo_movimiento": "OTRO"})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("tipo_movimiento", resp.json())
        # ``_get`` siempre manda el periodo: aquí la petición va sin tipo ni fechas.
        client = APIClient()
        client.force_authenticate(user=self.a["usuario"])
        resp = client.get(REPORTE_MOVIMIENTOS_PERIODO_URL)
        self.assertEqual(resp.status_code, 400)
        self.assertIn("fecha_inicio", resp.json())
        resp = self._get(self.a["usuario"], REPORTE_MOVIMIENTOS_PERIODO_URL, {"tipo_movimiento": "SALIDA", "fecha_inicio": ""})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("fecha_inicio", resp.json())


REPORTE_EXISTENCIAS_EXPORTAR_URL = f"{REPORTE_EXISTENCIAS_PERIODO_URL}exportar/"
REPORTE_MOVIMIENTOS_EXPORTAR_URL = f"{REPORTE_MOVIMIENTOS_PERIODO_URL}exportar/"
CONTENT_TYPE_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class ExportacionReportesPeriodoTests(ReportesPeriodoBase):
    """``.../exportar/?formato=pdf|xlsx`` de ambos reportes (EC-814): mismo
    cálculo, alcance y validación que el JSON."""

    def test_existencias_pdf(self):
        resp = self._get(self.a["usuario"], REPORTE_EXISTENCIAS_EXPORTAR_URL, {"almacen": self.a["almacen"].pk})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "application/pdf")
        self.assertEqual(
            resp["Content-Disposition"],
            'attachment; filename="reporte-existencias-acme-rp-pt-2026-01-01-a-2026-06-30.pdf"',
        )
        self.assertTrue(resp.content.startswith(b"%PDF"))
        texto = self._texto_pdf(resp.content)
        for esperado in (
            "Reporte de Inventario", "PRODUCTO TERMINADO acme-rp (acme-rp-PT)", "1/1/2026 — 30/6/2026",
            "RESUMEN DEL PERIODO", "Exist. Final", "acme-rp-AZ-M", "55.00", "Página 1 de 1",
        ):
            self.assertIn(esperado, texto)

    def test_existencias_xlsx_con_numeros_reales(self):
        resp = self._get(
            self.a["usuario"], REPORTE_EXISTENCIAS_EXPORTAR_URL, {"formato": "xlsx", "almacen_id": self.a["almacen"].pk},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], CONTENT_TYPE_XLSX)
        self.assertIn("reporte-existencias-acme-rp-pt-2026-01-01-a-2026-06-30.xlsx", resp["Content-Disposition"])
        encabezado, filas = self._tabla_xlsx(resp.content, "SKU")
        self.assertEqual(encabezado[:6], ["SKU", "Producto", "Color", "Talla", "Almacén", "Exist. Inicial"])
        self.assertEqual(len(filas), 1)
        self.assertEqual(filas[0][0], "acme-rp-AZ-M")
        self.assertEqual(filas[0][5:], [8, 3, 0, 11, 5, 55])
        self.assertIsInstance(filas[0][8], (int, float))

    def test_movimientos_pdf_y_xlsx(self):
        self._entrada_por_ajuste(self.a)
        params = {"tipo_movimiento": "ENTRADA", "almacen": self.a["almacen"].pk}
        resp = self._get(self.a["usuario"], REPORTE_MOVIMIENTOS_EXPORTAR_URL, params)
        self.assertEqual((resp.status_code, resp["Content-Type"]), (200, "application/pdf"))
        self.assertIn(
            'filename="reporte-movimientos-entrada-acme-rp-pt-2026-01-01-a-2026-06-30.pdf"', resp["Content-Disposition"],
        )
        texto = self._texto_pdf(resp.content)
        for esperado in ("Reporte de Movimientos de Inventario", "Entrada · PRODUCTO TERMINADO acme-rp", "Ana acme-rp", "01 feb 2026"):
            self.assertIn(esperado, texto)

        resp = self._get(self.a["usuario"], REPORTE_MOVIMIENTOS_EXPORTAR_URL, {**params, "formato": "XLSX"})
        self.assertEqual((resp.status_code, resp["Content-Type"]), (200, CONTENT_TYPE_XLSX))
        encabezado, filas = self._tabla_xlsx(resp.content, "Fecha")
        self.assertEqual(encabezado, [
            "Fecha", "Tipo", "Producto", "Almacén", "Ubicación", "Origen", "Folio", "SKU",
            "Cantidad", "Costo Total", "Usuario",
        ])
        self.assertEqual(len(filas), 2)
        self.assertEqual([f[COLUMNA_CANTIDAD_XLSX_MOVIMIENTOS] for f in filas], [2, 10])
        # Hora de México, sin zona (Excel no la guarda): 18:00 UTC = 12:00.
        self.assertEqual(filas[-1][0], datetime(2026, 2, 1, 12, 0))

    def test_movimientos_exporta_transferencias_y_detalle_almacen(self):
        # EC-820: la exportación usa el mismo cálculo, así que también los ve.
        a = self.a
        self._transferencia(a, a["almacen_norte"], a["almacen"], folio="TR-RP-EXP", cantidad="4")
        self._movimiento(a, "SALIDA", almacen=a["almacen"], cantidad="6")
        self._movimiento(a, "SALIDA", cantidad="7")  # sin almacén: fuera
        self._transferencia(self.b, self.b["almacen"], self.b["almacen_norte"], folio="TR-RP-EXP-B")
        for tipo, esperado in (("TRANSFERENCIA", [4]), ("SALIDA", [6])):
            json_filas = self._get(a["usuario"], REPORTE_MOVIMIENTOS_PERIODO_URL, {"tipo_movimiento": tipo}).json()["results"]
            self.assertEqual([Decimal(f["cantidad"]) for f in json_filas], esperado, tipo)
            resp = self._get(a["usuario"], REPORTE_MOVIMIENTOS_EXPORTAR_URL, {"tipo_movimiento": tipo, "formato": "xlsx"})
            _, filas = self._tabla_xlsx(resp.content, "Fecha")
            # El XLSX lleva ``cantidad_signed`` del JSON: sin filtro de almacén una
            # transferencia vale 0 (no entra al neto, 09c752c5) y una salida resta.
            self.assertEqual(
                [f[COLUMNA_CANTIDAD_XLSX_MOVIMIENTOS] for f in filas],
                [Decimal(f["cantidad_signed"]) for f in json_filas], tipo,
            )
            self.assertEqual({f[3] for f in filas}, {"PRODUCTO TERMINADO acme-rp"}, tipo)
            texto = self._texto_pdf(self._get(a["usuario"], REPORTE_MOVIMIENTOS_EXPORTAR_URL, {"tipo_movimiento": tipo}).content)
            # El PDF parte el nombre del almacén en dos líneas.
            self.assertIn("Playera acme-rp", texto)
            self.assertIn("PRODUCTO TERMINADO", texto)
            self.assertNotIn("globex-rp", texto)

    def test_validacion_igual_que_el_json(self):
        casos = (
            (REPORTE_EXISTENCIAS_EXPORTAR_URL, REPORTE_EXISTENCIAS_PERIODO_URL, {"fecha_inicio": ""}),
            (REPORTE_EXISTENCIAS_EXPORTAR_URL, REPORTE_EXISTENCIAS_PERIODO_URL, {"fecha_final": "2025-01-01"}),
            # Sin tipo ya no es 400 (son los cuatro, 6d640bc2); un tipo desconocido sí.
            (REPORTE_MOVIMIENTOS_EXPORTAR_URL, REPORTE_MOVIMIENTOS_PERIODO_URL, {"tipo_movimiento": "OTRO"}),
            (REPORTE_MOVIMIENTOS_EXPORTAR_URL, REPORTE_MOVIMIENTOS_PERIODO_URL, {"tipo_movimiento": "SALIDA", "fecha_final": ""}),
        )
        for exportar, json_url, params in casos:
            for formato in ("pdf", "xlsx"):
                resp = self._get(self.a["usuario"], exportar, {**params, "formato": formato})
                esperado = self._get(self.a["usuario"], json_url, params)
                self.assertEqual(resp.status_code, 400, (exportar, params))
                self.assertEqual(resp.json(), esperado.json(), (exportar, params))

    def test_existencias_sin_almacen_es_400(self):
        # Solo la exportación: el JSON sigue aceptando todos los almacenes.
        for params in ({}, {"almacen": ""}, {"almacen_id": "abc"}, {"formato": "xlsx"}):
            resp = self._get(self.a["usuario"], REPORTE_EXISTENCIAS_EXPORTAR_URL, params)
            self.assertEqual(resp.status_code, 400, params)
            self.assertEqual(list(resp.json()), ["almacen"], params)
        self.assertEqual(self._get(self.a["usuario"], REPORTE_EXISTENCIAS_PERIODO_URL).status_code, 200)
        # Las fechas se validan antes que el almacén, igual que en el JSON.
        resp = self._get(self.a["usuario"], REPORTE_EXISTENCIAS_EXPORTAR_URL, {"fecha_inicio": ""})
        self.assertEqual(list(resp.json()), ["fecha_inicio"])

    def test_formato_invalido_es_400(self):
        resp = self._get(
            self.a["usuario"], REPORTE_EXISTENCIAS_EXPORTAR_URL, {"formato": "csv", "almacen": self.a["almacen"].pk},
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("formato", resp.json())

    def test_aislamiento_por_empresa_y_sucursal(self):
        self._entrada_por_ajuste(self.a)
        # Empresa ajena: el almacén de A no abre el alcance de B.
        resp = self._get(self.b["usuario"], REPORTE_EXISTENCIAS_EXPORTAR_URL, {"formato": "xlsx", "almacen": self.a["almacen"].pk})
        _, filas = self._tabla_xlsx(resp.content, "SKU")
        self.assertEqual(filas, [])
        texto = self._texto_pdf(self._get(self.b["usuario"], REPORTE_EXISTENCIAS_EXPORTAR_URL, {"almacen": self.a["almacen"].pk}).content)
        self.assertIn("Sin existencias en el periodo.", texto)
        self.assertNotIn("acme-rp", texto.replace(f"Almacén #{self.a['almacen'].pk}", ""))
        # Misma empresa, sucursal sin acceso: el almacén norte no sale.
        resp = self._get(
            self.a["usuario"], REPORTE_EXISTENCIAS_EXPORTAR_URL, {"formato": "xlsx", "almacen": self.a["almacen_norte"].pk},
        )
        _, filas = self._tabla_xlsx(resp.content, "SKU")
        self.assertEqual(filas, [])
        # Movimientos de otra empresa.
        resp = self._get(
            self.b["usuario"], REPORTE_MOVIMIENTOS_EXPORTAR_URL,
            {"formato": "xlsx", "tipo_movimiento": "ENTRADA", "almacen": self.a["almacen"].pk},
        )
        _, filas = self._tabla_xlsx(resp.content, "Fecha")
        self.assertEqual(filas, [])
        texto = self._texto_pdf(self._get(
            self.b["usuario"], REPORTE_MOVIMIENTOS_EXPORTAR_URL, {"tipo_movimiento": "ENTRADA"},
        ).content)
        self.assertNotIn("acme-rp", texto)
        self.assertIn("globex-rp", texto)

    def test_muchas_filas_se_paginan_con_encabezado(self):
        variantes = [
            ProductoVariante(
                producto=self.a["producto"], empresa=self.a["empresa"], color=self.color, talla=self.talla,
                sku=f"acme-rp-X{i:03d}", precio_base="1",
            )
            for i in range(120)
        ]
        ProductoVariante.objects.bulk_create(variantes)
        Existencia.objects.bulk_create([
            Existencia(almacen=self.a["almacen"], producto=self.a["producto"], producto_variante=v, cantidad="1")
            for v in variantes
        ])
        resp = self._get(self.a["usuario"], REPORTE_EXISTENCIAS_EXPORTAR_URL, {"almacen": self.a["almacen"].pk})
        from pypdf import PdfReader
        import io
        paginas = PdfReader(io.BytesIO(resp.content)).pages
        self.assertGreater(len(paginas), 2)
        for pagina in paginas:
            texto = pagina.extract_text()
            self.assertIn("Exist. Final", texto)
            self.assertIn(f"de {len(paginas)}", texto)
        self.assertIn("acme-rp-X119", self._texto_pdf(resp.content))

    def test_xlsx_guarda_como_texto_lo_que_parece_formula(self):
        from openpyxl import load_workbook
        import io
        prefijos = ["=1+1", "+52 81", "-5", "@SUMA(A1)", "＠x", "#N/A"]
        producto = Producto.objects.create(
            tipo=_tipo_producto(), empresa=self.a["empresa"], nombre='=HYPERLINK("http://x","Ver")',
        )
        for i, sku in enumerate(prefijos):
            variante = ProductoVariante.objects.create(
                producto=producto, empresa=self.a["empresa"], color=self.color, talla=self.talla,
                sku=sku, precio_base="1",
            )
            Existencia.objects.create(almacen=self.a["almacen"], producto=producto, producto_variante=variante, cantidad=str(i))
        resp = self._get(
            self.a["usuario"], REPORTE_EXISTENCIAS_EXPORTAR_URL, {"formato": "xlsx", "almacen": self.a["almacen"].pk},
        )
        hoja = load_workbook(io.BytesIO(resp.content)).active
        celdas = {fila[0].value: fila for fila in hoja.iter_rows() if fila[0].value in prefijos}
        self.assertEqual(set(celdas), set(prefijos))
        for sku, fila in celdas.items():
            self.assertEqual((fila[0].value, fila[0].data_type), (sku, "s"))
            self.assertEqual((fila[1].value, fila[1].data_type), ('=HYPERLINK("http://x","Ver")', "s"))
            self.assertEqual(fila[5].data_type, "n")  # las cantidades siguen siendo números

    def test_accept_del_archivo_o_comodin_descarga_y_los_errores_salen_en_json(self):
        cliente = APIClient()
        cliente.force_authenticate(user=self.a["usuario"])
        base = {**PERIODO_REPORTE, "almacen": self.a["almacen"].pk}
        casos = (
            ("pdf", "application/pdf", "application/pdf"),
            ("xlsx", CONTENT_TYPE_XLSX, CONTENT_TYPE_XLSX),
            ("pdf", "*/*", "application/pdf"),
            ("xlsx", "application/json, text/plain, */*", CONTENT_TYPE_XLSX),
        )
        for formato, accept, esperado in casos:
            for url, extra in (
                (REPORTE_EXISTENCIAS_EXPORTAR_URL, {}),
                (REPORTE_MOVIMIENTOS_EXPORTAR_URL, {"tipo_movimiento": "ENTRADA"}),
            ):
                resp = cliente.get(url, {**base, **extra, "formato": formato}, HTTP_ACCEPT=accept)
                self.assertEqual((resp.status_code, resp["Content-Type"]), (200, esperado), (url, accept))
        # Un 400 pedido como PDF/XLSX sale en JSON.
        for accept in ("application/pdf", CONTENT_TYPE_XLSX):
            resp = cliente.get(REPORTE_EXISTENCIAS_EXPORTAR_URL, PERIODO_REPORTE, HTTP_ACCEPT=accept)
            self.assertEqual(resp.status_code, 400)
            self.assertEqual(resp["Content-Type"], "application/json")
            self.assertEqual(list(resp.json()), ["almacen"])

    def test_encabezado_no_muestra_nombres_de_otra_empresa(self):
        base = {"almacen": self.a["almacen"].pk}
        ajenos = {
            "empresa": self.b["empresa"].pk, "sucursal": self.b["matriz"].pk,
            "producto": self.b["producto"].pk, "producto_variante": self.b["variante"].pk,
        }
        # Cada filtro ajeno por separado (con alcance propio, el nombre se buscaría
        # en BD) y todos juntos (alcance vacío).
        for params in [{clave: valor} for clave, valor in ajenos.items()] + [ajenos]:
            resp = self._get(self.a["usuario"], REPORTE_EXISTENCIAS_EXPORTAR_URL, {**base, **params})
            self.assertEqual(resp.status_code, 200, params)
            texto = self._texto_pdf(resp.content)
            for nombre in ("globex-rp SA", "Norte globex-rp", "Matriz globex-rp", "Playera globex-rp", "globex-rp-AZ-M"):
                self.assertNotIn(nombre, texto, params)
            for clave, etiqueta in (
                ("empresa", "Empresa"), ("sucursal", "Sucursal"),
                ("producto", "Producto"), ("producto_variante", "Variante"),
            ):
                if clave in params:
                    self.assertIn(f"{etiqueta} #{params[clave]}", texto, params)
            resp = self._get(self.a["usuario"], REPORTE_EXISTENCIAS_EXPORTAR_URL, {**base, **params, "formato": "xlsx"})
            valores = {v for fila in self._hoja(resp.content).iter_rows(values_only=True) for v in fila if v}
            self.assertFalse({"globex-rp SA", "Matriz globex-rp", "Playera globex-rp", "globex-rp-AZ-M"} & valores, params)
        # Control: los propios sí se resuelven por nombre.
        texto = self._texto_pdf(self._get(self.a["usuario"], REPORTE_EXISTENCIAS_EXPORTAR_URL, {
            **base, "empresa": self.a["empresa"].pk, "sucursal": self.a["matriz"].pk,
            "producto": self.a["producto"].pk, "producto_variante": self.a["variante"].pk,
        }).content)
        for nombre in ("acme-rp SA", "Matriz acme-rp", "Playera acme-rp", "acme-rp-AZ-M"):
            self.assertIn(nombre, texto)


class PermisoYValidacionReportesPeriodoTests(ReportesPeriodoBase):
    """EC-822: los dos reportes por periodo (JSON y ``exportar/``) exigen
    ``R-CORE-REPORTES`` y validan ``almacen`` y las fechas con 400."""

    def _acciones(self):
        """``(nombre, url, params mínimos sin almacén)`` de las cuatro acciones."""
        tipo = {"tipo_movimiento": "ENTRADA"}
        return (
            ("existencias", REPORTE_EXISTENCIAS_PERIODO_URL, {}),
            ("movimientos", REPORTE_MOVIMIENTOS_PERIODO_URL, tipo),
            ("existencias/exportar", REPORTE_EXISTENCIAS_EXPORTAR_URL, {"formato": "xlsx"}),
            ("movimientos/exportar", REPORTE_MOVIMIENTOS_EXPORTAR_URL, {**tipo, "formato": "xlsx"}),
        )

    def _validos(self, tenant):
        """Params que dan 200 en cada acción (la exportación de existencias exige almacén)."""
        for nombre, url, params in self._acciones():
            yield nombre, url, {**params, "almacen": tenant["almacen"].pk}

    def _usuario(self, tenant, username, **extra):
        usuario = Usuario.objects.create(username=username, email=username, empresa=tenant["empresa"], **extra)
        usuario.sucursales.add(tenant["matriz"])
        return usuario

    def _assert_403(self, usuario):
        for nombre, url, params in self._validos(self.a):
            resp = self._get(usuario, url, params)
            self.assertEqual(resp.status_code, 403, nombre)
            self.assertIn("detail", resp.json(), nombre)

    # --- Permiso -----------------------------------------------------------------

    def test_sin_r_core_reportes_es_403_tambien_al_pedir_el_archivo(self):
        sin_permiso = self._usuario(self.a, "sin@acme-rp.test")
        self._assert_403(sin_permiso)
        cliente = APIClient()
        cliente.force_authenticate(user=sin_permiso)
        for url, extra in (
            (REPORTE_EXISTENCIAS_EXPORTAR_URL, {}),
            (REPORTE_MOVIMIENTOS_EXPORTAR_URL, {"tipo_movimiento": "ENTRADA"}),
        ):
            for accept in ("application/pdf", CONTENT_TYPE_XLSX):
                resp = cliente.get(
                    url, {**PERIODO_REPORTE, **extra, "almacen": self.a["almacen"].pk}, HTTP_ACCEPT=accept,
                )
                self.assertEqual((resp.status_code, resp["Content-Type"]), (403, "application/json"), (url, accept))

    def test_r_core_solo_no_basta(self):
        usuario = self._usuario(self.a, "core@acme-rp.test")
        self._dar_permisos(usuario, self.a["empresa"], "R-CORE", "R-WMS-EXISTENCIAS")
        self._assert_403(usuario)

    def test_deny_gana_al_rol(self):
        usuario = self.a["usuario"]
        UsuarioPermiso.objects.create(
            usuario=usuario, permiso=Permiso.objects.get(clave="R-CORE-REPORTES"), tipo=UsuarioPermiso.TIPO_DENY,
        )
        self._assert_403(usuario)

    def test_grant_directo_basta(self):
        usuario = self._usuario(self.a, "grant@acme-rp.test")
        UsuarioPermiso.objects.create(
            usuario=usuario, permiso=Permiso.objects.get(clave="R-CORE-REPORTES"), tipo=UsuarioPermiso.TIPO_GRANT,
        )
        for nombre, url, params in self._validos(self.a):
            self.assertEqual(self._get(usuario, url, params).status_code, 200, nombre)

    def test_superusuario_admin_y_usuario_con_el_codigo_pasan(self):
        admin = self._usuario(self.a, "admin@acme-rp.test", is_admin_empresa=True)
        for usuario in (self.superuser, admin, self.a["usuario"]):
            for nombre, url, params in self._validos(self.a):
                self.assertEqual(self._get(usuario, url, params).status_code, 200, (usuario.username, nombre))

    def test_sin_sesion_sigue_siendo_401(self):
        for nombre, url, params in self._validos(self.a):
            resp = APIClient().get(url, {**PERIODO_REPORTE, **params})
            self.assertEqual(resp.status_code, 401, nombre)

    def test_el_permiso_cuesta_consultas_fijas(self):
        """El permiso suma 1 consulta fija (overrides y roles en un UNION ALL, #1158) y nada más."""
        from inventarios.api.views import PermisoReportesInventario

        def consultas(url, params):
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self._get(self.a["usuario"], url, params).status_code, 200)
            return len(ctx.captured_queries)

        for nombre, url, params in self._validos(self.a):
            con_permiso = consultas(url, params)
            with mock.patch.object(PermisoReportesInventario, "has_permission", return_value=True):
                sin_permiso = consultas(url, params)
            self.assertEqual(con_permiso - sin_permiso, 1, nombre)

    # --- Almacén -------------------------------------------------------------------

    def test_almacen_invalido_es_400_con_la_clave_almacen(self):
        valido = self.a["almacen"].pk
        invalidos = (
            {"almacen": "abc"},
            {"almacen": "0"},
            {"almacen": "-1"},
            {"almacen_id": "abc"},
            {"almacen_id": "-1"},
            {"almacen": "abc", "almacen_id": valido},
            {"almacen": "1.5"},
            # Solo dígitos ASCII: ``int()`` aceptaría estos (``1_0`` → 10).
            {"almacen": "1_0"},
            {"almacen": "٣"},
            {"almacen": "+5"},
            {"almacen": "1.0"},
            {"almacen_id": "1_0"},
        )
        for nombre, url, params in self._acciones():
            for malo in invalidos:
                resp = self._get(self.a["usuario"], url, {**params, **malo})
                self.assertEqual(resp.status_code, 400, (nombre, malo))
                self.assertEqual(list(resp.json()), ["almacen"], (nombre, malo))

    def test_se_toma_el_primer_alias_no_vacio(self):
        for nombre, url, params in self._acciones():
            resp = self._get(self.a["usuario"], url, {**params, "almacen": "", "almacen_id": self.a["almacen"].pk})
            self.assertEqual(resp.status_code, 200, nombre)
        data = self._get(
            self.a["usuario"], REPORTE_EXISTENCIAS_PERIODO_URL, {"almacen": " ", "almacen_id": self.a["almacen"].pk},
        ).json()
        self.assertEqual((data["count"], data["filtros"]), (1, {"almacen_id": self.a["almacen"].pk}))
        # EC-829: solo espacios Unicode (`` ``) también es vacío y cede a ``almacen_id``.
        for nombre, url, params in self._acciones():
            resp = self._get(self.a["usuario"], url, {**params, "almacen": " ", "almacen_id": self.a["almacen"].pk})
            self.assertEqual(resp.status_code, 200, nombre)

    def test_almacen_ajeno_o_inexistente_sigue_siendo_200_vacio(self):
        # Movimientos de A en sus dos almacenes, para que un filtro que se
        # saltara el alcance sí tuviera filas que mostrar.
        self._entrada_por_ajuste(self.a)
        self._movimiento(self.a, almacen=self.a["almacen_norte"])
        self._movimiento(self.b, almacen=self.b["almacen"])
        tipo = {"tipo_movimiento": "ENTRADA"}
        for almacen in (self.b["almacen"].pk, self.a["almacen_norte"].pk, 999999):
            for url, extra in ((REPORTE_EXISTENCIAS_PERIODO_URL, {}), (REPORTE_MOVIMIENTOS_PERIODO_URL, tipo)):
                resp = self._get(self.a["usuario"], url, {**extra, "almacen": almacen})
                self.assertEqual(resp.status_code, 200, (url, almacen))
                data = resp.json()
                self.assertEqual((data["count"], data["results"]), (0, []), (url, almacen))
                self.assertEqual(data["filtros"]["almacen_id"], almacen, (url, almacen))
            # El archivo también sale vacío, en los dos formatos.
            for url, extra, encabezado, vacio in (
                (REPORTE_EXISTENCIAS_EXPORTAR_URL, {}, "SKU", "Sin existencias en el periodo."),
                (REPORTE_MOVIMIENTOS_EXPORTAR_URL, tipo, "Fecha", "Sin movimientos en el periodo."),
            ):
                params = {**extra, "almacen": almacen}
                resp = self._get(self.a["usuario"], url, {**params, "formato": "xlsx"})
                self.assertEqual(resp.status_code, 200, (url, almacen))
                _, filas = self._tabla_xlsx(resp.content, encabezado)
                self.assertEqual(filas, [], (url, almacen))
                resp = self._get(self.a["usuario"], url, {**params, "formato": "pdf"})
                self.assertEqual(resp.status_code, 200, (url, almacen))
                texto = self._texto_pdf(resp.content)
                self.assertIn(vacio, texto, (url, almacen))
                self.assertNotIn("globex-rp", texto, (url, almacen))
                self.assertNotIn("NORTE", texto, (url, almacen))

    # --- Fechas y filtros ------------------------------------------------------------

    def test_fecha_inexistente_es_400_no_500(self):
        no_existe = "no es una fecha válida: ese día no existe."
        casos = (
            ({"fecha_inicio": "2026-02-30"}, "fecha_inicio", f"fecha_inicio {no_existe}"),
            ({"fecha_final": "2026-13-01"}, "fecha_final", f"fecha_final {no_existe}"),
            # Formato equivocado: sigue el mensaje de siempre.
            ({"fecha_inicio": "abc"}, "fecha_inicio", "fecha_inicio es requerida con formato YYYY-MM-DD."),
        )
        for nombre, url, params in self._validos(self.a):
            for fechas, clave, mensaje in casos:
                resp = self._get(self.a["usuario"], url, {**params, **fechas})
                self.assertEqual(resp.status_code, 400, (nombre, fechas))
                self.assertEqual(resp.json(), {clave: [mensaje]}, (nombre, fechas))

    def test_filtros_de_existencias_con_una_sola_forma(self):
        # Con permiso pero sin sucursales: ningún almacén en alcance y sin filtro.
        sin_sucursal = Usuario.objects.create(
            username="sin-suc@acme-rp.test", email="sin-suc@acme-rp.test", empresa=self.a["empresa"],
        )
        self._dar_permisos(sin_sucursal, self.a["empresa"], "R-CORE-REPORTES")
        a_pk, b_pk = self.a["almacen"].pk, self.b["almacen"].pk
        for usuario, params, count, filtros in (
            (self.a["usuario"], {}, 1, {"almacen_id": None}),
            (self.a["usuario"], {"almacen": a_pk}, 1, {"almacen_id": a_pk}),
            (self.a["usuario"], {"almacen": b_pk}, 0, {"almacen_id": b_pk}),
            (sin_sucursal, {}, 0, {"almacen_id": None}),
        ):
            data = self._get(usuario, REPORTE_EXISTENCIAS_PERIODO_URL, params).json()
            self.assertEqual((data["count"], data["filtros"]), (count, filtros), (usuario.username, params))


class PartirTextoPdfTests(SimpleTestCase):
    """``_partir`` (EC-814): mismas líneas que el corte carácter por carácter
    anterior, sin su costo cuadrático."""

    @staticmethod
    def _partir_anterior(texto, fuente, ancho, tamano=8):
        from reportlab.lib.utils import simpleSplit
        from reportlab.pdfbase.pdfmetrics import stringWidth
        lineas = []
        for linea in simpleSplit(texto, fuente, tamano, ancho) or [texto]:
            while stringWidth(linea, fuente, tamano) > ancho and len(linea) > 1:
                corte = len(linea) - 1
                while corte > 1 and stringWidth(linea[:corte], fuente, tamano) > ancho:
                    corte -= 1
                lineas.append(linea[:corte])
                linea = linea[corte:]
            lineas.append(linea)
        return lineas

    def test_mismas_lineas_que_el_corte_anterior(self):
        from inventarios.services.reportes_exportacion import _partir
        casos = [
            "QA-5000-100-['S', 'L', 'F']",
            "SKU-" + "X1Y2Z3" * 60,
            "BOTA BORCEGUI DIELECTRICA CON CASCO DE POLIAMIDA " + "W" * 120 + " FIN",
            "Ñandú — ññññññññññññññññññññññññññññññññ",
            "corto",
            "",
            "MMMM",
        ]
        for texto in casos:
            for fuente in ("Helvetica", "Helvetica-Bold"):
                for ancho in (3, 20, 58.5, 120):
                    self.assertEqual(
                        _partir(texto, fuente, ancho), self._partir_anterior(texto, fuente, ancho), (texto, fuente, ancho),
                    )


class DetalleAlmacenSinUbicacionTests(TestCase):
    """EC-821: ``MovimientoInventarioDetalle.almacen`` en entradas/salidas
    manuales sobre existencias sin ubicación (haya o no ubicaciones en el
    almacén), su efecto en el reporte de movimientos y el backfill de OP."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme-da", razon_social="acme-da SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="ADA", nombre="acme-da")
        cls.otra = Empresa.objects.create(codigo="globex-da", razon_social="globex-da SA")
        cls.otra_suc = Sucursal.objects.create(empresa=cls.otra, codigo="GDA", nombre="globex-da")
        # APARTADOS: sin ubicaciones. TELAS: con ubicaciones y existencias sin ella.
        cls.sin_ubic = Almacen.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, codigo="DA-AP", nombre="APARTADOS acme-da",
        )
        cls.con_ubic = Almacen.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, codigo="DA-TE", nombre="TELAS acme-da",
        )
        cls.ubicacion = Ubicacion.objects.create(almacen=cls.con_ubic, pasillo="1")
        cls.almacen_otra = Almacen.objects.create(
            empresa=cls.otra, sucursal=cls.otra_suc, codigo="DA-GX", nombre="globex-da",
        )
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Tela acme-da")
        cls.admin = Usuario.objects.create(
            username="a@acme-da.test", email="a@acme-da.test", empresa=cls.empresa, is_admin_empresa=True,
        )
        cls.admin.sucursales.add(cls.sucursal)

    def setUp(self):
        for almacen in (self.sin_ubic, self.con_ubic):
            Existencia.objects.create(producto=self.producto, almacen=almacen, cantidad=Decimal("10"))
        Existencia.objects.create(
            producto=self.producto, almacen=self.con_ubic, ubicacion=self.ubicacion, cantidad=Decimal("10"),
        )

    def _post(self, tipo, almacen, **item):
        client = APIClient()
        client.force_authenticate(user=self.admin)
        resp = client.post(
            f"{OPERACIONES_URL}{tipo}/",
            {"almacen": almacen.pk, "items": [{"producto": self.producto.pk, "cantidad": "1", **item}]},
            format="json",
        )
        self.assertEqual(resp.status_code, 200, (tipo, resp.content))
        return MovimientoInventarioDetalle.objects.get(movimiento_inventario_id=resp.json()["movimiento_inventario_id"])

    # --- operación manual ---------------------------------------------------------

    def test_entrada_y_salida_sin_ubicacion_llenan_el_almacen(self):
        for almacen in (self.sin_ubic, self.con_ubic):
            for tipo in ("entrada", "salida"):
                d = self._post(tipo, almacen)
                self.assertEqual(
                    (d.almacen_id, d.ubicacion_origen_id, d.ubicacion_destino_id), (almacen.pk, None, None),
                    (almacen.codigo, tipo),
                )

    def test_con_ubicacion_tambien_llena_el_almacen(self):
        entrada = self._post("entrada", self.con_ubic, ubicacion=self.ubicacion.pk)
        salida = self._post("salida", self.con_ubic, ubicacion=self.ubicacion.pk)
        self.assertEqual((entrada.almacen_id, entrada.ubicacion_destino_id), (self.con_ubic.pk, self.ubicacion.pk))
        self.assertEqual((salida.almacen_id, salida.ubicacion_origen_id), (self.con_ubic.pk, self.ubicacion.pk))

    def test_ajuste_sin_ubicacion_no_cambia(self):
        # El almacén del ajuste sale de su cabecera (fuera de EC-821).
        self.assertIsNone(self._post("ajuste", self.sin_ubic).almacen_id)

    def test_salida_sin_ubicacion_aparece_en_el_reporte_con_su_almacen(self):
        self._post("salida", self.sin_ubic)
        client = APIClient()
        client.force_authenticate(user=self.admin)
        hoy = timezone.localdate().isoformat()
        for filtro in ({}, {"almacen": self.sin_ubic.pk}):
            data = client.get(
                REPORTE_MOVIMIENTOS_PERIODO_URL,
                {"fecha_inicio": hoy, "fecha_final": hoy, "tipo_movimiento": "SALIDA", **filtro},
            ).json()
            self.assertEqual(
                [(f["almacen_id"], f["almacen_codigo"], f["cantidad"]) for f in data["results"]],
                [(self.sin_ubic.pk, "DA-AP", "1.0000")], filtro,
            )

    # --- backfill (migración 0025) ---------------------------------------------

    def _renglon_op(self, folio):
        """Consumo de OP viejo: renglón sin ubicación ni almacén (SALIDA)."""
        op = OrdenProduccion.objects.create(empresa=self.empresa, sucursal=self.sucursal, folio_op=folio)
        mov = MovimientoInventario.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, usuario=self.admin, tipo_movimiento="SALIDA", op=op,
        )
        return op, MovimientoInventarioDetalle.objects.create(
            movimiento_inventario=mov, producto=self.producto, cantidad=Decimal("1"),
        )

    def _evento(self, id_registro, almacenes, accion="SALIDA", **payload):
        """Evento de existencias con un item por almacén del mismo producto."""
        items = [
            {"producto_id": self.producto.pk, "producto_variante_id": None, "almacen_id": a.pk, "ubicacion_id": None}
            for a in almacenes
        ]
        return AuditoriaEvento.objects.create(
            empresa=self.empresa, modulo="inventarios", accion=accion, tabla="existencias",
            id_registro=str(id_registro), antes_json={"items": items, **payload},
        )

    def _backfill(self, *detalles):
        import importlib

        from django.apps import apps

        migracion = importlib.import_module("inventarios.migrations.0025_backfill_detalle_almacen_op")
        with CaptureQueriesContext(connection) as ctx:
            migracion.backfill_almacen_op(apps, None)
        for d in detalles:
            d.refresh_from_db()
        return [d.almacen_id for d in detalles], len(ctx.captured_queries)

    def test_backfill_llena_solo_el_candidato_unico_de_la_empresa_y_sucursal(self):
        otra_suc = Sucursal.objects.create(empresa=self.empresa, codigo="ADN", nombre="acme-da norte")
        almacen_otra_suc = Almacen.objects.create(
            empresa=self.empresa, sucursal=otra_suc, codigo="DA-NT", nombre="NORTE acme-da",
        )
        casos = {}
        for nombre, almacenes in (
            ("unico", [self.sin_ubic]),
            ("ambiguo", [self.sin_ubic, self.con_ubic]),
            ("otra_empresa", [self.almacen_otra]),
            ("otra_sucursal", [almacen_otra_suc]),
        ):
            op, casos[nombre] = self._renglon_op(f"OP-DA-{nombre}")
            self._evento(op.pk, almacenes, op_id=op.pk)
        almacenes, _ = self._backfill(*casos.values())
        self.assertEqual(dict(zip(casos, almacenes)), {
            "unico": self.sin_ubic.pk, "ambiguo": None, "otra_empresa": None, "otra_sucursal": None,
        })

    def test_backfill_ignora_eventos_de_pedido_o_almacen_con_el_mismo_id(self):
        # ``id_registro`` lo comparten pedidos y almacenes: solo cuenta el
        # evento cuyo ``antes_json.op_id`` es la OP del movimiento.
        op, solo_ajeno = self._renglon_op("OP-DA-AJENO")
        self._evento(op.pk, [self.sin_ubic], pedido_id=op.pk)
        op2, con_ajeno = self._renglon_op("OP-DA-MIXTO")
        self._evento(op2.pk, [self.sin_ubic], op_id=op2.pk)
        self._evento(op2.pk, [self.con_ubic], pedido_id=op2.pk)
        self._evento(op2.pk, [self.con_ubic])  # operación manual: sin op_id
        almacenes, _ = self._backfill(solo_ajeno, con_ajeno)
        self.assertEqual(almacenes, [None, self.sin_ubic.pk])

    def test_backfill_fuera_de_ventana_o_sin_items_queda_null(self):
        op, lejano = self._renglon_op("OP-DA-LEJOS")
        ev = self._evento(op.pk, [self.sin_ubic], op_id=op.pk)
        AuditoriaEvento.objects.filter(pk=ev.pk).update(created_at=ev.created_at + timedelta(seconds=31))
        op2, sin_items = self._renglon_op("OP-DA-NULL")
        AuditoriaEvento.objects.create(
            empresa=self.empresa, modulo="inventarios", accion="SALIDA", tabla="existencias",
            id_registro=str(op2.pk), antes_json={"items": None, "op_id": op2.pk},
        )
        op3, otro_tipo = self._renglon_op("OP-DA-TIPO")
        self._evento(op3.pk, [self.sin_ubic], accion="ENTRADA", op_id=op3.pk)
        almacenes, _ = self._backfill(lejano, sin_items, otro_tipo)
        self.assertEqual(almacenes, [None, None, None])

    def test_backfill_consultas_constantes(self):
        def correr(n):
            MovimientoInventarioDetalle.objects.update(almacen=None)
            detalles = []
            for i in range(n):
                op, d = self._renglon_op(f"OP-DA-Q{n}-{i}")
                self._evento(op.pk, [self.sin_ubic], op_id=op.pk)
                detalles.append(d)
            almacenes, consultas = self._backfill(*detalles)
            self.assertEqual(almacenes, [self.sin_ubic.pk] * n)
            return consultas

        self.assertEqual(correr(1), correr(5))


class SuperusuarioAlmacenesUbicacionesTests(TestCase):
    """#1131: almacenes y ubicaciones del superusuario son solo los de su empresa activa."""

    @classmethod
    def setUpTestData(cls):
        cls.empresas = []
        for codigo in ("sua-a", "sua-b"):
            empresa = Empresa.objects.create(codigo=codigo, razon_social=f"{codigo} SA")
            sucursal = Sucursal.objects.create(empresa=empresa, codigo=codigo[-1].upper(), nombre=codigo)
            almacen = Almacen.objects.create(empresa=empresa, sucursal=sucursal, codigo=f"{codigo}-1", nombre=codigo)
            ubicacion = Ubicacion.objects.create(almacen=almacen, pasillo="1")
            cls.empresas.append((empresa, sucursal, almacen, ubicacion))
        cls.root = Usuario.objects.create(
            username="root-sua", email="root@sua.test", is_superuser=True, empresa=cls.empresas[0][0],
        )
        cls.sin_empresa = Usuario.objects.create(username="root-sua-0", email="root0@sua.test", is_superuser=True)

    def _get(self, user, url):
        client = APIClient()
        client.force_authenticate(user=user)
        return client.get(url)

    def test_lista_y_detalle_solo_de_la_empresa_activa(self):
        (_, _, alm_a, ubi_a), (_, _, alm_b, ubi_b) = self.empresas
        almacenes = self._get(self.root, "/api/v1/inventarios/almacenes/")
        self.assertEqual({f["id_almacen"] for f in almacenes.json()}, {alm_a.pk})
        ubicaciones = self._get(self.root, "/api/v1/inventarios/ubicaciones/")
        self.assertEqual({f["id_ubicacion"] for f in ubicaciones.json()}, {ubi_a.pk})
        self.assertEqual(self._get(self.root, f"/api/v1/inventarios/almacenes/{alm_b.pk}/").status_code, 404)
        self.assertEqual(self._get(self.root, f"/api/v1/inventarios/ubicaciones/{ubi_b.pk}/").status_code, 404)

    def test_sin_empresa_activa_no_ve_nada(self):
        for url in ("almacenes", "ubicaciones", "existencias", "movimientos"):
            resp = self._get(self.sin_empresa, f"/api/v1/inventarios/{url}/")
            self.assertEqual(resp.status_code, 200, url)
            datos = resp.json()
            self.assertEqual(datos["results"] if isinstance(datos, dict) else datos, [], url)

    def test_no_escribe_almacenes_en_otra_empresa(self):
        """El alcance se revisa antes de guardar: antes el alta respondía 403 pero el
        almacén quedaba creado en la otra empresa, y el PATCH lo movía a ella."""
        (emp_a, suc_a, alm_a, _), (emp_b, suc_b, _, _) = self.empresas
        client = APIClient()
        client.force_authenticate(user=self.root)
        url = "/api/v1/inventarios/almacenes/"
        resp = client.post(url, {"sucursal": suc_b.pk, "codigo": "sua-x", "nombre": "X"}, format="json")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"empresa": ["No tiene acceso a esta empresa"]})
        self.assertFalse(Almacen.objects.filter(codigo="sua-x").exists())
        resp = client.patch(f"{url}{alm_a.pk}/", {"sucursal": suc_b.pk}, format="json")
        self.assertEqual(resp.status_code, 400, resp.content)
        alm_a.refresh_from_db()
        self.assertEqual((alm_a.empresa_id, alm_a.sucursal_id), (emp_a.pk, suc_a.pk))
        resp = client.post(url, {"sucursal": suc_a.pk, "codigo": "sua-y", "nombre": "Y"}, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(resp.json()["empresa"], emp_a.pk)
        client.force_authenticate(user=self.sin_empresa)
        resp = client.post(url, {"sucursal": suc_a.pk, "codigo": "sua-z", "nombre": "Z"}, format="json")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertFalse(Almacen.objects.filter(codigo="sua-z").exists())


class OperacionInventarioEnBloqueTests(TestCase):
    """Entrada, salida y ajuste con las existencias en bloque: un solo bloqueo y un
    INSERT/UPDATE para todos los renglones, con la misma cuenta renglón por renglón que
    cuando cada uno consultaba su existencia (artículo repetido, salida sin existencia
    en la ubicación, la de menor id si hay dos, muestra/producto/variante aparte)."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="bloque-op", razon_social="Bloque SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="BLQ", nombre="bloque-op")
        cls.almacen = Almacen.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, codigo="BLQ-1", nombre="Bloque 1",
        )
        cls.u1, cls.u2, cls.u3 = (Ubicacion.objects.create(almacen=cls.almacen, pasillo=str(n)) for n in (1, 2, 3))
        color = Color.objects.create(nombre="Rojo bloque", codigo="RBQ", codigo_hex="#FF0000")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera bloque")
        cls.variantes = [
            ProductoVariante.objects.create(
                producto=cls.producto, empresa=cls.empresa, color=color, sku=f"BLQ-{n:03}", precio_base="1",
            )
            for n in range(30)
        ]
        cls.v0, cls.v1 = cls.variantes[:2]
        cls.muestra = VarianteProductoProduccion.objects.create(
            empresa=cls.empresa, nombre="Muestra bloque", sku="BLQ-MUE-01", color=color,
        )
        cls.admin = Usuario.objects.create(
            username="a@bloque-op.test", email="a@bloque-op.test", empresa=cls.empresa, is_admin_empresa=True,
        )
        cls.admin.sucursales.add(cls.sucursal)

    def _post(self, tipo, items, status=200, **extra):
        client = APIClient()
        client.force_authenticate(user=self.admin)
        resp = client.post(
            f"{OPERACIONES_URL}{tipo}/", {"almacen": self.almacen.pk, "items": items, **extra}, format="json",
        )
        self.assertEqual(resp.status_code, status, resp.content)
        return resp.json()

    def _renglon(self, variante, cantidad, ubicacion=None):
        renglon = {"producto": self.producto.pk, "producto_variante": variante.pk, "cantidad": str(cantidad)}
        if ubicacion:
            renglon["ubicacion"] = ubicacion.pk
        return renglon

    def _existencia(self, variante, ubicacion, cantidad):
        return Existencia.objects.create(
            producto=self.producto, producto_variante=variante, almacen=self.almacen, ubicacion=ubicacion,
            cantidad=Decimal(cantidad), stock=int(cantidad),
        )

    def _cantidad(self, ex):
        ex.refresh_from_db()
        return ex.cantidad, ex.stock

    def _detalles(self, data):
        return MovimientoInventarioDetalle.objects.filter(
            movimiento_inventario_id=data["movimiento_inventario_id"],
        ).order_by("id")

    def _consultas(self, tipo, items):
        with CaptureQueriesContext(connection) as ctx:
            self._post(tipo, items)
        return len(ctx.captured_queries)

    def test_consultas_constantes_sin_importar_los_renglones(self):
        # Calienta cachés y da de alta el costo de los 30 artículos (el costeo agrega dos
        # consultas fijas cuando hay artículos sin costo, sin importar cuántos).
        self._post("entrada", [self._renglon(v, 1, self.u3) for v in self.variantes])
        for tipo, lugar_uno, lugar_treinta in (
            ("entrada", self.u1, self.u2),  # existencias nuevas: un INSERT
            ("entrada", self.u1, self.u2),  # ya existen: un UPDATE
            ("salida", self.u1, self.u2),
            ("ajuste", self.u1, self.u2),
        ):
            una = self._consultas(tipo, [self._renglon(self.v0, 1, lugar_uno)])
            treinta = self._consultas(tipo, [self._renglon(v, 1, lugar_treinta) for v in self.variantes])
            self.assertEqual(una, treinta, tipo)
        self.assertEqual(Existencia.objects.filter(almacen=self.almacen, ubicacion=self.u2).count(), 30)

    def test_articulo_repetido_suma_sobre_la_misma_existencia(self):
        data = self._post("entrada", [self._renglon(self.v0, 2, self.u1), self._renglon(self.v0, 3, self.u1)])
        ex = Existencia.objects.get(almacen=self.almacen, producto_variante=self.v0, ubicacion=self.u1)
        self.assertEqual(self._cantidad(ex), (Decimal("5"), 5))
        self.assertEqual(
            [(r["id"], r["cantidad"], r["stock"]) for r in data["result"]],
            [(ex.pk, "2", 2), (ex.pk, "5.0000", 5)],
        )
        self.assertEqual(
            [(d.cantidad_antes, d.cantidad_despues, d.ubicacion_destino_id) for d in self._detalles(data)],
            [(Decimal("0"), Decimal("2"), self.u1.pk), (Decimal("2"), Decimal("5"), self.u1.pk)],
        )

    def test_entrada_actualiza_la_existente_y_crea_la_que_falta(self):
        ex = self._existencia(self.v0, self.u1, "10")
        antes = ex.fecha_actualizacion
        data = self._post("entrada", [self._renglon(self.v0, 4, self.u1), self._renglon(self.v1, 6, self.u1)])
        self.assertEqual(self._cantidad(ex), (Decimal("14"), 14))
        self.assertGreater(ex.fecha_actualizacion, antes)
        nueva = Existencia.objects.get(almacen=self.almacen, producto_variante=self.v1, ubicacion=self.u1)
        self.assertEqual((nueva.cantidad, nueva.stock, nueva.producto_id), (Decimal("6"), 6, self.producto.pk))
        self.assertIsNotNone(nueva.fecha_actualizacion)
        self.assertEqual([r["id"] for r in data["result"]], [ex.pk, nueva.pk])

    def test_dos_existencias_del_mismo_lugar_usa_la_de_menor_id(self):
        primera = self._existencia(self.v0, self.u1, "1")
        segunda = self._existencia(self.v0, self.u1, "1")
        self._post("entrada", [self._renglon(self.v0, 5, self.u1)])
        self.assertEqual((self._cantidad(primera), self._cantidad(segunda)), ((Decimal("6"), 6), (Decimal("1"), 1)))

    def test_salida_sin_existencia_en_la_ubicacion_sale_de_la_de_mayor_cantidad(self):
        en_u1 = self._existencia(self.v0, self.u1, "5")
        en_u2 = self._existencia(self.v0, self.u2, "8")
        # u3 no tiene: la primera sale de u2 (8 > 5); la segunda ya ve 5 y 5 y toma la de menor id.
        data = self._post("salida", [self._renglon(self.v0, 3, self.u3), self._renglon(self.v0, 1, self.u3)])
        self.assertEqual((self._cantidad(en_u1), self._cantidad(en_u2)), ((Decimal("4"), 4), (Decimal("5"), 5)))
        self.assertEqual([d.ubicacion_origen_id for d in self._detalles(data)], [self.u2.pk, self.u1.pk])
        self.assertFalse(Existencia.objects.filter(almacen=self.almacen, ubicacion=self.u3).exists())

    def test_salida_sin_ninguna_existencia_o_que_deja_negativo_no_escribe_nada(self):
        ex = self._existencia(self.v0, self.u1, "2")
        movimientos = MovimientoInventario.objects.count()
        self.assertEqual(
            self._post("salida", [self._renglon(self.v0, 1, self.u1), self._renglon(self.v0, 2, self.u1)], status=400),
            {"cantidad": "La operación deja stock negativo."},
        )
        self.assertEqual(
            self._post("salida", [self._renglon(self.v0, 1, self.u1), self._renglon(self.v1, 1, self.u1)], status=400),
            {"cantidad": "No hay existencia para realizar la salida."},
        )
        self.assertEqual(self._cantidad(ex), (Decimal("2"), 2))
        self.assertEqual(MovimientoInventario.objects.count(), movimientos)

    def test_ajuste_fija_la_cantidad_y_crea_la_que_falta(self):
        ex = self._existencia(self.v0, self.u1, "7")
        data = self._post(
            "ajuste", [self._renglon(self.v0, 3, self.u1), self._renglon(self.v1, 4, self.u1)],
            motivo="Conteo", motivo_clave="CONTEO",
        )
        self.assertEqual(self._cantidad(ex), (Decimal("3"), 3))
        nueva = Existencia.objects.get(almacen=self.almacen, producto_variante=self.v1, ubicacion=self.u1)
        self.assertEqual(nueva.cantidad, Decimal("4"))
        self.assertEqual(
            [(d.cantidad, d.cantidad_antes, d.cantidad_despues) for d in self._detalles(data)],
            [(Decimal("3"), Decimal("7"), Decimal("3")), (Decimal("4"), Decimal("0"), Decimal("4"))],
        )

    def test_muestra_producto_y_variante_llevan_existencias_aparte(self):
        renglones = [
            {"variante_produccion": self.muestra.pk, "cantidad": "2"},
            {"producto": self.producto.pk, "cantidad": "3"},
            self._renglon(self.v0, 4),
        ]
        self._post("entrada", renglones)
        self._post("entrada", renglones)
        filas = Existencia.objects.filter(almacen=self.almacen).order_by("id")
        self.assertEqual(
            [(e.variante_produccion_id, e.producto_variante_id, e.producto_id, e.cantidad) for e in filas],
            [
                (self.muestra.pk, None, None, Decimal("4")),
                (None, None, self.producto.pk, Decimal("6")),
                (None, self.v0.pk, self.producto.pk, Decimal("8")),
            ],
        )


class FilasDiferidasTests(SimpleTestCase):
    """#1660: ``len`` no arma nada, un tramo arma solo ese tramo y recorrerlas arma
    todas una vez (exportación y valuación las recorren más de una vez)."""

    def test_arma_solo_lo_que_se_pide(self):
        pedidos = []

        def armar(claves, todas):
            pedidos.append((list(claves), todas))
            return [f"fila-{c}" for c in claves]

        filas = reportes_periodo_mod.FilasDiferidas([3, 1, 2, 5], armar)
        self.assertEqual(len(filas), 4)
        self.assertEqual(pedidos, [])
        self.assertEqual(filas[1:3], ["fila-1", "fila-2"])
        self.assertEqual(filas[0], "fila-3")
        self.assertEqual(pedidos, [([1, 2], False), ([3], False)])
        self.assertEqual(list(filas), ["fila-3", "fila-1", "fila-2", "fila-5"])
        self.assertEqual(next(f for f in filas if f.endswith("2")), "fila-2")
        self.assertEqual(filas[-1], "fila-5")
        self.assertEqual(pedidos[2:], [([3, 1, 2, 5], True)])
        self.assertEqual(filas, ["fila-3", "fila-1", "fila-2", "fila-5"])


class ReportesPeriodoPaginaDiferidaTests(ReportesPeriodoBase):
    """#1660: el resumen, el ``count`` y el orden salen de todas las filas, pero solo
    se arman las de la página: los movimientos con sus subconsultas de documentos y
    las existencias con su producto y variante. Exportar sigue armándolas todas."""

    def setUp(self):
        self._entrada_por_recepcion(self.a, "REC-1660")
        self._entrada_por_ajuste(self.a)
        self._salida_por_despacho(self.a, "D-1660")
        self._transferencia(self.a, self.a["almacen"], self.a["almacen_norte"], "TR-1660")
        for dia in (1, 2, 3):
            self._movimiento(self.a, "SALIDA", fecha=_fecha_reporte(2026, 5, dia), almacen=self.a["almacen"])
        for i in range(4):
            variante = ProductoVariante.objects.create(
                producto=self.a["producto"], empresa=self.a["empresa"], color=self.color, talla=self.talla,
                sku=f"acme-rp-1660-{i}", precio_base="1",
            )
            Existencia.objects.create(
                almacen=self.a["almacen"], producto=self.a["producto"], producto_variante=variante, cantidad=i + 1,
            )

    def _por_paginas(self, url, params, page_size=2):
        filas, page = [], 1
        while True:
            resp = self._get(self.a["usuario"], url, {**params, "page": page, "page_size": page_size})
            self.assertEqual(resp.status_code, 200, resp.content)
            data = resp.json()
            filas += data["results"]
            if not data["next"]:
                return data, filas
            page += 1

    def test_paginas_iguales_al_reporte_de_una_vez(self):
        mov, exi = REPORTE_MOVIMIENTOS_PERIODO_URL, REPORTE_EXISTENCIAS_PERIODO_URL
        casos = [
            (mov, {}), (mov, {"ordering": "cantidad"}), (mov, {"ordering": "-tipo,sku"}),
            (mov, {"tipo_movimiento": "SALIDA"}), (mov, {"almacen": self.a["almacen"].pk}),
            (exi, {}), (exi, {"almacen": self.a["almacen"].pk}),
        ]
        for url, params in casos:
            with self.subTest(url=url, **params):
                completo = self._get(self.a["usuario"], url, {**params, "page_size": 1000}).json()
                self.assertGreater(completo["count"], 2)
                ultima, filas = self._por_paginas(url, params)
                self.assertEqual(filas, completo["results"])
                self.assertEqual((ultima["count"], ultima["resumen"]), (completo["count"], completo["resumen"]))

    def test_movimientos_arma_solo_las_filas_de_la_pagina(self):
        url = REPORTE_MOVIMIENTOS_PERIODO_URL
        with mock.patch.object(reportes_periodo_mod, "_fila_movimiento", wraps=reportes_periodo_mod._fila_movimiento) as fila:
            data = self._get(self.a["usuario"], url, {"page_size": 2}).json()
        self.assertGreater(data["count"], 2)
        self.assertEqual(fila.call_count, 2)
        with mock.patch.object(reportes_periodo_mod, "_fila_movimiento", wraps=reportes_periodo_mod._fila_movimiento) as fila:
            resp = self._get(self.a["usuario"], f"{url}exportar/", {"formato": "xlsx"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(fila.call_count, data["count"])

    def test_existencias_lee_solo_las_variantes_de_la_pagina(self):
        import re

        def ids_de_variantes(params):
            with CaptureQueriesContext(connection) as ctx:
                resp = self._get(self.a["usuario"], REPORTE_EXISTENCIAS_PERIODO_URL, params)
            self.assertEqual(resp.status_code, 200)
            leidas = [
                m.group(1).split(",") for q in ctx.captured_queries if q["sql"].startswith('SELECT "variantes_producto"')
                for m in [re.search(r'"variantes_producto"\."id" IN \(([^)]*)\)', q["sql"])] if m
            ]
            return resp.json()["count"], [len(ids) for ids in leidas]

        count, leidas = ids_de_variantes({"page_size": 2})
        self.assertGreater(count, 2)
        self.assertEqual(leidas, [2])
        self.assertEqual(ids_de_variantes({"page_size": 1000}), (count, [count]))



class MovimientosListadoServidorTests(TestCase):
    """EC-1038: ``movimientos/`` sobre el ledger en modo servidor (paginación opcional,
    filtros, búsqueda, orden, ``resumen/``, ``filtros/``), alcance por sucursal y
    códigos de lectura."""

    MX = ZoneInfo("America/Mexico_City")
    HOY = date(2026, 12, 7)

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="ml-1038", razon_social="ML SA")
        cls.s1 = Sucursal.objects.create(empresa=cls.empresa, codigo="ML1", nombre="Uno")
        cls.s2 = Sucursal.objects.create(empresa=cls.empresa, codigo="ML2", nombre="Dos")
        cls.a1 = Almacen.objects.create(empresa=cls.empresa, sucursal=cls.s1, codigo="MA1", nombre="Alfa")
        cls.a2 = Almacen.objects.create(empresa=cls.empresa, sucursal=cls.s1, codigo="MA2", nombre="Beta")
        cls.a3 = Almacen.objects.create(empresa=cls.empresa, sucursal=cls.s2, codigo="MA3", nombre="Gama")
        cls.u1 = Ubicacion.objects.create(almacen=cls.a1, pasillo="1")
        cls.u2 = Ubicacion.objects.create(almacen=cls.a2, pasillo="2")
        metro = UnidadMedida.objects.create(clave="m-1038", nombre="Metro")
        pieza = UnidadMedida.objects.create(clave="pz-1038", nombre="Pieza")
        color = Color.objects.create(nombre="Rojo", codigo="R38", codigo_hex="#ff0000")
        cls.tela = Producto.objects.create(
            tipo=_tipo_producto(), empresa=cls.empresa, nombre="Tela Oxford", unidad_medida=metro,
        )
        cls.prenda = Producto.objects.create(
            tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera", unidad_medida=pieza,
        )
        cls.variante = ProductoVariante.objects.create(
            producto=cls.prenda, empresa=cls.empresa, color=color, sku="PLY-1038-CH", precio_base="1",
        )
        cls.admin = Usuario.objects.create(
            username="ml-admin", email="ml-admin@x.test", first_name="Ana", last_name="Admin",
            empresa=cls.empresa, sucursal_default=cls.s1, is_admin_empresa=True,
        )
        cls.root = Usuario.objects.create(
            username="ml-root", email="ml-root@x.test", empresa=cls.empresa, is_superuser=True,
        )
        cls.lector = Usuario.objects.create(
            username="ml-lector", email="ml-lector@x.test", empresa=cls.empresa, sucursal_default=cls.s1,
        )
        # Usuario por defecto de las pruebas: común, con R-CONFIGURACION y sólo la sucursal 1
        # (el admin ve todas las sucursales de la empresa).
        cls.operador = Usuario.objects.create(
            username="ml-operador", email="ml-operador@x.test", empresa=cls.empresa, sucursal_default=cls.s1,
        )
        permiso, _ = Permiso.objects.get_or_create(clave="R-CONFIGURACION", defaults={"nombre": "R-CONFIGURACION"})
        UsuarioPermiso.objects.create(
            usuario=cls.operador, permiso=permiso, tipo=UsuarioPermiso.TIPO_GRANT, empresa=cls.empresa,
        )

        def mov(tipo, cuando, sucursal=None, **kwargs):
            m = MovimientoInventario.objects.create(
                empresa=cls.empresa, sucursal=sucursal or cls.s1, usuario=cls.admin, tipo_movimiento=tipo, **kwargs,
            )
            MovimientoInventario.objects.filter(pk=m.pk).update(fecha_movimiento=cuando)
            return m

        def aj():
            return AjusteInventario.objects.create(
                empresa=cls.empresa, sucursal=cls.s1, almacen=cls.a1, usuario=cls.admin, motivo="Conteo",
            )

        mx = cls.MX
        cls.m1 = mov("ENTRADA", datetime(2026, 12, 7, 0, 0, 30, tzinfo=mx), observaciones="llegó tela")
        MovimientoInventarioDetalle.objects.create(
            movimiento_inventario=cls.m1, almacen=cls.a1, producto=cls.tela, cantidad=Decimal("5"),
        )
        cls.m2 = mov("SALIDA", datetime(2026, 12, 6, 23, 59, 30, tzinfo=mx))
        MovimientoInventarioDetalle.objects.create(
            movimiento_inventario=cls.m2, ubicacion_origen=cls.u2, producto_variante=cls.variante, cantidad=Decimal("3"),
        )
        noviembre = datetime(2026, 11, 1, 10, 0, tzinfo=mx)
        cls.aj1, cls.aj2, cls.aj3 = aj(), aj(), aj()
        cls.m3 = mov("AJUSTE", noviembre, ajuste_inventario=cls.aj1)
        MovimientoInventarioDetalle.objects.create(
            movimiento_inventario=cls.m3, producto=cls.prenda, cantidad=Decimal("10"),
            cantidad_antes=Decimal("4"), cantidad_despues=Decimal("10"),
        )
        # Ajuste viejo sin antes/después: su delta sale de la bitácora.
        cls.m4 = mov("AJUSTE", noviembre, ajuste_inventario=cls.aj2)
        MovimientoInventarioDetalle.objects.create(
            movimiento_inventario=cls.m4, producto_variante=cls.variante, ubicacion_destino=cls.u1, cantidad=Decimal("8"),
        )
        AuditoriaEvento.objects.create(
            empresa=cls.empresa, usuario=cls.admin, modulo="inventarios", tabla="existencias", accion="AJUSTE",
            despues_json={"ajuste_id": cls.aj2.pk, "items": [
                {"producto_variante_id": cls.variante.pk, "ubicacion_id": cls.u1.pk, "delta": "-2"},
            ]},
        )
        # Ajuste viejo sin delta en ningún lado: no suma al volumen.
        cls.m5 = mov("AJUSTE", datetime(2026, 10, 1, 10, 0, tzinfo=mx), ajuste_inventario=cls.aj3)
        MovimientoInventarioDetalle.objects.create(
            movimiento_inventario=cls.m5, producto=cls.prenda, cantidad=Decimal("9"),
        )
        cls.tr = Transferencia.objects.create(
            empresa=cls.empresa, sucursal=cls.s1, almacen_origen=cls.a1, almacen_destino=cls.a2,
            folio="TR-1038", usuario=cls.admin,
        )
        cls.m6 = mov("TRANSFERENCIA", datetime(2026, 10, 15, 10, 0, tzinfo=mx), transferencia=cls.tr)
        MovimientoInventarioDetalle.objects.create(movimiento_inventario=cls.m6, cantidad=Decimal("7"))
        cls.m7 = mov("ENTRADA", datetime(2026, 10, 20, 10, 0, tzinfo=mx), sucursal=cls.s2)
        MovimientoInventarioDetalle.objects.create(
            movimiento_inventario=cls.m7, almacen=cls.a3, producto=cls.tela, cantidad=Decimal("1"),
        )
        otra = Empresa.objects.create(codigo="ml-otra", razon_social="Otra SA")
        otra_suc = Sucursal.objects.create(empresa=otra, codigo="MLO", nombre="Otra")
        cls.ajeno = MovimientoInventario.objects.create(
            empresa=otra, sucursal=otra_suc, usuario=cls.admin, tipo_movimiento="ENTRADA",
        )

    def _api(self, user=None):
        api = APIClient()
        api.force_authenticate(user or self.operador)
        return api

    def _get(self, url="", user=None, **params):
        return self._api(user).get(f"{MOVIMIENTOS_URL}{url}", params)

    def _ids(self, user=None, **params):
        resp = self._get(user=user, **params)
        self.assertEqual(resp.status_code, 200, resp.content)
        datos = resp.json()
        return [f["id"] for f in (datos["results"] if isinstance(datos, dict) else datos)]

    def _otorgar(self, usuario, clave):
        permiso, _ = Permiso.objects.get_or_create(clave=clave, defaults={"nombre": clave})
        UsuarioPermiso.objects.create(
            usuario=usuario, permiso=permiso, tipo=UsuarioPermiso.TIPO_GRANT, empresa=self.empresa,
        )

    # --- forma ---------------------------------------------------------------

    def test_sin_limit_arreglo_plano_de_todo_el_ledger_visible_mas_reciente_primero(self):
        resp = self._get()
        self.assertIsInstance(resp.json(), list)
        self.assertEqual(
            [f["id"] for f in resp.json()],
            [self.m1.pk, self.m2.pk, self.m4.pk, self.m3.pk, self.m6.pk, self.m5.pk],
        )

    def test_con_limit_sobre_paginado(self):
        datos = self._get(limit=2).json()
        self.assertEqual(set(datos), {"count", "next", "previous", "results"})
        self.assertEqual(datos["count"], 6)
        self.assertEqual([f["id"] for f in datos["results"]], [self.m1.pk, self.m2.pk])
        self.assertIsNotNone(datos["next"])
        self.assertEqual(self._ids(limit=2, offset=4), [self.m6.pk, self.m5.pk])

    def test_fila_ligera_y_completa_sin_json_ni_datos_de_conexion(self):
        ligera = self._get(vista="lista", limit=1).json()["results"][0]
        self.assertEqual(set(ligera), {
            "id", "tipo_movimiento", "fecha_movimiento", "usuario", "usuario_nombre", "sucursal",
            "sucursal_nombre", "almacen_origen", "almacen_origen_nombre", "almacen_destino",
            "almacen_destino_nombre", "origen_tipo", "origen_folio", "renglones",
        })
        self.assertEqual(
            (ligera["almacen_destino_nombre"], ligera["usuario_nombre"], ligera["origen_folio"], ligera["renglones"]),
            ("Alfa", "Ana Admin", f"MOV-{self.m1.pk}", 1),
        )
        completa = self._get(limit=1).json()["results"][0]
        self.assertTrue(set(ligera) < set(completa))
        self.assertEqual(completa["observaciones"], "llegó tela")
        for campo in ("antes_json", "despues_json", "ip", "user_agent"):
            self.assertNotIn(campo, completa)
        transferencia = next(f for f in self._get(vista="lista").json() if f["id"] == self.m6.pk)
        self.assertEqual(
            (transferencia["origen_tipo"], transferencia["origen_folio"],
             transferencia["almacen_origen_nombre"], transferencia["almacen_destino_nombre"]),
            ("TRANSFERENCIA", "TR-1038", "Alfa", "Beta"),
        )

    # --- filtros ---------------------------------------------------------------

    def test_filtros(self):
        casos = {
            "tipo": ({"tipo": "AJUSTE,TRANSFERENCIA"}, [self.m4, self.m3, self.m6, self.m5]),
            "usuario propio": ({"usuario": self.admin.pk}, [self.m1, self.m2, self.m4, self.m3, self.m6, self.m5]),
            "usuario ajeno": ({"usuario": self.lector.pk}, []),
            "almacen de origen o destino": ({"almacen": self.a2.pk}, [self.m2, self.m6]),
            "almacen de ajuste y entrada": ({"almacen": self.a1.pk}, [self.m1, self.m4, self.m3, self.m6, self.m5]),
            "un día de México": ({"fecha_desde": "2026-12-07", "fecha_hasta": "2026-12-07"}, [self.m1]),
            "desde": ({"fecha_desde": "2026-12-06"}, [self.m1, self.m2]),
            "hasta": ({"fecha_hasta": "2026-10-31"}, [self.m6, self.m5]),
        }
        for nombre, (params, esperados) in casos.items():
            with self.subTest(nombre):
                self.assertEqual(self._ids(**params), [m.pk for m in esperados])
        self.assertEqual(self._ids(self.root, sucursal=self.s2.pk), [self.m7.pk])

    def test_acciones_validan_los_parametros_que_ignoran(self):
        """``ordering``, ``vista``, ``limit`` y ``offset`` no aplican en resumen//filtros/: válidos se
        ignoran (misma respuesta), inválidos → 400 como en el listado."""
        for accion in ("resumen/", "filtros/",):
            base = self._get(accion).json()
            base.pop("generado_en", None)
            for nombre, valor in {"ordering": "nope", "vista": "x", "limit": "abc", "offset": "-1"}.items():
                with self.subTest(accion=accion, nombre=nombre):
                    resp = self._get(accion, **{nombre: valor})
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertIn(nombre, resp.json())
            validos = self._get(accion, ordering="-fecha", vista="lista", limit="5", offset="1").json()
            validos.pop("generado_en", None)
            self.assertEqual(validos, base)

    def test_un_nombre_desconocido_es_400_en_listado_resumen_y_filtros(self):
        """#1708: ``?tipos=`` (por ``tipo``) o ``?page=`` (por ``offset``) se ignoraban con 200
        y la respuesta parecía filtrada. Ahora 400 ``{"parametros": [...]}`` con el mismo
        conjunto en las tres rutas; ``format`` pasa; el 403 va antes; el detalle no cambia."""
        soportados = (
            "Soportados: almacen, fecha_desde, fecha_hasta, limit, offset, ordering, search, sucursal, "
            "tipo, usuario, vista."
        )
        for accion in ("", "resumen/", "filtros/"):
            for nombre in ("tipos", "page"):
                with self.subTest(accion=accion, nombre=nombre):
                    resp = self._get(accion, **{nombre: "2"})
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertEqual(resp.json(), {"parametros": [f"Parámetros no soportados: {nombre}. {soportados}"]})
                    # Sin el código de lectura, el 403 antes que el 400.
                    self.assertEqual(self._get(accion, user=self.lector, **{nombre: "2"}).status_code, 403)
            with self.subTest(accion=accion, nombre="format"):
                self.assertEqual(self._get(accion, format="json").status_code, 200)
            with self.subTest(accion=accion, nombre="nombre y valor inválidos"):
                self.assertEqual(list(self._get(accion, tipos="X", tipo="X").json()), ["parametros"])
        for ruta in (f"{self.m1.pk}/", f"{self.m1.pk}/detalles/", f"formal/{self.m1.pk}/detalles/"):
            with self.subTest(ruta):
                self.assertEqual(self._get(ruta, tipos="AJUSTE", page="2").status_code, 200)

    def test_los_parametros_que_manda_el_front_pasan(self):
        """#1708: la tabla (filtros, ``search``, ``ordering``, ``vista`` y página), las tarjetas
        (los mismos criterios sin ``ordering``) y ``filtros/`` (sin parámetros) del front."""
        criterios = {
            "tipo": "AJUSTE,ENTRADA", "usuario": self.admin.pk, "almacen": self.a1.pk, "sucursal": self.s1.pk,
            "fecha_desde": "2026-10-01", "fecha_hasta": "2026-12-07", "search": "ana",
        }
        tabla = self._get(**criterios, ordering="-fecha_movimiento,-id", vista="lista", limit=25, offset=0)
        self.assertEqual(tabla.status_code, 200, tabla.content)
        self.assertEqual([f["id"] for f in tabla.json()["results"]], [self.m1.pk, self.m4.pk, self.m3.pk, self.m5.pk])
        self.assertEqual(self._get("resumen/", **criterios).json()["total"], 4)
        self.assertEqual(self._get("filtros/").status_code, 200)

    def test_offset_sin_limit_se_valida_y_se_ignora(self):
        self.assertEqual(self._get(offset="-1").status_code, 400)
        self.assertEqual(self._get(offset="x").status_code, 400)
        resp = self._get(offset="2")
        self.assertIsInstance(resp.json(), list)
        self.assertEqual([f["id"] for f in resp.json()], [f["id"] for f in self._get().json()])

    def test_parametros_invalidos_son_400(self):
        casos = {
            "tipo": "XYZ", "usuario": "abc", "almacen": "0", "sucursal": "-1", "fecha_desde": "2026-13-01",
            "limit": "0", "offset": "-1", "vista": "completa", "ordering": "nope",
        }
        for nombre, valor in casos.items():
            with self.subTest(nombre):
                # ``offset`` sólo cuenta con ``limit`` (``PaginacionOpcionalLimitOffset``).
                extra = {"limit": "2"} if nombre == "offset" else {}
                resp = self._get(**{nombre: valor}, **extra)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn(nombre, resp.json())
        resp = self._get(fecha_desde="2026-12-07", fecha_hasta="2026-12-01")
        self.assertEqual(resp.status_code, 400)
        for accion in ("resumen/", "filtros/"):
            with self.subTest(accion):
                self.assertEqual(self._get(accion, tipo="X").status_code, 400)

    # --- búsqueda y orden ------------------------------------------------------

    def test_busqueda(self):
        casos = {
            "folio del documento": ("tr-1038", [self.m6]),
            "folio sintético": (f"MOV-{self.m1.pk}", [self.m1]),
            "sku de un renglón": ("PLY-1038", [self.m2, self.m4]),
            "producto de un renglón": ("oxford", [self.m1]),
            "observaciones": ("llegó", [self.m1]),
            "usuario y tipo de palabra": ("ana tr-1038", [self.m6]),
        }
        for nombre, (texto, esperados) in casos.items():
            with self.subTest(nombre):
                self.assertEqual(self._ids(search=texto), [m.pk for m in esperados])

    def test_la_busqueda_no_toca_el_detalle(self):
        for ruta in (f"{self.m1.pk}/", f"{self.m1.pk}/detalles/", f"formal/{self.m1.pk}/detalles/"):
            with self.subTest(ruta):
                resp = self._get(ruta, search="no-existe", ordering="nope", tipo="SALIDA")
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.json()["id"], self.m1.pk)

    def test_orden_con_desempate_por_id(self):
        # m3 y m4 tienen la misma fecha: el id desempata en la dirección del primer campo.
        self.assertEqual(
            self._ids(ordering="fecha"),
            [self.m5.pk, self.m6.pk, self.m3.pk, self.m4.pk, self.m2.pk, self.m1.pk],
        )
        self.assertEqual(
            self._ids(ordering="-fecha_movimiento"),
            [self.m1.pk, self.m2.pk, self.m4.pk, self.m3.pk, self.m6.pk, self.m5.pk],
        )
        # Sin almacén de origen ordena el de destino (m1: Alfa); luego tipo e id.
        self.assertEqual(
            self._ids(ordering="almacen_nombre,tipo_movimiento"),
            [self.m3.pk, self.m4.pk, self.m5.pk, self.m1.pk, self.m6.pk, self.m2.pk],
        )

    # --- resumen/ y filtros/ ---------------------------------------------------

    def _resumen(self, user=None, **params):
        with mock.patch("django.utils.timezone.localdate", return_value=self.HOY):
            resp = self._get("resumen/", user=user, **params)
        self.assertEqual(resp.status_code, 200, resp.content)
        datos = resp.json()
        datos.pop("generado_en")
        return datos

    def test_resumen_sobre_todo_el_filtro(self):
        self.assertEqual(self._resumen(), {
            "total": 6,
            "hoy": 1,  # m1 a las 00:00:30 de hoy en México; m2 a las 23:59:30 de ayer no
            "ajustes": 3,
            "precision": "50.00",
            "volumen": [
                {"unidad": "m-1038", "cantidad": "5.0000"},
                # 3 de la salida + |10 − 4| del ajuste + |−2| de la bitácora; el ajuste sin delta no suma
                {"unidad": "pz-1038", "cantidad": "11.0000"},
                {"unidad": None, "cantidad": "7.0000"},
            ],
        })

    def test_resumen_respeta_filtros_y_busqueda(self):
        self.assertEqual(self._resumen(tipo="ENTRADA")["total"], 1)
        datos = self._resumen(search="PLY-1038")
        self.assertEqual((datos["total"], datos["ajustes"], datos["precision"]), (2, 1, "50.00"))
        self.assertEqual(self._resumen(self.root)["total"], 7)

    def test_delta_de_la_bitacora_cuenta_una_vez_por_llave(self):
        # Un segundo renglón viejo de m4 con la misma variante y ubicación: la bitácora
        # tiene un solo item (−2) para esa llave, así que pz sigue en 11 y no en 13.
        MovimientoInventarioDetalle.objects.create(
            movimiento_inventario=self.m4, producto_variante=self.variante, ubicacion_destino=self.u1,
            cantidad=Decimal("8"),
        )
        volumen = {v["unidad"]: v["cantidad"] for v in self._resumen()["volumen"]}
        self.assertEqual(volumen["pz-1038"], "11.0000")

    def test_resumen_del_conjunto_vacio(self):
        self.assertEqual(self._resumen(fecha_desde="2030-01-01"), {
            "total": 0, "hoy": 0, "ajustes": 0, "precision": "100.00", "volumen": [],
        })

    def test_filtros_presentes_con_filtros_y_sin_busqueda(self):
        datos = self._get("filtros/", search="no-existe").json()
        self.assertEqual(datos["tipos"], ["ENTRADA", "SALIDA", "AJUSTE", "TRANSFERENCIA"])
        self.assertEqual(datos["usuarios"], [{"id": self.admin.pk, "nombre": "Ana Admin"}])
        self.assertEqual(datos["almacenes"], [{"id": self.a1.pk, "nombre": "Alfa"}, {"id": self.a2.pk, "nombre": "Beta"}])
        # #1707: las sucursales presentes, como en ubicaciones; el operador solo ve S1.
        self.assertEqual(datos["sucursales"], [{"id": self.s1.pk, "nombre": "Uno"}])
        self.assertEqual(
            self._get("filtros/", user=self.admin).json()["sucursales"],
            [{"id": self.s2.pk, "nombre": "Dos"}, {"id": self.s1.pk, "nombre": "Uno"}],
        )
        datos = self._get("filtros/", tipo="SALIDA").json()
        self.assertEqual((datos["tipos"], datos["almacenes"]), (["SALIDA"], [{"id": self.a2.pk, "nombre": "Beta"}]))
        self.assertEqual(self._get("filtros/", user=self.admin, sucursal=self.s2.pk).json()["sucursales"],
                         [{"id": self.s2.pk, "nombre": "Dos"}])

    # --- alcance ---------------------------------------------------------------

    def test_sucursal_no_permitida_no_se_ve_ni_en_el_detalle(self):
        self.assertNotIn(self.m7.pk, self._ids())
        for ruta in (f"{self.m7.pk}/", f"{self.m7.pk}/detalles/", f"formal/{self.m7.pk}/detalles/"):
            with self.subTest(ruta):
                self.assertEqual(self._get(ruta).status_code, 404)
        self.assertIn(self.m7.pk, self._ids(self.root))
        self.assertEqual(self._get(f"{self.m7.pk}/", user=self.root).status_code, 200)

    def test_admin_ve_todas_las_sucursales_y_el_comun_solo_las_permitidas(self):
        # Admin con ``sucursal_default`` = S1 y sin M2M: ve el movimiento de S2, como en Traspasos.
        self.assertIn(self.m7.pk, self._ids(self.admin))
        self.assertEqual(self._resumen(self.admin)["total"], 7)
        for ruta in (f"{self.m7.pk}/", f"{self.m7.pk}/detalles/", f"formal/{self.m7.pk}/detalles/"):
            with self.subTest(ruta):
                self.assertEqual(self._get(ruta, user=self.admin).status_code, 200)
        self.assertIn({"id": self.a3.pk, "nombre": "Gama"}, self._get("filtros/", user=self.admin).json()["almacenes"])
        # El usuario común limitado a S1, no.
        self.assertNotIn(self.m7.pk, self._ids())
        self.assertEqual(self._resumen()["total"], 6)
        self.assertEqual(self._get(f"{self.m7.pk}/").status_code, 404)

    def test_otra_empresa_no_se_ve(self):
        self.assertNotIn(self.ajeno.pk, self._ids(self.root))
        self.assertEqual(self._get(f"{self.ajeno.pk}/", user=self.root).status_code, 404)

    # --- códigos de lectura ----------------------------------------------------

    def test_sin_codigo_403_en_todas_las_lecturas(self):
        for ruta in ("", "resumen/", "filtros/", f"{self.m1.pk}/", f"{self.m1.pk}/detalles/", f"formal/{self.m1.pk}/detalles/"):
            with self.subTest(ruta):
                self.assertEqual(self._get(ruta, user=self.lector).status_code, 403)

    def test_auxiliar_exige_reportes(self):
        # #1704: el kardex con el código de los demás reportes de inventario.
        for usuario in (self.lector, self.operador):  # R-CONFIGURACION no basta
            with self.subTest(usuario.username):
                self.assertEqual(self._get("auxiliar/", user=usuario).status_code, 403)
        self._otorgar(self.lector, "R-CORE-REPORTES")
        self.assertNotEqual(self._get("auxiliar/", user=self.lector).status_code, 403)
        self.assertNotEqual(self._get("auxiliar/", user=self.admin).status_code, 403)

    def test_configuracion_abre_listado_resumen_filtros_y_detalle(self):
        self._otorgar(self.lector, "R-CONFIGURACION")
        for ruta in ("", "resumen/", "filtros/", f"{self.m1.pk}/", f"formal/{self.m1.pk}/detalles/"):
            with self.subTest(ruta):
                self.assertEqual(self._get(ruta, user=self.lector).status_code, 200)
        # Sin ser admin, también lo acota su sucursal.
        self.assertNotIn(self.m7.pk, self._ids(self.lector))

    def test_codigos_de_quien_abre_el_detalle_no_abren_el_listado(self):
        for clave in ("R-CRM-PEDIDOS", "R-COMPRAS-OC", "R-WMS-PICKING", "R-CORE", "R-CORE-REPORTES"):
            with self.subTest(clave):
                usuario = Usuario.objects.create(
                    username=f"ml-{clave}", email=f"ml-{clave}@x.test", empresa=self.empresa, sucursal_default=self.s1,
                )
                self._otorgar(usuario, clave)
                for ruta in (f"{self.m1.pk}/", f"{self.m1.pk}/detalles/", f"formal/{self.m1.pk}/detalles/"):
                    self.assertEqual(self._get(ruta, user=usuario).status_code, 200, ruta)
                for ruta in ("", "resumen/", "filtros/"):
                    self.assertEqual(self._get(ruta, user=usuario).status_code, 403, ruta)

    # --- consultas -------------------------------------------------------------

    def test_las_consultas_no_crecen_con_la_pagina(self):
        def consultas(**params):
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self._get(**params).status_code, 200)
            return len(ctx.captured_queries)

        self.assertEqual(consultas(limit=1, vista="lista"), consultas(limit=6, vista="lista"))
        self.assertEqual(consultas(limit=1), consultas(limit=6))
        with mock.patch("django.utils.timezone.localdate", return_value=self.HOY):
            # Permisos, sucursales del usuario, totales, volumen, ajustes viejos y su bitácora.
            self.assertLessEqual(consultas(url="resumen/"), 6)


UBICACIONES_URL = "/api/v1/inventarios/ubicaciones/"


class UbicacionesListadoServidorTests(TestCase):
    """EC-1038: ``ubicaciones/`` en modo servidor, el arreglo de los formularios
    (``?almacen=&estatus=ACTIVO`` sin ``limit``), alcance y códigos de lectura."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="ub-1038", razon_social="UB SA")
        cls.s1 = Sucursal.objects.create(empresa=cls.empresa, codigo="UB1", nombre="Uno")
        cls.s2 = Sucursal.objects.create(empresa=cls.empresa, codigo="UB2", nombre="Dos")
        cls.a1 = Almacen.objects.create(empresa=cls.empresa, sucursal=cls.s1, codigo="UA1", nombre="Alfa")
        cls.a2 = Almacen.objects.create(empresa=cls.empresa, sucursal=cls.s1, codigo="UA2", nombre="Beta")
        cls.a3 = Almacen.objects.create(empresa=cls.empresa, sucursal=cls.s2, codigo="UA3", nombre="Gama")
        crear = Ubicacion.objects.create
        cls.u1 = crear(almacen=cls.a1, pasillo="A", rack="01", estatus="ACTIVO", tipo_ubicacion="PICKING")
        cls.u2 = crear(almacen=cls.a1, pasillo="A", rack="02", estatus="INACTIVO")
        cls.u3 = crear(almacen=cls.a2, pasillo="B", rack="01", estatus="ACTIVO")
        cls.u4 = crear(almacen=cls.a3, pasillo="C", rack="01", estatus="ACTIVO")
        # Mismo ``created_at`` para probar el desempate por ``id_ubicacion``.
        Ubicacion.objects.filter(pk__in=[cls.u1.pk, cls.u2.pk, cls.u3.pk, cls.u4.pk]).update(
            created_at=datetime(2026, 12, 1, 10, 0, tzinfo=dt_timezone.utc),
        )
        otra = Empresa.objects.create(codigo="ub-otra", razon_social="Otra SA")
        otra_suc = Sucursal.objects.create(empresa=otra, codigo="UBO", nombre="Otra")
        cls.ajena = crear(almacen=Almacen.objects.create(empresa=otra, sucursal=otra_suc, codigo="UAO", nombre="Ajeno"))
        cls.admin = Usuario.objects.create(
            username="ub-admin", email="ub-admin@x.test", empresa=cls.empresa, sucursal_default=cls.s1,
            is_admin_empresa=True,
        )
        cls.root = Usuario.objects.create(username="ub-root", email="ub-root@x.test", empresa=cls.empresa, is_superuser=True)
        cls.lector = Usuario.objects.create(
            username="ub-lector", email="ub-lector@x.test", empresa=cls.empresa, sucursal_default=cls.s1,
        )
        # Usuario por defecto: común, con R-CONFIGURACION y solo la sucursal 1 (el admin
        # ve todas las de la empresa, #1706).
        cls.operador = Usuario.objects.create(
            username="ub-operador", email="ub-operador@x.test", empresa=cls.empresa, sucursal_default=cls.s1,
        )
        permiso, _ = Permiso.objects.get_or_create(clave="R-CONFIGURACION", defaults={"nombre": "R-CONFIGURACION"})
        UsuarioPermiso.objects.create(
            usuario=cls.operador, permiso=permiso, tipo=UsuarioPermiso.TIPO_GRANT, empresa=cls.empresa,
        )

    def _get(self, url="", user=None, **params):
        api = APIClient()
        api.force_authenticate(user or self.operador)
        return api.get(f"{UBICACIONES_URL}{url}", params)

    def _ids(self, user=None, **params):
        resp = self._get(user=user, **params)
        self.assertEqual(resp.status_code, 200, resp.content)
        datos = resp.json()
        return [f["id_ubicacion"] for f in (datos["results"] if isinstance(datos, dict) else datos)]

    def test_formularios_reciben_el_arreglo_de_siempre_filtrado(self):
        resp = self._get(almacen=self.a1.pk, estatus="ACTIVO")
        self.assertIsInstance(resp.json(), list)
        self.assertEqual([f["id_ubicacion"] for f in resp.json()], [self.u1.pk])
        fila = resp.json()[0]
        self.assertEqual((fila["almacen_nombre"], fila["nombre_completo"]), ("Alfa", "Alfa - A-01--"))

    def test_sin_limit_todas_las_visibles_y_con_limit_sobre(self):
        # Sucursal 1 para el operador; el desempate es ``-id_ubicacion``.
        self.assertEqual(self._ids(), [self.u3.pk, self.u2.pk, self.u1.pk])
        self.assertEqual(self._ids(self.root), [self.u4.pk, self.u3.pk, self.u2.pk, self.u1.pk])
        datos = self._get(limit=2, vista="lista").json()
        self.assertEqual((datos["count"], [f["id_ubicacion"] for f in datos["results"]]), (3, [self.u3.pk, self.u2.pk]))

    def test_filtros(self):
        casos = {
            "estatus varios": ({"estatus": "ACTIVO,INACTIVO"}, [self.u3, self.u2, self.u1]),
            "tipo": ({"tipo_ubicacion": "PICKING"}, [self.u1]),
            "almacen": ({"almacen": self.a2.pk}, [self.u3]),
            "sucursal": ({"sucursal": self.s1.pk}, [self.u3, self.u2, self.u1]),
        }
        for nombre, (params, esperadas) in casos.items():
            with self.subTest(nombre):
                self.assertEqual(self._ids(**params), [u.pk for u in esperadas])
        self.assertEqual(self._ids(self.root, sucursal=self.s2.pk), [self.u4.pk])

    def test_acciones_validan_los_parametros_que_ignoran(self):
        """``ordering``, ``vista``, ``limit`` y ``offset`` no aplican en filtros/: válidos se
        ignoran (misma respuesta), inválidos → 400 como en el listado."""
        for accion in ("filtros/",):
            base = self._get(accion).json()
            base.pop("generado_en", None)
            for nombre, valor in {"ordering": "nope", "vista": "x", "limit": "abc", "offset": "-1"}.items():
                with self.subTest(accion=accion, nombre=nombre):
                    resp = self._get(accion, **{nombre: valor})
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertIn(nombre, resp.json())
            validos = self._get(accion, ordering="pasillo", vista="lista", limit="5", offset="1").json()
            validos.pop("generado_en", None)
            self.assertEqual(validos, base)

    def test_un_nombre_desconocido_es_400_en_listado_y_filtros(self):
        """#1708: un nombre que el listado no lee (``?estatus_ubicacion=``, ``?page=``) → 400
        ``{"parametros": [...]}`` en el listado y en ``filtros/``, con el mismo conjunto; antes
        se ignoraba con 200. ``format`` pasa; el 403 va antes; detalle y escrituras no cambian."""
        soportados = (
            "Soportados: almacen, estatus, limit, offset, ordering, search, sucursal, tipo_ubicacion, vista."
        )
        for accion in ("", "filtros/"):
            for nombre in ("estatus_ubicacion", "page"):
                with self.subTest(accion=accion, nombre=nombre):
                    resp = self._get(accion, **{nombre: "1"})
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertEqual(resp.json(), {"parametros": [f"Parámetros no soportados: {nombre}. {soportados}"]})
                    self.assertEqual(self._get(accion, user=self.lector, **{nombre: "1"}).status_code, 403)
            with self.subTest(accion=accion, nombre="format"):
                self.assertEqual(self._get(accion, format="json").status_code, 200)
        self.assertEqual(self._get(f"{self.u1.pk}/", page="2").status_code, 200)
        api = APIClient()
        api.force_authenticate(self.admin)
        resp = api.patch(f"{UBICACIONES_URL}{self.u1.pk}/?page=2", {"pasillo": "Z"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)

    def test_los_parametros_que_manda_el_front_pasan(self):
        """#1708: la tabla (filtros, ``search``, ``ordering``, ``vista`` y página), los selectores
        de los formularios (``almacen`` + ``estatus``), el total (``estatus`` + ``limit=1``) y
        ``filtros/`` sin parámetros."""
        tabla = self._get(
            almacen=self.a1.pk, estatus="ACTIVO,INACTIVO", tipo_ubicacion="PICKING,RESERVA", search="A",
            ordering="-created_at,-id", vista="lista", limit=25, offset=0,
        )
        self.assertEqual(tabla.status_code, 200, tabla.content)
        self.assertEqual([f["id_ubicacion"] for f in tabla.json()["results"]], [self.u2.pk, self.u1.pk])
        self.assertEqual(self._ids(almacen=self.a1.pk, estatus="ACTIVO"), [self.u1.pk])
        self.assertEqual(self._get(estatus="ACTIVO", limit=1).json()["count"], 2)
        self.assertEqual(self._get("filtros/").status_code, 200)

    def test_offset_sin_limit_se_valida_y_se_ignora(self):
        self.assertEqual(self._get(offset="-1").status_code, 400)
        self.assertEqual(self._get(offset="x").status_code, 400)
        resp = self._get(offset="2")
        self.assertIsInstance(resp.json(), list)
        self.assertEqual([f["id_ubicacion"] for f in resp.json()], [f["id_ubicacion"] for f in self._get().json()])

    def test_parametros_invalidos_son_400(self):
        for nombre, valor in {
            "estatus": "activo", "tipo_ubicacion": "X", "almacen": "x", "sucursal": "0",
            "limit": "-1", "vista": "x", "ordering": "nombre",
        }.items():
            with self.subTest(nombre):
                resp = self._get(**{nombre: valor})
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn(nombre, resp.json())

    def test_busqueda_y_orden(self):
        self.assertEqual(self._ids(search="beta"), [self.u3.pk])
        self.assertEqual(self._ids(search="A 02"), [self.u2.pk])
        self.assertEqual(self._ids(ordering="pasillo"), [self.u1.pk, self.u2.pk, self.u3.pk])
        self.assertEqual(self._ids(ordering="-pasillo,rack"), [self.u3.pk, self.u1.pk, self.u2.pk])
        # Empate total en ``almacen_nombre``: desempata ``id_ubicacion`` en su dirección.
        self.assertEqual(self._ids(ordering="-almacen_nombre"), [self.u3.pk, self.u2.pk, self.u1.pk])
        self.assertEqual(self._ids(ordering="almacen_nombre"), [self.u1.pk, self.u2.pk, self.u3.pk])
        resp = self._get(f"{self.u1.pk}/", search="no-existe", estatus="INACTIVO")
        self.assertEqual(resp.status_code, 200)

    def test_filtros_presentes(self):
        datos = self._get("filtros/", search="no-existe").json()
        self.assertEqual(datos, {
            "almacenes": [{"id": self.a1.pk, "nombre": "Alfa"}, {"id": self.a2.pk, "nombre": "Beta"}],
            "sucursales": [{"id": self.s1.pk, "nombre": "Uno"}],
            "estatus": ["ACTIVO", "INACTIVO"],
            "tipos_ubicacion": ["PICKING", "RESERVA"],
        })
        self.assertEqual(self._get("filtros/", estatus="INACTIVO").json()["almacenes"], [{"id": self.a1.pk, "nombre": "Alfa"}])

    def test_alcance(self):
        self.assertEqual(self._get(f"{self.u4.pk}/").status_code, 404)
        self.assertEqual(self._get(f"{self.ajena.pk}/", user=self.root).status_code, 404)
        self.assertNotIn(self.ajena.pk, self._ids(self.root))

    def test_admin_ve_todas_las_sucursales_de_su_empresa(self):
        # #1706: admin con ``sucursal_default`` = S1 y sin M2M, como en Movimientos y Traspasos.
        self.assertEqual(self._ids(self.admin), [self.u4.pk, self.u3.pk, self.u2.pk, self.u1.pk])
        self.assertEqual(self._get(f"{self.u4.pk}/", user=self.admin).status_code, 200)
        self.assertEqual(self._get(f"{self.ajena.pk}/", user=self.admin).status_code, 404)
        self.assertEqual(
            self._get("filtros/", user=self.admin).json()["sucursales"],
            [{"id": self.s2.pk, "nombre": "Dos"}, {"id": self.s1.pk, "nombre": "Uno"}],
        )
        api = APIClient()
        api.force_authenticate(self.admin)
        almacenes = {f["id_almacen"] for f in api.get("/api/v1/inventarios/almacenes/").json()}
        self.assertEqual(almacenes, {self.a1.pk, self.a2.pk, self.a3.pk})

    def test_codigo_de_lectura(self):
        for ruta in ("", "filtros/", f"{self.u1.pk}/"):
            with self.subTest(ruta):
                self.assertEqual(self._get(ruta, user=self.lector).status_code, 403)
        permiso, _ = Permiso.objects.get_or_create(clave="R-CONFIGURACION", defaults={"nombre": "R-CONFIGURACION"})
        UsuarioPermiso.objects.create(
            usuario=self.lector, permiso=permiso, tipo=UsuarioPermiso.TIPO_GRANT, empresa=self.empresa,
        )
        for ruta in ("", "filtros/", f"{self.u1.pk}/"):
            with self.subTest(ruta):
                self.assertEqual(self._get(ruta, user=self.lector).status_code, 200)
        self.assertEqual(self._ids(self.lector), [self.u3.pk, self.u2.pk, self.u1.pk])

    def test_las_consultas_no_crecen_con_la_pagina(self):
        def consultas(**params):
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self._get(**params).status_code, 200)
            return len(ctx.captured_queries)

        self.assertEqual(consultas(limit=1), consultas(limit=3))

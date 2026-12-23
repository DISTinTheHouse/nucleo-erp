"""Tests del buscador global federado (``GET /api/v1/search/``).

Lo que se cubre: aislamiento multi-tenant por entidad (que es lo único que separa
este endpoint de una fuga cross-tenant), la longitud mínima de ``q``, el tope de
``limit``, y que cada entidad conserve EXACTAMENTE el alcance de su propio ViewSet
—incluidos los scopes extra por ``vendedor``/``vendedores`` que no todas tienen—.

No correr con ``manage.py test``: crearía la BD de test en el Supabase de
producción, y el proyecto ya no usa SQLite. Los cambios se verifican contra
producción en solo lectura o dentro de una transacción con rollback (ver
``CLAUDE.md``, sección Pruebas); estos casos documentan el comportamiento esperado.
"""

import threading
from unittest.mock import patch

from django.contrib.auth.models import AnonymousUser
from django.db import connection, connections, transaction
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import NoReverseMatch, reverse
from rest_framework.test import APIClient

from catalogo.models import Color, Producto, ProductoVariante, Talla, TipoProducto
from finanzas.models import Factura
from nucleo.api.search import REGISTRO
from nucleo.models import Empresa, EmpresaSatConfig, Moneda, SerieFolio, Sucursal
from nucleo.permisos import LecturaPorCodigo, permisos_efectivos
from produccion.models import OrdenesBordado, OrdenesCorteManga, OrdenesReflejante
from seguridad.models import Permiso, Rol, RolPermiso, UsuarioPermiso, UsuarioRol
from terceros.models import Cliente
from usuarios.models import Usuario
from django.db import connection
from django.test.utils import CaptureQueriesContext
from ventas.models import Cotizacion, Oportunidad, Pedido


def _tipo_producto():
    """Tipo de producto obligatorio (#871); PT tiene pk=3 como en producción."""
    return TipoProducto.objects.get_or_create(codigo="PT", defaults={"pk": 3, "nombre": "Producto terminado"})[0]


SEARCH_URL = "/api/v1/search/"
COTIZACIONES_URL = "/api/v1/ventas/cotizaciones/"

#: Grupos que ve quien pasa el cortocircuito de permisos (superuser/admin), en el
#: orden del ``REGISTRO``.
TODOS_LOS_TIPOS = [
    "pedido", "orden_bordado", "orden_reflejante", "orden_corte_manga",
    "cliente", "cotizacion", "producto", "factura", "oportunidad",
]


def _grant_sin_empresa(usuario, claves):
    """GRANT con ``empresa=NULL``: sin empresa activa es la única forma de tener
    permisos (#1038). Deja pasar la capa de permisos para probar que el alcance
    por empresa, por debajo, sigue sin devolver filas."""
    for clave in claves:
        permiso, _ = Permiso.objects.get_or_create(clave=clave, defaults={"nombre": clave})
        UsuarioPermiso.objects.create(
            usuario=usuario, permiso=permiso, tipo=UsuarioPermiso.TIPO_GRANT, empresa=None
        )


class BusquedaGlobalBaseTestCase(TestCase):
    """Dos empresas cuyos datos comparten el término buscado ("acme").

    Es deliberado: si el aislamiento fallara, buscar "acme" traería filas de ambas
    y los tests lo verían.
    """

    @classmethod
    def _tenant(cls, codigo, sufijo_folio, etiqueta):
        empresa = Empresa.objects.create(codigo=codigo, razon_social=f"{codigo} SA")
        sucursal = Sucursal.objects.create(
            empresa=empresa, codigo=codigo[:3].upper(), nombre=codigo
        )
        cliente = Cliente.objects.create(
            empresa=empresa,
            nombre=f"Comercial Acme {etiqueta}",
            razon_social=f"COMERCIAL ACME {etiqueta} SA DE CV",
            correo=f"ventas@acme-{etiqueta.lower()}.test",
        )
        admin = Usuario.objects.create(
            username=f"admin-{codigo}",
            email=f"admin@{codigo}.test",
            empresa=empresa,
            sucursal_default=sucursal,
            is_admin_empresa=True,
        )
        pedido = Pedido.objects.create(
            empresa=empresa,
            sucursal=sucursal,
            cliente=cliente,
            moneda=cls.moneda,
            folio=f"P-{sufijo_folio}",
            cliente_nombre=cliente.nombre,
            cliente_razon_social=cliente.razon_social,
            persona_pagos="Pagos",
            correo_facturas=f"pagos@{codigo}.test",
            telefono_pagos="8100000000",
            forma_pago="03",
            metodo_pago="PUE",
            uso_cfdi="G03",
        )
        cotizacion = Cotizacion.objects.create(
            empresa=empresa, sucursal=sucursal, cliente=cliente, vendedor=admin
        )
        # Formato real de producción (``<año>-OB-<consecutivo>``). ``OB-000`` está
        # en el folio de ambas empresas por diseño: una fuga de aislamiento se
        # vería al buscarlo.
        orden_bordado = OrdenesBordado.objects.create(
            empresa=empresa,
            sucursal=sucursal,
            pedido=pedido,
            folio_bordado=f"2026-OB-{sufijo_folio}",
        )
        return {
            "empresa": empresa,
            "sucursal": sucursal,
            "cliente": cliente,
            "admin": admin,
            "pedido": pedido,
            "cotizacion": cotizacion,
            "orden_bordado": orden_bordado,
        }

    @classmethod
    def setUpTestData(cls):
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.a = cls._tenant("acme-search", "00027", "Norte")
        cls.b = cls._tenant("globex-search", "00028", "Sur")

        cls.sin_empresa = Usuario.objects.create(
            username="huerfano-search", email="huerfano@nowhere-search.test"
        )
        cls.superuser = Usuario.objects.create(
            username="root-search", email="root@nowhere-search.test", is_superuser=True
        )
        # EC-798/#1034 (0c9a960, 2ad952c, 299e64f): el superusuario busca solo en su
        # empresa activa (todas sus sucursales); ``superuser`` no tiene empresa.
        cls.superuser_a = Usuario.objects.create(
            username="root-a-search", email="root@acme-search.test", is_superuser=True,
            empresa=cls.a["empresa"],
        )
        # Usuario normal de la empresa A: NO es admin, NO está en
        # ``cliente.vendedores`` y NO es vendedor de la cotización. Debe ver el
        # pedido (Pedido no tiene scope por vendedor) pero ni el cliente ni la
        # cotización.
        #
        # Lleva el rol de ventas real para que las tres entidades le sean VISIBLES:
        # sin permisos, el buscador omitiría los grupos y no se podría comprobar el
        # alcance de fila, que es lo que estos tests miden.
        cls.vendedor_a = Usuario.objects.create(
            username="vendedor-a-search",
            email="vendedor@acme-search.test",
            empresa=cls.a["empresa"],
            sucursal_default=cls.a["sucursal"],
        )
        cls.rol_ventas = cls._rol_con(
            cls.a["empresa"],
            "ventas-test",
            ["R-CRM-PEDIDOS", "R-CRM-CLIENTES", "R-CRM-COTIZACIONES"],
        )
        UsuarioRol.objects.create(
            usuario=cls.vendedor_a, rol=cls.rol_ventas, empresa=cls.a["empresa"]
        )

    @classmethod
    def _rol_con(cls, empresa, codigo, claves):
        """Crea un rol activo con esos permisos del catálogo (creándolos si faltan).

        El catálogo real vive sólo en la BD (no hay fixture), así que las pruebas
        siembran las claves que necesitan. Se usan las cadenas EXACTAS del catálogo
        de producción.
        """
        rol = Rol.objects.create(
            empresa=empresa, codigo=codigo, nombre=codigo, estatus=Rol.Estatus.ACTIVO
        )
        for clave in claves:
            permiso, _ = Permiso.objects.get_or_create(
                clave=clave, defaults={"nombre": clave}
            )
            RolPermiso.objects.create(rol=rol, permiso=permiso)
        return rol

    def _buscar(self, user, q, **params):
        client = APIClient()
        client.force_authenticate(user=user)
        query = f"?q={q}" + "".join(f"&{k}={v}" for k, v in params.items())
        resp = client.get(f"{SEARCH_URL}{query}")
        self.assertEqual(resp.status_code, 200)
        return resp.json()

    def _ids(self, payload, tipo):
        for grupo in payload["grupos"]:
            if grupo["tipo"] == tipo:
                return [fila["id"] for fila in grupo["resultados"]]
        self.fail(f"no vino el grupo {tipo}")


class PermisosEfectivosEquivalenciaTests(BusquedaGlobalBaseTestCase):
    """``permisos_efectivos()`` decide EXACTAMENTE lo mismo que ``tiene_permiso()``.

    Son dos implementaciones deliberadamente independientes de la misma precedencia
    (ver ``nucleo/permisos.py``), así que lo único que impide que se separen es esta
    comparación caso por caso. Si alguna vez divergen, falla aquí.
    """

    #: Todas las claves que el buscador consulta, más una que no existe en catálogo.
    CLAVES = tuple(
        clave for entidad in REGISTRO for clave in entidad.permisos_visibilidad
    ) + ("R-NO-EXISTE",)

    def _assert_equivalente(self, user, nota=""):
        # El resolutor se construye UNA vez y se consulta muchas: es justo lo que
        # el módulo predica, y evita rehacer la consulta por cada clave.
        permisos = permisos_efectivos(user)
        for clave in self.CLAVES:
            with self.subTest(usuario=user.username, clave=clave, caso=nota):
                self.assertEqual(
                    clave in permisos,
                    user.tiene_permiso(clave),
                    f"divergencia en {clave} para {user.username} ({nota})",
                )

    def _usuario(self, sufijo, claves=(), estatus=None):
        user = Usuario.objects.create(
            username=f"eq-{sufijo}",
            email=f"eq-{sufijo}@acme-search.test",
            empresa=self.a["empresa"],
            sucursal_default=self.a["sucursal"],
        )
        if claves:
            rol = self._rol_con(self.a["empresa"], f"roleq-{sufijo}", claves)
            if estatus:
                rol.estatus = estatus
                rol.save(update_fields=["estatus"])
            UsuarioRol.objects.create(usuario=user, rol=rol, empresa=self.a["empresa"])
        return user

    def _override(self, user, clave, tipo):
        permiso, _ = Permiso.objects.get_or_create(
            clave=clave, defaults={"nombre": clave}
        )
        UsuarioPermiso.objects.create(usuario=user, permiso=permiso, tipo=tipo)

    # --- los seis casos de la precedencia -------------------------------------

    def test_equivalente_para_superuser(self):
        self._assert_equivalente(self.superuser, "superuser")

    def test_equivalente_para_admin_empresa(self):
        self._assert_equivalente(self.a["admin"], "admin_empresa")

    def test_superuser_con_deny_explicito_sigue_viendolo_todo(self):
        """El cortocircuito va ANTES que la resta de denegados, en ambas rutas.

        Es el cruce que distingue una implementación correcta de una que calcule
        el conjunto primero y aplique ``todo`` después.
        """
        self._override(self.superuser, "R-CRM-CLIENTES", UsuarioPermiso.TIPO_DENY)
        self.assertTrue(self.superuser.tiene_permiso("R-CRM-CLIENTES"))
        self.assertIn("R-CRM-CLIENTES", permisos_efectivos(self.superuser))
        self._assert_equivalente(self.superuser, "superuser con deny")

    def test_admin_empresa_con_deny_explicito_sigue_viendolo_todo(self):
        admin = self.a["admin"]
        self._override(admin, "R-CRM-CLIENTES", UsuarioPermiso.TIPO_DENY)
        self.assertTrue(admin.tiene_permiso("R-CRM-CLIENTES"))
        self.assertIn("R-CRM-CLIENTES", permisos_efectivos(admin))
        self._assert_equivalente(admin, "admin con deny")

    def test_admin_con_deny_sigue_viendo_el_grupo_en_la_respuesta(self):
        """Y el efecto llega hasta el endpoint, no sólo al resolutor."""
        self._override(self.a["admin"], "R-CRM-CLIENTES", UsuarioPermiso.TIPO_DENY)
        tipos = [g["tipo"] for g in self._buscar(self.a["admin"], "acme")["grupos"]]
        self.assertIn("cliente", tipos)

    def test_equivalente_sin_roles_ni_overrides(self):
        self._assert_equivalente(self._usuario("pelado"), "fallo simple")

    def test_equivalente_con_grants_por_rol(self):
        user = self._usuario("conrol", ["R-CRM-PEDIDOS", "R-CRM-CLIENTES"])
        self._assert_equivalente(user, "grants por rol")

    def test_equivalente_con_rol_inactivo(self):
        user = self._usuario("inactivo", ["R-CRM-CLIENTES"], estatus=Rol.Estatus.INACTIVO)
        self.assertFalse(user.tiene_permiso("R-CRM-CLIENTES"))
        self._assert_equivalente(user, "rol inactivo")

    def test_equivalente_con_grant_sin_rol(self):
        user = self._usuario("grant")
        self._override(user, "R-MESACONTROL-COTI", UsuarioPermiso.TIPO_GRANT)
        self.assertTrue(user.tiene_permiso("R-MESACONTROL-COTI"))
        self._assert_equivalente(user, "grant sin rol")

    def test_equivalente_con_deny_que_gana_al_rol(self):
        """El caso que la BD real no tiene hoy: DENY explícito sobre un rol que concede."""
        user = self._usuario("deny", ["R-CRM-CLIENTES", "R-CRM-PEDIDOS"])
        self._override(user, "R-CRM-CLIENTES", UsuarioPermiso.TIPO_DENY)

        self.assertFalse(user.tiene_permiso("R-CRM-CLIENTES"))
        self.assertNotIn("R-CRM-CLIENTES", permisos_efectivos(user))
        # El otro permiso del mismo rol NO se ve afectado.
        self.assertTrue(user.tiene_permiso("R-CRM-PEDIDOS"))
        self.assertIn("R-CRM-PEDIDOS", permisos_efectivos(user))
        self._assert_equivalente(user, "deny gana al rol")

    def test_equivalente_con_deny_y_grant_sobre_la_misma_clave(self):
        """Con ambos overrides, DENY gana en las dos implementaciones."""
        user = self._usuario("ambos")
        self._override(user, "R-CRM-CLIENTES", UsuarioPermiso.TIPO_GRANT)
        self._override(user, "R-CRM-CLIENTES", UsuarioPermiso.TIPO_DENY)
        self.assertFalse(user.tiene_permiso("R-CRM-CLIENTES"))
        self._assert_equivalente(user, "deny + grant")

    # --- equivalencia de la DECISIÓN de visibilidad, rol por rol --------------

    def test_misma_decision_por_entidad_para_los_roles_reales(self):
        """Réplica de los 6 roles del catálogo real, comparando ruta vieja y nueva."""
        roles_reales = {
            "ventas": ["R-CRM", "R-CRM-CLIENTES", "R-CRM-COTIZACIONES", "R-CRM-PEDIDOS"],
            "mesacontrol": [
                "R-MESACONTROL", "R-MESACONTROL-CLIENTES",
                "R-MESACONTROL-COTI", "R-MESACONTROL-PEDIDOS",
            ],
            "wms": ["R-WMS", "R-WMS-PEDIDOS", "R-WMS-PICKING"],
            "compras": ["R-COMPRAS", "R-COMPRAS-OC", "R-COMPRAS-PEDIDOS"],
            "produccion": ["R-PRODUCCION", "R-PRODUCCION-OB", "R-PRODUCCION-OR", "R-PRODUCCION-CM"],
            "contabilidad": [
                "R-CONTABILIDAD", "R-CONTABILIDAD-CLIENTES",
                "R-CONTABILIDAD-CXC", "R-CONTABILIDAD-FACTURACION",
            ],
        }
        for nombre, claves in roles_reales.items():
            user = self._usuario(f"rol-{nombre}", claves)
            permisos = permisos_efectivos(user)
            for entidad in REGISTRO:
                viejo = any(
                    user.tiene_permiso(c) for c in entidad.permisos_visibilidad
                )
                nuevo = entidad.visible_para(permisos)
                with self.subTest(rol=nombre, entidad=entidad.tipo):
                    self.assertEqual(nuevo, viejo)

    # --- coste ----------------------------------------------------------------

    def test_superuser_y_admin_no_gastan_consultas_en_permisos(self):
        for user, nota in ((self.superuser, "superuser"), (self.a["admin"], "admin")):
            with self.subTest(caso=nota), self.assertNumQueries(0):
                permisos_efectivos(user)

    def test_resolver_gasta_una_consulta_pase_lo_que_pase(self):
        """Coste constante: no depende de cuántas claves se consulten después."""
        user = self._usuario("coste", ["R-CRM-PEDIDOS"])
        with self.assertNumQueries(1):
            permisos = permisos_efectivos(user)
        # Consultar las 16 claves no dispara ni una consulta más.
        with self.assertNumQueries(0):
            for entidad in REGISTRO:
                entidad.visible_para(permisos)

    def test_la_peticion_completa_no_paga_permisos_por_entidad(self):
        """Ancla el coste de la PETICIÓN, que es la métrica que motivó el cambio.

        Sin esto, mover ``permisos_efectivos()`` dentro del bucle del ``REGISTRO``
        volvería a cobrar la consulta por entidad y las pruebas seguirían verdes:
        la otra medición sólo cubre la función en aislamiento, nunca la vista.

        El usuario que ve UN grupo y el que ve TRES pagan los mismos permisos; lo
        único que los separa son las consultas de búsqueda, una por entidad.
        """
        un_grupo = self._usuario("coste-1", ["R-COMPRAS-PEDIDOS"])
        tres_grupos = self._usuario(
            "coste-3", ["R-COMPRAS-PEDIDOS", "R-CRM-CLIENTES", "R-CRM-COTIZACIONES"]
        )

        def consultas(user):
            client = APIClient()
            client.force_authenticate(user=user)
            with CaptureQueriesContext(connection) as capturadas:
                resp = client.get(f"{SEARCH_URL}?q=acme")
            self.assertEqual(resp.status_code, 200)
            return [q["sql"] for q in capturadas.captured_queries]

        def de_permisos(sqls):
            # La de ``permisos_efectivos``: overrides del usuario y claves por rol
            # en una sola consulta (``UNION ALL``, #1158).
            return sum(1 for sql in sqls if '"usuarios_permisos"' in sql or '"roles_permisos"' in sql)

        self.assertEqual([g["tipo"] for g in self._buscar(un_grupo, "acme")["grupos"]], ["pedido"])
        sql_1 = consultas(un_grupo)
        sql_3 = consultas(tres_grupos)

        # Los permisos se resuelven una vez por petición, vea 1 grupo o 3. Se
        # cuentan solo esas consultas: el resto depende del alcance de filas de
        # cada entidad (p. ej. clientes consulta el rol de Mesa de Control).
        self.assertEqual(de_permisos(sql_1), 1)
        self.assertEqual(de_permisos(sql_3), 1)
        self.assertLessEqual(len(sql_1), 4, f"la petición de 1 grupo costó {len(sql_1)}")

    def test_usuario_anonimo_no_revienta_y_no_ve_nada(self):
        permisos = permisos_efectivos(AnonymousUser())
        self.assertNotIn("R-CRM-PEDIDOS", permisos)
        self.assertFalse(permisos.alguno(self.CLAVES))


class VisibilidadPorPermisosTests(BusquedaGlobalBaseTestCase):
    """Qué TIPOS de entidad ve cada usuario (distinto del alcance de fila).

    La entidad sin permiso se omite entera de ``grupos``; no sale como grupo vacío.
    """

    def _tipos(self, user, q="acme"):
        return [g["tipo"] for g in self._buscar(user, q)["grupos"]]

    def _usuario_con(self, sufijo, claves):
        user = Usuario.objects.create(
            username=f"perm-{sufijo}",
            email=f"perm-{sufijo}@acme-search.test",
            empresa=self.a["empresa"],
            sucursal_default=self.a["sucursal"],
        )
        rol = self._rol_con(self.a["empresa"], f"rol-{sufijo}", claves)
        UsuarioRol.objects.create(usuario=user, rol=rol, empresa=self.a["empresa"])
        return user

    # --- sin permisos no se ve ninguna sección --------------------------------

    def test_usuario_sin_permisos_no_recibe_ningun_grupo(self):
        huerfano = Usuario.objects.create(
            username="sin-permisos", email="sinperm@acme-search.test",
            empresa=self.a["empresa"], sucursal_default=self.a["sucursal"],
        )
        self.assertEqual(self._tipos(huerfano), [])

    def test_grupo_sin_permiso_se_omite_no_llega_vacio(self):
        """Lo importante: la clave NO está en la respuesta, no está en cero."""
        solo_clientes = self._usuario_con("cli", ["R-CRM-CLIENTES"])
        payload = self._buscar(solo_clientes, "acme")
        tipos = [g["tipo"] for g in payload["grupos"]]
        self.assertEqual(tipos, ["cliente"])
        self.assertNotIn("pedido", tipos)
        self.assertNotIn("cotizacion", tipos)

    # --- basta UNO de los códigos de la entidad -------------------------------

    def test_un_solo_codigo_de_pedido_basta(self):
        for clave in (
            "R-CRM-PEDIDOS",
            "R-WMS-PEDIDOS",
            "R-COMPRAS-PEDIDOS",
            "R-MESACONTROL-PEDIDOS",
            "R-PRODUCCION-OB",
            "R-PRODUCCION-OR",
            "R-PRODUCCION-CM",
            "R-COMPRAS-OC",
            "R-WMS-PICKING",
        ):
            with self.subTest(clave=clave):
                user = self._usuario_con(clave.lower(), [clave])
                self.assertIn("pedido", self._tipos(user))

    def test_un_solo_codigo_de_cliente_basta(self):
        # ``R-CONTABILIDAD`` cuenta desde EC-746: lee todas las secciones de Contabilidad.
        for clave in ("R-CRM-CLIENTES", "R-MESACONTROL-CLIENTES", "R-CONTABILIDAD-CLIENTES", "R-CONTABILIDAD"):
            with self.subTest(clave=clave):
                user = self._usuario_con(clave.lower(), [clave])
                self.assertIn("cliente", self._tipos(user))

    def test_un_solo_codigo_de_cotizacion_basta(self):
        for clave in ("R-CRM-COTIZACIONES", "R-CRM", "R-MESACONTROL-COTI", "R-MESACONTROL"):
            with self.subTest(clave=clave):
                user = self._usuario_con(clave.lower(), [clave])
                self.assertIn("cotizacion", self._tipos(user))

    def test_codigo_de_modulo_concede_cotizacion_sin_el_de_seccion(self):
        """``R-CRM`` y ``R-CRM-COTIZACIONES`` son cadenas planas e independientes."""
        user = self._usuario_con("solo-modulo", ["R-CRM"])
        self.assertIn("cotizacion", self._tipos(user))

    def test_codigo_de_otra_entidad_no_concede_esta(self):
        """Tener pedidos no da clientes: las reglas no se contagian."""
        user = self._usuario_con("solo-ped", ["R-WMS-PEDIDOS"])
        tipos = self._tipos(user)
        self.assertEqual(tipos, ["pedido"])

    # --- superuser / admin salen gratis por el cortocircuito ------------------

    def test_superuser_ve_todas_sin_permiso_alguno(self):
        self.assertEqual(self._tipos(self.superuser), TODOS_LOS_TIPOS)

    def test_admin_empresa_ve_todas_sin_permiso_alguno(self):
        self.assertEqual(self._tipos(self.a["admin"]), TODOS_LOS_TIPOS)

    # --- overrides: DENY gana sobre el rol ------------------------------------

    def test_override_deny_oculta_la_entidad_pese_al_rol(self):
        user = self._usuario_con("denegado", ["R-CRM-CLIENTES"])
        self.assertIn("cliente", self._tipos(user))
        UsuarioPermiso.objects.create(
            usuario=user,
            permiso=Permiso.objects.get(clave="R-CRM-CLIENTES"),
            tipo=UsuarioPermiso.TIPO_DENY,
        )
        self.assertNotIn("cliente", self._tipos(user))

    def test_override_grant_concede_la_entidad_sin_rol(self):
        user = Usuario.objects.create(
            username="con-grant", email="grant@acme-search.test",
            empresa=self.a["empresa"], sucursal_default=self.a["sucursal"],
        )
        permiso, _ = Permiso.objects.get_or_create(
            clave="R-MESACONTROL-COTI", defaults={"nombre": "R-MESACONTROL-COTI"}
        )
        UsuarioPermiso.objects.create(
            usuario=user, permiso=permiso, tipo=UsuarioPermiso.TIPO_GRANT
        )
        self.assertEqual(self._tipos(user), ["cotizacion"])

    # --- la omisión se mantiene con q corta -----------------------------------

    def test_con_q_corta_tambien_se_omiten_los_grupos_sin_permiso(self):
        user = self._usuario_con("qcorta", ["R-CRM-CLIENTES"])
        self.assertEqual([g["tipo"] for g in self._buscar(user, "a")["grupos"]], ["cliente"])

    def test_rol_inactivo_no_concede_visibilidad(self):
        user = self._usuario_con("inactivo", ["R-CRM-CLIENTES"])
        self.assertIn("cliente", self._tipos(user))
        rol = Rol.objects.get(codigo="rol-inactivo")
        rol.estatus = Rol.Estatus.INACTIVO
        rol.save(update_fields=["estatus"])
        self.assertEqual(self._tipos(user), [])


class AislamientoMultiTenantTests(BusquedaGlobalBaseTestCase):
    """Lo crítico: la empresa A nunca ve filas de la empresa B."""

    def test_pedido_de_otra_empresa_no_aparece(self):
        payload = self._buscar(self.a["admin"], "acme")
        self.assertEqual(self._ids(payload, "pedido"), [self.a["pedido"].pk])

    def test_cliente_de_otra_empresa_no_aparece(self):
        payload = self._buscar(self.a["admin"], "acme")
        self.assertEqual(self._ids(payload, "cliente"), [self.a["cliente"].pk])

    def test_cotizacion_de_otra_empresa_no_aparece(self):
        payload = self._buscar(self.a["admin"], "acme")
        self.assertEqual(self._ids(payload, "cotizacion"), [self.a["cotizacion"].pk])

    def test_folio_de_otra_empresa_no_aparece_por_prefijo(self):
        """``P-000`` es prefijo de los folios de AMBAS empresas."""
        payload = self._buscar(self.a["admin"], "P-000")
        self.assertEqual(self._ids(payload, "pedido"), [self.a["pedido"].pk])

    def test_usuario_sin_empresa_no_ve_nada(self):
        """No tiene permisos ni empresa: le corta primero el filtro de visibilidad.

        Se afirma el conjunto vacío explícitamente en vez de recorrer ``grupos``,
        que sin esto pasaría de forma vacía (cero iteraciones, cero asserts).
        """
        payload = self._buscar(self.sin_empresa, "acme")
        self.assertEqual(payload["grupos"], [])

    def test_usuario_con_permisos_pero_sin_empresa_no_ve_filas(self):
        """La capa de tenant sigue viva por debajo de la de permisos.

        Con los permisos concedidos, los tres grupos LLEGAN, pero vacíos: el
        alcance por empresa es el que deja fuera las filas.
        """
        huerfano = Usuario.objects.create(
            username="huerfano-conperm", email="huerfano-cp@nowhere-search.test"
        )
        # Desde #1038 (8854be1) un rol de la empresa A no cuenta sin empresa activa;
        # los permisos le llegan por un GRANT sin empresa.
        _grant_sin_empresa(huerfano, ["R-CRM-PEDIDOS", "R-CRM-CLIENTES", "R-CRM-COTIZACIONES"])

        payload = self._buscar(huerfano, "acme")
        self.assertEqual(
            [g["tipo"] for g in payload["grupos"]], ["pedido", "cliente", "cotizacion"]
        )
        for grupo in payload["grupos"]:
            self.assertEqual(grupo["resultados"], [], grupo["tipo"])

    def test_usuario_no_autenticado_es_rechazado(self):
        resp = APIClient().get(f"{SEARCH_URL}?q=acme")
        self.assertIn(resp.status_code, (401, 403))


class AlcancePorEntidadTests(BusquedaGlobalBaseTestCase):
    """Cada entidad conserva el alcance de SU ViewSet, no uno inventado aquí."""

    def test_superuser_ve_solo_su_empresa_activa(self):
        # EC-798: pedidos, cotizaciones (ventas) y clientes (terceros, 2ad952c) se
        # acotan a la empresa activa también para el superusuario; sin empresa no
        # ve ninguno.
        payload = self._buscar(self.superuser_a, "acme")
        self.assertEqual(self._ids(payload, "pedido"), [self.a["pedido"].pk])
        self.assertEqual(self._ids(payload, "cotizacion"), [self.a["cotizacion"].pk])
        self.assertEqual(self._ids(payload, "cliente"), [self.a["cliente"].pk])

        payload = self._buscar(self.superuser, "acme")
        for tipo in ("pedido", "cotizacion", "cliente"):
            self.assertEqual(self._ids(payload, tipo), [], tipo)

    def test_vendedor_no_admin_ve_el_pedido_pero_no_el_cliente_ni_la_cotizacion(self):
        """``Pedido`` no tiene scope por vendedor; ``Cliente`` y ``Cotizacion`` sí."""
        payload = self._buscar(self.vendedor_a, "acme")
        self.assertEqual(self._ids(payload, "pedido"), [self.a["pedido"].pk])
        self.assertEqual(self._ids(payload, "cliente"), [])
        self.assertEqual(self._ids(payload, "cotizacion"), [])

    def test_vendedor_asignado_si_ve_su_cliente_y_su_cotizacion(self):
        self.a["cliente"].vendedores.add(self.vendedor_a)
        self.a["cotizacion"].vendedor = self.vendedor_a
        self.a["cotizacion"].save(update_fields=["vendedor"])

        payload = self._buscar(self.vendedor_a, "acme")
        self.assertEqual(self._ids(payload, "cliente"), [self.a["cliente"].pk])
        self.assertEqual(self._ids(payload, "cotizacion"), [self.a["cotizacion"].pk])

    def test_pedido_con_soft_delete_no_aparece(self):
        self.a["pedido"].soft_delete()
        payload = self._buscar(self.a["admin"], "acme")
        self.assertEqual(self._ids(payload, "pedido"), [])


class CoincidenciaYFormaTests(BusquedaGlobalBaseTestCase):
    def test_q_corta_devuelve_grupos_vacios_no_error(self):
        payload = self._buscar(self.a["admin"], "a")
        self.assertEqual([g["tipo"] for g in payload["grupos"]], TODOS_LOS_TIPOS)
        for grupo in payload["grupos"]:
            self.assertEqual(grupo["resultados"], [], grupo["tipo"])
            self.assertFalse(grupo["hay_mas"])

    def test_q_ausente_devuelve_grupos_vacios_no_error(self):
        client = APIClient()
        client.force_authenticate(user=self.a["admin"])
        resp = client.get(SEARCH_URL)
        self.assertEqual(resp.status_code, 200)
        for grupo in resp.json()["grupos"]:
            self.assertEqual(grupo["resultados"], [])

    def test_codigo_hace_prefijo_no_subcadena(self):
        """``folio`` es CÓDIGO: ``00027`` NO debe encontrar ``P-00027``."""
        payload = self._buscar(self.a["admin"], "00027")
        self.assertEqual(self._ids(payload, "pedido"), [])
        # El mismo folio, buscado por su prefijo real, sí aparece.
        payload = self._buscar(self.a["admin"], "p-00027")
        self.assertEqual(self._ids(payload, "pedido"), [self.a["pedido"].pk])

    def test_q_de_2_caracteres_solo_consulta_campos_codigo(self):
        """Con 2 caracteres pg_trgm no puede usar el índice: sólo va por CÓDIGO.

        Y lo importante: los grupos sin campos CÓDIGO deben quedar VACÍOS, no
        devolver la tabla entera. Un ``Q()`` vacío no filtra nada.
        """
        payload = self._buscar(self.a["admin"], "P-")
        self.assertEqual(self._ids(payload, "pedido"), [self.a["pedido"].pk])
        self.assertEqual(self._ids(payload, "cliente"), [])
        self.assertEqual(self._ids(payload, "cotizacion"), [])

    def test_q_de_2_caracteres_que_no_es_folio_no_devuelve_nada(self):
        """"Ac" está en el nombre del cliente, pero 2 caracteres no van a NOMBRE."""
        payload = self._buscar(self.a["admin"], "Ac")
        for grupo in payload["grupos"]:
            self.assertEqual(grupo["resultados"], [], grupo["tipo"])

    def test_a_partir_de_3_caracteres_si_entra_el_campo_nombre(self):
        payload = self._buscar(self.a["admin"], "Acm")
        self.assertEqual(self._ids(payload, "cliente"), [self.a["cliente"].pk])

    def test_nombre_hace_subcadena(self):
        """Los campos NOMBRE sí son subcadena: "Acme" está en medio de la razón social."""
        payload = self._buscar(self.a["admin"], "ACME NORTE")
        self.assertEqual(self._ids(payload, "cliente"), [self.a["cliente"].pk])

    def test_cliente_se_encuentra_por_correo(self):
        payload = self._buscar(self.a["admin"], "acme-norte.test")
        self.assertEqual(self._ids(payload, "cliente"), [self.a["cliente"].pk])

    def test_fila_lleva_lo_necesario_para_navegar(self):
        payload = self._buscar(self.a["admin"], "acme")
        fila = next(g for g in payload["grupos"] if g["tipo"] == "pedido")["resultados"][0]
        self.assertEqual(
            set(fila), {"tipo", "id", "codigo", "titulo", "subtitulo", "estatus"}
        )
        self.assertEqual(fila["codigo"], "P-00027")
        self.assertEqual(fila["subtitulo"], self.a["cliente"].razon_social)
        # Nada de URLs en el payload: el frontend arma la ruta con el id/folio.
        self.assertNotIn("url", fila)

    def test_pedido_sin_folio_no_deja_el_titulo_vacio(self):
        """``Pedido.folio`` es NULL-able (un BORRADOR aún no pasó por el folio)."""
        self.a["pedido"].folio = None
        self.a["pedido"].save(update_fields=["folio"])

        payload = self._buscar(self.a["admin"], "acme")
        fila = next(g for g in payload["grupos"] if g["tipo"] == "pedido")["resultados"][0]
        self.assertIsNone(fila["codigo"])
        self.assertEqual(fila["titulo"], self.a["cliente"].razon_social)

    def test_respuesta_expone_el_umbral_real_de_los_campos_nombre(self):
        payload = self._buscar(self.a["admin"], "acme")
        self.assertEqual(payload["longitud_minima"], 2)
        self.assertEqual(payload["longitud_minima_nombre"], 3)

    def test_cotizacion_no_inventa_codigo(self):
        payload = self._buscar(self.a["admin"], "acme")
        fila = next(g for g in payload["grupos"] if g["tipo"] == "cotizacion")["resultados"][0]
        self.assertIsNone(fila["codigo"])
        self.assertEqual(fila["id"], self.a["cotizacion"].pk)


class CotizacionPorIdTests(BusquedaGlobalBaseTestCase):
    """#1863: la cotización no tiene folio y el front la pinta "#01850" (su id con ceros
    a la izquierda). ``q`` con ese id, con o sin "#", la encuentra: primero, dentro de su
    alcance y desde 2 caracteres. Lo demás del grupo (nombre, límites, forma) no cambia."""

    @classmethod
    def setUpTestData(cls):
        # Antes de cualquier alta se adelanta la secuencia: en una BD de pruebas nueva
        # empieza en 1 y un alta automática podría tomar el 42 o el 1850 de abajo.
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT setval(pg_get_serial_sequence(%s, 'id'), "
                "GREATEST(nextval(pg_get_serial_sequence(%s, 'id')), 1851))",
                [Cotizacion._meta.db_table] * 2,
            )
        super().setUpTestData()
        # Ids fijos como los que ve el usuario: los de la secuencia de la BD de pruebas
        # tienen 7 dígitos y no dejarían probar "#01850" ni un ``q`` de 2 caracteres.
        cls.c1850 = cls._cotizacion(pk=1850)
        cls.c42 = cls._cotizacion(pk=42)

    @classmethod
    def _cotizacion(cls, **extra):
        datos = {
            "empresa": cls.a["empresa"], "sucursal": cls.a["sucursal"], "cliente": cls.a["cliente"],
            "vendedor": cls.a["admin"], **extra,
        }
        return Cotizacion.objects.create(**datos)

    def _grupo(self, user, q, **params):
        # Por ``data`` y no en la URL: un "#" en la URL sería el fragmento.
        client = APIClient()
        client.force_authenticate(user=user)
        resp = client.get(SEARCH_URL, {"q": q, **params})
        self.assertEqual(resp.status_code, 200)
        return next((g for g in resp.json()["grupos"] if g["tipo"] == "cotizacion"), None)

    def _ids_cot(self, user, q, **params):
        return [fila["id"] for fila in self._grupo(user, q, **params)["resultados"]]

    def test_id_con_o_sin_gato_y_con_ceros(self):
        for q in ("1850", "#1850", "# 1850", "01850", "#01850"):
            with self.subTest(q=q):
                grupo = self._grupo(self.a["admin"], q)
                self.assertEqual([f["id"] for f in grupo["resultados"]], [self.c1850.pk])
                self.assertFalse(grupo["hay_mas"])
        fila = self._grupo(self.a["admin"], "#01850")["resultados"][0]
        self.assertEqual(fila, {
            "tipo": "cotizacion", "id": 1850, "codigo": None, "titulo": self.a["cliente"].razon_social,
            "subtitulo": None, "estatus": "BORRADOR",
        })
        # 2 caracteres: el nombre pide 3, pero el id sí se consulta.
        self.assertEqual(self._ids_cot(self.a["admin"], "42"), [self.c42.pk])
        self.assertEqual(self._ids_cot(self.a["admin"], "#42"), [self.c42.pk])

    def test_id_dentro_del_alcance(self):
        ajena = self.b["cotizacion"].pk
        self.assertEqual(self._ids_cot(self.a["admin"], f"#{ajena}"), [])
        self.assertEqual(self._ids_cot(self.b["admin"], f"#{ajena}"), [ajena])
        # El superusuario, sólo en su empresa activa; sin ella, nada.
        self.assertEqual(self._ids_cot(self.superuser_a, f"#{ajena}"), [])
        self.assertEqual(self._ids_cot(self.superuser_a, "#1850"), [1850])
        self.assertEqual(self._ids_cot(self.superuser, "#1850"), [])
        # El vendedor que no es admin, sólo las suyas.
        self.assertEqual(self._ids_cot(self.vendedor_a, "#1850"), [])
        Cotizacion.objects.filter(pk=1850).update(vendedor=self.vendedor_a)
        self.assertEqual(self._ids_cot(self.vendedor_a, "#1850"), [1850])

    def test_sin_permiso_de_cotizaciones_no_hay_grupo(self):
        solo_pedidos = Usuario.objects.create(
            username="solo-pedidos-search", email="solo-pedidos@acme-search.test",
            empresa=self.a["empresa"], sucursal_default=self.a["sucursal"],
        )
        rol = self._rol_con(self.a["empresa"], "solo-pedidos", ["R-CRM-PEDIDOS"])
        UsuarioRol.objects.create(usuario=solo_pedidos, rol=rol, empresa=self.a["empresa"])
        self.assertIsNone(self._grupo(solo_pedidos, "#1850"))

    def test_lo_que_no_es_id_no_busca_por_id(self):
        for q in ("²", "١٢", "12a", "9" * 5000, "#" + "9" * 5000, "##1850", "1850#"):
            with self.subTest(q=q[:10]):
                self.assertEqual(self._ids_cot(self.a["admin"], q), [])

    def test_sin_cliente_el_titulo_no_queda_vacio(self):
        sin_cliente = self._cotizacion(cliente=None, oc="OC-77")
        fila = self._grupo(self.a["admin"], f"#{sin_cliente.pk}")["resultados"][0]
        self.assertEqual(
            (fila["id"], fila["titulo"], fila["subtitulo"], fila["codigo"]), (sin_cliente.pk, "Sin cliente", "OC-77", None)
        )

    def test_el_id_va_primero_y_cuenta_para_el_limite(self):
        cliente = Cliente.objects.create(empresa=self.a["empresa"], nombre="Comercial 1850", razon_social="COMERCIAL 1850 SA")
        viejo = self._cotizacion(cliente=cliente)
        nuevo = self._cotizacion(cliente=cliente)
        self.assertEqual(self._ids_cot(self.a["admin"], "1850"), [1850, nuevo.pk, viejo.pk])
        grupo = self._grupo(self.a["admin"], "1850", limit=1)
        self.assertEqual(([f["id"] for f in grupo["resultados"]], grupo["hay_mas"]), ([1850], True))
        # Si el id también coincide por nombre, no se repite.
        Cotizacion.objects.filter(pk=1850).update(cliente=cliente)
        self.assertEqual(self._ids_cot(self.a["admin"], "1850"), [1850, nuevo.pk, viejo.pk])
        for limite, hay_mas in ((2, True), (3, False)):
            with self.subTest(limit=limite):
                grupo = self._grupo(self.a["admin"], "1850", limit=limite)
                self.assertEqual((len(grupo["resultados"]), grupo["hay_mas"]), (limite, hay_mas))

    def test_una_consulta_mas_solo_con_id_y_grupo_de_cotizaciones(self):
        client = APIClient()
        client.force_authenticate(user=self.a["admin"])
        client.get(SEARCH_URL, {"q": "zzzz"})  # calienta lo que se consulta una sola vez
        with CaptureQueriesContext(connection) as texto:
            client.get(SEARCH_URL, {"q": "zzzz"})
        with self.assertNumQueries(len(texto) + 1):
            client.get(SEARCH_URL, {"q": "1850"})
        # Sin el grupo de cotizaciones no hay consulta por id.
        solo_pedidos = Usuario.objects.create(
            username="solo-pedidos-c-search", email="solo-pedidos-c@acme-search.test",
            empresa=self.a["empresa"], sucursal_default=self.a["sucursal"],
        )
        rol = self._rol_con(self.a["empresa"], "solo-pedidos-c", ["R-CRM-PEDIDOS"])
        UsuarioRol.objects.create(usuario=solo_pedidos, rol=rol, empresa=self.a["empresa"])
        client.force_authenticate(user=solo_pedidos)
        client.get(SEARCH_URL, {"q": "zzzz"})
        with CaptureQueriesContext(connection) as texto:
            client.get(SEARCH_URL, {"q": "zzzz"})
        with self.assertNumQueries(len(texto)):
            client.get(SEARCH_URL, {"q": "1850"})


class LimitTests(BusquedaGlobalBaseTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        for i in range(8):
            Cliente.objects.create(
                empresa=cls.a["empresa"],
                nombre=f"Comercial Acme Extra {i}",
                razon_social=f"COMERCIAL ACME EXTRA {i}",
            )

    def test_limit_por_defecto_es_5(self):
        payload = self._buscar(self.a["admin"], "acme")
        self.assertEqual(payload["limit"], 5)
        self.assertEqual(len(self._ids(payload, "cliente")), 5)

    def test_limit_recorta_por_grupo_y_marca_hay_mas(self):
        payload = self._buscar(self.a["admin"], "acme", limit=2)
        grupo = next(g for g in payload["grupos"] if g["tipo"] == "cliente")
        self.assertEqual(len(grupo["resultados"]), 2)
        self.assertTrue(grupo["hay_mas"])

    def test_hay_mas_es_falso_cuando_cabe_todo(self):
        payload = self._buscar(self.a["admin"], "acme", limit=25)
        grupo = next(g for g in payload["grupos"] if g["tipo"] == "pedido")
        self.assertFalse(grupo["hay_mas"])

    def test_limit_tiene_tope_duro(self):
        payload = self._buscar(self.a["admin"], "acme", limit=9999)
        self.assertEqual(payload["limit"], 25)

    def test_limit_invalido_cae_al_por_defecto(self):
        self.assertEqual(self._buscar(self.a["admin"], "acme", limit="abc")["limit"], 5)

    def test_limit_cero_o_negativo_se_sube_a_1(self):
        self.assertEqual(self._buscar(self.a["admin"], "acme", limit=0)["limit"], 1)
        self.assertEqual(self._buscar(self.a["admin"], "acme", limit=-3)["limit"], 1)


class OrdenBordadoBusquedaTests(BusquedaGlobalBaseTestCase):
    """Órdenes de bordado: visibilidad, alcance de fila y forma de la fila.

    El alcance es el de ``OrdenBordadoViewSet`` (``produccion.scope``): empresa,
    ``activo=True`` y, para quien no es admin, sólo sus ``sucursales_permitidas()``.
    """

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        # Segunda sucursal de la empresa A, con su propia OB. Los usuarios de
        # producción de abajo tienen como única sucursal la principal de A.
        cls.sucursal_a2 = Sucursal.objects.create(
            empresa=cls.a["empresa"], codigo="AC2", nombre="acme-search 2"
        )
        cls.ob_otra_sucursal = OrdenesBordado.objects.create(
            empresa=cls.a["empresa"],
            sucursal=cls.sucursal_a2,
            pedido=cls.a["pedido"],
            folio_bordado="2026-OB-00029",
        )

    def _usuario_con(self, sufijo, claves=()):
        user = Usuario.objects.create(
            username=f"ob-{sufijo}",
            email=f"ob-{sufijo}@acme-search.test",
            empresa=self.a["empresa"],
            sucursal_default=self.a["sucursal"],
        )
        if claves:
            rol = self._rol_con(self.a["empresa"], f"rol-ob-{sufijo}", claves)
            UsuarioRol.objects.create(usuario=user, rol=rol, empresa=self.a["empresa"])
        return user

    def _tipos(self, user, q="OB-"):
        return [g["tipo"] for g in self._buscar(user, q)["grupos"]]

    # --- visibilidad ----------------------------------------------------------

    def test_codigo_de_seccion_basta(self):
        self.assertIn("orden_bordado", self._tipos(self._usuario_con("sec", ["R-PRODUCCION-OB"])))

    def test_codigo_de_modulo_solo_no_basta(self):
        """``R-PRODUCCION`` no abre la sección de OB en el frontend."""
        self.assertNotIn("orden_bordado", self._tipos(self._usuario_con("mod", ["R-PRODUCCION"])))

    def test_sin_el_codigo_de_seccion_se_omite(self):
        user = self._usuario_con("otros", ["R-PRODUCCION-OR", "R-PRODUCCION-CM", "R-CRM-PEDIDOS"])
        self.assertNotIn("orden_bordado", self._tipos(user))

    def test_deny_oculta_la_entidad_si_nada_mas_la_concede(self):
        user = self._usuario_con("deny", ["R-PRODUCCION-OB"])
        self.assertIn("orden_bordado", self._tipos(user))
        UsuarioPermiso.objects.create(
            usuario=user,
            permiso=Permiso.objects.get(clave="R-PRODUCCION-OB"),
            tipo=UsuarioPermiso.TIPO_DENY,
        )
        self.assertNotIn("orden_bordado", self._tipos(user))

    # --- alcance de fila ------------------------------------------------------

    def test_ob_de_otra_empresa_no_aparece(self):
        """``OB-000`` está en el folio de las OBs de AMBAS empresas."""
        payload = self._buscar(self.a["admin"], "OB-000")
        self.assertEqual(
            sorted(self._ids(payload, "orden_bordado")),
            sorted([self.a["orden_bordado"].pk, self.ob_otra_sucursal.pk]),
        )
        self.assertNotIn(self.b["orden_bordado"].pk, self._ids(payload, "orden_bordado"))

    def test_superuser_ve_solo_su_empresa_activa(self):
        payload = self._buscar(self.superuser_a, "OB-000")
        self.assertEqual(
            sorted(self._ids(payload, "orden_bordado")),
            sorted([self.a["orden_bordado"].pk, self.ob_otra_sucursal.pk]),
        )
        self.assertEqual(self._ids(self._buscar(self.superuser, "OB-000"), "orden_bordado"), [])

    def test_no_admin_no_ve_ob_fuera_de_sus_sucursales(self):
        user = self._usuario_con("suc", ["R-PRODUCCION-OB"])
        payload = self._buscar(user, "OB-000")
        self.assertEqual(self._ids(payload, "orden_bordado"), [self.a["orden_bordado"].pk])

    def test_no_admin_ve_la_sucursal_que_le_da_el_m2m(self):
        user = self._usuario_con("m2m", ["R-PRODUCCION-OB"])
        user.sucursales.add(self.sucursal_a2)
        payload = self._buscar(user, "OB-000")
        self.assertEqual(
            sorted(self._ids(payload, "orden_bordado")),
            sorted([self.a["orden_bordado"].pk, self.ob_otra_sucursal.pk]),
        )

    def test_ob_con_soft_delete_no_aparece(self):
        self.a["orden_bordado"].soft_delete()
        payload = self._buscar(self.a["admin"], "OB-000")
        self.assertEqual(self._ids(payload, "orden_bordado"), [self.ob_otra_sucursal.pk])

    # --- coincidencia ---------------------------------------------------------

    def test_folio_coincide_por_subcadena(self):
        """El folio es NOMBRE (``icontains``): el año va delante, así que lo que la
        gente teclea —``OB-00027``, ``00027``— está en medio del folio."""
        for q in ("2026-OB", "2026-ob-00027", "OB-00027", "ob-00027", "00027"):
            with self.subTest(q=q):
                payload = self._buscar(self.a["admin"], q)
                self.assertIn(self.a["orden_bordado"].pk, self._ids(payload, "orden_bordado"))
        payload = self._buscar(self.a["admin"], "00027")
        self.assertEqual(self._ids(payload, "orden_bordado"), [self.a["orden_bordado"].pk])

    def test_q_de_2_caracteres_no_devuelve_ordenes(self):
        """Sin campos CÓDIGO, por debajo de 3 caracteres no se consulta nada: el
        grupo llega vacío, igual que clientes y cotizaciones."""
        payload = self._buscar(self.a["admin"], "OB")
        grupo = next(g for g in payload["grupos"] if g["tipo"] == "orden_bordado")
        self.assertEqual(grupo["resultados"], [])
        self.assertFalse(grupo["hay_mas"])

    def test_solo_coincide_por_su_folio(self):
        """Ni el folio del pedido ni el nombre del cliente encuentran la OB."""
        for q in ("P-00027", "acme"):
            with self.subTest(q=q):
                payload = self._buscar(self.a["admin"], q)
                self.assertEqual(self._ids(payload, "orden_bordado"), [])

    # --- forma de la fila -----------------------------------------------------

    def test_fila_lleva_folio_pedido_cliente_y_estatus_legible(self):
        payload = self._buscar(self.a["admin"], "OB-00027")
        grupo = next(g for g in payload["grupos"] if g["tipo"] == "orden_bordado")
        self.assertEqual(grupo["etiqueta"], "Órdenes de bordado")
        self.assertEqual(
            grupo["resultados"][0],
            {
                "tipo": "orden_bordado",
                "id": self.a["orden_bordado"].pk,
                "codigo": "2026-OB-00027",
                "titulo": "2026-OB-00027",
                "subtitulo": f"P-00027 · {self.a['cliente'].razon_social}",
                "estatus": "Sin trabajar",
            },
        )

    def test_subtitulo_degrada_si_el_pedido_no_tiene_folio(self):
        self.a["pedido"].folio = None
        self.a["pedido"].save(update_fields=["folio"])
        payload = self._buscar(self.a["admin"], "OB-00027")
        fila = next(g for g in payload["grupos"] if g["tipo"] == "orden_bordado")["resultados"][0]
        self.assertEqual(fila["subtitulo"], self.a["cliente"].razon_social)

    # --- coste ----------------------------------------------------------------

    def test_coste_no_crece_con_el_numero_de_filas(self):
        """Pedido y cliente salen del ``select_related``: sin N+1 por fila."""
        user = self._usuario_con("coste", ["R-PRODUCCION-OB"])

        def consultas():
            client = APIClient()
            client.force_authenticate(user=user)
            with CaptureQueriesContext(connection) as capturadas:
                resp = client.get(f"{SEARCH_URL}?q=OB-")
            self.assertEqual(resp.status_code, 200)
            return len(capturadas), resp.json()

        coste_1, payload = consultas()
        self.assertEqual(len(self._ids(payload, "orden_bordado")), 1)
        for i in range(3):
            OrdenesBordado.objects.create(
                empresa=self.a["empresa"],
                sucursal=self.a["sucursal"],
                pedido=self.a["pedido"],
                folio_bordado=f"2026-OB-1000{i}",
            )
        coste_4, payload = consultas()
        self.assertEqual(len(self._ids(payload, "orden_bordado")), 4)
        self.assertEqual(coste_4, coste_1)


class _OrdenTrabajoBusquedaMixin:
    """Batería de ``OrdenBordadoBusquedaTests`` para las otras órdenes de trabajo.

    Reflejante y corte de manga siguen la plantilla de la OB: alcance de su propio
    ViewSet (``produccion.scope``), folio como NOMBRE (subcadena, 3+ caracteres),
    sólo su clave de sección y la misma forma de fila. Cada subclase declara su
    modelo, su campo de folio y la serie real de su folio.
    """

    TIPO = None
    ETIQUETA = None
    MODEL = None
    FOLIO_FIELD = None
    SERIE = None  # "OR" / "CM": ``<año>-<serie>-<consecutivo>``, como en producción.
    CLAVE = None
    ESTATUS_INICIAL = "Pendiente"

    @classmethod
    def _orden(cls, tenant, folio, sucursal=None):
        return cls.MODEL.objects.create(
            empresa=tenant["empresa"],
            sucursal=sucursal or tenant["sucursal"],
            pedido=tenant["pedido"],
            **{cls.FOLIO_FIELD: folio},
        )

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        # Mismo consecutivo base en las dos empresas: ``<SERIE>-000`` está en el
        # folio de ambas, así que una fuga de aislamiento se vería al buscarlo.
        cls.orden_a = cls._orden(cls.a, f"2026-{cls.SERIE}-00027")
        cls.orden_b = cls._orden(cls.b, f"2026-{cls.SERIE}-00028")
        # Segunda sucursal de la empresa A, a la que los usuarios no admin de
        # abajo no tienen acceso salvo que se les dé por el M2M.
        cls.sucursal_a2 = Sucursal.objects.create(
            empresa=cls.a["empresa"], codigo="AC2", nombre="acme-search 2"
        )
        cls.orden_otra_sucursal = cls._orden(
            cls.a, f"2026-{cls.SERIE}-00029", sucursal=cls.sucursal_a2
        )

    def _usuario_con(self, sufijo, claves=()):
        user = Usuario.objects.create(
            username=f"{self.TIPO}-{sufijo}",
            email=f"{self.TIPO}-{sufijo}@acme-search.test",
            empresa=self.a["empresa"],
            sucursal_default=self.a["sucursal"],
        )
        if claves:
            rol = self._rol_con(self.a["empresa"], f"rol-{self.TIPO}-{sufijo}", claves)
            UsuarioRol.objects.create(usuario=user, rol=rol, empresa=self.a["empresa"])
        return user

    def _tipos(self, user, q=None):
        return [g["tipo"] for g in self._buscar(user, q or f"{self.SERIE}-")["grupos"]]

    def _grupo(self, payload):
        return next(g for g in payload["grupos"] if g["tipo"] == self.TIPO)

    # --- visibilidad ----------------------------------------------------------

    def test_codigo_de_seccion_basta(self):
        self.assertIn(self.TIPO, self._tipos(self._usuario_con("sec", [self.CLAVE])))

    def test_codigo_de_modulo_solo_no_basta(self):
        """``R-PRODUCCION`` no abre la sección de esta orden en el frontend."""
        self.assertNotIn(self.TIPO, self._tipos(self._usuario_con("mod", ["R-PRODUCCION"])))

    def test_sin_el_codigo_de_seccion_se_omite(self):
        otras = [
            c for c in ("R-PRODUCCION-OB", "R-PRODUCCION-OR", "R-PRODUCCION-CM")
            if c != self.CLAVE
        ]
        user = self._usuario_con("otros", otras + ["R-CRM-PEDIDOS"])
        self.assertNotIn(self.TIPO, self._tipos(user))

    def test_deny_oculta_la_entidad_si_nada_mas_la_concede(self):
        user = self._usuario_con("deny", [self.CLAVE])
        self.assertIn(self.TIPO, self._tipos(user))
        UsuarioPermiso.objects.create(
            usuario=user,
            permiso=Permiso.objects.get(clave=self.CLAVE),
            tipo=UsuarioPermiso.TIPO_DENY,
        )
        self.assertNotIn(self.TIPO, self._tipos(user))

    # --- alcance de fila ------------------------------------------------------

    def test_orden_de_otra_empresa_no_aparece(self):
        payload = self._buscar(self.a["admin"], f"{self.SERIE}-000")
        self.assertEqual(
            sorted(self._ids(payload, self.TIPO)),
            sorted([self.orden_a.pk, self.orden_otra_sucursal.pk]),
        )

    def test_superuser_ve_solo_su_empresa_activa(self):
        payload = self._buscar(self.superuser_a, f"{self.SERIE}-000")
        self.assertEqual(
            sorted(self._ids(payload, self.TIPO)),
            sorted([self.orden_a.pk, self.orden_otra_sucursal.pk]),
        )
        self.assertEqual(self._ids(self._buscar(self.superuser, f"{self.SERIE}-000"), self.TIPO), [])

    def test_no_admin_no_ve_ordenes_fuera_de_sus_sucursales(self):
        user = self._usuario_con("suc", [self.CLAVE])
        payload = self._buscar(user, f"{self.SERIE}-000")
        self.assertEqual(self._ids(payload, self.TIPO), [self.orden_a.pk])

    def test_no_admin_ve_la_sucursal_que_le_da_el_m2m(self):
        user = self._usuario_con("m2m", [self.CLAVE])
        user.sucursales.add(self.sucursal_a2)
        payload = self._buscar(user, f"{self.SERIE}-000")
        self.assertEqual(
            sorted(self._ids(payload, self.TIPO)),
            sorted([self.orden_a.pk, self.orden_otra_sucursal.pk]),
        )

    def test_orden_con_soft_delete_no_aparece(self):
        self.orden_a.soft_delete()
        payload = self._buscar(self.a["admin"], f"{self.SERIE}-000")
        self.assertEqual(self._ids(payload, self.TIPO), [self.orden_otra_sucursal.pk])

    # --- coincidencia ---------------------------------------------------------

    def test_folio_coincide_por_subcadena(self):
        """El año va delante del folio: lo que se teclea está en medio."""
        serie = self.SERIE
        for q in (f"2026-{serie}", f"{serie}-00027", f"{serie.lower()}-00027", "00027"):
            with self.subTest(q=q):
                payload = self._buscar(self.a["admin"], q)
                self.assertIn(self.orden_a.pk, self._ids(payload, self.TIPO))
        payload = self._buscar(self.a["admin"], "00027")
        self.assertEqual(self._ids(payload, self.TIPO), [self.orden_a.pk])

    def test_q_de_2_caracteres_no_devuelve_ordenes(self):
        grupo = self._grupo(self._buscar(self.a["admin"], self.SERIE))
        self.assertEqual(grupo["resultados"], [])
        self.assertFalse(grupo["hay_mas"])

    def test_solo_coincide_por_su_folio(self):
        """Ni el folio del pedido ni el nombre del cliente encuentran la orden."""
        for q in ("P-00027", "acme"):
            with self.subTest(q=q):
                payload = self._buscar(self.a["admin"], q)
                self.assertEqual(self._ids(payload, self.TIPO), [])

    # --- forma de la fila -----------------------------------------------------

    def test_fila_lleva_folio_pedido_cliente_y_estatus_legible(self):
        folio = f"2026-{self.SERIE}-00027"
        grupo = self._grupo(self._buscar(self.a["admin"], folio))
        self.assertEqual(grupo["etiqueta"], self.ETIQUETA)
        self.assertEqual(
            grupo["resultados"][0],
            {
                "tipo": self.TIPO,
                "id": self.orden_a.pk,
                "codigo": folio,
                "titulo": folio,
                "subtitulo": f"P-00027 · {self.a['cliente'].razon_social}",
                "estatus": self.ESTATUS_INICIAL,
            },
        )

    def test_subtitulo_degrada_si_el_pedido_no_tiene_folio(self):
        self.a["pedido"].folio = None
        self.a["pedido"].save(update_fields=["folio"])
        grupo = self._grupo(self._buscar(self.a["admin"], f"{self.SERIE}-00027"))
        self.assertEqual(grupo["resultados"][0]["subtitulo"], self.a["cliente"].razon_social)

    # --- coste ----------------------------------------------------------------

    def test_coste_no_crece_con_el_numero_de_filas(self):
        """Pedido y cliente salen del ``select_related``: sin N+1 por fila."""
        user = self._usuario_con("coste", [self.CLAVE])

        def consultas():
            client = APIClient()
            client.force_authenticate(user=user)
            with CaptureQueriesContext(connection) as capturadas:
                resp = client.get(f"{SEARCH_URL}?q={self.SERIE}-")
            self.assertEqual(resp.status_code, 200)
            return len(capturadas), resp.json()

        coste_1, payload = consultas()
        self.assertEqual(len(self._ids(payload, self.TIPO)), 1)
        for i in range(3):
            self._orden(self.a, f"2026-{self.SERIE}-1000{i}")
        coste_4, payload = consultas()
        self.assertEqual(len(self._ids(payload, self.TIPO)), 4)
        self.assertEqual(coste_4, coste_1)


class OrdenReflejanteBusquedaTests(_OrdenTrabajoBusquedaMixin, BusquedaGlobalBaseTestCase):
    """Órdenes de reflejante: alcance de ``OrdenReflejanteViewSet``."""

    TIPO = "orden_reflejante"
    ETIQUETA = "Órdenes de reflejante"
    MODEL = OrdenesReflejante
    FOLIO_FIELD = "folio_reflejante"
    SERIE = "OR"
    CLAVE = "R-PRODUCCION-OR"


class OrdenCorteMangaBusquedaTests(_OrdenTrabajoBusquedaMixin, BusquedaGlobalBaseTestCase):
    """Órdenes de corte de manga: alcance de ``OrdenesCorteMangaViewSet``.

    La serie real del folio es ``CM`` (``2026-CM-00005``), no ``OCM`` como el
    nombre del campo.
    """

    TIPO = "orden_corte_manga"
    ETIQUETA = "Órdenes de corte de manga"
    MODEL = OrdenesCorteManga
    FOLIO_FIELD = "folio_ocm"
    SERIE = "CM"
    CLAVE = "R-PRODUCCION-CM"


class _GrupoPropioMixin:
    """Atajos compartidos por las suites de una sola entidad."""

    #: ``tipo`` del grupo que mide la suite.
    TIPO = None

    def _usuario_con(self, sufijo, claves=(), sucursal=None):
        user = Usuario.objects.create(
            username=f"{self.TIPO}-{sufijo}",
            email=f"{self.TIPO}-{sufijo}@acme-search.test",
            empresa=self.a["empresa"],
            sucursal_default=sucursal or self.a["sucursal"],
        )
        if claves:
            rol = self._rol_con(self.a["empresa"], f"rol-{self.TIPO}-{sufijo}", claves)
            UsuarioRol.objects.create(usuario=user, rol=rol, empresa=self.a["empresa"])
        return user

    def _tipos(self, user, q):
        return [g["tipo"] for g in self._buscar(user, q)["grupos"]]

    def _grupo(self, payload):
        return next(g for g in payload["grupos"] if g["tipo"] == self.TIPO)

    def _deny(self, user, clave):
        UsuarioPermiso.objects.create(
            usuario=user,
            permiso=Permiso.objects.get(clave=clave),
            tipo=UsuarioPermiso.TIPO_DENY,
        )

    def _coste(self, user, q):
        client = APIClient()
        client.force_authenticate(user=user)
        with CaptureQueriesContext(connection) as capturadas:
            resp = client.get(f"{SEARCH_URL}?q={q}")
        self.assertEqual(resp.status_code, 200)
        return len(capturadas), resp.json()


class FacturaBusquedaTests(_GrupoPropioMixin, BusquedaGlobalBaseTestCase):
    """Facturas: visibilidad, alcance de fila y forma de la fila.

    El alcance es el de ``FacturaViewSet``: empresa y, para quien no es admin, sólo
    sus sucursales (#753, ``finanzas.scope.por_sucursal``), más ``activo=True``.
    """

    TIPO = "factura"

    @classmethod
    def _factura(cls, tenant, folio, **extra):
        return Factura.objects.create(
            empresa=tenant["empresa"],
            sucursal=tenant["sucursal"],
            cliente=tenant["cliente"],
            moneda=cls.moneda,
            folio=folio,
            **extra,
        )

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        # Formato real: ``FAC-<consecutivo>``. ``FAC-000`` es prefijo de las dos
        # empresas: una fuga de aislamiento se vería al buscarlo.
        cls.fac_a = cls._factura(cls.a, "FAC-00027")
        cls.fac_b = cls._factura(cls.b, "FAC-00028")

    # --- visibilidad ----------------------------------------------------------

    def test_codigo_de_seccion_basta(self):
        user = self._usuario_con("sec", ["R-CONTABILIDAD-FACTURACION"])
        self.assertIn("factura", self._tipos(user, "FAC"))

    def test_codigo_de_modulo_solo_basta(self):
        """EC-746: ``R-CONTABILIDAD`` lee todas las secciones de Contabilidad, facturación incluida."""
        user = self._usuario_con("mod", ["R-CONTABILIDAD"])
        self.assertIn("factura", self._tipos(user, "FAC"))

    def test_sin_el_codigo_de_seccion_ni_el_de_modulo_se_omite(self):
        # Ni la sección de clientes de Contabilidad ni la de CxC conceden facturas.
        user = self._usuario_con(
            "otros", ["R-CONTABILIDAD-CLIENTES", "R-CONTABILIDAD-CXC", "R-CRM-PEDIDOS"]
        )
        self.assertNotIn("factura", self._tipos(user, "FAC"))

    def test_deny_oculta_la_entidad_si_nada_mas_la_concede(self):
        user = self._usuario_con("deny", ["R-CONTABILIDAD-FACTURACION"])
        self.assertIn("factura", self._tipos(user, "FAC"))
        self._deny(user, "R-CONTABILIDAD-FACTURACION")
        self.assertNotIn("factura", self._tipos(user, "FAC"))

    # --- alcance de fila ------------------------------------------------------

    def test_factura_de_otra_empresa_no_aparece(self):
        user = self._usuario_con("emp", ["R-CONTABILIDAD-FACTURACION"])
        payload = self._buscar(user, "FAC-000")
        self.assertEqual(self._ids(payload, "factura"), [self.fac_a.pk])

    def test_superuser_ve_solo_su_empresa_activa(self):
        self.assertEqual(self._ids(self._buscar(self.superuser_a, "FAC-000"), "factura"), [self.fac_a.pk])
        self.assertEqual(self._ids(self._buscar(self.superuser, "FAC-000"), "factura"), [])

    def test_acota_por_sucursal_salvo_al_admin(self):
        """EC-812: igual que ``FacturaViewSet`` desde #753, quien no es admin sólo ve
        las facturas de sus sucursales; el admin de empresa, todas."""
        otra = Sucursal.objects.create(
            empresa=self.a["empresa"], codigo="AC3", nombre="acme-search 3"
        )
        ajeno = self._usuario_con("suc", ["R-CONTABILIDAD-FACTURACION"], sucursal=otra)
        self.assertEqual(self._ids(self._buscar(ajeno, "FAC-00027"), "factura"), [])
        propio = self._usuario_con("suc-a", ["R-CONTABILIDAD-FACTURACION"])
        self.assertEqual(self._ids(self._buscar(propio, "FAC-00027"), "factura"), [self.fac_a.pk])
        self.assertEqual(self._ids(self._buscar(self.a["admin"], "FAC-00027"), "factura"), [self.fac_a.pk])

    def test_factura_con_soft_delete_no_aparece(self):
        self.fac_a.soft_delete()
        payload = self._buscar(self.a["admin"], "FAC-000")
        self.assertEqual(self._ids(payload, "factura"), [])

    # --- coincidencia ---------------------------------------------------------

    def test_folio_coincide_por_prefijo_no_por_subcadena(self):
        for q in ("FAC", "fac-00027", "FAC-00027"):
            with self.subTest(q=q):
                payload = self._buscar(self.a["admin"], q)
                self.assertEqual(self._ids(payload, "factura"), [self.fac_a.pk])
        payload = self._buscar(self.a["admin"], "00027")
        self.assertEqual(self._ids(payload, "factura"), [])

    def test_coincide_por_nombre_y_razon_social_del_cliente(self):
        for q in ("comercial acme norte", "ACME NORTE SA DE CV"):
            with self.subTest(q=q):
                payload = self._buscar(self.a["admin"], q)
                self.assertEqual(self._ids(payload, "factura"), [self.fac_a.pk])

    def test_factura_sin_folio_se_encuentra_por_cliente(self):
        sin_folio = self._factura(self.a, None)
        payload = self._buscar(self.a["admin"], "acme norte")
        self.assertIn(sin_folio.pk, self._ids(payload, "factura"))
        fila = next(
            f for f in self._grupo(payload)["resultados"] if f["id"] == sin_folio.pk
        )
        self.assertIsNone(fila["codigo"])
        self.assertEqual(fila["titulo"], self.a["cliente"].razon_social)
        self.assertIsNone(fila["subtitulo"])

    def test_q_de_2_caracteres_va_solo_por_folio(self):
        payload = self._buscar(self.a["admin"], "FA")
        self.assertEqual(self._ids(payload, "factura"), [self.fac_a.pk])
        payload = self._buscar(self.a["admin"], "Ac")
        self.assertEqual(self._ids(payload, "factura"), [])

    # --- forma de la fila -----------------------------------------------------

    def test_fila_lleva_folio_cliente_y_estatus_legible(self):
        payload = self._buscar(self.a["admin"], "FAC-00027")
        grupo = self._grupo(payload)
        self.assertEqual(grupo["etiqueta"], "Facturas")
        self.assertEqual(
            grupo["resultados"][0],
            {
                "tipo": "factura",
                "id": self.fac_a.pk,
                "codigo": "FAC-00027",
                "titulo": "FAC-00027",
                "subtitulo": self.a["cliente"].razon_social,
                "estatus": "Borrador",
            },
        )

    # --- coste ----------------------------------------------------------------

    def test_coste_no_crece_con_el_numero_de_filas(self):
        """El cliente sale del ``select_related``: sin N+1 por fila."""
        user = self._usuario_con("coste", ["R-CONTABILIDAD-FACTURACION"])
        coste_1, payload = self._coste(user, "FAC")
        self.assertEqual(len(self._ids(payload, "factura")), 1)
        for i in range(3):
            self._factura(self.a, f"FAC-1000{i}")
        coste_4, payload = self._coste(user, "FAC")
        self.assertEqual(len(self._ids(payload, "factura")), 4)
        self.assertEqual(coste_4, coste_1)


class ProductoBusquedaTests(_GrupoPropioMixin, BusquedaGlobalBaseTestCase):
    """Productos (``catalogo.ProductoVariante``): visibilidad, alcance y forma.

    El alcance es el de ``ProductoVarianteViewSet`` (``_alcance_empresa``: empresa,
    sin sub-alcance por sucursal) más ``activo=True`` sobre la variante.

    ``R-CATALOGO-PRODUCTOS`` NO existe todavía en el catálogo real de permisos; aquí
    se siembra en la BD de pruebas, como cualquier otra clave (``_rol_con``).
    """

    TIPO = "producto"
    CLAVE = "R-CATALOGO-PRODUCTOS"

    @classmethod
    def _variante(cls, tenant, producto, sku, **extra):
        return ProductoVariante.objects.create(
            producto=producto,
            empresa=tenant["empresa"],
            color=cls.color,
            talla=cls.talla,
            sku=sku,
            precio_base="100.00",
            **extra,
        )

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.color = Color.objects.create(nombre="Marino", codigo="MAR", codigo_hex="#000080")
        cls.talla = Talla.objects.create(nombre="XG")
        # Mismo nombre de producto y mismo prefijo de SKU en las dos empresas: una
        # fuga de aislamiento se vería al buscar cualquiera de los dos. Formato de
        # SKU real: modelo + color + talla concatenados (``10808015XG``).
        cls.prod_a = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.a["empresa"], nombre="Camisola ignifuga")
        cls.prod_b = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.b["empresa"], nombre="Camisola ignifuga")
        cls.var_a = cls._variante(cls.a, cls.prod_a, "1080801XG")
        cls.var_b = cls._variante(cls.b, cls.prod_b, "1080802XG")

    # --- visibilidad ----------------------------------------------------------

    def test_la_clave_de_productos_basta(self):
        self.assertIn("producto", self._tipos(self._usuario_con("sec", [self.CLAVE]), "10808"))

    def test_sin_la_clave_se_omite(self):
        user = self._usuario_con("otros", ["R-WMS-EXISTENCIAS", "R-WMS", "R-COMPRAS"])
        self.assertNotIn("producto", self._tipos(user, "10808"))

    def test_deny_oculta_la_entidad(self):
        user = self._usuario_con("deny", [self.CLAVE])
        self.assertIn("producto", self._tipos(user, "10808"))
        self._deny(user, self.CLAVE)
        self.assertNotIn("producto", self._tipos(user, "10808"))

    # --- alcance de fila ------------------------------------------------------

    def test_producto_de_otra_empresa_no_aparece(self):
        user = self._usuario_con("emp", [self.CLAVE])
        for q in ("10808", "camisola"):
            with self.subTest(q=q):
                payload = self._buscar(user, q)
                self.assertEqual(self._ids(payload, "producto"), [self.var_a.pk])

    def test_superuser_ve_solo_su_empresa_activa(self):
        self.assertEqual(self._ids(self._buscar(self.superuser_a, "10808"), "producto"), [self.var_a.pk])
        self.assertEqual(self._ids(self._buscar(self.superuser, "10808"), "producto"), [])

    def test_no_hay_sub_alcance_por_sucursal(self):
        """Igual que ``ProductoVarianteViewSet``: el alcance es la empresa."""
        otra = Sucursal.objects.create(
            empresa=self.a["empresa"], codigo="AC4", nombre="acme-search 4"
        )
        user = self._usuario_con("suc", [self.CLAVE], sucursal=otra)
        payload = self._buscar(user, "1080801")
        self.assertEqual(self._ids(payload, "producto"), [self.var_a.pk])

    def test_variante_inactiva_no_aparece(self):
        ProductoVariante.objects.filter(pk=self.var_a.pk).update(activo=False)
        payload = self._buscar(self.a["admin"], "10808")
        self.assertEqual(self._ids(payload, "producto"), [])

    # --- coincidencia ---------------------------------------------------------

    def test_sku_coincide_por_prefijo_no_por_subcadena(self):
        for q in ("10808", "1080801xg", "1080801XG"):
            with self.subTest(q=q):
                payload = self._buscar(self.a["admin"], q)
                self.assertEqual(self._ids(payload, "producto"), [self.var_a.pk])
        payload = self._buscar(self.a["admin"], "0801XG")
        self.assertEqual(self._ids(payload, "producto"), [])

    def test_coincide_por_nombre_de_la_variante(self):
        # ``ProductoVariante.save()`` arma ``nombre`` como "producto - color - talla":
        # el color sólo está en el nombre de la variante, no en el del producto.
        payload = self._buscar(self.a["admin"], "marino")
        self.assertEqual(self._ids(payload, "producto"), [self.var_a.pk])

    def test_coincide_por_nombre_del_producto(self):
        # Se vacía el nombre de la variante (sin pasar por ``save()``) para que sólo
        # pueda coincidir por ``producto__nombre``.
        ProductoVariante.objects.filter(pk=self.var_a.pk).update(nombre="")
        payload = self._buscar(self.a["admin"], "ignifuga")
        self.assertEqual(self._ids(payload, "producto"), [self.var_a.pk])

    def test_q_de_2_caracteres_va_solo_por_sku(self):
        payload = self._buscar(self.a["admin"], "10")
        self.assertEqual(self._ids(payload, "producto"), [self.var_a.pk])
        payload = self._buscar(self.a["admin"], "Ca")
        self.assertEqual(self._ids(payload, "producto"), [])

    # --- forma de la fila -----------------------------------------------------

    def test_fila_lleva_sku_y_nombre_del_producto(self):
        payload = self._buscar(self.a["admin"], "1080801XG")
        grupo = self._grupo(payload)
        self.assertEqual(grupo["etiqueta"], "Productos")
        self.assertEqual(
            grupo["resultados"][0],
            {
                "tipo": "producto",
                "id": self.var_a.pk,
                "codigo": "1080801XG",
                "titulo": "1080801XG",
                "subtitulo": "Camisola ignifuga",
                "estatus": None,
            },
        )

    # --- coste ----------------------------------------------------------------

    def test_coste_no_crece_con_el_numero_de_filas(self):
        """El producto sale del ``select_related``: sin N+1 por fila."""
        user = self._usuario_con("coste", [self.CLAVE])
        coste_1, payload = self._coste(user, "10808")
        self.assertEqual(len(self._ids(payload, "producto")), 1)
        for i in range(3):
            self._variante(self.a, self.prod_a, f"1080810{i}XG")
        coste_4, payload = self._coste(user, "10808")
        self.assertEqual(len(self._ids(payload, "producto")), 4)
        self.assertEqual(coste_4, coste_1)


class CotizacionQFiltroNoRegresionTests(BusquedaGlobalBaseTestCase):
    """El filtro ``?q=`` de cotizaciones no cambió al extraer el aislamiento."""

    def _cotizaciones(self, user, query=""):
        client = APIClient()
        client.force_authenticate(user=user)
        return client.get(f"{COTIZACIONES_URL}{query}")

    def test_admin_sigue_viendo_solo_su_empresa(self):
        resp = self._cotizaciones(self.a["admin"])
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([r["id"] for r in resp.json()], [self.a["cotizacion"].pk])

    def test_filtro_q_por_cliente_sigue_funcionando(self):
        resp = self._cotizaciones(self.a["admin"], "?q=ACME NORTE")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([r["id"] for r in resp.json()], [self.a["cotizacion"].pk])

    def test_filtro_q_no_cruza_empresas(self):
        resp = self._cotizaciones(self.a["admin"], "?q=ACME SUR")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), [])

    def test_usuario_sin_empresa_con_estatus_invalido_sigue_devolviendo_200(self):
        """Sale antes de ``_apply_filters``: antes daba 200 [] y debe seguir igual.
        Con permiso de lectura (#1020); sin él es 403 antes de llegar aquí."""
        self.assertEqual(self._cotizaciones(self.sin_empresa, "?estatus=abc").status_code, 403)
        _grant_sin_empresa(self.sin_empresa, ["R-CRM-COTIZACIONES"])
        resp = self._cotizaciones(self.sin_empresa, "?estatus=abc")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), [])

    def test_estatus_invalido_sigue_siendo_400_para_quien_si_tiene_alcance(self):
        resp = self._cotizaciones(self.a["admin"], "?estatus=abc")
        self.assertEqual(resp.status_code, 400)


class ClientesUsaElAlcanceCanonicoTests(BusquedaGlobalBaseTestCase):
    """El listado de clientes (el de Mesa de Control desde EC-1049) usa el alcance
    canónico. ``clientes-mesa-control`` reconstruía el suyo desde ``Cliente.objects``
    (y servía borrados); ya no existe (#1764)."""

    URL = "/api/v1/terceros/clientes/"

    def _get(self, user, url=None):
        client = APIClient()
        client.force_authenticate(user=user)
        return client.get(url or self.URL)

    def test_no_sirve_borrados(self):
        self.a["cliente"].soft_delete()
        resp = self._get(self.a["admin"])
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([r["id"] for r in resp.json()], [])

    def test_acotado_a_su_empresa(self):
        resp = self._get(self.a["admin"])
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([r["id"] for r in resp.json()], [self.a["cliente"].pk])

    def test_no_da_nada_a_usuario_sin_empresa(self):
        # Con permiso de lectura (#1020); sin él es 403 antes de llegar al alcance.
        _grant_sin_empresa(self.sin_empresa, ["R-MESACONTROL-CLIENTES"])
        resp = self._get(self.sin_empresa)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), [])

    def test_clientes_mesa_control_ya_no_existe(self):
        base = "/api/v1/terceros/clientes-mesa-control/"
        for url in (base, f"{base}{self.a['cliente'].pk}/"):
            with self.subTest(url=url):
                self.assertEqual(self._get(self.a["admin"], url).status_code, 404)


class HealthChecksTests(TestCase):
    """``/healthz/`` (liveness) y ``/readyz/`` (readiness, valida DB). Sin
    auth: son para monitoreo externo, no para un usuario logueado."""

    def test_healthz_no_toca_la_db(self):
        with CaptureQueriesContext(connection) as ctx:
            resp = APIClient().get("/healthz/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"ok": True})
        self.assertEqual(len(ctx.captured_queries), 0)

    def test_readyz_ok_con_db_disponible(self):
        resp = APIClient().get("/readyz/")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["checks"]["database"]["ok"])
        self.assertIn("latency_ms", body["checks"]["database"])

    def test_readyz_503_si_la_db_falla(self):
        # ``connection`` (default alias) y ``connections["default"]`` resuelven
        # al mismo objeto subyacente -- se parchea el método directamente en
        # vez de reconstruir la cadena de mocks de ``connections`` a mano.
        with patch.object(connection, "cursor", side_effect=Exception("conexión rechazada")):
            resp = APIClient().get("/readyz/")
        self.assertEqual(resp.status_code, 503)
        body = resp.json()
        self.assertFalse(body["ok"])
        self.assertFalse(body["checks"]["database"]["ok"])
        self.assertIn("conexión rechazada", body["checks"]["database"]["error"])


class BusquedaDeOportunidadesTests(BusquedaGlobalBaseTestCase):
    """El buscador global incluye las oportunidades del CRM."""

    def _oportunidad(self, tenant, vendedor, titulo="Uniformes escolares", **extra):
        return Oportunidad.objects.create(
            empresa=tenant["empresa"], vendedor=vendedor, titulo=titulo, **extra
        )

    def test_encuentra_por_titulo_y_por_contacto(self):
        por_titulo = self._oportunidad(self.a, self.a["admin"], "Playeras Bordadas")
        por_contacto = self._oportunidad(self.a, self.a["admin"], "Otro", nombre_contacto="Luis Playero")

        ids = self._ids(self._buscar(self.a["admin"], "playe"), "oportunidad")

        self.assertCountEqual(ids, [por_titulo.pk, por_contacto.pk])

    def test_la_fila_trae_titulo_contacto_y_estado(self):
        op = self._oportunidad(self.a, self.a["admin"], "Chamarras", nombre_contacto="Ana")
        Cotizacion.objects.create(
            empresa=self.a["empresa"], vendedor=self.a["admin"], oportunidad=op, estatus=3
        )

        grupo = next(
            g for g in self._buscar(self.a["admin"], "chamarras")["grupos"] if g["tipo"] == "oportunidad"
        )

        self.assertEqual(grupo["resultados"][0], {
            "tipo": "oportunidad", "id": op.pk, "codigo": None,
            "titulo": "Chamarras", "subtitulo": "Ana", "estatus": "Ganada",
        })

    def test_el_vendedor_solo_ve_las_suyas_y_otra_empresa_ninguna(self):
        mia = self._oportunidad(self.a, self.vendedor_a)
        self._oportunidad(self.a, self.a["admin"])          # de otro vendedor
        self._oportunidad(self.b, self.b["admin"])          # de otra empresa
        rol = self._rol_con(self.a["empresa"], "oportunidades-test", ["R-CRM-OPORTUNIDADES"])
        UsuarioRol.objects.create(usuario=self.vendedor_a, rol=rol, empresa=self.a["empresa"])

        vendedor = self._ids(self._buscar(self.vendedor_a, "uniformes"), "oportunidad")
        admin = self._ids(self._buscar(self.a["admin"], "uniformes"), "oportunidad")

        self.assertEqual(vendedor, [mia.pk])
        self.assertEqual(len(admin), 2)

    def test_las_dadas_de_baja_no_salen(self):
        self._oportunidad(self.a, self.a["admin"], activo=False)

        self.assertEqual(self._ids(self._buscar(self.a["admin"], "uniformes"), "oportunidad"), [])

    def test_el_grupo_se_omite_sin_permiso_y_aparece_con_r_crm(self):
        self._oportunidad(self.a, self.vendedor_a)

        sin_permiso = [g["tipo"] for g in self._buscar(self.vendedor_a, "uniformes")["grupos"]]
        rol = self._rol_con(self.a["empresa"], "crm-modulo-test", ["R-CRM"])
        UsuarioRol.objects.create(usuario=self.vendedor_a, rol=rol, empresa=self.a["empresa"])
        con_modulo = [g["tipo"] for g in self._buscar(self.vendedor_a, "uniformes")["grupos"]]

        self.assertNotIn("oportunidad", sin_permiso)
        self.assertIn("oportunidad", con_modulo)

    def test_las_consultas_no_crecen_con_los_resultados(self):
        self._oportunidad(self.a, self.a["admin"])
        self._buscar(self.a["admin"], "uniformes")

        with CaptureQueriesContext(connection) as pocas:
            self._buscar(self.a["admin"], "uniformes")
        for i in range(20):
            op = self._oportunidad(self.a, self.a["admin"], f"Uniformes {i}", cliente=self.a["cliente"])
            Cotizacion.objects.create(empresa=self.a["empresa"], vendedor=self.a["admin"], oportunidad=op)
        with CaptureQueriesContext(connection) as muchas:
            self._buscar(self.a["admin"], "uniformes")

        self.assertEqual(len(pocas), len(muchas))

    # -- nombre: título -> cliente (si lo ve) -> contacto -> "Oportunidad #id" ----

    def _dar_permiso_crm(self, user):
        rol = self._rol_con(self.a["empresa"], f"crm-{user.username}", ["R-CRM"])
        UsuarioRol.objects.create(usuario=user, rol=rol, empresa=self.a["empresa"])

    def _fila(self, user, q, op):
        grupo = next(g for g in self._buscar(user, q)["grupos"] if g["tipo"] == "oportunidad")
        fila = next(f for f in grupo["resultados"] if f["id"] == op.pk)
        return fila["titulo"], fila["subtitulo"]

    def test_con_titulo_el_subtitulo_es_el_cliente_si_lo_ve_o_el_contacto(self):
        self._dar_permiso_crm(self.vendedor_a)
        cliente = self.a["cliente"]  # vendedor_a NO lo tiene asignado
        del_admin = self._oportunidad(self.a, self.a["admin"], "Chamarras", cliente=cliente, nombre_contacto="Ana")
        del_vendedor = self._oportunidad(self.a, self.vendedor_a, "Chamarras", cliente=cliente, nombre_contacto="Ana")

        self.assertEqual(self._fila(self.a["admin"], "chamarras", del_admin), ("Chamarras", "COMERCIAL ACME Norte SA DE CV"))
        self.assertEqual(self._fila(self.vendedor_a, "chamarras", del_vendedor), ("Chamarras", "Ana"))
        cliente.vendedores.add(self.vendedor_a)
        self.assertEqual(self._fila(self.vendedor_a, "chamarras", del_vendedor), ("Chamarras", "COMERCIAL ACME Norte SA DE CV"))

    def test_sin_titulo_se_nombra_por_el_cliente_si_lo_ve_y_si_no_por_el_contacto(self):
        self._dar_permiso_crm(self.vendedor_a)
        cliente = self.a["cliente"]
        op = self._oportunidad(self.a, self.vendedor_a, "", cliente=cliente, nombre_contacto="Luis Playero")

        self.assertEqual(self._fila(self.a["admin"], "playero", op), ("COMERCIAL ACME Norte SA DE CV", "Luis Playero"))
        self.assertEqual(self._fila(self.superuser_a, "playero", op), ("COMERCIAL ACME Norte SA DE CV", "Luis Playero"))
        self.assertEqual(self._fila(self.vendedor_a, "playero", op), ("Luis Playero", None))
        cliente.vendedores.add(self.vendedor_a)
        self.assertEqual(self._fila(self.vendedor_a, "playero", op), ("COMERCIAL ACME Norte SA DE CV", "Luis Playero"))

    def test_el_admin_ve_el_nombre_del_cliente_aunque_este_de_baja(self):
        self._dar_permiso_crm(self.vendedor_a)
        cliente = self.a["cliente"]
        cliente.vendedores.add(self.vendedor_a)
        op = self._oportunidad(self.a, self.vendedor_a, "", cliente=cliente, nombre_contacto="Luis Playero")
        cliente.soft_delete()

        self.assertEqual(self._fila(self.a["admin"], "playero", op), ("COMERCIAL ACME Norte SA DE CV", "Luis Playero"))
        self.assertEqual(self._fila(self.vendedor_a, "playero", op), ("Luis Playero", None))

    def test_sin_titulo_ni_cliente_se_nombra_por_el_contacto(self):
        op = self._oportunidad(self.a, self.a["admin"], "", nombre_contacto="Luis Playero")

        self.assertEqual(self._fila(self.a["admin"], "playero", op), ("Luis Playero", None))

    def test_sin_nada_se_nombra_por_el_id(self):
        # Sin título, contacto ni cliente no hay texto con qué encontrarla, así que no se
        # puede pasar por ``buscar()``: se arma la página con el mismo queryset que usa
        # (alcance, ``.only()`` y orden) y se comprueba que nombrar no consulta nada.
        self._dar_permiso_crm(self.vendedor_a)
        self.a["cliente"].vendedores.add(self.vendedor_a)
        for user in (self.a["admin"], self.vendedor_a):
            with self.subTest(user=user.username):
                sin_nada = self._oportunidad(self.a, user, "")
                con_cliente = self._oportunidad(self.a, user, "", cliente=self.a["cliente"])
                entidad = next(e for e in REGISTRO if e.tipo == "oportunidad")
                pagina = list(
                    entidad.alcance(user).only(*entidad.campos_only).order_by(*entidad.orden)
                    .filter(pk__in=[sin_nada.pk, con_cliente.pk])
                )

                with CaptureQueriesContext(connection) as ctx:
                    filas = {f["id"]: (f["titulo"], f["subtitulo"]) for f in entidad.filas(user, pagina)}

                self.assertEqual(len(ctx), 0)
                self.assertEqual(filas[sin_nada.pk], (f"Oportunidad #{sin_nada.pk}", None))
                self.assertEqual(filas[con_cliente.pk], ("COMERCIAL ACME Norte SA DE CV", None))

    def test_el_subtitulo_nunca_repite_el_titulo(self):
        # Título igual al nombre del cliente: el subtítulo pasa al contacto, y si no hay, queda vacío.
        con_contacto = self._oportunidad(
            self.a, self.a["admin"], "COMERCIAL ACME Norte SA DE CV", cliente=self.a["cliente"], nombre_contacto="Ana"
        )
        sin_contacto = self._oportunidad(self.a, self.a["admin"], "comercial acme norte sa de cv ", cliente=self.a["cliente"])
        # Sin título, con el contacto igual al nombre del cliente.
        contacto_igual = self._oportunidad(
            self.a, self.a["admin"], "", cliente=self.a["cliente"], nombre_contacto="COMERCIAL ACME Norte SA DE CV"
        )

        self.assertEqual(self._fila(self.a["admin"], "comercial", con_contacto), ("COMERCIAL ACME Norte SA DE CV", "Ana"))
        self.assertEqual(self._fila(self.a["admin"], "comercial", sin_contacto), ("comercial acme norte sa de cv", None))
        self.assertEqual(self._fila(self.a["admin"], "comercial", contacto_igual), ("COMERCIAL ACME Norte SA DE CV", None))

    def test_el_nombre_del_cliente_no_crece_las_consultas(self):
        self._dar_permiso_crm(self.vendedor_a)
        self.a["cliente"].vendedores.add(self.vendedor_a)
        for user in (self.a["admin"], self.vendedor_a):
            self._oportunidad(self.a, user, "", cliente=self.a["cliente"], nombre_contacto="Contacto Uniformes")
        # Títulos que debe ver vendedor_a: el nombre de cada cliente asignado y el contacto
        # de las oportunidades con cliente ajeno.
        esperados = [self.a["cliente"].razon_social]  # razón social; sin ella, el nombre (#1201)

        def consultas(user):
            with CaptureQueriesContext(connection) as ctx:
                self._buscar(user, "uniformes", limit=50)
            return len(ctx)

        for user in (self.a["admin"], self.vendedor_a):
            consultas(user)
        pocas = {u.username: consultas(u) for u in (self.a["admin"], self.vendedor_a)}
        for i in range(10):
            otro = Cliente.objects.create(empresa=self.a["empresa"], nombre=f"Cliente {i}")
            otro.vendedores.add(self.vendedor_a)
            ajeno = Cliente.objects.create(empresa=self.a["empresa"], nombre=f"Ajeno {i}")
            self._oportunidad(self.a, self.vendedor_a, "", cliente=otro, nombre_contacto=f"Contacto Uniformes {i}")
            self._oportunidad(self.a, self.vendedor_a, "", cliente=ajeno, nombre_contacto=f"Otro Uniformes {i}")
            esperados += [otro.nombre, f"Otro Uniformes {i}"]
        muchas = {u.username: consultas(u) for u in (self.a["admin"], self.vendedor_a)}

        self.assertEqual(pocas, muchas)
        titulos = [
            f["titulo"]
            for g in self._buscar(self.vendedor_a, "uniformes", limit=50)["grupos"] if g["tipo"] == "oportunidad"
            for f in g["resultados"]
        ]
        self.assertCountEqual(titulos, esperados)

    # -- búsqueda por el nombre del cliente, solo si el usuario lo ve -------------

    def test_se_encuentra_por_el_nombre_del_cliente_solo_si_lo_ve(self):
        self._dar_permiso_crm(self.vendedor_a)
        cliente = self.a["cliente"]  # "COMERCIAL ACME Norte SA DE CV"; vendedor_a NO lo tiene asignado
        op = self._oportunidad(self.a, self.vendedor_a, "", cliente=cliente, nombre_contacto="Luis")
        del_admin = self._oportunidad(self.a, self.a["admin"], "", cliente=cliente)

        self.assertEqual(self._ids(self._buscar(self.vendedor_a, "norte"), "oportunidad"), [])
        self.assertCountEqual(self._ids(self._buscar(self.a["admin"], "norte"), "oportunidad"), [op.pk, del_admin.pk])
        self.assertCountEqual(self._ids(self._buscar(self.superuser_a, "norte"), "oportunidad"), [op.pk, del_admin.pk])
        self.assertEqual(self._ids(self._buscar(self.superuser, "norte"), "oportunidad"), [])
        # Por el contacto sí la encuentra, nombrada por el contacto.
        self.assertEqual(self._fila(self.vendedor_a, "luis", op), ("Luis", None))

        cliente.vendedores.add(self.vendedor_a)
        self.assertEqual(self._ids(self._buscar(self.vendedor_a, "norte"), "oportunidad"), [op.pk])
        self.assertEqual(self._fila(self.vendedor_a, "norte", op), ("COMERCIAL ACME Norte SA DE CV", "Luis"))

        # Dado de baja: el vendedor ya no lo ve; el admin sí, igual que en el nombre.
        cliente.soft_delete()
        self.assertEqual(self._ids(self._buscar(self.vendedor_a, "norte"), "oportunidad"), [])
        self.assertCountEqual(self._ids(self._buscar(self.a["admin"], "norte"), "oportunidad"), [op.pk, del_admin.pk])

    def test_se_encuentra_y_se_nombra_por_la_razon_social_del_cliente(self):
        # #1201: la razón social es la etiqueta principal; sin ella, el nombre corto.
        cliente = Cliente.objects.create(
            empresa=self.a["empresa"], nombre="Zeta", razon_social="Industrias Ómega SA de CV",
        )
        op = self._oportunidad(self.a, self.a["admin"], "", cliente=cliente)
        self.assertEqual(self._ids(self._buscar(self.a["admin"], "ómega"), "oportunidad"), [op.pk])
        self.assertEqual(self._fila(self.a["admin"], "ómega", op), ("Industrias Ómega SA de CV", None))
        self.assertEqual(self._ids(self._buscar(self.a["admin"], "zeta"), "oportunidad"), [op.pk])

    def test_buscar_por_cliente_no_cruza_empresas_ni_crece_las_consultas(self):
        self._dar_permiso_crm(self.vendedor_a)
        visibles = set()
        for i in range(2):
            propio = Cliente.objects.create(empresa=self.a["empresa"], nombre=f"Textil Propio {i}")
            propio.vendedores.add(self.vendedor_a)
            visibles.add(propio.nombre)
            self._oportunidad(self.a, self.vendedor_a, "", cliente=propio)
        self._oportunidad(self.b, self.b["admin"], "", cliente=Cliente.objects.create(
            empresa=self.b["empresa"], nombre="Textil De Otra Empresa"
        ))

        def medir():
            resultado = {}
            for user in (self.a["admin"], self.vendedor_a):
                with CaptureQueriesContext(connection) as ctx:
                    payload = self._buscar(user, "textil", limit=25)
                titulos = {
                    f["titulo"] for g in payload["grupos"] if g["tipo"] == "oportunidad" for f in g["resultados"]
                }
                resultado[user.username] = (len(ctx), titulos)
            return resultado

        medir()
        pocas = medir()
        for i in range(2, 12):
            propio = Cliente.objects.create(empresa=self.a["empresa"], nombre=f"Textil Propio {i}")
            propio.vendedores.add(self.vendedor_a)
            visibles.add(propio.nombre)
            self._oportunidad(self.a, self.vendedor_a, "", cliente=propio)
            ajeno = Cliente.objects.create(empresa=self.a["empresa"], nombre=f"Textil Ajeno {i}")
            self._oportunidad(self.a, self.vendedor_a, "", cliente=ajeno)
        muchas = medir()

        self.assertEqual({u: n for u, (n, _) in pocas.items()}, {u: n for u, (n, _) in muchas.items()})
        self.assertEqual(muchas[self.vendedor_a.username][1], visibles)
        self.assertNotIn("Textil De Otra Empresa", muchas[self.a["admin"].username][1])
        self.assertEqual(len(muchas[self.a["admin"].username][1]), 22)


class ConfigSatDesmontadaTests(TestCase):
    """EC-679: ``config-sat`` no acotaba por empresa y devolvía ``password_llave``
    en claro. Se desmontó y el admin quedó de solo lectura. EC-685: los secretos
    del CSD (llave, su contraseña y los PEM) ya ni siquiera existen en el modelo."""

    CAMPOS_SECRETOS = ("password_llave", "certificado_pem", "llave_privada_pem", "archivo_key")

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="sat-ec679", razon_social="SAT EC679 SA")
        cls.config = EmpresaSatConfig.objects.create(
            empresa=cls.empresa,
            archivo_cer="sat/csd/sat-ec679/cer_prueba.cer",
            no_certificado="30001000000400002434",
        )
        cls.otra = Empresa.objects.create(codigo="otra-ec679", razon_social="OTRA EC679 SA")
        cls.user = Usuario.objects.create(
            username="user-ec679", email="user@ec679.test", empresa=cls.otra
        )
        cls.staff = Usuario.objects.create(
            username="root-ec679", email="root@ec679.test", is_staff=True, is_superuser=True
        )

    def test_la_ruta_ya_no_existe(self):
        with self.assertRaises(NoReverseMatch):
            reverse("nucleo:api_empresa_sat_config", kwargs={"empresa_id": self.empresa.pk})

        client = APIClient()
        client.force_authenticate(user=self.user)
        url = f"/api/v1/nucleo/empresas/{self.empresa.pk}/config-sat/"
        self.assertEqual(client.get(url).status_code, 404)
        self.assertEqual(client.patch(url, {"password_llave": "x"}).status_code, 404)

    def _login_admin(self):
        self.client.force_login(self.staff, backend="django.contrib.auth.backends.ModelBackend")

    def test_la_definicion_del_modelo_no_declara_secretos_del_csd(self):
        """Revisa la definición del modelo (``_meta``), no el esquema de la BD: las
        columnas siguen ahí hasta que el deploy aplique la migración 0015."""
        nombres = {f.name for f in EmpresaSatConfig._meta.get_fields()}
        for campo in self.CAMPOS_SECRETOS:
            with self.subTest(campo=campo):
                self.assertNotIn(campo, nombres)

    def test_admin_no_muestra_los_secretos(self):
        self._login_admin()
        for url in (
            reverse("admin:nucleo_empresasatconfig_changelist"),
            reverse("admin:nucleo_empresasatconfig_change", args=[self.config.pk]),
        ):
            with self.subTest(url=url):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 200)
                for campo in self.CAMPOS_SECRETOS:
                    self.assertNotContains(resp, campo)

        # Detalle de solo lectura: sin inputs editables, pero con los datos no secretos.
        resp = self.client.get(reverse("admin:nucleo_empresasatconfig_change", args=[self.config.pk]))
        for campo in (*self.CAMPOS_SECRETOS, "archivo_cer"):
            self.assertNotContains(resp, f'name="{campo}"')
        self.assertContains(resp, "30001000000400002434")
        self.assertContains(resp, "cer_prueba.cer")

    def test_admin_es_de_solo_lectura(self):
        self._login_admin()
        change_url = reverse("admin:nucleo_empresasatconfig_change", args=[self.config.pk])

        self.assertEqual(self.client.get(reverse("admin:nucleo_empresasatconfig_add")).status_code, 403)
        self.assertEqual(self.client.post(change_url, {"no_certificado": "otro"}).status_code, 403)
        self.assertEqual(
            self.client.post(
                reverse("admin:nucleo_empresasatconfig_delete", args=[self.config.pk]), {"post": "yes"}
            ).status_code,
            403,
        )
        self.config.refresh_from_db()
        self.assertEqual(self.config.no_certificado, "30001000000400002434")
        self.assertTrue(EmpresaSatConfig.objects.filter(pk=self.config.pk).exists())


class EstructuraImportesTests(SimpleTestCase):
    """EC-784: ``nucleo.importes.Importes`` dice a la vez qué se copia y qué se quita;
    ``sin_importes`` limpia cada nivel anidado sin tocar el original."""

    ESTRUCTURA = None

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from nucleo.importes import Importes

        cls.ESTRUCTURA = Importes(("total",), {"renglones": Importes(("precio",), {"tallas": Importes(("importe",))})})

    def _documento(self):
        return {
            "id": 1, "total": "9.00", "otros": [{"total": "no se toca"}],
            "renglones": [{"id": 2, "precio": "3.00", "tallas": [{"id": 3, "importe": "1.00"}, "no-dict"]}, None],
        }

    def test_quita_cada_nivel_y_deja_lo_demas(self):
        from nucleo.importes import sin_importes

        limpio = sin_importes(self._documento(), self.ESTRUCTURA)
        self.assertEqual(limpio, {
            "id": 1, "otros": [{"total": "no se toca"}],
            "renglones": [{"id": 2, "tallas": [{"id": 3}, "no-dict"]}, None],
        })

    def test_no_modifica_el_original_en_ningun_nivel(self):
        from nucleo.importes import sin_importes

        original = self._documento()
        sin_importes(original, self.ESTRUCTURA)
        self.assertEqual(original, self._documento())


class AlcanceEmpresaActivaTests(SimpleTestCase):
    """EC-816: se trabaja en una empresa a la vez. El M2M ``empresas`` solo dice a
    qué empresas puede cambiarse el usuario; nunca amplía lo que lee o escribe."""

    def test_solo_la_empresa_activa(self):
        from types import SimpleNamespace

        from nucleo.scope import empresa_ids_lectura, es_empresa_activa

        user = SimpleNamespace(empresa_id=7)
        self.assertEqual(empresa_ids_lectura(user), [7])
        self.assertTrue(es_empresa_activa(user, 7))
        self.assertFalse(es_empresa_activa(user, 8))

    def test_sin_empresa_activa_falla_cerrado(self):
        from types import SimpleNamespace

        from nucleo.scope import empresa_ids_lectura, es_empresa_activa

        user = SimpleNamespace(empresa_id=None)
        self.assertEqual(empresa_ids_lectura(user), [])
        self.assertFalse(es_empresa_activa(user, None))



@override_settings(
    CORS_ALLOWED_ORIGINS=["https://front-permitido.example"],
    CORS_ALLOWED_ORIGIN_REGEXES=[],
)
class CorsExposeHeadersTests(SimpleTestCase):
    """EC-824: el front (otro origen) debe poder leer ``Content-Disposition`` en
    las descargas reales. Sin sesión responden 4xx, pero las cabeceras CORS salen
    igual: basta para probar que sus rutas caen en ``CORS_URLS_REGEX``."""

    PERMITIDO = "https://front-permitido.example"

    def _rutas_de_descarga(self):
        return [
            reverse("existencia-reporte-existencias-periodo-exportar"),
            reverse("movimiento-reporte-movimientos-periodo-exportar"),
            reverse("factura-proveedor-pdf-fusionado", kwargs={"pk": 1}),
        ]

    def _get(self, url, origen):
        # Los 401 esperados se capturan aquí para no ensuciar la salida de la suite.
        with self.assertLogs("django.request", level="WARNING"), self.assertLogs("api_logger", level="WARNING"):
            return self.client.get(url, HTTP_ORIGIN=origen)

    def test_origen_permitido_expone_content_disposition(self):
        for url in self._rutas_de_descarga():
            with self.subTest(url=url):
                response = self._get(url, self.PERMITIDO)
                self.assertEqual(response["Access-Control-Allow-Origin"], self.PERMITIDO)
                expuestos = [
                    h.strip().lower() for h in response["Access-Control-Expose-Headers"].split(",")
                ]
                self.assertIn("content-disposition", expuestos)

    def test_origen_no_permitido_no_recibe_cabeceras_cors(self):
        for url in self._rutas_de_descarga():
            with self.subTest(url=url):
                response = self._get(url, "https://ajeno.example")
                self.assertFalse(
                    [h for h in response.headers if h.lower().startswith("access-control-")]
                )


class EnteroEstrictoTests(SimpleTestCase):
    """EC-829: un solo lector de enteros del query string. ``int()`` aceptaba
    ``1_0`` (10), ``+5``, dígitos no ASCII y espacios Unicode, y filtraba otro
    registro en vez de responder 400."""

    def _leer(self, valor, **opciones):
        from nucleo.kpis import entero_estricto

        return entero_estricto(valor, "x", **opciones)

    def _error(self, valor, **opciones):
        from rest_framework.exceptions import ValidationError

        with self.assertRaises(ValidationError) as ctx:
            self._leer(valor, **opciones)
        self.assertEqual(set(ctx.exception.detail), {"x"})
        # Un mensaje en lista, la forma de DRF para un error de campo (#1627).
        self.assertEqual(len(ctx.exception.detail["x"]), 1)
        return str(ctx.exception.detail["x"][0])

    def test_formatos_que_int_aceptaba_son_400(self):
        invalidos = (
            "1_0", "\u0663", "\uff15", "+5", "\xa05", "5\xa0", "1.0", "1e3", "abc", "-", "--5", "5-",
            "1 0", "9" * 20, "1" + "0" * 19, str(2**63),
        )
        for valor in invalidos:
            for opciones in ({}, {"positivo": True}, {"con_signo": True}):
                with self.subTest(valor=valor, **opciones):
                    self.assertEqual(self._error(valor, **opciones), "Debe ser un entero válido.")

    def test_espacios_ascii_y_ceros_a_la_izquierda(self):
        for valor in (" 5 ", "\t5\n", "05", "5"):
            with self.subTest(valor=valor):
                self.assertEqual(self._leer(valor), 5)
        self.assertEqual(self._leer(str(2**63 - 1)), 2**63 - 1)

    def test_vacio_es_none(self):
        for valor in (None, "", "   ", "\t"):
            with self.subTest(valor=valor):
                self.assertIsNone(self._leer(valor))
                self.assertIsNone(self._leer(valor, positivo=True))

    def test_signo_solo_con_con_signo(self):
        self.assertEqual(self._error("-5"), "Debe ser un entero válido.")
        self.assertEqual(self._leer("-5", con_signo=True), -5)
        self.assertEqual(self._leer(" -5 ", con_signo=True), -5)
        self.assertEqual(self._leer(str(-(2**63)), con_signo=True), -(2**63))
        self.assertEqual(self._error(str(-(2**63) - 1), con_signo=True), "Debe ser un entero válido.")

    def test_positivo_rechaza_cero_y_negativos_con_un_solo_mensaje(self):
        self.assertEqual(self._leer("0"), 0)
        for valor in ("0", "00", "-5"):
            with self.subTest(valor=valor):
                self.assertEqual(self._error(valor, positivo=True), "Debe ser un entero mayor a 0.")
        self.assertEqual(self._leer("7", positivo=True), 7)

    def test_entero_param_lee_del_query_string(self):
        from django.http import QueryDict
        from rest_framework.exceptions import ValidationError

        from nucleo.kpis import entero_param

        class Peticion:
            query_params = QueryDict("a=7&b=1_0&c=-2")

        self.assertEqual(entero_param(Peticion, "a"), 7)
        self.assertIsNone(entero_param(Peticion, "falta"))
        self.assertEqual(entero_param(Peticion, "c", con_signo=True), -2)
        with self.assertRaises(ValidationError) as ctx:
            entero_param(Peticion, "b")
        self.assertEqual(ctx.exception.detail, {"b": ["Debe ser un entero válido."]})


class CambiarEmpresaTests(TestCase):
    """``POST /api/v1/nucleo/cambiar-empresa/`` (EC-843): solo el superusuario
    cambia su propia empresa activa, a una empresa activa, y su alcance por
    sucursal se rehace para cumplir EC-844."""

    URL = "/api/v1/nucleo/cambiar-empresa/"

    @classmethod
    def setUpTestData(cls):
        from nucleo.models import Departamento

        cls.a = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.suc_a = Sucursal.objects.create(empresa=cls.a, codigo="MTY", nombre="Monterrey")
        cls.dep_a = Departamento.objects.create(
            empresa=cls.a, sucursal=cls.suc_a, codigo="VTA", nombre="Ventas",
        )
        # Destino con varias sucursales: gana la ACTIVA más antigua (id más bajo,
        # #1050 en de6086c), no la primera por ``codigo`` ni una inactiva.
        cls.b = Empresa.objects.create(codigo="globex", razon_social="GLOBEX SA")
        Sucursal.objects.create(empresa=cls.b, codigo="A01", nombre="Aguascalientes", activo=False)
        cls.suc_b = Sucursal.objects.create(empresa=cls.b, codigo="Z02", nombre="Zacatecas")
        Sucursal.objects.create(empresa=cls.b, codigo="M03", nombre="Mérida")
        cls.sin_sucursales = Empresa.objects.create(codigo="vacia", razon_social="VACIA SA")
        cls.inactiva = Empresa.objects.create(codigo="baja", razon_social="BAJA SA", activo=False)

        cls.operador_b = Usuario.objects.create(
            username="operador_b", email="operador@globex.test", empresa=cls.b,
        )
        cls.operador_a = Usuario.objects.create(
            username="operador_a", email="operador@acme.test", empresa=cls.a,
        )

    def setUp(self):
        self.root = Usuario.objects.create(
            username="root", email="root@acme.test", empresa=self.a,
            sucursal_default=self.suc_a, is_superuser=True,
        )
        self.root.sucursales.set([self.suc_a])
        self.root.departamentos.set([self.dep_a])

    def _cliente(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def _alcance(self, user):
        u = Usuario.objects.get(pk=user.pk)
        return (
            u.empresa_id, u.sucursal_default_id,
            sorted(u.sucursales.values_list("pk", flat=True)),
            sorted(u.departamentos.values_list("pk", flat=True)),
        )

    def _eventos(self):
        from auditoria.models import AuditoriaEvento

        return AuditoriaEvento.objects.filter(accion="CAMBIAR_EMPRESA")

    def test_superusuario_cambia_de_empresa_y_rehace_su_alcance(self):
        from rest_framework_simplejwt.tokens import AccessToken

        # El token se emite ANTES del cambio y se reusa después: la empresa no
        # viaja en el JWT, la siguiente petición la lee de la BD.
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(self.root)}")

        resp = client.post(self.URL, {"empresa": self.b.pk}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(self._alcance(self.root), (self.b.pk, self.suc_b.pk, [], []))
        self.assertEqual(resp.data["empresa"], self.b.pk)
        self.assertEqual(resp.data["empresa_id"], self.b.pk)
        self.assertEqual(resp.data["sucursal_default"], self.suc_b.pk)
        self.assertEqual(resp.data["sucursales"], [])
        self.assertEqual(resp.data["departamentos"], [])

        # Mismo payload que ``GET /api/auth/user/``, que ya ve la empresa nueva.
        perfil = client.get("/api/auth/user/")
        self.assertEqual(perfil.status_code, 200)
        self.assertEqual(resp.data, perfil.data)

        # Un endpoint acotado por empresa ya opera en la nueva: los usuarios de B
        # (él incluido), ninguno de A.
        ids = {u["id"] for u in client.get("/api/v1/usuarios/").data}
        self.assertEqual(ids, {self.operador_b.pk, self.root.pk})
        self.assertNotIn(self.operador_a.pk, ids)

        evento = self._eventos().get()
        self.assertEqual(evento.empresa_id, self.b.pk)
        self.assertEqual(evento.usuario_id, self.root.pk)
        self.assertEqual(evento.id_registro, str(self.root.pk))
        self.assertEqual(evento.antes_json, {
            "empresa": self.a.pk, "sucursal_default": self.suc_a.pk,
            "sucursales": [self.suc_a.pk], "departamentos": [self.dep_a.pk],
        })
        self.assertEqual(evento.despues_json, {
            "empresa": self.b.pk, "sucursal_default": self.suc_b.pk,
            "sucursales": [], "departamentos": [],
        })

    def test_misma_empresa_no_cambia_nada(self):
        antes = self._alcance(self.root)
        client = self._cliente(self.root)

        resp = client.post(self.URL, {"empresa": self.a.pk}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(self._alcance(self.root), antes)
        self.assertEqual(resp.data, client.get("/api/auth/user/").data)
        self.assertFalse(self._eventos().exists())

    def test_empresa_sin_sucursales_deja_sucursal_default_nula(self):
        resp = self._cliente(self.root).post(self.URL, {"empresa": self.sin_sucursales.pk}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(self._alcance(self.root), (self.sin_sucursales.pk, None, [], []))
        self.assertIsNone(resp.data["sucursal_default"])

    def test_superusuario_sin_empresa_puede_elegir_una(self):
        Usuario.objects.filter(pk=self.root.pk).update(empresa=None, sucursal_default=None)
        self.root.sucursales.clear()
        self.root.departamentos.clear()

        resp = self._cliente(self.root).post(self.URL, {"empresa": self.b.pk}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(self._alcance(self.root), (self.b.pk, self.suc_b.pk, [], []))

    def test_no_superusuario_403_aunque_tenga_la_empresa_en_el_m2m(self):
        admin = Usuario.objects.create(
            username="admin", email="admin@acme.test", empresa=self.a,
            sucursal_default=self.suc_a, is_admin_empresa=True,
        )
        multi = Usuario.objects.create(
            username="multi", email="multi@acme.test", empresa=self.a, sucursal_default=self.suc_a,
        )
        multi.empresas.set([self.a, self.b])
        for user in (admin, multi):
            with self.subTest(usuario=user.username):
                antes = self._alcance(user)
                resp = self._cliente(user).post(self.URL, {"empresa": self.b.pk}, format="json")
                self.assertEqual(resp.status_code, 403, resp.data)
                self.assertEqual(self._alcance(user), antes)
        self.assertFalse(self._eventos().exists())

    def test_anonimo_401(self):
        resp = APIClient().post(self.URL, {"empresa": self.b.pk}, format="json")
        self.assertEqual(resp.status_code, 401)

    def test_inactiva_inexistente_o_invalida_responden_igual(self):
        antes = self._alcance(self.root)
        client = self._cliente(self.root)
        cuerpos = set()
        for valor in (self.inactiva.pk, 999_999_999, 2**70, "abc", True):
            with self.subTest(empresa=valor):
                resp = client.post(self.URL, {"empresa": valor}, format="json")
                self.assertEqual(resp.status_code, 400, resp.data)
                cuerpos.add(resp.content)
        self.assertEqual(cuerpos, {'{"empresa":["Empresa no válida."]}'.encode()})
        self.assertEqual(self._alcance(self.root), antes)
        self.assertFalse(self._eventos().exists())

    def test_sin_empresa_en_el_cuerpo_400(self):
        resp = self._cliente(self.root).post(self.URL, {}, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("empresa", resp.data)

    def test_solo_post(self):
        resp = self._cliente(self.root).get(self.URL)
        self.assertEqual(resp.status_code, 405)


class MisEmpresasActivasTests(TestCase):
    """``GET /api/v1/nucleo/mis-empresas/`` ofrece solo empresas a las que se
    puede cambiar (activas, mismo criterio que ``cambiar-empresa``) más la
    empresa activa del usuario aunque esté inactiva (EC-843)."""

    URL = "/api/v1/nucleo/mis-empresas/"
    CAMBIAR = "/api/v1/nucleo/cambiar-empresa/"

    @classmethod
    def setUpTestData(cls):
        cls.a = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.b = Empresa.objects.create(codigo="globex", razon_social="GLOBEX SA")
        cls.baja = Empresa.objects.create(codigo="baja", razon_social="BAJA SA", activo=False)
        cls.baja_actual = Empresa.objects.create(codigo="cerrada", razon_social="CERRADA SA", activo=False)

    def _ids(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        resp = client.get(self.URL)
        self.assertEqual(resp.status_code, 200)
        ids = [e["id"] for e in resp.data]
        self.assertEqual(len(ids), len(set(ids)), "sin duplicados")
        return set(ids)

    @staticmethod
    def _estado(user_id):
        u = Usuario.objects.get(pk=user_id)
        return (
            u.empresa_id, u.sucursal_default_id,
            sorted(u.sucursales.values_list("pk", flat=True)),
            sorted(u.departamentos.values_list("pk", flat=True)),
        )

    def _todas_las_que_acepta_cambiar_empresa(self, user):
        """Ids que ``cambiar-empresa`` acepta (200) para ``user``. Cada intento
        parte del mismo estado: empresa, sucursal por defecto, sucursales,
        departamentos y eventos de auditoría restaurados, y un usuario recién
        leído de la BD (no la instancia del llamador)."""
        from auditoria.models import AuditoriaEvento

        original = self._estado(user.pk)
        eventos_previos = list(AuditoriaEvento.objects.values_list("pk", flat=True))
        aceptadas = set()
        for empresa_id in Empresa.objects.values_list("pk", flat=True):
            client = APIClient()
            client.force_authenticate(user=Usuario.objects.get(pk=user.pk))
            resp = client.post(self.CAMBIAR, {"empresa": empresa_id}, format="json")
            if resp.status_code == 200:
                aceptadas.add(empresa_id)
            # Restaurar sin pasar por el endpoint.
            Usuario.objects.filter(pk=user.pk).update(
                empresa_id=original[0], sucursal_default_id=original[1],
            )
            restaurado = Usuario.objects.get(pk=user.pk)
            restaurado.sucursales.set(original[2])
            restaurado.departamentos.set(original[3])
            AuditoriaEvento.objects.exclude(pk__in=eventos_previos).delete()
            self.assertEqual(self._estado(user.pk), original)
        return aceptadas

    def test_superusuario_no_recibe_empresas_inactivas(self):
        root = Usuario.objects.create(
            username="root", email="root@acme.test", empresa=self.a, is_superuser=True,
        )
        ids = self._ids(root)
        self.assertTrue({self.a.pk, self.b.pk} <= ids)
        self.assertNotIn(self.baja.pk, ids)
        self.assertNotIn(self.baja_actual.pk, ids)

    def test_superusuario_ve_exactamente_lo_que_acepta_cambiar_empresa(self):
        root = Usuario.objects.create(
            username="root", email="root@acme.test", empresa=self.a, is_superuser=True,
        )
        self.assertEqual(self._ids(root), self._todas_las_que_acepta_cambiar_empresa(root))

    def test_la_empresa_actual_sale_aunque_este_inactiva(self):
        root = Usuario.objects.create(
            username="root", email="root@cerrada.test", empresa=self.baja_actual, is_superuser=True,
        )
        ids = self._ids(root)
        self.assertIn(self.baja_actual.pk, ids)
        self.assertNotIn(self.baja.pk, ids)
        # cambiar-empresa no acepta la inactiva; mis-empresas = lo que acepta + la actual.
        self.assertEqual(ids, self._todas_las_que_acepta_cambiar_empresa(root) | {self.baja_actual.pk})

    # #1049 (de6086c): solo el superusuario puede cambiarse de empresa, así que a
    # los demás el M2M ``empresas`` ya no se les ofrece (eran opciones que daban 403).

    def test_m2m_no_se_ofrece_y_conserva_la_actual(self):
        user = Usuario.objects.create(
            username="multi", email="multi@cerrada.test", empresa=self.baja_actual,
        )
        user.empresas.set([self.a, self.baja, self.baja_actual])
        self.assertEqual(self._ids(user), {self.baja_actual.pk})

    def test_m2m_sin_empresa_actual_no_ofrece_nada(self):
        user = Usuario.objects.create(username="libre", email="libre@acme.test")
        user.empresas.set([self.b, self.baja])
        self.assertEqual(self._ids(user), set())

    def test_sin_m2m_solo_su_empresa(self):
        user = Usuario.objects.create(username="op", email="op@acme.test", empresa=self.a)
        self.assertEqual(self._ids(user), {self.a.pk})


class CambiarEmpresaNoOpTests(TestCase):
    """EC-843: pedir la empresa activa actual es siempre un no-op, aunque esté
    inactiva; todo lo demás conserva el mismo 400."""

    URL = "/api/v1/nucleo/cambiar-empresa/"
    ERROR = '{"empresa":["Empresa no válida."]}'.encode()

    @classmethod
    def setUpTestData(cls):
        cls.cerrada = Empresa.objects.create(codigo="cerrada", razon_social="CERRADA SA", activo=False)
        cls.suc = Sucursal.objects.create(empresa=cls.cerrada, codigo="S1", nombre="Sucursal 1")
        cls.otra_inactiva = Empresa.objects.create(codigo="baja", razon_social="BAJA SA", activo=False)

    def _cliente(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def _eventos(self):
        from auditoria.models import AuditoriaEvento

        return AuditoriaEvento.objects.filter(accion="CAMBIAR_EMPRESA")

    def test_empresa_actual_inactiva_es_no_op(self):
        root = Usuario.objects.create(
            username="root", email="root@cerrada.test", empresa=self.cerrada,
            sucursal_default=self.suc, is_superuser=True,
        )
        root.sucursales.set([self.suc])
        client = self._cliente(root)

        resp = client.post(self.URL, {"empresa": self.cerrada.pk}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        root.refresh_from_db()
        self.assertEqual(
            (root.empresa_id, root.sucursal_default_id, list(root.sucursales.values_list("pk", flat=True))),
            (self.cerrada.pk, self.suc.pk, [self.suc.pk]),
        )
        self.assertEqual(resp.data, client.get("/api/auth/user/").data)
        self.assertFalse(self._eventos().exists())

    def test_otra_empresa_inactiva_sigue_siendo_400(self):
        root = Usuario.objects.create(
            username="root", email="root@cerrada.test", empresa=self.cerrada, is_superuser=True,
        )
        resp = self._cliente(root).post(self.URL, {"empresa": self.otra_inactiva.pk}, format="json")
        self.assertEqual((resp.status_code, resp.content), (400, self.ERROR))
        root.refresh_from_db()
        self.assertEqual(root.empresa_id, self.cerrada.pk)

    def test_sin_empresa_valores_invalidos_mismo_400(self):
        root = Usuario.objects.create(username="root", email="root@nada.test", is_superuser=True)
        client = self._cliente(root)
        for valor in (self.otra_inactiva.pk, 999_999_999, "abc", True, 2**70):
            with self.subTest(empresa=valor):
                resp = client.post(self.URL, {"empresa": valor}, format="json")
                self.assertEqual((resp.status_code, resp.content), (400, self.ERROR))
        # ``null`` no llega al no-op aunque el usuario tampoco tenga empresa.
        resp = client.post(self.URL, {"empresa": None}, format="json")
        self.assertEqual(resp.status_code, 400)
        root.refresh_from_db()
        self.assertIsNone(root.empresa_id)
        self.assertFalse(self._eventos().exists())


class CambiarEmpresaFilaBloqueadaTests(TestCase):
    """EC-843 (revisión): la decisión de ``cambiar-empresa`` se toma sobre la fila
    bloqueada, no sobre ``request.user`` (leído al autenticar), y todo cuerpo
    inválido responde el mismo 400."""

    URL = "/api/v1/nucleo/cambiar-empresa/"
    ERROR = '{"empresa":["Empresa no válida."]}'.encode()

    @classmethod
    def setUpTestData(cls):
        cls.activa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.suc_activa = Sucursal.objects.create(empresa=cls.activa, codigo="MTY", nombre="Monterrey")
        cls.inactiva = Empresa.objects.create(codigo="cerrada", razon_social="CERRADA SA", activo=False)

    def _eventos(self):
        from auditoria.models import AuditoriaEvento

        return AuditoriaEvento.objects.filter(accion="CAMBIAR_EMPRESA")

    def _post_con_instancia(self, instancia, body):
        client = APIClient()
        client.force_authenticate(user=instancia)
        return client.post(self.URL, body, format="json")

    def test_no_entra_a_una_inactiva_aunque_request_user_diga_que_es_la_suya(self):
        """Al autenticar estaba en la inactiva; otra petición ya la movió a la
        activa. Pedir la inactiva ya no es no-op: 400 y sigue en la activa."""
        root = Usuario.objects.create(
            username="root", email="root@acme.test", empresa=self.inactiva, is_superuser=True,
        )
        Usuario.objects.filter(pk=root.pk).update(empresa=self.activa, sucursal_default=self.suc_activa)

        resp = self._post_con_instancia(root, {"empresa": self.inactiva.pk})  # ``root`` sigue en la inactiva

        self.assertEqual((resp.status_code, resp.content), (400, self.ERROR))
        self.assertEqual(Usuario.objects.get(pk=root.pk).empresa_id, self.activa.pk)
        self.assertFalse(self._eventos().exists())

    def test_no_op_segun_la_fila_bloqueada(self):
        """Al autenticar estaba en la activa; en la BD ya está en la inactiva.
        Pedir la inactiva es la suya: 200 sin cambios ni auditoría."""
        root = Usuario.objects.create(
            username="root", email="root@acme.test", empresa=self.activa,
            sucursal_default=self.suc_activa, is_superuser=True,
        )
        Usuario.objects.filter(pk=root.pk).update(empresa=self.inactiva, sucursal_default=None)

        resp = self._post_con_instancia(root, {"empresa": self.inactiva.pk})

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.data["empresa"], self.inactiva.pk)
        actual = Usuario.objects.get(pk=root.pk)
        self.assertEqual((actual.empresa_id, actual.sucursal_default_id), (self.inactiva.pk, None))
        self.assertFalse(self._eventos().exists())

    def test_cuerpo_vacio_o_nulo_mismo_400(self):
        for con_empresa in (True, False):
            root = Usuario.objects.create(
                username=f"root{con_empresa}", email=f"root{con_empresa}@acme.test",
                empresa=self.activa if con_empresa else None, is_superuser=True,
            )
            for body in ({}, {"empresa": None}, {"empresa": ""}, {"empresa": [1]}):
                with self.subTest(con_empresa=con_empresa, body=body):
                    resp = self._post_con_instancia(root, body)
                    self.assertEqual((resp.status_code, resp.content), (400, self.ERROR))
            self.assertEqual(
                Usuario.objects.get(pk=root.pk).empresa_id, self.activa.pk if con_empresa else None
            )
        self.assertFalse(self._eventos().exists())

    def test_consultas_del_cambio_no_dependen_del_alcance(self):
        """El cambio lee el alcance una vez para la auditoría y borra directo las
        tablas intermedias: mismo número de consultas con 1 o 3 sucursales."""
        from nucleo.models import Departamento

        destino = Empresa.objects.create(codigo="globex", razon_social="GLOBEX SA")
        Sucursal.objects.create(empresa=destino, codigo="GDL", nombre="Guadalajara")
        conteos = []
        for n in (1, 3):
            sucs = [self.suc_activa] + [
                Sucursal.objects.create(empresa=self.activa, codigo=f"S{n}{i}", nombre=f"S{n}{i}")
                for i in range(n - 1)
            ]
            dep = Departamento.objects.create(
                empresa=self.activa, sucursal=self.suc_activa, codigo=f"D{n}", nombre=f"D{n}",
            )
            root = Usuario.objects.create(
                username=f"root{n}", email=f"root{n}@acme.test", empresa=self.activa,
                sucursal_default=self.suc_activa, is_superuser=True,
            )
            root.sucursales.set(sucs)
            root.departamentos.set([dep])
            with CaptureQueriesContext(connection) as ctx:
                resp = self._post_con_instancia(root, {"empresa": destino.pk})
            self.assertEqual(resp.status_code, 200, resp.data)
            actual = Usuario.objects.get(pk=root.pk)
            self.assertEqual(
                (actual.sucursales.count(), actual.departamentos.count()), (0, 0)
            )
            conteos.append(len(ctx.captured_queries))
        self.assertEqual(conteos[0], conteos[1], conteos)


class MisEmpresasOrdenTests(TestCase):
    """``mis-empresas`` sale en orden estable: ``razon_social`` y luego id."""

    def test_orden_por_razon_social_y_pk(self):
        z = Empresa.objects.create(codigo="z", razon_social="ZETA SA")
        a2 = Empresa.objects.create(codigo="a2", razon_social="ALFA SA")
        m = Empresa.objects.create(codigo="m", razon_social="MEDIA SA")
        a1 = Empresa.objects.create(codigo="a1", razon_social="ALFA SA")
        root = Usuario.objects.create(username="root", email="root@z.test", empresa=z, is_superuser=True)
        client = APIClient()
        client.force_authenticate(user=root)
        ids = [e["id"] for e in client.get("/api/v1/nucleo/mis-empresas/").data]
        esperados = [e.pk for e in sorted((a2, a1, m, z), key=lambda e: (e.razon_social, e.pk))]
        self.assertEqual([i for i in ids if i in set(esperados)], esperados)


class SucursalesPermitidasQTests(TestCase):
    """``nucleo.scope.sucursales_permitidas_q``: mismo conjunto que
    ``Usuario.sucursales_permitidas()`` (M2M + ``sucursal_default``), pero como
    subconsulta dentro de la consulta del llamador, sin viaje aparte a la BD."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme-sq", razon_social="acme-sq SA")
        cls.s1, cls.s2, cls.s3 = (
            Sucursal.objects.create(empresa=cls.empresa, codigo=f"S{i}", nombre=f"S{i}") for i in (1, 2, 3)
        )

    def _usuario(self, nombre, m2m=(), default=None):
        u = Usuario.objects.create(
            username=nombre, email=f"{nombre}@acme-sq.test", empresa=self.empresa, sucursal_default=default,
        )
        u.sucursales.set(m2m)
        return u

    def test_mismo_conjunto_que_sucursales_permitidas(self):
        from nucleo.scope import sucursales_permitidas_q

        casos = (
            self._usuario("m2m", m2m=[self.s1]),
            self._usuario("default", default=self.s2),
            self._usuario("ambas", m2m=[self.s1], default=self.s2),
            self._usuario("ninguna"),
        )
        for u in casos:
            with self.subTest(usuario=u.username):
                q = Sucursal.objects.filter(empresa=self.empresa).filter(sucursales_permitidas_q(u, "pk"))
                self.assertEqual(set(q.values_list("pk", flat=True)), u.sucursales_permitidas())

    def test_no_consulta_hasta_evaluar_el_queryset(self):
        from nucleo.scope import sucursales_permitidas_q

        u = self._usuario("perezoso", m2m=[self.s1, self.s3])
        with self.assertNumQueries(0):
            qs = Sucursal.objects.filter(sucursales_permitidas_q(u, "pk"))
        with self.assertNumQueries(1):
            self.assertEqual(set(qs.values_list("pk", flat=True)), {self.s1.pk, self.s3.pk})


class NombreParaMostrarSqlTests(TestCase):
    """#1262: ``nombre_para_mostrar_sql`` da lo mismo que ``nombre_para_mostrar``."""

    def test_igual_que_la_version_python(self):
        from nucleo.listados import nombre_para_mostrar_sql
        from ventas.utils.helpers import nombre_para_mostrar

        casos = [("Ana", "López"), ("Ana", ""), ("", "López"), ("", ""), ("  ", "  "), (" Ana ", " ")]
        for i, (first, last) in enumerate(casos):
            Usuario.objects.create(username=f"nps{i}", email=f"nps{i}@x.test", first_name=first, last_name=last)
        for u in Usuario.objects.filter(username__startswith="nps").annotate(n=nombre_para_mostrar_sql("")):
            with self.subTest(first=u.first_name, last=u.last_name):
                self.assertEqual(u.n, nombre_para_mostrar(u.first_name, u.last_name, u.email))


class DomicilioFiscalTests(TestCase):
    """``empresa-actual/domicilio-fiscal/`` (#1053, #1079): siempre la empresa activa."""

    URL = "/api/v1/nucleo/empresa-actual/domicilio-fiscal/"

    @classmethod
    def setUpTestData(cls):
        cls.a = Empresa.objects.create(
            codigo="DF-A", razon_social="DF A SA", fiscal_calle="Juárez", fiscal_colonia="Centro",
            fiscal_codigo_postal="64000", fiscal_pais="MEX",
        )
        cls.b = Empresa.objects.create(codigo="DF-B", razon_social="DF B SA", fiscal_calle="Hidalgo")
        cls.admin = Usuario.objects.create(username="df-admin", email="df-admin@x.test", empresa=cls.a, is_admin_empresa=True)
        cls.normal = Usuario.objects.create(username="df-normal", email="df-normal@x.test", empresa=cls.a)
        cls.root = Usuario.objects.create(username="df-root", email="df-root@x.test", empresa=cls.a, is_superuser=True)
        cls.sin_empresa = Usuario.objects.create(username="df-sin", email="df-sin@x.test", is_admin_empresa=True)

    def _cli(self, user):
        c = APIClient()
        c.force_authenticate(user=user)
        return c

    def test_get_devuelve_la_empresa_activa(self):
        for user in (self.normal, self.admin, self.root):
            with self.subTest(user=user.username):
                resp = self._cli(user).get(self.URL)
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.json()["calle"], "Juárez")
                self.assertEqual(resp.json()["codigo_postal"], "64000")

    def test_sin_empresa_responde_400(self):
        c = self._cli(self.sin_empresa)
        for metodo in ("get", "patch", "put"):
            with self.subTest(metodo=metodo):
                resp = getattr(c, metodo)(self.URL, {"calle": "X"}, format="json")
                self.assertEqual(resp.status_code, 400)
                self.assertIn("empresa", resp.json())

    def test_no_admin_no_escribe(self):
        c = self._cli(self.normal)
        for metodo in ("patch", "put"):
            with self.subTest(metodo=metodo):
                self.assertEqual(getattr(c, metodo)(self.URL, {"calle": "X"}, format="json").status_code, 403)
        self.a.refresh_from_db()
        self.assertEqual(self.a.fiscal_calle, "Juárez")

    def test_codigo_postal_de_5_digitos(self):
        c = self._cli(self.admin)
        for cp in ("6400", "640000", "64A00", "64 00"):
            with self.subTest(cp=cp):
                resp = c.patch(self.URL, {"codigo_postal": cp}, format="json")
                self.assertEqual(resp.status_code, 400)
                self.assertIn("codigo_postal", resp.json())
        self.a.refresh_from_db()
        self.assertEqual(self.a.fiscal_codigo_postal, "64000")
        self.assertEqual(c.patch(self.URL, {"codigo_postal": " 01000 "}, format="json").json()["codigo_postal"], "01000")

    def test_put_reemplaza_todo_y_pais_por_omision_mex(self):
        self.a.fiscal_pais = "USA"
        self.a.save(update_fields=["fiscal_pais"])
        resp = self._cli(self.admin).put(self.URL, {"calle": "Morelos"}, format="json")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["pais"], "MEX")
        self.a.refresh_from_db()
        self.assertEqual((self.a.fiscal_calle, self.a.fiscal_colonia, self.a.fiscal_codigo_postal, self.a.fiscal_pais),
                         ("Morelos", "", "", "MEX"))

    def test_patch_parcial_no_toca_otros_campos(self):
        resp = self._cli(self.root).patch(self.URL, {"colonia": "Obispado", "pais": "usa"}, format="json")
        self.assertEqual(resp.status_code, 200)
        self.a.refresh_from_db()
        self.assertEqual((self.a.fiscal_calle, self.a.fiscal_colonia, self.a.fiscal_codigo_postal, self.a.fiscal_pais),
                         ("Juárez", "Obispado", "64000", "USA"))

    def test_nunca_escribe_en_otra_empresa(self):
        """Ni con un ``empresa``/``id`` en el cuerpo: solo la empresa activa."""
        for user in (self.admin, self.root):
            with self.subTest(user=user.username):
                resp = self._cli(user).patch(
                    self.URL, {"calle": f"Calle {user.pk}", "empresa": self.b.pk, "id": self.b.pk}, format="json",
                )
                self.assertEqual(resp.status_code, 200)
                self.a.refresh_from_db()
                self.assertEqual(self.a.fiscal_calle, f"Calle {user.pk}")
        self.b.refresh_from_db()
        self.assertEqual(self.b.fiscal_calle, "Hidalgo")


class LecturaPorCodigoMetodosTests(SimpleTestCase):
    """#1505: un método que la ruta del ViewSet no tiene llega al 405 de DRF y ``OPTIONS``
    sin preflight (``metadata``) describe el endpoint, en vez de un 403 que parecía de
    permisos. Una ``APIView`` (sin ``action`` ni ``action_map``) se sigue negando (#1108)."""

    def _permite(self, metodo, **vista):
        from types import SimpleNamespace

        return LecturaPorCodigo().has_permission(SimpleNamespace(method=metodo), SimpleNamespace(**vista))

    def test_viewset_sin_accion_para_el_metodo_pasa_al_405(self):
        for metodo in ("DELETE", "PUT", "PATCH", "POST", "GET"):
            with self.subTest(metodo=metodo):
                self.assertTrue(self._permite(metodo, action=None, action_map={"get": "list"}))

    def test_metadata_pasa_sin_codigo(self):
        self.assertTrue(self._permite("OPTIONS", action="metadata", action_map={"get": "list"}, codigos_lectura={}))

    def test_apiview_se_sigue_negando(self):
        self.assertFalse(self._permite("GET"))
        self.assertFalse(self._permite("GET", action=None))

    def test_lectura_no_declarada_se_sigue_negando(self):
        vista = {"action": "kpis", "action_map": {"get": "kpis"}, "codigos_lectura": {"list": ("R-X",)}}
        self.assertFalse(self._permite("GET", **vista))
        self.assertFalse(self._permite("HEAD", **vista))
        self.assertTrue(self._permite("GET", acciones_sin_codigo=("kpis",), **vista))


class TokensCifradosTests(TestCase):
    """#850: tokens OAuth/Open Banking cifrados en reposo con ``TextoCifradoField``."""

    @classmethod
    def setUpTestData(cls):
        from usuarios.models import Usuario

        cls.usuario = Usuario.objects.create(username="cifrado@850.test", email="cifrado@850.test")

    def _integracion(self, **tokens):
        from ia.models import CloudIntegration

        return CloudIntegration.objects.create(user=self.usuario, provider="google_drive", **tokens)

    def _crudo(self, obj, campo):
        with connection.cursor() as cursor:
            cursor.execute(f'SELECT "{campo}" FROM "{obj._meta.db_table}" WHERE id = %s', [obj.pk])
            return cursor.fetchone()[0]

    def _escribir_crudo(self, obj, campo, valor):
        with connection.cursor() as cursor:
            cursor.execute(f'UPDATE "{obj._meta.db_table}" SET "{campo}" = %s WHERE id = %s', [valor, obj.pk])

    def _leer(self, obj):
        return type(obj).objects.get(pk=obj.pk)

    def test_se_guarda_cifrado_y_se_lee_en_claro(self):
        integ = self._integracion(access_token="ya29.secreto", refresh_token="1//refresco")
        for campo, claro in (("access_token", "ya29.secreto"), ("refresh_token", "1//refresco")):
            with self.subTest(campo=campo):
                crudo = self._crudo(integ, campo)
                self.assertTrue(crudo.startswith("fernet:"), crudo)
                self.assertNotIn(claro, crudo)
        leida = self._leer(integ)
        self.assertEqual((leida.access_token, leida.refresh_token), ("ya29.secreto", "1//refresco"))
        # La renovación guarda con ``update_fields``: también cifra.
        leida.access_token = "ya29.nuevo"
        leida.save(update_fields=["access_token"])
        self.assertTrue(self._crudo(integ, "access_token").startswith("fernet:"))
        self.assertEqual(self._leer(integ).access_token, "ya29.nuevo")

    def test_vacio_no_se_cifra_y_se_puede_filtrar(self):
        from ia.models import CloudIntegration

        integ = self._integracion(access_token="ya29.secreto", refresh_token="")
        self.assertEqual(self._crudo(integ, "refresh_token"), "")
        self.assertTrue(CloudIntegration.objects.filter(pk=integ.pk, refresh_token="").exists())

    def test_texto_plano_anterior_se_lee_y_se_cifra_al_guardar(self):
        integ = self._integracion()
        self._escribir_crudo(integ, "access_token", "ya29.viejo")
        leida = self._leer(integ)
        self.assertEqual(leida.access_token, "ya29.viejo")
        leida.save()
        self.assertTrue(self._crudo(integ, "access_token").startswith("fernet:"))
        self.assertEqual(self._leer(integ).access_token, "ya29.viejo")

    def test_ilegible_se_lee_vacio_sin_exponer_el_valor(self):
        from cryptography.fernet import Fernet

        integ = self._integracion(access_token="ya29.secreto")
        ajeno = "fernet:" + Fernet(Fernet.generate_key()).encrypt(b"ya29.otro").decode()
        self._escribir_crudo(integ, "access_token", ajeno)
        with self.assertLogs("nucleo.cifrado", level="WARNING") as logs:
            self.assertEqual(self._leer(integ).access_token, "")
        self.assertNotIn("ya29", "".join(logs.output))

    def test_rotacion_con_el_comando(self):
        from io import StringIO

        from cryptography.fernet import Fernet
        from django.core.management import call_command

        integ = self._integracion(access_token="ya29.secreto")
        self._escribir_crudo(integ, "refresh_token", "1//en-claro")
        nueva = Fernet.generate_key().decode()
        with override_settings(FIELD_ENCRYPTION_KEYS=nueva):
            # La clave derivada de SECRET_KEY sigue abriendo lo anterior.
            self.assertEqual(self._leer(integ).access_token, "ya29.secreto")
            call_command("cifrar_tokens", stdout=StringIO())
            for campo, claro in (("access_token", "ya29.secreto"), ("refresh_token", "1//en-claro")):
                with self.subTest(campo=campo):
                    crudo = self._crudo(integ, campo)
                    self.assertEqual(Fernet(nueva).decrypt(crudo[len("fernet:"):].encode()).decode(), claro)

    def test_el_comando_no_pisa_un_ilegible_y_revierte_con_descifrar(self):
        from io import StringIO

        from cryptography.fernet import Fernet
        from django.core.management import call_command

        integ = self._integracion(access_token="ya29.secreto")
        ajeno = "fernet:" + Fernet(Fernet.generate_key()).encrypt(b"x").decode()
        self._escribir_crudo(integ, "refresh_token", ajeno)
        salida = StringIO()
        call_command("cifrar_tokens", "--descifrar", stdout=salida)
        self.assertEqual(self._crudo(integ, "access_token"), "ya29.secreto")
        self.assertEqual(self._crudo(integ, "refresh_token"), ajeno)
        self.assertIn("1 ilegibles", salida.getvalue())

    def test_los_tokens_de_cuenta_bancaria_y_de_google_usan_el_campo_cifrado(self):
        from finanzas.models import CuentaBancaria
        from ia.models import CloudIntegration
        from nucleo.cifrado import TextoCifradoField

        for modelo, campos in ((CloudIntegration, ("access_token", "refresh_token")),
                               (CuentaBancaria, ("token", "refresh_token"))):
            for campo in campos:
                with self.subTest(modelo=modelo.__name__, campo=campo):
                    self.assertIsInstance(modelo._meta.get_field(campo), TextoCifradoField)


class RunnerParaleloTests(SimpleTestCase):
    """#1410: con ``--parallel`` una falla que no se puede serializar se envía como texto
    (``ERP/test_runner.py``) en vez de abortar la corrida con ``MaybeEncodingError``."""

    @staticmethod
    def _exc_info(exc):
        import sys

        try:
            raise exc
        except BaseException:
            return sys.exc_info()

    def test_falla_no_serializable_se_envia_como_texto(self):
        import pickle
        from unittest.mock import MagicMock

        from ERP.test_runner import evento_enviable

        def interna():
            return None

        for exc, tipo, adjunto in ((AssertionError("con función local"), AssertionError, interna),
                                   (RuntimeError("con mock"), Exception, MagicMock())):
            with self.subTest(tipo=type(exc).__name__):
                exc.adjunto = adjunto
                enviable = evento_enviable(("addFailure", 3, self._exc_info(exc)))
                pickle.dumps(enviable)
                nombre, indice, (clase, valor, tb) = enviable
                self.assertEqual((nombre, indice, clase, tb), ("addFailure", 3, tipo, None))
                self.assertIn(str(exc), str(valor))
                self.assertIn(type(exc).__name__, str(valor))

    def test_evento_serializable_no_cambia(self):
        from ERP.test_runner import evento_enviable

        evento = ("addFailure", 0, self._exc_info(AssertionError("normal")))
        self.assertIs(evento_enviable(evento), evento)
        self.assertEqual(evento_enviable(("addSuccess", 1)), ("addSuccess", 1))

    def test_subtest_no_serializable(self):
        from ERP.test_runner import evento_enviable

        no_serializable = lambda: None  # noqa: E731
        err = self._exc_info(AssertionError("1 != 2"))
        nombre, indice, (clase, valor, _) = evento_enviable(("addSubTest", 5, no_serializable, err))
        self.assertEqual((nombre, indice, clase), ("addError", 5, AssertionError))
        self.assertIn("1 != 2", str(valor))
        self.assertIsNone(evento_enviable(("addSubTest", 5, no_serializable, None)))

    def test_el_resultado_remoto_no_relanza_y_el_runner_entrega_eventos_enviables(self):
        import pickle

        from ERP.test_runner import ResultadoRemoto, evento_enviable

        def interna():
            return None

        exc = AssertionError("falla")
        exc.adjunto = interna
        resultado = ResultadoRemoto()
        resultado.startTest(self)
        resultado.addFailure(self, self._exc_info(exc))
        pickle.dumps([evento_enviable(e) for e in resultado.events])


class TextoDeBusquedaConByteNuloTests(TestCase):
    """#1577: ``?q=``/``?search=`` con un byte nulo es ``400 {<parámetro>: ...}`` y no
    500 (``q_param``): PostgreSQL no acepta NUL en un texto."""

    URLS = (
        ("/api/v1/search/", "q"),
        ("/api/v1/ventas/cotizaciones/", "q"),
        ("/api/v1/ventas/pedidos/", "q"),
        ("/api/v1/ventas/oportunidades/", "q"),
        ("/api/v1/ventas/stock-digital/", "q"),
        ("/api/v1/seguridad/permisos/", "q"),
        ("/api/v1/nucleo/sat/prod-serv/", "q"),
        ("/api/v1/nucleo/sat/unidades/", "q"),
        ("/api/v1/wms/surtido-pedidos/", "q"),
        ("/api/v1/wms/etiquetas-rfid/buscar/", "q"),
        ("/api/v1/wms/etiquetas-rfid/onboarding/", "q"),
        ("/api/v1/inventarios/skus-muestra/", "search"),
    )

    @classmethod
    def setUpTestData(cls):
        empresa = Empresa.objects.create(codigo="q1577", razon_social="Q1577 SA")
        cls.usuario = Usuario.objects.create(
            username="q1577", email="q1577@q1577.test", empresa=empresa, is_superuser=True,
        )

    def test_byte_nulo_es_400(self):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        for url, nombre in self.URLS:
            with self.subTest(url=url):
                self.assertEqual(client.get(url, {nombre: "abc"}).status_code, 200)
                resp = client.get(url, {nombre: "a\x00b"})
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(resp.json(), {nombre: ["No se permiten caracteres nulos."]})


class IdDeBusquedaTests(SimpleTestCase):
    """#1864/#1863: ``id_de_busqueda`` lee el id que el front pinta como "#<id>" (un
    pedido sin folio, una cotización) dentro de un ``?q=``: ``#`` opcional, dígitos
    ASCII con ceros a la izquierda, dentro de bigint. Lo demás es ``None``, nunca una
    excepción: el ``q`` sigue buscando como texto."""

    def _id(self, q):
        from nucleo.selectores import id_de_busqueda

        return id_de_busqueda(q)

    def test_digitos_con_o_sin_gato_y_ceros(self):
        casos = {
            "123": 123, "#123": 123, "# 123": 123, "#  \t123": 123, "#00123": 123, "01850": 1850,
            "0" * 5000 + "5": 5, "#" + "0" * 5000 + "5": 5, str(2**63 - 1): 2**63 - 1,
        }
        for q, esperado in casos.items():
            with self.subTest(q=q[:30]):
                self.assertEqual(self._id(q), esperado)

    def test_lo_demas_es_none_sin_excepcion(self):
        for q in (
            None, "", "#", "# ", "##12", "# #12", "0", "#0", "000", "12a", "a12", "1 2", "12#", "²", "١٢",
            "\uff15", "-5", "+5", "1_0", "1.0", "1e3", "#\xa012", "9" * 19, str(2**63), "1" * 5000,
            "#" + "1" * 5000, "#" * 5000,
        ):
            with self.subTest(q=(q or "")[:30]):
                self.assertIsNone(self._id(q))


class CatalogosSatPaginacionTests(TestCase):
    """#1661: ``sat/prod-serv/`` y ``sat/unidades/`` con paginación opcional. Sin
    ``?limit=`` el arreglo completo de siempre (mismos campos y valores); con él,
    ``{count, next, previous, results}``. ``?q=`` se conserva, en orden de código."""

    PROD_SERV = "/api/v1/nucleo/sat/prod-serv/"
    UNIDADES = "/api/v1/nucleo/sat/unidades/"

    @classmethod
    def setUpTestData(cls):
        from nucleo.models import SatClaveProdServ, SatClaveUnidad

        empresa = Empresa.objects.create(codigo="sat1661", razon_social="SAT 1661 SA")
        cls.usuario = Usuario.objects.create(username="sat1661", email="sat1661@sat.test", empresa=empresa)
        for codigo, descripcion in (("53101600", "Camisas"), ("10101500", "Animales vivos"),
                                    ("53101500", "Pantalones"), ("43211500", "Computadoras")):
            SatClaveProdServ.objects.create(codigo=codigo, descripcion=descripcion)
        SatClaveProdServ.objects.create(codigo="53101601", descripcion="Camisa inactiva", activo=False)
        for codigo, descripcion in (("H87", "Pieza"), ("E48", "Unidad de servicio"), ("KGM", "Kilogramo")):
            SatClaveUnidad.objects.create(codigo=codigo, descripcion=descripcion)

    def setUp(self):
        self.client_api = APIClient()
        self.client_api.force_authenticate(user=self.usuario)

    def _get(self, url, **params):
        resp = self.client_api.get(url, params)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def test_sin_limit_regresa_el_arreglo_completo_de_siempre(self):
        from nucleo.api.serializers import SatClaveProdServSerializer
        from nucleo.models import SatClaveProdServ

        data = self._get(self.PROD_SERV)
        esperado = SatClaveProdServSerializer(
            SatClaveProdServ.objects.filter(activo=True).order_by("codigo"), many=True).data
        self.assertEqual(data, [dict(fila) for fila in esperado])
        self.assertEqual([f["codigo"] for f in data], ["10101500", "43211500", "53101500", "53101600"])

    def test_con_limit_pagina_en_orden_de_codigo(self):
        pagina = self._get(self.PROD_SERV, limit=2, offset=1)
        self.assertEqual(pagina["count"], 4)
        self.assertEqual([f["codigo"] for f in pagina["results"]], ["43211500", "53101500"])
        self.assertIsNotNone(pagina["next"])
        self.assertIsNotNone(pagina["previous"])
        self.assertEqual(set(pagina["results"][0]), {"id_sat_prodserv", "codigo", "descripcion", "activo"})

    def test_q_busca_en_codigo_o_descripcion_con_y_sin_limit(self):
        self.assertEqual([f["descripcion"] for f in self._get(self.PROD_SERV, q="CAMISA")], ["Camisas"])
        self.assertEqual([f["codigo"] for f in self._get(self.PROD_SERV, q="5310")], ["53101500", "53101600"])
        pagina = self._get(self.PROD_SERV, q="5310", limit=1)
        self.assertEqual((pagina["count"], [f["codigo"] for f in pagina["results"]]), (2, ["53101500"]))

    def test_q_no_distingue_acentos(self):
        """#1833: ``?q=`` no distingue acentos en la descripción (á é í ó ú ü y ñ, en
        mayúsculas o minúsculas) en prod-serv y unidades: ``camion`` encuentra «Camión» y
        ``camión`` encuentra «CAMION»; la ñ cuenta como n."""
        from nucleo.models import SatClaveProdServ, SatClaveUnidad

        for codigo, descripcion in (
            ("25101500", "Camión de carga"), ("25101501", "CAMION GRUA"), ("10111300", "Pingüinos"),
            ("60141000", "Juguetes para niño"), ("46181500", "Cañones de agua"), ("10151500", "ÁRBOLES FRUTALES"),
        ):
            SatClaveProdServ.objects.create(codigo=codigo, descripcion=descripcion)
        for codigo, descripcion in (("MTQ", "Metro cúbico"), ("DAY", "Día")):
            SatClaveUnidad.objects.create(codigo=codigo, descripcion=descripcion)
        for q in ("camion", "camión", "CAMIÓN", "CAMION", "Camión"):
            with self.subTest(q=q):
                self.assertEqual([f["codigo"] for f in self._get(self.PROD_SERV, q=q)], ["25101500", "25101501"])
                pagina = self._get(self.PROD_SERV, q=q, limit=1)
                self.assertEqual((pagina["count"], [f["codigo"] for f in pagina["results"]]), (2, ["25101500"]))
                self.assertEqual(set(pagina["results"][0]), {"id_sat_prodserv", "codigo", "descripcion", "activo"})
        for url, q, codigos in (
            (self.PROD_SERV, "pinguino", ["10111300"]), (self.PROD_SERV, "PINGÜINO", ["10111300"]),
            (self.PROD_SERV, "nino", ["60141000"]), (self.PROD_SERV, "NIÑO", ["60141000"]),
            (self.PROD_SERV, "canon", ["46181500"]), (self.PROD_SERV, "cañon", ["46181500"]),
            (self.PROD_SERV, "arbol", ["10151500"]), (self.PROD_SERV, "Árbol", ["10151500"]),
            (self.UNIDADES, "cubico", ["MTQ"]), (self.UNIDADES, "CÚBICO", ["MTQ"]),
            (self.UNIDADES, "dia", ["DAY"]), (self.UNIDADES, "día", ["DAY"]),
        ):
            with self.subTest(url=url, q=q):
                self.assertEqual([f["codigo"] for f in self._get(url, q=q)], codigos)

    def test_q_por_codigo_y_comodines_literales(self):
        """#1833: la búsqueda por código no cambia, y ``%``, ``_`` y ``\\`` del término se
        buscan tal cual, no como comodines de ``LIKE``."""
        from nucleo.models import SatClaveProdServ

        SatClaveProdServ.objects.create(codigo="11161800", descripcion="Tela 50% algodón")
        self.assertEqual([f["codigo"] for f in self._get(self.PROD_SERV, q="5310")], ["53101500", "53101600"])
        self.assertEqual([f["codigo"] for f in self._get(self.UNIDADES, q="h87")], ["H87"])
        for q, codigos in (
            ("50%", ["11161800"]), ("50% ALGODON", ["11161800"]), ("%", ["11161800"]),
            ("_", []), ("\\", []), ("cami_as", []),
        ):
            with self.subTest(q=q):
                self.assertEqual([f["codigo"] for f in self._get(self.PROD_SERV, q=q)], codigos)

    def test_q_usa_los_indices_gin_de_prod_serv(self):
        """#1833: el filtro de la descripción usa la misma expresión que el índice
        ``sat_prodserv_desc_sa_trgm``: con 3 o más caracteres el ``OR`` va por un
        ``BitmapOr`` de los dos GIN. Si filtro e índice divergen, el índice deja de usarse
        sin avisar y vuelve el Seq Scan de las 52 mil filas (#1661). Sin ORDER BY (que
        podría elegir el btree de ``codigo``) y sin Seq Scan, sólo queda ese plan."""
        from rest_framework.request import Request
        from rest_framework.test import APIRequestFactory

        from nucleo.api.api_views import SatClaveProdServViewSet

        request = Request(APIRequestFactory().get("/", {"q": "camión"}))
        qs = SatClaveProdServViewSet(request=request, format_kwarg=None).get_queryset().order_by()
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL enable_seqscan = off")
        plan = qs.explain()
        for nodo in ("BitmapOr", "sat_prodserv_codigo_up_trgm", "sat_prodserv_desc_sa_trgm"):
            self.assertIn(nodo, plan)

    def test_unidades_tambien_pagina(self):
        self.assertEqual([f["codigo"] for f in self._get(self.UNIDADES)], ["E48", "H87", "KGM"])
        pagina = self._get(self.UNIDADES, limit=1, q="pieza")
        self.assertEqual(pagina["count"], 1)
        self.assertEqual(set(pagina["results"][0]), {"id_sat_unidad", "codigo", "descripcion", "activo"})

    def test_limit_u_offset_invalidos_responden_400(self):
        for params, campo in (({"limit": "abc"}, "limit"), ({"limit": 0}, "limit"),
                              ({"limit": 5, "offset": -1}, "offset")):
            with self.subTest(params=params):
                resp = self.client_api.get(self.PROD_SERV, params)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn(campo, resp.json())

    def test_el_listado_es_una_sola_consulta_sin_limit_y_dos_con_el(self):
        for params, consultas in (
            # «pantalón» encuentra «Pantalones» sin distinguir acentos (#1833).
            ({}, 1), ({"limit": 2}, 2), ({"q": "cam", "limit": 2}, 2), ({"q": "pantalón"}, 1),
            ({"q": "pantalón", "limit": 2}, 2),
        ):
            with self.subTest(params=params), CaptureQueriesContext(connection) as ctx:
                self.client_api.get(self.PROD_SERV, params)
            self.assertEqual(len([q for q in ctx.captured_queries if "sat_clave_prodserv" in q["sql"]]), consultas)

    def test_ordering_sigue_valiendo(self):
        data = self._get(self.PROD_SERV, ordering="-descripcion", limit=2)
        self.assertEqual([f["descripcion"] for f in data["results"]], ["Pantalones", "Computadoras"])

    def test_ordering_desempata_por_codigo(self):
        """#1834: ``?ordering=descripcion`` reemplazaba el orden por código sin desempate:
        con descripciones repetidas y ``limit``/``offset`` las filas se repetían o se
        perdían entre páginas. Desempata por ``codigo`` (único) en la dirección del primer
        campo; lo que ya manda el front (``-descripcion,codigo``) no cambia."""
        from nucleo.models import SatClaveProdServ, SatClaveUnidad

        # Fuera del orden de código: sin desempate salían en el orden físico.
        for codigo in ("99999999", "11111111", "55555555"):
            SatClaveProdServ.objects.create(codigo=codigo, descripcion="Servicio repetido")
        for codigo in ("ZZ1", "AA1"):
            SatClaveUnidad.objects.create(codigo=codigo, descripcion="Unidad repetida")
        for url, codigos in ((self.PROD_SERV, ["11111111", "55555555", "99999999"]), (self.UNIDADES, ["AA1", "ZZ1"])):
            for ordering, esperado in (
                ("descripcion", codigos), ("-descripcion", codigos[::-1]), ("-descripcion,codigo", codigos),
            ):
                with self.subTest(url=url, ordering=ordering):
                    paginas = [
                        self._get(url, q="repetid", ordering=ordering, limit=1, offset=i)
                        for i in range(len(codigos))
                    ]
                    self.assertEqual([p["count"] for p in paginas], [len(codigos)] * len(codigos))
                    self.assertEqual([f["codigo"] for p in paginas for f in p["results"]], esperado)
                    self.assertEqual([f["codigo"] for f in self._get(url, q="repetid", ordering=ordering)], esperado)

    def test_ordering_del_front_activo_e_invalido(self):
        """#1834: ``codigo``/``-codigo`` y ``descripcion,codigo`` (lo que manda el front)
        ordenan como antes; ``activo`` (constante: sólo hay activas) sale por código en
        su dirección, y un campo inválido se sigue ignorando, sin 400."""
        por_descripcion = ["10101500", "53101600", "43211500", "53101500"]
        por_codigo = sorted(por_descripcion)
        for ordering, esperado in (
            ("descripcion,codigo", por_descripcion), ("-descripcion,codigo", por_descripcion[::-1]),
            ("codigo", por_codigo), ("-codigo", por_codigo[::-1]),
            ("activo", por_codigo), ("-activo", por_codigo[::-1]), ("noexiste", por_codigo),
        ):
            with self.subTest(ordering=ordering):
                self.assertEqual([f["codigo"] for f in self._get(self.PROD_SERV, ordering=ordering)], esperado)

    def test_backends_y_order_by_con_desempate_por_codigo(self):
        """#1834: los filtros globales, en el mismo orden, con ``OrderingFilter`` cambiado
        por ``OrdenamientoPorCodigoFilter`` (sin ``ordering_fields``: la lista blanca sigue
        siendo la del serializer). ``codigo`` se agrega sólo si no viene."""
        from django_filters.rest_framework import DjangoFilterBackend
        from rest_framework.request import Request
        from rest_framework.test import APIRequestFactory

        from nucleo.api.api_views import SatClaveProdServViewSet, SatClaveUnidadViewSet
        from nucleo.listados import BusquedaSoloListadoFilter, OrdenamientoPorCodigoFilter
        from nucleo.models import SatClaveProdServ

        for viewset in (SatClaveProdServViewSet, SatClaveUnidadViewSet):
            with self.subTest(viewset=viewset.__name__):
                self.assertEqual(
                    tuple(viewset.filter_backends),
                    (DjangoFilterBackend, BusquedaSoloListadoFilter, OrdenamientoPorCodigoFilter),
                )
        base = SatClaveProdServ.objects.order_by("codigo")
        for ordering, terminos in (
            ("descripcion", ("descripcion", "codigo")), ("-descripcion", ("-descripcion", "-codigo")),
            ("descripcion,codigo", ("descripcion", "codigo")), ("-descripcion,codigo", ("-descripcion", "codigo")),
            ("-codigo", ("-codigo",)), ("activo", ("activo", "codigo")), ("noexiste", ("codigo",)),
        ):
            with self.subTest(ordering=ordering):
                request = Request(APIRequestFactory().get("/", {"ordering": ordering}))
                qs = OrdenamientoPorCodigoFilter().filter_queryset(request, base, SatClaveProdServViewSet())
                self.assertEqual(str(qs.query), str(base.order_by(*terminos).query))

    def test_desempate_por_omision_sigue_siendo_id(self):
        """#1834: ``campo_desempate`` vale ``id`` por omisión: los listados que ya usaban
        ``OrdenamientoEstableFilter`` (o una subclase) dan el mismo SQL que antes. Aquí el
        de notificaciones contra la regla de siempre: ``id`` en la dirección del primer
        campo, salvo que ya venga ``id``/``pk``."""
        from rest_framework.request import Request
        from rest_framework.test import APIRequestFactory

        from notificaciones.api.views import NotificacionViewSet
        from notificaciones.models import Notificacion
        from nucleo.listados import OrdenamientoEstableFilter

        self.assertEqual(OrdenamientoEstableFilter.campo_desempate, "id")
        base = Notificacion.objects.order_by("-created_at")
        for ordering, terminos in (
            ("leido", ("leido", "id")), ("-modulo,titulo", ("-modulo", "titulo", "-id")),
            ("titulo,-id", ("titulo", "-id")), ("-id", ("-id",)), ("noexiste", ("-created_at",)),
        ):
            with self.subTest(ordering=ordering):
                request = Request(APIRequestFactory().get("/", {"ordering": ordering}))
                qs = OrdenamientoEstableFilter().filter_queryset(request, base, NotificacionViewSet())
                self.assertEqual(str(qs.query), str(base.order_by(*terminos).query))

    def test_el_detalle_no_cambia(self):
        from nucleo.models import SatClaveProdServ

        clave = SatClaveProdServ.objects.get(codigo="53101600")
        data = self._get(f"{self.PROD_SERV}{clave.pk}/")
        self.assertEqual(data, {"id_sat_prodserv": clave.pk, "codigo": "53101600", "descripcion": "Camisas", "activo": True})


class BorradosWebCoreAuditadosTests(TestCase):
    """#1712: los borrados del Web Core (``AuditLogMixin`` + ``DeleteView``) dejan su
    ``AuditoriaEvento`` DELETE. ``DeleteView`` borra en ``post`` → ``form_valid`` y antes
    solo se auditaba un DELETE HTTP, que esos formularios nunca mandan. Si algo ligado
    impide el borrado: aviso, nada borrado y sin 500 (#1714, #1715)."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="wc-1712", razon_social="Web Core 1712 SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTZ", nombre="Matriz")
        cls.root = Usuario.objects.create(
            username="wc-1712-root", email="wc-1712-root@example.com", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_superuser=True, is_staff=True,
        )

    def setUp(self):
        from django.test import Client
        self.web = Client()
        self.web.force_login(self.root)

    def _borrar(self, nombre_url, obj, listado):
        from django.contrib.messages import get_messages
        resp = self.web.post(reverse(nombre_url, kwargs={"pk": obj.pk}))
        self.assertRedirects(resp, reverse(listado), fetch_redirect_response=False)
        return [str(m) for m in get_messages(resp.wsgi_request)]

    def test_cada_borrado_del_web_core_queda_auditado(self):
        from auditoria.models import AuditoriaEvento
        from nucleo.models import Departamento

        casos = [
            ("nucleo:empresa_delete", "nucleo:empresa_list",
             lambda: Empresa.objects.create(codigo="wc-1712-x", razon_social="Sin uso SA")),
            ("nucleo:sucursal_delete", "nucleo:sucursal_list",
             lambda: Sucursal.objects.create(empresa=self.empresa, codigo="NTE", nombre="Norte")),
            ("nucleo:departamento_delete", "nucleo:departamento_list",
             lambda: Departamento.objects.create(
                 empresa=self.empresa, sucursal=self.sucursal, codigo="VTA", nombre="Ventas")),
            # Moneda global (sin empresa): el evento va a la empresa activa del usuario.
            ("nucleo:moneda_delete", "nucleo:moneda_list",
             lambda: Moneda.objects.create(codigo_iso="XTS", nombre="Prueba")),
            ("seguridad:rol_delete", "seguridad:rol_list",
             lambda: Rol.objects.create(empresa=self.empresa, codigo="R-1712", nombre="Rol 1712")),
        ]
        for nombre_url, listado, crear in casos:
            with self.subTest(vista=nombre_url):
                obj = crear()
                pk, modelo = obj.pk, type(obj)
                self.assertEqual(self._borrar(nombre_url, obj, listado), [])
                self.assertFalse(modelo.objects.filter(pk=pk).exists())
                evento = AuditoriaEvento.objects.get(
                    accion="DELETE", tabla=modelo._meta.db_table, id_registro=str(pk)
                )
                self.assertEqual(
                    (evento.empresa_id, evento.usuario_id, evento.modulo),
                    (self.empresa.pk, self.root.pk, modelo._meta.app_label),
                )

    def test_borrado_bloqueado_avisa_y_no_borra_ni_audita(self):
        from auditoria.models import AuditoriaEvento
        from nucleo.models import Departamento

        norte = Sucursal.objects.create(empresa=self.empresa, codigo="NTE", nombre="Norte")
        Departamento.objects.create(empresa=self.empresa, sucursal=norte, codigo="VTA", nombre="Ventas")

        mensajes = self._borrar("nucleo:sucursal_delete", norte, "nucleo:sucursal_list")

        # Antes: 500 (``ProtectedError`` sin atrapar).
        self.assertEqual(mensajes, ["No se puede eliminar porque tiene registros ligados: departamentos."])
        self.assertTrue(Sucursal.objects.filter(pk=norte.pk).exists())
        self.assertFalse(AuditoriaEvento.objects.filter(accion="DELETE", tabla="sucursales").exists())


class MensajeBorradoProtegidoTests(SimpleTestCase):
    """#1715: un solo texto para el 409 de borrado protegido (finanzas, hr, usuarios y el
    Web Core): sin concordancia de género, plurales con acentos, siglas intactas.
    #1714: la traducción vive en ``nucleo`` y las apps de núcleo no la importan de finanzas."""

    def _exc(self, *modelos):
        from django.db.models import ProtectedError
        # Instancias sin guardar: sin pk no son hashables, por eso lista y no set.
        return ProtectedError("protegido", [modelo() for modelo in modelos])

    def test_texto_con_los_plurales_ordenados(self):
        from compras.models import CalidadInspeccion
        from finanzas.models import Poliza, PolizaDetalle
        from nucleo.borrado import mensaje_borrado_protegido

        exc = self._exc(Poliza, PolizaDetalle, CalidadInspeccion)
        self.assertEqual(
            mensaje_borrado_protegido(exc),
            "No se puede eliminar porque tiene registros ligados: "
            "inspecciones de calidad, pólizas, renglones de póliza.",
        )
        self.assertEqual(
            mensaje_borrado_protegido(self._exc(Poliza), sugerir_desactivar=True),
            "No se puede eliminar porque tiene registros ligados: pólizas. En su lugar, desactiva el registro.",
        )

    def test_conserva_las_siglas(self):
        from nucleo.borrado import mensaje_borrado_protegido
        from nucleo.models import EmpresaSatConfig

        self.assertEqual(
            mensaje_borrado_protegido(self._exc(EmpresaSatConfig)),
            "No se puede eliminar porque tiene registros ligados: configuraciones SAT empresa.",
        )

    def test_sin_objetos_queda_el_texto_general(self):
        from django.db.models import RestrictedError
        from nucleo.borrado import mensaje_borrado_protegido

        self.assertEqual(
            mensaje_borrado_protegido(RestrictedError("restringido", set())),
            "No se puede eliminar porque tiene registros ligados.",
        )

    def test_una_sola_definicion_y_ninguna_app_de_nucleo_la_importa_de_finanzas(self):
        import inspect

        import finanzas.api.views
        import hr.api.views
        import usuarios.api.api_views
        import usuarios.views
        from nucleo import borrado

        self.assertIs(finanzas.api.views.BorradoProtegidoComo409Mixin, borrado.BorradoProtegidoComo409Mixin)
        self.assertIn(borrado.BorradoProtegidoComo409Mixin, usuarios.api.api_views.UsuarioViewSet.__mro__)
        for modulo in (usuarios.api.api_views, usuarios.views, hr.api.views):
            with self.subTest(modulo=modulo.__name__):
                self.assertNotIn("from finanzas", inspect.getsource(modulo))


class OrdenamientoDeVistaYListadoEstrictoTests(SimpleTestCase):
    """EC-1063: piezas compartidas de los listados estrictos (``nucleo.listados``).

    ``OrdenamientoPorColumnasEstricto``/``validar_ordering`` se movieron de
    ``inventarios.api.listados_estrictos`` (los imports de siempre siguen sirviendo);
    ``OrdenamientoDeVista`` toma lista blanca, rutas, anotaciones por petición y
    desempate fijo de la vista; ``ListadoEstrictoMixin`` rechaza parámetros
    desconocidos sólo en ``list``."""

    def _request(self, query=""):
        from rest_framework.request import Request
        from rest_framework.test import APIRequestFactory
        return Request(APIRequestFactory().get(f"/x/?{query}"))

    def _vista(self, **extra):
        from django.db.models import Value
        llamadas = []

        class Vista:
            detail = False
            action = "list"
            ordering_fields = ["folio", "calculado"]
            ordering_rutas = {"folio": "email", "calculado": "orden_calculado"}
            ordering_desempate = "-id"

            def get_ordering_anotaciones(self, request):
                llamadas.append(request)
                return {"orden_calculado": Value(1)}

        vista = Vista()
        for k, v in extra.items():
            setattr(vista, k, v)
        return vista, llamadas

    def _ordenar(self, query, **extra):
        from nucleo.listados import OrdenamientoDeVista
        vista, llamadas = self._vista(**extra)
        qs = OrdenamientoDeVista().filter_queryset(self._request(query), Usuario.objects.order_by("pk"), vista)
        return qs, llamadas

    def test_los_imports_de_inventarios_siguen_sirviendo(self):
        from inventarios.api import listados_estrictos
        from nucleo import listados
        self.assertIs(listados_estrictos.OrdenamientoPorColumnasEstricto, listados.OrdenamientoPorColumnasEstricto)
        self.assertIs(listados_estrictos.validar_ordering, listados.validar_ordering)

    def test_sin_ordering_conserva_el_orden_del_queryset_y_no_anota(self):
        qs, llamadas = self._ordenar("")
        self.assertEqual(qs.query.order_by, ("pk",))
        self.assertNotIn("orden_calculado", qs.query.annotations)

    def test_ruta_anotacion_por_peticion_y_desempate_fijo(self):
        qs, llamadas = self._ordenar("ordering=calculado,-folio")
        self.assertIn("orden_calculado", qs.query.annotations)
        self.assertTrue(llamadas, "las anotaciones se arman con la petición")
        primero, *resto = qs.query.order_by
        self.assertEqual(primero.expression.name, "orden_calculado")
        self.assertTrue(primero.nulls_last)  # una anotación cuenta como NULL-able
        self.assertEqual(resto, ["-email", "-id"])

    def test_desempate_configurable_por_pk(self):
        qs, _ = self._ordenar("ordering=folio", ordering_desempate="-pk")
        self.assertEqual([str(t) for t in qs.query.order_by], ["email", "-pk"])

    def test_desempate_de_varios_terminos_sin_repetir_los_pedidos(self):
        # El desempate son rutas del ORM (el orden por omisión de la vista).
        qs, _ = self._ordenar("ordering=calculado", ordering_desempate=("-email", "-id"))
        self.assertEqual(qs.query.order_by[0].expression.name, "orden_calculado")
        self.assertEqual(list(qs.query.order_by[1:]), ["-email", "-id"])
        # Una ruta ya pedida no se repite como desempate.
        qs, _ = self._ordenar("ordering=folio", ordering_desempate=("-email", "-id"))
        self.assertEqual(list(qs.query.order_by), ["email", "-id"])

    def test_rutas_invertidas_ordenan_al_reves(self):
        qs, _ = self._ordenar("ordering=-folio", ordering_invertidas=("email",))
        self.assertEqual([str(t) for t in qs.query.order_by], ["email", "-id"])
        qs, _ = self._ordenar("ordering=folio", ordering_invertidas=("email",))
        self.assertEqual([str(t) for t in qs.query.order_by], ["-email", "-id"])

    def test_nombre_fuera_de_la_lista_blanca_es_400(self):
        from rest_framework.exceptions import ValidationError
        for valor in ("noexiste", "folio,email", "get_estatus_display", "detalles", ","):
            with self.subTest(valor=valor), self.assertRaises(ValidationError) as ctx:
                self._ordenar(f"ordering={valor}")
            self.assertIn("ordering", ctx.exception.detail)

    def test_mas_de_un_guion_es_400(self):
        # #1782: ``lstrip("-")`` dejaba pasar ``--folio`` y ``OrderingFilter`` (que quita
        # un solo ``-``) lo descartaba en silencio: 200 con el orden por omisión.
        from rest_framework.exceptions import ValidationError
        for valor in ("--folio", "---calculado", "folio,--calculado", "-folio,--folio"):
            with self.subTest(valor=valor), self.assertRaises(ValidationError) as ctx:
                self._ordenar(f"ordering={valor}")
            mensaje = str(ctx.exception.detail["ordering"][0])
            self.assertTrue(mensaje.startswith(f"Campo de orden inválido: {valor.split(',')[-1]}."), mensaje)
        # Un solo ``-`` sigue siendo descendente.
        qs, _ = self._ordenar("ordering=-folio")
        self.assertEqual([str(t) for t in qs.query.order_by], ["-email", "-id"])

    def test_fuera_del_listado_no_valida_ni_ordena(self):
        for extra in ({"detail": True, "action": "retrieve"}, {"action": "resumen"}):
            with self.subTest(**extra):
                qs, llamadas = self._ordenar("ordering=noexiste", **extra)
                self.assertEqual(qs.query.order_by, ("pk",))
                self.assertEqual(llamadas, [])

    def test_listado_estricto_solo_en_list(self):
        from rest_framework.exceptions import ValidationError
        from nucleo.listados import ListadoEstrictoMixin

        class Base:
            def initial(self, request, *args, **kwargs):
                pass

        class Vista(ListadoEstrictoMixin, Base):
            parametros_listado = frozenset({"ordering", "estatus"})

        vista = Vista()
        vista.action = "list"
        vista.initial(self._request("ordering=folio&estatus=1&format=json"))
        with self.assertRaises(ValidationError) as ctx:
            vista.initial(self._request("estatus=1&foo=bar"))
        self.assertIn("foo", str(ctx.exception.detail["parametros"][0]))
        vista.action = "retrieve"
        vista.initial(self._request("foo=bar"))


class CatalogoRegimenesFiscalesSat1895Tests(TestCase):
    """#1895/#1897: la migración ``0019_regimenes_fiscales_sat`` completa el catálogo SAT de
    regímenes y corrige sus banderas; ``populate_sat_catalogs`` siembra lo mismo. La
    migración es idempotente, no pisa descripciones y su reversa no borra nada."""

    CFDI_40 = [
        "601", "603", "605", "606", "607", "608", "610", "611", "612", "614", "615", "616",
        "620", "621", "622", "623", "624", "625", "626",
    ]

    @staticmethod
    def _migracion():
        import importlib

        return importlib.import_module("nucleo.migrations.0019_regimenes_fiscales_sat")

    def test_el_seed_es_el_catalogo_cfdi_40_y_coincide_con_la_migracion(self):
        from nucleo.management.commands.populate_sat_catalogs import REGIMENES_FISCALES

        m = self._migracion()
        seed = {r["codigo"]: r for r in REGIMENES_FISCALES}
        self.assertEqual(len(seed), len(REGIMENES_FISCALES))
        self.assertEqual(sorted(seed), self.CFDI_40)
        for codigo, descripcion, fisica, moral in m.REGIMENES_NUEVOS:
            with self.subTest(codigo=codigo):
                self.assertEqual(seed[codigo], {
                    "codigo": codigo, "descripcion": descripcion, "aplica_fisica": fisica, "aplica_moral": moral,
                })
        for codigo, banderas in m.BANDERAS_CORREGIDAS.items():
            if codigo in seed:  # 609 y 613 no son de CFDI 4.0: solo se corrigen si existen
                with self.subTest(codigo=codigo):
                    self.assertEqual((seed[codigo]["aplica_fisica"], seed[codigo]["aplica_moral"]), banderas)
        # Todo régimen del seed aplica a alguien (la validación régimen vs. RFC lo necesita, #1897).
        self.assertEqual([c for c, r in seed.items() if not (r["aplica_fisica"] or r["aplica_moral"])], [])

    def test_la_migracion_completa_corrige_y_es_idempotente(self):
        from django.apps import apps as registro
        from nucleo.models import SatRegimenFiscal

        m = self._migracion()
        nuevos = [codigo for codigo, *_ in m.REGIMENES_NUEVOS]
        # Como estaba la BD: faltan los nuevos (salvo el 616, dado de alta a mano) y las
        # banderas equivocadas.
        SatRegimenFiscal.objects.filter(codigo__in=nuevos).delete()
        SatRegimenFiscal.objects.create(codigo="616", descripcion="A MANO")
        for codigo, fisica, moral in (
            ("606", False, False), ("609", False, False), ("613", False, False), ("610", True, False), ("626", True, False),
        ):
            SatRegimenFiscal.objects.create(codigo=codigo, descripcion=f"ANTES {codigo}", aplica_fisica=fisica, aplica_moral=moral)
        intacto = SatRegimenFiscal.objects.create(codigo="601", descripcion="ANTES 601", aplica_moral=True)

        for _ in range(2):
            m.completar_catalogo(registro, None)

        regimenes = {r.codigo: r for r in SatRegimenFiscal.objects.filter(codigo__in=[*nuevos, *m.BANDERAS_CORREGIDAS, "601"])}
        self.assertEqual(len(regimenes), len(nuevos) + len(m.BANDERAS_CORREGIDAS) + 1)  # sin duplicados
        for codigo, descripcion, fisica, moral in m.REGIMENES_NUEVOS:
            with self.subTest(codigo=codigo):
                r = regimenes[codigo]
                self.assertEqual((r.aplica_fisica, r.aplica_moral, r.activo), (fisica, moral, True))
                # El que ya existía conserva su descripción.
                self.assertEqual(r.descripcion, "A MANO" if codigo == "616" else descripcion)
        for codigo, banderas in m.BANDERAS_CORREGIDAS.items():
            with self.subTest(codigo=codigo):
                r = regimenes[codigo]
                self.assertEqual(((r.aplica_fisica, r.aplica_moral), r.descripcion), (banderas, f"ANTES {codigo}"))
        intacto.refresh_from_db()
        self.assertEqual((intacto.descripcion, intacto.aplica_fisica, intacto.aplica_moral), ("ANTES 601", False, True))

    def test_la_reversa_no_borra(self):
        from django.db import migrations

        operacion = self._migracion().Migration.operations[0]
        self.assertEqual(operacion.reverse_code, migrations.RunPython.noop)

    def test_populate_sat_catalogs_siembra_los_regimenes(self):
        from io import StringIO

        from django.core.management import call_command
        from nucleo.management.commands.populate_sat_catalogs import REGIMENES_FISCALES
        from nucleo.models import SatRegimenFiscal

        SatRegimenFiscal.objects.filter(codigo__in=self.CFDI_40).delete()
        call_command("populate_sat_catalogs", stdout=StringIO())
        call_command("populate_sat_catalogs", stdout=StringIO())  # idempotente
        guardados = {
            r["codigo"]: r for r in SatRegimenFiscal.objects.filter(codigo__in=self.CFDI_40)
            .values("codigo", "descripcion", "aplica_fisica", "aplica_moral")
        }
        self.assertEqual(guardados, {r["codigo"]: r for r in REGIMENES_FISCALES})


class FolioLibre1957Tests(TestCase):
    """#1957: dos sucursales con la misma serie generan los mismos folios. Se salta el ocupado
    y no se deja configurar otra serie que los repita."""

    URL = "/api/v1/nucleo/series-folios/"

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="fl1957", razon_social="Folios 1957 SA")
        cls.otra = Empresa.objects.create(codigo="fl1957b", razon_social="Folios 1957 B SA")
        cls.mty, cls.nte = (
            Sucursal.objects.create(empresa=cls.empresa, codigo=c, nombre=n) for c, n in (("MTY", "Matriz"), ("NTE", "Norte"))
        )
        cls.ajena = Sucursal.objects.create(empresa=cls.otra, codigo="MTY", nombre="Ajena")
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.admin = Usuario.objects.create(
            username="fl1957", email="fl1957@test.test", empresa=cls.empresa, is_admin_empresa=True)
        cls.serie = cls._serie(cls.mty)

    @staticmethod
    def _serie(sucursal, **campos):
        return SerieFolio.objects.create(**{
            "empresa": sucursal.empresa, "sucursal": sucursal, "tipo_documento": "Pedido", "serie": "P", **campos})

    def _pedido(self, sucursal, folio):
        return Pedido.objects.create(
            empresa=sucursal.empresa, sucursal=sucursal, moneda=self.moneda, folio=folio,
            cliente=Cliente.objects.create(empresa=sucursal.empresa, nombre="C"))

    def _oc(self, sucursal, folio):
        from compras.models import OrdenCompra

        return OrdenCompra.objects.create(
            empresa=sucursal.empresa, sucursal=sucursal, moneda=self.moneda, usuario=self.admin, folio=folio,
            fecha_oc="2026-12-23")

    # --- saltar ---------------------------------------------------------------------------

    def test_salta_los_ocupados_de_la_empresa(self):
        for n in (1, 2, 4):
            self._pedido(self.mty, f"P-{n:06d}")
        norte = self._serie(self.nte)
        self.assertEqual(norte.tomar_folio_libre(Pedido), ("P-000003", 3))
        norte.refresh_from_db()
        self.assertEqual(norte.folio_actual, 3)
        self.assertEqual(norte.tomar_folio_libre(Pedido), ("P-000005", 5))
        # El folio del pedido es único por empresa: los de otra no estorban.
        self.assertEqual(self._serie(self.ajena).tomar_folio_libre(Pedido), ("P-000001", 1))

    def test_folio_unico_en_toda_la_base_salta_tambien_los_de_otra_empresa(self):
        from compras.models import OrdenCompra

        self._oc(self.mty, "OC-000001")
        ajena = self._serie(self.ajena, tipo_documento="Orden de Compra", serie="OC")
        self.assertEqual(ajena.tomar_folio_libre(OrdenCompra), ("OC-000002", 2))

    def test_consultas(self):
        """Candado, revisión y guardado; saltar muchos solo agrega una revisión."""
        norte = self._serie(self.nte)
        with self.assertNumQueries(3):
            norte.tomar_folio_libre(Pedido)
        SerieFolio.objects.filter(pk=norte.pk).update(folio_actual=0)
        norte.refresh_from_db()
        for n in range(1, 41):
            self._pedido(self.mty, f"P-{n:06d}")
        with self.assertNumQueries(4):
            self.assertEqual(norte.tomar_folio_libre(Pedido)[1], 41)

    def test_mas_ocupados_que_un_lote(self):
        for n in range(1, 8):
            self._pedido(self.mty, f"P-{n:06d}")
        with patch("nucleo.models.LOTE_FOLIOS_OCUPADOS", 3):
            self.assertEqual(self._serie(self.nte).tomar_folio_libre(Pedido)[1], 8)

    def test_rango_agotado_por_los_ocupados_no_consume(self):
        from django.core.exceptions import ValidationError

        for n in (1, 2):
            self._pedido(self.mty, f"P-{n:06d}")
        norte = self._serie(self.nte, folio_final=2)
        with self.assertRaisesMessage(ValidationError, "Rango de folios agotado"):
            SerieFolio.consumir_siguiente_folio(self.empresa, self.nte, "Pedido", unico_en=Pedido)
        norte.refresh_from_db()
        self.assertEqual(norte.folio_actual, 0)

    # --- prevenir -------------------------------------------------------------------------

    def _api(self):
        api = APIClient()
        api.force_authenticate(self.admin)
        return api

    def _alta(self, **campos):
        return self._api().post(self.URL, {
            "sucursal": self.nte.pk, "tipo_documento": "PEDIDO", "serie": "P", **campos}, format="json")

    def test_alta_que_repite_los_folios_de_otra_sucursal_es_400(self):
        resp = self._alta()
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(list(resp.json()), ["serie"])
        self.assertIn("La sucursal Matriz ya usa esta serie", resp.json()["serie"][0])
        self.assertEqual(SerieFolio.objects.count(), 1)

    def test_altas_que_no_repiten_folios(self):
        SerieFolio.objects.filter(pk=self.serie.pk).update(folio_final=5000)
        for campos in (
            {"serie": "PN"}, {"prefijo": "NTE"}, {"sufijo": "N"}, {"incluir_anio": True}, {"relleno_ceros": 4},
            {"tipo_documento": "Packing"}, {"folio_inicial": 5001}, {"activo": False},
        ):
            with self.subTest(campos=campos):
                resp = self._alta(**campos)
                self.assertEqual(resp.status_code, 201, resp.content)
                SerieFolio.objects.filter(pk=resp.json()["id_serie_folio"]).delete()
        # Rangos que se enciman sí; otra empresa, no.
        self.assertEqual(self._alta(folio_inicial=5000).status_code, 400)
        SerieFolio.objects.filter(pk=self.serie.pk).update(empresa=self.otra, sucursal=self.ajena)
        self.assertEqual(self._alta().status_code, 201)

    def test_edicion_solo_rechaza_el_choque_que_causa(self):
        norte = self._serie(self.nte, serie="PN")
        url = f"{self.URL}{norte.pk}/"
        resp = self._api().patch(url, {"serie": "P"}, format="json")
        self.assertEqual((resp.status_code, list(resp.json())), (400, ["serie"]), resp.content)
        # Reactivar una que choca también lo causa.
        SerieFolio.objects.filter(pk=norte.pk).update(serie="P", activo=False)
        self.assertEqual(self._api().patch(url, {"activo": True}, format="json").status_code, 400)
        # La que ya chocaba se puede seguir editando, y corregir.
        SerieFolio.objects.filter(pk=norte.pk).update(activo=True)
        for campos in ({"folio_final": 900000}, {"activo": True}, {"serie": "PN"}):
            with self.subTest(campos=campos):
                resp = self._api().patch(url, campos, format="json")
                self.assertEqual(resp.status_code, 200, resp.content)


class FolioLibreConcurrente1957Tests(TransactionTestCase):
    """#1957 con dos conexiones: ``A`` toma su folio y sigue dentro de su transacción; ``B``,
    en otra sucursal con la misma serie, espera a que confirme y toma el siguiente."""

    serialized_rollback = True
    ESPERA = 10

    def _fixture_teardown(self):
        super()._fixture_teardown()
        for alias in self._databases_names(include_mirrors=False):
            contenido = getattr(connections[alias], "_test_serialized_contents", None)
            if contenido:
                connections[alias].creation.deserialize_db_from_string(contenido)

    def test_dos_sucursales_a_la_vez_no_repiten_el_folio(self):
        empresa = Empresa.objects.create(codigo="fc1957", razon_social="Folios 1957 C SA")
        moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cliente = Cliente.objects.create(empresa=empresa, nombre="C")
        sucursales = [Sucursal.objects.create(empresa=empresa, codigo=c, nombre=c) for c in ("MTY", "NTE")]
        for sucursal in sucursales:
            SerieFolio.objects.create(empresa=empresa, sucursal=sucursal, tipo_documento="Pedido", serie="P")
        a_tiene_folio, soltar, resultados = threading.Event(), threading.Event(), {}

        def alta(nombre, sucursal):
            try:
                with transaction.atomic():
                    folio = SerieFolio.consumir_siguiente_folio(empresa, sucursal, "Pedido", unico_en=Pedido)
                    if nombre == "B":
                        resultados["A_confirmada"] = Pedido.objects.filter(folio="P-000001").exists()
                    Pedido.objects.create(
                        empresa=empresa, sucursal=sucursal, moneda=moneda, cliente=cliente, folio=folio)
                    if nombre == "A":
                        a_tiene_folio.set()
                        soltar.wait(self.ESPERA)
                resultados[nombre] = folio
            except Exception as exc:  # el hilo no debe morir sin dejar rastro
                resultados[nombre] = exc
            finally:
                connection.close()

        hilos = [
            threading.Thread(target=alta, args=par, daemon=True) for par in zip(("A", "B"), sucursales)
        ]
        try:
            hilos[0].start()
            self.assertTrue(a_tiene_folio.wait(self.ESPERA), "A no tomó su folio.")
            hilos[1].start()
            hilos[1].join(0.6)
            self.assertNotIn("B", resultados)  # espera el candado de A
        finally:
            soltar.set()
            for hilo in hilos:
                if hilo.ident:
                    hilo.join(self.ESPERA)
        self.assertEqual(resultados, {"A": "P-000001", "B": "P-000002", "A_confirmada": True})


class SincronizarCatalogosSatTests(TestCase):
    """``sincronizar_catalogos_sat``: agrega las claves que Facturama tiene y la BD no. Sin
    ``--aplicar`` no escribe, y nunca modifica, desactiva ni borra una clave existente."""

    CLIENTE = "nucleo.management.commands.sincronizar_catalogos_sat.FacturamaClient"

    def setUp(self):
        from nucleo.models import SatClaveUnidad, SatFormaPago, SatMetodoPago, SatRegimenFiscal, SatUsoCfdi

        self.modelos = (SatRegimenFiscal, SatUsoCfdi, SatFormaPago, SatMetodoPago, SatClaveUnidad)
        for modelo in self.modelos:
            modelo.objects.all().delete()
        SatRegimenFiscal.objects.create(codigo="601", descripcion="NUESTRA 601", aplica_moral=False)
        SatRegimenFiscal.objects.create(codigo="602", descripcion="SOLO NUESTRA", aplica_moral=True)
        SatFormaPago.objects.create(codigo="01", descripcion="Efectivo", activo=False)
        SatClaveUnidad.objects.create(codigo="05", descripcion="Ascensor")
        self.respuestas = {
            "Catalogs/FiscalRegimens": [
                {"Natural": False, "Moral": True, "Name": "General de Ley", "Value": "601"},
                {"Natural": True, "Moral": True, "Name": "Confianza", "Value": "626"},
            ],
            "Catalogs/CfdiUses": [
                {"Natural": True, "Moral": False, "Name": "Honorarios médicos", "Value": "D01"},
                {"Natural": True, "Moral": True, "Name": "Por definir", "Value": "P01"},
            ],
            "Catalogs/PaymentForms": [
                {"Name": "Efectivo", "Value": "01"}, {"Name": "Tarjeta de débito", "Value": "28"},
            ],
            "Catalogs/PaymentMethods": [{"Name": "Pago en una sola exhibición", "Value": "PUE"}],
            "Catalogs/Units": [
                {"ShortName": "Ascensor", "Name": "Ascensor", "Value": "5"},
                {"ShortName": "Aerosol", "Name": "Pequeño aerosol", "Value": "6"},
                {"ShortName": "Pieza", "Name": "Pieza", "Value": "H87"},
            ],
        }

    def _foto(self):
        return {m.__name__: list(m.objects.order_by("codigo").values()) for m in self.modelos}

    def _correr(self, *args):
        from io import StringIO

        from django.core.management import call_command

        salida = StringIO()
        with patch(self.CLIENTE) as cliente:
            cliente.return_value.get.side_effect = self._get
            call_command("sincronizar_catalogos_sat", *args, stdout=salida)
        return salida.getvalue()

    def _get(self, ruta):
        respuesta = self.respuestas[ruta]
        if isinstance(respuesta, Exception):
            raise respuesta
        return respuesta

    def test_sin_aplicar_reporta_y_no_escribe(self):
        antes = self._foto()
        salida = self._correr()
        self.assertEqual(self._foto(), antes)
        self.assertIn("Simulación", salida)
        for codigo in ("626", "D01", "28", "PUE", "06", "H87"):
            self.assertIn(f"+ {codigo} ", salida)

    def test_aplicar_agrega_solo_lo_que_falta(self):
        regimenes, usos, formas, metodos, unidades = self.modelos
        antes = self._foto()
        self._correr("--aplicar")

        nuevo = regimenes.objects.get(codigo="626")
        self.assertEqual(
            (nuevo.descripcion, nuevo.aplica_fisica, nuevo.aplica_moral, nuevo.activo), ("Confianza", True, True, True))
        uso = usos.objects.get(codigo="D01")
        self.assertEqual((uso.aplica_fisica, uso.aplica_moral), (True, False))
        self.assertEqual(list(metodos.objects.values_list("codigo", flat=True)), ["PUE"])
        self.assertTrue(formas.objects.filter(codigo="28", activo=True).exists())
        # Las unidades de un dígito llevan el cero del SAT: "5" es nuestra "05", no otra clave.
        self.assertEqual(sorted(unidades.objects.values_list("codigo", flat=True)), ["05", "06", "H87"])
        # Lo que ya existía queda idéntico: descripción, banderas, inactivas y las que Facturama no trae.
        despues = self._foto()
        for nombre, filas in antes.items():
            for fila in filas:
                self.assertIn(fila, despues[nombre])

    def test_aplicar_dos_veces_no_duplica(self):
        self._correr("--aplicar")
        antes = self._foto()
        self.assertIn("No hay claves por agregar", self._correr("--aplicar"))
        self.assertEqual(self._foto(), antes)

    def test_omite_el_uso_p01_que_no_es_de_cfdi_40(self):
        salida = self._correr("--aplicar")
        self.assertFalse(self.modelos[1].objects.filter(codigo="P01").exists())
        self.assertIn("P01", salida)

    def test_reporta_las_inactivas_y_las_que_solo_tenemos(self):
        salida = self._correr()
        self.assertIn("inactivas en la BD, sin reactivar: 01", salida)
        self.assertIn("solo en la BD, sin cambios: 602", salida)

    def test_una_respuesta_mala_no_escribe_nada(self):
        from django.core.management.base import CommandError
        from finanzas.services.facturama.exceptions import FacturamaAPIException

        antes = self._foto()
        casos = {
            "error de Facturama": ("Catalogs/Units", FacturamaAPIException("Facturama request timed out.")),
            "vacía": ("Catalogs/Units", []),
            "no es lista": ("Catalogs/Units", "<html>"),
            "fila que no es objeto": ("Catalogs/Units", ["H87"]),
            "sin clave": ("Catalogs/Units", [{"Name": "Pieza"}]),
            "sin nombre": ("Catalogs/Units", [{"Value": "H87", "Name": " "}]),
            "clave larga": ("Catalogs/Units", [{"Value": "X" * 11, "Name": "Pieza"}]),
            "clave repetida": ("Catalogs/Units", [{"Value": "5", "Name": "A"}, {"Value": "05", "Name": "B"}]),
            "sin banderas": ("Catalogs/CfdiUses", [{"Value": "D01", "Name": "Honorarios"}]),
        }
        for nombre, (ruta, respuesta) in casos.items():
            with self.subTest(nombre), patch.dict(self.respuestas, {ruta: respuesta}):
                with self.assertRaises(CommandError):
                    self._correr("--aplicar")
                self.assertEqual(self._foto(), antes)


class EscrituraCatalogosNucleo1946Tests(TestCase):
    """#1946 y #1959: quién escribe sucursales, monedas y series y folios. Las lecturas no
    cambian."""

    SUCURSALES = "/api/v1/nucleo/sucursales/"
    MONEDAS = "/api/v1/nucleo/monedas/"
    SERIES = "/api/v1/nucleo/series-folios/"

    def setUp(self):
        self.empresa = Empresa.objects.create(codigo="e1946", razon_social="E1946")
        self.otra = Empresa.objects.create(codigo="o1946", razon_social="O1946")
        self.sucursal = Sucursal.objects.create(empresa=self.empresa, codigo="S1", nombre="Uno")
        self.ajena = Sucursal.objects.create(empresa=self.otra, codigo="AJ", nombre="Ajena")
        self.privada = Moneda.objects.create(empresa=self.empresa, codigo_iso="EUR", nombre="Euro")
        self.global_ = Moneda.objects.create(codigo_iso="XTS", nombre="Prueba", decimales=2)
        self.serie = SerieFolio.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, tipo_documento="Factura", serie="A")
        self._n = 0

    def _api(self, *claves, **campos):
        from seguridad.models import Permiso, UsuarioPermiso

        self._n += 1
        user = Usuario.objects.create(
            username=f"u{self._n}@1946.test", email=f"u{self._n}@1946.test", empresa=self.empresa, **campos)
        user.sucursales.add(self.sucursal)
        for clave in claves:
            permiso, _ = Permiso.objects.get_or_create(clave=clave, defaults={"nombre": clave})
            UsuarioPermiso.objects.create(
                usuario=user, permiso=permiso, tipo=UsuarioPermiso.TIPO_GRANT, empresa=self.empresa)
        api = APIClient()
        api.force_authenticate(user)
        return api

    # -- sucursales: solo administradores -------------------------------------

    def _acciones_sucursal(self, api):
        detalle = f"{self.SUCURSALES}{self.sucursal.codigo}/"
        return {
            "create": api.post(self.SUCURSALES, {"codigo": "S2", "nombre": "Dos"}, format="json"),
            "partial_update": api.patch(detalle, {"nombre": "Cambiada"}, format="json"),
            "destroy": api.delete(detalle),
        }

    def test_usuario_regular_no_escribe_sucursales_ni_con_configuracion(self):
        api = self._api("R-CONFIGURACION", "C-CONFIGURACION", "E-CONFIGURACION", "D-CONFIGURACION")
        for accion, resp in self._acciones_sucursal(api).items():
            self.assertEqual(resp.status_code, 403, (accion, resp.data))
        self.sucursal.refresh_from_db()
        self.assertEqual((self.sucursal.nombre, self.sucursal.activo), ("Uno", True))
        self.assertFalse(Sucursal.objects.filter(codigo="S2").exists())
        self.assertEqual(api.get(self.SUCURSALES).status_code, 200)
        self.assertEqual(APIClient().get(self.SUCURSALES).status_code, 401)

    def test_administradores_escriben_sucursales_de_su_empresa(self):
        for campos in ({"is_admin_empresa": True}, {"is_superuser": True}):
            with self.subTest(**campos):
                Sucursal.objects.filter(codigo="S2").delete()
                Sucursal.objects.filter(pk=self.sucursal.pk).update(activo=True)
                resp = self._acciones_sucursal(self._api(**campos))
                self.assertEqual(
                    {a: r.status_code for a, r in resp.items()},
                    {"create": 201, "partial_update": 200, "destroy": 204})

    def test_nadie_escribe_sucursales_de_otra_empresa(self):
        for campos in ({"is_admin_empresa": True}, {"is_superuser": True}):
            with self.subTest(**campos):
                api = self._api(**campos)
                ajena = f"{self.SUCURSALES}{self.ajena.codigo}/"
                self.assertEqual(api.patch(ajena, {"nombre": "x"}, format="json").status_code, 404)
                self.assertEqual(api.delete(ajena).status_code, 404)
                # La empresa del body se ignora: ni se crea en otra ni se mueve.
                codigo = f"N{self._n}"
                alta = api.post(self.SUCURSALES, {"codigo": codigo, "nombre": codigo, "empresa": self.otra.pk}, format="json")
                self.assertEqual(alta.status_code, 201, alta.data)
                self.assertEqual(Sucursal.objects.get(codigo=codigo).empresa_id, self.empresa.pk)
                self.assertEqual(api.patch(
                    f"{self.SUCURSALES}{codigo}/", {"empresa": self.otra.pk}, format="json").status_code, 200)
                self.assertEqual(Sucursal.objects.get(codigo=codigo).empresa_id, self.empresa.pk)
        self.ajena.refresh_from_db()
        self.assertEqual((self.ajena.nombre, self.ajena.activo), ("Ajena", True))

    # -- monedas y series: C-, E- y D-CONFIGURACION ----------------------------

    def _acciones_configuracion(self):
        moneda, serie = f"{self.MONEDAS}EUR/", f"{self.SERIES}{self.serie.pk}/"
        return (
            ("C-CONFIGURACION", 201, lambda a: a.post(self.MONEDAS, {"codigo_iso": "CAD", "nombre": "Dólar"}, format="json")),
            ("E-CONFIGURACION", 200, lambda a: a.patch(moneda, {"nombre": "Euro 2"}, format="json")),
            ("D-CONFIGURACION", 204, lambda a: a.delete(moneda)),
            ("C-CONFIGURACION", 201, lambda a: a.post(self.SERIES, {
                "sucursal": self.sucursal.pk, "tipo_documento": "Pedido", "serie": "P"}, format="json")),
            ("E-CONFIGURACION", 200, lambda a: a.patch(serie, {"relleno_ceros": 7}, format="json")),
            ("D-CONFIGURACION", 204, lambda a: a.delete(serie)),
        )

    def test_monedas_y_series_exigen_su_codigo(self):
        todos = {"R-CONFIGURACION", "C-CONFIGURACION", "E-CONFIGURACION", "D-CONFIGURACION"}
        for i, (codigo, bien, llamar) in enumerate(self._acciones_configuracion()):
            with self.subTest(i=i, codigo=codigo):
                resp = llamar(self._api(*(todos - {codigo})))
                self.assertEqual(resp.status_code, 403, resp.data)
                self.assertIn(codigo, str(resp.data["detail"]))
                resp = llamar(self._api(codigo))
                self.assertEqual(resp.status_code, bien, resp.data)
        self.assertEqual(self._api().get(self.MONEDAS).status_code, 200)
        self.assertEqual(self._api().get(self.SERIES).status_code, 200)

    def test_moneda_global_solo_la_escribe_el_superusuario(self):
        url = f"{self.MONEDAS}XTS/"
        cambios = ({"nombre": "Otra"}, {"activo": False}, {"decimales": 6})
        regular = self._api("C-CONFIGURACION", "E-CONFIGURACION", "D-CONFIGURACION")
        for nombre, api in (("regular", regular), ("admin", self._api(is_admin_empresa=True))):
            with self.subTest(nombre):
                for body in cambios:
                    resp = api.patch(url, body, format="json")
                    self.assertEqual(resp.status_code, 403, resp.data)
                    self.assertIn("es global", str(resp.data["detail"]))
                completo = {"codigo_iso": "XTS", "nombre": "Otra"}
                self.assertEqual(api.put(url, completo, format="json").status_code, 403)
                self.assertEqual(api.delete(url).status_code, 403)
                self.assertEqual(api.get(url).status_code, 200)
        self.global_.refresh_from_db()
        self.assertEqual((self.global_.nombre, self.global_.activo, self.global_.decimales), ("Prueba", True, 2))
        superusuario = self._api(is_superuser=True)
        for body in cambios:
            self.assertEqual(superusuario.patch(url, body, format="json").status_code, 200)
        self.assertEqual(superusuario.put(url, {"codigo_iso": "XTS", "nombre": "Otra"}, format="json").status_code, 200)
        self.assertEqual(superusuario.delete(url).status_code, 204)

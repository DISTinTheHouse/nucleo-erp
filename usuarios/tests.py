from types import SimpleNamespace

import pyotp
from auth_kit.mfa.handlers.base import MFAHandlerRegistry
from auth_kit.mfa.models import MFAMethod
from django.conf import settings
from django.contrib.admin.sites import site
from django.db import connection, transaction
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from nucleo.models import Departamento, Empresa, Sucursal
from seguridad.models import Permiso, Rol, UsuarioPermiso, UsuarioRol
from usuarios.api.serializers import UsuarioSerializer
from usuarios.models import Usuario
from wms.models import RfidScan
from wms.services.cancelacion_service import exigir_permiso as exigir_permiso_cancelar_wms


class BanderasPrivilegioTests(TestCase):
    """#306: un admin de empresa no concede is_admin_empresa / is_staff / is_superuser."""

    URL = "/api/v1/usuarios/"

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="Monterrey")
        cls.admin = Usuario.objects.create(
            username="admin", email="admin@acme.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.superusuario = Usuario.objects.create(
            username="root", email="root@acme.test", empresa=cls.empresa, is_superuser=True,
        )

    def setUp(self):
        self.objetivo = Usuario.objects.create(
            username="operador", email="operador@acme.test", empresa=self.empresa,
            sucursal_default=self.sucursal,
        )

    def _patch(self, body, user=None):
        client = APIClient()
        client.force_authenticate(user=user or self.admin)
        return client.patch(f"{self.URL}{self.objetivo.pk}/", body, format="json")

    def test_admin_no_concede_banderas_al_editar(self):
        for bandera in ("is_admin_empresa", "is_staff", "is_superuser"):
            with self.subTest(bandera=bandera):
                resp = self._patch({bandera: True})

                self.assertEqual(resp.status_code, 403, resp.data)
                self.objetivo.refresh_from_db()
                self.assertFalse(getattr(self.objetivo, bandera))

    def test_reenviar_bandera_que_ya_tiene_no_falla(self):
        Usuario.objects.filter(pk=self.objetivo.pk).update(is_admin_empresa=True)

        resp = self._patch({"is_admin_empresa": True, "first_name": "Ana"})

        self.assertEqual(resp.status_code, 200, resp.data)

    def test_admin_no_concede_is_staff_al_crear(self):
        client = APIClient()
        client.force_authenticate(user=self.admin)

        resp = client.post(self.URL, {
            "username": "nuevo", "email": "nuevo@acme.test", "password": "x",
            "empresa": self.empresa.pk, "sucursal_default": self.sucursal.pk, "is_staff": True,
        }, format="json")

        self.assertEqual(resp.status_code, 403, resp.data)
        self.assertFalse(Usuario.objects.filter(username="nuevo").exists())

    def test_superusuario_si_puede_conceder(self):
        resp = self._patch({"is_admin_empresa": True}, user=self.superusuario)

        self.assertEqual(resp.status_code, 200, resp.data)
        self.objetivo.refresh_from_db()
        self.assertTrue(self.objetivo.is_admin_empresa)


class RfidScanAdminTests(TestCase):
    """#306: en el admin de Django, staff no superusuario solo ve lecturas de su empresa."""

    def test_staff_solo_ve_lecturas_de_su_empresa(self):
        empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        otra = Empresa.objects.create(codigo="globex", razon_social="GLOBEX SA")
        propia = RfidScan.objects.create(empresa=empresa, epc="EPC-A")
        RfidScan.objects.create(empresa=otra, epc="EPC-B")
        staff = Usuario.objects.create(username="staff", email="s@acme.test", empresa=empresa, is_staff=True)
        request = RequestFactory().get("/admin/wms/rfidscan/")
        request.user = staff

        qs = site._registry[RfidScan].get_queryset(request)

        self.assertEqual(list(qs), [propia])


# ---------------------------------------------------------------------------
# EC-844: escalada de privilegios y cambio de empresa vía /api/auth/user/
# ---------------------------------------------------------------------------

PASSWORD = "Xq7!vLm2#Rt9"
PASSWORD_NUEVA = "Nv8!Kq2#zLm4"


class _DosEmpresasMixin:
    """Empresa A (la del usuario) y empresa B (ajena), cada una con su sucursal y
    departamento, para probar que nada de B se cuela en un usuario de A."""

    @classmethod
    def _crear_empresas(cls):
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="Monterrey")
        cls.departamento = Departamento.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, codigo="VTA", nombre="Ventas",
        )
        cls.ajena = Empresa.objects.create(codigo="globex", razon_social="GLOBEX SA")
        cls.sucursal_ajena = Sucursal.objects.create(empresa=cls.ajena, codigo="GDL", nombre="Guadalajara")
        cls.departamento_ajeno = Departamento.objects.create(
            empresa=cls.ajena, sucursal=cls.sucursal_ajena, codigo="VTA", nombre="Ventas",
        )


class PerfilAuthUserTests(_DosEmpresasMixin, TestCase):
    """``/api/auth/user/`` (``UserView`` de auth_kit) edita solo el perfil: nombre,
    apellido, teléfono y avatar. Lo demás se ignora y la contraseña se rechaza."""

    URL = "/api/auth/user/"

    # Lo que devolvía el GET antes de EC-844 (sin los write-only ``password`` y
    # ``roles``). NextAuth lee id, username, email, first_name, last_name,
    # permisos, is_admin_empresa e is_superuser; el resto se conserva igual.
    CAMPOS_GET = [
        "id", "username", "email", "first_name", "last_name", "is_active", "estatus",
        "empresa", "sucursal_default", "sucursales", "departamentos", "telefono",
        "avatar_url", "is_admin_empresa", "is_superuser", "is_staff", "empresa_id",
        "nombre_completo", "es_admin", "permisos", "roles_ids", "date_joined", "last_login",
        # EC-944: de solo lectura, la decisión de ``seguridad.role_identity.es_mesa_control``.
        "es_mesa_control",
    ]

    @classmethod
    def setUpTestData(cls):
        cls._crear_empresas()
        # Rol de su propia empresa: el que ``validate()`` aceptaría tras la autopromoción.
        cls.rol = Rol.objects.create(empresa=cls.empresa, codigo="ADM", nombre="Admin")

    def setUp(self):
        self.user = Usuario.objects.create(
            username="operador", email="operador@acme.test", empresa=self.empresa,
            sucursal_default=self.sucursal,
        )
        self.user.set_password(PASSWORD)
        self.user.save()
        self.user.sucursales.set([self.sucursal])
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def _estado(self):
        u = Usuario.objects.get(pk=self.user.pk)
        return {
            "is_superuser": u.is_superuser, "is_staff": u.is_staff,
            "is_admin_empresa": u.is_admin_empresa, "empresa": u.empresa_id,
            "sucursal_default": u.sucursal_default_id,
            "sucursales": sorted(u.sucursales.values_list("pk", flat=True)),
            "departamentos": sorted(u.departamentos.values_list("pk", flat=True)),
            "estatus": u.estatus, "is_active": u.is_active, "email": u.email,
            "username": u.username, "password": u.password,
            "roles": sorted(UsuarioRol.objects.filter(usuario=u).values_list("rol_id", flat=True)),
        }

    def test_patch_de_campos_protegidos_no_cambia_la_bd(self):
        cambios = {
            "is_superuser": True,
            "is_staff": True,
            "is_admin_empresa": True,
            "empresa": self.ajena.pk,
            "sucursal_default": self.sucursal_ajena.pk,
            "sucursales": [self.sucursal_ajena.pk],
            "departamentos": [self.departamento_ajeno.pk],
            "estatus": "bloqueado",
            "email": "otro@globex.test",
            "username": "otro",
            "roles": [self.rol.pk],
        }
        antes = self._estado()
        for campo, valor in cambios.items():
            # Cada campo sobre el estado original: savepoint que se revierte y un
            # usuario recién leído (``UserView`` edita el mismo objeto autenticado).
            with self.subTest(campo=campo), transaction.atomic():
                self.client.force_authenticate(user=Usuario.objects.get(pk=self.user.pk))
                response = self.client.patch(self.URL, {campo: valor}, format="json")
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn(campo, response.data)
                self.assertEqual(self._estado(), antes)
                transaction.set_rollback(True)

    def test_patch_mixto_se_rechaza_entero(self):
        """Un campo editable junto a uno protegido: 400 y no se guarda ninguno."""
        antes = self._estado()
        response = self.client.patch(self.URL, {"first_name": "Ana", "is_superuser": True}, format="json")
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(set(response.data), {"is_superuser"})
        self.assertEqual(self._estado(), antes)
        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, "")

    def test_promocion_en_dos_pasos_no_asigna_roles(self):
        """Antes: un PATCH con ``is_admin_empresa`` y otro con ``roles``."""
        self.client.patch(self.URL, {"is_admin_empresa": True}, format="json")
        self.user.refresh_from_db()
        self.client.force_authenticate(user=self.user)
        self.client.patch(self.URL, {"roles": [self.rol.pk]}, format="json")
        self.assertFalse(UsuarioRol.objects.filter(usuario=self.user).exists())

    def test_put_con_campos_protegidos_se_rechaza(self):
        antes = self._estado()
        response = self.client.put(self.URL, {
            "first_name": "Ana", "email": self.user.email, "is_superuser": True,
            "empresa": self.ajena.pk, "sucursal_default": self.sucursal_ajena.pk,
        }, format="json")
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(set(response.data), {"email", "is_superuser", "empresa", "sucursal_default"})
        self.assertEqual(self._estado(), antes)
        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, "")

    def test_put_solo_con_campos_editables(self):
        response = self.client.put(self.URL, {"first_name": "Ana", "last_name": "López"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.user.refresh_from_db()
        self.assertEqual((self.user.first_name, self.user.last_name), ("Ana", "López"))

    def test_password_se_rechaza(self):
        antes = Usuario.objects.get(pk=self.user.pk).password
        response = self.client.patch(self.URL, {"password": "1"}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Usuario.objects.get(pk=self.user.pk).password, antes)

    def test_los_cuatro_campos_editables_se_guardan(self):
        response = self.client.patch(self.URL, {
            "first_name": "Ana", "last_name": "López", "telefono": "8112345678",
            "avatar_url": "https://example.com/a.png",
        }, format="json")
        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertEqual(
            (self.user.first_name, self.user.last_name, self.user.telefono, self.user.avatar_url),
            ("Ana", "López", "8112345678", "https://example.com/a.png"),
        )

    def test_get_conserva_los_campos(self):
        response = self.client.get(self.URL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.data), self.CAMPOS_GET)
        self.assertEqual(response.data["empresa"], self.empresa.pk)
        self.assertEqual(response.data["empresa_id"], self.empresa.pk)
        self.assertEqual(response.data["sucursales"], [self.sucursal.pk])
        self.assertIs(response.data["is_superuser"], False)
        self.assertIs(response.data["is_admin_empresa"], False)


class CambioPasswordTests(TestCase):
    """``/api/auth/password/change/`` exige la contraseña actual."""

    URL = "/api/auth/password/change/"

    def setUp(self):
        self.user = Usuario.objects.create(username="operador", email="operador@acme.test")
        self.user.set_password(PASSWORD)
        self.user.save()
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def _post(self, **extra):
        body = {"new_password1": PASSWORD_NUEVA, "new_password2": PASSWORD_NUEVA, **extra}
        return self.client.post(self.URL, body, format="json")

    def test_sin_password_actual_falla(self):
        response = self._post()
        self.assertEqual(response.status_code, 400)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(PASSWORD))

    def test_password_actual_incorrecta_falla(self):
        response = self._post(old_password="no-es-la-actual")
        self.assertEqual(response.status_code, 400)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(PASSWORD))

    def test_con_password_actual_cambia(self):
        response = self._post(old_password=PASSWORD)
        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(PASSWORD_NUEVA))


class OrigenesPermitidosTests(TestCase):
    """CORS y ``enforce_origin`` aceptan solo orígenes explícitos: un sitio
    cualquiera en ``*.vercel.app`` no lee respuestas con la cookie ni escribe."""

    PRODUCCION = "https://lazzar-erp.vercel.app"
    DESARROLLO = "http://localhost:3000"
    ATACANTE = "https://sitio-ajeno.vercel.app"
    ESPERADOS = {
        "https://lazzar-erp.vercel.app",
        "http://localhost:3000", "https://localhost:3000",
        "http://localhost:3001", "https://localhost:3001",
        "http://localhost:3002", "https://localhost:3002",
    }

    @classmethod
    def setUpTestData(cls):
        cls.user = Usuario.objects.create(username="operador", email="operador@acme.test")

    def _cabeceras_cors(self, response):
        return [h for h in response.headers if h.lower().startswith("access-control-")]

    def _preflight(self, url, origen):
        return self.client.options(
            url, HTTP_ORIGIN=origen, HTTP_ACCESS_CONTROL_REQUEST_METHOD="PATCH",
            HTTP_ACCESS_CONTROL_REQUEST_HEADERS="content-type",
        )

    def test_la_lista_es_exactamente_la_confirmada(self):
        self.assertEqual(set(settings.CORS_ALLOWED_ORIGINS), self.ESPERADOS)
        self.assertEqual(list(settings.CORS_ALLOWED_ORIGIN_REGEXES), [])
        self.assertEqual(set(settings.CSRF_TRUSTED_ORIGINS), self.ESPERADOS)

    def test_origen_vercel_ajeno_no_recibe_cabeceras_cors(self):
        for url in ("/api/auth/token/refresh/", "/api/auth/user/"):
            with self.subTest(url=url):
                self.assertFalse(self._cabeceras_cors(self._preflight(url, self.ATACANTE)))

    def test_refresh_con_cookie_desde_origen_ajeno_no_es_legible(self):
        client = APIClient()
        client.cookies["auth-refresh-jwt"] = str(RefreshToken.for_user(self.user))
        response = client.post("/api/auth/token/refresh/", {}, format="json", HTTP_ORIGIN=self.ATACANTE)
        self.assertNotIn("Access-Control-Allow-Origin", response.headers)

    def test_origenes_listados_si_reciben_cabeceras(self):
        for origen in (self.PRODUCCION, self.DESARROLLO):
            for url in ("/api/auth/token/refresh/", "/api/auth/user/"):
                with self.subTest(origen=origen, url=url):
                    response = self._preflight(url, origen)
                    self.assertEqual(response["Access-Control-Allow-Origin"], origen)
                    self.assertEqual(response["Access-Control-Allow-Credentials"], "true")

    def _patch_con_cookie(self, origen):
        client = APIClient()
        client.cookies["auth-jwt"] = str(AccessToken.for_user(self.user))
        return client.patch("/api/auth/user/", {"first_name": "Ana"}, format="json", HTTP_ORIGIN=origen)

    def test_enforce_origin_rechaza_vercel_ajeno(self):
        response = self._patch_con_cookie(self.ATACANTE)
        self.assertEqual(response.status_code, 403)
        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, "")

    def test_enforce_origin_acepta_los_listados(self):
        for origen in (self.PRODUCCION, self.DESARROLLO):
            with self.subTest(origen=origen):
                self.assertEqual(self._patch_con_cookie(origen).status_code, 200)


class IaCrearUsuarioTests(_DosEmpresasMixin, TestCase):
    """Herramienta ``create_usuario`` del asistente: un admin de empresa no concede
    ``is_staff`` ni asigna sucursales o departamentos de otra empresa."""

    @classmethod
    def setUpTestData(cls):
        cls._crear_empresas()
        cls.admin = Usuario.objects.create(
            username="admin", email="admin@acme.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )

    def _crear(self, **extra):
        from ia.api.views import AIAssistantAPIView

        args = {
            "username": "nuevo", "email": "nuevo@acme.test", "password": PASSWORD,
            "sucursal_default": self.sucursal.pk, **extra,
        }
        return AIAssistantAPIView()._tool_create_usuario(SimpleNamespace(user=self.admin), args)

    def _no_se_creo(self):
        self.assertFalse(Usuario.objects.filter(email="nuevo@acme.test").exists())

    def test_admin_no_concede_is_staff(self):
        self.assertFalse(self._crear(is_staff=True)["ok"])
        self._no_se_creo()

    def test_admin_no_concede_ninguna_bandera_de_la_lista_compartida(self):
        """Misma lista que ``UsuarioViewSet``: vive en ``UsuarioSerializer``."""
        self.assertEqual(
            UsuarioSerializer.BANDERAS_PRIVILEGIO, ("is_superuser", "is_admin_empresa", "is_staff"),
        )
        for bandera in UsuarioSerializer.BANDERAS_PRIVILEGIO:
            with self.subTest(bandera=bandera):
                resultado = self._crear(**{bandera: True})
                self.assertFalse(resultado["ok"], resultado)
                self.assertIn(f"`{bandera}`", resultado["error"])
                self._no_se_creo()

    def test_admin_no_asigna_sucursales_ajenas(self):
        self.assertFalse(self._crear(sucursales=[self.sucursal_ajena.pk])["ok"])
        self._no_se_creo()

    def test_admin_no_asigna_departamentos_ajenos(self):
        self.assertFalse(self._crear(departamentos=[self.departamento_ajeno.pk])["ok"])
        self._no_se_creo()

    def test_alta_valida_dentro_de_la_empresa(self):
        resultado = self._crear(sucursales=[self.sucursal.pk], departamentos=[self.departamento.pk])
        self.assertTrue(resultado["ok"], resultado)
        nuevo = Usuario.objects.get(email="nuevo@acme.test")
        self.assertEqual(nuevo.empresa_id, self.empresa.pk)
        self.assertFalse(nuevo.is_staff)


class UsuarioViewSetAlcanceTests(_DosEmpresasMixin, TestCase):
    """``/api/v1/usuarios/``: sucursales, departamentos y sucursal por defecto
    deben ser de la empresa del usuario editado, aunque llegue uno solo."""

    URL = "/api/v1/usuarios/"

    @classmethod
    def setUpTestData(cls):
        cls._crear_empresas()
        cls.admin = Usuario.objects.create(
            username="admin", email="admin@acme.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.superusuario = Usuario.objects.create(
            username="root", email="root@acme.test", empresa=cls.empresa, is_superuser=True,
        )

    def setUp(self):
        self.objetivo = Usuario.objects.create(
            username="operador", email="operador@acme.test", empresa=self.empresa,
            sucursal_default=self.sucursal,
        )

    def _patch(self, body, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client.patch(f"{self.URL}{self.objetivo.pk}/", body, format="json")

    def _alcance(self):
        u = Usuario.objects.get(pk=self.objetivo.pk)
        return (
            u.empresa_id, u.sucursal_default_id,
            sorted(u.sucursales.values_list("pk", flat=True)),
            sorted(u.departamentos.values_list("pk", flat=True)),
        )

    def test_rechaza_cada_campo_ajeno_aunque_llegue_solo(self):
        cuerpos = {
            "sucursales": {"sucursales": [self.sucursal_ajena.pk]},
            "departamentos": {"departamentos": [self.departamento_ajeno.pk]},
            "sucursal_default": {"sucursal_default": self.sucursal_ajena.pk},
        }
        antes = self._alcance()
        for quien in (self.admin, self.superusuario):
            for campo, body in cuerpos.items():
                with self.subTest(usuario=quien.username, campo=campo):
                    response = self._patch(body, quien)
                    self.assertEqual(response.status_code, 400, getattr(response, "data", None))
                    self.assertIn(campo, response.data)
                    self.assertEqual(self._alcance(), antes)

    def test_campos_de_la_empresa_se_guardan(self):
        response = self._patch({
            "sucursales": [self.sucursal.pk], "departamentos": [self.departamento.pk],
            "sucursal_default": self.sucursal.pk,
        }, self.admin)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            self._alcance(),
            (self.empresa.pk, self.sucursal.pk, [self.sucursal.pk], [self.departamento.pk]),
        )

    def test_superusuario_mueve_de_empresa_con_su_alcance(self):
        response = self._patch({
            "empresa": self.ajena.pk, "sucursal_default": self.sucursal_ajena.pk,
            "sucursales": [self.sucursal_ajena.pk], "departamentos": [self.departamento_ajeno.pk],
        }, self.superusuario)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            self._alcance(),
            (self.ajena.pk, self.sucursal_ajena.pk, [self.sucursal_ajena.pk], [self.departamento_ajeno.pk]),
        )

    def test_cambiar_empresa_sin_alcance_valida_el_que_ya_tiene(self):
        """Mover al usuario de empresa sin mandar alcance falla si el que ya
        tiene es de la empresa anterior: no se queda con sucursales ajenas."""
        self.objetivo.sucursales.set([self.sucursal])
        self.objetivo.departamentos.set([self.departamento])
        antes = self._alcance()
        response = self._patch({"empresa": self.ajena.pk}, self.superusuario)
        self.assertEqual(response.status_code, 400, getattr(response, "data", None))
        self.assertEqual(
            set(response.data), {"sucursal_default", "sucursales", "departamentos"}
        )
        self.assertEqual(self._alcance(), antes)

    def test_cambiar_empresa_reemplazando_parte_del_alcance(self):
        """Lo que llega se valida tal cual; lo que no llega, con su valor actual."""
        self.objetivo.sucursales.set([self.sucursal])
        response = self._patch({
            "empresa": self.ajena.pk, "sucursal_default": self.sucursal_ajena.pk,
        }, self.superusuario)
        self.assertEqual(response.status_code, 400, getattr(response, "data", None))
        self.assertEqual(set(response.data), {"sucursales"})

    def test_empresa_nula_con_sucursales_falla(self):
        """``empresa: null`` no se acepta (#1048): el usuario desaparecería de la lista
        del superusuario, así que ni se llega a revisar las sucursales."""
        antes = self._alcance()
        response = self._patch({"empresa": None, "sucursales": [self.sucursal.pk]}, self.superusuario)
        self.assertEqual(response.status_code, 400, getattr(response, "data", None))
        self.assertIn("empresa", response.data)
        self.assertEqual(self._alcance(), antes)

    def test_patch_sin_alcance_no_consulta_empresa(self):
        """La empresa destino se compara por id: un PATCH sin campos de alcance
        no lee la fila de ``empresas`` del usuario editado."""
        client = APIClient()
        client.force_authenticate(user=self.superusuario)
        objetivo = Usuario.objects.get(pk=self.objetivo.pk)  # sin la empresa en caché
        with CaptureQueriesContext(connection) as ctx:
            response = client.patch(f"{self.URL}{objetivo.pk}/", {"first_name": "Ana"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(
            [q["sql"] for q in ctx.captured_queries if 'FROM "empresas"' in q["sql"]]
        )

    def test_alta_de_admin_con_sucursal_ajena_falla(self):
        client = APIClient()
        client.force_authenticate(user=self.admin)
        response = client.post(self.URL, {
            "username": "nuevo", "email": "nuevo@acme.test", "password": PASSWORD,
            "empresa": self.empresa.pk, "sucursal_default": self.sucursal.pk,
            "sucursales": [self.sucursal_ajena.pk],
        }, format="json")
        self.assertEqual(response.status_code, 400, getattr(response, "data", None))
        self.assertFalse(Usuario.objects.filter(email="nuevo@acme.test").exists())


class SuperusuarioEmpresaActivaTests(_DosEmpresasMixin, TestCase):
    """EC-843: en ``/api/v1/usuarios/`` el superusuario solo ve y edita usuarios
    de su empresa activa, como en el resto del ERP (EC-798). Puede mover a uno de
    ellos a otra empresa, pero su propia empresa solo cambia por
    ``/api/v1/nucleo/cambiar-empresa/``."""

    URL = "/api/v1/usuarios/"

    @classmethod
    def setUpTestData(cls):
        cls._crear_empresas()
        cls.ajeno = Usuario.objects.create(
            username="ajeno", email="ajeno@globex.test", empresa=cls.ajena,
            sucursal_default=cls.sucursal_ajena,
        )

    def setUp(self):
        self.root = Usuario.objects.create(
            username="root", email="root@acme.test", empresa=self.empresa,
            sucursal_default=self.sucursal, is_superuser=True,
        )
        self.objetivo = Usuario.objects.create(
            username="operador", email="operador@acme.test", empresa=self.empresa,
            sucursal_default=self.sucursal,
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.root)

    def _alcance(self, user):
        u = Usuario.objects.get(pk=user.pk)
        return (
            u.empresa_id, u.sucursal_default_id,
            sorted(u.sucursales.values_list("pk", flat=True)),
            sorted(u.departamentos.values_list("pk", flat=True)),
        )

    def test_lista_solo_su_empresa_activa(self):
        response = self.client.get(self.URL)
        self.assertEqual(response.status_code, 200)
        ids = {u["id"] for u in response.data}
        self.assertEqual(ids, {self.root.pk, self.objetivo.pk})

    def test_usuario_de_otra_empresa_da_404(self):
        url = f"{self.URL}{self.ajeno.pk}/"
        antes = self._alcance(self.ajeno)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.patch(url, {"first_name": "X"}, format="json").status_code, 404)
        self.assertEqual(self.client.put(url, {"first_name": "X"}, format="json").status_code, 404)
        self.assertEqual(self.client.delete(url).status_code, 404)
        self.assertTrue(Usuario.objects.filter(pk=self.ajeno.pk, first_name="").exists())
        self.assertEqual(self._alcance(self.ajeno), antes)

    def test_sin_empresa_activa_no_ve_a_nadie(self):
        Usuario.objects.filter(pk=self.root.pk).update(empresa=None, sucursal_default=None)
        self.root.refresh_from_db()
        self.client.force_authenticate(user=self.root)
        self.assertEqual(self.client.get(self.URL).data, [])
        self.assertEqual(self.client.get(f"{self.URL}{self.objetivo.pk}/").status_code, 404)

    def test_mueve_a_un_usuario_de_su_empresa_y_deja_de_verlo(self):
        response = self.client.patch(f"{self.URL}{self.objetivo.pk}/", {
            "empresa": self.ajena.pk, "sucursal_default": self.sucursal_ajena.pk,
        }, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self._alcance(self.objetivo), (self.ajena.pk, self.sucursal_ajena.pk, [], []))
        self.assertEqual(self.client.get(f"{self.URL}{self.objetivo.pk}/").status_code, 404)

    def test_no_cambia_su_propia_empresa_aqui(self):
        """Con el alcance de la empresa destino: 403 y nada cambia. Dejarse sin
        empresa ni llega ahí: ``UsuarioSerializer`` lo rechaza con 400 (#1048)."""
        antes = self._alcance(self.root)
        cuerpos = (
            ({"empresa": self.ajena.pk, "sucursal_default": self.sucursal_ajena.pk}, 403),
            ({"empresa": None, "sucursal_default": None}, 400),
        )
        for body, estatus in cuerpos:
            with self.subTest(body=body):
                response = self.client.patch(f"{self.URL}{self.root.pk}/", body, format="json")
                self.assertEqual(response.status_code, estatus, response.data)
                if estatus == 403:
                    self.assertIn("cambiar-empresa", str(response.data["detail"]))
                else:
                    self.assertIn("empresa", response.data)
                self.assertEqual(self._alcance(self.root), antes)

    def test_editarse_sin_cambiar_de_empresa_sigue_funcionando(self):
        """El front edita con PUT/PATCH reenviando la empresa que ya tiene."""
        response = self.client.patch(f"{self.URL}{self.root.pk}/", {
            "empresa": self.empresa.pk, "first_name": "Root",
        }, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.root.refresh_from_db()
        self.assertEqual((self.root.empresa_id, self.root.first_name), (self.empresa.pk, "Root"))


class MfaCodigoTests(TestCase):
    """Quitar el método MFA activo o cambiar el primario exige un código válido."""

    @classmethod
    def setUpTestData(cls):
        cls.user = Usuario.objects.create(username="operador", email="operador@acme.test")

    def setUp(self):
        self.app = MFAMethod.objects.create(
            user=self.user, name="app", secret=pyotp.random_base32(), is_primary=True, is_active=True,
        )
        self.email = MFAMethod.objects.create(
            user=self.user, name="email", secret=pyotp.random_base32(), is_primary=False, is_active=True,
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def _codigo(self, metodo):
        return MFAHandlerRegistry.get_handler(metodo).get_otp_code()

    def test_borrar_metodo_activo_sin_codigo_falla(self):
        response = self.client.post("/api/auth/mfa/delete/", {"method": "app"}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertTrue(MFAMethod.objects.filter(pk=self.app.pk).exists())

    def test_borrar_metodo_activo_con_codigo_incorrecto_falla(self):
        response = self.client.post("/api/auth/mfa/delete/", {"method": "app", "code": "000000"}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertTrue(MFAMethod.objects.filter(pk=self.app.pk).exists())

    def test_borrar_metodo_activo_con_codigo_valido(self):
        response = self.client.post(
            "/api/auth/mfa/delete/", {"method": "email", "code": self._codigo(self.email)}, format="json",
        )
        self.assertEqual(response.status_code, 204)
        self.assertFalse(MFAMethod.objects.filter(pk=self.email.pk).exists())

    def test_cambiar_primario_sin_codigo_falla(self):
        response = self.client.post("/api/auth/mfa/primary/", {"method": "email"}, format="json")
        self.assertEqual(response.status_code, 400)
        self.app.refresh_from_db()
        self.assertTrue(self.app.is_primary)

    def test_cambiar_primario_con_codigo_del_primario(self):
        response = self.client.post(
            "/api/auth/mfa/primary/", {"method": "email", "primary_code": self._codigo(self.app)},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.email.refresh_from_db()
        self.assertTrue(self.email.is_primary)


class MoverAEmpresaInactivaTests(_DosEmpresasMixin, TestCase):
    """EC-843 (revisión): en ``/api/v1/usuarios/`` un cambio de empresa solo va a
    una empresa activa (``empresas_activas``); reenviar la que ya tiene vale
    aunque esté inactiva."""

    URL = "/api/v1/usuarios/"

    @classmethod
    def setUpTestData(cls):
        cls._crear_empresas()
        cls.cerrada = Empresa.objects.create(codigo="cerrada", razon_social="CERRADA SA", activo=False)
        cls.sucursal_cerrada = Sucursal.objects.create(empresa=cls.cerrada, codigo="CER", nombre="Cerrada")

    def _cliente(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def test_no_mueve_a_una_empresa_inactiva(self):
        root = Usuario.objects.create(
            username="root", email="root@acme.test", empresa=self.empresa, is_superuser=True,
        )
        objetivo = Usuario.objects.create(
            username="op", email="op@acme.test", empresa=self.empresa, sucursal_default=self.sucursal,
        )
        resp = self._cliente(root).patch(f"{self.URL}{objetivo.pk}/", {
            "empresa": self.cerrada.pk, "sucursal_default": self.sucursal_cerrada.pk,
        }, format="json")
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("empresa", resp.data)
        objetivo.refresh_from_db()
        self.assertEqual(
            (objetivo.empresa_id, objetivo.sucursal_default_id), (self.empresa.pk, self.sucursal.pk)
        )

    def test_mover_a_una_activa_sigue_funcionando(self):
        root = Usuario.objects.create(
            username="root", email="root@acme.test", empresa=self.empresa, is_superuser=True,
        )
        objetivo = Usuario.objects.create(
            username="op", email="op@acme.test", empresa=self.empresa, sucursal_default=self.sucursal,
        )
        resp = self._cliente(root).patch(f"{self.URL}{objetivo.pk}/", {
            "empresa": self.ajena.pk, "sucursal_default": self.sucursal_ajena.pk,
        }, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)

    def test_reenviar_la_empresa_inactiva_que_ya_tiene_vale(self):
        """El front reenvía ``empresa`` en cada edición."""
        root = Usuario.objects.create(
            username="root", email="root@cerrada.test", empresa=self.cerrada, is_superuser=True,
        )
        objetivo = Usuario.objects.create(
            username="op", email="op@cerrada.test", empresa=self.cerrada,
            sucursal_default=self.sucursal_cerrada,
        )
        resp = self._cliente(root).patch(f"{self.URL}{objetivo.pk}/", {
            "empresa": self.cerrada.pk, "first_name": "Ana",
        }, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        objetivo.refresh_from_db()
        self.assertEqual((objetivo.empresa_id, objetivo.first_name), (self.cerrada.pk, "Ana"))


class EmpresaPropiaWebCoreYAdminTests(_DosEmpresasMixin, TestCase):
    """EC-843 (revisión): nadie cambia su propia empresa en el Web Core ni en el
    admin de Django; solo por ``cambiar-empresa``. A otros usuarios se les sigue
    moviendo como antes."""

    @classmethod
    def setUpTestData(cls):
        cls._crear_empresas()

    def setUp(self):
        from django.test import Client

        self.root = Usuario.objects.create(
            username="root", email="root@acme.test", empresa=self.empresa,
            sucursal_default=self.sucursal, is_superuser=True, is_staff=True,
        )
        self.otro = Usuario.objects.create(
            username="op", email="op@acme.test", empresa=self.empresa, sucursal_default=self.sucursal,
        )
        self.web = Client()
        self.web.force_login(self.root)

    def _datos_web(self, usuario, **cambios):
        datos = {
            "username": usuario.username, "email": usuario.email,
            "first_name": usuario.first_name, "last_name": usuario.last_name, "telefono": "",
            "empresa": usuario.empresa_id or "", "sucursal_default": usuario.sucursal_default_id or "",
        }
        datos.update(cambios)
        return datos

    def _url_web(self, usuario):
        from django.urls import reverse

        return reverse("usuarios:usuario_update", args=[usuario.pk])

    def test_web_core_no_cambia_su_propia_empresa(self):
        from usuarios.forms import UsuarioChangeForm

        resp = self.web.post(self._url_web(self.root), self._datos_web(
            self.root, empresa=self.ajena.pk, sucursal_default=self.sucursal_ajena.pk,
        ))
        self.assertEqual(resp.status_code, 200)  # el formulario se vuelve a mostrar
        self.assertIn(UsuarioChangeForm.MENSAJE_EMPRESA_PROPIA, resp.context["form"].errors["empresa"])
        self.root.refresh_from_db()
        self.assertEqual(self.root.empresa_id, self.empresa.pk)

    def test_web_core_reenviar_su_misma_empresa_funciona(self):
        resp = self.web.post(self._url_web(self.root), self._datos_web(self.root, first_name="Root"))
        self.assertEqual(resp.status_code, 302, getattr(resp, "context", None) and resp.context["form"].errors)
        self.root.refresh_from_db()
        self.assertEqual((self.root.empresa_id, self.root.first_name), (self.empresa.pk, "Root"))

    def test_web_core_sigue_moviendo_a_otros(self):
        resp = self.web.post(self._url_web(self.otro), self._datos_web(
            self.otro, empresa=self.ajena.pk, sucursal_default=self.sucursal_ajena.pk,
        ))
        self.assertEqual(resp.status_code, 302)
        self.otro.refresh_from_db()
        self.assertEqual(self.otro.empresa_id, self.ajena.pk)

    def test_admin_empresa_de_solo_lectura_solo_para_si_mismo(self):
        admin_usuarios = site._registry[Usuario]
        request = RequestFactory().get("/admin/")
        request.user = self.root
        self.assertIn("empresa", admin_usuarios.get_readonly_fields(request, self.root))
        self.assertNotIn("empresa", admin_usuarios.get_readonly_fields(request, self.otro))
        self.assertNotIn("empresa", admin_usuarios.get_form(request, self.root).base_fields)
        self.assertIn("empresa", admin_usuarios.get_form(request, self.otro).base_fields)

    def test_admin_pagina_propia_se_abre_sin_campo_empresa(self):
        resp = self.web.get(f"/admin/usuarios/usuario/{self.root.pk}/change/")
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn('name="empresa"', resp.content.decode())
        resp_otro = self.web.get(f"/admin/usuarios/usuario/{self.otro.pk}/change/")
        self.assertIn('name="empresa"', resp_otro.content.decode())


class EsMesaControlTests(_DosEmpresasMixin, TestCase):
    """EC-944: la bandera ``es_mesa_control`` de ``/api/auth/user/`` y del login es
    exactamente lo que deciden las acciones de Mesa de Control.

    Cada usuario se compara contra las acciones reales con un id que no existe: el
    gate corre antes de ``get_object()``, así que quien pasa recibe ``404`` y quien
    no, el ``400 {"permiso": ...}`` de siempre. La cancelación de WMS se compara
    llamando a su ``exigir_permiso`` (nadie aquí tiene ``WMS-CANCELAR``).
    """

    PERFIL = "/api/auth/user/"
    LOGIN = "/api/auth/login/"
    PK_INEXISTENTE = 987654321
    ACCIONES = (
        ("post", "/api/v1/ventas/cotizaciones/{pk}/autorizar/"),
        ("post", "/api/v1/ventas/cotizaciones/{pk}/rechazar/"),
        ("post", "/api/v1/ventas/cotizaciones/{pk}/aceptar-cambios/"),
        ("post", "/api/v1/ventas/cotizaciones/{pk}/rechazar-cambios/"),
        ("post", "/api/v1/ventas/pedidos/{pk}/cancelar/"),
        ("post", "/api/v1/ventas/pedidos/{pk}/retener/"),
        ("post", "/api/v1/ventas/pedidos/{pk}/liberar/"),
        ("get", "/api/v1/ventas/pedidos/{pk}/editar-mesa-control-contexto/"),
        ("post", "/api/v1/ventas/pedidos/{pk}/editar-mesa-control/"),
        ("get", "/api/v1/ventas/pedidos/{pk}/programar/"),
        ("patch", "/api/v1/ventas/pedidos/{pk}/programar/"),
        ("post", "/api/v1/ventas/pedidos/{pk}/vincular-sku-muestra/"),
    )
    SIN_PERMISO = {"permiso": "Acción disponible solo para mesa de control."}

    @classmethod
    def setUpTestData(cls):
        cls._crear_empresas()
        cls.rol_mesa = Rol.objects.create(
            empresa=cls.empresa, codigo="MESACONTROL-0002", nombre="Mesa-de-control",
            estatus=Rol.Estatus.ACTIVO,
        )
        cls.rol_mesa_inactivo = Rol.objects.create(
            empresa=cls.empresa, codigo="MESACONTROL-0009", nombre="Mesa-de-control vieja",
            estatus=Rol.Estatus.INACTIVO,
        )
        cls.rol_ventas = Rol.objects.create(
            empresa=cls.empresa, codigo="ventas-0001", nombre="Ventas", estatus=Rol.Estatus.ACTIVO,
        )
        cls.rol_mesa_ajeno = Rol.objects.create(
            empresa=cls.ajena, codigo="MESACONTROL-0002", nombre="Mesa-de-control",
            estatus=Rol.Estatus.ACTIVO,
        )

        def usuario(nombre, **extra):
            return Usuario.objects.create(
                username=nombre, email=f"{nombre}@acme.test", empresa=cls.empresa,
                sucursal_default=cls.sucursal, **extra,
            )

        def asignar(user, rol):
            UsuarioRol.objects.create(usuario=user, rol=rol, empresa=rol.empresa)

        cls.superusuario = usuario("root", is_superuser=True, is_staff=True)
        cls.admin = usuario("admin", is_admin_empresa=True)
        cls.mesa = usuario("mesa")
        asignar(cls.mesa, cls.rol_mesa)
        cls.inactivo = usuario("inactivo", estatus=Usuario.Estatus.BLOQUEADO)
        asignar(cls.inactivo, cls.rol_mesa)
        cls.ventas = usuario("ventas")
        asignar(cls.ventas, cls.rol_ventas)
        cls.rol_inactivo = usuario("rolinactivo")
        asignar(cls.rol_inactivo, cls.rol_mesa_inactivo)
        cls.rol_ajeno = usuario("rolajeno")
        asignar(cls.rol_ajeno, cls.rol_mesa_ajeno)
        # Los códigos de lectura de Mesa de Control por GRANT directo, sin el rol.
        cls.solo_grant = usuario("sologrant")
        for clave in ("R-MESACONTROL", "R-MESACONTROL-COTI", "R-MESACONTROL-PEDIDOS", "R-MESACONTROL-CLIENTES"):
            permiso, _ = Permiso.objects.get_or_create(clave=clave, defaults={"nombre": clave})
            UsuarioPermiso.objects.create(usuario=cls.solo_grant, permiso=permiso, tipo=UsuarioPermiso.TIPO_GRANT)

        cls.esperado = {
            "superusuario": True,
            "admin": True,
            "mesa": True,
            "inactivo": False,
            "ventas": False,
            "rol_inactivo": False,
            "rol_ajeno": False,
            "solo_grant": False,
        }

    def _cliente(self, user):
        client = APIClient()
        client.force_authenticate(user=Usuario.objects.get(pk=user.pk))
        return client

    def _bandera(self, user):
        response = self._cliente(user).get(self.PERFIL)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data["es_mesa_control"]

    def _assert_acciones_coinciden(self, user, bandera):
        for metodo, url in self.ACCIONES:
            with self.subTest(usuario=user.username, accion=f"{metodo.upper()} {url}"):
                response = getattr(self._cliente(user), metodo)(
                    url.format(pk=self.PK_INEXISTENTE), {"motivo": "prueba"}, format="json",
                )
                if bandera:
                    self.assertEqual(response.status_code, 404, response.data)
                else:
                    self.assertEqual(response.status_code, 400, response.data)
                    self.assertEqual(response.data, self.SIN_PERMISO)
        with self.subTest(usuario=user.username, accion="wms.exigir_permiso"):
            fresco = Usuario.objects.get(pk=user.pk)
            if bandera:
                exigir_permiso_cancelar_wms(fresco)
            else:
                with self.assertRaises(PermissionDenied):
                    exigir_permiso_cancelar_wms(fresco)

    def test_bandera_y_acciones_coinciden(self):
        for atributo, esperado in self.esperado.items():
            user = getattr(self, atributo)
            with self.subTest(usuario=atributo):
                bandera = self._bandera(user)
                self.assertIs(bandera, esperado)
                self._assert_acciones_coinciden(user, bandera)

    def test_superusuario_tras_cambiar_de_empresa(self):
        response = self._cliente(self.superusuario).post(
            "/api/v1/nucleo/cambiar-empresa/", {"empresa": self.ajena.pk}, format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["empresa_id"], self.ajena.pk)
        self.assertIs(response.data["es_mesa_control"], True)
        self.assertIs(self._bandera(self.superusuario), True)
        self._assert_acciones_coinciden(self.superusuario, True)

    def test_login_trae_la_bandera(self):
        for atributo in ("mesa", "ventas", "admin"):
            user = getattr(self, atributo)
            user.set_password(PASSWORD)
            user.save()
            with self.subTest(usuario=atributo):
                response = APIClient().post(
                    self.LOGIN, {"email": user.email, "password": PASSWORD}, format="json",
                )
                self.assertEqual(response.status_code, 200, response.data)
                self.assertIs(response.data["user"]["es_mesa_control"], self.esperado[atributo])
                self.assertIs(response.data["user"]["es_mesa_control"], self._bandera(user))

    def test_login_con_mfa_trae_la_bandera_en_el_segundo_paso(self):
        for atributo in ("mesa", "ventas"):
            user = getattr(self, atributo)
            user.set_password(PASSWORD)
            user.save()
            metodo = MFAMethod.objects.create(
                user=user, name="app", secret=pyotp.random_base32(), is_primary=True, is_active=True,
            )
            with self.subTest(usuario=atributo):
                client = APIClient()
                paso1 = client.post(self.LOGIN, {"email": user.email, "password": PASSWORD}, format="json")
                self.assertEqual(paso1.status_code, 200, paso1.data)
                self.assertIs(paso1.data["mfa_enabled"], True)
                self.assertNotIn("user", paso1.data)
                paso2 = client.post(
                    f"{self.LOGIN}verify/",
                    {
                        "ephemeral_token": paso1.data["ephemeral_token"],
                        "code": MFAHandlerRegistry.get_handler(metodo).get_otp_code(),
                    },
                    format="json",
                )
                self.assertEqual(paso2.status_code, 200, paso2.data)
                self.assertIs(paso2.data["user"]["es_mesa_control"], self.esperado[atributo])

    def test_patch_no_cambia_la_bandera(self):
        for user, valor in ((self.ventas, True), (self.mesa, False)):
            with self.subTest(usuario=user.username):
                antes = self._bandera(user)
                response = self._cliente(user).patch(self.PERFIL, {"es_mesa_control": valor}, format="json")
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn("es_mesa_control", response.data)
                self.assertIs(self._bandera(user), antes)
                self._assert_acciones_coinciden(user, antes)


class BorrarUsuarioConHistorialTests(_DosEmpresasMixin, TestCase):
    """#1711: las FK ``usuario`` de los documentos operativos (``Recepcion``,
    ``MovimientoInventario``, OC, OP, WMS…) son ``PROTECT``. Borrar al usuario que los
    registró se rechaza (409 en la API, aviso en el Web Core) sin tocar nada, haya o no
    inspección de calidad de por medio (antes solo esa la frenaba, EC-1040); un usuario
    sin historial se borra como antes."""

    URL = "/api/v1/usuarios/"

    @classmethod
    def setUpTestData(cls):
        from hr.models import Empleado, Puesto
        from inventarios.models import Almacen

        cls._crear_empresas()
        cls.admin = Usuario.objects.create(
            username="admin", email="admin@acme.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.root = Usuario.objects.create(
            username="root", email="root@acme.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_superuser=True, is_staff=True,
        )
        cls.almacen = Almacen.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, codigo="ALM", nombre="Almacén")
        cls.inspector = Empleado.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, departamento=cls.departamento,
            puesto=Puesto.objects.create(empresa=cls.empresa, nombre="Inspector"),
            numero_empleado="EMP-1040", nombre="Ana", apellido_paterno="Lopez", fecha_ingreso="2026-01-01",
        )

    def setUp(self):
        from compras.models import CalidadInspeccion, Recepcion
        from django.utils import timezone
        from inventarios.models import MovimientoInventario

        self.con_historial = Usuario.objects.create(
            username="almacenista", email="almacenista@acme.test", empresa=self.empresa,
            sucursal_default=self.sucursal,
        )
        self.sin_historial = Usuario.objects.create(
            username="temporal", email="temporal@acme.test", empresa=self.empresa, sucursal_default=self.sucursal,
        )
        self.recepcion = Recepcion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, almacen=self.almacen, usuario=self.con_historial,
            folio="RC-1040", fecha_recepcion=timezone.now(), estatus=Recepcion.EstatusRecepcion.CERRADA,
        )
        self.movimiento = MovimientoInventario.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, usuario=self.con_historial,
            tipo_movimiento="ENTRADA", recepcion=self.recepcion,
        )
        self.inspeccion = CalidadInspeccion.objects.create(
            recepcion=self.recepcion, inspector=self.inspector, fecha=timezone.localdate(), estado="aprobada",
            movimiento_inventario=self.movimiento,
        )

    def _intacto(self):
        from compras.models import CalidadInspeccion, Recepcion
        from inventarios.models import MovimientoInventario

        self.assertTrue(Usuario.objects.filter(pk=self.con_historial.pk).exists())
        self.assertTrue(Recepcion.objects.filter(pk=self.recepcion.pk).exists())
        self.assertTrue(MovimientoInventario.objects.filter(pk=self.movimiento.pk).exists())
        self.assertTrue(CalidadInspeccion.objects.filter(
            pk=self.inspeccion.pk, movimiento_inventario=self.movimiento).exists())

    # Lo bloquean sus propios documentos (#1711), ya no la inspección que el CASCADE alcanzaba.
    MENSAJE_HISTORIAL = "No se puede eliminar porque tiene registros ligados: movimientos inventario, recepciones."

    def test_api_rechaza_con_409_y_no_borra_nada(self):
        """Mismo 409 ``{"detail": ...}`` que finanzas (``nucleo.borrado``, #1714)."""
        for quien in (self.admin, self.root):
            with self.subTest(quien=quien.username):
                client = APIClient()
                client.force_authenticate(user=quien)
                resp = client.delete(f"{self.URL}{self.con_historial.pk}/")
                self.assertEqual(resp.status_code, 409, resp.content[:300])
                self.assertEqual(resp.json(), {"detail": self.MENSAJE_HISTORIAL})
                self._intacto()

    def test_sin_inspeccion_tampoco_borra_su_recepcion_ni_su_movimiento(self):
        """#1711: sin inspección de por medio, el CASCADE se llevaba la recepción y su
        movimiento (kardex descuadrado) y el usuario se borraba con 204."""
        from compras.models import Recepcion
        from inventarios.models import MovimientoInventario

        self.inspeccion.delete()
        client = APIClient()
        client.force_authenticate(user=self.admin)
        resp = client.delete(f"{self.URL}{self.con_historial.pk}/")
        self.assertEqual(resp.status_code, 409, resp.content[:300])
        self.assertEqual(resp.json(), {"detail": self.MENSAJE_HISTORIAL})
        self.assertTrue(Usuario.objects.filter(pk=self.con_historial.pk).exists())
        self.assertTrue(Recepcion.objects.filter(pk=self.recepcion.pk, usuario=self.con_historial).exists())
        self.assertTrue(MovimientoInventario.objects.filter(pk=self.movimiento.pk, usuario=self.con_historial).exists())

    def test_el_mensaje_dice_lo_que_bloquea(self):
        """Bloqueado por otra FK ``PROTECT`` (póliza que creó), no por inventario."""
        from django.contrib.messages import get_messages
        from django.test import Client
        from django.urls import reverse

        from finanzas.models import Poliza

        Poliza.objects.create(empresa=self.empresa, sucursal=self.sucursal, usuario_creacion=self.sin_historial)
        esperado = "No se puede eliminar porque tiene registros ligados: pólizas."
        client = APIClient()
        client.force_authenticate(user=self.admin)
        resp = client.delete(f"{self.URL}{self.sin_historial.pk}/")
        self.assertEqual(resp.status_code, 409, resp.content[:300])
        self.assertEqual(resp.json(), {"detail": esperado})

        web = Client()
        web.force_login(self.root)
        resp = web.post(reverse("usuarios:usuario_delete", kwargs={"pk": self.sin_historial.pk}))
        self.assertEqual([str(m) for m in get_messages(resp.wsgi_request)], [esperado])
        self.assertTrue(Usuario.objects.filter(pk=self.sin_historial.pk).exists())

    def test_api_borra_al_usuario_sin_historial(self):
        client = APIClient()
        client.force_authenticate(user=self.admin)
        resp = client.delete(f"{self.URL}{self.sin_historial.pk}/")
        self.assertEqual(resp.status_code, 204, resp.content[:300])
        self.assertFalse(Usuario.objects.filter(pk=self.sin_historial.pk).exists())

    def test_web_core_avisa_y_no_borra_nada(self):
        from auditoria.models import AuditoriaEvento
        from django.contrib.messages import get_messages
        from django.test import Client
        from django.urls import reverse

        web = Client()
        web.force_login(self.root)
        resp = web.post(reverse("usuarios:usuario_delete", kwargs={"pk": self.con_historial.pk}))
        self.assertRedirects(resp, reverse("usuarios:usuario_list"), fetch_redirect_response=False)
        self.assertEqual([str(m) for m in get_messages(resp.wsgi_request)], [self.MENSAJE_HISTORIAL])
        self._intacto()
        self.assertFalse(AuditoriaEvento.objects.filter(accion="DELETE", tabla="usuarios").exists())

    def test_web_core_borra_audita_y_confirma(self):
        """El DELETE queda en ``AuditoriaEvento`` y el listado muestra ``success_message``."""
        from auditoria.models import AuditoriaEvento
        from django.contrib.messages import get_messages
        from django.test import Client
        from django.urls import reverse

        web = Client()
        web.force_login(self.root)
        pk = self.sin_historial.pk
        resp = web.post(reverse("usuarios:usuario_delete", kwargs={"pk": pk}))
        self.assertRedirects(resp, reverse("usuarios:usuario_list"), fetch_redirect_response=False)
        self.assertFalse(Usuario.objects.filter(pk=pk).exists())
        self.assertEqual(
            [str(m) for m in get_messages(resp.wsgi_request)], ["El usuario temporal fue eliminado correctamente."],
        )
        evento = AuditoriaEvento.objects.get(accion="DELETE", tabla="usuarios")
        self.assertEqual(
            (evento.id_registro, evento.empresa_id, evento.usuario_id, evento.modulo),
            (str(pk), self.empresa.pk, self.root.pk, "usuarios"),
        )


class FkUsuarioSinCascadaTests(SimpleTestCase):
    """#1711: borrar un usuario solo arrastra sus datos personales y de sesión. Una FK
    nueva al usuario en CASCADE (p. ej. el autor de un documento) tiene que decidirse:
    ``PROTECT`` para conservar el historial operativo, o agregarse aquí si es personal."""

    PERSONALES = {
        ("account", "EmailAddress"), ("admin", "LogEntry"), ("authtoken", "Token"),
        ("authtoken", "TokenProxy"), ("finanzas", "ClaveIdempotencia"), ("ia", "CloudIntegration"),
        ("mfa", "MFAMethod"), ("notificaciones", "Notificacion"), ("seguridad", "UsuarioPermiso"),
        ("seguridad", "UsuarioRol"),
    }

    def test_solo_datos_personales_se_borran_en_cascada(self):
        from django.apps import apps
        from django.db import models

        en_cascada = {
            (m._meta.app_label, m.__name__, f.name)
            for m in apps.get_models()
            for f in m._meta.get_fields()
            if isinstance(f, models.ForeignKey) and f.remote_field.model is Usuario
            and f.remote_field.on_delete is models.CASCADE
        }
        self.assertEqual({(app, modelo) for app, modelo, _ in en_cascada} - self.PERSONALES, set(), en_cascada)


class CatalogoYLecturaUsuariosTests(_DosEmpresasMixin, TestCase):
    """#1667: ``GET /api/v1/usuarios/catalogo/`` y el permiso ``LecturaUsuarios``
    (#1040): ``list`` exige ``R-CONFIGURACION``; ``retrieve`` también, salvo el propio
    perfil; ``catalogo`` queda abierto a cualquier autenticado. Los demás casos de
    ``/api/v1/usuarios/`` usan superusuario o admin de empresa, que pasan siempre."""

    URL = "/api/v1/usuarios/"
    CATALOGO = "/api/v1/usuarios/catalogo/"
    CODIGO = "R-CONFIGURACION"

    @classmethod
    def setUpTestData(cls):
        cls._crear_empresas()

        def usuario(nombre, empresa, sucursal, **extra):
            return Usuario.objects.create(
                username=nombre, email=f"{nombre}@{empresa.codigo}.test", empresa=empresa,
                sucursal_default=sucursal, **extra,
            )

        cls.ana = usuario("ana", cls.empresa, cls.sucursal, first_name="Ana", last_name="Pérez")
        cls.sin_nombre = usuario("sin-nombre", cls.empresa, cls.sucursal)
        # ``save()`` deriva ``is_active`` de ``estatus``: bloqueado → inactivo.
        cls.baja = usuario("baja", cls.empresa, cls.sucursal, first_name="Baja", estatus=Usuario.Estatus.BLOQUEADO)
        cls.lector = usuario("lector", cls.empresa, cls.sucursal, first_name="Zoe")
        cls.ajeno = usuario("ajeno", cls.ajena, cls.sucursal_ajena, first_name="Ajeno")
        cls.permiso = Permiso.objects.create(clave=cls.CODIGO, nombre=cls.CODIGO)

    def _api(self, user):
        api = APIClient()
        api.force_authenticate(user=user)
        return api

    def _por_rol(self, user):
        rol = Rol.objects.create(
            empresa=self.empresa, codigo="CONFIG", nombre="Configuración", estatus=Rol.Estatus.ACTIVO,
        )
        rol.permisos.add(self.permiso)
        UsuarioRol.objects.create(usuario=user, rol=rol, empresa=self.empresa)

    def _override(self, user, tipo):
        UsuarioPermiso.objects.create(usuario=user, permiso=self.permiso, tipo=tipo, empresa=self.empresa)

    # --- catalogo ---------------------------------------------------------------

    def test_catalogo_activos_de_la_empresa_activa_solo_id_y_nombre(self):
        """Sin ``R-CONFIGURACION``: ni el inactivo ni el de otra empresa; sin nombre,
        el email."""
        resp = self._api(self.lector).get(self.CATALOGO)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json(), [
            {"id": self.sin_nombre.pk, "nombre_completo": "sin-nombre@acme.test"},
            {"id": self.ana.pk, "nombre_completo": "Ana Pérez"},
            {"id": self.lector.pk, "nombre_completo": "Zoe"},
        ])

    def test_catalogo_sin_autenticar_401(self):
        self.assertEqual(APIClient().get(self.CATALOGO).status_code, 401)

    def test_catalogo_una_consulta_sin_importar_cuantos_usuarios(self):
        api = self._api(self.lector)
        with CaptureQueriesContext(connection) as antes:
            self.assertEqual(len(api.get(self.CATALOGO).json()), 3)
        for i in range(5):
            Usuario.objects.create(
                username=f"extra-{i}", email=f"extra-{i}@acme.test", empresa=self.empresa,
                sucursal_default=self.sucursal,
            )
        with CaptureQueriesContext(connection) as despues:
            self.assertEqual(len(api.get(self.CATALOGO).json()), 8)
        self.assertEqual(len(antes), 1, [q["sql"] for q in antes.captured_queries])
        self.assertEqual(len(despues), len(antes))

    # --- LecturaUsuarios: list --------------------------------------------------

    def test_listado_sin_r_configuracion_403(self):
        resp = self._api(self.lector).get(self.URL)
        self.assertEqual(resp.status_code, 403, resp.content)
        self.assertEqual(resp.json(), {"detail": "No tienes permiso para consultar usuarios."})

    def test_listado_con_r_configuracion_por_rol_o_grant(self):
        for origen in ("rol", "grant"):
            with self.subTest(origen=origen):
                lector = Usuario.objects.create(
                    username=f"lector-{origen}", email=f"lector-{origen}@acme.test", empresa=self.empresa,
                    sucursal_default=self.sucursal,
                )
                if origen == "rol":
                    self._por_rol(lector)
                else:
                    self._override(lector, UsuarioPermiso.TIPO_GRANT)
                resp = self._api(lector).get(self.URL)
                self.assertEqual(resp.status_code, 200, resp.content)
                ids = {u["id"] for u in resp.json()}
                self.assertIn(self.ana.pk, ids)
                self.assertNotIn(self.ajeno.pk, ids)

    def test_un_deny_quita_r_configuracion_del_rol(self):
        self._por_rol(self.lector)
        self.assertEqual(self._api(self.lector).get(self.URL).status_code, 200)
        self._override(self.lector, UsuarioPermiso.TIPO_DENY)
        self.assertEqual(self._api(self.lector).get(self.URL).status_code, 403)

    # --- LecturaUsuarios: retrieve ----------------------------------------------

    def test_detalle_propio_sin_permiso_200(self):
        resp = self._api(self.lector).get(f"{self.URL}{self.lector.pk}/")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["id"], self.lector.pk)

    def test_detalle_de_otro_sin_permiso_403_y_con_permiso_200(self):
        url = f"{self.URL}{self.ana.pk}/"
        resp = self._api(self.lector).get(url)
        self.assertEqual(resp.status_code, 403, resp.content)
        self.assertEqual(resp.json(), {"detail": "No tienes permiso para consultar usuarios."})
        self._override(self.lector, UsuarioPermiso.TIPO_GRANT)
        resp = self._api(self.lector).get(url)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["id"], self.ana.pk)


class UsuarioSelectorTests(_DosEmpresasMixin, TestCase):
    """``GET /api/v1/usuarios/selector/`` (EC-1141): contrato de los ``selector/``
    (EC-886) sobre los usuarios de la empresa activa, abierto como ``catalogo/``, y
    ``es_vendedor`` con cotizaciones y clientes de la empresa activa."""

    URL = "/api/v1/usuarios/selector/"

    @classmethod
    def setUpTestData(cls):
        from nucleo.models import Moneda
        from terceros.models import Cliente
        from ventas.models import Cotizacion

        cls._crear_empresas()

        def usuario(nombre, empresa=None, sucursal=None, **extra):
            empresa = empresa or cls.empresa
            return Usuario.objects.create(
                username=nombre, email=f"{nombre}@{empresa.codigo}.test", empresa=empresa,
                sucursal_default=sucursal or cls.sucursal, **extra,
            )

        cls.ana = usuario("ana", first_name="Ana", last_name="Pérez")
        cls.beto = usuario("beto", first_name="Beto", last_name="Ruiz")
        cls.carla = usuario("carla", first_name="Carla", last_name="Soto")
        cls.dani = usuario("dani", first_name="Dani")
        cls.baja = usuario("baja", first_name="Baja", estatus=Usuario.Estatus.BLOQUEADO)
        cls.ajeno = usuario("ajeno", cls.ajena, cls.sucursal_ajena, first_name="Ajeno")

        moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente A")
        cliente_ajeno = Cliente.objects.create(empresa=cls.ajena, nombre="Cliente B")

        def cotizacion(vendedor, empresa, sucursal, cliente):
            Cotizacion.objects.create(
                empresa=empresa, sucursal=sucursal, cliente=cliente, moneda=moneda, vendedor=vendedor,
            )

        # Ana: dos cotizaciones y un cliente (sale una vez). Beto: sólo un cliente.
        cotizacion(cls.ana, cls.empresa, cls.sucursal, cliente)
        cotizacion(cls.ana, cls.empresa, cls.sucursal, cliente)
        cliente.vendedores.add(cls.ana, cls.beto, cls.ajeno)
        cotizacion(cls.baja, cls.empresa, cls.sucursal, cliente)
        # Dani y Ajeno: relaciones sólo en la otra empresa (no cuentan en la activa).
        cotizacion(cls.dani, cls.ajena, cls.sucursal_ajena, cliente_ajeno)
        cliente_ajeno.vendedores.add(cls.dani)
        cotizacion(cls.ajeno, cls.empresa, cls.sucursal, cliente)

    def _get(self, user, query=""):
        api = APIClient()
        api.force_authenticate(user=user)
        return api.get(f"{self.URL}{query}")

    def _ids(self, resp):
        self.assertEqual(resp.status_code, 200, resp.content)
        return [f["id"] for f in resp.json()["results"]]

    def test_contrato_activos_de_la_empresa_y_fila_ligera(self):
        resp = self._get(self.carla)

        datos = resp.json()
        self.assertEqual(set(datos), {"count", "next", "previous", "results"})
        self.assertEqual(self._ids(resp), [self.ana.pk, self.beto.pk, self.carla.pk, self.dani.pk])
        self.assertEqual(datos["results"][0], {"id": self.ana.pk, "nombre_completo": "Ana Pérez", "activo": True})

    def test_sin_nombre_se_ordena_por_su_etiqueta(self):
        zeta = Usuario.objects.create(
            username="zeta", email="zeta@acme.test", empresa=self.empresa, sucursal_default=self.sucursal,
        )
        resp = self._get(self.carla)

        self.assertEqual(self._ids(resp), [self.ana.pk, self.beto.pk, self.carla.pk, self.dani.pk, zeta.pk])
        self.assertEqual(resp.json()["results"][-1]["nombre_completo"], "zeta@acme.test")

    def test_q_busca_en_nombre_y_apellido_no_en_correo(self):
        casos = {"ana": [self.ana.pk], "ruiz": [self.beto.pk], "carla@acme": [], "acme.test": [], "ana soto": []}
        for q, esperado in casos.items():
            with self.subTest(q=q):
                self.assertEqual(self._ids(self._get(self.carla, f"?q={q}")), esperado)

    def test_paginacion_limit_offset(self):
        datos = self._get(self.carla, "?limit=3").json()
        self.assertEqual(datos["count"], 4)
        self.assertIn("offset=3", datos["next"])
        self.assertEqual(self._ids(self._get(self.carla, "?limit=3&offset=3")), [self.dani.pk])

    def test_es_vendedor_solo_con_cotizacion_o_cliente_de_la_empresa_activa(self):
        self.assertEqual(self._ids(self._get(self.carla, "?es_vendedor=true")), [self.ana.pk, self.beto.pk])
        self.assertEqual(self._ids(self._get(self.carla, "?es_vendedor=true&q=beto")), [self.beto.pk])
        self.assertEqual(len(self._ids(self._get(self.carla, "?es_vendedor=false"))), 4)
        # Desde la otra empresa: Dani es vendedor allá, pero es usuario de ACME.
        self.assertEqual(self._ids(self._get(self.ajeno, "?es_vendedor=true")), [])
        self.assertEqual(self._get(self.carla, "?es_vendedor=quiza").status_code, 400)

    def test_activo_todos_o_false_incluye_inactivos_de_la_empresa(self):
        self.assertEqual(
            self._ids(self._get(self.carla, "?activo=todos")),
            [self.ana.pk, self.baja.pk, self.beto.pk, self.carla.pk, self.dani.pk],
        )
        self.assertEqual(self._ids(self._get(self.carla, "?activo=false")), [self.baja.pk])
        self.assertEqual(
            self._ids(self._get(self.carla, "?activo=todos&es_vendedor=true")),
            [self.ana.pk, self.baja.pk, self.beto.pk],
        )
        self.assertEqual(self._ids(self._get(self.ajeno, "?activo=todos")), [self.ajeno.pk])
        self.assertEqual(self._ids(self._get(self.ajeno, "?activo=false")), [])
        for query in ("?activo=si", f"?activo=x&ids={self.ana.pk}"):
            with self.subTest(query=query):
                self.assertEqual(self._get(self.carla, query).status_code, 400)

    def test_q_usa_solo_las_primeras_10_palabras(self):
        diez = "ana" + " a" * 9
        self.assertEqual(self._ids(self._get(self.carla, f"?q={diez}")), [self.ana.pk])
        self.assertEqual(self._ids(self._get(self.carla, f"?q={diez} zzz")), [self.ana.pk])

        def sql(query):
            self._get(self.carla, query)
            with CaptureQueriesContext(connection) as ctx:
                self._get(self.carla, query)
            return len(ctx), max(len(c["sql"]) for c in ctx.captured_queries)

        self.assertEqual(sql(f"?q={diez}" + " zzz" * 1000), sql(f"?q={diez}"))

    def test_ids_resuelve_inactivos_sin_q_ni_es_vendedor(self):
        resp = self._get(self.carla, f"?ids={self.baja.pk},{self.carla.pk}&q=zzz&es_vendedor=true")

        self.assertEqual(self._ids(resp), [self.baja.pk, self.carla.pk])
        self.assertFalse(resp.json()["results"][0]["activo"])

    def test_aislamiento_por_empresa(self):
        self.assertEqual(self._ids(self._get(self.carla, f"?ids={self.ajeno.pk}")), [])
        self.assertEqual(self._ids(self._get(self.carla, "?q=ajeno")), [])
        self.assertEqual(self._ids(self._get(self.ajeno, f"?ids={self.ana.pk},{self.baja.pk}")), [])
        self.assertEqual(self._ids(self._get(self.ajeno)), [self.ajeno.pk])
        sin_empresa = Usuario.objects.create(username="nadie", email="nadie@x.test")
        self.assertEqual(self._ids(self._get(sin_empresa, f"?ids={self.ana.pk}")), [])
        # Superusuario: también sólo su empresa activa.
        su = Usuario.objects.create(username="su", email="su@x.test", empresa=self.ajena, is_superuser=True)
        self.assertEqual(self._ids(self._get(su, f"?ids={self.ana.pk}")), [])

    def test_sin_sesion_401(self):
        self.assertEqual(APIClient().get(self.URL).status_code, 401)

    def test_consultas_constantes(self):
        def consultas():
            self._get(self.carla, "?es_vendedor=true&limit=500")
            with CaptureQueriesContext(connection) as ctx:
                resp = self._get(self.carla, "?es_vendedor=true&limit=500")
            return len(resp.json()["results"]), len(ctx)

        filas_antes, antes = consultas()
        from terceros.models import Cliente

        cliente = Cliente.objects.create(empresa=self.empresa, nombre="Otro")
        for i in range(8):
            cliente.vendedores.add(Usuario.objects.create(
                username=f"v{i}", email=f"v{i}@acme.test", empresa=self.empresa, sucursal_default=self.sucursal,
            ))
        filas_despues, despues = consultas()
        self.assertEqual((filas_antes, filas_despues), (2, 10))
        self.assertEqual(antes, despues)

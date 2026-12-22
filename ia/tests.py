import json
from unittest.mock import patch

from django.test import TestCase, TransactionTestCase, override_settings

from ia.api.views import AIAssistantAPIView
from ventas.tests import ImportesPedidoFixture

CHAT_URL = "/api/v1/ai/chat/"


class ChatUltimaCompraMixin:
    """Corre la herramienta ``get_last_cliente_compra`` por ``/ai/chat/`` con un modelo
    falso. Va con ``ImportesPedidoFixture`` (que da ``_api``) y ``TestCase``."""

    def _chat(self, usuario):
        """Corre ``/ai/chat/`` con un modelo falso que pide la herramienta y luego
        responde; devuelve la respuesta y lo que se le mandó al modelo."""
        enviados = []
        respuestas = iter([
            {"choices": [{"message": {"role": "assistant", "tool_calls": [{
                "id": "t1", "type": "function",
                "function": {"name": "get_last_cliente_compra", "arguments": "{}"},
            }]}}]},
            {"choices": [{"message": {"role": "assistant", "content": "listo"}}]},
        ])

        def falso(_self, base_url, api_key, model, messages, tools):
            enviados.append(json.loads(json.dumps(messages)))
            return next(respuestas)

        api = self._api(usuario)
        with override_settings(OPENAI_API_KEY="sk-test"), patch.object(AIAssistantAPIView, "_openai_chat", falso):
            resp = api.post(CHAT_URL, {"message": "¿Quién fue mi último cliente?"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        al_modelo = json.loads(next(m for m in enviados[-1] if m.get("role") == "tool")["content"])
        return resp.data["tool_results"][0]["result"], al_modelo


class UltimaCompraImportesPorPerfilTests(ChatUltimaCompraMixin, ImportesPedidoFixture, TestCase):
    """EC-784: la herramienta ``get_last_cliente_compra`` del asistente sigue la regla
    de importes del pedido (contabilidad de ventas O de compras). Sin ella omite
    ``last_purchase.gran_total`` tanto en lo que se manda al modelo (mensaje
    ``tool``) como en ``tool_results``; trae ``puede_ver_importes``."""

    def test_ultima_compra_por_perfil(self):
        for usuario, ve in self.perfiles[:-1]:
            with self.subTest(usuario=usuario.username):
                resultado, al_modelo = self._chat(usuario)
                for datos in (resultado, al_modelo):
                    compra = datos["last_purchase"]
                    # Cada perfil es vendedor de su propio pedido: es su última compra.
                    self.assertEqual(compra["pedido_id"], self.pedidos[usuario.pk].pk)
                    self.assertEqual("gran_total" in compra, ve)
                    self.assertIn("folio", compra)
                    self.assertIs(datos.get("puede_ver_importes"), ve)

    def test_superusuario_ve_el_importe(self):
        resultado, al_modelo = self._chat(self.superusuario)
        for datos in (resultado, al_modelo):
            self.assertIn("gran_total", datos["last_purchase"])
            self.assertIs(datos["puede_ver_importes"], True)

    def test_no_cruza_de_empresa(self):
        """Para cada perfil hay un pedido MÁS NUEVO en la otra empresa del que es
        vendedor (``cotizacion.vendedor``): sin el filtro por empresa sería su
        "última compra". Con el filtro, sigue siendo el pedido de su empresa."""
        for usuario, _ in self.perfiles[:-1]:
            with self.subTest(usuario=usuario.username):
                ajeno = self._pedido(
                    self.otra, self.sucursal_otra, self.cliente_otra, usuario,
                    f"EC784-AJENO-{usuario.pk}", "777.00",
                )
                resultado, al_modelo = self._chat(usuario)
                for datos in (resultado, al_modelo):
                    self.assertEqual(datos["last_purchase"]["pedido_id"], self.pedidos[usuario.pk].pk)
                    self.assertNotEqual(datos["last_purchase"]["pedido_id"], ajeno.pk)


class UltimaCompraVentaRealTests(ChatUltimaCompraMixin, ImportesPedidoFixture, TestCase):
    """EC-830: ``get_last_cliente_compra`` usa la misma regla de compra que
    ``fecha_ultima_compra`` (``ventas.scope.pedidos_venta_real``): un pedido MÁS
    NUEVO que sea MUESTRA, PEDIDO DE ERROR, BORRADOR, POR AUTORIZAR o CANCELADO no
    es la última compra. Alcance de ``ventas.scope.pedidos_visibles``: sólo la empresa
    activa, superusuario incluido (EC-839); el vendedor, sólo lo suyo."""

    def _nuevo(self, empresa, sucursal, cliente, folio, vendedor=None, **campos):
        from ventas.models import Pedido

        pedido = self._pedido(empresa, sucursal, cliente, vendedor or self.admin_empresa, folio, "1.00")
        if campos:
            Pedido.objects.filter(pk=pedido.pk).update(**campos)
        return pedido

    def _ultima(self, usuario=None):
        resultado, al_modelo = self._chat(usuario or self.admin_empresa)
        self.assertEqual(resultado["last_purchase"], al_modelo["last_purchase"])
        return resultado["last_purchase"]

    def test_excluidos_mas_recientes_no_son_la_ultima_compra(self):
        from ventas.models import TIPO_PEDIDO_ERROR, TIPO_PEDIDO_MUESTRA, Pedido

        real = self._nuevo(self.empresa, self.sucursal, self.cliente, "EC830-REAL")
        casos = {
            "MUESTRA": {"tipo_pedido": TIPO_PEDIDO_MUESTRA},
            "PEDIDO DE ERROR": {"tipo_pedido": TIPO_PEDIDO_ERROR},
            "BORRADOR": {"estatus": Pedido.ESTATUS_BORRADOR},
            "POR AUTORIZAR": {"estatus": Pedido.ESTATUS_POR_AUTORIZAR},
            "CANCELADO": {"estatus": Pedido.ESTATUS_CANCELADO},
        }
        for caso, campos in casos.items():
            with self.subTest(caso=caso):
                excluido = self._nuevo(self.empresa, self.sucursal, self.cliente, f"EC830-{caso}", **campos)
                self.assertEqual(self._ultima()["pedido_id"], real.pk)
                excluido.delete()

    def test_en_proceso_si_cuenta(self):
        from ventas.models import Pedido

        en_proceso = self._nuevo(
            self.empresa, self.sucursal, self.cliente, "EC830-EP", estatus=Pedido.ESTATUS_EN_PROCESO,
        )
        self.assertEqual(self._ultima()["pedido_id"], en_proceso.pk)

    def test_superusuario_solo_su_empresa_activa(self):
        """EC-839: antes el superusuario veía la última venta de CUALQUIER empresa."""
        propio = self._nuevo(self.empresa, self.sucursal, self.cliente, "EC839-PROPIO")
        ajeno = self._nuevo(self.otra, self.sucursal_otra, self.cliente_otra, "EC839-AJENO")
        compra = self._ultima(self.superusuario)
        self.assertEqual(compra["pedido_id"], propio.pk)
        self.assertNotEqual(compra["pedido_id"], ajeno.pk)
        # Sin empresa activa no ve nada (se falla cerrado, como ``pedidos_visibles``).
        self.assertIsNone(self._ultima(self.superusuario_sin_empresa))

    def test_vendedor_solo_lo_suyo_y_solo_ventas_reales(self):
        from ventas.models import TIPO_PEDIDO_MUESTRA

        suyo = self.pedidos[self.ventas.pk]
        # Venta real más nueva de OTRO vendedor, del mismo cliente (sin vendedores
        # asignados): el vendedor no la ve.
        self._nuevo(self.empresa, self.sucursal, self.cliente, "EC830-OTRO-VEND")
        # Muestra más nueva del propio vendedor: no es compra.
        self._nuevo(
            self.empresa, self.sucursal, self.cliente, "EC830-MUESTRA-VEND",
            vendedor=self.ventas, tipo_pedido=TIPO_PEDIDO_MUESTRA,
        )
        self.assertEqual(self._ultima(self.ventas)["pedido_id"], suyo.pk)
        # Una venta real suya más nueva sí es su última compra.
        nueva = self._nuevo(self.empresa, self.sucursal, self.cliente, "EC830-NUEVA-VEND", vendedor=self.ventas)
        self.assertEqual(self._ultima(self.ventas)["pedido_id"], nueva.pk)

    def test_venta_real_de_otra_empresa_no_cruza(self):
        ajeno = self._nuevo(self.otra, self.sucursal_otra, self.cliente_otra, "EC830-AJENO")
        compra = self._ultima()
        self.assertNotEqual(compra["pedido_id"], ajeno.pk)
        self.assertEqual(compra["cliente"]["id"], self.cliente.pk)

    def test_solo_excluidos_es_null(self):
        from ventas.models import Pedido

        Pedido.objects.filter(empresa=self.empresa).update(estatus=Pedido.ESTATUS_BORRADOR)
        self.assertIsNone(self._ultima())


def _integracion_google_vencida(username):
    from datetime import timedelta

    from django.utils import timezone

    from ia.models import CloudIntegration
    from usuarios.models import Usuario

    user = Usuario.objects.create(username=username, email=f"{username}@test.local")
    return CloudIntegration.objects.create(
        user=user, provider=CloudIntegration.PROVIDER_GOOGLE_DRIVE, access_token="viejo",
        refresh_token="refresh", token_expires_at=timezone.now() - timedelta(minutes=1),
    )


class GoogleRefreshTokenCandadoTests(TestCase):
    """#1719: el refresh del token de Google bloquea la fila de la integración y relee
    el token ya con el candado: si otra petición lo refrescó, no llama a Google."""

    def setUp(self):
        self.integracion = _integracion_google_vencida("refresh-1719")

    def test_relee_el_token_con_el_candado_y_no_llama_a_google_si_ya_se_refresco(self):
        from datetime import timedelta

        from django.utils import timezone

        from ia.models import CloudIntegration
        from ia.views import _google_drive_refresh_token

        # Otra petición lo refrescó después de que esta leyó la integración.
        vence = timezone.now() + timedelta(hours=1)
        CloudIntegration.objects.filter(pk=self.integracion.pk).update(access_token="nuevo", token_expires_at=vence)
        with patch("ia.views._http_json") as http_json:
            token = _google_drive_refresh_token(self.integracion)
        http_json.assert_not_called()
        self.assertEqual(token, "nuevo")
        self.assertEqual((self.integracion.access_token, self.integracion.token_expires_at), ("nuevo", vence))

    def test_llama_a_google_con_la_fila_bloqueada(self):
        from datetime import timedelta

        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from django.utils import timezone

        from ia.views import _google_drive_refresh_token

        bloqueada = []

        def google(url, **kwargs):
            bloqueada.append(any("FOR UPDATE" in q["sql"] for q in ctx.captured_queries))
            return {"access_token": "nuevo", "expires_in": 3600}

        with CaptureQueriesContext(connection) as ctx, patch("ia.views._http_json", side_effect=google):
            token = _google_drive_refresh_token(self.integracion)
        self.assertEqual((token, bloqueada), ("nuevo", [True]))
        self.integracion.refresh_from_db()
        self.assertEqual(self.integracion.access_token, "nuevo")
        self.assertGreater(self.integracion.token_expires_at, timezone.now() + timedelta(minutes=50))

    def test_token_vigente_no_toca_la_bd_ni_google(self):
        from datetime import timedelta

        from django.utils import timezone

        from ia.views import _google_drive_refresh_token

        self.integracion.access_token = "vigente"
        self.integracion.token_expires_at = timezone.now() + timedelta(hours=1)
        self.integracion.save()
        with self.assertNumQueries(0), patch("ia.views._http_json") as http_json:
            token = _google_drive_refresh_token(self.integracion)
        http_json.assert_not_called()
        self.assertEqual(token, "vigente")


class GoogleRefreshTokenConcurrenciaTests(TransactionTestCase):
    """#1719 con dos conexiones a Postgres (un hilo cada una): dos peticiones leen la
    integración con el token vencido. ``A`` refresca y se detiene dentro de la llamada
    a Google con la fila bloqueada; ``B`` espera el candado, relee el token que dejó
    ``A`` y no llama a Google. Sin el candado, ``B`` también llamaba.

    Todas las esperas tienen tope (``ESPERA``) y ``A`` se suelta siempre en ``finally``."""

    # Como las clases de concurrencia de ``compras`` y ``finanzas``: TransactionTestCase
    # vacía las tablas al terminar; ``serialized_rollback`` repone el contenido inicial
    # para que ``--keepdb`` y las clases siguientes no encuentren la base vacía.
    serialized_rollback = True
    ESPERA = 10
    PAUSA = 0.6

    def setUp(self):
        super().setUp()
        self.integracion_id = _integracion_google_vencida("refresh-1719-hilos").pk

    def _fixture_teardown(self):
        from django.db import connections

        super()._fixture_teardown()
        for alias in self._databases_names(include_mirrors=False):
            contenido = getattr(connections[alias], "_test_serialized_contents", None)
            if contenido:
                connections[alias].creation.deserialize_db_from_string(contenido)

    def _refrescar_en_hilo(self, nombre, resultados):
        import threading

        from django.db import connection

        from ia.models import CloudIntegration
        from ia.views import _google_drive_refresh_token

        def correr():
            try:
                # Cada hilo con la integración que leyó su petición, antes del refresco.
                integracion = CloudIntegration.objects.get(pk=self.integracion_id)
                resultados[nombre] = _google_drive_refresh_token(integracion)
            finally:
                connection.close()

        hilo = threading.Thread(target=correr, name=nombre, daemon=True)
        hilo.start()
        return hilo

    def test_dos_refrescos_a_la_vez_llaman_una_sola_vez_a_google(self):
        import threading
        import time

        from ia.models import CloudIntegration

        dentro, soltar, llamadas, resultados = threading.Event(), threading.Event(), [], {}

        def google(url, **kwargs):
            llamadas.append(threading.current_thread().name)
            dentro.set()
            soltar.wait(self.ESPERA)
            return {"access_token": "nuevo", "expires_in": 3600}

        with patch("ia.views._http_json", side_effect=google):
            a = self._refrescar_en_hilo("A", resultados)
            b = None
            try:
                self.assertTrue(dentro.wait(self.ESPERA), "A no llegó a Google")
                b = self._refrescar_en_hilo("B", resultados)
                time.sleep(self.PAUSA)  # B llega al candado y espera.
                self.assertNotIn("B", resultados)
            finally:
                soltar.set()
                a.join(self.ESPERA)
                if b:
                    b.join(self.ESPERA)

        self.assertEqual(llamadas, ["A"])
        self.assertEqual(resultados, {"A": "nuevo", "B": "nuevo"})
        self.assertEqual(CloudIntegration.objects.get(pk=self.integracion_id).access_token, "nuevo")


class GmailMensajesEnParaleloTests(TestCase):
    """#1658: ``gmail/messages/`` pide los detalles en paralelo (acotado), en el orden
    de la lista de Gmail y con el mismo payload; un detalle que falla deja solo su ``id``."""

    URL = "/api/v1/ai/google/gmail/messages/"

    def setUp(self):
        from rest_framework.test import APIClient

        from ia.models import CloudIntegration
        from usuarios.models import Usuario

        user = Usuario.objects.create(username="gmail-1658", email="gmail-1658@test.local")
        CloudIntegration.objects.create(
            user=user, provider=CloudIntegration.PROVIDER_GOOGLE_DRIVE, access_token="tok",
            metadata={"scope": "https://www.googleapis.com/auth/gmail.readonly"},
        )
        self.api = APIClient()
        self.api.force_authenticate(user=user)

    @staticmethod
    def _gmail(ids, barrera=None, fallan=()):
        import urllib.error

        def http_json(url, **kwargs):
            if "/messages?" in url:
                mensajes = [{"id": i} for i in ids] + [{"threadId": "sin-id"}]
                return {"messages": mensajes, "nextPageToken": "sig", "resultSizeEstimate": 99}
            msg_id = url.split("/messages/")[1].split("?")[0]
            if barrera:
                barrera.wait(timeout=5)
            if msg_id in fallan:
                raise urllib.error.URLError("caído")
            return {"id": msg_id, "threadId": f"t-{msg_id}", "snippet": f"hola {msg_id}", "payload": {"headers": [
                {"name": "Subject", "value": f"Asunto {msg_id}"},
                {"name": "From", "value": f'"Ana {msg_id}" <ana-{msg_id}@x.mx>'},
                {"name": "To", "value": "yo@x.mx"},
                {"name": "Date", "value": "Fri, 4 Dec 2026"},
            ]}}

        return http_json

    def _get(self, http_json):
        with patch("ia.api.views._http_json", side_effect=http_json), \
                patch("ia.api.views._google_drive_refresh_token", return_value="tok"):
            resp = self.api.get(self.URL)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def test_mismo_payload_en_el_orden_de_gmail(self):
        ids = [f"m{i}" for i in range(12)]
        data = self._get(self._gmail(ids, fallan={"m5"}))
        self.assertEqual([m["id"] for m in data["messages"]], ids)
        self.assertEqual(data["messages"][5], {"id": "m5"})
        self.assertEqual(data["messages"][0], {
            "id": "m0", "threadId": "t-m0", "snippet": "hola m0", "subject": "Asunto m0", "from": "Ana m0",
            "from_full": '"Ana m0" <ana-m0@x.mx>', "to": "yo@x.mx", "date": "Fri, 4 Dec 2026",
        })
        self.assertEqual((data["ok"], data["nextPageToken"], data["resultSizeEstimate"]), (True, "sig", 99))

    def test_los_detalles_van_al_mismo_tiempo(self):
        import threading

        # Si fueran uno tras otro, el primero esperaría a los demás hasta el timeout.
        data = self._get(self._gmail(["a", "b", "c"], barrera=threading.Barrier(3)))
        self.assertEqual([m.get("subject") for m in data["messages"]], ["Asunto a", "Asunto b", "Asunto c"])

    def test_sin_mensajes(self):
        data = self._get(self._gmail([]))
        self.assertEqual(data["messages"], [])


class GoogleCalendarEventosErroresTests(TestCase):
    """#1718: ``calendar/events`` valida ``timeMin``/``timeMax`` sin llamar a Google.
    #1717: un error de Google se responde según su código, no siempre 502 «reconectar»."""

    URL = "/api/v1/ai/google/calendar/events/"

    def setUp(self):
        from rest_framework.test import APIClient

        from ia.models import CloudIntegration
        from usuarios.models import Usuario

        user = Usuario.objects.create(username="calendar-1717", email="calendar-1717@test.local")
        CloudIntegration.objects.create(
            user=user, provider=CloudIntegration.PROVIDER_GOOGLE_DRIVE, access_token="tok",
            metadata={"scope": "https://www.googleapis.com/auth/calendar"},
        )
        self.api = APIClient()
        self.api.force_authenticate(user=user)

    def _get(self, params=None, *, google=None, refresh=None):
        """GET con Google simulado: ``google`` y ``refresh`` son la excepción que lanzan la
        consulta de eventos y el refresh del token. Devuelve la respuesta y los dos mocks."""
        from unittest.mock import MagicMock

        http_json = MagicMock(side_effect=google, return_value={"items": [], "nextPageToken": None})
        refrescar = MagicMock(side_effect=refresh, return_value="tok")
        with patch("ia.api.views._http_json", http_json), \
                patch("ia.api.views._google_drive_refresh_token", refrescar):
            resp = self.api.get(self.URL, params or {})
        return resp, http_json, refrescar

    @staticmethod
    def _http_error(codigo):
        import urllib.error

        return urllib.error.HTTPError("https://www.googleapis.com/", codigo, "error", None, None)

    @staticmethod
    def _consulta_a_google(http_json):
        import urllib.parse

        url = http_json.call_args.args[0]
        return {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).items()}

    def _assert_400_de_parametro(self, params, campo):
        resp, http_json, refrescar = self._get(params)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(list(resp.json()), [campo])
        self.assertIsInstance(resp.json()[campo], list)
        http_json.assert_not_called()
        refrescar.assert_not_called()

    def test_fecha_invalida_o_sin_zona_responde_400_sin_llamar_a_google(self):
        casos = [
            ({"timeMin": "mañana"}, "timeMin"),
            ({"timeMin": "2026-12-08"}, "timeMin"),  # sin hora ni zona
            ({"timeMin": "2026-12-08T10:00:00"}, "timeMin"),  # sin zona
            ({"timeMin": "2026-13-01T10:00:00Z"}, "timeMin"),  # mes 13
            ({"timeMax": "2027-01-01T10:00:00"}, "timeMax"),
            ({"timeMin": "2026-12-08T10:00:00Z", "timeMax": "pasado"}, "timeMax"),
        ]
        for params, campo in casos:
            with self.subTest(params=params):
                self._assert_400_de_parametro(params, campo)

    def test_rango_vacio_o_al_reves_responde_400_sin_llamar_a_google(self):
        casos = [
            ({"timeMin": "2027-01-01T00:00:00Z", "timeMax": "2027-01-01T00:00:00Z"}, "timeMin"),
            ({"timeMin": "2027-01-02T00:00:00Z", "timeMax": "2027-01-01T00:00:00Z"}, "timeMin"),
            # El mismo instante en otra zona también es un rango vacío.
            ({"timeMin": "2027-01-01T00:00:00-06:00", "timeMax": "2027-01-01T06:00:00Z"}, "timeMin"),
            # Sin ``timeMin`` la consulta empieza ahora.
            ({"timeMax": "2020-01-01T00:00:00Z"}, "timeMax"),
        ]
        for params, campo in casos:
            with self.subTest(params=params):
                self._assert_400_de_parametro(params, campo)

    def test_formatos_del_front_van_a_google_con_su_zona(self):
        # ``toISOString()`` (UTC con milisegundos) y la hora de México con offset.
        resp, http_json, _ = self._get({
            "timeMin": "2026-12-01T06:00:00.000Z", "timeMax": "2027-01-04T00:00:00-06:00", "maxResults": "250",
        })
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json(), {"ok": True, "events": [], "nextPageToken": None})
        consulta = self._consulta_a_google(http_json)
        self.assertEqual(consulta["timeMin"], "2026-12-01T06:00:00+00:00")
        self.assertEqual(consulta["timeMax"], "2027-01-04T00:00:00-06:00")
        self.assertEqual(consulta["maxResults"], "250")

    def test_sin_time_min_empieza_ahora(self):
        from django.utils import timezone
        from django.utils.dateparse import parse_datetime

        antes = timezone.now()
        resp, http_json, _ = self._get()
        self.assertEqual(resp.status_code, 200, resp.content)
        consulta = self._consulta_a_google(http_json)
        self.assertNotIn("timeMax", consulta)
        self.assertGreaterEqual(parse_datetime(consulta["timeMin"]), antes)

    def test_400_de_google_es_error_de_la_consulta(self):
        resp, _, _ = self._get({"pageToken": "vencido"}, google=self._http_error(400))
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIs(resp.json()["ok"], False)
        self.assertNotIn("reconnect_required", resp.json())

    def test_401_y_403_de_google_piden_reconectar(self):
        for codigo in (401, 403):
            with self.subTest(codigo=codigo):
                resp, _, _ = self._get(google=self._http_error(codigo))
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIs(resp.json()["reconnect_required"], True)

    def test_caida_de_google_o_sin_red_es_502_sin_pedir_reconectar(self):
        import urllib.error

        for error in (self._http_error(500), self._http_error(503), self._http_error(429),
                      urllib.error.URLError("caído")):
            with self.subTest(error=error):
                resp, _, _ = self._get(google=error)
                self.assertEqual(resp.status_code, 502, resp.content)
                self.assertNotIn("reconnect_required", resp.json())
                self.assertNotIn("reconect", resp.json()["error"].lower())

    def test_refresh_token_revocado_pide_reconectar(self):
        # ``invalid_grant`` (400) del endpoint de tokens: antes un 500 sin manejar.
        resp, http_json, _ = self._get(refresh=self._http_error(400))
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIs(resp.json()["reconnect_required"], True)
        http_json.assert_not_called()

    def test_refresh_sin_respuesta_es_502(self):
        import urllib.error

        for error in (self._http_error(503), urllib.error.URLError("caído"), TimeoutError("lento")):
            with self.subTest(error=error):
                resp, http_json, _ = self._get(refresh=error)
                self.assertEqual(resp.status_code, 502, resp.content)
                self.assertNotIn("reconnect_required", resp.json())
                http_json.assert_not_called()


class GmailErroresDeGoogleTests(TestCase):
    """#1790: los tres endpoints de Gmail responden el error de Google como
    ``calendar/events`` (#1717): refresh con ``invalid_grant`` y 401/403 de Gmail →
    400 ``reconnect_required``; 400 de Gmail → 400 sin él; caída, 429, sin red o sin
    respuesta a tiempo (también en el refresh) → 502 sin él. Antes, cualquier
    ``HTTPError`` de Gmail era 502 y un refresh fallido, 500."""

    LISTA = "/api/v1/ai/google/gmail/messages/"
    DETALLE = "/api/v1/ai/google/gmail/messages/m1/"
    ENVIO = "/api/v1/ai/google/gmail/send/"
    RUTAS = (LISTA, DETALLE, ENVIO)
    CORREO = {"to": "ana@x.mx", "subject": "Hola", "body": "Texto"}

    def setUp(self):
        from rest_framework.test import APIClient

        from ia.models import CloudIntegration
        from usuarios.models import Usuario

        user = Usuario.objects.create(username="gmail-1790", email="gmail-1790@test.local")
        CloudIntegration.objects.create(
            user=user, provider=CloudIntegration.PROVIDER_GOOGLE_DRIVE, access_token="tok",
            account_email="yo@x.mx",
            metadata={"scope": "https://www.googleapis.com/auth/gmail.modify"},
        )
        self.api = APIClient()
        self.api.force_authenticate(user=user)

    def _llamar(self, ruta, *, google=None, refresh=None, datos=None):
        """``ruta`` con Google simulado: ``google`` y ``refresh`` son la excepción que
        lanzan la llamada a Gmail y el refresh del token."""
        from unittest.mock import MagicMock

        http_json = MagicMock(side_effect=google, return_value={"messages": [], "id": "m1", "payload": {}})
        refrescar = MagicMock(side_effect=refresh, return_value="tok")
        with patch("ia.api.views._http_json", http_json), \
                patch("ia.api.views._google_drive_refresh_token", refrescar):
            if ruta == self.ENVIO:
                resp = self.api.post(ruta, datos if datos is not None else self.CORREO, format="json")
            else:
                resp = self.api.get(ruta)
        return resp, http_json, refrescar

    @staticmethod
    def _http_error(codigo):
        import urllib.error

        return urllib.error.HTTPError("https://gmail.googleapis.com/", codigo, "error", None, None)

    def test_sin_errores_responden_como_antes(self):
        esperado = {self.LISTA: 200, self.DETALLE: 200, self.ENVIO: 201}
        for ruta in self.RUTAS:
            with self.subTest(ruta=ruta):
                resp, _, _ = self._llamar(ruta)
                self.assertEqual(resp.status_code, esperado[ruta], resp.content)
                self.assertIs(resp.json()["ok"], True)

    def test_401_y_403_de_gmail_piden_reconectar(self):
        for ruta in self.RUTAS:
            with self.subTest(ruta=ruta):
                for codigo in (401, 403):
                    resp, _, _ = self._llamar(ruta, google=self._http_error(codigo))
                    self.assertEqual(resp.status_code, 400, (codigo, resp.content))
                    self.assertIs(resp.json()["reconnect_required"], True)
                    self.assertIs(resp.json()["ok"], False)

    def test_400_de_gmail_es_error_de_la_peticion(self):
        for ruta in self.RUTAS:
            with self.subTest(ruta=ruta):
                resp, _, _ = self._llamar(ruta, google=self._http_error(400))
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIs(resp.json()["ok"], False)
                self.assertNotIn("reconnect_required", resp.json())

    def test_caida_de_gmail_o_sin_red_es_502_sin_pedir_reconectar(self):
        import urllib.error

        for ruta in self.RUTAS:
            with self.subTest(ruta=ruta):
                for error in (self._http_error(500), self._http_error(503), self._http_error(429),
                              urllib.error.URLError("caído")):
                    resp, _, _ = self._llamar(ruta, google=error)
                    self.assertEqual(resp.status_code, 502, (error, resp.content))
                    self.assertNotIn("reconnect_required", resp.json())
                    self.assertNotIn("reconect", resp.json()["error"].lower())

    def test_refresh_token_revocado_pide_reconectar(self):
        # ``invalid_grant`` (400) del endpoint de tokens: antes un 500 sin manejar.
        for ruta in self.RUTAS:
            with self.subTest(ruta=ruta):
                resp, http_json, _ = self._llamar(ruta, refresh=self._http_error(400))
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIs(resp.json()["reconnect_required"], True)
                http_json.assert_not_called()

    def test_refresh_sin_respuesta_es_502(self):
        import urllib.error

        for ruta in self.RUTAS:
            with self.subTest(ruta=ruta):
                for error in (self._http_error(503), urllib.error.URLError("caído"), TimeoutError("lento")):
                    resp, http_json, _ = self._llamar(ruta, refresh=error)
                    self.assertEqual(resp.status_code, 502, (error, resp.content))
                    self.assertNotIn("reconnect_required", resp.json())
                    http_json.assert_not_called()

    def test_envio_valida_antes_de_refrescar_el_token(self):
        # Como ``calendar/events``: una petición incompleta no toca el token.
        for datos in ({"to": "", "body": "x"}, {"to": "ana@x.mx", "body": ""},
                      {**self.CORREO, "attachments": "no-lista"}):
            with self.subTest(datos=datos):
                resp, http_json, refrescar = self._llamar(self.ENVIO, datos=datos, refresh=self._http_error(400))
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertNotIn("reconnect_required", resp.json())
                refrescar.assert_not_called()
                http_json.assert_not_called()


class GmailEnvioDeDocumento1901Tests(TestCase):
    """#1901: ``gmail/send/`` con ``documento_tipo`` y ``documento_id`` exige los códigos con
    que el front ofrece «Enviar correo» de ese documento (403) y que el documento esté en el
    alcance del detalle de su módulo (404, igual que uno inexistente). Todo antes de refrescar
    el token o llamar a Gmail. Sin documento sigue la redacción libre, sin códigos."""

    ENVIO = "/api/v1/ai/google/gmail/send/"
    CORREO = {"to": "ana@x.mx", "subject": "Documento", "body": "Adjunto."}

    @classmethod
    def setUpTestData(cls):
        from django.utils import timezone

        from compras.models import OrdenCompra
        from finanzas.models import Factura
        from nucleo.models import Empresa, Moneda, Sucursal
        from terceros.models import Cliente
        from usuarios.models import Usuario
        from ventas.models import Cotizacion

        cls.empresa = Empresa.objects.create(codigo="ia-1901", razon_social="IA 1901")
        otra = Empresa.objects.create(codigo="ia-1901-otra", razon_social="Otra IA 1901")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="S1901", nombre="Matriz 1901")
        sucursal_norte = Sucursal.objects.create(empresa=cls.empresa, codigo="S1901N", nombre="Norte 1901")
        sucursal_otra = Sucursal.objects.create(empresa=otra, codigo="S1901O", nombre="Otra 1901")
        cls.moneda = Moneda.objects.create(codigo_iso="X19", nombre="Moneda 1901")
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente 1901")
        cliente_otra = Cliente.objects.create(empresa=otra, nombre="Cliente otra 1901")
        comprador = Usuario.objects.create(
            username="comprador@ia-1901.test", email="comprador@ia-1901.test", empresa=cls.empresa,
        )

        def factura(empresa, sucursal, cliente, folio):
            return Factura.objects.create(
                empresa=empresa, sucursal=sucursal, cliente=cliente, moneda=cls.moneda, folio=folio,
            )

        def orden_compra(empresa, sucursal, **campos):
            return OrdenCompra.objects.create(
                empresa=empresa, sucursal=sucursal, moneda=cls.moneda, usuario=comprador,
                fecha_oc=timezone.localdate(), estatus=OrdenCompra.EstatusOrdenCompra.AUTORIZADA, **campos,
            )

        cls.factura = factura(cls.empresa, cls.sucursal, cls.cliente, "FAC-1901")
        cls.factura_norte = factura(cls.empresa, sucursal_norte, cls.cliente, "FAC-1901N")
        cls.factura_otra = factura(otra, sucursal_otra, cliente_otra, "FAC-1901O")
        cls.oc = orden_compra(cls.empresa, cls.sucursal)
        cls.oc_eliminada = orden_compra(cls.empresa, cls.sucursal, activo=False)
        cls.oc_otra = orden_compra(otra, sucursal_otra)
        # De la empresa pero de otro vendedor, y de otra empresa.
        cls.cotizacion_ajena = Cotizacion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, cliente=cls.cliente, moneda=cls.moneda, vendedor=comprador,
        )
        cls.cotizacion_otra = Cotizacion.objects.create(
            empresa=otra, sucursal=sucursal_otra, cliente=cliente_otra, moneda=cls.moneda,
        )

    def _usuario(self, *claves, google=True, **campos):
        """Usuario de la empresa (sucursal Matriz) con ``claves`` concedidas y Google conectado."""
        from ia.models import CloudIntegration
        from seguridad.models import Permiso, UsuarioPermiso
        from usuarios.models import Usuario

        n = Usuario.objects.count()
        campos.setdefault("empresa", self.empresa)
        user = Usuario.objects.create(
            username=f"u{n}@ia-1901.test", email=f"u{n}@ia-1901.test", sucursal_default=self.sucursal, **campos,
        )
        for clave in claves:
            permiso, _ = Permiso.objects.get_or_create(clave=clave, defaults={"nombre": clave})
            UsuarioPermiso.objects.create(usuario=user, permiso=permiso, tipo=UsuarioPermiso.TIPO_GRANT, empresa=self.empresa)
        if google:
            CloudIntegration.objects.create(
                user=user, provider=CloudIntegration.PROVIDER_GOOGLE_DRIVE, access_token="tok",
                account_email="yo@x.mx", metadata={"scope": "https://www.googleapis.com/auth/gmail.modify"},
            )
        return user

    def _cotizacion(self, vendedor):
        from ventas.models import Cotizacion

        return Cotizacion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente, moneda=self.moneda, vendedor=vendedor,
        )

    def _enviar(self, user, **documento):
        """POST con Google simulado. Si responde error, nada salió a Google: ni el refresh
        del token ni el envío."""
        from unittest.mock import MagicMock

        from rest_framework.test import APIClient

        api = APIClient()
        api.force_authenticate(user)
        http_json = MagicMock(return_value={"id": "m1", "threadId": "t1"})
        refrescar = MagicMock(return_value="tok")
        with patch("ia.api.views._http_json", http_json), \
                patch("ia.api.views._google_drive_refresh_token", refrescar):
            resp = api.post(self.ENVIO, {**self.CORREO, **documento}, format="json")
        if resp.status_code >= 400:
            refrescar.assert_not_called()
            http_json.assert_not_called()
        else:
            http_json.assert_called_once()
        return resp

    def test_sin_documento_es_la_redaccion_libre_sin_codigos(self):
        user = self._usuario()
        for documento in ({}, {"documento_tipo": None, "documento_id": None}):
            with self.subTest(documento=documento):
                resp = self._enviar(user, **documento)
                self.assertEqual(resp.status_code, 201, resp.content)
                self.assertIs(resp.json()["ok"], True)

    def test_documento_incompleto_o_invalido_es_400_en_su_campo(self):
        # Antes que el permiso: el usuario no tiene ningún código.
        user = self._usuario()
        for documento, campo in (
            ({"documento_tipo": "factura"}, "documento_id"),
            ({"documento_tipo": "factura", "documento_id": None}, "documento_id"),
            ({"documento_id": self.factura.pk}, "documento_tipo"),
            ({"documento_tipo": None, "documento_id": self.factura.pk}, "documento_tipo"),
            ({"documento_tipo": "pedido", "documento_id": self.factura.pk}, "documento_tipo"),
            ({"documento_tipo": "", "documento_id": self.factura.pk}, "documento_tipo"),
            ({"documento_tipo": "factura", "documento_id": "abc"}, "documento_id"),
            ({"documento_tipo": "factura", "documento_id": 0}, "documento_id"),
            ({"documento_tipo": "factura", "documento_id": True}, "documento_id"),
            ({"documento_tipo": "factura", "documento_id": 2**63}, "documento_id"),
        ):
            with self.subTest(documento=documento):
                resp = self._enviar(user, **documento)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(list(resp.json()), [campo])
                self.assertIsInstance(resp.json()[campo], list)
        resp = self._enviar(user, documento_tipo="factura")
        self.assertEqual(resp.json(), {"documento_id": ["Requerido cuando se envía `documento_tipo`."]})
        resp = self._enviar(user, documento_tipo="pedido", documento_id=1)
        self.assertEqual(resp.json(), {"documento_tipo": [
            "Tipo de documento inválido: \"pedido\". Valores permitidos: factura, cotizacion, orden_compra."
        ]})

    def test_factura_exige_leer_facturacion_y_e_fin_facturas(self):
        # ``canSendInvoiceEmail`` del front: lectura de Facturación Y ``E-FIN-FACTURAS``.
        documento = {"documento_tipo": "factura", "documento_id": self.factura.pk}
        for claves, esperado in (
            ((), 403),
            (("E-FIN-FACTURAS",), 403),
            (("R-CONTABILIDAD-FACTURACION",), 403),
            (("R-CONTABILIDAD",), 403),
            (("R-CONTABILIDAD-FACTURACION", "E-FIN-FACTURAS"), 201),
            (("R-CONTABILIDAD", "E-FIN-FACTURAS"), 201),
        ):
            with self.subTest(claves=claves):
                resp = self._enviar(self._usuario(*claves), **documento)
                self.assertEqual(resp.status_code, esperado, resp.content)
        resp = self._enviar(self._usuario("E-FIN-FACTURAS"), **documento)
        self.assertEqual(resp.json(), {
            "detail": "No tienes permiso para esta acción (R-CONTABILIDAD-FACTURACION o R-CONTABILIDAD).",
        })
        resp = self._enviar(self._usuario("R-CONTABILIDAD-FACTURACION"), **documento)
        self.assertEqual(resp.json(), {"detail": "No tienes permiso para esta acción (E-FIN-FACTURAS)."})

    def test_cotizacion_exige_un_codigo_de_lectura_de_cotizaciones(self):
        from nucleo.permisos import CODIGOS_COTIZACIONES

        sin_codigo = self._usuario("R-CRM-PEDIDOS")
        resp = self._enviar(sin_codigo, documento_tipo="cotizacion", documento_id=self._cotizacion(sin_codigo).pk)
        self.assertEqual(resp.status_code, 403, resp.content)
        self.assertIn("R-CRM-COTIZACIONES", resp.json()["detail"])
        for clave in CODIGOS_COTIZACIONES:
            with self.subTest(clave=clave):
                user = self._usuario(clave)
                resp = self._enviar(user, documento_tipo="cotizacion", documento_id=self._cotizacion(user).pk)
                self.assertEqual(resp.status_code, 201, resp.content)

    def test_orden_compra_exige_r_compras_oc(self):
        documento = {"documento_tipo": "orden_compra", "documento_id": self.oc.pk}
        resp = self._enviar(self._usuario("R-COMPRAS", "E-COMPRAS-OC"), **documento)
        self.assertEqual(resp.status_code, 403, resp.content)
        self.assertEqual(resp.json(), {"detail": "No tienes permiso para esta acción (R-COMPRAS-OC)."})
        resp = self._enviar(self._usuario("R-COMPRAS-OC"), **documento)
        self.assertEqual(resp.status_code, 201, resp.content)

    def test_superusuario_y_admin_de_empresa_pasan_sin_codigos(self):
        for campos in ({"is_superuser": True}, {"is_admin_empresa": True}):
            user = self._usuario(**campos)
            for tipo, documento_id in (
                ("factura", self.factura.pk),
                ("cotizacion", self.cotizacion_ajena.pk),  # ven toda la empresa
                ("orden_compra", self.oc.pk),
            ):
                with self.subTest(campos=campos, tipo=tipo):
                    resp = self._enviar(user, documento_tipo=tipo, documento_id=documento_id)
                    self.assertEqual(resp.status_code, 201, resp.content)

    def test_fuera_del_alcance_es_404_como_uno_inexistente(self):
        conta = self._usuario("R-CONTABILIDAD", "E-FIN-FACTURAS")
        ventas = self._usuario("R-CRM-COTIZACIONES")
        compras = self._usuario("R-COMPRAS-OC")
        superusuario = self._usuario(is_superuser=True)
        sin_empresa = self._usuario(is_superuser=True, empresa=None)
        casos = (
            (conta, "factura", self.factura_otra.pk, "Factura no encontrada."),
            (conta, "factura", self.factura_norte.pk, "Factura no encontrada."),  # sucursal que no tiene
            (superusuario, "factura", self.factura_otra.pk, "Factura no encontrada."),
            (sin_empresa, "factura", self.factura.pk, "Factura no encontrada."),
            (ventas, "cotizacion", self.cotizacion_ajena.pk, "Cotización no encontrada."),  # otro vendedor
            (ventas, "cotizacion", self.cotizacion_otra.pk, "Cotización no encontrada."),
            (superusuario, "cotizacion", self.cotizacion_otra.pk, "Cotización no encontrada."),
            (compras, "orden_compra", self.oc_otra.pk, "Orden de compra no encontrada."),
            (compras, "orden_compra", self.oc_eliminada.pk, "Orden de compra no encontrada."),
            (superusuario, "orden_compra", self.oc_otra.pk, "Orden de compra no encontrada."),
        )
        for user, tipo, documento_id, mensaje in casos:
            with self.subTest(user=user.username, tipo=tipo, documento_id=documento_id):
                resp = self._enviar(user, documento_tipo=tipo, documento_id=documento_id)
                self.assertEqual(resp.status_code, 404, resp.content)
                self.assertEqual(resp.json(), {"detail": mensaje})
                # Inexistente: la misma respuesta, no revela cuál existe.
                inexistente = self._enviar(user, documento_tipo=tipo, documento_id=documento_id + 10**6)
                self.assertEqual((inexistente.status_code, inexistente.json()), (404, resp.json()))
        # El admin de empresa ve todas las sucursales.
        admin = self._usuario(is_admin_empresa=True)
        resp = self._enviar(admin, documento_tipo="factura", documento_id=self.factura_norte.pk)
        self.assertEqual(resp.status_code, 201, resp.content)

    def test_el_permiso_va_antes_que_el_alcance(self):
        # Sin el código, un documento ajeno responde 403 como uno propio: no se averigua si existe.
        user = self._usuario("R-CRM-COTIZACIONES")
        for documento_id in (self.factura_otra.pk, self.factura.pk, 10**9):
            with self.subTest(documento_id=documento_id):
                resp = self._enviar(user, documento_tipo="factura", documento_id=documento_id)
                self.assertEqual(resp.status_code, 403, resp.content)

    def test_con_documento_sigue_pidiendo_google_conectado(self):
        user = self._usuario("R-COMPRAS-OC", google=False)
        resp = self._enviar(user, documento_tipo="orden_compra", documento_id=self.oc.pk)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIs(resp.json()["reconnect_required"], True)

    def test_el_documento_va_antes_que_la_cuenta_de_google(self):
        # Sin Google conectado el documento responde primero: 403 sin el código de envío y 404
        # fuera del alcance, no el 400 de ``reconnect_required`` que recibe sin documento.
        sin_codigo = self._usuario("R-CONTABILIDAD-FACTURACION", google=False)
        con_codigos = self._usuario("R-CONTABILIDAD-FACTURACION", "E-FIN-FACTURAS", google=False)
        for user, documento_id, esperado in (
            (sin_codigo, self.factura.pk, (403, {"detail": "No tienes permiso para esta acción (E-FIN-FACTURAS)."})),
            (con_codigos, self.factura_otra.pk, (404, {"detail": "Factura no encontrada."})),  # otra empresa
        ):
            with self.subTest(user=user.username, documento_id=documento_id):
                self.assertIs(self._enviar(user).json()["reconnect_required"], True)
                resp = self._enviar(user, documento_tipo="factura", documento_id=documento_id)
                self.assertEqual((resp.status_code, resp.json()), esperado)


class GoogleReconexionEnStatusTests(TestCase):
    """#1796: cuando Google rechaza el acceso (``invalid_grant`` al refrescar o 401/403
    de Calendar o Gmail), ``oauth/status`` lo dice con ``reconnect_required: true`` hasta
    que el callback de OAuth reconecta. ``connected`` y los demás campos no cambian; un
    5xx, 429 o sin red no marcan nada."""

    STATUS = "/api/v1/ai/google/oauth/status/"
    CALENDARIO = "/api/v1/ai/google/calendar/events/"
    GMAIL = "/api/v1/ai/google/gmail/messages/"

    def setUp(self):
        from rest_framework.test import APIClient

        from ia.models import CloudIntegration
        from usuarios.models import Usuario

        self.user = Usuario.objects.create(username="google-1796", email="google-1796@test.local")
        self.integracion = CloudIntegration.objects.create(
            user=self.user, provider=CloudIntegration.PROVIDER_GOOGLE_DRIVE, access_token="tok",
            refresh_token="ref", account_email="yo@x.mx",
            metadata={"scope": "https://www.googleapis.com/auth/calendar https://www.googleapis.com/auth/gmail.modify"},
        )
        self.api = APIClient()
        self.api.force_authenticate(user=self.user)

    @staticmethod
    def _http_error(codigo):
        import urllib.error

        return urllib.error.HTTPError("https://www.googleapis.com/", codigo, "error", None, None)

    def _llamar(self, ruta, *, google=None, refresh=None):
        from unittest.mock import MagicMock

        http_json = MagicMock(side_effect=google, return_value={"items": [], "messages": []})
        refrescar = MagicMock(side_effect=refresh, return_value="tok")
        with patch("ia.api.views._http_json", http_json), \
                patch("ia.api.views._google_drive_refresh_token", refrescar):
            return self.api.get(ruta)

    def _status(self):
        resp = self.api.get(self.STATUS)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def _desmarcar(self):
        self.integracion.refresh_from_db()
        self.integracion.metadata.pop("reconnect_required", None)
        self.integracion.save()

    def test_sin_rechazo_es_false_y_los_demas_campos_no_cambian(self):
        data = self._status()
        self.assertIs(data["reconnect_required"], False)
        self.assertIs(data["connected"], True)
        self.assertEqual(data["account_email"], "yo@x.mx")
        self.integracion.delete()
        self.assertEqual(self._status(), {
            "ok": True, "connected": False, "provider": "google_drive", "reconnect_required": False,
        })

    def test_rechazos_de_google_marcan_la_integracion(self):
        casos = [
            (self.CALENDARIO, {"refresh": self._http_error(400)}),  # invalid_grant
            (self.CALENDARIO, {"google": self._http_error(401)}),
            (self.CALENDARIO, {"google": self._http_error(403)}),
            (self.GMAIL, {"refresh": self._http_error(400)}),
            (self.GMAIL, {"google": self._http_error(401)}),
            (self.GMAIL, {"google": self._http_error(403)}),
        ]
        for ruta, error in casos:
            with self.subTest(ruta=ruta, error=error):
                self._desmarcar()
                resp = self._llamar(ruta, **error)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIs(resp.json()["reconnect_required"], True)
                data = self._status()
                self.assertIs(data["reconnect_required"], True)
                self.assertIs(data["connected"], True)  # sin cambio
                # La marca no borra lo demás de ``metadata``.
                self.integracion.refresh_from_db()
                self.assertIn("calendar", self.integracion.metadata["scope"])

    def test_caida_sin_red_o_parametro_invalido_no_marcan(self):
        import urllib.error

        casos = [
            {"google": self._http_error(500)}, {"google": self._http_error(429)},
            {"google": urllib.error.URLError("caído")}, {"google": self._http_error(400)},
            {"refresh": self._http_error(503)}, {"refresh": urllib.error.URLError("caído")},
            {"refresh": TimeoutError("lento")},
        ]
        for ruta in (self.CALENDARIO, self.GMAIL):
            for error in casos:
                with self.subTest(ruta=ruta, error=error):
                    self._llamar(ruta, **error)
                    self.assertIs(self._status()["reconnect_required"], False)

    def test_reconectar_con_exito_quita_la_marca(self):
        from unittest.mock import MagicMock

        from django.core import signing

        from ia.api.views import IA_GOOGLE_OAUTH_STATE_SALT

        self._llamar(self.CALENDARIO, refresh=self._http_error(400))
        self.assertIs(self._status()["reconnect_required"], True)

        state = signing.dumps({"uid": self.user.pk, "next": ""}, salt=IA_GOOGLE_OAUTH_STATE_SALT)
        google = MagicMock(side_effect=[
            {"access_token": "nuevo", "refresh_token": "ref2", "expires_in": 3600,
             "scope": "https://www.googleapis.com/auth/calendar", "token_type": "Bearer"},
            {"email": "yo@x.mx"},
        ])
        with patch("ia.api.views._http_json", google):
            resp = self.client.get("/api/v1/ai/google/oauth/callback/", {"code": "abc", "state": state}, secure=True)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["ok"], "1")
        data = self._status()
        self.assertIs(data["reconnect_required"], False)
        self.integracion.refresh_from_db()
        self.assertEqual(self.integracion.access_token, "nuevo")
        self.assertNotIn("reconnect_required", self.integracion.metadata)


@override_settings(FACTURAMA_EMPRESA_CODIGO="")  # nada sale a Facturama
class CreateClienteExigeCodigo1896Tests(TestCase):
    """#1896: la herramienta ``create_cliente`` del asistente exige ``C-CRM-CLIENTES``, como
    ``POST /terceros/clientes/``; superusuario y admin de empresa pasan."""

    def setUp(self):
        from nucleo.models import Empresa

        self.empresa = Empresa.objects.create(codigo="ia-1896", razon_social="IA 1896")
        self._n = 0

    def _usuario(self, *claves, **campos):
        from seguridad.models import Permiso, UsuarioPermiso
        from usuarios.models import Usuario

        self._n += 1
        user = Usuario.objects.create(
            username=f"u{self._n}@ia-1896.test", email=f"u{self._n}@ia-1896.test", empresa=self.empresa, **campos,
        )
        for clave in claves:
            permiso, _ = Permiso.objects.get_or_create(clave=clave, defaults={"nombre": clave})
            UsuarioPermiso.objects.create(usuario=user, permiso=permiso, tipo=UsuarioPermiso.TIPO_GRANT, empresa=self.empresa)
        return user

    def _crear(self, user, nombre):
        from rest_framework.test import APIClient

        respuestas = iter([
            {"choices": [{"message": {"role": "assistant", "tool_calls": [{
                "id": "t1", "type": "function",
                "function": {"name": "create_cliente", "arguments": json.dumps({"nombre": nombre})},
            }]}}]},
            {"choices": [{"message": {"role": "assistant", "content": "listo"}}]},
        ])

        def falso(_self, base_url, api_key, model, messages, tools):
            return next(respuestas)

        api = APIClient()
        api.force_authenticate(user)
        with override_settings(OPENAI_API_KEY="sk-test"), patch.object(AIAssistantAPIView, "_openai_chat", falso):
            resp = api.post(CHAT_URL, {"message": "Da de alta al cliente"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.data["tool_results"][0]["result"]

    def test_sin_el_codigo_no_crea(self):
        from terceros.models import Cliente

        resultado = self._crear(self._usuario("R-CRM-CLIENTES", "E-CRM-CLIENTES"), "Sin código")
        self.assertFalse(resultado["ok"])
        self.assertIn("C-CRM-CLIENTES", resultado["error"])
        self.assertFalse(Cliente.objects.filter(nombre="Sin código").exists())

    def test_con_el_codigo_superusuario_o_admin_crea(self):
        from terceros.models import Cliente

        for nombre, user in (
            ("con código", self._usuario("C-CRM-CLIENTES")),
            ("superusuario", self._usuario(is_superuser=True)),
            ("admin de empresa", self._usuario(is_admin_empresa=True)),
        ):
            with self.subTest(user=nombre):
                resultado = self._crear(user, f"Cliente {nombre}")
                self.assertTrue(resultado["ok"], resultado)
                self.assertTrue(Cliente.objects.filter(nombre=f"Cliente {nombre}", empresa=self.empresa).exists())

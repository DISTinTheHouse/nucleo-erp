"""Pruebas de ``hr``.

No correr con ``manage.py test``: crearía la BD de test en el Supabase de
producción, y el proyecto ya no usa SQLite. Los cambios se verifican contra
producción en solo lectura o dentro de una transacción con rollback (ver
``CLAUDE.md``, sección Pruebas); estos casos documentan el comportamiento esperado.
"""

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from drf_spectacular.generators import SchemaGenerator
from rest_framework.serializers import ModelSerializer
from rest_framework.test import APIClient

from hr.api.serializers import (
    AsistenciaSerializer, ContratoSerializer, EmpleadoSerializer, NominaSerializer, PuestoSerializer,
)
from hr.api.views import NominaViewSet
from hr.models import (
    Area, Asistencia, Calendario, Capacitacion, Contrato, ControlHoras, Empleado, Evaluacion, Incidencia,
    Nomina, NominaDetalle, PermisoAusencia, Productividad, Puesto, Turno, Vacaciones,
)
from nucleo.models import Departamento, Empresa, Sucursal, UnidadMedida
from seguridad.models import Permiso, Rol, RolPermiso, UsuarioRol
from usuarios.models import Usuario

CONTRATOS_URL = "/api/v1/hr/contratos/"
VACACIONES_URL = "/api/v1/hr/vacaciones/"
PERMISOS_URL = "/api/v1/hr/permisos-ausencias/"
MENSAJE_VIGENTE = "Este empleado ya tiene un contrato activo."


class HrBase(TestCase):
    @classmethod
    def _tenant(cls, codigo, email):
        empresa = Empresa.objects.create(codigo=codigo, razon_social=f"{codigo} SA")
        sucursal = Sucursal.objects.create(empresa=empresa, codigo="MTY", nombre="Monterrey")
        departamento = Departamento.objects.create(
            empresa=empresa, sucursal=sucursal, codigo="PROD", nombre="Producción",
        )
        puesto = Puesto.objects.create(empresa=empresa, nombre="Operador")
        usuario = Usuario.objects.create(
            username=email, email=email, empresa=empresa, sucursal_default=sucursal,
        )
        cls._dar_permisos(usuario, empresa, "R-RH", "E-RH", "D-RH")
        return {
            "empresa": empresa,
            "sucursal": sucursal,
            "departamento": departamento,
            "puesto": puesto,
            "usuario": usuario,
        }

    @staticmethod
    def _dar_permisos(usuario, empresa, *claves):
        rol = Rol.objects.create(empresa=empresa, codigo=f"rh-{usuario.username}", nombre="RH", estatus=Rol.Estatus.ACTIVO)
        for clave in claves:
            permiso, _ = Permiso.objects.get_or_create(clave=clave, defaults={"nombre": clave})
            RolPermiso.objects.create(rol=rol, permiso=permiso)
        UsuarioRol.objects.create(usuario=usuario, rol=rol, empresa=empresa)

    @classmethod
    def _empleado(cls, tenant, numero):
        return Empleado.objects.create(
            empresa=tenant["empresa"],
            sucursal=tenant["sucursal"],
            departamento=tenant["departamento"],
            puesto=tenant["puesto"],
            numero_empleado=numero,
            nombre=f"Empleado {numero}",
            apellido_paterno="Pérez",
            fecha_ingreso=date(2025, 1, 6),
        )

    @classmethod
    def setUpTestData(cls):
        cls.a = cls._tenant("acme", "rh@acme.test")
        cls.b = cls._tenant("globex", "rh@globex.test")
        cls.empleado = cls._empleado(cls.a, "E-001")

    def _client(self, user=None):
        client = APIClient()
        client.force_authenticate(user=user or self.a["usuario"])
        return client


class ContratoVigenteUnicoApiTests(HrBase):
    """Un empleado tiene a lo más un contrato vigente.

    "Vigente" es ``activo=True`` Y ``estado='activo'``: una baja lógica no
    cuenta, un ``terminado``/``renovado`` tampoco. Antes la regla contaba sólo
    por ``estado`` --una baja seguía bloqueando al reemplazo-- y un alta que
    omitía ``estado`` se saltaba la revisión y nacía activa con el default.
    """

    def _contrato(self, empleado=None, **kwargs):
        datos = {"fecha_inicio": date(2026, 1, 1), "salario": "12000.00"}
        datos.update(kwargs)
        return Contrato.objects.create(empleado=empleado or self.empleado, **datos)

    def _payload(self, empleado=None, **kwargs):
        datos = {
            "empleado": (empleado or self.empleado).pk,
            "tipo": "indefinido",
            "fecha_inicio": "2026-06-01",
            "salario": "15000.00",
        }
        datos.update(kwargs)
        return datos

    def _post(self, data, user=None):
        return self._client(user).post(CONTRATOS_URL, data, format="json")

    def _patch(self, contrato, data, user=None):
        return self._client(user).patch(f"{CONTRATOS_URL}{contrato.pk}/", data, format="json")

    def _vigentes(self, empleado=None):
        return Contrato.objects.filter(
            empleado=empleado or self.empleado, activo=True, estado="activo",
        ).count()

    def _assert_rechazo_por_vigente(self, resp):
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"estado": [MENSAJE_VIGENTE]})

    # -- Hueco 1: el alta que omite ``estado`` --------------------------------------

    def test_alta_sin_estado_no_crea_un_segundo_contrato_activo(self):
        self._contrato()
        payload = self._payload()
        self.assertNotIn("estado", payload)

        resp = self._post(payload)

        self._assert_rechazo_por_vigente(resp)
        self.assertEqual(self._vigentes(), 1)

    def test_alta_sin_estado_nace_activa_si_no_hay_otra_vigente(self):
        resp = self._post(self._payload())

        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(resp.json()["estado"], "activo")
        self.assertEqual(self._vigentes(), 1)

    # -- Hueco 2: la baja lógica ---------------------------------------------------

    def test_un_contrato_dado_de_baja_no_bloquea_uno_nuevo(self):
        viejo = self._contrato()
        self.assertEqual(self._client().delete(f"{CONTRATOS_URL}{viejo.pk}/").status_code, 204)
        viejo.refresh_from_db()
        # La baja sólo toca ``activo``: ``estado`` se queda en 'activo'.
        self.assertEqual((viejo.activo, viejo.estado), (False, "activo"))

        resp = self._post(self._payload(estado="activo"))

        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(self._vigentes(), 1)
        self.assertEqual(Contrato.objects.filter(empleado=self.empleado).count(), 2)

    def test_un_contrato_terminado_o_renovado_no_bloquea_uno_nuevo(self):
        for estado in ("terminado", "renovado"):
            with self.subTest(estado=estado):
                empleado = self._empleado(self.a, f"E-{estado}")
                self._contrato(empleado=empleado, estado=estado)

                resp = self._post(self._payload(empleado=empleado))

                self.assertEqual(resp.status_code, 201, resp.content)
                self.assertEqual(self._vigentes(empleado), 1)

    # -- La regla sigue en pie -------------------------------------------------------

    def test_dos_contratos_vigentes_siguen_rechazados(self):
        self._contrato()

        resp = self._post(self._payload(estado="activo"))

        self._assert_rechazo_por_vigente(resp)
        self.assertEqual(self._vigentes(), 1)

    def test_editar_un_contrato_vigente_no_choca_consigo_mismo(self):
        contrato = self._contrato()

        with self.subTest("PATCH de otro campo"):
            resp = self._patch(contrato, {"salario": "13000.00"})
            self.assertEqual(resp.status_code, 200, resp.content)

        with self.subTest("PATCH que reenvía estado y activo"):
            resp = self._patch(contrato, {"estado": "activo", "activo": True})
            self.assertEqual(resp.status_code, 200, resp.content)

        with self.subTest("PUT completo"):
            resp = self._client().put(
                f"{CONTRATOS_URL}{contrato.pk}/",
                self._payload(estado="activo", salario="14000.00"),
                format="json",
            )
            self.assertEqual(resp.status_code, 200, resp.content)

        contrato.refresh_from_db()
        self.assertEqual(str(contrato.salario), "14000.00")
        self.assertEqual(self._vigentes(), 1)

    def test_reactivar_una_baja_con_otro_vigente_devuelve_400(self):
        baja = self._contrato(activo=False)
        self._contrato(fecha_inicio=date(2026, 3, 1))

        resp = self._patch(baja, {"activo": True})

        self._assert_rechazo_por_vigente(resp)
        baja.refresh_from_db()
        self.assertFalse(baja.activo)

    def test_volver_a_activo_un_terminado_con_otro_vigente_devuelve_400(self):
        terminado = self._contrato(estado="terminado")
        self._contrato(fecha_inicio=date(2026, 3, 1))

        resp = self._patch(terminado, {"estado": "activo"})

        self._assert_rechazo_por_vigente(resp)
        terminado.refresh_from_db()
        self.assertEqual(terminado.estado, "terminado")

    def test_un_alta_que_no_queda_vigente_no_choca_con_la_vigente(self):
        # Capturar un contrato histórico no disputa la vigencia.
        self._contrato()

        for extra in ({"estado": "terminado"}, {"estado": "renovado"}, {"activo": False}):
            with self.subTest(**extra):
                resp = self._post(self._payload(**extra))
                self.assertEqual(resp.status_code, 201, resp.content)

        self.assertEqual(self._vigentes(), 1)

    def test_la_unicidad_es_por_empleado(self):
        self._contrato()
        otro = self._empleado(self.a, "E-002")

        resp = self._post(self._payload(empleado=otro))

        self.assertEqual(resp.status_code, 201, resp.content)

    def test_un_choque_en_la_base_se_reporta_como_400_y_no_como_500(self):
        # Carrera: la validación pasa, pero antes del INSERT otra petición deja
        # vigente un contrato para el mismo empleado. La constraint lo detiene y
        # el cliente recibe el mismo 400 que en la ruta normal.
        validate_original = ContratoSerializer.validate

        def validate_y_pierde_la_carrera(serializer, data):
            data = validate_original(serializer, data)
            self._contrato(fecha_inicio=date(2026, 5, 1))
            return data

        with patch.object(ContratoSerializer, "validate", validate_y_pierde_la_carrera):
            resp = self._post(self._payload())

        self._assert_rechazo_por_vigente(resp)
        self.assertEqual(Contrato.objects.filter(empleado=self.empleado).count(), 1)

    # -- Lo que no debe cambiar ------------------------------------------------------

    def test_fecha_fin_anterior_a_la_de_inicio_devuelve_400(self):
        resp = self._post(self._payload(fecha_inicio="2026-06-01", fecha_fin="2026-05-31"))

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(
            resp.json(), {"fecha_fin": ["La fecha de fin no puede ser anterior a la de inicio."]},
        )
        self.assertFalse(Contrato.objects.exists())

    def test_creado_por_lo_fija_el_servidor(self):
        resp = self._post(self._payload(creado_por=self.b["usuario"].pk))

        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(resp.json()["creado_por"], self.a["usuario"].pk)

    def test_no_se_contrata_a_un_empleado_de_otra_empresa(self):
        ajeno = self._empleado(self.b, "E-900")

        resp = self._post(self._payload(empleado=ajeno))

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(
            resp.json(), {"empleado": ["El empleado no pertenece a la empresa del usuario."]},
        )
        self.assertFalse(Contrato.objects.filter(empleado=ajeno).exists())


class ContratoVigenteUnicoModeloTests(HrBase):
    """La regla vale fuera de la API: admin, shell, scripts."""

    def _nuevo(self, **kwargs):
        datos = {"empleado": self.empleado, "fecha_inicio": date(2026, 1, 1), "salario": "12000.00"}
        datos.update(kwargs)
        return Contrato(**datos)

    def test_la_base_rechaza_dos_vigentes_para_el_mismo_empleado(self):
        self._nuevo().save()

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self._nuevo(fecha_inicio=date(2026, 6, 1)).save()

    def test_la_base_admite_una_baja_o_un_terminado_junto_a_la_vigente(self):
        baja = self._nuevo()
        baja.save()
        baja.soft_delete()
        self._nuevo(estado="terminado").save()
        self._nuevo(estado="renovado").save()

        self._nuevo(fecha_inicio=date(2026, 6, 1)).save()

        self.assertEqual(
            Contrato.objects.filter(empleado=self.empleado, activo=True, estado="activo").count(), 1,
        )

    def test_reactivar_con_restore_choca_en_la_base_si_ya_hay_otra_vigente(self):
        # ``restore()`` guarda sin validar; la constraint es quien lo detiene.
        baja = self._nuevo()
        baja.save()
        baja.soft_delete()
        self._nuevo(fecha_inicio=date(2026, 6, 1)).save()

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                baja.restore()

    def test_clean_aplica_la_misma_regla_que_la_api(self):
        vigente = self._nuevo()
        vigente.save()

        with self.subTest("un segundo vigente"):
            with self.assertRaises(DjangoValidationError) as ctx:
                self._nuevo().full_clean()
            self.assertEqual(ctx.exception.message_dict, {"estado": [MENSAJE_VIGENTE]})

        with self.subTest("no choca consigo mismo"):
            vigente.full_clean()

        with self.subTest("uno terminado"):
            self._nuevo(estado="terminado").full_clean()

        with self.subTest("uno dado de baja"):
            self._nuevo(activo=False).full_clean()

        vigente.soft_delete()
        with self.subTest("la baja ya no bloquea"):
            self._nuevo().full_clean()


class GenerarPeriodoSalarioTests(HrBase):
    """``generar_periodo`` toma el salario sólo de un contrato vigente.

    Contaba por ``estado='activo'`` sin mirar ``activo``: una baja lógica, que
    conserva ``estado='activo'``, seguía dando el salario. Sin contrato vigente
    se cae al ``salario_base`` del puesto, y sin éste no hay percepción.
    """

    URL = "/api/v1/hr/nominas/generar_periodo/"

    def setUp(self):
        Puesto.objects.filter(pk=self.a["puesto"].pk).update(salario_base=Decimal("9000.00"))

    def _contrato(self, salario, fecha_inicio=date(2026, 1, 1), **kwargs):
        return Contrato.objects.create(
            empleado=self.empleado, fecha_inicio=fecha_inicio, salario=salario, **kwargs,
        )

    def _generar(self):
        resp = self._client().post(
            self.URL,
            {"periodo_inicio": "2026-07-01", "periodo_fin": "2026-07-15", "sucursal_id": self.a["sucursal"].pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        return Nomina.objects.get(pk__in=resp.json()["ids"], empleado=self.empleado)

    def _percepcion(self, nomina):
        return list(nomina.detalles.filter(codigo="PER001").values_list("monto", flat=True))

    def test_con_contrato_vigente_usa_su_salario(self):
        self._contrato("12000.00")

        nomina = self._generar()

        self.assertEqual(nomina.salario_base, Decimal("12000.00"))
        self.assertEqual(self._percepcion(nomina), [Decimal("6000.00")])

    def test_una_baja_sin_reemplazo_cae_al_salario_del_puesto(self):
        self._contrato("12000.00").soft_delete()

        nomina = self._generar()

        self.assertEqual(nomina.salario_base, Decimal("9000.00"))
        self.assertEqual(self._percepcion(nomina), [Decimal("4500.00")])

    def test_una_baja_sin_reemplazo_ni_salario_de_puesto_no_genera_percepcion(self):
        Puesto.objects.filter(pk=self.a["puesto"].pk).update(salario_base=None)
        self._contrato("12000.00").soft_delete()

        nomina = self._generar()

        self.assertIsNone(nomina.salario_base)
        self.assertEqual(self._percepcion(nomina), [])

    def test_una_baja_con_reemplazo_vigente_usa_el_del_reemplazo(self):
        # La baja es la más reciente: ordenar por ``fecha_inicio`` la elegía. Nace
        # ya dada de baja --``activo=False``, ``estado='activo'``, lo mismo que
        # deja ``soft_delete()``-- porque la constraint no admite dos vigentes.
        self._contrato("15000.00", fecha_inicio=date(2026, 1, 1))
        self._contrato("20000.00", fecha_inicio=date(2026, 6, 1), activo=False)

        nomina = self._generar()

        self.assertEqual(nomina.salario_base, Decimal("15000.00"))
        self.assertEqual(self._percepcion(nomina), [Decimal("7500.00")])


NOMINAS_URL = "/api/v1/hr/nominas/"
GENERAR_PERIODO_URL = f"{NOMINAS_URL}generar_periodo/"
MENSAJE_NOMINA_DUPLICADA = "Este empleado ya tiene una nómina vigente para este periodo."
INICIO, FIN = date(2026, 7, 1), date(2026, 7, 15)


def _linea(**kwargs):
    datos = {"codigo": "PER001", "concepto": "Salario base", "tipo": "percepcion", "monto": "6000.00"}
    datos.update(kwargs)
    return datos


class NominaBase(HrBase):
    def _nomina(self, empleado=None, tenant=None, periodo_inicio=INICIO, periodo_fin=FIN, **kwargs):
        tenant = tenant or self.a
        return Nomina.objects.create(
            empresa=tenant["empresa"],
            sucursal=tenant["sucursal"],
            empleado=empleado or self.empleado,
            periodo_inicio=periodo_inicio,
            periodo_fin=periodo_fin,
            **kwargs,
        )

    def _payload(self, **kwargs):
        datos = {
            "empresa": self.a["empresa"].pk,
            "sucursal": self.a["sucursal"].pk,
            "empleado": self.empleado.pk,
            "periodo_inicio": INICIO.isoformat(),
            "periodo_fin": FIN.isoformat(),
        }
        datos.update(kwargs)
        return datos

    def _post(self, data, user=None):
        return self._client(user).post(NOMINAS_URL, data, format="json")

    def _patch(self, nomina, data, user=None):
        return self._client(user).patch(f"{NOMINAS_URL}{nomina.pk}/", data, format="json")

    def _put(self, nomina, data, user=None):
        return self._client(user).put(f"{NOMINAS_URL}{nomina.pk}/", data, format="json")

    def _vigentes(self, empleado=None):
        return Nomina.objects.filter(
            empleado=empleado or self.empleado, periodo_inicio=INICIO, periodo_fin=FIN,
        ).exclude(estado="cancelada").count()

    def _assert_rechazo_por_duplicada(self, resp):
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"empleado": [MENSAJE_NOMINA_DUPLICADA]})


class NominaUnicaPorPeriodoApiTests(NominaBase):
    """A lo más una nómina vigente por empleado y periodo exacto.

    ``uq_nomina_empleado_periodo_vigente`` es la garantía; el serializer le pone
    un 400 por campo en el alta, el PUT y el PATCH. Una cancelada no cuenta.
    """

    def test_alta_duplicada_devuelve_400(self):
        self._nomina()

        resp = self._post(self._payload())

        self._assert_rechazo_por_duplicada(resp)
        self.assertEqual(self._vigentes(), 1)

    def test_una_cancelada_no_bloquea_el_alta(self):
        self._nomina(estado="cancelada")

        resp = self._post(self._payload())

        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(self._vigentes(), 1)

    def test_un_alta_no_nace_cancelada(self):
        """#400: toda nómina nace pendiente."""
        resp = self._post(self._payload(estado="cancelada"))

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("estado", resp.json())

    def test_otro_periodo_u_otro_empleado_no_choca(self):
        self._nomina()
        otro = self._empleado(self.a, "E-002")

        for extra in (
            {"periodo_inicio": "2026-07-16", "periodo_fin": "2026-07-31"},
            {"empleado": otro.pk},
        ):
            with self.subTest(**extra):
                resp = self._post(self._payload(**extra))
                self.assertEqual(resp.status_code, 201, resp.content)

    def test_un_periodo_que_se_traslapa_choca(self):
        """#403: no solo el periodo idéntico; cualquier traslape."""
        self._nomina()

        for extra in ({"periodo_fin": "2026-07-14"}, {"periodo_inicio": "2026-07-02"},
                      {"periodo_inicio": "2026-07-10", "periodo_fin": "2026-07-20"}):
            with self.subTest(**extra):
                self._assert_rechazo_por_duplicada(self._post(self._payload(**extra)))

    def test_patch_de_una_sola_fecha_que_choca_devuelve_400(self):
        self._nomina()
        corta = self._nomina(periodo_fin=date(2026, 7, 14))

        resp = self._patch(corta, {"periodo_fin": FIN.isoformat()})

        self._assert_rechazo_por_duplicada(resp)
        corta.refresh_from_db()
        self.assertEqual(corta.periodo_fin, date(2026, 7, 14))

    def test_patch_que_cambia_de_empleado_y_choca_devuelve_400(self):
        otro = self._empleado(self.a, "E-002")
        self._nomina(empleado=otro)
        nomina = self._nomina()

        resp = self._patch(nomina, {"empleado": otro.pk})

        self._assert_rechazo_por_duplicada(resp)

    def test_put_que_choca_devuelve_400(self):
        self._nomina()
        corta = self._nomina(periodo_fin=date(2026, 7, 14))

        resp = self._put(corta, self._payload())

        self._assert_rechazo_por_duplicada(resp)

    def test_una_cancelada_no_se_reactiva(self):
        """#400: cancelada es terminal."""
        cancelada = self._nomina(estado="cancelada")

        resp = self._patch(cancelada, {"estado": "pendiente"})

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("estado", resp.json())
        cancelada.refresh_from_db()
        self.assertEqual(cancelada.estado, "cancelada")

    def test_editar_una_nomina_no_choca_consigo_misma(self):
        nomina = self._nomina()

        with self.subTest("PATCH de otro campo"):
            resp = self._patch(nomina, {"observaciones": "Revisada"})
            self.assertEqual(resp.status_code, 200, resp.content)

        with self.subTest("PATCH que reenvía el periodo"):
            resp = self._patch(nomina, {"periodo_inicio": INICIO.isoformat(), "periodo_fin": FIN.isoformat()})
            self.assertEqual(resp.status_code, 200, resp.content)

        with self.subTest("PUT completo"):
            resp = self._put(nomina, self._payload(observaciones="Final"))
            self.assertEqual(resp.status_code, 200, resp.content)

        self.assertEqual(self._vigentes(), 1)

    def test_cancelar_una_vigente_se_permite(self):
        nomina = self._nomina()

        resp = self._patch(nomina, {"estado": "cancelada"})

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self._vigentes(), 0)

    def test_estado_sigue_siendo_opcional_en_el_alta(self):
        # Un ``UniqueTogetherValidator`` derivado de la constraint volvería
        # requerido ``estado`` (campo de su condición).
        resp = self._post(self._payload())

        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(resp.json()["estado"], "pendiente")

    def test_alta_que_pierde_la_carrera_devuelve_400(self):
        # La validación pasa, pero antes del INSERT otra petición crea la nómina
        # vigente del mismo empleado y periodo. La constraint la detiene y el
        # cliente recibe el mismo 400 que en la ruta normal.
        validate_original = NominaSerializer.validate

        def validate_y_pierde_la_carrera(serializer, data):
            data = validate_original(serializer, data)
            self._nomina()
            return data

        with patch.object(NominaSerializer, "validate", validate_y_pierde_la_carrera):
            resp = self._post(self._payload(detalles=[_linea()]))

        self._assert_rechazo_por_duplicada(resp)
        self.assertEqual(Nomina.objects.filter(empleado=self.empleado).count(), 1)
        self.assertFalse(NominaDetalle.objects.exists())

    def test_edicion_que_pierde_la_carrera_devuelve_400_sin_tocar_las_lineas(self):
        corta = self._nomina(periodo_fin=date(2026, 7, 14))
        linea = NominaDetalle.objects.create(nomina=corta, **_linea(monto=Decimal("100.00")))
        validate_original = NominaSerializer.validate

        def validate_y_pierde_la_carrera(serializer, data):
            data = validate_original(serializer, data)
            self._nomina()
            return data

        with patch.object(NominaSerializer, "validate", validate_y_pierde_la_carrera):
            resp = self._patch(corta, {"periodo_fin": FIN.isoformat(), "detalles": [_linea()]})

        self._assert_rechazo_por_duplicada(resp)
        corta.refresh_from_db()
        self.assertEqual(corta.periodo_fin, date(2026, 7, 14))
        self.assertEqual(list(corta.detalles.values_list("pk", flat=True)), [linea.pk])


class NominaPeriodoRangoApiTests(NominaBase):
    """``periodo_fin >= periodo_inicio`` con los valores finales, también en PATCH."""

    MENSAJE = {"periodo_fin": ["El periodo fin no puede ser anterior al inicio."]}

    def test_alta_con_fin_anterior_al_inicio_devuelve_400(self):
        resp = self._post(self._payload(periodo_fin="2026-06-30"))

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), self.MENSAJE)

    def test_patch_solo_de_fin_se_compara_con_el_inicio_guardado(self):
        nomina = self._nomina()

        resp = self._patch(nomina, {"periodo_fin": "2026-06-30"})

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), self.MENSAJE)
        nomina.refresh_from_db()
        self.assertEqual(nomina.periodo_fin, FIN)

    def test_patch_solo_de_inicio_se_compara_con_el_fin_guardado(self):
        nomina = self._nomina()

        resp = self._patch(nomina, {"periodo_inicio": "2026-07-16"})

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), self.MENSAJE)


class NominaUnicaPorPeriodoModeloTests(NominaBase):
    """La constraint es la garantía aunque no se pase por el serializer."""

    def test_la_constraint_rechaza_una_segunda_vigente(self):
        self._nomina()

        with self.assertRaises(IntegrityError), transaction.atomic():
            self._nomina(estado="pagada")

    def test_la_constraint_admite_canceladas_repetidas(self):
        self._nomina()
        self._nomina(estado="cancelada")
        self._nomina(estado="cancelada")

        self.assertEqual(Nomina.objects.filter(empleado=self.empleado).count(), 3)


class NominaDetallesApiTests(NominaBase):
    """``detalles`` en PUT/PATCH: cada línea se valida completa y el reemplazo es atómico."""

    def setUp(self):
        self.nomina = self._nomina()
        self.lineas = [
            NominaDetalle.objects.create(nomina=self.nomina, **_linea(monto=Decimal("6000.00"))),
            NominaDetalle.objects.create(
                nomina=self.nomina, **_linea(codigo="DED001", concepto="ISR", tipo="deduccion", monto=Decimal("500.00")),
            ),
        ]
        self.nomina.refresh_from_db()

    def _pks(self):
        return sorted(self.nomina.detalles.values_list("pk", flat=True))

    def _assert_lineas_intactas(self):
        self.assertEqual(self._pks(), sorted(linea.pk for linea in self.lineas))
        self.nomina.refresh_from_db()
        self.assertEqual(
            (self.nomina.total_percepciones, self.nomina.total_deducciones, self.nomina.neto),
            (Decimal("6000.00"), Decimal("500.00"), Decimal("5500.00")),
        )

    def test_borrar_una_nomina_con_lineas_responde_409_con_el_texto_compartido(self):
        """#1715: el 409 de hr sale del mismo texto que finanzas y usuarios (``nucleo.borrado``),
        con el plural en español; antes: "tiene dependencias en: Nominas Detalle"."""
        resp = self._client().delete(f"{NOMINAS_URL}{self.nomina.pk}/")

        self.assertEqual(resp.status_code, 409, resp.content)
        self.assertEqual(
            resp.json(), {"detail": "No se puede eliminar porque tiene registros ligados: renglones de nómina."}
        )
        self._assert_lineas_intactas()

    def test_patch_con_una_linea_incompleta_devuelve_400_y_conserva_las_lineas(self):
        for campo in ("monto", "tipo", "concepto"):
            with self.subTest(falta=campo):
                incompleta = _linea()
                del incompleta[campo]

                resp = self._patch(self.nomina, {"detalles": [_linea(), incompleta]})

                self.assertEqual(resp.status_code, 400, resp.content)
                # DRF 3.18 (``LIST_SERIALIZER_ERRORS_AS_DICT``): solo las líneas con error,
                # por índice; en el JSON las llaves son texto.
                errores = resp.json()["detalles"]
                self.assertEqual(set(errores), {"1"}, errores)  # la primera línea es válida
                self.assertEqual(list(errores["1"]), [campo])
                self._assert_lineas_intactas()

    def test_patch_con_lineas_completas_reemplaza_todas(self):
        resp = self._patch(self.nomina, {"detalles": [_linea(monto="7000.00")]})

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(len(resp.json()["detalles"]), 1)
        self.assertNotIn(resp.json()["detalles"][0]["id"], [linea.pk for linea in self.lineas])
        self.assertEqual(resp.json()["neto"], "7000.00")

    def test_patch_sin_detalles_no_toca_las_lineas(self):
        resp = self._patch(self.nomina, {"observaciones": "Sin cambios en líneas"})

        self.assertEqual(resp.status_code, 200, resp.content)
        self._assert_lineas_intactas()

    def test_patch_con_detalles_vacio_quita_todas_las_lineas(self):
        resp = self._patch(self.nomina, {"detalles": []})

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self._pks(), [])
        self.assertEqual(resp.json()["neto"], "0.00")

    def test_put_con_una_linea_incompleta_devuelve_400(self):
        incompleta = _linea()
        del incompleta["monto"]

        resp = self._put(self.nomina, self._payload(detalles=[incompleta]))

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(list(resp.json()["detalles"]["0"]), ["monto"])
        self._assert_lineas_intactas()

    def test_patch_con_monto_negativo_sigue_rechazandose(self):
        resp = self._patch(self.nomina, {"detalles": [_linea(monto="-1.00")]})

        self.assertEqual(resp.status_code, 400, resp.content)
        self._assert_lineas_intactas()

    def _save_que_falla_en_la_llamada(self, numero):
        save_original = NominaDetalle.save
        llamadas = []

        def save(detalle, *args, **kwargs):
            llamadas.append(detalle)
            if len(llamadas) == numero:
                raise DatabaseError("falla simulada")
            return save_original(detalle, *args, **kwargs)

        return patch.object(NominaDetalle, "save", save)

    def test_una_falla_al_reemplazar_las_lineas_no_cambia_nada(self):
        with self._save_que_falla_en_la_llamada(2), self.assertRaises(DatabaseError):
            self._patch(self.nomina, {"observaciones": "No debe quedar", "detalles": [_linea(), _linea()]})

        self._assert_lineas_intactas()
        self.assertIsNone(self.nomina.observaciones)

    def test_una_falla_al_crear_una_linea_no_deja_encabezado_huerfano(self):
        otro = self._empleado(self.a, "E-002")

        with self._save_que_falla_en_la_llamada(2), self.assertRaises(DatabaseError):
            self._post(self._payload(empleado=otro.pk, detalles=[_linea(), _linea()]))

        self.assertFalse(Nomina.objects.filter(empleado=otro).exists())


class GenerarPeriodoIntegridadTests(NominaBase):
    """``generar_periodo`` pide sucursal, no duplica un periodo vivo y es todo o nada."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        Puesto.objects.filter(pk=cls.a["puesto"].pk).update(salario_base=Decimal("9000.00"))
        cls.empleado_2 = cls._empleado(cls.a, "E-002")
        # Misma empresa, otra sucursal: no entra al generar la de Monterrey.
        cls.gdl = Sucursal.objects.create(empresa=cls.a["empresa"], codigo="GDL", nombre="Guadalajara")
        cls.empleado_gdl = Empleado.objects.create(
            empresa=cls.a["empresa"], sucursal=cls.gdl, departamento=cls.a["departamento"],
            puesto=cls.a["puesto"], numero_empleado="E-GDL", nombre="Empleado GDL",
            apellido_paterno="López", fecha_ingreso=date(2025, 1, 6),
        )
        cls.empleado_b = cls._empleado(cls.b, "E-B01")
        # El superusuario también se limita a su empresa activa (#1314).
        cls.superusuario = Usuario.objects.create(
            username="root@x.test", email="root@x.test", is_superuser=True, is_staff=True,
            empresa=cls.a["empresa"],
        )

    def _generar(self, user=None, **kwargs):
        datos = {
            "periodo_inicio": INICIO.isoformat(),
            "periodo_fin": FIN.isoformat(),
            "sucursal_id": self.a["sucursal"].pk,
        }
        datos.update(kwargs)
        datos = {k: v for k, v in datos.items() if v is not None}
        return self._client(user).post(GENERAR_PERIODO_URL, datos, format="json")

    def _mensaje_409(self, n):
        return (
            f"El periodo {INICIO.isoformat()} a {FIN.isoformat()} ya tiene nóminas vigentes "
            f"para {n} empleado(s) de esta sucursal; cancélalas antes de volver a generarlo."
        )

    def test_sin_sucursal_id_devuelve_400(self):
        # ``None`` omite la clave; ``""`` la manda vacía.
        for valor in (None, ""):
            with self.subTest(sucursal_id=valor):
                resp = self._generar(sucursal_id=valor)

                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(resp.json(), {"sucursal_id": ["Este campo es requerido."]})
        self.assertFalse(Nomina.objects.exists())

    def test_sucursal_id_no_numerico_devuelve_400(self):
        resp = self._generar(sucursal_id="abc")

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(list(resp.json()), ["sucursal_id"])

    def test_genera_solo_para_la_sucursal_indicada(self):
        resp = self._generar()

        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(resp.json()["creadas"], 2)
        generadas = Nomina.objects.filter(pk__in=resp.json()["ids"])
        self.assertEqual(
            set(generadas.values_list("empleado_id", flat=True)), {self.empleado.pk, self.empleado_2.pk},
        )
        self.assertEqual(
            set(generadas.values_list("empresa_id", "sucursal_id")),
            {(self.a["empresa"].pk, self.a["sucursal"].pk)},
        )

    def test_una_segunda_corrida_devuelve_409_sin_crear_nada(self):
        self.assertEqual(self._generar().status_code, 201)

        resp = self._generar()

        self.assertEqual(resp.status_code, 409, resp.content)
        self.assertEqual(resp.json(), {"detail": self._mensaje_409(2)})
        self.assertEqual(Nomina.objects.count(), 2)

    def test_un_solo_empleado_con_nomina_vigente_bloquea_todo_el_periodo(self):
        manual = self._nomina(empleado=self.empleado_2)

        resp = self._generar()

        self.assertEqual(resp.status_code, 409, resp.content)
        self.assertEqual(resp.json(), {"detail": self._mensaje_409(1)})
        self.assertEqual(list(Nomina.objects.values_list("pk", flat=True)), [manual.pk])

    def test_tras_cancelar_la_primera_corrida_se_puede_regenerar(self):
        primera = self._generar().json()["ids"]
        Nomina.objects.filter(pk__in=primera).update(estado="cancelada")

        resp = self._generar()

        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(resp.json()["creadas"], 2)
        self.assertEqual(Nomina.objects.exclude(estado="cancelada").count(), 2)

    def test_la_nomina_de_otra_sucursal_u_otro_periodo_no_bloquea(self):
        self._nomina(empleado=self.empleado_gdl)
        self._nomina(periodo_inicio=date(2026, 7, 16), periodo_fin=date(2026, 7, 31))

        resp = self._generar()

        self.assertEqual(resp.status_code, 201, resp.content)

    def test_sucursal_de_otra_empresa_sigue_rechazandose(self):
        resp = self._generar(sucursal_id=self.b["sucursal"].pk)

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(
            resp.json(), {"sucursal_id": ["La sucursal no existe o no pertenece a la empresa del usuario."]},
        )
        self.assertFalse(Nomina.objects.exists())

    def test_superusuario_no_genera_para_otra_empresa(self):
        resp = self._generar(user=self.superusuario, sucursal_id=self.b["sucursal"].pk)

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(
            resp.json(), {"sucursal_id": ["La sucursal no existe o no pertenece a la empresa del usuario."]},
        )
        self.assertFalse(Nomina.objects.exists())

    def test_superusuario_sin_sucursal_id_devuelve_400(self):
        resp = self._generar(user=self.superusuario, sucursal_id=None)

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertFalse(Nomina.objects.exists())

    def test_una_carrera_que_choca_con_la_constraint_devuelve_409_sin_crear_nada(self):
        # El chequeo previo no ve nada, pero antes de los INSERT otra petición
        # crea la nómina vigente de un empleado. La constraint detiene la
        # generación, se revierte entera y el cliente recibe el 409.
        chequeo_original = NominaViewSet._empleados_con_nomina_vigente
        rival = []

        def chequeo_y_pierde_la_carrera(viewset, empleados, periodo_inicio, periodo_fin):
            resultado = chequeo_original(viewset, empleados, periodo_inicio, periodo_fin)
            if not rival:
                rival.append(self._nomina(empleado=self.empleado_2))
            return resultado

        with patch.object(NominaViewSet, "_empleados_con_nomina_vigente", chequeo_y_pierde_la_carrera):
            resp = self._generar()

        self.assertEqual(resp.status_code, 409, resp.content)
        self.assertEqual(resp.json(), {"detail": self._mensaje_409(1)})
        self.assertEqual(list(Nomina.objects.values_list("pk", flat=True)), [rival[0].pk])

    def test_una_falla_a_media_generacion_no_deja_nada(self):
        save_original = NominaDetalle.save
        llamadas = []

        def save(detalle, *args, **kwargs):
            llamadas.append(detalle)
            if len(llamadas) == 2:
                raise DatabaseError("falla simulada")
            return save_original(detalle, *args, **kwargs)

        with patch.object(NominaDetalle, "save", save), self.assertRaises(DatabaseError):
            self._generar()

        self.assertFalse(Nomina.objects.exists())
        self.assertFalse(NominaDetalle.objects.exists())


MENSAJE_EMPLEADO_INACTIVO = "No se puede dejar vigente un contrato de un empleado inactivo."


class ContratoEmpleadoInactivoApiTests(HrBase):
    """Un contrato no puede QUEDAR vigente si su empleado está inactivo.

    Sólo se rechaza lo que quedaría vigente (``activo=True`` Y
    ``estado='activo'``, con los valores finales): capturar o editar contratos
    históricos de un empleado dado de baja sigue permitido.
    """

    def setUp(self):
        self.inactivo = self._empleado(self.a, "E-INA")
        self.inactivo.soft_delete()
        self.inactivo.refresh_from_db()
        self.assertFalse(self.inactivo.activo)

    def _contrato(self, empleado, **kwargs):
        datos = {"fecha_inicio": date(2026, 1, 1), "salario": "12000.00"}
        datos.update(kwargs)
        return Contrato.objects.create(empleado=empleado, **datos)

    def _payload(self, empleado, **kwargs):
        datos = {
            "empleado": empleado.pk,
            "tipo": "indefinido",
            "fecha_inicio": "2026-06-01",
            "salario": "15000.00",
        }
        datos.update(kwargs)
        return datos

    def _post(self, data):
        return self._client().post(CONTRATOS_URL, data, format="json")

    def _patch(self, contrato, data):
        return self._client().patch(f"{CONTRATOS_URL}{contrato.pk}/", data, format="json")

    def _assert_rechazo_por_inactivo(self, resp):
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"empleado": [MENSAJE_EMPLEADO_INACTIVO]})

    def test_alta_vigente_para_un_empleado_inactivo_devuelve_400(self):
        for extra in ({}, {"estado": "activo"}):
            with self.subTest(**extra):
                resp = self._post(self._payload(self.inactivo, **extra))

                self._assert_rechazo_por_inactivo(resp)
        self.assertFalse(Contrato.objects.filter(empleado=self.inactivo).exists())

    def test_reactivar_una_baja_de_un_empleado_inactivo_devuelve_400(self):
        baja = self._contrato(self.inactivo, activo=False)

        resp = self._patch(baja, {"activo": True})

        self._assert_rechazo_por_inactivo(resp)
        baja.refresh_from_db()
        self.assertFalse(baja.activo)

    def test_volver_a_activo_un_terminado_de_un_empleado_inactivo_devuelve_400(self):
        terminado = self._contrato(self.inactivo, estado="terminado")

        resp = self._patch(terminado, {"estado": "activo"})

        self._assert_rechazo_por_inactivo(resp)
        terminado.refresh_from_db()
        self.assertEqual(terminado.estado, "terminado")

    def test_mover_un_contrato_vigente_a_un_empleado_inactivo_devuelve_400(self):
        # El ``empleado`` final es el que viene en la petición.
        vigente = self._contrato(self.empleado)

        resp = self._patch(vigente, {"empleado": self.inactivo.pk})

        self._assert_rechazo_por_inactivo(resp)
        vigente.refresh_from_db()
        self.assertEqual(vigente.empleado_id, self.empleado.pk)

    def test_editar_un_contrato_no_vigente_de_un_empleado_inactivo_se_permite(self):
        terminado = self._contrato(self.inactivo, estado="terminado")
        baja = self._contrato(self.inactivo, activo=False, fecha_inicio=date(2026, 3, 1))

        for contrato in (terminado, baja):
            with self.subTest(contrato=contrato.pk):
                resp = self._patch(contrato, {"observaciones": "Finiquito entregado."})

                self.assertEqual(resp.status_code, 200, resp.content)
                contrato.refresh_from_db()
                self.assertEqual(contrato.observaciones, "Finiquito entregado.")

    def test_alta_historica_para_un_empleado_inactivo_se_permite(self):
        for extra in ({"estado": "terminado"}, {"estado": "renovado"}, {"activo": False}):
            with self.subTest(**extra):
                resp = self._post(self._payload(self.inactivo, **extra))

                self.assertEqual(resp.status_code, 201, resp.content)

    def test_un_vigente_que_quedo_de_un_empleado_inactivo_se_puede_terminar(self):
        # Contrato vigente de un empleado que se dio de baja después (la baja del
        # empleado no toca sus contratos). Editarlo sin terminarlo lo dejaría
        # vigente y se rechaza; terminarlo es la salida.
        empleado = self._empleado(self.a, "E-BAJA")
        vigente = self._contrato(empleado)
        empleado.soft_delete()

        with self.subTest("sin terminarlo"):
            resp = self._patch(vigente, {"observaciones": "Nota"})
            self._assert_rechazo_por_inactivo(resp)

        with self.subTest("terminándolo"):
            resp = self._patch(vigente, {"estado": "terminado", "fecha_fin": "2026-08-31"})
            self.assertEqual(resp.status_code, 200, resp.content)

        vigente.refresh_from_db()
        self.assertEqual(vigente.estado, "terminado")

    def test_con_un_empleado_activo_nada_cambia(self):
        resp = self._post(self._payload(self.empleado))
        self.assertEqual(resp.status_code, 201, resp.content)

        contrato = Contrato.objects.get(pk=resp.json()["id"])
        resp = self._patch(contrato, {"observaciones": "Sin cambios", "activo": True, "estado": "activo"})

        self.assertEqual(resp.status_code, 200, resp.content)


class ContratoEmpleadoInactivoModeloTests(HrBase):
    """``clean()`` aplica la misma regla: cubre el admin (``full_clean()``)."""

    def test_full_clean_rechaza_un_vigente_de_un_empleado_inactivo(self):
        inactivo = self._empleado(self.a, "E-INA")
        inactivo.soft_delete()
        base = {"empleado": inactivo, "fecha_inicio": date(2026, 1, 1), "salario": "12000.00"}

        with self.subTest("vigente"):
            with self.assertRaises(DjangoValidationError) as ctx:
                Contrato(**base).full_clean()
            self.assertEqual(ctx.exception.message_dict, {"empleado": [MENSAJE_EMPLEADO_INACTIVO]})

        with self.subTest("terminado"):
            Contrato(estado="terminado", **base).full_clean()

        with self.subTest("dado de baja"):
            Contrato(activo=False, **base).full_clean()

        with self.subTest("empleado activo"):
            Contrato(**{**base, "empleado": self.empleado}).full_clean()


ASISTENCIAS_URL = "/api/v1/hr/asistencias/"
ENTRADA_URL = f"{ASISTENCIAS_URL}registrar_entrada/"
SALIDA_URL = f"{ASISTENCIAS_URL}registrar_salida/"
DIA = date(2026, 9, 28)
MENSAJE_ENTRADA_DUPLICADA = (
    "La entrada de este empleado para esta fecha ya está registrada. "
    "Para corregirla, edita el registro de asistencia."
)
MENSAJE_FALTA_REGISTRADA = (
    "El empleado tiene una falta registrada para esta fecha. "
    "Para reemplazarla, edita el registro de asistencia."
)
MENSAJE_SALIDA_DUPLICADA = (
    "La salida de este empleado para esta fecha ya está registrada. "
    "Para corregirla, edita el registro de asistencia."
)


def _mx(dia, hora, minuto=0):
    """Datetime aware en la zona del proyecto (``America/Mexico_City``)."""
    return timezone.make_aware(datetime.combine(dia, time(hora, minuto)))


class AsistenciaBase(HrBase):
    """Turno de 08:00 a 17:00, 5 minutos de tolerancia y 8 horas base."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.turno = Turno.objects.create(
            empresa=cls.a["empresa"], nombre="Matutino",
            hora_entrada=time(8, 0), hora_salida=time(17, 0),
            tolerancia_retardo_minutos=5, horas_base_diarias=Decimal("8.00"),
        )
        Empleado.objects.filter(pk=cls.empleado.pk).update(turno=cls.turno)
        cls.empleado.refresh_from_db()

    def _asistencia(self, **kwargs):
        datos = {"empleado": self.empleado, "turno": self.turno, "fecha": DIA}
        datos.update(kwargs)
        return Asistencia.objects.create(**datos)

    def _post(self, data):
        return self._client().post(ASISTENCIAS_URL, data, format="json")

    def _patch(self, asistencia, data, user=None):
        return self._client(user).patch(f"{ASISTENCIAS_URL}{asistencia.pk}/", data, format="json")

    def _payload(self, **kwargs):
        datos = {"empleado": self.empleado.pk, "turno": self.turno.pk, "fecha": DIA.isoformat()}
        datos.update(kwargs)
        return datos


class AsistenciaEstadoDerivadoTests(AsistenciaBase):
    """El servidor deriva ``estado``: sin entrada es ``falta``; con entrada,
    ``retardo`` si pasa la tolerancia y ``puntual`` si no. Solo ``justificada``
    se fija a mano."""

    def test_entrada_dentro_de_la_tolerancia_es_puntual(self):
        asistencia = self._asistencia(hora_entrada=_mx(DIA, 8, 5))

        self.assertEqual((asistencia.estado, asistencia.minutos_retardo), ("puntual", 0))

    def test_entrada_fuera_de_la_tolerancia_es_retardo(self):
        asistencia = self._asistencia(hora_entrada=_mx(DIA, 8, 12))

        # 12 minutos tarde menos 5 de tolerancia.
        self.assertEqual((asistencia.estado, asistencia.minutos_retardo), ("retardo", 7))

    def test_corregir_la_entrada_revierte_el_retardo(self):
        asistencia = self._asistencia(hora_entrada=_mx(DIA, 8, 30))
        self.assertEqual(asistencia.estado, "retardo")

        resp = self._patch(asistencia, {"hora_entrada": _mx(DIA, 7, 58).isoformat()})

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual((resp.json()["estado"], resp.json()["minutos_retardo"]), ("puntual", 0))

    def test_sin_entrada_es_falta(self):
        resp = self._post(self._payload())

        self.assertEqual(resp.status_code, 201, resp.content)
        body = resp.json()
        self.assertEqual(body["estado"], "falta")
        self.assertEqual(body["minutos_retardo"], 0)
        self.assertIsNone(body["horas_normales"])
        self.assertIsNone(body["horas_extra"])

    def test_quitar_la_entrada_la_vuelve_falta(self):
        asistencia = self._asistencia(hora_entrada=_mx(DIA, 8, 30))

        resp = self._patch(asistencia, {"hora_entrada": None})

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual((resp.json()["estado"], resp.json()["minutos_retardo"]), ("falta", 0))

    def test_un_estado_distinto_de_justificada_se_reemplaza_por_el_derivado(self):
        for enviado in ("falta", "puntual"):
            with self.subTest(enviado=enviado):
                resp = self._post(self._payload(
                    empleado=self._empleado(self.a, f"E-{enviado}").pk,
                    estado=enviado, hora_entrada=_mx(DIA, 8, 30).isoformat(),
                ))

                self.assertEqual(resp.status_code, 201, resp.content)
                self.assertEqual(resp.json()["estado"], "retardo")

    def test_justificada_se_conserva_y_se_quita_al_mandar_otro_estado(self):
        asistencia = self._asistencia()
        self.assertEqual(asistencia.estado, "falta")

        with self.subTest("se fija"):
            resp = self._patch(asistencia, {"estado": "justificada"})
            self.assertEqual(resp.json()["estado"], "justificada")

        with self.subTest("sobrevive a un cambio de horas"):
            resp = self._patch(asistencia, {"hora_entrada": _mx(DIA, 8, 20).isoformat()})
            self.assertEqual(resp.status_code, 200, resp.content)
            self.assertEqual(resp.json()["estado"], "justificada")
            # Los campos calculados se siguen calculando.
            self.assertEqual(resp.json()["minutos_retardo"], 15)

        with self.subTest("se quita"):
            resp = self._patch(asistencia, {"estado": "puntual"})
            self.assertEqual(resp.json()["estado"], "retardo")

    def test_horas_con_y_sin_salida(self):
        con_salida = self._asistencia(hora_entrada=_mx(DIA, 8, 0), hora_salida=_mx(DIA, 18, 0))
        sin_salida = self._asistencia(
            empleado=self._empleado(self.a, "E-002"), hora_entrada=_mx(DIA, 8, 0),
        )

        self.assertEqual((con_salida.horas_normales, con_salida.horas_extra), (Decimal("8.00"), Decimal("2.00")))
        self.assertEqual((sin_salida.horas_normales, sin_salida.horas_extra), (None, None))

    def test_los_campos_calculados_se_ignoran_en_la_entrada(self):
        resp = self._post(self._payload(
            hora_entrada=_mx(DIA, 8, 0).isoformat(), hora_salida=_mx(DIA, 17, 0).isoformat(),
            minutos_retardo=99, minutos_tolerancia=60, horas_normales="1.00", horas_extra="50.00",
        ))

        self.assertEqual(resp.status_code, 201, resp.content)
        body = resp.json()
        self.assertEqual(body["minutos_retardo"], 0)
        self.assertEqual(body["minutos_tolerancia"], 5)
        self.assertEqual((body["horas_normales"], body["horas_extra"]), ("8.00", "1.00"))


class AsistenciaValidacionTests(AsistenciaBase):
    def test_patch_de_la_entrada_se_compara_con_la_salida_guardada(self):
        asistencia = self._asistencia(hora_entrada=_mx(DIA, 8, 0), hora_salida=_mx(DIA, 12, 0))

        resp = self._patch(asistencia, {"hora_entrada": _mx(DIA, 13, 0).isoformat()})

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(
            resp.json(), {"hora_salida": ["La hora de salida debe ser posterior a la de entrada."]},
        )
        asistencia.refresh_from_db()
        self.assertEqual(asistencia.hora_entrada, _mx(DIA, 8, 0))

    def test_una_salida_sin_entrada_se_rechaza(self):
        with self.subTest("alta"):
            resp = self._post(self._payload(hora_salida=_mx(DIA, 17, 0).isoformat()))
            self.assertEqual(resp.status_code, 400, resp.content)
            self.assertEqual(
                resp.json(), {"hora_salida": ["No se puede registrar la salida sin una hora de entrada."]},
            )

        with self.subTest("patch sobre un registro sin entrada"):
            asistencia = self._asistencia()
            resp = self._patch(asistencia, {"hora_salida": _mx(DIA, 17, 0).isoformat()})
            self.assertEqual(resp.status_code, 400, resp.content)

    def test_una_hora_de_otro_dia_se_rechaza(self):
        with self.subTest("entrada"):
            resp = self._post(self._payload(hora_entrada=_mx(date(2026, 9, 27), 8, 0).isoformat()))
            self.assertEqual(resp.status_code, 400, resp.content)
            self.assertEqual(
                resp.json(),
                {"hora_entrada": ["La hora de entrada debe corresponder a la fecha de la asistencia."]},
            )

        with self.subTest("salida"):
            # Es también lo que causaba el desbordamiento de Decimal(4,2) en
            # Postgres: una salida días después de la entrada.
            resp = self._post(self._payload(
                hora_entrada=_mx(DIA, 8, 0).isoformat(),
                hora_salida=_mx(date(2026, 10, 3), 17, 0).isoformat(),
            ))
            self.assertEqual(resp.status_code, 400, resp.content)
            self.assertEqual(
                resp.json(),
                {"hora_salida": ["La hora de salida debe corresponder a la fecha de la asistencia."]},
            )

        with self.subTest("patch que solo cambia la fecha"):
            asistencia = self._asistencia(hora_entrada=_mx(DIA, 8, 0))
            resp = self._patch(asistencia, {"fecha": "2026-09-29"})
            self.assertEqual(resp.status_code, 400, resp.content)
            self.assertIn("hora_entrada", resp.json())

    def test_la_fecha_local_es_la_de_mexico_no_la_de_utc(self):
        # 23:30 del 28 en México es 05:30 del 29 en UTC: sigue siendo el 28.
        resp = self._post(self._payload(
            hora_entrada=_mx(DIA, 8, 0).isoformat(),
            hora_salida="2026-09-29T05:30:00Z",
        ))

        self.assertEqual(resp.status_code, 201, resp.content)


class AsistenciaChecadorTests(AsistenciaBase):
    def _entrada(self, **data):
        cuerpo = {"empleado_id": self.empleado.pk, "fecha": DIA.isoformat(), "hora": "2026-09-28 08:12:00"}
        cuerpo.update(data)
        return self._client().post(ENTRADA_URL, cuerpo, format="json")

    def _salida(self, **data):
        cuerpo = {"empleado_id": self.empleado.pk, "fecha": DIA.isoformat(), "hora": "2026-09-28 17:30:00"}
        cuerpo.update(data)
        return self._client().post(SALIDA_URL, cuerpo, format="json")

    # -- registrar_entrada -----------------------------------------------------------

    def test_registrar_entrada_crea_el_registro(self):
        resp = self._entrada()

        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        self.assertEqual((body["estado"], body["minutos_retardo"], body["turno"]), ("retardo", 7, self.turno.pk))

    def test_una_segunda_entrada_responde_409_sin_tocar_el_registro(self):
        self.assertEqual(self._entrada().status_code, 200)

        resp = self._entrada(hora="2026-09-28 07:55:00")

        self.assertEqual(resp.status_code, 409, resp.content)
        self.assertEqual(resp.json(), {"detail": MENSAJE_ENTRADA_DUPLICADA})
        asistencia = Asistencia.objects.get(empleado=self.empleado, fecha=DIA)
        self.assertEqual(asistencia.hora_entrada, _mx(DIA, 8, 12))

    def test_la_entrada_sobre_una_falta_registrada_responde_400(self):
        # #1333: la checada no reemplaza en silencio una falta; se corrige editando.
        falta = self._asistencia()
        self.assertEqual(falta.estado, "falta")

        resp = self._entrada(hora="2026-09-28 08:00:00")

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"detail": MENSAJE_FALTA_REGISTRADA})
        falta.refresh_from_db()
        self.assertEqual((falta.estado, falta.hora_entrada), ("falta", None))

    def test_una_creacion_concurrente_responde_409_y_no_500(self):
        # Simula la carrera: la revisión previa no ve el registro que otra
        # petición ya creó, y el INSERT choca con la constraint. SQLite sí
        # aplica la constraint única, así que se prueba la traducción; el
        # bloqueo con select_for_update solo se puede comprobar en Postgres.
        self._asistencia(hora_entrada=_mx(DIA, 8, 0))

        with patch("hr.api.views.AsistenciaViewSet._asistencia_del_dia", return_value=None):
            resp = self._entrada()

        self.assertEqual(resp.status_code, 409, resp.content)
        self.assertEqual(resp.json(), {"detail": MENSAJE_ENTRADA_DUPLICADA})

    # -- registrar_salida ------------------------------------------------------------

    def test_registrar_salida_calcula_las_horas(self):
        self._entrada(hora="2026-09-28 08:00:00")

        resp = self._salida(hora="2026-09-28 18:00:00")

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual((resp.json()["horas_normales"], resp.json()["horas_extra"]), ("8.00", "2.00"))

    def test_una_segunda_salida_responde_409_sin_tocar_el_registro(self):
        self._entrada()
        self.assertEqual(self._salida().status_code, 200)

        resp = self._salida(hora="2026-09-28 19:00:00")

        self.assertEqual(resp.status_code, 409, resp.content)
        self.assertEqual(resp.json(), {"detail": MENSAJE_SALIDA_DUPLICADA})
        asistencia = Asistencia.objects.get(empleado=self.empleado, fecha=DIA)
        self.assertEqual(asistencia.hora_salida, _mx(DIA, 17, 30))

    def test_salida_sin_registro_sigue_respondiendo_404(self):
        resp = self._salida()

        self.assertEqual(resp.status_code, 404, resp.content)
        self.assertEqual(resp.json(), {"detail": "No se encontró registro de entrada para esta fecha."})

    def test_salida_sobre_un_registro_sin_entrada_responde_400(self):
        self._asistencia()

        resp = self._salida()

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(
            resp.json(), {"detail": "No se puede registrar la salida: el registro no tiene hora de entrada."},
        )

    def test_salida_que_no_es_posterior_a_la_entrada_responde_400(self):
        self._entrada()

        for hora in ("2026-09-28 08:12:00", "2026-09-28 08:00:00"):
            with self.subTest(hora=hora):
                resp = self._salida(hora=hora)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(
                    resp.json(), {"detail": "La hora de salida debe ser posterior a la hora de entrada."},
                )
        self.assertIsNone(Asistencia.objects.get(empleado=self.empleado, fecha=DIA).hora_salida)

    # -- Validación común de las dos acciones ----------------------------------------

    def test_empleado_id_no_numerico_responde_400(self):
        for accion in (self._entrada, self._salida):
            for valor in ("abc", "3.5", True):
                with self.subTest(accion=accion.__name__, valor=valor):
                    resp = accion(empleado_id=valor)
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertIn("empleado_id", resp.json())

    def test_una_hora_de_otro_dia_responde_400_en_las_dos_acciones(self):
        esperado = {"detail": "La fecha de la hora (2026-09-27) no coincide con la fecha del registro (2026-09-28)."}

        resp = self._entrada(hora="2026-09-27 08:00:00")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), esperado)

        self._entrada()
        resp = self._salida(hora="2026-09-27 18:00:00")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), esperado)

    def test_despues_de_un_409_el_patch_corrige_entrada_y_salida(self):
        self._entrada()
        self._salida()
        self.assertEqual(self._entrada(hora="2026-09-28 07:59:00").status_code, 409)
        self.assertEqual(self._salida(hora="2026-09-28 17:00:00").status_code, 409)
        asistencia = Asistencia.objects.get(empleado=self.empleado, fecha=DIA)

        resp = self._patch(asistencia, {
            "hora_entrada": _mx(DIA, 7, 59).isoformat(), "hora_salida": _mx(DIA, 17, 0).isoformat(),
        })

        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        self.assertEqual((body["estado"], body["minutos_retardo"]), ("puntual", 0))
        self.assertEqual((body["horas_normales"], body["horas_extra"]), ("8.00", "1.02"))

    # -- Aislamiento por empresa -----------------------------------------------------

    def test_otra_empresa_sigue_viendo_404(self):
        asistencia = self._asistencia(hora_entrada=_mx(DIA, 8, 0))
        ajeno = self.b["usuario"]

        with self.subTest("detalle"):
            self.assertEqual(self._client(ajeno).get(f"{ASISTENCIAS_URL}{asistencia.pk}/").status_code, 404)
        with self.subTest("patch"):
            self.assertEqual(self._patch(asistencia, {"observaciones": "x"}, user=ajeno).status_code, 404)
        for url in (ENTRADA_URL, SALIDA_URL):
            with self.subTest(url=url):
                resp = self._client(ajeno).post(
                    url, {"empleado_id": self.empleado.pk, "fecha": DIA.isoformat(), "hora": "2026-09-28 08:00:00"},
                    format="json",
                )
                self.assertEqual(resp.status_code, 404, resp.content)
                self.assertEqual(resp.json(), {"detail": "Empleado no encontrado."})


MENSAJE_ENTRADA_TRAS_SALIDA = "La hora de entrada debe ser anterior a la hora de salida registrada."
MENSAJE_SALIDA_NO_POSTERIOR = "La hora de salida debe ser posterior a la de entrada."


class AsistenciaRevisionTests(AsistenciaBase):
    """Correcciones de la revisión de código del paquete de asistencias."""

    def _entrada(self, empleado=None, **data):
        cuerpo = {
            "empleado_id": (empleado or self.empleado).pk,
            "fecha": DIA.isoformat(),
            "hora": "2026-09-28 08:12:00",
        }
        cuerpo.update(data)
        return self._client().post(ENTRADA_URL, cuerpo, format="json")

    # -- 1. Registro existente con salida y sin entrada ------------------------------

    def test_entrada_en_o_despues_de_la_salida_guardada_responde_400(self):
        # Una fila así solo se crea por el ORM o datos previos: el serializer ya
        # rechaza una salida sin entrada. Sin entrada su estado derivado es
        # ``falta``, y esa guarda va antes (#1333): ninguna checada la reemplaza.
        asistencia = self._asistencia(hora_salida=_mx(DIA, 13, 0))
        resp = self._entrada(hora="2026-09-28 08:00:00")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"detail": MENSAJE_FALTA_REGISTRADA})
        # Justificada, la checada sí entra y la guarda de la salida es la que decide.
        Asistencia.objects.filter(pk=asistencia.pk).update(estado="justificada")

        for hora in ("2026-09-28 13:00:00", "2026-09-28 14:00:00"):
            with self.subTest(hora=hora):
                resp = self._entrada(hora=hora)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(resp.json(), {"detail": MENSAJE_ENTRADA_TRAS_SALIDA})
        asistencia.refresh_from_db()
        self.assertIsNone(asistencia.hora_entrada)

        resp = self._entrada(hora="2026-09-28 08:00:00")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual((resp.json()["horas_normales"], resp.json()["horas_extra"]), ("5.00", "0.00"))

    # -- 2. Invariantes del modelo (ruta del admin) -----------------------------------

    def test_clean_aplica_las_reglas_de_fecha_y_orden(self):
        base = {"empleado": self.empleado, "turno": self.turno, "fecha": DIA}
        casos = {
            "entrada de otro día": (
                {"hora_entrada": _mx(date(2026, 9, 27), 8, 0)},
                {"hora_entrada": ["La hora de entrada debe corresponder a la fecha de la asistencia."]},
            ),
            "salida de otro día": (
                {"hora_entrada": _mx(DIA, 8, 0), "hora_salida": _mx(date(2026, 10, 3), 17, 0)},
                {"hora_salida": ["La hora de salida debe corresponder a la fecha de la asistencia."]},
            ),
            "salida sin entrada": (
                {"hora_salida": _mx(DIA, 17, 0)},
                {"hora_salida": ["No se puede registrar la salida sin una hora de entrada."]},
            ),
            "turno de duración cero": (
                {"hora_entrada": _mx(DIA, 8, 0), "hora_salida": _mx(DIA, 8, 0)},
                {"hora_salida": [MENSAJE_SALIDA_NO_POSTERIOR]},
            ),
            "salida anterior": (
                {"hora_entrada": _mx(DIA, 8, 0), "hora_salida": _mx(DIA, 7, 0)},
                {"hora_salida": [MENSAJE_SALIDA_NO_POSTERIOR]},
            ),
        }
        for nombre, (horas, esperado) in casos.items():
            with self.subTest(nombre):
                with self.assertRaises(DjangoValidationError) as ctx:
                    Asistencia(**base, **horas).full_clean()
                self.assertEqual(ctx.exception.message_dict, esperado)

        with self.subTest("registro válido"):
            Asistencia(**base, hora_entrada=_mx(DIA, 8, 0), hora_salida=_mx(DIA, 17, 0)).full_clean()

    # -- 3. La checada libera la justificación ---------------------------------------

    def test_registrar_entrada_libera_una_justificacion_sin_entrada(self):
        for hora, esperado in (("2026-09-28 08:30:00", "retardo"), ("2026-09-28 08:00:00", "puntual")):
            with self.subTest(esperado=esperado):
                empleado = self._empleado(self.a, f"E-J-{esperado}")
                Empleado.objects.filter(pk=empleado.pk).update(turno=self.turno)
                justificada = self._asistencia(empleado=empleado, estado="justificada")
                self.assertEqual(justificada.estado, "justificada")

                resp = self._entrada(empleado=empleado, hora=hora)

                self.assertEqual(resp.status_code, 200, resp.content)
                self.assertEqual((resp.json()["id"], resp.json()["estado"]), (justificada.pk, esperado))

    def test_una_justificacion_por_patch_sigue_fija(self):
        asistencia = self._asistencia(hora_entrada=_mx(DIA, 8, 30))

        resp = self._patch(asistencia, {"estado": "justificada", "hora_entrada": _mx(DIA, 8, 40).isoformat()})

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual((resp.json()["estado"], resp.json()["minutos_retardo"]), ("justificada", 35))

    # -- 4. Creación concurrente contra una fila sin entrada -------------------------

    def test_creacion_concurrente_contra_una_falta_responde_400(self):
        # La fila rival es una falta capturada a mano: el INSERT choca, se relee
        # y, como en la ruta normal, la falta no se reemplaza (#1333).
        self._asistencia()

        with patch("hr.api.views.AsistenciaViewSet._asistencia_del_dia", return_value=None):
            resp = self._entrada()

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"detail": MENSAJE_FALTA_REGISTRADA})
        self.assertEqual(Asistencia.objects.filter(empleado=self.empleado, fecha=DIA).count(), 1)

    # -- 5. Turno de duración cero en el serializer ----------------------------------

    def test_patch_con_salida_igual_a_la_entrada_responde_400(self):
        asistencia = self._asistencia(hora_entrada=_mx(DIA, 8, 0))

        resp = self._patch(asistencia, {"hora_salida": _mx(DIA, 8, 0).isoformat()})

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"hora_salida": [MENSAJE_SALIDA_NO_POSTERIOR]})

    # -- 6. Llave del error al quitar la entrada -------------------------------------

    def test_quitar_solo_la_entrada_con_salida_guardada_reporta_en_hora_entrada(self):
        asistencia = self._asistencia(hora_entrada=_mx(DIA, 8, 0), hora_salida=_mx(DIA, 17, 0))

        resp = self._patch(asistencia, {"hora_entrada": None})

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(
            resp.json(),
            {"hora_entrada": ["No se puede quitar la hora de entrada mientras haya una hora de salida."]},
        )

    def test_quitar_entrada_y_salida_juntas_deja_falta(self):
        asistencia = self._asistencia(hora_entrada=_mx(DIA, 8, 0), hora_salida=_mx(DIA, 17, 0))

        resp = self._patch(asistencia, {"hora_entrada": None, "hora_salida": None})

        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        self.assertEqual(body["estado"], "falta")
        self.assertIsNone(body["horas_normales"])
        self.assertIsNone(body["horas_extra"])


CUERPO_UNICIDAD = {"non_field_errors": ["Los campos empleado, fecha deben formar un conjunto único."]}


class AsistenciaCarreraDeUnicidadTests(AsistenciaBase):
    """La carrera entre el alta/edición normal y otra escritura del mismo día.

    El validador de unicidad de DRF pasa, pero antes del INSERT/UPDATE otra
    petición (p. ej. ``registrar_entrada``) crea la fila de ``(empleado, fecha)``.
    La constraint lo detiene y el cliente recibe el mismo 400 del validador, no
    un 500.
    """

    def _perder_la_carrera(self, fecha):
        validate_original = AsistenciaSerializer.validate

        def validate_y_pierde_la_carrera(serializer, data):
            data = validate_original(serializer, data)
            self._asistencia(fecha=fecha, hora_entrada=_mx(fecha, 8, 0))
            return data

        return patch.object(AsistenciaSerializer, "validate", validate_y_pierde_la_carrera)

    def test_el_cuerpo_de_la_ruta_normal_es_el_esperado(self):
        # Ancla: la carrera debe devolver exactamente este cuerpo.
        self._asistencia()

        resp = self._post(self._payload())

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), CUERPO_UNICIDAD)

    def test_alta_que_pierde_la_carrera_responde_400_y_no_500(self):
        with self._perder_la_carrera(DIA):
            resp = self._post(self._payload())

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), CUERPO_UNICIDAD)
        self.assertEqual(Asistencia.objects.filter(empleado=self.empleado, fecha=DIA).count(), 1)

    def test_edicion_que_pierde_la_carrera_responde_400_y_no_500(self):
        otro_dia = date(2026, 9, 27)
        asistencia = self._asistencia(fecha=otro_dia)

        with self._perder_la_carrera(DIA):
            resp = self._patch(asistencia, {"fecha": DIA.isoformat()})

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), CUERPO_UNICIDAD)
        asistencia.refresh_from_db()
        self.assertEqual(asistencia.fecha, otro_dia)

    def test_otro_integrity_error_se_propaga(self):
        # Sin fila rival, un IntegrityError no es la colisión de unicidad: no se
        # disfraza de 400.
        with patch.object(Asistencia, "save", side_effect=IntegrityError("otra constraint")):
            with self.assertRaises(IntegrityError):
                self._post(self._payload())


class VacacionesEstadoApiTests(HrBase):
    """``estado`` es de solo lectura por API; editar/borrar respeta el estado.

    pendiente: edita y borra. aprobado: no edita, sí borra (única vía de
    anulación mientras no exista un estado ``cancelado``). rechazado: de solo
    lectura, tampoco se borra. Issue #264.
    """

    def _vacaciones(self, **kwargs):
        datos = {
            "empleado": self.empleado,
            "fecha_inicio": date(2026, 1, 1),
            "fecha_fin": date(2026, 1, 5),
            "dias_solicitados": 5,
        }
        datos.update(kwargs)
        return Vacaciones.objects.create(**datos)

    def _patch(self, obj, data, user=None):
        return self._client(user).patch(f"{VACACIONES_URL}{obj.pk}/", data, format="json")

    def _delete(self, obj, user=None):
        return self._client(user).delete(f"{VACACIONES_URL}{obj.pk}/")

    def test_patch_con_estado_lo_ignora(self):
        v = self._vacaciones()
        resp = self._patch(v, {"estado": "aprobado"})
        self.assertEqual(resp.status_code, 200, resp.content)
        v.refresh_from_db()
        self.assertEqual(v.estado, "pendiente")
        self.assertIsNone(v.autorizado_por_id)
        self.assertIsNone(v.fecha_aprobacion)

    def test_editar_pendiente_se_permite(self):
        v = self._vacaciones()
        resp = self._patch(v, {"dias_solicitados": 3})
        self.assertEqual(resp.status_code, 200, resp.content)
        v.refresh_from_db()
        self.assertEqual(v.dias_solicitados, 3)

    def test_editar_aprobado_devuelve_400_y_no_cambia(self):
        v = self._vacaciones(estado="aprobado")
        resp = self._patch(v, {"dias_solicitados": 1})
        self.assertEqual(resp.status_code, 400, resp.content)
        v.refresh_from_db()
        self.assertEqual(v.dias_solicitados, 5)

    def test_editar_rechazado_devuelve_400(self):
        v = self._vacaciones(estado="rechazado")
        resp = self._patch(v, {"dias_solicitados": 1})
        self.assertEqual(resp.status_code, 400, resp.content)

    def test_borrar_pendiente_204(self):
        resp = self._delete(self._vacaciones())
        self.assertEqual(resp.status_code, 204, resp.content)

    def test_borrar_aprobado_204(self):
        resp = self._delete(self._vacaciones(estado="aprobado"))
        self.assertEqual(resp.status_code, 204, resp.content)

    def test_borrar_rechazado_400_y_sigue_existiendo(self):
        v = self._vacaciones(estado="rechazado")
        resp = self._delete(v)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertTrue(Vacaciones.objects.filter(pk=v.pk).exists())

    def test_aprobar_y_rechazar_siguen_igual(self):
        v = self._vacaciones()
        resp = self._client().post(f"{VACACIONES_URL}{v.pk}/aprobar/")
        self.assertEqual(resp.status_code, 200, resp.content)
        v.refresh_from_db()
        self.assertEqual(v.estado, "aprobado")
        self.assertIsNotNone(v.autorizado_por_id)
        self.assertIsNotNone(v.fecha_aprobacion)

        v2 = self._vacaciones()
        resp = self._client().post(f"{VACACIONES_URL}{v2.pk}/rechazar/", {"motivo_rechazo": "no hay cobertura"})
        self.assertEqual(resp.status_code, 200, resp.content)
        v2.refresh_from_db()
        self.assertEqual(v2.estado, "rechazado")
        self.assertEqual(v2.motivo_rechazo, "no hay cobertura")

    def test_aprobar_y_rechazar_releen_el_estado_bajo_el_lock(self):
        # #1334: ``get_object`` la ve pendiente, pero otra petición ya la resolvió.
        for accion, resuelta in (("aprobar", "rechazado"), ("rechazar", "aprobado")):
            with self.subTest(accion=accion):
                v = self._vacaciones()
                obsoleta = Vacaciones.objects.get(pk=v.pk)
                Vacaciones.objects.filter(pk=v.pk).update(estado=resuelta)
                with patch("hr.api.views.VacacionesViewSet.get_object", return_value=obsoleta):
                    resp = self._client().post(f"{VACACIONES_URL}{v.pk}/{accion}/")
                self.assertEqual(resp.status_code, 400, resp.content)
                v.refresh_from_db()
                self.assertEqual(v.estado, resuelta)


class AvisosSolicitudesHrTests(HrBase):
    """#1318: el alta avisa a RH; aprobar/rechazar avisa a quien la capturó."""

    def test_alta_avisa_a_rh_y_resolucion_al_capturista(self):
        from unittest import mock

        capturista = Usuario.objects.create(username="cap@acme.test", email="cap@acme.test", empresa=self.a["empresa"])
        with mock.patch("notificaciones.services.notificacion_service.crear_notificacion_por_rol") as rh:
            with self.captureOnCommitCallbacks(execute=True):
                resp = self._client().post(VACACIONES_URL, {
                    "empleado": self.empleado.pk, "fecha_inicio": "2026-02-02",
                    "fecha_fin": "2026-02-04", "dias_solicitados": 3,
                }, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual((rh.call_count, rh.call_args.kwargs["clave_departamento"]), (1, "RH"))

        v = Vacaciones.objects.create(empleado=self.empleado, fecha_inicio=date(2026, 3, 2), fecha_fin=date(2026, 3, 3),
                                      dias_solicitados=2, solicitado_por=capturista)
        with mock.patch("notificaciones.services.notificacion_service.crear_notificacion_usuario") as avisar:
            resp = self._client().post(f"{VACACIONES_URL}{v.pk}/rechazar/", {"motivo_rechazo": "sin cobertura"})
            self.assertEqual(resp.status_code, 200, resp.content)
            self.assertEqual(avisar.call_args.args[1], capturista.pk)
            self.assertEqual(avisar.call_args.kwargs["data"]["motivo_rechazo"], "sin cobertura")
            # Quien la resuelve es el mismo capturista: sin aviso.
            propia = Vacaciones.objects.create(empleado=self.empleado, fecha_inicio=date(2026, 4, 1),
                                               fecha_fin=date(2026, 4, 1), dias_solicitados=1,
                                               solicitado_por=self.a["usuario"])
            self._client().post(f"{VACACIONES_URL}{propia.pk}/aprobar/")
            self.assertEqual(avisar.call_count, 1)


class PermisoAusenciaEstadoApiTests(HrBase):
    """Mismas reglas que ``VacacionesEstadoApiTests`` (Issue #264), aquí solo
    lo que no está ya cubierto por ser código idéntico entre ambos recursos."""

    def _permiso(self, **kwargs):
        datos = {
            "empleado": self.empleado,
            "fecha_inicio": date(2026, 1, 1),
            "fecha_fin": date(2026, 1, 2),
        }
        datos.update(kwargs)
        return PermisoAusencia.objects.create(**datos)

    def _patch(self, obj, data, user=None):
        return self._client(user).patch(f"{PERMISOS_URL}{obj.pk}/", data, format="json")

    def _delete(self, obj, user=None):
        return self._client(user).delete(f"{PERMISOS_URL}{obj.pk}/")

    def test_patch_con_estado_lo_ignora(self):
        p = self._permiso()
        resp = self._patch(p, {"estado": "aprobado"})
        self.assertEqual(resp.status_code, 200, resp.content)
        p.refresh_from_db()
        self.assertEqual(p.estado, "pendiente")

    def test_editar_aprobado_devuelve_400_y_no_cambia(self):
        p = self._permiso(estado="aprobado")
        resp = self._patch(p, {"motivo": "cambio"})
        self.assertEqual(resp.status_code, 400, resp.content)
        p.refresh_from_db()
        self.assertEqual(p.motivo, "")

    def test_borrar_pendiente_204(self):
        resp = self._delete(self._permiso())
        self.assertEqual(resp.status_code, 204, resp.content)

    def test_borrar_rechazado_400_y_sigue_existiendo(self):
        p = self._permiso(estado="rechazado")
        resp = self._delete(p)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertTrue(PermisoAusencia.objects.filter(pk=p.pk).exists())


class AprobarSolicitudesPermisoTests(HrBase):
    """#1319: aprobar/ y rechazar/ de vacaciones y permisos/ausencias exigen D-RH,
    el código con el que el frontend muestra los botones. Sin él, 403 y la
    solicitud sigue pendiente."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.sin_d_rh = Usuario.objects.create(
            username="lector@acme.test", email="lector@acme.test",
            empresa=cls.a["empresa"], sucursal_default=cls.a["sucursal"],
        )
        cls._dar_permisos(cls.sin_d_rh, cls.a["empresa"], "R-RH", "E-RH")

    def _solicitudes(self):
        return (
            (VACACIONES_URL, Vacaciones.objects.create(
                empleado=self.empleado, fecha_inicio=date(2026, 1, 1),
                fecha_fin=date(2026, 1, 5), dias_solicitados=5,
            )),
            (PERMISOS_URL, PermisoAusencia.objects.create(
                empleado=self.empleado, fecha_inicio=date(2026, 1, 1), fecha_fin=date(2026, 1, 2),
            )),
        )

    def test_sin_d_rh_aprobar_y_rechazar_devuelven_403(self):
        for url, obj in self._solicitudes():
            for accion in ("aprobar", "rechazar"):
                with self.subTest(url=url, accion=accion):
                    resp = self._client(self.sin_d_rh).post(f"{url}{obj.pk}/{accion}/")

                    self.assertEqual(resp.status_code, 403, resp.content)
                    obj.refresh_from_db()
                    self.assertEqual(obj.estado, "pendiente")

    def test_con_d_rh_aprueba(self):
        for url, obj in self._solicitudes():
            with self.subTest(url=url):
                resp = self._client().post(f"{url}{obj.pk}/aprobar/")

                self.assertEqual(resp.status_code, 200, resp.content)
                obj.refresh_from_db()
                self.assertEqual(obj.estado, "aprobado")


class SuperusuarioEmpresaActivaTests(HrBase):
    """#1314 (EC-798): el superusuario ve y escribe sólo en su empresa activa, como
    cualquier usuario; otra empresa es 404 y sin empresa no ve nada."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.root = Usuario.objects.create(
            username="root@x.test", email="root@x.test", is_superuser=True, empresa=cls.a["empresa"],
        )
        cls.empleado_b = cls._empleado(cls.b, "B-001")
        datos = {"fecha_inicio": date(2026, 1, 1), "fecha_fin": date(2026, 1, 5), "dias_solicitados": 5}
        cls.vac_a = Vacaciones.objects.create(empleado=cls.empleado, **datos)
        cls.vac_b = Vacaciones.objects.create(empleado=cls.empleado_b, **datos)

    def test_listado_y_detalle_solo_de_la_empresa_activa(self):
        resp = self._client(self.root).get(VACACIONES_URL)

        self.assertEqual(resp.status_code, 200, resp.content)
        filas = resp.json()
        filas = filas.get("results", filas) if isinstance(filas, dict) else filas
        self.assertEqual([f["id"] for f in filas], [self.vac_a.pk])
        self.assertEqual(self._client(self.root).get(f"{VACACIONES_URL}{self.vac_b.pk}/").status_code, 404)

    def test_no_aprueba_solicitudes_de_otra_empresa(self):
        resp = self._client(self.root).post(f"{VACACIONES_URL}{self.vac_b.pk}/aprobar/")

        self.assertEqual(resp.status_code, 404, resp.content)
        self.vac_b.refresh_from_db()
        self.assertEqual(self.vac_b.estado, "pendiente")

    def test_dashboard_solo_cuenta_la_empresa_activa(self):
        resp = self._client(self.root).get("/api/v1/hr/dashboard/")

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["vacaciones_pendientes"], 1)

    def test_sin_empresa_no_ve_nada(self):
        root = Usuario.objects.create(username="root2@x.test", email="root2@x.test", is_superuser=True)

        resp = self._client(root).get(VACACIONES_URL)

        self.assertEqual(resp.status_code, 200, resp.content)
        filas = resp.json()
        self.assertEqual(filas.get("results", filas) if isinstance(filas, dict) else filas, [])
        self.assertEqual(self._client(root).get("/api/v1/hr/dashboard/").status_code, 403)


class NominaCoherenciaYFechasTests(NominaBase):
    """#398 empresa/sucursal/empleado coherentes (también superusuario), #399
    sucursal = la del empleado, #404 fechas no-string en generar_periodo → 400."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.root = Usuario.objects.create(
            username="root", email="root@x.test", is_superuser=True, empresa=cls.a["empresa"],
        )
        cls.gdl = Sucursal.objects.create(empresa=cls.a["empresa"], codigo="GDL", nombre="Guadalajara")
        cls.empleado_b = cls._empleado(cls.b, "B-001")

    def test_superusuario_no_mezcla_empresas(self):
        resp = self._post(self._payload(sucursal=self.b["sucursal"].pk, empleado=self.empleado_b.pk), user=self.root)

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(set(resp.json()), {"sucursal", "empleado"})
        self.assertFalse(Nomina.objects.exists())

    def test_sucursal_distinta_a_la_del_empleado_se_rechaza(self):
        for user in (None, self.root):
            with self.subTest(superusuario=user is not None):
                resp = self._post(self._payload(sucursal=self.gdl.pk), user=user)

                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn("sucursal", resp.json())

    def test_patch_no_mueve_la_sucursal(self):
        nomina = self._nomina()

        resp = self._patch(nomina, {"sucursal": self.gdl.pk})

        self.assertEqual(resp.status_code, 400, resp.content)
        nomina.refresh_from_db()
        self.assertEqual(nomina.sucursal_id, self.a["sucursal"].pk)

    def test_alta_coherente_sigue_funcionando(self):
        self.assertEqual(self._post(self._payload()).status_code, 201)

    def test_generar_periodo_con_fecha_no_string_responde_400(self):
        for campo, valor in (("periodo_inicio", 20260901), ("periodo_fin", ["2026-09-15"]), ("fecha_pago", True)):
            with self.subTest(campo=campo):
                body = {"periodo_inicio": "2026-09-01", "periodo_fin": "2026-09-15", "sucursal_id": self.a["sucursal"].pk}
                body[campo] = valor

                resp = self._client().post(GENERAR_PERIODO_URL, body, format="json")

                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn(campo, resp.json())


class NominaReglasTests(NominaBase):
    """#400 ciclo de vida, #401 permisos, #402 ingreso/baja y contrato, #403 días reales."""

    def _sin_permisos(self, *claves):
        user = Usuario.objects.create(username=f"u-{len(claves)}-{'-'.join(claves) or 'nada'}",
                                      email=f"{'-'.join(claves) or 'nada'}@acme.test", empresa=self.a["empresa"])
        if claves:
            self._dar_permisos(user, self.a["empresa"], *claves)
        return user

    def _con_percepcion(self, monto="1000.00", **kwargs):
        nomina = self._nomina(**kwargs)
        NominaDetalle.objects.create(nomina=nomina, codigo="PER001", concepto="Salario", tipo="percepcion", monto=Decimal(monto))
        nomina._recalcular_totales()
        return nomina

    # --- #401 -------------------------------------------------------------

    def test_permisos_por_accion(self):
        nomina = self._con_percepcion()
        nada, lectura, edicion = self._sin_permisos(), self._sin_permisos("R-RH"), self._sin_permisos("R-RH", "E-RH")

        self.assertEqual(self._client(nada).get(NOMINAS_URL).status_code, 403)
        self.assertEqual(self._client(lectura).get(NOMINAS_URL).status_code, 200)
        self.assertEqual(self._post(self._payload(periodo_inicio="2026-08-01", periodo_fin="2026-08-15"), user=lectura).status_code, 403)
        self.assertEqual(self._patch(nomina, {"observaciones": "ok"}, user=edicion).status_code, 200)
        # Pagar, cancelar y borrar requieren D-RH.
        self.assertEqual(self._patch(nomina, {"estado": "cancelada"}, user=edicion).status_code, 403)
        self.assertEqual(self._client(edicion).delete(f"{NOMINAS_URL}{nomina.pk}/").status_code, 403)
        nomina.refresh_from_db()
        self.assertEqual(nomina.estado, "pendiente")

    # --- #400 -------------------------------------------------------------

    def test_pagar_exige_fecha_pago_y_neto_positivo(self):
        sin_fecha = self._con_percepcion()
        self.assertIn("fecha_pago", self._patch(sin_fecha, {"estado": "pagada"}).json())

        en_cero = self._nomina(empleado=self._empleado(self.a, "E-0"))
        resp = self._patch(en_cero, {"estado": "pagada", "fecha_pago": INICIO.isoformat()})
        self.assertEqual(resp.status_code, 400, resp.content)

        resp = self._patch(sin_fecha, {"estado": "pagada", "fecha_pago": FIN.isoformat()})
        self.assertEqual(resp.status_code, 200, resp.content)

    def test_pagada_es_terminal(self):
        pagada = self._con_percepcion(estado="pagada", fecha_pago=FIN)

        for body in ({"estado": "pendiente"}, {"observaciones": "x"}, {"detalles": [_linea(monto="5.00")]}):
            with self.subTest(body=list(body)):
                self.assertEqual(self._patch(pagada, body).status_code, 400)
        self.assertEqual(self._client().delete(f"{NOMINAS_URL}{pagada.pk}/").status_code, 400)
        self.assertTrue(Nomina.objects.filter(pk=pagada.pk, estado="pagada").exists())

    # --- #402 / #403 -----------------------------------------------------------

    def _generar(self, inicio="2026-09-01", fin="2026-09-15"):
        resp = self._client().post(
            GENERAR_PERIODO_URL, {"periodo_inicio": inicio, "periodo_fin": fin, "sucursal_id": self.a["sucursal"].pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        return {n.empleado_id: n for n in Nomina.objects.filter(pk__in=resp.json()["ids"])}

    def test_generar_periodo_paga_dias_reales_y_proporcionales(self):
        Contrato.objects.create(empleado=self.empleado, fecha_inicio=date(2026, 1, 1), salario=Decimal("3000.00"))
        ingreso = self._empleado(self.a, "E-ING")
        Empleado.objects.filter(pk=ingreso.pk).update(fecha_ingreso=date(2026, 9, 11))
        Contrato.objects.create(empleado=ingreso, fecha_inicio=date(2026, 9, 11), salario=Decimal("3000.00"))
        baja = self._empleado(self.a, "E-BAJA")
        Empleado.objects.filter(pk=baja.pk).update(activo=False, fecha_baja=date(2026, 9, 10))
        Contrato.objects.create(empleado=baja, fecha_inicio=date(2026, 1, 1), salario=Decimal("3000.00"))
        futuro = self._empleado(self.a, "E-FUT")
        Empleado.objects.filter(pk=futuro.pk).update(fecha_ingreso=date(2027, 1, 1))

        nominas = self._generar()

        self.assertNotIn(futuro.pk, nominas)
        self.assertEqual(nominas[self.empleado.pk].dias_pagados, 15)
        self.assertEqual(nominas[ingreso.pk].dias_pagados, 5)
        self.assertEqual(nominas[baja.pk].dias_pagados, 10)
        # 3000 / 30 = 100 por día.
        self.assertEqual(nominas[baja.pk].total_percepciones, Decimal("1000.00"))

    def test_generar_periodo_usa_el_contrato_que_cubre_el_periodo(self):
        Contrato.objects.create(empleado=self.empleado, fecha_inicio=date(2026, 12, 1), salario=Decimal("9000.00"))

        nomina = self._generar()[self.empleado.pk]

        self.assertNotEqual(nomina.salario_base, Decimal("9000.00"))

    def test_generar_periodo_de_un_mes_paga_sus_dias(self):
        Contrato.objects.create(empleado=self.empleado, fecha_inicio=date(2026, 1, 1), salario=Decimal("3000.00"))

        nomina = self._generar("2026-09-01", "2026-09-30")[self.empleado.pk]

        self.assertEqual(nomina.dias_pagados, 30)
        self.assertEqual(nomina.total_percepciones, Decimal("3000.00"))

    def test_generar_periodo_rechaza_traslape(self):
        self._nomina(periodo_inicio=date(2026, 9, 10), periodo_fin=date(2026, 9, 20))

        resp = self._client().post(
            GENERAR_PERIODO_URL,
            {"periodo_inicio": "2026-09-01", "periodo_fin": "2026-09-15", "sucursal_id": self.a["sucursal"].pk},
            format="json",
        )

        # Mismo 409 que el periodo duplicado de generar_periodo.
        self.assertEqual(resp.status_code, 409, resp.content)


# --- EC-1036: selectores ligeros y nombres resueltos en las respuestas de RH ---

EMPLEADOS_SELECTOR_URL = "/api/v1/hr/empleados/selector/"
PUESTOS_SELECTOR_URL = "/api/v1/hr/puestos/selector/"
LLAVES_EMPLEADO_SELECTOR = {
    "id", "numero_empleado", "nombre", "apellido_paterno", "apellido_materno", "nombre_completo",
    "activo", "sucursal", "departamento", "puesto", "turno",
}
# Valores sensibles que se le ponen al empleado: ninguno debe salir del selector.
DATOS_SENSIBLES = {
    "curp": "PEPJ800101HNLRRN09", "rfc": "PEPJ800101AB1", "nss": "12345678901",
    "clabe": "012345678901234567", "cuenta_bancaria": "1234567890", "banco": "Banco Secreto",
    "tipo_sangre": "O+", "alergias": "Alergia secreta", "enfermedades_cronicas": "Padecimiento secreto",
    "telefono": "8110000000", "email": "privado@acme.test", "calle": "Calle Secreta",
}


def _filas(resp):
    datos = resp.json()
    return datos["results"] if isinstance(datos, dict) else datos


class _ConsultasMixin:
    def _consultas(self, url, user=None):
        client = self._client(user)
        # La primera petición también lee ``user.empresa``, que queda en caché en el
        # usuario de ``force_authenticate``: no es del endpoint ni crece con las filas.
        client.get(url)
        with CaptureQueriesContext(connection) as consultas:
            resp = client.get(url)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp, len(consultas)


class EmpleadoSelectorTests(_ConsultasMixin, HrBase):
    """``empleados/selector/``: contrato de EC-886, empresa activa y sin datos sensibles."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        Empleado.objects.filter(pk=cls.empleado.pk).update(apellido_materno="López", **DATOS_SENSIBLES)
        cls.turno = Turno.objects.create(
            empresa=cls.a["empresa"], nombre="Matutino", hora_entrada=time(8), hora_salida=time(16),
        )
        cls.otra_sucursal = Sucursal.objects.create(empresa=cls.a["empresa"], codigo="GDL", nombre="Guadalajara")
        cls.inactivo = cls._empleado(cls.a, "E-002")
        Empleado.objects.filter(pk=cls.inactivo.pk).update(nombre="Rosa", activo=False, turno=cls.turno)
        cls.en_gdl = cls._empleado(cls.a, "E-003")
        Empleado.objects.filter(pk=cls.en_gdl.pk).update(nombre="Luis", apellido_paterno="Zamora", sucursal=cls.otra_sucursal)
        cls.de_b = cls._empleado(cls.b, "B-001")
        # #1932: el filtro ``sucursal`` solo acepta las sucursales del usuario.
        cls.a["usuario"].sucursales.add(cls.a["sucursal"], cls.otra_sucursal)

    def test_solo_la_empresa_activa_y_paginado(self):
        resp = self._client().get(EMPLEADOS_SELECTOR_URL)

        self.assertEqual(resp.status_code, 200, resp.content)
        datos = resp.json()
        self.assertEqual(set(datos), {"count", "next", "previous", "results"})
        # Sin ``activo``, sólo activos; orden: apellido_paterno, nombre, id.
        self.assertEqual(datos["count"], 2)
        self.assertEqual([f["id"] for f in datos["results"]], [self.empleado.pk, self.en_gdl.pk])

    def test_sin_empresa_no_ve_nada(self):
        sin_empresa = Usuario.objects.create(username="nadie@x.test", email="nadie@x.test", is_superuser=True)

        resp = self._client(sin_empresa).get(EMPLEADOS_SELECTOR_URL)

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["count"], 0)

    def test_campos_sin_datos_sensibles(self):
        resp = self._client().get(f"{EMPLEADOS_SELECTOR_URL}?ids={self.empleado.pk}")

        fila = _filas(resp)[0]
        self.assertEqual(set(fila), LLAVES_EMPLEADO_SELECTOR)
        self.assertEqual(fila, {
            "id": self.empleado.pk, "numero_empleado": "E-001", "nombre": "Empleado E-001",
            "apellido_paterno": "Pérez", "apellido_materno": "López",
            "nombre_completo": "Empleado E-001 Pérez López", "activo": True,
            "sucursal": self.a["sucursal"].pk, "departamento": self.a["departamento"].pk,
            "puesto": self.a["puesto"].pk, "turno": None,
        })
        texto = resp.content.decode()
        for valor in DATOS_SENSIBLES.values():
            self.assertNotIn(valor, texto)

    def test_q_busca_nombre_apellidos_y_numero_por_palabras(self):
        casos = {
            "rosa": [self.inactivo.pk],
            "zamora": [self.en_gdl.pk],
            "lópez": [self.empleado.pk],
            "E-00": [self.empleado.pk, self.inactivo.pk, self.en_gdl.pk],
            "luis zamora": [self.en_gdl.pk],
            "luis pérez": [],
        }
        for q, esperados in casos.items():
            with self.subTest(q=q):
                resp = self._client().get(EMPLEADOS_SELECTOR_URL, {"q": q, "activo": "todos"})
                self.assertEqual([f["id"] for f in _filas(resp)], esperados)

    def test_q_no_busca_en_curp_rfc_ni_nss(self):
        for campo in ("curp", "rfc", "nss"):
            with self.subTest(campo=campo):
                resp = self._client().get(EMPLEADOS_SELECTOR_URL, {"q": DATOS_SENSIBLES[campo], "activo": "todos"})
                self.assertEqual(resp.json()["count"], 0)

    def test_filtros_activo_y_sucursal(self):
        casos = {
            "": [self.empleado.pk, self.en_gdl.pk],
            "activo=true": [self.empleado.pk, self.en_gdl.pk],
            "activo=1": [self.empleado.pk, self.en_gdl.pk],
            "activo=false": [self.inactivo.pk],
            "activo=0": [self.inactivo.pk],
            "activo=todos": [self.empleado.pk, self.inactivo.pk, self.en_gdl.pk],
            "activo=TODOS": [self.empleado.pk, self.inactivo.pk, self.en_gdl.pk],
            f"activo=todos&sucursal={self.a['sucursal'].pk}": [self.empleado.pk, self.inactivo.pk],
            f"sucursal={self.otra_sucursal.pk}": [self.en_gdl.pk],
            f"activo=true&sucursal={self.a['sucursal'].pk}": [self.empleado.pk],
            # #1671: varias sucursales, separadas por comas o con el parámetro repetido.
            f"activo=todos&sucursal={self.a['sucursal'].pk},{self.otra_sucursal.pk}": [
                self.empleado.pk, self.inactivo.pk, self.en_gdl.pk,
            ],
            f"sucursal={self.a['sucursal'].pk}&sucursal={self.otra_sucursal.pk}": [self.empleado.pk, self.en_gdl.pk],
        }
        for params, esperados in casos.items():
            with self.subTest(params=params):
                resp = self._client().get(f"{EMPLEADOS_SELECTOR_URL}?{params}")
                self.assertEqual([f["id"] for f in _filas(resp)], esperados)

    def test_sucursal_con_varios_ids_valida_cada_uno(self):
        """#1671: las reglas de ``?ids=``; inválida es 400 también con ``ids`` y no suma consultas."""
        for valor, mensaje in (
            ("1,abc", "Debe ser un entero válido."), ("1,", "Debe ser un entero válido."),
            ("1,0", "Debe ser un entero mayor a 0."), (",".join(["1"] * 501), "Máximo 500 ids."),
        ):
            with self.subTest(sucursal=valor[:20]):
                resp = self._client().get(EMPLEADOS_SELECTOR_URL, {"sucursal": valor})
                self.assertEqual((resp.status_code, resp.json()), (400, {"sucursal": [mensaje]}))
        resp = self._client().get(EMPLEADOS_SELECTOR_URL, {"ids": self.empleado.pk, "sucursal": "1,x"})
        self.assertEqual(resp.status_code, 400, resp.content)
        resp = self._client().get(EMPLEADOS_SELECTOR_URL, {"sucursal": ",".join([str(self.otra_sucursal.pk)] * 500)})
        self.assertEqual([f["id"] for f in _filas(resp)], [self.en_gdl.pk])

        _, una = self._consultas(f"{EMPLEADOS_SELECTOR_URL}?sucursal={self.a['sucursal'].pk}")
        _, varias = self._consultas(f"{EMPLEADOS_SELECTOR_URL}?sucursal={self.a['sucursal'].pk},{self.otra_sucursal.pk}")
        self.assertEqual(una, varias)

    def test_sucursal_ajena_al_usuario_es_400(self):
        """#1932: quien no es superusuario ni admin de empresa solo filtra por sus
        sucursales (M2M y ``sucursal_default``) de la empresa activa; otra, aunque sea
        de su empresa, es 400 en ``sucursal``, como stock digital. Sin el parámetro
        sigue siendo toda la empresa. Admin y superusuario no cambian: una sucursal de
        otra empresa no amplía nada."""
        self.a["usuario"].sucursales.remove(self.otra_sucursal)
        error = (400, {"sucursal": ["No es una sucursal de tu empresa a la que tengas acceso."]})
        for valor in (
            self.otra_sucursal.pk, self.b["sucursal"].pk, f"{self.a['sucursal'].pk},{self.otra_sucursal.pk}",
        ):
            for extra in ({}, {"ids": self.empleado.pk}, {"limit": "all"}):
                with self.subTest(sucursal=valor, **extra):
                    resp = self._client().get(EMPLEADOS_SELECTOR_URL, {"sucursal": valor, **extra})
                    self.assertEqual((resp.status_code, resp.json()), error)
        # La ``sucursal_default`` cuenta aunque no esté en el M2M.
        self.a["usuario"].sucursales.clear()
        resp = self._client().get(EMPLEADOS_SELECTOR_URL, {"sucursal": self.a["sucursal"].pk})
        self.assertEqual([f["id"] for f in _filas(resp)], [self.empleado.pk])
        resp = self._client().get(EMPLEADOS_SELECTOR_URL)
        self.assertEqual({f["id"] for f in _filas(resp)}, {self.empleado.pk, self.en_gdl.pk})

        admin = Usuario.objects.create(
            username="admin-1932@x.test", email="admin-1932@x.test", empresa=self.a["empresa"], is_admin_empresa=True,
        )
        superusuario = Usuario.objects.create(
            username="super-1932@x.test", email="super-1932@x.test", empresa=self.a["empresa"], is_superuser=True,
        )
        for user in (admin, superusuario):
            for valor, esperados in (
                (self.otra_sucursal.pk, [self.en_gdl.pk]),
                (f"{self.b['sucursal'].pk},{self.otra_sucursal.pk}", [self.en_gdl.pk]),
                (self.b["sucursal"].pk, []),
            ):
                with self.subTest(user=user.username, sucursal=valor):
                    resp = self._client(user).get(EMPLEADOS_SELECTOR_URL, {"sucursal": valor})
                    self.assertEqual([f["id"] for f in _filas(resp)], esperados)

    def test_esquema_de_sucursal(self):
        esquema = SchemaGenerator().get_schema(request=None, public=True)
        parametros = {p["name"]: p for p in esquema["paths"][EMPLEADOS_SELECTOR_URL]["get"]["parameters"]}
        self.assertEqual(parametros["sucursal"]["schema"], {"type": "string"})
        self.assertIn("sucursal=1,3", parametros["sucursal"]["description"])

    def test_ids_ignora_q_y_filtros_pero_no_la_empresa(self):
        resp = self._client().get(
            EMPLEADOS_SELECTOR_URL,
            {"ids": f"{self.inactivo.pk},{self.de_b.pk}", "q": "zzz", "activo": "true"},
        )

        self.assertEqual([f["id"] for f in _filas(resp)], [self.inactivo.pk])
        self.assertEqual(_filas(resp)[0]["turno"], self.turno.pk)

    def test_limit_y_offset(self):
        resp = self._client().get(EMPLEADOS_SELECTOR_URL, {"limit": 1, "offset": 1, "activo": "todos"})

        datos = resp.json()
        self.assertEqual(datos["count"], 3)
        self.assertEqual([f["id"] for f in datos["results"]], [self.inactivo.pk])
        self.assertIsNotNone(datos["next"])

    def test_parametros_invalidos_son_400(self):
        for params, clave in (
            ({"limit": "abc"}, "limit"), ({"offset": "-1"}, "offset"), ({"ids": "1,,2"}, "ids"),
            ({"activo": "quizas"}, "activo"), ({"activo": "todo"}, "activo"), ({"sucursal": "abc"}, "sucursal"), ({"sucursal": "0"}, "sucursal"),
            ({"q": "a\x00b"}, "q"),
        ):
            with self.subTest(params=params):
                resp = self._client().get(EMPLEADOS_SELECTOR_URL, params)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn(clave, resp.json())

    def test_consultas_constantes(self):
        _, antes = self._consultas(EMPLEADOS_SELECTOR_URL)
        for i in range(5):
            self._empleado(self.a, f"E-1{i}")

        resp, despues = self._consultas(EMPLEADOS_SELECTOR_URL)

        self.assertEqual(resp.json()["count"], 7)  # los activos
        self.assertEqual(antes, despues)


class PuestoSelectorTests(_ConsultasMixin, HrBase):
    """``puestos/selector/``: contrato de EC-886, sin ``descripcion`` ni ``salario_base``."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.area = Area.objects.create(departamento=cls.a["departamento"], nombre="Bordado")
        Puesto.objects.filter(pk=cls.a["puesto"].pk).update(
            descripcion="Descripción larga del puesto", salario_base=Decimal("12345.67"),
        )
        cls.supervisor = Puesto.objects.create(
            empresa=cls.a["empresa"], nombre="Supervisor", area=cls.area, activo=False,
        )

    def test_campos_y_empresa_activa(self):
        resp = self._client().get(PUESTOS_SELECTOR_URL, {"activo": "todos"})

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["count"], 2)
        self.assertEqual(_filas(resp), [
            {"id": self.a["puesto"].pk, "nombre": "Operador", "area": None, "area_nombre": None, "activo": True},
            {"id": self.supervisor.pk, "nombre": "Supervisor", "area": self.area.pk, "area_nombre": "Bordado", "activo": False},
        ])
        self.assertNotIn("12345.67", resp.content.decode())
        self.assertNotIn("Descripción larga", resp.content.decode())

    def test_q_ids_y_activo(self):
        casos = (
            ({}, [self.a["puesto"].pk]),  # sólo activos por defecto
            ({"q": "super"}, []),
            ({"q": "super", "activo": "todos"}, [self.supervisor.pk]),
            ({"activo": "true"}, [self.a["puesto"].pk]),
            ({"activo": "false"}, [self.supervisor.pk]),
            ({"activo": "todos"}, [self.a["puesto"].pk, self.supervisor.pk]),
            ({"ids": f"{self.supervisor.pk},{self.b['puesto'].pk}", "q": "zzz"}, [self.supervisor.pk]),
        )
        for params, esperados in casos:
            with self.subTest(params=params):
                resp = self._client().get(PUESTOS_SELECTOR_URL, params)
                self.assertEqual([f["id"] for f in _filas(resp)], esperados)

    def test_parametros_invalidos_son_400(self):
        for params in ({"limit": "0"}, {"activo": "x"}, {"ids": "a"}):
            with self.subTest(params=params):
                resp = self._client().get(PUESTOS_SELECTOR_URL, params)
                self.assertEqual(resp.status_code, 400)
                self.assertIn(next(iter(params)), resp.json())

    def test_consultas_constantes(self):
        _, antes = self._consultas(PUESTOS_SELECTOR_URL)
        for i in range(5):
            Puesto.objects.create(empresa=self.a["empresa"], nombre=f"Puesto {i}", area=self.area)

        resp, despues = self._consultas(PUESTOS_SELECTOR_URL)

        self.assertEqual(resp.json()["count"], 6)  # los activos
        self.assertEqual(antes, despues)


class SelectorPadronCompletoTests(_ConsultasMixin, HrBase):
    """#1670: ``limit=all`` en ``empleados/selector/`` y ``puestos/selector/`` regresa el
    padrón completo en una página y una consulta, con los mismos filtros. Un ``limit``
    numérico y los demás selectores (EC-886) siguen igual: 50 por defecto, máx. 500."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        a = cls.a
        cls.gdl = Sucursal.objects.create(empresa=a["empresa"], codigo="GDL", nombre="Guadalajara")
        Empleado.objects.bulk_create([
            Empleado(
                empresa=a["empresa"], sucursal=a["sucursal"] if i % 2 else cls.gdl, departamento=a["departamento"],
                puesto=a["puesto"], numero_empleado=f"P-{i:04d}", nombre=f"Persona {i}",
                apellido_paterno="Zamora" if i % 3 == 0 else "Pérez", activo=i % 10 != 0, fecha_ingreso=date(2025, 1, 6),
            ) for i in range(600)
        ])
        Puesto.objects.bulk_create([
            Puesto(empresa=a["empresa"], nombre=f"Puesto {i:03d}", activo=i % 10 != 0) for i in range(600)
        ])
        cls._empleado(cls.b, "B-001")
        Puesto.objects.create(empresa=cls.b["empresa"], nombre="Puesto de globex")
        a["usuario"].sucursales.add(a["sucursal"], cls.gdl)  # #1932

    def _ids(self, url, params, user=None):
        resp = self._client(user).get(url, params)
        self.assertEqual(resp.status_code, 200, resp.content)
        datos = resp.json()
        self.assertEqual((datos["count"], datos["next"], datos["previous"]), (len(datos["results"]), None, None))
        return [fila["id"] for fila in datos["results"]]

    def _esperados(self, modelo, orden, **filtros):
        return list(modelo.objects.filter(empresa=self.a["empresa"], **filtros).order_by(*orden).values_list("id", flat=True))

    def test_limit_all_regresa_todo_en_una_pagina_y_una_consulta(self):
        for url, modelo, orden in (
            (EMPLEADOS_SELECTOR_URL, Empleado, ("apellido_paterno", "nombre", "id")),
            (PUESTOS_SELECTOR_URL, Puesto, ("nombre", "id")),
        ):
            activos = self._esperados(modelo, orden, activo=True)
            self.assertEqual(len(activos), 541)
            for valor in ("all", "ALL", " All "):
                with self.subTest(url=url, limit=valor):
                    self.assertEqual(self._ids(url, {"limit": valor}), activos)
            with self.subTest(url=url, offset="0"):
                self.assertEqual(self._ids(url, {"limit": "all", "offset": "0"}), activos)
            with self.subTest(url=url, consultas=True):
                # Las mismas filas y orden que encadenar páginas de 500 (2 consultas cada una).
                paginas = [self._client().get(url, {"limit": 500, "offset": o}).json()["results"] for o in (0, 500)]
                self.assertEqual([f["id"] for pagina in paginas for f in pagina], activos)
                resp, consultas = self._consultas(f"{url}?limit=all")
                self.assertEqual((len(resp.json()["results"]), consultas), (541, 2))  # permiso (EC-1150) y página

    def test_limit_all_aplica_los_filtros_y_la_empresa(self):
        orden = ("apellido_paterno", "nombre", "id")
        p_0003 = Empleado.objects.get(empresa=self.a["empresa"], numero_empleado="P-0003")
        casos = (
            ({"activo": "todos"}, self._esperados(Empleado, orden)),
            ({"activo": "false"}, self._esperados(Empleado, orden, activo=False)),
            ({"sucursal": self.gdl.pk}, self._esperados(Empleado, orden, activo=True, sucursal=self.gdl)),
            ({"q": "zamora"}, self._esperados(Empleado, orden, activo=True, apellido_paterno="Zamora")),
            ({"ids": f"{p_0003.pk},{self.empleado.pk}", "q": "zzz"}, [self.empleado.pk, p_0003.pk]),  # Pérez, Zamora
        )
        for params, esperados in casos:
            with self.subTest(params=params):
                self.assertEqual(self._ids(EMPLEADOS_SELECTOR_URL, {"limit": "all", **params}), esperados)
        self.assertEqual(len(self._ids(EMPLEADOS_SELECTOR_URL, {"limit": "all", "activo": "todos"})), 601)
        self.assertEqual(
            self._ids(PUESTOS_SELECTOR_URL, {"limit": "all", "q": "Puesto 00", "activo": "todos"}),
            self._esperados(Puesto, ("nombre", "id"), nombre__startswith="Puesto 00"),
        )
        sin_empresa = Usuario.objects.create(username="nadie@x.test", email="nadie@x.test", is_superuser=True)
        self.assertEqual(self._ids(EMPLEADOS_SELECTOR_URL, {"limit": "all"}, sin_empresa), [])

    def test_limit_all_tiene_tope_y_no_recorta_en_silencio(self):
        """#1933: con más de ``TOPE_TODOS`` filas, ``limit=all`` es 400 en ``limit`` (nunca
        una lista incompleta); hasta el tope, igual que antes y en una consulta."""
        from unittest import mock

        from nucleo.selectores import PaginacionSelectorPadron

        self.assertEqual(PaginacionSelectorPadron.TOPE_TODOS, 5000)
        with mock.patch.object(PaginacionSelectorPadron, "TOPE_TODOS", 601):
            self.assertEqual(len(self._ids(EMPLEADOS_SELECTOR_URL, {"limit": "all", "activo": "todos"})), 601)
            _, consultas = self._consultas(f"{EMPLEADOS_SELECTOR_URL}?limit=all&activo=todos")
        with mock.patch.object(PaginacionSelectorPadron, "TOPE_TODOS", 600):
            for url in (EMPLEADOS_SELECTOR_URL, PUESTOS_SELECTOR_URL):
                with self.subTest(url=url):
                    resp = self._client().get(url, {"limit": "all", "activo": "todos"})
                    self.assertEqual((resp.status_code, resp.json()), (400, {"limit": [
                        "Hay más de 600 filas: acota con q, activo o sucursal, o pagina con un limit numérico y offset.",
                    ]}))
            client = self._client()
            client.get(EMPLEADOS_SELECTOR_URL, {"limit": "all", "activo": "todos"})
            with CaptureQueriesContext(connection) as al_pasarse:
                client.get(EMPLEADOS_SELECTOR_URL, {"limit": "all", "activo": "todos"})
            self.assertEqual(len(al_pasarse), consultas)  # antes del siguiente GET, que vacía el registro
            self.assertEqual(len(self._ids(EMPLEADOS_SELECTOR_URL, {"limit": "all"})), 541)

    def test_limit_all_con_offset_o_valores_invalidos_es_400(self):
        for url in (EMPLEADOS_SELECTOR_URL, PUESTOS_SELECTOR_URL):
            for params, error in (
                ({"limit": "all", "offset": "10"}, {"offset": ["No aplica con limit=all."]}),
                ({"limit": "all", "offset": "abc"}, {"offset": ["Debe ser un entero mayor o igual a 0."]}),
                ({"limit": "todo"}, {"limit": ["Debe ser un entero positivo."]}),
                ({"limit": "0"}, {"limit": ["Debe ser un entero positivo."]}),
                ({"limit": "-1"}, {"limit": ["Debe ser un entero positivo."]}),
                ({"limit": "all", "activo": "quizas"}, {"activo": ["Debe ser true, false o todos."]}),
            ):
                with self.subTest(url=url, params=params):
                    resp = self._client().get(url, params)
                    self.assertEqual((resp.status_code, resp.json()), (400, error))

    def test_limit_numerico_y_otros_selectores_sin_cambios(self):
        for url in (EMPLEADOS_SELECTOR_URL, PUESTOS_SELECTOR_URL):
            with self.subTest(url=url):
                datos = self._client().get(url).json()
                self.assertEqual((datos["count"], len(datos["results"])), (541, 50))
                self.assertIsNotNone(datos["next"])
                self.assertEqual(len(self._client().get(url, {"limit": 1000}).json()["results"]), 500)
                _, consultas = self._consultas(f"{url}?limit=500")
                self.assertEqual(consultas, 3)  # permiso (EC-1150), COUNT y página
        resp = self._client().get("/api/v1/catalogo/producto/selector/", {"limit": "all"})
        self.assertEqual((resp.status_code, resp.json()), (400, {"limit": ["Debe ser un entero positivo."]}))

    def test_esquema_de_limit(self):
        paths = SchemaGenerator().get_schema(request=None, public=True)["paths"]
        for url in (EMPLEADOS_SELECTOR_URL, PUESTOS_SELECTOR_URL):
            with self.subTest(url=url):
                limit = next(p for p in paths[url]["get"]["parameters"] if p["name"] == "limit")
                self.assertEqual(limit["schema"], {"oneOf": [
                    {"type": "integer", "minimum": 1}, {"type": "string", "enum": ["all"]},
                ]})
                self.assertIn("`all`", limit["description"])
        limit = next(p for p in paths["/api/v1/catalogo/producto/selector/"]["get"]["parameters"] if p["name"] == "limit")
        self.assertEqual(limit["schema"], {"type": "integer"})


# #1666: copia literal (no la constante) de las llaves que publicaba ``'__all__'``, en su
# orden, para que cualquier cambio al contrato de ``puestos/`` y ``empleados/`` sea deliberado.
LLAVES_PUESTO = ("id", "area_nombre", "activo", "nombre", "descripcion", "salario_base", "empresa", "area")
LLAVES_EMPLEADO = (
    "id", "puesto_nombre", "departamento_nombre", "sucursal_nombre", "turno_nombre", "activo",
    "numero_empleado", "es_chofer", "nombre", "apellido_paterno", "apellido_materno",
    "fecha_nacimiento", "sexo", "estado_civil", "nacionalidad", "lugar_nacimiento",
    "curp", "rfc", "nss", "infonavit", "tipo_sangre", "alergias", "enfermedades_cronicas",
    "email", "telefono",
    "calle", "numero_exterior", "numero_interior", "colonia", "codigo_postal", "ciudad", "estado",
    "banco", "cuenta_bancaria", "clabe", "moneda_pago",
    "nombre_emergencia", "parentesco_emergencia", "telefono_emergencia", "email_emergencia",
    "foto_url", "observaciones", "fecha_ingreso", "fecha_baja",
    "empresa", "sucursal", "departamento", "puesto", "turno",
)
SOLO_LECTURA_EMPLEADO = {"id", "puesto_nombre", "departamento_nombre", "sucursal_nombre", "turno_nombre"}
REQUERIDOS_EMPLEADO = {
    "numero_empleado", "nombre", "apellido_paterno", "fecha_ingreso", "empresa", "sucursal", "departamento", "puesto",
}


class CamposExplicitosPuestoEmpleadoTests(HrBase):
    """#1666: ``puestos/`` y ``empleados/`` publican una lista explícita y no ``'__all__'``,
    sin cambiar el contrato: mismas llaves y orden, de solo lectura, requeridas y
    validadores de unicidad. Un campo nuevo del modelo ya no sale solo en la API."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.turno = Turno.objects.create(
            empresa=cls.a["empresa"], nombre="Matutino", hora_entrada=time(8), hora_salida=time(16),
        )

    def _alta_completa(self, **cambios):
        """Cuerpo con TODOS los campos escribibles de ``empleados/``."""
        return {
            "activo": True, "numero_empleado": "E-777", "es_chofer": True, "nombre": "Ana",
            "apellido_paterno": "López", "apellido_materno": "Martínez", "fecha_nacimiento": "1995-06-20",
            "sexo": "F", "estado_civil": "casado", "nacionalidad": "Mexicana", "lugar_nacimiento": "Guadalajara",
            "curp": "LOMA950620MJCSNN09", "rfc": "LOMA950620AB1", "nss": "98765432101", "infonavit": "INF-987",
            "tipo_sangre": "A+", "alergias": "Ninguna", "enfermedades_cronicas": "Asma", "email": "ana@acme.test",
            "telefono": "3312345678", "calle": "Av. Revolución", "numero_exterior": "456", "numero_interior": "2B",
            "colonia": "Centro", "codigo_postal": "44620", "ciudad": "Guadalajara", "estado": "Jalisco",
            "banco": "BBVA", "cuenta_bancaria": "0123456789", "clabe": "012180012345678901", "moneda_pago": "USD",
            "nombre_emergencia": "Carlos López", "parentesco_emergencia": "Padre",
            "telefono_emergencia": "3387654321", "email_emergencia": "carlos@acme.test",
            "foto_url": "https://fotos/e777.jpg", "observaciones": "Alta de prueba",
            "fecha_ingreso": "2025-02-03", "fecha_baja": "2026-12-31",
            "empresa": self.a["empresa"].pk, "sucursal": self.a["sucursal"].pk,
            "departamento": self.a["departamento"].pk, "puesto": self.a["puesto"].pk, "turno": self.turno.pk,
            **cambios,
        }

    def test_meta_fields_es_una_lista_explicita(self):
        self.assertEqual(PuestoSerializer.Meta.fields, LLAVES_PUESTO)
        self.assertEqual(EmpleadoSerializer.Meta.fields, LLAVES_EMPLEADO)

    def test_llaves_de_listado_y_detalle_en_su_orden(self):
        client = self._client()
        for url, llaves, pk in (
            ("/api/v1/hr/puestos/", LLAVES_PUESTO, self.a["puesto"].pk),
            ("/api/v1/hr/empleados/", LLAVES_EMPLEADO, self.empleado.pk),
        ):
            with self.subTest(url=url):
                listado = client.get(url)
                self.assertEqual(listado.status_code, 200, listado.content)
                self.assertEqual(tuple(_filas(listado)[0]), llaves)
                detalle = client.get(f"{url}{pk}/")
                self.assertEqual(detalle.status_code, 200, detalle.content)
                self.assertEqual(tuple(detalle.json()), llaves)

    def test_solo_lectura_y_requeridos(self):
        casos = (
            (PuestoSerializer, {"id", "area_nombre"}, {"nombre", "empresa"}),
            (EmpleadoSerializer, SOLO_LECTURA_EMPLEADO, REQUERIDOS_EMPLEADO),
        )
        for clase, solo_lectura, requeridos in casos:
            with self.subTest(serializer=clase.__name__):
                campos = clase().fields
                self.assertEqual({k for k, campo in campos.items() if campo.read_only}, solo_lectura)
                self.assertEqual({k for k, campo in campos.items() if campo.required}, requeridos)
        for url, requeridos in (("/api/v1/hr/puestos/", {"nombre", "empresa"}), ("/api/v1/hr/empleados/", REQUERIDOS_EMPLEADO)):
            with self.subTest(url=url):
                resp = self._client().post(url, {}, format="json")
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(set(resp.json()), requeridos)

    def test_alta_y_edicion_escriben_cada_campo(self):
        """Una llave que faltara en la lista se ignoraría en silencio al escribir."""
        cuerpo = self._alta_completa()
        self.assertEqual(set(cuerpo), set(LLAVES_EMPLEADO) - SOLO_LECTURA_EMPLEADO)
        resp = self._client().post(
            "/api/v1/hr/empleados/", {**cuerpo, "puesto_nombre": "Otro", "turno_nombre": "Otro"}, format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        url = f"/api/v1/hr/empleados/{resp.json()['id']}/"
        guardado = self._client().get(url).json()
        self.assertEqual({k: guardado[k] for k in cuerpo}, cuerpo)
        self.assertEqual((guardado["puesto_nombre"], guardado["turno_nombre"]), ("Operador", "Matutino"))

        resp = self._client().patch(url, {"es_chofer": False, "activo": False}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(
            Empleado.objects.filter(pk=guardado["id"]).values_list("es_chofer", "activo").get(), (False, False),
        )

        puesto = {"nombre": "Chofer", "descripcion": "Reparto local", "salario_base": "9000.50",
                  "empresa": self.a["empresa"].pk, "area": None, "activo": True}
        resp = self._client().post("/api/v1/hr/puestos/", {**puesto, "area_nombre": "Otra"}, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual({k: resp.json()[k] for k in puesto}, puesto)
        self.assertIsNone(resp.json()["area_nombre"])

    def test_unicidad_de_numero_curp_rfc_y_nss(self):
        Empleado.objects.filter(pk=self.empleado.pk).update(
            curp="PEPJ800101HNLRRN09", rfc="PEPJ800101AB1", nss="12345678901",
        )
        client = self._client()
        resp = client.post("/api/v1/hr/empleados/", self._alta_completa(numero_empleado="E-001"), format="json")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {
            "non_field_errors": ["Los campos empresa, numero_empleado deben formar un conjunto único."],
        })
        for campo, valor in (("curp", "PEPJ800101HNLRRN09"), ("rfc", "PEPJ800101AB1"), ("nss", "12345678901")):
            with self.subTest(campo=campo):
                resp = client.post("/api/v1/hr/empleados/", self._alta_completa(**{campo: valor}), format="json")
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(set(resp.json()), {campo})
        # El número es único por empresa: otra empresa puede repetirlo.
        otra = self._alta_completa(
            numero_empleado="E-001", empresa=self.b["empresa"].pk, sucursal=self.b["sucursal"].pk,
            departamento=self.b["departamento"].pk, puesto=self.b["puesto"].pk, turno=None,
        )
        resp = self._client(self.b["usuario"]).post("/api/v1/hr/empleados/", otra, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)


class NombresEnRespuestasHrTests(_ConsultasMixin, HrBase):
    """``*_nombre`` de solo lectura en las respuestas de RH: valores, ``null`` con la FK
    vacía y un número de consultas que no crece con las filas."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.usuario = cls.a["usuario"]
        Usuario.objects.filter(pk=cls.usuario.pk).update(first_name="Ana", last_name="Ruiz")
        cls.usuario.refresh_from_db()
        cls.sin_nombre = Usuario.objects.create(
            username="sinnombre@acme.test", email="sinnombre@acme.test", empresa=cls.a["empresa"],
        )
        cls.turno = Turno.objects.create(
            empresa=cls.a["empresa"], nombre="Matutino", hora_entrada=time(8), hora_salida=time(16),
        )
        cls.area = Area.objects.create(departamento=cls.a["departamento"], nombre="Bordado")
        cls.unidad = UnidadMedida.objects.create(clave="PZA-1036", nombre="Pieza")
        cls.indice = 0

    def _nuevo_empleado(self):
        type(self).indice += 1
        return self._empleado(self.a, f"N-{self.indice:03d}")

    def _verifica(self, url, crear, esperado):
        """Una fila de ``crear()``: ``esperado`` en la respuesta; luego más filas, mismas consultas."""
        crear()
        resp, antes = self._consultas(url)
        fila = _filas(resp)[0]
        self.assertEqual({k: fila[k] for k in esperado}, esperado)
        for _ in range(3):
            crear()
        resp, despues = self._consultas(url)
        self.assertEqual(len(_filas(resp)), 4)
        self.assertEqual(antes, despues)

    def test_empleados(self):
        Empleado.objects.filter(pk=self.empleado.pk).update(turno=self.turno)
        resp = self._client().get(f"/api/v1/hr/empleados/{self.empleado.pk}/")
        self.assertEqual({k: resp.json()[k] for k in ("puesto_nombre", "departamento_nombre", "sucursal_nombre", "turno_nombre")}, {
            "puesto_nombre": "Operador", "departamento_nombre": "Producción",
            "sucursal_nombre": "Monterrey", "turno_nombre": "Matutino",
        })
        Empleado.objects.filter(pk=self.empleado.pk).delete()
        self._verifica("/api/v1/hr/empleados/", self._nuevo_empleado, {"turno_nombre": None, "puesto_nombre": "Operador"})

    def test_puestos(self):
        Puesto.objects.filter(pk=self.a["puesto"].pk).update(area=self.area)
        resp, antes = self._consultas("/api/v1/hr/puestos/")
        self.assertEqual(_filas(resp)[0]["area_nombre"], "Bordado")
        for i in range(3):
            Puesto.objects.create(empresa=self.a["empresa"], nombre=f"Z{i}")
        resp, despues = self._consultas("/api/v1/hr/puestos/")
        self.assertEqual([f["area_nombre"] for f in _filas(resp)], ["Bordado", None, None, None])
        self.assertEqual(antes, despues)

    def test_areas(self):
        Area.objects.filter(pk=self.area.pk).delete()
        self._verifica(
            "/api/v1/hr/areas/",
            lambda: Area.objects.create(departamento=self.a["departamento"], nombre=f"Área {Area.objects.count()}"),
            {"departamento_nombre": "Producción", "responsable_nombre": None},
        )
        area = Area.objects.create(departamento=self.a["departamento"], nombre="Corte", responsable=self.empleado)
        resp = self._client().get(f"/api/v1/hr/areas/{area.pk}/")
        self.assertEqual(resp.json()["responsable_nombre"], "Empleado E-001 Pérez")

    def test_contratos(self):
        def crear():
            Contrato.objects.create(
                empleado=self._nuevo_empleado(), fecha_inicio=date(2026, 1, 1), salario=Decimal("1000"),
                creado_por=self.usuario,
            )
        self._verifica("/api/v1/hr/contratos/", crear, {"creado_por_nombre": "Ana Ruiz"})
        fila = _filas(self._client().get("/api/v1/hr/contratos/"))[0]
        self.assertTrue(fila["empleado_nombre"].startswith("Empleado N-"))

    def test_calendarios(self):
        self._verifica(
            "/api/v1/hr/calendarios/",
            lambda: Calendario.objects.create(turno=self.turno, fecha=date(2026, 1, 1)),
            {"turno_nombre": "Matutino"},
        )

    def test_asistencias(self):
        def crear():
            Asistencia.objects.create(empleado=self._nuevo_empleado(), turno=self.turno, fecha=date(2026, 1, 5))
        self._verifica("/api/v1/hr/asistencias/", crear, {
            "turno_nombre": "Matutino", "autorizado_por_nombre": None, "empleado_activo": True,
        })
        # #1672: ``numero_empleado``, como en ``empleados/`` y su selector; ``empleado_numero``
        # sigue, con el mismo valor, hasta que el front migre.
        fila = _filas(self._client().get("/api/v1/hr/asistencias/"))[0]
        self.assertTrue(fila["numero_empleado"].startswith("N-"))
        self.assertEqual(fila["numero_empleado"], fila["empleado_numero"])
        asistencia = Asistencia.objects.create(
            empleado=self.empleado, turno=self.turno, fecha=date(2026, 1, 6), autorizado_por=self.sin_nombre,
        )
        fila = self._client().get(f"/api/v1/hr/asistencias/{asistencia.pk}/").json()
        self.assertEqual(
            {k: fila[k] for k in ("empleado_nombre", "numero_empleado", "empleado_numero", "autorizado_por_nombre")},
            {"empleado_nombre": "Empleado E-001 Pérez", "numero_empleado": "E-001", "empleado_numero": "E-001",
             "autorizado_por_nombre": "sinnombre@acme.test"},
        )
        # De solo lectura: no se escribe ni cambia al empleado.
        resp = self._client().patch(
            f"/api/v1/hr/asistencias/{asistencia.pk}/", {"numero_empleado": "X-9", "empleado_numero": "X-9"}, format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual((resp.json()["numero_empleado"], resp.json()["empleado_numero"]), ("E-001", "E-001"))
        self.assertEqual(Empleado.objects.get(pk=self.empleado.pk).numero_empleado, "E-001")

    def test_control_horas(self):
        def crear():
            empleado = self._nuevo_empleado()
            asistencia = Asistencia.objects.create(empleado=empleado, turno=self.turno, fecha=date(2026, 1, 5))
            ControlHoras.objects.create(
                empleado=empleado, asistencia=asistencia, fecha=date(2026, 1, 5),
                hora_inicio=timezone.make_aware(datetime(2026, 1, 5, 9)),
            )
        self._verifica("/api/v1/hr/control-horas/", crear, {})
        self.assertTrue(_filas(self._client().get("/api/v1/hr/control-horas/"))[0]["empleado_nombre"].startswith("Empleado N-"))

    def _solicitudes(self, url, modelo, extra):
        def crear():
            modelo.objects.create(
                empleado=self._nuevo_empleado(), fecha_inicio=date(2026, 1, 1), fecha_fin=date(2026, 1, 2),
                solicitado_por=self.usuario, autorizado_por=self.sin_nombre, **extra,
            )
        self._verifica(url, crear, {
            "solicitado_por_nombre": "Ana Ruiz", "autorizado_por_nombre": "sinnombre@acme.test",
            "rechazado_por_nombre": None, "empleado_activo": True,
        })

    def test_vacaciones(self):
        self._solicitudes(VACACIONES_URL, Vacaciones, {"dias_solicitados": 2})

    def test_permisos_ausencias(self):
        self._solicitudes(PERMISOS_URL, PermisoAusencia, {})

    def test_incidencias(self):
        def crear():
            Incidencia.objects.create(empleado=self._nuevo_empleado(), fecha=date(2026, 1, 1))
        self._verifica("/api/v1/hr/incidencias/", crear, {"reportado_por_nombre": None})
        incidencia = Incidencia.objects.create(empleado=self.empleado, fecha=date(2026, 2, 1), reportado_por=self.usuario)
        fila = self._client().get(f"/api/v1/hr/incidencias/{incidencia.pk}/").json()
        self.assertEqual((fila["empleado_nombre"], fila["reportado_por_nombre"]), ("Empleado E-001 Pérez", "Ana Ruiz"))

    def test_evaluaciones(self):
        Empleado.objects.filter(pk=self.empleado.pk).update(activo=False)
        def crear():
            Evaluacion.objects.create(empleado=self.empleado, evaluador=None, fecha=date(2026, 1, 1))
        self._verifica("/api/v1/hr/evaluaciones/", crear, {
            "empleado_nombre": "Empleado E-001 Pérez", "evaluador_nombre": None, "empleado_activo": False,
        })
        evaluacion = Evaluacion.objects.create(empleado=self.empleado, evaluador=self._nuevo_empleado(), fecha=date(2026, 2, 1))
        fila = self._client().get(f"/api/v1/hr/evaluaciones/{evaluacion.pk}/").json()
        self.assertTrue(fila["evaluador_nombre"].startswith("Empleado N-"))

    def test_capacitaciones(self):
        def crear():
            Capacitacion.objects.create(empleado=self.empleado, nombre="Seguridad", fecha_inicio=date(2026, 1, 1))
        self._verifica("/api/v1/hr/capacitaciones/", crear, {
            "empleado_nombre": "Empleado E-001 Pérez", "empleado_activo": True,
        })

    def test_nominas(self):
        def crear():
            Nomina.objects.create(
                empresa=self.a["empresa"], sucursal=self.a["sucursal"], empleado=self._nuevo_empleado(),
                periodo_inicio=date(2026, 1, 1), periodo_fin=date(2026, 1, 15), creado_por=self.usuario,
            )
        self._verifica("/api/v1/hr/nominas/", crear, {
            "sucursal_nombre": "Monterrey", "creado_por_nombre": "Ana Ruiz", "empleado_activo": True,
        })

    def test_productividad(self):
        def crear():
            Productividad.objects.create(
                empresa=self.a["empresa"], departamento=self.a["departamento"], empleado=self.empleado,
                fecha=date(2026, 1, 1), meta_unidad=self.unidad,
            )
        self._verifica("/api/v1/hr/productividad/", crear, {
            "empleado_nombre": "Empleado E-001 Pérez", "empleado_activo": True,
            "departamento_nombre": "Producción", "creado_por_nombre": None, "meta_unidad_nombre": "Pieza",
        })
        # #1673: el nombre de la unidad va en el encabezado (los renglones no se publican ni
        # tienen unidad), también con la unidad dada de baja, que ``nucleo/unidades-medida/`` ya no lista.
        UnidadMedida.objects.filter(pk=self.unidad.pk).update(activo=False)
        productividad = Productividad.objects.filter(empleado=self.empleado).first()
        fila = self._client().get(f"/api/v1/hr/productividad/{productividad.pk}/").json()
        self.assertEqual((fila["meta_unidad"], fila["meta_unidad_nombre"]), (self.unidad.pk, "Pieza"))

    def test_productividad_no_lee_sus_lineas(self):
        """#1664: el serializer no publica ``detalles``; el prefetch era una consulta de más."""
        from hr.models import ProductividadDetalle

        productividad = Productividad.objects.create(
            empresa=self.a["empresa"], departamento=self.a["departamento"], empleado=self.empleado,
            fecha=date(2026, 1, 1), meta_unidad=self.unidad,
        )
        ProductividadDetalle.objects.create(productividad=productividad, fecha=date(2026, 1, 1), cantidad=5)
        client = self._client()
        client.get("/api/v1/hr/productividad/")
        with CaptureQueriesContext(connection) as consultas:
            resp = client.get("/api/v1/hr/productividad/")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(len(_filas(resp)), 1)
        self.assertNotIn("detalles", _filas(resp)[0])
        self.assertEqual([q["sql"] for q in consultas.captured_queries if "productividad_detalle" in q["sql"]], [])

    def test_las_escrituras_responden_con_nombres(self):
        """Alta y aprobación responden con los nombres, igual que el listado."""
        resp = self._client().post(VACACIONES_URL, {
            "empleado": self.empleado.pk, "fecha_inicio": "2026-03-02", "fecha_fin": "2026-03-03",
            "dias_solicitados": 2,
        }, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual((resp.json()["empleado_nombre"], resp.json()["solicitado_por_nombre"]), ("Empleado E-001 Pérez", "Ana Ruiz"))

        resp = self._client().post(f"{VACACIONES_URL}{resp.json()['id']}/aprobar/")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["autorizado_por_nombre"], "Ana Ruiz")

    def test_los_nombres_son_de_solo_lectura(self):
        resp = self._client().patch(
            f"/api/v1/hr/empleados/{self.empleado.pk}/", {"puesto_nombre": "Otro", "telefono": "81"}, format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["puesto_nombre"], "Operador")


class BusquedaPorEmpleadoHrTests(HrBase):
    """#1802: ``?search=`` de los documentos de un empleado también busca por su número,
    nombre y apellidos (los campos del ``q`` de ``empleados/selector/``), además del texto
    propio de cada documento. Cada palabra debe aparecer en alguno de los campos."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        unidad = UnidadMedida.objects.create(clave="PZA-1802", nombre="Pieza")
        cls.juan = cls._persona(cls.a, "RH-0123", "Juan", "Zamora", "Quiroga")
        cls.rosa = cls._persona(cls.a, "RH-0456", "Rosa", "Lara", "Mena")
        cls.juan_b = cls._persona(cls.b, "RH-0123", "Juan", "Zamora", "Quiroga")
        cls.docs, cls.con_texto = {}, {}
        for tenant, empleado, texto in (
            (cls.a, cls.juan, ""), (cls.a, cls.rosa, "Mantenimiento preventivo"), (cls.b, cls.juan_b, ""),
        ):
            turno = Turno.objects.create(
                empresa=tenant["empresa"], nombre=f"T-{empleado.pk}", hora_entrada=time(8), hora_salida=time(16),
            )
            asistencia = Asistencia.objects.create(empleado=empleado, turno=turno, fecha=date(2026, 1, 5), observaciones=texto)
            docs = {
                CONTRATOS_URL: Contrato.objects.create(
                    empleado=empleado, fecha_inicio=date(2026, 1, 1), salario=Decimal("1000"), observaciones=texto,
                    archivo_url=f"https://archivos.test/lluvia/contrato-{empleado.pk}.pdf",
                ),
                ASISTENCIAS_URL: asistencia,
                "/api/v1/hr/control-horas/": ControlHoras.objects.create(
                    empleado=empleado, asistencia=asistencia, fecha=date(2026, 1, 5),
                    hora_inicio=timezone.make_aware(datetime(2026, 1, 5, 9)), descripcion=texto,
                ),
                VACACIONES_URL: Vacaciones.objects.create(
                    empleado=empleado, fecha_inicio=date(2026, 2, 2), fecha_fin=date(2026, 2, 3), dias_solicitados=2,
                    motivo=texto,
                ),
                PERMISOS_URL: PermisoAusencia.objects.create(
                    empleado=empleado, fecha_inicio=date(2026, 3, 2), fecha_fin=date(2026, 3, 2), motivo=texto,
                ),
                "/api/v1/hr/incidencias/": Incidencia.objects.create(empleado=empleado, fecha=date(2026, 1, 7), descripcion=texto),
                "/api/v1/hr/evaluaciones/": Evaluacion.objects.create(empleado=empleado, fecha=date(2026, 1, 8), comentarios=texto),
                "/api/v1/hr/capacitaciones/": Capacitacion.objects.create(
                    empleado=empleado, nombre="Curso", fecha_inicio=date(2026, 1, 9), institucion=texto,
                    constancia_url=f"https://archivos.test/lluvia/constancia-{empleado.pk}.pdf",
                ),
                NOMINAS_URL: Nomina.objects.create(
                    empresa=tenant["empresa"], sucursal=tenant["sucursal"], empleado=empleado,
                    periodo_inicio=date(2026, 1, 1), periodo_fin=date(2026, 1, 15), observaciones=texto,
                ),
                "/api/v1/hr/productividad/": Productividad.objects.create(
                    empresa=tenant["empresa"], departamento=tenant["departamento"], empleado=empleado,
                    fecha=date(2026, 1, 10), meta_unidad=unidad, descripcion=texto,
                ),
            }
            for url, doc in docs.items():
                cls.docs.setdefault(url, {})[empleado.pk] = doc.pk
                if texto:
                    cls.con_texto[url] = doc.pk

    @classmethod
    def _persona(cls, tenant, numero, nombre, paterno, materno):
        empleado = cls._empleado(tenant, numero)
        Empleado.objects.filter(pk=empleado.pk).update(nombre=nombre, apellido_paterno=paterno, apellido_materno=materno)
        return empleado

    def _ids(self, url, search, user=None):
        resp = self._client(user).get(url, {"search": search})
        self.assertEqual(resp.status_code, 200, resp.content)
        return {fila["id"] for fila in _filas(resp)}

    def test_busca_por_numero_nombre_y_apellidos(self):
        for url, docs in self.docs.items():
            de_juan, de_rosa = {docs[self.juan.pk]}, {docs[self.rosa.pk]}
            for search, esperados in (
                ("RH-0123", de_juan), ("rh-04", de_rosa),  # número de empleado, parcial y sin mayúsculas
                ("Juan", de_juan), ("zamora", de_juan), ("QUIROGA", de_juan),  # nombre y apellidos
                ("Juan Zamora", de_juan), ("Rosa Mena", de_rosa),  # cada palabra en algún campo
                ("Juan Lara", set()),  # las palabras son de personas distintas
                ("Mantenimiento", {self.con_texto[url]}),  # el texto propio del documento sigue
            ):
                with self.subTest(url=url, search=search):
                    self.assertEqual(self._ids(url, search), esperados)

    def test_no_encuentra_documentos_de_otra_empresa(self):
        for url, docs in self.docs.items():
            with self.subTest(url=url):
                self.assertEqual(self._ids(url, "RH-0123 Juan"), {docs[self.juan.pk]})
                self.assertEqual(self._ids(url, "RH-0123 Juan", self.b["usuario"]), {docs[self.juan_b.pk]})

    def test_no_busca_en_urls_de_archivos(self):
        """``archivo_url`` (contratos) y ``constancia_url`` (capacitaciones) no son un criterio de búsqueda."""
        for url in (CONTRATOS_URL, "/api/v1/hr/capacitaciones/"):
            with self.subTest(url=url):
                self.assertEqual(self._ids(url, "lluvia"), set())

    def test_reusa_el_join_del_empleado_sin_consultas_de_mas(self):
        """El ``select_related`` ya une al empleado: buscar no agrega JOIN, DISTINCT ni consultas."""
        tablas = {
            CONTRATOS_URL: "contratos", ASISTENCIAS_URL: "asistencias", "/api/v1/hr/control-horas/": "control_horas",
            VACACIONES_URL: "vacaciones", PERMISOS_URL: "permisos_ausencias", "/api/v1/hr/incidencias/": "incidencias",
            "/api/v1/hr/evaluaciones/": "evaluaciones", "/api/v1/hr/capacitaciones/": "capacitaciones",
            NOMINAS_URL: "nominas", "/api/v1/hr/productividad/": "productividad",
        }
        self.assertEqual(set(tablas), set(self.docs))
        client = self._client()

        def consultas(url, params):
            client.get(url, params)
            with CaptureQueriesContext(connection) as ctx:
                resp = client.get(url, params)
            self.assertEqual(resp.status_code, 200, resp.content)
            sqls = [c["sql"] for c in ctx.captured_queries]
            return sqls, next(sql for sql in sqls if f'FROM "{tablas[url]}"' in sql)

        for url in tablas:
            with self.subTest(url=url):
                sin, principal_sin = consultas(url, {})
                con, principal_con = consultas(url, {"search": "Juan Zamora"})
                self.assertEqual(len(con), len(sin))
                for fragmento in ('JOIN "empleados"', "DISTINCT", "EXISTS"):
                    self.assertEqual(principal_con.count(fragmento), principal_sin.count(fragmento), fragmento)
                self.assertIn('"empleados"."apellido_materno"', principal_con.split("WHERE", 1)[1])


class ChecadorConsultasTests(AsistenciaBase):
    """Las respuestas del checador no suman consultas por los ``*_nombre`` (EC-1036):
    la asistencia se lee con su empleado y su autorizador. Los números son los de
    antes de EC-1036 (b33a9d7d) más la del permiso (EC-1150), con ``autorizado_por``
    para que su nombre también se resuelva."""

    def setUp(self):
        super().setUp()
        self.usuario = self.a["usuario"]
        self.usuario.empresa  # en caché en el usuario de ``force_authenticate``

    def _checar(self, url, hora, consultas):
        with self.assertNumQueries(consultas):
            resp = self._client(self.usuario).post(
                url, {"empleado_id": self.empleado.pk, "fecha": DIA.isoformat(), "hora": hora}, format="json",
            )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["empleado_nombre"], "Empleado E-001 Pérez")
        # #1672: el número sale con las mismas consultas, también en las checadas.
        self.assertEqual((resp.json()["numero_empleado"], resp.json()["empleado_numero"]), ("E-001", "E-001"))
        return resp.json()

    def test_entrada_nueva(self):
        fila = self._checar(ENTRADA_URL, "2026-09-28 08:12:00", 9)
        self.assertIsNone(fila["autorizado_por_nombre"])

    def test_entrada_sobre_registro_existente(self):
        self._asistencia(estado="justificada", autorizado_por=self.usuario)
        fila = self._checar(ENTRADA_URL, "2026-09-28 08:12:00", 7)
        self.assertEqual(fila["autorizado_por_nombre"], "rh@acme.test")

    def test_entrada_que_pierde_la_carrera(self):
        self._asistencia(estado="justificada", autorizado_por=self.usuario)
        with patch("hr.api.views.AsistenciaViewSet._asistencia_del_dia", return_value=None):
            fila = self._checar(ENTRADA_URL, "2026-09-28 08:12:00", 11)
        self.assertEqual(fila["autorizado_por_nombre"], "rh@acme.test")

    def test_salida(self):
        self._asistencia(
            hora_entrada=timezone.make_aware(datetime(2026, 9, 28, 8, 0)), autorizado_por=self.usuario,
        )
        fila = self._checar(SALIDA_URL, "2026-09-28 17:30:00", 7)
        self.assertEqual(fila["autorizado_por_nombre"], "rh@acme.test")


class NombresNullableTests(TestCase):
    """``*_nombre`` (EC-1036): ``allow_null`` es el ``null`` de su FK y el OpenAPI
    marca ``nullable`` sólo los de FKs opcionales."""

    def test_allow_null_coincide_con_la_fk(self):
        from hr.api import serializers as hr_serializers

        revisados = 0
        for clase in vars(hr_serializers).values():
            if not (isinstance(clase, type) and issubclass(clase, ModelSerializer) and clase.__module__ == hr_serializers.__name__):
                continue
            modelo = clase.Meta.model
            for nombre, campo in clase().fields.items():
                if isinstance(campo, hr_serializers._NombreRelacionado):
                    with self.subTest(serializer=clase.__name__, campo=nombre):
                        self.assertEqual(campo.allow_null, modelo._meta.get_field(campo.source).null)
                    revisados += 1
        self.assertEqual(revisados, 35)

    def test_esquema_nullable_por_campo(self):
        esquema = SchemaGenerator().get_schema(request=None, public=True)["components"]["schemas"]
        casos = {
            ("Vacaciones", "empleado_nombre"): False,
            ("Vacaciones", "rechazado_por_nombre"): True,
            ("Empleado", "puesto_nombre"): False,
            ("Empleado", "turno_nombre"): True,
            ("PuestoSelector", "area_nombre"): True,
            ("Calendario", "turno_nombre"): False,
            ("Asistencia", "numero_empleado"): False,
            ("Asistencia", "empleado_numero"): False,
            ("Productividad", "meta_unidad_nombre"): False,
        }
        for (componente, campo), nulo in casos.items():
            with self.subTest(componente=componente, campo=campo):
                propiedad = esquema[componente]["properties"][campo]
                self.assertEqual(propiedad["type"], "string")
                self.assertEqual(propiedad.get("nullable", False), nulo)
                self.assertTrue(propiedad["readOnly"])
        # #1672: el nombre viejo se anuncia como obsoleto y ninguno de los dos se escribe.
        self.assertIn("Obsoleto (#1672)", esquema["Asistencia"]["properties"]["empleado_numero"]["description"])
        self.assertTrue({"numero_empleado", "empleado_numero"}.isdisjoint(esquema["AsistenciaRequest"]["properties"]))


class _PermisosRhBase(HrBase):
    """EC-1150: todo ``/api/v1/hr/`` exige R-RH para leer, E-RH para crear y editar y
    D-RH para borrar, como nóminas (#401). Hasta entonces bastaba la sesión."""

    RECURSOS = (
        "puestos", "empleados", "areas", "contratos", "turnos", "calendarios", "asistencias", "control-horas",
        "vacaciones", "permisos-ausencias", "incidencias", "evaluaciones", "capacitaciones", "nominas",
        "productividad",
    )
    # Acciones con su código: las de escritura son E-RH, salvo aprobar y rechazar (#1319).
    ACCIONES_E_RH = (
        "asistencias/registrar_entrada/", "asistencias/registrar_salida/",
        "nominas/generar_periodo/", "nominas/0/calcular_totales/",
    )
    ACCIONES_D_RH = (
        "vacaciones/0/aprobar/", "vacaciones/0/rechazar/",
        "permisos-ausencias/0/aprobar/", "permisos-ausencias/0/rechazar/",
    )

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.nada = cls._usuario_con()
        cls.lectura = cls._usuario_con("R-RH")
        cls.edicion = cls._usuario_con("R-RH", "E-RH")
        cls.borrado = cls._usuario_con("R-RH", "E-RH", "D-RH")
        cls.turno = Turno.objects.create(
            empresa=cls.a["empresa"], nombre="Matutino", hora_entrada=time(8), hora_salida=time(16),
        )
        cls.unidad = UnidadMedida.objects.create(clave="PZA-1150", nombre="Pieza")

    @classmethod
    def _usuario_con(cls, *claves):
        nombre = "-".join(claves) or "nada"
        usuario = Usuario.objects.create(
            username=f"{nombre}@ec1150.test", email=f"{nombre}@ec1150.test", empresa=cls.a["empresa"],
        )
        if claves:
            cls._dar_permisos(usuario, cls.a["empresa"], *claves)
        return usuario

    def _estado(self, user, metodo, ruta, data=None):
        return getattr(self._client(user), metodo)(f"/api/v1/hr/{ruta}", data, format="json").status_code

    def _lecturas(self):
        yield from (f"{recurso}/" for recurso in self.RECURSOS)
        yield from ("empleados/selector/", "puestos/selector/", "dashboard/")
        yield f"empleados/{self.empleado.pk}/"
        yield f"puestos/{self.a['puesto'].pk}/"


class PermisosModuloRhTests(_PermisosRhBase):
    """Código por método, cambios que piden D-RH y consumidores fuera de RH."""

    # --- Por método -------------------------------------------------------

    def test_cada_ruta_de_hr_declara_un_permiso_de_rh(self):
        """Una vista nueva sin permiso propio falla aquí en lugar de quedar abierta."""
        from hr.api.urls import router
        from hr.api.views import DashboardRH, PermisoAprobarSolicitud, PermisoRH

        self.assertEqual({prefijo for prefijo, _, _ in router.registry}, set(self.RECURSOS))
        for vista in [v for _, v, _ in router.registry] + [DashboardRH]:
            with self.subTest(vista=vista.__name__):
                self.assertIn(PermisoRH, vista.permission_classes)
            for accion in getattr(vista, "get_extra_actions", list)():
                propias = accion.kwargs.get("permission_classes")
                with self.subTest(vista=vista.__name__, accion=accion.__name__):
                    self.assertTrue(
                        propias is None or PermisoRH in propias or PermisoAprobarSolicitud in propias
                    )

    def test_leer_exige_r_rh(self):
        for ruta in self._lecturas():
            with self.subTest(ruta=ruta):
                self.assertEqual(self._estado(self.nada, "get", ruta), 403)
                self.assertEqual(self._estado(self.lectura, "get", ruta), 200)

    def test_detalle_sin_r_rh_es_403_en_todos_los_recursos(self):
        # 403 y no 404: el permiso se revisa antes de buscar el registro.
        for recurso in self.RECURSOS:
            with self.subTest(recurso=recurso):
                self.assertEqual(self._estado(self.nada, "get", f"{recurso}/0/"), 403)
                self.assertEqual(self._estado(self.lectura, "get", f"{recurso}/0/"), 404)

    def test_escribir_exige_e_rh_y_borrar_d_rh(self):
        for recurso in self.RECURSOS:
            with self.subTest(recurso=recurso):
                self.assertEqual(self._estado(self.lectura, "post", f"{recurso}/", {}), 403)
                self.assertEqual(self._estado(self.edicion, "post", f"{recurso}/", {}), 400)
                for metodo in ("put", "patch"):
                    self.assertEqual(self._estado(self.lectura, metodo, f"{recurso}/0/", {}), 403)
                    self.assertEqual(self._estado(self.edicion, metodo, f"{recurso}/0/", {}), 404)
                self.assertEqual(self._estado(self.edicion, "delete", f"{recurso}/0/"), 403)
                self.assertEqual(self._estado(self.borrado, "delete", f"{recurso}/0/"), 404)

    def test_acciones(self):
        for ruta in self.ACCIONES_E_RH:
            with self.subTest(ruta=ruta):
                self.assertEqual(self._estado(self.lectura, "post", ruta, {}), 403)
                self.assertIn(self._estado(self.edicion, "post", ruta, {}), (400, 404))
        for ruta in self.ACCIONES_D_RH:
            with self.subTest(ruta=ruta):
                self.assertEqual(self._estado(self.edicion, "post", ruta, {}), 403)
                self.assertEqual(self._estado(self.borrado, "post", ruta, {}), 404)

    def test_editar_y_borrar_un_empleado(self):
        ruta = f"empleados/{self.empleado.pk}/"

        self.assertEqual(self._estado(self.lectura, "patch", ruta, {"telefono": "8110000000"}), 403)
        self.assertEqual(self._estado(self.edicion, "patch", ruta, {"telefono": "8110000000"}), 200)
        self.assertEqual(self._estado(self.edicion, "delete", ruta), 403)
        self.empleado.refresh_from_db()
        self.assertEqual((self.empleado.telefono, self.empleado.activo), ("8110000000", True))
        self.assertEqual(self._estado(self.borrado, "delete", ruta), 204)
        self.empleado.refresh_from_db()
        self.assertFalse(self.empleado.activo)

    def test_superusuario_y_admin_de_empresa_pasan(self):
        for campo in ("is_superuser", "is_admin_empresa"):
            usuario = Usuario.objects.create(
                username=f"{campo}@ec1150.test", email=f"{campo}@ec1150.test",
                empresa=self.a["empresa"], **{campo: True},
            )
            with self.subTest(campo=campo):
                self.assertEqual(self._estado(usuario, "get", "empleados/"), 200)
                self.assertEqual(self._estado(usuario, "get", "dashboard/"), 200)

    # --- Cambios que exigen D-RH dentro de una edición --------------------

    def _exige_d_rh(self, obj, ruta, cambio, mensaje, campo, antes, despues):
        """``cambio`` es 403 con E-RH, aunque traiga otros campos, y no guarda nada; con
        D-RH pasa."""
        resp = self._client(self.edicion).patch(f"/api/v1/hr/{ruta}", cambio, format="json")
        self.assertEqual((resp.status_code, resp.json()), (403, {"detail": mensaje}))
        obj.refresh_from_db()
        self.assertEqual(getattr(obj, campo), antes)
        self.assertEqual(self._estado(self.borrado, "patch", ruta, cambio), 200)
        obj.refresh_from_db()
        self.assertEqual(getattr(obj, campo), despues)

    def test_reactivar_un_empleado(self):
        self.empleado.soft_delete()
        ruta = f"empleados/{self.empleado.pk}/"

        # Editar a uno inactivo sin reactivarlo sigue siendo E-RH.
        self.assertEqual(self._estado(self.edicion, "patch", ruta, {"telefono": "1", "activo": False}), 200)
        self._exige_d_rh(
            self.empleado, ruta, {"activo": True, "telefono": "2"},
            "Reactivar un empleado requiere el permiso D-RH.", "activo", False, True,
        )
        # Ya activo, mandar ``activo: true`` no es una reactivación.
        self.assertEqual(self._estado(self.edicion, "patch", ruta, {"activo": True}), 200)

    def test_dar_de_baja_por_edicion(self):
        """``PATCH {"activo": false}`` es la misma baja que ``DELETE``: también D-RH, en todos
        los recursos con ``activo`` (el front la ofrece con D-RH en los seis)."""
        area = Area.objects.create(departamento=self.a["departamento"], nombre="Bordado")
        contrato = Contrato.objects.create(empleado=self.empleado, fecha_inicio=date(2026, 1, 1), salario="1.00")
        incidencia = Incidencia.objects.create(empleado=self.empleado, fecha=date(2026, 3, 2))
        for recurso, obj, nombre in (
            ("contratos", contrato, "un contrato"), ("incidencias", incidencia, "una incidencia"),
            ("areas", area, "un área"), ("turnos", self.turno, "un turno"),
            ("empleados", self.empleado, "un empleado"), ("puestos", self.a["puesto"], "un puesto"),
        ):
            with self.subTest(recurso=recurso):
                ruta = f"{recurso}/{obj.pk}/"
                # Mandar el valor que ya tiene no es una baja.
                self.assertEqual(self._estado(self.edicion, "patch", ruta, {"activo": True}), 200)
                self._exige_d_rh(
                    obj, ruta, {"activo": False}, f"Dar de baja {nombre} requiere el permiso D-RH.",
                    "activo", True, False,
                )
                # Ni editar a uno que ya está de baja.
                self.assertEqual(self._estado(self.edicion, "patch", ruta, {"activo": False}), 200)

    def test_reactivar_una_incidencia(self):
        incidencia = Incidencia.objects.create(empleado=self.empleado, fecha=date(2026, 3, 2), activo=False)

        self._exige_d_rh(
            incidencia, f"incidencias/{incidencia.pk}/", {"activo": True, "descripcion": "x"},
            "Reactivar una incidencia requiere el permiso D-RH.", "activo", False, True,
        )

    def test_reactivar_un_catalogo_o_contrato_sigue_en_e_rh(self):
        """El front no ofrece reactivarlos: la API conserva la regla general de edición."""
        self.turno.soft_delete()

        self.assertEqual(self._estado(self.edicion, "patch", f"turnos/{self.turno.pk}/", {"activo": True}), 200)

    def test_justificar_una_asistencia(self):
        asistencia = Asistencia.objects.create(empleado=self.empleado, turno=self.turno, fecha=date(2026, 3, 2))
        ruta = f"asistencias/{asistencia.pk}/"

        self.assertEqual(self._estado(self.edicion, "patch", ruta, {"observaciones": "x"}), 200)
        self._exige_d_rh(
            asistencia, ruta, {"estado": "justificada", "observaciones": "y"},
            "Justificar una asistencia requiere el permiso D-RH.", "estado", "falta", "justificada",
        )
        # Corregir un registro ya justificado sigue siendo E-RH.
        self.assertEqual(
            self._estado(self.edicion, "patch", ruta, {"estado": "justificada", "observaciones": "z"}), 200,
        )
        # Quitar la justificación: el front manda ``falta`` y el servidor deriva el estado.
        self._exige_d_rh(
            asistencia, ruta, {"estado": "falta", "observaciones": "w"},
            "Quitar la justificación de una asistencia requiere el permiso D-RH.", "estado", "justificada", "falta",
        )
        # Por PUT es la misma regla.
        Asistencia.objects.filter(pk=asistencia.pk).update(estado="justificada")
        completa = {
            "empleado": self.empleado.pk, "turno": self.turno.pk, "fecha": "2026-03-02", "estado": "puntual",
        }
        self.assertEqual(self._estado(self.edicion, "put", ruta, completa), 403)
        self.assertEqual(self._estado(self.edicion, "put", ruta, {**completa, "estado": "justificada"}), 200)
        self.assertEqual(self._estado(self.borrado, "put", ruta, completa), 200)

    def test_crear_una_asistencia_ya_justificada(self):
        datos = {"empleado": self.empleado.pk, "turno": self.turno.pk, "fecha": "2026-03-03", "estado": "justificada"}

        resp = self._client(self.edicion).post(ASISTENCIAS_URL, datos, format="json")
        self.assertEqual(
            (resp.status_code, resp.json()),
            (403, {"detail": "Justificar una asistencia requiere el permiso D-RH."}),
        )
        self.assertFalse(Asistencia.objects.exists())
        resp = self._client(self.borrado).post(ASISTENCIAS_URL, datos, format="json")
        self.assertEqual((resp.status_code, resp.json()["estado"]), (201, "justificada"))
        # Marcar falta, sin justificar, sigue siendo E-RH.
        for extra in ({"fecha": "2026-03-04", "estado": "falta"}, {"fecha": "2026-03-05"}):
            sin_justificar = {k: v for k, v in datos.items() if k != "estado"} | extra
            self.assertEqual(self._estado(self.edicion, "post", "asistencias/", sin_justificar), 201)

    def test_devolver_productividad_a_borrador(self):
        registro = Productividad.objects.create(
            empresa=self.a["empresa"], departamento=self.a["departamento"], empleado=self.empleado,
            fecha=date(2026, 3, 2), meta_unidad=self.unidad,
        )
        ruta = f"productividad/{registro.pk}/"

        # Confirmar es E-RH, y editar sin cambiar el estado también.
        self.assertEqual(self._estado(self.edicion, "patch", ruta, {"estado": "borrador", "descripcion": "x"}), 200)
        self.assertEqual(self._estado(self.edicion, "patch", ruta, {"estado": "confirmado"}), 200)
        self._exige_d_rh(
            registro, ruta, {"estado": "borrador", "descripcion": "y"},
            "Devolver a borrador un registro de productividad requiere el permiso D-RH.",
            "estado", "confirmado", "borrador",
        )

    # --- Fuera de RH ------------------------------------------------------

    def test_calidad_y_envios_siguen_sin_r_rh(self):
        """Inspectores y choferes se leen del modelo, no de ``/hr/``."""
        Empleado.objects.filter(pk=self.empleado.pk).update(es_chofer=True)
        usuario = self._usuario_con("R-WMS-RECEPCIONES", "C-WMS-ENVIO")

        calidad = self._client(usuario).get("/api/v1/compras/calidad-inspecciones/onboarding/")
        envios = self._client(usuario).get("/api/v1/wms/despachos/onboarding/")

        self.assertEqual((calidad.status_code, envios.status_code), (200, 200))
        self.assertEqual([i["id"] for i in calidad.json()["inspectores"]], [self.empleado.pk])
        self.assertEqual([c["id"] for c in envios.json()["choferes"]], [self.empleado.pk])
        self.assertEqual(self._estado(usuario, "get", "empleados/selector/"), 403)


class EdicionConDRHTests(_PermisosRhBase):
    """EC-1150, revisión: qué código pide cada edición y que se decida sobre la fila
    bloqueada. Los cambios que el front ofrece con D-RH no piden además E-RH."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.solo_d = cls._usuario_con("R-RH", "D-RH")

    def _patch(self, user, ruta, cambio):
        resp = self._client(user).patch(f"/api/v1/hr/{ruta}", cambio, format="json")
        return resp.status_code, resp.json().get("detail")

    def _asistencia(self, **kwargs):
        datos = {"empleado": self.empleado, "turno": self.turno, "fecha": date(2026, 3, 2)} | kwargs
        return Asistencia.objects.create(**datos)

    def _productividad(self, **kwargs):
        return Productividad.objects.create(
            empresa=self.a["empresa"], departamento=self.a["departamento"], empleado=self.empleado,
            fecha=date(2026, 3, 2), meta_unidad=self.unidad, **kwargs,
        )

    # --- D-RH sin E-RH ----------------------------------------------------

    def test_las_transiciones_bastan_con_d_rh_y_los_demas_campos_piden_e_rh(self):
        incidencia = Incidencia.objects.create(empleado=self.empleado, fecha=date(2026, 3, 2), activo=False)
        contrato = Contrato.objects.create(empleado=self.empleado, fecha_inicio=date(2026, 1, 1), salario="1.00")
        nomina = Nomina.objects.create(
            empresa=self.a["empresa"], sucursal=self.a["sucursal"], empleado=self.empleado,
            periodo_inicio=date(2026, 1, 1), periodo_fin=date(2026, 1, 15),
        )
        NominaDetalle.objects.create(nomina=nomina, concepto="Salario", tipo="percepcion", monto=Decimal("10.00"))
        nomina._recalcular_totales()
        de_baja = self._empleado(self.a, "E-BAJA")
        de_baja.soft_delete()
        for ruta, transicion, otro in (
            (f"empleados/{de_baja.pk}/", {"activo": True}, {"telefono": "9"}),
            (f"incidencias/{incidencia.pk}/", {"activo": True}, {"descripcion": "x"}),
            (f"contratos/{contrato.pk}/", {"activo": False}, {"salario": "2.00"}),
            (f"turnos/{self.turno.pk}/", {"activo": False}, {"nombre": "x"}),
            (f"asistencias/{self._asistencia().pk}/", {"estado": "justificada"}, {"observaciones": "x"}),
            (f"productividad/{self._productividad(estado='confirmado').pk}/", {"estado": "borrador"}, {"descripcion": "x"}),
            (f"nominas/{nomina.pk}/", {"estado": "pagada", "fecha_pago": "2026-01-15"}, {"observaciones": "x"}),
        ):
            with self.subTest(ruta=ruta):
                sin_e_rh = (403, "Editar otros datos del registro requiere el permiso E-RH.")
                self.assertEqual(self._patch(self.solo_d, ruta, {**transicion, **otro}), sin_e_rh)
                self.assertEqual(self._patch(self.solo_d, ruta, otro), sin_e_rh)
                self.assertEqual(self._patch(self.lectura, ruta, transicion)[0], 403)
                self.assertEqual(self._patch(self.solo_d, ruta, transicion), (200, None))
        nomina.refresh_from_db()
        self.assertEqual((nomina.estado, nomina.fecha_pago), ("pagada", date(2026, 1, 15)))

    def test_put_completo_con_solo_la_transicion_basta_con_d_rh(self):
        """Los campos que llegan con el valor guardado no cuentan como edición."""
        asistencia = self._asistencia(observaciones="igual")
        datos = {
            "empleado": self.empleado.pk, "turno": self.turno.pk, "fecha": "2026-03-02",
            "observaciones": "igual", "estado": "justificada",
        }

        self.assertEqual(self._estado(self.solo_d, "put", f"asistencias/{asistencia.pk}/", datos), 200)

    def test_d_rh_sin_e_rh_no_edita_ni_crea_en_el_resto(self):
        self.turno.soft_delete()

        # Reactivar un catálogo es una edición normal.
        self.assertEqual(self._estado(self.solo_d, "patch", f"turnos/{self.turno.pk}/", {"activo": True}), 403)
        for recurso in self.RECURSOS:
            with self.subTest(recurso=recurso):
                self.assertEqual(self._estado(self.solo_d, "post", f"{recurso}/", {}), 403)
        for recurso in ("calendarios", "control-horas", "vacaciones", "permisos-ausencias", "evaluaciones", "capacitaciones"):
            with self.subTest(recurso=recurso):
                self.assertEqual(self._estado(self.solo_d, "patch", f"{recurso}/0/", {}), 403)

    # --- Fila bloqueada ---------------------------------------------------

    def test_la_edicion_lee_y_compara_la_fila_bloqueada(self):
        for tabla, ruta, cambio in (
            ("empleados", f"empleados/{self.empleado.pk}/", {"telefono": "1"}),
            ("turnos", f"turnos/{self.turno.pk}/", {"nombre": "T"}),
            ("asistencias", f"asistencias/{self._asistencia().pk}/", {"observaciones": "x"}),
            ("productividad", f"productividad/{self._productividad().pk}/", {"descripcion": "x"}),
        ):
            with self.subTest(tabla=tabla):
                with CaptureQueriesContext(connection) as ctx:
                    self.assertEqual(self._estado(self.edicion, "patch", ruta, cambio), 200)
                lecturas = [q["sql"] for q in ctx.captured_queries if f'FROM "{tabla}"' in q["sql"]]
                self.assertIn(f'FOR UPDATE OF "{tabla}"', lecturas[0])
                with CaptureQueriesContext(connection) as ctx:
                    self.assertEqual(self._estado(self.edicion, "get", ruta), 200)
                self.assertFalse(any("FOR UPDATE" in q["sql"] for q in ctx.captured_queries))

    # --- Productividad confirmada -----------------------------------------

    def test_editar_productividad_confirmada_exige_d_rh(self):
        registro = self._productividad(estado="confirmado", resultado="1")
        ruta = f"productividad/{registro.pk}/"
        mensaje = "Editar un registro de productividad confirmado requiere el permiso D-RH."

        self.assertEqual(self._patch(self.edicion, ruta, {"resultado": "500"}), (403, mensaje))
        self.assertEqual(self._patch(self.edicion, ruta, {"resultado": "500", "estado": "confirmado"}), (403, mensaje))
        registro.refresh_from_db()
        self.assertEqual(registro.resultado, Decimal("1"))
        self.assertEqual(self._patch(self.borrado, ruta, {"resultado": "500"}), (200, None))
        registro.refresh_from_db()
        self.assertEqual((registro.resultado, registro.estado), (Decimal("500"), "confirmado"))

    # --- Mover una justificación ------------------------------------------

    def test_mover_una_justificacion_exige_d_rh(self):
        otro = self._empleado(self.a, "E-OTRO")
        justificada = self._asistencia(estado="justificada")
        ruta = f"asistencias/{justificada.pk}/"
        mensaje = "Cambiar el empleado o la fecha de una asistencia justificada requiere el permiso D-RH."

        for cambio in ({"fecha": "2026-03-05"}, {"empleado": otro.pk}):
            with self.subTest(cambio=cambio):
                self.assertEqual(self._patch(self.edicion, ruta, cambio), (403, mensaje))
        # Los mismos valores no la mueven.
        iguales = {"fecha": "2026-03-02", "empleado": self.empleado.pk, "observaciones": "x"}
        self.assertEqual(self._patch(self.edicion, ruta, iguales), (200, None))
        self.assertEqual(self._patch(self.borrado, ruta, {"fecha": "2026-03-05", "empleado": otro.pk}), (200, None))
        # Sin justificar, corregir la fecha sigue siendo E-RH.
        falta = self._asistencia(fecha=date(2026, 3, 9))
        self.assertEqual(self._patch(self.edicion, f"asistencias/{falta.pk}/", {"fecha": "2026-03-10"}), (200, None))

    def test_el_checador_completa_una_falta_justificada_con_e_rh(self):
        """Excepción documentada: la checada libera la justificación."""
        justificada = self._asistencia(estado="justificada")

        resp = self._client(self.edicion).post(
            ENTRADA_URL, {"empleado_id": self.empleado.pk, "fecha": "2026-03-02", "hora": "2026-03-02 08:00:00"},
            format="json",
        )

        # El empleado no tiene turno propio: sin él la checada es 400.
        self.assertEqual(resp.status_code, 400)
        Empleado.objects.filter(pk=self.empleado.pk).update(turno=self.turno)
        resp = self._client(self.edicion).post(
            ENTRADA_URL, {"empleado_id": self.empleado.pk, "fecha": "2026-03-02", "hora": "2026-03-02 08:00:00"},
            format="json",
        )
        self.assertEqual((resp.status_code, resp.json()["id"], resp.json()["estado"]), (200, justificada.pk, "puntual"))

    # --- fecha_baja -------------------------------------------------------

    def test_fecha_baja_de_hoy_o_anterior_en_un_activo_exige_d_rh(self):
        hoy = timezone.localdate()
        ruta = f"empleados/{self.empleado.pk}/"
        mensaje = "Poner una fecha de baja de hoy o anterior a un empleado activo requiere el permiso D-RH."

        for dias in (0, 400):
            fecha = (hoy - timedelta(days=dias)).isoformat()
            with self.subTest(dias=dias):
                self.assertEqual(self._patch(self.edicion, ruta, {"fecha_baja": fecha}), (403, mensaje))
        # Baja programada: sigue en E-RH, y también quitarla.
        futura = (hoy + timedelta(days=1)).isoformat()
        self.assertEqual(self._patch(self.edicion, ruta, {"fecha_baja": futura}), (200, None))
        # Adelantarla a hoy ya no.
        self.assertEqual(self._patch(self.edicion, ruta, {"fecha_baja": hoy.isoformat()}), (403, mensaje))
        self.assertEqual(self._patch(self.edicion, ruta, {"fecha_baja": None}), (200, None))
        self.assertEqual(self._patch(self.borrado, ruta, {"fecha_baja": hoy.isoformat()}), (200, None))
        # La fecha que ya tiene no es un cambio.
        self.assertEqual(self._patch(self.edicion, ruta, {"fecha_baja": hoy.isoformat(), "telefono": "1"}), (200, None))

    def test_corregir_la_fecha_baja_de_un_inactivo_sigue_en_e_rh(self):
        self.empleado.soft_delete()

        self.assertEqual(
            self._patch(self.edicion, f"empleados/{self.empleado.pk}/", {"fecha_baja": "2026-01-31"}), (200, None),
        )

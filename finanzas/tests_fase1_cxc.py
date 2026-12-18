"""Fase 1 CxC: blindaje de integridad (auditoría CxC, §10, puntos 1.1 a 1.10).

Una clase por punto. Reutiliza los dos inquilinos de ``finanzas.tests.FinanzasBase``
(``self.a`` y ``self.b``: empresa, sucursal, cliente, usuario con ``E-FIN-FACTURAS`` y
``R-CONTABILIDAD``, pedido PUE y series de folio). Se importa el módulo (no las clases)
para que el runner no vuelva a correr sus pruebas desde aquí.
"""
import importlib
import io
import json
import os
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.apps import apps as django_apps
from django.contrib import admin
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.db.models import PROTECT
from django.test import RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

import finanzas.tests as ft
from auditoria.models import AuditoriaEvento
from finanzas.admin import CobroDetalleInline, NotaCreditoDetalleInline
from finanzas.api import views as finanzas_views
from finanzas.models import (
    Cobro,
    CobroDetalle,
    ConciliacionBancaria,
    CuentaPorCobrar,
    Factura,
    MovimientoBancario,
    NotaCredito,
    Poliza,
)
from finanzas.services.cobro_service import CobroService
from finanzas.services.factura_timbrado_service import _es_rechazo
from finanzas.services.facturama.client import CODIGO_CONFIGURACION, FacturamaClient, estado_configuracion
from finanzas.services.facturama.exceptions import FacturamaAPIException
from finanzas.services.poliza_service import PolizaService
from nucleo.models import Sucursal
from terceros.models import Cliente
from usuarios.models import Usuario
from ventas.models import Pedido

COBROS_URL = ft.COBROS_URL
CXC_URL = ft.CXC_URL
FACTURAS_URL = ft.FACTURAS_URL
MOVIMIENTOS_URL = ft.MOVIMIENTOS_URL
POLIZAS_URL = ft.POLIZAS_URL
CFDI_URL = "/api/v1/finanzas/facturama/cfdi/"
ESTADO_FACTURAMA_URL = "/api/v1/finanzas/facturama/estado/"


def _sin_restricciones_1_9():
    """Los datos que dejaban los bugs ya no entran a la BD. Para probar lo que los detecta, se
    quitan las restricciones dentro de la transacción de la prueba (PostgreSQL revierte el DDL)."""
    with connection.cursor() as cursor:
        # Las FK de Django son diferidas: con revisiones pendientes PostgreSQL no altera la tabla.
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        for tabla, nombre in (
            ("cuentas_por_cobrar", "ck_cxc_saldo_entre_0_y_total"),
            ("cobro_detalle", "ck_cobro_detalle_importe_positivo"),
            ("cobro_detalle", "uq_cobro_detalle_cobro_cxc"),
        ):
            cursor.execute(f'ALTER TABLE "{tabla}" DROP CONSTRAINT "{nombre}"')
        cursor.execute("SET CONSTRAINTS ALL DEFERRED")


class Fase1Base(ft.FinanzasBase):
    def setUp(self):
        self.client_a = self._client(self.a["usuario"])
        self.cuenta = self._crear_cuenta_bancaria(self.a["empresa"])

    def _factura_con_cxc(self, folio="F-1", total="100.00", tenant=None, sucursal=None, **extra):
        t = tenant or self.a
        factura = Factura.objects.create(
            empresa=t["empresa"], sucursal=sucursal or t["sucursal"], cliente=t["cliente"], moneda=self.moneda,
            folio=folio, total=Decimal(total), estatus=Factura.FacturaStatus.EMITIDA, **extra,
        )
        cxc = CuentaPorCobrar.objects.create(
            empresa=t["empresa"], cliente=t["cliente"], factura=factura, total=Decimal(total), saldo=Decimal(total),
        )
        return factura, cxc

    def _cobro(self, cxcs, importe="40.00", **extra):
        """El cuerpo de ``buildCobroPayload`` del front."""
        return self.client_a.post(COBROS_URL, {
            "cliente": self.a["cliente"].pk, "cuenta_bancaria": self.cuenta.pk,
            "metodo_pago": "Transferencia", "referencia": "SPEI",
            "total_cobrado": str(Decimal(importe) * len(cxcs)),
            "cobro_detalles": [{"cxc": c.pk, "importe_aplicado": importe} for c in cxcs],
            **extra,
        }, format="json")

    @staticmethod
    def _eventos(obj):
        return AuditoriaEvento.objects.filter(tabla=obj._meta.db_table, id_registro=str(obj.pk)).order_by("pk")


class CxcClienteYVencimientoAuditadoTests(Fase1Base):
    """1.1 (C-09): el cliente de la CxC es el de su factura; vencimiento, referencia y
    observaciones se editan con su ``AuditoriaEvento``; el vencimiento editado en la factura
    pasa a su CxC."""

    def test_el_cliente_de_la_cxc_no_cambia(self):
        _, cxc = self._factura_con_cxc()
        otro = Cliente.objects.create(empresa=self.a["empresa"], nombre="Otro cliente")

        resp = self.client_a.patch(f"{CXC_URL}{cxc.pk}/", {"cliente": otro.pk}, format="json")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(list(resp.data), ["cliente"])
        cxc.refresh_from_db()
        self.assertEqual(cxc.cliente_id, self.a["cliente"].pk)
        # Reenviar el cliente vigente no es cambiarlo.
        resp = self.client_a.patch(f"{CXC_URL}{cxc.pk}/", {"cliente": self.a["cliente"].pk}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)

    def test_editar_el_vencimiento_queda_auditado(self):
        _, cxc = self._factura_con_cxc()
        CuentaPorCobrar.objects.filter(pk=cxc.pk).update(fecha_vencimiento=date(2027, 1, 15))

        resp = self.client_a.patch(f"{CXC_URL}{cxc.pk}/", {
            "fecha_vencimiento": "2027-02-15", "observaciones": "Acuerdo con el cliente",
        }, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        evento = self._eventos(cxc).get()
        self.assertEqual(
            (evento.accion, evento.modulo, evento.empresa_id, evento.usuario_id),
            ("UPDATE", "finanzas", self.a["empresa"].pk, self.a["usuario"].pk),
        )
        self.assertEqual(evento.antes_json, {"fecha_vencimiento": "2027-01-15", "observaciones": None})
        self.assertEqual(evento.despues_json, {"fecha_vencimiento": "2027-02-15", "observaciones": "Acuerdo con el cliente"})

    def test_sin_cambios_no_hay_evento(self):
        _, cxc = self._factura_con_cxc()

        resp = self.client_a.patch(f"{CXC_URL}{cxc.pk}/", {"observaciones": None, "saldo": "0.00"}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertFalse(self._eventos(cxc).exists())

    def test_editar_solo_escribe_las_columnas_editadas(self):
        # Un cobro aplicado mientras alguien edita la CxC: el UPDATE ya no reescribe el saldo
        # ni el estatus que se leyeron al inicio de la petición.
        _, cxc = self._factura_con_cxc()

        with CaptureQueriesContext(connection) as ctx:
            resp = self.client_a.patch(f"{CXC_URL}{cxc.pk}/", {"referencia": "OC-77"}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        updates = [q["sql"] for q in ctx.captured_queries if q["sql"].startswith('UPDATE "cuentas_por_cobrar"')]
        self.assertEqual(len(updates), 1, updates)
        self.assertIn('"referencia"', updates[0])
        for columna in ('"saldo"', '"estatus"', '"total"', '"cliente_id"'):
            self.assertNotIn(columna, updates[0])

    def test_el_vencimiento_de_la_factura_pasa_a_su_cxc(self):
        factura, cxc = self._factura_con_cxc(fecha_vencimiento=date(2027, 1, 15))
        CuentaPorCobrar.objects.filter(pk=cxc.pk).update(fecha_vencimiento=date(2027, 1, 15))

        resp = self.client_a.patch(f"{FACTURAS_URL}{factura.pk}/", {"fecha_vencimiento": "2027-03-01"}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        cxc.refresh_from_db()
        self.assertEqual(cxc.fecha_vencimiento, date(2027, 3, 1))
        evento = self._eventos(cxc).get()
        self.assertEqual(evento.antes_json, {"fecha_vencimiento": "2027-01-15"})
        self.assertEqual(evento.despues_json, {"fecha_vencimiento": "2027-03-01", "origen": "factura F-1"})

    def test_otro_campo_de_la_factura_no_toca_la_cxc(self):
        factura, cxc = self._factura_con_cxc(fecha_vencimiento=date(2027, 1, 15))
        CuentaPorCobrar.objects.filter(pk=cxc.pk).update(fecha_vencimiento=date(2027, 1, 20))

        resp = self.client_a.patch(f"{FACTURAS_URL}{factura.pk}/", {"observaciones": "Entrega parcial"}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        cxc.refresh_from_db()
        self.assertEqual(cxc.fecha_vencimiento, date(2027, 1, 20))
        self.assertFalse(self._eventos(cxc).exists())


class MovimientoBancarioAltaManualTests(Fase1Base):
    """1.2 (C-10, M-06): el alta manual no fija estatus, origen, cobro, pago, saldo,
    fecha de aplicación ni ``activo``; el saldo después del movimiento sí se guarda."""

    def test_el_alta_manual_ignora_los_campos_del_sistema_y_guarda_el_saldo(self):
        _, cxc = self._factura_con_cxc()
        borrador = Cobro.objects.create(
            empresa=self.a["empresa"], cliente=self.a["cliente"], cuenta_bancaria=self.cuenta,
            metodo_pago="Transferencia", total_cobrado=Decimal("10.00"), estatus=Cobro.Estatus.BORRADOR,
        )

        resp = self.client_a.post(MOVIMIENTOS_URL, {
            "cuenta_bancaria": self.cuenta.pk, "tipo_movimiento": "Abono", "importe": "250.00",
            "fecha": "2026-03-07", "concepto": "Depósito",
            # Lo que antes se podía mandar: con ``cobro`` el saldo no se movía, con ``estatus``
            # quedaba conciliado o cancelado sin serlo y ``activo: false`` lo escondía.
            "estatus": "Conciliado", "origen": "SPEI", "cobro": borrador.pk, "saldo": "999999.00",
            "fecha_aplicacion": "2026-03-08", "activo": False,
        }, format="json")

        self.assertEqual(resp.status_code, 201, resp.data)
        mb = MovimientoBancario.objects.get(pk=resp.data["id"])
        self.assertEqual(
            (mb.estatus, mb.origen, mb.cobro_id, mb.pago_id, mb.fecha_aplicacion, mb.activo),
            (MovimientoBancario.Estatus.PENDIENTE, MovimientoBancario.OrigenOpciones.MANUAL, None, None, None, True),
        )
        self.cuenta.refresh_from_db()
        self.assertEqual(self.cuenta.saldo_actual, Decimal("250.00"))
        self.assertEqual(mb.saldo, Decimal("250.00"))  # M-06: antes quedaba el enviado (o 0)
        self.assertEqual(resp.data["saldo"], "250.00")

    def test_el_saldo_de_cada_movimiento_es_el_de_la_cuenta_despues_de_el(self):
        for tipo, importe in (("Abono", "300.00"), ("Cargo", "120.50")):
            resp = self.client_a.post(MOVIMIENTOS_URL, {
                "cuenta_bancaria": self.cuenta.pk, "tipo_movimiento": tipo, "importe": importe, "fecha": "2026-03-07",
            }, format="json")
            self.assertEqual(resp.status_code, 201, resp.data)
        saldos = list(MovimientoBancario.objects.order_by("pk").values_list("saldo", flat=True))
        self.assertEqual(saldos, [Decimal("300.00"), Decimal("179.50")])


class AdminCobroYNotaDeCreditoTests(Fase1Base):
    """1.3 (C-05 parcial, N-06): en el admin, estatus, CFDI/REP y cancelación son de solo
    lectura como en ``FacturaAdmin``; fuera de Borrador, también lo que ya movió saldos; las
    líneas solo se tocan en Borrador; liberar un REP pendiente queda auditado."""

    def setUp(self):
        super().setUp()
        self.su = Usuario.objects.create(username="root@f1.test", email="root@f1.test", is_superuser=True, is_staff=True)
        self.request = RequestFactory().post("/admin/")
        self.request.user = self.su
        self.cobro_admin = admin.site._registry[Cobro]
        self.nota_admin = admin.site._registry[NotaCredito]

    def _cobro_orm(self, **extra):
        return Cobro.objects.create(
            empresa=self.a["empresa"], cliente=self.a["cliente"], cuenta_bancaria=self.cuenta,
            metodo_pago="Transferencia", total_cobrado=Decimal("10.00"), **extra,
        )

    def test_cobro_aplicado_no_edita_lo_fiscal_ni_el_estatus(self):
        aplicado = self._cobro_orm(estatus=Cobro.Estatus.APLICADO, folio="COB-1", rep_uuid="REP-UUID-1")
        campos = set(self.cobro_admin.get_readonly_fields(self.request, aplicado))
        for campo in ("estatus", "folio", "total_cobrado", "fecha_cobro", "cuenta_bancaria", "cliente",
                      "referencia_operacion", "rep_uuid", "rep_pendiente", "motivo_cancelacion", "rep_cancelado_uuid"):
            self.assertIn(campo, campos)

        borrador = self._cobro_orm(estatus=Cobro.Estatus.BORRADOR)
        campos = set(self.cobro_admin.get_readonly_fields(self.request, borrador))
        self.assertIn("estatus", campos)
        self.assertIn("rep_uuid", campos)
        for campo in ("total_cobrado", "fecha_cobro", "cuenta_bancaria"):
            self.assertNotIn(campo, campos)

    def test_liberar_un_rep_pendiente_queda_auditado(self):
        pendiente = self._cobro_orm(estatus=Cobro.Estatus.APLICADO, folio="COB-2", rep_pendiente=True)
        self.assertNotIn("rep_pendiente", self.cobro_admin.get_readonly_fields(self.request, pendiente))

        pendiente.rep_pendiente = False
        self.cobro_admin.save_model(self.request, pendiente, SimpleNamespace(changed_data=["rep_pendiente"]), True)

        evento = self._eventos(pendiente).get()
        self.assertEqual((evento.antes_json, evento.despues_json), ({"rep_pendiente": True}, {"rep_pendiente": False}))
        self.assertEqual((evento.accion, evento.usuario_id, evento.empresa_id), ("UPDATE", self.su.pk, self.a["empresa"].pk))
        # Con el REP ya timbrado no hay nada que liberar.
        timbrado = self._cobro_orm(estatus=Cobro.Estatus.APLICADO, folio="COB-3", rep_uuid="REP-UUID-3", rep_pendiente=True)
        self.assertIn("rep_pendiente", self.cobro_admin.get_readonly_fields(self.request, timbrado))

    def test_el_alta_desde_el_admin_nace_en_borrador(self):
        cobro = Cobro(
            empresa=self.a["empresa"], cliente=self.a["cliente"], cuenta_bancaria=self.cuenta,
            metodo_pago="Transferencia", total_cobrado=Decimal("10.00"),
        )
        self.assertEqual(cobro.estatus, Cobro.Estatus.APLICADO)  # el default del modelo

        self.cobro_admin.save_model(self.request, cobro, SimpleNamespace(changed_data=[]), False)

        cobro.refresh_from_db()
        self.assertEqual(cobro.estatus, Cobro.Estatus.BORRADOR)
        self.assertFalse(self._eventos(cobro).exists())  # un alta no es un cambio

    def test_las_lineas_solo_se_tocan_en_borrador(self):
        aplicado = self._cobro_orm(estatus=Cobro.Estatus.APLICADO)
        borrador = self._cobro_orm(estatus=Cobro.Estatus.BORRADOR)
        inline = CobroDetalleInline(Cobro, admin.site)
        for permiso in (inline.has_add_permission, inline.has_change_permission, inline.has_delete_permission):
            with self.subTest(permiso=permiso.__name__):
                self.assertFalse(permiso(self.request, aplicado))
                self.assertTrue(permiso(self.request, borrador))
        self.assertTrue(inline.has_add_permission(self.request, None))  # alta del cobro

    def test_nota_de_credito(self):
        factura, _ = self._factura_con_cxc()
        emitida = NotaCredito.objects.create(
            factura=factura, cliente=self.a["cliente"], folio="NC-1", total=Decimal("5.00"),
            estatus=NotaCredito.Estatus.EMITIDA,
        )
        borrador = NotaCredito.objects.create(
            factura=factura, cliente=self.a["cliente"], folio="NC-2", total=Decimal("5.00"),
            estatus=NotaCredito.Estatus.BORRADOR,
        )
        campos = set(self.nota_admin.get_readonly_fields(self.request, emitida))
        for campo in ("estatus", "cfdi_uuid", "cfdi_pendiente", "cfdi_cancelado", "total", "folio", "factura"):
            self.assertIn(campo, campos)
        campos = set(self.nota_admin.get_readonly_fields(self.request, borrador))
        self.assertIn("cfdi_uuid", campos)
        self.assertNotIn("total", campos)
        inline = NotaCreditoDetalleInline(NotaCredito, admin.site)
        self.assertFalse(inline.has_change_permission(self.request, emitida))
        self.assertTrue(inline.has_change_permission(self.request, borrador))


class DiagnosticoFase1Tests(ft.MotorPolizasBase):
    """1.4 (N-25) y 1.9: las revisiones nuevas de ``diagnosticar_finanzas`` y la revisión
    previa de la migración de restricciones. Todo de solo lectura."""

    def setUp(self):
        super().setUp()
        self.cuenta = self._crear_cuenta_bancaria(self.empresa)

    def _hallazgos(self):
        salida = io.StringIO()
        call_command("diagnosticar_finanzas", empresa=[self.empresa.pk], muestras=0, como_json=True, stdout=salida)
        return {h["clave"]: h for h in json.loads(salida.getvalue())["empresas"][0]["hallazgos"]}

    def _factura_con_cxc(self, folio, total="100.00", **extra):
        factura = Factura.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.a["cliente"], moneda=self.moneda,
            folio=folio, total=Decimal(total), estatus=Factura.FacturaStatus.EMITIDA, **extra,
        )
        cxc = CuentaPorCobrar.objects.create(
            empresa=self.empresa, cliente=self.a["cliente"], factura=factura, total=Decimal(total), saldo=Decimal(total),
        )
        return factura, cxc

    def _cobro(self, cxc, importe, total=None, **extra):
        cobro = Cobro.objects.create(
            empresa=self.empresa, cliente=self.a["cliente"], cuenta_bancaria=self.cuenta, metodo_pago="Transferencia",
            total_cobrado=Decimal(total or importe), **extra,
        )
        CobroDetalle.objects.create(cobro=cobro, cxc=cxc, importe_aplicado=Decimal(importe))
        return cobro

    def test_revisiones_de_cobranza(self):
        Pedido.objects.filter(pk=self.a["pedido"].pk).update(metodo_pago="PPD")
        _, ppd = self._factura_con_cxc("F-PPD", pedido=self.a["pedido"])
        timbre = timezone.now() - timedelta(days=1)
        self._cobro(ppd, "10.00", folio="COB-0", fecha_cobro=date(2026, 2, 27),
                    estatus=Cobro.Estatus.CANCELADO, fecha_cancelacion=timezone.now())  # cancelado después del REP
        self._cobro(ppd, "10.00", folio="COB-1", fecha_cobro=date(2026, 3, 1))  # PPD sin REP
        self._cobro(ppd, "10.00", folio="COB-2", fecha_cobro=date(2026, 3, 2), rep_uuid="REP-2",
                    rep_fecha_timbrado=timbre)
        _, otra = self._factura_con_cxc("F-OTRO")
        CuentaPorCobrar.objects.filter(pk=otra.pk).update(
            cliente=Cliente.objects.create(empresa=self.empresa, nombre="Otro cliente"))
        self._cobro(otra, "40.00", total="50.00", folio="COB-3")  # el banco recibió 50, la CxC bajó 40
        Factura.objects.create(empresa=self.empresa, sucursal=self.sucursal, cliente=self.a["cliente"],
                               moneda=self.moneda, folio="F-BORR", cfdi_uuid="0a1b2c3d-0000-4000-8000-0000000000f1")
        type(self.cuenta).objects.filter(pk=self.cuenta.pk).update(saldo_actual=Decimal("100.00"))  # sin movimientos

        h = self._hallazgos()

        self.assertEqual(h["cobros_ppd_sin_rep"]["cantidad"], 1)
        self.assertIn("COB-1", h["cobros_ppd_sin_rep"]["filas"][0])
        self.assertEqual(h["rep_desalineados"]["cantidad"], 2)
        self.assertTrue(all("COB-2" in fila for fila in h["rep_desalineados"]["filas"]))
        self.assertEqual(h["cxc_cliente_distinto"]["cantidad"], 1)
        self.assertIn("F-OTRO", h["cxc_cliente_distinto"]["filas"][0])
        self.assertEqual(h["cobros_lineas_vs_total"]["cantidad"], 1)
        self.assertIn("COB-3", h["cobros_lineas_vs_total"]["filas"][0])
        self.assertEqual(h["borradores_timbrados"]["cantidad"], 1)
        self.assertIn("F-BORR", h["borradores_timbrados"]["filas"][0])
        self.assertEqual(h["bancos_saldo_vs_movimientos"]["cantidad"], 1)
        self.assertEqual(h["cxc_saldo_fuera_de_rango"]["cantidad"], 0)
        self.assertEqual(h["cobro_lineas_invalidas"]["cantidad"], 0)
        self.assertNotIn("facturas_emitidas_sin_cfdi", h)  # la empresa no es la de Facturama

    def test_facturas_emitidas_sin_timbrar_de_la_empresa_de_facturama(self):
        self._factura_con_cxc("F-SIN", cfdi_uuid="")
        self._factura_con_cxc("F-PEND", cfdi_pendiente=True)  # ya sale en timbrados_sin_confirmar
        self._factura_con_cxc("F-OK", cfdi_uuid="0a1b2c3d-0000-4000-8000-0000000000f2")

        with override_settings(FACTURAMA_EMPRESA_CODIGO=self.empresa.codigo):
            h = self._hallazgos()

        self.assertEqual(h["facturas_emitidas_sin_cfdi"]["cantidad"], 1)
        self.assertIn("F-SIN", h["facturas_emitidas_sin_cfdi"]["filas"][0])

    def test_lo_que_impediria_las_restricciones_de_la_bd(self):
        _, cxc = self._factura_con_cxc("F-1")
        cobro = self._cobro(cxc, "10.00", folio="COB-9")
        migracion = importlib.import_module("finanzas.migrations.0064_cxc_restricciones_integridad")
        migracion._verificar_datos(django_apps, None)  # datos sanos: pasa
        _sin_restricciones_1_9()
        CuentaPorCobrar.objects.filter(pk=cxc.pk).update(saldo=Decimal("-5.00"))
        CobroDetalle.objects.create(cobro=cobro, cxc=cxc, importe_aplicado=Decimal("0.00"))  # sin importe y repetida

        h = self._hallazgos()

        self.assertEqual(h["cxc_saldo_fuera_de_rango"]["cantidad"], 1)
        self.assertEqual(h["cobro_lineas_invalidas"]["cantidad"], 2)
        self.assertEqual(h["cxc_saldo_fuera_de_rango"]["nivel"], "CRÍTICO")
        # La migración se detiene con un mensaje claro y sin tocar nada.
        with self.assertRaises(RuntimeError) as ctx:
            migracion._verificar_datos(django_apps, None)
        mensaje = str(ctx.exception)
        self.assertIn("1 CxC con saldo fuera de 0..total", mensaje)
        self.assertIn("1 líneas de cobro con importe menor o igual a 0", mensaje)
        self.assertIn(f"1 líneas de cobro con la CxC repetida en el mismo cobro (pares cobro, CxC), primeros: [({cobro.pk}, {cxc.pk})]", mensaje)
        self.assertEqual(CuentaPorCobrar.objects.get(pk=cxc.pk).saldo, Decimal("-5.00"))


@override_settings(FACTURAMA_USERNAME="usuario", FACTURAMA_PASSWORD="secreto", ENVIRONMENT="development",
                   FACTURAMA_PERMITIR_SANDBOX=False)
class FacturamaConfiguracionTests(Fase1Base):
    """1.5 (N-05 parcial): en el servidor de producción el cliente se niega a timbrar contra
    el sandbox o sin credenciales; fuera de producción solo informa. ``GET facturama/estado/``."""

    SANDBOX = "https://apisandbox.facturama.mx"
    PRODUCCION = "https://api.facturama.mx"

    def _en(self, vercel_env):
        return patch.dict(os.environ, {"VERCEL_ENV": vercel_env})

    def test_produccion_contra_el_sandbox_falla_cerrado(self):
        with self._en("production"), override_settings(FACTURAMA_BASE_URL=self.SANDBOX):
            estado = estado_configuracion()
            with patch("finanzas.services.facturama.client.requests.request") as llamada:
                with self.assertRaises(FacturamaAPIException) as ctx:
                    FacturamaClient()._request("GET", "cfdi")
        self.assertEqual(
            {k: estado[k] for k in ("ambiente", "host", "servidor_produccion", "listo", "bloquea")},
            {"ambiente": "sandbox", "host": "apisandbox.facturama.mx", "servidor_produccion": True,
             "listo": False, "bloquea": True},
        )
        self.assertIn("FACTURAMA_BASE_URL=https://api.facturama.mx", estado["motivo"])
        self.assertEqual(ctx.exception.code, CODIGO_CONFIGURACION)
        llamada.assert_not_called()
        # No se llamó: no hay CFDI y la reserva del timbrado se libera.
        self.assertTrue(_es_rechazo(ctx.exception))

    def test_produccion_lista_y_sandbox_a_proposito(self):
        with self._en("production"), override_settings(FACTURAMA_BASE_URL=self.PRODUCCION):
            self.assertEqual((estado_configuracion()["ambiente"], estado_configuracion()["listo"]), ("produccion", True))
        with self._en("production"), override_settings(FACTURAMA_BASE_URL=self.SANDBOX, FACTURAMA_PERMITIR_SANDBOX=True):
            self.assertTrue(estado_configuracion()["listo"])
        with self._en(""), override_settings(FACTURAMA_BASE_URL=self.SANDBOX, ENVIRONMENT="production"):
            self.assertTrue(estado_configuracion()["bloquea"])  # producción fuera de Vercel

    def test_fuera_de_produccion_el_cliente_llama_como_antes(self):
        respuesta = MagicMock(status_code=200, content=b"[]")
        respuesta.json.return_value = []
        with self._en("preview"), override_settings(FACTURAMA_BASE_URL=self.SANDBOX, FACTURAMA_USERNAME=""):
            estado = estado_configuracion()
            with patch("finanzas.services.facturama.client.requests.request", return_value=respuesta) as llamada:
                FacturamaClient()._request("GET", "cfdi")
        self.assertEqual((estado["listo"], estado["bloquea"], estado["credenciales"]), (False, False, False))
        llamada.assert_called_once()

    def test_sin_credenciales_en_produccion_no_llama(self):
        with self._en("production"), override_settings(FACTURAMA_BASE_URL=self.PRODUCCION, FACTURAMA_PASSWORD=""):
            self.assertIn("faltan FACTURAMA_USERNAME y FACTURAMA_PASSWORD", estado_configuracion()["motivo"])
            with patch("finanzas.services.facturama.client.requests.request") as llamada:
                with self.assertRaises(FacturamaAPIException):
                    FacturamaClient()._request("POST", "3/cfdis", json={})
        llamada.assert_not_called()

    def test_endpoint_de_estado(self):
        su = Usuario.objects.create(username="su@f1.test", email="su@f1.test", empresa=self.a["empresa"], is_superuser=True)
        with self._en("production"), override_settings(FACTURAMA_BASE_URL=self.SANDBOX):
            resp = self._client(su).get(ESTADO_FACTURAMA_URL)
            sin_permiso = self.client_a.get(ESTADO_FACTURAMA_URL)

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(
            set(resp.data), {"ambiente", "host", "servidor_produccion", "credenciales", "listo", "motivo", "bloquea"})
        self.assertFalse(resp.data["listo"])
        self.assertNotIn("secreto", json.dumps(resp.data))
        self.assertEqual(sin_permiso.status_code, 403)


class FacturamaPassthroughTests(Fase1Base):
    """1.6 (N-04): ``POST facturama/cfdi/`` ya no timbra; solo se descargan CFDI ``issued``; el
    detalle y el listado se acotan a los CFDI que el usuario ve, sucursal incluida (#753)."""

    def setUp(self):
        super().setUp()
        self.servicio = MagicMock()
        self.servicio.get_cfdi_file.return_value = {"Content": "PD94"}
        self.servicio.get_cfdi.return_value = {"Id": "fac-a"}
        parche = patch.object(finanzas_views.FacturamaCfdiEmisionViewSet, "service_class", return_value=self.servicio)
        parche.start()
        self.addCleanup(parche.stop)
        self._factura_con_cxc(facturama_id="fac-a")
        self._factura_con_cxc(folio="F-B", tenant=self.b, facturama_id="fac-b")
        self.su = Usuario.objects.create(username="su@f1.test", email="su@f1.test", empresa=self.a["empresa"], is_superuser=True)

    def test_post_ya_no_timbra(self):
        resp = self._client(self.su).post(CFDI_URL, {"Receiver": {"Rfc": "XAXX010101000"}}, format="json")
        self.assertEqual(resp.status_code, 405)
        self.assertEqual(self._client(self.a["usuario"]).post(CFDI_URL, {}, format="json").status_code, 403)
        self.servicio.create_cfdi_emision.assert_not_called()

    def test_solo_se_descargan_cfdi_emitidos(self):
        xml = f"{CFDI_URL}xml/issued/fac-a/"
        self.assertEqual(self.client_a.get(xml).status_code, 200)
        self.servicio.get_cfdi_file.reset_mock()
        for url in (xml.replace("issued", "received"), xml.replace("issued", "payroll"),
                    f"{CFDI_URL}acuse/pdf/received/fac-a/"):
            with self.subTest(url=url):
                self.assertEqual(self.client_a.get(url).status_code, 404)
        self.servicio.get_cfdi_file.assert_not_called()
        self.servicio.get_cfdi_acknowledgement.assert_not_called()

    def test_la_descarga_respeta_la_sucursal(self):
        otra = Sucursal.objects.create(empresa=self.a["empresa"], codigo="SLT", nombre="Saltillo")
        de_otra = Usuario.objects.create(
            username="slt@acme.test", email="slt@acme.test", empresa=self.a["empresa"], sucursal_default=otra)

        self.assertEqual(self._client(de_otra).get(f"{CFDI_URL}xml/issued/fac-a/").status_code, 404)
        self.servicio.get_cfdi_file.assert_not_called()

    def test_detalle_y_listado_solo_de_lo_visible(self):
        self.servicio.list_cfdis.return_value = [{"Id": "fac-a"}, {"Id": "fac-b"}, {"Id": "nomina-1"}, "basura"]
        cliente = self._client(self.su)

        with CaptureQueriesContext(connection) as ctx:
            listado = cliente.get(CFDI_URL)

        self.assertEqual(listado.status_code, 200, listado.data)
        self.assertEqual(listado.data, [{"Id": "fac-a"}])
        self.assertLessEqual(len([q for q in ctx.captured_queries if q["sql"].startswith("SELECT")]), 6)
        self.assertEqual(cliente.get(f"{CFDI_URL}fac-a/").status_code, 200)
        self.assertEqual(cliente.get(f"{CFDI_URL}fac-b/").status_code, 404)
        self.assertEqual(cliente.get(f"{CFDI_URL}nomina-1/").status_code, 404)
        self.servicio.get_cfdi.assert_called_once_with("fac-a")
        # Una respuesta que no es lista no se puede acotar: vacía.
        self.servicio.list_cfdis.return_value = {"Message": "algo"}
        self.assertEqual(cliente.get(CFDI_URL).data, [])


class FechaDelCobroTests(Fase1Base):
    """1.7 (C-13 parcial): un cobro no se aplica con fecha futura ni dentro del periodo de una
    conciliación cerrada de su cuenta. Un Borrador sí se guarda con cualquier fecha."""

    def test_no_se_aplica_un_cobro_con_fecha_futura(self):
        _, cxc = self._factura_con_cxc()
        manana = (timezone.localdate() + timedelta(days=1)).isoformat()

        resp = self._cobro([cxc], fecha_cobro=manana, estatus="Aplicado")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(resp.data, {"fecha_cobro": ["La fecha del cobro no puede ser posterior a hoy."]})
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("100.00"))
        self.assertFalse(Cobro.objects.filter(estatus=Cobro.Estatus.APLICADO).exists())
        self.assertFalse(MovimientoBancario.objects.exists())

    def test_el_borrador_con_fecha_futura_se_aplica_con_la_fecha_del_deposito(self):
        _, cxc = self._factura_con_cxc()
        manana = timezone.localdate() + timedelta(days=1)
        creado = self._cobro([cxc], fecha_cobro=manana.isoformat(), estatus="Borrador")
        self.assertEqual(creado.status_code, 201, creado.data)
        url = f"{COBROS_URL}{creado.data['id']}/"

        resp = self.client_a.patch(url, {"estatus": "Aplicado"}, format="json")
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(list(resp.data), ["fecha_cobro"])

        resp = self.client_a.patch(url, {"estatus": "Aplicado", "fecha_cobro": timezone.localdate().isoformat()}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        cxc.refresh_from_db()
        self.assertEqual(cxc.saldo, Decimal("60.00"))

    def test_no_se_aplica_dentro_de_una_conciliacion_cerrada(self):
        _, cxc = self._factura_con_cxc()
        cerrada = ConciliacionBancaria.objects.create(
            cuenta_bancaria=self.cuenta, fecha_inicio=date(2026, 3, 1), fecha_final=date(2026, 3, 31),
            estatus=ConciliacionBancaria.Estatus.CERRADA,
        )

        resp = self._cobro([cxc], fecha_cobro="2026-03-15", estatus="Aplicado")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(resp.data, {"fecha_cobro": [
            f"La fecha 2026-03-15 cae en la conciliación cerrada #{cerrada.pk} (del 2026-03-01 al 2026-03-31) "
            "de la cuenta bancaria: usa una fecha posterior o cancela primero la conciliación."
        ]})
        # Después del periodo, o con la conciliación en Borrador, sí.
        self.assertEqual(self._cobro([cxc], fecha_cobro="2026-04-01", estatus="Aplicado").status_code, 201)
        ConciliacionBancaria.objects.create(
            cuenta_bancaria=self.cuenta, fecha_inicio=date(2026, 5, 1), fecha_final=date(2026, 5, 31))
        self.assertEqual(self._cobro([cxc], fecha_cobro="2026-05-15", estatus="Aplicado").status_code, 201)
        # La de otra cuenta no cuenta.
        otra = self._crear_cuenta_bancaria(self.a["empresa"])
        ConciliacionBancaria.objects.create(
            cuenta_bancaria=otra, fecha_inicio=date(2026, 6, 1), fecha_final=date(2026, 6, 30),
            estatus=ConciliacionBancaria.Estatus.CERRADA)
        self.assertEqual(self._cobro([cxc], importe="10.00", fecha_cobro="2026-06-15", estatus="Aplicado").status_code, 201)


class PolizaAutomaticaSeCancelaConSuDocumentoTests(ft.MotorPolizasBase):
    """1.8 (N-17): ``polizas/{id}/cancelar/`` solo cancela pólizas manuales; la de un documento
    (y su contrapóliza) se cancela cancelando el documento."""

    def _cancelar(self, poliza):
        return self._client(self.a["usuario"]).post(
            f"{POLIZAS_URL}{poliza.pk}/cancelar/", {"motivo": ft.MOTIVO_PRUEBA}, format="json")

    def test_la_poliza_de_un_documento_no_se_cancela_sola(self):
        Factura.objects.filter(pk=self.factura.pk).update(folio="F-77")
        poliza = self._generar()

        resp = self._cancelar(poliza)

        self.assertEqual(resp.status_code, 400, resp.data)
        # La misma forma que «El documento ya está cancelado.» (``exigir_no_cancelado``).
        self.assertEqual(resp.data, {
            "estatus": "Esta póliza la generó la factura F-77: se cancela cancelando ese documento, que genera su contrapóliza.",
        })
        poliza.refresh_from_db()
        self.assertEqual(poliza.estatus, Poliza.PolizaStatus.CONTABILIZADA)
        self.assertFalse(Poliza.objects.filter(poliza_reversa_de=poliza).exists())

    def test_la_contrapoliza_tampoco(self):
        contrapoliza = PolizaService.cancelar(self._generar())  # lo que hace cancelar el documento

        resp = self._cancelar(contrapoliza)

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(resp.data, {
            "estatus": f"Esta contrapóliza la generó la cancelación de la factura #{self.factura.pk}: no se cancela.",
        })

    def test_la_manual_se_sigue_cancelando(self):
        poliza = self._generar()
        Poliza.objects.filter(pk=poliza.pk).update(origen_tipo=None, origen_id=None)

        resp = self._cancelar(poliza)

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertTrue(Poliza.objects.filter(poliza_reversa_de=poliza).exists())


class RestriccionesDeBDTests(Fase1Base):
    """1.9 (N-16): 0 <= saldo <= total en la CxC, importe > 0 y una sola línea por CxC en el
    cobro, también en la BD; la API responde 400 antes. ``CuentaPorCobrar.empresa`` es PROTECT."""

    def _viola(self, accion):
        with self.assertRaises(IntegrityError), transaction.atomic():
            accion()

    def test_la_bd_rechaza_saldos_fuera_de_rango(self):
        _, cxc = self._factura_con_cxc()
        self._viola(lambda: CuentaPorCobrar.objects.filter(pk=cxc.pk).update(saldo=Decimal("-0.01")))
        self._viola(lambda: CuentaPorCobrar.objects.filter(pk=cxc.pk).update(saldo=Decimal("100.01")))
        CuentaPorCobrar.objects.filter(pk=cxc.pk).update(saldo=Decimal("0.00"))
        CuentaPorCobrar.objects.filter(pk=cxc.pk).update(saldo=Decimal("100.00"))

    def test_la_bd_rechaza_lineas_sin_importe_o_repetidas(self):
        _, cxc = self._factura_con_cxc()
        cobro = Cobro.objects.create(
            empresa=self.a["empresa"], cliente=self.a["cliente"], cuenta_bancaria=self.cuenta,
            metodo_pago="Transferencia", total_cobrado=Decimal("10.00"), estatus=Cobro.Estatus.BORRADOR,
        )
        self._viola(lambda: CobroDetalle.objects.create(cobro=cobro, cxc=cxc, importe_aplicado=Decimal("0.00")))
        self._viola(lambda: CobroDetalle.objects.create(cobro=cobro, cxc=cxc, importe_aplicado=Decimal("-1.00")))
        CobroDetalle.objects.create(cobro=cobro, cxc=cxc, importe_aplicado=Decimal("10.00"))
        self._viola(lambda: CobroDetalle.objects.create(cobro=cobro, cxc=cxc, importe_aplicado=Decimal("5.00")))

    def test_la_api_responde_400_al_guardar_un_borrador_sin_importe(self):
        _, cxc = self._factura_con_cxc()
        for caso, linea in (("cero", {"cxc": cxc.pk, "importe_aplicado": "0.00"}),
                            ("negativo", {"cxc": cxc.pk, "importe_aplicado": "-5.00"}),
                            ("sin importe", {"cxc": cxc.pk})):
            with self.subTest(caso=caso):
                resp = self.client_a.post(COBROS_URL, {
                    "cliente": self.a["cliente"].pk, "cuenta_bancaria": self.cuenta.pk, "estatus": "Borrador",
                    "total_cobrado": "0.00", "cobro_detalles": [linea],
                }, format="json")
                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertEqual(resp.data, {"cobro_detalles": ["Cada importe aplicado debe ser mayor a 0."]})
        self.assertFalse(Cobro.objects.exists())
        # Con importe, y sin líneas, el Borrador se guarda como siempre.
        self.assertEqual(self._cobro([cxc], estatus="Borrador").status_code, 201)
        self.assertEqual(self._cobro([], estatus="Borrador", total_cobrado="0.00").status_code, 201)

    def test_la_empresa_de_la_cxc_es_protect(self):
        self.assertIs(CuentaPorCobrar._meta.get_field("empresa").remote_field.on_delete, PROTECT)


class PosiblesCobrosDuplicadosTests(Fase1Base):
    """1.10 (N-18): al registrar un cobro, ``posibles_duplicados`` lista los cobros vigentes que
    el usuario ve con la misma cuenta, referencia de operación e importe. Solo avisa."""

    def _previo(self, cxc, referencia="SPEI-123", importe="40.00", **extra):
        resp = self._cobro([cxc], importe=importe, referencia_operacion=referencia, **extra)
        self.assertEqual(resp.status_code, 201, resp.data)
        return resp.data

    def test_avisa_sin_bloquear(self):
        _, cxc = self._factura_con_cxc(total="500.00")
        previo = self._previo(cxc)

        resp = self._cobro([cxc], referencia_operacion="spei-123 ")

        self.assertEqual(resp.status_code, 201, resp.data)  # se registró igual
        self.assertEqual(resp.data["posibles_duplicados"], [{
            "id": previo["id"], "folio": previo["folio"], "fecha_cobro": previo["fecha_cobro"], "estatus": "Aplicado",
        }])
        self.assertEqual(Cobro.objects.filter(estatus=Cobro.Estatus.APLICADO).count(), 2)

    def test_sin_coincidencia_la_lista_va_vacia(self):
        _, cxc = self._factura_con_cxc(total="500.00")
        self._previo(cxc)
        for caso, extra in (
            ("otro importe", {"importe": "41.00", "referencia_operacion": "SPEI-123"}),
            ("otra referencia", {"referencia_operacion": "SPEI-124"}),
            ("sin referencia", {}),
        ):
            with self.subTest(caso=caso):
                resp = self._cobro([cxc], **extra)
                self.assertEqual(resp.status_code, 201, resp.data)
                self.assertEqual(resp.data["posibles_duplicados"], [])

    def test_no_cuenta_cancelados_ni_lo_que_el_usuario_no_ve(self):
        _, cxc = self._factura_con_cxc(total="500.00")
        cancelado = self._previo(cxc)
        Cobro.objects.filter(pk=cancelado["id"]).update(estatus=Cobro.Estatus.CANCELADO)
        # Otra sucursal de la misma empresa, con la misma cuenta, referencia e importe.
        slt = Sucursal.objects.create(empresa=self.a["empresa"], codigo="SLT", nombre="Saltillo")
        _, cxc_slt = self._factura_con_cxc(folio="F-SLT", sucursal=slt)
        oculto = Cobro.objects.create(
            empresa=self.a["empresa"], sucursal=slt, cliente=self.a["cliente"], cuenta_bancaria=self.cuenta,
            metodo_pago="Transferencia", total_cobrado=Decimal("40.00"), referencia_operacion="SPEI-123",
        )
        CobroDetalle.objects.create(cobro=oculto, cxc=cxc_slt, importe_aplicado=Decimal("40.00"))

        resp = self._cobro([cxc], referencia_operacion="SPEI-123")

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data["posibles_duplicados"], [])

    def test_una_consulta_y_ninguna_sin_referencia(self):
        _, cxc = self._factura_con_cxc(total="500.00")
        self._previo(cxc)
        visibles = Cobro.objects.filter(empresa=self.a["empresa"])
        datos = {"cobro_id": 0, "cuenta_bancaria_id": self.cuenta.pk, "total_cobrado": "40.00"}
        with self.assertNumQueries(1):
            self.assertEqual(len(CobroService.posibles_duplicados(visibles, referencia_operacion="SPEI-123", **datos)), 1)
        with self.assertNumQueries(0):
            self.assertEqual(CobroService.posibles_duplicados(visibles, referencia_operacion="  ", **datos), [])

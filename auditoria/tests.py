"""Comportamiento esperado de la bitácora de documentos (#1062-#1065).

Pruebas solo con ``--settings=ERP.settings_test`` (Postgres local, ver CLAUDE.md).
"""
from decimal import Decimal
from unittest import mock

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from auditoria.api.views import REGLA_IMPORTES_POR_TIPO
from auditoria.bitacora import DOCUMENTOS, TIPOS, etiqueta_uniforme
from auditoria.models import BitacoraDocumento
from compras.models import Recepcion
from inventarios.models import Almacen
from nucleo.models import Empresa, Sucursal
from usuarios.models import Usuario


class EtiquetasTests(TestCase):
    def test_formato_oracion_y_acentos(self):
        self.assertEqual(etiqueta_uniforme("POR AUTORIZAR"), "Por autorizar")
        self.assertEqual(etiqueta_uniforme("Preparacion"), "Preparación")
        self.assertEqual(etiqueta_uniforme("Cancelado (legacy)"), "Cancelado")
        self.assertEqual(etiqueta_uniforme("EN_PROCESO"), "En proceso")
        self.assertEqual(etiqueta_uniforme(None), "")

    def test_tipos_unicos(self):
        self.assertEqual(len(TIPOS), len(DOCUMENTOS))


class ApiBitacoraEsperado(TestCase):
    """Contrato de ``/api/v1/auditoria/documentos/``:

    - 403 sin ``R-CORE`` ni ``R-CORE-REPORTES`` (superusuario y admin pasan).
    - Solo la empresa activa; no admins, solo sus ``sucursales_permitidas()``.
    - ``total`` es ``null`` sin permiso de importes.
    - ``?usuario=abc``, ``?fecha_desde=2026-13-01``, ``?tipo=xyz``, ``?accion=x`` → 400.
    - ``?ordering=`` y ``?search=`` se ignoran: el orden es siempre ``-id``.
    - ``linea-tiempo``: 400 sin ``tipo`` válido o ``documento_id``; 404 si el
      documento no es de la empresa; ``{"eventos", "truncado"}`` con los 500
      eventos más recientes en orden cronológico, incluyendo derivados
      (OC → recepción, picking → transferencia, factura → cobro).
    - Cada ``save()`` que cambia el estatus agrega una fila; uno sin cambios, ninguna.
    """


DOCUMENTOS_URL = "/api/v1/auditoria/documentos/"
#: Los tipos que guardan ``total`` en la bitácora (``Doc.total``).
TIPOS_CON_TOTAL = frozenset(doc.tipo for doc in DOCUMENTOS.values() if doc.total)
TIPOS_FINANZAS = frozenset(
    {"factura", "factura_proveedor", "cobro", "pago", "nota_credito", "movimiento_bancario"}
)
#: Origen de cada fila de prueba: la factura de proveedor y la devolución cuelgan de la
#: recepción, como en la operación, para verlas también en su línea de tiempo.
ORIGEN_RECEPCION = ("factura_proveedor", "devolucion_proveedor")


class BitacoraTotalPorModulo1848Tests(TestCase):
    """#1848: el ``total`` de cada fila de ``documentos/`` y ``linea-tiempo/`` sigue la
    regla de importes del módulo de su documento, no la del pedido para todos: pedido
    la de ventas (EC-784), OC y devolución a proveedor la de compras, salida a maquila
    ``R-PRODUCCION-COSTOS`` (#1211) y finanzas la lectura de su sección (#1243). Cada
    regla se evalúa una vez por petición: las consultas no crecen con las filas."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="BIT1848", razon_social="Bitacora 1848 SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="B18", nombre="Matriz 1848")
        almacen = Almacen.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, codigo="ALM", nombre="Almacen 1848",
        )
        capturista = Usuario.objects.create(
            username="almacen@b1848.test", email="almacen@b1848.test", empresa=cls.empresa,
        )
        cls.recepcion = Recepcion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, almacen=almacen, usuario=capturista,
            folio="RC-1848", fecha_recepcion=timezone.now(),
        )
        cls._filas(inicio=1)

    @classmethod
    def _filas(cls, inicio):
        """Una fila por cada tipo con ``total``, ids desde ``inicio``."""
        for i, tipo in enumerate(sorted(TIPOS_CON_TOTAL), start=inicio):
            de_la_recepcion = tipo in ORIGEN_RECEPCION
            BitacoraDocumento.objects.create(
                empresa_id=cls.empresa.pk, sucursal_id=cls.sucursal.pk, tipo_documento=tipo,
                documento_id=str(i), folio=f"F-{i}", accion=BitacoraDocumento.Accion.CREAR,
                total=Decimal("1234.50"),
                origen_tipo="recepcion" if de_la_recepcion else "",
                origen_id=cls.recepcion.pk if de_la_recepcion else None,
            )

    def _usuario(self, nombre, *, admin=False, departamento=None, permisos=()):
        from seguridad.models import Permiso, Rol, UsuarioPermiso, UsuarioRol

        usuario = Usuario.objects.create(
            username=f"{nombre}@b1848.test", email=f"{nombre}@b1848.test", empresa=self.empresa,
            sucursal_default=self.sucursal, is_admin_empresa=admin,
        )
        for clave in () if admin else ("R-CORE", *permisos):
            permiso, _ = Permiso.objects.get_or_create(clave=clave, defaults={"nombre": clave})
            UsuarioPermiso.objects.create(
                usuario=usuario, permiso=permiso, tipo=UsuarioPermiso.TIPO_GRANT, empresa=self.empresa,
            )
        if departamento:
            rol = Rol.objects.create(
                empresa=self.empresa, codigo=f"R-{departamento}-{usuario.pk}", nombre=departamento,
                estatus=Rol.Estatus.ACTIVO, clave_departamento=departamento,
            )
            UsuarioRol.objects.create(usuario=usuario, rol=rol, empresa=self.empresa)
        return usuario

    def _get(self, usuario, url=DOCUMENTOS_URL, params=None):
        api = APIClient()
        api.force_authenticate(usuario)
        respuesta = api.get(url, params or {"limit": 200})
        self.assertEqual(respuesta.status_code, 200, respuesta.content)
        return respuesta.json()

    def _visibles(self, usuario):
        """Tipos cuyo ``total`` ve ``usuario`` en el listado (todos traen fila)."""
        filas = [f for f in self._get(usuario)["results"] if f["tipo_documento"] in TIPOS_CON_TOTAL]
        self.assertEqual({f["tipo_documento"] for f in filas}, TIPOS_CON_TOTAL)
        for fila in filas:
            self.assertIn(fila["total"], (None, "1234.50"), fila)
        return {f["tipo_documento"] for f in filas if f["total"] is not None}

    def test_cada_tipo_con_total_tiene_la_regla_de_su_modulo(self):
        # Un tipo nuevo con ``total`` no puede caer en la regla de otro módulo.
        self.assertEqual(set(REGLA_IMPORTES_POR_TIPO), TIPOS_CON_TOTAL)

    def test_admin_ve_todos_los_totales(self):
        self.assertEqual(self._visibles(self._usuario("admin", admin=True)), TIPOS_CON_TOTAL)

    def test_sin_regla_de_importes_ningun_total(self):
        self.assertEqual(self._visibles(self._usuario("lector")), set())

    def test_ventas_no_ve_maquila_ni_finanzas(self):
        # Antes veía los 10: la regla del pedido valía para todos los tipos.
        self.assertEqual(
            self._visibles(self._usuario("ventas", departamento="VENTAS")),
            {"pedido", "orden_compra", "devolucion_proveedor"},
        )

    def test_oc_y_devolucion_siguen_la_regla_de_compras_aunque_se_separe_de_la_del_pedido(self):
        # Hoy las claves de compras incluyen las de ventas (mismo conjunto en la práctica);
        # si se separan, la bitácora sigue a compras y no a la del pedido.
        with mock.patch(
            "compras.services.orden_compra_view_service.CLAVES_CONTABILIDAD_COMPRAS", frozenset({"COMPRAS"}),
        ):
            self.assertEqual(self._visibles(self._usuario("ventas", departamento="VENTAS")), {"pedido"})
            self.assertEqual(
                self._visibles(self._usuario("compras", departamento="COMPRAS")),
                {"pedido", "orden_compra", "devolucion_proveedor"},
            )

    def test_salida_maquila_solo_con_costos_de_produccion(self):
        self.assertEqual(
            self._visibles(self._usuario("costos", permisos=("R-PRODUCCION-COSTOS",))), {"salida_maquila"},
        )

    def test_finanzas_con_la_lectura_de_su_seccion(self):
        casos = {
            "R-CONTABILIDAD": TIPOS_FINANZAS,
            "R-CONTABILIDAD-FACTURACION": {"factura"},
            "R-CONTABILIDAD-CXC": {"cobro"},
        }
        for codigo, esperado in casos.items():
            with self.subTest(codigo=codigo):
                self.assertEqual(self._visibles(self._usuario(codigo.lower(), permisos=(codigo,))), esperado)

    def test_linea_tiempo_con_la_misma_regla(self):
        params = {"tipo": "recepcion", "documento_id": self.recepcion.pk}
        casos = {
            "ventas": (self._usuario("ventas", departamento="VENTAS"), {"devolucion_proveedor"}),
            "contabilidad": (self._usuario("conta", permisos=("R-CONTABILIDAD",)), {"factura_proveedor"}),
        }
        for nombre, (usuario, esperado) in casos.items():
            with self.subTest(usuario=nombre):
                eventos = self._get(usuario, f"{DOCUMENTOS_URL}linea-tiempo/", params)["eventos"]
                totales = {e["tipo_documento"]: e["total"] for e in eventos if e["tipo_documento"] in ORIGEN_RECEPCION}
                self.assertEqual(set(totales), set(ORIGEN_RECEPCION))
                self.assertEqual({t for t, total in totales.items() if total is not None}, esperado)

    def test_las_consultas_no_crecen_con_las_filas(self):
        usuario = self._usuario(
            "mixto", departamento="VENTAS", permisos=("R-PRODUCCION-COSTOS", "R-CONTABILIDAD-CXC"),
        )
        with CaptureQueriesContext(connection) as una_tanda:
            filas = len(self._get(usuario)["results"])
        self._filas(inicio=100)
        with CaptureQueriesContext(connection) as dos_tandas:
            self.assertEqual(len(self._get(usuario)["results"]), filas + len(TIPOS_CON_TOTAL))
        self.assertEqual(len(dos_tandas), len(una_tanda))

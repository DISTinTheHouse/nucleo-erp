"""Tests de las órdenes de trabajo de producción (Reflejante, Bordado, OCM).

Cubren dos cosas:

* El antiduplicado: el bug de conteo (tallas en cantidad 0 desalineaban
  ``buscar_existente_full_match`` contra la creación del detalle, permitiendo
  esquivar el 409) y la constraint parcial que lo respalda a nivel BD.
* El scope multi-tenant del ``pedido`` en la creación (``_validar_contexto``).

No correr con ``manage.py test``: crearía la BD de test en el Supabase de
producción, y el proyecto ya no usa SQLite. Los cambios se verifican contra
producción en solo lectura o dentro de una transacción con rollback (ver
``CLAUDE.md``, sección Pruebas); estos casos documentan el comportamiento esperado.
"""

import json
from collections import namedtuple
import uuid
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.db import IntegrityError, connection, transaction
from django.test import override_settings, SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.test import APIClient

from catalogo.models import Color, Producto, ProductoVariante, Talla, TipoProducto, VarianteProductoProduccion
from inventarios.models import (
    CostoInventario,
    Almacen,
    Existencia,
    MovimientoInventario,
    MovimientoInventarioDetalle,
    Ubicacion,
)
from nucleo.models import (
    Empresa,
    Moneda,
    SatFormaPago,
    SatMetodoPago,
    SatRegimenFiscal,
    SerieFolio,
    Sucursal,
    UnidadMedida,
)
from produccion.models import (
    BomDetalle,
    BordadoAvances,
    BordadoIncidencias,
    ConsumoProduccion,
    ConsumoProduccionDetalle,
    CorteMangaAvances,
    ListaMaterialBom,
    OrdenBordadoDetalle,
    OrdenesBordado,
    OrdenCorteMangaDetalle,
    OrdenesCorteManga,
    OrdenesReflejante,
    OrdenProduccion,
    OrdenProduccionPedido,
    OrdenProduccionDetalle,
    SalidaMaquila,
    SalidaMaquilaDetalle,
    OrdenProduccionRutaCritica,
    OrdenReflejanteDetalle,
    ProductoTerminadoEntradas,
    ReflejanteAvances,
    ReflejanteIncidencias,
    RutaProduccion,
)
from produccion.api.serializers import (
    BomDetalleSerializer,
    OrdenProduccionSerializer,
    ProductoTerminadoEntradasSerializer,
)
from produccion.services.common import config_como_dict
from produccion.services.orden_produccion_service import OrdenProduccionService
from produccion.services.orden_bordado_service import (
    OrdenBordadoDuplicada409,
    OrdenBordadoService,
)
from produccion.services.orden_corte_manga_service import (
    OrdenCorteMangaDuplicada409,
    OrdenCorteMangaService,
)
from produccion.services.orden_reflejante_service import (
    OrdenReflejanteDuplicada409,
    OrdenReflejanteService,
)
from terceros.models import Cliente
from usuarios.models import Usuario
from ventas.models import Pedido, PedidoDetalle, PedidoDetalleTalla


def _permiso(clave):
    """El ``Permiso`` de ``clave``: el catálogo solo vive en la BD, así que las
    pruebas lo siembran."""
    from seguridad.models import Permiso

    return Permiso.objects.get_or_create(clave=clave, defaults={"nombre": clave})[0]


def _conceder_permisos(usuario, empresa, claves):
    """Rol activo de ``empresa`` con esas claves, asignado a ``usuario``. El
    catálogo de permisos solo vive en la BD, así que se siembran aquí."""
    from seguridad.models import Rol, RolPermiso, UsuarioRol

    # Un rol por llamada: el sufijo no se repite aunque se llame dos veces para
    # el mismo usuario (``uq_rol_empresa_codigo``).
    rol = Rol.objects.create(
        empresa=empresa, codigo=f"rol-{usuario.pk}-{uuid.uuid4().hex[:12]}", nombre="Permisos de prueba",
        estatus=Rol.Estatus.ACTIVO,
    )
    for clave in claves:
        RolPermiso.objects.create(rol=rol, permiso=_permiso(clave))
    UsuarioRol.objects.create(usuario=usuario, rol=rol, empresa=empresa)
    return rol


def _conceder_permisos_sin_empresa(usuario, claves):
    """GRANT sin empresa para un usuario sin empresa activa: un rol no le sirve
    (``UsuarioRol.empresa`` es obligatorio y ``permisos_efectivos`` solo cuenta
    los de la empresa activa). Así la petición pasa ``LecturaPorCodigo`` y la
    prueba sigue midiendo el alcance del queryset, no el 403 del código."""
    from seguridad.models import UsuarioPermiso

    for clave in claves:
        UsuarioPermiso.objects.create(usuario=usuario, permiso=_permiso(clave), tipo=UsuarioPermiso.TIPO_GRANT)


def _tipo_producto():
    """Tipo de producto obligatorio (#871); PT tiene pk=3 como en producción."""
    return TipoProducto.objects.get_or_create(codigo="PT", defaults={"pk": 3, "nombre": "Producto terminado"})[0]


#: tipo_documento de SerieFolio por tipo de orden. Las claves coinciden con las
#: que prueban ``generate_ob_folio`` / ``generate_or_folio`` / ``generate_ocm_folio``.
SERIES = (
    ("ORDEN_BORDADO", "OB"),
    ("ORDEN_REFLEJANTE", "OR"),
    ("ORDEN_CORTE_MANGA", "OCM"),
)

DESTINOS = ("BORDADO", "REFLEJANTE", "CORTE_MANGA")


def _programar(pedido, destinos=DESTINOS):
    """Mesa de Control programa el pedido completo a cada destino: el POST de
    onboarding lo exige (#278) y el alta no puede pasar de lo programado (09c93181)."""
    from django.db.models import Sum

    piezas = PedidoDetalleTalla.objects.filter(pedido_detalle__pedido=pedido).aggregate(t=Sum("cantidad"))["t"]
    pedido.programacion_conf = {
        "programaciones": [{"destino": d, "cantidad": float(piezas or 0)} for d in destinos]
    }
    pedido.save(update_fields=["programacion_conf"])


def _departamento_produccion(usuario, empresa):
    """Rol del departamento Producción en ``empresa``: las escrituras de producción
    de quien no es admin lo exigen (``_require_produccion``; el DELETE de OP desde
    58f2fedb)."""
    from seguridad.models import Rol, UsuarioRol
    from seguridad.role_identity import CLAVE_DEPARTAMENTO_PRODUCCION

    rol = Rol.objects.create(
        empresa=empresa, codigo=f"prod-{usuario.pk}-{uuid.uuid4().hex[:8]}", nombre="Producción",
        estatus=Rol.Estatus.ACTIVO, clave_departamento=CLAVE_DEPARTAMENTO_PRODUCCION,
    )
    UsuarioRol.objects.create(usuario=usuario, rol=rol, empresa=empresa)


class _ClienteAltaOP:
    """Alta de OP con el cuerpo de la prueba. ``POST orden-produccion/`` responde
    405 desde 4212036d (toda OP nace de ``pre-ordenes/{id}/crear-op/``), pero esa
    acción usa el mismo ``_crear_op_desde_request``: aquí se llama por el pipeline
    de DRF (autenticación, permisos y manejo de errores) para seguir cubriendo sus
    validaciones de empresa, pedido, sucursal y renglones."""

    def __init__(self, usuario):
        self.usuario = usuario

    def post(self, url, data=None, format="json"):
        from rest_framework.test import APIRequestFactory, force_authenticate

        from produccion.api.views import OrdenProduccionViewSet

        peticion = APIRequestFactory().post(url, data, format=format)
        force_authenticate(peticion, user=self.usuario)
        resp = OrdenProduccionViewSet.as_view({"post": "_crear_op_desde_request"})(peticion)
        resp.render()
        return resp


def _alta_op(usuario):
    return _ClienteAltaOP(usuario)


class BaseOrdenTrabajoTests:
    """Batería compartida por los tres tipos de orden de trabajo.

    Mixin a propósito (no hereda ``TestCase``) para que el runner no la
    recolecte suelta: sin las clases de abajo no tiene modelo ni service.
    Cada subclase declara ``FLAG`` (campo de ``PedidoDetalleTalla``),
    ``SERVICE``, ``MODEL``, ``DUPLICADA`` (la excepción 409 del módulo),
    ``FOLIO_FIELD``, ``ESTATUS_FIELD`` y ``CANCELADO``.
    """

    FLAG = None
    SERVICE = None
    MODEL = None
    DUPLICADA = None

    #: ¿El modelo conserva la constraint parcial "una orden activa por pedido"?
    #: Los tres tipos la tuvieron; se fueron quitando al habilitar parcialidades
    #: por renglón (``detalles_override[]``), porque impedía la segunda orden
    #: parcial sobre el mismo pedido: Reflejante y OCM en la migración ``0025``,
    #: Bordado en la ``0026``. Las subclases que ya no la tienen lo declaran y
    #: los dos tests de más abajo se saltan; el resto de la batería (incluido el
    #: 409 de pedido completo, que es puro Python) sigue aplicando a todas.
    CONSTRAINT_ACTIVA = True

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.sucursal = Sucursal.objects.create(
            empresa=cls.empresa, codigo="MTY", nombre="Monterrey"
        )
        for tipo_documento, serie in SERIES:
            SerieFolio.objects.create(
                empresa=cls.empresa,
                sucursal=cls.sucursal,
                tipo_documento=tipo_documento,
                serie=serie,
            )
        cls.usuario = Usuario.objects.create(
            username="operador",
            email="operador@acme.test",
            empresa=cls.empresa,
            sucursal_default=cls.sucursal,
        )
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente 1")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera")
        cls.talla_ch = Talla.objects.create(nombre="CH")
        cls.talla_m = Talla.objects.create(nombre="M")
        cls.talla_g = Talla.objects.create(nombre="G")

    def _crear_pedido(self, empresa=None, sucursal=None, cliente=None):
        pedido = Pedido.objects.create(
            empresa=empresa or self.empresa,
            sucursal=sucursal or self.sucursal,
            cliente=cliente or self.cliente,
            moneda=self.moneda,
            persona_pagos="Pagos",
            correo_facturas="pagos@acme.test",
            telefono_pagos="8100000000",
            forma_pago="03",
            metodo_pago="PUE",
            uso_cfdi="G03",
        )
        detalle = PedidoDetalle.objects.create(pedido=pedido, producto=self.producto)
        return pedido, detalle

    def _talla(self, detalle, talla, cantidad, marcada=True):
        return PedidoDetalleTalla.objects.create(
            pedido_detalle=detalle,
            talla=talla,
            cantidad=cantidad,
            **{self.FLAG: marcada},
        )

    def _save(self, pedido, user=None):
        return self.SERVICE.save({"pedido": pedido}, user or self.usuario)


    # --- regresión: el caso que ya funcionaba debe seguir funcionando --------

    def test_segunda_orden_sobre_pedido_ya_cubierto_devuelve_409(self):
        """Duplicado genuino (sin tallas en cantidad 0): sigue dando 409."""
        pedido, detalle = self._crear_pedido()
        self._talla(detalle, self.talla_ch, 10)
        self._talla(detalle, self.talla_m, 5)

        primera = self._save(pedido)
        self.assertEqual(primera.detalles.count(), 2)

        with self.assertRaises(self.DUPLICADA) as ctx:
            self._save(pedido)

        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(self.MODEL.objects.filter(pedido=pedido).count(), 1)

    def test_pedido_sin_tallas_marcadas_no_genera_orden(self):
        pedido, detalle = self._crear_pedido()
        self._talla(detalle, self.talla_ch, 10, marcada=False)

        with self.assertRaises(Exception) as ctx:
            self._save(pedido)

        self.assertNotIsInstance(ctx.exception, self.DUPLICADA)
        self.assertEqual(self.MODEL.objects.filter(pedido=pedido).count(), 0)

    # --- el bypass reportado --------------------------------------------------

    def test_talla_en_cantidad_cero_ya_no_permite_esquivar_el_409(self):
        """El caso del reporte: una talla marcada y con cantidad 0.

        Antes: la orden nacía con 3 detalles contra 2 esperados, ``full_match``
        nunca volvía a coincidir y el segundo POST creaba una orden duplicada.
        """
        pedido, detalle = self._crear_pedido()
        self._talla(detalle, self.talla_ch, 10)
        self._talla(detalle, self.talla_m, 5)
        self._talla(detalle, self.talla_g, 0)  # marcada, pero sin piezas

        primera = self._save(pedido)

        # El detalle ya no incluye la talla de cantidad 0: 2, no 3.
        self.assertEqual(primera.detalles.count(), 2)
        self.assertNotIn(
            self.talla_g.id,
            list(primera.detalles.values_list("talla_id", flat=True)),
        )

        with self.assertRaises(self.DUPLICADA) as ctx:
            self._save(pedido)

        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(self.MODEL.objects.filter(pedido=pedido).count(), 1)

    def test_pedido_solo_con_tallas_en_cantidad_cero_no_genera_orden(self):
        pedido, detalle = self._crear_pedido()
        self._talla(detalle, self.talla_ch, 0)

        with self.assertRaises(Exception) as ctx:
            self._save(pedido)

        self.assertNotIsInstance(ctx.exception, self.DUPLICADA)
        self.assertEqual(self.MODEL.objects.filter(pedido=pedido).count(), 0)

    # --- constraint de BD -----------------------------------------------------

    def test_constraint_bloquea_segunda_orden_activa_saltandose_el_service(self):
        """La red de seguridad: INSERT directo por ORM, sin pasar por el 409."""
        if not self.CONSTRAINT_ACTIVA:
            self.skipTest("El modelo ya no tiene la constraint (parcialidades habilitadas).")
        pedido, detalle = self._crear_pedido()
        self._talla(detalle, self.talla_ch, 10)
        self._save(pedido)

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self.MODEL.objects.create(
                    empresa=self.empresa,
                    sucursal=self.sucursal,
                    pedido=pedido,
                    **{self.FOLIO_FIELD: "FOLIO-DUPLICADO"},
                )

        self.assertEqual(self.MODEL.objects.filter(pedido=pedido).count(), 1)

    def test_carrera_traduce_integrityerror_a_409_sin_depender_del_texto(self):
        """El INSERT que choca con la constraint parcial se traduce al 409 del
        módulo, no propaga un IntegrityError crudo (500).

        Reproduce la rama de carrera: una orden activa preexistente que NO es
        full-match (0 detalles vs. 2 tallas esperadas), así que
        ``buscar_existente_full_match`` la ignora y ``save()`` llega al INSERT,
        donde la constraint dispara. La traducción a 409 ya no depende del
        nombre de la constraint en ``str(IntegrityError)`` (que SQLite omite),
        por lo que esta rama es verificable en la suite.
        """
        if not self.CONSTRAINT_ACTIVA:
            self.skipTest("El modelo ya no tiene la constraint (parcialidades habilitadas).")
        pedido, detalle = self._crear_pedido()
        self._talla(detalle, self.talla_ch, 10)
        self._talla(detalle, self.talla_m, 5)

        # Activa pero sin detalles: detail_count=0 != 2 esperadas.
        self.MODEL.objects.create(
            empresa=self.empresa,
            sucursal=self.sucursal,
            pedido=pedido,
            **{self.FOLIO_FIELD: "PREEXISTENTE"},
        )

        with self.assertRaises(self.DUPLICADA) as ctx:
            self._save(pedido)

        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(self.MODEL.objects.filter(pedido=pedido).count(), 1)

    def test_orden_cancelada_pero_activa_libera_el_cupo(self):
        """Cancelar una orden sin darla de baja (soft delete) libera su cupo en
        los tres tipos, así que se puede volver a generar la orden: reflejante
        y corte de manga desde ddd8342 (#775, estatus 7), bordado desde EC-969
        (estatus 8; antes el pedido seguía tomado porque ``cantidades_asignadas``
        solo miraba ``activo``)."""
        pedido, detalle = self._crear_pedido()
        self._talla(detalle, self.talla_ch, 10)

        primera = self._save(pedido)
        setattr(primera, self.ESTATUS_FIELD, self.CANCELADO)
        primera.save(update_fields=[self.ESTATUS_FIELD])

        segunda = self._save(pedido)
        self.assertNotEqual(segunda.pk, primera.pk)
        self.assertEqual(self.MODEL.objects.filter(pedido=pedido).count(), 2)

    def test_full_match_nunca_senala_una_orden_cancelada(self):
        """La orden viva cubre el 100% y hay una cancelada con id mayor: el 409
        debe señalar la viva, no la de id mayor (EC-969 en OB, #1389 en OR/OCM)."""
        pedido, detalle = self._crear_pedido()
        self._talla(detalle, self.talla_ch, 10)
        viva = self._save(pedido)
        cancelada = self.MODEL.objects.get(pk=viva.pk)
        cancelada.pk = cancelada.id = None
        setattr(cancelada, self.FOLIO_FIELD, "CANCELADA")
        setattr(cancelada, self.ESTATUS_FIELD, self.CANCELADO)
        cancelada.save()
        self.assertGreater(cancelada.pk, viva.pk)

        self.assertEqual(self.SERVICE.buscar_existente_full_match(pedido).pk, viva.pk)

    def test_sin_constraint_dos_ordenes_activas_por_pedido_conviven(self):
        """Inverso del test de arriba: fija el estado que dejan ``0025``/``0026``.

        Sin esta aserción, quitar la constraint sólo se notaba de rebote (un 409
        inesperado en los tests de parcialidades); si la migración se revirtiera
        o nunca se aplicara en un entorno, nada apuntaría a la causa.
        """
        if self.CONSTRAINT_ACTIVA:
            self.skipTest("El modelo aún declara la constraint.")
        pedido, detalle = self._crear_pedido()
        self._talla(detalle, self.talla_ch, 10)

        for i in range(2):
            self.MODEL.objects.create(
                empresa=self.empresa,
                sucursal=self.sucursal,
                pedido=pedido,
                **{self.FOLIO_FIELD: f"FOLIO-PARCIAL-{i}"},
            )

        self.assertEqual(
            self.MODEL.objects.filter(pedido=pedido, activo=True).count(), 2
        )

    def test_orden_con_soft_delete_libera_el_pedido_para_una_nueva(self):
        pedido, detalle = self._crear_pedido()
        self._talla(detalle, self.talla_ch, 10)

        primera = self._save(pedido)
        primera.soft_delete()

        segunda = self._save(pedido)

        self.assertNotEqual(primera.pk, segunda.pk)
        self.assertTrue(segunda.activo)


class OrdenReflejanteAntiduplicadoTests(BaseOrdenTrabajoTests, TestCase):
    FLAG = "lleva_reflejante"
    SERVICE = OrdenReflejanteService
    MODEL = OrdenesReflejante
    DUPLICADA = OrdenReflejanteDuplicada409
    FOLIO_FIELD = "folio_reflejante"
    ESTATUS_FIELD = "estatus_reflejante"
    CANCELADO = OrdenesReflejante.EstatusReflejante.CANCELADO
    CONSTRAINT_ACTIVA = False  # removida en 0025


class OrdenBordadoAntiduplicadoTests(BaseOrdenTrabajoTests, TestCase):
    FLAG = "lleva_bordado"
    SERVICE = OrdenBordadoService
    MODEL = OrdenesBordado
    DUPLICADA = OrdenBordadoDuplicada409
    FOLIO_FIELD = "folio_bordado"
    ESTATUS_FIELD = "estatus_bordado"
    CANCELADO = OrdenesBordado.EstatusBordado.CANCELADO_LEGACY
    CONSTRAINT_ACTIVA = False  # removida en 0026

    # --- EC-969: en bordado 7 es Finalizado y 8 Cancelado ---------------------

    def test_ob_finalizada_sigue_consumiendo_el_cupo(self):
        """Una OB terminada no devuelve sus piezas: volver a generar la OB del
        pedido completo se rechaza (409 de duplicada, apuntando a ella)."""
        pedido, detalle = self._crear_pedido()
        self._talla(detalle, self.talla_ch, 10)
        primera = self._save(pedido)
        primera.estatus_bordado = OrdenesBordado.EstatusBordado.FINALIZADO
        primera.save(update_fields=["estatus_bordado"])

        with self.assertRaises(self.DUPLICADA) as ctx:
            self._save(pedido)

        self.assertEqual(
            str(ctx.exception.detail["orden_bordado_existente"]["id"]), str(primera.pk)
        )
        self.assertEqual(self.MODEL.objects.filter(pedido=pedido).count(), 1)

    def test_cantidades_asignadas_cuenta_finalizadas_y_no_canceladas(self):
        pedido, detalle = self._crear_pedido()
        self._talla(detalle, self.talla_ch, 10)
        orden = self._save(pedido)
        clave = (detalle.pk, self.talla_ch.pk)
        E = OrdenesBordado.EstatusBordado

        orden.estatus_bordado = E.FINALIZADO
        orden.save(update_fields=["estatus_bordado"])
        self.assertEqual(
            OrdenBordadoService.cantidades_asignadas_por_pedidos([pedido.pk]),
            ({clave: 10.0}, {}),
        )

        orden.estatus_bordado = E.CANCELADO_LEGACY
        orden.save(update_fields=["estatus_bordado"])
        self.assertEqual(
            OrdenBordadoService.cantidades_asignadas_por_pedidos([pedido.pk]), ({}, {})
        )

    def test_409_de_pedido_cubierto_nunca_senala_una_ob_cancelada(self):
        """La OB viva cubre el 100% y hay una cancelada con id mayor: el 409
        debe reportar la viva, no la cancelada (antes salía la de id mayor)."""
        pedido, detalle = self._crear_pedido()
        talla = self._talla(detalle, self.talla_ch, 10)
        viva = self._save(pedido)
        cancelada = OrdenesBordado.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pedido=pedido,
            folio_bordado="OB-CANCELADA",
            estatus_bordado=OrdenesBordado.EstatusBordado.CANCELADO_LEGACY,
        )
        OrdenBordadoDetalle.objects.create(
            ob=cancelada, pedido_detalle=detalle, producto=self.producto,
            talla=talla.talla, cantidad=10,
        )
        self.assertGreater(cancelada.pk, viva.pk)

        with self.assertRaises(self.DUPLICADA) as ctx:
            self._save(pedido)

        self.assertEqual(
            str(ctx.exception.detail["orden_bordado_existente"]["id"]), str(viva.pk)
        )


class OrdenCorteMangaAntiduplicadoTests(BaseOrdenTrabajoTests, TestCase):
    FLAG = "lleva_corte_manga"
    SERVICE = OrdenCorteMangaService
    MODEL = OrdenesCorteManga
    DUPLICADA = OrdenCorteMangaDuplicada409
    FOLIO_FIELD = "folio_ocm"
    ESTATUS_FIELD = "estatus_corte"
    CANCELADO = OrdenesCorteManga.EstatusCorte.CANCELADO
    CONSTRAINT_ACTIVA = False  # removida en 0025


class OrdenBordadoScopeTenantTests(BaseOrdenTrabajoTests, TestCase):
    """``OrdenBordadoService._validar_contexto``: el pedido debe ser del usuario.

    Sin esta puerta, un usuario de la empresa A podía mandar un pedido de la
    empresa B, gastarle un folio de su serie y recibir de vuelta sus productos,
    tallas y cantidades.
    """

    FLAG = "lleva_bordado"
    SERVICE = OrdenBordadoService
    MODEL = OrdenesBordado
    DUPLICADA = OrdenBordadoDuplicada409
    FOLIO_FIELD = "folio_bordado"
    ESTATUS_FIELD = "estatus_bordado"
    CANCELADO = OrdenesBordado.EstatusBordado.CANCELADO_LEGACY
    CONSTRAINT_ACTIVA = False  # removida en 0026

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        # Segundo tenant completo: empresa B, su sucursal, su cliente y su serie.
        cls.empresa_b = Empresa.objects.create(codigo="globex", razon_social="GLOBEX SA")
        cls.sucursal_b = Sucursal.objects.create(
            empresa=cls.empresa_b, codigo="GDL", nombre="Guadalajara"
        )
        cls.serie_b = SerieFolio.objects.create(
            empresa=cls.empresa_b,
            sucursal=cls.sucursal_b,
            tipo_documento="ORDEN_BORDADO",
            serie="OB",
        )
        cls.cliente_b = Cliente.objects.create(empresa=cls.empresa_b, nombre="Cliente B")
        # Sucursal adicional de la empresa A a la que el operador NO tiene acceso.
        cls.sucursal_a2 = Sucursal.objects.create(
            empresa=cls.empresa, codigo="CDMX", nombre="Ciudad de Mexico"
        )
        SerieFolio.objects.create(
            empresa=cls.empresa,
            sucursal=cls.sucursal_a2,
            tipo_documento="ORDEN_BORDADO",
            serie="OB",
        )

    def _pedido_de_empresa_b(self):
        pedido, detalle = self._crear_pedido(
            empresa=self.empresa_b, sucursal=self.sucursal_b, cliente=self.cliente_b
        )
        self._talla(detalle, self.talla_ch, 10)
        return pedido

    def test_pedido_de_otra_empresa_es_rechazado(self):
        pedido_b = self._pedido_de_empresa_b()

        with self.assertRaises(DRFValidationError) as ctx:
            self._save(pedido_b)  # self.usuario pertenece a la empresa A

        self.assertIn("no pertenece a la empresa", str(ctx.exception.detail))
        self.assertEqual(OrdenesBordado.objects.filter(pedido=pedido_b).count(), 0)

    def test_rechazo_cross_tenant_no_consume_folio_ajeno(self):
        """El rechazo ocurre antes de ``generate_ob_folio``."""
        pedido_b = self._pedido_de_empresa_b()
        folio_actual_previo = self.serie_b.folio_actual

        with self.assertRaises(DRFValidationError):
            self._save(pedido_b)

        self.serie_b.refresh_from_db()
        self.assertEqual(self.serie_b.folio_actual, folio_actual_previo)

    def test_pedido_de_sucursal_no_permitida_es_rechazado(self):
        """Segundo paso del check: misma empresa, sucursal fuera de alcance."""
        pedido, detalle = self._crear_pedido(sucursal=self.sucursal_a2)
        self._talla(detalle, self.talla_ch, 10)

        with self.assertRaises(DRFValidationError) as ctx:
            self._save(pedido)

        self.assertIn("sucursal", str(ctx.exception.detail))
        self.assertEqual(OrdenesBordado.objects.filter(pedido=pedido).count(), 0)

    def test_admin_empresa_puede_usar_cualquier_sucursal_de_su_empresa(self):
        admin = Usuario.objects.create(
            username="admin_a",
            email="admin@acme.test",
            empresa=self.empresa,
            sucursal_default=self.sucursal,
            is_admin_empresa=True,
        )
        pedido, detalle = self._crear_pedido(sucursal=self.sucursal_a2)
        self._talla(detalle, self.talla_ch, 10)

        orden = self._save(pedido, user=admin)

        self.assertEqual(orden.sucursal_id, self.sucursal_a2.pk)

    def test_pedido_propio_sigue_funcionando(self):
        """No regresión: mismo tenant, misma sucursal → se crea normal."""
        pedido, detalle = self._crear_pedido()
        self._talla(detalle, self.talla_ch, 10)

        orden = self._save(pedido)

        self.assertEqual(orden.empresa_id, self.empresa.pk)
        self.assertEqual(orden.sucursal_id, self.sucursal.pk)
        self.assertEqual(orden.detalles.count(), 1)


#: ViewSets satélite con el contrato CRUD genérico: endpoint, modelo, FK a la orden
#: padre y los campos requeridos / parcheables propios de cada uno.
#: ``reflejante-avances`` no está: desde a352618 es POST/DELETE con
#: ``{orden_r, cantidad}``, sin PATCH y con el gate de Producción; sus garantías
#: viven en ``ReflejanteAvancesContratoTenantTests``.
SATELITES = (
    {
        "nombre": "bordado-avances",
        "url": "/api/v1/produccion/bordado-avances/",
        "modelo": BordadoAvances,
        "fk": "ob",
        "extra": {"cantidad_bordada": 5, "puntadas_por_pieza": 1000},
        "patch": {"comentario": "tocado"},
        # A diferencia del resto de satélites, ``BordadoAvancesViewSet``
        # fuerza ``usuario=request.user`` en ``perform_create`` y el serializer
        # lo declara read_only: la autoría NO es client-supplied. El flujo
        # "supervisor en nombre de otro operador" no aplica a este endpoint.
        "usuario_read_only": True,
    },
    {
        "nombre": "bordado-incidencias",
        "url": "/api/v1/produccion/bordado-incidencias/",
        "modelo": BordadoIncidencias,
        "fk": "ob",
        "extra": {"tipo_incidencia": 1},
        "patch": {"descripcion": "tocado"},
    },
    {
        "nombre": "reflejante-incidencias",
        "url": "/api/v1/produccion/reflejante-incidencias/",
        "modelo": ReflejanteIncidencias,
        "fk": "orden_r",
        "extra": {},
        "patch": {"descripcion": "tocado"},
    },
)

#: Lo que exigen hoy los ``SATELITES`` (#1133, EC-899): lectura por sección, y
#: edición o baja con el código de su orden (OB los de bordado, OR los de reflejante).
CLAVES_SATELITES = (
    "R-PRODUCCION-OB", "R-PRODUCCION-OR", "E-PRODUCCION-OB", "D-PRODUCCION-OB", "E-PRODUCCION-OR", "D-PRODUCCION-OR",
)


class SatelitesScopeTenantTests(TestCase):
    """Aislamiento multi-tenant de Avances/Incidencias de Bordado y Reflejante.

    Estos modelos no tienen ``empresa``/``sucursal`` propios: el tenant sólo se
    alcanza atravesando la FK a la orden padre (``ob`` / ``orden_r``). Sin
    ``get_queryset()``, los 4 ViewSets exponían CRUD completo sobre los
    registros de cualquier empresa.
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
            persona_pagos="Pagos",
            correo_facturas=email,
            telefono_pagos="8100000000",
            forma_pago="03",
            metodo_pago="PUE",
            uso_cfdi="G03",
        )
        return {
            "empresa": empresa,
            "sucursal": sucursal,
            "usuario": usuario,
            "ob": OrdenesBordado.objects.create(
                empresa=empresa,
                sucursal=sucursal,
                pedido=pedido,
                folio_bordado=f"OB-{codigo}",
            ),
            "orden_r": OrdenesReflejante.objects.create(
                empresa=empresa,
                sucursal=sucursal,
                pedido=pedido,
                folio_reflejante=f"OR-{codigo}",
            ),
        }

    @classmethod
    def setUpTestData(cls):
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.a = cls._tenant("acme", "MTY", "a@acme.test")
        cls.b = cls._tenant("globex", "GDL", "b@globex.test")
        # #1133: leer los satélites exige el código de la sección de su orden
        # padre; editar/borrar los de bordado, ``E-``/``D-PRODUCCION-OB``. Solo
        # el usuario de A hace peticiones; el de B solo es autor de sus registros.
        _conceder_permisos(cls.a["usuario"], cls.a["empresa"], CLAVES_SATELITES)

        cls.sin_empresa = Usuario.objects.create(
            username="huerfano", email="huerfano@nowhere.test"
        )
        _conceder_permisos_sin_empresa(cls.sin_empresa, CLAVES_SATELITES)
        cls.superuser = Usuario.objects.create(
            username="root", email="root@nowhere.test", is_superuser=True
        )

        # Un registro satélite de cada tipo por tenant.
        cls.registros = {}
        for cfg in SATELITES:
            for etiqueta, tenant in (("a", cls.a), ("b", cls.b)):
                cls.registros[(cfg["nombre"], etiqueta)] = cfg["modelo"].objects.create(
                    usuario=tenant["usuario"],
                    **{cfg["fk"]: tenant[cfg["fk"]]},
                    **cfg["extra"],
                )

    def _client(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def test_list_solo_devuelve_registros_de_la_propia_empresa(self):
        client = self._client(self.a["usuario"])
        for cfg in SATELITES:
            with self.subTest(cfg["nombre"]):
                resp = client.get(cfg["url"])
                self.assertEqual(resp.status_code, 200)
                ids = [row["id"] for row in resp.json()]
                self.assertEqual(ids, [self.registros[(cfg["nombre"], "a")].pk])

    def test_retrieve_de_otra_empresa_devuelve_404(self):
        client = self._client(self.a["usuario"])
        for cfg in SATELITES:
            with self.subTest(cfg["nombre"]):
                ajeno = self.registros[(cfg["nombre"], "b")]
                self.assertEqual(
                    client.get(f"{cfg['url']}{ajeno.pk}/").status_code, 404
                )

    def test_patch_de_otra_empresa_devuelve_404_y_no_modifica(self):
        client = self._client(self.a["usuario"])
        for cfg in SATELITES:
            with self.subTest(cfg["nombre"]):
                ajeno = self.registros[(cfg["nombre"], "b")]
                resp = client.patch(
                    f"{cfg['url']}{ajeno.pk}/", cfg["patch"], format="json"
                )
                self.assertEqual(resp.status_code, 404)
                ajeno.refresh_from_db()
                campo, valor = next(iter(cfg["patch"].items()))
                self.assertNotEqual(getattr(ajeno, campo), valor)

    def test_delete_de_otra_empresa_devuelve_404_y_no_da_de_baja(self):
        client = self._client(self.a["usuario"])
        for cfg in SATELITES:
            with self.subTest(cfg["nombre"]):
                ajeno = self.registros[(cfg["nombre"], "b")]
                self.assertEqual(
                    client.delete(f"{cfg['url']}{ajeno.pk}/").status_code, 404
                )
                ajeno.refresh_from_db()
                self.assertTrue(ajeno.activo)

    def test_registro_propio_sigue_siendo_accesible(self):
        """No regresión: el dueño conserva retrieve y patch."""
        client = self._client(self.a["usuario"])
        for cfg in SATELITES:
            with self.subTest(cfg["nombre"]):
                propio = self.registros[(cfg["nombre"], "a")]
                self.assertEqual(
                    client.get(f"{cfg['url']}{propio.pk}/").status_code, 200
                )
                resp = client.patch(
                    f"{cfg['url']}{propio.pk}/", cfg["patch"], format="json"
                )
                self.assertEqual(resp.status_code, 200)
                propio.refresh_from_db()
                campo, valor = next(iter(cfg["patch"].items()))
                self.assertEqual(getattr(propio, campo), valor)

    def test_usuario_sin_empresa_no_ve_nada(self):
        client = self._client(self.sin_empresa)
        for cfg in SATELITES:
            with self.subTest(cfg["nombre"]):
                resp = client.get(cfg["url"])
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.json(), [])

    def test_superuser_ve_ambas_empresas(self):
        """EC-880: el nombre se conserva por historia, pero el superusuario ya NO
        ve ambas empresas: sólo la activa (todas sus sucursales); sin empresa,
        nada."""
        self.superuser.empresa = self.a["empresa"]
        self.superuser.save(update_fields=["empresa"])
        client = self._client(self.superuser)
        for cfg in SATELITES:
            with self.subTest(cfg["nombre"]):
                ids = [row["id"] for row in client.get(cfg["url"]).json()]
                self.assertEqual(ids, [self.registros[(cfg["nombre"], "a")].pk])

    def test_superuser_sin_empresa_no_ve_nada(self):
        client = self._client(self.superuser)
        for cfg in SATELITES:
            with self.subTest(cfg["nombre"]):
                self.assertEqual(client.get(cfg["url"]).json(), [])

    def test_usuario_sin_acceso_a_la_sucursal_no_ve_el_registro(self):
        """Tercer nivel del scope: misma empresa, sucursal fuera de alcance."""
        otra_sucursal = Sucursal.objects.create(
            empresa=self.a["empresa"], codigo="CDMX", nombre="Ciudad de Mexico"
        )
        forastero = Usuario.objects.create(
            username="forastero",
            email="forastero@acme.test",
            empresa=self.a["empresa"],
            sucursal_default=otra_sucursal,
        )
        _conceder_permisos(forastero, self.a["empresa"], CLAVES_SATELITES)
        client = self._client(forastero)
        for cfg in SATELITES:
            with self.subTest(cfg["nombre"]):
                self.assertEqual(client.get(cfg["url"]).json(), [])


class SuperusuarioEmpresaActivaOrdenesTests(TestCase):
    """EC-880: OB/OR/OCM y sus satélites acotan al superusuario a su empresa
    activa, igual que la OP. Antes ``produccion.scope`` y
    ``_OrdenPadreTenantScopedMixin`` le devolvían todo y, como ``get_object``
    pasa por ellos, podía leer, editar, borrar y registrar avances en órdenes
    de otra empresa."""

    ORDENES = (
        ("ob", "/api/v1/produccion/orden-bordado/", {"observaciones": "tocado"}),
        ("orden_r", "/api/v1/produccion/orden-reflejante/", {"observaciones": "tocado"}),
        ("ocm", "/api/v1/produccion/orden-corte-manga/", {"observaciones": "tocado"}),
    )
    #: (url, fk, payload extra de alta, modelo) de los satélites con alta.
    AVANCES = (
        ("/api/v1/produccion/bordado-avances/", "ob", {"cantidad_bordada": 1, "puntadas_por_pieza": 10}, BordadoAvances),
        ("/api/v1/produccion/reflejante-avances/", "orden_r", {"cantidad": 1}, ReflejanteAvances),
        ("/api/v1/produccion/corte-manga-avances/", "ocm", {"cantidad": 1}, CorteMangaAvances),
    )
    SATELITES_LECTURA = (
        ("/api/v1/produccion/bordado-avances/", "ob", BordadoAvances, {"cantidad_bordada": 1}),
        ("/api/v1/produccion/bordado-incidencias/", "ob", BordadoIncidencias, {"tipo_incidencia": 1}),
        ("/api/v1/produccion/reflejante-avances/", "orden_r", ReflejanteAvances, {"cantidad_aplicada": 1}),
        ("/api/v1/produccion/reflejante-incidencias/", "orden_r", ReflejanteIncidencias, {}),
        ("/api/v1/produccion/corte-manga-avances/", "ocm", CorteMangaAvances, {"cantidad": 1}),
    )

    @classmethod
    def _tenant(cls, codigo, email):
        empresa = Empresa.objects.create(codigo=codigo, razon_social=f"{codigo} SA")
        sucursal = Sucursal.objects.create(empresa=empresa, codigo=codigo[:3].upper(), nombre=codigo)
        cliente = Cliente.objects.create(empresa=empresa, nombre=f"Cliente {codigo}")
        usuario = Usuario.objects.create(username=email, email=email, empresa=empresa, sucursal_default=sucursal)
        pedido = Pedido.objects.create(
            empresa=empresa, sucursal=sucursal, cliente=cliente, moneda=cls.moneda,
            persona_pagos="Pagos", correo_facturas=email, telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        comun = {"empresa": empresa, "sucursal": sucursal, "pedido": pedido}
        return {
            "empresa": empresa, "usuario": usuario,
            "ob": OrdenesBordado.objects.create(folio_bordado=f"OB-{codigo}", **comun),
            "orden_r": OrdenesReflejante.objects.create(folio_reflejante=f"OR-{codigo}", **comun),
            "ocm": OrdenesCorteManga.objects.create(folio_ocm=f"OCM-{codigo}", **comun),
        }

    @classmethod
    def setUpTestData(cls):
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.a = cls._tenant("acme", "a@acme.test")
        cls.b = cls._tenant("globex", "b@globex.test")
        cls.superuser = Usuario.objects.create(
            username="root", email="root@acme.test", is_superuser=True, is_staff=True,
            empresa=cls.a["empresa"],
        )
        cls.satelites = {}
        for url, fk, modelo, extra in cls.SATELITES_LECTURA:
            for etiqueta, tenant in (("a", cls.a), ("b", cls.b)):
                cls.satelites[(url, etiqueta)] = modelo.objects.create(
                    usuario=tenant["usuario"], **{fk: tenant[fk]}, **extra
                )

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(user=self.superuser)

    def test_listado_solo_trae_la_empresa_activa(self):
        for fk, url, _ in self.ORDENES:
            with self.subTest(url):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 200)
                filas = resp.json()
                filas = filas.get("results", filas) if isinstance(filas, dict) else filas
                self.assertEqual([f["id"] for f in filas], [self.a[fk].pk])

    def test_retrieve_de_otra_empresa_es_404(self):
        for fk, url, _ in self.ORDENES:
            with self.subTest(url):
                self.assertEqual(self.client.get(f"{url}{self.b[fk].pk}/").status_code, 404)
                self.assertEqual(self.client.get(f"{url}{self.a[fk].pk}/").status_code, 200)

    def test_patch_de_otra_empresa_es_404_y_no_modifica(self):
        for fk, url, payload in self.ORDENES:
            with self.subTest(url):
                resp = self.client.patch(f"{url}{self.b[fk].pk}/", payload, format="json")
                self.assertEqual(resp.status_code, 404)
                orden = self.b[fk]
                orden.refresh_from_db()
                self.assertNotEqual(orden.observaciones, "tocado")

    def test_delete_de_otra_empresa_es_404_y_no_da_de_baja(self):
        for fk, url, _ in self.ORDENES:
            with self.subTest(url):
                self.assertEqual(self.client.delete(f"{url}{self.b[fk].pk}/").status_code, 404)
                orden = self.b[fk]
                orden.refresh_from_db()
                self.assertTrue(orden.activo)

    def test_no_registra_ni_da_de_baja_avances_de_otra_empresa(self):
        """El alta la rechaza el serializer (400 desde antes de EC-880); lo que
        protege el alcance nuevo es que el avance ajeno ya existente sea 404 en
        retrieve y DELETE por ``_OrdenPadreTenantScopedMixin``: con el atajo del
        superusuario de vuelta, esto devolvería 200/204 y lo daría de baja."""
        for url, fk, extra, modelo in self.AVANCES:
            with self.subTest(url):
                antes = modelo.objects.count()
                resp = self.client.post(url, {fk: self.b[fk].pk, **extra}, format="json")
                self.assertEqual(resp.status_code, 400)
                self.assertIn(fk, resp.data)
                self.assertEqual(modelo.objects.count(), antes)
                ajeno = self.satelites[(url, "b")]
                self.assertEqual(self.client.get(f"{url}{ajeno.pk}/").status_code, 404)
                self.assertEqual(self.client.delete(f"{url}{ajeno.pk}/").status_code, 404)
                ajeno.refresh_from_db()
                self.assertTrue(ajeno.activo)

    def test_registra_avances_en_otra_sucursal_de_su_empresa(self):
        """Escritura alineada con la lectura: el superusuario (sin
        ``is_admin_empresa``) registra en órdenes de cualquier sucursal de su
        empresa activa, no sólo en las de ``sucursales_permitidas()``."""
        empresa = self.a["empresa"]
        self.superuser.sucursal_default = self.a["ob"].sucursal
        self.superuser.save(update_fields=["sucursal_default"])
        gdl = Sucursal.objects.create(empresa=empresa, codigo="GDL2", nombre="Guadalajara")
        comun = {"empresa": empresa, "sucursal": gdl, "pedido": self.a["ob"].pedido}
        ob = OrdenesBordado.objects.create(folio_bordado="OB-acme-gdl", **comun)
        orden_r = OrdenesReflejante.objects.create(folio_reflejante="OR-acme-gdl", **comun)
        for url, cuerpo in (
            ("/api/v1/produccion/bordado-avances/", {"ob": ob.pk, "cantidad_bordada": 1, "puntadas_por_pieza": 10}),
            ("/api/v1/produccion/bordado-incidencias/", {"ob": ob.pk, "tipo_incidencia": 1, "usuario": self.superuser.pk}),
            ("/api/v1/produccion/reflejante-incidencias/", {"orden_r": orden_r.pk, "usuario": self.superuser.pk}),
        ):
            with self.subTest(url):
                resp = self.client.post(url, cuerpo, format="json")
                self.assertEqual(resp.status_code, 201, resp.data)

    def test_satelites_de_otra_empresa_no_se_leen_editan_ni_borran(self):
        for url, fk, modelo, _ in self.SATELITES_LECTURA:
            with self.subTest(url):
                ajeno = self.satelites[(url, "b")]
                ids = [f["id"] for f in self.client.get(url).json()]
                self.assertEqual(ids, [self.satelites[(url, "a")].pk])
                self.assertEqual(self.client.get(f"{url}{ajeno.pk}/").status_code, 404)
                self.assertEqual(
                    self.client.patch(f"{url}{ajeno.pk}/", {"comentario": "x"}, format="json").status_code,
                    404 if "incidencias" in url or "bordado" in url else 405,
                )
                self.assertEqual(self.client.delete(f"{url}{ajeno.pk}/").status_code, 404)
                ajeno.refresh_from_db()
                self.assertTrue(ajeno.activo)


class SatelitesSuperficieEscribibleTests(TestCase):
    """Candados de la superficie escribible de los 4 serializers satélite.

    ``activo`` es read-only (no se puede apagar por PATCH; sólo soft-delete) y
    la FK a la orden padre (``ob``/``orden_r``) es write-once (settable al crear,
    ignorada en update). Los campos de contenido siguen escribibles.

    DRF **ignora en silencio** los campos read-only en escritura (no rechaza):
    la respuesta es 200/201 y el valor enviado simplemente se descarta. Los
    tests aseveran ese comportamiento real, no un 400.
    """

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.sucursal = Sucursal.objects.create(
            empresa=cls.empresa, codigo="MTY", nombre="Monterrey"
        )
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente 1")
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.usuario = Usuario.objects.create(
            username="operador",
            email="operador@acme.test",
            empresa=cls.empresa,
            sucursal_default=cls.sucursal,
        )
        # #1133: el PATCH de avances e incidencias de bordado exige E-PRODUCCION-OB;
        # los de reflejante, E-PRODUCCION-OR (EC-899), también al crearlos.
        _conceder_permisos(cls.usuario, cls.empresa, ["E-PRODUCCION-OB", "E-PRODUCCION-OR"])
        # Dos pedidos: la constraint antiduplicado del bug previo prohíbe dos
        # órdenes activas del mismo tipo sobre un mismo pedido, así que la orden
        # "otra" (destino ilegítimo de la reasignación) vive en su propio pedido.
        pedido = cls._pedido()
        pedido_otro = cls._pedido()

        # Dos órdenes de cada tipo: una donde vive el registro, otra como
        # destino ilegítimo para el intento de reasignación write-once.
        cls.ob = OrdenesBordado.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, pedido=pedido, folio_bordado="OB-1"
        )
        cls.ob_otra = OrdenesBordado.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, pedido=pedido_otro, folio_bordado="OB-2"
        )
        cls.orden_r = OrdenesReflejante.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, pedido=pedido, folio_reflejante="OR-1"
        )
        cls.orden_r_otra = OrdenesReflejante.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, pedido=pedido_otro, folio_reflejante="OR-2"
        )
        cls.padres = {"ob": cls.ob, "orden_r": cls.orden_r}
        cls.padres_otra = {"ob": cls.ob_otra, "orden_r": cls.orden_r_otra}

    @classmethod
    def _pedido(cls):
        return Pedido.objects.create(
            empresa=cls.empresa,
            sucursal=cls.sucursal,
            cliente=cls.cliente,
            moneda=cls.moneda,
            persona_pagos="Pagos",
            correo_facturas="pagos@acme.test",
            telefono_pagos="8100000000",
            forma_pago="03",
            metodo_pago="PUE",
            uso_cfdi="G03",
        )

    def _client(self):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        return client

    def _crear(self, cfg):
        return cfg["modelo"].objects.create(
            usuario=self.usuario,
            **{cfg["fk"]: self.padres[cfg["fk"]]},
            **cfg["extra"],
        )

    def test_avance_bordado_simple_por_ob(self):
        """Avance por OB: piezas + puntadas por pieza; total calculado en backend."""
        client = self._client()
        url = "/api/v1/produccion/bordado-avances/"
        resp = client.post(
            url,
            {"ob": self.ob.pk, "cantidad_bordada": 20, "puntadas_por_pieza": 5000,
             "puntadas_total": 1},
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        av = BordadoAvances.objects.get(pk=resp.data["id"])
        self.assertEqual(av.puntadas_total, 100000)
        self.assertIsNone(av.orden_bordado_detalle_id)
        # Editar piezas recalcula el total.
        resp = client.patch(f"{url}{av.pk}/", {"cantidad_bordada": 10}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        av.refresh_from_db()
        self.assertEqual(av.puntadas_total, 50000)
        # Las puntadas son obligatorias al crear.
        resp = client.post(url, {"ob": self.ob.pk, "cantidad_bordada": 5}, format="json")
        self.assertEqual(resp.status_code, 400)

    def test_create_via_api_sigue_funcionando(self):
        """Los candados no rompen el POST legítimo (regresión de creación)."""
        client = self._client()
        for cfg in SATELITES:
            with self.subTest(cfg["nombre"]):
                body = {
                    cfg["fk"]: self.padres[cfg["fk"]].pk,
                    "usuario": self.usuario.pk,
                    **cfg["extra"],
                }
                resp = client.post(cfg["url"], body, format="json")
                self.assertEqual(resp.status_code, 201, resp.content)
                creado = cfg["modelo"].objects.get(pk=resp.json()["id"])
                self.assertTrue(creado.activo)
                self.assertEqual(
                    getattr(creado, f"{cfg['fk']}_id"), self.padres[cfg["fk"]].pk
                )

    def test_create_ignora_activo_false_del_cliente(self):
        """activo es read-only: llega ``activo=false`` pero nace activo=True."""
        client = self._client()
        for cfg in SATELITES:
            with self.subTest(cfg["nombre"]):
                body = {
                    cfg["fk"]: self.padres[cfg["fk"]].pk,
                    "usuario": self.usuario.pk,
                    "activo": False,
                    **cfg["extra"],
                }
                resp = client.post(cfg["url"], body, format="json")
                self.assertEqual(resp.status_code, 201, resp.content)
                self.assertTrue(cfg["modelo"].objects.get(pk=resp.json()["id"]).activo)

    def test_patch_activo_false_se_ignora(self):
        """No se puede dar de baja por PATCH; el registro sigue activo."""
        client = self._client()
        for cfg in SATELITES:
            with self.subTest(cfg["nombre"]):
                reg = self._crear(cfg)
                resp = client.patch(
                    f"{cfg['url']}{reg.pk}/", {"activo": False}, format="json"
                )
                self.assertEqual(resp.status_code, 200, resp.content)
                reg.refresh_from_db()
                self.assertTrue(reg.activo)

    def test_patch_no_reasigna_la_orden_padre(self):
        """La FK a la orden padre es write-once: el PATCH la ignora."""
        client = self._client()
        for cfg in SATELITES:
            with self.subTest(cfg["nombre"]):
                reg = self._crear(cfg)
                original_id = getattr(reg, f"{cfg['fk']}_id")
                destino = self.padres_otra[cfg["fk"]]
                self.assertNotEqual(original_id, destino.pk)
                resp = client.patch(
                    f"{cfg['url']}{reg.pk}/", {cfg["fk"]: destino.pk}, format="json"
                )
                self.assertEqual(resp.status_code, 200, resp.content)
                reg.refresh_from_db()
                self.assertEqual(getattr(reg, f"{cfg['fk']}_id"), original_id)

    def test_campos_de_contenido_siguen_escribibles(self):
        """No regresión: los campos de contenido sí se pueden editar."""
        contenido = {
            "bordado-avances": {"cantidad_bordada": 99, "comentario": "ok"},
            "bordado-incidencias": {"tipo_incidencia": 3, "descripcion": "ok"},
            "reflejante-incidencias": {"descripcion": "ok"},
        }
        client = self._client()
        for cfg in SATELITES:
            with self.subTest(cfg["nombre"]):
                reg = self._crear(cfg)
                patch = contenido[cfg["nombre"]]
                resp = client.patch(
                    f"{cfg['url']}{reg.pk}/", patch, format="json"
                )
                self.assertEqual(resp.status_code, 200, resp.content)
                reg.refresh_from_db()
                for campo, valor in patch.items():
                    self.assertEqual(getattr(reg, campo), valor)


class SatelitesUsuarioTenantTests(TestCase):
    """``usuario`` (autoría) debe pertenecer a la misma empresa que la orden
    padre, aun cuando sea distinto de ``request.user`` — el flujo de
    supervisor registrando en nombre de otro operador está confirmado como
    legítimo y debe seguir funcionando para usuarios del mismo tenant.
    """

    @classmethod
    def setUpTestData(cls):
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")

        cls.empresa_a = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.sucursal_a = Sucursal.objects.create(
            empresa=cls.empresa_a, codigo="MTY", nombre="Monterrey"
        )
        cls.cliente_a = Cliente.objects.create(empresa=cls.empresa_a, nombre="Cliente A")
        cls.solicitante = Usuario.objects.create(
            username="supervisor",
            email="supervisor@acme.test",
            empresa=cls.empresa_a,
            sucursal_default=cls.sucursal_a,
        )
        # #1133: el PATCH de avances e incidencias de bordado exige E-PRODUCCION-OB;
        # los de reflejante, E-PRODUCCION-OR (EC-899), también al crearlos.
        _conceder_permisos(cls.solicitante, cls.empresa_a, ["E-PRODUCCION-OB", "E-PRODUCCION-OR"])
        cls.operador_mismo_tenant = Usuario.objects.create(
            username="operador_a", email="operador_a@acme.test", empresa=cls.empresa_a
        )

        pedido_a = Pedido.objects.create(
            empresa=cls.empresa_a,
            sucursal=cls.sucursal_a,
            cliente=cls.cliente_a,
            moneda=cls.moneda,
            persona_pagos="Pagos",
            correo_facturas="pagos@acme.test",
            telefono_pagos="8100000000",
            forma_pago="03",
            metodo_pago="PUE",
            uso_cfdi="G03",
        )
        cls.ob = OrdenesBordado.objects.create(
            empresa=cls.empresa_a, sucursal=cls.sucursal_a, pedido=pedido_a, folio_bordado="OB-A"
        )
        cls.orden_r = OrdenesReflejante.objects.create(
            empresa=cls.empresa_a, sucursal=cls.sucursal_a, pedido=pedido_a, folio_reflejante="OR-A"
        )
        cls.padres = {"ob": cls.ob, "orden_r": cls.orden_r}

        cls.empresa_b = Empresa.objects.create(codigo="globex", razon_social="GLOBEX SA")
        cls.operador_otro_tenant = Usuario.objects.create(
            username="operador_b", email="operador_b@globex.test", empresa=cls.empresa_b
        )

    def _client(self):
        client = APIClient()
        client.force_authenticate(user=self.solicitante)
        return client

    def _crear(self, cfg, usuario=None):
        return cfg["modelo"].objects.create(
            usuario=usuario or self.solicitante,
            **{cfg["fk"]: self.padres[cfg["fk"]]},
            **cfg["extra"],
        )

    def test_create_rechaza_usuario_de_otra_empresa(self):
        client = self._client()
        for cfg in SATELITES:
            with self.subTest(cfg["nombre"]):
                body = {
                    cfg["fk"]: self.padres[cfg["fk"]].pk,
                    "usuario": self.operador_otro_tenant.pk,
                    **cfg["extra"],
                }
                resp = client.post(cfg["url"], body, format="json")
                if cfg.get("usuario_read_only"):
                    # ``usuario`` read_only: el valor del cliente se ignora en
                    # vez de rechazarse. El registro se crea a nombre del
                    # solicitante (request.user), nunca del operador ajeno, así
                    # que el cross-tenant queda cerrado por construcción.
                    self.assertEqual(resp.status_code, 201, resp.content)
                    creado = cfg["modelo"].objects.get(pk=resp.json()["id"])
                    self.assertEqual(creado.usuario_id, self.solicitante.pk)
                    creado.delete()
                    continue
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn("usuario", resp.json())
                self.assertEqual(cfg["modelo"].objects.count(), 0)

    def test_create_acepta_usuario_de_la_misma_empresa_distinto_al_solicitante(self):
        """No regresión: supervisor-en-nombre-de-otro-operador sigue funcionando
        para los satélites con autoría client-supplied. En bordado-avances la
        autoría la fuerza el ViewSet (usuario read_only), así que el operador
        indicado se ignora y queda el solicitante."""
        client = self._client()
        for cfg in SATELITES:
            with self.subTest(cfg["nombre"]):
                body = {
                    cfg["fk"]: self.padres[cfg["fk"]].pk,
                    "usuario": self.operador_mismo_tenant.pk,
                    **cfg["extra"],
                }
                resp = client.post(cfg["url"], body, format="json")
                self.assertEqual(resp.status_code, 201, resp.content)
                creado = cfg["modelo"].objects.get(pk=resp.json()["id"])
                esperado = (
                    self.solicitante.pk
                    if cfg.get("usuario_read_only")
                    else self.operador_mismo_tenant.pk
                )
                self.assertEqual(creado.usuario_id, esperado)
                creado.delete()

    def test_patch_rechaza_reasignar_a_usuario_de_otra_empresa(self):
        """Caso real: PATCH que sólo toca ``usuario`` (corrige autoría) sin
        tocar la orden padre — que de todas formas es inmutable."""
        client = self._client()
        for cfg in SATELITES:
            with self.subTest(cfg["nombre"]):
                reg = self._crear(cfg)
                resp = client.patch(
                    f"{cfg['url']}{reg.pk}/",
                    {"usuario": self.operador_otro_tenant.pk},
                    format="json",
                )
                if cfg.get("usuario_read_only"):
                    # read_only: el PATCH ignora ``usuario`` en vez de
                    # rechazarlo; no hay 400 y la autoría no cambia.
                    self.assertEqual(resp.status_code, 200, resp.content)
                else:
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertIn("usuario", resp.json())
                reg.refresh_from_db()
                self.assertNotEqual(reg.usuario_id, self.operador_otro_tenant.pk)

    def test_patch_acepta_reasignar_a_usuario_de_la_misma_empresa(self):
        client = self._client()
        for cfg in SATELITES:
            with self.subTest(cfg["nombre"]):
                reg = self._crear(cfg)
                resp = client.patch(
                    f"{cfg['url']}{reg.pk}/",
                    {"usuario": self.operador_mismo_tenant.pk},
                    format="json",
                )
                self.assertEqual(resp.status_code, 200, resp.content)
                reg.refresh_from_db()
                if cfg.get("usuario_read_only"):
                    # read_only: la reasignación se ignora; la autoría queda en
                    # el solicitante con que ``_crear`` levantó el registro.
                    self.assertEqual(reg.usuario_id, self.solicitante.pk)
                else:
                    self.assertEqual(reg.usuario_id, self.operador_mismo_tenant.pk)


class SatelitesOrdenPadreTenantTests(TestCase):
    """La orden padre (``ob``/``orden_r``) debe pertenecer a la empresa del
    solicitante en creación.

    Gap que dejaba abierto el chequeo de ``usuario`` de la sesión anterior:
    ``create()`` no pasa por ``get_queryset()`` (eso sólo filtra list/
    retrieve/update/destroy vía ``get_object()``), así que sin este chequeo
    un usuario de la empresa A podía crear un avance/incidencia apuntando a
    una orden de la empresa B.
    """

    @classmethod
    def setUpTestData(cls):
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")

        cls.empresa_a = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.sucursal_a = Sucursal.objects.create(
            empresa=cls.empresa_a, codigo="MTY", nombre="Monterrey"
        )
        cls.cliente_a = Cliente.objects.create(empresa=cls.empresa_a, nombre="Cliente A")
        cls.solicitante = Usuario.objects.create(
            username="operador_a",
            email="operador_a@acme.test",
            empresa=cls.empresa_a,
            sucursal_default=cls.sucursal_a,
        )
        # Capturar avances e incidencias exige el código de su orden (EC-899).
        _conceder_permisos(cls.solicitante, cls.empresa_a, ["E-PRODUCCION-OB", "E-PRODUCCION-OR"])
        cls.superuser_sin_empresa = Usuario.objects.create(
            username="root", email="root@nowhere.test", is_superuser=True
        )

        pedido_a = Pedido.objects.create(
            empresa=cls.empresa_a,
            sucursal=cls.sucursal_a,
            cliente=cls.cliente_a,
            moneda=cls.moneda,
            persona_pagos="Pagos",
            correo_facturas="pagos@acme.test",
            telefono_pagos="8100000000",
            forma_pago="03",
            metodo_pago="PUE",
            uso_cfdi="G03",
        )
        cls.ob_propia = OrdenesBordado.objects.create(
            empresa=cls.empresa_a, sucursal=cls.sucursal_a, pedido=pedido_a, folio_bordado="OB-A"
        )
        cls.orden_r_propia = OrdenesReflejante.objects.create(
            empresa=cls.empresa_a, sucursal=cls.sucursal_a, pedido=pedido_a, folio_reflejante="OR-A"
        )
        cls.padres_propios = {"ob": cls.ob_propia, "orden_r": cls.orden_r_propia}

        cls.empresa_b = Empresa.objects.create(codigo="globex", razon_social="GLOBEX SA")
        cls.sucursal_b = Sucursal.objects.create(
            empresa=cls.empresa_b, codigo="GDL", nombre="Guadalajara"
        )
        cls.cliente_b = Cliente.objects.create(empresa=cls.empresa_b, nombre="Cliente B")
        pedido_b = Pedido.objects.create(
            empresa=cls.empresa_b,
            sucursal=cls.sucursal_b,
            cliente=cls.cliente_b,
            moneda=cls.moneda,
            persona_pagos="Pagos",
            correo_facturas="pagos@globex.test",
            telefono_pagos="8100000001",
            forma_pago="03",
            metodo_pago="PUE",
            uso_cfdi="G03",
        )
        cls.ob_ajena = OrdenesBordado.objects.create(
            empresa=cls.empresa_b, sucursal=cls.sucursal_b, pedido=pedido_b, folio_bordado="OB-B"
        )
        cls.orden_r_ajena = OrdenesReflejante.objects.create(
            empresa=cls.empresa_b, sucursal=cls.sucursal_b, pedido=pedido_b, folio_reflejante="OR-B"
        )
        cls.padres_ajenos = {"ob": cls.ob_ajena, "orden_r": cls.orden_r_ajena}

    def _client(self, user=None):
        client = APIClient()
        client.force_authenticate(user=user or self.solicitante)
        return client

    def test_create_rechaza_orden_padre_de_otra_empresa(self):
        client = self._client()
        for cfg in SATELITES:
            with self.subTest(cfg["nombre"]):
                body = {
                    cfg["fk"]: self.padres_ajenos[cfg["fk"]].pk,
                    "usuario": self.solicitante.pk,
                    **cfg["extra"],
                }
                resp = client.post(cfg["url"], body, format="json")
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn(cfg["fk"], resp.json())
                self.assertEqual(cfg["modelo"].objects.count(), 0)

    def test_create_acepta_orden_padre_de_la_propia_empresa(self):
        """No regresión: creación normal contra una orden del propio tenant."""
        client = self._client()
        for cfg in SATELITES:
            with self.subTest(cfg["nombre"]):
                body = {
                    cfg["fk"]: self.padres_propios[cfg["fk"]].pk,
                    "usuario": self.solicitante.pk,
                    **cfg["extra"],
                }
                resp = client.post(cfg["url"], body, format="json")
                self.assertEqual(resp.status_code, 201, resp.content)
                creado = cfg["modelo"].objects.get(pk=resp.json()["id"])
                self.assertEqual(
                    getattr(creado, f"{cfg['fk']}_id"), self.padres_propios[cfg["fk"]].pk
                )
                creado.delete()

    def test_superuser_sin_empresa_tambien_es_rechazado(self):
        """Mismo criterio que ``_validar_contexto``: el chequeo de empresa
        corre incondicional, sin excepción de superuser (sólo la sucursal
        tiene bypass de ``es_staff`` en el service, fuera de alcance aquí)."""
        client = self._client(user=self.superuser_sin_empresa)
        for cfg in SATELITES:
            with self.subTest(cfg["nombre"]):
                body = {
                    cfg["fk"]: self.padres_propios[cfg["fk"]].pk,
                    "usuario": self.solicitante.pk,
                    **cfg["extra"],
                }
                resp = client.post(cfg["url"], body, format="json")
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn(cfg["fk"], resp.json())
                self.assertEqual(cfg["modelo"].objects.count(), 0)

    def test_falla_limpio_cuando_orden_y_usuario_son_ambos_cross_tenant(self):
        """No conflictúa con el chequeo de ``usuario`` de la sesión anterior:
        un body donde AMBOS chequeos fallarían de evaluarse por separado
        (orden de empresa B, usuario de empresa A) produce un solo error
        claro —el de la orden, que se evalúa primero y cortocircuita— y no
        una mezcla confusa ni un 500."""
        client = self._client()
        for cfg in SATELITES:
            with self.subTest(cfg["nombre"]):
                body = {
                    cfg["fk"]: self.padres_ajenos[cfg["fk"]].pk,
                    "usuario": self.solicitante.pk,
                    **cfg["extra"],
                }
                resp = client.post(cfg["url"], body, format="json")
                self.assertEqual(resp.status_code, 400, resp.content)
                payload = resp.json()
                self.assertIn(cfg["fk"], payload)
                self.assertNotIn("usuario", payload)
                self.assertEqual(cfg["modelo"].objects.count(), 0)


class ReflejanteAvancesContratoTenantTests(TestCase):
    """``reflejante-avances`` con el contrato de a352618: POST/DELETE con
    ``{orden_r, cantidad, comentario?}``, sin PATCH, autor de la sesión y gate de
    Producción. Reúne todas sus garantías multi-tenant (antes repartidas en los
    loops ``SATELITES``), con un alta que sí pasa el tope de piezas: listado y
    detalle acotados a la empresa y sucursal, sin empresa nada, alta contra una
    orden ajena rechazada, autoría de la sesión, baja ajena 404 y sin PATCH.
    """

    URL = "/api/v1/produccion/reflejante-avances/"

    @classmethod
    def _tenant(cls, codigo, email):
        from seguridad.models import Rol, UsuarioRol
        from seguridad.role_identity import CLAVE_DEPARTAMENTO_PRODUCCION

        empresa = Empresa.objects.create(codigo=codigo, razon_social=f"{codigo} SA")
        sucursal = Sucursal.objects.create(empresa=empresa, codigo=codigo[:3].upper(), nombre=codigo)
        cliente = Cliente.objects.create(empresa=empresa, nombre=f"Cliente {codigo}")
        usuario = Usuario.objects.create(username=email, email=email, empresa=empresa, sucursal_default=sucursal)
        rol = Rol.objects.create(
            empresa=empresa, codigo=f"PRODUCCION-{codigo}", nombre="Producción",
            clave_departamento=CLAVE_DEPARTAMENTO_PRODUCCION,
        )
        UsuarioRol.objects.create(usuario=usuario, rol=rol, empresa=empresa)
        # #1133: el departamento ya no basta para leer; hace falta el código de OR.
        # Capturar avances exige además E-PRODUCCION-OR (EC-899).
        _conceder_permisos(usuario, empresa, ["R-PRODUCCION-OR", "E-PRODUCCION-OR"])
        pedido = Pedido.objects.create(
            empresa=empresa, sucursal=sucursal, cliente=cliente, moneda=cls.moneda,
            persona_pagos="Pagos", correo_facturas=email, telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        orden_r = OrdenesReflejante.objects.create(
            empresa=empresa, sucursal=sucursal, pedido=pedido, folio_reflejante=f"OR-{codigo}",
        )
        # 10 piezas programadas: el alta exige Σ avances ≤ Σ renglones.
        OrdenReflejanteDetalle.objects.create(
            orden_r=orden_r, cantidad=10,
            pedido_detalle=PedidoDetalle.objects.create(pedido=pedido, producto_nombre_externo="Playera"),
            producto=Producto.objects.create(tipo=_tipo_producto(), empresa=empresa, nombre=f"Playera {codigo}"),
        )
        avance = ReflejanteAvances.objects.create(orden_r=orden_r, usuario=usuario, cantidad_aplicada=1)
        return {"empresa": empresa, "sucursal": sucursal, "usuario": usuario, "orden_r": orden_r, "avance": avance}

    @classmethod
    def setUpTestData(cls):
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.a = cls._tenant("acme", "a@acme.test")
        cls.b = cls._tenant("globex", "b@globex.test")
        cls.operador_a = Usuario.objects.create(
            username="operador_a2", email="operador_a2@acme.test", empresa=cls.a["empresa"],
        )

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(user=self.a["usuario"])

    def _alta(self, **extra):
        return self.client.post(self.URL, {"orden_r": self.a["orden_r"].pk, "cantidad": 2, **extra}, format="json")

    def _ids(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        resp = client.get(self.URL)
        self.assertEqual(resp.status_code, 200)
        return [row["id"] for row in resp.json()]

    # --- lectura -----------------------------------------------------------------

    def test_listado_solo_trae_la_propia_empresa(self):
        self.assertEqual(self._ids(self.a["usuario"]), [self.a["avance"].pk])
        self.assertEqual(self._ids(self.b["usuario"]), [self.b["avance"].pk])

    def test_usuario_sin_acceso_a_la_sucursal_no_ve_el_registro(self):
        otra = Sucursal.objects.create(empresa=self.a["empresa"], codigo="CDMX", nombre="Ciudad de México")
        forastero = Usuario.objects.create(
            username="forastero-ra", email="forastero-ra@acme.test", empresa=self.a["empresa"],
            sucursal_default=otra,
        )
        _conceder_permisos(forastero, self.a["empresa"], ["R-PRODUCCION-OR"])
        self.assertEqual(self._ids(forastero), [])
        client = APIClient()
        client.force_authenticate(user=forastero)
        self.assertEqual(client.get(f"{self.URL}{self.a['avance'].pk}/").status_code, 404)

    def test_sin_empresa_no_ve_nada_ni_el_superusuario(self):
        sin_empresa = Usuario.objects.create(username="huerfano-ra", email="huerfano-ra@nowhere.test")
        _conceder_permisos_sin_empresa(sin_empresa, ["R-PRODUCCION-OR"])
        root = Usuario.objects.create(username="root-ra", email="root-ra@nowhere.test", is_superuser=True)
        for user in (sin_empresa, root):
            with self.subTest(user=user.username):
                self.assertEqual(self._ids(user), [])

    def test_superusuario_ve_solo_su_empresa_activa(self):
        root = Usuario.objects.create(
            username="root-ra-a", email="root-ra-a@acme.test", is_superuser=True, empresa=self.a["empresa"],
        )
        self.assertEqual(self._ids(root), [self.a["avance"].pk])

    def test_alta_legitima_con_autor_de_la_sesion(self):
        # ``activo`` y ``usuario`` del body se ignoran: nace activo y a nombre del solicitante.
        resp = self._alta(usuario=self.operador_a.pk, activo=False)

        self.assertEqual(resp.status_code, 201, resp.data)
        creado = ReflejanteAvances.objects.get(pk=resp.data["id"])
        self.assertEqual(
            (creado.orden_r_id, creado.cantidad_aplicada, creado.activo, creado.usuario_id),
            (self.a["orden_r"].pk, 2, True, self.a["usuario"].pk),
        )

    def test_usuario_de_otra_empresa_en_el_body_se_ignora(self):
        resp = self._alta(usuario=self.b["usuario"].pk)

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(ReflejanteAvances.objects.get(pk=resp.data["id"]).usuario_id, self.a["usuario"].pk)

    def test_alta_con_orden_de_otra_empresa_es_400_sin_crear_nada(self):
        # Con un ``usuario`` ajeno también: un solo error claro, el de la orden.
        antes = ReflejanteAvances.objects.count()
        resp = self.client.post(
            self.URL, {"orden_r": self.b["orden_r"].pk, "cantidad": 1, "usuario": self.b["usuario"].pk}, format="json",
        )

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("orden_r", resp.data)
        self.assertNotIn("usuario", resp.data)
        self.assertEqual(ReflejanteAvances.objects.count(), antes)

    def test_superusuario_sin_empresa_no_da_de_alta(self):
        root = Usuario.objects.create(username="root-ra-se", email="root-ra-se@nowhere.test", is_superuser=True)
        client = APIClient()
        client.force_authenticate(user=root)
        antes = ReflejanteAvances.objects.count()
        resp = client.post(self.URL, {"orden_r": self.a["orden_r"].pk, "cantidad": 1}, format="json")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("orden_r", resp.data)
        self.assertEqual(ReflejanteAvances.objects.count(), antes)

    def test_lectura_y_baja_de_otra_empresa_son_404(self):
        ajeno = self.b["avance"]
        self.assertEqual(self.client.get(f"{self.URL}{self.a['avance'].pk}/").status_code, 200)
        self.assertEqual(self.client.get(f"{self.URL}{ajeno.pk}/").status_code, 404)
        self.assertEqual(self.client.delete(f"{self.URL}{ajeno.pk}/").status_code, 404)
        ajeno.refresh_from_db()
        self.assertTrue(ajeno.activo)

    def test_patch_es_405_y_no_modifica_ni_el_propio_ni_el_ajeno(self):
        for avance in (self.a["avance"], self.b["avance"]):
            with self.subTest(avance=avance.pk):
                # Ni contenido, ni baja por ``activo``, ni reasignar orden o autor.
                orden_original, autor_original = avance.orden_r_id, avance.usuario_id
                resp = self.client.patch(
                    f"{self.URL}{avance.pk}/",
                    {"comentario": "tocado", "cantidad": 9, "activo": False,
                     "orden_r": self.b["orden_r"].pk if avance is self.a["avance"] else self.a["orden_r"].pk,
                     "usuario": self.operador_a.pk},
                    format="json",
                )
                self.assertEqual(resp.status_code, 405)
                avance.refresh_from_db()
                self.assertEqual(
                    (avance.comentario, avance.cantidad_aplicada, avance.activo, avance.orden_r_id, avance.usuario_id),
                    (None, 1, True, orden_original, autor_original),
                )


class OrdenReflejanteListShapeTests(TestCase):
    """Etiquetas legibles ``empresa_nombre``/``sucursal_nombre`` en el shape.

    Aditivo: los ids crudos ``empresa``/``sucursal`` siguen viajando igual; se
    suman las etiquetas para que el frontend no muestre ``#1``. Mismo patrón
    ``source=`` que ``pedido_folio``.
    """

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.sucursal = Sucursal.objects.create(
            empresa=cls.empresa, codigo="MTY", nombre="Monterrey"
        )
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente 1")
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera")
        cls.talla = Talla.objects.create(nombre="CH")
        cls.usuario = Usuario.objects.create(
            username="operador",
            email="operador@acme.test",
            empresa=cls.empresa,
            sucursal_default=cls.sucursal,
            is_admin_empresa=True,
        )

    def _crear_orden(self, i, n_detalles=2):
        pedido = Pedido.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente,
            moneda=self.moneda, persona_pagos="Pagos",
            correo_facturas="pagos@acme.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        pd = PedidoDetalle.objects.create(pedido=pedido, producto=self.producto)
        orden = OrdenesReflejante.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pedido=pedido,
            folio_reflejante=f"OR-{i}", usuario_asignado=self.usuario,
        )
        for _ in range(n_detalles):
            OrdenReflejanteDetalle.objects.create(
                orden_r=orden, pedido_detalle=pd, producto=self.producto,
                cantidad=1, talla=self.talla,
            )
        return orden

    def _client(self):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        return client

    def test_list_expone_empresa_y_sucursal_con_id_y_nombre(self):
        """Aditivo: los ids crudos siguen, más las etiquetas legibles."""
        self._crear_orden(1)
        fila = self._client().get("/api/v1/produccion/orden-reflejante/").json()[0]

        self.assertEqual(fila["empresa"], self.empresa.pk)
        self.assertEqual(fila["empresa_nombre"], "ACME SA")
        self.assertEqual(fila["sucursal"], self.sucursal.pk)
        self.assertEqual(fila["sucursal_nombre"], "Monterrey")
        # No se rompió lo que ya resolvía el serializer.
        self.assertIn("pedido_folio", fila)
        self.assertIn("usuario_nombre", fila)

    def test_retrieve_expone_los_mismos_campos_que_el_list(self):
        orden = self._crear_orden(1)
        detalle = self._client().get(
            f"/api/v1/produccion/orden-reflejante/{orden.pk}/"
        ).json()

        self.assertEqual(detalle["empresa_nombre"], "ACME SA")
        self.assertEqual(detalle["sucursal_nombre"], "Monterrey")

    def test_varias_ordenes_resuelven_sus_etiquetas(self):
        """Con varias órdenes en la lista, todas traen sus etiquetas."""
        for i in range(3):
            self._crear_orden(i)

        filas = self._client().get("/api/v1/produccion/orden-reflejante/").json()

        self.assertEqual(len(filas), 3)
        for fila in filas:
            self.assertEqual(fila["empresa_nombre"], "ACME SA")
            self.assertEqual(fila["sucursal_nombre"], "Monterrey")

    #: 1 query de órdenes (con los ``select_related`` en el JOIN) + 1 del
    #: ``Prefetch`` de ``detalles`` + 1 agrupada de la cobertura (lo contratado
    #: por pedido; lo cubierto sale de los ``detalles`` ya precargados desde
    #: EC-1025). No incluye las 2-3 queries de auth/sesión del request, que se
    #: aíslan usando ``CaptureQueriesContext`` sólo sobre el GET ya autenticado.
    #:
    #: Era 2 antes de exponer la cobertura en el listado y 4 con sus dos
    #: agrupadas. La que queda es CONSTANTE —no crece con el nº de órdenes ni de
    #: renglones, que es lo que sigue aseverando ``test_list_sin_n_mas_1_constante``
    #: comparando 3 contra 12 órdenes—, el mismo costo que el listado de Bordado.
    QUERIES_LIST = 3

    def test_list_sin_n_mas_1_constante(self):
        """El N+1 del serializer queda cortado: el nº de queries no crece con
        la cantidad de órdenes ni de renglones de detalle.

        El serializer resuelve por orden ``empresa``/``sucursal``/``pedido``/
        ``usuario_asignado`` y por renglón ``producto``/``talla``/``color``;
        sin el ``select_related``/``Prefetch`` del ViewSet cada uno dispararía
        una query suelta.
        """
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        client = self._client()

        for i in range(3):
            self._crear_orden(i, n_detalles=2)
        with CaptureQueriesContext(connection) as ctx:
            resp = client.get("/api/v1/produccion/orden-reflejante/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.json()), 3)
        queries_con_3 = len(ctx.captured_queries)

        # Cuádruple de órdenes y el doble de renglones por orden.
        for i in range(3, 12):
            self._crear_orden(i, n_detalles=4)
        with CaptureQueriesContext(connection) as ctx:
            resp = client.get("/api/v1/produccion/orden-reflejante/")
        self.assertEqual(len(resp.json()), 12)
        queries_con_12 = len(ctx.captured_queries)

        # Constante: mismo nº de queries con 3 y con 12 órdenes.
        self.assertEqual(queries_con_3, queries_con_12)
        # Y además fija el número exacto. Con ``force_authenticate`` no hay
        # queries de auth, así que el total es el del ORM del list: 1 de
        # órdenes + 1 del ``Prefetch`` de ``detalles`` + 1 de lo contratado.
        # Se asevera directo (no restando un "overhead" derivado de la propia
        # medición) para que una query constante de más —un ``.count()``
        # colado, un prefetch sin batch— haga fallar el test en vez de
        # absorberse.
        self.assertEqual(queries_con_3, self.QUERIES_LIST)
        self.assertEqual(queries_con_12, self.QUERIES_LIST)


class OrdenBordadoListQueriesTests(TestCase):
    """N+1 del list de orden-bordado, mismo diagnóstico que Reflejante.

    ``OrdenBordadoSerializer`` resuelve ``pedido`` (``pedido_folio``),
    ``usuario_asignado`` (``usuario_nombre``) y ``empresa``/``sucursal``
    (``empresa_nombre``/``sucursal_nombre``) por orden, y
    ``producto``/``talla``/``color`` por renglón de ``detalles``. Mismo shape
    que Reflejante ahora; CorteManga sigue sin las etiquetas de
    ``empresa``/``sucursal`` (gap reportado, no cubierto aquí).
    """

    #: 1 query de órdenes + 1 del ``Prefetch`` de ``detalles``.
    QUERIES_LIST = 2

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.sucursal = Sucursal.objects.create(
            empresa=cls.empresa, codigo="MTY", nombre="Monterrey"
        )
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente 1")
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera")
        cls.talla = Talla.objects.create(nombre="CH")
        cls.usuario = Usuario.objects.create(
            username="operador",
            email="operador@acme.test",
            empresa=cls.empresa,
            sucursal_default=cls.sucursal,
            is_admin_empresa=True,
        )

    def _crear_orden(self, i, n_detalles=2):
        pedido = Pedido.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente,
            moneda=self.moneda, persona_pagos="Pagos",
            correo_facturas="pagos@acme.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        pd = PedidoDetalle.objects.create(pedido=pedido, producto=self.producto)
        orden = OrdenesBordado.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pedido=pedido,
            folio_bordado=f"OB-{i}", usuario_asignado=self.usuario,
        )
        for _ in range(n_detalles):
            OrdenBordadoDetalle.objects.create(
                ob=orden, pedido_detalle=pd, producto=self.producto,
                cantidad=1, talla=self.talla,
            )
        return orden

    def _client(self):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        return client

    def test_list_expone_usuario_nombre(self):
        """Campo nuevo: aparece en el list con el fallback get_full_name()/email."""
        self._crear_orden(1)
        fila = self._client().get("/api/v1/produccion/orden-bordado/").json()[0]

        self.assertIn("usuario_nombre", fila)
        self.assertEqual(fila["usuario_nombre"], self.usuario.get_full_name().strip() or self.usuario.email)
        self.assertEqual(fila["usuario_asignado"], self.usuario.pk)

    def test_retrieve_expone_usuario_nombre(self):
        """Mismo shape en retrieve que en list (misma identidad de serializer)."""
        orden = self._crear_orden(1)
        detalle = self._client().get(f"/api/v1/produccion/orden-bordado/{orden.pk}/").json()

        self.assertEqual(detalle["usuario_nombre"], self.usuario.get_full_name().strip() or self.usuario.email)

    def test_list_expone_empresa_y_sucursal_con_id_y_nombre(self):
        """Aditivo: los ids crudos siguen, más las etiquetas legibles."""
        self._crear_orden(1)
        fila = self._client().get("/api/v1/produccion/orden-bordado/").json()[0]

        self.assertEqual(fila["empresa"], self.empresa.pk)
        self.assertEqual(fila["empresa_nombre"], "ACME SA")
        self.assertEqual(fila["sucursal"], self.sucursal.pk)
        self.assertEqual(fila["sucursal_nombre"], "Monterrey")

    def test_retrieve_expone_empresa_y_sucursal_con_id_y_nombre(self):
        """Mismo shape en retrieve que en list (misma identidad de serializer)."""
        orden = self._crear_orden(1)
        detalle = self._client().get(f"/api/v1/produccion/orden-bordado/{orden.pk}/").json()

        self.assertEqual(detalle["empresa_nombre"], "ACME SA")
        self.assertEqual(detalle["sucursal_nombre"], "Monterrey")

    def test_list_sin_n_mas_1_constante(self):
        """El nº de queries no crece con la cantidad de órdenes ni de
        renglones de detalle. Cada orden tiene ``usuario_asignado``/``empresa``/
        ``sucursal`` poblados (ver ``_crear_orden``), así que esto ejercita
        realmente el ``select_related`` agregado junto con ``usuario_nombre``/
        ``empresa_nombre``/``sucursal_nombre`` — sin él, este test falla
        (verificado manualmente: 5 vs. 14 queries al agregar
        ``usuario_asignado``, y 8 vs. 26 al agregar ``empresa``/``sucursal``,
        entre 3 y 12 órdenes en ambos casos)."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        client = self._client()

        for i in range(3):
            self._crear_orden(i, n_detalles=2)
        with CaptureQueriesContext(connection) as ctx:
            resp = client.get("/api/v1/produccion/orden-bordado/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.json()), 3)
        queries_con_3 = len(ctx.captured_queries)

        for i in range(3, 12):
            self._crear_orden(i, n_detalles=4)
        with CaptureQueriesContext(connection) as ctx:
            resp = client.get("/api/v1/produccion/orden-bordado/")
        self.assertEqual(len(resp.json()), 12)
        queries_con_12 = len(ctx.captured_queries)

        self.assertEqual(queries_con_3, queries_con_12)
        overhead = queries_con_3 - self.QUERIES_LIST
        self.assertGreaterEqual(overhead, 0)
        self.assertEqual(queries_con_12 - overhead, self.QUERIES_LIST)


class OrdenesCorteMangaListQueriesTests(TestCase):
    """N+1 del list de orden-corte-manga, mismo diagnóstico que Reflejante.

    ``OrdenesCorteMangaSerializer`` resuelve ``pedido`` (``pedido_folio``),
    ``usuario_asignado`` (``usuario_nombre``) y ``empresa``/``sucursal``
    (``empresa_nombre``/``sucursal_nombre``) por orden, y
    ``producto``/``talla``/``color`` por renglón de ``detalles``.
    ``OrdenCorteMangaDetalle.configuracion`` es un ``JSONField`` plano —no una
    FK—, así que no necesita ``select_related``. Mismo shape que
    Reflejante/Bordado ahora: paridad completa entre los tres serializers.
    """

    #: 1 query de órdenes + 1 del ``Prefetch`` de ``detalles``.
    QUERIES_LIST = 2

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.sucursal = Sucursal.objects.create(
            empresa=cls.empresa, codigo="MTY", nombre="Monterrey"
        )
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente 1")
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera")
        cls.talla = Talla.objects.create(nombre="CH")
        cls.usuario = Usuario.objects.create(
            username="operador",
            email="operador@acme.test",
            empresa=cls.empresa,
            sucursal_default=cls.sucursal,
            is_admin_empresa=True,
        )

    def _crear_orden(self, i, n_detalles=2):
        pedido = Pedido.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente,
            moneda=self.moneda, persona_pagos="Pagos",
            correo_facturas="pagos@acme.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        pd = PedidoDetalle.objects.create(pedido=pedido, producto=self.producto)
        orden = OrdenesCorteManga.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pedido=pedido,
            folio_ocm=f"OCM-{i}", usuario_asignado=self.usuario,
        )
        for _ in range(n_detalles):
            OrdenCorteMangaDetalle.objects.create(
                ocm=orden, pedido_detalle=pd, producto=self.producto,
                cantidad=1, talla=self.talla, configuracion={"nota": "test"},
            )
        return orden

    def _client(self):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        return client

    def test_list_expone_empresa_y_sucursal_con_id_y_nombre(self):
        """Aditivo: los ids crudos siguen, más las etiquetas legibles."""
        self._crear_orden(1)
        fila = self._client().get("/api/v1/produccion/orden-corte-manga/").json()[0]

        self.assertEqual(fila["empresa"], self.empresa.pk)
        self.assertEqual(fila["empresa_nombre"], "ACME SA")
        self.assertEqual(fila["sucursal"], self.sucursal.pk)
        self.assertEqual(fila["sucursal_nombre"], "Monterrey")

    def test_retrieve_expone_empresa_y_sucursal_con_id_y_nombre(self):
        """Mismo shape en retrieve que en list (misma identidad de serializer)."""
        orden = self._crear_orden(1)
        detalle = self._client().get(f"/api/v1/produccion/orden-corte-manga/{orden.pk}/").json()

        self.assertEqual(detalle["empresa_nombre"], "ACME SA")
        self.assertEqual(detalle["sucursal_nombre"], "Monterrey")

    def test_list_sin_n_mas_1_constante(self):
        """El nº de queries no crece con la cantidad de órdenes ni de
        renglones de detalle. Cada orden tiene ``usuario_asignado``/``empresa``/
        ``sucursal`` poblados (ver ``_crear_orden``), así que esto ejercita
        realmente el ``select_related`` completo — sin ``empresa``/``sucursal``
        en él, este test falla (verificado manualmente: 8 vs. 26 queries entre
        3 y 12 órdenes)."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        client = self._client()

        for i in range(3):
            self._crear_orden(i, n_detalles=2)
        with CaptureQueriesContext(connection) as ctx:
            resp = client.get("/api/v1/produccion/orden-corte-manga/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.json()), 3)
        queries_con_3 = len(ctx.captured_queries)

        for i in range(3, 12):
            self._crear_orden(i, n_detalles=4)
        with CaptureQueriesContext(connection) as ctx:
            resp = client.get("/api/v1/produccion/orden-corte-manga/")
        self.assertEqual(len(resp.json()), 12)
        queries_con_12 = len(ctx.captured_queries)

        self.assertEqual(queries_con_3, queries_con_12)
        overhead = queries_con_3 - self.QUERIES_LIST
        self.assertGreaterEqual(overhead, 0)
        self.assertEqual(queries_con_12 - overhead, self.QUERIES_LIST)


class OrdenBordadoParcialidadesTests(TestCase):
    """OBs parciales sobre un mismo pedido vía ``detalles_override[]``.

    Cubre lo que la constraint ``uq_orden_bordado_activa_por_pedido`` impedía
    (segunda OB parcial sobre el mismo pedido, removida en ``0026``) y el cupo
    por línea que la respalda: ``ya_asignado + nuevo <=
    PedidoDetalleTalla.cantidad``. Ese chequeo existía pero era inocuo con
    override, porque leía ``dt.cantidad`` *después* de que la rama de override
    lo pisa con lo solicitado, y terminaba comparando lo pedido contra sí mismo.

    Fixture de referencia (mismos números en todos los tests de abajo):

        pedido -> pedido_detalle -> talla CH: cantidad 10
                                 -> talla M : cantidad 6
    """

    CANTIDAD_CH = 10
    CANTIDAD_M = 6

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.sucursal = Sucursal.objects.create(
            empresa=cls.empresa, codigo="MTY", nombre="Monterrey"
        )
        SerieFolio.objects.create(
            empresa=cls.empresa,
            sucursal=cls.sucursal,
            tipo_documento="ORDEN_BORDADO",
            serie="OB",
        )
        cls.usuario = Usuario.objects.create(
            username="operador",
            email="operador@acme.test",
            empresa=cls.empresa,
            sucursal_default=cls.sucursal,
            is_admin_empresa=True,
        )
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente 1")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera")
        cls.talla_ch = Talla.objects.create(nombre="CH")
        cls.talla_m = Talla.objects.create(nombre="M")
        cls.talla_g = Talla.objects.create(nombre="G")

    def setUp(self):
        self.pedido = Pedido.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente,
            moneda=self.moneda, persona_pagos="Pagos",
            correo_facturas="pagos@acme.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        self.detalle = PedidoDetalle.objects.create(
            pedido=self.pedido, producto=self.producto
        )
        self.pdt_ch = PedidoDetalleTalla.objects.create(
            sku_muestra="SKU-TEST",
            pedido_detalle=self.detalle, talla=self.talla_ch,
            cantidad=self.CANTIDAD_CH, lleva_bordado=True,
        )
        self.pdt_m = PedidoDetalleTalla.objects.create(
            sku_muestra="SKU-TEST",
            pedido_detalle=self.detalle, talla=self.talla_m,
            cantidad=self.CANTIDAD_M, lleva_bordado=True,
        )
        # El onboarding de OB sólo ofrece pedidos que mesa de control ya
        # programó hacia BORDADO (ver ``_payload_pedidos_onboarding``); sin
        # esto el pedido de este fixture no aparecería en ningún GET.
        self.pedido.programacion_conf = {
            "programaciones": [
                {"destino": "BORDADO", "cantidad": self.CANTIDAD_CH + self.CANTIDAD_M}
            ]
        }
        self.pedido.save(update_fields=["programacion_conf"])

    def _client(self):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        return client

    def _post(self, overrides):
        """POST de onboarding con ``detalles_override``; ``overrides`` es
        ``[(PedidoDetalleTalla, cantidad), ...]``."""
        return self._client().post(
            "/api/v1/produccion/orden-bordado/onboarding/",
            {
                "pedido": self.pedido.pk,
                "detalles_override": [
                    {"pedido_detalle_talla_id": pdt.pk, "cantidad": cantidad}
                    for pdt, cantidad in overrides
                ],
            },
            format="json",
        )

    def _lineas_del_get(self):
        """``{talla_id: linea}`` del pedido de este test en el GET de onboarding,
        o ``None`` si el pedido ya no aparece en el catálogo."""
        data = self._client().get(
            "/api/v1/produccion/orden-bordado/onboarding/"
        ).json()
        pedido = next(
            (p for p in data["pedidos"] if p["id"] == self.pedido.pk), None
        )
        if pedido is None:
            return None
        return {linea["talla_id"]: linea for linea in pedido["detalles"]}

    # --- creación de parcialidades -------------------------------------------

    def test_dos_obs_parciales_secuenciales_sobre_lineas_distintas(self):
        """El caso que la constraint bloqueaba: dos OBs activas para un pedido.

        CH (10) va en la primera OB y M (6) en la segunda; no se solapan, así
        que ninguna consume cupo de la otra.
        """
        primera = self._post([(self.pdt_ch, self.CANTIDAD_CH)])
        self.assertEqual(primera.status_code, 201, primera.data)

        segunda = self._post([(self.pdt_m, self.CANTIDAD_M)])
        self.assertEqual(segunda.status_code, 201, segunda.data)

        self.assertNotEqual(primera.data["id"], segunda.data["id"])
        self.assertEqual(
            OrdenesBordado.objects.filter(pedido=self.pedido, activo=True).count(), 2
        )
        # Cada OB llevó sólo su línea, con la cantidad solicitada.
        self.assertEqual(
            [(d["talla"], d["cantidad"]) for d in primera.data["detalles"]],
            [(self.talla_ch.pk, float(self.CANTIDAD_CH))],
        )
        self.assertEqual(
            [(d["talla"], d["cantidad"]) for d in segunda.data["detalles"]],
            [(self.talla_m.pk, float(self.CANTIDAD_M))],
        )

    def test_dos_obs_parciales_sobre_la_misma_linea_hasta_agotar_el_cupo(self):
        """Fraccionar una misma línea: 4 + 6 = 10, exactamente la cantidad
        contratada de CH. El segundo POST debe pasar (cupo restante 6)."""
        primera = self._post([(self.pdt_ch, 4)])
        self.assertEqual(primera.status_code, 201, primera.data)

        segunda = self._post([(self.pdt_ch, 6)])
        self.assertEqual(segunda.status_code, 201, segunda.data)

        total = sum(
            d.cantidad
            for d in OrdenBordadoDetalle.objects.filter(
                ob__pedido=self.pedido, ob__activo=True, talla=self.talla_ch
            )
        )
        self.assertEqual(total, float(self.CANTIDAD_CH))

    def test_segunda_ob_que_excede_el_pendiente_de_la_linea_se_rechaza(self):
        """El bug del cupo: con CH ya cubierto en 4, pedir 7 más excede el
        pendiente (6) y debe dar 400 con el detalle del exceso —no 201 ni 500—.

        Ojo: 7 <= 10 (la cantidad del pedido), así que el chequeo del serializer
        lo deja pasar; quien tiene que atajarlo es el cupo del service.
        """
        self.assertEqual(self._post([(self.pdt_ch, 4)]).status_code, 201)

        resp = self._post([(self.pdt_ch, 7)])

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("detalles_exceso", resp.data)
        exceso = " ".join(str(x) for x in resp.data["detalles_exceso"])
        self.assertIn("ya_asignado=4.0", exceso)
        self.assertIn("solicitado=7.0", exceso)
        self.assertIn("disponible_restante=6.0", exceso)
        # No se creó una segunda OB.
        self.assertEqual(
            OrdenesBordado.objects.filter(pedido=self.pedido, activo=True).count(), 1
        )

    def test_ob_parcial_que_excede_sin_ob_previa_se_rechaza(self):
        """Sin OB previa el cupo es la cantidad del pedido; pedir 11 de CH (10)
        lo corta el serializer antes de llegar al service."""
        resp = self._post([(self.pdt_ch, 11)])

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(
            OrdenesBordado.objects.filter(pedido=self.pedido).count(), 0
        )

    # --- GET de onboarding: pendiente y exclusión ----------------------------

    def test_get_expone_asignada_y_pendiente_por_linea(self):
        """Tras una OB parcial de 4 sobre CH: CH queda 10/4/6 y M intacta 6/0/6."""
        self.assertEqual(self._post([(self.pdt_ch, 4)]).status_code, 201)

        lineas = self._lineas_del_get()

        self.assertIsNotNone(lineas)
        self.assertEqual(lineas[self.talla_ch.pk]["cantidad_pedido"], 10.0)
        self.assertEqual(lineas[self.talla_ch.pk]["cantidad_asignada"], 4.0)
        self.assertEqual(lineas[self.talla_ch.pk]["cantidad_pendiente"], 6.0)
        self.assertEqual(lineas[self.talla_m.pk]["cantidad_pedido"], 6.0)
        self.assertEqual(lineas[self.talla_m.pk]["cantidad_asignada"], 0.0)
        self.assertEqual(lineas[self.talla_m.pk]["cantidad_pendiente"], 6.0)

    def test_get_sin_ob_previa_reporta_pendiente_igual_a_lo_pedido(self):
        lineas = self._lineas_del_get()

        self.assertIsNotNone(lineas)
        for pdt, talla in ((self.pdt_ch, self.talla_ch), (self.pdt_m, self.talla_m)):
            linea = lineas[talla.pk]
            self.assertEqual(linea["cantidad_asignada"], 0.0)
            self.assertEqual(linea["cantidad_pendiente"], float(pdt.cantidad))

    def test_pedido_totalmente_cubierto_desaparece_del_get(self):
        """CH (10) y M (6) cubiertas al 100%: no queda nada que bordar."""
        resp = self._post(
            [(self.pdt_ch, self.CANTIDAD_CH), (self.pdt_m, self.CANTIDAD_M)]
        )
        self.assertEqual(resp.status_code, 201, resp.data)

        self.assertIsNone(self._lineas_del_get())

    def test_pedido_parcialmente_cubierto_sigue_en_el_get_con_lineas_agotadas(self):
        """CH agotada (10/10) pero M pendiente: el pedido sigue apareciendo y
        viaja con **las dos** líneas, para que el frontend marque la agotada."""
        self.assertEqual(
            self._post([(self.pdt_ch, self.CANTIDAD_CH)]).status_code, 201
        )

        lineas = self._lineas_del_get()

        self.assertIsNotNone(lineas)
        self.assertEqual(len(lineas), 2)
        self.assertEqual(lineas[self.talla_ch.pk]["cantidad_asignada"], 10.0)
        self.assertEqual(lineas[self.talla_ch.pk]["cantidad_pendiente"], 0.0)
        self.assertEqual(lineas[self.talla_m.pk]["cantidad_pendiente"], 6.0)

    def test_ob_dada_de_baja_devuelve_el_cupo_y_el_pedido_al_get(self):
        """El soft delete libera cupo: ``_cantidades_asignadas_por_linea`` sólo
        cuenta OBs ``activo=True``."""
        resp = self._post(
            [(self.pdt_ch, self.CANTIDAD_CH), (self.pdt_m, self.CANTIDAD_M)]
        )
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertIsNone(self._lineas_del_get())

        OrdenesBordado.objects.get(pk=resp.data["id"]).soft_delete()

        lineas = self._lineas_del_get()
        self.assertIsNotNone(lineas)
        self.assertEqual(lineas[self.talla_ch.pk]["cantidad_pendiente"], 10.0)
        self.assertEqual(lineas[self.talla_m.pk]["cantidad_pendiente"], 6.0)

    # --- EC-969: la cancelada (8) libera, la finalizada (7) no ----------------

    def _marcar(self, ob_id, estatus):
        OrdenesBordado.objects.filter(pk=ob_id).update(estatus_bordado=estatus)

    def test_ob_cancelada_devuelve_sus_piezas_al_get_y_la_finalizada_no(self):
        E = OrdenesBordado.EstatusBordado
        cancelada = self._post([(self.pdt_ch, self.CANTIDAD_CH)])
        finalizada = self._post([(self.pdt_m, self.CANTIDAD_M)])
        self.assertEqual(cancelada.status_code, 201, cancelada.data)
        self.assertEqual(finalizada.status_code, 201, finalizada.data)
        self.assertIsNone(self._lineas_del_get())

        self._marcar(cancelada.data["id"], E.CANCELADO_LEGACY)
        self._marcar(finalizada.data["id"], E.FINALIZADO)

        lineas = self._lineas_del_get()
        self.assertIsNotNone(lineas)
        self.assertEqual(lineas[self.talla_ch.pk]["cantidad_asignada"], 0.0)
        self.assertEqual(lineas[self.talla_ch.pk]["cantidad_pendiente"], 10.0)
        self.assertEqual(lineas[self.talla_m.pk]["cantidad_asignada"], 6.0)
        self.assertEqual(lineas[self.talla_m.pk]["cantidad_pendiente"], 0.0)

    def _programar_bordado(self, cantidad):
        self.pedido.programacion_conf = {
            "programaciones": [{"destino": "BORDADO", "cantidad": cantidad}]
        }
        self.pedido.save(update_fields=["programacion_conf"])

    def test_tope_programado_admite_nueva_ob_si_la_anterior_se_cancelo(self):
        """Mesa de control programó 10 a BORDADO y la primera OB los tomó todos
        (CH). Cancelada, una OB de M (6) cabe en el tope; los cupos por línea y
        por renglón no la frenan, así que quien decidiría es el tope."""
        self._programar_bordado(10)
        primera = self._post([(self.pdt_ch, self.CANTIDAD_CH)])
        self.assertEqual(primera.status_code, 201, primera.data)
        self._marcar(primera.data["id"], OrdenesBordado.EstatusBordado.CANCELADO_LEGACY)

        resp = self._post([(self.pdt_m, self.CANTIDAD_M)])

        self.assertEqual(resp.status_code, 201, resp.data)

    def test_tope_programado_sigue_contando_la_ob_finalizada(self):
        self._programar_bordado(10)
        primera = self._post([(self.pdt_ch, self.CANTIDAD_CH)])
        self.assertEqual(primera.status_code, 201, primera.data)
        self._marcar(primera.data["id"], OrdenesBordado.EstatusBordado.FINALIZADO)

        resp = self._post([(self.pdt_m, self.CANTIDAD_M)])

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("excede lo programado", str(resp.data))


class OrdenBordadoRevisionParcialidadesTests(OrdenBordadoParcialidadesTests):
    """Defectos encontrados en la revisión de las parcialidades de OB.

    Hereda el fixture de ``OrdenBordadoParcialidadesTests``
    (CH cantidad=10, M cantidad=6, ambas ``lleva_bordado=True``).
    """

    def test_ob_parcial_en_todas_las_lineas_no_dispara_409_falso(self):
        """``buscar_existente_full_match`` contaba renglones, no piezas.

        Una OB parcial que toca las dos líneas con cantidades reducidas tiene el
        mismo número de renglones que una completa, así que el POST siguiente
        sin override recibía un 409 diciendo "ya existe ... con el 100% de las
        prendas" sobre un pedido cubierto a medias. Debe ser un 400 de exceso,
        que sí dice cuántas piezas quedan.
        """
        self.assertEqual(self._post([(self.pdt_ch, 5), (self.pdt_m, 3)]).status_code, 201)

        resp = self._client().post(
            "/api/v1/produccion/orden-bordado/onboarding/",
            {"pedido": self.pedido.pk},
            format="json",
        )

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("detalles_exceso", resp.data)
        exceso = " ".join(str(x) for x in resp.data["detalles_exceso"])
        self.assertIn("disponible_restante=5.0", exceso)
        self.assertIn("disponible_restante=3.0", exceso)

    def test_pedido_cubierto_al_100_por_ciento_sigue_dando_409(self):
        """El 409 legítimo no se pierde: cobertura real del 100% en piezas."""
        self.assertEqual(
            self._post(
                [(self.pdt_ch, self.CANTIDAD_CH), (self.pdt_m, self.CANTIDAD_M)]
            ).status_code,
            201,
        )

        resp = self._client().post(
            "/api/v1/produccion/orden-bordado/onboarding/",
            {"pedido": self.pedido.pk},
            format="json",
        )

        self.assertEqual(resp.status_code, 409, resp.data)

    def test_renglones_sin_talla_consumen_cupo(self):
        """``OrdenBordadoDetalle.talla`` es ``SET_NULL`` y el picking escribe
        NULL cuando la talla no trae variante; esas piezas existen.

        Antes caían en la clave ``(pd_id, None)`` que ningún lookup buscaba, así
        que contaban como cero y se podía reprogramar el pedido completo.
        El renglón tiene 16 piezas en total (CH 10 + M 6); con 10 ya
        programadas sin talla, sólo quedan 6.
        """
        ob = OrdenesBordado.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pedido=self.pedido,
            folio_bordado="OB-PICKING-SIN-TALLA",
        )
        OrdenBordadoDetalle.objects.create(
            ob=ob, pedido_detalle=self.detalle, producto=self.producto,
            cantidad=10, talla=None,
        )

        resp = self._post([(self.pdt_ch, self.CANTIDAD_CH)])

        self.assertEqual(resp.status_code, 400, resp.data)
        exceso = " ".join(str(x) for x in resp.data["detalles_exceso"])
        self.assertIn("total del renglón", exceso)
        self.assertIn("ya_asignado=10.0", exceso)
        self.assertIn("disponible_restante=6.0", exceso)

    def test_renglones_sin_talla_se_reflejan_en_el_pendiente_del_get(self):
        """El total pendiente del renglón baja aunque no se sepa la talla."""
        ob = OrdenesBordado.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pedido=self.pedido,
            folio_bordado="OB-PICKING-SIN-TALLA",
        )
        OrdenBordadoDetalle.objects.create(
            ob=ob, pedido_detalle=self.detalle, producto=self.producto,
            cantidad=10, talla=None,
        )

        lineas = self._lineas_del_get()

        self.assertIsNotNone(lineas)
        total_pendiente = sum(l["cantidad_pendiente"] for l in lineas.values())
        self.assertEqual(total_pendiente, 6.0)

    def test_cantidad_fraccionaria_se_rechaza(self):
        """``PedidoDetalleTalla.cantidad`` es entero: no se bordan medias prendas."""
        resp = self._post([(self.pdt_ch, 2.5)])

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("entero", str(resp.data["detalles_override"]))
        self.assertEqual(OrdenesBordado.objects.filter(pedido=self.pedido).count(), 0)

    def test_get_no_ofrece_lineas_en_cantidad_cero(self):
        """El GET filtraba sólo por ``lleva_bordado``; el service exige además
        ``cantidad > 0``, así que ofrecía renglones que el POST rechazaba con un
        'no pertenece a este pedido' falso."""
        pdt_g = PedidoDetalleTalla.objects.create(
            pedido_detalle=self.detalle, talla=self.talla_g,
            cantidad=0, lleva_bordado=True,
        )

        lineas = self._lineas_del_get()

        self.assertIsNotNone(lineas)
        self.assertNotIn(self.talla_g.pk, lineas)
        self.assertNotIn(
            pdt_g.pk, [l["pedido_detalle_talla_id"] for l in lineas.values()]
        )

    def test_get_no_dispara_una_query_por_pedido_detalle(self):
        """El ``Prefetch`` filtrado sustituye al ``det.tallas.filter(...)`` que
        ignoraba la caché y consultaba una vez por ``PedidoDetalle``.

        Se afirma que el número de queries **no crece** con los renglones (mismo
        criterio que ``test_list_sin_n_mas_1_constante``), no un número mágico.
        """
        def _agregar_detalles(n):
            for _ in range(n):
                det = PedidoDetalle.objects.create(
                    pedido=self.pedido, producto=self.producto
                )
                PedidoDetalleTalla.objects.create(
                    sku_muestra="SKU-TEST",
                    pedido_detalle=det, talla=self.talla_ch,
                    cantidad=5, lleva_bordado=True,
                )

        def _queries():
            client = self._client()
            with CaptureQueriesContext(connection) as ctx:
                client.get("/api/v1/produccion/orden-bordado/onboarding/")
            return len(ctx)

        _agregar_detalles(1)
        con_2 = _queries()
        _agregar_detalles(8)
        con_10 = _queries()

        self.assertEqual(con_2, con_10)


class OrdenReflejanteOnboardingGetTests(TestCase):
    """El GET de OR debe exponer el mismo pendiente que el de OB.

    Los tres onboardings se mantienen simétricos a propósito; sólo OB tenía
    ``cantidad_asignada``/``cantidad_pendiente``, así que OR y OCM seguían
    ofreciendo el total contratado aunque ya estuviera programado.
    """

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.sucursal = Sucursal.objects.create(
            empresa=cls.empresa, codigo="MTY", nombre="Monterrey"
        )
        SerieFolio.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal,
            tipo_documento="ORDEN_REFLEJANTE", serie="OR",
        )
        cls.usuario = Usuario.objects.create(
            username="operador", email="operador@acme.test",
            empresa=cls.empresa, sucursal_default=cls.sucursal,
            is_admin_empresa=True,
        )
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente 1")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera")
        cls.talla_ch = Talla.objects.create(nombre="CH")

    def _lineas(self):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        data = client.get("/api/v1/produccion/orden-reflejante/onboarding/").json()
        pedido = next((p for p in data["pedidos"] if p["id"] == self.pedido.pk), None)
        return None if pedido is None else pedido["detalles"]

    def setUp(self):
        self.pedido = Pedido.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente,
            moneda=self.moneda, persona_pagos="Pagos",
            correo_facturas="pagos@acme.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        self.detalle = PedidoDetalle.objects.create(
            pedido=self.pedido, producto=self.producto
        )
        PedidoDetalleTalla.objects.create(
            pedido_detalle=self.detalle, talla=self.talla_ch,
            cantidad=10, lleva_reflejante=True,
        )
        # El onboarding de OR sólo ofrece pedidos programados hacia
        # REFLEJANTE (ver ``_payload_pedidos_onboarding``).
        self.pedido.programacion_conf = {
            "programaciones": [{"destino": "REFLEJANTE", "cantidad": 10}]
        }
        self.pedido.save(update_fields=["programacion_conf"])

    def test_get_expone_asignada_y_pendiente(self):
        orden = OrdenesReflejante.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pedido=self.pedido,
            folio_reflejante="OR-PARCIAL-1",
        )
        OrdenReflejanteDetalle.objects.create(
            orden_r=orden, pedido_detalle=self.detalle, producto=self.producto,
            cantidad=4, talla=self.talla_ch,
        )

        lineas = self._lineas()

        self.assertIsNotNone(lineas)
        self.assertEqual(lineas[0]["cantidad_pedido"], 10.0)
        self.assertEqual(lineas[0]["cantidad_asignada"], 4.0)
        self.assertEqual(lineas[0]["cantidad_pendiente"], 6.0)

    def test_pedido_cubierto_desaparece_del_get(self):
        orden = OrdenesReflejante.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pedido=self.pedido,
            folio_reflejante="OR-COMPLETA",
        )
        OrdenReflejanteDetalle.objects.create(
            orden_r=orden, pedido_detalle=self.detalle, producto=self.producto,
            cantidad=10, talla=self.talla_ch,
        )

        self.assertIsNone(self._lineas())


class OrdenReflejanteParcialidadesTests(TestCase):
    """ORs parciales sobre un mismo pedido vía ``detalles_override[]``.

    Análogo de ``OrdenBordadoParcialidadesTests`` para reflejante: OR tenía la
    mecánica de override y el cupo por línea, pero ni un solo test que la
    ejercitara.

    Fixture de referencia (mismos números en todos los tests de abajo):

        pedido -> pedido_detalle -> talla CH: cantidad 10
                                 -> talla M : cantidad 6
    """

    CANTIDAD_CH = 10
    CANTIDAD_M = 6

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.sucursal = Sucursal.objects.create(
            empresa=cls.empresa, codigo="MTY", nombre="Monterrey"
        )
        SerieFolio.objects.create(
            empresa=cls.empresa,
            sucursal=cls.sucursal,
            tipo_documento="ORDEN_REFLEJANTE",
            serie="OR",
        )
        cls.usuario = Usuario.objects.create(
            username="operador",
            email="operador@acme.test",
            empresa=cls.empresa,
            sucursal_default=cls.sucursal,
            is_admin_empresa=True,
        )
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente 1")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera")
        cls.talla_ch = Talla.objects.create(nombre="CH")
        cls.talla_m = Talla.objects.create(nombre="M")
        cls.talla_g = Talla.objects.create(nombre="G")

    def setUp(self):
        self.pedido = Pedido.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente,
            moneda=self.moneda, persona_pagos="Pagos",
            correo_facturas="pagos@acme.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        self.detalle = PedidoDetalle.objects.create(
            pedido=self.pedido, producto=self.producto
        )
        self.pdt_ch = PedidoDetalleTalla.objects.create(
            pedido_detalle=self.detalle, talla=self.talla_ch,
            cantidad=self.CANTIDAD_CH, lleva_reflejante=True,
        )
        self.pdt_m = PedidoDetalleTalla.objects.create(
            pedido_detalle=self.detalle, talla=self.talla_m,
            cantidad=self.CANTIDAD_M, lleva_reflejante=True,
        )
        # El onboarding de OR sólo ofrece pedidos programados hacia
        # REFLEJANTE (ver ``_payload_pedidos_onboarding``).
        self.pedido.programacion_conf = {
            "programaciones": [
                {"destino": "REFLEJANTE", "cantidad": self.CANTIDAD_CH + self.CANTIDAD_M}
            ]
        }
        self.pedido.save(update_fields=["programacion_conf"])

    def _client(self):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        return client

    def _post(self, overrides):
        """POST de onboarding con ``detalles_override``; ``overrides`` es
        ``[(PedidoDetalleTalla, cantidad), ...]``."""
        return self._client().post(
            "/api/v1/produccion/orden-reflejante/onboarding/",
            {
                "pedido": self.pedido.pk,
                "detalles_override": [
                    {"pedido_detalle_talla_id": pdt.pk, "cantidad": cantidad}
                    for pdt, cantidad in overrides
                ],
            },
            format="json",
        )

    def _lineas_del_get(self):
        """``{talla_id: linea}`` del pedido de este test en el GET de onboarding,
        o ``None`` si el pedido ya no aparece en el catálogo."""
        data = self._client().get(
            "/api/v1/produccion/orden-reflejante/onboarding/"
        ).json()
        pedido = next(
            (p for p in data["pedidos"] if p["id"] == self.pedido.pk), None
        )
        if pedido is None:
            return None
        return {linea["talla_id"]: linea for linea in pedido["detalles"]}

    # --- creación de parcialidades -------------------------------------------

    def test_dos_ors_parciales_secuenciales_sobre_lineas_distintas(self):
        """Dos ORs activas para un pedido: CH (10) en la primera y M (6) en la
        segunda; no se solapan, así que ninguna consume cupo de la otra."""
        primera = self._post([(self.pdt_ch, self.CANTIDAD_CH)])
        self.assertEqual(primera.status_code, 201, primera.data)

        segunda = self._post([(self.pdt_m, self.CANTIDAD_M)])
        self.assertEqual(segunda.status_code, 201, segunda.data)

        self.assertNotEqual(primera.data["id"], segunda.data["id"])
        self.assertEqual(
            OrdenesReflejante.objects.filter(pedido=self.pedido, activo=True).count(), 2
        )
        self.assertEqual(
            [(d["talla"], d["cantidad"]) for d in primera.data["detalles"]],
            [(self.talla_ch.pk, float(self.CANTIDAD_CH))],
        )
        self.assertEqual(
            [(d["talla"], d["cantidad"]) for d in segunda.data["detalles"]],
            [(self.talla_m.pk, float(self.CANTIDAD_M))],
        )

    def test_dos_ors_parciales_sobre_la_misma_linea_hasta_agotar_el_cupo(self):
        """Fraccionar una misma línea: 4 + 6 = 10, exactamente la cantidad
        contratada de CH. El segundo POST debe pasar (cupo restante 6).

        Es también el test de la tolerancia ``EPS_CANTIDAD``: sin ella, el
        residuo de coma flotante de la suma podía dejar el segundo POST un
        epsilon por encima del pendiente y devolver un 400 falso.
        """
        primera = self._post([(self.pdt_ch, 4)])
        self.assertEqual(primera.status_code, 201, primera.data)

        segunda = self._post([(self.pdt_ch, 6)])
        self.assertEqual(segunda.status_code, 201, segunda.data)

        total = sum(
            d.cantidad
            for d in OrdenReflejanteDetalle.objects.filter(
                orden_r__pedido=self.pedido, orden_r__activo=True, talla=self.talla_ch
            )
        )
        self.assertEqual(total, float(self.CANTIDAD_CH))

    def test_segunda_or_que_excede_el_pendiente_de_la_linea_se_rechaza(self):
        """Con CH ya cubierto en 4, pedir 7 más excede el pendiente (6) y debe
        dar 400 con el detalle del exceso —no 201 ni 500—.

        Ojo: 7 <= 10 (la cantidad del pedido), así que el chequeo del serializer
        lo deja pasar; quien tiene que atajarlo es el cupo del service.
        """
        self.assertEqual(self._post([(self.pdt_ch, 4)]).status_code, 201)

        resp = self._post([(self.pdt_ch, 7)])

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("detalles_exceso", resp.data)
        exceso = " ".join(str(x) for x in resp.data["detalles_exceso"])
        self.assertIn("ya_asignado=4.0", exceso)
        self.assertIn("solicitado=7.0", exceso)
        self.assertIn("disponible_restante=6.0", exceso)
        self.assertEqual(
            OrdenesReflejante.objects.filter(pedido=self.pedido, activo=True).count(), 1
        )

    def test_or_parcial_que_excede_sin_or_previa_se_rechaza(self):
        """Sin OR previa el cupo es la cantidad del pedido; pedir 11 de CH (10)
        lo corta el serializer antes de llegar al service."""
        resp = self._post([(self.pdt_ch, 11)])

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(
            OrdenesReflejante.objects.filter(pedido=self.pedido).count(), 0
        )

    # --- GET de onboarding: pendiente y exclusión ----------------------------

    def test_get_expone_asignada_y_pendiente_por_linea(self):
        """Tras una OR parcial de 4 sobre CH: CH queda 10/4/6 y M intacta 6/0/6."""
        self.assertEqual(self._post([(self.pdt_ch, 4)]).status_code, 201)

        lineas = self._lineas_del_get()

        self.assertIsNotNone(lineas)
        self.assertEqual(lineas[self.talla_ch.pk]["cantidad_pedido"], 10.0)
        self.assertEqual(lineas[self.talla_ch.pk]["cantidad_asignada"], 4.0)
        self.assertEqual(lineas[self.talla_ch.pk]["cantidad_pendiente"], 6.0)
        self.assertEqual(lineas[self.talla_m.pk]["cantidad_pedido"], 6.0)
        self.assertEqual(lineas[self.talla_m.pk]["cantidad_asignada"], 0.0)
        self.assertEqual(lineas[self.talla_m.pk]["cantidad_pendiente"], 6.0)

    def test_pedido_totalmente_cubierto_desaparece_del_get(self):
        """CH (10) y M (6) cubiertas al 100%: no queda nada que reflejar."""
        resp = self._post(
            [(self.pdt_ch, self.CANTIDAD_CH), (self.pdt_m, self.CANTIDAD_M)]
        )
        self.assertEqual(resp.status_code, 201, resp.data)

        self.assertIsNone(self._lineas_del_get())

    def test_or_dada_de_baja_devuelve_el_cupo_y_el_pedido_al_get(self):
        """El soft delete libera cupo: ``_cantidades_asignadas_por_linea`` sólo
        cuenta ORs ``activo=True``."""
        resp = self._post(
            [(self.pdt_ch, self.CANTIDAD_CH), (self.pdt_m, self.CANTIDAD_M)]
        )
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertIsNone(self._lineas_del_get())

        OrdenesReflejante.objects.get(pk=resp.data["id"]).soft_delete()

        lineas = self._lineas_del_get()
        self.assertIsNotNone(lineas)
        self.assertEqual(lineas[self.talla_ch.pk]["cantidad_pendiente"], 10.0)
        self.assertEqual(lineas[self.talla_m.pk]["cantidad_pendiente"], 6.0)

    # --- endurecimiento portado de OB ----------------------------------------

    def test_or_parcial_en_todas_las_lineas_no_dispara_409_falso(self):
        """Una OR parcial que toca las dos líneas con cantidades reducidas tiene
        el mismo número de renglones que una completa; el POST siguiente sin
        override debe dar el 400 de exceso —que sí dice cuántas piezas quedan—,
        no un 409 de "ya existe con el 100% de las prendas"."""
        self.assertEqual(self._post([(self.pdt_ch, 5), (self.pdt_m, 3)]).status_code, 201)

        resp = self._client().post(
            "/api/v1/produccion/orden-reflejante/onboarding/",
            {"pedido": self.pedido.pk},
            format="json",
        )

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("detalles_exceso", resp.data)
        exceso = " ".join(str(x) for x in resp.data["detalles_exceso"])
        self.assertIn("disponible_restante=5.0", exceso)
        self.assertIn("disponible_restante=3.0", exceso)

    def test_pedido_cubierto_al_100_por_ciento_sigue_dando_409(self):
        """El 409 legítimo no se pierde: cobertura real del 100% en piezas."""
        self.assertEqual(
            self._post(
                [(self.pdt_ch, self.CANTIDAD_CH), (self.pdt_m, self.CANTIDAD_M)]
            ).status_code,
            201,
        )

        resp = self._client().post(
            "/api/v1/produccion/orden-reflejante/onboarding/",
            {"pedido": self.pedido.pk},
            format="json",
        )

        self.assertEqual(resp.status_code, 409, resp.data)

    def test_renglones_sin_talla_consumen_cupo(self):
        """Fix (c): ``_asignado_sin_talla`` se calculaba y se descartaba.

        ``OrdenReflejanteDetalle.talla`` es ``SET_NULL`` y el picking escribe
        NULL cuando la talla no trae variante; esas piezas existen. Sin el
        segundo corte por ``pedido_detalle`` caían en una clave que ningún
        lookup buscaba y contaban como cero, así que se podía reprogramar el
        pedido completo. El renglón tiene 16 piezas (CH 10 + M 6); con 10 ya
        programadas sin talla, sólo quedan 6.
        """
        orden = OrdenesReflejante.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pedido=self.pedido,
            folio_reflejante="OR-PICKING-SIN-TALLA",
        )
        OrdenReflejanteDetalle.objects.create(
            orden_r=orden, pedido_detalle=self.detalle, producto=self.producto,
            cantidad=10, talla=None,
        )

        resp = self._post([(self.pdt_ch, self.CANTIDAD_CH)])

        self.assertEqual(resp.status_code, 400, resp.data)
        exceso = " ".join(str(x) for x in resp.data["detalles_exceso"])
        self.assertIn("total del renglón", exceso)
        self.assertIn("ya_asignado=10.0", exceso)
        self.assertIn("disponible_restante=6.0", exceso)

    def test_cantidad_fraccionaria_se_rechaza(self):
        """Fix (b): ``PedidoDetalleTalla.cantidad`` es entero, no se reflejan
        medias prendas. Antes de este arreglo el POST devolvía 201."""
        resp = self._post([(self.pdt_ch, 2.5)])

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("entero", str(resp.data["detalles_override"]))
        self.assertEqual(
            OrdenesReflejante.objects.filter(pedido=self.pedido).count(), 0
        )

    def test_pedido_detalle_talla_desconocido_se_rechaza(self):
        """Fix (e): el id que no está entre las tallas elegibles se RECHAZA.

        Antes se descartaba en silencio y el POST devolvía 201 con menos
        renglones de los pedidos. Una talla marcada pero en cantidad 0 es
        justamente ese caso: ``tallas_orden_trabajo_qs`` la excluye, así que
        pasa el serializer (existe, pertenece al pedido, ``lleva_reflejante``)
        y sólo el service puede atajarla.
        """
        pdt_g = PedidoDetalleTalla.objects.create(
            pedido_detalle=self.detalle, talla=self.talla_g,
            cantidad=0, lleva_reflejante=True,
        )

        resp = self._post([(self.pdt_ch, 5), (pdt_g, 3)])

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn(str(pdt_g.pk), str(resp.data))
        self.assertEqual(
            OrdenesReflejante.objects.filter(pedido=self.pedido).count(), 0
        )

    def test_cupo_no_dispara_una_query_por_linea(self):
        """Fix (e), segunda mitad: el loop de cupo re-consultaba
        ``PedidoDetalleTalla`` una vez por renglón. Ahora usa la foto tomada
        antes del loop, así que el nº de queries del SERVICE no crece con el nº
        de líneas.

        Se mide el service directamente, no el POST HTTP: el ``validate`` del
        serializer hace su propio ``.get()`` por renglón de ``detalles_override``
        —comportamiento preexistente, idéntico en ``OrdenBordadoSerializer``—
        que enmascararía la medición. Lo que este test fija es el service.
        """
        def _queries_para(overrides):
            with CaptureQueriesContext(connection) as ctx:
                OrdenReflejanteService.save(
                    {
                        "pedido": self.pedido,
                        "detalles_override": [
                            {"pedido_detalle_talla_id": pdt.pk, "cantidad": cantidad}
                            for pdt, cantidad in overrides
                        ],
                    },
                    self.usuario,
                )
            return len(ctx)

        con_1 = _queries_para([(self.pdt_ch, 1)])
        con_2 = _queries_para([(self.pdt_ch, 1), (self.pdt_m, 1)])

        self.assertEqual(con_1, con_2)


class OrdenReflejanteCoberturaParcialidadTests(OrdenReflejanteParcialidadesTests):
    """Cobertura en el listado y parcialidad en el detalle de la OR.

    Hereda el fixture de ``OrdenReflejanteParcialidadesTests``
    (CH cantidad=10, M cantidad=6, ambas ``lleva_reflejante=True``; total
    contratado = 16 piezas).
    """

    def _fila_del_list(self, orden_id):
        filas = self._client().get("/api/v1/produccion/orden-reflejante/").json()
        return next((f for f in filas if f["id"] == orden_id), None)

    def _detalle(self, orden_id):
        return self._client().get(
            f"/api/v1/produccion/orden-reflejante/{orden_id}/"
        ).json()

    # --- listado -------------------------------------------------------------

    def test_list_expone_cobertura_parcial(self):
        """Una OR de 4 piezas sobre un pedido que contrató 16."""
        resp = self._post([(self.pdt_ch, 4)])
        self.assertEqual(resp.status_code, 201, resp.data)

        fila = self._fila_del_list(resp.data["id"])

        self.assertIsNotNone(fila)
        self.assertEqual(fila["cantidad_cubierta"], 4)
        self.assertEqual(fila["cantidad_contratada"], 16)
        self.assertFalse(fila["cobertura_completa"])

    def test_list_expone_cobertura_completa(self):
        resp = self._post(
            [(self.pdt_ch, self.CANTIDAD_CH), (self.pdt_m, self.CANTIDAD_M)]
        )
        self.assertEqual(resp.status_code, 201, resp.data)

        fila = self._fila_del_list(resp.data["id"])

        self.assertEqual(fila["cantidad_cubierta"], 16)
        self.assertEqual(fila["cantidad_contratada"], 16)
        self.assertTrue(fila["cobertura_completa"])

    def test_cobertura_no_suma_las_ordenes_hermanas(self):
        """Cada OR reporta LO QUE ELLA cubre, no el saldo del pedido: dos
        parciales distintas del mismo pedido no pueden dar el mismo número."""
        primera = self._post([(self.pdt_ch, 4)])
        segunda = self._post([(self.pdt_m, 6)])

        self.assertEqual(self._fila_del_list(primera.data["id"])["cantidad_cubierta"], 4)
        self.assertEqual(self._fila_del_list(segunda.data["id"])["cantidad_cubierta"], 6)

    def test_cobertura_usa_piso_y_no_sobre_reporta(self):
        """Piso, no redondeo: 9.6 sobre 16 publica 9, nunca 10.

        Se escribe el renglón directo porque el serializer ya no acepta
        fraccionarios (fix b); el pipeline de picking sí puede generarlos.
        """
        orden = OrdenesReflejante.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pedido=self.pedido,
            folio_reflejante="OR-FRACCION",
        )
        OrdenReflejanteDetalle.objects.create(
            orden_r=orden, pedido_detalle=self.detalle, producto=self.producto,
            cantidad=9.6, talla=self.talla_ch,
        )

        fila = self._fila_del_list(orden.pk)

        self.assertEqual(fila["cantidad_cubierta"], 9)
        self.assertFalse(fila["cobertura_completa"])

    def test_pedido_sin_piezas_contratadas_no_se_declara_completo(self):
        """Sin nada que cubrir, ``cobertura_completa`` es False (no True vacío)."""
        pedido = Pedido.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente,
            moneda=self.moneda, persona_pagos="Pagos",
            correo_facturas="pagos@acme.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        orden = OrdenesReflejante.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pedido=pedido,
            folio_reflejante="OR-VACIA",
        )

        fila = self._fila_del_list(orden.pk)

        self.assertEqual(fila["cantidad_contratada"], 0)
        self.assertEqual(fila["cantidad_cubierta"], 0)
        self.assertFalse(fila["cobertura_completa"])

    # --- detalle -------------------------------------------------------------

    def test_retrieve_expone_parcialidad_por_linea(self):
        """La OR programa 4 de CH; la línea contrató 10, así que quedan 6."""
        resp = self._post([(self.pdt_ch, 4)])
        self.assertEqual(resp.status_code, 201, resp.data)

        detalle = self._detalle(resp.data["id"])

        self.assertEqual(len(detalle["detalles"]), 1)
        linea = detalle["detalles"][0]
        self.assertEqual(linea["cantidad"], 4.0)
        self.assertEqual(linea["cantidad_pedido"], 10.0)
        self.assertEqual(linea["cantidad_asignada"], 4.0)
        self.assertEqual(linea["cantidad_pendiente"], 6.0)

    def test_retrieve_tambien_trae_la_cobertura(self):
        """El detalle hereda del serializer de listado: puede enunciar
        "cubre 4 de 16" sin leer además la fila del listado."""
        resp = self._post([(self.pdt_ch, 4)])

        detalle = self._detalle(resp.data["id"])

        self.assertEqual(detalle["cantidad_cubierta"], 4)
        self.assertEqual(detalle["cantidad_contratada"], 16)
        self.assertFalse(detalle["cobertura_completa"])

    def test_retrieve_expone_las_ordenes_hermanas(self):
        primera = self._post([(self.pdt_ch, self.CANTIDAD_CH)])
        segunda = self._post([(self.pdt_m, self.CANTIDAD_M)])

        detalle = self._detalle(primera.data["id"])

        hermanas = detalle["otras_ordenes_del_pedido"]
        self.assertEqual([h["id"] for h in hermanas], [segunda.data["id"]])
        self.assertIn("folio_reflejante", hermanas[0])
        self.assertIn("fecha_inicio", hermanas[0])
        # #1136: con su estatus.
        self.assertEqual(hermanas[0]["estatus"], 1)
        self.assertEqual(hermanas[0]["estatus_display"], "Pendiente")
        # No se incluye a sí misma.
        self.assertNotIn(primera.data["id"], [h["id"] for h in hermanas])

    def test_hermana_cancelada_no_aparece(self):
        """#1136: una OR cancelada (sin borrar) ya no se lista como hermana."""
        primera = self._post([(self.pdt_ch, self.CANTIDAD_CH)])
        segunda = self._post([(self.pdt_m, self.CANTIDAD_M)])
        OrdenesReflejante.objects.filter(pk=segunda.data["id"]).update(estatus_reflejante=7)
        self.assertEqual(self._detalle(primera.data["id"])["otras_ordenes_del_pedido"], [])

    def test_retrieve_sin_hermanas_devuelve_lista_vacia(self):
        resp = self._post([(self.pdt_ch, 4)])

        detalle = self._detalle(resp.data["id"])

        self.assertEqual(detalle["otras_ordenes_del_pedido"], [])
        self.assertFalse(detalle["reparto_por_talla_aproximado"])

    def test_retrieve_marca_reparto_aproximado_con_renglones_sin_talla(self):
        """Y el renglón sin talla NO sale con los tres campos en ``null``: cae
        al total del ``pedido_detalle`` (respaldo ``partialidad_por_detalle``)."""
        orden = OrdenesReflejante.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pedido=self.pedido,
            folio_reflejante="OR-SIN-TALLA",
        )
        OrdenReflejanteDetalle.objects.create(
            orden_r=orden, pedido_detalle=self.detalle, producto=self.producto,
            cantidad=4, talla=None,
        )

        detalle = self._detalle(orden.pk)

        self.assertTrue(detalle["reparto_por_talla_aproximado"])
        linea = detalle["detalles"][0]
        self.assertIsNotNone(linea["cantidad_pedido"])
        self.assertEqual(linea["cantidad_pedido"], 16.0)
        self.assertEqual(linea["cantidad_asignada"], 4.0)
        self.assertEqual(linea["cantidad_pendiente"], 12.0)

    def test_retrieve_no_crece_con_el_numero_de_renglones(self):
        """El detalle cuesta lo mismo con 1 renglón que con 2: delta 0.

        El contexto de parcialidad siempre se resolvió UNA vez para todos los
        renglones (3 queries constantes), así que el delta medía únicamente el
        crecimiento del serializer. Ese crecimiento era 1 query por renglón:
        ``OrdenReflejanteDetalleSerializer`` re-leía ``PedidoDetalleTalla`` por
        fila para resolver ``reflejante_config``, y su
        ``_pdt_reflejante_cache`` nunca acertaba porque la clave
        ``(pedido_detalle_id, talla_id)`` es única por renglón.

        Ahora ``OrdenReflejanteViewSet.retrieve`` resuelve el config de todo el
        pedido en UNA query y lo pasa por ``context["pdt_reflejante_config_map"]``, de modo
        que el endpoint quedó PLANO. Este test fija esa propiedad —más fuerte
        que la anterior—: ni la parcialidad ni el renglón añaden nada por fila.
        """
        def _queries(orden_id):
            client = self._client()
            with CaptureQueriesContext(connection) as ctx:
                client.get(f"/api/v1/produccion/orden-reflejante/{orden_id}/")
            return len(ctx)

        una_linea = self._post([(self.pdt_ch, 4)])
        dos_lineas = self._post([(self.pdt_ch, 6), (self.pdt_m, 6)])

        delta = _queries(dos_lineas.data["id"]) - _queries(una_linea.data["id"])

        self.assertEqual(delta, 0)


#: Formas REALES de los tres ``*_config`` de ``PedidoDetalleTalla``, tomadas de
#: la base de producción (no inventadas). El resto de los fixtures de este
#: archivo crea las tallas SIN config, así que ``cfg`` siempre quedaba en ``{}``
#: y ninguna prueba tocaba nunca el camino del arreglo: por eso el 500 del GET
#: de onboarding de reflejante sobrevivió a toda la suite.
#:
#: - ``bordado_config``     -> objeto (92/92 filas reales).
#: - ``corte_manga_config`` -> objeto (36/36 filas reales).
#: - ``reflejante_config``  -> ARREGLO (55/55 filas reales), y no siempre de un
#:   solo elemento: 6 filas traen 2 posiciones distintas.
BORDADO_CONFIG_REAL = {
    "notas": "",
    "ubicaciones": [{
        "dtf": False,
        "codigo": "A",
        "imagen": "https://example.invalid/cat.jpeg",
        "alto_cm": 0,
        "ancho_cm": 0,
        "pantones": None,
        "revelado": False,
        "sublimado": False,
        "color_hilo": "",
        "serigrafia": False,
        "nuevo_ponchado": False,
        "descripcion_posicion": None,
    }],
}
REFLEJANTE_CONFIG_REAL = [
    {"tipo": "costurable-plata-1", "opcion": "catalogo", "posicion": "ESPALDA"},
]
REFLEJANTE_CONFIG_REAL_MULTI = [
    {"tipo": "costurable-plata-1", "opcion": "catalogo", "posicion": "HOMBROS"},
    {"tipo": "costurable-plata-1", "opcion": "catalogo", "posicion": "FRENTE"},
]
CORTE_MANGA_CONFIG_REAL = {"tipo": "1"}

#: Configs MULTI copiados verbatim de P-00027-2026 (pedido real creado para
#: ejercitar justo este caso): la misma línea lleva 2 ubicaciones de bordado y
#: 3 elementos de reflejante que abarcan DOS materiales distintos
#: (``ignifuga-plata-1`` y ``costurable-plata-1``). Nótese que el primer
#: elemento de cada uno es el que alimenta los escalares del renglón, así que
#: todo lo demás es exactamente lo que se perdía.
def _ubicacion(codigo, imagen):
    return {
        "dtf": False,
        "codigo": codigo,
        "imagen": imagen,
        "alto_cm": 10,
        "ancho_cm": 10,
        "pantones": "",
        "revelado": False,
        "sublimado": False,
        "color_hilo": "",
        "serigrafia": False,
        "nuevo_ponchado": False,
        "descripcion_posicion": None,
    }


BORDADO_CONFIG_REAL_MULTI = {
    "notas": "",
    "ubicaciones": [
        _ubicacion("B", "https://example.invalid/cat-jpeg.jpeg"),
        _ubicacion("A", "https://example.invalid/Bordado-de-Cachorro-Infantil.jpg"),
    ],
}
REFLEJANTE_CONFIG_REAL_MULTI_3 = [
    {"tipo": "ignifuga-plata-1", "opcion": "catalogo", "posicion": "HOMBROS"},
    {"tipo": "ignifuga-plata-1", "opcion": "catalogo", "posicion": "BRAZOS"},
    {"tipo": "costurable-plata-1", "opcion": "catalogo", "posicion": "TIRANTES"},
]


class ConfiguracionCompletaEnDetalleTests(TestCase):
    """El renglón de la orden guarda el ``*_config`` ÍNTEGRO.

    Los escalares (``posicion_bordado``/``colores_hilo``/``puntadas`` y
    ``tipo_reflejante``/``posicion``/``metros``) se derivan del elemento ``[0]``
    y NO cambian: siguen siendo el atajo. Lo que cambia es que dejan de ser el
    único registro, porque una línea con varias ubicaciones/elementos perdía
    todo menos el primero (en reflejante, incluso un material distinto).

    La cardinalidad NO cambia: sigue habiendo UN renglón por
    (``pedido_detalle``, ``talla``) por más configs que traiga la línea.
    """

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.sucursal = Sucursal.objects.create(
            empresa=cls.empresa, codigo="MTY", nombre="Monterrey"
        )
        for tipo_documento, serie in SERIES:
            SerieFolio.objects.create(
                empresa=cls.empresa, sucursal=cls.sucursal,
                tipo_documento=tipo_documento, serie=serie,
            )
        cls.usuario = Usuario.objects.create(
            username="operador", email="operador@acme.test",
            empresa=cls.empresa, sucursal_default=cls.sucursal,
            is_admin_empresa=True,
        )
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente 1")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Chamarra")
        cls.talla_ch = Talla.objects.create(nombre="CH")

    def _client(self):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        return client

    def _pedido(self, flag, campo_config, valor):
        pedido = Pedido.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente,
            moneda=self.moneda, persona_pagos="Pagos",
            correo_facturas="pagos@acme.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        detalle = PedidoDetalle.objects.create(pedido=pedido, producto=self.producto)
        PedidoDetalleTalla.objects.create(
            pedido_detalle=detalle, talla=self.talla_ch, cantidad=5,
            **{flag: True, campo_config: valor},
        )
        _programar(pedido)
        return pedido

    def _crear(self, url, pedido):
        resp = self._client().post(url, {"pedido": pedido.pk}, format="json")
        self.assertIn(resp.status_code, (200, 201), resp.data)
        return resp.data["id"]

    # --- BORDADO -------------------------------------------------------------

    def test_ob_multi_ubicacion_guarda_todas_las_ubicaciones(self):
        pedido = self._pedido(
            "lleva_bordado", "bordado_config", BORDADO_CONFIG_REAL_MULTI
        )

        ob_id = self._crear(
            "/api/v1/produccion/orden-bordado/onboarding/", pedido
        )

        renglones = list(OrdenBordadoDetalle.objects.filter(ob_id=ob_id))
        # La cardinalidad no cambia: 2 ubicaciones siguen siendo UN renglón.
        self.assertEqual(len(renglones), 1)
        renglon = renglones[0]
        # El config completo, con LAS DOS ubicaciones.
        self.assertEqual(renglon.configuracion, BORDADO_CONFIG_REAL_MULTI)
        self.assertEqual(
            [u["codigo"] for u in renglon.configuracion["ubicaciones"]], ["B", "A"]
        )
        # Y los escalares siguen derivándose de ``ubicaciones[0]``.
        self.assertEqual(renglon.posicion_bordado, "B")

    def test_ob_una_ubicacion_no_cambia_de_comportamiento(self):
        """Guardia de regresión: la línea de siempre se comporta igual."""
        pedido = self._pedido(
            "lleva_bordado", "bordado_config", BORDADO_CONFIG_REAL
        )

        ob_id = self._crear(
            "/api/v1/produccion/orden-bordado/onboarding/", pedido
        )

        renglon = OrdenBordadoDetalle.objects.get(ob_id=ob_id)
        self.assertEqual(renglon.posicion_bordado, "A")
        self.assertEqual(renglon.configuracion, BORDADO_CONFIG_REAL)

    def test_ob_configuracion_distingue_config_ausente_de_presente(self):
        """``None`` sólo cuando el pedido NO trae config.

        Antes esta prueba sólo afirmaba ``assertIsNone(configuracion)``, que se
        cumple igual si el service nunca asigna el campo —un ``JSONField``
        nulable sin asignar también es ``None``—, así que pasaba con y sin el
        arreglo y no protegía nada. Ahora contrasta las dos ramas en la misma
        prueba: la de config ausente es la que da ``None``, y la de config
        presente TIENE que guardarlo.
        """
        pedido_sin = self._pedido("lleva_bordado", "bordado_config", None)
        pedido_con = self._pedido(
            "lleva_bordado", "bordado_config", BORDADO_CONFIG_REAL
        )

        ob_sin = self._crear(
            "/api/v1/produccion/orden-bordado/onboarding/", pedido_sin
        )
        ob_con = self._crear(
            "/api/v1/produccion/orden-bordado/onboarding/", pedido_con
        )

        renglon_sin = OrdenBordadoDetalle.objects.get(ob_id=ob_sin)
        renglon_con = OrdenBordadoDetalle.objects.get(ob_id=ob_con)
        self.assertIsNone(renglon_sin.configuracion)
        self.assertIsNone(renglon_sin.posicion_bordado)
        self.assertEqual(renglon_con.configuracion, BORDADO_CONFIG_REAL)
        self.assertNotEqual(renglon_sin.configuracion, renglon_con.configuracion)

    # --- REFLEJANTE ----------------------------------------------------------

    def test_or_multi_elemento_guarda_el_arreglo_completo(self):
        pedido = self._pedido(
            "lleva_reflejante", "reflejante_config", REFLEJANTE_CONFIG_REAL_MULTI_3
        )

        or_id = self._crear(
            "/api/v1/produccion/orden-reflejante/onboarding/", pedido
        )

        renglones = list(OrdenReflejanteDetalle.objects.filter(orden_r_id=or_id))
        self.assertEqual(len(renglones), 1)
        renglon = renglones[0]
        # Los TRES elementos, incluido el material distinto del tercero.
        self.assertEqual(renglon.configuracion, REFLEJANTE_CONFIG_REAL_MULTI_3)
        self.assertEqual(
            [(e["tipo"], e["posicion"]) for e in renglon.configuracion],
            [("ignifuga-plata-1", "HOMBROS"),
             ("ignifuga-plata-1", "BRAZOS"),
             ("costurable-plata-1", "TIRANTES")],
        )
        # Y los escalares siguen saliendo del elemento [0].
        self.assertEqual(renglon.tipo_reflejante, "ignifuga-plata-1")
        self.assertEqual(renglon.posicion, "HOMBROS")

    def test_or_un_elemento_no_cambia_de_comportamiento(self):
        pedido = self._pedido(
            "lleva_reflejante", "reflejante_config", REFLEJANTE_CONFIG_REAL
        )

        or_id = self._crear(
            "/api/v1/produccion/orden-reflejante/onboarding/", pedido
        )

        renglon = OrdenReflejanteDetalle.objects.get(orden_r_id=or_id)
        self.assertEqual(renglon.tipo_reflejante, "costurable-plata-1")
        self.assertEqual(renglon.posicion, "ESPALDA")
        self.assertEqual(renglon.configuracion, REFLEJANTE_CONFIG_REAL)

    def test_or_configuracion_distingue_config_ausente_de_presente(self):
        """Ver ``test_ob_configuracion_distingue_config_ausente_de_presente``:
        la versión anterior pasaba con y sin el arreglo."""
        pedido_sin = self._pedido("lleva_reflejante", "reflejante_config", None)
        pedido_con = self._pedido(
            "lleva_reflejante", "reflejante_config", REFLEJANTE_CONFIG_REAL
        )

        or_sin = self._crear(
            "/api/v1/produccion/orden-reflejante/onboarding/", pedido_sin
        )
        or_con = self._crear(
            "/api/v1/produccion/orden-reflejante/onboarding/", pedido_con
        )

        renglon_sin = OrdenReflejanteDetalle.objects.get(orden_r_id=or_sin)
        renglon_con = OrdenReflejanteDetalle.objects.get(orden_r_id=or_con)
        self.assertIsNone(renglon_sin.configuracion)
        self.assertIsNone(renglon_sin.tipo_reflejante)
        self.assertEqual(renglon_con.configuracion, REFLEJANTE_CONFIG_REAL)
        self.assertNotEqual(renglon_sin.configuracion, renglon_con.configuracion)

    # --- superficie API: detalle sí, listado no ------------------------------

    def test_retrieve_publica_configuracion_y_el_listado_no(self):
        pedido_ob = self._pedido(
            "lleva_bordado", "bordado_config", BORDADO_CONFIG_REAL_MULTI
        )
        ob_id = self._crear(
            "/api/v1/produccion/orden-bordado/onboarding/", pedido_ob
        )
        pedido_or = self._pedido(
            "lleva_reflejante", "reflejante_config", REFLEJANTE_CONFIG_REAL_MULTI_3
        )
        or_id = self._crear(
            "/api/v1/produccion/orden-reflejante/onboarding/", pedido_or
        )

        for url, oid, esperado in (
            ("/api/v1/produccion/orden-bordado/", ob_id, BORDADO_CONFIG_REAL_MULTI),
            ("/api/v1/produccion/orden-reflejante/", or_id,
             REFLEJANTE_CONFIG_REAL_MULTI_3),
        ):
            detalle = self._client().get(f"{url}{oid}/").json()
            renglon = detalle["detalles"][0]
            self.assertIn("configuracion", renglon, url)
            self.assertEqual(renglon["configuracion"], esperado, url)

            fila = next(
                f for f in self._client().get(url).json() if f["id"] == oid
            )
            self.assertNotIn("configuracion", fila["detalles"][0], url)


class ConfigComoDictTests(TestCase):
    """``config_como_dict``: el punto único de normalización de ``*_config``."""

    def test_dict_pasa_intacto(self):
        self.assertEqual(
            config_como_dict(BORDADO_CONFIG_REAL), BORDADO_CONFIG_REAL
        )

    def test_arreglo_de_reflejante_no_revienta(self):
        """El caso que rompía: un arreglo no tiene ``.get``."""
        self.assertEqual(config_como_dict(REFLEJANTE_CONFIG_REAL), {})
        self.assertEqual(config_como_dict(REFLEJANTE_CONFIG_REAL_MULTI), {})

    def test_none_y_escalares(self):
        for valor in (None, "", 0, "texto", 5, []):
            self.assertEqual(config_como_dict(valor), {})


class OnboardingGetConfigFormaRealTests(TestCase):
    """El GET de onboarding contra ``*_config`` POBLADO con su forma real.

    Los demás fixtures del archivo dejan el config en ``None``, así que el
    ``cfg.get(...)`` del payload nunca veía un arreglo. Estas pruebas fijan el
    contrato con datos de la misma forma que producción: sin el guardia de
    ``config_como_dict``, la de reflejante responde 500 (``AttributeError``:
    un arreglo no tiene ``.get``).
    """

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.sucursal = Sucursal.objects.create(
            empresa=cls.empresa, codigo="MTY", nombre="Monterrey"
        )
        for tipo_documento, serie in SERIES:
            SerieFolio.objects.create(
                empresa=cls.empresa, sucursal=cls.sucursal,
                tipo_documento=tipo_documento, serie=serie,
            )
        cls.usuario = Usuario.objects.create(
            username="operador", email="operador@acme.test",
            empresa=cls.empresa, sucursal_default=cls.sucursal,
            is_admin_empresa=True,
        )
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente 1")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera")
        cls.talla_ch = Talla.objects.create(nombre="CH")

    def _client(self):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        return client

    # Destino de ``programar`` correspondiente a cada flag de servicio, para
    # que el pedido del fixture aparezca en su onboarding (ver
    # ``_payload_pedidos_onboarding``: sólo ofrece pedidos ya programados).
    _DESTINO_POR_FLAG = {
        "lleva_bordado": "BORDADO",
        "lleva_reflejante": "REFLEJANTE",
        "lleva_corte_manga": "CORTE_MANGA",
    }

    def _pedido_con_config(self, flag, campo_config, valor):
        pedido = Pedido.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente,
            moneda=self.moneda, persona_pagos="Pagos",
            correo_facturas="pagos@acme.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        detalle = PedidoDetalle.objects.create(pedido=pedido, producto=self.producto)
        PedidoDetalleTalla.objects.create(
            sku_muestra="SKU-TEST",
            pedido_detalle=detalle, talla=self.talla_ch, cantidad=10,
            **{flag: True, campo_config: valor},
        )
        pedido.programacion_conf = {
            "programaciones": [{"destino": self._DESTINO_POR_FLAG[flag], "cantidad": 10}]
        }
        pedido.save(update_fields=["programacion_conf"])
        return pedido

    def _lineas(self, url, pedido):
        resp = self._client().get(url)
        self.assertEqual(resp.status_code, 200, getattr(resp, "data", resp))
        entrada = next(
            (p for p in resp.json()["pedidos"] if p["id"] == pedido.pk), None
        )
        self.assertIsNotNone(entrada)
        return entrada["detalles"]

    # --- reflejante: la forma de ARREGLO, que es la que rompía ---------------

    def test_onboarding_reflejante_con_config_arreglo_responde_200(self):
        pedido = self._pedido_con_config(
            "lleva_reflejante", "reflejante_config", REFLEJANTE_CONFIG_REAL
        )

        lineas = self._lineas(
            "/api/v1/produccion/orden-reflejante/onboarding/", pedido
        )

        self.assertEqual(len(lineas), 1)
        # El arreglo no se traduce a la forma de bordado: para reflejante no
        # existen ubicaciones, foto ni notas (ver ``config_como_dict``).
        self.assertEqual(lineas[0]["ubicaciones"], [])
        self.assertIsNone(lineas[0]["foto"])
        self.assertIsNone(lineas[0]["notas"])
        self.assertIsNone(lineas[0]["posicion_sugerida"])
        # Y lo que sí importa del renglón sigue saliendo bien.
        self.assertEqual(lineas[0]["cantidad_pedido"], 10.0)
        self.assertEqual(lineas[0]["cantidad_pendiente"], 10.0)

    def test_onboarding_reflejante_con_arreglo_de_varias_posiciones(self):
        """Hay filas reales con 2 posiciones; tampoco deben reventar."""
        pedido = self._pedido_con_config(
            "lleva_reflejante", "reflejante_config", REFLEJANTE_CONFIG_REAL_MULTI
        )

        lineas = self._lineas(
            "/api/v1/produccion/orden-reflejante/onboarding/", pedido
        )

        self.assertEqual(len(lineas), 1)
        self.assertEqual(lineas[0]["cantidad_pendiente"], 10.0)

    def test_retrieve_reflejante_con_config_arreglo_responde_200(self):
        """El retrieve ya estaba guardado; queda fijado con config poblado."""
        pedido = self._pedido_con_config(
            "lleva_reflejante", "reflejante_config", REFLEJANTE_CONFIG_REAL
        )
        detalle = PedidoDetalle.objects.get(pedido=pedido)
        orden = OrdenesReflejante.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pedido=pedido,
            folio_reflejante="OR-CFG-ARREGLO",
        )
        OrdenReflejanteDetalle.objects.create(
            orden_r=orden, pedido_detalle=detalle, producto=self.producto,
            cantidad=4, talla=self.talla_ch,
        )

        resp = self._client().get(
            f"/api/v1/produccion/orden-reflejante/{orden.pk}/"
        )

        self.assertEqual(resp.status_code, 200, getattr(resp, "data", resp))
        renglon = resp.json()["detalles"][0]
        # El arreglo CRUDO sí viaja íntegro, sin recortar elementos.
        self.assertEqual(renglon["reflejante_config"], REFLEJANTE_CONFIG_REAL)
        self.assertEqual(renglon["ubicaciones"], [])

    # --- bordado / corte de manga: la forma de OBJETO ------------------------

    def test_onboarding_bordado_con_config_objeto_responde_200(self):
        pedido = self._pedido_con_config(
            "lleva_bordado", "bordado_config", BORDADO_CONFIG_REAL
        )

        lineas = self._lineas(
            "/api/v1/produccion/orden-bordado/onboarding/", pedido
        )

        self.assertEqual(len(lineas), 1)
        # A diferencia de reflejante, aquí el objeto SÍ se lee: es la forma
        # contra la que se escribió el payload.
        self.assertEqual(len(lineas[0]["ubicaciones"]), 1)
        self.assertEqual(lineas[0]["ubicaciones"][0]["codigo"], "A")
        self.assertEqual(lineas[0]["posicion_sugerida"], "A")
        # ``foto`` queda en ``None`` aunque la ubicación traiga ``imagen``: el
        # payload busca ``foto``/``imagen``/``imagen_url``/``foto_url`` sólo en
        # el NIVEL SUPERIOR del config, y en los datos reales de bordado la
        # imagen vive dentro de ``ubicaciones[0]``. Se fija el comportamiento
        # observado, no el deseado — la imagen no se pierde (viaja entera en
        # ``ubicaciones``), pero el atajo ``foto`` nunca se llena. Gap
        # preexistente, reportado aparte; NO se corrige aquí para no mezclarlo
        # con el arreglo del 500.
        self.assertIsNone(lineas[0]["foto"])
        self.assertEqual(
            lineas[0]["ubicaciones"][0]["imagen"],
            BORDADO_CONFIG_REAL["ubicaciones"][0]["imagen"],
        )

    def test_onboarding_corte_manga_con_config_objeto_responde_200(self):
        pedido = self._pedido_con_config(
            "lleva_corte_manga", "corte_manga_config", CORTE_MANGA_CONFIG_REAL
        )

        lineas = self._lineas(
            "/api/v1/produccion/orden-corte-manga/onboarding/", pedido
        )

        self.assertEqual(len(lineas), 1)
        self.assertEqual(lineas[0]["ubicaciones"], [])
        self.assertEqual(lineas[0]["cantidad_pendiente"], 10.0)


#: ``bordado_config`` con la lista de ubicaciones VACÍA. Es la forma más común
#: en producción —45 de 96 filas— y hasta ahora no la tocaba ninguna prueba:
#: los fixtures cubrían 1 y 2 ubicaciones, nunca 0. Produce una combinación
#: propia: ``configuracion`` se guarda (el dict es truthy) mientras los tres
#: escalares quedan en su valor por defecto, porque ``primera_ubicacion`` es
#: ``{}``.
BORDADO_CONFIG_SIN_UBICACIONES = {"notas": "", "ubicaciones": []}

#: Configs con forma de ARREGLO para los campos que hoy son SIEMPRE objeto.
#: No existen en producción (``bordado_config`` 96/96 y ``corte_manga_config``
#: 36/36 son dicts); son el caso que ya reventó tres veces en reflejante y que
#: estas pruebas fijan como tolerado en los otros dos módulos.
BORDADO_CONFIG_FORMA_ARREGLO = [
    {"codigo": "A", "imagen": "https://example.invalid/x.jpg"},
]
CORTE_MANGA_CONFIG_FORMA_ARREGLO = [{"tipo": "1"}]


class BordadoSinUbicacionesTests(TestCase):
    """``bordado_config`` poblado pero con ``ubicaciones: []`` (45/96 filas).

    Es la forma más frecuente en producción y la que ningún fixture cubría.
    """

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.sucursal = Sucursal.objects.create(
            empresa=cls.empresa, codigo="MTY", nombre="Monterrey"
        )
        for tipo_documento, serie in SERIES:
            SerieFolio.objects.create(
                empresa=cls.empresa, sucursal=cls.sucursal,
                tipo_documento=tipo_documento, serie=serie,
            )
        cls.usuario = Usuario.objects.create(
            username="operador", email="operador@acme.test",
            empresa=cls.empresa, sucursal_default=cls.sucursal,
            is_admin_empresa=True,
        )
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente 1")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera")
        cls.talla_ch = Talla.objects.create(nombre="CH")

    def setUp(self):
        self.pedido = Pedido.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente,
            moneda=self.moneda, persona_pagos="Pagos",
            correo_facturas="pagos@acme.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        self.detalle = PedidoDetalle.objects.create(
            pedido=self.pedido, producto=self.producto
        )
        self.pdt = PedidoDetalleTalla.objects.create(
            sku_muestra="SKU-TEST",
            pedido_detalle=self.detalle, talla=self.talla_ch, cantidad=6,
            lleva_bordado=True, bordado_config=BORDADO_CONFIG_SIN_UBICACIONES,
        )
        # El onboarding de OB sólo ofrece pedidos ya programados hacia
        # BORDADO (ver ``_payload_pedidos_onboarding``).
        self.pedido.programacion_conf = {
            "programaciones": [{"destino": "BORDADO", "cantidad": 6}]
        }
        self.pedido.save(update_fields=["programacion_conf"])

    def _client(self):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        return client

    def _crear_ob(self):
        resp = self._client().post(
            "/api/v1/produccion/orden-bordado/onboarding/",
            {"pedido": self.pedido.pk}, format="json",
        )
        self.assertIn(resp.status_code, (200, 201), resp.data)
        return resp.data["id"]

    def test_alta_guarda_el_config_y_deja_los_escalares_en_default(self):
        ob_id = self._crear_ob()

        renglon = OrdenBordadoDetalle.objects.get(ob_id=ob_id)
        # El config SÍ se guarda aunque no traiga ubicaciones: es un dict no
        # vacío, y perderlo borraría las ``notas`` de la línea.
        self.assertEqual(renglon.configuracion, BORDADO_CONFIG_SIN_UBICACIONES)
        # Y los escalares caen a su default, porque no hay ``ubicaciones[0]``.
        self.assertIsNone(renglon.posicion_bordado)
        self.assertEqual(renglon.colores_hilo, 0)
        self.assertEqual(renglon.puntadas, 0)

    def test_retrieve_no_revienta_y_publica_ubicaciones_vacias(self):
        ob_id = self._crear_ob()

        resp = self._client().get(f"/api/v1/produccion/orden-bordado/{ob_id}/")

        self.assertEqual(resp.status_code, 200, getattr(resp, "data", resp))
        renglon = resp.json()["detalles"][0]
        self.assertEqual(renglon["ubicaciones"], [])
        self.assertIsNone(renglon["foto"])
        # ``notas`` viaja vacío en el config, y el extractor descarta lo falsy.
        self.assertIsNone(renglon["notas"])
        self.assertEqual(renglon["bordado_config"], BORDADO_CONFIG_SIN_UBICACIONES)

    def test_onboarding_ofrece_la_linea_sin_ubicaciones(self):
        data = self._client().get(
            "/api/v1/produccion/orden-bordado/onboarding/"
        ).json()

        pedido = next(p for p in data["pedidos"] if p["id"] == self.pedido.pk)
        self.assertEqual(len(pedido["detalles"]), 1)
        self.assertEqual(pedido["detalles"][0]["ubicaciones"], [])
        self.assertIsNone(pedido["detalles"][0]["posicion_sugerida"])
        self.assertEqual(pedido["detalles"][0]["cantidad_pendiente"], 6.0)


class ToleranciaFormaConfigTests(TestCase):
    """Un ``*_config`` con forma de ARREGLO no debe reventar en NINGÚN módulo.

    Estas son las pruebas que habrían atajado los tres 500 históricos de
    reflejante. Se ejercitan los tres sitios que quedaron sin guardia tras
    ``7567f0f``:

    1. ``OrdenBordadoService.save`` — ``.get()`` sobre el config crudo.
    2. ``OrdenBordadoDetalleSerializer`` — ídem en el retrieve.
    3. ``OrdenCorteMangaDetalleSerializer.get_corte_manga_config`` — aquí el
       fallo era ``dict(cfg)``, que lanza ``ValueError: dictionary update
       sequence element #0 has length 1; 2 is required`` en vez de
       ``AttributeError`` (verificado revirtiendo el guardia).

    Ninguno puede dispararse con los datos de hoy (``bordado_config`` 96/96 y
    ``corte_manga_config`` 36/36 son objetos): son pruebas de tolerancia de
    forma, no de un bug activo.
    """

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.sucursal = Sucursal.objects.create(
            empresa=cls.empresa, codigo="MTY", nombre="Monterrey"
        )
        for tipo_documento, serie in SERIES:
            SerieFolio.objects.create(
                empresa=cls.empresa, sucursal=cls.sucursal,
                tipo_documento=tipo_documento, serie=serie,
            )
        cls.usuario = Usuario.objects.create(
            username="operador", email="operador@acme.test",
            empresa=cls.empresa, sucursal_default=cls.sucursal,
            is_admin_empresa=True,
        )
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente 1")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera")
        cls.talla_ch = Talla.objects.create(nombre="CH")

    def _client(self):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        return client

    def _pedido(self, flag, campo_config, valor):
        pedido = Pedido.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente,
            moneda=self.moneda, persona_pagos="Pagos",
            correo_facturas="pagos@acme.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        detalle = PedidoDetalle.objects.create(pedido=pedido, producto=self.producto)
        pdt = PedidoDetalleTalla.objects.create(
            sku_muestra="SKU-TEST",
            pedido_detalle=detalle, talla=self.talla_ch, cantidad=5,
            **{flag: True, campo_config: valor},
        )
        _programar(pedido)
        return pedido, pdt

    # --- sitio 1: OrdenBordadoService.save -----------------------------------

    def test_alta_ob_con_config_arreglo_no_revienta(self):
        """Sin el guardia: ``AttributeError: 'list' object has no attribute 'get'``."""
        pedido, _ = self._pedido(
            "lleva_bordado", "bordado_config", BORDADO_CONFIG_FORMA_ARREGLO
        )

        resp = self._client().post(
            "/api/v1/produccion/orden-bordado/onboarding/",
            {"pedido": pedido.pk}, format="json",
        )

        self.assertIn(resp.status_code, (200, 201), resp.data)
        renglon = OrdenBordadoDetalle.objects.get(ob_id=resp.data["id"])
        # Los escalares no se pueden derivar de un arreglo: quedan en default.
        self.assertIsNone(renglon.posicion_bordado)
        # Pero la foto conserva el config ÍNTEGRO en vez de tirarlo.
        self.assertEqual(renglon.configuracion, BORDADO_CONFIG_FORMA_ARREGLO)

    # --- sitio 2: OrdenBordadoDetalleSerializer ------------------------------

    def test_retrieve_ob_con_config_arreglo_no_revienta(self):
        """El pedido se edita DESPUÉS de emitir la orden y cambia de forma.

        Sin el guardia, el retrieve responde 500 en ``get_ubicaciones``.
        """
        pedido, pdt = self._pedido(
            "lleva_bordado", "bordado_config", BORDADO_CONFIG_REAL
        )
        resp = self._client().post(
            "/api/v1/produccion/orden-bordado/onboarding/",
            {"pedido": pedido.pk}, format="json",
        )
        ob_id = resp.data["id"]
        PedidoDetalleTalla.objects.filter(pk=pdt.pk).update(
            bordado_config=BORDADO_CONFIG_FORMA_ARREGLO
        )

        detalle = self._client().get(f"/api/v1/produccion/orden-bordado/{ob_id}/")

        self.assertEqual(detalle.status_code, 200, getattr(detalle, "data", detalle))
        renglon = detalle.json()["detalles"][0]
        self.assertEqual(renglon["ubicaciones"], [])
        self.assertIsNone(renglon["foto"])
        self.assertIsNone(renglon["notas"])
        # El arreglo crudo sí se publica entero, sin recortarlo.
        self.assertEqual(renglon["bordado_config"], BORDADO_CONFIG_FORMA_ARREGLO)

    # --- sitio 3: OrdenCorteMangaDetalleSerializer ---------------------------

    def test_retrieve_ocm_con_config_arreglo_no_revienta(self):
        """La rama de mezcla hacía ``dict(arreglo)`` -> ``ValueError``.

        Se necesita ``OrdenCorteMangaDetalle.configuracion`` con valor para
        entrar a esa rama, que es justo lo que deja el alta desde este módulo.
        """
        pedido, pdt = self._pedido(
            "lleva_corte_manga", "corte_manga_config", CORTE_MANGA_CONFIG_REAL
        )
        resp = self._client().post(
            "/api/v1/produccion/orden-corte-manga/onboarding/",
            {"pedido": pedido.pk}, format="json",
        )
        ocm_id = resp.data["id"]
        self.assertTrue(
            OrdenCorteMangaDetalle.objects.get(ocm_id=ocm_id).configuracion,
            "el alta debe dejar `configuracion` poblado para ejercitar la mezcla",
        )
        PedidoDetalleTalla.objects.filter(pk=pdt.pk).update(
            corte_manga_config=CORTE_MANGA_CONFIG_FORMA_ARREGLO
        )

        detalle = self._client().get(
            f"/api/v1/produccion/orden-corte-manga/{ocm_id}/"
        )

        self.assertEqual(detalle.status_code, 200, getattr(detalle, "data", detalle))
        renglon = detalle.json()["detalles"][0]
        self.assertEqual(renglon["ubicaciones"], [])
        # La mezcla se queda con el campo propio del renglón, que sí es dict.
        self.assertEqual(renglon["corte_manga_config"], CORTE_MANGA_CONFIG_REAL)

    def test_retrieve_ocm_con_config_arreglo_y_sin_configuracion_propia(self):
        """La otra rama: sin ``obj.configuracion`` se devuelve el crudo.

        Ahí el arreglo llega intacto al cliente, y son los tres extractores los
        que deben tolerarlo (``get_ubicaciones``/``get_foto``/``get_notas``).
        """
        pedido, pdt = self._pedido(
            "lleva_corte_manga", "corte_manga_config", CORTE_MANGA_CONFIG_REAL
        )
        resp = self._client().post(
            "/api/v1/produccion/orden-corte-manga/onboarding/",
            {"pedido": pedido.pk}, format="json",
        )
        ocm_id = resp.data["id"]
        OrdenCorteMangaDetalle.objects.filter(ocm_id=ocm_id).update(configuracion=None)
        PedidoDetalleTalla.objects.filter(pk=pdt.pk).update(
            corte_manga_config=CORTE_MANGA_CONFIG_FORMA_ARREGLO
        )

        detalle = self._client().get(
            f"/api/v1/produccion/orden-corte-manga/{ocm_id}/"
        )

        self.assertEqual(detalle.status_code, 200, getattr(detalle, "data", detalle))
        renglon = detalle.json()["detalles"][0]
        self.assertEqual(renglon["ubicaciones"], [])
        self.assertEqual(
            renglon["corte_manga_config"], CORTE_MANGA_CONFIG_FORMA_ARREGLO
        )


#: Claves EXACTAS que emite hoy cada línea del GET de onboarding. Bordado y
#: corte de manga las tienen congeladas: ``_payload_pedidos_onboarding`` es
#: compartido por los tres módulos, así que un cambio pensado para reflejante
#: puede alterarles la respuesta sin que nadie se entere. Reflejante suma
#: ``reflejante_config`` —y sólo él— porque su config es un ARREGLO y los cuatro
#: campos derivados del objeto le salen vacíos.
CLAVES_LINEA_ONBOARDING_BASE = {
    "pedido_detalle_talla_id",
    "pedido_detalle_id",
    "producto_id",
    "producto_nombre",
    "talla_id",
    "talla_nombre",
    "color_id",
    "color_nombre",
    "cantidad_pedido",
    "cantidad_asignada",
    "cantidad_pendiente",
    "posicion_sugerida",
    "ubicaciones",
    "foto",
    "notas",
    "tipos_servicio",
    "tipos_servicio_display",
}

# Los códigos Proscai del producto y de la variante por separado (#1684), en las líneas
# que publican ``sku``/``sku_proscai`` (OB, OR y OCM).
CLAVES_CODIGOS_PROSCAI = {"producto_cod_proscai", "variante_cod_proscai"}


class OnboardingReflejanteConfigCrudoTests(TestCase):
    """El GET de onboarding de OR publica el ``reflejante_config`` ÍNTEGRO.

    Sin esto el endpoint respondía 200 pero sin un solo dato de reflejante: el
    config es un ARREGLO, ``config_como_dict`` lo vuelve ``{}`` y los cuatro
    campos derivados (``posicion_sugerida``/``ubicaciones``/``foto``/``notas``)
    salían vacíos, así que el Paso 2 del alta no tenía nada que pintar.

    La clave y la forma son las MISMAS que ya publica el retrieve
    (``OrdenReflejanteDetalleSerializer.get_reflejante_config``): mismo nombre,
    mismo ``or None``, mismos elementos verbatim.
    """

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.sucursal = Sucursal.objects.create(
            empresa=cls.empresa, codigo="MTY", nombre="Monterrey"
        )
        for tipo_documento, serie in SERIES:
            SerieFolio.objects.create(
                empresa=cls.empresa, sucursal=cls.sucursal,
                tipo_documento=tipo_documento, serie=serie,
            )
        cls.usuario = Usuario.objects.create(
            username="operador", email="operador@acme.test",
            empresa=cls.empresa, sucursal_default=cls.sucursal,
            is_admin_empresa=True,
        )
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente 1")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Chamarra")
        cls.talla_ch = Talla.objects.create(nombre="CH")

    def _client(self):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        return client

    _DESTINO_POR_FLAG = {
        "lleva_bordado": "BORDADO",
        "lleva_reflejante": "REFLEJANTE",
        "lleva_corte_manga": "CORTE_MANGA",
    }

    def _pedido(self, flag, campo_config, valor):
        pedido = Pedido.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente,
            moneda=self.moneda, persona_pagos="Pagos",
            correo_facturas="pagos@acme.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        detalle = PedidoDetalle.objects.create(pedido=pedido, producto=self.producto)
        PedidoDetalleTalla.objects.create(
            sku_muestra="SKU-TEST",
            pedido_detalle=detalle, talla=self.talla_ch, cantidad=5,
            **{flag: True, campo_config: valor},
        )
        # El onboarding sólo ofrece pedidos ya programados hacia ese destino
        # (ver ``_payload_pedidos_onboarding``).
        pedido.programacion_conf = {
            "programaciones": [{"destino": self._DESTINO_POR_FLAG[flag], "cantidad": 5}]
        }
        pedido.save(update_fields=["programacion_conf"])
        return pedido

    def _lineas(self, url, pedido):
        resp = self._client().get(url)
        self.assertEqual(resp.status_code, 200, getattr(resp, "data", resp))
        entrada = next(
            (p for p in resp.json()["pedidos"] if p["id"] == pedido.pk), None
        )
        self.assertIsNotNone(entrada)
        return entrada["detalles"]

    # --- reflejante: el config crudo debe viajar -----------------------------

    def test_or_onboarding_publica_los_tres_elementos(self):
        """La forma real de P-00027-2026: 3 elementos, DOS materiales."""
        pedido = self._pedido(
            "lleva_reflejante", "reflejante_config", REFLEJANTE_CONFIG_REAL_MULTI_3
        )

        lineas = self._lineas(
            "/api/v1/produccion/orden-reflejante/onboarding/", pedido
        )

        self.assertEqual(len(lineas), 1)
        self.assertIn("reflejante_config", lineas[0])
        # Verbatim: los tres elementos, en orden, con sus tres claves.
        self.assertEqual(
            lineas[0]["reflejante_config"], REFLEJANTE_CONFIG_REAL_MULTI_3
        )
        self.assertEqual(
            [(e["tipo"], e["posicion"]) for e in lineas[0]["reflejante_config"]],
            [("ignifuga-plata-1", "HOMBROS"),
             ("ignifuga-plata-1", "BRAZOS"),
             ("costurable-plata-1", "TIRANTES")],
        )
        # Los cuatro derivados siguen vacíos: el arreglo NO se traduce a la
        # forma de bordado (ver ``config_como_dict``).
        self.assertEqual(lineas[0]["ubicaciones"], [])
        self.assertIsNone(lineas[0]["posicion_sugerida"])

    def test_or_onboarding_con_un_solo_elemento(self):
        """Guardia de regresión: el caso mayoritario (49 de 59 filas)."""
        pedido = self._pedido(
            "lleva_reflejante", "reflejante_config", REFLEJANTE_CONFIG_REAL
        )

        lineas = self._lineas(
            "/api/v1/produccion/orden-reflejante/onboarding/", pedido
        )

        self.assertEqual(lineas[0]["reflejante_config"], REFLEJANTE_CONFIG_REAL)

    def test_or_onboarding_con_config_nulo_o_vacio(self):
        """Sin config no revienta y la clave viaja en ``None``.

        Mismo valor vacío que el retrieve, que hace ``cfg or None``.
        """
        for valor in (None, []):
            with self.subTest(valor=valor):
                pedido = self._pedido(
                    "lleva_reflejante", "reflejante_config", valor
                )

                lineas = self._lineas(
                    "/api/v1/produccion/orden-reflejante/onboarding/", pedido
                )

                self.assertIn("reflejante_config", lineas[0])
                self.assertIsNone(lineas[0]["reflejante_config"])

    def test_or_onboarding_con_config_dict_no_revienta(self):
        """Forma inesperada (objeto en vez de arreglo): no debe romper.

        No existe en datos reales —59/59 son listas— pero el helper es
        compartido y no debe asumir la forma.
        """
        pedido = self._pedido(
            "lleva_reflejante", "reflejante_config", {"tipo": "x", "posicion": "FRENTE"}
        )

        lineas = self._lineas(
            "/api/v1/produccion/orden-reflejante/onboarding/", pedido
        )

        self.assertEqual(
            lineas[0]["reflejante_config"], {"tipo": "x", "posicion": "FRENTE"}
        )
        # Siendo dict, los derivados SÍ se pueden leer.
        self.assertEqual(lineas[0]["posicion_sugerida"], "FRENTE")

    # --- OB y OCM: la respuesta NO cambia ------------------------------------

    def test_ob_onboarding_no_gana_la_clave_del_config(self):
        """Bordado publica su config vía ``ubicaciones``; su shape no cambia."""
        pedido = self._pedido(
            "lleva_bordado", "bordado_config", BORDADO_CONFIG_REAL
        )

        lineas = self._lineas(
            "/api/v1/produccion/orden-bordado/onboarding/", pedido
        )

        # Bordado suma sku/sku_proscai/existencias sobre la base (y los dos códigos
        # Proscai por separado, #1684).
        self.assertEqual(
            set(lineas[0].keys()),
            CLAVES_LINEA_ONBOARDING_BASE | {"sku", "sku_proscai", "existencias"} | CLAVES_CODIGOS_PROSCAI,
        )
        self.assertNotIn("bordado_config", lineas[0])
        # Y lo que ya publicaba sigue igual.
        self.assertEqual(len(lineas[0]["ubicaciones"]), 1)
        self.assertEqual(lineas[0]["posicion_sugerida"], "A")

    def test_ocm_onboarding_no_gana_la_clave_del_config(self):
        pedido = self._pedido(
            "lleva_corte_manga", "corte_manga_config", CORTE_MANGA_CONFIG_REAL
        )

        lineas = self._lineas(
            "/api/v1/produccion/orden-corte-manga/onboarding/", pedido
        )

        # Corte de manga suma sku/sku_proscai/producto_nombre_externo (EC-964), sin existencias.
        self.assertEqual(
            set(lineas[0].keys()),
            CLAVES_LINEA_ONBOARDING_BASE | {"sku", "sku_proscai", "producto_nombre_externo"} | CLAVES_CODIGOS_PROSCAI,
        )
        self.assertNotIn("corte_manga_config", lineas[0])

    def test_or_onboarding_solo_suma_una_clave_sobre_la_base(self):
        """El shape de OR es el de siempre MÁS ``reflejante_config`` (y, desde
        EC-964, ``sku``/``sku_proscai``/``producto_nombre_externo``).

        Fija que la clave nueva es aditiva: no se quitó ni renombró ninguna de
        las 15 que ya emitía el helper.
        """
        pedido = self._pedido(
            "lleva_reflejante", "reflejante_config", REFLEJANTE_CONFIG_REAL
        )

        lineas = self._lineas(
            "/api/v1/produccion/orden-reflejante/onboarding/", pedido
        )

        self.assertEqual(
            set(lineas[0].keys()),
            CLAVES_LINEA_ONBOARDING_BASE
            | {"reflejante_config", "sku", "sku_proscai", "producto_nombre_externo"}  # EC-964
            | CLAVES_CODIGOS_PROSCAI,
        )


class ConsumoOPMovimientoVarianteTests(TestCase):
    """El movimiento formal del consumo de OP conserva la variante consumida.

    El plan consolida por producto componente y ``_discount_existencias`` toma
    existencias del producto o de cualquiera de sus variantes, pero el detalle
    del movimiento es UNO POR EXISTENCIA consumida: cada uno debe llevar la
    variante (o ninguna) de la existencia que realmente se descontó.
    """

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme-cv", razon_social="acme-cv SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="ACV", nombre="acme-cv")
        cls.almacen = Almacen.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, codigo="ALM", nombre="Almacen",
        )
        cls.ubicacion = Ubicacion.objects.create(almacen=cls.almacen, pasillo="1")
        cls.usuario = Usuario.objects.create(
            username="u@acme-cv.test", email="u@acme-cv.test", empresa=cls.empresa,
        )
        cls.op = OrdenProduccion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, folio_op="OP-CV-1",
        )
        color = Color.objects.create(nombre="Negro", codigo="NEG", codigo_hex="#000000")
        cls.componente = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Hilo")
        cls.variante = ProductoVariante.objects.create(
            producto=cls.componente, empresa=cls.empresa, color=color, sku="HIL-NEG", precio_base="1",
        )

    def test_detalle_guarda_la_variante_de_cada_existencia_consumida(self):
        ex_sin_var = Existencia.objects.create(
            producto=self.componente, almacen=self.almacen, cantidad=Decimal("5"),
        )
        ex_var = Existencia.objects.create(
            producto=self.componente, producto_variante=self.variante, almacen=self.almacen,
            ubicacion=self.ubicacion, cantidad=Decimal("3"),
        )
        consumos = OrdenProduccionService._discount_existencias(
            [{"producto": self.componente, "cantidad": Decimal("6")}], self.empresa, self.sucursal,
        )
        movimiento = OrdenProduccionService._registrar_movimiento_inventario(self.op, self.usuario, consumos)

        detalles = {
            d.ubicacion_origen_id: d
            for d in MovimientoInventarioDetalle.objects.filter(movimiento_inventario=movimiento)
        }
        self.assertEqual(len(detalles), 2)  # granularidad: uno por existencia
        sin_var = detalles[None]
        self.assertIsNone(sin_var.producto_variante_id)
        self.assertEqual(sin_var.cantidad, Decimal("5"))
        con_var = detalles[self.ubicacion.pk]
        self.assertEqual(con_var.producto_variante_id, self.variante.pk)
        self.assertEqual(con_var.cantidad, Decimal("1"))
        for d in detalles.values():
            self.assertEqual(d.producto_id, self.componente.pk)
            self.assertIsNone(d.ubicacion_destino_id)

        ex_sin_var.refresh_from_db()
        ex_var.refresh_from_db()
        self.assertEqual((ex_sin_var.cantidad, ex_var.cantidad), (Decimal("0"), Decimal("2")))

    # --- EC-821: ``detalle.almacen`` con el almacén de cada existencia -------------

    def _consumir(self, cantidad):
        consumos = OrdenProduccionService._discount_existencias(
            [{"producto": self.componente, "cantidad": Decimal(cantidad)}], self.empresa, self.sucursal,
        )
        movimiento = OrdenProduccionService._registrar_movimiento_inventario(self.op, self.usuario, consumos)
        return sorted(
            MovimientoInventarioDetalle.objects.filter(movimiento_inventario=movimiento)
            .values_list("almacen_id", "ubicacion_origen_id", "cantidad")
        , key=lambda f: (f[0] or 0, f[1] or 0))

    def test_llena_el_almacen_con_y_sin_ubicacion(self):
        Existencia.objects.create(producto=self.componente, almacen=self.almacen, cantidad=Decimal("5"))
        Existencia.objects.create(
            producto=self.componente, producto_variante=self.variante, almacen=self.almacen,
            ubicacion=self.ubicacion, cantidad=Decimal("3"),
        )
        self.assertEqual(
            self._consumir("6"),
            sorted([(self.almacen.pk, self.ubicacion.pk, Decimal("1")), (self.almacen.pk, None, Decimal("5"))],
                   key=lambda f: (f[0] or 0, f[1] or 0)),
        )

    def test_consumo_repartido_en_dos_almacenes_un_renglon_por_almacen(self):
        otro = Almacen.objects.create(empresa=self.empresa, sucursal=self.sucursal, codigo="ALM2", nombre="Otro")
        Existencia.objects.create(producto=self.componente, almacen=self.almacen, cantidad=Decimal("4"))
        Existencia.objects.create(producto=self.componente, almacen=otro, cantidad=Decimal("3"))
        self.assertEqual(
            self._consumir("6"),
            sorted([(self.almacen.pk, None, Decimal("4")), (otro.pk, None, Decimal("2"))]),
        )


class PedidoEspecialViewSetTests(TestCase):
    """``GET /pedidos-especiales/``: sólo pedidos con línea especial YA

    clasificados y con fecha de confirmación -- antes de eso mesa de control
    todavía no define un compromiso de entrega real sobre el que producción
    pueda planear el alta del SKU/variante.
    """

    URL = "/api/v1/produccion/pedidos-especiales/"

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme-pe", razon_social="acme-pe SA")
        cls.empresa_b = Empresa.objects.create(codigo="globex-pe", razon_social="globex-pe SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="Matriz")
        cls.sucursal_b = Sucursal.objects.create(empresa=cls.empresa_b, codigo="GDL", nombre="GDL")
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente 1")
        cls.cliente_b = Cliente.objects.create(empresa=cls.empresa_b, nombre="Cliente B")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera")
        cls.talla = Talla.objects.create(nombre="CH")
        cls.usuario = Usuario.objects.create(
            username="prod", email="prod@acme-pe.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )

    def _client(self):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        return client

    def _ids_listado(self):
        body = self._client().get(self.URL).json()
        filas = body.get("results", body) if isinstance(body, dict) else body
        return [p["id"] for p in filas]

    def _pedido_especial(self, empresa, sucursal, cliente, clasificacion=None, fecha_confirmacion=None):
        pedido = Pedido.objects.create(
            empresa=empresa, sucursal=sucursal, cliente=cliente, moneda=self.moneda,
            persona_pagos="Pagos", correo_facturas="pagos@acme.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
            clasificacion=clasificacion, fecha_confirmacion=fecha_confirmacion,
        )
        detalle = PedidoDetalle.objects.create(
            pedido=pedido, producto_nombre_externo="Muestra especial"
        )
        PedidoDetalleTalla.objects.create(
            pedido_detalle=detalle, talla=self.talla, cantidad=5, requiere_produccion=True,
        )
        return pedido

    def test_clasificado_y_confirmado_aparece(self):
        pedido = self._pedido_especial(
            self.empresa, self.sucursal, self.cliente,
            clasificacion="B", fecha_confirmacion=timezone.now(),
        )
        self.assertIn(pedido.pk, self._ids_listado())

    def test_sin_clasificacion_no_aparece(self):
        pedido = self._pedido_especial(
            self.empresa, self.sucursal, self.cliente,
            clasificacion=None, fecha_confirmacion=timezone.now(),
        )
        self.assertNotIn(pedido.pk, self._ids_listado())
        self.assertEqual(self._client().get(f"{self.URL}{pedido.pk}/").status_code, 404)

    def test_sin_fecha_confirmacion_no_aparece(self):
        pedido = self._pedido_especial(
            self.empresa, self.sucursal, self.cliente,
            clasificacion="B", fecha_confirmacion=None,
        )
        self.assertNotIn(pedido.pk, self._ids_listado())

    def test_pedido_sin_linea_especial_no_aparece_aunque_este_confirmado(self):
        pedido = Pedido.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente, moneda=self.moneda,
            persona_pagos="Pagos", correo_facturas="pagos@acme.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
            clasificacion="B", fecha_confirmacion=timezone.now(),
        )
        detalle = PedidoDetalle.objects.create(pedido=pedido, producto=self.producto)
        PedidoDetalleTalla.objects.create(pedido_detalle=detalle, talla=self.talla, cantidad=5)

        self.assertNotIn(pedido.pk, self._ids_listado())

    def test_otra_empresa_no_aparece(self):
        pedido_b = self._pedido_especial(
            self.empresa_b, self.sucursal_b, self.cliente_b,
            clasificacion="B", fecha_confirmacion=timezone.now(),
        )
        self.assertNotIn(pedido_b.pk, self._ids_listado())
        self.assertEqual(self._client().get(f"{self.URL}{pedido_b.pk}/").status_code, 404)

    # --- EC-873: ``activo`` expuesto y ``atrasado`` falso si está dado de baja o cancelado ---

    def _pedido_listado(self, horas_desde_creacion, activo=True):
        pedido = self._pedido_especial(
            self.empresa, self.sucursal, self.cliente,
            clasificacion="B", fecha_confirmacion=timezone.now(),
        )
        # ``created_at`` es auto_now_add: se mueve con ``update`` para simular antigüedad.
        Pedido.objects.filter(pk=pedido.pk).update(
            created_at=timezone.now() - timedelta(hours=horas_desde_creacion), activo=activo,
        )
        return pedido

    def _filas_por_id(self):
        body = self._client().get(self.URL).json()
        filas = body.get("results", body) if isinstance(body, dict) else body
        return {p["id"]: p for p in filas}

    def test_inactivo_vencido_aparece_con_activo_false_y_no_atrasado(self):
        pedido = self._pedido_listado(horas_desde_creacion=48, activo=False)
        fila = self._filas_por_id()[pedido.pk]
        self.assertIs(fila["activo"], False)
        self.assertIs(fila["atrasado"], False)

    def test_activo_vencido_sin_avance_esta_atrasado(self):
        pedido = self._pedido_listado(horas_desde_creacion=48)
        fila = self._filas_por_id()[pedido.pk]
        self.assertIs(fila["activo"], True)
        self.assertIs(fila["atrasado"], True)

    def test_activo_en_tiempo_no_esta_atrasado(self):
        pedido = self._pedido_listado(horas_desde_creacion=1)
        fila = self._filas_por_id()[pedido.pk]
        self.assertIs(fila["activo"], True)
        self.assertIs(fila["atrasado"], False)

    def test_exactamente_24_horas_ya_esta_atrasado(self):
        # El umbral es inclusivo (``horas >= HORAS_ALERTA_PEDIDO_ESPECIAL``).
        en_umbral = self._pedido_listado(horas_desde_creacion=24)
        antes = self._pedido_listado(horas_desde_creacion=23)
        filas = self._filas_por_id()
        self.assertIs(filas[en_umbral.pk]["atrasado"], True)
        self.assertIs(filas[antes.pk]["atrasado"], False)

    def test_activo_vencido_con_pre_orden_no_esta_atrasado(self):
        from produccion.models import PreOrdenProduccion

        pedido = self._pedido_listado(horas_desde_creacion=48)
        PreOrdenProduccion.objects.create(empresa=self.empresa, sucursal=self.sucursal, pedido=pedido)
        fila = self._filas_por_id()[pedido.pk]
        self.assertIs(fila["sin_avance"], False)
        self.assertIs(fila["atrasado"], False)

    def test_cancelado_pero_activo_no_esta_atrasado(self):
        pedido = self._pedido_listado(horas_desde_creacion=48)
        Pedido.objects.filter(pk=pedido.pk).update(estatus=Pedido.ESTATUS_CANCELADO)
        fila = self._filas_por_id()[pedido.pk]
        self.assertIs(fila["activo"], True)
        self.assertIs(fila["sin_avance"], True)
        self.assertIs(fila["atrasado"], False)

    def test_detalle_expone_activo(self):
        pedido = self._pedido_listado(horas_desde_creacion=48, activo=False)
        body = self._client().get(f"{self.URL}{pedido.pk}/").json()
        self.assertIs(body["activo"], False)

    #: Consultas del listado ya autenticado: una sola, todo va anotado (EC-873).
    CONSULTAS_LISTADO = 1

    def test_listado_no_crece_en_consultas_con_las_filas(self):
        """``activo``/``estatus`` van en el ``.only()``: leerlos no difiere un query por fila."""
        self._pedido_listado(horas_desde_creacion=48, activo=False)
        client = self._client()
        with self.assertNumQueries(self.CONSULTAS_LISTADO):
            client.get(self.URL)
        self._pedido_listado(horas_desde_creacion=48)
        self._pedido_listado(horas_desde_creacion=1, activo=False)
        with CaptureQueriesContext(connection) as tres:
            filas = self._filas_por_id()
        self.assertEqual(len(filas), 3)
        self.assertEqual(len(tres), self.CONSULTAS_LISTADO)


    # --- #1093: horas_en_produccion y OP que cuentan como avance ---

    def _op_ligada(self, pedido, principal=None, activo=True, folio="OP-PE-1"):
        """OP cuyo principal es ``principal`` (o el propio ``pedido``) con
        ``pedido`` ligado en ``OrdenProduccionPedido`` (como lo hace ``pedidos_ids``)."""
        op = OrdenProduccion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, folio_op=folio,
            pedido=principal or pedido, activo=activo,
        )
        OrdenProduccionPedido.objects.get_or_create(op=op, pedido=principal or pedido)
        OrdenProduccionPedido.objects.get_or_create(op=op, pedido=pedido)
        return op

    def test_horas_en_produccion_son_horas_completas_desde_la_creacion(self):
        # Se cuenta desde ``created_at`` (no desde la confirmación), truncado.
        pedido = self._pedido_listado(horas_desde_creacion=30)
        Pedido.objects.filter(pk=pedido.pk).update(
            created_at=timezone.now() - timedelta(hours=30, minutes=40),
        )
        self.assertEqual(self._filas_por_id()[pedido.pk]["horas_en_produccion"], 30)

    def test_op_activa_quita_sin_avance_y_atrasado(self):
        pedido = self._pedido_listado(horas_desde_creacion=48)
        op = self._op_ligada(pedido)
        fila = self._filas_por_id()[pedido.pk]
        self.assertIs(fila["sin_avance"], False)
        self.assertIs(fila["atrasado"], False)
        self.assertEqual([o["op_id"] for o in fila["ordenes_produccion"]], [op.pk])

    def test_op_que_lo_liga_como_secundario_tambien_cuenta(self):
        principal = self._pedido_listado(horas_desde_creacion=1)
        secundario = self._pedido_listado(horas_desde_creacion=48)
        self._op_ligada(secundario, principal=principal)
        fila = self._filas_por_id()[secundario.pk]
        self.assertIs(fila["sin_avance"], False)
        self.assertIs(fila["atrasado"], False)

    def test_op_dada_de_baja_no_cuenta_como_avance(self):
        pedido = self._pedido_listado(horas_desde_creacion=48)
        self._op_ligada(pedido, activo=False)
        fila = self._filas_por_id()[pedido.pk]
        self.assertEqual(fila["ordenes_produccion"], [])
        self.assertIs(fila["sin_avance"], True)
        self.assertIs(fila["atrasado"], True)

    def test_listado_con_op_y_pre_orden_sigue_en_una_consulta(self):
        from produccion.models import PreOrdenProduccion

        for i in range(3):
            pedido = self._pedido_listado(horas_desde_creacion=48)
            self._op_ligada(pedido, folio=f"OP-PE-Q{i}")
            PreOrdenProduccion.objects.create(empresa=self.empresa, sucursal=self.sucursal, pedido=pedido)
        client = self._client()
        with self.assertNumQueries(self.CONSULTAS_LISTADO):
            client.get(self.URL)


class PedidosEspecialesPorNombreExternoTests(TestCase):
    """``/produccion/pedidos-especiales/`` se deriva de ``producto_nombre_externo``.

    No del flag guardado ``requiere_produccion``: autorizar/aceptar-cambios/
    recomprar lo copian tal cual desde la cotizacion y se desincroniza, asi
    que una muestra con el flag en False desaparecia del endpoint.
    """

    URL = "/api/v1/produccion/pedidos-especiales/"

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.sucursal = Sucursal.objects.create(
            empresa=cls.empresa, codigo="MTY", nombre="Monterrey"
        )
        cls.usuario = Usuario.objects.create(
            username="produccion", email="produccion@acme.test",
            empresa=cls.empresa, sucursal_default=cls.sucursal,
        )
        # EC-1046: leer pedidos especiales exige el código de su ruta (crear OP).
        _conceder_permisos(cls.usuario, cls.empresa, ["C-PRODUCCION-OP"])
        cls.otra_empresa = Empresa.objects.create(codigo="otra", razon_social="OTRA SA")
        cls.otra_sucursal = Sucursal.objects.create(
            empresa=cls.otra_empresa, codigo="GDL", nombre="Guadalajara"
        )
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente 1")
        cls.otro_cliente = Cliente.objects.create(empresa=cls.otra_empresa, nombre="Cliente 2")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera")
        cls.talla_ch = Talla.objects.create(nombre="CH")
        cls.talla_m = Talla.objects.create(nombre="M")

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(user=self.usuario)

    def _pedido(self, empresa=None, sucursal=None, cliente=None):
        # clasificacion/fecha_confirmacion puestos por default: estos tests
        # ejercitan la derivación por ``producto_nombre_externo``, no el gate
        # de mesa de control (ver ``PedidoEspecialViewSetTests`` para ese otro
        # filtro) -- sin esto, ningún pedido de aquí aparecería nunca.
        return Pedido.objects.create(
            empresa=empresa or self.empresa, sucursal=sucursal or self.sucursal,
            cliente=cliente or self.cliente, moneda=self.moneda,
            persona_pagos="Pagos", correo_facturas="pagos@acme.test",
            telefono_pagos="8100000000", forma_pago="03", metodo_pago="PUE",
            uso_cfdi="G03", clasificacion="B", fecha_confirmacion=timezone.now(),
        )

    def _linea(self, pedido, nombre, requiere_produccion, tallas=None, producto=None):
        detalle = PedidoDetalle.objects.create(
            pedido=pedido, producto=producto, producto_nombre_externo=nombre
        )
        for talla in tallas or [self.talla_ch]:
            PedidoDetalleTalla.objects.create(
                pedido_detalle=detalle, talla=talla, cantidad=5,
                requiere_produccion=requiere_produccion,
            )
        return detalle

    def _ids_listado(self):
        resp = self.client.get(self.URL)
        self.assertEqual(resp.status_code, 200)
        return {p["id"] for p in resp.json()}

    def test_muestra_con_flag_desincronizado_aparece_con_sus_tallas(self):
        pedido = self._pedido()
        detalle = self._linea(
            pedido, "Muestra cliente", requiere_produccion=False,
            tallas=[self.talla_ch, self.talla_m],
        )

        self.assertIn(pedido.pk, self._ids_listado())

        resp = self.client.get(f"{self.URL}{pedido.pk}/")
        self.assertEqual(resp.status_code, 200)
        detalles = resp.json()["detalles"]
        self.assertEqual([d["id"] for d in detalles], [detalle.pk])
        self.assertEqual(detalles[0]["producto_nombre_externo"], "Muestra cliente")
        self.assertEqual([t["talla_nombre"] for t in detalles[0]["tallas"]], ["CH", "M"])

    def test_flag_en_true_sin_nombre_no_aparece(self):
        sin_nombre = self._pedido()
        self._linea(sin_nombre, None, requiere_produccion=True, producto=self.producto)
        vacio = self._pedido()
        self._linea(vacio, "", requiere_produccion=True, producto=self.producto)

        ids = self._ids_listado()

        self.assertNotIn(sin_nombre.pk, ids)
        self.assertNotIn(vacio.pk, ids)
        self.assertEqual(self.client.get(f"{self.URL}{vacio.pk}/").status_code, 404)

    def test_pedido_mixto_solo_expone_las_lineas_de_muestra(self):
        pedido = self._pedido()
        self._linea(pedido, None, requiere_produccion=False, producto=self.producto)
        self._linea(pedido, "", requiere_produccion=False, producto=self.producto)
        muestra = self._linea(pedido, "Muestra", requiere_produccion=False)

        resp = self.client.get(f"{self.URL}{pedido.pk}/")

        self.assertEqual(resp.status_code, 200)
        self.assertEqual([d["id"] for d in resp.json()["detalles"]], [muestra.pk])

    def test_muestra_de_otra_empresa_no_se_ve(self):
        ajeno = self._pedido(
            empresa=self.otra_empresa, sucursal=self.otra_sucursal, cliente=self.otro_cliente
        )
        self._linea(ajeno, "Muestra ajena", requiere_produccion=True)

        self.assertNotIn(ajeno.pk, self._ids_listado())
        self.assertEqual(self.client.get(f"{self.URL}{ajeno.pk}/").status_code, 404)


class OrdenProduccionPedidoOpcionalTests(TestCase):
    """``POST /orden-produccion/``: ``pedido`` es opcional, pero si viene debe

    ser un pedido de producción especial (muestra) ya clasificado y con fecha
    de confirmación — mismo criterio que filtra ``GET /pedidos-especiales/``,
    aquí como validación dura del lado servidor (el picker del frontend no es
    suficiente: sin esto, cualquier pedido_id se colaba).
    """

    URL = "/api/v1/produccion/orden-produccion/"

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme-op", razon_social="acme-op SA")
        cls.otra_empresa = Empresa.objects.create(codigo="otra-op", razon_social="otra-op SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="Matriz")
        cls.otra_sucursal = Sucursal.objects.create(
            empresa=cls.otra_empresa, codigo="GDL", nombre="GDL"
        )
        SerieFolio.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal,
            tipo_documento="ORDEN_PRODUCCION", serie="OP",
        )
        cls.usuario = Usuario.objects.create(
            username="op-user", email="op-user@acme-op.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente 1")
        cls.otro_cliente = Cliente.objects.create(empresa=cls.otra_empresa, nombre="Cliente 2")

        # Producto terminado + BOM + insumo con existencia suficiente, para
        # que la creación de la OP (sin pedido) llegue hasta el final.
        color = Color.objects.create(nombre="Negro", codigo="NEG", codigo_hex="#000000")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera")
        cls.variante = ProductoVariante.objects.create(
            producto=cls.producto, empresa=cls.empresa, color=color, sku="PLA-NEG", precio_base="100",
        )
        cls.unidad = UnidadMedida.objects.create(clave="PZA", nombre="Pieza")
        cls.componente = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Tela")
        cls.bom = ListaMaterialBom.objects.create(
            empresa=cls.empresa, producto_variante=cls.variante, activo=True,
        )
        BomDetalle.objects.create(
            bom=cls.bom, componente=cls.componente, cantidad=1, unidad=cls.unidad,
        )
        cls.almacen = Almacen.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, codigo="ALM1", nombre="Principal",
        )
        Existencia.objects.create(almacen=cls.almacen, producto=cls.componente, cantidad=100)

    def _client(self):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        return client

    def _body(self, pedido=None):
        body = {
            "empresa": self.empresa.pk,
            "sucursal": self.sucursal.pk,
            "orden_produccion_detalle": [
                {"producto_variante_id": self.variante.pk, "cantidad": "3.00", "unidad": self.unidad.pk}
            ],
        }
        if pedido is not None:
            body["pedido"] = pedido.pk
        return body

    def _pedido_muestra(self, empresa=None, sucursal=None, cliente=None, clasificacion="B", fecha_confirmacion="__default__"):
        if fecha_confirmacion == "__default__":
            fecha_confirmacion = timezone.now()
        pedido = Pedido.objects.create(
            empresa=empresa or self.empresa, sucursal=sucursal or self.sucursal,
            cliente=cliente or self.cliente, moneda=self.moneda,
            persona_pagos="Pagos", correo_facturas="pagos@acme.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
            clasificacion=clasificacion, fecha_confirmacion=fecha_confirmacion,
        )
        PedidoDetalle.objects.create(pedido=pedido, producto_nombre_externo="Muestra especial")
        return pedido

    def test_sin_pedido_sigue_funcionando(self):
        resp = _alta_op(self.usuario).post(self.URL, self._body(), format="json")
        self.assertEqual(resp.status_code, 201, resp.data)

    def _segunda_sucursal(self):
        suc = Sucursal.objects.create(empresa=self.empresa, codigo="SLP", nombre="Segunda")
        SerieFolio.objects.create(
            empresa=self.empresa, sucursal=suc, tipo_documento="ORDEN_PRODUCCION", serie="OP",
        )
        alm = Almacen.objects.create(empresa=self.empresa, sucursal=suc, codigo="ALM2", nombre="Segundo")
        Existencia.objects.create(almacen=alm, producto=self.componente, cantidad=100)
        return suc

    def test_la_sucursal_del_body_manda_sobre_la_default(self):
        """#509: antes se ignoraba en silencio y la OP caía en ``sucursal_default``."""
        suc = self._segunda_sucursal()
        body = self._body()
        body["sucursal"] = suc.pk
        resp = _alta_op(self.usuario).post(self.URL, body, format="json")
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(OrdenProduccion.objects.get(pk=resp.data["op_id"]).sucursal_id, suc.pk)

    def test_sucursal_de_otra_empresa_o_inexistente_responde_igual_400(self):
        for pk in (self.otra_sucursal.pk, 999999, "x"):
            body = self._body()
            body["sucursal"] = pk
            resp = _alta_op(self.usuario).post(self.URL, body, format="json")
            self.assertEqual(resp.status_code, 400, resp.data)
            self.assertEqual(str(resp.data["sucursal"]), "Sucursal no válida.")

    def test_usuario_no_admin_no_puede_crear_en_sucursal_fuera_de_su_alcance(self):
        suc = self._segunda_sucursal()
        limitado = Usuario.objects.create(
            username="op-lim", email="lim@acme-op.test", empresa=self.empresa,
            sucursal_default=self.sucursal,
        )
        _conceder_permisos(limitado, self.empresa, ["C-PRODUCCION-OP"])  # crear OP (EC-899)
        body = self._body()
        body["sucursal"] = suc.pk
        resp = _alta_op(limitado).post(self.URL, body, format="json")
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(str(resp.data["sucursal"]), "Sucursal no válida.")

    def test_pedido_de_produccion_especial_confirmado_permite_crear(self):
        pedido = self._pedido_muestra()
        resp = _alta_op(self.usuario).post(self.URL, self._body(pedido), format="json")
        self.assertEqual(resp.status_code, 201, resp.data)
        op = OrdenProduccion.objects.get(pk=resp.data["op_id"])
        self.assertEqual(op.pedido_id, pedido.pk)

    def test_pedido_sin_muestra_rechaza(self):
        pedido = Pedido.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente, moneda=self.moneda,
            persona_pagos="Pagos", correo_facturas="pagos@acme.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
            clasificacion="B", fecha_confirmacion=timezone.now(),
        )
        PedidoDetalle.objects.create(pedido=pedido, producto=self.producto)

        resp = _alta_op(self.usuario).post(self.URL, self._body(pedido), format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("pedido", resp.data)
        self.assertFalse(OrdenProduccion.objects.filter(pedido=pedido).exists())

    def test_pedido_sin_clasificar_rechaza(self):
        pedido = self._pedido_muestra(clasificacion=None, fecha_confirmacion=timezone.now())
        resp = _alta_op(self.usuario).post(self.URL, self._body(pedido), format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("pedido", resp.data)

    def test_pedido_sin_fecha_confirmacion_rechaza(self):
        pedido = self._pedido_muestra(clasificacion="B", fecha_confirmacion=None)
        resp = _alta_op(self.usuario).post(self.URL, self._body(pedido), format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("pedido", resp.data)

    def test_pedido_de_otra_empresa_rechaza(self):
        pedido = self._pedido_muestra(
            empresa=self.otra_empresa, sucursal=self.otra_sucursal, cliente=self.otro_cliente,
        )
        resp = _alta_op(self.usuario).post(self.URL, self._body(pedido), format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("pedido", resp.data)

    def test_pedido_ajeno_e_inexistente_responden_igual(self):
        pedido = self._pedido_muestra(
            empresa=self.otra_empresa, sucursal=self.otra_sucursal, cliente=self.otro_cliente,
        )
        ajeno = _alta_op(self.usuario).post(self.URL, self._body(pedido), format="json")
        body = self._body()
        body["pedido"] = pedido.pk + 999
        inexistente = _alta_op(self.usuario).post(self.URL, body, format="json")

        self.assertEqual(ajeno.status_code, 400)
        self.assertEqual(
            str(ajeno.data["pedido"][0]).replace(str(pedido.pk), "X"),
            str(inexistente.data["pedido"][0]).replace(str(pedido.pk + 999), "X"),
        )

    def _op_creada(self, pedido=None):
        resp = _alta_op(self.usuario).post(self.URL, self._body(pedido), format="json")
        self.assertEqual(resp.status_code, 201, resp.data)
        return OrdenProduccion.objects.get(pk=resp.data["op_id"])

    def test_patch_con_pedido_de_otra_empresa_rechaza(self):
        op = self._op_creada()
        pedido = self._pedido_muestra(
            empresa=self.otra_empresa, sucursal=self.otra_sucursal, cliente=self.otro_cliente,
        )
        resp = self._client().patch(f"{self.URL}{op.pk}/", {"pedido": pedido.pk}, format="json")

        self.assertEqual(resp.status_code, 400)
        self.assertIn("pedido", resp.data)
        op.refresh_from_db()
        self.assertIsNone(op.pedido_id)

    def test_patch_con_pedido_sin_muestra_rechaza(self):
        op = self._op_creada()
        pedido = self._pedido_muestra()
        PedidoDetalle.objects.filter(pedido=pedido).update(producto_nombre_externo="")

        resp = self._client().patch(f"{self.URL}{op.pk}/", {"pedido": pedido.pk}, format="json")

        self.assertEqual(resp.status_code, 400)
        op.refresh_from_db()
        self.assertIsNone(op.pedido_id)

    def test_patch_con_pedido_valido_lo_liga(self):
        op = self._op_creada()
        pedido = self._pedido_muestra()

        resp = self._client().patch(f"{self.URL}{op.pk}/", {"pedido": pedido.pk}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        op.refresh_from_db()
        self.assertEqual(op.pedido_id, pedido.pk)

    def test_patch_sin_cambiar_pedido_no_revalida_su_estado(self):
        pedido = self._pedido_muestra()
        op = self._op_creada(pedido)
        Pedido.objects.filter(pk=pedido.pk).update(clasificacion=None)

        resp = self._client().patch(
            f"{self.URL}{op.pk}/", {"pedido": pedido.pk, "prioridad": 2}, format="json"
        )

        self.assertEqual(resp.status_code, 200, resp.data)


#: Código de lectura de cada ``onboarding`` (#1133): lo pide sólo su GET; la POST pide
#: sólo el ``C-`` (EC-1097). Las pruebas lo conceden para poder leer el onboarding.
CODIGO_ONBOARDING = {
    "/api/v1/produccion/orden-bordado/onboarding/": "R-PRODUCCION-OB",
    "/api/v1/produccion/orden-reflejante/onboarding/": "R-PRODUCCION-OR",
    "/api/v1/produccion/orden-corte-manga/onboarding/": "R-PRODUCCION-CM",
}


class OnboardingPostScopeTenantTests(TestCase):
    """POST de onboarding de OB/OR/OCM: un pedido o una talla fuera del alcance
    del usuario se rechaza sin exponer datos del registro ajeno (#275)."""

    URLS = (
        "/api/v1/produccion/orden-bordado/onboarding/",
        "/api/v1/produccion/orden-reflejante/onboarding/",
        "/api/v1/produccion/orden-corte-manga/onboarding/",
    )
    #: Cantidad de las tallas ajenas: no debe aparecer en ninguna respuesta. Cerca
    #: del máximo de ``PositiveIntegerField`` para que ningún id (ni el 999999 del
    #: body) la contenga; con 37 la prueba fallaba al azar cuando un id era 137.
    CANTIDAD_AJENA = 2147483646

    @classmethod
    def setUpTestData(cls):
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.talla = Talla.objects.create(nombre="CH")
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="Monterrey")
        cls.sucursal_sin_acceso = Sucursal.objects.create(
            empresa=cls.empresa, codigo="CDMX", nombre="CDMX"
        )
        cls.empresa_b = Empresa.objects.create(codigo="globex", razon_social="GLOBEX SA")
        cls.sucursal_b = Sucursal.objects.create(empresa=cls.empresa_b, codigo="GDL", nombre="GDL")
        # #1133: un operador por sección, cada uno solo con los códigos de su
        # ``onboarding``: leerlo y crear órdenes en él (EC-899).
        cls.usuarios = {}
        for i, url in enumerate(cls.URLS):
            cls.usuarios[url] = Usuario.objects.create(
                username=f"operador-{i}", email=f"operador-{i}@acme.test",
                empresa=cls.empresa, sucursal_default=cls.sucursal,
            )
            lectura = CODIGO_ONBOARDING[url]
            _conceder_permisos(cls.usuarios[url], cls.empresa, [lectura, lectura.replace("R-", "C-", 1)])
        cls.pedido, cls.pdt = cls._pedido(cls.empresa, cls.sucursal, 10)
        cls.pedido_b, cls.pdt_b = cls._pedido(cls.empresa_b, cls.sucursal_b, cls.CANTIDAD_AJENA)
        cls.pedido_otra_sucursal, cls.pdt_otra_sucursal = cls._pedido(
            cls.empresa, cls.sucursal_sin_acceso, cls.CANTIDAD_AJENA
        )

    @classmethod
    def _pedido(cls, empresa, sucursal, cantidad):
        cliente = Cliente.objects.create(empresa=empresa, nombre=f"Cliente {empresa.codigo}")
        producto = Producto.objects.create(tipo=_tipo_producto(), empresa=empresa, nombre="Playera")
        pedido = Pedido.objects.create(
            empresa=empresa, sucursal=sucursal, cliente=cliente, moneda=cls.moneda,
            persona_pagos="Pagos", correo_facturas="pagos@acme.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        detalle = PedidoDetalle.objects.create(pedido=pedido, producto=producto)
        pdt = PedidoDetalleTalla.objects.create(
            pedido_detalle=detalle, talla=cls.talla, cantidad=cantidad,
            lleva_bordado=True, lleva_reflejante=True, lleva_corte_manga=True,
        )
        _programar(pedido)
        return pedido, pdt

    def _post(self, url, pedido_id, pdt_id):
        client = APIClient()
        client.force_authenticate(user=self.usuarios[url])
        return client.post(
            url,
            {"pedido": pedido_id, "detalles_override": [{"pedido_detalle_talla_id": pdt_id, "cantidad": 999999}]},
            format="json",
        )

    def test_pedido_de_otra_empresa_responde_como_inexistente(self):
        for url in self.URLS:
            with self.subTest(url=url):
                ajeno = self._post(url, self.pedido_b.pk, self.pdt_b.pk)
                inexistente = self._post(url, 999999, self.pdt_b.pk)

                self.assertEqual(ajeno.status_code, 400)
                self.assertNotIn("detalles_override", ajeno.data)
                self.assertEqual(
                    str(ajeno.data["pedido"][0]).replace(str(self.pedido_b.pk), "X"),
                    str(inexistente.data["pedido"][0]).replace("999999", "X"),
                )

    def test_talla_de_otro_pedido_responde_como_inexistente(self):
        for url in self.URLS:
            with self.subTest(url=url):
                ajena = self._post(url, self.pedido.pk, self.pdt_b.pk)
                inexistente = self._post(url, self.pedido.pk, 999999)

                self.assertEqual(ajena.status_code, 400)
                self.assertNotIn(str(self.CANTIDAD_AJENA), str(ajena.data))
                self.assertEqual(
                    str(ajena.data).replace(str(self.pdt_b.pk), "X"),
                    str(inexistente.data).replace("999999", "X"),
                )

    def test_pedido_de_sucursal_sin_acceso_no_expone_tallas(self):
        for url in self.URLS:
            with self.subTest(url=url):
                resp = self._post(url, self.pedido_otra_sucursal.pk, self.pdt_otra_sucursal.pk)

                self.assertEqual(resp.status_code, 400)
                self.assertIn("sucursal", str(resp.data["pedido"]))
                self.assertNotIn(str(self.CANTIDAD_AJENA), str(resp.data))


class _OrdenTrabajoMuestraTests:
    """#516/#518 (OB) y EC-964 (OR/OCM): GET y POST de onboarding aplican el mismo
    criterio sobre las líneas de muestra (``producto`` null). Sin SKU no se ofrecen
    ni se aceptan; con SKU se ofrecen y generan la orden con ``producto`` nulo.

    Mixin (no hereda ``TestCase``): cada subclase declara ``URL`` (onboarding),
    ``DETALLE_URL``, ``MODELO``, ``TIPO_DOCUMENTO`` y ``BORDADO``: el GET de Bordado
    publica ``existencias`` y no ``producto_nombre_externo``; OR y OCM al revés
    (su contrato previo no cambia, solo se le agregan campos).
    """

    URL = DETALLE_URL = MODELO = TIPO_DOCUMENTO = None
    BORDADO = False

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="Monterrey")
        for tipo_documento, serie in SERIES:
            SerieFolio.objects.create(
                empresa=cls.empresa, sucursal=cls.sucursal,
                tipo_documento=tipo_documento, serie=serie,
            )
        cls.usuario = Usuario.objects.create(
            username="operador", email="operador@acme.test",
            empresa=cls.empresa, sucursal_default=cls.sucursal,
        )
        # Leer la sección y crear órdenes en ella (EC-899).
        lectura = CODIGO_ONBOARDING[cls.URL]
        _conceder_permisos(cls.usuario, cls.empresa, (lectura, lectura.replace("R-", "C-", 1)))
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.talla = Talla.objects.create(nombre="CH")
        cls.pedido, cls.pdt = cls._pedido_con_muestra(cls.empresa, cls.sucursal)

    @classmethod
    def _pedido_con_muestra(cls, empresa, sucursal, sku_muestra=None):
        pedido = Pedido.objects.create(
            empresa=empresa, sucursal=sucursal,
            cliente=Cliente.objects.create(empresa=empresa, nombre="Cliente 1"), moneda=cls.moneda,
            persona_pagos="Pagos", correo_facturas="pagos@acme.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        detalle = PedidoDetalle.objects.create(
            pedido=pedido, producto=None, producto_nombre_externo="ZXCZX"
        )
        pdt = PedidoDetalleTalla.objects.create(
            pedido_detalle=detalle, talla=cls.talla, cantidad=5, sku_muestra=sku_muestra,
            lleva_bordado=True, lleva_reflejante=True, lleva_corte_manga=True,
        )
        # Mesa de control programa las 5 piezas: el tope del alta lo exige.
        pedido.programacion_conf = {"programaciones": [{"destino": d, "cantidad": 5} for d in DESTINOS]}
        pedido.save(update_fields=["programacion_conf"])
        return pedido, pdt

    def _client(self):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        return client

    def _linea_en_get(self, pedido=None):
        pedido = pedido or self.pedido
        data = self._client().get(self.URL).json()
        encontrado = next((p for p in data["pedidos"] if p["id"] == pedido.pk), None)
        return None if encontrado is None else {l["talla_id"]: l for l in encontrado["detalles"]}

    def test_muestra_sin_sku_no_se_ofrece_ni_se_acepta(self):
        serie = SerieFolio.objects.get(empresa=self.empresa, tipo_documento=self.TIPO_DOCUMENTO)
        self.assertIsNone(self._linea_en_get())

        resp = self._client().post(self.URL, {"pedido": self.pedido.pk}, format="json")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertFalse(self.MODELO.objects.filter(pedido=self.pedido).exists())
        serie.refresh_from_db()
        self.assertEqual(serie.folio_actual, 0)

    def test_muestra_con_sku_se_ofrece_con_sku(self):
        PedidoDetalleTalla.objects.filter(pk=self.pdt.pk).update(sku_muestra="MUE-001")

        linea = self._linea_en_get()[self.pdt.talla_id]

        self.assertEqual(linea["pedido_detalle_talla_id"], self.pdt.pk)
        self.assertIsNone(linea["producto_id"])
        self.assertEqual(linea["sku"], "MUE-001")
        self.assertIsNone(linea["sku_proscai"])
        if self.BORDADO:
            self.assertIsNone(linea["existencias"])
            self.assertNotIn("producto_nombre_externo", linea)
        else:
            self.assertEqual(linea["producto_nombre_externo"], "ZXCZX")
            self.assertNotIn("existencias", linea)

    def _linea_proscai(self, talla, variante=None, producto=None):
        """Línea de catálogo de ``producto`` (con ``variante`` o sin ella) en el pedido
        del fixture, con los tres flags y una talla propia."""
        detalle = PedidoDetalle.objects.create(pedido=self.pedido, producto=producto)
        return PedidoDetalleTalla.objects.create(
            pedido_detalle=detalle, talla=talla, cantidad=1, variante=variante,
            lleva_bordado=True, lleva_reflejante=True, lleva_corte_manga=True,
        )

    def _lineas_por_pdt(self):
        data = self._client().get(self.URL).json()
        pedido = next(p for p in data["pedidos"] if p["id"] == self.pedido.pk)
        return {l["pedido_detalle_talla_id"]: l for l in pedido["detalles"]}

    def test_codigos_proscai_del_producto_y_de_la_variante(self):
        """#1684: con los dos códigos llenos y distintos, ``sku_proscai`` sigue siendo
        el del producto (EC-1054); ``producto_cod_proscai`` y ``variante_cod_proscai``
        los publican por separado. Sin variante, sólo el del producto; en muestras,
        ninguno."""
        producto = Producto.objects.create(
            tipo=_tipo_producto(), empresa=self.empresa, nombre="Bata", cod_proscai="B00066",
        )
        variante = ProductoVariante.objects.create(
            producto=producto, empresa=self.empresa, color=Color.objects.create(nombre="Arena"),
            talla=self.talla, sku="B00066ARE2XC", cod_proscai="B00066ARE2XC", precio_base=1,
        )
        con_variante = self._linea_proscai(self.talla, variante, producto)
        sin_variante = self._linea_proscai(Talla.objects.create(nombre="M"), producto=producto)
        PedidoDetalleTalla.objects.filter(pk=self.pdt.pk).update(sku_muestra="MUE-001")

        lineas = self._lineas_por_pdt()

        claves = ("sku", "sku_proscai", "producto_cod_proscai", "variante_cod_proscai")
        self.assertEqual(
            [lineas[con_variante.pk][c] for c in claves], ["B00066ARE2XC", "B00066", "B00066", "B00066ARE2XC"],
        )
        self.assertEqual([lineas[sin_variante.pk][c] for c in claves], [None, None, "B00066", None])
        self.assertEqual([lineas[self.pdt.pk][c] for c in claves], ["MUE-001", None, None, None])

    def test_codigos_proscai_vacios_son_null(self):
        """#1684: un código vacío sale ``null``, como ``sku_proscai``; sin el del
        producto, ``sku_proscai`` toma el de la variante (#517)."""
        producto = Producto.objects.create(tipo=_tipo_producto(), empresa=self.empresa, nombre="Bata")
        color = Color.objects.create(nombre="Arena")
        sin_codigos = ProductoVariante.objects.create(
            producto=producto, empresa=self.empresa, color=color, talla=self.talla, sku="BATA-ARE", precio_base=1,
        )
        oficial = ProductoVariante.objects.create(
            producto=producto, empresa=self.empresa, color=color, talla=Talla.objects.create(nombre="M"),
            sku="B00066AREM", cod_proscai="B00066AREM", precio_base=1,
        )
        pdt_sin_codigos = self._linea_proscai(self.talla, sin_codigos, producto)
        pdt_oficial = self._linea_proscai(oficial.talla, oficial, producto)

        lineas = self._lineas_por_pdt()

        claves = ("sku_proscai", "producto_cod_proscai", "variante_cod_proscai")
        self.assertEqual([lineas[pdt_sin_codigos.pk][c] for c in claves], [None, None, None])
        self.assertEqual([lineas[pdt_oficial.pk][c] for c in claves], ["B00066AREM", None, "B00066AREM"])

    def test_codigos_proscai_sin_consultas_por_linea(self):
        """#1684: los dos códigos salen de lo que el GET ya precarga (``variante__producto``
        y ``detalles__producto``): las consultas no crecen con las líneas con variante."""
        producto = Producto.objects.create(
            tipo=_tipo_producto(), empresa=self.empresa, nombre="Bata", cod_proscai="B00066",
        )
        color = Color.objects.create(nombre="Arena")

        def agregar(desde, n):
            for i in range(desde, desde + n):
                talla = Talla.objects.create(nombre=f"T{i}")
                variante = ProductoVariante.objects.create(
                    producto=producto, empresa=self.empresa, color=color, talla=talla,
                    sku=f"B00066ARET{i}", cod_proscai=f"B00066ARET{i}", precio_base=1,
                )
                self._linea_proscai(talla, variante, producto)

        def consultas():
            client = self._client()
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(client.get(self.URL).status_code, 200)
            return len(ctx)

        agregar(0, 1)
        con_1 = consultas()
        agregar(1, 9)
        self.assertEqual(consultas(), con_1)
        self.assertEqual(len(self._lineas_por_pdt()), 10)

    def test_muestra_con_sku_genera_orden_sin_producto(self):
        PedidoDetalleTalla.objects.filter(pk=self.pdt.pk).update(sku_muestra="MUE-001")

        resp = self._client().post(self.URL, {"pedido": self.pedido.pk}, format="json")

        self.assertEqual(resp.status_code, 201, resp.data)
        detalle = self.MODELO.objects.get(pedido=self.pedido).detalles.get()
        self.assertIsNone(detalle.producto_id)
        self.assertEqual(detalle.cantidad, 5)
        # La orden queda visible por API (detalle y listado) aunque el renglón no tenga producto.
        retrieve = self._client().get(f"{self.DETALLE_URL}{resp.data['id']}/")
        self.assertEqual(retrieve.status_code, 200, retrieve.content)
        self.assertEqual(retrieve.json()["detalles"][0]["sku"], "MUE-001")
        self.assertEqual(self._client().get(self.DETALLE_URL).status_code, 200)

    def test_cobertura_igual_en_listado_y_detalle_con_muestra_sin_sku(self):
        """EC-964: lo contratado no cuenta la muestra sin SKU, que ninguna orden puede
        cubrir; el listado y el detalle reportan la misma cobertura."""
        linea = PedidoDetalle.objects.create(
            pedido=self.pedido,
            producto=Producto.objects.create(tipo=_tipo_producto(), empresa=self.empresa, nombre="Playera"),
        )
        PedidoDetalleTalla.objects.create(
            pedido_detalle=linea, talla=self.talla, cantidad=4,
            lleva_bordado=True, lleva_reflejante=True, lleva_corte_manga=True,
        )
        resp = self._client().post(self.URL, {"pedido": self.pedido.pk}, format="json")
        self.assertEqual(resp.status_code, 201, resp.data)

        listado = self._client().get(self.DETALLE_URL).json()
        filas = listado["results"] if isinstance(listado, dict) else listado
        fila = next(f for f in filas if f["id"] == resp.data["id"])
        detalle = self._client().get(f"{self.DETALLE_URL}{resp.data['id']}/").json()
        # El listado de OCM no publica cobertura (solo su detalle).
        fuentes = (fila, detalle) if "cantidad_contratada" in fila else (detalle,)
        self.assertTrue(self.MODELO is OrdenesCorteManga or len(fuentes) == 2)
        for fuente in fuentes:
            self.assertEqual(
                (fuente["cantidad_cubierta"], fuente["cantidad_contratada"], fuente["cobertura_completa"]),
                (4, 4, True),
            )

    def test_linea_de_catalogo_sin_variante_no_se_oculta(self):
        """#518: el filtro es solo para muestras."""
        PedidoDetalle.objects.filter(pk=self.pdt.pedido_detalle_id).update(
            producto=Producto.objects.create(tipo=_tipo_producto(), empresa=self.empresa, nombre="Playera"),
            producto_nombre_externo=None,
        )
        self.assertIn(self.pdt.talla_id, self._linea_en_get())
        resp = self._client().post(self.URL, {"pedido": self.pedido.pk}, format="json")
        self.assertEqual(resp.status_code, 201, resp.data)
        detalle = self.MODELO.objects.get(pedido=self.pedido).detalles.get()
        self.assertIsNotNone(detalle.producto_id)

    def test_override_de_talla_oculta_se_rechaza(self):
        resp = self._client().post(
            self.URL,
            {"pedido": self.pedido.pk, "detalles_override": [
                {"pedido_detalle_talla_id": self.pdt.pk, "cantidad": 1}]},
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertFalse(self.MODELO.objects.filter(pedido=self.pedido).exists())

    def test_muestra_con_sku_de_otra_empresa_no_se_ofrece_ni_se_acepta(self):
        otra = Empresa.objects.create(codigo="otra", razon_social="Otra SA")
        pedido_ajeno, _pdt = self._pedido_con_muestra(
            otra, Sucursal.objects.create(empresa=otra, codigo="GDL", nombre="Guadalajara"),
            sku_muestra="AJENO-001",
        )

        self.assertIsNone(self._linea_en_get(pedido_ajeno))
        resp = self._client().post(self.URL, {"pedido": pedido_ajeno.pk}, format="json")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertNotIn("AJENO-001", str(resp.data))
        self.assertFalse(self.MODELO.objects.filter(pedido=pedido_ajeno).exists())


class OrdenBordadoMuestraTests(_OrdenTrabajoMuestraTests, TestCase):
    URL = "/api/v1/produccion/orden-bordado/onboarding/"
    DETALLE_URL = "/api/v1/produccion/orden-bordado/"
    MODELO = OrdenesBordado
    TIPO_DOCUMENTO = "ORDEN_BORDADO"
    BORDADO = True


class OrdenReflejanteMuestraTests(_OrdenTrabajoMuestraTests, TestCase):
    URL = "/api/v1/produccion/orden-reflejante/onboarding/"
    DETALLE_URL = "/api/v1/produccion/orden-reflejante/"
    MODELO = OrdenesReflejante
    TIPO_DOCUMENTO = "ORDEN_REFLEJANTE"


class OrdenCorteMangaMuestraTests(_OrdenTrabajoMuestraTests, TestCase):
    URL = "/api/v1/produccion/orden-corte-manga/onboarding/"
    DETALLE_URL = "/api/v1/produccion/orden-corte-manga/"
    MODELO = OrdenesCorteManga
    TIPO_DOCUMENTO = "ORDEN_CORTE_MANGA"


class OrdenCorteMangaParcialidadesTests(TestCase):
    """OCMs parciales vía ``detalles_override[]``: mismas garantías de cupo,
    override y concurrencia que OB/OR (#277).

        pedido -> pedido_detalle -> talla CH: cantidad 10
                                 -> talla M : cantidad 6
    """

    URL = "/api/v1/produccion/orden-corte-manga/onboarding/"
    CANTIDAD_CH = 10
    CANTIDAD_M = 6

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="Monterrey")
        SerieFolio.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal,
            tipo_documento="ORDEN_CORTE_MANGA", serie="OCM",
        )
        cls.usuario = Usuario.objects.create(
            username="operador", email="operador@acme.test",
            empresa=cls.empresa, sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente 1")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera")
        cls.talla_ch = Talla.objects.create(nombre="CH")
        cls.talla_m = Talla.objects.create(nombre="M")
        cls.talla_g = Talla.objects.create(nombre="G")

    def setUp(self):
        self.pedido = Pedido.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente,
            moneda=self.moneda, persona_pagos="Pagos",
            correo_facturas="pagos@acme.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        self.detalle = PedidoDetalle.objects.create(pedido=self.pedido, producto=self.producto)
        self.pdt_ch = PedidoDetalleTalla.objects.create(
            pedido_detalle=self.detalle, talla=self.talla_ch,
            cantidad=self.CANTIDAD_CH, lleva_corte_manga=True,
        )
        self.pdt_m = PedidoDetalleTalla.objects.create(
            pedido_detalle=self.detalle, talla=self.talla_m,
            cantidad=self.CANTIDAD_M, lleva_corte_manga=True,
        )
        _programar(self.pedido, ("CORTE_MANGA",))

    def _post(self, overrides):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        return client.post(
            self.URL,
            {
                "pedido": self.pedido.pk,
                "detalles_override": [
                    {"pedido_detalle_talla_id": pdt.pk, "cantidad": cantidad}
                    for pdt, cantidad in overrides
                ],
            },
            format="json",
        )

    def _save(self, overrides):
        return OrdenCorteMangaService.save(
            {
                "pedido": self.pedido,
                "detalles_override": [
                    {"pedido_detalle_talla_id": pdt.pk, "cantidad": cantidad}
                    for pdt, cantidad in overrides
                ],
            },
            self.usuario,
        )

    def test_dos_parciales_sobre_la_misma_linea_hasta_agotar_el_cupo(self):
        self.assertEqual(self._post([(self.pdt_ch, 4)]).status_code, 201)
        segunda = self._post([(self.pdt_ch, 6)])

        self.assertEqual(segunda.status_code, 201, segunda.data)
        total = sum(
            d.cantidad for d in OrdenCorteMangaDetalle.objects.filter(
                ocm__pedido=self.pedido, ocm__activo=True, talla=self.talla_ch
            )
        )
        self.assertEqual(total, float(self.CANTIDAD_CH))

    def test_parcial_que_excede_el_pendiente_se_rechaza(self):
        self.assertEqual(self._post([(self.pdt_ch, 4)]).status_code, 201)

        resp = self._post([(self.pdt_ch, 7)])

        self.assertEqual(resp.status_code, 400, resp.data)
        exceso = " ".join(str(x) for x in resp.data["detalles_exceso"])
        self.assertIn("disponible_restante=6.0", exceso)
        self.assertEqual(OrdenesCorteManga.objects.filter(pedido=self.pedido).count(), 1)

    def test_override_con_talla_fuera_de_las_elegibles_se_rechaza(self):
        """Antes se descartaba en silencio y se creaba una OCM con menos
        renglones de los pedidos. Una talla en cantidad 0 no entra a
        ``tallas_orden_trabajo_qs``."""
        pdt_g = PedidoDetalleTalla.objects.create(
            pedido_detalle=self.detalle, talla=self.talla_g, cantidad=0, lleva_corte_manga=True,
        )

        with self.assertRaises(DRFValidationError) as ctx:
            self._save([(self.pdt_ch, 5), (pdt_g, 3)])

        self.assertIn(str(pdt_g.pk), str(ctx.exception.detail))
        self.assertFalse(OrdenesCorteManga.objects.filter(pedido=self.pedido).exists())

    def test_renglones_sin_talla_consumen_cupo(self):
        """El renglón tiene 16 piezas (CH 10 + M 6); con 10 ya programadas sin
        talla (p. ej. desde picking) solo quedan 6."""
        orden = OrdenesCorteManga.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pedido=self.pedido,
            folio_ocm="OCM-SIN-TALLA",
        )
        OrdenCorteMangaDetalle.objects.create(
            ocm=orden, pedido_detalle=self.detalle, producto=self.producto,
            cantidad=10, talla=None,
        )

        resp = self._post([(self.pdt_ch, self.CANTIDAD_CH)])

        self.assertEqual(resp.status_code, 400, resp.data)
        exceso = " ".join(str(x) for x in resp.data["detalles_exceso"])
        self.assertIn("total del renglón", exceso)
        self.assertIn("ya_asignado=10.0", exceso)
        self.assertIn("disponible_restante=6.0", exceso)

    def test_cantidad_fraccionaria_se_rechaza(self):
        resp = self._post([(self.pdt_ch, 2.5)])

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("entero", str(resp.data["detalles_override"]))
        self.assertFalse(OrdenesCorteManga.objects.filter(pedido=self.pedido).exists())

    def test_cupo_no_dispara_una_query_por_linea(self):
        def _queries_para(overrides):
            with CaptureQueriesContext(connection) as ctx:
                self._save(overrides)
            return len(ctx)

        con_1 = _queries_para([(self.pdt_ch, 1)])
        con_2 = _queries_para([(self.pdt_ch, 1), (self.pdt_m, 1)])

        self.assertEqual(con_1, con_2)

    def test_bloquea_el_pedido_antes_de_leer_lo_asignado(self):
        """``select_for_update`` es no-op en SQLite; se verifica que se pida."""
        with mock.patch.object(
            Pedido.objects, "select_for_update", wraps=Pedido.objects.select_for_update
        ) as candado:
            self._save([(self.pdt_ch, 1)])

        candado.assert_called_once_with(of=("self",))


class RutaCriticaOPTests(TestCase):
    """``/orden-produccion/{op_id}/ruta-critica/`` (#282, #284, #285, #286)."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="Monterrey")
        cls.produccion = Usuario.objects.create(
            username="produccion", email="produccion@acme.test",
            empresa=cls.empresa, sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.lector = Usuario.objects.create(
            username="lector", email="lector@acme.test",
            empresa=cls.empresa, sucursal_default=cls.sucursal,
        )
        # #1133: leer la ruta crítica exige R-PRODUCCION-OP; escribirla sigue con el departamento.
        _conceder_permisos(cls.lector, cls.empresa, ["R-PRODUCCION-OP"])

    def setUp(self):
        self.op = OrdenProduccion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, folio_op=f"OP-{OrdenProduccion.objects.count() + 1}",
        )
        self.url = f"/api/v1/produccion/orden-produccion/{self.op.pk}/ruta-critica/"

    def _client(self, user=None):
        client = APIClient()
        client.force_authenticate(user=user or self.produccion)
        return client

    def _patch(self, body):
        return self._client().patch(self.url, body, format="json")

    # --- #282: el GET no escribe ---------------------------------------------

    def test_get_sin_registro_no_lo_crea(self):
        resp = self._client(self.lector).get(self.url)

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertFalse(resp.data["existencia_tela"])
        self.assertIsNone(resp.data["cantidad_real_corte"])
        self.assertFalse(OrdenProduccionRutaCritica.objects.filter(op=self.op).exists())

    def test_primer_patch_crea_el_registro(self):
        resp = self._patch({"corte_recibido": True})

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertTrue(OrdenProduccionRutaCritica.objects.get(op=self.op).corte_recibido)
        self.assertTrue(self._client(self.lector).get(self.url).data["corte_recibido"])

    # --- #284: la fecha es "marcado desde" -----------------------------------

    def test_desmarcar_limpia_la_fecha(self):
        marcado = self._patch({"existencia_tela": True})
        self.assertIsNotNone(marcado.data["fecha_existencia_tela"])

        desmarcado = self._patch({"existencia_tela": False})

        self.assertFalse(desmarcado.data["existencia_tela"])
        self.assertIsNone(desmarcado.data["fecha_existencia_tela"])

    def test_reenviar_el_mismo_valor_conserva_la_fecha(self):
        fecha = self._patch({"existencia_avios": True}).data["fecha_existencia_avios"]

        resp = self._patch({"existencia_avios": True, "kit_completo": True})

        self.assertEqual(resp.data["fecha_existencia_avios"], fecha)

    # --- #285: OP cerrada no se edita ----------------------------------------

    def test_patch_en_op_completada_o_cancelada_responde_409(self):
        for estatus in (
            OrdenProduccion.EstatusOrdenProduccion.COMPLETADO,
            OrdenProduccion.EstatusOrdenProduccion.CANCELADO,
        ):
            with self.subTest(estatus=estatus):
                OrdenProduccion.objects.filter(pk=self.op.pk).update(estatus_op=estatus)

                resp = self._patch({"corte_recibido": True})

                self.assertEqual(resp.status_code, 409, resp.data)
                self.assertFalse(OrdenProduccionRutaCritica.objects.filter(op=self.op).exists())
                self.assertEqual(self._client().get(self.url).status_code, 200)

    def test_patch_en_op_detenida_sigue_permitido(self):
        OrdenProduccion.objects.filter(pk=self.op.pk).update(
            estatus_op=OrdenProduccion.EstatusOrdenProduccion.DETENIDO
        )

        self.assertEqual(self._patch({"corte_recibido": True}).status_code, 200)

    # --- #286: cantidad_real_corte -------------------------------------------

    def test_cantidad_real_corte_rechaza_negativos_y_decimales(self):
        for valor in (-3, "-3.5", "12.5"):
            with self.subTest(valor=valor):
                resp = self._patch({"cantidad_real_corte": valor})

                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertIn("cantidad_real_corte", resp.data)

    def test_cantidad_real_corte_acepta_enteros_cero_y_null(self):
        for valor, esperado in ((120, "120.00"), (0, "0.00"), (None, None)):
            with self.subTest(valor=valor):
                resp = self._patch({"cantidad_real_corte": valor})

                self.assertEqual(resp.status_code, 200, resp.data)
                self.assertEqual(resp.data["cantidad_real_corte"], esperado)


class RutaCriticaPasaAPreparacionTests(TestCase):
    """EC-1130: capturar las etapas 2 a 5 en ``ruta-critica/`` saca a la OP de
    Pendiente (a Preparación, con su evento de auditoría). Nada más la mueve."""

    E = OrdenProduccion.EstatusOrdenProduccion

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="ec1130", razon_social="EC1130 SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="Monterrey")
        cls.produccion = Usuario.objects.create(
            username="prod-1130", email="prod-1130@acme.test",
            empresa=cls.empresa, sucursal_default=cls.sucursal, is_admin_empresa=True,
        )

    def setUp(self):
        self.op = OrdenProduccion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, folio_op=f"OP-1130-{OrdenProduccion.objects.count() + 1}",
        )
        self.url = f"/api/v1/produccion/orden-produccion/{self.op.pk}/ruta-critica/"

    def _patch(self, body):
        client = APIClient()
        client.force_authenticate(user=self.produccion)
        return client.patch(self.url, body, format="json")

    def _estatus(self):
        self.op.refresh_from_db()
        return self.op.estatus_op

    def _eventos(self):
        from auditoria.models import AuditoriaEvento
        return AuditoriaEvento.objects.filter(accion="CAMBIO_ESTATUS", id_registro=str(self.op.pk))

    def _set(self, estatus):
        OrdenProduccion.objects.filter(pk=self.op.pk).update(estatus_op=estatus)

    def test_captura_real_pasa_a_preparacion_con_auditoria_y_bitacora(self):
        from auditoria.models import BitacoraDocumento
        resp = self._patch({"fecha_trazo": "2026-12-01", "fecha_liberacion_paquete_tecnico": "2026-12-01"})

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(self._estatus(), self.E.PREPARACION)
        evento = self._eventos().get()
        self.assertEqual(evento.usuario, self.produccion)
        self.assertEqual(evento.empresa_id, self.empresa.pk)
        self.assertEqual(evento.antes_json["estatus_op"], int(self.E.PENDIENTE))
        self.assertEqual(evento.despues_json["estatus_op"], int(self.E.PREPARACION))
        self.assertEqual(evento.despues_json["origen"], "ruta_critica")
        # Solo los campos de las etapas 2 a 5: el paquete técnico no cuenta.
        self.assertEqual(evento.despues_json["campos_capturados"], ["fecha_trazo"])
        self.assertFalse(evento.despues_json["forzado"])
        # ``op.save()``: la bitácora del documento registra el cambio de estatus.
        self.assertTrue(BitacoraDocumento.objects.filter(
            tipo_documento="orden_produccion", documento_id=str(self.op.pk),
            accion=BitacoraDocumento.Accion.ESTATUS,
        ).exists())

    def test_cada_tipo_de_campo_con_valor_cuenta(self):
        for body in (
            {"existencia_tela": True},                  # boolean
            {"fecha_real_surtido_avios": "2026-12-01"},  # fecha
            {"cantidad_real_corte": 0},                  # 0 es un valor
            {"comentarios_telas_avios": "Llega el lunes"},  # texto
            {"corte_recibido": True},
        ):
            with self.subTest(body=body):
                self._set(self.E.PENDIENTE)
                OrdenProduccionRutaCritica.objects.filter(op=self.op).delete()
                self.assertEqual(self._patch(body).status_code, 200)
                self.assertEqual(self._estatus(), self.E.PREPARACION)

    def test_lo_que_no_es_captura_no_mueve_el_estatus(self):
        OrdenProduccionRutaCritica.objects.create(
            op=self.op, fecha_trazo=date(2026, 12, 1), kit_completo=True, cantidad_real_corte=Decimal("4"),
        )
        for nombre, body in (
            ("cuerpo vacío", {}),
            ("mismos valores", {"fecha_trazo": "2026-12-01", "kit_completo": True, "cantidad_real_corte": 4}),
            ("solo limpiar", {"fecha_trazo": None, "kit_completo": False, "cantidad_real_corte": None}),
            ("solo etapa 1", {"fecha_liberacion_paquete_tecnico": "2026-12-01", "estatus_paquete_tecnico": "nueva"}),
            ("texto en blanco", {"comentarios_telas_avios": "   "}),
            ("boolean en false", {"existencia_tela": False, "corte_externo": False}),
        ):
            with self.subTest(nombre):
                self.assertEqual(self._patch(body).status_code, 200)
                self.assertEqual(self._estatus(), self.E.PENDIENTE)
        self.assertFalse(self._eventos().exists())

    def test_cambiar_un_valor_por_otro_cuenta(self):
        OrdenProduccionRutaCritica.objects.create(op=self.op, fecha_trazo=date(2026, 12, 1))
        self._patch({"fecha_trazo": "2026-12-02"})
        self.assertEqual(self._estatus(), self.E.PREPARACION)

    def test_otros_estatus_no_se_tocan(self):
        for estatus in (self.E.PREPARACION, self.E.BORDANDO, self.E.REVISION, self.E.DETENIDO):
            with self.subTest(estatus=estatus):
                self._set(estatus)
                OrdenProduccionRutaCritica.objects.filter(op=self.op).delete()
                self.assertEqual(self._patch({"kit_completo": True}).status_code, 200)
                self.assertEqual(self._estatus(), estatus)
        self.assertFalse(self._eventos().exists())

    def test_limpiar_no_regresa_a_pendiente(self):
        self._patch({"fecha_trazo": "2026-12-01"})
        self.assertEqual(self._estatus(), self.E.PREPARACION)
        self._patch({"fecha_trazo": None})
        self.assertEqual(self._estatus(), self.E.PREPARACION)
        self.assertEqual(self._eventos().count(), 1)

    def test_recalcular_consumos_no_mueve_el_estatus(self):
        from produccion.services.recalculo_consumo_service import RecalculoConsumoTelaService
        url = f"/api/v1/produccion/orden-produccion/{self.op.pk}/recalcular-consumos/"
        client = APIClient()
        client.force_authenticate(user=self.produccion)
        with mock.patch.object(
            RecalculoConsumoTelaService, "recalcular", return_value={"consumo_produccion": None, "cambios": []},
        ):
            resp = client.post(url, {"cantidad_real_corte": 12, "productos": [1]}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(OrdenProduccionRutaCritica.objects.get(op=self.op).cantidad_real_corte, Decimal("12"))
        self.assertEqual(self._estatus(), self.E.PENDIENTE)
        self.assertFalse(self._eventos().exists())

    def test_bloquea_la_op_antes_de_leer_su_estatus(self):
        """La OP se relee con candado: el 409 y la transición usan el estatus de esa
        lectura, no el de la búsqueda inicial."""
        with mock.patch.object(
            OrdenProduccion.objects, "select_for_update", wraps=OrdenProduccion.objects.select_for_update,
        ) as candado:
            self._patch({"kit_completo": True})
        candado.assert_called_once_with()

        # Si entre la búsqueda y el candado la OP se canceló, responde 409 y no escribe.
        original = OrdenProduccion.objects.select_for_update

        def cancelada_al_bloquear(*args, **kwargs):
            OrdenProduccion.objects.filter(pk=self.op.pk).update(estatus_op=self.E.CANCELADO)
            return original(*args, **kwargs)

        otra = OrdenProduccion.objects.create(empresa=self.empresa, sucursal=self.sucursal, folio_op="OP-1130-X")
        self.url = f"/api/v1/produccion/orden-produccion/{otra.pk}/ruta-critica/"
        self.op = otra
        with mock.patch.object(OrdenProduccion.objects, "select_for_update", side_effect=cancelada_al_bloquear):
            resp = self._patch({"kit_completo": True})
        self.assertEqual(resp.status_code, 409, resp.data)
        self.assertFalse(OrdenProduccionRutaCritica.objects.filter(op=otra).exists())
        self.assertEqual(self._estatus(), self.E.CANCELADO)

    def test_capture_fields_cubre_todo_campo_editable(self):
        """Un campo editable nuevo de la ruta crítica debe decidir si saca a la OP de
        Pendiente: estar en ``CAPTURE_FIELDS`` o ser de desarrollo de producto. Las
        fechas que sella el servidor son de solo lectura y no entran."""
        from produccion.api.serializers import OrdenProduccionRutaCriticaSerializer
        from produccion.services.estatus_op_service import CAPTURE_FIELDS
        editables = {
            nombre for nombre, campo in OrdenProduccionRutaCriticaSerializer().fields.items() if not campo.read_only
        }
        etapa_1 = {"fecha_liberacion_paquete_tecnico", "estatus_paquete_tecnico"}
        self.assertEqual(editables - etapa_1, set(CAPTURE_FIELDS))
        self.assertEqual(len(CAPTURE_FIELDS), len(set(CAPTURE_FIELDS)))

    def test_op_dada_de_baja_antes_del_candado_es_404(self):
        original = OrdenProduccion.objects.select_for_update

        def baja_al_bloquear(*args, **kwargs):
            OrdenProduccion.objects.filter(pk=self.op.pk).update(activo=False)
            return original(*args, **kwargs)

        with mock.patch.object(OrdenProduccion.objects, "select_for_update", side_effect=baja_al_bloquear):
            resp = self._patch({"kit_completo": True})
        self.assertEqual(resp.status_code, 404, resp.data)
        self.assertFalse(OrdenProduccionRutaCritica.objects.filter(op=self.op).exists())
        self.assertEqual(self._estatus(), self.E.PENDIENTE)
        self.assertFalse(self._eventos().exists())

    def test_consultas_del_patch(self):
        """Capturar sin transición: 10 consultas, una más que antes de EC-1130 (el
        candado de la OP). La transición suma 6: el UPDATE de la OP, su histórico, la
        bitácora (con su savepoint) y el evento de auditoría. Ninguna crece con la OP."""
        self._set(self.E.PREPARACION)
        with CaptureQueriesContext(connection) as sin_transicion:
            self._patch({"kit_completo": True})
        self._set(self.E.PENDIENTE)
        OrdenProduccionRutaCritica.objects.filter(op=self.op).delete()
        with CaptureQueriesContext(connection) as con_transicion:
            self._patch({"kit_completo": True})
        self.assertEqual(self._estatus(), self.E.PREPARACION)
        self.assertLessEqual(len(sin_transicion), 10, [q["sql"] for q in sin_transicion])
        self.assertLessEqual(len(con_transicion), 16, [q["sql"] for q in con_transicion])


class EstatusOPTests(TestCase):
    """``/orden-produccion/{op_id}/estatus/``: opciones y cambio de estatus."""

    E = OrdenProduccion.EstatusOrdenProduccion

    @classmethod
    def setUpTestData(cls):
        from auditoria.models import AuditoriaEvento  # noqa: F401
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.otra = Empresa.objects.create(codigo="otra", razon_social="OTRA SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="Monterrey")
        cls.admin = Usuario.objects.create(
            username="adm", email="adm@acme.test",
            empresa=cls.empresa, sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.lector = Usuario.objects.create(
            username="lec", email="lec@acme.test", empresa=cls.empresa, sucursal_default=cls.sucursal,
        )
        # #1133: leer ``estatus/`` exige R-PRODUCCION-OP; cambiarlo sigue con el departamento.
        _conceder_permisos(cls.lector, cls.empresa, ["R-PRODUCCION-OP"])
        cls.ajeno = Usuario.objects.create(
            username="ajeno", email="ajeno@otra.test", empresa=cls.otra, is_admin_empresa=True,
        )

    def setUp(self):
        self.op = OrdenProduccion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, folio_op="OP-EST-1",
        )
        self.url = f"/api/v1/produccion/orden-produccion/{self.op.pk}/estatus/"

    def _client(self, user=None):
        client = APIClient()
        client.force_authenticate(user=user or self.admin)
        return client

    def _post(self, body, user=None):
        return self._client(user).post(self.url, body, format="json")

    def _set(self, estatus):
        OrdenProduccion.objects.filter(pk=self.op.pk).update(estatus_op=estatus)

    def _liberar_ruta(self):
        OrdenProduccionRutaCritica.objects.create(
            op=self.op, kit_completo=True,
            fecha_liberacion_paquete_tecnico=timezone.localdate(),
            estatus_paquete_tecnico="nueva",
        )

    def test_get_lista_opciones_con_pocas_queries(self):
        client = self._client()
        with CaptureQueriesContext(connection) as ctx:
            resp = client.get(self.url)
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertLessEqual(len(ctx), 3, [q["sql"] for q in ctx])
        self.assertEqual(resp.data["estatus_op"], 1)
        self.assertEqual(
            [o["estatus_op"] for o in resp.data["opciones"]],
            [int(self.E.PREPARACION), int(self.E.DETENIDO), int(self.E.CANCELADO)],
        )

    def test_cambio_feliz_deja_auditoria_con_usuario(self):
        from auditoria.models import AuditoriaEvento
        resp = self._post({"estatus_op": int(self.E.PREPARACION)})
        self.assertEqual(resp.status_code, 200, resp.data)
        self.op.refresh_from_db()
        self.assertEqual(self.op.estatus_op, self.E.PREPARACION)
        ev = AuditoriaEvento.objects.get(modulo="produccion", accion="CAMBIO_ESTATUS")
        self.assertEqual(ev.usuario_id, self.admin.pk)
        self.assertEqual(ev.id_registro, str(self.op.pk))
        self.assertEqual(ev.antes_json["estatus_op"], 1)
        self.assertEqual(ev.despues_json["estatus_op"], 2)

    def test_cambio_con_pocas_queries(self):
        client = self._client()
        with CaptureQueriesContext(connection) as ctx:
            resp = client.post(self.url, {"estatus_op": int(self.E.PREPARACION)}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertLessEqual(len(ctx), 9, [q["sql"] for q in ctx])

    def test_transicion_invalida_409(self):
        resp = self._post({"estatus_op": int(self.E.COMPLETADO)})
        self.assertEqual(resp.status_code, 409, resp.data)
        self.op.refresh_from_db()
        self.assertEqual(self.op.estatus_op, self.E.PENDIENTE)

    def test_estatus_terminales_no_tienen_salida(self):
        for terminal in (self.E.COMPLETADO, self.E.CANCELADO):
            self._set(terminal)
            self.assertEqual(self._client().get(self.url).data["opciones"], [])
            self.assertEqual(self._post({"estatus_op": int(self.E.PREPARACION)}).status_code, 409)

    def test_usuario_no_admin_no_ve_estatus_de_op_de_otra_sucursal_de_su_empresa(self):
        """#1134: mismo alcance que el detalle (empresa y sucursales del usuario):
        la OP de otra sucursal de su empresa es 404."""
        otra_suc = Sucursal.objects.create(empresa=self.empresa, codigo="GDL", nombre="Guadalajara")
        OrdenProduccion.objects.filter(pk=self.op.pk).update(sucursal=otra_suc)
        self.assertEqual(self._client(self.lector).get(self.url).status_code, 404)

    def test_produccion_no_cambia_estatus_de_op_de_otra_sucursal_de_su_empresa(self):
        """#1134: el POST usa el mismo alcance. El usuario pasa los chequeos del POST
        (departamento Producción; ``R-PRODUCCION-OP`` ya no se pide al POST desde #1873),
        así que el 404 viene del alcance por sucursal, no de un 400/403."""
        from seguridad.models import Rol, UsuarioRol
        from seguridad.role_identity import CLAVE_DEPARTAMENTO_PRODUCCION

        operador = Usuario.objects.create(
            username="prod-est", email="prod-est@acme.test", empresa=self.empresa, sucursal_default=self.sucursal,
        )
        rol = Rol.objects.create(
            empresa=self.empresa, codigo="PRODUCCION-EST", nombre="Producción",
            clave_departamento=CLAVE_DEPARTAMENTO_PRODUCCION,
        )
        UsuarioRol.objects.create(usuario=operador, rol=rol, empresa=self.empresa)
        _conceder_permisos(operador, self.empresa, ["R-PRODUCCION-OP"])
        body = {"estatus_op": int(self.E.PREPARACION)}

        # Control: en su sucursal el mismo usuario sí cambia el estatus.
        propia = OrdenProduccion.objects.create(empresa=self.empresa, sucursal=self.sucursal, folio_op="OP-EST-2")
        resp = self._client(operador).post(
            f"/api/v1/produccion/orden-produccion/{propia.pk}/estatus/", body, format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.data)

        otra_suc = Sucursal.objects.create(empresa=self.empresa, codigo="GDL", nombre="Guadalajara")
        OrdenProduccion.objects.filter(pk=self.op.pk).update(sucursal=otra_suc)
        estatus_previo = OrdenProduccion.objects.get(pk=self.op.pk).estatus_op
        resp = self._post(body, user=operador)
        self.assertEqual(resp.status_code, 404, resp.data)
        self.assertEqual(OrdenProduccion.objects.get(pk=self.op.pk).estatus_op, estatus_previo)

    def test_motivo_que_no_es_texto_responde_400(self):
        resp = self._post({"estatus_op": int(self.E.DETENIDO), "motivo": 5})
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("motivo", resp.data)

    def test_ip_de_auditoria_con_cadena_de_proxies_no_tumba_el_cambio(self):
        """#507: ``X-Forwarded-For`` encadenado o inválido no debe dar 500."""
        from auditoria.models import AuditoriaEvento

        with override_settings(ENVIRONMENT="production"):
            resp = self._client().post(
                self.url, {"estatus_op": int(self.E.PREPARACION)}, format="json",
                HTTP_X_FORWARDED_FOR="1.2.3.4, 10.0.0.1",
            )
            self.assertEqual(resp.status_code, 200, resp.data)
            self.assertEqual(AuditoriaEvento.objects.get(accion="CAMBIO_ESTATUS").ip, "1.2.3.4")

            self._set(self.E.PENDIENTE)
            resp = self._client().post(
                self.url, {"estatus_op": int(self.E.PREPARACION)}, format="json",
                HTTP_X_FORWARDED_FOR="no-es-ip",
            )
            self.assertEqual(resp.status_code, 200, resp.data)

    def test_detener_y_cancelar_exigen_motivo(self):
        for destino in (self.E.DETENIDO, self.E.CANCELADO):
            resp = self._post({"estatus_op": int(destino)})
            self.assertEqual(resp.status_code, 400, resp.data)
            self.assertIn("motivo", resp.data)
        ok = self._post({"estatus_op": int(self.E.DETENIDO), "motivo": "Falta de tela"})
        self.assertEqual(ok.status_code, 200, ok.data)

    def test_en_produccion_exige_ruta_critica(self):
        self._set(self.E.PREPARACION)
        resp = self._post({"estatus_op": int(self.E.BORDANDO)})
        self.assertEqual(resp.status_code, 409, resp.data)
        # EC-1130: solo el kit completo; el paquete técnico ya no es requisito.
        self.assertEqual(resp.data["bloqueos"], ["Telas y avíos: falta marcar el kit completo."])
        opcion = next(o for o in self._client().get(self.url).data["opciones"] if o["estatus_op"] == 3)
        self.assertFalse(opcion["permitido"])
        self._liberar_ruta()
        self.assertEqual(self._post({"estatus_op": int(self.E.BORDANDO)}).status_code, 200)

    def test_paquete_tecnico_ya_no_bloquea(self):
        """EC-1130: desarrollo de producto salió del flujo; ni la espera de muestra ni
        la falta de liberación impiden entrar a "En producción" con el kit completo."""
        self._set(self.E.PREPARACION)
        OrdenProduccionRutaCritica.objects.create(
            op=self.op, kit_completo=True, estatus_paquete_tecnico="espera_muestra",
        )
        self.assertEqual(self._post({"estatus_op": int(self.E.BORDANDO)}).status_code, 200)

    def test_forzar_solo_admin_y_queda_en_auditoria(self):
        from auditoria.models import AuditoriaEvento
        self._set(self.E.PREPARACION)
        resp = self._post({"estatus_op": int(self.E.BORDANDO), "forzar": True})
        self.assertEqual(resp.status_code, 200, resp.data)
        ev = AuditoriaEvento.objects.get(accion="CAMBIO_ESTATUS")
        self.assertTrue(ev.despues_json["forzado"])
        self.assertEqual(len(ev.despues_json["bloqueos_omitidos"]), 1)

    def test_completar_sella_fecha_fin(self):
        self._set(self.E.REVISION)
        resp = self._post({"estatus_op": int(self.E.COMPLETADO)})
        self.assertEqual(resp.status_code, 200, resp.data)
        self.op.refresh_from_db()
        self.assertIsNotNone(self.op.fecha_fin)

    def test_sin_departamento_produccion_no_escribe_pero_si_lee(self):
        self.assertEqual(self._client(self.lector).get(self.url).status_code, 200)
        resp = self._post({"estatus_op": int(self.E.PREPARACION)}, user=self.lector)
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("permiso", resp.data)

    def test_otra_empresa_recibe_404(self):
        self.assertEqual(self._client(self.ajeno).get(self.url).status_code, 404)
        self.assertEqual(self._post({"estatus_op": int(self.E.PREPARACION)}, user=self.ajeno).status_code, 404)

    def test_estatus_invalido_o_mal_tipado(self):
        for valor in ("2", None, True, 99):
            with self.subTest(valor=valor):
                self.assertEqual(self._post({"estatus_op": valor}).status_code, 400)

    def test_patch_generico_ya_no_cambia_el_estatus(self):
        resp = self._client().patch(
            f"/api/v1/produccion/orden-produccion/{self.op.pk}/",
            {"estatus_op": int(self.E.COMPLETADO)}, format="json",
        )
        self.op.refresh_from_db()
        self.assertEqual(self.op.estatus_op, self.E.PENDIENTE, resp.data)


class OnboardingPostProgramacionTests(TestCase):
    """#278: el POST de onboarding exige la misma programación de Mesa de
    Control que el GET usa para ofrecer el pedido."""

    CASOS = (
        ("/api/v1/produccion/orden-bordado/onboarding/", OrdenesBordado, "BORDADO"),
        ("/api/v1/produccion/orden-reflejante/onboarding/", OrdenesReflejante, "REFLEJANTE"),
        ("/api/v1/produccion/orden-corte-manga/onboarding/", OrdenesCorteManga, "CORTE_MANGA"),
    )

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="Monterrey")
        for tipo_documento, serie in SERIES:
            SerieFolio.objects.create(
                empresa=cls.empresa, sucursal=cls.sucursal, tipo_documento=tipo_documento, serie=serie,
            )
        cls.usuario = Usuario.objects.create(
            username="operador", email="operador@acme.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente 1")
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera")
        cls.talla = Talla.objects.create(nombre="CH")

    def _pedido(self):
        pedido = Pedido.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente, moneda=self.moneda,
            persona_pagos="Pagos", correo_facturas="pagos@acme.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        detalle = PedidoDetalle.objects.create(pedido=pedido, producto=self.producto)
        PedidoDetalleTalla.objects.create(
            pedido_detalle=detalle, talla=self.talla, cantidad=5,
            lleva_bordado=True, lleva_reflejante=True, lleva_corte_manga=True,
        )
        return pedido

    def _post(self, url, pedido):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        return client.post(url, {"pedido": pedido.pk}, format="json")

    def test_pedido_sin_programar_responde_400(self):
        for url, modelo, destino in self.CASOS:
            with self.subTest(destino=destino):
                pedido = self._pedido()

                resp = self._post(url, pedido)

                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertIn("pedido", resp.data)
                self.assertFalse(modelo.objects.filter(pedido=pedido).exists())

    def test_pedido_programado_hacia_otro_destino_responde_400(self):
        for url, modelo, destino in self.CASOS:
            with self.subTest(destino=destino):
                pedido = self._pedido()
                _programar(pedido, tuple(d for d in DESTINOS if d != destino))

                self.assertEqual(self._post(url, pedido).status_code, 400)

    def test_pedido_programado_hacia_su_destino_se_crea(self):
        for url, modelo, destino in self.CASOS:
            with self.subTest(destino=destino):
                pedido = self._pedido()
                _programar(pedido, (destino,))

                resp = self._post(url, pedido)

                self.assertIn(resp.status_code, (200, 201), resp.data)
                self.assertTrue(modelo.objects.filter(pedido=pedido).exists())


class RutaCriticaBulkTests(TestCase):
    """#283: ``GET /orden-produccion/ruta-critica/?op_id=...``."""

    URL = "/api/v1/produccion/orden-produccion/ruta-critica/"

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.otra = Empresa.objects.create(codigo="globex", razon_social="GLOBEX SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="MTY")
        cls.sucursal_otra = Sucursal.objects.create(empresa=cls.otra, codigo="GDL", nombre="GDL")
        # #1134: ``ruta-critica/`` usa el alcance del detalle (sucursal); sin
        # sucursal el usuario no vería ninguna OP y las pruebas medirían una lista vacía.
        cls.usuario = Usuario.objects.create(
            username="u", email="u@acme.test", empresa=cls.empresa, sucursal_default=cls.sucursal,
        )
        # #1133: leer la ruta crítica exige R-PRODUCCION-OP.
        _conceder_permisos(cls.usuario, cls.empresa, ["R-PRODUCCION-OP"])
        cls.op1 = OrdenProduccion.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, folio_op="OP-1")
        cls.op2 = OrdenProduccion.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, folio_op="OP-2")
        cls.op_ajena = OrdenProduccion.objects.create(empresa=cls.otra, sucursal=cls.sucursal_otra, folio_op="OP-X")
        OrdenProduccionRutaCritica.objects.create(op=cls.op1, corte_recibido=True)

    def _get(self, query):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        return client.get(f"{self.URL}{query}")

    def test_devuelve_varias_ops_con_op_id_sin_escribir(self):
        resp = self._get(f"?op_id={self.op1.pk},{self.op2.pk}")

        self.assertEqual(resp.status_code, 200, resp.data)
        filas = {f["op_id"]: f for f in resp.data}
        self.assertEqual(set(filas), {self.op1.pk, self.op2.pk})
        self.assertTrue(filas[self.op1.pk]["corte_recibido"])
        self.assertFalse(filas[self.op2.pk]["corte_recibido"])
        self.assertFalse(OrdenProduccionRutaCritica.objects.filter(op=self.op2).exists())

    def test_omite_ops_de_otra_empresa(self):
        resp = self._get(f"?op_id={self.op1.pk},{self.op_ajena.pk}")

        self.assertEqual([f["op_id"] for f in resp.data], [self.op1.pk])

    def test_parametro_invalido_o_faltante_responde_400(self):
        for query in ("", "?op_id=", "?op_id=1,abc"):
            with self.subTest(query=query):
                self.assertEqual(self._get(query).status_code, 400)

    def test_queries_constantes(self):
        from django.test.utils import CaptureQueriesContext

        def queries(ids):
            with CaptureQueriesContext(connection) as ctx:
                self._get("?op_id=" + ",".join(str(i) for i in ids))
            return len(ctx)

        self.assertEqual(queries([self.op1.pk]), queries([self.op1.pk, self.op2.pk]))

    def test_detalle_tambien_trae_op_id(self):
        client = APIClient()
        client.force_authenticate(user=self.usuario)

        resp = client.get(f"/api/v1/produccion/orden-produccion/{self.op2.pk}/ruta-critica/")

        self.assertEqual(resp.data["op_id"], self.op2.pk)


class OrdenProduccionKpisTests(TestCase):
    """``GET /orden-produccion/kpis/`` (EC-412): OTD + atrasadas con datos
    reales; avance_produccion/eficiencia_linea van ``disponible: False`` a
    propósito -- el esquema no registra piezas terminadas ni SAM/operarios."""

    URL = "/api/v1/produccion/orden-produccion/kpis/"

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.otra = Empresa.objects.create(codigo="globex", razon_social="GLOBEX SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="MTY")
        cls.sucursal_2 = Sucursal.objects.create(empresa=cls.empresa, codigo="CDMX", nombre="CDMX")
        cls.sucursal_otra = Sucursal.objects.create(empresa=cls.otra, codigo="GDL", nombre="GDL")
        # ``sucursal_default=cls.sucursal`` (MTY): con el scope por sucursal
        # (#355), un usuario normal sin sucursal asignada no vería nada: las
        # OPs de este fixture viven todas en MTY salvo ``op_vencida_sucursal_2``.
        cls.usuario = Usuario.objects.create(
            username="u", email="u@acme.test", empresa=cls.empresa, sucursal_default=cls.sucursal,
        )
        # #1133: ``kpis`` y el listado de OP exigen R-PRODUCCION-OP.
        _conceder_permisos(cls.usuario, cls.empresa, ["R-PRODUCCION-OP"])
        cls.sin_empresa = Usuario.objects.create(username="se", email="se@nowhere.test")
        _conceder_permisos_sin_empresa(cls.sin_empresa, ["R-PRODUCCION-OP"])
        cls.admin_empresa = Usuario.objects.create(
            username="admin", email="admin@acme.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.superuser = Usuario.objects.create(
            username="root", email="root@acme.test", is_superuser=True, is_staff=True,
        )

        hoy = timezone.localdate()
        ahora = timezone.now()

        # A tiempo: terminó antes de su fecha compromiso.
        cls.op_a_tiempo = OrdenProduccion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, folio_op="OP-A",
            estatus_op=OrdenProduccion.EstatusOrdenProduccion.COMPLETADO,
            fecha_entrega_estimada=hoy, fecha_fin=ahora - timedelta(days=1),
        )
        # Tardía: terminó después de su fecha compromiso.
        cls.op_tardia = OrdenProduccion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, folio_op="OP-B",
            estatus_op=OrdenProduccion.EstatusOrdenProduccion.COMPLETADO,
            fecha_entrega_estimada=hoy - timedelta(days=5), fecha_fin=ahora,
        )
        # Vencida y sin terminar: cuenta en ops_atrasadas, no en OTD.
        cls.op_vencida = OrdenProduccion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, folio_op="OP-C",
            estatus_op=OrdenProduccion.EstatusOrdenProduccion.BORDANDO,
            fecha_entrega_estimada=hoy - timedelta(days=2),
        )
        # En tiempo y sin terminar: no debe contar en ningún lado.
        OrdenProduccion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, folio_op="OP-D",
            estatus_op=OrdenProduccion.EstatusOrdenProduccion.PREPARACION,
            fecha_entrega_estimada=hoy + timedelta(days=5),
        )
        # De otra empresa: no debe filtrarse al aislamiento multi-tenant.
        OrdenProduccion.objects.create(
            empresa=cls.otra, sucursal=cls.sucursal_otra, folio_op="OP-X",
            estatus_op=OrdenProduccion.EstatusOrdenProduccion.BORDANDO,
            fecha_entrega_estimada=hoy - timedelta(days=30),
        )

        # #354: Cancelada con fecha_fin capturada -- no debe contar como
        # "terminada" en OTD (antes sí, porque solo miraba fecha_fin).
        cls.op_cancelada_con_fecha_fin = OrdenProduccion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, folio_op="OP-E",
            estatus_op=OrdenProduccion.EstatusOrdenProduccion.CANCELADO,
            fecha_entrega_estimada=hoy - timedelta(days=1), fecha_fin=ahora,
        )
        # #354: Completada sin fecha_fin -- antes no contaba ni como
        # terminada; ahora sí entra al denominador (no al numerador).
        cls.op_completada_sin_fecha_fin = OrdenProduccion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, folio_op="OP-F",
            estatus_op=OrdenProduccion.EstatusOrdenProduccion.COMPLETADO,
            fecha_entrega_estimada=hoy,
        )
        # #354: Completada sin fecha compromiso -- antes contaba como tardía
        # (el exclude la incluía); ahora no es ni a tiempo ni tardía.
        cls.op_completada_sin_compromiso = OrdenProduccion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, folio_op="OP-G",
            estatus_op=OrdenProduccion.EstatusOrdenProduccion.COMPLETADO,
            fecha_fin=ahora,
        )

        # #355: OP vencida en una sucursal a la que ``usuario_mty`` NO tiene acceso.
        cls.op_vencida_sucursal_2 = OrdenProduccion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal_2, folio_op="OP-H",
            estatus_op=OrdenProduccion.EstatusOrdenProduccion.BORDANDO,
            fecha_entrega_estimada=hoy - timedelta(days=1),
        )

    def _get(self, user, query=""):
        client = APIClient()
        client.force_authenticate(user=user)
        return client.get(f"{self.URL}{query}")

    def test_otd_cuenta_solo_lo_de_mi_empresa(self):
        resp = self._get(self.usuario)

        self.assertEqual(resp.status_code, 200, resp.data)
        otd = resp.data["cumplimiento_a_tiempo"]
        self.assertTrue(otd["disponible"])
        # Terminadas = Completado (4): a_tiempo, tardia, sin_fecha_fin, sin_compromiso.
        self.assertEqual(otd["ops_terminadas"], 4)
        self.assertEqual(otd["ops_a_tiempo"], 1)
        self.assertEqual(otd["pct"], 25.0)
        self.assertEqual([d["op_id"] for d in otd["drill_down_tardias"]], [self.op_tardia.pk])
        # #362: totales exactos, no inferidos por resta.
        self.assertEqual(otd["ops_tardias"], 1)
        self.assertEqual(otd["ops_sin_clasificar"], 2)  # sin_fecha_fin + sin_compromiso
        self.assertEqual(
            otd["ops_a_tiempo"] + otd["ops_tardias"] + otd["ops_sin_clasificar"], otd["ops_terminadas"],
        )

    # --- #362: total exacto de tardías/sin-clasificar ---------------------------

    def test_ops_tardias_total_exacto_con_mas_de_20(self):
        # El drill-down se corta en 20; el total no debe.
        hoy = timezone.localdate()
        ahora = timezone.now()
        for i in range(25):
            OrdenProduccion.objects.create(
                empresa=self.empresa, sucursal=self.sucursal, folio_op=f"OP-TARDE-{i}",
                estatus_op=OrdenProduccion.EstatusOrdenProduccion.COMPLETADO,
                fecha_entrega_estimada=hoy - timedelta(days=5), fecha_fin=ahora,
            )

        resp = self._get(self.usuario)

        otd = resp.data["cumplimiento_a_tiempo"]
        self.assertEqual(otd["ops_tardias"], 26)  # 25 nuevas + op_tardia del fixture
        self.assertEqual(len(otd["drill_down_tardias"]), 20)

    # --- #354: "terminada" es por estatus, no por fecha_fin --------------------

    def test_cancelada_con_fecha_fin_no_cuenta_como_terminada(self):
        resp = self._get(self.usuario)

        otd = resp.data["cumplimiento_a_tiempo"]
        atrasadas = resp.data["ops_atrasadas"]
        tardias_ids = [d["op_id"] for d in otd["drill_down_tardias"]]
        atrasadas_ids = [d["op_id"] for d in atrasadas["drill_down"]]
        # Cancelada no debe aparecer en ninguna de las dos tarjetas.
        self.assertNotIn(self.op_cancelada_con_fecha_fin.pk, tardias_ids)
        self.assertNotIn(self.op_cancelada_con_fecha_fin.pk, atrasadas_ids)

    def test_completada_sin_fecha_fin_cuenta_en_total_no_en_a_tiempo(self):
        resp = self._get(self.usuario)

        otd = resp.data["cumplimiento_a_tiempo"]
        tardias_ids = [d["op_id"] for d in otd["drill_down_tardias"]]
        # Entra al denominador (ya se verificó arriba: ops_terminadas=4) pero
        # no puede ser "a tiempo" ni "tardía" sin fecha_fin.
        self.assertNotIn(self.op_completada_sin_fecha_fin.pk, tardias_ids)

    def test_completada_sin_compromiso_no_es_tardia(self):
        resp = self._get(self.usuario)

        tardias_ids = [d["op_id"] for d in resp.data["cumplimiento_a_tiempo"]["drill_down_tardias"]]
        self.assertNotIn(self.op_completada_sin_compromiso.pk, tardias_ids)

    # --- #355: alcance por sucursal ---------------------------------------------

    def test_usuario_limitado_a_su_sucursal_no_ve_otra(self):
        resp = self._get(self.usuario)  # sucursal_default = MTY

        atrasadas_ids = [d["op_id"] for d in resp.data["ops_atrasadas"]["drill_down"]]
        self.assertIn(self.op_vencida.pk, atrasadas_ids)  # MTY: sí
        self.assertNotIn(self.op_vencida_sucursal_2.pk, atrasadas_ids)  # CDMX: no

    def test_admin_empresa_ve_todas_las_sucursales(self):
        resp = self._get(self.admin_empresa)

        atrasadas_ids = [d["op_id"] for d in resp.data["ops_atrasadas"]["drill_down"]]
        self.assertIn(self.op_vencida.pk, atrasadas_ids)
        self.assertIn(self.op_vencida_sucursal_2.pk, atrasadas_ids)

    def test_listado_y_detalle_sin_kpi_tambien_acotan_por_sucursal(self):
        # #1786: el listado (con o sin ``kpi``) y el detalle usan el alcance de los
        # KPIs: el usuario de MTY no ve la OP de CDMX; el admin ve las dos.
        for query in ("", "?kpi=atrasadas"):
            with self.subTest(query=query):
                ids = [o["op_id"] for o in self._listado(self.usuario, query).data]
                self.assertIn(self.op_vencida.pk, ids)
                self.assertNotIn(self.op_vencida_sucursal_2.pk, ids)
                ids_admin = [o["op_id"] for o in self._listado(self.admin_empresa, query).data]
                self.assertIn(self.op_vencida_sucursal_2.pk, ids_admin)
        self.assertEqual(self._listado(self.usuario, f"{self.op_vencida_sucursal_2.pk}/").status_code, 404)
        self.assertEqual(self._listado(self.admin_empresa, f"{self.op_vencida_sucursal_2.pk}/").status_code, 200)

    def test_superuser_sin_empresa_no_ve_nada(self):
        # #361: alcance = SIEMPRE la empresa activa, ni el superusuario se
        # salva -- igual que list/detail de OP, que tampoco le da vista
        # global. Sin empresa no hay "mi empresa" que mostrar.
        resp = self._get(self.superuser)

        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.data["ops_atrasadas"]["disponible"])

    def test_superuser_con_empresa_solo_ve_su_empresa_pero_todas_sus_sucursales(self):
        # #361: con empresa asignada, el superusuario queda acotado a ESA
        # empresa (como list/detail) pero sigue viendo todas sus sucursales
        # (como admin_empresa) -- nunca la de "otra" (globex).
        self.superuser.empresa = self.empresa
        self.superuser.save(update_fields=["empresa"])

        resp = self._get(self.superuser)

        atrasadas = resp.data["ops_atrasadas"]
        self.assertEqual(atrasadas["total"], 2)  # op_vencida (MTY) + op_vencida_sucursal_2 (CDMX)
        atrasadas_ids = [d["op_id"] for d in atrasadas["drill_down"]]
        self.assertIn(self.op_vencida.pk, atrasadas_ids)
        self.assertIn(self.op_vencida_sucursal_2.pk, atrasadas_ids)

    # --- #356: meta_otd no finito o fuera de rango ------------------------------

    def test_meta_otd_no_finito_es_400(self):
        for valor in ("nan", "inf", "-inf", "1e999"):
            with self.subTest(valor=valor):
                resp = self._get(self.usuario, f"?meta_otd={valor}")
                self.assertEqual(resp.status_code, 400)
                # #1781: el mensaje en lista, como los demás parámetros.
                self.assertEqual(resp.json(), {"meta_otd": ["Debe ser un número entre 0 y 100."]})

    def test_meta_otd_fuera_de_rango_es_400(self):
        for valor in ("-1", "101"):
            with self.subTest(valor=valor):
                resp = self._get(self.usuario, f"?meta_otd={valor}")
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(resp.json(), {"meta_otd": ["Debe ser un número entre 0 y 100."]})

    # --- #358: fecha_fin en el drill-down usa hora local, no UTC ---------------

    def test_fecha_fin_en_drill_down_usa_hora_local(self):
        resp = self._get(self.usuario)

        payload = json.loads(resp.content)
        tardia = next(
            d for d in payload["cumplimiento_a_tiempo"]["drill_down_tardias"]
            if d["op_id"] == self.op_tardia.pk
        )
        # DRF renderiza "+00:00" como "Z"; con hora local (UTC-6) nunca pasa.
        self.assertFalse(tardia["fecha_fin"].endswith("Z"))

    def test_ops_atrasadas_solo_cuenta_vencidas_abiertas(self):
        resp = self._get(self.usuario)

        atrasadas = resp.data["ops_atrasadas"]
        self.assertTrue(atrasadas["disponible"])
        self.assertEqual(atrasadas["total"], 1)
        self.assertEqual(atrasadas["drill_down"][0]["op_id"], self.op_vencida.pk)
        self.assertEqual(atrasadas["drill_down"][0]["dias_vencida"], 2)

    def test_kpis_sin_datos_declaran_no_disponible(self):
        resp = self._get(self.usuario)

        self.assertFalse(resp.data["avance_produccion"]["disponible"])
        self.assertFalse(resp.data["eficiencia_linea"]["disponible"])

    def test_meta_otd_cambia_semaforo(self):
        # pct real = 25.0 (ver test_otd_cuenta_solo_lo_de_mi_empresa).
        verde = self._get(self.usuario, "?meta_otd=20")
        rojo = self._get(self.usuario, "?meta_otd=95")

        self.assertEqual(verde.data["cumplimiento_a_tiempo"]["semaforo"], "verde")
        self.assertEqual(rojo.data["cumplimiento_a_tiempo"]["semaforo"], "rojo")

    def test_meta_otd_invalida_es_400(self):
        resp = self._get(self.usuario, "?meta_otd=abc")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json(), {"meta_otd": ["Debe ser un número."]})

    def test_usuario_sin_empresa_no_ve_nada(self):
        resp = self._get(self.sin_empresa)

        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.data["cumplimiento_a_tiempo"]["disponible"])

    # --- #357: parámetros soportados / no soportados ---------------------------

    def test_parametro_no_soportado_responde_400(self):
        resp = self._get(self.usuario, "?cliente=1&linea=3")

        self.assertEqual(resp.status_code, 400)
        self.assertIn("cliente", str(resp.data["parametros"]))
        self.assertIn("linea", str(resp.data["parametros"]))

    def test_parametros_invalidos_responden_400(self):
        for query in (
            "?sucursal=abc", "?fecha_desde=2026-13-40", "?fecha_desde=2026-02-01&fecha_hasta=2026-01-01",
            "?sucursal=1_0", "?sucursal=%D9%A3",  # EC-829: solo dígitos ASCII
        ):
            with self.subTest(query=query):
                self.assertEqual(self._get(self.usuario, query).status_code, 400)

    def test_filtro_por_sucursal_cambia_el_resultado_y_se_refleja(self):
        resp = self._get(self.admin_empresa, f"?sucursal={self.sucursal_2.pk}")

        self.assertEqual(resp.data["filtros"]["sucursal"], self.sucursal_2.pk)
        self.assertEqual([d["op_id"] for d in resp.data["ops_atrasadas"]["drill_down"]], [self.op_vencida_sucursal_2.pk])
        self.assertEqual(resp.data["cumplimiento_a_tiempo"]["ops_terminadas"], 0)

    def test_sucursal_inexistente_o_ajena_da_vacio_no_datos_sin_filtrar(self):
        resp = self._get(self.admin_empresa, f"?sucursal={self.sucursal_otra.pk}")

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["ops_atrasadas"]["total"], 0)
        self.assertEqual(resp.data["cumplimiento_a_tiempo"]["ops_terminadas"], 0)

    def test_filtro_por_fecha_compromiso(self):
        hoy = timezone.localdate()
        desde = (hoy - timedelta(days=3)).isoformat()

        resp = self._get(self.admin_empresa, f"?fecha_desde={desde}&fecha_hasta={hoy.isoformat()}")

        self.assertEqual(resp.data["filtros"]["fecha_desde"].isoformat(), desde)
        # Compromiso en la ventana: OP-A (hoy), OP-C (hace 2), OP-F (hoy), OP-H (hace 1), OP-E cancelada (hace 1).
        self.assertEqual(resp.data["cumplimiento_a_tiempo"]["ops_terminadas"], 2)  # OP-A y OP-F
        self.assertEqual(resp.data["ops_atrasadas"]["total"], 2)  # OP-C y OP-H

    # --- #358: drill-down completo --------------------------------------------

    def test_drill_down_marca_truncado_y_orden_estable(self):
        hoy = timezone.localdate()
        ahora = timezone.now()
        for i in range(25):
            OrdenProduccion.objects.create(
                empresa=self.empresa, sucursal=self.sucursal, folio_op=f"OP-ATR-{i}",
                estatus_op=OrdenProduccion.EstatusOrdenProduccion.BORDANDO,
                fecha_entrega_estimada=hoy - timedelta(days=10),
            )
            OrdenProduccion.objects.create(
                empresa=self.empresa, sucursal=self.sucursal, folio_op=f"OP-TAR-{i}",
                estatus_op=OrdenProduccion.EstatusOrdenProduccion.COMPLETADO,
                fecha_entrega_estimada=hoy - timedelta(days=5), fecha_fin=ahora,
            )

        data = self._get(self.usuario).data

        atrasadas = data["ops_atrasadas"]
        self.assertEqual(atrasadas["total"], 26)
        self.assertEqual(atrasadas["drill_down_total"], 26)
        self.assertTrue(atrasadas["drill_down_truncado"])
        self.assertEqual(len(atrasadas["drill_down"]), 20)
        tardias = data["cumplimiento_a_tiempo"]
        self.assertEqual(tardias["drill_down_tardias_total"], 26)
        self.assertTrue(tardias["drill_down_tardias_truncado"])
        # Misma fecha_fin en 25 OPs: el desempate por op_id descendente fija el orden.
        ids = [d["op_id"] for d in tardias["drill_down_tardias"]]
        self.assertEqual(ids, sorted(ids, reverse=True))
        self.assertEqual(len(set(ids)), 20)

    LISTADO = "/api/v1/produccion/orden-produccion/"

    def _listado(self, user, query=""):
        client = APIClient()
        client.force_authenticate(user=user)
        return client.get(f"{self.LISTADO}{query}")

    def test_listado_reproduce_cada_conjunto_del_kpi(self):
        kpis = self._get(self.usuario).data
        tardias = self._listado(self.usuario, "?kpi=tardias").data
        atrasadas = self._listado(self.usuario, "?kpi=atrasadas").data
        terminadas = self._listado(self.usuario, "?kpi=terminadas").data
        a_tiempo = self._listado(self.usuario, "?kpi=a_tiempo").data
        sin_clasificar = self._listado(self.usuario, "?kpi=sin_clasificar").data

        otd = kpis["cumplimiento_a_tiempo"]
        self.assertEqual(len(tardias), otd["ops_tardias"])
        self.assertEqual([o["op_id"] for o in tardias], [self.op_tardia.pk])
        self.assertEqual(len(atrasadas), kpis["ops_atrasadas"]["total"])
        self.assertEqual(len(terminadas), otd["ops_terminadas"])
        self.assertEqual(len(a_tiempo), otd["ops_a_tiempo"])
        self.assertEqual(len(sin_clasificar), otd["ops_sin_clasificar"])

    def test_listado_estatus_inexistente_es_400(self):
        # EC-1063: un ``estatus_op`` inexistente (también negativo, antes 200 vacío por
        # EC-829) es 400, como el de OB/OR/OCM; un no entero ya lo era.
        for valor in ("-1", "99", "1_0", "x", "5,99"):
            with self.subTest(estatus_op=valor):
                resp = self._listado(self.admin_empresa, f"?estatus_op={valor}")
                self.assertEqual(resp.status_code, 400)
                self.assertIn("estatus_op", resp.data)

    def test_listado_kpi_desconocido_es_400(self):
        # #1781: el listado y ``resumen/`` responden el mensaje en lista, como los
        # demás filtros (``error_de_parametro``), no como texto.
        esperado = {"kpi": ["Debe ser uno de: terminadas, a_tiempo, tardias, sin_clasificar, atrasadas."]}
        for ruta in ("?kpi=otro", "resumen/?kpi=otro"):
            with self.subTest(ruta=ruta):
                resp = self._listado(self.usuario, ruta)
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(resp.json(), esperado)

    def test_listado_filtra_por_estatus_sucursal_y_fechas(self):
        completadas = self._listado(self.admin_empresa, f"?estatus_op={OrdenProduccion.EstatusOrdenProduccion.COMPLETADO}").data
        self.assertEqual(len(completadas), 4)
        cdmx = self._listado(self.admin_empresa, f"?sucursal={self.sucursal_2.pk}").data
        self.assertEqual([o["op_id"] for o in cdmx], [self.op_vencida_sucursal_2.pk])
        hoy = timezone.localdate().isoformat()
        hoy_ops = self._listado(self.admin_empresa, f"?fecha_desde={hoy}&fecha_hasta={hoy}").data
        self.assertEqual({o["folio_op"] for o in hoy_ops}, {"OP-A", "OP-F"})

    def test_listado_excluye_inactivas_y_expone_fecha_entrega_estimada(self):
        OrdenProduccion.objects.filter(pk=self.op_vencida.pk).update(activo=False)

        data = self._listado(self.usuario).data

        self.assertNotIn(self.op_vencida.pk, [o["op_id"] for o in data])
        self.assertTrue(all("fecha_entrega_estimada" in o for o in data))
        # Los KPIs ya las excluían: ahora cuadran.
        self.assertEqual(self._get(self.usuario).data["ops_atrasadas"]["total"], 0)

    def test_listado_solo_pagina_si_se_pide(self):
        completo = self._listado(self.usuario).data
        self.assertIsInstance(completo, list)

        pagina = self._listado(self.usuario, "?page_size=2").data

        self.assertEqual(pagina["count"], len(completo))
        self.assertEqual(len(pagina["results"]), 2)
        self.assertIsNotNone(pagina["next"])

    def test_fecha_fin_tiene_el_mismo_formato_en_listado_y_drill_down(self):
        drill = json.loads(self._get(self.usuario).content)["cumplimiento_a_tiempo"]["drill_down_tardias"][0]
        listado = next(
            o for o in json.loads(self._listado(self.usuario).content) if o["op_id"] == drill["op_id"]
        )

        self.assertEqual(drill["fecha_fin"], listado["fecha_fin"])
        self.assertFalse(drill["fecha_fin"].endswith("Z"))


class _BomTenantBase:
    """Fixture de dos empresas para el aislamiento multi-tenant de BOM y OP.

    ``usuario`` pertenece a ``empresa``; todo lo ``*_ajen*`` es de
    ``otra_empresa`` y nunca debe poder referenciarse desde un request suyo.
    """

    URL_BOM = "/api/v1/produccion/lista-material/"
    URL_BOM_DETALLE = "/api/v1/produccion/bom-detalle/"

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme-ti", razon_social="acme-ti SA")
        cls.otra_empresa = Empresa.objects.create(codigo="otra-ti", razon_social="otra-ti SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="Matriz")
        cls.otra_sucursal = Sucursal.objects.create(empresa=cls.otra_empresa, codigo="GDL", nombre="GDL")
        cls.usuario = Usuario.objects.create(
            username="ti-user", email="ti-user@acme-ti.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal,
        )
        cls.unidad = UnidadMedida.objects.create(clave="PZA", nombre="Pieza")
        cls.color = Color.objects.create(nombre="Negro", codigo="NEG", codigo_hex="#000000")
        cls.talla = Talla.objects.create(nombre="M")

        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera")
        cls.variante = ProductoVariante.objects.create(
            producto=cls.producto, empresa=cls.empresa, color=cls.color, sku="TI-PLA-NEG", precio_base="100",
        )
        cls.variante_2 = ProductoVariante.objects.create(
            producto=cls.producto, empresa=cls.empresa, color=cls.color, talla=cls.talla,
            sku="TI-PLA-NEG-M", precio_base="100",
        )
        cls.componente = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Tela")
        cls.componente_2 = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Hilo")
        cls.variante_produccion = VarianteProductoProduccion.objects.create(
            empresa=cls.empresa, nombre="Muestra propia", sku="MP-TI-1",
        )

        cls.producto_ajeno = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.otra_empresa, nombre="Playera ajena")
        cls.variante_ajena = ProductoVariante.objects.create(
            producto=cls.producto_ajeno, empresa=cls.otra_empresa, color=cls.color,
            sku="TI-AJ-NEG", precio_base="100",
        )
        cls.componente_ajeno = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.otra_empresa, nombre="Tela ajena")
        cls.variante_produccion_ajena = VarianteProductoProduccion.objects.create(
            empresa=cls.otra_empresa, nombre="Muestra ajena", sku="MP-TI-AJ",
        )

    def _client(self, usuario=None):
        client = APIClient()
        client.force_authenticate(user=usuario or self.usuario)
        return client

    def _insumo(self, **extra):
        return {
            "componente": self.componente.pk, "cantidad": "2.50", "unidad": self.unidad.pk,
            "desperdicio": "0.00", "obligatorio": True, **extra,
        }

    def _body_bom(self, **extra):
        return {
            "producto_variante": self.variante.pk, "version": 1,
            "materia_prima_detalle": [self._insumo()], **extra,
        }

    def _bom(self, empresa=None, variante=None, componente=None):
        bom = ListaMaterialBom.objects.create(
            empresa=empresa or self.empresa, producto_variante=variante or self.variante,
        )
        BomDetalle.objects.create(
            bom=bom, componente=componente or self.componente, cantidad=1, unidad=self.unidad,
        )
        return bom

    def _bom_ajeno(self):
        return self._bom(
            empresa=self.otra_empresa, variante=self.variante_ajena, componente=self.componente_ajeno
        )


class ListaMaterialEmpresaTenantTests(_BomTenantBase, TestCase):
    """``/lista-material/``: ``empresa`` la fija el servidor (``user.empresa``,
    superusuario incluido) y ``producto_variante``/``variante_produccion`` deben
    ser de esa empresa, en create y en update."""

    CAMPOS_BOM = {
        "bom_id", "empresa", "producto_variante", "variante_produccion", "version",
        "activo", "observaciones", "materia_prima_detalle",
    }

    def test_create_misma_empresa_conserva_el_shape(self):
        resp = self._client().post(self.URL_BOM, self._body_bom(empresa=self.empresa.pk), format="json")

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(set(resp.data), self.CAMPOS_BOM)
        self.assertEqual(resp.data["empresa"], self.empresa.pk)
        self.assertEqual(resp.data["producto_variante"], self.variante.pk)
        self.assertEqual(len(resp.data["materia_prima_detalle"]), 1)

    def test_create_sin_empresa_en_el_body_usa_la_del_usuario(self):
        resp = self._client().post(self.URL_BOM, self._body_bom(), format="json")

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(ListaMaterialBom.objects.get(pk=resp.data["bom_id"]).empresa_id, self.empresa.pk)

    def test_create_ignora_la_empresa_ajena_del_body(self):
        resp = self._client().post(
            self.URL_BOM, self._body_bom(empresa=self.otra_empresa.pk), format="json"
        )

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data["empresa"], self.empresa.pk)
        self.assertFalse(ListaMaterialBom.objects.filter(empresa=self.otra_empresa).exists())

    def test_create_rechaza_producto_variante_de_otra_empresa(self):
        resp = self._client().post(
            self.URL_BOM, self._body_bom(producto_variante=self.variante_ajena.pk), format="json"
        )

        self.assertEqual(resp.status_code, 400)
        self.assertIn("producto_variante", resp.data)
        self.assertFalse(ListaMaterialBom.objects.exists())

    def test_create_rechaza_variante_produccion_de_otra_empresa(self):
        body = self._body_bom(producto_variante=None, variante_produccion=self.variante_produccion_ajena.pk)
        resp = self._client().post(self.URL_BOM, body, format="json")

        self.assertEqual(resp.status_code, 400)
        self.assertIn("variante_produccion", resp.data)
        self.assertFalse(ListaMaterialBom.objects.exists())

    def test_create_acepta_variante_produccion_propia(self):
        body = self._body_bom(producto_variante=None, variante_produccion=self.variante_produccion.pk)
        resp = self._client().post(self.URL_BOM, body, format="json")

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data["variante_produccion"], self.variante_produccion.pk)

    def test_fk_ajena_e_inexistente_responden_igual(self):
        ajena = self._client().post(
            self.URL_BOM, self._body_bom(producto_variante=self.variante_ajena.pk), format="json"
        )
        inexistente_pk = self.variante_ajena.pk + 999
        inexistente = self._client().post(
            self.URL_BOM, self._body_bom(producto_variante=inexistente_pk), format="json"
        )

        self.assertEqual(ajena.status_code, 400)
        self.assertEqual(
            str(ajena.data["producto_variante"][0]).replace(str(self.variante_ajena.pk), "X"),
            str(inexistente.data["producto_variante"][0]).replace(str(inexistente_pk), "X"),
        )

    def test_patch_no_reasigna_la_empresa(self):
        bom = self._bom()
        resp = self._client().patch(
            f"{self.URL_BOM}{bom.pk}/", {"empresa": self.otra_empresa.pk, "version": 2}, format="json"
        )

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(set(resp.data), self.CAMPOS_BOM)
        bom.refresh_from_db()
        self.assertEqual((bom.empresa_id, bom.version), (self.empresa.pk, 2))

    def test_put_no_reasigna_la_empresa(self):
        bom = self._bom()
        resp = self._client().put(
            f"{self.URL_BOM}{bom.pk}/", self._body_bom(empresa=self.otra_empresa.pk, version=3), format="json"
        )

        self.assertEqual(resp.status_code, 200, resp.data)
        bom.refresh_from_db()
        self.assertEqual((bom.empresa_id, bom.version), (self.empresa.pk, 3))

    def test_patch_rechaza_producto_variante_de_otra_empresa(self):
        bom = self._bom()
        resp = self._client().patch(
            f"{self.URL_BOM}{bom.pk}/", {"producto_variante": self.variante_ajena.pk}, format="json"
        )

        self.assertEqual(resp.status_code, 400)
        self.assertIn("producto_variante", resp.data)
        bom.refresh_from_db()
        self.assertEqual(bom.producto_variante_id, self.variante.pk)

    def test_patch_rechaza_variante_produccion_de_otra_empresa(self):
        bom = self._bom()
        resp = self._client().patch(
            f"{self.URL_BOM}{bom.pk}/",
            {"variante_produccion": self.variante_produccion_ajena.pk}, format="json",
        )

        self.assertEqual(resp.status_code, 400)
        self.assertIn("variante_produccion", resp.data)
        bom.refresh_from_db()
        self.assertIsNone(bom.variante_produccion_id)

    def test_patch_acepta_variantes_de_la_propia_empresa(self):
        bom = self._bom()
        resp = self._client().patch(
            f"{self.URL_BOM}{bom.pk}/",
            {"producto_variante": self.variante_2.pk, "variante_produccion": self.variante_produccion.pk},
            format="json",
        )

        self.assertEqual(resp.status_code, 200, resp.data)
        bom.refresh_from_db()
        self.assertEqual(
            (bom.producto_variante_id, bom.variante_produccion_id),
            (self.variante_2.pk, self.variante_produccion.pk),
        )

    def test_bom_de_otra_empresa_responde_404_en_lectura_y_escritura(self):
        ajeno = self._bom_ajeno()
        url = f"{self.URL_BOM}{ajeno.pk}/"

        self.assertEqual(self._client().get(url).status_code, 404)
        self.assertEqual(self._client().patch(url, {"version": 9}, format="json").status_code, 404)
        self.assertEqual(self._client().delete(url).status_code, 404)
        ajeno.refresh_from_db()
        self.assertEqual(ajeno.version, 1)

    def test_bulk_solo_devuelve_bom_de_la_propia_empresa(self):
        propio = self._bom()
        self._bom_ajeno()

        resp = self._client().get(
            f"{self.URL_BOM}bulk/",
            {"producto_variante_ids": f"{self.variante.pk},{self.variante_ajena.pk}"},
        )

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual([fila["bom_id"] for fila in resp.data], [propio.pk])

    def test_usuario_sin_empresa_no_puede_crear(self):
        sin_empresa = Usuario.objects.create(username="ti-se", email="ti-se@nowhere.test")
        resp = self._client(sin_empresa).post(self.URL_BOM, self._body_bom(), format="json")

        self.assertEqual(resp.status_code, 400)
        self.assertFalse(ListaMaterialBom.objects.exists())

    def test_superusuario_crea_en_su_propia_empresa(self):
        root = Usuario.objects.create(
            username="ti-root", email="ti-root@acme-ti.test", empresa=self.empresa,
            is_superuser=True, is_staff=True,
        )
        resp = self._client(root).post(
            self.URL_BOM, self._body_bom(empresa=self.otra_empresa.pk), format="json"
        )

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data["empresa"], self.empresa.pk)

    def test_superusuario_no_referencia_variantes_de_otra_empresa(self):
        root = Usuario.objects.create(
            username="ti-root2", email="ti-root2@acme-ti.test", empresa=self.empresa,
            is_superuser=True, is_staff=True,
        )
        resp = self._client(root).post(
            self.URL_BOM, self._body_bom(producto_variante=self.variante_ajena.pk), format="json"
        )

        self.assertEqual(resp.status_code, 400)
        self.assertIn("producto_variante", resp.data)


class ListaMaterialOpsAbiertasTests(_BomTenantBase, TestCase):
    """``lista-material/?producto_variante_id=`` trae ``ops_abiertas`` (EC-1159): las OP
    abiertas cuyos renglones usan ese BOM, también las de muestra."""

    E = OrdenProduccion.EstatusOrdenProduccion

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.sucursal_b = Sucursal.objects.create(empresa=cls.empresa, codigo="CDMX", nombre="Sucursal B")
        cls.admin = Usuario.objects.create(
            username="ti-admin", email="ti-admin@acme-ti.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.superusuario = Usuario.objects.create(
            username="ti-super", email="ti-super@acme-ti.test", empresa=cls.empresa, is_superuser=True,
        )
        # BOM de una muestra dada de alta en catálogo: ligado a las dos variantes.
        cls.bom = ListaMaterialBom.objects.create(
            empresa=cls.empresa, producto_variante=cls.variante, variante_produccion=cls.variante_produccion,
        )
        BomDetalle.objects.create(bom=cls.bom, componente=cls.componente, cantidad=1, unidad=cls.unidad)

    def _op(self, folio, *, bom=None, estatus=None, activo=True, muestra=False, empresa=None, sucursal=None,
            renglones=(True,)):
        """OP con un renglón por cada valor de ``renglones`` (su ``activo``)."""
        op = OrdenProduccion.objects.create(
            empresa=empresa or self.empresa,
            sucursal=sucursal or (self.otra_sucursal if empresa == self.otra_empresa else self.sucursal),
            folio_op=folio, estatus_op=estatus or self.E.PENDIENTE, activo=activo,
        )
        origen = {"variante_produccion": self.variante_produccion} if muestra else {"producto_variante": self.variante}
        for renglon_activo in renglones:
            OrdenProduccionDetalle.objects.create(
                op=op, bom=bom or self.bom, cantidad=1, unidad=self.unidad, activo=renglon_activo, **origen,
            )
        return op

    def _boms(self, usuario=None, variante=None):
        resp = self._client(usuario).get(self.URL_BOM, {"producto_variante_id": (variante or self.variante).pk})
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def _folios(self, **kwargs):
        [bom] = self._boms(**kwargs)
        return [op["folio_op"] for op in bom["ops_abiertas"]]

    def test_lista_las_op_normales_y_de_muestra_por_folio(self):
        muestra = self._op("2026-OP-00047", muestra=True)
        normal = self._op("2026-OP-00046")

        [bom] = self._boms()

        self.assertEqual(bom["ops_abiertas"], [
            {"op_id": normal.pk, "folio_op": "2026-OP-00046"},
            {"op_id": muestra.pk, "folio_op": "2026-OP-00047"},
        ])

    def test_solo_los_estatus_abiertos(self):
        for estatus in self.E:
            self._op(f"OP-{estatus.value}", estatus=estatus)

        self.assertEqual(self._folios(), ["OP-1", "OP-2", "OP-3", "OP-4", "OP-6"])

    def test_excluye_op_y_renglones_inactivos(self):
        self._op("OP-INACTIVA", activo=False)
        self._op("OP-RENGLON-INACTIVO", renglones=(False,))
        self._op("OP-MIXTA", renglones=(False, True))

        self.assertEqual(self._folios(), ["OP-MIXTA"])

    def test_una_op_con_varios_renglones_del_bom_sale_una_vez(self):
        self._op("OP-1", renglones=(True, True))

        self.assertEqual(self._folios(), ["OP-1"])

    def test_bom_sin_op_trae_lista_vacia(self):
        # La OP es de otro BOM.
        self._op("OP-OTRO-BOM", bom=self._bom(variante=self.variante_2))

        [bom] = self._boms()
        self.assertEqual((bom["ops_abiertas"], bom["ops_abiertas_otras_sucursales"]), ([], 0))

    def test_op_de_otra_sucursal_se_cuenta_sin_exponerla(self):
        propia = self._op("OP-A")
        # Dos renglones: la OP se cuenta una vez. Cerradas e inactivas no cuentan.
        ajena = self._op("OP-B", sucursal=self.sucursal_b, renglones=(True, True))
        self._op("OP-B-CERRADA", sucursal=self.sucursal_b, estatus=self.E.COMPLETADO)
        self._op("OP-B-INACTIVA", sucursal=self.sucursal_b, activo=False)

        [bom] = self._boms()

        self.assertEqual(bom["ops_abiertas"], [{"op_id": propia.pk, "folio_op": "OP-A"}])
        self.assertEqual(bom["ops_abiertas_otras_sucursales"], 1)
        # Mismo alcance que el listado de OP.
        _conceder_permisos(self.usuario, self.empresa, ["R-PRODUCCION-OP"])
        self.assertEqual(self._client().get(f"/api/v1/produccion/orden-produccion/{ajena.pk}/").status_code, 404)

    def test_admin_y_superusuario_ven_las_op_de_todas_las_sucursales(self):
        self._op("OP-A")
        self._op("OP-B", sucursal=self.sucursal_b)

        for usuario in (self.admin, self.superusuario):
            with self.subTest(usuario=usuario.username):
                [bom] = self._boms(usuario=usuario)
                self.assertEqual([op["folio_op"] for op in bom["ops_abiertas"]], ["OP-A", "OP-B"])
                self.assertEqual(bom["ops_abiertas_otras_sucursales"], 0)

    def test_nunca_salen_op_de_otra_empresa(self):
        # Renglón inconsistente a propósito: una OP ajena que apunta al BOM propio.
        self._op("OP-AJENA", empresa=self.otra_empresa)
        self._op("OP-PROPIA")

        for usuario in (self.usuario, self.admin, self.superusuario):
            with self.subTest(usuario=usuario.username):
                [bom] = self._boms(usuario=usuario)
                self.assertEqual([op["folio_op"] for op in bom["ops_abiertas"]], ["OP-PROPIA"])
                self.assertEqual(bom["ops_abiertas_otras_sucursales"], 0)
        self._bom_ajeno()
        self.assertEqual(self._boms(variante=self.variante_ajena), [])

    def test_sin_el_filtro_la_respuesta_no_cambia(self):
        self._op("OP-1")
        client = self._client()

        for params in ({}, {"producto_variante_id": ""}):
            with self.subTest(params=params), CaptureQueriesContext(connection) as consultas:
                [bom] = client.get(self.URL_BOM, params).json()
                self.assertEqual(set(bom), ListaMaterialEmpresaTenantTests.CAMPOS_BOM)
            self.assertFalse([q for q in consultas if "ordenes_produccion" in q["sql"]])
        # Tampoco el detalle, aunque lleve el filtro.
        detalle = client.get(f"{self.URL_BOM}{self.bom.pk}/", {"producto_variante_id": self.variante.pk}).json()
        self.assertEqual(set(detalle), ListaMaterialEmpresaTenantTests.CAMPOS_BOM)

    def test_una_sola_consulta_sin_importar_cuantas_op(self):
        client = self._client()
        params = {"producto_variante_id": self.variante.pk}

        def consultas():
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(client.get(self.URL_BOM, params).status_code, 200)
            return len(ctx), len([q for q in ctx if "ordenes_produccion" in q["sql"]])

        with CaptureQueriesContext(connection) as sin_filtro:
            client.get(self.URL_BOM)
        sin_op = consultas()
        for n in range(5):
            self._op(f"OP-{n}", muestra=bool(n % 2), renglones=(True, True))
            self._op(f"OP-B-{n}", sucursal=self.sucursal_b)

        self.assertEqual(sin_op, (len(sin_filtro) + 1, 1))
        self.assertEqual(consultas(), sin_op)


class BomDetalleTenantTests(_BomTenantBase, TestCase):
    """``BomDetalleSerializer``: ``componente`` y ``variante_produccion`` deben
    ser de la empresa del usuario en todos sus consumidores -- anidado en
    ``/lista-material/``, directo en ``/bom-detalle/`` y en el
    ``variante-onboarding`` de pedidos especiales."""

    CAMPOS_DETALLE = {
        "bom_detalle_id", "bom", "variante_produccion", "componente", "cantidad", "unidad",
        "desperdicio", "obligatorio", "observaciones", "activo", "componente_nombre", "unidad_clave",
        # Color de la materia prima (fase 1 MP).
        "componente_variante", "componente_variante_sku", "componente_variante_color",
    }

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.admin = Usuario.objects.create(
            username="ti-admin", email="ti-admin@acme-ti.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente TI")
        cls.pedido = Pedido.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, cliente=cliente, moneda=moneda,
            persona_pagos="Pagos", correo_facturas="pagos@acme.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
            clasificacion="B", fecha_confirmacion=timezone.now(),
        )
        cls.linea_muestra = PedidoDetalle.objects.create(
            pedido=cls.pedido, producto_nombre_externo="Muestra especial", color=cls.color,
        )
        PedidoDetalleTalla.objects.create(pedido_detalle=cls.linea_muestra, talla=cls.talla, cantidad=5)
        cls.url_onboarding = (
            f"/api/v1/produccion/pedidos-especiales/{cls.pedido.pk}/variante-onboarding/"
        )

    # --- anidado en /lista-material/ ---

    def test_bom_create_rechaza_componente_de_otra_empresa(self):
        body = self._body_bom(materia_prima_detalle=[self._insumo(componente=self.componente_ajeno.pk)])
        resp = self._client().post(self.URL_BOM, body, format="json")

        self.assertEqual(resp.status_code, 400)
        self.assertIn("componente", resp.data["materia_prima_detalle"][0])
        self.assertFalse(ListaMaterialBom.objects.exists())
        self.assertFalse(BomDetalle.objects.exists())

    def test_material_repetido_con_la_forma_de_drf(self):
        """#1589: el renglón repetido por su índice (DRF 3.18), no una lista posicional."""
        body = self._body_bom(materia_prima_detalle=[self._insumo(), self._insumo()])
        resp = self._client().post(self.URL_BOM, body, format="json")

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"materia_prima_detalle": {"1": {"componente": [
            "Material repetido (renglón 1); junta las cantidades en un solo renglón."]}}})
        self.assertFalse(ListaMaterialBom.objects.exists())

    def test_bom_create_rechaza_variante_produccion_ajena_en_el_insumo(self):
        body = self._body_bom(
            materia_prima_detalle=[self._insumo(variante_produccion=self.variante_produccion_ajena.pk)]
        )
        resp = self._client().post(self.URL_BOM, body, format="json")

        self.assertEqual(resp.status_code, 400)
        self.assertIn("variante_produccion", resp.data["materia_prima_detalle"][0])
        self.assertFalse(BomDetalle.objects.exists())

    def test_bom_create_acepta_insumos_de_la_propia_empresa(self):
        body = self._body_bom(
            materia_prima_detalle=[
                self._insumo(variante_produccion=self.variante_produccion.pk),
                self._insumo(componente=self.componente_2.pk),
            ]
        )
        resp = self._client().post(self.URL_BOM, body, format="json")

        self.assertEqual(resp.status_code, 201, resp.data)
        detalles = resp.data["materia_prima_detalle"]
        self.assertEqual(set(detalles[0]), self.CAMPOS_DETALLE)
        self.assertEqual(
            {d["componente"] for d in detalles}, {self.componente.pk, self.componente_2.pk}
        )

    def test_bom_create_sobre_bom_existente_rechaza_componente_ajeno(self):
        # Segundo POST de la misma variante: rama de fusión de ``create``.
        bom = self._bom()
        body = self._body_bom(materia_prima_detalle=[self._insumo(componente=self.componente_ajeno.pk)])
        resp = self._client().post(self.URL_BOM, body, format="json")

        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            list(bom.materia_prima_detalle.values_list("componente_id", flat=True)), [self.componente.pk]
        )

    def test_bom_update_rechaza_componente_de_otra_empresa(self):
        bom = self._bom()
        url = f"{self.URL_BOM}{bom.pk}/"
        ajeno = [self._insumo(componente=self.componente_ajeno.pk)]

        patch = self._client().patch(url, {"materia_prima_detalle": ajeno}, format="json")
        put = self._client().put(url, self._body_bom(materia_prima_detalle=ajeno), format="json")

        for resp in (patch, put):
            self.assertEqual(resp.status_code, 400)
            self.assertIn("componente", resp.data["materia_prima_detalle"][0])
        self.assertEqual(
            list(bom.materia_prima_detalle.values_list("componente_id", flat=True)), [self.componente.pk]
        )

    def test_bom_update_acepta_componente_de_la_propia_empresa(self):
        bom = self._bom()
        resp = self._client().patch(
            f"{self.URL_BOM}{bom.pk}/",
            {"materia_prima_detalle": [self._insumo(componente=self.componente_2.pk)]}, format="json",
        )

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(
            list(bom.materia_prima_detalle.values_list("componente_id", flat=True)), [self.componente_2.pk]
        )

    # --- /bom-detalle/ ---

    def test_bom_detalle_create_rechaza_componente_de_otra_empresa(self):
        resp = self._client().post(
            self.URL_BOM_DETALLE, self._insumo(componente=self.componente_ajeno.pk), format="json"
        )

        self.assertEqual(resp.status_code, 400)
        self.assertIn("componente", resp.data)
        self.assertFalse(BomDetalle.objects.exists())

    def test_bom_detalle_update_rechaza_componente_de_otra_empresa(self):
        detalle = self._bom().materia_prima_detalle.get()
        url = f"{self.URL_BOM_DETALLE}{detalle.pk}/"

        patch = self._client().patch(url, {"componente": self.componente_ajeno.pk}, format="json")
        put = self._client().put(url, self._insumo(componente=self.componente_ajeno.pk), format="json")

        for resp in (patch, put):
            self.assertEqual(resp.status_code, 400)
            self.assertIn("componente", resp.data)
        detalle.refresh_from_db()
        self.assertEqual(detalle.componente_id, self.componente.pk)

    def test_bom_detalle_update_rechaza_variante_produccion_de_otra_empresa(self):
        detalle = self._bom().materia_prima_detalle.get()
        resp = self._client().patch(
            f"{self.URL_BOM_DETALLE}{detalle.pk}/",
            {"variante_produccion": self.variante_produccion_ajena.pk}, format="json",
        )

        self.assertEqual(resp.status_code, 400)
        self.assertIn("variante_produccion", resp.data)
        detalle.refresh_from_db()
        self.assertIsNone(detalle.variante_produccion_id)

    def test_bom_detalle_update_acepta_fks_de_la_propia_empresa(self):
        detalle = self._bom().materia_prima_detalle.get()
        url = f"{self.URL_BOM_DETALLE}{detalle.pk}/"

        patch = self._client().patch(
            url,
            {"componente": self.componente_2.pk, "variante_produccion": self.variante_produccion.pk},
            format="json",
        )
        self.assertEqual(patch.status_code, 200, patch.data)
        self.assertEqual(set(patch.data), self.CAMPOS_DETALLE)
        detalle.refresh_from_db()
        self.assertEqual(
            (detalle.componente_id, detalle.variante_produccion_id),
            (self.componente_2.pk, self.variante_produccion.pk),
        )

        put = self._client().put(url, self._insumo(cantidad="4.00"), format="json")
        self.assertEqual(put.status_code, 200, put.data)
        detalle.refresh_from_db()
        self.assertEqual((detalle.componente_id, detalle.cantidad), (self.componente.pk, Decimal("4.00")))

    def test_bom_detalle_de_otra_empresa_responde_404(self):
        detalle = self._bom_ajeno().materia_prima_detalle.get()
        url = f"{self.URL_BOM_DETALLE}{detalle.pk}/"

        self.assertEqual(self._client().get(url).status_code, 404)
        self.assertEqual(
            self._client().patch(url, {"componente": self.componente.pk}, format="json").status_code, 404
        )
        self.assertEqual(self._client().delete(url).status_code, 404)
        detalle.refresh_from_db()
        self.assertEqual(detalle.componente_id, self.componente_ajeno.pk)
        self.assertEqual(self._client().get(self.URL_BOM_DETALLE).data, [])

    def test_superusuario_tampoco_referencia_componentes_de_otra_empresa(self):
        root = Usuario.objects.create(
            username="ti-root3", email="ti-root3@acme-ti.test", empresa=self.empresa,
            is_superuser=True, is_staff=True,
        )
        detalle = self._bom().materia_prima_detalle.get()
        resp = self._client(root).patch(
            f"{self.URL_BOM_DETALLE}{detalle.pk}/", {"componente": self.componente_ajeno.pk}, format="json"
        )

        self.assertEqual(resp.status_code, 400)
        self.assertIn("componente", resp.data)

    # --- sin ``request`` en el contexto ---

    def test_sin_request_en_el_contexto_rechaza_toda_fk_de_empresa(self):
        # Es la garantía en la que se apoya ``variante-onboarding``: si un
        # llamador olvida pasar el contexto, el serializer falla cerrado en vez
        # de aceptar la FK sin validarla. Los datos son de la PROPIA empresa.
        con_request = {"request": SimpleNamespace(user=self.usuario)}
        casos = {
            "componente": self._insumo(),
            "variante_produccion": self._insumo(
                componente=None, variante_produccion=self.variante_produccion.pk
            ),
        }
        for campo, data in casos.items():
            with self.subTest(campo=campo):
                self.assertTrue(BomDetalleSerializer(data=data, context=con_request).is_valid())
                for contexto in ({}, {"request": None}):
                    serializer = BomDetalleSerializer(data=data, context=contexto)
                    self.assertFalse(serializer.is_valid())
                    self.assertEqual(set(serializer.errors), {campo})

    def test_sin_request_en_el_contexto_rechaza_tambien_el_update(self):
        detalle = self._bom().materia_prima_detalle.get()
        serializer = BomDetalleSerializer(
            detalle, data={"componente": self.componente_2.pk}, partial=True
        )

        self.assertFalse(serializer.is_valid())
        self.assertEqual(set(serializer.errors), {"componente"})

    # --- variante-onboarding de pedidos especiales ---

    def _body_onboarding(self, **insumo):
        return {
            "pedido_detalle_id": self.linea_muestra.pk,
            "materia_prima_detalle": [self._insumo(**insumo)],
        }

    def _con_categoria(self):
        from catalogo.models import CategoriaProducto
        from ventas.models import Cotizacion, CotizacionDetalle
        categoria = CategoriaProducto.objects.create(empresa=self.empresa, nombre="Chamarra", codigo="CHA")
        # 766eb3c (#927): una categoría sin tallas configuradas no acepta ninguna.
        categoria.tallas.add(self.talla)
        cotizacion = Cotizacion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.pedido.cliente, estatus=3,
        )
        CotizacionDetalle.objects.create(
            cotizacion=cotizacion, producto_nombre_externo="Muestra especial", categoria_producto=categoria,
        )
        Pedido.objects.filter(pk=self.pedido.pk).update(cotizacion=cotizacion)
        return categoria

    def test_detalle_trae_categoria_y_prefijo_de_sku(self):
        self._con_categoria()
        resp = self._client(self.admin).get(f"/api/v1/produccion/pedidos-especiales/{self.pedido.pk}/")
        (linea,) = resp.data["detalles"]
        self.assertEqual(linea["categoria_producto"]["nombre"], "Chamarra")
        self.assertEqual(linea["sku_prefijo"], f"MP{self.linea_muestra.pk}")
        self.assertTrue(linea["tallas"][0]["sku_siguiente"].startswith(f"MP{self.linea_muestra.pk}-"))

    def test_variante_onboarding_alta_catalogo_crea_producto_y_variantes(self):
        categoria = self._con_categoria()
        body = {**self._body_onboarding(), "alta_catalogo": True}
        resp = self._client(self.admin).post(self.url_onboarding, body, format="json")
        self.assertEqual(resp.status_code, 201, resp.data)
        producto = Producto.objects.get(categoria_producto=categoria)
        self.assertEqual(producto.codigo, "CHA00")
        variante = ProductoVariante.objects.get(producto=producto)
        self.assertEqual(resp.data[0]["sku_catalogo"], variante.sku)
        self.assertTrue(resp.data[0]["aplica_catalogo"])

    def test_variante_onboarding_alta_catalogo_liga_el_bom_al_sku_de_catalogo(self):
        self._con_categoria()
        body = {**self._body_onboarding(), "alta_catalogo": True}
        resp = self._client(self.admin).post(self.url_onboarding, body, format="json")
        self.assertEqual(resp.status_code, 201, resp.data)
        for vpp in VarianteProductoProduccion.objects.filter(pedido_detalle=self.linea_muestra):
            bom = ListaMaterialBom.objects.get(variante_produccion=vpp)
            self.assertEqual(bom.producto_variante.sku, f"CHA00-{vpp.color.codigo}-{vpp.talla.nombre}".upper())

    def test_alta_catalogo_de_sku_ya_generados(self):
        categoria = self._con_categoria()
        resp = self._client(self.admin).post(self.url_onboarding, self._body_onboarding(), format="json")
        self.assertEqual(resp.status_code, 201, resp.data)
        url = f"/api/v1/produccion/pedidos-especiales/{self.pedido.pk}/alta-catalogo/"
        resp = self._client(self.admin).post(url, {"pedido_detalle_id": self.linea_muestra.pk}, format="json")
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertTrue(all(v["aplica_catalogo"] and v["sku_catalogo"] for v in resp.data))
        self.assertEqual(Producto.objects.filter(categoria_producto=categoria).count(), 1)
        self.assertFalse(ListaMaterialBom.objects.filter(
            variante_produccion__pedido_detalle=self.linea_muestra, producto_variante__isnull=True
        ).exists())
        # El detalle ya lo dice por talla (#767).
        detalle = self._client(self.admin).get(f"/api/v1/produccion/pedidos-especiales/{self.pedido.pk}/")
        talla = detalle.data["detalles"][0]["tallas"][0]
        self.assertTrue(talla["aplica_catalogo"])
        self.assertEqual(talla["sku_catalogo"], resp.data[0]["sku_catalogo"])
        # Sin pendientes: 400.
        resp = self._client(self.admin).post(url, {"pedido_detalle_id": self.linea_muestra.pk}, format="json")
        self.assertEqual(resp.status_code, 400, resp.data)

    def test_alta_catalogo_sin_categoria_es_400(self):
        self._client(self.admin).post(self.url_onboarding, self._body_onboarding(), format="json")
        url = f"/api/v1/produccion/pedidos-especiales/{self.pedido.pk}/alta-catalogo/"
        resp = self._client(self.admin).post(url, {"pedido_detalle_id": self.linea_muestra.pk}, format="json")
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("alta_catalogo", resp.data)
        self.assertFalse(Producto.objects.filter(variantes__isnull=False, categoria_producto__isnull=False).exists())

    def _alta_catalogo(self):
        url = f"/api/v1/produccion/pedidos-especiales/{self.pedido.pk}/alta-catalogo/"
        return self._client(self.admin).post(url, {"pedido_detalle_id": self.linea_muestra.pk}, format="json")

    def test_alta_catalogo_pedido_cancelado_es_400(self):
        self._con_categoria()
        self._client(self.admin).post(self.url_onboarding, self._body_onboarding(), format="json")
        Pedido.objects.filter(pk=self.pedido.pk).update(estatus=Pedido.ESTATUS_CANCELADO)
        resp = self._alta_catalogo()
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("pedido", resp.data)
        detalle = self._client(self.admin).get(f"/api/v1/produccion/pedidos-especiales/{self.pedido.pk}/")
        self.assertEqual(detalle.data["estatus"], Pedido.ESTATUS_CANCELADO)

    def test_alta_catalogo_ignora_variantes_inactivas(self):
        self._con_categoria()
        self._client(self.admin).post(self.url_onboarding, self._body_onboarding(), format="json")
        VarianteProductoProduccion.objects.filter(pedido_detalle=self.linea_muestra).update(activo=False)
        resp = self._alta_catalogo()
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("pedido_detalle_id", resp.data)

    def test_detalle_no_ofrece_talla_con_variante_inactiva(self):
        # ``variante-onboarding`` no la regenera (#788): el detalle no la marca pendiente.
        self._client(self.admin).post(self.url_onboarding, self._body_onboarding(), format="json")
        VarianteProductoProduccion.objects.filter(pedido_detalle=self.linea_muestra).update(activo=False)
        resp = self._client(self.admin).get(f"/api/v1/produccion/pedidos-especiales/{self.pedido.pk}/")
        tallas = resp.data["detalles"][0]["tallas"]
        self.assertTrue(all(t["sku_siguiente"] is None for t in tallas if t["cantidad"]))

    def test_alta_catalogo_linea_sin_categoria_la_toma_del_body(self):
        from catalogo.models import CategoriaProducto
        categoria = CategoriaProducto.objects.create(empresa=self.empresa, nombre="Camisola", codigo="CMS")
        categoria.tallas.add(self.talla)
        self._client(self.admin).post(self.url_onboarding, self._body_onboarding(), format="json")
        url = f"/api/v1/produccion/pedidos-especiales/{self.pedido.pk}/alta-catalogo/"
        body = {"pedido_detalle_id": self.linea_muestra.pk, "categoria_producto": categoria.pk}
        resp = self._client(self.admin).post(url, body, format="json")
        self.assertEqual(resp.status_code, 201, resp.data)
        self.linea_muestra.refresh_from_db()
        self.assertEqual(self.linea_muestra.categoria_producto_id, categoria.pk)
        self.assertTrue(Producto.objects.filter(categoria_producto=categoria).exists())

    def test_alta_catalogo_categoria_inactiva_es_400(self):
        categoria = self._con_categoria()
        categoria.activo = False
        categoria.save(update_fields=["activo"])
        self._client(self.admin).post(self.url_onboarding, self._body_onboarding(), format="json")
        resp = self._alta_catalogo()
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("inactiva", str(resp.data["alta_catalogo"]))

    def test_alta_catalogo_sku_ganado_por_otra_alta_es_400(self):
        self._con_categoria()
        self._client(self.admin).post(self.url_onboarding, self._body_onboarding(), format="json")
        vpp = VarianteProductoProduccion.objects.filter(pedido_detalle=self.linea_muestra).first()
        ProductoVariante.objects.create(
            producto=self.producto, empresa=self.empresa, color=vpp.color, talla=vpp.talla,
            sku=f"CHA00-{vpp.color.codigo}-{vpp.talla.nombre}".upper(), precio_base="1",
        )
        # El ``exists`` previo no la ve (la otra alta todavía no confirmaba): manda el INSERT.
        # Solo se finge esa verificación (``filter(empresa=, sku=)``): el resto de
        # consultas a ``ProductoVariante`` (p. ej. los contadores de tallas del
        # ``get_queryset`` de pedidos especiales, de6a730) siguen siendo reales.
        sin_choque = mock.Mock(exists=mock.Mock(return_value=False))
        filtro_real = ProductoVariante.objects.filter

        def filtro(*args, **kwargs):
            if not args and set(kwargs) == {"empresa", "sku"}:
                return sin_choque
            return filtro_real(*args, **kwargs)

        with mock.patch.object(ProductoVariante.objects, "filter", side_effect=filtro):
            resp = self._alta_catalogo()
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("ya existe", str(resp.data["alta_catalogo"]))

    def test_variante_onboarding_alta_catalogo_sin_categoria_es_400(self):
        body = {**self._body_onboarding(), "alta_catalogo": True}
        resp = self._client(self.admin).post(self.url_onboarding, body, format="json")
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("alta_catalogo", resp.data)
        self.assertFalse(VarianteProductoProduccion.objects.filter(pedido_detalle=self.linea_muestra).exists())

    def test_variante_onboarding_rechaza_componente_de_otra_empresa(self):
        resp = self._client(self.admin).post(
            self.url_onboarding, self._body_onboarding(componente=self.componente_ajeno.pk), format="json"
        )

        self.assertEqual(resp.status_code, 400)
        self.assertIn("componente", resp.data["materia_prima_detalle"][0])
        self.assertFalse(VarianteProductoProduccion.objects.filter(pedido_detalle=self.linea_muestra).exists())
        self.assertFalse(BomDetalle.objects.exists())

    def test_variante_onboarding_rechaza_variante_produccion_ajena_en_el_insumo(self):
        resp = self._client(self.admin).post(
            self.url_onboarding,
            self._body_onboarding(variante_produccion=self.variante_produccion_ajena.pk), format="json",
        )

        self.assertEqual(resp.status_code, 400)
        self.assertIn("variante_produccion", resp.data["materia_prima_detalle"][0])
        self.assertFalse(VarianteProductoProduccion.objects.filter(pedido_detalle=self.linea_muestra).exists())

    def test_variante_onboarding_con_componente_propio_conserva_el_shape(self):
        resp = self._client(self.admin).post(self.url_onboarding, self._body_onboarding(), format="json")

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(len(resp.data), 1)
        self.assertEqual(
            set(resp.data[0]), {"id", "sku", "nombre", "talla_nombre", "aplica_catalogo", "sku_catalogo", "pedido_detalle"}
        )
        variante = VarianteProductoProduccion.objects.get(pk=resp.data[0]["id"])
        self.assertEqual(variante.empresa_id, self.empresa.pk)
        detalle = BomDetalle.objects.get(bom__variante_produccion=variante)
        self.assertEqual(
            (detalle.bom.empresa_id, detalle.componente_id, detalle.variante_produccion_id),
            (self.empresa.pk, self.componente.pk, variante.pk),
        )


class OrdenProduccionDetalleTenantTests(_BomTenantBase, TestCase):
    """Renglones de ``/orden-produccion/``: ``pedido_detalle`` y
    ``producto_variante_id`` deben ser de la empresa del usuario y, si la OP
    tiene ``pedido``, el ``pedido_detalle`` debe ser de ESE pedido. Sin
    ``pedido`` en la OP sólo se exige la empresa."""

    URL = "/api/v1/produccion/orden-produccion/"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        SerieFolio.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal,
            tipo_documento="ORDEN_PRODUCCION", serie="OP",
        )
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente TI")
        cls.cliente_ajeno = Cliente.objects.create(empresa=cls.otra_empresa, nombre="Cliente ajeno")

        cls.bom = ListaMaterialBom.objects.create(empresa=cls.empresa, producto_variante=cls.variante)
        BomDetalle.objects.create(bom=cls.bom, componente=cls.componente, cantidad=1, unidad=cls.unidad)
        # BOM "legado" de la propia empresa colgado de una variante AJENA: es el
        # caso en que el lookup de BOM por empresa NO frena la variante ajena.
        bom_legado = ListaMaterialBom.objects.create(empresa=cls.empresa, producto_variante=cls.variante_ajena)
        BomDetalle.objects.create(bom=bom_legado, componente=cls.componente, cantidad=1, unidad=cls.unidad)
        almacen = Almacen.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, codigo="ALM-TI", nombre="Principal",
        )
        cls.existencia = Existencia.objects.create(almacen=almacen, producto=cls.componente, cantidad=100)

        cls.pedido, cls.linea = cls._pedido_muestra(cls.empresa, cls.sucursal, cls.cliente)
        cls.otro_pedido, cls.linea_otro_pedido = cls._pedido_muestra(cls.empresa, cls.sucursal, cls.cliente)
        cls.pedido_ajeno, cls.linea_ajena = cls._pedido_muestra(
            cls.otra_empresa, cls.otra_sucursal, cls.cliente_ajeno
        )
        # EC-870 (b70ee1a): editar y dar de baja la OP exige estos permisos; el
        # aislamiento por empresa se prueba con un usuario que sí los tiene.
        # #1133: leer la OP (detalle y ``onboarding``) exige R-PRODUCCION-OP.
        # EC-899: crear exige C-PRODUCCION-OP; 58f2fedb: el DELETE (cancelar) exige
        # además el departamento Producción.
        _conceder_permisos(
            cls.usuario, cls.empresa, ["R-PRODUCCION-OP", "C-PRODUCCION-OP", "E-PRODUCCION-OP", "D-PRODUCCION-OP"],
        )
        _departamento_produccion(cls.usuario, cls.empresa)

    @classmethod
    def _pedido_muestra(cls, empresa, sucursal, cliente):
        pedido = Pedido.objects.create(
            empresa=empresa, sucursal=sucursal, cliente=cliente, moneda=cls.moneda,
            persona_pagos="Pagos", correo_facturas="pagos@acme.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
            clasificacion="B", fecha_confirmacion=timezone.now(),
        )
        return pedido, PedidoDetalle.objects.create(pedido=pedido, producto_nombre_externo="Muestra")

    def _body(self, pedido=None, **linea):
        body = {
            "orden_produccion_detalle": [
                {
                    "producto_variante_id": self.variante.pk, "cantidad": "3.00",
                    "unidad": self.unidad.pk, **linea,
                }
            ],
        }
        if pedido is not None:
            body["pedido"] = pedido.pk
        return body

    def _error_linea(self, resp, campo):
        # #1589: forma de DRF 3.18, solo los renglones con error por su índice (entero en
        # ``resp.data``, ``"0"`` en el JSON), igual en las validaciones de DRF y en las manuales.
        self.assertEqual(resp.status_code, 400, resp.data)
        errores = resp.data["orden_produccion_detalle"]
        self.assertIsInstance(errores, dict)
        self.assertEqual(list(errores), [0])
        (renglon,) = errores.values()
        self.assertIn(campo, renglon)
        return renglon[campo]

    def _sin_efectos(self):
        self.assertFalse(OrdenProduccion.objects.exists())
        self.existencia.refresh_from_db()
        self.assertEqual(self.existencia.cantidad, 100)

    def _op(self, pedido=None):
        return OrdenProduccion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pedido=pedido, folio_op=f"OP-TI-{pedido}",
        )

    # --- create ---

    def test_create_sin_pedido_detalle_conserva_el_shape(self):
        resp = _alta_op(self.usuario).post(self.URL, self._body(), format="json")

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(
            set(resp.data),
            {"msg", "op_id", "folio_op", "consumo_produccion_id", "movimiento_inventario_id", "movimiento_id"},
        )

    def test_create_con_pedido_y_su_propio_renglon(self):
        resp = _alta_op(self.usuario).post(
            self.URL, self._body(self.pedido, pedido_detalle=self.linea.pk), format="json"
        )

        self.assertEqual(resp.status_code, 201, resp.data)
        detalle = OrdenProduccionDetalle.objects.get(op_id=resp.data["op_id"])
        self.assertEqual(detalle.pedido_detalle_id, self.linea.pk)

    def test_create_sin_pedido_rechaza_renglon_de_un_pedido(self):
        # OP sin ``pedido`` + línea con ``pedido_detalle`` de la propia empresa: se
        # rechaza (#1178, 1a3a8f93); bloqueaba el pedido en Mesa de Control sin que
        # la OP apareciera en él.
        resp = _alta_op(self.usuario).post(self.URL, self._body(pedido_detalle=self.linea.pk), format="json")

        self.assertIn("liga la orden de producción a ese pedido", str(self._error_linea(resp, "pedido_detalle")))
        self._sin_efectos()

    def test_create_sin_pedido_rechaza_renglon_de_otra_empresa(self):
        resp = _alta_op(self.usuario).post(self.URL, self._body(pedido_detalle=self.linea_ajena.pk), format="json")

        self._error_linea(resp, "pedido_detalle")
        self._sin_efectos()

    def test_create_con_pedido_rechaza_renglon_de_otra_empresa(self):
        resp = _alta_op(self.usuario).post(
            self.URL, self._body(self.pedido, pedido_detalle=self.linea_ajena.pk), format="json"
        )

        self._error_linea(resp, "pedido_detalle")
        self._sin_efectos()

    def test_create_con_pedido_rechaza_renglon_de_otro_pedido(self):
        resp = _alta_op(self.usuario).post(
            self.URL, self._body(self.pedido, pedido_detalle=self.linea_otro_pedido.pk), format="json"
        )

        self._error_linea(resp, "pedido_detalle")
        self._sin_efectos()

    def test_pedido_detalle_ajeno_e_inexistente_responden_igual(self):
        inexistente_pk = self.linea_ajena.pk + 999
        ajeno = _alta_op(self.usuario).post(self.URL, self._body(pedido_detalle=self.linea_ajena.pk), format="json")
        inexistente = _alta_op(self.usuario).post(self.URL, self._body(pedido_detalle=inexistente_pk), format="json")

        self.assertEqual(
            str(self._error_linea(ajeno, "pedido_detalle")[0]).replace(str(self.linea_ajena.pk), "X"),
            str(self._error_linea(inexistente, "pedido_detalle")[0]).replace(str(inexistente_pk), "X"),
        )

    def test_create_rechaza_producto_variante_de_otra_empresa(self):
        # Pasa el lookup de BOM (hay un BOM propio colgado de la variante
        # ajena): la validación explícita es la única barrera.
        resp = _alta_op(self.usuario).post(
            self.URL, self._body(producto_variante_id=self.variante_ajena.pk), format="json"
        )

        self._error_linea(resp, "producto_variante_id")
        self._sin_efectos()

    def test_alta_manual_y_onboarding_post_estan_deshabilitados(self):
        # 4212036d: toda OP nace de ``pre-ordenes/{id}/crear-op/``. El POST directo
        # responde 405 y el de ``onboarding/`` (solo GET) tampoco crea nada: 405, ya no
        # el 403 de ``LecturaPorCodigo`` (#1505). Las reglas de alta se prueban arriba
        # por ``_crear_op_desde_request``.
        resp = self._client().post(self.URL, self._body(self.pedido, pedido_detalle=self.linea.pk), format="json")
        self.assertEqual(resp.status_code, 405, resp.data)
        self.assertIn("pre-ordenes/{id}/crear-op/", str(resp.data["detail"]))
        resp = self._client().post(f"{self.URL}onboarding/", self._body(self.pedido), format="json")
        self.assertEqual(resp.status_code, 405, resp.data)
        self._sin_efectos()

    def test_superusuario_tampoco_referencia_fks_de_otra_empresa(self):
        root = Usuario.objects.create(
            username="ti-root4", email="ti-root4@acme-ti.test", empresa=self.empresa,
            sucursal_default=self.sucursal, is_superuser=True, is_staff=True,
        )
        ajeno = _alta_op(root).post(self.URL, self._body(pedido_detalle=self.linea_ajena.pk), format="json")
        variante = _alta_op(root).post(
            self.URL, self._body(producto_variante_id=self.variante_ajena.pk), format="json"
        )

        self._error_linea(ajeno, "pedido_detalle")
        self._error_linea(variante, "producto_variante_id")
        self._sin_efectos()

    # --- update ---

    def test_patch_rechaza_renglon_de_otra_empresa(self):
        op = self._op()
        resp = self._client().patch(
            f"{self.URL}{op.pk}/", self._body(pedido_detalle=self.linea_ajena.pk), format="json"
        )

        self._error_linea(resp, "pedido_detalle")
        self.assertFalse(OrdenProduccionDetalle.objects.filter(op=op).exists())

    def test_patch_rechaza_producto_variante_de_otra_empresa(self):
        op = self._op()
        resp = self._client().patch(
            f"{self.URL}{op.pk}/", self._body(producto_variante_id=self.variante_ajena.pk), format="json"
        )

        self._error_linea(resp, "producto_variante_id")
        self.assertFalse(OrdenProduccionDetalle.objects.filter(op=op).exists())

    def test_put_rechaza_renglon_de_otra_empresa(self):
        op = self._op()
        resp = self._client().put(
            f"{self.URL}{op.pk}/", self._body(pedido_detalle=self.linea_ajena.pk), format="json"
        )

        self._error_linea(resp, "pedido_detalle")
        self.assertFalse(OrdenProduccionDetalle.objects.filter(op=op).exists())

    def test_patch_rechaza_renglon_de_otro_pedido_usando_el_pedido_de_la_op(self):
        # El ``pedido`` no viene en el PATCH: se compara contra el de la instancia.
        op = self._op(self.pedido)
        resp = self._client().patch(
            f"{self.URL}{op.pk}/", self._body(pedido_detalle=self.linea_otro_pedido.pk), format="json"
        )

        self._error_linea(resp, "pedido_detalle")
        self.assertFalse(OrdenProduccionDetalle.objects.filter(op=op).exists())

    def test_patch_de_encabezado_en_la_propia_empresa_sigue_funcionando(self):
        op = self._op(self.pedido)
        resp = self._client().patch(f"{self.URL}{op.pk}/", {"prioridad": 4}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual((resp.data["prioridad"], resp.data["pedido"]), (4, self.pedido.pk))
        self.assertEqual(resp.data["empresa"], self.empresa.pk)

    def test_op_de_otra_empresa_responde_404(self):
        ajena = OrdenProduccion.objects.create(
            empresa=self.otra_empresa, sucursal=self.otra_sucursal, folio_op="OP-TI-AJENA",
        )
        url = f"{self.URL}{ajena.pk}/"

        self.assertEqual(self._client().get(url).status_code, 404)
        self.assertEqual(self._client().patch(url, {"prioridad": 9}, format="json").status_code, 404)
        self.assertEqual(self._client().delete(url).status_code, 404)
        ajena.refresh_from_db()
        self.assertEqual(ajena.prioridad, 1)

    def test_sin_permisos_de_op_no_edita_ni_da_de_baja(self):
        # EC-870: sin ``E-/D-PRODUCCION-OP`` no se edita ni se da de baja una OP
        # de la propia empresa (403). La OP de otra empresa con permisos es 404
        # (``test_op_de_otra_empresa_responde_404``).
        sin_permisos = Usuario.objects.create(
            username="ti-sin-op", email="ti-sin-op@acme-ti.test", empresa=self.empresa,
            sucursal_default=self.sucursal,
        )
        propia = self._op(self.pedido)
        cliente = self._client(sin_permisos)

        self.assertEqual(cliente.patch(f"{self.URL}{propia.pk}/", {"prioridad": 4}, format="json").status_code, 403)
        self.assertEqual(cliente.delete(f"{self.URL}{propia.pk}/").status_code, 403)
        propia.refresh_from_db()
        self.assertEqual(propia.prioridad, 1)
        self.assertNotEqual(propia.estatus_op, OrdenProduccion.EstatusOrdenProduccion.CANCELADO)

    def test_validar_renglones_no_consulta_el_pedido_por_renglon(self):
        # Por renglón: variante, unidad y ``pedido_detalle`` (con su pedido en
        # el mismo JOIN). Antes eran 4: la empresa del pedido salía de una
        # consulta perezosa adicional por renglón.
        self.usuario.empresa  # ya cargada, como en un request real
        renglon = self._body(pedido_detalle=self.linea.pk)["orden_produccion_detalle"][0]

        def consultas(n):
            # Con su pedido: sin él, un renglón de pedido se rechaza (#1178).
            serializer = OrdenProduccionSerializer(
                data={"pedido": self.pedido.pk, "orden_produccion_detalle": [renglon] * n},
                context={"request": SimpleNamespace(user=self.usuario)},
            )
            with CaptureQueriesContext(connection) as ctx:
                self.assertTrue(serializer.is_valid(), serializer.errors)
            return len(ctx)

        self.assertEqual(consultas(4) - consultas(1), 3 * 3)

    # --- cambio de ``pedido`` con renglones ya guardados ---

    def _op_con_renglon(self, pedido=None, pedido_detalle=None):
        op = self._op(pedido)
        OrdenProduccionDetalle.objects.create(
            op=op, bom=self.bom, cantidad=1, unidad=self.unidad,
            producto_variante=self.variante, pedido_detalle=pedido_detalle,
        )
        return op

    def test_patch_de_pedido_rechaza_si_un_renglon_guardado_es_de_otro_pedido(self):
        # Evasión en dos pasos: OP sin pedido con renglón de ``pedido`` y luego
        # PATCH que la liga a ``otro_pedido``.
        op = self._op_con_renglon(pedido_detalle=self.linea)
        resp = self._client().patch(f"{self.URL}{op.pk}/", {"pedido": self.otro_pedido.pk}, format="json")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("pedido", resp.data)
        op.refresh_from_db()
        self.assertIsNone(op.pedido_id)

    def test_patch_que_cambia_de_pedido_rechaza_renglones_del_pedido_anterior(self):
        op = self._op_con_renglon(pedido=self.pedido, pedido_detalle=self.linea)
        resp = self._client().patch(f"{self.URL}{op.pk}/", {"pedido": self.otro_pedido.pk}, format="json")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("pedido", resp.data)
        op.refresh_from_db()
        self.assertEqual(op.pedido_id, self.pedido.pk)

    def test_put_de_pedido_rechaza_si_un_renglon_guardado_es_de_otro_pedido(self):
        op = self._op_con_renglon(pedido_detalle=self.linea)
        resp = self._client().put(f"{self.URL}{op.pk}/", self._body(self.otro_pedido), format="json")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("pedido", resp.data)
        op.refresh_from_db()
        self.assertIsNone(op.pedido_id)

    def test_patch_de_pedido_valido_con_renglones_de_ese_pedido(self):
        op = self._op_con_renglon(pedido_detalle=self.linea)
        resp = self._client().patch(f"{self.URL}{op.pk}/", {"pedido": self.pedido.pk}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        op.refresh_from_db()
        self.assertEqual(op.pedido_id, self.pedido.pk)

    def test_patch_de_pedido_ignora_renglones_sin_pedido_detalle(self):
        op = self._op_con_renglon()
        resp = self._client().patch(f"{self.URL}{op.pk}/", {"pedido": self.otro_pedido.pk}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)

    def test_patch_que_quita_el_pedido_no_exige_nada_a_los_renglones(self):
        op = self._op_con_renglon(pedido=self.pedido, pedido_detalle=self.linea)
        resp = self._client().patch(f"{self.URL}{op.pk}/", {"pedido": None}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        op.refresh_from_db()
        self.assertIsNone(op.pedido_id)

    def test_patch_sin_cambiar_el_pedido_no_revisa_renglones_guardados(self):
        # Sólo se revisa al fijar o cambiar ``pedido``: un PATCH de otro campo
        # no se bloquea por renglones heredados.
        op = self._op_con_renglon(pedido=self.pedido, pedido_detalle=self.linea_otro_pedido)
        resp = self._client().patch(
            f"{self.URL}{op.pk}/", {"pedido": self.pedido.pk, "prioridad": 3}, format="json"
        )

        self.assertEqual(resp.status_code, 200, resp.data)

    def test_patch_sin_pedido_en_el_body_no_revisa_renglones_guardados(self):
        op = self._op_con_renglon(pedido=self.pedido, pedido_detalle=self.linea_otro_pedido)
        resp = self._client().patch(f"{self.URL}{op.pk}/", {"prioridad": 3}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        op.refresh_from_db()
        self.assertEqual(op.prioridad, 3)

    # --- varios pedidos: cambiar el conjunto ``pedidos_ids`` también revisa ---

    def _op_con_pedidos(self, pedidos, pedido_detalle):
        from produccion.models import OrdenProduccionPedido

        op = self._op_con_renglon(pedido=pedidos[0], pedido_detalle=pedido_detalle)
        for pedido in pedidos:
            OrdenProduccionPedido.objects.create(op=op, pedido=pedido)
        return op

    def _pedidos_ligados(self, op):
        return set(op.op_pedidos.values_list("pedido_id", flat=True))

    def test_reducir_pedidos_ids_rechaza_renglones_del_pedido_que_se_quita(self):
        op = self._op_con_pedidos([self.pedido, self.otro_pedido], self.linea_otro_pedido)
        resp = self._client().patch(f"{self.URL}{op.pk}/", {"pedidos_ids": [self.pedido.pk]}, format="json")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("pedido", resp.data)
        self.assertEqual(self._pedidos_ligados(op), {self.pedido.pk, self.otro_pedido.pk})

    def test_cambiar_pedidos_ids_rechaza_renglones_del_pedido_que_sale(self):
        tercero, _ = self._pedido_muestra(self.empresa, self.sucursal, self.cliente)
        op = self._op_con_pedidos([self.pedido, self.otro_pedido], self.linea_otro_pedido)
        resp = self._client().patch(
            f"{self.URL}{op.pk}/", {"pedidos_ids": [self.pedido.pk, tercero.pk]}, format="json"
        )

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("pedido", resp.data)
        self.assertEqual(self._pedidos_ligados(op), {self.pedido.pk, self.otro_pedido.pk})

    def test_mismos_pedidos_ids_no_revisa_renglones_guardados(self):
        # Renglón heredado de un pedido que la OP no tiene: reenviar el mismo
        # conjunto no es un cambio y no bloquea la edición del encabezado.
        op = self._op_con_pedidos([self.pedido], self.linea_otro_pedido)
        resp = self._client().patch(
            f"{self.URL}{op.pk}/", {"pedidos_ids": [self.pedido.pk], "prioridad": 2}, format="json"
        )

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(self._pedidos_ligados(op), {self.pedido.pk})

    def test_ampliar_pedidos_ids_acepta_renglones_de_los_pedidos_ligados(self):
        op = self._op_con_pedidos([self.pedido], self.linea)
        resp = self._client().patch(
            f"{self.URL}{op.pk}/", {"pedidos_ids": [self.pedido.pk, self.otro_pedido.pk]}, format="json"
        )

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(self._pedidos_ligados(op), {self.pedido.pk, self.otro_pedido.pk})

    # --- ruta_produccion (FK de encabezado con empresa propia) ---

    def test_ruta_produccion_de_otra_empresa_se_rechaza_en_create_y_patch(self):
        ruta_ajena = RutaProduccion.objects.create(empresa=self.otra_empresa, producto=self.producto_ajeno)
        op = self._op()

        create = _alta_op(self.usuario).post(
            self.URL, {**self._body(), "ruta_produccion": ruta_ajena.pk}, format="json"
        )
        patch = self._client().patch(
            f"{self.URL}{op.pk}/", {"ruta_produccion": ruta_ajena.pk}, format="json"
        )

        for resp in (create, patch):
            self.assertEqual(resp.status_code, 400, resp.data)
            self.assertIn("ruta_produccion", resp.data)
        op.refresh_from_db()
        self.assertIsNone(op.ruta_produccion_id)
        self.assertEqual(OrdenProduccion.objects.count(), 1)

    def test_ruta_produccion_de_la_propia_empresa_se_acepta(self):
        ruta = RutaProduccion.objects.create(empresa=self.empresa, producto=self.producto)
        op = self._op()

        resp = self._client().patch(f"{self.URL}{op.pk}/", {"ruta_produccion": ruta.pk}, format="json")

        self.assertEqual(resp.status_code, 200, resp.data)
        op.refresh_from_db()
        self.assertEqual(op.ruta_produccion_id, ruta.pk)


class _RegistrosDeOPTenantBase(_BomTenantBase):
    """Fixture para los recursos que cuelgan de una OP (``consumo`` y
    ``producto-terminado-entradas``): una OP, un almacén y una ubicación por
    empresa, más una existencia propia para vigilar efectos secundarios."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.op = OrdenProduccion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, folio_op="OP-TI-PROPIA",
        )
        cls.op_ajena = OrdenProduccion.objects.create(
            empresa=cls.otra_empresa, sucursal=cls.otra_sucursal, folio_op="OP-TI-AJENA",
        )
        cls.almacen = Almacen.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, codigo="ALM-TI", nombre="Principal",
        )
        cls.ubicacion = Ubicacion.objects.create(almacen=cls.almacen, pasillo="1")
        cls.almacen_ajeno = Almacen.objects.create(
            empresa=cls.otra_empresa, sucursal=cls.otra_sucursal, codigo="ALM-AJ", nombre="Ajeno",
        )
        cls.ubicacion_ajena = Ubicacion.objects.create(almacen=cls.almacen_ajeno, pasillo="9")
        cls.existencia = Existencia.objects.create(
            almacen=cls.almacen, producto=cls.componente, cantidad=100,
        )
        cls.sin_empresa = Usuario.objects.create(username="ti-se2", email="ti-se2@nowhere.test")
        cls.root = Usuario.objects.create(
            username="ti-root5", email="ti-root5@acme-ti.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_superuser=True, is_staff=True,
        )

    def _sin_efectos_secundarios(self):
        """Un request rechazado no mueve inventario ni toca las OPs."""
        self.existencia.refresh_from_db()
        self.assertEqual(self.existencia.cantidad, 100)
        self.assertFalse(MovimientoInventario.objects.exists())
        for op in (self.op, self.op_ajena):
            antes = (op.estatus_op, op.cerrar_orden, op.activo, op.fecha_fin)
            op.refresh_from_db()
            self.assertEqual((op.estatus_op, op.cerrar_orden, op.activo, op.fecha_fin), antes)

    def _mismo_mensaje_que_inexistente(self, campo, pk_ajeno, body_con):
        inexistente_pk = pk_ajeno + 999
        ajeno = self._client().post(self.URL, body_con(pk_ajeno), format="json")
        inexistente = self._client().post(self.URL, body_con(inexistente_pk), format="json")
        self.assertEqual((ajeno.status_code, inexistente.status_code), (400, 400))
        self.assertEqual(
            str(ajeno.data[campo][0]).replace(str(pk_ajeno), "X"),
            str(inexistente.data[campo][0]).replace(str(inexistente_pk), "X"),
        )


class ConsumoProduccionTenantTests(_RegistrosDeOPTenantBase, TestCase):
    """``/produccion/consumo/`` (sólo GET y POST): ``op`` debe ser de la empresa
    del usuario y todo registro ajeno responde 404, acciones incluidas."""

    URL = "/api/v1/produccion/consumo/"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        # EC-880: el alta pasa por ``_require_produccion``; un admin de la
        # empresa lo cumple sin depender del catálogo de roles.
        cls.admin = Usuario.objects.create(
            username="ti-admin-consumo", email="ti-admin-consumo@acme-ti.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )

    def setUp(self):
        self.consumo = ConsumoProduccion.objects.create(op=self.op)
        self.consumo_ajeno = ConsumoProduccion.objects.create(op=self.op_ajena)

    def test_create_sin_permiso_de_produccion_se_rechaza(self):
        """EC-880: un usuario de la empresa sin el departamento Producción (ni
        admin ni superusuario) ya no crea encabezados de consumo."""
        resp = self._client().post(self.URL, {"op": self.op.pk}, format="json")

        self.assertEqual(resp.status_code, 400)
        self.assertIn("permiso", resp.data)
        self.assertEqual(ConsumoProduccion.objects.count(), 2)

    def test_create_con_departamento_produccion_se_permite(self):
        """EC-880: el uso real del gate es un operador sin admin ni superusuario
        con un rol del departamento Producción en su empresa."""
        from seguridad.models import Rol, UsuarioRol
        from seguridad.role_identity import CLAVE_DEPARTAMENTO_PRODUCCION
        operador = Usuario.objects.create(
            username="ti-prod-consumo", email="ti-prod-consumo@acme-ti.test", empresa=self.empresa,
            sucursal_default=self.sucursal,
        )
        rol = Rol.objects.create(
            empresa=self.empresa, codigo="PRODUCCION-TI", nombre="Producción",
            clave_departamento=CLAVE_DEPARTAMENTO_PRODUCCION,
        )
        UsuarioRol.objects.create(usuario=operador, rol=rol, empresa=self.empresa)

        resp = self._client(operador).post(self.URL, {"op": self.op.pk}, format="json")

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(ConsumoProduccion.objects.count(), 3)

    def test_create_con_op_propia_conserva_el_shape(self):
        resp = self._client(self.admin).post(self.URL, {"op": self.op.pk}, format="json")

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(set(resp.data), {"consumo_produccion_id", "op", "detalles"})
        self.assertEqual((resp.data["op"], resp.data["detalles"]), (self.op.pk, []))

    def test_create_rechaza_op_de_otra_empresa(self):
        resp = self._client(self.admin).post(self.URL, {"op": self.op_ajena.pk}, format="json")

        self.assertEqual(resp.status_code, 400)
        self.assertIn("op", resp.data)
        self.assertEqual(ConsumoProduccion.objects.count(), 2)
        self._sin_efectos_secundarios()

    def test_op_ajena_e_inexistente_responden_igual(self):
        inexistente_pk = self.op_ajena.pk + 999
        client = self._client(self.admin)
        ajeno = client.post(self.URL, {"op": self.op_ajena.pk}, format="json")
        inexistente = client.post(self.URL, {"op": inexistente_pk}, format="json")
        self.assertEqual((ajeno.status_code, inexistente.status_code), (400, 400))
        self.assertEqual(
            str(ajeno.data["op"][0]).replace(str(self.op_ajena.pk), "X"),
            str(inexistente.data["op"][0]).replace(str(inexistente_pk), "X"),
        )

    def test_list_excluye_registros_de_otra_empresa(self):
        resp = self._client().get(self.URL)

        self.assertEqual(resp.status_code, 200)
        self.assertEqual([fila["consumo_produccion_id"] for fila in resp.data], [self.consumo.pk])

    def test_retrieve_propio_200_y_ajeno_404(self):
        self.assertEqual(self._client().get(f"{self.URL}{self.consumo.pk}/").status_code, 200)
        self.assertEqual(self._client().get(f"{self.URL}{self.consumo_ajeno.pk}/").status_code, 404)

    def test_confirmar_y_anular_ya_no_existen(self):
        # #1124 (271508f): eran stubs que respondían 200 sin hacer nada y se
        # quitaron. No hay ruta ni para lo propio ni para lo ajeno, y no cambia
        # nada; el detalle ajeno sigue en 404 (la única acción de detalle que queda).
        for registro in (self.consumo, self.consumo_ajeno):
            antes = ConsumoProduccion.objects.filter(pk=registro.pk).values().get()
            for accion in ("confirmar", "anular"):
                with self.subTest(registro=registro.pk, accion=accion):
                    resp = self._client().post(f"{self.URL}{registro.pk}/{accion}/")
                    self.assertEqual(resp.status_code, 404, accion)
            self.assertEqual(ConsumoProduccion.objects.filter(pk=registro.pk).values().get(), antes)
        self.assertEqual(self._client().get(f"{self.URL}{self.consumo_ajeno.pk}/").status_code, 404)

    def test_put_patch_y_delete_no_existen_y_no_modifican(self):
        # ``http_method_names = ['get', 'post']``: no hay ruta de update/delete
        # por la que reasignar ``op``, ni para lo propio ni para lo ajeno.
        for consumo in (self.consumo, self.consumo_ajeno):
            url = f"{self.URL}{consumo.pk}/"
            op_antes = consumo.op_id
            self.assertEqual(self._client().put(url, {"op": self.op_ajena.pk}, format="json").status_code, 405)
            self.assertEqual(self._client().patch(url, {"op": self.op_ajena.pk}, format="json").status_code, 405)
            self.assertEqual(self._client().delete(url).status_code, 405)
            consumo.refresh_from_db()
            self.assertEqual(consumo.op_id, op_antes)

    def test_usuario_sin_empresa_lista_vacia_y_400_al_crear(self):
        client = self._client(self.sin_empresa)

        self.assertEqual(client.get(self.URL).data, [])
        resp = client.post(self.URL, {"op": self.op.pk}, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(ConsumoProduccion.objects.count(), 2)

    def test_superusuario_queda_acotado_a_su_empresa(self):
        client = self._client(self.root)

        self.assertEqual(
            [fila["consumo_produccion_id"] for fila in client.get(self.URL).data], [self.consumo.pk]
        )
        self.assertEqual(client.get(f"{self.URL}{self.consumo_ajeno.pk}/").status_code, 404)
        resp = client.post(self.URL, {"op": self.op_ajena.pk}, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("op", resp.data)


class ProductoTerminadoEntradasTenantTests(_RegistrosDeOPTenantBase, TestCase):
    """``/produccion/producto-terminado-entradas/`` (sólo GET y POST): el
    queryset se acota por la empresa de la OP y ``op``/``almacen``/``ubicacion``
    deben ser de la empresa del usuario."""

    URL = "/api/v1/produccion/producto-terminado-entradas/"

    def setUp(self):
        self.entrada = ProductoTerminadoEntradas.objects.create(
            op=self.op, almacen=self.almacen, ubicacion=self.ubicacion,
        )
        self.entrada_ajena = ProductoTerminadoEntradas.objects.create(
            op=self.op_ajena, almacen=self.almacen_ajeno, ubicacion=self.ubicacion_ajena,
        )

    def _body(self, **extra):
        return {"op": self.op.pk, "almacen": self.almacen.pk, "ubicacion": self.ubicacion.pk, **extra}

    def test_create_en_la_propia_empresa_conserva_el_shape(self):
        resp = self._client().post(self.URL, self._body(), format="json")

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(set(resp.data), {"pt_entrada_id", "op", "almacen", "ubicacion"})
        self.assertEqual(
            (resp.data["op"], resp.data["almacen"], resp.data["ubicacion"]),
            (self.op.pk, self.almacen.pk, self.ubicacion.pk),
        )

    def test_create_rechaza_cada_fk_de_otra_empresa(self):
        ajenas = {
            "op": self.op_ajena.pk, "almacen": self.almacen_ajeno.pk, "ubicacion": self.ubicacion_ajena.pk,
        }
        for campo, pk in ajenas.items():
            with self.subTest(campo=campo):
                resp = self._client().post(self.URL, self._body(**{campo: pk}), format="json")
                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertEqual(set(resp.data), {campo})
        self.assertEqual(ProductoTerminadoEntradas.objects.count(), 2)
        self._sin_efectos_secundarios()

    def test_fk_ajena_e_inexistente_responden_igual(self):
        ajenas = {
            "op": self.op_ajena.pk, "almacen": self.almacen_ajeno.pk, "ubicacion": self.ubicacion_ajena.pk,
        }
        for campo, pk in ajenas.items():
            with self.subTest(campo=campo):
                self._mismo_mensaje_que_inexistente(campo, pk, lambda valor, campo=campo: self._body(**{campo: valor}))

    def test_create_rechaza_ubicacion_de_otro_almacen_de_la_misma_empresa(self):
        otro_almacen = Almacen.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, codigo="ALM-TI2", nombre="Secundario",
        )
        ubicacion_de_otro = Ubicacion.objects.create(almacen=otro_almacen, pasillo="2")

        resp = self._client().post(self.URL, self._body(ubicacion=ubicacion_de_otro.pk), format="json")

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(set(resp.data), {"ubicacion"})
        self.assertEqual(ProductoTerminadoEntradas.objects.count(), 2)
        self._sin_efectos_secundarios()

        ok = self._client().post(
            self.URL, self._body(almacen=otro_almacen.pk, ubicacion=ubicacion_de_otro.pk), format="json"
        )
        self.assertEqual(ok.status_code, 201, ok.data)

    def test_validar_no_consulta_el_almacen_de_la_ubicacion_aparte(self):
        # Una consulta por FK (op, almacén y ubicación con su almacén en JOIN).
        self.usuario.empresa
        serializer = ProductoTerminadoEntradasSerializer(
            data=self._body(), context={"request": SimpleNamespace(user=self.usuario)}
        )
        with self.assertNumQueries(3):
            self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_create_rechaza_almacen_y_ubicacion_sin_empresa(self):
        # ``Almacen.empresa`` y ``Ubicacion.almacen`` son nullable: sin empresa
        # determinable no se puede afirmar que sean del usuario (falla cerrado).
        almacen_huerfano = Almacen.objects.create(codigo="ALM-H", nombre="Sin empresa")
        ubicacion_huerfana = Ubicacion.objects.create(pasillo="0")

        almacen = self._client().post(self.URL, self._body(almacen=almacen_huerfano.pk), format="json")
        ubicacion = self._client().post(self.URL, self._body(ubicacion=ubicacion_huerfana.pk), format="json")

        self.assertEqual((almacen.status_code, ubicacion.status_code), (400, 400))
        self.assertIn("almacen", almacen.data)
        self.assertIn("ubicacion", ubicacion.data)
        self.assertEqual(ProductoTerminadoEntradas.objects.count(), 2)

    def test_list_excluye_registros_de_otra_empresa(self):
        resp = self._client().get(self.URL)

        self.assertEqual(resp.status_code, 200)
        self.assertEqual([fila["pt_entrada_id"] for fila in resp.data], [self.entrada.pk])

    def test_retrieve_propio_200_y_ajeno_404(self):
        self.assertEqual(self._client().get(f"{self.URL}{self.entrada.pk}/").status_code, 200)
        self.assertEqual(self._client().get(f"{self.URL}{self.entrada_ajena.pk}/").status_code, 404)

    def test_confirmar_y_anular_ya_no_existen(self):
        # #1124 (271508f): eran stubs que respondían 200 sin hacer nada y se
        # quitaron. No hay ruta ni para lo propio ni para lo ajeno, y no cambia
        # nada; el detalle ajeno sigue en 404 (la única acción de detalle que queda).
        for registro in (self.entrada, self.entrada_ajena):
            antes = ProductoTerminadoEntradas.objects.filter(pk=registro.pk).values().get()
            for accion in ("confirmar", "anular"):
                with self.subTest(registro=registro.pk, accion=accion):
                    resp = self._client().post(f"{self.URL}{registro.pk}/{accion}/")
                    self.assertEqual(resp.status_code, 404, accion)
            self.assertEqual(ProductoTerminadoEntradas.objects.filter(pk=registro.pk).values().get(), antes)
        self.assertEqual(self._client().get(f"{self.URL}{self.entrada_ajena.pk}/").status_code, 404)

    def test_put_patch_y_delete_no_existen_y_no_modifican(self):
        # ``http_method_names = ['get', 'post']``: no hay ruta de update/delete.
        for entrada in (self.entrada, self.entrada_ajena):
            url = f"{self.URL}{entrada.pk}/"
            antes = (entrada.op_id, entrada.almacen_id, entrada.ubicacion_id)
            body = {"op": self.op_ajena.pk, "almacen": self.almacen_ajeno.pk, "ubicacion": self.ubicacion_ajena.pk}
            self.assertEqual(self._client().put(url, body, format="json").status_code, 405)
            self.assertEqual(self._client().patch(url, body, format="json").status_code, 405)
            self.assertEqual(self._client().delete(url).status_code, 405)
            entrada.refresh_from_db()
            self.assertEqual((entrada.op_id, entrada.almacen_id, entrada.ubicacion_id), antes)

    def test_usuario_sin_empresa_lista_vacia_y_400_al_crear(self):
        client = self._client(self.sin_empresa)

        self.assertEqual(client.get(self.URL).data, [])
        self.assertEqual(client.get(f"{self.URL}{self.entrada.pk}/").status_code, 404)
        resp = client.post(self.URL, self._body(), format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(ProductoTerminadoEntradas.objects.count(), 2)

    def test_superusuario_queda_acotado_a_su_empresa(self):
        client = self._client(self.root)

        self.assertEqual([fila["pt_entrada_id"] for fila in client.get(self.URL).data], [self.entrada.pk])
        self.assertEqual(client.get(f"{self.URL}{self.entrada_ajena.pk}/").status_code, 404)
        resp = client.post(self.URL, self._body(almacen=self.almacen_ajeno.pk), format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("almacen", resp.data)


class VarianteOnboardingColorTests(_BomTenantBase, TestCase):
    """``variante-onboarding`` acepta ``color`` en el body: obligatorio si la
    línea de muestra no tiene color (se guarda en la línea, en la misma
    transacción que variantes y BOM) y, si ya lo tiene, sólo puede coincidir."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.admin = Usuario.objects.create(
            username="vc-admin", email="vc-admin@acme-ti.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.otro_color = Color.objects.create(nombre="Rojo", codigo="ROJ", codigo_hex="#ff0000")
        cls.color_inactivo = Color.objects.create(
            nombre="Viejo", codigo="VIE", codigo_hex="#111111", activo=False
        )
        cls.color_sin_codigo = Color.objects.create(nombre="Sin código", codigo="", codigo_hex="#222222")
        moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente VC")
        cls.pedido = Pedido.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, cliente=cliente, moneda=moneda,
            persona_pagos="Pagos", correo_facturas="pagos@acme.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
            clasificacion="B", fecha_confirmacion=timezone.now(),
        )
        cls.url = f"/api/v1/produccion/pedidos-especiales/{cls.pedido.pk}/variante-onboarding/"

    def _linea(self, color=None):
        linea = PedidoDetalle.objects.create(
            pedido=self.pedido, producto_nombre_externo="Muestra especial", color=color,
        )
        PedidoDetalleTalla.objects.create(pedido_detalle=linea, talla=self.talla, cantidad=5)
        return linea

    def _post(self, linea, **extra):
        body = {"pedido_detalle_id": linea.pk, "materia_prima_detalle": [self._insumo()], **extra}
        return self._client(self.admin).post(self.url, body, format="json")

    def _nada_creado(self, linea, color_id=None):
        linea.refresh_from_db()
        self.assertEqual(linea.color_id, color_id)
        self.assertFalse(VarianteProductoProduccion.objects.filter(pedido_detalle=linea).exists())
        self.assertFalse(ListaMaterialBom.objects.exists())
        self.assertFalse(BomDetalle.objects.exists())

    def test_linea_sin_color_con_color_en_el_body(self):
        linea = self._linea()
        resp = self._post(linea, color=self.otro_color.pk)

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(
            set(resp.data[0]), {"id", "sku", "nombre", "talla_nombre", "aplica_catalogo", "sku_catalogo", "pedido_detalle"}
        )
        self.assertEqual(resp.data[0]["sku"], f"MP{linea.pk}-ROJ-M")
        linea.refresh_from_db()
        self.assertEqual(linea.color_id, self.otro_color.pk)
        variante = VarianteProductoProduccion.objects.get(pedido_detalle=linea)
        self.assertEqual(variante.color_id, self.otro_color.pk)
        self.assertEqual(BomDetalle.objects.filter(bom__variante_produccion=variante).count(), 1)

    def test_linea_sin_color_y_sin_color_en_el_body(self):
        linea = self._linea()
        for extra in ({}, {"color": None}):
            resp = self._post(linea, **extra)
            self.assertEqual(resp.status_code, 400, resp.data)
            self.assertEqual(set(resp.data), {"color"})
        self._nada_creado(linea)

    def test_linea_con_color_omitiendo_el_del_body(self):
        linea = self._linea(self.color)
        resp = self._post(linea)

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data[0]["sku"], f"MP{linea.pk}-NEG-M")
        linea.refresh_from_db()
        self.assertEqual(linea.color_id, self.color.pk)

    def test_linea_con_color_y_el_mismo_en_el_body(self):
        linea = self._linea(self.color)
        resp = self._post(linea, color=self.color.pk)

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data[0]["sku"], f"MP{linea.pk}-NEG-M")

    def test_linea_con_color_y_otro_distinto_en_el_body(self):
        linea = self._linea(self.color)
        resp = self._post(linea, color=self.otro_color.pk)

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(set(resp.data), {"color"})
        self._nada_creado(linea, self.color.pk)

    def test_color_inexistente_inactivo_o_sin_codigo(self):
        linea = self._linea()
        inexistente = Color.objects.order_by("-pk").first().pk + 999
        for color in (inexistente, self.color_inactivo.pk, self.color_sin_codigo.pk, "abc"):
            with self.subTest(color=color):
                resp = self._post(linea, color=color)
                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertEqual(set(resp.data), {"color"})
        self._nada_creado(linea)

    def test_componente_invalido_no_guarda_el_color(self):
        linea = self._linea()
        body = {
            "pedido_detalle_id": linea.pk, "color": self.otro_color.pk,
            "materia_prima_detalle": [self._insumo(componente=self.componente_ajeno.pk)],
        }
        resp = self._client(self.admin).post(self.url, body, format="json")

        self.assertEqual(resp.status_code, 400, resp.data)
        self._nada_creado(linea)

    def test_fallo_a_media_transaccion_revierte_el_color(self):
        # Falla DESPUÉS de validar y de guardar el color (dentro del atomic).
        linea = self._linea()
        client = self._client(self.admin)
        client.raise_request_exception = False
        with mock.patch(
            "produccion.api.views.BomDetalle.objects.bulk_create", side_effect=RuntimeError("boom")
        ):
            resp = client.post(
                self.url,
                {"pedido_detalle_id": linea.pk, "color": self.otro_color.pk,
                 "materia_prima_detalle": [self._insumo()]},
                format="json",
            )

        self.assertEqual(resp.status_code, 500)
        self._nada_creado(linea)

    def test_linea_que_ya_tiene_sku_no_cambia_de_color(self):
        linea = self._linea()
        self.assertEqual(self._post(linea, color=self.otro_color.pk).status_code, 201)
        resp = self._post(linea, color=self.otro_color.pk)

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(VarianteProductoProduccion.objects.filter(pedido_detalle=linea).count(), 1)

    # --- largo de ``VarianteProductoProduccion.nombre`` ---
    # SQLite no aplica el max_length; Postgres sí (DataError -> 500). Por eso
    # los largos se afirman explícitamente.

    MAX_NOMBRE = VarianteProductoProduccion._meta.get_field("nombre").max_length

    def _onboarding_con_nombre(self, nombre):
        linea = self._linea(self.color)
        PedidoDetalleTalla.objects.create(
            pedido_detalle=linea, talla=Talla.objects.create(nombre="G"), cantidad=2
        )
        PedidoDetalle.objects.filter(pk=linea.pk).update(producto_nombre_externo=nombre)
        resp = self._post(linea)
        self.assertEqual(resp.status_code, 201, resp.data)
        variantes = list(VarianteProductoProduccion.objects.filter(pedido_detalle=linea).order_by("pk"))
        self.assertEqual(len(variantes), 2)
        self.assertEqual([v["nombre"] for v in resp.data], [v.nombre for v in variantes])
        return linea, variantes

    def test_nombre_externo_mas_largo_que_el_campo_se_trunca(self):
        nombre = "A" * (self.MAX_NOMBRE + 80)
        linea, variantes = self._onboarding_con_nombre(nombre)

        for variante in variantes:
            self.assertEqual(len(variante.nombre), self.MAX_NOMBRE)
            self.assertEqual(variante.nombre, nombre[: self.MAX_NOMBRE])
        # El nombre no lleva sufijo de talla: lo que distingue a cada variante
        # es su SKU, que no se toca.
        self.assertEqual({v.sku for v in variantes}, {f"MP{linea.pk}-NEG-M", f"MP{linea.pk}-NEG-G"})
        linea.refresh_from_db()
        self.assertEqual(linea.producto_nombre_externo, nombre)

    def test_truncado_no_deja_espacios_ni_separadores_colgando(self):
        base = "B" * (self.MAX_NOMBRE - 3)
        _, variantes = self._onboarding_con_nombre(base + " - CON REFLEJANTE PLATA")

        for variante in variantes:
            self.assertEqual(variante.nombre, base)

    def test_nombre_externo_en_el_limite_o_corto_no_cambia(self):
        for nombre in ("C" * self.MAX_NOMBRE, "Gorra bordada muestra"):
            with self.subTest(largo=len(nombre)):
                _, variantes = self._onboarding_con_nombre(nombre)
                for variante in variantes:
                    self.assertEqual(variante.nombre, nombre)

    def test_nombre_corto_que_termina_en_separador_se_copia_igual(self):
        # El recorte de separadores sólo aplica cuando hubo truncado.
        for nombre in ("Playera modelo A.", "Pantalón 40/", "Gorra - ", " - "):
            with self.subTest(nombre=nombre):
                _, variantes = self._onboarding_con_nombre(nombre)
                for variante in variantes:
                    self.assertEqual(variante.nombre, nombre)

    # --- orden de validaciones y carrera entre dos altas ---

    def test_reintento_con_otro_color_responde_primero_que_ya_tiene_sku(self):
        linea = self._linea()
        self.assertEqual(self._post(linea, color=self.otro_color.pk).status_code, 201)
        resp = self._post(linea, color=self.color.pk)

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(set(resp.data), {"pedido_detalle_id"})
        self.assertIn("ya tiene SKU", str(resp.data["pedido_detalle_id"]))

    def test_reintento_genera_sku_solo_de_las_tallas_que_faltan(self):
        linea = self._linea()
        self.assertEqual(self._post(linea, color=self.color.pk).status_code, 201)
        nueva = Talla.objects.create(nombre="XG-inc")
        PedidoDetalleTalla.objects.create(pedido_detalle=linea, talla=nueva, cantidad=3)

        resp = self._post(linea)

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(len(resp.data), 1)
        self.assertEqual(
            VarianteProductoProduccion.objects.filter(pedido_detalle=linea).count(), 2
        )
        self.assertEqual(self._post(linea).status_code, 400)

    def _post_con_integrity_error(self, linea, mensaje):
        client = self._client(self.admin)
        client.raise_request_exception = False
        with mock.patch(
            "produccion.api.views.VarianteProductoProduccion.objects.create",
            side_effect=IntegrityError(mensaje),
        ):
            return client.post(
                self.url,
                {"pedido_detalle_id": linea.pk, "color": self.otro_color.pk,
                 "materia_prima_detalle": [self._insumo()]},
                format="json",
            )

    def test_choque_de_unicidad_de_la_variante_responde_400_como_ya_tiene_sku(self):
        # Lo que vería la alta que pierde una carrera si el candado de fila no
        # bastara: el índice único (pedido_detalle, talla) rechaza su INSERT.
        linea = self._linea()
        resp = self._post_con_integrity_error(
            linea,
            'duplicate key value violates unique constraint "uq_variante_produccion_pedido_detalle_talla"',
        )

        self.assertEqual(resp.status_code, 400, getattr(resp, "data", None))
        self.assertEqual(set(resp.data), {"pedido_detalle_id"})
        self.assertIn("ya tiene SKU", str(resp.data["pedido_detalle_id"]))
        self._nada_creado(linea)

    def test_otro_error_de_integridad_no_se_disfraza_de_400(self):
        linea = self._linea()
        resp = self._post_con_integrity_error(linea, 'null value in column "empresa_id"')

        self.assertEqual(resp.status_code, 500)
        self._nada_creado(linea)

    # --- reglas de color: inactivo y sin ``codigo`` ---

    def test_mismo_color_inactivo_de_la_linea_se_acepta(self):
        # El color de la línea se desactivó después de capturar el pedido:
        # reenviarlo no puede fallar si omitirlo funciona.
        linea = self._linea(self.color_inactivo)
        resp = self._post(linea, color=self.color_inactivo.pk)

        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data[0]["sku"], f"MP{linea.pk}-VIE-M")

    def test_color_inactivo_distinto_al_de_la_linea_se_rechaza(self):
        con_color = self._linea(self.color)
        sin_color = self._linea()
        for linea, color_id in ((con_color, self.color.pk), (sin_color, None)):
            with self.subTest(color_de_la_linea=color_id):
                resp = self._post(linea, color=self.color_inactivo.pk)
                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertEqual(set(resp.data), {"color"})
                self._nada_creado(linea, color_id)

    def test_color_del_body_sin_codigo_responde_en_color(self):
        linea = self._linea()
        resp = self._post(linea, color=self.color_sin_codigo.pk)

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(set(resp.data), {"color"})
        self.assertIn("color seleccionado no tiene código", str(resp.data["color"]))
        self._nada_creado(linea)

    def test_color_de_la_linea_sin_codigo_responde_en_pedido_detalle_id(self):
        linea = self._linea(self.color_sin_codigo)
        for extra in ({}, {"color": self.color_sin_codigo.pk}):
            with self.subTest(body=extra):
                resp = self._post(linea, **extra)
                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertEqual(set(resp.data), {"pedido_detalle_id"})
                self.assertIn("catálogo de colores", str(resp.data["pedido_detalle_id"]))
        self._nada_creado(linea, self.color_sin_codigo.pk)

    def test_otro_color_no_reemplaza_al_de_la_linea_aunque_no_tenga_codigo(self):
        # Decisión: el color que capturó ventas no se sobrescribe desde aquí.
        linea = self._linea(self.color_sin_codigo)
        resp = self._post(linea, color=self.otro_color.pk)

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(set(resp.data), {"color"})
        self._nada_creado(linea, self.color_sin_codigo.pk)

    # --- pedido cancelado ---

    def test_pedido_cancelado_rechaza_el_alta_sin_escribir_nada(self):
        linea = self._linea()
        Pedido.objects.filter(pk=self.pedido.pk).update(estatus=Pedido.ESTATUS_CANCELADO)
        resp = self._post(linea, color=self.otro_color.pk)

        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(set(resp.data), {"pedido"})
        self._nada_creado(linea)
        # El GET no cambia: el pedido cancelado sigue visible para producción.
        detalle = self._client(self.admin).get(
            f"/api/v1/produccion/pedidos-especiales/{self.pedido.pk}/"
        )
        self.assertEqual(detalle.status_code, 200)

    def test_pedido_en_cualquier_otro_estatus_permite_el_alta(self):
        for estatus, _ in Pedido.CHOICES_ESTATUS:
            if estatus == Pedido.ESTATUS_CANCELADO:
                continue
            with self.subTest(estatus=estatus):
                Pedido.objects.filter(pk=self.pedido.pk).update(estatus=estatus)
                resp = self._post(self._linea(), color=self.otro_color.pk)
                self.assertEqual(resp.status_code, 201, resp.data)


class RecalculoConsumoTelaTests(TestCase):
    """``POST /ordenes-produccion/{id}/recalcular-consumos/``: ajusta los
    consumos a las piezas realmente cortadas, solo por diferencia y sin
    pólizas."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme-rc", razon_social="acme-rc SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="ARC", nombre="acme-rc")
        cls.almacen = Almacen.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, codigo="ALM", nombre="Almacen",
        )
        cls.usuario = Usuario.objects.create(
            username="a@acme-rc.test", email="a@acme-rc.test", empresa=cls.empresa, is_admin_empresa=True,
        )
        cls.op = OrdenProduccion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, folio_op="OP-RC-1",
        )
        um = UnidadMedida.objects.create(clave="MTR", nombre="Metro")
        bom = ListaMaterialBom.objects.create(empresa=cls.empresa)
        OrdenProduccionDetalle.objects.create(op=cls.op, bom=bom, cantidad=Decimal("90"), unidad=um)
        cls.tela = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Algodon")
        cls.hilo = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Hilo")

    def setUp(self):
        self.existencia = Existencia.objects.create(
            producto=self.tela, almacen=self.almacen, cantidad=Decimal("500"),
        )
        self.ex_hilo = Existencia.objects.create(producto=self.hilo, almacen=self.almacen, cantidad=Decimal("50"))
        consumos = OrdenProduccionService._discount_existencias(
            [
                {"producto": self.tela, "cantidad": Decimal("90")},
                {"producto": self.hilo, "cantidad": Decimal("9")},
            ],
            self.empresa, self.sucursal,
        )
        OrdenProduccionService._registrar_consumo(self.op, consumos)
        OrdenProduccionService._registrar_movimiento_inventario(self.op, self.usuario, consumos)
        self.client = APIClient()
        self.client.force_authenticate(self.usuario)

    def _post(self, cantidad=None, productos=None, op=None):
        body = {}
        if cantidad is not None:
            body["cantidad_real_corte"] = cantidad
        body["productos"] = [p.pk for p in (productos if productos is not None else [self.tela])]
        return self.client.post(
            f"/api/v1/produccion/orden-produccion/{(op or self.op).pk}/recalcular-consumos/",
            body, format="json",
        )

    def _total(self, producto):
        from django.db.models import Sum
        from produccion.models import ConsumoProduccionDetalle
        return ConsumoProduccionDetalle.objects.filter(
            consumo_produccion__op=self.op, producto=producto
        ).aggregate(t=Sum("cantidad"))["t"]

    def test_mas_piezas_escala_la_tela_y_descuenta_la_diferencia(self):
        resp = self._post(100)
        self.assertEqual(resp.status_code, 200, resp.data)
        self.existencia.refresh_from_db()
        self.ex_hilo.refresh_from_db()
        self.assertEqual(self.existencia.cantidad, Decimal("400"))
        self.assertEqual(self._total(self.tela), Decimal("100"))
        # El hilo no es tela: no se toca.
        self.assertEqual(self._total(self.hilo), Decimal("9"))
        self.assertEqual(self.ex_hilo.cantidad, Decimal("41"))
        mov = MovimientoInventario.objects.filter(op=self.op).order_by("-id").first()
        self.assertEqual(mov.tipo_movimiento, "SALIDA")
        self.assertEqual(list(mov.detalles.values_list("cantidad", flat=True)), [Decimal("10")])
        self.assertEqual(
            OrdenProduccionRutaCritica.objects.get(op=self.op).cantidad_real_corte, Decimal("100")
        )

    # --- EC-821: ``detalle.almacen`` con el almacén de la existencia ---------------

    def _ultimo_detalle(self):
        mov = MovimientoInventario.objects.filter(op=self.op).order_by("-id").first()
        return mov.tipo_movimiento, list(mov.detalles.values_list("almacen_id", "ubicacion_origen_id", "ubicacion_destino_id"))

    def test_recalculo_sin_ubicacion_llena_el_almacen_en_salida_y_entrada(self):
        self.assertEqual(self._post(100).status_code, 200)
        self.assertEqual(self._ultimo_detalle(), ("SALIDA", [(self.almacen.pk, None, None)]))
        self.assertEqual(self._post(95).status_code, 200)
        self.assertEqual(self._ultimo_detalle(), ("ENTRADA", [(self.almacen.pk, None, None)]))

    def test_recalculo_con_ubicacion_tambien_llena_el_almacen(self):
        ubicacion = Ubicacion.objects.create(almacen=self.almacen, pasillo="1")
        Existencia.objects.filter(pk=self.existencia.pk).update(ubicacion=ubicacion)
        self.assertEqual(self._post(100).status_code, 200)
        self.assertEqual(self._ultimo_detalle(), ("SALIDA", [(self.almacen.pk, ubicacion.pk, None)]))
        self.assertEqual(self._post(95).status_code, 200)
        self.assertEqual(self._ultimo_detalle(), ("ENTRADA", [(self.almacen.pk, None, ubicacion.pk)]))

    def test_sin_telas_es_400(self):
        resp = self.client.post(
            f"/api/v1/produccion/orden-produccion/{self.op.pk}/recalcular-consumos/",
            {"cantidad_real_corte": 100}, format="json",
        )
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post(
            f"/api/v1/produccion/orden-produccion/{self.op.pk}/recalcular-consumos/",
            {"cantidad_real_corte": 100, "productos": []}, format="json",
        )
        self.assertEqual(resp.status_code, 400)

    def test_varias_telas(self):
        self.assertEqual(self._post(100, productos=[self.tela, self.hilo]).status_code, 200)
        self.assertEqual(self._total(self.tela), Decimal("100"))
        self.assertEqual(self._total(self.hilo), Decimal("10"))

    def test_planeado_es_el_consumo_inicial_aun_con_encabezado_vacio_y_recalculos(self):
        """EC-880: la regla compartida (``consumo_resumen``) da lo mismo que la
        anterior para los materiales del consumo inicial: escala sobre lo
        planeado (90), no sobre lo acumulado, y un encabezado vacío no cuenta."""
        ConsumoProduccion.objects.create(op=self.op)  # alta vacía vía POST /consumo/
        self.assertEqual(self._post(100).status_code, 200)
        self.assertEqual(self._total(self.tela), Decimal("100"))
        self.assertEqual(self._post(110).status_code, 200)
        self.assertEqual(self._total(self.tela), Decimal("110"))
        self.assertEqual(self._post(100).status_code, 200)
        self.assertEqual(self._total(self.tela), Decimal("100"))
        self.assertEqual(self._total(self.hilo), Decimal("9"))

    def test_material_sin_planeado_se_rechaza_sin_mover_inventario(self):
        """EC-880: un material que sólo está en un ajuste (planeado 0) daría
        objetivo 0 y devolvería todo lo consumido; se rechaza con 400 y su nombre."""
        from produccion.models import ConsumoProduccionDetalle
        boton = Producto.objects.create(tipo=_tipo_producto(), empresa=self.empresa, nombre="Boton")
        ajuste = ConsumoProduccion.objects.create(op=self.op)
        ConsumoProduccionDetalle.objects.create(consumo_produccion=ajuste, producto=boton, cantidad=Decimal("3"))
        movimientos = MovimientoInventario.objects.count()

        resp = self._post(100, productos=[self.tela, boton])

        self.assertEqual(resp.status_code, 400)
        self.assertIn("Boton", str(resp.data["productos"]))
        self.assertEqual(MovimientoInventario.objects.count(), movimientos)
        self.assertEqual(self._total(boton), Decimal("3"))
        self.assertEqual(self._total(self.tela), Decimal("90"))

    def test_producto_fuera_del_consumo_se_rechaza(self):
        otro = Producto.objects.create(tipo=_tipo_producto(), empresa=self.empresa, nombre="Boton")
        self.assertEqual(self._post(100, productos=[otro]).status_code, 400)

    def test_sin_cantidad_usa_la_de_ruta_critica(self):
        OrdenProduccionRutaCritica.objects.create(op=self.op, cantidad_real_corte=Decimal("100"))
        self.assertEqual(self._post().status_code, 200)
        self.assertEqual(self._total(self.tela), Decimal("100"))

    def test_sin_cantidad_en_ningun_lado_es_400(self):
        self.assertEqual(self._post().status_code, 400)

    def test_repetir_con_el_mismo_valor_no_hace_nada(self):
        self._post(100)
        n = MovimientoInventario.objects.filter(op=self.op).count()
        self.assertEqual(self._post(100).status_code, 200)
        self.assertEqual(MovimientoInventario.objects.filter(op=self.op).count(), n)

    def test_segundo_recalculo_hacia_abajo_regresa_a_inventario(self):
        self._post(100)
        self.assertEqual(self._post(95).status_code, 200)
        self.existencia.refresh_from_db()
        self.assertEqual(self.existencia.cantidad, Decimal("405"))
        self.assertEqual(self._total(self.tela), Decimal("95"))

    def test_menos_de_lo_planeado_se_rechaza(self):
        self.assertEqual(self._post(80).status_code, 400)
        self.existencia.refresh_from_db()
        self.assertEqual(self.existencia.cantidad, Decimal("410"))

    def test_sin_existencia_suficiente_no_cambia_nada(self):
        self.assertEqual(self._post(1000).status_code, 400)
        self.assertEqual(self._total(self.tela), Decimal("90"))
        self.assertFalse(OrdenProduccionRutaCritica.objects.filter(op=self.op).exists())

    def test_op_cerrada_se_rechaza(self):
        OrdenProduccion.objects.filter(pk=self.op.pk).update(
            estatus_op=OrdenProduccion.EstatusOrdenProduccion.COMPLETADO
        )
        self.assertEqual(self._post(100).status_code, 400)

    def test_op_de_otra_empresa_es_404(self):
        otra = Empresa.objects.create(codigo="otra-rc", razon_social="otra SA")
        suc = Sucursal.objects.create(empresa=otra, codigo="ORC", nombre="otra")
        op = OrdenProduccion.objects.create(empresa=otra, sucursal=suc, folio_op="OP-RC-X")
        self.assertEqual(self._post(100, op=op).status_code, 404)

    def test_no_genera_polizas(self):
        from finanzas.models import Poliza
        antes = Poliza.objects.count()
        self._post(100)
        self.assertEqual(Poliza.objects.count(), antes)


class OrdenBordadoOnboardingSkuTests(OrdenBordadoParcialidadesTests):
    """GET onboarding de OB: oculta muestras sin SKU y publica SKU/Proscai/existencias."""

    def test_oculta_muestra_sin_sku_y_publica_sku_proscai_existencias(self):
        from catalogo.models import Color, ProductoVariante
        from inventarios.models import Almacen, Existencia

        color = Color.objects.create(nombre="Marino")
        variante = ProductoVariante.objects.create(
            producto=self.producto, empresa=self.empresa, color=color,
            talla=self.talla_ch, sku="PLY-CH-MAR", cod_proscai="PRO-1", precio_base=1,
        )
        almacen = Almacen.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, codigo="A1", nombre="Alm", tipo_almacen="PT",
        )
        Existencia.objects.create(almacen=almacen, producto_variante=variante, cantidad=7)
        Existencia.objects.create(almacen=almacen, producto_variante=variante, cantidad=3)
        PedidoDetalleTalla.objects.filter(pk=self.pdt_ch.pk).update(
            variante=variante, sku_muestra=None
        )
        # La talla M pasa a una línea de MUESTRA real (sin producto) y sin SKU.
        muestra = PedidoDetalle.objects.create(
            pedido=self.pedido, producto=None, producto_nombre_externo="Muestra"
        )
        PedidoDetalleTalla.objects.filter(pk=self.pdt_m.pk).update(
            pedido_detalle=muestra, sku_muestra=None
        )

        lineas = self._lineas_del_get()

        self.assertEqual(list(lineas), [self.talla_ch.pk])  # la muestra sin SKU no sale
        linea = lineas[self.talla_ch.pk]
        self.assertEqual(linea["sku"], "PLY-CH-MAR")
        self.assertEqual(linea["sku_proscai"], "PRO-1")
        self.assertEqual(linea["existencias"], 10.0)


    def test_existencias_solo_cuentan_almacenes_pt_activos_de_las_sucursales_del_usuario(self):
        """#518: MP, cuarentena, inactivos y otras empresas no suman. Otra sucursal
        de la misma empresa solo suma para admin/superusuario, que ven todas las
        de la empresa activa en el GET (#1446, #1449); un usuario sin
        ``is_admin_empresa`` se queda en sus sucursales (#1465)."""
        from catalogo.models import Color, ProductoVariante
        from inventarios.models import Almacen, Existencia

        variante = ProductoVariante.objects.create(
            producto=self.producto, empresa=self.empresa, color=Color.objects.create(nombre="Gris"),
            talla=self.talla_ch, sku="PLY-CH-GRI", precio_base=1,
        )
        PedidoDetalleTalla.objects.filter(pk=self.pdt_ch.pk).update(variante=variante)
        otra_suc = Sucursal.objects.create(empresa=self.empresa, codigo="OTR", nombre="Otra")
        otra_empresa = Empresa.objects.create(codigo="otra", razon_social="Otra SA")
        suc_otra_empresa = Sucursal.objects.create(empresa=otra_empresa, codigo="EXT", nombre="Externa")

        def alm(codigo, empresa=None, **kw):
            kw.setdefault("sucursal", self.sucursal)
            kw.setdefault("tipo_almacen", "PT")
            a = Almacen.objects.create(empresa=empresa or self.empresa, codigo=codigo, nombre=codigo, **kw)
            Existencia.objects.create(almacen=a, producto_variante=variante, cantidad=5)
            return a

        alm("OK")                                   # cuenta
        alm("MP", tipo_almacen="MP")                # no: materia prima
        alm("CUA", tipo_almacen="CUARENTENA")       # no: cuarentena
        alm("INA", estatus="INACTIVO")              # no: inactivo
        alm("OTR", sucursal=otra_suc)               # solo admin: otra sucursal de la empresa
        alm("EXT", empresa=otra_empresa, sucursal=suc_otra_empresa)  # no: otra empresa

        no_admin = Usuario.objects.create(
            username="operador-suc", email="operador-suc@acme.test", empresa=self.empresa,
            sucursal_default=self.sucursal,
        )
        _conceder_permisos(no_admin, self.empresa, ["R-PRODUCCION-OB"])

        def existencias(usuario):
            client = APIClient()
            client.force_authenticate(user=usuario)
            data = client.get("/api/v1/produccion/orden-bordado/onboarding/").json()
            pedido = next(p for p in data["pedidos"] if p["id"] == self.pedido.pk)
            return {l["talla_id"]: l for l in pedido["detalles"]}[self.talla_ch.pk]["existencias"]

        self.assertEqual(existencias(self.usuario), 10.0)  # admin: OK + OTR
        self.assertEqual(existencias(no_admin), 5.0)       # sus sucursales: solo OK

    def test_sku_proscai_sale_del_producto_cuando_la_variante_no_lo_tiene(self):
        """#517: el dato real vive en ``Producto.cod_proscai``."""
        from catalogo.models import Color, ProductoVariante

        Producto.objects.filter(pk=self.producto.pk).update(cod_proscai="PROD-PRO-9")
        variante = ProductoVariante.objects.create(
            producto=self.producto, empresa=self.empresa, color=Color.objects.create(nombre="Rojo"),
            talla=self.talla_ch, sku="PLY-CH-ROJ", precio_base=1,
        )
        PedidoDetalleTalla.objects.filter(pk=self.pdt_ch.pk).update(variante=variante)

        linea = self._lineas_del_get()[self.talla_ch.pk]

        self.assertEqual(linea["sku_proscai"], "PROD-PRO-9")


class SkuProduccionVacioTests(TestCase):
    """#440: producción y ventas coinciden en "sku vacío = sin SKU" y en qué es muestra."""

    def test_sku_vacio_sale_como_none_en_pedidos_especiales(self):
        from types import SimpleNamespace
        from produccion.api.serializers import PedidoDetalleTallaEspecialSerializer

        serializer = PedidoDetalleTallaEspecialSerializer()
        self.assertIsNone(serializer.get_sku_produccion(SimpleNamespace(variante_produccion=SimpleNamespace(sku=""))))
        self.assertEqual(
            serializer.get_sku_produccion(SimpleNamespace(variante_produccion=SimpleNamespace(sku="MP1"))), "MP1"
        )

    def test_una_sola_definicion_de_muestra(self):
        from ventas.services.sku_produccion_service import nombre_es_muestra

        self.assertFalse(nombre_es_muestra(None))
        self.assertFalse(nombre_es_muestra(""))
        self.assertTrue(nombre_es_muestra("Gorra"))
        self.assertTrue(nombre_es_muestra("  "))


class RutaCriticaFechasSelladasTests(TestCase):
    """#425: la fecha acompaña al checkbox en el modelo, no solo en el serializer."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme-rcf", razon_social="acme-rcf SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="RCF", nombre="acme-rcf")
        cls.usuario = Usuario.objects.create(
            username="a@acme-rcf.test", email="a@acme-rcf.test", empresa=cls.empresa, is_admin_empresa=True,
        )
        cls.op = OrdenProduccion.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, folio_op="OP-RCF-1")

    def _patch(self, **datos):
        client = APIClient()
        client.force_authenticate(self.usuario)
        return client.patch(
            f"/api/v1/produccion/orden-produccion/{self.op.pk}/ruta-critica/", datos, format="json"
        )

    def test_kit_completo_sella_limpia_y_no_cambia_al_reenviar(self):
        resp = self._patch(kit_completo=True)
        self.assertEqual(resp.status_code, 200, resp.data)
        sellada = OrdenProduccionRutaCritica.objects.get(op=self.op).fecha_kit_completo
        self.assertIsNotNone(sellada)

        self._patch(kit_completo=True)
        self.assertEqual(OrdenProduccionRutaCritica.objects.get(op=self.op).fecha_kit_completo, sellada)

        self._patch(kit_completo=False)
        self.assertIsNone(OrdenProduccionRutaCritica.objects.get(op=self.op).fecha_kit_completo)

    def test_fecha_enviada_por_el_cliente_se_ignora(self):
        self._patch(fecha_kit_completo="2020-01-01T00:00:00Z")
        self.assertIsNone(OrdenProduccionRutaCritica.objects.get(op=self.op).fecha_kit_completo)

    def test_fecha_llegada_centro_confeccion_se_lee_escribe_y_limpia(self):
        resp = self._patch(fecha_llegada_centro_confeccion="2026-10-20")
        self.assertEqual(resp.data["fecha_llegada_centro_confeccion"], "2026-10-20")
        resp = self._patch(fecha_llegada_centro_confeccion=None)
        self.assertIsNone(resp.data["fecha_llegada_centro_confeccion"])

    def test_escritura_por_orm_tambien_sella(self):
        ruta = OrdenProduccionRutaCritica.objects.create(op=self.op, kit_completo=True)
        self.assertIsNotNone(ruta.fecha_kit_completo)

    def test_renglon_anterior_sin_fecha_no_se_sella_en_silencio(self):
        OrdenProduccionRutaCritica.objects.bulk_create([OrdenProduccionRutaCritica(op=self.op, kit_completo=True)])
        ruta = OrdenProduccionRutaCritica.objects.get(op=self.op)
        ruta.fecha_trazo = date(2026, 10, 1)
        ruta.save()
        self.assertIsNone(OrdenProduccionRutaCritica.objects.get(op=self.op).fecha_kit_completo)

    def test_op_cerrada_responde_409_con_mensaje_neutro(self):
        OrdenProduccion.objects.filter(pk=self.op.pk).update(estatus_op=OrdenProduccion.EstatusOrdenProduccion.COMPLETADO)
        resp = self._patch(kit_completo=True)
        self.assertEqual(resp.status_code, 409)
        self.assertIn("estatus «Completado»", resp.data["msg"])


class BordadoAvancesRegresionesTests(TestCase):
    """Regresiones de #521 (sucursal), #522 (filtro ?ob=) y #523 (PATCH legacy)."""

    URL = "/api/v1/produccion/bordado-avances/"

    @classmethod
    def setUpTestData(cls):
        moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.empresa = Empresa.objects.create(codigo="acme", razon_social="ACME SA")
        cls.mty = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="MTY")
        cls.gdl = Sucursal.objects.create(empresa=cls.empresa, codigo="GDL", nombre="GDL")
        cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente")
        cls.op = Usuario.objects.create(
            username="op@acme.test", email="op@acme.test",
            empresa=cls.empresa, sucursal_default=cls.mty,
        )
        # #1133: leer bordado-avances exige R-PRODUCCION-OB y su PATCH, E-PRODUCCION-OB.
        _conceder_permisos(cls.op, cls.empresa, ["R-PRODUCCION-OB", "E-PRODUCCION-OB"])
        cls.admin = Usuario.objects.create(
            username="adm@acme.test", email="adm@acme.test",
            empresa=cls.empresa, sucursal_default=cls.mty, is_admin_empresa=True,
        )

        def _ob(sucursal, folio):
            pedido = Pedido.objects.create(
                empresa=cls.empresa, sucursal=sucursal, cliente=cliente, moneda=moneda,
                persona_pagos="Pagos", correo_facturas="a@acme.test",
                telefono_pagos="8100000000", forma_pago="03", metodo_pago="PUE",
                uso_cfdi="G03",
            )
            return OrdenesBordado.objects.create(
                empresa=cls.empresa, sucursal=sucursal, pedido=pedido, folio_bordado=folio
            )

        cls.ob1 = _ob(cls.mty, "OB-1")
        cls.ob2 = _ob(cls.mty, "OB-2")
        cls.ob_gdl = _ob(cls.gdl, "OB-GDL")

    def _client(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def test_no_admin_no_crea_avance_en_ob_de_otra_sucursal(self):
        resp = self._client(self.op).post(
            self.URL,
            {"ob": self.ob_gdl.pk, "cantidad_bordada": 1, "puntadas_por_pieza": 1},
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("ob", resp.data)
        # El admin de empresa sí puede.
        resp = self._client(self.admin).post(
            self.URL,
            {"ob": self.ob_gdl.pk, "cantidad_bordada": 1, "puntadas_por_pieza": 1},
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.content)

    def test_filtro_ob_devuelve_solo_esa_ob(self):
        for ob in (self.ob1, self.ob2):
            BordadoAvances.objects.create(
                ob=ob, usuario=self.op, cantidad_bordada=1, puntadas_por_pieza=1
            )
        resp = self._client(self.op).get(self.URL, {"ob": self.ob1.pk})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual({r["ob"] for r in resp.json()}, {self.ob1.pk})

    def test_patch_no_borra_puntadas_total_de_avance_legacy(self):
        av = BordadoAvances.objects.create(
            ob=self.ob1, usuario=self.op, cantidad_bordada=10,
            puntadas_por_pieza=0, puntadas_total=80000,
        )
        resp = self._client(self.op).patch(
            f"{self.URL}{av.pk}/", {"comentario": "x"}, format="json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        av.refresh_from_db()
        self.assertEqual(av.puntadas_total, 80000)
        # Cambiar solo las piezas de un legacy tampoco lo borra.
        self._client(self.op).patch(
            f"{self.URL}{av.pk}/", {"cantidad_bordada": 5}, format="json"
        )
        av.refresh_from_db()
        self.assertEqual(av.puntadas_total, 80000)

    def test_patch_de_comentario_no_recalcula_avance_normal(self):
        av = BordadoAvances.objects.create(
            ob=self.ob1, usuario=self.op, cantidad_bordada=10,
            puntadas_por_pieza=100, puntadas_total=1000,
        )
        self._client(self.op).patch(f"{self.URL}{av.pk}/", {"comentario": "x"}, format="json")
        av.refresh_from_db()
        self.assertEqual(av.puntadas_total, 1000)


class MatrizPrendaProcesoOrdenesTests(TestCase):
    """EC-575: cada orden de trabajo revisa la matriz solo para su propio proceso.

    «Playera» está configurada solo con corte de manga y reflejante en HOMBROS; la
    talla además lleva bordado, que la categoría no admite.
    """

    @classmethod
    def setUpTestData(cls):
        from catalogo.models import CategoriaProducto, CategoriaProductoProceso

        cls.empresa = Empresa.objects.create(codigo="ec575p", razon_social="EC575P SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="M75", nombre="M75")
        for tipo_documento, serie in SERIES:
            SerieFolio.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, tipo_documento=tipo_documento, serie=serie)
        cls.usuario = Usuario.objects.create(
            username="ec575p", email="ec575p@x.test", empresa=cls.empresa, sucursal_default=cls.sucursal,
        )
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente")
        categoria = CategoriaProducto.objects.create(empresa=cls.empresa, nombre="Playera", codigo="PLA", descripcion="x")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera", categoria_producto=categoria)
        cls.talla = Talla.objects.create(nombre="M575p")
        for proceso, ubicacion in (("corte_manga", ""), ("reflejante", "HOMBROS")):
            CategoriaProductoProceso.objects.create(
                empresa=cls.empresa, categoria_producto=categoria, proceso=proceso, ubicacion=ubicacion
            )

    def _pedido(self, **talla):
        pedido = Pedido.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente, moneda=self.moneda,
            persona_pagos="P", correo_facturas="p@x.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        detalle = PedidoDetalle.objects.create(pedido=pedido, producto=self.producto)
        PedidoDetalleTalla.objects.create(
            pedido_detalle=detalle, talla=self.talla, cantidad=4,
            lleva_bordado=True, bordado_config={"ubicaciones": [{"codigo": "A"}]}, **talla,
        )
        return pedido

    def test_corte_de_manga_se_crea_aunque_el_bordado_no_se_admita(self):
        pedido = self._pedido(lleva_corte_manga=True, corte_manga_config={"tipo": "1"})
        orden = OrdenCorteMangaService.save({"pedido": pedido}, self.usuario)
        self.assertTrue(OrdenesCorteManga.objects.filter(pk=orden.pk, pedido=pedido).exists())

    def test_reflejante_revisa_su_propio_proceso(self):
        pedido = self._pedido(lleva_reflejante=True, reflejante_config=[{"posicion": "ESPALDA"}])
        with self.assertRaises(DRFValidationError) as ctx:
            OrdenReflejanteService.save({"pedido": pedido}, self.usuario)
        self.assertEqual(
            ctx.exception.detail,
            {"compatibilidad_proceso": ["La categoría «Playera» no admite Reflejante en «ESPALDA»."]},
        )
        self.assertFalse(OrdenesReflejante.objects.filter(pedido=pedido).exists())


class EditarOrdenServicioTests(TestCase):
    """PATCH/DELETE del detalle de reflejante y corte de manga (#755, #774-#778)."""

    FLAG = "lleva_reflejante"
    SERVICE = OrdenReflejanteService
    _crear_pedido = BaseOrdenTrabajoTests._crear_pedido
    _talla = BaseOrdenTrabajoTests._talla
    _save = BaseOrdenTrabajoTests._save

    @classmethod
    def setUpTestData(cls):
        BaseOrdenTrabajoTests.setUpTestData.__func__(cls)
        cls.admin = Usuario.objects.create(
            username="admin", email="admin@acme.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )

    def setUp(self):
        self.pedido, detalle = self._crear_pedido()
        self._talla(detalle, self.talla_ch, 10)
        self.orden = self._save(self.pedido)
        self.url = f"/api/v1/produccion/orden-reflejante/{self.orden.pk}/"

    def _patch(self, body, user=None):
        client = APIClient()
        client.force_authenticate(user=user or self.admin)
        return client.patch(self.url, body, format="json")

    def test_completar_sin_avances_rechaza(self):
        """#1138: Completado exige avances que cubran lo programado."""
        resp = self._patch({"estatus_reflejante": 5})
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("0 de 10", str(resp.data))

    def test_fecha_fin_no_se_escribe_por_patch(self):
        resp = self._patch({"fecha_fin": "2020-01-01T00:00:00Z", "prioridad": 2})
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertIsNone(resp.data["fecha_fin"])

    def test_completar_sella_fecha_fin_y_reabrir_la_limpia(self):
        ReflejanteAvances.objects.create(orden_r=self.orden, cantidad_aplicada=10, usuario=self.admin)
        resp = self._patch({"estatus_reflejante": 5})
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertIsNotNone(resp.data["fecha_fin"])
        resp = self._patch({"estatus_reflejante": 3})
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertIsNone(resp.data["fecha_fin"])

    def test_cancelada_no_se_edita_y_libera_cupo(self):
        self.assertTrue(OrdenReflejanteService.cantidades_asignadas_por_pedidos([self.pedido.pk])[0])
        client = APIClient()
        client.force_authenticate(user=self.admin)
        resp = client.post(f"{self.url}cancelar/", {"motivo": "Prueba"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        por_linea, sin_talla = OrdenReflejanteService.cantidades_asignadas_por_pedidos([self.pedido.pk])
        self.assertEqual((por_linea, sin_talla), ({}, {}))
        resp = self._patch({"estatus_reflejante": 3})
        self.assertEqual(resp.status_code, 400, resp.data)

    def test_prioridad_solo_1_2_o_3(self):
        self.assertEqual(self._patch({"prioridad": 2}).status_code, 200)
        self.assertEqual(self._patch({"prioridad": 999}).status_code, 400)

    def test_campos_no_editables_se_ignoran_y_put_es_405(self):
        folio = self.orden.folio_reflejante
        resp = self._patch({"folio_reflejante": "OTRO", "pedido": 0, "observaciones": "x"})
        self.assertEqual(resp.status_code, 200, resp.data)
        self.orden.refresh_from_db()
        self.assertEqual((self.orden.folio_reflejante, self.orden.pedido_id), (folio, self.pedido.pk))
        client = APIClient()
        client.force_authenticate(user=self.admin)
        self.assertEqual(client.put(self.url, {}, format="json").status_code, 405)

    def test_sin_codigo_de_la_seccion_no_edita_ni_borra(self):
        # EC-899 (262f714e): editar y borrar OR exige E-/D-PRODUCCION-OR en lugar
        # del departamento Producción (#774).
        estatus = self.orden.estatus_reflejante
        resp = self._patch({"estatus_reflejante": 3}, user=self.usuario)
        self.assertEqual(resp.status_code, 403, resp.data)
        self.assertIn("E-PRODUCCION-OR", str(resp.data["detail"]))
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        resp = client.delete(self.url)
        self.assertEqual(resp.status_code, 403, resp.data)
        self.assertIn("D-PRODUCCION-OR", str(resp.data["detail"]))
        self.orden.refresh_from_db()
        self.assertTrue(self.orden.activo)
        self.assertEqual(self.orden.estatus_reflejante, estatus)


class AvancesPiezasYSkuContratoTests(TestCase):
    """Documentación del contrato (no se ejecuta en CI; ver CLAUDE.md).

    - ``detalles[].sku`` en el retrieve de OB/OR/OCM: SKU de la variante
      producto+color+talla (``PedidoDetalleTalla.variante.sku``, o
      ``sku_muestra``), ``null`` si no hay. Sale de la misma query del config.
    - ``POST /reflejante-avances/`` ``{orden_r, cantidad, comentario?}`` y
      ``POST /corte-manga-avances/`` ``{ocm, cantidad, comentario?}``: usuario
      de la sesión; cantidad entera > 0; Σ avances ≤ Σ renglones de la orden
      (400 ``cantidad``); orden COMPLETADO/CANCELADO/inactiva → 400; gate
      ``_require_produccion``. ``DELETE /{id}/`` es borrado lógico con las
      mismas reglas. Sin PUT/PATCH.
    - Retrieve de OR/OCM: ``avances`` (``-fecha``) y ``resumen_avance``
      ``{cantidad_programada, cantidad_realizada_total, porcentaje_avance}``.
    - Retrieve de OCM: ``cantidad_pedido``/``cantidad_asignada``/
      ``cantidad_pendiente`` por renglón; ``cantidad_cubierta``/
      ``cantidad_contratada``/``cobertura_completa``/``otras_ordenes_del_pedido``.
    - Medido en producción (33 renglones): OB 7→7 queries, OR 6→7, OCM 3→7;
      constantes respecto al número de renglones.
    """

    def test_contrato_documentado(self):
        from produccion.api.serializers import resumen_avance_piezas
        det = [SimpleNamespace(cantidad=10), SimpleNamespace(cantidad=30)]
        av = [SimpleNamespace(cantidad=4), SimpleNamespace(cantidad=6)]
        self.assertEqual(
            resumen_avance_piezas(det, av),
            {"cantidad_programada": 40.0, "cantidad_realizada_total": 10.0, "porcentaje_avance": 25.0},
        )


class PedidosEspecialesAvanceContratoTests(TestCase):
    """Documentación del contrato (no se ejecuta en CI; ver CLAUDE.md).

    - Listado ``/pedidos-especiales/``: ``tallas_total``/``tallas_con_sku``/
      ``tallas_en_catalogo`` (tallas con cantidad > 0 de líneas de muestra),
      anotados con subconsultas: sigue en 1 query.
    - Detalle: ``detalles[].tallas[].avance`` =
      ``{surtido, bordado, reflejante, corte_manga}``; cada servicio
      ``{programado, realizado}`` o ``null`` si la talla no lo lleva. 2 queries
      constantes (picking + UNION ALL de renglones y avances). Avances por
      orden (reflejante, corte de manga, bordado sin talla) se reparten en
      proporción a lo programado por renglón.
    """

    def test_reparto_proporcional(self):
        from produccion.api.views import _repartir
        self.assertEqual(_repartir(10, [("a", 30), ("b", 20)]), {"a": 6, "b": 4})
        self.assertEqual(_repartir(99, [("a", 3), ("b", 2)]), {"a": 3, "b": 2})
        self.assertEqual(_repartir(0, [("a", 3)]), {})


class ContratoProduccionListadosYOnboardingMuestraTests(TestCase):
    """Documentación ejecutable (no es gate de CI).

    - ``pedidos-especiales`` (listado): ``fecha_compromiso`` (= ``fecha_entrega_max``
      de la clasificación), ``prendas_total``, ``piezas_total``, ``servicios`` y
      ``ordenes_produccion`` (OP activas), en la misma consulta.
    - ``orden-produccion`` (listado): ``pedido_folio`` vía ``select_related``.
    - Onboarding de OP: cada renglón lleva ``producto_variante_id`` o
      ``variante_produccion_id`` (uno de los dos); con variante de producción el
      BOM sale de ella y ``pedido_detalle`` se toma de su línea de muestra.
    - ``variantes-produccion``: id, sku, nombre, talla/color, pedido_folio y
      ``tiene_bom``.
    """

    def test_contrato_documentado(self):
        from produccion.api.serializers import (
            OrdenProduccionListSerializer, PedidoEspecialListSerializer, VarianteProduccionListSerializer,
        )
        self.assertIn("pedido_folio", OrdenProduccionListSerializer.Meta.fields)
        for campo in ("fecha_compromiso", "prendas_total", "piezas_total", "servicios", "ordenes_produccion"):
            self.assertIn(campo, PedidoEspecialListSerializer.Meta.fields)
        self.assertIn("tiene_bom", VarianteProduccionListSerializer.Meta.fields)


# --- EC-880: datos para el PDF de OP, OB, OR y OCM ----------------------------


class _DetallesOrdenesEC880Base(TestCase):
    """Una empresa con dos pedidos del mismo cliente: uno con la foto del cliente
    llena (``cliente_*`` del pedido) y otro sin foto (respaldo al ``Cliente``
    vivo). OB, OR y OCM sobre cada pedido y una OP que cubre ambos."""

    URL_OP = "/api/v1/produccion/orden-produccion/onboarding/"

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="ec880", razon_social="EC880 SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="E88", nombre="Matriz")
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.usuario = Usuario.objects.create(
            username="ec880@acme.test", email="ec880@acme.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.cliente = Cliente.objects.create(
            empresa=cls.empresa, nombre="Cliente Vivo", razon_social="CLIENTE VIVO SA",
            rfc="CVI010101AA1",
        )
        cls.pedido_foto = cls._pedido(
            cliente_nombre="Foto Nombre", cliente_razon_social="FOTO SA", cliente_rfc="FOT010101AA1",
        )
        cls.pedido_vivo = cls._pedido()
        comun = {"empresa": cls.empresa, "sucursal": cls.sucursal}
        cls.ordenes = {}
        for etiqueta, pedido in (("foto", cls.pedido_foto), ("vivo", cls.pedido_vivo)):
            cls.ordenes[("ob", etiqueta)] = OrdenesBordado.objects.create(
                folio_bordado=f"OB-880-{etiqueta}", pedido=pedido, **comun)
            cls.ordenes[("or", etiqueta)] = OrdenesReflejante.objects.create(
                folio_reflejante=f"OR-880-{etiqueta}", pedido=pedido, **comun)
            cls.ordenes[("ocm", etiqueta)] = OrdenesCorteManga.objects.create(
                folio_ocm=f"OCM-880-{etiqueta}", pedido=pedido, **comun)
        cls.op = OrdenProduccion.objects.create(folio_op="OP-880-1", pedido=cls.pedido_foto, **comun)
        from produccion.api.serializers import ligar_pedidos_op
        ligar_pedidos_op(cls.op, [cls.pedido_foto, cls.pedido_vivo])

    @classmethod
    def _pedido(cls, **extra):
        return Pedido.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, cliente=cls.cliente, moneda=cls.moneda,
            persona_pagos="Pagos", correo_facturas="f@acme.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03", **extra,
        )

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(self.usuario)

    def _detalle_op(self, op=None):
        resp = self.client.get(self.URL_OP, {"op_id": (op or self.op).pk})
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        return resp.json()


class ClienteEnDetallesDeOrdenesTests(_DetallesOrdenesEC880Base):
    """``pedido_vinculado.cliente`` en OB/OR/OCM (y OP) y ``pedidos[].cliente``
    en el detalle de la OP: la foto del pedido manda; dato vacío -> cliente vivo."""

    URLS = {
        "ob": "/api/v1/produccion/orden-bordado/",
        "or": "/api/v1/produccion/orden-reflejante/",
        "ocm": "/api/v1/produccion/orden-corte-manga/",
    }

    def _esperado(self, etiqueta):
        if etiqueta == "foto":
            return {"id": self.cliente.pk, "nombre": "Foto Nombre", "razon_social": "FOTO SA",
                    "rfc": "FOT010101AA1"}
        return {"id": self.cliente.pk, "nombre": "Cliente Vivo", "razon_social": "CLIENTE VIVO SA",
                "rfc": "CVI010101AA1"}

    def test_ob_or_ocm_traen_el_cliente_en_pedido_vinculado(self):
        for tipo, url in self.URLS.items():
            for etiqueta in ("foto", "vivo"):
                with self.subTest(tipo=tipo, etiqueta=etiqueta):
                    orden = self.ordenes[(tipo, etiqueta)]
                    resp = self.client.get(f"{url}{orden.pk}/")
                    self.assertEqual(resp.status_code, 200)
                    vinculado = resp.json()["pedido_vinculado"]
                    self.assertEqual(vinculado["id"], orden.pedido_id)
                    self.assertIn("folio", vinculado)
                    self.assertEqual(vinculado["cliente"], self._esperado(etiqueta))

    def test_foto_parcial_no_se_mezcla_con_el_cliente_vivo(self):
        """La foto se usa en bloque: un dato vacío queda ``None``, no se toma del
        cliente vivo (podría ser otro cliente)."""
        Pedido.objects.filter(pk=self.pedido_foto.pk).update(cliente_rfc="")
        orden = self.ordenes[("ob", "foto")]
        cliente = self.client.get(f"{self.URLS['ob']}{orden.pk}/").json()["pedido_vinculado"]["cliente"]
        self.assertEqual(
            cliente,
            {"id": self.cliente.pk, "nombre": "Foto Nombre", "razon_social": "FOTO SA", "rfc": None},
        )

    def test_detalle_op_trae_cliente_por_pedido_principal_primero(self):
        data = self._detalle_op()
        self.assertEqual(
            data["pedidos"],
            [
                {"id": self.pedido_foto.pk, "folio": self.pedido_foto.folio, "cliente": self._esperado("foto")},
                {"id": self.pedido_vivo.pk, "folio": self.pedido_vivo.folio, "cliente": self._esperado("vivo")},
            ],
        )
        self.assertEqual(data["pedido_vinculado"]["cliente"], self._esperado("foto"))

    def test_retrieve_op_trae_cliente_por_pedido(self):
        """``/orden-produccion/{id}/`` lleva el mismo ``pedidos[]`` que el detalle
        ``onboarding/?op_id=``."""
        resp = self.client.get(f"/api/v1/produccion/orden-produccion/{self.op.pk}/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["pedidos"], self._detalle_op()["pedidos"])
        self.assertEqual(
            [p["cliente"] for p in resp.json()["pedidos"]], [self._esperado("foto"), self._esperado("vivo")])

    def test_op_sin_pedido_no_trae_pedido_vinculado(self):
        op = OrdenProduccion.objects.create(empresa=self.empresa, sucursal=self.sucursal, folio_op="OP-880-SP")
        data = self._detalle_op(op)
        self.assertIsNone(data["pedido_vinculado"])
        self.assertEqual(data["pedidos"], [])

    def test_listado_de_op_no_cambia_su_forma_de_pedidos(self):
        filas = self.client.get("/api/v1/produccion/orden-produccion/").json()
        fila = next(f for f in filas if f["op_id"] == self.op.pk)
        self.assertEqual(
            fila["pedidos"],
            [{"id": self.pedido_foto.pk, "folio": self.pedido_foto.folio},
             {"id": self.pedido_vivo.pk, "folio": self.pedido_vivo.folio}],
        )


class FechasEnDetallesOcmYOpTests(_DetallesOrdenesEC880Base):
    """``fecha_pedido``/``fecha_vence`` en el detalle de la OCM y de la OP, con
    los mismos valores que sus listados."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        confirmacion = timezone.make_aware(timezone.datetime(2026, 10, 1, 12, 0))
        Pedido.objects.filter(pk=cls.pedido_foto.pk).update(clasificacion="B", fecha_confirmacion=confirmacion)

    def _fechas(self, data):
        return data["fecha_pedido"], data["fecha_vence"]

    def test_ocm_detalle_igual_al_listado(self):
        orden = self.ordenes[("ocm", "foto")]
        detalle = self.client.get(f"/api/v1/produccion/orden-corte-manga/{orden.pk}/").json()
        fila = next(f for f in self.client.get("/api/v1/produccion/orden-corte-manga/").json() if f["id"] == orden.pk)
        self.assertEqual(self._fechas(detalle), self._fechas(fila))
        # Clasificación B: 8 días máximos desde la confirmación.
        self.assertEqual(detalle["fecha_vence"], "2026-10-09")
        self.assertEqual(detalle["fecha_pedido"], str(timezone.localdate(self.pedido_foto.created_at)))

    def test_ocm_sin_clasificacion_vence_null(self):
        orden = self.ordenes[("ocm", "vivo")]
        detalle = self.client.get(f"/api/v1/produccion/orden-corte-manga/{orden.pk}/").json()
        self.assertIsNone(detalle["fecha_vence"])
        self.assertIsNotNone(detalle["fecha_pedido"])

    def test_op_detalle_igual_al_listado(self):
        detalle = self._detalle_op()
        fila = next(f for f in self.client.get("/api/v1/produccion/orden-produccion/").json() if f["op_id"] == self.op.pk)
        self.assertEqual(self._fechas(detalle), self._fechas(fila))
        self.assertEqual(detalle["fecha_vence"], "2026-10-09")

    def test_op_sin_pedido_fechas_null(self):
        op = OrdenProduccion.objects.create(empresa=self.empresa, sucursal=self.sucursal, folio_op="OP-880-SF")
        self.assertEqual(self._fechas(self._detalle_op(op)), (None, None))


class ConsumosResumenDetalleOpTests(_DetallesOrdenesEC880Base):
    """``consumos_resumen`` del detalle de la OP: planeado = cantidad del
    material en el consumo inicial (primer encabezado con renglones), 0 si no
    está; actual = suma; ajustes = actual - planeado. ``consumos`` no cambia."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.mtr = UnidadMedida.objects.create(clave="mtr", nombre="Metro")
        cls.tela = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Tela",
                                           unidad_medida=cls.mtr)
        cls.hilo = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Hilo")
        cls.boton = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Boton")

    def _consumo(self, *renglones):
        consumo = ConsumoProduccion.objects.create(op=self.op)
        for producto, cantidad in renglones:
            ConsumoProduccionDetalle.objects.create(
                consumo_produccion=consumo, producto=producto, cantidad=Decimal(cantidad))
        return consumo

    def test_sin_consumos_lista_vacia(self):
        data = self._detalle_op()
        self.assertEqual(data["consumos_resumen"], [])
        self.assertEqual(data["consumos"], [])

    def test_encabezado_vacio_previo_no_es_el_inicial(self):
        self._consumo()  # POST /consumo/ sin renglones
        self._consumo((self.tela, "120"), (self.hilo, "9"))
        resumen = {r["producto"]: r for r in self._detalle_op()["consumos_resumen"]}
        self.assertEqual(resumen[self.tela.pk]["planeado"], "120.0000")
        self.assertEqual(resumen[self.hilo.pk]["planeado"], "9.0000")

    def test_ajustes_con_signo_y_material_solo_en_ajuste(self):
        self._consumo((self.tela, "120"), (self.hilo, "9"))
        self._consumo((self.tela, "10"))
        self._consumo((self.tela, "-4"), (self.boton, "3"))
        self._consumo()  # vacío al final: tampoco cuenta
        data = self._detalle_op()
        sin_color = {"producto_variante": None, "producto_variante_sku": None}
        self.assertEqual(data["consumos_resumen"], [
            {"producto": self.tela.pk, "producto_nombre": "Tela", **sin_color, "unidad": "MTR",
             "planeado": "120.0000", "ajustes": "6.0000", "actual": "126.0000"},
            {"producto": self.hilo.pk, "producto_nombre": "Hilo", **sin_color, "unidad": None,
             "planeado": "9.0000", "ajustes": "0.0000", "actual": "9.0000"},
            {"producto": self.boton.pk, "producto_nombre": "Boton", **sin_color, "unidad": None,
             "planeado": "0.0000", "ajustes": "3.0000", "actual": "3.0000"},
        ])
        # ``consumos`` (historial) conserva su forma: un elemento por encabezado
        # (y, por renglón, el color de la materia prima: fase 1 MP).
        self.assertEqual(len(data["consumos"]), 4)
        self.assertEqual(set(data["consumos"][0]), {"consumo_produccion_id", "detalles"})
        self.assertEqual(
            set(data["consumos"][0]["detalles"][0]),
            {"producto", "producto_nombre", "producto_variante", "producto_variante_sku", "cantidad"})

    def test_resumen_no_crece_en_consultas_con_los_renglones(self):
        self._consumo((self.tela, "120"), (self.hilo, "9"))
        with CaptureQueriesContext(connection) as uno:
            self._detalle_op()
        for _ in range(3):
            self._consumo((self.tela, "1"), (self.boton, "1"))
        with CaptureQueriesContext(connection) as varios:
            self._detalle_op()
        self.assertEqual(len(varios), len(uno))


class _OpRealEC880Base(_DetallesOrdenesEC880Base):
    """OP creada con ``save_orden_produccion`` (consumo real con desperdicio):
    dos variantes con BOM (uno con un insumo inactivo) y existencias de sobra."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.pza = UnidadMedida.objects.create(clave="pza", nombre="Pieza")
        cls.mtr = UnidadMedida.objects.create(clave="mtr", nombre="Metro")
        color = Color.objects.create(nombre="Azul", codigo="AZU", codigo_hex="#0000FF")
        cls.talla_m = Talla.objects.create(nombre="M")
        cls.talla_g = Talla.objects.create(nombre="G")
        playera = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera")
        cls.var_m = ProductoVariante.objects.create(
            producto=playera, empresa=cls.empresa, color=color, talla=cls.talla_m, sku="EC880-M", precio_base="1")
        cls.var_g = ProductoVariante.objects.create(
            producto=playera, empresa=cls.empresa, color=color, talla=cls.talla_g, sku="EC880-G", precio_base="1")
        cls.tela = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Tela",
                                           cod_proscai="TEL-1", unidad_medida=cls.mtr)
        cls.hilo = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Hilo")
        cls.boton = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Boton")
        cls.boms = {}
        for var, tela in ((cls.var_m, "1.25"), (cls.var_g, "1.37")):
            bom = ListaMaterialBom.objects.create(empresa=cls.empresa, producto_variante=var)
            BomDetalle.objects.create(bom=bom, componente=cls.tela, cantidad=Decimal(tela), unidad=cls.mtr,
                                      desperdicio=Decimal("7.5"))
            BomDetalle.objects.create(bom=bom, componente=cls.hilo, cantidad=Decimal("0.33"), unidad=cls.pza)
            BomDetalle.objects.create(bom=bom, componente=cls.boton, cantidad=Decimal("2"), unidad=cls.pza,
                                      desperdicio=Decimal("10"), activo=False)
            cls.boms[var.pk] = bom
        almacen = Almacen.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, codigo="A880", nombre="A")
        for producto in (cls.tela, cls.hilo, cls.boton):
            Existencia.objects.create(almacen=almacen, producto=producto, cantidad=Decimal("100000"))
        SerieFolio.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, tipo_documento="ORDEN_PRODUCCION",
                                  serie="OP")
        resultado = OrdenProduccionService.save_orden_produccion(
            {
                "empresa": cls.empresa, "sucursal": cls.sucursal, "pedido": cls.pedido_foto,
                "orden_produccion_detalle": [
                    {"producto_variante": cls.var_m, "bom": cls.boms[cls.var_m.pk], "cantidad": Decimal("13"),
                     "unidad": cls.pza},
                    {"producto_variante": cls.var_g, "bom": cls.boms[cls.var_g.pk], "cantidad": Decimal("7"),
                     "unidad": cls.pza},
                ],
            },
            cls.usuario,
        )
        cls.op_real = resultado["op"]


class RenglonesInactivosOpTests(_OpRealEC880Base):
    """Un renglón de la OP dado de baja (``activo=False``) ya no cuenta en el
    detalle (onboarding), en el retrieve ni en el costo por pieza."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.inactivo = OrdenProduccionDetalle.objects.create(
            op=cls.op_real, bom=cls.boms[cls.var_m.pk], producto_variante=cls.var_m,
            cantidad=Decimal("500"), unidad=cls.pza, activo=False,
        )

    def test_detalle_onboarding_no_cuenta_el_renglon_inactivo(self):
        productos = self._detalle_op(self.op_real)["productos"]
        self.assertEqual(len(productos), 1)
        self.assertEqual(productos[0]["cantidades"]["total"], 20)
        tallas = {t["talla"]: t["cantidad"] for t in productos[0]["cantidades"]["tallas"]}
        self.assertEqual(tallas, {"M": 13, "G": 7})
        hilo = next(h for h in productos[0]["habilitacion"] if h["descripcion"] == "Hilo")
        self.assertEqual(hilo["total"], 6.6)  # 20 piezas × 0.33, sin las 500 inactivas

    def test_retrieve_no_devuelve_el_renglon_inactivo(self):
        resp = self.client.get(f"/api/v1/produccion/orden-produccion/{self.op_real.pk}/")
        self.assertEqual(resp.status_code, 200)
        ids = {r["op_detalle_id"] for r in resp.json()["orden_produccion_detalle"]}
        self.assertNotIn(self.inactivo.pk, ids)
        self.assertEqual(len(ids), 2)

    def test_costo_por_pieza_divide_solo_entre_piezas_activas(self):
        from produccion.services.costo_produccion import costo_unitario_produccion
        mov = MovimientoInventario.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, tipo_movimiento="SALIDA", usuario=self.usuario,
            op=OrdenProduccion.objects.create(empresa=self.empresa, sucursal=self.sucursal, folio_op="OP-880-C"),
        )
        MovimientoInventarioDetalle.objects.create(
            movimiento_inventario=mov, producto=self.tela, cantidad=Decimal("10"), costo_unitario=Decimal("20"))
        op = mov.op
        OrdenProduccionDetalle.objects.create(op=op, bom=self.boms[self.var_m.pk], producto_variante=self.var_m,
                                              cantidad=Decimal("4"), unidad=self.pza)
        OrdenProduccionDetalle.objects.create(op=op, bom=self.boms[self.var_m.pk], producto_variante=self.var_m,
                                              cantidad=Decimal("96"), unidad=self.pza, activo=False)
        # 200 MXN de materiales entre 4 piezas activas (antes: entre 100).
        self.assertEqual(costo_unitario_produccion(op), Decimal("50"))


class HabilitacionConDesperdicioTests(_OpRealEC880Base):
    """``productos[].habilitacion_con_desperdicio`` aplica el desperdicio con la
    fórmula del consumo real: por material, su suma es el planeado del consumo
    inicial. ``habilitacion`` conserva su valor (sin desperdicio)."""

    def test_suma_por_material_igual_al_consumo_real(self):
        data = self._detalle_op(self.op_real)
        planeado = {r["producto_nombre"]: Decimal(r["planeado"]) for r in data["consumos_resumen"]}
        suma = {}
        for producto in data["productos"]:
            for fila in producto["habilitacion_con_desperdicio"]:
                suma[fila["descripcion"]] = suma.get(fila["descripcion"], Decimal("0")) + Decimal(fila["total"])
        self.assertEqual(suma, planeado)
        # 13 × 1.25 × 1.075 + 7 × 1.37 × 1.075 = 17.4688 + 10.3093
        self.assertEqual(suma["Tela"], Decimal("27.7781"))
        self.assertNotIn("Boton", suma)  # insumo inactivo del BOM: ni consumo ni habilitación

    def test_habilitacion_original_sin_cambios(self):
        producto = self._detalle_op(self.op_real)["productos"][0]
        tela = next(h for h in producto["habilitacion"] if h["descripcion"] == "Tela")
        self.assertEqual(
            tela, {"codigo": "TEL-1", "descripcion": "Tela", "unidad": "MTR", "total": 25.84, "variante": None})
        tela_d = next(h for h in producto["habilitacion_con_desperdicio"] if h["descripcion"] == "Tela")
        self.assertEqual(
            tela_d, {"codigo": "TEL-1", "descripcion": "Tela", "unidad": "MTR", "total": "27.7781", "variante": None})

    def test_codigo_del_material_es_la_clave_de_proscai(self):
        """#1689: el ``codigo`` de la habilitación es ``Producto.clave_material``:
        ``cod_proscai`` aunque ``codigo`` sea distinto y, si sólo trae espacios, ``codigo``."""
        Producto.objects.filter(pk=self.tela.pk).update(codigo="60001", cod_proscai="1FE00-NEG")
        Producto.objects.filter(pk=self.hilo.pk).update(codigo="60002", cod_proscai="   ")

        producto = self._detalle_op(self.op_real)["productos"][0]

        for campo in ("habilitacion", "habilitacion_con_desperdicio"):
            with self.subTest(campo=campo):
                self.assertEqual(
                    {h["descripcion"]: h["codigo"] for h in producto[campo]}, {"Tela": "1FE00-NEG", "Hilo": "60002"},
                )


class ConsultasDetalleYListadoOpEC880Tests(_OpRealEC880Base):
    """El detalle de la OP (onboarding/?op_id=) no crece en consultas con el
    número de pedidos, renglones o consumos, y el listado de OP no cambia."""

    #: Consultas del detalle: OP con sus FK de encabezado (el alcance va en la
    #: misma consulta; antes era un ``exists`` aparte) + renglones + BOM +
    #: consumos + sus renglones + pedidos ligados.
    CONSULTAS_DETALLE = 6
    #: Listado: OPs + ``op_pedidos`` precargados (sin cambios en EC-880).
    CONSULTAS_LISTADO = 2

    def _contar(self, url, params=None):
        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get(url, params or {})
        self.assertEqual(resp.status_code, 200)
        return len(ctx.captured_queries)

    def _otro_pedido(self, n):
        return self._pedido(cliente_nombre=f"Otro {n}", cliente_razon_social=f"OTRO {n} SA", cliente_rfc="")

    def test_detalle_constante_con_mas_pedidos_y_consumos(self):
        base = self._contar(self.URL_OP, {"op_id": self.op_real.pk})
        from produccion.api.serializers import ligar_pedidos_op
        ligar_pedidos_op(self.op_real, [self.pedido_foto] + [self._otro_pedido(i) for i in range(4)])
        ConsumoProduccion.objects.create(op=self.op_real)
        con_mas = self._contar(self.URL_OP, {"op_id": self.op_real.pk})
        self.assertEqual(con_mas, base)
        self.assertEqual(base, self.CONSULTAS_DETALLE)

    def test_retrieve_constante_con_mas_pedidos(self):
        url = f"/api/v1/produccion/orden-produccion/{self.op_real.pk}/"
        base = self._contar(url)
        from produccion.api.serializers import ligar_pedidos_op
        ligar_pedidos_op(self.op_real, [self.pedido_foto] + [self._otro_pedido(i) for i in range(4)])
        self.assertEqual(self._contar(url), base)
        self.assertEqual(len(self.client.get(url).json()["pedidos"]), 5)

    def test_listado_no_crece_con_las_ops(self):
        base = self._contar("/api/v1/produccion/orden-produccion/")
        for i in range(3):
            op = OrdenProduccion.objects.create(
                empresa=self.empresa, sucursal=self.sucursal, folio_op=f"OP-880-L{i}", pedido=self._otro_pedido(i))
            from produccion.api.serializers import ligar_pedidos_op
            ligar_pedidos_op(op)
        self.assertEqual(self._contar("/api/v1/produccion/orden-produccion/"), base)
        self.assertEqual(base, self.CONSULTAS_LISTADO)



class OrdenProduccionPedidosLigadosTests(TestCase):
    """#1089: ``pedidos_ids`` (y ``pedido``) solo ligan pedidos activos, no
    cancelados, de la sucursal de la OP y dentro del alcance del usuario.
    Reutiliza el escenario de ``OrdenProduccionPedidoOpcionalTests``."""

    URL = OrdenProduccionPedidoOpcionalTests.URL
    # Se reutiliza la función, no el classmethod ya ligado: ligado a la otra clase,
    # sembraba los atributos en ella y aquí faltaban (``self.empresa``).
    setUpTestData = classmethod(OrdenProduccionPedidoOpcionalTests.setUpTestData.__func__)
    _client = OrdenProduccionPedidoOpcionalTests._client
    _body = OrdenProduccionPedidoOpcionalTests._body
    _pedido_muestra = OrdenProduccionPedidoOpcionalTests._pedido_muestra
    _segunda_sucursal = OrdenProduccionPedidoOpcionalTests._segunda_sucursal

    def _crear(self, *pedidos, client=None):
        body = self._body()
        body["pedidos_ids"] = [p.pk for p in pedidos]
        return (client or _alta_op(self.usuario)).post(self.URL, body, format="json")

    def test_dos_pedidos_de_la_sucursal_se_ligan(self):
        resp = self._crear(self._pedido_muestra(), self._pedido_muestra())
        self.assertEqual(resp.status_code, 201, resp.data)

    def test_pedido_inactivo_rechaza(self):
        inactivo = self._pedido_muestra()
        Pedido.objects.filter(pk=inactivo.pk).update(activo=False)
        resp = self._crear(self._pedido_muestra(), inactivo)
        self.assertEqual(resp.status_code, 400, resp.data)

    def test_pedido_cancelado_rechaza(self):
        cancelado = self._pedido_muestra()
        Pedido.objects.filter(pk=cancelado.pk).update(estatus=Pedido.ESTATUS_CANCELADO)
        resp = self._crear(self._pedido_muestra(), cancelado)
        self.assertEqual(resp.status_code, 400, resp.data)

    def test_pedido_de_otra_sucursal_rechaza_aunque_el_usuario_la_vea(self):
        suc = self._segunda_sucursal()
        resp = self._crear(self._pedido_muestra(), self._pedido_muestra(sucursal=suc))
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("otra sucursal", str(resp.data))

    def test_no_admin_no_liga_pedido_fuera_de_su_alcance(self):
        suc = self._segunda_sucursal()
        limitado = Usuario.objects.create(
            username="op-lim2", email="lim2@acme-op.test", empresa=self.empresa, sucursal_default=suc,
        )
        limitado.sucursales.add(suc)
        _conceder_permisos(limitado, self.empresa, ["C-PRODUCCION-OP"])  # crear OP (EC-899)
        body = self._body()
        body["sucursal"] = suc.pk
        body["pedidos_ids"] = [self._pedido_muestra().pk]  # de la sucursal 1, que no ve
        resp = _alta_op(limitado).post(self.URL, body, format="json")
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertNotIn("otra sucursal", str(resp.data))  # mismo mensaje que un pk inexistente


class SalidaMaquilaReglasTests(TestCase):
    """#1088: tope total de piezas por OP y precio > 0. #1091: serie SM por
    sucursal, dada de alta al primer uso."""

    URL = "/api/v1/produccion/salidas-maquila/"

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="acme-sm", razon_social="acme-sm SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="Matriz")
        cls.sucursal2 = Sucursal.objects.create(empresa=cls.empresa, codigo="SLP", nombre="Segunda")
        SerieFolio.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, tipo_documento="Salida a Maquila", serie="SM",
            relleno_ceros=5, separador="-",
        )
        cls.usuario = Usuario.objects.create(
            username="sm-user", email="sm@acme-sm.test", empresa=cls.empresa, is_admin_empresa=True,
        )
        from terceros.models import Proveedor

        # Moneda y catálogos SAT son NOT NULL en ``proveedores``.
        cls.maquilero = Proveedor.objects.create(
            empresa=cls.empresa, nombre="Maquila SA", es_maquilero=True,
            moneda=Moneda.objects.create(codigo_iso="MXN", nombre="Peso"),
            sat_regimen_fiscal=SatRegimenFiscal.objects.get_or_create(
                codigo="601", defaults={"descripcion": "General de Ley"})[0],
            sat_forma_pago=SatFormaPago.objects.get_or_create(
                codigo="03", defaults={"descripcion": "Transferencia"})[0],
            sat_metodo_pago=SatMetodoPago.objects.get_or_create(
                codigo="PUE", defaults={"descripcion": "Pago en una sola exhibición"})[0],
        )
        unidad = UnidadMedida.objects.create(clave="PZA", nombre="Pieza")
        cls.op = OrdenProduccion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, folio_op="OP-SM-1",
            centro_confeccion=cls.maquilero, costo_maquila_unitario=Decimal("10"),
        )
        cls.det = OrdenProduccionDetalle.objects.create(
            op=cls.op, bom=ListaMaterialBom.objects.create(empresa=cls.empresa),  # bom_id es NOT NULL
            cantidad=Decimal("5"), unidad=unidad,
        )

    def _post(self, **body):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        return client.post(self.URL, {"op": self.op.pk, **body}, format="json")

    def test_tope_total_por_op(self):
        self.assertEqual(self._post(detalles=[{"op_detalle": self.det.pk, "cantidad": "3"}]).status_code, 201)
        resp = self._post(detalles=[{"cantidad": "3", "descripcion": "libre"}])
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("quedan 2", str(resp.data))

    def test_canceladas_no_cuentan(self):
        resp = self._post()
        self.assertEqual(resp.status_code, 201, resp.data)
        SalidaMaquila.objects.filter(pk=resp.data["id"]).update(estatus=SalidaMaquila.Estatus.CANCELADA)
        self.assertEqual(self._post().status_code, 201)

    def test_folio_ocupado_se_salta(self):
        """#1957: como en otra sucursal con la misma serie; antes 500 en cada intento."""
        folios = []
        for _ in range(2):
            SerieFolio.objects.filter(sucursal=self.sucursal, tipo_documento="Salida a Maquila").update(folio_actual=0)
            resp = self._post(detalles=[{"cantidad": "1", "descripcion": "libre"}])
            self.assertEqual(resp.status_code, 201, resp.data)
            folios.append(resp.data["folio"])
        self.assertEqual(folios, ["SM-00001", "SM-00002"])

    def test_precio_cero_rechaza(self):
        resp = self._post(detalles=[{"op_detalle": self.det.pk, "cantidad": "1", "precio_unitario": "0"}])
        self.assertEqual(resp.status_code, 400, resp.data)

    def test_op_sin_costo_y_sin_precio_rechaza(self):
        OrdenProduccion.objects.filter(pk=self.op.pk).update(costo_maquila_unitario=None)
        resp = self._post()
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("precio_unitario", resp.data)

    def test_sucursal_sin_serie_la_da_de_alta(self):
        OrdenProduccion.objects.filter(pk=self.op.pk).update(sucursal=self.sucursal2)
        resp = self._post()
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertTrue(resp.data["folio"].startswith(f"SM{self.sucursal2.pk}-"))
        self.assertTrue(
            SerieFolio.objects.filter(sucursal=self.sucursal2, tipo_documento="Salida a Maquila").exists()
        )


class SalidaMaquilaAlcanceTests(TestCase):
    """EC-871: la SM se acota a las sucursales del usuario (como la OP) y sin
    permiso de producción responde 403. Mismos datos que ``SalidaMaquilaReglasTests``."""

    URL = SalidaMaquilaReglasTests.URL
    setUpTestData = classmethod(SalidaMaquilaReglasTests.setUpTestData.__func__)
    _post = SalidaMaquilaReglasTests._post

    def _cliente(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def _usuario_sucursal2(self, **extra):
        u = Usuario.objects.create(username=f"sm-s2-{len(extra)}", email=f"s2-{len(extra)}@acme-sm.test",
                                   empresa=self.empresa, sucursal_default=self.sucursal2, **extra)
        return u

    def test_otra_sucursal_no_ve_la_sm(self):
        self.assertEqual(self._post().status_code, 201)
        sm = SalidaMaquila.objects.get(op=self.op)
        # #1226: leer SM exige R-PRODUCCION-OP. Con el permiso, lo que se mide es
        # el alcance por sucursal, no el 403.
        usuario = self._usuario_sucursal2()
        _conceder_permisos(usuario, self.empresa, ["R-PRODUCCION-OP"])
        otro = self._cliente(usuario)
        resp = otro.get(self.URL)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json(), [])
        self.assertEqual(otro.get(f"{self.URL}{sm.pk}/").status_code, 404)

    def test_alta_sobre_op_de_otra_sucursal_rechaza(self):
        u = self._usuario_sucursal2(is_admin_empresa=False)
        with mock.patch("produccion.api.views._require_produccion"):
            resp = self._cliente(u).post(self.URL, {"op": self.op.pk}, format="json")
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("op", resp.data)

    def test_sin_permiso_403(self):
        u = self._usuario_sucursal2(is_admin_empresa=False)
        resp = self._cliente(u).post(self.URL, {"op": self.op.pk}, format="json")
        self.assertEqual(resp.status_code, 403, resp.data)


class SalidaMaquilaOrigenServicioTests(SalidaMaquilaReglasTests):
    """#1220-#1222: SM con origen OB u OR, mensajes y forma de los 400.
    Reutiliza empresa, serie, maquilero y usuario de ``SalidaMaquilaReglasTests``."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente SM")
        cls.pedido = Pedido.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, cliente=cliente,
            moneda=Moneda.objects.get(codigo_iso="MXN"), persona_pagos="Pagos", correo_facturas="f@acme-sm.test",
            telefono_pagos="8100000000", forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        pd = PedidoDetalle.objects.create(pedido=cls.pedido, producto_nombre_externo="Playera")
        producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera SM")
        cls.ob = OrdenesBordado.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, pedido=cls.pedido, folio_bordado="OB-SM-1",
            proveedor=cls.maquilero,
        )
        cls.ob_det = OrdenBordadoDetalle.objects.create(ob=cls.ob, pedido_detalle=pd, cantidad=10)
        cls.orr = OrdenesReflejante.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, pedido=cls.pedido, folio_reflejante="OR-SM-1",
        )
        cls.or_det = OrdenReflejanteDetalle.objects.create(orden_r=cls.orr, pedido_detalle=pd, producto=producto,
                                                           cantidad=20)
        cls.orr2 = OrdenesReflejante.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, pedido=cls.pedido, folio_reflejante="OR-SM-2",
        )
        cls.or2_det = OrdenReflejanteDetalle.objects.create(orden_r=cls.orr2, pedido_detalle=pd, producto=producto,
                                                            cantidad=5)

    def _alta(self, body):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        return client.post(self.URL, body, format="json")

    def _or(self, cantidad="5", **extra):
        return {"orden_r": self.orr.pk, "centro_confeccion": self.maquilero.pk,
                "detalles": [{"or_detalle": self.or_det.pk, "cantidad": cantidad, "precio_unitario": "3"}], **extra}

    def test_ob_sin_centro_toma_el_proveedor(self):
        resp = self._alta({"ob": self.ob.pk, "detalles": [
            {"ob_detalle": self.ob_det.pk, "cantidad": "4", "precio_unitario": "2"}]})
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data["origen"], "OB")
        self.assertEqual(resp.data["folio_display"], f"{resp.data['folio']} · OB-SM-1")

    def test_centro_de_bordado_recibe_ob_pero_no_op_ni_or(self):
        type(self.maquilero).objects.filter(pk=self.maquilero.pk).update(es_maquilero=False, es_bordador=True)
        resp = self._alta({"ob": self.ob.pk, "detalles": [
            {"ob_detalle": self.ob_det.pk, "cantidad": "4", "precio_unitario": "2"}]})
        self.assertEqual(resp.status_code, 201, resp.data)
        for body in (self._or(), {"op": self.op.pk}):
            resp = self._alta(body)
            self.assertEqual(resp.status_code, 400, resp.data)
            self.assertIn("centro_confeccion", resp.data)

        type(self.maquilero).objects.filter(pk=self.maquilero.pk).update(activo=False)
        resp = self._alta({"ob": self.ob.pk, "detalles": [
            {"ob_detalle": self.ob_det.pk, "cantidad": "1", "precio_unitario": "2"}]})
        self.assertEqual(resp.status_code, 400, resp.data)

    def test_rechazo_del_centro_dice_la_causa_en_la_ob(self):
        """EC-1172: la OB distingue la baja del tipo; OP y OR conservan su texto."""
        ob = {"ob": self.ob.pk, "detalles": [
            {"ob_detalle": self.ob_det.pk, "cantidad": "1", "precio_unitario": "2"}]}
        baja, sin_tipo = "El proveedor está dado de baja.", "El proveedor no es maquilero ni bordador."
        for activo, es_maquilero, es_bordador, texto_ob in (
            (True, False, False, sin_tipo),
            (False, False, False, baja),
            (False, True, False, baja),
            (False, False, True, baja),
        ):
            type(self.maquilero).objects.filter(pk=self.maquilero.pk).update(
                activo=activo, es_maquilero=es_maquilero, es_bordador=es_bordador)
            for origen, body, texto in (
                ("OB", ob, texto_ob),
                ("OB con centro", {**ob, "centro_confeccion": self.maquilero.pk}, texto_ob),
                ("OP", {"op": self.op.pk}, "El proveedor no está activo como maquilero."),
                ("OR", self._or(), "El proveedor no está activo como maquilero."),
            ):
                with self.subTest(origen=origen, activo=activo, maquilero=es_maquilero, bordador=es_bordador):
                    resp = self._alta(body)
                    self.assertEqual(resp.status_code, 400, resp.data)
                    self.assertEqual(resp.json(), {"centro_confeccion": [texto]})

        # Un bordador activo sigue sin servir para OP ni OR.
        type(self.maquilero).objects.filter(pk=self.maquilero.pk).update(
            activo=True, es_maquilero=False, es_bordador=True)
        for body in ({"op": self.op.pk}, self._or()):
            with self.subTest(body=body):
                self.assertEqual(self._alta(body).json(), {
                    "centro_confeccion": ["El proveedor no está activo como maquilero."]})

    def test_or_con_renglon_de_muestra_sin_producto(self):
        """EC-964: una OR de muestra (renglón sin ``producto``) sale a maquila como la OB."""
        orr = OrdenesReflejante.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pedido=self.pedido, folio_reflejante="OR-SM-MUE",
        )
        det = OrdenReflejanteDetalle.objects.create(
            orden_r=orr, pedido_detalle=self.or_det.pedido_detalle, cantidad=4,
        )
        resp = self._alta({"orden_r": orr.pk, "centro_confeccion": self.maquilero.pk})
        self.assertEqual(resp.status_code, 400)  # sin precio: la OR no tiene costo de maquila
        resp = self._alta({"orden_r": orr.pk, "centro_confeccion": self.maquilero.pk, "detalles": [
            {"or_detalle": det.pk, "cantidad": "4", "precio_unitario": "3"}]})
        self.assertEqual(resp.status_code, 201, resp.data)
        renglon = SalidaMaquilaDetalle.objects.get(salida_id=resp.data["id"])
        self.assertEqual(renglon.or_detalle_id, det.pk)
        # Sin talla ni color: el nombre de la muestra de su línea del pedido.
        self.assertEqual(renglon.descripcion, "Playera")
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        self.assertEqual(client.get(f"{self.URL}{resp.data['id']}/").status_code, 200)

    def test_sm_de_muestra_con_nombre_y_sku_de_la_talla(self):
        """EC-964: en la SM de OB y OR una muestra (renglón sin ``producto``) sale con el
        nombre externo de su línea y el ``sku_muestra`` de su talla, en la
        descripción y en los renglones de la recepción (una sola consulta)."""
        from compras.services.maquila import renglones_sm_servicio

        talla = Talla.objects.create(nombre="SM-CH")
        pd = self.ob_det.pedido_detalle
        PedidoDetalleTalla.objects.create(pedido_detalle=pd, talla=talla, cantidad=9, sku_muestra="MUE-SM-CH")
        OrdenBordadoDetalle.objects.filter(pk=self.ob_det.pk).update(talla=talla)
        orr = OrdenesReflejante.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pedido=self.pedido, folio_reflejante="OR-SM-MUE2",
        )
        or_det = OrdenReflejanteDetalle.objects.create(orden_r=orr, pedido_detalle=pd, talla=talla, cantidad=2)
        altas = (
            ({"ob": self.ob.pk, "detalles": [
                {"ob_detalle": self.ob_det.pk, "cantidad": "1", "precio_unitario": "2"}]}, "ob_detalle"),
            ({"orden_r": orr.pk, "centro_confeccion": self.maquilero.pk, "detalles": [
                {"or_detalle": or_det.pk, "cantidad": "1", "precio_unitario": "2"}]}, "or_detalle"),
        )
        for body, campo in altas:
            with self.subTest(campo=campo):
                resp = self._alta(body)
                self.assertEqual(resp.status_code, 201, resp.data)
                self.assertEqual(SalidaMaquilaDetalle.objects.get(salida_id=resp.data["id"]).descripcion,
                                 "Playera SM-CH")
                with self.assertNumQueries(1):
                    filas = renglones_sm_servicio([resp.data["id"]])[resp.data["id"]]
                self.assertEqual((filas[0]["producto_id"], filas[0]["producto_nombre"], filas[0]["sku"]),
                                 (None, "Playera", "MUE-SM-CH"))

    def test_or_sin_centro_400(self):
        body = self._or()
        body.pop("centro_confeccion")
        resp = self._alta(body)
        self.assertEqual(resp.status_code, 400)
        self.assertIsInstance(resp.data["centro_confeccion"], list)

    def test_ob_u_or_sin_detalles_pide_renglones(self):
        for body in ({"ob": self.ob.pk}, {"orden_r": self.orr.pk, "centro_confeccion": self.maquilero.pk}):
            with self.subTest(body=body):
                resp = self._alta(body)
                self.assertEqual(resp.status_code, 400)
                self.assertIn("captura los renglones", resp.data["detalles"][0])

    def test_tope_por_or_en_lista_y_sin_ceros(self):
        self.assertEqual(self._alta(self._or("15")).status_code, 201)
        resp = self._alta(self._or("10"))
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data["detalles"],
                         ["La salida excede las piezas de la OR: 20 programadas, 15 ya enviadas a maquila; quedan 5."])

    def test_renglon_de_otro_tipo_y_de_otro_documento(self):
        resp = self._alta({"ob": self.ob.pk, "detalles": [
            {"or_detalle": self.or_det.pk, "cantidad": "1", "precio_unitario": "1"}]})
        self.assertEqual(resp.data["detalles"], ["La salida es de la OB: sus renglones van con ob_detalle."])
        body = self._or()
        body["detalles"][0]["or_detalle"] = self.or2_det.pk
        self.assertEqual(self._alta(body).data["detalles"], ["Un renglón no pertenece a la OR."])

    def test_dos_origenes_se_reportan_en_el_primero(self):
        resp = self._alta({"ob": self.ob.pk, "orden_r": self.orr.pk})
        self.assertIn("ob", resp.data)

    def test_filtro_por_origen_y_nombres(self):
        self._alta(self._or())
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        filas = client.get(self.URL + "?origen=OR").json()
        self.assertTrue(filas and all(f["origen"] == "OR" for f in filas))
        self.assertEqual(filas[0]["sucursal_nombre"], "Matriz")
        self.assertIn("usuario_nombre", filas[0])
        self.assertEqual(client.get(self.URL + "?origen=XX").status_code, 400)

    def test_lectura_y_montos_por_codigo(self):
        self._alta(self._or())
        sin = Usuario.objects.create(username="sm-sin", email="sin@acme-sm.test", empresa=self.empresa)
        client = APIClient()
        client.force_authenticate(user=sin)
        self.assertEqual(client.get(self.URL).status_code, 403)
        lector = Usuario.objects.create(username="sm-lee", email="lee@acme-sm.test", empresa=self.empresa)
        lector.sucursales.add(self.sucursal)
        _conceder_permisos(lector, self.empresa, ["R-PRODUCCION-OB"])  # SM de OR: lectura de bordado
        client.force_authenticate(user=lector)
        fila = client.get(self.URL).json()[0]
        self.assertNotIn("total", fila)
        detalle = client.get(f"{self.URL}{fila['id']}/").json()
        self.assertNotIn("precio_unitario", detalle["detalles"][0])


class PermisosProduccionTests(TestCase):
    """EC-899 (#1219): leer OP/OB/OR/OCM (y sus avances/incidencias) exige el
    código de la sección; ``R-PRODUCCION`` solo abre el módulo en el frontend; editar/borrar una OB, sus avances o incidencias
    exige ``E-``/``D-PRODUCCION-OB``. #1135: el costo de maquila de la OP solo
    viaja (y se cambia) con ``R-PRODUCCION-COSTOS``."""

    @classmethod
    def setUpTestData(cls):
        from seguridad.models import Permiso, Rol, RolPermiso, UsuarioRol

        cls.empresa = Empresa.objects.create(codigo="acme-perm", razon_social="acme-perm SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="Matriz")

        def usuario(nombre, *claves):
            u = Usuario.objects.create(
                username=nombre, email=f"{nombre}@acme-perm.test", empresa=cls.empresa,
                sucursal_default=cls.sucursal,
            )
            u.sucursales.add(cls.sucursal)
            if claves:
                rol = Rol.objects.create(empresa=cls.empresa, codigo=f"rol-{nombre}", nombre=f"rol-{nombre}")
                for clave in claves:
                    permiso = Permiso.objects.get_or_create(clave=clave, defaults={"nombre": clave})[0]
                    RolPermiso.objects.create(rol=rol, permiso=permiso)
                UsuarioRol.objects.create(usuario=u, rol=rol, empresa=cls.empresa)
            return u

        cls.modulo = usuario("modulo", "R-PRODUCCION")
        cls.seccion_ob = usuario("seccionob", "R-PRODUCCION-OB")
        cls.crm = usuario("crm", "R-CRM")
        cls.seccion_op = usuario("seccionop", "R-PRODUCCION-OP")
        cls.costos = usuario("costos", "R-PRODUCCION-OP", "R-PRODUCCION-COSTOS")
        cls.op = OrdenProduccion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, folio_op="OP-PERM-1",
            costo_maquila_unitario=Decimal("12"),
        )

    def _get(self, user, url):
        client = APIClient()
        client.force_authenticate(user=user)
        return client.get(url)

    def test_lectura_por_seccion(self):
        urls = [
            "/api/v1/produccion/orden-produccion/", "/api/v1/produccion/orden-bordado/",
            "/api/v1/produccion/orden-reflejante/", "/api/v1/produccion/orden-corte-manga/",
            "/api/v1/produccion/bordado-avances/", "/api/v1/produccion/orden-produccion/kpis/",
        ]
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self._get(self.modulo, url).status_code, 403)
                self.assertEqual(self._get(self.crm, url).status_code, 403)
        self.assertEqual(self._get(self.seccion_op, "/api/v1/produccion/orden-produccion/").status_code, 200)
        self.assertEqual(self._get(self.seccion_op, "/api/v1/produccion/orden-bordado/").status_code, 403)
        self.assertEqual(self._get(self.seccion_ob, "/api/v1/produccion/orden-bordado/").status_code, 200)
        self.assertEqual(self._get(self.seccion_ob, "/api/v1/produccion/orden-reflejante/").status_code, 403)

    def test_editar_y_borrar_ob_exigen_codigos(self):
        client = APIClient()
        client.force_authenticate(user=self.modulo)
        # La OB no existe: el 403 sale antes de buscarla.
        self.assertEqual(client.patch("/api/v1/produccion/orden-bordado/999999/", {}, format="json").status_code, 403)
        self.assertEqual(client.delete("/api/v1/produccion/orden-bordado/999999/").status_code, 403)
        self.assertEqual(client.patch("/api/v1/produccion/bordado-avances/999999/", {}, format="json").status_code, 403)

    def test_costo_de_maquila_solo_con_permiso_de_costos(self):
        url = f"/api/v1/produccion/orden-produccion/{self.op.pk}/"
        self.assertNotIn("costo_maquila_unitario", self._get(self.seccion_op, url).json())
        self.assertEqual(self._get(self.costos, url).json()["costo_maquila_unitario"], "12.0000")

    def test_sin_permiso_de_costos_no_cambia_el_costo(self):
        client = APIClient()
        client.force_authenticate(user=self.modulo)
        with mock.patch.object(Usuario, "tiene_permiso", return_value=True):  # E-PRODUCCION-OP
            resp = client.patch(
                f"/api/v1/produccion/orden-produccion/{self.op.pk}/",
                {"costo_maquila_unitario": "99"}, format="json",
            )
        self.assertEqual(resp.status_code, 400, resp.data)
        self.op.refresh_from_db()
        self.assertEqual(self.op.costo_maquila_unitario, Decimal("12"))


class BomUnidadPorcentajeTests(TestCase):
    """#1140: ``%`` no es unidad de consumo en un renglón de BOM."""

    def test_rechaza_unidad_porcentaje(self):
        empresa = Empresa.objects.create(codigo="acme-pct", razon_social="acme-pct SA")
        usuario = Usuario.objects.create(username="pct", email="pct@acme-pct.test", empresa=empresa)
        pct = UnidadMedida.objects.create(clave="%", nombre="Porcentaje")
        componente = Producto.objects.create(tipo=_tipo_producto(), empresa=empresa, nombre="Tela")
        bom = ListaMaterialBom.objects.create(empresa=empresa, activo=True)
        client = APIClient()
        client.force_authenticate(user=usuario)
        resp = client.post(
            "/api/v1/produccion/bom-detalle/",
            {"bom": bom.pk, "componente": componente.pk, "cantidad": "1", "unidad": pct.pk}, format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("unidad", resp.data)


class RenglonSinColorTests(TestCase):
    """#1141: ``color_nombre``/``talla_nombre`` vienen como ``null`` (no desaparecen)."""

    def test_color_y_talla_nulos(self):
        from produccion.api.serializers import OrdenReflejanteDetalleListSerializer

        data = OrdenReflejanteDetalleListSerializer(OrdenReflejanteDetalle()).data
        self.assertIn("color_nombre", data)
        self.assertIsNone(data["color_nombre"])
        self.assertIsNone(data["talla_nombre"])


class ConsultasAltaYPatchOrdenServicioTests(TestCase):
    """EC-889: el PATCH y el alta de OB/OR/OCM no crecen con los renglones.

    Cada caso corre con 1 y con ``N_GRANDE`` renglones y exige el MISMO número
    de consultas: se compara contra sí mismo en vez de fijar totales, porque el
    costo fijo (folio, bitácora, savepoints) cambia con otros issues y aquí solo
    importa que no haya trabajo por renglón. Cada renglón lleva su propio
    producto y su propio color, así que un acceso por renglón a cualquiera de
    los dos se nota desde 2 renglones (el alta de OCM leía ``colores`` una vez
    por renglón); por eso ``N_GRANDE`` es chico.

    Se mide con dos usuarios: admin de empresa (pasa los permisos sin rol) y un
    usuario normal de Producción, que resuelve ``R-PRODUCCION``/``E-PRODUCCION-OB``
    por rol, se acota con ``sucursales_permitidas_q`` y pasa
    ``_require_produccion`` por su rol de departamento.
    """

    N_GRANDE = 5

    TipoOrden = namedtuple(
        "TipoOrden", "url tipo_documento flag config_field detalle_model fk_orden body_patch",
    )
    #: destino (``DESTINOS``) → datos del tipo de orden; ``tipo_documento`` es la
    #: clave de ``SERIES``.
    TIPOS = {
        "BORDADO": TipoOrden(
            url="orden-bordado", tipo_documento="ORDEN_BORDADO", flag="lleva_bordado",
            config_field="bordado_config", detalle_model=OrdenBordadoDetalle, fk_orden="ob",
            body_patch={"observaciones": "ajuste"},
        ),
        "REFLEJANTE": TipoOrden(
            url="orden-reflejante", tipo_documento="ORDEN_REFLEJANTE", flag="lleva_reflejante",
            config_field="reflejante_config", detalle_model=OrdenReflejanteDetalle, fk_orden="orden_r",
            body_patch={"prioridad": 2, "observaciones": "ajuste"},
        ),
        "CORTE_MANGA": TipoOrden(
            url="orden-corte-manga", tipo_documento="ORDEN_CORTE_MANGA", flag="lleva_corte_manga",
            config_field="corte_manga_config", detalle_model=OrdenCorteMangaDetalle, fk_orden="ocm",
            body_patch={"prioridad": 2, "observaciones": "ajuste"},
        ),
    }

    #: modo de alta → (ruta relativa a la orden, status del contrato). El POST a la
    #: colección responde 201 como el de ``onboarding/`` (#1875).
    ALTAS = {
        "create": ("", 201),
        "onboarding": ("onboarding/", 201),
        "onboarding-completo": ("onboarding/", 201),
    }

    @classmethod
    def setUpTestData(cls):
        from seguridad.models import Rol, UsuarioRol
        from seguridad.role_identity import CLAVE_DEPARTAMENTO_PRODUCCION

        series = dict(SERIES)
        assert set(cls.TIPOS) == set(DESTINOS)
        assert {t.tipo_documento for t in cls.TIPOS.values()} == set(series)
        cls.empresa = Empresa.objects.create(codigo="acme-889", razon_social="ACME 889 SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="Monterrey")
        for tipo_documento, serie in SERIES:
            SerieFolio.objects.create(
                empresa=cls.empresa, sucursal=cls.sucursal, tipo_documento=tipo_documento, serie=serie,
            )
        cls.admin = Usuario.objects.create(
            username="admin-889", email="admin@acme-889.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        # Usuario normal de Producción: rol de departamento (``_require_produccion``)
        # y rol con los códigos de lectura/edición (``LecturaPorCodigo``,
        # ``E-PRODUCCION-OB``), como en ``ReflejanteAvancesContratoTenantTests``.
        cls.operador = Usuario.objects.create(
            username="op-889", email="op@acme-889.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal,
        )
        rol_depto = Rol.objects.create(
            empresa=cls.empresa, codigo="PRODUCCION-889", nombre="Producción",
            clave_departamento=CLAVE_DEPARTAMENTO_PRODUCCION,
        )
        UsuarioRol.objects.create(usuario=cls.operador, rol=rol_depto, empresa=cls.empresa)
        # Por sección (#1133, EC-899): leer su ``onboarding``, crear y editar OB/OR/OCM.
        _conceder_permisos(cls.operador, cls.empresa, [
            "R-PRODUCCION",
            *(f"{accion}-PRODUCCION-{seccion}" for accion in ("R", "C", "E") for seccion in ("OB", "OR", "CM")),
        ])
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente 889")
        cls.tallas = [Talla.objects.create(nombre=f"T889-{i}") for i in range(3)]

    def setUp(self):
        self._consecutivo = 0

    def _client(self, usuario):
        client = APIClient()
        client.force_authenticate(user=usuario)
        return client

    def _pedido(self, destino, n):
        """Pedido programado hacia ``destino`` con ``n`` renglones, cada uno con
        producto y color propios; devuelve ``(pedido, [PedidoDetalleTalla])``."""
        tipo = self.TIPOS[destino]
        pedido = Pedido.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.cliente, moneda=self.moneda,
            persona_pagos="Pagos", correo_facturas="pagos@acme-889.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        tallas = []
        for i in range(n):
            self._consecutivo += 1
            producto = Producto.objects.create(
                tipo=_tipo_producto(), empresa=self.empresa, nombre=f"Prenda {self._consecutivo}",
            )
            color = Color.objects.create(
                nombre=f"Color {self._consecutivo}", codigo=f"{self._consecutivo % 1000:03d}", codigo_hex="#000000",
            )
            detalle = PedidoDetalle.objects.create(pedido=pedido, producto=producto, color=color)
            tallas.append(PedidoDetalleTalla.objects.create(
                pedido_detalle=detalle, talla=self.tallas[i % len(self.tallas)], cantidad=10,
                sku_muestra=f"SKU-889-{self._consecutivo}",
                **{tipo.flag: True, tipo.config_field: {"ubicaciones": [{"nombre": "Pecho"}]}},
            ))
        _programar(pedido, destinos=(destino,))
        return pedido, tallas

    def _alta(self, usuario, destino, n, modo):
        """Alta de una orden de ``destino`` con ``n`` renglones; ``modo`` es una
        clave de ``ALTAS``: ``create`` (POST a la colección), ``onboarding`` (POST
        de onboarding con ``detalles_override``) u ``onboarding-completo`` (sin
        override: el pedido entero). Comprueba el status del contrato y que cada
        renglón conserve el color de su ``pedido_detalle``, en la respuesta y en
        la BD. Devuelve ``(respuesta, consultas)``."""
        tipo = self.TIPOS[destino]
        sufijo, status_esperado = self.ALTAS[modo]
        pedido, tallas = self._pedido(destino, n)
        body = {"pedido": pedido.pk}
        if modo != "onboarding-completo":
            body["detalles_override"] = [
                {"pedido_detalle_talla_id": pdt.pk, "cantidad": 10} for pdt in tallas
            ]
        client = self._client(usuario)
        with CaptureQueriesContext(connection) as ctx:
            resp = client.post(f"/api/v1/produccion/{tipo.url}/{sufijo}", body, format="json")
        self.assertEqual(resp.status_code, status_esperado, resp.data)
        self.assertEqual(len(resp.data["detalles"]), n)

        # Cada renglón conserva el color de su ``pedido_detalle``: en la respuesta
        # (``color`` y ``color_nombre``) y en la BD.
        color_por_detalle = {pdt.pedido_detalle_id: pdt.pedido_detalle.color for pdt in tallas}
        self.assertEqual(
            {d["pedido_detalle"]: (d["color"], d["color_nombre"]) for d in resp.data["detalles"]},
            {pd_id: (c.pk, c.nombre) for pd_id, c in color_por_detalle.items()},
        )
        self.assertEqual(
            dict(tipo.detalle_model.objects.filter(**{tipo.fk_orden: resp.data["id"]})
                 .values_list("pedido_detalle_id", "color_id")),
            {pd_id: c.pk for pd_id, c in color_por_detalle.items()},
        )
        return resp, len(ctx)

    def _patch(self, usuario, destino, n):
        """PATCH de una orden de ``destino`` con ``n`` renglones; devuelve las consultas."""
        tipo = self.TIPOS[destino]
        resp, _ = self._alta(self.admin, destino, n, "onboarding")
        client = self._client(usuario)
        with CaptureQueriesContext(connection) as ctx:
            patch = client.patch(
                f"/api/v1/produccion/{tipo.url}/{resp.data['id']}/", tipo.body_patch, format="json",
            )
        self.assertEqual(patch.status_code, 200, patch.data)
        return len(ctx)

    def _sin_crecer(self, medir):
        """Consultas con 1 y con ``N_GRANDE`` renglones. Se mide una vez antes
        sin comparar para que cachés de primera petición (tipos de contenido,
        permisos) no inflen sólo el caso chico."""
        medir(1)
        return medir(1), medir(self.N_GRANDE)

    def _usuarios(self):
        return (("admin", self.admin), ("operador", self.operador))

    def test_alta_no_crece_con_los_renglones(self):
        for nombre, usuario in self._usuarios():
            for destino in self.TIPOS:
                for modo in self.ALTAS:
                    with self.subTest(usuario=nombre, destino=destino, modo=modo):
                        chico, grande = self._sin_crecer(lambda n: self._alta(usuario, destino, n, modo)[1])
                        self.assertEqual(
                            grande, chico,
                            f"alta {modo} de {destino} ({nombre}): {chico} consultas con 1 renglón, "
                            f"{grande} con {self.N_GRANDE}",
                        )

    def test_patch_no_crece_con_los_renglones(self):
        for nombre, usuario in self._usuarios():
            for destino in self.TIPOS:
                with self.subTest(usuario=nombre, destino=destino):
                    chico, grande = self._sin_crecer(lambda n: self._patch(usuario, destino, n))
                    self.assertEqual(
                        grande, chico,
                        f"PATCH de {destino} ({nombre}): {chico} consultas con 1 renglón, "
                        f"{grande} con {self.N_GRANDE}",
                    )


class PreOrdenRecalculoTests(TestCase):
    """EC-890 / #1181-#1183: el GET del detalle de ``pre-ordenes`` solo bloquea y
    escribe cuando algo cambió, y todos los caminos de recálculo toman el mismo
    candado de fila. (Los GET simultáneos de verdad necesitan
    ``TransactionTestCase`` con dos hilos sobre Postgres local; aquí se protege
    que cada camino emita ``FOR UPDATE`` y que un GET sin cambios no escriba.)"""

    URL = "/api/v1/produccion/pre-ordenes/"

    @classmethod
    def setUpTestData(cls):
        from produccion.models import PreOrdenProduccion
        cls.empresa = Empresa.objects.create(codigo="acme-pr", razon_social="acme-pr SA")
        cls.empresa_b = Empresa.objects.create(codigo="globex-pr", razon_social="globex-pr SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="Matriz")
        cls.sucursal_b = Sucursal.objects.create(empresa=cls.empresa_b, codigo="GDL", nombre="GDL")
        cls.usuario = Usuario.objects.create(
            username="pre", email="pre@acme-pr.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        R, E = PreOrdenProduccion.Origen.RESURTIDO, PreOrdenProduccion.Estatus
        # Resurtido aceptado solo de compra: queda En compra sin materiales (#1182).
        cls.solo_compra = PreOrdenProduccion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, origen=R, estatus=E.EN_COMPRA,
        )
        cls.ajena = PreOrdenProduccion.objects.create(
            empresa=cls.empresa_b, sucursal=cls.sucursal_b, origen=R, estatus=E.EN_COMPRA,
        )

    def _client(self):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        return client

    @staticmethod
    def _escrituras(ctx):
        return [q["sql"] for q in ctx.captured_queries
                if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) or "FOR UPDATE" in q["sql"].upper()]

    def test_requiere_recalculo_resurtido_solo_compra_es_false(self):
        from produccion.services.pre_orden_service import requiere_recalculo
        self.assertFalse(requiere_recalculo(self.solo_compra, []))

    def test_get_resurtido_solo_compra_no_bloquea_ni_escribe(self):
        from produccion.models import PreOrdenEvento
        eventos = PreOrdenEvento.objects.count()
        for _ in range(2):  # el segundo GET tampoco escribe
            with CaptureQueriesContext(connection) as ctx:
                r = self._client().get(f"{self.URL}{self.solo_compra.pk}/")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(self._escrituras(ctx), [])
        self.assertEqual(PreOrdenEvento.objects.count(), eventos)

    def test_sku_de_la_linea_de_compra_es_la_clave_de_proscai(self):
        """#1689: el ``sku`` de una línea de compra sin variante es ``Producto.clave_material``:
        ``cod_proscai`` aunque ``codigo`` sea distinto, ``codigo`` si ``cod_proscai`` sólo
        trae espacios, y ``null`` sin ninguno."""
        from produccion.models import PreOrdenProduccionDetalle

        esperado = {}
        for nombre, codigo, cod_proscai, sku in [
            ("Tela 1689", "60001", "1FE00-NEG", "1FE00-NEG"),
            ("Hilo 1689", "60002", "   ", "60002"),
            ("Botón 1689", None, "", None),
        ]:
            producto = Producto.objects.create(
                tipo=_tipo_producto(), empresa=self.empresa, nombre=nombre, codigo=codigo, cod_proscai=cod_proscai,
            )
            detalle = PreOrdenProduccionDetalle.objects.create(
                pre_orden=self.solo_compra, producto=producto, tipo_linea="compra", cantidad=Decimal("2"),
            )
            esperado[detalle.pk] = sku

        r = self._client().get(f"{self.URL}{self.solo_compra.pk}/")

        self.assertEqual(r.status_code, 200, r.content[:300])
        self.assertEqual({d["id"]: d["sku"] for d in r.json()["detalles"]}, esperado)

    def test_pre_orden_de_otra_empresa_404(self):
        r = self._client().get(f"{self.URL}{self.ajena.pk}/")
        self.assertEqual(r.status_code, 404)

    def test_recalcular_ids_bloquea_las_filas(self):
        from produccion.services.pre_orden_service import recalcular_ids
        with CaptureQueriesContext(connection) as ctx:
            recalcular_ids([self.solo_compra.pk, self.solo_compra.pk])
        self.assertTrue(any("FOR UPDATE" in q["sql"].upper() for q in ctx.captured_queries))

    def test_recalcular_ids_vacio_no_consulta(self):
        from produccion.services.pre_orden_service import recalcular_ids
        with CaptureQueriesContext(connection) as ctx:
            recalcular_ids([])
        self.assertEqual(len(ctx.captured_queries), 0)


class PreOrdenCrearOpRetencionTests(TestCase):
    """EC-953: ``pre-ordenes/{id}/crear-op/`` rechaza la conversión si CUALQUIER pedido
    ligado está retenido: el ``pre.pedido`` (vía ``validate_pedido``) y también los
    ``pre.pedidos`` del resurtido, con el mismo shape ``{"pedido": [mensaje]}``."""

    URL = "/api/v1/produccion/pre-ordenes/"

    @classmethod
    def setUpTestData(cls):
        from nucleo.models import Empresa, Moneda, Sucursal, UnidadMedida
        from terceros.models import Cliente
        from usuarios.models import Usuario
        from ventas.models import Pedido

        cls.empresa = Empresa.objects.create(codigo="ec953-op", razon_social="EC953 OP SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="Matriz")
        cls.usuario = Usuario.objects.create(
            username="op953", email="op953@ec953.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        UnidadMedida.objects.get_or_create(clave="pz", defaults={"nombre": "Pieza"})
        # Con serie de OP la conversión llega hasta el alta: sin el candado, la OP nacería.
        SerieFolio.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, tipo_documento="Orden de Produccion", serie="OP",
        )
        moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente")

        def pedido(folio, retenido=False):
            return Pedido.objects.create(
                empresa=cls.empresa, sucursal=cls.sucursal, cliente=cliente, moneda=moneda, folio=folio,
                estatus=3, persona_pagos="Pagos", correo_facturas="p@ec953.test",
                telefono_pagos="8100000000", forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
                retenido=retenido, motivo_retencion="Crédito" if retenido else "",
                retenido_por=cls.usuario if retenido else None,
            )

        cls.libre = pedido("P-953-1")
        cls.retenido = pedido("P-953-2", retenido=True)

    def _pre(self, **kwargs):
        from produccion.models import PreOrdenProduccion
        # Sin renglones: ``recalcular`` no tiene materiales y la deja Lista.
        return PreOrdenProduccion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, estatus=PreOrdenProduccion.Estatus.LISTA, **kwargs,
        )

    def _crear_op(self, pre):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        return client.post(f"{self.URL}{pre.pk}/crear-op/", {}, format="json")

    def _sin_op(self, pre):
        from produccion.models import OrdenProduccion, PreOrdenProduccion
        pre.refresh_from_db()
        self.assertEqual((pre.estatus, pre.op_id), (PreOrdenProduccion.Estatus.LISTA, None))
        self.assertFalse(OrdenProduccion.objects.filter(empresa=self.empresa).exists())

    def test_resurtido_con_pedido_ligado_retenido_se_rechaza(self):
        from produccion.models import PreOrdenProduccion
        from ventas.services.retencion_service import mensaje_retenido

        pre = self._pre(origen=PreOrdenProduccion.Origen.RESURTIDO)
        pre.pedidos.set([self.libre, self.retenido])

        resp = self._crear_op(pre)

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"pedido": [mensaje_retenido(self.retenido)]})
        self._sin_op(pre)

    def test_resurtido_con_pedidos_libres_crea_la_op_y_los_liga(self):
        from produccion.models import OrdenProduccionPedido, PreOrdenProduccion

        pre = self._pre(origen=PreOrdenProduccion.Origen.RESURTIDO)
        pre.pedidos.set([self.libre])

        resp = self._crear_op(pre)

        self.assertEqual(resp.status_code, 201, resp.content)
        pre.refresh_from_db()
        self.assertEqual(pre.estatus, PreOrdenProduccion.Estatus.CONVERTIDA)
        self.assertEqual(
            list(OrdenProduccionPedido.objects.filter(op_id=pre.op_id).values_list("pedido_id", flat=True)),
            [self.libre.pk],
        )

    def _orden_de_candados(self, pre):
        """Tablas que se bloquean (``FOR UPDATE OF``) en el orden en que se piden."""
        with CaptureQueriesContext(connection) as ctx:
            self._crear_op(pre)
        orden = []
        for q in ctx.captured_queries:
            sql = q["sql"]
            if 'FOR UPDATE OF "pedidos"' in sql:
                orden.append("pedidos")
            elif 'FOR UPDATE OF "pre_ordenes_produccion"' in sql:
                orden.append("pre_ordenes_produccion")
        return orden

    def test_resurtido_bloquea_sus_pedidos_antes_que_la_pre_orden(self):
        from produccion.models import PreOrdenProduccion

        pre = self._pre(origen=PreOrdenProduccion.Origen.RESURTIDO)
        pre.pedidos.set([self.retenido])
        self.assertEqual(self._orden_de_candados(pre)[:2], ["pedidos", "pre_ordenes_produccion"])

    def test_pre_orden_de_pedido_bloquea_el_pedido_antes_que_la_pre_orden(self):
        """Mismo orden que ``cancelar/`` (pedido -> sus pre-órdenes): sin ciclo de candados."""
        pre = self._pre(pedido=self.libre)
        self.assertEqual(self._orden_de_candados(pre)[:2], ["pedidos", "pre_ordenes_produccion"])

    def test_pre_orden_de_pedido_retenido_mismo_shape(self):
        """Referencia del shape: el ``pre.pedido`` retenido lo rechaza ``validate_pedido``."""
        from ventas.services.retencion_service import mensaje_retenido

        pre = self._pre(pedido=self.retenido)

        resp = self._crear_op(pre)

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json()["pedido"], [mensaje_retenido(self.retenido)])
        self._sin_op(pre)


class PreOrdenPedidosOmitidosTests(TestCase):
    """EC-980 (sigue a #1367): ``crear-op/`` omite los pedidos del resurtido cancelados,
    dados de baja o de otra sucursal, y la pre-orden lo expone: ``motivo_omision`` en
    cada ``pedidos_vinculados`` (vista previa mientras está abierta, lo registrado al
    crear la OP después), ``pedidos_omitidos`` y ``pedidos_omitidos_fuente``.

    Mismo escenario que ``PreOrdenCrearOpRetencionTests`` (se reusa su alta y sus
    helpers sin heredar sus pruebas)."""

    URL = PreOrdenCrearOpRetencionTests.URL
    _pre = PreOrdenCrearOpRetencionTests._pre
    _crear_op = PreOrdenCrearOpRetencionTests._crear_op
    _sin_op = PreOrdenCrearOpRetencionTests._sin_op

    @classmethod
    def setUpTestData(cls):
        from nucleo.models import Sucursal
        from ventas.models import Pedido

        PreOrdenCrearOpRetencionTests.setUpTestData.__func__(cls)
        cls.otra_sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="GDL", nombre="Guadalajara")

        def pedido(folio, **kw):
            base = dict(
                empresa=cls.empresa, sucursal=cls.sucursal, cliente=cls.libre.cliente, moneda=cls.libre.moneda,
                folio=folio, estatus=3, persona_pagos="Pagos", correo_facturas="p@ec980.test",
                telefono_pagos="8100000000", forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
            )
            return Pedido.objects.create(**{**base, **kw})

        cls.cancelado =pedido("P-980-C", estatus=Pedido.ESTATUS_CANCELADO)
        cls.baja = pedido("P-980-B", activo=False)
        cls.ajeno = pedido("P-980-S", sucursal=cls.otra_sucursal)
        cls.cancelado_baja = pedido("P-980-CB", estatus=Pedido.ESTATUS_CANCELADO, activo=False)
        cls.cancelado_retenido = pedido(
            "P-980-CR", estatus=Pedido.ESTATUS_CANCELADO, retenido=True, motivo_retencion="Crédito",
            retenido_por=cls.usuario,
        )
        cls.sin_folio = pedido(None, estatus=Pedido.ESTATUS_CANCELADO)

    # --- helpers -----------------------------------------------------------
    def _resurtido(self, *pedidos, estatus=None):
        """Resurtido Lista (o en ``estatus``) ligado a ``pedidos``."""
        from produccion.models import PreOrdenProduccion
        pre = self._pre(origen=PreOrdenProduccion.Origen.RESURTIDO)
        pre.pedidos.set(pedidos)
        if estatus is not None:
            PreOrdenProduccion.objects.filter(pk=pre.pk).update(estatus=estatus)
            pre.refresh_from_db()
        return pre

    def _api(self, user=None):
        client = APIClient()
        client.force_authenticate(user=user or self.usuario)
        return client

    def _detalle(self, pre):
        resp = self._api().get(f"{self.URL}{pre.pk}/")
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def _fila(self, pre):
        data = self._api().get(self.URL).json()
        filas = data["results"] if isinstance(data, dict) else data
        return next(f for f in filas if f["id"] == pre.pk)

    @staticmethod
    def _motivos(data):
        return {p["id"]: p["motivo_omision"] for p in data["pedidos_vinculados"]}

    def _convertir(self, pre):
        resp = self._crear_op(pre)
        self.assertEqual(resp.status_code, 201, resp.content)
        pre.refresh_from_db()
        return resp.json()

    def _ligados_a_op(self, pre):
        from produccion.models import OrdenProduccionPedido
        return set(OrdenProduccionPedido.objects.filter(op_id=pre.op_id).values_list("pedido_id", flat=True))

    # --- crear-op ------------------------------------------------------------
    def test_cada_motivo_se_omite_no_se_liga_y_queda_registrado(self):
        casos = ((self.cancelado, "cancelado"), (self.baja, "dado de baja"), (self.ajeno, "de otra sucursal"))
        for pedido, motivo in casos:
            with self.subTest(motivo=motivo):
                pre = self._resurtido(self.libre, pedido)
                data = self._convertir(pre)
                esperado = [{"id": pedido.pk, "folio": pedido.folio, "motivo": motivo}]
                self.assertEqual(data["pedidos_omitidos"], esperado)
                self.assertEqual(self._ligados_a_op(pre), {self.libre.pk})
                self.assertEqual(set(pre.pedidos.values_list("pk", flat=True)), {self.libre.pk, pedido.pk})
                self.assertEqual(pre.pedidos_omitidos, esperado)
                detalle = self._detalle(pre)
                self.assertEqual(detalle["pedidos_omitidos_fuente"], "registrada")
                self.assertEqual(detalle["pedidos_omitidos"], esperado)
                self.assertEqual(self._motivos(detalle), {self.libre.pk: None, pedido.pk: motivo})

    def test_cancelado_y_dado_de_baja_cuenta_como_cancelado(self):
        pre = self._resurtido(self.cancelado_baja)
        data = self._convertir(pre)
        self.assertEqual([o["motivo"] for o in data["pedidos_omitidos"]], ["cancelado"])

    def test_omitido_y_retenido_no_bloquea(self):
        pre = self._resurtido(self.libre, self.cancelado_retenido)
        data = self._convertir(pre)
        self.assertEqual(data["pedidos_omitidos"],
                         [{"id": self.cancelado_retenido.pk, "folio": "P-980-CR", "motivo": "cancelado"}])
        self.assertEqual(self._ligados_a_op(pre), {self.libre.pk})
        self.assertEqual(pre.pedidos_omitidos, data["pedidos_omitidos"])

    def test_retenido_no_omitido_junto_a_un_omitido_400_sin_op_ni_registro(self):
        from ventas.services.retencion_service import mensaje_retenido

        pre = self._resurtido(self.cancelado, self.retenido)
        resp = self._crear_op(pre)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"pedido": [mensaje_retenido(self.retenido)]})
        self._sin_op(pre)
        self.assertIsNone(pre.pedidos_omitidos)
        self.assertEqual(self._detalle(pre)["pedidos_omitidos_fuente"], "vista_previa")

    def test_sin_omisiones_registra_lista_vacia(self):
        pre = self._resurtido(self.libre)
        data = self._convertir(pre)
        self.assertEqual(data["pedidos_omitidos"], [])
        self.assertEqual(pre.pedidos_omitidos, [])
        detalle = self._detalle(pre)
        self.assertEqual((detalle["pedidos_omitidos_fuente"], detalle["pedidos_omitidos"]), ("registrada", []))
        self.assertEqual(self._motivos(detalle), {self.libre.pk: None})

    def test_folio_nulo_se_conserva(self):
        pre = self._resurtido(self.libre, self.sin_folio)
        esperado = [{"id": self.sin_folio.pk, "folio": None, "motivo": "cancelado"}]
        self.assertEqual(self._convertir(pre)["pedidos_omitidos"], esperado)
        self.assertEqual(self._detalle(pre)["pedidos_omitidos"], esperado)

    def test_evento_op_creada_lista_los_omitidos(self):
        from produccion.models import PreOrdenEvento

        pre = self._resurtido(self.libre, self.cancelado, self.sin_folio)
        folio_op = self._convertir(pre)["folio_op"]
        descripcion = PreOrdenEvento.objects.get(pre_orden=pre, evento=PreOrdenEvento.Evento.OP_CREADA).descripcion
        self.assertEqual(
            descripcion,
            f"OP {folio_op}. Pedidos omitidos: P-980-C (cancelado), #{self.sin_folio.pk} (cancelado).",
        )

    def test_evento_op_creada_sin_omitidos_no_cambia(self):
        from produccion.models import PreOrdenEvento

        pre = self._resurtido(self.libre)
        folio_op = self._convertir(pre)["folio_op"]
        self.assertEqual(
            PreOrdenEvento.objects.get(pre_orden=pre, evento=PreOrdenEvento.Evento.OP_CREADA).descripcion,
            f"OP {folio_op}.",
        )

    def test_evento_op_creada_con_muchos_omitidos_cabe_y_dice_cuantos_faltan(self):
        from produccion.services.pre_orden_service import LARGO_DESCRIPCION_EVENTO, descripcion_op_creada

        omitidos = [{"id": i, "folio": f"P-{i:06d}", "motivo": "cancelado"} for i in range(1, 31)]
        texto = descripcion_op_creada("OP-000001", omitidos)
        self.assertLessEqual(len(texto), LARGO_DESCRIPCION_EVENTO)
        self.assertRegex(texto, r"^OP OP-000001\. Pedidos omitidos: P-000001 \(cancelado\), .* y \d+ más\.$")
        listados = texto.count("(cancelado)")
        self.assertTrue(texto.endswith(f" y {30 - listados} más."))
        # El último listado está completo: no se corta a media entrada.
        self.assertIn(f"P-{listados:06d} (cancelado) y", texto)

    def test_pre_orden_de_pedido_no_guarda_omitidos(self):
        from produccion.models import OrdenProduccion
        from produccion.services.pre_orden_service import marcar_convertida

        self._convertir(self._resurtido(self.libre))
        op = OrdenProduccion.objects.get(empresa=self.empresa)
        pre = self._pre(pedido=self.libre)
        marcar_convertida(pre, op, self.usuario, [])
        pre.refresh_from_db()
        self.assertEqual((pre.estatus, pre.op_id, pre.pedidos_omitidos), ("convertida", op.pk, None))
        detalle = self._detalle(pre)
        self.assertEqual((detalle["pedidos_omitidos"], detalle["pedidos_omitidos_fuente"]), (None, None))

    # --- vista previa y registro ---------------------------------------------
    def test_vista_previa_coincide_con_crear_op_en_listado_y_detalle(self):
        from produccion.models import PreOrdenProduccion

        E = PreOrdenProduccion.Estatus
        pedidos = (self.libre, self.cancelado, self.baja, self.ajeno, self.cancelado_baja)
        for estatus in (E.PENDIENTE_ACEPTAR, E.LISTA):
            with self.subTest(estatus=estatus):
                pre = self._resurtido(*pedidos)
                PreOrdenProduccion.objects.filter(pk=pre.pk).update(estatus=estatus)
                previas = [self._detalle(pre), self._fila(pre)]
                for data in previas:
                    self.assertEqual(data["pedidos_omitidos_fuente"], "vista_previa")
                    self.assertIsNone(data["pedidos_omitidos"])
                    # El front sigue recibiendo sus campos; los auxiliares no salen.
                    self.assertEqual(set(data["pedidos_vinculados"][0]), {"id", "folio", "cliente_nombre", "motivo_omision"})
                PreOrdenProduccion.objects.filter(pk=pre.pk).update(estatus=E.LISTA)
                omitidos = self._convertir(pre)["pedidos_omitidos"]
                esperado = {p.pk: None for p in pedidos} | {o["id"]: o["motivo"] for o in omitidos}
                for data in previas:
                    self.assertEqual(self._motivos(data), esperado)
                self.assertEqual(self._motivos(self._detalle(pre)), esperado)

    def test_registro_no_se_recalcula_con_el_estado_actual(self):
        from ventas.models import Pedido

        pre = self._resurtido(self.libre, self.cancelado)
        self._convertir(pre)
        Pedido.objects.filter(pk=self.libre.pk).update(estatus=Pedido.ESTATUS_CANCELADO)
        Pedido.objects.filter(pk=self.cancelado.pk).update(estatus=3)
        for data in (self._detalle(pre), self._fila(pre)):
            self.assertEqual(data["pedidos_omitidos_fuente"], "registrada")
            self.assertEqual(self._motivos(data), {self.libre.pk: None, self.cancelado.pk: "cancelado"})

    def test_convertida_sin_registro(self):
        from produccion.models import PreOrdenEvento, PreOrdenProduccion

        E = PreOrdenProduccion.Estatus
        convertida = self._resurtido(self.libre, self.cancelado, estatus=E.CONVERTIDA)
        # Cancelada después de convertirse y con la OP ya dada de baja (``op`` en null).
        cancelada = self._resurtido(self.cancelado, estatus=E.CANCELADA)
        PreOrdenEvento.objects.create(pre_orden=cancelada, evento=PreOrdenEvento.Evento.OP_CREADA)
        for pre in (convertida, cancelada):
            for data in (self._detalle(pre), self._fila(pre)):
                self.assertEqual(data["pedidos_omitidos_fuente"], "sin_registro")
                self.assertIsNone(data["pedidos_omitidos"])
                self.assertEqual(set(self._motivos(data).values()), {None})

    def test_fuente_nula_cuando_no_aplica(self):
        from produccion.models import PreOrdenProduccion

        E = PreOrdenProduccion.Estatus
        casos = {
            "cancelada sin convertirse": self._resurtido(self.cancelado, estatus=E.CANCELADA),
            "rechazada": self._resurtido(self.cancelado, estatus=E.RECHAZADA),
            "origen pedido": self._pre(pedido=self.libre),
        }
        for caso, pre in casos.items():
            with self.subTest(caso=caso):
                data = self._detalle(pre)
                self.assertIsNone(data["pedidos_omitidos_fuente"])
                self.assertEqual(set(self._motivos(data).values()) - {None}, set())

    def test_listado_no_crece_en_consultas(self):
        from produccion.models import PreOrdenEvento, PreOrdenProduccion

        E = PreOrdenProduccion.Estatus

        def consultas():
            with CaptureQueriesContext(connection) as ctx:
                resp = self._api().get(self.URL)
            self.assertEqual(resp.status_code, 200)
            return len(ctx.captured_queries)

        self._resurtido(self.libre, self.cancelado)
        una = consultas()
        for estatus in (E.LISTA, E.CONVERTIDA, E.CANCELADA, E.PENDIENTE_ACEPTAR):
            pre = self._resurtido(self.libre, self.cancelado, self.baja, self.ajeno, estatus=estatus)
            PreOrdenEvento.objects.create(pre_orden=pre, evento=PreOrdenEvento.Evento.OP_CREADA)
        convertida = self._resurtido(self.libre, self.cancelado)
        self._convertir(convertida)
        self.assertEqual(consultas(), una)
        self.assertEqual(una, 1)

    def test_otra_empresa_404(self):
        from nucleo.models import Empresa, Sucursal
        from usuarios.models import Usuario

        pre = self._resurtido(self.libre, self.cancelado)
        otra = Empresa.objects.create(codigo="ec980-b", razon_social="Otra SA")
        ajeno = Usuario.objects.create(
            username="ec980b", email="ec980b@ec980.test", empresa=otra,
            sucursal_default=Sucursal.objects.create(empresa=otra, codigo="B", nombre="B"), is_admin_empresa=True,
        )
        self.assertEqual(self._api(ajeno).get(f"{self.URL}{pre.pk}/").status_code, 404)
        data = self._api(ajeno).get(self.URL).json()
        filas = data["results"] if isinstance(data, dict) else data
        self.assertNotIn(pre.pk, [f["id"] for f in filas])


class CanceladoPorNombreProduccionTests(TestCase):
    """EC-966: ``cancelado_por_nombre`` junto a ``cancelado_por`` en OP, OB, OR,
    OCM y SM (detalle, listado y respuesta de cancelar), sin consultas por fila."""

    URL = "/api/v1/produccion/"
    # ``(ruta, modelo, campo del folio, campo del estatus, valor de Cancelado)``
    SERVICIOS = (
        ("orden-bordado", OrdenesBordado, "folio_bordado", "estatus_bordado", 8),
        ("orden-reflejante", OrdenesReflejante, "folio_reflejante", "estatus_reflejante", 7),
        ("orden-corte-manga", OrdenesCorteManga, "folio_ocm", "estatus_corte", 7),
    )

    @classmethod
    def setUpTestData(cls):
        from terceros.models import Proveedor

        cls.empresa = Empresa.objects.create(codigo="ec966", razon_social="EC966 SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="E96", nombre="Matriz")
        SerieFolio.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, tipo_documento="Salida a Maquila", serie="SM",
            relleno_ceros=5, separador="-",
        )
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.usuario = Usuario.objects.create(
            username="ec966@acme.test", email="ec966@acme.test", first_name="Ana", last_name="López",
            empresa=cls.empresa, sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.sin_nombre = Usuario.objects.create(
            username="sin-nombre@acme.test", email="sin-nombre@acme.test",
            empresa=cls.empresa, sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.cliente = Cliente.objects.create(
            empresa=cls.empresa, nombre="Cliente", razon_social="CLIENTE SA", rfc="CLI010101AA1",
        )
        cls.pedido = Pedido.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, cliente=cls.cliente, moneda=cls.moneda,
            persona_pagos="Pagos", correo_facturas="f@acme.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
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
        cls.unidad = UnidadMedida.objects.create(clave="PZA", nombre="Pieza")

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(self.usuario)
        self._n = 0

    # --- helpers ---------------------------------------------------------------

    def _folio(self, prefijo):
        self._n += 1
        return f"{prefijo}-966-{self._n}"

    def _op(self):
        return OrdenProduccion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, folio_op=self._folio("OP"), pedido=self.pedido,
            centro_confeccion=self.maquilero, costo_maquila_unitario=Decimal("10"),
        )

    def _servicio(self, modelo, campo_folio):
        return modelo.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pedido=self.pedido,
            **{campo_folio: self._folio("ORD")},
        )

    def _sm(self):
        op = self._op()
        det = OrdenProduccionDetalle.objects.create(
            op=op, bom=ListaMaterialBom.objects.create(empresa=self.empresa),
            cantidad=Decimal("5"), unidad=self.unidad,
        )
        resp = self.client.post(
            f"{self.URL}salidas-maquila/",
            {"op": op.pk, "detalles": [{"op_detalle": det.pk, "cantidad": "2"}]}, format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.content[:300])
        return SalidaMaquila.objects.get(pk=resp.json()["id"])

    def _get(self, url, **params):
        resp = self.client.get(url, params)
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        return resp.json()

    @staticmethod
    def _filas(data):
        return data["results"] if isinstance(data, dict) and "results" in data else data

    def _fila(self, url, pk):
        filas = [f for f in self._filas(self._get(url)) if f["id"] == pk]
        self.assertEqual(len(filas), 1)
        return filas[0]

    def _assert_cancelada_por_ana(self, data):
        self.assertEqual((data["cancelado_por"], data["cancelado_por_nombre"]), (self.usuario.pk, "Ana López"))

    # --- sin cancelar ----------------------------------------------------------

    def test_null_si_no_esta_cancelada(self):
        op = self._op()
        for data in (
            self._get(f"{self.URL}orden-produccion/{op.pk}/"),
            self._get(f"{self.URL}orden-produccion/onboarding/", op_id=op.pk),
        ):
            self.assertIn("cancelado_por_nombre", data)
            self.assertIsNone(data["cancelado_por_nombre"])
        for ruta, modelo, campo_folio, _, _ in self.SERVICIOS:
            with self.subTest(ruta=ruta):
                orden = self._servicio(modelo, campo_folio)
                for data in (self._get(f"{self.URL}{ruta}/{orden.pk}/"), self._fila(f"{self.URL}{ruta}/", orden.pk)):
                    self.assertIn("cancelado_por_nombre", data)
                    self.assertIsNone(data["cancelado_por_nombre"])
        sm = self._sm()
        for data in (self._get(f"{self.URL}salidas-maquila/{sm.pk}/"), self._fila(f"{self.URL}salidas-maquila/", sm.pk)):
            self.assertIn("cancelado_por_nombre", data)
            self.assertIsNone(data["cancelado_por_nombre"])

    # --- cancelar cada tipo ----------------------------------------------------

    def test_op_por_estatus(self):
        op = self._op()
        resp = self.client.post(
            f"{self.URL}orden-produccion/{op.pk}/estatus/",
            {"estatus_op": int(OrdenProduccion.EstatusOrdenProduccion.CANCELADO), "motivo": "Cliente canceló"},
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        self._assert_cancelada_por_ana(resp.json())
        self._assert_cancelada_por_ana(self._get(f"{self.URL}orden-produccion/{op.pk}/"))
        self._assert_cancelada_por_ana(self._get(f"{self.URL}orden-produccion/onboarding/", op_id=op.pk))

    def test_ob_or_ocm_por_cancelar(self):
        for ruta, modelo, campo_folio, _, _ in self.SERVICIOS:
            with self.subTest(ruta=ruta):
                orden = self._servicio(modelo, campo_folio)
                resp = self.client.post(
                    f"{self.URL}{ruta}/{orden.pk}/cancelar/", {"motivo": "Ya no va"}, format="json",
                )
                self.assertEqual(resp.status_code, 200, resp.content[:300])
                self._assert_cancelada_por_ana(resp.json())
                self._assert_cancelada_por_ana(self._get(f"{self.URL}{ruta}/{orden.pk}/"))
                self._assert_cancelada_por_ana(self._fila(f"{self.URL}{ruta}/", orden.pk))

    def test_sm_por_cancelar(self):
        sm = self._sm()
        resp = self.client.post(f"{self.URL}salidas-maquila/{sm.pk}/cancelar/", {"motivo": "Error"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        self._assert_cancelada_por_ana(resp.json())
        self._assert_cancelada_por_ana(self._get(f"{self.URL}salidas-maquila/{sm.pk}/"))
        self._assert_cancelada_por_ana(self._fila(f"{self.URL}salidas-maquila/", sm.pk))

    def test_sin_nombre_usa_el_correo(self):
        orden = self._servicio(OrdenesBordado, "folio_bordado")
        self.client.force_authenticate(self.sin_nombre)
        resp = self.client.post(f"{self.URL}orden-bordado/{orden.pk}/cancelar/", {"motivo": "x"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        self.assertEqual(resp.json()["cancelado_por_nombre"], "sin-nombre@acme.test")

    # --- consultas -------------------------------------------------------------

    def _cancelar_en_bd(self, modelo, pk, campo_estatus, valor):
        # Un usuario distinto por fila: sin ``select_related`` cada una pediría el suyo.
        self._n += 1
        usuario = Usuario.objects.create(
            username=f"c{self._n}@acme.test", email=f"c{self._n}@acme.test", first_name=f"C{self._n}",
            empresa=self.empresa,
        )
        modelo.objects.filter(pk=pk).update(
            **{campo_estatus: valor}, motivo_cancelacion="x", fecha_cancelacion=timezone.now(),
            cancelado_por=usuario,
        )

    def _consultas(self, url):
        with CaptureQueriesContext(connection) as ctx:
            filas = self._filas(self._get(url))
        self.assertTrue(all(f["cancelado_por_nombre"] for f in filas))
        return len(ctx.captured_queries), len(filas)

    def test_listados_no_crecen_con_canceladas(self):
        for ruta, modelo, campo_folio, campo_estatus, valor in self.SERVICIOS:
            with self.subTest(ruta=ruta):
                orden = self._servicio(modelo, campo_folio)
                self._cancelar_en_bd(modelo, orden.pk, campo_estatus, valor)
                una, filas = self._consultas(f"{self.URL}{ruta}/")
                self.assertEqual(filas, 1)
                for _ in range(3):
                    orden = self._servicio(modelo, campo_folio)
                    self._cancelar_en_bd(modelo, orden.pk, campo_estatus, valor)
                self.assertEqual(self._consultas(f"{self.URL}{ruta}/"), (una, 4))
        cancelada = SalidaMaquila.Estatus.CANCELADA
        self._cancelar_en_bd(SalidaMaquila, self._sm().pk, "estatus", cancelada)
        una, filas = self._consultas(f"{self.URL}salidas-maquila/")
        self.assertEqual(filas, 1)
        for _ in range(3):
            self._cancelar_en_bd(SalidaMaquila, self._sm().pk, "estatus", cancelada)
        self.assertEqual(self._consultas(f"{self.URL}salidas-maquila/"), (una, 4))


class PreOrdenOpEstatusTests(TestCase):
    """EC-968: el listado y el detalle de ``pre-ordenes`` traen ``op_estatus`` y
    ``op_estatus_display`` de la OP ligada (``null`` sin OP), sin consultas por fila."""

    URL = "/api/v1/produccion/pre-ordenes/"

    @classmethod
    def setUpTestData(cls):
        from produccion.models import PreOrdenProduccion
        cls.empresa = Empresa.objects.create(codigo="acme-poe", razon_social="acme-poe SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="Matriz")
        cls.usuario = Usuario.objects.create(
            username="poe", email="poe@acme-poe.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.E = PreOrdenProduccion.Estatus
        cls.sin_op = cls._pre(cls.E.EN_COMPRA)

    @classmethod
    def _op(cls, folio, estatus):
        return OrdenProduccion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, folio_op=folio, estatus_op=estatus,
        )

    @classmethod
    def _pre(cls, estatus, op=None):
        from produccion.models import PreOrdenProduccion
        return PreOrdenProduccion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, origen=PreOrdenProduccion.Origen.RESURTIDO,
            estatus=estatus, op=op,
        )

    def _client(self):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        return client

    def test_sin_op_es_null(self):
        r = self._client().get(f"{self.URL}{self.sin_op.pk}/")
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(r.data["op_estatus"])
        self.assertIsNone(r.data["op_estatus_display"])
        fila = next(f for f in self._client().get(self.URL).data if f["id"] == self.sin_op.pk)
        self.assertIsNone(fila["op_estatus"])
        self.assertIsNone(fila["op_estatus_display"])

    def test_op_activa(self):
        op = self._op("OP-POE-1", OrdenProduccion.EstatusOrdenProduccion.BORDANDO)
        pre = self._pre(self.E.CONVERTIDA, op)
        r = self._client().get(f"{self.URL}{pre.pk}/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["op_estatus"], OrdenProduccion.EstatusOrdenProduccion.BORDANDO)
        self.assertEqual(r.data["op_estatus_display"], "En produccion")
        fila = next(f for f in self._client().get(self.URL).data if f["id"] == pre.pk)
        self.assertEqual(fila["op_estatus"], OrdenProduccion.EstatusOrdenProduccion.BORDANDO)

    def test_op_cancelada_y_cancelar_la_trae(self):
        op = self._op("OP-POE-2", OrdenProduccion.EstatusOrdenProduccion.CANCELADO)
        pre = self._pre(self.E.CONVERTIDA, op)
        r = self._client().get(f"{self.URL}{pre.pk}/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["op_estatus"], 7)
        self.assertEqual(r.data["op_estatus_display"], "Cancelado")
        fila = next(f for f in self._client().get(self.URL).data if f["id"] == pre.pk)
        self.assertEqual((fila["op_estatus"], fila["op_estatus_display"]), (7, "Cancelado"))
        r = self._client().post(f"{self.URL}{pre.pk}/cancelar/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["estatus"], self.E.CANCELADA)
        self.assertEqual((r.data["op_estatus"], r.data["op_estatus_display"]), (7, "Cancelado"))

    def test_listado_consultas_constantes(self):
        def consultas():
            client = self._client()
            with CaptureQueriesContext(connection) as ctx:
                r = client.get(self.URL)
            self.assertEqual(r.status_code, 200)
            return len(ctx.captured_queries), len(r.data)

        base, n1 = consultas()
        for i, est in enumerate((OrdenProduccion.EstatusOrdenProduccion.PENDIENTE,
                                 OrdenProduccion.EstatusOrdenProduccion.CANCELADO,
                                 OrdenProduccion.EstatusOrdenProduccion.COMPLETADO)):
            self._pre(self.E.CONVERTIDA, self._op(f"OP-POE-L{i}", est))
        varias, n4 = consultas()
        self.assertEqual((n1, n4), (1, 4))
        self.assertEqual(varias, base)


class DetalleProductoNombreExternoTests(SimpleTestCase):
    """#1379 (EC-963): el renglón de una muestra con SKU (``producto`` null)
    publica el nombre de su línea del pedido; el de catálogo, ``null``."""

    def test_renglon_de_muestra_publica_el_nombre_de_la_linea(self):
        from produccion.api.serializers import (
            OrdenBordadoDetalleListSerializer, OrdenCorteMangaDetalleListSerializer,
            OrdenReflejanteDetalleListSerializer,
        )
        for modelo, serializer in (
            (OrdenBordadoDetalle, OrdenBordadoDetalleListSerializer),
            (OrdenReflejanteDetalle, OrdenReflejanteDetalleListSerializer),
            (OrdenCorteMangaDetalle, OrdenCorteMangaDetalleListSerializer),
        ):
            with self.subTest(serializer=serializer.__name__):
                muestra = modelo(cantidad=1, pedido_detalle=PedidoDetalle(producto_nombre_externo="Muestra"))
                catalogo = modelo(cantidad=1, pedido_detalle=PedidoDetalle())
                self.assertEqual(serializer(muestra).data["producto_nombre_externo"], "Muestra")
                self.assertIsNone(serializer(catalogo).data["producto_nombre_externo"])


class OnboardingReglasTests(TestCase):
    """Reglas de #1449 en el onboarding de OB, OR y OCM (#1466): alcance del GET por
    sucursal (#1446), ids repetidos 5 y "5" (#1447), tope con la fila bloqueada
    (#1445) y paridad entre el ``disponible`` del GET y el tope del POST (#1444)."""

    BASE = "/api/v1/produccion/"
    #: (url, flag de la talla, módulo del service, código de lectura)
    ORDENES = (
        ("orden-bordado/onboarding/", "lleva_bordado", "orden_bordado_service", "R-PRODUCCION-OB"),
        ("orden-reflejante/onboarding/", "lleva_reflejante", "orden_reflejante_service", "R-PRODUCCION-OR"),
        ("orden-corte-manga/onboarding/", "lleva_corte_manga", "orden_corte_manga_service", "R-PRODUCCION-CM"),
    )

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="onb-a", razon_social="Onb A SA")
        cls.otra = Empresa.objects.create(codigo="onb-b", razon_social="Onb B SA")
        cls.mty = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="Monterrey")
        cls.slt = Sucursal.objects.create(empresa=cls.empresa, codigo="SLT", nombre="Saltillo")
        cls.suc_b = Sucursal.objects.create(empresa=cls.otra, codigo="GDL", nombre="Guadalajara")
        for suc in (cls.mty, cls.slt, cls.suc_b):
            for tipo_documento, serie in SERIES:
                SerieFolio.objects.create(empresa=suc.empresa, sucursal=suc, tipo_documento=tipo_documento, serie=serie)
        cls.admin = Usuario.objects.create(
            username="onb-admin", email="onb-admin@x.test", empresa=cls.empresa, sucursal_default=cls.mty,
            is_admin_empresa=True,
        )
        cls.root = Usuario.objects.create(
            username="onb-root", email="onb-root@x.test", empresa=cls.empresa, sucursal_default=cls.mty, is_superuser=True,
        )
        cls.root_b = Usuario.objects.create(
            username="onb-root-b", email="onb-root-b@x.test", empresa=cls.otra, sucursal_default=cls.suc_b,
            is_superuser=True,
        )
        cls.normal = Usuario.objects.create(
            username="onb-normal", email="onb-normal@x.test", empresa=cls.empresa, sucursal_default=cls.mty,
        )
        _conceder_permisos(cls.normal, cls.empresa, [c for *_, c in cls.ORDENES])
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.talla_ch = Talla.objects.create(nombre="CH-1466")
        cls.talla_g = Talla.objects.create(nombre="G-1466")
        cls.color = Color.objects.create(nombre="Negro 1466", codigo="N66", codigo_hex="#000000")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera 1466")
        cls.variante = ProductoVariante.objects.create(
            producto=cls.producto, empresa=cls.empresa, color=cls.color, talla=cls.talla_ch, sku="ONB-1466-CH",
            precio_base="1",
        )
        # Existencia PT de la variante: 3 en MTY y 40 en SLT.
        for suc, cantidad in ((cls.mty, 3), (cls.slt, 40)):
            almacen = Almacen.objects.create(
                empresa=cls.empresa, sucursal=suc, codigo=f"PT-{suc.codigo}", nombre="PT", tipo_almacen="PT",
            )
            Existencia.objects.create(almacen=almacen, producto_variante=cls.variante, cantidad=cantidad)

    def _pedido(self, sucursal, tallas, programado=None):
        """Pedido con sus tallas marcadas para los tres destinos y programado a los
        tres (por omisión, todo lo del pedido). ``tallas``: ``[(talla, cantidad)]``."""
        pedido = Pedido.objects.create(
            empresa=sucursal.empresa, sucursal=sucursal,
            cliente=Cliente.objects.create(empresa=sucursal.empresa, nombre=f"Cliente {sucursal.codigo}"),
            moneda=self.moneda, persona_pagos="Pagos", correo_facturas="pagos@x.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        detalle = PedidoDetalle.objects.create(pedido=pedido, producto=self.producto)
        pdts = [
            PedidoDetalleTalla.objects.create(
                pedido_detalle=detalle, talla=talla, cantidad=cantidad,
                variante=self.variante if talla == self.talla_ch else None,
                lleva_bordado=True, lleva_reflejante=True, lleva_corte_manga=True,
            )
            for talla, cantidad in tallas
        ]
        _programar(pedido)
        if programado is not None:
            pedido.programacion_conf = {"programaciones": [{"destino": d, "cantidad": programado} for d in DESTINOS]}
            pedido.save(update_fields=["programacion_conf"])
        return pedido, pdts

    def _cli(self, user):
        c = APIClient()
        c.force_authenticate(user=user)
        return c

    def _get(self, user, url):
        resp = self._cli(user).get(self.BASE + url)
        self.assertEqual(resp.status_code, 200, resp.content)
        return {p["id"]: p for p in resp.json()["pedidos"]}

    def _post(self, url, pedido, override=None):
        body = {"pedido": pedido.pk}
        if override is not None:
            body["detalles_override"] = override
        return self._cli(self.admin).post(self.BASE + url, body, format="json")

    def test_get_admin_y_superusuario_ven_todas_las_sucursales_de_su_empresa(self):
        en_mty, _ = self._pedido(self.mty, [(self.talla_ch, 5)])
        en_slt, _ = self._pedido(self.slt, [(self.talla_ch, 5)])
        en_b, _ = self._pedido(self.suc_b, [(self.talla_ch, 5)])
        todos = {en_mty.pk, en_slt.pk, en_b.pk}
        for url, *_ in self.ORDENES:
            for user, esperados in (
                (self.admin, {en_mty.pk, en_slt.pk}),
                (self.root, {en_mty.pk, en_slt.pk}),
                (self.normal, {en_mty.pk}),
                (self.root_b, {en_b.pk}),  # otra empresa activa: no ve los de A
            ):
                with self.subTest(url=url, user=user.username):
                    self.assertEqual(set(self._get(user, url)) & todos, esperados)

    def test_get_existencias_pt_con_el_mismo_alcance(self):
        """Solo OB publica ``existencias`` (OR y OCM no las calculan)."""
        pedido, _ = self._pedido(self.mty, [(self.talla_ch, 5)])
        url = self.ORDENES[0][0]
        for user, existencias in ((self.admin, 43), (self.root, 43), (self.normal, 3)):
            with self.subTest(user=user.username):
                linea = self._get(user, url)[pedido.pk]["detalles"][0]
                self.assertEqual(linea["existencias"], existencias)

    def test_id_repetido_como_numero_y_texto_responde_400_sin_crear_orden(self):
        pedido, (pdt,) = self._pedido(self.mty, [(self.talla_ch, 5)])
        modelos = (OrdenesBordado, OrdenesReflejante, OrdenesCorteManga)
        for url, *_ in self.ORDENES:
            with self.subTest(url=url):
                antes = [m.objects.count() for m in modelos]
                resp = self._post(url, pedido, [
                    {"pedido_detalle_talla_id": pdt.pk, "cantidad": 1},
                    {"pedido_detalle_talla_id": str(pdt.pk), "cantidad": 1},
                ])
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn("repetido", str(resp.json()["detalles_override"]))
                self.assertEqual([m.objects.count() for m in modelos], antes)

    def test_tope_con_la_programacion_de_la_fila_bloqueada(self):
        """Si ``programacion_conf`` cambia entre el serializer y el candado, topa con
        el valor de la fila bloqueada (antes: con el que había leído el serializer)."""
        from ventas.services.retencion_service import bloquear_pedido_vivo

        def bloquear_tras_reprogramar(pedido_id):
            Pedido.objects.filter(pk=pedido_id).update(programacion_conf={
                "programaciones": [{"destino": d, "cantidad": 2} for d in DESTINOS],
            })
            return bloquear_pedido_vivo(pedido_id)

        for url, _flag, servicio, _ in self.ORDENES:
            with self.subTest(url=url):
                pedido, _ = self._pedido(self.mty, [(self.talla_ch, 5)])
                with mock.patch(f"produccion.services.{servicio}.bloquear_pedido_vivo", bloquear_tras_reprogramar):
                    resp = self._post(url, pedido)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn("excede lo programado", str(resp.json()))
                self.assertIn("(2 piezas", str(resp.json()))

    def test_paridad_disponible_del_get_con_el_tope_del_post(self):
        """Una orden activa con piezas en una talla a la que luego se le quitó
        ``lleva_*``: el GET las sigue contando como asignadas, igual que el POST."""
        for url, flag, _servicio, _ in self.ORDENES:
            with self.subTest(url=url):
                pedido, (ch, g) = self._pedido(self.mty, [(self.talla_ch, 5), (self.talla_g, 20)], programado=10)
                resp = self._post(url, pedido, [{"pedido_detalle_talla_id": ch.pk, "cantidad": 5}])
                self.assertEqual(resp.status_code, 201, resp.content)
                PedidoDetalleTalla.objects.filter(pk=ch.pk).update(**{flag: False})

                programado = self._get(self.admin, url)[pedido.pk]["programado"]
                self.assertEqual((programado["asignado"], programado["disponible"]), (5.0, 5.0))
                disponible = int(programado["disponible"])
                resp = self._post(url, pedido, [{"pedido_detalle_talla_id": g.pk, "cantidad": disponible + 1}])
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn("excede lo programado", str(resp.json()))
                resp = self._post(url, pedido, [{"pedido_detalle_talla_id": g.pk, "cantidad": disponible}])
                self.assertEqual(resp.status_code, 201, resp.content)



class PreOrdenResurtidoErroresDeRenglonTests(TestCase):
    """#1590: el alta de resurtido (``POST pre-ordenes/``) emite los errores de sus
    renglones con la forma de DRF 3.18, con la llave que mandó el cliente (``lineas`` o
    su alias ``tallas``); la lista vacía es un error del campo (lista de mensajes)."""

    URL = "/api/v1/produccion/pre-ordenes/"

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="res1590", razon_social="Resurtido 1590 SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="R90", nombre="Resurtido 1590")
        cls.usuario = Usuario.objects.create(
            username="res1590@example.com", email="res1590@example.com", empresa=cls.empresa,
            is_admin_empresa=True,
        )

    def _post(self, **cuerpo):
        client = APIClient()
        client.force_authenticate(self.usuario)
        datos = {"sucursal": self.sucursal.pk,
                 "fecha_compromiso": (timezone.localdate() + timedelta(days=7)).isoformat(), **cuerpo}
        return client.post(self.URL, datos, format="json")

    def test_renglones_con_error_por_indice(self):
        resp = self._post(lineas=[{"sku": "NO-1590", "cantidad": 1}, {"sku": "NO-1590-B", "cantidad": 0}])
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"lineas": {
            "0": {"sku": ["SKU no encontrado."]},
            "1": {"sku": ["SKU no encontrado."], "cantidad": ["La cantidad debe ser mayor a 0."]},
        }})

    def test_alias_tallas_y_lista_vacia(self):
        resp = self._post(tallas=[{"sku": "NO-1590", "cantidad": 1}])
        self.assertEqual(resp.json(), {"tallas": {"0": {"sku": ["SKU no encontrado."]}}})
        resp = self._post(lineas=[])
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"lineas": ["Indica al menos un SKU."]})


class PreOrdenResurtidoProductoDadoDeBajaTests(TestCase):
    """#1725: el alta de resurtido (``POST pre-ordenes/``) rechaza la variante de un
    producto dado de baja, por ``sku`` o por ``variante``, con «Producto dado de baja.»
    en su renglón: la regla de ``catalogo-resurtido/?skus=``, que ya la dejaba en
    ``no_encontrados``. Antes el alta la aceptaba y la resurtía."""

    URL = "/api/v1/produccion/pre-ordenes/"

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="res1725", razon_social="Resurtido 1725 SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="R25", nombre="Resurtido 1725")
        cls.usuario = Usuario.objects.create(
            username="res1725@example.com", email="res1725@example.com", empresa=cls.empresa,
            is_admin_empresa=True,
        )
        unidad = UnidadMedida.objects.get_or_create(clave="PZA", defaults={"nombre": "Pieza"})[0]
        mp = TipoProducto.objects.get_or_create(codigo="MP", defaults={"nombre": "Materia prima"})[0]
        tela = Producto.objects.create(tipo=mp, empresa=cls.empresa, nombre="Tela 1725")
        color = Color.objects.create(nombre="Marino 1725", codigo="472", codigo_hex="#000080")
        tallas = [Talla.objects.create(nombre=n) for n in ("CH", "M", "G")]

        def variantes(nombre, prefijo, activo=True):
            # Variantes activas con BOM con materiales: sin la regla, se fabricarían.
            p = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre=nombre, activo=activo)
            out = []
            for talla in tallas:
                v = ProductoVariante.objects.create(
                    producto=p, empresa=cls.empresa, color=color, talla=talla, sku=f"{prefijo}-{talla.nombre}",
                    precio_base=1,
                )
                bom = ListaMaterialBom.objects.create(empresa=cls.empresa, producto_variante=v)
                BomDetalle.objects.create(bom=bom, componente=tela, cantidad=1, unidad=unidad)
                out.append(v)
            return out

        cls.vigentes = variantes("Camisola vigente 1725", "VIG1725")
        cls.de_baja = variantes("Camisola de baja 1725", "BAJA1725", activo=False)

    def _post(self, lineas):
        client = APIClient()
        client.force_authenticate(self.usuario)
        return client.post(self.URL, {
            "origen": "resurtido", "sucursal": self.sucursal.pk, "lineas": lineas,
            "fecha_compromiso": (timezone.localdate() + timedelta(days=7)).isoformat(),
        }, format="json")

    def _sin_resurtidos(self):
        from produccion.models import PreOrdenEvento, PreOrdenProduccion, PreOrdenProduccionDetalle
        self.assertFalse(PreOrdenProduccion.objects.filter(empresa=self.empresa).exists())
        self.assertFalse(PreOrdenProduccionDetalle.objects.filter(pre_orden__empresa=self.empresa).exists())
        self.assertFalse(PreOrdenEvento.objects.filter(pre_orden__empresa=self.empresa).exists())

    def test_por_sku_o_por_variante_responde_400_sin_crear_nada(self):
        baja = self.de_baja[0]
        for linea, campo in (({"sku": baja.sku}, "sku"), ({"variante": baja.pk}, "variante")):
            with self.subTest(campo=campo):
                resp = self._post([{**linea, "cantidad": 5}])
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(resp.json(), {"lineas": {"0": {campo: ["Producto dado de baja."]}}})
        self._sin_resurtidos()

    def test_solo_los_renglones_de_baja_llevan_el_error_y_es_todo_o_nada(self):
        resp = self._post([
            {"sku": self.vigentes[0].sku, "cantidad": 5},
            {"variante": self.de_baja[1].pk, "cantidad": 0},
            {"sku": self.de_baja[2].sku, "cantidad": 3},
        ])
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"lineas": {
            "1": {"variante": ["Producto dado de baja."], "cantidad": ["La cantidad debe ser mayor a 0."]},
            "2": {"sku": ["Producto dado de baja."]},
        }})
        self._sin_resurtidos()

    def test_variante_inactiva_sigue_sin_encontrarse(self):
        # La baja de la variante manda sobre la del producto: el mensaje de siempre.
        ProductoVariante.objects.filter(pk__in=[self.vigentes[2].pk, self.de_baja[2].pk]).update(activo=False)
        for v in (self.vigentes[2], self.de_baja[2]):
            with self.subTest(sku=v.sku):
                resp = self._post([{"sku": v.sku, "cantidad": 1}, {"variante": v.pk, "cantidad": 1}])
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(resp.json(), {"lineas": {
                    "0": {"sku": ["SKU no encontrado."]}, "1": {"variante": ["Variante no encontrada."]},
                }})

    def test_producto_vigente_se_resurte_como_antes(self):
        from produccion.models import PreOrdenProduccion
        resp = self._post([{"sku": self.vigentes[0].sku, "cantidad": 5}, {"variante": self.vigentes[1].pk, "cantidad": 2}])
        self.assertEqual(resp.status_code, 201, resp.content)
        pre = PreOrdenProduccion.objects.get(pk=resp.json()["id"])
        self.assertEqual((pre.origen, pre.estatus), ("resurtido", PreOrdenProduccion.Estatus.PENDIENTE_ACEPTAR))
        self.assertEqual(
            sorted(pre.detalles.values_list("producto_variante__sku", "tipo_linea", "cantidad")),
            [("VIG1725-CH", "fabricado", Decimal("5")), ("VIG1725-M", "fabricado", Decimal("2"))],
        )

    def test_misma_regla_que_catalogo_resurtido(self):
        client = APIClient()
        client.force_authenticate(self.usuario)
        skus = [self.vigentes[0].sku, self.de_baja[0].sku]
        catalogo = client.get(f"{self.URL}catalogo-resurtido/", {"skus": ",".join(skus)}).json()
        self.assertEqual(catalogo["no_encontrados"], [self.de_baja[0].sku])
        resp = self._post([{"sku": sku, "cantidad": 1} for sku in skus])
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"lineas": {"1": {"sku": ["Producto dado de baja."]}}})

    def test_consultas_constantes_sin_importar_cuantos_renglones(self):
        def consultas(n):
            lineas = ([{"sku": v.sku, "cantidad": 1} for v in self.de_baja[:n]]
                      + [{"variante": v.pk, "cantidad": 1} for v in self.vigentes[:n]])
            with CaptureQueriesContext(connection) as ctx:
                resp = self._post(lineas)
            self.assertEqual(resp.status_code, 400, resp.content)
            self.assertEqual(len(resp.json()["lineas"]), n)
            return len(ctx.captured_queries)

        self.assertEqual(consultas(1), consultas(3))


class CatalogoResurtidoSkusTests(TestCase):
    """``GET pre-ordenes/catalogo-resurtido/?skus=``: los SKU pegados en el alta de
    resurtido se resuelven en una sola consulta, sin bajar el catálogo (EC-1035).
    Mismo criterio que el alta: SKU exacto, variante activa de un producto de la empresa."""

    URL = "/api/v1/produccion/pre-ordenes/catalogo-resurtido/"

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="res1035", razon_social="Resurtido 1035 SA")
        cls.usuario = Usuario.objects.create(
            username="res1035@example.com", email="res1035@example.com", empresa=cls.empresa,
            is_admin_empresa=True,
        )
        ajena = Empresa.objects.create(codigo="res1035b", razon_social="Otra 1035 SA")
        color = Color.objects.create(nombre="Marino/Rojo", codigo="470", codigo_hex="#000080")
        tallas = [Talla.objects.create(nombre=n) for n in ("2XCH", "CH", "M")]

        def producto(empresa, cod, skus, activo=True):
            p = Producto.objects.create(tipo=_tipo_producto(), empresa=empresa, nombre=f"Camisola {cod}", cod_proscai=cod)
            for sku, talla in zip(skus, tallas):
                ProductoVariante.objects.create(
                    producto=p, empresa=empresa, color=color, talla=talla, sku=sku, precio_base=1, activo=activo,
                )
            return p

        cls.camisola = producto(cls.empresa, "B00066", ["B00066M/R2XC", "B00066M/RCH", "B00066M/RM"])
        cls.pantalon = producto(cls.empresa, "A00007", ["A00007M/R2XC"])
        producto(cls.empresa, "A00008", ["A00008M/R2XC"], activo=False)
        producto(ajena, "Z00001", ["Z00001M/R2XC"])

    def _get(self, **params):
        client = APIClient()
        client.force_authenticate(self.usuario)
        resp = client.get(self.URL, params)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def test_solo_los_skus_pedidos_y_los_no_encontrados(self):
        data = self._get(skus="B00066M/R2XC, A00007M/R2XC\nB00066M/RM;NO-EXISTE A00008M/R2XC Z00001M/R2XC")
        self.assertEqual(data["count"], 2)
        self.assertEqual(
            {r["codigo"]: [v["sku"] for v in r["variantes"]] for r in data["results"]},
            {"B00066": ["B00066M/R2XC", "B00066M/RM"], "A00007": ["A00007M/R2XC"]},
        )
        # Inactiva o de otra empresa: igual que el alta, no se encuentra.
        self.assertEqual(data["no_encontrados"], ["NO-EXISTE", "A00008M/R2XC", "Z00001M/R2XC"])

    def test_sin_skus_la_respuesta_no_cambia(self):
        data = self._get(q="B00066")
        self.assertNotIn("no_encontrados", data)
        self.assertEqual([v["sku"] for v in data["results"][0]["variantes"]], ["B00066M/R2XC", "B00066M/RCH", "B00066M/RM"])

    def test_consultas_constantes_sin_importar_cuantos_skus(self):
        client = APIClient()
        client.force_authenticate(self.usuario)
        with CaptureQueriesContext(connection) as uno:
            client.get(self.URL, {"skus": "B00066M/R2XC"})
        with CaptureQueriesContext(connection) as varios:
            client.get(self.URL, {"skus": "B00066M/R2XC,B00066M/RCH,A00007M/R2XC,NO-EXISTE"})
        self.assertEqual(len(varios.captured_queries), len(uno.captured_queries))

    def test_mas_de_200_skus_responde_400(self):
        # #1723: antes recortaba a 200 en silencio. Repetidos cuentan una vez.
        client = APIClient()
        client.force_authenticate(self.usuario)
        skus = [f"SKU-{i}" for i in range(201)]
        resp = client.get(self.URL, {"skus": ",".join(skus)})
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(set(resp.json()), {"skus"})
        self.assertEqual(self._get(skus=",".join(skus[:200] + skus[:5]))["count"], 0)

    def test_no_encontrados_no_depende_de_la_pagina(self):
        # #1724: con ``limit=1`` el SKU del otro producto existe aunque no venga en la página.
        skus = "B00066M/R2XC,A00007M/R2XC,NO-EXISTE"
        for params in ({"limit": 1}, {"limit": 1, "offset": 1}, {"offset": 5}):
            with self.subTest(**params):
                data = self._get(skus=skus, **params)
                self.assertEqual(data["count"], 2)
                self.assertEqual(data["no_encontrados"], ["NO-EXISTE"])

    def test_codigo_del_producto_es_la_clave_de_proscai(self):
        """#1689: el ``codigo`` del catálogo de resurtido y el ``sku`` de un producto en
        ``disponibilidad/`` son ``Producto.clave_material``: ``cod_proscai`` aunque
        ``codigo`` sea distinto y, si sólo trae espacios, ``codigo``."""
        Producto.objects.filter(pk=self.camisola.pk).update(codigo="60001")
        Producto.objects.filter(pk=self.pantalon.pk).update(codigo="60002", cod_proscai="   ")
        esperado = {self.camisola.pk: "B00066", self.pantalon.pk: "60002"}

        data = self._get(skus="B00066M/R2XC,A00007M/R2XC")
        self.assertEqual({r["producto"]: r["codigo"] for r in data["results"]}, esperado)

        sucursal = Sucursal.objects.create(empresa=self.empresa, codigo="R1689", nombre="R1689")
        client = APIClient()
        client.force_authenticate(self.usuario)
        resp = client.post(
            "/api/v1/produccion/pre-ordenes/disponibilidad/",
            {"sucursal": sucursal.pk, "variantes": [], "productos": list(esperado)}, format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual({f["producto"]: f["sku"] for f in resp.json()}, esperado)


class CatalogoResurtidoTipoLineaTests(TestCase):
    """``GET pre-ordenes/catalogo-resurtido/?tipo_linea=`` (#1727): solo los productos con
    alguna línea de ese tipo, antes de contar y paginar, con la regla de ``tipo_linea``.
    Antes ``count`` contaba también los productos sin variantes fabricables, que el
    buscador del resurtido (EC-1035) descarta en el cliente."""

    URL = CatalogoResurtidoSkusTests.URL

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="res1727", razon_social="Resurtido 1727 SA")
        cls.usuario = Usuario.objects.create(
            username="res1727@example.com", email="res1727@example.com", empresa=cls.empresa,
            is_admin_empresa=True,
        )
        ajena = Empresa.objects.create(codigo="res1727b", razon_social="Otra 1727 SA")
        unidad = UnidadMedida.objects.create(clave="PZA", nombre="Pieza")
        pt = _tipo_producto()
        mp = TipoProducto.objects.get_or_create(codigo="MP", defaults={"nombre": "Materia prima"})[0]
        color = Color.objects.create(nombre="Marino 1727", codigo="471", codigo_hex="#000080")
        talla = Talla.objects.create(nombre="CH")
        # Materia prima sin variantes: se pide el producto (línea de compra).
        cls.tela = Producto.objects.create(tipo=mp, empresa=cls.empresa, nombre="Tela 1727")

        def producto(nombre, *skus, **extra):
            p = Producto.objects.create(tipo=pt, empresa=cls.empresa, nombre=nombre, **extra)
            return p, [
                ProductoVariante.objects.create(
                    producto=p, empresa=cls.empresa, color=color, talla=talla, sku=sku, precio_base=1)
                for sku in skus
            ]

        def bom(variante, empresa=None, activo=True, material=True):
            b = ListaMaterialBom.objects.create(
                empresa=empresa or cls.empresa, producto_variante=variante, activo=activo)
            if material:
                BomDetalle.objects.create(bom=b, componente=cls.tela, cantidad=1, unidad=unidad)

        cls.fabricable, (con_bom, _sin_bom) = producto("Camisola fabricable", "FAB-1", "FAB-2")
        bom(con_bom)
        # Ninguno hace fabricable al producto: BOM sin materiales, inactivo o de otra empresa.
        cls.sin_bom_valido, (sin_material, inactivo, de_otra) = producto(
            "Camisola sin BOM válido", "NOF-1", "NOF-2", "NOF-3")
        bom(sin_material, material=False)
        bom(inactivo, activo=False)
        bom(de_otra, empresa=ajena)
        cls.de_compra, _ = producto("Playera de compra", "COM-1", es_compras=True)

    def _get(self, **params):
        client = APIClient()
        client.force_authenticate(self.usuario)
        return client.get(self.URL, params)

    def _productos(self, **params):
        resp = self._get(**params)
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        return data["count"], [r["producto"] for r in data["results"]]

    def test_fabricado_cuenta_y_pagina_solo_productos_con_variantes_con_bom(self):
        self.assertEqual(self._productos(tipo_linea="fabricado"), (1, [self.fabricable.pk]))
        self.assertEqual(self._productos(tipo_linea="fabricado", limit=1), (1, [self.fabricable.pk]))
        # Con ``?skus=`` cuentan las variantes listadas: FAB-2 no tiene BOM.
        self.assertEqual(self._productos(tipo_linea="fabricado", skus="FAB-2,NOF-1"), (0, []))
        self.assertEqual(self._productos(tipo_linea="fabricado", skus="FAB-1"), (1, [self.fabricable.pk]))

    def test_las_variantes_de_cada_producto_no_se_filtran(self):
        fila = self._get(tipo_linea="fabricado").json()["results"][0]
        self.assertEqual(
            [(v["sku"], v["tipo_linea"]) for v in fila["variantes"]], [("FAB-1", "fabricado"), ("FAB-2", None)])

    def test_compra_solo_productos_de_compra(self):
        count, productos = self._productos(tipo_linea="compra")
        self.assertEqual((count, set(productos)), (2, {self.tela.pk, self.de_compra.pk}))

    def test_misma_regla_que_el_tipo_linea_de_la_respuesta(self):
        todos = self._get().json()
        self.assertEqual(todos["count"], 4)  # sin el parámetro, igual que antes
        fabricados = {
            r["producto"] for r in todos["results"] if any(v["tipo_linea"] == "fabricado" for v in r["variantes"])}
        de_compra = {r["producto"] for r in todos["results"] if r["tipo_linea"] == "compra"}
        self.assertEqual(set(self._productos(tipo_linea="fabricado")[1]), fabricados)
        self.assertEqual(set(self._productos(tipo_linea="compra")[1]), de_compra)

    def test_valor_inexistente_es_400(self):
        for valor in ("fabricados", "FABRICADO", "fabricado,compra"):
            with self.subTest(valor):
                resp = self._get(tipo_linea=valor)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(
                    resp.json(), {"tipo_linea": ["Tipo de línea inexistente. Válidos: fabricado, compra."]})

    def test_no_agrega_consultas(self):
        client = APIClient()
        client.force_authenticate(self.usuario)
        with CaptureQueriesContext(connection) as sin_filtro:
            client.get(self.URL)
        for valor in ("fabricado", "compra"):
            with self.subTest(valor), CaptureQueriesContext(connection) as con_filtro:
                client.get(self.URL, {"tipo_linea": valor})
            self.assertEqual(len(con_filtro.captured_queries), len(sin_filtro.captured_queries))


class CatalogoResurtidoBusquedaTests(TestCase):
    """``GET pre-ordenes/catalogo-resurtido/?q=`` (EC-1130): además de nombre, código,
    clave Proscai y SKU, busca la descripción del producto, la clave Proscai de sus
    variantes activas y el SKU de producción de una muestra dada de alta en catálogo.
    Un renglón por producto y solo la empresa del usuario."""

    URL = CatalogoResurtidoSkusTests.URL

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="res1130", razon_social="Resurtido 1130 SA")
        cls.usuario = Usuario.objects.create(
            username="res1130@example.com", email="res1130@example.com", empresa=cls.empresa,
            is_admin_empresa=True,
        )
        cls.ajena = Empresa.objects.create(codigo="res1130b", razon_social="Otra 1130 SA")
        color = Color.objects.create(nombre="Marino 1130", codigo="472", codigo_hex="#000080")
        tallas = [Talla.objects.create(nombre=n) for n in ("CH-1130", "M-1130")]

        def producto(empresa, nombre, skus, codpro_var=("", ""), **extra):
            p = Producto.objects.create(tipo=_tipo_producto(), empresa=empresa, nombre=nombre, **extra)
            variantes = [
                ProductoVariante.objects.create(
                    producto=p, empresa=empresa, color=color, talla=talla, sku=sku, cod_proscai=cod, precio_base=1)
                for sku, talla, cod in zip(skus, tallas, codpro_var)
            ]
            return p, variantes

        cls.con_descripcion, _ = producto(cls.empresa, "Camisola A", ["A-CH"], descripcion="Manga larga ignífuga")
        # Las dos variantes casan con ``q``: el producto sale una sola vez.
        cls.con_codpro, _ = producto(cls.empresa, "Camisola B", ["B-CH", "B-M"], codpro_var=("PRXZ01", "PRXZ02"))
        cls.muestra, (pv, _) = producto(cls.empresa, "Muestra C", ["C-CH", "C-M"])
        VarianteProductoProduccion.objects.create(
            empresa=cls.empresa, producto_base=cls.muestra, color=color, talla=tallas[0],
            sku="MP777-472-CH", aplica_catalogo=True,
        )
        # Sin alta en catálogo o dada de baja: su SKU de producción no se busca.
        VarianteProductoProduccion.objects.create(empresa=cls.empresa, sku="MP888-472-CH", aplica_catalogo=False)
        VarianteProductoProduccion.objects.create(
            empresa=cls.empresa, producto_base=cls.con_descripcion, sku="MP999-472-CH",
            aplica_catalogo=True, activo=False,
        )
        # Variante inactiva: su clave Proscai no cuenta.
        cls.var_inactiva, (inactiva,) = producto(cls.empresa, "Camisola D", ["D-CH"], codpro_var=("PRXQ09",))
        ProductoVariante.objects.filter(pk=inactiva.pk).update(activo=False)
        # Otra empresa con los mismos datos: nunca aparece.
        cls.ajeno, _ = producto(
            cls.ajena, "Camisola Ajena", ["Z-CH"], codpro_var=("PRXZ03",), descripcion="Manga larga ignífuga")
        VarianteProductoProduccion.objects.create(
            empresa=cls.ajena, producto_base=cls.ajeno, color=color, talla=tallas[0],
            sku="MP777-472-M", aplica_catalogo=True,
        )

    def _buscar(self, q, user=None):
        client = APIClient()
        client.force_authenticate(user or self.usuario)
        resp = client.get(self.URL, {"q": q})
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        productos = [r["producto"] for r in data["results"]]
        self.assertEqual(data["count"], len(productos))
        self.assertEqual(len(productos), len(set(productos)), "producto duplicado")
        return productos

    def test_descripcion_del_producto(self):
        self.assertEqual(self._buscar("ignífuga"), [self.con_descripcion.pk])

    def test_clave_proscai_de_la_variante_sin_duplicados(self):
        self.assertEqual(self._buscar("prxz0"), [self.con_codpro.pk])
        self.assertEqual(self._buscar("PRXZ02"), [self.con_codpro.pk])
        self.assertEqual(self._buscar("PRXQ09"), [])

    def test_sku_de_produccion_de_muestra_con_catalogo(self):
        self.assertEqual(self._buscar("mp777"), [self.muestra.pk])
        self.assertEqual(self._buscar("MP888"), [])  # sin alta en catálogo
        self.assertEqual(self._buscar("MP999"), [])  # dado de baja

    def test_los_campos_de_siempre_siguen(self):
        self.assertEqual(self._buscar("Camisola B"), [self.con_codpro.pk])
        self.assertEqual(self._buscar("C-M"), [self.muestra.pk])

    def test_aislamiento_por_empresa(self):
        self.assertNotIn(self.ajeno.pk, self._buscar("ignífuga") + self._buscar("PRXZ03") + self._buscar("MP777"))
        ajeno = Usuario.objects.create(
            username="res1130b@example.com", email="res1130b@example.com", empresa=self.ajena, is_admin_empresa=True)
        self.assertEqual(self._buscar("MP777", user=ajeno), [self.ajeno.pk])

    def test_menos_de_3_caracteres_solo_campos_del_producto(self):
        """Con 1 o 2 caracteres no se buscan variantes ni SKU de producción (sin
        trigramas recorrerían todo el catálogo); con 3 o más, sí."""
        # "XZ" está en la clave Proscai de las variantes de "Camisola B"; "C-" en el SKU de "Muestra C".
        self.assertEqual(self._buscar("XZ"), [])
        self.assertEqual(self._buscar("C-"), [])
        self.assertEqual(self._buscar("MP"), [])
        self.assertEqual(self._buscar("XZ0"), [self.con_codpro.pk])
        self.assertEqual(self._buscar("MP7"), [self.muestra.pk])
        # Los campos del producto sí con 2 caracteres.
        self.assertEqual(set(self._buscar(" A ")), {self.con_descripcion.pk, self.con_codpro.pk, self.muestra.pk,
                                                    self.var_inactiva.pk})

    def test_buscar_no_agrega_consultas(self):
        client = APIClient()
        client.force_authenticate(self.usuario)
        with CaptureQueriesContext(connection) as sin_q:
            client.get(self.URL)
        with CaptureQueriesContext(connection) as con_q:
            client.get(self.URL, {"q": "Camisola"})
        self.assertEqual(len(con_q.captured_queries), len(sin_q.captured_queries))


class ResurtidoMuestraConCatalogoTests(TestCase):
    """EC-1130: una muestra dada de alta en catálogo (su BOM trae ``variante_produccion``
    y ``producto_variante``) se puede resurtir: ``boms_que_fabrican`` la cuenta como
    fabricada y ``requeridos`` trae sus materiales. Una muestra sin catálogo no tiene
    variante de catálogo y queda fuera."""

    URL = CatalogoResurtidoSkusTests.URL

    @classmethod
    def setUpTestData(cls):
        from produccion.models import PreOrdenProduccion, PreOrdenProduccionDetalle
        cls.empresa = Empresa.objects.create(codigo="mue1130", razon_social="Muestras 1130 SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="M1130", nombre="Matriz 1130")
        cls.usuario = Usuario.objects.create(
            username="mue1130@example.com", email="mue1130@example.com", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.ajena = Empresa.objects.create(codigo="mue1130b", razon_social="Otra muestras 1130 SA")
        unidad = UnidadMedida.objects.create(clave="MTR", nombre="Metro")
        pt = _tipo_producto()  # antes que MP: PT fija pk=3
        mp = TipoProducto.objects.get_or_create(codigo="MP", defaults={"nombre": "Materia prima"})[0]
        cls.tela = Producto.objects.create(tipo=mp, empresa=cls.empresa, nombre="Tela 1130")
        color = Color.objects.create(nombre="Marino M1130", codigo="473", codigo_hex="#000080")
        talla = Talla.objects.create(nombre="CH-M1130")

        def muestra(sku, pv=None, cantidad="2"):
            vpp = VarianteProductoProduccion.objects.create(
                empresa=cls.empresa, color=color, talla=talla, sku=sku, aplica_catalogo=pv is not None,
                producto_base=pv.producto if pv else None,
            )
            bom = ListaMaterialBom.objects.create(empresa=cls.empresa, variante_produccion=vpp, producto_variante=pv)
            BomDetalle.objects.create(
                bom=bom, variante_produccion=vpp, componente=cls.tela, cantidad=Decimal(cantidad), unidad=unidad)
            return vpp

        cls.producto = Producto.objects.create(tipo=pt, empresa=cls.empresa, nombre="Muestra con catálogo")
        cls.pv = ProductoVariante.objects.create(
            producto=cls.producto, empresa=cls.empresa, color=color, talla=talla, sku="MCC-473-CH", precio_base=1)
        # Así queda tras ``_alta_variante_catalogo``: el BOM de la muestra con las dos FK.
        cls.con_catalogo = muestra("MP1130-473-CH", pv=cls.pv)
        cls.sin_catalogo = muestra("MP1131-473-CH", cantidad="5")

        def pre_orden(origen, **detalle):
            pre = PreOrdenProduccion.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, origen=origen)
            PreOrdenProduccionDetalle.objects.create(pre_orden=pre, tipo_linea="fabricado", **detalle)
            return pre

        cls.resurtido = pre_orden("resurtido", producto_variante=cls.pv, cantidad=Decimal("3"))
        cls.de_pedido = pre_orden("pedido", variante_produccion=cls.con_catalogo, cantidad=Decimal("1"))
        cls.de_pedido_sin_catalogo = pre_orden("pedido", variante_produccion=cls.sin_catalogo, cantidad=Decimal("1"))

    def test_boms_que_fabrican_cuenta_la_muestra_con_catalogo(self):
        from produccion.services.pre_orden_service import boms_que_fabrican, clasificar_variantes
        self.assertEqual(
            set(boms_que_fabrican(self.empresa.pk).values_list("producto_variante_id", flat=True)), {self.pv.pk})
        self.assertFalse(boms_que_fabrican(self.empresa.pk).filter(variante_produccion=self.sin_catalogo).exists())
        self.assertFalse(boms_que_fabrican(self.ajena.pk).exists())
        pv = ProductoVariante.objects.select_related("producto__tipo").get(pk=self.pv.pk)
        self.assertEqual(clasificar_variantes(self.empresa.pk, [pv]), {self.pv.pk: "fabricado"})

    @property
    def TELA(self):
        # Llave del material en ``requeridos``: (producto, color del BOM); sin color, ``None``.
        return (self.tela.pk, None)

    def test_requeridos_trae_los_materiales_de_la_muestra_en_ambos_renglones(self):
        from produccion.services.pre_orden_service import requeridos
        req = requeridos([self.resurtido.pk, self.de_pedido.pk, self.de_pedido_sin_catalogo.pk], self.empresa.pk)
        self.assertEqual(req[self.resurtido.pk][self.TELA]["requerido"], Decimal("6"))   # 3 pzs x 2 m
        self.assertEqual(req[self.de_pedido.pk][self.TELA]["requerido"], Decimal("2"))   # mismo BOM, renglón de muestra
        self.assertEqual(req[self.de_pedido_sin_catalogo.pk][self.TELA]["requerido"], Decimal("5"))
        # Por separado, lo mismo: un renglón no depende de que el otro venga en la llamada.
        self.assertEqual(requeridos([self.resurtido.pk], self.empresa.pk)[self.resurtido.pk][self.TELA]["requerido"],
                         Decimal("6"))
        self.assertEqual(requeridos([self.resurtido.pk], self.ajena.pk), {self.resurtido.pk: {}})

    def test_requeridos_misma_preorden_con_renglon_de_muestra_y_de_catalogo(self):
        """El mismo BOM sirve a un renglón de muestra y a uno de catálogo de la misma
        pre-orden: cada renglón suma solo sus piezas por los materiales de ese BOM,
        una vez, sin duplicar el total."""
        from produccion.models import PreOrdenProduccion, PreOrdenProduccionDetalle
        from produccion.services.pre_orden_service import requeridos
        pre = PreOrdenProduccion.objects.create(empresa=self.empresa, sucursal=self.sucursal, origen="pedido")
        PreOrdenProduccionDetalle.objects.create(
            pre_orden=pre, tipo_linea="fabricado", variante_produccion=self.con_catalogo, cantidad=Decimal("1"))
        PreOrdenProduccionDetalle.objects.create(
            pre_orden=pre, tipo_linea="fabricado", producto_variante=self.pv, cantidad=Decimal("3"))
        req = requeridos([pre.pk], self.empresa.pk)[pre.pk]
        self.assertEqual(list(req), [self.TELA])
        self.assertEqual(req[self.TELA]["requerido"], Decimal("8"))  # (1 + 3) pzs x 2 m
        # Con las otras pre-órdenes en la misma llamada, el total de esta no cambia.
        juntas = requeridos([pre.pk, self.resurtido.pk, self.de_pedido.pk], self.empresa.pk)
        self.assertEqual(juntas[pre.pk][self.TELA]["requerido"], Decimal("8"))

    def test_catalogo_resurtido_la_ofrece_como_fabricada(self):
        client = APIClient()
        client.force_authenticate(self.usuario)
        data = client.get(self.URL, {"tipo_linea": "fabricado"}).json()
        self.assertEqual([r["producto"] for r in data["results"]], [self.producto.pk])
        self.assertEqual([(v["sku"], v["tipo_linea"]) for v in data["results"][0]["variantes"]],
                         [("MCC-473-CH", "fabricado")])
        # La muestra sin catálogo no es un producto: no se encuentra ni por su SKU de producción.
        self.assertEqual(client.get(self.URL, {"q": "MP1131"}).json()["count"], 0)

    def test_el_alta_de_resurtido_la_acepta(self):
        client = APIClient()
        client.force_authenticate(self.usuario)
        resp = client.post("/api/v1/produccion/pre-ordenes/", {
            "origen": "resurtido", "sucursal": self.sucursal.pk,
            "fecha_compromiso": (timezone.localdate() + timedelta(days=7)).isoformat(),
            "lineas": [{"sku": "MCC-473-CH", "cantidad": 4}],
        }, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        from produccion.models import PreOrdenProduccionDetalle
        detalle = PreOrdenProduccionDetalle.objects.exclude(pre_orden=self.resurtido).get(producto_variante=self.pv)
        self.assertEqual(detalle.tipo_linea, "fabricado")


class SalidaMaquilaPermisoBordadoTests(SalidaMaquilaOrigenServicioTests):
    """Almacén de bordados (R/C-PRODUCCION-OB, sin O.P. ni departamento Producción):
    ve, genera y cancela SM de OB y OR, nunca de OP. Al crear desde OB, el
    centro de confección queda como proveedor de la OB; el PATCH de la OB no lo cambia."""

    def _bordados(self, *codigos):
        u = Usuario.objects.create(username=f"bord-{len(codigos)}", email=f"bord-{len(codigos)}@acme-sm.test",
                                   empresa=self.empresa, sucursal_default=self.sucursal)
        u.sucursales.add(self.sucursal)
        _conceder_permisos(u, self.empresa, list(codigos))
        c = APIClient()
        c.force_authenticate(user=u)
        return c

    def _otro_maquilero(self):
        m = self.maquilero
        return m.__class__.objects.create(
            empresa=self.empresa, codigo="MAQ2", nombre="Maquila Dos", es_maquilero=True, moneda=m.moneda,
            sat_regimen_fiscal=m.sat_regimen_fiscal, sat_forma_pago=m.sat_forma_pago,
            sat_metodo_pago=m.sat_metodo_pago,
        )

    def test_bordados_genera_ve_y_cancela_sm_de_ob_y_or(self):
        c = self._bordados("R-PRODUCCION-OB", "C-PRODUCCION-OB")
        ob = c.post(self.URL, {"ob": self.ob.pk, "detalles": [
            {"ob_detalle": self.ob_det.pk, "cantidad": "2", "precio_unitario": "5"}]}, format="json")
        self.assertEqual(ob.status_code, 201, ob.data)
        orr = c.post(self.URL, self._or(), format="json")
        self.assertEqual(orr.status_code, 201, orr.data)
        self.assertEqual(self._post().status_code, 201)  # SM de OP (admin)
        filas = c.get(self.URL).json()
        self.assertEqual(sorted(f["origen"] for f in filas), ["OB", "OR"])
        sm_op = SalidaMaquila.objects.get(op=self.op)
        self.assertEqual(c.get(f"{self.URL}{sm_op.pk}/").status_code, 404)
        resp = c.post(f"{self.URL}{orr.data['id']}/cancelar/", {"motivo": "Prueba de cancelación"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)

    def test_bordados_no_genera_ni_cancela_sm_de_op(self):
        c = self._bordados("R-PRODUCCION-OB", "C-PRODUCCION-OB")
        self.assertEqual(c.post(self.URL, {"op": self.op.pk}, format="json").status_code, 403)

    def test_solo_lectura_ob_no_genera(self):
        c = self._bordados("R-PRODUCCION-OB")
        self.assertEqual(c.post(self.URL, self._or(), format="json").status_code, 403)
        self.assertEqual(c.get(self.URL).status_code, 200)

    def test_solo_op_no_ve_sm_de_servicio(self):
        self.assertEqual(self._alta(self._or()).status_code, 201)
        self.assertEqual(self._post().status_code, 201)
        filas = self._bordados("R-PRODUCCION-OP").get(self.URL).json()
        self.assertEqual([f["origen"] for f in filas], ["OP"])

    def test_sm_de_ob_fija_el_proveedor(self):
        otro = self._otro_maquilero()
        resp = self._bordados("R-PRODUCCION-OB", "C-PRODUCCION-OB").post(self.URL, {
            "ob": self.ob.pk, "centro_confeccion": otro.pk,
            "detalles": [{"ob_detalle": self.ob_det.pk, "cantidad": "1", "precio_unitario": "5"}]}, format="json")
        self.assertEqual(resp.status_code, 201, resp.data)
        self.ob.refresh_from_db()
        self.assertEqual(self.ob.proveedor_id, otro.pk)

    def test_patch_de_ob_no_cambia_el_proveedor(self):
        otro = self._otro_maquilero()
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        url = f"/api/v1/produccion/orden-bordado/{self.ob.pk}/"
        resp = client.patch(url, {"proveedor": otro.pk}, format="json")
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("proveedor", resp.data)
        self.assertEqual(client.patch(url, {"proveedor": self.maquilero.pk}, format="json").status_code, 200)
        self.ob.refresh_from_db()
        self.assertEqual(self.ob.proveedor_id, self.maquilero.pk)

    def test_cancelar_sm_de_ob_regresa_el_proveedor(self):
        OrdenesBordado.objects.filter(pk=self.ob.pk).update(proveedor=None)
        otro = self._otro_maquilero()
        c = self._bordados("R-PRODUCCION-OB", "C-PRODUCCION-OB")

        def alta(maquilero):
            r = c.post(self.URL, {"ob": self.ob.pk, "centro_confeccion": maquilero.pk, "detalles": [
                {"ob_detalle": self.ob_det.pk, "cantidad": "1", "precio_unitario": "5"}]}, format="json")
            self.assertEqual(r.status_code, 201, r.data)
            return r.data["id"]

        def cancelar(pk):
            r = c.post(f"{self.URL}{pk}/cancelar/", {"motivo": "Prueba de cancelación"}, format="json")
            self.assertEqual(r.status_code, 200, r.data)
            self.ob.refresh_from_db()
            return self.ob.proveedor_id

        primera, segunda = alta(self.maquilero), alta(otro)
        self.assertEqual(cancelar(segunda), self.maquilero.pk)  # la más reciente vigente
        self.assertIsNone(cancelar(primera))  # sin SM vigentes: bordado interno


class CantidadRenglonOpTests(SimpleTestCase):
    """``pre-ordenes/{id}/crear-op/``: la pre-orden guarda 4 decimales (``25.0000``) y el
    renglón de la OP admite 2; DRF cuenta los ceros a la derecha y respondía 400
    "no más de 2 decimales" en toda pre-orden de muestra (pre-orden 51)."""

    def test_cuatro_decimales_pasan_al_renglon_de_la_op(self):
        from rest_framework import serializers as drf
        from produccion.api.views import cantidad_renglon_op

        campo = drf.DecimalField(max_digits=18, decimal_places=2)
        self.assertEqual(cantidad_renglon_op(Decimal("25.0000")), "25.00")
        self.assertEqual(campo.run_validation(cantidad_renglon_op(Decimal("25.0000"))), Decimal("25.00"))
        self.assertEqual(cantidad_renglon_op(Decimal("2.3350")), "2.34")
        with self.assertRaises(drf.ValidationError):
            campo.run_validation("25.0000")  # lo que se mandaba antes

    def test_el_400_dice_el_renglon_y_su_sku(self):
        from types import SimpleNamespace
        from produccion.api.views import _errores_con_renglon

        fabricados = [SimpleNamespace(variante_produccion=SimpleNamespace(sku="MUE-1"), producto_variante=None),
                      SimpleNamespace(variante_produccion=None, producto_variante=SimpleNamespace(sku="SKU-2"))]
        err = {"cantidad": ["Asegúrese de que no haya más de 2 decimales."]}
        esperado = [{"renglon": 2, "sku": "SKU-2", "errores": err}]
        # #1626: DRF 3.18 y las validaciones a mano (#1601) dan los renglones por índice.
        detalle = _errores_con_renglon({"orden_produccion_detalle": {1: err}}, fabricados)
        self.assertEqual(detalle["renglones"], esperado)
        self.assertEqual(detalle["orden_produccion_detalle"], {1: err})
        # La lista posicional (forma anterior) también.
        detalle = _errores_con_renglon({"orden_produccion_detalle": [{}, err]}, fabricados)
        self.assertEqual(detalle["renglones"], esperado)
        self.assertEqual(_errores_con_renglon({"pedido": ["x"]}, fabricados), {"pedido": ["x"]})
        # Un error del campo completo no es de ningún renglón.
        bom = {"orden_produccion_detalle": ["No existe un BOM activo para la variante de producción MUE-1."]}
        self.assertEqual(_errores_con_renglon(bom, fabricados), bom)
        sin_lista = {"orden_produccion_detalle": {"non_field_errors": ["Se esperaba una lista."]}}
        self.assertEqual(_errores_con_renglon(sin_lista, fabricados), sin_lista)

    def test_el_400_real_de_drf_trae_renglones(self):
        """#1626: el error del anidado ``many=True`` tal como lo arma DRF 3.18."""
        from types import SimpleNamespace
        from rest_framework import serializers as drf
        from produccion.api.views import _errores_con_renglon

        class Renglon(drf.Serializer):
            cantidad = drf.DecimalField(max_digits=18, decimal_places=2)

        class Op(drf.Serializer):
            orden_produccion_detalle = Renglon(many=True)

        s = Op(data={"orden_produccion_detalle": [{"cantidad": "1.00"}, {"cantidad": "1.0000"}]})
        self.assertFalse(s.is_valid())
        fabricados = [SimpleNamespace(variante_produccion=SimpleNamespace(sku="MUE-1"), producto_variante=None),
                      SimpleNamespace(variante_produccion=None, producto_variante=SimpleNamespace(sku="SKU-2"))]
        detalle = _errores_con_renglon(drf.ValidationError(s.errors).detail, fabricados)
        self.assertEqual([(r["renglon"], r["sku"]) for r in detalle["renglones"]], [(2, "SKU-2")])
        self.assertIn("cantidad", detalle["renglones"][0]["errores"])


class VelocidadSinPerderInformacionProduccionEC1025Tests(_OpRealEC880Base):
    """EC-1025: los endpoints de producción responden lo mismo con menos trabajo.
    Fija la paginación opcional de los listados, el resumen de pre-órdenes en una
    consulta, la cobertura del listado de OB/OR desde sus renglones precargados, el
    gate de programación del onboarding en SQL y el alcance por sucursal de avances e
    incidencias sin viaje aparte."""

    BASE = "/api/v1/produccion/"
    PAGINABLES = (
        "orden-bordado/", "orden-reflejante/", "orden-corte-manga/", "pedidos-especiales/", "pre-ordenes/",
        "salidas-maquila/",
    )
    CODIGOS = ("R-PRODUCCION", "R-PRODUCCION-OP", "R-PRODUCCION-OB", "R-PRODUCCION-OR", "R-PRODUCCION-CM")

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from terceros.models import Proveedor

        cls.operador = Usuario.objects.create(
            username="ec1025-operador@acme.test", email="ec1025-operador@acme.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal,
        )
        _conceder_permisos(cls.operador, cls.empresa, cls.CODIGOS)
        cls.norte = Sucursal.objects.create(empresa=cls.empresa, codigo="E88N", nombre="Norte")
        cls.proveedor = Proveedor.objects.create(
            empresa=cls.empresa, nombre="Maquila 1025", moneda=cls.moneda,
            sat_regimen_fiscal=SatRegimenFiscal.objects.create(codigo="601", descripcion="General"),
            sat_forma_pago=SatFormaPago.objects.create(codigo="03", descripcion="Transferencia"),
            sat_metodo_pago=SatMetodoPago.objects.create(codigo="PUE", descripcion="PUE"),
            codigo=Proveedor.siguiente_codigo(cls.empresa), razon_social="Maquila 1025 SA", rfc="XAXX010101000",
            es_maquilero=True,
        )

    def _cliente(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def _get_con_sql(self, client, url):
        """``(respuesta, [sql])`` del GET, después de una petición de calentamiento."""
        client.get(self.BASE + url)
        with CaptureQueriesContext(connection) as ctx:
            resp = client.get(self.BASE + url)
        self.assertEqual(resp.status_code, 200, (url, resp.content[:300]))
        return resp, [q["sql"] for q in ctx.captured_queries]

    def _pedido_con_tallas(self, **extra):
        """Pedido con una línea de catálogo (M=13, G=7) que lleva bordado, reflejante
        y corte de manga."""
        pedido = self._pedido(**extra)
        detalle = PedidoDetalle.objects.create(pedido=pedido, producto=self.var_m.producto,
                                               precio_unitario=Decimal("100"))
        lleva = {"lleva_bordado": True, "lleva_reflejante": True, "lleva_corte_manga": True}
        for talla, cantidad in ((self.talla_m, 13), (self.talla_g, 7)):
            PedidoDetalleTalla.objects.create(pedido_detalle=detalle, talla=talla, cantidad=cantidad, **lleva)
        return pedido, detalle

    def _especial(self):
        """Pedido especial: confirmado, clasificado y con una línea de muestra."""
        pedido = self._pedido(clasificacion="B", fecha_confirmacion=timezone.now())
        muestra = PedidoDetalle.objects.create(pedido=pedido, producto_nombre_externo="Muestra 1025",
                                               precio_unitario=Decimal("50"))
        PedidoDetalleTalla.objects.create(pedido_detalle=muestra, talla=self.talla_m, cantidad=2)
        return pedido

    def _pre_orden(self, estatus, *, faltantes=0, compromiso=None, pedido=None):
        from produccion.models import PreOrdenProduccion

        # Una pre-orden abierta por pedido (``uq_pre_orden_abierta_por_pedido``).
        return PreOrdenProduccion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pedido=pedido or self._pedido(), estatus=estatus,
            materiales_faltantes=faltantes, fecha_compromiso=compromiso, usuario_crea=self.usuario,
        )

    def _material_en_oc(self, pre, entrega):
        """Necesidad de la pre-orden ya en una OC que llega ``entrega``."""
        from compras.models import NecesidadCompra, OrdenCompra

        oc = OrdenCompra.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, proveedor=self.proveedor, moneda=self.moneda,
            usuario=self.usuario, fecha_oc=date.today(), fecha_entrega_estimada=entrega,
        )
        NecesidadCompra.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, producto=self.tela, cantidad=Decimal("5"), pre_orden=pre,
            pedido=pre.pedido, estatus=NecesidadCompra.Estatus.EN_OC, orden_compra=oc,
        )

    def _salida_maquila(self, folio):
        salida = SalidaMaquila.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, op=self.op_real, centro_confeccion=self.proveedor,
            folio=folio, fecha_envio=date.today(), total_piezas=Decimal("20"), total=Decimal("200"),
            usuario=self.usuario,
        )
        for renglon in OrdenProduccionDetalle.objects.filter(op=self.op_real):
            SalidaMaquilaDetalle.objects.create(
                salida=salida, op_detalle=renglon, descripcion="Confección", cantidad=renglon.cantidad,
                precio_unitario=Decimal("10"), importe=renglon.cantidad * Decimal("10"),
            )
        return salida

    def test_listados_paginan_con_limit_y_sin_el_responden_igual(self):
        from produccion.models import PreOrdenProduccion

        self._especial()
        self._especial()
        pre = self._pre_orden(PreOrdenProduccion.Estatus.PENDIENTE_VALIDAR)
        self._pre_orden(PreOrdenProduccion.Estatus.LISTA)
        self._salida_maquila("SM-1025-1")
        self._salida_maquila("SM-1025-2")
        for url in self.PAGINABLES:
            with self.subTest(url=url):
                completo, sql_completo = self._get_con_sql(self.client, url)
                filas = completo.json()
                self.assertIsInstance(filas, list)
                self.assertGreaterEqual(len(filas), 2)
                pagina, sql_pagina = self._get_con_sql(self.client, f"{url}?limit=1")
                pagina = pagina.json()
                self.assertEqual((pagina["count"], pagina["results"], pagina["previous"]), (len(filas), filas[:1], None))
                self.assertIsNotNone(pagina["next"])
                self.assertLessEqual(len(sql_pagina), len(sql_completo) + 1)  # + el COUNT
                self.assertEqual(self.client.get(f"{self.BASE}{url}?limit=1&offset=1").json()["results"], filas[1:2])
                for malo in ("limit=0", "limit=abc", "limit=1&offset=-1"):
                    self.assertEqual(self.client.get(f"{self.BASE}{url}?{malo}").status_code, 400, malo)
        # Las acciones que no son el listado no paginan.
        for url in ("orden-bordado/onboarding/", f"pre-ordenes/{pre.pk}/historial/"):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(f"{self.BASE}{url}?limit=1").json(), self.client.get(self.BASE + url).json())

    def test_resumen_de_pre_ordenes_en_una_consulta_y_cuadra_con_el_listado(self):
        # Los badges salen de ``resumen-estatus/`` (EC-1047; ``resumen/`` se retiró en
        # #1784): una consulta agrupada, con los conteos y las urgentes del listado.
        from collections import Counter

        from produccion.models import PreOrdenProduccion

        E, hoy = PreOrdenProduccion.Estatus, timezone.localdate()
        # Rojo con la fecha compromiso capturada: el material llega después.
        rojo = self._pre_orden(E.EN_COMPRA, faltantes=2, compromiso=hoy + timedelta(days=2))
        self._material_en_oc(rojo, hoy + timedelta(days=10))
        # Rojo con la fecha compromiso del pedido (clasificación B: 8 días).
        clasificado = self._pedido(clasificacion="B", fecha_confirmacion=timezone.now())
        Pedido.objects.filter(pk=clasificado.pk).update(fecha_clasificacion=hoy - timedelta(days=30))
        rojo_del_pedido = self._pre_orden(E.FALTAN_MATERIALES, faltantes=1, pedido=clasificado)
        self._material_en_oc(rojo_del_pedido, hoy + timedelta(days=1))
        self._pre_orden(E.EN_COMPRA, faltantes=1)  # sin fecha del material: amarillo
        self._pre_orden(E.PENDIENTE_VALIDAR)
        self._pre_orden(E.LISTA)
        self._pre_orden(E.CONVERTIDA)
        self._pre_orden(E.CANCELADA)

        url = self.BASE + "pre-ordenes/resumen-estatus/"
        self.client.get(url)
        with self.assertNumQueries(1):
            resumen = self.client.get(url).json()
        por_estatus = {e["estatus"]: e for e in resumen["por_estatus"]}
        # Las dos rojas y la lista son urgentes (``?urgente=true``); la amarilla no.
        self.assertEqual(resumen["total"], {"pre_ordenes": 7, "urgentes": 3})
        self.assertEqual((por_estatus[E.EN_COMPRA]["pre_ordenes"], por_estatus[E.EN_COMPRA]["urgentes"]), (2, 1))
        self.assertEqual(por_estatus[E.PENDIENTE_VALIDAR]["pre_ordenes"], 1)

        filas = self.client.get(self.BASE + "pre-ordenes/").json()
        urgentes = self.client.get(self.BASE + "pre-ordenes/", {"urgente": "true"}).json()
        self.assertEqual(resumen["total"], {"pre_ordenes": len(filas), "urgentes": len(urgentes)})
        self.assertEqual(
            {estatus: e["pre_ordenes"] for estatus, e in por_estatus.items() if e["pre_ordenes"]},
            dict(Counter(f["estatus"] for f in filas)),
        )
        # ``?origen=`` sigue filtrando el resumen.
        self.assertEqual(self.client.get(url, {"origen": "pedido"}).json(), resumen)
        self.assertEqual(
            self.client.get(url, {"origen": "resurtido"}).json()["total"], {"pre_ordenes": 0, "urgentes": 0},
        )

    def test_cobertura_del_listado_de_ob_y_or_igual_a_la_del_detalle(self):
        # Lo cubierto del listado sale de los renglones precargados (todos, como la
        # suma agrupada que reemplaza); debe dar lo mismo que el detalle.
        pedido, detalle = self._pedido_con_tallas()
        casos = (
            ("orden-bordado/", OrdenesBordado, "folio_bordado", OrdenBordadoDetalle, "ob"),
            ("orden-reflejante/", OrdenesReflejante, "folio_reflejante", OrdenReflejanteDetalle, "orden_r"),
        )
        campos = ("cantidad_cubierta", "cantidad_contratada", "cobertura_completa")
        for url, modelo, folio, modelo_detalle, fk in casos:
            parcial = modelo.objects.create(empresa=self.empresa, sucursal=self.sucursal, pedido=pedido,
                                            **{folio: f"{url[:2]}-1025-P"})
            completa = modelo.objects.create(empresa=self.empresa, sucursal=self.sucursal, pedido=pedido,
                                             **{folio: f"{url[:2]}-1025-C"})
            for orden, cantidades in ((parcial, (5, 4)), (completa, (13, 7))):
                for talla, cantidad in zip((self.talla_m, self.talla_g), cantidades):
                    modelo_detalle.objects.create(**{fk: orden}, pedido_detalle=detalle, producto=self.var_m.producto,
                                                  cantidad=cantidad, talla=talla)
            filas = {f["id"]: f for f in self.client.get(self.BASE + url).json()}
            for orden, esperado in ((parcial, (9, 20, False)), (completa, (20, 20, True))):
                with self.subTest(url=url, orden=getattr(orden, folio)):
                    del_listado = tuple(filas[orden.pk][c] for c in campos)
                    del_detalle = self.client.get(f"{self.BASE}{url}{orden.pk}/").json()
                    self.assertEqual(del_listado, esperado)
                    self.assertEqual(del_listado, tuple(del_detalle[c] for c in campos))

    def test_onboarding_solo_ofrece_lo_programado_a_cada_destino(self):
        # El gate de programación va en SQL (JSONB ``@>``, misma igualdad exacta de
        # ``destino``): lo no programado ya no se trae con sus líneas para descartarse
        # en Python. Debe ofrecer exactamente lo mismo.
        todos, _ = self._pedido_con_tallas()
        _programar(todos)
        solo_bordado, _ = self._pedido_con_tallas()
        _programar(solo_bordado, ("BORDADO",))
        self._pedido_con_tallas()  # sin programar
        en_minusculas, _ = self._pedido_con_tallas()
        en_minusculas.programacion_conf = {"programaciones": [{"destino": "bordado", "cantidad": 20}]}
        en_minusculas.save(update_fields=["programacion_conf"])
        sin_arreglo, _ = self._pedido_con_tallas()
        sin_arreglo.programacion_conf = {"programaciones": {"destino": "BORDADO", "cantidad": 20}}
        sin_arreglo.save(update_fields=["programacion_conf"])
        esperados = {
            "orden-bordado/onboarding/": {todos.pk, solo_bordado.pk},
            "orden-reflejante/onboarding/": {todos.pk},
            "orden-corte-manga/onboarding/": {todos.pk},
        }
        for url, ids in esperados.items():
            with self.subTest(url=url):
                resp, sql = self._get_con_sql(self.client, url)
                pedidos = {p["id"]: p for p in resp.json()["pedidos"]}
                self.assertEqual(set(pedidos), ids)
                self.assertEqual(pedidos[todos.pk]["programado"]["cantidad"], 20.0)
                self.assertTrue(any('"programacion_conf" @>' in q for q in sql))

    def test_avances_e_incidencias_quien_no_es_admin_solo_paga_sus_permisos(self):
        # El alcance por sucursal de la orden padre va como subconsulta: quien no es
        # admin ya no hace un viaje aparte por sus sucursales. Sigue sin ver los de
        # otra sucursal.
        ahora = timezone.now()
        propios, ajenos = {}, {}
        for sucursal, destino in ((self.sucursal, propios), (self.norte, ajenos)):
            comun = {"empresa": self.empresa, "sucursal": sucursal, "pedido": self.pedido_vivo}
            ob = OrdenesBordado.objects.create(folio_bordado=f"OB-1025-{sucursal.codigo}", **comun)
            orr = OrdenesReflejante.objects.create(folio_reflejante=f"OR-1025-{sucursal.codigo}", **comun)
            ocm = OrdenesCorteManga.objects.create(folio_ocm=f"OCM-1025-{sucursal.codigo}", **comun)
            destino["bordado-avances/"] = BordadoAvances.objects.create(ob=ob, cantidad_bordada=3, usuario=self.usuario)
            destino["bordado-incidencias/"] = BordadoIncidencias.objects.create(
                ob=ob, tipo_incidencia=1, descripcion="Hilo roto", fecha=ahora, usuario=self.usuario)
            destino["reflejante-avances/"] = ReflejanteAvances.objects.create(
                orden_r=orr, fecha=ahora, cantidad_aplicada=3, usuario=self.usuario)
            destino["reflejante-incidencias/"] = ReflejanteIncidencias.objects.create(
                orden_r=orr, descripcion="Falta cinta", fecha=ahora, usuario=self.usuario)
            destino["corte-manga-avances/"] = CorteMangaAvances.objects.create(
                ocm=ocm, fecha=ahora, cantidad=3, usuario=self.usuario)
        operador = self._cliente(self.operador)
        for url in propios:
            with self.subTest(url=url):
                admin, sql_admin = self._get_con_sql(self.client, url)
                resp, sql_operador = self._get_con_sql(operador, url)
                self.assertEqual(len(sql_operador), len(sql_admin) + 1)
                self.assertEqual({f["id"] for f in resp.json()}, {propios[url].pk})
                self.assertEqual({f["id"] for f in admin.json()}, {propios[url].pk, ajenos[url].pk})
                self.assertEqual(operador.get(f"{self.BASE}{url}{ajenos[url].pk}/").status_code, 404)
                self.assertEqual(operador.get(f"{self.BASE}{url}{propios[url].pk}/").status_code, 200)

    def test_detalle_de_pedido_especial_sin_los_contadores_del_listado(self):
        # Los contadores de tallas son del listado; el detalle ya no paga sus
        # subconsultas y responde lo mismo.
        pedido = self._especial()
        fila = next(f for f in self.client.get(self.BASE + "pedidos-especiales/").json() if f["id"] == pedido.pk)
        self.assertEqual(fila["tallas_total"], 1)
        resp, sql = self._get_con_sql(self.client, f"pedidos-especiales/{pedido.pk}/")
        self.assertEqual([q for q in sql if '"tallas_total"' in q or '"tallas_con_sku"' in q], [])
        self.assertEqual(resp.json()["id"], pedido.pk)


class IdNoNumericoEnQueryTests(TestCase):
    """#1662: ``?op_id=undefined`` respondía 500 (llegaba crudo al ``filter(pk=...)``).
    Ahora 400 ``{"op_id": [...]}``, igual que ``lista-material/?producto_variante_id=``."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="i1662", razon_social="I1662 SA")
        cls.usuario = Usuario.objects.create(
            username="i1662@acme.test", email="i1662@acme.test", empresa=cls.empresa, is_admin_empresa=True,
        )

    def _get(self, url):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        return client.get(url)

    def test_ids_no_numericos_dan_400_con_la_llave(self):
        casos = {
            "/api/v1/produccion/orden-produccion/onboarding/?op_id=undefined": "op_id",
            "/api/v1/produccion/orden-produccion/onboarding/?op_id=0": "op_id",
            "/api/v1/produccion/lista-material/?producto_variante_id=undefined": "producto_variante_id",
        }
        for url, llave in casos.items():
            with self.subTest(url=url):
                resp = self._get(url)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(list(resp.json()), [llave])
                self.assertIsInstance(resp.json()[llave], list)

    def test_sin_op_id_sigue_igual(self):
        resp = self._get("/api/v1/produccion/orden-produccion/onboarding/")
        self.assertEqual((resp.status_code, resp.json()), (400, {"msg": "No se proporcionó orden de producción"}))


class ResumenYModoServidorOrdenesEC1046Tests(_DetallesOrdenesEC880Base):
    """EC-1046: ``resumen/`` por estatus de OP/OB/OR/OCM; filtros, búsqueda y fila
    ligera (``?ligero=true``) del listado de OB/OR/OCM; y lectura con código y
    alcance por sucursal en pre-órdenes, pedidos especiales y variantes de
    producción."""

    BASE = "/api/v1/produccion/"
    # (ruta, campo de estatus, piezas de una fila del listado)
    TIPOS = {
        "op": ("orden-produccion/", "estatus_op", lambda fila: float(fila["cantidad_total"])),
        "ob": ("orden-bordado/", "estatus_bordado", lambda fila: fila["resumen_avance"]["cantidad_programada"]),
        "or": ("orden-reflejante/", "estatus_reflejante", lambda fila: fila["resumen_avance"]["cantidad_programada"]),
        "ocm": ("orden-corte-manga/", "estatus_corte", lambda fila: fila["resumen_avance"]["cantidad_programada"]),
    }
    CODIGOS_SECCION = {"op": "R-PRODUCCION-OP", "ob": "R-PRODUCCION-OB", "or": "R-PRODUCCION-OR", "ocm": "R-PRODUCCION-CM"}

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.norte = Sucursal.objects.create(empresa=cls.empresa, codigo="E46N", nombre="Norte")
        cls.lector = Usuario.objects.create(
            username="ec1046-lector@acme.test", email="ec1046-lector@acme.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, first_name="Rosa", last_name="Pérez",
        )
        _conceder_permisos(cls.lector, cls.empresa, [*cls.CODIGOS_SECCION.values(), "C-PRODUCCION-OP"])
        cls.sin_codigos = Usuario.objects.create(
            username="ec1046-nada@acme.test", email="ec1046-nada@acme.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal,
        )
        _conceder_permisos(cls.sin_codigos, cls.empresa, ["R-PRODUCCION"])
        cls.solo_ob = Usuario.objects.create(
            username="ec1046-ob@acme.test", email="ec1046-ob@acme.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal,
        )
        _conceder_permisos(cls.solo_ob, cls.empresa, ["R-PRODUCCION-OB"])

        Pedido.objects.filter(pk=cls.pedido_foto.pk).update(folio="P-EC1046-A")
        linea = PedidoDetalle.objects.create(pedido=cls.pedido_foto, producto_nombre_externo="Playera")
        norte = {"empresa": cls.empresa, "sucursal": cls.norte}
        # Renglones: OB "foto" 10 + 5, OR "foto" 7, OCM "foto" 3 + 2; las "vivo" sin renglones.
        ob = cls.ordenes[("ob", "foto")]
        OrdenBordadoDetalle.objects.create(ob=ob, pedido_detalle=linea, cantidad=10, puntadas=1000)
        OrdenBordadoDetalle.objects.create(ob=ob, pedido_detalle=linea, cantidad=5, puntadas=200)
        OrdenReflejanteDetalle.objects.create(orden_r=cls.ordenes[("or", "foto")], pedido_detalle=linea, cantidad=7)
        for cantidad in (3, 2):
            OrdenCorteMangaDetalle.objects.create(ocm=cls.ordenes[("ocm", "foto")], pedido_detalle=linea, cantidad=cantidad)
        OrdenesBordado.objects.filter(pk=ob.pk).update(usuario_asignado=cls.lector, observaciones="Urgente")
        # De la sucursal Norte, terminadas o canceladas.
        cls.ob_norte = OrdenesBordado.objects.create(
            folio_bordado="OB-1046-N", pedido=cls.pedido_vivo, estatus_bordado=8, **norte)
        OrdenBordadoDetalle.objects.create(ob=cls.ob_norte, pedido_detalle=linea, cantidad=4)
        cls.or_norte = OrdenesReflejante.objects.create(
            folio_reflejante="OR-1046-N", pedido=cls.pedido_vivo, estatus_reflejante=5, **norte)
        OrdenReflejanteDetalle.objects.create(orden_r=cls.or_norte, pedido_detalle=linea, cantidad=6)
        cls.ocm_norte = OrdenesCorteManga.objects.create(
            folio_ocm="OCM-1046-N", pedido=cls.pedido_vivo, estatus_corte=7, **norte)
        # Bajas lógicas: nunca cuentan.
        baja = OrdenesBordado.objects.create(folio_bordado="OB-1046-BAJA", pedido=cls.pedido_vivo, activo=False, **norte)
        OrdenBordadoDetalle.objects.create(ob=baja, pedido_detalle=linea, cantidad=100)
        OrdenesReflejante.objects.create(folio_reflejante="OR-1046-BAJA", pedido=cls.pedido_vivo, activo=False, **norte)
        OrdenesCorteManga.objects.create(folio_ocm="OCM-1046-BAJA", pedido=cls.pedido_vivo, activo=False, **norte)
        # OP: 2 renglones activos (4 + 1.5) y uno inactivo que no suma; otra OP en Norte y una baja.
        unidad = UnidadMedida.objects.create(clave="PZ46", nombre="Pieza")
        bom = ListaMaterialBom.objects.create(empresa=cls.empresa)
        for cantidad, activo in ((Decimal("4"), True), (Decimal("1.5"), True), (Decimal("50"), False)):
            OrdenProduccionDetalle.objects.create(op=cls.op, bom=bom, cantidad=cantidad, unidad=unidad, activo=activo)
        cls.op_norte = OrdenProduccion.objects.create(folio_op="OP-1046-N", estatus_op=7, **norte)
        OrdenProduccionDetalle.objects.create(op=cls.op_norte, bom=bom, cantidad=Decimal("8"), unidad=unidad)
        OrdenProduccion.objects.create(folio_op="OP-1046-BAJA", activo=False, **norte)
        # Otra empresa: nunca se cuenta ni se lista.
        otra = Empresa.objects.create(codigo="ec1046b", razon_social="Otra SA")
        otra_suc = Sucursal.objects.create(empresa=otra, codigo="O46", nombre="Otra")
        otro_pedido = Pedido.objects.create(
            empresa=otra, sucursal=otra_suc, cliente=Cliente.objects.create(empresa=otra, nombre="Ajeno"),
            moneda=cls.moneda, persona_pagos="P", correo_facturas="f@otra.test", telefono_pagos="8100000001",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        otra_linea = PedidoDetalle.objects.create(pedido=otro_pedido, producto_nombre_externo="Ajena")
        ajena = OrdenesBordado.objects.create(folio_bordado="OB-1046-AJENA", pedido=otro_pedido, empresa=otra, sucursal=otra_suc)
        OrdenBordadoDetalle.objects.create(ob=ajena, pedido_detalle=otra_linea, cantidad=999)
        OrdenesReflejante.objects.create(folio_reflejante="OR-1046-AJENA", pedido=otro_pedido, empresa=otra, sucursal=otra_suc)
        OrdenesCorteManga.objects.create(folio_ocm="OCM-1046-AJENA", pedido=otro_pedido, empresa=otra, sucursal=otra_suc)
        OrdenProduccion.objects.create(folio_op="OP-1046-AJENA", empresa=otra, sucursal=otra_suc)
        Usuario.objects.filter(pk=cls.usuario.pk).update(first_name="Admin")

    def _c(self, user=None):
        client = APIClient()
        client.force_authenticate(user=user or self.usuario)
        return client

    def _get(self, url, user=None, esperado=200, **params):
        resp = self._c(user).get(self.BASE + url, params)
        self.assertEqual(resp.status_code, esperado, (url, params, resp.content[:300]))
        return resp.json()

    def _resumen_desde_listado(self, tipo, filas):
        _, campo, piezas = self.TIPOS[tipo]
        out = {}
        for fila in filas:
            ordenes, total = out.get(fila[campo], (0, 0.0))
            out[fila[campo]] = (ordenes + 1, total + piezas(fila))
        return out

    def _por_estatus(self, resumen):
        return {e["estatus"]: (e["ordenes"], e["cantidad_programada"]) for e in resumen["por_estatus"] if e["ordenes"]}

    # --- resumen/ ---

    def test_resumen_cuadra_con_el_listado_en_los_cuatro_tipos(self):
        esperado = {
            "op": {1: (1, 5.5), 7: (1, 8.0)},
            "ob": {1: (2, 15.0), 8: (1, 4.0)},
            "or": {1: (2, 7.0), 5: (1, 6.0)},
            "ocm": {1: (2, 5.0), 7: (1, 0.0)},
        }
        for tipo, (url, _campo, _) in self.TIPOS.items():
            with self.subTest(tipo=tipo):
                resumen = self._get(url + "resumen/")
                self.assertEqual(self._por_estatus(resumen), esperado[tipo])
                self.assertEqual(self._por_estatus(resumen), self._resumen_desde_listado(tipo, self._get(url)))
                self.assertEqual({k: resumen["total"][k] for k in ("ordenes", "cantidad_programada")}, {
                    "ordenes": sum(n for n, _ in esperado[tipo].values()),
                    "cantidad_programada": sum(p for _, p in esperado[tipo].values()),
                })

    def test_resumen_trae_todos_los_estatus_del_modelo_con_etiqueta_y_tipos_uniformes(self):
        for tipo, (url, _, _) in self.TIPOS.items():
            with self.subTest(tipo=tipo):
                resumen = self._get(url + "resumen/")
                modelo = {"op": OrdenProduccion, "ob": OrdenesBordado, "or": OrdenesReflejante, "ocm": OrdenesCorteManga}[tipo]
                choices = modelo._meta.get_field(self.TIPOS[tipo][1]).choices
                self.assertEqual([(e["estatus"], e["estatus_display"]) for e in resumen["por_estatus"]], list(choices))
                for fila in [resumen["total"], *resumen["por_estatus"]]:
                    self.assertIsInstance(fila["ordenes"], int)
                    self.assertIsInstance(fila["cantidad_programada"], float)
        ob = self._get("orden-bordado/resumen/")["por_estatus"]
        self.assertEqual(ob[-1], {"estatus": 8, "estatus_display": "Cancelado", "ordenes": 1, "cantidad_programada": 4.0,
                                  "partidas": 1, "pedidos": 1})

    def test_resumen_respeta_la_sucursal_del_usuario_no_admin(self):
        for tipo, (url, _, _) in self.TIPOS.items():
            with self.subTest(tipo=tipo):
                resumen = self._get(url + "resumen/", self.lector)
                # Solo lo de su sucursal (Matriz): la OP de Norte y las de Norte no.
                self.assertEqual(resumen["total"]["ordenes"], 1 if tipo == "op" else 2)
                self.assertEqual(self._por_estatus(resumen), self._resumen_desde_listado(tipo, self._get(url, self.lector)))

    def test_resumen_exige_el_codigo_de_su_seccion(self):
        for tipo, (url, _, _) in self.TIPOS.items():
            with self.subTest(tipo=tipo):
                self._get(url + "resumen/", self.sin_codigos, esperado=403)
                self._get(url + "resumen/", self.solo_ob, esperado=200 if tipo == "ob" else 403)

    def test_resumen_aplica_los_filtros_del_listado_salvo_el_estatus(self):
        resumen = self._get("orden-bordado/resumen/", sucursal=self.norte.pk)
        self.assertEqual(self._por_estatus(resumen), {8: (1, 4.0)})
        resumen = self._get("orden-produccion/resumen/", sucursal=self.norte.pk)
        self.assertEqual(self._por_estatus(resumen), {7: (1, 8.0)})
        resumen = self._get("orden-bordado/resumen/", search="urgente")
        self.assertEqual(self._por_estatus(resumen), {1: (1, 15.0)})
        for url, campo in (("orden-produccion/", "estatus_op"), ("orden-bordado/", "estatus_bordado"),
                           ("orden-reflejante/", "estatus_reflejante"), ("orden-corte-manga/", "estatus_corte")):
            with self.subTest(url=url):
                error = self._get(url + "resumen/", esperado=400, **{campo: 1})
                self.assertIn(campo, error["parametros"][0])
                self._get(url + "resumen/", esperado=400, desconocido=1)

    def test_resumen_en_consultas_fijas(self):
        # OP: la agrupada. OB/OR/OCM: la agrupada y la de pedidos distintos del total.
        for url, consultas in (("orden-bordado/", 2), ("orden-reflejante/", 2), ("orden-corte-manga/", 2),
                               ("orden-produccion/", 1)):
            with self.subTest(url=url), CaptureQueriesContext(connection) as ctx:
                self._get(url + "resumen/", search="OB", sucursal=self.sucursal.pk) if url != "orden-produccion/" \
                    else self._get(url + "resumen/", sucursal=self.sucursal.pk)
            self.assertEqual(len(ctx), consultas, [q["sql"] for q in ctx.captured_queries])

    # --- filtros y búsqueda de OB/OR/OCM ---

    def _folios(self, url, user=None, **params):
        campo = {"orden-bordado/": "folio_bordado", "orden-reflejante/": "folio_reflejante",
                 "orden-corte-manga/": "folio_ocm"}[url]
        return sorted(f[campo] for f in self._get(url, user, **params))

    def test_filtro_de_estatus_uno_o_varios_e_invalidos(self):
        self.assertEqual(self._folios("orden-bordado/", estatus_bordado="7,8"), ["OB-1046-N"])
        self.assertEqual(self._folios("orden-reflejante/", estatus_reflejante="5"), ["OR-1046-N"])
        self.assertEqual(self._folios("orden-corte-manga/", estatus_corte="1"), ["OCM-880-foto", "OCM-880-vivo"])
        # Mismo lector que compras (``estatus_param``): las partes vacías se ignoran.
        self.assertEqual(self._folios("orden-bordado/", estatus_bordado="8,"), ["OB-1046-N"])
        for valor in ("9", "x", ","):
            with self.subTest(valor=valor):
                self.assertIn("estatus_bordado", self._get("orden-bordado/", esperado=400, estatus_bordado=valor))

    def test_filtros_de_sucursal_pedido_operador_fechas_y_observaciones(self):
        self.assertEqual(self._folios("orden-corte-manga/", sucursal=self.norte.pk), ["OCM-1046-N"])
        self.assertEqual(self._folios("orden-reflejante/", pedido=self.pedido_foto.pk), ["OR-880-foto"])
        self.assertEqual(self._folios("orden-bordado/", usuario_asignado=self.lector.pk), ["OB-880-foto"])
        self.assertEqual(self._folios("orden-bordado/", con_observaciones="true"), ["OB-880-foto"])
        self.assertEqual(self._folios("orden-bordado/", con_observaciones="false"), ["OB-1046-N", "OB-880-vivo"])
        hace_un_mes = timezone.now() - timedelta(days=30)
        OrdenesReflejante.objects.filter(pk=self.or_norte.pk).update(fecha_inicio=hace_un_mes)
        hoy = timezone.localdate()
        self.assertEqual(self._folios("orden-reflejante/", fecha_inicio_hasta=(hoy - timedelta(days=1)).isoformat()), ["OR-1046-N"])
        self.assertEqual(self._folios("orden-reflejante/", fecha_inicio_desde=hoy.isoformat()), ["OR-880-foto", "OR-880-vivo"])
        for params in ({"sucursal": "x"}, {"pedido": "-1"}, {"usuario_asignado": "1.5"}, {"fecha_inicio_desde": "ayer"},
                       {"fecha_inicio_desde": "2026-02-02", "fecha_inicio_hasta": "2026-01-01"}, {"con_observaciones": "quizá"}):
            with self.subTest(params=params):
                self.assertIn(next(iter(params)), self._get("orden-corte-manga/", esperado=400, **params))

    def test_busqueda_por_folio_pedido_operador_sucursal_y_proveedor(self):
        self.assertEqual(self._folios("orden-reflejante/", search="or-880-V"), ["OR-880-vivo"])
        self.assertEqual(self._folios("orden-corte-manga/", search="p-ec1046-a"), ["OCM-880-foto"])
        self.assertEqual(self._folios("orden-bordado/", search="rosa pér"), ["OB-880-foto"])
        self.assertEqual(self._folios("orden-corte-manga/", search="nort"), ["OCM-1046-N"])
        self.assertEqual(self._folios("orden-bordado/", search="ajena"), [])
        self.assertIn("search", self._get("orden-bordado/", esperado=400, search="a\x00"))

    def test_filtros_no_abren_otra_empresa_ni_las_bajas_ni_otra_sucursal(self):
        self.assertEqual(self._folios("orden-bordado/", search="OB-1046"), ["OB-1046-N"])
        self.assertEqual(self._folios("orden-bordado/", self.lector, sucursal=self.norte.pk), [])

    # --- fila ligera ---

    def test_fila_ligera_sin_detalles_con_los_mismos_valores(self):
        for url in ("orden-bordado/", "orden-reflejante/", "orden-corte-manga/"):
            with self.subTest(url=url):
                normales = self._get(url)
                ligeras = self._get(url, ligero="true")
                self.assertEqual(len(normales), len(ligeras))
                for normal, ligera in zip(normales, ligeras):
                    self.assertNotIn("detalles", ligera)
                    self.assertNotIn("num_partidas", normal)
                    self.assertEqual(ligera.pop("num_partidas"), len(normal.pop("detalles")))
                    self.assertEqual(ligera, normal)

    def test_listado_por_omision_no_cambia(self):
        for url in ("orden-bordado/", "orden-reflejante/", "orden-corte-manga/"):
            with self.subTest(url=url):
                normal = self._get(url)
                self.assertEqual(self._get(url, ligero="false"), normal)
                self.assertTrue(all("detalles" in f and "num_partidas" not in f for f in normal))
        self.assertEqual(self._get("orden-bordado/", ligero="x", esperado=400), {"ligero": ["Debe ser true o false."]})

    def test_fila_ligera_paginada_en_consultas_constantes(self):
        for url in ("orden-bordado/", "orden-reflejante/", "orden-corte-manga/"):
            with self.subTest(url=url):
                pagina = self._get(url, ligero="true", limit=2)
                self.assertEqual((pagina["count"], len(pagina["results"])), (3, 2))
                with CaptureQueriesContext(connection) as uno:
                    self._get(url, ligero="true", limit=1)
                with CaptureQueriesContext(connection) as tres:
                    self._get(url, ligero="true", limit=3)
                self.assertEqual(len(uno), len(tres))

    # --- pre-órdenes, pedidos especiales y variantes de producción ---

    def test_lecturas_de_pre_ordenes_especiales_y_variantes_exigen_crear_op(self):
        for url in ("pre-ordenes/", "pre-ordenes/resumen-estatus/", "pre-ordenes/catalogo-resurtido/",
                    "pedidos-especiales/", "variantes-produccion/"):
            with self.subTest(url=url):
                self._get(url, self.sin_codigos, esperado=403)
                self._get(url, self.lector, esperado=200)
                self._get(url, esperado=200)  # admin de empresa

    def test_resumen_de_pre_ordenes_retirado(self):
        """#1784: los badges salen de ``resumen-estatus/`` desde EC-1047. ``resumen/`` cae
        en el detalle con un id que no existe: 404 con C-PRODUCCION-OP, 403 sin él."""
        self._get("pre-ordenes/resumen/", self.lector, esperado=404)
        self._get("pre-ordenes/resumen/", esperado=404)  # admin de empresa
        self._get("pre-ordenes/resumen/", self.sin_codigos, esperado=403)

    def test_pre_ordenes_por_empresa_sin_acotar_por_sucursal(self):
        """Pre-órdenes: toda la empresa activa, también para quien no es admin
        (acotar por sucursal es una decisión aparte), y nunca otra empresa."""
        from produccion.models import PreOrdenProduccion
        fecha = timezone.localdate() + timedelta(days=10)
        propia = PreOrdenProduccion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, origen="resurtido", fecha_compromiso=fecha)
        norte = PreOrdenProduccion.objects.create(
            empresa=self.empresa, sucursal=self.norte, origen="resurtido", fecha_compromiso=fecha)
        otra = Empresa.objects.create(codigo="ec1046p", razon_social="Otra P SA")
        ajena = PreOrdenProduccion.objects.create(
            empresa=otra, sucursal=Sucursal.objects.create(empresa=otra, codigo="P46", nombre="P"), origen="resurtido")
        for user in (self.lector, self.usuario):
            with self.subTest(user=user.email):
                ids = {f["id"] for f in self._get("pre-ordenes/", user)}
                self.assertLessEqual({propia.pk, norte.pk}, ids)
                self.assertNotIn(ajena.pk, ids)
                por_estatus = {e["estatus"]: e["pre_ordenes"]
                               for e in self._get("pre-ordenes/resumen-estatus/", user)["por_estatus"]}
                self.assertEqual(por_estatus["pendiente_validar"], 2)
        self._get(f"pre-ordenes/{norte.pk}/historial/", self.lector)
        self._get(f"pre-ordenes/{ajena.pk}/historial/", self.lector, esperado=404)
        self._get("pre-ordenes/", self.sin_codigos, esperado=403)

    def test_resurtido_y_disponibilidad_aceptan_cualquier_sucursal_de_la_empresa(self):
        c = self._c(self.lector)
        resp = c.post(self.BASE + "pre-ordenes/", {
            "origen": "resurtido", "sucursal": self.norte.pk, "lineas": [],
            "fecha_compromiso": (timezone.localdate() + timedelta(days=5)).isoformat(),
        }, format="json")
        self.assertEqual(resp.status_code, 400, resp.content[:300])
        self.assertNotIn("sucursal", resp.json())  # rechaza las líneas vacías, no la sucursal
        resp = c.post(self.BASE + "pre-ordenes/disponibilidad/", {"sucursal": self.norte.pk, "variantes": []}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        otra = Empresa.objects.create(codigo="ec1046d", razon_social="Otra D SA")
        ajena = Sucursal.objects.create(empresa=otra, codigo="D46", nombre="D")
        resp = c.post(self.BASE + "pre-ordenes/disponibilidad/", {"sucursal": ajena.pk, "variantes": []}, format="json")
        self.assertEqual((resp.status_code, resp.json()), (400, {"sucursal": "Sucursal no válida."}))
        # Es una lectura, aunque vaya por POST: pide C-PRODUCCION-OP.
        resp = self._c(self.sin_codigos).post(
            self.BASE + "pre-ordenes/disponibilidad/", {"sucursal": self.sucursal.pk, "variantes": []}, format="json")
        self.assertEqual(resp.status_code, 403, resp.content[:300])


class ModoServidorPantallasProduccionEC1046Tests(_OpRealEC880Base):
    """EC-1046, segunda pasada: ``search`` y ``resumen/`` de SM; ``search``,
    ``urgente`` y ``resumen-estatus/`` de pre-órdenes; filtros, ``search``,
    ``completo``, ``ordering=-atrasado`` y ``resumen/`` de pedidos especiales; y
    ``partidas``/``pedidos`` en el ``resumen/`` de OB/OR/OCM. Lo nuevo se prueba
    contra las reglas que hoy aplica el frontend sobre la respuesta del listado."""

    BASE = "/api/v1/produccion/"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from terceros.models import Proveedor

        cls.norte = Sucursal.objects.create(empresa=cls.empresa, codigo="E46S", nombre="Norte")
        cls.proveedor = Proveedor.objects.create(
            empresa=cls.empresa, nombre="Maquilas Rivera", moneda=cls.moneda,
            sat_regimen_fiscal=SatRegimenFiscal.objects.create(codigo="601", descripcion="General"),
            sat_forma_pago=SatFormaPago.objects.create(codigo="03", descripcion="Transferencia"),
            sat_metodo_pago=SatMetodoPago.objects.create(codigo="PUE", descripcion="PUE"),
            codigo=Proveedor.siguiente_codigo(cls.empresa), razon_social="Maquilas Rivera SA", rfc="XAXX010101000",
            es_maquilero=True,
        )
        cls.lector = Usuario.objects.create(
            username="ec1046b-lector@acme.test", email="ec1046b-lector@acme.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal,
        )
        _conceder_permisos(cls.lector, cls.empresa, ["R-PRODUCCION-OP", "R-PRODUCCION-OB", "C-PRODUCCION-OP"])
        cls.sin_codigos = Usuario.objects.create(
            username="ec1046b-nada@acme.test", email="ec1046b-nada@acme.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal,
        )
        _conceder_permisos(cls.sin_codigos, cls.empresa, ["R-PRODUCCION"])
        cls.otra = Empresa.objects.create(codigo="ec1046c", razon_social="Otra C SA")
        cls.otra_suc = Sucursal.objects.create(empresa=cls.otra, codigo="O46C", nombre="Otra")

    def _c(self, user=None):
        client = APIClient()
        client.force_authenticate(user=user or self.usuario)
        return client

    def _get(self, url, user=None, esperado=200, **params):
        resp = self._c(user).get(self.BASE + url, params)
        self.assertEqual(resp.status_code, esperado, (url, params, resp.content[:300]))
        return resp.json()

    def _ids(self, url, user=None, **params):
        return [f["id"] for f in self._get(url, user, **params)]

    def _una_consulta(self, url, **params):
        cliente = self._c()
        cliente.get(self.BASE + url, params)
        with CaptureQueriesContext(connection) as ctx:
            resp = cliente.get(self.BASE + url, params)
        self.assertEqual(resp.status_code, 200)
        return len(ctx)

    # --- SM ---

    def _sm(self, folio, **extra):
        datos = dict(empresa=self.empresa, sucursal=self.sucursal, op=self.op_real, centro_confeccion=self.proveedor,
                     folio=folio, fecha_envio=date.today(), usuario=self.usuario)
        datos.update(extra)
        return SalidaMaquila.objects.create(**datos)

    def test_sm_busqueda_y_resumen_por_estatus(self):
        enviada = self._sm("SM-4601")
        recibida = self._sm("SM-4602", estatus=SalidaMaquila.Estatus.RECIBIDA)
        cancelada = self._sm("SM-4603", estatus=SalidaMaquila.Estatus.CANCELADA)
        self._sm("SM-4604", sucursal=self.norte)  # fuera del alcance del lector
        self._sm("SM-4605", activo=False)  # baja: nunca
        self._sm("SM-4606", empresa=self.otra, sucursal=self.otra_suc)  # otra empresa: nunca
        self.assertEqual(sorted(self._ids("salidas-maquila/", search="sm-460")),
                         sorted([enviada.pk, recibida.pk, cancelada.pk, enviada.pk + 3]))
        self.assertEqual(len(self._ids("salidas-maquila/", search="rivera")), 4)  # maquilero
        self.assertEqual(len(self._ids("salidas-maquila/", search=self.op_real.folio_op)), 4)  # su OP
        self.assertEqual(self._ids("salidas-maquila/", search="nada así"), [])
        self.assertIn("search", self._get("salidas-maquila/", esperado=400, search="a\x00"))
        # En el detalle ``search`` no saca la SM (#1261).
        self._get(f"salidas-maquila/{enviada.pk}/", search="no coincide")
        resumen = self._get("salidas-maquila/resumen/")
        self.assertEqual(resumen, {"total": {"salidas": 4}, "por_estatus": [
            {"estatus": "ENVIADA", "estatus_display": "Enviada", "salidas": 2},
            {"estatus": "RECIBIDA", "estatus_display": "Recibida", "salidas": 1},
            {"estatus": "CANCELADA", "estatus_display": "Cancelada", "salidas": 1},
        ]})
        self.assertEqual(self._get("salidas-maquila/resumen/", self.lector)["total"], {"salidas": 3})
        self.assertEqual(self._get("salidas-maquila/resumen/", search="4602")["total"], {"salidas": 1})
        self.assertEqual(self._get("salidas-maquila/resumen/", origen="OB")["total"], {"salidas": 0})
        self._get("salidas-maquila/resumen/", esperado=400, estatus="ENVIADA")
        self._get("salidas-maquila/resumen/", esperado=400, limit=5)
        self._get("salidas-maquila/resumen/", self.sin_codigos, esperado=403)
        self.assertEqual(self._una_consulta("salidas-maquila/resumen/", search="sm"), 1)

    # --- pre-órdenes ---

    def _pre_orden(self, estatus, *, faltantes=0, compromiso=None, pedido=None, origen="pedido", **extra):
        from produccion.models import PreOrdenProduccion

        if origen == "pedido" and pedido is None:
            pedido = self._pedido()
        return PreOrdenProduccion.objects.create(
            empresa=self.empresa, sucursal=extra.pop("sucursal", self.sucursal), pedido=pedido, origen=origen,
            estatus=estatus, materiales_faltantes=faltantes, fecha_compromiso=compromiso, **extra,
        )

    def _material_en_oc(self, pre, entrega):
        from compras.models import NecesidadCompra, OrdenCompra

        oc = OrdenCompra.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, proveedor=self.proveedor, moneda=self.moneda,
            usuario=self.usuario, fecha_oc=date.today(), fecha_entrega_estimada=entrega,
        )
        NecesidadCompra.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, producto=self.tela, cantidad=Decimal("5"), pre_orden=pre,
            pedido=pre.pedido, estatus=NecesidadCompra.Estatus.EN_OC, orden_compra=oc,
        )

    @staticmethod
    def _urgente_front(p):
        """``isUrgentPreOrder`` de ``PreOrderTracker.tsx``, sobre la fila del listado."""
        if p["estatus"] in ("convertida", "cancelada", "rechazada"):
            return False
        return (p["estatus"] == "pendiente_aceptar" or p["semaforo"] == "rojo"
                or bool(p["regreso"] and p["estatus"] == "faltan_materiales") or p["estatus"] == "lista")

    def _pre_ordenes_variadas(self):
        """Una pre-orden por rama de ``isUrgentPreOrder`` y del semáforo."""
        hoy = timezone.localdate()
        en = lambda dias: hoy + timedelta(days=dias)  # noqa: E731
        casos = {}
        casos["por_aceptar"] = self._pre_orden("pendiente_aceptar", origen="resurtido", compromiso=en(9))
        casos["lista"] = self._pre_orden("lista")
        casos["regreso"] = self._pre_orden("faltan_materiales", faltantes=1, regreso_fecha=timezone.now())
        casos["faltan_sin_regreso"] = self._pre_orden("faltan_materiales", faltantes=1, compromiso=en(30))
        casos["rojo"] = self._pre_orden("en_compra", faltantes=2, compromiso=en(5))
        self._material_en_oc(casos["rojo"], en(6))
        casos["amarillo"] = self._pre_orden("en_compra", faltantes=2, compromiso=en(5))
        self._material_en_oc(casos["amarillo"], en(4))
        casos["verde"] = self._pre_orden("en_compra", faltantes=2, compromiso=en(10))
        self._material_en_oc(casos["verde"], en(2))
        casos["rojo_sin_faltantes"] = self._pre_orden("en_compra", faltantes=0, compromiso=en(5))
        self._material_en_oc(casos["rojo_sin_faltantes"], en(6))
        casos["convertida_tarde"] = self._pre_orden("convertida", faltantes=2, compromiso=en(5))
        self._material_en_oc(casos["convertida_tarde"], en(6))
        casos["rechazada_lista"] = self._pre_orden("rechazada", regreso_fecha=timezone.now())
        casos["cancelada"] = self._pre_orden("cancelada")
        casos["validar_sin_fecha"] = self._pre_orden("pendiente_validar", faltantes=1)
        # Compromiso del pedido: clasificación A desde ``fecha_clasificacion`` (hoy - 10 + 5 = hoy - 5):
        # el material de mañana llega tarde → rojo.
        pedido_a = self._pedido(clasificacion="A")
        Pedido.objects.filter(pk=pedido_a.pk).update(fecha_clasificacion=en(-10))
        casos["rojo_por_pedido"] = self._pre_orden("faltan_materiales", faltantes=1, pedido=pedido_a)
        self._material_en_oc(casos["rojo_por_pedido"], en(1))
        # Sin ``fecha_clasificacion``: el día LOCAL de ``fecha_confirmacion`` (23:30 en México ya es
        # el día siguiente en UTC). Base = hoy - 6, + 5 días de A = ayer; el material de hoy, rojo.
        pedido_b = self._pedido(clasificacion="A")
        tz = timezone.get_current_timezone()
        noche = timezone.make_aware(datetime.combine(en(-6), time(23, 30)), tz)
        Pedido.objects.filter(pk=pedido_b.pk).update(fecha_clasificacion=None, fecha_confirmacion=noche)
        casos["rojo_por_confirmacion_local"] = self._pre_orden("en_compra", faltantes=1, pedido=pedido_b)
        self._material_en_oc(casos["rojo_por_confirmacion_local"], hoy)
        # Clasificación X: sin compromiso → amarillo, nunca rojo.
        pedido_x = self._pedido(clasificacion="X")
        casos["sin_compromiso"] = self._pre_orden("en_compra", faltantes=1, pedido=pedido_x)
        self._material_en_oc(casos["sin_compromiso"], en(60))
        return casos

    def test_urgente_y_resumen_estatus_igual_que_el_frontend(self):
        casos = self._pre_ordenes_variadas()
        filas = self._get("pre-ordenes/")
        esperado = {p["id"] for p in filas if self._urgente_front(p)}
        # Las ramas que importan están cubiertas: rojos por los tres caminos, regreso, lista y por aceptar.
        semaforo = {p["id"]: p["semaforo"] for p in filas}
        for clave in ("rojo", "rojo_por_pedido", "rojo_por_confirmacion_local"):
            self.assertEqual(semaforo[casos[clave].pk], "rojo", clave)
        self.assertEqual(semaforo[casos["sin_compromiso"].pk], "amarillo")
        self.assertEqual(esperado, {casos[c].pk for c in (
            "por_aceptar", "lista", "regreso", "rojo", "rojo_por_pedido", "rojo_por_confirmacion_local")})
        self.assertEqual(set(self._ids("pre-ordenes/", urgente="true")), esperado)
        self.assertEqual(set(self._ids("pre-ordenes/", urgente="false")), {p["id"] for p in filas} - esperado)
        resumen = self._get("pre-ordenes/resumen-estatus/")
        self.assertEqual(resumen["total"], {"pre_ordenes": len(filas), "urgentes": len(esperado)})
        por_estatus = {e["estatus"]: (e["pre_ordenes"], e["urgentes"]) for e in resumen["por_estatus"] if e["pre_ordenes"]}
        from collections import Counter
        self.assertEqual({k: n for k, (n, _) in por_estatus.items()}, dict(Counter(p["estatus"] for p in filas)))
        self.assertEqual(sum(u for _, u in por_estatus.values()), len(esperado))
        self.assertEqual(len(resumen["por_estatus"]), len(casos["lista"].Estatus.choices))
        # El compromiso en SQL es el del serializer en cada fila.
        from produccion.api.views import _compromiso_pre_orden
        from produccion.models import PreOrdenProduccion
        sql = dict(PreOrdenProduccion.objects.annotate(c=_compromiso_pre_orden()).values_list("pk", "c"))
        for p in filas:
            self.assertEqual(str(sql[p["id"]]) if sql[p["id"]] else None, p["fecha_compromiso"] and str(p["fecha_compromiso"]))

    def test_resumen_estatus_filtros_permisos_y_alcance(self):
        casos = self._pre_ordenes_variadas()
        self._pre_orden("pendiente_aceptar", origen="resurtido", sucursal=self.norte)
        from produccion.models import PreOrdenProduccion
        PreOrdenProduccion.objects.create(empresa=self.otra, sucursal=self.otra_suc, origen="resurtido",
                                          estatus="pendiente_aceptar")
        total = PreOrdenProduccion.objects.filter(empresa=self.empresa).count()
        self.assertEqual(self._get("pre-ordenes/resumen-estatus/")["total"]["pre_ordenes"], total)
        # Toda la empresa, también para quien no es admin (sin acotar por sucursal).
        self.assertEqual(self._get("pre-ordenes/resumen-estatus/", self.lector)["total"]["pre_ordenes"], total)
        self.assertEqual(self._get("pre-ordenes/resumen-estatus/", origen="resurtido")["total"],
                         {"pre_ordenes": 2, "urgentes": 2})
        self.assertEqual(self._get("pre-ordenes/resumen-estatus/", pedido=casos["lista"].pedido_id)["total"],
                         {"pre_ordenes": 1, "urgentes": 1})
        for params in ({"estatus": "lista"}, {"urgente": "true"}, {"desconocido": "1"}):
            with self.subTest(params=params):
                self._get("pre-ordenes/resumen-estatus/", esperado=400, **params)
        self._get("pre-ordenes/resumen-estatus/", self.sin_codigos, esperado=403)
        self.assertEqual(self._get("pre-ordenes/", esperado=400, urgente="quizá"), {"urgente": ["Debe ser true o false."]})
        self.assertEqual(self._una_consulta("pre-ordenes/resumen-estatus/", search="a"), 1)

    def test_busqueda_de_pre_ordenes_como_la_tabla(self):
        casos = self._pre_ordenes_variadas()
        Pedido.objects.filter(pk=casos["lista"].pedido_id).update(folio="P-46XYZ", cliente_nombre="Telas del Norte")
        filas = self._get("pre-ordenes/")

        def front(texto):
            t = texto.lower()
            return {p["id"] for p in filas if any(t in (v or "").lower() for v in (
                p["referencia"], p["cliente_nombre"], p["estatus_display"], p["op_folio"]))}

        for texto in ("p-46x", "telas del", f"Resurtido #{casos['por_aceptar'].pk}", "en compra", "pendiente",
                      str(casos["regreso"].pedido_id), "zzz"):
            with self.subTest(texto=texto):
                self.assertEqual(set(self._ids("pre-ordenes/", search=texto)), front(texto))
        self.assertIn("search", self._get("pre-ordenes/", esperado=400, search="\x00"))

    def test_estatus_de_pre_ordenes_valida_cada_valor(self):
        # #1736: un estatus mal escrito respondía ``200 []``.
        self._pre_ordenes_variadas()
        filas = self._get("pre-ordenes/")
        esperado = {p["id"] for p in filas if p["estatus"] in ("lista", "en_compra")}
        self.assertTrue(esperado)
        self.assertEqual(set(self._ids("pre-ordenes/", estatus="lista, en_compra")), esperado)
        for valor in ("convertidas", "lista,nope", ",", "LISTA"):
            with self.subTest(estatus=valor):
                self.assertEqual(set(self._get("pre-ordenes/", esperado=400, estatus=valor)), {"estatus"})

    # --- pedidos especiales ---

    def _especial(self, *, horas=0, folio=None, cliente="Cliente Especial", clasificacion="B", **extra):
        pedido = self._pedido(clasificacion=clasificacion, fecha_confirmacion=extra.pop("confirmado", timezone.now()),
                              cliente_nombre=cliente, **extra)
        muestra = PedidoDetalle.objects.create(pedido=pedido, producto_nombre_externo="Muestra 1046",
                                               precio_unitario=Decimal("50"))
        PedidoDetalleTalla.objects.create(pedido_detalle=muestra, talla=self.talla_m, cantidad=2)
        Pedido.objects.filter(pk=pedido.pk).update(created_at=timezone.now() - timedelta(hours=horas),
                                                   **({"folio": folio} if folio is not None else {}))
        pedido.muestra = muestra
        return pedido

    def test_atrasado_ordering_y_resumen_igual_que_el_frontend(self):
        from produccion.models import PreOrdenProduccion
        atrasado = self._especial(horas=30)
        con_cancelada = self._especial(horas=48)
        PreOrdenProduccion.objects.create(empresa=self.empresa, sucursal=self.sucursal, pedido=con_cancelada,
                                          estatus="cancelada")
        con_pre = self._especial(horas=48)
        PreOrdenProduccion.objects.create(empresa=self.empresa, sucursal=self.sucursal, pedido=con_pre)
        con_op = self._especial(horas=48)
        OrdenProduccionPedido.objects.create(op=self.op_real, pedido=con_op)
        self._especial(horas=23)
        baja = self._especial(horas=48)
        Pedido.objects.filter(pk=baja.pk).update(activo=False)
        cancelado = self._especial(horas=48)
        Pedido.objects.filter(pk=cancelado.pk).update(estatus=Pedido.ESTATUS_CANCELADO)
        filas = self._get("pedidos-especiales/")
        marca = lambda p: p["activo"] is True and p["atrasado"] is True  # noqa: E731 (isAtrasadoActivo)
        esperado = [p["id"] for p in filas if marca(p)]
        self.assertEqual(sorted(esperado), sorted([atrasado.pk, con_cancelada.pk]))
        self.assertEqual(sorted(self._ids("pedidos-especiales/", atrasado="true")), sorted(esperado))
        self.assertEqual(self._ids("pedidos-especiales/", ordering="-atrasado"),
                         esperado + [p["id"] for p in filas if not marca(p)])  # sortAtrasadosFirst
        completos = {p["id"] for p in filas if (p["tallas_total"] or 0) > 0 and (p["tallas_con_sku"] or 0) >= p["tallas_total"]}
        self.assertEqual(set(self._ids("pedidos-especiales/", completo="true")), completos)
        self.assertEqual(self._get("pedidos-especiales/resumen/"), {
            "pedidos": len(filas), "en_proceso": len(filas) - len(completos), "completos": len(completos),
            "atrasados": len(esperado)})
        self.assertEqual(self._una_consulta("pedidos-especiales/resumen/", search="p", atrasado="false"), 1)

    def test_completo_con_sku_de_produccion(self):
        completo = self._especial()
        self._especial()
        VarianteProductoProduccion.objects.create(
            empresa=self.empresa, pedido_detalle=completo.muestra, talla=self.talla_m, sku="MP-1046-M")
        self.assertEqual(self._ids("pedidos-especiales/", completo="true"), [completo.pk])
        self.assertEqual(self._get("pedidos-especiales/resumen/")["completos"], 1)

    def test_filtros_y_busqueda_de_pedidos_especiales(self):
        uno = self._especial(cliente="Uniformes Sol", clasificacion="A", folio="P-46001")
        dos = self._especial(cliente="Hospital Luna", clasificacion="D", folio="")
        tz = timezone.get_current_timezone()
        # 1 de noviembre a las 00:30 en México = 31 de octubre en UTC: cuenta en noviembre.
        Pedido.objects.filter(pk=dos.pk).update(fecha_confirmacion=timezone.make_aware(
            datetime(2026, 11, 1, 0, 30), tz))
        OrdenesBordado.objects.create(empresa=self.empresa, sucursal=self.sucursal, pedido=uno, folio_bordado="OB-46XYZ")
        self.assertEqual(self._ids("pedidos-especiales/", cliente_nombre="Uniformes Sol"), [uno.pk])
        self.assertEqual(sorted(self._ids("pedidos-especiales/", cliente_nombre=["Uniformes Sol", "Hospital Luna"])),
                         sorted([uno.pk, dos.pk]))
        self.assertEqual(self._ids("pedidos-especiales/", clasificacion="D,F"), [dos.pk])
        self.assertEqual(self._ids("pedidos-especiales/", fecha_confirmacion_mes="2026-11"), [dos.pk])
        self.assertEqual(self._ids("pedidos-especiales/", fecha_confirmacion_mes="2026-10"), [])
        self.assertEqual(self._ids("pedidos-especiales/", search="ob-46x"), [uno.pk])
        self.assertEqual(self._ids("pedidos-especiales/", search=f"pedido #{dos.pk}"), [dos.pk])
        self.assertEqual(self._ids("pedidos-especiales/", search="p-46001"), [uno.pk])
        self.assertEqual(self._ids("pedidos-especiales/", search="luna"), [dos.pk])
        OrdenProduccionPedido.objects.create(op=self.op_real, pedido=dos)
        self.assertEqual(self._ids("pedidos-especiales/", search=self.op_real.folio_op), [dos.pk])
        for params in ({"clasificacion": "Z"}, {"clasificacion": ","}, {"fecha_confirmacion_mes": "2026-13"},
                       {"fecha_confirmacion_mes": "noviembre"}, {"atrasado": "x"}, {"completo": "x"}, {"search": "\x00"}):
            with self.subTest(params=params):
                self.assertIn(next(iter(params)), self._get("pedidos-especiales/", esperado=400, **params))
        self.assertEqual(self._get("pedidos-especiales/resumen/", clasificacion="A")["pedidos"], 1)
        self._get("pedidos-especiales/resumen/", esperado=400, completo="true")
        self._get("pedidos-especiales/resumen/", self.sin_codigos, esperado=403)

    # --- partidas y pedidos en resumen/ de OB/OR/OCM ---

    def test_resumen_de_ordenes_trae_partidas_y_pedidos_distintos(self):
        p1, p2 = self._pedido(), self._pedido()
        linea = PedidoDetalle.objects.create(pedido=p1, producto_nombre_externo="Playera")
        comun = {"empresa": self.empresa, "sucursal": self.sucursal}
        a = OrdenesBordado.objects.create(folio_bordado="OB-46A", pedido=p1, **comun)
        OrdenesBordado.objects.create(folio_bordado="OB-46B", pedido=p1, estatus_bordado=7, **comun)
        OrdenesBordado.objects.create(folio_bordado="OB-46C", pedido=p2, **comun)
        for cantidad in (3, 4):
            OrdenBordadoDetalle.objects.create(ob=a, pedido_detalle=linea, cantidad=cantidad)
        lista = self._get("orden-bordado/")
        resumen = self._get("orden-bordado/resumen/")
        self.assertEqual(resumen["total"], {
            "ordenes": len(lista), "cantidad_programada": sum(d["cantidad"] for o in lista for d in o["detalles"]),
            "partidas": sum(len(o["detalles"]) for o in lista), "pedidos": len({o["pedido"] for o in lista}),
        })
        por_estatus = {e["estatus"]: (e["ordenes"], e["partidas"], e["pedidos"]) for e in resumen["por_estatus"]}
        # La base trae dos OB sin renglones en Sin trabajar (dos pedidos más).
        self.assertEqual(por_estatus[1], (4, 2, 4))
        self.assertEqual(por_estatus[7], (1, 0, 1))
        # Un pedido con órdenes en dos estatus (p1) cuenta una vez en el total.
        self.assertEqual(resumen["total"]["pedidos"], 4)
        for url in ("orden-bordado/", "orden-reflejante/", "orden-corte-manga/"):
            with self.subTest(url=url):
                self.assertEqual(self._una_consulta(url + "resumen/"), 2)

    # --- correcciones de la revisión: año fuera de rango, "en blanco" como ``trim()``
    # de JS y ``siguiente_paso`` de pedidos especiales ---

    PASOS = {"sku", "validar", "material", "op", "produccion", "terminado"}

    @staticmethod
    def _paso_front(o):
        """``getSiguientePaso`` de ``SpecialOrderPriorityCells.tsx`` sobre la fila del listado."""
        total, con_sku, ops = o["tallas_total"], o["tallas_con_sku"], o["ordenes_produccion"]
        if total is not None and con_sku is not None and total > 0 and con_sku < total:
            return "sku"
        if ops is None:
            return None
        if not ops:
            estatus = (o["pre_orden"] or {}).get("estatus")
            if estatus == "pendiente_validar":
                return "validar"
            if estatus in ("faltan_materiales", "en_compra"):
                return "material"
            return "op"
        return "terminado" if all(op["estatus_op"] in (5, 7) for op in ops) else "produccion"

    def test_mes_con_anio_fuera_de_rango_es_400(self):
        for valor in ("0000-05", "9999-12", "0000-01"):
            for url in ("pedidos-especiales/", "pedidos-especiales/resumen/"):
                with self.subTest(valor=valor, url=url):
                    self.assertIn("fecha_confirmacion_mes",
                                  self._get(url, esperado=400, fecha_confirmacion_mes=valor))
        self._get("pedidos-especiales/", fecha_confirmacion_mes="9999-11")
        self._get("pedidos-especiales/", fecha_confirmacion_mes="0001-01")

    def test_con_observaciones_en_blanco_como_trim_de_js(self):
        from produccion.models import OrdenesBordado as OB
        pedido = self._pedido()
        comun = {"empresa": self.empresa, "sucursal": self.sucursal, "pedido": pedido}
        # JS ``trim`` quita U+FEFF, U+00A0 y U+3000; no quita U+0085 ni U+200B.
        casos = {"﻿": False, "  　": False, "\t\r\n": False, "\u0085": True, "​": True, " x ": True}
        ids = {}
        for i, (texto, con) in enumerate(casos.items()):
            ids[OB.objects.create(folio_bordado=f"OB-46T{i}", observaciones=texto, **comun).pk] = con
        con = set(self._ids("orden-bordado/", con_observaciones="true"))
        sin = set(self._ids("orden-bordado/", con_observaciones="false"))
        self.assertEqual({pk for pk, v in ids.items() if v}, con & set(ids))
        self.assertEqual({pk for pk, v in ids.items() if not v}, sin & set(ids))

    def test_siguiente_paso_igual_que_el_frontend(self):
        from produccion.models import PreOrdenProduccion
        sin_sku = self._especial()  # tallas sin SKU → sku
        casos = {}
        for clave in ("validar", "material", "op_sin_pre", "op_lista", "op_cancelada", "terminado", "produccion"):
            pedido = self._especial()
            VarianteProductoProduccion.objects.create(
                empresa=self.empresa, pedido_detalle=pedido.muestra, talla=self.talla_m, sku=f"MP-46-{clave}")
            casos[clave] = pedido
        PreOrdenProduccion.objects.create(empresa=self.empresa, sucursal=self.sucursal, pedido=casos["validar"])
        PreOrdenProduccion.objects.create(empresa=self.empresa, sucursal=self.sucursal, pedido=casos["material"],
                                          estatus="en_compra")
        PreOrdenProduccion.objects.create(empresa=self.empresa, sucursal=self.sucursal, pedido=casos["op_lista"],
                                          estatus="lista")
        PreOrdenProduccion.objects.create(empresa=self.empresa, sucursal=self.sucursal, pedido=casos["op_cancelada"],
                                          estatus="cancelada")
        cerrada = OrdenProduccion.objects.create(empresa=self.empresa, sucursal=self.sucursal, folio_op="OP-46C",
                                                 estatus_op=5)
        cancelada = OrdenProduccion.objects.create(empresa=self.empresa, sucursal=self.sucursal, folio_op="OP-46X",
                                                   estatus_op=7)
        abierta = OrdenProduccion.objects.create(empresa=self.empresa, sucursal=self.sucursal, folio_op="OP-46A",
                                                 estatus_op=3)
        baja = OrdenProduccion.objects.create(empresa=self.empresa, sucursal=self.sucursal, folio_op="OP-46B",
                                              estatus_op=3, activo=False)
        for op in (cerrada, cancelada, baja):  # una OP dada de baja no cuenta
            OrdenProduccionPedido.objects.create(op=op, pedido=casos["terminado"])
        for op in (cerrada, abierta):
            OrdenProduccionPedido.objects.create(op=op, pedido=casos["produccion"])
        filas = self._get("pedidos-especiales/")
        por_paso = {}
        for fila in filas:
            por_paso.setdefault(self._paso_front(fila), set()).add(fila["id"])
        self.assertIn(sin_sku.pk, por_paso["sku"])
        self.assertEqual(set(por_paso) - {None}, self.PASOS)
        for paso in self.PASOS:
            with self.subTest(paso=paso):
                self.assertEqual(set(self._ids("pedidos-especiales/", siguiente_paso=paso)), por_paso[paso])
        self.assertEqual(set(self._ids("pedidos-especiales/", siguiente_paso="validar,material")),
                         por_paso["validar"] | por_paso["material"])
        self.assertEqual(self._get("pedidos-especiales/resumen/", siguiente_paso="op")["pedidos"], len(por_paso["op"]))
        for valor in ("x", ",", "Crear OP"):
            with self.subTest(valor=valor):
                self.assertIn("siguiente_paso", self._get("pedidos-especiales/", esperado=400, siguiente_paso=valor))
        self.assertEqual(self._una_consulta("pedidos-especiales/resumen/", siguiente_paso="sku,op"), 1)


def _orden_esperado(filas, terminos, valor, desempate="id"):
    """Ids de ``filas`` ordenadas como ``?ordering=terminos`` (EC-1063): cada término
    con nulos al final en ambas direcciones y, al final, ``-id`` (``desempate``)
    fijo. ``valor(fila, nombre)`` es el valor que ordena el frontend en esa columna."""
    from functools import cmp_to_key

    def cmp(a, b):
        for termino in terminos:
            nombre, desc = termino.lstrip("-"), termino.startswith("-")
            va, vb = valor(a, nombre), valor(b, nombre)
            if va == vb:
                continue
            if va is None or vb is None:
                return 1 if va is None else -1
            menor = va < vb
            return (1 if menor else -1) if desc else (-1 if menor else 1)
        return 0

    # ``desempate=None``: los empates conservan el orden de ``filas`` (el por omisión).
    base = list(filas) if desempate is None else sorted(filas, key=lambda f: f[desempate], reverse=True)
    return [f[desempate or "id"] for f in sorted(base, key=cmp_to_key(cmp))]


class OrdenamientoYFiltrosOrdenesServicioEC1063Tests(_DetallesOrdenesEC880Base):
    """EC-1063: ``?ordering=`` por las columnas de OB/OR/OCM con lista blanca curada
    (otro nombre → 400, #1747), ``?cobertura=`` en OB/OR, listado estricto (#1748) y
    paridad de las gemelas SQL (cobertura, avance, fechas) con lo que la fila
    calcula en Python: ordenar en el servidor da el mismo orden que ordenar las
    filas por el valor que muestra la tabla."""

    BASE = "/api/v1/produccion/"
    TIPOS = {
        "ob": dict(url="orden-bordado/", folio="folio_bordado", estatus="estatus_bordado",
                   detalle=OrdenBordadoDetalle, fk="ob", avance=(BordadoAvances, "cantidad_bordada"),
                   modelo=OrdenesBordado, cobertura=True, operador=False, proveedor=True),
        "or": dict(url="orden-reflejante/", folio="folio_reflejante", estatus="estatus_reflejante",
                   detalle=OrdenReflejanteDetalle, fk="orden_r", avance=(ReflejanteAvances, "cantidad_aplicada"),
                   modelo=OrdenesReflejante, cobertura=True, operador=True, proveedor=False),
        "ocm": dict(url="orden-corte-manga/", folio="folio_ocm", estatus="estatus_corte",
                    detalle=OrdenCorteMangaDetalle, fk="ocm", avance=(CorteMangaAvances, "cantidad"),
                    modelo=OrdenesCorteManga, cobertura=False, operador=True, proveedor=False),
    }
    COMUNES = [
        "pedido_folio", "pedido__folio", "sucursal_nombre", "sucursal__nombre", "fecha_pedido", "fecha_vence",
        "cantidad_total", "avance", "fecha_inicio", "prioridad", "observaciones",
    ]

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from terceros.models import Proveedor
        cls.norte = Sucursal.objects.create(empresa=cls.empresa, codigo="E63N", nombre="Norte")
        cls.ana = Usuario.objects.create(username="ana63@acme.test", email="ana63@acme.test", empresa=cls.empresa,
                                         first_name="Ana", last_name="Uno")
        cls.beto = Usuario.objects.create(username="beto63@acme.test", email="beto63@acme.test",
                                          empresa=cls.empresa, first_name="Beto", last_name="Dos")
        sat = dict(
            moneda=cls.moneda,
            sat_regimen_fiscal=SatRegimenFiscal.objects.get_or_create(
                codigo="601", defaults={"descripcion": "General de Ley"})[0],
            sat_forma_pago=SatFormaPago.objects.get_or_create(codigo="03", defaults={"descripcion": "Transf"})[0],
            sat_metodo_pago=SatMetodoPago.objects.get_or_create(codigo="PUE", defaults={"descripcion": "PUE"})[0],
        )
        zeta = Proveedor.objects.create(empresa=cls.empresa, codigo="Z63", nombre="Zeta Maquila", **sat)
        alfa = Proveedor.objects.create(empresa=cls.empresa, codigo="A63", nombre="Alfa Maquila", **sat)
        ch, m = Talla.objects.create(nombre="CH63"), Talla.objects.create(nombre="M63")
        zona = timezone.get_current_timezone()
        # pA: A desde 2026-01-10 (vence 15); pB: C desde 2026-01-02 (vence 17); los de la base, sin clasificación.
        cls.pa, cls.pb = cls._pedido(), cls._pedido()
        Pedido.objects.filter(pk=cls.pa.pk).update(
            folio="P-00002-2026", clasificacion="A", fecha_clasificacion=date(2026, 1, 10),
            created_at=datetime(2026, 1, 5, 23, 30, tzinfo=zona))
        Pedido.objects.filter(pk=cls.pb.pk).update(
            folio="P-00001-2026", clasificacion="C", fecha_clasificacion=date(2026, 1, 2),
            created_at=datetime(2026, 1, 1, 0, 30, tzinfo=zona))
        linea_a = PedidoDetalle.objects.create(pedido=cls.pa, producto_nombre_externo="")
        linea_b = PedidoDetalle.objects.create(pedido=cls.pb, producto_nombre_externo="")
        todo = dict(lleva_bordado=True, lleva_reflejante=True, lleva_corte_manga=True)
        PedidoDetalleTalla.objects.create(pedido_detalle=linea_a, talla=ch, cantidad=10, **todo)
        PedidoDetalleTalla.objects.create(pedido_detalle=linea_a, talla=m, cantidad=5, lleva_bordado=True)
        PedidoDetalleTalla.objects.create(pedido_detalle=linea_b, talla=ch, cantidad=8, **todo)
        # Una talla sin marcar y una con cantidad 0 no cuentan como contratadas.
        PedidoDetalleTalla.objects.create(pedido_detalle=linea_b, talla=m, cantidad=50)
        # (pedido, renglones, avances, cancelada, prioridad, observaciones, sucursal, operador, proveedor)
        plan = [
            (cls.pa, [10, 5], [3], False, 3, "Zurcir", cls.sucursal, cls.ana, zeta),   # contratado OB 15 / OR 10
            (cls.pa, [9.6], [], False, 1, None, cls.norte, cls.beto, alfa),             # fraccionaria: no completa
            (cls.pb, [0.1, 0.2, 7.7], [8], True, 2, "Antes", cls.sucursal, None, None),  # completa pero cancelada
            (cls.pb, [8], [1], False, 2, "", cls.norte, cls.ana, None),                  # completa, avance 12.5
            (cls.pedido_vivo, [3], [3], False, 1, "Medio", cls.sucursal, None, None),   # contratado 0
        ]
        cls.creadas = {}
        for tipo, cfg in cls.TIPOS.items():
            cancelado = cfg["modelo"]._meta.get_field(cfg["estatus"]).choices[-1][0]
            for i, (pedido, renglones, avances, cancelada, prioridad, obs, sucursal, operador, prov) in enumerate(plan):
                extra = {"proveedor": prov} if cfg["proveedor"] else {}
                orden = cfg["modelo"].objects.create(
                    pedido=pedido, empresa=cls.empresa, sucursal=sucursal, prioridad=prioridad,
                    observaciones=obs, usuario_asignado=operador,
                    **{cfg["folio"]: f"2026-{tipo.upper()}-0{i + 10:04d}", **extra},
                )
                if cancelada:
                    cfg["modelo"].objects.filter(pk=orden.pk).update(**{cfg["estatus"]: cancelado})
                for cantidad in renglones:
                    cfg["detalle"].objects.create(**{cfg["fk"]: orden, "pedido_detalle": linea_a, "cantidad": cantidad})
                modelo_av, campo_av = cfg["avance"]
                for cantidad in avances:
                    modelo_av.objects.create(**{cfg["fk"]: orden, "usuario": cls.usuario, campo_av: cantidad})
                # Altas en días distintos (la tabla también ordena por ``fecha_inicio``).
                cfg["modelo"].objects.filter(pk=orden.pk).update(
                    fecha_inicio=datetime(2026, 2, 1 + (i * 3) % 7, 12, tzinfo=zona))
                cls.creadas[(tipo, i)] = orden
        # Otra empresa: mismo folio de pedido, nunca entra al conjunto.
        otra = Empresa.objects.create(codigo="ec1063b", razon_social="Otra 63")
        otra_suc = Sucursal.objects.create(empresa=otra, codigo="O63", nombre="Otra")
        ajeno = Pedido.objects.create(
            empresa=otra, sucursal=otra_suc, cliente=Cliente.objects.create(empresa=otra, nombre="Ajeno"),
            moneda=cls.moneda, persona_pagos="P", correo_facturas="f@otra.test", telefono_pagos="8100000001",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03", folio="P-00000-2026")
        OrdenesBordado.objects.create(folio_bordado="2026-OB-00001", pedido=ajeno, empresa=otra, sucursal=otra_suc)

    def _get(self, tipo, esperado=200, **params):
        resp = self.client.get(self.BASE + self.TIPOS[tipo]["url"], params)
        self.assertEqual(resp.status_code, esperado, (tipo, params, resp.content[:400]))
        return resp.json()

    def _valor(self, tipo):
        cfg = self.TIPOS[tipo]

        def valor(fila, nombre):
            if nombre in (cfg["folio"], cfg["estatus"], "fecha_inicio", "prioridad", "observaciones",
                          "fecha_pedido", "fecha_vence", "usuario_nombre"):
                return fila[nombre]
            if nombre in ("pedido_folio", "pedido__folio"):
                return fila["pedido_folio"]
            if nombre in ("sucursal_nombre", "sucursal__nombre"):
                return fila["sucursal_nombre"]
            if nombre == "cantidad_total":
                return fila["resumen_avance"]["cantidad_programada"]
            if nombre == "avance":
                return fila["resumen_avance"]["porcentaje_avance"]
            if nombre == "cobertura":
                return fila["cobertura_completa"]
            if nombre == "proveedor_nombre":
                return fila["proveedor_nombre"] or "Interno"
            raise AssertionError(nombre)
        return valor

    def _nombres(self, tipo):
        cfg = self.TIPOS[tipo]
        nombres = [cfg["folio"], cfg["estatus"], *self.COMUNES]
        if cfg["cobertura"]:
            nombres.append("cobertura")
        if cfg["operador"]:
            nombres.append("usuario_nombre")
        if cfg["proveedor"]:
            nombres.append("proveedor_nombre")
        return nombres

    def _ids(self, filas):
        return [f["id"] for f in (filas["results"] if isinstance(filas, dict) else filas)]

    def test_cada_columna_ordena_como_la_tabla_en_ambas_direcciones(self):
        for tipo in self.TIPOS:
            filas = self._get(tipo)
            valor = self._valor(tipo)
            for nombre in self._nombres(tipo):
                for termino in (nombre, f"-{nombre}"):
                    with self.subTest(tipo=tipo, ordering=termino):
                        self.assertEqual(
                            self._ids(self._get(tipo, ordering=termino)),
                            _orden_esperado(filas, [termino], valor),
                        )

    def test_fila_ligera_y_paginada_ordenan_igual(self):
        for tipo in self.TIPOS:
            completas = self._get(tipo)
            for termino in ("cantidad_total", "-avance", "fecha_vence"):
                with self.subTest(tipo=tipo, ordering=termino):
                    esperado = _orden_esperado(completas, [termino], self._valor(tipo))
                    self.assertEqual(self._ids(self._get(tipo, ordering=termino, ligero="true")), esperado)
                    pagina = self._get(tipo, ordering=termino, limit=3, offset=2)
                    self.assertEqual(self._ids(pagina), esperado[2:5])
                    self.assertEqual(pagina["count"], len(esperado))

    def test_combinaciones_de_columnas(self):
        for tipo in self.TIPOS:
            filas, valor = self._get(tipo), self._valor(tipo)
            combinaciones = [["-fecha_vence", "cantidad_total"], ["sucursal_nombre", "-avance", "pedido_folio"]]
            if self.TIPOS[tipo]["cobertura"]:
                combinaciones.append(["-cobertura", "-cantidad_total"])
            for terminos in combinaciones:
                with self.subTest(tipo=tipo, ordering=terminos):
                    self.assertEqual(self._ids(self._get(tipo, ordering=",".join(terminos))),
                                     _orden_esperado(filas, terminos, valor))

    def test_nombres_fuera_de_la_lista_blanca_son_400_y_no_500_ni_filas_repetidas(self):
        for tipo, cfg in self.TIPOS.items():
            invalidos = ["noexiste", f"get_{cfg['estatus']}_display", "detalles", "-detalles", "id",
                         "pedido", "empresa__razon_social", "folio_bordado,noexiste"]
            if not cfg["cobertura"]:
                invalidos.append("cobertura")
            if not cfg["operador"]:
                invalidos.append("usuario_nombre")
            if not cfg["proveedor"]:
                invalidos.append("proveedor_nombre")
            for valor in invalidos:
                with self.subTest(tipo=tipo, ordering=valor):
                    cuerpo = self._get(tipo, esperado=400, ordering=valor)
                    self.assertIn("ordering", cuerpo)
                    self._get(tipo, esperado=400, ordering=valor, ligero="true")

    def test_listado_estricto_en_list_y_no_en_detalle(self):
        for tipo, cfg in self.TIPOS.items():
            with self.subTest(tipo=tipo):
                # ``?estatus=`` en lugar de ``?estatus_bordado=``: antes 200 sin filtrar (#1748).
                for params in ({"foo": "bar"}, {"estatus": "3"}, {"_t": "123"}):
                    self.assertIn("parametros", self._get(tipo, esperado=400, **params))
                if not cfg["cobertura"]:
                    self._get(tipo, esperado=400, cobertura="true")
                aceptados = {cfg["estatus"]: "1", "sucursal": self.sucursal.pk, "pedido": self.pa.pk,
                             "usuario_asignado": self.ana.pk, "fecha_inicio_desde": "2026-01-01",
                             "fecha_inicio_hasta": "2026-12-31", "con_observaciones": "true", "search": "2026",
                             "ligero": "false", "ordering": "avance", "limit": 5, "offset": 0, "format": "json"}
                self._get(tipo, **aceptados)
                orden = self.creadas[(tipo, 0)]
                resp = self.client.get(f"{self.BASE}{cfg['url']}{orden.pk}/", {"foo": "bar", "ordering": "noexiste"})
                self.assertEqual(resp.status_code, 200, resp.content[:300])

    def test_filtro_de_cobertura_es_la_bandera_de_la_fila(self):
        for tipo in ("ob", "or"):
            filas = self._get(tipo)
            for valor in (True, False):
                with self.subTest(tipo=tipo, cobertura=valor):
                    esperado = [f["id"] for f in filas if f["cobertura_completa"] is valor]
                    self.assertEqual(self._ids(self._get(tipo, cobertura=str(valor).lower())), esperado)
                    self.assertEqual(self._ids(self._get(tipo, cobertura=str(valor).lower(), ligero="true")), esperado)
            self._get(tipo, esperado=400, cobertura="parcial")
        completas_ob = {f["folio_bordado"] for f in self._get("ob", cobertura="true")}
        # Completa: cubre lo contratado (15 de 15; 8 de 8). No: 9.6 de 15, cancelada, contratado 0.
        self.assertEqual(completas_ob, {"2026-OB-00010", "2026-OB-00013"})

    def test_paridad_sql_de_cobertura_con_cobertura_por_orden(self):
        for servicio, modelo in ((OrdenBordadoService, OrdenesBordado), (OrdenReflejanteService, OrdenesReflejante)):
            ordenes = list(modelo.objects.filter(empresa=self.empresa).annotate(
                completa_sql=servicio.cobertura_completa_sql()))
            python = servicio.cobertura_por_orden(ordenes)
            with self.subTest(modelo=modelo.__name__):
                self.assertTrue(any(o.completa_sql for o in ordenes))
                self.assertTrue(any(not o.completa_sql for o in ordenes))
                for orden in ordenes:
                    self.assertEqual(orden.completa_sql, python[orden.pk]["completa"], orden.pk)

    def test_paridad_sql_de_avance_y_fechas_con_las_filas(self):
        from django.db.models import Value
        from django.db.models.functions import TruncDate
        from produccion.api.serializers import porcentaje_avance, porcentaje_avance_sql
        from produccion.api.views import _suma_avances, _suma_renglones
        from ventas.services.clasificacion_service import rango_fecha_entrega_sql
        for tipo, cfg in self.TIPOS.items():
            filas = {f["id"]: f for f in self._get(tipo)}
            modelo_av, campo_av = cfg["avance"]
            qs = cfg["modelo"].objects.filter(pk__in=filas).annotate(
                av=_suma_avances(modelo_av, cfg["fk"], campo_av),
                pct=porcentaje_avance_sql("av", _suma_renglones(cfg["detalle"], cfg["fk"])),
                f_pedido=TruncDate("pedido__created_at"), f_vence=rango_fecha_entrega_sql("pedido__")[1],
            )
            for orden in qs:
                fila = filas[orden.pk]
                with self.subTest(tipo=tipo, id=orden.pk):
                    self.assertEqual(orden.pct, fila["resumen_avance"]["porcentaje_avance"])
                    self.assertEqual(orden.f_pedido.isoformat() if orden.f_pedido else None, fila["fecha_pedido"])
                    self.assertEqual(orden.f_vence.isoformat() if orden.f_vence else None, fila["fecha_vence"])
        # La regla Python y la SQL con los mismos números.
        for realizada, programada in ((1, 8), (3, 15), (0, 0), (7, 3), (2, 3)):
            with self.subTest(realizada=realizada, programada=programada):
                valor = OrdenesBordado.objects.annotate(
                    x=porcentaje_avance_sql(Value(float(realizada)), Value(float(programada)))).values_list(
                    "x", flat=True).first()
                self.assertEqual(valor, porcentaje_avance(realizada, programada))
        # ``created_at`` a las 23:30 del 5 de enero en México es el día 5, no el 6 UTC.
        self.assertEqual(self._get("ob", pedido=self.pa.pk)[0]["fecha_pedido"], "2026-01-05")

    def test_consultas_constantes_al_ordenar_por_columnas_calculadas(self):
        calculadas = ["cantidad_total", "avance", "fecha_vence", "fecha_pedido", "cobertura", "usuario_nombre",
                      "proveedor_nombre"]

        def contar(tipo, **params):
            with CaptureQueriesContext(connection) as ctx:
                self._get(tipo, **params)
            return len(ctx.captured_queries)

        for tipo, cfg in self.TIPOS.items():
            nombres = [n for n in calculadas if n in self._nombres(tipo)]
            base = {n: contar(tipo, ordering=n) for n in nombres}
            sin_orden = contar(tipo)
            for n in nombres:
                with self.subTest(tipo=tipo, ordering=n):
                    self.assertEqual(base[n], sin_orden)
            # Más filas, mismas consultas.
            for i in range(3):
                orden = cfg["modelo"].objects.create(
                    pedido=self.pa, empresa=self.empresa, sucursal=self.sucursal,
                    **{cfg["folio"]: f"2026-{tipo.upper()}-9{i:04d}"})
                cfg["detalle"].objects.create(**{cfg["fk"]: orden, "pedido_detalle": PedidoDetalle.objects.filter(
                    pedido=self.pa).first(), "cantidad": 2})
            for n in nombres:
                with self.subTest(tipo=tipo, ordering=n, filas="mas"):
                    self.assertEqual(contar(tipo, ordering=n), base[n])

    def test_resumen_con_cada_filtro_del_listado(self):
        """EC-1063, revisión: ``resumen/`` acepta los filtros del listado salvo el
        estatus (también ``cobertura`` en OB/OR) y cuenta lo mismo."""
        for tipo, cfg in self.TIPOS.items():
            filtros = [{"sucursal": self.norte.pk}, {"pedido": self.pa.pk}, {"usuario_asignado": self.ana.pk},
                       {"fecha_inicio_desde": "2026-02-03"}, {"fecha_inicio_hasta": "2026-02-03"},
                       {"con_observaciones": "true"}, {"con_observaciones": "false"}, {"search": "2026"}]
            if cfg["cobertura"]:
                filtros += [{"cobertura": "true"}, {"cobertura": "false"}, {"cobertura": "true", "pedido": self.pb.pk}]
            for params in filtros:
                with self.subTest(tipo=tipo, **params):
                    resp = self.client.get(f"{self.BASE}{cfg['url']}resumen/", params)
                    self.assertEqual(resp.status_code, 200, resp.content[:300])
                    self.assertEqual(resp.json()["total"]["ordenes"], len(self._get(tipo, **params)))
            if not cfg["cobertura"]:
                resp = self.client.get(f"{self.BASE}{cfg['url']}resumen/", {"cobertura": "true"})
                self.assertEqual(resp.status_code, 400)
            for extra in ({"ordering": "avance"}, {"ligero": "true"}, {"limit": "5"}, {cfg["estatus"]: "1"}):
                with self.subTest(tipo=tipo, rechazado=extra):
                    resp = self.client.get(f"{self.BASE}{cfg['url']}resumen/", extra)
                    self.assertEqual(resp.status_code, 400)

    def test_sin_parametros_nuevos_el_orden_y_la_fila_no_cambian(self):
        for tipo, cfg in self.TIPOS.items():
            filas = self._get(tipo)
            with self.subTest(tipo=tipo):
                esperado = list(cfg["modelo"].objects.filter(empresa=self.empresa, activo=True)
                                .order_by("-fecha_inicio", "-id").values_list("id", flat=True))
                self.assertEqual(self._ids(filas), esperado)
                self.assertFalse(any(k.startswith("orden_") for k in filas[0]))


def _sin_pruebas_heredadas(clase, base):
    """Reusa los fixtures y helpers de ``base`` sin volver a correr sus pruebas."""
    for nombre in dir(base):
        if nombre.startswith("test") and nombre not in clase.__dict__:
            setattr(clase, nombre, None)
    return clase


def _clave_collation(valor):
    """Aproxima la collation ``en_US`` de la BD para textos de prueba: sin acentos,
    sin mayúsculas, sin signos ni espacios (sólo cuentan letras y dígitos)."""
    import unicodedata
    if not isinstance(valor, str):
        return valor
    sin_acentos = unicodedata.normalize("NFKD", valor).encode("ascii", "ignore").decode()
    return "".join(c for c in sin_acentos.lower() if c.isalnum())


def _clave_natural(valor):
    """El orden ``alphanumeric`` de TanStack: los números por su valor."""
    import re as _re
    if valor is None:
        return None
    return tuple((0, int(p), "") if p.isdigit() else (1, 0, _clave_collation(p))
                 for p in _re.findall(r"\d+|\D+", valor) if _clave_collation(p) or p.isdigit())


class PreOrdenesOrdenamientoEC1063Tests(ModoServidorPantallasProduccionEC1046Tests):
    """EC-1063: ``?ordering=`` de pre-órdenes por las columnas de la tabla
    (``referencia`` con los ids en orden numérico, ``semaforo`` rojo → amarillo →
    verde → sin semáforo, ``dias_en_estatus`` al revés de la fecha), listado
    estricto y ``?origen=`` validado en el listado, ``resumen/`` y
    ``resumen-estatus/`` (#1749)."""

    URL = "pre-ordenes/"
    NOMBRES = [
        "referencia", "cliente_nombre", "estatus_display", "semaforo", "fecha_compromiso",
        "fecha_estimada_material", "materiales_faltantes", "dias_en_estatus", "piezas_total", "op_folio",
        "estatus", "pedido__folio", "op__folio_op", "sucursal__nombre",
    ]

    def setUp(self):
        super().setUp()
        self.casos = self._pre_ordenes_variadas()
        self.casos["resurtido_b"] = self._pre_orden("en_compra", origen="resurtido", faltantes=1)
        ahora = timezone.now()
        for i, clave in enumerate(("lista", "rojo", "verde", "resurtido_b")):
            type(self.casos[clave]).objects.filter(pk=self.casos[clave].pk).update(
                estatus_desde=ahora - timedelta(days=3 * i + 1))

    @staticmethod
    def _valor(fila, nombre):
        from produccion.services.pre_orden_service import RANGO_SEMAFORO
        if nombre == "referencia":
            return _clave_natural(fila["referencia"])
        if nombre == "semaforo":
            return RANGO_SEMAFORO[fila["semaforo"]]
        campo = {"pedido__folio": "pedido_folio", "op__folio_op": "op_folio",
                 "sucursal__nombre": "sucursal_nombre"}.get(nombre, nombre)
        return _clave_collation(fila[campo])

    def test_cada_columna_ordena_como_la_tabla_en_ambas_direcciones(self):
        filas = self._get(self.URL)
        self.assertGreater(len({f["semaforo"] for f in filas}), 3)
        self.assertGreater(len({f["dias_en_estatus"] for f in filas}), 2)
        self.assertEqual(len([f for f in filas if f["origen"] == "resurtido"]), 2)
        for nombre in self.NOMBRES:
            for termino in (nombre, f"-{nombre}"):
                with self.subTest(ordering=termino):
                    self.assertEqual(self._ids(self.URL, ordering=termino),
                                     _orden_esperado(filas, [termino], self._valor))

    def test_sin_semaforo_al_final_en_ambas_direcciones(self):
        # #1783: la cancelada (sin semáforo) iba primero con ``-semaforo``: su rango era 9
        # y no NULL. Sin depender de ``RANGO_SEMAFORO``: los colores en el orden de la
        # columna y las sin semáforo al final, en ambas direcciones.
        filas = {f["id"]: f["semaforo"] for f in self._get(self.URL)}
        self.assertIn(None, filas.values())
        colores = {"semaforo": ["rojo", "amarillo", "verde"], "-semaforo": ["verde", "amarillo", "rojo"]}
        for termino, orden in colores.items():
            with self.subTest(ordering=termino):
                semaforos = [filas[i] for i in self._ids(self.URL, ordering=termino)]
                sin = semaforos.count(None)
                self.assertEqual(semaforos[-sin:], [None] * sin, semaforos)
                con = semaforos[:-sin]
                self.assertEqual(con, sorted(con, key=orden.index), semaforos)

    def test_combinaciones_y_paginas(self):
        filas = self._get(self.URL)
        for terminos in (["semaforo", "-fecha_compromiso"], ["-dias_en_estatus", "referencia"],
                         ["estatus_display", "-piezas_total", "op_folio"]):
            with self.subTest(ordering=terminos):
                esperado = _orden_esperado(filas, terminos, self._valor)
                self.assertEqual(self._ids(self.URL, ordering=",".join(terminos)), esperado)
                pagina = self._get(self.URL, ordering=",".join(terminos), limit=4, offset=3)
                self.assertEqual([f["id"] for f in pagina["results"]], esperado[3:7])

    def test_paridad_sql_del_semaforo(self):
        from django.db.models import F as _F, OuterRef
        from produccion.api.views import _compromiso_pre_orden, _fecha_estimada_material
        from produccion.models import PreOrdenProduccion
        from produccion.services.pre_orden_service import RANGO_SEMAFORO, semaforo_rango_sql
        filas = {f["id"]: f["semaforo"] for f in self._get(self.URL)}
        sql = dict(PreOrdenProduccion.objects.filter(pk__in=filas).annotate(
            fem=_fecha_estimada_material(OuterRef("pk"))).annotate(
            r=semaforo_rango_sql(_F("fem"), _compromiso_pre_orden())).values_list("pk", "r"))
        self.assertEqual(set(filas.values()), {"rojo", "amarillo", "verde", None})
        for pk, color in filas.items():
            self.assertEqual(sql[pk], RANGO_SEMAFORO[color], (pk, color))

    def test_nombres_fuera_de_la_lista_blanca_son_400_y_no_500(self):
        # ``--semaforo``/``--referencia``: más de un ``-`` (#1782; antes 200 sin ordenar).
        for valor in ("get_origen_display", "get_estatus_display", "op__get_estatus_op_display", "noexiste",
                      "pedidos_vinculados", "origen", "semaforo,id", "--semaforo", "--referencia"):
            with self.subTest(ordering=valor):
                self.assertIn("ordering", self._get(self.URL, esperado=400, ordering=valor))

    def test_listado_estricto_y_origen_validado(self):
        self.assertIn("parametros", self._get(self.URL, esperado=400, foo="1"))
        self._get(self.URL, pedido=1, estatus="lista", origen="pedido", urgente="false", search="x",
                  ordering="semaforo", limit=5, offset=0, format="json")
        resp = self._c().get(f"{self.BASE}{self.URL}{self.casos['lista'].pk}/", {"foo": "1", "ordering": "x"})
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        filas = self._get(self.URL)
        # ``resumen/`` se retiró (#1784): ``?origen=`` se valida en el listado y ``resumen-estatus/``.
        for url in (self.URL, f"{self.URL}resumen-estatus/"):
            for valor in ("resurtidos", "xyz,pedido", ",", "PEDIDO"):
                with self.subTest(url=url, origen=valor):
                    cuerpo = self._get(url, esperado=400, origen=valor)
                    self.assertIn("origen", cuerpo)
                    self.assertIn("pedido, resurtido", cuerpo["origen"][0])
        self.assertEqual(self._ids(self.URL, origen=" resurtido , pedido "), [f["id"] for f in filas])
        self.assertEqual(self._ids(self.URL, origen="resurtido"),
                         [f["id"] for f in filas if f["origen"] == "resurtido"])
        resumen = self._get(f"{self.URL}resumen-estatus/", origen="resurtido")
        self.assertEqual(resumen["total"]["pre_ordenes"], 2)

    def test_consultas_constantes_al_ordenar(self):
        sin_orden = self._una_consulta(self.URL)
        for nombre in ("referencia", "semaforo", "fecha_compromiso", "dias_en_estatus", "estatus_display"):
            with self.subTest(ordering=nombre):
                self.assertEqual(self._una_consulta(self.URL, ordering=nombre), sin_orden)

    def test_sin_ordering_el_orden_es_el_de_siempre(self):
        from produccion.models import PreOrdenProduccion
        self.assertEqual(self._ids(self.URL), list(PreOrdenProduccion.objects.filter(
            empresa=self.empresa).order_by("-id").values_list("id", flat=True)))


_sin_pruebas_heredadas(PreOrdenesOrdenamientoEC1063Tests, ModoServidorPantallasProduccionEC1046Tests)


class PedidosEspecialesOrdenamientoYClientesEC1063Tests(ModoServidorPantallasProduccionEC1046Tests):
    """EC-1063: ``?ordering=`` de pedidos especiales por las columnas de la tabla
    (``siguiente_paso`` y ``pre_orden`` por etapa, ``-atrasado`` combinable, empates
    en el orden por omisión), listado estricto y el catálogo ``clientes/`` del
    filtro de cabecera (facetado, mismo alcance y permiso que el listado)."""

    URL = "pedidos-especiales/"
    NOMBRES = ["folio", "cliente_nombre", "clasificacion", "fecha_compromiso", "piezas_total", "siguiente_paso",
               "pre_orden", "sku_avance", "fecha_confirmacion", "atrasado"]

    def setUp(self):
        super().setUp()
        from produccion.models import PreOrdenProduccion
        hace = lambda dias: timezone.now() - timedelta(days=dias)  # noqa: E731
        self.p = {}
        self.p["sin_sku"] = self._especial(cliente="Zapata", clasificacion="A", confirmado=hace(1), horas=30)
        self.p["sin_folio"] = self._especial(cliente="Álvarez", clasificacion="C", folio="", confirmado=hace(2))
        self.p["sin_folio_2"] = self._especial(cliente="Álvarez", clasificacion="C", folio="", confirmado=hace(2))
        etapas = {"validar": "pendiente_validar", "material": "en_compra", "op": "lista"}
        for n, (clave, estatus) in enumerate(etapas.items()):
            pedido = self._especial(cliente=f"Cliente {n}", clasificacion="BCA"[n], confirmado=hace(3 + n),
                                    folio=f"P-0{90 + n:04d}-2026", horas=10)
            VarianteProductoProduccion.objects.create(
                empresa=self.empresa, pedido_detalle=pedido.muestra, talla=self.talla_m, sku=f"MP-63-{clave}")
            PreOrdenProduccion.objects.create(empresa=self.empresa, sucursal=self.sucursal, pedido=pedido,
                                              estatus=estatus)
            self.p[clave] = pedido
        self.p["produccion"] = self._especial(cliente="", clasificacion="F", confirmado=hace(9), folio="P-00050-2026")
        VarianteProductoProduccion.objects.create(
            empresa=self.empresa, pedido_detalle=self.p["produccion"].muestra, talla=self.talla_m, sku="MP-63-prod")
        abierta = OrdenProduccion.objects.create(empresa=self.empresa, sucursal=self.sucursal, folio_op="OP-63A",
                                                 estatus_op=3)
        OrdenProduccionPedido.objects.create(op=abierta, pedido=self.p["produccion"])
        self.p["atrasado_2"] = self._especial(cliente="Beta", clasificacion="B", confirmado=hace(1), horas=48)
        # Otra empresa: su cliente nunca aparece en el catálogo.
        ajeno = Pedido.objects.create(
            empresa=self.otra, sucursal=self.otra_suc, cliente=Cliente.objects.create(empresa=self.otra, nombre="Ajeno"),
            moneda=self.moneda, persona_pagos="P", correo_facturas="f@otra.test", telefono_pagos="8100000001",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03", clasificacion="A", fecha_confirmacion=timezone.now(),
            cliente_nombre="Cliente Ajeno 63")
        muestra = PedidoDetalle.objects.create(pedido=ajeno, producto_nombre_externo="Muestra ajena")
        PedidoDetalleTalla.objects.create(pedido_detalle=muestra, talla=self.talla_m, cantidad=1)

    def _valor(self, fila, nombre):
        if nombre == "folio":
            return _clave_natural(fila["folio"] or f"Pedido #{fila['id']}")
        if nombre == "siguiente_paso":
            paso = self._paso_front(fila)
            return None if paso is None else ["sku", "validar", "material", "op", "produccion", "terminado"].index(paso)
        if nombre == "pre_orden":
            from produccion.models import PreOrdenProduccion
            pre = fila["pre_orden"]
            return PreOrdenProduccion.Estatus.values.index(pre["estatus"]) if pre else None
        if nombre == "sku_avance":
            return fila["tallas_con_sku"] / fila["tallas_total"] if fila["tallas_total"] else None
        if nombre == "atrasado":
            return bool(fila["activo"] and fila["atrasado"])
        return _clave_collation(fila[nombre])

    def test_cada_columna_ordena_como_la_tabla_con_los_empates_en_el_orden_por_omision(self):
        filas = self._get(self.URL)
        self.assertGreater(len({self._paso_front(f) for f in filas}), 3)
        for nombre in self.NOMBRES:
            for termino in (nombre, f"-{nombre}"):
                with self.subTest(ordering=termino):
                    self.assertEqual(self._ids(self.URL, ordering=termino),
                                     _orden_esperado(filas, [termino], self._valor, desempate=None))

    def test_atrasado_se_combina_y_solo_sigue_igual(self):
        filas = self._get(self.URL)
        atrasados = [f["id"] for f in filas if f["activo"] and f["atrasado"]]
        self.assertEqual(len(atrasados), 2)
        # Solo: atrasados primero y, en cada grupo, el orden por omisión (contrato de EC-1046).
        self.assertEqual(self._ids(self.URL, ordering="-atrasado"),
                         atrasados + [f["id"] for f in filas if f["id"] not in atrasados])
        for terminos in (["-atrasado", "folio"], ["-atrasado", "-siguiente_paso", "cliente_nombre"],
                         ["clasificacion", "-atrasado"], ["pre_orden", "-sku_avance"]):
            with self.subTest(ordering=terminos):
                self.assertEqual(self._ids(self.URL, ordering=",".join(terminos)),
                                 _orden_esperado(filas, terminos, self._valor, desempate=None))
        pagina = self._get(self.URL, ordering="-atrasado,folio", limit=3, offset=1)
        self.assertEqual([f["id"] for f in pagina["results"]],
                         _orden_esperado(filas, ["-atrasado", "folio"], self._valor, desempate=None)[1:4])

    def test_nombres_fuera_de_la_lista_blanca_y_parametros_desconocidos_son_400(self):
        for valor in ("noexiste", "tallas_total", "ordenes_produccion", "trabajo", "atrasado,id"):
            with self.subTest(ordering=valor):
                self.assertIn("ordering", self._get(self.URL, esperado=400, ordering=valor))
        self.assertIn("parametros", self._get(self.URL, esperado=400, cliente="x"))
        self._get(self.URL, cliente_nombre="Zapata", clasificacion="A", fecha_confirmacion_mes="2026-01",
                  atrasado="false", completo="false", siguiente_paso="sku", search="P", ordering="-atrasado,folio",
                  limit=5, offset=0, format="json")
        resp = self._c().get(f"{self.BASE}{self.URL}{self.p['sin_sku'].pk}/", {"foo": "1"})
        self.assertEqual(resp.status_code, 200, resp.content[:300])

    def test_consultas_constantes_al_ordenar(self):
        sin_orden = self._una_consulta(self.URL)
        for nombre in ("folio", "fecha_compromiso", "siguiente_paso", "pre_orden", "sku_avance", "-atrasado,folio"):
            with self.subTest(ordering=nombre):
                self.assertEqual(self._una_consulta(self.URL, ordering=nombre), sin_orden)

    # --- clientes/ ---

    def test_catalogo_de_clientes_facetado_con_tope_y_busqueda(self):
        url = f"{self.URL}clientes/"
        filas = self._get(self.URL)
        todos = sorted({f["cliente_nombre"] for f in filas if f["cliente_nombre"]}, key=_clave_collation)
        cuerpo = self._get(url)
        self.assertEqual(cuerpo, {"clientes": todos, "truncado": False, "count": len(todos)})
        self.assertNotIn("Cliente Ajeno 63", cuerpo["clientes"])
        self.assertNotIn("", cuerpo["clientes"])
        self.assertEqual(cuerpo["clientes"].count("Álvarez"), 1)
        # Facetado: los filtros del listado salvo ``cliente_nombre``.
        for params in ({"clasificacion": "C"}, {"atrasado": "true"}, {"siguiente_paso": "validar,material"},
                       {"completo": "false"}):
            with self.subTest(**params):
                esperado = sorted({f["cliente_nombre"] for f in self._get(self.URL, **params) if f["cliente_nombre"]},
                                  key=_clave_collation)
                self.assertEqual(self._get(url, **params)["clientes"], esperado)
        self.assertIn("parametros", self._get(url, esperado=400, cliente_nombre="Zapata"))
        self.assertIn("parametros", self._get(url, esperado=400, ordering="cliente_nombre"))
        # ``search`` busca en el nombre del cliente, no en folios.
        self.assertEqual(self._get(url, search="ALVA")["clientes"], [])
        self.assertEqual(self._get(url, search="álva")["clientes"], ["Álvarez"])
        self.assertEqual(self._get(url, search="cliente")["clientes"],
                         [c for c in todos if "cliente" in c.lower()])
        # #1785: ``count`` es el total que coincide, también cuando el tope recorta.
        dos = self._get(url, limit=2)
        self.assertEqual(dos, {"clientes": todos[:2], "truncado": True, "count": len(todos)})
        con_cliente = [c for c in todos if "cliente" in c.lower()]
        self.assertGreater(len(con_cliente), 1)
        self.assertEqual(self._get(url, search="cliente", limit=1),
                         {"clientes": con_cliente[:1], "truncado": True, "count": len(con_cliente)})
        self.assertEqual(self._get(url, clasificacion="C", limit=1)["count"],
                         len(self._get(url, clasificacion="C")["clientes"]))
        self.assertEqual(len(self._get(url, limit=500)["clientes"]), len(todos))
        for valor in ("0", "-1", "x"):
            self.assertIn("limit", self._get(url, esperado=400, limit=valor))

    def test_catalogo_con_el_permiso_y_alcance_del_listado(self):
        url = f"{self.URL}clientes/"
        self._get(url, user=self.sin_codigos, esperado=403)
        self.assertEqual(self._get(url, user=self.lector), self._get(url))
        self.assertEqual(self._una_consulta(url), 1)
        # #1785: ``count`` solo cuesta una consulta cuando el tope recorta.
        self.assertEqual(self._una_consulta(url, limit=2), 2)


_sin_pruebas_heredadas(PedidosEspecialesOrdenamientoYClientesEC1063Tests, ModoServidorPantallasProduccionEC1046Tests)


class SalidasMaquilaOrdenamientoEC1063Tests(ModoServidorPantallasProduccionEC1046Tests):
    """EC-1063: el listado de SM aplica ``?ordering=`` (antes, siempre ``-id``) con
    una lista blanca explícita: ``detalles`` no (repetiría filas) y ``total`` sólo con
    ``R-PRODUCCION-COSTOS`` (400 sin él). Sin ``ordering`` y sin ``limit`` responde
    lo de siempre, también a ``SalidasMaquilaSection`` (``?op=``/``?ob=``/``?orden_r=``)."""

    URL = "salidas-maquila/"
    NOMBRES = ["folio", "origen", "centro_confeccion_nombre", "fecha_envio", "fecha_compromiso", "total_piezas",
               "recepcion_folio", "total"]

    def setUp(self):
        super().setUp()
        from compras.models import Recepcion
        from inventarios.models import Almacen
        from terceros.models import Proveedor
        otro = Proveedor.objects.create(
            empresa=self.empresa, nombre="Alfa Costura", moneda=self.moneda,
            sat_regimen_fiscal=self.proveedor.sat_regimen_fiscal, sat_forma_pago=self.proveedor.sat_forma_pago,
            sat_metodo_pago=self.proveedor.sat_metodo_pago, codigo="ALF63", es_maquilero=True)
        hoy = date.today()
        self.sm = {
            "op": self._sm("SM-00003", total_piezas=Decimal("20"), total=Decimal("200"),
                           fecha_compromiso=hoy + timedelta(days=5)),
            "ob": self._sm("SM-00001", op=None, ob=self.ordenes[("ob", "foto")], centro_confeccion=otro,
                           total_piezas=Decimal("5"), total=Decimal("900"), fecha_envio=hoy - timedelta(days=2)),
            "or": self._sm("SM-00010", op=None, orden_r=self.ordenes[("or", "vivo")],
                           total_piezas=Decimal("20"), total=Decimal("50"), fecha_compromiso=hoy),
            "op2": self._sm("SM-00002", estatus=SalidaMaquila.Estatus.RECIBIDA, total_piezas=Decimal("7.5"),
                            total=Decimal("75"), fecha_envio=hoy - timedelta(days=1)),
        }
        almacen = Almacen.objects.filter(empresa=self.empresa).first()
        for sm, folio in ((self.sm["op2"], "RC-00002"), (self.sm["ob"], "RC-00001")):
            Recepcion.objects.create(empresa=self.empresa, sucursal=self.sucursal, almacen=almacen,
                                     usuario=self.usuario, folio=folio, fecha_recepcion=timezone.now(),
                                     salida_maquila=sm)

    @staticmethod
    def _valor(fila, nombre):
        if nombre == "origen":
            return fila["origen_folio"]
        if nombre in ("total_piezas", "total"):
            return float(fila[nombre]) if fila.get(nombre) is not None else None
        return _clave_collation(fila[nombre])

    def test_cada_columna_ordena_como_la_tabla(self):
        filas = self._get(self.URL)
        for nombre in self.NOMBRES:
            for termino in (nombre, f"-{nombre}"):
                with self.subTest(ordering=termino):
                    self.assertEqual(self._ids(self.URL, ordering=termino),
                                     _orden_esperado(filas, [termino], self._valor))
        terminos = ["-total_piezas", "fecha_envio"]
        self.assertEqual(self._ids(self.URL, ordering=",".join(terminos)),
                         _orden_esperado(filas, terminos, self._valor))
        pagina = self._get(self.URL, ordering="-total", limit=2, offset=1)
        self.assertEqual([f["id"] for f in pagina["results"]], _orden_esperado(filas, ["-total"], self._valor)[1:3])

    def test_total_sin_permiso_de_costos_es_400(self):
        self.assertNotIn("total", self._get(self.URL, user=self.lector)[0])
        for valor in ("total", "-total", "folio,-total"):
            with self.subTest(ordering=valor):
                cuerpo = self._get(self.URL, user=self.lector, esperado=400, ordering=valor)
                self.assertIn("R-PRODUCCION-COSTOS", cuerpo["ordering"][0])
        self._get(self.URL, user=self.lector, ordering="-total_piezas")

    def test_detalles_y_nombres_desconocidos_son_400(self):
        for valor in ("detalles", "-detalles", "folio_display", "usuario_nombre", "id", "noexiste"):
            with self.subTest(ordering=valor):
                self.assertIn("ordering", self._get(self.URL, esperado=400, ordering=valor))
        self.assertIn("parametros", self._get(self.URL, esperado=400, foo="1"))
        self._get(self.URL, origen="OP", op=self.op_real.pk, centro_confeccion=self.proveedor.pk, estatus="ENVIADA",
                  search="SM", ordering="folio", limit=5, offset=0, format="json")
        resp = self._c().get(f"{self.BASE}{self.URL}{self.sm['op'].pk}/", {"foo": "1", "ordering": "x"})
        self.assertEqual(resp.status_code, 200, resp.content[:300])

    def test_filtros_de_origen_no_enteros_son_400(self):
        # #1780: ``isdigit()`` aceptaba dígitos no ASCII: ``²`` daba 500 en ``int()`` y
        # ``٣`` filtraba como ``3``. Ahora ``entero_param``: el 400 de los demás filtros.
        for param in ("op", "ob", "orden_r", "centro_confeccion"):
            for valor in ("²", "٣", "５", "abc", "1.5", "-1", "1_0", "+1"):
                with self.subTest(param=param, valor=valor):
                    self.assertEqual(self._get(self.URL, esperado=400, **{param: valor}),
                                     {param: ["Debe ser un entero válido."]})
            with self.subTest(resumen=param):
                self.assertEqual(self._get(f"{self.URL}resumen/", esperado=400, **{param: "²"}),
                                 {param: ["Debe ser un entero válido."]})
        # Un entero ASCII sigue filtrando; vacío o solo espacios, como ausente.
        self.assertEqual(self._ids(self.URL, ob=self.ordenes[("ob", "foto")].pk), [self.sm["ob"].pk])
        for vacio in ("", " "):
            with self.subTest(vacio=vacio):
                self.assertEqual(self._ids(self.URL, op=vacio), self._ids(self.URL))

    def test_sin_ordering_ni_limit_responde_lo_de_siempre(self):
        filas = self._get(self.URL)
        self.assertIsInstance(filas, list)
        self.assertEqual([f["id"] for f in filas], sorted((s.pk for s in self.sm.values()), reverse=True))
        # ``SalidasMaquilaSection``: uno de ``op``/``ob``/``orden_r``, sin ``limit``: arreglo plano.
        for param, sm in (("op", "op"), ("ob", "ob"), ("orden_r", "or")):
            with self.subTest(param=param):
                origen = {"op": self.op_real.pk, "ob": self.ordenes[("ob", "foto")].pk,
                          "orden_r": self.ordenes[("or", "vivo")].pk}[param]
                respuesta = self._get(self.URL, **{param: origen})
                self.assertIsInstance(respuesta, list)
                self.assertIn(self.sm[sm].pk, [f["id"] for f in respuesta])
        self.assertEqual(self._una_consulta(self.URL, ordering="origen"), self._una_consulta(self.URL))
        self.assertEqual(self._una_consulta(self.URL, ordering="-recepcion_folio"), self._una_consulta(self.URL))


_sin_pruebas_heredadas(SalidasMaquilaOrdenamientoEC1063Tests, ModoServidorPantallasProduccionEC1046Tests)


class ListaOpModoServidorEC1063Tests(_DetallesOrdenesEC880Base):
    """EC-1063: la lista de OP en modo servidor: ``estatus_op`` con varios valores
    (inexistente → 400), ``search`` (folio, folios de sus pedidos, centro),
    ``?ordering=`` por las columnas de la tabla con desempate ``-pk`` (la PK es
    ``op_id``) y listado estricto que acepta ``page``/``page_size``/``kpi``. Sin
    parámetros nuevos, la respuesta de siempre (TimeTracking, el selector de OP de
    SM y la lista los piden sin parámetros)."""

    URL = "/api/v1/produccion/orden-produccion/"
    NOMBRES = ["folio_op", "pedido", "centro_confeccion", "fecha_pedido", "fecha_vence", "cantidad_total",
               "ruta_critica", "fecha_inicio", "fecha_fin", "estatus_op", "prioridad", "pedido__folio",
               "sucursal__nombre"]

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from terceros.models import Proveedor
        cls.norte = Sucursal.objects.create(empresa=cls.empresa, codigo="E63P", nombre="Norte")
        sat = dict(
            moneda=cls.moneda,
            sat_regimen_fiscal=SatRegimenFiscal.objects.get_or_create(codigo="601", defaults={"descripcion": "G"})[0],
            sat_forma_pago=SatFormaPago.objects.get_or_create(codigo="03", defaults={"descripcion": "T"})[0],
            sat_metodo_pago=SatMetodoPago.objects.get_or_create(codigo="PUE", defaults={"descripcion": "P"})[0],
        )
        zeta = Proveedor.objects.create(empresa=cls.empresa, codigo="Z63P", nombre="Zeta Confección", **sat)
        alfa = Proveedor.objects.create(empresa=cls.empresa, codigo="A63P", nombre="Alfa Confección", **sat)
        zona = timezone.get_current_timezone()
        cls.pa, cls.pb, cls.sin_folio = cls._pedido(), cls._pedido(), cls._pedido()
        Pedido.objects.filter(pk=cls.pa.pk).update(folio="P-00002-2026", clasificacion="A",
                                                   fecha_clasificacion=date(2026, 1, 10),
                                                   created_at=datetime(2026, 1, 5, 23, 30, tzinfo=zona))
        Pedido.objects.filter(pk=cls.pb.pk).update(folio="P-00001-2026", clasificacion="C",
                                                   fecha_clasificacion=date(2026, 1, 2))
        Pedido.objects.filter(pk=cls.sin_folio.pk).update(folio="")
        comun = {"empresa": cls.empresa}
        unidad = UnidadMedida.objects.create(clave="PZ63", nombre="Pieza")
        bom = ListaMaterialBom.objects.create(empresa=cls.empresa)
        cls.op_a = OrdenProduccion.objects.create(folio_op="2026-OP-00005", pedido=cls.pa, centro_confeccion=alfa,
                                                  estatus_op=5, prioridad=3, sucursal=cls.sucursal,
                                                  fecha_fin=datetime(2026, 3, 1, tzinfo=zona), **comun)
        # Sin pedido principal: sólo ligado a pB (no ordena por ese folio).
        cls.op_b = OrdenProduccion.objects.create(folio_op="2026-OP-00010", estatus_op=7, sucursal=cls.norte,
                                                  **comun)
        OrdenProduccionPedido.objects.create(op=cls.op_b, pedido=cls.pb)
        cls.op_c = OrdenProduccion.objects.create(folio_op="2026-OP-00002", pedido=cls.pb, centro_confeccion=zeta,
                                                  estatus_op=6, sucursal=cls.sucursal, **comun)
        cls.op_d = OrdenProduccion.objects.create(folio_op="2026-OP-00020", pedido=cls.sin_folio, estatus_op=1,
                                                  prioridad=2, sucursal=cls.norte, **comun)
        for op, cantidad in ((cls.op_a, "3"), (cls.op_c, "10"), (cls.op_d, "3")):
            OrdenProduccionDetalle.objects.create(op=op, bom=bom, cantidad=Decimal(cantidad), unidad=unidad)
        OrdenProduccionRutaCritica.objects.create(op=cls.op_a, kit_completo=True, fecha_trazo=date(2026, 2, 1),
                                                  corte_recibido=True)
        # Corte con cantidad 0 no cuenta como completo.
        OrdenProduccionRutaCritica.objects.create(op=cls.op_b, fecha_liberacion_paquete_tecnico=date(2026, 2, 1),
                                                  fecha_real_corte=date(2026, 2, 2), cantidad_real_corte=Decimal("0"))
        OrdenProduccionRutaCritica.objects.create(op=cls.op_d, fecha_real_corte=date(2026, 2, 2),
                                                  cantidad_real_corte=Decimal("4"), kit_completo=True)
        for n, op in enumerate((cls.op, cls.op_a, cls.op_b, cls.op_c, cls.op_d)):
            OrdenProduccion.objects.filter(pk=op.pk).update(fecha_inicio=datetime(2026, 2, 1 + (n * 2) % 5, 9,
                                                                                   tzinfo=zona))
        OrdenProduccion.objects.create(folio_op="2026-OP-09999", activo=False, sucursal=cls.sucursal, **comun)
        otra = Empresa.objects.create(codigo="ec1063op", razon_social="Otra OP")
        OrdenProduccion.objects.create(folio_op="2026-OP-00001", empresa=otra,
                                       sucursal=Sucursal.objects.create(empresa=otra, codigo="O63P", nombre="O"))

    def _get(self, esperado=200, **params):
        resp = self.client.get(self.URL, params)
        self.assertEqual(resp.status_code, esperado, (params, resp.content[:400]))
        return resp.json()

    def _ids(self, respuesta):
        filas = respuesta["results"] if isinstance(respuesta, dict) else respuesta
        return [f["op_id"] for f in filas]

    def _valor(self, fila, nombre):
        if nombre == "pedido":
            return _clave_natural(fila["pedido_folio"] or f"Pedido #{fila['pedido']}") if fila["pedido"] else None
        if nombre == "pedido__folio":
            return _clave_collation(fila["pedido_folio"])
        if nombre == "centro_confeccion":
            return _clave_collation((fila["centro_confeccion"] or {}).get("nombre") or "Interno")
        if nombre == "ruta_critica":
            return sum(1 for etapa in fila["ruta_critica"].values() if etapa == "completo")
        if nombre == "sucursal__nombre":
            return {self.sucursal.pk: "Matriz", self.norte.pk: "Norte"}[fila["sucursal"]]
        if nombre == "cantidad_total":
            return float(fila["cantidad_total"])
        return fila[nombre]

    def test_cada_columna_ordena_como_la_tabla_con_desempate_por_pk(self):
        filas = self._get()
        self.assertGreater(len({self._valor(f, "ruta_critica") for f in filas}), 2)
        for nombre in self.NOMBRES:
            for termino in (nombre, f"-{nombre}"):
                with self.subTest(ordering=termino):
                    self.assertEqual(self._ids(self._get(ordering=termino)),
                                     _orden_esperado(filas, [termino], self._valor, desempate="op_id"))
        terminos = ["-ruta_critica", "centro_confeccion"]
        self.assertEqual(self._ids(self._get(ordering=",".join(terminos))),
                         _orden_esperado(filas, terminos, self._valor, desempate="op_id"))

    def test_varios_estatus_busqueda_y_paginas(self):
        filas = self._get()
        for valor, estatus in (("5,7", {5, 7}), ("1,2,3,4,6", {1, 2, 3, 4, 6}), ("6", {6})):
            with self.subTest(estatus_op=valor):
                self.assertEqual(self._ids(self._get(estatus_op=valor)),
                                 [f["op_id"] for f in filas if f["estatus_op"] in estatus])
        pagina = self._get(estatus_op="1,2,3,4,6", ordering="-cantidad_total", page=1, page_size=2)
        self.assertEqual(set(pagina), {"count", "next", "previous", "results"})
        en_curso = [f for f in filas if f["estatus_op"] in {1, 2, 3, 4, 6}]
        self.assertEqual(pagina["count"], len(en_curso))
        self.assertEqual(self._ids(pagina),
                         _orden_esperado(en_curso, ["-cantidad_total"], self._valor, desempate="op_id")[:2])
        # Folio de la OP, folio de cualquiera de sus pedidos (también el no principal) y centro.
        for texto, esperado in (("op-00005", {self.op_a.pk}), ("p-00001", {self.op_b.pk, self.op_c.pk}),
                                ("zeta conf", {self.op_c.pk}), ("2026-02", set())):
            with self.subTest(search=texto):
                self.assertEqual(set(self._ids(self._get(search=texto))), esperado)
        self.assertEqual(self._ids(self._get(search="2026-OP", page_size=200)),
                         [f["op_id"] for f in filas if "2026-OP" in f["folio_op"]])

    def test_estricto_y_nombres_fuera_de_la_lista_blanca(self):
        for valor in ("get_estatus_op_display", "id", "op_id", "noexiste", "centro_confeccion__nombre",
                      "--folio_op"):  # #1782
            with self.subTest(ordering=valor):
                self.assertIn("ordering", self._get(esperado=400, ordering=valor))
        for params in ({"foo": "1"}, {"limit": "5"}, {"estatus": "1"}):
            with self.subTest(**params):
                self.assertIn("parametros", self._get(esperado=400, **params))
        self._get(estatus_op="5", sucursal=self.sucursal.pk, pedido=self.pa.pk, fecha_desde="2020-01-01",
                  fecha_hasta="2030-01-01", kpi="terminadas", search="OP", ordering="-ruta_critica", page=1,
                  page_size=5, format="json")
        resp = self.client.get(f"{self.URL}{self.op_a.pk}/", {"foo": "1", "ordering": "x"})
        self.assertEqual(resp.status_code, 200, resp.content[:300])

    def test_sin_parametros_nuevos_la_respuesta_de_siempre(self):
        filas = self._get()
        self.assertIsInstance(filas, list)
        esperado = list(OrdenProduccion.objects.filter(empresa=self.empresa, activo=True)
                        .order_by("-fecha_inicio", "-op_id").values_list("op_id", flat=True))
        self.assertEqual(self._ids(filas), esperado)
        # Las llamadas del dashboard (rama de EC-1047).
        recientes = self._get(page=1, page_size=5)
        self.assertEqual(recientes["count"], len(esperado))
        self.assertEqual(self._ids(recientes), esperado[:5])
        detenidas = self._get(estatus_op=6, page=1, page_size=200)
        self.assertEqual(self._ids(detenidas), [self.op_c.pk])

    def test_resumen_con_cada_filtro_del_listado(self):
        for params in ({"sucursal": self.norte.pk}, {"pedido": self.pb.pk}, {"fecha_desde": "2020-01-01"},
                       {"kpi": "terminadas"}, {"search": "p-00001"}, {"search": "zeta"}):
            with self.subTest(**params):
                resumen = self.client.get(f"{self.URL}resumen/", params)
                self.assertEqual(resumen.status_code, 200, resumen.content[:300])
                self.assertEqual(resumen.json()["total"]["ordenes"], len(self._get(**params)))
        for extra in ({"estatus_op": "5"}, {"ordering": "folio_op"}, {"page": "1"}):
            self.assertEqual(self.client.get(f"{self.URL}resumen/", extra).status_code, 400)

    def test_paridad_sql_de_la_ruta_critica(self):
        from produccion.api.serializers import estado_ruta_critica, etapas_completas_ruta_critica_sql
        ops = OrdenProduccion.objects.filter(empresa=self.empresa).select_related("ruta_critica").annotate(
            n=etapas_completas_ruta_critica_sql())
        for op in ops:
            with self.subTest(op=op.folio_op):
                ruta = getattr(op, "ruta_critica", None) if hasattr(op, "ruta_critica") else None
                self.assertEqual(op.n, sum(1 for v in estado_ruta_critica(ruta).values() if v == "completo"))
        # EC-1130: op_b solo tenía el paquete técnico (y un corte en 0): ya no suma.
        self.assertEqual({op.n for op in ops}, {0, 2, 3})

    def test_semaforo_sin_etapa_de_desarrollo(self):
        """EC-1130: el listado publica 4 etapas; el paquete técnico no cuenta."""
        fila = next(f for f in self._get() if f["op_id"] == self.op_b.pk)
        self.assertEqual(set(fila["ruta_critica"]), {"telas_avios", "trazo", "corte", "produccion"})
        self.assertNotIn("completo", fila["ruta_critica"].values())

    def test_consultas_constantes_al_ordenar(self):
        def contar(**params):
            with CaptureQueriesContext(connection) as ctx:
                self._get(**params)
            return len(ctx.captured_queries)
        sin_orden = contar()
        for nombre in ("pedido", "centro_confeccion", "fecha_vence", "ruta_critica", "cantidad_total"):
            with self.subTest(ordering=nombre):
                self.assertEqual(contar(ordering=nombre), sin_orden)


class ArreglosRevisionEC1063Tests(PedidosEspecialesOrdenamientoYClientesEC1063Tests):
    """EC-1063, revisión: cada ``resumen/`` (y ``resumen-estatus/`` de pre-órdenes)
    acepta los filtros de su listado salvo el de estatus/pestaña y da el mismo total;
    ``?origen=`` sólo se valida en el listado y sus resúmenes; pedidos especiales mide
    ``atrasado`` contra un solo instante por petición."""

    def _total(self, url, clave, **params):
        return self._get(url, **params)["total"][clave]

    def test_resumen_de_pedidos_especiales_con_cada_filtro_del_listado(self):
        for params in ({"cliente_nombre": "Álvarez"}, {"clasificacion": "C,A"}, {"atrasado": "true"},
                       {"atrasado": "false"}, {"siguiente_paso": "sku,op"}, {"search": "P-0"},
                       {"fecha_confirmacion_mes": timezone.localdate().strftime("%Y-%m")}):
            with self.subTest(**params):
                self.assertEqual(self._get(f"{self.URL}resumen/", **params)["pedidos"],
                                 len(self._get(self.URL, **params)))
        self.assertIn("parametros", self._get(f"{self.URL}resumen/", esperado=400, completo="true"))

    def test_resumen_estatus_de_pre_ordenes_con_cada_filtro_del_listado(self):
        from produccion.models import PreOrdenProduccion
        pre = PreOrdenProduccion.objects.create(empresa=self.empresa, sucursal=self.sucursal, origen="resurtido",
                                                estatus="pendiente_aceptar")
        for params in ({"origen": "resurtido"}, {"origen": "pedido"}, {"pedido": self.p["validar"].pk},
                       {"search": "Resurtido"}):
            with self.subTest(**params):
                self.assertEqual(self._total("pre-ordenes/resumen-estatus/", "pre_ordenes", **params),
                                 len(self._get("pre-ordenes/", **params)))
        self.assertIn("parametros", self._get("pre-ordenes/resumen-estatus/", esperado=400, urgente="true"))
        # ``?origen=`` inválido: 400 en el listado y ``resumen-estatus/``, ignorado en detalle y acciones.
        for url in ("pre-ordenes/", "pre-ordenes/resumen-estatus/"):
            self._get(url, esperado=400, origen="x")
        self.assertEqual(self._get(f"pre-ordenes/{pre.pk}/", origen="x")["id"], pre.pk)
        self._get(f"pre-ordenes/{pre.pk}/historial/", origen="x")
        resp = self._c().post(f"{self.BASE}pre-ordenes/{pre.pk}/aceptar/?origen=x", {}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        self.assertEqual((resp.json()["id"], resp.json()["estatus"]), (pre.pk, "en_compra"))

    def test_resumen_de_sm_con_cada_filtro_del_listado(self):
        sm = self._sm("SM-06301")
        for params in ({"origen": "OP"}, {"origen": "OB"}, {"op": self.op_real.pk},
                       {"centro_confeccion": self.proveedor.pk}, {"search": "06301"}):
            with self.subTest(**params):
                self.assertEqual(self._total("salidas-maquila/resumen/", "salidas", **params),
                                 len(self._get("salidas-maquila/", **params)))
        self.assertTrue(sm.pk)

    def test_atrasado_con_un_solo_instante_por_peticion(self):
        """El reloj avanza una hora en cada lectura: filtro, orden y fila coinciden igual."""
        from itertools import count
        from unittest import mock
        casi = self._especial(horas=23, cliente="Límite")
        Pedido.objects.filter(pk=casi.pk).update(created_at=timezone.now() - timedelta(hours=23, minutes=30))
        base = timezone.now()
        pasos = count()
        with mock.patch("django.utils.timezone.now", side_effect=lambda: base + timedelta(hours=next(pasos))):
            filas = self._get(self.URL, ordering="-atrasado")
            no_atrasados = self._get(self.URL, atrasado="false", ordering="-atrasado,folio")
        marcados = [f["atrasado"] for f in filas]
        self.assertEqual(marcados, sorted(marcados, reverse=True))
        fila = next(f for f in filas if f["id"] == casi.pk)
        self.assertEqual(fila["atrasado"], fila["horas_en_produccion"] >= 24)
        self.assertTrue(all(not f["atrasado"] for f in no_atrasados))


_sin_pruebas_heredadas(ArreglosRevisionEC1063Tests, PedidosEspecialesOrdenamientoYClientesEC1063Tests)


class FiltrosFechasOpEC1068Tests(ListaOpModoServidorEC1063Tests):
    """EC-1068: ``fecha_inicio_desde``/``_hasta`` y ``fecha_fin_desde``/``_hasta`` en
    la lista de OP y su ``resumen/``, con el helper de OB/OR/OCM (``rango_fechas``):
    día local inclusivo, inválida o rango invertido → 400 y, con un filtro de fin,
    fuera las OP sin ``fecha_fin`` (no terminadas)."""

    PARAMS = {
        "fecha_inicio": ("fecha_inicio_desde", "fecha_inicio_hasta"),
        "fecha_fin": ("fecha_fin_desde", "fecha_fin_hasta"),
    }

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        zona = timezone.get_current_timezone()
        # 23:30 de México ya es el día siguiente en UTC: cuenta el día local.
        OrdenProduccion.objects.filter(pk=cls.op_b.pk).update(fecha_inicio=datetime(2026, 2, 5, 23, 30, tzinfo=zona))
        OrdenProduccion.objects.filter(pk=cls.op_c.pk).update(fecha_fin=datetime(2026, 3, 1, 23, 30, tzinfo=zona))
        OrdenProduccion.objects.filter(pk=cls.op_d.pk).update(fecha_fin=datetime(2026, 3, 5, 0, 30, tzinfo=zona))

    def _dia(self, fila, campo):
        from django.utils.dateparse import parse_datetime
        return timezone.localtime(parse_datetime(fila[campo])).date() if fila[campo] else None

    def _esperado(self, filas, campo, desde=None, hasta=None):
        return [f["op_id"] for f in filas if self._dia(f, campo) is not None
                and (desde is None or self._dia(f, campo) >= desde)
                and (hasta is None or self._dia(f, campo) <= hasta)]

    def _casos(self):
        return {
            "fecha_inicio": [(date(2026, 2, 3), None), (None, date(2026, 2, 3)), (date(2026, 2, 3), date(2026, 2, 3)),
                             (date(2026, 2, 2), date(2026, 2, 4)), (date(2026, 2, 5), date(2026, 2, 5))],
            "fecha_fin": [(date(2026, 3, 1), None), (None, date(2026, 3, 1)), (date(2026, 3, 1), date(2026, 3, 1)),
                          (date(2026, 3, 2), date(2026, 3, 5)), (date(2000, 1, 1), None), (None, date(2100, 1, 1))],
        }

    def _params(self, campo, desde, hasta):
        nombre_desde, nombre_hasta = self.PARAMS[campo]
        return {k: v.isoformat() for k, v in ((nombre_desde, desde), (nombre_hasta, hasta)) if v}

    def test_limites_inclusivos_por_dia_local_y_sin_nulos(self):
        filas = self._get()
        self.assertIn(None, [f["fecha_fin"] for f in filas])
        for campo, casos in self._casos().items():
            for desde, hasta in casos:
                params = self._params(campo, desde, hasta)
                with self.subTest(**params):
                    esperado = self._esperado(filas, campo, desde, hasta)
                    self.assertEqual(self._ids(self._get(**params)), esperado)
                    resumen = self.client.get(f"{self.URL}resumen/", params)
                    self.assertEqual(resumen.status_code, 200, resumen.content[:300])
                    self.assertEqual(resumen.json()["total"]["ordenes"], len(esperado))
        # Bordes del día local: 23:30 del 5 de febrero y del 1 de marzo (ya otro día en UTC).
        self.assertEqual(self._ids(self._get(fecha_inicio_desde="2026-02-05", fecha_inicio_hasta="2026-02-05")),
                         [self.op_b.pk])
        self.assertEqual(set(self._ids(self._get(fecha_fin_hasta="2026-03-01"))), {self.op_a.pk, self.op_c.pk})
        self.assertEqual(self._ids(self._get(fecha_fin_desde="2026-03-02")), [self.op_d.pk])
        # Con un filtro de fin, las OP sin ``fecha_fin`` quedan fuera.
        self.assertEqual(set(self._ids(self._get(fecha_fin_desde="2000-01-01"))),
                         {f["op_id"] for f in filas if f["fecha_fin"]})

    def test_invalidas_y_rango_invertido_400(self):
        for url in (self.URL, f"{self.URL}resumen/"):
            for campo, (nombre_desde, nombre_hasta) in self.PARAMS.items():
                for nombre in (nombre_desde, nombre_hasta):
                    for valor in ("2026-02-30", "01/02/2026", "abc", "2026-02"):
                        with self.subTest(url=url, **{nombre: valor}):
                            resp = self.client.get(url, {nombre: valor})
                            self.assertEqual(resp.status_code, 400, resp.content[:300])
                            self.assertIn(nombre, resp.json())
                with self.subTest(url=url, campo=campo, invertido=True):
                    resp = self.client.get(url, {nombre_desde: "2026-02-04", nombre_hasta: "2026-02-03"})
                    self.assertEqual(resp.status_code, 400, resp.content[:300])
                    self.assertIn(nombre_desde, resp.json())

    def test_combinados_con_estatus_busqueda_y_paginas(self):
        filas = self._get()
        en_curso = [f for f in filas if f["estatus_op"] in {1, 2, 3, 4, 6}]
        esperado = self._esperado(en_curso, "fecha_inicio", date(2026, 2, 2))
        self.assertTrue(esperado)
        self.assertEqual(self._ids(self._get(estatus_op="1,2,3,4,6", fecha_inicio_desde="2026-02-02")), esperado)
        pagina = self._get(estatus_op="1,2,3,4,6", fecha_inicio_desde="2026-02-02", page=1, page_size=1)
        self.assertEqual((pagina["count"], self._ids(pagina)), (len(esperado), esperado[:1]))
        self.assertEqual(self._ids(self._get(search="2026-OP", fecha_fin_hasta="2026-03-01")),
                         self._esperado([f for f in filas if "2026-OP" in f["folio_op"]], "fecha_fin",
                                        hasta=date(2026, 3, 1)))
        self.assertEqual(self._ids(self._get(estatus_op="6", fecha_fin_desde="2026-03-01",
                                             fecha_inicio_hasta="2026-02-02")), [self.op_c.pk])
        resumen = self.client.get(f"{self.URL}resumen/", {"search": "2026-OP", "fecha_inicio_desde": "2026-02-02",
                                                          "fecha_fin_hasta": "2026-03-05"})
        self.assertEqual(resumen.json()["total"]["ordenes"],
                         len(self._get(search="2026-OP", fecha_inicio_desde="2026-02-02", fecha_fin_hasta="2026-03-05")))

    def test_vacios_igual_que_sin_parametros_y_mismas_consultas(self):
        sin = self.client.get(self.URL)
        vacios = {n: "" for par in self.PARAMS.values() for n in par}
        self.assertEqual(self.client.get(self.URL, vacios).content, sin.content)
        self.assertEqual(self.client.get(f"{self.URL}resumen/", vacios).content,
                         self.client.get(f"{self.URL}resumen/").content)

        def contar(**params):
            with CaptureQueriesContext(connection) as ctx:
                self._get(**params)
            return len(ctx.captured_queries)
        self.assertEqual(contar(fecha_inicio_desde="2026-02-01", fecha_fin_hasta="2026-03-05"), contar())


    def test_patch_no_cambia_fecha_fin_y_estatus_la_sella(self):
        """EC-1068, revisión: ``fecha_fin`` es de solo lectura en el PATCH (como OR/OCM,
        #1138); la sigue sellando la transición a Completado de ``estatus/``."""
        OrdenProduccion.objects.filter(pk=self.op_d.pk).update(fecha_fin=None, estatus_op=4)
        resp = self.client.patch(f"{self.URL}{self.op_d.pk}/", {"fecha_fin": "2026-03-01T00:00:00Z", "prioridad": 7},
                                 format="json")
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        self.op_d.refresh_from_db()
        self.assertEqual((self.op_d.fecha_fin, self.op_d.prioridad), (None, 7))
        self.assertNotIn(self.op_d.pk, self._ids(self._get(fecha_fin_desde="2026-03-01")))
        antes = timezone.now()
        resp = self.client.post(f"{self.URL}{self.op_d.pk}/estatus/", {"estatus_op": 5}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        self.op_d.refresh_from_db()
        self.assertEqual(self.op_d.estatus_op, 5)
        self.assertIsNotNone(self.op_d.fecha_fin)
        self.assertGreaterEqual(self.op_d.fecha_fin, antes)
        hoy = timezone.localdate().isoformat()
        self.assertIn(self.op_d.pk, self._ids(self._get(fecha_fin_desde=hoy, fecha_fin_hasta=hoy)))


_sin_pruebas_heredadas(FiltrosFechasOpEC1068Tests, ListaOpModoServidorEC1063Tests)


class TallasEnOrdenCanonicoProduccionTests(TestCase):
    """EC-1080: los renglones por talla de OP, OB, OR, OCM y SM (y los onboarding de OP
    y OB) salen por línea, en el orden de captura, y dentro de cada una con las tallas
    de chica a grande, no por ``id``. ``CES`` (desconocida) va tras las conocidas y un
    renglón sin talla al final. Solo cambia el orden: mismas filas, mismos ``id``."""

    CAPTURA = ["G", "CES", "CH", "2XCH", "M"]
    CANONICO = ["2XCH", "CH", "M", "G", "CES"]

    @classmethod
    def setUpTestData(cls):
        from terceros.models import Proveedor

        cls.empresa = Empresa.objects.create(codigo="ord-prod", razon_social="Orden Prod SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="OPR", nombre="Matriz")
        SerieFolio.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, tipo_documento="Salida a Maquila", serie="SM",
            relleno_ceros=5, separador="-",
        )
        cls.usuario = Usuario.objects.create(
            username="ord-prod", email="ord-prod@acme.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.maquilero = Proveedor.objects.create(
            empresa=cls.empresa, nombre="Maquila SA", es_maquilero=True, moneda=moneda,
            sat_regimen_fiscal=SatRegimenFiscal.objects.get_or_create(
                codigo="601", defaults={"descripcion": "General de Ley"})[0],
            sat_forma_pago=SatFormaPago.objects.get_or_create(codigo="03", defaults={"descripcion": "Transf."})[0],
            sat_metodo_pago=SatMetodoPago.objects.get_or_create(codigo="PUE", defaults={"descripcion": "PUE"})[0],
        )
        cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente")
        cls.tallas = {n: Talla.objects.get_or_create(nombre=n)[0] for n in cls.CAPTURA}
        azul = Color.objects.create(nombre="Azul", codigo="AZL", codigo_hex="#00F")
        rojo = Color.objects.create(nombre="Rojo", codigo="ROJ", codigo_hex="#F00")
        # B se captura primero en la OP y la SM aunque su producto y su línea son posteriores.
        prod_b = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Pantalón")
        prod_a = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Camisola")
        cls.pedido = Pedido.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, cliente=cliente, moneda=moneda,
            persona_pagos="Pagos", correo_facturas="p@acme.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03", fecha_confirmacion=timezone.now(),
            programacion_conf={"programaciones": [{"destino": "BORDADO", "cantidad": 100}]},
        )
        # Línea 2 capturada antes que la 1 en las órdenes (ids de renglón intercalados).
        cls.linea_a = PedidoDetalle.objects.create(pedido=cls.pedido, producto=prod_a, color=azul)
        cls.linea_b = PedidoDetalle.objects.create(pedido=cls.pedido, producto=prod_b, color=rojo)
        for linea in (cls.linea_b, cls.linea_a):
            for n in cls.CAPTURA:
                PedidoDetalleTalla.objects.create(
                    pedido_detalle=linea, talla=cls.tallas[n], cantidad=1, lleva_bordado=True,
                )

        comun = dict(empresa=cls.empresa, sucursal=cls.sucursal, pedido=cls.pedido)
        cls.ob = OrdenesBordado.objects.create(folio_bordado="OB-ORD", proveedor=cls.maquilero, **comun)
        cls.orr = OrdenesReflejante.objects.create(folio_reflejante="OR-ORD", **comun)
        cls.ocm = OrdenesCorteManga.objects.create(folio_ocm="OCM-ORD", **comun)
        # Renglones intercalados entre líneas y en desorden de talla; uno sin talla.
        captura = [(cls.linea_b, n) for n in cls.CAPTURA] + [(cls.linea_a, n) for n in cls.CAPTURA]
        captura = captura[::2] + [(cls.linea_a, None)] + captura[1::2]
        for linea, n in captura:
            t = cls.tallas[n] if n else None
            OrdenBordadoDetalle.objects.create(ob=cls.ob, pedido_detalle=linea, talla=t, cantidad=1)
            OrdenReflejanteDetalle.objects.create(orden_r=cls.orr, pedido_detalle=linea, talla=t, cantidad=1)
            OrdenCorteMangaDetalle.objects.create(ocm=cls.ocm, pedido_detalle=linea, talla=t, cantidad=1)
        # Por ``pedido_detalle_id`` (A se creó antes que B) y talla.
        cls.esperado_ot = [(cls.linea_a.pk, n) for n in cls.CANONICO + [None]] + [
            (cls.linea_b.pk, n) for n in cls.CANONICO
        ]

        # OP: renglones de variantes de B (rojo) y A (azul), capturados intercalados.
        unidad = UnidadMedida.objects.create(clave="PZA-ORD", nombre="Pieza")
        cls.op = OrdenProduccion.objects.create(
            folio_op="OP-ORD", centro_confeccion=cls.maquilero, costo_maquila_unitario=Decimal("10"),
            empresa=cls.empresa, sucursal=cls.sucursal,
        )
        variantes = {}
        for prod, color in ((prod_b, rojo), (prod_a, azul)):
            for n in cls.CAPTURA:
                variantes[(prod.pk, n)] = ProductoVariante.objects.create(
                    producto=prod, empresa=cls.empresa, color=color, talla=cls.tallas[n],
                    sku=f"{prod.nombre[:3]}{color.codigo}{n}", precio_base="1",
                )
        for i, n in enumerate(cls.CAPTURA):
            for prod in (prod_b, prod_a):
                OrdenProduccionDetalle.objects.create(
                    op=cls.op, bom=ListaMaterialBom.objects.create(empresa=cls.empresa),
                    cantidad=Decimal("1"), unidad=unidad, producto_variante=variantes[(prod.pk, n)],
                )
        # Primera aparición: B (rojo) y luego A (azul).
        cls.esperado_op = [("Pantalón", n) for n in cls.CANONICO] + [("Camisola", n) for n in cls.CANONICO]

    def _get(self, url):
        client = APIClient()
        client.force_authenticate(self.usuario)
        resp = client.get(url)
        self.assertEqual(resp.status_code, 200, getattr(resp, "data", resp))
        return resp.json()

    def _nombre(self, talla_id):
        return next((n for n, t in self.tallas.items() if t.pk == talla_id), None)

    def test_ob_or_ocm_detalle(self):
        for url, orden in (("orden-bordado", self.ob), ("orden-reflejante", self.orr),
                           ("orden-corte-manga", self.ocm)):
            with self.subTest(url=url):
                datos = self._get(f"/api/v1/produccion/{url}/{orden.pk}/")
                self.assertEqual(
                    [(d["pedido_detalle"], self._nombre(d["talla"])) for d in datos["detalles"]], self.esperado_ot,
                )
        # ``resumen_avance.por_detalle`` de la OB, en el mismo orden que ``detalles``.
        datos = self._get(f"/api/v1/produccion/orden-bordado/{self.ob.pk}/")
        self.assertEqual(
            [r["orden_bordado_detalle_id"] for r in datos["resumen_avance"]["por_detalle"]],
            [d["id"] for d in datos["detalles"]],
        )

    def test_onboarding_de_ob(self):
        # Sin la OB del fixture, que ya cubre todas las piezas: el pedido vuelve a ofrecerse.
        OrdenBordadoDetalle.objects.filter(ob=self.ob).delete()
        datos = self._get("/api/v1/produccion/orden-bordado/onboarding/")
        (pedido,) = [p for p in datos["pedidos"] if p["id"] == self.pedido.pk]
        self.assertEqual(
            [(l["pedido_detalle_id"], l["talla_nombre"]) for l in pedido["detalles"]],
            [(self.linea_a.pk, n) for n in self.CANONICO] + [(self.linea_b.pk, n) for n in self.CANONICO],
        )

    def test_op_detalle_y_onboarding(self):
        datos = self._get(f"/api/v1/produccion/orden-produccion/{self.op.pk}/")
        self.assertEqual(
            [(d["producto_variante"]["producto_nombre"], d["producto_variante"]["talla_nombre"])
             for d in datos["orden_produccion_detalle"]],
            self.esperado_op,
        )
        datos = self._get(f"/api/v1/produccion/orden-produccion/onboarding/?op_id={self.op.pk}")
        self.assertEqual(
            [(p["nombre"], t["talla"]) for p in datos["productos"] for t in p["cantidades"]["tallas"]],
            self.esperado_op,
        )

    def test_salida_a_maquila(self):
        """La SM sigue la línea (orden de captura) y la talla de su renglón de OB."""
        client = APIClient()
        client.force_authenticate(self.usuario)
        renglones = list(OrdenBordadoDetalle.objects.filter(ob=self.ob).order_by("pk"))
        resp = client.post("/api/v1/produccion/salidas-maquila/", {
            "ob": self.ob.pk, "centro_confeccion": self.maquilero.pk,
            "detalles": [{"ob_detalle": d.pk, "cantidad": "1", "precio_unitario": "2"} for d in renglones],
        }, format="json")
        self.assertEqual(resp.status_code, 201, resp.data)
        por_ob = {d.pk: (d.pedido_detalle_id, self._nombre(d.talla_id)) for d in renglones}
        # Primera línea capturada en la SM: la de B.
        esperado = [(self.linea_b.pk, n) for n in self.CANONICO] + [
            (self.linea_a.pk, n) for n in self.CANONICO + [None]
        ]
        self.assertEqual([por_ob[d["ob_detalle"]] for d in resp.data["detalles"]], esperado)
        datos = self._get(f"/api/v1/produccion/salidas-maquila/{resp.data['id']}/")
        self.assertEqual([por_ob[d["ob_detalle"]] for d in datos["detalles"]], esperado)
        # Lo recibido se empata por ``id``: cada renglón conserva su cantidad.
        self.assertTrue(all(d["cantidad_pendiente"] == "1" for d in datos["detalles"]), datos["detalles"])

    def test_op_con_muestras_ordena_sin_leer_el_catalogo(self):
        """Renglones de muestra (``variante_produccion``): su talla viene en el prefetch, así
        que con la caché del orden fría no se suma la consulta al catálogo de tallas."""
        from django.core.cache import cache

        unidad = UnidadMedida.objects.get(clave="PZA-ORD")
        op = OrdenProduccion.objects.create(
            folio_op="OP-MUE", empresa=self.empresa, sucursal=self.sucursal,
        )
        for n in self.CAPTURA:
            vp = VarianteProductoProduccion.objects.create(
                empresa=self.empresa, pedido_detalle=self.linea_a, talla=self.tallas[n], sku=f"MP-ORD-{n}",
            )
            OrdenProduccionDetalle.objects.create(
                op=op, bom=ListaMaterialBom.objects.create(empresa=self.empresa),
                cantidad=Decimal("1"), unidad=unidad, variante_produccion=vp,
            )
        url = f"/api/v1/produccion/orden-produccion/{op.pk}/"

        def consultas():
            with CaptureQueriesContext(connection) as ctx:
                datos = self._get(url)
            return len(ctx), datos

        consultas()
        caliente, _ = consultas()
        cache.delete("catalogo:orden_tallas")
        fria, datos = consultas()
        self.assertEqual(fria, caliente)
        self.assertEqual([d["variante_produccion_sku"] for d in datos["orden_produccion_detalle"]],
                         [f"MP-ORD-{n}" for n in self.CANONICO])

    def _sin_leer_el_catalogo(self, url):
        """Datos del GET; con la caché del orden fría hace las mismas consultas que con
        ella caliente: la talla ya viene cargada y ordenar no lee el catálogo (#1828)."""
        from django.core.cache import cache

        def consultas():
            with CaptureQueriesContext(connection) as ctx:
                datos = self._get(url)
            return len(ctx), datos

        consultas()
        caliente, _ = consultas()
        cache.delete("catalogo:orden_tallas")
        fria, datos = consultas()
        self.assertEqual(fria, caliente, url)
        return datos

    def test_pre_orden_detalle(self):
        """#1828: ``detalles`` de la pre-orden por línea (producto y color, en el orden de
        captura) y, dentro, tallas de chica a grande. El renglón de compra sin variante no
        tiene talla: queda en su propio grupo, en su lugar. Mismos renglones."""
        from produccion.models import PreOrdenProduccion, PreOrdenProduccionDetalle

        pre = PreOrdenProduccion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, origen=PreOrdenProduccion.Origen.RESURTIDO,
        )
        variantes = {
            (v.producto.nombre, v.talla.nombre): v
            for v in ProductoVariante.objects.filter(empresa=self.empresa).select_related("producto", "talla")
        }
        hilo = Producto.objects.create(tipo=_tipo_producto(), empresa=self.empresa, nombre="Hilo")
        cantidades = {}
        for i, n in enumerate(self.CAPTURA):
            renglones = [{"producto_variante": variantes[(p, n)]} for p in ("Pantalón", "Camisola")]
            if i == 1:  # de compra, entre las tallas
                renglones.append({"producto": hilo, "tipo_linea": "compra"})
            for campos in renglones:
                cantidad = len(cantidades) + 1
                cantidades[PreOrdenProduccionDetalle.objects.create(pre_orden=pre, cantidad=cantidad, **campos).pk] = cantidad
        datos = self._sin_leer_el_catalogo(f"/api/v1/produccion/pre-ordenes/{pre.pk}/")
        por_sku = {v.sku: clave for clave, v in variantes.items()}
        self.assertEqual(
            [por_sku.get(d["sku"], (d["nombre"], d["talla_nombre"])) for d in datos["detalles"]],
            self.esperado_op + [("Hilo", None)],
        )
        self.assertEqual({d["id"]: d["cantidad"] for d in datos["detalles"]}, cantidades)

    def test_pedido_especial_y_consumo_por_talla(self):
        """#1828: el detalle del pedido especial (``detalles[].tallas``) y la matriz de
        ``consumo-por-talla`` (``tallas`` y las llaves de ``cantidad_por_talla``) van de
        chica a grande, no por ``id``."""
        pedido = Pedido.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, cliente=self.pedido.cliente, moneda=self.pedido.moneda,
            persona_pagos="Pagos", correo_facturas="p@acme.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03", clasificacion="B", fecha_confirmacion=timezone.now(),
        )
        bata = PedidoDetalle.objects.create(pedido=pedido, producto_nombre_externo="Bata", color=self.linea_a.color)
        filipina = PedidoDetalle.objects.create(
            pedido=pedido, producto_nombre_externo="Filipina", color=self.linea_b.color,
        )
        for n in self.CAPTURA:  # las tallas de las dos líneas, intercaladas
            for linea in (filipina, bata):
                PedidoDetalleTalla.objects.create(pedido_detalle=linea, talla=self.tallas[n], cantidad=1)
        url = f"/api/v1/produccion/pedidos-especiales/{pedido.pk}/"
        datos = self._sin_leer_el_catalogo(url)
        self.assertEqual(
            {d["producto_nombre_externo"]: [t["talla_nombre"] for t in d["tallas"]] for d in datos["detalles"]},
            {"Bata": self.CANONICO, "Filipina": self.CANONICO},
        )

        # Con SKU y BOM, la matriz de consumo de la bata.
        tela = Producto.objects.create(
            tipo=_tipo_producto(), empresa=self.empresa, nombre="Tela",
            unidad_medida=UnidadMedida.objects.get(clave="PZA-ORD"),
        )
        client = APIClient()
        client.force_authenticate(self.usuario)
        resp = client.post(f"{url}variante-onboarding/", {"pedido_detalle_id": bata.pk, "materia_prima_detalle": [
            {"componente": tela.pk, "cantidad": "1.20", "desperdicio": "0.00", "obligatorio": True},
        ]}, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        datos = self._sin_leer_el_catalogo(f"{url}consumo-por-talla/?pedido_detalle_id={bata.pk}")
        self.assertEqual([t["talla_nombre"] for t in datos["tallas"]], self.CANONICO)
        talla_de = dict(PedidoDetalleTalla.objects.filter(pedido_detalle=bata).values_list("pk", "talla__nombre"))
        self.assertEqual(
            [talla_de[int(pk)] for pk in datos["materia_prima_detalle"][0]["cantidad_por_talla"]], self.CANONICO,
        )


class OnboardingPedidosSelectorTests(TestCase):
    """EC-1096: ``onboarding/pedidos/`` de OB, OR y OCM. Los pedidos de la lista ``pedidos``
    del onboarding (elegibilidad en SQL), con ``q``, ``limit``/``offset`` e ``ids`` y la
    fila ligera; el ``onboarding/`` no cambia. Fixture de ``OnboardingReglasTests``."""

    BASE = OnboardingReglasTests.BASE
    #: (url del onboarding, flag de la talla, modelo del renglón de la orden, código de lectura)
    ORDENES = (
        ("orden-bordado/onboarding/", "lleva_bordado", OrdenBordadoDetalle, "R-PRODUCCION-OB"),
        ("orden-reflejante/onboarding/", "lleva_reflejante", OrdenReflejanteDetalle, "R-PRODUCCION-OR"),
        ("orden-corte-manga/onboarding/", "lleva_corte_manga", OrdenCorteMangaDetalle, "R-PRODUCCION-CM"),
    )
    setUpTestData = classmethod(OnboardingReglasTests.setUpTestData.__func__)
    _pedido = OnboardingReglasTests._pedido
    _cli = OnboardingReglasTests._cli
    _post = OnboardingReglasTests._post

    def _sel(self, user, url, **params):
        resp = self._cli(user).get(self.BASE + url + "pedidos/", params)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def _ids(self, user, url, **params):
        return [p["id"] for p in self._sel(user, url, **params)["results"]]

    def _onb(self, user, url, **params):
        resp = self._cli(user).get(self.BASE + url, params)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def _ok(self, sucursal=None, folio=None, **campos):
        """Pedido elegible (5 piezas, programado a los tres destinos); ``campos`` sin ``save()``."""
        pedido, _ = self._pedido(sucursal or self.mty, [(self.talla_ch, 5)])
        Pedido.objects.filter(pk=pedido.pk).update(folio=folio or f"P-{pedido.pk}", **campos)
        return pedido

    def _cubierto(self, url):
        """Pedido con una orden viva por todo lo programado: disponible 0."""
        pedido = self._ok()
        self.assertEqual(self._post(url, pedido).status_code, 201)
        return pedido

    def test_mismo_conjunto_y_saldo_que_el_onboarding(self):
        """Paridad de la elegibilidad en SQL con la de ``_payload_pedidos_onboarding``,
        caso por caso. ``detalles`` sale del onboarding; lo demás de la fila coincide."""
        for url, flag, detalle_model, _ in self.ORDENES:
            with self.subTest(url=url):
                ok = self._ok()
                parcial, (ch, g) = self._pedido(self.mty, [(self.talla_ch, 5), (self.talla_g, 20)], programado=10)
                self.assertEqual(self._post(url, parcial, [{"pedido_detalle_talla_id": ch.pk, "cantidad": 5}]).status_code, 201)
                retenido = self._ok(retenido=True)
                sin_programar = self._ok(programacion_conf={})
                inactivo = self._ok(activo=False)
                cubierto = self._cubierto(url)
                # Programado de más: disponible 45, pero ninguna línea con pendiente.
                de_mas, _ = self._pedido(self.mty, [(self.talla_ch, 5)], programado=50)
                self.assertEqual(self._post(url, de_mas).status_code, 201)
                # Lo asignado sin talla drena la línea del mismo detalle (``pendientes_por_linea``).
                sin_talla, _ = self._pedido(self.mty, [(self.talla_ch, 5)], programado=10)
                self.assertEqual(self._post(url, sin_talla).status_code, 201)
                detalle_model.objects.filter(pedido_detalle__pedido=sin_talla).update(talla=None)
                # Sólo una muestra sin SKU: nada que ofrecer.
                muestra, _ = self._pedido(self.mty, [(self.talla_g, 5)])
                PedidoDetalle.objects.filter(pedido=muestra).update(producto_nombre_externo="Muestra 1096", producto=None)
                # La talla marcada tiene cantidad 0.
                en_cero, _ = self._pedido(self.mty, [(self.talla_ch, 0)], programado=5)

                creados = {p.pk for p in (ok, parcial, retenido, sin_programar, inactivo, cubierto, de_mas, sin_talla,
                                          muestra, en_cero)}
                onboarding = {p["id"]: p for p in self._onb(self.admin, url)["pedidos"] if p["id"] in creados}
                pagina = self._sel(self.admin, url)
                selector = {p["id"]: p for p in pagina["results"] if p["id"] in creados}
                self.assertEqual(set(onboarding), {ok.pk, parcial.pk})
                self.assertEqual(set(selector), set(onboarding))
                for pk, fila in selector.items():
                    self.assertNotIn("detalles", fila)
                    self.assertTrue(fila["elegible"])
                    esperado = {k: v for k, v in onboarding[pk].items() if k != "detalles"}
                    self.assertEqual({k: v for k, v in fila.items() if k != "elegible"}, esperado)
                self.assertEqual(selector[parcial.pk]["disponible_programado"], 5.0)
                self.assertEqual(selector[parcial.pk]["programado"]["asignado"], 5.0)
                Pedido.objects.filter(pk__in=creados).update(activo=False)

    def test_onboarding_ignora_los_parametros_nuevos(self):
        for n, (url, *_) in enumerate(self.ORDENES, 1):
            with self.subTest(url=url):
                self._ok(folio=f"P-IGN-{n}")
                self.assertEqual(self._onb(self.admin, url), self._onb(self.admin, url, q="zzz", limit=1, offset=3, ids="1"))

    def test_q_por_folio_y_cliente(self):
        a = self._ok(folio="OB-ALFA-1096")
        b = self._ok()
        Cliente.objects.filter(pk=b.cliente_id).update(nombre="Textiles Beta 1096")
        c = self._ok(cliente_razon_social="Gamma Uniformes SA de CV")
        d = self._ok(cliente_rfc="DEL800101AB1")
        e = self._ok(cliente_nombre="Epsilon Foto 1096")
        no_elegible = self._ok(folio="OB-ALFA-RET", retenido=True)
        for url, *_ in self.ORDENES:
            for q, esperados in (
                ("alfa-1096", [a.pk]), ("ALFA", [a.pk]), ("beta 1096", [b.pk]), ("gamma uni", [c.pk]),
                ("del8001", [d.pk]), ("epsilon foto", [e.pk]), ("no-existe-1096", []),
            ):
                with self.subTest(url=url, q=q):
                    pagina = self._sel(self.admin, url, q=q)
                    self.assertEqual([p["id"] for p in pagina["results"]], esperados)
                    self.assertEqual(pagina["count"], len(esperados))
        self.assertNotIn(no_elegible.pk, self._ids(self.admin, self.ORDENES[0][0], q="alfa"))

    def test_nombre_del_cliente_es_la_foto_del_pedido(self):
        """#1870: ``cliente_nombre`` de la lista ``pedidos`` del onboarding (también con
        ``?pedido=``) y de ``onboarding/pedidos/`` es el congelado en el pedido (el de
        Ventas y Surtido) aunque el catálogo cambie después; vacío, el del catálogo."""
        foto = self._ok(cliente_nombre="  Foto 1870  ")
        Cliente.objects.filter(pk=foto.cliente_id).update(nombre="Renombrado 1870")
        vacia = self._ok(cliente_nombre="   ")
        sin_foto = self._ok()
        esperado = {foto.pk: "Foto 1870", vacia.pk: "Cliente MTY", sin_foto.pk: "Cliente MTY"}
        for url, *_ in self.ORDENES:
            with self.subTest(url=url):
                self.assertEqual({p["id"]: p["cliente_nombre"] for p in self._onb(self.admin, url)["pedidos"]}, esperado)
                self.assertEqual({p["id"]: p["cliente_nombre"] for p in self._sel(self.admin, url)["results"]}, esperado)
                for pk, nombre in esperado.items():
                    self.assertEqual(
                        [p["cliente_nombre"] for p in self._onb(self.admin, url, pedido=pk)["pedidos"]], [nombre],
                    )

    def test_paginacion_count_y_orden_del_onboarding(self):
        p1, p2, p3 = self._ok(), self._ok(), self._ok()
        for url, *_ in self.ORDENES:
            with self.subTest(url=url):
                pagina = self._sel(self.admin, url, limit=2)
                self.assertEqual(pagina["count"], 3)
                self.assertEqual([p["id"] for p in pagina["results"]], [p3.pk, p2.pk])
                self.assertIsNotNone(pagina["next"])
                self.assertIsNone(pagina["previous"])
                pagina = self._sel(self.admin, url, limit=2, offset=2)
                self.assertEqual([p["id"] for p in pagina["results"]], [p1.pk])
                self.assertIsNone(pagina["next"])
                # Sin ``limit``: 50 por página, en el orden del onboarding.
                self.assertEqual(self._ids(self.admin, url), [p["id"] for p in self._onb(self.admin, url)["pedidos"]])
                resp = self._cli(self.admin).get(self.BASE + url + "pedidos/", {"limit": "x"})
                self.assertEqual(resp.status_code, 400, resp.content)

    def test_ids_resuelve_lo_elegido_sin_q_con_su_saldo_y_dentro_del_alcance(self):
        for url, *_ in self.ORDENES:
            with self.subTest(url=url):
                ok = self._ok()
                cubierto = self._cubierto(url)  # más reciente que ``ok``
                sin_programar = self._ok(programacion_conf={})
                en_slt = self._ok(self.slt)
                otra_empresa = self._ok(self.suc_b)
                ids = ",".join(str(p.pk) for p in (cubierto, otra_empresa, ok, sin_programar, en_slt))
                pagina = self._sel(self.admin, url, ids=ids, q="no-coincide")
                filas = {p["id"]: p for p in pagina["results"]}
                # Elegibles primero (desempate del onboarding: el más reciente), luego los demás.
                self.assertEqual([p["id"] for p in pagina["results"]], [en_slt.pk, ok.pk, sin_programar.pk, cubierto.pk])
                self.assertEqual(pagina["count"], 4)
                self.assertNotIn(otra_empresa.pk, filas)
                self.assertFalse(filas[cubierto.pk]["elegible"])
                self.assertEqual(filas[cubierto.pk]["disponible_programado"], 0.0)
                self.assertEqual(filas[cubierto.pk]["programado"]["asignado"], filas[cubierto.pk]["programado"]["cantidad"])
                self.assertEqual((filas[sin_programar.pk]["programado"], filas[sin_programar.pk]["elegible"]), (None, False))
                self.assertTrue(filas[ok.pk]["elegible"])
                # Usuario de MTY: el pedido de SLT queda fuera de su alcance aunque lo pida.
                self.assertEqual(
                    set(self._ids(self.normal, url, ids=ids)), {ok.pk, cubierto.pk, sin_programar.pk},
                )
                Pedido.objects.filter(pk__in=[ok.pk, en_slt.pk]).update(activo=False)

    def test_ids_sin_dados_de_baja_salvo_cancelados(self):
        """Con la regla de lectura de Ventas (#1118, ``pedidos_leibles_q``): un pedido
        dado de baja no sale por ``ids``; uno cancelado (también ``activo=False``) sí, no
        elegible."""
        ok = self._ok()
        de_baja = self._ok(activo=False)
        cancelado = self._ok(activo=False, estatus=Pedido.ESTATUS_CANCELADO)
        ids = ",".join(str(p.pk) for p in (ok, de_baja, cancelado))
        for url, *_ in self.ORDENES:
            with self.subTest(url=url):
                filas = {p["id"]: p["elegible"] for p in self._sel(self.admin, url, ids=ids)["results"]}
                self.assertEqual(filas, {ok.pk: True, cancelado.pk: False})

    def test_paridad_con_cantidades_fraccionarias(self):
        """Dos líneas con residuos de 6e-10 (≤ EPS cada una, 1.2e-9 juntas): la regla es
        por línea, así que ni el onboarding ni el selector ofrecen el pedido. El
        disponible de lo programado (1.2e-9 > EPS) no lo rescata."""
        for url, _flag, detalle_model, _ in self.ORDENES:
            with self.subTest(url=url):
                pedido, _ = self._pedido(self.mty, [(self.talla_ch, 1), (self.talla_g, 1)], programado=2)
                self.assertEqual(self._post(url, pedido).status_code, 201)
                renglones = detalle_model.objects.filter(pedido_detalle__pedido=pedido)
                self.assertEqual(renglones.count(), 2)
                renglones.update(cantidad=1 - 6e-10)
                self.assertNotIn(pedido.pk, {p["id"] for p in self._onb(self.admin, url)["pedidos"]})
                self.assertNotIn(pedido.pk, self._ids(self.admin, url))
                self.assertEqual(self._sel(self.admin, url, ids=str(pedido.pk))["results"][0]["elegible"], False)
                # Con un residuo mayor a EPS en una línea, los dos lo ofrecen.
                renglones.filter(talla=self.talla_g).update(cantidad=1 - 2e-9)
                self.assertIn(pedido.pk, {p["id"] for p in self._onb(self.admin, url)["pedidos"]})
                self.assertIn(pedido.pk, self._ids(self.admin, url))
                Pedido.objects.filter(pk=pedido.pk).update(activo=False)

    def test_vacio_sin_empresa_o_sin_sucursales(self):
        pedido = self._ok()
        sin_empresa = Usuario.objects.create(username="sel-sin-empresa", email="sel-sin-empresa@x.test")
        _conceder_permisos_sin_empresa(sin_empresa, [c for *_, c in self.ORDENES])
        sin_sucursales = Usuario.objects.create(
            username="sel-sin-suc", email="sel-sin-suc@x.test", empresa=self.empresa,
        )
        _conceder_permisos(sin_sucursales, self.empresa, [c for *_, c in self.ORDENES])
        for url, *_ in self.ORDENES:
            for user in (sin_empresa, sin_sucursales):
                for params in ({}, {"ids": str(pedido.pk)}):
                    with self.subTest(url=url, user=user.username, **params):
                        pagina = self._sel(user, url, **params)
                        self.assertEqual((pagina["count"], pagina["results"]), (0, []))

    def test_alcance_por_empresa_y_sucursal(self):
        en_mty, en_slt, en_b = self._ok(), self._ok(self.slt), self._ok(self.suc_b)
        todos = {en_mty.pk, en_slt.pk, en_b.pk}
        for url, *_ in self.ORDENES:
            for user, esperados in (
                (self.admin, {en_mty.pk, en_slt.pk}),
                (self.root, {en_mty.pk, en_slt.pk}),
                (self.normal, {en_mty.pk}),
                (self.root_b, {en_b.pk}),
            ):
                with self.subTest(url=url, user=user.username):
                    self.assertEqual(set(self._ids(user, url)) & todos, esperados)
                    self.assertEqual(set(self._ids(user, url, ids=",".join(map(str, todos)))), esperados)

    def test_permisos_los_del_onboarding(self):
        solo_ob = Usuario.objects.create(
            username="sel-ob", email="sel-ob@x.test", empresa=self.empresa, sucursal_default=self.mty,
        )
        _conceder_permisos(solo_ob, self.empresa, ["R-PRODUCCION-OB"])
        sin_codigos = Usuario.objects.create(
            username="sel-nada", email="sel-nada@x.test", empresa=self.empresa, sucursal_default=self.mty,
        )
        for url, *_ in self.ORDENES:
            for user in (solo_ob, sin_codigos, self.normal, self.admin, self.root):
                with self.subTest(url=url, user=user.username):
                    onboarding = self._cli(user).get(self.BASE + url).status_code
                    selector = self._cli(user).get(self.BASE + url + "pedidos/").status_code
                    self.assertEqual(selector, onboarding)
                    esperado = 403 if user is sin_codigos or (user is solo_ob and "bordado" not in url) else 200
                    self.assertEqual(selector, esperado)

    def test_consultas_no_crecen_con_los_pedidos(self):
        def consultas(url, **params):
            cli = self._cli(Usuario.objects.get(pk=self.normal.pk))
            with CaptureQueriesContext(connection) as ctx:
                resp = cli.get(self.BASE + url + "pedidos/", params)
            self.assertEqual(resp.status_code, 200, resp.content)
            return len(ctx), resp.json()["count"]

        pocos = [self._ok(), self._ok()]
        antes = {url: (consultas(url), consultas(url, ids=",".join(str(p.pk) for p in pocos))) for url, *_ in self.ORDENES}
        muchos = pocos + [self._ok() for _ in range(6)]
        Pedido.objects.filter(pk=muchos[-1].pk).update(retenido=True)
        for url, *_ in self.ORDENES:
            with self.subTest(url=url):
                (n_lista, c_lista), (n_ids, _) = antes[url]
                self.assertEqual(consultas(url), (n_lista, c_lista + 5))
                self.assertEqual(consultas(url, ids=",".join(str(p.pk) for p in muchos))[0], n_ids)


class OnboardingPedidoYCatalogosEC1097Tests(TestCase):
    """EC-1097: GET de ``onboarding/`` de OB, OR y OCM con ``?pedido=`` (la lista acotada
    a ese pedido, ``[]`` si no es elegible o no se ve), ``?vista=detalle`` (sin
    ``operadores`` ni ``preview``) y ``?vista=catalogos`` (sólo ``preview``). La POST pide
    sólo el código ``C-``. Fixture de ``OnboardingReglasTests``."""

    BASE = OnboardingReglasTests.BASE
    #: (url, clave del folio en ``preview``, código de alta, código de lectura). El de
    #: lectura va al final: ``setUpTestData`` se lo concede a ``self.normal``.
    ORDENES = (
        ("orden-bordado/onboarding/", "folio_ob_sugerido", "C-PRODUCCION-OB", "R-PRODUCCION-OB"),
        ("orden-reflejante/onboarding/", "folio_or_sugerido", "C-PRODUCCION-OR", "R-PRODUCCION-OR"),
        ("orden-corte-manga/onboarding/", "folio_ocm_sugerido", "C-PRODUCCION-CM", "R-PRODUCCION-CM"),
    )
    setUpTestData = classmethod(OnboardingReglasTests.setUpTestData.__func__)
    _pedido = OnboardingReglasTests._pedido
    _cli = OnboardingReglasTests._cli
    _post = OnboardingReglasTests._post
    _ok = OnboardingPedidosSelectorTests._ok
    _cubierto = OnboardingPedidosSelectorTests._cubierto

    def _onb(self, user, url, **params):
        resp = self._cli(user).get(self.BASE + url, params)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def _fila(self, user, url, pedido):
        return next(p for p in self._onb(user, url)["pedidos"] if p["id"] == pedido.pk)

    def _usuario(self, nombre, claves, sucursal=None):
        user = Usuario.objects.create(
            username=f"ec1097-{nombre}", email=f"ec1097-{nombre}@x.test", empresa=self.empresa,
            sucursal_default=sucursal or self.mty,
        )
        if claves:
            _conceder_permisos(user, self.empresa, claves)
        return user

    # --- ?pedido= ------------------------------------------------------------------------

    def test_pedido_elegible_es_la_misma_fila_que_la_lista(self):
        ok, otro = self._ok(), self._ok()
        for url, *_ in self.ORDENES:
            for user in (self.admin, self.normal):
                with self.subTest(url=url, user=user.username):
                    completa = self._onb(user, url)
                    self.assertIn(otro.pk, [p["id"] for p in completa["pedidos"]])
                    uno = self._onb(user, url, pedido=ok.pk)
                    self.assertEqual(uno["pedidos"], [self._fila(user, url, ok)])
                    self.assertEqual(uno["pedidos"][0]["detalles"], self._fila(user, url, ok)["detalles"])
                    self.assertEqual((uno["operadores"], uno["preview"]), (completa["operadores"], completa["preview"]))

    def test_no_elegible_inexistente_o_fuera_de_alcance_es_lista_vacia(self):
        for url, *_ in self.ORDENES:
            with self.subTest(url=url):
                casos = {
                    "cubierto": self._cubierto(url),
                    "retenido": self._ok(retenido=True),
                    "sin programar": self._ok(programacion_conf={}),
                    "inactivo": self._ok(activo=False),
                    "otra empresa": self._ok(self.suc_b),
                }
                inexistente = Pedido.objects.order_by("-pk").values_list("pk", flat=True).first() + 1000
                for caso, pedido in (*casos.items(), ("inexistente", None)):
                    with self.subTest(caso=caso):
                        datos = self._onb(self.admin, url, pedido=pedido.pk if pedido else inexistente)
                        self.assertEqual(datos["pedidos"], [])
                        self.assertEqual(set(datos), {"pedidos", "operadores", "preview"})
                # Otra sucursal: el admin lo ve; el usuario de MTY, no.
                en_slt = self._ok(self.slt)
                self.assertEqual([p["id"] for p in self._onb(self.admin, url, pedido=en_slt.pk)["pedidos"]], [en_slt.pk])
                self.assertEqual(self._onb(self.normal, url, pedido=en_slt.pk)["pedidos"], [])
                # Otra empresa activa: el superusuario de B no ve el de A.
                ok = self._ok()
                self.assertEqual(self._onb(self.root_b, url, pedido=ok.pk)["pedidos"], [])
                Pedido.objects.filter(pk__in=[en_slt.pk, ok.pk]).update(activo=False)

    def test_id_malformado_responde_400(self):
        for url, *_ in self.ORDENES:
            for valor in ("x", "0", "-3", "1.5"):
                with self.subTest(url=url, valor=valor):
                    resp = self._cli(self.admin).get(self.BASE + url, {"pedido": valor})
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertIn("pedido", resp.json())

    def test_vista_detalle_sin_operadores_ni_preview(self):
        ok = self._ok()
        for url, *_ in self.ORDENES:
            with self.subTest(url=url):
                self.assertEqual(self._onb(self.admin, url, pedido=ok.pk, vista="detalle"), {"pedidos": [self._fila(self.admin, url, ok)]})
                retenido = self._ok(retenido=True)
                self.assertEqual(self._onb(self.admin, url, pedido=retenido.pk, vista="detalle"), {"pedidos": []})
                # Sin ``pedido``, ``detalle`` no cambia nada (como Surtido).
                self.assertEqual(self._onb(self.admin, url, vista="detalle"), self._onb(self.admin, url))

    # --- ?vista=catalogos ----------------------------------------------------------------

    def test_vista_catalogos_solo_preview(self):
        self._ok()
        for url, clave, *_ in self.ORDENES:
            for user in (self.admin, self.root, self.normal, self.root_b):
                with self.subTest(url=url, user=user.username):
                    completa = self._onb(user, url)
                    catalogos = self._onb(user, url, vista="catalogos")
                    self.assertEqual(catalogos, {"preview": completa["preview"]})
                    self.assertEqual(set(catalogos["preview"]), {clave})
            with self.subTest(url=url, caso="folio"):
                self.assertIsNotNone(self._onb(self.admin, url, vista="catalogos")["preview"][clave])

    def test_1874_error_inesperado_del_folio_es_null_y_queda_en_el_log(self):
        """#1874: un error inesperado al calcular el folio no tumba el GET (``null``, como
        antes) pero ya no se traga: queda en el log con su traza. El rango agotado sigue
        siendo ``null`` sin error."""
        from nucleo.models import SerieFolio

        for url, clave, *_ in self.ORDENES:
            with self.subTest(url=url, caso="error"):
                with mock.patch.object(SerieFolio, "get_siguiente_folio", side_effect=RuntimeError("serie rota")), \
                        self.assertLogs("produccion.api.views", level="ERROR") as logs:
                    self.assertEqual(self._onb(self.admin, url, vista="catalogos"), {"preview": {clave: None}})
                (registro,) = logs.records
                self.assertIsInstance(registro.exc_info[1], RuntimeError)
                self.assertIn(str(self.mty.pk), registro.getMessage())
            with self.subTest(url=url, caso="rango agotado"):
                agotado = ValueError("Rango de folios agotado")
                with mock.patch.object(SerieFolio, "get_siguiente_folio", side_effect=agotado), \
                        self.assertNoLogs("produccion.api.views", level="ERROR"):
                    self.assertEqual(self._onb(self.admin, url, vista="catalogos"), {"preview": {clave: None}})

    def test_1875_create_responde_201_como_onboarding(self):
        """#1875: el ``POST`` a la colección (create) y el de ``onboarding/`` son la misma
        alta (mismo serializer y service): los dos responden 201 con las mismas claves."""
        for url, *_ in self.ORDENES:
            coleccion = url.removesuffix("onboarding/")
            with self.subTest(url=coleccion):
                por_create = self._cli(self.admin).post(self.BASE + coleccion, {"pedido": self._ok().pk}, format="json")
                por_onboarding = self._cli(self.admin).post(self.BASE + url, {"pedido": self._ok().pk}, format="json")
                self.assertEqual(por_create.status_code, 201, por_create.content[:300])
                self.assertEqual(por_onboarding.status_code, 201, por_onboarding.content[:300])
                self.assertEqual(set(por_create.json()), set(por_onboarding.json()))

    def test_vista_catalogos_con_pedido_responde_400(self):
        ok = self._ok()
        for url, *_ in self.ORDENES:
            for pedido in (ok.pk, "x"):
                with self.subTest(url=url, pedido=pedido):
                    resp = self._cli(self.admin).get(self.BASE + url, {"vista": "catalogos", "pedido": pedido})
                    self.assertEqual(resp.status_code, 400, resp.content)
                    # Un id malformado se rechaza antes por su propia clave.
                    self.assertIn("pedido" if pedido == "x" else "vista", resp.json())

    def test_vacio_sin_empresa_o_sin_sucursales(self):
        ok = self._ok()
        sin_empresa = Usuario.objects.create(username="ec1097-sin-empresa", email="ec1097-sin-empresa@x.test")
        _conceder_permisos_sin_empresa(sin_empresa, [c for *_, c in self.ORDENES])
        sin_sucursales = self._usuario("sin-suc", [c for *_, c in self.ORDENES])
        Usuario.objects.filter(pk=sin_sucursales.pk).update(sucursal_default=None)
        sin_sucursales.refresh_from_db()
        for url, clave, *_ in self.ORDENES:
            for user in (sin_empresa, sin_sucursales):
                with self.subTest(url=url, user=user.username):
                    self.assertEqual(self._onb(user, url), {"pedidos": [], "operadores": [], "preview": {clave: None}})
                    self.assertEqual(self._onb(user, url, vista="catalogos"), {"preview": {clave: None}})
                    self.assertEqual(self._onb(user, url, pedido=ok.pk), {"pedidos": [], "operadores": [], "preview": {clave: None}})
                    self.assertEqual(self._onb(user, url, pedido=ok.pk, vista="detalle"), {"pedidos": []})

    # --- respuesta por defecto -----------------------------------------------------------

    def test_sin_parametros_la_respuesta_de_siempre(self):
        """Mismas claves, todos los operadores activos de la empresa (sin tope ni
        sucursal) y otro valor de ``vista`` no cambia nada."""
        self._ok()
        activos = set(Usuario.objects.filter(empresa=self.empresa, is_active=True).values_list("pk", flat=True))
        for url, clave, *_ in self.ORDENES:
            with self.subTest(url=url):
                completa = self._onb(self.normal, url)
                self.assertEqual(set(completa), {"pedidos", "operadores", "preview"})
                self.assertEqual(set(completa["preview"]), {clave})
                self.assertEqual({o["id"] for o in completa["operadores"]}, activos)
                for vista in ("lista", "CATALOGOS", "x", ""):
                    self.assertEqual(self._onb(self.normal, url, vista=vista), completa)

    # --- permisos ------------------------------------------------------------------------

    def test_post_pide_solo_el_codigo_de_alta(self):
        for url, _, alta, lectura in self.ORDENES:
            solo_alta = self._usuario(f"alta-{alta}", [alta])
            solo_lectura = self._usuario(f"lectura-{lectura}", [lectura])
            nada = self._usuario(f"nada-{alta}", [])
            ok = self._ok()
            for user, get_esperado, post_esperado in (
                (solo_alta, 403, 400),  # la POST llega a la validación (cuerpo vacío)
                (solo_lectura, 200, 403),
                (nada, 403, 403),
                (self.admin, 200, 400),
            ):
                with self.subTest(url=url, user=user.username):
                    cli = self._cli(user)
                    self.assertEqual(cli.get(self.BASE + url).status_code, get_esperado)
                    # Sin el ``R-``, 403 antes de leer los parámetros.
                    self.assertEqual(cli.get(self.BASE + url, {"pedido": "x"}).status_code, 403 if get_esperado == 403 else 400)
                    self.assertEqual(cli.get(self.BASE + url, {"vista": "catalogos"}).status_code, get_esperado)
                    resp = cli.post(self.BASE + url, {}, format="json")
                    self.assertEqual(resp.status_code, post_esperado, resp.content)
                    if post_esperado == 400:
                        self.assertIn("pedido", resp.json())
            # Con sólo el ``C-``, la POST crea la orden como ``create``.
            resp = self._cli(solo_alta).post(self.BASE + url, {"pedido": ok.pk}, format="json")
            self.assertEqual(resp.status_code, 201, resp.content)

    # --- consultas -----------------------------------------------------------------------

    def test_consultas_no_crecen_con_los_pedidos(self):
        def consultas(url, **params):
            cli = self._cli(Usuario.objects.get(pk=self.normal.pk))
            with CaptureQueriesContext(connection) as ctx:
                resp = cli.get(self.BASE + url, params)
            self.assertEqual(resp.status_code, 200, resp.content)
            return len(ctx)

        elegido = self._ok()
        antes = {
            url: (consultas(url, pedido=elegido.pk), consultas(url, pedido=elegido.pk, vista="detalle"),
                  consultas(url, vista="catalogos"))
            for url, *_ in self.ORDENES
        }
        for _ in range(6):
            self._ok()
        for url, *_ in self.ORDENES:
            with self.subTest(url=url):
                despues = (consultas(url, pedido=elegido.pk), consultas(url, pedido=elegido.pk, vista="detalle"),
                           consultas(url, vista="catalogos"))
                self.assertEqual(despues, antes[url])


class _ConsumoPorTallaBase(TestCase):
    """Línea especial con 2XCH (2 piezas), XG (3) y 6XG (4), y otra línea con M (1),
    para el consumo por talla del alta y de su edición."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="cpt", razon_social="CPT SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="Matriz")
        cls.admin = Usuario.objects.create(
            username="cpt-admin", email="cpt-admin@cpt.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.mtr = UnidadMedida.objects.create(clave="mtr", nombre="Metro")
        cls.pza = UnidadMedida.objects.create(clave="pza", nombre="Pieza")
        color = Color.objects.create(nombre="Marino", codigo="MAR", codigo_hex="#000080")
        cls.tela, cls.hilo, cls.refuerzo = (
            Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre=nombre, unidad_medida=unidad)
            for nombre, unidad in (("Tela", cls.mtr), ("Hilo", cls.pza), ("Refuerzo", cls.pza))
        )
        cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente CPT")
        cls.pedido = Pedido.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, cliente=cliente,
            moneda=Moneda.objects.create(codigo_iso="MXN", nombre="Peso"),
            persona_pagos="Pagos", correo_facturas="pagos@cpt.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
            clasificacion="B", fecha_confirmacion=timezone.now(),
        )
        cls.linea = PedidoDetalle.objects.create(pedido=cls.pedido, producto_nombre_externo="Bata especial", color=color)
        cls.dt = {
            nombre: PedidoDetalleTalla.objects.create(
                pedido_detalle=cls.linea, talla=Talla.objects.create(nombre=nombre), cantidad=piezas,
            )
            for nombre, piezas in (("2XCH", 2), ("XG", 3), ("6XG", 4))
        }
        otra = PedidoDetalle.objects.create(pedido=cls.pedido, producto_nombre_externo="Otra muestra", color=color)
        cls.dt_otra_linea = PedidoDetalleTalla.objects.create(
            pedido_detalle=otra, talla=Talla.objects.create(nombre="M"), cantidad=1,
        )
        cls.url = f"/api/v1/produccion/pedidos-especiales/{cls.pedido.pk}/variante-onboarding/"

    def _post(self, *materiales):
        client = APIClient()
        client.force_authenticate(self.admin)
        body = {"pedido_detalle_id": self.linea.pk, "materia_prima_detalle": list(materiales)}
        return client.post(self.url, body, format="json")

    def _material(self, componente, cantidad, desperdicio="0.00", **por_talla):
        """``por_talla``: ``{"XG": "1.50"}`` por nombre de talla de la línea."""
        material = {"componente": componente.pk, "cantidad": cantidad, "desperdicio": desperdicio, "obligatorio": True}
        if por_talla:
            material["cantidad_por_talla"] = {str(self.dt[t].pk): c for t, c in por_talla.items()}
        return material

    def _bom(self, talla):
        """``{material: cantidad}`` del BOM de la talla."""
        return {
            d.componente.nombre: d.cantidad
            for d in BomDetalle.objects.filter(
                bom__variante_produccion__pedido_detalle=self.linea, bom__variante_produccion__talla__nombre=talla,
            ).select_related("componente")
        }

    def _sin_alta(self):
        self.assertFalse(VarianteProductoProduccion.objects.filter(pedido_detalle=self.linea).exists())
        self.assertFalse(BomDetalle.objects.exists())

    def _alta_bata(self):
        """Tela con 10 % de desperdicio que cambia en 2XCH y 6XG (XG usa la base) y un
        refuerzo que solo lleva la 6XG."""
        resp = self._post(
            self._material(self.tela, "1.20", desperdicio="10.00", **{"2XCH": "1.00", "6XG": "1.75"}),
            self._material(self.refuerzo, "0.30", **{"2XCH": "0", "XG": "0.00"}),
        )
        self.assertEqual(resp.status_code, 201, resp.content)


class ConsumoPorTallaOnboardingTests(_ConsumoPorTallaBase):
    """Fabricación especial: ``cantidad_por_talla`` en ``variante-onboarding``. Cada
    talla lleva su consumo (``0`` = el material no va en esa talla, la que no venga
    usa ``cantidad``) y la pre-orden y la OP suman las piezas de cada talla por el
    BOM de esa misma talla."""

    def test_cada_talla_con_su_cantidad_y_la_que_no_viene_usa_la_base(self):
        resp = self._post(
            self._material(self.tela, "1.20", **{"2XCH": "1.00", "6XG": "1.75"}),
            self._material(self.hilo, "8.00"),
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(len(resp.json()), 3)
        self.assertEqual(self._bom("2XCH"), {"Tela": Decimal("1.00"), "Hilo": Decimal("8.00")})
        self.assertEqual(self._bom("XG"), {"Tela": Decimal("1.20"), "Hilo": Decimal("8.00")})
        self.assertEqual(self._bom("6XG"), {"Tela": Decimal("1.75"), "Hilo": Decimal("8.00")})

    def test_sin_cantidad_por_talla_todas_las_tallas_llevan_lo_mismo(self):
        resp = self._post(self._material(self.tela, "1.20"), self._material(self.hilo, "0.00"))
        self.assertEqual(resp.status_code, 201, resp.content)
        for talla in self.dt:
            self.assertEqual(self._bom(talla), {"Tela": Decimal("1.20"), "Hilo": Decimal("0.00")})

    def test_cero_deja_el_material_fuera_de_esa_talla(self):
        self._alta_bata()
        self.assertEqual(self._bom("2XCH"), {"Tela": Decimal("1.00")})
        self.assertEqual(self._bom("XG"), {"Tela": Decimal("1.20")})
        self.assertEqual(self._bom("6XG"), {"Tela": Decimal("1.75"), "Refuerzo": Decimal("0.30")})

    def test_talla_que_no_es_de_la_linea_responde_400_en_su_renglon(self):
        material = self._material(self.hilo, "8.00")
        inexistente = 2_000_000_000  # mayor que cualquier id de la base de pruebas
        material["cantidad_por_talla"] = {str(inexistente): "2.00", str(self.dt_otra_linea.pk): "1.00"}
        resp = self._post(self._material(self.tela, "1.20"), material)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"materia_prima_detalle": {"1": {"cantidad_por_talla": [
            f"No es talla de esta línea: {self.dt_otra_linea.pk}, {inexistente}."]}}})
        self._sin_alta()

    def test_cantidad_invalida_responde_400_en_su_renglon_con_su_talla(self):
        material = self._material(self.tela, "1.20", **{"2XCH": "1.255", "XG": "-1", "6XG": "mucho"})
        material["cantidad_por_talla"]["abc"] = "1.00"
        resp = self._post(material)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(list(resp.json()), ["materia_prima_detalle"])
        errores = resp.json()["materia_prima_detalle"]["0"]["cantidad_por_talla"]
        # Cada mensaje con el nombre de su talla, no con su id.
        self.assertCountEqual(errores, [
            "Talla 2XCH: Asegúrese de que no haya más de 2 decimales.",
            "Talla XG: Asegúrese de que este valor es mayor o igual a 0.",
            "Talla 6XG: Se requiere un número válido.",
            "«abc» no es un id de talla.",
        ])
        self._sin_alta()

    def test_cantidad_base_negativa_responde_400(self):
        resp = self._post(self._material(self.tela, "-1.00"))
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"materia_prima_detalle": {"0": {"cantidad": [
            "Asegúrese de que este valor es mayor o igual a 0."]}}})
        self._sin_alta()

    def test_talla_que_se_queda_sin_materiales_responde_400(self):
        resp = self._post(self._material(self.refuerzo, "0.30", **{"2XCH": "0", "XG": "0"}))
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertCountEqual(resp.json()["materia_prima_detalle"], [
            "La talla 2XCH se quedaría sin materiales: todos sus consumos están en 0.",
            "La talla XG se quedaría sin materiales: todos sus consumos están en 0.",
        ])
        self._sin_alta()

    def test_reintento_incremental_cada_talla_pendiente_usa_la_suya(self):
        PedidoDetalleTalla.objects.filter(pk=self.dt["6XG"].pk).update(cantidad=0)
        tela = self._material(self.tela, "1.20", **{"XG": "1.50", "6XG": "1.75"})
        self.assertEqual(self._post(tela).status_code, 201)
        self.assertEqual(self._bom("6XG"), {})
        # La 6XG se agrega después (editar-mesa-control): el reintento reenvía el mismo
        # mapa, con las tallas que ya tienen SKU, y solo da de alta la pendiente.
        PedidoDetalleTalla.objects.filter(pk=self.dt["6XG"].pk).update(cantidad=4)
        resp = self._post(tela)
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual([v["talla_nombre"] for v in resp.json()], ["6XG"])
        self.assertEqual(self._bom("6XG"), {"Tela": Decimal("1.75")})
        self.assertEqual(self._bom("XG"), {"Tela": Decimal("1.50")})
        self.assertEqual(self._bom("2XCH"), {"Tela": Decimal("1.20")})

    def test_pre_orden_suma_las_piezas_de_cada_talla_por_el_bom_de_esa_talla(self):
        from produccion.models import PreOrdenProduccion
        from produccion.services.pre_orden_service import materiales

        self._alta_bata()
        pre = PreOrdenProduccion.objects.get(pedido=self.pedido)
        requerido = {m["nombre"]: m["requerido"] for m in materiales(pre)}
        # Tela: (2 × 1.00 + 3 × 1.20 + 4 × 1.75) × 1.10; refuerzo: solo las 4 de 6XG.
        self.assertEqual(requerido, {"Tela": Decimal("13.86"), "Refuerzo": Decimal("1.20")})

    def test_codigo_de_los_materiales_es_la_clave_de_proscai(self):
        """#1689: el ``codigo`` de los materiales de la pre-orden es ``Producto.clave_material``:
        ``cod_proscai`` aunque ``codigo`` sea distinto y, si sólo trae espacios, ``codigo``."""
        from produccion.models import PreOrdenProduccion
        from produccion.services.pre_orden_service import materiales

        self._alta_bata()
        Producto.objects.filter(pk=self.tela.pk).update(codigo="60001", cod_proscai="1FE00-NEG")
        Producto.objects.filter(pk=self.refuerzo.pk).update(codigo="60002", cod_proscai="   ")

        pre = PreOrdenProduccion.objects.get(pedido=self.pedido)
        self.assertEqual({m["nombre"]: m["codigo"] for m in materiales(pre)}, {"Tela": "1FE00-NEG", "Refuerzo": "60002"})

    def test_op_habilitacion_por_talla_con_el_bom_de_esa_talla(self):
        self._alta_bata()
        almacen = Almacen.objects.create(empresa=self.empresa, sucursal=self.sucursal, codigo="ACPT", nombre="A")
        for producto in (self.tela, self.refuerzo):
            Existencia.objects.create(almacen=almacen, producto=producto, cantidad=Decimal("1000"))
        SerieFolio.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, tipo_documento="ORDEN_PRODUCCION", serie="OP",
        )
        renglones = []
        for dt in self.dt.values():
            variante = VarianteProductoProduccion.objects.get(pedido_detalle=self.linea, talla=dt.talla)
            # El BOM que resuelve el alta de la OP para una muestra: el activo más reciente.
            bom = ListaMaterialBom.objects.filter(variante_produccion=variante, activo=True).order_by("-bom_id").first()
            renglones.append({"variante_produccion": variante, "pedido_detalle": self.linea, "bom": bom,
                              "cantidad": Decimal(dt.cantidad), "unidad": self.pza})
        op = OrdenProduccionService.save_orden_produccion(
            {"empresa": self.empresa, "sucursal": self.sucursal, "pedido": self.pedido,
             "orden_produccion_detalle": renglones},
            self.admin,
        )["op"]
        client = APIClient()
        client.force_authenticate(self.admin)
        resp = client.get("/api/v1/produccion/orden-produccion/onboarding/", {"op_id": op.pk})
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        (producto,) = resp.json()["productos"]
        habilitacion = {h["descripcion"]: h["total"] for h in producto["habilitacion"]}
        # Sin desperdicio: 2 × 1.00 + 3 × 1.20 + 4 × 1.75 de tela; refuerzo solo en 6XG.
        self.assertEqual(habilitacion, {"Tela": 12.6, "Refuerzo": 1.2})
        con_desperdicio = {h["descripcion"]: Decimal(h["total"]) for h in producto["habilitacion_con_desperdicio"]}
        self.assertEqual(con_desperdicio, {"Tela": Decimal("13.86"), "Refuerzo": Decimal("1.20")})
        planeado = {r["producto_nombre"]: Decimal(r["planeado"]) for r in resp.json()["consumos_resumen"]}
        self.assertEqual(planeado, con_desperdicio)


class ConsumoPorTallaEdicionTests(_ConsumoPorTallaBase):
    """``GET``/``PATCH`` ``pedidos-especiales/{id}/consumo-por-talla/``: la matriz
    material × talla de una línea que ya tiene SKU y su corrección por talla. Una
    talla que ya está en una OP no cancelada no cambia: la OP calcula con su BOM."""

    def setUp(self):
        self._alta_bata()
        self.url_consumo = f"/api/v1/produccion/pedidos-especiales/{self.pedido.pk}/consumo-por-talla/"

    def _client(self, usuario=None):
        client = APIClient()
        client.force_authenticate(usuario or self.admin)
        return client

    def _get(self, usuario=None, linea=None):
        return self._client(usuario).get(self.url_consumo, {"pedido_detalle_id": (linea or self.linea).pk})

    def _patch(self, *materiales, usuario=None, linea=None):
        body = {"pedido_detalle_id": (linea or self.linea).pk, "materia_prima_detalle": list(materiales)}
        return self._client(usuario).patch(self.url_consumo, body, format="json")

    def _cambio(self, componente, **por_talla):
        """``por_talla``: ``{"XG": "1.50"}`` por nombre de talla de la línea."""
        return {"componente": componente.pk, "cantidad_por_talla": {str(self.dt[t].pk): c for t, c in por_talla.items()}}

    def _variante(self, talla):
        return VarianteProductoProduccion.objects.get(pedido_detalle=self.linea, talla__nombre=talla)

    def _op(self, talla, folio="OP-CPT-1", estatus=OrdenProduccion.EstatusOrdenProduccion.PENDIENTE, catalogo=False):
        """OP con el renglón de ``talla``. ``catalogo``: el renglón lleva el SKU de
        catálogo y solo el BOM de la talla, como una OP de un SKU dado de alta."""
        variante = self._variante(talla)
        op = OrdenProduccion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pedido=self.pedido, folio_op=folio, estatus_op=estatus,
        )
        if catalogo:
            producto = Producto.objects.create(tipo=_tipo_producto(), empresa=self.empresa, nombre="Bata catálogo")
            sku = {"producto_variante": ProductoVariante.objects.create(
                producto=producto, empresa=self.empresa, color=self.linea.color, sku=f"BATA-{talla}", precio_base="100",
            )}
        else:
            sku = {"variante_produccion": variante}
        OrdenProduccionDetalle.objects.create(
            op=op, bom=ListaMaterialBom.objects.get(variante_produccion=variante), cantidad=self.dt[talla].cantidad,
            unidad=self.pza, pedido_detalle=self.linea, **sku,
        )

    SIN_COLOR = {"componente_variante": None, "componente_variante_sku": None, "componente_variante_color": None}

    def test_get_matriz_material_por_talla(self):
        # 7XG llegó después del alta (editar-mesa-control): sin SKU, fuera de los mapas.
        siete = PedidoDetalleTalla.objects.create(
            pedido_detalle=self.linea, talla=Talla.objects.create(nombre="7XG"), cantidad=2,
        )
        resp = self._get()
        self.assertEqual(resp.status_code, 200, resp.content)
        ids = {t: str(dt.pk) for t, dt in self.dt.items()}

        def talla(nombre, piezas):
            return {"id": self.dt[nombre].pk, "talla_nombre": nombre, "cantidad": piezas,
                    "sku_produccion": f"MP{self.linea.pk}-MAR-{nombre}", "op_folios": [], "editable": True}

        self.assertEqual(resp.json(), {
            "pedido_detalle_id": self.linea.pk,
            "tallas": [
                talla("2XCH", 2), talla("XG", 3), talla("6XG", 4),
                {"id": siete.pk, "talla_nombre": "7XG", "cantidad": 2, "sku_produccion": None,
                 "op_folios": [], "editable": False},
            ],
            "materia_prima_detalle": [
                {"componente": self.tela.pk, **self.SIN_COLOR, "componente_nombre": "Tela", "unidad": self.mtr.pk,
                 "unidad_clave": "mtr", "desperdicio": "10.00",
                 "cantidad_por_talla": {ids["2XCH"]: "1.00", ids["XG"]: "1.20", ids["6XG"]: "1.75"}},
                {"componente": self.refuerzo.pk, **self.SIN_COLOR, "componente_nombre": "Refuerzo",
                 "unidad": self.pza.pk, "unidad_clave": "pza", "desperdicio": "0.00",
                 "cantidad_por_talla": {ids["2XCH"]: "0.00", ids["XG"]: "0.00", ids["6XG"]: "0.30"}},
            ],
        })

    def test_patch_cambia_quita_y_agrega_y_recalcula_la_pre_orden(self):
        from produccion.models import PreOrdenEvento, PreOrdenProduccion
        from produccion.services.pre_orden_service import materiales

        resp = self._patch(
            self._cambio(self.tela, **{"2XCH": "1.00", "XG": "1.30"}),  # 2XCH igual: no es cambio
            self._cambio(self.refuerzo, **{"6XG": "0", "XG": "0.40"}),
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self._bom("2XCH"), {"Tela": Decimal("1.00")})
        self.assertEqual(self._bom("XG"), {"Tela": Decimal("1.30"), "Refuerzo": Decimal("0.40")})
        self.assertEqual(self._bom("6XG"), {"Tela": Decimal("1.75")})
        # El material que la talla no tenía copia unidad, desperdicio y obligatorio de la línea.
        nuevo = BomDetalle.objects.get(bom__variante_produccion=self._variante("XG"), componente=self.refuerzo)
        self.assertEqual(
            (nuevo.unidad, nuevo.desperdicio, nuevo.obligatorio, nuevo.variante_produccion),
            (self.pza, Decimal("0.00"), True, self._variante("XG")),
        )
        # Responde la matriz ya corregida.
        self.assertEqual(resp.json()["materia_prima_detalle"][1]["cantidad_por_talla"], {
            str(self.dt["2XCH"].pk): "0.00", str(self.dt["XG"].pk): "0.40", str(self.dt["6XG"].pk): "0.00",
        })
        pre = PreOrdenProduccion.objects.get(pedido=self.pedido)
        self.assertTrue(PreOrdenEvento.objects.filter(pre_orden=pre, evento=PreOrdenEvento.Evento.BOM_EDITADO).exists())
        requerido = {m["nombre"]: m["requerido"] for m in materiales(pre)}
        # Tela: (2 × 1.00 + 3 × 1.30 + 4 × 1.75) × 1.10; refuerzo: las 3 piezas de XG × 0.40.
        self.assertEqual(requerido, {"Tela": Decimal("14.19"), "Refuerzo": Decimal("1.20")})

    def test_sin_cambios_no_toca_nada(self):
        from produccion.models import PreOrdenEvento

        resp = self._patch(self._cambio(self.tela, **{"2XCH": "1", "XG": "1.2", "6XG": "1.75"}))
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertFalse(PreOrdenEvento.objects.filter(evento=PreOrdenEvento.Evento.BOM_EDITADO).exists())

    def test_talla_en_una_op_no_cambia_y_su_valor_actual_se_acepta(self):
        self._op("6XG")
        resp = self._patch(self._cambio(self.tela, **{"6XG": "2.00", "XG": "1.25"}))
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"materia_prima_detalle": {"0": {"cantidad_por_talla": [
            "Talla 6XG: ya está en la OP OP-CPT-1; su consumo ya no se puede cambiar."]}}})
        # Con un error no se aplica nada, tampoco la talla que sí podía cambiar.
        self.assertEqual(self._bom("6XG"), {"Tela": Decimal("1.75"), "Refuerzo": Decimal("0.30")})
        self.assertEqual(self._bom("XG"), {"Tela": Decimal("1.20")})

        # Su valor actual no es un cambio: el front puede reenviar la tira completa.
        resp = self._patch(self._cambio(self.tela, **{"6XG": "1.75", "XG": "1.25"}))
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self._bom("XG"), {"Tela": Decimal("1.25")})
        seis = next(t for t in resp.json()["tallas"] if t["talla_nombre"] == "6XG")
        self.assertEqual((seis["op_folios"], seis["editable"]), (["OP-CPT-1"], False))

    def test_op_cancelada_no_bloquea_y_la_de_catalogo_por_su_bom_si(self):
        self._op("6XG", estatus=OrdenProduccion.EstatusOrdenProduccion.CANCELADO)
        resp = self._patch(self._cambio(self.tela, **{"6XG": "2.00"}))
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self._bom("6XG"), {"Tela": Decimal("2.00"), "Refuerzo": Decimal("0.30")})

        self._op("XG", folio="OP-CPT-2", catalogo=True)
        resp = self._patch(self._cambio(self.tela, **{"XG": "1.50"}))
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json()["materia_prima_detalle"]["0"]["cantidad_por_talla"], [
            "Talla XG: ya está en la OP OP-CPT-2; su consumo ya no se puede cambiar."])

    def test_errores_de_la_linea_por_renglon(self):
        siete = PedidoDetalleTalla.objects.create(
            pedido_detalle=self.linea, talla=Talla.objects.create(nombre="7XG"), cantidad=2,
        )
        tela = self._cambio(self.tela)
        tela["cantidad_por_talla"] = {str(self.dt_otra_linea.pk): "1.00", str(siete.pk): "1.00"}
        resp = self._patch(self._cambio(self.hilo, XG="1.00"), tela)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"materia_prima_detalle": {
            "0": {"componente": ["El material no está en el BOM de esta línea; agrégalo desde el módulo de BOM."]},
            "1": {"cantidad_por_talla": [
                f"No es talla de esta línea: {self.dt_otra_linea.pk}.",
                "Talla 7XG: todavía no tiene SKU; dala de alta primero.",
            ]},
        }})

    def test_errores_del_body(self):
        casos = [
            ([self._cambio(self.tela, **{"2XCH": "-1"})],
             {"materia_prima_detalle": {"0": {"cantidad_por_talla": [
                 "Talla 2XCH: Asegúrese de que este valor es mayor o igual a 0."]}}}),
            ([self._cambio(self.tela, XG="1.30"), self._cambio(self.tela, XG="1.40")],
             {"materia_prima_detalle": {"1": {"componente": [
                 "Material repetido (renglón 1); junta las cantidades en un solo renglón."]}}}),
            ([self._cambio(self.tela)],
             {"materia_prima_detalle": {"0": {"cantidad_por_talla": ["Indica al menos una talla."]}}}),
            ([], {"materia_prima_detalle": ["Se requiere al menos un material."]}),
        ]
        for materiales, esperado in casos:
            with self.subTest(esperado=esperado):
                resp = self._patch(*materiales)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(resp.json(), esperado)
        self.assertEqual(self._bom("XG"), {"Tela": Decimal("1.20")})

    def test_talla_que_se_queda_sin_materiales_responde_400(self):
        resp = self._patch(self._cambio(self.tela, **{"2XCH": "0"}))
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"materia_prima_detalle": [
            "La talla 2XCH se quedaría sin materiales: todos sus consumos están en 0."]})
        self.assertEqual(self._bom("2XCH"), {"Tela": Decimal("1.00")})
        # A la 6XG le queda el refuerzo: quitarle la tela sí se puede.
        resp = self._patch(self._cambio(self.tela, **{"6XG": "0"}))
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self._bom("6XG"), {"Refuerzo": Decimal("0.30")})

    def test_material_repetido_en_el_bom_de_una_talla(self):
        BomDetalle.objects.create(
            bom=ListaMaterialBom.objects.get(variante_produccion=self._variante("XG")),
            componente=self.tela, cantidad=Decimal("0.10"), unidad=self.mtr,
        )
        tela = self._get().json()["materia_prima_detalle"][0]
        self.assertEqual(tela["cantidad_por_talla"][str(self.dt["XG"].pk)], "1.30")  # la suma
        resp = self._patch(self._cambio(self.tela, XG="1.50"))
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json()["materia_prima_detalle"]["0"]["cantidad_por_talla"], [
            "Talla XG: el material está 2 veces en su BOM; corrígelo en el módulo de BOM."])

    def test_permisos_empresa_y_pedido_cancelado(self):
        sin_produccion = Usuario.objects.create(
            username="cpt-ventas", email="cpt-ventas@cpt.test", empresa=self.empresa, sucursal_default=self.sucursal,
        )
        self.assertEqual(self._get(usuario=sin_produccion).status_code, 403)
        resp = self._patch(self._cambio(self.tela, XG="1.50"), usuario=sin_produccion)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"permiso": "Acción disponible solo para producción."})

        otra = Empresa.objects.create(codigo="cpt-otra", razon_social="Otra CPT SA")
        ajeno = Usuario.objects.create(
            username="cpt-ajeno", email="cpt-ajeno@otra.test", empresa=otra, is_admin_empresa=True,
        )
        self.assertEqual(self._get(usuario=ajeno).status_code, 404)
        self.assertEqual(self._patch(self._cambio(self.tela, XG="1.50"), usuario=ajeno).status_code, 404)

        resp = self._client().get(self.url_consumo)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"pedido_detalle_id": ["Este parámetro es obligatorio."]})
        resp = self._client().get(self.url_consumo, {"pedido_detalle_id": 2_000_000_000})
        self.assertEqual(resp.json(), {"pedido_detalle_id": ["No es una línea de producción especial de este pedido."]})

        Pedido.objects.filter(pk=self.pedido.pk).update(estatus=Pedido.ESTATUS_CANCELADO)
        self.assertEqual(self._get().status_code, 200)
        resp = self._patch(self._cambio(self.tela, XG="1.50"))
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"pedido": ["El pedido está CANCELADO; no se puede cambiar su consumo."]})
        self.assertEqual(self._bom("XG"), {"Tela": Decimal("1.20")})

    def test_consultas_no_crecen_con_las_tallas(self):
        linea = PedidoDetalle.objects.create(
            pedido=self.pedido, producto_nombre_externo="Bata 11 tallas", color=self.linea.color,
        )
        tallas = [
            PedidoDetalleTalla.objects.create(pedido_detalle=linea, talla=Talla.objects.create(nombre=f"T{i}"), cantidad=1)
            for i in range(11)
        ]
        resp = self._client().post(self.url, {"pedido_detalle_id": linea.pk, "materia_prima_detalle": [
            self._material(self.tela, "1.20"), self._material(self.refuerzo, "0.30"),
        ]}, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)

        def consultas(metodo, *args, **kwargs):
            with CaptureQueriesContext(connection) as ctx:
                resp = metodo(*args, **kwargs)
            self.assertEqual(resp.status_code, 200, resp.content)
            return len(ctx)

        self.assertEqual(consultas(self._get, linea=linea), consultas(self._get))
        tela_11 = {"componente": self.tela.pk, "cantidad_por_talla": {str(dt.pk): "1.50" for dt in tallas}}
        tela_3 = self._cambio(self.tela, **{t: "1.50" for t in self.dt})
        self.assertEqual(consultas(self._patch, tela_11, linea=linea), consultas(self._patch, tela_3))


class BomCantidadNoNegativaTests(_BomTenantBase, TestCase):
    """``cantidad`` del BOM en 0 o más en todos sus consumidores (``lista-material``,
    ``bom-detalle`` y ``variante-onboarding``): un consumo negativo restaba en la
    pre-orden y en la habilitación de la OP."""

    MENSAJE = "Asegúrese de que este valor es mayor o igual a 0."

    def test_lista_material_rechaza_negativo_y_acepta_cero(self):
        resp = self._client().post(
            self.URL_BOM, self._body_bom(materia_prima_detalle=[self._insumo(cantidad="-0.01")]), format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"materia_prima_detalle": {"0": {"cantidad": [self.MENSAJE]}}})
        self.assertFalse(ListaMaterialBom.objects.exists())

        resp = self._client().post(
            self.URL_BOM, self._body_bom(materia_prima_detalle=[self._insumo(cantidad="0")]), format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.content)

    def test_bom_detalle_rechaza_negativo_y_acepta_cero(self):
        detalle = self._bom().materia_prima_detalle.get()
        url = f"{self.URL_BOM_DETALLE}{detalle.pk}/"
        resp = self._client().patch(url, {"cantidad": "-1"}, format="json")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"cantidad": [self.MENSAJE]})
        detalle.refresh_from_db()
        self.assertEqual(detalle.cantidad, Decimal("1"))

        resp = self._client().patch(url, {"cantidad": "0"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        detalle.refresh_from_db()
        self.assertEqual(detalle.cantidad, Decimal("0"))


def _mensaje_sin_serie(documento):
    """Texto de ``SerieFolio.consumir_siguiente_folio`` sin serie activa (#1900)."""
    return (
        f"No se encontró una serie de folio activa para {documento} en la empresa y sucursal "
        "indicadas. Configure la serie antes de generar el documento."
    )


class AltaOrdenServicioSinSerieDeFolioTests(TestCase):
    """#1900: el alta de OB, OR y OCM (``POST orden-*/`` y ``POST orden-*/onboarding/``) sin
    serie de folio activa de su tipo en la sucursal, o con su rango agotado, respondía 500:
    nadie atrapaba la ``ValidationError`` de Django de ``SerieFolio.consumir_siguiente_folio``.
    Ahora responde ``400 {"serie_folio": [<el mensaje de la serie>]}`` sin crear nada, como
    Finanzas (EC-1115). Fixture de ``OnboardingPostProgramacionTests``."""

    #: (destino, colección, modelo, renglón, ``tipo_documento`` de ``SERIES``, documento del mensaje).
    TIPOS = (
        ("BORDADO", "/api/v1/produccion/orden-bordado/", OrdenesBordado, OrdenBordadoDetalle,
         "ORDEN_BORDADO", "Orden de Bordado"),
        ("REFLEJANTE", "/api/v1/produccion/orden-reflejante/", OrdenesReflejante, OrdenReflejanteDetalle,
         "ORDEN_REFLEJANTE", "Orden de Reflejante"),
        ("CORTE_MANGA", "/api/v1/produccion/orden-corte-manga/", OrdenesCorteManga, OrdenCorteMangaDetalle,
         "ORDEN_CORTE_MANGA", "Orden de Corte de Manga"),
    )
    #: Campo del folio de cada modelo.
    FOLIO = {OrdenesBordado: "folio_bordado", OrdenesReflejante: "folio_reflejante", OrdenesCorteManga: "folio_ocm"}
    #: ``create`` y ``onboarding``: el mismo ``save`` del servicio.
    ALTAS = ("", "onboarding/")

    setUpTestData = classmethod(OnboardingPostProgramacionTests.setUpTestData.__func__)
    _pedido = OnboardingPostProgramacionTests._pedido
    _post = OnboardingPostProgramacionTests._post

    def _serie(self, tipo_documento):
        return SerieFolio.objects.get(sucursal=self.sucursal, tipo_documento=tipo_documento)

    def _programado(self, destino):
        pedido = self._pedido()
        _programar(pedido, (destino,))
        return pedido

    @staticmethod
    def _conteos(modelo, detalle_model):
        from auditoria.models import AuditoriaEvento, BitacoraDocumento

        return [m.objects.count() for m in (modelo, detalle_model, AuditoriaEvento, BitacoraDocumento)]

    def _rechazada_sin_rastro(self, destino, url, modelo, detalle_model, mensaje):
        pedido = self._programado(destino)
        antes = self._conteos(modelo, detalle_model)

        resp = self._post(url, pedido)

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"serie_folio": [mensaje]})
        self.assertEqual(self._conteos(modelo, detalle_model), antes)
        self.assertFalse(modelo.objects.filter(pedido=pedido).exists())

    def test_sin_serie_activa_responde_400_serie_folio_sin_crear_nada(self):
        for destino, url, modelo, detalle_model, tipo_documento, documento in self.TIPOS:
            SerieFolio.objects.filter(pk=self._serie(tipo_documento).pk).update(activo=False)
            for alta in self.ALTAS:
                with self.subTest(destino=destino, alta=alta or "create"):
                    self._rechazada_sin_rastro(
                        destino, url + alta, modelo, detalle_model, _mensaje_sin_serie(documento),
                    )

    def test_rango_agotado_responde_400_serie_folio_sin_consumirla(self):
        for destino, url, modelo, detalle_model, tipo_documento, _ in self.TIPOS:
            serie = self._serie(tipo_documento)
            SerieFolio.objects.filter(pk=serie.pk).update(folio_actual=5, folio_final=5)
            for alta in self.ALTAS:
                with self.subTest(destino=destino, alta=alta or "create"):
                    self._rechazada_sin_rastro(destino, url + alta, modelo, detalle_model, "Rango de folios agotado")
                    serie.refresh_from_db()
                    self.assertEqual(serie.folio_actual, 5)

    def test_con_serie_responde_201_como_hoy(self):
        for destino, url, modelo, _, tipo_documento, _ in self.TIPOS:
            serie = self._serie(tipo_documento)
            for alta in self.ALTAS:
                with self.subTest(destino=destino, alta=alta or "create"):
                    pedido = self._programado(destino)

                    resp = self._post(url + alta, pedido)

                    self.assertEqual(resp.status_code, 201, resp.content)
                    orden = modelo.objects.get(pedido=pedido)
                    self.assertEqual(orden.detalles.count(), 1)
                    serie.refresh_from_db()
                    self.assertEqual(getattr(orden, self.FOLIO[modelo]), f"{serie.serie}-{serie.folio_actual:06d}")

    def test_folio_ocupado_se_salta(self):
        """#1957: la serie vuelve a 0, como la de otra sucursal (u otra empresa) con la misma
        configuración. Antes respondía 500 en cada intento."""
        for destino, url, modelo, _, tipo_documento, _ in self.TIPOS:
            serie = self._serie(tipo_documento)
            for numero in (1, 2):
                with self.subTest(destino=destino, numero=numero):
                    SerieFolio.objects.filter(pk=serie.pk).update(folio_actual=0)
                    pedido = self._programado(destino)

                    resp = self._post(url, pedido)

                    self.assertEqual(resp.status_code, 201, resp.content)
                    folio = getattr(modelo.objects.get(pedido=pedido), self.FOLIO[modelo])
                    self.assertEqual(folio, f"{serie.serie}-{numero:06d}")

    def test_otra_validation_error_de_django_sigue_siendo_500(self):
        """Sólo se traduce la del folio: una ``ValidationError`` de Django de otro paso
        (p. ej. un ``Model.clean()`` roto) es un fallo interno y sigue saliendo como 500."""
        from django.core.exceptions import ValidationError as DjangoValidationError

        pedido = self._programado("BORDADO")
        with mock.patch(
            "produccion.services.orden_bordado_service.crear_orden_con_guardia_duplicado",
            side_effect=DjangoValidationError("clean roto"),
        ):
            with self.assertRaises(DjangoValidationError):
                self._post("/api/v1/produccion/orden-bordado/", pedido)
        self.assertFalse(OrdenesBordado.objects.filter(pedido=pedido).exists())


class CrearOpSinSerieDeFolioTests(TestCase):
    """#1900: ``pre-ordenes/{id}/crear-op/`` (la única alta viva de OP) sin serie de folio
    activa de OP en la sucursal de la pre-orden, o con su rango agotado, respondía 500.
    Ahora responde ``400 {"serie_folio": [<el mensaje de la serie>]}`` y se revierte toda
    la transacción: ni OP, renglones, consumos, movimientos de inventario o auditoría, y la
    pre-orden sigue Lista sin OP. Fixture de ``PreOrdenCrearOpRetencionTests`` más un SKU
    fabricado (BOM y existencias), para que el alta sí consuma material."""

    URL = PreOrdenCrearOpRetencionTests.URL
    _pre = PreOrdenCrearOpRetencionTests._pre
    _crear_op = PreOrdenCrearOpRetencionTests._crear_op
    _sin_op = PreOrdenCrearOpRetencionTests._sin_op

    @classmethod
    def setUpTestData(cls):
        PreOrdenCrearOpRetencionTests.setUpTestData.__func__(cls)
        cls.serie = SerieFolio.objects.get(sucursal=cls.sucursal, tipo_documento="Orden de Produccion")
        pz = UnidadMedida.objects.get(clave="pz")
        playera = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera 1900")
        cls.variante = ProductoVariante.objects.create(
            producto=playera, empresa=cls.empresa, sku="I1900-M", precio_base="1",
            color=Color.objects.create(nombre="Azul", codigo="AZU", codigo_hex="#0000FF"),
            talla=Talla.objects.create(nombre="M"),
        )
        cls.tela = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Tela 1900")
        bom = ListaMaterialBom.objects.create(empresa=cls.empresa, producto_variante=cls.variante)
        BomDetalle.objects.create(bom=bom, componente=cls.tela, cantidad=Decimal("1.5"), unidad=pz)
        almacen = Almacen.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, codigo="A1900", nombre="A")
        cls.existencia = Existencia.objects.create(almacen=almacen, producto=cls.tela, cantidad=Decimal("100"))

    def _resurtido_fabricado(self):
        """Resurtido Lista con 10 piezas del SKU fabricado (15 m de tela)."""
        from produccion.models import PreOrdenProduccion, PreOrdenProduccionDetalle

        pre = self._pre(origen=PreOrdenProduccion.Origen.RESURTIDO)
        PreOrdenProduccionDetalle.objects.create(
            pre_orden=pre, producto_variante=self.variante, tipo_linea="fabricado", cantidad=Decimal("10"),
        )
        return pre

    @staticmethod
    def _conteos():
        from auditoria.models import AuditoriaEvento, BitacoraDocumento
        from produccion.models import PreOrdenEvento

        return [
            m.objects.count() for m in (
                OrdenProduccion, OrdenProduccionDetalle, OrdenProduccionPedido, ConsumoProduccion,
                ConsumoProduccionDetalle, MovimientoInventario, MovimientoInventarioDetalle, AuditoriaEvento,
                BitacoraDocumento, PreOrdenEvento,
            )
        ]

    def _rechazada_sin_rastro(self, mensaje):
        pre = self._resurtido_fabricado()
        antes = self._conteos()

        resp = self._crear_op(pre)

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"serie_folio": [mensaje]})
        self.assertEqual(self._conteos(), antes)
        self._sin_op(pre)
        self.existencia.refresh_from_db()
        self.assertEqual(self.existencia.cantidad, Decimal("100"))

    def test_sin_serie_activa_responde_400_serie_folio_sin_crear_nada(self):
        SerieFolio.objects.filter(pk=self.serie.pk).update(activo=False)
        self._rechazada_sin_rastro(_mensaje_sin_serie("Orden de Produccion"))

    def test_rango_agotado_responde_400_serie_folio_sin_consumirla(self):
        SerieFolio.objects.filter(pk=self.serie.pk).update(folio_actual=5, folio_final=5)
        self._rechazada_sin_rastro("Rango de folios agotado")
        self.serie.refresh_from_db()
        self.assertEqual(self.serie.folio_actual, 5)

    def test_folio_ocupado_se_salta(self):
        """#1957: como en otra sucursal con la misma serie; antes 500 en cada intento."""
        folios = []
        for _ in range(2):
            SerieFolio.objects.filter(pk=self.serie.pk).update(folio_actual=0)
            pre = self._resurtido_fabricado()
            resp = self._crear_op(pre)
            self.assertEqual(resp.status_code, 201, resp.content)
            pre.refresh_from_db()
            folios.append(pre.op.folio_op)
        self.assertEqual(folios, ["OP-000001", "OP-000002"])

    def test_con_serie_crea_la_op_y_consume_como_hoy(self):
        from produccion.models import PreOrdenProduccion

        pre = self._resurtido_fabricado()

        resp = self._crear_op(pre)

        self.assertEqual(resp.status_code, 201, resp.content)
        op = OrdenProduccion.objects.get(pk=resp.json()["op_id"])
        self.assertEqual(op.folio_op, "OP-000001")
        self.assertEqual(op.orden_produccion_detalle.count(), 1)
        self.assertTrue(ConsumoProduccion.objects.filter(op=op).exists())
        self.assertTrue(MovimientoInventario.objects.filter(op=op).exists())
        pre.refresh_from_db()
        self.assertEqual((pre.estatus, pre.op_id), (PreOrdenProduccion.Estatus.CONVERTIDA, op.pk))
        self.existencia.refresh_from_db()
        self.assertEqual(self.existencia.cantidad, Decimal("85"))

    def test_otra_validation_error_de_django_sigue_siendo_500(self):
        """Sólo se traduce la del folio: una de otro paso del alta sigue saliendo como 500."""
        from django.core.exceptions import ValidationError as DjangoValidationError

        pre = self._resurtido_fabricado()
        with mock.patch.object(
            OrdenProduccionService, "_discount_existencias", side_effect=DjangoValidationError("clean roto"),
        ):
            with self.assertRaises(DjangoValidationError):
                self._crear_op(pre)
        self._sin_op(pre)


class EscriturasOpSinCodigoDeLecturaTests(TestCase):
    """#1873: ``orden-produccion/{id}/estatus/`` (POST) y ``ruta-critica/`` (PATCH) ya no
    piden el código de lectura ``R-PRODUCCION-OP``, sólo su propia regla: departamento
    Producción (``_require_produccion``) y, para cancelar, ``D-PRODUCCION-OP``. El ``GET`` (y
    el ``HEAD``, que también es lectura) lo sigue pidiendo, con el mismo ``403`` antes de
    buscar la OP. Mismo arreglo que EC-1097 en el onboarding de OB, OR y OCM."""

    E = OrdenProduccion.EstatusOrdenProduccion
    LECTURA_403 = {"detail": "No tienes permiso para consultar esta información."}
    PRODUCCION_400 = {"permiso": "Acción disponible solo para producción."}

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="i1873", razon_social="I1873 SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="Monterrey")

        def usuario(nombre, claves=(), produccion=False):
            user = Usuario.objects.create(
                username=f"i1873-{nombre}", email=f"i1873-{nombre}@acme.test",
                empresa=cls.empresa, sucursal_default=cls.sucursal,
            )
            if claves:
                _conceder_permisos(user, cls.empresa, claves)
            if produccion:
                _departamento_produccion(user, cls.empresa)
            return user

        cls.lector = usuario("lector", ["R-PRODUCCION-OP"])  # lee, sin el departamento
        cls.operador = usuario("operador", produccion=True)  # departamento, sin el R-
        cls.cancelador = usuario("cancelador", ["D-PRODUCCION-OP"], produccion=True)
        cls.nada = usuario("nada")

    def setUp(self):
        self.op = OrdenProduccion.objects.create(empresa=self.empresa, sucursal=self.sucursal, folio_op="OP-1873-1")
        self.url_estatus = f"/api/v1/produccion/orden-produccion/{self.op.pk}/estatus/"
        self.url_ruta = f"/api/v1/produccion/orden-produccion/{self.op.pk}/ruta-critica/"

    def _cli(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def _otra_op(self, url):
        return url.replace(f"/{self.op.pk}/", f"/{self.op.pk + 1000}/")

    # --- lectura -------------------------------------------------------------------------

    def test_get_sin_codigo_de_lectura_responde_403_antes_de_buscar_la_op(self):
        for url in (self.url_estatus, self.url_ruta):
            for user in (self.operador, self.nada):
                with self.subTest(url=url, user=user.username):
                    resp = self._cli(user).get(url)
                    self.assertEqual(resp.status_code, 403, resp.content)
                    self.assertEqual(resp.json(), self.LECTURA_403)
                    # Sin el ``R-``, 403 aunque la OP no exista, como con ``codigos_lectura``.
                    self.assertEqual(self._cli(user).get(self._otra_op(url)).status_code, 403)
            with self.subTest(url=url, user="lector"):
                self.assertEqual(self._cli(self.lector).get(url).status_code, 200)
                self.assertEqual(self._cli(self.lector).get(self._otra_op(url)).status_code, 404)

    def test_head_es_lectura_pide_el_codigo_y_no_escribe(self):
        for url in (self.url_estatus, self.url_ruta):
            with self.subTest(url=url):
                self.assertEqual(self._cli(self.operador).head(url).status_code, 403)
                self.assertEqual(self._cli(self.lector).head(url).status_code, 200)
        self.assertFalse(OrdenProduccionRutaCritica.objects.filter(op=self.op).exists())

    # --- escritura -----------------------------------------------------------------------

    def test_produccion_sin_codigo_de_lectura_cambia_estatus_y_ruta_critica(self):
        """Antes: el ``403`` de lectura, aunque el departamento le permite escribir."""
        cli = self._cli(self.operador)
        resp = cli.post(self.url_estatus, {"estatus_op": int(self.E.PREPARACION)}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.op.refresh_from_db()
        self.assertEqual(self.op.estatus_op, self.E.PREPARACION)

        resp = cli.patch(self.url_ruta, {"corte_recibido": True}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertTrue(OrdenProduccionRutaCritica.objects.get(op=self.op).corte_recibido)

        # El alcance de la escritura no cambia: la OP de otra empresa, o una que no existe, es 404.
        otra = Empresa.objects.create(codigo="i1873-otra", razon_social="Otra SA")
        ajena = OrdenProduccion.objects.create(
            empresa=otra, sucursal=Sucursal.objects.create(empresa=otra, codigo="GDL", nombre="GDL"),
            folio_op="OP-1873-X",
        )
        body = {"estatus_op": int(self.E.DETENIDO), "motivo": "Falta tela"}
        for pk in (ajena.pk, self.op.pk + 1000):
            with self.subTest(pk=pk):
                base = f"/api/v1/produccion/orden-produccion/{pk}/"
                self.assertEqual(cli.post(f"{base}estatus/", body, format="json").status_code, 404)
                self.assertEqual(cli.patch(f"{base}ruta-critica/", {"kit_completo": True}, format="json").status_code, 404)
        ajena.refresh_from_db()
        self.assertEqual(ajena.estatus_op, self.E.PENDIENTE)
        self.assertFalse(OrdenProduccionRutaCritica.objects.filter(op=ajena).exists())

    def test_cancelar_sin_codigo_de_lectura_pide_solo_d_produccion_op(self):
        body = {"estatus_op": int(self.E.CANCELADO), "motivo": "El cliente canceló"}
        resp = self._cli(self.operador).post(self.url_estatus, body, format="json")
        self.assertEqual(resp.status_code, 403, resp.content)
        self.assertEqual(
            resp.json(), {"detail": "No tienes permiso para cancelar órdenes de producción (D-PRODUCCION-OP)."},
        )
        self.op.refresh_from_db()
        self.assertEqual(self.op.estatus_op, self.E.PENDIENTE)

        resp = self._cli(self.cancelador).post(self.url_estatus, body, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.op.refresh_from_db()
        self.assertEqual(self.op.estatus_op, self.E.CANCELADO)

    def test_sin_el_departamento_sigue_el_400_de_produccion(self):
        """Sin la regla de escritura, el ``400`` de ``_require_produccion`` con o sin el
        ``R-`` (antes, sin el ``R-`` salía el ``403`` de lectura)."""
        for user in (self.lector, self.nada):
            for metodo, url, body in (
                ("post", self.url_estatus, {"estatus_op": int(self.E.PREPARACION)}),
                ("patch", self.url_ruta, {"corte_recibido": True}),
            ):
                with self.subTest(user=user.username, metodo=metodo):
                    resp = getattr(self._cli(user), metodo)(url, body, format="json")
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertEqual(resp.json(), self.PRODUCCION_400)
        self.op.refresh_from_db()
        self.assertEqual(self.op.estatus_op, self.E.PENDIENTE)
        self.assertFalse(OrdenProduccionRutaCritica.objects.filter(op=self.op).exists())


class MateriaPrimaPorColorTests(TestCase):
    """Fase 1 MP: el renglón del BOM puede pedir un color de la materia prima
    (``componente_variante``). La OP, el recálculo, la pre-orden, las necesidades de
    compra y la planeación toman SOLO de esa variante; sin color, todo sigue igual."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="mpcolor", razon_social="MP Color SA")
        cls.ajena = Empresa.objects.create(codigo="mpcolor-b", razon_social="Otra MP Color SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MPC", nombre="Matriz MPC")
        cls.almacen = Almacen.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, codigo="AMPC", nombre="A")
        cls.usuario = Usuario.objects.create(
            username="mpcolor@acme.test", email="mpcolor@acme.test", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.mtr = UnidadMedida.objects.create(clave="mtc", nombre="Metro MPC")
        tipo = _tipo_producto()
        cls.negro = Color.objects.create(nombre="NEGRO", codigo="NEG", codigo_hex="#000000")
        cls.gris = Color.objects.create(nombre="GRIS", codigo="GRI", codigo_hex="#808080")
        # Materia prima raíz con dos colores (como Proscai: ``1SF00-`` + artículos).
        cls.shifon = Producto.objects.create(
            tipo=tipo, empresa=cls.empresa, nombre="SHIFON", cod_proscai="1SF00-", unidad_medida=cls.mtr)
        cls.neg = ProductoVariante.objects.create(
            producto=cls.shifon, empresa=cls.empresa, color=cls.negro, sku="1SF00-NEG", cod_proscai="1SF00-NEG",
            precio_base="1")
        cls.gri = ProductoVariante.objects.create(
            producto=cls.shifon, empresa=cls.empresa, color=cls.gris, sku="1SF00-GRI", cod_proscai="1SF00-GRI",
            precio_base="1")
        cls.otra_mp = Producto.objects.create(tipo=tipo, empresa=cls.empresa, nombre="HILO", unidad_medida=cls.mtr)
        cls.hilo_neg = ProductoVariante.objects.create(
            producto=cls.otra_mp, empresa=cls.empresa, color=cls.negro, sku="HIL-NEG", precio_base="1")
        mp_ajena = Producto.objects.create(tipo=tipo, empresa=cls.ajena, nombre="SHIFON AJENO", unidad_medida=cls.mtr)
        cls.var_ajena = ProductoVariante.objects.create(
            producto=mp_ajena, empresa=cls.ajena, color=cls.negro, sku="AJ-NEG", precio_base="1")
        playera = Producto.objects.create(tipo=tipo, empresa=cls.empresa, nombre="PLAYERA MPC")
        cls.pt = ProductoVariante.objects.create(
            producto=playera, empresa=cls.empresa, color=cls.negro, sku="PL-MPC-1", precio_base="1")
        cls.pt2 = ProductoVariante.objects.create(
            producto=playera, empresa=cls.empresa, color=cls.gris, sku="PL-MPC-2", precio_base="1")
        SerieFolio.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, tipo_documento="ORDEN_PRODUCCION", serie="OPC")

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(self.usuario)

    # ------------------------------------------------------------------ apoyo

    def _bom(self, pv, *renglones):
        """BOM de ``pv`` con renglones ``(variante o None, cantidad por pieza)`` de SHIFON."""
        bom = ListaMaterialBom.objects.create(empresa=self.empresa, producto_variante=pv)
        for variante, cantidad in renglones:
            BomDetalle.objects.create(
                bom=bom, componente=self.shifon, componente_variante=variante, cantidad=Decimal(cantidad),
                unidad=self.mtr)
        return bom

    def _existencias(self, neg="0", gri="0", producto="0"):
        for variante, cantidad in ((self.neg, neg), (self.gri, gri), (None, producto)):
            Existencia.objects.update_or_create(
                producto=self.shifon, producto_variante=variante, almacen=self.almacen, ubicacion=None,
                defaults={"cantidad": Decimal(cantidad)})

    def _cantidades(self):
        return {
            e.producto_variante_id: e.cantidad
            for e in Existencia.objects.filter(producto=self.shifon, almacen=self.almacen)
        }

    def _crear_op(self, bom, piezas):
        return OrdenProduccionService.save_orden_produccion(
            {
                "empresa": self.empresa, "sucursal": self.sucursal,
                "orden_produccion_detalle": [
                    {"producto_variante": bom.producto_variante, "bom": bom, "cantidad": Decimal(piezas),
                     "unidad": self.mtr},
                ],
            },
            self.usuario,
        )["op"]

    def _renglon_api(self, **extra):
        return {"componente": self.shifon.pk, "cantidad": "2.00", "unidad": self.mtr.pk, **extra}

    # ------------------------------------------------------------------ BOM

    def test_modelo_valida_que_el_color_sea_del_material(self):
        from django.core.exceptions import ValidationError as DjangoValidationError
        bom = ListaMaterialBom.objects.create(empresa=self.empresa, producto_variante=self.pt)
        malo = BomDetalle(bom=bom, componente=self.shifon, componente_variante=self.hilo_neg, cantidad=1, unidad=self.mtr)
        with self.assertRaises(DjangoValidationError) as ctx:
            malo.full_clean()
        self.assertIn("componente_variante", ctx.exception.message_dict)
        BomDetalle(bom=bom, componente=self.shifon, componente_variante=self.neg, cantidad=1, unidad=self.mtr).full_clean()

    def test_api_rechaza_color_de_otro_material_de_otra_empresa_o_sin_material(self):
        casos = {
            "de otro material": self._renglon_api(componente_variante=self.hilo_neg.pk),
            "de otra empresa": self._renglon_api(componente_variante=self.var_ajena.pk),
            "sin material": {"componente_variante": self.neg.pk, "cantidad": "2.00", "unidad": self.mtr.pk},
        }
        for caso, renglon in casos.items():
            with self.subTest(caso=caso):
                resp = self.client.post("/api/v1/produccion/lista-material/", {
                    "producto_variante": self.pt.pk, "materia_prima_detalle": [renglon],
                }, format="json")
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn("componente_variante", resp.data["materia_prima_detalle"][0])
        self.assertFalse(ListaMaterialBom.objects.filter(producto_variante=self.pt).exists())
        # bom-detalle: cambiar solo el material deja el color de otro material -> 400.
        bom = self._bom(self.pt, (self.neg, "1"))
        detalle = bom.materia_prima_detalle.get()
        resp = self.client.patch(
            f"/api/v1/produccion/bom-detalle/{detalle.pk}/", {"componente": self.otra_mp.pk}, format="json")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("componente_variante", resp.json())

    def test_dos_colores_del_mismo_material_no_son_repetidos(self):
        resp = self.client.post("/api/v1/produccion/lista-material/", {
            "producto_variante": self.pt.pk,
            "materia_prima_detalle": [
                self._renglon_api(componente_variante=self.neg.pk),
                self._renglon_api(componente_variante=self.gri.pk, cantidad="1.00"),
                self._renglon_api(cantidad="0.50"),  # el mismo material sin color, también distinto
            ],
        }, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        renglones = sorted(
            (d["componente_variante"] or 0, d["componente_variante_sku"], d["componente_variante_color"], d["cantidad"])
            for d in resp.json()["materia_prima_detalle"]
        )
        self.assertEqual(renglones, sorted([
            (self.neg.pk, "1SF00-NEG", "NEGRO", "2.00"), (self.gri.pk, "1SF00-GRI", "GRIS", "1.00"),
            (0, None, None, "0.50"),
        ]))
        repetido = self.client.post("/api/v1/produccion/lista-material/", {
            "producto_variante": self.pt2.pk,
            "materia_prima_detalle": [
                self._renglon_api(componente_variante=self.neg.pk), self._renglon_api(componente_variante=self.neg.pk),
            ],
        }, format="json")
        self.assertEqual(repetido.status_code, 400, repetido.content)
        self.assertIn("Material repetido", str(repetido.json()))

    def test_alta_sobre_bom_existente_fusiona_por_material_y_color(self):
        url = "/api/v1/produccion/lista-material/"
        primero = self.client.post(url, {
            "producto_variante": self.pt.pk, "materia_prima_detalle": [self._renglon_api(componente_variante=self.neg.pk)],
        }, format="json")
        self.assertEqual(primero.status_code, 201, primero.content)
        segundo = self.client.post(url, {
            "producto_variante": self.pt.pk,
            "materia_prima_detalle": [
                self._renglon_api(componente_variante=self.neg.pk, cantidad="1.00"),
                self._renglon_api(componente_variante=self.gri.pk, cantidad="3.00"),
            ],
        }, format="json")
        self.assertEqual(segundo.status_code, 201, segundo.content)
        self.assertEqual(
            dict(BomDetalle.objects.filter(bom__producto_variante=self.pt).values_list("componente_variante", "cantidad")),
            {self.neg.pk: Decimal("3.00"), self.gri.pk: Decimal("3.00")},
        )

    def test_listados_del_bom_traen_el_color_sin_consultas_por_renglon(self):
        self._bom(self.pt, (self.neg, "1"), (None, "2"))
        urls = ("/api/v1/produccion/lista-material/", "/api/v1/produccion/bom-detalle/")
        with CaptureQueriesContext(connection) as uno:
            for url in urls:
                self.assertEqual(self.client.get(url).status_code, 200)
        self._bom(self.pt2, (self.gri, "1"), (self.neg, "2"), (None, "3"))
        with CaptureQueriesContext(connection) as varios:
            datos = [self.client.get(url).json() for url in urls]
        self.assertEqual(len(varios), len(uno))
        detalles = [d for bom in datos[0] for d in bom["materia_prima_detalle"]] + list(datos[1])
        self.assertEqual(
            {(d["componente_variante_sku"], d["componente_variante_color"]) for d in detalles},
            {("1SF00-NEG", "NEGRO"), ("1SF00-GRI", "GRIS"), (None, None)},
        )
        bulk = self.client.get(
            "/api/v1/produccion/lista-material/bulk/", {"producto_variante_ids": f"{self.pt.pk},{self.pt2.pk}"})
        self.assertEqual(
            {d["componente_variante_sku"] for item in bulk.json() for d in item["detalles"]},
            {"1SF00-NEG", "1SF00-GRI", None},
        )

    # ------------------------------------------------------------------ OP

    def test_op_consume_solo_del_color_del_bom(self):
        self._existencias(neg="10", gri="100", producto="50")
        bom = self._bom(self.pt, (self.neg, "2"))
        op = self._crear_op(bom, "3")
        self.assertEqual(self._cantidades(), {
            self.neg.pk: Decimal("4"), self.gri.pk: Decimal("100"), None: Decimal("50"),
        })
        consumo = ConsumoProduccionDetalle.objects.get(consumo_produccion__op=op)
        self.assertEqual((consumo.producto_id, consumo.producto_variante_id, consumo.cantidad),
                         (self.shifon.pk, self.neg.pk, Decimal("6")))
        movimiento = MovimientoInventarioDetalle.objects.get(movimiento_inventario__op=op)
        self.assertEqual((movimiento.producto_variante_id, movimiento.cantidad), (self.neg.pk, Decimal("6")))

    def test_op_falla_si_no_alcanza_el_color_aunque_haya_otro(self):
        self._existencias(neg="10", gri="100", producto="50")
        bom = self._bom(self.pt, (self.neg, "2"))
        with self.assertRaises(DRFValidationError) as ctx:
            self._crear_op(bom, "6")  # pide 12 de NEGRO
        self.assertIn("SHIFON (1SF00-NEG)", str(ctx.exception.detail["inventario"]))
        self.assertIn("disponible: 10", str(ctx.exception.detail["inventario"]))
        self.assertEqual(self._cantidades(), {
            self.neg.pk: Decimal("10"), self.gri.pk: Decimal("100"), None: Decimal("50"),
        })
        self.assertFalse(OrdenProduccion.objects.filter(empresa=self.empresa).exists())

    def test_sin_color_toma_despues_de_los_renglones_con_color(self):
        """El renglón sin color va primero en el BOM, pero descuenta después: si tomara
        primero (de la existencia mayor, NEGRO) el renglón NEGRO ya no alcanzaría."""
        self._existencias(neg="10", gri="5")
        bom = self._bom(self.pt, (None, "4"), (self.neg, "3"))
        op = self._crear_op(bom, "2")  # sin color: 8; NEGRO: 6
        self.assertEqual(self._cantidades(), {self.neg.pk: Decimal("1"), self.gri.pk: Decimal("0"), None: Decimal("0")})
        self.assertEqual(
            dict(ConsumoProduccionDetalle.objects.filter(consumo_produccion__op=op)
                 .values_list("producto_variante_id", "cantidad")),
            {self.neg.pk: Decimal("6"), None: Decimal("8")},
        )

    def test_sin_color_se_comporta_como_antes(self):
        self._existencias(neg="10", gri="100", producto="50")
        bom = self._bom(self.pt, (None, "2"))
        op = self._crear_op(bom, "3")
        # De la existencia mayor (GRIS), como siempre.
        self.assertEqual(self._cantidades(), {
            self.neg.pk: Decimal("10"), self.gri.pk: Decimal("94"), None: Decimal("50"),
        })
        consumo = ConsumoProduccionDetalle.objects.get(consumo_produccion__op=op)
        self.assertEqual((consumo.producto_variante_id, consumo.cantidad), (None, Decimal("6")))

    def test_detalle_de_la_op_distingue_el_color(self):
        self._existencias(neg="100", gri="100")
        bom = self._bom(self.pt, (self.neg, "2"), (self.gri, "1"))
        op = self._crear_op(bom, "3")
        data = self.client.get("/api/v1/produccion/orden-produccion/onboarding/", {"op_id": op.pk}).json()
        habilitacion = {h["codigo"]: h for h in data["productos"][0]["habilitacion"]}
        self.assertEqual(habilitacion["1SF00-NEG"], {
            "codigo": "1SF00-NEG", "descripcion": "SHIFON - NEGRO", "unidad": "MTC", "total": 6, "variante": self.neg.pk,
        })
        self.assertEqual(habilitacion["1SF00-GRI"]["variante"], self.gri.pk)
        resumen = {r["producto_variante"]: r for r in data["consumos_resumen"]}
        self.assertEqual(resumen[self.neg.pk], {
            "producto": self.shifon.pk, "producto_nombre": "SHIFON - NEGRO", "producto_variante": self.neg.pk,
            "producto_variante_sku": "1SF00-NEG", "unidad": "MTC", "planeado": "6.0000", "ajustes": "0.0000",
            "actual": "6.0000",
        })
        self.assertEqual(resumen[self.gri.pk]["planeado"], "3.0000")
        self.assertEqual(
            {d["producto_variante_sku"] for d in data["consumos"][0]["detalles"]}, {"1SF00-NEG", "1SF00-GRI"})

    def test_recalculo_escala_cada_color_contra_su_existencia(self):
        from produccion.services.recalculo_consumo_service import RecalculoConsumoTelaService
        self._existencias(neg="100", gri="100", producto="100")
        bom = self._bom(self.pt, (self.neg, "2"), (self.gri, "1"))
        op = self._crear_op(bom, "10")  # NEGRO 20, GRIS 10
        resultado = RecalculoConsumoTelaService.recalcular(op.pk, self.empresa, 12, [self.shifon.pk], self.usuario)
        self.assertEqual(
            {(c["producto_variante_id"], c["delta"]) for c in resultado["cambios"]},
            {(self.neg.pk, "4.0000"), (self.gri.pk, "2.0000")},
        )
        self.assertEqual(self._cantidades(), {
            self.neg.pk: Decimal("76"), self.gri.pk: Decimal("88"), None: Decimal("100"),
        })
        self.assertEqual(
            dict(resultado["consumo_produccion"].detalles.values_list("producto_variante_id", "cantidad")),
            {self.neg.pk: Decimal("4"), self.gri.pk: Decimal("2")},
        )

    # ------------------------------------------------------------------ pre-orden y compras

    def _pre_orden(self, piezas):
        from produccion.models import PreOrdenProduccion, PreOrdenProduccionDetalle
        pre = PreOrdenProduccion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, origen="resurtido",
            estatus=PreOrdenProduccion.Estatus.FALTAN_MATERIALES)
        PreOrdenProduccionDetalle.objects.create(
            pre_orden=pre, tipo_linea="fabricado", producto_variante=self.pt, cantidad=Decimal(piezas))
        return pre

    def test_pre_orden_necesidades_y_oc_por_color(self):
        from compras.api.necesidades import crear_ocs_desde_necesidades
        from compras.models import NecesidadCompra, OrdenCompraDetalle
        from produccion.services.pre_orden_service import _ajustar_necesidades, materiales
        from terceros.models import Proveedor
        self._existencias(neg="4", gri="100", producto="50")
        self._bom(self.pt, (self.neg, "2"), (None, "1"))
        pre = self._pre_orden("5")  # NEGRO 10, sin color 5
        mats = {m["producto_variante_id"]: m for m in materiales(pre)}
        self.assertEqual(
            (mats[self.neg.pk]["codigo"], mats[self.neg.pk]["nombre"], mats[self.neg.pk]["existencia"],
             mats[self.neg.pk]["faltante"]),
            ("1SF00-NEG", "SHIFON - NEGRO", Decimal("4"), Decimal("6")),
        )
        # Sin color: todo el producto (154) menos lo que el NEGRO toma de su variante (4).
        self.assertEqual((mats[None]["existencia"], mats[None]["faltante"]), (Decimal("150"), Decimal("0")))

        creadas = _ajustar_necesidades(pre, list(mats.values()), self.usuario)
        self.assertEqual([(n.producto_id, n.producto_variante_id, n.cantidad) for n in creadas],
                         [(self.shifon.pk, self.neg.pk, Decimal("6"))])

        agrupadas = self.client.get("/api/v1/compras/necesidades/agrupadas/").json()
        self.assertEqual(
            [(f["material"], f["variante"], f["material_codigo"], f["material_nombre"], f["existencia"]) for f in agrupadas],
            [(self.shifon.pk, self.neg.pk, "1SF00-NEG", "SHIFON - NEGRO", 4.0)],
        )
        proveedor = Proveedor.objects.create(
            empresa=self.empresa, codigo="MPC1", nombre="Telas MPC",
            moneda=Moneda.objects.create(codigo_iso="MXN", nombre="Peso"),
            sat_regimen_fiscal=SatRegimenFiscal.objects.get_or_create(
                codigo="601", defaults={"descripcion": "General de Ley"})[0],
            sat_forma_pago=SatFormaPago.objects.get_or_create(codigo="03", defaults={"descripcion": "Transf"})[0],
            sat_metodo_pago=SatMetodoPago.objects.get_or_create(codigo="PUE", defaults={"descripcion": "PUE"})[0],
        )
        [oc] = crear_ocs_desde_necesidades(self.usuario, proveedor.pk, [creadas[0].pk])
        det = OrdenCompraDetalle.objects.get(orden_compra=oc)
        self.assertEqual((det.producto_id, det.producto_variante_id, det.descripcion),
                         (self.shifon.pk, self.neg.pk, "SHIFON - NEGRO"))
        self.assertEqual(NecesidadCompra.objects.get(pk=creadas[0].pk).orden_compra_detalle_id, det.pk)

    def test_planeacion_usa_la_existencia_del_color(self):
        from planeacion.services import capacidad
        self._existencias(neg="7", gri="100", producto="50")
        self._bom(self.pt, (self.neg, "2"), (None, "1"))
        materiales = capacidad.materiales(self.empresa, [self.pt.pk])[self.pt.pk]["materiales"]
        por_color = {m["componente_variante_id"]: m for m in materiales}
        self.assertEqual((por_color[self.neg.pk]["existencia"], por_color[self.neg.pk]["alcanza_para"],
                          por_color[self.neg.pk]["componente_nombre"]), (Decimal("7"), 3, "SHIFON - NEGRO"))
        self.assertEqual(por_color[None]["existencia"], Decimal("157"))
        self.assertEqual(capacidad.resumen_variante({"materiales": materiales})["limitante"]["componente_variante_id"],
                         self.neg.pk)
        componentes, _ = capacidad.necesidades({self.pt.pk: {"materiales": materiales}}, {self.pt.pk: 5})
        self.assertEqual({(c["componente_variante_id"], c["requerido"], c["faltante"]) for c in componentes},
                         {(self.neg.pk, Decimal("10.0000"), Decimal("3.0000")), (None, Decimal("5.0000"), Decimal("0"))})

    # ------------------------------------------------------------------ issues 2026-12-18

    def _resumen_actual(self, op):
        from produccion.services.consumo_resumen import resumen_consumos
        return {
            d["producto_variante_id"]: d["actual"]
            for d in resumen_consumos(ConsumoProduccionDetalle.objects.filter(consumo_produccion__op=op))
        }

    def test_cancelar_op_con_color_deja_el_resumen_en_ceros(self):
        """#1936: la devolución se registra en el renglón de cada color."""
        from produccion.services.cancelacion_service import devolver_consumo_op
        self._existencias(neg="100", gri="100")
        bom = self._bom(self.pt, (self.neg, "2"), (self.gri, "1"))
        op = self._crear_op(bom, "3")
        self.assertEqual(self._resumen_actual(op), {self.neg.pk: Decimal("6"), self.gri.pk: Decimal("3")})
        devolver_consumo_op(op, self.usuario, "Prueba de cancelación por color")
        self.assertEqual(self._resumen_actual(op), {self.neg.pk: Decimal("0"), self.gri.pk: Decimal("0")})
        self.assertEqual(self._cantidades(), {
            self.neg.pk: Decimal("100"), self.gri.pk: Decimal("100"), None: Decimal("0"),
        })

    def test_cancelar_op_reparte_entre_color_y_sin_color_de_la_misma_variante(self):
        """#1936: si el renglón sin color también tomó de NEGRO, lo que regresa a
        NEGRO se reparte: su consumo al color y el resto al renglón sin color."""
        from produccion.services.cancelacion_service import devolver_consumo_op
        self._existencias(neg="20")
        bom = self._bom(self.pt, (None, "1"), (self.neg, "2"))
        op = self._crear_op(bom, "3")  # NEGRO 6 y sin color 3, ambos de la variante NEGRO
        self.assertEqual(self._cantidades()[self.neg.pk], Decimal("11"))
        devolver_consumo_op(op, self.usuario, "Prueba de cancelación por color")
        self.assertEqual(self._resumen_actual(op), {self.neg.pk: Decimal("0"), None: Decimal("0")})
        self.assertEqual(self._cantidades()[self.neg.pk], Decimal("20"))

    def test_cancelar_op_sin_color_se_registra_como_antes(self):
        from produccion.services.cancelacion_service import devolver_consumo_op
        self._existencias(neg="10", gri="100", producto="50")
        bom = self._bom(self.pt, (None, "2"))
        op = self._crear_op(bom, "3")
        devolver_consumo_op(op, self.usuario, "Prueba de cancelación sin color")
        devolucion = ConsumoProduccionDetalle.objects.filter(consumo_produccion__op=op, cantidad__lt=0)
        self.assertEqual(list(devolucion.values_list("producto_variante_id", "cantidad")), [(None, Decimal("-6"))])
        self.assertEqual(self._resumen_actual(op), {None: Decimal("0")})

    def test_recalculo_descuenta_primero_los_colores(self):
        """#1937: caso del issue. Antes respondía 400 (el sin color tomaba 3 de NEGRO)."""
        from produccion.services.recalculo_consumo_service import RecalculoConsumoTelaService
        self._existencias(neg="28", gri="12")
        bom = self._bom(self.pt, (self.neg, "2"), (None, "1"))
        op = self._crear_op(bom, "10")
        self.assertEqual(self._cantidades(), {self.neg.pk: Decimal("8"), self.gri.pk: Decimal("2"), None: Decimal("0")})
        resultado = RecalculoConsumoTelaService.recalcular(op.pk, self.empresa, 13, [self.shifon.pk], self.usuario)
        self.assertEqual(
            {(c["producto_variante_id"], c["delta"]) for c in resultado["cambios"]},
            {(self.neg.pk, "6.0000"), (None, "3.0000")},
        )
        self.assertEqual(sum(self._cantidades().values()), Decimal("1"))

    def test_recalculo_regresa_el_sobrante_sin_color_a_su_existencia(self):
        """#1939: caso del issue. Las 2 del renglón sin color regresan a SHIFON sin
        variante, no a NEGRO."""
        from produccion.services.recalculo_consumo_service import RecalculoConsumoTelaService
        self._existencias(neg="20", producto="40")
        bom = self._bom(self.pt, (self.neg, "1"), (None, "1"))
        op = self._crear_op(bom, "10")
        self.assertEqual(self._cantidades(), {self.neg.pk: Decimal("10"), self.gri.pk: Decimal("0"), None: Decimal("30")})
        RecalculoConsumoTelaService.recalcular(op.pk, self.empresa, 12, [self.shifon.pk], self.usuario)
        self.assertEqual(self._cantidades(), {self.neg.pk: Decimal("8"), self.gri.pk: Decimal("0"), None: Decimal("28")})
        RecalculoConsumoTelaService.recalcular(op.pk, self.empresa, 10, [self.shifon.pk], self.usuario)
        self.assertEqual(self._cantidades(), {self.neg.pk: Decimal("10"), self.gri.pk: Decimal("0"), None: Decimal("30")})
        self.assertEqual(self._resumen_actual(op), {self.neg.pk: Decimal("10"), None: Decimal("10")})

    def test_bom_rechaza_color_inactivo_nuevo(self):
        """#1938: una variante inactiva no puede ser el color nuevo de un renglón; un
        renglón que ya la tenía se sigue pudiendo guardar."""
        from django.core.exceptions import ValidationError as DjangoValidationError
        bom = self._bom(self.pt, (self.neg, "1"))
        detalle = bom.materia_prima_detalle.get()
        ProductoVariante.objects.filter(pk__in=[self.neg.pk, self.gri.pk]).update(activo=False)
        self.neg.refresh_from_db()
        self.gri.refresh_from_db()

        resp = self.client.post("/api/v1/produccion/lista-material/", {
            "producto_variante": self.pt2.pk,
            "materia_prima_detalle": [self._renglon_api(componente_variante=self.gri.pk)],
        }, format="json")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("inactiva", str(resp.data["materia_prima_detalle"][0]["componente_variante"]))
        self.assertFalse(ListaMaterialBom.objects.filter(producto_variante=self.pt2).exists())

        url = f"/api/v1/produccion/bom-detalle/{detalle.pk}/"
        cambio = self.client.patch(url, {"componente_variante": self.gri.pk}, format="json")
        self.assertEqual(cambio.status_code, 400, cambio.content)
        self.assertIn("inactiva", str(cambio.json()["componente_variante"]))
        mismo = self.client.patch(url, {"componente_variante": self.neg.pk, "cantidad": "3.00"}, format="json")
        self.assertEqual(mismo.status_code, 200, mismo.content)
        reescrito = self.client.put(f"/api/v1/produccion/lista-material/{bom.pk}/", {
            "producto_variante": self.pt.pk,
            "materia_prima_detalle": [self._renglon_api(componente_variante=self.neg.pk)],
        }, format="json")
        self.assertEqual(reescrito.status_code, 200, reescrito.content)

        with self.assertRaises(DjangoValidationError) as ctx:
            BomDetalle(bom=bom, componente=self.shifon, componente_variante=self.gri, cantidad=1,
                       unidad=self.mtr).full_clean()
        self.assertIn("componente_variante", ctx.exception.message_dict)
        bom.materia_prima_detalle.get().full_clean()

    # ------------------------------------------------------------------ #1940: sobrante en varias existencias

    def _repartir(self, *cantidades):
        """SHIFON sin variante, una existencia por almacén nuevo, en ese orden."""
        Existencia.objects.filter(producto=self.shifon).delete()
        filas = []
        for i, cantidad in enumerate(cantidades):
            almacen = Almacen.objects.create(
                empresa=self.empresa, sucursal=self.sucursal, codigo=f"REP{Almacen.objects.count()}", nombre=f"Reparto {i}")
            filas.append(Existencia.objects.create(producto=self.shifon, almacen=almacen, cantidad=Decimal(cantidad)))
        return filas

    def _foto(self):
        """Existencias de SHIFON por (variante, almacén, ubicación), sin las que están en 0."""
        return {
            (e.producto_variante_id, e.almacen_id, e.ubicacion_id): e.cantidad
            for e in Existencia.objects.filter(producto=self.shifon) if e.cantidad
        }

    def _recalcular(self, op, piezas):
        from produccion.services.recalculo_consumo_service import RecalculoConsumoTelaService
        return RecalculoConsumoTelaService.recalcular(op.pk, self.empresa, piezas, [self.shifon.pk], self.usuario)

    def _cancelar(self, op):
        from produccion.services.cancelacion_service import devolver_consumo_op
        return devolver_consumo_op(op, self.usuario, "Prueba de cancelación")

    def _entradas(self, op):
        return list(MovimientoInventarioDetalle.objects.filter(
            movimiento_inventario__op=op, movimiento_inventario__tipo_movimiento="ENTRADA",
        ).order_by("id").values_list("producto_variante_id", "almacen_id", "ubicacion_destino_id", "cantidad"))

    def _quitar_almacen(self, op):
        """Los movimientos como antes de EC-821: con ubicación y sin almacén."""
        MovimientoInventarioDetalle.objects.filter(movimiento_inventario__op=op).update(almacen=None)

    def test_recalculo_no_pasa_sobrante_de_un_color_a_otro(self):
        """#1940: caso del issue. El renglón sin color tomó 3 de NEGRO y 2 de GRIS."""
        self._existencias(neg="18", gri="2", producto="10")
        inicial = self._foto()
        op = self._crear_op(self._bom(self.pt, (self.neg, "1"), (None, "1")), "10")
        self._recalcular(op, 15)
        self._recalcular(op, 10)
        self.assertEqual(self._cantidades(), {self.neg.pk: Decimal("8"), self.gri.pk: Decimal("2"), None: Decimal("0")})
        self._cancelar(op)
        self.assertEqual(self._resumen_actual(op), {self.neg.pk: Decimal("0"), None: Decimal("0")})
        self.assertEqual(self._foto(), inicial)

    def test_recalculo_sin_color_regresa_a_cada_almacen_lo_suyo(self):
        """#1940: sin color, en cuatro almacenes. Antes las 10 regresaban al primero
        (que solo puso 6) y al cancelar quedaban 25 en vez de 21."""
        self._repartir("6", "5", "5", "5")
        inicial = self._foto()
        op = self._crear_op(self._bom(self.pt, (None, "1")), "10")
        tras_alta = self._foto()
        self._recalcular(op, 20)
        self._recalcular(op, 10)
        self.assertEqual(self._foto(), tras_alta)
        self._cancelar(op)
        self.assertEqual(self._foto(), inicial)
        self.assertEqual(self._resumen_actual(op), {None: Decimal("0")})

    def test_recalculo_parcial_regresa_primero_lo_ultimo_que_salio(self):
        a, b, c = self._repartir("10", "6", "4")
        op = self._crear_op(self._bom(self.pt, (None, "1")), "10")  # A 10
        self._recalcular(op, 18)  # B 6, C 2
        self._recalcular(op, 13)  # sobran 5: C 2 y B 3
        self.assertEqual(self._entradas(op), [
            (None, c.almacen_id, None, Decimal("2")), (None, b.almacen_id, None, Decimal("3")),
        ])
        self.assertEqual(self._foto(), {
            (None, b.almacen_id, None): Decimal("3"), (None, c.almacen_id, None): Decimal("4"),
        })
        self._recalcular(op, 10)
        self.assertEqual(self._foto(), {
            (None, b.almacen_id, None): Decimal("6"), (None, c.almacen_id, None): Decimal("4"),
        })

    def test_recalculo_ida_y_vuelta_deja_las_existencias_como_en_el_alta(self):
        """Con y sin color, repartido por variante, almacén y ubicación."""
        otro = Almacen.objects.create(empresa=self.empresa, sucursal=self.sucursal, codigo="IDA", nombre="Ida")
        ubicacion = Ubicacion.objects.create(almacen=self.almacen, pasillo="IDA")
        lugares = ((self.almacen, None), (self.almacen, ubicacion), (otro, None))
        for caso, pv, renglones in (
            ("sin color", self.pt, [(None, "1")]),
            ("con color", self.pt2, [(None, "1"), (self.neg, "1"), (self.gri, "1")]),
        ):
            with self.subTest(caso=caso):
                Existencia.objects.filter(producto=self.shifon).delete()
                for i, variante in enumerate((None, self.neg, self.gri)):
                    for j, (almacen, ubic) in enumerate(lugares):
                        Existencia.objects.create(
                            producto=self.shifon, producto_variante=variante, almacen=almacen, ubicacion=ubic,
                            cantidad=Decimal(7 + i + 2 * j))
                inicial = self._foto()
                op = self._crear_op(self._bom(pv, *renglones), "10")
                tras_alta = self._foto()
                for piezas in (14, 22, 17, 20, 10):
                    self._recalcular(op, piezas)
                self.assertEqual(self._foto(), tras_alta)
                self._cancelar(op)
                self.assertEqual(self._foto(), inicial)
                self.assertEqual(set(self._resumen_actual(op).values()), {Decimal("0")})

    def test_recalculo_vuelve_a_crear_la_existencia_borrada(self):
        """Si la existencia de origen ya no existe se crea de nuevo, como al cancelar;
        el sobrante no se va a otra."""
        a, b = self._repartir("12", "8")
        op = self._crear_op(self._bom(self.pt, (None, "1")), "10")
        self._recalcular(op, 15)  # la más grande primero: B 5
        self.assertEqual(self._foto(), {
            (None, a.almacen_id, None): Decimal("2"), (None, b.almacen_id, None): Decimal("3"),
        })
        b.delete()
        self._recalcular(op, 10)
        self.assertEqual(self._foto(), {
            (None, a.almacen_id, None): Decimal("2"), (None, b.almacen_id, None): Decimal("5"),
        })
        nueva = Existencia.objects.get(producto=self.shifon, almacen=b.almacen)
        self.assertEqual((nueva.stock, nueva.producto_variante_id), (5, None))

    def test_recalculo_sin_almacen_en_el_movimiento_usa_el_de_la_ubicacion(self):
        """OP anterior a EC-821: el renglón solo trae la ubicación."""
        self._repartir("3")
        ubicaciones = [Ubicacion.objects.create(almacen=self.almacen, pasillo=f"LEG{i}") for i in range(2)]
        for ubicacion, cantidad in zip(ubicaciones, ("12", "8")):
            Existencia.objects.create(
                producto=self.shifon, almacen=self.almacen, ubicacion=ubicacion, cantidad=Decimal(cantidad))
        op = self._crear_op(self._bom(self.pt, (None, "1")), "10")
        tras_alta = self._foto()
        self._recalcular(op, 15)
        self._quitar_almacen(op)
        self._recalcular(op, 10)
        self.assertEqual(self._foto(), tras_alta)
        self.assertEqual(self._entradas(op), [(None, self.almacen.pk, ubicaciones[1].pk, Decimal("5"))])

    def test_recalculo_sin_rastro_de_la_salida_es_400(self):
        """Sin movimiento no se sabe de dónde salió: no se suma a una existencia cualquiera."""
        self._repartir("20")
        op = self._crear_op(self._bom(self.pt, (None, "1")), "10")
        self._recalcular(op, 15)
        MovimientoInventario.objects.filter(op=op).delete()
        antes = self._foto()
        with self.assertRaises(DRFValidationError) as ctx:
            self._recalcular(op, 10)
        self.assertIn("donde regresar el sobrante", str(ctx.exception.detail["inventario"]))
        self.assertEqual(self._foto(), antes)

    def test_recalculo_con_una_sola_existencia_sigue_igual(self):
        a, = self._repartir("30")
        op = self._crear_op(self._bom(self.pt, (None, "1")), "10")
        self._recalcular(op, 15)
        resultado = self._recalcular(op, 12)
        self.assertEqual(resultado["cambios"], [{
            "producto_id": self.shifon.pk, "producto_variante_id": None, "consumido_antes": "15.0000",
            "consumido_despues": "12.0000", "delta": "-3.0000",
        }])
        a.refresh_from_db()
        self.assertEqual((a.cantidad, a.stock), (Decimal("18"), 18))
        detalle = MovimientoInventarioDetalle.objects.get(
            movimiento_inventario__op=op, movimiento_inventario__tipo_movimiento="ENTRADA")
        self.assertEqual(
            (detalle.cantidad, detalle.cantidad_antes, detalle.cantidad_despues, detalle.almacen_id),
            (Decimal("3"), Decimal("15"), Decimal("18"), a.almacen_id))

    def test_consultas_del_sobrante_no_crecen_por_existencia(self):
        """Por existencia que recibe sobrante, solo su UPDATE."""
        def consultas(pv, *cantidades):
            self._repartir(*cantidades)
            op = self._crear_op(self._bom(pv, (None, "1")), "10")
            self._recalcular(op, 20)
            with CaptureQueriesContext(connection) as ctx:
                self._recalcular(op, 10)
            return len(ctx), len(self._entradas(op))

        una, n_una = consultas(self.pt, "30")
        varias, n_varias = consultas(self.pt2, "10", "4", "3", "2", "1")
        self.assertEqual((n_una, n_varias), (1, 4))
        self.assertEqual(varias - una, n_varias - n_una)

    def test_cancelar_op_sin_almacen_en_el_movimiento_devuelve_el_material(self):
        """OP anterior a EC-821: antes se cancelaba sin regresar nada."""
        self._repartir("3")
        ubicacion = Ubicacion.objects.create(almacen=self.almacen, pasillo="LEGC")
        Existencia.objects.create(producto=self.shifon, almacen=self.almacen, ubicacion=ubicacion, cantidad=Decimal("50"))
        inicial = self._foto()
        op = self._crear_op(self._bom(self.pt, (None, "1")), "10")
        self._quitar_almacen(op)
        self._recalcular(op, 15)  # este movimiento sí trae almacén: es la misma existencia
        devuelto = self._cancelar(op)
        self.assertEqual([(d["almacen_id"], d["ubicacion_id"], d["delta"]) for d in devuelto],
                         [(self.almacen.pk, ubicacion.pk, "15.00000000")])
        self.assertEqual(self._foto(), inicial)
        self.assertEqual(self._resumen_actual(op), {None: Decimal("0")})

    def _regresar_como_antes(self, op, existencia, cantidad, variante=None):
        """Lo que hacía el recálculo a la baja antes de #1940: todo el sobrante a una
        existencia, aunque la OP no hubiera tomado tanto de ella."""
        existencia.refresh_from_db()
        antes = existencia.cantidad
        existencia.cantidad = antes + Decimal(cantidad)
        existencia.save()
        consumo = ConsumoProduccion.objects.create(op=op)
        consumo.detalles.create(producto=self.shifon, producto_variante=variante, cantidad=-Decimal(cantidad))
        mov = MovimientoInventario.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, op=op, tipo_movimiento="ENTRADA", usuario=self.usuario)
        mov.detalles.create(
            producto=self.shifon, producto_variante_id=existencia.producto_variante_id, almacen=existencia.almacen,
            cantidad=Decimal(cantidad), cantidad_antes=antes, cantidad_despues=existencia.cantidad)

    def test_cancelar_op_mal_recalculada_devuelve_solo_lo_neto(self):
        """#1940: una OP recalculada antes del arreglo puede tener existencias a las
        que regresó más de lo tomado. Antes cancelar ignoraba ese saldo: 25 en vez de 21."""
        a, b, c, d = self._repartir("6", "5", "5", "5")
        op = self._crear_op(self._bom(self.pt, (None, "1")), "10")  # A 6, B 4
        self._recalcular(op, 20)  # C 5, D 5
        self._regresar_como_antes(op, a, "10")  # A queda en -4
        devuelto = self._cancelar(op)
        # El 4 de más en A cuenta contra la última salida (D): de 5 regresa 1.
        self.assertEqual(
            {x["almacen_id"]: Decimal(x["delta"]) for x in devuelto},
            {b.almacen_id: Decimal("4"), c.almacen_id: Decimal("5"), d.almacen_id: Decimal("1")})
        self.assertEqual(sum(self._foto().values()), Decimal("21"))
        self.assertEqual(self._resumen_actual(op), {None: Decimal("0")})

    def test_cancelar_op_mal_recalculada_con_color_deja_el_resumen_en_ceros(self):
        """Se compensa por material, también entre sus colores: el sobrante del renglón
        sin color que se fue de más a GRIS o a NEGRO."""
        for caso, pv, de_mas in (("a gris", self.pt, self.gri), ("a negro", self.pt2, self.neg)):
            with self.subTest(caso=caso):
                self._existencias(neg="30", gri="5", producto="26")
                fila = {e.producto_variante_id: e for e in Existencia.objects.filter(producto=self.shifon)}
                op = self._crear_op(self._bom(pv, (self.neg, "1"), (None, "1")), "10")  # NEGRO 10, SHIFON 10
                self._recalcular(op, 30)  # NEGRO 20; sin color: SHIFON 16 y GRIS 4
                self._regresar_como_antes(op, fila[self.neg.pk], "20", variante=self.neg)
                self._regresar_como_antes(op, fila[de_mas.pk], "20")
                self._cancelar(op)
                self.assertEqual(sum(self._foto().values()), Decimal("61"))
                self.assertEqual(self._resumen_actual(op), {self.neg.pk: Decimal("0"), None: Decimal("0")})

    def test_cancelar_compensa_cada_material_por_separado(self):
        a, *_resto = self._repartir("6", "5", "5")
        hilo = Existencia.objects.create(producto=self.otra_mp, almacen=self.almacen, cantidad=Decimal("30"))
        bom = self._bom(self.pt, (None, "1"))
        BomDetalle.objects.create(bom=bom, componente=self.otra_mp, cantidad=Decimal("2"), unidad=self.mtr)
        op = self._crear_op(bom, "5")  # A 5, HILO 10
        self._recalcular(op, 14)  # 9 de las otras dos
        self._regresar_como_antes(op, a, "9")  # A queda en -4
        self._cancelar(op)
        hilo.refresh_from_db()
        self.assertEqual(hilo.cantidad, Decimal("30"))
        self.assertEqual(sum(self._foto().values()), Decimal("16"))

    # ------------------------------------------------------------------ EC-1152: costo de lo devuelto

    def _costo_promedio(self, costo=None):
        """El promedio de SHIFON; con ``costo``, lo fija antes."""
        fila, _ = CostoInventario.objects.get_or_create(empresa=self.empresa, producto=self.shifon)
        if costo is not None:
            CostoInventario.objects.filter(pk=fila.pk).update(costo_promedio=Decimal(costo))
        fila.refresh_from_db()
        return fila.costo_promedio

    def test_cancelar_op_antigua_no_baja_el_costo_promedio(self):
        """Lo que salió antes del costeo (costo 0) regresa sin valor; solo lo costeado
        entra a su costo. Antes las 15 entraban a 16.67 y el promedio bajaba a 40."""
        self._repartir("3")
        ubicacion = Ubicacion.objects.create(almacen=self.almacen, pasillo="COSTO")
        Existencia.objects.create(producto=self.shifon, almacen=self.almacen, ubicacion=ubicacion, cantidad=Decimal("50"))
        inicial = self._foto()
        op = self._crear_op(self._bom(self.pt, (None, "1")), "10")
        self._quitar_almacen(op)  # y costo 0: aún no hay promedio
        self._costo_promedio("50")
        self._recalcular(op, 15)
        devuelto = self._cancelar(op)
        self.assertEqual(self._costo_promedio(), Decimal("50"))
        self.assertEqual(self._foto(), inicial)
        self.assertEqual(self._resumen_actual(op), {None: Decimal("0")})
        self.assertEqual([Decimal(d["delta"]) for d in devuelto], [Decimal("5"), Decimal("10")])
        self.assertEqual([Decimal(d["cantidad_after"]) for d in devuelto], [Decimal("40"), Decimal("50")])

    def test_cancelar_op_antigua_revalua_solo_con_lo_costeado(self):
        """Con otro promedio al cancelar, solo pesan las 5 que salieron con costo."""
        a, = self._repartir("50")
        op = self._crear_op(self._bom(self.pt, (None, "1")), "10")
        self._costo_promedio("50")
        self._recalcular(op, 15)
        self._costo_promedio("85")
        self._cancelar(op)  # (35 x 85 + 5 x 50) / 40; las otras 10 no lo mueven
        self.assertEqual(self._costo_promedio(), Decimal("80.625"))

    def test_cancelar_op_con_todo_costeado_regresa_en_un_renglon(self):
        a, = self._repartir("50")
        self._costo_promedio("50")
        op = self._crear_op(self._bom(self.pt, (None, "1")), "10")
        self._costo_promedio("80")
        self._recalcular(op, 15)
        self._cancelar(op)  # 10 a 50 y 5 a 80: las 15 entran a 60
        entrada = MovimientoInventarioDetalle.objects.get(
            movimiento_inventario__op=op, movimiento_inventario__tipo_movimiento="ENTRADA")
        self.assertEqual((entrada.cantidad, entrada.costo_unitario), (Decimal("15"), Decimal("60")))
        self.assertEqual(self._costo_promedio(), Decimal("74"))  # (35 x 80 + 15 x 60) / 50

    # ------------------------------------------------------------------ EC-1152: orden de los candados

    def _candados(self, accion):
        """Ids de ``Existencia`` en el orden en que ``accion`` los bloquea por primera
        vez, y las tablas de cada ``FOR UPDATE`` sobre ``existencias``."""
        with CaptureQueriesContext(connection) as ctx:
            accion()
        ids, tablas = [], []
        for consulta in [q["sql"] for q in ctx.captured_queries]:
            if "FOR UPDATE" not in consulta or 'FROM "existencias"' not in consulta:
                continue
            tablas.append(consulta.split("FOR UPDATE", 1)[1].strip())
            with connection.cursor() as cursor:
                cursor.execute(consulta)
                ids += [fila[0] for fila in cursor.fetchall() if fila[0] not in ids]
        return ids, tablas

    def _material_en_desorden(self):
        """SHIFON (con y sin color) e HILO con ids intercalados y la más grande al final."""
        otro = Almacen.objects.create(empresa=self.empresa, sucursal=self.sucursal, codigo="CAN", nombre="Candados")
        Existencia.objects.filter(producto__in=[self.shifon, self.otra_mp]).delete()
        for producto, variante, almacen, cantidad in (
            (self.shifon, None, self.almacen, "4"), (self.otra_mp, None, self.almacen, "9"),
            (self.shifon, self.neg, self.almacen, "12"), (self.shifon, self.gri, otro, "7"),
            (self.otra_mp, None, otro, "60"), (self.shifon, self.neg, otro, "30"),
        ):
            Existencia.objects.create(
                producto=producto, producto_variante=variante, almacen=almacen, cantidad=Decimal(cantidad))
        bom = self._bom(self.pt, (None, "1"), (self.neg, "1"))
        BomDetalle.objects.create(bom=bom, componente=self.otra_mp, cantidad=Decimal("1"), unidad=self.mtr)
        return bom

    def test_alta_recalculo_y_cancelacion_bloquean_existencias_por_id(self):
        """Mismo orden (por id) en los tres caminos: con órdenes distintos, dos
        peticiones a la vez sobre el mismo material se bloqueaban entre sí."""
        from produccion.services.recalculo_consumo_service import RecalculoConsumoTelaService
        bom = self._material_en_desorden()
        ops = []

        def recalcular(piezas):
            RecalculoConsumoTelaService.recalcular(
                ops[0].pk, self.empresa, piezas, [self.shifon.pk, self.otra_mp.pk], self.usuario)

        for caso, accion in (
            ("alta", lambda: ops.append(self._crear_op(bom, "10"))),
            ("recálculo hacia arriba", lambda: recalcular(20)),
            ("recálculo a la baja", lambda: recalcular(12)),
            ("cancelación", lambda: self._cancelar(ops[0])),
        ):
            with self.subTest(caso=caso):
                ids, tablas = self._candados(accion)
                self.assertGreater(len(ids), 2)
                self.assertEqual(ids, sorted(ids))
                # Solo existencias: con el almacén bloqueado, el INSERT del movimiento
                # de otra petición (su FK) también esperaría.
                self.assertEqual(set(tablas), {'OF "existencias"'})

    def test_descuento_consume_primero_la_existencia_mas_grande(self):
        """El candado va por id; el consumo, de la más grande a la más chica (id en empate)."""
        self._material_en_desorden()
        plan = [
            {"producto": self.shifon, "variante": self.neg, "cantidad": Decimal("35")},
            {"producto": self.shifon, "variante": None, "cantidad": Decimal("12")},
            {"producto": self.otra_mp, "variante": None, "cantidad": Decimal("61")},
        ]
        consumos = OrdenProduccionService._discount_existencias(plan, self.empresa, self.sucursal)
        self.assertEqual(
            [(c["producto"].nombre, c["producto_variante_id"], c["cantidad_before"], c["cantidad_consumida"])
             for c in consumos],
            [
                ("SHIFON", self.neg.pk, Decimal("30"), Decimal("30")),
                ("SHIFON", self.neg.pk, Decimal("12"), Decimal("5")),
                # Sin color: NEGRO y GRIS quedaron en 7; gana el id menor (NEGRO).
                ("SHIFON", self.neg.pk, Decimal("7"), Decimal("7")),
                ("SHIFON", self.gri.pk, Decimal("7"), Decimal("5")),
                ("HILO", None, Decimal("60"), Decimal("60")),
                ("HILO", None, Decimal("9"), Decimal("1")),
            ])

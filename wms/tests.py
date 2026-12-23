"""Pruebas del manejo de colisiones de EPC en etiquetas RFID.

Cubren las dos capas de defensa sobre ``EtiquetaRFIDDetalle.epc`` (``unique=True``
global): el pre-chequeo del serializer (400) y la red de seguridad del service
(409), más el bucle acotado de regeneración para EPC generados por backend.
"""

import io
import json
import re
from datetime import timedelta
from datetime import timezone as dt_timezone
from decimal import Decimal
from unittest.mock import patch

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, connections, transaction
from django.db.transaction import TransactionManagementError
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from catalogo.models import Producto, TipoProducto
from nucleo.models import Empresa, Sucursal
from usuarios.models import Usuario
from wms.api.serializers import EtiquetaRFIDCreateSerializer
from wms.models import (
    EtiquetaRFIDDetalle,
    EtiquetaRFIDImpresion,
    LectorRFID,
    RfidLecturaUltima,
    RfidScan,
    hash_token_lector,
)
from wms.services.rfid_label_service import (
    MAX_INTENTOS_EPC,
    EtiquetaRFIDColision409,
    RFIDLabelService,
)


def _tipo_producto():
    """Tipo de producto obligatorio (#871); PT tiene pk=3 como en producción."""
    return TipoProducto.objects.get_or_create(codigo="PT", defaults={"pk": 3, "nombre": "Producto terminado"})[0]


EPC_EXISTENTE = "AAAABBBBCCCCDDDDEEEE0001"


class EtiquetaRFIDBaseTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(
            codigo="test-epc", razon_social="Empresa de pruebas EPC"
        )
        cls.otra_empresa = Empresa.objects.create(
            codigo="test-epc-2", razon_social="Otra empresa"
        )
        cls.producto = Producto.objects.create(
            tipo=_tipo_producto(),
            empresa=cls.empresa, nombre="Playera básica", codigo="PB01"
        )
        cls.sucursal = Sucursal.objects.create(
            empresa=cls.empresa, codigo="MTZ", nombre="Matriz"
        )
        # Con ``sucursal_default``: es el usuario operativo normal. Sin ella,
        # ``_resolve_context`` ahora rechaza (ver SucursalObligatoriaTests).
        cls.usuario = Usuario.objects.create(
            username="epc-tester",
            email="epc-tester@example.com",
            empresa=cls.empresa,
            sucursal_default=cls.sucursal,
        )

    def _crear_detalle_existente(self, epc=EPC_EXISTENTE, empresa=None):
        """Siembra un EPC ya registrado, colgado de su propia impresión."""
        impresion = EtiquetaRFIDImpresion.objects.create(
            empresa=empresa or self.empresa,
            producto=self.producto,
            cantidad=1,
        )
        return EtiquetaRFIDDetalle.objects.create(
            impresion=impresion, epc=epc, barcode_value="PB01"
        )


class LayerAValidacionSerializerTests(EtiquetaRFIDBaseTestCase):
    """Capa A: el serializer rechaza con 400 antes de tocar la BD."""

    def _serializer(self, etiquetas):
        return EtiquetaRFIDCreateSerializer(
            data={
                "producto": self.producto.pk,
                "cantidad": len(etiquetas),
                "rfid_mode": True,
                "etiquetas": etiquetas,
            }
        )

    def test_epc_ya_existente_en_bd_es_400(self):
        """(a) EPC que ya vive en BD -> 400 con mensaje genérico."""
        self._crear_detalle_existente()

        serializer = self._serializer([{"epc": EPC_EXISTENTE}])

        self.assertFalse(serializer.is_valid())
        self.assertIn("etiquetas", serializer.errors)
        mensaje = str(serializer.errors["etiquetas"][0])
        self.assertEqual(mensaje, "Uno o más códigos EPC ya están registrados.")
        # No debe filtrar cuál EPC chocó ni de qué empresa (fuga cross-tenant).
        self.assertNotIn(EPC_EXISTENTE, mensaje)
        self.assertNotIn(self.empresa.codigo, mensaje)

    def test_epc_de_otra_empresa_tambien_es_400_y_no_delata_al_tenant(self):
        """La constraint es global: choca cross-empresa, pero sin revelarlo."""
        self._crear_detalle_existente(empresa=self.otra_empresa)

        serializer = self._serializer([{"epc": EPC_EXISTENTE}])

        self.assertFalse(serializer.is_valid())
        mensaje = str(serializer.errors["etiquetas"][0])
        self.assertEqual(mensaje, "Uno o más códigos EPC ya están registrados.")
        self.assertNotIn(self.otra_empresa.codigo, mensaje)

    def test_epc_repetido_dentro_del_mismo_payload_es_400(self):
        """(b) Mismo EPC dos veces en un solo envío -> 400."""
        serializer = self._serializer(
            [{"epc": EPC_EXISTENTE}, {"epc": EPC_EXISTENTE}]
        )

        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            str(serializer.errors["etiquetas"][0]),
            "El arreglo enviado trae códigos EPC repetidos.",
        )

    def test_normalizacion_evita_saltarse_el_pre_chequeo_con_minusculas(self):
        """El service guarda ``.upper()``: el pre-chequeo debe normalizar igual."""
        self._crear_detalle_existente()

        serializer = self._serializer([{"epc": EPC_EXISTENTE.lower()}])

        self.assertFalse(serializer.is_valid())
        self.assertIn("etiquetas", serializer.errors)

    def test_payload_limpio_pasa_la_validacion(self):
        """(d) Regresión: sin colisiones el serializer valida normal."""
        serializer = self._serializer([{"epc": "1111222233334444AAAA0001"}])

        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_con_rfid_mode_apagado_no_se_valida_unicidad(self):
        """Sin rfid_mode no se crean detalles: no hay unicidad que violar.

        Reimprimir etiquetas visuales de tags ya registrados era rechazado con
        400 por un conflicto que nunca habría ocurrido.
        """
        self._crear_detalle_existente()

        serializer = EtiquetaRFIDCreateSerializer(
            data={
                "producto": self.producto.pk,
                "cantidad": 1,
                "rfid_mode": False,
                "etiquetas": [{"epc": EPC_EXISTENTE}],
            }
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_producto_de_otra_empresa_responde_igual_que_inexistente(self):
        """#1489: sin oráculo de existencia cross-tenant."""
        from types import SimpleNamespace

        ajeno = Producto.objects.create(
            tipo=_tipo_producto(),
            empresa=self.otra_empresa, nombre="Ajeno", codigo="AJ01"
        )
        contexto = {"request": SimpleNamespace(user=self.usuario)}

        def errores(producto_id):
            serializer = EtiquetaRFIDCreateSerializer(
                data={"producto": producto_id, "cantidad": 1}, context=contexto
            )
            self.assertFalse(serializer.is_valid())
            return {k: [str(m).replace(str(producto_id), "<id>") for m in v]
                    for k, v in serializer.errors.items()}

        self.assertEqual(errores(ajeno.pk), errores(ajeno.pk + 100000))
        self.assertIn("producto", errores(ajeno.pk))


class GeneracionEPCTests(EtiquetaRFIDBaseTestCase):
    """El presupuesto de 24 hex (96 bits / SGTIN-96) es intocable."""

    def test_epc_generado_mide_24_hex(self):
        generados = RFIDLabelService._generate_epc_list(5, producto=self.producto)

        self.assertEqual(len(generados), 5)
        for row in generados:
            self.assertEqual(len(row["epc"]), 24, row["epc"])
            self.assertRegex(row["epc"], r"^[0-9A-F]{24}$")

    def test_epc_con_cantidad_maxima_sigue_en_24_hex(self):
        """``cantidad`` topa en 10000 (0x2710): el idx de 4 hex no se desborda."""
        generados = RFIDLabelService._generate_epc_list(10000, producto=self.producto)

        self.assertEqual(len(generados[-1]["epc"]), 24)

    def test_zpl_rfid_escribe_el_epc_completo(self):
        """El chip se graba en hex (``^RFW,H,,,E``) con el EPC íntegro, una sola vez."""
        epc = RFIDLabelService._generate_epc_list(1, producto=self.producto)[0]["epc"]

        zpl = RFIDLabelService._build_zpl_rfid(epc, producto=self.producto)

        self.assertIn("^RS8\n", zpl)
        self.assertIn(f"^RFW,H,,,E^FD{epc}^FS", zpl)
        self.assertEqual(zpl.count("^RFW"), 1)
        # ``^RFW,E`` (formato por particiones) dejaba el EPC de fábrica.
        self.assertNotIn("^RFW,E", zpl)
        self.assertNotIn("^RB96", zpl)

    def test_zpl_viejo_se_corrige_para_reimprimir(self):
        """El historial reimprime ``zpl_enviado``: el bloque viejo se reemplaza."""
        from wms.services.rfid_label_service import zpl_rfid_vigente

        epc = "000015D80438000188F0D54F"
        viejo = "\n".join([
            "^XA", "^FO40,245^BCN,90,Y,N,N^FD6000100M^FS",
            "^RB96,,,1", "^RS8,E", "^RFW,E", f"^FD{epc}^FS",
            "^RB96,,,1", "^RS8,E", "^RFW,E", f"^FD{epc}^FS",
            "^RB96,,,1", "^RS8,E", "^HV1,3,E,0",
            f"^FO40,360^A0N,18,18^FDEPC: {epc[:16]}...{epc[-8:]}^FS", "^XZ",
        ])

        nuevo = zpl_rfid_vigente(viejo)

        self.assertEqual(nuevo, "\n".join([
            "^XA", "^FO40,245^BCN,90,Y,N,N^FD6000100M^FS",
            "^RS8", f"^RFW,H,,,E^FD{epc}^FS",
            f"^FO40,360^A0N,18,18^FDEPC: {epc[:16]}...{epc[-8:]}^FS", "^XZ",
        ]))
        self.assertEqual(zpl_rfid_vigente(nuevo), nuevo)


class EtiquetaRFIDCodigoVisibleTests(EtiquetaRFIDBaseTestCase):
    """#1689: la vista previa, el ZPL y el código de barras de la etiqueta llevan
    ``Producto.identificador``: ``codigo`` aunque ``cod_proscai`` sea distinto (que sigue
    en su línea ``PROSCAI:``) y, si ``codigo`` está vacío o sólo trae espacios,
    ``cod_proscai``. Sin ninguno, cada salida su respaldo de siempre."""

    def _codigos(self, codigo, cod_proscai):
        Producto.objects.filter(pk=self.producto.pk).update(codigo=codigo, cod_proscai=cod_proscai)

    def _variante(self):
        from catalogo.models import Color, ProductoVariante

        color = Color.objects.create(nombre="NEGRO", codigo="NEG", codigo_hex="#000000")
        return ProductoVariante.objects.create(
            producto=self.producto, empresa=self.empresa, color=color, sku="PB01-NEG", precio_base=Decimal("1"),
        )

    def _preview(self, **ids):
        return RFIDLabelService.onboarding_preview(self.usuario, cantidad=1, rfid_mode=False, **ids)

    def test_producto_con_los_dos_codigos_lleva_codigo(self):
        self._codigos("60001", "1FE00-NEG")

        payload = self._preview(producto_id=self.producto.pk)

        preview = payload["preview_data"]
        self.assertEqual(preview["header"], "COD 60001 · Playera básica")
        self.assertEqual(preview["primary_line"], "COD: 60001")
        self.assertEqual(preview["meta_line"], "PROSCAI: 1FE00-NEG")
        self.assertEqual(preview["barcode_value"], "60001")
        self.assertEqual([e["barcode_value"] for e in payload["etiquetas"]], ["60001"])
        self.assertIn("^FDCODIGO: 60001^FS", payload["zpl_normal"])
        self.assertIn("^FDPROSCAI: 1FE00-NEG^FS", payload["zpl_normal"])
        self.assertIn("^BCN,90,Y,N,N^FD60001^FS", payload["zpl_normal"])

    def test_variante_lleva_el_codigo_del_producto(self):
        self._codigos("60001", "1FE00-NEG")

        payload = self._preview(variante_id=self._variante().pk)

        self.assertEqual(payload["preview_data"]["meta_line"], "COD: 60001")
        self.assertEqual(payload["preview_data"]["barcode_value"], "PB01-NEG")
        self.assertIn("^FDCOD: 60001^FS", payload["zpl_normal"])

    def test_codigo_con_solo_espacios_cae_en_cod_proscai(self):
        self._codigos("   ", "1FE00-NEG")
        variante = self._variante()

        payload = self._preview(producto_id=self.producto.pk)

        self.assertEqual(payload["preview_data"]["primary_line"], "COD: 1FE00-NEG")
        self.assertEqual(payload["preview_data"]["barcode_value"], "1FE00-NEG")
        self.assertIn("^FDCODIGO: 1FE00-NEG^FS", payload["zpl_normal"])
        # Ya es el código impreso: no se repite en la línea ``PROSCAI:``.
        self.assertNotIn("^FDPROSCAI:", payload["zpl_normal"])
        en_variante = self._preview(variante_id=variante.pk)
        self.assertEqual(en_variante["preview_data"]["meta_line"], "COD: 1FE00-NEG")
        self.assertIn("^FDCOD: 1FE00-NEG^FS", en_variante["zpl_normal"])

    def test_sin_codigos_cada_salida_usa_su_respaldo(self):
        self._codigos(None, "  ")
        variante = self._variante()
        pk = self.producto.pk

        payload = self._preview(producto_id=pk)

        self.assertEqual(payload["preview_data"]["primary_line"], f"COD: {pk}")
        self.assertEqual(payload["preview_data"]["barcode_value"], str(pk))
        self.assertIn(f"^FDCODIGO: PROD-{pk}^FS", payload["zpl_normal"])
        en_variante = self._preview(variante_id=variante.pk)
        self.assertEqual(en_variante["preview_data"]["meta_line"], "")
        self.assertNotIn("^FDCOD:", en_variante["zpl_normal"])


class LayerBServiceColisionTests(EtiquetaRFIDBaseTestCase):
    """Capa B: la carrera y la regeneración se traducen a 409, nunca a 500."""

    def _data(self, etiquetas=None, cantidad=1):
        data = {
            "producto": self.producto,
            "producto_variante": None,
            "cantidad": cantidad,
            "rfid_mode": True,
            "status": EtiquetaRFIDImpresion.Estatus.EXITO,
        }
        if etiquetas is not None:
            data["etiquetas"] = etiquetas
        return data

    def test_carrera_con_epc_de_cliente_devuelve_409_no_integrityerror(self):
        """Saltándose el serializer (simula la carrera) se obtiene 409 limpio."""
        self._crear_detalle_existente()

        with self.assertRaises(EtiquetaRFIDColision409) as ctx:
            RFIDLabelService.store_impresion(
                self._data(etiquetas=[{"epc": EPC_EXISTENTE}]), self.usuario
            )

        self.assertEqual(ctx.exception.status_code, 409)
        self.assertNotIn(EPC_EXISTENTE, str(ctx.exception.detail))

    def test_colision_generada_reintenta_y_termina_exitosa(self):
        """(c) Prueba clave del savepoint anidado.

        Fuerza colisión en el intento 1 y éxito en el 2. Si el ``bulk_create`` no
        estuviera envuelto en su propio ``transaction.atomic()``, al atrapar el
        ``IntegrityError`` la transacción externa quedaría ``needs_rollback`` y
        este segundo intento reventaría con ``TransactionManagementError`` en vez
        de completar. Que esta prueba pase ES la evidencia de que el savepoint
        funciona.
        """
        self._crear_detalle_existente()
        epc_bueno = "9999888877776666555500AA"

        respuestas = [
            [{"n": 1, "epc": EPC_EXISTENTE, "serial": "0001"}],
            [{"n": 1, "epc": epc_bueno, "serial": "0001"}],
        ]
        with patch.object(
            RFIDLabelService, "_generate_epc_list", side_effect=respuestas
        ) as mock_gen:
            impresion = RFIDLabelService.store_impresion(self._data(), self.usuario)

        self.assertEqual(mock_gen.call_count, 2)
        detalles = list(impresion.etiquetas.all())
        self.assertEqual(len(detalles), 1)
        self.assertEqual(detalles[0].epc, epc_bueno)
        # El encabezado sobrevivió al intento fallido: el savepoint sólo deshizo
        # el bulk_create, no el create() del header.
        self.assertTrue(
            EtiquetaRFIDImpresion.objects.filter(pk=impresion.pk).exists()
        )

    def test_colision_generada_persistente_agota_intentos_y_lanza_409(self):
        """(c) Tras ``MAX_INTENTOS_EPC`` fallos -> 409, no TransactionManagementError."""
        self._crear_detalle_existente()
        colision = [{"n": 1, "epc": EPC_EXISTENTE, "serial": "0001"}]

        with patch.object(
            RFIDLabelService, "_generate_epc_list", return_value=colision
        ) as mock_gen:
            with self.assertRaises(EtiquetaRFIDColision409) as ctx:
                RFIDLabelService.store_impresion(self._data(), self.usuario)

        self.assertEqual(mock_gen.call_count, MAX_INTENTOS_EPC)
        self.assertEqual(ctx.exception.status_code, 409)
        # Mensaje distinto al de la colisión del cliente, para distinguirlas en logs.
        self.assertIn("intentos", str(ctx.exception.detail))

    def test_colision_generada_deja_la_transaccion_usable(self):
        """El rollback del 409 no debe dejar la conexión rota ni datos huérfanos."""
        self._crear_detalle_existente()
        colision = [{"n": 1, "epc": EPC_EXISTENTE, "serial": "0001"}]

        with patch.object(
            RFIDLabelService, "_generate_epc_list", return_value=colision
        ):
            with self.assertRaises(EtiquetaRFIDColision409):
                RFIDLabelService.store_impresion(self._data(), self.usuario)

        # Si la transacción hubiera quedado marcada, este query reventaría.
        self.assertEqual(
            EtiquetaRFIDDetalle.objects.filter(epc=EPC_EXISTENTE).count(), 1
        )


class SucursalObligatoriaTests(EtiquetaRFIDBaseTestCase):
    """Un no-staff sin ``sucursal_default`` no debe poder crear la impresión.

    Antes se guardaba con ``sucursal=NULL`` y el autor no volvía a verla: el
    ``get_queryset`` del viewset filtra con ``sucursal_id__in=...`` y en SQL un
    ``IN`` nunca matchea ``NULL``, así que ``list`` la omitía y ``retrieve``
    devolvía 404 pese al 201 inicial.
    """

    def _data(self):
        return {
            "producto": self.producto,
            "producto_variante": None,
            "cantidad": 1,
            "rfid_mode": True,
            "status": EtiquetaRFIDImpresion.Estatus.EXITO,
        }

    def _usuario(self, **kwargs):
        base = {
            "username": f"u-{kwargs.get('email', 'x')}",
            "empresa": self.empresa,
            "sucursal_default": None,
        }
        base.update(kwargs)
        return Usuario.objects.create(**base)

    def test_no_staff_sin_sucursal_default_es_rechazado(self):
        """(a) Error claro y accionable, no un éxito silencioso con NULL."""
        user = self._usuario(email="sin-sucursal@example.com")

        with self.assertRaises(ValidationError) as ctx:
            RFIDLabelService.store_impresion(self._data(), user)

        self.assertIn("sucursal", str(ctx.exception.detail).lower())
        # Y sobre todo: no quedó ninguna fila huérfana.
        self.assertEqual(
            EtiquetaRFIDImpresion.objects.filter(sucursal__isnull=True).count(), 0
        )

    def test_superuser_sin_sucursal_default_tambien_es_rechazado(self):
        """El staff no está exento: sus filas NULL eran igual de invisibles.

        Un admin sin ``sucursal_default`` generaba impresiones que ningún
        operador de piso podía ver en ``list``. La exigencia aplica a todos.
        """
        user = self._usuario(email="root@example.com", is_superuser=True)

        with self.assertRaises(ValidationError):
            RFIDLabelService.store_impresion(self._data(), user)

        self.assertEqual(
            EtiquetaRFIDImpresion.objects.filter(sucursal__isnull=True).count(), 0
        )

    def test_admin_empresa_sin_sucursal_default_tambien_es_rechazado(self):
        user = self._usuario(email="admin@example.com", is_admin_empresa=True)

        with self.assertRaises(ValidationError):
            RFIDLabelService.store_impresion(self._data(), user)

    def test_staff_con_sucursal_default_crea_normalmente(self):
        """Lo que el staff conserva es saltarse la pertenencia, no la sucursal."""
        user = self._usuario(
            email="root2@example.com",
            is_superuser=True,
            sucursal_default=self.sucursal,
        )

        impresion = RFIDLabelService.store_impresion(self._data(), user)

        self.assertEqual(impresion.sucursal_id, self.sucursal.pk)

    def test_preview_no_exige_sucursal(self):
        """El preview no escribe nada: no debe bloquearse por falta de sucursal.

        ``_resolve_context`` lo comparten la escritura y el preview; meter ahí la
        exigencia sin condicionarla rompía ``GET /preview/`` para un usuario sin
        ``sucursal_default``, que antes respondía 200 con ``sucursal: null``.
        """
        user = self._usuario(email="preview@example.com")

        payload = RFIDLabelService.onboarding_preview(
            user, producto_id=self.producto.pk, cantidad=2
        )

        self.assertIsNone(payload["sucursal"])
        self.assertEqual(len(payload["etiquetas"]), 2)
        self.assertTrue(payload["zpl_rfid_first"])

    def test_usuario_normal_con_sucursal_default_no_cambia(self):
        """(c) Regresión: el flujo que ya funcionaba sigue igual."""
        impresion = RFIDLabelService.store_impresion(self._data(), self.usuario)

        self.assertEqual(impresion.sucursal_id, self.sucursal.pk)

    def test_la_impresion_creada_es_visible_para_su_autor(self):
        """El bug de origen: lo creado debe pasar el filtro de lectura."""
        impresion = RFIDLabelService.store_impresion(self._data(), self.usuario)

        visibles = EtiquetaRFIDImpresion.objects.filter(
            empresa=self.empresa,
            sucursal_id__in=self.usuario.sucursales_permitidas(),
        )

        self.assertIn(impresion, visibles)


class SavepointEsObligatorioTests(EtiquetaRFIDBaseTestCase):
    """Prueba A/B de por qué el ``atomic`` anidado del retry no es cosmético.

    Aísla el mecanismo puro de Django (``needs_rollback`` en
    ``django/db/transaction.py``) para dejar constancia del modo de fallo. Si
    alguien quita el ``with transaction.atomic()`` del bucle de reintentos en
    ``store_impresion``, el bucle se comporta como el caso negativo de abajo.
    """

    def test_sin_savepoint_la_transaccion_queda_rota(self):
        """Caso negativo: atrapar IntegrityError sin savepoint rompe la TX."""
        detalle = self._crear_detalle_existente()

        with self.assertRaises(TransactionManagementError):
            with transaction.atomic():
                try:
                    # Sin ``atomic`` anidado: no se abre savepoint.
                    EtiquetaRFIDDetalle.objects.create(
                        impresion=detalle.impresion,
                        epc=EPC_EXISTENTE,
                        barcode_value="X",
                    )
                except IntegrityError:
                    pass
                # Es este query posterior el que revienta, no el insert.
                EtiquetaRFIDDetalle.objects.count()

    def test_con_savepoint_la_transaccion_sigue_usable(self):
        """Caso positivo: el mismo flujo con savepoint permite continuar."""
        detalle = self._crear_detalle_existente()

        with transaction.atomic():
            try:
                with transaction.atomic():
                    EtiquetaRFIDDetalle.objects.create(
                        impresion=detalle.impresion,
                        epc=EPC_EXISTENTE,
                        barcode_value="X",
                    )
            except IntegrityError:
                pass
            # Con savepoint el query posterior sí corre: es exactamente lo que
            # permite que el intento 2 del bucle de regeneración exista.
            self.assertEqual(EtiquetaRFIDDetalle.objects.count(), 1)


class RegresionFlujoFelizTests(EtiquetaRFIDBaseTestCase):
    """(d) Sin colisiones, todo debe comportarse exactamente como antes."""

    def test_store_impresion_con_epc_generados(self):
        impresion = RFIDLabelService.store_impresion(
            {
                "producto": self.producto,
                "producto_variante": None,
                "cantidad": 3,
                "rfid_mode": True,
                "status": EtiquetaRFIDImpresion.Estatus.EXITO,
            },
            self.usuario,
        )

        detalles = list(impresion.etiquetas.all())
        self.assertEqual(impresion.cantidad, 3)
        self.assertEqual(len(detalles), 3)
        self.assertEqual(len({d.epc for d in detalles}), 3)
        for detalle in detalles:
            self.assertEqual(len(detalle.epc), 24)
            self.assertEqual(detalle.estado, EtiquetaRFIDDetalle.Estado.IMPRESO)

    def test_store_impresion_con_epc_del_cliente(self):
        etiquetas = [
            {"epc": "1111222233334444AAAA0001", "serial": "0001"},
            {"epc": "1111222233334444AAAA0002", "serial": "0002"},
        ]

        impresion = RFIDLabelService.store_impresion(
            {
                "producto": self.producto,
                "producto_variante": None,
                "cantidad": 2,
                "rfid_mode": True,
                "etiquetas": etiquetas,
                "status": EtiquetaRFIDImpresion.Estatus.PENDIENTE,
            },
            self.usuario,
        )

        detalles = list(impresion.etiquetas.order_by("epc"))
        self.assertEqual([d.epc for d in detalles], [e["epc"] for e in etiquetas])
        self.assertEqual(detalles[0].estado, EtiquetaRFIDDetalle.Estado.PENDIENTE)

    def test_rfid_mode_apagado_no_crea_detalles(self):
        impresion = RFIDLabelService.store_impresion(
            {
                "producto": self.producto,
                "producto_variante": None,
                "cantidad": 2,
                "rfid_mode": False,
            },
            self.usuario,
        )

        self.assertEqual(impresion.etiquetas.count(), 0)


class ScannerRFIDSeguridadTests(TestCase):
    """Webhook con token por lector y lecturas aisladas por empresa."""

    RECEIVE_URL = "/api/v1/wms/etiquetas-rfid/scans/receive/"
    SCANS_URL = "/api/v1/wms/etiquetas-rfid/scans/"
    CLEAR_URL = "/api/v1/wms/etiquetas-rfid/scans/clear/"
    STATS_URL = "/api/v1/wms/etiquetas-rfid/scanner-stats/"
    # ``scans/clear`` responde también los filtros aplicados (#1455).
    SIN_FILTROS = {"lector": None, "hasta_id": None}

    @classmethod
    def setUpTestData(cls):
        cls.empresa_a = Empresa.objects.create(codigo="rfid-a", razon_social="Empresa A")
        cls.empresa_b = Empresa.objects.create(codigo="rfid-b", razon_social="Empresa B")
        cls.sucursal_a = Sucursal.objects.create(empresa=cls.empresa_a, codigo="A1", nombre="A1")
        cls.sucursal_a2 = Sucursal.objects.create(empresa=cls.empresa_a, codigo="A2", nombre="A2")
        cls.sucursal_b = Sucursal.objects.create(empresa=cls.empresa_b, codigo="B1", nombre="B1")
        cls.lector_a = LectorRFID.objects.create(
            empresa=cls.empresa_a, sucursal=cls.sucursal_a, nombre="FX A"
        )
        cls.lector_a2 = LectorRFID.objects.create(
            empresa=cls.empresa_a, sucursal=cls.sucursal_a2, nombre="FX A2"
        )
        cls.lector_b = LectorRFID.objects.create(
            empresa=cls.empresa_b, sucursal=cls.sucursal_b, nombre="FX B"
        )
        cls.usuario_a = Usuario.objects.create(
            username="scan-a",
            email="scan-a@example.com",
            empresa=cls.empresa_a,
            sucursal_default=cls.sucursal_a,
        )
        cls.usuario_sin_sucursales = Usuario.objects.create(
            username="scan-a-sin-suc", email="scan-a-sin-suc@example.com", empresa=cls.empresa_a
        )
        cls.usuario_sin_empresa = Usuario.objects.create(
            username="scan-sin-emp", email="scan-sin-emp@example.com"
        )
        cls.admin_a = Usuario.objects.create(
            username="scan-admin-a",
            email="scan-admin-a@example.com",
            empresa=cls.empresa_a,
            is_admin_empresa=True,
        )
        # EC-884: el superusuario se acota a su empresa activa (A), como en EC-882.
        cls.superuser = Usuario.objects.create(
            username="scan-root",
            email="scan-root@example.com",
            is_superuser=True,
            empresa=cls.empresa_a,
        )

    def _post_receive(self, payload=None, **extra):
        return self.client.post(
            self.RECEIVE_URL,
            data=json.dumps(payload or [{"epcId": "AAAABBBBCCCCDDDDEEEE0001"}]),
            content_type="application/json",
            **extra,
        )

    def _sembrar(self, empresa, lector, n, prefijo):
        RfidScan.objects.bulk_create(
            [RfidScan(empresa=empresa, lector=lector, epc=f"{prefijo}{i:08d}") for i in range(n)]
        )

    def _api(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    # ── Webhook ───────────────────────────────────────────────────────

    def test_receive_sin_token_401(self):
        self.assertEqual(self._post_receive().status_code, 401)
        self.assertEqual(RfidScan.objects.count(), 0)

    def test_receive_token_invalido_401(self):
        resp = self._post_receive(HTTP_X_RFID_TOKEN="no-existe")
        self.assertEqual(resp.status_code, 401)

    def test_receive_lector_inactivo_401(self):
        LectorRFID.objects.filter(pk=self.lector_a.pk).update(activo=False)
        resp = self._post_receive(HTTP_X_RFID_TOKEN=self.lector_a.token)
        self.assertEqual(resp.status_code, 401)

    def test_receive_header_liga_empresa_y_lector(self):
        resp = self._post_receive(HTTP_X_RFID_TOKEN=self.lector_a.token)
        self.assertEqual(resp.status_code, 200)
        scan = RfidScan.objects.get()
        self.assertEqual(scan.empresa_id, self.empresa_a.pk)
        self.assertEqual(scan.lector_id, self.lector_a.pk)
        self.lector_a.refresh_from_db()
        self.assertIsNotNone(self.lector_a.ultima_lectura)

    def test_receive_token_en_query_string(self):
        self.client.post(
            f"{self.RECEIVE_URL}?token={self.lector_b.token}",
            data=json.dumps([{"epcId": "AAAABBBBCCCCDDDDEEEE0002"}]),
            content_type="application/json",
        )
        self.assertEqual(RfidScan.objects.get().empresa_id, self.empresa_b.pk)

    def test_receive_bearer(self):
        resp = self._post_receive(HTTP_AUTHORIZATION=f"Bearer {self.lector_a.token}")
        self.assertEqual(resp.status_code, 200)

    # ── API ───────────────────────────────────────────────────────────

    def test_scans_filtra_por_empresa_antes_del_limite(self):
        self._sembrar(self.empresa_a, self.lector_a, 3, "aaaa")
        self._sembrar(self.empresa_b, self.lector_b, 60, "bbbb")

        resp = self._api(self.usuario_a).get(self.SCANS_URL)

        self.assertEqual(resp.status_code, 200)
        epcs = [s["epc"] for s in resp.json()["scans"]]
        self.assertEqual(len(epcs), 3)
        self.assertTrue(all(e.startswith("aaaa") for e in epcs))

    # ── Cursor ``despues_de_id`` (EC-982) ─────────────────────────────

    def _ids_scans(self, user, **params):
        resp = self._api(user).get(self.SCANS_URL, params)
        self.assertEqual(resp.status_code, 200, resp.content)
        return [s["id"] for s in resp.json()["scans"]]

    def test_cursor_solo_lecturas_con_id_mayor(self):
        self._sembrar(self.empresa_a, self.lector_a, 3, "viej")
        corte = RfidScan.objects.order_by("-id").values_list("id", flat=True).first()
        self._sembrar(self.empresa_a, self.lector_a, 2, "nuev")
        nuevas = list(RfidScan.objects.filter(pk__gt=corte).order_by("id").values_list("id", flat=True))

        # Con cursor, por ``id`` ascendente (EC-984).
        self.assertEqual(self._ids_scans(self.admin_a, despues_de_id=corte), nuevas)
        # Sin cursor, igual que antes: las cinco.
        self.assertEqual(len(self._ids_scans(self.admin_a)), 5)
        # Cursor en 0 = sin recorte; cursor más allá de todo = vacío.
        self.assertEqual(len(self._ids_scans(self.admin_a, despues_de_id=0)), 5)
        self.assertEqual(self._ids_scans(self.admin_a, despues_de_id=nuevas[-1]), [])

    def test_cursor_con_limite_toma_las_mas_viejas_despues_del_corte(self):
        self._sembrar(self.empresa_a, self.lector_a, 2, "viej")
        corte = RfidScan.objects.order_by("-id").values_list("id", flat=True).first()
        self._sembrar(self.empresa_a, self.lector_a, 5, "nuev")
        nuevas = list(RfidScan.objects.filter(pk__gt=corte).order_by("id").values_list("id", flat=True))

        self.assertEqual(self._ids_scans(self.admin_a, despues_de_id=corte, limite=3), nuevas[:3])

    # ── Cursor ascendente: polls consecutivos sin saltos (EC-984) ─────

    def _recibir(self, epcs, lector=None):
        """Lote por ``scans/receive/`` (llena ``RfidLecturaUltima``); envejece
        ``visto`` antes para pasar la ventana de dedupe de 30 s."""
        from datetime import timedelta

        from django.utils import timezone

        RfidLecturaUltima.objects.update(visto=timezone.now() - timedelta(seconds=31))
        lector = lector or self.lector_a
        resp = self._post_receive([{"epcId": e} for e in epcs], HTTP_X_RFID_TOKEN=lector.token)
        self.assertEqual(resp.status_code, 200, resp.content)

    def _recorrer(self, user, cursor, **params):
        """Pollea como el frontend: el cursor avanza al ``id`` más alto de cada
        respuesta, hasta una respuesta vacía. Devuelve los ids de cada poll."""
        polls = []
        for _ in range(20):
            ids = self._ids_scans(user, despues_de_id=cursor, **params)
            if not ids:
                return polls
            self.assertEqual(ids, sorted(ids))
            polls.append(ids)
            cursor = max(ids)
        self.fail("El recorrido no terminó")

    def test_cursor_recorre_mas_lecturas_que_el_limite(self):
        self._recibir(["0000AAAA%08d" % i for i in range(2)])
        corte = RfidScan.objects.order_by("-id").values_list("id", flat=True).first()
        # Una tarima: 7 lecturas de golpe, con ``limite=3`` entre dos polls.
        self._recibir(["1111BBBB%08d" % i for i in range(7)])
        esperadas = list(RfidScan.objects.filter(pk__gt=corte).order_by("id").values_list("id", flat=True))
        self.assertEqual(len(esperadas), 7)

        polls = self._recorrer(self.admin_a, corte, limite=3)

        self.assertEqual([len(p) for p in polls], [3, 3, 1])
        self.assertEqual([i for p in polls for i in p], esperadas)
        # Lo mismo con ``lector``.
        polls = self._recorrer(self.admin_a, corte, limite=3, lector=self.lector_a.pk)
        self.assertEqual([i for p in polls for i in p], esperadas)

    def test_cursor_con_unicos_recorre_todos_los_epc(self):
        self._recibir(["0000AAAA%08d" % i for i in range(2)])
        corte = RfidScan.objects.order_by("-id").values_list("id", flat=True).first()
        epcs = ["2222CCCC%08d" % i for i in range(5)]
        self._recibir(epcs)
        # Releídos: la última de cada EPC es la del segundo lote.
        self._recibir(epcs[:3])
        ultimas = sorted(
            RfidLecturaUltima.objects.filter(epc__in=epcs).values_list("scan_id", flat=True)
        )
        self.assertEqual(len(ultimas), 5)

        for extra in ({}, {"lector": self.lector_a.pk}):
            with self.subTest(**extra):
                polls = self._recorrer(self.admin_a, corte, limite=2, unicos=1, **extra)
                self.assertEqual([len(p) for p in polls], [2, 2, 1])
                self.assertEqual([i for p in polls for i in p], ultimas)

    def test_cursor_con_unicos_y_varios_lectores_no_salta_epc(self):
        # Mismo EPC en dos lectores: sin ``lector`` sale una vez (la más reciente).
        self._recibir(["0000AAAA00000000"])
        corte = RfidScan.objects.order_by("-id").values_list("id", flat=True).first()
        self._recibir(["3333DDDD%08d" % i for i in range(4)], lector=self.lector_a)
        self._recibir(["3333DDDD00000000", "3333DDDD00000001"], lector=self.lector_a2)

        polls = self._recorrer(self.admin_a, corte, limite=2, unicos=1)
        epcs = [
            RfidScan.objects.get(pk=i).epc for p in polls for i in p
        ]
        self.assertEqual(sorted(epcs), ["3333DDDD%08d" % i for i in range(4)])
        # Solo el lector A2: sus dos EPC; las de A no se cuelan.
        polls = self._recorrer(self.admin_a, corte, limite=1, unicos=1, lector=self.lector_a2.pk)
        self.assertEqual(
            sorted(RfidScan.objects.get(pk=i).lector_id for p in polls for i in p),
            [self.lector_a2.pk] * 2,
        )

    def test_cursor_recorrido_no_cruza_empresas(self):
        self._recibir(["0000AAAA00000000"])
        corte = RfidScan.objects.order_by("-id").values_list("id", flat=True).first()
        self._recibir(["4444EEEE%08d" % i for i in range(3)], lector=self.lector_b)
        self._recibir(["5555FFFF%08d" % i for i in range(3)])
        self._recibir(["4444EEEE%08d" % i for i in range(3, 6)], lector=self.lector_b)
        propias = list(
            RfidScan.objects.filter(pk__gt=corte, empresa=self.empresa_a).order_by("id").values_list("id", flat=True)
        )

        for user in (self.admin_a, self.superuser):
            for extra in ({}, {"unicos": 1}):
                with self.subTest(user=user.username, **extra):
                    polls = self._recorrer(user, corte, limite=2, **extra)
                    self.assertEqual([i for p in polls for i in p], propias)
        # Lector de otra empresa: 404, también con cursor.
        resp = self._api(self.admin_a).get(
            self.SCANS_URL, {"despues_de_id": corte, "lector": self.lector_b.pk}
        )
        self.assertEqual(resp.status_code, 404)

    def test_sin_cursor_orden_sin_cambios(self):
        from datetime import timedelta

        from django.utils import timezone

        self._sembrar(self.empresa_a, self.lector_a, 5, "orde")
        ids = list(RfidScan.objects.order_by("id").values_list("id", flat=True))
        # ``created_at`` fuera del orden de ``id``: la más vieja por id es la más
        # reciente por fecha, y dos comparten fecha (desempata ``-id``).
        ahora = timezone.now()
        RfidScan.objects.filter(pk=ids[0]).update(created_at=ahora + timedelta(hours=1))
        RfidScan.objects.filter(pk__in=ids[1:3]).update(created_at=ahora - timedelta(hours=1))
        esperadas = [ids[0], ids[4], ids[3], ids[2], ids[1]]
        self.assertEqual(
            list(RfidScan.objects.order_by("-created_at", "-id").values_list("id", flat=True)), esperadas
        )
        self.assertNotEqual(esperadas, sorted(ids, reverse=True))

        self.assertEqual(self._ids_scans(self.admin_a), esperadas)
        self.assertEqual(self._ids_scans(self.admin_a, limite=2), esperadas[:2])
        self.assertEqual(self._ids_scans(self.admin_a, lector=self.lector_a.pk), esperadas)

    def test_cursor_solo_match_recorre_las_etiquetas_impresas(self):
        self._recibir(["0000AAAA00000000"])
        corte = RfidScan.objects.order_by("-id").values_list("id", flat=True).first()
        nuestras = [self._etiqueta_a(epc="6666AAAA%08d" % i).epc for i in range(5)]
        ajenas = ["3035C9D3%08d" % i for i in range(4)]
        # Intercaladas: etiqueta, ajena, etiqueta...
        self._recibir([e for par in zip(nuestras, ajenas) for e in par] + [nuestras[-1]])
        ligadas = list(
            RfidScan.objects.filter(pk__gt=corte, etiqueta__isnull=False).order_by("id").values_list("id", flat=True)
        )
        self.assertEqual(len(ligadas), 5)

        for extra in ({}, {"unicos": 1}, {"lector": self.lector_a.pk}):
            with self.subTest(**extra):
                polls = self._recorrer(self.admin_a, corte, limite=2, solo_match=1, **extra)
                self.assertEqual([len(p) for p in polls], [2, 2, 1])
                self.assertEqual([i for p in polls for i in p], ligadas)

    def test_cursor_no_admin_recorre_solo_sus_sucursales(self):
        self._recibir(["0000AAAA00000000"])
        corte = RfidScan.objects.order_by("-id").values_list("id", flat=True).first()
        self._recibir(["7777AAAA%08d" % i for i in range(3)], lector=self.lector_a)
        self._recibir(["7777A2A2%08d" % i for i in range(3)], lector=self.lector_a2)
        self._recibir(["7777AAAA%08d" % i for i in range(3, 5)], lector=self.lector_a)
        propias = list(
            RfidScan.objects.filter(pk__gt=corte, lector=self.lector_a).order_by("id").values_list("id", flat=True)
        )
        self.assertEqual(len(propias), 5)

        for extra in ({}, {"unicos": 1}):
            with self.subTest(**extra):
                polls = self._recorrer(self.usuario_a, corte, limite=2, **extra)
                self.assertEqual([len(p) for p in polls], [2, 2, 1])
                self.assertEqual([i for p in polls for i in p], propias)

    def test_unicos_no_admin_no_pierde_epc_leido_luego_en_otra_sucursal(self):
        # EPC X: primero el lector de su sucursal (A), luego el de otra (A2). La
        # última de la empresa es la de A2; un no admin de A debe ver la de A.
        self._recibir(["0000AAAA00000000"])
        corte = RfidScan.objects.order_by("-id").values_list("id", flat=True).first()
        self._recibir(["8888ABCD00000001"], lector=self.lector_a)
        propia = RfidScan.objects.get(epc="8888ABCD00000001", lector=self.lector_a).pk
        self._recibir(["8888ABCD00000001"], lector=self.lector_a2)
        ajena = RfidScan.objects.get(epc="8888ABCD00000001", lector=self.lector_a2).pk

        # Sin cursor y con cursor: sale la de su lector, nunca la de A2.
        for extra in ({}, {"despues_de_id": corte}):
            with self.subTest(**extra):
                ids = self._ids_scans(self.usuario_a, unicos=1, **extra)
                self.assertIn(propia, ids)
                self.assertNotIn(ajena, ids)
        # El admin ve la más reciente de la empresa (la de A2), una sola vez.
        ids_admin = self._ids_scans(self.admin_a, unicos=1, despues_de_id=corte)
        self.assertIn(ajena, ids_admin)
        self.assertNotIn(propia, ids_admin)

    def test_cursor_unicos_elige_la_ultima_por_id(self):
        # ``visto`` invertido respecto al ``id`` (dos receive simultáneos): con
        # cursor manda el ``id``, así la lectura posterior al cursor no se pierde.
        from datetime import timedelta

        from django.utils import timezone

        self._recibir(["9999ABCD00000001"], lector=self.lector_a)
        vieja = RfidScan.objects.get(epc="9999ABCD00000001", lector=self.lector_a).pk
        self._recibir(["9999ABCD00000001"], lector=self.lector_a2)
        nueva = RfidScan.objects.get(epc="9999ABCD00000001", lector=self.lector_a2).pk
        RfidLecturaUltima.objects.filter(scan_id=nueva).update(visto=timezone.now() - timedelta(hours=1))
        RfidLecturaUltima.objects.filter(scan_id=vieja).update(visto=timezone.now())

        self.assertEqual(self._ids_scans(self.admin_a, unicos=1, despues_de_id=vieja), [nueva])
        self.assertEqual(self._ids_scans(self.admin_a, unicos=1, despues_de_id=0), [nueva])
        # Sin cursor, como siempre: la de ``visto`` más reciente.
        self.assertEqual(self._ids_scans(self.admin_a, unicos=1), [vieja])

    def test_cursor_con_unicos_busca_la_ultima_lectura_entre_las_nuevas(self):
        # Por ``scans/receive/`` con el token del lector: así se llena
        # ``RfidLecturaUltima``, de donde sale ``unicos`` (#1460). Entre lotes se
        # envejece ``visto`` para pasar la ventana de dedupe de 30 s.
        from datetime import timedelta

        from django.utils import timezone

        def recibir(*epcs):
            RfidLecturaUltima.objects.update(visto=timezone.now() - timedelta(seconds=31))
            resp = self._post_receive([{"epcId": e} for e in epcs], HTTP_X_RFID_TOKEN=self.lector_a.token)
            self.assertEqual(resp.status_code, 200, resp.content)

        def ultima(epc):
            return RfidScan.objects.filter(epc=epc).order_by("-id").values_list("id", flat=True).first()

        # AAAA antes y después del corte; BBBB solo antes; CCCC solo después.
        recibir("AAAABBBBCCCCDDDD0001", "BBBBCCCCDDDDEEEE0001")
        viejo = ultima("AAAABBBBCCCCDDDD0001")
        corte = RfidScan.objects.order_by("-id").values_list("id", flat=True).first()
        recibir("AAAABBBBCCCCDDDD0001")
        r1 = ultima("AAAABBBBCCCCDDDD0001")
        recibir("AAAABBBBCCCCDDDD0001", "CCCCDDDDEEEEFFFF0001")
        r2, r3 = ultima("AAAABBBBCCCCDDDD0001"), ultima("CCCCDDDDEEEEFFFF0001")
        self.assertEqual(len({viejo, r1, r2, r3}), 4)

        ids = self._ids_scans(self.admin_a, despues_de_id=corte, unicos=1)
        self.assertEqual(sorted(ids), sorted([r2, r3]))
        # Combinado con ``lector``: lo mismo; con otro lector de la empresa, nada.
        self.assertEqual(
            sorted(self._ids_scans(self.admin_a, despues_de_id=corte, unicos=1, lector=self.lector_a.pk)),
            sorted([r2, r3]),
        )
        # Cursor más allá de la última lectura de cada EPC: vacío.
        self.assertEqual(self._ids_scans(self.admin_a, despues_de_id=max(r2, r3), unicos=1), [])
        # Con solo_match: solo las ligadas a etiqueta (ninguna aquí).
        self.assertEqual(self._ids_scans(self.admin_a, despues_de_id=corte, unicos=1, solo_match=1), [])

    def test_cursor_invalido_400(self):
        for valor in ("x", "-1", "1.5", "99999999999999999999"):
            with self.subTest(valor=valor):
                resp = self._api(self.admin_a).get(self.SCANS_URL, {"despues_de_id": valor})
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn("despues_de_id", resp.json())
        # Vacío = sin cursor, como los demás filtros enteros del repo.
        self.assertEqual(self._api(self.admin_a).get(self.SCANS_URL, {"despues_de_id": ""}).status_code, 200)

    def test_cursor_no_cruza_empresas(self):
        self._sembrar(self.empresa_b, self.lector_b, 3, "bbbb")
        self._sembrar(self.empresa_a, self.lector_a, 1, "aaaa")
        self._sembrar(self.empresa_b, self.lector_b, 3, "bbbb")
        propia = RfidScan.objects.get(empresa=self.empresa_a).pk

        self.assertEqual(self._ids_scans(self.admin_a, despues_de_id=0), [propia])
        self.assertEqual(self._ids_scans(self.superuser, despues_de_id=0), [propia])
        self.assertEqual(self._ids_scans(self.admin_a, despues_de_id=propia), [])

    # ── ``cursor`` explícito (EC-998) ─────────────────────────────────

    def _scans(self, user, **params):
        resp = self._api(user).get(self.SCANS_URL, params)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def _max(self, **filtro):
        return RfidScan.objects.filter(**filtro).order_by("-id").values_list("id", flat=True).first()

    def test_cursor_sin_despues_de_id_es_el_mas_alto_visible(self):
        self._sembrar(self.empresa_a, self.lector_a, 3, "aaaa")
        self._sembrar(self.empresa_a, self.lector_a2, 2, "a2a2")
        self._sembrar(self.empresa_b, self.lector_b, 4, "bbbb")  # ids más altos, de otra empresa
        tope_a = self._max(empresa=self.empresa_a)
        tope_lector_a = self._max(lector=self.lector_a)
        for user in (self.admin_a, self.superuser):
            with self.subTest(user=user.username):
                data = self._scans(user)
                self.assertEqual(set(data), {"scans", "debug_get", "cursor"})
                self.assertEqual(data["cursor"], tope_a)
                # ``solo_match`` vacía ``scans`` pero no mueve el cursor.
                data = self._scans(user, solo_match=1, unicos=1)
                self.assertEqual((data["scans"], data["cursor"]), ([], tope_a))
                self.assertEqual(self._scans(user, lector=self.lector_a.pk)["cursor"], tope_lector_a)
        # No admin: solo los lectores de sus sucursales.
        self.assertEqual(self._scans(self.usuario_a)["cursor"], tope_lector_a)
        self.assertEqual(self._scans(self.usuario_sin_sucursales)["cursor"], 0)

    def test_cursor_con_el_feed_vacio(self):
        self._sembrar(self.empresa_b, self.lector_b, 3, "bbbb")
        for user in (self.admin_a, self.superuser, self.usuario_sin_empresa):
            with self.subTest(user=user.username):
                data = self._scans(user)
                self.assertEqual((data["scans"], data["cursor"]), ([], 0))
        self.assertEqual(self._scans(self.admin_a, despues_de_id=0)["cursor"], 0)

    def test_cursor_con_despues_de_id(self):
        self._sembrar(self.empresa_a, self.lector_a, 3, "viej")
        corte = self._max()
        self._sembrar(self.empresa_a, self.lector_a, 4, "nuev")
        nuevas = list(RfidScan.objects.filter(pk__gt=corte).order_by("id").values_list("id", flat=True))
        self.assertEqual(self._scans(self.admin_a, despues_de_id=corte)["cursor"], nuevas[-1])
        # El más alto devuelto, no el más alto que existe.
        self.assertEqual(self._scans(self.admin_a, despues_de_id=corte, limite=2)["cursor"], nuevas[1])
        # Nada nuevo: el mismo cursor, también con un ``despues_de_id`` mayor que todo.
        self.assertEqual(self._scans(self.admin_a, despues_de_id=nuevas[-1])["cursor"], nuevas[-1])
        self.assertEqual(self._scans(self.admin_a, despues_de_id=nuevas[-1] + 100)["cursor"], nuevas[-1] + 100)
        self.assertEqual(self._scans(self.admin_a, despues_de_id=corte, solo_match=1)["cursor"], corte)

    def test_cursor_deja_fuera_lecturas_viejas_ligadas_despues(self):
        """El caso del feed filtrado: arrancar con el ``id`` más alto de ``scans``
        (vacío con ``solo_match``) dejaba entrar una lectura vieja que después se
        liga a una etiqueta (``ligar_lecturas_previas``)."""
        vieja = RfidScan.objects.create(empresa=self.empresa_a, lector=self.lector_a, epc="EEEE0000000000000000AAAA")
        self._sembrar(self.empresa_a, self.lector_a, 2, "ajen")  # tags ajenos, sin etiqueta
        inicio = self._scans(self.admin_a, solo_match=1)
        self.assertEqual(inicio["scans"], [])
        self.assertGreater(inicio["cursor"], vieja.pk)
        impresion = EtiquetaRFIDImpresion.objects.create(empresa=self.empresa_a, sucursal=self.sucursal_a, cantidad=1)
        detalle = EtiquetaRFIDDetalle.objects.create(impresion=impresion, epc=vieja.epc, barcode_value="X")
        RfidScan.objects.filter(pk=vieja.pk).update(etiqueta=detalle)
        siguiente = self._scans(self.admin_a, solo_match=1, despues_de_id=inicio["cursor"])
        self.assertEqual(siguiente["scans"], [])
        self.assertEqual(self._ids_scans(self.admin_a, solo_match=1, despues_de_id=0), [vieja.pk])

    def test_cursor_se_fija_antes_de_leer_scans(self):
        """Una lectura que llega después de fijar el cursor sale en el siguiente
        polling; una que llegó antes ya viene en la respuesta de arranque. Con el
        cursor calculado después de leer ``scans``, la del medio quedaba debajo
        del cursor sin haber salido nunca."""
        from unittest import mock

        from wms.api.views import EtiquetaRFIDViewSet

        self._sembrar(self.empresa_a, self.lector_a, 2, "aaaa")
        original = EtiquetaRFIDViewSet._cursor_de_arranque
        llegadas = {}

        def con_llegadas(user, lector_id):
            llegadas["antes"] = RfidScan.objects.create(empresa=self.empresa_a, lector=self.lector_a, epc="ANTES0000000000000000001")
            cursor = original(user, lector_id)
            llegadas["despues"] = RfidScan.objects.create(empresa=self.empresa_a, lector=self.lector_a, epc="DESPU0000000000000000001")
            return cursor

        with mock.patch.object(EtiquetaRFIDViewSet, "_cursor_de_arranque", staticmethod(con_llegadas)):
            inicio = self._scans(self.admin_a)
        self.assertEqual(inicio["cursor"], llegadas["antes"].pk)
        self.assertIn(llegadas["antes"].pk, [s["id"] for s in inicio["scans"]])
        # La del medio queda arriba del cursor (puede venir también en el arranque,
        # que el cliente descarta): el siguiente polling la trae.
        self.assertGreater(llegadas["despues"].pk, inicio["cursor"])
        siguiente = self._scans(self.admin_a, despues_de_id=inicio["cursor"])
        self.assertEqual([s["id"] for s in siguiente["scans"]], [llegadas["despues"].pk])

    def test_cursor_de_arranque_igual_al_de_visibles_para(self):
        """El cursor de un no admin, partido en sus dos ramas (lectores de sus
        sucursales y lecturas sin lector), es el mismo que el ``id`` más alto de
        ``visibles_para`` para cualquier usuario y filtro de lector."""
        from wms.api.views import EtiquetaRFIDViewSet

        impresiones = {
            suc: EtiquetaRFIDImpresion.objects.create(empresa=self.empresa_a, sucursal=suc, cantidad=1)
            for suc in (self.sucursal_a, self.sucursal_a2)
        }
        etiquetas = {
            suc: EtiquetaRFIDDetalle.objects.create(impresion=imp, epc=f"CAFE{suc.pk:020d}", barcode_value="X")
            for suc, imp in impresiones.items()
        }
        self._sembrar(self.empresa_a, self.lector_a, 3, "aaaa")
        self._sembrar(self.empresa_a, self.lector_a2, 3, "a2a2")
        # Sin lector (sin token): visibles por la sucursal de su etiqueta; la última, de a2.
        RfidScan.objects.create(empresa=self.empresa_a, epc=etiquetas[self.sucursal_a].epc, etiqueta=etiquetas[self.sucursal_a])
        RfidScan.objects.create(empresa=self.empresa_a, epc=etiquetas[self.sucursal_a2].epc, etiqueta=etiquetas[self.sucursal_a2])
        self._sembrar(self.empresa_b, self.lector_b, 2, "bbbb")
        usuarios = (self.admin_a, self.superuser, self.usuario_a, self.usuario_sin_sucursales, self.usuario_sin_empresa)
        for user in usuarios:
            for lector_id in (None, self.lector_a.pk, self.lector_a2.pk, self.lector_b.pk):
                with self.subTest(user=user.username, lector=lector_id):
                    visibles = RfidScan.objects.visibles_para(user)
                    if lector_id is not None:
                        visibles = visibles.filter(lector_id=lector_id)
                    esperado = visibles.order_by("-id").values_list("id", flat=True).first() or 0
                    self.assertEqual(EtiquetaRFIDViewSet._cursor_de_arranque(user, lector_id), esperado)
        # El no admin de la sucursal A: su lector y la lectura sin lector de A, no las de A2.
        self.assertEqual(
            EtiquetaRFIDViewSet._cursor_de_arranque(self.usuario_a, None),
            RfidScan.objects.get(etiqueta=etiquetas[self.sucursal_a]).pk,
        )

    def test_cursor_cuesta_una_consulta_solo_sin_despues_de_id(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        self._sembrar(self.empresa_a, self.lector_a, 5, "aaaa")
        corte = self._max()
        api = self._api(self.admin_a)
        with CaptureQueriesContext(connection) as sin_cursor:
            api.get(self.SCANS_URL)
        with CaptureQueriesContext(connection) as con_cursor:
            api.get(self.SCANS_URL, {"despues_de_id": corte})
        # Una consulta extra solo sin ``despues_de_id``: la del id más alto visible.
        self.assertEqual(len(sin_cursor), len(con_cursor) + 1)
        tope = [q["sql"] for q in sin_cursor if q["sql"].startswith('SELECT "rfid_scans"."id" AS "id" FROM') and q["sql"].endswith("DESC LIMIT 1")]
        self.assertEqual(len(tope), 1)

    def test_scans_no_admin_solo_ve_lectores_de_sus_sucursales(self):
        self._sembrar(self.empresa_a, self.lector_a, 1, "aaaa")
        self._sembrar(self.empresa_a, self.lector_a2, 1, "a2a2")

        epcs = [s["epc"] for s in self._api(self.usuario_a).get(self.SCANS_URL).json()["scans"]]

        self.assertEqual(epcs, ["aaaa00000000"])

    def test_scans_admin_ve_toda_su_empresa(self):
        self._sembrar(self.empresa_a, self.lector_a, 1, "aaaa")
        self._sembrar(self.empresa_a, self.lector_a2, 1, "a2a2")
        self._sembrar(self.empresa_b, self.lector_b, 1, "bbbb")
        resp = self._api(self.admin_a).get(self.SCANS_URL)
        self.assertEqual(len(resp.json()["scans"]), 2)

    def test_scans_sin_empresa_o_sin_sucursales_no_ve_nada(self):
        self._sembrar(self.empresa_a, self.lector_a, 2, "aaaa")
        for user in (self.usuario_sin_empresa, self.usuario_sin_sucursales):
            with self.subTest(user=user.username):
                resp = self._api(user).get(self.SCANS_URL)
                self.assertEqual(resp.json()["scans"], [])

    def test_scans_match_no_cruza_etiquetas_de_otra_empresa(self):
        impresion_b = EtiquetaRFIDImpresion.objects.create(
            empresa=self.empresa_b, sucursal=self.sucursal_b, cantidad=1
        )
        EtiquetaRFIDDetalle.objects.create(
            impresion=impresion_b, epc="BBBBBBBBBBBBBBBBBBBB0001", barcode_value="X"
        )
        RfidScan.objects.create(
            empresa=self.empresa_a, lector=self.lector_a, epc="bbbbbbbbbbbbbbbbbbbb0001"
        )

        scan = self._api(self.usuario_a).get(self.SCANS_URL).json()["scans"][0]

        self.assertFalse(scan["match_impresion"])
        self.assertNotIn("impresion_folio", scan)

    def _etiqueta_a(self, epc="00001A7F61EC000474479706"):
        impresion = EtiquetaRFIDImpresion.objects.create(
            empresa=self.empresa_a, sucursal=self.sucursal_a, cantidad=1, status="EXITO"
        )
        return EtiquetaRFIDDetalle.objects.create(
            impresion=impresion, epc=epc, barcode_value="X", estado="IMPRESO"
        )

    def test_receive_liga_la_lectura_y_marca_leida(self):
        detalle = self._etiqueta_a()
        self.client.post(
            self.RECEIVE_URL,
            data=json.dumps([{"epcId": detalle.epc.lower()}, {"epcId": "3035C9D350033A40004311F1"}]),
            content_type="application/json",
            HTTP_X_RFID_TOKEN=self.lector_a.token,
        )

        nuestra = RfidScan.objects.get(epc=detalle.epc)
        ajena = RfidScan.objects.get(epc="3035C9D350033A40004311F1")
        self.assertEqual(nuestra.etiqueta_id, detalle.pk)
        self.assertIsNone(ajena.etiqueta_id)
        detalle.refresh_from_db()
        self.assertEqual(detalle.estado, "LEIDO")
        self.assertIsNotNone(detalle.leida_at)

        scans = {s["epc"]: s for s in self._api(self.usuario_a).get(self.SCANS_URL).json()["scans"]}
        self.assertTrue(scans[detalle.epc]["match_impresion"])
        self.assertEqual(scans[detalle.epc]["impresion_folio"], detalle.impresion.folio)
        self.assertFalse(scans["3035C9D350033A40004311F1"]["match_impresion"])

    def test_registro_tardio_liga_lecturas_previas(self):
        RfidScan.objects.create(
            empresa=self.empresa_a, lector=self.lector_a, epc="00001A7F61EC000474479706"
        )
        impresion = EtiquetaRFIDImpresion.objects.create(
            empresa=self.empresa_a, sucursal=self.sucursal_a, cantidad=1
        )
        EtiquetaRFIDDetalle.objects.create(
            impresion=impresion, epc="00001A7F61EC000474479706", barcode_value="X"
        )

        from wms.services.rfid_scan_service import ligar_lecturas_previas

        self.assertEqual(ligar_lecturas_previas(impresion), 1)
        self.assertEqual(
            RfidScan.objects.get().etiqueta.epc, "00001A7F61EC000474479706"
        )
        self.assertEqual(impresion.etiquetas.get().estado, "LEIDO")

    # ── Formato real del IoT Connector de Zebra (FX7500/FX9600) ───────

    def _evento_simple(self, epc, antena=1, rssi=-55):
        return {
            "data": {"eventNum": 1, "format": "epc", "idHex": epc, "antenna": antena, "peakRssi": rssi},
            "timestamp": "2026-11-05T10:00:00.000-0600",
            "type": "SIMPLE",
        }

    def test_receive_basic_auth_con_token_como_password(self):
        """El HTTP POST del IoT Connector solo ofrece Basic: contraseña = token."""
        import base64

        cred = base64.b64encode(f"fx-toneles:{self.lector_a.token}".encode()).decode()
        resp = self._post_receive(HTTP_AUTHORIZATION=f"Basic {cred}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(RfidScan.objects.get().lector_id, self.lector_a.pk)

        malo = base64.b64encode(b"fx-toneles:otro").decode()
        self.assertEqual(self._post_receive(HTTP_AUTHORIZATION=f"Basic {malo}").status_code, 401)

    def test_receive_un_solo_evento_simple(self):
        """Un evento suelto ({"data": {...}}) antes se descartaba completo."""
        detalle = self._etiqueta_a()
        resp = self._post_receive(
            self._evento_simple(detalle.epc.lower(), antena=2, rssi=-61),
            HTTP_X_RFID_TOKEN=self.lector_a.token,
        )
        self.assertEqual(resp.status_code, 200)
        scan = RfidScan.objects.get()
        self.assertEqual((scan.epc, scan.antenna, scan.rssi), (detalle.epc, 2, -61.0))
        self.assertEqual(scan.etiqueta_id, detalle.pk)

    def test_receive_lote_en_arreglo_y_en_ndjson(self):
        detalle = self._etiqueta_a()
        ajeno = "3035C9D350033A40004311F1"
        self._post_receive(
            [self._evento_simple(detalle.epc), self._evento_simple(ajeno)],
            HTTP_X_RFID_TOKEN=self.lector_a.token,
        )
        ndjson = "\n".join(json.dumps(self._evento_simple(e)) for e in (detalle.epc, ajeno))
        # Otro lector: con el mismo, la segunda vuelta caería en la deduplicación.
        resp = self.client.post(
            self.RECEIVE_URL, data=ndjson, content_type="application/json",
            HTTP_X_RFID_TOKEN=self.lector_a2.token,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(RfidScan.objects.filter(etiqueta=detalle).count(), 2)
        self.assertEqual(RfidScan.objects.filter(epc=ajeno, etiqueta__isnull=True).count(), 2)

    def test_receive_ignora_eventos_sin_epc_hex(self):
        """Un heartbeat o evento de gestión no se guarda como lectura."""
        self._post_receive(
            {"type": "heartbeat", "data": {"tagSummary": "sin lecturas", "hostName": "FX9600-TONELES"}},
            HTTP_X_RFID_TOKEN=self.lector_a.token,
        )
        self.assertFalse(RfidScan.objects.exists())

    def test_lector_sin_sucursal_no_valida(self):
        with self.assertRaises(DjangoValidationError):
            LectorRFID(empresa=self.empresa_a, nombre="sin suc").full_clean()

    def test_lector_con_sucursal_de_otra_empresa_no_valida(self):
        lector = LectorRFID(empresa=self.empresa_a, sucursal=self.sucursal_b, nombre="mal")
        with self.assertRaises(DjangoValidationError):
            lector.full_clean()

    def test_heartbeat_sin_tags_marca_conexion(self):
        resp = self.client.post(
            f"/api/receive-scan/?token={self.lector_a.token}", data="{}", content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        lector = self._api(self.superuser).get(self.STATS_URL).json()["lectores"]
        fila = next(x for x in lector if x["id"] == self.lector_a.pk)
        self.assertEqual(fila["estado"], "CONECTADO_SIN_TAGS")

    # ── Superusuario en su empresa activa (EC-884) ────────────────────

    def _sembrar_huerfanas(self, n):
        """Tags ajenos de ``/api/receive-scan/`` sin token: sin empresa ni lector."""
        RfidScan.objects.bulk_create(
            [RfidScan(empresa=None, lector=None, epc=f"0000{i:08d}") for i in range(n)]
        )

    def _superuser_sin_empresa(self):
        Usuario.objects.filter(pk=self.superuser.pk).update(empresa=None)
        return Usuario.objects.get(pk=self.superuser.pk)

    def test_scans_superuser_solo_ve_su_empresa_activa(self):
        self._sembrar(self.empresa_a, self.lector_a, 1, "aaaa")
        self._sembrar(self.empresa_a, self.lector_a2, 1, "a2a2")
        self._sembrar(self.empresa_b, self.lector_b, 2, "bbbb")
        self._sembrar_huerfanas(1)

        resp = self._api(self.superuser).get(self.SCANS_URL)

        self.assertEqual(resp.status_code, 200)
        # Toda la empresa activa, sin filtro de sucursal (rama del admin).
        self.assertEqual(
            sorted(s["epc"] for s in resp.json()["scans"]), ["a2a200000000", "aaaa00000000"]
        )

    def test_stats_superuser_solo_cuenta_su_empresa_activa(self):
        self._sembrar(self.empresa_a, self.lector_a, 2, "aaaa")
        self._sembrar(self.empresa_b, self.lector_b, 5, "bbbb")
        self._sembrar_huerfanas(1)

        data = self._api(self.superuser).get(self.STATS_URL).json()

        self.assertEqual(data["total_rfidscan_rows"], 2)
        self.assertTrue(all(s["epc"].startswith("aaaa") for s in data["last_5_scans"]))

    def test_clear_superuser_solo_borra_su_empresa_activa(self):
        self._sembrar(self.empresa_a, self.lector_a, 2, "aaaa")
        self._sembrar(self.empresa_b, self.lector_b, 3, "bbbb")

        resp = self._api(self.superuser).post(self.CLEAR_URL)

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"status": "success", "deleted": 2, "filtros": self.SIN_FILTROS})
        self.assertFalse(RfidScan.objects.filter(empresa=self.empresa_a).exists())
        self.assertEqual(RfidScan.objects.filter(empresa=self.empresa_b).count(), 3)

    def test_clear_superuser_sigue_a_su_empresa_activa_al_cambiarla(self):
        """Tras ``cambiar-empresa`` (EC-843) a B, el purge borra sólo las de B."""
        self._sembrar(self.empresa_a, self.lector_a, 2, "aaaa")
        self._sembrar(self.empresa_b, self.lector_b, 3, "bbbb")
        resp = self._api(self.superuser).post(
            "/api/v1/nucleo/cambiar-empresa/", {"empresa": self.empresa_b.pk}, format="json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        # El JWT sólo lleva el id: cada petición vuelve a leer al usuario de la BD.
        user = Usuario.objects.get(pk=self.superuser.pk)
        self.assertEqual(user.empresa_id, self.empresa_b.pk)

        resp = self._api(user).post(self.CLEAR_URL)

        self.assertEqual(resp.json(), {"status": "success", "deleted": 3, "filtros": self.SIN_FILTROS})
        self.assertFalse(RfidScan.objects.filter(empresa=self.empresa_b).exists())
        self.assertEqual(RfidScan.objects.filter(empresa=self.empresa_a).count(), 2)

    def test_superuser_sin_empresa_no_ve_ni_borra_nada(self):
        self._sembrar(self.empresa_a, self.lector_a, 2, "aaaa")
        self._sembrar(self.empresa_b, self.lector_b, 3, "bbbb")
        self._sembrar_huerfanas(1)
        api = self._api(self._superuser_sin_empresa())

        self.assertEqual(api.get(self.SCANS_URL).json()["scans"], [])
        self.assertEqual(api.get(self.STATS_URL).json()["total_rfidscan_rows"], 0)
        resp = api.post(self.CLEAR_URL)

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"status": "success", "deleted": 0, "filtros": self.SIN_FILTROS})
        self.assertEqual(RfidScan.objects.count(), 6)

    def _assert_clear_no_borra_huerfanas(self, user):
        """Las huérfanas no las purga nadie por la API (sólo el Django admin)."""
        self._sembrar(self.empresa_a, self.lector_a, 1, "aaaa")
        self._sembrar_huerfanas(2)

        resp = self._api(user).post(self.CLEAR_URL)

        self.assertEqual(resp.json()["deleted"], 1)
        self.assertEqual(RfidScan.objects.filter(empresa__isnull=True).count(), 2)

    def test_clear_superuser_no_borra_lecturas_sin_empresa(self):
        self._assert_clear_no_borra_huerfanas(self.superuser)

    def test_clear_admin_no_borra_lecturas_sin_empresa(self):
        self._assert_clear_no_borra_huerfanas(self.admin_a)

    def test_scans_no_admin_no_ve_huerfanas_por_la_rama_sin_lector(self):
        """La rama ``lector NULL + etiqueta__impresion__sucursal`` de ``visibles_para``
        sólo trae lecturas de la empresa activa: una huérfana ligada a una etiqueta
        de la sucursal del usuario no se cuela."""
        detalles = {}
        for sucursal, epc in ((self.sucursal_a, "A1A1A1A1A1A1A1A1A1A10001"), (self.sucursal_a2, "A2A2A2A2A2A2A2A2A2A20001")):
            impresion = EtiquetaRFIDImpresion.objects.create(
                empresa=self.empresa_a, sucursal=sucursal, cantidad=1
            )
            detalles[sucursal.pk] = EtiquetaRFIDDetalle.objects.create(
                impresion=impresion, epc=epc, barcode_value="X"
            )
        self._sembrar(self.empresa_a, self.lector_a, 1, "aaaa")
        RfidScan.objects.bulk_create([
            # Sin lector, etiqueta de su sucursal: visible.
            RfidScan(empresa=self.empresa_a, etiqueta=detalles[self.sucursal_a.pk], epc="A1A1A1A1A1A1A1A1A1A10001"),
            # Sin lector, etiqueta de otra sucursal de su empresa: no visible.
            RfidScan(empresa=self.empresa_a, etiqueta=detalles[self.sucursal_a2.pk], epc="A2A2A2A2A2A2A2A2A2A20001"),
            # Huérfana ligada a una etiqueta de su sucursal: no visible.
            RfidScan(empresa=None, etiqueta=detalles[self.sucursal_a.pk], epc="a1a1a1a1a1a1a1a1a1a10001"),
        ])
        self._sembrar_huerfanas(2)

        resp = self._api(self.usuario_a).get(self.SCANS_URL)

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            sorted(s["epc"] for s in resp.json()["scans"]),
            ["A1A1A1A1A1A1A1A1A1A10001", "aaaa00000000"],
        )

    def test_clear_es_un_solo_delete(self):
        """Un ``DELETE`` de lecturas y uno de sus ``RfidLecturaUltima`` en cascada
        (#1460), sin importar cuántas filas; ``deleted`` cuenta solo lecturas."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from django.utils import timezone

        self._sembrar(self.empresa_a, self.lector_a, 3, "aaaa")
        self._sembrar(self.empresa_b, self.lector_b, 2, "bbbb")
        RfidLecturaUltima.objects.bulk_create([
            RfidLecturaUltima(empresa=self.empresa_a, lector=self.lector_a, epc=s.epc, scan=s, visto=timezone.now())
            for s in RfidScan.objects.filter(empresa=self.empresa_a)
        ])
        api = self._api(self.superuser)

        with CaptureQueriesContext(connection) as ctx:
            resp = api.post(self.CLEAR_URL)

        self.assertEqual(resp.json()["deleted"], 3)
        deletes = [q["sql"] for q in ctx.captured_queries if q["sql"].lstrip().upper().startswith("DELETE")]
        self.assertEqual(len(deletes), 2, deletes)
        self.assertIn('"rfid_lecturas_ultimas"', deletes[0])
        self.assertIn('"rfid_scans"', deletes[1])
        self.assertFalse(RfidLecturaUltima.objects.exists())

    def test_clear_solo_borra_la_empresa_propia(self):
        self._sembrar(self.empresa_a, self.lector_a, 2, "aaaa")
        self._sembrar(self.empresa_b, self.lector_b, 3, "bbbb")

        resp = self._api(self.admin_a).post(self.CLEAR_URL)

        self.assertEqual(resp.status_code, 200)
        self.assertFalse(RfidScan.objects.filter(empresa=self.empresa_a).exists())
        self.assertEqual(RfidScan.objects.filter(empresa=self.empresa_b).count(), 3)

    def test_stats_solo_cuenta_la_empresa_propia(self):
        self._sembrar(self.empresa_a, self.lector_a, 2, "aaaa")
        self._sembrar(self.empresa_b, self.lector_b, 5, "bbbb")

        data = self._api(self.admin_a).get(self.STATS_URL).json()

        self.assertEqual(data["total_rfidscan_rows"], 2)
        self.assertTrue(all(s["epc"].startswith("aaaa") for s in data["last_5_scans"]))

    def test_stats_exige_admin(self):
        self.assertEqual(self._api(self.usuario_a).get(self.STATS_URL).status_code, 403)


class PickingGeneraTransferenciaTests(TestCase):
    """El picking genera el traspaso (folio TR) origen → destino y mueve el stock."""

    @classmethod
    def setUpTestData(cls):
        from decimal import Decimal

        from inventarios.models import Almacen, Existencia, MovimientoInventario
        from nucleo.models import Moneda, SerieFolio
        from terceros.models import Cliente
        from ventas.models import Pedido, PedidoDetalle, PedidoDetalleTalla
        from catalogo.models import Talla

        cls.Decimal = Decimal
        cls.Existencia = Existencia
        cls.MovimientoInventario = MovimientoInventario
        cls.empresa = Empresa.objects.create(codigo="tr-pick", razon_social="TR SA")
        cls.sucursal = Sucursal.objects.create(
            empresa=cls.empresa, codigo="MTZ", nombre="Matriz"
        )
        cls.usuario = Usuario.objects.create(
            username="tr@example.com",
            email="tr@example.com",
            empresa=cls.empresa,
            sucursal_default=cls.sucursal,
            is_admin_empresa=True,
        )
        for tipo, prefijo in (("Picking", "PK"), ("Transferencia", "TR")):
            SerieFolio.objects.create(
                empresa=cls.empresa,
                sucursal=cls.sucursal,
                tipo_documento=tipo,
                serie="A",
                prefijo=prefijo,
            )
        cls.origen = Almacen.objects.create(
            empresa=cls.empresa,
            sucursal=cls.sucursal,
            codigo="PT",
            nombre="Terminado",
            permite_salida=True,
            permite_entrada=True,
        )
        cls.destino = Almacen.objects.create(
            empresa=cls.empresa,
            sucursal=cls.sucursal,
            codigo="APA",
            nombre="Apartados",
            permite_entrada=True,
            permite_salida=True,
        )
        cls.producto = Producto.objects.create(
            tipo=_tipo_producto(),
            empresa=cls.empresa, nombre="Playera", codigo="PL01"
        )
        Existencia.objects.create(
            producto=cls.producto,
            almacen=cls.origen,
            stock=10,
            cantidad=Decimal("10"),
        )
        moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente")
        cls.pedido = Pedido.objects.create(
            empresa=cls.empresa,
            sucursal=cls.sucursal,
            cliente=cliente,
            moneda=moneda,
            folio="P-1",
            # AUTORIZADA: el listado del onboarding solo trae ``estatus`` 3/4.
            estatus=3,
            # Hotfix go-live (2C): el alta no surte más de lo programado; se programan sus 4 piezas.
            programacion_conf={"programaciones": [{"destino": "APARTADO", "cantidad": 4}]},
            persona_pagos="Pagos",
            correo_facturas="tr@example.com",
            telefono_pagos="8100000000",
            forma_pago="03",
            metodo_pago="PUE",
            uso_cfdi="G03",
        )
        detalle = PedidoDetalle.objects.create(pedido=cls.pedido, producto=cls.producto)
        cls.talla_row = PedidoDetalleTalla.objects.create(
            pedido_detalle=detalle, talla=Talla.objects.create(nombre="M"), cantidad=4
        )

    def _data(self, cantidad):
        return {
            "pedido": self.pedido,
            "almacen": self.origen,
            "almacen_destino": self.destino,
            "operador": self.usuario,
            "picking_detalle": [
                {"pedido_detalle_talla": self.talla_row.pk, "cantidad_asignada": cantidad}
            ],
        }

    def test_alta_expone_almacen_actual(self):
        """EC-607: el alta (normal y por onboarding) responde dónde quedan las prendas."""
        api = APIClient()
        api.force_authenticate(self.usuario)
        cuerpo = {
            "pedido": self.pedido.pk,
            "operador": self.usuario.pk,
            "almacen": self.origen.pk,
            "almacen_destino": self.destino.pk,
            "picking_detalle": [{"pedido_detalle_talla": self.talla_row.pk, "cantidad_asignada": "1"}],
        }
        for url in ("/api/v1/wms/pickings/", "/api/v1/wms/pickings/onboarding/"):
            resp = api.post(url, cuerpo, format="json")
            self.assertEqual(resp.status_code, 201, resp.content)
            self.assertIsNotNone(resp.json()["transferencia"])
            self.assertEqual(
                (resp.json()["almacen_actual"], resp.json()["almacen_actual_nombre"]),
                (self.destino.pk, "Apartados"),
            )

    def test_onboarding_solo_pedidos_programados_con_almacen_sugerido(self):
        from ventas.models import Pedido

        api = APIClient()
        api.force_authenticate(self.usuario)
        sin_programar = Pedido.objects.get(pk=self.pedido.pk)
        sin_programar.pk, sin_programar.folio, sin_programar.programacion_conf = None, "P-2", None
        sin_programar.save()
        data = api.get("/api/v1/wms/pickings/onboarding/").json()
        self.assertEqual([p["id"] for p in data["pedidos"]], [self.pedido.pk])
        data = api.get(f"/api/v1/wms/pickings/onboarding/?pedido={self.pedido.pk}").json()
        (prog,) = data["pedido"]["programaciones"]
        self.assertEqual((prog["destino"], prog["almacen_sugerido"]["id"]), ("APARTADO", self.destino.pk))
        cuerpo = {
            "pedido": sin_programar.pk, "operador": self.usuario.pk, "almacen": self.origen.pk,
            "almacen_destino": self.destino.pk,
            "picking_detalle": [{"pedido_detalle_talla": self.talla_row.pk, "cantidad_asignada": "1"}],
        }
        resp = api.post("/api/v1/wms/pickings/onboarding/", cuerpo, format="json")
        self.assertEqual(resp.status_code, 400, resp.content)

    def test_alta_responde_el_detalle_precargado(self):
        """EC-882: el alta de picking y de packing responde lo mismo que su retrieve, y
        la respuesta del packing no suma consultas por renglón (antes cada FK de cada
        renglón era una consulta)."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from catalogo.models import Talla
        from inventarios.models import Almacen
        from nucleo.models import SerieFolio
        from ventas.models import PedidoDetalleTalla

        SerieFolio.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, tipo_documento="Packing", serie="A", prefijo="PAK"
        )
        # Solo se empaca lo que está en EMBARQUE: el picking va directo ahí.
        embarque = Almacen.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, codigo="EMB", nombre="EMBARQUE",
            permite_entrada=True, permite_salida=True,
        )
        talla_l = PedidoDetalleTalla.objects.create(
            pedido_detalle=self.talla_row.pedido_detalle, talla=Talla.objects.create(nombre="L"), cantidad=4
        )
        api = APIClient()
        api.force_authenticate(self.usuario)
        consultas_packing = []
        for tallas in ([self.talla_row], [self.talla_row, talla_l]):
            resp = api.post(
                "/api/v1/wms/pickings/",
                {
                    "pedido": self.pedido.pk, "operador": self.usuario.pk, "almacen": self.origen.pk,
                    "almacen_destino": embarque.pk,
                    "picking_detalle": [{"pedido_detalle_talla": t.pk, "cantidad_asignada": "1"} for t in tallas],
                },
                format="json",
            )
            self.assertEqual(resp.status_code, 201, resp.content)
            picking = resp.json()
            self.assertEqual(picking.pop("ordenes_trabajo_generadas"), [])
            self.assertEqual(picking, api.get(f"/api/v1/wms/pickings/{picking['id']}/").json())

            with CaptureQueriesContext(connection) as ctx:
                resp = api.post(
                    "/api/v1/wms/packings/",
                    {
                        "picking": picking["id"],
                        "packing_detalle": [
                            {"picking_detalle": linea["id"], "cantidad_empacada": "1"}
                            for linea in picking["picking_detalle"]
                        ],
                    },
                    format="json",
                )
            self.assertEqual(resp.status_code, 201, resp.content)
            consultas_packing.append(len(ctx.captured_queries))
            packing = resp.json()
            self.assertEqual(packing, api.get(f"/api/v1/wms/packings/{packing['id']}/").json())
        self.assertEqual(consultas_packing[1], consultas_packing[0])

    def _retener_en_bd(self):
        from ventas.models import Pedido

        Pedido.objects.filter(pk=self.pedido.pk).update(
            retenido=True, motivo_retencion="Crédito", retenido_por=self.usuario,
        )
        return Pedido.objects.get(pk=self.pedido.pk)

    def test_alta_rechaza_pedido_retenido(self):
        """EC-953: el alta de picking (normal y por onboarding) rechaza un pedido retenido."""
        from ventas.services.retencion_service import mensaje_retenido

        retenido = self._retener_en_bd()
        api = APIClient()
        api.force_authenticate(self.usuario)
        cuerpo = {
            "pedido": self.pedido.pk, "operador": self.usuario.pk, "almacen": self.origen.pk,
            "almacen_destino": self.destino.pk,
            "picking_detalle": [{"pedido_detalle_talla": self.talla_row.pk, "cantidad_asignada": "1"}],
        }
        for url in ("/api/v1/wms/pickings/", "/api/v1/wms/pickings/onboarding/"):
            resp = api.post(url, cuerpo, format="json")
            self.assertEqual(resp.status_code, 400, resp.content)
            self.assertEqual(resp.json(), {"pedido": mensaje_retenido(retenido)})
        from wms.models import Picking
        self.assertFalse(Picking.objects.filter(pedido=self.pedido).exists())

    def test_retencion_se_revisa_con_la_fila_del_pedido_bloqueada(self):
        """EC-953: como packing y despacho, la retención se lee de la fila bloqueada, no
        del pedido ya cargado: un ``retener/`` entre la lectura y el alta (aquí, el
        pedido en memoria sigue libre y la BD ya lo tiene retenido) no deja pasar el picking."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from rest_framework.exceptions import ValidationError

        from wms.services.picking_service import PickingService

        self._retener_en_bd()
        self.assertFalse(self.pedido.retenido)  # copia en memoria, leída antes del ``retener/``
        with CaptureQueriesContext(connection) as ctx:
            with self.assertRaises(ValidationError) as err:
                PickingService.handle_store(self._data(self.Decimal("1")), self.usuario)

        self.assertIn("retenido", str(err.exception.detail["pedido"]))
        self.assertTrue(any(
            "FOR UPDATE" in q["sql"].upper() and 'FROM "pedidos"' in q["sql"] for q in ctx.captured_queries
        ))
        from wms.models import Picking
        self.assertFalse(Picking.objects.filter(pedido=self.pedido).exists())

    def test_cancelacion_se_revisa_con_la_fila_del_pedido_bloqueada(self):
        """EC-953: un ``cancelar/`` entre la lectura del pedido y el alta tampoco se cuela:
        el pedido en memoria sigue autorizado, la fila bloqueada ya está cancelada."""
        from rest_framework.exceptions import ValidationError

        from ventas.models import Pedido
        from wms.models import Picking
        from wms.services.picking_service import PickingService

        Pedido.objects.filter(pk=self.pedido.pk).update(estatus=Pedido.ESTATUS_CANCELADO, activo=False)
        self.assertEqual(self.pedido.estatus, 3)
        with self.assertRaises(ValidationError) as err:
            PickingService.handle_store(self._data(self.Decimal("1")), self.usuario)
        self.assertEqual(err.exception.detail, {"pedido": "El pedido está CANCELADO; no se puede surtir."})

        Pedido.objects.filter(pk=self.pedido.pk).update(estatus=3, activo=False)
        with self.assertRaises(ValidationError) as err:
            PickingService.handle_store(self._data(self.Decimal("1")), self.usuario)
        self.assertEqual(
            err.exception.detail, {"pedido": "El pedido no está autorizado ni en proceso; no se puede surtir."},
        )
        self.assertFalse(Picking.objects.filter(pedido=self.pedido).exists())

    def test_pedido_que_ya_no_existe_responde_400(self):
        """EC-953: si el pedido desaparece antes del candado, 400 de pedido no encontrado
        (antes pasaba la revisión con ``None`` y reventaba con ``IntegrityError``)."""
        from unittest import mock

        from rest_framework.exceptions import ValidationError

        from ventas.models import Pedido
        from wms.services.picking_service import PickingService

        vacio = Pedido.objects.none()
        with mock.patch.object(Pedido.objects, "select_for_update", return_value=vacio):
            with self.assertRaises(ValidationError) as err:
                PickingService.handle_store(self._data(self.Decimal("1")), self.usuario)
        self.assertEqual(err.exception.detail, {"pedido": "Pedido no encontrado o sin acceso."})

    def test_picking_crea_transferencia_con_folio_tr_y_mueve_stock(self):
        from wms.services.picking_service import PickingService

        picking, _ = PickingService.handle_store(self._data(self.Decimal("3")), self.usuario)

        self.assertIsNotNone(picking.transferencia_id)
        self.assertEqual(picking.transferencia.picking_id, picking.pk)  # EC-916
        self.assertTrue(picking.transferencia.folio.startswith("TR"))
        self.assertEqual(picking.transferencia.almacen_origen, self.origen)
        self.assertEqual(picking.transferencia.almacen_destino, self.destino)
        self.assertEqual(
            self.Existencia.objects.get(almacen=self.origen).cantidad, self.Decimal("7")
        )
        self.assertEqual(
            self.Existencia.objects.get(almacen=self.destino).cantidad, self.Decimal("3")
        )
        self.assertTrue(
            self.MovimientoInventario.objects.filter(
                transferencia=picking.transferencia
            ).exists()
        )

class OnboardingAlmacenSugeridoTests(TestCase):
    """EC-645: ``almacen_sugerido`` en ambas respuestas del GET onboarding y
    sugerencias de origen/destino solo entre almacenes que el POST aceptaría."""

    URL = "/api/v1/wms/pickings/onboarding/"

    @classmethod
    def setUpTestData(cls):
        from inventarios.models import Almacen
        from nucleo.models import Moneda
        from terceros.models import Cliente

        cls.empresa = Empresa.objects.create(codigo="ec645", razon_social="EC645 SA")
        cls.matriz = Sucursal.objects.create(empresa=cls.empresa, codigo="MTZ", nombre="Matriz")
        cls.norte = Sucursal.objects.create(empresa=cls.empresa, codigo="NTE", nombre="Norte")
        # Admin de empresa: el listado le trae pedidos de las dos sucursales.
        cls.usuario = Usuario.objects.create(
            username="ec645@example.com", email="ec645@example.com", empresa=cls.empresa,
            sucursal_default=cls.matriz, is_admin_empresa=True,
        )

        def almacen(sucursal, codigo, nombre, empresa=None, **flags):
            return Almacen.objects.create(
                empresa=empresa or cls.empresa, sucursal=sucursal, codigo=codigo, nombre=nombre, **flags
            )

        # Matriz. El orden de alta fija los pk: lo inválido va primero, que es lo
        # que una regla de "menor pk" sin filtro elegiría.
        cls.origen_inactivo = almacen(cls.matriz, "PT-OFF", "PT viejo", estatus="INACTIVO", permite_salida=True)
        cls.sin_salida = almacen(cls.matriz, "PT-NS", "Sin salida")
        cls.apartados_inactivo = almacen(cls.matriz, "APA-OFF", "APARTADOS", estatus="INACTIVO", permite_entrada=True)
        cls.apartados = almacen(cls.matriz, "APA", "Apartados", permite_entrada=True)
        cls.apartados_dup = almacen(cls.matriz, "APA2", "APARTADOS", permite_entrada=True)
        cls.origen = almacen(cls.matriz, "PT", "Terminado", permite_salida=True)
        cls.embarque = almacen(cls.matriz, "EMB", "Embarque", permite_entrada=True)
        almacen(cls.matriz, "BOR", "BORDADOS", estatus="INACTIVO", permite_entrada=True)
        # Norte: sin APARTADOS propio; un BORDADOS sin entrada y otro válido.
        almacen(cls.norte, "BOR-NE", "Bordados")
        cls.bordados_norte = almacen(cls.norte, "BOR-OK", "BORDADOS", permite_entrada=True)
        # Otra empresa con un APARTADOS válido colgado de la sucursal Norte: no
        # debe sugerirse nunca (el candidato se acota a la empresa del pedido).
        otra = Empresa.objects.create(codigo="ec645-b", razon_social="Otra SA")
        almacen(cls.norte, "APA-X", "APARTADOS", empresa=otra, permite_entrada=True)

        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente")
        cls.pedido_matriz = cls._pedido(cls.matriz, "M-1", ["APARTADO", "BORDADO", "EMBARQUE"])
        cls.pedido_norte = cls._pedido(cls.norte, "N-1", ["APARTADO", "BORDADO"])

    @classmethod
    def _pedido(cls, sucursal, folio, destinos, pendiente=True):
        from catalogo.models import Producto, Talla
        from ventas.models import Pedido, PedidoDetalle, PedidoDetalleTalla

        pedido = Pedido.objects.create(
            empresa=cls.empresa, sucursal=sucursal, cliente=cls.cliente, moneda=cls.moneda, folio=folio,
            estatus=3, programacion_conf={"programaciones": [{"destino": d, "cantidad": 1} for d in destinos]},
            persona_pagos="Pagos", correo_facturas="ec645@example.com", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        if pendiente:
            # El listado solo ofrece pedidos con algo surtible (#823).
            detalle = PedidoDetalle.objects.create(
                pedido=pedido, producto=Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre=f"Prod {folio}"),
            )
            PedidoDetalleTalla.objects.create(
                pedido_detalle=detalle, talla=Talla.objects.create(nombre=f"T-{folio}"), cantidad=1,
            )
        return pedido

    def setUp(self):
        self.api = APIClient()
        self.api.force_authenticate(self.usuario)

    def _get(self, **params):
        resp = self.api.get(self.URL, params)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    @staticmethod
    def _sugeridos(programaciones):
        return [(p["destino"], (p["almacen_sugerido"] or {}).get("id")) for p in programaciones]

    def test_listado_trae_almacen_sugerido_por_sucursal(self):
        pedidos = {p["id"]: p for p in self._get()["pedidos"]}
        # Matriz: APARTADOS activo de menor pk (no el INACTIVO, no el duplicado);
        # BORDADOS inactivo -> null; EMBARQUE a su almacén propio, ya no a APARTADOS.
        self.assertEqual(
            self._sugeridos(pedidos[self.pedido_matriz.pk]["programaciones"]),
            [("APARTADO", self.apartados.pk), ("BORDADO", None), ("EMBARQUE", self.embarque.pk)],
        )
        # Norte: sin APARTADOS propio (el de otra empresa no cuenta) -> null; el
        # BORDADOS sin ``permite_entrada`` se salta aunque tenga menor pk.
        self.assertEqual(
            self._sugeridos(pedidos[self.pedido_norte.pk]["programaciones"]),
            [("APARTADO", None), ("BORDADO", self.bordados_norte.pk)],
        )
        self.assertEqual(
            pedidos[self.pedido_matriz.pk]["programaciones"][0]["almacen_sugerido"],
            {"id": self.apartados.pk, "nombre": "Apartados"},
        )

    def test_listado_y_detalle_coinciden(self):
        listado = {p["id"]: p["programaciones"] for p in self._get()["pedidos"]}
        for pedido in (self.pedido_matriz, self.pedido_norte):
            detalle = self._get(pedido=pedido.pk)["pedido"]["programaciones"]
            self.assertEqual(detalle, listado[pedido.pk])

    def test_listado_no_crece_en_consultas_con_mas_pedidos(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as antes:
            self._get()
        for i in range(4):
            self._pedido(self.matriz if i % 2 else self.norte, f"X-{i}", ["APARTADO", "BORDADO"])
        with CaptureQueriesContext(connection) as despues:
            data = self._get()
        self.assertEqual(len(data["pedidos"]), 6)
        self.assertEqual(len(despues), len(antes))

    def test_detalle_reusa_los_almacenes_del_listado(self):
        import wms.services.picking_service as picking_service

        espia = patch.object(
            picking_service, "almacenes_por_destino", wraps=picking_service.almacenes_por_destino
        )
        with espia as llamada:
            data = self._get(pedido=self.pedido_matriz.pk)
        llamada.assert_not_called()  # su sucursal ya venía resuelta del listado
        self.assertEqual(data["pedido"]["programaciones"][0]["almacen_sugerido"]["id"], self.apartados.pk)

        # Fuera de los 50 del listado: se resuelve aparte, con el mismo resultado.
        for i in range(50):
            self._pedido(self.norte, f"R-{i}", ["APARTADO"])
        with espia as llamada:
            data = self._get(pedido=self.pedido_matriz.pk)
        llamada.assert_called_once()
        self.assertEqual(data["pedido"]["programaciones"][0]["almacen_sugerido"]["id"], self.apartados.pk)
        self.assertEqual(data["almacen_destino"]["id"], self.apartados.pk)

    def test_sugerencias_de_origen_y_destino_filtran_activo_y_flags(self):
        data = self._get(pedido=self.pedido_matriz.pk)
        # Destino: APARTADOS activo con entrada de menor pk (salta el INACTIVO).
        self.assertEqual(data["almacen_destino"]["id"], self.apartados.pk)
        # Origen: activo con ``permite_salida`` (salta el INACTIVO y el sin salida).
        self.assertEqual(data["almacen_origen"]["id"], self.origen.pk)

    def _sucursal_con(self, codigo, *almacenes):
        """Sucursal nueva con sus almacenes ``(codigo, nombre, flags)`` y un pedido programado."""
        from inventarios.models import Almacen

        sucursal = Sucursal.objects.create(empresa=self.empresa, codigo=codigo, nombre=codigo)
        creados = [
            Almacen.objects.create(empresa=self.empresa, sucursal=sucursal, codigo=c, nombre=n, **flags)
            for c, n, flags in almacenes
        ]
        return self._pedido(sucursal, f"{codigo}-1", ["APARTADO"]), creados

    def test_origen_nunca_es_el_destino(self):
        # Solo hay un APARTADOS válido como destino que además permite salida.
        pedido, (apartados,) = self._sucursal_con(
            "SUR", ("APA", "APARTADOS", {"permite_entrada": True, "permite_salida": True})
        )
        data = self._get(pedido=pedido.pk)
        self.assertEqual(data["almacen_destino"]["id"], apartados.pk)
        self.assertIsNone(data["almacen_origen"])

    def test_origen_nunca_es_apartados_aunque_no_sea_destino(self):
        # APARTADOS sin entrada (no es destino) pero con salida y el menor pk.
        pedido, (_, terminado) = self._sucursal_con(
            "OTE",
            ("APA", "APARTADOS", {"permite_salida": True}),
            ("PT", "Terminado", {"permite_salida": True}),
        )
        data = self._get(pedido=pedido.pk)
        self.assertIsNone(data["almacen_destino"])
        self.assertEqual(data["almacen_origen"]["id"], terminado.pk)

    def test_origen_nunca_es_embarque_aunque_no_sea_destino(self):
        # EMBARQUE sin entrada (no es destino) pero con salida y el menor pk.
        pedido, (_, terminado) = self._sucursal_con(
            "PON",
            ("EMB", "EMBARQUE", {"permite_salida": True}),
            ("PT", "Terminado", {"permite_salida": True}),
        )
        data = self._get(pedido=pedido.pk)
        self.assertIsNone(data["almacen_destino"])
        self.assertEqual(data["almacen_origen"]["id"], terminado.pk)

    def test_programado_a_embarque_va_a_embarque_y_no_a_apartados(self):
        """Petición de almacén (2026-12-11): embarque tiene almacén propio."""
        from inventarios.models import Almacen

        sucursal = Sucursal.objects.create(empresa=self.empresa, codigo="PTE", nombre="PTE")
        kw = dict(empresa=self.empresa, sucursal=sucursal, permite_entrada=True)
        Almacen.objects.create(codigo="APA", nombre="APARTADOS", **kw)
        embarque = Almacen.objects.create(codigo="EMB", nombre="EMBARQUE", **kw)
        terminado = Almacen.objects.create(codigo="PT", nombre="Terminado", empresa=self.empresa,
                                           sucursal=sucursal, permite_salida=True)
        data = self._get(pedido=self._pedido(sucursal, "PTE-1", ["EMBARQUE"]).pk)
        self.assertEqual(self._sugeridos(data["pedido"]["programaciones"]), [("EMBARQUE", embarque.pk)])
        self.assertEqual(data["almacen_destino"]["id"], embarque.pk)
        self.assertEqual(data["almacen_origen"]["id"], terminado.pk)

    def test_origen_por_query_param_conserva_la_regla_del_destino(self):
        data = self._get(pedido=self.pedido_matriz.pk, almacen_origen=self.origen.pk)
        self.assertEqual(data["almacen_origen"]["id"], self.origen.pk)
        # El destino sale igual que sin query param: APARTADOS activo con entrada.
        self.assertEqual(data["almacen_destino"]["id"], self.apartados.pk)

        data = self._get(pedido=self.pedido_norte.pk, almacen_origen=self.bordados_norte.pk)
        self.assertEqual(data["almacen_origen"]["id"], self.bordados_norte.pk)
        # Su única programación con almacén es el origen pedido, y Norte no
        # tiene APARTADOS válido: sin destino.
        self.assertIsNone(data["almacen_destino"])

    def test_usuario_de_una_sucursal_solo_ve_sus_pedidos_y_sugerencias(self):
        operador = Usuario.objects.create(
            username="norte645@example.com", email="norte645@example.com",
            empresa=self.empresa, sucursal_default=self.norte,
        )
        _conceder_codigos(operador, "C-WMS-PICKING")  # EC-987
        self.api.force_authenticate(operador)
        (pedido,) = self._get()["pedidos"]
        self.assertEqual(pedido["id"], self.pedido_norte.pk)
        self.assertEqual(
            self._sugeridos(pedido["programaciones"]),
            [("APARTADO", None), ("BORDADO", self.bordados_norte.pk)],
        )
        resp = self.api.get(self.URL, {"pedido": self.pedido_matriz.pk})
        self.assertEqual(resp.status_code, 400, resp.content)

    def test_destino_sale_de_las_programaciones_si_apuntan_a_uno_solo(self):
        # #816: Norte programa APARTADO (sin almacén) y BORDADO -> BORDADOS.
        data = self._get(pedido=self.pedido_norte.pk)
        self.assertEqual(data["almacen_destino"]["id"], self.bordados_norte.pk)

    def test_sin_programacion_con_almacen_ni_apartados_no_sugiere_destino(self):
        pedido, _ = self._sucursal_con("PTE", ("PT", "Terminado", {"permite_salida": True}))
        self.assertIsNone(self._get(pedido=pedido.pk)["almacen_destino"])

    def test_ids_invalidos_son_400(self):
        # #817: antes ``?pedido=abc`` daba el listado y los almacenes se sustituían.
        for params, campo in (
            ({"pedido": "abc"}, "pedido"),
            ({"pedido": "0"}, "pedido"),
            ({"pedido": self.pedido_matriz.pk, "almacen_destino": "abc"}, "almacen_destino"),
            ({"pedido": self.pedido_matriz.pk, "almacen_destino": 999999}, "almacen_destino"),
            ({"pedido": self.pedido_matriz.pk, "almacen_origen": 999999}, "almacen_origen"),
            ({"almacen_origen": "abc"}, "almacen_origen"),
        ):
            resp = self.api.get(self.URL, params)
            self.assertEqual(resp.status_code, 400, (params, resp.content))
            self.assertIn(campo, resp.json())

    def test_listado_omite_pedidos_sin_pendiente(self):
        from ventas.models import PedidoDetalle

        sin_tallas = self._pedido(self.matriz, "S-1", ["APARTADO"], pendiente=False)
        solo_muestra = self._pedido(self.matriz, "S-2", ["APARTADO"], pendiente=False)
        PedidoDetalle.objects.create(pedido=solo_muestra, producto_nombre_externo="Muestra")
        ids = {p["id"] for p in self._get()["pedidos"]}
        self.assertNotIn(sin_tallas.pk, ids)
        self.assertNotIn(solo_muestra.pk, ids)
        self.assertIn(self.pedido_matriz.pk, ids)

    def test_alta_rechaza_pedido_no_autorizado_o_inactivo(self):
        # #822: el alta repite las reglas del listado.
        from types import SimpleNamespace

        from rest_framework.exceptions import ValidationError

        from wms.services.picking_pipeline.context import validar_contexto_picking

        for estatus, activo in ((1, True), (2, True), (3, False)):
            pedido = SimpleNamespace(
                empresa_id=self.empresa.pk, estatus=estatus, activo=activo, ESTATUS_CANCELADO=5,
                retenido=False, motivo_retencion="",  # #1359
                programacion_conf={"programaciones": [{"destino": "APARTADO"}]},
            )
            with self.assertRaises(ValidationError) as ctx:
                validar_contexto_picking(pedido, self.origen, self.apartados, None, self.usuario)
            self.assertIn("pedido", ctx.exception.detail)

    def test_listado_avisa_si_se_recorto(self):
        # #818: 2 pedidos; con límite 1 se recorta y lo dice.
        data = self._get(pedidos_limit=1)
        self.assertEqual((len(data["pedidos"]), data["pedidos_truncado"]), (1, True))
        data = self._get()
        self.assertEqual((len(data["pedidos"]), data["pedidos_truncado"]), (2, False))
        self.assertEqual(self.api.get(self.URL, {"pedidos_limit": "x"}).status_code, 400)

    def test_programaciones_null_no_revienta(self):
        from types import SimpleNamespace

        from wms.services.picking_pipeline.catalogs import programaciones_de

        self.assertEqual(programaciones_de(SimpleNamespace(programacion_conf={"programaciones": None}), {}), [])


class PickingTrasladoTests(TestCase):
    """``POST /pickings/{id}/trasladar/``: mover un picking a otro almacén."""

    @classmethod
    def setUpTestData(cls):
        from inventarios.models import Almacen
        from nucleo.models import Moneda
        from terceros.models import Cliente
        from ventas.models import Pedido
        from wms.models import Picking

        cls.empresa = Empresa.objects.create(codigo="trs", razon_social="Traslado SA")
        cls.otra_empresa = Empresa.objects.create(codigo="trs2", razon_social="Otra SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTZ", nombre="Matriz")
        cls.admin = Usuario.objects.create(
            username="trs-admin", email="trs-admin@example.com", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        kw = dict(empresa=cls.empresa, sucursal=cls.sucursal, permite_salida=True, permite_entrada=True)
        cls.bordados = Almacen.objects.create(codigo="BOR", nombre="Bordados", **kw)
        cls.apartados = Almacen.objects.create(codigo="APA", nombre="Apartados", **kw)
        cls.ajeno = Almacen.objects.create(
            codigo="X", nombre="Ajeno", empresa=cls.otra_empresa, permite_salida=True
        )
        moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente")
        pedido = Pedido.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, cliente=cliente, moneda=moneda
        )
        cls.picking = Picking.objects.create(
            folio="PK-1", empresa=cls.empresa, sucursal=cls.sucursal, pedido=pedido,
            operador=cls.admin, almacen=cls.bordados, almacen_destino=cls.apartados,
            usuario=cls.admin,
        )

    def _post(self, almacen, user=None):
        client = APIClient()
        client.force_authenticate(user or self.admin)
        return client.post(
            f"/api/v1/wms/pickings/{self.picking.pk}/trasladar/",
            {"almacen": almacen.pk, "observaciones": "Bordado terminado"},
            format="json",
        )

    def test_traslada_y_limpia_destino_si_coincide(self):
        resp = self._post(self.apartados)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.picking.refresh_from_db()
        self.assertEqual(self.picking.almacen_id, self.apartados.pk)
        self.assertIsNone(self.picking.almacen_destino_id)
        self.assertIn("Bordado terminado", self.picking.observaciones)

    def test_mismo_almacen_rechazado(self):
        self.assertEqual(self._post(self.bordados).status_code, 400)

    def test_almacen_de_otra_empresa_rechazado(self):
        self.assertEqual(self._post(self.ajeno).status_code, 400)

    def test_almacen_sin_empresa_o_sin_sucursal_rechazado(self):
        from inventarios.models import Almacen
        sin_sucursal = Almacen.objects.create(
            codigo="SS", nombre="Sin sucursal", empresa=self.empresa, permite_salida=True
        )
        self.assertEqual(self._post(sin_sucursal).status_code, 400)

    def test_almacen_inactivo_rechazado(self):
        from inventarios.models import Almacen
        Almacen.objects.filter(pk=self.apartados.pk).update(estatus="INACTIVO")
        self.assertEqual(self._post(self.apartados).status_code, 400)

    def test_almacen_ajeno_no_se_distingue_de_uno_inexistente(self):
        """#510: el mensaje no revela que el ID existe en otra empresa."""
        ajeno = self._post(self.ajeno)
        client = APIClient()
        client.force_authenticate(self.admin)
        inexistente = client.post(
            f"/api/v1/wms/pickings/{self.picking.pk}/trasladar/", {"almacen": 999999}, format="json"
        )
        self.assertEqual(ajeno.status_code, 400)
        self.assertEqual(inexistente.status_code, 400)
        self.assertEqual(list(ajeno.json()), list(inexistente.json()))
        self.assertNotIn("empresa", str(ajeno.json()))

    def test_picking_con_lineas_surtidas_se_traslada(self):
        from ventas.models import PedidoDetalle
        from wms.models import PickingDetalle
        PickingDetalle.objects.create(
            picking=self.picking,
            pedido_detalle=PedidoDetalle.objects.create(
                pedido=self.picking.pedido, producto_nombre_externo="Muestra"
            ),
            cantidad_solicitada=2, cantidad_asignada=2, cantidad_surtida=2,
        )
        # Trasladar solo mueve las prendas: lo surtido no lo impide ni cambia.
        self.assertEqual(self._post(self.apartados).status_code, 200)
        self.picking.refresh_from_db()
        self.assertEqual(self.picking.almacen_id, self.apartados.pk)

    def test_picking_cancelado_no_se_traslada(self):
        from wms.models import Picking
        Picking.objects.filter(pk=self.picking.pk).update(estado=Picking.Estado.CANCELADO)
        self.assertEqual(self._post(self.apartados).status_code, 400)

    def test_sin_permiso_c_wms_picking_responde_403(self):  # #695: mueve inventario
        operador = Usuario.objects.create(
            username="trs-op", email="trs-op@example.com", empresa=self.empresa, sucursal_default=self.sucursal
        )
        self.assertEqual(self._post(self.apartados, operador).status_code, 403)
        self.picking.refresh_from_db()
        self.assertEqual(self.picking.almacen_id, self.bordados.pk)

    def test_otra_empresa_recibe_404(self):
        intruso = Usuario.objects.create(
            username="trs-x", email="trs-x@example.com", empresa=self.otra_empresa
        )
        self.assertEqual(self._post(self.apartados, intruso).status_code, 404)

    def test_almacen_actual_sin_transferencia_es_almacen(self):
        """EC-607: con ``almacen_destino`` pero sin TR las prendas siguen en ``almacen``."""
        client = APIClient()
        client.force_authenticate(self.admin)
        resp = client.get(f"/api/v1/wms/pickings/{self.picking.pk}/")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(
            (resp.json()["almacen_actual"], resp.json()["almacen_actual_nombre"]),
            (self.bordados.pk, "Bordados"),
        )

    def test_almacen_actual_no_agrega_consultas_al_listado(self):
        """EC-607: ``GET /pickings/`` resuelve ``almacen_actual`` sin consultas por picking.

        Los pickings van sin TR para aislar los campos nuevos de la TR.
        """
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from wms.models import Picking

        client = APIClient()
        client.force_authenticate(self.admin)

        def listar():
            with CaptureQueriesContext(connection) as consultas:
                resp = client.get("/api/v1/wms/pickings/")
            self.assertEqual(resp.status_code, 200, resp.content)
            datos = resp.json()
            filas = datos.get("results", datos) if isinstance(datos, dict) else datos
            return len(consultas), {f["folio"]: (f["almacen_actual"], f["almacen_actual_nombre"]) for f in filas}

        pocas, actuales = listar()
        self.assertEqual(actuales, {"PK-1": (self.bordados.pk, "Bordados")})
        for n in range(2, 5):
            Picking.objects.create(
                folio=f"PK-{n}", empresa=self.empresa, sucursal=self.sucursal, pedido=self.picking.pedido,
                operador=self.admin, almacen=self.apartados, usuario=self.admin,
            )
        muchas, actuales = listar()
        self.assertEqual(muchas, pocas)
        self.assertEqual(actuales["PK-4"], (self.apartados.pk, "Apartados"))

class _SurtidoPorEmpacarTestCase(TestCase):
    """Picking surtido y en EMBARQUE (creado con ``PickingService``), listo para
    empacar y despachar por la API: solo se empaca lo que está en EMBARQUE."""

    @classmethod
    def setUpTestData(cls):
        from catalogo.models import Talla
        from inventarios.models import Almacen, Existencia
        from nucleo.models import Moneda, SerieFolio
        from terceros.models import Cliente
        from ventas.models import Pedido, PedidoDetalle, PedidoDetalleTalla

        cls.empresa = Empresa.objects.create(codigo="ec574", razon_social="EC574 SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTZ", nombre="Matriz")
        cls.usuario = Usuario.objects.create(
            username="ec574@example.com", email="ec574@example.com", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        for tipo, prefijo in (("Picking", "PK"), ("Transferencia", "TR"), ("Packing", "PA")):
            SerieFolio.objects.create(
                empresa=cls.empresa, sucursal=cls.sucursal, tipo_documento=tipo, serie="A", prefijo=prefijo,
            )
        kw = dict(empresa=cls.empresa, sucursal=cls.sucursal, permite_salida=True, permite_entrada=True)
        cls.origen = Almacen.objects.create(codigo="PT", nombre="Terminado", **kw)
        cls.destino = Almacen.objects.create(codigo="EMB", nombre="Embarque", **kw)
        cls.otro = Almacen.objects.create(codigo="BOR", nombre="Bordados", **kw)
        producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera", codigo="PL574")
        Existencia.objects.create(producto=producto, almacen=cls.origen, stock=20, cantidad=Decimal("20"))
        cls.pedido = Pedido.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal,
            cliente=Cliente.objects.create(empresa=cls.empresa, nombre="Cliente"),
            moneda=Moneda.objects.create(codigo_iso="MXN", nombre="Peso"), folio="P-574", estatus=3,
            persona_pagos="Pagos", correo_facturas="ec574@example.com", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
            # Hotfix go-live (2C): el alta no surte más de lo programado; se programan las 6 piezas con SKU que surte ``setUp``.
            programacion_conf={"programaciones": [{"destino": "EMBARQUE", "cantidad": 6}]},
        )
        detalle = PedidoDetalle.objects.create(pedido=cls.pedido, producto=producto)
        cls.talla_m = PedidoDetalleTalla.objects.create(
            pedido_detalle=detalle, talla=Talla.objects.create(nombre="M"), cantidad=4
        )
        cls.talla_g = PedidoDetalleTalla.objects.create(
            pedido_detalle=detalle, talla=Talla.objects.create(nombre="G"), cantidad=2
        )
        # Una muestra (sin SKU) de 3 piezas: no cuenta en el total del pedido (6).
        cls.detalle_muestra = PedidoDetalle.objects.create(pedido=cls.pedido, producto_nombre_externo="Muestra")
        PedidoDetalleTalla.objects.create(
            pedido_detalle=cls.detalle_muestra, talla=Talla.objects.create(nombre="CH"), cantidad=3
        )

    def setUp(self):
        from wms.services.picking_service import PickingService

        self.api = APIClient()
        self.api.force_authenticate(self.usuario)
        self.picking, _ = PickingService.handle_store(
            {
                "pedido": self.pedido, "almacen": self.origen, "almacen_destino": self.destino,
                "operador": self.usuario,
                "picking_detalle": [
                    {"pedido_detalle_talla": self.talla_m.pk, "cantidad_asignada": Decimal("4")},
                    {"pedido_detalle_talla": self.talla_g.pk, "cantidad_asignada": Decimal("2")},
                ],
            },
            self.usuario,
        )
        lineas = {d.pedido_detalle_talla_id: d for d in self.picking.picking_detalle.all()}
        self.linea_m, self.linea_g = lineas[self.talla_m.pk], lineas[self.talla_g.pk]

    # --- helpers -----------------------------------------------------------
    def _empacar(self, *filas):
        return self.api.post(
            "/api/v1/wms/packings/",
            {
                "picking": self.picking.pk,
                "packing_detalle": [
                    {"picking_detalle": linea.pk, "cantidad_empacada": str(cantidad)} for linea, cantidad in filas
                ],
            },
            format="json",
        )

    def _empacar_ok(self, *filas):
        resp = self._empacar(*filas)
        self.assertEqual(resp.status_code, 201, resp.content)
        return resp.json()

    def _despachar(self, packing):
        lineas = [{"packing_detalle": d["id"]} for d in packing["packing_detalle"]]
        # ``tipo_envio`` es obligatorio (paquetería pide paquetería y guía).
        return self.api.post(
            "/api/v1/wms/despachos/",
            {"packing": packing["id"], "despacho_detalle": lineas,
             "tipo_envio": "PAQUETERIA", "paqueteria": "ESTAFETA", "guia": "G-574"},
            format="json",
        )

    def _mensaje(self, resp, campo):
        cuerpo = resp.json()[campo]
        return cuerpo if isinstance(cuerpo, str) else cuerpo[0]


class PackingDespachoEC574Tests(_SurtidoPorEmpacarTestCase):
    """Crear el picking ya surte lo asignado; empacar solo registra lo empacado
    con lo surtido como tope. Lo empacado siempre se despacha; sin embarque
    parcial el onboarding solo avisa lo que falta por empacar (WM-02).

    Todo por la API sobre un picking creado con ``PickingService``: ninguna
    prueba fija ``cantidad_surtida`` a mano.
    """

    # Patrones con los que el front trata un 400 como "dato desactualizado"
    # (useCreatePacking.ts / useCreateShipping.ts): los rechazos nuevos no
    # deben calzar con ellos.
    STALE_PACKING_RE = re.compile(r"ya no tiene cantidad pendiente|excede lo pendiente", re.I)
    STALE_DESPACHO_RE = re.compile(r"ya fue despachad", re.I)

    # --- WM-01 -------------------------------------------------------------
    def test_picking_nuevo_nace_surtido(self):
        from wms.models import PickingDetalle

        for linea, asignada in ((self.linea_m, 4), (self.linea_g, 2)):
            self.assertEqual(linea.cantidad_surtida, Decimal(asignada))
            self.assertEqual(linea.estado, PickingDetalle.EstadoLinea.SURTIDA)
            self.assertIsNotNone(linea.fecha_surtido)

    def test_empacar_no_cambia_el_surtido(self):
        from auditoria.models import AuditoriaEvento
        from wms.models import Picking, PickingDetalle

        estado = self.picking.estado
        self._empacar_ok((self.linea_m, 3))
        self._empacar_ok((self.linea_m, 1), (self.linea_g, 2))

        self.picking.refresh_from_db()
        for linea, surtida in ((self.linea_m, 4), (self.linea_g, 2)):
            linea.refresh_from_db()
            self.assertEqual(linea.cantidad_surtida, Decimal(surtida))
            self.assertEqual(linea.estado, PickingDetalle.EstadoLinea.SURTIDA)
        self.assertEqual(self.picking.estado, estado)
        self.assertFalse(AuditoriaEvento.objects.filter(accion="SURTIDO_POR_PACKING").exists())

    def test_empacar_mas_de_lo_surtido_es_400(self):
        resp = self._empacar((self.linea_m, 5))
        self.assertEqual(resp.status_code, 400)
        self.assertIn("excede lo pendiente", self._mensaje(resp, "packing_detalle"))
        self._empacar_ok((self.linea_m, 4))
        resp = self._empacar((self.linea_m, 1))
        self.assertEqual(resp.status_code, 400)
        self.assertIn("ya no tiene cantidad pendiente", self._mensaje(resp, "packing_detalle"))
        self.linea_m.refresh_from_db()
        self.assertEqual(self.linea_m.cantidad_surtida, Decimal("4"))

    def test_trasladar_genera_transferencia_y_mueve_las_prendas(self):
        from inventarios.models import Existencia

        def cantidad(almacen):
            return sum(e.cantidad for e in Existencia.objects.filter(almacen=almacen))

        tr_alta = self.picking.transferencia_id
        trs = [tr_alta]
        for almacen in (self.otro, self.destino):  # ida y vuelta: cada traslado deja su TR
            resp = self.api.post(
                f"/api/v1/wms/pickings/{self.picking.pk}/trasladar/", {"almacen": almacen.pk}, format="json"
            )
            self.assertEqual(resp.status_code, 200, resp.content)
            self.picking.refresh_from_db()
            self.assertEqual((self.picking.almacen_id, self.picking.almacen_destino_id), (almacen.pk, None))
            self.assertNotEqual(self.picking.transferencia_id, tr_alta)
            self.assertEqual(self.picking.transferencia.almacen_destino_id, almacen.pk)
            tr_alta = self.picking.transferencia_id
            trs.append(tr_alta)

        # EC-916: ``Picking.transferencia`` solo guarda la última; cada TR (alta y
        # traslados) conserva su picking en ``Transferencia.picking``.
        self.assertEqual(sorted(self.picking.transferencias.values_list("pk", flat=True)), sorted(trs))
        self.assertEqual((cantidad(self.origen), cantidad(self.otro), cantidad(self.destino)), (14, 0, 6))
        resp = self.api.post(
            f"/api/v1/wms/pickings/{self.picking.pk}/trasladar/", {"almacen": self.destino.pk}, format="json"
        )
        self.assertEqual(resp.status_code, 400, resp.content)  # ya está ahí

    def test_almacen_actual_en_las_respuestas_del_picking(self):
        """EC-607: con TR y destino las prendas están en el destino; tras trasladar, en el nuevo."""
        from wms.services.picking_pipeline.pendientes import listar_folios_picking

        def actual(fila):
            return fila["almacen_actual"], fila["almacen_actual_nombre"]

        self.assertIsNotNone(self.picking.transferencia_id)
        esperado = (self.destino.pk, "Embarque")
        detalle = self.api.get(f"/api/v1/wms/pickings/{self.picking.pk}/").json()
        self.assertEqual((detalle["almacen"], actual(detalle)), (self.origen.pk, esperado))
        listado = self.api.get("/api/v1/wms/pickings/").json()
        filas = listado.get("results", listado) if isinstance(listado, dict) else listado
        self.assertEqual([actual(f) for f in filas if f["id"] == self.picking.pk], [esperado])
        self.assertEqual([actual(f) for f in listar_folios_picking(self.pedido)], [esperado])

        resp = self.api.post(
            f"/api/v1/wms/pickings/{self.picking.pk}/trasladar/", {"almacen": self.otro.pk}, format="json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(actual(resp.json()), (self.otro.pk, "Bordados"))
        self.assertEqual([actual(f) for f in listar_folios_picking(self.pedido)], [(self.otro.pk, "Bordados")])

    def test_la_tr_del_traslado_es_de_la_sucursal_del_picking(self):
        # #693: no la del usuario, aunque su sucursal por defecto sea otra.
        Usuario.objects.filter(pk=self.usuario.pk).update(
            sucursal_default=Sucursal.objects.create(empresa=self.empresa, codigo="NTE", nombre="Norte")
        )
        self.api.force_authenticate(Usuario.objects.get(pk=self.usuario.pk))

        resp = self.api.post(
            f"/api/v1/wms/pickings/{self.picking.pk}/trasladar/", {"almacen": self.otro.pk}, format="json"
        )

        self.assertEqual(resp.status_code, 200, resp.content)
        self.picking.refresh_from_db()
        self.assertEqual(self.picking.transferencia.sucursal_id, self.sucursal.pk)

    def test_tr_no_completada_no_cuenta_como_movida(self):  # #701
        from wms.models import Picking, Transferencia

        self.assertEqual(self.picking.almacen_actual, self.destino)
        Transferencia.objects.filter(pk=self.picking.transferencia_id).update(
            status=Transferencia.TransferenciaStatus.CANCELADA
        )
        self.assertEqual(Picking.objects.get(pk=self.picking.pk).almacen_actual, self.origen)

    def test_solo_se_empaca_lo_que_esta_en_embarque(self):
        """Petición de almacén (2026-12-11): lo que está en APARTADOS se traslada a
        EMBARQUE antes de empacarlo; ni el alta ni el onboarding lo aceptan antes."""
        from inventarios.models import Almacen

        apartados = Almacen.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, codigo="APA", nombre="APARTADOS",
            permite_entrada=True, permite_salida=True,
        )
        trasladar = f"/api/v1/wms/pickings/{self.picking.pk}/trasladar/"
        resp = self.api.post(trasladar, {"almacen": apartados.pk}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)

        resp = self._empacar((self.linea_m, 1))
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"picking": (
            f"El picking {self.picking.folio} está en APARTADOS; trasládalo a EMBARQUE para empacarlo.")})
        onboarding = self.api.get("/api/v1/wms/packings/onboarding/").json()
        self.assertNotIn(self.picking.pk, [fila["id"] for fila in onboarding["pickings"]])

        resp = self.api.post(trasladar, {"almacen": self.destino.pk}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        onboarding = self.api.get("/api/v1/wms/packings/onboarding/").json()
        self.assertIn(self.picking.pk, [fila["id"] for fila in onboarding["pickings"]])
        self._empacar_ok((self.linea_m, 1))

    def test_almacen_empaque_es_donde_estaba_al_empacar(self):
        """#1852: ``almacen_empaque`` es el almacén actual del picking al empacar y no cambia
        si el picking se mueve después. ``picking_almacen*`` sigue siendo el ``almacen`` del
        picking: aquí el origen, porque la TR del alta llevó las prendas a EMBARQUE."""
        import uuid

        def empaque(fila):
            return fila["almacen_empaque"], fila["almacen_empaque_nombre"], fila["picking_almacen_nombre"]

        cuerpo = {"picking": self.picking.pk, "packing_detalle": [
            {"picking_detalle": self.linea_m.pk, "cantidad_empacada": "1"}]}
        clave = {"Idempotency-Key": str(uuid.uuid4())}
        alta = self.api.post("/api/v1/wms/packings/", cuerpo, format="json", headers=clave)
        self.assertEqual(alta.status_code, 201, alta.content)
        repetida = self.api.post("/api/v1/wms/packings/", cuerpo, format="json", headers=clave)
        url = f"/api/v1/wms/packings/{alta.json()['id']}/"
        fila = next(f for f in self.api.get("/api/v1/wms/packings/").json() if f["id"] == alta.json()["id"])
        esperado = (self.destino.pk, "Embarque", "Terminado")
        for respuesta in (alta.json(), repetida.json(), self.api.get(url).json(), fila):
            self.assertEqual(empaque(respuesta), esperado)

        cancelado = self.api.post(f"{url}cancelar/", {"motivo": "Prueba #1852"}, format="json")
        self.assertEqual(cancelado.status_code, 200, cancelado.content)
        self.assertEqual(empaque(cancelado.json()), esperado)
        trasladar = f"/api/v1/wms/pickings/{self.picking.pk}/trasladar/"
        for almacen in (self.otro, self.destino):
            resp = self.api.post(trasladar, {"almacen": almacen.pk}, format="json")
            self.assertEqual(resp.status_code, 200, resp.content)
            self.assertEqual(empaque(self.api.get(url).json()), (self.destino.pk, "Embarque", almacen.nombre))
        # Trasladado a EMBARQUE: el ``almacen`` del picking ya es ese.
        self.assertEqual(empaque(self._empacar_ok((self.linea_m, 1))), (self.destino.pk, "Embarque", "Embarque"))

    def test_migracion_llena_el_almacen_de_los_packings_vivos_recientes(self):
        """#1852: ``0045`` llena ``almacen_empaque`` con la regla de ``Picking.almacen_actual`` en
        los packings vivos desde el 14-nov-2026 00:00 de México (06:00 UTC). Los cancelados, los
        anteriores y los que ya lo tienen no cambian."""
        import importlib
        from datetime import datetime

        from django.db import connection
        from wms.models import Packing, Picking, Transferencia

        backfill = importlib.import_module("wms.migrations.0045_packing_almacen_empaque").BACKFILL_SQL
        comun = dict(empresa=self.empresa, sucursal=self.sucursal, pedido=self.pedido, operador=self.usuario,
                     usuario=self.usuario)
        sin_tr = Picking.objects.create(folio="PK-1852-A", almacen=self.otro, **comun)
        tr_cancelada = Picking.objects.create(
            folio="PK-1852-B", almacen=self.origen, almacen_destino=self.destino, **comun,
            transferencia=Transferencia.objects.create(
                empresa=self.empresa, sucursal=self.sucursal, almacen_origen=self.origen,
                almacen_destino=self.destino, folio="TR-1852", usuario=self.usuario,
                status=Transferencia.TransferenciaStatus.CANCELADA,
            ),
        )

        def packing(folio, picking, creado=None, **extra):
            pk = Packing.objects.create(folio=folio, picking=picking, **comun, **extra).pk
            if creado:
                Packing.objects.filter(pk=pk).update(created_at=creado)
            return pk

        limite = datetime(2026, 11, 14, 6, tzinfo=dt_timezone.utc)
        esperado = {
            packing("PA-1852-1", self.picking): self.destino.pk,  # TR del alta COMPLETADA: el destino
            packing("PA-1852-2", sin_tr): self.otro.pk,
            packing("PA-1852-3", tr_cancelada): self.origen.pk,
            packing("PA-1852-4", self.picking, creado=limite): self.destino.pk,
            packing("PA-1852-5", self.picking, creado=limite - timedelta(seconds=1)): None,
            packing("PA-1852-6", self.picking, estado=Packing.EstadoPacking.CANCELADO): None,
            packing("PA-1852-7", self.picking, almacen_empaque=self.otro): self.otro.pk,
        }
        with connection.cursor() as cursor:
            cursor.execute(backfill)
        self.assertEqual(dict(Packing.objects.filter(pk__in=esperado).values_list("pk", "almacen_empaque_id")), esperado)

    def test_traslado_rechazado_tras_empacar(self):
        self._empacar_ok((self.linea_m, 1))
        resp = self.api.post(
            f"/api/v1/wms/pickings/{self.picking.pk}/trasladar/", {"almacen": self.otro.pk}, format="json"
        )
        self.assertEqual(resp.status_code, 400, resp.content)

    def test_onboarding_pendiente_y_picking_totalmente_empacado(self):
        def onboarding(**params):
            resp = self.api.get("/api/v1/wms/packings/onboarding/", params)
            self.assertEqual(resp.status_code, 200, resp.content)
            return resp.json()

        self._empacar_ok((self.linea_m, 3))
        datos = onboarding(picking=self.picking.pk)
        pendientes = {d["picking_detalle"]: Decimal(d["cantidad_pendiente_empacar"]) for d in datos["packing_detalle"]}
        self.assertEqual(pendientes, {self.linea_m.pk: Decimal("1"), self.linea_g.pk: Decimal("2")})
        self.assertIn(self.picking.pk, [p["id"] for p in datos["pickings"]])  # parcial: sigue

        self._empacar_ok((self.linea_m, 1), (self.linea_g, 2))
        self.assertNotIn(self.picking.pk, [p["id"] for p in onboarding()["pickings"]])  # completo: fuera

    # --- WM-02 -------------------------------------------------------------
    def _aviso(self, packing):
        resp = self.api.get("/api/v1/wms/despachos/onboarding/", {"packing": packing["id"]})
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()["embarque"]["motivo"]

    def test_sin_embarque_parcial_despacha_lo_empacado(self):
        """embarque_parcial=False no bloquea: lo empacado sale aunque falte empacar."""
        primero = self._empacar_ok((self.linea_m, 4))
        self.assertEqual(self._aviso(primero), "Aviso: el pedido no admite embarque parcial y faltan 2 piezas por empacar de las 6 del pedido.")
        self.assertEqual(self._despachar(primero).status_code, 201)

        segundo = self._empacar_ok((self.linea_g, 2))
        self.assertIsNone(self._aviso(segundo))
        self.assertEqual(self._despachar(segundo).status_code, 201)

    def test_con_embarque_parcial_despacha_parcial(self):
        from ventas.models import Pedido

        Pedido.objects.filter(pk=self.pedido.pk).update(embarque_parcial=True)
        self.assertEqual(self._despachar(self._empacar_ok((self.linea_m, 1))).status_code, 201)

    def test_packing_o_linea_cancelados_no_cuentan(self):
        from wms.models import Packing, PackingDetalle

        primero = self._empacar_ok((self.linea_m, 4))
        segundo = self._empacar_ok((self.linea_g, 2))
        self.assertIsNone(self._aviso(primero))
        Packing.objects.filter(pk=segundo["id"]).update(estado="CANCELADO")
        self.assertIn("faltan 2 piezas", self._aviso(primero))

        Packing.objects.filter(pk=segundo["id"]).update(estado="PENDIENTE")
        PackingDetalle.objects.filter(packing_id=segundo["id"]).update(estado="CANCELADO")
        self.assertIn("faltan 2 piezas", self._aviso(primero))

    def test_linea_cancelada_se_rechaza_y_no_se_ofrece(self):
        from ventas.models import Pedido
        from wms.models import PackingDetalle

        Pedido.objects.filter(pk=self.pedido.pk).update(embarque_parcial=True)
        packing = self._empacar_ok((self.linea_m, 1), (self.linea_g, 1))
        cancelada = packing["packing_detalle"][0]["id"]
        PackingDetalle.objects.filter(pk=cancelada).update(estado="CANCELADO")

        resp = self._despachar(packing)
        self.assertEqual(resp.status_code, 400)
        mensaje = self._mensaje(resp, "despacho_detalle")
        self.assertIn("cancelados", mensaje)
        self.assertIsNone(self.STALE_DESPACHO_RE.search(mensaje))

        datos = self.api.get("/api/v1/wms/despachos/onboarding/", {"packing": packing["id"]}).json()
        self.assertNotIn(cancelada, [d["packing_detalle"] for d in datos["despacho_detalle"]])

    def test_muestras_fuera_de_ambos_lados(self):
        from wms.models import PackingDetalle, PickingDetalle

        primero = self._empacar_ok((self.linea_m, 4))
        # Línea de muestra empacada (hecha a mano: la muestra no tiene SKU para la TR
        # del picking). Sus 2 piezas no deben completar las 6 del pedido.
        linea_muestra = PickingDetalle.objects.create(
            picking=self.picking, pedido_detalle=self.detalle_muestra,
            cantidad_solicitada=2, cantidad_asignada=2,
        )
        PackingDetalle.objects.create(
            packing_id=primero["id"], picking_detalle=linea_muestra, cantidad_empacada=2
        )
        self.assertIn("faltan 2 piezas por empacar de las 6", self._aviso(primero))

    # --- revisión de código ------------------------------------------------
    def test_despacho_de_parte_de_un_packing(self):
        packing = self._empacar_ok((self.linea_m, 4), (self.linea_g, 2))
        solo_m = {**packing, "packing_detalle": packing["packing_detalle"][:1]}
        self.assertEqual(self._despachar(solo_m).status_code, 201)

    def test_reempacar_tras_cancelar_no_infla_el_surtido(self):
        from wms.models import Packing, PickingDetalle

        primero = self._empacar_ok((self.linea_m, 4))
        Packing.objects.filter(pk=primero["id"]).update(estado="CANCELADO")
        self._empacar_ok((self.linea_m, 4))
        self.linea_m.refresh_from_db()
        self.assertEqual(self.linea_m.cantidad_surtida, Decimal("4"))
        self.assertEqual(self.linea_m.estado, PickingDetalle.EstadoLinea.SURTIDA)

    def test_linea_de_picking_cancelada_no_cuenta_en_o1(self):
        from wms.models import PickingDetalle

        packing = self._empacar_ok((self.linea_m, 4), (self.linea_g, 2))
        PickingDetalle.objects.filter(pk=self.linea_g.pk).update(estado=PickingDetalle.EstadoLinea.CANCELADA)
        self.assertIn("faltan 2 piezas", self._aviso(packing))

    def test_otra_empresa_rechazada_antes_de_bloquear(self):
        from ventas.models import Pedido

        packing = self._empacar_ok((self.linea_m, 4), (self.linea_g, 2))
        intruso = Usuario.objects.create(
            username="ec574-x@example.com", email="ec574-x@example.com",
            empresa=Empresa.objects.create(codigo="ec574x", razon_social="Otra SA"),
        )
        # EC-986: con los códigos del alta; lo que lo rechaza es la empresa.
        _conceder_codigos(intruso, "C-WMS-PACKING", "C-WMS-ENVIO")
        api = APIClient()
        api.force_authenticate(intruso)
        with patch.object(Pedido.objects, "select_for_update", wraps=Pedido.objects.select_for_update) as lock:
            resp_despacho = api.post(
                "/api/v1/wms/despachos/",
                {"packing": packing["id"], "despacho_detalle": [{"packing_detalle": d["id"]} for d in packing["packing_detalle"]]},
                format="json",
            )
            resp_packing = api.post(
                "/api/v1/wms/packings/",
                {"picking": self.picking.pk, "packing_detalle": [{"picking_detalle": self.linea_m.pk, "cantidad_empacada": "1"}]},
                format="json",
            )
        self.assertIn(resp_despacho.status_code, (400, 404))
        self.assertIn(resp_packing.status_code, (400, 404))
        lock.assert_not_called()

    def test_pedido_inexistente_o_cancelado_al_bloquear_responde_400(self):  # #1368
        from ventas.models import Pedido
        from wms.models import Despacho, Packing

        packing = self._empacar_ok((self.linea_m, 2))
        antes = (Packing.objects.count(), Despacho.objects.count())
        with patch.object(Pedido.objects, "select_for_update", return_value=Pedido.objects.none()):
            respuestas = [self._empacar((self.linea_m, 1)), self._despachar(packing)]
        for resp in respuestas:
            self.assertEqual(resp.status_code, 400, resp.content)
            self.assertEqual(self._mensaje(resp, "pedido"), "Pedido no encontrado o sin acceso.")
        Pedido.objects.filter(pk=self.picking.pedido_id).update(estatus=Pedido.ESTATUS_CANCELADO)
        for resp in (self._empacar((self.linea_m, 1)), self._despachar(packing)):
            self.assertEqual(resp.status_code, 400, resp.content)
            self.assertIn("cancelado", self._mensaje(resp, "pedido"))
        self.assertEqual((Packing.objects.count(), Despacho.objects.count()), antes)

    def test_onboarding_de_despacho_solo_avisa(self):
        def onboarding(packing):
            resp = self.api.get("/api/v1/wms/despachos/onboarding/", {"packing": packing["id"]})
            self.assertEqual(resp.status_code, 200, resp.content)
            return resp.json()

        primero = self._empacar_ok((self.linea_m, 4))
        datos = onboarding(primero)
        self.assertEqual(
            datos["embarque"],
            {
                "embarque_parcial": False,
                "total_piezas_pedido": "6",
                "piezas_empacadas": "4",
                "piezas_por_empacar": "2",
                "despachable": True,
                "motivo": "Aviso: el pedido no admite embarque parcial y faltan 2 piezas por empacar de las 6 del pedido.",
            },
        )
        self.assertTrue(all(d["disponible_para_despacho"] for d in datos["despacho_detalle"]))
        self.assertTrue(all(not d["ya_despachado"] for d in datos["despacho_detalle"]))

        self._empacar_ok((self.linea_g, 2))
        datos = onboarding(primero)
        self.assertTrue(datos["embarque"]["despachable"])
        self.assertIsNone(datos["embarque"]["motivo"])
        self.assertEqual(datos["embarque"]["piezas_por_empacar"], "0")
        self.assertTrue(all(d["disponible_para_despacho"] for d in datos["despacho_detalle"]))


def _documentos_wms(codigo, *, superusuario=False):
    """Una empresa con un picking, un packing y una transferencia con dos tipos de línea.

    Fixture de EC-882, armado con el ORM y sin servicios: cada documento trae una
    línea de catálogo (``ProductoVariante`` con color y talla) y una de muestra
    (``VarianteProductoProduccion``, sin producto ni variante de catálogo), las
    dos formas que el PDF de WMS tiene que poder imprimir.
    """
    from catalogo.models import Color, ProductoVariante, Talla, VarianteProductoProduccion
    from inventarios.models import Almacen
    from nucleo.models import Moneda
    from terceros.models import Cliente
    from ventas.models import Pedido, PedidoDetalle, PedidoDetalleTalla
    from wms.models import (
        Packing,
        PackingDetalle,
        Picking,
        PickingDetalle,
        Transferencia,
        TransferenciaDetalle,
    )

    d = {}
    d["empresa"] = Empresa.objects.create(codigo=f"wms-{codigo}", razon_social=f"WMS {codigo} SA")
    d["sucursal"] = Sucursal.objects.create(empresa=d["empresa"], codigo=f"S{codigo}", nombre=f"Sucursal {codigo}")
    d["usuario"] = Usuario.objects.create(
        username=f"wms-{codigo}@example.com",
        email=f"wms-{codigo}@example.com",
        empresa=d["empresa"],
        sucursal_default=d["sucursal"],
        is_superuser=superusuario,
        is_admin_empresa=not superusuario,
    )
    origen = Almacen.objects.create(
        empresa=d["empresa"], sucursal=d["sucursal"], codigo=f"PT{codigo}", nombre=f"Terminado {codigo}",
        permite_salida=True, permite_entrada=True,
    )
    destino = Almacen.objects.create(
        empresa=d["empresa"], sucursal=d["sucursal"], codigo=f"AP{codigo}", nombre=f"Apartados {codigo}",
        permite_salida=True, permite_entrada=True,
    )
    d["color"] = Color.objects.create(nombre=f"MARINO {codigo}", codigo="MAR", codigo_hex="#000080")
    d["talla"] = Talla.objects.create(nombre=f"M{codigo}")
    d["color_muestra"] = Color.objects.create(nombre=f"ROJO {codigo}", codigo="ROJ", codigo_hex="#FF0000")
    d["talla_muestra"] = Talla.objects.create(nombre=f"G{codigo}")
    producto = Producto.objects.create(
        tipo=_tipo_producto(), empresa=d["empresa"], nombre=f"Chamarra {codigo}", codigo=f"CH{codigo}"
    )
    d["variante"] = ProductoVariante.objects.create(
        producto=producto, empresa=d["empresa"], color=d["color"], talla=d["talla"],
        nombre=f"Chamarra {codigo} variante", sku=f"CH{codigo}-MAR-M", precio_base=Decimal("100"),
    )
    d["muestra"] = VarianteProductoProduccion.objects.create(
        empresa=d["empresa"], color=d["color_muestra"], talla=d["talla_muestra"],
        nombre=f"Muestra {codigo}", sku=f"MP-{codigo}-G",
    )
    moneda, _ = Moneda.objects.get_or_create(codigo_iso="MXN", defaults={"nombre": "Peso"})
    d["cliente"] = Cliente.objects.create(
        empresa=d["empresa"], nombre=f"Cliente {codigo}", razon_social=f"Cliente {codigo} SA de CV",
        rfc=f"CLI{codigo}010101A",
    )
    d["pedido"] = Pedido.objects.create(
        empresa=d["empresa"], sucursal=d["sucursal"], cliente=d["cliente"], moneda=moneda,
        folio=f"P-{codigo}", estatus=3, persona_pagos="Pagos", correo_facturas="p@example.com",
        telefono_pagos="8100000000", forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
    )
    linea = PedidoDetalle.objects.create(pedido=d["pedido"], producto=producto)
    talla_catalogo = PedidoDetalleTalla.objects.create(
        pedido_detalle=linea, talla=d["talla"], cantidad=2, variante=d["variante"]
    )
    linea_muestra = PedidoDetalle.objects.create(pedido=d["pedido"])
    talla_muestra = PedidoDetalleTalla.objects.create(
        pedido_detalle=linea_muestra, talla=d["talla_muestra"], cantidad=1, sku_muestra=d["muestra"].sku
    )

    d["transferencia"] = Transferencia.objects.create(
        empresa=d["empresa"], sucursal=d["sucursal"], almacen_origen=origen, almacen_destino=destino,
        folio=f"TR-{codigo}", usuario=d["usuario"],
    )
    d["tr_catalogo"] = TransferenciaDetalle.objects.create(
        transferencia=d["transferencia"], producto=producto, producto_variante=d["variante"], cantidad=2
    )
    d["tr_muestra"] = TransferenciaDetalle.objects.create(
        transferencia=d["transferencia"], variante_produccion=d["muestra"], cantidad=1
    )
    d["picking"] = Picking.objects.create(
        folio=f"PICK-{codigo}", empresa=d["empresa"], sucursal=d["sucursal"], pedido=d["pedido"],
        operador=d["usuario"], almacen=origen, almacen_destino=destino, transferencia=d["transferencia"],
        usuario=d["usuario"],
    )
    d["pk_catalogo"] = PickingDetalle.objects.create(
        picking=d["picking"], pedido_detalle=linea, pedido_detalle_talla=talla_catalogo, producto=producto,
        producto_variante=d["variante"], cantidad_solicitada=2, cantidad_asignada=2, cantidad_surtida=2,
    )
    d["pk_muestra"] = PickingDetalle.objects.create(
        picking=d["picking"], pedido_detalle=linea_muestra, pedido_detalle_talla=talla_muestra,
        variante_produccion=d["muestra"], cantidad_solicitada=1, cantidad_asignada=1, cantidad_surtida=1,
    )
    d["packing"] = Packing.objects.create(
        folio=f"PACK-{codigo}", empresa=d["empresa"], sucursal=d["sucursal"], pedido=d["pedido"],
        picking=d["picking"], operador=d["usuario"], usuario=d["usuario"],
    )
    PackingDetalle.objects.create(packing=d["packing"], picking_detalle=d["pk_catalogo"], cantidad_empacada=2)
    PackingDetalle.objects.create(packing=d["packing"], picking_detalle=d["pk_muestra"], cantidad_empacada=1)
    return d


def _api_de(user):
    api = APIClient()
    api.force_authenticate(user)
    return api


class DocumentosWmsAlcanceSuperusuarioTests(TestCase):
    """EC-882: picking, packing y transferencia acotan al superusuario a su empresa activa.

    Mismo criterio que Producción desde EC-880 (``wms/scope.py``): antes el
    superusuario veía en list y retrieve los documentos de todas las empresas.
    """

    RECURSOS = {"pickings": "picking", "packings": "packing", "transferencias": "transferencia"}

    @classmethod
    def setUpTestData(cls):
        cls.propia = _documentos_wms("A", superusuario=True)
        cls.ajena = _documentos_wms("B")
        cls.superusuario = cls.propia["usuario"]

    def _ids(self, user, recurso):
        resp = _api_de(user).get(f"/api/v1/wms/{recurso}/")
        self.assertEqual(resp.status_code, 200, resp.content)
        return [fila["id"] for fila in resp.json()]

    def test_superusuario_solo_lista_su_empresa_activa(self):
        for recurso, clave in self.RECURSOS.items():
            with self.subTest(recurso=recurso):
                self.assertEqual(self._ids(self.superusuario, recurso), [self.propia[clave].pk])

    def test_superusuario_recibe_404_en_el_detalle_de_otra_empresa(self):
        api = _api_de(self.superusuario)
        for recurso, clave in self.RECURSOS.items():
            with self.subTest(recurso=recurso):
                propio = api.get(f"/api/v1/wms/{recurso}/{self.propia[clave].pk}/")
                self.assertEqual(propio.status_code, 200, propio.content)
                ajeno = api.get(f"/api/v1/wms/{recurso}/{self.ajena[clave].pk}/")
                self.assertEqual(ajeno.status_code, 404, ajeno.content)

    def test_superusuario_sigue_a_su_empresa_activa_al_cambiarla(self):
        """Tras ``POST /api/v1/nucleo/cambiar-empresa/`` (EC-843) list, retrieve y
        ``trasladar`` siguen a la empresa nueva y ya no ven la anterior."""
        resp = _api_de(self.superusuario).post(
            "/api/v1/nucleo/cambiar-empresa/", {"empresa": self.ajena["empresa"].pk}, format="json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        # El JWT sólo lleva el id: cada petición vuelve a leer al usuario de la BD.
        user = Usuario.objects.get(pk=self.superusuario.pk)
        self.assertEqual(user.empresa_id, self.ajena["empresa"].pk)
        api = _api_de(user)
        for recurso, clave in self.RECURSOS.items():
            with self.subTest(recurso=recurso):
                self.assertEqual(self._ids(user, recurso), [self.ajena[clave].pk])
                nueva = api.get(f"/api/v1/wms/{recurso}/{self.ajena[clave].pk}/")
                self.assertEqual(nueva.status_code, 200, nueva.content)
                anterior = api.get(f"/api/v1/wms/{recurso}/{self.propia[clave].pk}/")
                self.assertEqual(anterior.status_code, 404, anterior.content)
        resp = api.post(
            f"/api/v1/wms/pickings/{self.propia['picking'].pk}/trasladar/",
            {"almacen": self.propia["picking"].almacen_destino_id},
            format="json",
        )
        self.assertEqual(resp.status_code, 404, resp.content)

    def test_superusuario_sin_empresa_no_ve_nada(self):
        Usuario.objects.filter(pk=self.superusuario.pk).update(empresa=None)
        user = Usuario.objects.get(pk=self.superusuario.pk)
        for recurso in self.RECURSOS:
            with self.subTest(recurso=recurso):
                self.assertEqual(self._ids(user, recurso), [])

    def test_trasladar_un_picking_de_otra_empresa_es_404(self):
        resp = _api_de(self.superusuario).post(
            f"/api/v1/wms/pickings/{self.ajena['picking'].pk}/trasladar/",
            {"almacen": self.ajena["picking"].almacen_destino_id},
            format="json",
        )
        self.assertEqual(resp.status_code, 404, resp.content)

    def test_admin_de_empresa_conserva_su_alcance(self):
        for recurso, clave in self.RECURSOS.items():
            with self.subTest(recurso=recurso):
                self.assertEqual(self._ids(self.ajena["usuario"], recurso), [self.ajena[clave].pk])

    def _usuario_normal(self, sucursal, codigo):
        """Usuario de la empresa B sin ``is_admin_empresa`` ni superusuario."""
        user = Usuario.objects.create(
            username=f"wms-normal-{codigo}@example.com",
            email=f"wms-normal-{codigo}@example.com",
            empresa=self.ajena["empresa"],
            sucursal_default=sucursal,
        )
        # Packings (EC-986) y el listado de traspasos (EC-1038). La prueba es de alcance,
        # no de permisos: con los códigos de lectura, lo que no ve es por sucursal o empresa.
        _conceder_codigos(user, "R-WMS-PACKING", "R-CONFIGURACION")
        return user

    def test_usuario_normal_ve_su_sucursal_y_no_otra_empresa(self):
        """Sin cambios para el usuario normal: su sucursal sí, la empresa A es 404 (también en trasladar)."""
        user = self._usuario_normal(self.ajena["sucursal"], "b")
        api = _api_de(user)
        for recurso, clave in self.RECURSOS.items():
            with self.subTest(recurso=recurso):
                self.assertEqual(self._ids(user, recurso), [self.ajena[clave].pk])
                propio = api.get(f"/api/v1/wms/{recurso}/{self.ajena[clave].pk}/")
                self.assertEqual(propio.status_code, 200, propio.content)
                ajeno = api.get(f"/api/v1/wms/{recurso}/{self.propia[clave].pk}/")
                self.assertEqual(ajeno.status_code, 404, ajeno.content)
        resp = api.post(
            f"/api/v1/wms/pickings/{self.propia['picking'].pk}/trasladar/",
            {"almacen": self.propia["picking"].almacen_destino_id},
            format="json",
        )
        self.assertEqual(resp.status_code, 404, resp.content)

    def test_usuario_normal_de_otra_sucursal_no_ve_nada(self):
        """Dentro de su empresa sigue acotado a ``sucursales_permitidas()``: otra sucursal es 404."""
        otra = Sucursal.objects.create(empresa=self.ajena["empresa"], codigo="SB2", nombre="Sucursal B2")
        user = self._usuario_normal(otra, "b2")
        api = _api_de(user)
        for recurso, clave in self.RECURSOS.items():
            with self.subTest(recurso=recurso):
                self.assertEqual(self._ids(user, recurso), [])
                resp = api.get(f"/api/v1/wms/{recurso}/{self.ajena[clave].pk}/")
                self.assertEqual(resp.status_code, 404, resp.content)
        resp = api.post(
            f"/api/v1/wms/pickings/{self.ajena['picking'].pk}/trasladar/",
            {"almacen": self.ajena["picking"].almacen_destino_id},
            format="json",
        )
        self.assertEqual(resp.status_code, 404, resp.content)


class DocumentosWmsLineasVarianteTests(TestCase):
    """EC-882: SKU, color y talla en los renglones de picking, packing y transferencia.

    Una línea de catálogo los lee de su ``ProductoVariante``; una de muestra, de su
    ``VarianteProductoProduccion``, y además trae un ``producto_nombre`` usable en
    vez de ``null`` (antes una TR nacida de un picking con muestra llegaba con
    producto, variante y los dos nombres vacíos).
    """

    @classmethod
    def setUpTestData(cls):
        cls.d = _documentos_wms("L")

    def _detalle(self, recurso, documento):
        resp = _api_de(self.d["usuario"]).get(f"/api/v1/wms/{recurso}/{documento.pk}/")
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def _esperado_catalogo(self):
        d = self.d
        return {
            "sku": d["variante"].sku,
            "color_id": d["color"].pk,
            "color_nombre": d["color"].nombre,
            "talla_id": d["talla"].pk,
            "talla_nombre": d["talla"].nombre,
            "sku_muestra": None,
        }

    def _esperado_muestra(self):
        d = self.d
        return {
            "sku": d["muestra"].sku,
            "color_id": d["color_muestra"].pk,
            "color_nombre": d["color_muestra"].nombre,
            "talla_id": d["talla_muestra"].pk,
            "talla_nombre": d["talla_muestra"].nombre,
            "sku_muestra": d["muestra"].sku,
            "producto_nombre": d["muestra"].nombre,
            "producto": None,
            "producto_variante": None,
            "producto_variante_nombre": None,
            "variante_produccion": d["muestra"].pk,
        }

    def _assert_lineas(self, lineas):
        catalogo, muestra = lineas
        self.assertEqual({k: catalogo[k] for k in self._esperado_catalogo()}, self._esperado_catalogo())
        self.assertEqual({k: muestra[k] for k in self._esperado_muestra()}, self._esperado_muestra())

    def test_picking(self):
        self._assert_lineas(self._detalle("pickings", self.d["picking"])["picking_detalle"])

    def test_packing(self):
        self._assert_lineas(self._detalle("packings", self.d["packing"])["packing_detalle"])

    def test_transferencia(self):
        self._assert_lineas(self._detalle("transferencias", self.d["transferencia"])["transferencia_detalle"])

    def test_despacho_con_muestra_igual_que_packing(self):
        """#1498: el despacho lee la variante surtida (antes la muestra salía sin producto, talla ni color)."""
        from wms.models import Despacho, DespachoDetalle

        despacho = Despacho.objects.create(packing=self.d["packing"])
        for linea in self.d["packing"].packing_detalle.order_by("id"):
            DespachoDetalle.objects.create(despacho=despacho, packing_detalle=linea)
        catalogo, muestra = self._detalle("despachos", despacho)["despacho_detalle"]
        sin_campos_de_packing = ("sku_muestra", "variante_produccion")
        for linea, esperado in ((catalogo, self._esperado_catalogo()), (muestra, self._esperado_muestra())):
            esperado = {k: v for k, v in esperado.items() if k not in sin_campos_de_packing}
            self.assertEqual({k: linea[k] for k in esperado}, esperado)

    def test_onboarding_de_despacho_con_muestra_igual_que_packing(self):
        """#1544: el onboarding arma su respuesta aparte del serializer del detalle."""
        from wms.models import Packing
        from wms.services.despacho_service import DespachoService

        with patch.object(DespachoService, "packings_candidatos", lambda user: Packing.objects.all()):
            resp = _api_de(self.d["usuario"]).get(
                "/api/v1/wms/despachos/onboarding/", {"packing": self.d["packing"].pk})
        self.assertEqual(resp.status_code, 200, resp.content)
        catalogo, muestra = resp.json()["despacho_detalle"]
        d = self.d
        self.assertEqual(
            {k: muestra[k] for k in ("producto_nombre", "sku_muestra", "talla", "talla_nombre", "color", "color_nombre")},
            {"producto_nombre": d["muestra"].nombre, "sku_muestra": d["muestra"].sku, "talla": d["talla_muestra"].pk,
             "talla_nombre": d["talla_muestra"].nombre, "color": d["color_muestra"].pk,
             "color_nombre": d["color_muestra"].nombre},
        )
        self.assertEqual((catalogo["talla"], catalogo["sku_muestra"]), (d["talla"].pk, None))

    def test_los_listados_de_picking_y_packing_traen_los_mismos_campos(self):
        api = _api_de(self.d["usuario"])
        (picking,) = api.get("/api/v1/wms/pickings/").json()
        self._assert_lineas(picking["picking_detalle"])
        (packing,) = api.get("/api/v1/wms/packings/").json()
        self._assert_lineas(packing["packing_detalle"])

    def test_packing_sin_talla_de_pedido_trae_talla_id_en_null(self):
        """``talla_id`` viaja siempre en packing: sin variante ni talla de pedido, ``null`` (antes se omitía)."""
        from wms.models import PickingDetalle

        PickingDetalle.objects.filter(pk=self.d["pk_catalogo"].pk).update(
            pedido_detalle_talla=None, producto_variante=None
        )
        catalogo, muestra = self._detalle("packings", self.d["packing"])["packing_detalle"]
        self.assertIn("talla_id", catalogo)
        self.assertEqual((catalogo["talla_id"], catalogo["talla_nombre"]), (None, None))
        self.assertEqual(catalogo["producto_nombre"], self.d["variante"].producto.nombre)
        self.assertEqual(muestra["talla_id"], self.d["talla_muestra"].pk)

    def _campos(self, linea):
        return {k: linea[k] for k in ("sku", "color_id", "color_nombre", "talla_id", "talla_nombre", "sku_muestra")}

    def _lineas_catalogo(self):
        """El renglón de catálogo en el detalle de picking y en el de packing."""
        return {
            "picking": self._detalle("pickings", self.d["picking"])["picking_detalle"][0],
            "packing": self._detalle("packings", self.d["packing"])["packing_detalle"][0],
        }

    def test_linea_de_catalogo_sin_variante_toma_la_talla_del_pedido(self):
        """Sin ``producto_variante`` ni muestra, ``talla_*`` sale de ``PedidoDetalleTalla.talla``;
        ``sku`` y ``color_*`` quedan en ``null`` (antes la talla también llegaba en ``null``)."""
        from wms.models import PickingDetalle

        PickingDetalle.objects.filter(pk=self.d["pk_catalogo"].pk).update(producto_variante=None)
        for documento, linea in self._lineas_catalogo().items():
            with self.subTest(documento=documento):
                self.assertEqual(
                    self._campos(linea),
                    {
                        "sku": None, "color_id": None, "color_nombre": None,
                        "talla_id": self.d["talla"].pk, "talla_nombre": self.d["talla"].nombre,
                        "sku_muestra": None,
                    },
                )
                self.assertEqual(linea["producto_nombre"], self.d["variante"].producto.nombre)

    def test_pedido_editado_despues_del_picking_no_cambia_el_renglon(self):
        """SKU, color y talla salen de la variante surtida en la línea, no de la que hoy
        tenga la talla del pedido: reasignarla o dejarla en ``null`` no mueve el renglón."""
        from catalogo.models import Color, ProductoVariante, Talla
        from ventas.models import PedidoDetalleTalla

        otra = ProductoVariante.objects.create(
            producto=self.d["variante"].producto, empresa=self.d["empresa"],
            color=Color.objects.create(nombre="VERDE L", codigo="VER", codigo_hex="#00FF00"),
            talla=Talla.objects.create(nombre="XGL"), nombre="Otra variante", sku="CHL-VER-XG",
            precio_base=Decimal("100"),
        )
        esperado = self._esperado_catalogo()
        talla_pedido = PedidoDetalleTalla.objects.filter(pk=self.d["pk_catalogo"].pedido_detalle_talla_id)
        for variante_del_pedido in (otra, None):
            talla_pedido.update(variante=variante_del_pedido)
            for documento, linea in self._lineas_catalogo().items():
                with self.subTest(variante_del_pedido=variante_del_pedido, documento=documento):
                    self.assertEqual(self._campos(linea), esperado)

    def test_linea_con_las_dos_variantes_da_dos_skus(self):
        """Con variante de catálogo y muestra, ``sku`` es el de catálogo (lo surtido) y
        ``sku_muestra`` el de la muestra: pueden diferir, como dice la documentación."""
        from wms.models import PickingDetalle

        PickingDetalle.objects.filter(pk=self.d["pk_catalogo"].pk).update(variante_produccion=self.d["muestra"])
        for documento, linea in self._lineas_catalogo().items():
            with self.subTest(documento=documento):
                self.assertEqual(self._campos(linea), {**self._esperado_catalogo(), "sku_muestra": self.d["muestra"].sku})
                self.assertNotEqual(linea["sku"], linea["sku_muestra"])

    def test_linea_sin_variante_deja_los_campos_en_null(self):
        from wms.models import TransferenciaDetalle

        TransferenciaDetalle.objects.filter(pk=self.d["tr_catalogo"].pk).update(producto_variante=None)
        catalogo, _ = self._detalle("transferencias", self.d["transferencia"])["transferencia_detalle"]
        self.assertEqual(
            {k: catalogo[k] for k in ("sku", "color_id", "color_nombre", "talla_id", "talla_nombre")},
            dict.fromkeys(("sku", "color_id", "color_nombre", "talla_id", "talla_nombre")),
        )
        self.assertEqual(catalogo["producto_nombre"], self.d["tr_catalogo"].producto.nombre)

    def test_las_consultas_no_crecen_con_los_renglones(self):
        """Duplicar los renglones no agrega consultas en ningún detalle ni listado."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from wms.models import PackingDetalle, PickingDetalle, TransferenciaDetalle

        rutas = (
            f"/api/v1/wms/pickings/{self.d['picking'].pk}/",
            f"/api/v1/wms/packings/{self.d['packing'].pk}/",
            f"/api/v1/wms/transferencias/{self.d['transferencia'].pk}/",
            "/api/v1/wms/pickings/",
            "/api/v1/wms/packings/",
        )
        api = _api_de(self.d["usuario"])

        def consultas():
            conteo = {}
            for ruta in rutas:
                with CaptureQueriesContext(connection) as ctx:
                    self.assertEqual(api.get(ruta).status_code, 200)
                conteo[ruta] = len(ctx.captured_queries)
            return conteo

        antes = consultas()
        for modelo, filtro in (
            (PickingDetalle, {"picking": self.d["picking"]}),
            (PackingDetalle, {"packing": self.d["packing"]}),
            (TransferenciaDetalle, {"transferencia": self.d["transferencia"]}),
        ):
            for fila in list(modelo.objects.filter(**filtro)):
                fila.pk = None
                fila.save()
        self.assertEqual(consultas(), antes)


class DocumentosWmsClienteTests(TestCase):
    """EC-882: picking y packing traen ``pedido_vinculado`` con el cliente del pedido.

    Misma forma y regla que los detalles de Producción (EC-880,
    ``armar_pedido_vinculado``): ``{id, folio, cliente: {id, nombre, razon_social,
    rfc}}``, con la foto del cliente del pedido o, sin foto, el cliente vivo.
    """

    RECURSOS = {"pickings": "picking", "packings": "packing"}

    @classmethod
    def setUpTestData(cls):
        cls.d = _documentos_wms("C")

    def _vinculado(self, recurso):
        documento = self.d[self.RECURSOS[recurso]]
        resp = _api_de(self.d["usuario"]).get(f"/api/v1/wms/{recurso}/{documento.pk}/")
        self.assertEqual(resp.status_code, 200, resp.content)
        cuerpo = resp.json()
        # Lo que ya había no cambia.
        self.assertEqual((cuerpo["pedido"], cuerpo["pedido_folio"]), (self.d["pedido"].pk, self.d["pedido"].folio))
        return cuerpo["pedido_vinculado"]

    def test_produccion_conserva_su_ruta_de_importacion(self):
        """El helper vive en ``ventas``; la ruta de Producción (EC-880) sigue dando el mismo."""
        from produccion.services import orden_bordado_field_filter_service as ruta_produccion
        from ventas.services import pedido_vinculado

        self.assertIs(ruta_produccion.armar_pedido_vinculado, pedido_vinculado.armar_pedido_vinculado)
        self.assertIs(ruta_produccion.cliente_de_pedido, pedido_vinculado.cliente_de_pedido)

    def test_sin_foto_sale_el_cliente_vivo(self):
        cliente = self.d["cliente"]
        for recurso in self.RECURSOS:
            with self.subTest(recurso=recurso):
                self.assertEqual(
                    self._vinculado(recurso),
                    {
                        "id": self.d["pedido"].pk,
                        "folio": self.d["pedido"].folio,
                        "cliente": {
                            "id": cliente.pk,
                            "nombre": cliente.nombre,
                            "razon_social": cliente.razon_social,
                            "rfc": cliente.rfc,
                        },
                    },
                )

    def test_con_foto_sale_lo_que_se_vendio(self):
        from ventas.models import Pedido

        Pedido.objects.filter(pk=self.d["pedido"].pk).update(
            cliente_nombre="Foto", cliente_razon_social="Foto SA", cliente_rfc=None
        )
        for recurso in self.RECURSOS:
            with self.subTest(recurso=recurso):
                self.assertEqual(
                    self._vinculado(recurso)["cliente"],
                    {"id": self.d["cliente"].pk, "nombre": "Foto", "razon_social": "Foto SA", "rfc": None},
                )

    def test_los_listados_lo_traen_sin_consultas_por_documento(self):
        """Un segundo documento, de otro pedido y otro cliente, no agrega consultas al listado."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from terceros.models import Cliente
        from ventas.models import Pedido
        from wms.models import Packing, Picking

        api = _api_de(self.d["usuario"])

        def listar():
            conteo, cuerpos = {}, {}
            for recurso in self.RECURSOS:
                with CaptureQueriesContext(connection) as ctx:
                    resp = api.get(f"/api/v1/wms/{recurso}/")
                conteo[recurso], cuerpos[recurso] = len(ctx.captured_queries), resp.json()
            return conteo, cuerpos

        antes, cuerpos = listar()
        for recurso in self.RECURSOS:
            (fila,) = cuerpos[recurso]
            self.assertEqual(fila["pedido_vinculado"]["cliente"]["id"], self.d["cliente"].pk)

        otro_cliente = Cliente.objects.create(empresa=self.d["empresa"], nombre="Otro cliente")
        pedido = Pedido.objects.get(pk=self.d["pedido"].pk)
        pedido.pk, pedido.folio, pedido.cliente = None, "P-C2", otro_cliente
        pedido.save()
        picking = Picking.objects.get(pk=self.d["picking"].pk)
        picking.pk, picking.folio, picking.pedido = None, "PICK-C2", pedido
        picking.save()
        packing = Packing.objects.get(pk=self.d["packing"].pk)
        packing.pk, packing.folio, packing.pedido, packing.picking = None, "PACK-C2", pedido, picking
        packing.save()

        despues, cuerpos = listar()
        self.assertEqual(despues, antes)
        for recurso in self.RECURSOS:
            self.assertEqual(
                {fila["pedido_vinculado"]["cliente"]["nombre"] for fila in cuerpos[recurso]},
                {self.d["cliente"].nombre, "Otro cliente"},
            )


SURTIDO_URL = "/api/v1/wms/surtido-pedidos/"


class SurtidoPedidosTests(TestCase):
    """``/api/v1/wms/surtido-pedidos/`` (#1223) y la resta de surtido en
    ``disponibilidad`` (#1251). Reglas en el docstring de ``wms/api/surtido.py``.

    Fixture ``_documentos_wms``: pedido con una talla de catálogo (2 pzas, 2
    surtidas y empacadas) y una de muestra (1 pza, 1 surtida y empacada).
    """

    @classmethod
    def setUpTestData(cls):
        cls.d = _documentos_wms("srt")
        cls.otra = _documentos_wms("sr2")  # Producto.codigo es de 5: "CH" + codigo

    def setUp(self):
        self.api = _api_de(self.d["usuario"])

    def _detalle(self):
        r = self.api.get(f"{SURTIDO_URL}{self.d['pedido'].pk}/")
        self.assertEqual(r.status_code, 200, r.data)
        return r.data

    def _suma(self, data, campo):
        return sum((Decimal(str(x[campo])) for x in data["renglones"]), Decimal("0"))

    def test_encabezado_igual_a_la_suma_de_renglones(self):
        data = self._detalle()
        for campo in ("pedidas", "surtidas", "comprometidas", "empacadas", "despachadas"):
            self.assertEqual(Decimal(str(data[campo])), self._suma(data, campo), campo)
        self.assertEqual(data["etapa"], "SURTIDO")

    def test_picking_sin_talla_no_cuenta(self):
        """#1246: un renglón de picking sin ``pedido_detalle_talla`` no suma al encabezado."""
        from wms.models import PickingDetalle

        PickingDetalle.objects.create(
            picking=self.d["picking"], pedido_detalle=self.d["pk_catalogo"].pedido_detalle,
            pedido_detalle_talla=None, cantidad_solicitada=5, cantidad_surtida=5,
        )
        data = self._detalle()
        self.assertEqual(Decimal(str(data["surtidas"])), Decimal("3"))
        self.assertEqual(Decimal(str(data["surtidas"])), self._suma(data, "surtidas"))

    def test_talla_sobre_surtida_no_compensa_a_otra(self):
        """#1247: comprometido del pedido = Σ por talla de max(pedida − surtida, 0)."""
        from wms.models import PickingDetalle

        PickingDetalle.objects.filter(pk=self.d["pk_catalogo"].pk).update(cantidad_surtida=5)  # 2 pedidas
        PickingDetalle.objects.filter(pk=self.d["pk_muestra"].pk).update(cantidad_surtida=0)  # 1 pedida
        data = self._detalle()
        self.assertEqual(Decimal(str(data["comprometidas"])), Decimal("1"))
        self.assertEqual(self._suma(data, "comprometidas"), Decimal("1"))
        r = self.api.get(SURTIDO_URL, {"pendientes": "1"})
        self.assertIn(self.d["pedido"].pk, [x["id"] for x in r.data["results"]])

    def test_etapa_por_talla_con_una_sobre_surtida(self):
        """#1290: Σ surtidas (5) ≥ Σ pedidas (3), pero a la muestra le falta 1: PARCIAL."""
        from wms.models import PickingDetalle

        PickingDetalle.objects.filter(pk=self.d["pk_catalogo"].pk).update(cantidad_surtida=5)  # 2 pedidas
        PickingDetalle.objects.filter(pk=self.d["pk_muestra"].pk).update(cantidad_surtida=0)  # 1 pedida
        data = self._detalle()
        self.assertEqual(data["etapa"], "PARCIAL")
        self.assertEqual({x["etapa"] for x in data["renglones"]}, {"SURTIDO", "SIN_SURTIR"})
        fila = next(x for x in self.api.get(SURTIDO_URL).data["results"] if x["id"] == self.d["pedido"].pk)
        self.assertEqual(fila["etapa"], "PARCIAL")

    def test_muestra_trae_nombre_externo(self):
        """#1248."""
        from ventas.models import PedidoDetalle

        PedidoDetalle.objects.filter(pk=self.d["pk_muestra"].pedido_detalle_id).update(producto_nombre_externo="Bata muestra")
        renglon = next(x for x in self._detalle()["renglones"] if x["pedido_detalle_id"] == self.d["pk_muestra"].pedido_detalle_id)
        self.assertEqual(renglon["producto_nombre"], "Bata muestra")
        self.assertEqual(renglon["producto_nombre_externo"], "Bata muestra")

    def test_salidas_manuales_netas_activas_y_sin_despacho(self):
        """#1249 / #1250."""
        from inventarios.models import MovimientoInventario, MovimientoInventarioDetalle
        from wms.models import Despacho

        comun = dict(empresa=self.d["empresa"], sucursal=self.d["sucursal"], pedido=self.d["pedido"], usuario=self.d["usuario"])
        salida = MovimientoInventario.objects.create(tipo_movimiento="SALIDA", **comun)
        MovimientoInventarioDetalle.objects.create(movimiento_inventario=salida, cantidad=5)
        self.assertEqual(Decimal(str(self._detalle()["salidas_manuales"])), Decimal("5"))
        entrada = MovimientoInventario.objects.create(tipo_movimiento="ENTRADA", **comun)
        MovimientoInventarioDetalle.objects.create(movimiento_inventario=entrada, cantidad=2)
        self.assertEqual(Decimal(str(self._detalle()["salidas_manuales"])), Decimal("3"))
        MovimientoInventario.objects.filter(pk=salida.pk).update(activo=False)
        self.assertEqual(Decimal(str(self._detalle()["salidas_manuales"])), Decimal("0"))  # piso en 0
        despacho = Despacho.objects.create(packing=self.d["packing"])
        MovimientoInventario.objects.filter(pk=salida.pk).update(activo=True, despacho=despacho)
        self.assertEqual(Decimal(str(self._detalle()["salidas_manuales"])), Decimal("0"))

    def test_filtros_y_validaciones(self):
        self.assertEqual(self.api.get(SURTIDO_URL, {"sucursal": "²"}).status_code, 400)  # #1252
        self.assertEqual(self.api.get(SURTIDO_URL, {"sucursal": "x"}).status_code, 400)
        self.assertEqual(self.api.get(SURTIDO_URL, {"estatus": "a,b"}).status_code, 400)
        r = self.api.get(SURTIDO_URL, {"q": self.d["pedido"].folio, "sucursal": self.d["sucursal"].pk})
        self.assertEqual([x["id"] for x in r.data["results"]], [self.d["pedido"].pk])

    def test_q_por_id_del_pedido(self):
        """#1864: sin folio el pedido se exporta como "#<id>"; ``q`` con ese id (con o sin
        "#", con ceros) lo encuentra, sólo dentro del alcance y con las mismas consultas."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from ventas.models import Pedido

        pk = self.d["pedido"].pk
        self.api.get(SURTIDO_URL, {"q": self.d["pedido"].folio})
        with CaptureQueriesContext(connection) as por_folio:
            r = self.api.get(SURTIDO_URL, {"q": self.d["pedido"].folio})
        consultas = len(por_folio)  # antes de otra petición: cada una limpia el registro
        self.assertEqual([x["id"] for x in r.data["results"]], [pk])
        Pedido.objects.filter(pk=pk).update(folio=None)
        for q in (str(pk), f"#{pk}", f"# {pk}", f"#0{pk}"):
            with self.subTest(q=q):
                r = self.api.get(SURTIDO_URL, {"q": q})
                self.assertEqual([x["id"] for x in r.data["results"]], [pk])
        with self.assertNumQueries(consultas):
            self.api.get(SURTIDO_URL, {"q": f"#{pk}"})
        r = self.api.get(SURTIDO_URL, {"q": f"#{self.otra['pedido'].pk}", "estatus": "todos"})
        self.assertEqual(r.data["results"], [])
        for q in ("²", "9" * 5000, "#"):
            with self.subTest(q=q[:10]):
                self.assertEqual(self.api.get(SURTIDO_URL, {"q": q}).status_code, 200)

    def test_alcance_multi_tenant(self):
        r = self.api.get(SURTIDO_URL, {"estatus": "todos"})
        self.assertNotIn(self.otra["pedido"].pk, [x["id"] for x in r.data["results"]])
        self.assertEqual(self.api.get(f"{SURTIDO_URL}{self.otra['pedido'].pk}/").status_code, 404)

    def test_consultas_constantes_por_pagina(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as una:
            self.api.get(SURTIDO_URL, {"estatus": "todos"})
        _documentos_wms("sr3")
        from ventas.models import Pedido

        Pedido.objects.filter(folio="P-sr3").update(empresa=self.d["empresa"])
        with CaptureQueriesContext(connection) as dos:
            self.api.get(SURTIDO_URL, {"estatus": "todos"})
        self.assertEqual(len(una), len(dos))

    def test_disponibilidad_resta_lo_surtido_sin_negativos(self):
        from produccion.services.pre_orden_service import disponibilidad
        from wms.models import PickingDetalle

        variante = self.d["variante"].pk
        base = disponibilidad(self.d["empresa"].pk, self.d["sucursal"].pk, [variante])[variante]
        self.assertEqual(base["comprometido"], Decimal("0"))  # 2 pedidas, 2 surtidas
        PickingDetalle.objects.filter(pk=self.d["pk_catalogo"].pk).update(cantidad_surtida=9)
        sobre = disponibilidad(self.d["empresa"].pk, self.d["sucursal"].pk, [variante])[variante]
        self.assertEqual(sobre["comprometido"], Decimal("0"))


class SurtidoPedidosPestanasEC988Tests(TestCase):
    """EC-988: "Por surtir" y "Surtidos" de Pedidos WMS en ``surtido-pedidos``.

    ``?por_surtir=1`` usa la misma expresión que el onboarding de picking
    (``pedidos_por_surtir_q``); ``?completo=1`` es ``pedidas > 0`` y
    ``comprometidas = 0``; ``?etapa=`` repite ``_etapa`` en SQL; ``filtros/`` y
    ``resumen/`` van sobre el mismo alcance.
    """

    ONBOARDING = "/api/v1/wms/pickings/onboarding/"

    @classmethod
    def setUpTestData(cls):
        from catalogo.models import Talla, VarianteProductoProduccion
        from inventarios.models import Almacen
        from nucleo.models import Moneda
        from terceros.models import Cliente
        from ventas.models import PedidoDetalle, PedidoDetalleTalla

        cls.empresa = Empresa.objects.create(codigo="ec988", razon_social="EC988 SA")
        cls.matriz = Sucursal.objects.create(empresa=cls.empresa, codigo="MTZ988", nombre="Matriz 988")
        cls.norte = Sucursal.objects.create(empresa=cls.empresa, codigo="NTE988", nombre="Norte 988")
        cls.usuario = Usuario.objects.create(
            username="ec988@example.com", email="ec988@example.com", empresa=cls.empresa,
            sucursal_default=cls.matriz, is_admin_empresa=True,
        )
        cls.almacen = Almacen.objects.create(
            empresa=cls.empresa, sucursal=cls.matriz, codigo="PT988", nombre="Terminado 988", permite_salida=True,
        )
        # Para que ``programaciones`` traiga ``almacen_sugerido`` (APARTADO → APARTADOS).
        cls.apartados = Almacen.objects.create(
            empresa=cls.empresa, sucursal=cls.matriz, codigo="AP988", nombre="APARTADOS", permite_entrada=True,
        )
        cls.moneda, _ = Moneda.objects.get_or_create(codigo_iso="MXN", defaults={"nombre": "Peso"})
        cls.beta = Cliente.objects.create(empresa=cls.empresa, nombre="Beta 988")
        cls.alfa = Cliente.objects.create(empresa=cls.empresa, nombre="Alfa 988")
        cls.producto = Producto.objects.create(tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera 988", codigo="PL988")
        cls.talla = Talla.objects.create(nombre="M988")

        p = cls._pedido
        # Por surtir.
        cls.pendiente, _ = p("A-01", destinos=("APARTADO", "BORDADO"), cliente=cls.alfa)
        cls.en_proceso, t = p("A-02", estatus=4, destinos=("BORDADO",), sucursal=cls.norte)
        cls._picking(cls.en_proceso, t, 1)  # 1 de 2: PARCIAL
        cls.cancelado, t = p("A-03")
        cls._picking(cls.cancelado, t, 2, estado_picking="Cancelado")  # no cuenta
        cls.linea_cancelada, t = p("A-04")
        cls._picking(cls.linea_cancelada, t, 2, estado_linea="CANCELADA")  # no cuenta
        cls.muestra_con_sku, _ = p("A-05", talla=False)
        linea = PedidoDetalle.objects.create(pedido=cls.muestra_con_sku, producto_nombre_externo="Muestra con SKU")
        PedidoDetalleTalla.objects.create(pedido_detalle=linea, talla=cls.talla, cantidad=1)
        VarianteProductoProduccion.objects.create(
            empresa=cls.empresa, pedido_detalle=linea, talla=cls.talla, nombre="Muestra 988", sku="MP-988-A05",
        )
        # Fuera de "Por surtir".
        cls.sin_programacion, _ = p("B-01", destinos=())
        cls.retenido, _ = p("B-02", retenido=True)
        cls.borrador, _ = p("B-03", estatus=1)
        cls.muestra_sin_sku, _ = p("B-04", talla=False)  # su único pendiente: muestra sin SKU
        linea = PedidoDetalle.objects.create(pedido=cls.muestra_sin_sku, producto_nombre_externo="Muestra sin SKU")
        PedidoDetalleTalla.objects.create(pedido_detalle=linea, talla=cls.talla, cantidad=1)
        cls.vacio, _ = p("B-05", talla=False)  # pedidas = 0
        # Surtidos completos (cualquier estatus).
        cls.surtido, t = p("C-01", cliente=cls.alfa)
        cls._picking(cls.surtido, t, 2)
        cls.surtido_borrador, t = p("C-02", estatus=1, destinos=())
        cls._picking(cls.surtido_borrador, t, 2)
        cls.despachado, t = p("C-03")
        cls._despachar(cls.despachado, cls._picking(cls.despachado, t, 2), 2)

        cls.POR_SURTIR = {cls.pendiente.pk, cls.en_proceso.pk, cls.cancelado.pk, cls.linea_cancelada.pk,
                          cls.muestra_con_sku.pk}
        cls.COMPLETOS = {cls.surtido.pk, cls.surtido_borrador.pk, cls.despachado.pk}

        # Otra empresa con un pedido por surtir y uno completo: nunca visibles aquí.
        cls.otra = _documentos_wms("988")
        cls.otra_admin = cls.otra["usuario"]

    @classmethod
    def _pedido(cls, folio, *, estatus=3, destinos=("APARTADO",), retenido=False, cliente=None, sucursal=None,
                talla=True):
        from ventas.models import Pedido, PedidoDetalle, PedidoDetalleTalla

        pedido = Pedido.objects.create(
            empresa=cls.empresa, sucursal=sucursal or cls.matriz, cliente=cliente or cls.beta, moneda=cls.moneda,
            folio=f"P988-{folio}", estatus=estatus, retenido=retenido,
            cliente_nombre=(cliente or cls.beta).nombre,
            programacion_conf={"programaciones": [{"destino": d, "cantidad": 2, "comentarios": ""} for d in destinos]},
            persona_pagos="Pagos", correo_facturas="ec988@example.com", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        if not talla:
            return pedido, None
        linea = PedidoDetalle.objects.create(pedido=pedido, producto=cls.producto)
        return pedido, PedidoDetalleTalla.objects.create(pedido_detalle=linea, talla=cls.talla, cantidad=2)

    @classmethod
    def _picking(cls, pedido, talla, cantidad, *, estado_picking="Completado", estado_linea="SURTIDA"):
        from wms.models import Picking, PickingDetalle

        picking = Picking.objects.create(
            folio=f"PK-{pedido.folio}", empresa=cls.empresa, sucursal=pedido.sucursal, pedido=pedido,
            operador=cls.usuario, almacen=cls.almacen, usuario=cls.usuario, estado=estado_picking,
            programacion_destino="APARTADO",
        )
        return PickingDetalle.objects.create(
            picking=picking, pedido_detalle=talla.pedido_detalle, pedido_detalle_talla=talla, producto=cls.producto,
            cantidad_solicitada=cantidad, cantidad_asignada=cantidad, cantidad_surtida=cantidad, estado=estado_linea,
        )

    @classmethod
    def _despachar(cls, pedido, picking_detalle, cantidad):
        from wms.models import Despacho, DespachoDetalle, Packing, PackingDetalle

        packing = Packing.objects.create(
            folio=f"PA-{pedido.folio}", empresa=cls.empresa, sucursal=pedido.sucursal, pedido=pedido,
            picking=picking_detalle.picking, operador=cls.usuario, usuario=cls.usuario,
        )
        detalle = PackingDetalle.objects.create(packing=packing, picking_detalle=picking_detalle, cantidad_empacada=cantidad)
        despacho = Despacho.objects.create(packing=packing)
        DespachoDetalle.objects.create(despacho=despacho, packing_detalle=detalle)

    def setUp(self):
        self.api = _api_de(self.usuario)

    def _lista(self, api=None, **params):
        params.setdefault("page_size", 200)
        r = (api or self.api).get(SURTIDO_URL, params)
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def _ids(self, **params):
        return [x["id"] for x in self._lista(**params)["results"]]

    # --- Por surtir -----------------------------------------------------------

    def test_por_surtir_es_el_conjunto_del_onboarding(self):
        """Mismos pedidos, mismo orden y mismas ``programaciones``/``sucursal_nombre``."""
        onboarding = self.api.get(self.ONBOARDING, {"pedidos_limit": 500}).json()["pedidos"]
        data = self._lista(por_surtir=1)
        self.assertEqual(data["count"], len(self.POR_SURTIR))
        self.assertEqual({x["id"] for x in data["results"]}, self.POR_SURTIR)
        self.assertEqual([x["id"] for x in data["results"]], [p["id"] for p in onboarding])
        por_id = {p["id"]: p for p in onboarding}
        for fila in data["results"]:
            self.assertEqual(fila["programaciones"], por_id[fila["id"]]["programaciones"], fila["folio"])
            self.assertEqual(fila["sucursal_nombre"], por_id[fila["id"]]["sucursal_nombre"], fila["folio"])
        fila = next(x for x in data["results"] if x["id"] == self.pendiente.pk)
        self.assertEqual(fila["programaciones"][0]["almacen_sugerido"], {"id": self.apartados.pk, "nombre": "APARTADOS"})

    def test_por_surtir_fija_el_estatus(self):
        self.assertEqual(set(self._ids(por_surtir=1, estatus="1")), self.POR_SURTIR)
        self.assertEqual(set(self._ids(por_surtir="true", estatus="todos")), self.POR_SURTIR)

    def test_sin_por_surtir_la_fila_no_cambia(self):
        fila = self._lista()["results"][0]
        self.assertNotIn("programaciones", fila)
        self.assertNotIn("sucursal_nombre", fila)
        # Default intacto: estatus 3,4 con o sin pendiente.
        self.assertIn(self.sin_programacion.pk, self._ids())
        self.assertNotIn(self.borrador.pk, self._ids())

    def test_muestra_sin_sku_queda_fuera_de_ambas_pestanas(self):
        """Decisión de EC-988: pendiente sólo en muestras sin SKU → ni por surtir ni completo."""
        self.assertNotIn(self.muestra_sin_sku.pk, self._ids(por_surtir=1))
        self.assertNotIn(self.muestra_sin_sku.pk, self._ids(estatus="todos", completo=1))
        self.assertIn(self.muestra_sin_sku.pk, self._ids(pendientes=1))

    # --- Surtidos -------------------------------------------------------------

    def test_completo_de_cualquier_estatus(self):
        self.assertEqual(set(self._ids(estatus="todos", completo=1)), self.COMPLETOS)
        # Con el estatus por omisión, el borrador surtido no entra.
        self.assertEqual(set(self._ids(completo=1)), self.COMPLETOS - {self.surtido_borrador.pk})
        self.assertNotIn(self.vacio.pk, self._ids(estatus="todos", completo=1))  # pedidas = 0
        for fila in self._lista(estatus="todos", completo=1)["results"]:
            self.assertGreater(fila["pedidas"], 0)
            self.assertEqual(fila["comprometidas"], 0)

    def test_etapa_igual_a_la_de_la_fila(self):
        filas = self._lista(estatus="todos")["results"]
        for etapa in ("SIN_SURTIR", "PARCIAL", "SURTIDO", "DESPACHADO"):
            esperados = {x["id"] for x in filas if x["etapa"] == etapa}
            self.assertTrue(esperados, etapa)  # el fixture cubre las cuatro
            self.assertEqual(set(self._ids(estatus="todos", etapa=etapa)), esperados, etapa)
        varias = {x["id"] for x in filas if x["etapa"] in ("SURTIDO", "DESPACHADO")}
        self.assertEqual(set(self._ids(estatus="todos", etapa="SURTIDO,DESPACHADO")), varias)
        self.assertEqual(varias, self.COMPLETOS)
        self.assertEqual(self.api.get(SURTIDO_URL, {"etapa": "surtido"}).status_code, 400)

    # --- Filtros de columna ---------------------------------------------------

    def test_destino_alguna_programacion(self):
        self.assertEqual(set(self._ids(por_surtir=1, destino="BORDADO")), {self.pendiente.pk, self.en_proceso.pk})
        self.assertEqual(
            set(self._ids(por_surtir=1, destino="BORDADO,APARTADO")), self.POR_SURTIR,
        )
        self.assertEqual(self._ids(por_surtir=1, destino="EMBARQUE"), [])
        r = self.api.get(SURTIDO_URL, {"destino": "BORDADOS"})
        self.assertEqual((r.status_code, list(r.json())), (400, ["destino"]))

    def test_cliente_sucursal_y_q(self):
        self.assertEqual(set(self._ids(estatus="todos", cliente=self.alfa.pk)), {self.pendiente.pk, self.surtido.pk})
        self.assertEqual(self._ids(por_surtir=1, sucursal=self.norte.pk), [self.en_proceso.pk])
        self.assertEqual(self._ids(estatus="todos", q="P988-C-03"), [self.despachado.pk])
        self.assertEqual(set(self._ids(por_surtir=1, q="alfa 988")), {self.pendiente.pk})
        for valor in ("x", "²", "-1"):
            r = self.api.get(SURTIDO_URL, {"cliente": valor})
            self.assertEqual((r.status_code, list(r.json())), (400, ["cliente"]), valor)

    def test_ordering_con_lista_blanca(self):
        folios = [x["folio"] for x in self._lista(estatus="todos", ordering="folio")["results"]]
        self.assertEqual(folios, sorted(folios))
        folios = [x["folio"] for x in self._lista(estatus="todos", ordering="-folio")["results"]]
        self.assertEqual(folios, sorted(folios, reverse=True))
        clientes = [x["cliente_nombre"] for x in self._lista(estatus="todos", ordering="cliente_nombre")["results"]]
        self.assertEqual(clientes, sorted(clientes))
        # #1486: por nombre de sucursal en las dos pestañas, aunque sólo ``por_surtir`` lo anote.
        nombre = {self.matriz.pk: "Matriz 988", self.norte.pk: "Norte 988"}
        for params in ({"estatus": "todos"}, {"por_surtir": 1}):
            for orden, al_reves in (("sucursal__nombre", False), ("-sucursal__nombre", True)):
                sucursales = [nombre[x["sucursal_id"]] for x in self._lista(ordering=orden, **params)["results"]]
                self.assertEqual(sucursales, sorted(sucursales, reverse=al_reves), (params, orden))
                self.assertEqual(len(set(sucursales)), 2, (params, orden))
        # Fuera de la lista: se ignora, queda ``-id``.
        ids = self._ids(estatus="todos", ordering="salidas_manuales")
        self.assertEqual(ids, sorted(ids, reverse=True))
        self.assertEqual(self._ids(estatus="todos"), sorted(ids, reverse=True))

    def test_ordering_por_cifras_de_avance_y_porcentajes(self):
        """#1486: ascendente y descendente, en las dos pestañas, con desempate por ``id`` y
        el mismo valor que trae cada fila (los ``pct_*`` en SQL coinciden con la respuesta)."""
        for params in ({"estatus": "todos"}, {"por_surtir": 1}, {"estatus": "todos", "completo": 1}):
            for campo in ("pedidas", "surtidas", "comprometidas", "empacadas", "despachadas",
                          "pct_surtido", "pct_empacado", "pct_despachado"):
                for signo in ("", "-"):
                    with self.subTest(params=params, ordering=f"{signo}{campo}"):
                        filas = self._lista(ordering=f"{signo}{campo}", **params)["results"]
                        claves = [(Decimal(str(f[campo])), f["id"]) for f in filas]
                        self.assertEqual(claves, sorted(claves, reverse=bool(signo)))
        # Con valores distintos de verdad: despachado 100 %, en proceso 50 % surtido.
        ids = self._ids(estatus="todos", ordering="-pct_despachado")
        self.assertEqual(ids[0], self.despachado.pk)
        ids = self._ids(por_surtir=1, ordering="-pct_surtido")
        self.assertEqual(ids[0], self.en_proceso.pk)

    def test_surtido_parcial_no_saca_al_pedido_de_las_dos_pestanas(self):
        """#1482: un pedido elegible (estatus 3, programado, no retenido, tallas surtibles)
        con algo pedido está en "Por surtir" o en "surtido completo", nunca en ninguna:
        un renglón PARCIAL/FALTANTE libera lo asignado que no se surtió."""
        from wms.models import Picking, PickingDetalle

        casos = {
            "sin picking": None,
            "surtido completo": ("SURTIDA", 2, 2),
            "asignado a medias": ("SURTIDA", 1, 1),
            "parcial": ("PARCIAL", 2, 1),
            "faltante": ("FALTANTE", 2, 0),
            "renglón cancelado": ("CANCELADA", 2, 2),
        }
        pedidos = {}
        for n, (nombre, renglon) in enumerate(casos.items()):
            pedido, talla = self._pedido(f"U-{n}")
            pedidos[nombre] = pedido.pk
            if renglon is None:
                continue
            estado, asignada, surtida = renglon
            picking = Picking.objects.create(
                folio=f"PK-U-{n}", empresa=self.empresa, sucursal=pedido.sucursal, pedido=pedido,
                operador=self.usuario, almacen=self.almacen, usuario=self.usuario, estado="Completado",
                programacion_destino="APARTADO",
            )
            linea = PickingDetalle.objects.create(
                picking=picking, pedido_detalle=talla.pedido_detalle, pedido_detalle_talla=talla,
                producto=self.producto, cantidad_solicitada=asignada, cantidad_asignada=asignada,
                cantidad_surtida=surtida, estado=estado,
            )
            if estado in ("PARCIAL", "FALTANTE"):
                linea.refresh_from_db()
                self.assertEqual(linea.cantidad_asignada, linea.cantidad_surtida, nombre)
        por_surtir = set(self._ids(por_surtir=1))
        completos = set(self._ids(estatus="todos", completo=1))
        for nombre, pk in pedidos.items():
            with self.subTest(caso=nombre):
                self.assertTrue((pk in por_surtir) != (pk in completos), (pk in por_surtir, pk in completos))
        self.assertIn(pedidos["parcial"], por_surtir)
        self.assertIn(pedidos["surtido completo"], completos)

    def test_la_base_no_admite_un_parcial_con_asignado_sin_surtir(self):
        from django.db import IntegrityError, transaction
        from wms.models import PickingDetalle

        linea = PickingDetalle.objects.filter(picking__pedido=self.en_proceso).get()
        linea.estado, linea.cantidad_surtida = "PARCIAL", 0
        linea.save(update_fields=["estado", "cantidad_surtida"])
        linea.refresh_from_db()
        self.assertEqual((linea.cantidad_asignada, linea.cantidad_surtida), (0, 0))
        with self.assertRaises(IntegrityError), transaction.atomic():
            PickingDetalle.objects.filter(pk=linea.pk).update(cantidad_asignada=1)

    def test_ordering_por_cifras_no_agrega_consultas(self):
        for params in ({"estatus": "todos"}, {"por_surtir": 1}):
            esperadas = 2 if "estatus" in params else 4
            for ordering in ("-pct_despachado", "comprometidas", "-sucursal__nombre"):
                with self.assertNumQueries(esperadas, msg=f"{params} {ordering}"):
                    self.api.get(SURTIDO_URL, {**params, "ordering": ordering, "page_size": 50})

    # --- filtros/ y resumen/ --------------------------------------------------

    def test_filtros_del_conjunto(self):
        data = self.api.get(f"{SURTIDO_URL}filtros/", {"por_surtir": 1, "cliente": self.beta.pk, "q": "x"}).json()
        self.assertEqual(data["clientes"], [{"id": self.alfa.pk, "nombre": "Alfa 988"}, {"id": self.beta.pk, "nombre": "Beta 988"}])
        self.assertEqual(data["sucursales"], [{"id": self.matriz.pk, "nombre": "Matriz 988"}, {"id": self.norte.pk, "nombre": "Norte 988"}])
        data = self.api.get(f"{SURTIDO_URL}filtros/", {"estatus": "todos", "completo": 1}).json()
        self.assertEqual(data["sucursales"], [{"id": self.matriz.pk, "nombre": "Matriz 988"}])
        self.assertEqual([c["id"] for c in data["clientes"]], [self.alfa.pk, self.beta.pk])

    def test_filtros_nombra_al_cliente_con_la_foto_del_pedido_mas_reciente(self):
        """El nombre vivo del cliente no cuenta: la foto que muestran las filas y busca ``q``."""
        from terceros.models import Cliente
        from ventas.models import Pedido

        Cliente.objects.filter(pk=self.alfa.pk).update(nombre="Alfa renombrado")
        Pedido.objects.filter(pk=self.surtido.pk).update(cliente_nombre="Alfa nueva")  # más reciente que A-01
        clientes = self.api.get(f"{SURTIDO_URL}filtros/", {"estatus": "todos"}).json()["clientes"]
        self.assertEqual([c for c in clientes if c["id"] == self.alfa.pk], [{"id": self.alfa.pk, "nombre": "Alfa nueva"}])
        self.assertEqual(len(clientes), len({c["id"] for c in clientes}))  # una opción por cliente
        clientes = self.api.get(f"{SURTIDO_URL}filtros/", {"por_surtir": 1}).json()["clientes"]
        self.assertIn({"id": self.alfa.pk, "nombre": "Alfa 988"}, clientes)  # sólo A-01 en el conjunto

    def test_banderas_como_las_de_pickings(self):
        for valor in ("True", "si", "SI", "1"):
            self.assertEqual(set(self._ids(por_surtir=valor)), self.POR_SURTIR, valor)
            self.assertEqual(set(self._ids(estatus="todos", completo=valor)), self.COMPLETOS, valor)
        self.assertNotEqual(set(self._ids(por_surtir="no")), self.POR_SURTIR)

    def test_resumen_son_los_counts_de_las_pestanas(self):
        r = self.api.get(f"{SURTIDO_URL}resumen/", {"q": "nada", "cliente": self.alfa.pk, "estatus": "1"})
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()
        self.assertIn("generado_en", data)
        self.assertEqual(
            (data["por_surtir"], data["surtidos"]),
            (self._lista(por_surtir=1)["count"], self._lista(estatus="todos", completo=1)["count"]),
        )
        self.assertEqual((data["por_surtir"], data["surtidos"]), (len(self.POR_SURTIR), len(self.COMPLETOS)))

    # --- Alcance --------------------------------------------------------------

    def test_otra_empresa_no_ve_nada_y_superusuario_usa_su_empresa_activa(self):
        propios = self.POR_SURTIR | self.COMPLETOS
        otra = _api_de(self.otra_admin)
        self.assertFalse(propios & {x["id"] for x in self._lista(api=otra, estatus="todos")["results"]})
        self.assertFalse(propios & {x["id"] for x in self._lista(api=otra, por_surtir=1)["results"]})
        super_otra = Usuario.objects.create(
            username="su988@example.com", email="su988@example.com", empresa=self.otra["empresa"], is_superuser=True,
        )
        api = _api_de(super_otra)
        self.assertFalse(propios & {x["id"] for x in self._lista(api=api, estatus="todos")["results"]})
        self.assertEqual(api.get(f"{SURTIDO_URL}{self.surtido.pk}/").status_code, 404)
        resumen = api.get(f"{SURTIDO_URL}resumen/").json()
        self.assertEqual((resumen["por_surtir"], resumen["surtidos"]), (0, 1))  # el pedido surtido del fixture
        clientes = api.get(f"{SURTIDO_URL}filtros/", {"estatus": "todos"}).json()["clientes"]
        self.assertEqual([c["id"] for c in clientes], [self.otra["cliente"].pk])

    def test_sin_empresa_responde_vacio(self):
        api = _api_de(Usuario.objects.create(username="sin988@example.com", email="sin988@example.com", is_superuser=True))
        self.assertEqual(self._lista(api=api, por_surtir=1)["count"], 0)
        self.assertEqual(self._lista(api=api, estatus="todos", completo=1)["count"], 0)
        r = api.get(f"{SURTIDO_URL}resumen/")
        self.assertEqual((r.status_code, r.json()["por_surtir"], r.json()["surtidos"]), (200, 0, 0))
        self.assertEqual(api.get(f"{SURTIDO_URL}filtros/").json(), {"clientes": [], "sucursales": []})

    def test_usuario_de_una_sucursal(self):
        operador = Usuario.objects.create(
            username="norte988@example.com", email="norte988@example.com", empresa=self.empresa,
            sucursal_default=self.norte,
        )
        _conceder_codigos(operador, "R-WMS-PEDIDOS")  # #1868: el código de la pantalla
        api = _api_de(operador)
        self.assertEqual([x["id"] for x in self._lista(api=api, por_surtir=1)["results"]], [self.en_proceso.pk])
        self.assertEqual(api.get(f"{SURTIDO_URL}resumen/").json()["por_surtir"], 1)

    # --- Consultas ------------------------------------------------------------

    def test_consultas_constantes(self):
        casos = (
            ({"estatus": "todos"}, 2),
            ({"estatus": "todos", "completo": 1, "etapa": "SURTIDO,DESPACHADO", "ordering": "folio"}, 2),
            ({"por_surtir": 1, "destino": "APARTADO,BORDADO"}, 4),  # + almacenes y surtido de la página
        )
        for params, esperadas in casos:
            for page_size in (1, 200):
                with self.assertNumQueries(esperadas, msg=f"{params} page_size={page_size}"):
                    self.api.get(SURTIDO_URL, {**params, "page_size": page_size})
        with self.assertNumQueries(2):
            self.api.get(f"{SURTIDO_URL}filtros/", {"por_surtir": 1})
        with self.assertNumQueries(1):
            self.api.get(f"{SURTIDO_URL}resumen/")


class SurtidoPedidosPermisoLectura1868Tests(TestCase):
    """#1868: las lecturas de ``surtido-pedidos`` piden el código de una de las dos
    pantallas del front que las llaman: ``R-WMS-PEDIDOS`` (Pedidos de almacén,
    ``/wms/orders``) o ``R-WMS-PICKING`` (Avance de surtido, ``/wms/order-fulfillment``).
    Antes bastaba la sesión: ``?por_surtir=1`` le daba a cualquiera la lista que el
    onboarding de picking protege con ``C-WMS-PICKING``. El alcance no cambia."""

    NEGADO = {"detail": "No tienes permiso para consultar esta información."}

    @classmethod
    def setUpTestData(cls):
        cls.d = _documentos_wms("sp1")
        cls.ajena = _documentos_wms("sp2")
        cls.pedido = cls.d["pedido"]
        detalle = f"{SURTIDO_URL}{cls.pedido.pk}/"
        cls.urls = (
            SURTIDO_URL, f"{SURTIDO_URL}?por_surtir=1", f"{SURTIDO_URL}?estatus=todos&completo=1", detalle,
            f"{SURTIDO_URL}filtros/", f"{SURTIDO_URL}filtros/?por_surtir=1", f"{SURTIDO_URL}resumen/",
        )

    def _usuario(self, nombre, *claves, sucursal=None, **extra):
        return _usuario_wms(self.d["empresa"], sucursal or self.d["sucursal"], f"1868-{nombre}", *claves, **extra)

    def _estados(self, user):
        api = _api_de(user)
        return {url: api.get(url).status_code for url in self.urls}

    def test_sin_codigo_de_las_pantallas_es_403(self):
        """El de módulo, el del alta de surtido y los de otras secciones no abren nada."""
        for claves in ((), ("R-WMS",), ("C-WMS-PICKING",), ("R-WMS-PACKING", "R-WMS-ENVIO"), ("R-CRM-PEDIDOS",)):
            user = self._usuario("-".join(claves).lower() or "sin", *claves)
            api = _api_de(user)
            for url in self.urls:
                with self.subTest(claves=claves, url=url):
                    resp = api.get(url)
                    self.assertEqual((resp.status_code, resp.json()), (403, self.NEGADO))
        # El caso del issue: sin códigos de WMS, 403 en el onboarding y ahora también aquí.
        api = _api_de(self._usuario("issue"))
        self.assertEqual(api.get("/api/v1/wms/pickings/onboarding/").status_code, 403)
        self.assertEqual(api.get(SURTIDO_URL, {"por_surtir": 1}).status_code, 403)

    def test_cualquiera_de_los_dos_codigos_abre_todas_las_lecturas(self):
        for clave in ("R-WMS-PEDIDOS", "R-WMS-PICKING"):
            with self.subTest(clave=clave):
                estados = self._estados(self._usuario(clave.lower(), clave))
                self.assertEqual(set(estados.values()), {200}, estados)

    def test_admin_y_superusuario_pasan_sin_codigo(self):
        for extra in ({"is_admin_empresa": True}, {"is_superuser": True}):
            with self.subTest(**extra):
                estados = self._estados(self._usuario(next(iter(extra)), **extra))
                self.assertEqual(set(estados.values()), {200}, estados)

    def test_un_deny_gana_y_el_codigo_de_otra_empresa_no_cuenta(self):
        from seguridad.models import Permiso, UsuarioPermiso

        negado = self._usuario("deny", "R-WMS-PEDIDOS")
        UsuarioPermiso.objects.create(
            usuario=negado, permiso=Permiso.objects.get(clave="R-WMS-PEDIDOS"),
            tipo=UsuarioPermiso.TIPO_DENY, empresa=self.d["empresa"],
        )
        self.assertEqual(set(self._estados(negado).values()), {403})
        ajeno = self._usuario("ajeno", "R-WMS-PEDIDOS", "R-WMS-PICKING")
        ajeno.overrides_permisos.update(empresa=self.ajena["empresa"])
        self.assertEqual(set(self._estados(ajeno).values()), {403})

    def test_head_pide_el_mismo_codigo_que_get(self):
        for nombre, claves in (("sin", ()), ("pedidos", ("R-WMS-PEDIDOS",)), ("picking", ("R-WMS-PICKING",))):
            api = _api_de(self._usuario(f"head-{nombre}", *claves))
            for url in self.urls:
                with self.subTest(nombre=nombre, url=url):
                    self.assertEqual(api.head(url).status_code, api.get(url).status_code)

    def test_el_codigo_no_amplia_el_alcance(self):
        """Con el código: su sucursal, nunca otra empresa (404 en el detalle, como antes)."""
        propio = _api_de(self._usuario("propio", "R-WMS-PEDIDOS"))
        self.assertEqual([x["id"] for x in propio.get(SURTIDO_URL, {"estatus": "todos"}).json()["results"]],
                         [self.pedido.pk])
        self.assertEqual(propio.get(f"{SURTIDO_URL}{self.ajena['pedido'].pk}/").status_code, 404)
        norte = Sucursal.objects.create(empresa=self.d["empresa"], codigo="Nsp1", nombre="Norte sp1")
        otra_sucursal = _api_de(self._usuario("norte", "R-WMS-PEDIDOS", "R-WMS-PICKING", sucursal=norte))
        self.assertEqual(otra_sucursal.get(SURTIDO_URL, {"estatus": "todos"}).json()["count"], 0)
        self.assertEqual(otra_sucursal.get(f"{SURTIDO_URL}{self.pedido.pk}/").status_code, 404)
        self.assertEqual(otra_sucursal.get(f"{SURTIDO_URL}filtros/", {"estatus": "todos"}).json(),
                         {"clientes": [], "sucursales": []})
        self.assertEqual(otra_sucursal.get(f"{SURTIDO_URL}resumen/").json()["surtidos"], 0)

    def test_sin_sesion_no_entra(self):
        for url in self.urls:
            with self.subTest(url=url):
                self.assertIn(APIClient().get(url).status_code, (401, 403))

    def test_escrituras_siguen_en_405_y_options_no_pide_codigo(self):
        api = _api_de(self._usuario("metodos"))
        detalle = f"{SURTIDO_URL}{self.pedido.pk}/"
        for url, metodo in [(SURTIDO_URL, "post"), (f"{SURTIDO_URL}resumen/", "post")] + [
            (detalle, metodo) for metodo in ("put", "patch", "delete")
        ]:
            with self.subTest(url=url, metodo=metodo):
                self.assertEqual(getattr(api, metodo)(url, {}, format="json").status_code, 405)
        resp = api.options(detalle)
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn(self.pedido.folio, resp.content.decode())

    def test_el_codigo_cuesta_una_consulta_fija(self):
        """Quien no es admin paga 1 consulta por petición (sus códigos), no por fila."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from ventas.models import Pedido

        for n in range(3):  # más filas visibles en la misma sucursal
            copia = Pedido.objects.get(pk=self.pedido.pk)
            copia.pk, copia.folio = None, f"P-sp1-{n}"
            copia.save()
        admin = _api_de(self._usuario("q-admin", is_admin_empresa=True))
        con_codigo = _api_de(self._usuario("q-codigo", "R-WMS-PICKING"))

        def consultas(api, url, params):
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(api.get(url, params).status_code, 200)
            return len(ctx.captured_queries)

        for url, params in (
            (SURTIDO_URL, {"estatus": "todos", "page_size": 1}), (SURTIDO_URL, {"estatus": "todos", "page_size": 200}),
            (SURTIDO_URL, {"por_surtir": 1}), (f"{SURTIDO_URL}{self.pedido.pk}/", {}),
            (f"{SURTIDO_URL}filtros/", {"estatus": "todos"}), (f"{SURTIDO_URL}resumen/", {}),
        ):
            with self.subTest(url=url, params=params):
                self.assertEqual(consultas(con_codigo, url, params), consultas(admin, url, params) + 1)


class TransferenciaPickingBackfillTests(TestCase):
    """EC-916: ``Transferencia.picking`` de las TR en null (migración ``0021`` y
    ``manage.py ligar_transferencias_picking``, ``transferencia_picking_service``).

    Solo se liga con el texto exacto del código, un picking del mismo folio,
    empresa y sucursal, y evidencia de que es suya; lo dudoso queda en null.
    """

    @classmethod
    def setUpTestData(cls):
        from inventarios.models import Almacen
        from nucleo.models import Moneda
        from terceros.models import Cliente
        from ventas.models import Pedido

        cls.empresa = Empresa.objects.create(codigo="bkf", razon_social="Backfill SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="B1", nombre="B1")
        cls.sucursal2 = Sucursal.objects.create(empresa=cls.empresa, codigo="B2", nombre="B2")
        cls.usuario = Usuario.objects.create(
            username="bkf", email="bkf@example.com", empresa=cls.empresa, sucursal_default=cls.sucursal,
        )
        cls.a = Almacen.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, codigo="A", nombre="A")
        cls.b = Almacen.objects.create(empresa=cls.empresa, sucursal=cls.sucursal, codigo="B", nombre="B")
        cls.pedido = Pedido.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal,
            cliente=Cliente.objects.create(empresa=cls.empresa, nombre="Cliente"),
            moneda=Moneda.objects.create(codigo_iso="MXN", nombre="Peso"),
        )

    def setUp(self):
        import importlib
        from datetime import timedelta

        from django.utils import timezone

        self.migracion = importlib.import_module("wms.migrations.0021_transferencia_picking")
        self.t0 = timezone.now() - timedelta(days=1)

    def _picking(self, folio, sucursal=None, segundos=0, transferencia=None):
        from datetime import timedelta

        from wms.models import Picking

        picking = Picking.objects.create(
            folio=folio, empresa=self.empresa, sucursal=sucursal or self.sucursal, pedido=self.pedido,
            operador=self.usuario, usuario=self.usuario, almacen=self.a, transferencia=transferencia,
        )
        Picking.objects.filter(pk=picking.pk).update(created_at=self.t0 + timedelta(seconds=segundos))
        return picking

    def _tr(self, observaciones, segundos=0, sucursal=None):
        from datetime import timedelta

        from wms.models import Transferencia

        tr = Transferencia.objects.create(
            empresa=self.empresa, sucursal=sucursal or self.sucursal, almacen_origen=self.a,
            almacen_destino=self.b, folio=f"TR-{Transferencia.objects.count() + 1}", usuario=self.usuario,
            observaciones=observaciones,
        )
        Transferencia.objects.filter(pk=tr.pk).update(
            fecha_creacion=self.t0 + timedelta(seconds=segundos)
        )
        return tr

    def _auditoria(self, picking, antes=None, despues=None):
        from auditoria.models import AuditoriaEvento

        AuditoriaEvento.objects.create(
            empresa=self.empresa, usuario=self.usuario, modulo="wms", accion="TRASLADO_PICKING",
            tabla="picking", id_registro=str(picking.pk),
            antes_json={"transferencia_id": antes}, despues_json={"transferencia_id": despues},
        )

    def _plan(self):
        from auditoria.models import AuditoriaEvento
        from wms.models import Picking, Transferencia
        from wms.services.transferencia_picking_service import planear

        return planear(Transferencia, Picking, AuditoriaEvento)

    def test_alta_en_la_misma_ventana_se_liga(self):
        tr = self._tr("Traspaso del picking PK-1", segundos=0)
        picking = self._picking("PK-1", segundos=2)
        self.assertEqual(self._plan(), ({tr.pk: picking.pk}, []))

    def test_alta_falsificada_fuera_de_la_ventana_queda_en_null(self):
        tr = self._tr("Traspaso del picking PK-1", segundos=3600)  # escrita después, a mano
        self._picking("PK-1", segundos=0)
        self.assertEqual(self._plan(), ({}, [tr.pk]))

    def test_alta_confirmada_por_picking_transferencia(self):
        tr = self._tr("Traspaso del picking PK-1", segundos=-7200)
        picking = self._picking("PK-1", transferencia=tr)
        self.assertEqual(self._plan(), ({tr.pk: picking.pk}, []))

    def test_traslados_se_ligan_por_la_auditoria(self):
        alta = self._tr("Traspaso del picking PK-1", segundos=0)
        picking = self._picking("PK-1", segundos=1)
        t1 = self._tr("Traslado del picking PK-1", segundos=100)
        t2 = self._tr("Traslado del picking PK-1", segundos=200)
        self._auditoria(picking, antes=alta.pk, despues=t1.pk)
        self._auditoria(picking, antes=t1.pk, despues=t2.pk)
        asignaciones, ambiguas = self._plan()
        self.assertEqual(asignaciones, {alta.pk: picking.pk, t1.pk: picking.pk, t2.pk: picking.pk})
        self.assertEqual(ambiguas, [])

    def test_traslado_sin_auditoria_queda_en_null(self):
        """Todo traslado real deja su auditoría: sin ella, el texto no basta."""
        self._picking("PK-1")
        tr = self._tr("Traslado del picking PK-1", segundos=100)
        self.assertEqual(self._plan(), ({}, [tr.pk]))

    def test_mismo_folio_en_otra_sucursal_no_se_liga(self):
        tr = self._tr("Traspaso del picking PK-1", segundos=0)
        self._picking("PK-1", sucursal=self.sucursal2, segundos=1)
        self.assertEqual(self._plan(), ({}, [tr.pk]))

    def test_mismo_folio_en_dos_sucursales_elige_la_de_la_tr(self):
        # Dato legado: el backfill (0021) corrió antes de ``uq_picking_empresa_folio``
        # (#1245, 0040), cuando dos sucursales podían repetir folio.
        from django.db import connection

        with connection.cursor() as cursor:
            cursor.execute("ALTER TABLE picking DROP CONSTRAINT uq_picking_empresa_folio")
        tr = self._tr("Traspaso del picking PK-1", segundos=0, sucursal=self.sucursal2)
        self._picking("PK-1", segundos=1)
        propio = self._picking("PK-1", sucursal=self.sucursal2, segundos=1)
        self.assertEqual(self._plan(), ({tr.pk: propio.pk}, []))

    def test_dos_altas_para_un_picking_quedan_en_null(self):
        tr1 = self._tr("Traspaso del picking PK-1", segundos=0)
        tr2 = self._tr("Traspaso del picking PK-1", segundos=1)
        self._picking("PK-1", segundos=2)
        self.assertEqual(self._plan(), ({}, sorted([tr1.pk, tr2.pk])))

    def test_entre_dos_altas_se_queda_la_de_evidencia_estructural(self):
        """La TR real del alta (``Picking.transferencia``) se liga; la que solo cae en
        la ventana de 60 s con el mismo texto se descarta."""
        real = self._tr("Traspaso del picking PK-1", segundos=0)
        falsa = self._tr("Traspaso del picking PK-1", segundos=1)
        picking = self._picking("PK-1", segundos=2, transferencia=real)
        self.assertEqual(self._plan(), ({real.pk: picking.pk}, [falsa.pk]))

    def test_alta_ya_ligada_descarta_la_falsa_en_la_ventana(self):
        """Una TR ya ligada por el código cuenta como evidencia estructural."""
        from wms.models import Transferencia

        real = self._tr("Traspaso del picking PK-1", segundos=0)
        falsa = self._tr("Traspaso del picking PK-1", segundos=1)
        picking = self._picking("PK-1", segundos=2)
        Transferencia.objects.filter(pk=real.pk).update(picking=picking)
        self.assertEqual(self._plan(), ({}, [falsa.pk]))

    def test_comando_es_idempotente_y_liga_tr_nuevas_sin_fk(self):
        """Tras la migración, el build anterior puede crear TR sin FK: el comando las
        liga, y una segunda corrida no cambia nada."""
        from io import StringIO

        from django.core.management import call_command

        from wms.models import Transferencia

        tr = self._tr("Traspaso del picking PK-1", segundos=0)
        picking = self._picking("PK-1", segundos=1)
        salida = StringIO()
        call_command("ligar_transferencias_picking", "--dry-run", stdout=salida)
        self.assertIn("TR ligadas: 1", salida.getvalue())
        self.assertIsNone(Transferencia.objects.get(pk=tr.pk).picking_id)

        call_command("ligar_transferencias_picking", stdout=StringIO())
        self.assertEqual(Transferencia.objects.get(pk=tr.pk).picking_id, picking.pk)
        antes = dict(Transferencia.objects.values_list("pk", "picking_id"))
        salida = StringIO()
        call_command("ligar_transferencias_picking", stdout=salida)
        self.assertIn("TR ligadas: 0", salida.getvalue())
        self.assertEqual(dict(Transferencia.objects.values_list("pk", "picking_id")), antes)

    def test_referencia_a_otro_picking_es_conflicto(self):
        tr = self._tr("Traspaso del picking PK-1", segundos=0)
        self._picking("PK-1", segundos=1)
        self._picking("PK-9", transferencia=tr)  # la FK dice otra cosa que el texto
        self.assertEqual(self._plan(), ({}, [tr.pk]))

    def test_tr_manual_no_se_toca(self):
        manual = self._tr("PRUEBA QA vaciar almacén", segundos=0)
        self._picking("PK-1", segundos=1, transferencia=manual)
        self.assertEqual(self._plan(), ({}, []))

    def test_ligar_transferencias_escribe_y_no_pisa(self):
        from django.apps import apps

        from wms.models import Transferencia

        tr = self._tr("Traspaso del picking PK-1", segundos=0)
        picking = self._picking("PK-1", segundos=1)
        ya_ligada = self._tr("Traspaso del picking PK-2", segundos=0)
        self._picking("PK-2", segundos=1)
        otro = self._picking("PK-3")
        Transferencia.objects.filter(pk=ya_ligada.pk).update(picking=otro)
        dudosa = self._tr("Traslado del picking PK-1", segundos=50)

        self.migracion.ligar_transferencias(apps, None)

        valores = dict(Transferencia.objects.values_list("pk", "picking_id"))
        self.assertEqual(valores[tr.pk], picking.pk)
        self.assertEqual(valores[ya_ligada.pk], otro.pk)
        self.assertIsNone(valores[dudosa.pk])

    def test_picking_es_de_solo_lectura_en_la_api(self):
        from wms.api.serializers import TransferenciaSerializer

        self.assertTrue(TransferenciaSerializer().fields["picking"].read_only)


class PickingListadoServidorTests(TestCase):
    """EC-921: ``?estado=``, ``?prioridad=``, ``?search=``, ``?ordering=`` y ``kpis/`` del
    listado de pickings (modo servidor de ``PickingView``, EC-915).

    Empresa A (superusuario, su empresa activa) con siete pickings de prioridad,
    estado, operador, pedido y líneas distintas; empresa B con uno solo, que no debe
    aparecer nunca.
    """

    URL = "/api/v1/wms/pickings/"
    KPIS = "/api/v1/wms/pickings/kpis/"

    @classmethod
    def setUpTestData(cls):
        from ventas.models import Pedido
        from wms.models import Picking

        cls.a = _documentos_wms("LA", superusuario=True)
        cls.b = _documentos_wms("LB")
        cls.user = cls.a["usuario"]
        # El picking del fixture: MEDIA, Pendiente, 0 líneas, operador sin nombre.
        cls.base = cls.a["picking"]

        def operador(codigo, nombre="", apellido=""):
            return Usuario.objects.create(
                username=f"op-{codigo}@example.com", email=f"op-{codigo}@example.com",
                first_name=nombre, last_name=apellido, empresa=cls.a["empresa"],
            )

        cls.zoe = operador("zoe", "Zoe", "Alvarez")
        cls.ana = operador("ana", "Ana", "Zamora")
        cls.sin_nombre = operador("anonimo")

        def pedido(folio):
            p = cls.a["pedido"]
            return Pedido.objects.create(
                empresa=p.empresa, sucursal=p.sucursal, cliente=p.cliente, moneda=p.moneda, folio=folio,
                estatus=3, persona_pagos="Pagos", correo_facturas="p@example.com", telefono_pagos="8100000000",
                forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
            )

        cls.pedido_z = pedido("P-ZZZ")
        cls.pedido_sin_folio = pedido(None)

        def picking(folio, prioridad, estado, total, completas, op, ped=None):
            return Picking.objects.create(
                folio=folio, empresa=cls.a["empresa"], sucursal=cls.a["sucursal"], pedido=ped or cls.a["pedido"],
                operador=op, almacen=cls.base.almacen, usuario=cls.user, prioridad=prioridad, estado=estado,
                total_lineas=total, total_lineas_completas=completas,
            )

        A, M, B = Picking.Prioridad.ALTA, Picking.Prioridad.MEDIA, Picking.Prioridad.BAJA
        E = Picking.Estado
        cls.alta1 = picking("SUR-001", A, E.COMPLETADO, 4, 4, cls.zoe, cls.pedido_z)
        cls.baja1 = picking("SUR-002", B, E.PARCIAL, 5, 2, cls.ana)
        cls.alta2 = picking("SUR-003", A, E.PARCIAL, 3, 1, cls.ana, cls.pedido_sin_folio)
        cls.media1 = picking("SUR-004", M, E.PENDIENTE, 6, 0, cls.zoe)
        cls.baja2 = picking("SUR-005", B, E.COMPLETADO, 2, 2, cls.sin_nombre)
        # Dato inconsistente: más líneas completas que totales; no debe restar.
        cls.raro = picking("SUR-006", M, E.CANCELADO, 1, 3, cls.sin_nombre)

    def setUp(self):
        self.api = _api_de(self.user)

    def _get(self, url, **params):
        resp = self.api.get(url, params)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def _ids(self, **params):
        return [fila["id"] for fila in self._get(self.URL, **params)]

    @staticmethod
    def _pks(*pickings):
        return [p.pk for p in pickings]

    def _por_defecto(self):
        from wms.models import Picking

        return list(
            Picking.objects.filter(empresa=self.a["empresa"]).order_by("-created_at", "-id").values_list("id", flat=True)
        )

    # --- Sin parámetros ----------------------------------------------------------

    def test_sin_parametros_responde_la_lista_completa_con_renglones(self):
        datos = self._get(self.URL)
        self.assertIsInstance(datos, list)
        self.assertEqual([f["id"] for f in datos], self._por_defecto())
        self.assertIn("picking_detalle", datos[0])
        self.assertIn("ordenes_trabajo", datos[0])

    def test_el_detalle_ignora_los_parametros_del_listado(self):
        url = f"{self.URL}{self.alta1.pk}/"
        limpio = self._get(url)
        con_params = self._get(url, search="no-coincide", estado="Pendiente", prioridad="BAJA", ordering="prioridad")
        self.assertEqual(con_params, limpio)
        self.assertEqual(self.api.get(url, {"estado": "Inexistente"}).status_code, 200)

    # --- Filtros -----------------------------------------------------------------

    def test_filtra_por_estado_uno_o_varios(self):
        self.assertCountEqual(self._ids(estado="Completado"), self._pks(self.alta1, self.baja2))
        self.assertCountEqual(
            self._ids(estado="Completado,Parcial"), self._pks(self.alta1, self.baja2, self.baja1, self.alta2)
        )
        self.assertEqual(self._ids(estado="En proceso"), [])

    def test_filtra_por_prioridad_uno_o_varios(self):
        self.assertCountEqual(self._ids(prioridad="ALTA"), self._pks(self.alta1, self.alta2))
        self.assertCountEqual(
            self._ids(prioridad="BAJA,MEDIA"), self._pks(self.baja1, self.baja2, self.media1, self.raro, self.base)
        )

    def test_estado_o_prioridad_inexistente_es_400(self):
        for params, campo in [
            ({"estado": "Terminado"}, "estado"),
            ({"estado": "Completado,completado"}, "estado"),
            ({"prioridad": "alta"}, "prioridad"),
            ({"prioridad": "URGENTE"}, "prioridad"),
            ({"prioridad": ","}, "prioridad"),
        ]:
            for url in (self.URL, self.KPIS):
                with self.subTest(url=url, **params):
                    resp = self.api.get(url, params)
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertIn(campo, resp.json())

    # --- Búsqueda ----------------------------------------------------------------

    def test_busca_por_folio_pedido_y_operador(self):
        casos = {
            "sur-003": [self.alta2],
            "P-ZZZ": [self.alta1],
            "zoe": [self.alta1, self.media1],
            "Ana Zamora": [self.baja1, self.alta2],
            # Sin nombre, la fila pinta el correo: se busca por él.
            "op-anonimo": [self.baja2, self.raro],
            # Con nombre, el correo no se pinta ni se busca.
            "op-zoe": [],
            "example.com": [self.base, self.baja2, self.raro],
        }
        for termino, esperados in casos.items():
            with self.subTest(search=termino):
                self.assertCountEqual(self._ids(search=termino), self._pks(*esperados))

    def test_la_busqueda_no_alcanza_otra_empresa(self):
        self.assertEqual(self._ids(search="PICK-LB"), [])
        self.assertEqual(self._ids(search="P-LB"), [])

    def test_busqueda_y_filtros_se_combinan(self):
        self.assertEqual(self._ids(search="ana", prioridad="ALTA"), self._pks(self.alta2))

    # --- Ordenamiento ------------------------------------------------------------

    def test_prioridad_ordena_por_urgencia_con_desempate_por_id(self):
        baja = sorted(self._pks(self.baja1, self.baja2))
        media = sorted(self._pks(self.base, self.media1, self.raro))
        alta = sorted(self._pks(self.alta1, self.alta2))
        self.assertEqual(self._ids(ordering="prioridad"), baja + media + alta)
        self.assertEqual(self._ids(ordering="-prioridad"), alta[::-1] + media[::-1] + baja[::-1])

    def test_operador_nombre_ordena_por_el_nombre_que_se_muestra(self):
        """El mismo texto que ``operador_nombre`` (nombre completo o, sin él, el correo),
        con el desempate por ``id``. El orden entre textos es el de la collation de la
        base, igual que cualquier otra columna de texto."""
        filas = self._get(self.URL, ordering="operador_nombre", resumen=1)
        claves = [(f["operador_nombre"], f["id"]) for f in filas]
        self.assertEqual(len({nombre for nombre, _ in claves}), 4)
        # Agrupados por nombre y, dentro de cada nombre, por id ascendente.
        for nombre in {n for n, _ in claves}:
            ids = [pk for n, pk in claves if n == nombre]
            self.assertEqual(ids, sorted(ids))
            posiciones = [i for i, (n, _) in enumerate(claves) if n == nombre]
            self.assertEqual(posiciones, list(range(posiciones[0], posiciones[0] + len(posiciones))))
        desc = self._get(self.URL, ordering="-operador_nombre", resumen=1)
        self.assertEqual([f["operador_nombre"] for f in desc], [n for n, _ in claves][::-1])
        self.assertEqual([f["id"] for f in desc], [pk for _, pk in claves][::-1])

    def test_pedido_folio_ordena_con_los_sin_folio_al_final(self):
        asc = self._ids(ordering="pedido_folio")
        desc = self._ids(ordering="-pedido_folio")
        self.assertEqual(asc[-1], self.alta2.pk)
        self.assertEqual(desc[-1], self.alta2.pk)
        self.assertEqual(desc[0], self.alta1.pk)  # P-ZZZ

    def test_columnas_simples_y_campo_fuera_de_la_lista(self):
        self.assertEqual(
            self._ids(ordering="folio"),
            self._pks(self.base, self.alta1, self.baja1, self.alta2, self.media1, self.baja2, self.raro),
        )
        self.assertEqual(self._ids(ordering="-total_lineas")[0], self.media1.pk)
        self.assertEqual(self._ids(ordering="estado,folio")[:2], self._pks(self.raro, self.alta1))
        for invalido in ("observaciones", "almacen_nombre", "operador__password"):
            with self.subTest(ordering=invalido):
                self.assertEqual(self._ids(ordering=invalido), self._por_defecto())

    # --- Paginación y resumen ----------------------------------------------------

    def test_filtros_busqueda_y_orden_con_resumen_y_pagina(self):
        params = {"prioridad": "ALTA,BAJA", "ordering": "-prioridad", "resumen": 1, "limit": 2, "offset": 1}
        datos = self._get(self.URL, **params)
        completos = self._ids(prioridad="ALTA,BAJA", ordering="-prioridad")
        self.assertEqual(datos["count"], 4)
        self.assertEqual([f["id"] for f in datos["results"]], completos[1:3])
        self.assertNotIn("picking_detalle", datos["results"][0])
        self.assertNotIn("ordenes_trabajo", datos["results"][0])
        self.assertEqual(self._get(self.URL, search="zoe", resumen=1, limit=1)["count"], 2)

    # --- KPIs --------------------------------------------------------------------

    @staticmethod
    def _kpis_del_front(filas):
        """``computePickingKpis`` del front sobre las filas del listado."""
        por_prioridad = {"ALTA": 0, "MEDIA": 0, "BAJA": 0}
        lineas = 0
        for f in filas:
            lineas += max(0, f["total_lineas"] - f["total_lineas_completas"])
            if f["prioridad"] in por_prioridad:
                por_prioridad[f["prioridad"]] += 1
        return {"total": len(filas), "lineas_por_surtir": lineas, "por_prioridad": por_prioridad}

    @staticmethod
    def _plano(kpis):
        return {
            "total": kpis["total"],
            "lineas_por_surtir": kpis["lineas_por_surtir"],
            "por_prioridad": {b["prioridad"]: b["total"] for b in kpis["por_prioridad"]},
        }

    def test_kpis_igual_que_el_front_sobre_el_listado_filtrado(self):
        for params in ({}, {"estado": "Parcial,Completado"}, {"prioridad": "MEDIA"}, {"search": "ana"},
                       {"search": "sin-coincidencias"}, {"search": "zoe", "estado": "Pendiente"}):
            with self.subTest(**params):
                kpis = self._get(self.KPIS, **params)
                self.assertEqual(self._plano(kpis), self._kpis_del_front(self._get(self.URL, **params)))
                self.assertEqual(kpis["total"], self._get(self.URL, limit=1, **params)["count"])

    def test_kpis_sin_filtros(self):
        kpis = self._get(self.KPIS)
        self.assertIn("generado_en", kpis)
        self.assertEqual(kpis["total"], 7)
        # 0 (fixture) + 0 + 3 + 2 + 6 + 0 + 0: el inconsistente (1 de 3) no resta.
        self.assertEqual(kpis["lineas_por_surtir"], 11)
        self.assertEqual(kpis["por_prioridad"], [
            {"prioridad": "ALTA", "prioridad_label": "Alta", "total": 2},
            {"prioridad": "MEDIA", "prioridad_label": "Media", "total": 3},
            {"prioridad": "BAJA", "prioridad_label": "Baja", "total": 2},
        ])

    def test_kpis_prioridad_fuera_del_catalogo_cuenta_solo_en_total(self):
        from wms.models import Picking

        Picking.objects.filter(pk=self.raro.pk).update(prioridad="URGENTE")
        kpis = self._plano(self._get(self.KPIS))
        self.assertEqual(kpis, self._kpis_del_front(self._get(self.URL)))
        self.assertEqual(kpis["total"], 7)
        self.assertEqual(sum(kpis["por_prioridad"].values()), 6)

    def test_kpis_ignoran_pagina_y_orden(self):
        self.assertEqual(
            self._plano(self._get(self.KPIS, prioridad="ALTA,BAJA", limit=1, offset=1, ordering="-operador_nombre")),
            self._plano(self._get(self.KPIS, prioridad="ALTA,BAJA")),
        )

    def test_kpis_en_una_consulta(self):
        with self.assertNumQueries(1):
            resp = self.api.get(self.KPIS, {"search": "zoe", "estado": "Completado,Pendiente", "ordering": "-prioridad"})
        self.assertEqual(resp.status_code, 200, resp.content)

    def test_kpis_y_listado_acotados_a_la_empresa_activa(self):
        self.assertEqual(self._get(self.KPIS, search="LB")["total"], 0)
        admin_b = _api_de(self.b["usuario"])
        self.assertEqual(admin_b.get(self.KPIS).json()["total"], 1)
        self.assertEqual(admin_b.get(self.KPIS, {"search": "SUR"}).json()["total"], 0)
        self.assertEqual(admin_b.get(self.URL, {"search": "SUR"}).json(), [])

    def test_superusuario_sigue_a_su_empresa_activa(self):
        Usuario.objects.filter(pk=self.user.pk).update(empresa=self.b["empresa"])
        api = _api_de(Usuario.objects.get(pk=self.user.pk))
        self.assertEqual(api.get(self.KPIS).json()["total"], 1)
        self.assertEqual([f["id"] for f in api.get(self.URL, {"prioridad": "MEDIA"}).json()], [self.b["picking"].pk])

    def test_sin_empresa_kpis_en_cero_y_listado_vacio(self):
        Usuario.objects.filter(pk=self.user.pk).update(empresa=None)
        api = _api_de(Usuario.objects.get(pk=self.user.pk))
        self.assertEqual(api.get(self.URL, {"prioridad": "ALTA"}).json(), [])
        kpis = api.get(self.KPIS).json()
        self.assertEqual((kpis["total"], kpis["lineas_por_surtir"]), (0, 0))
        self.assertEqual([b["total"] for b in kpis["por_prioridad"]], [0, 0, 0])

    def test_kpis_requieren_sesion(self):
        self.assertIn(APIClient().get(self.KPIS).status_code, (401, 403))

    # --- Usuario sin admin: sólo sus sucursales -----------------------------------

    def _otra_sucursal_con_picking(self):
        """Una segunda sucursal de la empresa A con un picking ALTA que, por folio,
        pedido y operador, coincidiría con los filtros y la búsqueda de las pruebas."""
        from wms.models import Picking

        otra = Sucursal.objects.create(empresa=self.a["empresa"], codigo="SLA2", nombre="Sucursal LA2")
        return Picking.objects.create(
            folio="SUR-900", empresa=self.a["empresa"], sucursal=otra, pedido=self.pedido_z, operador=self.zoe,
            almacen=self.base.almacen, usuario=self.user, prioridad=Picking.Prioridad.ALTA,
            estado=Picking.Estado.PARCIAL, total_lineas=50, total_lineas_completas=0,
        )

    def _usuario_de_sucursal(self):
        return Usuario.objects.create(
            username="wms-sucursal-la@example.com", email="wms-sucursal-la@example.com",
            empresa=self.a["empresa"], sucursal_default=self.a["sucursal"],
        )

    def test_usuario_de_sucursal_no_ve_otras_sucursales_ni_empresas(self):
        ajeno = self._otra_sucursal_con_picking()
        api = _api_de(self._usuario_de_sucursal())
        propios = [self.base, self.alta1, self.baja1, self.alta2, self.media1, self.baja2, self.raro]
        for params, esperados in [
            ({}, propios),
            ({"prioridad": "ALTA"}, [self.alta1, self.alta2]),
            ({"estado": "Parcial"}, [self.baja1, self.alta2]),
            ({"search": "zoe"}, [self.alta1, self.media1]),
            ({"search": "SUR-900"}, []),
            ({"search": "PICK-LB"}, []),
            ({"search": "P-ZZZ", "prioridad": "ALTA", "estado": "Parcial,Completado"}, [self.alta1]),
        ]:
            with self.subTest(**params):
                filas = api.get(self.URL, params).json()
                ids = [f["id"] for f in filas]
                self.assertCountEqual(ids, self._pks(*esperados))
                self.assertNotIn(ajeno.pk, ids)
                pagina = api.get(self.URL, {**params, "limit": 2, "resumen": 1}).json()
                self.assertEqual(pagina["count"], len(esperados))
                kpis = api.get(self.KPIS, params).json()
                self.assertEqual(self._plano(kpis), self._kpis_del_front(filas))

    def test_kpis_de_usuario_de_sucursal_sin_totales_de_otra_sucursal(self):
        self._otra_sucursal_con_picking()
        kpis = _api_de(self._usuario_de_sucursal()).get(self.KPIS, {"prioridad": "ALTA"}).json()
        # Sólo SUR-001 (0 pendientes) y SUR-003 (2): el ALTA de la otra sucursal (50) no cuenta.
        self.assertEqual((kpis["total"], kpis["lineas_por_surtir"]), (2, 2))
        # El superusuario sí lo ve: es de su empresa activa.
        self.assertEqual(self._get(self.KPIS, prioridad="ALTA")["total"], 3)

    def test_usuario_de_sucursal_kpis_en_una_consulta(self):
        api = _api_de(self._usuario_de_sucursal())
        with self.assertNumQueries(1):
            resp = api.get(self.KPIS, {"search": "zoe", "estado": "Completado,Pendiente"})
        self.assertEqual(resp.status_code, 200, resp.content)

    # --- trasladar ignora los parámetros del listado ------------------------------

    def test_trasladar_ignora_busqueda_y_filtros_del_listado(self):
        """``trasladar`` resuelve el picking con ``get_object()`` (filter backends
        incluidos): un ``?search=`` o un filtro que no coincide no lo vuelven 404. El
        mismo almacén responde el 400 de negocio sin mover nada."""
        url = f"{self.URL}{self.alta1.pk}/trasladar/"
        cuerpo = {"almacen": self.alta1.almacen_id}
        limpio = self.api.post(url, cuerpo, format="json")
        self.assertEqual(limpio.status_code, 400, limpio.content)
        self.assertIn("almacen", limpio.json())
        for params in ("search=no-coincide", "estado=Pendiente&prioridad=BAJA", "estado=Inexistente",
                       "search=x&ordering=-prioridad"):
            with self.subTest(params=params):
                resp = self.api.post(f"{url}?{params}", cuerpo, format="json")
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(resp.json(), limpio.json())


class CancelacionesEC949Tests(TestCase):
    """EC-949: quién canceló (``cancelado_por_nombre``), enlace original ↔ reversa de
    TR y la cadena de TR de un picking en ``revertir/`` (sólo la última, y el picking
    queda en el almacén donde quedan las prendas)."""

    URL_TR = "/api/v1/wms/transferencias/"
    URL_PICKINGS = "/api/v1/wms/pickings/"
    URL_PACKINGS = "/api/v1/wms/packings/"
    URL_DESPACHOS = "/api/v1/wms/despachos/"

    @classmethod
    def setUpTestData(cls):
        from catalogo.models import Talla
        from inventarios.models import Almacen, Existencia
        from nucleo.models import Moneda, SerieFolio
        from terceros.models import Cliente
        from ventas.models import Pedido, PedidoDetalle, PedidoDetalleTalla

        cls.empresa = Empresa.objects.create(codigo="ec949", razon_social="EC949 SA")
        cls.otra_empresa = Empresa.objects.create(codigo="ec949-x", razon_social="Otra SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTZ", nombre="Matriz")
        cls.admin = Usuario.objects.create(
            username="ec949-admin", email="ec949-admin@example.com", first_name="Ana", last_name="López",
            empresa=cls.empresa, sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        # Sin nombre: ``cancelado_por_nombre`` cae al correo.
        cls.sin_nombre = Usuario.objects.create(
            username="ec949-sn", email="ec949-sn@example.com",
            empresa=cls.empresa, sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.intruso = Usuario.objects.create(
            username="ec949-x", email="ec949-x@example.com", empresa=cls.otra_empresa, is_admin_empresa=True,
        )
        for tipo, prefijo in (("Picking", "PK"), ("Transferencia", "TR")):
            SerieFolio.objects.create(
                empresa=cls.empresa, sucursal=cls.sucursal, tipo_documento=tipo, serie="A", prefijo=prefijo,
            )
        kw = dict(empresa=cls.empresa, sucursal=cls.sucursal, permite_salida=True, permite_entrada=True)
        cls.terminado = Almacen.objects.create(codigo="PT", nombre="Terminado", **kw)
        cls.bordados = Almacen.objects.create(codigo="BOR", nombre="Bordados", **kw)
        cls.apartados = Almacen.objects.create(codigo="APA", nombre="Apartados", **kw)
        cls.producto = Producto.objects.create(
            tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera", codigo="EC949"
        )
        # Bordados ya tiene piezas del mismo SKU que no son del picking: sin la regla de
        # la cadena, revertir el alta se las llevaría en vez de fallar por inventario.
        Existencia.objects.create(producto=cls.producto, almacen=cls.terminado, stock=10, cantidad=Decimal("10"))
        Existencia.objects.create(producto=cls.producto, almacen=cls.bordados, stock=10, cantidad=Decimal("10"))
        moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cliente = Cliente.objects.create(empresa=cls.empresa, nombre="Cliente")
        cls.pedido = Pedido.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, cliente=cliente, moneda=moneda, folio="P-949",
            estatus=3, programacion_conf={"programaciones": [{"destino": "APARTADO", "cantidad": 4}]},
            persona_pagos="Pagos", correo_facturas="ec949@example.com", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
        )
        detalle = PedidoDetalle.objects.create(pedido=cls.pedido, producto=cls.producto)
        cls.talla_row = PedidoDetalleTalla.objects.create(
            pedido_detalle=detalle, talla=Talla.objects.create(nombre="EC949-M"), cantidad=4
        )

    def _api(self, user=None):
        api = APIClient()
        api.force_authenticate(user or self.admin)
        return api

    def _filas(self, resp):
        self.assertEqual(resp.status_code, 200, resp.content)
        datos = resp.json()
        return datos.get("results", datos) if isinstance(datos, dict) else datos

    def _existencias(self):
        from inventarios.models import Existencia
        return {
            almacen.pk: sum(
                (e.cantidad for e in Existencia.objects.filter(producto=self.producto, almacen=almacen)),
                Decimal("0"),
            )
            for almacen in (self.terminado, self.bordados, self.apartados)
        }

    def _alta(self):
        """Picking real: el alta crea la TR terminado → bordados (4 piezas)."""
        from wms.models import Picking
        resp = self._api().post(self.URL_PICKINGS, {
            "pedido": self.pedido.pk, "operador": self.admin.pk,
            "almacen": self.terminado.pk, "almacen_destino": self.bordados.pk,
            "picking_detalle": [{"pedido_detalle_talla": self.talla_row.pk, "cantidad_asignada": "4"}],
        }, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        return Picking.objects.get(pk=resp.json()["id"])

    def _trasladar(self, picking, almacen):
        resp = self._api().post(
            f"{self.URL_PICKINGS}{picking.pk}/trasladar/", {"almacen": almacen.pk}, format="json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)

    def _cancelar(self, url, doc_id, user=None):
        return self._api(user).post(f"{url}{doc_id}/cancelar/", {"motivo": "Prueba EC-949"}, format="json")

    def _revertir(self, tr, user=None):
        return self._api(user).post(f"{self.URL_TR}{tr.pk}/revertir/", {"motivo": "Prueba EC-949"}, format="json")

    def _cancelado_sin_retorno(self, picking):
        """Picking cancelado como antes del retorno automático: líneas y picking
        cancelados, sus TR vivas y las prendas donde quedaron. Son los pickings ya
        cancelados que todavía se resuelven con ``revertir/``."""
        from django.utils import timezone

        from wms.models import Picking, PickingDetalle

        PickingDetalle.objects.filter(picking=picking).update(estado=PickingDetalle.EstadoLinea.CANCELADA)
        Picking.objects.filter(pk=picking.pk).update(
            estado=Picking.Estado.CANCELADO, motivo_cancelacion="Antes del retorno",
            fecha_cancelacion=timezone.now(), cancelado_por=self.admin,
        )

    def _almacen_actual(self, picking):
        """``(almacen_actual del detalle, almacenes cuyo ?almacen_actual= lo lista)``."""
        detalle = self._api().get(f"{self.URL_PICKINGS}{picking.pk}/").json()
        en_filtro = {
            almacen.pk for almacen in (self.terminado, self.bordados, self.apartados)
            if picking.pk in {f["id"] for f in self._filas(
                self._api().get(f"{self.URL_PICKINGS}?resumen=1&almacen_actual={almacen.pk}")
            )}
        }
        return detalle["almacen_actual"], en_filtro

    def _tr_manual(self, origen, destino, cantidad="1"):
        from wms.services.transferencia_service import TransferenciaService
        return TransferenciaService.handle_store(
            {"almacen_origen": origen, "almacen_destino": destino, "observaciones": "Manual EC-949",
             "transferencia_detalle": [{"producto": self.producto, "cantidad": Decimal(cantidad)}]},
            self.admin,
        )

    def _picking_orm(self, folio, cancelado_por=None):
        from django.utils import timezone

        from wms.models import Picking
        cancelacion = {
            "estado": Picking.Estado.CANCELADO, "cancelado_por": cancelado_por,
            "fecha_cancelacion": timezone.now(), "motivo_cancelacion": "x",
        } if cancelado_por else {}
        return Picking.objects.create(
            folio=folio, empresa=self.empresa, sucursal=self.sucursal, pedido=self.pedido, operador=self.admin,
            almacen=self.terminado, usuario=self.admin, **cancelacion,
        )

    def _packing_orm(self, folio, picking, cancelado_por=None):
        from wms.models import Estado, Packing
        cancelacion = {"estado": Estado.CANCELADO, "cancelado_por": cancelado_por} if cancelado_por else {}
        return Packing.objects.create(
            folio=folio, empresa=self.empresa, sucursal=self.sucursal, pedido=self.pedido, picking=picking,
            operador=self.admin, usuario=self.admin, **cancelacion,
        )

    def _despacho_orm(self, packing, cancelado_por=None):
        from wms.models import Despacho
        cancelacion = {"estado": Despacho.Estado.CANCELADO, "cancelado_por": cancelado_por} if cancelado_por else {}
        return Despacho.objects.create(packing=packing, usuario=self.admin, **cancelacion)

    # --- cancelado_por / cancelado_por_nombre ------------------------------------

    def test_cancelado_por_nombre_en_listado_y_detalle_de_los_cuatro(self):
        picking = self._picking_orm("PK-949-A")
        vivo = self._picking_orm("PK-949-B")
        packing = self._packing_orm("PACK-949-A", picking)
        packing_vivo = self._packing_orm("PACK-949-B", vivo)
        despacho = self._despacho_orm(packing)
        despacho_vivo = self._despacho_orm(packing_vivo)
        # La viva primero: una TR posterior al mismo destino bloquearía la reversa
        # (movimientos ajenos, ``_movimientos_ajenos_posteriores``).
        tr_viva = self._tr_manual(self.terminado, self.bordados)
        tr = self._tr_manual(self.terminado, self.bordados)

        # De atrás hacia adelante, por la API: un admin con nombre y otro sin nombre.
        self.assertEqual(self._cancelar(self.URL_DESPACHOS, despacho.pk).status_code, 200)
        self.assertEqual(self._cancelar(self.URL_PACKINGS, packing.pk, self.sin_nombre).status_code, 200)
        resp = self._cancelar(self.URL_PICKINGS, picking.pk)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["cancelado_por_nombre"], "Ana López")
        resp = self._revertir(tr, self.sin_nombre)
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(resp.json()["original"]["cancelado_por_nombre"], "ec949-sn@example.com")

        casos = (
            (self.URL_DESPACHOS, despacho.pk, despacho_vivo.pk, self.admin, "Ana López", ""),
            (self.URL_PACKINGS, packing.pk, packing_vivo.pk, self.sin_nombre, "ec949-sn@example.com", ""),
            (self.URL_PICKINGS, picking.pk, vivo.pk, self.admin, "Ana López", ""),
            (self.URL_PICKINGS, picking.pk, vivo.pk, self.admin, "Ana López", "?resumen=1"),
            (self.URL_TR, tr.pk, tr_viva.pk, self.sin_nombre, "ec949-sn@example.com", ""),
        )
        for url, cancelado, vivo_id, usuario, nombre, params in casos:
            with self.subTest(url=url, params=params):
                filas = {f["id"]: f for f in self._filas(self._api().get(f"{url}{params}"))}
                detalle = self._api().get(f"{url}{cancelado}/").json()
                for fila in (filas[cancelado], detalle):
                    self.assertEqual((fila["cancelado_por"], fila["cancelado_por_nombre"]), (usuario.pk, nombre))
                self.assertEqual(
                    (filas[vivo_id]["cancelado_por"], filas[vivo_id]["cancelado_por_nombre"]), (None, None)
                )

    def test_listados_no_suman_consultas_por_documento_cancelado(self):
        """Cada documento lo canceló otro usuario: si ``cancelado_por``/``reversa``/
        ``reversa_de`` no viajaran en el ``select_related``, cada fila sumaría consultas."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from wms.models import Transferencia

        def sembrar(n):
            quien = Usuario.objects.create(
                username=f"ec949-u{n}", email=f"ec949-u{n}@example.com", first_name=f"U{n}",
                empresa=self.empresa, sucursal_default=self.sucursal,
            )
            picking = self._picking_orm(f"PK-949-Q{n}", cancelado_por=quien)
            packing = self._packing_orm(f"PACK-949-Q{n}", picking, cancelado_por=quien)
            self._despacho_orm(packing, cancelado_por=quien)
            original = self._tr_manual(self.terminado, self.bordados)
            reversa = self._tr_manual(self.bordados, self.terminado)
            Transferencia.objects.filter(pk=original.pk).update(
                status=Transferencia.TransferenciaStatus.CANCELADA, cancelado_por=quien
            )
            Transferencia.objects.filter(pk=reversa.pk).update(reversa_de=original)

        urls = (self.URL_TR, self.URL_PICKINGS, f"{self.URL_PICKINGS}?resumen=1", self.URL_PACKINGS,
                self.URL_DESPACHOS)

        def contar():
            cuentas = {}
            for url in urls:
                with CaptureQueriesContext(connection) as consultas:
                    self._filas(self._api().get(url))
                cuentas[url] = len(consultas)
            return cuentas

        sembrar(1)
        pocas = contar()
        for n in range(2, 5):
            sembrar(n)
        muchas = contar()
        self.assertEqual(muchas, pocas)

    # --- enlace original ↔ reversa -------------------------------------------------

    def test_reversa_y_reversa_de_con_folio(self):
        # La intacta primero: una TR posterior al mismo destino bloquearía la reversa.
        intacta = self._tr_manual(self.terminado, self.bordados)
        original = self._tr_manual(self.terminado, self.bordados)
        resp = self._revertir(original)
        self.assertEqual(resp.status_code, 201, resp.content)
        reversa_id, reversa_folio = resp.json()["reversa"]["id"], resp.json()["reversa"]["folio"]
        self.assertEqual(
            (resp.json()["original"]["reversa"], resp.json()["original"]["reversa_folio"]),
            (reversa_id, reversa_folio),
        )
        self.assertEqual(
            (resp.json()["reversa"]["reversa_de"], resp.json()["reversa"]["reversa_de_folio"]),
            (original.pk, original.folio),
        )
        filas = {f["id"]: f for f in self._filas(self._api().get(self.URL_TR))}
        campos = ("reversa", "reversa_folio", "reversa_de", "reversa_de_folio")
        esperado = {
            original.pk: (reversa_id, reversa_folio, None, None),
            reversa_id: (None, None, original.pk, original.folio),
            intacta.pk: (None, None, None, None),
        }
        for tr_id, valores in esperado.items():
            with self.subTest(tr=tr_id):
                detalle = self._api().get(f"{self.URL_TR}{tr_id}/").json()
                for fila in (filas[tr_id], detalle):
                    self.assertEqual(tuple(fila[c] for c in campos), valores)

    # --- cadena de TR del picking y almacen_actual ---------------------------------

    def test_cadena_solo_revierte_la_ultima_y_el_picking_queda_donde_quedan_las_prendas(self):
        from auditoria.models import AuditoriaEvento
        from wms.models import Transferencia

        picking = self._alta()
        alta = picking.transferencia
        self.assertEqual(self._almacen_actual(picking), (self.bordados.pk, {self.bordados.pk}))
        self._trasladar(picking, self.apartados)
        picking.refresh_from_db()
        traslado = picking.transferencia
        self.assertEqual((alta.picking_id, traslado.picking_id), (picking.pk, picking.pk))
        self.assertEqual(self._almacen_actual(picking), (self.apartados.pk, {self.apartados.pk}))
        self._cancelado_sin_retorno(picking)

        # La TR vieja no se revierte: hay un traslado posterior vivo. Bordados tiene
        # piezas ajenas del mismo SKU, así que el 400 es de la regla, no de inventario.
        antes = self._existencias()
        resp = self._revertir(alta)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"transferencia": (
            f"Sólo se revierte la última TR del picking {picking.folio}. Revierte primero {traslado.folio}."
        )})
        self.assertEqual(self._existencias(), antes)
        self.assertEqual(Transferencia.objects.get(pk=alta.pk).status, Transferencia.TransferenciaStatus.COMPLETADA)

        # El traslado sí: las prendas vuelven a bordados y el picking con ellas.
        self.assertEqual(self._revertir(traslado).status_code, 201)
        self.assertEqual(self._almacen_actual(picking), (self.bordados.pk, {self.bordados.pk}))
        evento = AuditoriaEvento.objects.get(tabla="transferencias", id_registro=str(traslado.pk), accion="CANCELAR")
        self.assertEqual(
            (evento.antes_json["picking_almacen_id"], evento.despues_json["picking_almacen_id"]),
            (self.apartados.pk, self.bordados.pk),
        )

        # Ya es la última viva (la reversa no cuenta): ahora sí el alta.
        self.assertEqual(self._revertir(alta).status_code, 201)
        self.assertEqual(self._almacen_actual(picking), (self.terminado.pk, {self.terminado.pk}))
        picking.refresh_from_db()
        # ``almacen_destino`` y ``transferencia`` se conservan.
        self.assertEqual((picking.almacen_destino_id, picking.transferencia_id), (None, traslado.pk))
        self.assertEqual(self._existencias(), {
            self.terminado.pk: Decimal("10"), self.bordados.pk: Decimal("10"), self.apartados.pk: Decimal("0"),
        })

    def test_alta_sin_traslado_revierte_y_vuelve_al_origen(self):
        picking = self._alta()
        self._cancelado_sin_retorno(picking)
        self.assertEqual(self._revertir(picking.transferencia).status_code, 201)
        self.assertEqual(self._almacen_actual(picking), (self.terminado.pk, {self.terminado.pk}))
        picking.refresh_from_db()
        self.assertEqual(picking.almacen_destino_id, self.bordados.pk)

    def test_tr_sin_fk_al_picking_se_resuelve_por_picking_transferencia(self):
        """TR sin ``Transferencia.picking`` (anteriores a EC-916): el picking sale de
        ``Picking.transferencia`` y aplican sus reglas (vivo → 400; cancelado → revierte)."""
        from wms.models import Transferencia

        picking = self._alta()
        alta = picking.transferencia
        Transferencia.objects.filter(pk=alta.pk).update(picking=None)
        resp = self._revertir(alta)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("picking vivo", resp.json()["transferencia"])
        self._cancelado_sin_retorno(picking)
        self.assertEqual(self._revertir(alta).status_code, 201)
        self.assertEqual(self._almacen_actual(picking), (self.terminado.pk, {self.terminado.pk}))

    def _cancelado_con_traslado(self):
        """``(picking cancelado sin retorno, TR del alta, TR del traslado)``."""
        picking = self._alta()
        alta = picking.transferencia
        self._trasladar(picking, self.apartados)
        picking.refresh_from_db()
        self._cancelado_sin_retorno(picking)
        return picking, alta, picking.transferencia

    def test_cadena_cuenta_el_traslado_sin_fk_al_picking(self):
        """El traslado sin ``Transferencia.picking`` sigue siendo la última TR (es la
        ``Picking.transferencia``): el alta no se revierte antes."""
        from wms.models import Transferencia

        picking, alta, traslado = self._cancelado_con_traslado()
        Transferencia.objects.filter(pk=traslado.pk).update(picking=None)
        resp = self._revertir(alta)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"transferencia": (
            f"Sólo se revierte la última TR del picking {picking.folio}. Revierte primero {traslado.folio}."
        )})

    def _movimiento_en_apartados(self, tipo, cantidad, despacho=None):
        from inventarios.models import MovimientoInventario, MovimientoInventarioDetalle
        mov = MovimientoInventario.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pedido=self.pedido, despacho=despacho,
            tipo_movimiento=tipo, usuario=self.admin,
        )
        MovimientoInventarioDetalle.objects.create(
            movimiento_inventario=mov, producto=self.producto, almacen=self.apartados, cantidad=Decimal(cantidad),
        )
        return mov

    def test_despacho_cancelado_del_picking_no_bloquea_la_reversa(self):
        """#1362: la salida del despacho del propio picking y el reintegro de su
        cancelación se compensan; no son movimientos ajenos y la reversa del traslado
        procede (antes, 400 tras cancelar despacho, packing y picking)."""
        from inventarios.models import TipoMovimiento
        from wms.models import Despacho

        picking = self._alta()
        self._trasladar(picking, self.apartados)
        picking.refresh_from_db()
        traslado = picking.transferencia
        packing = self._packing_orm("PACK-949-1362", picking)
        despacho = self._despacho_orm(packing)
        # Lo que dejan el alta del despacho (SALIDA) y su cancelación (ENTRADA).
        self._movimiento_en_apartados(TipoMovimiento.SALIDA, "4", despacho)
        self._movimiento_en_apartados(TipoMovimiento.ENTRADA, "4", despacho)
        Despacho.objects.filter(pk=despacho.pk).update(estado=Despacho.Estado.CANCELADO)
        self.assertEqual(self._cancelar(self.URL_PACKINGS, packing.pk).status_code, 200)
        self._cancelado_sin_retorno(picking)

        resp = self._revertir(traslado)
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(self._existencias(), {
            self.terminado.pk: Decimal("6"), self.bordados.pk: Decimal("14"), self.apartados.pk: Decimal("0"),
        })

    def test_salida_manual_posterior_si_bloquea_la_reversa(self):
        """#1362: lo que no es de la cadena del picking —aquí, una salida manual del
        mismo SKU en el destino— sí bloquea la reversa."""
        from inventarios.models import TipoMovimiento

        _picking, _alta, traslado = self._cancelado_con_traslado()
        mov = self._movimiento_en_apartados(TipoMovimiento.SALIDA, "1")
        resp = self._revertir(traslado)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn(f"el movimiento salida #{mov.pk}", resp.json()["transferencia"])

    def test_tr_ligada_entre_la_lectura_y_el_lock_responde_400(self):
        from wms.models import Transferencia
        from wms.services import cancelacion_service

        picking, _alta, traslado = self._cancelado_con_traslado()
        # Fuera del lock resuelve el picking; bajo lock, otro (otro proceso la cambió).
        with patch.object(cancelacion_service, "_picking_id_de", side_effect=[picking.pk, None]):
            resp = self._revertir(traslado)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"transferencia": "La TR cambió mientras se revertía. Intenta de nuevo."})
        self.assertEqual(
            Transferencia.objects.get(pk=traslado.pk).status, Transferencia.TransferenciaStatus.COMPLETADA
        )

    def test_picking_borrado_antes_del_lock_responde_400(self):
        from wms.models import Picking, Transferencia
        from wms.services import cancelacion_service

        picking, _alta, traslado = self._cancelado_con_traslado()
        inexistente = Picking.objects.order_by("-pk").values_list("pk", flat=True).first() + 1000
        # Fuera del lock resuelve un picking que ya no existe cuando se bloquea.
        with patch.object(cancelacion_service, "_picking_id_de", side_effect=[inexistente]):
            resp = self._revertir(traslado)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"transferencia": "La TR cambió mientras se revertía. Intenta de nuevo."})
        self.assertEqual(
            Transferencia.objects.get(pk=traslado.pk).status, Transferencia.TransferenciaStatus.COMPLETADA
        )

    def test_alta_sin_fk_de_picking_trasladado_no_se_revierte_como_manual(self):
        """Alta y traslado sin ``Transferencia.picking`` y ``Picking.transferencia`` = el
        traslado: el alta no resuelve picking, pero su texto dice que es de uno → 400."""
        from wms.models import Transferencia

        picking = self._alta()
        alta = picking.transferencia
        self._trasladar(picking, self.apartados)
        picking.refresh_from_db()
        traslado = picking.transferencia
        Transferencia.objects.filter(pk__in=[alta.pk, traslado.pk]).update(picking=None)
        self._cancelado_sin_retorno(picking)
        antes = self._existencias()
        resp = self._revertir(alta)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"transferencia": (
            f"La TR {alta.folio} es de un picking pero no está ligada a él. "
            "No se puede revertir hasta ligarla a su picking."
        )})
        self.assertEqual(self._existencias(), antes)
        self.assertEqual(Transferencia.objects.get(pk=alta.pk).status, Transferencia.TransferenciaStatus.COMPLETADA)

    def test_tr_manual_no_tiene_regla_de_cadena(self):
        """Una TR manual posterior no la bloquea (no hay cadena); sí la regla de
        movimientos ajenos en su destino, como a cualquier TR."""
        vieja = self._tr_manual(self.terminado, self.bordados)
        self._tr_manual(self.terminado, self.apartados)  # posterior, a otro destino
        resp = self._revertir(vieja)
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(resp.json()["original"]["status"], "CANCELADA")

        otra = self._tr_manual(self.terminado, self.bordados)
        self._tr_manual(self.terminado, self.bordados)  # entra al mismo destino después
        resp = self._revertir(otra)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("movimientos ajenos", resp.json()["transferencia"])

    def test_tr_ajena_ya_revertida_no_bloquea(self):
        """#1531: una TR ajena posterior ya revertida y su reversa suman cero en el
        destino; no bloquean la reversa de una TR anterior."""
        vieja = self._tr_manual(self.terminado, self.bordados)
        ajena = self._tr_manual(self.terminado, self.bordados)
        self.assertEqual(self._revertir(ajena).status_code, 201)
        resp = self._revertir(vieja)
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(resp.json()["original"]["status"], "CANCELADA")

    def test_reversa_de_tr_anterior_si_bloquea(self):
        """#1531: la reversa de una TR anterior movió piezas del destino después; cuenta."""
        from wms.models import Transferencia
        anterior = self._tr_manual(self.terminado, self.bordados)
        tr = self._tr_manual(self.terminado, self.bordados)
        rev = self._tr_manual(self.bordados, self.terminado)
        Transferencia.objects.filter(pk=rev.pk).update(reversa_de=anterior)
        Transferencia.objects.filter(pk=anterior.pk).update(status=Transferencia.TransferenciaStatus.CANCELADA)
        resp = self._revertir(tr)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("movimientos ajenos", resp.json()["transferencia"])

    def test_otra_empresa_recibe_404_en_los_cuatro(self):
        picking = self._picking_orm("PK-949-Z")
        packing = self._packing_orm("PACK-949-Z", picking)
        despacho = self._despacho_orm(packing)
        tr = self._tr_manual(self.terminado, self.bordados)
        for url, doc_id in ((self.URL_DESPACHOS, despacho.pk), (self.URL_PACKINGS, packing.pk),
                            (self.URL_PICKINGS, picking.pk)):
            with self.subTest(url=url):
                self.assertEqual(self._cancelar(url, doc_id, self.intruso).status_code, 404)
                self.assertEqual(self._api(self.intruso).get(f"{url}{doc_id}/").status_code, 404)
        self.assertEqual(self._revertir(tr, self.intruso).status_code, 404)
        self.assertEqual(self._api(self.intruso).get(f"{self.URL_TR}{tr.pk}/").status_code, 404)

    # --- cancelar el picking regresa sus prendas al origen --------------------------------

    def test_cancelar_regresa_las_prendas_al_origen_con_una_tr_ligada(self):
        from auditoria.models import AuditoriaEvento
        from wms.models import Picking, PickingDetalle, Transferencia

        picking = self._alta()
        alta = picking.transferencia
        self.assertEqual(self._existencias(), {
            self.terminado.pk: Decimal("6"), self.bordados.pk: Decimal("14"), self.apartados.pk: Decimal("0"),
        })

        resp = self._cancelar(self.URL_PICKINGS, picking.pk)
        self.assertEqual(resp.status_code, 200, resp.content)
        datos = resp.json()
        retorno = Transferencia.objects.get(pk=datos["transferencia_retorno"]["id"])
        self.assertEqual(datos["transferencia_retorno"], {"id": retorno.pk, "folio": retorno.folio})
        self.assertEqual(
            (retorno.almacen_origen_id, retorno.almacen_destino_id, retorno.picking_id, retorno.status,
             retorno.reversa_de_id),
            (self.bordados.pk, self.terminado.pk, picking.pk, Transferencia.TransferenciaStatus.COMPLETADA, None),
        )
        self.assertEqual(retorno.observaciones, f"Retorno del picking {picking.folio} por cancelación: Prueba EC-949")
        self.assertEqual(
            list(retorno.transferencia_detalle.values_list("producto_id", "cantidad")), [(self.producto.pk, Decimal("4"))]
        )
        self.assertEqual(self._existencias(), {
            self.terminado.pk: Decimal("10"), self.bordados.pk: Decimal("10"), self.apartados.pk: Decimal("0"),
        })

        # El picking queda cancelado donde quedaron sus prendas, como tras un traslado.
        picking.refresh_from_db()
        self.assertEqual(
            (picking.estado, picking.almacen_id, picking.almacen_destino_id, picking.transferencia_id),
            (Picking.Estado.CANCELADO, self.terminado.pk, None, retorno.pk),
        )
        self.assertEqual((datos["estado"], datos["almacen_actual"], datos["transferencia_folio"]),
                         (Picking.Estado.CANCELADO, self.terminado.pk, retorno.folio))
        self.assertIn(retorno.folio, picking.observaciones)
        self.assertFalse(picking.picking_detalle.exclude(estado=PickingDetalle.EstadoLinea.CANCELADA).exists())
        self.assertEqual(self._almacen_actual(picking), (self.terminado.pk, {self.terminado.pk}))
        evento = AuditoriaEvento.objects.get(tabla="picking", id_registro=str(picking.pk), accion="CANCELAR")
        self.assertEqual(
            (evento.antes_json["almacen_destino_id"], evento.despues_json["transferencia_retorno"]["folio"]),
            (self.bordados.pk, retorno.folio),
        )

        # La TR del alta sigue viva pero no se puede revertir: devolvería dos veces.
        resp = self._revertir(alta)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"transferencia": (
            f"Sólo se revierte la última TR del picking {picking.folio}. Revierte primero {retorno.folio}."
        )})
        self.assertEqual(self._existencias()[self.terminado.pk], Decimal("10"))

    def test_cancelar_trasladado_regresa_desde_donde_estan_hoy_en_una_tr(self):
        from wms.models import Transferencia

        picking = self._alta()
        self._trasladar(picking, self.apartados)
        resp = self._cancelar(self.URL_PICKINGS, picking.pk)
        self.assertEqual(resp.status_code, 200, resp.content)
        retorno = Transferencia.objects.get(pk=resp.json()["transferencia_retorno"]["id"])
        # Directo de apartados al origen del alta: bordados no se toca.
        self.assertEqual((retorno.almacen_origen_id, retorno.almacen_destino_id), (self.apartados.pk, self.terminado.pk))
        self.assertEqual(Transferencia.objects.filter(picking=picking).count(), 3)
        self.assertEqual(self._existencias(), {
            self.terminado.pk: Decimal("10"), self.bordados.pk: Decimal("10"), self.apartados.pk: Decimal("0"),
        })
        self.assertEqual(self._almacen_actual(picking), (self.terminado.pk, {self.terminado.pk}))

    def test_cancelar_sin_las_prendas_completas_responde_400_y_no_cancela_nada(self):
        from auditoria.models import AuditoriaEvento
        from wms.models import Picking, PickingDetalle, Transferencia

        picking = self._alta()
        # Alguien se llevó 12 de las 14 piezas de bordados: quedan 2 de las 4 del picking.
        self._tr_manual(self.bordados, self.apartados, "12")
        antes, trs = self._existencias(), Transferencia.objects.count()

        resp = self._cancelar(self.URL_PICKINGS, picking.pk)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"picking": (
            "No se puede cancelar: en Bordados no están completas las prendas del picking para regresarlas "
            "a Terminado (Playera: hay 2 de 4). Cuadra la existencia de Bordados y vuelve a cancelar."
        )})
        picking.refresh_from_db()
        self.assertEqual((picking.estado, picking.almacen_id, picking.almacen_destino_id),
                         (Picking.Estado.COMPLETADO, self.terminado.pk, self.bordados.pk))
        self.assertFalse(picking.picking_detalle.filter(estado=PickingDetalle.EstadoLinea.CANCELADA).exists())
        self.assertEqual((self._existencias(), Transferencia.objects.count()), (antes, trs))
        self.assertFalse(AuditoriaEvento.objects.filter(tabla="picking", accion="CANCELAR").exists())

    def test_picking_sin_tr_se_cancela_sin_retorno(self):
        from wms.models import Transferencia

        picking = self._picking_orm("PK-949-SIN-TR")
        trs = Transferencia.objects.count()
        resp = self._cancelar(self.URL_PICKINGS, picking.pk)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertIsNone(resp.json()["transferencia_retorno"])
        self.assertEqual((resp.json()["almacen"], Transferencia.objects.count()), (self.terminado.pk, trs))

    # --- hotfix go-live (1E): el flujo cancelado del mismo pedido es propio -------------

    def _dos_parcialidades(self):
        """El pedido pide y programa 8 piezas: caben dos altas de 4 al mismo destino (la
        segunda, p. ej., el picking duplicado de un reintento)."""
        from ventas.models import Pedido, PedidoDetalleTalla

        PedidoDetalleTalla.objects.filter(pk=self.talla_row.pk).update(cantidad=8)
        Pedido.objects.filter(pk=self.pedido.pk).update(
            programacion_conf={"programaciones": [{"destino": "APARTADO", "cantidad": 8}]}
        )
        return self._alta(), self._alta()

    def test_hotfix_1e_parcialidad_cancelada_del_pedido_no_bloquea_en_cualquier_orden(self):
        """Hotfix go-live (1E): dos pickings del mismo pedido al mismo destino, los dos
        cancelados. Revertir primero el alta del más viejo respondía 400 por la TR del
        otro ("movimientos ajenos"), aunque es del mismo flujo cancelado y no se lleva
        sus piezas; sólo funcionaba de la más nueva a la más vieja."""
        primero, segundo = self._dos_parcialidades()
        for picking in (primero, segundo):
            self._cancelado_sin_retorno(picking)
        self.assertEqual(self._existencias(), {
            self.terminado.pk: Decimal("2"), self.bordados.pk: Decimal("18"), self.apartados.pk: Decimal("0"),
        })

        resp = self._revertir(primero.transferencia)
        self.assertEqual(resp.status_code, 201, resp.content)
        # La reversa del primero (sacó del destino lo que trajo) tampoco bloquea al segundo.
        resp = self._revertir(segundo.transferencia)
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(self._existencias(), {
            self.terminado.pk: Decimal("10"), self.bordados.pk: Decimal("10"), self.apartados.pk: Decimal("0"),
        })

    def test_hotfix_1e_picking_vivo_del_mismo_pedido_sigue_bloqueando(self):
        """Sólo lo cancelado cuenta como propio: con el segundo picking vivo, su TR sigue
        bloqueando la reversa del primero y nada se mueve."""
        primero, segundo = self._dos_parcialidades()
        self._cancelado_sin_retorno(primero)
        antes = self._existencias()

        resp = self._revertir(primero.transferencia)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn(f"la TR {segundo.transferencia.folio}", resp.json()["transferencia"])
        self.assertEqual(self._existencias(), antes)

    def test_hotfix_1e_movimiento_externo_sigue_bloqueando(self):
        """La protección contra lo ajeno se conserva: una TR manual posterior al mismo
        destino bloquea aunque el resto del flujo del pedido esté cancelado."""
        primero, segundo = self._dos_parcialidades()
        for picking in (primero, segundo):
            self._cancelado_sin_retorno(picking)
        manual = self._tr_manual(self.terminado, self.bordados)
        antes = self._existencias()

        resp = self._revertir(primero.transferencia)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn(f"la TR {manual.folio}", resp.json()["transferencia"])
        self.assertEqual(self._existencias(), antes)

    def test_hotfix_1e_despacho_cancelado_de_otra_parcialidad_no_bloquea(self):
        """La salida y el reintegro del despacho cancelado de OTRO picking del mismo pedido
        se compensan en el destino (#1362 sólo excluía los del propio picking)."""
        from inventarios.models import TipoMovimiento
        from wms.models import Despacho

        primero, segundo = self._dos_parcialidades()
        # El segundo llega primero a apartados: su traslado es anterior al del primero.
        self._trasladar(segundo, self.apartados)
        self._trasladar(primero, self.apartados)
        primero.refresh_from_db()
        packing = self._packing_orm("PACK-949-HF", segundo)
        despacho = self._despacho_orm(packing)
        self._movimiento_en_apartados(TipoMovimiento.SALIDA, "4", despacho)
        self._movimiento_en_apartados(TipoMovimiento.ENTRADA, "4", despacho)
        Despacho.objects.filter(pk=despacho.pk).update(estado=Despacho.Estado.CANCELADO)
        self.assertEqual(self._cancelar(self.URL_PACKINGS, packing.pk).status_code, 200)
        for picking in (primero, segundo):
            self._cancelado_sin_retorno(picking)

        resp = self._revertir(primero.transferencia)  # su traslado, la última TR del primero
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(self._existencias(), {
            self.terminado.pk: Decimal("2"), self.bordados.pk: Decimal("14"), self.apartados.pk: Decimal("4"),
        })

    def test_hotfix_1e_reversa_trazada_y_repetida_no_devuelve_dos_veces(self):
        """La original conserva su folio y queda CANCELADA con motivo, quién y cuándo; la
        reversa lleva folio propio ligado a ella (``reversa_de``) y el evento de auditoría
        trae los movimientos de las dos. Repetir la reversa responde 400 y no devuelve
        otra vez."""
        from auditoria.models import AuditoriaEvento
        from inventarios.models import MovimientoInventario
        from wms.models import Transferencia

        tr = self._tr_manual(self.terminado, self.bordados, "3")
        resp = self._revertir(tr)
        self.assertEqual(resp.status_code, 201, resp.content)
        reversa = Transferencia.objects.get(pk=resp.json()["reversa"]["id"])
        folio = tr.folio
        tr.refresh_from_db()
        self.assertEqual((tr.folio, tr.status, reversa.reversa_de_id), (folio, "CANCELADA", tr.pk))
        self.assertNotEqual(reversa.folio, tr.folio)
        self.assertEqual((tr.motivo_cancelacion, tr.cancelado_por_id), ("Prueba EC-949", self.admin.pk))
        self.assertIsNotNone(tr.fecha_cancelacion)
        evento = AuditoriaEvento.objects.get(tabla="transferencias", id_registro=str(tr.pk), accion="CANCELAR")
        self.assertEqual(evento.usuario_id, self.admin.pk)
        self.assertEqual(
            (evento.despues_json["reversa_folio"], evento.despues_json["motivo"]), (reversa.folio, "Prueba EC-949")
        )
        self.assertEqual(evento.despues_json["movimientos"], {
            "original": list(MovimientoInventario.objects.filter(transferencia=tr).values_list("pk", flat=True)),
            "reversa": list(MovimientoInventario.objects.filter(transferencia=reversa).values_list("pk", flat=True)),
        })
        self.assertTrue(all(evento.despues_json["movimientos"].values()))
        despues = self._existencias()

        repetida = self._revertir(tr)
        self.assertEqual(repetida.status_code, 400, repetida.content)
        self.assertEqual(self._existencias(), despues)
        self.assertEqual(Transferencia.objects.filter(reversa_de=tr).count(), 1)


class CancelacionesWMS1358Tests(TestCase):
    """#1358: lo que EC-949 no cubre de ``cancelar/`` (picking, packing, despacho) y
    ``revertir/`` (TR): motivo, permiso, doble cancelación, auditoría y bitácora, el
    orden de atrás hacia adelante, la ENTRADA que regresa la salida del despacho,
    líneas y reservas, y las reglas de la reversa. Usa el fixture de
    ``CancelacionesEC949Tests``."""

    URL_TR = CancelacionesEC949Tests.URL_TR
    URL_PICKINGS = CancelacionesEC949Tests.URL_PICKINGS
    URL_PACKINGS = CancelacionesEC949Tests.URL_PACKINGS
    URL_DESPACHOS = CancelacionesEC949Tests.URL_DESPACHOS
    TABLAS = {URL_DESPACHOS: "despachos", URL_PACKINGS: "packing", URL_PICKINGS: "picking", URL_TR: "transferencias"}
    MOTIVO = "Prueba #1358"

    _api = CancelacionesEC949Tests._api
    _existencias = CancelacionesEC949Tests._existencias
    _alta = CancelacionesEC949Tests._alta
    _tr_manual = CancelacionesEC949Tests._tr_manual
    _picking_orm = CancelacionesEC949Tests._picking_orm
    _packing_orm = CancelacionesEC949Tests._packing_orm
    _despacho_orm = CancelacionesEC949Tests._despacho_orm

    @classmethod
    def setUpTestData(cls):
        from seguridad.models import Permiso, Rol, RolPermiso, UsuarioPermiso, UsuarioRol
        from seguridad.role_identity import CLAVE_DEPARTAMENTO_MESA_CONTROL

        CancelacionesEC949Tests.setUpTestData.__func__(cls)

        def usuario(nombre, **extra):
            return Usuario.objects.create(
                username=f"1358-{nombre}", email=f"1358-{nombre}@example.com",
                empresa=cls.empresa, sucursal_default=cls.sucursal, **extra,
            )

        def con_rol(user, codigo, **extra):
            rol = Rol.objects.create(
                empresa=cls.empresa, codigo=codigo, nombre=codigo, estatus=Rol.Estatus.ACTIVO, **extra,
            )
            UsuarioRol.objects.create(usuario=user, rol=rol, empresa=cls.empresa)
            return rol

        cls.sin_permiso = usuario("nada")
        # Superusuario acotado a su empresa activa (EC-798).
        cls.root = usuario("root", is_superuser=True)
        cls.mesa = usuario("mesa")
        con_rol(cls.mesa, "MC-1358", clave_departamento=CLAVE_DEPARTAMENTO_MESA_CONTROL)
        permiso, _ = Permiso.objects.get_or_create(clave="WMS-CANCELAR", defaults={"nombre": "WMS-CANCELAR"})
        cls.por_rol = usuario("rol")
        RolPermiso.objects.create(rol=con_rol(cls.por_rol, "ALM-1358"), permiso=permiso)
        cls.por_grant = usuario("grant")
        UsuarioPermiso.objects.create(
            usuario=cls.por_grant, permiso=permiso, tipo=UsuarioPermiso.TIPO_GRANT, empresa=cls.empresa,
        )

    def _accion(self, url, doc_id, user=None, datos=None):
        """``cancelar/`` del documento, o ``revertir/`` si es una TR."""
        accion = "revertir" if url == self.URL_TR else "cancelar"
        return self._api(user).post(
            f"{url}{doc_id}/{accion}/", {"motivo": self.MOTIVO} if datos is None else datos, format="json",
        )

    def _cuatro(self, sufijo):
        """Un documento vivo de cada tipo, sin hijos vivos que impidan cancelarlo:
        ``((url, documento), ...)``. Una sola TR por llamada: otra posterior al mismo
        destino bloquearía su reversa (movimientos ajenos)."""
        packing_del_despacho = self._packing_orm(f"PACK-1358-{sufijo}-D", self._picking_orm(f"PK-1358-{sufijo}-D"))
        return (
            (self.URL_DESPACHOS, self._despacho_orm(packing_del_despacho)),
            (self.URL_PACKINGS, self._packing_orm(f"PACK-1358-{sufijo}", self._picking_orm(f"PK-1358-{sufijo}-P"))),
            (self.URL_PICKINGS, self._picking_orm(f"PK-1358-{sufijo}")),
            (self.URL_TR, self._tr_manual(self.terminado, self.apartados)),
        )

    def _sigue_vivo(self, doc):
        doc.refresh_from_db()
        # El picking guarda "Cancelado"; packing y despacho, "CANCELADO"; la TR, "CANCELADA".
        self.assertNotIn((getattr(doc, "status", None) or doc.estado).upper(), ("CANCELADO", "CANCELADA"))
        self.assertEqual((doc.fecha_cancelacion, doc.cancelado_por_id), (None, None))

    def _linea(self, picking, cantidad="4"):
        from wms.models import PickingDetalle

        return PickingDetalle.objects.create(
            picking=picking, pedido_detalle=self.talla_row.pedido_detalle, pedido_detalle_talla=self.talla_row,
            producto=self.producto, cantidad_solicitada=Decimal(cantidad), cantidad_asignada=Decimal(cantidad),
        )

    def _evento(self, url, doc):
        from auditoria.models import AuditoriaEvento

        return AuditoriaEvento.objects.get(accion="CANCELAR", tabla=self.TABLAS[url], id_registro=str(doc.pk))

    # --- comunes ------------------------------------------------------------------

    def test_sin_motivo_400(self):
        from auditoria.models import AuditoriaEvento

        for url, doc in self._cuatro("M"):
            for datos in ({}, {"motivo": "   "}, {"motivo": None}):
                with self.subTest(url=url, datos=datos):
                    resp = self._accion(url, doc.pk, datos=datos)
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertEqual(resp.json(), {"motivo": "Indica el motivo de la cancelación."})
            self._sigue_vivo(doc)
        self.assertFalse(AuditoriaEvento.objects.filter(accion="CANCELAR").exists())

    def test_sin_permiso_403(self):
        for url, doc in self._cuatro("S"):
            with self.subTest(url=url):
                resp = self._accion(url, doc.pk, self.sin_permiso)
                self.assertEqual(resp.status_code, 403, resp.content)
                self.assertEqual(resp.json(), {"detail": "No tienes permiso para cancelar documentos de almacén."})
                self._sigue_vivo(doc)

    def test_admin_superuser_mesa_de_control_y_wms_cancelar_si_cancelan(self):
        for usuario in (self.admin, self.root, self.mesa, self.por_rol, self.por_grant):
            for url, doc in self._cuatro(f"U{usuario.pk}"):
                with self.subTest(usuario=usuario.username, url=url):
                    resp = self._accion(url, doc.pk, usuario)
                    self.assertEqual(resp.status_code, 201 if url == self.URL_TR else 200, resp.content)
                    doc.refresh_from_db()
                    self.assertEqual(doc.cancelado_por_id, usuario.pk)

    def test_cancelar_dos_veces_400(self):
        from auditoria.models import AuditoriaEvento

        errores = {
            self.URL_DESPACHOS: {"despacho": "El despacho ya está cancelado."},
            self.URL_PACKINGS: {"packing": "El packing ya está cancelado."},
            self.URL_PICKINGS: {"picking": "El picking ya está cancelado."},
            # La original queda CANCELADA: ya no es una TR completada.
            self.URL_TR: {"transferencia": "Sólo se revierte una TR completada (esta está CANCELADA)."},
        }
        for url, doc in self._cuatro("D"):
            with self.subTest(url=url):
                self.assertIn(self._accion(url, doc.pk).status_code, (200, 201))
                resp = self._accion(url, doc.pk)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(resp.json(), errores[url])
                self.assertEqual(
                    AuditoriaEvento.objects.filter(
                        accion="CANCELAR", tabla=self.TABLAS[url], id_registro=str(doc.pk)
                    ).count(),
                    1,
                )

    def test_auditoria_y_renglon_en_la_bitacora(self):
        from auditoria.models import BitacoraDocumento
        from wms.models import Despacho, Estado, Picking, Transferencia

        bitacora = {
            self.URL_DESPACHOS: ("despacho", Despacho.Estado.CANCELADO),
            self.URL_PACKINGS: ("packing", Estado.CANCELADO),
            self.URL_PICKINGS: ("picking", Picking.Estado.CANCELADO),
            self.URL_TR: ("transferencia", Transferencia.TransferenciaStatus.CANCELADA),
        }
        for url, doc in self._cuatro("A"):
            with self.subTest(url=url):
                self.assertIn(self._accion(url, doc.pk).status_code, (200, 201))
                evento = self._evento(url, doc)
                self.assertEqual(
                    (evento.empresa_id, evento.usuario_id, evento.modulo, evento.despues_json["motivo"]),
                    (self.empresa.pk, self.admin.pk, "wms", self.MOTIVO),
                )
                tipo, estado = bitacora[url]
                self.assertEqual(
                    BitacoraDocumento.objects.filter(
                        empresa_id=self.empresa.pk, tipo_documento=tipo, documento_id=str(doc.pk),
                        accion="estatus", estatus_codigo=estado,
                    ).count(),
                    1,
                )

    # --- de atrás hacia adelante ---------------------------------------------------

    def test_picking_con_packing_vivo_400(self):
        picking = self._picking_orm("PK-1358-O1")
        packing = self._packing_orm("PACK-1358-O1", picking)
        resp = self._accion(self.URL_PICKINGS, picking.pk)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"picking": "Tiene packing vivo: PACK-1358-O1. Cancélalo primero."})
        self._sigue_vivo(picking)
        # Cancelado el packing, el picking ya se cancela.
        self.assertEqual(self._accion(self.URL_PACKINGS, packing.pk).status_code, 200)
        self.assertEqual(self._accion(self.URL_PICKINGS, picking.pk).status_code, 200)

    def test_picking_con_ordenes_de_trabajo_vivas_400(self):
        from produccion.models import OrdenesBordado, OrdenesCorteManga, OrdenesReflejante
        from wms.models import PickingOrdenTrabajo

        Tipo = PickingOrdenTrabajo.TipoOrden
        casos = (
            (OrdenesBordado, "folio_bordado", "orden_bordado", Tipo.BORDADO,
             {"estatus_bordado": OrdenesBordado.EstatusBordado.CANCELADO_LEGACY}),
            (OrdenesReflejante, "folio_reflejante", "orden_reflejante", Tipo.REFLEJANTE,
             {"estatus_reflejante": OrdenesReflejante.EstatusReflejante.CANCELADO}),
            # Dada de baja (``activo=False``) también deja de contar.
            (OrdenesCorteManga, "folio_ocm", "orden_corte_manga", Tipo.CORTE_MANGA, {"activo": False}),
        )
        for modelo, campo_folio, fk, tipo, ya_no_viva in casos:
            with self.subTest(tipo=tipo):
                picking = self._picking_orm(f"PK-1358-{tipo}")
                folio = f"{tipo}-1358"
                orden = modelo.objects.create(
                    empresa=self.empresa, sucursal=self.sucursal, pedido=self.pedido, **{campo_folio: folio},
                )
                PickingOrdenTrabajo.objects.create(picking=picking, tipo_orden=tipo, **{fk: orden})
                resp = self._accion(self.URL_PICKINGS, picking.pk)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(
                    resp.json(), {"picking": f"Tiene órdenes de trabajo vivas: {folio}. Cancélalas primero."}
                )
                self._sigue_vivo(picking)
                modelo.objects.filter(pk=orden.pk).update(**ya_no_viva)
                self.assertEqual(self._accion(self.URL_PICKINGS, picking.pk).status_code, 200)

    def test_packing_con_despacho_activo_400(self):
        packing = self._packing_orm("PACK-1358-O2", self._picking_orm("PK-1358-O2"))
        despacho = self._despacho_orm(packing)
        resp = self._accion(self.URL_PACKINGS, packing.pk)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"packing": f"Tiene despachos activos: {despacho.pk}. Cancélalos primero."})
        self._sigue_vivo(packing)
        self.assertEqual(self._accion(self.URL_DESPACHOS, despacho.pk).status_code, 200)
        self.assertEqual(self._accion(self.URL_PACKINGS, packing.pk).status_code, 200)

    # --- despacho -------------------------------------------------------------------

    def test_despacho_regresa_su_salida_con_una_entrada_al_mismo_costo(self):
        from django.db.models import F

        from inventarios.models import Existencia, MovimientoInventario, MovimientoInventarioDetalle, TipoMovimiento

        despacho = self._despacho_orm(self._packing_orm("PACK-1358-R", self._picking_orm("PK-1358-R")))
        # La SALIDA que dejó el alta del despacho, ya descontada de la existencia.
        salida = MovimientoInventario.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, pedido=self.pedido, despacho=despacho,
            tipo_movimiento=TipoMovimiento.SALIDA, usuario=self.admin,
        )
        for almacen, cantidad, costo in ((self.terminado, "3", "12.50"), (self.bordados, "2", "15.00")):
            MovimientoInventarioDetalle.objects.create(
                movimiento_inventario=salida, producto=self.producto, almacen=almacen,
                cantidad=Decimal(cantidad), costo_unitario=Decimal(costo),
            )
            Existencia.objects.filter(producto=self.producto, almacen=almacen).update(
                cantidad=F("cantidad") - Decimal(cantidad)
            )
        self.assertEqual(self._existencias(), {
            self.terminado.pk: Decimal("7"), self.bordados.pk: Decimal("8"), self.apartados.pk: Decimal("0"),
        })

        resp = self._accion(self.URL_DESPACHOS, despacho.pk)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["estado"], "CANCELADO")
        entrada = MovimientoInventario.objects.get(despacho=despacho, tipo_movimiento=TipoMovimiento.ENTRADA)
        self.assertEqual(
            (entrada.empresa_id, entrada.sucursal_id, entrada.pedido_id, entrada.usuario_id),
            (self.empresa.pk, self.sucursal.pk, self.pedido.pk, self.admin.pk),
        )
        # Renglón por renglón, al costo con el que salió.
        self.assertEqual(
            list(
                MovimientoInventarioDetalle.objects.filter(movimiento_inventario=entrada).order_by("pk").values_list(
                    "almacen_id", "producto_id", "cantidad", "costo_unitario", "cantidad_antes", "cantidad_despues",
                )
            ),
            [
                (self.terminado.pk, self.producto.pk, Decimal("3"), Decimal("12.50"), Decimal("7"), Decimal("10")),
                (self.bordados.pk, self.producto.pk, Decimal("2"), Decimal("15.00"), Decimal("8"), Decimal("10")),
            ],
        )
        self.assertEqual(self._existencias(), {
            self.terminado.pk: Decimal("10"), self.bordados.pk: Decimal("10"), self.apartados.pk: Decimal("0"),
        })
        evento = self._evento(self.URL_DESPACHOS, despacho)
        self.assertEqual(evento.despues_json["salida_revertida"], salida.pk)
        self.assertEqual(
            [Decimal(r["cantidad"]) for r in evento.despues_json["inventario_devuelto"]], [Decimal("3"), Decimal("2")]
        )

    def test_despacho_sin_salida_se_cancela_sin_movimiento(self):
        from inventarios.models import MovimientoInventario

        despacho = self._despacho_orm(self._packing_orm("PACK-1358-SS", self._picking_orm("PK-1358-SS")))
        antes, movimientos = self._existencias(), MovimientoInventario.objects.count()
        resp = self._accion(self.URL_DESPACHOS, despacho.pk)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual((self._existencias(), MovimientoInventario.objects.count()), (antes, movimientos))
        evento = self._evento(self.URL_DESPACHOS, despacho)
        self.assertEqual(
            (evento.despues_json["salida_revertida"], evento.despues_json["inventario_devuelto"]), (None, [])
        )

    def test_lineas_del_despacho_cancelado_vuelven_al_onboarding(self):
        from wms.models import DespachoDetalle, PackingDetalle

        picking = self._picking_orm("PK-1358-ON")
        packing = self._packing_orm("PACK-1358-ON", picking)
        empacada = PackingDetalle.objects.create(
            packing=packing, picking_detalle=self._linea(picking), cantidad_empacada=Decimal("4"),
        )
        despacho = self._despacho_orm(packing)
        DespachoDetalle.objects.create(despacho=despacho, packing_detalle=empacada)
        url = f"{self.URL_DESPACHOS}onboarding/"

        def ofrecidos():
            resp = self._api().get(url)
            self.assertEqual(resp.status_code, 200, resp.content)
            return {p["id"] for p in resp.json()["packings"]}

        # Despachado por completo: ni se ofrece ni se puede abrir.
        self.assertNotIn(packing.pk, ofrecidos())
        self.assertEqual(self._api().get(f"{url}?packing={packing.pk}").status_code, 400)

        self.assertEqual(self._accion(self.URL_DESPACHOS, despacho.pk).status_code, 200)
        self.assertIn(packing.pk, ofrecidos())
        resp = self._api().get(f"{url}?packing={packing.pk}")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(
            [(d["packing_detalle"], d["disponible_para_despacho"]) for d in resp.json()["despacho_detalle"]],
            [(empacada.pk, True)],
        )

    # --- packing y picking ------------------------------------------------------------

    def test_packing_cancela_sus_lineas_sin_mover_inventario(self):
        from inventarios.models import MovimientoInventario
        from wms.models import PackingDetalle

        picking = self._picking_orm("PK-1358-PL")
        packing = self._packing_orm("PACK-1358-PL", picking)
        for _ in range(2):
            PackingDetalle.objects.create(
                packing=packing, picking_detalle=self._linea(picking, "2"), cantidad_empacada=Decimal("2"),
            )
        antes, movimientos = self._existencias(), MovimientoInventario.objects.count()

        self.assertEqual(self._accion(self.URL_PACKINGS, packing.pk).status_code, 200)
        self.assertEqual(
            set(PackingDetalle.objects.filter(packing=packing).values_list("estado", flat=True)), {"CANCELADO"}
        )
        self.assertEqual((self._existencias(), MovimientoInventario.objects.count()), (antes, movimientos))
        self.assertEqual(self._evento(self.URL_PACKINGS, packing).despues_json["lineas_canceladas"], 2)

    def test_picking_cancela_sus_lineas_y_libera_sus_reservas_activas(self):
        from inventarios.models import MovimientoInventario, inventario_reservas
        from wms.models import PickingDetalle

        Estado = inventario_reservas.Estado
        picking = self._picking_orm("PK-1358-RS")
        lineas = [self._linea(picking, "2").pk for _ in range(2)]
        comunes = dict(
            empresa=self.empresa, sucursal=self.sucursal, pedido_detalle=self.talla_row.pedido_detalle,
            pedido_detalle_talla=self.talla_row, almacen=self.terminado, cantidad=Decimal("2"), usuario=self.admin,
        )
        activa = inventario_reservas.objects.create(picking=picking, **comunes)
        aplicada = inventario_reservas.objects.create(picking=picking, estado=Estado.APLICADA, **comunes)
        ajena = inventario_reservas.objects.create(**comunes)  # de ningún picking: no se toca
        antes, movimientos = self._existencias(), MovimientoInventario.objects.count()

        self.assertEqual(self._accion(self.URL_PICKINGS, picking.pk).status_code, 200)
        self.assertEqual(
            set(PickingDetalle.objects.filter(pk__in=lineas).values_list("estado", flat=True)),
            {PickingDetalle.EstadoLinea.CANCELADA},
        )
        for reserva in (activa, aplicada, ajena):
            reserva.refresh_from_db()
        self.assertEqual(
            (activa.estado, aplicada.estado, ajena.estado), (Estado.LIBERADA, Estado.APLICADA, Estado.ACTIVA)
        )
        self.assertIsNotNone(activa.fecha_devolucion)
        self.assertEqual((self._existencias(), MovimientoInventario.objects.count()), (antes, movimientos))
        despues = self._evento(self.URL_PICKINGS, picking).despues_json
        self.assertEqual((despues["lineas_canceladas"], despues["reservas_liberadas"]), (2, 1))

    # --- reversa de TR ----------------------------------------------------------------

    def test_solo_se_revierte_una_tr_completada(self):
        from wms.models import Transferencia

        tr = self._tr_manual(self.terminado, self.apartados)
        for estatus in ("PENDIENTE", "EN_PROCESO", "FALLIDA"):
            with self.subTest(estatus=estatus):
                Transferencia.objects.filter(pk=tr.pk).update(status=estatus)
                resp = self._accion(self.URL_TR, tr.pk)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(
                    resp.json(), {"transferencia": f"Sólo se revierte una TR completada (esta está {estatus})."}
                )
        self.assertFalse(Transferencia.objects.filter(reversa_de=tr).exists())

    def test_reversa_con_folio_propio_y_sin_segunda_reversa(self):
        from wms.models import Transferencia

        Status = Transferencia.TransferenciaStatus
        inicial = self._existencias()
        original = self._tr_manual(self.terminado, self.apartados, "2")
        resp = self._accion(self.URL_TR, original.pk)
        self.assertEqual(resp.status_code, 201, resp.content)
        reversa = Transferencia.objects.get(reversa_de=original)
        original.refresh_from_db()
        self.assertEqual(
            (original.status, original.motivo_cancelacion, original.cancelado_por_id),
            (Status.CANCELADA, self.MOTIVO, self.admin.pk),
        )
        self.assertIsNotNone(original.fecha_cancelacion)
        self.assertTrue(reversa.folio)
        self.assertNotEqual(reversa.folio, original.folio)
        self.assertEqual(
            (reversa.almacen_origen_id, reversa.almacen_destino_id, reversa.status),
            (self.apartados.pk, self.terminado.pk, Status.COMPLETADA),
        )
        self.assertEqual(self._existencias(), inicial)

        resp = self._accion(self.URL_TR, reversa.pk)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"transferencia": "Esta TR ya es una reversa; no se revierte."})
        resp = self._accion(self.URL_TR, original.pk)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"transferencia": "Sólo se revierte una TR completada (esta está CANCELADA)."})
        # Aunque la original volviera a COMPLETADA (dato inconsistente), ya tiene su reversa.
        Transferencia.objects.filter(pk=original.pk).update(status=Status.COMPLETADA)
        resp = self._accion(self.URL_TR, original.pk)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"transferencia": "La TR ya fue revertida."})
        self.assertEqual(Transferencia.objects.filter(reversa_de=original).count(), 1)

    def test_tr_de_un_picking_vivo_no_se_revierte(self):
        from wms.models import Transferencia

        picking = self._alta()
        antes = self._existencias()
        resp = self._accion(self.URL_TR, picking.transferencia_id)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(
            resp.json(), {"transferencia": "La TR es el surtido de un picking vivo. Cancela el picking primero."}
        )
        self.assertEqual(self._existencias(), antes)
        self.assertEqual(
            Transferencia.objects.get(pk=picking.transferencia_id).status,
            Transferencia.TransferenciaStatus.COMPLETADA,
        )
        self.assertFalse(Transferencia.objects.filter(reversa_de_id=picking.transferencia_id).exists())


class GenerarOrdenesMuestraTests(TestCase):
    """EC-964: las órdenes de trabajo que genera el picking (OB/OR/OCM) siguen la
    regla del onboarding: una muestra sin SKU no entra, y una con SKU toma talla y
    color de su propia fila del pedido (no tiene variante de catálogo)."""

    @classmethod
    def setUpTestData(cls):
        from catalogo.models import Color, Talla
        from inventarios.models import Almacen
        from nucleo.models import Moneda
        from terceros.models import Cliente
        from ventas.models import Pedido, PedidoDetalle, PedidoDetalleTalla
        from wms.models import Picking

        cls.empresa = Empresa.objects.create(codigo="gom", razon_social="Genera OT SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTZ", nombre="Matriz")
        cls.admin = Usuario.objects.create(
            username="gom-admin", email="gom-admin@example.com", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        almacen = Almacen.objects.create(codigo="PT", nombre="PT", empresa=cls.empresa, sucursal=cls.sucursal)
        pedido = Pedido.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal,
            cliente=Cliente.objects.create(empresa=cls.empresa, nombre="Cliente"),
            moneda=Moneda.objects.create(codigo_iso="MXN", nombre="Peso"),
        )
        cls.picking = Picking.objects.create(
            folio="PK-GOM", empresa=cls.empresa, sucursal=cls.sucursal, pedido=pedido,
            operador=cls.admin, almacen=almacen, usuario=cls.admin,
        )
        cls.color = Color.objects.create(nombre="Amarillo", codigo="AMA", codigo_hex="#ffff00")
        cls.talla_ch = Talla.objects.create(nombre="CH")
        linea = PedidoDetalle.objects.create(
            pedido=pedido, producto=None, producto_nombre_externo="Muestra", color=cls.color,
        )
        cls.con_sku = PedidoDetalleTalla.objects.create(
            pedido_detalle=linea, talla=cls.talla_ch, cantidad=3, sku_muestra="MUE-CH",
        )
        cls.sin_sku = PedidoDetalleTalla.objects.create(
            pedido_detalle=linea, talla=Talla.objects.create(nombre="M"), cantidad=2,
        )

    def _items(self):
        from ventas.models import PedidoDetalleTalla

        tallas = PedidoDetalleTalla.objects.filter(pk__in=[self.con_sku.pk, self.sin_sku.pk]).select_related(
            "talla", "pedido_detalle__producto", "pedido_detalle__color", "variante",
        ).order_by("id")
        return [
            {"talla": t, "cantidad": t.cantidad, "generar_orden_bordado": True,
             "generar_orden_reflejante": True, "generar_orden_corte_manga": True}
            for t in tallas
        ]

    def test_muestra_sin_sku_no_entra_y_con_sku_lleva_su_talla_y_color(self):
        from itertools import count

        from produccion.models import OrdenBordadoDetalle, OrdenCorteMangaDetalle, OrdenReflejanteDetalle
        from wms.services.picking_pipeline.work_orders import generar_ordenes

        folios = count(1)
        with patch("wms.services.picking_pipeline.work_orders.generate_folio_multi_tipo",
                   side_effect=lambda *a, **k: f"OT-{next(folios)}"):
            resultado = generar_ordenes(self.picking, self._items(), self.admin)

        self.assertEqual({r["tipo"] for r in resultado}, {"BORDADO", "REFLEJANTE", "CORTE_MANGA"})
        for modelo in (OrdenBordadoDetalle, OrdenReflejanteDetalle, OrdenCorteMangaDetalle):
            with self.subTest(modelo=modelo.__name__):
                filas = list(modelo.objects.filter(pedido_detalle=self.con_sku.pedido_detalle)
                             .values_list("producto_id", "talla_id", "color_id", "cantidad"))
                self.assertEqual(filas, [(None, self.talla_ch.pk, self.color.pk, 3.0)])

    def test_solo_muestras_sin_sku_no_genera_ordenes(self):
        from wms.services.picking_pipeline.work_orders import generar_ordenes

        items = [it for it in self._items() if it["talla"].pk == self.sin_sku.pk]
        with patch("wms.services.picking_pipeline.work_orders.generate_folio_multi_tipo") as folio:
            self.assertEqual(generar_ordenes(self.picking, items, self.admin), [])
        folio.assert_not_called()


class DespachoEntregadoPorNombreEC979Tests(TestCase):
    """EC-979: ``entregado_por_nombre`` en listado, detalle y respuesta de
    ``entregar/``, con la misma regla que ``cancelado_por_nombre`` (nombre, si no
    el correo; ``null`` sin entrega). Otra empresa: ni la fila ni el 404 la filtran."""

    URL = "/api/v1/wms/despachos/"

    @classmethod
    def setUpTestData(cls):
        from inventarios.models import Almacen
        from nucleo.models import Moneda
        from terceros.models import Cliente
        from ventas.models import Pedido

        cls.empresa = Empresa.objects.create(codigo="ec979", razon_social="EC979 SA")
        cls.otra_empresa = Empresa.objects.create(codigo="ec979-x", razon_social="Otra SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTZ", nombre="Matriz")
        cls.otra_sucursal = Sucursal.objects.create(empresa=cls.otra_empresa, codigo="GDL", nombre="GDL")
        cls.admin = Usuario.objects.create(
            username="ec979-admin", email="ec979-admin@example.com", first_name="Ana", last_name="López",
            empresa=cls.empresa, sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        # Sin nombre: ``entregado_por_nombre`` cae al correo.
        cls.sin_nombre = Usuario.objects.create(
            username="ec979-sn", email="ec979-sn@example.com",
            empresa=cls.empresa, sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.intruso = Usuario.objects.create(
            username="ec979-x", email="ec979-x@example.com", first_name="Intruso",
            empresa=cls.otra_empresa, sucursal_default=cls.otra_sucursal, is_admin_empresa=True,
        )
        moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.contexto = {}
        for empresa, sucursal, usuario in (
            (cls.empresa, cls.sucursal, cls.admin), (cls.otra_empresa, cls.otra_sucursal, cls.intruso),
        ):
            almacen = Almacen.objects.create(empresa=empresa, sucursal=sucursal, codigo="PT", nombre="PT")
            pedido = Pedido.objects.create(
                empresa=empresa, sucursal=sucursal, moneda=moneda, folio=f"P-979-{empresa.codigo}",
                cliente=Cliente.objects.create(empresa=empresa, nombre="Cliente"),
            )
            cls.contexto[empresa.pk] = (sucursal, almacen, pedido, usuario)

    def _api(self, user=None):
        api = APIClient()
        api.force_authenticate(user or self.admin)
        return api

    def _despacho(self, empresa=None, entregado_por=None):
        from django.utils import timezone

        from wms.models import Despacho, Packing, Picking

        empresa = empresa or self.empresa
        sucursal, almacen, pedido, usuario = self.contexto[empresa.pk]
        n = Despacho.objects.count() + 1
        picking = Picking.objects.create(
            folio=f"PK-979-{n}", empresa=empresa, sucursal=sucursal, pedido=pedido, operador=usuario,
            almacen=almacen, usuario=usuario,
        )
        packing = Packing.objects.create(
            folio=f"PACK-979-{n}", empresa=empresa, sucursal=sucursal, pedido=pedido, picking=picking,
            operador=usuario, usuario=usuario,
        )
        entrega = {"fecha_entrega": timezone.now(), "entregado_por": entregado_por} if entregado_por else {}
        return Despacho.objects.create(packing=packing, usuario=usuario, **entrega)

    def _filas(self, resp):
        self.assertEqual(resp.status_code, 200, resp.content)
        datos = resp.json()
        return datos.get("results", datos) if isinstance(datos, dict) else datos

    def _entregar(self, despacho, user=None):
        return self._api(user).post(f"{self.URL}{despacho.pk}/entregar/", {"recibio": "Juan"}, format="json")

    def test_entregar_devuelve_entregado_por_nombre(self):
        resp = self._entregar(self._despacho())
        self.assertEqual(resp.status_code, 200, resp.content)
        datos = resp.json()
        self.assertEqual((datos["entregado_por"], datos["entregado_por_nombre"]), (self.admin.pk, "Ana López"))
        self.assertIsNotNone(datos["fecha_entrega"])
        self.assertEqual(datos["recibio"], "Juan")

    def test_entregado_por_nombre_en_listado_y_detalle(self):
        con_nombre = self._despacho()
        sin_nombre = self._despacho()
        pendiente = self._despacho()
        self.assertEqual(self._entregar(con_nombre).status_code, 200)
        self.assertEqual(self._entregar(sin_nombre, self.sin_nombre).status_code, 200)

        filas = {f["id"]: f for f in self._filas(self._api().get(self.URL))}
        casos = (
            (con_nombre, self.admin.pk, "Ana López"),
            (sin_nombre, self.sin_nombre.pk, "ec979-sn@example.com"),
            (pendiente, None, None),
        )
        for despacho, usuario_id, nombre in casos:
            with self.subTest(despacho=despacho.pk):
                detalle = self._api().get(f"{self.URL}{despacho.pk}/").json()
                for fila in (filas[despacho.pk], detalle):
                    self.assertEqual((fila["entregado_por"], fila["entregado_por_nombre"]), (usuario_id, nombre))
                    self.assertEqual(fila["fecha_entrega"] is None, usuario_id is None)

    def test_otra_empresa_no_ve_ni_entrega(self):
        """El despacho entregado de A no sale en el listado de B, su detalle y
        ``entregar/`` son 404 para B, y A tampoco ve el de B."""
        propio = self._despacho(entregado_por=self.admin)
        pendiente = self._despacho()
        ajeno = self._despacho(empresa=self.otra_empresa, entregado_por=self.intruso)

        filas_b = self._filas(self._api(self.intruso).get(self.URL))
        self.assertEqual([f["id"] for f in filas_b], [ajeno.pk])
        self.assertEqual(filas_b[0]["entregado_por_nombre"], "Intruso")
        self.assertEqual(self._api(self.intruso).get(f"{self.URL}{propio.pk}/").status_code, 404)
        self.assertEqual(self._entregar(pendiente, self.intruso).status_code, 404)
        pendiente.refresh_from_db()
        self.assertIsNone(pendiente.fecha_entrega)

        filas_a = {f["id"]: f for f in self._filas(self._api().get(self.URL))}
        self.assertEqual(set(filas_a), {propio.pk, pendiente.pk})
        self.assertNotIn("Intruso", json.dumps(filas_a))
        self.assertEqual(self._api().get(f"{self.URL}{ajeno.pk}/").status_code, 404)

    def test_listado_no_suma_consultas_por_despacho_entregado(self):
        """Cada despacho lo entregó otro usuario: sin ``entregado_por`` en el
        ``select_related`` cada fila sumaría una consulta."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        def sembrar(n):
            quien = Usuario.objects.create(
                username=f"ec979-u{n}", email=f"ec979-u{n}@example.com", first_name=f"U{n}",
                empresa=self.empresa, sucursal_default=self.sucursal,
            )
            self._despacho(entregado_por=quien)

        sembrar(0)
        with CaptureQueriesContext(connection) as uno:
            self.assertEqual(len(self._filas(self._api().get(self.URL))), 1)
        for n in range(1, 4):
            sembrar(n)
        with CaptureQueriesContext(connection) as cuatro:
            filas = self._filas(self._api().get(self.URL))
        self.assertEqual(len(filas), 4)
        self.assertEqual({f["entregado_por_nombre"] for f in filas}, {"U0", "U1", "U2", "U3"})
        self.assertEqual(len(cuatro), len(uno))


class EntregarDespacho1433Tests(TestCase):
    """#1433: ``despachos/{id}/entregar/`` (#1361, #1434-#1436): validaciones, permiso
    ``C-WMS-ENVIO``, zona horaria de ``fecha_entrega``, el filtro ``?entregado=`` y que
    un despacho entregado ya no se cancela. Usa el fixture de
    ``DespachoEntregadoPorNombreEC979Tests``."""

    URL = DespachoEntregadoPorNombreEC979Tests.URL

    _api = DespachoEntregadoPorNombreEC979Tests._api
    _despacho = DespachoEntregadoPorNombreEC979Tests._despacho
    _filas = DespachoEntregadoPorNombreEC979Tests._filas

    @classmethod
    def setUpTestData(cls):
        from seguridad.models import Permiso, Rol, RolPermiso, UsuarioPermiso, UsuarioRol

        DespachoEntregadoPorNombreEC979Tests.setUpTestData.__func__(cls)

        def usuario(nombre, **extra):
            return Usuario.objects.create(
                username=f"1433-{nombre}", email=f"1433-{nombre}@example.com",
                empresa=cls.empresa, sucursal_default=cls.sucursal, **extra,
            )

        permiso, _ = Permiso.objects.get_or_create(clave="C-WMS-ENVIO", defaults={"nombre": "C-WMS-ENVIO"})
        cls.sin_codigo = usuario("nada")
        cls.por_grant = usuario("grant")
        UsuarioPermiso.objects.create(
            usuario=cls.por_grant, permiso=permiso, tipo=UsuarioPermiso.TIPO_GRANT, empresa=cls.empresa,
        )
        cls.por_rol = usuario("rol")
        rol = Rol.objects.create(empresa=cls.empresa, codigo="ENV-1433", nombre="ENV-1433", estatus=Rol.Estatus.ACTIVO)
        RolPermiso.objects.create(rol=rol, permiso=permiso)
        UsuarioRol.objects.create(usuario=cls.por_rol, rol=rol, empresa=cls.empresa)
        # Superusuario acotado a su empresa activa (EC-798).
        cls.root = usuario("root", is_superuser=True)

    def _entregar(self, despacho, datos=None, user=None):
        return self._api(user).post(
            f"{self.URL}{despacho.pk}/entregar/", {"recibio": "Juan"} if datos is None else datos, format="json",
        )

    def _sin_entrega(self, despacho):
        from auditoria.models import AuditoriaEvento

        despacho.refresh_from_db()
        self.assertEqual((despacho.fecha_entrega, despacho.entregado_por_id), (None, None))
        self.assertFalse(AuditoriaEvento.objects.filter(accion="ENTREGAR", id_registro=str(despacho.pk)).exists())

    def _con_alta(self, alta):
        """Despacho dado de alta en ``alta`` (``created_at`` es ``auto_now_add``)."""
        from wms.models import Despacho

        despacho = self._despacho()
        Despacho.objects.filter(pk=despacho.pk).update(created_at=alta)
        return despacho

    def test_despacho_cancelado_no_se_entrega(self):
        from wms.models import Despacho

        despacho = self._despacho()
        Despacho.objects.filter(pk=despacho.pk).update(estado=Despacho.Estado.CANCELADO)
        resp = self._entregar(despacho)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"despacho": "El despacho está cancelado."})
        self._sin_entrega(despacho)

    def test_se_entrega_una_sola_vez(self):
        from auditoria.models import AuditoriaEvento

        despacho = self._despacho()
        self.assertEqual(self._entregar(despacho).status_code, 200)
        despacho.refresh_from_db()
        primera = (despacho.fecha_entrega, despacho.entregado_por_id, despacho.recibio)
        self.assertEqual(primera[1:], (self.admin.pk, "Juan"))

        resp = self._entregar(despacho, {"recibio": "Pedro"}, self.sin_nombre)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"despacho": "El despacho ya está marcado como entregado."})
        despacho.refresh_from_db()
        self.assertEqual((despacho.fecha_entrega, despacho.entregado_por_id, despacho.recibio), primera)
        self.assertEqual(
            AuditoriaEvento.objects.filter(accion="ENTREGAR", tabla="despachos", id_registro=str(despacho.pk)).count(),
            1,
        )

    def test_fecha_futura_400(self):
        from datetime import timedelta

        from django.utils import timezone

        despacho = self._despacho()
        resp = self._entregar(despacho, {"fecha_entrega": (timezone.now() + timedelta(hours=1)).isoformat()})
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"fecha_entrega": "La fecha de entrega no puede ser futura."})
        self._sin_entrega(despacho)

    def test_fecha_invalida_400(self):
        despacho = self._despacho()
        # Las dos últimas tienen forma ISO pero no existen (mes 13, 30 de febrero).
        for crudo in ("ayer", "30/11/2026", "2026-13-01T10:00:00", "2026-02-30T10:00:00"):
            with self.subTest(fecha=crudo):
                resp = self._entregar(despacho, {"fecha_entrega": crudo})
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(resp.json(), {"fecha_entrega": "Fecha inválida (ISO 8601)."})
        self._sin_entrega(despacho)

    def test_fecha_sin_zona_se_toma_en_hora_de_la_ciudad_de_mexico(self):
        from datetime import timedelta
        from zoneinfo import ZoneInfo

        from django.utils import timezone

        despacho = self._con_alta(timezone.now() - timedelta(days=10))
        local = timezone.localtime(timezone.now() - timedelta(days=2)).replace(tzinfo=None, microsecond=0)
        resp = self._entregar(despacho, {"recibio": "Juan", "fecha_entrega": local.isoformat()})
        self.assertEqual(resp.status_code, 200, resp.content)
        despacho.refresh_from_db()
        self.assertEqual(despacho.fecha_entrega, local.replace(tzinfo=ZoneInfo("America/Mexico_City")))

    def test_sin_fecha_se_toma_ahora(self):
        from django.utils import timezone

        despacho = self._despacho()
        antes = timezone.now()
        resp = self._entregar(despacho, {"recibio": "Juan"})
        self.assertEqual(resp.status_code, 200, resp.content)
        despacho.refresh_from_db()
        self.assertTrue(antes <= despacho.fecha_entrega <= timezone.now())

    def test_entregar_exige_c_wms_envio(self):
        despacho = self._despacho()
        resp = self._entregar(despacho, user=self.sin_codigo)
        self.assertEqual(resp.status_code, 403, resp.content)
        self.assertEqual(resp.json(), {"detail": "No tienes permiso para esta acción (C-WMS-ENVIO)."})
        self._sin_entrega(despacho)
        for usuario in (self.por_grant, self.por_rol, self.admin, self.root):
            with self.subTest(usuario=usuario.username):
                resp = self._entregar(self._despacho(), user=usuario)
                self.assertEqual(resp.status_code, 200, resp.content)
                self.assertEqual(resp.json()["entregado_por"], usuario.pk)

    def test_despacho_entregado_no_se_cancela(self):
        from inventarios.models import MovimientoInventario
        from wms.models import Despacho

        despacho = self._despacho()
        self.assertEqual(self._entregar(despacho).status_code, 200)
        resp = self._api().post(f"{self.URL}{despacho.pk}/cancelar/", {"motivo": "Prueba #1433"}, format="json")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"despacho": "El despacho ya se entregó; registra una devolución."})
        despacho.refresh_from_db()
        self.assertEqual((despacho.estado, despacho.fecha_cancelacion), (Despacho.Estado.ACTIVO, None))
        self.assertFalse(MovimientoInventario.objects.filter(despacho=despacho).exists())

    def test_filtro_entregado(self):
        from wms.models import Despacho

        entregado = self._despacho(entregado_por=self.admin)
        pendiente = self._despacho()
        cancelado = self._despacho()
        Despacho.objects.filter(pk=cancelado.pk).update(estado=Despacho.Estado.CANCELADO)

        def ids(consulta):
            return {f["id"] for f in self._filas(self._api().get(f"{self.URL}{consulta}"))}

        self.assertEqual(ids(""), {entregado.pk, pendiente.pk, cancelado.pk})
        self.assertEqual(ids("?entregado=true"), {entregado.pk})
        self.assertEqual(ids("?entregado=false"), {pendiente.pk, cancelado.pk})
        self.assertEqual(ids("?entregado=%20TRUE%20"), {entregado.pk})
        # Pendientes de entrega: activos y sin fecha.
        self.assertEqual(ids("?estado=ACTIVO&entregado=false"), {pendiente.pk})
        for valor in ("si", "1", ""):
            with self.subTest(entregado=valor):
                resp = self._api().get(f"{self.URL}?entregado={valor}")
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(resp.json(), {"entregado": ["Usa true o false."]})

    def test_recibio_admite_hasta_150_caracteres(self):
        despacho = self._despacho()
        resp = self._entregar(despacho, {"recibio": "x" * 151})
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"recibio": "Admite hasta 150 caracteres (tiene 151)."})
        self._sin_entrega(despacho)
        resp = self._entregar(despacho, {"recibio": "x" * 150})
        self.assertEqual(resp.status_code, 200, resp.content)
        despacho.refresh_from_db()
        self.assertEqual(despacho.recibio, "x" * 150)

    def test_fecha_anterior_al_alta_400(self):
        from datetime import timedelta

        from django.utils import timezone

        from wms.models import Despacho, Packing

        alta = timezone.now() - timedelta(days=1)
        despacho = self._con_alta(alta)
        error = {"fecha_entrega": (
            "La fecha de entrega no puede ser anterior al alta del despacho "
            f"({timezone.localtime(alta):%Y-%m-%d %H:%M})."
        )}
        antes_del_alta = {"fecha_entrega": (alta - timedelta(hours=1)).isoformat()}
        resp = self._entregar(despacho, antes_del_alta)
        self.assertEqual((resp.status_code, resp.json()), (400, error))
        # Despacho antiguo sin ``created_at``: cuenta el alta de su packing.
        Despacho.objects.filter(pk=despacho.pk).update(created_at=None)
        Packing.objects.filter(pk=despacho.packing_id).update(created_at=alta)
        resp = self._entregar(despacho, antes_del_alta)
        self.assertEqual((resp.status_code, resp.json()), (400, error))
        self._sin_entrega(despacho)
        resp = self._entregar(despacho, {"fecha_entrega": (alta + timedelta(hours=1)).isoformat()})
        self.assertEqual(resp.status_code, 200, resp.content)


class LectoresRFIDApiTests(TestCase):
    """``/api/v1/wms/etiquetas-rfid/lectores/``: alta, lista y baja de lectores."""

    URL = "/api/v1/wms/etiquetas-rfid/lectores/"

    @classmethod
    def setUpTestData(cls):
        from seguridad.models import Permiso, UsuarioPermiso

        cls.empresa_a = Empresa.objects.create(codigo="lect-a", razon_social="Empresa A")
        cls.empresa_b = Empresa.objects.create(codigo="lect-b", razon_social="Empresa B")
        cls.sucursal_a = Sucursal.objects.create(empresa=cls.empresa_a, codigo="LA1", nombre="LA1")
        cls.sucursal_a2 = Sucursal.objects.create(empresa=cls.empresa_a, codigo="LA2", nombre="LA2")
        cls.sucursal_b = Sucursal.objects.create(empresa=cls.empresa_b, codigo="LB1", nombre="LB1")
        cls.lector_a = LectorRFID.objects.create(empresa=cls.empresa_a, sucursal=cls.sucursal_a, nombre="FX A")
        cls.lector_a2 = LectorRFID.objects.create(empresa=cls.empresa_a, sucursal=cls.sucursal_a2, nombre="FX A2")
        cls.lector_b = LectorRFID.objects.create(empresa=cls.empresa_b, sucursal=cls.sucursal_b, nombre="FX B")
        cls.admin_a = Usuario.objects.create(
            username="lect-admin-a", email="lect-admin-a@example.com", empresa=cls.empresa_a,
            sucursal_default=cls.sucursal_a, is_admin_empresa=True,
        )
        cls.admin_b = Usuario.objects.create(
            username="lect-admin-b", email="lect-admin-b@example.com", empresa=cls.empresa_b,
            sucursal_default=cls.sucursal_b, is_admin_empresa=True,
        )
        cls.lector_usuario = Usuario.objects.create(
            username="lect-scan-a", email="lect-scan-a@example.com", empresa=cls.empresa_a,
            sucursal_default=cls.sucursal_a,
        )
        permiso, _ = Permiso.objects.get_or_create(clave="R-WMS-SCANNER", defaults={"nombre": "R-WMS-SCANNER"})
        UsuarioPermiso.objects.create(
            usuario=cls.lector_usuario, permiso=permiso, tipo=UsuarioPermiso.TIPO_GRANT, empresa=cls.empresa_a,
        )
        cls.sin_permiso = Usuario.objects.create(
            username="lect-nada-a", email="lect-nada-a@example.com", empresa=cls.empresa_a,
            sucursal_default=cls.sucursal_a,
        )

    def _api(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def _post_fx(self, token):
        return self.client.post(
            f"/api/receive-scan/?token={token}",
            data=json.dumps([{"epcId": "AAAABBBBCCCCDDDDEEEE7777"}]),
            content_type="application/json",
        )

    # ── Lista ─────────────────────────────────────────────────────────

    def test_lista_solo_empresa_activa_con_url_fx_y_estado(self):
        resp = self._api(self.admin_a).get(self.URL)
        self.assertEqual(resp.status_code, 200)
        filas = resp.json()
        self.assertEqual([f["nombre"] for f in filas], ["FX A", "FX A2"])
        fila = filas[0]
        # El token solo existe como hash: en la lista va enmascarado.
        self.assertTrue(fila["url_fx"].endswith(f"/api/receive-scan/?token=••••{self.lector_a.token[-4:]}"))
        self.assertNotIn(self.lector_a.token, json.dumps(filas))
        self.assertEqual(fila["estado"], "SIN_CONEXION")
        self.assertIsNone(fila["ultima_conexion"])

    def test_lista_paginada_con_limit(self):
        data = self._api(self.admin_a).get(self.URL + "?limit=1").json()
        self.assertEqual(data["count"], 2)
        self.assertEqual(len(data["results"]), 1)

    def test_lista_consultas_constantes(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as antes:
            self._api(self.admin_a).get(self.URL)
        for i in range(10):
            LectorRFID.objects.create(empresa=self.empresa_a, sucursal=self.sucursal_a, nombre=f"extra-{i}")
        with CaptureQueriesContext(connection) as despues:
            self._api(self.admin_a).get(self.URL)
        self.assertEqual(len(antes), len(despues))

    def test_estado_leyendo_tras_lectura_del_fx(self):
        self.assertEqual(self._post_fx(self.lector_a.token).status_code, 200)
        fila = self._api(self.admin_a).get(f"{self.URL}{self.lector_a.pk}/").json()
        self.assertEqual(fila["estado"], "LEYENDO")
        self.assertIsNotNone(fila["ultima_lectura"])

    def test_no_admin_con_permiso_ve_solo_sus_sucursales(self):
        resp = self._api(self.lector_usuario).get(self.URL)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([f["nombre"] for f in resp.json()], ["FX A"])

    def test_sin_r_wms_scanner_403(self):
        self.assertEqual(self._api(self.sin_permiso).get(self.URL).status_code, 403)

    def test_otra_empresa_404(self):
        cliente = self._api(self.admin_b)
        self.assertEqual(cliente.get(f"{self.URL}{self.lector_a.pk}/").status_code, 404)
        self.assertEqual(cliente.delete(f"{self.URL}{self.lector_a.pk}/").status_code, 404)

    # ── Alta ──────────────────────────────────────────────────────────

    def test_alta_genera_token_y_url_fx(self):
        resp = self._api(self.admin_a).post(self.URL, {"nombre": "Anden 2", "ubicacion": "Puerta 2"}, format="json")
        self.assertEqual(resp.status_code, 201)
        lector = LectorRFID.objects.get(pk=resp.json()["id"])
        self.assertEqual(lector.empresa_id, self.empresa_a.pk)
        self.assertEqual(lector.sucursal_id, self.sucursal_a.pk)  # sucursal por defecto del usuario
        self.assertEqual(resp.json()["ubicacion"], "Puerta 2")
        # Al crear, la única vez que se ve completo; en la BD solo queda su hash.
        token = resp.json()["url_fx"].split("token=")[1]
        self.assertEqual(lector.token_hash, hash_token_lector(token))
        self.assertEqual(self._post_fx(token).status_code, 200)

    def test_alta_nombre_duplicado_400_sin_importar_mayusculas(self):
        resp = self._api(self.admin_a).post(self.URL, {"nombre": "fx a"}, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("nombre", resp.json())

    def test_alta_mismo_nombre_en_otra_empresa_si_vale(self):
        resp = self._api(self.admin_b).post(self.URL, {"nombre": "FX A"}, format="json")
        self.assertEqual(resp.status_code, 201)

    def test_alta_sucursal_de_otra_empresa_400(self):
        resp = self._api(self.admin_a).post(
            self.URL, {"nombre": "Nuevo", "sucursal": self.sucursal_b.pk}, format="json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("sucursal", resp.json())

    def test_no_admin_no_crea_ni_elimina(self):
        cliente = self._api(self.lector_usuario)
        self.assertEqual(cliente.post(self.URL, {"nombre": "x"}, format="json").status_code, 403)
        self.assertEqual(cliente.delete(f"{self.URL}{self.lector_a.pk}/").status_code, 403)

    # ── Baja (soft delete) ────────────────────────────────────────────

    def test_baja_invalida_token_y_conserva_lecturas(self):
        self.assertEqual(self._post_fx(self.lector_a.token).status_code, 200)
        cliente = self._api(self.admin_a)

        self.assertEqual(cliente.delete(f"{self.URL}{self.lector_a.pk}/").status_code, 204)

        self.assertEqual(self._post_fx(self.lector_a.token).status_code, 401)
        self.assertEqual(RfidScan.objects.filter(lector=self.lector_a).count(), 1)
        self.assertNotIn(self.lector_a.pk, [f["id"] for f in cliente.get(self.URL).json()])
        self.assertEqual(cliente.get(f"{self.URL}{self.lector_a.pk}/").status_code, 404)

    def test_baja_libera_el_nombre(self):
        cliente = self._api(self.admin_a)
        cliente.delete(f"{self.URL}{self.lector_a.pk}/")
        self.assertEqual(cliente.post(self.URL, {"nombre": "FX A"}, format="json").status_code, 201)

    def test_receive_scan_token_inventado_o_sin_token_401(self):
        self.assertEqual(self._post_fx("no-existe").status_code, 401)
        resp = self.client.post(
            "/api/receive-scan/", data=json.dumps([{"epcId": "AAAABBBBCCCCDDDDEEEE7778"}]),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(RfidScan.objects.count(), 0)


class LectorRFIDEscaneoPorLectorTests(TestCase):
    """``scans/?lector=`` con ``lector_id``/``lector_nombre`` y el aviso "en uso".

    Mismos datos que ``LectoresRFIDApiTests`` sin heredar (y repetir) sus tests."""

    URL = LectoresRFIDApiTests.URL
    setUpTestData = classmethod(LectoresRFIDApiTests.setUpTestData.__func__)
    _api = LectoresRFIDApiTests._api
    SCANS_URL = "/api/v1/wms/etiquetas-rfid/scans/"

    def _sembrar(self, lector, n, prefijo):
        RfidScan.objects.bulk_create(
            [RfidScan(empresa=lector.empresa, lector=lector, epc=f"{prefijo}{i:08d}") for i in range(n)]
        )

    def _en_uso(self, user, lector, **datos):
        return self._api(user).post(f"{self.URL}{lector.pk}/en-uso/", datos, format="json")

    # ── scans/?lector= ────────────────────────────────────────────────

    def test_scans_traen_lector_id_y_nombre(self):
        self._sembrar(self.lector_a, 1, "aaaa")
        scan = self._api(self.admin_a).get(self.SCANS_URL).json()["scans"][0]
        self.assertEqual(scan["lector_id"], self.lector_a.pk)
        self.assertEqual(scan["lector_nombre"], "FX A")

    def test_scans_filtra_por_lector(self):
        self._sembrar(self.lector_a, 2, "aaaa")
        self._sembrar(self.lector_a2, 3, "a2a2")
        cliente = self._api(self.admin_a)
        self.assertEqual(len(cliente.get(self.SCANS_URL).json()["scans"]), 5)
        solo = cliente.get(f"{self.SCANS_URL}?lector={self.lector_a2.pk}").json()["scans"]
        self.assertEqual({s["lector_id"] for s in solo}, {self.lector_a2.pk})
        self.assertEqual(len(solo), 3)

    def test_scans_lector_combinable_con_unicos(self):
        from django.utils import timezone

        RfidScan.objects.bulk_create(
            [RfidScan(empresa=self.empresa_a, lector=self.lector_a, epc="REPETIDO00001") for _ in range(3)]
            + [RfidScan(empresa=self.empresa_a, lector=self.lector_a2, epc="REPETIDO00001")]
        )
        # ``unicos`` sale de ``RfidLecturaUltima`` (#1460), que llena ``receive``: una
        # fila por lector y EPC con su última lectura.
        for lector in (self.lector_a, self.lector_a2):
            ultima = RfidScan.objects.filter(lector=lector).order_by("-id").first()
            RfidLecturaUltima.objects.create(
                empresa=self.empresa_a, lector=lector, epc=ultima.epc, scan=ultima, visto=timezone.now(),
            )
        url = f"{self.SCANS_URL}?lector={self.lector_a.pk}&unicos=1"
        scans = self._api(self.admin_a).get(url).json()["scans"]
        self.assertEqual(len(scans), 1)
        self.assertEqual(scans[0]["lector_id"], self.lector_a.pk)

    def test_scans_lector_no_numerico_400(self):
        resp = self._api(self.admin_a).get(f"{self.SCANS_URL}?lector=abc")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("lector", resp.json())

    def test_scans_lector_no_agrega_consultas(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        self._sembrar(self.lector_a, 5, "aaaa")
        cliente = self._api(self.admin_a)
        with CaptureQueriesContext(connection) as sin:
            cliente.get(self.SCANS_URL)
        with CaptureQueriesContext(connection) as con:
            cliente.get(f"{self.SCANS_URL}?lector={self.lector_a.pk}")
        self.assertEqual(len(sin), len(con))

    # ── En uso ────────────────────────────────────────────────────────

    def test_en_uso_lo_manda_quien_tiene_r_wms_scanner(self):
        resp = self._en_uso(self.lector_usuario, self.lector_a, pantalla="Recepcion", documento="REC-1")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["en_uso_por"]["pantalla"], "Recepcion")

        fila = self._api(self.admin_a).get(f"{self.URL}{self.lector_a.pk}/").json()
        self.assertEqual(fila["en_uso_por"]["usuario"], self.lector_usuario.email)  # sin nombre: su correo
        self.assertEqual(fila["en_uso_por"]["documento"], "REC-1")

    def test_en_uso_sin_permiso_403(self):
        self.assertEqual(self._en_uso(self.sin_permiso, self.lector_a).status_code, 403)

    def test_en_uso_otra_empresa_404(self):
        self.assertEqual(self._en_uso(self.admin_b, self.lector_a).status_code, 404)

    def test_en_uso_conserva_desde_mientras_late(self):
        primero = self._en_uso(self.lector_usuario, self.lector_a, pantalla="Recepcion").json()
        segundo = self._en_uso(self.lector_usuario, self.lector_a, pantalla="Recepcion").json()
        self.assertEqual(primero["en_uso_por"]["desde"], segundo["en_uso_por"]["desde"])

    def test_en_uso_expira_sin_latido(self):
        from datetime import timedelta

        from django.utils import timezone

        self._en_uso(self.lector_usuario, self.lector_a, pantalla="Recepcion")
        LectorRFID.objects.filter(pk=self.lector_a.pk).update(
            en_uso_latido=timezone.now() - timedelta(seconds=61)
        )
        fila = self._api(self.admin_a).get(f"{self.URL}{self.lector_a.pk}/").json()
        self.assertIsNone(fila["en_uso_por"])

    def test_en_uso_otro_usuario_lo_toma(self):
        self._en_uso(self.lector_usuario, self.lector_a, pantalla="Recepcion")
        self._en_uso(self.admin_a, self.lector_a, pantalla="Surtido")
        fila = self._api(self.admin_a).get(f"{self.URL}{self.lector_a.pk}/").json()
        self.assertEqual(fila["en_uso_por"]["pantalla"], "Surtido")

    def test_en_uso_pantalla_larga_400(self):
        self.assertEqual(self._en_uso(self.admin_a, self.lector_a, pantalla="x" * 51).status_code, 400)


class LectorRFIDBlindajeTests(TestCase):
    """Token con hash, límites de ``receive-scan``, dedupe, ``unicos`` y retención."""

    URL = LectoresRFIDApiTests.URL
    SCANS_URL = "/api/v1/wms/etiquetas-rfid/scans/"
    setUpTestData = classmethod(LectoresRFIDApiTests.setUpTestData.__func__)
    _api = LectoresRFIDApiTests._api

    def _post(self, token, payload):
        return self.client.post(
            f"/api/receive-scan/?token={token}",
            data=payload if isinstance(payload, str) else json.dumps(payload),
            content_type="application/json",
        )

    # ── Token ─────────────────────────────────────────────────────────

    def test_bd_no_guarda_el_token_en_claro(self):
        fila = LectorRFID.objects.filter(pk=self.lector_a.pk).values().get()
        self.assertNotIn(self.lector_a.token, json.dumps(fila, default=str))
        self.assertEqual(fila["token_hash"], hash_token_lector(self.lector_a.token))

    def test_regenerar_token_invalida_el_anterior(self):
        viejo = self.lector_a.token
        resp = self._api(self.admin_a).post(f"{self.URL}{self.lector_a.pk}/regenerar-token/")
        self.assertEqual(resp.status_code, 200)
        nuevo = resp.json()["url_fx"].split("token=")[1]
        self.assertNotEqual(nuevo, viejo)
        self.assertEqual(self._post(viejo, [{"epc": "AAAABBBBCCCC0001"}]).status_code, 401)
        self.assertEqual(self._post(nuevo, [{"epc": "AAAABBBBCCCC0001"}]).status_code, 200)

    def test_regenerar_token_solo_admin(self):
        resp = self._api(self.lector_usuario).post(f"{self.URL}{self.lector_a.pk}/regenerar-token/")
        self.assertEqual(resp.status_code, 403)

    # ── Límites de receive-scan ───────────────────────────────────────

    def test_payload_grande_413(self):
        resp = self._post(self.lector_a.token, "x" * (1024 * 1024 + 1))
        self.assertEqual(resp.status_code, 413)

    def test_demasiados_tags_413(self):
        resp = self._post(self.lector_a.token, [{"epc": f"AAAA{i:012X}"} for i in range(2001)])
        self.assertEqual(resp.status_code, 413)

    def test_rate_limit_429(self):
        from django.utils import timezone

        LectorRFID.objects.filter(pk=self.lector_a.pk).update(rl_conteo=600, rl_ventana=timezone.now())
        self.assertEqual(self._post(self.lector_a.token, []).status_code, 429)

    def test_rate_limit_se_reinicia_pasado_el_minuto(self):
        from datetime import timedelta

        from django.utils import timezone

        LectorRFID.objects.filter(pk=self.lector_a.pk).update(
            rl_conteo=600, rl_ventana=timezone.now() - timedelta(minutes=2)
        )
        self.assertEqual(self._post(self.lector_a.token, []).status_code, 200)

    def test_antena_y_rssi_fuera_de_rango_se_guardan_nulos(self):
        self._post(self.lector_a.token, [{"epc": "AAAABBBBCCCC0002", "antenna": 500, "rssi": 999}])
        scan = RfidScan.objects.get()
        self.assertIsNone(scan.antenna)
        self.assertIsNone(scan.rssi)

    def test_respuesta_sin_debug(self):
        data = self._post(self.lector_a.token, [{"epc": "AAAABBBBCCCC0003"}]).json()
        self.assertEqual(set(data), {"status", "count", "duplicadas"})

    # ── Dedupe y unicos ───────────────────────────────────────────────

    def test_misma_etiqueta_en_la_ventana_no_se_guarda_dos_veces(self):
        lote = [{"epc": "AAAABBBBCCCC0004"}, {"epc": "AAAABBBBCCCC0005"}]
        self.assertEqual(self._post(self.lector_a.token, lote).json()["count"], 2)
        segundo = self._post(self.lector_a.token, lote).json()
        self.assertEqual((segundo["count"], segundo["duplicadas"]), (0, 2))
        self.assertEqual(RfidScan.objects.count(), 2)
        self.assertEqual(RfidLecturaUltima.objects.count(), 2)

    def test_otro_lector_si_guarda_la_misma_etiqueta(self):
        lote = [{"epc": "AAAABBBBCCCC0006"}]
        self._post(self.lector_a.token, lote)
        self.assertEqual(self._post(self.lector_a2.token, lote).json()["count"], 1)

    def test_pasada_la_ventana_se_vuelve_a_guardar(self):
        from datetime import timedelta

        from django.utils import timezone

        lote = [{"epc": "AAAABBBBCCCC0007"}]
        self._post(self.lector_a.token, lote)
        RfidLecturaUltima.objects.update(visto=timezone.now() - timedelta(seconds=31))
        self.assertEqual(self._post(self.lector_a.token, lote).json()["count"], 1)
        self.assertEqual(RfidLecturaUltima.objects.count(), 1)  # upsert, no otra fila

    def test_unicos_por_lector_usa_la_ultima_lectura(self):
        from datetime import timedelta

        from django.utils import timezone

        lote = [{"epc": "AAAABBBBCCCC0008"}]
        self._post(self.lector_a.token, lote)
        RfidLecturaUltima.objects.update(visto=timezone.now() - timedelta(seconds=31))
        self._post(self.lector_a.token, lote)
        url = f"{self.SCANS_URL}?lector={self.lector_a.pk}&unicos=1"
        scans = self._api(self.admin_a).get(url).json()["scans"]
        self.assertEqual(len(scans), 1)
        self.assertEqual(scans[0]["id"], RfidLecturaUltima.objects.get().scan_id)

    # ── Aislamiento ───────────────────────────────────────────────────

    def test_scans_lector_de_otra_empresa_404(self):
        resp = self._api(self.admin_a).get(f"{self.SCANS_URL}?lector={self.lector_b.pk}")
        self.assertEqual(resp.status_code, 404)

    def test_scans_lector_de_sucursal_ajena_404(self):
        resp = self._api(self.lector_usuario).get(f"{self.SCANS_URL}?lector={self.lector_a2.pk}")
        self.assertEqual(resp.status_code, 404)

    def test_scans_lector_propio_sin_lecturas_200(self):
        resp = self._api(self.admin_a).get(f"{self.SCANS_URL}?lector={self.lector_a.pk}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["scans"], [])

    # ── Retención ─────────────────────────────────────────────────────

    def test_purga_lecturas_de_mas_de_30_dias(self):
        from datetime import timedelta

        from django.core.cache import cache
        from django.utils import timezone

        from wms.services.rfid_scan_service import purgar_lecturas_viejas

        self._post(self.lector_a.token, [{"epc": "AAAABBBBCCCC0009"}, {"epc": "AAAABBBBCCCC0010"}])
        vieja = RfidScan.objects.get(epc="AAAABBBBCCCC0009")
        RfidScan.objects.filter(pk=vieja.pk).update(created_at=timezone.now() - timedelta(days=31))
        cache.delete("wms:rfid:purga_lecturas")
        self.assertEqual(purgar_lecturas_viejas(), 1)
        self.assertEqual(list(RfidScan.objects.values_list("epc", flat=True)), ["AAAABBBBCCCC0010"])
        self.assertEqual(RfidLecturaUltima.objects.count(), 1)


class EtiquetasRFIDListadoDetalleEC989Tests(TestCase):
    """EC-989: listado ligero (sin ``etiquetas`` ni ``zpl_enviado``) y paginación
    opcional, detalle completo, ``cantidad`` de GET ``onboarding/``/``preview/`` con
    el tope y el mensaje del POST, y alcance por empresa activa."""

    URL = "/api/v1/wms/etiquetas-rfid/"
    CAMPOS_LISTA = [
        "id", "folio", "empresa", "sucursal", "usuario", "producto", "producto_variante",
        "producto_nombre", "producto_variante_nombre", "sku", "codigo_producto", "producto_cod_proscai", "cantidad",
        "rfid_mode", "printer_name", "printer_address", "status", "observaciones",
        "created_at", "updated_at",
    ]
    EPC = "000015D80438000188F0D54F"
    ZPL_VIEJO = "\n".join([
        "^XA", "^FO40,245^BCN,90,Y,N,N^FDPB01^FS",
        "^RB96,,,1", "^RS8,E", "^RFW,E", f"^FD{EPC}^FS",
        "^FO40,360^A0N,18,18^FDEPC^FS", "^XZ",
    ])
    # Rechazadas igual que en el POST: arriba del tope, cero, negativa, texto,
    # decimal y un dígito Unicode (antes 500 por ``str.isdigit``).
    INVALIDAS = ["10001", "0", "-1", "abc", "1.5", "²"]

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="ec989-a", razon_social="Empresa A")
        cls.otra_empresa = Empresa.objects.create(codigo="ec989-b", razon_social="Empresa B")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="A1", nombre="A1")
        cls.sucursal_2 = Sucursal.objects.create(empresa=cls.empresa, codigo="A2", nombre="A2")
        cls.sucursal_b = Sucursal.objects.create(empresa=cls.otra_empresa, codigo="B1", nombre="B1")
        cls.producto = Producto.objects.create(
            tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera", codigo="PB01"
        )
        cls.producto_b = Producto.objects.create(
            tipo=_tipo_producto(), empresa=cls.otra_empresa, nombre="Gorra", codigo="GB01"
        )
        cls.admin = Usuario.objects.create(
            username="ec989-admin", email="ec989-admin@example.com", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.operador = Usuario.objects.create(
            username="ec989-op", email="ec989-op@example.com", empresa=cls.empresa,
            sucursal_default=cls.sucursal,
        )
        cls.superusuario_b = Usuario.objects.create(
            username="ec989-su", email="ec989-su@example.com", empresa=cls.otra_empresa,
            is_superuser=True, is_staff=True,
        )
        cls.sin_empresa = Usuario.objects.create(username="ec989-nadie", email="ec989-nadie@example.com")

        cls.impresion = EtiquetaRFIDImpresion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, usuario=cls.admin, producto=cls.producto,
            cantidad=2, zpl_enviado=cls.ZPL_VIEJO,
        )
        EtiquetaRFIDDetalle.objects.create(
            impresion=cls.impresion, epc=cls.EPC, barcode_value="PB01", serial="0001"
        )
        EtiquetaRFIDDetalle.objects.create(
            impresion=cls.impresion, epc="000015D80438000288F0D54F", barcode_value="PB01", serial="0002"
        )
        cls.impresion_2 = EtiquetaRFIDImpresion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal_2, producto=cls.producto, cantidad=1, rfid_mode=False,
        )
        cls.impresion_3 = EtiquetaRFIDImpresion.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, producto=cls.producto, cantidad=1, rfid_mode=False,
        )
        cls.impresion_b = EtiquetaRFIDImpresion.objects.create(
            empresa=cls.otra_empresa, sucursal=cls.sucursal_b, producto=cls.producto_b, cantidad=1,
        )
        EtiquetaRFIDDetalle.objects.create(
            impresion=cls.impresion_b, epc="BBBB15D80438000188F0D54F", barcode_value="GB01"
        )

    def _api(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    # ── Listado ───────────────────────────────────────────────────────

    def test_listado_sin_etiquetas_ni_zpl_como_arreglo(self):
        with self.assertNumQueries(1):
            resp = self._api(self.admin).get(self.URL)
        self.assertEqual(resp.status_code, 200)
        datos = resp.json()
        self.assertIsInstance(datos, list)
        self.assertEqual(
            [f["id"] for f in datos], [self.impresion_3.pk, self.impresion_2.pk, self.impresion.pk]
        )
        for fila in datos:
            self.assertEqual(list(fila), self.CAMPOS_LISTA)
        fila = datos[-1]
        self.assertEqual(fila["folio"], f"LAB-{self.impresion.pk:06d}")
        self.assertEqual(fila["producto_nombre"], "Playera")
        self.assertEqual(fila["codigo_producto"], "PB01")
        self.assertEqual(fila["cantidad"], 2)

    def test_listado_paginado_con_limit_offset(self):
        with self.assertNumQueries(2):
            resp = self._api(self.admin).get(self.URL, {"limit": 2, "offset": 1})
        self.assertEqual(resp.status_code, 200)
        datos = resp.json()
        self.assertEqual(list(datos), ["count", "next", "previous", "results"])
        self.assertEqual(datos["count"], 3)
        self.assertEqual([f["id"] for f in datos["results"]], [self.impresion_2.pk, self.impresion.pk])
        self.assertEqual(list(datos["results"][0]), self.CAMPOS_LISTA)
        self.assertEqual(self._api(self.admin).get(self.URL, {"limit": "x"}).status_code, 400)

    def test_listado_operador_solo_sus_sucursales(self):
        datos = self._api(self.operador).get(self.URL).json()
        self.assertEqual([f["id"] for f in datos], [self.impresion_3.pk, self.impresion.pk])

    # ── Detalle ───────────────────────────────────────────────────────

    def test_detalle_con_epc_y_zpl_vigente(self):
        from wms.services.rfid_label_service import zpl_rfid_vigente

        with self.assertNumQueries(2):
            resp = self._api(self.admin).get(f"{self.URL}{self.impresion.pk}/")
        self.assertEqual(resp.status_code, 200)
        datos = resp.json()
        self.assertEqual(
            [c for c in datos if c not in ("etiquetas", "zpl_enviado")], self.CAMPOS_LISTA
        )
        self.assertEqual(datos["zpl_enviado"], zpl_rfid_vigente(self.ZPL_VIEJO))
        self.assertNotEqual(datos["zpl_enviado"], self.ZPL_VIEJO)
        self.assertEqual(
            [(e["epc"], e["serial"]) for e in datos["etiquetas"]],
            [(self.EPC, "0001"), ("000015D80438000288F0D54F", "0002")],
        )
        self.assertEqual(
            sorted(datos["etiquetas"][0]),
            sorted([
                "id", "impresion", "epc", "barcode_value", "serial", "estado", "leida_at",
                "created_at", "updated_at",
            ]),
        )

    # ── Alcance ───────────────────────────────────────────────────────

    def test_otra_empresa_404_en_detalle_y_fuera_del_listado(self):
        api = self._api(self.admin)
        self.assertEqual(api.get(f"{self.URL}{self.impresion_b.pk}/").status_code, 404)
        self.assertNotIn(self.impresion_b.pk, [f["id"] for f in api.get(self.URL).json()])
        self.assertNotIn(
            self.impresion_b.pk, [f["id"] for f in api.get(self.URL, {"limit": 10}).json()["results"]]
        )

    def test_superusuario_con_otra_empresa_activa(self):
        api = self._api(self.superusuario_b)
        self.assertEqual([f["id"] for f in api.get(self.URL).json()], [self.impresion_b.pk])
        self.assertEqual(api.get(f"{self.URL}{self.impresion.pk}/").status_code, 404)
        self.assertEqual(api.get(f"{self.URL}{self.impresion_b.pk}/").status_code, 200)

    def test_usuario_sin_empresa_no_ve_nada(self):
        api = self._api(self.sin_empresa)
        self.assertEqual(api.get(self.URL).json(), [])
        self.assertEqual(api.get(self.URL, {"limit": 5}).json()["count"], 0)
        self.assertEqual(api.get(f"{self.URL}{self.impresion.pk}/").status_code, 404)

    # ── cantidad en GET onboarding/ y preview/ ───────────────────────

    def test_preview_rechaza_cantidad_invalida(self):
        api = self._api(self.admin)
        for valor in self.INVALIDAS:
            with self.subTest(cantidad=valor):
                resp = api.get(f"{self.URL}preview/", {"producto": self.producto.pk, "cantidad": valor})
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(list(resp.json()), ["cantidad"])

    def test_onboarding_rechaza_cantidad_invalida_con_motivo(self):
        api = self._api(self.admin)
        for valor in self.INVALIDAS:
            with self.subTest(cantidad=valor):
                resp = api.get(f"{self.URL}onboarding/", {"producto": self.producto.pk, "cantidad": valor})
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(list(resp.json()), ["cantidad"])
                self.assertNotIn("Solicitud inválida", resp.content.decode())

    def test_get_y_post_rechazan_con_el_mismo_mensaje(self):
        from wms.services.rfid_label_service import MAX_CANTIDAD_ETIQUETAS

        api = self._api(self.admin)
        arriba = MAX_CANTIDAD_ETIQUETAS + 1
        post = api.post(self.URL, {"producto": self.producto.pk, "cantidad": arriba}, format="json")
        preview = api.get(f"{self.URL}preview/", {"producto": self.producto.pk, "cantidad": arriba})
        onboarding = api.get(f"{self.URL}onboarding/", {"producto": self.producto.pk, "cantidad": arriba})
        self.assertEqual(post.status_code, 400)
        self.assertIn(str(MAX_CANTIDAD_ETIQUETAS), post.json()["cantidad"][0])
        self.assertEqual(preview.json(), {"cantidad": post.json()["cantidad"]})
        self.assertEqual(onboarding.json(), {"cantidad": post.json()["cantidad"]})
        self.assertFalse(EtiquetaRFIDImpresion.objects.filter(cantidad=arriba).exists())

    def test_post_usa_el_tope_compartido(self):
        from wms.services.rfid_label_service import MAX_CANTIDAD_ETIQUETAS

        campo = EtiquetaRFIDCreateSerializer().fields["cantidad"]
        self.assertEqual((campo.min_value, campo.max_value), (1, MAX_CANTIDAD_ETIQUETAS))
        ok = EtiquetaRFIDCreateSerializer(data={"producto": self.producto.pk, "cantidad": MAX_CANTIDAD_ETIQUETAS})
        self.assertTrue(ok.is_valid(), ok.errors)

    def test_cantidad_valida_o_ausente_sigue_igual(self):
        api = self._api(self.admin)
        resp = api.get(f"{self.URL}preview/", {"producto": self.producto.pk, "cantidad": 3})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["cantidad"], 3)
        self.assertEqual(len(resp.json()["zpl_individual"]), 3)
        for params in ({}, {"cantidad": ""}):
            with self.subTest(params=params):
                resp = api.get(f"{self.URL}onboarding/", {"producto": self.producto.pk, **params})
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.json()["preview"]["cantidad"], 1)

    def test_onboarding_otros_errores_conservan_el_mensaje_generico(self):
        resp = self._api(self.admin).get(f"{self.URL}onboarding/", {"producto": self.producto_b.pk})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["error"], "Solicitud inválida. Verifica los datos enviados.")

    def test_acciones_propias_no_se_paginan(self):
        api = self._api(self.admin)
        buscar = api.get(f"{self.URL}buscar/", {"q": "Play", "limit": 1}).json()
        self.assertEqual(sorted(buscar), ["q", "resultados", "sucursal_ids"])
        onboarding = api.get(f"{self.URL}onboarding/", {"limit": 1}).json()
        self.assertNotIn("results", onboarding)
        self.assertIn("resultados", onboarding)
        preview = api.get(f"{self.URL}preview/", {"producto": self.producto.pk, "limit": 1}).json()
        self.assertIn("zpl_individual", preview)
        self.assertIn("scans", api.get(f"{self.URL}scans/", {"limit": 1}).json())

    def test_buscar_etiqueta_el_producto_con_su_identificador(self):
        """#1689: un producto sin variantes se ofrece como ``"<codigo> - <nombre>"`` aunque
        ``cod_proscai`` sea distinto; con ``codigo`` sólo de espacios, con ``cod_proscai``."""
        api = self._api(self.admin)
        overol = Producto.objects.create(
            tipo=_tipo_producto(), empresa=self.empresa, nombre="Overol", codigo="60001", cod_proscai="1FE00-NEG",
        )
        for codigo, esperado in [("60001", "60001 - Overol"), ("   ", "1FE00-NEG - Overol")]:
            with self.subTest(codigo=codigo):
                Producto.objects.filter(pk=overol.pk).update(codigo=codigo)
                resultados = api.get(f"{self.URL}buscar/", {"q": "Overol"}).json()["resultados"]
                self.assertEqual(
                    [(r["tipo"], r["producto_id"], r["label"]) for r in resultados],
                    [("producto", overol.pk, esperado)],
                )


class EtiquetasRFIDAlta201LigeraTests(TestCase):
    """#1488: los POST de impresión responden la fila ligera del listado, sin los EPC
    creados ni ``zpl_enviado``; ambos siguen en el detalle."""

    setUpTestData = EtiquetasRFIDListadoDetalleEC989Tests.__dict__["setUpTestData"]
    URL, EPC, ZPL_VIEJO = (
        EtiquetasRFIDListadoDetalleEC989Tests.URL, EtiquetasRFIDListadoDetalleEC989Tests.EPC,
        EtiquetasRFIDListadoDetalleEC989Tests.ZPL_VIEJO,
    )

    def test_los_tres_post_responden_la_fila_del_listado(self):
        api = APIClient()
        api.force_authenticate(self.admin)
        for accion in ("registrar-impresion/", "", "onboarding/"):
            with self.subTest(accion=accion):
                resp = api.post(f"{self.URL}{accion}", {
                    "producto": self.producto.pk, "cantidad": 3, "status": "EXITO", "zpl_enviado": "^XA^XZ",
                }, format="json")
                self.assertEqual(resp.status_code, 201, resp.content)
                datos = resp.json()
                self.assertEqual(list(datos), EtiquetasRFIDListadoDetalleEC989Tests.CAMPOS_LISTA)
                self.assertEqual((datos["cantidad"], datos["status"]), (3, "EXITO"))
                fila = next(f for f in api.get(self.URL).json() if f["id"] == datos["id"])
                self.assertEqual(datos, fila)
                detalle = api.get(f"{self.URL}{datos['id']}/").json()
                self.assertEqual(len(detalle["etiquetas"]), 3)
                self.assertEqual(detalle["zpl_enviado"], "^XA^XZ")


class EtiquetasRFIDListadoServidorEC989Tests(TestCase):
    """EC-989 (modo servidor del historial): ``?search=`` (folio, SKU, producto,
    variante), ``?status=`` y ``?ordering=`` en el listado, combinados con
    ``?limit=&offset=``, siempre dentro de la empresa activa."""

    URL = "/api/v1/wms/etiquetas-rfid/"

    @classmethod
    def setUpTestData(cls):
        from datetime import timedelta

        from django.utils import timezone

        from catalogo.models import Color, ProductoVariante, Talla

        cls.empresa = Empresa.objects.create(codigo="ec989s-a", razon_social="Empresa A")
        cls.otra_empresa = Empresa.objects.create(codigo="ec989s-b", razon_social="Empresa B")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="SA1", nombre="SA1")
        cls.sucursal_b = Sucursal.objects.create(empresa=cls.otra_empresa, codigo="SB1", nombre="SB1")
        color = Color.objects.create(nombre="AZUL EC989", codigo="AZ9", codigo_hex="#0000FF")
        talla = Talla.objects.create(nombre="M EC989")
        cls.polo = Producto.objects.create(
            tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera Polo", codigo="PP01"
        )
        cls.gorra = Producto.objects.create(
            tipo=_tipo_producto(), empresa=cls.empresa, nombre="Gorra Trucker", codigo="GT01"
        )
        cls.variante = ProductoVariante.objects.create(
            producto=cls.polo, empresa=cls.empresa, color=color, talla=talla,
            nombre="Polo azul mediana", sku="PP01-AZ-M", precio_base=Decimal("100"),
        )
        # El nombre compuesto lo puede reescribir ``save()``: se fija sin pasar por él.
        ProductoVariante.objects.filter(pk=cls.variante.pk).update(nombre="Polo azul mediana")
        polo_b = Producto.objects.create(
            tipo=_tipo_producto(), empresa=cls.otra_empresa, nombre="Playera Polo B", codigo="PP01B"
        )
        variante_b = ProductoVariante.objects.create(
            producto=polo_b, empresa=cls.otra_empresa, color=color, talla=talla,
            nombre="Polo azul mediana B", sku="PP01-AZ-B", precio_base=Decimal("100"),
        )
        cls.admin = Usuario.objects.create(
            username="ec989s-admin", email="ec989s-admin@example.com", empresa=cls.empresa,
            sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        cls.superusuario_b = Usuario.objects.create(
            username="ec989s-su", email="ec989s-su@example.com", empresa=cls.otra_empresa,
            is_superuser=True, is_staff=True,
        )

        def impresion(empresa, sucursal, producto, variante, status, cantidad, horas):
            obj = EtiquetaRFIDImpresion.objects.create(
                empresa=empresa, sucursal=sucursal, producto=producto, producto_variante=variante,
                status=status, cantidad=cantidad, rfid_mode=False,
            )
            # ``created_at`` fijo: el orden por fecha no depende de microsegundos.
            EtiquetaRFIDImpresion.objects.filter(pk=obj.pk).update(
                created_at=timezone.now() - timedelta(hours=horas)
            )
            return obj

        E = EtiquetaRFIDImpresion.Estatus
        cls.i1 = impresion(cls.empresa, cls.sucursal, cls.polo, cls.variante, E.EXITO, 5, 40)
        cls.i2 = impresion(cls.empresa, cls.sucursal, cls.gorra, None, E.FALLIDO, 1, 30)
        cls.i3 = impresion(cls.empresa, cls.sucursal, cls.polo, cls.variante, E.PENDIENTE, 3, 20)
        cls.i4 = impresion(cls.empresa, cls.sucursal, cls.gorra, None, E.EXITO, 10, 10)
        cls.ib = impresion(cls.otra_empresa, cls.sucursal_b, polo_b, variante_b, E.EXITO, 7, 5)

    def _ids(self, params, user=None):
        client = APIClient()
        client.force_authenticate(user or self.admin)
        resp = client.get(self.URL, params)
        self.assertEqual(resp.status_code, 200, resp.content)
        datos = resp.json()
        filas = datos["results"] if isinstance(datos, dict) else datos
        return [f["id"] for f in filas]

    # ── search ────────────────────────────────────────────────────────

    def test_search_por_folio(self):
        self.assertEqual(self._ids({"search": f"LAB-{self.i3.pk:06d}"}), [self.i3.pk])
        # Sin distinguir mayúsculas; sólo las de la empresa activa.
        self.assertEqual(
            self._ids({"search": "lab-"}), [self.i4.pk, self.i3.pk, self.i2.pk, self.i1.pk]
        )

    def test_folio_sql_igual_al_de_python(self):
        """La expresión de búsqueda arma el mismo texto que ``folio`` (``LAB-{pk:06d}``),
        también arriba de 6 dígitos, donde ``LPAD`` recortaría."""
        from django.db.models import IntegerField, Value

        from wms.api.etiquetas_rfid_listado import folio_sql

        for pk in (1, 42, 999999, 1000000, 12345678):
            with self.subTest(pk=pk):
                folio = (
                    EtiquetaRFIDImpresion.objects.filter(pk=self.i1.pk)
                    .annotate(f=folio_sql(Value(pk, output_field=IntegerField())))
                    .values_list("f", flat=True)
                    .get()
                )
                self.assertEqual(folio, f"LAB-{pk:06d}")
        self.assertEqual(self.i1.folio, f"LAB-{self.i1.pk:06d}")

    def test_search_por_sku_producto_y_variante(self):
        self.assertEqual(self._ids({"search": "pp01-az"}), [self.i3.pk, self.i1.pk])
        self.assertEqual(self._ids({"search": "GORRA"}), [self.i4.pk, self.i2.pk])
        self.assertEqual(self._ids({"search": "azul mediana"}), [self.i3.pk, self.i1.pk])
        self.assertEqual(self._ids({"search": "no-existe"}), [])

    def test_search_no_cruza_empresas(self):
        # ``PP01-AZ-B`` y "Polo azul mediana B" son de la otra empresa.
        self.assertNotIn(self.ib.pk, self._ids({"search": "PP01-AZ"}))
        self.assertNotIn(self.ib.pk, self._ids({"search": f"LAB-{self.ib.pk:06d}"}))
        self.assertEqual(self._ids({"search": "PP01-AZ"}, user=self.superusuario_b), [self.ib.pk])
        self.assertEqual(self._ids({"search": f"LAB-{self.i1.pk:06d}"}, user=self.superusuario_b), [])

    # ── status ────────────────────────────────────────────────────────

    def test_status_uno_o_varios(self):
        self.assertEqual(self._ids({"status": "EXITO"}), [self.i4.pk, self.i1.pk])
        self.assertEqual(self._ids({"status": "pendiente,FALLIDO"}), [self.i3.pk, self.i2.pk])
        self.assertEqual(len(self._ids({"status": ""})), 4)

    def test_status_invalido_400(self):
        client = APIClient()
        client.force_authenticate(self.admin)
        for valor in ("NADA", "EXITO,NADA", ","):
            with self.subTest(status=valor):
                resp = client.get(self.URL, {"status": valor})
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(list(resp.json()), ["status"])

    # ── ordering ──────────────────────────────────────────────────────

    def test_orden_por_defecto_mas_reciente_primero(self):
        self.assertEqual(self._ids({}), [self.i4.pk, self.i3.pk, self.i2.pk, self.i1.pk])
        # Un campo fuera de la lista blanca se ignora (queda el orden por defecto).
        self.assertEqual(
            self._ids({"ordering": "zpl_enviado"}), [self.i4.pk, self.i3.pk, self.i2.pk, self.i1.pk]
        )

    def test_ordering_por_columnas(self):
        i1, i2, i3, i4 = self.i1.pk, self.i2.pk, self.i3.pk, self.i4.pk
        casos = {
            "folio": [i1, i2, i3, i4],
            "-folio": [i4, i3, i2, i1],
            "cantidad": [i2, i3, i1, i4],
            "-cantidad": [i4, i1, i3, i2],
            "created_at": [i1, i2, i3, i4],
            "-created_at": [i4, i3, i2, i1],
            "producto_nombre": [i2, i4, i1, i3],
            "status": [i1, i4, i2, i3],
            # Sin variante (NULL) al final en ambas direcciones; empate por id.
            "sku": [i1, i3, i2, i4],
            "-sku": [i3, i1, i4, i2],
            "producto_variante_nombre": [i1, i3, i2, i4],
            "-producto_variante_nombre": [i3, i1, i4, i2],
        }
        for ordering, esperado in casos.items():
            with self.subTest(ordering=ordering):
                self.assertEqual(self._ids({"ordering": ordering}), esperado)

    def test_ordering_con_el_desempate_del_front(self):
        """``useServerTable`` manda ``ordering=<campo>,-id`` (``tiebreaker: "-id"``):
        el ``-id`` se respeta en los empates, también en órdenes ascendentes."""
        from catalogo.models import ProductoVariante

        # i5 empata con i3 en cantidad y con i1/i3 en SKU.
        i5 = EtiquetaRFIDImpresion.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, producto=self.polo,
            producto_variante=ProductoVariante.objects.get(pk=self.variante.pk),
            status=EtiquetaRFIDImpresion.Estatus.EXITO, cantidad=3, rfid_mode=False,
        )
        i1, i2, i3, i4, i5 = self.i1.pk, self.i2.pk, self.i3.pk, self.i4.pk, i5.pk
        casos = {
            "cantidad,-id": [i2, i5, i3, i1, i4],
            "-cantidad,-id": [i4, i1, i5, i3, i2],
            "sku,-id": [i5, i3, i1, i4, i2],
            "-sku,-id": [i5, i3, i1, i4, i2],
            "folio,-id": [i1, i2, i3, i4, i5],
            "-folio,-id": [i5, i4, i3, i2, i1],
        }
        for ordering, esperado in casos.items():
            with self.subTest(ordering=ordering):
                self.assertEqual(self._ids({"ordering": ordering}), esperado)
        # Con paginación, el empate de ``cantidad`` (i5, i3) no se parte ni se repite.
        primera = self._ids({"ordering": "cantidad,-id", "limit": 2, "offset": 0})
        segunda = self._ids({"ordering": "cantidad,-id", "limit": 2, "offset": 2})
        self.assertEqual(primera + segunda, [i2, i5, i3, i1])

    # ── combinados con paginación ─────────────────────────────────────

    def test_search_status_y_ordering_con_paginacion(self):
        client = APIClient()
        client.force_authenticate(self.admin)
        with self.assertNumQueries(2):
            resp = client.get(
                self.URL, {"search": "lab", "ordering": "cantidad", "limit": 2, "offset": 2}
            )
        datos = resp.json()
        self.assertEqual(datos["count"], 4)
        self.assertEqual([f["id"] for f in datos["results"]], [self.i1.pk, self.i4.pk])
        self.assertNotIn("zpl_enviado", datos["results"][0])

        datos = client.get(
            self.URL, {"status": "EXITO", "ordering": "-cantidad", "limit": 1, "offset": 1}
        ).json()
        self.assertEqual(datos["count"], 2)
        self.assertEqual([f["id"] for f in datos["results"]], [self.i1.pk])

        datos = client.get(
            self.URL, {"search": "polo", "status": "PENDIENTE,EXITO", "ordering": "-folio", "limit": 10}
        ).json()
        self.assertEqual(datos["count"], 2)
        self.assertEqual([f["id"] for f in datos["results"]], [self.i3.pk, self.i1.pk])

    def test_detalle_ignora_los_parametros_del_listado(self):
        client = APIClient()
        client.force_authenticate(self.admin)
        resp = client.get(
            f"{self.URL}{self.i1.pk}/", {"status": "FALLIDO", "search": "zzz", "ordering": "sku"}
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["id"], self.i1.pk)
        self.assertEqual(client.get(f"{self.URL}{self.ib.pk}/", {"search": "PP01"}).status_code, 404)


def _conceder_codigos(user, *claves):
    from seguridad.models import Permiso, UsuarioPermiso

    for clave in claves:
        permiso, _ = Permiso.objects.get_or_create(clave=clave, defaults={"nombre": clave})
        UsuarioPermiso.objects.create(
            usuario=user, permiso=permiso, tipo=UsuarioPermiso.TIPO_GRANT, empresa=user.empresa,
        )


def _usuario_wms(empresa, sucursal, nombre, *claves, **extra):
    user = Usuario.objects.create(
        username=f"ec986-{nombre}", email=f"ec986-{nombre}@example.com", empresa=empresa,
        sucursal_default=sucursal, **extra,
    )
    _conceder_codigos(user, *claves)
    return user


def _packing_wms(d, folio, renglones=(), *, pedido=None, sucursal=None, operador=None, **campos):
    """Packing del fixture ``_documentos_wms``; ``renglones`` son ``cantidad`` o
    ``(cantidad, número de caja)``."""
    from wms.models import Packing, PackingCaja, PackingDetalle

    packing = Packing.objects.create(
        folio=folio, empresa=d["empresa"], sucursal=sucursal or d["sucursal"],
        pedido=pedido or d["pedido"], picking=d["picking"], operador=operador or d["usuario"],
        usuario=d["usuario"], **campos,
    )
    cajas = {}
    for renglon in renglones:
        cantidad, numero = renglon if isinstance(renglon, tuple) else (renglon, None)
        if numero is not None and numero not in cajas:
            cajas[numero] = PackingCaja.objects.create(packing=packing, numero=numero)
        PackingDetalle.objects.create(
            packing=packing, picking_detalle=d["pk_catalogo"], cantidad_empacada=Decimal(str(cantidad)),
            caja=cajas.get(numero),
        )
    return packing


def _despacho_wms(d, packing, **campos):
    """Despacho con todos los renglones de ``packing``."""
    from wms.models import Despacho, DespachoDetalle

    creado = campos.pop("creado", None)
    despacho = Despacho.objects.create(packing=packing, usuario=d["usuario"], **campos)
    for renglon in packing.packing_detalle.all():
        DespachoDetalle.objects.create(despacho=despacho, packing_detalle=renglon)
    if creado is not None:  # ``auto_now_add``: sólo se cambia con ``update``
        Despacho.objects.filter(pk=despacho.pk).update(created_at=creado)
    return despacho


class LecturaPackingsDespachosEC986Tests(TestCase):
    """EC-986: los GET piden el código de su pantalla en el front (lectura plana); el
    detalle y el PDF de packing, además, los de ``/orders/[id]``, desde donde también se
    abren. Los ``onboarding/`` piden el código del alta."""

    @classmethod
    def setUpTestData(cls):
        cls.d = _documentos_wms("A")
        cls.packing = cls.d["packing"]
        cls.despacho = _despacho_wms(cls.d, cls.packing)
        base = "/api/v1/wms"
        cls.seccion_packing = (
            f"{base}/packings/", f"{base}/packings/?vista=lista&limit=5", f"{base}/packings/kpis/",
        )
        # El PDF trae lo mismo que el detalle: siempre la misma respuesta.
        cls.detalle_packing = (
            f"{base}/packings/{cls.packing.pk}/", f"{base}/packings/{cls.packing.pk}/pdf/",
        )
        cls.alta_packing = (f"{base}/packings/onboarding/",)
        cls.alta_envio = (f"{base}/despachos/onboarding/",)
        cls.seccion_envio = (
            f"{base}/despachos/", f"{base}/despachos/?vista=lista&limit=5", f"{base}/despachos/filtros/",
            f"{base}/despachos/{cls.despacho.pk}/",
        )
        cls.todas = (
            cls.seccion_packing + cls.detalle_packing + cls.seccion_envio + cls.alta_packing + cls.alta_envio
        )

    def _usuario(self, nombre, *claves, **extra):
        return _usuario_wms(self.d["empresa"], self.d["sucursal"], nombre, *claves, **extra)

    def _permitidas(self, user):
        api = _api_de(user)
        estados = {url: api.get(url).status_code for url in self.todas}
        self.assertLessEqual(set(estados.values()), {200, 403}, estados)
        return {url for url, estado in estados.items() if estado == 200}

    def test_cada_codigo_abre_solo_su_seccion(self):
        casos = {
            "sin": ((), set()),
            # El de módulo sólo abre ``/wms``, igual que en el front.
            "modulo": (("R-WMS",), set()),
            # Escribir no da lectura: son códigos distintos también en el front.
            "alta-packing": (("C-WMS-PACKING",), set(self.alta_packing)),
            "alta-envio": (("C-WMS-ENVIO",), set(self.alta_envio)),
            "packing": (("R-WMS-PACKING",), {*self.seccion_packing, *self.detalle_packing}),
            # ``R-WMS-ENVIO`` es uno de los códigos de ``/orders/[id]``.
            "envio": (("R-WMS-ENVIO",), {*self.seccion_envio, *self.detalle_packing}),
        }
        for nombre, (claves, esperadas) in casos.items():
            with self.subTest(nombre=nombre):
                self.assertEqual(self._permitidas(self._usuario(nombre, *claves)), esperadas)

    def test_los_codigos_del_pedido_abren_solo_el_detalle_de_packing(self):
        from nucleo.permisos import CODIGOS_PEDIDO_NEUTRO

        for clave in set(CODIGOS_PEDIDO_NEUTRO) - {"R-WMS-PACKING", "R-WMS-ENVIO"}:
            with self.subTest(clave=clave):
                self.assertEqual(
                    self._permitidas(self._usuario(clave.lower(), clave)), set(self.detalle_packing),
                )

    def test_admin_y_superusuario_pasan_sin_codigo(self):
        for extra in ({"is_admin_empresa": True}, {"is_superuser": True}):
            with self.subTest(**extra):
                user = self._usuario(next(iter(extra)), **extra)
                self.assertEqual(self._permitidas(user), set(self.todas))

    def test_un_deny_gana_y_el_codigo_de_otra_empresa_no_cuenta(self):
        from seguridad.models import Permiso, UsuarioPermiso

        negado = self._usuario("deny", "R-WMS-PACKING")
        UsuarioPermiso.objects.create(
            usuario=negado, permiso=Permiso.objects.get(clave="R-WMS-PACKING"),
            tipo=UsuarioPermiso.TIPO_DENY, empresa=self.d["empresa"],
        )
        self.assertEqual(self._permitidas(negado), set())

        otra = Empresa.objects.create(codigo="ec986-otra", razon_social="Otra SA")
        ajeno = self._usuario("ajeno", "R-WMS-PACKING", "R-WMS-ENVIO")
        ajeno.overrides_permisos.update(empresa=otra)
        self.assertEqual(self._permitidas(ajeno), set())

    def test_sin_sesion_no_entra(self):
        for url in self.todas:
            with self.subTest(url=url):
                self.assertIn(APIClient().get(url).status_code, (401, 403))

    def test_el_pdf_conserva_su_alcance(self):
        """El código no abre el PDF de otra empresa ni el de otra sucursal: 404, como el detalle."""
        ajena = _documentos_wms("B")
        otra = Sucursal.objects.create(empresa=self.d["empresa"], codigo="SA2", nombre="Sucursal A2")
        de_otra_sucursal = _usuario_wms(self.d["empresa"], otra, "otra-suc", "R-WMS-PACKING")
        for user, packing in (
            (self._usuario("pdf", "R-WMS-PACKING"), ajena["packing"]),
            (self._usuario("pdf-super", is_superuser=True), ajena["packing"]),
            (de_otra_sucursal, self.packing),
        ):
            with self.subTest(user=user.username):
                resp = _api_de(user).get(f"/api/v1/wms/packings/{packing.pk}/pdf/")
                self.assertEqual(resp.status_code, 404)
        resp = _api_de(self._usuario("pdf-ok", "R-WMS-PACKING")).get(f"/api/v1/wms/packings/{self.packing.pk}/pdf/")
        self.assertEqual((resp.status_code, resp["Content-Type"]), (200, "application/pdf"))

    def test_preflight_cors_no_da_403(self):
        """El preflight del navegador (sin sesión) lo contesta ``CorsMiddleware`` antes de
        llegar a la vista y a ``LecturaPorCodigo``."""
        from django.conf import settings
        from django.test import Client

        origenes = (settings.FRONTEND_ORIGINS_PRODUCCION[0], settings.FRONTEND_ORIGINS_DESARROLLO[0])
        casos = [(url.split("?")[0], "GET") for url in self.todas] + [
            (f"/api/v1/wms/{recurso}/{accion}", "POST")
            for recurso in ("packings", "despachos") for accion in ("", "onboarding/")
        ]
        for origen in origenes:
            for url, metodo in casos:
                with self.subTest(origen=origen, url=url, metodo=metodo):
                    resp = Client().options(
                        url, secure=True, HTTP_ORIGIN=origen, HTTP_ACCESS_CONTROL_REQUEST_METHOD=metodo,
                        HTTP_ACCESS_CONTROL_REQUEST_HEADERS="authorization,content-type",
                    )
                    self.assertEqual(resp.status_code, 200)
                    self.assertEqual(resp["Access-Control-Allow-Origin"], origen)
                    self.assertIn(metodo, resp["Access-Control-Allow-Methods"])
                    self.assertIn("authorization", resp["Access-Control-Allow-Headers"])
        # Un origen fuera de la lista no recibe el permiso.
        resp = Client().options(
            casos[0][0], secure=True, HTTP_ORIGIN="https://ajeno.example.com",
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="GET",
        )
        self.assertNotIn("Access-Control-Allow-Origin", resp)

    def test_metodo_no_declarado_es_405(self):
        """Como antes de los permisos de lectura, con o sin códigos; sin sesión, 401/403."""
        usuarios = (self._usuario("405-super", is_superuser=True), self._usuario("405-sin"))
        detalles = (
            f"/api/v1/wms/packings/{self.packing.pk}/", f"/api/v1/wms/despachos/{self.despacho.pk}/",
        )
        casos = [(url, metodo) for url in detalles for metodo in ("delete", "put", "patch", "post")] + [
            (f"{detalles[0]}cancelar/", "get"), (f"{detalles[1]}entregar/", "get"),
            (self.seccion_packing[-1], "post"), (self.seccion_envio[2], "post"),
            (self.seccion_packing[0], "delete"), (self.seccion_envio[0], "delete"),
        ]
        for url, metodo in casos:
            for user in usuarios:
                with self.subTest(url=url, metodo=metodo, user=user.username):
                    resp = getattr(_api_de(user), metodo)(url, {}, format="json")
                    self.assertEqual(resp.status_code, 405, resp.content)
            with self.subTest(url=url, metodo=metodo, user="anónimo"):
                self.assertIn(getattr(APIClient(), metodo)(url).status_code, (401, 403))
        self.packing.refresh_from_db()
        self.despacho.refresh_from_db()

    def test_options_sin_preflight_no_da_403_ni_datos(self):
        """``OPTIONS`` sin ``Access-Control-Request-Method`` llega a la vista: describe el
        endpoint sin pedir el código de lectura y sin traer el documento."""
        usuarios = (self._usuario("opt-super", is_superuser=True), self._usuario("opt-sin"))
        for url in self.todas:
            for user in usuarios:
                with self.subTest(url=url, user=user.username):
                    resp = _api_de(user).options(url)
                    self.assertEqual(resp.status_code, 200)
                    self.assertNotIn(self.packing.folio, resp.content.decode())
            with self.subTest(url=url, user="anónimo"):
                self.assertIn(APIClient().options(url).status_code, (401, 403))

    def test_head_pide_el_mismo_codigo_que_get(self):
        """Quitar el código fuera de las acciones no abre ninguna lectura por ``HEAD``."""
        for nombre, claves in (
            ("sin", ()), ("packing", ("R-WMS-PACKING",)), ("envio", ("R-WMS-ENVIO",)),
            ("altas", ("C-WMS-PACKING", "C-WMS-ENVIO")),
        ):
            api = _api_de(self._usuario(f"head-{nombre}", *claves))
            for url in self.todas:
                with self.subTest(nombre=nombre, url=url):
                    self.assertEqual(api.head(url).status_code, api.get(url).status_code)

    def test_las_escrituras_no_piden_el_codigo_de_lectura(self):
        """Sin ``R-*``, cada escritura sigue con su propia regla (aquí, hasta validar el body)."""
        api = _api_de(self._usuario("escritor", "C-WMS-PACKING", "C-WMS-ENVIO", "WMS-CANCELAR"))
        for url in (
            "/api/v1/wms/packings/", "/api/v1/wms/packings/onboarding/",
            f"/api/v1/wms/packings/{self.packing.pk}/cancelar/",
            "/api/v1/wms/despachos/", "/api/v1/wms/despachos/onboarding/",
            f"/api/v1/wms/despachos/{self.despacho.pk}/cancelar/",
        ):
            with self.subTest(url=url):
                self.assertEqual(api.post(url, {}, format="json").status_code, 400)
        resp = api.post(f"/api/v1/wms/despachos/{self.despacho.pk}/entregar/", {}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)


class AltaPackingsDespachosEC986Tests(_SurtidoPorEmpacarTestCase):
    """EC-986: el alta y su ``onboarding/`` (GET y POST) piden ``C-WMS-PACKING`` o
    ``C-WMS-ENVIO``, como los botones del front. El código no amplía el alcance."""

    BASE = "/api/v1/wms"

    def _usuario(self, nombre, *claves, **extra):
        return _usuario_wms(self.empresa, self.sucursal, nombre, *claves, **extra)

    def _body_packing(self):
        return {
            "picking": self.picking.pk,
            "packing_detalle": [{"picking_detalle": self.linea_m.pk, "cantidad_empacada": "1"}],
        }

    def _body_despacho(self, packing):
        return {
            "packing": packing["id"], "tipo_envio": "PAQUETERIA", "paqueteria": "ESTAFETA", "guia": "G-986",
            "despacho_detalle": [{"packing_detalle": x["id"]} for x in packing["packing_detalle"]],
        }

    def _casos(self):
        """``(url, código, body válido)`` de las cuatro altas."""
        for accion in ("", "onboarding/"):
            yield f"{self.BASE}/packings/{accion}", "C-WMS-PACKING", self._body_packing()
            yield (
                f"{self.BASE}/despachos/{accion}", "C-WMS-ENVIO",
                self._body_despacho(self._empacar_ok((self.linea_m, 1))),
            )

    @staticmethod
    def _escrito():
        """Lo que escriben las altas, inventario incluido."""
        from inventarios.models import Existencia, MovimientoInventario
        from wms.models import Despacho, DespachoDetalle, Packing, PackingDetalle

        modelos = (Packing, PackingDetalle, Despacho, DespachoDetalle, MovimientoInventario)
        existencias = sorted(Existencia.objects.values_list("pk", "cantidad"))
        return [m.objects.count() for m in modelos], existencias

    def _assert_403(self, resp, codigo):
        self.assertEqual(resp.status_code, 403, resp.content)
        self.assertEqual(resp.json(), {"detail": f"No tienes permiso para esta acción ({codigo})."})

    def test_un_usuario_con_solo_el_codigo_da_de_alta(self):
        for n, (url, codigo, body) in enumerate(self._casos()):
            with self.subTest(url=url):
                resp = _api_de(self._usuario(f"alta-{n}", codigo)).post(url, body, format="json")
                self.assertEqual(resp.status_code, 201, resp.content)

    def test_head_en_onboarding_es_lectura(self):
        """DRF manda ``HEAD`` al handler del GET: nunca entra a la rama del alta, ni con
        un body válido. Pide el mismo código que el GET (picking desde EC-987)."""
        casos = [(url, codigo, body) for url, codigo, body in self._casos() if url.endswith("onboarding/")]
        con_codigos = _api_de(self._usuario("head-alta", "C-WMS-PACKING", "C-WMS-ENVIO", "C-WMS-PICKING"))
        sin_codigos = _api_de(self._usuario("head-sin", "R-WMS-PACKING", "R-WMS-ENVIO"))
        antes = self._escrito()
        for url, codigo, body in [*casos, (f"{self.BASE}/pickings/onboarding/", "C-WMS-PICKING", {})]:
            with self.subTest(url=url):
                self.assertEqual(con_codigos.head(url).status_code, 200)
                resp = con_codigos.generic("HEAD", url, json.dumps(body), content_type="application/json")
                self.assertEqual(resp.status_code, 200)
                self._assert_403(sin_codigos.get(url), codigo)
                self.assertEqual(sin_codigos.head(url).status_code, 403)
        self.assertEqual(self._escrito(), antes)

    def test_admin_y_superusuario_dan_de_alta_sin_codigo(self):
        for extra in ({"is_admin_empresa": True}, {"is_superuser": True}):
            api = _api_de(self._usuario(next(iter(extra)), **extra))
            for url in (f"{self.BASE}/packings/onboarding/", f"{self.BASE}/despachos/onboarding/"):
                with self.subTest(url=url, **extra):
                    self.assertEqual(api.get(url).status_code, 200)
            for recurso in ("packings", "despachos"):
                for accion in ("", "onboarding/"):
                    with self.subTest(recurso=recurso, accion=accion, **extra):
                        # Pasa el permiso y llega a validar el body.
                        resp = api.post(f"{self.BASE}/{recurso}/{accion}", {}, format="json")
                        self.assertEqual(resp.status_code, 400, resp.content)
            packing = api.post(f"{self.BASE}/packings/", self._body_packing(), format="json")
            self.assertEqual(packing.status_code, 201, packing.content)
            despacho = api.post(
                f"{self.BASE}/despachos/", self._body_despacho(packing.json()), format="json",
            )
            self.assertEqual(despacho.status_code, 201, despacho.content)

    def test_sin_el_codigo_es_403_y_no_escribe_nada(self):
        """Ni con el de lectura, el de la otra sección, el de surtido o el de cancelar.
        Con un body válido o vacío: el permiso se revisa antes."""
        otros = {
            "C-WMS-PACKING": ("R-WMS", "R-WMS-PACKING", "C-WMS-ENVIO", "C-WMS-PICKING", "WMS-CANCELAR"),
            "C-WMS-ENVIO": ("R-WMS", "R-WMS-ENVIO", "C-WMS-PACKING", "C-WMS-PICKING", "WMS-CANCELAR"),
        }
        apis = {
            codigo: (
                _api_de(self._usuario(f"sin-{codigo.lower()}")),
                _api_de(self._usuario(f"otros-{codigo.lower()}", *claves)),
            )
            for codigo, claves in otros.items()
        }
        casos = list(self._casos())
        antes = self._escrito()
        for url, codigo, body in casos:
            for n, api in enumerate(apis[codigo]):
                with self.subTest(url=url, con_otros=bool(n)):
                    self._assert_403(api.post(url, body, format="json"), codigo)
                    self._assert_403(api.post(url, {}, format="json"), codigo)
                    if url.endswith("onboarding/"):
                        self._assert_403(api.get(url), codigo)
        self.assertEqual(self._escrito(), antes)

    def test_un_deny_gana_y_el_codigo_de_otra_empresa_no_cuenta(self):
        from seguridad.models import Permiso, UsuarioPermiso

        otra = Empresa.objects.create(codigo="ec986-otra", razon_social="Otra SA")
        casos = list(self._casos())
        antes = self._escrito()
        for n, (url, codigo, body) in enumerate(casos):
            negado = self._usuario(f"deny-{n}", codigo)
            UsuarioPermiso.objects.create(
                usuario=negado, permiso=Permiso.objects.get(clave=codigo),
                tipo=UsuarioPermiso.TIPO_DENY, empresa=self.empresa,
            )
            ajeno = self._usuario(f"ajeno-{n}", codigo)
            ajeno.overrides_permisos.update(empresa=otra)
            for user in (negado, ajeno):
                with self.subTest(url=url, user=user.username):
                    self._assert_403(_api_de(user).post(url, body, format="json"), codigo)
        self.assertEqual(self._escrito(), antes)

    def test_sin_sesion_no_entra(self):
        for url, _, body in list(self._casos()):
            with self.subTest(url=url):
                self.assertIn(APIClient().post(url, body, format="json").status_code, (401, 403))

    def test_el_codigo_no_amplia_el_alcance(self):
        """Con el código, otra empresa u otra sucursal siguen sin ver candidatos ni dar de alta."""
        otra_empresa = Empresa.objects.create(codigo="ec986-b", razon_social="Empresa B")
        matriz_b = Sucursal.objects.create(empresa=otra_empresa, codigo="B", nombre="B")
        otra_sucursal = Sucursal.objects.create(empresa=self.empresa, codigo="NTE", nombre="Norte")
        casos = list(self._casos())
        packing_id = next(body["packing"] for url, _, body in casos if "despachos" in url)
        codigos = ("C-WMS-PACKING", "C-WMS-ENVIO")
        antes = self._escrito()
        for user in (
            _usuario_wms(otra_empresa, matriz_b, "empresa-b", *codigos),
            _usuario_wms(otra_empresa, matriz_b, "super-b", is_superuser=True),
            _usuario_wms(self.empresa, otra_sucursal, "sucursal-nte", *codigos),
        ):
            api = _api_de(user)
            for recurso, lista, params in (
                ("packings", "pickings", {"picking": self.picking.pk}),
                ("despachos", "packings", {"packing": packing_id}),
            ):
                with self.subTest(user=user.username, recurso=recurso):
                    url = f"{self.BASE}/{recurso}/onboarding/"
                    self.assertEqual(api.get(url).json()[lista], [])
                    self.assertEqual(api.get(url, params).status_code, 400)
            for url, _, body in casos:
                with self.subTest(user=user.username, url=url):
                    self.assertEqual(api.post(url, body, format="json").status_code, 400)
        self.assertEqual(self._escrito(), antes)

        # En su sucursal, el mismo código sí ofrece el picking y el packing.
        api = _api_de(self._usuario("sucursal-mtz", *codigos))
        pickings = api.get(f"{self.BASE}/packings/onboarding/").json()["pickings"]
        self.assertEqual([p["id"] for p in pickings], [self.picking.pk])
        packings = api.get(f"{self.BASE}/despachos/onboarding/").json()["packings"]
        self.assertIn(packing_id, [p["id"] for p in packings])


class _ListadoWmsEC986Mixin:
    """Lo común de los dos listados. ``URL`` y ``CAMPOS`` los pone cada clase."""

    def _get(self, user=None, **params):
        resp = _api_de(user or self.d["usuario"]).get(self.URL, params)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def _lista(self, user=None, **params):
        return self._get(user, vista="lista", **params)

    def _ids(self, user=None, **params):
        return [fila["id"] for fila in self._lista(user, **params)]

    def _consultas(self, user, **params):
        """Consultas del GET con el usuario recién leído, como llega con el JWT."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        api = _api_de(Usuario.objects.get(pk=user.pk))
        with CaptureQueriesContext(connection) as ctx:
            resp = api.get(self.URL, params)
        self.assertEqual(resp.status_code, 200, resp.content)
        return len(ctx)

    def _assert_paginas_estables(self, ordering):
        """Las páginas juntas son la lista completa, sin repetir ni perder filas."""
        completa = self._ids(ordering=ordering)
        juntas, offset = [], 0
        while True:
            pagina = self._lista(ordering=ordering, limit=2, offset=offset)
            self.assertEqual(pagina["count"], len(completa))
            juntas += [fila["id"] for fila in pagina["results"]]
            if not pagina["next"]:
                break
            offset += 2
        self.assertEqual(juntas, completa)
        self.assertEqual(len(juntas), len(set(juntas)))
        return completa

    def _assert_vista_y_limit_independientes(self):
        completa = self._lista()
        self.assertIsInstance(completa, list)
        self.assertEqual({tuple(fila) for fila in completa}, {tuple(self.CAMPOS)})

        pagina = self._lista(limit=2, offset=1)
        self.assertEqual(list(pagina), ["count", "next", "previous", "results"])
        self.assertEqual((pagina["count"], pagina["results"]), (len(completa), completa[1:3]))

        # ``limit`` sin ``vista``: página con el detalle anidado, la misma fila de siempre.
        entera = self._get()
        self.assertEqual(self._get(limit=2)["results"], entera[:2])
        self.assertEqual([f["id"] for f in entera], [f["id"] for f in completa])
        # Otro valor de ``vista`` no cambia nada.
        self.assertEqual(self._get(vista="otra"), entera)

    def _assert_limit_invalido(self):
        for params in ({"limit": "0"}, {"limit": "x"}, {"limit": "2", "offset": "-1"}):
            with self.subTest(**params):
                resp = _api_de(self.d["usuario"]).get(self.URL, {"vista": "lista", **params})
                self.assertEqual(resp.status_code, 400, resp.content)
        with patch("nucleo.listados.PaginacionOpcionalLimitOffset.max_limit", 2):
            self.assertEqual(len(self._lista(limit=500)["results"]), 2)

    def _assert_el_detalle_ignora_los_parametros(self, pk, params):
        api = _api_de(self.d["usuario"])
        normal = api.get(f"{self.URL}{pk}/")
        self.assertEqual(normal.status_code, 200, normal.content)
        con_parametros = api.get(f"{self.URL}{pk}/", params)
        self.assertEqual(con_parametros.status_code, 200, con_parametros.content)
        self.assertEqual(con_parametros.json(), normal.json())
        return normal.json()


class PackingsListadoEC986Tests(_ListadoWmsEC986Mixin, TestCase):
    """EC-986: ``?vista=lista``, búsqueda, orden y ``kpis/`` de ``/wms/packings/``."""

    URL = "/api/v1/wms/packings/"
    CAMPOS = [
        "id", "folio", "picking_folio", "pedido", "pedido_folio", "pedido_vinculado", "estado",
        "numero_cajas", "peso_total", "piezas", "operador_nombre", "created_at", "despachos",
    ]
    # La fila completa y el detalle, en su orden: el contrato sin ``vista``.
    CAMPOS_COMPLETOS = [
        "id", "cancelado_por_nombre", "packing_detalle", "cajas", "pedido_folio", "pedido_vinculado",
        "picking_folio", "picking_estado", "picking_almacen", "picking_almacen_nombre", "almacen_empaque_nombre",
        "operador_nombre", "usuario_nombre", "motivo_cancelacion", "fecha_cancelacion", "folio", "estado",
        "numero_cajas", "peso_total", "volumen_total", "observaciones", "fecha_inicio", "fecha_fin", "created_at",
        "updated_at", "cancelado_por", "empresa", "sucursal", "pedido", "picking", "almacen_empaque", "operador",
        "usuario",
    ]

    @classmethod
    def setUpTestData(cls):
        from ventas.models import Pedido

        cls.d = _documentos_wms("A")
        cls.ajena = _documentos_wms("B")
        cls.otra_sucursal = Sucursal.objects.create(empresa=cls.d["empresa"], codigo="SA2", nombre="Sucursal A2")
        cls.operador = _usuario_wms(
            cls.d["empresa"], cls.d["sucursal"], "operador", first_name="Óscar", last_name="Zamora",
        )
        # Sin foto del cliente y sin folio: ``pedido_vinculado`` sale del cliente vivo.
        cls.sin_folio = Pedido.objects.create(
            empresa=cls.d["empresa"], sucursal=cls.d["sucursal"], cliente=cls.d["cliente"],
            moneda=cls.d["pedido"].moneda, folio=None,
        )
        cls.base = cls.d["packing"]  # dos renglones: 2 y 1 piezas
        cls.varias = _packing_wms(
            cls.d, "PACK-X2", [("3.5", 1), (4, 1), (0, 2)], numero_cajas=2, peso_total=Decimal("10.125"),
            operador=cls.operador,
        )
        cls.cancelado = _packing_wms(
            cls.d, "PACK-X3", [9], estado="CANCELADO", numero_cajas=7, peso_total=Decimal("99"),
        )
        cls.vacio = _packing_wms(
            cls.d, "PACK-X4", numero_cajas=1, peso_total=Decimal("0.5"), pedido=cls.sin_folio,
        )
        cls.de_otra_sucursal = _packing_wms(
            cls.d, "PACK-X5", [1, 1, 1], numero_cajas=3, peso_total=Decimal("2"), sucursal=cls.otra_sucursal,
        )

    def _kpis(self, user=None, **params):
        resp = _api_de(user or self.d["usuario"]).get(f"{self.URL}kpis/", params)
        self.assertEqual(resp.status_code, 200, resp.content)
        datos = resp.json()
        self.assertTrue(datos.pop("generado_en"))
        return datos

    @staticmethod
    def _kpis_del_front(filas):
        """``computePackingKpis`` sobre la respuesta completa, como lo hace hoy el front."""
        vivos = [f for f in filas if f["estado"] != "CANCELADO"]
        return {
            "total_lineas_empacadas": sum(
                1 for f in vivos for linea in f["packing_detalle"] if Decimal(linea["cantidad_empacada"]) > 0
            ),
            "total_cajas": sum(f["numero_cajas"] for f in vivos),
            "peso_total": f"{sum((Decimal(f['peso_total']) for f in vivos), Decimal('0')):.3f}",
        }

    def test_sin_parametros_la_respuesta_no_cambia(self):
        filas = self._get()
        self.assertIsInstance(filas, list)
        self.assertEqual({tuple(f) for f in filas}, {tuple(self.CAMPOS_COMPLETOS)})
        # Más reciente primero.
        self.assertEqual([f["id"] for f in filas], sorted((f["id"] for f in filas), reverse=True))
        api = _api_de(self.d["usuario"])
        for fila in filas:
            self.assertEqual(api.get(f"{self.URL}{fila['id']}/").json(), fila)
        varias = next(f for f in filas if f["id"] == self.varias.pk)
        self.assertEqual((len(varias["packing_detalle"]), len(varias["cajas"])), (3, 2))

    def test_vista_lista_y_limit_son_independientes(self):
        self._assert_vista_y_limit_independientes()

    def test_limit_invalido_es_400_y_tiene_tope(self):
        self._assert_limit_invalido()

    def test_la_fila_ligera_trae_los_mismos_valores(self):
        completas = {f["id"]: f for f in self._get()}
        ligeras = self._lista()
        self.assertEqual(len(ligeras), 5)
        for fila in ligeras:
            completa = completas[fila["id"]]
            piezas = sum((Decimal(x["cantidad_empacada"]) for x in completa["packing_detalle"]), Decimal("0"))
            # También las de un packing cancelado, como la exportación del front.
            self.assertEqual(Decimal(str(fila.pop("piezas"))), piezas)
            fila.pop("despachos")  # solo en la fila ligera (envíos activos con sus guías)
            self.assertEqual(fila, {campo: completa[campo] for campo in fila})

    def test_el_detalle_ignora_los_parametros_del_listado(self):
        detalle = self._assert_el_detalle_ignora_los_parametros(
            self.varias.pk, {"vista": "lista", "search": "nada", "limit": "1", "ordering": "packing_detalle"},
        )
        self.assertEqual(list(detalle), self.CAMPOS_COMPLETOS)

    def test_busqueda(self):
        todos = {self.base.pk, self.varias.pk, self.cancelado.pk, self.vacio.pk, self.de_otra_sucursal.pk}
        for texto, esperados in (
            ("pack-x2", {self.varias.pk}),                      # folio
            ("PICK-A", todos),                                  # folio del surtido
            ("P-A", todos - {self.vacio.pk}),                   # folio del pedido
            ("zamora", {self.varias.pk}),                       # operador por nombre
            ("óscar zamora", {self.varias.pk}),
            ("zamora pack-x2", {self.varias.pk}),               # términos en columnas distintas
            ("zamora pack-x3", set()),                          # todos deben coincidir
            ("wms-A@example", todos - {self.varias.pk}),        # sin nombre, el correo
            ("ec986-operador", set()),                          # con nombre, el correo no cuenta
            ("CANCELADO", set()),                               # ni el estado
        ):
            with self.subTest(texto=texto):
                self.assertEqual(set(self._ids(search=texto)), esperados)
                self.assertEqual({f["id"] for f in self._get(search=texto)}, esperados)

    def test_orden_por_cada_columna(self):
        filas = self._lista()
        for campo in ("folio", "picking_folio", "estado", "numero_cajas", "created_at", "id"):
            with self.subTest(campo=campo):
                asc = sorted(filas, key=lambda f: (f[campo], f["id"]))
                self.assertEqual(self._ids(ordering=campo), [f["id"] for f in asc])
                self.assertEqual(self._ids(ordering=f"-{campo}"), [f["id"] for f in reversed(asc)])
        # Por el nombre que se muestra ("Óscar Zamora" contra los correos "wms-A@…").
        self.assertEqual(self._ids(ordering="operador_nombre")[0], self.varias.pk)
        self.assertEqual(self._ids(ordering="-operador_nombre")[-1], self.varias.pk)

    def test_los_pedidos_sin_folio_van_al_final(self):
        for ordering in ("pedido_folio", "-pedido_folio"):
            with self.subTest(ordering=ordering):
                self.assertEqual(self._ids(ordering=ordering)[-1], self.vacio.pk)

    def test_desempate_explicito_del_front_y_campos_repetidos(self):
        vivos_desc = sorted(
            (self.base.pk, self.varias.pk, self.vacio.pk, self.de_otra_sucursal.pk), reverse=True,
        )
        self.assertEqual(self._ids(ordering="-estado,-id"), [*vivos_desc, self.cancelado.pk])
        self.assertEqual(self._ids(ordering="estado,-id"), [self.cancelado.pk, *vivos_desc])
        self.assertEqual(self._ids(ordering="folio,-folio"), self._ids(ordering="folio"))

    def test_relaciones_inversas_y_campos_invalidos_se_ignoran(self):
        """``?ordering=packing_detalle`` repetía el packing una vez por renglón."""
        por_defecto = self._ids()
        for campo in ("packing_detalle", "-packing_detalle", "packing_cajas", "despachos", "volumen_total", "zzz"):
            with self.subTest(campo=campo):
                self.assertEqual(self._ids(ordering=campo), por_defecto)
                self.assertEqual([f["id"] for f in self._get(ordering=campo)], por_defecto)

    def test_paginas_estables_con_empates(self):
        for ordering in ("picking_folio", "-picking_folio", "estado", "-estado,-id", "pedido_folio", ""):
            with self.subTest(ordering=ordering):
                self._assert_paginas_estables(ordering)

    def test_kpis_iguales_a_los_del_front(self):
        esperado = self._kpis_del_front(self._get())
        # base 2 + varias 2 (la de 0 no cuenta) + otra sucursal 3; el cancelado, nada. Las
        # cajas y el peso no se repiten por renglón.
        self.assertEqual(
            esperado, {"total_lineas_empacadas": 7, "total_cajas": 6, "peso_total": "12.625"},
        )
        self.assertEqual(self._kpis(), esperado)

    def test_kpis_no_miran_el_estado_del_renglon(self):
        self.varias.packing_detalle.update(estado="CANCELADO")
        self.assertEqual(self._kpis(), self._kpis_del_front(self._get()))
        self.assertEqual(self._kpis()["total_lineas_empacadas"], 7)

    def test_kpis_ignoran_los_parametros(self):
        esperado = self._kpis()
        self.assertEqual(
            self._kpis(search="pack-x2", limit="1", offset="3", ordering="packing_detalle", vista="lista"),
            esperado,
        )
        self.assertEqual(self._kpis(limit="no-es-numero"), esperado)

    def test_alcance_de_lista_y_kpis(self):
        ceros = {"total_lineas_empacadas": 0, "total_cajas": 0, "peso_total": "0.000"}
        # Otra empresa: sólo lo suyo.
        self.assertEqual(self._ids(self.ajena["usuario"]), [self.ajena["packing"].pk])
        self.assertEqual(
            self._kpis(self.ajena["usuario"]),
            {"total_lineas_empacadas": 2, "total_cajas": 0, "peso_total": "0.000"},
        )
        # Usuario de una sucursal: sólo la suya.
        de_sucursal = _usuario_wms(self.d["empresa"], self.otra_sucursal, "sucursal", "R-WMS-PACKING")
        self.assertEqual(self._ids(de_sucursal), [self.de_otra_sucursal.pk])
        self.assertEqual(
            self._kpis(de_sucursal), {"total_lineas_empacadas": 3, "total_cajas": 3, "peso_total": "2.000"},
        )
        # Sin empresa activa: nada.
        sin_empresa = Usuario.objects.create(username="ec986-se", email="ec986-se@example.com", is_superuser=True)
        self.assertEqual((self._ids(sin_empresa), self._kpis(sin_empresa)), ([], ceros))

    def test_el_superusuario_sigue_a_su_empresa_activa(self):
        superusuario = _usuario_wms(self.d["empresa"], self.d["sucursal"], "super", is_superuser=True)
        self.assertEqual(len(self._ids(superusuario)), 5)
        resp = _api_de(superusuario).post(
            "/api/v1/nucleo/cambiar-empresa/", {"empresa": self.ajena["empresa"].pk}, format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        superusuario = Usuario.objects.get(pk=superusuario.pk)
        self.assertEqual(self._ids(superusuario), [self.ajena["packing"].pk])
        self.assertEqual(self._kpis(superusuario), self._kpis(self.ajena["usuario"]))

    def test_consultas_fijas(self):
        admin = self.d["usuario"]
        normal = _usuario_wms(self.d["empresa"], self.d["sucursal"], "normal", "R-WMS-PACKING")
        casos = (
            ({"vista": "lista"}, 1),
            ({"vista": "lista", "limit": 50}, 2),
            ({"vista": "lista", "limit": 50, "search": "pack", "ordering": "-operador_nombre,-id"}, 2),
            ({}, 3),  # el listado completo, con sus dos precargas
        )

        def medir():
            for params, esperadas in casos:
                with self.subTest(params=params):
                    self.assertEqual(self._consultas(admin, **params), esperadas)
                    # El usuario normal suma la de sus permisos; la sucursal va en la misma consulta.
                    self.assertEqual(self._consultas(normal, **params), esperadas + 1)

        medir()
        for n in range(4):
            _packing_wms(self.d, f"PACK-N{n}", [1, 2, 3], operador=_usuario_wms(
                self.d["empresa"], self.d["sucursal"], f"op-{n}", first_name=f"Op {n}",
            ))
        medir()

    def test_kpis_en_una_consulta(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        api = _api_de(Usuario.objects.get(pk=self.d["usuario"].pk))
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(api.get(f"{self.URL}kpis/").status_code, 200)
        self.assertEqual(len(ctx), 1)


class DespachosListadoEC986Tests(_ListadoWmsEC986Mixin, TestCase):
    """EC-986: ``?vista=lista``, búsqueda, orden, filtros y ``filtros/`` de ``/wms/despachos/``."""

    URL = "/api/v1/wms/despachos/"
    CAMPOS = [
        "id", "estado", "packing_folio", "fecha_entrega", "fecha_creacion", "usuario_nombre", "pedido",
        "pedido_folio", "cliente_nombre", "tipo_envio", "paqueteria_display", "guia", "guias", "chofer_nombre",
        "piezas", "lineas", "cajas",
    ]
    # La fila completa y el detalle, en su orden: el contrato sin ``vista``.
    CAMPOS_COMPLETOS = [
        "id", "cancelado_por_nombre", "despacho_detalle", "packing_folio", "packing_estado", "pedido",
        "pedido_folio", "cliente", "cliente_nombre", "sucursal", "sucursal_nombre", "envio_transportista",
        "envio_transportista_nombre", "tipo_envio_display", "paqueteria_display", "guias", "chofer_nombre",
        "fecha_creacion", "usuario_nombre", "entregado_por_nombre", "motivo_cancelacion",
        "fecha_cancelacion", "guia", "estado", "tipo_envio", "paqueteria", "paqueteria_otra", "fecha_entrega",
        "recibio",
        "created_at", "cancelado_por", "packing", "envio", "chofer", "entregado_por", "usuario",
    ]

    @classmethod
    def setUpTestData(cls):
        from datetime import datetime, timezone as tz

        from django.utils import timezone
        from hr.models import Empleado, Puesto
        from nucleo.models import Departamento
        from terceros.models import Cliente
        from ventas.models import Pedido

        cls.d = _documentos_wms("A")
        cls.ajena = _documentos_wms("B")
        cls.ajeno = _despacho_wms(
            cls.ajena, cls.ajena["packing"], tipo_envio="PAQUETERIA", paqueteria="UPS", guia="AJENA",
            creado=datetime(2025, 1, 15, 12, tzinfo=tz.utc),
        )
        cls.otra_sucursal = Sucursal.objects.create(empresa=cls.d["empresa"], codigo="SA2", nombre="Sucursal A2")
        cls.cliente_2 = Cliente.objects.create(empresa=cls.d["empresa"], nombre="Ávila Uniformes")
        cls.pedido_2 = Pedido.objects.create(
            empresa=cls.d["empresa"], sucursal=cls.d["sucursal"], cliente=cls.cliente_2,
            moneda=cls.d["pedido"].moneda, folio=None,
        )
        departamento = Departamento.objects.create(
            empresa=cls.d["empresa"], sucursal=cls.d["sucursal"], codigo="EMB", nombre="Embarques",
        )
        cls.datos_chofer = {
            "empresa": cls.d["empresa"], "sucursal": cls.d["sucursal"], "departamento": departamento,
            "puesto": Puesto.objects.create(empresa=cls.d["empresa"], nombre="Chofer"),
            "fecha_ingreso": timezone.localdate(), "es_chofer": True,
        }
        cls.chofer = Empleado.objects.create(
            numero_empleado="1", nombre="Juan", apellido_paterno="Pérez", **cls.datos_chofer,
        )
        # Medianoche del 1 de noviembre en México = 06:00 UTC.
        cls.fin_octubre = datetime(2026, 11, 1, 5, 59, 59, tzinfo=tz.utc)
        cls.inicio_noviembre = datetime(2026, 11, 1, 6, 0, tzinfo=tz.utc)

        def despacho(folio, renglones, pedido=None, sucursal=None, **campos):
            packing = _packing_wms(cls.d, folio, renglones, pedido=pedido, sucursal=sucursal)
            return _despacho_wms(cls.d, packing, **campos)

        cls.local = despacho(
            "PACK-D1", [(25, 1), (25, 1)], tipo_envio="LOCAL", chofer=cls.chofer, creado=cls.fin_octubre,
        )
        cls.fedex = despacho(
            "PACK-D2", [(20, 1), (30, 2), 1], pedido=cls.pedido_2, tipo_envio="PAQUETERIA",
            paqueteria="FEDEX", guia="GUIA-77", creado=cls.inicio_noviembre, fecha_entrega=timezone.now(),
        )
        cls.con_guia = despacho("PACK-D3", [200], guia="VIEJA-1", creado=cls.inicio_noviembre)
        cls.sin_dato = despacho("PACK-D4", [201], guia="  ", sucursal=cls.otra_sucursal)
        cls.cancelado = despacho(
            "PACK-D5", ["60.5"], estado="CANCELADO", tipo_envio="PAQUETERIA", paqueteria="99MINUTOS",
            guia="C-1", creado=cls.fin_octubre,
        )
        # Anterior a que el despacho guardara su fecha, y sin renglones.
        cls.sin_fecha = despacho("PACK-D6", [])
        cls.sin_fecha.__class__.objects.filter(pk=cls.sin_fecha.pk).update(created_at=None)
        cls.todos = {
            x.pk for x in (cls.local, cls.fedex, cls.con_guia, cls.sin_dato, cls.cancelado, cls.sin_fecha)
        }

    def _filtros(self, user=None, **params):
        resp = _api_de(user or self.d["usuario"]).get(f"{self.URL}filtros/", params)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def _assert_filtra(self, esperados, **params):
        """Igual con filas ligeras, con filas completas y en el ``count`` de la página."""
        esperados = {x.pk for x in esperados}
        self.assertEqual(set(self._ids(**params)), esperados, params)
        self.assertEqual({f["id"] for f in self._get(**params)}, esperados, params)
        self.assertEqual(self._lista(limit=1, **params)["count"], len(esperados), params)

    def test_sin_parametros_la_respuesta_no_cambia(self):
        filas = self._get()
        self.assertIsInstance(filas, list)
        self.assertEqual({tuple(f) for f in filas}, {tuple(self.CAMPOS_COMPLETOS)})
        # Por el packing más reciente, no por la fecha del despacho.
        self.assertEqual([f["id"] for f in filas], sorted(self.todos, reverse=True))
        api = _api_de(self.d["usuario"])
        for fila in filas:
            self.assertEqual(api.get(f"{self.URL}{fila['id']}/").json(), fila)

    def test_vista_lista_y_limit_son_independientes(self):
        self._assert_vista_y_limit_independientes()

    def test_limit_invalido_es_400_y_tiene_tope(self):
        self._assert_limit_invalido()

    def test_la_fila_ligera_trae_los_mismos_valores(self):
        completas = {f["id"]: f for f in self._get()}
        ligeras = self._lista()
        self.assertEqual({f["id"] for f in ligeras}, self.todos)
        for fila in ligeras:
            completa = completas[fila["id"]]
            # ``shipmentContenido`` del front sobre el detalle anidado.
            renglones = completa["despacho_detalle"]
            piezas = sum((Decimal(x["cantidad_empacada"]) for x in renglones), Decimal("0"))
            cajas = {x["caja_numero"] for x in renglones} - {None}
            self.assertEqual(
                (Decimal(str(fila.pop("piezas"))), fila.pop("lineas"), fila.pop("cajas")),
                (piezas, len(renglones), len(cajas)),
            )
            self.assertEqual(fila, {campo: completa[campo] for campo in fila})

    def test_el_detalle_y_las_acciones_ignoran_los_parametros_del_listado(self):
        params = {
            "vista": "lista", "search": "nada", "estado": "CANCELADO", "entregado": "x", "mes": "x",
            "cliente": "x", "transporte": "x", "con_guia": "x", "piezas_min": "x", "ordering": "despacho_detalle",
        }
        detalle = self._assert_el_detalle_ignora_los_parametros(self.local.pk, params)
        self.assertEqual(list(detalle), self.CAMPOS_COMPLETOS)
        from urllib.parse import urlencode

        resp = _api_de(self.d["usuario"]).post(
            f"{self.URL}{self.local.pk}/entregar/?{urlencode(params)}", {}, format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(list(resp.json()), self.CAMPOS_COMPLETOS)
        resp = _api_de(self.d["usuario"]).post(
            f"{self.URL}{self.con_guia.pk}/cancelar/?{urlencode(params)}", {"motivo": "x"}, format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(list(resp.json()), self.CAMPOS_COMPLETOS)

    def test_busqueda(self):
        for texto, esperados in (
            ("pack-d2", {self.fedex}),
            ("P-A", {self.local, self.con_guia, self.sin_dato, self.cancelado, self.sin_fecha}),
            ("ávila", {self.fedex}),
            ("guia-77", {self.fedex}),
            ("fedex", {self.fedex}),                        # etiqueta de la paquetería
            ("99 minutos", {self.cancelado}),
            ("99MINUTOS", set()),                           # no su código
            ("local", {self.local}),
            ("paquetería", {self.con_guia}),
            ("sin dato", {self.sin_dato, self.sin_fecha}),  # una guía en blanco no cuenta
            ("juan pérez", {self.local}),
            ("pérez pack-d1", {self.local}),                # términos en columnas distintas
            ("pérez pack-d2", set()),                       # todos deben coincidir
            ("ACTIVO", set()),
        ):
            with self.subTest(texto=texto):
                self._assert_filtra(esperados, search=texto)

    def test_estado_y_entregado_como_antes(self):
        activos = {self.local, self.fedex, self.con_guia, self.sin_dato, self.sin_fecha}
        for params, esperados in (
            ({"estado": "ACTIVO"}, activos),
            ({"estado": "cancelado"}, {self.cancelado}),
            ({"estado": "OTRO"}, activos | {self.cancelado}),
            ({"entregado": "true"}, {self.fedex}),
            ({"estado": "ACTIVO", "entregado": "false"}, activos - {self.fedex}),
        ):
            with self.subTest(**params):
                self._assert_filtra(esperados, **params)
        resp = _api_de(self.d["usuario"]).get(self.URL, {"entregado": "x"})
        self.assertEqual((resp.status_code, resp.json()), (400, {"entregado": ["Usa true o false."]}))

    def test_mes_en_hora_de_mexico(self):
        """Las 05:59:59 UTC del 1 de noviembre todavía son octubre en México."""
        self._assert_filtra({self.local, self.cancelado}, mes="2026-10")
        self._assert_filtra({self.fedex, self.con_guia} | self._creados_hoy_en("2026-11"), mes="2026-11")
        self._assert_filtra(set(), mes="2024-02")
        for mes in ("0001-01", "9999-12"):
            with self.subTest(mes=mes):
                self._assert_filtra(set(), mes=mes)

    def _creados_hoy_en(self, mes):
        """``sin_dato`` se crea hoy: cae en ``mes`` si las pruebas corren en ese mes."""
        from django.utils import timezone

        self.sin_dato.refresh_from_db()
        return {self.sin_dato} if f"{timezone.localtime(self.sin_dato.created_at):%Y-%m}" == mes else set()

    def test_cliente_por_id(self):
        self._assert_filtra({self.fedex}, cliente=self.cliente_2.pk)
        self._assert_filtra(set(), cliente=self.ajena["cliente"].pk)

    def test_clientes_homonimos_se_distinguen_por_id(self):
        from terceros.models import Cliente

        Cliente.objects.filter(pk=self.cliente_2.pk).update(nombre=self.d["cliente"].nombre)
        self._assert_filtra({self.fedex}, cliente=self.cliente_2.pk)
        self.assertEqual(
            {c["id"] for c in self._filtros()["clientes"]}, {self.cliente_2.pk, self.d["cliente"].pk},
        )

    def test_transporte(self):
        for valor, esperados in (
            ("LOCAL", {self.local}),
            ("FEDEX", {self.fedex}),
            ("99MINUTOS", {self.cancelado}),
            ("PAQUETERIA", {self.con_guia}),
            ("SIN_DATO", {self.sin_dato, self.sin_fecha}),
            ("UPS", set()),
            ("LOCAL, FEDEX", {self.local, self.fedex}),
        ):
            with self.subTest(valor=valor):
                self._assert_filtra(esperados, transporte=valor)

    def test_local_gana_a_la_paqueteria_y_a_la_guia(self):
        self.local.__class__.objects.filter(pk=self.local.pk).update(paqueteria="DHL", guia="G")
        self._assert_filtra({self.local}, transporte="LOCAL")
        self._assert_filtra(set(), transporte="DHL")
        self._assert_filtra(set(), search="dhl")

    def test_con_guia(self):
        con = {self.fedex, self.con_guia, self.cancelado}
        self._assert_filtra(con, con_guia="true")
        self._assert_filtra({self.local, self.sin_dato, self.sin_fecha}, con_guia="false")
        self.sin_dato.__class__.objects.filter(pk=self.sin_dato.pk).update(guia="\t\n")
        self._assert_filtra(con, con_guia="true")

    def test_piezas_minimo_inclusivo_y_maximo_exclusivo(self):
        """50, 51, 200 y 201 piezas con los rangos que mandará el front. El cancelado
        (60.5) no entra en ninguno."""
        for params, esperados in (
            ({"piezas_min": 1, "piezas_max": 51}, {self.local}),
            ({"piezas_min": 51, "piezas_max": 201}, {self.fedex, self.con_guia}),
            ({"piezas_min": 201}, {self.sin_dato}),
            ({"piezas_min": 50, "piezas_max": 51}, {self.local}),
            ({"piezas_min": 51, "piezas_max": 51}, set()),
            ({"piezas_max": 50}, {self.sin_fecha}),
            ({"piezas_min": 200, "piezas_max": "200.0001"}, {self.con_guia}),
            ({"piezas_min": 0}, {self.local, self.fedex, self.con_guia, self.sin_dato, self.sin_fecha}),
            ({"piezas_min": 60, "estado": "CANCELADO"}, set()),
        ):
            with self.subTest(**params):
                self._assert_filtra(esperados, **params)

    def test_piezas_en_cero_y_limites_negativos(self):
        """Sin renglones o con renglones en 0 son 0 piezas: entran sólo si el rango
        incluye el 0. Igual que comparar la suma de cada despacho no cancelado."""
        en_cero = _despacho_wms(self.d, _packing_wms(self.d, "PACK-D0", [0, 0]))
        _despacho_wms(self.d, _packing_wms(self.d, "PACK-DC"), estado="CANCELADO")
        piezas = {f["id"]: Decimal(str(f["piezas"])) for f in self._lista() if f["estado"] != "CANCELADO"}
        self.assertEqual({pk for pk, n in piezas.items() if n == 0}, {en_cero.pk, self.sin_fecha.pk})
        limites = (None, "-5", "0", "0.0001", "50", "51", "200", "201", "1000")
        for minimo in limites:
            for maximo in limites:
                if minimo is None and maximo is None:
                    continue
                params = {k: v for k, v in (("piezas_min", minimo), ("piezas_max", maximo)) if v is not None}
                esperados = {
                    pk for pk, n in piezas.items()
                    if (minimo is None or n >= Decimal(minimo)) and (maximo is None or n < Decimal(maximo))
                }
                with self.subTest(**params):
                    self.assertEqual(set(self._ids(**params)), esperados)
                    self.assertEqual(self._lista(limit=1, **params)["count"], len(esperados))

    def test_piezas_conserva_el_alcance(self):
        """La suma se agrupa sin alcance; quien acota es el listado."""
        de_sucursal = _usuario_wms(self.d["empresa"], self.otra_sucursal, "piezas-suc", "R-WMS-ENVIO")
        for params in ({"piezas_min": 1}, {"piezas_min": 0}, {"piezas_max": 1000}):
            with self.subTest(**params):
                self.assertEqual(self._ids(self.ajena["usuario"], **params), [self.ajeno.pk])
                self.assertEqual(self._ids(de_sucursal, **params), [self.sin_dato.pk])
                self.assertNotIn(self.ajeno.pk, self._ids(**params))

    def test_los_filtros_se_combinan_con_busqueda_y_orden(self):
        self._assert_filtra(
            {self.fedex}, mes="2026-11", con_guia="true", search="pack", piezas_max=100, ordering="-contenido",
        )

    def test_valores_invalidos_son_400(self):
        for campo, valores in (
            ("mes", ("2026-13", "2026-00", "2026", "0000-01", "noviembre")),
            ("cliente", ("x", "0", "-1", "²", "1.5", "9" * 25)),
            ("transporte", ("local", "LOCAL,X", ",")),
            ("con_guia", ("x", "2")),
            ("piezas_min", ("x", "NaN", "Infinity", "1.00001", "9" * 20)),
            ("piezas_max", ("x", "1,5")),
        ):
            for valor in valores:
                with self.subTest(campo=campo, valor=valor):
                    resp = _api_de(self.d["usuario"]).get(self.URL, {campo: valor})
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertEqual(list(resp.json()), [campo])
                    if campo == "mes":  # en lista, como los demás filtros (#1744)
                        self.assertEqual(resp.json(), {"mes": ["Formato AAAA-MM."]})
        # Vacíos cuentan como ausentes.
        self._assert_filtra(
            {self.local, self.fedex, self.con_guia, self.sin_dato, self.cancelado, self.sin_fecha},
            mes="", cliente="", transporte="", con_guia="", piezas_min="", piezas_max="",
        )

    def test_packing_filtra_el_listado(self):
        """#1861: ``?packing=`` (o su alias ``packing_id``, como ``onboarding/``) filtra por el
        packing, en la fila completa y en la ligera. Antes se ignoraba y respondía todos los
        despachos visibles: un script canceló despachos ajenos confiando en ese filtro."""
        reenvio = _despacho_wms(self.d, self.cancelado.packing)  # otro despacho del mismo packing
        for nombre in ("packing", "packing_id"):
            with self.subTest(nombre=nombre):
                self._assert_filtra({self.fedex}, **{nombre: self.fedex.packing_id})
                self._assert_filtra({self.cancelado, reenvio}, **{nombre: self.cancelado.packing_id})
                self._assert_filtra({reenvio}, estado="ACTIVO", **{nombre: self.cancelado.packing_id})
                # Un packing sin despachos o inexistente: nada.
                self._assert_filtra(set(), **{nombre: self.d["packing"].pk})
                self._assert_filtra(set(), **{nombre: 2**63 - 1})
        # Con los dos manda ``packing``; vacío (o sólo espacios) cuenta como ausente.
        self._assert_filtra({self.fedex}, packing=self.fedex.packing_id, packing_id=self.local.packing_id)
        self._assert_filtra({self.local}, packing="", packing_id=self.local.packing_id)
        self._assert_filtra({self.local}, packing=" ", packing_id=self.local.packing_id)
        self._assert_filtra(
            {self.local, self.fedex, self.con_guia, self.sin_dato, self.cancelado, self.sin_fecha, reenvio},
            packing="", packing_id=" ",
        )

    def test_packing_se_aplica_despues_del_alcance(self):
        """#1861: el packing de otra empresa o de una sucursal no permitida responde ``[]``, también
        al superusuario: el filtro no abre nada fuera del alcance."""
        self._assert_filtra(set(), packing=self.ajeno.packing_id)
        self.assertEqual(self._ids(self.ajena["usuario"], packing=self.ajeno.packing_id), [self.ajeno.pk])
        superusuario = _usuario_wms(self.d["empresa"], self.d["sucursal"], "super-1861", is_superuser=True)
        self.assertEqual(self._ids(superusuario, packing_id=self.ajeno.packing_id), [])
        de_sucursal = _usuario_wms(self.d["empresa"], self.otra_sucursal, "sucursal-1861", "R-WMS-ENVIO")
        self.assertEqual(self._ids(de_sucursal, packing=self.local.packing_id), [])
        self.assertEqual(self._ids(de_sucursal, packing=self.sin_dato.packing_id), [self.sin_dato.pk])

    def test_packing_invalido_es_400(self):
        """#1861: entero mayor a 0 (``entero_param``, como ``cliente``); la clave del 400 es el
        parámetro que se mandó."""
        api = _api_de(self.d["usuario"])
        for nombre in ("packing", "packing_id"):
            for valor, mensaje in (
                ("x", "Debe ser un entero válido."),
                ("1.5", "Debe ser un entero válido."),
                ("²", "Debe ser un entero válido."),
                ("9" * 25, "Debe ser un entero válido."),
                ("0", "Debe ser un entero mayor a 0."),
                ("-1", "Debe ser un entero mayor a 0."),
            ):
                for params in ({nombre: valor}, {nombre: valor, "vista": "lista", "limit": 5}):
                    with self.subTest(**params):
                        resp = api.get(self.URL, params)
                        self.assertEqual((resp.status_code, resp.json()), (400, {nombre: [mensaje]}))

    SOPORTADOS_1861 = (
        "cliente, con_guia, entregado, estado, limit, mes, offset, ordering, packing, packing_id, "
        "piezas_max, piezas_min, search, transporte, vista"
    )

    def test_parametro_no_soportado_es_400(self):
        """#1861: el listado responde 400 ante un parámetro que no lee, en vez de 200 como si lo
        hubiera aplicado (``validar_parametros``, como los listados estrictos de #1748)."""
        api = _api_de(self.d["usuario"])
        for params, extra in (
            ({"pedido": self.d["pedido"].pk}, "pedido"),
            ({"vista": "lista", "limit": 5, "packing_folio": "PACK-D1"}, "packing_folio"),
            ({"search": "pack", "rango_piezas": "1-50", "piezas": "1"}, "piezas, rango_piezas"),
        ):
            with self.subTest(params=params):
                resp = api.get(self.URL, params)
                self.assertEqual((resp.status_code, resp.json()), (400, {"parametros": [
                    f"Parámetros no soportados: {extra}. Soportados: {self.SOPORTADOS_1861}."
                ]}))
        # ``format`` es de DRF y siempre pasa.
        self.assertEqual(api.get(self.URL, {"format": "json", "vista": "lista"}).status_code, 200)
        # Sin el código de lectura, el 403 va antes que el parámetro.
        sin_codigo = _usuario_wms(self.d["empresa"], self.d["sucursal"], "sin-codigo-1861")
        self.assertEqual(_api_de(sin_codigo).get(self.URL, {"pedido": 1}).status_code, 403)
        # Sólo el listado es estricto: el detalle, ``filtros/`` y ``onboarding/`` no cambian.
        for url in (f"{self.URL}{self.local.pk}/", f"{self.URL}filtros/", f"{self.URL}onboarding/"):
            with self.subTest(url=url):
                self.assertEqual(api.get(url, {"pedido": 1}).status_code, 200)

    def test_admite_lo_que_lee_y_lo_que_manda_el_front(self):
        """#1861: lo que manda la tabla de Envíos del front (``getShipmentsPage``: ``vista``,
        ``limit``, ``offset``, ``search``, ``ordering`` y los filtros, ``rango_piezas`` ya
        traducido a ``piezas_min``/``piezas_max``) y lo demás que lee el listado: 200, juntos."""
        del_front = {  # ``_lista`` agrega ``vista=lista``
            "limit": 50, "offset": 0, "search": "pack", "ordering": "-transporte,-id", "estado": "ACTIVO",
            "mes": "2026-11", "cliente": self.cliente_2.pk, "transporte": "FEDEX", "con_guia": "true",
            "piezas_min": 51, "piezas_max": 201,
        }
        self.assertEqual([f["id"] for f in self._lista(**del_front)["results"]], [self.fedex.pk])
        otros = {
            "entregado": "true", "packing": self.fedex.packing_id, "packing_id": self.fedex.packing_id,
            "format": "json",
        }
        self.assertEqual([f["id"] for f in self._get(**otros)], [self.fedex.pk])

    def test_orden_por_cada_columna(self):
        filas = {f["id"]: f for f in self._lista()}
        for campo, valor in (
            ("id", lambda f: f["id"]),
            ("packing_folio", lambda f: f["packing_folio"]),
            # Los cancelados cuentan con sus piezas.
            ("contenido", lambda f: f["piezas"]),
        ):
            with self.subTest(campo=campo):
                asc = sorted(filas.values(), key=lambda f: (valor(f), f["id"]))
                self.assertEqual(self._ids(ordering=campo), [f["id"] for f in asc])
                self.assertEqual(self._ids(ordering=f"-{campo}"), [f["id"] for f in reversed(asc)])
                # También sobre las filas completas, que no traen ``piezas``.
                self.assertEqual([f["id"] for f in self._get(ordering=campo)], [f["id"] for f in asc])

    def test_orden_por_transporte_y_chofer(self):
        # 99 Minutos, FedEx, Local Juan Pérez, Paquetería, Sin dato (x2, por id).
        esperado = [self.cancelado, self.fedex, self.local, self.con_guia, self.sin_dato, self.sin_fecha]
        self.assertEqual(self._ids(ordering="transporte"), [x.pk for x in esperado])
        self.assertEqual(self._ids(ordering="-transporte"), [x.pk for x in reversed(esperado)])

    def test_orden_por_chofer_dentro_del_mismo_transporte(self):
        from hr.models import Empleado

        ana = Empleado.objects.create(
            numero_empleado="2", nombre="Ana", apellido_paterno="Zúñiga", **self.datos_chofer,
        )
        otro = _despacho_wms(self.d, _packing_wms(self.d, "PACK-D7"), tipo_envio="LOCAL", chofer=ana)
        ids = [pk for pk in self._ids(ordering="transporte") if pk in (otro.pk, self.local.pk)]
        self.assertEqual(ids, [otro.pk, self.local.pk])

    def test_orden_por_pedido_y_cliente(self):
        """Por ``"{folio} {cliente}"``. Dos pedidos de una empresa no comparten folio (#1957):
        el cliente solo decide entre los que no tienen (siguiente prueba)."""
        from ventas.models import Pedido

        Pedido.objects.filter(pk=self.pedido_2.pk).update(folio="P-0")
        # "P-0 Ávila Uniformes" antes que "P-A Cliente A".
        self.assertEqual(self._ids(ordering="cliente")[0], self.fedex.pk)
        self.assertEqual(self._ids(ordering="-cliente")[-1], self.fedex.pk)

    def test_orden_por_cliente_deja_los_pedidos_sin_folio_al_final(self):
        """Primero si hay folio (en ambas direcciones), luego el texto y al final el id."""
        from terceros.models import Cliente
        from ventas.models import Pedido

        pedido_3 = Pedido.objects.create(
            empresa=self.d["empresa"], sucursal=self.d["sucursal"], folio=None,
            moneda=self.d["pedido"].moneda,
            cliente=Cliente.objects.create(empresa=self.d["empresa"], nombre="Bordados"),
        )
        bordados = _despacho_wms(self.d, _packing_wms(self.d, "PACK-D8", pedido=pedido_3))
        avila = _despacho_wms(self.d, _packing_wms(self.d, "PACK-D9", pedido=self.pedido_2))
        con_folio = sorted(self.todos - {self.fedex.pk})
        for ordering, esperado in (
            ("cliente", [*con_folio, self.fedex.pk, avila.pk, bordados.pk]),
            ("-cliente", [*reversed(con_folio), bordados.pk, avila.pk, self.fedex.pk]),
            # Desempate explícito del front.
            ("cliente,-id", [*reversed(con_folio), avila.pk, self.fedex.pk, bordados.pk]),
            ("-cliente,-id", [*reversed(con_folio), bordados.pk, avila.pk, self.fedex.pk]),
        ):
            with self.subTest(ordering=ordering):
                self.assertEqual(self._ids(ordering=ordering), esperado)
                self.assertEqual([f["id"] for f in self._get(ordering=ordering)], esperado)
                self._assert_paginas_estables(ordering)
        # El término interno no es parte de la lista blanca.
        self.assertEqual(self._ids(ordering="orden_sin_folio"), self._ids())

    def test_sin_fecha_al_final_en_ambas_direcciones(self):
        for ordering in ("fecha_creacion", "-fecha_creacion"):
            with self.subTest(ordering=ordering):
                self.assertEqual(self._ids(ordering=ordering)[-1], self.sin_fecha.pk)

    def test_relaciones_inversas_y_campos_invalidos_se_ignoran(self):
        """``?ordering=despacho_detalle`` repetía el despacho una vez por renglón."""
        por_defecto = self._ids()
        for campo in ("despacho_detalle", "-despacho_detalle", "recibio", "packing", "zzz"):
            with self.subTest(campo=campo):
                self.assertEqual(self._ids(ordering=campo), por_defecto)
                self.assertEqual([f["id"] for f in self._get(ordering=campo)], por_defecto)

    def test_paginas_estables_con_empates(self):
        for ordering in ("cliente", "-cliente", "transporte", "guia,-id", "-fecha_creacion,-id", ""):
            with self.subTest(ordering=ordering):
                self._assert_paginas_estables(ordering)
        # El desempate sigue la dirección del primer campo.
        mismos = [pk for pk in self._ids(ordering="-cliente") if pk != self.fedex.pk]
        self.assertEqual(mismos, sorted(mismos, reverse=True))

    def test_opciones_de_filtros(self):
        datos = self._filtros()
        self.assertEqual(list(datos), ["mes", "clientes", "transportes"])
        meses = [m["value"] for m in datos["mes"]]
        self.assertEqual(meses, sorted(set(meses), reverse=True))
        self.assertIn({"value": "2026-10", "label": "Octubre 2026"}, datos["mes"])
        self.assertIn({"value": "2026-11", "label": "Noviembre 2026"}, datos["mes"])
        self.assertNotIn("2025-01", meses)  # el despacho de la otra empresa
        self.assertEqual(datos["clientes"], [
            {"id": self.cliente_2.pk, "nombre": "Ávila Uniformes"},
            {"id": self.d["cliente"].pk, "nombre": "Cliente A"},
        ])
        self.assertEqual(datos["transportes"], [
            {"value": "99MINUTOS", "label": "99 Minutos"},
            {"value": "FEDEX", "label": "FedEx"},
            {"value": "LOCAL", "label": "Local"},
            {"value": "PAQUETERIA", "label": "Paquetería"},
            {"value": "SIN_DATO", "label": "Sin dato"},
        ])

    def test_cada_opcion_filtra_sus_filas(self):
        datos = self._filtros()
        for parametro, valores in (
            ("mes", [m["value"] for m in datos["mes"]]),
            ("cliente", [c["id"] for c in datos["clientes"]]),
            ("transporte", [t["value"] for t in datos["transportes"]]),
        ):
            for valor in valores:
                with self.subTest(parametro=parametro, valor=valor):
                    self.assertTrue(self._ids(**{parametro: valor}))

    def test_las_opciones_solo_siguen_el_estado(self):
        cancelados = self._filtros(estado="CANCELADO")
        self.assertEqual(cancelados, {
            "mes": [{"value": "2026-10", "label": "Octubre 2026"}],
            "clientes": [{"id": self.d["cliente"].pk, "nombre": "Cliente A"}],
            "transportes": [{"value": "99MINUTOS", "label": "99 Minutos"}],
        })
        todas = self._filtros()
        self.assertEqual(self._filtros(estado="OTRO"), todas)
        self.assertEqual(
            self._filtros(
                search="nada", mes="x", cliente="x", transporte="x", con_guia="x", piezas_min="x",
                entregado="x", vista="lista", limit="x", ordering="despacho_detalle",
            ),
            todas,
        )

    def test_alcance_de_lista_detalle_y_filtros(self):
        vacias = {"mes": [], "clientes": [], "transportes": []}
        api = _api_de(self.d["usuario"])
        self.assertEqual(api.get(f"{self.URL}{self.ajeno.pk}/").status_code, 404)
        self.assertEqual(self._ids(self.ajena["usuario"]), [self.ajeno.pk])
        self.assertEqual(self._filtros(self.ajena["usuario"]), {
            "mes": [{"value": "2025-01", "label": "Enero 2025"}],
            "clientes": [{"id": self.ajena["cliente"].pk, "nombre": "Cliente B"}],
            "transportes": [{"value": "UPS", "label": "UPS"}],
        })

        # Usuario de una sucursal: sólo lo suyo, en las tres lecturas.
        de_sucursal = _usuario_wms(self.d["empresa"], self.otra_sucursal, "sucursal", "R-WMS-ENVIO")
        api = _api_de(de_sucursal)
        self.assertEqual(self._ids(de_sucursal), [self.sin_dato.pk])
        self.assertEqual([f["id"] for f in self._get(de_sucursal)], [self.sin_dato.pk])
        self.assertEqual(api.get(f"{self.URL}{self.sin_dato.pk}/").status_code, 200)
        self.assertEqual(api.get(f"{self.URL}{self.local.pk}/").status_code, 404)
        self.assertEqual(
            self._filtros(de_sucursal)["transportes"], [{"value": "SIN_DATO", "label": "Sin dato"}],
        )
        # La sucursal por defecto y las del M2M se unen, sin repetir filas.
        de_sucursal.sucursales.add(self.d["sucursal"], self.otra_sucursal)
        self.assertEqual(sorted(self._ids(de_sucursal)), sorted(self.todos))

        # Sin sucursal o sin empresa activa: nada.
        sin_sucursal = _usuario_wms(self.d["empresa"], None, "sin-sucursal", "R-WMS-ENVIO")
        sin_empresa = Usuario.objects.create(username="ec986-se", email="ec986-se@example.com", is_superuser=True)
        for user in (sin_sucursal, sin_empresa):
            with self.subTest(user=user.username):
                self.assertEqual((self._ids(user), self._filtros(user)), ([], vacias))
                self.assertEqual(_api_de(user).get(f"{self.URL}{self.local.pk}/").status_code, 404)

    def test_el_superusuario_sigue_a_su_empresa_activa(self):
        """Tras ``cambiar-empresa`` lista, detalle y ``filtros/`` son los de la nueva."""
        superusuario = _usuario_wms(self.d["empresa"], self.d["sucursal"], "super", is_superuser=True)
        self.assertEqual(set(self._ids(superusuario)), self.todos)
        self.assertEqual(_api_de(superusuario).get(f"{self.URL}{self.ajeno.pk}/").status_code, 404)
        resp = _api_de(superusuario).post(
            "/api/v1/nucleo/cambiar-empresa/", {"empresa": self.ajena["empresa"].pk}, format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        superusuario = Usuario.objects.get(pk=superusuario.pk)
        api = _api_de(superusuario)
        self.assertEqual(self._ids(superusuario), [self.ajeno.pk])
        self.assertEqual([f["id"] for f in self._get(superusuario)], [self.ajeno.pk])
        self.assertEqual(api.get(f"{self.URL}{self.ajeno.pk}/").status_code, 200)
        self.assertEqual(api.get(f"{self.URL}{self.local.pk}/").status_code, 404)
        self.assertEqual(self._filtros(superusuario), self._filtros(self.ajena["usuario"]))

    def test_consultas_fijas(self):
        admin = self.d["usuario"]
        normal = _usuario_wms(self.d["empresa"], self.d["sucursal"], "normal", "R-WMS-ENVIO")
        casos = (
            ({"vista": "lista"}, 1),
            ({"vista": "lista", "limit": 50}, 2),
            ({
                "vista": "lista", "limit": 50, "search": "pack", "ordering": "-transporte,-id",
                "piezas_min": 0, "transporte": "LOCAL,SIN_DATO",
            }, 2),
            ({}, 2),  # el listado completo, con su precarga
            # #1861: el filtro por packing va en la misma consulta.
            ({"vista": "lista", "packing": self.local.packing_id}, 1),
            ({"packing_id": self.local.packing_id}, 2),
        )

        def medir():
            for params, esperadas in casos:
                with self.subTest(params=params):
                    self.assertEqual(self._consultas(admin, **params), esperadas)
                    # El usuario normal suma la de sus permisos; la sucursal va en la misma consulta.
                    self.assertEqual(self._consultas(normal, **params), esperadas + 1)

        medir()
        for n in range(4):
            _despacho_wms(
                {**self.d, "usuario": _usuario_wms(self.d["empresa"], self.d["sucursal"], f"u-{n}")},
                _packing_wms(self.d, f"PACK-N{n}", [1, 2, 3]), tipo_envio="LOCAL", chofer=self.chofer,
            )
            _despacho_wms(self.d, self.local.packing)  # más despachos del mismo packing
        medir()

    def test_filtros_en_una_consulta(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        api = _api_de(Usuario.objects.get(pk=self.d["usuario"].pk))
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(api.get(f"{self.URL}filtros/").status_code, 200)
        self.assertEqual(len(ctx), 1)


class _OnboardingsEC987Fixture(_SurtidoPorEmpacarTestCase):
    """Documentos armados a mano para los candidatos de packing y despacho (EC-987).
    ``self.picking`` (4 + 2 piezas surtidas, en EMBARQUE) siempre es candidato."""

    PICKINGS = "/api/v1/wms/pickings/"
    PACKINGS = "/api/v1/wms/packings/"
    DESPACHOS = "/api/v1/wms/despachos/"

    def _crear_picking(self, folio, *surtidas, **campos):
        """``surtidas``: ``cantidad`` o ``(cantidad, estado del renglón)``. Regresa
        ``(picking, [renglones])``."""
        from wms.models import Picking, PickingDetalle

        campos = {"almacen": self.destino, "pedido": self.pedido, **campos}
        picking = Picking.objects.create(
            folio=folio, empresa=self.empresa, sucursal=self.sucursal, operador=self.usuario,
            usuario=self.usuario, **campos,
        )
        renglones = []
        for fila in surtidas:
            cantidad, estado = fila if isinstance(fila, tuple) else (fila, "SURTIDA")
            renglones.append(PickingDetalle.objects.create(
                picking=picking, pedido_detalle=self.linea_m.pedido_detalle, pedido_detalle_talla=self.talla_m,
                producto=self.linea_m.producto, cantidad_solicitada=cantidad, cantidad_asignada=cantidad,
                cantidad_surtida=cantidad, estado=estado,
            ))
        return picking, renglones

    def _crear_packing(self, folio, picking, *renglones, estado="PENDIENTE", **campos):
        """``renglones``: ``(renglón de picking, cantidad[, estado])``."""
        from wms.models import Packing, PackingDetalle

        packing = Packing.objects.create(
            folio=folio, empresa=self.empresa, sucursal=self.sucursal, pedido=picking.pedido, picking=picking,
            operador=self.usuario, usuario=self.usuario, estado=estado, **campos,
        )
        detalles = [
            PackingDetalle.objects.create(
                packing=packing, picking_detalle=linea, cantidad_empacada=cantidad,
                estado=extra[0] if extra else "PENDIENTE",
            )
            for linea, cantidad, *extra in renglones
        ]
        return packing, detalles

    def _crear_despacho(self, packing, *detalles, estado="ACTIVO"):
        from wms.models import Despacho, DespachoDetalle

        despacho = Despacho.objects.create(packing=packing, usuario=self.usuario, estado=estado)
        for detalle in detalles:
            DespachoDetalle.objects.create(despacho=despacho, packing_detalle=detalle)
        return despacho

    def _pedido_copia(self, folio, **campos):
        """Otro pedido con los datos de ``self.pedido``; ``campos`` sin pasar por ``save()``."""
        from ventas.models import Pedido

        pedido = Pedido.objects.get(pk=self.pedido.pk)
        pedido.pk, pedido.folio = None, folio
        pedido._state.adding = True
        pedido.save()
        Pedido.objects.filter(pk=pedido.pk).update(**{"estatus": 3, "activo": True, **campos})
        return Pedido.objects.get(pk=pedido.pk)

    def _pedido_por_surtir(self, folio):
        """Pedido programado a APARTADO con 5 piezas pendientes."""
        from ventas.models import PedidoDetalle, PedidoDetalleTalla

        pedido = self._pedido_copia(folio)
        PedidoDetalleTalla.objects.create(
            pedido_detalle=PedidoDetalle.objects.create(pedido=pedido, producto=self.linea_m.producto),
            talla=self.talla_m.talla, cantidad=5,
        )
        return pedido

    def _get_ok(self, url, user=None, **params):
        resp = _api_de(user or self.usuario).get(url, params)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def _consultas(self, url, user=None, **params):
        """Consultas de un GET con un usuario recién leído (sin relaciones en caché)."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        api = _api_de(Usuario.objects.get(pk=(user or self.usuario).pk))
        with CaptureQueriesContext(connection) as ctx:
            resp = api.get(url, params)
        self.assertEqual(resp.status_code, 200, resp.content)
        return len(ctx)


class ExclusionesOnboardingEC987Tests(_OnboardingsEC987Fixture):
    """Qué pickings ofrece el onboarding de packing y qué packings el de despacho, caso
    por caso. Escritas antes de pasar las exclusiones a SQL: no cambian con el refactor.

    Que se ofrezcan documentos sin renglones vivos o de pedidos cancelados (el alta los
    rechaza) es la regla de hoy, no la deseada: aquí sólo se conserva."""

    def _assert_candidatos(self, recurso, lista, casos):
        """``casos``: ``{nombre: (documento, ¿se ofrece?)}``. La lista y el documento
        pedido por id siguen la misma exclusión."""
        url = f"/api/v1/wms/{recurso}/onboarding/"
        param = {"pickings": "picking", "packings": "packing"}[lista]
        mensaje = {"picking": "Picking no encontrado o sin acceso.",
                   "packing": "Packing no encontrado o sin acceso."}[param]
        ofrecidos = {fila["id"] for fila in self._get_ok(url)[lista]}
        for nombre, (documento, se_ofrece) in casos.items():
            with self.subTest(caso=nombre):
                self.assertEqual(documento.pk in ofrecidos, se_ofrece)
                resp = self.api.get(url, {param: documento.pk})
                if se_ofrece:
                    self.assertEqual(resp.status_code, 200, resp.content)
                    self.assertEqual(resp.json()[param]["id"], documento.pk)
                else:
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertEqual(resp.json(), {param: [mensaje]})

    # ── packing ───────────────────────────────────────────────────────
    def test_packing_totales_por_picking(self):
        casos = {"sin empacar": (self.picking, True)}

        picking, (a, b) = self._crear_picking("PARCIAL", 2, 2)
        self._crear_packing("K1", picking, (a, 1), (a, 1), (b, 1))
        casos["parcial, varios empaques del mismo renglón"] = (picking, True)

        picking, (a, b) = self._crear_picking("COMPLETO", 2, 2)
        self._crear_packing("K2", picking, (a, 1), (b, 1))
        self._crear_packing("K3", picking, (a, 1), (b, 1))
        casos["completo en dos packings"] = (picking, False)

        picking, (a, _) = self._crear_picking("TOTAL", 2, 2)
        self._crear_packing("K4", picking, (a, 4))
        casos["el total cubre aunque un renglón no"] = (picking, False)

        picking, (a,) = self._crear_picking("DE-MAS", 2)
        self._crear_packing("K5", picking, (a, 3))
        casos["empacado de más"] = (picking, False)

        picking, (a,) = self._crear_picking("DECIMAL", Decimal("2.0001"))
        self._crear_packing("K6", picking, (a, 2))
        casos["falta una fracción"] = (picking, True)
        self._assert_candidatos("packings", "pickings", casos)

    def test_packing_lo_cancelado_no_cuenta(self):
        casos = {}

        picking, (a, _) = self._crear_picking("R-CANC", 2, (5, "CANCELADA"))
        self._crear_packing("K1", picking, (a, 2))
        casos["completo sin su renglón cancelado"] = (picking, False)

        picking, (_, cancelada) = self._crear_picking("E-R-CANC", 2, (5, "CANCELADA"))
        self._crear_packing("K2", picking, (cancelada, 5))
        casos["lo empacado del renglón cancelado no cuenta"] = (picking, True)

        picking, (a,) = self._crear_picking("PD-CANC", 2)
        self._crear_packing("K3", picking, (a, 2, "CANCELADO"))
        casos["renglón de packing cancelado"] = (picking, True)

        picking, (a,) = self._crear_picking("K-CANC", 2)
        self._crear_packing("K4", picking, (a, 2), estado="CANCELADO")
        casos["packing cancelado"] = (picking, True)

        picking, (a,) = self._crear_picking("K-CANC-Y-VIVO", 2)
        self._crear_packing("K5", picking, (a, 2), estado="CANCELADO")
        self._crear_packing("K6", picking, (a, 2))
        casos["cancelado y vuelto a empacar"] = (picking, False)
        self._assert_candidatos("packings", "pickings", casos)

    def test_packing_sin_renglones_vivos_o_con_surtido_cero_no_se_ofrece(self):
        """#1538: no hay nada que empacar."""
        casos = {"sin renglones": (self._crear_picking("VACIO")[0], False)}

        picking, (cancelada,) = self._crear_picking("SOLO-CANC", (3, "CANCELADA"))
        self._crear_packing("K1", picking, (cancelada, 3))
        casos["sólo renglones cancelados"] = (picking, False)

        casos["surtido 0"] = (self._crear_picking("CERO", 0)[0], False)

        picking, (a,) = self._crear_picking("CERO-EMPACADO", 0)
        self._crear_packing("K2", picking, (a, 1))
        casos["surtido 0 con empaque"] = (picking, False)
        self._assert_candidatos("packings", "pickings", casos)

    def test_packing_estado_pedido_y_ubicacion(self):
        from wms.models import Picking, Transferencia

        def tr(folio, estado):
            return Transferencia.objects.create(
                empresa=self.empresa, sucursal=self.sucursal, almacen_origen=self.origen,
                almacen_destino=self.destino, folio=folio, usuario=self.usuario, status=estado,
            )

        estados = Transferencia.TransferenciaStatus
        pendiente = next(e for e in estados.values if e != estados.COMPLETADA)
        hacia_embarque = {"almacen": self.origen, "almacen_destino": self.destino}
        casos = {
            "cancelado": (self._crear_picking("CANC", 1, estado=Picking.Estado.CANCELADO)[0], False),
            "pedido retenido": (
                self._crear_picking("RET", 1, pedido=self._pedido_copia("P-RET", retenido=True))[0], False),
            "pedido cancelado": (
                self._crear_picking("PCANC", 1, pedido=self._pedido_copia("P-CANC", estatus=self.pedido.ESTATUS_CANCELADO))[0],
                False),  # #1538
            "pedido dado de baja": (
                self._crear_picking("PBAJA", 1, pedido=self._pedido_copia("P-BAJA", activo=False))[0], False),
            "fuera de EMBARQUE": (self._crear_picking("FUERA", 1, almacen=self.otro)[0], False),
            "TR completada": (
                self._crear_picking("TR-OK", 1, transferencia=tr("TR-1", estados.COMPLETADA), **hacia_embarque)[0], True),
            "TR sin completar": (
                self._crear_picking("TR-PEND", 1, transferencia=tr("TR-2", pendiente), **hacia_embarque)[0], False),
            "TR sin estatus": (
                self._crear_picking("TR-NULL", 1, transferencia=tr("TR-3", None), **hacia_embarque)[0], False),
            "destino sin TR": (self._crear_picking("SIN-TR", 1, **hacia_embarque)[0], False),
        }
        self._assert_candidatos("packings", "pickings", casos)

    # ── despacho ──────────────────────────────────────────────────────
    def test_despacho_todos_los_renglones_vivos(self):
        _, (a, b) = self._crear_picking("BASE", 5, 5)
        picking = a.picking
        casos = {"sin despachar": (self._crear_packing("K0", picking, (a, 1))[0], True)}

        packing, (x, _) = self._crear_packing("K1", picking, (a, 1), (b, 1))
        self._crear_despacho(packing, x)
        casos["falta un renglón"] = (packing, True)

        packing, (x, y) = self._crear_packing("K2", picking, (a, 1), (b, 1))
        self._crear_despacho(packing, x)
        self._crear_despacho(packing, y)
        casos["completo en dos despachos"] = (packing, False)

        packing, (x, _) = self._crear_packing("K3", picking, (a, 1), (b, 1, "CANCELADO"))
        self._crear_despacho(packing, x)
        casos["completo sin su renglón cancelado"] = (packing, False)

        packing, (_, cancelado) = self._crear_packing("K4", picking, (a, 1), (b, 1, "CANCELADO"))
        self._crear_despacho(packing, cancelado)
        casos["sólo se despachó el renglón cancelado"] = (packing, True)

        packing, (x,) = self._crear_packing("K5", picking, (a, 0))
        self._crear_despacho(packing, x)
        casos["la cantidad no importa"] = (packing, False)
        self._assert_candidatos("despachos", "packings", casos)

    def test_despacho_cancelado_libera_sus_renglones(self):
        _, (a, b) = self._crear_picking("BASE", 5, 5)
        picking = a.picking
        casos = {}

        packing, (x,) = self._crear_packing("K1", picking, (a, 1))
        self._crear_despacho(packing, x, estado="CANCELADO")
        casos["despacho cancelado"] = (packing, True)

        packing, (x,) = self._crear_packing("K2", picking, (a, 1))
        self._crear_despacho(packing, x, estado="CANCELADO")
        self._crear_despacho(packing, x)
        casos["cancelado y vuelto a despachar"] = (packing, False)

        packing, (x, y) = self._crear_packing("K3", picking, (a, 1), (b, 1))
        self._crear_despacho(packing, x)
        self._crear_despacho(packing, y, estado="CANCELADO")
        casos["uno activo y otro cancelado"] = (packing, True)
        self._assert_candidatos("despachos", "packings", casos)

    def test_despacho_sin_renglones_vivos_estado_y_pedido(self):
        from wms.models import Picking

        picking, (a, linea_cancelada) = self._crear_picking("BASE", 5, (5, "CANCELADA"))
        packing, (cancelado,) = self._crear_packing("K1", picking, (a, 1, "CANCELADO"))
        self._crear_despacho(packing, cancelado)
        casos = {
            # #1538: sin renglones vivos no hay nada que despachar.
            "sin renglones": (self._crear_packing("K0", picking)[0], False),
            "sólo renglones cancelados": (packing, False),
            "cancelado": (self._crear_packing("K2", picking, (a, 1), estado="CANCELADO")[0], False),
            "renglón de picking cancelado": (self._crear_packing("K3", picking, (linea_cancelada, 1))[0], True),
        }
        for nombre, campos, se_ofrece in (
            ("pedido retenido", {"retenido": True}, False),
            ("pedido cancelado", {"estatus": self.pedido.ESTATUS_CANCELADO}, False),
            ("pedido dado de baja", {"activo": False}, False),
        ):
            otro, (linea,) = self._crear_picking(nombre, 1, pedido=self._pedido_copia(nombre, **campos))
            casos[nombre] = (self._crear_packing(f"K-{nombre}", otro, (linea, 1))[0], se_ofrece)
        otro, (linea,) = self._crear_picking("PK-CANC", 1, estado=Picking.Estado.CANCELADO)
        casos["picking cancelado"] = (self._crear_packing("K-PK-CANC", otro, (linea, 1))[0], True)
        self._assert_candidatos("despachos", "packings", casos)

    # ── consultas ─────────────────────────────────────────────────────
    def test_las_consultas_no_crecen_con_el_historial(self):
        pendiente, _ = self._crear_packing("K-PEND", self.picking, (self.linea_m, 1))
        casos = (
            # (url, parámetros, máximo: lo que costaba antes del refactor)
            (f"{self.PICKINGS}onboarding/", {}, 8),
            (f"{self.PICKINGS}onboarding/", {"almacen_origen": self.origen.pk}, 9),
            (f"{self.PACKINGS}onboarding/", {}, 5),
            (f"{self.PACKINGS}onboarding/", {"picking": self.picking.pk}, 10),
            (f"{self.DESPACHOS}onboarding/", {}, 6),
            (f"{self.DESPACHOS}onboarding/", {"packing": pendiente.pk}, 15),
        )
        antes = [self._consultas(url, **params) for url, params, _ in casos]
        for n in range(5):
            picking, (a,) = self._crear_picking(f"H-{n}", 1)
            packing, (x,) = self._crear_packing(f"HK-{n}", picking, (a, 1))
            self._crear_despacho(packing, x)
            self._crear_picking(f"C-{n}", 1)
            self._crear_packing(f"CK-{n}", self.picking, (self.linea_g, 0))
        for (url, params, maximo), previas in zip(casos, antes):
            with self.subTest(url=url, params=params):
                self.assertEqual(self._consultas(url, **params), previas)
                self.assertLessEqual(previas, maximo)


class OnboardingIdInvalidoEC987Tests(_OnboardingsEC987Fixture):
    """Un id inválido en los onboardings de packing y despacho es 400 con su clave, como
    en el de picking (antes, 500)."""

    def test_id_invalido_es_400_con_su_clave(self):
        for url, params in (
            (f"{self.PACKINGS}onboarding/", ("picking", "picking_id")),
            (f"{self.DESPACHOS}onboarding/", ("packing", "packing_id")),
        ):
            for param in params:
                for valor in ("abc", "1.5", "0", "-1"):
                    with self.subTest(url=url, param=param, valor=valor):
                        resp = self.api.get(url, {param: valor})
                        self.assertEqual(resp.status_code, 400, resp.content)
                        self.assertEqual(resp.json(), {params[0]: ["Debe ser un id numérico mayor a 0."]})
            with self.subTest(url=url, caso="fuera de rango"):
                self.assertEqual(self.api.get(url, {params[0]: "9" * 25}).status_code, 400)

    def test_id_vacio_es_el_paso_1(self):
        for url, param, lista in (
            (f"{self.PACKINGS}onboarding/", "picking", "pickings"),
            (f"{self.DESPACHOS}onboarding/", "packing", "packings"),
        ):
            with self.subTest(url=url):
                datos = self._get_ok(url, **{param: ""})
                self.assertIsNone(datos[param])
                self.assertIn(lista, datos)


class VistaDetalleOnboardingEC987Tests(_OnboardingsEC987Fixture):
    """``?vista=detalle`` en el paso 2 de los onboardings: sin lo que ya trajo el paso 1.
    Sin el parámetro, con otro valor o sin documento, la respuesta de siempre."""

    CATALOGOS = {
        "pedidos", "pedidos_truncado", "operadores", "almacenes", "almacenes_origen", "almacenes_destino",
    }
    BANDERAS = {
        "operadores_truncado", "almacenes_truncado", "almacenes_origen_truncado", "almacenes_destino_truncado",
    }
    DETALLE_PICKING = {"almacen_origen", "almacen_destino", "header", "pedido", "picking_detalle"}

    def setUp(self):
        super().setUp()
        self.por_surtir = self._pedido_por_surtir("P-987")

    def _casos(self):
        """``(url, parámetros del paso 2, claves que quita la vista)``."""
        packing, _ = self._crear_packing("K-987", self.picking, (self.linea_m, 1))
        return (
            (f"{self.PICKINGS}onboarding/",
             {"pedido": self.por_surtir.pk, "almacen_origen": self.origen.pk}, self.CATALOGOS),
            (f"{self.PACKINGS}onboarding/", {"picking": self.picking.pk}, {"pickings"}),
            (f"{self.DESPACHOS}onboarding/", {"packing": packing.pk}, {"packings"}),
        )

    def test_quita_solo_lo_del_paso_1(self):
        for url, params, quita in self._casos():
            with self.subTest(url=url):
                completa = self._get_ok(url, **params)
                ligera = self._get_ok(url, vista="detalle", **params)
                self.assertTrue(quita <= set(completa))
                self.assertEqual(set(completa) - set(ligera) - self.BANDERAS, quita)
                for datos in (completa, ligera):
                    datos.get("header", {}).pop("fecha_picking_sugerida", None)  # la hora de la petición
                self.assertEqual(ligera, {k: v for k, v in completa.items() if k in ligera})

    def test_claves_del_detalle(self):
        picking, packing, despacho = [
            set(self._get_ok(url, vista="detalle", **params)) for url, params, _ in self._casos()
        ]
        self.assertEqual(picking, self.DETALLE_PICKING)
        self.assertEqual(packing, {"picking", "packing_detalle"})
        self.assertEqual(despacho, {"envios", "packing", "despacho_detalle", "embarque", "choferes"})

    def test_otro_valor_o_sin_documento_no_cambia_nada(self):
        for url, params, quita in self._casos():
            for vista in ("lista", "DETALLE", "x", ""):
                with self.subTest(url=url, vista=vista):
                    self.assertEqual(set(self._get_ok(url, vista=vista, **params)), set(self._get_ok(url, **params)))
            with self.subTest(url=url, caso="paso 1"):
                paso_1 = self._get_ok(url, vista="detalle")
                self.assertEqual(set(paso_1), set(self._get_ok(url)))
                self.assertTrue(quita <= set(paso_1))

    def test_el_documento_que_ya_no_es_candidato_sigue_en_400(self):
        picking, (a,) = self._crear_picking("COMPLETO", 1)
        packing, (x,) = self._crear_packing("K-COMPLETO", picking, (a, 1))
        self._crear_despacho(packing, x)
        for url, params in (
            (f"{self.PICKINGS}onboarding/", {"pedido": self.pedido.pk}),  # ya no tiene nada por surtir
            (f"{self.PACKINGS}onboarding/", {"picking": picking.pk}),
            (f"{self.DESPACHOS}onboarding/", {"packing": packing.pk}),
        ):
            with self.subTest(url=url):
                resp = self.api.get(url, {"vista": "detalle", **params})
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(list(resp.json()), list(params))

    def test_sin_empresa_tampoco_trae_el_paso_1(self):
        sin_empresa = Usuario.objects.create(
            username="ec987-sin", email="ec987-sin@example.com", is_superuser=True,
        )
        for url, params, quita in self._casos():
            with self.subTest(url=url):
                self.assertTrue(quita.isdisjoint(self._get_ok(url, sin_empresa, vista="detalle", **params)))
                self.assertTrue(quita <= set(self._get_ok(url, sin_empresa, **params)))

    def test_las_mismas_claves_con_y_sin_empresa(self):
        sin_empresa = Usuario.objects.create(
            username="ec987-claves", email="ec987-claves@example.com", is_superuser=True,
        )
        for url, params, _ in self._casos():
            for consulta in ({}, params, {"vista": "detalle"}, {"vista": "detalle", **params}):
                with self.subTest(url=url, consulta=consulta):
                    con_empresa = self._get_ok(url, **consulta)
                    self.assertEqual(set(self._get_ok(url, sin_empresa, **consulta)), set(con_empresa))
        for vista in ({}, {"vista": "detalle"}):
            datos = self._get_ok(f"{self.DESPACHOS}onboarding/", sin_empresa, packing=1, **vista)
            self.assertEqual(datos["choferes"], [])

    def test_origen_y_destino_pedidos_con_nombre(self):
        datos = self._get_ok(
            f"{self.PICKINGS}onboarding/", vista="detalle", pedido=self.por_surtir.pk,
            almacen_origen=self.origen.pk, almacen_destino=self.otro.pk,
        )
        for clave, almacen in (("almacen_origen", self.origen), ("almacen_destino", self.otro)):
            with self.subTest(clave=clave):
                self.assertEqual(datos[clave], {
                    "id": almacen.pk, "codigo": almacen.codigo, "nombre": almacen.nombre,
                    "sucursal": self.sucursal.pk,
                })
        # Sin pedirlo, la sugerencia: el de la programación (EMBARQUE).
        datos = self._get_ok(f"{self.PICKINGS}onboarding/", vista="detalle", pedido=self.por_surtir.pk)
        self.assertEqual(datos["almacen_destino"]["id"], self.destino.pk)

    def test_destino_inaccesible_es_400_como_el_origen(self):
        from inventarios.models import Almacen

        otra = Empresa.objects.create(codigo="ec987-b", razon_social="Otra SA")
        matriz_b = Sucursal.objects.create(empresa=otra, codigo="MTB", nombre="Matriz B")
        norte = Sucursal.objects.create(empresa=self.empresa, codigo="NTE", nombre="Norte")
        ajeno = Almacen.objects.create(codigo="X", nombre="Ajeno", empresa=otra, sucursal=matriz_b, permite_entrada=True)
        del_norte = Almacen.objects.create(
            codigo="N", nombre="Norte", empresa=self.empresa, sucursal=norte, permite_entrada=True,
        )
        normal = _usuario_wms(self.empresa, self.sucursal, "ec987-destino", "C-WMS-PICKING")
        casos = (
            (self.usuario, ajeno.pk, "Almacén no encontrado o sin acceso."),
            (self.usuario, 999999, "Almacén no encontrado o sin acceso."),
            (normal, del_norte.pk, "Almacén no encontrado o sin acceso."),
            (self.usuario, "abc", "Debe ser un id numérico mayor a 0."),
        )
        for param in ("almacen_destino", "almacen_origen"):
            for user, valor, mensaje in casos:
                with self.subTest(param=param, user=user.username, valor=valor):
                    resp = _api_de(user).get(
                        f"{self.PICKINGS}onboarding/",
                        {"vista": "detalle", "pedido": self.por_surtir.pk, param: valor},
                    )
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertEqual(resp.json(), {param: [mensaje]})
        self._get_ok(  # el admin sí alcanza el almacén de la otra sucursal
            f"{self.PICKINGS}onboarding/", vista="detalle", pedido=self.por_surtir.pk, almacen_destino=del_norte.pk,
        )

    def test_consultas_que_ahorra(self):
        for (url, params, _), (completa, ligera) in zip(self._casos(), ((16, 12), (7, 6), (12, 11))):
            with self.subTest(url=url):
                self.assertEqual(self._consultas(url, **params), completa)
                self.assertEqual(self._consultas(url, vista="detalle", **params), ligera)


class NombreClienteOnboardings1870Tests(_OnboardingsEC987Fixture):
    """#1870: ``cliente_nombre`` en los onboardings de packing y despacho (lista y paso 2)
    y en sus ``selector/`` es el congelado en el pedido (el de Ventas y Surtido) aunque
    el catálogo cambie después; vacío o sólo espacios, el del catálogo. Las consultas no
    cambian (``VistaDetalleOnboardingEC987Tests.test_consultas_que_ahorra``)."""

    def setUp(self):
        super().setUp()
        self.packing, _ = self._crear_packing("K-1870", self.picking, (self.linea_m, 1))

    def _nombres(self):
        """``cliente_nombre`` de ``self.picking`` y ``self.packing`` en cada respuesta."""
        def de(filas, documento):
            return next(f["cliente_nombre"] for f in filas if f["id"] == documento.pk)

        empacar = self._get_ok(f"{self.PACKINGS}onboarding/", picking=self.picking.pk)
        despachar = self._get_ok(f"{self.DESPACHOS}onboarding/", packing=self.packing.pk)
        return {
            "packing: lista": de(empacar["pickings"], self.picking),
            "packing: paso 2": empacar["picking"]["cliente_nombre"],
            "pickings/selector/": de(self._get_ok(f"{self.PICKINGS}selector/")["results"], self.picking),
            "despacho: lista": de(despachar["packings"], self.packing),
            "despacho: paso 2": despachar["packing"]["cliente_nombre"],
            "packings/selector/": de(self._get_ok(f"{self.PACKINGS}selector/")["results"], self.packing),
        }

    def test_la_foto_del_pedido_y_el_catalogo_si_esta_vacia(self):
        from terceros.models import Cliente
        from ventas.models import Pedido

        Cliente.objects.filter(pk=self.pedido.cliente_id).update(nombre="Cliente Renombrado")
        for foto, esperado in (("  Cliente Foto  ", "Cliente Foto"), ("   ", "Cliente Renombrado"), (None, "Cliente Renombrado")):
            Pedido.objects.filter(pk=self.pedido.pk).update(cliente_nombre=foto)
            with self.subTest(foto=foto):
                nombres = self._nombres()
                self.assertEqual(nombres, dict.fromkeys(nombres, esperado))


class TopesOnboardingPickingEC987Tests(_OnboardingsEC987Fixture):
    """Las banderas ``*_truncado``; origen y destino se filtran antes del tope y siempre
    están en ``almacenes``. ``self.empresa`` tiene 3 almacenes y 1 usuario."""

    LIMITE = "wms.services.picking_pipeline.catalogs.LIMITE_CATALOGO"

    def _onboarding(self, limite=3, user=None, **params):
        with patch(self.LIMITE, limite):
            return self._get_ok(f"{self.PICKINGS}onboarding/", user, **params)

    def _almacen(self, codigo, **flags):
        from inventarios.models import Almacen

        return Almacen.objects.create(
            codigo=codigo, nombre=codigo, empresa=self.empresa, sucursal=self.sucursal, **flags,
        )

    def test_las_banderas_solo_si_quedaron_filas_fuera(self):
        for n in range(2):
            _usuario_wms(self.empresa, self.sucursal, f"ec987-op{n}")
        exacto = self._onboarding()
        self.assertEqual((len(exacto["operadores"]), len(exacto["almacenes"])), (3, 3))
        self.assertEqual((exacto["operadores_truncado"], exacto["almacenes_truncado"]), (False, False))

        _usuario_wms(self.empresa, self.sucursal, "ec987-op-extra")
        operadores = self._onboarding()
        self.assertEqual(len(operadores["operadores"]), 3)
        self.assertEqual((operadores["operadores_truncado"], operadores["almacenes_truncado"]), (True, False))

        self._almacen("ZZ")  # sin flags: no entra en origen ni en destino
        almacenes = self._onboarding()
        self.assertEqual(len(almacenes["almacenes"]), 3)
        self.assertEqual((almacenes["operadores_truncado"], almacenes["almacenes_truncado"]), (True, True))

    def test_origen_y_destino_se_filtran_antes_del_tope(self):
        from inventarios.models import Almacen

        Almacen.objects.filter(empresa=self.empresa).update(permite_salida=False, permite_entrada=False)
        # Por código quedan después de los tres primeros: antes se perdían con el corte.
        salida = self._almacen("ZZ-S", permite_salida=True)
        entrada = self._almacen("ZZ-E", permite_entrada=True)
        datos = self._onboarding()
        ids = {clave: [a["id"] for a in datos[clave]] for clave in ("almacenes", "almacenes_origen", "almacenes_destino")}
        self.assertEqual((ids["almacenes_origen"], ids["almacenes_destino"]), ([salida.pk], [entrada.pk]))
        # Los 3 primeros por código (BOR, EMB, PT) y, al final, los dos que no cabían.
        self.assertEqual(ids["almacenes"], [self.otro.pk, self.destino.pk, self.origen.pk, salida.pk, entrada.pk])
        self.assertIs(datos["almacenes_truncado"], True)
        self.assertEqual((datos["almacenes_origen_truncado"], datos["almacenes_destino_truncado"]), (False, False))
        # La misma fila que en ``almacenes``.
        self.assertEqual(set(datos["almacenes_origen"][0]), set(datos["almacenes"][0]))

        # Cada bandera es de su lista: sólo se recorta origen.
        for n in range(4):
            self._almacen(f"ZZ-{n}", permite_salida=True)
        datos = self._onboarding()
        self.assertEqual((len(datos["almacenes_origen"]), len(datos["almacenes_destino"])), (3, 1))
        self.assertEqual((datos["almacenes_origen_truncado"], datos["almacenes_destino_truncado"]), (True, False))

    def test_mas_de_100_almacenes_con_el_tope_real(self):
        """El paso 2 busca en ``almacenes`` el nombre del origen y del destino elegidos."""
        from inventarios.models import Almacen

        Almacen.objects.filter(empresa=self.empresa).update(permite_salida=False, permite_entrada=False)
        comun = {"empresa": self.empresa, "sucursal": self.sucursal}
        # ``n`` fija el orden por código: los de entrada y salida quedan al final.
        Almacen.objects.bulk_create([
            Almacen(codigo=f"M{n:03}", nombre=f"Almacén {n}", permite_salida=n >= 130, permite_entrada=n == 249, **comun)
            for n in range(250)
        ])
        por_surtir = self._pedido_por_surtir("P-100")
        for params in ({}, {"pedido": por_surtir.pk, "almacen_origen": self.origen.pk}):
            with self.subTest(params=params):
                datos = self._get_ok(f"{self.PICKINGS}onboarding/", **params)
                ids = {c: [a["id"] for a in datos[c]] for c in ("almacenes", "almacenes_origen", "almacenes_destino")}
                self.assertEqual((len(ids["almacenes_origen"]), len(ids["almacenes_destino"])), (100, 1))
                self.assertEqual(
                    [datos[f"{c}_truncado"] for c in ("almacenes", "almacenes_origen", "almacenes_destino")],
                    [True, True, False],
                )
                # 100 primeros + 100 de origen + 1 de destino, sin repetir.
                self.assertEqual(len(ids["almacenes"]), 201)
                self.assertEqual(len(set(ids["almacenes"])), 201)
                self.assertTrue({*ids["almacenes_origen"], *ids["almacenes_destino"]} <= set(ids["almacenes"]))
        self.assertEqual(
            set(self._get_ok(f"{self.PICKINGS}onboarding/", vista="detalle", **params)),
            VistaDetalleOnboardingEC987Tests.DETALLE_PICKING,
        )

    def test_sin_flags_origen_y_destino_vacios(self):
        """#1539: sin respaldo al catálogo completo; el alta rechazaría esos almacenes."""
        from inventarios.models import Almacen

        Almacen.objects.filter(empresa=self.empresa).update(permite_salida=False, permite_entrada=False)
        for limite in (3, 2):
            with self.subTest(limite=limite):
                datos = self._onboarding(limite)
                for clave in ("almacenes_origen", "almacenes_destino"):
                    self.assertEqual(datos[clave], [])
                    self.assertIs(datos[f"{clave}_truncado"], False)

    def test_operadores_con_la_sucursal_por_m2m(self):
        """#1539: como ``sucursales_permitidas()``: ``sucursal_default`` o el M2M."""
        norte = Sucursal.objects.create(empresa=self.empresa, codigo="NTE-1539", nombre="Norte")
        por_m2m = Usuario.objects.create(
            username="ec1539-m2m", email="ec1539-m2m@x.test", empresa=self.empresa, sucursal_default=norte)
        por_m2m.sucursales.add(self.sucursal)
        fuera = Usuario.objects.create(
            username="ec1539-fuera", email="ec1539-fuera@x.test", empresa=self.empresa, sucursal_default=norte)
        normal = _usuario_wms(self.empresa, self.sucursal, "ec1539-normal", "C-WMS-PICKING")
        ids = [o["id"] for o in self._onboarding(100, normal)["operadores"]]
        self.assertIn(por_m2m.pk, ids)
        self.assertNotIn(fuera.pk, ids)

    def test_almacen_inactivo_no_se_ofrece(self):
        """#1539: solo ``ACTIVO``, como el alta."""
        from inventarios.models import Almacen

        inactivo = Almacen.objects.filter(empresa=self.empresa).order_by("codigo", "pk").first()
        Almacen.objects.filter(pk=inactivo.pk).update(estatus="INACTIVO")
        datos = self._onboarding(100)
        for clave in ("almacenes", "almacenes_origen", "almacenes_destino"):
            self.assertNotIn(inactivo.pk, [a["id"] for a in datos[clave]])

    def test_origen_y_destino_conservan_el_alcance_con_recorte(self):
        from inventarios.models import Almacen

        norte = Sucursal.objects.create(empresa=self.empresa, codigo="NTE", nombre="Norte")
        otra = Empresa.objects.create(codigo="ec987-c", razon_social="Otra SA")
        for empresa, sucursal in ((self.empresa, norte), (otra, self.sucursal)):
            Almacen.objects.create(
                codigo="AA", nombre="Fuera", empresa=empresa, sucursal=sucursal, permite_salida=True, permite_entrada=True,
            )
        normal = _usuario_wms(self.empresa, self.sucursal, "ec987-alcance", "C-WMS-PICKING")
        datos = self._onboarding(2, normal)
        self.assertTrue(datos["almacenes_truncado"])
        for clave in ("almacenes", "almacenes_origen", "almacenes_destino"):
            with self.subTest(clave=clave):
                self.assertEqual([a["codigo"] for a in datos[clave]], ["BOR", "EMB"])

    def test_consultas(self):
        """Con todo dentro del tope no hay consultas nuevas; con recorte, dos fijas."""
        url = f"{self.PICKINGS}onboarding/"
        self.assertEqual(self._consultas(url), 5)
        with patch(self.LIMITE, 2):
            self.assertEqual(self._consultas(url), 7)
            for n in range(5):
                self._almacen(f"ZZ-{n}", permite_salida=True, permite_entrada=True)
            self.assertEqual(self._consultas(url), 7)

    def test_sin_empresa_las_banderas_van_en_false(self):
        sin_empresa = Usuario.objects.create(
            username="ec987-vacio", email="ec987-vacio@example.com", is_superuser=True,
        )
        datos = self._onboarding(user=sin_empresa)
        self.assertEqual(set(datos), set(self._onboarding()))
        for clave in ("pedidos_truncado", *VistaDetalleOnboardingEC987Tests.BANDERAS):
            self.assertIs(datos[clave], False)


class SelectoresEC987Tests(_OnboardingsEC987Fixture):
    """``pickings/selector/`` (empacar) y ``packings/selector/`` (despachar): contrato de
    EC-886 sobre los mismos candidatos del onboarding."""

    SEL_PICKINGS = "/api/v1/wms/pickings/selector/"
    SEL_PACKINGS = "/api/v1/wms/packings/selector/"

    def setUp(self):
        super().setUp()
        self.packing, _ = self._crear_packing("EMB-1", self.picking, (self.linea_m, 1))

    def _ids(self, url, user=None, **params):
        return [fila["id"] for fila in self._get_ok(url, user, **params)["results"]]

    def _no_candidatos(self):
        """``{url: documento que dejó de ser candidato}``."""
        picking, (a,) = self._crear_picking("CERRADO", 1)
        packing, (x,) = self._crear_packing("EMB-CERRADO", picking, (a, 1))
        self._crear_despacho(packing, x)
        return {self.SEL_PICKINGS: picking, self.SEL_PACKINGS: packing}

    def test_mismos_documentos_orden_y_fila_que_el_onboarding(self):
        from wms.models import Packing, Picking

        self._no_candidatos()
        for n in range(3):
            picking, (a,) = self._crear_picking(f"MAS-{n}", 2)
            self._crear_packing(f"EMB-MAS-{n}", picking, (a, 1))
        # Misma fecha: desempata el id.
        for modelo in (Picking, Packing):
            modelo.objects.filter(folio__contains="MAS-").update(created_at=self.picking.created_at)
        for url, onboarding, lista in (
            (self.SEL_PICKINGS, f"{self.PACKINGS}onboarding/", "pickings"),
            (self.SEL_PACKINGS, f"{self.DESPACHOS}onboarding/", "packings"),
        ):
            with self.subTest(url=url):
                datos = self._get_ok(url)
                self.assertEqual(set(datos), {"count", "next", "previous", "results"})
                self.assertEqual(datos["results"], self._get_ok(onboarding)[lista])
                self.assertEqual(datos["count"], 4)
                nuevos = [f["id"] for f in datos["results"] if "MAS-" in f["folio"]]
                self.assertEqual(nuevos, sorted(nuevos, reverse=True))

    def test_los_campos_de_openapi_son_los_de_la_fila(self):
        from wms.api.selectores import PackingCandidatoSerializer, PickingCandidatoSerializer

        for url, serializer in (
            (self.SEL_PICKINGS, PickingCandidatoSerializer), (self.SEL_PACKINGS, PackingCandidatoSerializer),
        ):
            with self.subTest(url=url):
                self.assertEqual(set(serializer().fields), set(self._get_ok(url)["results"][0]))

    def test_pagina_y_llega_a_lo_que_el_onboarding_corta(self):
        for n in range(51):
            picking, (a,) = self._crear_picking(f"N-{n}", 2)
            self._crear_packing(f"EMB-N-{n}", picking, (a, 1))
        for url, documento in ((self.SEL_PICKINGS, self.picking), (self.SEL_PACKINGS, self.packing)):
            with self.subTest(url=url):
                primera = self._get_ok(url)  # 50 por omisión
                self.assertEqual((primera["count"], len(primera["results"])), (52, 50))
                self.assertIsNotNone(primera["next"])
                self.assertNotIn(documento.pk, [f["id"] for f in primera["results"]])
                ultima = self._get_ok(url, limit=10, offset=50)
                self.assertEqual((len(ultima["results"]), ultima["next"]), (2, None))
                self.assertEqual(ultima["results"][-1]["id"], documento.pk)
                self.assertEqual(self._ids(url, q=documento.folio), [documento.pk])

    def test_parametros_invalidos_son_400(self):
        for url in (self.SEL_PICKINGS, self.SEL_PACKINGS):
            for params in ({"limit": "0"}, {"limit": "x"}, {"offset": "-1"}, {"ids": "1,x"}, {"ids": "1,,2"}, {"ids": "0"}):
                with self.subTest(url=url, params=params):
                    resp = self.api.get(url, params)
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertEqual(list(resp.json()), list(params))

    def test_byte_nulo_en_q_es_400(self):
        for url, documento in ((self.SEL_PICKINGS, self.picking), (self.SEL_PACKINGS, self.packing)):
            for valor in ("\x00", "PK\x00", " \x00 "):
                with self.subTest(url=url, valor=valor):
                    resp = self.api.get(url, {"q": valor})
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertEqual(resp.json(), {"q": ["No se permiten caracteres nulos."]})
            with self.subTest(url=url, caso="con ids no se lee q"):
                self.assertEqual(self._ids(url, ids=documento.pk, q="\x00"), [documento.pk])

    def test_busca_en_lo_que_busca_el_front(self):
        from inventarios.models import Almacen
        from terceros.models import Cliente

        pedido = self._pedido_copia("PED-ROJO", cliente=Cliente.objects.create(empresa=self.empresa, nombre="Hospital Sur"))
        bodega = Almacen.objects.create(
            codigo="BOD", nombre="Bodega Azul", empresa=self.empresa, sucursal=self.sucursal,
        )
        # Salió de la bodega y su TR ya lo dejó en EMBARQUE.
        picking, (a,) = self._crear_picking(
            "SURT-VERDE", 2, pedido=pedido, almacen=bodega, almacen_destino=self.destino,
            transferencia=self.picking.transferencia,
        )
        packing, _ = self._crear_packing("EMB-GRIS", picking, (a, 1))
        comunes = ("ped-rojo", "hospital", "  bodega az  ")
        for url, documento, terminos in (
            (self.SEL_PICKINGS, picking, (*comunes, "surt-ver")),
            (self.SEL_PACKINGS, packing, (*comunes, "emb-gr", "surt-ver")),
        ):
            for q in terminos:
                with self.subTest(url=url, q=q):
                    self.assertEqual(self._ids(url, q=q), [documento.pk])
            with self.subTest(url=url, caso="sin coincidencias"):
                self.assertEqual(self._get_ok(url, q="nada-de-esto")["count"], 0)
            with self.subTest(url=url, caso="vacío"):
                self.assertEqual(len(self._ids(url, q=" ")), 2)

    def test_pickings_busca_por_almacen_actual(self):
        # En EMBARQUE por su TR (``self.picking``) o porque ahí está su ``almacen``.
        fijo, _ = self._crear_picking("FIJO", 1)
        self.assertEqual(self._ids(self.SEL_PICKINGS, q="embarq"), [fijo.pk, self.picking.pk])
        # El destino de un picking que aún no se mueve no es su almacén actual.
        sin_mover, _ = self._crear_picking("SIN-MOVER", 1, almacen_destino=self.otro)
        self.assertEqual(self._ids(self.SEL_PICKINGS, q="bordados"), [])
        self.assertIn(sin_mover.pk, self._ids(self.SEL_PICKINGS, q="embarq"))

    def test_buscan_y_muestran_el_nombre_de_cliente_del_pedido(self):
        """#1926: los selectores buscan el nombre guardado en el pedido (el que muestran)
        y, de respaldo, el del catálogo; el listado y el detalle de pickings lo
        resuelven igual: primero el del pedido."""
        from terceros.models import Cliente

        cliente = Cliente.objects.create(empresa=self.empresa, nombre="Hospital Catálogo")
        pedido = self._pedido_copia("PED-1926", cliente=cliente, cliente_nombre="Clínica Renombrada")
        picking, (a,) = self._crear_picking("SURT-1926", 2, pedido=pedido)
        packing, _ = self._crear_packing("EMB-1926", picking, (a, 1))
        for url, documento in ((self.SEL_PICKINGS, picking), (self.SEL_PACKINGS, packing)):
            for q in ("renombrada", "hospital catál"):
                with self.subTest(url=url, q=q):
                    self.assertEqual(self._ids(url, q=q), [documento.pk])
        detalle = self._get_ok(f"{self.PICKINGS}{picking.pk}/")
        self.assertEqual(detalle["cliente_nombre"], "Clínica Renombrada")
        for params in ({}, {"resumen": "1"}):
            with self.subTest(**params):
                datos = self._get_ok(self.PICKINGS, **params)
                filas = {f["id"]: f for f in (datos["results"] if isinstance(datos, dict) else datos)}
                self.assertEqual(filas[picking.pk]["cliente_nombre"], "Clínica Renombrada")
        # Sin foto en el pedido, el del catálogo.
        type(pedido).objects.filter(pk=pedido.pk).update(cliente_nombre="  ")
        self.assertEqual(self._get_ok(f"{self.PICKINGS}{picking.pk}/")["cliente_nombre"], "Hospital Catálogo")

    def test_packings_busca_por_almacen_de_empaque(self):
        """#1928: el packing se encuentra por el almacén donde se empacó, también si
        el picking conserva otro almacén de origen."""
        from inventarios.models import Almacen

        patio = Almacen.objects.create(codigo="PAT", nombre="Patio Empaque", empresa=self.empresa, sucursal=self.sucursal)
        picking, (a,) = self._crear_picking("SURT-1928", 2)
        packing, _ = self._crear_packing("EMB-1928", picking, (a, 1), almacen_empaque=patio)
        self.assertEqual(self._ids(self.SEL_PACKINGS, q="patio emp"), [packing.pk])

    def test_ids_no_salta_las_exclusiones_ni_aplica_q(self):
        cerrados = self._no_candidatos()
        for url, vigente in ((self.SEL_PICKINGS, self.picking), (self.SEL_PACKINGS, self.packing)):
            with self.subTest(url=url):
                cerrado = cerrados[url]
                datos = self._get_ok(url, ids=f"{vigente.pk},{cerrado.pk},999999", q="nada-de-esto")
                self.assertEqual((datos["count"], [f["id"] for f in datos["results"]]), (1, [vigente.pk]))
                self.assertEqual(self._ids(url, ids=cerrado.pk), [])

    def test_mas_de_50_ids_caben_en_una_pagina(self):
        pks = [self._crear_picking(f"L-{n}", 1)[0].pk for n in range(55)]
        datos = self._get_ok(self.SEL_PICKINGS, ids=",".join(map(str, pks)))
        self.assertEqual((len(datos["results"]), datos["next"]), (55, None))

    def test_permiso_el_del_alta(self):
        otros = {
            self.SEL_PICKINGS: ("C-WMS-PACKING", ("R-WMS-PACKING", "R-WMS-PICKING", "C-WMS-PICKING", "C-WMS-ENVIO")),
            self.SEL_PACKINGS: ("C-WMS-ENVIO", ("R-WMS-PACKING", "R-WMS-ENVIO", "C-WMS-PACKING", "C-WMS-PICKING")),
        }
        for n, (url, (codigo, sin_acceso)) in enumerate(otros.items()):
            con = _api_de(_usuario_wms(self.empresa, self.sucursal, f"ec987-con{n}", codigo))
            sin = _api_de(_usuario_wms(self.empresa, self.sucursal, f"ec987-sin{n}", *sin_acceso))
            with self.subTest(url=url):
                for metodo in ("get", "head"):
                    self.assertEqual(getattr(con, metodo)(url).status_code, 200)
                    self.assertEqual(getattr(sin, metodo)(url).status_code, 403)
                self.assertEqual(sin.get(url).json(), {"detail": f"No tienes permiso para esta acción ({codigo})."})
                self.assertEqual(APIClient().get(url).status_code, 401)
                self.assertEqual(con.post(url, {}, format="json").status_code, 405)

    def test_empresa_y_sucursal(self):
        otra = Empresa.objects.create(codigo="ec987-d", razon_social="Otra SA")
        matriz_b = Sucursal.objects.create(empresa=otra, codigo="MTB", nombre="Matriz B")
        norte = Sucursal.objects.create(empresa=self.empresa, codigo="NTE", nombre="Norte")
        codigos = ("C-WMS-PACKING", "C-WMS-ENVIO")
        sin_empresa = Usuario.objects.create(
            username="ec987-nadie", email="ec987-nadie@example.com", is_superuser=True,
        )
        por_m2m = _usuario_wms(self.empresa, norte, "ec987-m2m", *codigos)
        por_m2m.sucursales.add(self.sucursal)
        for url, documento in ((self.SEL_PICKINGS, self.picking), (self.SEL_PACKINGS, self.packing)):
            for user, visible in (
                (_usuario_wms(otra, matriz_b, f"ec987-b{documento.pk}{url[14]}", *codigos), False),
                (_usuario_wms(otra, matriz_b, f"ec987-sb{documento.pk}{url[14]}", is_superuser=True), False),
                (_usuario_wms(self.empresa, norte, f"ec987-n{documento.pk}{url[14]}", *codigos), False),
                (sin_empresa, False),
                (por_m2m, True),
                (_usuario_wms(self.empresa, norte, f"ec987-sa{documento.pk}{url[14]}", is_superuser=True), True),
            ):
                for params in ({}, {"ids": documento.pk}, {"q": documento.folio}):
                    with self.subTest(url=url, user=user.username, params=params):
                        self.assertEqual(self._ids(url, user, **params), [documento.pk] if visible else [])

    def test_consultas_fijas(self):
        normal = _usuario_wms(self.empresa, self.sucursal, "ec987-consultas", "C-WMS-PACKING", "C-WMS-ENVIO")

        def medir():
            for url in (self.SEL_PICKINGS, self.SEL_PACKINGS):
                for params in ({}, {"q": "e"}, {"limit": 20}):
                    with self.subTest(url=url, params=params):
                        # El conteo y la página; el usuario normal suma la de sus permisos.
                        self.assertEqual(self._consultas(url, **params), 2)
                        self.assertEqual(self._consultas(url, normal, **params), 3)

        medir()
        for n in range(5):
            picking, (a,) = self._crear_picking(f"EXTRA-{n}", 2)
            self._crear_packing(f"EMB-EXTRA-{n}", picking, (a, 1))
        medir()


class AltaPickingPermisoEC987Tests(_OnboardingsEC987Fixture):
    """El alta de picking mueve inventario: su ``onboarding/`` (GET, HEAD y POST) y el
    POST del listado piden ``C-WMS-PICKING``. El código no amplía el alcance."""

    def setUp(self):
        super().setUp()
        self.url = f"{self.PICKINGS}onboarding/"
        self.altas = (self.PICKINGS, self.url)
        self.por_surtir = self._pedido_por_surtir("P-PERM")

    def _usuario(self, nombre, *claves, **extra):
        return _usuario_wms(self.empresa, self.sucursal, f"pick-{nombre}", *claves, **extra)

    def _body(self):
        from ventas.models import PedidoDetalleTalla

        talla = PedidoDetalleTalla.objects.get(pedido_detalle__pedido=self.por_surtir)
        return {
            "pedido": self.por_surtir.pk, "almacen": self.origen.pk, "almacen_destino": self.destino.pk,
            "operador": self.usuario.pk,
            "picking_detalle": [{"pedido_detalle_talla": talla.pk, "cantidad_asignada": "1"}],
        }

    @staticmethod
    def _escrito():
        """Lo que escribe el alta, inventario incluido."""
        from inventarios.models import Existencia, MovimientoInventario
        from wms.models import Picking, PickingDetalle, Transferencia

        modelos = (Picking, PickingDetalle, Transferencia, MovimientoInventario)
        return [m.objects.count() for m in modelos], sorted(Existencia.objects.values_list("pk", "cantidad"))

    def _assert_403(self, resp):
        self.assertEqual(resp.status_code, 403, resp.content)
        self.assertEqual(resp.json(), {"detail": "No tienes permiso para esta acción (C-WMS-PICKING)."})

    def test_con_el_codigo_lee_y_da_de_alta(self):
        api = _api_de(self._usuario("con", "C-WMS-PICKING"))
        self.assertEqual(api.get(self.url).status_code, 200)
        self.assertEqual(api.head(self.url).status_code, 200)
        for url in self.altas:
            with self.subTest(url=url):
                resp = api.post(url, self._body(), format="json")
                self.assertEqual(resp.status_code, 201, resp.content)

    def test_admin_y_superusuario_no_necesitan_el_codigo(self):
        for extra in ({"is_admin_empresa": True}, {"is_superuser": True}):
            api = _api_de(self._usuario(next(iter(extra)), **extra))
            with self.subTest(**extra):
                self.assertEqual(api.get(self.url).status_code, 200)
                for url in self.altas:
                    resp = api.post(url, self._body(), format="json")
                    self.assertEqual(resp.status_code, 201, resp.content)

    def test_sin_el_codigo_es_403_y_no_escribe_nada(self):
        """Con un body válido o vacío: el permiso se revisa antes de leerlo."""
        otros = ("R-WMS", "R-WMS-PICKING", "C-WMS-PACKING", "C-WMS-ENVIO", "WMS-CANCELAR")
        antes = self._escrito()
        for api in (_api_de(self._usuario("sin")), _api_de(self._usuario("otros", *otros))):
            self._assert_403(api.get(self.url))
            self._assert_403(api.get(self.url, {"pedido": "abc"}))
            self.assertEqual(api.head(self.url).status_code, 403)
            for url in self.altas:
                for body in (self._body(), {}):
                    with self.subTest(url=url, body=bool(body)):
                        self._assert_403(api.post(url, body, format="json"))
        self.assertEqual(self._escrito(), antes)

    def test_deny_gana_y_el_codigo_de_otra_empresa_no_cuenta(self):
        from seguridad.models import Permiso, UsuarioPermiso

        # ``_conceder_codigos`` da un GRANT; el DENY del mismo permiso va en otra fila.
        negado = self._usuario("deny", "C-WMS-PICKING")
        UsuarioPermiso.objects.create(
            usuario=negado, permiso=Permiso.objects.get(clave="C-WMS-PICKING"),
            tipo=UsuarioPermiso.TIPO_DENY, empresa=self.empresa,
        )
        ajeno = self._usuario("ajeno", "C-WMS-PICKING")
        ajeno.overrides_permisos.update(empresa=Empresa.objects.create(codigo="ec987-p", razon_social="Otra SA"))
        for user in (negado, ajeno):
            api = _api_de(user)
            with self.subTest(user=user.username):
                self._assert_403(api.get(self.url))
                for url in self.altas:
                    self._assert_403(api.post(url, self._body(), format="json"))

    def test_el_codigo_no_abre_otra_empresa_ni_otra_sucursal(self):
        otra = Empresa.objects.create(codigo="ec987-q", razon_social="Otra SA")
        matriz_b = Sucursal.objects.create(empresa=otra, codigo="MTB", nombre="Matriz B")
        norte = Sucursal.objects.create(empresa=self.empresa, codigo="NTE", nombre="Norte")
        antes = self._escrito()
        for user in (
            _usuario_wms(otra, matriz_b, "pick-b", "C-WMS-PICKING"),
            _usuario_wms(self.empresa, norte, "pick-n", "C-WMS-PICKING"),
        ):
            api = _api_de(user)
            with self.subTest(user=user.username):
                self.assertEqual(api.get(self.url).json()["pedidos"], [])
                self.assertEqual(api.get(self.url, {"pedido": self.por_surtir.pk}).status_code, 400)
                for url in self.altas:
                    self.assertEqual(api.post(url, self._body(), format="json").status_code, 400)
        self.assertEqual(self._escrito(), antes)

    def test_las_demas_lecturas_siguen_sin_codigo(self):
        api = _api_de(self._usuario("lecturas"))
        for url in (self.PICKINGS, f"{self.PICKINGS}{self.picking.pk}/", f"{self.PICKINGS}kpis/"):
            with self.subTest(url=url):
                self.assertEqual(api.get(url).status_code, 200)


class PackingVolumenM3Tests(_SurtidoPorEmpacarTestCase):
    """#1499: ``volumen_total`` del packing siempre en m³ (6 decimales); las cajas, en cm³."""

    def _caja(self, numero, linea, cantidad, medidas=None):
        largo, ancho, alto = medidas or (None, None, None)
        return {
            "numero": numero, "peso": "1.000", "largo": largo, "ancho": ancho, "alto": alto,
            "contenido": [{"picking_detalle": linea.pk, "cantidad": str(cantidad)}],
        }

    def test_con_cajas_el_volumen_total_va_en_m3(self):
        from wms.models import PackingCaja

        resp = self.api.post("/api/v1/wms/packings/", {
            "picking": self.picking.pk, "volumen_total": "99",
            "cajas": [
                self._caja(1, self.linea_m, 4, ("40", "30", "30")),
                self._caja(2, self.linea_g, 1, ("10", "10", "4")),
                self._caja(3, self.linea_g, 1),  # sin medidas: no suma
            ],
        }, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(resp.json()["volumen_total"], "0.036400")
        volumenes = dict(PackingCaja.objects.filter(packing_id=resp.json()["id"]).values_list("numero", "volumen"))
        self.assertEqual(volumenes, {1: Decimal("36000.000"), 2: Decimal("400.000"), 3: None})

    def test_captura_libre_se_guarda_en_m3_tal_cual(self):
        resp = self.api.post("/api/v1/wms/packings/", {
            "picking": self.picking.pk, "volumen_total": "0.0004",
            "packing_detalle": [{"picking_detalle": self.linea_m.pk, "cantidad_empacada": "1"}],
        }, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(resp.json()["volumen_total"], "0.000400")

    def test_migracion_pasa_a_m3_los_packings_con_cajas(self):
        import importlib

        from django.apps import apps as global_apps
        from wms.models import Packing, PackingCaja

        migracion = importlib.import_module("wms.migrations.0038_packing_volumen_m3")
        con_cajas = self.api.post("/api/v1/wms/packings/", {
            "picking": self.picking.pk,
            "cajas": [self._caja(1, self.linea_m, 4, ("40", "30", "30")), self._caja(2, self.linea_g, 2)],
        }, format="json").json()["id"]
        Packing.objects.filter(pk=con_cajas).update(volumen_total=Decimal("36000"))  # como lo dejaba el código anterior
        libre = Packing.objects.create(
            folio="PA-LIBRE", empresa=self.empresa, sucursal=self.sucursal, pedido=self.pedido, picking=self.picking,
            operador=self.usuario, usuario=self.usuario, volumen_total=Decimal("0.850"),
        )
        self.assertTrue(PackingCaja.objects.filter(packing_id=con_cajas).exists())

        migracion.volumen_de_cajas_a_m3(global_apps, None)

        self.assertEqual(Packing.objects.get(pk=con_cajas).volumen_total, Decimal("0.036"))
        self.assertEqual(Packing.objects.get(pk=libre.pk).volumen_total, Decimal("0.850"))


class TallasEnOrdenCanonicoWms1828Tests(_SurtidoPorEmpacarTestCase):
    """#1828: el onboarding de picking, el detalle de surtido y el packing (detalle,
    ``cajas[].contenido`` y PDF) dan las tallas de chica a grande dentro de cada línea
    (y caja), como el resto del ERP (EC-1080). Solo cambia el orden de la salida.

    La línea del pedido tiene M y G y una CH dada de alta después: por ``id`` salía M, G, CH.
    """

    @classmethod
    def setUpTestData(cls):
        from catalogo.models import Talla
        from ventas.models import PedidoDetalleTalla

        super().setUpTestData()
        cls.linea = cls.talla_m.pedido_detalle_id
        PedidoDetalleTalla.objects.create(pedido_detalle_id=cls.linea, talla=Talla.objects.create(nombre="CH"), cantidad=1)
        cls.esperado = [(cls.linea, "CH"), (cls.linea, "M"), (cls.linea, "G"), (cls.detalle_muestra.pk, "CH")]

    def _get(self, url, params=None):
        resp = self.api.get(url, params)
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        return resp

    def test_onboarding_de_picking(self):
        filas = self._get("/api/v1/wms/pickings/onboarding/", {"pedido": self.pedido.pk}).json()["picking_detalle"]
        self.assertEqual([(f["pedido_detalle"], f["talla_nombre"]) for f in filas], self.esperado)

    def test_detalle_de_surtido(self):
        filas = self._get(f"{SURTIDO_URL}{self.pedido.pk}/").json()["renglones"]
        self.assertEqual([(f["pedido_detalle_id"], f["talla"]) for f in filas], self.esperado)

    def test_packing_por_cajas(self):
        """Cada caja captura G antes que M; el alta y el detalle responden M, G por caja."""
        alta = self.api.post("/api/v1/wms/packings/", {"picking": self.picking.pk, "cajas": [
            {"numero": n, "peso": "1.000", "contenido": [
                {"picking_detalle": self.linea_g.pk, "cantidad": "1"},
                {"picking_detalle": self.linea_m.pk, "cantidad": "2"},
            ]} for n in (1, 2)
        ]}, format="json")
        self.assertEqual(alta.status_code, 201, alta.content)
        detalle = self._get(f"/api/v1/wms/packings/{alta.json()['id']}/").json()
        for packing in (alta.json(), detalle):
            self.assertEqual(
                [(d["caja_numero"], d["talla_nombre"]) for d in packing["packing_detalle"]],
                [(1, "M"), (1, "G"), (2, "M"), (2, "G")],
            )
            self.assertEqual([[f["talla_nombre"] for f in c["contenido"]] for c in packing["cajas"]], [["M", "G"]] * 2)

    def test_pdf_sin_caja(self):
        from pypdf import PdfReader

        packing = self._empacar_ok((self.linea_g, 2), (self.linea_m, 4))
        pdf = self._get(f"/api/v1/wms/packings/{packing['id']}/pdf/").content
        # pypdf saca una celda por línea: SKU, producto, color, talla, cantidad.
        celdas = "\n".join(pagina.extract_text() for pagina in PdfReader(io.BytesIO(pdf)).pages).splitlines()
        self.assertIn("Sin caja", celdas)
        self.assertEqual([celdas[i + 2] for i, celda in enumerate(celdas) if celda == "Playera"], ["M", "G"])

    def test_ordenar_no_suma_consultas(self):
        """Una talla o renglones más, las mismas consultas: el orden lee las tallas ya cargadas."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from catalogo.models import Talla
        from ventas.models import PedidoDetalleTalla

        def consultas(url, params=None):
            with CaptureQueriesContext(connection) as ctx:
                self._get(url, params)
            return len(ctx.captured_queries)

        lecturas = [("/api/v1/wms/pickings/onboarding/", {"pedido": self.pedido.pk}), (f"{SURTIDO_URL}{self.pedido.pk}/",)]
        antes = [consultas(*lectura) for lectura in lecturas]
        PedidoDetalleTalla.objects.create(pedido_detalle_id=self.linea, talla=Talla.objects.create(nombre="XCH"), cantidad=1)
        self.assertEqual([consultas(*lectura) for lectura in lecturas], antes)

        uno = self._empacar_ok((self.linea_m, 1))["id"]
        tres = self._empacar_ok((self.linea_g, 2), (self.linea_m, 3))["id"]
        for sufijo in ("", "pdf/"):
            with self.subTest(sufijo=sufijo):
                self.assertEqual(
                    consultas(f"/api/v1/wms/packings/{tres}/{sufijo}"), consultas(f"/api/v1/wms/packings/{uno}/{sufijo}"),
                )


class LecturasRFIDOrdenDeConfirmacionTests(TransactionTestCase):
    """#1468 (1): las lecturas de una empresa toman ``id`` y se confirman en el mismo orden
    (candado consultivo por empresa en ``scans/receive/``). Antes, un lote con ``id``
    menores podía confirmarse después que otro y el feed por cursor (``id > N``), que ya
    había avanzado, se lo saltaba."""

    RECEIVE_URL = "/api/v1/wms/etiquetas-rfid/scans/receive/"
    # Como las clases de concurrencia de compras: TransactionTestCase vacía las tablas al
    # terminar. Con ``serialized_rollback`` el flush no vuelve a crear los content types
    # (con otros ids, que chocaban con la recarga de la siguiente clase serializada) y
    # ``_fixture_teardown`` repone el contenido inicial para ``--keepdb`` y las demás.
    serialized_rollback = True

    def _fixture_teardown(self):
        super()._fixture_teardown()
        for alias in self._databases_names(include_mirrors=False):
            contenido = getattr(connections[alias], "_test_serialized_contents", None)
            if contenido:
                connections[alias].creation.deserialize_db_from_string(contenido)

    def setUp(self):
        self.empresa = Empresa.objects.create(codigo="rfid-1468", razon_social="Empresa 1468")
        sucursal = Sucursal.objects.create(empresa=self.empresa, codigo="S1468", nombre="S1468")
        self.lector = LectorRFID.objects.create(empresa=self.empresa, sucursal=sucursal, nombre="FX 1468")
        otra = Empresa.objects.create(codigo="rfid-1468-b", razon_social="Otra 1468")
        self.lector_otra = LectorRFID.objects.create(
            empresa=otra, sucursal=Sucursal.objects.create(empresa=otra, codigo="O1468", nombre="O1468"),
            nombre="FX otra 1468",
        )

    def _carrera(self, lector_del_segundo):
        """Un primer lote de la empresa toma el candado, inserta y no confirma; el segundo
        llega por ``scans/receive/``. Regresa (¿el segundo esperó?, id del primero, id del
        segundo)."""
        import threading

        from django.db import connection
        from django.test import Client
        from wms.services.rfid_scan_service import candado_lecturas_de_empresa

        tomado, soltar, resultado = threading.Event(), threading.Event(), {}

        def primer_lote():
            try:
                with transaction.atomic():
                    candado_lecturas_de_empresa(self.empresa.pk)
                    resultado["a"] = RfidScan.objects.create(
                        empresa=self.empresa, lector=self.lector, epc="A" * 24).pk
                    tomado.set()
                    soltar.wait(10)
            finally:
                connection.close()

        def segundo_lote():
            try:
                resultado["status"] = Client().post(
                    self.RECEIVE_URL, data=json.dumps([{"epcId": "B" * 24}]), content_type="application/json",
                    HTTP_X_RFID_TOKEN=lector_del_segundo.token,
                ).status_code
            finally:
                connection.close()

        a = threading.Thread(target=primer_lote)
        a.start()
        self.assertTrue(tomado.wait(10))
        b = threading.Thread(target=segundo_lote)
        b.start()
        b.join(1)
        espero = b.is_alive()
        visible_antes = RfidScan.objects.filter(epc="B" * 24).exists()
        soltar.set()
        a.join(10)
        b.join(10)
        self.assertEqual(resultado["status"], 200)
        return espero, visible_antes, resultado["a"], RfidScan.objects.get(epc="B" * 24).pk

    def test_el_segundo_lote_espera_y_queda_despues_del_primero(self):
        espero, visible_antes, id_a, id_b = self._carrera(self.lector)
        self.assertTrue(espero)
        self.assertFalse(visible_antes)
        self.assertGreater(id_b, id_a)

    def test_otra_empresa_no_espera(self):
        espero, visible_antes, _, _ = self._carrera(self.lector_otra)
        self.assertFalse(espero)
        self.assertTrue(visible_antes)


class FolioUnicoPorEmpresaTests(_SurtidoPorEmpacarTestCase):
    """#1245: folio de picking y de TR único por empresa. Otra sucursal con la misma serie
    ya no repite ``...-000001``: el generador salta los folios ocupados de la empresa."""

    def _otra_sucursal_con_series(self):
        from nucleo.models import SerieFolio

        otra = Sucursal.objects.create(empresa=self.empresa, codigo="NTE", nombre="Norte")
        for tipo, prefijo in (("Picking", "PK"), ("Transferencia", "TR"), ("Packing", "PA")):
            SerieFolio.objects.create(
                empresa=self.empresa, sucursal=otra, tipo_documento=tipo, serie="A", prefijo=prefijo,
            )
        return otra

    def test_otra_sucursal_con_la_misma_serie_no_repite_el_folio(self):
        from wms.models import Packing, Picking, Transferencia
        from wms.utils.folios import generate_folio

        self.assertEqual(self.picking.folio, "PK-A-000001")
        self.assertEqual(self.picking.transferencia.folio, "TR-A-000001")
        otra = self._otra_sucursal_con_series()
        with transaction.atomic():
            self.assertEqual(generate_folio(self.empresa, otra, "Picking", unico_en=Picking), "PK-A-000002")
            self.assertEqual(
                generate_folio(self.empresa, otra, "Transferencia", unico_en=Transferencia), "TR-A-000002")
            # #1957: packing también, y la base rechaza el repetido.
            packing = {"empresa": self.empresa, "sucursal": otra, "pedido": self.pedido, "picking": self.picking,
                       "operador": self.usuario, "usuario": self.usuario}
            Packing.objects.create(folio="PA-A-000001", **packing)
            self.assertEqual(generate_folio(self.empresa, otra, "Packing", unico_en=Packing), "PA-A-000002")
            with self.assertRaises(IntegrityError), transaction.atomic():
                Packing.objects.create(folio="PA-A-000001", **packing)
        # Sin ``unico_en``, el siguiente de la serie.
        self.assertEqual(generate_folio(self.empresa, otra, "Packing"), "PA-A-000003")

    def test_otra_empresa_puede_repetir_el_folio(self):
        from nucleo.models import SerieFolio
        from wms.models import Picking
        from wms.utils.folios import generate_folio

        ajena = _documentos_wms("245")
        SerieFolio.objects.create(
            empresa=ajena["empresa"], sucursal=ajena["sucursal"], tipo_documento="Picking", serie="A", prefijo="PK")
        with transaction.atomic():
            folio = generate_folio(ajena["empresa"], ajena["sucursal"], "Picking", unico_en=Picking)
        # El ``PK-A-000001`` de esta empresa no le estorba a la otra.
        self.assertEqual(folio, self.picking.folio)
        Picking.objects.filter(pk=ajena["picking"].pk).update(folio=folio)

    def test_la_base_rechaza_un_folio_repetido_en_la_empresa(self):
        from wms.models import Picking, Transferencia

        otro = Picking.objects.create(
            folio="PK-OTRO", empresa=self.empresa, sucursal=self.sucursal, pedido=self.pedido,
            operador=self.usuario, almacen=self.origen, usuario=self.usuario,
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            Picking.objects.filter(pk=otro.pk).update(folio=self.picking.folio)
        tr = self.picking.transferencia
        with self.assertRaises(IntegrityError), transaction.atomic():
            Transferencia.objects.create(
                empresa=self.empresa, sucursal=self.sucursal, folio=tr.folio, usuario=self.usuario,
                almacen_origen=self.origen, almacen_destino=self.destino,
            )

    def test_migracion_deja_los_folios_listos_para_la_restriccion(self):
        import importlib

        from django.apps import apps as global_apps
        from django.db import connection
        from wms.models import Picking

        migracion = importlib.import_module("wms.migrations.0040_folio_unico_por_empresa")
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
            cursor.execute("ALTER TABLE picking DROP CONSTRAINT uq_picking_empresa_folio")
        repetido = Picking.objects.create(
            folio=self.picking.folio, empresa=self.empresa, sucursal=self.sucursal, pedido=self.pedido,
            operador=self.usuario, almacen=self.origen, usuario=self.usuario,
        )
        migracion.folios_unicos_por_empresa(global_apps, None)
        self.assertEqual(Picking.objects.get(pk=self.picking.pk).folio, "PK-A-000001")
        self.assertEqual(Picking.objects.get(pk=repetido.pk).folio, f"PK-A-000001-{repetido.pk}")
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
            cursor.execute("ALTER TABLE picking ADD CONSTRAINT uq_picking_empresa_folio UNIQUE (empresa_id, folio)")


class OnboardingPickingPorServicioTests(TestCase):
    """``?programacion_destino=`` del onboarding filtra las tallas por servicio y el
    alta con ese destino rechaza una talla que no lo lleva."""

    URL = "/api/v1/wms/pickings/onboarding/"

    @classmethod
    def setUpTestData(cls):
        from catalogo.models import Talla
        from ventas.models import PedidoDetalleTalla

        PickingGeneraTransferenciaTests.setUpTestData.__func__(cls)
        detalle = cls.talla_row.pedido_detalle
        cls.bordado = PedidoDetalleTalla.objects.create(
            pedido_detalle=detalle, talla=Talla.objects.create(nombre="L"), cantidad=4, lleva_bordado=True
        )
        cls.bordado_reflejante = PedidoDetalleTalla.objects.create(
            pedido_detalle=detalle, talla=Talla.objects.create(nombre="XL"), cantidad=4,
            lleva_bordado=True, lleva_reflejante=True,
        )

    def setUp(self):
        self.api = APIClient()
        self.api.force_authenticate(self.usuario)

    def _tallas(self, destino=None):
        url = f"{self.URL}?pedido={self.pedido.pk}&almacen_origen={self.origen.pk}"
        if destino is not None:
            url += f"&programacion_destino={destino}"
        resp = self.api.get(url)
        self.assertEqual(resp.status_code, 200, resp.content)
        return {r["pedido_detalle_talla"]: r["servicios"] for r in resp.json()["picking_detalle"]}

    def test_filtra_por_servicio_y_expone_servicios(self):
        todas = {
            self.talla_row.pk: [],
            self.bordado.pk: ["BORDADO"],
            self.bordado_reflejante.pk: ["BORDADO", "REFLEJANTE"],
        }
        self.assertEqual(self._tallas(), todas)
        self.assertEqual(self._tallas("EMBARQUE"), todas)
        self.assertEqual(self._tallas("APARTADO"), todas)
        self.assertEqual(set(self._tallas("BORDADO")), {self.bordado.pk, self.bordado_reflejante.pk})
        self.assertEqual(set(self._tallas("REFLEJANTE")), {self.bordado_reflejante.pk})
        self.assertEqual(self._tallas("CORTE_MANGA"), {})

    def test_destino_inexistente_es_400(self):
        resp = self.api.get(f"{self.URL}?pedido={self.pedido.pk}&programacion_destino=OTRO")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("programacion_destino", resp.json())

    def test_filtrar_no_suma_consultas(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        base = f"{self.URL}?pedido={self.pedido.pk}&almacen_origen={self.origen.pk}&vista=detalle"
        with CaptureQueriesContext(connection) as sin_filtro:
            self.api.get(base)
        with CaptureQueriesContext(connection) as con_filtro:
            self.api.get(f"{base}&programacion_destino=BORDADO")
        self.assertEqual(len(con_filtro), len(sin_filtro))

    def _alta(self, talla, destino):
        cuerpo = {
            "pedido": self.pedido.pk, "operador": self.usuario.pk, "almacen": self.origen.pk,
            "almacen_destino": self.destino.pk, "programacion_destino": destino,
            "picking_detalle": [{"pedido_detalle_talla": talla.pk, "cantidad_asignada": "1"}],
        }
        return self.api.post("/api/v1/wms/pickings/", cuerpo, format="json")

    def test_alta_rechaza_talla_sin_el_servicio(self):
        for talla, destino in (
            (self.talla_row, "BORDADO"),
            (self.bordado, "REFLEJANTE"),
            (self.bordado_reflejante, "CORTE_MANGA"),
        ):
            resp = self._alta(talla, destino)
            self.assertEqual(resp.status_code, 400, resp.content)
            self.assertIn("picking_detalle", resp.json())
        from wms.models import Picking

        self.assertFalse(Picking.objects.filter(pedido=self.pedido).exists())

    def test_alta_acepta_talla_con_el_servicio_o_destino_sin_filtro(self):
        from ventas.models import Pedido

        # Hotfix go-live (2C): el alta topa con lo programado por destino; se programan los cuatro.
        Pedido.objects.filter(pk=self.pedido.pk).update(programacion_conf={"programaciones": [
            {"destino": destino, "cantidad": 1} for destino in ("BORDADO", "REFLEJANTE", "EMBARQUE", "APARTADO")
        ]})
        for talla, destino in (
            (self.bordado, "BORDADO"),
            (self.bordado_reflejante, "REFLEJANTE"),
            (self.talla_row, "EMBARQUE"),
            (self.talla_row, "APARTADO"),
        ):
            resp = self._alta(talla, destino)
            self.assertEqual(resp.status_code, 201, resp.content)


class DespachoPaqueteriaOtraYGuiasPorCajaTests(_SurtidoPorEmpacarTestCase):
    """``paqueteria_otra`` (nombre real con OTRA) y ``guias`` (una por caja del embarque)."""

    URL = "/api/v1/wms/despachos/"

    def setUp(self):
        super().setUp()
        resp = self.api.post("/api/v1/wms/packings/", {"picking": self.picking.pk, "cajas": [
            {"numero": 1, "peso": "1", "contenido": [{"picking_detalle": self.linea_m.pk, "cantidad": "4"}]},
            {"numero": 2, "peso": "1", "contenido": [{"picking_detalle": self.linea_g.pk, "cantidad": "2"}]},
        ]}, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        self.packing = resp.json()
        from wms.models import PackingCaja
        self.caja1, self.caja2 = PackingCaja.objects.filter(packing_id=self.packing["id"]).order_by("numero")

    def _body(self, **extra):
        return {"packing": self.packing["id"], "tipo_envio": "PAQUETERIA", "paqueteria": "ESTAFETA",
                "despacho_detalle": [{"packing_detalle": d["id"]} for d in self.packing["packing_detalle"]],
                **extra}

    def _alta(self, **extra):
        return self.api.post(self.URL, self._body(**extra), format="json")

    def test_otra_guarda_el_nombre_y_es_obligatorio(self):
        resp = self._alta(paqueteria="OTRA", guia="G-1")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("paqueteria_otra", resp.json())
        resp = self._alta(paqueteria="OTRA", paqueteria_otra="  Tres Guerras ", guia="G-1")
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(resp.json()["paqueteria_display"], "Tres Guerras")
        self.assertEqual(resp.json()["paqueteria_otra"], "Tres Guerras")
        fila = self.api.get(self.URL + "?vista=lista").json()[0]
        self.assertEqual(fila["paqueteria_display"], "Tres Guerras")

    def test_otra_se_ignora_con_otra_paqueteria(self):
        resp = self._alta(paqueteria_otra="Tres Guerras", guia="G-1")
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual((resp.json()["paqueteria_display"], resp.json()["paqueteria_otra"]), ("Estafeta", ""))

    def test_guia_por_caja(self):
        resp = self._alta(guias=[{"caja": self.caja2.pk, "guia": "G-B"}, {"caja": self.caja1.pk, "guia": "G-A"}])
        self.assertEqual(resp.status_code, 201, resp.content)
        esperado = [{"caja": self.caja1.pk, "caja_numero": 1, "guia": "G-A"},
                    {"caja": self.caja2.pk, "caja_numero": 2, "guia": "G-B"}]
        self.assertEqual(resp.json()["guias"], esperado)
        self.assertEqual(self.api.get(self.URL + "?vista=lista").json()[0]["guias"], esperado)
        self.assertEqual(self.api.get(f"{self.URL}{resp.json()['id']}/").json()["guias"], esperado)

    def test_guias_incompletas_repetidas_o_ajenas_rechazan(self):
        casos = {
            "falta una caja": [{"caja": self.caja1.pk, "guia": "G-A"}],
            "caja repetida": [{"caja": self.caja1.pk, "guia": "G-A"}, {"caja": self.caja1.pk, "guia": "G-B"}],
            "guía repetida": [{"caja": self.caja1.pk, "guia": "G-A"}, {"caja": self.caja2.pk, "guia": "G-A"}],
            "guía vacía": [{"caja": self.caja1.pk, "guia": "G-A"}, {"caja": self.caja2.pk, "guia": " "}],
            "caja ajena": [{"caja": self.caja1.pk, "guia": "G-A"}, {"caja": self.caja2.pk + 999, "guia": "G-B"}],
        }
        from wms.models import Despacho
        for nombre, guias in casos.items():
            with self.subTest(nombre):
                resp = self._alta(guias=guias)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn("guias", resp.json())
        self.assertFalse(Despacho.objects.exists())

    def test_sin_guias_sigue_con_guia_unica(self):
        resp = self._alta(guia="G-UNA")
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual((resp.json()["guia"], resp.json()["guias"]), ("G-UNA", []))


class PackingEstadoPorEnvioTests(DespachoPaqueteriaOtraYGuiasPorCajaTests):
    """El estado del embarque lo mueve el envío: PENDIENTE → ENVIADO_PARCIAL → ENVIADO,
    y al cancelar regresa según lo que siga enviado. El listado trae ``despachos``."""

    def _estado(self):
        from wms.models import Packing
        return Packing.objects.get(pk=self.packing["id"]).estado

    def _enviar(self, detalle, guia):
        resp = self.api.post(self.URL, {
            "packing": self.packing["id"], "tipo_envio": "PAQUETERIA", "paqueteria": "ESTAFETA", "guia": guia,
            "despacho_detalle": [{"packing_detalle": detalle["id"]}]}, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        return resp.json()["id"]

    def _cancelar(self, pk):
        resp = self.api.post(f"{self.URL}{pk}/cancelar/", {"motivo": "Prueba de cancelación"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)

    def test_estado_sigue_al_envio(self):
        self.assertEqual(self._estado(), "PENDIENTE")
        uno, dos = self.packing["packing_detalle"]
        primero = self._enviar(uno, "G-1")
        self.assertEqual(self._estado(), "ENVIADO_PARCIAL")
        segundo = self._enviar(dos, "G-2")
        self.assertEqual(self._estado(), "ENVIADO")
        fila = self.api.get("/api/v1/wms/packings/?vista=lista").json()[0]
        self.assertEqual(fila["estado"], "ENVIADO")
        self.assertEqual(fila["despachos"], [{"id": primero, "guia": "G-1", "guias": []},
                                             {"id": segundo, "guia": "G-2", "guias": []}])
        self._cancelar(segundo)
        self.assertEqual(self._estado(), "ENVIADO_PARCIAL")
        self._cancelar(primero)
        self.assertEqual(self._estado(), "PENDIENTE")
        self.assertEqual(self.api.get("/api/v1/wms/packings/?vista=lista").json()[0]["despachos"], [])

    def test_despachos_con_guias_por_caja(self):
        resp = self._alta(guias=[{"caja": self.caja1.pk, "guia": "G-A"}, {"caja": self.caja2.pk, "guia": "G-B"}])
        self.assertEqual(resp.status_code, 201, resp.content)
        fila = self.api.get("/api/v1/wms/packings/?vista=lista").json()[0]
        self.assertEqual(fila["despachos"][0]["guias"], [
            {"caja": self.caja1.pk, "caja_numero": 1, "guia": "G-A"},
            {"caja": self.caja2.pk, "caja_numero": 2, "guia": "G-B"}])


class EtiquetasRfidIdNoNumericoTests(TestCase):
    """#1662: ``etiquetas-rfid/onboarding|preview/?variante=undefined`` respondía 500."""

    @classmethod
    def setUpTestData(cls):
        from nucleo.models import Empresa
        from usuarios.models import Usuario

        empresa = Empresa.objects.create(codigo="r1662", razon_social="R1662 SA")
        cls.usuario = Usuario.objects.create(
            username="r1662@acme.test", email="r1662@acme.test", empresa=empresa, is_admin_empresa=True,
        )

    def test_ids_no_numericos_dan_400_con_la_llave(self):
        api = _api_de(self.usuario)
        for accion in ("onboarding", "preview"):
            for llave in ("variante", "variante_id", "producto", "producto_id"):
                with self.subTest(accion=accion, llave=llave):
                    resp = api.get(f"/api/v1/wms/etiquetas-rfid/{accion}/?{llave}=undefined")
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertEqual(resp.json(), {llave: ["Debe ser un id numérico mayor a 0."]})


class TransferenciasListadoServidorTests(TestCase):
    """EC-1038: ``transferencias/`` en modo servidor (paginación opcional, filtros,
    búsqueda, orden, ``filtros/``) y códigos de lectura del listado y del detalle."""

    URL = "/api/v1/wms/transferencias/"

    @classmethod
    def setUpTestData(cls):
        from datetime import datetime, timezone as dt_timezone

        from inventarios.models import Almacen
        from seguridad.models import Permiso, UsuarioPermiso
        from wms.models import Transferencia

        cls.Permiso, cls.UsuarioPermiso = Permiso, UsuarioPermiso
        cls.empresa = Empresa.objects.create(codigo="tr-1038", razon_social="TR SA")
        cls.s1 = Sucursal.objects.create(empresa=cls.empresa, codigo="TR1", nombre="Uno")
        cls.s2 = Sucursal.objects.create(empresa=cls.empresa, codigo="TR2", nombre="Dos")
        cls.alfa = Almacen.objects.create(empresa=cls.empresa, sucursal=cls.s1, codigo="TA", nombre="Alfa")
        cls.beta = Almacen.objects.create(empresa=cls.empresa, sucursal=cls.s1, codigo="TB", nombre="Beta")
        cls.gama = Almacen.objects.create(empresa=cls.empresa, sucursal=cls.s1, codigo="TG", nombre="Gama")
        cls.admin = Usuario.objects.create(
            username="tr-admin", email="tr-admin@x.test", first_name="Ana", last_name="Admin",
            empresa=cls.empresa, sucursal_default=cls.s1, is_admin_empresa=True,
        )
        cls.bruno = Usuario.objects.create(
            username="tr-bruno", email="tr-bruno@x.test", first_name="Bruno", last_name="Bodega",
            empresa=cls.empresa, sucursal_default=cls.s1,
        )
        cls.lector = Usuario.objects.create(
            username="tr-lector", email="tr-lector@x.test", empresa=cls.empresa, sucursal_default=cls.s1,
        )

        def tr(folio, origen, destino, usuario, cuando, status="COMPLETADA", sucursal=None, observaciones=None):
            t = Transferencia.objects.create(
                empresa=cls.empresa, sucursal=sucursal or cls.s1, almacen_origen=origen, almacen_destino=destino,
                folio=folio, usuario=usuario, status=status, observaciones=observaciones,
            )
            Transferencia.objects.filter(pk=t.pk).update(fecha_creacion=cuando)
            return t

        utc = dt_timezone.utc
        # 2026-12-07 05:59 UTC = 23:59 del 6 en México; 06:01 UTC = 00:01 del 7.
        cls.t1 = tr("TR-001", cls.alfa, cls.beta, cls.admin, datetime(2026, 12, 7, 6, 1, tzinfo=utc), observaciones="urgente")
        cls.t2 = tr("TR-002", cls.beta, cls.gama, cls.bruno, datetime(2026, 12, 7, 5, 59, tzinfo=utc), status="CANCELADA")
        cls.t3 = tr("TR-003", cls.gama, cls.alfa, cls.admin, datetime(2026, 12, 7, 5, 59, tzinfo=utc))
        cls.t4 = tr("TR-004", cls.alfa, cls.gama, cls.admin, datetime(2026, 12, 1, 12, 0, tzinfo=utc), sucursal=cls.s2)
        otra = Empresa.objects.create(codigo="tr-otra", razon_social="Otra SA")
        otra_suc = Sucursal.objects.create(empresa=otra, codigo="TRO", nombre="Otra")
        ajeno = Almacen.objects.create(empresa=otra, sucursal=otra_suc, codigo="TX", nombre="Ajeno")
        cls.ajena = Transferencia.objects.create(
            empresa=otra, sucursal=otra_suc, almacen_origen=ajeno, almacen_destino=ajeno, folio="TR-001",
            usuario=cls.admin,
        )

    def _get(self, url="", user=None, **params):
        api = APIClient()
        api.force_authenticate(user or self.admin)
        return api.get(f"{self.URL}{url}", params)

    def _ids(self, user=None, **params):
        resp = self._get(user=user, **params)
        self.assertEqual(resp.status_code, 200, resp.content)
        datos = resp.json()
        return [f["id"] for f in (datos["results"] if isinstance(datos, dict) else datos)]

    def _otorgar(self, usuario, clave):
        permiso, _ = self.Permiso.objects.get_or_create(clave=clave, defaults={"nombre": clave})
        self.UsuarioPermiso.objects.create(
            usuario=usuario, permiso=permiso, tipo=self.UsuarioPermiso.TIPO_GRANT, empresa=self.empresa,
        )

    def test_arreglo_sin_limit_y_sobre_con_limit(self):
        # Admin: todas las sucursales de su empresa; más reciente primero, desempate -id.
        todas = [self.t1.pk, self.t3.pk, self.t2.pk, self.t4.pk]
        resp = self._get()
        self.assertIsInstance(resp.json(), list)
        self.assertEqual([f["id"] for f in resp.json()], todas)
        datos = self._get(limit=2, offset=1, vista="lista").json()
        self.assertEqual((datos["count"], [f["id"] for f in datos["results"]]), (4, todas[1:3]))
        self.assertEqual(set(datos["results"][0]), set(resp.json()[0]))

    def test_filtros(self):
        casos = {
            "status": ({"status": "CANCELADA,PENDIENTE"}, [self.t2]),
            "origen": ({"almacen_origen": self.alfa.pk}, [self.t1, self.t4]),
            "destino": ({"almacen_destino": self.gama.pk}, [self.t2, self.t4]),
            "cualquier lado": ({"almacen": self.beta.pk}, [self.t1, self.t2]),
            "usuario": ({"usuario": self.bruno.pk}, [self.t2]),
            "día de México": ({"fecha_desde": "2026-12-07", "fecha_hasta": "2026-12-07"}, [self.t1]),
            "hasta": ({"fecha_hasta": "2026-12-06"}, [self.t3, self.t2, self.t4]),
        }
        for nombre, (params, esperadas) in casos.items():
            with self.subTest(nombre):
                self.assertEqual(self._ids(**params), [t.pk for t in esperadas])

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
            validos = self._get(accion, ordering="folio", vista="lista", limit="5", offset="1").json()
            validos.pop("generado_en", None)
            self.assertEqual(validos, base)

    def test_un_nombre_desconocido_es_400_en_listado_y_filtros(self):
        """#1708: un nombre que el listado no lee (``?estatus=`` por ``status``, ``?page=``) →
        400 ``{"parametros": [...]}`` en el listado y en ``filtros/``, con el mismo conjunto;
        antes se ignoraba con 200. ``format`` pasa; el 403 va antes; el detalle no cambia."""
        soportados = (
            "Soportados: almacen, almacen_destino, almacen_origen, fecha_desde, fecha_hasta, limit, offset, "
            "ordering, search, status, usuario, vista."
        )
        for accion in ("", "filtros/"):
            for nombre in ("estatus", "page"):
                with self.subTest(accion=accion, nombre=nombre):
                    resp = self._get(accion, **{nombre: "2"})
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertEqual(resp.json(), {"parametros": [f"Parámetros no soportados: {nombre}. {soportados}"]})
                    self.assertEqual(self._get(accion, user=self.lector, **{nombre: "2"}).status_code, 403)
            with self.subTest(accion=accion, nombre="format"):
                self.assertEqual(self._get(accion, format="json").status_code, 200)
        resp = self._get(f"{self.t1.pk}/", estatus="X", page="2")
        self.assertEqual((resp.status_code, resp.json()["id"]), (200, self.t1.pk))

    def test_los_parametros_que_manda_el_front_pasan(self):
        """#1708: la tabla (filtros, ``search``, ``ordering``, ``vista`` y página) y ``filtros/``
        sin parámetros, como los manda el front."""
        resp = self._get(
            status="COMPLETADA,CANCELADA", almacen=self.alfa.pk, usuario=self.admin.pk, fecha_desde="2026-12-01",
            fecha_hasta="2026-12-07", search="TR-00", ordering="-fecha_creacion,-id", vista="lista", limit=25,
            offset=0,
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual([f["id"] for f in resp.json()["results"]], [self.t1.pk, self.t3.pk, self.t4.pk])
        self.assertEqual(self._get("filtros/").status_code, 200)

    def test_offset_sin_limit_se_valida_y_se_ignora(self):
        self.assertEqual(self._get(offset="-1").status_code, 400)
        self.assertEqual(self._get(offset="x").status_code, 400)
        resp = self._get(offset="2")
        self.assertIsInstance(resp.json(), list)
        self.assertEqual([f["id"] for f in resp.json()], [f["id"] for f in self._get().json()])

    def test_parametros_invalidos_son_400(self):
        for nombre, valor in {
            "status": "completada", "almacen": "x", "almacen_origen": "0", "usuario": "-3",
            "fecha_desde": "ayer", "limit": "0", "vista": "x", "ordering": "observaciones",
        }.items():
            with self.subTest(nombre):
                resp = self._get(**{nombre: valor})
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn(nombre, resp.json())
        self.assertEqual(self._get("filtros/", status="X").status_code, 400)

    def test_busqueda(self):
        casos = {
            "folio": ("tr-002", [self.t2]),
            "almacén": ("gama", [self.t3, self.t2, self.t4]),
            "usuario": ("bruno", [self.t2]),
            "observaciones": ("urgente", [self.t1]),
            "varias palabras": ("alfa ana", [self.t1, self.t3, self.t4]),
        }
        for nombre, (texto, esperadas) in casos.items():
            with self.subTest(nombre):
                self.assertEqual(self._ids(search=texto), [t.pk for t in esperadas])
        resp = self._get(f"{self.t1.pk}/", search="no-existe", status="CANCELADA", ordering="nope")
        self.assertEqual((resp.status_code, resp.json()["id"]), (200, self.t1.pk))

    def test_orden_con_desempate(self):
        # t2 y t3 tienen la misma fecha: desempata ``id`` en la dirección del primer campo.
        self.assertEqual(self._ids(ordering="fecha_creacion"), [self.t4.pk, self.t2.pk, self.t3.pk, self.t1.pk])
        self.assertEqual(self._ids(ordering="-fecha_creacion"), [self.t1.pk, self.t3.pk, self.t2.pk, self.t4.pk])
        self.assertEqual(self._ids(ordering="usuario_nombre,-folio"), [self.t4.pk, self.t3.pk, self.t1.pk, self.t2.pk])
        self.assertEqual(
            self._ids(ordering="almacen_origen_nombre,almacen_destino_nombre"),
            [self.t1.pk, self.t4.pk, self.t2.pk, self.t3.pk],
        )

    def test_filtros_presentes(self):
        datos = self._get("filtros/", search="no-existe").json()
        self.assertEqual(datos["almacenes"], [
            {"id": self.alfa.pk, "nombre": "Alfa"}, {"id": self.beta.pk, "nombre": "Beta"},
            {"id": self.gama.pk, "nombre": "Gama"},
        ])
        self.assertEqual(datos["usuarios"], [
            {"id": self.admin.pk, "nombre": "Ana Admin"}, {"id": self.bruno.pk, "nombre": "Bruno Bodega"},
        ])
        self.assertEqual(datos["estatus"], ["COMPLETADA", "CANCELADA"])
        self.assertEqual(self._get("filtros/", usuario=self.bruno.pk).json()["estatus"], ["CANCELADA"])

    def test_alcance(self):
        self._otorgar(self.lector, "R-CONFIGURACION")
        # Sin ser admin: sólo sus sucursales permitidas (``documentos_wms_visibles``).
        self.assertEqual(self._ids(self.lector), [self.t1.pk, self.t3.pk, self.t2.pk])
        self.assertEqual(self._get(f"{self.t4.pk}/", user=self.lector).status_code, 404)
        self.assertNotIn(self.ajena.pk, self._ids())
        self.assertEqual(self._get(f"{self.ajena.pk}/").status_code, 404)

    def test_codigos_de_lectura(self):
        for ruta in ("", "filtros/", f"{self.t1.pk}/"):
            with self.subTest(ruta):
                self.assertEqual(self._get(ruta, user=self.lector).status_code, 403)
        for clave in ("R-WMS-PICKING", "R-CRM-PEDIDOS", "R-CORE", "R-CORE-REPORTES"):
            with self.subTest(clave):
                usuario = Usuario.objects.create(
                    username=f"tr-{clave}", email=f"tr-{clave}@x.test", empresa=self.empresa, sucursal_default=self.s1,
                )
                self._otorgar(usuario, clave)
                self.assertEqual(self._get(f"{self.t1.pk}/", user=usuario).status_code, 200)
                self.assertEqual(self._get(user=usuario).status_code, 403)
                self.assertEqual(self._get("filtros/", user=usuario).status_code, 403)
        self._otorgar(self.lector, "R-CONFIGURACION")
        for ruta in ("", "filtros/", f"{self.t1.pk}/"):
            with self.subTest(ruta):
                self.assertEqual(self._get(ruta, user=self.lector).status_code, 200)

    def test_las_consultas_no_crecen_con_la_pagina(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        def consultas(**params):
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self._get(**params).status_code, 200)
            return len(ctx.captured_queries)

        self.assertEqual(consultas(limit=1), consultas(limit=4))
        self.assertEqual(
            consultas(limit=1, search="a", ordering="usuario_nombre"),
            consultas(limit=4, search="a", ordering="usuario_nombre"),
        )


class TransferenciaUbicacionesTests(TestCase):
    """#1716: la TR aplica a ``Existencia`` las ubicaciones de cada renglón.

    Destino con ``ubicacion_destino``: la fila de esa ubicación (o una nueva con ella),
    no la de menor pk del almacén. Origen con ``ubicacion_origen``: consume primero esa
    ubicación y completa con las demás en orden de pk. Sin ubicaciones, igual que antes
    (las TR de picking nunca traen). Cada ubicación debe ser de su almacén (400)."""

    URL = "/api/v1/wms/transferencias/"

    @classmethod
    def setUpTestData(cls):
        from inventarios.models import Almacen, Existencia, Ubicacion
        from nucleo.models import SerieFolio

        cls.empresa = Empresa.objects.create(codigo="tr-ub", razon_social="TR Ubicaciones SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTZ", nombre="Matriz")
        cls.admin = Usuario.objects.create(
            username="tr-ub-admin", email="tr-ub-admin@example.com",
            empresa=cls.empresa, sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        SerieFolio.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, tipo_documento="Transferencia", serie="A", prefijo="TR",
        )
        kw = dict(empresa=cls.empresa, sucursal=cls.sucursal, permite_salida=True, permite_entrada=True)
        cls.origen = Almacen.objects.create(codigo="GER", nombre="Geraldino", **kw)
        cls.destino = Almacen.objects.create(codigo="PT", nombre="Producto terminado", **kw)
        cls.u1 = Ubicacion.objects.create(almacen=cls.origen, pasillo="O1")
        cls.u2 = Ubicacion.objects.create(almacen=cls.origen, pasillo="O2")
        cls.d1 = Ubicacion.objects.create(almacen=cls.destino, pasillo="D1")
        cls.d2 = Ubicacion.objects.create(almacen=cls.destino, pasillo="D2")
        cls.producto = Producto.objects.create(
            tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera", codigo="TRUB"
        )
        # Origen: U1 tiene la fila de menor pk; U2 la otra.
        cls.ex_u1 = Existencia.objects.create(
            producto=cls.producto, almacen=cls.origen, ubicacion=cls.u1, stock=5, cantidad=Decimal("5")
        )
        cls.ex_u2 = Existencia.objects.create(
            producto=cls.producto, almacen=cls.origen, ubicacion=cls.u2, stock=5, cantidad=Decimal("5")
        )
        # Destino: la fila de menor pk está en D1 (antes, todo caía aquí).
        cls.ex_d1 = Existencia.objects.create(
            producto=cls.producto, almacen=cls.destino, ubicacion=cls.d1, stock=2, cantidad=Decimal("2")
        )

    def _api(self):
        api = APIClient()
        api.force_authenticate(self.admin)
        return api

    def _alta(self, *renglones):
        return self._api().post(self.URL, {
            "almacen_origen": self.origen.pk, "almacen_destino": self.destino.pk,
            "transferencia_detalle": [
                {"producto": self.producto.pk, "cantidad": str(cantidad), **extra}
                for cantidad, extra in renglones
            ],
        }, format="json")

    def _saldos(self, almacen):
        """``{ubicacion_id: cantidad}`` de las filas del producto en el almacén."""
        from inventarios.models import Existencia
        saldos = {}
        for e in Existencia.objects.filter(producto=self.producto, almacen=almacen):
            saldos[e.ubicacion_id] = saldos.get(e.ubicacion_id, Decimal("0")) + e.cantidad
        return saldos

    def test_destino_con_ubicacion_crea_la_fila_en_esa_ubicacion(self):
        resp = self._alta((3, {"ubicacion_origen": self.u2.pk, "ubicacion_destino": self.d2.pk}))
        self.assertEqual(resp.status_code, 201, resp.content)
        # Antes: las 3 piezas se sumaban a la fila de D1 (menor pk) y D2 no recibía nada.
        self.assertEqual(self._saldos(self.destino), {self.d1.pk: Decimal("2"), self.d2.pk: Decimal("3")})

    def test_destino_con_ubicacion_suma_a_la_fila_de_esa_ubicacion(self):
        from inventarios.models import Existencia
        ex_d2 = Existencia.objects.create(
            producto=self.producto, almacen=self.destino, ubicacion=self.d2, stock=1, cantidad=Decimal("1")
        )
        resp = self._alta((3, {"ubicacion_destino": self.d2.pk}))
        self.assertEqual(resp.status_code, 201, resp.content)
        ex_d2.refresh_from_db()
        self.ex_d1.refresh_from_db()
        self.assertEqual((self.ex_d1.cantidad, ex_d2.cantidad), (Decimal("2"), Decimal("4")))
        self.assertEqual(Existencia.objects.filter(producto=self.producto, almacen=self.destino).count(), 2)

    def test_origen_con_ubicacion_consume_primero_esa_ubicacion(self):
        resp = self._alta((3, {"ubicacion_origen": self.u2.pk}))
        self.assertEqual(resp.status_code, 201, resp.content)
        # Antes: salían de U1 (menor pk) aunque el renglón dijera U2.
        self.assertEqual(self._saldos(self.origen), {self.u1.pk: Decimal("5"), self.u2.pk: Decimal("2")})

    def test_origen_con_ubicacion_sin_saldo_completa_con_las_demas(self):
        resp = self._alta((7, {"ubicacion_origen": self.u2.pk}))
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(self._saldos(self.origen), {self.u1.pk: Decimal("3"), self.u2.pk: Decimal("0")})

    def test_sin_ubicaciones_conserva_el_reparto_por_pk(self):
        resp = self._alta((3, {}))
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(self._saldos(self.origen), {self.u1.pk: Decimal("2"), self.u2.pk: Decimal("5")})
        self.assertEqual(self._saldos(self.destino), {self.d1.pk: Decimal("5")})

    def test_renglones_con_y_sin_ubicacion_a_la_misma_fila_no_pierden_piezas(self):
        # El renglón sin ubicación cae en la fila de menor pk (D1) y el otro pide D1:
        # es la misma fila y debe recibir las dos cantidades, no solo la última.
        resp = self._alta((2, {}), (3, {"ubicacion_destino": self.d1.pk}))
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(self._saldos(self.destino), {self.d1.pk: Decimal("7")})
        self.assertEqual(sum(self._saldos(self.origen).values()), Decimal("5"))

    def test_ubicacion_de_otro_almacen_responde_400_sin_mover_nada(self):
        from wms.models import Transferencia
        resp = self._alta(
            (1, {}),
            (1, {"ubicacion_origen": self.d1.pk, "ubicacion_destino": self.u1.pk}),
        )
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"transferencia_detalle": {"1": {
            "ubicacion_origen": ["La ubicación no pertenece al almacén de origen."],
            "ubicacion_destino": ["La ubicación no pertenece al almacén de destino."],
        }}})
        self.assertFalse(Transferencia.objects.filter(empresa=self.empresa).exists())
        self.assertEqual(self._saldos(self.origen), {self.u1.pk: Decimal("5"), self.u2.pk: Decimal("5")})

    def test_la_reversa_devuelve_a_las_ubicaciones_del_renglon(self):
        from wms.models import Transferencia
        resp = self._alta((3, {"ubicacion_origen": self.u2.pk, "ubicacion_destino": self.d2.pk}))
        self.assertEqual(resp.status_code, 201, resp.content)
        tr = Transferencia.objects.get(pk=resp.json()["id"])
        resp = self._api().post(f"{self.URL}{tr.pk}/revertir/", {"motivo": "Prueba #1716"}, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        # La reversa sale de D2 (no de D1, la de menor pk) y vuelve a U2.
        self.assertEqual(self._saldos(self.destino), {self.d1.pk: Decimal("2"), self.d2.pk: Decimal("0")})
        self.assertEqual(self._saldos(self.origen), {self.u1.pk: Decimal("5"), self.u2.pk: Decimal("5")})

    def test_consultas_las_ubicaciones_solo_suman_la_lectura_de_la_ubicacion(self):
        """Lo que cuesta de más un renglón con ubicación es leerla del payload (DRF); el
        destino por ubicación reemplaza a la consulta de la fila de menor pk. Solo una TR
        que mezcla renglones con y sin ``ubicacion_destino`` hace las dos (+1)."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        def consultas(*renglones):
            with CaptureQueriesContext(connection) as ctx:
                resp = self._alta(*renglones)
            self.assertEqual(resp.status_code, 201, resp.content)
            return len(ctx.captured_queries)

        consultas((1, {}))  # calienta lo que se lee una vez por proceso
        sin = consultas((1, {}))
        self.assertEqual(consultas((1, {"ubicacion_origen": self.u2.pk})), sin + 1)
        self.assertEqual(consultas((1, {"ubicacion_destino": self.d2.pk})), sin + 1)
        self.assertEqual(
            consultas((1, {"ubicacion_origen": self.u2.pk, "ubicacion_destino": self.d2.pk})), sin + 2
        )
        dos = consultas((1, {}), (1, {}))
        self.assertEqual(consultas((1, {}), (1, {"ubicacion_destino": self.d2.pk})), dos + 2)


class HotfixGoLivePickingTests(_OnboardingsEC987Fixture):
    """Hotfix go-live: alta de picking con ``Idempotency-Key`` (1A), sólo piezas enteras
    (1D) y sin surtir más de lo programado por destino (2C)."""

    def _por_surtir(self, folio, *programaciones, piezas=10):
        """Pedido con ``piezas`` pendientes de una talla y las ``(destino, cantidad)`` dadas."""
        from ventas.models import PedidoDetalle, PedidoDetalleTalla

        pedido = self._pedido_copia(folio, programacion_conf={"programaciones": [
            {"destino": destino, "cantidad": cantidad} for destino, cantidad in programaciones
        ]})
        talla = PedidoDetalleTalla.objects.create(
            pedido_detalle=PedidoDetalle.objects.create(pedido=pedido, producto=self.linea_m.producto),
            talla=self.talla_m.talla, cantidad=piezas,
        )
        return pedido, talla

    def _body(self, pedido, talla, cantidad, destino=None):
        body = {
            "pedido": pedido.pk, "almacen": self.origen.pk, "almacen_destino": self.destino.pk,
            "operador": self.usuario.pk,
            "picking_detalle": [{"pedido_detalle_talla": talla.pk, "cantidad_asignada": str(cantidad)}],
        }
        if destino:
            body["programacion_destino"] = destino
        return body

    def _post(self, body, clave=None, url=None, user=None):
        headers = {"Idempotency-Key": str(clave)} if clave else {}
        return _api_de(user or self.usuario).post(url or self.PICKINGS, body, format="json", headers=headers)

    @staticmethod
    def _escrito():
        """``(pickings, TR, movimientos de inventario)``."""
        from inventarios.models import MovimientoInventario
        from wms.models import Picking, Transferencia

        return Picking.objects.count(), Transferencia.objects.count(), MovimientoInventario.objects.count()

    def _en_origen(self):
        from inventarios.models import Existencia

        return Existencia.objects.get(producto=self.linea_m.producto, almacen=self.origen).cantidad

    # --- 1A: reintento tras un timeout ---------------------------------------------

    def test_reintento_con_la_misma_clave_no_crea_otro_picking_ni_mueve_otra_vez(self):
        import uuid

        for n, url in enumerate((self.PICKINGS, f"{self.PICKINGS}onboarding/")):
            with self.subTest(url=url):
                pedido, talla = self._por_surtir(f"P-HF-1A-{n}", ("APARTADO", 10))
                body, clave = self._body(pedido, talla, 3), uuid.uuid4()
                antes, en_origen = self._escrito(), self._en_origen()

                primero = self._post(body, clave, url)
                repetido = self._post(body, clave, url)

                self.assertEqual((primero.status_code, repetido.status_code), (201, 201), repetido.content)
                self.assertEqual(
                    (repetido.json()["id"], repetido.json()["folio"], repetido.json()["transferencia"]),
                    (primero.json()["id"], primero.json()["folio"], primero.json()["transferencia"]),
                )
                # Un picking, una TR y un movimiento; el inventario salió una sola vez.
                self.assertEqual(self._escrito(), tuple(x + 1 for x in antes))
                self.assertEqual(self._en_origen(), en_origen - 3)

    def test_misma_clave_con_otro_body_es_400_y_no_escribe(self):
        import uuid

        pedido, talla = self._por_surtir("P-HF-1A-B", ("APARTADO", 10))
        clave = uuid.uuid4()
        self.assertEqual(self._post(self._body(pedido, talla, 3), clave).status_code, 201)
        antes = self._escrito()

        resp = self._post(self._body(pedido, talla, 2), clave)

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("idempotency_key", resp.json())
        self.assertEqual(self._escrito(), antes)

    def test_la_clave_no_salta_el_permiso(self):
        import uuid

        from finanzas.models import ClaveIdempotencia

        pedido, talla = self._por_surtir("P-HF-PERM", ("APARTADO", 10))
        sin_codigo = _usuario_wms(self.empresa, self.sucursal, "hf-sin-codigo")
        antes = self._escrito()
        for url in (self.PICKINGS, f"{self.PICKINGS}onboarding/"):
            with self.subTest(url=url):
                resp = self._post(self._body(pedido, talla, 1), uuid.uuid4(), url, sin_codigo)
                self.assertEqual(resp.status_code, 403, resp.content)
        self.assertEqual(self._escrito(), antes)
        self.assertFalse(ClaveIdempotencia.objects.filter(usuario=sin_codigo).exists())

    # --- 2C: tope de lo programado -------------------------------------------------

    def test_sin_clave_las_parcialidades_legitimas_llegan_hasta_lo_programado(self):
        pedido, talla = self._por_surtir("P-HF-2C", ("APARTADO", 6))
        r1 = self._post(self._body(pedido, talla, 3, "APARTADO"))
        r2 = self._post(self._body(pedido, talla, 3, "APARTADO"))
        self.assertEqual((r1.status_code, r2.status_code), (201, 201), r2.content)
        self.assertNotEqual(r1.json()["folio"], r2.json()["folio"])
        antes = self._escrito()

        resp = self._post(self._body(pedido, talla, 1, "APARTADO"))

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(self._mensaje(resp, "picking_detalle"), (
            "No se puede surtir más de lo programado: APARTADO tiene 6 piezas programadas, "
            "ya se surtieron 6 y este picking trae 1 (quedan 0)."
        ))
        self.assertEqual(self._escrito(), antes)

    def test_tope_por_destino_y_total_del_pedido(self):
        pedido, talla = self._por_surtir("P-HF-2C-D", ("APARTADO", 4), ("EMBARQUE", 2))
        self.assertEqual(self._post(self._body(pedido, talla, 3, "APARTADO")).status_code, 201)
        resp = self._post(self._body(pedido, talla, 2, "APARTADO"))
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(self._mensaje(resp, "picking_detalle"), (
            "No se puede surtir más de lo programado: APARTADO tiene 4 piezas programadas, "
            "ya se surtieron 3 y este picking trae 2 (quedan 1)."
        ))
        self.assertEqual(self._post(self._body(pedido, talla, 1, "APARTADO")).status_code, 201)
        self.assertEqual(self._post(self._body(pedido, talla, 2, "EMBARQUE")).status_code, 201)
        # Sin destino también topa, con el total programado del pedido.
        resp = self._post(self._body(pedido, talla, 1))
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn(
            "el pedido tiene 6 piezas programadas, ya se surtieron 6", self._mensaje(resp, "picking_detalle")
        )

    def test_destino_sin_programar_tiene_tope_cero(self):
        pedido, talla = self._por_surtir("P-HF-2C-0", ("APARTADO", 4))
        resp = self._post(self._body(pedido, talla, 1, "EMBARQUE"))
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("EMBARQUE tiene 0 piezas programadas", self._mensaje(resp, "picking_detalle"))

    def test_picking_cancelado_libera_lo_programado(self):
        pedido, talla = self._por_surtir("P-HF-2C-C", ("APARTADO", 3))
        primero = self._post(self._body(pedido, talla, 3, "APARTADO"))
        self.assertEqual(primero.status_code, 201, primero.content)
        self.assertEqual(self._post(self._body(pedido, talla, 1, "APARTADO")).status_code, 400)

        cancelar = _api_de(self.usuario).post(
            f"{self.PICKINGS}{primero.json()['id']}/cancelar/", {"motivo": "Duplicado"}, format="json"
        )
        self.assertEqual(cancelar.status_code, 200, cancelar.content)
        self.assertEqual(self._post(self._body(pedido, talla, 3, "APARTADO")).status_code, 201)

    # --- 1D: piezas enteras --------------------------------------------------------

    def test_fracciones_no_se_aceptan(self):
        pedido, talla = self._por_surtir("P-HF-1D", ("APARTADO", 10))
        antes = self._escrito()
        for cantidad in ("1.5", "0.25"):
            with self.subTest(cantidad=cantidad):
                resp = self._post(self._body(pedido, talla, cantidad))
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn("Solo se aceptan piezas enteras.", json.dumps(resp.json(), ensure_ascii=False))
        self.assertEqual(self._escrito(), antes)
        # Un entero con decimales en cero sigue siendo entero.
        self.assertEqual(self._post(self._body(pedido, talla, "2.0000")).status_code, 201)

    def test_el_servicio_tambien_rechaza_fracciones(self):
        """Sin pasar por el serializer, como otros llamadores del servicio."""
        from wms.services.picking_service import PickingService

        pedido, talla = self._por_surtir("P-HF-1D-S", ("APARTADO", 10))
        antes = self._escrito()
        with self.assertRaises(ValidationError) as ctx:
            PickingService.handle_store({
                "pedido": pedido, "almacen": self.origen, "almacen_destino": self.destino, "operador": self.usuario,
                "picking_detalle": [{"pedido_detalle_talla": talla.pk, "cantidad_asignada": Decimal("1.5")}],
            }, self.usuario)
        # #1826: el texto limpio, sin el nombre del campo; la llave ya dice dónde falló.
        self.assertEqual(ctx.exception.detail, {"picking_detalle": "Solo se aceptan piezas enteras."})
        self.assertEqual(self._escrito(), antes)


class HotfixGoLiveEmpaqueTests(_SurtidoPorEmpacarTestCase):
    """Hotfix go-live: packing con ``Idempotency-Key`` y sólo piezas enteras (1A/1D),
    despacho sin ``packing_detalle`` repetidos (2A) y ``Existencia.stock`` al día tras
    la salida (1C)."""

    PACKINGS = "/api/v1/wms/packings/"

    @staticmethod
    def _escrito():
        from inventarios.models import Existencia, MovimientoInventario
        from wms.models import Despacho, Packing

        return (
            [Packing.objects.count(), Despacho.objects.count(), MovimientoInventario.objects.count()],
            sorted(Existencia.objects.values_list("pk", "cantidad", "stock")),
        )

    def test_packing_rechaza_fracciones_por_renglon_y_por_caja(self):
        antes = self._escrito()
        resp = self._empacar((self.linea_m, "1.5"))
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("Solo se aceptan piezas enteras.", json.dumps(resp.json(), ensure_ascii=False))
        resp = self.api.post(self.PACKINGS, {
            "picking": self.picking.pk,
            "cajas": [{"numero": 1, "peso": "1.000",
                       "contenido": [{"picking_detalle": self.linea_m.pk, "cantidad": "0.5"}]}],
        }, format="json")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("Solo se aceptan piezas enteras.", json.dumps(resp.json(), ensure_ascii=False))
        self.assertEqual(self._escrito(), antes)

    def test_packing_con_la_misma_clave_no_se_duplica(self):
        import uuid

        from wms.models import Packing

        body = {"picking": self.picking.pk,
                "packing_detalle": [{"picking_detalle": self.linea_m.pk, "cantidad_empacada": "2"}]}
        clave = str(uuid.uuid4())
        primero = self.api.post(self.PACKINGS, body, format="json", headers={"Idempotency-Key": clave})
        repetido = self.api.post(self.PACKINGS, body, format="json", headers={"Idempotency-Key": clave})

        self.assertEqual((primero.status_code, repetido.status_code), (201, 201), repetido.content)
        self.assertEqual((repetido.json()["id"], repetido.json()["folio"]),
                         (primero.json()["id"], primero.json()["folio"]))
        self.assertEqual(Packing.objects.filter(picking=self.picking).count(), 1)

    # #1825: el 400 habla en lenguaje de negocio; los ids repetidos (internos) van al log.
    MENSAJE_REPETIDOS = "Hay renglones del embarque repetidos. Revisa la captura e inténtalo de nuevo."

    def test_despacho_rechaza_packing_detalle_repetido_sin_tocar_inventario(self):
        packing = self._empacar_ok((self.linea_m, 4), (self.linea_g, 2))
        repetido = packing["packing_detalle"][0]["id"]
        antes = self._escrito()

        with self.assertLogs("wms.api.serializers", "WARNING") as logs:
            resp = self.api.post("/api/v1/wms/despachos/", {
                "packing": packing["id"], "despacho_detalle": [{"packing_detalle": repetido}] * 2,
                "tipo_envio": "PAQUETERIA", "paqueteria": "ESTAFETA", "guia": "G-HF",
            }, format="json")

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"despacho_detalle": [self.MENSAJE_REPETIDOS]})
        self.assertNotIn(str(repetido), resp.content.decode())
        self.assertNotIn("packing_detalle", resp.content.decode())
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(
            logs.records[0].args, ([repetido], packing["id"], self.usuario.pk),  # ids, packing y usuario
        )
        self.assertEqual(self._escrito(), antes)

    def test_el_servicio_de_despacho_tambien_rechaza_repetidos(self):
        from wms.models import Packing
        from wms.services.despacho_service import DespachoService

        packing = self._empacar_ok((self.linea_m, 4), (self.linea_g, 2))
        repetido = packing["packing_detalle"][0]["id"]
        antes = self._escrito()
        with self.assertRaises(ValidationError) as ctx, \
                self.assertLogs("wms.services.despacho_service", "WARNING") as logs:
            DespachoService.handle_store({
                "packing": Packing.objects.get(pk=packing["id"]),
                "despacho_detalle": [{"packing_detalle": repetido}, {"packing_detalle": repetido}],
                "tipo_envio": "PAQUETERIA", "paqueteria": "ESTAFETA", "guia": "G-HF",
            }, self.usuario)
        self.assertEqual(ctx.exception.detail, {"despacho_detalle": self.MENSAJE_REPETIDOS})
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(logs.records[0].args, ([repetido], packing["id"]))  # ids y packing
        self.assertEqual(self._escrito(), antes)

    def test_la_salida_del_despacho_y_su_reintegro_dejan_stock_igual_a_las_piezas(self):
        """1C: antes la salida restaba ``cantidad`` y dejaba ``stock`` con el valor viejo; el
        reintegro al cancelar el despacho, igual."""
        from inventarios.models import Existencia

        def espejo_al_dia():
            filas = list(Existencia.objects.filter(almacen=self.destino).values_list("cantidad", "stock"))
            self.assertTrue(filas)
            for cantidad, stock in filas:
                self.assertEqual(stock, max(int(cantidad), 0))
            return sum((cantidad for cantidad, _ in filas), Decimal("0"))

        packing = self._empacar_ok((self.linea_m, 4), (self.linea_g, 2))
        antes = sum(Existencia.objects.filter(almacen=self.destino).values_list("cantidad", flat=True))
        Existencia.objects.filter(almacen=self.destino).update(stock=999)  # espejo desfasado
        resp = self._despachar(packing)
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(espejo_al_dia(), antes - 6)

        Existencia.objects.filter(almacen=self.destino).update(stock=999)
        cancelado = self.api.post(
            f"/api/v1/wms/despachos/{resp.json()['id']}/cancelar/", {"motivo": "Prueba hotfix go-live"}, format="json",
        )
        self.assertEqual(cancelado.status_code, 200, cancelado.content)
        self.assertEqual(espejo_al_dia(), antes)


class PackingPendienteFraccionario1830Tests(_SurtidoPorEmpacarTestCase):
    """#1830: un surtido anterior a #1814 con pendiente de empacar fraccionario (2.5) se
    empaca completo. La fracción pasa solo si la línea suma exactamente ese pendiente
    fraccionario; lo demás sigue en piezas enteras, con los mismos mensajes y rutas."""

    PACKINGS = "/api/v1/wms/packings/"
    MSG = "Solo se aceptan piezas enteras."

    def setUp(self):
        from wms.models import PickingDetalle

        super().setUp()
        # Surtido heredado: antes de #1814 el alta aceptaba 2.5 piezas (aquí, por ORM).
        PickingDetalle.objects.filter(pk=self.linea_m.pk).update(
            cantidad_asignada=Decimal("2.5"), cantidad_surtida=Decimal("2.5")
        )

    def _cajas(self, *cajas, api=None):
        """Alta por ``cajas``; cada caja, una tupla de ``(línea, cantidad)``."""
        return (api or self.api).post(self.PACKINGS, {"picking": self.picking.pk, "cajas": [
            {"numero": n, "peso": "1.000", "contenido": [
                {"picking_detalle": linea.pk, "cantidad": str(cantidad)} for linea, cantidad in filas
            ]}
            for n, filas in enumerate(cajas, start=1)
        ]}, format="json")

    def _empacado(self, resp):
        """``[(picking_detalle, cantidad_empacada)]`` del packing creado."""
        self.assertEqual(resp.status_code, 201, resp.content)
        return sorted((d["picking_detalle"], Decimal(d["cantidad_empacada"])) for d in resp.json()["packing_detalle"])

    @staticmethod
    def _escrito():
        from wms.models import Packing, PackingCaja, PackingDetalle

        return Packing.objects.count(), PackingCaja.objects.count(), PackingDetalle.objects.count()

    def _assert_400(self, resp, esperado):
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), esperado)

    def _error_caja(self, *rutas):
        """Error de piezas enteras en ``cajas[caja].contenido[renglón].cantidad``, la forma
        de DRF 3.18 (solo lo que falla, índices desde 0)."""
        errores = {}
        for caja, renglon in rutas:
            errores.setdefault(str(caja), {"contenido": {}})["contenido"][str(renglon)] = {"cantidad": [self.MSG]}
        return {"cajas": errores}

    def _error_renglon(self, renglon=0):
        return {"packing_detalle": {str(renglon): {"cantidad_empacada": [self.MSG]}}}

    def test_con_cajas_el_pendiente_fraccionario_se_empaca_completo(self):
        resp = self._cajas([(self.linea_m, "2.5"), (self.linea_g, 2)])
        self.assertEqual(self._empacado(resp), [(self.linea_m.pk, Decimal("2.5")), (self.linea_g.pk, Decimal("2"))])
        # Completa: ya no queda nada de la línea.
        resp = self._cajas([(self.linea_m, 1)])
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("ya no tiene cantidad pendiente", json.dumps(resp.json(), ensure_ascii=False))

    def test_sin_cajas_el_pendiente_fraccionario_se_empaca_completo(self):
        # Con los ceros de relleno con que lo devuelve el onboarding.
        self.assertEqual(
            self._empacado(self._empacar((self.linea_m, "2.5000"))), [(self.linea_m.pk, Decimal("2.5"))]
        )

    def test_repartido_en_cajas_cuenta_la_suma_de_la_linea(self):
        resp = self._cajas([(self.linea_m, 2)], [(self.linea_m, "0.5"), (self.linea_g, 2)])
        self.assertEqual(
            self._empacado(resp),
            [(self.linea_m.pk, Decimal("0.5")), (self.linea_m.pk, Decimal("2")), (self.linea_g.pk, Decimal("2"))],
        )

    def test_el_residuo_fraccionario_se_empaca_despues_de_la_parte_entera(self):
        # Sin cajas se puede empacar menos que lo pendiente, en piezas enteras (como hoy);
        # el 0.5 que queda ya es todo el pendiente y se empaca completo, también por cajas.
        self.assertEqual(self._empacado(self._empacar((self.linea_m, 2))), [(self.linea_m.pk, Decimal("2"))])
        self.assertEqual(self._empacado(self._cajas([(self.linea_m, "0.5")])), [(self.linea_m.pk, Decimal("0.5"))])

    def test_otra_fraccion_en_la_linea_fraccionaria_es_400_sin_escrituras(self):
        antes = self._escrito()
        for cantidad in ("0.5", "2.4", "1.5", "3.5"):
            with self.subTest(cantidad=cantidad):
                self._assert_400(self._cajas([(self.linea_m, cantidad)]), self._error_caja((0, 0)))
                self._assert_400(self._empacar((self.linea_m, cantidad)), self._error_renglon())
        # 2 + 0.4 no completa la línea: el error va en el renglón fraccionario.
        self._assert_400(self._cajas([(self.linea_g, 2), (self.linea_m, 2)], [(self.linea_m, "0.4")]),
                         self._error_caja((1, 0)))
        self._assert_400(self._empacar((self.linea_g, 1), (self.linea_m, "0.4")), self._error_renglon(1))
        self.assertEqual(self._escrito(), antes)

    def test_fraccion_en_linea_con_pendiente_entero_sigue_siendo_400(self):
        antes = self._escrito()
        self._assert_400(self._cajas([(self.linea_g, "1.5")]), self._error_caja((0, 0)))
        self._assert_400(self._empacar((self.linea_g, "1.5")), self._error_renglon())
        # Aunque las fracciones sumen el pendiente entero (2): solo pasa un pendiente fraccionario.
        self._assert_400(self._cajas([(self.linea_g, "1.5")], [(self.linea_g, "0.5")]),
                         self._error_caja((0, 0), (1, 0)))
        self.assertEqual(self._escrito(), antes)

    def test_piezas_enteras_en_la_linea_fraccionaria_siguen_como_hoy(self):
        # Con cajas la línea va completa (2 de 2.5 no alcanza); sin cajas, 2 pasa.
        resp = self._cajas([(self.linea_m, 2)])
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"cajas": [
            f"picking_detalle {self.linea_m.pk}: las cajas suman 2.0000 y lo pendiente de empacar es 2.5000."]})
        self.assertEqual(self._empacado(self._empacar((self.linea_m, 2))), [(self.linea_m.pk, Decimal("2"))])

    def test_el_servicio_repite_la_regla(self):
        """Sin pasar por el serializer, como otros llamadores del servicio."""
        from wms.models import Picking
        from wms.services.packing_service import PackingService

        def alta(cantidad, cajas=False):
            filas = [{"picking_detalle": self.linea_m.pk, "cantidad": Decimal(cantidad)}]
            data = {"picking": Picking.objects.get(pk=self.picking.pk)}
            if cajas:
                data["cajas"] = [{"numero": 1, "peso": Decimal("1"), "contenido": filas}]
            else:
                data["packing_detalle"] = [{"picking_detalle": f["picking_detalle"], "cantidad_empacada": f["cantidad"]}
                                           for f in filas]
            return PackingService.handle_store(data, self.usuario)

        antes = self._escrito()
        for cantidad, cajas, campo in (("0.5", True, "cajas"), ("2.4", False, "packing_detalle")):
            with self.subTest(cantidad=cantidad, cajas=cajas):
                with self.assertRaises(ValidationError) as ctx:
                    alta(cantidad, cajas)
                # #1826: sin el sufijo del campo (con cajas, además, no era ``cantidad_empacada``).
                self.assertEqual(ctx.exception.detail, {campo: self.MSG})
        self.assertEqual(self._escrito(), antes)
        packing = alta("2.5", cajas=True)
        self.assertEqual(list(packing.packing_detalle.values_list("cantidad_empacada", flat=True)), [Decimal("2.5")])

    def test_un_picking_ajeno_no_revela_su_pendiente_fraccionario(self):
        # El serializer no acota ``picking``; el servicio rechaza después el de otra empresa.
        # La fracción exacta responde como cualquier otra (piezas enteras en el renglón): el
        # pendiente de un picking ajeno no se descubre probando cantidades.
        otra = Empresa.objects.create(codigo="wms-1830-otra", razon_social="Otra 1830 SA")
        ajeno = _api_de(_usuario_wms(
            otra, Sucursal.objects.create(empresa=otra, codigo="B", nombre="B"), "wms-1830-ajeno",
            is_admin_empresa=True,
        ))
        antes = self._escrito()
        for cantidad in ("2.5", "0.5"):
            with self.subTest(cantidad=cantidad):
                self._assert_400(self._cajas([(self.linea_m, cantidad)], api=ajeno), self._error_caja((0, 0)))
        resp = self._cajas([(self.linea_g, 2)], api=ajeno)
        self.assertEqual((resp.status_code, resp.json()), (400, ["El picking no pertenece a la empresa del usuario."]))
        self.assertEqual(self._escrito(), antes)

    def test_lo_empacado_fraccionario_se_despacha_completo(self):
        """El despacho manda renglones completos de packing (sin cantidad propia): sale lo
        empacado, 2.5, y el inventario de EMBARQUE baja eso; al cancelarlo, regresa."""
        from inventarios.models import Existencia, MovimientoInventarioDetalle

        def en_embarque():
            filas = list(Existencia.objects.filter(almacen=self.destino).values_list("cantidad", "stock"))
            self.assertEqual([s for _, s in filas], [max(int(c), 0) for c, _ in filas])  # espejo al día
            return sum((c for c, _ in filas), Decimal("0"))

        packing = self._cajas([(self.linea_m, "2.5")])
        self.assertEqual(packing.status_code, 201, packing.content)
        antes = en_embarque()

        resp = self._despachar(packing.json())

        self.assertEqual(resp.status_code, 201, resp.content)
        salida = MovimientoInventarioDetalle.objects.get(movimiento_inventario__despacho_id=resp.json()["id"])
        self.assertEqual(salida.cantidad, Decimal("2.5"))
        self.assertEqual(en_embarque(), antes - Decimal("2.5"))
        cancelado = self.api.post(
            f"/api/v1/wms/despachos/{resp.json()['id']}/cancelar/", {"motivo": "Prueba #1830"}, format="json"
        )
        self.assertEqual(cancelado.status_code, 200, cancelado.content)
        self.assertEqual(en_embarque(), antes)


class HotfixGoLiveTransferenciaTests(TestCase):
    """Hotfix go-live: la TR manual no acepta cantidades en cero ni negativas ni saca más
    de lo que hay en el origen (2B), acepta ``Idempotency-Key`` (sección 3) y deja
    ``Existencia.stock`` igual a las piezas de ``cantidad`` (1C)."""

    URL = "/api/v1/wms/transferencias/"

    @classmethod
    def setUpTestData(cls):
        from inventarios.models import Almacen, Existencia
        from nucleo.models import SerieFolio

        cls.empresa = Empresa.objects.create(codigo="hf-tr", razon_social="HF TR SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTZ", nombre="Matriz")
        cls.admin = Usuario.objects.create(
            username="hf-tr-admin", email="hf-tr-admin@example.com",
            empresa=cls.empresa, sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        SerieFolio.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, tipo_documento="Transferencia", serie="A", prefijo="TR",
        )
        kw = dict(empresa=cls.empresa, sucursal=cls.sucursal, permite_salida=True, permite_entrada=True)
        cls.origen = Almacen.objects.create(codigo="MP", nombre="Materia prima", **kw)
        cls.destino = Almacen.objects.create(codigo="PT", nombre="Terminado", **kw)
        cls.producto = Producto.objects.create(
            tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera", codigo="HFTR"
        )
        Existencia.objects.create(producto=cls.producto, almacen=cls.origen, stock=5, cantidad=Decimal("5"))

    def _post(self, *cantidades, clave=None):
        headers = {"Idempotency-Key": clave} if clave else {}
        return _api_de(self.admin).post(self.URL, {
            "almacen_origen": self.origen.pk, "almacen_destino": self.destino.pk,
            "transferencia_detalle": [{"producto": self.producto.pk, "cantidad": str(c)} for c in cantidades],
        }, format="json", headers=headers)

    def _saldos(self):
        """``{almacén: [(cantidad, stock), ...]}`` del producto."""
        from inventarios.models import Existencia

        return {
            almacen.pk: list(Existencia.objects.filter(producto=self.producto, almacen=almacen)
                             .order_by("pk").values_list("cantidad", "stock"))
            for almacen in (self.origen, self.destino)
        }

    def test_rechaza_cantidades_en_cero_o_negativas(self):
        from wms.models import Transferencia

        antes = self._saldos()
        for cantidades in (("-1",), ("0",), ("-0.5",), ("2", "-2")):
            with self.subTest(cantidades=cantidades):
                resp = self._post(*cantidades)
                self.assertEqual(resp.status_code, 400, resp.content)
        self.assertFalse(Transferencia.objects.exists())
        self.assertEqual(self._saldos(), antes)

    def test_el_servicio_tambien_rechaza_cantidades_no_positivas(self):
        from wms.models import Transferencia
        from wms.services.transferencia_service import TransferenciaService

        antes = self._saldos()
        for cantidad in (Decimal("-3"), Decimal("0")):
            with self.subTest(cantidad=cantidad), self.assertRaises(ValidationError):
                TransferenciaService.handle_store({
                    "almacen_origen": self.origen, "almacen_destino": self.destino,
                    "transferencia_detalle": [{"producto": self.producto, "cantidad": cantidad}],
                }, self.admin)
        self.assertFalse(Transferencia.objects.exists())
        self.assertEqual(self._saldos(), antes)

    def test_no_saca_mas_de_lo_que_hay_en_el_origen(self):
        from wms.models import Transferencia

        antes = self._saldos()
        resp = self._post("6")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertFalse(Transferencia.objects.exists())
        self.assertEqual(self._saldos(), antes)

    def test_misma_clave_no_duplica_el_traspaso(self):
        import uuid

        from wms.models import Transferencia

        clave = str(uuid.uuid4())
        primero, repetido = self._post("2", clave=clave), self._post("2", clave=clave)

        self.assertEqual((primero.status_code, repetido.status_code), (201, 201), repetido.content)
        self.assertEqual(repetido.json()["id"], primero.json()["id"])
        self.assertEqual(Transferencia.objects.count(), 1)
        self.assertEqual(self._saldos(), {self.origen.pk: [(Decimal("3"), 3)], self.destino.pk: [(Decimal("2"), 2)]})

    def test_stock_queda_igual_a_las_piezas_en_origen_y_destino(self):
        from inventarios.models import Existencia

        Existencia.objects.filter(producto=self.producto, almacen=self.origen).update(stock=0)  # espejo desfasado
        self.assertEqual(self._post("2").status_code, 201)
        self.assertEqual(self._saldos(), {self.origen.pk: [(Decimal("3"), 3)], self.destino.pk: [(Decimal("2"), 2)]})


class AltaTransferenciaPermiso1821Tests(TestCase):
    """#1821: el alta manual de TR (``POST transferencias/``) mueve inventario y pide
    ``C-CONFIGURACION``, el código con que el front muestra "Nuevo traspaso"
    (``StockTransfersView``, en Configuración), antes de leer el body y de apartar la
    ``Idempotency-Key``, como las altas de picking y packing. Superusuario y admin de
    empresa pasan. El código no amplía el alcance; listar y ``revertir/`` no cambian."""

    URL = "/api/v1/wms/transferencias/"
    CODIGO = "C-CONFIGURACION"

    @classmethod
    def setUpTestData(cls):
        from inventarios.models import Almacen, Existencia
        from nucleo.models import SerieFolio

        cls.empresa = Empresa.objects.create(codigo="tr-1821", razon_social="TR 1821 SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTZ", nombre="Matriz")
        SerieFolio.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, tipo_documento="Transferencia", serie="A", prefijo="TR",
        )
        kw = dict(empresa=cls.empresa, sucursal=cls.sucursal, permite_salida=True, permite_entrada=True)
        cls.origen = Almacen.objects.create(codigo="MP", nombre="Materia prima", **kw)
        cls.destino = Almacen.objects.create(codigo="PT", nombre="Terminado", **kw)
        cls.producto = Producto.objects.create(
            tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera", codigo="T1821"
        )
        Existencia.objects.create(producto=cls.producto, almacen=cls.origen, stock=10, cantidad=Decimal("10"))

    def _usuario(self, nombre, *claves, **extra):
        return _usuario_wms(self.empresa, self.sucursal, f"tr1821-{nombre}", *claves, **extra)

    def _body(self):
        return {
            "almacen_origen": self.origen.pk, "almacen_destino": self.destino.pk,
            "transferencia_detalle": [{"producto": self.producto.pk, "cantidad": "1"}],
        }

    @staticmethod
    def _escrito():
        """Lo que escribe el alta: documento, movimientos, existencias y claves apartadas."""
        from finanzas.models import ClaveIdempotencia
        from inventarios.models import Existencia, MovimientoInventario
        from wms.models import Transferencia, TransferenciaDetalle

        modelos = (Transferencia, TransferenciaDetalle, MovimientoInventario, ClaveIdempotencia)
        return [m.objects.count() for m in modelos], sorted(Existencia.objects.values_list("pk", "cantidad", "stock"))

    def _assert_403(self, resp):
        self.assertEqual(resp.status_code, 403, resp.content)
        self.assertEqual(resp.json(), {"detail": "No tienes permiso para esta acción (C-CONFIGURACION)."})

    def test_sin_el_codigo_es_403_y_no_escribe_nada(self):
        """Con body válido o vacío, con o sin ``Idempotency-Key``: el permiso va antes que
        el body y que la clave. Ni el código de lectura de traspasos ni los de WMS bastan."""
        import uuid

        otros = ("R-CONFIGURACION", "E-CONFIGURACION", "R-WMS", "C-WMS-PICKING", "WMS-CANCELAR")
        antes = self._escrito()
        for api in (_api_de(self._usuario("sin")), _api_de(self._usuario("otros", *otros))):
            for body in (self._body(), {}):
                for headers in ({}, {"Idempotency-Key": str(uuid.uuid4())}):
                    with self.subTest(body=bool(body), clave=bool(headers)):
                        self._assert_403(api.post(self.URL, body, format="json", headers=headers))
        self.assertEqual(self._escrito(), antes)

    def test_con_el_codigo_por_grant_o_por_rol_da_de_alta(self):
        from seguridad.models import Permiso, Rol, RolPermiso, UsuarioRol

        por_rol = self._usuario("rol")
        rol = Rol.objects.create(empresa=self.empresa, codigo="TR-1821", nombre="TR-1821", estatus=Rol.Estatus.ACTIVO)
        permiso, _ = Permiso.objects.get_or_create(clave=self.CODIGO, defaults={"nombre": self.CODIGO})
        RolPermiso.objects.create(rol=rol, permiso=permiso)
        UsuarioRol.objects.create(usuario=por_rol, rol=rol, empresa=self.empresa)
        for user in (self._usuario("grant", self.CODIGO), por_rol):
            with self.subTest(user=user.username):
                resp = _api_de(user).post(self.URL, self._body(), format="json")
                self.assertEqual(resp.status_code, 201, resp.content)
                self.assertEqual(resp.json()["almacen_origen"], self.origen.pk)

    def test_admin_y_superusuario_no_necesitan_el_codigo(self):
        for extra in ({"is_admin_empresa": True}, {"is_superuser": True}):
            with self.subTest(**extra):
                resp = _api_de(self._usuario(next(iter(extra)), **extra)).post(self.URL, self._body(), format="json")
                self.assertEqual(resp.status_code, 201, resp.content)

    def test_la_clave_del_403_queda_libre_para_el_alta_con_el_codigo(self):
        import uuid

        from finanzas.models import ClaveIdempotencia
        from seguridad.models import Permiso, UsuarioPermiso

        user = self._usuario("despues")
        headers = {"Idempotency-Key": str(uuid.uuid4())}
        self._assert_403(_api_de(user).post(self.URL, self._body(), format="json", headers=headers))
        UsuarioPermiso.objects.create(
            usuario=user, permiso=Permiso.objects.get_or_create(clave=self.CODIGO, defaults={"nombre": self.CODIGO})[0],
            tipo=UsuarioPermiso.TIPO_GRANT, empresa=self.empresa,
        )
        primero = _api_de(user).post(self.URL, self._body(), format="json", headers=headers)
        repetido = _api_de(user).post(self.URL, self._body(), format="json", headers=headers)
        self.assertEqual((primero.status_code, repetido.status_code), (201, 201), repetido.content)
        self.assertEqual(repetido.json()["id"], primero.json()["id"])
        self.assertEqual(ClaveIdempotencia.objects.filter(usuario=user).count(), 1)

    def test_deny_gana_y_el_codigo_de_otra_empresa_no_cuenta(self):
        from seguridad.models import Permiso, UsuarioPermiso

        # ``_conceder_codigos`` da un GRANT; el DENY del mismo permiso va en otra fila.
        negado = self._usuario("deny", self.CODIGO)
        UsuarioPermiso.objects.create(
            usuario=negado, permiso=Permiso.objects.get(clave=self.CODIGO),
            tipo=UsuarioPermiso.TIPO_DENY, empresa=self.empresa,
        )
        ajeno = self._usuario("ajeno", self.CODIGO)
        ajeno.overrides_permisos.update(empresa=Empresa.objects.create(codigo="tr-1821-x", razon_social="Otra SA"))
        antes = self._escrito()
        for user in (negado, ajeno):
            with self.subTest(user=user.username):
                self._assert_403(_api_de(user).post(self.URL, self._body(), format="json"))
        self.assertEqual(self._escrito(), antes)

    def test_el_codigo_no_abre_otra_empresa_ni_otra_sucursal(self):
        otra = Empresa.objects.create(codigo="tr-1821-b", razon_social="Otra SA")
        matriz_b = Sucursal.objects.create(empresa=otra, codigo="MTB", nombre="Matriz B")
        norte = Sucursal.objects.create(empresa=self.empresa, codigo="NTE", nombre="Norte")
        antes = self._escrito()
        for user in (
            _usuario_wms(otra, matriz_b, "tr1821-b", self.CODIGO),
            _usuario_wms(self.empresa, norte, "tr1821-n", self.CODIGO),
        ):
            with self.subTest(user=user.username):
                resp = _api_de(user).post(self.URL, self._body(), format="json")
                self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(self._escrito(), antes)

    def test_almacen_de_otra_empresa_responde_como_uno_inexistente(self):
        """#1929: origen o destino de otra empresa, para admin y superusuario (que no
        pasan por la revisión de sucursal) y con origen propio y destino ajeno: el
        mismo ``400`` por campo que un id que no existe, sin escribir nada."""
        from inventarios.models import Almacen

        otra = Empresa.objects.create(codigo="tr-1929-b", razon_social="Otra 1929 SA")
        matriz_b = Sucursal.objects.create(empresa=otra, codigo="MB9", nombre="Matriz B")
        ajeno = Almacen.objects.create(codigo="AJ", nombre="Ajeno", empresa=otra, sucursal=matriz_b)
        inexistente = Almacen.objects.order_by("-pk").values_list("pk", flat=True).first() + 1000
        antes = self._escrito()
        usuarios = (
            self._usuario("admin-1929", is_admin_empresa=True),
            self._usuario("super-1929", is_superuser=True),
            self._usuario("codigo-1929", self.CODIGO),
        )
        for user in usuarios:
            for campo in ("almacen_origen", "almacen_destino"):
                respuestas = {}
                for caso, almacen in (("ajeno", ajeno.pk), ("inexistente", inexistente)):
                    body = {**self._body(), campo: almacen}
                    respuestas[caso] = _api_de(user).post(self.URL, body, format="json")
                with self.subTest(user=user.username, campo=campo):
                    self.assertEqual(respuestas["ajeno"].status_code, 400, respuestas["ajeno"].content)
                    self.assertEqual(list(respuestas["ajeno"].json()), [campo])
                    self.assertEqual(
                        respuestas["ajeno"].json()[campo][0].replace(str(ajeno.pk), "X"),
                        respuestas["inexistente"].json()[campo][0].replace(str(inexistente), "X"),
                    )
        self.assertEqual(self._escrito(), antes)

    def test_almacen_sin_empresa_se_sigue_aceptando(self):
        """#1929 deja abierta la pregunta de negocio de los almacenes sin empresa (#112):
        mientras tanto el alta los acepta como antes."""
        from inventarios.models import Almacen

        sin_empresa = Almacen.objects.create(codigo="SE", nombre="Sin empresa", permite_entrada=True)
        body = {**self._body(), "almacen_destino": sin_empresa.pk}
        resp = _api_de(self._usuario("sin-emp", is_admin_empresa=True)).post(self.URL, body, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)

    def test_el_codigo_del_alta_no_abre_el_listado_ni_revertir(self):
        """``C-CONFIGURACION`` es sólo el del alta: listar sigue pidiendo ``R-CONFIGURACION``
        y revertir ``WMS-CANCELAR`` (o Mesa de Control), como antes."""
        api = _api_de(self._usuario("solo-alta", self.CODIGO))
        resp = api.post(self.URL, self._body(), format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(api.get(self.URL).status_code, 403)
        revertir = api.post(f"{self.URL}{resp.json()['id']}/revertir/", {"motivo": "Prueba #1821"}, format="json")
        self.assertEqual(revertir.status_code, 403, revertir.content)


class TransferenciaPiezasEnterasProductoTerminadoTests(TestCase):
    """#1858 y #1860: en el alta manual de TR, un renglón de producto terminado (el
    ``producto`` del renglón o el de su ``producto_variante``, con ``tipo.codigo`` PT) sólo
    acepta piezas enteras, como surtido y embarque (#1814): 400 en
    ``transferencia_detalle[i].cantidad`` y no se mueve nada. Antes respondía 201 y la
    existencia quedaba con ``cantidad`` fraccionaria y ``stock`` truncado. Materia prima,
    los demás tipos y los productos sin tipo siguen aceptando fracciones (metro o kilo)."""

    URL = "/api/v1/wms/transferencias/"
    MENSAJE = "Solo se aceptan piezas enteras."

    @classmethod
    def setUpTestData(cls):
        from catalogo.models import Color, ProductoVariante, Talla
        from inventarios.models import Almacen, Existencia, Ubicacion
        from nucleo.models import SerieFolio

        cls.empresa = Empresa.objects.create(codigo="tr-pza", razon_social="TR Piezas SA")
        cls.sucursal = Sucursal.objects.create(empresa=cls.empresa, codigo="MTZ", nombre="Matriz")
        cls.admin = Usuario.objects.create(
            username="tr-pza-admin", email="tr-pza-admin@example.com",
            empresa=cls.empresa, sucursal_default=cls.sucursal, is_admin_empresa=True,
        )
        SerieFolio.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, tipo_documento="Transferencia", serie="A", prefijo="TR",
        )
        kw = dict(empresa=cls.empresa, sucursal=cls.sucursal, permite_salida=True, permite_entrada=True)
        cls.origen = Almacen.objects.create(codigo="ALM-00", nombre="Producto terminado", **kw)
        cls.destino = Almacen.objects.create(codigo="APT", nombre="Apartados", **kw)
        cls.ubicacion_destino = Ubicacion.objects.create(almacen=cls.destino, pasillo="D1")
        color = Color.objects.create(nombre="MARINO TR-PZA", codigo="MAR", codigo_hex="#000080")
        materia_prima = TipoProducto.objects.get_or_create(codigo="MP", defaults={"nombre": "Materia prima"})[0]
        cls.playera = Producto.objects.create(
            tipo=_tipo_producto(), empresa=cls.empresa, nombre="Playera", codigo="TPZA"
        )
        cls.playera_m = ProductoVariante.objects.create(
            producto=cls.playera, empresa=cls.empresa, color=color, talla=Talla.objects.create(nombre="M-TR-PZA"),
            sku="TPZA-MAR-M", precio_base=Decimal("100"),
        )
        cls.tela = Producto.objects.create(tipo=materia_prima, empresa=cls.empresa, nombre="Tela", codigo="TELA")
        # Materia prima por color y sin talla (el onboarding de variante sólo exige talla en PT).
        cls.tela_marino = ProductoVariante.objects.create(
            producto=cls.tela, empresa=cls.empresa, color=color, sku="TELA-MAR", precio_base=Decimal("50"),
        )
        cls.hilo_sin_tipo = Producto.objects.create(empresa=cls.empresa, nombre="Hilo", codigo="HILO")
        for campo, articulo in (
            ("producto", cls.playera), ("producto_variante", cls.playera_m), ("producto", cls.tela),
            ("producto_variante", cls.tela_marino), ("producto", cls.hilo_sin_tipo),
        ):
            Existencia.objects.create(almacen=cls.origen, stock=100, cantidad=Decimal("100"), **{campo: articulo})

    def _post(self, *renglones):
        return _api_de(self.admin).post(self.URL, {
            "almacen_origen": self.origen.pk, "almacen_destino": self.destino.pk,
            "transferencia_detalle": list(renglones),
        }, format="json")

    def _escrito(self):
        from inventarios.models import Existencia, MovimientoInventario
        from wms.models import Transferencia, TransferenciaDetalle

        return (
            [Transferencia.objects.count(), TransferenciaDetalle.objects.count(), MovimientoInventario.objects.count()],
            list(Existencia.objects.filter(almacen__in=(self.origen, self.destino)).order_by("pk")
                 .values_list("pk", "cantidad", "stock")),
        )

    def _saldo(self, almacen, **articulo):
        """``(cantidad, stock)`` del artículo en el almacén (``None`` si no hay fila)."""
        from inventarios.models import Existencia

        return Existencia.objects.filter(almacen=almacen, **articulo).values_list("cantidad", "stock").first()

    def test_prenda_con_fraccion_responde_400_en_el_renglon_y_no_mueve_nada(self):
        antes = self._escrito()
        for renglon in (
            {"producto_variante": self.playera_m.pk, "cantidad": "0.5"},
            {"producto": self.playera.pk, "cantidad": "1.5"},
            {"producto_variante": self.playera_m.pk, "cantidad": "2.0001"},
        ):
            with self.subTest(renglon=renglon):
                resp = self._post(renglon)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(resp.json(), {"transferencia_detalle": {"0": {"cantidad": [self.MENSAJE]}}})
        self.assertEqual(self._escrito(), antes)

    def test_prenda_con_piezas_enteras_se_traspasa(self):
        # Un entero con decimales en cero sigue siendo entero.
        for renglon in (
            {"producto_variante": self.playera_m.pk, "cantidad": "2"},
            {"producto_variante": self.playera_m.pk, "cantidad": "2.0000"},
            {"producto": self.playera.pk, "cantidad": 3},
        ):
            with self.subTest(renglon=renglon):
                self.assertEqual(self._post(renglon).status_code, 201)
        self.assertEqual(self._saldo(self.origen, producto_variante=self.playera_m), (Decimal("96"), 96))
        self.assertEqual(self._saldo(self.destino, producto_variante=self.playera_m), (Decimal("4"), 4))
        self.assertEqual(self._saldo(self.destino, producto=self.playera), (Decimal("3"), 3))

    def test_materia_prima_y_sin_tipo_siguen_aceptando_fracciones(self):
        for articulo in (
            {"producto": self.tela}, {"producto_variante": self.tela_marino}, {"producto": self.hilo_sin_tipo},
        ):
            campo, valor = next(iter(articulo.items()))
            with self.subTest(articulo=valor):
                resp = self._post({campo: valor.pk, "cantidad": "0.5"})
                self.assertEqual(resp.status_code, 201, resp.content)
                self.assertEqual(self._saldo(self.origen, **articulo), (Decimal("99.5"), 99))
                self.assertEqual(self._saldo(self.destino, **articulo), (Decimal("0.5"), 0))

    def test_renglones_mezclados_solo_marcan_las_prendas_con_fraccion_y_no_guardan_nada(self):
        antes = self._escrito()
        resp = self._post(
            {"producto": self.tela.pk, "cantidad": "0.5"},
            {"producto_variante": self.playera_m.pk, "cantidad": "2"},
            {"producto_variante": self.playera_m.pk, "cantidad": "0.5"},
            {"producto_variante": self.tela_marino.pk, "cantidad": "1.25"},
            {"producto": self.playera.pk, "cantidad": "1.75"},
            {"producto": self.hilo_sin_tipo.pk, "cantidad": "0.3"},
        )
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"transferencia_detalle": {
            "2": {"cantidad": [self.MENSAJE]}, "4": {"cantidad": [self.MENSAJE]},
        }})
        self.assertEqual(self._escrito(), antes)

    def test_la_muestra_va_por_el_tipo_de_su_producto_base(self):
        """La TR mueve la existencia de la muestra (``variante_produccion`` manda en la llave
        de existencia), así que cuenta el tipo de su ``producto_base`` aunque el renglón
        traiga otro ``producto`` o ``producto_variante``. Sin producto base, el del renglón."""
        from catalogo.models import Color, VarianteProductoProduccion
        from inventarios.models import Existencia

        color = Color.objects.create(nombre="ROJO TR-PZA", codigo="ROJ", codigo_hex="#FF0000")
        muestra_pt = VarianteProductoProduccion.objects.create(
            empresa=self.empresa, nombre="Muestra PT", sku="TPZA-MUE-PT", color=color, producto_base=self.playera,
        )
        muestra_sin_base = VarianteProductoProduccion.objects.create(
            empresa=self.empresa, nombre="Muestra sin base", sku="TPZA-MUE-0", color=color,
        )
        for muestra in (muestra_pt, muestra_sin_base):
            Existencia.objects.create(almacen=self.origen, stock=10, cantidad=Decimal("10"), variante_produccion=muestra)
        antes = self._escrito()
        for renglon in (
            {"variante_produccion": muestra_pt.pk, "producto": self.tela.pk, "cantidad": "0.5"},
            {"variante_produccion": muestra_pt.pk, "producto_variante": self.tela_marino.pk, "cantidad": "0.5"},
            {"variante_produccion": muestra_sin_base.pk, "producto": self.playera.pk, "cantidad": "0.5"},
        ):
            with self.subTest(renglon=renglon):
                resp = self._post(renglon)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(resp.json(), {"transferencia_detalle": {"0": {"cantidad": [self.MENSAJE]}}})
        self.assertEqual(self._escrito(), antes)
        resp = self._post({"variante_produccion": muestra_pt.pk, "producto": self.playera.pk, "cantidad": "2"})
        self.assertEqual(resp.status_code, 201, resp.content)
        resp = self._post({"variante_produccion": muestra_sin_base.pk, "producto": self.tela.pk, "cantidad": "0.5"})
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(self._saldo(self.origen, variante_produccion=muestra_pt), (Decimal("8"), 8))
        self.assertEqual(self._saldo(self.origen, variante_produccion=muestra_sin_base), (Decimal("9.5"), 9))

    def test_la_fraccion_y_la_ubicacion_ajena_salen_en_la_misma_respuesta(self):
        antes = self._escrito()
        resp = self._post(
            {"producto": self.tela.pk, "cantidad": "1", "ubicacion_origen": self.ubicacion_destino.pk},
            {"producto_variante": self.playera_m.pk, "cantidad": "0.5", "ubicacion_destino": self.ubicacion_destino.pk},
        )
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"transferencia_detalle": {
            "0": {"ubicacion_origen": ["La ubicación no pertenece al almacén de origen."]},
            "1": {"cantidad": [self.MENSAJE]},
        }})
        self.assertEqual(self._escrito(), antes)

    def test_los_tipos_salen_en_una_consulta_sin_importar_los_renglones(self):
        """Los tipos de todos los renglones se leen en una sola consulta, y en ninguna si
        todas las cantidades son enteras: el costo de la regla no crece con los renglones."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        articulos = (
            {"producto": self.tela.pk}, {"producto_variante": self.tela_marino.pk}, {"producto": self.hilo_sin_tipo.pk},
        )

        def consultas(cantidad, renglones):
            with CaptureQueriesContext(connection) as ctx:
                resp = self._post(*[{**articulos[i % len(articulos)], "cantidad": cantidad} for i in range(renglones)])
            self.assertEqual(resp.status_code, 201, resp.content)
            return len(ctx.captured_queries), sum('"tipo_producto"' in q["sql"] for q in ctx.captured_queries)

        consultas("1", len(articulos))  # calienta: filas destino y lo que se lee una vez por proceso
        for renglones in (1, 9):
            with self.subTest(renglones=renglones):
                total_enteras, tipos_enteras = consultas("1", renglones)
                total_fracciones, tipos_fracciones = consultas("0.5", renglones)
                self.assertEqual((tipos_enteras, tipos_fracciones), (0, 1))
                self.assertEqual(total_fracciones, total_enteras + 1)

    def test_la_reversa_de_una_tr_historica_con_fraccion_sigue_valiendo(self):
        """Las TR de prendas con fracción que ya existen (antes de #1858) se pueden revertir:
        la reversa la arma el servidor con las cantidades de la original, sin este serializer."""
        from wms.models import Transferencia
        from wms.services.transferencia_service import TransferenciaService

        historica = TransferenciaService.handle_store({
            "almacen_origen": self.origen, "almacen_destino": self.destino,
            "transferencia_detalle": [{"producto_variante": self.playera_m, "cantidad": Decimal("0.5")}],
        }, self.admin)
        resp = _api_de(self.admin).post(f"{self.URL}{historica.pk}/revertir/", {"motivo": "Prueba #1858"}, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        historica.refresh_from_db()
        self.assertEqual(historica.status, Transferencia.TransferenciaStatus.CANCELADA)
        self.assertEqual(self._saldo(self.origen, producto_variante=self.playera_m), (Decimal("100"), 100))
        self.assertEqual(self._saldo(self.destino, producto_variante=self.playera_m), (Decimal("0"), 0))


class HotfixGoLivePickingConcurrenciaTests(TransactionTestCase):
    """Hotfix go-live con dos conexiones a Postgres (un hilo cada una), como
    ``IdempotencyKeyConcurrenciaEC1031Tests``: el hilo ``A`` se detiene dentro de su
    alta de picking (pedido bloqueado, sin confirmar) y entonces llega ``B``.

    - Misma ``Idempotency-Key``: ``B`` espera a ``A`` y repite su respuesta.
    - Sin clave y entre los dos más de lo programado: ``B`` espera el lock del pedido,
      ve lo que surtió ``A`` y responde 400 (sin sobre-surtido).
    - Sin clave y dentro de lo programado: dos pickings con folios distintos.

    Todas las esperas tienen tope (``ESPERA``) y ``A`` se suelta siempre en ``finally``."""

    serialized_rollback = True
    ESPERA = 10
    PAUSA = 0.6
    URL = "/api/v1/wms/pickings/"

    def _fixture_teardown(self):
        super()._fixture_teardown()
        for alias in self._databases_names(include_mirrors=False):
            contenido = getattr(connections[alias], "_test_serialized_contents", None)
            if contenido:
                connections[alias].creation.deserialize_db_from_string(contenido)

    def setUp(self):
        super().setUp()
        from catalogo.models import Talla
        from inventarios.models import Almacen, Existencia
        from nucleo.models import Moneda, SerieFolio
        from terceros.models import Cliente
        from ventas.models import Pedido, PedidoDetalle, PedidoDetalleTalla

        self.empresa = Empresa.objects.create(codigo="hf-conc", razon_social="HF Concurrencia SA")
        sucursal = Sucursal.objects.create(empresa=self.empresa, codigo="MTZ", nombre="Matriz")
        self.usuario = Usuario.objects.create(
            username="hf-conc@example.com", email="hf-conc@example.com", empresa=self.empresa,
            sucursal_default=sucursal, is_admin_empresa=True,
        )
        for tipo, prefijo in (("Picking", "PK"), ("Transferencia", "TR")):
            SerieFolio.objects.create(
                empresa=self.empresa, sucursal=sucursal, tipo_documento=tipo, serie="A", prefijo=prefijo,
            )
        kw = dict(empresa=self.empresa, sucursal=sucursal, permite_salida=True, permite_entrada=True)
        self.origen = Almacen.objects.create(codigo="PT", nombre="Terminado", **kw)
        self.destino = Almacen.objects.create(codigo="APA", nombre="Apartados", **kw)
        producto = Producto.objects.create(
            tipo=_tipo_producto(), empresa=self.empresa, nombre="Playera", codigo="HFCON"
        )
        Existencia.objects.create(producto=producto, almacen=self.origen, stock=20, cantidad=Decimal("20"))
        self.pedido = Pedido.objects.create(
            empresa=self.empresa, sucursal=sucursal,
            cliente=Cliente.objects.create(empresa=self.empresa, nombre="Cliente"),
            moneda=Moneda.objects.create(codigo_iso="MXN", nombre="Peso"), folio="P-HF-CONC", estatus=3,
            persona_pagos="Pagos", correo_facturas="hf-conc@example.com", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
            programacion_conf={"programaciones": [{"destino": "APARTADO", "cantidad": 4}]},
        )
        self.talla = PedidoDetalleTalla.objects.create(
            pedido_detalle=PedidoDetalle.objects.create(pedido=self.pedido, producto=producto),
            talla=Talla.objects.create(nombre="HF-M"), cantidad=8,
        )

    def _body(self):
        return {
            "pedido": self.pedido.pk, "almacen": self.origen.pk, "almacen_destino": self.destino.pk,
            "operador": self.usuario.pk, "programacion_destino": "APARTADO",
            "picking_detalle": [{"pedido_detalle_talla": self.talla.pk, "cantidad_asignada": "3"}],
        }

    def _en_hilo(self, nombre, resultados, clave):
        import threading
        import time

        from django.db import connection

        def correr():
            try:
                api = APIClient()
                api.force_authenticate(self.usuario)
                headers = {"Idempotency-Key": clave} if clave else {}
                resultados[nombre] = api.post(self.URL, self._body(), format="json", headers=headers)
                resultados[f"{nombre}_fin"] = time.perf_counter()
            finally:
                connection.close()

        hilo = threading.Thread(target=correr, name=nombre, daemon=True)
        hilo.start()
        return hilo

    def _carrera(self, clave_a=None, clave_b=None):
        """``A`` se detiene tras validar el tope, con el pedido bloqueado y sin confirmar."""
        import threading
        import time

        from wms.services import picking_service

        original = picking_service.validar_tope_programado
        dentro, soltar, momentos, resultados = threading.Event(), threading.Event(), {}, {}

        def envuelto(*args, **kwargs):
            original(*args, **kwargs)
            if threading.current_thread().name == "A":
                dentro.set()
                soltar.wait(self.ESPERA)
                momentos["liberado"] = time.perf_counter()

        with patch.object(picking_service, "validar_tope_programado", envuelto):
            a = self._en_hilo("A", resultados, clave_a)
            b = None
            try:
                self.assertTrue(dentro.wait(self.ESPERA), "A no llegó a su alta.")
                b = self._en_hilo("B", resultados, clave_b)
                time.sleep(self.PAUSA)  # B ya espera la reserva de la clave o el lock del pedido
            finally:
                soltar.set()
                a.join(self.ESPERA)
                if b is not None:
                    b.join(self.ESPERA)
        self.assertFalse(a.is_alive() or (b is not None and b.is_alive()), "Un hilo no terminó.")
        return resultados, momentos

    def test_misma_clave_al_mismo_tiempo_un_solo_picking(self):
        import uuid

        from wms.models import Picking, Transferencia

        clave = str(uuid.uuid4())
        resultados, momentos = self._carrera(clave, clave)

        a, b = resultados["A"], resultados["B"]
        self.assertEqual((a.status_code, b.status_code), (201, 201), (a.content, b.content))
        self.assertEqual((b.json()["id"], b.json()["folio"]), (a.json()["id"], a.json()["folio"]))
        self.assertGreater(resultados["B_fin"], momentos["liberado"])  # B esperó a A
        self.assertEqual(Picking.objects.filter(pedido=self.pedido).count(), 1)
        self.assertEqual(Transferencia.objects.filter(empresa=self.empresa).count(), 1)

    def test_sin_clave_al_mismo_tiempo_no_surten_mas_de_lo_programado(self):
        from wms.models import Picking

        resultados, momentos = self._carrera()

        a, b = resultados["A"], resultados["B"]
        self.assertEqual((a.status_code, b.status_code), (201, 400), (a.content, b.content))
        self.assertIn("ya se surtieron 3 y este picking trae 3 (quedan 1)", b.json()["picking_detalle"])
        self.assertGreater(resultados["B_fin"], momentos["liberado"])  # B esperó el lock del pedido
        self.assertEqual(Picking.objects.filter(pedido=self.pedido).count(), 1)

    def test_dos_parcialidades_al_mismo_tiempo_con_folios_distintos(self):
        from ventas.models import Pedido
        from wms.models import Picking, Transferencia

        Pedido.objects.filter(pk=self.pedido.pk).update(
            programacion_conf={"programaciones": [{"destino": "APARTADO", "cantidad": 8}]}
        )
        resultados, _momentos = self._carrera()

        a, b = resultados["A"], resultados["B"]
        self.assertEqual((a.status_code, b.status_code), (201, 201), (a.content, b.content))
        folios = set(Picking.objects.filter(pedido=self.pedido).values_list("folio", flat=True))
        self.assertEqual(folios, {a.json()["folio"], b.json()["folio"]})
        self.assertEqual(len(folios), 2)
        trs = list(Transferencia.objects.filter(empresa=self.empresa).values_list("folio", flat=True))
        self.assertEqual(len(set(trs)), 2)


class ProgramarSinExistenciaTests(_OnboardingsEC987Fixture):
    """Programar exige existencia real en ALM-00 (regla de Mesa de Control), igual que el
    picking. El catálogo oficial aún no tiene inventario inicial.

    Sin existencia, ``PATCH /programar/`` responde 400 con los SKU que faltan y no escribe
    nada: ni la programación ni existencias, movimientos, reservas o documentos de WMS.
    Una carga inicial real (``operaciones/ajuste/`` con ``CARGA_INICIAL``) habilita
    programar y surtir lo cargado, y nada más."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from catalogo.models import Color, ProductoVariante, Talla
        from inventarios.models import Almacen

        cls.alm00 = Almacen.objects.create(
            empresa=cls.empresa, sucursal=cls.sucursal, codigo="ALM-00", nombre="PRODUCTO TERMINADO",
            permite_salida=True, permite_entrada=True,
        )
        producto = Producto.objects.create(
            tipo=_tipo_producto(), empresa=cls.empresa, nombre="Camisa oficial", codigo="CAOF",
        )
        cls.variante = ProductoVariante.objects.create(
            producto=producto, empresa=cls.empresa, talla=Talla.objects.create(nombre="XCH"),
            color=Color.objects.create(nombre="NEGRO OFICIAL", codigo="NEG", codigo_hex="#000000"),
            sku="CAOF-NEG-XCH", precio_base=Decimal("1"),
        )

    def _pedido_sin_existencia(self, folio, programaciones=()):
        """Pedido confirmado con 10 piezas de ``self.variante``, que no tiene existencia."""
        from django.utils import timezone

        from ventas.models import PedidoDetalle, PedidoDetalleTalla

        pedido = self._pedido_copia(folio, fecha_confirmacion=timezone.now(), programacion_conf={
            "programaciones": [{"destino": destino, "cantidad": cantidad} for destino, cantidad in programaciones],
        })
        talla = PedidoDetalleTalla.objects.create(
            pedido_detalle=PedidoDetalle.objects.create(pedido=pedido, producto=self.variante.producto),
            talla=self.variante.talla, variante=self.variante, cantidad=10,
        )
        return pedido, talla

    @staticmethod
    def _huella():
        """Lo que programar no toca: existencias (filas y piezas), movimientos, reservas y WMS."""
        from django.db.models import Sum

        from inventarios.models import Existencia, MovimientoInventario, inventario_reservas
        from wms.models import Packing, Picking, Transferencia

        return (
            Existencia.objects.count(), Existencia.objects.aggregate(s=Sum("cantidad"))["s"],
            MovimientoInventario.objects.count(), inventario_reservas.objects.count(),
            Picking.objects.count(), Transferencia.objects.count(), Packing.objects.count(),
        )

    def test_programar_sin_existencia_se_rechaza_sin_escribir(self):
        pedido, talla = self._pedido_sin_existencia("P-PSE-1")
        url = f"/api/v1/ventas/pedidos/{pedido.pk}/programar/"
        antes = self._huella()

        (renglon,) = self._get_ok(url)["renglones"]
        self.assertEqual(
            (renglon["variante_id"], renglon["stock_disponible"], renglon["faltante"]), (self.variante.pk, 0, 10)
        )
        resp = self.api.patch(url, {"programaciones": [{"destino": "APARTADO", "cantidad": 10}]}, format="json")

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json()["programaciones"], (
            "Sin existencia suficiente en ALM-00 para programar. APARTADO: programas 10 pzs por surtir y "
            "solo hay existencia para 0. Faltan: CAOF-NEG-XCH (XCH) 10 pzs."
        ))
        self.assertEqual(resp.json()["existencias"], [{
            "pedido_detalle_talla_id": talla.pk, "pedido_detalle_id": talla.pedido_detalle_id,
            "sku": "CAOF-NEG-XCH", "producto": "Camisa oficial", "talla": "XCH",
            "requerido": 10, "disponible": 0, "faltante": 10,
        }])
        pedido.refresh_from_db()
        self.assertEqual(pedido.programacion_conf, {"programaciones": []})
        self.assertEqual(self._huella(), antes)

    def test_carga_inicial_habilita_programar_y_surtir_lo_cargado(self):
        """Entrada real por conteo de 6 de las 10 piezas: se programan 6, no 7, y el
        picking surte esas 6. Programar no crea reservas."""
        from inventarios.models import Existencia, inventario_reservas

        pedido, talla = self._pedido_sin_existencia("P-PSE-3")
        url = f"/api/v1/ventas/pedidos/{pedido.pk}/programar/"
        resp = self.api.post("/api/v1/inventarios/operaciones/ajuste/", {
            "almacen": self.alm00.pk, "motivo": "Conteo inicial", "motivo_clave": "CARGA_INICIAL",
            "items": [{"producto": self.variante.producto_id, "producto_variante": self.variante.pk, "cantidad": "6"}],
        }, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)

        (renglon,) = self._get_ok(url)["renglones"]
        self.assertEqual((renglon["stock_disponible"], renglon["faltante"]), (6, 4))
        resp = self.api.patch(url, {"programaciones": [{"destino": "APARTADO", "cantidad": 7}]}, format="json")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(
            [(e["requerido"], e["disponible"], e["faltante"]) for e in resp.json()["existencias"]], [(10, 6, 4)]
        )
        reservas = inventario_reservas.objects.count()
        resp = self.api.patch(url, {"programaciones": [{"destino": "APARTADO", "cantidad": 6}]}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(inventario_reservas.objects.count(), reservas)

        resp = self.api.post(self.PICKINGS, {
            "pedido": pedido.pk, "almacen": self.alm00.pk, "almacen_destino": self.destino.pk,
            "operador": self.usuario.pk, "programacion_destino": "APARTADO",
            "picking_detalle": [{"pedido_detalle_talla": talla.pk, "cantidad_asignada": "6"}],
        }, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(Existencia.objects.get(almacen=self.alm00, producto_variante=self.variante).cantidad, 0)

    def test_picking_sin_existencia_en_alm00_se_rechaza_sin_escribir(self):
        pedido, talla = self._pedido_sin_existencia("P-PSE-2", programaciones=[("APARTADO", 10)])
        antes = self._huella()

        resp = self.api.post(self.PICKINGS, {
            "pedido": pedido.pk, "almacen": self.alm00.pk, "almacen_destino": self.destino.pk,
            "operador": self.usuario.pk, "programacion_destino": "APARTADO",
            "picking_detalle": [{"pedido_detalle_talla": talla.pk, "cantidad_asignada": "1"}],
        }, format="json")

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("excede la existencia disponible en el almacén origen", str(resp.json()))
        self.assertEqual(self._huella(), antes)


class OnboardingPickingSkuBaseTests(TestCase):
    """EC-1093: ``picking_detalle[].sku_base`` del onboarding es el SKU de modelo/color
    de la VARIANTE que se surte (``catalogo.codigos.sku_base_variante``): concuerda con
    ``producto_variante_sku`` y ``color_nombre`` de la fila aunque el renglón del pedido
    tenga otro color. ``producto.codigo + color.codigo`` en el catálogo interno, prefijo
    del SKU de la variante en el oficial de Proscai, ``None`` si no se puede armar."""

    URL = "/api/v1/wms/pickings/onboarding/"

    @classmethod
    def setUpTestData(cls):
        from catalogo.models import Color

        PickingGeneraTransferenciaTests.setUpTestData.__func__(cls)
        # El renglón base (``PL01`` sin color ni variante) es un caso que no se puede armar.
        cls.sin_variante = cls.talla_row
        cls.marino = Color.objects.create(nombre="Marino", codigo="703", codigo_hex="#000080")
        cls.rojo = Color.objects.create(nombre="Rojo", codigo="300", codigo_hex="#FF0000")
        cls.sin_codigo = Color.objects.create(nombre="Sin código", codigo="", codigo_hex="#FFFFFF")

    @classmethod
    def _renglon(cls, producto, color_linea, skus, color_variante=None, **extra):
        """Renglón del pedido con color ``color_linea`` y una talla por SKU; cada talla
        con su variante del color ``color_variante`` (por omisión, el del renglón)."""
        from catalogo.models import ProductoVariante, Talla
        from ventas.models import PedidoDetalle, PedidoDetalleTalla

        detalle = PedidoDetalle.objects.create(pedido=cls.pedido, producto=producto, color=color_linea, **extra)
        filas = []
        for sku in skus:
            talla = Talla.objects.create(nombre=f"T-{sku}")
            variante = ProductoVariante.objects.create(
                producto=producto, empresa=cls.empresa, color=color_variante or color_linea, talla=talla,
                sku=sku, precio_base=1,
            )
            filas.append(PedidoDetalleTalla.objects.create(
                pedido_detalle=detalle, talla=talla, cantidad=1, variante=variante,
            ))
        return filas

    def _oficial(self, cod_proscai):
        return Producto.objects.create(
            tipo=_tipo_producto(), empresa=self.empresa, nombre=f"Camisola {cod_proscai}", cod_proscai=cod_proscai,
        )

    def setUp(self):
        self.api = APIClient()
        self.api.force_authenticate(self.usuario)

    def _get(self):
        resp = self.api.get(f"{self.URL}?pedido={self.pedido.pk}&almacen_origen={self.origen.pk}&vista=detalle")
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp

    def _filas(self):
        filas = self._get().json()["picking_detalle"]
        for fila in filas:
            self.assertIn("sku_base", fila)
        return {f["pedido_detalle_talla"]: f for f in filas}

    def test_interno_proscai_y_no_armable(self):
        interno = self._renglon(self.producto, self.marino, ["PL01703M"])[0]
        # ``204`` es el código propio del color; el SKU oficial trae ``ARE``.
        proscai = self._renglon(self._oficial("B00066"), self.marino, ["B00066ARE2XC", "B00066ARECH"])
        diagonal = self._renglon(self._oficial("B00067"), self.marino, ["B00067M/R2XC"])[0]
        ajeno = self._renglon(self._oficial("B00068"), self.marino, ["X00001ARECH"])[0]
        sin_talla = self._renglon(self._oficial("B00069"), self.marino, ["B00069ARE"])[0]
        color_sin_codigo = self._renglon(self.producto, self.sin_codigo, ["PL01M"])[0]

        filas = self._filas()
        self.assertEqual(filas[interno.pk]["sku_base"], "PL01703")
        self.assertEqual({filas[t.pk]["sku_base"] for t in proscai}, {"B00066ARE"})
        self.assertEqual(filas[diagonal.pk]["sku_base"], "B00067M/R")
        for talla in (ajeno, sin_talla, color_sin_codigo, self.sin_variante):
            self.assertIsNone(filas[talla.pk]["sku_base"], talla)

    def test_muestra_es_none(self):
        from ventas.models import PedidoDetalle, PedidoDetalleTalla
        from catalogo.models import Talla

        muestra = PedidoDetalleTalla.objects.create(
            pedido_detalle=PedidoDetalle.objects.create(
                pedido=self.pedido, color=self.marino, producto_nombre_externo="Muestra bordada",
            ),
            talla=Talla.objects.create(nombre="MU"), cantidad=1,
        )
        self.assertIsNone(self._filas()[muestra.pk]["sku_base"])

    def test_sigue_a_la_variante_si_el_color_del_renglon_difiere(self):
        """Renglón Marino con tallas cuya variante es Roja: ``sku_base`` sale del color de
        la variante, igual que ``producto_variante_sku`` y ``color_nombre`` de la fila."""
        interno = self._renglon(self.producto, self.marino, ["PL01300M"], color_variante=self.rojo)[0]
        # Proscai: dos tallas del mismo renglón con variantes de colores distintos; por
        # renglón daría ``None`` (prefijos mezclados), por variante cada una el suyo.
        mezclado = self._renglon(self._oficial("B00070"), self.marino, ["B00070ARE2XC"], color_variante=self.rojo)[0]
        from ventas.models import PedidoDetalleTalla
        from catalogo.models import ProductoVariante, Talla

        otra_talla = Talla.objects.create(nombre="T-B00070BLACH")
        otra = PedidoDetalleTalla.objects.create(
            pedido_detalle=mezclado.pedido_detalle, talla=otra_talla, cantidad=1,
            variante=ProductoVariante.objects.create(
                producto=mezclado.pedido_detalle.producto, empresa=self.empresa, color=self.marino,
                talla=otra_talla, sku="B00070BLACH", precio_base=1,
            ),
        )

        filas = self._filas()
        fila = filas[interno.pk]
        self.assertEqual(
            (fila["sku_base"], fila["producto_variante_sku"], fila["color_nombre"]), ("PL01300", "PL01300M", "Rojo"),
        )
        self.assertTrue(fila["producto_variante_sku"].startswith(fila["sku_base"]))
        for talla, esperado, color in ((mezclado, "B00070ARE", "Rojo"), (otra, "B00070BLA", "Marino")):
            fila = filas[talla.pk]
            self.assertEqual((fila["sku_base"], fila["color_nombre"]), (esperado, color))
            self.assertTrue(fila["producto_variante_sku"].startswith(fila["sku_base"]))

    def test_no_suma_consultas_por_renglon(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        self._renglon(self.producto, self.marino, ["PL01703M"])
        self._renglon(self._oficial("B00071"), self.marino, ["B00071ARE2XC"])
        with CaptureQueriesContext(connection) as pocos:
            self._get()
        self._renglon(self.producto, self.rojo, ["PL01300G", "PL01300XG"])
        self._renglon(self._oficial("B00072"), self.marino, ["B00072BLA2XC", "B00072BLACH"], color_variante=self.rojo)
        self._renglon(self._oficial("B00073"), self.marino, ["B00073M/R2XC"])
        with CaptureQueriesContext(connection) as muchos:
            resp = self._get()
        self.assertEqual(len(resp.json()["picking_detalle"]), 1 + 2 + 5)
        self.assertEqual(len(muchos), len(pocos))


class OnboardingPedidosPickingSelectorTests(TestCase):
    """EC-1096: ``pickings/onboarding/pedidos/``. Los pedidos por surtir del onboarding de
    picking (``pedidos_por_surtir_q``) sin su tope de 50, con ``q``, ``limit``/``offset``
    e ``ids`` y la fila ligera; el ``onboarding/`` (tope y ``pedidos_truncado``) no cambia."""

    URL = "/api/v1/wms/pickings/onboarding/pedidos/"
    ONB = "/api/v1/wms/pickings/onboarding/"

    @classmethod
    def setUpTestData(cls):
        from catalogo.models import Talla
        from inventarios.models import Almacen
        from nucleo.models import Moneda

        cls.empresa = Empresa.objects.create(codigo="ec1096", razon_social="EC1096 SA")
        cls.otra = Empresa.objects.create(codigo="ec1096b", razon_social="EC1096 B SA")
        cls.mty = Sucursal.objects.create(empresa=cls.empresa, codigo="MTY", nombre="Monterrey")
        cls.slt = Sucursal.objects.create(empresa=cls.empresa, codigo="SLT", nombre="Saltillo")
        cls.suc_b = Sucursal.objects.create(empresa=cls.otra, codigo="GDL", nombre="Guadalajara")
        cls.admin = Usuario.objects.create(
            username="ec1096-admin", email="ec1096-admin@x.test", empresa=cls.empresa, sucursal_default=cls.mty,
            is_admin_empresa=True,
        )
        cls.root_b = Usuario.objects.create(
            username="ec1096-root-b", email="ec1096-root-b@x.test", empresa=cls.otra, sucursal_default=cls.suc_b,
            is_superuser=True,
        )
        cls.normal = _usuario_wms(cls.empresa, cls.mty, "1096-normal", "C-WMS-PICKING")
        cls.solo_packing = _usuario_wms(cls.empresa, cls.mty, "1096-packing", "C-WMS-PACKING")
        cls.moneda = Moneda.objects.create(codigo_iso="MXN", nombre="Peso")
        cls.talla = Talla.objects.create(nombre="M-1096")
        cls.productos = {
            e.pk: Producto.objects.create(tipo=_tipo_producto(), empresa=e, nombre=f"Playera {e.codigo}", codigo=codigo)
            for e, codigo in ((cls.empresa, "Q1096"), (cls.otra, "Q1097"))
        }
        cls.almacen = Almacen.objects.create(
            empresa=cls.empresa, sucursal=cls.mty, codigo="EMB", nombre="EMBARQUE", permite_entrada=True,
        )

    def _pedido(self, sucursal=None, folio=None, cantidad=5, muestra=False, **campos):
        """Pedido autorizado, programado a EMBARQUE, con ``cantidad`` piezas surtibles
        pendientes; ``campos`` sin pasar por ``save()``."""
        from terceros.models import Cliente
        from ventas.models import Pedido, PedidoDetalle, PedidoDetalleTalla

        sucursal = sucursal or self.mty
        pedido = Pedido.objects.create(
            empresa=sucursal.empresa, sucursal=sucursal, estatus=3,
            cliente=Cliente.objects.create(empresa=sucursal.empresa, nombre=f"Cliente {sucursal.codigo}"),
            moneda=self.moneda, persona_pagos="Pagos", correo_facturas="pagos@x.test", telefono_pagos="8100000000",
            forma_pago="03", metodo_pago="PUE", uso_cfdi="G03",
            programacion_conf={"programaciones": [{"destino": "EMBARQUE", "cantidad": cantidad, "comentarios": "c"}]},
        )
        detalle = PedidoDetalle.objects.create(
            pedido=pedido, **({"producto_nombre_externo": "Muestra 1096"} if muestra
                              else {"producto": self.productos[sucursal.empresa_id]}),
        )
        PedidoDetalleTalla.objects.create(pedido_detalle=detalle, talla=self.talla, cantidad=cantidad)
        Pedido.objects.filter(pk=pedido.pk).update(folio=folio or f"P-{pedido.pk}", **campos)
        return Pedido.objects.get(pk=pedido.pk)

    def _surtir_todo(self, pedido):
        """Picking vivo a EMBARQUE por todas las piezas: ya no queda nada por surtir."""
        from wms.models import Picking, PickingDetalle
        from ventas.models import PedidoDetalleTalla

        picking = Picking.objects.create(
            folio=f"PK-{pedido.pk}", empresa=pedido.empresa, sucursal=pedido.sucursal, pedido=pedido,
            operador=self.admin, usuario=self.admin, almacen=self.almacen, programacion_destino="EMBARQUE",
        )
        for talla in PedidoDetalleTalla.objects.filter(pedido_detalle__pedido=pedido):
            PickingDetalle.objects.create(
                picking=picking, pedido_detalle=talla.pedido_detalle, pedido_detalle_talla=talla,
                producto=talla.pedido_detalle.producto, cantidad_solicitada=talla.cantidad,
                cantidad_asignada=talla.cantidad, cantidad_surtida=talla.cantidad, estado="SURTIDA",
            )
        return pedido

    def _sel(self, user=None, **params):
        resp = _api_de(user or self.admin).get(self.URL, params)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def _ids(self, user=None, **params):
        return [p["id"] for p in self._sel(user, **params)["results"]]

    def _onb(self, user=None, **params):
        resp = _api_de(user or self.admin).get(self.ONB, params)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def test_mismo_conjunto_orden_y_saldo_que_el_onboarding(self):
        ok = self._pedido()
        parcial = self._pedido(cantidad=8)
        from wms.models import Picking, PickingDetalle
        from ventas.models import PedidoDetalleTalla

        talla = PedidoDetalleTalla.objects.get(pedido_detalle__pedido=parcial)
        picking = Picking.objects.create(
            folio="PK-PARCIAL", empresa=self.empresa, sucursal=self.mty, pedido=parcial, operador=self.admin,
            usuario=self.admin, almacen=self.almacen, programacion_destino="EMBARQUE",
        )
        PickingDetalle.objects.create(
            picking=picking, pedido_detalle=talla.pedido_detalle, pedido_detalle_talla=talla,
            producto=talla.pedido_detalle.producto, cantidad_solicitada=3, cantidad_asignada=3, cantidad_surtida=3,
            estado="SURTIDA",
        )
        no_elegibles = [
            self._pedido(retenido=True), self._pedido(estatus=1), self._pedido(activo=False),
            self._pedido(programacion_conf={}), self._surtir_todo(self._pedido()), self._pedido(muestra=True),
        ]
        onboarding = self._onb(pedidos_limit=500)["pedidos"]
        pagina = self._sel()
        self.assertEqual([p["id"] for p in onboarding], [parcial.pk, ok.pk])
        self.assertEqual([p["id"] for p in pagina["results"]], [parcial.pk, ok.pk])
        self.assertEqual(pagina["count"], 2)
        for viejo, fila in zip(onboarding, pagina["results"]):
            self.assertTrue(fila.pop("elegible"))
            viejo["programaciones"] = [
                {k: v for k, v in x.items() if k != "almacen_sugerido"} for x in viejo["programaciones"]
            ]
            self.assertEqual(fila, viejo)
        self.assertEqual(
            pagina["results"][0]["programaciones"],
            [{"destino": "EMBARQUE", "cantidad": 8, "comentarios": "c", "surtido": 3.0, "pendiente": 5.0}],
        )
        self.assertFalse(set(self._ids(q="P-")) & {p.pk for p in no_elegibles})

    def test_onboarding_sin_cambios_tope_y_truncado(self):
        p1, p2, p3 = self._pedido(), self._pedido(), self._pedido()
        onboarding = self._onb(pedidos_limit=2)
        self.assertEqual([p["id"] for p in onboarding["pedidos"]], [p3.pk, p2.pk])
        self.assertTrue(onboarding["pedidos_truncado"])
        self.assertEqual(self._onb(), self._onb(q="zzz", limit=1, offset=2, ids=str(p1.pk)))
        self.assertEqual(self._sel(limit=2)["count"], 3)

    def test_q_por_folio_y_cliente(self):
        from terceros.models import Cliente

        a = self._pedido(folio="PK-ALFA-1096")
        b = self._pedido()
        Cliente.objects.filter(pk=b.cliente_id).update(nombre="Textiles Beta 1096")
        c = self._pedido(cliente_razon_social="Gamma Uniformes SA de CV")
        d = self._pedido(cliente_rfc="DEL800101AB1")
        e = self._pedido(cliente_nombre="Epsilon Foto 1096")
        self._pedido(folio="PK-ALFA-RET", retenido=True)
        for q, esperados in (
            ("alfa-1096", [a.pk]), ("alfa", [a.pk]), ("BETA 1096", [b.pk]), ("gamma uni", [c.pk]),
            ("del8001", [d.pk]), ("epsilon foto", [e.pk]), ("no-existe-1096", []),
        ):
            with self.subTest(q=q):
                pagina = self._sel(q=q)
                self.assertEqual(([p["id"] for p in pagina["results"]], pagina["count"]), (esperados, len(esperados)))

    def test_q_por_id_del_pedido(self):
        """#1864: sin folio la fila se pinta "Pedido #<id>"; ``q`` con ese id (con o sin
        "#", con ceros) lo encuentra, sólo entre los elegibles de su alcance."""
        from ventas.models import Pedido

        sin_folio = self._pedido()
        Pedido.objects.filter(pk=sin_folio.pk).update(folio=None)
        de_otra_empresa = self._pedido(self.suc_b)
        retenido = self._pedido(retenido=True)
        for q in (str(sin_folio.pk), f"#{sin_folio.pk}", f"# {sin_folio.pk}", f"#0{sin_folio.pk}"):
            with self.subTest(q=q):
                self.assertEqual(self._ids(q=q), [sin_folio.pk])
        self.assertEqual(self._ids(q=f"#{de_otra_empresa.pk}"), [])
        self.assertEqual(self._ids(q=f"#{retenido.pk}"), [])
        self.assertEqual(self._ids(self.root_b, q=f"#{de_otra_empresa.pk}"), [de_otra_empresa.pk])
        for q in ("²", "9" * 5000):
            with self.subTest(q=q[:10]):
                self.assertEqual(self._ids(q=q), [])

    def test_nombre_del_cliente_es_la_foto_del_pedido(self):
        """#1870: ``cliente_nombre`` de la lista ``pedidos`` del onboarding, de su
        ``?pedido=`` y de ``onboarding/pedidos/`` es el congelado en el pedido (el de
        Ventas y Surtido) aunque el catálogo cambie después; vacío, el del catálogo."""
        from terceros.models import Cliente

        foto = self._pedido(cliente_nombre="  Foto 1870  ")
        Cliente.objects.filter(pk=foto.cliente_id).update(nombre="Renombrado 1870")
        vacia = self._pedido(cliente_nombre="   ")
        sin_foto = self._pedido()
        esperado = {foto.pk: "Foto 1870", vacia.pk: "Cliente MTY", sin_foto.pk: "Cliente MTY"}
        self.assertEqual({p["id"]: p["cliente_nombre"] for p in self._onb()["pedidos"]}, esperado)
        self.assertEqual({p["id"]: p["cliente_nombre"] for p in self._sel()["results"]}, esperado)
        for pk, nombre in esperado.items():
            with self.subTest(pedido=pk):
                self.assertEqual(self._onb(pedido=pk, vista="detalle")["pedido"]["cliente_nombre"], nombre)

    def test_paginacion_y_count_sin_el_tope_de_50(self):
        pedidos = [self._pedido() for _ in range(3)]
        pagina = self._sel(limit=2)
        self.assertEqual((pagina["count"], len(pagina["results"])), (3, 2))
        self.assertEqual([p["id"] for p in pagina["results"]], [pedidos[2].pk, pedidos[1].pk])
        self.assertIsNotNone(pagina["next"])
        pagina = self._sel(limit=2, offset=2)
        self.assertEqual([p["id"] for p in pagina["results"]], [pedidos[0].pk])
        self.assertIsNone(pagina["next"])
        self.assertEqual(_api_de(self.admin).get(self.URL, {"offset": "-1"}).status_code, 400)

    def test_ids_resuelve_lo_elegido_sin_q_con_su_saldo_y_dentro_del_alcance(self):
        ok = self._pedido()
        surtido = self._surtir_todo(self._pedido())  # más reciente que ``ok``
        retenido = self._pedido(retenido=True)
        en_slt = self._pedido(self.slt)
        otra_empresa = self._pedido(self.suc_b)
        ids = ",".join(str(p.pk) for p in (surtido, otra_empresa, ok, retenido, en_slt))
        pagina = self._sel(ids=ids, q="no-coincide")
        self.assertEqual([p["id"] for p in pagina["results"]], [en_slt.pk, ok.pk, retenido.pk, surtido.pk])
        filas = {p["id"]: p for p in pagina["results"]}
        self.assertEqual([filas[p.pk]["elegible"] for p in (en_slt, ok, retenido, surtido)], [True, True, False, False])
        self.assertEqual(filas[surtido.pk]["programaciones"][0]["pendiente"], 0.0)
        self.assertEqual(filas[retenido.pk]["programaciones"][0]["pendiente"], 5.0)
        self.assertEqual(set(self._ids(self.normal, ids=ids)), {ok.pk, retenido.pk, surtido.pk})
        self.assertEqual(self._ids(self.root_b, ids=ids), [otra_empresa.pk])

    def test_ids_sin_dados_de_baja_salvo_cancelados(self):
        """Regla de lectura de Ventas (#1118, ``pedidos_leibles_q``): un dado de baja no
        sale por ``ids``; uno cancelado (también ``activo=False``) sí, no elegible."""
        from ventas.models import Pedido

        ok = self._pedido()
        de_baja = self._pedido(activo=False)
        cancelado = self._pedido(activo=False, estatus=Pedido.ESTATUS_CANCELADO)
        ids = ",".join(str(p.pk) for p in (ok, de_baja, cancelado))
        filas = {p["id"]: p["elegible"] for p in self._sel(ids=ids)["results"]}
        self.assertEqual(filas, {ok.pk: True, cancelado.pk: False})

    def test_vacio_sin_empresa_o_sin_sucursales(self):
        pedido = self._pedido()
        for user in (
            _usuario_wms(None, None, "1096-sin-empresa", "C-WMS-PICKING"),
            _usuario_wms(self.empresa, None, "1096-sin-suc", "C-WMS-PICKING"),
        ):
            for params in ({}, {"ids": str(pedido.pk)}):
                with self.subTest(user=user.username, **params):
                    pagina = self._sel(user, **params)
                    self.assertEqual((pagina["count"], pagina["results"]), (0, []))

    def test_alcance_por_empresa_y_sucursal(self):
        en_mty, en_slt, en_b = self._pedido(), self._pedido(self.slt), self._pedido(self.suc_b)
        for user, esperados in (
            (self.admin, [en_slt.pk, en_mty.pk]), (self.normal, [en_mty.pk]), (self.root_b, [en_b.pk]),
        ):
            with self.subTest(user=user.username):
                self.assertEqual(self._ids(user), esperados)
                self.assertEqual([p["id"] for p in self._onb(user)["pedidos"]], esperados)

    def test_permisos_los_del_onboarding(self):
        for user, esperado in ((self.solo_packing, 403), (self.normal, 200), (self.admin, 200)):
            with self.subTest(user=user.username):
                self.assertEqual(_api_de(user).get(self.ONB).status_code, esperado)
                self.assertEqual(_api_de(user).get(self.URL).status_code, esperado)

    def test_consultas_no_crecen_con_los_pedidos(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        def consultas(**params):
            api = _api_de(Usuario.objects.get(pk=self.normal.pk))
            with CaptureQueriesContext(connection) as ctx:
                resp = api.get(self.URL, params)
            self.assertEqual(resp.status_code, 200, resp.content)
            return len(ctx)

        pocos = [self._pedido(), self._pedido()]
        lista, por_ids = consultas(), consultas(ids=",".join(str(p.pk) for p in pocos))
        muchos = pocos + [self._pedido() for _ in range(6)] + [self._surtir_todo(self._pedido())]
        self.assertEqual(consultas(), lista)
        self.assertEqual(consultas(ids=",".join(str(p.pk) for p in muchos)), por_ids)


class VistaCatalogosOnboardingPickingEC1097Tests(_OnboardingsEC987Fixture):
    """EC-1097: ``pickings/onboarding/?vista=catalogos`` es el paso 1 sin ``pedidos`` ni
    ``pedidos_truncado`` (los trae paginados ``onboarding/pedidos/``); lo demás, igual que
    la respuesta de siempre. Con ``pedido`` es 400."""

    URL = "/api/v1/wms/pickings/onboarding/"
    SIN_PEDIDOS = {"pedidos", "pedidos_truncado"}

    def setUp(self):
        super().setUp()
        self.por_surtir = self._pedido_por_surtir("P-1097")

    def test_quita_solo_los_pedidos(self):
        completa = self._get_ok(self.URL)
        catalogos = self._get_ok(self.URL, vista="catalogos")
        self.assertIn(self.por_surtir.pk, [p["id"] for p in completa["pedidos"]])
        self.assertEqual(set(completa) - set(catalogos), self.SIN_PEDIDOS)
        self.assertEqual(catalogos, {k: v for k, v in completa.items() if k not in self.SIN_PEDIDOS})
        self.assertTrue(catalogos["operadores"] and catalogos["almacenes_origen"] and catalogos["almacenes_destino"])

    def test_los_almacenes_pedidos_se_siguen_resolviendo(self):
        datos = self._get_ok(self.URL, vista="catalogos", almacen_origen=self.origen.pk, almacen_destino=self.destino.pk)
        self.assertEqual((datos["almacen_origen"]["id"], datos["almacen_destino"]["id"]), (self.origen.pk, self.destino.pk))
        self.assertNotIn("pedidos", datos)

    def test_con_pedido_responde_400(self):
        for clave in ("pedido", "pedido_id"):
            with self.subTest(clave=clave):
                resp = self.api.get(self.URL, {"vista": "catalogos", clave: self.por_surtir.pk})
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn("vista", resp.json())

    def test_sin_parametros_no_cambia(self):
        """Sin ``vista`` u otro valor, la respuesta de siempre (con ``pedidos``)."""
        completa = self._get_ok(self.URL)
        for vista in ("CATALOGOS", "x", ""):
            with self.subTest(vista=vista):
                self.assertEqual(self._get_ok(self.URL, vista=vista), completa)

    def test_sin_empresa_mismas_claves_sin_pedidos(self):
        sin_empresa = Usuario.objects.create(username="ec1097-root", email="ec1097-root@x.test", is_superuser=True)
        vacio = self._get_ok(self.URL, sin_empresa)
        catalogos = self._get_ok(self.URL, sin_empresa, vista="catalogos")
        self.assertEqual(catalogos, {k: v for k, v in vacio.items() if k not in self.SIN_PEDIDOS})
        self.assertTrue(self.SIN_PEDIDOS <= set(vacio))

    def test_alcance_por_empresa_y_sucursal(self):
        from inventarios.models import Almacen

        otra = Empresa.objects.create(codigo="ec1097-b", razon_social="EC1097 B")
        suc_b = Sucursal.objects.create(empresa=otra, codigo="B1", nombre="B1")
        almacen_b = Almacen.objects.create(
            codigo="PT-B", nombre="PT B", empresa=otra, sucursal=suc_b, permite_salida=True, permite_entrada=True,
        )
        admin_b = _usuario_wms(otra, suc_b, "ec1097-admin-b", is_admin_empresa=True)
        datos = self._get_ok(self.URL, admin_b, vista="catalogos")
        self.assertEqual([a["id"] for a in datos["almacenes"]], [almacen_b.pk])
        self.assertEqual([o["id"] for o in datos["operadores"]], [admin_b.pk])

        # Otra sucursal de la misma empresa: un usuario de ahí no ve los almacenes de MTZ.
        suc_2 = Sucursal.objects.create(empresa=self.empresa, codigo="S2", nombre="S2")
        almacen_2 = Almacen.objects.create(
            codigo="PT-2", nombre="PT 2", empresa=self.empresa, sucursal=suc_2, permite_salida=True,
        )
        en_s2 = _usuario_wms(self.empresa, suc_2, "ec1097-s2", "C-WMS-PICKING")
        datos = self._get_ok(self.URL, en_s2, vista="catalogos")
        self.assertEqual([a["id"] for a in datos["almacenes"]], [almacen_2.pk])
        self.assertNotIn(self.usuario.pk, [o["id"] for o in datos["operadores"]])

    def test_pedidos_limit_no_se_valida_sin_lista(self):
        """Con ``vista=catalogos`` ``pedidos_limit`` no tiene efecto: ni ``0`` es 400."""
        for limite in ("0", "x"):
            with self.subTest(limite=limite):
                datos = self._get_ok(self.URL, vista="catalogos", pedidos_limit=limite)
                self.assertNotIn("pedidos", datos)
        # Sin ``vista=catalogos`` se sigue validando.
        self.assertEqual(self.api.get(self.URL, {"pedidos_limit": "0"}).status_code, 400)

    def test_consultas_no_crecen_con_los_pedidos(self):
        antes = self._consultas(self.URL, vista="catalogos")
        for n in range(5):
            self._pedido_por_surtir(f"P-1097-{n}")
        self.assertEqual(self._consultas(self.URL, vista="catalogos"), antes)


class WmsAccionesIdempotentes1850Tests(_SurtidoPorEmpacarTestCase):
    """#1850: ``Idempotency-Key`` en ``trasladar/`` del surtido y en el alta de despacho
    (``POST despachos/`` y ``POST despachos/onboarding/``). Sin la clave, el reintento tras
    una respuesta perdida respondía un 400 (ya está en ese almacén, ya se despachó) que no
    dice si la primera petición se aplicó. Con ella, la misma respuesta sin otra TR, otro
    despacho ni otro movimiento de inventario."""

    TRASLADAR = "/api/v1/wms/pickings/{}/trasladar/"
    DESPACHOS = "/api/v1/wms/despachos/"

    @staticmethod
    def _escrito():
        from inventarios.models import Existencia, MovimientoInventario
        from wms.models import Despacho, Transferencia

        return (
            Transferencia.objects.count(), MovimientoInventario.objects.count(), Despacho.objects.count(),
            sorted(Existencia.objects.values_list("pk", "cantidad")),
        )

    def _trasladar(self, almacen, clave=None, picking=None):
        headers = {"Idempotency-Key": str(clave)} if clave else {}
        return self.api.post(
            self.TRASLADAR.format((picking or self.picking).pk), {"almacen": almacen.pk}, format="json",
            headers=headers,
        )

    def _despachar_con(self, packing, clave=None, url=None):
        headers = {"Idempotency-Key": str(clave)} if clave else {}
        return self.api.post(url or self.DESPACHOS, {
            "packing": packing["id"], "despacho_detalle": [{"packing_detalle": d["id"]} for d in packing["packing_detalle"]],
            "tipo_envio": "PAQUETERIA", "paqueteria": "ESTAFETA", "guia": "G-1850",
        }, format="json", headers=headers)

    # --- trasladar/ ------------------------------------------------------------------

    def test_trasladar_reintento_con_la_misma_clave_no_crea_otra_tr(self):
        import uuid

        clave = uuid.uuid4()
        primero = self._trasladar(self.otro, clave)
        self.assertEqual(primero.status_code, 200, primero.content)
        antes = self._escrito()

        repetido = self._trasladar(self.otro, clave)

        self.assertEqual(repetido.status_code, 200, repetido.content)
        self.assertEqual(repetido.json(), primero.json())
        self.assertEqual(self._escrito(), antes)
        sin_clave = self._trasladar(self.otro)
        self.assertEqual(sin_clave.status_code, 400, sin_clave.content)  # ya está ahí

    def test_trasladar_misma_clave_con_otro_almacen_es_400(self):
        import uuid

        from inventarios.models import Almacen

        clave = uuid.uuid4()
        self.assertEqual(self._trasladar(self.otro, clave).status_code, 200)
        antes = self._escrito()
        apartados = Almacen.objects.create(
            empresa=self.empresa, sucursal=self.sucursal, codigo="APA", nombre="APARTADOS",
            permite_entrada=True, permite_salida=True,
        )

        resp = self._trasladar(apartados, clave)

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"idempotency_key": [
            "Este surtido ya se registró con otros datos. Revisa el listado antes de registrar otro."]})
        self.assertEqual(resp["X-Error-Code"], "idempotency_mismatch")
        self.assertEqual(self._escrito(), antes)

    def test_trasladar_la_clave_no_choca_con_la_del_alta(self):
        """Va por acción: la clave del alta del surtido no se repite como traslado."""
        import uuid

        from finanzas.models import ClaveIdempotencia

        clave = uuid.uuid4()
        ClaveIdempotencia.objects.create(
            empresa=self.empresa, usuario=self.usuario, endpoint="wms.pickings", clave=clave,
            huella="x" * 64, objeto_id=self.picking.pk, status_code=201,
        )
        resp = self._trasladar(self.otro, clave)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.picking.refresh_from_db()
        self.assertEqual(self.picking.almacen_id, self.otro.pk)

    # --- alta de despacho -------------------------------------------------------------

    def test_despacho_reintento_con_la_misma_clave_no_despacha_dos_veces(self):
        import uuid

        for n, url in enumerate((self.DESPACHOS, f"{self.DESPACHOS}onboarding/")):
            with self.subTest(url=url):
                linea = self.linea_m if n == 0 else self.linea_g
                packing = self._empacar_ok((linea, 1))
                clave = uuid.uuid4()
                primero = self._despachar_con(packing, clave, url)
                self.assertEqual(primero.status_code, 201, primero.content)
                antes = self._escrito()

                repetido = self._despachar_con(packing, clave, url)

                self.assertEqual(repetido.status_code, 201, repetido.content)
                self.assertEqual(repetido.json(), primero.json())
                self.assertEqual(self._escrito(), antes)
                sin_clave = self._despachar_con(packing, url=url)
                self.assertEqual(sin_clave.status_code, 400, sin_clave.content)

    def test_despacho_misma_clave_con_otro_body_es_400(self):
        import uuid

        packing = self._empacar_ok((self.linea_m, 1))
        otro = self._empacar_ok((self.linea_g, 1))
        clave = uuid.uuid4()
        self.assertEqual(self._despachar_con(packing, clave).status_code, 201)
        antes = self._escrito()

        resp = self._despachar_con(otro, clave)

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"idempotency_key": [
            "Este despacho ya se registró con otros datos. Revisa el listado antes de registrar otro."]})
        self.assertEqual(resp["X-Error-Code"], "idempotency_mismatch")
        self.assertEqual(self._escrito(), antes)

    def test_despacho_cancelado_se_repite_con_su_estado(self):
        """La repetición responde el estado actual (cancelado), no otro despacho."""
        import uuid

        packing = self._empacar_ok((self.linea_m, 1))
        clave = uuid.uuid4()
        primero = self._despachar_con(packing, clave)
        cancelar = self.api.post(
            f"{self.DESPACHOS}{primero.json()['id']}/cancelar/", {"motivo": "Guía equivocada"}, format="json",
        )
        self.assertEqual(cancelar.status_code, 200, cancelar.content)
        antes = self._escrito()

        repetido = self._despachar_con(packing, clave)

        self.assertEqual(repetido.status_code, 201, repetido.content)
        self.assertEqual((repetido.json()["id"], repetido.json()["estado"]), (primero.json()["id"], "CANCELADO"))
        self.assertEqual(self._escrito(), antes)


class _CuerpoDHL:
    """``raw`` de la respuesta: sirve el cuerpo por ``read1``. Con ``reloj``/``paso`` cada
    lectura adelanta un reloj falso (respuesta lenta); con ``sin_fin`` nunca termina."""

    def __init__(self, cuerpo=b"", bloque=None, reloj=None, paso=0, sin_fin=False):
        self._cuerpo = cuerpo
        self._pos = 0
        self._bloque = bloque
        self._reloj = reloj
        self._paso = paso
        self._sin_fin = sin_fin
        self.lecturas = 0
        self.connection = None

    def read1(self, amt, decode_content=True):
        self.lecturas += 1
        if self._reloj is not None:
            self._reloj.ahora += self._paso
        if self._sin_fin:
            return b" "
        n = min(amt, self._bloque or amt)
        parte = self._cuerpo[self._pos:self._pos + n]
        self._pos += n
        return parte


class _RespuestaDHL:
    """Respuesta HTTP mínima para simular ``requests.get(..., stream=True)`` (sin MagicMock:
    se serializa con ``--parallel``)."""

    def __init__(self, status_code=200, data=None, headers=None, raw=None):
        import json

        self.status_code = status_code
        self.headers = headers or {}
        self.raw = raw or _CuerpoDHL(b"" if data is None else json.dumps(data).encode())
        self.cerrada = False

    @property
    def ok(self):
        return self.status_code < 400

    def close(self):
        self.cerrada = True


class _RelojFalso:
    def __init__(self):
        self.ahora = 1000.0

    def monotonic(self):
        return self.ahora


class _SocketFalso:
    def __init__(self):
        self.timeouts = []

    def settimeout(self, segundos):
        self.timeouts.append(segundos)


def _envio_dhl(guia, codigo="transit", descripcion="Llegó a la instalación de DHL", fecha="2026-12-15T10:30:00-06:00"):
    """Forma de ``TrackingShipments`` de la spec v1.5.8 (ejemplo ``trackingShipments``)."""
    return {
        "url": f"/track/shipments?trackingNumber={guia}",
        "shipments": [{
            "id": guia,
            "service": "express",
            "origin": {"address": {"addressLocality": "MONTERREY - MEXICO"}},
            "destination": {"address": {"addressLocality": "GUADALAJARA - MEXICO"}},
            "status": {
                "timestamp": fecha,
                "location": {"address": {"addressLocality": "GUADALAJARA - MEXICO"}},
                "statusCode": codigo,
                "status": codigo,
                "description": descripcion,
            },
            "events": [
                {
                    "timestamp": fecha,
                    "location": {"address": {"addressLocality": "GUADALAJARA - MEXICO"}},
                    "statusCode": codigo,
                    "status": codigo,
                    "description": descripcion,
                },
                {
                    "timestamp": "2026-12-14T18:00:00",
                    "location": {"address": {"addressLocality": "MONTERREY", "countryCode": "MX"}},
                    "statusCode": "pre-transit",
                    "description": "Envío recolectado",
                },
            ],
        }],
    }


_PROBLEMA_404 = {"title": "No result found", "status": 404, "detail": "No shipment with given tracking number found."}


@override_settings(DHL_API_KEY="clave-falsa-de-prueba", RASTREO_TTL_MINUTOS=60, DHL_INTERVALO_SEGUNDOS=5,
                   DHL_LIMITE_DIARIO=250)
class RastreoDespachoDhlEC1120Tests(TestCase):
    """EC-1120: ``GET despachos/{id}/rastreo/`` consulta DHL bajo demanda, guarda el último
    rastreo por guía y nunca toca el despacho."""

    GET = "wms.services.rastreo.dhl.requests.get"

    @classmethod
    def setUpTestData(cls):
        from wms.models import Despacho, DespachoGuia, PackingCaja

        cls.d = _documentos_wms("RA")
        cls.packing = cls.d["packing"]
        cls.caja1 = PackingCaja.objects.create(packing=cls.packing, numero=1)
        cls.caja2 = PackingCaja.objects.create(packing=cls.packing, numero=2)
        cls.unica = _despacho_wms(cls.d, cls.packing, tipo_envio="PAQUETERIA", paqueteria="DHL", guia="1234567890")
        cls.por_caja = _despacho_wms(cls.d, cls.packing, tipo_envio="PAQUETERIA", paqueteria="DHL", guia="111")
        DespachoGuia.objects.create(despacho=cls.por_caja, caja=cls.caja1, guia="111")
        DespachoGuia.objects.create(despacho=cls.por_caja, caja=cls.caja2, guia="222")
        cls.fedex = _despacho_wms(cls.d, cls.packing, tipo_envio="PAQUETERIA", paqueteria="FEDEX", guia="F1")
        cls.local = _despacho_wms(cls.d, cls.packing, tipo_envio="LOCAL")
        cls.cancelado = _despacho_wms(
            cls.d, cls.packing, tipo_envio="PAQUETERIA", paqueteria="DHL", guia="999", estado=Despacho.Estado.CANCELADO,
        )
        cls.otra = _documentos_wms("RB")
        cls.ajeno = _despacho_wms(cls.otra, cls.otra["packing"], tipo_envio="PAQUETERIA", paqueteria="DHL", guia="555")

    def setUp(self):
        self.api = _api_de(self.d["usuario"])

    def _url(self, despacho):
        return f"/api/v1/wms/despachos/{despacho.pk}/rastreo/"

    def _snapshot(self, despacho, guia, estatus="EN_TRANSITO", hace=timedelta(minutes=5), **campos):
        from django.utils import timezone
        from wms.models import RastreoGuia

        return RastreoGuia.objects.create(
            despacho=despacho, guia=guia, paqueteria="DHL", estatus=estatus, descripcion="Guardado",
            consultado_en=timezone.now() - hace, **campos,
        )

    def _liberar_intervalo(self):
        from django.utils import timezone
        from wms.models import CuotaRastreo

        CuotaRastreo.objects.update(ultima_llamada=timezone.now() - timedelta(seconds=10))

    def test_guia_unica_consulta_dhl_en_espanol_y_guarda_el_rastreo(self):
        from wms.models import RastreoGuia

        with patch(self.GET, return_value=_RespuestaDHL(200, _envio_dhl("1234567890"),
                                                        {"Content-Language": "es"})) as get:
            resp = self.api.get(self._url(self.unica))

        self.assertEqual(resp.status_code, 200, resp.content)
        get.assert_called_once()
        _, kwargs = get.call_args
        self.assertEqual(get.call_args.args[0], "https://api-eu.dhl.com/track/shipments")
        self.assertEqual(kwargs["params"],
                         {"trackingNumber": "1234567890", "language": "es", "originCountryCode": "MX"})
        self.assertEqual(kwargs["headers"]["DHL-API-Key"], "clave-falsa-de-prueba")
        self.assertEqual((kwargs["timeout"].total, kwargs["stream"]), (2, True))
        data = resp.json()
        self.assertEqual((data["paqueteria"], data["atribucion"], data["mensaje"]),
                         ("DHL", "Delivered by Deutsche Post DHL Group", None))
        (guia,) = data["guias"]
        self.assertEqual((guia["guia"], guia["caja"], guia["caja_numero"]), ("1234567890", None, None))
        self.assertEqual((guia["estatus"], guia["estatus_display"], guia["codigo_paqueteria"]),
                         ("EN_TRANSITO", "En tránsito", "transit"))
        self.assertEqual(guia["descripcion"], "Llegó a la instalación de DHL")
        self.assertEqual(guia["ultimo_evento"]["ubicacion"], "GUADALAJARA - MEXICO")
        self.assertEqual(guia["ultimo_evento"]["fecha"], "2026-12-15T10:30:00-06:00")
        self.assertEqual([e["estatus"] for e in guia["eventos"]], ["EN_TRANSITO", "PREPARACION"])
        self.assertEqual(guia["eventos"][1]["ubicacion"], "MONTERREY, MX")
        self.assertFalse(guia["vencido"])
        rastreo = RastreoGuia.objects.get(despacho=self.unica)
        self.assertEqual((rastreo.guia, rastreo.estatus, rastreo.idioma), ("1234567890", "EN_TRANSITO", "es"))

    def test_url_final_con_el_default_y_con_el_valor_desplegado(self):
        """``DHL_BASE_URL`` es la URL completa: una sola ``/track/shipments``."""
        from django.conf import settings

        from wms.services.rastreo.dhl import ClienteDHL

        casos = {
            None: "https://api-eu.dhl.com/track/shipments",  # default de settings.py
            "https://api-eu.dhl.com/track/shipments": "https://api-eu.dhl.com/track/shipments",
            "https://api-eu.dhl.com/track/shipments/": "https://api-eu.dhl.com/track/shipments",
        }
        for valor, esperada in casos.items():
            with self.subTest(valor=valor):
                ajustes = {} if valor is None else {"DHL_BASE_URL": valor}
                with override_settings(**ajustes), \
                        patch(self.GET, return_value=_RespuestaDHL(200, _envio_dhl("1234567890"))) as get:
                    ClienteDHL().consultar("1234567890")
                self.assertEqual(get.call_args.args[0], esperada)
                if valor is None:
                    self.assertEqual(settings.DHL_BASE_URL, esperada)

    def test_vigente_no_consulta_y_vencido_si(self):
        snapshot = self._snapshot(self.unica, "1234567890", hace=timedelta(minutes=30))
        with patch(self.GET) as get:
            resp = self.api.get(self._url(self.unica))
        self.assertEqual(resp.status_code, 200)
        get.assert_not_called()
        self.assertFalse(resp.json()["guias"][0]["vencido"])

        type(snapshot).objects.filter(pk=snapshot.pk).update(consultado_en=snapshot.consultado_en - timedelta(hours=1))
        with patch(self.GET, return_value=_RespuestaDHL(200, _envio_dhl("1234567890"))) as get:
            resp = self.api.get(self._url(self.unica))
        get.assert_called_once()
        self.assertEqual(resp.json()["guias"][0]["descripcion"], "Llegó a la instalación de DHL")

    def test_entregada_nunca_se_vuelve_a_consultar_ni_toca_el_despacho(self):
        with patch(self.GET, return_value=_RespuestaDHL(200, _envio_dhl("1234567890", "delivered", "Entregado"))):
            resp = self.api.get(self._url(self.unica))
        self.assertEqual(resp.json()["guias"][0]["estatus"], "ENTREGADO")
        self.unica.refresh_from_db()
        self.assertIsNone(self.unica.fecha_entrega)  # informativo: no llama a ``entregar``
        self.assertEqual((self.unica.recibio, self.unica.entregado_por_id), ("", None))

        from wms.models import RastreoGuia

        RastreoGuia.objects.update(consultado_en=RastreoGuia.objects.get().consultado_en - timedelta(days=3))
        self._liberar_intervalo()
        with patch(self.GET) as get:
            resp = self.api.get(self._url(self.unica))
        get.assert_not_called()
        self.assertFalse(resp.json()["guias"][0]["vencido"])

    def test_una_llamada_por_peticion_con_varias_guias(self):
        """DHL recibe una guía por llamada y una llamada cada 5 s: cada petición actualiza
        a lo más una guía; las demás esperan a la siguiente consulta."""
        with patch(self.GET, side_effect=lambda url, params, **kw: _RespuestaDHL(
                200, _envio_dhl(params["trackingNumber"]))) as get:
            primera = self.api.get(self._url(self.por_caja)).json()
            self.assertEqual(get.call_count, 1)
            self.assertEqual([g["estatus"] for g in primera["guias"]], ["EN_TRANSITO", "SIN_CONSULTAR"])
            self.assertEqual([g["caja_numero"] for g in primera["guias"]], [1, 2])
            self.assertEqual(primera["guias"][1]["caja"], self.caja2.pk)
            self.assertIn("pendientes", primera["mensaje"])

            # Antes de 5 s no se llama otra vez.
            segunda = self.api.get(self._url(self.por_caja)).json()
            self.assertEqual(get.call_count, 1)
            self.assertIn("hace unos segundos", segunda["mensaje"])

            self._liberar_intervalo()
            tercera = self.api.get(self._url(self.por_caja)).json()
            self.assertEqual(get.call_count, 2)
            self.assertEqual(get.call_args.kwargs["params"]["trackingNumber"], "222")
            self.assertEqual([g["estatus"] for g in tercera["guias"]], ["EN_TRANSITO", "EN_TRANSITO"])
            self.assertIsNone(tercera["mensaje"])

    def test_tope_diario_no_llama(self):
        from django.utils import timezone
        from wms.models import CuotaRastreo

        hoy = timezone.now().astimezone(dt_timezone.utc).date()
        CuotaRastreo.objects.create(paqueteria="DHL", fecha=hoy, llamadas=250)
        self._snapshot(self.unica, "1234567890", hace=timedelta(hours=3))
        with patch(self.GET) as get:
            resp = self.api.get(self._url(self.unica))
        get.assert_not_called()
        self.assertEqual(resp.status_code, 200)
        self.assertIn("límite diario", resp.json()["mensaje"])
        self.assertTrue(resp.json()["guias"][0]["vencido"])

    def test_guia_no_encontrada_es_estado_de_la_guia(self):
        with patch(self.GET, return_value=_RespuestaDHL(404, _PROBLEMA_404)):
            resp = self.api.get(self._url(self.unica))
        self.assertEqual(resp.status_code, 200, resp.content)
        guia = resp.json()["guias"][0]
        self.assertEqual((guia["estatus"], guia["vencido"]), ("NO_ENCONTRADA", False))
        self.assertIn("no reconoce", guia["mensaje"])

    def _envios_ajenos(self, guia):
        """Forma de la respuesta real del despacho 98: envíos de otros países que traen la
        guía como referencia; el de Tailandia también en ``pieceIds``."""
        def ajeno(id_, servicio, pais, codigo, piezas=()):
            return {"id": id_, "service": servicio, "status": {"statusCode": codigo, "timestamp": "2026-09-23T16:00:48+07:00",
                                                               "location": {"address": {"countryCode": pais}}},
                    "origin": {"address": {"countryCode": pais}},
                    "details": {"references": [{"number": guia, "type": "customer-reference"}],
                                "pieceIds": list(piezas)}}
        return {"shipments": [ajeno("TH1", "ecommerce-apac", "TH", "failure", piezas=[guia]),
                              ajeno("SE1", "freight", "SE", "delivered"),
                              ajeno("SE2", "freight", "SE", "delivered"), ajeno("TR1", "freight", "TR", "delivered")]}

    def test_envios_ajenos_que_solo_mencionan_la_guia_son_no_encontrada(self):
        from wms.models import RastreoGuia

        with patch(self.GET, return_value=_RespuestaDHL(200, self._envios_ajenos("1234567890"))):
            resp = self.api.get(self._url(self.unica))
        self.assertEqual(resp.status_code, 200, resp.content)
        (guia,) = resp.json()["guias"]
        self.assertEqual((guia["estatus"], guia["codigo_paqueteria"], guia["eventos"]), ("NO_ENCONTRADA", "", []))
        self.assertIsNone(guia["ultimo_evento"])
        rastreo = RastreoGuia.objects.get(despacho=self.unica)
        self.assertEqual((rastreo.estatus, rastreo.ubicacion, rastreo.eventos), ("NO_ENCONTRADA", "", []))

    def test_envios_ajenos_con_historial_lo_conservan(self):
        previo = self._snapshot(self.unica, "1234567890", hace=timedelta(hours=2), ubicacion="MONTERREY, MX")
        with patch(self.GET, return_value=_RespuestaDHL(200, self._envios_ajenos("1234567890"))):
            resp = self.api.get(self._url(self.unica))
        self.assertEqual(resp.status_code, 200, resp.content)
        (guia,) = resp.json()["guias"]
        self.assertEqual((guia["estatus"], guia["descripcion"]), ("EN_TRANSITO", "Guardado"))
        self.assertIn("ya no devuelve", guia["mensaje"])
        previo.refresh_from_db()
        self.assertEqual(previo.ubicacion, "MONTERREY, MX")

    def test_429_con_rastreo_guardado_lo_muestra_vencido(self):
        self._snapshot(self.unica, "1234567890", hace=timedelta(hours=2))
        with patch(self.GET, return_value=_RespuestaDHL(429, {"title": "Too Many Requests", "status": 429})):
            resp = self.api.get(self._url(self.unica))
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertIn("límite de consultas de DHL", data["mensaje"])
        self.assertEqual((data["guias"][0]["descripcion"], data["guias"][0]["vencido"]), ("Guardado", True))

    def test_429_sin_rastreo_guardado_es_error(self):
        with patch(self.GET, return_value=_RespuestaDHL(429, {"title": "Too Many Requests", "status": 429})):
            resp = self.api.get(self._url(self.unica))
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.json()["error"], "RASTREO_LIMITE")
        self.assertIn("límite", resp.json()["detail"])

    def test_timeout(self):
        import requests

        with patch(self.GET, side_effect=requests.Timeout()):
            resp = self.api.get(self._url(self.unica))
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(resp.json()["error"], "RASTREO_TIMEOUT")
        self.assertEqual(resp.json()["detail"], "DHL no respondió a tiempo.")

        from wms.models import RastreoGuia

        # El intento fallido quedó registrado en espera, sin datos.
        intento = RastreoGuia.objects.get(despacho=self.unica)
        self.assertEqual(intento.estatus, "SIN_CONSULTAR")
        self.assertIsNotNone(intento.reintentar_desde)
        intento.delete()
        self._snapshot(self.unica, "1234567890", hace=timedelta(hours=2))
        self._liberar_intervalo()
        with patch(self.GET, side_effect=requests.Timeout()):
            resp = self.api.get(self._url(self.unica))
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["guias"][0]["vencido"])
        self.assertIn("no respondió a tiempo", resp.json()["mensaje"])

    def test_tope_total_corta_una_respuesta_lenta_y_usa_lo_guardado(self):
        """Cada lectura llega a tiempo, pero la suma pasa de ``DHL_TIMEOUT``: se corta en el
        tope, se cierra la respuesta y aplica el mismo respaldo que un timeout."""
        from wms.models import RastreoGuia

        self._snapshot(self.unica, "1234567890", hace=timedelta(hours=2))
        reloj = _RelojFalso()
        cuerpo = _CuerpoDHL(reloj=reloj, paso=1, sin_fin=True)
        cuerpo.connection = type("Conexion", (), {})()
        cuerpo.connection.sock = _SocketFalso()
        respuesta = _RespuestaDHL(200, raw=cuerpo)
        with patch("wms.services.rastreo.dhl.reloj", reloj), patch(self.GET, return_value=respuesta):
            resp = self.api.get(self._url(self.unica))

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertIn("no respondió a tiempo", resp.json()["mensaje"])
        self.assertTrue(resp.json()["guias"][0]["vencido"])
        self.assertEqual(resp.json()["guias"][0]["descripcion"], "Guardado")
        # 2 s de tope y 1 s por lectura: dos lecturas, ni una más, y la conexión cerrada.
        self.assertEqual(cuerpo.lecturas, 2)
        self.assertEqual(reloj.ahora, 1002.0)
        self.assertTrue(respuesta.cerrada)
        # El socket solo espera lo que queda del tope.
        self.assertEqual(cuerpo.connection.sock.timeouts, [2.0, 1.0])
        self.assertIsNotNone(RastreoGuia.objects.get(despacho=self.unica).reintentar_desde)

    def test_tope_total_sin_rastreo_guardado_es_timeout(self):
        reloj = _RelojFalso()
        cuerpo = _CuerpoDHL(reloj=reloj, paso=2, sin_fin=True)
        with patch("wms.services.rastreo.dhl.reloj", reloj), \
                patch(self.GET, return_value=_RespuestaDHL(200, raw=cuerpo)):
            resp = self.api.get(self._url(self.unica))
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(resp.json()["error"], "RASTREO_TIMEOUT")
        self.assertEqual(cuerpo.lecturas, 1)

    def test_respuesta_por_partes_dentro_del_tope(self):
        import json

        reloj = _RelojFalso()
        cuerpo = _CuerpoDHL(json.dumps(_envio_dhl("1234567890")).encode(), bloque=100, reloj=reloj, paso=0.01)
        with patch("wms.services.rastreo.dhl.reloj", reloj), \
                patch(self.GET, return_value=_RespuestaDHL(200, raw=cuerpo)):
            resp = self.api.get(self._url(self.unica))
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["guias"][0]["estatus"], "EN_TRANSITO")
        self.assertGreater(cuerpo.lecturas, 5)

    def test_5xx_sin_rastreo_guardado(self):
        with patch(self.GET, return_value=_RespuestaDHL(500, {"title": "Internal", "status": 500, "extra": "x"})):
            resp = self.api.get(self._url(self.unica))
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(resp.json()["details"], {"title": "Internal", "status": 500})

    @override_settings(DHL_API_KEY="")
    def test_sin_key_no_configurado(self):
        with patch(self.GET) as get:
            resp = self.api.get(self._url(self.unica))
        get.assert_not_called()
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.json()["error"], "RASTREO_NO_CONFIGURADO")
        self.assertIn("no está configurado", resp.json()["detail"])

        self._snapshot(self.unica, "1234567890", hace=timedelta(hours=2))
        with patch(self.GET) as get:
            resp = self.api.get(self._url(self.unica))
        get.assert_not_called()
        self.assertEqual(resp.status_code, 200)
        self.assertIn("no está configurado", resp.json()["mensaje"])

    def test_solo_paqueteria_dhl_activa_con_guia(self):
        from wms.models import Despacho

        sin_guia = _despacho_wms(self.d, self.packing, tipo_envio="PAQUETERIA", paqueteria="DHL")
        casos = {
            self.fedex: "solo está disponible para envíos por paquetería DHL",
            self.local: "solo está disponible para envíos por paquetería DHL",
            self.cancelado: "cancelado",
            sin_guia: "no tiene guía",
        }
        self.assertEqual(self.cancelado.estado, Despacho.Estado.CANCELADO)
        with patch(self.GET) as get:
            for despacho, texto in casos.items():
                with self.subTest(despacho=despacho.pk):
                    resp = self.api.get(self._url(despacho))
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertIn(texto, resp.json()["detail"])
        get.assert_not_called()

    def test_otra_empresa_404_y_permiso(self):
        with patch(self.GET, return_value=_RespuestaDHL(200, _envio_dhl("555"))) as get:
            self.assertEqual(self.api.get(self._url(self.ajeno)).status_code, 404)
            sin = _usuario_wms(self.d["empresa"], self.d["sucursal"], "rastreo-sin", "R-WMS")
            self.assertEqual(_api_de(sin).get(self._url(self.unica)).status_code, 403)
            con = _usuario_wms(self.d["empresa"], self.d["sucursal"], "rastreo-con", "R-WMS-ENVIO")
            self.assertEqual(_api_de(con).get(self._url(self.unica)).status_code, 200)
        self.assertEqual(get.call_count, 1)

    def test_consultas_no_crecen_con_las_guias(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        self._snapshot(self.unica, "1234567890")
        self._snapshot(self.por_caja, "111")
        self._snapshot(self.por_caja, "222")
        conteos = {}
        with patch(self.GET) as get:
            for despacho in (self.unica, self.por_caja):
                with CaptureQueriesContext(connection) as ctx:
                    self.assertEqual(self.api.get(self._url(despacho)).status_code, 200)
                conteos[despacho.pk] = len(ctx.captured_queries)
        get.assert_not_called()
        self.assertEqual(conteos[self.unica.pk], conteos[self.por_caja.pk], conteos)

    def test_listado_y_detalle_nunca_llaman_a_dhl(self):
        with patch(self.GET) as get:
            for url in ("/api/v1/wms/despachos/", "/api/v1/wms/despachos/?vista=lista&limit=5",
                        "/api/v1/wms/despachos/filtros/", f"/api/v1/wms/despachos/{self.unica.pk}/"):
                with self.subTest(url=url):
                    self.assertEqual(self.api.get(url).status_code, 200)
        get.assert_not_called()

    def test_purga_30_dias_despues_de_la_entrega(self):
        from django.core.management import call_command
        from django.utils import timezone
        from wms.models import RastreoGuia

        viejo = self._snapshot(self.unica, "1234567890", estatus="ENTREGADO",
                               fecha_estatus=timezone.now() - timedelta(days=31),
                               eventos=[{"fecha": "x", "estatus": "ENTREGADO", "codigo": "delivered",
                                         "descripcion": "Entregado", "ubicacion": "GDL"}])
        reciente = self._snapshot(self.por_caja, "111", estatus="ENTREGADO",
                                  fecha_estatus=timezone.now() - timedelta(days=5), eventos=[{"fecha": "x"}])
        with patch(self.GET) as get:
            guia = self.api.get(self._url(self.unica)).json()["guias"][0]
        get.assert_not_called()
        self.assertEqual((guia["estatus"], guia["eventos"], guia["descripcion"]), ("ENTREGADO", [], ""))
        self.assertIn("30 días", guia["mensaje"])
        reciente.refresh_from_db()
        self.assertEqual(reciente.eventos, [{"fecha": "x"}])

        RastreoGuia.objects.filter(pk=reciente.pk).update(fecha_estatus=timezone.now() - timedelta(days=40))
        call_command("purgar_rastreo_paqueteria", stdout=io.StringIO())
        reciente.refresh_from_db()
        viejo.refresh_from_db()
        self.assertEqual((reciente.eventos, viejo.estatus), ([], "ENTREGADO"))
        self.assertIsNotNone(reciente.eventos_purgados_en)


@override_settings(DHL_API_KEY="clave-falsa-de-prueba", RASTREO_TTL_MINUTOS=60, DHL_INTERVALO_SEGUNDOS=5,
                   DHL_LIMITE_DIARIO=250, RASTREO_REINTENTO_MINUTOS=15, RASTREO_PAUSA_LIMITE_MINUTOS=15,
                   RASTREO_PAUSA_CREDENCIAL_MINUTOS=60)
class RastreoFallasYGuiasEC1120Tests(TestCase):
    """EC-1120 (revisión): una guía que falla no bloquea a las demás, 401/429 pausan la
    paquetería, un 404 no borra el historial, guía general y guías repetidas por caja."""

    GET = RastreoDespachoDhlEC1120Tests.GET

    @classmethod
    def setUpTestData(cls):
        from wms.models import DespachoGuia, PackingCaja

        cls.d = _documentos_wms("RF")
        packing = cls.d["packing"]
        cls.cajas = [PackingCaja.objects.create(packing=packing, numero=n) for n in (1, 2, 3)]
        cls.tres = _despacho_wms(cls.d, packing, tipo_envio="PAQUETERIA", paqueteria="DHL", guia="G1")
        for caja, guia in zip(cls.cajas, ("G1", "G2", "G3")):
            DespachoGuia.objects.create(despacho=cls.tres, caja=caja, guia=guia)
        cls.unica = _despacho_wms(cls.d, packing, tipo_envio="PAQUETERIA", paqueteria="DHL", guia="U1")
        # Guía general distinta de las de caja, y una guía repetida en dos cajas.
        cls.mixto = _despacho_wms(cls.d, packing, tipo_envio="PAQUETERIA", paqueteria="DHL", guia="MASTER1")
        DespachoGuia.objects.create(despacho=cls.mixto, caja=cls.cajas[0], guia="P1")
        DespachoGuia.objects.create(despacho=cls.mixto, caja=cls.cajas[1], guia="P1")

    def setUp(self):
        self.api = _api_de(self.d["usuario"])

    def _url(self, despacho):
        return f"/api/v1/wms/despachos/{despacho.pk}/rastreo/"

    _liberar_intervalo = RastreoDespachoDhlEC1120Tests._liberar_intervalo
    _snapshot = RastreoDespachoDhlEC1120Tests._snapshot

    @staticmethod
    def _dhl(fallan=(), estado=500):
        def responder(url, params, **kwargs):
            guia = params["trackingNumber"]
            if guia in fallan:
                return _RespuestaDHL(estado, {"title": "Error", "status": estado})
            return _RespuestaDHL(200, _envio_dhl(guia))
        return responder

    def test_guia_que_falla_no_bloquea_a_las_demas(self):
        with patch(self.GET, side_effect=self._dhl(fallan={"G1"})) as get:
            primera = self.api.get(self._url(self.tres))
            self.assertEqual(primera.status_code, 502)  # sin ningún dato que mostrar
            for esperada in ("G2", "G3"):
                self._liberar_intervalo()
                resp = self.api.get(self._url(self.tres))
                self.assertEqual(resp.status_code, 200, resp.content)
                self.assertEqual(get.call_args.kwargs["params"]["trackingNumber"], esperada)
            self._liberar_intervalo()
            final = self.api.get(self._url(self.tres)).json()
        # G1 sigue en espera: la cuarta petición no llama.
        self.assertEqual(get.call_count, 3)
        self.assertEqual(final["mensaje"], "Las guías pendientes fallaron hace poco; se reintentarán más tarde.")
        g1, g2, g3 = final["guias"]
        self.assertEqual((g1["estatus"], g2["estatus"], g3["estatus"]), ("SIN_CONSULTAR", "EN_TRANSITO", "EN_TRANSITO"))
        self.assertIn("DHL respondió con un error. Se reintentará después de las", g1["mensaje"])

    def test_falla_de_una_guia_con_datos_conserva_su_rastreo(self):
        self._snapshot(self.unica, "U1", hace=timedelta(hours=2),
                       eventos=[{"fecha": "x", "estatus": "EN_TRANSITO"}])
        with patch(self.GET, side_effect=self._dhl(fallan={"U1"})):
            guia = self.api.get(self._url(self.unica)).json()["guias"][0]
        self.assertEqual((guia["estatus"], guia["descripcion"], len(guia["eventos"])), ("EN_TRANSITO", "Guardado", 1))
        self.assertTrue(guia["vencido"])
        self.assertIn("Se reintentará después de las", guia["mensaje"])

    def test_401_y_429_pausan_todas_las_llamadas(self):
        from django.utils import timezone
        from wms.models import CuotaRastreo, RastreoGuia

        for estado, minutos, texto in ((401, 60, "credencial"), (429, 15, "límite de consultas")):
            with self.subTest(estado=estado):
                CuotaRastreo.objects.all().delete()
                RastreoGuia.objects.all().delete()
                self._snapshot(self.unica, "U1", hace=timedelta(hours=2))
                self._snapshot(self.tres, "G1", hace=timedelta(hours=2))
                with patch(self.GET, side_effect=self._dhl(fallan={"U1"}, estado=estado)) as get:
                    resp = self.api.get(self._url(self.unica))
                    self.assertEqual(resp.status_code, 200)
                    self.assertIn(texto, resp.json()["mensaje"])
                    self._liberar_intervalo()
                    # Pausa global: ni la misma guía ni otro despacho llaman.
                    for despacho in (self.unica, self.tres):
                        data = self.api.get(self._url(despacho)).json()
                        self.assertIn("en pausa hasta las", data["mensaje"])
                self.assertEqual(get.call_count, 1)
                restante = (CuotaRastreo.objects.get().pausado_hasta - timezone.now()).total_seconds()
                self.assertAlmostEqual(restante, minutos * 60, delta=30)
                # La guía no queda castigada: la pausa es de la paquetería.
                self.assertIsNone(RastreoGuia.objects.get(guia="U1").reintentar_desde)

    def test_404_con_historial_lo_conserva(self):
        from django.utils import timezone
        from wms.models import RastreoGuia

        snapshot = self._snapshot(self.unica, "U1", hace=timedelta(hours=2),
                                  eventos=[{"fecha": "x", "estatus": "EN_TRANSITO"}])
        with patch(self.GET, return_value=_RespuestaDHL(404, _PROBLEMA_404)):
            guia = self.api.get(self._url(self.unica)).json()["guias"][0]
        self.assertEqual((guia["estatus"], guia["descripcion"], len(guia["eventos"])), ("EN_TRANSITO", "Guardado", 1))
        self.assertEqual(guia["mensaje"], "DHL ya no devuelve esta guía; se muestra el último rastreo guardado.")
        self.assertFalse(guia["vencido"])
        snapshot.refresh_from_db()
        self.assertGreater(snapshot.consultado_en, timezone.now() - timedelta(minutes=1))
        self.assertEqual(RastreoGuia.objects.filter(despacho=self.unica).count(), 1)

    def test_guia_general_distinta_y_guia_repetida_en_cajas(self):
        from wms.models import RastreoGuia

        with patch(self.GET, side_effect=self._dhl()) as get:
            primera = self.api.get(self._url(self.mixto)).json()
            self._liberar_intervalo()
            segunda = self.api.get(self._url(self.mixto)).json()
        self.assertEqual([c.kwargs["params"]["trackingNumber"] for c in get.call_args_list], ["P1", "MASTER1"])
        self.assertEqual([g["guia"] for g in primera["guias"]], ["P1", "MASTER1"])
        p1, master = segunda["guias"]
        self.assertEqual(p1["cajas"], [
            {"caja": self.cajas[0].pk, "caja_numero": 1}, {"caja": self.cajas[1].pk, "caja_numero": 2},
        ])
        self.assertEqual((p1["caja"], p1["caja_numero"]), (self.cajas[0].pk, 1))
        self.assertEqual((master["caja"], master["caja_numero"], master["cajas"]), (None, None, []))
        self.assertEqual((p1["estatus"], master["estatus"]), ("EN_TRANSITO", "EN_TRANSITO"))
        self.assertEqual(RastreoGuia.objects.filter(despacho=self.mixto).count(), 2)

    def test_200_malformado_es_falla_de_dhl_no_guia_no_encontrada(self):
        for cuerpo in ([], {"foo": 1}, {"shipments": "x"}, {"shipments": ["x"]}):
            with self.subTest(cuerpo=cuerpo):
                from wms.models import CuotaRastreo, RastreoGuia

                CuotaRastreo.objects.all().delete()
                RastreoGuia.objects.all().delete()
                with patch(self.GET, return_value=_RespuestaDHL(200, cuerpo)):
                    resp = self.api.get(self._url(self.unica))
                self.assertEqual(resp.status_code, 502)
                self.assertEqual(resp.json()["error"], "RASTREO_API_ERROR")
        RastreoGuia.objects.all().delete()
        CuotaRastreo.objects.all().delete()
        with patch(self.GET, return_value=_RespuestaDHL(200, {"shipments": []})):
            guia = self.api.get(self._url(self.unica)).json()["guias"][0]
        self.assertEqual(guia["estatus"], "NO_ENCONTRADA")

    def test_lectura_guardada_no_escribe_y_la_purga_va_con_la_llamada(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from django.utils import timezone
        from wms.models import RastreoGuia

        self._snapshot(self.unica, "U1")
        for n in range(3):  # entregadas de otros despachos, hace más de 30 días
            self._snapshot(self.tres, f"G{n + 1}", estatus="ENTREGADO",
                           fecha_estatus=timezone.now() - timedelta(days=31), eventos=[{"fecha": "x"}])
        # Servido de lo guardado: ni DHL ni escrituras.
        with patch(self.GET) as get, CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.api.get(self._url(self.unica)).status_code, 200)
        get.assert_not_called()
        escrituras = [q["sql"] for q in ctx.captured_queries
                      if q["sql"].split(" ", 1)[0] in ("UPDATE", "INSERT", "DELETE")]
        self.assertEqual(escrituras, [])
        self.assertEqual(RastreoGuia.objects.filter(estatus="ENTREGADO").exclude(eventos=[]).count(), 3)
        # Lo vencido de otro despacho tampoco se muestra al leer (sin escribir).
        guias = self.api.get(self._url(self.tres)).json()["guias"]
        self.assertTrue(all(g["eventos"] == [] for g in guias if g["estatus"] == "ENTREGADO"))
        self.assertEqual(RastreoGuia.objects.filter(estatus="ENTREGADO").exclude(eventos=[]).count(), 3)

        # La petición que sí llama a DHL purga en bloque, una vez.
        RastreoGuia.objects.filter(guia="U1").update(consultado_en=timezone.now() - timedelta(hours=2))
        with patch(self.GET, side_effect=self._dhl()), CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.api.get(self._url(self.unica)).status_code, 200)
        purgas = [q["sql"] for q in ctx.captured_queries
                  if q["sql"].startswith('UPDATE "rastreo_guias"') and '"eventos_purgados_en" IS NULL' in q["sql"]]
        self.assertEqual(len(purgas), 1)
        self.assertFalse(RastreoGuia.objects.filter(estatus="ENTREGADO").exclude(eventos=[]).exists())

    def test_sin_datos_durante_pausa_intervalo_o_tope_responde_el_error(self):
        """Contrato: 503/502 solo cuando no hay nada guardado. Sin datos, la petición que
        recibe el 429/401 y las siguientes (pausa, intervalo, tope) responden igual."""
        from wms.models import CuotaRastreo, RastreoGuia

        for estado, http, codigo in ((429, 503, "RASTREO_LIMITE"), (401, 502, "RASTREO_CREDENCIAL")):
            with self.subTest(estado=estado):
                CuotaRastreo.objects.all().delete()
                RastreoGuia.objects.all().delete()
                with patch(self.GET, side_effect=self._dhl(fallan={"U1"}, estado=estado)) as get:
                    primera = self.api.get(self._url(self.unica))
                    self._liberar_intervalo()
                    segunda = self.api.get(self._url(self.unica))
                self.assertEqual(get.call_count, 1)
                for resp in (primera, segunda):
                    self.assertEqual((resp.status_code, resp.json()["error"]), (http, codigo), resp.content)
                self.assertIn("en pausa hasta las", segunda.json()["detail"])

        # Intervalo y tope diario, sin nada guardado: 503 RASTREO_LIMITE.
        CuotaRastreo.objects.all().delete()
        RastreoGuia.objects.all().delete()
        with patch(self.GET, side_effect=self._dhl()):
            self.assertEqual(self.api.get(self._url(self.unica)).status_code, 200)
        resp = self.api.get(self._url(self.tres))  # < 5 s después
        self.assertEqual((resp.status_code, resp.json()["error"]), (503, "RASTREO_LIMITE"))
        self.assertIn("hace unos segundos", resp.json()["detail"])
        self._liberar_intervalo()
        CuotaRastreo.objects.update(llamadas=250)
        resp = self.api.get(self._url(self.tres))
        self.assertEqual((resp.status_code, resp.json()["error"]), (503, "RASTREO_LIMITE"))

    def test_con_datos_parciales_durante_la_pausa_responde_200(self):
        from django.utils import timezone
        from wms.models import CuotaRastreo

        self._snapshot(self.tres, "G1", hace=timedelta(hours=2))
        CuotaRastreo.objects.create(paqueteria="DHL", fecha=timezone.now().date(), pausa_codigo="RASTREO_CREDENCIAL",
                                    pausado_hasta=timezone.now() + timedelta(minutes=30), pausa_motivo="Credencial.")
        with patch(self.GET) as get:
            resp = self.api.get(self._url(self.tres))
        get.assert_not_called()
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertIn("en pausa hasta las", resp.json()["mensaje"])
        self.assertTrue(resp.json()["guias"][0]["vencido"])


class ReservaRastreoConcurrenteEC1120Tests(TransactionTestCase):
    """EC-1120: dos peticiones a la vez no pasan las dos el freno de ``CuotaRastreo``."""

    # Igual que ``LecturasRFIDOrdenDeConfirmacionTests``: sin ``serialized_rollback`` el
    # flush recrea los content types con otros ids y la siguiente clase serializada del
    # mismo worker choca al recargarlos.
    serialized_rollback = True

    def _fixture_teardown(self):
        super()._fixture_teardown()
        for alias in self._databases_names(include_mirrors=False):
            contenido = getattr(connections[alias], "_test_serialized_contents", None)
            if contenido:
                connections[alias].creation.deserialize_db_from_string(contenido)

    def _en_paralelo(self, cliente, ahora):
        import threading

        from django.db import connection
        from wms.services.rastreo.service import reservar_llamada

        barrera, resultados = threading.Barrier(2), []

        def reservar():
            try:
                barrera.wait()
                resultados.append(reservar_llamada(cliente, ahora))
            finally:
                connection.close()

        hilos = [threading.Thread(target=reservar) for _ in range(2)]
        for hilo in hilos:
            hilo.start()
        for hilo in hilos:
            hilo.join()
        return resultados

    def test_intervalo_y_tope_diario_atomicos(self):
        from types import SimpleNamespace

        from django.utils import timezone
        from wms.models import CuotaRastreo

        ahora = timezone.now()
        cliente = SimpleNamespace(paqueteria="DHL", limite_diario=250, intervalo_segundos=5)
        resultados = self._en_paralelo(cliente, ahora)
        self.assertEqual(sorted(r is None for r in resultados), [False, True], resultados)
        self.assertEqual(CuotaRastreo.objects.get().llamadas, 1)

        # Tope diario: con una llamada disponible y sin intervalo, solo una pasa.
        CuotaRastreo.objects.update(llamadas=249, ultima_llamada=None)
        sin_intervalo = SimpleNamespace(paqueteria="DHL", limite_diario=250, intervalo_segundos=0)
        resultados = self._en_paralelo(sin_intervalo, ahora + timedelta(minutes=1))
        self.assertEqual(sorted(r is None for r in resultados), [False, True], resultados)
        self.assertEqual(CuotaRastreo.objects.get().llamadas, 250)


class EstatusRastreoDhlEC1120Tests(SimpleTestCase):
    def test_mapeo_de_status_code(self):
        from wms.services.rastreo.dhl import estatus_de

        esperado = {
            "pre-transit": "PREPARACION", "transit": "EN_TRANSITO", "delivered": "ENTREGADO",
            "failure": "INCIDENCIA", "unknown": "DESCONOCIDO",
            # La spec avisa que el enum puede crecer: lo nuevo es no definido.
            "returned": "DESCONOCIDO", "": "DESCONOCIDO", None: "DESCONOCIDO",
        }
        for codigo, estatus in esperado.items():
            with self.subTest(codigo=codigo):
                self.assertEqual(estatus_de(codigo), estatus)

    def test_fechas_de_la_spec(self):
        from wms.services.rastreo.dhl import parse_fecha

        self.assertEqual(parse_fecha("2017-06-21T14:07:17+2:00").utcoffset(), timedelta(hours=2))
        self.assertEqual(parse_fecha("2017-06-21T14:07:00Z").utcoffset(), timedelta(0))
        self.assertIsNotNone(parse_fecha("2017-06-21T14:07:17").tzinfo)
        self.assertEqual(parse_fecha("2017-06-21").hour, 0)
        self.assertIsNone(parse_fecha("no es fecha"))
        self.assertIsNone(parse_fecha(""))

    def _cliente(self):
        from wms.services.rastreo.dhl import ClienteDHL

        with override_settings(DHL_API_KEY="clave-falsa-de-prueba", DHL_PAIS_ORIGEN="MX"):
            return ClienteDHL()

    def _elegir(self, envios, guia="ABC123"):
        return self._cliente()._respuesta(_RespuestaDHL(200), guia, {"shipments": envios})

    def test_descripcion_cae_a_status_y_prefiere_el_id_exacto(self):
        data = {"shipments": [
            {"id": "OTRA", "status": {"statusCode": "failure", "timestamp": "2026-01-01"}},
            {"id": "ABC", "service": "express",
             "status": {"statusCode": "transit", "status": "PROCESSED", "timestamp": "2026-01-02"}},
        ]}
        resultado = self._cliente()._respuesta(_RespuestaDHL(200), "ABC", data)
        self.assertEqual((resultado.estatus, resultado.descripcion), ("EN_TRANSITO", "PROCESSED"))

    def test_coincidencia_estricta_por_id_pieza_o_referencia_de_mexico(self):
        from wms.services.rastreo.exceptions import GuiaNoEncontrada

        ajeno = {"id": "X1", "service": "freight", "status": {"statusCode": "failure"}}
        mx = {"origin": {"address": {"countryCode": "mx"}}}
        # Sin espacios ni mayúsculas; id exacto sin país de origen en la respuesta: se acepta.
        por_id = {"id": " abc123 ", "service": "express", "status": {"statusCode": "pre-transit"}}
        por_id_mx = {**por_id, **mx, "status": {"statusCode": "failure"}}
        por_id_ajeno = {**por_id, "origin": {"address": {"countryCode": "TH"}}}
        por_pieza = {"id": "Z3", "status": {"statusCode": "transit"}, "details": {"pieceIds": ["P-1", "abc123"]}, **mx}
        pieza_ajena = {**por_pieza, "origin": {"address": {"countryCode": "TH"}}}
        ref_mx = {"id": "Y2", "status": {"statusCode": "delivered"},
                  "origin": {"address": {"addressLocality": "MONTERREY", "countryCode": "mx"}},
                  "details": {"references": [{"number": "OTRA"}, {"number": "ABC123", "type": "shipper-reference"}]}}
        ref_ajena = {**ref_mx, "id": "Y9", "status": {"statusCode": "failure"},
                     "origin": {"address": {"countryCode": "TH"}}}
        casos = {
            "id sin país": ([ajeno, por_id], "PREPARACION"),
            "id de México": ([ajeno, por_id_mx], "INCIDENCIA"),
            "pieza": ([ajeno, por_pieza], "EN_TRANSITO"),
            "referencia MX": ([ajeno, ref_mx], "ENTREGADO"),
            # Preferencia: id, luego pieza, luego referencia de México.
            "id antes que pieza y referencia": ([ref_mx, por_pieza, por_id], "PREPARACION"),
            "pieza antes que referencia": ([ref_mx, ajeno, por_pieza], "EN_TRANSITO"),
            "referencia MX antes que la ajena": ([ref_ajena, ref_mx], "ENTREGADO"),
        }
        for caso, (envios, estatus) in casos.items():
            with self.subTest(caso=caso):
                self.assertEqual(self._elegir(envios).estatus, estatus)

        rechazos = {
            "referencia de otro país": [ref_ajena],
            "id de otro país": [por_id_ajeno],
            # La excepción del id sin origen es solo de Express: los demás servicios
            # numeran por separado y el id puede ser de otro cliente.
            "id sin origen de ecommerce": [{**por_id, "service": "ecommerce-apac"}],
            "id sin origen de freight": [{**por_id, "service": "freight"}],
            "id sin origen de dgf": [{**por_id, "service": "dgf"}],
            "id sin origen sin servicio": [{"id": "ABC123", "status": {"statusCode": "transit"}}],
            "pieza de otro país (despacho 98)": [pieza_ajena, ref_ajena],
            "pieza sin origen": [{**por_pieza, "origin": None}],
            "referencia sin origen": [{**ref_mx, "origin": None}],
            "nada coincide (antes se tomaba el primero)": [ajeno, {"id": "Q", "status": {"statusCode": "transit"}}],
        }
        for caso, envios in rechazos.items():
            with self.subTest(caso=caso), self.assertRaises(GuiaNoEncontrada):
                self._elegir(envios)

    @override_settings(DHL_PAIS_ORIGEN="")
    def test_sin_pais_de_origen_solo_el_id_exacto_sin_origen(self):
        from wms.services.rastreo.dhl import ClienteDHL
        from wms.services.rastreo.exceptions import GuiaNoEncontrada

        mx = {"origin": {"address": {"countryCode": "MX"}}}
        rechazos = {
            "referencia": {"id": "Y2", **mx, "details": {"references": [{"number": "ABC123"}]}},
            "pieza": {"id": "Z3", **mx, "details": {"pieceIds": ["ABC123"]}},
            "id con país": {"id": "ABC123", **mx},
        }
        for caso, envio in rechazos.items():
            with self.subTest(caso=caso), self.assertRaises(GuiaNoEncontrada):
                ClienteDHL()._respuesta(_RespuestaDHL(200), "ABC123", {"shipments": [envio]})
        sin_origen = {"id": "ABC123", "service": "express", "status": {"statusCode": "transit"}}
        resultado = ClienteDHL()._respuesta(_RespuestaDHL(200), "ABC123", {"shipments": [sin_origen]})
        self.assertEqual(resultado.estatus, "EN_TRANSITO")

    def test_ubicacion_del_estatus_como_codigo_usa_la_del_ultimo_evento(self):
        """Forma real (servicio dgf): el estatus trae ``SGSIN`` y el evento "Singapore"."""
        from wms.services.rastreo.dhl import normalizar_envio

        envio = {
            "id": "7000000001", "service": "dgf",
            "status": {"timestamp": "2026-07-21T17:33:00+08:00",
                       "location": {"address": {"addressLocality": "SGSIN"}},
                       "statusCode": "delivered", "description": "Shipment Delivered"},
            "events": [
                {"timestamp": "2026-07-20T08:00:00+08:00",
                 "location": {"address": {"addressLocality": "Hong Kong", "countryCode": "HK"}},
                 "statusCode": "transit", "description": "Departed"},
                {"timestamp": "2026-07-21T17:33:00+08:00",
                 "location": {"address": {"addressLocality": "Singapore", "countryCode": "SG"}},
                 "statusCode": "delivered", "description": "Shipment Delivered"},
            ],
        }
        resultado = normalizar_envio(envio)
        self.assertEqual(resultado.ubicacion, "Singapore, SG")
        self.assertEqual(resultado.eventos[0].ubicacion, "Hong Kong, HK")

        sin_ubicacion = {**envio, "status": {**envio["status"], "location": None}}
        self.assertEqual(normalizar_envio(sin_ubicacion).ubicacion, "Singapore, SG")
        # Una ubicación legible del estatus se respeta.
        legible = {**envio, "status": {**envio["status"],
                                       "location": {"address": {"addressLocality": "Changi"}}}}
        self.assertEqual(normalizar_envio(legible).ubicacion, "Changi")
        # Sin eventos legibles queda el código.
        solo_codigo = {**envio, "events": []}
        self.assertEqual(normalizar_envio(solo_codigo).ubicacion, "SGSIN")

    def test_ubicacion_sin_pais_repetido(self):
        from wms.services.rastreo.dhl import _ubicacion

        casos = {
            ("CUAUHTEMOC - DF - MEXICO", "MX"): "CUAUHTEMOC - DF - MEXICO",
            ("Ciudad de México", "MX"): "Ciudad de México",
            ("MONTERREY MX", "MX"): "MONTERREY MX",
            ("MONTERREY", "MX"): "MONTERREY, MX",
            ("Singapore", "SG"): "Singapore, SG",
        }
        for (localidad, pais), esperado in casos.items():
            with self.subTest(localidad=localidad):
                self.assertEqual(_ubicacion({"address": {"addressLocality": localidad, "countryCode": pais}}), esperado)

    def test_guia_express_real_sin_origen_se_acepta(self):
        """Forma real de las guías de Lazzar (despacho 104): Express, ``id`` igual a la
        guía, sin ``origin.address.countryCode``, la guía no está en ``pieceIds``."""
        envio = {
            "id": "5000000001", "service": "express",
            "origin": {"address": {"addressLocality": "QUERETARO - QT - MEXICO"}},
            "destination": {"address": {"addressLocality": "CUAUHTEMOC - DF - MEXICO"}},
            "status": {"timestamp": "2026-12-09T10:41:00-06:00",
                       "location": {"address": {"addressLocality": "CUAUHTEMOC - DF - MEXICO", "countryCode": "MX"}},
                       "statusCode": "delivered", "description": "Envío entregado"},
            "details": {"totalNumberOfPieces": 1, "pieceIds": ["JD000000000000000001"]},
            "events": [],
        }
        resultado = self._cliente()._respuesta(_RespuestaDHL(200), "5000000001", {"shipments": [envio]})
        self.assertEqual((resultado.estatus, resultado.ubicacion), ("ENTREGADO", "CUAUHTEMOC - DF - MEXICO"))

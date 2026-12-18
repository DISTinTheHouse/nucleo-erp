"""Carga del catálogo oficial de materia prima (``cargar_materia_prima``)."""

import shutil
import tempfile
from decimal import Decimal
from io import StringIO
from pathlib import Path

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase
from openpyxl import Workbook, load_workbook

from auditoria.models import AuditoriaEvento
from catalogo.carga_materia_prima import ENCABEZADOS, CargaMateriaPrima, clasificar, leer_plantilla
from catalogo.models import CategoriaProducto, Color, Producto, ProductoVariante, TipoProducto
from nucleo.models import Empresa, Impuesto, UnidadMedida

CLAVES = {"BLA", "MAR", "NEG", "AZU", "AMA", "LIL", "ESP", "NAR"}


class ClasificarTests(SimpleTestCase):
    def tipo(self, codigos, cod):
        return clasificar(codigos, CLAVES)[cod]

    def test_con_guion_la_raiz_llega_hasta_el_ultimo_guion(self):
        c = clasificar(["1CONFO-", "1CONFO-BLA", "1CONFO-CH", "1CONFO-NEGMAR", "1CONFO-XYZ"], CLAVES)
        self.assertEqual(c["1CONFO-"].tipo, "MAESTRO")
        self.assertEqual((c["1CONFO-BLA"].tipo, c["1CONFO-BLA"].raiz, c["1CONFO-BLA"].clave), ("VARIANTE", "1CONFO-", "BLA"))
        self.assertEqual(c["1CONFO-CH"].tipo, "OMITIDO")
        self.assertIn("no lleva talla", c["1CONFO-CH"].motivo)
        self.assertIn("Combinación de dos colores", c["1CONFO-NEGMAR"].motivo)
        self.assertIn("'XYZ' no es la clave Proscai", c["1CONFO-XYZ"].motivo)

    def test_codigos_literales_con_punto_diagonal_y_raiz_implicita(self):
        c = clasificar(["2CES1.50-MAR", "2C11/2", "2CE7C44MAR", "2CE7C44NEG"], CLAVES)
        self.assertEqual((c["2CES1.50-MAR"].raiz, c["2CES1.50-MAR"].clave), ("2CES1.50-", "MAR"))
        self.assertEqual(c["2C11/2"].tipo, "MAESTRO")
        self.assertEqual((c["2CE7C44MAR"].tipo, c["2CE7C44MAR"].raiz), ("VARIANTE", "2CE7C44"))

    def test_sin_guion_con_renglon_de_raiz(self):
        c = clasificar(["2CMO18", "2CMO18MAR", "2CMO18 BLA", "2CMO18XYZ"], CLAVES)
        self.assertEqual((c["2CMO18MAR"].tipo, c["2CMO18MAR"].raiz), ("VARIANTE", "2CMO18"))
        self.assertEqual(c["2CMO18 BLA"].tipo, "OMITIDO")
        self.assertIn("espacios", c["2CMO18 BLA"].motivo)
        self.assertEqual(c["2CMO18XYZ"].tipo, "OMITIDO")

    def test_raiz_implicita_mas_corta_que_un_maestro_no_se_inventa(self):
        # '2CESP' es CIERRE ESPIRAL..., no '2C' + ESPECIAL; y '2CING' no queda tras una raíz '2C'.
        c = clasificar(["2CESP", "2CING"], CLAVES)
        self.assertEqual(c["2CESP"].tipo, "MAESTRO")
        self.assertEqual(c["2CING"].tipo, "MAESTRO")

    def test_color_mas_talla_se_omite(self):
        codigos = ["3ERAZU", "3ERAZUCH", "3ERAMAM", "2CIN78", "2CIN78NAR2XC", "2CES40", "2CES40LIL", "2CES40LIL14"]
        c = clasificar(codigos, CLAVES | {"MAM", "L14"})
        self.assertEqual(c["3ERAZU"].tipo, "MAESTRO")  # '3ER' es más corta que cualquier maestro
        for cod in ("3ERAZUCH", "3ERAMAM", "2CIN78NAR2XC", "2CES40LIL14"):
            self.assertEqual(c[cod].tipo, "OMITIDO", cod)
            self.assertIn("talla", c[cod].motivo, cod)
        self.assertEqual(c["2CES40LIL"].tipo, "VARIANTE")

    def test_articulo_mas_otro_color_y_maestro_con_sus_colores(self):
        c = clasificar(["2CEF15", "2CEF15BLA", "2CEF15BLAMAR", "2CING", "2CING18", "2CING18MAR"], CLAVES)
        self.assertIn("Combinación de dos colores", c["2CEF15BLAMAR"].motivo)
        self.assertEqual(c["2CING18"].tipo, "MAESTRO")  # tiene artículos de color: es maestro
        self.assertEqual((c["2CING18MAR"].tipo, c["2CING18MAR"].raiz), ("VARIANTE", "2CING18"))


def _fila(cod, nombre, categoria="AVIOS", unidad="PZA", precio="", activo="SI", tipo="MP", descripcion="", impuesto="IVA 16%", sat_ps="", sat_u=""):
    return [cod, nombre, descripcion, tipo, categoria, unidad, impuesto, sat_ps, sat_u, precio, activo]


class CargaMateriaPrimaTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="mp-lazzar", razon_social="Lazzar MP SA")
        cls.otra = Empresa.objects.create(codigo="mp-otra", razon_social="Otra MP SA")
        cls.mp, _ = TipoProducto.objects.get_or_create(codigo="MP", defaults={"nombre": "Materia prima"})
        cls.pt, _ = TipoProducto.objects.get_or_create(codigo="PT", defaults={"nombre": "Producto terminado"})
        cls.telas = CategoriaProducto.objects.create(empresa=cls.empresa, nombre="TELAS", codigo="TEL", descripcion="Telas")
        cls.avios = CategoriaProducto.objects.create(empresa=cls.empresa, nombre="AVIOS", codigo="AVI", descripcion="Avíos")
        CategoriaProducto.objects.create(empresa=cls.otra, nombre="TELAS", codigo="TEL", descripcion="Telas")
        cls.pza, _ = UnidadMedida.objects.get_or_create(clave="PZA", defaults={"nombre": "Pieza"})
        cls.mtr, _ = UnidadMedida.objects.get_or_create(clave="MTR", defaults={"nombre": "Metro"})
        cls.iva = Impuesto.objects.create(codigo="IVA16MP", nombre="IVA 16%", tasa=Decimal("0.16"))
        cls.colores = {
            clave: Color.objects.create(nombre=nombre, codigo=clave, codigo_hex="#000000", cod_proscai=clave)
            for clave, nombre in (("BLA", "BLANCO"), ("MAR", "MARINO"), ("NEG", "NEGRO"), ("ESP", "ESPECIAL"))
        }
        # Ya existentes en la empresa: un maestro con huecos y su variante sin cod_proscai.
        cls.existente = Producto.objects.create(
            empresa=cls.empresa, nombre="Existente", cod_proscai="2EXIS-", tipo=cls.mp, descripcion="", precio_base=None,
        )
        cls.var_existente = ProductoVariante.objects.create(
            empresa=cls.empresa, producto=cls.existente, color=cls.colores["BLA"], sku="2EXIS-BLA", cod_proscai="",
            precio_base=Decimal("9.00"),
        )
        # Un SKU que ya es de otro producto y un código casi igual (minúsculas).
        cls.ajeno = Producto.objects.create(empresa=cls.empresa, nombre="Ajeno", cod_proscai="2AJENO", tipo=cls.mp)
        ProductoVariante.objects.create(
            empresa=cls.empresa, producto=cls.ajeno, color=cls.colores["MAR"], sku="2OTRO-MAR", precio_base=1,
        )
        Producto.objects.create(empresa=cls.empresa, nombre="Casi", cod_proscai="2casi-", tipo=cls.mp)
        # La otra empresa ya tiene 1CONFO-: no cuenta para esta carga.
        cls.de_otra = Producto.objects.create(empresa=cls.otra, nombre="Confort otra", cod_proscai="1CONFO-", tipo=cls.mp)

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def plantilla(self, filas):
        libro = Workbook()
        hoja = libro.active
        hoja.title = "Productos"
        hoja.append(list(ENCABEZADOS))
        for fila in filas:
            hoja.append(fila)
        ruta = self.dir / "plantilla.xlsx"
        libro.save(ruta)
        return ruta

    FILAS = [
        _fila("1CONFO-", "TELA CONFORT", categoria="TELAS", unidad="MTS", precio="100"),
        _fila("1CONFO-BLA", "TELA CONFORT BLANCO", categoria="TELAS", unidad="MTS"),
        _fila("1CONFO-MAR", "TELA CONFORT MARINO", categoria="TELAS", unidad="MTS", precio="110.50"),
        _fila("1CONFO-NEG", "TELA CONFORT NEGRO", categoria="TELAS", unidad="PZA", precio="1"),
        _fila("1CONFO-CH", "TELA CONFORT CH", categoria="TELAS", unidad="MTS", precio="1"),
        _fila("1CONFO-NEGMAR", "TELA CONFORT NEG/MAR", categoria="TELAS", unidad="MTS", precio="1"),
        _fila("1CONFO-XYZ", "TELA CONFORT XYZ", categoria="TELAS", unidad="MTS", precio="1"),
        _fila("2CE7C44MAR", "CIERRE C7 44 MARINO", precio="5"),
        _fila("2CE7C44NEG", "CIERRE C7 44 NEGRO", precio="6", activo="NO"),
        _fila("2CESP", "CIERRE ESPIRAL C5 SEP JAL PLATA", precio="2"),
        _fila("2C11/2", "CINTA POPOTILLO DE 1 1/2", unidad="MTS"),
        _fila("2CMO18", "CIERRE MOLDEADO FIJO 18", precio="3"),
        _fila("2CMO18MAR", "CIERRE MOLDEADO FIJO 18 MARINO"),
        _fila("2CMO18 BLA", "CIERRE MOLDEADO FIJO 18 BLANCO", precio="3"),
        _fila("2SINP-", "SIN PRECIO"),
        _fila("2SINP-BLA", "SIN PRECIO BLANCO"),
        _fila("2EXIS-", "Otro nombre", precio="7", descripcion="nueva"),
        _fila("2EXIS-BLA", "Otro nombre blanco", precio="8"),
        _fila("2OTRO-", "OTRO"),
        _fila("2OTRO-MAR", "OTRO MARINO", precio="4"),
        _fila("2CASI-", "CASI", precio="1"),
        _fila("2PT-", "ES PT", tipo="PT", precio="1"),
        _fila("2SAT-", "CON SAT INEXISTENTE", precio="1", sat_ps="99999999"),
    ]

    def cargar(self, aplicar=True, filas=None):
        carga = CargaMateriaPrima(leer_plantilla(self.plantilla(filas or self.FILAS)), self.empresa)
        return carga.ejecutar(aplicar=aplicar)

    def omitido(self, carga, cod):
        motivos = [o["motivo"] for o in carga.omitidos if o["codigo"] == cod]
        self.assertEqual(len(motivos), 1, f"{cod}: {motivos}")
        return motivos[0]

    def test_carga_real_productos_variantes_y_omitidos(self):
        carga = self.cargar()
        self.assertEqual(carga.errores, [])
        self.assertTrue(carga.aplicado)

        confo = Producto.objects.get(empresa=self.empresa, cod_proscai="1CONFO-")
        self.assertEqual((confo.nombre, confo.tipo_id, confo.categoria_producto_id), ("TELA CONFORT", self.mp.pk, self.telas.pk))
        self.assertEqual(confo.unidad_medida_id, self.mtr.pk)  # MTS de Proscai = MTR
        self.assertEqual((confo.impuesto_id, confo.precio_base, confo.es_compras), (self.iva.pk, Decimal("100.00"), True))
        bla = ProductoVariante.objects.get(empresa=self.empresa, sku="1CONFO-BLA")
        self.assertEqual((bla.producto_id, bla.color.cod_proscai, bla.talla_id), (confo.pk, "BLA", None))
        self.assertEqual((bla.cod_proscai, bla.precio_base), ("1CONFO-BLA", Decimal("100.00")))  # hereda el del maestro
        self.assertEqual(bla.nombre, "TELA CONFORT - BLANCO")
        self.assertEqual(ProductoVariante.objects.get(sku="1CONFO-MAR").precio_base, Decimal("110.50"))
        self.assertIn("unidad 'PZA' no es la de su maestro", self.omitido(carga, "1CONFO-NEG"))
        self.assertIn("no lleva talla", self.omitido(carga, "1CONFO-CH"))
        self.assertIn("Combinación de dos colores", self.omitido(carga, "1CONFO-NEGMAR"))
        self.assertIn("'XYZ' no es la clave Proscai", self.omitido(carga, "1CONFO-XYZ"))
        self.assertEqual(dict(carga.claves_faltantes), {"XYZ": ["1CONFO-XYZ"]})

        # Maestro sin renglón: nombre común de sus artículos, sin precio; activo si alguno lo está.
        c7 = Producto.objects.get(empresa=self.empresa, cod_proscai="2CE7C44")
        self.assertEqual((c7.nombre, c7.precio_base, c7.activo, c7.es_compras), ("CIERRE C7 44", None, True, True))
        neg = ProductoVariante.objects.get(sku="2CE7C44NEG")
        self.assertEqual((neg.producto_id, neg.activo, neg.precio_base), (c7.pk, False, Decimal("6.00")))

        # Maestros sin variantes y códigos literales.
        self.assertTrue(Producto.objects.filter(empresa=self.empresa, cod_proscai="2CESP").exists())
        self.assertFalse(Producto.objects.filter(cod_proscai="2C").exists())
        self.assertEqual(Producto.objects.get(empresa=self.empresa, cod_proscai="2C11/2").precio_base, None)
        self.assertEqual(ProductoVariante.objects.get(sku="2CMO18MAR").precio_base, Decimal("3.00"))
        self.assertIn("espacios", self.omitido(carga, "2CMO18 BLA"))
        self.assertIn("Sin precio_base", self.omitido(carga, "2SINP-BLA"))
        self.assertTrue(Producto.objects.filter(empresa=self.empresa, cod_proscai="2SINP-").exists())

        # Existentes: se llenan huecos, no se pisa lo que ya tiene valor.
        self.existente.refresh_from_db()
        self.assertEqual((self.existente.nombre, self.existente.descripcion), ("Existente", "nueva"))
        self.assertEqual((self.existente.precio_base, self.existente.es_compras), (Decimal("7.00"), True))
        self.assertEqual(self.existente.categoria_producto_id, self.avios.pk)
        self.var_existente.refresh_from_db()
        self.assertEqual((self.var_existente.cod_proscai, self.var_existente.precio_base), ("2EXIS-BLA", Decimal("9.00")))
        plan = carga.productos["2EXIS-"]
        self.assertEqual(plan.accion, "actualizar")
        self.assertEqual(plan.diferencias["nombre"], ("Existente", "Otro nombre"))

        self.assertIn("ya existe en el producto", self.omitido(carga, "2OTRO-MAR"))
        self.assertIn("salvo mayúsculas o espacios", self.omitido(carga, "2CASI-"))
        self.assertIn("Tipo 'PT' no es MP", self.omitido(carga, "2PT-"))
        self.assertFalse(Producto.objects.filter(cod_proscai__in=["2CASI-", "2PT-"]).exists())
        self.assertIsNone(Producto.objects.get(empresa=self.empresa, cod_proscai="2SAT-").sat_prodserv_id)
        self.assertTrue(any("99999999" in o["detalle"] for o in carga.observaciones))

        # La otra empresa no se toca y tiene su propio 1CONFO-.
        self.de_otra.refresh_from_db()
        self.assertEqual((self.de_otra.nombre, self.de_otra.empresa_id), ("Confort otra", self.otra.pk))
        self.assertEqual(Producto.objects.filter(cod_proscai="1CONFO-").count(), 2)

        v = carga.verificacion
        self.assertEqual(v["fallas"], [])
        self.assertEqual(v["variantes_ligadas_a_su_maestro"], v["variantes_esperadas"])
        self.assertEqual(carga.verificacion_posterior["fallas"], [])
        antes, despues = carga.conteos["antes"], carga.conteos["despues"]
        for tabla in ("inventarios.Existencia", "inventarios.MovimientoInventario", "compras.OrdenCompra", "produccion.OrdenProduccion"):
            self.assertEqual(antes[tabla], despues[tabla], tabla)

    def test_segunda_corrida_no_duplica(self):
        self.cargar()
        productos, variantes = Producto.objects.count(), ProductoVariante.objects.count()
        carga = self.cargar()
        self.assertEqual(carga.errores, [])
        self.assertEqual((Producto.objects.count(), ProductoVariante.objects.count()), (productos, variantes))
        resumen = carga.resumen()
        self.assertEqual((resumen["productos_crear"], resumen["variantes_crear"]), (0, 0))
        self.assertEqual((resumen["productos_actualizar"], resumen["variantes_actualizar"]), (0, 0))

    def test_simulacion_no_guarda_nada(self):
        productos, variantes = Producto.objects.count(), ProductoVariante.objects.count()
        carga = self.cargar(aplicar=False)
        self.assertEqual(carga.errores, [])
        self.assertFalse(carga.aplicado)
        self.assertGreater(carga.resumen()["productos_crear"], 0)
        self.assertEqual(carga.verificacion["fallas"], [])
        self.assertEqual((Producto.objects.count(), ProductoVariante.objects.count()), (productos, variantes))
        self.existente.refresh_from_db()
        self.assertIsNone(self.existente.precio_base)

    def test_sin_tipo_mp_no_escribe(self):
        TipoProducto.objects.filter(codigo="MP").update(codigo="MPX")
        carga = self.cargar()
        self.assertTrue(carga.errores)
        self.assertFalse(carga.aplicado)
        self.assertFalse(Producto.objects.filter(cod_proscai="1CONFO-", empresa=self.empresa).exists())

    def test_comando_simula_aplica_y_audita(self):
        ruta = self.plantilla(self.FILAS)
        reporte = self.dir / "reporte.xlsx"
        salida = StringIO()
        call_command("cargar_materia_prima", str(ruta), "--empresa", "mp-lazzar", "--reporte", str(reporte), stdout=salida)
        self.assertIn("SIMULACIÓN", salida.getvalue())
        self.assertFalse(Producto.objects.filter(empresa=self.empresa, cod_proscai="1CONFO-").exists())
        self.assertIn("Omitidos", load_workbook(reporte).sheetnames)

        salida = StringIO()
        call_command("cargar_materia_prima", str(ruta), "--empresa", "mp-lazzar", "--aplicar", stdout=salida)
        self.assertIn("CARGA APLICADA Y VERIFICADA", salida.getvalue())
        self.assertTrue(Producto.objects.filter(empresa=self.empresa, cod_proscai="1CONFO-").exists())
        evento = AuditoriaEvento.objects.get(empresa=self.empresa, modulo="catalogo", tabla="productos")
        self.assertIn("1CONFO-", evento.despues_json["productos_creados"])

    def test_comando_rechaza_empresa_ambigua_o_inexistente(self):
        ruta = self.plantilla(self.FILAS)
        with self.assertRaises(CommandError):
            call_command("cargar_materia_prima", str(ruta), "--empresa", "no-existe", stdout=StringIO())
        with self.assertRaises(CommandError):
            call_command("cargar_materia_prima", str(ruta), "--empresa", "MP SA", stdout=StringIO())

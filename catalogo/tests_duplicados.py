"""Diagnóstico de productos y variantes repetidos y baja de los sobrantes sin uso."""

from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from auditoria.models import AuditoriaEvento
from catalogo.duplicados import DiagnosticoDuplicados, huella_ids
from catalogo.models import Color, Producto, ProductoVariante, TipoProducto
from inventarios.models import Almacen, Existencia
from nucleo.models import Empresa


class DuplicadosTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="dup-lazzar", razon_social="Lazzar Dup SA")
        cls.otra = Empresa.objects.create(codigo="dup-otra", razon_social="Otra Dup SA")
        cls.mp, _ = TipoProducto.objects.get_or_create(codigo="MP", defaults={"nombre": "Materia prima"})
        cls.pt, _ = TipoProducto.objects.get_or_create(codigo="PT", defaults={"nombre": "Producto terminado"})
        cls.bla = Color.objects.create(nombre="BLANCO", codigo="BLA", codigo_hex="#FFFFFF", cod_proscai="BLX")
        cls.neg = Color.objects.create(nombre="NEGRO", codigo="NEG", codigo_hex="#000000", cod_proscai="NGX")
        P = lambda cod, **kw: Producto.objects.create(empresa=kw.pop("empresa", cls.empresa), nombre=cod, cod_proscai=cod, tipo=kw.pop("tipo", cls.mp), **kw)
        # A: el primero tiene una variante (uso) -> se conserva; el segundo sin uso -> baja.
        cls.a1, cls.a2 = P("A-"), P("A-")
        ProductoVariante.objects.create(empresa=cls.empresa, producto=cls.a1, color=cls.bla, sku="A-BLA", precio_base=1)
        # B: ninguno con uso -> se conserva el más antiguo, baja el otro.
        cls.b1, cls.b2 = P("B-"), P("B-")
        # C: uno ya dado de baja -> resuelto.
        cls.c1, cls.c2 = P("C-"), P("C-", activo=False)
        # D: los dos con uso (existencia y variante) -> fusionar a mano.
        cls.d1, cls.d2 = P("D-"), P("D-")
        almacen = Almacen.objects.create(empresa=cls.empresa, codigo="ALM-DUP", nombre="Almacén dup")
        Existencia.objects.create(producto=cls.d1, almacen=almacen, cantidad=Decimal("5"))
        ProductoVariante.objects.create(empresa=cls.empresa, producto=cls.d2, color=cls.bla, sku="D-BLA", precio_base=1)
        # E: tipos distintos -> no se propone nada.
        cls.e1, cls.e2 = P("E-"), P("E-", tipo=cls.pt)
        # F: casi iguales (mayúsculas) -> informativo.
        cls.f1, cls.f2 = P("F-x"), P("F-X")
        # Variantes del mismo producto, color y talla.
        cls.g = P("G-")
        ProductoVariante.objects.create(empresa=cls.empresa, producto=cls.g, color=cls.neg, sku="G-NEG", precio_base=1)
        ProductoVariante.objects.create(empresa=cls.empresa, producto=cls.g, color=cls.neg, sku="G-NEG2", precio_base=1)
        # H-BLA: el artículo como producto propio (con existencia) y como variante de H-.
        cls.h_art = P("H-BLA")
        Existencia.objects.create(producto=cls.h_art, almacen=almacen, cantidad=Decimal("7.5"))
        cls.h = P("H-")
        cls.h_var = ProductoVariante.objects.create(empresa=cls.empresa, producto=cls.h, color=cls.bla, sku="H-BLA", precio_base=1)
        # Otra empresa con el mismo código: no cuenta.
        P("B-", empresa=cls.otra)

    def grupo(self, diag, valor, criterio="cod_proscai"):
        return next(g for g in diag.grupos_productos if g.valor == valor and g.criterio == criterio)

    def test_diagnostico_clasifica_y_propone(self):
        diag = DiagnosticoDuplicados(self.empresa).calcular()
        a = self.grupo(diag, "A-")
        self.assertEqual((a.estado, a.conserva, a.bajas), ("baja propuesta", self.a1, [self.a2]))
        b = self.grupo(diag, "B-")
        self.assertEqual((b.estado, b.conserva, b.bajas), ("baja propuesta", self.b1, [self.b2]))
        self.assertEqual(len(b.registros), 2)  # el de la otra empresa no entra
        self.assertEqual(self.grupo(diag, "C-").estado, "resuelto")
        d = self.grupo(diag, "D-")
        self.assertEqual((d.estado, d.bajas), ("fusionar a mano", []))
        usos = {r.obj.pk: r.uso for r in d.registros}
        self.assertEqual(usos[self.d1.pk], {"inventarios.Existencia.producto": 1})
        self.assertEqual(usos[self.d2.pk], {"catalogo.ProductoVariante.producto": 1})
        self.assertEqual(self.grupo(diag, "E-").estado, "tipos distintos")
        self.assertEqual(self.grupo(diag, "F-X", "cod_proscai salvo mayúsculas/espacios").estado, "informativo")
        combo = [g for g in diag.grupos_variantes if g.criterio == "producto + color + talla"]
        self.assertEqual([sorted(r.obj.sku for r in g.registros) for g in combo], [["G-NEG", "G-NEG2"]])
        (rp, rv), = diag.producto_y_variante
        self.assertEqual((rp.obj, rv.obj, diag.cantidades_p[self.h_art.pk]), (self.h_art, self.h_var, Decimal("7.5")))
        self.assertEqual(rp.uso, {"inventarios.Existencia.producto": 1})
        t = diag.totales
        self.assertEqual((t["codigos_que_son_producto_y_variante"], t["  de_ellos_con_existencia_distinta_de_cero"]), (1, 1))
        self.assertEqual((t["codigos_de_producto_repetidos"], t["productos_a_dar_de_baja"]), (5, 2))
        self.assertEqual((t["skus_de_variante_identicos"], t["variantes_mismo_producto_color_talla"]), (0, 1))

    def test_diagnostico_solo_lee(self):
        activos = Producto.objects.filter(activo=True).count()
        salida = StringIO()
        call_command("diagnosticar_duplicados", "--empresa", "dup-lazzar", stdout=salida)
        self.assertIn("DIAGNÓSTICO (sólo lectura)", salida.getvalue())
        self.assertIn("PRODUCTOS — BAJA PROPUESTA (2)", salida.getvalue())
        self.assertEqual(Producto.objects.filter(activo=True).count(), activos)
        self.assertFalse(AuditoriaEvento.objects.filter(empresa=self.empresa).exists())

    def test_baja_simulada_no_guarda_y_aplicada_solo_sobrantes_sin_uso(self):
        salida = StringIO()
        call_command("diagnosticar_duplicados", "--empresa", "dup-lazzar", "--dar-de-baja", stdout=salida)
        self.assertIn("SIMULACIÓN", salida.getvalue())
        self.assertTrue(Producto.objects.get(pk=self.a2.pk).activo)

        salida = StringIO()
        call_command("diagnosticar_duplicados", "--empresa", "dup-lazzar", "--dar-de-baja", "--aplicar", stdout=salida)
        self.assertIn("BAJA APLICADA Y VERIFICADA: 2 productos", salida.getvalue())
        activos = dict(Producto.objects.filter(empresa=self.empresa).values_list("pk", "activo"))
        self.assertEqual((activos[self.a2.pk], activos[self.b2.pk]), (False, False))
        for p in (self.a1, self.b1, self.c1, self.d1, self.d2, self.e1, self.e2, self.f1, self.f2):
            self.assertTrue(activos[p.pk], p.cod_proscai)
        self.assertTrue(Producto.objects.filter(empresa=self.otra, cod_proscai="B-", activo=True).exists())
        evento = AuditoriaEvento.objects.get(empresa=self.empresa, modulo="catalogo", accion="UPDATE")
        self.assertEqual(evento.despues_json["productos"], sorted([self.a2.pk, self.b2.pk]))
        # Nada se borra.
        self.assertEqual(Producto.objects.filter(pk__in=[self.a2.pk, self.b2.pk]).count(), 2)

        # Segunda corrida: ya no hay nada que dar de baja.
        salida = StringIO()
        call_command("diagnosticar_duplicados", "--empresa", "dup-lazzar", "--dar-de-baja", "--aplicar", stdout=salida)
        self.assertIn("BAJA APLICADA Y VERIFICADA: 0 productos", salida.getvalue())

    def test_solo_ids_exige_exactamente_la_lista_aprobada(self):
        with self.assertRaises(CommandError):
            call_command(
                "diagnosticar_duplicados", "--empresa", "dup-lazzar", "--dar-de-baja", "--aplicar",
                "--solo-ids", str(self.a2.pk), stdout=StringIO(),
            )
        self.assertTrue(Producto.objects.get(pk=self.a2.pk).activo)
        with self.assertRaises(CommandError):
            call_command("diagnosticar_duplicados", "--empresa", "dup-lazzar", "--dar-de-baja", "--aplicar", "--solo-ids", "", stdout=StringIO())
        salida = StringIO()
        call_command(
            "diagnosticar_duplicados", "--empresa", "dup-lazzar", "--dar-de-baja", "--aplicar",
            "--solo-ids", f"{self.b2.pk}, {self.a2.pk}", stdout=salida,
        )
        self.assertIn("BAJA APLICADA Y VERIFICADA: 2 productos", salida.getvalue())
        self.assertFalse(Producto.objects.filter(pk__in=[self.a2.pk, self.b2.pk], activo=True).exists())

    def test_baja_temporal_de_variantes_duplicadas(self):
        # I-BLA: su único producto está inactivo -> la variante no entra.
        i_art = Producto.objects.create(empresa=self.empresa, nombre="I-BLA", cod_proscai="I-BLA", tipo=self.mp, activo=False)
        i = Producto.objects.create(empresa=self.empresa, nombre="I-", cod_proscai="I-", tipo=self.mp)
        i_var = ProductoVariante.objects.create(empresa=self.empresa, producto=i, color=self.bla, sku="I-BLA", precio_base=1)
        # J-BLA: la variante ya tiene existencia -> no entra.
        Producto.objects.create(empresa=self.empresa, nombre="J-BLA", cod_proscai="J-BLA", tipo=self.mp)
        j = Producto.objects.create(empresa=self.empresa, nombre="J-", cod_proscai="J-", tipo=self.mp)
        j_var = ProductoVariante.objects.create(empresa=self.empresa, producto=j, color=self.bla, sku="J-BLA", precio_base=1)
        Existencia.objects.create(producto=j, producto_variante=j_var, almacen=Almacen.objects.get(codigo="ALM-DUP"), cantidad=0)
        huella = huella_ids([self.h_var.pk])

        salida = StringIO()
        call_command("diagnosticar_duplicados", "--empresa", "dup-lazzar", "--baja-variantes-duplicadas", stdout=salida)
        self.assertIn(f"Variantes: 1 | huella: {huella}", salida.getvalue())
        self.assertIn("SIMULACIÓN", salida.getvalue())
        self.assertTrue(ProductoVariante.objects.get(pk=self.h_var.pk).activo)

        with self.assertRaises(CommandError):  # sin huella no se aplica
            call_command("diagnosticar_duplicados", "--empresa", "dup-lazzar", "--baja-variantes-duplicadas", "--aplicar", stdout=StringIO())
        with self.assertRaises(CommandError):  # huella distinta: no se guarda nada
            call_command(
                "diagnosticar_duplicados", "--empresa", "dup-lazzar", "--baja-variantes-duplicadas", "--aplicar",
                "--solo-huella", huella_ids([self.h_var.pk, j_var.pk]), stdout=StringIO(),
            )
        self.assertTrue(ProductoVariante.objects.get(pk=self.h_var.pk).activo)

        salida = StringIO()
        call_command(
            "diagnosticar_duplicados", "--empresa", "dup-lazzar", "--baja-variantes-duplicadas", "--aplicar",
            "--solo-huella", huella, stdout=salida,
        )
        self.assertIn("BAJA APLICADA Y VERIFICADA: 1 variantes", salida.getvalue())
        activas = dict(ProductoVariante.objects.filter(pk__in=[self.h_var.pk, i_var.pk, j_var.pk]).values_list("pk", "activo"))
        self.assertEqual(activas, {self.h_var.pk: False, i_var.pk: True, j_var.pk: True})
        self.assertTrue(Producto.objects.get(pk=self.h_art.pk).activo)  # el producto del artículo sigue operando
        self.assertFalse(Producto.objects.get(pk=i_art.pk).activo)
        evento = AuditoriaEvento.objects.get(empresa=self.empresa, tabla="productos_variantes")
        self.assertEqual((evento.despues_json["variantes"], evento.despues_json["huella"]), ([self.h_var.pk], huella))

    def test_aplicar_sin_dar_de_baja_se_rechaza(self):
        with self.assertRaises(CommandError):
            call_command("diagnosticar_duplicados", "--empresa", "dup-lazzar", "--aplicar", stdout=StringIO())

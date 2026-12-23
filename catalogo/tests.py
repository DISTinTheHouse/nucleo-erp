import random

from django.test import SimpleTestCase, TestCase
from rest_framework.test import APIClient

from catalogo.models import (
    CategoriaProducto,
    CategoriaProductoTalla,
    Color,
    Producto,
    ProductoVariante,
    Talla,
    TipoProducto,
    VarianteProductoProduccion,
)
from catalogo.tallas import ListaEnOrdenDeTalla, orden_tallas, ordenar_tallas, talla_sort_key
from nucleo.models import Empresa
from produccion.models import ListaMaterialBom
from usuarios.models import Usuario

TALLAS_URL = "/api/v1/catalogo/talla/"
COLORES_URL = "/api/v1/catalogo/color/"
CATEGORIAS_URL = "/api/v1/catalogo/categoria-producto/"
PRODUCTOS_URL = "/api/v1/catalogo/producto/"
VARIANTES_URL = "/api/v1/catalogo/producto-variante/"

# Las 43 tallas activas reales de producción (tabla ``tallas``, 2026-09-14, ya
# con ``2XC`` fusionada en ``2XCH`` por catalogo/0020), en el orden canónico
# confirmado por negocio. ``24`` y ``26`` no venían en la lista de negocio pero
# son pares y caen por regla.
ORDEN_CANONICO_REAL = [
    # letras
    "2XCH", "XCH", "CH", "M", "G", "XG", "2XG", "3XG", "4XG", "5XG", "6XG",
    # numéricas pares
    "22", "24", "26", "28", "30", "32", "34", "36", "38", "40", "42", "44",
    "46", "48", "50",
    # numéricas impares
    "1", "3", "5", "7", "9", "11", "13", "15", "17", "19", "21", "23", "25",
    "27", "29", "31",
    # especiales
    "UNI",
]


class TallaSortKeyTests(SimpleTestCase):
    def _ordenar(self, nombres):
        return sorted(nombres, key=talla_sort_key)

    def test_orden_canonico_de_las_43_tallas_reales(self):
        self.assertEqual(len(ORDEN_CANONICO_REAL), 43)
        revueltas = list(ORDEN_CANONICO_REAL)
        for semilla in range(5):
            random.Random(semilla).shuffle(revueltas)
            self.assertEqual(self._ordenar(revueltas), ORDEN_CANONICO_REAL)

    def test_secciones(self):
        self.assertEqual(talla_sort_key("2XCH")[0], 0)
        self.assertEqual(talla_sort_key("6XG")[0], 0)
        self.assertEqual(talla_sort_key("22")[0], 1)
        self.assertEqual(talla_sort_key("31")[0], 2)
        self.assertEqual(talla_sort_key("UNI")[0], 3)
        self.assertEqual(talla_sort_key("2XC")[0], 4)

    def test_regla_de_letras_es_algoritmica(self):
        self.assertEqual(
            self._ordenar(["7XG", "M", "3XCH", "XG", "10XG", "XCH", "2XCH"]),
            ["3XCH", "2XCH", "XCH", "M", "XG", "7XG", "10XG"],
        )

    def test_numericas_ordenan_por_valor_no_por_texto(self):
        self.assertEqual(self._ordenar(["100", "9", "10", "8"]), ["8", "10", "100", "9"])

    def test_normaliza_minusculas_y_espacios(self):
        self.assertEqual(talla_sort_key("ch")[:2], talla_sort_key("CH")[:2])
        self.assertEqual(talla_sort_key("  2XG ")[:2], talla_sort_key("2XG")[:2])
        self.assertEqual(talla_sort_key(" uni ")[0], 3)
        self.assertEqual(
            self._ordenar(["  2XG ", "ch", "M"]),
            ["ch", "M", "  2XG "],
        )

    def test_desconocidas_al_final_en_orden_alfabetico_sin_truena(self):
        entrada = ["S", "UNI", "", None, "1", "ABC", "M", "0XG", "XXG", "2XC", "²"]
        salida = self._ordenar(entrada)
        self.assertEqual(len(salida), len(entrada))
        self.assertEqual(salida[:3], ["M", "1", "UNI"])
        self.assertEqual(
            salida[3:], ["", None, "0XG", "2XC", "ABC", "S", "XXG", "²"]
        )


class OrdenarTallasTests(TestCase):
    """EC-1080: ``ordenar_tallas`` y ``ListaEnOrdenDeTalla`` aplican ``talla_sort_key`` a
    filas cargadas: sin talla al final, desconocidas tras las conocidas, ``pk`` desempata;
    0 consultas con la ``talla`` cargada y la caché de orden se limpia al guardar una talla."""

    @classmethod
    def setUpTestData(cls):
        empresa = Empresa.objects.create(codigo="ord-tallas", razon_social="Orden Tallas SA")
        producto = Producto.objects.create(
            empresa=empresa, nombre="Playera", tipo=TipoProducto.objects.create(codigo="PT"),
        )
        color = Color.objects.create(nombre="Negro", codigo="NEG", codigo_hex="#000000")
        cls.filas = {}
        # Capturadas en desorden: el orden no sale del ``id``.
        for nombre in ("XG", "CES", None, "CH", "2XCH", "10", "M", "UNI"):
            talla = Talla.objects.create(nombre=nombre) if nombre else None
            cls.filas[nombre] = ProductoVariante.objects.create(
                producto=producto, empresa=empresa, color=color, talla=talla,
                sku=f"PLA-{nombre or 'SIN'}", precio_base="1",
            )
        cls.esperado = [cls.filas[n].pk for n in ("2XCH", "CH", "M", "XG", "10", "UNI", "CES", None)]

    def _qs(self):
        return ProductoVariante.objects.filter(pk__in=[f.pk for f in self.filas.values()]).order_by("pk")

    def test_con_la_talla_cargada_no_consulta(self):
        filas = list(self._qs().select_related("talla"))
        with self.assertNumQueries(0):
            self.assertEqual([f.pk for f in ordenar_tallas(filas)], self.esperado)

    def test_sin_la_talla_cargada_usa_la_cache(self):
        from django.core.cache import cache

        cache.delete("catalogo:orden_tallas")
        filas = list(self._qs())
        with self.assertNumQueries(1):  # el catálogo, una vez
            self.assertEqual([f.pk for f in ordenar_tallas(filas)], self.esperado)
        with self.assertNumQueries(0):
            self.assertEqual([f.pk for f in ordenar_tallas(filas)], self.esperado)

    def test_misma_talla_desempata_por_pk(self):
        filas = list(self._qs().select_related("talla"))
        otra_m = ProductoVariante(pk=10**9, talla=self.filas["M"].talla)
        primera_m = ProductoVariante(pk=1, talla=self.filas["M"].talla)
        orden = ordenar_tallas([otra_m, *filas, primera_m])
        self.assertEqual([f.pk for f in orden if f.talla_id == self.filas["M"].talla_id], [1, self.filas["M"].pk, 10**9])

    def test_guardar_una_talla_limpia_la_cache(self):
        from django.core.cache import cache

        orden_tallas()
        self.assertIsNotNone(cache.get("catalogo:orden_tallas"))
        nueva = Talla.objects.create(nombre="3XCH")
        self.assertIsNone(cache.get("catalogo:orden_tallas"))
        self.assertEqual(min(orden_tallas(), key=orden_tallas().get), nueva.pk)  # la más chica
        nueva.delete()
        self.assertIsNone(cache.get("catalogo:orden_tallas"))

    def test_lista_en_orden_de_talla(self):
        from rest_framework import serializers

        class Fila(serializers.Serializer):
            id = serializers.IntegerField()

        campo = ListaEnOrdenDeTalla(child=Fila(), read_only=True)
        # Un manager (relación inversa) o una lista: la misma salida.
        producto = self.filas["M"].producto
        self.assertEqual([f["id"] for f in campo.to_representation(producto.variantes.all())], self.esperado)
        self.assertEqual([f["id"] for f in campo.to_representation(list(self._qs()))], self.esperado)


class TallaViewSetOrdenTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        revueltas = list(ORDEN_CANONICO_REAL)
        random.Random(42).shuffle(revueltas)
        for nombre in revueltas:
            Talla.objects.create(nombre=nombre)
        Talla.objects.create(nombre="INACTIVA", activo=False)
        cls.usuario = Usuario.objects.create(username="u@x.test", email="u@x.test")

    def _get(self, url=TALLAS_URL):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        resp = client.get(url)
        self.assertEqual(resp.status_code, 200)
        return resp.json()

    def test_list_devuelve_orden_canonico(self):
        self.assertEqual([t["nombre"] for t in self._get()], ORDEN_CANONICO_REAL)

    def test_list_respeta_ordering_explicito(self):
        ids = [t["id"] for t in self._get(f"{TALLAS_URL}?ordering=-id")]
        self.assertEqual(ids, sorted(ids, reverse=True))

    def test_ordering_invalido_cae_al_orden_canonico(self):
        nombres = [t["nombre"] for t in self._get(f"{TALLAS_URL}?ordering=nombres")]
        self.assertEqual(nombres, ORDEN_CANONICO_REAL)

    def test_retrieve_sigue_funcionando(self):
        talla = Talla.objects.get(nombre="UNI")
        self.assertEqual(self._get(f"{TALLAS_URL}{talla.pk}/")["nombre"], "UNI")


class TallaActivoTests(TestCase):
    """#1831: ``?activo=`` del listado de tallas. Sin él, sólo activas (los selectores de
    captura); ``todos``, el catálogo completo en orden canónico, con las inactivas en su
    lugar y no al final; ``false``, sólo inactivas. Detalle y escrituras siguen sin ver
    las inactivas."""

    INACTIVAS = ("XCH", "23")

    @classmethod
    def setUpTestData(cls):
        revueltas = list(ORDEN_CANONICO_REAL)
        random.Random(7).shuffle(revueltas)
        for nombre in revueltas:
            Talla.objects.create(nombre=nombre, activo=nombre not in cls.INACTIVAS)
        cls.empresa = Empresa.objects.create(codigo="tal-a", razon_social="Tallas SA")
        otra = Empresa.objects.create(codigo="tal-b", razon_social="Otra SA")
        cls.categoria = CategoriaProducto.objects.create(empresa=cls.empresa, nombre="Playeras", codigo="PLY")
        cls.ajena = CategoriaProducto.objects.create(empresa=otra, nombre="Playeras", codigo="PLY")
        for nombre in ("M", "XCH", "CH"):
            talla = Talla.objects.get(nombre=nombre)
            CategoriaProductoTalla.objects.create(categoria_producto=cls.categoria, talla=talla)
            CategoriaProductoTalla.objects.create(categoria_producto=cls.ajena, talla=talla)
        cls.usuario = Usuario.objects.create(username="tallas@x.test", email="tallas@x.test", empresa=cls.empresa)
        cls.superusuario = Usuario.objects.create(
            username="su-tallas@x.test", email="su-tallas@x.test", empresa=cls.empresa, is_superuser=True,
        )
        cls.inactiva = Talla.objects.get(nombre="XCH")

    def _client(self, user=None):
        client = APIClient()
        client.force_authenticate(user=user or self.usuario)
        return client

    def _nombres(self, params):
        resp = self._client().get(TALLAS_URL, params)
        self.assertEqual(resp.status_code, 200, resp.content)
        return [t["nombre"] for t in resp.json()]

    def test_sin_activo_o_true_solo_activas(self):
        activas = [n for n in ORDEN_CANONICO_REAL if n not in self.INACTIVAS]
        for params in ({}, {"activo": ""}, {"activo": "true"}, {"activo": "1"}):
            with self.subTest(params=params):
                self.assertEqual(self._nombres(params), activas)

    def test_todos_trae_las_inactivas_en_su_lugar(self):
        for valor in ("todos", "TODOS"):
            with self.subTest(activo=valor):
                self.assertEqual(self._nombres({"activo": valor}), ORDEN_CANONICO_REAL)
        fila = self._client().get(TALLAS_URL, {"activo": "todos"}).json()[0]
        self.assertNotIn("activo", fila)  # el serializer no lo publica

    def test_false_solo_inactivas(self):
        for valor in ("false", "0"):
            with self.subTest(activo=valor):
                self.assertEqual(self._nombres({"activo": valor}), ["XCH", "23"])

    def test_valor_invalido_es_400(self):
        for valor in ("si", "todas", "2"):
            with self.subTest(activo=valor):
                resp = self._client().get(TALLAS_URL, {"activo": valor})
                self.assertEqual((resp.status_code, resp.json()), (400, {"activo": ["Debe ser true, false o todos."]}))

    def test_con_categoria_producto_y_ordering(self):
        casos = (
            ({"categoria_producto": self.categoria.pk}, ["CH", "M"]),
            ({"categoria_producto": self.categoria.pk, "activo": "todos"}, ["XCH", "CH", "M"]),
            ({"categoria_producto": self.categoria.pk, "activo": "false"}, ["XCH"]),
            # La categoría de otra empresa sigue sin tallas, también con ``todos`` (#760).
            ({"categoria_producto": self.ajena.pk, "activo": "todos"}, []),
        )
        for params, esperados in casos:
            with self.subTest(params=params):
                self.assertEqual(self._nombres(params), esperados)
        ids = [t["id"] for t in self._client().get(TALLAS_URL, {"activo": "todos", "ordering": "-id"}).json()]
        self.assertEqual(ids, sorted(Talla.objects.values_list("id", flat=True), reverse=True))

    def test_detalle_y_escrituras_no_ven_inactivas(self):
        url = f"{TALLAS_URL}{self.inactiva.pk}/?activo=todos"
        client = self._client(self.superusuario)
        self.assertEqual(client.get(url).status_code, 404)
        self.assertEqual(client.patch(url, {"nombre": "XCH2"}, format="json").status_code, 404)
        self.assertEqual(client.delete(url).status_code, 404)
        self.inactiva.refresh_from_db()
        self.assertEqual((self.inactiva.nombre, self.inactiva.activo), ("XCH", False))

    def test_una_consulta_con_o_sin_inactivas(self):
        client = self._client()
        for params in ({}, {"activo": "todos"}):
            with self.subTest(params=params):
                client.get(TALLAS_URL, params)
                with self.assertNumQueries(1):
                    client.get(TALLAS_URL, params)

    def test_esquema(self):
        from drf_spectacular.generators import SchemaGenerator

        paths = SchemaGenerator().get_schema(request=None, public=True)["paths"]
        parametros = {p["name"]: p for p in paths[TALLAS_URL]["get"]["parameters"]}
        activo = parametros["activo"]["schema"]
        self.assertEqual((activo["type"], sorted(activo["enum"])), ("string", ["false", "todos", "true"]))
        self.assertEqual(parametros["categoria_producto"]["schema"], {"type": "integer"})
        detalle = {p["name"] for p in paths[TALLAS_URL + "{id}/"]["get"]["parameters"]}
        self.assertTrue({"activo", "categoria_producto"}.isdisjoint(detalle))


class ColorViewSetOrdenTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        for nombre in ["Zafiro", "Rojo", "azul", "Verde", "amarillo", "Negro"]:
            Color.objects.create(nombre=nombre, codigo=nombre[:3].upper(), codigo_hex="#000000")
        Color.objects.create(nombre="Aaa inactivo", codigo="INA", codigo_hex="#000000", activo=False)
        cls.usuario = Usuario.objects.create(username="c@x.test", email="c@x.test")

    def test_list_ordena_alfabeticamente_sin_distinguir_mayusculas(self):
        client = APIClient()
        client.force_authenticate(user=self.usuario)
        resp = client.get(COLORES_URL)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            [c["nombre"] for c in resp.json()],
            ["amarillo", "azul", "Negro", "Rojo", "Verde", "Zafiro"],
        )


def _conceder_sin_empresa(usuario, *claves):
    """GRANT directo de ``claves``, válido en cualquier empresa (``empresa=None``)."""
    from seguridad.models import Permiso, UsuarioPermiso

    for clave in claves:
        permiso, _ = Permiso.objects.get_or_create(clave=clave, defaults={"nombre": clave})
        UsuarioPermiso.objects.create(usuario=usuario, permiso=permiso, tipo=UsuarioPermiso.TIPO_GRANT)


class AislamientoEmpresaCatalogoTests(TestCase):
    """Categoria, Producto y ProductoVariante acotados a la empresa del usuario.

    Dos puertas: ``get_queryset`` (list/retrieve/update/destroy de filas ajenas)
    y el campo ``empresa`` del serializer (un PATCH no puede reasignar el tenant).
    """

    @classmethod
    def setUpTestData(cls):
        cls.empresa_a = Empresa.objects.create(codigo="cat-a", razon_social="A SA")
        cls.empresa_b = Empresa.objects.create(codigo="cat-b", razon_social="B SA")
        cls.tipo = TipoProducto.objects.create(codigo="PT")
        cls.tipo_otro = TipoProducto.objects.create(codigo="MP")
        cls.color = Color.objects.create(nombre="Negro", codigo="NEG", codigo_hex="#000000")
        cls.talla = Talla.objects.create(nombre="M")

        cls.cat_a = CategoriaProducto.objects.create(
            empresa=cls.empresa_a, nombre="Playeras A", codigo="PLA", descripcion="A",
        )
        cls.cat_b = CategoriaProducto.objects.create(
            empresa=cls.empresa_b, nombre="Playeras B", codigo="PLB", descripcion="B",
        )
        CategoriaProductoTalla.objects.create(categoria_producto=cls.cat_a, talla=cls.talla)
        CategoriaProductoTalla.objects.create(categoria_producto=cls.cat_b, talla=cls.talla)

        cls.prod_a = Producto.objects.create(
            empresa=cls.empresa_a, categoria_producto=cls.cat_a, tipo=cls.tipo,
            nombre="Playera polo", codigo="PLA00", precio_base="100.00",
        )
        cls.prod_a_otro_tipo = Producto.objects.create(
            empresa=cls.empresa_a, categoria_producto=cls.cat_a, tipo=cls.tipo_otro,
            nombre="Hilo polo", codigo="PLA01",
        )
        cls.prod_b = Producto.objects.create(
            empresa=cls.empresa_b, categoria_producto=cls.cat_b, tipo=cls.tipo,
            nombre="Playera polo B", codigo="PLB00", precio_base="100.00",
        )

        cls.var_a = ProductoVariante.objects.create(
            producto=cls.prod_a, empresa=cls.empresa_a, color=cls.color, talla=cls.talla,
            sku="PLA00-NEG-M", precio_base="100.00",
        )
        cls.var_a_sin_bom = ProductoVariante.objects.create(
            producto=cls.prod_a_otro_tipo, empresa=cls.empresa_a, color=cls.color,
            talla=cls.talla, sku="PLA01-NEG-M", precio_base="10.00",
        )
        cls.var_b = ProductoVariante.objects.create(
            producto=cls.prod_b, empresa=cls.empresa_b, color=cls.color, talla=cls.talla,
            sku="PLB00-NEG-M", precio_base="100.00",
        )
        ListaMaterialBom.objects.create(empresa=cls.empresa_a, producto_variante=cls.var_a)

        # Admin de empresa: la categoría solo la escribe él o el superusuario (#921).
        cls.user_a = Usuario.objects.create(
            username="a@cat.test", email="a@cat.test", empresa=cls.empresa_a, is_admin_empresa=True,
        )
        cls.sin_empresa = Usuario.objects.create(username="n@cat.test", email="n@cat.test")
        # Con permiso de alta (sin él, 403 antes de la guarda de empresa que se prueba).
        _conceder_sin_empresa(cls.sin_empresa, "C-CONFIGURACION")
        cls.superuser = Usuario.objects.create(
            username="s@cat.test", email="s@cat.test", is_superuser=True, is_staff=True,
        )
        # Con empresa activa (EC-798): ve y escribe solo en ella, como cualquiera.
        cls.superuser_a = Usuario.objects.create(
            username="sa@cat.test", email="sa@cat.test", is_superuser=True, is_staff=True,
            empresa=cls.empresa_a,
        )

    def _client(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def _ids(self, resp):
        self.assertEqual(resp.status_code, 200, resp.content)
        return {row["id"] for row in resp.json()}

    # --- list -----------------------------------------------------------------

    def test_list_solo_devuelve_filas_de_la_empresa_del_usuario(self):
        client = self._client(self.user_a)
        self.assertEqual(self._ids(client.get(CATEGORIAS_URL)), {self.cat_a.pk})
        self.assertEqual(
            self._ids(client.get(PRODUCTOS_URL)), {self.prod_a.pk, self.prod_a_otro_tipo.pk},
        )
        self.assertEqual(
            self._ids(client.get(VARIANTES_URL)), {self.var_a.pk, self.var_a_sin_bom.pk},
        )

    def test_list_usuario_sin_empresa_no_ve_nada(self):
        client = self._client(self.sin_empresa)
        for url in (CATEGORIAS_URL, PRODUCTOS_URL, VARIANTES_URL):
            self.assertEqual(self._ids(client.get(url)), set(), url)

    def test_list_superusuario_ve_solo_su_empresa_activa(self):
        client = self._client(self.superuser_a)
        self.assertEqual(self._ids(client.get(CATEGORIAS_URL)), {self.cat_a.pk})
        self.assertEqual(
            self._ids(client.get(PRODUCTOS_URL)), {self.prod_a.pk, self.prod_a_otro_tipo.pk},
        )
        self.assertEqual(
            self._ids(client.get(VARIANTES_URL)), {self.var_a.pk, self.var_a_sin_bom.pk},
        )
        # Sin empresa activa no ve nada.
        client = self._client(self.superuser)
        for url in (CATEGORIAS_URL, PRODUCTOS_URL, VARIANTES_URL):
            self.assertEqual(self._ids(client.get(url)), set(), url)

    def test_filtros_existentes_siguen_funcionando_dentro_del_alcance(self):
        client = self._client(self.user_a)
        # ``?q=polo`` casa con productos de ambas empresas: sólo vuelven los propios.
        self.assertEqual(
            self._ids(client.get(PRODUCTOS_URL, {"q": "polo"})),
            {self.prod_a.pk, self.prod_a_otro_tipo.pk},
        )
        self.assertEqual(
            self._ids(client.get(PRODUCTOS_URL, {"tipo_id": self.tipo.pk})), {self.prod_a.pk},
        )
        self.assertEqual(client.get(PRODUCTOS_URL, {"tipo_id": "x"}).status_code, 400)
        self.assertEqual(
            self._ids(client.get(VARIANTES_URL, {"q": "NEG-M"})),
            {self.var_a.pk, self.var_a_sin_bom.pk},
        )
        self.assertEqual(self._ids(client.get(VARIANTES_URL, {"con_bom": "true"})), {self.var_a.pk})

    def test_orden_existente_se_conserva(self):
        client = self._client(self.user_a)
        ids = [row["id"] for row in client.get(PRODUCTOS_URL).json()]
        self.assertEqual(ids, [self.prod_a_otro_tipo.pk, self.prod_a.pk])

    # --- retrieve / destroy ---------------------------------------------------

    def test_retrieve_de_otra_empresa_es_404(self):
        client = self._client(self.user_a)
        for url, propia, ajena in (
            (CATEGORIAS_URL, self.cat_a, self.cat_b),
            (PRODUCTOS_URL, self.prod_a, self.prod_b),
            (VARIANTES_URL, self.var_a, self.var_b),
        ):
            self.assertEqual(client.get(f"{url}{propia.pk}/").status_code, 200, url)
            self.assertEqual(client.get(f"{url}{ajena.pk}/").status_code, 404, url)

    def test_patch_y_delete_de_otra_empresa_son_404_y_no_tocan_la_fila(self):
        client = self._client(self.user_a)
        for url, ajena in (
            (CATEGORIAS_URL, self.cat_b),
            (PRODUCTOS_URL, self.prod_b),
            (VARIANTES_URL, self.var_b),
        ):
            resp = client.patch(f"{url}{ajena.pk}/", {"nombre": "hackeado"}, format="json")
            self.assertEqual(resp.status_code, 404, url)
            self.assertEqual(client.delete(f"{url}{ajena.pk}/").status_code, 404, url)
            ajena.refresh_from_db()
            self.assertNotEqual(ajena.nombre, "hackeado")

    # --- empresa no reasignable por update -------------------------------------

    def test_patch_con_empresa_en_el_body_no_reasigna_el_tenant(self):
        for user in (self.user_a, self.superuser_a):
            client = self._client(user)
            for url, propia in (
                (CATEGORIAS_URL, self.cat_a),
                (PRODUCTOS_URL, self.prod_a),
                (VARIANTES_URL, self.var_a),
            ):
                resp = client.patch(
                    f"{url}{propia.pk}/", {"empresa": self.empresa_b.pk}, format="json",
                )
                self.assertEqual(resp.status_code, 200, (user.email, url, resp.content))
                # ``empresa`` sigue en la respuesta: es un cambio de escritura, no de shape.
                self.assertEqual(resp.json()["empresa"], self.empresa_a.pk)
                propia.refresh_from_db()
                self.assertEqual(propia.empresa_id, self.empresa_a.pk)

    def test_put_con_empresa_en_el_body_no_reasigna_el_tenant(self):
        client = self._client(self.user_a)
        resp = client.put(
            f"{CATEGORIAS_URL}{self.cat_a.pk}/",
            {"nombre": "Playeras A2", "codigo": "PLA", "descripcion": "A", "empresa": self.empresa_b.pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.cat_a.refresh_from_db()
        self.assertEqual(self.cat_a.nombre, "Playeras A2")
        self.assertEqual(self.cat_a.empresa_id, self.empresa_a.pk)

    # --- create ----------------------------------------------------------------

    def test_create_categoria_valida_empresa(self):
        client = self._client(self.user_a)
        payload = {"nombre": "Gorras", "codigo": "GOR", "descripcion": "g"}
        ajena = client.post(CATEGORIAS_URL, {**payload, "empresa": self.empresa_b.pk}, format="json")
        self.assertEqual(ajena.status_code, 400)
        self.assertIn("empresa", ajena.json())
        propia = client.post(CATEGORIAS_URL, {**payload, "empresa": self.empresa_a.pk}, format="json")
        self.assertEqual(propia.status_code, 201, propia.content)
        self.assertEqual(propia.json()["empresa"], self.empresa_a.pk)

        su = self._client(self.superuser).post(
            CATEGORIAS_URL, {**payload, "empresa": self.empresa_b.pk}, format="json",
        )
        self.assertEqual(su.status_code, 201, su.content)
        self.assertEqual(su.json()["empresa"], self.empresa_b.pk)

    def test_create_variante_valida_empresa(self):
        client = self._client(self.user_a)
        talla = Talla.objects.create(nombre="G")
        CategoriaProductoTalla.objects.create(categoria_producto=self.cat_a, talla=talla)
        payload = {
            "producto": self.prod_a.pk, "color": self.color.pk, "talla": talla.pk,
            "sku": "PLA00-NEG-G", "precio_base": "100.00",
        }
        ajena = client.post(VARIANTES_URL, {**payload, "empresa": self.empresa_b.pk}, format="json")
        self.assertEqual(ajena.status_code, 400)
        self.assertIn("empresa", ajena.json())
        propia = client.post(VARIANTES_URL, {**payload, "empresa": self.empresa_a.pk}, format="json")
        self.assertEqual(propia.status_code, 201, propia.content)
        self.assertEqual(propia.json()["empresa"], self.empresa_a.pk)

    def test_create_producto_fuerza_la_empresa_del_usuario(self):
        # ``perform_create`` ya inyectaba la empresa; lo que mande el cliente se ignora.
        resp = self._client(self.user_a).post(
            PRODUCTOS_URL, {"nombre": "Gorra", "empresa": self.empresa_b.pk}, format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(resp.json()["empresa"], self.empresa_a.pk)

        # El superusuario también: crea en su empresa activa, no en la que mande (EC-798).
        su = self._client(self.superuser_a).post(
            PRODUCTOS_URL, {"nombre": "Gorra", "empresa": self.empresa_b.pk}, format="json",
        )
        self.assertEqual(su.status_code, 201, su.content)
        self.assertEqual(su.json()["empresa"], self.empresa_a.pk)
        sin_empresa = self._client(self.superuser).post(PRODUCTOS_URL, {"nombre": "Gorra"}, format="json")
        self.assertEqual(sin_empresa.status_code, 400, sin_empresa.content)

    # --- onboarding (validación propia, se conserva) ---------------------------

    def test_onboarding_producto(self):
        client = self._client(self.user_a)
        base = {"nombre": "Nueva", "tipo": self.tipo.pk, "precio_base": "50.00"}
        ok = client.post(
            f"{PRODUCTOS_URL}onboarding/", {**base, "categoria_producto": self.cat_a.pk}, format="json",
        )
        self.assertEqual(ok.status_code, 201, ok.content)
        self.assertEqual(ok.json()["empresa"], self.empresa_a.pk)
        self.assertEqual(ok.json()["codigo"], "PLA02")
        ajena = client.post(
            f"{PRODUCTOS_URL}onboarding/", {**base, "categoria_producto": self.cat_b.pk}, format="json",
        )
        self.assertEqual(ajena.status_code, 400)
        self.assertEqual(ajena.json(), {"categoria_producto": "No pertenece a tu empresa."})

    def test_onboarding_producto_usuario_sin_empresa_es_rechazado(self):
        # Antes la guarda era ``empresa and ...``: sin empresa se saltaba y el
        # producto quedaba en la empresa de la categoria ajena.
        resp = self._client(self.sin_empresa).post(
            f"{PRODUCTOS_URL}onboarding/",
            {"nombre": "Sin empresa", "tipo": self.tipo.pk, "categoria_producto": self.cat_b.pk,
             "precio_base": "50.00"},
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"categoria_producto": "No pertenece a tu empresa."})
        self.assertFalse(Producto.objects.filter(nombre="Sin empresa").exists())

    def test_siguiente_codigo_valida_la_empresa(self):
        url = f"{PRODUCTOS_URL}siguiente-codigo/"
        ok = self._client(self.user_a).get(url, {"categoria_producto": self.cat_a.pk})
        self.assertEqual(ok.status_code, 200, ok.content)
        self.assertEqual(ok.json(), {"codigo": "PLA02"})
        for user in (self.user_a, self.sin_empresa):
            ajena = self._client(user).get(url, {"categoria_producto": self.cat_b.pk})
            self.assertEqual(ajena.status_code, 400, (user.email, ajena.content))
            self.assertEqual(ajena.json(), {"categoria_producto": "No pertenece a tu empresa."})

    def test_onboarding_variante(self):
        client = self._client(self.user_a)
        color = Color.objects.create(nombre="Blanco", codigo="BLA", codigo_hex="#FFFFFF")
        base = {"color": color.pk, "talla": self.talla.pk, "precio_base": "100.00"}
        ok = client.post(
            f"{VARIANTES_URL}onboarding/", {**base, "producto": self.prod_a.pk}, format="json",
        )
        self.assertEqual(ok.status_code, 201, ok.content)
        self.assertEqual(ok.json()["sku"], "PLA00-BLA-M")
        self.assertEqual(ok.json()["empresa"], self.empresa_a.pk)
        ajena = client.post(
            f"{VARIANTES_URL}onboarding/", {**base, "producto": self.prod_b.pk}, format="json",
        )
        self.assertEqual(ajena.status_code, 400)
        self.assertEqual(ajena.json(), {"producto": "No pertenece a tu empresa."})

    def test_onboarding_variante_usuario_sin_empresa_es_rechazado(self):
        # Antes la guarda era ``empresa and ...``: sin empresa se saltaba y la
        # variante quedaba en la empresa del producto ajeno.
        color = Color.objects.create(nombre="Blanco", codigo="BLA", codigo_hex="#FFFFFF")
        resp = self._client(self.sin_empresa).post(
            f"{VARIANTES_URL}onboarding/",
            {"producto": self.prod_b.pk, "color": color.pk, "talla": self.talla.pk, "precio_base": "100.00"},
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"producto": "No pertenece a tu empresa."})
        self.assertFalse(ProductoVariante.objects.filter(sku="PLB00-BLA-M").exists())

    # --- producto de la variante == empresa de la variante ----------------------

    def _payload_variante(self, producto, empresa, sku, color=None):
        return {
            "producto": producto.pk, "empresa": empresa.pk, "color": (color or self.color).pk,
            "talla": self.talla.pk, "sku": sku, "precio_base": "100.00",
        }

    def _color_nuevo(self):
        # Las altas que deben salir 201 usan otro color: con ``self.color`` y
        # ``self.talla`` el producto ya tiene variante (una por combinación, EC-1057).
        return Color.objects.create(nombre="Blanco", codigo="BLA", codigo_hex="#FFFFFF")

    def test_create_variante_con_producto_de_otra_empresa_es_rechazado(self):
        resp = self._client(self.user_a).post(
            VARIANTES_URL, self._payload_variante(self.prod_b, self.empresa_a, "X-1"), format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("producto", resp.json())
        self.assertFalse(ProductoVariante.objects.filter(sku="X-1").exists())

    def test_create_variante_superusuario_cruzando_empresas_es_rechazado(self):
        client = self._client(self.superuser)
        resp = client.post(
            VARIANTES_URL, self._payload_variante(self.prod_b, self.empresa_a, "X-2"), format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("producto", resp.json())
        self.assertFalse(ProductoVariante.objects.filter(sku="X-2").exists())
        # Sin cruzar sigue pudiendo crear en cualquier empresa.
        ok = client.post(
            VARIANTES_URL, self._payload_variante(self.prod_b, self.empresa_b, "X-3", self._color_nuevo()),
            format="json",
        )
        self.assertEqual(ok.status_code, 201, ok.content)
        self.assertEqual(ok.json()["empresa"], self.empresa_b.pk)

    def test_patch_y_put_variante_a_producto_de_otra_empresa_son_rechazados(self):
        for user in (self.user_a, self.superuser_a):
            client = self._client(user)
            patch = client.patch(
                f"{VARIANTES_URL}{self.var_a.pk}/", {"producto": self.prod_b.pk}, format="json",
            )
            self.assertEqual(patch.status_code, 400, (user.email, patch.content))
            self.assertIn("producto", patch.json())
            put = client.put(
                f"{VARIANTES_URL}{self.var_a.pk}/",
                self._payload_variante(self.prod_b, self.empresa_b, self.var_a.sku),
                format="json",
            )
            self.assertEqual(put.status_code, 400, (user.email, put.content))
            self.assertIn("producto", put.json())
            self.var_a.refresh_from_db()
            self.assertEqual(self.var_a.producto_id, self.prod_a.pk)
            self.assertEqual(self.var_a.empresa_id, self.empresa_a.pk)

    def test_create_y_update_variante_misma_empresa_siguen_funcionando(self):
        client = self._client(self.user_a)
        creada = client.post(
            VARIANTES_URL, self._payload_variante(self.prod_a, self.empresa_a, "X-4", self._color_nuevo()),
            format="json",
        )
        self.assertEqual(creada.status_code, 201, creada.content)
        # ``prod_a_otro_tipo`` ya tiene esa combinación en ``var_a_sin_bom``: se le cambia
        # el color para que el PATCH de abajo pruebe la empresa, no la combinación.
        ProductoVariante.objects.filter(pk=self.var_a_sin_bom.pk).update(color=self._color_nuevo())
        # PATCH sólo con ``producto`` (la empresa se resuelve de la instancia).
        patch = client.patch(
            f"{VARIANTES_URL}{self.var_a.pk}/", {"producto": self.prod_a_otro_tipo.pk}, format="json",
        )
        self.assertEqual(patch.status_code, 200, patch.content)
        self.assertEqual(patch.json()["producto"], self.prod_a_otro_tipo.pk)
        # PATCH sin ``producto`` (se resuelve de la instancia).
        precio = client.patch(
            f"{VARIANTES_URL}{self.var_a.pk}/", {"precio_base": "120.00"}, format="json",
        )
        self.assertEqual(precio.status_code, 200, precio.content)
        put = client.put(
            f"{VARIANTES_URL}{self.var_a.pk}/",
            self._payload_variante(self.prod_a, self.empresa_a, self.var_a.sku),
            format="json",
        )
        self.assertEqual(put.status_code, 200, put.content)

    # --- categoria del producto == empresa del producto --------------------------

    def test_create_producto_con_categoria_de_otra_empresa_es_rechazado(self):
        resp = self._client(self.user_a).post(
            PRODUCTOS_URL, {"nombre": "Cruzado", "categoria_producto": self.cat_b.pk}, format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("categoria_producto", resp.json())
        self.assertFalse(Producto.objects.filter(nombre="Cruzado").exists())

    def test_create_producto_superusuario_cruzando_empresas_es_rechazado(self):
        client = self._client(self.superuser_a)
        resp = client.post(
            PRODUCTOS_URL,
            {"nombre": "Cruzado", "empresa": self.empresa_a.pk, "categoria_producto": self.cat_b.pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("categoria_producto", resp.json())
        self.assertFalse(Producto.objects.filter(nombre="Cruzado").exists())
        # Con una categoría de su empresa activa sí puede dar de alta.
        ok = client.post(
            PRODUCTOS_URL, {"nombre": "Gorra A", "categoria_producto": self.cat_a.pk}, format="json",
        )
        self.assertEqual(ok.status_code, 201, ok.content)
        self.assertEqual(ok.json()["empresa"], self.empresa_a.pk)

    def test_patch_y_put_producto_a_categoria_de_otra_empresa_son_rechazados(self):
        for user in (self.user_a, self.superuser_a):
            client = self._client(user)
            patch = client.patch(
                f"{PRODUCTOS_URL}{self.prod_a.pk}/", {"categoria_producto": self.cat_b.pk}, format="json",
            )
            self.assertEqual(patch.status_code, 400, (user.email, patch.content))
            self.assertIn("categoria_producto", patch.json())
            put = client.put(
                f"{PRODUCTOS_URL}{self.prod_a.pk}/",
                {"nombre": self.prod_a.nombre, "categoria_producto": self.cat_b.pk},
                format="json",
            )
            self.assertEqual(put.status_code, 400, (user.email, put.content))
            self.assertIn("categoria_producto", put.json())
            self.prod_a.refresh_from_db()
            self.assertEqual(self.prod_a.categoria_producto_id, self.cat_a.pk)

    def test_create_y_update_producto_misma_empresa_siguen_funcionando(self):
        client = self._client(self.user_a)
        cat_a2 = CategoriaProducto.objects.create(
            empresa=self.empresa_a, nombre="Gorras A", codigo="GOA", descripcion="A",
        )
        creado = client.post(
            PRODUCTOS_URL, {"nombre": "Gorra", "categoria_producto": self.cat_a.pk}, format="json",
        )
        self.assertEqual(creado.status_code, 201, creado.content)
        self.assertEqual(creado.json()["empresa"], self.empresa_a.pk)
        # PATCH sólo con ``categoria_producto`` (la empresa se resuelve de la instancia).
        patch = client.patch(
            f"{PRODUCTOS_URL}{self.prod_a.pk}/", {"categoria_producto": cat_a2.pk}, format="json",
        )
        self.assertEqual(patch.status_code, 200, patch.content)
        self.assertEqual(patch.json()["categoria_producto"], cat_a2.pk)
        # PATCH sin ``categoria_producto`` (se resuelve de la instancia).
        nombre = client.patch(f"{PRODUCTOS_URL}{self.prod_a.pk}/", {"nombre": "Polo"}, format="json")
        self.assertEqual(nombre.status_code, 200, nombre.content)
        put = client.put(
            f"{PRODUCTOS_URL}{self.prod_a.pk}/",
            {"nombre": "Polo", "categoria_producto": self.cat_a.pk},
            format="json",
        )
        self.assertEqual(put.status_code, 200, put.content)


class ProductoFiltroTipoMultipleTests(TestCase):
    """``?tipo_id`` acepta varios valores (repetido o separado por comas)."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa_a = Empresa.objects.create(codigo="tip-a", razon_social="A SA")
        cls.empresa_b = Empresa.objects.create(codigo="tip-b", razon_social="B SA")
        # Mismos ids que producción: 1=COMPRAS, 2=MP, 3=PT, 5=SERVICIO.
        tipos = {
            pk: TipoProducto.objects.create(pk=pk, codigo=codigo)
            for pk, codigo in ((1, "COMPRAS"), (2, "MP"), (3, "PT"), (5, "SERVICIO"))
        }
        cls.por_tipo = {
            pk: Producto.objects.create(empresa=cls.empresa_a, tipo=tipo, nombre=f"A {tipo.codigo}")
            for pk, tipo in tipos.items()
        }
        cls.ajenos = [
            Producto.objects.create(empresa=cls.empresa_b, tipo=tipos[pk], nombre=f"B {pk}")
            for pk in (1, 3)
        ]
        cls.user_a = Usuario.objects.create(
            username="a@tip.test", email="a@tip.test", empresa=cls.empresa_a,
        )

    def _get(self, query):
        client = APIClient()
        client.force_authenticate(user=self.user_a)
        return client.get(f"{PRODUCTOS_URL}?{query}")

    def _ids(self, query):
        resp = self._get(query)
        self.assertEqual(resp.status_code, 200, resp.content)
        return {row["id"] for row in resp.json()}

    def test_un_solo_valor_se_comporta_igual(self):
        self.assertEqual(self._ids("tipo_id=3"), {self.por_tipo[3].pk})

    def test_param_repetido_devuelve_exactamente_esos_tipos(self):
        self.assertEqual(
            self._ids("tipo_id=1&tipo_id=3"), {self.por_tipo[1].pk, self.por_tipo[3].pk},
        )

    def test_valor_separado_por_comas(self):
        self.assertEqual(self._ids("tipo_id=1,3"), {self.por_tipo[1].pk, self.por_tipo[3].pk})
        self.assertEqual(self._ids("tipo_id=1,%203"), {self.por_tipo[1].pk, self.por_tipo[3].pk})

    def test_valor_invalido_mezclado_da_400_con_el_parser_estricto(self):
        # EC-896: ``tipo_id`` pasa al parser estricto de EC-829 (antes ``int()``,
        # con "Must be an integer.").
        for query in ("tipo_id=1&tipo_id=x", "tipo_id=1,x", "tipo_id=1,", "tipo_id=1.5", "tipo_id=%2B3"):
            resp = self._get(query)
            self.assertEqual(resp.status_code, 400, query)
            self.assertEqual(resp.json(), {"tipo_id": ["Debe ser un entero válido."]}, query)
        for query in ("tipo_id=0", "tipo_id=-3"):
            resp = self._get(query)
            self.assertEqual(resp.status_code, 400, query)
            self.assertEqual(resp.json(), {"tipo_id": ["Debe ser un entero mayor a 0."]}, query)

    def test_vacio_no_filtra(self):
        # Vacío = ausente, como ``entero_param`` (antes era 400).
        todos = self._ids("")
        self.assertEqual(self._ids("tipo_id="), todos)
        self.assertEqual(self._ids("tipo_id=3&tipo_id="), {self.por_tipo[3].pk})

    def test_varios_tipos_no_amplian_el_alcance_de_empresa(self):
        ids = self._ids("tipo_id=1&tipo_id=3")
        self.assertTrue(ids.isdisjoint({p.pk for p in self.ajenos}))


class CompatibilidadPrendaProcesoTests(TestCase):
    """EC-572 / EC-575: matriz categoría/proceso/ubicación (regla por categoría) y su CRUD."""

    URL = "/api/v1/catalogo/categoria-producto-proceso/"

    @classmethod
    def setUpTestData(cls):
        from catalogo.models import CategoriaProductoProceso
        cls.Proceso = CategoriaProductoProceso.Proceso
        cls.empresa = Empresa.objects.create(codigo="cmp", razon_social="Cmp SA")
        cls.playera = CategoriaProducto.objects.create(empresa=cls.empresa, nombre="Playera", codigo="PLA", descripcion="p")
        cls.pantalon = CategoriaProducto.objects.create(empresa=cls.empresa, nombre="Pantalón", codigo="PAN", descripcion="p")
        cls.user = Usuario.objects.create(username="cmp", email="cmp@x.test", empresa=cls.empresa, is_admin_empresa=True)
        cls.vendedor = Usuario.objects.create(username="cmp-v", email="cmp-v@x.test", empresa=cls.empresa)
        cls.superuser = Usuario.objects.create(username="cmp-su", email="cmp-su@x.test", is_superuser=True)

    def _talla(self, categoria, **kw):
        from types import SimpleNamespace as NS
        base = dict(lleva_bordado=False, bordado_config=None, lleva_reflejante=False, reflejante_config=None,
                    lleva_corte_manga=False, corte_manga_config=None)
        base.update(kw)
        return NS(pedido_detalle=NS(producto=NS(categoria_producto=categoria)), **base)

    def _regla(self, categoria, proceso, ubicacion=""):
        from catalogo.models import CategoriaProductoProceso
        CategoriaProductoProceso.objects.create(empresa=self.empresa, categoria_producto=categoria, proceso=proceso, ubicacion=ubicacion)

    def _api(self, user=None):
        api = APIClient()
        api.force_authenticate(user=user or self.user)
        return api

    def _alta(self, user=None, **datos):
        return self._api(user).post(self.URL, {
            "empresa": self.empresa.pk, "categoria_producto": self.playera.pk, "proceso": "bordado", **datos,
        }, format="json")

    # --- regla -------------------------------------------------------------
    def test_sin_reglas_no_restringe(self):
        from catalogo.compatibilidad import errores_compatibilidad
        self.assertEqual(errores_compatibilidad(self.empresa.pk, [self._talla(self.pantalon, lleva_corte_manga=True)]), [])

    def test_regla_por_categoria(self):
        """Solo «Playera» está configurada: «Pantalón» queda libre (antes, la primera
        fila de un proceso lo prohibía a las demás categorías)."""
        from catalogo.compatibilidad import errores_compatibilidad
        self._regla(self.playera, self.Proceso.CORTE_MANGA)
        self._regla(self.playera, self.Proceso.REFLEJANTE, "ESPALDA")
        err = errores_compatibilidad(self.empresa.pk, [
            self._talla(self.pantalon, lleva_corte_manga=True, lleva_bordado=True),
            self._talla(self.playera, lleva_corte_manga=True),
            self._talla(self.playera, lleva_reflejante=True, reflejante_config=[{"posicion": "espalda"}]),
            self._talla(self.playera, lleva_reflejante=True, reflejante_config=[{"posicion": "Manga"}]),
            self._talla(self.playera, lleva_bordado=True, bordado_config={"ubicaciones": [{"codigo": "A"}]}),
        ])
        self.assertEqual(err, [
            "La categoría «Playera» no admite Reflejante en «MANGA».",
            "La categoría «Playera» no admite Bordado.",
        ])

    def test_procesos_limita_la_revision(self):
        from catalogo.compatibilidad import errores_compatibilidad
        self._regla(self.playera, self.Proceso.CORTE_MANGA)
        talla = self._talla(self.playera, lleva_corte_manga=True, lleva_bordado=True)
        self.assertEqual(errores_compatibilidad(self.empresa.pk, [talla], procesos={self.Proceso.CORTE_MANGA}), [])
        self.assertEqual(len(errores_compatibilidad(self.empresa.pk, [talla])), 1)

    # --- CRUD, permiso, duplicados ------------------------------------------
    def test_api_crud_con_baja_logica(self):
        api = self._api()
        r = self._alta(ubicacion=" Pecho ")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["ubicacion"], "PECHO")
        pk = r.json()["id"]
        self.assertEqual(len(api.get(self.URL, {"categoria_producto": self.playera.pk}).json()), 1)
        # Un PATCH sin ubicación la conserva.
        r = api.patch(f"{self.URL}{pk}/", {"proceso": "reflejante"}, format="json")
        self.assertEqual((r.status_code, r.json()["ubicacion"]), (200, "PECHO"), r.content)
        self.assertEqual(api.delete(f"{self.URL}{pk}/").status_code, 204)
        self.assertEqual(api.get(self.URL).json(), [])

    def test_escribir_exige_superusuario_o_admin_de_empresa(self):
        self.assertEqual(self._alta(self.vendedor, ubicacion="A").status_code, 403)
        self.assertEqual(self._alta(self.user, ubicacion="A").status_code, 201)
        self.assertEqual(self._alta(self.superuser, ubicacion="B").status_code, 201)
        # Leer sigue abierto a la empresa.
        self.assertEqual(len(self._api(self.vendedor).get(self.URL).json()), 2)
        pk = self._api(self.vendedor).get(self.URL).json()[0]["id"]
        self.assertEqual(self._api(self.vendedor).delete(f"{self.URL}{pk}/").status_code, 403)

    def test_duplicado_y_mayusculas_son_400(self):
        from catalogo.api.serializers import REGLA_DUPLICADA
        self.assertEqual(self._alta(ubicacion="Espalda").status_code, 201)
        for ubicacion in ("Espalda", "espalda", " ESPALDA "):
            r = self._alta(ubicacion=ubicacion)
            self.assertEqual((r.status_code, r.json()), (400, {"non_field_errors": [REGLA_DUPLICADA]}), ubicacion)
        # Otra ubicación o proceso sí entra; y la propia fila se puede editar.
        otra = self._alta(ubicacion="Frente")
        self.assertEqual(otra.status_code, 201)
        r = self._api().patch(f"{self.URL}{otra.json()['id']}/", {"ubicacion": "frente"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)

    def test_integrity_error_de_una_carrera_es_400(self):
        from unittest import mock
        from django.db import IntegrityError
        from catalogo.api.serializers import REGLA_DUPLICADA, CategoriaProductoProcesoSerializer
        # Texto con el que PostgreSQL reporta la violación del unique parcial.
        carrera = IntegrityError(
            'duplicate key value violates unique constraint "uq_categoria_proceso_ubicacion_activo"'
        )
        with mock.patch.object(CategoriaProductoProcesoSerializer, "save", side_effect=carrera):
            r = self._alta(ubicacion="A")
        self.assertEqual((r.status_code, r.json()), (400, {"non_field_errors": [REGLA_DUPLICADA]}))

    def test_otro_integrity_error_no_se_reporta_como_duplicado(self):
        from unittest import mock
        from django.db import IntegrityError
        from catalogo.api.serializers import CategoriaProductoProcesoSerializer
        otro = IntegrityError('null value in column "empresa_id" violates not-null constraint')
        with mock.patch.object(CategoriaProductoProcesoSerializer, "save", side_effect=otro):
            with self.assertRaises(IntegrityError):
                self._alta(ubicacion="A")


class LineaCategoriaTests(TestCase):
    """``CategoriaProducto.linea`` y el filtro ``?linea=`` (#922, #923, #925)."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa_a = Empresa.objects.create(codigo="lin-a", razon_social="A SA")
        cls.empresa_b = Empresa.objects.create(codigo="lin-b", razon_social="B SA")
        cls.industrial = CategoriaProducto.objects.create(
            empresa=cls.empresa_a, nombre="Camisa", codigo="100", descripcion="c", linea="INDUSTRIAL",
        )
        cls.epp = CategoriaProducto.objects.create(
            empresa=cls.empresa_a, nombre="Casco", codigo="500", descripcion="c", linea="EPP",
        )
        cls.telas = CategoriaProducto.objects.create(
            empresa=cls.empresa_a, nombre="TELAS", codigo="900", descripcion="t",
        )
        cls.industrial_b = CategoriaProducto.objects.create(
            empresa=cls.empresa_b, nombre="Camisa B", codigo="100", descripcion="c", linea="INDUSTRIAL",
        )
        cls.prod_industrial = Producto.objects.create(
            empresa=cls.empresa_a, categoria_producto=cls.industrial, nombre="Camisa", codigo="10000",
        )
        cls.prod_epp = Producto.objects.create(
            empresa=cls.empresa_a, categoria_producto=cls.epp, nombre="Casco", codigo="50000",
        )
        cls.prod_tela = Producto.objects.create(
            empresa=cls.empresa_a, categoria_producto=cls.telas, nombre="Tela", codigo="90000",
        )
        cls.prod_sin_categoria = Producto.objects.create(empresa=cls.empresa_a, nombre="Suelto")
        cls.user_a = Usuario.objects.create(
            username="a@lin.test", email="a@lin.test", empresa=cls.empresa_a, is_admin_empresa=True,
        )

    def _get(self, url, query=""):
        client = APIClient()
        client.force_authenticate(user=self.user_a)
        return client.get(f"{url}?{query}")

    def _ids(self, url, query):
        resp = self._get(url, query)
        self.assertEqual(resp.status_code, 200, resp.content)
        return {row["id"] for row in resp.json()}

    def test_cada_categoria_trae_su_linea_y_vacia_es_materia_prima(self):
        lineas = {row["id"]: row["linea"] for row in self._get(CATEGORIAS_URL).json()}
        self.assertEqual(lineas, {self.industrial.pk: "INDUSTRIAL", self.epp.pk: "EPP", self.telas.pk: ""})

    def test_filtra_categorias_y_productos_dentro_de_la_empresa(self):
        self.assertEqual(self._ids(CATEGORIAS_URL, "linea=INDUSTRIAL"), {self.industrial.pk})
        self.assertEqual(self._ids(PRODUCTOS_URL, "linea=INDUSTRIAL"), {self.prod_industrial.pk})

    def test_varios_valores_y_minusculas(self):
        ambas = {self.industrial.pk, self.epp.pk}
        self.assertEqual(self._ids(CATEGORIAS_URL, "linea=INDUSTRIAL&linea=EPP"), ambas)
        self.assertEqual(self._ids(CATEGORIAS_URL, "linea=industrial,epp"), ambas)
        self.assertEqual(self._ids(CATEGORIAS_URL, "linea=INDUSTRIAL,"), {self.industrial.pk})

    def test_sin_linea_pide_la_materia_prima(self):
        self.assertEqual(self._ids(CATEGORIAS_URL, "linea=SIN_LINEA"), {self.telas.pk})
        # En productos también entra el que no tiene categoría.
        self.assertEqual(
            self._ids(PRODUCTOS_URL, "linea=SIN_LINEA"), {self.prod_tela.pk, self.prod_sin_categoria.pk},
        )
        self.assertEqual(
            self._ids(PRODUCTOS_URL, "linea=sin_linea,EPP"),
            {self.prod_tela.pk, self.prod_sin_categoria.pk, self.prod_epp.pk},
        )

    def test_vacio_no_filtra(self):
        self.assertEqual(self._ids(CATEGORIAS_URL, "linea="), {self.industrial.pk, self.epp.pk, self.telas.pk})

    def test_valor_invalido_es_400(self):
        for url in (CATEGORIAS_URL, PRODUCTOS_URL):
            for query in ("linea=FOO", "linea=INDUSTRIAL&linea=FOO"):
                resp = self._get(url, query)
                self.assertEqual(resp.status_code, 400, (url, query))
                self.assertIn("linea", resp.json())

    def test_alta_con_linea_fuera_del_catalogo_es_400(self):
        client = APIClient()
        client.force_authenticate(user=self.user_a)
        resp = client.post(CATEGORIAS_URL, {
            "empresa": self.empresa_a.pk, "nombre": "X", "codigo": "999", "descripcion": "x", "linea": "FOO",
        }, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("linea", resp.json())


class EscrituraCatalogoTests(TestCase):
    """Quién escribe categorías (#921), colores (#914) y tipos (#907-#909), y bajas lógicas (#920)."""

    TIPOS_URL = "/api/v1/catalogo/tipo-producto/"

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="esc", razon_social="Esc SA")
        cls.categoria = CategoriaProducto.objects.create(
            empresa=cls.empresa, nombre="Camisa", codigo="100", descripcion="c",
        )
        cls.producto = Producto.objects.create(
            empresa=cls.empresa, categoria_producto=cls.categoria, nombre="Camisa", codigo="10000",
        )
        cls.color = Color.objects.create(nombre="Negro", codigo="NEG", codigo_hex="#000000")
        cls.tipo_baja = TipoProducto.objects.create(codigo="VIEJO", nombre="Viejo", activo=False)
        cls.vendedor = Usuario.objects.create(username="v@esc.test", email="v@esc.test", empresa=cls.empresa)
        cls.admin = Usuario.objects.create(
            username="a@esc.test", email="a@esc.test", empresa=cls.empresa, is_admin_empresa=True,
        )
        cls.superuser = Usuario.objects.create(username="s@esc.test", email="s@esc.test", is_superuser=True)

    def _api(self, user):
        api = APIClient()
        api.force_authenticate(user=user)
        return api

    def test_categoria_solo_la_escribe_el_admin_de_empresa(self):
        url = f"{CATEGORIAS_URL}{self.categoria.pk}/"
        payload = {"empresa": self.empresa.pk, "nombre": "Gorra", "codigo": "300", "descripcion": "g"}
        vendedor = self._api(self.vendedor)
        self.assertEqual(vendedor.get(url).status_code, 200)
        self.assertEqual(vendedor.post(CATEGORIAS_URL, payload, format="json").status_code, 403)
        self.assertEqual(vendedor.patch(url, {"linea": "OTROS"}, format="json").status_code, 403)
        self.assertEqual(vendedor.delete(url).status_code, 403)
        self.assertEqual(self._api(self.admin).post(CATEGORIAS_URL, payload, format="json").status_code, 201)
        self.assertEqual(self._api(self.admin).patch(url, {"linea": "OTROS"}, format="json").status_code, 200)

    def test_delete_de_categoria_es_baja_logica_y_no_toca_sus_productos(self):
        api = self._api(self.admin)
        self.assertEqual(api.delete(f"{CATEGORIAS_URL}{self.categoria.pk}/").status_code, 204)
        self.categoria.refresh_from_db()
        self.assertFalse(self.categoria.activo)
        self.assertTrue(Producto.objects.filter(pk=self.producto.pk, activo=True).exists())
        self.assertEqual(api.get(CATEGORIAS_URL).json(), [])

    def test_color_solo_lo_escribe_el_superusuario_y_delete_es_baja_logica(self):
        url = f"{COLORES_URL}{self.color.pk}/"
        alta = {"nombre": "Rojo", "codigo": "ROJ", "codigo_hex": "#FF0000"}
        self.assertEqual(self._api(self.admin).post(COLORES_URL, alta, format="json").status_code, 403)
        self.assertEqual(self._api(self.admin).delete(url).status_code, 403)
        self.assertEqual(self._api(self.superuser).post(COLORES_URL, alta, format="json").status_code, 201)
        self.assertEqual(self._api(self.superuser).delete(url).status_code, 204)
        self.color.refresh_from_db()
        self.assertFalse(self.color.activo)

    def test_tipos_inactivos_se_listan_y_se_reactivan(self):
        api = self._api(self.superuser)
        self.assertNotIn(self.tipo_baja.pk, {t["id"] for t in api.get(self.TIPOS_URL).json()})
        self.assertEqual([t["id"] for t in api.get(f"{self.TIPOS_URL}?activo=false").json()], [self.tipo_baja.pk])
        self.assertEqual(api.get(f"{self.TIPOS_URL}{self.tipo_baja.pk}/").status_code, 200)
        resp = api.patch(f"{self.TIPOS_URL}{self.tipo_baja.pk}/", {"activo": True}, format="json")
        self.assertEqual((resp.status_code, resp.json()["activo"]), (200, True), resp.content)

    def test_alta_de_tipo_exige_nombre_y_nace_activa(self):
        api = self._api(self.superuser)
        for payload in ({"codigo": "SIN"}, {"codigo": "SIN", "nombre": ""}):
            resp = api.post(self.TIPOS_URL, payload, format="json")
            self.assertEqual(resp.status_code, 400, payload)
            self.assertIn("nombre", resp.json())
        resp = api.post(self.TIPOS_URL, {"codigo": "NUEVO", "nombre": "Nuevo", "activo": False}, format="json")
        self.assertEqual((resp.status_code, resp.json()["activo"]), (201, True), resp.content)


SELECTOR_PRODUCTOS_URL = PRODUCTOS_URL + "selector/"
SELECTOR_VARIANTES_URL = VARIANTES_URL + "selector/"

# Forma de los listados antes de EC-886: no cambia con paginación ni selector.
CAMPOS_LISTA_PRODUCTO = {
    "id", "unidad_id", "unidad_nombre", "unidad_abreviatura", "nombre", "descripcion", "activo",
    "created_at", "updated_at", "precio_base", "cod_proscai", "codigo", "es_compras", "empresa",
    "categoria_producto", "unidad_medida", "impuesto", "sat_prodserv", "sat_unidad", "tipo",
    # EC-905
    "categoria_producto_nombre", "categoria_producto_linea",
}
CAMPOS_LISTA_VARIANTE = {
    "id", "producto_nombre", "color_nombre", "talla_nombre", "cod_proscai", "sku_produccion",
    "nombre", "sku", "precio_base", "activo", "producto", "empresa", "color", "talla",
    # #1683
    "producto_cod_proscai", "variante_cod_proscai",
}


class CatalogoSelectorBase(TestCase):
    """Datos de EC-886: dos empresas, productos y variantes activos e inactivos, BOM
    activo, inactivo y de otra empresa."""

    @classmethod
    def setUpTestData(cls):
        from nucleo.models import UnidadMedida

        cls.empresa_a = Empresa.objects.create(codigo="sel-a", razon_social="Sel A SA")
        cls.empresa_b = Empresa.objects.create(codigo="sel-b", razon_social="Sel B SA")
        cls.tipo_pt = TipoProducto.objects.create(codigo="PT")
        cls.tipo_mp = TipoProducto.objects.create(codigo="MP")
        cls.unidad = UnidadMedida.objects.create(clave="MTR-S", nombre="Metro")
        cls.color = Color.objects.create(nombre="Rojo", codigo="ROJ", codigo_hex="#ff0000")
        cls.talla = Talla.objects.create(nombre="G")
        cls.cat_a = CategoriaProducto.objects.create(empresa=cls.empresa_a, nombre="Cat A", codigo="CSA")

        def producto(empresa, nombre, codigo, **extra):
            return Producto.objects.create(
                empresa=empresa, nombre=nombre, codigo=codigo, precio_base="10.00", **extra,
            )

        cls.p_activo = producto(
            cls.empresa_a, "Tela algodón", "TA001", tipo=cls.tipo_mp, categoria_producto=cls.cat_a,
            unidad_medida=cls.unidad, descripcion="peinada 30/1",
        )
        cls.p_otro = producto(cls.empresa_a, "Playera", "PL001", tipo=cls.tipo_pt)
        cls.p_inactivo = producto(cls.empresa_a, "Tela vieja", "TV001", tipo=cls.tipo_mp, activo=False)
        cls.p_b = producto(cls.empresa_b, "Tela B", "TB001", tipo=cls.tipo_mp)

        def variante(prod, sku, **extra):
            return ProductoVariante.objects.create(
                producto=prod, empresa=prod.empresa, color=cls.color, talla=cls.talla,
                sku=sku, precio_base="10.00", **extra,
            )

        cls.v_con_bom = variante(cls.p_otro, "PL001-ROJ-G")
        cls.v_sin_bom = variante(cls.p_activo, "TA001-ROJ-G")
        cls.v_bom_inactivo = variante(cls.p_otro, "PL001-ROJ-X")
        cls.v_bom_ajeno = variante(cls.p_otro, "PL001-ROJ-Y")
        cls.v_inactiva = variante(cls.p_otro, "PL001-ROJ-Z", activo=False)
        cls.v_de_producto_inactivo = variante(cls.p_inactivo, "TV001-ROJ-G")
        cls.v_b = variante(cls.p_b, "TB001-ROJ-G")
        ListaMaterialBom.objects.create(empresa=cls.empresa_a, producto_variante=cls.v_con_bom)
        ListaMaterialBom.objects.create(empresa=cls.empresa_a, producto_variante=cls.v_bom_inactivo, activo=False)
        # BOM de otra empresa sobre una variante de A: no cuenta.
        ListaMaterialBom.objects.create(empresa=cls.empresa_b, producto_variante=cls.v_bom_ajeno)

        cls.user_a = Usuario.objects.create(username="sa@sel.test", email="sa@sel.test", empresa=cls.empresa_a)
        cls.user_b = Usuario.objects.create(username="sb@sel.test", email="sb@sel.test", empresa=cls.empresa_b)
        cls.sin_empresa = Usuario.objects.create(username="sn@sel.test", email="sn@sel.test")
        cls.superuser = Usuario.objects.create(
            username="ss@sel.test", email="ss@sel.test", is_superuser=True, is_staff=True, empresa=cls.empresa_a,
        )

    def _get(self, url, user=None, **params):
        client = APIClient()
        client.force_authenticate(user=user or self.user_a)
        return client.get(url, params)

    def _ok(self, url, user=None, **params):
        resp = self._get(url, user, **params)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def _ids(self, data):
        filas = data["results"] if isinstance(data, dict) else data
        return [fila["id"] for fila in filas]


class ListadosCatalogoPaginacionOrdenTests(CatalogoSelectorBase):
    """``producto/`` y ``producto-variante/``: sin parámetros, la misma lista de
    siempre; con ``limit``/``offset``, sobre paginado; ``ordering`` en lista blanca."""

    def test_sin_parametros_lista_plana_con_los_mismos_campos(self):
        for url, campos in ((PRODUCTOS_URL, CAMPOS_LISTA_PRODUCTO), (VARIANTES_URL, CAMPOS_LISTA_VARIANTE)):
            with self.subTest(url=url):
                data = self._ok(url)
                self.assertIsInstance(data, list)
                self.assertTrue(data)
                for fila in data:
                    self.assertEqual(set(fila), campos)

    def test_con_limit_regresa_sobre_paginado(self):
        for url in (PRODUCTOS_URL, VARIANTES_URL):
            with self.subTest(url=url):
                todos = self._ids(self._ok(url))
                data = self._ok(url, limit=2, offset=1)
                self.assertEqual(set(data), {"count", "next", "previous", "results"})
                self.assertEqual(data["count"], len(todos))
                self.assertEqual(self._ids(data), todos[1:3])

    def test_limit_u_offset_invalidos_son_400(self):
        for url in (PRODUCTOS_URL, VARIANTES_URL):
            for params in ({"limit": "abc"}, {"limit": "0"}, {"limit": "-1"}, {"limit": "2", "offset": "-1"}):
                with self.subTest(url=url, params=params):
                    self.assertEqual(self._get(url, **params).status_code, 400)

    def test_variantes_salen_por_id_descendente(self):
        ids = self._ids(self._ok(VARIANTES_URL))
        self.assertEqual(ids, sorted(ids, reverse=True))

    def test_productos_conservan_su_orden(self):
        esperado = list(
            Producto.objects.filter(empresa=self.empresa_a, activo=True)
            .order_by("-created_at", "-id").values_list("id", flat=True)
        )
        self.assertEqual(self._ids(self._ok(PRODUCTOS_URL)), esperado)

    def test_ordering_desempata_por_id(self):
        # Todos los ``precio_base`` son iguales: decide el ``id``, en la dirección del campo.
        for url in (PRODUCTOS_URL, VARIANTES_URL):
            with self.subTest(url=url):
                asc = self._ids(self._ok(url, ordering="precio_base"))
                self.assertEqual(asc, sorted(asc))
                desc = self._ids(self._ok(url, ordering="-precio_base"))
                self.assertEqual(desc, sorted(desc, reverse=True))

    def test_ordering_fuera_de_la_lista_blanca_se_ignora(self):
        variantes = self._ids(self._ok(VARIANTES_URL))
        self.assertEqual(self._ids(self._ok(VARIANTES_URL, ordering="empresa")), variantes)
        productos = self._ids(self._ok(PRODUCTOS_URL))
        self.assertEqual(self._ids(self._ok(PRODUCTOS_URL, ordering="sat_prodserv")), productos)

    def test_ordering_por_campo_de_la_lista_blanca(self):
        skus = [f["sku"] for f in self._ok(VARIANTES_URL, ordering="sku")]
        self.assertEqual(skus, sorted(skus))

    def test_q_del_listado_de_productos_no_busca_en_descripcion(self):
        self.assertEqual(self._ok(PRODUCTOS_URL, q="peinada"), [])

    def test_aislamiento_del_listado_con_y_sin_paginar(self):
        casos = (
            (PRODUCTOS_URL, {self.p_activo.pk, self.p_otro.pk}),
            (VARIANTES_URL, {
                self.v_con_bom.pk, self.v_sin_bom.pk, self.v_bom_inactivo.pk,
                self.v_bom_ajeno.pk, self.v_inactiva.pk, self.v_de_producto_inactivo.pk,
            }),
        )
        for url, propios in casos:
            with self.subTest(url=url):
                for user in (self.user_a, self.superuser):
                    self.assertEqual(set(self._ids(self._ok(url, user))), propios)
                    self.assertEqual(set(self._ids(self._ok(url, user, limit=500))), propios)
                self.assertEqual(self._ok(url, self.sin_empresa), [])
                self.assertEqual(self._ok(url, self.sin_empresa, limit=10)["results"], [])


class SelectorVariantesTests(CatalogoSelectorBase):

    CAMPOS = {
        "id", "sku", "nombre", "cod_proscai", "producto_cod_proscai", "variante_cod_proscai", "sku_produccion",
        "tiene_bom", "activo",
    }

    def test_siempre_paginado_con_campos_ligeros(self):
        data = self._ok(SELECTOR_VARIANTES_URL)
        self.assertEqual(set(data), {"count", "next", "previous", "results"})
        for fila in data["results"]:
            self.assertEqual(set(fila), self.CAMPOS)

    def test_solo_activas_de_productos_activos_por_id_descendente(self):
        esperado = sorted(
            [self.v_con_bom.pk, self.v_sin_bom.pk, self.v_bom_inactivo.pk, self.v_bom_ajeno.pk], reverse=True,
        )
        self.assertEqual(self._ids(self._ok(SELECTOR_VARIANTES_URL)), esperado)

    def test_tiene_bom_solo_con_bom_activo_de_la_empresa(self):
        filas = {f["id"]: f["tiene_bom"] for f in self._ok(SELECTOR_VARIANTES_URL)["results"]}
        self.assertEqual(filas, {
            self.v_con_bom.pk: True,
            self.v_sin_bom.pk: False,
            self.v_bom_inactivo.pk: False,
            self.v_bom_ajeno.pk: False,
        })

    def test_filtro_tiene_bom(self):
        self.assertEqual(self._ids(self._ok(SELECTOR_VARIANTES_URL, tiene_bom="true")), [self.v_con_bom.pk])
        self.assertNotIn(self.v_con_bom.pk, self._ids(self._ok(SELECTOR_VARIANTES_URL, tiene_bom="0")))
        self.assertEqual(self._get(SELECTOR_VARIANTES_URL, tiene_bom="si").status_code, 400)

    def test_respeta_q_con_bom_y_ordering(self):
        self.assertEqual(self._ids(self._ok(SELECTOR_VARIANTES_URL, q="TA001")), [self.v_sin_bom.pk])
        self.assertEqual(self._ids(self._ok(SELECTOR_VARIANTES_URL, con_bom="true")), [self.v_con_bom.pk])
        skus = [f["sku"] for f in self._ok(SELECTOR_VARIANTES_URL, ordering="sku")["results"]]
        self.assertEqual(skus, sorted(skus))

    def test_ids_regresa_inactivas_pero_no_ajenas(self):
        ids = f"{self.v_inactiva.pk},{self.v_de_producto_inactivo.pk},{self.v_b.pk}"
        data = self._ok(SELECTOR_VARIANTES_URL, ids=ids)
        self.assertEqual(set(self._ids(data)), {self.v_inactiva.pk, self.v_de_producto_inactivo.pk})
        self.assertFalse({f["id"]: f["activo"] for f in data["results"]}[self.v_inactiva.pk])

    def test_ids_invalidos_son_400(self):
        for valor in ("1,abc", "1,,2", "0", "-3", "1.5", ",".join(["1"] * 501)):
            with self.subTest(ids=valor[:20]):
                resp = self._get(SELECTOR_VARIANTES_URL, ids=valor)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn("ids", resp.json())

    def test_aislamiento(self):
        self.assertEqual(self._ids(self._ok(SELECTOR_VARIANTES_URL, self.user_b)), [self.v_b.pk])
        self.assertEqual(
            set(self._ids(self._ok(SELECTOR_VARIANTES_URL, self.superuser))),
            set(self._ids(self._ok(SELECTOR_VARIANTES_URL, self.user_a))),
        )
        self.assertEqual(self._ok(SELECTOR_VARIANTES_URL, self.sin_empresa)["results"], [])
        self.assertEqual(self._ok(SELECTOR_VARIANTES_URL, self.user_b, ids=str(self.v_con_bom.pk))["results"], [])

    def test_consultas_constantes(self):
        # ``count`` + página, sin importar cuántas filas.
        client = APIClient()
        client.force_authenticate(user=self.user_a)
        with self.assertNumQueries(2):
            self.assertEqual(client.get(SELECTOR_VARIANTES_URL).status_code, 200)
        ProductoVariante.objects.bulk_create([
            ProductoVariante(
                producto=self.p_otro, empresa=self.empresa_a, color=self.color, sku=f"MAS-{i}", precio_base="1.00",
            )
            for i in range(30)
        ])
        with self.assertNumQueries(2):
            self.assertEqual(client.get(SELECTOR_VARIANTES_URL).status_code, 200)

    def test_ids_ignora_q_filtros_e_inactivos_pero_no_la_empresa(self):
        propias = [self.v_con_bom, self.v_sin_bom, self.v_inactiva, self.v_de_producto_inactivo]
        ids = ",".join(str(v.pk) for v in [*propias, self.v_b])
        data = self._ok(SELECTOR_VARIANTES_URL, ids=ids, q="no-coincide", tiene_bom="true", con_bom="true")
        self.assertEqual(set(self._ids(data)), {v.pk for v in propias})
        filas = {f["id"]: f["tiene_bom"] for f in data["results"]}
        self.assertTrue(filas[self.v_con_bom.pk])
        self.assertFalse(filas[self.v_sin_bom.pk])

    def test_cod_proscai_es_el_del_producto(self):
        Producto.objects.filter(pk=self.p_otro.pk).update(cod_proscai="PX-77")
        filas = {f["id"]: f["cod_proscai"] for f in self._ok(SELECTOR_VARIANTES_URL)["results"]}
        self.assertEqual(filas[self.v_con_bom.pk], "PX-77")
        self.assertEqual(filas[self.v_sin_bom.pk], "")

    def test_codigos_proscai_del_producto_y_de_la_variante(self):
        """#1683: ``cod_proscai`` sigue siendo el del producto (EC-1054);
        ``producto_cod_proscai`` es ese mismo valor con su nombre y
        ``variante_cod_proscai`` el propio de la variante (en el catálogo oficial,
        el SKU). Igual en el listado, el detalle, el selector y ``selector/?ids=``."""
        Producto.objects.filter(pk=self.p_otro.pk).update(cod_proscai="B00066")
        ProductoVariante.objects.filter(pk=self.v_con_bom.pk).update(cod_proscai="B00066ARE2XC")
        claves = ("cod_proscai", "producto_cod_proscai", "variante_cod_proscai")
        listado = {f["id"]: f for f in self._ok(VARIANTES_URL)}
        selector = {f["id"]: f for f in self._ok(SELECTOR_VARIANTES_URL)["results"]}
        fuentes = {
            "listado": listado,
            "selector": selector,
            "ids": {f["id"]: f for f in self._ok(SELECTOR_VARIANTES_URL, ids=str(self.v_con_bom.pk))["results"]},
            "detalle": {self.v_con_bom.pk: self._ok(f"{VARIANTES_URL}{self.v_con_bom.pk}/")},
        }
        for fuente, filas in fuentes.items():
            with self.subTest(fuente=fuente):
                fila = filas[self.v_con_bom.pk]
                self.assertEqual(tuple(fila[c] for c in claves), ("B00066", "B00066", "B00066ARE2XC"))
        # Sin código propio, ``""`` (como ``cod_proscai``); sin el del producto, también.
        for fuente, filas in (("listado", listado), ("selector", selector)):
            with self.subTest(fuente=fuente, sin_codigo_propio=True):
                self.assertEqual(tuple(filas[self.v_bom_inactivo.pk][c] for c in claves), ("B00066", "B00066", ""))
                self.assertEqual(tuple(filas[self.v_sin_bom.pk][c] for c in claves), ("", "", ""))

    def test_codigos_proscai_son_de_solo_lectura(self):
        """#1683: mandar los códigos en un ``PATCH`` no cambia ninguna columna."""
        ProductoVariante.objects.filter(pk=self.v_con_bom.pk).update(cod_proscai="B00066ARE2XC")
        client = APIClient()
        client.force_authenticate(user=self.user_a)
        resp = client.patch(
            f"{VARIANTES_URL}{self.v_con_bom.pk}/",
            {"cod_proscai": "X1", "producto_cod_proscai": "X2", "variante_cod_proscai": "X3"},
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(ProductoVariante.objects.get(pk=self.v_con_bom.pk).cod_proscai, "B00066ARE2XC")
        self.assertEqual(Producto.objects.get(pk=self.p_otro.pk).cod_proscai, "")

    def test_bom_activo_sin_empresa_no_cuenta_nada(self):
        from django.db.models import Exists
        from rest_framework.test import APIRequestFactory
        from catalogo.api.views import ProductoVarianteViewSet

        vista = ProductoVarianteViewSet()
        vista.request = APIRequestFactory().get("/")
        for usuario, esperado in ((self.sin_empresa, False), (self.user_a, True)):
            with self.subTest(usuario=usuario.username):
                vista.request.user = usuario
                # Sobre todas las variantes, sin alcance: el BOM de A no cuenta sin empresa.
                tiene = ProductoVariante.objects.annotate(t=Exists(vista._bom_activo())).get(pk=self.v_con_bom.pk).t
                self.assertIs(tiene, esperado)
        vista.request.user = self.sin_empresa
        # Tampoco el BOM de la empresa B sobre ``v_bom_ajeno``.
        self.assertFalse(
            ProductoVariante.objects.filter(Exists(vista._bom_activo())).exists()
        )

    def test_detalle_de_op_sin_tiene_bom(self):
        from produccion.api.serializers import OrdenProduccionDetalleSerializer

        anidado = OrdenProduccionDetalleSerializer().fields["producto_variante"]
        self.assertNotIn("tiene_bom", anidado.fields)
        self.assertEqual(set(anidado.to_representation(self.v_con_bom)), CAMPOS_LISTA_VARIANTE)


class BusquedaVariantesTests(CatalogoSelectorBase):
    """``?q=`` del listado y de ``selector/`` de variantes: SKU, código Proscai y nombre
    de la variante o de su producto, y el SKU de producción que publica
    ``sku_produccion``. Cada tabla va en su propia subconsulta (catálogo oficial, ~53
    mil variantes): mismas filas y mismas consultas que con el ``OR`` de antes."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        talla_ch = Talla.objects.create(nombre="CH")

        def sku_produccion(sku, **extra):
            datos = {
                "empresa": cls.empresa_a, "producto_base": cls.p_activo, "color": cls.color,
                "talla": cls.talla, "aplica_catalogo": True, **extra,
            }
            return VarianteProductoProduccion.objects.create(sku=sku, **datos)

        # El único que cuenta: activo, promovido a catálogo y con el producto, color y
        # talla de ``v_sin_bom``.
        sku_produccion("MPX1-ROJ-G")
        sku_produccion("MPX2-ROJ-G", activo=False)
        sku_produccion("MPX3-ROJ-G", aplica_catalogo=False)
        sku_produccion("MPX4-ROJ-CH", talla=talla_ch)

    def _buscar(self, url, q, user=None):
        """Ids que regresa ``url`` con ``?q=``. El listado trae también variantes
        inactivas: con ``activo=true`` ofrece lo mismo que ``selector/``."""
        extra = {"activo": "true"} if url == VARIANTES_URL else {}
        return self._ids(self._ok(url, user, q=q, **extra))

    def test_q_por_sku_de_produccion(self):
        for url in (SELECTOR_VARIANTES_URL, VARIANTES_URL):
            for q in ("MPX1", "mpx1-roj"):
                with self.subTest(url=url, q=q):
                    self.assertEqual(self._buscar(url, q), [self.v_sin_bom.pk])
        fila = self._ok(SELECTOR_VARIANTES_URL, q="MPX1")["results"][0]
        self.assertEqual(fila["sku_produccion"], "MPX1-ROJ-G")

    def test_q_ignora_sku_de_produccion_inactivo_sin_catalogo_o_de_otra_talla(self):
        for url in (SELECTOR_VARIANTES_URL, VARIANTES_URL):
            for q in ("MPX2", "MPX3", "MPX4"):
                with self.subTest(url=url, q=q):
                    self.assertEqual(self._buscar(url, q), [])

    def test_q_con_varios_skus_de_produccion_basta_uno(self):
        # ``sku_produccion`` publica uno solo; la búsqueda encuentra la variante por
        # cualquiera de ellos y sin repetirla.
        VarianteProductoProduccion.objects.create(
            empresa=self.empresa_a, producto_base=self.p_activo, color=self.color,
            talla=self.talla, sku="MPX5-ROJ-G", aplica_catalogo=True,
        )
        for url in (SELECTOR_VARIANTES_URL, VARIANTES_URL):
            for q in ("MPX1", "MPX5", "-ROJ-G"):
                with self.subTest(url=url, q=q):
                    ids = self._buscar(url, q)
                    self.assertIn(self.v_sin_bom.pk, ids)
                    self.assertEqual(len(ids), len(set(ids)))

    def test_q_por_codigo_proscai_y_nombre_de_variante_o_producto(self):
        Producto.objects.filter(pk=self.p_otro.pk).update(cod_proscai="PX-77")
        ProductoVariante.objects.filter(pk=self.v_sin_bom.pk).update(cod_proscai="VR-55", nombre="Tela cruda")
        del_producto = sorted([self.v_con_bom.pk, self.v_bom_inactivo.pk, self.v_bom_ajeno.pk], reverse=True)
        casos = {
            "px-77": del_producto,              # código Proscai del producto
            "Playera": del_producto,            # nombre del producto
            "VR-55": [self.v_sin_bom.pk],       # código Proscai de la variante
            "cruda": [self.v_sin_bom.pk],       # nombre de la variante
            "PL001-ROJ-G": [self.v_con_bom.pk],  # SKU
        }
        for url in (SELECTOR_VARIANTES_URL, VARIANTES_URL):
            for q, esperado in casos.items():
                with self.subTest(url=url, q=q):
                    self.assertEqual(self._buscar(url, q), esperado)

    def test_q_no_cruza_empresas(self):
        for url in (SELECTOR_VARIANTES_URL, VARIANTES_URL):
            with self.subTest(url=url):
                # El SKU de producción y el producto de A no abren nada a B.
                self.assertEqual(self._buscar(url, "MPX1", self.user_b), [])
                self.assertEqual(self._buscar(url, "algodón", self.user_b), [])
                self.assertEqual(self._buscar(url, "Tela", self.user_b), [self.v_b.pk])
                self.assertEqual(self._buscar(url, "MPX1", self.sin_empresa), [])
                self.assertEqual(self._buscar(url, "MPX1", self.superuser), [self.v_sin_bom.pk])

    def test_consultas_constantes_con_q(self):
        # Con ``q``: ``count`` + página en ``selector/`` y una sola en el listado sin
        # paginar, sin importar cuántas variantes coincidan.
        client = APIClient()
        client.force_authenticate(user=self.user_a)

        def consultas():
            with self.assertNumQueries(2):
                self.assertEqual(client.get(SELECTOR_VARIANTES_URL, {"q": "ROJ"}).status_code, 200)
            with self.assertNumQueries(1):
                self.assertEqual(client.get(VARIANTES_URL, {"q": "ROJ"}).status_code, 200)

        consultas()
        ProductoVariante.objects.bulk_create([
            ProductoVariante(
                producto=self.p_otro, empresa=self.empresa_a, color=self.color, talla=self.talla,
                sku=f"ROJ-MAS-{i}", precio_base="1.00",
            )
            for i in range(30)
        ])
        consultas()


class SelectorProductosTests(CatalogoSelectorBase):

    CAMPOS = {
        "id", "nombre", "codigo", "cod_proscai", "descripcion", "activo", "unidad_id",
        "unidad_nombre", "unidad_abreviatura", "tipo", "categoria_producto",
    }

    def test_siempre_paginado_con_campos_ligeros(self):
        data = self._ok(SELECTOR_PRODUCTOS_URL)
        self.assertEqual(set(data), {"count", "next", "previous", "results"})
        fila = {f["id"]: f for f in data["results"]}[self.p_activo.pk]
        self.assertEqual(set(fila), self.CAMPOS)
        self.assertEqual(
            (fila["unidad_id"], fila["unidad_nombre"], fila["unidad_abreviatura"], fila["tipo"], fila["categoria_producto"]),
            (self.unidad.pk, "Metro", "MTR-S", self.tipo_mp.pk, self.cat_a.pk),
        )

    def test_solo_activos_y_filtros_del_listado(self):
        self.assertEqual(set(self._ids(self._ok(SELECTOR_PRODUCTOS_URL))), {self.p_activo.pk, self.p_otro.pk})
        self.assertEqual(self._ids(self._ok(SELECTOR_PRODUCTOS_URL, tipo_id=self.tipo_pt.pk)), [self.p_otro.pk])
        nombres = [f["nombre"] for f in self._ok(SELECTOR_PRODUCTOS_URL, ordering="nombre")["results"]]
        self.assertEqual(nombres, sorted(nombres))

    def test_q_busca_tambien_en_descripcion(self):
        self.assertEqual(self._ids(self._ok(SELECTOR_PRODUCTOS_URL, q="peinada")), [self.p_activo.pk])
        self.assertEqual(self._ids(self._ok(SELECTOR_PRODUCTOS_URL, q="PL001")), [self.p_otro.pk])

    def test_q_busca_por_cod_proscai(self):
        # Catálogo oficial (EC-1055): sin ``codigo``, sólo ``cod_proscai`` lo distingue.
        oficial = Producto.objects.create(
            empresa=self.empresa_a, nombre="Playera", codigo=None, cod_proscai="A00007",
            precio_base="10.00", tipo=self.tipo_pt,
        )
        data = self._ok(SELECTOR_PRODUCTOS_URL, q="a0000")
        self.assertEqual(self._ids(data), [oficial.pk])
        fila = data["results"][0]
        self.assertEqual((fila["codigo"], fila["cod_proscai"]), (None, "A00007"))

    def test_sin_cod_proscai_es_cadena_vacia(self):
        fila = {f["id"]: f for f in self._ok(SELECTOR_PRODUCTOS_URL)["results"]}[self.p_activo.pk]
        self.assertEqual(fila["cod_proscai"], "")
        # También al resolver lo ya elegido por ``?ids=``.
        fila = self._ok(SELECTOR_PRODUCTOS_URL, ids=self.p_activo.pk)["results"][0]
        self.assertEqual(fila["cod_proscai"], "")

    def test_cod_proscai_en_mayusculas(self):
        # #1699: igual que lo usa el SKU oficial del onboarding de variante.
        minusculas = Producto.objects.create(empresa=self.empresa_a, nombre="Minúsculas", cod_proscai=" b00067 ")
        fila = self._ok(SELECTOR_PRODUCTOS_URL, ids=minusculas.pk)["results"][0]
        self.assertEqual(fila["cod_proscai"], "B00067")

    def test_cod_proscai_recortado(self):
        # Una carga masiva no pasa por el recorte de DRF: sólo espacios es "sin código".
        blanco = Producto.objects.create(empresa=self.empresa_a, nombre="Blanco", cod_proscai="   ")
        rodeado = Producto.objects.create(empresa=self.empresa_a, nombre="Rodeado", cod_proscai=" B00066 ")
        filas = {f["id"]: f for f in self._ok(SELECTOR_PRODUCTOS_URL, ids=f"{blanco.pk},{rodeado.pk}")["results"]}
        self.assertEqual((filas[blanco.pk]["cod_proscai"], filas[rodeado.pk]["cod_proscai"]), ("", "B00066"))

    def test_ids_regresa_inactivos_pero_no_ajenos(self):
        data = self._ok(SELECTOR_PRODUCTOS_URL, ids=f"{self.p_inactivo.pk},{self.p_b.pk},{self.p_otro.pk}")
        self.assertEqual(set(self._ids(data)), {self.p_inactivo.pk, self.p_otro.pk})
        # El listado sigue sin inactivos.
        self.assertNotIn(self.p_inactivo.pk, self._ids(self._ok(PRODUCTOS_URL)))

    def test_ids_ignora_q_filtros_e_inactivos_pero_no_la_empresa(self):
        propios = [self.p_activo, self.p_otro, self.p_inactivo]
        ids = ",".join(str(p.pk) for p in [*propios, self.p_b])
        data = self._ok(
            SELECTOR_PRODUCTOS_URL, ids=ids, q="no-coincide", tipo_id=self.tipo_pt.pk,
            linea="SIN_LINEA", es_compras="true",
        )
        self.assertEqual(set(self._ids(data)), {p.pk for p in propios})

    def test_ids_invalidos_son_400(self):
        for valor in ("x", "1,,2", "0", ",".join(["2"] * 501)):
            with self.subTest(ids=valor[:20]):
                self.assertEqual(self._get(SELECTOR_PRODUCTOS_URL, ids=valor).status_code, 400)

    def test_aislamiento(self):
        self.assertEqual(self._ids(self._ok(SELECTOR_PRODUCTOS_URL, self.user_b)), [self.p_b.pk])
        self.assertEqual(
            set(self._ids(self._ok(SELECTOR_PRODUCTOS_URL, self.superuser))), {self.p_activo.pk, self.p_otro.pk},
        )
        self.assertEqual(self._ok(SELECTOR_PRODUCTOS_URL, self.sin_empresa)["results"], [])

    def test_consultas_constantes(self):
        client = APIClient()
        client.force_authenticate(user=self.user_a)
        with self.assertNumQueries(2):
            self.assertEqual(client.get(SELECTOR_PRODUCTOS_URL).status_code, 200)
        Producto.objects.bulk_create([
            Producto(empresa=self.empresa_a, nombre=f"Más {i}", codigo=f"M{i:03d}", unidad_medida=self.unidad)
            for i in range(30)
        ])
        with self.assertNumQueries(2):
            self.assertEqual(client.get(SELECTOR_PRODUCTOS_URL).status_code, 200)


class QConByteNuloTests(CatalogoSelectorBase):
    """Un byte NUL en ``?q=`` es 400 y no 500 (EC-987): PostgreSQL no lo acepta en un
    texto. ``selector/`` y el listado leen ``q`` con el mismo parser."""

    def test_es_400_con_la_clave_q(self):
        for url in (SELECTOR_PRODUCTOS_URL, SELECTOR_VARIANTES_URL, PRODUCTOS_URL, VARIANTES_URL):
            for valor in ("\x00", "tela\x00", " \x00 "):
                with self.subTest(url=url, valor=valor):
                    resp = self._get(url, q=valor)
                    self.assertEqual(resp.status_code, 400, resp.content)
                    self.assertEqual(resp.json(), {"q": ["No se permiten caracteres nulos."]})

    def test_con_ids_el_selector_no_lee_q(self):
        datos = self._ok(SELECTOR_PRODUCTOS_URL, ids=self.p_activo.pk, q="\x00")
        self.assertEqual(self._ids(datos), [self.p_activo.pk])


class SchemaCatalogoSelectorTests(SimpleTestCase):
    """drf-spectacular: los selectores con su sobre y campos ligeros; las listas,
    arreglo plano u (opcional) sobre."""

    databases = "__all__"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from drf_spectacular.generators import SchemaGenerator

        cls.schema = SchemaGenerator().get_schema(request=None, public=True)

    def _respuesta(self, path):
        ref = self.schema["paths"][path]["get"]["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
        return self.schema["components"]["schemas"][ref.rsplit("/", 1)[1]]

    def _parametros(self, path):
        return {p["name"] for p in self.schema["paths"][path]["get"]["parameters"]}

    def test_selectores_documentan_sobre_y_campos_ligeros(self):
        casos = (
            ("/api/v1/catalogo/producto/selector/", "ProductoSelector",
             {"q", "ids", "limit", "offset", "ordering", "tipo_id", "linea", "es_compras", "categoria_producto"}),
            ("/api/v1/catalogo/producto-variante/selector/", "ProductoVarianteSelector",
             {"q", "ids", "limit", "offset", "ordering", "tiene_bom", "con_bom", "producto", "color", "talla"}),
        )
        for path, componente, parametros in casos:
            with self.subTest(path=path):
                sobre = self._respuesta(path)
                self.assertEqual(set(sobre["properties"]), {"count", "next", "previous", "results"})
                self.assertEqual(sobre["properties"]["results"]["items"]["$ref"], f"#/components/schemas/{componente}")
                self.assertLessEqual(parametros, self._parametros(path))
        self.assertIn("tiene_bom", self.schema["components"]["schemas"]["ProductoVarianteSelector"]["properties"])

    def test_selector_de_productos_documenta_cod_proscai(self):
        # EC-1055: cadena, ``""`` sin código, nunca ``null``.
        cod_proscai = self.schema["components"]["schemas"]["ProductoSelector"]["properties"]["cod_proscai"]
        self.assertEqual(cod_proscai["type"], "string")
        self.assertFalse(cod_proscai.get("nullable", False))
        self.assertTrue(cod_proscai.get("readOnly"))

    def test_variantes_documentan_los_dos_codigos_proscai(self):
        # #1683: el del producto y el de la variante, de sólo lectura.
        for componente in ("ProductoVariante", "ProductoVarianteSelector"):
            for campo in ("producto_cod_proscai", "variante_cod_proscai"):
                with self.subTest(componente=componente, campo=campo):
                    propiedad = self.schema["components"]["schemas"][componente]["properties"][campo]
                    self.assertEqual(propiedad["type"], "string")
                    self.assertTrue(propiedad.get("readOnly"))

    def test_listas_documentan_arreglo_plano_o_sobre(self):
        for path, componente in (
            ("/api/v1/catalogo/producto/", "Producto"),
            ("/api/v1/catalogo/producto-variante/", "ProductoVariante"),
        ):
            with self.subTest(path=path):
                arreglo, sobre = self._respuesta(path)["oneOf"]
                self.assertEqual(arreglo["type"], "array")
                self.assertEqual(arreglo["items"]["$ref"], f"#/components/schemas/{componente}")
                self.assertEqual(set(sobre["properties"]), {"count", "next", "previous", "results"})

    def test_listas_documentan_sus_filtros(self):
        # EC-896: los filtros de servidor del listado, en el OpenAPI.
        casos = (
            ("/api/v1/catalogo/producto/", {
                "q", "limit", "offset", "ordering", "tipo_id", "linea", "es_compras", "categoria_producto",
                "precio_base_min", "precio_base_max", "con_cod_proscai",
            }),
            ("/api/v1/catalogo/producto-variante/", {
                "q", "limit", "offset", "ordering", "con_bom", "producto", "color", "talla", "activo",
                "precio_base_min", "precio_base_max",
            }),
        )
        for path, parametros in casos:
            with self.subTest(path=path):
                self.assertLessEqual(parametros, self._parametros(path))
        # Los de sólo listado no se anuncian en el selector.
        self.assertTrue(
            {"precio_base_min", "con_cod_proscai"}.isdisjoint(self._parametros("/api/v1/catalogo/producto/selector/"))
        )
        self.assertTrue(
            {"activo", "precio_base_max"}.isdisjoint(self._parametros("/api/v1/catalogo/producto-variante/selector/"))
        )


class SelectorTopesTests(TestCase):
    """``limit`` por defecto (50) y tope (500) del selector; tope del listado."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="sel-tope", razon_social="Tope SA")
        color = Color.objects.create(nombre="Azul", codigo="AZT", codigo_hex="#0000ff")
        producto = Producto.objects.create(empresa=cls.empresa, nombre="Base", codigo="BT001")
        Producto.objects.bulk_create([
            Producto(empresa=cls.empresa, nombre=f"P{i}", codigo=f"T{i:03d}") for i in range(520)
        ])
        ProductoVariante.objects.bulk_create([
            ProductoVariante(producto=producto, empresa=cls.empresa, color=color, sku=f"BT-{i}", precio_base="1.00")
            for i in range(520)
        ])
        cls.user = Usuario.objects.create(username="t@sel.test", email="t@sel.test", empresa=cls.empresa)

    def test_limit_por_defecto_y_tope(self):
        client = APIClient()
        client.force_authenticate(user=self.user)
        for url in (SELECTOR_PRODUCTOS_URL, SELECTOR_VARIANTES_URL):
            with self.subTest(url=url):
                data = client.get(url).json()
                self.assertEqual(len(data["results"]), 50)
                self.assertGreater(data["count"], 500)
                self.assertEqual(len(client.get(url, {"limit": 1000}).json()["results"]), 500)
        for url in (PRODUCTOS_URL, VARIANTES_URL):
            with self.subTest(url=url):
                self.assertGreater(len(client.get(url).json()), 500)
                self.assertEqual(len(client.get(url, {"limit": 1000}).json()["results"]), 500)

    def test_ids_sin_limit_regresa_todos_en_una_pagina(self):
        """Con ``?ids=`` y sin ``limit`` la página mide lo que se pidió (hasta 500);
        un ``limit`` explícito manda; sin ``ids`` sigue la página de 50."""
        client = APIClient()
        client.force_authenticate(user=self.user)
        casos = (
            (SELECTOR_PRODUCTOS_URL, Producto),
            (SELECTOR_VARIANTES_URL, ProductoVariante),
        )
        for url, modelo in casos:
            todos = list(modelo.objects.filter(empresa=self.empresa).order_by("id").values_list("id", flat=True))
            with self.subTest(url=url):
                ids_80 = ",".join(map(str, todos[:80]))
                data = client.get(url, {"ids": ids_80}).json()
                self.assertEqual((data["count"], len(data["results"]), data["next"]), (80, 80, None))
                self.assertEqual({f["id"] for f in data["results"]}, set(todos[:80]))

                data = client.get(url, {"ids": ids_80, "limit": 10}).json()
                self.assertEqual((data["count"], len(data["results"])), (80, 10))
                self.assertIsNotNone(data["next"])

                self.assertEqual(len(client.get(url).json()["results"]), 50)

                data = client.get(url, {"ids": ",".join(map(str, todos[:500]))}).json()
                self.assertEqual((data["count"], len(data["results"]), data["next"]), (500, 500, None))

                resp = client.get(url, {"ids": ",".join(map(str, todos[:501]))})
                self.assertEqual(resp.status_code, 400, resp.content)


class FiltrosServidorCatalogoBase(CatalogoSelectorBase):
    """Datos de EC-896 sobre los de EC-886: otro color, otra talla, categorías con y
    sin línea (y una de otra empresa), precios en los bordes de los rangos y
    ``cod_proscai`` con, sin y sólo con espacios."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.azul = Color.objects.create(nombre="Azul", codigo="AZU", codigo_hex="#0000ff")
        cls.talla_ch = Talla.objects.create(nombre="CH")
        cls.cat_a2 = CategoriaProducto.objects.create(
            empresa=cls.empresa_a, nombre="Cat A2", codigo="CS2", linea=CategoriaProducto.Linea.INDUSTRIAL,
        )
        cls.cat_b = CategoriaProducto.objects.create(empresa=cls.empresa_b, nombre="Cat B", codigo="CSB")

        def producto(nombre, codigo, precio, cod_proscai="", **extra):
            return Producto.objects.create(
                empresa=cls.empresa_a, nombre=nombre, codigo=codigo, precio_base=precio,
                cod_proscai=cod_proscai, **extra,
            )

        cls.p_cat2 = producto("Gorra", "GO001", "100.00", "PX-1", categoria_producto=cls.cat_a2)
        cls.p_caro = producto("Chamarra", "CH001", "499.99", "  ", categoria_producto=cls.cat_a2)
        cls.p_500 = producto("Overol", "OV001", "500.00", "PX-2")
        cls.p_sin_precio = producto("Bata", "BA001", None, "PX-3", categoria_producto=cls.cat_a)
        cls.p_b_cat = Producto.objects.create(
            empresa=cls.empresa_b, nombre="Tela B2", codigo="TB002", categoria_producto=cls.cat_b,
        )

        def variante(prod, sku, color, talla, precio, **extra):
            return ProductoVariante.objects.create(
                producto=prod, empresa=prod.empresa, color=color, talla=talla, sku=sku, precio_base=precio, **extra,
            )

        cls.v_azul = variante(cls.p_activo, "TA001-AZU-CH", cls.azul, cls.talla_ch, "250.00")
        cls.v_sin_talla = variante(cls.p_otro, "PL001-AZU", cls.azul, None, "600.00")

    def _set(self, url, user=None, **params):
        return set(self._ids(self._ok(url, user, **params)))

    def _assert_400(self, url, nombre, valores, **extra):
        for valor in valores:
            with self.subTest(url=url, param=nombre, valor=str(valor)[:20]):
                resp = self._get(url, **{nombre: valor}, **extra)
                self.assertEqual(resp.status_code, 400, resp.content)
                # ``{param: ["mensaje"]}``: un mensaje en lista, la forma de DRF (#1627).
                self.assertIsInstance(resp.json().get(nombre), list, resp.content)
                self.assertEqual(len(resp.json()[nombre]), 1, resp.content)


IDS_INVALIDOS = ("x", "1,", "1,,2", "0", "-1", "1.5", ",".join(["1"] * 501))
PRECIOS_INVALIDOS = ("abc", "1.234", "123456789012", "NaN", "1,5")


class FiltrosServidorProductosTests(FiltrosServidorCatalogoBase):
    """``producto/`` (EC-896): ``categoria_producto`` (también en ``selector/``),
    ``precio_base_min``/``precio_base_max`` y ``con_cod_proscai`` (sólo listado)."""

    def test_categoria_producto_uno_o_varios(self):
        self.assertEqual(
            self._set(PRODUCTOS_URL, categoria_producto=self.cat_a.pk), {self.p_activo.pk, self.p_sin_precio.pk},
        )
        varias = {self.p_activo.pk, self.p_sin_precio.pk, self.p_cat2.pk, self.p_caro.pk}
        self.assertEqual(self._set(PRODUCTOS_URL, categoria_producto=f"{self.cat_a.pk},{self.cat_a2.pk}"), varias)
        client = APIClient()
        client.force_authenticate(user=self.user_a)
        resp = client.get(f"{PRODUCTOS_URL}?categoria_producto={self.cat_a.pk}&categoria_producto={self.cat_a2.pk}")
        self.assertEqual({f["id"] for f in resp.json()}, varias)

    def test_categoria_de_otra_empresa_responde_vacio(self):
        for user in (self.user_a, self.superuser):
            with self.subTest(user=user.username):
                self.assertEqual(self._ok(PRODUCTOS_URL, user, categoria_producto=self.cat_b.pk), [])
                self.assertEqual(self._ok(PRODUCTOS_URL, user, categoria_producto=999999), [])
                self.assertEqual(
                    self._ok(SELECTOR_PRODUCTOS_URL, user, categoria_producto=self.cat_b.pk)["results"], [],
                )
        self.assertEqual(self._set(PRODUCTOS_URL, self.user_b, categoria_producto=self.cat_b.pk), {self.p_b_cat.pk})

    def test_ids_invalidos_son_400(self):
        for url in (PRODUCTOS_URL, SELECTOR_PRODUCTOS_URL):
            self._assert_400(url, "categoria_producto", IDS_INVALIDOS)
            self._assert_400(url, "tipo_id", IDS_INVALIDOS)

    def test_rango_de_precio_minimo_inclusivo_maximo_exclusivo(self):
        diez = {self.p_activo.pk, self.p_otro.pk}
        self.assertEqual(
            self._set(PRODUCTOS_URL, precio_base_min="100"), {self.p_cat2.pk, self.p_caro.pk, self.p_500.pk},
        )
        # Un precio NULL no cae en ningún rango.
        self.assertEqual(self._set(PRODUCTOS_URL, precio_base_max="100"), diez)
        self.assertEqual(
            self._set(PRODUCTOS_URL, precio_base_min="100", precio_base_max="500"), {self.p_cat2.pk, self.p_caro.pk},
        )
        self.assertEqual(self._set(PRODUCTOS_URL, precio_base_min="-5", precio_base_max="10.01"), diez)
        self.assertNotIn(self.p_sin_precio.pk, self._set(PRODUCTOS_URL, precio_base_min="-1000"))

    def test_precios_invalidos_son_400(self):
        for nombre in ("precio_base_min", "precio_base_max"):
            self._assert_400(PRODUCTOS_URL, nombre, PRECIOS_INVALIDOS)

    def test_con_cod_proscai(self):
        con = {self.p_cat2.pk, self.p_500.pk, self.p_sin_precio.pk}
        # Vacío o sólo espacios cuenta como "sin código".
        sin = {self.p_activo.pk, self.p_otro.pk, self.p_caro.pk}
        for valor in ("true", "1"):
            self.assertEqual(self._set(PRODUCTOS_URL, con_cod_proscai=valor), con)
        for valor in ("false", "0"):
            self.assertEqual(self._set(PRODUCTOS_URL, con_cod_proscai=valor), sin)
        self._assert_400(PRODUCTOS_URL, "con_cod_proscai", ("si", "x"))

    def test_filtros_combinados(self):
        self.assertEqual(
            self._set(
                PRODUCTOS_URL, categoria_producto=self.cat_a2.pk, con_cod_proscai="true", precio_base_min="50",
            ),
            {self.p_cat2.pk},
        )

    def test_ordenar_por_nombre_y_linea_de_categoria(self):
        cats = f"{self.cat_a.pk},{self.cat_a2.pk}"
        de_a = sorted([self.p_activo.pk, self.p_sin_precio.pk])
        de_a2 = sorted([self.p_cat2.pk, self.p_caro.pk])
        # "Cat A" < "Cat A2"; línea "" < "INDUSTRIAL". Desempate por id en la dirección del campo.
        for campo in ("categoria_producto__nombre", "categoria_producto__linea"):
            with self.subTest(campo=campo):
                asc = self._ids(self._ok(PRODUCTOS_URL, categoria_producto=cats, ordering=campo))
                self.assertEqual(asc, de_a + de_a2)
                desc = self._ids(self._ok(PRODUCTOS_URL, categoria_producto=cats, ordering=f"-{campo}"))
                self.assertEqual(desc, de_a2[::-1] + de_a[::-1])
        # ``categoria_producto`` sigue en la lista blanca (por id).
        por_id = self._ids(self._ok(PRODUCTOS_URL, categoria_producto=cats, ordering="categoria_producto"))
        self.assertEqual(por_id, de_a + de_a2)

    def test_sin_categoria_al_final_en_ambas_direcciones(self):
        # ``OrdenamientoNullsAlFinal``: sin filtro de categoría, los productos sin
        # categoría cierran la lista en ASC y en DESC; dentro de cada grupo decide el
        # ``id`` en la dirección del campo.
        de_a = sorted([self.p_activo.pk, self.p_sin_precio.pk])
        de_a2 = sorted([self.p_cat2.pk, self.p_caro.pk])
        sin_categoria = sorted([self.p_otro.pk, self.p_500.pk])
        for campo in ("categoria_producto__nombre", "categoria_producto__linea", "categoria_producto"):
            with self.subTest(campo=campo):
                for params in ({}, {"limit": 3, "offset": 3}):
                    asc = self._ids(self._ok(PRODUCTOS_URL, ordering=campo, **params))
                    desc = self._ids(self._ok(PRODUCTOS_URL, ordering=f"-{campo}", **params))
                    esperado_asc = de_a + de_a2 + sin_categoria
                    esperado_desc = de_a2[::-1] + de_a[::-1] + sin_categoria[::-1]
                    if params:
                        esperado_asc, esperado_desc = esperado_asc[3:6], esperado_desc[3:6]
                    self.assertEqual(asc, esperado_asc, params)
                    self.assertEqual(desc, esperado_desc, params)

    def test_nulls_al_final_no_cambia_columnas_not_null(self):
        # ``nombre`` es NOT NULL: mismo orden que antes, con desempate por ``id``.
        for campo in ("nombre", "-nombre"):
            with self.subTest(campo=campo):
                esperado = list(
                    Producto.objects.filter(empresa=self.empresa_a, activo=True)
                    .order_by(campo, "-id" if campo.startswith("-") else "id").values_list("id", flat=True)
                )
                self.assertEqual(self._ids(self._ok(PRODUCTOS_URL, ordering=campo)), esperado)
        # ``precio_base`` admite NULL: el producto sin precio va al final también en DESC.
        for campo in ("precio_base", "-precio_base"):
            with self.subTest(campo=campo):
                self.assertEqual(self._ids(self._ok(PRODUCTOS_URL, ordering=campo))[-1], self.p_sin_precio.pk)

    def test_selector_aplica_categoria_pero_no_los_filtros_del_listado(self):
        sin_params = self._set(SELECTOR_PRODUCTOS_URL, limit=500)
        self.assertEqual(
            self._set(SELECTOR_PRODUCTOS_URL, categoria_producto=self.cat_a2.pk), {self.p_cat2.pk, self.p_caro.pk},
        )
        self.assertEqual(
            self._set(SELECTOR_PRODUCTOS_URL, limit=500, precio_base_min="99999", con_cod_proscai="true"), sin_params,
        )
        # Ni siquiera se validan: no son parámetros del selector.
        self.assertEqual(self._get(SELECTOR_PRODUCTOS_URL, precio_base_min="abc").status_code, 200)

    def test_selector_ids_ignora_categoria(self):
        data = self._ok(
            SELECTOR_PRODUCTOS_URL, ids=f"{self.p_activo.pk},{self.p_500.pk}", categoria_producto=self.cat_b.pk,
        )
        self.assertEqual(set(self._ids(data)), {self.p_activo.pk, self.p_500.pk})

    def test_detalle_edicion_y_baja_ignoran_los_filtros_del_listado(self):
        # Antes ``?q=``/``?tipo_id=`` en el detalle daban 404 (o 400) sobre un producto visible.
        params = (
            "q=no-coincide&tipo_id=999&categoria_producto=999&linea=EPP&es_compras=true"
            "&precio_base_min=99999&con_cod_proscai=true"
        )
        client = APIClient()
        client.force_authenticate(user=self.user_a)
        url = f"{PRODUCTOS_URL}{self.p_otro.pk}/"
        self.assertEqual(client.get(f"{url}?{params}").status_code, 200)
        self.assertEqual(client.get(f"{url}?tipo_id=x&precio_base_min=abc").status_code, 200)
        resp = client.patch(f"{url}?{params}", {"nombre": "Playera 2"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["nombre"], "Playera 2")
        resp = client.delete(f"{PRODUCTOS_URL}{self.p_500.pk}/?{params}")
        self.assertEqual(resp.status_code, 204, resp.content)
        self.assertFalse(Producto.objects.get(pk=self.p_500.pk).activo)
        # Un producto ajeno sigue siendo 404 con o sin filtros.
        self.assertEqual(client.get(f"{PRODUCTOS_URL}{self.p_b.pk}/?{params}").status_code, 404)

    def test_consultas_constantes_con_filtros(self):
        client = APIClient()
        client.force_authenticate(user=self.user_a)
        params = {
            "limit": 50, "categoria_producto": f"{self.cat_a.pk},{self.cat_a2.pk}", "precio_base_min": "0",
            "con_cod_proscai": "false", "ordering": "-categoria_producto__nombre", "q": "a",
        }
        with self.assertNumQueries(2):
            self.assertEqual(client.get(PRODUCTOS_URL, params).status_code, 200)
        Producto.objects.bulk_create([
            Producto(empresa=self.empresa_a, nombre=f"Mas {i}", codigo=f"M{i:03d}", precio_base="1.00",
                     categoria_producto=self.cat_a2)
            for i in range(30)
        ])
        with self.assertNumQueries(2):
            data = client.get(PRODUCTOS_URL, params).json()
        self.assertGreater(data["count"], 30)


class FiltrosServidorVariantesTests(FiltrosServidorCatalogoBase):
    """``producto-variante/`` (EC-896): ``producto``, ``color`` y ``talla`` (también en
    ``selector/``), ``activo`` y ``precio_base_min``/``precio_base_max`` (sólo listado)."""

    def test_producto_uno_o_varios(self):
        self.assertEqual(self._set(VARIANTES_URL, producto=self.p_activo.pk), {self.v_sin_bom.pk, self.v_azul.pk})
        self.assertEqual(
            self._set(VARIANTES_URL, producto=f"{self.p_activo.pk},{self.p_inactivo.pk}"),
            {self.v_sin_bom.pk, self.v_azul.pk, self.v_de_producto_inactivo.pk},
        )

    def test_color_y_talla(self):
        self.assertEqual(self._set(VARIANTES_URL, color=self.azul.pk), {self.v_azul.pk, self.v_sin_talla.pk})
        todas = self._set(VARIANTES_URL)
        self.assertEqual(self._set(VARIANTES_URL, color=f"{self.color.pk},{self.azul.pk}"), todas)
        self.assertEqual(self._set(VARIANTES_URL, talla=self.talla_ch.pk), {self.v_azul.pk})
        # Ninguna talla coincide con una variante sin talla.
        self.assertNotIn(self.v_sin_talla.pk, self._set(VARIANTES_URL, talla=f"{self.talla.pk},{self.talla_ch.pk}"))
        self.assertEqual(self._set(VARIANTES_URL, producto=self.p_activo.pk, color=self.azul.pk), {self.v_azul.pk})

    def test_ids_de_otra_empresa_responden_vacio(self):
        for user in (self.user_a, self.superuser):
            with self.subTest(user=user.username):
                self.assertEqual(self._ok(VARIANTES_URL, user, producto=self.p_b.pk), [])
                self.assertEqual(self._ok(VARIANTES_URL, user, producto=999999), [])
                self.assertEqual(self._ok(SELECTOR_VARIANTES_URL, user, producto=self.p_b.pk)["results"], [])
        # Color y talla son catálogos globales: B sólo ve las suyas.
        self.assertEqual(self._set(VARIANTES_URL, self.user_b, color=self.color.pk), {self.v_b.pk})
        self.assertEqual(self._ok(VARIANTES_URL, self.user_b, color=self.azul.pk), [])

    def test_ids_invalidos_son_400(self):
        for url in (VARIANTES_URL, SELECTOR_VARIANTES_URL):
            for nombre in ("producto", "color", "talla"):
                self._assert_400(url, nombre, IDS_INVALIDOS)

    def test_activo(self):
        todas = self._set(VARIANTES_URL)
        self.assertIn(self.v_inactiva.pk, todas)
        self.assertEqual(self._set(VARIANTES_URL, activo="false"), {self.v_inactiva.pk})
        self.assertEqual(self._set(VARIANTES_URL, activo="true"), todas - {self.v_inactiva.pk})
        self.assertEqual(self._set(VARIANTES_URL, activo=""), todas)
        self._assert_400(VARIANTES_URL, "activo", ("si", "x"))

    def test_rango_de_precio(self):
        diez = {
            self.v_con_bom.pk, self.v_sin_bom.pk, self.v_bom_inactivo.pk, self.v_bom_ajeno.pk,
            self.v_inactiva.pk, self.v_de_producto_inactivo.pk,
        }
        self.assertEqual(self._set(VARIANTES_URL, precio_base_min="250"), {self.v_azul.pk, self.v_sin_talla.pk})
        self.assertEqual(self._set(VARIANTES_URL, precio_base_max="250"), diez)
        self.assertEqual(self._set(VARIANTES_URL, precio_base_min="250", precio_base_max="600"), {self.v_azul.pk})
        for nombre in ("precio_base_min", "precio_base_max"):
            self._assert_400(VARIANTES_URL, nombre, PRECIOS_INVALIDOS)

    def test_ordenar_por_color_y_talla(self):
        colores = [f["color_nombre"] for f in self._ok(VARIANTES_URL, ordering="color__nombre")]
        self.assertEqual(colores, sorted(colores))
        tallas = [f["talla"] for f in self._ok(VARIANTES_URL, producto=self.p_activo.pk, ordering="talla__nombre")]
        self.assertEqual(tallas, [self.talla_ch.pk, self.talla.pk])

    def test_selector_aplica_producto_color_y_talla(self):
        self.assertEqual(
            self._set(SELECTOR_VARIANTES_URL, color=self.azul.pk), {self.v_azul.pk, self.v_sin_talla.pk},
        )
        self.assertEqual(
            self._set(SELECTOR_VARIANTES_URL, producto=self.p_activo.pk, talla=self.talla_ch.pk), {self.v_azul.pk},
        )
        # Sigue siendo sólo de activas de productos activos.
        self.assertEqual(self._ok(SELECTOR_VARIANTES_URL, producto=self.p_inactivo.pk)["results"], [])

    def test_selector_no_aplica_activo_ni_precio(self):
        sin_params = self._set(SELECTOR_VARIANTES_URL, limit=500)
        self.assertNotIn(self.v_inactiva.pk, sin_params)
        self.assertEqual(self._set(SELECTOR_VARIANTES_URL, limit=500, activo="false"), sin_params)
        self.assertEqual(self._set(SELECTOR_VARIANTES_URL, limit=500, precio_base_min="99999"), sin_params)

    def test_selector_ids_ignora_producto_color_y_talla(self):
        data = self._ok(
            SELECTOR_VARIANTES_URL, ids=f"{self.v_con_bom.pk},{self.v_inactiva.pk}",
            producto=self.p_activo.pk, color=self.azul.pk, talla=self.talla_ch.pk,
        )
        self.assertEqual(set(self._ids(data)), {self.v_con_bom.pk, self.v_inactiva.pk})

    def test_detalle_edicion_y_baja_ignoran_los_filtros_del_listado(self):
        # Antes ``?q=``/``?con_bom=`` en el detalle daban 404 sobre una variante visible.
        params = (
            f"q=no-coincide&con_bom=true&producto=999&color={self.azul.pk}&talla={self.talla_ch.pk}"
            "&activo=false&precio_base_min=99999"
        )
        client = APIClient()
        client.force_authenticate(user=self.user_a)
        url = f"{VARIANTES_URL}{self.v_sin_bom.pk}/"
        self.assertEqual(client.get(f"{url}?{params}").status_code, 200)
        self.assertEqual(client.get(f"{url}?producto=x&precio_base_min=abc").status_code, 200)
        resp = client.patch(f"{VARIANTES_URL}{self.v_con_bom.pk}/?{params}", {"precio_base": "11.00"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["precio_base"], "11.00")
        efimera = ProductoVariante.objects.create(
            producto=self.p_otro, empresa=self.empresa_a, color=self.azul, sku="PL001-EFI", precio_base="1.00",
        )
        self.assertEqual(client.delete(f"{VARIANTES_URL}{efimera.pk}/?{params}").status_code, 204)
        self.assertEqual(client.get(f"{VARIANTES_URL}{self.v_b.pk}/?{params}").status_code, 404)

    def test_consultas_constantes_con_filtros(self):
        client = APIClient()
        client.force_authenticate(user=self.user_a)
        params = {
            "limit": 50, "producto": f"{self.p_activo.pk},{self.p_otro.pk}", "color": self.azul.pk,
            "activo": "true", "precio_base_min": "0", "ordering": "talla__nombre", "q": "0",
        }
        # En frío 3 (el orden de tallas, ``catalogo.tallas.orden_tallas``, va a caché 5 min), luego 2.
        from django.core.cache import cache
        cache.delete("catalogo:orden_tallas")
        with self.assertNumQueries(3):
            self.assertEqual(client.get(VARIANTES_URL, params).status_code, 200)
        ProductoVariante.objects.bulk_create([
            ProductoVariante(
                producto=self.p_otro, empresa=self.empresa_a, color=self.azul, talla=self.talla_ch,
                sku=f"MAS-{i}0", precio_base="1.00",
            )
            for i in range(30)
        ])
        with self.assertNumQueries(2):
            data = client.get(VARIANTES_URL, params).json()
        self.assertGreater(data["count"], 30)


class ProductoCategoriaListadoTests(CatalogoSelectorBase):
    """``producto/`` publica ``categoria_producto_nombre`` y ``categoria_producto_linea``
    (EC-905) aunque la categoría esté inactiva, en el mismo JOIN; ``selector/`` no."""

    CAMPOS_NUEVOS = {"categoria_producto_nombre", "categoria_producto_linea"}

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.cat_inactiva = CategoriaProducto.objects.create(
            empresa=cls.empresa_a, nombre="Cat vieja", codigo="CSV",
            linea=CategoriaProducto.Linea.EPP, activo=False,
        )
        cls.cat_industrial = CategoriaProducto.objects.create(
            empresa=cls.empresa_a, nombre="Cat Ind", codigo="CSI", linea=CategoriaProducto.Linea.INDUSTRIAL,
        )
        cls.p_cat_inactiva = Producto.objects.create(
            empresa=cls.empresa_a, nombre="Guante", codigo="GU001", categoria_producto=cls.cat_inactiva,
        )
        cls.p_industrial = Producto.objects.create(
            empresa=cls.empresa_a, nombre="Overol", codigo="OV001", categoria_producto=cls.cat_industrial,
        )
        # Alta y onboarding exigen C-PRODUCCION-OP o C-CONFIGURACION (a1901444); aquí
        # se miden los campos de la respuesta, no ese permiso.
        from seguridad.models import Permiso, UsuarioPermiso

        permiso, _ = Permiso.objects.get_or_create(clave="C-CONFIGURACION", defaults={"nombre": "C-CONFIGURACION"})
        UsuarioPermiso.objects.create(
            usuario=cls.user_a, permiso=permiso, tipo=UsuarioPermiso.TIPO_GRANT, empresa=cls.empresa_a,
        )

    def _filas(self, user=None, **params):
        data = self._ok(PRODUCTOS_URL, user, **params)
        filas = data["results"] if isinstance(data, dict) else data
        return {f["id"]: f for f in filas}

    def _campos(self, fila):
        return fila["categoria_producto_nombre"], fila["categoria_producto_linea"]

    def test_nombre_y_linea_con_y_sin_limit(self):
        for params in ({}, {"limit": 50}):
            with self.subTest(**params):
                filas = self._filas(**params)
                # Activa con línea, activa con línea vacía (tal cual), inactiva, sin categoría.
                self.assertEqual(self._campos(filas[self.p_industrial.pk]), ("Cat Ind", "INDUSTRIAL"))
                self.assertEqual(self._campos(filas[self.p_activo.pk]), ("Cat A", ""))
                self.assertEqual(self._campos(filas[self.p_cat_inactiva.pk]), ("Cat vieja", "EPP"))
                self.assertEqual(self._campos(filas[self.p_otro.pk]), (None, None))
                # El id sigue igual.
                self.assertEqual(filas[self.p_cat_inactiva.pk]["categoria_producto"], self.cat_inactiva.pk)

    def test_detalle_tambien_los_publica(self):
        fila = self._ok(f"{PRODUCTOS_URL}{self.p_cat_inactiva.pk}/")
        self.assertEqual(self._campos(fila), ("Cat vieja", "EPP"))

    def test_son_de_solo_lectura(self):
        client = APIClient()
        client.force_authenticate(user=self.user_a)
        resp = client.patch(
            f"{PRODUCTOS_URL}{self.p_industrial.pk}/",
            {"categoria_producto_nombre": "Otro", "categoria_producto_linea": "EPP"}, format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self._campos(resp.json()), ("Cat Ind", "INDUSTRIAL"))
        self.cat_industrial.refresh_from_db()
        self.assertEqual((self.cat_industrial.nombre, self.cat_industrial.linea), ("Cat Ind", "INDUSTRIAL"))

    def test_cambiar_de_categoria_responde_la_nueva(self):
        client = APIClient()
        client.force_authenticate(user=self.user_a)
        url = f"{PRODUCTOS_URL}{self.p_industrial.pk}/"
        resp = client.patch(url, {"categoria_producto": self.cat_inactiva.pk}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self._campos(resp.json()), ("Cat vieja", "EPP"))
        resp = client.patch(url, {"categoria_producto": None}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self._campos(resp.json()), (None, None))

    def test_alta_y_onboarding_los_responden(self):
        client = APIClient()
        client.force_authenticate(user=self.user_a)
        resp = client.post(PRODUCTOS_URL, {
            "nombre": "Nuevo", "categoria_producto": self.cat_industrial.pk, "precio_base": "1.00",
        }, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(self._campos(resp.json()), ("Cat Ind", "INDUSTRIAL"))
        resp = client.post(PRODUCTOS_URL, {"nombre": "Sin cat", "codigo": "SC001", "precio_base": "1.00"}, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        # #1699: ``cod_proscai`` se guarda sin espacios y en mayúsculas.
        resp = client.post(PRODUCTOS_URL, {
            "nombre": "Oficial", "codigo": "SC002", "cod_proscai": " b00068 ", "precio_base": "1.00",
        }, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(Producto.objects.get(pk=resp.json()["id"]).cod_proscai, "B00068")
        resp = client.patch(f"{PRODUCTOS_URL}{resp.json()['id']}/", {"cod_proscai": "c1"}, format="json")
        self.assertEqual((resp.status_code, resp.json()["cod_proscai"]), (200, "C1"))
        self.assertEqual(self._campos(resp.json()), (None, None))
        resp = client.post(f"{PRODUCTOS_URL}onboarding/", {
            "nombre": "Onb", "categoria_producto": self.cat_a.pk, "precio_base": "1.00",
        }, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(self._campos(resp.json()), ("Cat A", ""))

    def test_las_anotaciones_son_campos_del_serializer(self):
        # Los nombres de ``ANOTACIONES_*`` son los campos que leen: sin coincidencia el
        # campo saldría siempre ``null`` (EC-905).
        from catalogo.api.serializers import (
            ANOTACIONES_PRODUCTO, ANOTACIONES_UNIDAD, ProductoSelectorSerializer, ProductoSerializer,
        )

        self.assertLessEqual(set(ANOTACIONES_PRODUCTO), set(ProductoSerializer().fields))
        self.assertLessEqual(set(ANOTACIONES_UNIDAD), set(ProductoSelectorSerializer().fields))

    def test_escrituras_responden_unidad_de_la_fila(self):
        from nucleo.models import UnidadMedida

        pieza = UnidadMedida.objects.create(clave="PZA-S", nombre="Pieza")
        self.cat_industrial.unidad_medida = pieza
        self.cat_industrial.save()
        client = APIClient()
        client.force_authenticate(user=self.user_a)

        def unidad(resp, status):
            self.assertEqual(resp.status_code, status, resp.content)
            datos = resp.json()
            return datos["unidad_id"], datos["unidad_nombre"], datos["unidad_abreviatura"]

        alta = client.post(PRODUCTOS_URL, {
            "nombre": "Con unidad", "codigo": "CU001", "precio_base": "1.00", "unidad_medida": self.unidad.pk,
        }, format="json")
        self.assertEqual(unidad(alta, 201), (self.unidad.pk, "Metro", "MTR-S"))
        onboarding = client.post(f"{PRODUCTOS_URL}onboarding/", {
            "nombre": "Onb unidad", "categoria_producto": self.cat_industrial.pk, "precio_base": "1.00",
        }, format="json")
        self.assertEqual(unidad(onboarding, 201), (pieza.pk, "Pieza", "PZA-S"))
        cambio = client.patch(
            f"{PRODUCTOS_URL}{alta.json()['id']}/", {"unidad_medida": pieza.pk}, format="json",
        )
        self.assertEqual(unidad(cambio, 200), (pieza.pk, "Pieza", "PZA-S"))
        sin_unidad = client.patch(f"{PRODUCTOS_URL}{alta.json()['id']}/", {"unidad_medida": None}, format="json")
        self.assertEqual(unidad(sin_unidad, 200), (None, None, None))

    def test_editar_sin_tocar_la_categoria_no_la_consulta(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        client = APIClient()
        client.force_authenticate(user=self.user_a)
        with CaptureQueriesContext(connection) as ctx:
            resp = client.patch(f"{PRODUCTOS_URL}{self.p_industrial.pk}/", {"precio_base": "9.00"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        # Sigue respondiendo la categoría: la trae la relectura en su LEFT JOIN.
        self.assertEqual(self._campos(resp.json()), ("Cat Ind", "INDUSTRIAL"))
        consultas_a_categorias = [
            q["sql"] for q in ctx.captured_queries if 'FROM "categorias_producto"' in q["sql"]
        ]
        self.assertEqual(consultas_a_categorias, [])

    def test_filtro_linea_y_columna_coinciden(self):
        # La columna y ``?linea=`` hablan de la misma línea, también con categoría inactiva.
        filas = self._filas(linea="EPP")
        self.assertEqual(set(filas), {self.p_cat_inactiva.pk})
        self.assertEqual({f["categoria_producto_linea"] for f in filas.values()}, {"EPP"})
        sin_linea = self._filas(linea="SIN_LINEA")
        self.assertEqual({f["categoria_producto_linea"] for f in sin_linea.values()}, {"", None})

    def test_consultas_constantes(self):
        client = APIClient()
        client.force_authenticate(user=self.user_a)
        for params, consultas in (({}, 1), ({"limit": 50}, 2)):
            with self.subTest(**params):
                with self.assertNumQueries(consultas):
                    self.assertEqual(client.get(PRODUCTOS_URL, params).status_code, 200)
        Producto.objects.bulk_create([
            Producto(
                empresa=self.empresa_a, nombre=f"Más {i}", codigo=f"M{i:03d}",
                categoria_producto=(self.cat_a, self.cat_inactiva, self.cat_industrial, None)[i % 4],
            )
            for i in range(30)
        ])
        for params, consultas in (({}, 1), ({"limit": 50}, 2)):
            with self.subTest(**params, filas="+30"):
                with self.assertNumQueries(consultas):
                    self.assertEqual(client.get(PRODUCTOS_URL, params).status_code, 200)

    def test_selector_no_cambia(self):
        data = self._ok(SELECTOR_PRODUCTOS_URL)
        for fila in data["results"]:
            self.assertEqual(set(fila), SelectorProductosTests.CAMPOS)

    def test_aislamiento(self):
        self.assertEqual(set(self._filas(self.user_b)), {self.p_b.pk})
        self.assertEqual(self._filas(self.sin_empresa), {})
        filas_super = self._filas(self.superuser)
        self.assertNotIn(self.p_b.pk, filas_super)
        self.assertEqual(self._campos(filas_super[self.p_cat_inactiva.pk]), ("Cat vieja", "EPP"))
        # Detalle de otra empresa: 404.
        self.assertEqual(self._get(f"{PRODUCTOS_URL}{self.p_cat_inactiva.pk}/", self.user_b).status_code, 404)


class SchemaProductoCategoriaTests(SimpleTestCase):
    """drf-spectacular: los campos de EC-905 en ``Producto``, de sólo lectura y
    nulables; no en ``ProductoSelector``."""

    databases = "__all__"

    def test_campos_en_el_schema(self):
        from drf_spectacular.generators import SchemaGenerator

        componentes = SchemaGenerator().get_schema(request=None, public=True)["components"]["schemas"]
        props = componentes["Producto"]["properties"]
        nombre = props["categoria_producto_nombre"]
        self.assertEqual((nombre["type"], nombre.get("nullable"), nombre.get("readOnly")), ("string", True, True))
        linea = props["categoria_producto_linea"]
        self.assertTrue(linea.get("readOnly"))
        self.assertTrue(linea.get("nullable"))
        self.assertNotIn("categoria_producto_nombre", componentes["ProductoSelector"]["properties"])
        self.assertNotIn("categoria_producto_linea", componentes["ProductoSelector"]["properties"])
        # De sólo lectura en el contrato: fuera de los componentes de petición.
        for componente in ("ProductoRequest", "PatchedProductoRequest"):
            with self.subTest(componente=componente):
                peticion = componentes[componente]["properties"]
                self.assertIn("nombre", peticion)
                self.assertTrue(
                    {"categoria_producto_nombre", "categoria_producto_linea"}.isdisjoint(peticion), peticion,
                )


class AltaProductoPermisoTests(TestCase):
    """Alta de producto y variante (normal y ``onboarding``): ``C-PRODUCCION-OP`` o
    ``C-CONFIGURACION``. ``R-PRODUCCION`` sola ya no alcanza; leer y editar no cambian."""

    @classmethod
    def setUpTestData(cls):
        from seguridad.models import Permiso, UsuarioPermiso

        cls.empresa = Empresa.objects.create(codigo="alta-perm", razon_social="Alta")
        cls.tipo = TipoProducto.objects.create(codigo="PT")
        cls.cat = CategoriaProducto.objects.create(empresa=cls.empresa, nombre="Playera", codigo="PLA")
        cls.color = Color.objects.create(nombre="Negro", codigo="NEG", codigo_hex="#000000")
        cls.prod = Producto.objects.create(
            empresa=cls.empresa, categoria_producto=cls.cat, tipo=cls.tipo, nombre="Base", codigo="PLA00",
        )

        def usuario(nombre, *claves, **extra):
            u = Usuario.objects.create(username=nombre, email=f"{nombre}@alta.test", empresa=cls.empresa, **extra)
            for clave in claves:
                permiso, _ = Permiso.objects.get_or_create(clave=clave, defaults={"nombre": clave})
                UsuarioPermiso.objects.create(
                    usuario=u, permiso=permiso, tipo=UsuarioPermiso.TIPO_GRANT, empresa=cls.empresa,
                )
            return u

        cls.solo_lectura = usuario("lectura", "R-PRODUCCION")
        cls.con_op = usuario("con-op", "R-PRODUCCION", "C-PRODUCCION-OP")
        cls.con_config = usuario("con-config", "C-CONFIGURACION")
        cls.admin = usuario("admin", is_admin_empresa=True)

    def _client(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def _altas(self, user):
        c = self._client(user)
        producto = {"nombre": "Nuevo", "tipo": self.tipo.pk, "categoria_producto": self.cat.pk, "precio_base": "1"}
        variante = {"producto": self.prod.pk, "color": self.color.pk, "precio_base": "1"}
        return {
            "producto": c.post(PRODUCTOS_URL, producto, format="json").status_code,
            "producto_onboarding": c.post(f"{PRODUCTOS_URL}onboarding/", producto, format="json").status_code,
            "variante": c.post(VARIANTES_URL, variante, format="json").status_code,
            "variante_onboarding": c.post(f"{VARIANTES_URL}onboarding/", variante, format="json").status_code,
        }

    def test_solo_r_produccion_no_da_de_alta(self):
        self.assertEqual(set(self._altas(self.solo_lectura).values()), {403})

    def test_con_c_produccion_op_si(self):
        self.assertNotIn(403, self._altas(self.con_op).values())

    def test_con_c_configuracion_si(self):
        self.assertNotIn(403, self._altas(self.con_config).values())

    def test_admin_de_empresa_si(self):
        self.assertNotIn(403, self._altas(self.admin).values())

    def test_solo_r_produccion_sigue_leyendo_y_editando(self):
        c = self._client(self.solo_lectura)
        self.assertEqual(c.get(PRODUCTOS_URL).status_code, 200)
        self.assertEqual(c.get(VARIANTES_URL).status_code, 200)
        self.assertEqual(c.patch(f"{PRODUCTOS_URL}{self.prod.pk}/", {"nombre": "Base 2"}, format="json").status_code, 200)


class OnboardingVarianteCatalogoOficialTests(TestCase):
    """``producto-variante/onboarding/`` con productos del catálogo oficial (EC-1057):
    sin ``codigo`` arma el SKU como los cargados de Proscai (``cod_proscai`` + clave del
    color + clave de la talla, sin separador). Con ``codigo``, el formato de desarrollo de
    siempre. Una variante por producto, color y talla en ambos formatos."""

    URL = f"{VARIANTES_URL}onboarding/"

    @classmethod
    def setUpTestData(cls):
        cls.empresa_a = Empresa.objects.create(codigo="ofi-a", razon_social="Ofi A SA")
        cls.empresa_b = Empresa.objects.create(codigo="ofi-b", razon_social="Ofi B SA")
        cls.pt = TipoProducto.objects.create(codigo="PT")
        cls.mp = TipoProducto.objects.create(codigo="MP")
        cls.marino = Color.objects.create(nombre="MARINO", codigo="703", codigo_hex="#000080", cod_proscai="MAR")
        cls.marino_rojo = Color.objects.create(nombre="MARINO/ROJO", codigo="M/R", codigo_hex="#000080", cod_proscai="M/R")
        cls.sin_clave = Color.objects.create(nombre="LILA", codigo="999", codigo_hex="#C8A2C8")
        cls.m = Talla.objects.create(nombre="M", cod_proscai="M")
        cls.dos_xch = Talla.objects.create(nombre="2XCH", cod_proscai="2XC")
        cls.talla_sin_clave = Talla.objects.create(nombre="7XG")

        def categoria(empresa, codigo):
            cat = CategoriaProducto.objects.create(empresa=empresa, nombre=f"Bata {codigo}", codigo=codigo, descripcion="Bata")
            for talla in (cls.m, cls.dos_xch, cls.talla_sin_clave):
                CategoriaProductoTalla.objects.create(categoria_producto=cat, talla=talla)
            return cat

        cls.cat_a = categoria(cls.empresa_a, "600")
        cls.cat_b = categoria(cls.empresa_b, "600")

        def producto(empresa, cat, codigo, cod_proscai, tipo=None):
            return Producto.objects.create(
                empresa=empresa, categoria_producto=cat, tipo=tipo or cls.pt, nombre=f"Bata {cod_proscai or codigo}",
                codigo=codigo, cod_proscai=cod_proscai, precio_base="100.00",
            )

        cls.oficial = producto(cls.empresa_a, cls.cat_a, None, "A00007")
        cls.oficial_mp = producto(cls.empresa_a, None, None, "C00009", tipo=cls.mp)
        cls.oficial_b = producto(cls.empresa_b, cls.cat_b, None, "A00008")
        cls.desarrollo = producto(cls.empresa_a, cls.cat_a, "60001", "")
        cls.sin_codigos = producto(cls.empresa_a, cls.cat_a, None, "")

        # Variante oficial cargada de Proscai y una de desarrollo con un SKU heredado
        # (sin guiones): el onboarding no las duplica aunque su SKU no coincida.
        cls.cargada = ProductoVariante.objects.create(
            producto=cls.oficial, empresa=cls.empresa_a, color=cls.marino, talla=cls.m,
            sku="A00007MARM", cod_proscai="A00007MARM", precio_base="100.00",
        )
        ProductoVariante.objects.create(
            producto=cls.desarrollo, empresa=cls.empresa_a, color=cls.marino, talla=cls.m,
            sku="60001703M", precio_base="100.00",
        )
        cls.user_a = Usuario.objects.create(
            username="ofi@cat.test", email="ofi@cat.test", empresa=cls.empresa_a, is_admin_empresa=True,
        )

    def _post(self, producto, color, talla=None):
        client = APIClient()
        client.force_authenticate(user=self.user_a)
        body = {"producto": producto.pk, "color": color.pk, "precio_base": "100.00"}
        if talla is not None:
            body["talla"] = talla.pk
        return client.post(self.URL, body, format="json")

    def _sin_altas(self, producto):
        return ProductoVariante.objects.filter(producto=producto).count()

    def test_oficial_arma_el_sku_oficial_y_su_cod_proscai(self):
        resp = self._post(self.oficial, self.marino, self.dos_xch)
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(resp.json()["sku"], "A00007MAR2XC")
        variante = ProductoVariante.objects.get(pk=resp.json()["id"])
        self.assertEqual((variante.sku, variante.cod_proscai), ("A00007MAR2XC", "A00007MAR2XC"))
        self.assertEqual(variante.empresa_id, self.empresa_a.pk)
        # #1683: la respuesta trae el código del producto y el de la variante (su SKU).
        codigos = [resp.json()[c] for c in ("cod_proscai", "producto_cod_proscai", "variante_cod_proscai")]
        self.assertEqual(codigos, ["A00007", "A00007", "A00007MAR2XC"])

    def test_oficial_conserva_la_diagonal_del_color(self):
        resp = self._post(self.oficial, self.marino_rojo, self.m)
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(resp.json()["sku"], "A00007M/RM")

    def test_oficial_sin_talla_si_no_es_producto_terminado(self):
        resp = self._post(self.oficial_mp, self.marino)
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(resp.json()["sku"], "C00009MAR")

    def test_color_sin_clave_proscai_es_400(self):
        antes = self._sin_altas(self.oficial)
        resp = self._post(self.oficial, self.sin_clave, self.m)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {
            "color": "El color 'LILA' no tiene clave Proscai; no se puede generar el SKU oficial.",
        })
        self.assertEqual(self._sin_altas(self.oficial), antes)

    def test_talla_sin_clave_proscai_es_400(self):
        resp = self._post(self.oficial, self.marino, self.talla_sin_clave)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {
            "talla": "La talla '7XG' no tiene clave Proscai; no se puede generar el SKU oficial.",
        })

    def test_sin_codigo_ni_cod_proscai_es_400(self):
        resp = self._post(self.sin_codigos, self.marino, self.m)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {
            "producto": "El producto no tiene codigo ni cod_proscai; no se puede generar el SKU.",
        })
        self.assertEqual(self._sin_altas(self.sin_codigos), 0)

    def test_combinacion_existente_oficial_es_400(self):
        resp = self._post(self.oficial, self.marino, self.m)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {
            "sku": "Ya existe una variante de este producto con ese color y talla (SKU 'A00007MARM').",
        })
        self.assertEqual(self._sin_altas(self.oficial), 1)

    def test_combinacion_existente_desarrollo_es_400(self):
        # Antes se creaba ``60001-703-M`` junto a ``60001703M``: mismo producto, color y talla.
        resp = self._post(self.desarrollo, self.marino, self.m)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {
            "sku": "Ya existe una variante de este producto con ese color y talla (SKU '60001703M').",
        })
        self.assertFalse(ProductoVariante.objects.filter(sku="60001-703-M").exists())

    def test_desarrollo_conserva_su_formato(self):
        # Aunque el color y la talla tengan clave Proscai, el producto con ``codigo`` no la usa.
        resp = self._post(self.desarrollo, self.marino, self.dos_xch)
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(resp.json()["sku"], "60001-703-2XCH")
        self.assertEqual(ProductoVariante.objects.get(pk=resp.json()["id"]).cod_proscai, "")
        self.assertEqual(resp.json()["variante_cod_proscai"], "")  # #1683

    def test_producto_dado_de_baja_es_400(self):
        # #1690: la baja es lógica (#531); no se le crean variantes.
        Producto.objects.filter(pk=self.oficial.pk).update(activo=False)
        antes = self._sin_altas(self.oficial)
        resp = self._post(self.oficial, self.marino, self.dos_xch)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(set(resp.json()), {"producto"})
        self.assertEqual(self._sin_altas(self.oficial), antes)

    def test_producto_de_otra_empresa_sigue_rechazado(self):
        resp = self._post(self.oficial_b, self.marino, self.m)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"producto": "No pertenece a tu empresa."})
        self.assertEqual(self._sin_altas(self.oficial_b), 0)

    def test_combinacion_existente_inactiva_pide_reactivarla(self):
        ProductoVariante.objects.filter(pk=self.cargada.pk).update(activo=False)
        resp = self._post(self.oficial, self.marino, self.m)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"sku": (
            "Ya existe una variante inactiva de este producto con ese color y talla "
            "(SKU 'A00007MARM'); reactívala en lugar de crear otra."
        )})

    def test_carrera_por_el_sku_responde_400_y_no_500(self):
        # Otra alta gana el SKU entre el ``exists`` y el INSERT (#782): el INSERT real
        # choca con ``uq_variante_empresa_sku`` y se reconoce por el nombre de la restricción.
        from unittest import mock

        from django.db.models.query import QuerySet

        otro = Producto.objects.create(empresa=self.empresa_a, tipo=self.mp, nombre="Otro", cod_proscai="C00010")
        ProductoVariante.objects.create(
            producto=otro, empresa=self.empresa_a, color=self.marino, sku="C00009MAR", precio_base="1",
        )
        with mock.patch.object(QuerySet, "exists", return_value=False):
            resp = self._post(self.oficial_mp, self.marino)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"sku": "El SKU 'C00009MAR' ya existe."})
        self.assertEqual(self._sin_altas(self.oficial_mp), 0)

    def test_carrera_sin_nombre_de_restriccion_vuelve_a_buscar_el_sku(self):
        # Sin ``diag`` (otro motor): el choque se confirma buscando el SKU otra vez. La
        # otra alta ya está en la base; la revisión previa no la vio (``exists`` False) y
        # la segunda búsqueda sí. ``oficial_mp`` no tiene categoría ni talla: son las dos
        # únicas llamadas a ``exists``.
        from unittest import mock

        from django.db import IntegrityError
        from django.db.models.query import QuerySet

        from catalogo.api.serializers import ProductoVarianteOnboardingSerializer

        otro = Producto.objects.create(empresa=self.empresa_a, tipo=self.mp, nombre="Otro", cod_proscai="C00010")
        ProductoVariante.objects.create(
            producto=otro, empresa=self.empresa_a, color=self.marino, sku="C00009MAR", precio_base="1",
        )
        with mock.patch.object(QuerySet, "exists", side_effect=[False, True]),                 mock.patch.object(ProductoVarianteOnboardingSerializer, "save", side_effect=IntegrityError("uq")):
            resp = self._post(self.oficial_mp, self.marino)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"sku": "El SKU 'C00009MAR' ya existe."})

    def test_otro_integrity_error_no_se_disfraza_de_sku_repetido(self):
        from unittest import mock

        from django.db import IntegrityError

        from catalogo.api.serializers import ProductoVarianteOnboardingSerializer

        with mock.patch.object(ProductoVarianteOnboardingSerializer, "save", side_effect=IntegrityError("fk")):
            with self.assertRaises(IntegrityError):
                self._post(self.oficial, self.marino, self.dos_xch)


class CodigoVisibleProductoTests(SimpleTestCase):
    """Las dos reglas de código visible del producto (#1689, EC-1056): ``identificador``
    (documentos y etiquetas) lleva ``codigo`` primero; ``clave_material`` (compras y
    producción), ``cod_proscai`` primero. Ambas recortan espacios y dan ``""`` sin código."""

    CASOS = [
        # (codigo, cod_proscai, identificador, clave_material)
        ("60001", "1FE00-NEG", "60001", "1FE00-NEG"),
        ("60001", "", "60001", "60001"),
        (None, "1FE00-NEG", "1FE00-NEG", "1FE00-NEG"),
        ("   ", "1FE00-NEG", "1FE00-NEG", "1FE00-NEG"),
        ("60001", "   ", "60001", "60001"),
        (" 60001 ", " 1FE00-NEG ", "60001", "1FE00-NEG"),
        (None, "", "", ""),
        ("  ", "  ", "", ""),
    ]

    def test_staticmethods_para_filas_de_values(self):
        for codigo, cod_proscai, identificador, clave in self.CASOS:
            with self.subTest(codigo=codigo, cod_proscai=cod_proscai):
                self.assertEqual(Producto.identificador_de(codigo, cod_proscai), identificador)
                self.assertEqual(Producto.clave_material_de(codigo, cod_proscai), clave)

    def test_propiedades_de_la_instancia(self):
        for codigo, cod_proscai, identificador, clave in self.CASOS:
            with self.subTest(codigo=codigo, cod_proscai=cod_proscai):
                producto = Producto(codigo=codigo, cod_proscai=cod_proscai)
                self.assertEqual(producto.identificador, identificador)
                self.assertEqual(producto.clave_material, clave)


def _migracion_claves_proscai():
    import importlib

    return importlib.import_module("catalogo.migrations.0040_color_talla_cod_proscai_backfill")


class CalcularClavesProscaiTests(SimpleTestCase):
    """Regla de ``catalogo/0040``: segmento de color (3 caracteres tras ``cod_proscai``) y
    de talla (el resto), únicos por color y por talla, sin elegir ante un conflicto."""

    def _fila(self, sku, color_id, talla_id, cod="A00007"):
        return {"sku": sku, "cod_proscai": cod, "color_id": color_id, "talla_id": talla_id}

    def test_saca_las_claves_de_color_y_talla(self):
        m = _migracion_claves_proscai()
        colores, tallas = m.calcular_claves([
            self._fila("A00007MARM", 1, 10),
            self._fila("a00007mar2xc", 1, 11),
            self._fila("B00066M/R2XC", 2, 11, cod="B00066"),
            self._fila("B02367CIE", 3, None, cod="B02367"),
        ])
        self.assertEqual(colores, {1: "MAR", 2: "M/R", 3: "CIE"})
        self.assertEqual(tallas, {10: "M", 11: "2XC"})

    def test_sin_variantes_no_hay_claves(self):
        self.assertEqual(_migracion_claves_proscai().calcular_claves([]), ({}, {}))

    def test_cod_proscai_de_solo_espacios_no_aporta_claves(self):
        m = _migracion_claves_proscai()
        filas = [self._fila("A00007MARM", 1, 10), self._fila("B00001MARM", 1, 10, cod="   ")]
        self.assertEqual(m.calcular_claves(filas), ({1: "MAR"}, {10: "M"}))

    def test_ignora_solo_los_skus_excluidos_de_z00172(self):
        m = _migracion_claves_proscai()
        filas = [
            self._fila("Z00172ESP3XG", 1, 8, cod="Z00172"),
            self._fila("Z00172ESP03X", 1, 8, cod="Z00172"),
            self._fila("Z00172ESP05X", 1, 15, cod="Z00172"),
            self._fila("Z00172ESP5XG", 1, 15, cod="Z00172"),
        ]
        self.assertEqual(m.calcular_claves(filas), ({1: "ESP"}, {8: "3XG", 15: "5XG"}))
        # El mismo error en otro producto no se tolera.
        with self.assertRaisesMessage(m.ConflictoClavesProscai, "Talla 8 con varios segmentos: ['03X', '3XG']"):
            m.calcular_claves(filas + [self._fila("Z00999ESP03X", 1, 8, cod="Z00999")])

    def test_color_con_dos_segmentos_falla(self):
        m = _migracion_claves_proscai()
        with self.assertRaisesMessage(m.ConflictoClavesProscai, "Color 1 con varios segmentos: ['MAR', 'MRN']"):
            m.calcular_claves([self._fila("A00007MARM", 1, 10), self._fila("A00007MRNG", 1, 12)])

    def test_segmento_de_dos_colores_falla(self):
        m = _migracion_claves_proscai()
        with self.assertRaisesMessage(m.ConflictoClavesProscai, "segmento 'MAR' compartido por colores [1, 2]"):
            m.calcular_claves([self._fila("A00007MARM", 1, 10), self._fila("A00007MARG", 2, 12)])

    def test_segmento_de_dos_tallas_falla(self):
        m = _migracion_claves_proscai()
        with self.assertRaisesMessage(m.ConflictoClavesProscai, "segmento 'M' compartido por tallas [10, 11]"):
            m.calcular_claves([self._fila("A00007MARM", 1, 10), self._fila("A00007NEGM", 2, 11)])

    def test_sku_sin_la_forma_oficial_falla(self):
        m = _migracion_claves_proscai()
        with self.assertRaises(m.ConflictoClavesProscai):
            m.calcular_claves([self._fila("B00001MARM", 1, 10)])
        with self.assertRaises(m.ConflictoClavesProscai):
            m.calcular_claves([self._fila("A00007MA", 1, None)])
        with self.assertRaises(m.ConflictoClavesProscai):
            m.calcular_claves([self._fila("A00007MAR", 1, 10)])


class LlenarClavesProscaiTests(TestCase):
    """``catalogo/0040`` sobre la base: sólo lee variantes de productos oficiales,
    llena claves vacías, es idempotente y falla si una clave guardada no coincide."""

    @classmethod
    def setUpTestData(cls):
        empresa = Empresa.objects.create(codigo="bf", razon_social="BF SA")
        cls.marino = Color.objects.create(nombre="MARINO", codigo="703", codigo_hex="#000080")
        cls.negro = Color.objects.create(nombre="NEGRO", codigo="800", codigo_hex="#000000")
        cls.m = Talla.objects.create(nombre="M")
        cls.dos_xch = Talla.objects.create(nombre="2XCH")
        oficial = Producto.objects.create(empresa=empresa, nombre="Oficial", cod_proscai="A00007")
        desarrollo = Producto.objects.create(empresa=empresa, nombre="Dev", codigo="60001", cod_proscai="1FE00-NEG")
        for color, talla, sku in ((cls.marino, cls.m, "A00007MARM"), (cls.marino, cls.dos_xch, "A00007MAR2XC")):
            ProductoVariante.objects.create(
                producto=oficial, empresa=empresa, color=color, talla=talla, sku=sku, precio_base="1",
            )
        # Un producto de desarrollo no aporta claves aunque tenga ``cod_proscai``.
        ProductoVariante.objects.create(
            producto=desarrollo, empresa=empresa, color=cls.negro, talla=cls.m, sku="60001-800-M", precio_base="1",
        )

    def _correr(self):
        from django.apps import apps

        _migracion_claves_proscai().llenar_claves(apps, None)

    def _claves(self):
        return (
            dict(Color.objects.filter(pk__in=[self.marino.pk, self.negro.pk]).values_list("pk", "cod_proscai")),
            dict(Talla.objects.filter(pk__in=[self.m.pk, self.dos_xch.pk]).values_list("pk", "cod_proscai")),
        )

    def test_llena_y_es_idempotente(self):
        esperado = (
            {self.marino.pk: "MAR", self.negro.pk: None},
            {self.m.pk: "M", self.dos_xch.pk: "2XC"},
        )
        self._correr()
        self.assertEqual(self._claves(), esperado)
        self._correr()
        self.assertEqual(self._claves(), esperado)

    def test_clave_vacia_cuenta_como_sin_clave(self):
        Color.objects.filter(pk=self.marino.pk).update(cod_proscai="")
        self._correr()
        self.assertEqual(Color.objects.get(pk=self.marino.pk).cod_proscai, "MAR")

    def test_clave_guardada_distinta_falla_sin_escribir(self):
        Color.objects.filter(pk=self.marino.pk).update(cod_proscai="MRN")
        m = _migracion_claves_proscai()
        with self.assertRaisesMessage(m.ConflictoClavesProscai, "guardada 'MRN', calculada 'MAR'"):
            self._correr()
        self.assertEqual(Color.objects.get(pk=self.marino.pk).cod_proscai, "MRN")


class ClaveProscaiColorTallaApiTests(TestCase):
    """``cod_proscai`` de ``/catalogo/color/`` y ``/catalogo/talla/`` (EC-1057): sin
    espacios, en mayúsculas, vacío = ``null`` y única (``uq_color_cod_proscai``,
    ``uq_talla_cod_proscai``) con 400 en vez de ``IntegrityError``."""

    @classmethod
    def setUpTestData(cls):
        cls.marino = Color.objects.create(nombre="MARINO", codigo="703", codigo_hex="#000080", cod_proscai="MAR")
        cls.azul = Color.objects.create(nombre="AZUL", codigo="700", codigo_hex="#0000FF")
        cls.dos_xch = Talla.objects.create(nombre="2XCH", cod_proscai="2XC")
        cls.m = Talla.objects.create(nombre="M")
        cls.superuser = Usuario.objects.create(
            username="clave@cat.test", email="clave@cat.test", is_superuser=True, is_staff=True,
        )

    def _patch(self, url, body):
        client = APIClient()
        client.force_authenticate(user=self.superuser)
        return client.patch(url, body, format="json")

    def test_color_normaliza_la_clave(self):
        resp = self._patch(f"{COLORES_URL}{self.azul.pk}/", {"cod_proscai": " azu "})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(Color.objects.get(pk=self.azul.pk).cod_proscai, "AZU")

    def test_color_vacio_o_espacios_quedan_en_null(self):
        for valor in ("", "   "):
            resp = self._patch(f"{COLORES_URL}{self.marino.pk}/", {"cod_proscai": valor})
            self.assertEqual(resp.status_code, 200, resp.content)
            self.assertIsNone(Color.objects.get(pk=self.marino.pk).cod_proscai)
            Color.objects.filter(pk=self.marino.pk).update(cod_proscai="MAR")

    def test_color_clave_repetida_es_400(self):
        resp = self._patch(f"{COLORES_URL}{self.azul.pk}/", {"cod_proscai": "mar"})
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"cod_proscai": ["La clave Proscai 'MAR' ya la tiene 'MARINO'."]})
        # Volver a guardar la suya no choca consigo misma.
        self.assertEqual(self._patch(f"{COLORES_URL}{self.marino.pk}/", {"cod_proscai": "MAR"}).status_code, 200)

    def test_color_clave_de_menos_de_tres_es_400(self):
        resp = self._patch(f"{COLORES_URL}{self.azul.pk}/", {"cod_proscai": "AZ"})
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("cod_proscai", resp.json())

    def test_talla_clave_repetida_es_400_y_vacia_null(self):
        resp = self._patch(f"{TALLAS_URL}{self.m.pk}/", {"cod_proscai": "2xc"})
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"cod_proscai": ["La clave Proscai '2XC' ya la tiene '2XCH'."]})
        resp = self._patch(f"{TALLAS_URL}{self.dos_xch.pk}/", {"cod_proscai": " "})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertIsNone(Talla.objects.get(pk=self.dos_xch.pk).cod_proscai)

    def test_la_base_rechaza_claves_repetidas(self):
        from django.db import IntegrityError, transaction

        with self.assertRaises(IntegrityError), transaction.atomic():
            Color.objects.filter(pk=self.azul.pk).update(cod_proscai="MAR")
        # Sin clave (null) no cuenta: varios colores pueden no tener.
        Color.objects.create(nombre="UVA", codigo="610", codigo_hex="#5B2C6F")


class VarianteCombinacionUnicaApiTests(TestCase):
    """``POST/PUT/PATCH producto-variante/`` también rechaza una segunda variante del
    mismo producto, color y talla (EC-1057), con el mismo mensaje que el onboarding;
    el formato del SKU sigue libre."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(codigo="comb", razon_social="Comb SA")
        cls.color = Color.objects.create(nombre="MARINO", codigo="703", codigo_hex="#000080")
        cls.otro_color = Color.objects.create(nombre="NEGRO", codigo="800", codigo_hex="#000000")
        cls.m = Talla.objects.create(nombre="M")
        cls.g = Talla.objects.create(nombre="G")
        cls.producto = Producto.objects.create(empresa=cls.empresa, nombre="Bata", cod_proscai="A00007")
        cls.existente = ProductoVariante.objects.create(
            producto=cls.producto, empresa=cls.empresa, color=cls.color, talla=cls.m,
            sku="A00007MARM", precio_base="100.00",
        )
        cls.otra = ProductoVariante.objects.create(
            producto=cls.producto, empresa=cls.empresa, color=cls.otro_color, talla=cls.m,
            sku="A00007NEGM", precio_base="100.00",
        )
        cls.user = Usuario.objects.create(
            username="comb@cat.test", email="comb@cat.test", empresa=cls.empresa, is_admin_empresa=True,
        )

    def _client(self):
        client = APIClient()
        client.force_authenticate(user=self.user)
        return client

    def _body(self, **cambios):
        body = {
            "producto": self.producto.pk, "empresa": self.empresa.pk, "color": self.color.pk,
            "talla": self.m.pk, "sku": "A00007-703-M", "precio_base": "100.00",
        }
        return {**body, **cambios}

    def test_alta_de_combinacion_existente_es_400(self):
        resp = self._client().post(VARIANTES_URL, self._body(), format="json")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"sku": [
            "Ya existe una variante de este producto con ese color y talla (SKU 'A00007MARM')."
        ]})

    def test_alta_de_combinacion_nueva_acepta_cualquier_sku(self):
        resp = self._client().post(VARIANTES_URL, self._body(talla=self.g.pk, sku="libre-1"), format="json")
        self.assertEqual(resp.status_code, 201, resp.content)

    def test_mover_a_una_combinacion_ocupada_es_400(self):
        resp = self._client().patch(f"{VARIANTES_URL}{self.otra.pk}/", {"color": self.color.pk}, format="json")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("A00007MARM", resp.json()["sku"][0])

    def test_editar_la_propia_no_choca_consigo_misma(self):
        c = self._client()
        resp = c.patch(f"{VARIANTES_URL}{self.existente.pk}/", {"precio_base": "120.00"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        resp = c.put(f"{VARIANTES_URL}{self.existente.pk}/", self._body(sku="A00007MARM"), format="json")
        self.assertEqual(resp.status_code, 200, resp.content)


class VarianteSkuRepetido1949Tests(TestCase):
    """#1949: un SKU que ya usa otra variante de la empresa es 400 en ``sku``, al crear y al
    editar, también cuando otra petición lo guarda entre la validación y el guardado."""

    setUpTestData = classmethod(VarianteCombinacionUnicaApiTests.setUpTestData.__func__)
    _client = VarianteCombinacionUnicaApiTests._client
    _body = VarianteCombinacionUnicaApiTests._body

    REPETIDO = {"sku": ["El SKU 'A00007NEGM' ya existe."]}

    def _url(self, variante):
        return f"{VARIANTES_URL}{variante.pk}/"

    def _escrituras(self):
        c = self._client()
        return (
            ("post", lambda sku: c.post(VARIANTES_URL, self._body(talla=self.g.pk, sku=sku), format="json")),
            ("patch", lambda sku: c.patch(self._url(self.existente), {"sku": sku}, format="json")),
            ("put", lambda sku: c.put(self._url(self.existente), self._body(sku=sku), format="json")),
        )

    def test_sku_repetido_es_400_en_sku(self):
        for metodo, llamar in self._escrituras():
            with self.subTest(metodo):
                resp = llamar("A00007NEGM")
                self.assertEqual((resp.status_code, resp.json()), (400, self.REPETIDO))
        self.existente.refresh_from_db()
        self.assertEqual(self.existente.sku, "A00007MARM")

    def test_el_propio_y_el_de_otra_empresa_se_permiten(self):
        otra = Empresa.objects.create(codigo="comb-2", razon_social="Comb 2")
        producto = Producto.objects.create(empresa=otra, nombre="Bata", cod_proscai="A00007")
        ProductoVariante.objects.create(
            producto=producto, empresa=otra, color=self.color, talla=self.m, sku="DE-OTRA", precio_base="1")
        for metodo, llamar in self._escrituras()[1:]:
            for sku in ("A00007MARM", "DE-OTRA", "A00007MARM"):
                with self.subTest(metodo=metodo, sku=sku):
                    self.assertEqual(llamar(sku).status_code, 200)

    def test_editar_otro_campo_no_revisa_el_sku(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as consultas:
            self._client().patch(self._url(self.existente), {"precio_base": "1"}, format="json")
        self.assertFalse([q for q in consultas if '"sku" = ' in q["sql"] and "SELECT 1" in q["sql"]])

    def test_carrera_es_400_y_no_500(self):
        from unittest import mock

        from catalogo.api.serializers import ProductoVarianteSerializer

        # La otra petición aún no guardaba cuando se validó.
        original = ProductoVarianteSerializer.validate

        def sin_ver_la_otra(serializer, attrs):
            sku = attrs.pop("sku")
            attrs = original(serializer, attrs)
            return {**attrs, "sku": sku}

        for metodo, llamar in self._escrituras():
            with self.subTest(metodo), mock.patch.object(ProductoVarianteSerializer, "validate", sin_ver_la_otra):
                resp = llamar("A00007NEGM")
                self.assertEqual((resp.status_code, resp.json()), (400, self.REPETIDO))

    def test_otro_integrity_error_no_se_presenta_como_sku_repetido(self):
        from unittest import mock

        from django.db import IntegrityError

        from catalogo.api.serializers import ProductoVarianteSerializer

        with mock.patch.object(ProductoVarianteSerializer, "save", side_effect=IntegrityError("otra")):
            with self.assertRaises(IntegrityError):
                self._client().patch(self._url(self.existente), {"sku": "NUEVO"}, format="json")

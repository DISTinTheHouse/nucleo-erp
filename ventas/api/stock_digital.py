"""Stock digital: ``/api/v1/ventas/stock-digital/`` (solo lectura).

Para Vendedores (CRM) y Mesa de Control: por SKU, la existencia real, lo
comprometido, lo que viene de producción y de compras, y la disponibilidad
digital que resulta. Las reglas están en ``ventas/services/stock_digital.py``.
Solo informa: no aparta piezas, no mueve inventario y no cambia cómo se autoriza
ni cómo se surte un pedido.

Alcance: la empresa activa del usuario, superusuario incluido (el stock es de una
empresa); sin empresa no se ve nada. Códigos: ``CODIGOS_STOCK_DIGITAL``.

Listado (50 por página, ``?page_size=`` entero de 1 a 200; otro valor → 400),
SKUs activos de producto terminado ordenados por producto, color y talla de chica a
grande (``_en_orden``, EC-1080), también con ``?variantes=``. ``?page=`` inválido o
fuera de rango → 404 "Página inválida.". Cada fila trae la próxima entrada (fecha,
folio y tipo de la OP/OC). Parámetros:

- ``?agrupar=producto``: la página es de productos, no de SKUs (``count`` y
  ``page_size`` cuentan productos: 20 por omisión, de 1 a 50) y trae todos los SKUs de
  sus productos que pasan los filtros, con la misma fila y el mismo orden; un producto
  nunca queda partido entre dos páginas. Cada fila trae además ``entradas``: las OP y
  OC que traen piezas de ese SKU (``{tipo, id, folio, fecha_entrega_estimada,
  pendiente}``, la primera es la próxima entrada), de las mismas consultas. Otro
  valor → 400.
- ``?q=`` por palabras, en cualquier orden: cada una en el SKU, el nombre de la
  variante, el del producto o el del color ("blusa marino", "oxford blusa"). Hasta
  ``MAX_PALABRAS`` distintas; más → 400.
- ``?producto=``, ``?categoria=``, ``?color=``, ``?talla=`` (ids).
- ``?variantes=1,2,3``: esos SKUs (hasta 200 distintos), aunque estén inactivos.
  Presente y vacío (``?variantes=``) → ninguno, no el catálogo (#1651).
- ``?sucursal=``: solo existencias, pedidos, OP y OC de esa sucursal. Con la regla
  de ``mis-sucursales`` (#1799): activa y, para quien no es superusuario ni admin
  de empresa, una de ``sucursales_permitidas()``; si no → 400.
- ``?solo=disponibles|faltantes|comprometidos|entradas|existencia``.

Detalle ``/{variante_id}/``: los mismos totales y de dónde salen (existencia por
almacén, pedidos que la comprometen con su entrega estimada, OP y OC por llegar).

Costo: el listado hace las mismas consultas sin importar cuántos SKUs trae.
"""
from django.contrib.postgres.fields import ArrayField
from django.db.models import BigIntegerField, BooleanField, F, Func, Q, Value
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet

from catalogo.models import Color, Producto, ProductoVariante
from catalogo.tallas import en_orden_de_talla
from nucleo.kpis import entero_estricto, entero_param, error_de_parametro
from nucleo.models import Sucursal
from nucleo.permisos import CODIGOS_STOCK_DIGITAL, LecturaPorCodigo
from nucleo.scope import sucursales_permitidas_q
from nucleo.selectores import q_param
from ventas.services import stock_digital as servicio

#: Lo que se vende y lo único que piden los pedidos.
TIPO_PRODUCTO_TERMINADO = "PT"
MAX_VARIANTES = 200
#: Palabras distintas de ``?q=``: cada una suma una condición a la consulta.
MAX_PALABRAS = 10
#: Filtros por id del listado y su campo.
FILTROS_ID = (
    ("producto", "producto_id"),
    ("categoria", "producto__categoria_producto_id"),
    ("color", "color_id"),
    ("talla", "talla_id"),
)
#: Valores de ``?agrupar=``.
AGRUPAR = ("producto",)


class _IgualAAlguno(Func):
    """``expr = ANY(%s)``: la lista va como UN parámetro (un arreglo), no como
    ``IN (%s, %s, …)``. Con ``?solo=`` la lista son los SKUs de toda la empresa que
    cumplen, y psycopg arma la consulta marcador por marcador: con 28 mil SKUs con
    existencia, ``?solo=existencia`` bajó de ~0.75 a ~0.4 s (local, catálogo sintético)."""
    arg_joiner = " = ANY("
    template = "%(expressions)s)"
    output_field = BooleanField()


def _en(campo, ids):
    return _IgualAAlguno(F(campo), Value(list(ids), output_field=ArrayField(BigIntegerField())))


class _Pagina(PageNumberPagination):
    page_size = 50
    page_size_query_param = "page_size"
    max_page_size = 200

    def get_page_size(self, request):
        """``?page_size=`` inválido → 400 como los demás filtros (#1426); antes caía
        en silencio a 50 (o a 200 si pasaba del tope)."""
        valor = entero_param(request, self.page_size_query_param, positivo=True)
        if valor is None:
            return self.page_size
        if valor > self.max_page_size:
            raise error_de_parametro(self.page_size_query_param, f"Máximo {self.max_page_size}.")
        return valor


class _PaginaDeProductos(_Pagina):
    """``?agrupar=producto``: ``page_size`` cuenta productos y cada uno trae todos sus SKUs
    (con el catálogo oficial, ~19 en promedio: ~53 mil SKUs en ~2,800 productos). Medido
    en local con 55 mil SKUs: 20 productos son ~330 filas en ~0.08 s y 50, ~900 en
    ~0.13 s; 200 eran ~3,900 filas en ~0.6 s."""
    page_size = 20
    max_page_size = 50


def _fila(v, totales):
    producto = v.producto
    return {
        "variante_id": v.pk,
        "sku": v.sku,
        "nombre": v.nombre,
        "producto_id": v.producto_id,
        "producto_nombre": producto.nombre,
        "categoria_id": producto.categoria_producto_id,
        "categoria_nombre": getattr(producto.categoria_producto, "nombre", None),
        "color_id": v.color_id,
        "color": v.color.nombre,
        "talla_id": v.talla_id,
        "talla": getattr(v.talla, "nombre", None),
        "activo": v.activo and producto.activo,
        **totales,
    }


def _en_orden(qs):
    """Producto, color y talla de chica a grande (EC-1080), en la BD para que la página
    salga ya ordenada. Producto y color van por su código Proscai, el prefijo del SKU
    (``A00149`` + ``GRO`` + talla): se conserva el agrupamiento que daba ordenar por SKU
    y solo cambia el orden de las tallas, que el sufijo del SKU dejaba alfabético
    (``2XCH``, ``2XG``, ``CH``…). Sin talla al final; ``sku`` y ``pk`` desempatan.

    Con la caché del orden fría suma una consulta al catálogo de tallas, una vez por
    proceso y por TTL (``catalogo.tallas.orden_tallas``), no por fila. Ya no usa el índice
    de ``sku``: en la copia local, 5 → 35 ms la página 1 y 72 → 146 ms la 300.

    #1827 (sin índice, por decisión): ``array_position(ARRAY[ids en orden], talla_id)`` en
    lugar del ``CASE`` de ``expresion_orden_talla`` no es más rápido. Con 53 mil SKUs
    sintéticos (2,800 productos, 40 tallas; mediana de EXPLAIN ANALYZE en 3 corridas), la
    página 1 tarda 19–33 ms con el ``CASE`` y 27–38 con ``array_position``; la 301 (OFFSET
    15,000), 56–81 y 84–91 ms. Ordenar por ``talla_id`` sin más cuesta lo mismo que el
    ``CASE``: el tiempo se va en leer y unir las 53 mil filas (~26 ms) y en ordenarlas."""
    return en_orden_de_talla(
        qs, "producto__cod_proscai", "producto_id", "color__cod_proscai", "color_id", desempate=("sku", "pk"),
    )


class StockDigitalViewSet(GenericViewSet):
    permission_classes = [IsAuthenticated, LecturaPorCodigo]
    codigos_lectura = {"list": CODIGOS_STOCK_DIGITAL, "retrieve": CODIGOS_STOCK_DIGITAL}
    pagination_class = _Pagina
    filter_backends = []
    http_method_names = ["get", "head", "options"]

    @property
    def paginator(self):
        """Con ``?agrupar=producto`` la página es de productos (``_PaginaDeProductos``)."""
        if not hasattr(self, "_paginator"):
            agrupar = self.request is not None and self._agrupar() == "producto"
            self._paginator = _PaginaDeProductos() if agrupar else self.pagination_class()
        return self._paginator

    def get_queryset(self):
        empresa_id = getattr(self.request.user, "empresa_id", None)
        if not empresa_id:
            return ProductoVariante.objects.none()
        return ProductoVariante.objects.filter(empresa_id=empresa_id)

    def _sucursal(self):
        """``?sucursal=`` con la regla de ``mis-sucursales`` (#1799): de la empresa
        activa y activa; quien no es superusuario ni admin de empresa, solo las de
        ``sucursales_permitidas()``. Una sola consulta, como antes."""
        sucursal_id = entero_param(self.request, "sucursal", positivo=True)
        if not sucursal_id:
            return sucursal_id
        user = self.request.user
        qs = Sucursal.objects.filter(pk=sucursal_id, empresa_id=user.empresa_id, activo=True)
        if not (user.is_superuser or getattr(user, "is_admin_empresa", False)):
            qs = qs.filter(sucursales_permitidas_q(user, campo="pk"))
        if not qs.exists():
            raise error_de_parametro("sucursal", "No es una sucursal activa de tu empresa a la que tengas acceso.")
        return sucursal_id

    def _variantes(self):
        """Ids de ``?variantes=``; ``None`` solo si el parámetro no viene. Presente y
        vacío es el conjunto vacío, como ``?variantes=,,`` (#1651). El tope es sobre
        los ids distintos, no sobre las partes repetidas (#1652)."""
        if "variantes" not in self.request.query_params:
            return None
        texto = self.request.query_params.get("variantes") or ""
        ids = {entero_estricto(x, "variantes", positivo=True) for x in texto.split(",") if x.strip()}
        if len(ids) > MAX_VARIANTES:
            raise error_de_parametro("variantes", f"Máximo {MAX_VARIANTES} ids.")
        return ids

    def _filtrar(self, qs):
        variantes = self._variantes()
        if variantes is None:
            qs = qs.filter(activo=True, producto__activo=True, producto__tipo__codigo=TIPO_PRODUCTO_TERMINADO)
        else:
            qs = qs.filter(pk__in=variantes)
        for nombre, campo in FILTROS_ID:
            valor = entero_param(self.request, nombre, positivo=True)
            if valor:
                qs = qs.filter(**{campo: valor})
        return qs

    def _palabras(self):
        """Palabras distintas de ``?q=`` (sin importar mayúsculas), en el orden en que vienen."""
        palabras = {}
        for palabra in q_param(self.request).split():
            palabras.setdefault(palabra.casefold(), palabra)
        if len(palabras) > MAX_PALABRAS:
            raise error_de_parametro("q", f"Máximo {MAX_PALABRAS} palabras.")
        return list(palabras.values())

    def _buscar(self, qs, empresa_id):
        """``?q=`` por palabras, en cualquier orden: cada palabra debe aparecer en el SKU, el
        nombre de la variante, el del producto o el del color ("blusa marino", "oxford
        blusa"). Una frase que antes coincidía completa sigue coincidiendo.

        Los productos (de la empresa) y colores que contienen cada palabra salen antes, en
        UNA consulta para todas (``UNION ALL``), así el filtro queda en una sola tabla:
        PostgreSQL combina los índices trigram de ``UPPER(sku)`` y ``UPPER(nombre)``
        (catalogo/0025 y 0038) con los de ``producto_id`` y ``color_id``. Un OR que cruzaba a
        ``productos`` recorría todo el catálogo (con el oficial, ~53 mil variantes)."""
        palabras = self._palabras()
        if not palabras or not empresa_id:
            return qs
        partes = [
            modelo.objects.filter(nombre__icontains=palabra, **filtro).order_by()
            .annotate(palabra=Value(i), es_color=Value(es_color)).values_list("pk", "palabra", "es_color")
            for i, palabra in enumerate(palabras)
            for modelo, filtro, es_color in ((Producto, {"empresa_id": empresa_id}, False), (Color, {}, True))
        ]
        productos, colores = [set() for _ in palabras], [set() for _ in palabras]
        for pk, i, es_color in partes[0].union(*partes[1:], all=True):
            (colores if es_color else productos)[i].add(pk)
        condicion = Q()
        for i, palabra in enumerate(palabras):
            cumple = Q(sku__icontains=palabra) | Q(nombre__icontains=palabra)
            for campo, ids in (("producto_id", productos[i]), ("color_id", colores[i])):
                if ids:
                    cumple |= _en(campo, ids)
            condicion &= cumple
        return qs.filter(condicion)

    def _agrupar(self):
        agrupar = (self.request.query_params.get("agrupar") or "").strip().lower()
        if agrupar and agrupar not in AGRUPAR:
            raise error_de_parametro("agrupar", f"Usa: {', '.join(AGRUPAR)}.")
        return agrupar

    def _pagina_de_productos(self, qs):
        """``?agrupar=producto``: la página es de productos, en el orden del listado
        (``count`` los cuenta: ``COUNT`` + ``LIMIT`` sobre ``productos``, con los SKUs que
        pasan los filtros en una subconsulta), y trae todos sus SKUs de ``qs``, en el orden
        de ``_en_orden`` (una consulta más)."""
        productos = self.paginate_queryset(
            Producto.objects.filter(pk__in=qs.values("producto_id")).order_by("cod_proscai", "pk")
            .values_list("pk", flat=True)
        )
        if not productos:
            return []
        return list(_en_orden(qs.filter(producto_id__in=productos)).values_list("pk", flat=True))

    def list(self, request, *args, **kwargs):
        solo = (request.query_params.get("solo") or "").strip().lower()
        if solo and solo not in servicio.FILTROS_SOLO:
            raise error_de_parametro("solo", f"Usa uno de: {', '.join(servicio.FILTROS_SOLO)}.")
        agrupar = self._agrupar()
        sucursal_id = self._sucursal()
        empresa_id = request.user.empresa_id
        qs = self._filtrar(self.get_queryset())
        datos = {}
        if solo and empresa_id:
            # El filtro depende de los totales: se calculan los de toda la empresa (las mismas
            # 5 consultas, que solo regresan los SKUs con algo, así que no crecen con el
            # catálogo) y la página se queda con los que cumplen y pasan los demás filtros.
            # Ningún ``solo`` acepta un SKU sin movimientos (``TOTALES_VACIOS``): bastan esos.
            datos = servicio.totales(empresa_id, None, sucursal_id, con_entradas=bool(agrupar))
            cumple = servicio.FILTROS_SOLO[solo]
            ids = [vid for vid, t in datos.items() if cumple(t)]
            qs = qs.filter(_en("pk", ids)) if ids else qs.none()
        qs = self._buscar(qs, empresa_id)
        # La página sale de la BD (``COUNT`` + ``LIMIT``/``OFFSET``), con o sin ``solo``:
        # con ``solo`` se traían y ordenaban todos los ids del filtro en cada petición (con
        # el catálogo oficial, ~53 mil variantes; #1664).
        if agrupar:
            pagina = self._pagina_de_productos(qs)
        else:
            pagina = self.paginate_queryset(_en_orden(qs).values_list("pk", flat=True))
        if pagina and not solo:
            datos = servicio.totales(empresa_id, pagina, sucursal_id, con_entradas=bool(agrupar))
        variantes = ProductoVariante.objects.select_related(
            "producto__categoria_producto", "color", "talla",
        ).in_bulk(pagina) if pagina else {}
        vacios = {**servicio.TOTALES_VACIOS, "entradas": ()} if agrupar else servicio.TOTALES_VACIOS
        filas = [_fila(variantes[i], datos.get(i, vacios)) for i in pagina]
        if agrupar:  # solo las de la página: con ``solo``, ``datos`` es de toda la empresa
            for fila in filas:
                fila["entradas"] = servicio.lista_de_entradas(fila["entradas"])
        return self.get_paginated_response(filas)

    def retrieve(self, request, *args, **kwargs):
        try:
            pk = entero_estricto(self.kwargs.get(self.lookup_field), "id", positivo=True)
        except ValidationError:
            pk = None
        variante = (
            self.get_queryset().select_related("producto__categoria_producto", "color", "talla")
            .filter(pk=pk).first() if pk else None
        )
        if variante is None:
            raise NotFound("No existe ese SKU en tu empresa.")
        d = servicio.detalle(variante.empresa_id, variante.pk, self._sucursal())
        return Response({**_fila(variante, d.pop("totales")), **d})

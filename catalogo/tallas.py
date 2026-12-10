"""Orden canónico de tallas, derivado solo de ``Talla.nombre``.

``Talla`` no tiene columna de orden ni de categoría, así que el orden se deduce
del texto. Secciones (confirmadas por negocio), en este orden:

0. Letras, de chica a grande: ``nXCH`` (n descendente), ``XCH``, ``CH``, ``M``,
   ``G``, ``XG``, ``nXG`` (n ascendente). La regla es algorítmica: un ``3XCH``
   o ``7XG`` futuro cae solo en su lugar.
1. Numéricas pares, ascendente por valor.
2. Numéricas impares, ascendente por valor.
3. Especiales: ``UNI``.
4. Desconocidas: cualquier otro valor, al final y en orden alfabético. Nunca se
   descartan ni truenan.

El nombre se normaliza (``strip`` + mayúsculas) antes de clasificar. Es la
única implementación del orden; abajo están las formas de aplicarla a consultas,
filas cargadas y serializers (EC-1080). No la repliques.
"""

import re

from django.db.models.manager import BaseManager
from rest_framework import serializers

SECCION_LETRAS = 0
SECCION_PARES = 1
SECCION_IMPARES = 2
SECCION_ESPECIALES = 3
SECCION_DESCONOCIDAS = 4

# Posición de las letras base; los múltiplos X se colocan relativos a ellas.
_LETRAS_BASE = {"CH": 0, "M": 1, "G": 2}
_ESPECIALES = {"UNI": 0}
_MULTIPLO_X = re.compile(r"([0-9]*)X(CH|G)")
_NUMERICA = re.compile(r"[0-9]+")


def talla_sort_key(nombre):
    """Clave de orden ``(seccion, posicion, nombre_normalizado)`` para ``sorted``."""
    texto = str(nombre or "").strip().upper()

    if texto in _LETRAS_BASE:
        return (SECCION_LETRAS, _LETRAS_BASE[texto], texto)

    multiplo = _MULTIPLO_X.fullmatch(texto)
    if multiplo:
        n = int(multiplo.group(1) or 1)
        if n >= 1:
            if multiplo.group(2) == "CH":
                # XCH = -1, 2XCH = -2, ...: más X, más chica.
                return (SECCION_LETRAS, _LETRAS_BASE["CH"] - n, texto)
            # XG = 3, 2XG = 4, ...: más X, más grande.
            return (SECCION_LETRAS, _LETRAS_BASE["G"] + n, texto)

    if _NUMERICA.fullmatch(texto):
        valor = int(texto)
        seccion = SECCION_PARES if valor % 2 == 0 else SECCION_IMPARES
        return (seccion, valor, texto)

    if texto in _ESPECIALES:
        return (SECCION_ESPECIALES, _ESPECIALES[texto], texto)

    return (SECCION_DESCONOCIDAS, 0, texto)


# --- Aplicar el orden (EC-1080) ---------------------------------------------
#
# Tres formas, según de dónde salgan las filas; todas derivan de ``talla_sort_key``:
#
# - ``orden_tallas()``: ``{talla_id: posición}`` del catálogo, una consulta guardada
#   5 min en caché (el catálogo es global y chico).
# - ``expresion_orden_talla(campo)`` / ``en_orden_de_talla(qs, ...)``: esa posición en
#   SQL, para ordenar y paginar en la BD (Stock digital, renglones de SM,
#   ``producto-variante/?ordering=talla__nombre``). Leen ``orden_tallas()``.
# - ``ordenar_tallas(filas)`` / ``ListaEnOrdenDeTalla``: ordena en Python filas ya
#   cargadas (tallas anidadas de pedidos, cotizaciones, OP, OB, OR y OCM), sin
#   consultas si traen la ``talla``: preferible en listados, que así no suman ni la
#   lectura del catálogo cuando la caché está fría.
#
# Sin talla (``talla_id`` nulo) va al final. Guardar o borrar una ``Talla`` limpia la
# caché (``olvidar_orden_tallas``); una creada por fuera del ORM (``bulk_create``, SQL)
# va después de las conocidas hasta que la caché expire.
#
# Límite conocido: no hay ``CACHES`` en settings, así que es la ``LocMemCache`` de cada
# proceso y ``olvidar_orden_tallas`` solo limpia la del proceso que guardó la talla. En
# las demás instancias (Vercel, workers) una talla nueva se ordena como desconocida
# hasta 5 min (el TTL). Dar de alta tallas es raro; no vale una consulta por petición
# para versionar la caché.
#
# Costo: con la caché fría, ``orden_tallas()`` hace UNA consulta al catálogo, una vez
# por proceso y por TTL, nunca por fila. Solo la pagan quienes ordenan en SQL (Stock
# digital, SM) o reciben filas sin la ``talla`` cargada (``recomprar`` de cotizaciones).

_CLAVE_CACHE = "catalogo:orden_tallas"


def orden_tallas():
    """``{talla_id: posición canónica}``. Una consulta, guardada 5 min en caché."""
    from django.core.cache import cache

    from catalogo.models import Talla

    orden = cache.get(_CLAVE_CACHE)
    if orden is None:
        tallas = sorted(Talla.objects.values_list("id", "nombre"), key=lambda t: talla_sort_key(t[1]))
        orden = {pk: i for i, (pk, _) in enumerate(tallas)}
        cache.set(_CLAVE_CACHE, orden, 300)
    return orden


def olvidar_orden_tallas(**kwargs):
    """Receptor de ``post_save``/``post_delete`` de ``Talla`` (``CatalogoConfig.ready``):
    una talla nueva o renombrada toma su lugar en la siguiente consulta, sin esperar
    los 5 min de la caché."""
    from django.core.cache import cache

    cache.delete(_CLAVE_CACHE)


def expresion_orden_talla(campo="talla_id"):
    """Posición canónica de la talla en ``campo`` como expresión SQL (``CASE``); nula si
    la fila no tiene talla. Ordénala con ``nulls_last=True``."""
    from django.db.models import Case, IntegerField, Value, When

    casos = [When(**{campo: pk}, then=Value(i)) for pk, i in orden_tallas().items()]
    if not casos:
        # Catálogo vacío: un ``CASE`` sin ramas sale como ``ORDER BY NULL``, que PostgreSQL
        # rechaza ("non-integer constant"). Todas empatan; sin talla, igual al final.
        casos = [When(**{f"{campo}__isnull": False}, then=Value(0))]
    return Case(*casos, default=None, output_field=IntegerField())


def en_orden_de_talla(qs, *antes, campo="talla_id", desempate=("pk",)):
    """``qs`` ordenado en la BD por ``antes`` (la línea, el producto…), la talla de
    ``campo`` de chica a grande (sin talla al final) y ``desempate``."""
    from django.db.models import F

    return qs.alias(_talla_orden=expresion_orden_talla(campo)).order_by(
        *antes, F("_talla_orden").asc(nulls_last=True), *desempate,
    )


def talla_de_la_fila(fila):
    """La ``talla`` de ``fila`` (FK ``talla``) si ya está en memoria
    (``select_related``/prefetch), su ``talla_id`` si leerla costaría una consulta, o
    ``None`` sin talla. Es el accesor por omisión de ``ordenar_tallas``."""
    if fila.talla_id is None:
        return None
    return fila.talla if type(fila)._meta.get_field("talla").is_cached(fila) else fila.talla_id


def ordenar_tallas(filas, talla=talla_de_la_fila, grupo=None):
    """``filas`` en orden canónico de talla, como lista nueva.

    - ``talla(fila)``: la ``Talla`` cargada, su id (``int``), su nombre (``str``) o
      ``None``. Con nombres o tallas cargadas no consulta; si alguna llega como id, se
      usa ``orden_tallas()`` (una consulta cada 5 min).
    - ``grupo(fila)``: clave (hashable) de la línea, el producto y color…; los grupos
      conservan el orden en que aparecen en ``filas`` y la talla ordena dentro de cada
      uno. Sin ella, todas las filas son un solo grupo.

    Dentro del grupo: tallas de chica a grande, sin talla al final; a igual talla, por
    ``pk`` (o, en filas sin ``pk`` como los ``dict``, en el orden en que llegaron)."""
    filas = list(filas)
    tallas = [talla(f) for f in filas]
    if any(isinstance(t, int) for t in tallas):
        orden = orden_tallas()
        fuera = len(orden)

        def rango(t):
            pk = t if isinstance(t, int) else t.pk
            return (orden.get(pk, fuera), pk)
    else:
        def rango(t):
            return talla_sort_key(t if isinstance(t, str) else t.nombre)

    primera = {}
    grupos = [primera.setdefault(grupo(f), i) if grupo else 0 for i, f in enumerate(filas)]

    def clave(i):
        t = tallas[i]
        pk = getattr(filas[i], "pk", None)
        return (
            grupos[i],
            t is None, () if t is None else rango(t),
            pk is None, pk or 0, i,
        )

    return [filas[i] for i in sorted(range(len(filas)), key=clave)]


class ListaEnOrdenDeTalla(serializers.ListSerializer):
    """``ListSerializer`` que entrega las filas anidadas en orden canónico de talla
    (``ordenar_tallas``). Campo anidado de solo lectura::

        tallas = ListaEnOrdenDeTalla(child=PedidoDetalleTallaSerializer(), read_only=True)

    ``talla`` y ``grupo`` van a ``ordenar_tallas``. Solo cambia la salida: la escritura
    es la de cualquier ``many=True``. No se pone en ``Meta.list_serializer_class``:
    reordenaría también la página de los listados que usan ese serializer directamente."""

    def __init__(self, *args, talla=talla_de_la_fila, grupo=None, **kwargs):
        self.talla, self.grupo = talla, grupo
        super().__init__(*args, **kwargs)

    def to_representation(self, data):
        filas = data.all() if isinstance(data, BaseManager) else data
        return super().to_representation(ordenar_tallas(filas, self.talla, self.grupo))

"""Accesores de ``ordenar_tallas``/``ListaEnOrdenDeTalla`` (``catalogo/tallas.py``) para
renglones con variante de catálogo (``producto_variante``) o de muestra
(``variante_produccion``): los de OP y de pre-orden (EC-1080, #1828).

Los usan el detalle de OP y de pre-orden (``produccion/api/serializers.py``) y el
onboarding de recepciones contra OP (``compras``). No consultan si la variante y su
``talla`` vienen en el ``select_related``/prefetch.
"""

from catalogo.tallas import talla_de_la_fila


def variante_renglon_op(d):
    """La variante del renglón de OP: la de catálogo o, en una muestra, la de producción.
    El serializer del renglón las lee de todos modos: acceder aquí no suma consultas."""
    if d.producto_variante_id:
        return d.producto_variante
    if d.variante_produccion_id:
        return d.variante_produccion
    return None


def talla_renglon_op(d):
    variante = variante_renglon_op(d)
    return talla_de_la_fila(variante) if variante is not None else None


def linea_renglon_op(d):
    variante = variante_renglon_op(d)
    return (
        d.pedido_detalle_id,
        # ``producto_base`` en la variante de producción (muestra).
        getattr(variante, "producto_id", None) or getattr(variante, "producto_base_id", None),
        getattr(variante, "color_id", None),
    )

"""Generacion de Producto.codigo para el onboarding de alta de SKU.

Correlativo dentro de la categoria: prefijo = categoria_producto.codigo,
seguido de un consecutivo con ceros a la izquierda hasta llenar los 5
caracteres de Producto.codigo. Debe llamarse dentro de una transaccion
atomica que tambien haga el INSERT del Producto, para que el
``select_for_update`` sirva de algo contra altas concurrentes en la
misma categoria.
"""

from rest_framework.exceptions import ValidationError

from catalogo.models import CategoriaProducto, Producto

CODIGO_PRODUCTO_MAX_LENGTH = 5


def siguiente_codigo_producto(categoria, lock=True):
    """``lock=True`` (default) para altas reales, dentro de una transaccion
    atomica que tambien haga el INSERT. ``lock=False`` para previsualizar en
    un GET de solo lectura -- el valor mostrado es orientativo, el real se
    recalcula con lock al momento de crear."""
    prefijo = (categoria.codigo or "").strip().upper()
    ancho = max(CODIGO_PRODUCTO_MAX_LENGTH - len(prefijo), 1)
    tope = 10 ** ancho

    qs = Producto.objects.filter(categoria_producto=categoria, codigo__startswith=prefijo)
    if lock:
        # Se bloquea la fila de la categoría, no los productos: FOR UPDATE sobre
        # los productos no frena un INSERT concurrente (ni existe si la categoría
        # está vacía), así que dos altas sacaban el mismo código (#766).
        list(CategoriaProducto.objects.select_for_update().filter(pk=categoria.pk).values_list("pk", flat=True))
    existentes = qs.values_list("codigo", flat=True)
    maximo = -1
    for codigo in existentes:
        sufijo = codigo[len(prefijo):]
        if sufijo.isdigit():
            maximo = max(maximo, int(sufijo))

    siguiente = maximo + 1
    if siguiente >= tope:
        raise ValidationError({
            "categoria_producto": f"Se agotaron los codigos disponibles para la categoria '{categoria.nombre}'.",
        })
    return f"{prefijo}{siguiente:0{ancho}d}"


# SKU del catálogo oficial de Proscai: ``cod_proscai`` + 3 caracteres de color +
# talla (``B00066ARE2XC``, ``B00066M/R2XC``). Así vienen los 53,411 SKU de la
# plantilla: los 3 caracteres siguen al código en todos y son uno solo por cada
# par producto-color. El color del SKU no siempre es ``Color.codigo``: un color
# que ya existía conserva su código (``204``) y el SKU trae el de Proscai (``ARE``).
LARGO_COLOR_SKU_PROSCAI = 3


def sku_base_proscai(cod_proscai, skus):
    """Prefijo ``cod_proscai`` + color de los SKU oficiales de un renglón, sin la talla.

    ``None`` si no hay código o SKU, si alguno no empieza con el código o le falta
    la talla, o si no todos dan el mismo prefijo.
    """
    cod = (cod_proscai or "").strip().upper()
    skus = [s.strip().upper() for s in skus if s and s.strip()]
    largo = len(cod) + LARGO_COLOR_SKU_PROSCAI
    if not cod or not skus or any(not s.startswith(cod) or len(s) <= largo for s in skus):
        return None
    prefijos = {s[:largo] for s in skus}
    return prefijos.pop() if len(prefijos) == 1 else None


def sku_base_renglon(producto, color, skus):
    """SKU de modelo/color (sin talla) de un renglón de pedido: la regla de
    ``sku_base`` en ``GET /pedidos/{id}/``, compartida con el onboarding de surtido.

    - Catálogo interno: ``producto.codigo`` + ``color.codigo`` sin espacios y en
      mayúsculas (``6003703``).
    - Catálogo oficial de Proscai (producto sin ``codigo``): ``sku_base_proscai``
      sobre los SKU de las variantes del renglón (``B00066ARE``).
    - ``None`` sin producto (muestra), sin color, si el producto tiene ``codigo``
      y el color no, o si los SKU oficiales no dan un prefijo único. Un producto
      sin ``codigo`` va por la regla de Proscai aunque su color sí lo tenga.

    ``skus``: SKU de las variantes de las tallas del renglón; solo se recorre en
    el caso Proscai, así que puede ser un generador que consulte bajo demanda.
    """
    codigo_producto = (getattr(producto, "codigo", None) or "").strip()
    codigo_color = (getattr(color, "codigo", None) or "").strip()
    if codigo_producto and codigo_color:
        return f"{codigo_producto}{codigo_color}".replace(" ", "").upper()
    if codigo_producto or color is None or producto is None:
        return None
    return sku_base_proscai(getattr(producto, "cod_proscai", None), list(skus))


def sku_base_variante(variante):
    """SKU de modelo/color (sin talla) de UNA variante: el del onboarding de surtido,
    que sigue a la variante que se surte y no al color del renglón del pedido.

    - Catálogo interno: ``variante.producto.codigo`` + ``variante.color.codigo`` sin
      espacios y en mayúsculas (``6003703``).
    - Catálogo oficial de Proscai (producto sin ``codigo``): ``sku_base_proscai``
      sobre el SKU de la propia variante (``B00066ARE2XC`` -> ``B00066ARE``).
    - ``None`` sin variante, sin producto o color, si el producto tiene ``codigo``
      y el color no, o si el SKU oficial no empieza con ``cod_proscai`` o no trae talla.

    Lee ``variante.producto`` y ``variante.color``: deben venir en el
    ``select_related`` del llamador para no consultar por renglón.
    """
    if variante is None or variante.producto_id is None or variante.color_id is None:
        return None
    producto, color = variante.producto, variante.color
    codigo_producto = (producto.codigo or "").strip()
    if codigo_producto:
        codigo_color = (color.codigo or "").strip()
        if not codigo_color:
            return None
        return f"{codigo_producto}{codigo_color}".replace(" ", "").upper()
    return sku_base_proscai(producto.cod_proscai, [variante.sku])

"""Validaciones de negocio de catalogo compartidas entre el onboarding y el CRUD completo."""

from catalogo.models import CategoriaProductoTalla, ProductoVariante


def talla_permitida_para_producto(producto, talla):
    """True si ``talla`` es valida para la categoria de ``producto``.

    Sin categoria en el producto no hay restriccion (True). Con categoria,
    la talla debe estar en ``CategoriaProductoTalla`` para esa categoria.
    """
    categoria = producto.categoria_producto
    if categoria is None:
        return True
    return CategoriaProductoTalla.objects.filter(categoria_producto=categoria, talla=talla).exists()


def mensaje_variante_existente(producto, color, talla, excluir_pk=None):
    """Mensaje del 400 si ya hay una variante de ``producto`` con ``color`` y ``talla``
    (``None`` = sin talla), activa o no; ``None`` si no hay. Una consulta.

    La inactiva también bloquea: su SKU sigue ocupando ``(empresa, sku)``, y lo que
    toca es reactivarla."""
    if producto is None or color is None:
        return None
    qs = ProductoVariante.objects.filter(producto=producto, color=color, talla=talla)
    if excluir_pk is not None:
        qs = qs.exclude(pk=excluir_pk)
    existente = qs.values_list("sku", "activo").first()
    if existente is None:
        return None
    sku, activo = existente
    if activo:
        return f"Ya existe una variante de este producto con ese color y talla (SKU '{sku}')."
    return (
        f"Ya existe una variante inactiva de este producto con ese color y talla (SKU '{sku}'); "
        "reactívala en lugar de crear otra."
    )


def mensaje_sku_repetido(sku):
    """Mensaje del 400 en ``sku``: el SKU es único por empresa (``uq_variante_empresa_sku``)."""
    return f"El SKU '{sku}' ya existe."

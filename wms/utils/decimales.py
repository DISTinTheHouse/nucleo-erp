from decimal import Decimal


def normalizar_decimal(value):
    """Convierte ``value`` a ``Decimal``, tratando ``None``/``""`` como cero.

    Único punto de conversión: antes ``ExistenciaService``, ``TransferenciaService``,
    ``ReservaInventarioService``, ``PickingService`` y ``PackingService`` redefinían
    el mismo cuerpo (``Decimal(str(value or "0"))``) cada uno bajo su propio nombre
    (``_normalize``/``_normalize_quantity``).
    """
    return Decimal(str(value or "0"))


def stock_espejo(cantidad):
    """``Existencia.stock`` que corresponde a ``cantidad``: ``max(int(cantidad), 0)``,
    la regla de los demás escritores (compras, producción, ventas, facturas). Las TR,
    los despachos y sus reintegros sólo escribían ``cantidad`` y el espejo se quedaba
    atrás (hotfix go-live)."""
    return max(int(normalizar_decimal(cantidad)), 0)


MENSAJE_PIEZAS_ENTERAS = "Solo se aceptan piezas enteras."


def es_pieza_entera(value):
    """``True`` si ``value`` no tiene parte fraccionaria (``2``, ``"2.0000"``).

    Surtido (picking) y embarque (packing) mueven prendas: las tallas del pedido son
    enteras (``PedidoDetalleTalla.cantidad``) y 0.5 o 1.5 piezas no existen (hotfix
    go-live). La TR manual lo exige en los renglones de producto terminado (#1858,
    #1860); sus renglones de materia prima, de otro tipo o sin tipo, y el resto del
    inventario, siguen aceptando fracciones (materia prima por metro o kilo)."""
    valor = normalizar_decimal(value)
    return valor == valor.to_integral_value()

"""Resumen de consumos de una OP por material: planeado, ajustes y actual (EC-880).

Una sola regla para el detalle de la OP (``consumos_resumen``) y para
``RecalculoConsumoTelaService.recalcular``:

- Los renglones (``ConsumoProduccionDetalle``) se ordenan por
  ``(consumo_produccion_id, consumo_detalle_id)``: el orden de alta.
- **Consumo inicial** = el primer encabezado de la OP que tiene renglones. Lo
  crea ``OrdenProduccionService.save_orden_produccion`` en la misma transacción
  que la OP, con un renglón por material; los recálculos sólo agregan
  encabezados posteriores con la diferencia (con signo). Los encabezados vacíos
  (``POST /produccion/consumo/``) no tienen renglones y no cuentan.
- **Planeado** = la cantidad del material en el consumo inicial; 0 si el
  material no está en él.
- **Actual** = la suma de todos los renglones del material.
- **Ajustes** = actual - planeado.

El material es el producto con su color (``ConsumoProduccionDetalle.producto_variante``,
el color que pidió el BOM): dos colores del mismo producto son dos materiales.
"""

from decimal import Decimal, ROUND_HALF_UP

from catalogo.models import ProductoVariante

QTY_PRECISION = Decimal("0.0001")
CERO = Decimal("0")


def _q(valor):
    return Decimal(str(valor or 0)).quantize(QTY_PRECISION, rounding=ROUND_HALF_UP)


def resumen_consumos(renglones):
    """Lista de ``{producto_id, producto_variante_id, renglon, planeado, ajustes,
    actual}`` (``Decimal`` a 4 decimales), en el orden en que aparece cada material.
    ``renglones``: TODOS los ``ConsumoProduccionDetalle`` de UNA OP (sin ellos no se
    sabe cuál es el consumo inicial), en cualquier orden: se reordenan aquí.
    ``renglon`` es el primero del material; aquí no se lee su ``producto`` (no hay
    consultas)."""
    filas = sorted(renglones, key=lambda d: (d.consumo_produccion_id, d.consumo_detalle_id))
    if not filas:
        return []
    inicial = filas[0].consumo_produccion_id
    por_producto = {}
    for fila in filas:
        llave = (fila.producto_id, fila.producto_variante_id)
        dato = por_producto.get(llave)
        if dato is None:
            dato = por_producto[llave] = {
                "producto_id": fila.producto_id,
                "producto_variante_id": fila.producto_variante_id,
                "renglon": fila,
                "planeado": CERO,
                "actual": CERO,
            }
        cantidad = _q(fila.cantidad)
        dato["actual"] += cantidad
        if fila.consumo_produccion_id == inicial:
            dato["planeado"] += cantidad
    resumen = []
    for dato in por_producto.values():
        dato["planeado"] = _q(dato["planeado"])
        dato["actual"] = _q(dato["actual"])
        dato["ajustes"] = _q(dato["actual"] - dato["planeado"])
        resumen.append(dato)
    return resumen


def material_consumido(detalle):
    """``producto_nombre``, ``producto_variante`` y ``producto_variante_sku`` de un
    ``ConsumoProduccionDetalle`` con ``producto`` y ``producto_variante__color`` ya
    cargados. Con color, el nombre es "Material - Color"."""
    nombre = getattr(detalle.producto, "nombre", None)
    variante = detalle.producto_variante if detalle.producto_variante_id else None
    if variante is not None:
        nombre = ProductoVariante.nombre_material_de(nombre, variante.color.nombre)
    return {
        "producto_nombre": nombre,
        "producto_variante": detalle.producto_variante_id,
        "producto_variante_sku": variante.sku if variante is not None else None,
    }


def unidad_del_material(producto, unidad_bom=None):
    """Unidad única de un material en el detalle de la OP (#1140): la del
    producto (``unidad_medida``) y, si no tiene, la del renglón del BOM."""
    return getattr(producto, "unidad_medida", None) or unidad_bom


def resumen_consumos_api(renglones, unidad_bom=None):
    """``consumos_resumen`` del detalle de la OP: cantidades como texto con 4
    decimales (mismo formato que ``consumos[].detalles[].cantidad``) y
    ``unidad`` = clave en mayúsculas de ``unidad_del_material`` (la misma que
    ``productos[].habilitacion[].unidad``), ``None`` si no hay ninguna.
    ``unidad_bom``: ``{producto_id: UnidadMedida}`` del BOM de la OP."""
    unidad_bom = unidad_bom or {}
    salida = []
    for dato in resumen_consumos(renglones):
        producto = dato["renglon"].producto
        unidad = unidad_del_material(producto, unidad_bom.get(dato["producto_id"]))
        salida.append({
            "producto": dato["producto_id"],
            **material_consumido(dato["renglon"]),
            "unidad": unidad.clave.upper() if unidad is not None and unidad.clave else None,
            "planeado": str(dato["planeado"]),
            "ajustes": str(dato["ajustes"]),
            "actual": str(dato["actual"]),
        })
    return salida

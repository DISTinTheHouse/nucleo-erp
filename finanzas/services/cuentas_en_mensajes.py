"""Cómo nombran a una CxP o CxC los errores de pagos y cobros (#1623, #1625).

En pantalla el usuario ve el folio de la factura, no el id interno de la cuenta: «la
CxP de la factura F-123». El id queda solo de respaldo («la CxP 12»): cuando la factura
no tiene folio, cuando la cuenta ya no existe o cuando la factura es de otra empresa,
porque entonces su folio no se muestra (#1518).
"""

from collections import Counter


def nombre_de_cuenta(etiqueta, cuenta_id, factura, empresa_id):
    """``"CxP de la factura F-123"``, o ``"CxP 12"`` si no hay folio que mostrar."""
    folio = ""
    if factura is not None and factura.empresa_id == empresa_id:
        folio = (factura.folio or "").strip()
    return f"{etiqueta} de la factura {folio}" if folio else f"{etiqueta} {cuenta_id}"


def ids_repetidos(ids):
    """Los ids que aparecen más de una vez, ordenados; ``None`` no cuenta."""
    return sorted(i for i, veces in Counter(i for i in ids if i is not None).items() if veces > 1)


def mensaje_cuentas_repetidas(nombres, documento):
    """El 400 de una CxP/CxC en dos líneas del mismo pago o cobro.

    Es el mismo texto al validar el cuerpo (#1556) y al aplicar un Borrador ya guardado
    (#586, #1546), y dice cuáles se repiten (#1625): «La CxP de la factura F-1 aparece
    más de una vez en el pago.»
    """
    con_articulo = [f"la {nombre}" for nombre in nombres]
    if len(con_articulo) == 1:
        lista, verbo = con_articulo[0], "aparece"
    else:
        lista, verbo = f"{', '.join(con_articulo[:-1])} y {con_articulo[-1]}", "aparecen"
    return f"{lista[0].upper()}{lista[1:]} {verbo} más de una vez en el {documento}."

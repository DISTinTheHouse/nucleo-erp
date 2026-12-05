"""Llena ``Color.cod_proscai`` y ``Talla.cod_proscai`` con los SKU del catálogo oficial (EC-1057).

Un SKU oficial es ``cod_proscai`` del producto + 3 caracteres de color + talla, sin
separador (``A00007MARM``, ``B00066M/R2XC``). Se leen las variantes de los productos
oficiales (``codigo`` vacío y ``cod_proscai`` con valor) y se toma el segmento de cada
color y de cada talla.

Determinista e idempotente: sólo escribe claves vacías (nula o "") y falla si una clave ya guardada
no coincide. Sin variantes oficiales (base de pruebas) no hace nada.

Falla, sin elegir, si un color o una talla sale con dos segmentos, si un segmento sale
para dos colores o dos tallas, o si un SKU no tiene la forma esperada.

Excepción documentada: ``SKUS_EXCLUIDOS``. Las variantes ``Z00172ESP03X`` (talla 3XG) y
``Z00172ESP05X`` (talla 5XG) del producto Z00172 traen ``03X``/``05X``, cuando el resto del
catálogo oficial usa ``3XG`` (3,969 variantes) y ``5XG`` (3,419), incluidas las demás tallas
del mismo producto. Es un error de captura de Proscai, no otra convención: se ignoran al
calcular las claves. Ningún otro conflicto se tolera.
"""

from django.db import migrations
from django.db.models import Q

LARGO_COLOR = 3

SKUS_EXCLUIDOS = frozenset({"Z00172ESP03X", "Z00172ESP05X"})


class ConflictoClavesProscai(Exception):
    pass


def calcular_claves(filas):
    """``filas``: dicts con ``sku``, ``cod_proscai`` (del producto), ``color_id`` y
    ``talla_id``. Regresa ``(colores, tallas)``: ``{id: clave}``. Levanta
    ``ConflictoClavesProscai`` con todos los problemas juntos."""
    por_color, por_talla, errores = {}, {}, []
    for f in filas:
        sku = (f["sku"] or "").strip().upper()
        if sku in SKUS_EXCLUIDOS:
            continue
        cod = (f["cod_proscai"] or "").strip().upper()
        if not cod:
            # Sólo espacios: no es producto oficial (el onboarding tampoco lo acepta).
            continue
        if not sku.startswith(cod) or len(sku) < len(cod) + LARGO_COLOR:
            errores.append(f"SKU {sku!r} no empieza con {cod!r} seguido de {LARGO_COLOR} caracteres de color")
            continue
        color = sku[len(cod):len(cod) + LARGO_COLOR]
        talla = sku[len(cod) + LARGO_COLOR:]
        por_color.setdefault(f["color_id"], set()).add(color)
        if f["talla_id"] is None:
            if talla:
                errores.append(f"SKU {sku!r} sin talla trae el segmento de talla {talla!r}")
        elif not talla:
            errores.append(f"SKU {sku!r} con talla no trae segmento de talla")
        else:
            por_talla.setdefault(f["talla_id"], set()).add(talla)

    def unicas(por_id, que, plural):
        claves = {}
        for pk, segmentos in sorted(por_id.items()):
            if len(segmentos) > 1:
                errores.append(f"{que} {pk} con varios segmentos: {sorted(segmentos)}")
            else:
                claves[pk] = next(iter(segmentos))
        dueños = {}
        for pk, clave in claves.items():
            dueños.setdefault(clave, []).append(pk)
        for clave, pks in sorted(dueños.items()):
            if len(pks) > 1:
                errores.append(f"segmento {clave!r} compartido por {plural} {pks}")
        return claves

    colores = unicas(por_color, "Color", "colores")
    tallas = unicas(por_talla, "Talla", "tallas")
    if errores:
        raise ConflictoClavesProscai("; ".join(errores))
    return colores, tallas


def _guardar(Modelo, claves, que):
    actuales = dict(Modelo.objects.filter(pk__in=claves).values_list("pk", "cod_proscai"))
    distintas = [
        f"{que} {pk}: guardada {actual!r}, calculada {claves[pk]!r}"
        for pk, actual in sorted(actuales.items()) if actual and actual != claves[pk]
    ]
    if distintas:
        raise ConflictoClavesProscai("; ".join(distintas))
    # Clave por clave: son pocas filas (cientos) y cada UPDATE sólo toca las vacías
    # (nula o "", que también es "sin clave").
    for pk, clave in claves.items():
        if not actuales.get(pk):
            Modelo.objects.filter(Q(cod_proscai__isnull=True) | Q(cod_proscai=""), pk=pk).update(cod_proscai=clave)


def llenar_claves(apps, schema_editor):
    Variante = apps.get_model("catalogo", "ProductoVariante")
    # Producto oficial: ``codigo`` vacío (nulo o "") y ``cod_proscai`` con valor.
    filas = (
        Variante.objects.filter(Q(producto__codigo__isnull=True) | Q(producto__codigo=""))
        .exclude(producto__cod_proscai="")
        .values_list("sku", "producto__cod_proscai", "color_id", "talla_id")
    )
    colores, tallas = calcular_claves(
        {"sku": sku, "cod_proscai": cod, "color_id": color_id, "talla_id": talla_id}
        for sku, cod, color_id, talla_id in filas.iterator(chunk_size=5000)
    )
    _guardar(apps.get_model("catalogo", "Color"), colores, "Color")
    _guardar(apps.get_model("catalogo", "Talla"), tallas, "Talla")


class Migration(migrations.Migration):

    dependencies = [
        ('catalogo', '0039_color_talla_cod_proscai'),
    ]

    operations = [
        migrations.RunPython(llenar_claves, migrations.RunPython.noop),
    ]

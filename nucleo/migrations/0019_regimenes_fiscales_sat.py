"""Catálogo SAT de regímenes fiscales (#1895, #1897).

Fuente: ``c_RegimenFiscal`` del catálogo de CFDI 4.0 del SAT (Anexo 20).

- #1895: agrega los regímenes vigentes que faltaban: 616, 620, 621, 622, 623 y 624.
- #1897: fija ``aplica_fisica``/``aplica_moral`` donde no coincidían con el SAT: 606 (física),
  610 y 626 (física y moral) y, fuera del catálogo 4.0, 609 Consolidación (moral, catálogo
  3.3) y 613 Régimen Intermedio de las Personas Físicas con Actividades Empresariales (física).

Idempotente: crea solo los códigos que no existen, sin tocar la descripción de los que ya
están, y fija las banderas por código. La reversa no borra nada: un régimen borrado se
llevaría en cascada a sus clientes (``Cliente.sat_regimen_fiscal`` es CASCADE). Los datos
quedan congelados aquí; ``populate_sat_catalogs`` usa los mismos valores y una prueba
compara ambos (``nucleo.tests``).
"""

from django.db import migrations

# (código, descripción, aplica_fisica, aplica_moral). Descripción oficial del SAT, en
# mayúsculas como el resto del catálogo.
REGIMENES_NUEVOS = (
    ("616", "SIN OBLIGACIONES FISCALES", True, False),
    ("620", "SOCIEDADES COOPERATIVAS DE PRODUCCIÓN QUE OPTAN POR DIFERIR SUS INGRESOS", False, True),
    ("621", "INCORPORACIÓN FISCAL", True, False),
    ("622", "ACTIVIDADES AGRÍCOLAS, GANADERAS, SILVÍCOLAS Y PESQUERAS", False, True),
    ("623", "OPCIONAL PARA GRUPOS DE SOCIEDADES", False, True),
    ("624", "COORDINADOS", False, True),
)

# código -> (aplica_fisica, aplica_moral) de los que ya existían con banderas equivocadas.
BANDERAS_CORREGIDAS = {
    "606": (True, False),
    "609": (False, True),
    "610": (True, True),
    "613": (True, False),
    "626": (True, True),
}


def completar_catalogo(apps, schema_editor):
    SatRegimenFiscal = apps.get_model("nucleo", "SatRegimenFiscal")
    banderas = dict(BANDERAS_CORREGIDAS)
    for codigo, descripcion, fisica, moral in REGIMENES_NUEVOS:
        SatRegimenFiscal.objects.get_or_create(
            codigo=codigo,
            defaults={"descripcion": descripcion, "aplica_fisica": fisica, "aplica_moral": moral, "activo": True},
        )
        # Si ya existía (alta manual), también quedan sus banderas.
        banderas[codigo] = (fisica, moral)
    for codigo, (fisica, moral) in banderas.items():
        SatRegimenFiscal.objects.filter(codigo=codigo).update(aplica_fisica=fisica, aplica_moral=moral)


class Migration(migrations.Migration):

    dependencies = [
        ("nucleo", "0018_sat_prodserv_busqueda_trgm"),
    ]

    operations = [
        migrations.RunPython(completar_catalogo, migrations.RunPython.noop),
    ]

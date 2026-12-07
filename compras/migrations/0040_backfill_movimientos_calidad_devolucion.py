"""EC-1040: llena ``CalidadInspeccion.movimiento_inventario`` y
``DevolucionProveedor.movimiento_cancelacion`` de los registros existentes.

Devoluciones canceladas: el ``movimiento_inventario_id`` de su evento de auditoría
``compras/CANCELAR``. Las aplicadas quedan en null.

Inspecciones: la ENTRADA de calidad de su recepción, acotada por la SALIDA de la
reversa de cada inspección anulada cuando hay varias en la recepción (regla
completa en ``compras/services/backfill_movimientos_calidad.py``). Las anuladas
reciben su ENTRADA original (``revertir/`` las rechaza antes).

Cualquier caso que no cuadre hace fallar la migración con los ids: nunca se deja
null en silencio.
"""
from django.db import migrations

# La regla vive en un servicio porque también la usa ``rellenar_movimientos_calidad``
# (recuperación de inspecciones creadas por código viejo); recibe ``apps``.
from compras.services.backfill_movimientos_calidad import BackfillError, calcular, rellenar_nulos  # noqa: F401


def aplicar(apps, schema_editor):
    rellenar_nulos(apps)


def revertir(apps, schema_editor):
    apps.get_model("compras", "CalidadInspeccion").objects.update(movimiento_inventario=None)
    apps.get_model("compras", "DevolucionProveedor").objects.update(movimiento_cancelacion=None)


class Migration(migrations.Migration):

    dependencies = [
        ("compras", "0039_calidad_y_devolucion_movimientos"),
        ("auditoria", "0007_bitacora_etiquetas_uniformes"),
    ]

    operations = [migrations.RunPython(aplicar, revertir)]

from django.db import migrations, models


def dejar_una_predeterminada(apps, schema_editor):
    """Antes de la restricción: de las predeterminadas activas de un cliente se queda la que
    el listado ya muestra primero (la de menor ``id``)."""
    DireccionCliente = apps.get_model("terceros", "DireccionCliente")
    vistos = set()
    for pk, cliente_id in (
        DireccionCliente.objects.filter(is_default=True, activo=True).order_by("id").values_list("pk", "cliente_id")
    ):
        if cliente_id in vistos:
            DireccionCliente.objects.filter(pk=pk).update(is_default=False)
        vistos.add(cliente_id)


class Migration(migrations.Migration):

    dependencies = [
        ("terceros", "0026_proveedor_datos_opcionales"),
    ]

    operations = [
        migrations.RunPython(dejar_una_predeterminada, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="direccioncliente",
            constraint=models.UniqueConstraint(
                condition=models.Q(("activo", True), ("is_default", True)),
                fields=("cliente",),
                name="uq_direccion_default_por_cliente",
            ),
        ),
    ]

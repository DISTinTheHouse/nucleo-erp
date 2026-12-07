from django.apps import apps
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from compras.services.backfill_movimientos_calidad import BackfillError, calcular, rellenar_nulos


class Command(BaseCommand):
    help = (
        "EC-1040: llena CalidadInspeccion.movimiento_inventario y DevolucionProveedor.movimiento_cancelacion "
        "que estén en null, con la misma regla que la migración 0040 (para inspecciones creadas por código "
        "viejo entre el migrate y el deploy, o tras un rollback). Idempotente: no toca las ya llenas y falla "
        "con los ids si alguna no coincide o no se puede resolver. --dry-run solo lista el mapeo."
    )

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Solo lista el mapeo; no escribe nada.")

    def handle(self, *args, dry_run=False, **kwargs):
        try:
            with transaction.atomic():
                inspecciones, devoluciones = mapas = calcular(apps)
                if dry_run:
                    self.stdout.write(f"Inspecciones: {sorted(inspecciones.items())}")
                    self.stdout.write(f"Devoluciones: {sorted(devoluciones.items())}")
                    return
                nuevas_i, nuevas_d = rellenar_nulos(apps, mapas)
        except BackfillError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(self.style.SUCCESS(
            f"Inspecciones rellenadas: {sorted(nuevas_i.items()) or 'ninguna'}; "
            f"devoluciones rellenadas: {sorted(nuevas_d.items()) or 'ninguna'}."
        ))

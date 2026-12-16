from django.core.management.base import BaseCommand
from django.utils import timezone

from wms.models import RastreoGuia
from wms.services.rastreo import service


class Command(BaseCommand):
    help = (
        "Borra eventos, descripción y ubicación de los rastreos de paquetería entregados hace "
        "más de 30 días (términos de DHL, EC-1120); el estatus se queda. Idempotente. El "
        "endpoint de rastreo ya purga al leer; esto cubre los despachos que nadie vuelve a abrir."
    )

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Solo informa cuántos purgaría.")

    def handle(self, *args, **options):
        ahora = timezone.now()
        if options["dry_run"]:
            total = service.purgables(RastreoGuia.objects.all(), ahora).count()
            self.stdout.write(self.style.SUCCESS(f"[dry-run] Rastreos por purgar: {total}"))
            return
        total = service.purgar(RastreoGuia.objects.all(), ahora)
        self.stdout.write(self.style.SUCCESS(f"Rastreos purgados: {total}"))

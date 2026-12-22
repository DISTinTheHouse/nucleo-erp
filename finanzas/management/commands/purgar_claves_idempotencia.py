"""Borra las claves de ``Idempotency-Key`` vencidas (#1823).

Una clave solo sirve mientras el cliente puede reintentar el mismo envío (segundos o minutos
después de un timeout). Pasada la retención ya no evita ningún duplicado: se borra la fila de
``finanzas_claves_idempotencia``. El documento que creó (cobro, factura, surtido...) no se toca.
Un reintento con una clave ya borrada se trata como un alta nueva, por eso la retención es muy
superior a cualquier reintento realista.

    python manage.py purgar_claves_idempotencia --dry-run
    python manage.py purgar_claves_idempotencia --dias 30

Pensado para correr programado (una vez al día). Borra por lotes para no tomar candados largos.
"""

from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count
from django.utils import timezone

from finanzas.models import ClaveIdempotencia

RETENCION_DIAS = 30
LOTE = 5000


class Command(BaseCommand):
    help = (
        "Borra las claves de idempotencia con más de --dias días (30 por omisión). "
        "--dry-run solo cuenta lo que borraría."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dias", type=int, default=RETENCION_DIAS,
            help=f"Retención en días (mínimo 1; por omisión {RETENCION_DIAS}).",
        )
        parser.add_argument("--dry-run", action="store_true", help="Solo cuenta lo que borraría; no escribe nada.")

    def handle(self, *args, dias=RETENCION_DIAS, dry_run=False, **kwargs):
        if dias < 1:
            raise CommandError("--dias debe ser al menos 1: una clave de hoy puede estar en pleno reintento.")
        limite = timezone.now() - timedelta(days=dias)
        vencidas = ClaveIdempotencia.objects.filter(created_at__lt=limite)
        por_endpoint = list(vencidas.values("endpoint").annotate(n=Count("id")).order_by("endpoint"))
        total = sum(fila["n"] for fila in por_endpoint)
        for fila in por_endpoint:
            self.stdout.write(f"  {fila['endpoint']}: {fila['n']}")
        corte = timezone.localtime(limite).strftime("%Y-%m-%d %H:%M")
        if dry_run:
            self.stdout.write(self.style.SUCCESS(
                f"[dry-run] Se borrarían {total} claves creadas antes de {corte}."
            ))
            return
        borradas = 0
        while True:
            ids = list(vencidas.order_by("id").values_list("id", flat=True)[:LOTE])
            if not ids:
                break
            borradas += ClaveIdempotencia.objects.filter(id__in=ids).delete()[0]
        self.stdout.write(self.style.SUCCESS(f"Se borraron {borradas} claves creadas antes de {corte}."))

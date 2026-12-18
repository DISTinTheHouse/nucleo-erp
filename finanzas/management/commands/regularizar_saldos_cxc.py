"""Regulariza el saldo y el estatus de las CxC que no corresponden a sus documentos vigentes.

Auditoría 14 dic 2026. La regla es la de ``finanzas.services.integridad_cxc``:
saldo = max(0, total - cobros aplicados - notas de crédito emitidas). Solo toca ``saldo`` y
``estatus`` de CxC vigentes (las canceladas conservan su saldo, #574/#603); no toca facturas,
cobros, notas, pólizas ni CFDI, y deja un ``AuditoriaEvento`` por CxC con el antes y el después.

Por omisión NO escribe: lista lo que cambiaría. Aplicar exige nombrar cada CxC revisada en esa
lista y un motivo (la autorización de contabilidad):

    python manage.py regularizar_saldos_cxc --empresa 3
    python manage.py regularizar_saldos_cxc --empresa 3 --aplicar --cxc 120 --cxc 121 \\
        --motivo "Autorizado por contabilidad, ticket 123"

Cada CxC se vuelve a calcular con su fila bloqueada: si otra operación ya la dejó bien, se omite.
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from auditoria.models import AuditoriaEvento
from finanzas.models import CuentaPorCobrar
from finanzas.services.integridad_cxc import con_saldo_esperado, inconsistentes
from nucleo.models import Empresa

ACCION = "REGULARIZAR_SALDO_CXC"


class Command(BaseCommand):
    help = (
        "Lista (por omisión) o corrige (--aplicar) el saldo y estatus de las CxC que no corresponden a "
        "total - cobros aplicados - notas de crédito emitidas."
    )

    def add_arguments(self, parser):
        parser.add_argument("--empresa", type=int, required=True, help="id de la empresa.")
        parser.add_argument("--aplicar", action="store_true", help="Escribe los cambios de las CxC de --cxc.")
        parser.add_argument("--cxc", type=int, action="append", default=[], help="id de CxC a corregir (repetible).")
        parser.add_argument("--motivo", default="", help="Motivo o autorización; obligatorio con --aplicar.")

    def handle(self, *args, empresa, aplicar=False, cxc=(), motivo="", **kwargs):
        if not Empresa.objects.filter(pk=empresa).exists():
            raise CommandError(f"No existe la empresa {empresa}.")
        motivo = (motivo or "").strip()
        if aplicar and not cxc:
            raise CommandError("--aplicar exige --cxc con cada CxC revisada en la lista (sin --aplicar).")
        if aplicar and not motivo:
            raise CommandError("--aplicar exige --motivo (quién lo autorizó y por qué).")
        base = CuentaPorCobrar.objects.filter(factura__empresa_id=empresa)
        if not aplicar:
            self._listar(inconsistentes(base).select_related("factura").order_by("pk"))
            return
        ajenas = set(cxc) - set(base.filter(pk__in=cxc).values_list("pk", flat=True))
        if ajenas:
            raise CommandError(f"Las CxC {sorted(ajenas)} no existen o no son de la empresa {empresa}.")
        corregidas = 0
        with transaction.atomic():
            # Bloqueo en orden de id: el mismo orden que las demás escrituras de varias CxC.
            list(CuentaPorCobrar.objects.select_for_update().filter(pk__in=cxc).order_by("pk").values_list("pk"))
            for fila in con_saldo_esperado(base.filter(pk__in=cxc)).order_by("pk"):
                if fila.saldo == fila.esperado and fila.estatus == fila.estatus_esperado:
                    self.stdout.write(f"CxC #{fila.pk}: ya está bien; se omite.")
                    continue
                antes = {"saldo": str(fila.saldo), "estatus": fila.estatus}
                CuentaPorCobrar.objects.filter(pk=fila.pk).update(saldo=fila.esperado, estatus=fila.estatus_esperado)
                AuditoriaEvento.objects.create(
                    empresa_id=empresa, usuario=None, modulo="finanzas", accion=ACCION,
                    tabla=CuentaPorCobrar._meta.db_table, id_registro=str(fila.pk), antes_json=antes,
                    despues_json={
                        "saldo": str(fila.esperado), "estatus": fila.estatus_esperado, "motivo": motivo,
                        "total": str(fila.total), "cobros_aplicados": str(fila.aplicado),
                        "notas_emitidas": str(fila.notas), "comando": "regularizar_saldos_cxc",
                    },
                    user_agent="manage.py regularizar_saldos_cxc",
                )
                corregidas += 1
                self.stdout.write(
                    f"CxC #{fila.pk}: saldo {antes['saldo']} {antes['estatus']} -> {fila.esperado} {fila.estatus_esperado}"
                )
            omitidas = set(cxc) - set(con_saldo_esperado(base.filter(pk__in=cxc)).values_list("pk", flat=True))
            for pk in sorted(omitidas):
                self.stdout.write(f"CxC #{pk}: está cancelada; conserva su saldo y no se toca.")
        self.stdout.write(self.style.SUCCESS(f"Se corrigieron {corregidas} CxC."))

    def _listar(self, qs):
        filas = list(qs)
        for c in filas:
            self.stdout.write(
                f"CxC #{c.pk} (factura {c.factura.folio or c.factura_id}): saldo {c.saldo} {c.estatus} -> "
                f"{c.esperado} {c.estatus_esperado} (total {c.total}, cobros {c.aplicado}, notas {c.notas})"
                + (" · se aplicó de más: revisar los cobros antes de corregir" if c.pendiente < 0 else "")
            )
        self.stdout.write(self.style.SUCCESS(
            f"[dry-run] {len(filas)} CxC por regularizar. Nada se escribió; para corregir, "
            "--aplicar --cxc <id> ... --motivo \"...\"."
        ))

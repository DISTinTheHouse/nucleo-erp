from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from finanzas.exceptions import ErrorDeNegocio
from finanzas.models import CentroCosto, Poliza, PolizaDetalle
from finanzas.services.plan_contable_service import PlanContableService
from finanzas.utils.folios import generate_poliza_folio

CENTAVO = Decimal("0.01")

# FKs de documento que la contrapóliza copia tal cual a cada renglón.
_FK_DOCUMENTO = ("factura_id", "factura_proveedor_id", "pago_id", "cobro_id", "movimiento_bancario_id")


class PolizaService:
    @staticmethod
    def calcular_sumas(poliza: Poliza, detalles=None):
        """``(cargos, abonos)``. Con ``detalles`` en memoria no consulta la base."""
        if detalles is None:
            detalles = list(PolizaDetalle.objects.filter(poliza=poliza))
        cargos = sum((Decimal(str(d.cargo or 0)) for d in detalles), Decimal("0.00"))
        abonos = sum((Decimal(str(d.abono or 0)) for d in detalles), Decimal("0.00"))
        return cargos.quantize(CENTAVO), abonos.quantize(CENTAVO)

    @staticmethod
    def validar_suma_cero(poliza: Poliza, detalles=None, *, tolerancia=Decimal("0.00")):
        """Cargos igual a abonos, al centavo (auditoría 14 dic 2026: con la tolerancia de un
        centavo, POL-000008 se contabilizó con 99.99 contra 100.00). ``tolerancia`` solo la usa
        el motor, por los documentos fuera de este alcance que aún aceptan un centavo de
        diferencia entre sus importes (ver ``PolizaMotorService._crear``)."""
        cargos, abonos = PolizaService.calcular_sumas(poliza, detalles)
        if abs(cargos - abonos) > tolerancia:
            raise ErrorDeNegocio(
                {
                    "poliza_detalles": (
                        f"La suma de cargos ({cargos}) debe ser igual a la "
                        f"suma de abonos ({abonos})."
                    )
                }
            )
        return cargos, abonos

    @staticmethod
    def bloquear(poliza: Poliza) -> Poliza:
        """La póliza releída con su fila bloqueada hasta el fin de la transacción (#1560).

        Contabilizar, cancelar, editar y borrar deciden con el estatus de esta lectura,
        no con el de la petición: la segunda de dos operaciones simultáneas espera a la
        primera y ve su resultado. Usar dentro de ``transaction.atomic``.
        """
        return Poliza.objects.select_for_update().get(pk=poliza.pk)

    @staticmethod
    def validar_contabilizable(poliza: Poliza):
        """Reglas para contabilizar una póliza capturada a mano (#1564).

        Tiene al menos una línea; cada línea, una cuenta que pasa ``validar_cuenta``
        (existe, de la empresa, activa, acepta movimientos), igual que en el motor; los
        centros de costo de la póliza y de sus líneas están activos; y cuadra. Se revisa
        al contabilizar porque la cuenta o el centro pudieron darse de baja después del
        alta. Dos consultas, sin importar el número de líneas. Regresa ``(cargos, abonos)``.
        """
        detalles = list(
            PolizaDetalle.objects.filter(poliza=poliza)
            .select_related("cuenta_contable", "centro_costo")
            .order_by("orden", "id")
        )
        if not detalles:
            raise ErrorDeNegocio({"poliza_detalles": "La póliza no tiene líneas: agregue al menos un cargo y un abono."})

        errores = []
        for numero, detalle in enumerate(detalles, start=1):
            try:
                PlanContableService.validar_cuenta(detalle.cuenta_contable, poliza.empresa_id)
            except ErrorDeNegocio as exc:
                errores.append(f"Línea {numero}: {exc.message_dict['cuenta_contable'][0]}")
            centro = detalle.centro_costo
            if centro is not None and not centro.activo:
                errores.append(f"Línea {numero}: el centro de costo {centro.codigo} está dado de baja.")
        if errores:
            raise ErrorDeNegocio({"poliza_detalles": errores})

        if poliza.centro_costo_id and not CentroCosto.objects.filter(pk=poliza.centro_costo_id, activo=True).exists():
            raise ErrorDeNegocio({"centro_costo": "El centro de costo de la póliza está dado de baja."})
        return PolizaService.validar_suma_cero(poliza, detalles)

    @staticmethod
    @transaction.atomic
    def contabilizar(poliza: Poliza) -> Poliza:
        """Regresa la póliza releída y bloqueada, con su estatus final."""
        actual = PolizaService.bloquear(poliza)
        if actual.estatus == Poliza.PolizaStatus.CONTABILIZADA:
            return actual
        if actual.estatus == Poliza.PolizaStatus.CANCELADA:
            raise ErrorDeNegocio(
                {"estatus": "No se puede contabilizar una póliza cancelada."}
            )
        PolizaService.validar_contabilizable(actual)
        actual.estatus = Poliza.PolizaStatus.CONTABILIZADA
        actual.save(update_fields=["estatus", "updated_at"])
        return actual

    @staticmethod
    @transaction.atomic
    def contrapoliza(poliza: Poliza, usuario=None):
        """Póliza con cargos y abonos invertidos, fechada hoy. La original queda Cancelada.

        Si ya tiene contrapóliza, regresa esa: cancelar dos veces no duplica nada.
        """
        original = PolizaService.bloquear(poliza)
        existente = Poliza.objects.filter(poliza_reversa_de=original, empresa_id=original.empresa_id).first()
        if existente:
            return existente
        if original.estatus != Poliza.PolizaStatus.CONTABILIZADA:
            raise ErrorDeNegocio(
                {"estatus": "Solo una póliza contabilizada tiene contrapóliza."}
            )

        folio, consecutivo = generate_poliza_folio(original.empresa_id, original.sucursal_id)
        reversa = Poliza.objects.create(
            empresa_id=original.empresa_id,
            sucursal_id=original.sucursal_id,
            centro_costo_id=original.centro_costo_id,
            folio=folio,
            folio_consecutivo=consecutivo,
            tipo=original.tipo,
            fecha=timezone.localdate(),
            concepto=f"Cancelación de {original.folio or original.pk}: {original.concepto or ''}"[:200],
            estatus=Poliza.PolizaStatus.CONTABILIZADA,
            usuario_creacion=usuario or original.usuario_creacion,
            poliza_reversa_de=original,
            origen_tipo=original.origen_tipo,
            origen_id=original.origen_id,
        )
        PolizaDetalle.objects.bulk_create(
            PolizaDetalle(
                poliza=reversa,
                cuenta_contable_id=d.cuenta_contable_id,
                centro_costo_id=d.centro_costo_id,
                cargo=d.abono,
                abono=d.cargo,
                referencia=d.referencia,
                observaciones=d.observaciones,
                orden=d.orden,
                **{campo: getattr(d, campo) for campo in _FK_DOCUMENTO},
            )
            for d in original.poliza_detalles.all()
        )
        original.estatus = Poliza.PolizaStatus.CANCELADA
        original.save(update_fields=["estatus", "updated_at"])
        return reversa

    @staticmethod
    @transaction.atomic
    def cancelar(poliza: Poliza, usuario=None):
        """Borrador: solo cambia el estatus. Contabilizada: genera su contrapóliza.

        Decide con el estatus de la fila bloqueada (#1560): si otra petición la acaba
        de contabilizar, genera la contrapóliza en lugar de dejarla Cancelada sin ella.
        Regresa la contrapóliza, o ``None`` si no hubo.
        """
        actual = PolizaService.bloquear(poliza)
        if actual.estatus == Poliza.PolizaStatus.CANCELADA:
            return Poliza.objects.filter(poliza_reversa_de=actual).first()
        if actual.estatus == Poliza.PolizaStatus.BORRADOR:
            actual.estatus = Poliza.PolizaStatus.CANCELADA
            actual.save(update_fields=["estatus", "updated_at"])
            return None
        return PolizaService.contrapoliza(actual, usuario)

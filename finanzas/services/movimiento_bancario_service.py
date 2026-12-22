from decimal import Decimal

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from finanzas.exceptions import ErrorDeNegocio
from finanzas.models import CuentaBancaria, MovimientoBancario
from finanzas.services.conciliacion_service import ConciliacionService
from finanzas.services.movimiento_bancario_poliza_service import MovimientoBancarioPolizaService


class MovimientoBancarioService:
    @staticmethod
    def _validar_empresa(cuenta: CuentaBancaria, empresa_id=None):
        if empresa_id and cuenta.empresa_id and cuenta.empresa_id != empresa_id:
            raise ErrorDeNegocio(
                {"cuenta_bancaria": "Cuenta bancaria no pertenece a la empresa."}
            )

    @staticmethod
    @transaction.atomic
    def registrar_movimiento(movimiento: MovimientoBancario, empresa_id=None, usuario=None):
        if movimiento.cobro_id or movimiento.pago_id:
            return
        cuenta = CuentaBancaria.objects.select_for_update().get(
            pk=movimiento.cuenta_bancaria_id
        )
        MovimientoBancarioService._validar_empresa(cuenta, empresa_id)

        importe = Decimal(str(movimiento.importe or 0))
        if importe <= 0:
            raise ErrorDeNegocio({"importe": "El importe debe ser mayor a 0."})

        if movimiento.tipo_movimiento == MovimientoBancario.TipoMovimiento.CARGO:
            nuevo_saldo = (Decimal(str(cuenta.saldo_actual or 0)) - importe).quantize(
                Decimal("0.01")
            )
        else:
            nuevo_saldo = (Decimal(str(cuenta.saldo_actual or 0)) + importe).quantize(
                Decimal("0.01")
            )
        movimiento.saldo = nuevo_saldo
        # Fase 1 CxC (1.2, M-06): el saldo después del movimiento se calculaba y no se
        # guardaba; la fila quedaba con el que mandara el cliente (o 0).
        if movimiento.pk:
            movimiento.save(update_fields=["saldo", "updated_at"])
        cuenta.saldo_actual = nuevo_saldo
        cuenta.save()
        MovimientoBancarioPolizaService.generar(movimiento, usuario)

    @staticmethod
    @transaction.atomic
    def revertir_movimiento(movimiento: MovimientoBancario, usuario=None):
        if movimiento.estatus == MovimientoBancario.Estatus.CANCELADO:
            return
        if movimiento.cobro_id or movimiento.pago_id:
            raise ErrorDeNegocio(
                {
                    "movimiento_bancario": (
                        "Los movimientos generados por cobros o pagos se "
                        "cancelan desde su documento origen."
                    )
                }
            )
        ConciliacionService.exigir_fuera_de_cerrada([movimiento.pk])  # #1417
        cuenta = CuentaBancaria.objects.select_for_update().get(
            pk=movimiento.cuenta_bancaria_id
        )
        importe = Decimal(str(movimiento.importe or 0))
        if movimiento.tipo_movimiento == MovimientoBancario.TipoMovimiento.CARGO:
            cuenta.saldo_actual = (
                Decimal(str(cuenta.saldo_actual or 0)) + importe
            ).quantize(Decimal("0.01"))
        else:
            cuenta.saldo_actual = (
                Decimal(str(cuenta.saldo_actual or 0)) - importe
            ).quantize(Decimal("0.01"))
        cuenta.save()
        movimiento.estatus = MovimientoBancario.Estatus.CANCELADO
        movimiento.save()
        MovimientoBancarioPolizaService.cancelar(movimiento, usuario)

    @staticmethod
    def resumen_cuenta(cuenta: CuentaBancaria):
        hoy = timezone.localdate()
        mes_inicio = hoy.replace(day=1)

        # Mismo criterio en ambos lados: todo menos cancelados, sumado en la BD (#898).
        TM = MovimientoBancario.TipoMovimiento
        totales = (
            MovimientoBancario.objects.filter(cuenta_bancaria=cuenta, fecha__gte=mes_inicio, fecha__lte=hoy)
            .exclude(estatus=MovimientoBancario.Estatus.CANCELADO)
            .aggregate(
                cargos=Sum("importe", filter=Q(tipo_movimiento=TM.CARGO)),
                abonos=Sum("importe", filter=Q(tipo_movimiento=TM.ABONO)),
            )
        )
        total_cargos = Decimal(totales["cargos"] or 0).quantize(Decimal("0.01"))
        total_abonos = Decimal(totales["abonos"] or 0).quantize(Decimal("0.01"))
        ultimos = list(
            # Sin ``select_related("cobro", "pago")``: solo se publican sus ids (EC-1025).
            MovimientoBancario.objects.filter(cuenta_bancaria=cuenta)
            .order_by("-fecha", "-id")[:10]
        )
        ultimos_data = [
            {
                "id": m.id,
                "fecha": m.fecha,
                "concepto": m.concepto,
                "referencia": m.referencia,
                "tipo_movimiento": m.tipo_movimiento,
                "importe": str(m.importe),
                "saldo": str(m.saldo),
                "estatus": m.estatus,
                "origen": m.origen,
                "cobro_id": m.cobro_id,
                "pago_id": m.pago_id,
            }
            for m in ultimos
        ]
        return {
            "id": cuenta.pk,
            "alias": cuenta.alias,
            "numero_cuenta": cuenta.numero_cuenta,
            "banco": getattr(cuenta.banco, "nombre", None),
            "moneda": getattr(cuenta.moneda, "codigo_iso", None),
            "saldo_actual": str(cuenta.saldo_actual),
            "total_cargos_mes": str(total_cargos.quantize(Decimal("0.01"))),
            "total_abonos_mes": str(total_abonos.quantize(Decimal("0.01"))),
            "ultimos_movimientos": ultimos_data,
        }

"""Asiento de un cobro: cargo al banco, abono a Clientes y, en moneda extranjera, la
diferencia cambiaria contra el tipo de cambio de cada factura (EC-585)."""

from decimal import Decimal

from finanzas.models import ConceptoContable, Poliza
from finanzas.services.plan_contable_service import PlanContableService
from finanzas.services.poliza_motor_service import PolizaMotorService
from finanzas.utils.moneda import a_mxn

ORIGEN = "Cobro"


class CobroPolizaService:
    @staticmethod
    def generar(cobro, usuario=None):
        """Póliza del cobro, o ``None`` si la empresa no contabiliza."""
        if not PlanContableService.contabilizacion_activa(cobro.empresa_id, fecha=cobro.fecha_cobro):
            return None
        referencia = cobro.referencia_operacion or str(cobro.pk)
        # El banco recibe en pesos al tipo de cambio del cobro (MXN = 1).
        importe = a_mxn(cobro.total_cobrado, cobro.tipo_cambio)
        clientes = CobroPolizaService.clientes_mxn(cobro)
        diferencia = importe - clientes  # > 0 utilidad, < 0 pérdida cambiaria
        return PolizaMotorService.generar(
            empresa_id=cobro.empresa_id,
            # EC-874: la sucursal del cobro (la de sus facturas), no la de la primera línea.
            sucursal_id=PolizaMotorService.sucursal_id(cobro.empresa_id, cobro.sucursal_id, usuario),
            origen_tipo=ORIGEN,
            origen_id=cobro.pk,
            fecha=cobro.fecha_cobro,
            tipo=Poliza.PolizaTipo.INGRESO,
            concepto=f"Cobro {cobro.folio or cobro.pk} - {cobro.cliente.nombre}",
            lineas=[
                {"cuenta": PlanContableService.cuenta_de_banco(cobro.cuenta_bancaria),
                 "cargo": importe, "cobro": cobro, "referencia": referencia},
                {"concepto": ConceptoContable.CLIENTES,
                 "abono": clientes, "cobro": cobro, "referencia": referencia},
                *([{"concepto": ConceptoContable.UTILIDAD_CAMBIARIA,
                    "abono": diferencia, "cobro": cobro, "referencia": referencia}] if diferencia > 0 else []),
                *([{"concepto": ConceptoContable.PERDIDA_CAMBIARIA,
                    "cargo": -diferencia, "cobro": cobro, "referencia": referencia}] if diferencia < 0 else []),
            ],
            usuario=usuario,
        )

    @staticmethod
    def clientes_mxn(cobro):
        """Abono a Clientes en pesos: cada línea al tipo de cambio de SU factura (con el
        que se registró la CxC); lo no aplicado a facturas, al del cobro. Una consulta."""
        if (getattr(cobro.moneda, "codigo_iso", "") or "MXN").upper() == "MXN":
            return a_mxn(cobro.total_cobrado, 1)
        total, aplicado = Decimal("0"), Decimal("0")
        for d in cobro.cobro_detalles.select_related("cxc__factura__moneda"):
            tc = d.cxc.factura.tipo_cambio_mxn() or cobro.tipo_cambio
            total += a_mxn(d.importe_aplicado, tc)
            aplicado += d.importe_aplicado
        return total + a_mxn(Decimal(cobro.total_cobrado or 0) - aplicado, cobro.tipo_cambio)

    @staticmethod
    def cancelar(cobro, usuario=None):
        return PolizaMotorService.cancelar_de(ORIGEN, cobro.pk, usuario, empresa_id=cobro.empresa_id)

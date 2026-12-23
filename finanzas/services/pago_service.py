from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from finanzas.exceptions import ErrorDeNegocio
from finanzas.models import (
    CuentaBancaria,
    CuentaPorPagar,
    FacturaProveedor,
    MovimientoBancario,
    Pago,
    PagoDetalle,
)
from finanzas.scope import exigir_sucursal_unica
from finanzas.services.conciliacion_service import ConciliacionService
from finanzas.services.cuenta_por_pagar_service import CuentaPorPagarService
from finanzas.services.cuentas_en_mensajes import ids_repetidos, mensaje_cuentas_repetidas, nombre_de_cuenta
from finanzas.services.pago_poliza_service import PagoPolizaService


class PagoService:
    @staticmethod
    @transaction.atomic
    def aplicar_pago(pago: Pago, usuario=None):
        # #1952: el pago primero, y uno que ya movió saldos no se aplica otra vez. El estatus
        # no lo dice (la vista ya guardó Aplicado); su movimiento bancario sí.
        Pago.objects.select_for_update().get(pk=pago.pk)
        mb = MovimientoBancario.objects.filter(pago=pago).first()
        if mb is not None and mb.estatus != MovimientoBancario.Estatus.CANCELADO:
            raise ErrorDeNegocio({"estatus": "El pago ya está aplicado."})
        # Facturas antes que CxP, el mismo orden que el registro de la factura y la
        # edición de la CxP: así la factura no deja de estar Registrada entre la
        # comprobación de abajo y el guardado.
        factura_ids = set(
            PagoDetalle.objects.filter(pago=pago).values_list("cxp__factura_proveedor_id", flat=True)
        )
        facturas = {
            factura.pk: factura
            for factura in FacturaProveedor.objects.select_for_update()
            .filter(pk__in=factura_ids)
            .order_by("pk")
        }
        detalles = list(
            PagoDetalle.objects.select_for_update()
            .select_related("cxp")
            .filter(pago=pago)
        )
        if not detalles:
            raise ErrorDeNegocio(
                {"pago_detalles": "El pago debe tener al menos un detalle."}
            )
        # EC-874: un pago aplicado es de una sola sucursal, la de sus facturas de
        # proveedor. La vista ya la fijó; aquí se garantiza que no se aplique sin ella
        # ni con otra.
        exigir_sucursal_unica(
            pago.sucursal_id, [factura.sucursal_id for factura in facturas.values()], documento="pago", requerida=True,
        )

        def nombre_cxp(cxp):
            # #1623: por el folio de su factura, que ya está en memoria (sin consultas).
            return nombre_de_cuenta("CxP", cxp.pk, facturas.get(cxp.factura_proveedor_id), pago.empresa_id)

        cxp_ids = [d.cxp_id for d in detalles]
        repetidas = ids_repetidos(cxp_ids)
        if repetidas:  # #1546, como #586 en cobros; el mismo texto que al validar (#1625)
            cxp_de = {d.cxp_id: d.cxp for d in detalles}
            raise ErrorDeNegocio({"pago_detalles": mensaje_cuentas_repetidas(
                [nombre_cxp(cxp_de[i]) for i in repetidas], "pago",
            )})
        cxps = {
            cxp.pk: cxp
            for cxp in CuentaPorPagar.objects.select_for_update()
            .filter(pk__in=cxp_ids)
            .all()
        }
        # Si un re-apuntado concurrente movió una CxP antes de bloquearla, se bloquea también la
        # factura que la respalda ahora. No levanta errores: va antes de validar las líneas para
        # que la regla de empresa (#1889) lea la factura de cada CxP ya en memoria.
        faltantes = {cxp.factura_proveedor_id for cxp in cxps.values()} - facturas.keys()
        if faltantes:
            facturas.update(
                (factura.pk, factura)
                for factura in FacturaProveedor.objects.select_for_update().filter(pk__in=faltantes)
            )
        for cxp in cxps.values():
            cxp.factura_proveedor = facturas[cxp.factura_proveedor_id]

        suma_aplicado = Decimal("0.00")
        for det in detalles:
            cxp = cxps.get(det.cxp_id)
            if cxp is None:
                raise ErrorDeNegocio(
                    {"pago_detalles": f"CxP {det.cxp_id} no encontrada."}
                )
            # #1889 (EC-1111 en cobros): la CxP Y su factura de proveedor, ambas de la empresa
            # del pago, antes que cualquier otra regla de la línea. Se nombra por su id: ni el
            # folio ni otro dato de la otra empresa.
            if not cxp.admite_pago_de_la_empresa(pago.empresa_id):
                raise ErrorDeNegocio(
                    {"pago_detalles": CuentaPorPagar.mensaje_otra_empresa(cxp.pk)}
                )
            importe = Decimal(str(det.importe_aplicado or 0))
            if importe <= 0:
                raise ErrorDeNegocio(
                    {"pago_detalles": "Cada importe aplicado debe ser mayor a 0."}
                )
            saldo_actual = Decimal(str(cxp.saldo or 0))
            if importe > saldo_actual + Decimal("0.0001"):
                raise ErrorDeNegocio(
                    {
                        "pago_detalles": (
                            f"Importe {importe} excede saldo {saldo_actual} "
                            f"de la {nombre_cxp(cxp)}."
                        )
                    }
                )
            suma_aplicado += importe

        total_pagado = Decimal(str(pago.total_pagado or 0))
        if abs(suma_aplicado - total_pagado) > Decimal("0.01"):
            raise ErrorDeNegocio(
                {
                    "total_pagado": (
                        f"La suma de importes aplicados ({suma_aplicado}) "
                        f"debe coincidir con total_pagado ({total_pagado})."
                    )
                }
            )

        # Después de las validaciones previas, para no cambiar cuál error sale primero.
        CuentaPorPagarService.ensure_payment_accounts_have_registered_invoices(
            cxps, facturas
        )

        cuenta = CuentaBancaria.objects.select_for_update().get(pk=pago.cuenta_bancaria_id)
        if pago.empresa_id and cuenta.empresa_id and cuenta.empresa_id != pago.empresa_id:
            raise ErrorDeNegocio(
                {"cuenta_bancaria": "Cuenta bancaria no pertenece a la empresa."}
            )
        # #1621, como #645 en cobros: tampoco se aplica un Borrador cuya cuenta se
        # desactivó después de guardarlo.
        if not cuenta.activo:
            raise ErrorDeNegocio({"cuenta_bancaria": "La cuenta bancaria está inactiva."})
        # #1545, como #587 en cobros: sin tipo de cambio, las CxP van en la moneda de
        # la cuenta. Las facturas ya están en memoria: no agrega consultas.
        for cxp in cxps.values():
            if facturas[cxp.factura_proveedor_id].moneda_id != cuenta.moneda_id:
                raise ErrorDeNegocio(
                    {"cuenta_bancaria": f"La {nombre_cxp(cxp)} está en otra moneda que la cuenta bancaria."}
                )

        hoy = timezone.localdate()
        for det in detalles:
            cxp = cxps[det.cxp_id]
            importe = Decimal(str(det.importe_aplicado or 0))
            cxp.saldo = (Decimal(str(cxp.saldo or 0)) - importe).quantize(Decimal("0.01"))
            cxp.fecha_ultimo_pago = hoy
            if cxp.saldo <= Decimal("0.00"):
                cxp.saldo = Decimal("0.00")
                cxp.estatus = CuentaPorPagar.EstatusCxP.PAGADA
            else:
                cxp.estatus = CuentaPorPagar.EstatusCxP.PARCIAL
            cxp.save()

        saldo_anterior = Decimal(str(cuenta.saldo_actual or 0))
        cuenta.saldo_actual = (saldo_anterior - total_pagado).quantize(Decimal("0.01"))
        cuenta.save()

        if mb is None:
            MovimientoBancario.objects.create(
                cuenta_bancaria=cuenta,
                pago=pago,
                fecha=pago.fecha_pago or hoy,
                concepto=(f"Pago {pago.pk} - Proveedor {pago.proveedor_id}")[:255],
                referencia=(pago.referencia_operacion or str(pago.pk))[:100],
                importe=total_pagado,
                saldo=cuenta.saldo_actual,
                origen=MovimientoBancario.OrigenOpciones.MANUAL,
                tipo_movimiento=MovimientoBancario.TipoMovimiento.CARGO,
                estatus=MovimientoBancario.Estatus.PENDIENTE,
            )
        else:
            mb.importe = total_pagado
            mb.saldo = cuenta.saldo_actual
            mb.fecha = pago.fecha_pago or hoy
            mb.tipo_movimiento = MovimientoBancario.TipoMovimiento.CARGO
            mb.save()

        PagoPolizaService.generar(pago, usuario)

    @staticmethod
    @transaction.atomic
    def cancelar_pago(pago: Pago, usuario=None):
        # Bloqueo (#1952), como en cobros (#575): dos cancelaciones devolvían saldos dos veces.
        pago.estatus = Pago.objects.select_for_update().get(pk=pago.pk).estatus
        if pago.estatus == Pago.Estatus.CANCELADO:
            return
        # #1417: su movimiento no se cancela mientras lo ampare una conciliación Cerrada.
        ConciliacionService.exigir_fuera_de_cerrada(MovimientoBancario.objects.filter(pago=pago).values("pk"))
        if pago.estatus != Pago.Estatus.APLICADO:
            # Un Borrador nunca descontó saldos ni tocó el banco: revertirlos
            # inflaría la CxP y el saldo bancario con dinero que no salió.
            pago.estatus = Pago.Estatus.CANCELADO
            pago.save()
            MovimientoBancario.objects.filter(pago=pago).update(
                estatus=MovimientoBancario.Estatus.CANCELADO
            )
            return
        detalles = list(PagoDetalle.objects.filter(pago=pago).select_related("cxp").all())
        cxp_ids = [d.cxp_id for d in detalles]
        cxps = {
            cxp.pk: cxp
            for cxp in CuentaPorPagar.objects.select_for_update().filter(pk__in=cxp_ids)
        }
        for det in detalles:
            cxp = cxps.get(det.cxp_id)
            if cxp is None:
                continue
            importe = Decimal(str(det.importe_aplicado or 0))
            cxp.saldo = (Decimal(str(cxp.saldo or 0)) + importe).quantize(Decimal("0.01"))
            if cxp.saldo >= Decimal(str(cxp.total or 0)) - Decimal("0.01"):
                cxp.estatus = CuentaPorPagar.EstatusCxP.PENDIENTE
            else:
                cxp.estatus = CuentaPorPagar.EstatusCxP.PARCIAL
            cxp.save()

        total_pagado = Decimal(str(pago.total_pagado or 0))
        cuenta = CuentaBancaria.objects.select_for_update().get(pk=pago.cuenta_bancaria_id)
        cuenta.saldo_actual = (
            Decimal(str(cuenta.saldo_actual or 0)) + total_pagado
        ).quantize(Decimal("0.01"))
        cuenta.save()

        pago.estatus = Pago.Estatus.CANCELADO
        pago.save()

        mb = MovimientoBancario.objects.filter(pago=pago).first()
        if mb:
            mb.estatus = MovimientoBancario.Estatus.CANCELADO
            mb.save()
        PagoPolizaService.cancelar(pago, usuario)

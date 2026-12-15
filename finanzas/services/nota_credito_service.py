from decimal import Decimal

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

from finanzas.exceptions import ErrorDeNegocio
from finanzas.services.nota_credito_poliza_service import NotaCreditoPolizaService
from finanzas.models import (
    CuentaPorCobrar,
    Factura,
    NotaCredito,
)
from finanzas.utils.folios import generate_nota_credito_folio

# Espacio del candado consultivo de los folios de nota de crédito (auditoría 14 dic 2026); el
# de WMS es 1245. La llave es empresa + folio: solo se forman las altas con el mismo folio.
CANDADO_FOLIO_NOTA_CREDITO = 1890


def _tomar_folio(empresa_id, folio):
    """Candado del folio en la empresa hasta el fin de la transacción. Reentrante: la misma
    transacción puede pedirlo otra vez (alta y emisión de la misma nota)."""
    if connection.vendor != "postgresql":
        return
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(%s, hashtext(%s))",
            [CANDADO_FOLIO_NOTA_CREDITO, f"{empresa_id}:{folio.upper()}"],
        )


def _folio_ocupado(empresa_id, folio, excluir_pk=None):
    """Otra nota de la empresa tiene ``folio`` (sin distinguir mayúsculas) y no está cancelada, o
    tiene CFDI: el folio de un CFDI, aun cancelado, no se reutiliza. Una cancelada que nunca se
    timbró (p. ej. la que Facturama rechazó) lo libera para volver a capturarla."""
    qs = NotaCredito.objects.filter(factura__empresa_id=empresa_id, folio__iexact=folio).filter(
        ~Q(estatus=NotaCredito.Estatus.CANCELADA) | Q(cfdi_uuid__isnull=False)
    )
    if excluir_pk is not None:
        qs = qs.exclude(pk=excluir_pk)
    return qs.exists()


class NotaCreditoService:
    @staticmethod
    def reservar_folio(empresa_id, folio, *, excluir_pk=None):
        """400 si ``folio`` ya lo tiene otra nota de la empresa (``_folio_ocupado``).

        Antes el folio era texto libre sin validar: dos altas iguales en paralelo dejaban dos
        notas con el mismo folio (auditoría 14 dic 2026). Se valida con el candado del folio
        tomado hasta el fin de la transacción del alta: la segunda espera a la primera y la ve.
        Sin folio no hace nada. Debe llamarse dentro de una transacción.
        """
        folio = (folio or "").strip()
        if not folio:
            return
        _tomar_folio(empresa_id, folio)
        if _folio_ocupado(empresa_id, folio, excluir_pk):
            raise ErrorDeNegocio({"folio": f"Ya existe una nota de crédito con el folio {folio}."})

    @staticmethod
    def asignar_folio(nota):
        """Al emitir, dentro de su transacción: una nota con folio lo revalida; una sin folio toma
        el siguiente de la serie de notas de crédito de la sucursal de su factura, si la tiene
        (``generate_nota_credito_folio``). Sin serie se queda sin folio, como antes.

        El folio se asigna al emitir y no en Borrador, como el del cobro (#644): un borrador
        eliminado no deja huecos en la serie. Va antes de armar el CFDI, que lo lleva."""
        factura = nota.factura
        folio = (nota.folio or "").strip()
        if folio:
            NotaCreditoService.reservar_folio(factura.empresa_id, folio, excluir_pk=nota.pk)
            return

        def ocupado(candidato):
            _tomar_folio(factura.empresa_id, candidato)
            return _folio_ocupado(factura.empresa_id, candidato, nota.pk)

        try:
            folio = generate_nota_credito_folio(factura.empresa_id, factura.sucursal_id, ocupado)
        except DjangoValidationError as exc:
            raise ErrorDeNegocio({"folio": exc.messages})
        if folio:
            nota.folio = folio
            NotaCredito.objects.filter(pk=nota.pk).update(folio=folio, updated_at=timezone.now())

    @staticmethod
    def _validar_cxc(cxc, total_nc):
        if cxc is None:
            # Sin CxC no hay nada que acreditar: emitir devolvía 201 sin aplicar nada.
            raise ErrorDeNegocio({"factura": (
                "La factura de la nota no tiene una cuenta por cobrar; "
                "no hay saldo al cual aplicar el crédito."
            )})
        if cxc.estatus == CuentaPorCobrar.EstatusCxC.CANCELADA:
            raise ErrorDeNegocio({"factura": "La cuenta por cobrar de la factura está cancelada."})
        saldo = Decimal(str(cxc.saldo or 0))
        if total_nc > saldo + Decimal("0.0001"):
            raise ErrorDeNegocio({"total": (
                f"El total de la nota ({total_nc}) no puede superar el saldo de la CxC ({saldo})."
            )})

    @staticmethod
    def validar_factura(factura):
        """No se emite ni timbra una nota sobre una factura cancelada o con cancelación en
        curso (#614), ni sobre una factura dada de baja (#736)."""
        if not factura.activo:
            raise ErrorDeNegocio({"factura": "La factura está dada de baja."})
        if factura.cancelada_o_en_cancelacion:
            raise ErrorDeNegocio({"factura": "La factura está cancelada o su cancelación está en proceso."})

    @staticmethod
    def validar_aplicable(factura_id, total):
        """Misma validación que ``aplicar_nota_credito``, sin escribir."""
        NotaCreditoService.validar_factura(Factura.objects.get(pk=factura_id))
        cxc = CuentaPorCobrar.objects.filter(factura_id=factura_id).first()
        NotaCreditoService._validar_cxc(cxc, Decimal(str(total or 0)))

    @staticmethod
    @transaction.atomic
    def aplicar_nota_credito(nota: NotaCredito, usuario=None, poliza=True):
        # ``poliza=False``: quien timbra la genera después, solo si Facturama no rechaza
        # (un rechazo regresa la nota a Borrador sin dejar póliza y contrapóliza, #723).
        # Orden de bloqueo de todo el módulo: primero la nota, después la factura y la CxC.
        # El estatus se relee de la fila ya bloqueada porque el objeto que llega
        # pudo cargarse antes de que otra petición emitiera la misma nota.
        # Si la fila ya no está, ``get`` levanta ``DoesNotExist``: es preferible
        # fallar ruidosamente a omitir en silencio la aplicación de un crédito.
        bloqueada = NotaCredito.objects.select_for_update().get(pk=nota.pk)
        if bloqueada.estatus != NotaCredito.Estatus.EMITIDA:
            return
        # La factura se bloquea antes de validarla, como al aplicar un cobro: cancelarla la bloquea
        # y luego revisa que no tenga notas vigentes (``exigir_sin_relacionados_vigentes``). Sin
        # este bloqueo, una nota que se emitía a la vez pasaba las dos revisiones y quedaba Emitida
        # sobre la factura cancelada. Factura antes que CxC: el mismo orden que la cancelación.
        bloqueada.factura = Factura.objects.select_for_update().get(pk=bloqueada.factura_id)
        cxc = CuentaPorCobrar.objects.select_for_update().filter(factura_id=bloqueada.factura_id).first()
        total_nc = Decimal(str(bloqueada.total or 0))
        NotaCreditoService.validar_factura(bloqueada.factura)
        NotaCreditoService._validar_cxc(cxc, total_nc)
        if total_nc <= 0:
            return
        saldo = Decimal(str(cxc.saldo or 0))
        cxc.saldo = (saldo - total_nc).quantize(Decimal("0.01"))
        if cxc.saldo <= Decimal("0.00"):
            cxc.saldo = Decimal("0.00")
            cxc.estatus = CuentaPorCobrar.EstatusCxC.PAGADA
        else:
            cxc.estatus = CuentaPorCobrar.EstatusCxC.PARCIAL
        cxc.save()
        if poliza:
            NotaCreditoPolizaService.generar(bloqueada, usuario)

    @staticmethod
    def _devolver_saldo(nota):
        """Regresa a la CxC lo que la nota Emitida le acreditó. Una CxC cancelada (su factura ya
        se canceló) no se reabre, como al cancelar un cobro (#574, #603)."""
        cxc = CuentaPorCobrar.objects.select_for_update().filter(factura=nota.factura).first()
        total_nc = Decimal(str(nota.total or 0))
        if cxc is None or total_nc <= 0 or cxc.estatus == CuentaPorCobrar.EstatusCxC.CANCELADA:
            return
        cxc.saldo = (Decimal(str(cxc.saldo or 0)) + total_nc).quantize(Decimal("0.01"))
        if cxc.saldo >= Decimal(str(cxc.total or 0)) - Decimal("0.01"):
            cxc.estatus = CuentaPorCobrar.EstatusCxC.PENDIENTE
        else:
            cxc.estatus = CuentaPorCobrar.EstatusCxC.PARCIAL
        cxc.save()

    @staticmethod
    @transaction.atomic
    def regresar_a_borrador(nota: NotaCredito):
        """Deshace una emisión que Facturama rechazó: devuelve el saldo y la nota vuelve a
        Borrador para corregirla. Solo para una emisión aplicada con ``poliza=False``."""
        NotaCredito.objects.select_for_update().get(pk=nota.pk)
        nota.refresh_from_db()
        if nota.estatus != NotaCredito.Estatus.EMITIDA or nota.cfdi_uuid or nota.cfdi_pendiente:
            return
        NotaCreditoService._devolver_saldo(nota)
        nota.estatus = NotaCredito.Estatus.BORRADOR
        nota.save()

    @staticmethod
    @transaction.atomic
    def cancelar_nota_credito(nota: NotaCredito, usuario=None):
        """Inverso de ``aplicar_nota_credito``: devuelve a la CxC lo acreditado. Regresa
        ``False`` si la nota ya estaba cancelada (otra petición se adelantó) y ``True`` si la
        canceló esta llamada.

        Cancelar sólo revertía el estatus de la nota, así que el saldo de la CxC
        quedaba rebajado para siempre. Mismo patrón que
        ``CobroService.cancelar_cobro``/``PagoService.cancelar_pago``.

        El guard de doble cancelación se evalúa con la fila de la nota
        bloqueada (mismo orden nota -> CxC que ``aplicar_nota_credito``): antes
        se leía del objeto en memoria, cargado fuera del lock, así que dos
        cancelaciones concurrentes pasaban ambas el guard y devolvían el
        importe a la CxC dos veces.
        """
        # La fila puede haber desaparecido entre la lectura del llamador y el
        # lock. ``DoesNotExist`` sube hasta la vista, que responde 404: salir en
        # silencio devolvía 200 "cancelada" sin cancelar ni devolver el saldo.
        NotaCredito.objects.select_for_update().get(pk=nota.pk)
        # Ya con la fila tomada, se sincroniza el objeto del llamador: puede
        # traer un estatus previo a la cancelación de la otra petición, y es el
        # que se guarda y se serializa en la respuesta.
        nota.refresh_from_db()
        if nota.estatus == NotaCredito.Estatus.CANCELADA:
            return False
        # Con el CFDI de egreso vigente no se cancela solo en el ERP (#612): ``cancelar/`` lo cancela
        # antes ante el SAT y llega aquí con ``cfdi_cancelado`` (auditoría 14 dic 2026).
        if nota.cfdi_pendiente:  # #904
            from finanzas.services.factura_timbrado_service import PENDIENTE_CFDI  # import circular
            raise ErrorDeNegocio({"cfdi": PENDIENTE_CFDI})
        if nota.cfdi_uuid and not nota.cfdi_cancelado:
            raise ErrorDeNegocio({"cfdi": (
                "La nota tiene su CFDI de egreso vigente ante el SAT: se cancela primero ante el SAT "
                "(indica el motivo SAT 02 o 03)."
            )})
        # Sólo se revierte lo que realmente se aplicó: una nota en Borrador
        # nunca tocó la CxC.
        if nota.estatus == NotaCredito.Estatus.EMITIDA:
            NotaCreditoService._devolver_saldo(nota)
        era_emitida = nota.estatus == NotaCredito.Estatus.EMITIDA
        nota.estatus = NotaCredito.Estatus.CANCELADA
        nota.save()
        if era_emitida:
            NotaCreditoPolizaService.cancelar(nota, usuario)
        return True

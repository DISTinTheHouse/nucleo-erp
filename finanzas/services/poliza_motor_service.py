"""Genera la póliza automática de un documento.

Cada documento arma sus líneas con conceptos contables (``ConceptoContable``) y
este motor resuelve las cuentas, folia y guarda. Costo fijo por póliza: una
consulta para las cuentas, una para el centro de costo, el folio y un solo
``bulk_create``; el cuadre se calcula en memoria.
"""

from decimal import Decimal

from django.db import IntegrityError, transaction

from finanzas.exceptions import ErrorDeNegocio
from finanzas.models import Poliza, PolizaDetalle
from finanzas.services.plan_contable_service import PlanContableService
from finanzas.services.poliza_service import CENTAVO, PolizaService
from finanzas.utils.folios import generate_poliza_folio
from nucleo.models import Sucursal


def _origen(origen_tipo, origen_id, empresa_id):
    # De la empresa del documento: una póliza ajena nunca pasa por la suya (#892).
    return Poliza.objects.filter(
        empresa_id=empresa_id, origen_tipo=origen_tipo, origen_id=origen_id, poliza_reversa_de__isnull=True
    ).first()


class PolizaMotorService:
    @staticmethod
    def generar(
        *, empresa_id, sucursal_id, origen_tipo, origen_id, fecha, tipo, concepto, lineas, usuario=None
    ):
        """Crea la póliza Contabilizada del documento y la regresa.

        ``lineas``: lista de dicts con ``concepto`` (``ConceptoContable``, más
        ``clave`` opcional) o ``cuenta`` ya resuelta, ``cargo`` o ``abono``, y
        opcionalmente ``referencia``, ``observaciones`` y las FK del documento
        (``factura``, ``cobro``, ...). También puede ser una función que las regrese:
        así no se calculan si la empresa no contabiliza.

        Regresa ``None`` si la empresa no contabiliza (interruptor apagado o
        documento anterior a la fecha de inicio). Si el documento ya tiene
        póliza, regresa esa.

        Sin ``origen_tipo`` u ``origen_id`` falla (#1574): la póliza nacería sin
        origen (``origen_folio`` nulo, fuera del rastro del documento y de
        ``uq_poliza_empresa_origen``), y la búsqueda de la existente con ``NULL``
        devolvería cualquier póliza manual de la empresa.
        """
        if not origen_tipo or origen_id in (None, ""):
            raise ValueError("El motor de pólizas requiere origen_tipo y origen_id.")
        if not PlanContableService.contabilizacion_activa(empresa_id, fecha=fecha):
            return None
        existente = _origen(origen_tipo, origen_id, empresa_id)
        if existente:
            return existente
        if callable(lineas):  # se arman solo si hay póliza que crear (#676)
            lineas = lineas()
        try:
            with transaction.atomic():
                return PolizaMotorService._crear(
                    empresa_id, sucursal_id, origen_tipo, origen_id, fecha, tipo, concepto, lineas, usuario
                )
        except IntegrityError:
            # Otra petición contabilizó el mismo documento al mismo tiempo.
            existente = _origen(origen_tipo, origen_id, empresa_id)
            if existente is None:
                raise
            return existente

    @staticmethod
    def resolver(empresa_id, lineas):
        """Resuelve y valida las cuentas de las líneas, sin guardar nada.

        Regresa ``[(linea, cuenta, centro_costo, cargo, abono)]`` sin los
        renglones en ceros (p. ej. IVA en una factura sin impuestos) y el
        centro de costo por omisión de la empresa.
        """
        pares = {(l["concepto"], l.get("clave", "")) for l in lineas if "concepto" in l}
        mapa = PlanContableService.exigir(empresa_id, pares) if pares else {}
        centro_default = PlanContableService.centro_costo_default(empresa_id)

        resueltas = []
        for linea in lineas:
            cargo = Decimal(str(linea.get("cargo") or 0)).quantize(CENTAVO)
            abono = Decimal(str(linea.get("abono") or 0)).quantize(CENTAVO)
            if cargo == 0 and abono == 0:
                continue
            if "cuenta" in linea:
                cuenta, centro = linea["cuenta"], centro_default
            else:
                config = mapa[(linea["concepto"], linea.get("clave", ""))]
                cuenta, centro = config.cuenta_contable, config.centro_costo or centro_default
            PlanContableService.validar_cuenta(cuenta, empresa_id)
            resueltas.append((linea, cuenta, centro, cargo, abono))
        return resueltas, centro_default

    @staticmethod
    def previsualizar(empresa_id, lineas):
        """El asiento que se generaría, sin guardar y sin importar el interruptor."""
        resueltas, _ = PolizaMotorService.resolver(empresa_id, lineas)
        renglones = [
            {
                "cuenta_contable_id": cuenta.pk,
                "cuenta_codigo": cuenta.codigo,
                "cuenta_nombre": cuenta.nombre,
                "cargo": str(cargo),
                "abono": str(abono),
                "referencia": linea.get("referencia"),
            }
            for linea, cuenta, _, cargo, abono in resueltas
        ]
        total_cargos = sum((r[3] for r in resueltas), Decimal("0.00"))
        total_abonos = sum((r[4] for r in resueltas), Decimal("0.00"))
        return {
            "renglones": renglones,
            "total_cargos": str(total_cargos),
            "total_abonos": str(total_abonos),
            "cuadre_correcto": total_cargos == total_abonos,  # al centavo (auditoría 14 dic 2026)
        }

    @staticmethod
    def _crear(empresa_id, sucursal_id, origen_tipo, origen_id, fecha, tipo, concepto, lineas, usuario):
        resueltas, centro_default = PolizaMotorService.resolver(empresa_id, lineas)

        folio, consecutivo = generate_poliza_folio(empresa_id, sucursal_id)
        poliza = Poliza.objects.create(
            empresa_id=empresa_id,
            sucursal_id=sucursal_id,
            centro_costo=centro_default,
            folio=folio,
            folio_consecutivo=consecutivo,
            tipo=tipo,
            fecha=fecha,
            concepto=concepto[:200],
            estatus=Poliza.PolizaStatus.CONTABILIZADA,
            usuario_creacion=usuario,
            origen_tipo=origen_tipo,
            origen_id=origen_id,
        )
        detalles = [
            PolizaDetalle(
                poliza=poliza,
                cuenta_contable=cuenta,
                centro_costo=centro,
                cargo=cargo,
                abono=abono,
                referencia=linea.get("referencia"),
                observaciones=linea.get("observaciones"),
                orden=orden,
                **{k: linea[k] for k in (
                    "factura", "factura_proveedor", "pago", "cobro", "movimiento_bancario"
                ) if k in linea},
            )
            for orden, (linea, cuenta, centro, cargo, abono) in enumerate(resueltas, start=1)
        ]
        # Factura, nota de crédito y cobro cuadran al centavo (el ingreso, las devoluciones o la
        # diferencia cambiaria absorben el redondeo); la tolerancia queda por los documentos de
        # proveedor y bancos, que aceptan un centavo entre sus importes. El diagnóstico
        # ``diagnosticar_finanzas`` lista toda póliza contabilizada que no cuadre al centavo.
        PolizaService.validar_suma_cero(poliza, detalles, tolerancia=CENTAVO)
        PolizaDetalle.objects.bulk_create(detalles)
        return poliza

    @staticmethod
    def sucursal_id(empresa_id, sucursal_id=None, usuario=None):
        """La sucursal del documento; si no tiene, la del usuario o la primera activa de la empresa."""
        if sucursal_id:
            return sucursal_id
        por_omision = getattr(usuario, "sucursal_default_id", None)
        # Solo si es de la empresa de la póliza (#1039); si no, la primera activa.
        if por_omision and Sucursal.objects.filter(pk=por_omision, empresa_id=empresa_id).exists():
            return por_omision
        primera = (
            Sucursal.objects.filter(empresa_id=empresa_id, activo=True)
            .order_by("codigo").values_list("pk", flat=True).first()
        )
        if primera is None:
            raise ErrorDeNegocio({"sucursal": "La empresa no tiene una sucursal activa para asentar la póliza."})
        return primera

    @staticmethod
    def cancelar_de(origen_tipo, origen_id, usuario=None, *, empresa_id):
        """Contrapóliza de la póliza del documento. Sin póliza no hace nada."""
        poliza = _origen(origen_tipo, origen_id, empresa_id)
        if poliza is None:
            return None
        return PolizaService.cancelar(poliza, usuario)

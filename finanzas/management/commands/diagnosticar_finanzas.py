"""Diagnóstico de integridad de Finanzas y Contabilidad. SOLO LECTURA (auditoría 14 dic 2026).

Revisa, por empresa, lo que la auditoría encontró y lo que siempre debe cumplirse:

- Contabilización: encendida o apagada y qué cuentas faltan para encenderla.
- Pólizas: contabilizadas que no cuadran al centavo (POL-000008), contabilizadas sin renglones,
  renglones sin póliza, documentos cancelados sin contrapóliza, documentos sin póliza con la
  contabilización encendida y la balanza completa.
- CxC: saldo distinto de total - cobros aplicados - notas de crédito emitidas, CxC canceladas con
  saldo y facturas emitidas sin CxC.
- Cobros: aplicados sin folio y cobros o REP vigentes sobre facturas canceladas (caso F-00119).
- CFDI: notas canceladas con CFDI vigente, folios de nota repetidos, un UUID en dos documentos,
  timbrados sin confirmar, cancelaciones ante el SAT en espera o a medias.
- Fase 1 CxC (1.4): facturas emitidas sin CFDI (empresa emisora), borradores timbrados, cobros PPD
  sin REP con su antigüedad, REP desalineados, CxC con otro cliente que su factura, saldo bancario
  contra sus movimientos y líneas de cobro contra ``total_cobrado``. Y (1.9) lo que impediría las
  restricciones de BD: CxC con saldo fuera de 0..total y líneas de cobro sin importe o repetidas.

No corrige nada: corre en una transacción de solo lectura (``SET TRANSACTION READ ONLY`` en
PostgreSQL) que se revierte al terminar. Lo que encuentre se regulariza con el procedimiento de
``DOCS/finanzas/regularizacion-contable.md``, con autorización de contabilidad.

    python manage.py diagnosticar_finanzas
    python manage.py diagnosticar_finanzas --empresa 3 --muestras 50
    python manage.py diagnosticar_finanzas --json > diagnostico.json
"""

import json
from datetime import date
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.models import Case, Count, DecimalField, Exists, F, OuterRef, Q, Sum, Value, When
from django.db.models.functions import Coalesce, Trim, Upper
from django.utils import timezone

from finanzas.models import (
    Cobro,
    CobroDetalle,
    ConceptoContable,
    CuentaBancaria,
    CuentaPorCobrar,
    Factura,
    MovimientoBancario,
    NotaCredito,
    Poliza,
    PolizaDetalle,
)
from finanzas.services.facturama.acceso import empresa_usa_facturama
from finanzas.services.facturama.cfdi_payload import q_factura_ppd
from finanzas.services.integridad_cxc import inconsistentes
from finanzas.services.plan_contable_service import PlanContableService
from finanzas.services.reporte_contable_service import ReporteContableService
from nucleo.models import Empresa

CRITICO, REVISAR, INFO = "CRÍTICO", "REVISAR", "INFO"
CERO = Decimal("0.00")
DINERO = DecimalField(max_digits=18, decimal_places=2)


def _cero():
    return Value(CERO, output_field=DINERO)


def _dinero(valor):
    return f"{Decimal(valor or 0):,.2f}"


def _hallazgo(clave, nivel, titulo, filas, cantidad=None):
    return {"clave": clave, "nivel": nivel, "titulo": titulo,
            "cantidad": len(filas) if cantidad is None else cantidad, "filas": filas}


def _poliza_texto(p, cargos, abonos):
    origen = f"{p.origen_tipo} #{p.origen_id}" if p.origen_tipo else "manual"
    return (f"{p.folio or f'#{p.pk}'} · {p.fecha} · {p.estatus} · {origen}: cargos {_dinero(cargos)}, "
            f"abonos {_dinero(abonos)} (diferencia {_dinero(Decimal(cargos) - Decimal(abonos))})")


class Diagnostico:
    def __init__(self, empresa, muestras):
        self.empresa = empresa
        self.e = empresa.pk
        self.muestras = muestras

    def _muestra(self, qs):
        return list(qs[: self.muestras]) if self.muestras else list(qs)

    # -- Contabilización ----------------------------------------------------------------------

    def contabilizacion(self):
        parametros = PlanContableService.parametros(self.e)
        encendida = bool(parametros and parametros.contabilizacion_automatica)
        piso = getattr(parametros, "fecha_inicio_contabilizacion", None)
        faltan = PlanContableService.faltantes_para_encender(self.e)
        filas = [f"Falta cuenta para: {f}" for f in faltan]
        if encendida and faltan:
            return _hallazgo("contabilizacion", CRITICO, (
                "Contabilización ENCENDIDA sin todas las cuentas: el primer documento que use una "
                "cuenta faltante responderá 400 y no se guardará"), filas)
        if encendida:
            return _hallazgo("contabilizacion", INFO, (
                f"Contabilización encendida (desde {piso or 'siempre'}) y con todas las cuentas"), [], 0)
        if faltan:
            return _hallazgo("contabilizacion", REVISAR, (
                "Contabilización apagada: no se genera ninguna póliza. Para encenderla faltan "
                f"{len(faltan)} cuentas (las define contabilidad)"), filas)
        return _hallazgo("contabilizacion", INFO, (
            "Contabilización apagada; el plan de cuentas ya cubre lo que usa el motor"), [], 0)

    # -- Pólizas --------------------------------------------------------------------------------

    def _polizas_que_cuentan(self):
        """Las que suman en los reportes: contabilizadas y canceladas con contrapóliza."""
        con_contrapoliza = Exists(Poliza.objects.filter(poliza_reversa_de=OuterRef("pk")))
        return Poliza.objects.filter(empresa_id=self.e).filter(
            Q(estatus=Poliza.PolizaStatus.CONTABILIZADA) | Q(con_contrapoliza, estatus=Poliza.PolizaStatus.CANCELADA)
        )

    def polizas_descuadradas(self):
        qs = (
            self._polizas_que_cuentan()
            .annotate(
                cargos=Coalesce(Sum("poliza_detalles__cargo"), _cero()),
                abonos=Coalesce(Sum("poliza_detalles__abono"), _cero()),
            )
            .filter(~Q(cargos=F("abonos")))
            .order_by("fecha", "pk")
        )
        filas = [_poliza_texto(p, p.cargos, p.abonos) for p in self._muestra(qs)]
        return _hallazgo("polizas_descuadradas", CRITICO,
                         "Pólizas contabilizadas que no cuadran al centavo", filas, qs.count())

    def polizas_sin_renglones(self):
        qs = (
            Poliza.objects.filter(empresa_id=self.e, estatus=Poliza.PolizaStatus.CONTABILIZADA)
            .annotate(n=Count("poliza_detalles")).filter(n=0).order_by("fecha", "pk")
        )
        filas = [_poliza_texto(p, 0, 0) for p in self._muestra(qs)]
        return _hallazgo("polizas_sin_renglones", REVISAR, "Pólizas contabilizadas sin renglones", filas, qs.count())

    def renglones_sin_poliza(self):
        """Renglones que dejó el ``SET_NULL`` anterior al ``CASCADE`` de ``PolizaDetalle.poliza``.
        No cuentan en ningún reporte (no tienen empresa ni póliza); la empresa se toma de su cuenta."""
        qs = PolizaDetalle.objects.filter(poliza__isnull=True, cuenta_contable__empresa_id=self.e)
        sumas = qs.aggregate(cargos=Sum("cargo"), abonos=Sum("abono"), n=Count("id"))
        filas = [
            f"renglón #{d.pk} · cuenta {d.cuenta_contable.codigo} · cargo {_dinero(d.cargo)} · abono "
            f"{_dinero(d.abono)} · {d.referencia or 'sin referencia'}"
            for d in self._muestra(qs.select_related("cuenta_contable").order_by("pk"))
        ]
        titulo = (f"Renglones de póliza sin póliza (no cuentan en los reportes; cargos "
                  f"{_dinero(sumas['cargos'])}, abonos {_dinero(sumas['abonos'])})")
        return _hallazgo("renglones_sin_poliza", REVISAR, titulo, filas, sumas["n"])

    def cancelados_sin_contrapoliza(self):
        sin_reversa = ~Exists(Poliza.objects.filter(poliza_reversa_de=OuterRef("pk")))
        cancelados = {
            "Factura": Factura.objects.filter(empresa_id=self.e, estatus=Factura.FacturaStatus.CANCELADA),
            "Cobro": Cobro.objects.filter(empresa_id=self.e, estatus=Cobro.Estatus.CANCELADO),
            "NotaCredito": NotaCredito.objects.filter(factura__empresa_id=self.e, estatus=NotaCredito.Estatus.CANCELADA),
        }
        filas, total = [], 0
        for origen, documentos in cancelados.items():
            qs = Poliza.objects.filter(
                sin_reversa, empresa_id=self.e, origen_tipo=origen, poliza_reversa_de__isnull=True,
                estatus=Poliza.PolizaStatus.CONTABILIZADA, origen_id__in=documentos.values("pk"),
            ).order_by("fecha", "pk")
            total += qs.count()
            filas += [f"{origen} #{p.origen_id} cancelado; su póliza {p.folio or p.pk} sigue contabilizada"
                      for p in self._muestra(qs)]
        return _hallazgo("cancelados_sin_contrapoliza", CRITICO,
                         "Documentos cancelados cuya póliza no tiene contrapóliza", filas[: self.muestras or None], total)

    def documentos_sin_poliza(self):
        """Solo con la contabilización encendida: lo emitido desde el piso de fecha sin su póliza."""
        parametros = PlanContableService.parametros(self.e)
        if not (parametros and parametros.contabilizacion_automatica):
            return None
        piso = parametros.fecha_inicio_contabilizacion or date.min

        def sin_poliza(origen):
            return ~Exists(Poliza.objects.filter(
                empresa_id=self.e, origen_tipo=origen, origen_id=OuterRef("pk"), poliza_reversa_de__isnull=True,
            ))

        grupos = (
            ("Factura", Factura.objects.filter(sin_poliza("Factura"), empresa_id=self.e, activo=True,
                                              estatus=Factura.FacturaStatus.EMITIDA, fecha_emision__gte=piso), "fecha_emision"),
            ("Cobro", Cobro.objects.filter(sin_poliza("Cobro"), empresa_id=self.e, activo=True,
                                          estatus=Cobro.Estatus.APLICADO, fecha_cobro__gte=piso), "fecha_cobro"),
            ("NotaCredito", NotaCredito.objects.filter(sin_poliza("NotaCredito"), factura__empresa_id=self.e,
                                                      estatus=NotaCredito.Estatus.EMITIDA, fecha_emision__gte=piso), "fecha_emision"),
        )
        filas, total = [], 0
        for origen, qs, campo_fecha in grupos:
            total += qs.count()
            filas += [f"{origen} {d.folio or f'#{d.pk}'} del {getattr(d, campo_fecha)}" for d in self._muestra(qs.order_by("pk"))]
        return _hallazgo("documentos_sin_poliza", REVISAR, (
            f"Documentos vigentes desde {parametros.fecha_inicio_contabilizacion or 'siempre'} sin póliza "
            "(contabilización encendida)"), filas[: self.muestras or None], total)

    def balanza(self):
        reporte = ReporteContableService.balanza(self.e, date(1900, 1, 1), timezone.localdate())
        cargos, abonos = Decimal(reporte["total_cargos"]), Decimal(reporte["total_abonos"])
        filas = [f"Cargos {_dinero(cargos)} · abonos {_dinero(abonos)} · diferencia {_dinero(cargos - abonos)}"]
        clientes = PlanContableService.mapa(self.e, [(ConceptoContable.CLIENTES, "")]).get((ConceptoContable.CLIENTES, ""))
        if clientes is not None:
            fila = next((c for c in reporte["cuentas"] if c["cuenta_id"] == clientes.cuenta_contable_id), None)
            contable = Decimal(fila["saldo_final"]) if fila else CERO
            con_poliza = Exists(Poliza.objects.filter(
                empresa_id=self.e, origen_tipo="Factura", origen_id=OuterRef("factura_id"), poliza_reversa_de__isnull=True,
            ))
            cxc = CERO
            for saldo, tc in (
                CuentaPorCobrar.objects.filter(con_poliza, factura__empresa_id=self.e)
                .exclude(estatus=CuentaPorCobrar.EstatusCxC.CANCELADA)
                .values_list("saldo", "factura__tipo_cambio")
            ):
                cxc += (Decimal(saldo or 0) * Decimal(tc or 1)).quantize(CERO)
            filas.append(
                f"Clientes ({clientes.cuenta_contable.codigo}) en contabilidad {_dinero(contable)} contra CxC vigentes "
                f"con póliza {_dinero(cxc)} (diferencia {_dinero(contable - cxc)}; la explican los hallazgos de "
                "arriba, CxC anteriores a la contabilización o el tipo de cambio)"
            )
        if reporte["cuadre_correcto"]:
            return _hallazgo("balanza", INFO, "Balanza de todo lo contabilizado: cuadra al centavo", filas, 0)
        return _hallazgo("balanza", CRITICO, "Balanza de todo lo contabilizado: NO cuadra", filas, 1)

    # -- CxC y cobros ---------------------------------------------------------------------------

    def cxc_saldo_distinto(self):
        qs = inconsistentes(CuentaPorCobrar.objects.filter(factura__empresa_id=self.e)).select_related("factura").order_by("pk")
        filas = [
            f"CxC #{c.pk} (factura {c.factura.folio or c.factura_id}): saldo {_dinero(c.saldo)} {c.estatus}, esperado "
            f"{_dinero(c.esperado)} {c.estatus_esperado} = total {_dinero(c.total)} - cobros {_dinero(c.aplicado)} "
            f"- notas {_dinero(c.notas)}" + (" (aplicado de más)" if c.pendiente < 0 else "")
            for c in self._muestra(qs)
        ]
        return _hallazgo("cxc_saldo_distinto", CRITICO, (
            "CxC vigentes cuyo saldo o estatus no corresponde a total - cobros aplicados - notas emitidas "
            "(regularizar con regularizar_saldos_cxc)"), filas, qs.count())

    def cxc_canceladas_con_saldo(self):
        qs = (
            CuentaPorCobrar.objects.filter(factura__empresa_id=self.e, estatus=CuentaPorCobrar.EstatusCxC.CANCELADA)
            .exclude(saldo=0).select_related("factura").order_by("pk")
        )
        total = qs.aggregate(s=Sum("saldo"))["s"]
        filas = [f"CxC #{c.pk} (factura {c.factura.folio or c.factura_id}): saldo {_dinero(c.saldo)}" for c in self._muestra(qs)]
        return _hallazgo("cxc_canceladas_con_saldo", INFO, (
            f"CxC canceladas que conservan saldo (suma {_dinero(total)}; no se cobra ni cuenta en la cartera, "
            "pero confunde en pantalla)"), filas, qs.count())

    def facturas_emitidas_sin_cxc(self):
        qs = (
            Factura.objects.filter(empresa_id=self.e, activo=True, estatus=Factura.FacturaStatus.EMITIDA)
            .exclude(Exists(CuentaPorCobrar.objects.filter(factura=OuterRef("pk")))).order_by("pk")
        )
        filas = [f"Factura {f.folio or f'#{f.pk}'} del {f.fecha_emision} por {_dinero(f.total)}" for f in self._muestra(qs)]
        return _hallazgo("facturas_emitidas_sin_cxc", REVISAR, "Facturas emitidas sin cuenta por cobrar", filas, qs.count())

    def cobros_sin_folio(self):
        qs = (
            Cobro.objects.filter(empresa_id=self.e, activo=True, estatus=Cobro.Estatus.APLICADO)
            .filter(Q(folio__isnull=True) | Q(folio="")).order_by("pk")
        )
        filas = [f"Cobro #{c.pk} del {c.fecha_cobro} por {_dinero(c.total_cobrado)}" for c in self._muestra(qs)]
        return _hallazgo("cobros_sin_folio", REVISAR, (
            "Cobros aplicados sin folio (anteriores a #644; no se les asigna uno a posteriori)"), filas, qs.count())

    def _detalles_sobre_canceladas(self):
        factura_cancelada = Q(cxc__factura__estatus=Factura.FacturaStatus.CANCELADA) | Q(cxc__factura__cfdi_cancelado=True)
        return (
            CobroDetalle.objects.filter(factura_cancelada, cobro__empresa_id=self.e, cobro__activo=True)
            .select_related("cobro", "cxc__factura").order_by("cobro_id", "pk")
        )

    def cobros_sobre_facturas_canceladas(self):
        qs = self._detalles_sobre_canceladas().filter(cobro__estatus=Cobro.Estatus.APLICADO)
        filas = [
            f"Cobro {d.cobro.folio or f'#{d.cobro_id}'} aplica {_dinero(d.importe_aplicado)} a la factura cancelada "
            f"{d.cxc.factura.folio or d.cxc.factura_id}"
            for d in self._muestra(qs)
        ]
        return _hallazgo("cobros_sobre_facturas_canceladas", CRITICO, (
            "Cobros aplicados sobre facturas canceladas (caso F-00119: Clientes queda negativo sin saldo a favor)"),
            filas, qs.count())

    def rep_vigentes_huerfanos(self):
        sobre_canceladas = self._detalles_sobre_canceladas().filter(cobro__rep_uuid__isnull=False)
        filas = [
            f"REP {d.cobro.rep_uuid} del cobro {d.cobro.folio or f'#{d.cobro_id}'} relaciona la factura cancelada "
            f"{d.cxc.factura.folio or d.cxc.factura_id}"
            for d in self._muestra(sobre_canceladas)
        ]
        de_cancelados = Cobro.objects.filter(
            empresa_id=self.e, estatus=Cobro.Estatus.CANCELADO, rep_uuid__isnull=False,
        ).exclude(pk__in=sobre_canceladas.values("cobro_id")).order_by("pk")
        filas += [f"REP {c.rep_uuid} vigente del cobro cancelado {c.folio or f'#{c.pk}'}" for c in self._muestra(de_cancelados)]
        return _hallazgo("rep_vigentes_huerfanos", CRITICO, (
            "REP vigentes ante el SAT de facturas o cobros cancelados (cancelarlos con «Cancelar REP»)"),
            filas[: self.muestras or None], sobre_canceladas.count() + de_cancelados.count())

    # -- CFDI ----------------------------------------------------------------------------------

    def notas_canceladas_con_cfdi_vigente(self):
        qs = NotaCredito.objects.filter(
            factura__empresa_id=self.e, estatus=NotaCredito.Estatus.CANCELADA, cfdi_uuid__isnull=False, cfdi_cancelado=False,
        ).order_by("pk")
        filas = [
            f"Nota {n.folio or f'#{n.pk}'} cancelada en el ERP con CFDI {n.cfdi_uuid} vigente"
            + (" (cancelación esperando al receptor)" if n.cfdi_cancelacion_solicitada else "")
            for n in self._muestra(qs)
        ]
        return _hallazgo("notas_canceladas_con_cfdi_vigente", CRITICO, (
            "Notas de crédito canceladas con su CFDI de egreso vigente (cancelarlo con POST "
            "notas-credito/{id}/cancelar/ y motivo_sat)"), filas, qs.count())

    def notas_emitidas_sin_cfdi(self):
        if not empresa_usa_facturama(self.empresa):
            return None
        qs = NotaCredito.objects.filter(
            factura__empresa_id=self.e, estatus=NotaCredito.Estatus.EMITIDA, cfdi_uuid__isnull=True,
        ).order_by("pk")
        filas = [
            f"Nota {n.folio or f'#{n.pk}'} por {_dinero(n.total)}"
            + (f": timbrado sin confirmar desde {n.cfdi_pendiente_desde or 'fecha desconocida'}" if n.cfdi_pendiente else ": sin timbrar")
            for n in self._muestra(qs)
        ]
        return _hallazgo("notas_emitidas_sin_cfdi", REVISAR, (
            "Notas de crédito emitidas (ya descontadas de la CxC) sin CFDI confirmado (conciliar-cfdi/ y, si "
            "no existe en Facturama, timbrar/ o cancelar/)"), filas, qs.count())

    def notas_folio_repetido(self):
        qs = (
            NotaCredito.objects.filter(factura__empresa_id=self.e)
            .exclude(folio__isnull=True).exclude(folio="")
            .filter(~Q(estatus=NotaCredito.Estatus.CANCELADA) | Q(cfdi_uuid__isnull=False))
            .annotate(f=Upper(Trim("folio"))).values("f").annotate(n=Count("id")).filter(n__gt=1).order_by("f")
        )
        filas = [f"Folio {g['f']}: {g['n']} notas" for g in self._muestra(qs)]
        return _hallazgo("notas_folio_repetido", REVISAR, (
            "Folios de nota de crédito repetidos (los históricos no se cambian; las nuevas ya no se repiten)"),
            filas, qs.count())

    def uuid_repetidos(self):
        documentos = {}
        fuentes = (
            ("Factura", Factura.objects.filter(empresa_id=self.e, cfdi_uuid__isnull=False).values_list("cfdi_uuid", "folio", "pk")),
            ("Nota", NotaCredito.objects.filter(factura__empresa_id=self.e, cfdi_uuid__isnull=False).values_list("cfdi_uuid", "folio", "pk")),
            ("REP", Cobro.objects.filter(empresa_id=self.e, rep_uuid__isnull=False).values_list("rep_uuid", "folio", "pk")),
        )
        for tipo, filas in fuentes:
            for uuid, folio, pk in filas:
                documentos.setdefault(uuid.strip().lower(), []).append(f"{tipo} {folio or f'#{pk}'}")
        repetidos = sorted((u, d) for u, d in documentos.items() if len(d) > 1)
        filas = [f"UUID {u}: {', '.join(d)}" for u, d in repetidos[: self.muestras or None]]
        return _hallazgo("uuid_repetidos", CRITICO, "Un mismo UUID guardado en varios documentos", filas, len(repetidos))

    def timbrados_sin_confirmar(self):
        grupos = (
            ("Factura", Factura.objects.filter(empresa_id=self.e, cfdi_pendiente=True), "cfdi_pendiente_desde"),
            ("Nota", NotaCredito.objects.filter(factura__empresa_id=self.e, cfdi_pendiente=True), "cfdi_pendiente_desde"),
            ("REP del cobro", Cobro.objects.filter(empresa_id=self.e, rep_pendiente=True), None),
        )
        filas, total = [], 0
        for tipo, qs, desde in grupos:
            total += qs.count()
            filas += [
                f"{tipo} {d.folio or f'#{d.pk}'}" + (f" desde {getattr(d, desde)}" if desde and getattr(d, desde) else "")
                for d in self._muestra(qs.order_by("pk"))
            ]
        return _hallazgo("timbrados_sin_confirmar", REVISAR, (
            "Timbrados enviados a Facturama sin respuesta confirmada (conciliar antes de volver a timbrar)"),
            filas[: self.muestras or None], total)

    def cancelaciones_sat(self):
        en_espera = Q(cfdi_cancelacion_solicitada=True) | Q(cfdi_cancelacion_en_curso_desde__isnull=False)
        grupos = (
            ("Factura", Factura.objects.filter(en_espera, empresa_id=self.e)),
            ("Nota", NotaCredito.objects.filter(en_espera, factura__empresa_id=self.e)),
            ("REP del cobro", Cobro.objects.filter(
                Q(rep_cancelacion_solicitada=True) | Q(rep_cancelacion_en_curso_desde__isnull=False), empresa_id=self.e,
            )),
        )
        filas, total = [], 0
        for tipo, qs in grupos:
            total += qs.count()
            filas += [f"{tipo} {d.folio or f'#{d.pk}'}" for d in self._muestra(qs.order_by("pk"))]
        return _hallazgo("cancelaciones_sat_en_espera", INFO, (
            "Cancelaciones ante el SAT esperando al receptor o en curso (se reintentan con el mismo motivo)"),
            filas[: self.muestras or None], total)

    def cancelaciones_a_medias(self):
        qs = Factura.objects.filter(empresa_id=self.e, cfdi_cancelado=True).exclude(
            estatus=Factura.FacturaStatus.CANCELADA
        ).order_by("pk")
        filas = [f"Factura {f.folio or f'#{f.pk}'}: CFDI cancelado ante el SAT, en el ERP sigue {f.estatus}" for f in self._muestra(qs)]
        return _hallazgo("cancelaciones_a_medias", REVISAR, (
            "Facturas con el CFDI ya cancelado y la cancelación del ERP pendiente (reintentar cancelar/)"),
            filas, qs.count())

    # -- Fase 1 CxC (1.4 y 1.9) ------------------------------------------------------------------

    @staticmethod
    def _sin(campo):
        """``campo`` vacío: ``NULL`` o ``""`` (UUID y folios)."""
        return Q(**{f"{campo}__isnull": True}) | Q(**{campo: ""})

    def facturas_emitidas_sin_cfdi(self):
        if not empresa_usa_facturama(self.empresa):
            return None
        # Las de timbrado sin confirmar ya salen en ``timbrados_sin_confirmar``.
        qs = (
            Factura.objects.filter(empresa_id=self.e, activo=True, estatus=Factura.FacturaStatus.EMITIDA,
                                   cfdi_pendiente=False)
            .filter(self._sin("cfdi_uuid")).order_by("fecha_emision", "pk")
        )
        filas = [
            f"Factura {f.folio or f'#{f.pk}'} del {f.fecha_emision} por {_dinero(f.total)}"
            for f in self._muestra(qs)
        ]
        return _hallazgo("facturas_emitidas_sin_cfdi", REVISAR, (
            "Facturas emitidas de la empresa emisora sin timbrar (ya tienen CxC y póliza; las de "
            "«registrar pendiente de cobro» salen aquí por diseño, ver D-19)"), filas, qs.count())

    def borradores_timbrados(self):
        grupos = (
            ("Factura", Factura.objects.filter(empresa_id=self.e, estatus=Factura.FacturaStatus.BORRADOR)),
            ("Nota", NotaCredito.objects.filter(factura__empresa_id=self.e, estatus=NotaCredito.Estatus.BORRADOR)),
        )
        filas, total = [], 0
        for tipo, qs in grupos:
            qs = qs.exclude(self._sin("cfdi_uuid")).order_by("pk")
            total += qs.count()
            filas += [f"{tipo} {d.folio or f'#{d.pk}'} en Borrador con CFDI {d.cfdi_uuid}" for d in self._muestra(qs)]
        return _hallazgo("borradores_timbrados", CRITICO, (
            "Borradores con CFDI vigente: el SAT ya los tiene y el ERP no tiene CxC ni póliza"),
            filas[: self.muestras or None], total)

    def cobros_ppd_sin_rep(self):
        hoy = timezone.localdate()
        ppd = CobroDetalle.objects.filter(q_factura_ppd("cxc__factura__"), cobro=OuterRef("pk"))
        qs = (
            Cobro.objects.filter(empresa_id=self.e, activo=True, estatus=Cobro.Estatus.APLICADO)
            .filter(self._sin("rep_uuid")).filter(Exists(ppd)).order_by("fecha_cobro", "pk")
        )
        filas = [
            f"Cobro {c.folio or f'#{c.pk}'} del {c.fecha_cobro} ({(hoy - c.fecha_cobro).days} días) por "
            f"{_dinero(c.total_cobrado)}" + (": REP sin confirmar" if c.rep_pendiente else "")
            for c in self._muestra(qs)
        ]
        return _hallazgo("cobros_ppd_sin_rep", REVISAR, (
            "Cobros aplicados a facturas PPD sin REP, del más antiguo al más nuevo (el plazo del SAT no "
            "se calcula aquí, ver D-04)"), filas, qs.count())

    def rep_desalineados(self):
        """Un REP numera las parcialidades y toma el saldo anterior de los cobros previos de la
        misma CxC: (a) uno previo sin REP no se reportó; (b) uno previo cancelado después del
        timbre deja al REP con un saldo anterior que ya no existe."""
        con_rep = Cobro.objects.filter(empresa_id=self.e, activo=True, estatus=Cobro.Estatus.APLICADO).exclude(
            self._sin("rep_uuid"))
        previo = Q(cobro__fecha_cobro__lt=OuterRef("fecha_cobro")) | Q(
            cobro__fecha_cobro=OuterRef("fecha_cobro"), cobro__lt=OuterRef("pk"))
        lineas_previas = CobroDetalle.objects.filter(
            q_factura_ppd("cxc__factura__"), previo, cxc_id=OuterRef("cobro_detalles__cxc_id"), cobro__activo=True)
        sin_reportar = lineas_previas.filter(cobro__estatus=Cobro.Estatus.APLICADO).filter(
            Q(cobro__rep_uuid__isnull=True) | Q(cobro__rep_uuid=""))
        cancelado_despues = lineas_previas.filter(
            cobro__estatus=Cobro.Estatus.CANCELADO, cobro__fecha_cancelacion__gt=OuterRef("rep_fecha_timbrado"))
        grupos = (
            ("con un cobro previo sin REP en la misma CxC", con_rep.filter(Exists(sin_reportar))),
            ("con un cobro previo cancelado después de timbrarlo", con_rep.filter(Exists(cancelado_despues))),
        )
        filas, total = [], 0
        for motivo, qs in grupos:
            qs = qs.distinct().order_by("fecha_cobro", "pk")
            total += qs.count()
            filas += [f"REP {c.rep_uuid} del cobro {c.folio or f'#{c.pk}'} ({c.fecha_cobro}) {motivo}" for c in self._muestra(qs)]
        return _hallazgo("rep_desalineados", REVISAR, (
            "REP cuya parcialidad o saldo anterior no corresponde a los cobros de la CxC"),
            filas[: self.muestras or None], total)

    def cxc_cliente_distinto(self):
        qs = (
            CuentaPorCobrar.objects.filter(factura__empresa_id=self.e).exclude(cliente_id=F("factura__cliente_id"))
            .select_related("factura").order_by("pk")
        )
        filas = [
            f"CxC #{c.pk} (factura {c.factura.folio or c.factura_id}): cliente {c.cliente_id}, el de la factura "
            f"{c.factura.cliente_id}"
            for c in self._muestra(qs)
        ]
        return _hallazgo("cxc_cliente_distinto", REVISAR, (
            "CxC con un cliente distinto al de su factura (se cobra, se reporta y se timbra el REP con el de la CxC)"),
            filas, qs.count())

    def bancos_saldo_vs_movimientos(self):
        vivos = ~Q(movimientos_bancarios__estatus=MovimientoBancario.Estatus.CANCELADO)
        signo = Case(
            When(vivos & Q(movimientos_bancarios__tipo_movimiento=MovimientoBancario.TipoMovimiento.ABONO),
                 then=F("movimientos_bancarios__importe")),
            When(vivos & Q(movimientos_bancarios__tipo_movimiento=MovimientoBancario.TipoMovimiento.CARGO),
                 then=-F("movimientos_bancarios__importe")),
            default=_cero(), output_field=DINERO,
        )
        qs = (
            CuentaBancaria.objects.filter(empresa_id=self.e)
            .annotate(movimientos=Coalesce(Sum(signo), _cero()))
            .exclude(saldo_actual=F("movimientos")).order_by("pk")
        )
        filas = [
            f"Cuenta {c.alias or f'#{c.pk}'}: saldo {_dinero(c.saldo_actual)}, movimientos {_dinero(c.movimientos)} "
            f"(diferencia {_dinero(Decimal(c.saldo_actual or 0) - Decimal(c.movimientos))})"
            for c in self._muestra(qs)
        ]
        return _hallazgo("bancos_saldo_vs_movimientos", REVISAR, (
            "Cuentas bancarias cuyo saldo no es la suma de sus movimientos no cancelados (posible saldo de "
            "apertura capturado sin movimiento o un movimiento que no movió el saldo)"), filas, qs.count())

    def cobros_lineas_vs_total(self):
        qs = (
            Cobro.objects.filter(empresa_id=self.e, activo=True, estatus=Cobro.Estatus.APLICADO)
            .annotate(lineas=Coalesce(Sum("cobro_detalles__importe_aplicado"), _cero()))
            .annotate(diferencia=F("total_cobrado") - F("lineas"))
            .filter(Q(diferencia__gt=Decimal("0.01")) | Q(diferencia__lt=Decimal("-0.01")))
            .order_by("fecha_cobro", "pk")
        )
        filas = [
            f"Cobro {c.folio or f'#{c.pk}'} del {c.fecha_cobro}: total {_dinero(c.total_cobrado)}, líneas "
            f"{_dinero(c.lineas)}"
            for c in self._muestra(qs)
        ]
        return _hallazgo("cobros_lineas_vs_total", CRITICO, (
            "Cobros aplicados cuyas líneas no suman su total: el banco recibió una cantidad y las CxC "
            "bajaron otra"), filas, qs.count())

    def cxc_saldo_fuera_de_rango(self):
        qs = (
            CuentaPorCobrar.objects.filter(factura__empresa_id=self.e)
            .filter(Q(saldo__lt=0) | Q(saldo__gt=F("total"))).select_related("factura").order_by("pk")
        )
        filas = [
            f"CxC #{c.pk} (factura {c.factura.folio or c.factura_id}): saldo {_dinero(c.saldo)}, total {_dinero(c.total)}"
            for c in self._muestra(qs)
        ]
        return _hallazgo("cxc_saldo_fuera_de_rango", CRITICO, (
            "CxC con saldo negativo o mayor que su total (impiden la restricción 0 ≤ saldo ≤ total)"),
            filas, qs.count())

    def cobro_lineas_invalidas(self):
        sin_importe = (
            CobroDetalle.objects.filter(cobro__empresa_id=self.e, importe_aplicado__lte=0)
            .select_related("cobro").order_by("cobro_id", "pk")
        )
        repetidas = (
            CobroDetalle.objects.filter(cobro__empresa_id=self.e).values("cobro_id", "cxc_id")
            .annotate(n=Count("id")).filter(n__gt=1).order_by("cobro_id", "cxc_id")
        )
        filas = [
            f"Cobro {d.cobro.folio or f'#{d.cobro_id}'} ({d.cobro.estatus}): línea #{d.pk} con importe "
            f"{_dinero(d.importe_aplicado)}"
            for d in self._muestra(sin_importe)
        ]
        filas += [f"Cobro #{g['cobro_id']}: la CxC #{g['cxc_id']} en {g['n']} líneas" for g in self._muestra(repetidas)]
        return _hallazgo("cobro_lineas_invalidas", CRITICO, (
            "Líneas de cobro sin importe o con la CxC repetida (impiden las restricciones importe > 0 y "
            "única por cobro y CxC)"), filas[: self.muestras or None], sin_importe.count() + repetidas.count())

    def ejecutar(self):
        revisiones = (
            self.contabilizacion, self.balanza, self.polizas_descuadradas, self.polizas_sin_renglones,
            self.renglones_sin_poliza, self.cancelados_sin_contrapoliza, self.documentos_sin_poliza,
            self.cxc_saldo_distinto, self.cxc_canceladas_con_saldo, self.facturas_emitidas_sin_cxc,
            self.cobros_sin_folio, self.cobros_sobre_facturas_canceladas, self.rep_vigentes_huerfanos,
            self.notas_canceladas_con_cfdi_vigente, self.notas_emitidas_sin_cfdi, self.notas_folio_repetido,
            self.uuid_repetidos, self.timbrados_sin_confirmar, self.cancelaciones_sat, self.cancelaciones_a_medias,
            # Fase 1 CxC (1.4 y 1.9)
            self.facturas_emitidas_sin_cfdi, self.borradores_timbrados, self.cobros_ppd_sin_rep,
            self.rep_desalineados, self.cxc_cliente_distinto, self.bancos_saldo_vs_movimientos,
            self.cobros_lineas_vs_total, self.cxc_saldo_fuera_de_rango, self.cobro_lineas_invalidas,
        )
        return [h for h in (r() for r in revisiones) if h is not None]


def renglones_sin_poliza_ni_cuenta():
    """Renglones sin póliza que tampoco tienen cuenta: no se pueden atribuir a una empresa."""
    qs = PolizaDetalle.objects.filter(poliza__isnull=True, cuenta_contable__isnull=True)
    sumas = qs.aggregate(cargos=Sum("cargo"), abonos=Sum("abono"), n=Count("id"))
    return sumas


class Command(BaseCommand):
    help = (
        "Diagnóstico de integridad de Finanzas y Contabilidad (solo lectura): pólizas, CxC, cobros, REP, "
        "notas de crédito, CFDI y configuración contable."
    )

    def add_arguments(self, parser):
        parser.add_argument("--empresa", type=int, action="append", help="id de empresa (repetible); por omisión, todas.")
        parser.add_argument("--muestras", type=int, default=20, help="Filas de ejemplo por hallazgo (0 = todas).")
        parser.add_argument("--json", action="store_true", dest="como_json", help="Salida en JSON.")

    def handle(self, *args, empresa=None, muestras=20, como_json=False, **kwargs):
        if muestras < 0:
            raise CommandError("--muestras no puede ser negativo.")
        empresas = Empresa.objects.order_by("pk")
        if empresa:
            empresas = empresas.filter(pk__in=empresa)
            if empresas.count() != len(set(empresa)):
                raise CommandError("Alguna de las empresas indicadas no existe.")
        resultado = {"generado": timezone.now().isoformat(), "empresas": []}
        with transaction.atomic():
            if connection.vendor == "postgresql":
                with connection.cursor() as cursor:
                    cursor.execute("SET TRANSACTION READ ONLY")
            for e in empresas:
                hallazgos = Diagnostico(e, muestras).ejecutar()
                resultado["empresas"].append({"id": e.pk, "codigo": e.codigo, "razon_social": e.razon_social,
                                              "hallazgos": hallazgos})
            if not empresa:
                resultado["renglones_sin_poliza_ni_cuenta"] = {
                    k: (str(v) if isinstance(v, Decimal) else v) for k, v in renglones_sin_poliza_ni_cuenta().items()
                }
            transaction.set_rollback(True)  # nada que confirmar: solo se leyó
        if como_json:
            self.stdout.write(json.dumps(resultado, ensure_ascii=False, indent=2, default=str))
        else:
            self._texto(resultado)

    def _texto(self, resultado):
        conteo = {CRITICO: 0, REVISAR: 0, INFO: 0}
        self.stdout.write(f"Diagnóstico de Finanzas (solo lectura) · {resultado['generado']}")
        for e in resultado["empresas"]:
            self.stdout.write("")
            self.stdout.write(self.style.MIGRATE_HEADING(f"Empresa {e['id']} · {e['codigo']} · {e['razon_social']}"))
            for h in e["hallazgos"]:
                if h["cantidad"] == 0 and h["clave"] not in ("contabilizacion", "balanza"):
                    continue  # sin hallazgo; contabilización y balanza se muestran siempre (estado)
                if h["cantidad"]:
                    conteo[h["nivel"]] += 1
                estilo = {CRITICO: self.style.ERROR, REVISAR: self.style.WARNING}.get(h["nivel"], str)
                self.stdout.write(estilo(f"  [{h['nivel']}] {h['titulo']}: {h['cantidad']}"))
                for fila in h["filas"]:
                    self.stdout.write(f"      {fila}")
                if h["cantidad"] > len(h["filas"]) and h["filas"]:
                    self.stdout.write(f"      … y {h['cantidad'] - len(h['filas'])} más (--muestras 0 para verlos todos)")
        huerfanos = resultado.get("renglones_sin_poliza_ni_cuenta")
        if huerfanos and huerfanos["n"]:
            self.stdout.write("")
            self.stdout.write(self.style.WARNING(
                f"[{REVISAR}] Renglones sin póliza ni cuenta (sin empresa): {huerfanos['n']} · cargos "
                f"{huerfanos['cargos']} · abonos {huerfanos['abonos']}"
            ))
            conteo[REVISAR] += 1
        self.stdout.write("")
        self.stdout.write(
            f"Resumen: {conteo[CRITICO]} hallazgos críticos, {conteo[REVISAR]} por revisar. No se modificó nada."
        )

from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from django.db.models import Sum, Q, Count
from django.utils import timezone

from finanzas.models import (
    AlertaMora,
    Banco,
    Cobro,
    CuentaBancaria,
    CuentaPorCobrar,
    CuentaPorPagar,
    Pago,
)


def _quantize(v):
    return (Decimal("0") if v is None else Decimal(str(v))).quantize(Decimal("0.01"))


def _de_la_empresa(qs, empresa, *campos, q=None):
    """``qs`` acotado a ``empresa`` por cualquiera de ``campos`` (por omisión
    ``empresa``), o por ``q(empresa)`` si se da; sin empresa, ``qs.none()``: nunca el
    de todas las empresas (EC-849). Toda consulta del dashboard pasa por aquí."""
    if not empresa:
        return qs.none()
    if q is not None:
        return qs.filter(q(empresa))
    campos = campos or ("empresa",)
    condicion = Q()
    for campo in campos:
        condicion |= Q(**{campo: empresa})
    qs = qs.filter(condicion)
    # Los caminos son FK (uno a uno por fila): el ``OR`` no repite filas y no hace
    # falta ``distinct()``, que impedía juntar los totales en una sola consulta.
    return qs


def _totales(qs, **sumas):
    """Varios ``Count``/``Sum`` con su propio ``filter`` en una sola consulta.
    ``sumas``: ``{nombre: (campo o None para contar, Q o None)}``."""
    return qs.aggregate(**{
        nombre: (Count("id", filter=cond) if campo is None else Sum(campo, filter=cond))
        for nombre, (campo, cond) in sumas.items()
    })


class DashboardFinancieroService:
    @staticmethod
    def obtener_resumen(*, empresa, fecha_inicio=None, fecha_fin=None, moneda_id=None):
        """Resumen financiero de ``empresa``. Sin empresa (``None``) devuelve la misma
        forma con todo en cero y listas vacías (EC-849), nunca el de todas las empresas:
        cada consulta queda en ``.none()`` y no toca la base."""
        hoy = timezone.localdate()
        if fecha_inicio is None:
            fecha_inicio = hoy.replace(day=1)
        if fecha_fin is None:
            fecha_fin = hoy
        dentro_7 = hoy + timedelta(days=7)

        cxc_qs = CuentaPorCobrar.objects.exclude(
            estatus__in=[CuentaPorCobrar.EstatusCxC.CANCELADA]
        )
        # La regla de la lista de CxC (``q_de_la_empresa``, EC-846): la CxC es de su
        # empresa; la de su factura solo cuenta si la CxC no tiene (datos antiguos). Antes
        # el ``OR`` con ``factura__empresa`` contaba también CxC de otra empresa cuya
        # factura era de esta (montos y cliente ajenos en ``top_clientes``) y, al poner
        # una condición en cada tabla, obligaba a recorrer las CxC de todas las empresas
        # en vez de usar el índice de ``empresa`` (EC-1025).
        cxc_qs = _de_la_empresa(cxc_qs, empresa, q=CuentaPorCobrar.q_de_la_empresa)
        if moneda_id is not None:
            cxc_qs = cxc_qs.filter(factura__moneda_id=moneda_id)

        vencida = Q(saldo__gt=0, fecha_vencimiento__isnull=False, fecha_vencimiento__lt=hoy)
        por_vencer = Q(
            saldo__gt=0, fecha_vencimiento__isnull=False, fecha_vencimiento__gte=hoy, fecha_vencimiento__lte=dentro_7,
        )
        t = _totales(
            cxc_qs, n=(None, None), saldo_t=("saldo", None), n_venc=(None, vencida), m_venc=("saldo", vencida),
            n_xv=(None, por_vencer), m_xv=("saldo", por_vencer),
        )
        total_cxc = t["n"]
        saldo_total_cxc = _quantize(t["saldo_t"] or 0)
        cantidad_cxc_vencida = t["n_venc"]
        monto_cxc_vencida = _quantize(t["m_venc"] or 0)
        cantidad_cxc_por_vencer = t["n_xv"]
        monto_cxc_por_vencer = _quantize(t["m_xv"] or 0)

        cxp_qs = CuentaPorPagar.objects.exclude(
            estatus__in=[CuentaPorPagar.EstatusCxP.CANCELADA]
        )
        cxp_qs = _de_la_empresa(cxp_qs, empresa)
        if moneda_id is not None:
            cxp_qs = cxp_qs.filter(factura_proveedor__moneda_id=moneda_id)

        t = _totales(cxp_qs, n=(None, None), saldo_t=("saldo", None), n_venc=(None, vencida), m_venc=("saldo", vencida))
        total_cxp = t["n"]
        saldo_total_cxp = _quantize(t["saldo_t"] or 0)
        cantidad_cxp_vencida = t["n_venc"]
        monto_cxp_vencida = _quantize(t["m_venc"] or 0)

        cobros_periodo = Cobro.objects.filter(
            fecha_cobro__gte=fecha_inicio,
            fecha_cobro__lte=fecha_fin,
            estatus=Cobro.Estatus.APLICADO,
        )
        cobros_periodo = _de_la_empresa(cobros_periodo, empresa)
        if moneda_id is not None:
            cobros_periodo = cobros_periodo.filter(Cobro.q_moneda(moneda_id))  # #1552, como cobros/resumen/
        t = _totales(cobros_periodo, s=("total_cobrado", None), n=(None, None))
        total_cobros, cantidad_cobros = _quantize(t["s"] or 0), t["n"]

        pagos_periodo = Pago.objects.filter(
            fecha_pago__gte=fecha_inicio,
            fecha_pago__lte=fecha_fin,
            estatus=Pago.Estatus.APLICADO,
        )
        pagos_periodo = _de_la_empresa(pagos_periodo, empresa)
        if moneda_id is not None:
            pagos_periodo = pagos_periodo.filter(cuenta_bancaria__moneda_id=moneda_id)
        t = _totales(pagos_periodo, s=("total_pagado", None), n=(None, None))
        total_pagos, cantidad_pagos = _quantize(t["s"] or 0), t["n"]

        cobros_por_dia = defaultdict(lambda: Decimal("0.00"))
        for c in cobros_periodo.values("fecha_cobro").annotate(s=Sum("total_cobrado")):
            cobros_por_dia[str(c["fecha_cobro"])] += _quantize(c["s"])
        pagos_por_dia = defaultdict(lambda: Decimal("0.00"))
        for p in pagos_periodo.values("fecha_pago").annotate(s=Sum("total_pagado")):
            pagos_por_dia[str(p["fecha_pago"])] += _quantize(p["s"])

        cuentas_qs = CuentaBancaria.objects.filter(activo=True)
        cuentas_qs = _de_la_empresa(cuentas_qs, empresa)
        if moneda_id is not None:
            cuentas_qs = cuentas_qs.filter(moneda_id=moneda_id)
        cuentas = list(
            cuentas_qs.select_related("banco", "moneda")
            .order_by("banco__nombre", "alias")
            .all()
        )
        saldos_por_moneda = defaultdict(lambda: Decimal("0.00"))
        lista_cuentas = []
        for cta in cuentas:
            cod = getattr(cta.moneda, "codigo_iso", "XXX") or "XXX"
            saldos_por_moneda[cod] += _quantize(cta.saldo_actual)
            lista_cuentas.append(
                {
                    "id": cta.pk,
                    "alias": cta.alias,
                    "numero_cuenta": cta.numero_cuenta,
                    "clabe": cta.clabe,
                    "banco": getattr(cta.banco, "nombre", None),
                    "moneda": cod,
                    "saldo_actual": str(_quantize(cta.saldo_actual)),
                }
            )
        saldos_por_moneda_out = {k: str(v.quantize(Decimal("0.01"))) for k, v in saldos_por_moneda.items()}

        top_clientes = []
        tcs = (
            cxc_qs.filter(saldo__gt=0)
            .values("cliente_id", "cliente__nombre")
            .annotate(saldo=Sum("saldo"), cantidad=Count("id"))
            .order_by("-saldo")[:5]
        )
        for r in tcs:
            top_clientes.append(
                {
                    "cliente_id": r["cliente_id"],
                    "cliente_nombre": r["cliente__nombre"],
                    "saldo": str(_quantize(r["saldo"])),
                    "cantidad": r["cantidad"],
                }
            )

        top_proveedores = []
        tps = (
            cxp_qs.filter(saldo__gt=0)
            .values("proveedor_id", "proveedor__nombre")
            .annotate(saldo=Sum("saldo"), cantidad=Count("id"))
            .order_by("-saldo")[:5]
        )
        for r in tps:
            top_proveedores.append(
                {
                    "proveedor_id": r["proveedor_id"],
                    "proveedor_nombre": r["proveedor__nombre"],
                    "saldo": str(_quantize(r["saldo"])),
                    "cantidad": r["cantidad"],
                }
            )

        alertas_qs = AlertaMora.objects.all()
        alertas_qs = _de_la_empresa(alertas_qs, empresa)
        alertas_stats = _totales(
            alertas_qs,
            total=(None, None),
            leve=(None, Q(nivel=AlertaMora.Nivel.LEVE)),
            moderada=(None, Q(nivel=AlertaMora.Nivel.MODERADA)),
            grave=(None, Q(nivel=AlertaMora.Nivel.GRAVE)),
            critica=(None, Q(nivel=AlertaMora.Nivel.CRITICA)),
        )

        return {
            "periodo": {
                "fecha_inicio": fecha_inicio,
                "fecha_fin": fecha_fin,
            },
            "cuentas_por_cobrar": {
                "total_documentos": total_cxc,
                "saldo_total": str(saldo_total_cxc),
                "vencida": {
                    "cantidad": cantidad_cxc_vencida,
                    "monto": str(monto_cxc_vencida),
                },
                "por_vencer_7_dias": {
                    "cantidad": cantidad_cxc_por_vencer,
                    "monto": str(monto_cxc_por_vencer),
                },
                "top_clientes": top_clientes,
            },
            "cuentas_por_pagar": {
                "total_documentos": total_cxp,
                "saldo_total": str(saldo_total_cxp),
                "vencida": {
                    "cantidad": cantidad_cxp_vencida,
                    "monto": str(monto_cxp_vencida),
                },
                "top_proveedores": top_proveedores,
            },
            "cobros_periodo": {
                "cantidad": cantidad_cobros,
                "monto_total": str(total_cobros),
                "por_dia": {k: str(v) for k, v in cobros_por_dia.items()},
            },
            "pagos_periodo": {
                "cantidad": cantidad_pagos,
                "monto_total": str(total_pagos),
                "por_dia": {k: str(v) for k, v in pagos_por_dia.items()},
            },
            "bancos": {
                "saldos_por_moneda": saldos_por_moneda_out,
                "cuentas": lista_cuentas,
            },
            "alertas_mora": alertas_stats,
        }

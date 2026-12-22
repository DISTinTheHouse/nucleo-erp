"""Qué recepción se puede facturar al proveedor (#1659) y cuánto de cada partida.

Una recepción cancelada no se factura. Mientras está en Calidad (borrador / en
calidad) sí, como hasta ahora: la factura suele llegar con la mercancía. Una vez
que Calidad la revisó, solo si aprobó algo: recibido − rechazado (sin inspecciones
anuladas) mayor a 0, la misma cuenta que el progreso de la OC y el stock digital.

Cada partida de recepción se factura hasta lo recibido, sumando las facturas vivas
(``validar_alta_contra_recepcion``): el tope que el front ya pintaba y que el backend
no imponía (una recepción de 15 piezas ya facturada aceptaba otra factura de 20).
"""
from collections import defaultdict
from decimal import Decimal

from django.db.models import Sum
from rest_framework.exceptions import ValidationError

from compras.models import CalidadInspeccion, CalidadInspeccionDetalle, Recepcion, RecepcionDetalle
from finanzas.models import FacturaProveedor, FacturaProveedorDetalle
from nucleo.errores import errores_por_renglon

ESTATUS_EN_CALIDAD = (Recepcion.EstatusRecepcion.BORRADOR, Recepcion.EstatusRecepcion.EN_CALIDAD)

MENSAJE_CANCELADA = "La recepción está cancelada; no se puede facturar."
MENSAJE_SIN_APROBADO = "Calidad no aprobó ninguna pieza de esta recepción; no hay nada por facturar."


def piezas_aprobadas(recepcion):
    """Recibido − rechazado por Calidad de la recepción, en dos consultas por FK indexada."""
    recibido = RecepcionDetalle.objects.filter(recepcion=recepcion).aggregate(t=Sum("cantidad_recibida"))["t"]
    rechazado = (
        CalidadInspeccionDetalle.objects.filter(recepcion_detalle__recepcion=recepcion)
        .exclude(calidad_inspeccion__estado=CalidadInspeccion.ESTADO_ANULADA)
        .aggregate(t=Sum("cantidad_rechazada"))["t"]
    )
    return Decimal(str(recibido or 0)) - Decimal(str(rechazado or 0))


def error_recepcion_no_facturable(recepcion):
    """Mensaje de error si la recepción no se puede facturar; ``None`` si sí."""
    if recepcion.estatus == Recepcion.EstatusRecepcion.CANCELADA or not recepcion.activo:
        return MENSAJE_CANCELADA
    if recepcion.estatus in ESTATUS_EN_CALIDAD:
        return None
    if piezas_aprobadas(recepcion) <= 0:
        return MENSAJE_SIN_APROBADO
    return None


def _cantidad(valor):
    """``Decimal`` sin ceros de sobra: ``15.0000`` → ``15``, ``2.50`` → ``2.5``."""
    return f"{Decimal(valor or 0).normalize():f}"


def facturas_vivas():
    """Facturas de proveedor que respaldan mercancía: ni canceladas ni dadas de baja.
    El borrador cuenta: es un documento vivo que se registra en cualquier momento."""
    return FacturaProveedor.objects.filter(activo=True).exclude(
        estatus=FacturaProveedor.FacturaProveedorStatus.CANCELADA
    )


def facturado_por_partida(recepcion_detalle_ids):
    """Lo ya facturado de cada partida de recepción en facturas vivas, de maquila
    incluidas: una consulta agrupada por la FK indexada."""
    filas = (
        FacturaProveedorDetalle.objects.filter(
            recepcion_detalle_id__in=recepcion_detalle_ids, factura_proveedor__in=facturas_vivas()
        )
        .order_by()
        .values("recepcion_detalle_id")
        .annotate(total=Sum("cantidad"))
    )
    return {f["recepcion_detalle_id"]: f["total"] or Decimal("0") for f in filas}


def error_folio_repetido(recepcion_id, folio, excluir_pk=None):
    """Mensaje si otra factura viva de la recepción ya tiene ``folio`` (sin distinguir
    mayúsculas); ``None`` si no. Una factura cancelada libera su folio. Es por recepción
    y no por proveedor: un mismo CFDI puede amparar dos entregas, una factura por cada
    recepción."""
    folio = (folio or "").strip()
    if not folio:
        return None
    otras = facturas_vivas().filter(recepcion_id=recepcion_id, folio__iexact=folio)
    if excluir_pk is not None:
        otras = otras.exclude(pk=excluir_pk)
    if otras.exists():
        return f"La recepción ya tiene una factura vigente con el folio {folio}."
    return None


def validar_alta_contra_recepcion(recepcion, folio, lineas):
    """En la transacción del alta, antes de guardar: bloquea la recepción y valida contra
    lo que ya está confirmado.

    - El candado forma en fila a dos altas de la misma recepción (dos sesiones, o un
      reintento tras un timeout): la segunda espera a que la primera confirme y, en READ
      COMMITTED, cada consulta posterior ya ve lo que la primera facturó.
    - Con la fila bloqueada se repite ``error_recepcion_no_facturable``: una cancelación
      confirmada entre la validación del serializer y este punto ya no pasa.
    - ``folio``: no se repite entre las facturas vivas de la recepción.
    - ``lineas`` (los renglones validados): cantidad mayor a 0 y, por partida de recepción,
      lo facturado en facturas vivas más lo de esta factura no pasa de lo recibido.

    Error de renglón con la forma de DRF 3.18 (``{"factura_proveedor_detalles": {i: ...}}``).
    """
    bloqueada = Recepcion.objects.select_for_update().get(pk=recepcion.pk)
    error = error_recepcion_no_facturable(bloqueada)
    if error:
        raise ValidationError({"recepcion": [error]})
    error = error_folio_repetido(bloqueada.pk, folio)
    if error:
        raise ValidationError({"folio": [error]})

    ids = {linea["recepcion_detalle"].pk for linea in lineas if linea.get("recepcion_detalle") is not None}
    recibido = dict(RecepcionDetalle.objects.filter(pk__in=ids).values_list("pk", "cantidad_recibida"))
    previo = facturado_por_partida(ids)
    en_esta_factura = defaultdict(Decimal)
    errores = {}
    for i, linea in enumerate(lineas):
        cantidad = linea.get("cantidad")
        if cantidad is None or cantidad <= 0:
            errores[i] = {"cantidad": "La cantidad debe ser mayor a 0."}
            continue
        partida = linea.get("recepcion_detalle")
        if partida is None:
            continue
        rec = recibido.get(partida.pk) or Decimal("0")
        ya = previo.get(partida.pk, Decimal("0"))
        antes = en_esta_factura[partida.pk]  # renglones anteriores de esta factura, misma partida
        en_esta_factura[partida.pk] += cantidad
        if ya + antes + cantidad <= rec:
            continue
        disponible = _cantidad(max(rec - ya - antes, Decimal("0")))
        if antes:
            errores[i] = {"cantidad": (
                f"Solo quedan {disponible} por facturar (recibido {_cantidad(rec)}, ya facturado "
                f"{_cantidad(ya)}, en otros renglones de esta factura {_cantidad(antes)})."
            )}
        elif ya:
            errores[i] = {"cantidad": (
                f"Solo quedan {disponible} por facturar (recibido {_cantidad(rec)}, ya facturado {_cantidad(ya)})."
            )}
        else:
            errores[i] = {"cantidad": f"No puede exceder lo recibido ({_cantidad(rec)})."}
    if errores:
        raise ValidationError({"factura_proveedor_detalles": errores_por_renglon(errores)})

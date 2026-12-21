"""Cancelación de órdenes de producción con rastro completo.

- OP: al cancelarla se devuelve al almacén lo que consumió (neto de recálculos),
  al mismo costo con que salió, y se bloquea si tiene recepciones o SM vivas.
- OB/OR/OCM: ``cancelar/`` con motivo; no mueven inventario.

El motivo, quién y cuándo quedan en la orden (``motivo_cancelacion``,
``cancelado_por``, ``fecha_cancelacion``), en ``AuditoriaEvento`` y, por la
señal del cambio de estatus, en la bitácora de documentos.
"""
from collections import defaultdict
from nucleo.motivo import exigir_largo_motivo
from decimal import Decimal

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from auditoria.models import AuditoriaEvento
from inventarios.models import Existencia, MovimientoInventario, MovimientoInventarioDetalle, TipoMovimiento
from inventarios.services import costeo
from nucleo.middleware import ip_auditoria
from produccion.models import (
    ConsumoProduccion, ConsumoProduccionDetalle, OrdenesBordado, OrdenesCorteManga, OrdenesReflejante,
    SalidaMaquila,
)
from produccion.services.orden_produccion_service import OrdenProduccionService

CERO = Decimal("0")


def motivo_de(data):
    motivo = data.get("motivo") if hasattr(data, "get") else None
    if not isinstance(motivo, str) or not motivo.strip():
        raise ValidationError({"motivo": "Indica el motivo de la cancelación."})
    return exigir_largo_motivo(motivo.strip())


def _meta(request):
    if request is None:
        return None, None
    return ip_auditoria(request), request.META.get("HTTP_USER_AGENT")


def _usuario(user):
    return user if getattr(user, "pk", None) else None


def sellar(orden, user, motivo):
    """Campos de cancelación de la orden (los guarda quien llama)."""
    orden.motivo_cancelacion = motivo
    orden.fecha_cancelacion = timezone.now()
    orden.cancelado_por = _usuario(user)
    return ["motivo_cancelacion", "fecha_cancelacion", "cancelado_por"]


# --------------------------------------------------------------------- OP

def exigir_op_cancelable(op):
    """Lo que cuelga de la OP y ya existe en el mundo bloquea: primero se cancela."""
    from compras.models import Recepcion

    rec = (
        Recepcion.objects.filter(op=op, activo=True)
        .exclude(estatus=Recepcion.EstatusRecepcion.CANCELADA)
        .values_list("folio", flat=True).first()
    )
    if rec is not None:
        raise ValidationError({"recepciones": (
            f"La OP tiene la recepción {rec or ''} de producto terminado: cancélala primero en WMS."
        ).replace("  ", " ")})
    sm = SalidaMaquila.objects.filter(op=op, estatus__in=(SalidaMaquila.Estatus.ENVIADA, SalidaMaquila.Estatus.RECIBIDA)).values_list("folio", "estatus").first()
    if sm is not None:
        raise ValidationError({"salidas_maquila": f"La OP tiene la salida a maquila {sm[0]} {'recibida' if sm[1] == SalidaMaquila.Estatus.RECIBIDA else 'enviada'}: cancélala primero."})


def _compensar_negativos(neto, salidas):
    """Deja en ``neto`` solo lo que el material tiene tomado en total (#1940).

    Una OP recalculada a la baja antes de #1940 pudo regresar a una existencia más de
    lo que tomó de ella: su saldo es negativo y el de las demás suma de más. Ese
    exceso se resta de los saldos positivos del mismo material, de la última salida a
    la primera (lo regresado cuenta contra lo último que salió). ``salidas``: las
    llaves de ``neto`` en el orden en que salieron, una por renglón con su cantidad.
    Regresa los ``producto_id`` compensados; sin saldos negativos no cambia nada."""
    exceso = defaultdict(lambda: CERO)
    for llave, fila in neto.items():
        if fila[0] < 0:
            exceso[llave[0]] -= fila[0]
    if not exceso:
        return set()
    for llave, cantidad in reversed(salidas):
        resta = min(exceso.get(llave[0], CERO), cantidad, max(neto[llave][0], CERO))
        if resta > 0:
            neto[llave][0] -= resta
            exceso[llave[0]] -= resta
    return set(exceso)


def devolver_consumo_op(op, user, motivo, request=None):
    """ENTRADA que regresa lo consumido neto por la OP (consumo inicial menos lo
    devuelto en recálculos) a la misma existencia (almacén/ubicación), al costo
    promedio con que salió. Nunca más de lo neto del material, aunque un recálculo
    viejo haya regresado de más a una existencia (``_compensar_negativos``). Deja
    ``ConsumoProduccion`` negativo para que el consumo de la OP quede en cero y el
    evento de inventario para los reportes. Regresa los renglones devueltos."""
    detalles = (
        MovimientoInventarioDetalle.objects.filter(
            movimiento_inventario__op=op,
            movimiento_inventario__recepcion__isnull=True,
            movimiento_inventario__transferencia__isnull=True,
            movimiento_inventario__tipo_movimiento__in=[TipoMovimiento.SALIDA, TipoMovimiento.ENTRADA],
        )
        .order_by("id")
        .values(
            "movimiento_inventario__tipo_movimiento", "producto_id", "producto_variante_id",
            "variante_produccion_id", "almacen_id", "ubicacion_origen_id", "ubicacion_destino_id",
            "ubicacion_origen__almacen_id", "ubicacion_destino__almacen_id",
            "cantidad", "costo_unitario",
        )
    )
    neto = defaultdict(lambda: [CERO, CERO, CERO, CERO])  # neta, Σ costo×salida, Σ salida con costo, Σ sin costo
    salidas_op = []
    for d in detalles:
        salida = d["movimiento_inventario__tipo_movimiento"] == TipoMovimiento.SALIDA
        ubic = d["ubicacion_origen_id"] if salida else d["ubicacion_destino_id"]
        # Los movimientos anteriores a EC-821 no traen almacén: es el de su ubicación.
        almacen = d["almacen_id"] or d["ubicacion_origen__almacen_id" if salida else "ubicacion_destino__almacen_id"]
        llave = (d["producto_id"], d["producto_variante_id"], d["variante_produccion_id"], almacen, ubic)
        cant = Decimal(str(d["cantidad"] or 0))
        fila = neto[llave]
        if salida:
            fila[0] += cant
            costo = Decimal(str(d["costo_unitario"] or 0))
            fila[1] += cant * costo
            fila[2 if costo else 3] += cant
            salidas_op.append((llave, cant))
        else:
            fila[0] -= cant
    compensados = _compensar_negativos(neto, salidas_op)
    renglones = [(k, v) for k, v in neto.items() if v[0] > 0 and k[3]]
    if not renglones:
        return []

    # Todas bloqueadas por id antes de mover la primera, como el alta y el recálculo.
    existencias = {}
    for fila in OrdenProduccionService._bloquear_existencias(
        Q(producto_id__in={k[0] for k, _ in renglones}, almacen_id__in={k[3] for k, _ in renglones})
    ):
        existencias.setdefault(
            (fila.producto_id, fila.producto_variante_id, fila.variante_produccion_id, fila.almacen_id, fila.ubicacion_id),
            fila)

    entradas = []
    for (prod, var, vp, alm, ubic), (cant, importe, con_costo, sin_costo) in sorted(renglones, key=lambda r: tuple(x or 0 for x in r[0])):
        ex = existencias.get((prod, var, vp, alm, ubic))
        if ex is None:
            ex = Existencia(producto_id=prod, producto_variante_id=var, variante_produccion_id=vp,
                            almacen_id=alm, ubicacion_id=ubic, stock=0, cantidad=CERO)
        antes = Decimal(str(ex.cantidad or 0))
        ex.cantidad = antes + cant
        ex.stock = max(int(ex.cantidad), 0)
        ex.save()
        # Lo que salió sin costo (antes del costeo) regresa sin valor, en su propio
        # renglón: promediarlo con lo costeado bajaría el costo del material. Es lo
        # primero que salió, así que es lo último que un recálculo ya regresó.
        sin_valor = min(cant, sin_costo)
        for parte, costo in ((cant - sin_valor, importe / con_costo if con_costo else None), (sin_valor, None)):
            if parte <= 0:
                continue
            entradas.append((MovimientoInventarioDetalle(
                producto_id=prod, producto_variante_id=var, variante_produccion_id=vp, almacen_id=alm,
                ubicacion_destino_id=ubic, cantidad=parte, costo_unitario=CERO,
                cantidad_antes=antes, cantidad_despues=antes + parte,
            ), costo))
            antes += parte

    mov = MovimientoInventario.objects.create(
        empresa_id=op.empresa_id, sucursal_id=op.sucursal_id, pedido_id=op.pedido_id, op=op,
        tipo_movimiento=TipoMovimiento.ENTRADA, usuario=_usuario(user),
        observaciones=f"Devolución de consumo por cancelación de OP {op.folio_op}: {motivo}"[:150],
    )
    for d, _ in entradas:
        d.movimiento_inventario = mov
    MovimientoInventarioDetalle.objects.bulk_create([d for d, _ in entradas])
    costeo.costear(op.empresa_id, [(d, d.cantidad, c) for d, c in entradas], costeo.Origen.CONSUMO_OP)

    # La devolución se registra en el renglón de consumo de donde salió, por
    # material y color (#1936): a cada color le toca lo que regresa a su variante
    # hasta su consumo neto; el resto, al renglón sin color del material.
    devuelto = defaultdict(lambda: CERO)  # (producto, variante) -> regresado a esa existencia
    for d, _ in entradas:
        devuelto[(d.producto_id, d.producto_variante_id)] += d.cantidad
    por_material = defaultdict(lambda: CERO)
    for d, _ in entradas:
        por_material[(d.producto_id, None)] -= d.cantidad
    for prod, var, neto in (
        ConsumoProduccionDetalle.objects.filter(
            consumo_produccion__op=op, producto_variante__isnull=False,
            producto_id__in={p for p, _v in devuelto},
        ).values("producto_id", "producto_variante_id").annotate(t=Sum("cantidad"))
        .values_list("producto_id", "producto_variante_id", "t")
    ):
        # Compensado, lo del color pudo regresar por otra existencia del material.
        tope = -por_material[(prod, None)] if prod in compensados else devuelto[(prod, var)]
        del_color = min(max(Decimal(str(neto or 0)), CERO), tope)
        if del_color > 0:
            por_material[(prod, var)] -= del_color
            por_material[(prod, None)] += del_color
    consumo = ConsumoProduccion.objects.create(op=op)
    ConsumoProduccionDetalle.objects.bulk_create([
        ConsumoProduccionDetalle(consumo_produccion=consumo, producto_id=p, producto_variante_id=v, cantidad=c)
        for (p, v), c in sorted(por_material.items(), key=lambda r: (r[0][0], r[0][1] or 0))
        if c != 0
    ])

    items = [
        {
            "producto_id": d.producto_id, "producto_variante_id": d.producto_variante_id,
            "variante_produccion_id": d.variante_produccion_id, "almacen_id": d.almacen_id,
            "ubicacion_id": d.ubicacion_destino_id, "cantidad_before": str(d.cantidad_antes),
            "cantidad_after": str(d.cantidad_despues), "delta": str(d.cantidad),
        }
        for d, _ in entradas
    ]
    ip, ua = _meta(request)
    AuditoriaEvento.objects.create(
        empresa_id=op.empresa_id, usuario=_usuario(user), modulo="inventarios", accion="ENTRADA",
        tabla="existencias", id_registro=str(op.op_id),
        antes_json={"items": items, "op_id": op.op_id, "folio_op": op.folio_op},
        despues_json={
            "empresa_id": op.empresa_id, "sucursal_id": op.sucursal_id, "op_id": op.op_id,
            "folio_op": op.folio_op, "cancelacion_op": True, "motivo": motivo,
            "movimiento_inventario_id": mov.pk, "items": items,
        },
        ip=ip, user_agent=ua,
    )
    return items


# ------------------------------------------------------------ OB / OR / OCM

ORDENES_SERVICIO = {
    "bordado": (OrdenesBordado, "estatus_bordado", OrdenesBordado.EstatusBordado.CANCELADO_LEGACY,
                {OrdenesBordado.EstatusBordado.FINALIZADO}, "folio_bordado", "D-PRODUCCION-OB", "ob"),
    "reflejante": (OrdenesReflejante, "estatus_reflejante", OrdenesReflejante.EstatusReflejante.CANCELADO,
                   {OrdenesReflejante.EstatusReflejante.COMPLETADO}, "folio_reflejante", "D-PRODUCCION-OR", "orden_r"),
    "corte_manga": (OrdenesCorteManga, "estatus_corte", OrdenesCorteManga.EstatusCorte.CANCELADO,
                    {OrdenesCorteManga.EstatusCorte.COMPLETADO}, "folio_ocm", "D-PRODUCCION-CM", None),
}


def estatus_cancelado(tipo):
    return ORDENES_SERVICIO[tipo][2]


@transaction.atomic
def cancelar_orden_servicio(tipo, orden, user, motivo, request=None):
    modelo, campo, cancelado, cerrados, folio, permiso, fk_sm = ORDENES_SERVICIO[tipo]
    if not user.tiene_permiso(permiso):
        raise PermissionDenied(f"No tienes permiso para cancelar ({permiso}).")
    orden = modelo.objects.select_for_update().get(pk=orden.pk)
    actual = getattr(orden, campo)
    if actual == cancelado:
        raise ValidationError({campo: "La orden ya está cancelada."})
    if not orden.activo:
        raise ValidationError({campo: "La orden está dada de baja."})
    if actual in cerrados:
        raise ValidationError({campo: "La orden ya está terminada; no se cancela."})
    if fk_sm:
        sm = SalidaMaquila.objects.filter(**{fk_sm: orden}, estatus__in=(
            SalidaMaquila.Estatus.ENVIADA, SalidaMaquila.Estatus.RECIBIDA)).values_list("folio", "estatus").first()
        if sm is not None:
            raise ValidationError({"salidas_maquila": f"La orden tiene la salida a maquila {sm[0]} {'recibida' if sm[1] == SalidaMaquila.Estatus.RECIBIDA else 'enviada'}: cancélala primero."})
    setattr(orden, campo, cancelado)
    orden.save(update_fields=[campo, *sellar(orden, user, motivo)])
    ip, ua = _meta(request)
    AuditoriaEvento.objects.create(
        empresa_id=orden.empresa_id, usuario=_usuario(user), modulo="produccion", accion="CANCELAR",
        tabla=modelo._meta.db_table, id_registro=str(orden.pk),
        antes_json={campo: int(actual), "folio": getattr(orden, folio)},
        despues_json={campo: int(cancelado), "folio": getattr(orden, folio), "motivo": motivo},
        ip=ip, user_agent=ua,
    )
    return orden


def auditar_baja(request, modelo_tabla, empresa_id, registro_id, antes):
    """DELETE (baja lógica) de órdenes y avances: quién, cuándo y qué."""
    ip, ua = _meta(request)
    AuditoriaEvento.objects.create(
        empresa_id=empresa_id, usuario=_usuario(request.user), modulo="produccion", accion="BAJA",
        tabla=modelo_tabla, id_registro=str(registro_id), antes_json=antes,
        despues_json={"activo": False, "motivo": (request.data.get("motivo") if hasattr(request.data, "get") else None)
                      or request.query_params.get("motivo") or None},
        ip=ip, user_agent=ua,
    )

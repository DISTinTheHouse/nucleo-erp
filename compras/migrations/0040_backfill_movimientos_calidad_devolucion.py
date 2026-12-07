"""EC-1040: llena ``CalidadInspeccion.movimiento_inventario`` y
``DevolucionProveedor.movimiento_cancelacion`` de los registros existentes.

Devoluciones canceladas: el ``movimiento_inventario_id`` de su evento de auditoría
``compras/CANCELAR``. Las aplicadas quedan en null.

Inspecciones: candidatas = ENTRADA de su recepción menos las cancelaciones de
devolución y menos las de delta 0 con foto completa (``cantidad_antes`` y
``cantidad_despues`` no nulos e iguales en todos sus renglones). El evento
``inventarios/ENTRADA`` del alta de calidad (lleva ``calidad_inspeccion_id``) solo
existe si se aprobó algo: con evento debe quedar exactamente 1 candidata (y, si el
evento trae ``movimiento_inventario_id``, debe ser esa); sin evento, 0 (queda null).
Las anuladas reciben su ENTRADA original (``revertir/`` las rechaza antes).

Cualquier caso que no cuadre hace fallar la migración con los ids: nunca se deja
null en silencio. Solo lee columnas que ya existían antes de 0039 (``values``).
"""
from collections import defaultdict

from django.db import migrations


class BackfillError(Exception):
    pass


def _entero(valor):
    try:
        return int(valor)
    except (TypeError, ValueError):
        return None


def calcular(apps):
    """``({inspeccion_id: movimiento_id | None}, {devolucion_id: movimiento_id | None})``.

    Lanza ``BackfillError`` con todos los problemas encontrados."""
    CalidadInspeccion = apps.get_model("compras", "CalidadInspeccion")
    DevolucionProveedor = apps.get_model("compras", "DevolucionProveedor")
    AuditoriaEvento = apps.get_model("auditoria", "AuditoriaEvento")
    MovimientoInventario = apps.get_model("inventarios", "MovimientoInventario")
    MovimientoInventarioDetalle = apps.get_model("inventarios", "MovimientoInventarioDetalle")
    errores = []

    # --- devoluciones ---------------------------------------------------------
    eventos_cancelar = defaultdict(list)
    for id_registro, despues in AuditoriaEvento.objects.filter(
        modulo="compras", accion="CANCELAR", tabla="devoluciones_proveedor",
    ).values_list("id_registro", "despues_json"):
        eventos_cancelar[_entero(id_registro)].append(_entero((despues or {}).get("movimiento_inventario_id")))

    devoluciones = list(DevolucionProveedor.objects.values("id", "estatus", "recepcion_id").order_by("id"))
    ids_cancelacion = {m for d in devoluciones for m in eventos_cancelar.get(d["id"], []) if m}
    movs = {
        m["id"]: m for m in MovimientoInventario.objects.filter(pk__in=ids_cancelacion)
        .values("id", "tipo_movimiento", "recepcion_id")
    }
    mapa_devoluciones = {}
    for d in devoluciones:
        eventos = eventos_cancelar.get(d["id"], [])
        if d["estatus"] != "cancelada":
            if eventos:
                errores.append(f"devolución {d['id']} ({d['estatus']}) tiene evento CANCELAR")
            mapa_devoluciones[d["id"]] = None
            continue
        if len(eventos) != 1 or eventos[0] is None:
            errores.append(f"devolución cancelada {d['id']}: eventos CANCELAR con movimiento = {eventos}")
            continue
        mov = movs.get(eventos[0])
        if mov is None or mov["tipo_movimiento"] != "ENTRADA" or mov["recepcion_id"] != d["recepcion_id"]:
            errores.append(f"devolución cancelada {d['id']}: el movimiento {eventos[0]} no es una ENTRADA de "
                           f"la recepción {d['recepcion_id']} ({mov})")
            continue
        mapa_devoluciones[d["id"]] = eventos[0]

    # --- inspecciones ---------------------------------------------------------
    inspecciones = list(CalidadInspeccion.objects.values("id", "recepcion_id").order_by("id"))
    por_recepcion = defaultdict(list)
    for i in inspecciones:
        por_recepcion[i["recepcion_id"]].append(i["id"])
    for recepcion_id, ids in por_recepcion.items():
        if len(ids) > 1:
            errores.append(f"recepción {recepcion_id} con más de una inspección: {ids}")

    eventos_entrada = defaultdict(list)
    for id_evento, despues in AuditoriaEvento.objects.filter(
        modulo="inventarios", accion="ENTRADA", despues_json__has_key="calidad_inspeccion_id",
    ).values_list("id_evento", "despues_json"):
        eventos_entrada[_entero(despues.get("calidad_inspeccion_id"))].append((id_evento, despues))

    recepciones = list(por_recepcion)
    entradas = defaultdict(list)
    for m in MovimientoInventario.objects.filter(recepcion_id__in=recepciones, tipo_movimiento="ENTRADA").values(
        "id", "recepcion_id",
    ).order_by("id"):
        entradas[m["recepcion_id"]].append(m["id"])
    con_delta = set()
    con_renglones = set()
    for mov_id, antes, despues in MovimientoInventarioDetalle.objects.filter(
        movimiento_inventario__recepcion_id__in=recepciones, movimiento_inventario__tipo_movimiento="ENTRADA",
    ).values_list("movimiento_inventario_id", "cantidad_antes", "cantidad_despues"):
        con_renglones.add(mov_id)
        if antes is None or despues is None or antes != despues:
            con_delta.add(mov_id)  # cambia existencia o no se sabe: cuenta como candidata

    mapa_inspecciones = {}
    for i in inspecciones:
        candidatas = [
            m for m in entradas.get(i["recepcion_id"], [])
            if m not in ids_cancelacion and (m in con_delta or m not in con_renglones)
        ]
        eventos = eventos_entrada.get(i["id"], [])
        if len(eventos) > 1:
            errores.append(f"inspección {i['id']}: {len(eventos)} eventos inventarios/ENTRADA "
                           f"({[e[0] for e in eventos]})")
            continue
        if not eventos:
            if candidatas:
                errores.append(f"inspección {i['id']}: sin evento de entrada pero con ENTRADA candidatas {candidatas}")
                continue
            mapa_inspecciones[i["id"]] = None
            continue
        id_evento, despues = eventos[0]
        if _entero(despues.get("recepcion_id")) != i["recepcion_id"]:
            errores.append(f"inspección {i['id']}: el evento {id_evento} es de la recepción "
                           f"{despues.get('recepcion_id')}, no de la {i['recepcion_id']}")
            continue
        if len(candidatas) != 1:
            errores.append(f"inspección {i['id']}: evento {id_evento} y {len(candidatas)} ENTRADA candidatas "
                           f"{candidatas}")
            continue
        del_evento = _entero(despues.get("movimiento_inventario_id"))
        if del_evento is not None and del_evento != candidatas[0]:
            errores.append(f"inspección {i['id']}: el evento {id_evento} dice movimiento {del_evento}, "
                           f"la candidata es {candidatas[0]}")
            continue
        mapa_inspecciones[i["id"]] = candidatas[0]

    if errores:
        raise BackfillError("EC-1040: no se puede llenar el movimiento sin adivinar:\n- " + "\n- ".join(errores))
    return mapa_inspecciones, mapa_devoluciones


def aplicar(apps, schema_editor):
    CalidadInspeccion = apps.get_model("compras", "CalidadInspeccion")
    DevolucionProveedor = apps.get_model("compras", "DevolucionProveedor")
    inspecciones, devoluciones = calcular(apps)
    for pk, mov in inspecciones.items():
        if mov is not None:
            CalidadInspeccion.objects.filter(pk=pk).update(movimiento_inventario_id=mov)
    for pk, mov in devoluciones.items():
        if mov is not None:
            DevolucionProveedor.objects.filter(pk=pk).update(movimiento_cancelacion_id=mov)


def revertir(apps, schema_editor):
    apps.get_model("compras", "CalidadInspeccion").objects.update(movimiento_inventario=None)
    apps.get_model("compras", "DevolucionProveedor").objects.update(movimiento_cancelacion=None)


class Migration(migrations.Migration):

    dependencies = [
        ("compras", "0039_calidad_y_devolucion_movimientos"),
        ("auditoria", "0007_bitacora_etiquetas_uniformes"),
    ]

    operations = [migrations.RunPython(aplicar, revertir)]

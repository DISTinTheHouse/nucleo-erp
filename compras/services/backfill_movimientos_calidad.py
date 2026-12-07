"""EC-1040: qué movimiento le corresponde a cada inspección de calidad y a cada
devolución cancelada que no lo tiene guardado.

Lo usan la migración ``0040_backfill_movimientos_calidad_devolucion`` y el comando
``rellenar_movimientos_calidad`` (inspecciones creadas por código viejo entre el
``migrate`` y el deploy, o tras un rollback). Recibe ``apps`` (el registro histórico
en la migración, ``django.apps.apps`` en el comando) y solo lee columnas que ya
existían antes de 0039 (``values``), así que no depende del modelo actual.

Devoluciones canceladas: el ``movimiento_inventario_id`` de su evento de auditoría
``compras/CANCELAR``. Las aplicadas: null.

Inspecciones, por recepción y en orden de id: candidatas = ENTRADA de la recepción
menos las cancelaciones de devolución y menos las de delta 0 con foto completa
(``cantidad_antes`` y ``cantidad_despues`` no nulos e iguales en todos sus
renglones). Cada inspección anulada cierra su tramo con la SALIDA de su reversa
(``movimiento_inventario_id`` de su evento ``compras/REVERTIR``): su ENTRADA es la
candidata anterior a esa SALIDA y la siguiente inspección solo ve candidatas
posteriores. Si la reversa no sacó nada (no aprobó), su tramo lo acota la fecha
de su evento ``REVERTIR``. La inspección viva (a lo más una, la última) se queda con lo que
sigue. El evento ``inventarios/ENTRADA`` del alta (lleva ``calidad_inspeccion_id``)
solo existe si se aprobó algo: con evento debe quedar exactamente 1 candidata en
su tramo (y, si el evento trae ``movimiento_inventario_id``, debe ser esa); sin
evento, 0 (queda null).

Lo que no cuadre lanza ``BackfillError`` con los ids: nunca se deja null en silencio.
"""
from collections import defaultdict

ESTADO_ANULADA = "anulada"
SIN_LIMITE = float("inf")


class BackfillError(Exception):
    pass


def _entero(valor):
    try:
        return int(valor)
    except (TypeError, ValueError):
        return None


def calcular(apps):
    """``({inspeccion_id: movimiento_id | None}, {devolucion_id: movimiento_id | None})``."""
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
    inspecciones = list(CalidadInspeccion.objects.values("id", "recepcion_id", "estado").order_by("id"))
    por_recepcion = defaultdict(list)
    for i in inspecciones:
        por_recepcion[i["recepcion_id"]].append(i)

    eventos_entrada = defaultdict(list)
    for id_evento, despues in AuditoriaEvento.objects.filter(
        modulo="inventarios", accion="ENTRADA", despues_json__has_key="calidad_inspeccion_id",
    ).values_list("id_evento", "despues_json"):
        eventos_entrada[_entero(despues.get("calidad_inspeccion_id"))].append((id_evento, despues))

    # Reversa de calidad: ``id_registro`` = inspección; ``movimiento_inventario_id`` = su SALIDA (o null).
    eventos_reversa = defaultdict(list)
    for id_evento, id_registro, despues, creado in AuditoriaEvento.objects.filter(
        modulo="compras", accion="REVERTIR", tabla="calidad_inspecciones",
    ).values_list("id_evento", "id_registro", "despues_json", "created_at"):
        eventos_reversa[_entero(id_registro)].append((id_evento, despues or {}, creado))

    recepciones = list(por_recepcion)
    entradas = defaultdict(list)
    fechas = {}
    for m in MovimientoInventario.objects.filter(recepcion_id__in=recepciones, tipo_movimiento="ENTRADA").values(
        "id", "recepcion_id", "fecha_movimiento",
    ).order_by("id"):
        entradas[m["recepcion_id"]].append(m["id"])
        fechas[m["id"]] = m["fecha_movimiento"]
    salidas = set(MovimientoInventario.objects.filter(
        recepcion_id__in=recepciones, tipo_movimiento="SALIDA",
    ).values_list("id", flat=True))
    con_delta = set()
    con_renglones = set()
    for mov_id, antes, despues in MovimientoInventarioDetalle.objects.filter(
        movimiento_inventario__recepcion_id__in=recepciones, movimiento_inventario__tipo_movimiento="ENTRADA",
    ).values_list("movimiento_inventario_id", "cantidad_antes", "cantidad_despues"):
        con_renglones.add(mov_id)
        if antes is None or despues is None or antes != despues:
            con_delta.add(mov_id)  # cambia existencia o no se sabe: cuenta como candidata

    mapa_inspecciones = {}
    for recepcion_id, grupo in por_recepcion.items():
        candidatas_recepcion = [
            m for m in entradas.get(recepcion_id, [])
            if m not in ids_cancelacion and (m in con_delta or m not in con_renglones)
        ]
        vivas = [i["id"] for i in grupo if i["estado"] != ESTADO_ANULADA]
        if len(vivas) > 1 or (vivas and vivas[0] != grupo[-1]["id"]):
            errores.append(f"recepción {recepcion_id}: inspecciones vivas {vivas} (debe haber a lo más una, "
                           f"la última de {[i['id'] for i in grupo]})")
            continue
        desde = 0  # tramo (desde, hasta) de ids de movimiento de cada inspección
        for i in grupo:
            eventos = eventos_entrada.get(i["id"], [])
            if len(eventos) > 1:
                errores.append(f"inspección {i['id']}: {len(eventos)} eventos inventarios/ENTRADA "
                               f"({[e[0] for e in eventos]})")
                break
            hasta = SIN_LIMITE
            antes_de = None  # anulada cuya reversa no sacó nada: la acota la fecha de su evento
            if i["estado"] == ESTADO_ANULADA and len(grupo) > 1:
                reversas = eventos_reversa.get(i["id"], [])
                if len(reversas) != 1:
                    errores.append(f"inspección anulada {i['id']} de la recepción {recepcion_id} con "
                                   f"{len(reversas)} eventos REVERTIR: no se puede acotar su ENTRADA")
                    break
                id_reversa, datos, creado = reversas[0]
                salida = _entero(datos.get("movimiento_inventario_id"))
                if salida is not None and (salida not in salidas or salida <= desde):
                    errores.append(f"inspección anulada {i['id']}: el evento {id_reversa} dice SALIDA {salida}, "
                                   f"que no es una SALIDA de la recepción {recepcion_id} posterior a {desde}")
                    break
                if salida is None and eventos:
                    errores.append(f"inspección anulada {i['id']}: aprobó (evento {eventos[0][0]}) pero su "
                                   f"reversa {id_reversa} no registró SALIDA: no se puede acotar su ENTRADA")
                    break
                if salida is not None:
                    hasta = salida
                else:
                    antes_de = creado
            candidatas = [
                m for m in candidatas_recepcion
                if desde < m < hasta and (antes_de is None or (fechas[m] is not None and fechas[m] < antes_de))
            ]
            if not eventos:
                if candidatas:
                    errores.append(f"inspección {i['id']}: sin evento de entrada pero con ENTRADA candidatas "
                                   f"{candidatas}")
                    break
                mapa_inspecciones[i["id"]] = None
            else:
                id_evento, despues = eventos[0]
                if _entero(despues.get("recepcion_id")) != recepcion_id:
                    errores.append(f"inspección {i['id']}: el evento {id_evento} es de la recepción "
                                   f"{despues.get('recepcion_id')}, no de la {recepcion_id}")
                    break
                if len(candidatas) != 1:
                    errores.append(f"inspección {i['id']}: evento {id_evento} y {len(candidatas)} ENTRADA "
                                   f"candidatas {candidatas}")
                    break
                del_evento = _entero(despues.get("movimiento_inventario_id"))
                if del_evento is not None and del_evento != candidatas[0]:
                    errores.append(f"inspección {i['id']}: el evento {id_evento} dice movimiento {del_evento}, "
                                   f"la candidata es {candidatas[0]}")
                    break
                mapa_inspecciones[i["id"]] = candidatas[0]
            if hasta != SIN_LIMITE:
                desde = hasta

    if errores:
        raise BackfillError("EC-1040: no se puede llenar el movimiento sin adivinar:\n- " + "\n- ".join(errores))
    return mapa_inspecciones, mapa_devoluciones


def rellenar_nulos(apps, mapas=None):
    """Guarda el mapeo solo donde la FK está en null; las ya llenas deben coincidir.

    Regresa ``(inspecciones_rellenadas, devoluciones_rellenadas)`` como ``{id: movimiento}``."""
    CalidadInspeccion = apps.get_model("compras", "CalidadInspeccion")
    DevolucionProveedor = apps.get_model("compras", "DevolucionProveedor")
    inspecciones, devoluciones = mapas or calcular(apps)
    actuales_i = dict(CalidadInspeccion.objects.values_list("id", "movimiento_inventario_id"))
    actuales_d = dict(DevolucionProveedor.objects.values_list("id", "movimiento_cancelacion_id"))
    distintas = [
        f"inspección {pk}: tiene {actuales_i[pk]}, la regla da {mov}"
        for pk, mov in inspecciones.items() if actuales_i.get(pk) is not None and actuales_i[pk] != mov
    ] + [
        f"devolución {pk}: tiene {actuales_d[pk]}, la regla da {mov}"
        for pk, mov in devoluciones.items() if actuales_d.get(pk) is not None and actuales_d[pk] != mov
    ]
    if distintas:
        raise BackfillError("EC-1040: movimientos guardados que no coinciden con la regla:\n- " + "\n- ".join(distintas))
    nuevas_i = {pk: mov for pk, mov in inspecciones.items() if mov is not None and actuales_i.get(pk) is None}
    nuevas_d = {pk: mov for pk, mov in devoluciones.items() if mov is not None and actuales_d.get(pk) is None}
    for pk, mov in nuevas_i.items():
        CalidadInspeccion.objects.filter(pk=pk, movimiento_inventario__isnull=True).update(movimiento_inventario_id=mov)
    for pk, mov in nuevas_d.items():
        DevolucionProveedor.objects.filter(pk=pk, movimiento_cancelacion__isnull=True).update(
            movimiento_cancelacion_id=mov)
    return nuevas_i, nuevas_d

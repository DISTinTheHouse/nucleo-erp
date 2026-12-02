"""Trazabilidad del pedido: en qué paso va, cuánto lleva y si va a tiempo.

Todo es DERIVADO de lo que ya registran producción, WMS y finanzas; nada se
captura a mano. Unidad común: piezas (``PedidoDetalleTalla.cantidad``).

``trazabilidad_pedidos()`` calcula varios pedidos con un número fijo de
queries, sin importar cuántas órdenes o renglones tengan. ``trazabilidad_pedido()``
es el mismo cálculo para uno, con sus órdenes de trabajo.

Reglas: ``DOCS/arquitectura/plan-trazabilidad-pedido.md``.
"""

from collections import defaultdict

from django.db.models import BooleanField, Case, Exists, F, FloatField, OuterRef, Q, Subquery, Sum, Value, When
from django.db.models.functions import Coalesce
from django.utils import timezone

from finanzas.models import CuentaPorCobrar, Factura, FacturaDetalle
from finanzas.services.facturama.cfdi_payload import q_factura_del_pedido
from produccion.models import (
    BordadoAvances,
    OrdenBordadoDetalle,
    OrdenCorteMangaDetalle,
    OrdenesBordado,
    OrdenesCorteManga,
    OrdenesReflejante,
    OrdenProduccion,
    OrdenProduccionPedido,
    OrdenReflejanteDetalle,
    ReflejanteAvances,
)
from ventas.models import Pedido, PedidoDetalleTalla
from ventas.services.clasificacion_service import fecha_base_compromiso, rango_fecha_entrega
from wms.models import DespachoDetalle, Estado as EstadoWms, PackingDetalle
from wms.services.picking_pipeline.pendientes import asignado_por_pedidos

# --- Semáforo ---------------------------------------------------------------
#: Puntos de avance por debajo del % de plazo consumido.
UMBRAL_AMARILLO = 10
UMBRAL_ROJO = 30
#: % de plazo consumido a partir del cual piezas sin orden de trabajo alertan.
UMBRAL_TIEMPO_SIN_ORDEN = 25

GRIS, TERMINADO, ROJO, AMARILLO, VERDE = "gris", "terminado", "rojo", "amarillo", "verde"

# --- Estados de un paso -----------------------------------------------------
NO_APLICA, PENDIENTE, EN_PROCESO, COMPLETO, DETENIDO = (
    "no_aplica", "pendiente", "en_proceso", "completo", "detenido",
)

PASOS = (
    ("confirmado", "Confirmado"),
    ("programado", "Programado"),
    ("surtido", "Surtido"),
    ("maquila", "Maquila"),
    ("empacado", "Empacado"),
    ("embarcado", "Embarcado"),
)
#: Pasos que cuentan para el avance operativo.
PASOS_AVANCE = ("surtido", "maquila", "empacado", "embarcado")

ESTATUS_PEDIDO_CONFIRMADO = (3, 4)  # AUTORIZADA, EN PROCESO

#: Órdenes de trabajo medidas en piezas. ``avance=None``: el proceso no
#: registra avances (corte de manga) y solo cuenta la orden terminada.
_PROCESOS_OT = (
    {
        "clave": "bordado",
        "label": "Bordado",
        "tipo": "BORDADO",
        "flag": "lleva_bordado",
        "modelo": OrdenesBordado,
        "folio": "folio_bordado",
        "estatus": "estatus_bordado",
        "detalle": OrdenBordadoDetalle,
        "detalle_fk": "ob",
        "avance": BordadoAvances,
        "avance_fk": "ob",
        "avance_cantidad": "cantidad_bordada",
        "inicial": OrdenesBordado.EstatusBordado.SIN_TRABAJAR,
        "terminado": OrdenesBordado.EstatusBordado.FINALIZADO,
        "detenido": OrdenesBordado.EstatusBordado.DETENIDO,
        "cancelados": (OrdenesBordado.EstatusBordado.CANCELADO_LEGACY,),
    },
    {
        "clave": "reflejante",
        "label": "Reflejante",
        "tipo": "REFLEJANTE",
        "flag": "lleva_reflejante",
        "modelo": OrdenesReflejante,
        "folio": "folio_reflejante",
        "estatus": "estatus_reflejante",
        "detalle": OrdenReflejanteDetalle,
        "detalle_fk": "orden_r",
        "avance": ReflejanteAvances,
        "avance_fk": "orden_r",
        "avance_cantidad": "cantidad_aplicada",
        "inicial": OrdenesReflejante.EstatusReflejante.PENDIENTE,
        "terminado": OrdenesReflejante.EstatusReflejante.COMPLETADO,
        "detenido": OrdenesReflejante.EstatusReflejante.DETENIDO,
        "cancelados": (OrdenesReflejante.EstatusReflejante.CANCELADO,),
    },
    {
        "clave": "corte_manga",
        "label": "Corte de manga",
        "tipo": "CORTE_MANGA",
        "flag": "lleva_corte_manga",
        "modelo": OrdenesCorteManga,
        "folio": "folio_ocm",
        "estatus": "estatus_corte",
        "detalle": OrdenCorteMangaDetalle,
        "detalle_fk": "ocm",
        "avance": None,
        "inicial": OrdenesCorteManga.EstatusCorte.PENDIENTE,
        "terminado": OrdenesCorteManga.EstatusCorte.COMPLETADO,
        "detenido": OrdenesCorteManga.EstatusCorte.DETENIDO,
        "cancelados": (OrdenesCorteManga.EstatusCorte.CANCELADO,),
    },
)

_EstatusOP = OrdenProduccion.EstatusOrdenProduccion
#: Hitos de ``OrdenProduccionRutaCritica``; la OP en ``COMPLETADO`` es el último.
_HITOS_OP = (
    ("paquete_tecnico", "ruta_critica__fecha_liberacion_paquete_tecnico"),
    ("kit_completo", "ruta_critica__kit_completo"),
    ("trazo", "ruta_critica__fecha_trazo"),
    ("corte", "ruta_critica__fecha_real_corte"),
    ("corte_recibido", "ruta_critica__corte_recibido"),
)


# --- Helpers ----------------------------------------------------------------

def _num(valor):
    """Piezas para JSON: entero si es exacto, si no 2 decimales."""
    valor = float(valor or 0)
    return int(valor) if valor.is_integer() else round(valor, 2)


def _pct(hecho, total):
    if not total or total <= 0:
        return 0.0
    return round(min(float(hecho) / float(total), 1.0) * 100, 1)


def _promedio(valores):
    valores = list(valores)
    return round(sum(valores) / len(valores), 1) if valores else 0.0


def _estado(pct, iniciado=False, detenido=False):
    if pct >= 100:
        return COMPLETO
    if detenido:
        return DETENIDO
    if pct > 0 or iniciado:
        return EN_PROCESO
    return PENDIENTE


def _paso(clave, label, estado, pct=None, hecho=None, total=None):
    """Forma única de un paso: siempre las mismas llaves."""
    return {
        "clave": clave,
        "label": label,
        "estado": estado,
        "pct": pct,
        "hecho": None if hecho is None else _num(hecho),
        "total": None if total is None else _num(total),
    }


def _paso_piezas(clave, label, hecho, total):
    pct = _pct(hecho, total)
    return _paso(clave, label, _estado(pct), pct, hecho, total)


def _labels_estatus(modelo, campo):
    return dict(modelo._meta.get_field(campo).choices)


# --- Queries (todas agrupadas por pedido) -----------------------------------

def _piezas_por_pedido(pedido_ids):
    """Total de piezas y contratado por proceso, en UNA query.

    Mismo criterio que ``Orden*Service.contratado_por_pedido``: tallas con el
    flag del proceso encendido.
    """
    anotaciones = {"total": Sum("cantidad")}
    for cfg in _PROCESOS_OT:
        anotaciones[cfg["clave"]] = Sum("cantidad", filter=Q(**{cfg["flag"]: True}))
    filas = (
        PedidoDetalleTalla.objects
        .filter(pedido_detalle__pedido_id__in=pedido_ids)
        .values("pedido_detalle__pedido_id")
        .annotate(**anotaciones)
    )
    return {f["pedido_detalle__pedido_id"]: f for f in filas}


def _suma_hijos(modelo, fk, campo, **filtros):
    """``Σ campo`` de los hijos de cada orden, como subquery (sin fan-out de JOIN)."""
    return Coalesce(
        Subquery(
            modelo.objects.filter(**{fk: OuterRef("pk")}, **filtros)
            .values(fk)
            .annotate(t=Sum(campo))
            .values("t")[:1],
            output_field=FloatField(),
        ),
        Value(0.0),
        output_field=FloatField(),
    )


def _ordenes_trabajo(cfg, pedido_ids):
    """Órdenes vigentes del proceso con piezas cubiertas y avanzadas, en UNA query."""
    if cfg["avance"] is not None:
        avanzado = _suma_hijos(cfg["avance"], cfg["avance_fk"], cfg["avance_cantidad"], activo=True)
    else:
        avanzado = Value(0.0, output_field=FloatField())
    return (
        cfg["modelo"].objects
        .filter(pedido_id__in=pedido_ids, activo=True)
        .exclude(**{f"{cfg['estatus']}__in": cfg["cancelados"]})
        .annotate(
            cubierto=_suma_hijos(cfg["detalle"], cfg["detalle_fk"], "cantidad"),
            avanzado=avanzado,
        )
        .order_by("id")
        .values(
            "id", "pedido_id", "cubierto", "avanzado",
            folio=F(cfg["folio"]), estatus=F(cfg["estatus"]),
        )
    )


def _ordenes_produccion(pedido_ids):
    """OP de cada pedido, principal o ligado por ``pedidos_ids`` (#1086):
    ``OrdenProduccionPedido`` siempre incluye al principal. Una consulta."""
    return (
        OrdenProduccionPedido.objects
        .filter(pedido_id__in=pedido_ids, op__activo=True)
        .exclude(op__estatus_op=_EstatusOP.CANCELADO)
        .order_by("op_id", "pedido_id")
        .values(
            "op_id", "pedido_id", folio_op=F("op__folio_op"), estatus_op=F("op__estatus_op"),
            **{campo: F(f"op__{campo}") for _, campo in _HITOS_OP},
        )
    )


def _suma_por_pedido(qs, campo_pedido, campo):
    filas = qs.values(campo_pedido).annotate(t=Sum(campo))
    return {f[campo_pedido]: float(f["t"] or 0) for f in filas}


def _empacado_y_embarcado(pedido_ids):
    base = (
        PackingDetalle.objects
        .filter(packing__pedido_id__in=pedido_ids)
        .exclude(packing__estado=EstadoWms.CANCELADO)
        .exclude(estado=EstadoWms.CANCELADO)
    )
    empacado = _suma_por_pedido(base, "packing__pedido_id", "cantidad_empacada")
    embarcado = _suma_por_pedido(
        base.filter(Exists(DespachoDetalle.objects.filter(packing_detalle=OuterRef("pk"), despacho__estado="ACTIVO"))),
        "packing__pedido_id",
        "cantidad_empacada",
    )
    return empacado, embarcado


def _facturado(pedido_ids):
    qs = FacturaDetalle.objects.filter(
        q_factura_del_pedido("factura__"),  # #1203: solo de la empresa del pedido
        factura__pedido_id__in=pedido_ids,
        factura__activo=True,
        factura__estatus=Factura.FacturaStatus.EMITIDA,
        # Un CFDI ya cancelado ante el SAT no es comprobante vigente (#1302); la
        # cancelación solo solicitada o en curso sí cuenta: el CFDI sigue vigente.
        factura__cfdi_cancelado=False,
        producto__isnull=False,  # piezas, no servicios extras (#744)
    )
    return _suma_por_pedido(qs, "factura__pedido_id", "cantidad")


def _cobrado_pct(pedido_ids):
    """``{pedido_id: % cobrado}`` sobre sus cuentas por cobrar vigentes."""
    filas = (
        CuentaPorCobrar.objects
        .filter(
            q_factura_del_pedido("factura__"),  # #1203
            factura__pedido_id__in=pedido_ids, factura__activo=True,
        )
        .exclude(estatus=CuentaPorCobrar.EstatusCxC.CANCELADA)
        .exclude(factura__estatus=Factura.FacturaStatus.CANCELADA)
        .values("factura__pedido_id")
        .annotate(total=Sum("total"), saldo=Sum("saldo"))
    )
    return {
        f["factura__pedido_id"]: _pct((f["total"] or 0) - (f["saldo"] or 0), f["total"])
        for f in filas
        if f["total"]
    }


# --- Armado -----------------------------------------------------------------

def _proceso_ot(cfg, contratado, filas, labels):
    """Paso de maquila de un proceso por piezas, con sus órdenes."""
    ordenes, cubierto, hecho = [], 0.0, 0.0
    iniciado = detenido = False
    todas_terminadas = bool(filas)
    for fila in filas:
        terminada = fila["estatus"] == cfg["terminado"]
        orden_hecho = fila["cubierto"] if terminada else min(fila["avanzado"], fila["cubierto"])
        cubierto += fila["cubierto"]
        hecho += orden_hecho
        iniciado = iniciado or fila["estatus"] != cfg["inicial"]
        detenido = detenido or fila["estatus"] == cfg["detenido"]
        todas_terminadas = todas_terminadas and terminada
        ordenes.append({
            "tipo": cfg["tipo"],
            "id": fila["id"],
            "folio": fila["folio"],
            "estatus_label": labels.get(fila["estatus"], str(fila["estatus"])),
            "pct": 100.0 if terminada else _pct(orden_hecho, fila["cubierto"]),
            "hecho": _num(orden_hecho),
            "cubierto": _num(fila["cubierto"]),
            "detenida": fila["estatus"] == cfg["detenido"],
        })

    total = contratado if contratado > 0 else cubierto
    if total <= 0 and not ordenes:
        proceso = _paso(cfg["clave"], cfg["label"], NO_APLICA)
    else:
        if total > 0:
            hecho = min(hecho, total)
            pct = _pct(hecho, total)
        else:
            pct = 100.0 if todas_terminadas else 0.0
        proceso = _paso(
            cfg["clave"], cfg["label"], _estado(pct, iniciado, detenido), pct, hecho, total
        )
    proceso["sin_orden"] = _num(max(0.0, contratado - cubierto))
    proceso["ordenes"] = ordenes
    return proceso


def _proceso_op(filas, labels):
    """Paso de maquila de las OP: avance por hitos de ruta crítica."""
    ordenes = []
    for fila in filas:
        completada = fila["estatus_op"] == _EstatusOP.COMPLETADO
        hitos = sum(bool(fila[campo]) for _, campo in _HITOS_OP)
        ordenes.append({
            "tipo": "OP",
            "id": fila["op_id"],
            "folio": fila["folio_op"],
            "estatus_label": labels.get(fila["estatus_op"], str(fila["estatus_op"])),
            "pct": 100.0 if completada else _pct(hitos, len(_HITOS_OP) + 1),
            "hecho": None,
            "cubierto": None,
            "detenida": fila["estatus_op"] == _EstatusOP.DETENIDO,
        })
    if not ordenes:
        proceso = _paso("op", "Orden de producción", NO_APLICA)
    else:
        pct = _promedio(o["pct"] for o in ordenes)
        estado = _estado(
            pct,
            iniciado=any(f["estatus_op"] != _EstatusOP.PENDIENTE for f in filas),
            detenido=any(o["detenida"] for o in ordenes),
        )
        proceso = _paso("op", "Orden de producción", estado, pct)
    proceso["sin_orden"] = 0
    proceso["ordenes"] = ordenes
    return proceso


def _paso_maquila(procesos):
    aplicables = [p for p in procesos if p["estado"] != NO_APLICA]
    if not aplicables:
        paso = _paso("maquila", "Maquila", NO_APLICA)
    else:
        pct = _promedio(p["pct"] for p in aplicables)
        estado = _estado(
            pct,
            iniciado=any(p["estado"] != PENDIENTE for p in aplicables),
            detenido=any(p["estado"] == DETENIDO for p in aplicables),
        )
        paso = _paso("maquila", "Maquila", estado, pct)
    paso["procesos"] = procesos
    return paso


def _paso_confirmado(pedido):
    if pedido.estatus not in ESTATUS_PEDIDO_CONFIRMADO:
        return _paso("confirmado", "Confirmado", PENDIENTE, 0.0)
    if pedido.clasificacion and pedido.fecha_confirmacion:
        return _paso("confirmado", "Confirmado", COMPLETO, 100.0)
    # Autorizado, pero mesa de control no lo ha clasificado/confirmado.
    return _paso("confirmado", "Confirmado", EN_PROCESO, 50.0)


def _programado(pedido):
    programaciones = (pedido.programacion_conf or {}).get("programaciones") or []
    total = 0
    for p in programaciones:
        try:
            total += int(p.get("cantidad") or 0)
        except (AttributeError, TypeError, ValueError):
            continue
    return total


def _paso_actual(pasos):
    """Último paso aplicable que ya arrancó; si ninguno, el primero aplicable.

    No es "el primer paso incompleto": la programación es parcial u opcional y
    con esa regla un pedido ya empacado se quedaría "en Programado".
    """
    aplicables = [p for p in pasos if p["estado"] != NO_APLICA]
    arrancados = [p for p in aplicables if p["estado"] != PENDIENTE]
    return (arrancados or aplicables)[-1]["clave"]


def _semaforo(pedido, avance, procesos, embarcado_completo, hoy):
    """``(color, motivos)``."""
    if pedido.estatus == Pedido.ESTATUS_CANCELADO:
        return GRIS, ["Pedido cancelado"]
    if not pedido.clasificacion:
        return GRIS, ["Sin clasificación: no hay fecha compromiso"]
    if pedido.clasificacion == Pedido.Clasificacion.X:
        return GRIS, ["Clasificación X: solo para facturar"]
    if embarcado_completo:
        return TERMINADO, []

    inicio = fecha_base_compromiso(pedido)
    _, compromiso = rango_fecha_entrega(pedido)
    if inicio is None or compromiso is None:
        return GRIS, ["Sin fecha compromiso"]

    plazo = max((compromiso - inicio).days, 1)
    tiempo_pct = max((hoy - inicio).days, 0) / plazo * 100
    color, motivos = VERDE, []

    if hoy > compromiso:
        color = ROJO
        motivos.append(f"Vencido desde {compromiso:%d/%m/%Y} ({(hoy - compromiso).days} días)")
    elif avance < tiempo_pct - UMBRAL_AMARILLO:
        color = ROJO if avance < tiempo_pct - UMBRAL_ROJO else AMARILLO
        motivos.append(f"Avance {avance:.0f}% con {tiempo_pct:.0f}% del plazo consumido")

    for proceso in procesos:
        for orden in proceso["ordenes"]:
            if orden["detenida"]:
                color = ROJO if color == ROJO else AMARILLO
                motivos.append(f"{orden['folio']} detenida")
        if proceso["sin_orden"] > 0 and tiempo_pct > UMBRAL_TIEMPO_SIN_ORDEN:
            color = ROJO if color == ROJO else AMARILLO
            motivos.append(f"{proceso['sin_orden']} pzs de {proceso['label'].lower()} sin orden de trabajo")

    return color, motivos


def trazabilidad_pedidos(pedidos, incluir_ordenes=False):
    """``{pedido_id: payload}`` para varios pedidos, con queries constantes.

    ``incluir_ordenes=False`` (tablero) deja ``ordenes`` vacío en cada
    proceso; el cálculo es el mismo.
    """
    pedidos = list(pedidos)
    if not pedidos:
        return {}
    ids = [p.pk for p in pedidos]
    hoy = timezone.localdate()

    piezas = _piezas_por_pedido(ids)
    surtido = asignado_por_pedidos(ids)
    empacado, embarcado = _empacado_y_embarcado(ids)
    facturado = _facturado(ids)
    cobrado = _cobrado_pct(ids)

    ordenes_ot = {}
    for cfg in _PROCESOS_OT:
        agrupadas = defaultdict(list)
        for fila in _ordenes_trabajo(cfg, ids):
            agrupadas[fila["pedido_id"]].append(fila)
        ordenes_ot[cfg["clave"]] = (agrupadas, _labels_estatus(cfg["modelo"], cfg["estatus"]))
    ops = defaultdict(list)
    for fila in _ordenes_produccion(ids):
        ops[fila["pedido_id"]].append(fila)
    labels_op = _labels_estatus(OrdenProduccion, "estatus_op")

    estatus_labels = dict(Pedido.CHOICES_ESTATUS)
    resultado = {}
    for pedido in pedidos:
        fila_piezas = piezas.get(pedido.pk) or {}
        total = float(fila_piezas.get("total") or 0)

        procesos = []
        for cfg in _PROCESOS_OT:
            agrupadas, labels = ordenes_ot[cfg["clave"]]
            contratado = float(fila_piezas.get(cfg["clave"]) or 0)
            procesos.append(_proceso_ot(cfg, contratado, agrupadas.get(pedido.pk, []), labels))
        procesos.append(_proceso_op(ops.get(pedido.pk, []), labels_op))

        pasos = [
            _paso_confirmado(pedido),
            _paso_piezas("programado", "Programado", _programado(pedido), total),
            _paso_piezas("surtido", "Surtido", surtido.get(pedido.pk, 0), total),
            _paso_maquila(procesos),
            _paso_piezas("empacado", "Empacado", empacado.get(pedido.pk, 0), total),
            _paso_piezas("embarcado", "Embarcado", embarcado.get(pedido.pk, 0), total),
        ]
        avance = _promedio(
            p["pct"] for p in pasos if p["clave"] in PASOS_AVANCE and p["estado"] != NO_APLICA
        )
        color, motivos = _semaforo(pedido, avance, procesos, pasos[-1]["estado"] == COMPLETO, hoy)

        if not incluir_ordenes:
            for proceso in procesos:
                proceso["ordenes"] = []

        _, compromiso = rango_fecha_entrega(pedido)
        resultado[pedido.pk] = {
            "pedido": {
                "id": pedido.pk,
                "folio": pedido.folio,
                "cliente": pedido.cliente_nombre or pedido.cliente_razon_social,
                "estatus_label": estatus_labels.get(pedido.estatus, str(pedido.estatus)),
                "clasificacion": pedido.clasificacion,
                "fecha_compromiso": compromiso,
                "dias_restantes": (compromiso - hoy).days if compromiso else None,
                "total_piezas": _num(total),
            },
            "resumen": {
                "paso_actual": _paso_actual(pasos),
                "avance": avance,
                "semaforo": color,
                "motivos": motivos,
                "facturado_pct": _pct(facturado.get(pedido.pk, 0), total),
                "cobrado_pct": cobrado.get(pedido.pk),
            },
            "pasos": pasos,
        }
    return resultado


def trazabilidad_pedido(pedido):
    """Trazabilidad de un pedido, con sus órdenes de trabajo."""
    return trazabilidad_pedidos([pedido], incluir_ordenes=True)[pedido.pk]


def _lista(qs, *campos, **alias):
    return [dict(f) for f in qs.values(*campos, **alias)]


#: Bloques de ``documentos/`` que ya lista ``pedido.documentos`` (EC-920):
#: ``(llave de la respuesta, tipo de DOCUMENTOS_CONFIG)``.
BLOQUES_DE_PEDIDO_DOCUMENTOS = (
    ("cotizaciones", "cotizacion"),
    ("ordenes_compra", "orden_compra"),
    ("ordenes_produccion", "orden_produccion"),
    ("ordenes_bordado", "orden_bordado"),
    ("ordenes_reflejante", "orden_reflejante"),
    ("ordenes_corte_manga", "orden_corte_manga"),
    ("packings", "packing"),
)


def _bloques_de_pedido_documentos(pedido, alcance, sin_permiso=(), vendedor_id=None):
    """Cotización, OC, OP/OB/OR/OCM y packings con la MISMA relación y reglas de
    visibilidad que ``pedido.documentos`` (``documentos_visibles``): qué cuenta
    como del pedido no se redefine aquí. Una consulta por tipo, solo con las
    columnas que se leen. Sin importes: la pestaña no los necesita y así no se
    abre otra puerta a montos (EC-784).

    ``sin_permiso``: bloques sin el permiso de su módulo, en null y sin consultar
    (#1311). ``vendedor_id``: solo las cotizaciones de ese vendedor, como
    ``alcance_cotizaciones`` para quien no es admin."""
    from ventas.services.pedido_documentos_service import documentos_visibles, fila_de_documento

    bloque_de = {tipo: bloque for bloque, tipo in BLOQUES_DE_PEDIDO_DOCUMENTOS if bloque not in sin_permiso}
    bloques = {bloque: (None if bloque in sin_permiso else []) for bloque, _ in BLOQUES_DE_PEDIDO_DOCUMENTOS}
    for cfg, doc in documentos_visibles(pedido, tipos=bloque_de, alcance=alcance, solo_campos=True):
        if cfg["tipo"] == "cotizacion" and vendedor_id is not None and doc.vendedor_id != vendedor_id:
            continue
        bloques[bloque_de[cfg["tipo"]]].append(fila_de_documento(cfg, doc))
    for filas in bloques.values():
        if filas is not None:
            filas.sort(key=lambda fila: fila["id"])
    return bloques


def documentos_pedido(pedido, *, user, permisos=None):
    """Vista 360: cada documento que nació del pedido, una consulta por tipo
    (constante, sin importar cuántos haya). Endpoint aparte de la trazabilidad
    para no hacerla más lenta: el frontend lo pide al abrir la pestaña.

    Cada sección con la regla de lectura de SU módulo (#1243), en null sin ella:
    ``salidas_maquila`` y ``ordenes_produccion`` con ``R-PRODUCCION-OP``
    (``GET /produccion/salidas-maquila/``, #1226, #1311) y el ``total`` de la SM además
    con ``R-PRODUCCION-COSTOS`` (si no, null; es el del documento SM, no la parte del
    pedido); ``cotizaciones`` con los códigos del detalle de cotización
    (``CODIGOS_COTIZACIONES`` + ``CODIGOS_PEDIDO_NEUTRO``) y, sin admin, solo las de
    las que es vendedor (#1311); ``facturas`` con ``R-CONTABILIDAD`` o
    ``R-CONTABILIDAD-FACTURACION`` y ``cobros`` con ``R-CONTABILIDAD`` o
    ``R-CONTABILIDAD-CXC`` (``PermisoFinanzas``, EC-746) o, en ambas, con un
    departamento que ve importes del pedido (``puede_ver_contabilidad``, #1310): la
    misma regla que los importes del resto del pedido. Las claves de departamento
    solo se consultan si los códigos no bastan. ``permisos``: los de
    ``permisos_de_la_peticion`` (si no, se resuelven aquí).

    ``user`` (obligatorio): para quien no es admin ni superusuario, cada bloque solo
    de sus sucursales, como en su módulo: los de ``pedido.documentos`` (#536),
    ``pickings``, ``despachos`` (visible si su packing lo es), ``salidas_maquila``
    (EC-871), ``movimientos_inventario``, ``facturas`` y ``cobros`` (#753, #1078).
    ``pre_ordenes`` y ``envios`` son de la empresa, como en su módulo. Sin usuario no
    hay alcance que aplicar: falla cerrado."""
    from finanzas.api.views import CobroViewSet, FacturaViewSet, lee_seccion_finanzas
    from logistica.models import Envio
    from nucleo.permisos import (
        CODIGOS_COTIZACIONES, CODIGOS_PEDIDO_NEUTRO, CODIGOS_PRODUCCION_OP, permisos_efectivos,
    )
    from ventas.scope import _ve_toda_la_empresa
    from ventas.services.pedido_field_filter_service import puede_ver_contabilidad
    from produccion.api.serializers import PERMISO_COSTOS_PRODUCCION
    from produccion.models import OrdenProduccion, OrdenProduccionPedido, PreOrdenProduccion, SalidaMaquila
    from inventarios.models import MovimientoInventario
    from ventas.services.pedido_documentos_service import sucursales_de_documentos
    from wms.models import Despacho, Picking, Transferencia

    if user is None:
        raise ValueError("documentos_pedido necesita el usuario para acotar por sucursal.")
    if permisos is None:
        permisos = permisos_efectivos(user)
    # ``None``: superusuario o admin, todas las sucursales de la empresa.
    sucursales = sucursales_de_documentos(user)
    # Los bloques de ``pedido.documentos`` no incluyen facturas: no se resuelve
    # ``puede_ver_contabilidad`` (claves de departamento, otra consulta, #1259).
    alcance = (False, sucursales)
    # Cada bloque, además, de la empresa del pedido (EC-916): las escrituras ya lo
    # validan, esto evita que un dato legado de otra empresa se cuele en la lectura.
    pk, empresa_id = pedido.pk, pedido.empresa_id
    # #1437: ¿el pedido quedó en la OP de la pre-orden? Su pedido principal o uno de
    # ``OrdenProduccionPedido``. ``crear-op`` omite los pedidos del resurtido cancelados,
    # dados de baja o de otra sucursal: siguen en ``pre.pedidos``, pero la OP no es suya.
    en_la_op = Case(
        When(Q(op__pedido_id=pk) | Exists(OrdenProduccionPedido.objects.filter(op_id=OuterRef("op_id"), pedido_id=pk)),
             then=Value(True)),
        default=Value(False),
        output_field=BooleanField(),
    )
    pre_ordenes = _lista(
        PreOrdenProduccion.objects.filter(Q(pedido_id=pk) | Q(pedidos=pk), empresa_id=empresa_id)
        .annotate(pedido_en_op=en_la_op).distinct().order_by("id"),
        "id", "origen", "estatus", "op_id", "created_at", "pedidos_omitidos", "pedido_en_op",
        op_folio=F("op__folio_op"), op_estatus=F("op__estatus_op"),
    )
    # EC-968: etiqueta del estatus de la OP ligada (``null`` sin OP), como en ``pre-ordenes/``.
    etiquetas_op = dict(OrdenProduccion.EstatusOrdenProduccion.choices)
    for fila in pre_ordenes:
        registrados = fila.pop("pedidos_omitidos") or []
        en_la_op = fila.pop("pedido_en_op")
        omitido = fila["op_id"] is not None and not en_la_op
        # #1437: la pre-orden sigue en la lista, pero sin la OP que no es del pedido, con
        # el motivo que guardó ``crear-op`` (EC-980; ``null`` si se convirtió antes).
        fila["omitido"] = omitido
        fila["motivo_omision"] = (
            next((o.get("motivo") for o in registrados if o.get("id") == pk), None) if omitido else None
        )
        if omitido:
            fila.update(op_id=None, op_folio=None, op_estatus=None)
        fila["op_estatus_display"] = etiquetas_op.get(fila["op_estatus"]) if fila["op_estatus"] is not None else None
    salidas_maquila = None  # sin ``R-PRODUCCION-OP``: null, como su endpoint (403)
    if permisos.alguno(CODIGOS_PRODUCCION_OP):
        # #1258: las OP del pedido por subconsulta (``IN``) y no por JOIN a sus pedidos:
        # cada SM sale una vez (OB y OR son FK), sin ``DISTINCT``.
        sm_qs = SalidaMaquila.objects.filter(activo=True, empresa_id=empresa_id).filter(
            Q(op_id__in=OrdenProduccionPedido.objects.filter(pedido_id=pk).values("op_id"))
            | Q(ob__pedido_id=pk) | Q(orden_r__pedido_id=pk)
        )
        if sucursales is not None:  # EC-871: la sucursal de la SM (la de su OP)
            sm_qs = sm_qs.filter(sucursal_id__in=sucursales)
        salidas_maquila = _lista(
            sm_qs.order_by("id"),
            "id", "folio", "estatus", "fecha_envio", "fecha_recepcion", "total_piezas", "total",
            centro_confeccion_nombre=F("centro_confeccion__nombre"), op_folio=F("op__folio_op"),
            ob_folio=F("ob__folio_bordado"), or_folio=F("orden_r__folio_reflejante"),
        )
        if PERMISO_COSTOS_PRODUCCION not in permisos:
            for fila in salidas_maquila:
                fila["total"] = None
    pickings_qs = Picking.objects.filter(pedido_id=pk, empresa_id=empresa_id)
    despachos_qs = Despacho.objects.filter(packing__pedido_id=pk, packing__empresa_id=empresa_id)
    movimientos_qs = MovimientoInventario.objects.filter(empresa_id=empresa_id, activo=True)
    if sucursales is not None:
        pickings_qs = pickings_qs.filter(sucursal_id__in=sucursales)
        despachos_qs = despachos_qs.filter(packing__sucursal_id__in=sucursales)
        # Como ``MovimientoInventarioViewSet``: la sucursal del movimiento.
        movimientos_qs = movimientos_qs.filter(sucursal_id__in=sucursales)
    pickings = list(
        pickings_qs.select_related("almacen", "almacen_destino", "transferencia").order_by("id")
    )
    filas_picking = [
        {"id": p.pk, "folio": p.folio, "estado": p.estado, "almacen_actual": p.almacen_actual.nombre}
        for p in pickings
    ]
    # Movimientos del pedido: los ligados por FK (salida del despacho, etc.) y las
    # TR de sus pickings (alta y cada traslado) por ``Transferencia.picking``
    # (EC-916; antes un regex sobre ``observaciones``, texto libre en la API). La
    # TR, además, de la empresa y sucursal de su picking; y todo, de la empresa
    # del pedido y vigente.
    # #1258: las TR por subconsulta (``IN``) con la empresa como valor: mismas filas que
    # el JOIN por ``transferencia__picking__*`` y menos tiempo de planificación.
    filtro = Q(pedido_id=pk) | Q(
        transferencia_id__in=Transferencia.objects.filter(
            picking__pedido_id=pk, picking__empresa_id=empresa_id, empresa_id=empresa_id,
            sucursal_id=F("picking__sucursal_id"),
        ).values("pk")
    )
    movimientos = _lista(
        movimientos_qs.filter(filtro).order_by("id"),
        "id", "tipo_movimiento", "fecha_movimiento", "observaciones",
        transferencia_folio=F("transferencia__folio"), origen=F("transferencia__almacen_origen__nombre"),
        destino=F("transferencia__almacen_destino__nombre"),
    )
    despachos = _lista(
        despachos_qs.order_by("id"),
        "id", "guia", "envio_id", "packing_id", "estado", "motivo_cancelacion",
        "fecha_entrega",  # EC-979: entregado (null si no); entregado ya no se cancela
        packing_folio=F("packing__folio"),
    )
    envios = _lista(Envio.objects.filter(pedido_id=pk, empresa_id=empresa_id).order_by("id"), "id", "transportista_id")
    con_facturas = lee_seccion_finanzas(permisos, FacturaViewSet.codigo_lectura_seccion)
    con_cobros = lee_seccion_finanzas(permisos, CobroViewSet.codigo_lectura_seccion)
    if not (con_facturas and con_cobros) and puede_ver_contabilidad(user):  # #1310
        con_facturas = con_cobros = True
    facturas, cobros = _facturas_y_cobros(pedido, sucursales, con_facturas=con_facturas, con_cobros=con_cobros)
    sin_permiso = set()
    if not permisos.alguno(CODIGOS_COTIZACIONES + CODIGOS_PEDIDO_NEUTRO):
        sin_permiso.add("cotizaciones")
    if not permisos.alguno(CODIGOS_PRODUCCION_OP):
        sin_permiso.add("ordenes_produccion")
    return {
        "pre_ordenes": pre_ordenes,
        "salidas_maquila": salidas_maquila,
        "pickings": filas_picking,
        "movimientos_inventario": movimientos,
        "despachos": despachos,
        "envios": envios,
        "facturas": facturas,
        "cobros": cobros,
        **_bloques_de_pedido_documentos(
            pedido, alcance, sin_permiso, vendedor_id=None if _ve_toda_la_empresa(user) else user.pk,
        ),
    }


def _facturas_y_cobros(pedido, sucursales, *, con_facturas, con_cobros):
    """Facturas y cobros del pedido, solo de SU empresa (EC-916, #1203): una
    factura de otra empresa que apunta al pedido no es suya
    (``FacturaService.facturas_del_pedido``). Cobros: los vigentes (activos y no
    cancelados) aplicados a esas facturas, de la misma empresa. Sin permiso de su
    sección, null. ``sucursales`` (``None`` = todas): solo de ellas, con la regla de
    ``finanzas/scope.py`` (#753, #1078): un cobro con alguna línea de una factura de
    otra sucursal no se ve."""
    from finanzas.models import Cobro, CobroDetalle
    from finanzas.scope import cobros_de_sucursales
    from finanzas.services.factura_service import FacturaService

    facturas = cobros = None
    facturas_qs = FacturaService.facturas_del_pedido(pedido).filter(activo=True)
    if sucursales is not None:
        facturas_qs = facturas_qs.filter(sucursal_id__in=sucursales)
    if con_facturas:
        facturas = _lista(
            facturas_qs.order_by("id"),
            "id", "folio", "estatus", "fecha_emision", "total", moneda_codigo=F("moneda__codigo_iso"),
        )
    if not con_cobros:
        return facturas, cobros
    # ``moneda_codigo`` como en el detalle del pedido. ``Cobro.moneda`` es nullable
    # (cobros previos a EC-537): entonces la de su cuenta bancaria, que es la que
    # el servidor le fija. JOINs en la misma consulta, sin viajes por fila.
    # #1258: las mismas facturas que ``facturas_qs`` (regla de empresa, activas y de sus
    # sucursales), filtradas sobre ``cxc__factura__`` con la empresa del pedido como
    # valor: sin la subconsulta ni el JOIN a ``pedidos``, la planificación baja.
    de_las_facturas = q_factura_del_pedido("cxc__factura__", empresa_id=pedido.empresa_id) & Q(
        cxc__factura__pedido_id=pedido.pk, cxc__factura__activo=True,
    )
    if sucursales is not None:
        de_las_facturas &= Q(cxc__factura__sucursal_id__in=sucursales)
    lineas = CobroDetalle.objects.filter(
        de_las_facturas, cobro__empresa_id=pedido.empresa_id, cobro__activo=True,
    ).exclude(cobro__estatus=Cobro.Estatus.CANCELADO)
    if sucursales is not None:
        lineas = lineas.filter(cobro__in=cobros_de_sucursales(Cobro.objects.all(), sucursales).values("pk"))
    cobros = _lista(
        lineas.order_by("cobro_id"),
        "cobro_id", "importe_aplicado", folio=F("cobro__folio"), estatus=F("cobro__estatus"),
        fecha=F("cobro__fecha_cobro"), factura_folio=F("cxc__factura__folio"),
        moneda_codigo=Coalesce(
            F("cobro__moneda__codigo_iso"), F("cobro__cuenta_bancaria__moneda__codigo_iso"),
        ),
    )
    return facturas, cobros



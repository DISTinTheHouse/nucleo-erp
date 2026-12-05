"""Tablero de rotación de producto terminado para la junta semanal de planeación.

Por artículo (variante, o producto con ``agrupar=producto``) junta en memoria:

- **Venta**: piezas de pedidos de VENTA autorizados o en proceso (no muestras, ni
  pedidos de error, ni cancelados). Fecha de la venta = alta del pedido
  (``created_at``), no ``fecha_confirmacion``: esa es la fecha compromiso que
  captura mesa de control y puede ser futura (EC-875); solo sirve de respaldo si el
  pedido no tiene alta. Periodo = los últimos
  ``semanas × 7`` días locales completos, hoy incluido (empieza a medianoche, igual
  que las cubetas de ``serie_semanal``); periodo anterior = las ``semanas`` previas,
  para la tendencia. Nada posterior a ahora cuenta como venta.
- **Existencia**: suma de ``Existencia`` en los almacenes de la empresa (o del ``ambito``).
- **En proceso**: piezas ordenadas en OPs abiertas (pendiente, preparación, en
  producción, revisión o detenida).

Sobre eso calcula venta semanal, cobertura, clase ABC (Pareto por piezas del
periodo: A hasta 80 %, B hasta 95 %, C el resto y lo que no se vendió), resurtido
sugerido, un ``estado`` para decidir y cuánto se puede fabricar con la materia
prima en existencia según el BOM (``planeacion.services.capacidad``). Consultas fijas sin importar
cuántos artículos haya: todo va agrupado en la base y se cruza en Python; categoría, color y talla
se leen solo para las filas que se entregan (#1660).
"""

import math
from collections import defaultdict
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.db.models import Count, F, Max, Q, Sum
from django.db.models.functions import Coalesce, TruncDate
from django.utils import timezone

from catalogo.models import Producto, ProductoVariante
from inventarios.models import Existencia
from planeacion.services import capacidad
from produccion.models import OrdenProduccion, OrdenProduccionDetalle
from ventas.models import TIPO_PEDIDO_VENTA, Pedido, PedidoDetalleTalla

CODIGO_PRODUCTO_TERMINADO = "PT"
ESTATUS_PEDIDO_VENDIDO = (Pedido.ESTATUS_AUTORIZADA, Pedido.ESTATUS_EN_PROCESO)
E = OrdenProduccion.EstatusOrdenProduccion
ESTATUS_OP_ABIERTA = (E.PENDIENTE, E.PREPARACION, E.BORDANDO, E.REVISION, E.DETENIDO)

RESURTIR = "RESURTIR"
SOBREINVENTARIO = "SOBREINVENTARIO"
LENTO = "LENTO"
SIN_VENTA = "SIN_VENTA"
OK = "OK"
ESTADOS = (RESURTIR, SOBREINVENTARIO, LENTO, SIN_VENTA, OK)

ORDENAMIENTOS = {
    "vendido_periodo", "venta_semanal", "tendencia_pct", "existencia", "en_proceso", "disponible",
    "cobertura_semanas", "resurtido_sugerido", "dias_sin_venta", "ultima_venta",
    "nombre", "sku", "clase_abc", "fabricable_con_existencia",
}
CERO = Decimal("0")


def _num(valor):
    return Decimal(valor or 0)


def _medianoche_local(dia):
    return timezone.make_aware(datetime.combine(dia, time.min))


def _fila_vacia():
    return {"vendido": CERO, "anterior": CERO, "importe": defaultdict(lambda: CERO), "serie": None, "ultima": None,
            "pedidos": 0, "clientes": 0, "existencia": CERO, "en_proceso": CERO}


def _derivados(f, semanas, objetivo, hoy):
    """Venta, cobertura, resurtido e importes de una fila a partir de sus agregados."""
    venta_semanal = f["vendido"] / semanas
    disponible = f["existencia"] + f["en_proceso"]
    cobertura = (disponible / venta_semanal) if venta_semanal > 0 else None
    tendencia = ((f["vendido"] - f["anterior"]) / f["anterior"] * 100) if f["anterior"] > 0 else None
    dias = (hoy - timezone.localtime(f["ultima"]).date()).days if f["ultima"] else None
    resurtido = max(0, math.ceil(venta_semanal * objetivo - disponible)) if venta_semanal > 0 else 0
    return {
        "vendido_periodo": f["vendido"], "vendido_periodo_anterior": f["anterior"],
        "tendencia_pct": round(tendencia, 1) if tendencia is not None else None,
        "venta_semanal": round(venta_semanal, 2),
        "serie_semanal": f["serie"] or [0] * semanas,
        "pedidos": f["pedidos"], "clientes": f["clientes"],
        "ultima_venta": timezone.localtime(f["ultima"]).date() if f["ultima"] else None,
        "dias_sin_venta": dias,
        "existencia": f["existencia"], "en_proceso": f["en_proceso"], "disponible": disponible,
        "cobertura_semanas": round(cobertura, 1) if cobertura is not None else None,
        "resurtido_sugerido": resurtido,
        "importe_por_moneda": {m: v for m, v in sorted(f["importe"].items())},
        # Total solo si todo es de una moneda; con varias, ``null`` (ver ``importe_por_moneda``).
        "importe_vendido": next(iter(f["importe"].values())) if len(f["importe"]) == 1 else (
            CERO if not f["importe"] else None),
    }


def _capacidad(r, por_producto, bom, variantes_con_bom):
    """Capacidad de fabricación con la materia prima en existencia (BOM activo)."""
    r.update(capacidad.resumen_variante(None if por_producto else bom))
    if por_producto:
        r["tiene_bom"] = variantes_con_bom > 0
        r["variantes_con_bom"] = variantes_con_bom
        r["puede_fabricar_resurtido"] = None
        return
    r["puede_fabricar_resurtido"] = (
        r["fabricable_con_existencia"] >= r["resurtido_sugerido"]
        if r["resurtido_sugerido"] > 0 and r["fabricable_con_existencia"] is not None else None
    )


def _estado(r, objetivo, umbral):
    r.setdefault("participacion_pct", Decimal("0"))
    sin_venta = r["dias_sin_venta"] is None or r["dias_sin_venta"] >= umbral
    if sin_venta:
        r["estado"] = SIN_VENTA
    elif r["resurtido_sugerido"] > 0:
        r["estado"] = RESURTIR
    elif r["cobertura_semanas"] is not None and r["cobertura_semanas"] > 2 * objetivo:
        r["estado"] = SOBREINVENTARIO
    elif r["clase_abc"] == "C":
        r["estado"] = LENTO
    else:
        r["estado"] = OK
    # Candidato a descontinuar: sin venta en el umbral, o lento y cayendo.
    r["candidato_descontinuar"] = sin_venta or (
        r["estado"] in (LENTO, SOBREINVENTARIO) and r["tendencia_pct"] is not None and r["tendencia_pct"] < 0
    )


def _filtro_derivados(p):
    """Predicado de ``clase``/``estado``/``solo_candidatos``/``fabricacion`` (sobre derivados)."""
    fab = p.get("fabricacion")

    def incluye(r):
        if p.get("clase") and r["clase_abc"] != p["clase"]:
            return False
        if p.get("estado") and r["estado"] != p["estado"]:
            return False
        if p.get("solo_candidatos") and not r["candidato_descontinuar"]:
            return False
        if fab == "SIN_BOM":
            return not r["tiene_bom"]
        if fab == "ALCANZA":
            return r["puede_fabricar_resurtido"] is True
        if fab == "NO_ALCANZA":
            return r["puede_fabricar_resurtido"] is False
        return True

    return incluye


def _info(claves, por_producto, ident, variantes_por_clave):
    """Datos de catálogo de las filas que se entregan (solo esas: #1660)."""
    if por_producto:
        datos = {
            r["id"]: (r["categoria_producto_id"], r["categoria_producto__nombre"], None, None)
            for r in Producto.objects.filter(pk__in=[k[1] for k in claves]).values(
                "id", "categoria_producto_id", "categoria_producto__nombre")
        }
    else:
        datos = {
            r["id"]: (r["producto__categoria_producto_id"], r["producto__categoria_producto__nombre"],
                      r["color__nombre"], r["talla__nombre"])
            for r in ProductoVariante.objects.filter(pk__in=[k[1] for k in claves]).values(
                "id", "producto__categoria_producto_id", "producto__categoria_producto__nombre",
                "color__nombre", "talla__nombre")
        }
    info = {}
    for k in claves:
        producto_id, producto_nombre, sku, variante_id = ident[k]
        categoria_id, categoria_nombre, color, talla = datos[k[1]]
        info[k] = {
            "producto_id": producto_id, "producto_nombre": producto_nombre,
            "categoria_id": categoria_id, "categoria_nombre": categoria_nombre,
            "variante_id": variante_id, "sku": sku, "color": color, "talla": talla,
            "variantes": variantes_por_clave[k],
        }
    return info


def calcular(empresa, p, ambito=None, pagina=None, con_inertes=True):
    """``p``: parámetros ya validados (ver ``TableroRotacionParamsSerializer``).

    ``ambito``: ids de sucursal que acotan venta, existencia, en proceso y capacidad por igual
    (``?sucursal=`` o las sucursales permitidas del usuario); ``None`` = toda la empresa.

    ``pagina``: ``(inicio, fin)`` del orden final; ``filas`` trae solo ese tramo y
    ``count`` el total. ``con_inertes=False`` deja fuera de ``filas`` los artículos sin
    venta, existencia, OP ni BOM (no tienen resurtido; ``necesidades`` no los usa).

    #1660: el universo (53 mil variantes con el catálogo oficial) casi siempre es en
    su mayoría *inerte*: sin venta, existencia, OP abierta ni BOM, y todas esas filas
    valen lo mismo. Se calculan una vez como plantilla y solo se arman las filas que
    se entregan; ordenar y filtrar va sobre tuplas ligeras. Mismo resultado que armar
    cada fila (lo prueba ``TableroInertesEquivalenciaTests``)."""
    semanas, objetivo = p["semanas"], p["semanas_objetivo"]
    por_producto = p["agrupar"] == "producto"
    hoy = timezone.localdate()
    ahora = timezone.now()
    # Medianoche local del primer día del periodo: la serie agrupa por día local
    # (``hace = (hoy - dia) // 7`` en 0..semanas-1), así que una venta del día
    # frontera cuenta en ``vendido_periodo`` y en ``serie_semanal`` o en ninguno.
    desde = hoy - timedelta(days=7 * semanas - 1)
    inicio = _medianoche_local(desde)
    inicio_anterior = _medianoche_local(desde - timedelta(weeks=semanas))

    # 1) Universo: variantes activas de producto terminado activo de la empresa.
    variantes = ProductoVariante.objects.filter(
        empresa=empresa, activo=True, producto__activo=True, producto__tipo__codigo=CODIGO_PRODUCTO_TERMINADO,
    )
    if p.get("producto"):
        variantes = variantes.filter(producto_id=p["producto"])
    if p.get("categoria"):
        variantes = variantes.filter(producto__categoria_producto_id=p["categoria"])
    if p.get("buscar"):
        b = p["buscar"]
        variantes = variantes.filter(Q(sku__icontains=b) | Q(producto__nombre__icontains=b) | Q(nombre__icontains=b))
    # Solo lo que ordena y desempata; categoría, color y talla se leen para las
    # filas que se entregan (``_info``).
    universo = variantes.order_by("id").values_list("id", "producto_id", "producto__nombre", "sku")
    # Las demás consultas filtran por subconsulta, no por una lista de miles de ids.
    ids_variante = variantes.values("id")

    def clave(variante_id, producto_id):
        return ("p", producto_id) if por_producto else ("v", variante_id)

    # Claves en orden del universo (por id de variante; con ``agrupar=producto``, por la
    # primera variante de cada producto): el desempate del ABC depende de ese orden.
    ident = {}  # clave -> (producto_id, producto_nombre, sku, variante_id)
    variantes_por_clave = defaultdict(int)
    producto_de = {}
    for variante_id, producto_id, producto_nombre, sku in universo:
        producto_de[variante_id] = producto_id
        k = clave(variante_id, producto_id)
        if k not in ident:
            ident[k] = (producto_id, producto_nombre, None, None) if por_producto else (
                producto_id, producto_nombre, sku, variante_id)
        variantes_por_clave[k] += 1

    filas = {}  # solo las claves con algo: venta, existencia, OP o BOM

    def fila(variante_id):
        k = clave(variante_id, producto_de[variante_id])
        f = filas.get(k)
        if f is None:
            f = filas[k] = _fila_vacia()
        return f

    # 2) Venta: piezas por talla de pedido; clave por la variante de la talla.
    ventas = PedidoDetalleTalla.objects.filter(
        pedido_detalle__pedido__empresa=empresa,
        pedido_detalle__pedido__tipo_pedido=TIPO_PEDIDO_VENTA,
        pedido_detalle__pedido__estatus__in=ESTATUS_PEDIDO_VENDIDO,
        pedido_detalle__pedido__activo=True,
        variante_id__in=ids_variante,
    )
    if ambito is not None:
        ventas = ventas.filter(pedido_detalle__pedido__sucursal_id__in=ambito)
    # Fecha de venta = alta del pedido (EC-875); ``created_at`` admite NULL y solo
    # entonces se usa ``fecha_confirmacion``. El tope en ``ahora`` descarta una
    # confirmación futura alcanzada por ese respaldo: descuadraría la serie y dejaría
    # ``dias_sin_venta`` negativo.
    ventas = ventas.annotate(
        fecha=Coalesce("pedido_detalle__pedido__created_at", "pedido_detalle__pedido__fecha_confirmacion"),
    ).filter(fecha__lte=ahora)
    en_periodo = Q(fecha__gte=inicio)
    # 2a) Totales e indicadores por variante (toda la historia para la última venta).
    for r in ventas.values("variante_id").annotate(
        vendido=Sum("cantidad", filter=en_periodo),
        anterior=Sum("cantidad", filter=Q(fecha__gte=inicio_anterior, fecha__lt=inicio)),
        ultima=Max("fecha"),
        pedidos=Count("pedido_detalle__pedido", distinct=True, filter=en_periodo),
        clientes=Count("pedido_detalle__pedido__cliente", distinct=True, filter=en_periodo),
    ):
        f = fila(r["variante_id"])
        f["vendido"] += _num(r["vendido"])
        f["anterior"] += _num(r["anterior"])
        f["pedidos"] += r["pedidos"]  # con agrupar=producto es suma por variante (aprox.)
        f["clientes"] += r["clientes"]
        if r["ultima"] and (f["ultima"] is None or r["ultima"] > f["ultima"]):
            f["ultima"] = r["ultima"]
    # 2a-bis) Importe por moneda del pedido: nunca se suman monedas distintas.
    for r in ventas.filter(en_periodo).values("variante_id", "pedido_detalle__pedido__moneda__codigo_iso").annotate(
        importe=Sum(F("cantidad") * Coalesce("precio_unitario", "pedido_detalle__precio_unitario")),
    ):
        iso = r["pedido_detalle__pedido__moneda__codigo_iso"] or "S/M"
        fila(r["variante_id"])["importe"][iso] += _num(r["importe"])
    # 2b) Serie semanal del periodo (índice 0 = semana más antigua).
    for r in ventas.filter(en_periodo).annotate(dia=TruncDate("fecha")).values("variante_id", "dia").annotate(
        piezas=Sum("cantidad"),
    ):
        f = fila(r["variante_id"])
        if f["serie"] is None:
            f["serie"] = [0] * semanas
        hace = (hoy - r["dia"]).days // 7
        if 0 <= hace < semanas:
            f["serie"][semanas - 1 - hace] += int(r["piezas"] or 0)

    # 3) Existencia en los almacenes de la empresa (o del ámbito).
    existencias = Existencia.objects.filter(almacen__empresa=empresa, producto_variante_id__in=ids_variante)
    if ambito is not None:
        existencias = existencias.filter(almacen__sucursal_id__in=ambito)
    for r in existencias.values("producto_variante_id").annotate(total=Sum("cantidad")):
        fila(r["producto_variante_id"])["existencia"] += _num(r["total"])

    # 4) En proceso: piezas en OPs abiertas.
    en_proceso = OrdenProduccionDetalle.objects.filter(
        op__empresa=empresa, op__activo=True, op__estatus_op__in=ESTATUS_OP_ABIERTA,
        producto_variante_id__in=ids_variante,
    )
    if ambito is not None:
        en_proceso = en_proceso.filter(op__sucursal_id__in=ambito)
    for r in en_proceso.values("producto_variante_id").annotate(total=Sum("cantidad")):
        fila(r["producto_variante_id"])["en_proceso"] += _num(r["total"])

    # 5-6) Capacidad de fabricación con la materia prima en existencia (BOM activo).
    boms = capacidad.materiales(empresa, ids_variante, ambito)
    con_bom = defaultdict(int)
    for variante_id in boms:
        fila(variante_id)  # con BOM ya no es inerte
        con_bom[clave(variante_id, producto_de[variante_id])] += 1

    # Derivados de las filas con algo, en orden del universo, y la plantilla de las inertes.
    activas = [k for k in ident if k in filas]
    calc = {}
    for k in activas:
        r = calc[k] = _derivados(filas[k], semanas, objetivo, hoy)
        _capacidad(r, por_producto, boms.get(k[1]), con_bom[k])
    plantilla = _derivados(_fila_vacia(), semanas, objetivo, hoy)
    _capacidad(plantilla, por_producto, None, 0)
    plantilla["clase_abc"] = "C"
    n_inertes = len(ident) - len(filas)

    # Clase ABC sobre todo el universo filtrado (antes de clase/estado/paginación). Las
    # inertes no venden: clase C, como cualquier fila sin venta.
    total = sum((r["vendido_periodo"] for r in calc.values()), CERO)
    acumulado = CERO
    for r in sorted(calc.values(), key=lambda r: r["vendido_periodo"], reverse=True):
        if r["vendido_periodo"] <= 0 or total <= 0:
            r["clase_abc"] = "C"
            continue
        previo = acumulado / total
        acumulado += r["vendido_periodo"]
        r["clase_abc"] = "A" if previo < Decimal("0.80") else ("B" if previo < Decimal("0.95") else "C")
        r["participacion_pct"] = round(r["vendido_periodo"] / total * 100, 2)

    umbral = p["dias_sin_venta"]
    for r in calc.values():
        _estado(r, objetivo, umbral)
    _estado(plantilla, objetivo, umbral)

    def contar(pred):
        """Filas que cumplen ``pred``: las calculadas más, si la plantilla lo cumple, las inertes."""
        return sum(1 for r in calc.values() if pred(r)) + (n_inertes if pred(plantilla) else 0)

    importe_por_moneda = defaultdict(lambda: CERO)
    for r in calc.values():
        for m, v in r["importe_por_moneda"].items():
            importe_por_moneda[m] += v
    importe_por_moneda = {m: v for m, v in sorted(importe_por_moneda.items())}
    resumen = {
        "articulos": len(ident),
        "vendido_periodo": total,
        "vendido_periodo_anterior": sum((r["vendido_periodo_anterior"] for r in calc.values()), CERO),
        "existencia": sum((r["existencia"] for r in calc.values()), CERO),
        "en_proceso": sum((r["en_proceso"] for r in calc.values()), CERO),
        "resurtido_sugerido": sum(r["resurtido_sugerido"] for r in calc.values()),
        "importe_por_moneda": importe_por_moneda,
        "por_clase": {c: contar(lambda r, c=c: r["clase_abc"] == c) for c in "ABC"},
        "por_estado": {e: contar(lambda r, e=e: r["estado"] == e) for e in ESTADOS},
        "candidatos_descontinuar": contar(lambda r: r["candidato_descontinuar"]),
        "con_bom": contar(lambda r: r["tiene_bom"]),
        "resurtir_sin_bom": contar(lambda r: r["resurtido_sugerido"] > 0 and not r["tiene_bom"]),
        "resurtir_sin_material": contar(lambda r: r["puede_fabricar_resurtido"] is False),
    }
    ant = resumen["vendido_periodo_anterior"]
    resumen["tendencia_pct"] = round((total - ant) / ant * 100, 1) if ant > 0 else None

    # Filtros sobre derivados: a las inertes les aplica lo mismo que a la plantilla.
    incluye = _filtro_derivados(p)
    claves = [k for k in activas if incluye(calc[k])]
    if con_inertes and n_inertes and incluye(plantilla):
        claves += [k for k in ident if k not in filas]

    campo = p["ordering"].lstrip("-")
    desc = p["ordering"].startswith("-")
    campo_real = "producto_nombre" if campo == "nombre" else campo

    def valor(k):
        if campo_real == "producto_nombre":
            return ident[k][1]
        if campo_real == "sku":
            return ident[k][2]
        return (calc.get(k) or plantilla)[campo_real]

    # Orden total (producto_id, variante_id al final) para que la paginación sea estable.
    def desempate(k):
        producto_id, producto_nombre, sku, variante_id = ident[k]
        return (producto_nombre or "", sku or "", producto_id, variante_id or 0)

    con_valor, sin_valor = [], []
    for k in claves:
        v = valor(k)
        if v is None:
            sin_valor.append((desempate(k), k))
        else:
            con_valor.append(((v, *desempate(k)), k))
    con_valor.sort(key=lambda e: e[0], reverse=desc)
    sin_valor.sort(key=lambda e: e[0])
    orden = [k for _, k in con_valor] + [k for _, k in sin_valor]  # los nulos siempre al final
    entregar = orden[pagina[0]:pagina[1]] if pagina is not None else orden

    info = _info(entregar, por_producto, ident, variantes_por_clave)
    filas_out = []
    for k in entregar:
        r = calc.get(k)
        if r is None:  # inerte: copia de la plantilla con su propia serie e importes
            r = {**plantilla, "serie_semanal": [0] * semanas, "importe_por_moneda": {}}
        filas_out.append({**info[k], **r})

    return {
        "parametros": {
            "semanas": semanas, "semanas_objetivo": objetivo, "dias_sin_venta": umbral,
            "agrupar": p["agrupar"], "desde": desde, "hasta": hoy,
        },
        "resumen": resumen,
        "count": len(orden),
        "filas": filas_out,
        "boms": boms,
    }

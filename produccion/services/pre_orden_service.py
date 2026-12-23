"""Pre-orden de producción de Fabricación especial.

Flujo: el BOM de una variante de producción de muestra crea/actualiza la
pre-orden del pedido (``sincronizar_pre_orden``) → almacén confirma existencias
(``confirmar_existencias``; cada material que falta queda como
``compras.NecesidadCompra``) → compras consolida necesidades en OC → al recibir
se reparten (``repartir_recepcion_oc``) y ``recalcular`` mueve la pre-orden entre
Faltan materiales / En compra / Lista para producir → ``crear-op`` la convierte.

No aparta material: la existencia es la de hoy en los almacenes de la sucursal
de la pre-orden (el mismo alcance con el que ``OrdenProduccionService`` descuenta).
"""
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.db import models, transaction
from django.db.models import Exists, OuterRef, Q, Subquery, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from catalogo.models import Producto, ProductoVariante, VarianteProductoProduccion
from inventarios.models import Existencia
from produccion.models import BomDetalle, OrdenProduccion, PreOrdenEvento, PreOrdenProduccion, PreOrdenProduccionDetalle
from ventas.models import Pedido, PedidoDetalleTalla
from ventas.services.sku_produccion_service import detalles_de_muestra
from nucleo.motivo import exigir_largo_motivo

E = PreOrdenProduccion.Estatus
EV = PreOrdenEvento.Evento
ABIERTAS = (E.PENDIENTE_VALIDAR, E.FALTAN_MATERIALES, E.EN_COMPRA, E.LISTA)
# Estatus que se recalculan solos (ya validados por almacén).
RECALCULABLES = (E.FALTAN_MATERIALES, E.EN_COMPRA, E.LISTA)
CANCELABLES = (E.PENDIENTE_ACEPTAR, *ABIERTAS)
Q4 = Decimal("0.0001")
EPS = Decimal("0.0001")
CERO = Decimal("0")
DIAS_AMARILLO = 3

# Motivos por los que ``crear-op`` no liga a la OP un pedido del resurtido (#1367).
OMISION_CANCELADO = "cancelado"
OMISION_BAJA = "dado de baja"
OMISION_OTRA_SUCURSAL = "de otra sucursal"


def motivo_omision(estatus, activo, sucursal_id, sucursal_pre_id):
    """Por qué ``crear-op`` no liga un pedido del resurtido a la OP, o ``None`` si
    se liga. En este orden: cancelado, dado de baja, de otra sucursal. La usan
    ``crear-op`` y la vista previa de ``pedidos_vinculados`` (EC-980); sin consultas."""
    if estatus == Pedido.ESTATUS_CANCELADO:
        return OMISION_CANCELADO
    if not activo:
        return OMISION_BAJA
    if sucursal_id != sucursal_pre_id:
        return OMISION_OTRA_SUCURSAL
    return None


# ``pedidos_omitidos_fuente`` de la pre-orden (EC-980): de dónde sale ``motivo_omision``.
FUENTE_VISTA_PREVIA = "vista_previa"  # abierta: con el estado de hoy de cada pedido
FUENTE_REGISTRADA = "registrada"  # lo que guardó ``crear-op`` (``pedidos_omitidos``)
FUENTE_SIN_REGISTRO = "sin_registro"  # se convirtió antes de que se guardara


def fuente_omisiones(pre, convertida_alguna_vez):
    """``FUENTE_*`` o ``None`` si no aplica (origen pedido, rechazada, cancelada sin
    haberse convertido). ``convertida_alguna_vez``: tuvo evento ``op_creada`` (el
    ``op`` se pierde si la OP se da de baja); solo se consulta en la cancelada sin registro."""
    if pre.origen != PreOrdenProduccion.Origen.RESURTIDO:
        return None
    if pre.pedidos_omitidos is not None:
        return FUENTE_REGISTRADA
    if pre.estatus in CANCELABLES:
        return FUENTE_VISTA_PREVIA
    if pre.estatus == E.CONVERTIDA or (pre.estatus == E.CANCELADA and convertida_alguna_vez):
        return FUENTE_SIN_REGISTRO
    return None


# --------------------------------------------------------------------------- utilidades

# Áreas a avisar por evento (rol de departamento -> ``crear_notificacion_por_rol``).
AVISOS = {
    "creada": (("almacen", "Pre-orden por validar"),),
    "por_aceptar": (("produccion", "Resurtido por aceptar"),),
    "aceptada": (("almacen", "Pre-orden por validar"),),
    "necesidad_enviada": (("compras", "Faltantes de pre-orden"),),
    "oc_autorizada": (("produccion", "OC de faltantes autorizada"),),  # #1317
    "material_recibido": (("produccion", "Material recibido"),),
    "lista": (("produccion", "Pre-orden lista para producir"),),
    "regreso_consumo": (("almacen", "Pre-orden regresó por consumo"), ("produccion", "Pre-orden regresó por consumo")),
    "semaforo_rojo": (("produccion", "Pre-orden en rojo"), ("compras", "Pre-orden en rojo")),
}
ROL_AREA = {"almacen": "almacen-mp", "compras": "compras", "produccion": "produccion"}


def avisar(pre, tipo, mensaje):
    """Notificaciones a las áreas de ``AVISOS[tipo]``, al confirmar la transacción."""
    from notificaciones.services.notificacion_service import crear_notificacion_por_rol
    avisos = AVISOS.get(tipo)
    if not avisos:
        return
    ref = referencia(pre)
    data = {"pre_orden": pre.pk, "pedido": pre.pedido_id, "origen": pre.origen, "url": f"/produccion/pre-ordenes/{pre.pk}"}

    def _enviar():
        for area, titulo in avisos:
            crear_notificacion_por_rol(
                pre.empresa, ROL_AREA[area], f"{titulo}: {ref}", mensaje or titulo,
                "produccion", f"pre_orden_{tipo}", data=data,
            )
    transaction.on_commit(_enviar)


#: Largo de ``PreOrdenEvento.descripcion`` (``max_length``); ``evento()`` corta ahí.
LARGO_DESCRIPCION_EVENTO = 500


def evento(pre, tipo, usuario=None, descripcion=""):
    PreOrdenEvento.objects.create(
        pre_orden=pre, evento=tipo, usuario=usuario if getattr(usuario, "pk", None) else None,
        descripcion=(descripcion or "")[:LARGO_DESCRIPCION_EVENTO],
    )
    clave = str(tipo)
    if clave == "creada" and pre.estatus == E.PENDIENTE_ACEPTAR:
        clave = "por_aceptar"
    avisar(pre, clave, descripcion)


def _semaforo_rojo(pre):
    """``True`` si la pre-orden está en rojo. Usa ``pre.fem`` si viene anotada
    (``PreOrdenProduccionViewSet.get_queryset``, mismo predicado); si no, la consulta."""
    from compras.models import NecesidadCompra as N
    if hasattr(pre, "fem"):
        fem = pre.fem
    else:
        fem = (
            N.objects.filter(pre_orden=pre, estatus=N.Estatus.EN_OC, orden_compra__fecha_entrega_estimada__isnull=False)
            .order_by("-orden_compra__fecha_entrega_estimada")
            .values_list("orden_compra__fecha_entrega_estimada", flat=True).first()
        )
    return semaforo(pre.estatus, pre.materiales_faltantes, fem, compromiso(pre)) == "rojo"


def revisar_semaforo(pre):
    """Avisa una vez cuando la pre-orden entra a rojo; se rearma al salir."""
    if pre.estatus not in RECALCULABLES:
        return
    rojo = _semaforo_rojo(pre)
    if rojo != pre.semaforo_rojo_avisado:
        pre.semaforo_rojo_avisado = rojo
        pre.save(update_fields=["semaforo_rojo_avisado", "updated_at"])
        if rojo:
            avisar(pre, "semaforo_rojo",
                   f"El material llega después de la fecha compromiso. Faltan {pre.materiales_faltantes} material(es).")


def _cambiar_estatus(pre, nuevo, campos=None):
    """Pone ``nuevo`` y sella ``estatus_desde``; devuelve los campos a guardar."""
    campos = list(campos or [])
    if nuevo != pre.estatus:
        pre.estatus = nuevo
        pre.estatus_desde = timezone.now()
        campos += ["estatus", "estatus_desde"]
    return campos


def fecha_compromiso(pedido):
    from ventas.services.clasificacion_service import rango_fecha_entrega
    return rango_fecha_entrega(pedido)[1] if pedido else None


def compromiso(pre):
    """Fecha compromiso de la pre-orden: la capturada (resurtido) o la del pedido."""
    return pre.fecha_compromiso or fecha_compromiso(pre.pedido if pre.pedido_id else None)


def referencia(pre):
    """Texto para mostrar el origen: ``pedido P-…`` o ``Resurtido · SKU``."""
    if pre.origen == PreOrdenProduccion.Origen.RESURTIDO:
        return f"Resurtido #{pre.pk}"  # siempre el folio de la pre-orden: distingue un resurtido de otro
    return f"pedido {getattr(pre.pedido, 'folio', None) or pre.pedido_id}"


def semaforo(estatus, faltantes, fecha_estimada, compromiso):
    """``verde`` | ``amarillo`` | ``rojo`` (``None`` si está cancelada).

    Sin faltantes (o convertida) → verde. Con faltantes: sin fecha estimada del
    material → amarillo; la fecha estimada pasa del compromiso → rojo; llega a
    menos de 3 días del compromiso → amarillo; si no → verde.
    """
    if estatus == E.CANCELADA:
        return None
    if estatus == E.CONVERTIDA or (estatus != E.PENDIENTE_VALIDAR and not faltantes):
        return "verde"
    if not faltantes:
        return "verde"
    if fecha_estimada is None or compromiso is None:
        return "amarillo"
    if fecha_estimada > compromiso:
        return "rojo"
    if fecha_estimada > compromiso - timedelta(days=DIAS_AMARILLO):
        return "amarillo"
    return "verde"


#: Orden de la columna "Material" de la tabla de pre-órdenes (EC-1063): rojo,
#: amarillo, verde y al final sin semáforo (cancelada). Sin semáforo es ``None``
#: (NULL en SQL): el listado pone los NULL al final en ambas direcciones. Con un
#: rango propio (9), ``-semaforo`` mandaba las canceladas al principio (#1783).
RANGO_SEMAFORO = {"rojo": 0, "amarillo": 1, "verde": 2, None: None}


def semaforo_rango_sql(fecha_estimada, compromiso_expr):
    """Gemela SQL de ``RANGO_SEMAFORO[semaforo(...)]`` (EC-1063), para ordenar el
    listado por ``semaforo`` en la consulta. ``fecha_estimada`` y ``compromiso_expr``
    son expresiones (``fem`` y ``_compromiso_pre_orden()`` en la vista). Mismas
    ramas que ``semaforo``: cancelada → NULL (#1783); convertida o sin faltantes →
    verde; sin alguna de las dos fechas → amarillo; material después del
    compromiso → rojo; a menos de ``DIAS_AMARILLO`` días → amarillo; si no, verde."""
    from django.db.models import Case, DateField, Func, IntegerField, Value, When
    from django.db.models.lookups import GreaterThan, IsNull

    def rango(valor):
        return Value(RANGO_SEMAFORO[valor], output_field=IntegerField())

    # ``fem > compromiso - DIAS_AMARILLO`` ⇔ ``fem + DIAS_AMARILLO > compromiso`` (``date + int``).
    fem_mas_margen = Func(fecha_estimada, template=f"(%(expressions)s + {int(DIAS_AMARILLO)})",
                          output_field=DateField())
    return Case(
        When(estatus=E.CANCELADA, then=rango(None)),
        When(Q(estatus=E.CONVERTIDA) | Q(materiales_faltantes=0), then=rango("verde")),
        When(Q(IsNull(fecha_estimada, True)) | Q(IsNull(compromiso_expr, True)), then=rango("amarillo")),
        When(GreaterThan(fecha_estimada, compromiso_expr), then=rango("rojo")),
        When(GreaterThan(fem_mas_margen, compromiso_expr), then=rango("amarillo")),
        default=rango("verde"), output_field=IntegerField(),
    )


def pre_orden_abierta(pedido_id, lock=False):
    qs = PreOrdenProduccion.objects.filter(pedido_id=pedido_id, estatus__in=ABIERTAS)
    if lock:
        qs = qs.select_for_update()
    return qs.first()


# --------------------------------------------------------------------------- requeridos

def requeridos(pre_ids, empresa_id):
    """``{pre_id: {(producto_id, variante_id): {requerido, nombre, codigo, unidad,
    unidad_id}}}`` para varias pre-órdenes en 2 consultas (renglones + BOM vigente).
    El material es el componente con el color que pide el BOM
    (``componente_variante``; ``None`` = sin color)."""
    # Llave de variante: ("vp", id) muestra de pedido o ("pv", id) catálogo (resurtido).
    piezas = defaultdict(dict)
    for pid, vid, pvid, cant in PreOrdenProduccionDetalle.objects.filter(pre_orden_id__in=list(pre_ids), tipo_linea="fabricado").values_list(
        "pre_orden_id", "variante_produccion_id", "producto_variante_id", "cantidad"
    ):
        piezas[pid][("vp", vid) if vid else ("pv", pvid)] = Decimal(str(cant))
    vps = {v for d in piezas.values() for t, v in d if t == "vp"} - {None}
    pvs = {v for d in piezas.values() for t, v in d if t == "pv"} - {None}
    # Un renglón de catálogo toma cualquier BOM activo de su variante, también el de
    # una muestra dada de alta en catálogo (que trae las dos FK): la misma regla que
    # ``boms_que_fabrican`` (EC-1130). Ese BOM puede servir a la vez a un renglón de
    # muestra ("vp") y a uno de catálogo ("pv"), así que cuenta para las dos llaves.
    filas = list(
        BomDetalle.objects.filter(
            Q(bom__variante_produccion_id__in=list(vps)) | Q(bom__producto_variante_id__in=list(pvs)),
            bom__activo=True, bom__empresa_id=empresa_id, activo=True, componente__isnull=False,
        ).values(
            "bom_id", "bom__variante_produccion_id", "bom__producto_variante_id", "componente_id", "componente__nombre",
            "componente__codigo", "componente__cod_proscai", "unidad_id", "unidad__clave", "cantidad", "desperdicio",
            "componente_variante_id", "componente_variante__sku", "componente_variante__cod_proscai",
            "componente_variante__color__nombre",
        )
    )
    por_llave = defaultdict(list)
    for f in filas:
        if f["bom__variante_produccion_id"] in vps:
            por_llave[("vp", f["bom__variante_produccion_id"])].append(f)
        if f["bom__producto_variante_id"] in pvs:
            por_llave[("pv", f["bom__producto_variante_id"])].append(f)
    # BOM vigente por variante: el más reciente activo (mismo criterio que el onboarding de OP).
    por_variante = {}
    for llave, renglones in por_llave.items():
        vigente = max(f["bom_id"] for f in renglones)
        por_variante[llave] = [f for f in renglones if f["bom_id"] == vigente]
    out = {}
    for pid, vs in piezas.items():
        req = {}
        for vid, n in vs.items():
            for f in por_variante.get(vid, []):
                factor = Decimal("1") + Decimal(str(f["desperdicio"] or 0)) / Decimal("100")
                cant = (n * Decimal(str(f["cantidad"] or 0)) * factor).quantize(Q4, ROUND_HALF_UP)
                material = (f["componente_id"], f["componente_variante_id"])
                m = req.get(material)
                if m is None:
                    m = req[material] = {
                        "producto_id": f["componente_id"],
                        # El color que pide el BOM; ``None`` = cualquier existencia del material.
                        "producto_variante_id": f["componente_variante_id"],
                        # ``cod_proscai`` y, sin él, ``codigo`` (``Producto.clave_material_de``, #1689).
                        "codigo": Producto.clave_material_de(f["componente__codigo"], f["componente__cod_proscai"]),
                        "nombre": f["componente__nombre"],
                        "unidad": (f["unidad__clave"] or "").upper(),
                        "unidad_id": f["unidad_id"],
                        "requerido": CERO,
                    }
                    if f["componente_variante_id"] is not None:
                        # Con color: el código de artículo de la variante y "Material - Color".
                        m["codigo"] = ProductoVariante.clave_material_de(
                            f["componente_variante__sku"], f["componente_variante__cod_proscai"])
                        m["nombre"] = ProductoVariante.nombre_material_de(
                            f["componente__nombre"], f["componente_variante__color__nombre"])
                m["requerido"] += cant
        out[pid] = req
    return out


def existencias_por_material(empresa_id, materiales, sucursal_id=None):
    """``{(producto_id, variante_id): cantidad}`` de los ``materiales`` pedidos. Sin
    color (``variante_id`` ``None``): el producto o cualquiera de sus variantes, como
    siempre; con color: solo esa variante, de donde la OP lo descuenta. 1 consulta."""
    materiales = list(materiales)
    if not materiales:
        return {}
    productos = list({p for p, _ in materiales})
    qs = Existencia.objects.filter(almacen__empresa_id=empresa_id)
    if sucursal_id is not None:
        qs = qs.filter(almacen__sucursal_id=sucursal_id)
    por_producto, por_variante = defaultdict(lambda: CERO), defaultdict(lambda: CERO)
    for pid, vid, t in (
        qs.filter(Q(producto_id__in=productos) | Q(producto_variante__producto_id__in=productos))
        .annotate(pid=Coalesce("producto_id", "producto_variante__producto_id"))
        .values("pid", "producto_variante_id").annotate(t=Sum("cantidad"))
        .values_list("pid", "producto_variante_id", "t")
    ):
        t = Decimal(str(t or 0))
        por_producto[pid] += t
        if vid is not None:
            por_variante[vid] += t
    return {(p, v): por_producto[p] if v is None else por_variante[v] for p, v in materiales}


def en_transito_por_material(empresa_id, materiales, sucursal_id=None):
    """``{(producto_id, variante_id): cantidad}`` pedida en OC autorizadas/parciales
    activas y aún no recibida (neto de recepciones no canceladas). Sin color: todos
    los renglones del producto, como siempre; con color: los de esa variante. 1 consulta."""
    from compras.models import OrdenCompra, OrdenCompraDetalle, Recepcion, RecepcionDetalle
    materiales = list(materiales)
    if not materiales:
        return {}
    productos = list({p for p, _ in materiales})
    num = models.DecimalField(max_digits=18, decimal_places=4)
    recibido = Coalesce(
        Subquery(
            RecepcionDetalle.objects.filter(orden_compra_detalle_id=OuterRef("pk"), recepcion__activo=True)
            .exclude(recepcion__estatus=Recepcion.EstatusRecepcion.CANCELADA)
            .order_by().values("orden_compra_detalle_id").annotate(t=Sum("cantidad_recibida")).values("t")[:1],
            output_field=num,
        ),
        Decimal("0"), output_field=num,
    )
    qs = OrdenCompraDetalle.objects.filter(
        producto_id__in=productos, orden_compra__empresa_id=empresa_id, orden_compra__activo=True,
        orden_compra__estatus__in=[
            OrdenCompra.EstatusOrdenCompra.AUTORIZADA, OrdenCompra.EstatusOrdenCompra.PARCIALMENTE_RECIBIDA,
        ],
    )
    if sucursal_id is not None:
        qs = qs.filter(orden_compra__sucursal_id=sucursal_id)
    por_producto, por_variante = defaultdict(lambda: CERO), defaultdict(lambda: CERO)
    for pid, vid, cant, rec in qs.annotate(rec=recibido).values_list(
        "producto_id", "producto_variante_id", "cantidad", "rec"
    ):
        pendiente = max(Decimal(str(cant or 0)) - Decimal(str(rec or 0)), CERO)
        por_producto[pid] += pendiente
        if vid is not None:
            por_variante[(pid, vid)] += pendiente
    return {(p, v): por_producto[p] if v is None else por_variante[(p, v)] for p, v in materiales}


def materiales(pre):
    """Por material: ``requerido`` (Σ BOM × piezas, con desperdicio, como el
    consumo de la OP), ``existencia``, ``en_transito``, ``comprometido`` (lo que
    piden las otras pre-órdenes abiertas de la sucursal), ``faltante`` =
    requerido − existencia y ``faltante_real`` = requerido − existencia −
    en tránsito. 6 consultas."""
    # Prioridad: las de pedido ganan. Una pre-orden de pedido no cuenta lo que
    # piden los resurtidos; un resurtido descuenta de la existencia lo que piden
    # las de pedido, así nunca queda Lista con material de un cliente.
    resurtido = pre.origen == PreOrdenProduccion.Origen.RESURTIDO
    otras_qs = PreOrdenProduccion.objects.filter(
        empresa_id=pre.empresa_id, sucursal_id=pre.sucursal_id, estatus__in=ABIERTAS,
    ).exclude(pk=pre.pk)
    if not resurtido:
        otras_qs = otras_qs.exclude(origen=PreOrdenProduccion.Origen.RESURTIDO)
    otras = dict(otras_qs.values_list("pk", "origen"))
    reqs = requeridos([pre.pk, *otras], pre.empresa_id)
    req = reqs.get(pre.pk, {})
    comprometido = defaultdict(lambda: CERO)
    de_pedidos = defaultdict(lambda: CERO)
    for pid, origen in otras.items():
        for llave, m in reqs.get(pid, {}).items():
            if llave in req:
                comprometido[llave] += m["requerido"]
                if origen == PreOrdenProduccion.Origen.PEDIDO:
                    de_pedidos[llave] += m["requerido"]
    ex = existencias_por_material(pre.empresa_id, req, pre.sucursal_id)
    tr = en_transito_por_material(pre.empresa_id, req, pre.sucursal_id)
    # Como descuenta la OP: los materiales con color toman primero de su variante, y al
    # mismo material sin color le queda la existencia del producto menos eso.
    de_colores = defaultdict(lambda: CERO)
    for (prod, var), m in req.items():
        if var is not None:
            de_colores[prod] += min(m["requerido"], max(ex.get((prod, var), CERO), CERO))
    out = []
    for llave, m in sorted(req.items(), key=lambda x: x[1]["nombre"] or ""):
        e = max(ex.get(llave, CERO) - (de_colores[llave[0]] if llave[1] is None else CERO), CERO)
        if resurtido:
            e = max(e - de_pedidos[llave], CERO)
        t = tr.get(llave, CERO)
        out.append({
            **m, "existencia": e, "en_transito": t, "comprometido": comprometido[llave],
            "faltante": max(m["requerido"] - e, CERO),
            "faltante_real": max(m["requerido"] - e - t, CERO),
        })
    return out


def _faltan(mats):
    return [m for m in mats if m["faltante"] > EPS]


def nombre_necesidad(n):
    """Material de una ``NecesidadCompra`` de BOM (con ``producto`` y
    ``producto_variante__color`` cargados): con color, "Material - Color". La compra
    directa de un SKU de resurtido (``pre_orden_detalle``) sigue con el nombre del producto."""
    if n.producto_variante_id is None or n.pre_orden_detalle_id is not None:
        return n.producto.nombre
    return ProductoVariante.nombre_material_de(n.producto.nombre, n.producto_variante.color.nombre)


# --------------------------------------------------------------------------- necesidades

def _necesidades_activas(pre):
    from compras.models import NecesidadCompra as N
    # Solo las de materiales del BOM; las de compra directa de SKU van aparte.
    return N.objects.filter(pre_orden=pre, pre_orden_detalle__isnull=True, estatus__in=[N.Estatus.PENDIENTE, N.Estatus.EN_OC])


def _en_calidad(pre):
    """``{necesidad: cantidad}``: lo recibido de cada necesidad de la pre-orden (en OC o
    recibida) que sigue en Calidad (esperando inspección o en cuarentena): llegó, pero
    todavía no es existencia (EC-1155). De un
    renglón compartido, lo aprobado cubre primero a las necesidades más urgentes, el orden
    de ``repartir_recepcion_oc``. 1 consulta si no hay en OC ni recibidas; 6 si algo está
    en Calidad."""
    from compras.api.views import RecepcionViewSet
    from compras.models import NecesidadCompra as N
    from compras.services.calidad import pendiente_de_calidad
    renglones = set(N.objects.filter(
        pre_orden=pre, pre_orden_detalle__isnull=True, estatus__in=[N.Estatus.EN_OC, N.Estatus.RECIBIDA],
        orden_compra_detalle__isnull=False,
    ).values_list("orden_compra_detalle_id", flat=True))
    en_calidad = pendiente_de_calidad(renglones) if renglones else {}
    if not en_calidad:
        return {}
    recibido = RecepcionViewSet()._recibido_por_detalle("orden_compra_detalle_id", list(en_calidad))
    out, repartido = {}, defaultdict(lambda: CERO)
    for n in N.objects.filter(
        orden_compra_detalle_id__in=list(en_calidad),
        estatus__in=[N.Estatus.EN_OC, N.Estatus.RECIBIDA, N.Estatus.HUERFANA],
    ).order_by(models.F("fecha_requerida").asc(nulls_last=True), "id"):
        det = n.orden_compra_detalle_id
        inicio = repartido[det]
        repartido[det] = fin = inicio + n.cantidad_recibida
        pendiente = fin - max(inicio, recibido[det] - en_calidad[det])
        if pendiente > EPS and n.pre_orden_id == pre.pk and n.pre_orden_detalle_id is None:
            out[n] = pendiente
    return out


def _cobertura(pre):
    """``(activo, necesidades, netos)`` de las necesidades activas, por material (producto +
    el color que pide el BOM): cuánto cubren, cuáles son (las más nuevas primero) y cuánto
    cubre cada una. Una en OC cuenta por lo que falta recibir más lo que sigue en Calidad."""
    from compras.models import NecesidadCompra as N
    necesidades = defaultdict(list)
    activo = defaultdict(lambda: CERO)
    en_calidad = _en_calidad(pre)
    netos = {}
    for n in _necesidades_activas(pre).order_by("-id"):
        aprobado = n.cantidad_recibida - en_calidad.get(n, CERO)
        netos[n.pk] = max(n.cantidad - n.sobrante - aprobado, CERO)
        llave = (n.producto_id, n.producto_variante_id)
        activo[llave] += netos[n.pk]
        necesidades[llave].append(n)
    # Una ya recibida que sigue en Calidad está comprada: no se vuelve a pedir (EC-1155).
    for n, cantidad in en_calidad.items():
        if n.estatus == N.Estatus.RECIBIDA:
            activo[(n.producto_id, n.producto_variante_id)] += cantidad
    return activo, necesidades, netos


def por_comprar(pre):
    """``{(producto, variante): cantidad}``: el faltante de cada material que ninguna
    necesidad activa cubre todavía; lo que ``_ajustar_necesidades`` pediría (#1953)."""
    activo = _cobertura(pre)[0]
    out = {}
    for m in materiales(pre):
        llave = (m["producto_id"], m.get("producto_variante_id"))
        falta = (m["faltante"] - activo[llave]).quantize(Q4)
        if falta > EPS:
            out[llave] = falta
    return out


def _ajustar_necesidades(pre, mats, usuario=None):
    """Iguala las necesidades activas de la pre-orden a sus faltantes: crea las
    que faltan (o la diferencia), reduce las pendientes que sobran y, si ya
    están en una OC, deja el excedente en ``sobrante`` sin tocar la OC.
    Una necesidad en OC cuenta por lo que falta recibir más lo que sigue en Calidad:
    lo aprobado ya es existencia y no es ``sobrante`` (EC-1155).
    Devuelve las necesidades creadas."""
    from compras.models import NecesidadCompra as N
    # Por material: producto + el color que pide el BOM (``producto_variante``).
    activo_por_prod, pendiente_por_prod, netos = _cobertura(pre)
    fecha_req = compromiso(pre)
    creadas = []
    faltante = {(m["producto_id"], m.get("producto_variante_id")): m for m in mats}
    # Orden fijo: las necesidades nacen siempre en el mismo orden.
    for prod in sorted(set(faltante) | set(activo_por_prod), key=lambda k: (k[0], k[1] or 0)):
        m = faltante.get(prod)
        falta = m["faltante"] if m else CERO
        diff = falta - activo_por_prod[prod]
        if diff > EPS:
            creadas.append(N.objects.create(
                empresa_id=pre.empresa_id, sucursal_id=pre.sucursal_id, producto_id=prod[0],
                producto_variante_id=prod[1],
                unidad_id=m["unidad_id"], cantidad=diff.quantize(Q4), pre_orden=pre, pedido_id=pre.pedido_id,
                fecha_requerida=fecha_req,
            ))
        elif diff < -EPS:
            sobra = -diff
            for n in pendiente_por_prod[prod]:  # primero las más nuevas
                if sobra <= EPS:
                    break
                quita = min(netos[n.pk], sobra)
                if n.estatus == N.Estatus.PENDIENTE:
                    n.cantidad -= quita
                    if n.cantidad <= EPS:
                        n.estatus = N.Estatus.CANCELADA
                    n.save(update_fields=["cantidad", "estatus", "updated_at"])
                else:
                    n.sobrante += quita
                    n.save(update_fields=["sobrante", "updated_at"])
                sobra -= quita
    if creadas:
        def texto(n):
            m = faltante[(n.producto_id, n.producto_variante_id)]
            return f"{m['nombre']}: {n.cantidad.normalize():f} {m['unidad']}".strip()
        evento(pre, EV.NECESIDAD_ENVIADA, usuario, "; ".join(texto(n) for n in creadas))
    return creadas


def _estatus_segun(pre, mats):
    if not _faltan(mats):
        return E.LISTA
    en_compra = _necesidades_activas(pre).exists() or _oc_flujo_anterior(pre) or _en_calidad(pre)
    return E.EN_COMPRA if en_compra else E.FALTAN_MATERIALES


def _oc_flujo_anterior(pre):
    """OC creada antes de las necesidades (``OrdenCompra.pre_orden``) que sigue
    abierta: la pre-orden sigue En compra."""
    from compras.models import OrdenCompra
    X = OrdenCompra.EstatusOrdenCompra
    return OrdenCompra.objects.filter(pre_orden_id=pre.pk, activo=True).exclude(
        estatus__in=[X.CANCELADA, X.RECIBIDA]).exists()


# --------------------------------------------------------------------------- flujo

def _tallas_con_bom(pedido_id):
    """``{variante_id: (pedido_detalle_id, cantidad)}``: tallas de muestra con
    cantidad > 0 cuya variante de producción activa tiene BOM activo con
    insumos. 2 consultas."""
    tallas = {
        (pd, t): c
        for pd, t, c in PedidoDetalleTalla.objects.filter(
            pedido_detalle__in=detalles_de_muestra().filter(pedido_id=pedido_id).values("pk"),
            cantidad__gt=0,
        ).values_list("pedido_detalle_id", "talla_id", "cantidad")
    }
    con_bom = BomDetalle.objects.filter(
        bom__variante_produccion_id=OuterRef("pk"), bom__activo=True, activo=True, componente__isnull=False,
    )
    out = {}
    for vid, pd, t in (
        VarianteProductoProduccion.objects.filter(activo=True, pedido_detalle__pedido_id=pedido_id)
        .filter(Exists(con_bom)).values_list("id", "pedido_detalle_id", "talla_id")
    ):
        cantidad = tallas.get((pd, t))
        if cantidad:
            out[vid] = (pd, Decimal(str(cantidad)))
    return out


@transaction.atomic
def sincronizar_pre_orden(pedido_id, usuario=None):
    """Crea o actualiza la pre-orden abierta del pedido con las tallas de muestra
    que ya tienen BOM. No crea una nueva si el pedido ya tiene una convertida
    en OP (para no duplicar producción). Si ya estaba validada, recalcula y
    ajusta sus necesidades de compra. Devuelve la pre-orden o ``None``."""
    pedido = (Pedido.objects.select_for_update().filter(pk=pedido_id)
              .only("id", "empresa_id", "sucursal_id", "estatus", "activo").first())
    # Un pedido cancelado o dado de baja ya no planea producción: cancelarlo cancela su
    # pre-orden (#1357) y un BOM o SKU de muestra posterior no debe crear otra.
    if pedido is None or pedido.estatus == Pedido.ESTATUS_CANCELADO or not pedido.activo:
        return None
    deseadas = _tallas_con_bom(pedido.pk)
    pre = pre_orden_abierta(pedido.pk, lock=True)
    nueva = pre is None
    if nueva:
        if not deseadas or PreOrdenProduccion.objects.filter(pedido=pedido, estatus=E.CONVERTIDA).exists():
            return None
        pre = PreOrdenProduccion.objects.create(
            empresa_id=pedido.empresa_id, sucursal_id=pedido.sucursal_id, pedido=pedido,
            estatus_desde=timezone.now(),
        )
    actuales = {d.variante_produccion_id: d for d in pre.detalles.all()}
    quitar = set(actuales) - set(deseadas)
    PreOrdenProduccionDetalle.objects.filter(pre_orden=pre, variante_produccion_id__in=quitar).delete()
    nuevos, cambios = [], len(quitar)
    for vid, (pd, cantidad) in deseadas.items():
        d = actuales.get(vid)
        if d is None:
            nuevos.append(PreOrdenProduccionDetalle(
                pre_orden=pre, variante_produccion_id=vid, pedido_detalle_id=pd, cantidad=cantidad,
            ))
        elif d.cantidad != cantidad:
            d.cantidad = cantidad
            d.save(update_fields=["cantidad"])
            cambios += 1
    PreOrdenProduccionDetalle.objects.bulk_create(nuevos)
    if nueva:
        evento(pre, EV.CREADA, usuario, f"{len(nuevos)} talla(s) con BOM.")
    else:
        evento(pre, EV.BOM_EDITADO, usuario, f"{len(nuevos)} talla(s) nuevas, {cambios} modificada(s) o quitada(s).")
    mats = materiales(pre)
    if pre.estatus in RECALCULABLES:
        _ajustar_necesidades(pre, mats, usuario)
        recalcular(pre, mats, usuario=usuario)
    else:
        _guardar_faltantes(pre, mats)
    return pre


def _guardar_faltantes(pre, mats):
    n = len(_faltan(mats))
    if n != pre.materiales_faltantes:
        pre.materiales_faltantes = n
        pre.save(update_fields=["materiales_faltantes", "updated_at"])


def recalcular(pre, mats=None, motivo_regreso=None, usuario=None):
    """Mueve una pre-orden ya validada entre Faltan materiales / En compra /
    Lista para producir según las existencias de hoy y guarda el conteo de
    faltantes. Si estaba Lista y ya no alcanza, registra el ``regreso``."""
    mats = materiales(pre) if mats is None else mats
    if not mats and pre.origen == PreOrdenProduccion.Origen.RESURTIDO:
        return pre  # resurtido solo de compra: no hay materiales que recalcular
    faltantes = len(_faltan(mats))
    campos = []
    if faltantes != pre.materiales_faltantes:
        pre.materiales_faltantes = faltantes
        campos.append("materiales_faltantes")
    if pre.estatus in RECALCULABLES:
        antes = pre.estatus
        nuevo = _estatus_segun(pre, mats)
        campos = _cambiar_estatus(pre, nuevo, campos)
        if nuevo != antes and nuevo == E.LISTA:
            evento(pre, EV.LISTA, usuario, "Hay el 100% de los materiales.")
        elif nuevo != antes and antes != E.LISTA:
            evento(pre, EV.EXISTENCIAS_CONFIRMADAS, usuario,
                   f"Recalculada: {pre.get_estatus_display()}, faltan {faltantes} material(es).")
        if antes == E.LISTA and nuevo != E.LISTA:
            pre.regreso_fecha = timezone.now()
            pre.regreso_motivo = motivo_regreso or "Otra orden consumió el material."
            campos += ["regreso_fecha", "regreso_motivo"]
            evento(pre, EV.REGRESO_CONSUMO, usuario, pre.regreso_motivo + f" Faltan {faltantes} material(es).")
    if campos:
        pre.save(update_fields=[*campos, "updated_at"])
    revisar_semaforo(pre)
    return pre


def requiere_recalculo(pre, mats):
    """``True`` si ``recalcular(pre, mats)`` escribiría algo (EC-890).

    Lectura pura, con las mismas reglas que ``recalcular`` y ``revisar_semaforo``:
    el GET del detalle la usa para no bloquear ni escribir cuando nada cambió.
    """
    if not mats and pre.origen == PreOrdenProduccion.Origen.RESURTIDO:
        return False  # misma salida temprana que ``recalcular`` (#1182)
    if len(_faltan(mats)) != pre.materiales_faltantes:
        return True
    if pre.estatus not in RECALCULABLES:
        return False
    if _estatus_segun(pre, mats) != pre.estatus:
        return True
    return _semaforo_rojo(pre) != pre.semaforo_rojo_avisado


def recalcular_ids(ids, motivo_regreso=None):
    """Recalcula sobre filas bloqueadas, el mismo candado que el GET del detalle
    (#1181): una recepción de OC o un consumo de OP a la vez que un GET ya no
    duplican la transición ni sus eventos/avisos. Orden por pk: sin interbloqueos."""
    ids = sorted(set(ids))
    if not ids:
        return
    with transaction.atomic():
        filas = (PreOrdenProduccion.objects.filter(pk__in=ids, estatus__in=RECALCULABLES)
                 .select_related("pedido").select_for_update(of=("self",)).order_by("pk"))
        for pre in filas:
            recalcular(pre, motivo_regreso=motivo_regreso)


def recalcular_listas(empresa_id, sucursal_id, op=None, motivo=None):
    """Tras bajar existencia (consumo de una OP o reversa de calidad, #1375): las
    pre-órdenes Listas de la sucursal pueden haberse quedado sin material. Las de
    ``op`` no se recalculan."""
    if motivo is None and op is not None:
        motivo = f"La OP {op.folio_op} consumió el material."
    listas = PreOrdenProduccion.objects.filter(empresa_id=empresa_id, sucursal_id=sucursal_id, estatus=E.LISTA)
    if op is not None:  # ``exclude(op=None)`` dejaría fuera las que no tienen OP
        listas = listas.exclude(op=op)
    recalcular_ids(listas.values_list("pk", flat=True), motivo_regreso=motivo)


def repartir_recepcion_oc(oc_id):
    """Tras recibir una OC: lo recibido de cada renglón, menos lo que Calidad rechazó
    (sin la cuarentena, que sigue pendiente de Calidad; la regla del estatus de la OC), se reparte entre sus necesidades por
    ``fecha_requerida`` (la más urgente primero) y se recalculan las pre-órdenes con
    algo recibido. Corre al recibir y otra vez al inspeccionar Calidad, que es cuando
    entra la existencia."""
    from compras.api.views import RecepcionViewSet
    from compras.models import NecesidadCompra as N, OrdenCompra
    necs = list(
        N.objects.filter(orden_compra_id=oc_id, estatus__in=[N.Estatus.EN_OC, N.Estatus.RECIBIDA, N.Estatus.HUERFANA])
        .select_related("pre_orden", "producto", "producto_variante__color")
        .order_by(models.F("fecha_requerida").asc(nulls_last=True), "id")
    )
    oc = OrdenCompra.objects.filter(pk=oc_id).values("folio", "pre_orden_id").first() or {}
    afectadas = set()
    if necs:
        recibido = RecepcionViewSet()._recibido_por_detalle(
            "orden_compra_detalle_id", {n.orden_compra_detalle_id for n in necs} - {None})
        por_renglon = defaultdict(list)
        for n in necs:
            por_renglon[n.orden_compra_detalle_id].append(n)
        for det_id, lista in por_renglon.items():
            resto = recibido.get(det_id, CERO)
            for n in lista:
                asignado = min(max(resto, CERO), n.cantidad)
                resto -= asignado
                nuevo_est = n.estatus
                if n.estatus != N.Estatus.HUERFANA:
                    if asignado >= n.cantidad - EPS:
                        nuevo_est = N.Estatus.RECIBIDA
                    elif n.pre_orden.estatus == E.CANCELADA:
                        # ``cancelar`` no toca las ya recibidas: al rechazarlas Calidad (o
                        # cancelar la recepción) nadie espera la reposición (EC-1155).
                        nuevo_est = N.Estatus.HUERFANA
                    else:
                        nuevo_est = N.Estatus.EN_OC
                if asignado != n.cantidad_recibida or nuevo_est != n.estatus:
                    nuevo_recibido = asignado - n.cantidad_recibida
                    n.cantidad_recibida, n.estatus = asignado, nuevo_est
                    n.save(update_fields=["cantidad_recibida", "estatus", "updated_at"])
                    if nuevo_recibido > EPS and n.estatus != N.Estatus.HUERFANA:
                        evento(n.pre_orden, EV.MATERIAL_RECIBIDO, None,
                               f"{nombre_necesidad(n)}: {nuevo_recibido.normalize():f} (OC {oc.get('folio') or oc_id}).")
                # Aunque el reparto no cambie: la recepción marca lo recibido, pero la
                # existencia entra después, al aprobar Calidad, que vuelve a llamar aquí.
                # Sin esto la pre-orden no quedaba Lista hasta abrir su detalle (EC-1155).
                if n.cantidad_recibida > EPS and n.estatus != N.Estatus.HUERFANA:
                    afectadas.add(n.pre_orden_id)
    if oc.get("pre_orden_id"):  # OC de la versión anterior (una por pre-orden)
        afectadas.add(oc["pre_orden_id"])
    recalcular_ids(afectadas)


def eventos_oc(oc_id, tipo, usuario=None):
    """``oc_creada``/``oc_autorizada`` en cada pre-orden con necesidades en la OC."""
    from compras.models import NecesidadCompra as N, OrdenCompra
    oc = OrdenCompra.objects.filter(pk=oc_id).select_related("proveedor").first()
    if oc is None:
        return
    for pre in PreOrdenProduccion.objects.filter(necesidades__orden_compra_id=oc_id).distinct():
        evento(pre, tipo, usuario, f"OC {oc.folio or oc.pk}" + (f" con {oc.proveedor.nombre}" if oc.proveedor_id else "") + ".")


@transaction.atomic
def confirmar_existencias(pre_id, user):
    """Almacén confirma. Sin faltantes → Lista para producir. Con faltantes →
    una necesidad de compra por material (sin duplicar las activas) → En compra."""
    pre = PreOrdenProduccion.objects.select_for_update(of=("self",)).select_related("empresa", "pedido").get(pk=pre_id)
    if pre.estatus not in ABIERTAS:
        raise ValidationError({"estatus": f"La pre-orden está {pre.get_estatus_display().lower()}."})
    if not pre.detalles.exists():
        raise ValidationError({"detalles": "La pre-orden no tiene tallas con BOM."})
    mats = materiales(pre)
    creadas = _ajustar_necesidades(pre, mats, user)
    faltan = _faltan(mats)
    evento(pre, EV.EXISTENCIAS_CONFIRMADAS, user,
           f"{len(faltan)} material(es) con faltante." if faltan else "Sin faltantes.")
    antes = pre.estatus
    campos = _cambiar_estatus(pre, _estatus_segun(pre, mats))
    pre.materiales_faltantes = len(faltan)
    pre.fecha_confirmacion_existencias = timezone.now()
    pre.usuario_confirma = user
    pre.save(update_fields=[*campos, "materiales_faltantes", "fecha_confirmacion_existencias", "usuario_confirma", "updated_at"])
    if pre.estatus == E.LISTA and antes != E.LISTA:
        evento(pre, EV.LISTA, user, "Hay el 100% de los materiales.")
    return pre, mats, creadas


@transaction.atomic
def cancelar(pre_id, user, motivo=""):
    """Cancela y libera necesidades: las pendientes se cancelan; las que ya
    están en una OC quedan ``huerfana`` para que compras decida. ``motivo`` va al evento."""
    from compras.models import NecesidadCompra as N
    pre = PreOrdenProduccion.objects.select_for_update().get(pk=pre_id)
    # Convertida cuya OP se canceló: se puede cancelar también (queda la liga a la OP).
    # Convertida sin OP (la OP se dio de baja): también se puede cancelar (#1386).
    op_cancelada = (pre.estatus == E.CONVERTIDA and (pre.op_id is None or OrdenProduccion.objects.filter(
        pk=pre.op_id, estatus_op=OrdenProduccion.EstatusOrdenProduccion.CANCELADO).exists()))
    if pre.estatus not in CANCELABLES and not op_cancelada:
        raise ValidationError({"estatus": f"La pre-orden está {pre.get_estatus_display().lower()}."})
    liberadas = N.objects.filter(pre_orden=pre, estatus=N.Estatus.PENDIENTE).update(estatus=N.Estatus.CANCELADA, updated_at=timezone.now())
    huerfanas = N.objects.filter(pre_orden=pre, estatus=N.Estatus.EN_OC).update(estatus=N.Estatus.HUERFANA, updated_at=timezone.now())
    campos = _cambiar_estatus(pre, E.CANCELADA)
    pre.save(update_fields=[*campos, "updated_at"])
    evento(pre, EV.CANCELADA, user, f"{liberadas} necesidad(es) liberada(s), {huerfanas} huérfana(s) en OC." + (f" Motivo: {motivo}" if motivo else ""))
    pre._liberadas, pre._huerfanas = liberadas, huerfanas
    return pre


def descripcion_op_creada(folio_op, pedidos_omitidos):
    """``"OP OP-1. Pedidos omitidos: P-1 (cancelado), #12 (dado de baja) y 3 más."``:
    folio (o ``#id``) y motivo de los que quepan en ``LARGO_DESCRIPCION_EVENTO``; la
    lista completa queda en ``pedidos_omitidos``. Sin omitidos, ``"OP OP-1."``."""
    base = f"OP {folio_op}."
    partes = [f"{o['folio'] or '#' + str(o['id'])} ({o['motivo']})" for o in pedidos_omitidos]
    for n in range(len(partes), 0, -1):
        resto = len(partes) - n
        texto = f"{base} Pedidos omitidos: {', '.join(partes[:n])}" + (f" y {resto} más" if resto else "") + "."
        if len(texto) <= LARGO_DESCRIPCION_EVENTO:
            return texto
    return f"{base} Pedidos omitidos: {len(partes)}." if partes else base


def marcar_convertida(pre, op, user, pedidos_omitidos):
    """Convertida en OP. En un resurtido guarda ``pedidos_omitidos`` tal como lo
    devuelve ``crear-op`` (EC-980; en una de pedido queda ``null``: no aplica) y los
    lista en el evento ``op_creada``; misma transacción que la OP."""
    campos = _cambiar_estatus(pre, E.CONVERTIDA)
    pre.op = op
    if pre.origen == PreOrdenProduccion.Origen.RESURTIDO:
        pre.pedidos_omitidos = list(pedidos_omitidos)
    pre.save(update_fields=[*campos, "op", "pedidos_omitidos", "updated_at"])
    evento(pre, EV.OP_CREADA, user, descripcion_op_creada(op.folio_op, pedidos_omitidos))


# --------------------------------------------------------------------------- resurtido

@transaction.atomic
def crear_resurtido(user, sucursal, lineas, fecha_compromiso_, notas="", pedidos=()):
    """Resurtido de planeación (sin pedido): un documento con muchos SKUs de una
    sucursal. ``lineas`` = ``[(ProductoVariante, cantidad, tipo_linea)]``. Nace
    en Pendiente de aceptar; avisa a producción."""
    productos = {getattr(it, "producto_id", None) or it.pk for it, _, _ in lineas}
    pre = PreOrdenProduccion.objects.create(
        empresa_id=sucursal.empresa_id, sucursal=sucursal, origen=PreOrdenProduccion.Origen.RESURTIDO,
        producto_id=productos.pop() if len(productos) == 1 else None, usuario_crea=user if getattr(user, "pk", None) else None,
        fecha_compromiso=fecha_compromiso_, notas=notas or "", estatus=E.PENDIENTE_ACEPTAR, estatus_desde=timezone.now(),
    )
    from catalogo.models import ProductoVariante
    PreOrdenProduccionDetalle.objects.bulk_create([
        PreOrdenProduccionDetalle(
            pre_orden=pre, cantidad=cant, tipo_linea=tipo,
            **({"producto_variante": it} if isinstance(it, ProductoVariante) else {"producto": it}),
        )
        for it, cant, tipo in lineas
    ], batch_size=500)
    if pedidos:
        pre.pedidos.set(pedidos)
    fab = sum(1 for _, _, t in lineas if t == "fabricado")
    evento(pre, EV.CREADA, user, f"Resurtido: {len(lineas)} SKU(s) ({fab} fabricado(s), {len(lineas) - fab} de compra), "
                                 f"{sum(c for _, c, _ in lineas)} pieza(s).")
    return pre


@transaction.atomic
def aceptar(pre_id, user):
    """Producción acepta el resurtido: los SKUs de compra generan su necesidad
    directa; con fabricados pasa a Pendiente de validar (almacén), si no, a En compra."""
    from compras.models import NecesidadCompra as N
    pre = PreOrdenProduccion.objects.select_for_update(of=("self",)).select_related("empresa", "producto").get(pk=pre_id)
    if pre.estatus != E.PENDIENTE_ACEPTAR:
        raise ValidationError({"estatus": f"Solo se acepta una pre-orden Pendiente de aceptar (está {pre.get_estatus_display().lower()})."})
    detalles = list(pre.detalles.select_related("producto_variante__producto", "producto"))
    compra = [d for d in detalles if d.tipo_linea == "compra"]

    def prod(d):
        return d.producto_variante.producto if d.producto_variante_id else d.producto

    N.objects.bulk_create([
        N(empresa_id=pre.empresa_id, sucursal_id=pre.sucursal_id, producto_id=prod(d).pk,
          producto_variante_id=d.producto_variante_id, unidad_id=prod(d).unidad_medida_id,
          cantidad=d.cantidad, pre_orden=pre, pre_orden_detalle=d, fecha_requerida=compromiso(pre))
        for d in compra
    ], batch_size=500)
    nuevo = E.PENDIENTE_VALIDAR if len(compra) < len(detalles) else E.EN_COMPRA
    campos = _cambiar_estatus(pre, nuevo)
    pre.save(update_fields=[*campos, "updated_at"])
    evento(pre, EV.ACEPTADA, user, f"{len(detalles) - len(compra)} SKU(s) a fabricar, {len(compra)} de compra.")
    if compra:
        evento(pre, EV.NECESIDAD_ENVIADA, user, f"{len(compra)} SKU(s) de compra directa.")
    return pre


@transaction.atomic
def rechazar(pre_id, user, motivo):
    """Producción rechaza el resurtido con motivo; avisa a quien lo creó."""
    from notificaciones.services.notificacion_service import crear_notificacion_usuario
    motivo = (motivo or "").strip()
    if not motivo:
        raise ValidationError({"motivo": "Indica el motivo del rechazo."})
    exigir_largo_motivo(motivo)
    pre = PreOrdenProduccion.objects.select_for_update(of=("self",)).select_related("empresa", "producto").get(pk=pre_id)
    if pre.estatus != E.PENDIENTE_ACEPTAR:
        raise ValidationError({"estatus": f"Solo se rechaza una pre-orden Pendiente de aceptar (está {pre.get_estatus_display().lower()})."})
    pre.motivo_rechazo = motivo
    campos = _cambiar_estatus(pre, E.RECHAZADA, ["motivo_rechazo"])
    pre.save(update_fields=[*campos, "updated_at"])
    evento(pre, EV.RECHAZADA, user, pre.motivo_rechazo)
    if pre.usuario_crea_id:
        data = {"pre_orden": pre.pk, "pedido": None, "origen": pre.origen, "url": f"/produccion/pre-ordenes/{pre.pk}"}
        transaction.on_commit(lambda: crear_notificacion_usuario(
            pre.empresa, pre.usuario_crea_id, f"Resurtido rechazado: pre-orden {pre.pk}", pre.motivo_rechazo,
            "produccion", "pre_orden_rechazada", data=data,
        ))
    return pre


def boms_que_fabrican(empresa_id):
    """BOM activos con materiales de la empresa ligados a una variante de catálogo:
    la variante que tiene uno se fabrica. Una sola regla para ``clasificar_variantes``
    y ``?tipo_linea=`` de ``catalogo-resurtido`` (#1727).

    Incluye el BOM de una muestra dada de alta en catálogo (``variante_produccion`` y
    ``producto_variante``, EC-1130): esa muestra se puede resurtir. Una muestra sin
    catálogo no tiene ``producto_variante`` y queda fuera. ``requeridos`` toma los
    mismos BOM para los renglones de catálogo."""
    from produccion.models import ListaMaterialBom
    # Las dos condiciones del renglón en el mismo ``filter``: las cumple el mismo material.
    return ListaMaterialBom.objects.filter(
        empresa_id=empresa_id, activo=True, producto_variante__isnull=False,
        materia_prima_detalle__activo=True, materia_prima_detalle__componente__isnull=False,
    )


def clasificar_variantes(empresa_id, variantes):
    """``{variante_id: "fabricado" | "compra" | None}``: con BOM activo con
    materiales → fabricado; sin BOM y de compra (``es_compras`` o tipo MP /
    COMPRAS) → compra; si no, ``None`` (no se puede resurtir). 1 consulta."""
    con_bom = set(
        boms_que_fabrican(empresa_id).filter(producto_variante_id__in=[v.pk for v in variantes])
        .values_list("producto_variante_id", flat=True)
    )
    out = {}
    for v in variantes:
        p = v.producto
        if v.pk in con_bom:
            out[v.pk] = "fabricado"
        elif es_comprable(p):
            out[v.pk] = "compra"
        else:
            out[v.pk] = None
    return out


def disponibilidad(empresa_id, sucursal_id, variante_ids):
    """Por variante en la sucursal: ``existencia``, ``por_fabricar`` (OP
    abiertas), ``por_comprar`` (OC autorizadas/parciales sin recibir),
    ``comprometido`` (pedidos autorizados/en proceso + resurtidos abiertos) y
    ``disponible``. 4 consultas sin importar cuántas variantes."""
    from compras.models import OrdenCompra, OrdenCompraDetalle, Recepcion, RecepcionDetalle
    from produccion.models import OrdenProduccion, OrdenProduccionDetalle
    from ventas.models import Pedido
    ids = list(variante_ids)
    num = models.DecimalField(max_digits=18, decimal_places=4)

    def suma(qs, campo_var, campo_cant):
        return {k: Decimal(str(v or 0)) for k, v in qs.order_by().values(campo_var).annotate(t=Sum(campo_cant)).values_list(campo_var, "t")}

    existencia = suma(Existencia.objects.filter(producto_variante_id__in=ids, almacen__sucursal_id=sucursal_id,
                                                almacen__empresa_id=empresa_id), "producto_variante_id", "cantidad")
    EO = OrdenProduccion.EstatusOrdenProduccion
    por_fabricar = suma(OrdenProduccionDetalle.objects.filter(
        producto_variante_id__in=ids, activo=True, op__empresa_id=empresa_id, op__sucursal_id=sucursal_id,
        op__estatus_op__in=[1, 2, 3, 4, 6],  # abiertas: ni Completado (5) ni Cancelado (7)
    ), "producto_variante_id", "cantidad")
    recibido = Coalesce(Subquery(
        RecepcionDetalle.objects.filter(orden_compra_detalle_id=OuterRef("pk"), recepcion__activo=True)
        .exclude(recepcion__estatus=Recepcion.EstatusRecepcion.CANCELADA)
        .order_by().values("orden_compra_detalle_id").annotate(t=Sum("cantidad_recibida")).values("t")[:1],
        output_field=num), Decimal("0"), output_field=num)
    EC = OrdenCompra.EstatusOrdenCompra
    por_comprar = defaultdict(lambda: CERO)
    for vid, cant, rec in OrdenCompraDetalle.objects.filter(
        producto_variante_id__in=ids, orden_compra__empresa_id=empresa_id, orden_compra__sucursal_id=sucursal_id,
        orden_compra__activo=True, orden_compra__estatus__in=[EC.AUTORIZADA, EC.PARCIALMENTE_RECIBIDA],
    ).annotate(rec=recibido).values_list("producto_variante_id", "cantidad", "rec"):
        por_comprar[vid] += max(Decimal(str(cant)) - Decimal(str(rec or 0)), CERO)
    comprometido = defaultdict(lambda: CERO)
    for k, v in suma(PedidoDetalleTalla.objects.filter(
        variante_id__in=ids, pedido_detalle__pedido__empresa_id=empresa_id, pedido_detalle__pedido__sucursal_id=sucursal_id,
        pedido_detalle__pedido__estatus__in=[Pedido.ESTATUS_AUTORIZADA, Pedido.ESTATUS_EN_PROCESO],
    ).exclude(pedido_detalle__pedido_id__in=_pedidos_cubiertos(empresa_id, sucursal_id)), "variante_id", "cantidad").items():
        comprometido[k] += v
    # Lo ya surtido por picking dejó de estar comprometido: pedido − surtido por
    # talla, sin que una talla sobre-surtida compense a otra (#1247).
    for k, v in suma(_surtido_aplicado(empresa_id, sucursal_id).filter(variante_id__in=ids),
                     "variante_id", "aplicado").items():
        comprometido[k] = max(comprometido[k] - v, CERO)
    for k, v in suma(PreOrdenProduccionDetalle.objects.filter(
        producto_variante_id__in=ids, pre_orden__empresa_id=empresa_id, pre_orden__sucursal_id=sucursal_id,
        pre_orden__origen=PreOrdenProduccion.Origen.RESURTIDO, pre_orden__estatus__in=CANCELABLES,
    ), "producto_variante_id", "cantidad").items():
        comprometido[k] += v
    out = {}
    for vid in ids:
        e, f, c, m = existencia.get(vid, CERO), por_fabricar.get(vid, CERO), por_comprar[vid], comprometido[vid]
        out[vid] = {"existencia": e, "por_fabricar": f, "por_comprar": c, "comprometido": m, "disponible": e + f + c - m}
    return out


TIPOS_DE_COMPRA = ("MP", "COMPRAS")


def es_comprable(producto):
    """De compra: marcado ``es_compras`` o tipo MP / COMPRAS. Un PT sin BOM no
    se compra salvo que esté marcado ``es_compras``."""
    return bool(producto.es_compras or (producto.tipo_id and producto.tipo.codigo.upper() in TIPOS_DE_COMPRA))


def q_producto_comprable():
    """``es_comprable`` como filtro de ``Producto`` (``?tipo_linea=compra``, #1727)."""
    q = Q(es_compras=True)
    for tipo in TIPOS_DE_COMPRA:
        q |= Q(tipo__codigo__iexact=tipo)
    return q


def disponibilidad_productos(empresa_id, sucursal_id, producto_ids):
    """Como ``disponibilidad`` pero por producto (todas sus variantes y las
    filas sin variante). 5 consultas sin importar cuántos productos."""
    from django.db.models.functions import Coalesce as C
    from compras.models import OrdenCompra, OrdenCompraDetalle, Recepcion, RecepcionDetalle
    from produccion.models import OrdenProduccionDetalle
    from ventas.models import Pedido
    ids = list(producto_ids)
    num = models.DecimalField(max_digits=18, decimal_places=4)

    def suma(qs, campo_var, campo_prod, campo_cant):
        filas = (qs.annotate(pid=C(campo_var, campo_prod)).filter(pid__in=ids).order_by()
                 .values("pid").annotate(t=Sum(campo_cant)).values_list("pid", "t"))
        return {k: Decimal(str(v or 0)) for k, v in filas}

    existencia = suma(Existencia.objects.filter(almacen__sucursal_id=sucursal_id, almacen__empresa_id=empresa_id),
                      "producto_variante__producto_id", "producto_id", "cantidad")
    por_fabricar = suma(OrdenProduccionDetalle.objects.filter(
        activo=True, op__empresa_id=empresa_id, op__sucursal_id=sucursal_id, op__estatus_op__in=[1, 2, 3, 4, 6],
        producto_variante__producto_id__in=ids,
    ), "producto_variante__producto_id", "producto_variante__producto_id", "cantidad")
    recibido = Coalesce(Subquery(
        RecepcionDetalle.objects.filter(orden_compra_detalle_id=OuterRef("pk"), recepcion__activo=True)
        .exclude(recepcion__estatus=Recepcion.EstatusRecepcion.CANCELADA)
        .order_by().values("orden_compra_detalle_id").annotate(t=Sum("cantidad_recibida")).values("t")[:1],
        output_field=num), Decimal("0"), output_field=num)
    EC = OrdenCompra.EstatusOrdenCompra
    por_comprar = defaultdict(lambda: CERO)
    for pid, cant, rec in OrdenCompraDetalle.objects.filter(
        producto_id__in=ids, orden_compra__empresa_id=empresa_id, orden_compra__sucursal_id=sucursal_id,
        orden_compra__activo=True, orden_compra__estatus__in=[EC.AUTORIZADA, EC.PARCIALMENTE_RECIBIDA],
    ).annotate(rec=recibido).values_list("producto_id", "cantidad", "rec"):
        por_comprar[pid] += max(Decimal(str(cant)) - Decimal(str(rec or 0)), CERO)
    comprometido = defaultdict(lambda: CERO)
    for k, v in suma(PedidoDetalleTalla.objects.filter(
        pedido_detalle__pedido__empresa_id=empresa_id, pedido_detalle__pedido__sucursal_id=sucursal_id,
        pedido_detalle__pedido__estatus__in=[Pedido.ESTATUS_AUTORIZADA, Pedido.ESTATUS_EN_PROCESO],
    ).exclude(pedido_detalle__pedido_id__in=_pedidos_cubiertos(empresa_id, sucursal_id)), "variante__producto_id", "pedido_detalle__producto_id", "cantidad").items():
        comprometido[k] += v
    for k, v in suma(_surtido_aplicado(empresa_id, sucursal_id), "variante__producto_id",
                     "pedido_detalle__producto_id", "aplicado").items():
        comprometido[k] = max(comprometido[k] - v, CERO)
    for k, v in suma(PreOrdenProduccionDetalle.objects.filter(
        pre_orden__empresa_id=empresa_id, pre_orden__sucursal_id=sucursal_id,
        pre_orden__origen=PreOrdenProduccion.Origen.RESURTIDO, pre_orden__estatus__in=CANCELABLES,
    ), "producto_variante__producto_id", "producto_id", "cantidad").items():
        comprometido[k] += v
    out = {}
    for pid in ids:
        e, f, c, m = existencia.get(pid, CERO), por_fabricar.get(pid, CERO), por_comprar[pid], comprometido[pid]
        out[pid] = {"existencia": e, "por_fabricar": f, "por_comprar": c, "comprometido": m, "disponible": e + f + c - m}
    return out


def _pedidos_cubiertos(empresa_id, sucursal_id):
    """Pedidos ligados a un resurtido abierto de la sucursal (subconsulta): su
    demanda ya está en las líneas del resurtido, no se cuenta dos veces."""
    return PreOrdenProduccion.pedidos.through.objects.filter(
        preordenproduccion__empresa_id=empresa_id, preordenproduccion__sucursal_id=sucursal_id,
        preordenproduccion__origen=PreOrdenProduccion.Origen.RESURTIDO, preordenproduccion__estatus__in=CANCELABLES,
    ).values("pedido_id")


def liberar_necesidades_oc(oc_id, renglones=None):
    """Al cancelar o eliminar una OC, o al quitarle ``renglones`` (ids; solo las
    necesidades de esos, EC-1155): sus necesidades vuelven a Pendiente (se
    pueden consolidar en otra OC) si su pre-orden sigue abierta, por lo que aún
    hace falta (``cantidad - sobrante``, con ``sobrante`` en 0); si ya no hace
    falta nada, si la pre-orden ya se cerró o si la necesidad estaba huérfana,
    quedan Canceladas. Va dentro de la transacción del llamador. Regresa
    ``(pendientes, canceladas, ids de las pre-órdenes afectadas)``."""
    from compras.models import NecesidadCompra as N
    ahora = timezone.now()
    base = N.objects.filter(orden_compra_id=oc_id)
    if renglones is not None:
        base = base.filter(orden_compra_detalle_id__in=renglones)
    vivas = base.filter(estatus__in=[N.Estatus.EN_OC, N.Estatus.HUERFANA])
    pre_ids = sorted(set(vivas.values_list("pre_orden_id", flat=True)))
    # EC-1143: el estatus de la pre-orden se lee con su fila bloqueada (por pk, como
    # ``recalcular_ids``): un ``cancelar`` simultáneo no deja una Pendiente en una cancelada.
    abiertas_ids = [
        pk for pk, estatus in PreOrdenProduccion.objects.select_for_update(of=("self",))
        .filter(pk__in=pre_ids).order_by("pk").values_list("pk", "estatus")
        if estatus in CANCELABLES
    ]
    pendientes = base.filter(
        estatus=N.Estatus.EN_OC, pre_orden_id__in=abiertas_ids, cantidad__gt=models.F("sobrante"),
    ).update(
        estatus=N.Estatus.PENDIENTE, cantidad=models.F("cantidad") - models.F("sobrante"), sobrante=CERO,
        orden_compra=None, orden_compra_detalle=None, updated_at=ahora,
    )
    canceladas = vivas.update(estatus=N.Estatus.CANCELADA, updated_at=ahora)
    return pendientes, canceladas, pre_ids


def _surtido_aplicado(empresa_id, sucursal_id):
    """Tallas de los pedidos que cuentan como comprometidos (mismos filtros) con
    ``aplicado`` = ``min(pedida, surtida por picking vivo)``. Restarlo del comprometido
    da Σ por talla de ``max(pedida − surtida, 0)``, la regla de
    ``wms/api/surtido.py`` (#1247): lo sobre-surtido de una talla no libera otra."""
    from django.db.models.functions import Least
    from wms.models import Picking, PickingDetalle
    num = models.DecimalField(max_digits=18, decimal_places=4)
    surtida = Coalesce(Subquery(
        PickingDetalle.objects.filter(pedido_detalle_talla_id=OuterRef("pk"))
        .exclude(picking__estado=Picking.Estado.CANCELADO).exclude(estado=PickingDetalle.EstadoLinea.CANCELADA)
        .order_by().values("pedido_detalle_talla_id").annotate(t=Sum("cantidad_surtida")).values("t")[:1],
        output_field=num,
    ), models.Value(CERO, output_field=num), output_field=num)
    return PedidoDetalleTalla.objects.filter(
        pedido_detalle__pedido__empresa_id=empresa_id, pedido_detalle__pedido__sucursal_id=sucursal_id,
        pedido_detalle__pedido__estatus__in=[Pedido.ESTATUS_AUTORIZADA, Pedido.ESTATUS_EN_PROCESO],
    ).exclude(pedido_detalle__pedido_id__in=_pedidos_cubiertos(empresa_id, sucursal_id)).annotate(
        aplicado=Least(models.F("cantidad"), surtida, output_field=num))

"""Stock digital: existencia comercial por SKU para Vendedores y Mesa de Control.

Solo lectura: no mueve inventario, no aparta piezas y no cambia cómo se autoriza
o se surte un pedido. Es una vista de lo que ya dicen existencias, pedidos, OP y
OC. Por variante de catálogo (SKU):

- **Existencia real**: ``Existencia.cantidad`` en el almacén de surtido
  ``ALM-00`` (Producto terminado). De ahí sale todo pedido (#694): lo que el
  picking ya pasó a apartados, embarque o bordado ya no está aquí.
- **Comprometido**: pedidos activos Autorizados o En proceso; por talla
  ``max(pedida − surtida por picking, 0)``, la regla de ``wms/api/surtido.py``
  (#1246, #1247). El picking saca la prenda de ``ALM-00`` (TR) y libera el
  compromiso a la vez, así que no se descuenta dos veces. Cancelar el pedido lo
  libera.
- **En producción**: OP activas y abiertas (Pendiente, Preparación, En
  producción, Revisión, Detenido); por renglón ``max(cantidad − recibido, en
  calidad)``. De una OP Completada, solo lo que sigue en Calidad.
- **En compra**: OC activas Autorizadas o Parcialmente recibidas; por renglón
  ``max(cantidad − recibido, en calidad)``. De una OC Recibida, solo lo que sigue
  en Calidad.
  "Recibido" = lo que ya entró al inventario: renglones de recepciones activas,
  no canceladas y ya liberadas por Calidad, menos lo que Calidad rechazó en ellas
  (sin inspecciones anuladas), como en compras e inventarios (#1424): lo
  rechazado no entró y la OC/OP lo sigue debiendo. "En calidad" = renglones de
  recepciones en Borrador o En calidad: llegaron pero aún no tienen
  ``Existencia`` (solo la inspección de Calidad la abona), así que siguen
  contando como por entrar aunque la OC/OP ya se haya dado por recibida (#1649).
- **En tránsito interno** (informativo, #1648, #1650): producto terminado que ya
  llegó a la empresa pero todavía no a ``ALM-00``. Por almacén activo distinto de
  ``ALM-00``, lo recibido ahí (recepciones liberadas por Calidad, menos rechazos)
  que sigue ahí: ``min(existencia, recibido)``. Un almacén de tipo Tránsito cuenta
  completo. No depende del tipo del resto: ALM-02 (MP) que recibe PT de una OC sí
  cuenta. Lo que el picking sacó de ``ALM-00`` para pedidos (apartados, bordado,
  reflejantes, corte de manga) no llegó por recepción y no cuenta: ya se vendió y
  su compromiso ya se liberó. Al trasladar a ``ALM-00`` sale de aquí y entra a la
  existencia real, así que no se cuenta dos veces. No entra en los disponibles.
- **Disponible hoy** = real − comprometido.
- **Disponibilidad digital** = real + en producción + en compra − comprometido.
  Negativa = faltante: lo comprometido no alcanza ni con lo que viene.

Fechas: ``fecha_entrega_estimada`` de cada OP y OC (nula si no se capturó).
**Próxima entrada** (``_proxima``): la OP u OC por entrar con la fecha más cercana
(sin fecha al final); el mismo día, producción antes que compra y luego por folio.
Da ``proxima_entrada`` (su fecha, nula si ninguna la tiene), ``proxima_entrada_folio``
y ``proxima_entrada_tipo`` (``produccion``/``compra``); las tres nulas sin entradas.
**Entradas** (el listado con ``?agrupar=producto``, ``lista_de_entradas``): cada OP u OC
que trae piezas del SKU, ``{tipo, id, folio, fecha_entrega_estimada, pendiente}``, en ese
mismo orden (la primera es la próxima entrada). Sus ``pendiente`` suman ``en_produccion``
+ ``en_compra``: salen de las mismas filas agrupadas por SKU y orden.
``estatus_display`` del detalle, en tipo oración y con acentos para pedidos, OP y
OC por igual (#1426); ``estatus`` sigue siendo el código.
Fuera de alcance: muestras (sin SKU de catálogo) y tallas de pedido sin variante.

Costo: ``totales`` hace 5 consultas agrupadas sin importar cuántas variantes;
``detalle`` hace otras 4 para una variante.
"""
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from django.db.models import (
    Case, DecimalField, ExpressionWrapper, F, OuterRef, Q, Subquery, Sum, Value, When,
)
from django.db.models.functions import Coalesce, Greatest

from compras.models import (
    CalidadInspeccion, CalidadInspeccionDetalle, OrdenCompra, OrdenCompraDetalle, Recepcion, RecepcionDetalle,
)
from compras.services.calidad import en_cuarentena
from inventarios.models import ALMACEN_SURTIDO, Existencia, TipoAlmacen
from produccion.models import OrdenProduccion, OrdenProduccionDetalle
from ventas.models import Pedido, PedidoDetalleTalla
from ventas.services.clasificacion_service import rango_fecha_entrega
from wms.api.surtido import _picking_vivo, _suma

ESTATUS_PEDIDO_COMPROMETEN = (Pedido.ESTATUS_AUTORIZADA, Pedido.ESTATUS_EN_PROCESO)
_EOP = OrdenProduccion.EstatusOrdenProduccion
ESTATUS_OP_ABIERTAS = (_EOP.PENDIENTE, _EOP.PREPARACION, _EOP.BORDANDO, _EOP.REVISION, _EOP.DETENIDO)
_EOC = OrdenCompra.EstatusOrdenCompra
ESTATUS_OC_ABIERTAS = (_EOC.AUTORIZADA, _EOC.PARCIALMENTE_RECIBIDA)

#: Valores de ``?solo=`` del listado y la condición de cada uno.
FILTROS_SOLO = {
    "disponibles": lambda t: t["disponible_digital"] > 0,
    "faltantes": lambda t: t["disponible_digital"] < 0,
    "comprometidos": lambda t: t["comprometido"] > 0,
    "entradas": lambda t: t["en_produccion"] + t["en_compra"] > 0,
    "existencia": lambda t: t["existencia_real"] > 0,
}

NUM = DecimalField(max_digits=18, decimal_places=4)
CERO = Decimal("0")
_CERO = Value(CERO, output_field=NUM)


#: Recepciones que todavía no meten nada al inventario: el onboarding las deja En
#: calidad (pasan por Borrador en la misma transacción) y solo la inspección de
#: Calidad abona ``Existencia`` y las cierra; anularla las regresa a En calidad (#1649).
ESTATUS_RECEPCION_EN_CALIDAD = (Recepcion.EstatusRecepcion.BORRADOR, Recepcion.EstatusRecepcion.EN_CALIDAD)


def _recepciones_vivas():
    return RecepcionDetalle.objects.filter(recepcion__activo=True).exclude(
        recepcion__estatus=Recepcion.EstatusRecepcion.CANCELADA)


def _recepciones_en_calidad():
    return _recepciones_vivas().filter(recepcion__estatus__in=ESTATUS_RECEPCION_EN_CALIDAD)


def _rechazos_vivos():
    """Lo que Calidad no aprobó de las recepciones liberadas, sin inspecciones anuladas:
    también la cuarentena, que tampoco entró al inventario."""
    return CalidadInspeccionDetalle.objects.filter(recepcion_detalle__recepcion__activo=True).exclude(
        recepcion_detalle__recepcion__estatus=Recepcion.EstatusRecepcion.CANCELADA).exclude(
        recepcion_detalle__recepcion__estatus__in=ESTATUS_RECEPCION_EN_CALIDAD).exclude(
        calidad_inspeccion__estado=CalidadInspeccion.ESTADO_ANULADA)


def _recibido_neto(campo):
    """Recibido − rechazado del renglón (``campo``: FK de ``RecepcionDetalle`` al
    renglón de la OP/OC), en subconsultas por FK indexada (#1424). Solo
    recepciones liberadas por Calidad: lo que ya entró al inventario (#1649)."""
    liberadas = _recepciones_vivas().exclude(recepcion__estatus__in=ESTATUS_RECEPCION_EN_CALIDAD)
    return (_suma(liberadas, "cantidad_recibida", campo)
            - _suma(_rechazos_vivos(), "cantidad_rechazada", f"recepcion_detalle__{campo}"))


def _con_pendiente(qs, campo, abierta):
    """``recibido``, ``en_calidad`` y ``pendiente`` > 0 de cada renglón (``campo``:
    FK de ``RecepcionDetalle`` al renglón). De una orden ``abierta`` (``Q``): lo
    que falta por entrar, nunca menos de lo que está en Calidad. De una cerrada:
    solo lo que sigue en Calidad, así que solo se miran las que tienen algo ahí
    (#1649). La cuarentena también sigue en Calidad (EC-1155)."""
    con_calidad = _recepciones_en_calidad().filter(**{f"{campo}__isnull": False}).values(campo)
    renglon = f"recepcion_detalle__{campo}"
    con_cuarentena = en_cuarentena().filter(**{f"{renglon}__isnull": False}).values(renglon)
    return qs.filter(abierta | Q(pk__in=con_calidad) | Q(pk__in=con_cuarentena)).annotate(
        recibido=_recibido_neto(campo),
        en_calidad=ExpressionWrapper(
            _suma(_recepciones_en_calidad(), "cantidad_recibida", campo)
            + _suma(en_cuarentena(), "cantidad_rechazada", renglon), output_field=NUM),
    ).annotate(pendiente=Case(
        When(abierta, then=Greatest(F("cantidad") - F("recibido"), F("en_calidad"), output_field=NUM)),
        default=F("en_calidad"), output_field=NUM,
    )).filter(pendiente__gt=0)


#: ``estatus_display`` del detalle en tipo oración y con acentos (#1426): los
#: catálogos de origen traen mayúsculas (pedido) o no llevan acentos (OP).
_ACENTOS = {"Preparacion": "Preparación", "En produccion": "En producción", "Revision": "Revisión"}


def _etiqueta(texto):
    texto = (texto or "").capitalize()
    return _ACENTOS.get(texto, texto) or None


def existencias(empresa_id, sucursal_id=None):
    """Filas de ``Existencia`` con SKU en el ``ALM-00`` de la empresa (o de la sucursal)."""
    qs = Existencia.objects.filter(
        almacen__empresa_id=empresa_id, almacen__codigo=ALMACEN_SURTIDO, producto_variante__isnull=False,
    )
    if sucursal_id:
        qs = qs.filter(almacen__sucursal_id=sucursal_id)
    return qs


def existencias_fuera_de_surtido(empresa_id, sucursal_id=None):
    """Filas de ``Existencia`` con SKU en almacenes activos de la empresa (o de la
    sucursal) distintos de ``ALM-00``."""
    qs = Existencia.objects.filter(
        almacen__empresa_id=empresa_id, almacen__estatus="ACTIVO", producto_variante__isnull=False,
    ).exclude(almacen__codigo=ALMACEN_SURTIDO)
    if sucursal_id:
        qs = qs.filter(almacen__sucursal_id=sucursal_id)
    return qs


def _suma_en_almacen(qs, campo, variante, almacen):
    """Subconsulta ``Σ campo`` del SKU y almacén de la fila de existencia agrupada."""
    return Coalesce(
        Subquery(qs.filter(**{variante: OuterRef("producto_variante_id"), almacen: OuterRef("almacen_id")})
                 .order_by().values(variante).annotate(t=Sum(campo)).values("t")[:1], output_field=NUM),
        _CERO, output_field=NUM,
    )


def _recibido_en_almacen():
    """Recibido − rechazado del SKU en ese almacén: recepciones liberadas por Calidad
    (de OP, OC o maquila) y rechazos sin inspecciones anuladas, como ``_recibido_neto``."""
    liberadas = _recepciones_vivas().exclude(recepcion__estatus__in=ESTATUS_RECEPCION_EN_CALIDAD)
    return (
        _suma_en_almacen(liberadas, "cantidad_recibida", "producto_variante_id", "recepcion__almacen_id")
        - _suma_en_almacen(_rechazos_vivos(), "cantidad_rechazada", "recepcion_detalle__producto_variante_id",
                           "recepcion_detalle__recepcion__almacen_id")
    )


class _DelGrupo(ExpressionWrapper):
    """Expresión que solo depende de columnas que ya van en el ``GROUP BY`` (SKU y
    almacén). Sin esto Django la repite, con sus subconsultas, en el ``GROUP BY``."""

    def get_group_by_cols(self):
        return []


def transito_interno(qs):
    """Lo que está en tránsito, por SKU y almacén fuera de ``ALM-00`` (#1648, #1650):
    todo en un almacén de tipo Tránsito; en cualquier otro, ``min(existencia, recibido
    ahí)``. Una sola consulta agrupada (lo recibido, en subconsultas por FK indexada de
    cada grupo); regresa solo los que tienen algo, por sucursal y almacén."""
    filas = qs.exclude(cantidad=0).order_by("almacen__sucursal_id", "almacen_id", "producto_variante_id").values(
        "producto_variante_id", "almacen_id", "almacen__codigo", "almacen__tipo_almacen",
        "almacen__sucursal_id", "almacen__sucursal__nombre",
    ).annotate(existencia=Sum("cantidad"), recibido=_DelGrupo(_recibido_en_almacen(), output_field=NUM))
    salida = []
    for r in filas:
        r["transito"] = (
            r["existencia"] if r["almacen__tipo_almacen"] == TipoAlmacen.TRANSITO
            else min(r["existencia"], r["recibido"])
        )
        if r["transito"] > 0:
            salida.append(r)
    return salida


def tallas_comprometidas(empresa_id, sucursal_id=None):
    """Tallas con SKU de pedidos que comprometen, con ``surtida`` y ``pendiente``."""
    qs = PedidoDetalleTalla.objects.filter(
        variante__isnull=False,
        pedido_detalle__pedido__empresa_id=empresa_id,
        pedido_detalle__pedido__activo=True,
        pedido_detalle__pedido__estatus__in=ESTATUS_PEDIDO_COMPROMETEN,
    )
    if sucursal_id:
        qs = qs.filter(pedido_detalle__pedido__sucursal_id=sucursal_id)
    return qs.annotate(
        surtida=_suma(_picking_vivo(), "cantidad_surtida", "pedido_detalle_talla_id"),
    ).annotate(pendiente=Greatest(F("cantidad") - F("surtida"), _CERO, output_field=NUM))


def renglones_op(empresa_id, sucursal_id=None):
    """Renglones con SKU de OP abiertas (o Completadas con algo en Calidad) con
    ``recibido``, ``en_calidad`` y ``pendiente`` > 0."""
    qs = OrdenProduccionDetalle.objects.filter(
        producto_variante__isnull=False, activo=True,
        op__empresa_id=empresa_id, op__activo=True, op__estatus_op__in=ESTATUS_OP_ABIERTAS + (_EOP.COMPLETADO,),
    )
    if sucursal_id:
        qs = qs.filter(op__sucursal_id=sucursal_id)
    return _con_pendiente(qs, "orden_produccion_detalle_id", Q(op__estatus_op__in=ESTATUS_OP_ABIERTAS))


def renglones_oc(empresa_id, sucursal_id=None):
    """Renglones con SKU de OC autorizadas/parciales (o Recibidas con algo en
    Calidad) con ``recibido``, ``en_calidad`` y ``pendiente`` > 0."""
    qs = OrdenCompraDetalle.objects.filter(
        producto_variante__isnull=False,
        orden_compra__empresa_id=empresa_id, orden_compra__activo=True,
        orden_compra__estatus__in=ESTATUS_OC_ABIERTAS + (_EOC.RECIBIDA,),
    )
    if sucursal_id:
        qs = qs.filter(orden_compra__sucursal_id=sucursal_id)
    return _con_pendiente(qs, "orden_compra_detalle_id", Q(orden_compra__estatus__in=ESTATUS_OC_ABIERTAS))


#: ``proxima_entrada_tipo``. El mismo día, producción va antes que compra (``_proxima``).
ENTRADA_PRODUCCION, ENTRADA_COMPRA = "produccion", "compra"
_ORDEN_TIPO_ENTRADA = {ENTRADA_PRODUCCION: 0, ENTRADA_COMPRA: 1}


def _orden_de_entrada(e):
    """Fecha más cercana, sin fecha al final; el mismo día, producción antes que compra y
    luego el folio (sin folio al final). ``e`` empieza con ``(fecha, tipo, folio)``."""
    return (e[0] is None, e[0] or date.min, _ORDEN_TIPO_ENTRADA[e[1]], e[2] is None, e[2] or "")


def _proxima(entradas):
    """``(fecha, tipo, folio)`` de la próxima entrada de ``entradas`` (tuplas que empiezan
    con ``(fecha, tipo, folio)``), en el orden de ``_orden_de_entrada``. ``(None, None,
    None)`` si no hay entradas. Listado y detalle usan esta misma regla."""
    return min(entradas, default=(None, None, None), key=_orden_de_entrada)[:3]


def _totales(real=CERO, comprometido=CERO, en_produccion=CERO, en_compra=CERO, entradas=(), en_transito=CERO):
    fecha, tipo, folio = _proxima(entradas)
    return {
        "existencia_real": real,
        "comprometido": comprometido,
        "en_produccion": en_produccion,
        "en_compra": en_compra,
        "en_transito_interno": en_transito,
        "disponible_hoy": real - comprometido,
        "disponible_digital": real + en_produccion + en_compra - comprometido,
        "proxima_entrada": fecha,
        "proxima_entrada_folio": folio,
        "proxima_entrada_tipo": tipo,
    }


TOTALES_VACIOS = _totales()


def totales(empresa_id, variantes=None, sucursal_id=None, con_entradas=False):
    """``{variante_id: totales}`` de ``variantes`` (lista de ids o subconsulta de pks;
    ``None``: todas las de la empresa). Solo trae las que tienen algo; el resto es
    ``TOTALES_VACIOS``. 5 consultas. ``con_entradas``: cada uno trae además ``entradas``, las
    tuplas ``(fecha, tipo, folio, id, pendiente)`` de sus OP y OC (de las mismas consultas),
    sin formato: ``lista_de_entradas`` las formatea, y así solo se hace con las filas de la
    página (con ``solo`` aquí vienen las de toda la empresa)."""

    def de_las_variantes(qs, campo):
        return qs if variantes is None else qs.filter(**{f"{campo}__in": variantes})

    def agrupar(qs, campo, total):
        filas = de_las_variantes(qs, campo).order_by().values(campo).annotate(t=Sum(total))
        return {r[campo]: r["t"] or CERO for r in filas}

    def por_orden(qs, tipo, orden, folio, fecha):
        """``({variante: pendiente}, {variante: [(fecha, tipo, folio, id, pendiente)]})``: lo
        que falta por entrar de cada orden, sumado por SKU y orden en la BD (una OP u OC con
        dos renglones del mismo SKU es una sola entrada), y su total por SKU."""
        total, por_variante = {}, {}
        for r in (de_las_variantes(qs, "producto_variante_id").order_by()
                  .values("producto_variante_id", orden, folio, fecha).annotate(t=Sum("pendiente"))):
            vid, pendiente = r["producto_variante_id"], r["t"] or CERO
            total[vid] = total.get(vid, CERO) + pendiente
            por_variante.setdefault(vid, []).append((r[fecha], tipo, r[folio], r[orden], pendiente))
        return total, por_variante

    real = agrupar(existencias(empresa_id, sucursal_id), "producto_variante_id", "cantidad")
    comp = agrupar(tallas_comprometidas(empresa_id, sucursal_id), "variante_id", "pendiente")
    prod, entradas_prod = por_orden(renglones_op(empresa_id, sucursal_id), ENTRADA_PRODUCCION,
                                    "op_id", "op__folio_op", "op__fecha_entrega_estimada")
    compra, entradas_compra = por_orden(renglones_oc(empresa_id, sucursal_id), ENTRADA_COMPRA, "orden_compra_id",
                                        "orden_compra__folio", "orden_compra__fecha_entrega_estimada")
    interno = {}
    for r in transito_interno(
        de_las_variantes(existencias_fuera_de_surtido(empresa_id, sucursal_id), "producto_variante_id")
    ):
        interno[r["producto_variante_id"]] = interno.get(r["producto_variante_id"], CERO) + r["transito"]
    salida = {}
    for vid in set(real) | set(comp) | set(prod) | set(compra) | set(interno):
        entradas = entradas_prod.get(vid, []) + entradas_compra.get(vid, [])
        salida[vid] = _totales(real.get(vid, CERO), comp.get(vid, CERO), prod.get(vid, CERO),
                               compra.get(vid, CERO), entradas, interno.get(vid, CERO))
        if con_entradas:
            salida[vid]["entradas"] = entradas
    return salida


def lista_de_entradas(entradas):
    """``entradas`` de ``totales`` (tuplas ``(fecha, tipo, folio, id, pendiente)``) como las da
    el listado, en el orden de ``_orden_de_entrada`` (y el id): la primera es la próxima
    entrada."""
    return [
        {"tipo": tipo, "id": pk, "folio": folio, "fecha_entrega_estimada": fecha, "pendiente": pendiente}
        for fecha, tipo, folio, pk, pendiente in sorted(entradas, key=lambda e: (*_orden_de_entrada(e), e[3]))
    ]


def _nombre(first, last):
    return f"{first or ''} {last or ''}".strip() or None


def detalle(empresa_id, variante_id, sucursal_id=None):
    """Totales de una variante y de dónde salen: existencia por almacén, pedidos
    que la comprometen y entradas de OP/OC con su fecha estimada. 5 consultas."""
    estatus_pedido = dict(Pedido.CHOICES_ESTATUS)

    def por_almacen(qs):
        return [
            {
                "almacen_id": r["almacen_id"], "almacen": r["almacen__codigo"],
                "sucursal_id": r["almacen__sucursal_id"], "sucursal": r["almacen__sucursal__nombre"],
                "cantidad": r["total"] or CERO,
            }
            for r in qs.filter(producto_variante_id=variante_id).order_by()
            .values("almacen_id", "almacen__codigo", "almacen__sucursal_id", "almacen__sucursal__nombre")
            .annotate(total=Sum("cantidad")).order_by("almacen__sucursal_id", "almacen_id")
        ]

    existencia = por_almacen(existencias(empresa_id, sucursal_id))
    transito = [
        {
            "almacen_id": r["almacen_id"], "almacen": r["almacen__codigo"],
            "sucursal_id": r["almacen__sucursal_id"], "sucursal": r["almacen__sucursal__nombre"],
            "cantidad": r["transito"],
        }
        for r in transito_interno(
            existencias_fuera_de_surtido(empresa_id, sucursal_id).filter(producto_variante_id=variante_id)
        )
    ]

    p = "pedido_detalle__pedido__"
    compromisos = []
    for r in (
        tallas_comprometidas(empresa_id, sucursal_id).filter(variante_id=variante_id).order_by()
        .values(
            f"{p}id", f"{p}folio", f"{p}cliente_nombre", f"{p}estatus", f"{p}clasificacion",
            f"{p}fecha_clasificacion", f"{p}fecha_confirmacion", f"{p}created_at", f"{p}sucursal_id",
            f"{p}retenido", f"{p}cotizacion__vendedor__first_name", f"{p}cotizacion__vendedor__last_name",
        )
        .annotate(pedidas=Sum("cantidad"), surtidas=Sum("surtida"), pendientes=Sum("pendiente"))
        .filter(pendientes__gt=0)
    ):
        desde, hasta = rango_fecha_entrega(SimpleNamespace(
            clasificacion=r[f"{p}clasificacion"], fecha_clasificacion=r[f"{p}fecha_clasificacion"],
            fecha_confirmacion=r[f"{p}fecha_confirmacion"], created_at=r[f"{p}created_at"],
        ))
        compromisos.append({
            "pedido_id": r[f"{p}id"], "folio": r[f"{p}folio"], "cliente_nombre": r[f"{p}cliente_nombre"],
            "vendedor": _nombre(r[f"{p}cotizacion__vendedor__first_name"], r[f"{p}cotizacion__vendedor__last_name"]),
            "sucursal_id": r[f"{p}sucursal_id"],
            "estatus": r[f"{p}estatus"], "estatus_display": _etiqueta(estatus_pedido.get(r[f"{p}estatus"])),
            "clasificacion": r[f"{p}clasificacion"], "retenido": r[f"{p}retenido"],
            "fecha_confirmacion": r[f"{p}fecha_confirmacion"],
            "entrega_desde": desde, "entrega_hasta": hasta,
            "pedida": Decimal(r["pedidas"] or 0), "surtida": r["surtidas"] or CERO, "pendiente": r["pendientes"],
        })
    # Primero lo que se entrega antes; sin fecha estimada al final.
    compromisos.sort(key=lambda c: (c["entrega_hasta"] or date.max, c["pedido_id"]))

    entradas_op = [
        {
            "op_id": r["op_id"], "folio": r["op__folio_op"], "sucursal_id": r["op__sucursal_id"],
            "estatus": r["op__estatus_op"], "estatus_display": _etiqueta(_EOP(r["op__estatus_op"]).label),
            "pedido_folio": r["op__pedido__folio"], "fecha_entrega_estimada": r["op__fecha_entrega_estimada"],
            "cantidad": r["piezas"], "recibido": r["recibidas"], "en_calidad": r["en_calidades"],
            "pendiente": r["pendientes"],
        }
        for r in renglones_op(empresa_id, sucursal_id).filter(producto_variante_id=variante_id).order_by()
        .values("op_id", "op__folio_op", "op__sucursal_id", "op__estatus_op", "op__pedido__folio",
                "op__fecha_entrega_estimada")
        .annotate(piezas=Sum("cantidad"), recibidas=Sum("recibido"), en_calidades=Sum("en_calidad"),
                  pendientes=Sum("pendiente"))
    ]
    entradas_oc = [
        {
            "orden_compra_id": r["orden_compra_id"], "folio": r["orden_compra__folio"],
            "sucursal_id": r["orden_compra__sucursal_id"], "proveedor": r["orden_compra__proveedor__nombre"],
            "estatus": r["orden_compra__estatus"], "estatus_display": _etiqueta(_EOC(r["orden_compra__estatus"]).label),
            "fecha_entrega_estimada": r["orden_compra__fecha_entrega_estimada"],
            "cantidad": Decimal(r["piezas"] or 0), "recibido": r["recibidas"], "en_calidad": r["en_calidades"],
            "pendiente": r["pendientes"],
        }
        for r in renglones_oc(empresa_id, sucursal_id).filter(producto_variante_id=variante_id).order_by()
        .values("orden_compra_id", "orden_compra__folio", "orden_compra__sucursal_id",
                "orden_compra__proveedor__nombre", "orden_compra__estatus", "orden_compra__fecha_entrega_estimada")
        .annotate(piezas=Sum("cantidad"), recibidas=Sum("recibido"), en_calidades=Sum("en_calidad"),
                  pendientes=Sum("pendiente"))
    ]
    for lista in (entradas_op, entradas_oc):
        lista.sort(key=lambda e: (e["fecha_entrega_estimada"] or date.max, e["folio"] or ""))

    return {
        "totales": _totales(
            sum((e["cantidad"] for e in existencia), CERO),
            sum((c["pendiente"] for c in compromisos), CERO),
            sum((e["pendiente"] for e in entradas_op), CERO),
            sum((e["pendiente"] for e in entradas_oc), CERO),
            [(e["fecha_entrega_estimada"], ENTRADA_PRODUCCION, e["folio"]) for e in entradas_op]
            + [(e["fecha_entrega_estimada"], ENTRADA_COMPRA, e["folio"]) for e in entradas_oc],
            sum((e["cantidad"] for e in transito), CERO),
        ),
        "existencias": existencia,
        "transito_interno": transito,
        "compromisos": compromisos,
        "entradas_produccion": entradas_op,
        "entradas_compra": entradas_oc,
    }

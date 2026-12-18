from __future__ import annotations

from django.db.models import Count, OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce

from compras.models import OrdenCompra, OrdenCompraDetalle
from nucleo.importes import Importes, quitar_importes, sin_importes, tiene_claves_de_importes
from seguridad.role_identity import CLAVES_CONTABILIDAD_COMPRAS

CAMPOS_CONTABILIDAD_OC = [
    "subtotal", "descuento", "impuestos", "total",
    "flete", "seguros", "porcentaje_iva", "total_iva",
    "gran_total", "a_cuenta",
]
CAMPOS_CONTABILIDAD_OC_DETALLE = ["precio", "descuento", "importe"]
CAMPOS_CONTABILIDAD_OC_RECEPCION = []
CAMPOS_CONTABILIDAD_OC_RECEPCION_DETALLE = []


#: Estatus desde los que ``aceptar/`` autoriza una OC (``OrdenCompraViewSet.ESTATUS_ACEPTABLES``).
ESTATUS_AUTORIZABLES_OC = frozenset({
    OrdenCompra.EstatusOrdenCompra.BORRADOR,
    OrdenCompra.EstatusOrdenCompra.POR_AUTORIZAR,
})


def faltantes_para_autorizar(oc, renglones, sin_precio):
    """Lo que ``aceptar/`` le pediría hoy a ``oc`` (#1882), en el orden en que lo revisa
    (#1853): ``renglones`` (no tiene), ``proveedor``, ``precio`` (algún renglón en 0 o
    menos), ``almacen`` y ``tipo_cambio`` (moneda distinta de MXN sin él). ``[]``: se
    puede autorizar; ``None``: su estatus ya no se autoriza. ``renglones`` y
    ``sin_precio`` son conteos que el llamador ya tiene (prefetch o anotación) y
    ``oc.moneda`` debe venir en su ``select_related``: aquí no se consulta nada."""
    if oc.estatus not in ESTATUS_AUTORIZABLES_OC:
        return None
    codigo = (oc.moneda.codigo_iso if oc.moneda_id else None) or "MXN"
    faltan = []
    if not renglones:
        faltan.append("renglones")
    if not oc.proveedor_id:
        faltan.append("proveedor")
    if sin_precio:
        faltan.append("precio")
    if not oc.almacen_id:
        faltan.append("almacen")
    if codigo.upper() != "MXN" and not oc.tipo_cambio:
        faltan.append("tipo_cambio")
    return faltan


def con_renglones_para_autorizar(qs):
    """Anota ``renglones_total`` y ``renglones_sin_precio`` (los conteos de
    ``faltantes_para_autorizar``) con dos subconsultas por ``orden_compra_id`` (FK
    indexada): van en la misma consulta de la OC, sin otro viaje a la BD."""
    renglones = OrdenCompraDetalle.objects.filter(orden_compra=OuterRef("pk")).order_by().values("orden_compra")
    return qs.annotate(
        renglones_total=Coalesce(Subquery(renglones.annotate(n=Count("id")).values("n")[:1]), Value(0)),
        renglones_sin_precio=Coalesce(
            Subquery(renglones.annotate(n=Count("id", filter=Q(precio__lte=0))).values("n")[:1]), Value(0),
        ),
    )


def puede_ver_contabilidad(user) -> bool:
    """Reglas de visibilidad $ en OrdenCompra:

    - `is_superuser` / `is_admin_empresa` → todo.
    - Roles explícitos autorizados a ver números en compras:
      MesaControl, Ventas, ContaVentas, MesaControlYVentas, **Compras**, **Contabilidad**, **ContaCompras**.
    - Cualquier otro rol (incluyendo WMS sin acceso) → se ocultan los keys $$.

    La regla vive en ``nucleo.importes``; aquí sólo se elige el conjunto de claves.
    """
    return tiene_claves_de_importes(user, CLAVES_CONTABILIDAD_COMPRAS)


SIN_PERMISO_CONTABILIDAD = {"disponible": False, "motivo": "Sin permiso de contabilidad."}


# Dónde hay importes en una OC serializada; la usan la copia y la limpieza.
IMPORTES_OC = Importes(
    tuple(CAMPOS_CONTABILIDAD_OC),
    {
        "detalles": Importes(tuple(CAMPOS_CONTABILIDAD_OC_DETALLE)),
        "recepciones": Importes(
            tuple(CAMPOS_CONTABILIDAD_OC_RECEPCION),
            {"detalles": Importes(tuple(CAMPOS_CONTABILIDAD_OC_RECEPCION_DETALLE))},
        ),
    },
)


def quitar_montos_orden_compra(data) -> None:
    """Quita en sitio los importes de una OC serializada (y de sus anidados).

    Para listados: el permiso se evalúa una vez por petición y cada fila ya es
    una copia propia del serializer, así que no hace falta copiar (#836).
    """
    quitar_importes(data, IMPORTES_OC)


def filtrar_campos_contabilidad_orden_compra(data, user):
    """``data`` tal cual si el usuario ve importes; si no, una copia sin ellos.
    Falla cerrado (EC-784): antes, si ``deepcopy`` fallaba devolvía todo sin filtrar."""
    if puede_ver_contabilidad(user):
        return data
    return sin_importes(data, IMPORTES_OC)


DOCUMENTOS_CONFIG = [
    {
        "tipo": "pedido",
        "label": "Pedido",
        "attr": "pedido",
        "single": True,
        "folio_field": "folio",
        "fecha_field": "created_at",
        "estatus_field": "estatus",
        "estatus_label_field": "get_estatus_display",
    },
    {
        "tipo": "solicitud_compra",
        "label": "Solicitud de Compra",
        "attr": "solicitud_compra",
        "single": True,
        "folio_field": None,
        "fecha_field": None,
        "estatus_field": None,
        "estatus_label_field": None,
    },
    {
        "tipo": "recepcion",
        "label": "Recepción",
        "attr": "recepcion_set",
        "single": False,
        "activo_filter": True,
        "folio_field": "folio",
        "fecha_field": "fecha_recepcion",
        "estatus_field": "estatus",
        "estatus_label_field": "get_estatus_display",
    },
    {
        "tipo": "factura_proveedor",
        "label": "Factura Proveedor",
        "attr": "facturas_proveedores",
        "single": False,
        "activo_filter": True,
        "folio_field": "folio",
        "fecha_field": "fecha_emision",
        "estatus_field": "estatus",
        "estatus_label_field": "get_estatus_display",
    },
    {
        "tipo": "movimiento_inventario",
        "label": "Movimiento Inventario",
        "attr": "_recepciones_a_movinv",
        "single": False,
        "folio_field": None,
        "fecha_field": "fecha_movimiento",
        "estatus_field": None,
        "estatus_label_field": None,
    },
]


def _estatus_value(obj, cfg):
    field = cfg.get("estatus_field")
    label_field = cfg.get("estatus_label_field")
    if label_field:
        fn = getattr(obj, label_field, None)
        try:
            if callable(fn):
                value = fn()
            else:
                value = fn
        except Exception:
            value = None
        if value not in (None, ""):
            return value
    if not field:
        return None
    return getattr(obj, field, None)


def _fecha_value(obj, cfg):
    fecha_field = cfg.get("fecha_field")
    if not fecha_field:
        return None
    value = getattr(obj, fecha_field, None)
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        try:
            return value.isoformat()
        except Exception:
            return str(value)
    return value


def _folio_value(obj, cfg, fallback_id):
    folio_field = cfg.get("folio_field")
    if folio_field:
        f = getattr(obj, folio_field, None)
        if f not in (None, ""):
            return str(f)
    return str(fallback_id)


def _iterar_candidatos(orden_compra, cfg):
    attr = cfg["attr"]
    single = cfg.get("single", False)

    if attr == "_recepciones_a_movinv":
        seen_ids = set()
        # ``recepcion_set`` es un RelatedManager: no es iterable sin ``.all()``
        # (iterarlo directo lanza TypeError y tumba el retrieve completo).
        recepcion_manager = getattr(orden_compra, "recepcion_set", None)
        for recepcion in (recepcion_manager.all() if recepcion_manager is not None else []):
            if not getattr(recepcion, "activo", True):
                continue
            qs = getattr(recepcion, "movimientoinventario_set", None)
            if qs is None:
                continue
            # ``.all()`` a secas, NO ``.filter(activo=True)``: el ``Prefetch`` de
            # ``movimientoinventario_set`` en ``OrdenCompraViewSet.get_queryset``
            # ya trae sólo los activos. Encadenar ``.filter()`` clonaba el
            # queryset, descartaba ``_result_cache`` y consultaba UNA VEZ POR
            # RECEPCIÓN.
            #
            # Tampoco se filtra en Python (como sí se hace abajo con las otras
            # relaciones): ese prefetch usa ``.only("pk", "fecha_movimiento",
            # "recepcion")``, así que ``activo`` viene diferido y leerlo por fila
            # reintroduciría el mismo N+1 por otra vía.
            try:
                iterator = qs.all()
            except Exception:
                iterator = []
            for mov in iterator:
                mov_id = getattr(mov, "pk", None) or getattr(mov, "id", None)
                if mov_id is None or mov_id in seen_ids:
                    continue
                seen_ids.add(mov_id)
                yield mov
        return

    value = getattr(orden_compra, attr, None)

    if single:
        if value is None:
            return
        yield value
        return

    if value is None:
        return

    # ``.all()`` y filtrado en Python, en vez de ``.filter(activo=True)`` +
    # ``.iterator()``. Las dos formas anteriores eludían la caché del prefetch:
    #
    #  - ``.filter()`` clona el queryset y descarta ``_result_cache``. Peor aún:
    #    el clon conserva los ``prefetch_related`` ANIDADOS, así que re-ejecutar
    #    ``recepcion_set`` arrastraba también ``recepciondetalle_set`` y
    #    ``movimientoinventario_set`` — un ``.filter()`` costaba TRES consultas.
    #  - ``.iterator()`` nunca lee ``_result_cache``, así que por sí solo habría
    #    mantenido las consultas aunque se corrigiera lo anterior (mismo defecto
    #    que ``ventas/services/pedido_documentos_service``).
    #
    # El filtro por ``activo`` NO se puede simplemente eliminar: el prefetch de
    # ``recepcion_set`` sí acota a activos, pero el de ``facturas_proveedores``
    # es un string plano sin filtro y ``FacturaProveedor.activo`` existe, así que
    # quitarlo publicaría facturas dadas de baja. Filtrarlo en Python conserva el
    # resultado exacto de ambas relaciones sin consultar de nuevo — mismo criterio
    # que el ``getattr(recepcion, "activo", True)`` de la rama de arriba. Ambas
    # relaciones vienen con todos sus campos cargados (ningún ``.only()``), así
    # que leer ``activo`` no dispara nada.
    activo_filter = cfg.get("activo_filter", False)
    try:
        qs = value.all()
    except Exception:
        qs = value
    try:
        items = list(qs)
    except Exception:
        items = [qs]
    for item in items:
        if activo_filter and not getattr(item, "activo", True):
            continue
        yield item


def listar_documentos_orden_compra(orden_compra):
    """Documentos ligados a ``OrdenCompra`` en formato plano listo para FE.

    Cada entrada: ``{id, tipo, label, folio, fecha, estatus}``.
    Para que el FE abra modal con el detalle real, usa ``tipo + id``.
    """
    items = []
    for cfg in DOCUMENTOS_CONFIG:
        tipo = cfg["tipo"]
        label = cfg["label"]
        for obj in _iterar_candidatos(orden_compra, cfg):
            obj_id = getattr(obj, "pk", None) or getattr(obj, "id", None)
            if obj_id is None:
                continue
            items.append({
                "id": obj_id,
                "tipo": tipo,
                "label": label,
                "folio": _folio_value(obj, cfg, obj_id),
                "fecha": _fecha_value(obj, cfg),
                "estatus": _estatus_value(obj, cfg),
            })
    return items


def documentos_related_prefetch_args():
    """Prefetch paths para que ``listar_documentos_orden_compra`` no haga N+1.

    - ``facturas_proveedores``: directo desde OrdenCompra (related_name).
    - ``recepcion_set``: ya viene prefetch desde el ViewSet; aquí sólo
      aseguramos los movimientos de inventario anidados por recepción.
    - ``pedido`` / ``solicitud_compra``: FK simple → ``select_related``.
    """
    return [
        "facturas_proveedores",
        "recepcion_set",
        "recepcion_set__movimientoinventario_set",
    ]


def pedido_vinculado_de_oc(orden_compra):
    """``{id, folio}`` del pedido madre de una OC, o ``None``. Sin ``cliente``: no
    confundir con ``armar_pedido_vinculado`` de producción (#1150).

    OrdenCompra.pedido es ``null=True`` (modelo compras.OrdenCompra#L119).
    """
    pedido = getattr(orden_compra, "pedido", None)
    if not pedido:
        return None
    return {"id": pedido.pk, "folio": str(getattr(pedido, "folio", pedido.pk) or pedido.pk)}

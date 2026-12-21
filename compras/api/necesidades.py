"""Necesidades de compra (faltantes de pre-órdenes de producción).

- ``GET /compras/necesidades/``: una fila por necesidad (filtros ``?estatus``,
  ``?pre_orden``, ``?producto``).
- ``GET /compras/necesidades/agrupadas/``: las pendientes, una fila por material
  (y sucursal) con lo que compras necesita para decidir.
- ``POST /compras/ordenes/desde-necesidades/`` (``crear_ocs_desde_necesidades``):
  una OC consolidada en Borrador; dos si mezcla materia prima y producto terminado.

Alcance: siempre ``user.empresa`` (superusuario incluido), como el listado de OC.
"""
import math
from collections import defaultdict
from decimal import Decimal

from django.db import transaction
from django.utils import timezone
from rest_framework import mixins, serializers
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet

from catalogo.api.views import CODIGO_PRODUCTO_TERMINADO
from catalogo.models import ProductoVariante
from compras.models import NecesidadCompra, OrdenCompra, OrdenCompraDetalle
from compras.services.orden_compra_view_service import puede_ver_contabilidad
from nucleo.kpis import entero_param

N = NecesidadCompra.Estatus
CERO = Decimal("0")


def _f(x):
    return float(x) if x is not None else None


class NecesidadCompraSerializer(serializers.ModelSerializer):
    material = serializers.IntegerField(source="producto_id", read_only=True)
    material_nombre = serializers.SerializerMethodField()
    material_codigo = serializers.SerializerMethodField()
    # El color de la materia prima (necesidad de BOM) o el SKU de resurtido; ``null`` sin variante.
    variante = serializers.IntegerField(source="producto_variante_id", read_only=True, allow_null=True)
    unidad = serializers.CharField(source="unidad.clave", read_only=True, allow_null=True, default=None)
    pedido_folio = serializers.CharField(source="pedido.folio", read_only=True, allow_null=True, default=None)
    origen = serializers.CharField(source="pre_orden.origen", read_only=True)
    referencia = serializers.SerializerMethodField()
    orden_compra_folio = serializers.CharField(source="orden_compra.folio", read_only=True, allow_null=True, default=None)
    estatus_display = serializers.CharField(source="get_estatus_display", read_only=True)
    cantidad = serializers.FloatField(read_only=True)
    cantidad_recibida = serializers.FloatField(read_only=True)
    sobrante = serializers.FloatField(read_only=True)

    class Meta:
        model = NecesidadCompra
        fields = [
            "id", "material", "material_nombre", "material_codigo", "variante", "cantidad", "unidad", "pre_orden",
            "pedido", "pedido_folio", "origen", "referencia", "fecha_requerida", "estatus", "estatus_display", "orden_compra",
            "orden_compra_folio", "cantidad_recibida", "sobrante", "sucursal", "created_at",
        ]

    def get_material_nombre(self, obj):
        return _material(obj)[1]

    def get_material_codigo(self, obj):
        return _material(obj)[0]

    def get_referencia(self, obj):
        return _referencia(obj)


def _es_color_de_bom(n):
    """Necesidad de BOM con color: la variante es el color de la materia prima. La de
    un SKU de resurtido (``pre_orden_detalle``) se muestra como antes."""
    return n.producto_variante_id is not None and n.pre_orden_detalle_id is None


def _material(n):
    """``(codigo, nombre)`` del material. ``cod_proscai`` y, sin él, ``codigo``
    (``Producto.clave_material``, #1689); con color de BOM, el código de artículo de la
    variante y "Material - Color" (``producto_variante__color`` cargado)."""
    if _es_color_de_bom(n):
        v = n.producto_variante
        return (ProductoVariante.clave_material_de(v.sku, v.cod_proscai),
                ProductoVariante.nombre_material_de(n.producto.nombre, v.color.nombre))
    return n.producto.clave_material, n.producto.nombre


def _referencia(n):
    """``P-…`` (folio del pedido) o ``Resurtido · SKU`` para mostrar."""
    from produccion.services.pre_orden_service import referencia
    r = referencia(n.pre_orden)
    return r[len("pedido "):] if r.startswith("pedido ") else r


def _ultimas_compras(empresa_id, productos):
    """Último renglón comprado (OC autorizada o recibida) como
    ``(proveedor_id, proveedor_nombre, precio, fecha_oc, moneda)``. ``precio`` va
    en la moneda de esa OC, sin convertir; ``moneda`` es su ``codigo_iso``.

    Devuelve ``(por_variante, por_producto)``: ``por_variante[(producto_id,
    variante_id)]`` es la última compra de esa variante (``variante_id`` ``None`` =
    renglones sin variante) y ``por_producto[producto_id]`` la última del producto
    con cualquier variante. 1 consulta (DISTINCT ON por producto y variante); lo
    del producto sale de esas mismas filas."""
    if not productos:
        return {}, {}
    E = OrdenCompra.EstatusOrdenCompra
    filas = (
        OrdenCompraDetalle.objects.filter(
            producto_id__in=list(productos), orden_compra__empresa_id=empresa_id, orden_compra__activo=True,
            orden_compra__estatus__in=[E.AUTORIZADA, E.PARCIALMENTE_RECIBIDA, E.RECIBIDA],
        )
        .order_by("producto_id", "producto_variante_id", "-orden_compra__fecha_oc", "-id")
        .distinct("producto_id", "producto_variante_id")
        .values_list("producto_id", "producto_variante_id", "id", "orden_compra__proveedor_id",
                     "orden_compra__proveedor__nombre", "precio", "orden_compra__fecha_oc",
                     "orden_compra__moneda__codigo_iso")
    )
    por_variante, por_producto, orden = {}, {}, {}
    for prod, var, det_id, *datos in filas:
        por_variante[(prod, var)] = tuple(datos)
        # El más reciente del producto: mismo criterio que el DISTINCT ON (fecha, id).
        clave = (datos[3], det_id)
        if prod not in orden or clave > orden[prod]:
            orden[prod], por_producto[prod] = clave, tuple(datos)
    return por_variante, por_producto


class NecesidadCompraViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, GenericViewSet):
    serializer_class = NecesidadCompraSerializer

    def get_queryset(self):
        empresa = getattr(self.request.user, "empresa", None)
        if empresa is None:
            return NecesidadCompra.objects.none()
        qs = NecesidadCompra.objects.filter(empresa=empresa).select_related(
            "producto", "unidad", "pedido", "orden_compra", "pre_orden__pedido", "pre_orden__producto",
            "producto_variante__color",
        ).order_by("fecha_requerida", "id")
        p = self.request.query_params
        if p.get("estatus"):
            qs = qs.filter(estatus__in=[e for e in p["estatus"].split(",") if e])
        for campo in ("pre_orden", "producto", "orden_compra"):
            v = entero_param(self.request, campo)
            if v is not None:
                qs = qs.filter(**{f"{campo}_id": v})
        return qs

    @action(detail=False, methods=["get"], url_path="resumen")
    def resumen(self, request):
        """Badge del menú: ``{pendientes}`` (necesidades pendientes). 1 consulta."""
        return Response({"pendientes": self.get_queryset().filter(estatus=N.PENDIENTE).count()})

    @action(detail=False, methods=["get"], url_path="agrupadas")
    def agrupadas(self, request):
        """Pendientes por material y sucursal: total, pedidos, fecha más urgente,
        existencia, en tránsito, proveedor habitual y último costo (de la última
        compra del material) y las necesidades que agrupa. 4 consultas + 2 por
        sucursal distinta.

        #1849: ``ultimo_costo`` es el ``precio`` de un renglón de OC, así que sigue la
        regla de importes de la OC (``puede_ver_contabilidad``, una vez por petición):
        sin ella ``ultimo_costo`` y ``ultimo_costo_moneda`` salen ``null`` y
        ``puede_ver_importes: false`` en cada fila distingue "sin permiso" de "sin
        compras previas"."""
        from produccion.services.pre_orden_service import en_transito_por_material, existencias_por_material
        empresa = getattr(request.user, "empresa", None)
        if empresa is None:
            return Response([])
        ver_importes = puede_ver_contabilidad(request.user)
        necs = list(self.get_queryset().filter(estatus=N.PENDIENTE))
        grupos = defaultdict(list)
        for n in necs:
            grupos[(n.sucursal_id, n.producto_id, n.producto_variante_id)].append(n)

        def material(llave, lista):
            # Existencia y tránsito del color si es materia prima de BOM con color; del
            # producto (como siempre) sin color o en la compra directa de un SKU de resurtido.
            suc, prod, var = llave
            return (prod, var if _es_color_de_bom(lista[0]) else None)

        materiales_por_suc = defaultdict(set)
        for llave, lista in grupos.items():
            materiales_por_suc[llave[0]].add(material(llave, lista))
        ex, tr = {}, {}
        for suc, mats in materiales_por_suc.items():
            ex[suc] = existencias_por_material(empresa.pk, mats, suc)
            tr[suc] = en_transito_por_material(empresa.pk, mats, suc)
        ultimas_var, ultimas_prod = _ultimas_compras(empresa.pk, {p for _, p, _ in grupos})
        filas = []
        for (suc, prod, var), lista in grupos.items():
            n0 = lista[0]
            fechas = [n.fecha_requerida for n in lista if n.fecha_requerida]
            # Con variante (SKU de resurtido o color de materia prima) se usa la última
            # compra de ESA variante; si nunca se compró, la del producto. Sin variante, la del producto.
            u = (ultimas_var.get((prod, var)) if var else None) or ultimas_prod.get(prod)
            codigo, nombre = _material(n0)
            mat = material((suc, prod, var), lista)
            filas.append({
                "material": prod,
                # Compra directa de un SKU de resurtido o color de la materia prima del BOM.
                "variante": var,
                "sku": n0.producto_variante.sku if var else None,
                "material_nombre": nombre,
                "material_codigo": codigo,
                "unidad": n0.unidad.clave if n0.unidad_id else None,
                "sucursal": suc,
                "total_requerido": _f(sum((n.cantidad for n in lista), CERO)),
                "pedidos": len({n.pedido_id for n in lista}),
                "fecha_mas_urgente": min(fechas) if fechas else None,
                "existencia": _f(ex[suc].get(mat, CERO)),
                "en_transito": _f(tr[suc].get(mat, CERO)),
                "proveedor_habitual": {"id": u[0], "nombre": u[1]} if u and u[0] else None,
                "ultimo_costo": _f(u[2]) if u and ver_importes else None,
                # Moneda de la OC de ese costo (EC-1093): el costo no se convierte.
                "ultimo_costo_moneda": u[4] if u and ver_importes else None,
                "puede_ver_importes": ver_importes,
                "necesidades": [
                    {"id": n.pk, "cantidad": _f(n.cantidad), "pre_orden": n.pre_orden_id, "pedido": n.pedido_id,
                     "pedido_folio": n.pedido.folio if n.pedido_id else None, "origen": n.pre_orden.origen,
                     "referencia": _referencia(n), "fecha_requerida": n.fecha_requerida}
                    for n in lista
                ],
            })
        filas.sort(key=lambda f: (f["fecha_mas_urgente"] is None, f["fecha_mas_urgente"] or timezone.localdate(), f["material_nombre"] or ""))
        return Response(filas)


def redondear_compra(cantidad, producto):
    """Piezas a pedir: entero hacia arriba y, si el material lo define, al
    mínimo y al múltiplo de compra (``minimo_compra``/``multiplo_compra``)."""
    n = max(int(math.ceil(cantidad)), 1)
    minimo = getattr(producto, "minimo_compra", None)
    multiplo = getattr(producto, "multiplo_compra", None)
    if minimo:
        n = max(n, int(math.ceil(minimo)))
    if multiplo and multiplo > 0:
        m = Decimal(str(multiplo))
        n = int(math.ceil(Decimal(n) / m) * m)
    return n


def _tipo_compra(n):
    """PT si la necesidad es de un SKU de producto terminado (EC-1155): se compra por
    variante, con serie O, y solo se recibe en ``ALM-00`` (EC-1123). Lo demás es materia
    prima, también un PT sin variante, que una OC de PT no admite. Es la misma regla con
    que la edición de una OC de MP rechaza un SKU."""
    tipo = n.producto.tipo
    if n.producto_variante_id and tipo is not None and tipo.codigo == CODIGO_PRODUCTO_TERMINADO:
        return OrdenCompra.TipoCompra.PRODUCTO_TERMINADO
    return OrdenCompra.TipoCompra.MATERIA_PRIMA


@transaction.atomic
def crear_ocs_desde_necesidades(user, proveedor_id, necesidad_ids):
    """Una OC en Borrador con las necesidades pendientes, un renglón por
    material (redondeado con ``redondear_compra``); si mezclan materia prima y SKU de
    producto terminado, una por tipo (``_tipo_compra``). Las necesidades pasan a
    ``en_oc``; cada pre-orden registra ``oc_creada``. Devuelve las OC, la de MP primero."""
    from nucleo.models import Moneda
    from terceros.models import Proveedor
    empresa = getattr(user, "empresa", None)
    if empresa is None:
        raise ValidationError({"empresa": "El usuario no tiene una empresa asignada."})
    try:
        ids = {int(x) for x in (necesidad_ids or [])}
    except (TypeError, ValueError):
        raise ValidationError({"necesidades": "Lista de ids de necesidades."})
    if not ids:
        raise ValidationError({"necesidades": "Selecciona al menos una necesidad."})
    proveedor = Proveedor.objects.filter(pk=proveedor_id, empresa=empresa, activo=True).first() if proveedor_id else None
    if proveedor is None:
        raise ValidationError({"proveedor": "Proveedor no válido."})
    necs = list(
        # Mismos candados que antes (necesidad y producto); la variante y su color van
        # en LEFT JOIN, que Postgres no deja bloquear.
        NecesidadCompra.objects.select_for_update(of=("self", "producto")).filter(pk__in=ids, empresa=empresa)
        .select_related("producto__tipo", "producto_variante__color")
    )
    if len(necs) != len(ids):
        raise ValidationError({"necesidades": "Alguna necesidad no existe."})
    if any(n.estatus != N.PENDIENTE for n in necs):
        raise ValidationError({"necesidades": "Solo se consolidan necesidades pendientes."})
    sucursales = {n.sucursal_id for n in necs}
    if len(sucursales) > 1:
        raise ValidationError({"necesidades": "Las necesidades son de sucursales distintas; crea una OC por sucursal."})
    sucursal_id = sucursales.pop()
    moneda = (
        getattr(empresa, "moneda_base", None)
        or Moneda.objects.filter(empresa__isnull=True, codigo_iso="MXN", activo=True).first()
        or Moneda.objects.filter(empresa__isnull=True, activo=True).order_by("codigo_iso").first()
    )
    por_tipo = defaultdict(list)
    for n in necs:
        por_tipo[_tipo_compra(n)].append(n)
    return [
        _crear_oc(user, empresa, sucursal_id, proveedor, moneda, tipo, por_tipo[tipo])
        for tipo in (OrdenCompra.TipoCompra.MATERIA_PRIMA, OrdenCompra.TipoCompra.PRODUCTO_TERMINADO)
        if tipo in por_tipo
    ]


def _crear_oc(user, empresa, sucursal_id, proveedor, moneda, tipo_compra, necs):
    """La OC de ``crear_ocs_desde_necesidades`` para las necesidades de un tipo."""
    from produccion.models import PreOrdenEvento
    from produccion.services.pre_orden_service import eventos_oc
    por_material = defaultdict(list)
    for n in necs:
        por_material[(n.producto_id, n.producto_variante_id)].append(n)
    piezas = {p: redondear_compra(sum((n.cantidad for n in lista), CERO), lista[0].producto) for p, lista in por_material.items()}
    oc = OrdenCompra.objects.create(
        empresa=empresa, sucursal_id=sucursal_id, proveedor=proveedor, moneda=moneda, usuario=user,
        tipo_compra=tipo_compra, estatus=OrdenCompra.EstatusOrdenCompra.BORRADOR,
        fecha_oc=timezone.localdate(), total_piezas=sum(piezas.values()),
        observaciones="Consolidada desde necesidades de compra de pre-órdenes de producción.",
    )
    oc.pedidos.set({n.pedido_id for n in necs if n.pedido_id})
    for prod, lista in por_material.items():
        det = OrdenCompraDetalle.objects.create(
            orden_compra=oc, producto_id=prod[0], producto_variante_id=prod[1],
            descripcion=(_material(lista[0])[1] or "")[:200],
            cantidad=piezas[prod], piezas=piezas[prod], sucursal_id=sucursal_id,
        )
        NecesidadCompra.objects.filter(pk__in=[n.pk for n in lista]).update(
            estatus=N.EN_OC, orden_compra=oc, orden_compra_detalle=det, updated_at=timezone.now(),
        )
    eventos_oc(oc.pk, PreOrdenEvento.Evento.OC_CREADA, user)
    return oc

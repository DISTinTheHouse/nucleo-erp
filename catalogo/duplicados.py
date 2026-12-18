"""Productos y variantes repetidos de una empresa: diagnóstico y baja de los sobrantes.

El diagnóstico sólo lee. Agrupa:

- Productos con el mismo ``cod_proscai`` (igual, o igual salvo mayúsculas/espacios) o
  el mismo ``codigo``.
- Variantes con el mismo SKU (igual —no debería haber: ``uq_variante_empresa_sku``— o
  salvo mayúsculas/espacios), el mismo ``cod_proscai`` o la misma combinación producto +
  color + talla.

Para cada registro cuenta su uso: variantes y renglones de cualquier tabla que lo
referencie (existencias, movimientos, compras, producción, ventas, WMS...), leídos de
las relaciones del modelo, así que una tabla nueva entra sola.

Propuesta de baja (sólo para productos con el mismo ``cod_proscai`` exacto, el mismo
tipo y dos o más activos): se conserva el único activo con uso o, si ninguno tiene uso,
el más antiguo (el de menor id); los demás activos **sin ningún uso** se dan de baja
(``activo=False``, reversible). Si dos o más activos tienen uso, hay que fusionarlos a
mano y no se propone nada. Nunca se borra un renglón.
"""

import hashlib
from collections import defaultdict
from dataclasses import dataclass, field

from django.db import DatabaseError, transaction
from django.db.models import Count, Exists, OuterRef, Sum
from django.db.models.functions import Trim, Upper

from catalogo.models import Producto, ProductoVariante


def _uso(modelo, ids, excluir=()):
    """``{id: {tabla: renglones}}`` de todas las relaciones inversas de ``modelo``."""
    uso = defaultdict(dict)
    no_contadas = []
    if not ids:
        return uso, no_contadas
    for rel in modelo._meta.related_objects:
        relacionado, campo = rel.related_model, rel.field.name
        if (relacionado, campo) in excluir:
            continue
        tabla = f"{relacionado._meta.app_label}.{relacionado.__name__}.{campo}"
        try:
            with transaction.atomic():  # punto de guardado: un error no tumba la transacción
                filas = (
                    relacionado._base_manager.filter(**{f"{campo}__in": ids})
                    .values_list(campo).annotate(n=Count("pk")).order_by()
                )
                for pk, n in filas:
                    uso[pk][tabla] = n
        except DatabaseError as exc:
            no_contadas.append(f"{tabla}: {exc}".splitlines()[0])
    return uso, no_contadas


@dataclass
class Registro:
    obj: object
    uso: dict = field(default_factory=dict)

    @property
    def total_uso(self):
        return sum(self.uso.values())


@dataclass
class Grupo:
    criterio: str
    valor: str
    registros: list
    estado: str = ""  # resuelto, baja propuesta, fusionar a mano, tipos distintos, informativo
    conserva: object = None
    bajas: list = field(default_factory=list)


class DiagnosticoDuplicados:
    def __init__(self, empresa):
        self.empresa = empresa
        self.grupos_productos = []
        self.grupos_variantes = []
        self.no_contadas = []
        self.totales = {}
        # Códigos que existen como producto y como SKU de una variante (el artículo dado de
        # alta dos veces: como producto propio y como variante de su raíz).
        self.producto_y_variante = []  # (Registro del producto, Registro de la variante)
        self.cantidades_p = {}  # producto id -> existencia total (inventarios.Existencia.producto)
        self.cantidades_v = {}  # variante id -> existencia total

    # ------------------------------------------------------------ agrupación

    def _repetidos(self, qs, expresion=None, campo=None):
        """Valores (de ``campo`` o de la anotación ``expresion``) que aparecen más de una vez."""
        if expresion is not None:
            qs = qs.annotate(_v=expresion)
            campo = "_v"
        return [v for v, n in qs.values_list(campo).annotate(n=Count("id")).order_by() if n > 1]

    def calcular(self):
        empresa = self.empresa
        productos = Producto.objects.filter(empresa=empresa)
        variantes = ProductoVariante.objects.filter(empresa=empresa)

        # Productos.
        con_cod = productos.exclude(cod_proscai="")
        exactos = set(self._repetidos(con_cod, campo="cod_proscai"))
        normales = set(self._repetidos(con_cod, expresion=Upper(Trim("cod_proscai"))))
        codigos = set(self._repetidos(productos.exclude(codigo__isnull=True).exclude(codigo=""), campo="codigo"))
        ids_p = set()
        por_cod = defaultdict(list)
        por_normal = defaultdict(list)
        por_codigo = defaultdict(list)
        if exactos or normales:
            for p in (
                con_cod.annotate(_n=Upper(Trim("cod_proscai"))).filter(_n__in=normales | {c.strip().upper() for c in exactos})
                .select_related("tipo", "categoria_producto", "unidad_medida").order_by("id")
            ):
                por_normal[p._n].append(p)
                if p.cod_proscai in exactos:
                    por_cod[p.cod_proscai].append(p)
                ids_p.add(p.pk)
        if codigos:
            for p in productos.filter(codigo__in=codigos).select_related("tipo", "categoria_producto").order_by("id"):
                por_codigo[p.codigo].append(p)
                ids_p.add(p.pk)

        n_variantes = dict(
            ProductoVariante.objects.filter(producto_id__in=ids_p).values_list("producto_id").annotate(n=Count("id")).order_by()
        )
        uso_p, no_contadas = _uso(Producto, list(ids_p), excluir={(ProductoVariante, "producto")})
        self.no_contadas += no_contadas
        # El uso de las variantes de esos productos cuenta como uso del producto.
        ids_v_de_p = list(ProductoVariante.objects.filter(producto_id__in=ids_p).values_list("id", "producto_id"))
        uso_v_de_p, no_contadas = _uso(ProductoVariante, [v for v, _ in ids_v_de_p])
        self.no_contadas += no_contadas
        uso_por_producto = defaultdict(dict)
        for pk in ids_p:
            uso_por_producto[pk].update(uso_p.get(pk, {}))
            if n_variantes.get(pk):
                uso_por_producto[pk]["catalogo.ProductoVariante.producto"] = n_variantes[pk]
        for v_id, p_id in ids_v_de_p:
            for tabla, n in uso_v_de_p.get(v_id, {}).items():
                clave = f"variantes: {tabla}"
                uso_por_producto[p_id][clave] = uso_por_producto[p_id].get(clave, 0) + n

        def registros(objs):
            return [Registro(o, dict(uso_por_producto.get(o.pk, {}))) for o in objs]

        for cod in sorted(por_cod):
            grupo = Grupo("cod_proscai", cod, registros(por_cod[cod]))
            self._proponer(grupo)
            self.grupos_productos.append(grupo)
        for normal in sorted(por_normal):
            distintos = {p.cod_proscai for p in por_normal[normal]}
            if len(distintos) > 1:  # sólo si difieren en mayúsculas/espacios (los exactos ya salieron)
                self.grupos_productos.append(
                    Grupo("cod_proscai salvo mayúsculas/espacios", normal, registros(por_normal[normal]), "informativo")
                )
        for codigo in sorted(por_codigo):
            self.grupos_productos.append(Grupo("codigo", codigo, registros(por_codigo[codigo]), "informativo"))

        # Variantes.
        exactos_v = set(self._repetidos(variantes, campo="sku"))
        normales_v = set(self._repetidos(variantes, expresion=Upper(Trim("sku"))))
        cod_v = set(self._repetidos(variantes.exclude(cod_proscai__isnull=True).exclude(cod_proscai=""), campo="cod_proscai"))
        combos = {
            (p, c, t) for p, c, t, n in variantes.values_list("producto_id", "color_id", "talla_id").annotate(n=Count("id")).order_by()
            if n > 1
        }
        grupos_v = defaultdict(list)
        if exactos_v or normales_v:
            for v in variantes.annotate(_n=Upper(Trim("sku"))).filter(_n__in=normales_v | {s.strip().upper() for s in exactos_v}).order_by("id"):
                grupos_v[("sku" if v.sku in exactos_v else "sku salvo mayúsculas/espacios", v._n)].append(v)
        if cod_v:
            for v in variantes.filter(cod_proscai__in=cod_v).order_by("id"):
                grupos_v[("cod_proscai", v.cod_proscai)].append(v)
        if combos:
            productos_combo = {p for p, _, _ in combos}
            for v in variantes.filter(producto_id__in=productos_combo).order_by("id"):
                if (v.producto_id, v.color_id, v.talla_id) in combos:
                    grupos_v[("producto + color + talla", f"{v.producto_id}/{v.color_id}/{v.talla_id}")].append(v)
        ids_v = list({v.pk for vs in grupos_v.values() for v in vs})
        uso_v, no_contadas = _uso(ProductoVariante, ids_v)
        self.no_contadas += no_contadas
        nombres_v = {
            v.pk: v for v in ProductoVariante.objects.filter(pk__in=ids_v).select_related("producto", "color", "talla")
        }
        for (criterio, valor), vs in sorted(grupos_v.items()):
            if criterio == "sku salvo mayúsculas/espacios" and len({v.sku for v in vs}) < 2:
                continue
            self.grupos_variantes.append(
                Grupo(criterio, valor, [Registro(nombres_v[v.pk], dict(uso_v.get(v.pk, {}))) for v in vs], "informativo")
            )

        # Artículo como producto y como variante.
        from inventarios.models import Existencia

        dobles = list(
            productos.exclude(cod_proscai="")
            .filter(Exists(ProductoVariante.objects.filter(empresa=empresa, sku=OuterRef("cod_proscai"))))
            .select_related("tipo", "categoria_producto").order_by("cod_proscai", "id")
        )
        if dobles:
            vars_dobles = {
                v.sku: v for v in ProductoVariante.objects.filter(empresa=empresa, sku__in={p.cod_proscai for p in dobles})
                .select_related("producto", "color")
            }
            ids_d = [p.pk for p in dobles]
            uso_d, no_contadas = _uso(Producto, ids_d, excluir={(ProductoVariante, "producto")})
            self.no_contadas += no_contadas
            n_var_d = dict(
                ProductoVariante.objects.filter(producto_id__in=ids_d).values_list("producto_id").annotate(n=Count("id")).order_by()
            )
            uso_vd, no_contadas = _uso(ProductoVariante, [v.pk for v in vars_dobles.values()])
            self.no_contadas += no_contadas
            for p in dobles:
                uso = dict(uso_d.get(p.pk, {}))
                if n_var_d.get(p.pk):
                    uso["catalogo.ProductoVariante.producto"] = n_var_d[p.pk]
                v = vars_dobles[p.cod_proscai]
                self.producto_y_variante.append((Registro(p, uso), Registro(v, dict(uso_vd.get(v.pk, {})))))
        ids_todos = [r.obj.pk for g in self.grupos_productos for r in g.registros] + [r.obj.pk for r, _ in self.producto_y_variante]
        self.cantidades_p = dict(
            Existencia.objects.filter(producto_id__in=ids_todos).values_list("producto_id").annotate(c=Sum("cantidad")).order_by()
        )
        self.cantidades_v = dict(
            Existencia.objects.filter(producto_variante_id__in=[v.obj.pk for _, v in self.producto_y_variante])
            .values_list("producto_variante_id").annotate(c=Sum("cantidad")).order_by()
        )
        pv = self.producto_y_variante

        exactos_p = [g for g in self.grupos_productos if g.criterio == "cod_proscai"]
        self.totales = {
            "productos_de_la_empresa": productos.count(),
            "productos_activos": productos.filter(activo=True).count(),
            "variantes_de_la_empresa": variantes.count(),
            "codigos_de_producto_repetidos": len(exactos_p),
            "productos_en_esos_codigos": sum(len(g.registros) for g in exactos_p),
            "grupos_resueltos_un_solo_activo": sum(1 for g in exactos_p if g.estado == "resuelto"),
            "grupos_con_baja_propuesta": sum(1 for g in exactos_p if g.estado == "baja propuesta"),
            "productos_a_dar_de_baja": sum(len(g.bajas) for g in exactos_p),
            "grupos_a_fusionar_a_mano": sum(1 for g in exactos_p if g.estado == "fusionar a mano"),
            "grupos_con_tipos_distintos": sum(1 for g in exactos_p if g.estado == "tipos distintos"),
            "codigos_de_producto_casi_iguales": sum(1 for g in self.grupos_productos if g.criterio.startswith("cod_proscai salvo")),
            "codigo_corto_repetido": sum(1 for g in self.grupos_productos if g.criterio == "codigo"),
            "skus_de_variante_identicos": len(exactos_v),
            "skus_de_variante_casi_iguales": sum(1 for g in self.grupos_variantes if g.criterio.startswith("sku salvo")),
            "cod_proscai_de_variante_repetidos": sum(1 for g in self.grupos_variantes if g.criterio == "cod_proscai"),
            "variantes_mismo_producto_color_talla": sum(1 for g in self.grupos_variantes if g.criterio.startswith("producto + color")),
            "codigos_que_son_producto_y_variante": len({p.obj.cod_proscai for p, _ in pv}),
            "  productos_activos_con_codigo_de_variante": sum(1 for p, _ in pv if p.obj.activo),
            "  de_ellos_con_uso": sum(1 for p, _ in pv if p.obj.activo and p.total_uso),
            "  de_ellos_con_existencia_distinta_de_cero": sum(1 for p, _ in pv if p.obj.activo and self.cantidades_p.get(p.obj.pk)),
            "  productos_inactivos_con_codigo_de_variante": sum(1 for p, _ in pv if not p.obj.activo),
            "  variantes_con_uso": sum(1 for _, v in pv if v.total_uso),
        }
        return self

    def _proponer(self, grupo):
        activos = [r for r in grupo.registros if r.obj.activo]
        if len(activos) <= 1:
            grupo.estado = "resuelto"
            grupo.conserva = activos[0].obj if activos else None
            return
        if len({r.obj.tipo_id for r in activos}) > 1:
            grupo.estado = "tipos distintos"
            return
        con_uso = [r for r in activos if r.total_uso]
        if len(con_uso) > 1:
            grupo.estado = "fusionar a mano"
            return
        conserva = con_uso[0] if con_uso else min(activos, key=lambda r: r.obj.pk)
        grupo.conserva = conserva.obj
        grupo.bajas = [r.obj for r in activos if r is not conserva and not r.total_uso]
        grupo.estado = "baja propuesta"


def huella_ids(ids):
    """sha256 de los ids ordenados, separados por coma: identifica una lista aprobada."""
    return hashlib.sha256(",".join(str(i) for i in sorted(ids)).encode()).hexdigest()


def variantes_duplicadas_de_producto(empresa):
    """Variantes activas cuyo SKU es el código de un producto activo de la empresa (el
    artículo dado de alta como producto propio y como variante de su raíz) y que no
    tienen **ningún** uso (ni existencia, ni documentos). Regresa ``[(variante, productos)]``
    ordenado por SKU; ``productos`` son los activos con ese código."""
    candidatas = list(
        ProductoVariante.objects.filter(empresa=empresa, activo=True)
        .filter(Exists(Producto.objects.filter(empresa=empresa, activo=True, cod_proscai=OuterRef("sku"))))
        .select_related("producto", "color").order_by("sku")
    )
    uso, no_contadas = _uso(ProductoVariante, [v.pk for v in candidatas])
    if no_contadas:
        raise DatabaseError("No se pudo contar el uso de las variantes: " + "; ".join(no_contadas))
    productos = defaultdict(list)
    for p in Producto.objects.filter(empresa=empresa, activo=True, cod_proscai__in=[v.sku for v in candidatas]).order_by("id"):
        productos[p.cod_proscai].append(p)
    return [(v, productos[v.sku]) for v in candidatas if not uso.get(v.pk) and productos[v.sku]]

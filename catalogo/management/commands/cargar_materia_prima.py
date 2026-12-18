"""Carga del catálogo oficial de materia prima (telas y avíos) desde la plantilla de Proscai.

Uso::

    python manage.py cargar_materia_prima DOCS/datos/PLANTILLA-PRODUCTOS-MP_Lazzar_2.xlsx --empresa LAZZAR
    python manage.py cargar_materia_prima ... --empresa LAZZAR --aplicar --reporte /tmp/carga_mp.xlsx

Sin ``--aplicar`` es una simulación: escribe todo dentro de una transacción, lo verifica y
lo revierte, así que el reporte es el de la carga real. Con ``--aplicar`` lo deja guardado
y vuelve a verificar fuera de la transacción. Idempotente: correrla otra vez no duplica
nada (lo que ya existe sale como "sin cambios"). Las reglas están en
``catalogo/carga_materia_prima.py``. En producción la corre la tarea de mantenimiento
``cargar_materia_prima`` / ``cargar_materia_prima_aplicar`` de ``.github/workflows/vercel.yml``.
"""

import hashlib
from collections import Counter

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from auditoria.models import AuditoriaEvento
from catalogo.carga_materia_prima import CargaMateriaPrima, PlantillaInvalida, leer_plantilla
from nucleo.models import Empresa


def resolver_empresa(texto):
    """Empresa por ``codigo``, ``nombre_comercial`` o ``razon_social`` (sin distinguir
    mayúsculas, en ese orden); si ninguno es igual, por contener el texto. Debe dar una
    sola empresa activa."""
    texto = (texto or "").strip()
    if not texto:
        raise CommandError("Falta --empresa.")
    for campo in ("codigo", "nombre_comercial", "razon_social"):
        encontradas = list(Empresa.objects.filter(**{f"{campo}__iexact": texto}))
        if len(encontradas) == 1:
            return encontradas[0], f"{campo} = {texto!r}"
        if len(encontradas) > 1:
            raise CommandError(f"Hay {len(encontradas)} empresas con {campo} = {texto!r}: {_listar(encontradas)}")
    encontradas = list(Empresa.objects.filter(Q(nombre_comercial__icontains=texto) | Q(razon_social__icontains=texto)))
    if len(encontradas) == 1:
        return encontradas[0], f"nombre o razón social contiene {texto!r}"
    raise CommandError(
        f"No hay una sola empresa para {texto!r} ({len(encontradas)} parecidas). "
        f"Empresas: {_listar(Empresa.objects.all().order_by('pk'))}"
    )


def _listar(empresas):
    return "; ".join(
        f"id {e.pk} codigo={e.codigo!r} razon_social={e.razon_social!r} nombre_comercial={e.nombre_comercial!r} "
        f"activo={e.activo}"
        for e in empresas
    )


class Command(BaseCommand):
    help = (
        "Da de alta la materia prima (telas y avíos) de la plantilla de Proscai: un producto por "
        "código raíz y una variante por código de artículo (color del catálogo, sin talla), con los "
        "códigos literales. Sin --aplicar simula (escribe, verifica y revierte)."
    )

    def add_arguments(self, parser):
        parser.add_argument("archivo", help="Plantilla .xlsx (hoja 'Productos').")
        parser.add_argument("--empresa", required=True, help="Código, nombre comercial o razón social de la empresa.")
        parser.add_argument("--aplicar", action="store_true", help="Guarda la carga (sin esto, simulación).")
        parser.add_argument("--reporte", help="Ruta .xlsx donde dejar el reporte completo.")
        parser.add_argument(
            "--estricto", action="store_true",
            help="Omite lo que no es raíz + color del catálogo, los artículos sin precio y los de otra unidad "
            "(por defecto se suben como vienen en el Excel).",
        )

    def handle(self, *args, **options):
        ruta = options["archivo"]
        try:
            with open(ruta, "rb") as fh:
                huella = hashlib.sha256(fh.read()).hexdigest()
        except OSError as exc:
            raise CommandError(f"No se pudo leer '{ruta}': {exc}") from exc
        try:
            filas = leer_plantilla(ruta)
        except PlantillaInvalida as exc:
            raise CommandError(str(exc)) from exc
        empresa, como = resolver_empresa(options["empresa"])
        if not empresa.activo:
            raise CommandError(f"La empresa {empresa.pk} ({empresa.razon_social}) está inactiva.")

        carga = CargaMateriaPrima(filas, empresa, como_vienen=not options["estricto"])
        carga.al_escribir = lambda: self._auditar(carga, ruta, huella)
        carga.ejecutar(aplicar=options["aplicar"])
        self._imprimir(carga, ruta, huella, como)
        if options.get("reporte"):
            escribir_reporte_xlsx(carga, options["reporte"], ruta, huella)
            self.stdout.write(f"Reporte completo: {options['reporte']}")
        if carga.errores:
            raise CommandError(
                f"La carga no se guardó: {len(carga.errores)} error(es). " + " | ".join(carga.errores)
            )
        if carga.aplicado:
            self.stdout.write(self.style.SUCCESS("CARGA APLICADA Y VERIFICADA."))
        else:
            self.stdout.write(self.style.WARNING("SIMULACIÓN: todo se revirtió; no se guardó nada."))

    def _auditar(self, carga, ruta, huella):
        """Un evento de auditoría con lo que hizo la carga (dentro de su transacción)."""
        resumen = carga.resumen()
        AuditoriaEvento.objects.create(
            empresa=carga.empresa,
            modulo="catalogo",
            accion="CREATE",
            tabla="productos",
            despues_json={
                "proceso": "cargar_materia_prima",
                "modo": "como vienen" if carga.como_vienen else "estricto",
                "productos_propios": sorted(
                    p.cod for p in carga.productos.values() if p.accion == "crear" and p.cod in carga.propios
                ),
                "archivo": str(ruta),
                "sha256": huella,
                "resumen": resumen,
                "productos_creados": sorted(p.cod for p in carga.productos.values() if p.accion == "crear"),
                "variantes_creadas": sorted(v.fila.cod for v in carga.variantes if v.accion == "crear"),
                "actualizados": sorted(
                    [p.cod for p in carga.productos.values() if p.accion == "actualizar"]
                    + [v.fila.cod for v in carga.variantes if v.accion == "actualizar"]
                ),
            },
        )

    # ------------------------------------------------------------ salida

    def _imprimir(self, carga, ruta, huella, como):
        w = self.stdout.write
        modo = "APLICADA" if carga.aplicado else "SIMULACIÓN (se revirtió; no se guardó nada)"
        w("=" * 100)
        w(f"CARGA DE MATERIA PRIMA — {modo} — {'como vienen en el Excel' if carga.como_vienen else 'estricta'}")
        w(f"Archivo: {ruta}  sha256={huella}")
        e = carga.empresa
        w(f"Empresa: id {e.pk} codigo={e.codigo!r} razon_social={e.razon_social!r} (por {como})")
        if carga.errores and not carga._planeado_completo:
            for err in carga.errores:
                w(f"ERROR: {err}")
            return
        w("-" * 100)
        w("Catálogos usados:")
        w(f"  Tipo MP: id {carga.tipo_mp.pk}")
        for nombre, cats in sorted(carga.categorias.items()):
            for c in cats:
                w(f"  Categoría {c.nombre!r}: id {c.pk} codigo={c.codigo!r} linea={c.linea!r} activo={c.activo}")
        for u in carga.unidades_todas:
            w(
                f"  Unidad {u.clave!r}: id {u.pk} nombre={u.nombre!r} activo={u.activo} "
                f"(productos de la empresa: {carga.uso_unidades.get(u.pk, 0)})"
            )
        for valor in sorted(carga._valores_impuesto):
            imp, error = carga._impuesto(valor)
            w(f"  Impuesto {valor!r}: " + (f"id {imp.pk} codigo={imp.codigo!r} tasa={imp.tasa}" if imp else error))
        w(f"  Colores con clave Proscai en el catálogo: {len(carga.colores)}")
        for nota in carga.homologaciones:
            w(f"  {nota}")
        w("-" * 100)
        w("RESUMEN")
        for k, v in carga.resumen().items():
            w(f"  {k}: {v}")

        productos = sorted(carga.productos.values(), key=lambda p: p.cod)
        creados = [p for p in productos if p.accion == "crear"]
        w("-" * 100)
        w(f"PRODUCTOS MAESTROS {'CREADOS' if carga.aplicado else 'A CREAR'} ({len(creados)})")
        for p in creados:
            c = p.campos
            w(
                f"  {p.cod!r} | {c['nombre']} | {_nombre(c['categoria_producto'])} | {_clave(c['unidad_medida'])} | "
                f"precio={c['precio_base']} | {len(p.variantes)} variantes | nombre: {p.origen_nombre}"
                + (f" | PRODUCTO PROPIO: {carga.propios[p.cod]}" if p.cod in carga.propios else "")
            )
        variantes = sorted(carga.variantes, key=lambda v: v.fila.cod)
        creadas = [v for v in variantes if v.accion == "crear"]
        w("-" * 100)
        w(f"VARIANTES {'CREADAS' if carga.aplicado else 'A CREAR'} ({len(creadas)})")
        for v in creadas:
            w(
                f"  {v.fila.cod!r} -> maestro {v.maestro.cod!r} | color {v.clave} {v.color.nombre} (id {v.color.pk}) | "
                f"precio={v.precio}{' (del maestro)' if v.precio_heredado else ''}"
                f"{' (sin precio en el Excel)' if v.fila.cod in carga.precio_cero else ''}"
            )
        actualizados = [p for p in productos if p.accion == "actualizar"] + [v for v in variantes if v.accion == "actualizar"]
        w("-" * 100)
        w(f"REGISTROS {'ACTUALIZADOS' if carga.aplicado else 'A ACTUALIZAR'} ({len(actualizados)})")
        for r in actualizados:
            cod = r.cod if hasattr(r, "cod") else r.fila.cod
            cambios = ", ".join(f"{k}: {a!r} -> {_corto(b)!r}" for k, (a, b) in r.cambios.items())
            w(f"  {type(r).__name__.replace('Plan', '')} {cod!r}: {cambios}")
        sin_cambios = [p for p in productos if p.accion == "sin cambios"] + [v for v in variantes if v.accion == "sin cambios"]
        w("-" * 100)
        w(f"YA EXISTÍAN SIN CAMBIOS ({len(sin_cambios)})")
        for r in sin_cambios:
            cod = r.cod if hasattr(r, "cod") else r.fila.cod
            w(f"  {type(r).__name__.replace('Plan', '')} {cod!r}")
        con_diferencias = [r for r in [*productos, *variantes] if r.diferencias and not r.omitido]
        w("-" * 100)
        w(f"VALORES DISTINTOS EN LA BASE QUE SE RESPETARON ({len(con_diferencias)})")
        for r in con_diferencias:
            cod = r.cod if hasattr(r, "cod") else r.fila.cod
            dif = ", ".join(f"{k}: BD={a!r} archivo={_corto(b)!r}" for k, (a, b) in r.diferencias.items())
            w(f"  {type(r).__name__.replace('Plan', '')} {cod!r}: {dif}")
        w("-" * 100)
        omitidos = sorted(carga.omitidos, key=lambda o: o["renglon"])
        w(f"RENGLONES OMITIDOS ({len(omitidos)})")
        motivos = Counter(_tipo_motivo(o["motivo"]) for o in omitidos)
        for motivo, n in motivos.most_common():
            w(f"  [{n}] {motivo}")
        for o in omitidos:
            w(f"  renglón {o['renglon']} {o['codigo']!r} ({o['nombre']}): {o['motivo']}")
        w("-" * 100)
        w(f"CÓDIGOS REPETIDOS EN EL ERP ({len(carga.duplicados)})")
        for cod, prods in sorted(carga.duplicados.items()):
            w(f"  {cod!r}:")
            for prod in prods:
                w(
                    f"    id {prod.pk} | {prod.nombre} | activo={prod.activo} | tipo={_clave(prod.tipo)} | "
                    f"categoria_id={prod.categoria_producto_id} | unidad_id={prod.unidad_medida_id} | "
                    f"precio={prod.precio_base} | variantes={getattr(prod, 'n_variantes', '?')} | "
                    f"alta={prod.created_at:%Y-%m-%d}"
                )
        w("-" * 100)
        w("COLORES NUEVOS REGISTRADOS: 0")
        w(
            "  Un color exige nombre, código y codigo_hex; la plantilla sólo trae la clave dentro del código, "
            "así que no se inventa ninguno."
        )
        w(f"CLAVES DE 3 CARACTERES QUE NO SON DE NINGÚN COLOR DEL CATÁLOGO ({len(carga.claves_faltantes)})")
        for clave, codigos in sorted(carga.claves_faltantes.items(), key=lambda x: (-len(x[1]), x[0])):
            w(f"  {clave!r}: {len(codigos)} artículos: {', '.join(repr(c) for c in sorted(codigos))}")
        w("-" * 100)
        w(f"OBSERVACIONES ({len(carga.observaciones)})")
        for o in sorted(carga.observaciones, key=lambda o: (o["renglon"] or 0, o["codigo"])):
            w(f"  renglón {o['renglon'] or '-'} {o['codigo']!r}: {o['detalle']}")
        w("-" * 100)
        w("VERIFICACIÓN (relectura de la base dentro de la transacción)")
        _imprimir_verificacion(w, carga.verificacion)
        if carga.aplicado:
            w("VERIFICACIÓN POSTERIOR (relectura después de guardar)")
            _imprimir_verificacion(w, carga.verificacion_posterior)
        if carga.conteos:
            w("TABLAS PROTEGIDAS Y ACTIVOS (antes -> después; esperado)")
            for k in carga.conteos["antes"]:
                w(f"  {k}: {carga.conteos['antes'][k]} -> {carga.conteos['despues'][k]} (esperado {carga.conteos['esperado'][k]})")
        w("-" * 100)
        w(f"ERRORES ({len(carga.errores)})")
        for err in carga.errores:
            w(f"  {err}")
        w("=" * 100)


def _imprimir_verificacion(w, v):
    if not v:
        w("  (no se llegó a verificar)")
        return
    w(f"  Productos: {v['productos_verificados']} de {v['productos_esperados']} correctos")
    w(f"  Variantes: {v['variantes_verificadas']} de {v['variantes_esperadas']} correctas")
    w(f"  Variantes ligadas a su producto maestro: {v['variantes_ligadas_a_su_maestro']} de {v['variantes_esperadas']}")
    for f in v["fallas"]:
        w(f"  FALLA: {f}")


def _nombre(valor):
    return getattr(valor, "nombre", None) or "(vacía)"


def _clave(valor):
    return getattr(valor, "clave", None) or getattr(valor, "codigo", None) or "(vacía)"


def _corto(valor):
    if hasattr(valor, "pk"):
        return getattr(valor, "codigo", None) or getattr(valor, "clave", None) or getattr(valor, "nombre", None) or valor.pk
    return valor


def _tipo_motivo(motivo):
    """Agrupa motivos parecidos para el resumen (quita lo que cambia de renglón a renglón)."""
    if motivo.startswith("Combinación de dos colores") or motivo.startswith("Termina en dos claves"):
        return "Dos colores en el código (una variante lleva un solo color)"
    if "no es la clave Proscai de ningún color" in motivo:
        return "Clave de 3 caracteres que no es de ningún color del catálogo"
    if motivo.startswith("El sufijo"):
        return "Sufijo que no es clave de color (talla, número u otro largo)"
    if motivo.startswith("Sin precio_base"):
        return "Sin precio en el renglón ni en su maestro (la variante lo exige)"
    if motivo.startswith("Su maestro"):
        return "Su maestro no se carga"
    if "no es la de su maestro" in motivo:
        return "Unidad o categoría distinta a la de su maestro"
    if " + talla '" in motivo or (motivo.startswith("Es el artículo") and "no lleva talla" in motivo):
        return "Color + talla (la materia prima no lleva talla)"
    if motivo.startswith("Su raíz"):
        return "Raíz con espacios o raíz omitida"
    return motivo.split(":")[0][:90]


def escribir_reporte_xlsx(carga, destino, ruta, huella):
    from openpyxl import Workbook
    from openpyxl.styles import Font

    libro = Workbook()
    hoja = libro.active
    hoja.title = "Resumen"
    hoja.append(["Carga de materia prima", "APLICADA" if carga.aplicado else "SIMULACIÓN (no se guardó)"])
    hoja.append(["Archivo", str(ruta)])
    hoja.append(["sha256", huella])
    hoja.append(["Empresa", f"{carga.empresa.pk} {carga.empresa.codigo} {carga.empresa.razon_social}"])
    for k, v in carga.resumen().items():
        hoja.append([k, v])
    for err in carga.errores:
        hoja.append(["ERROR", err])

    def tabla(titulo, encabezados, renglones):
        h = libro.create_sheet(titulo)
        h.append(encabezados)
        for celda in h[1]:
            celda.font = Font(bold=True)
        for r in renglones:
            h.append([("" if x is None else x if isinstance(x, (int, float, str)) else str(x)) for x in r])

    productos = sorted(carga.productos.values(), key=lambda p: p.cod)
    variantes = sorted(carga.variantes, key=lambda v: v.fila.cod)
    tabla(
        "Productos creados",
        ["cod_proscai", "id", "nombre", "origen del nombre", "categoria", "unidad", "impuesto", "sat_prodserv",
         "sat_unidad", "precio_base", "variantes"],
        [
            [p.cod, getattr(p.objeto, "pk", None) if carga.aplicado else None, p.campos["nombre"], p.origen_nombre,
             _nombre(p.campos["categoria_producto"]), _clave(p.campos["unidad_medida"]),
             getattr(p.campos.get("impuesto"), "nombre", ""), getattr(p.campos.get("sat_prodserv"), "codigo", ""),
             getattr(p.campos.get("sat_unidad"), "codigo", ""), p.campos["precio_base"], len(p.variantes)]
            for p in productos if p.accion == "crear"
        ],
    )
    tabla(
        "Variantes creadas",
        ["sku (= cod_proscai)", "id", "maestro", "clave color", "color", "precio_base", "precio del maestro",
         "sin precio en el Excel", "activo"],
        [
            [v.fila.cod, getattr(v.objeto, "pk", None) if carga.aplicado else None, v.maestro.cod, v.clave,
             v.color.nombre, v.precio, "sí" if v.precio_heredado else "",
             "sí (0, completar)" if v.fila.cod in carga.precio_cero else "", "SI" if v.activo else "NO"]
            for v in variantes if v.accion == "crear"
        ],
    )
    tabla(
        "Productos propios",
        ["cod_proscai (como viene)", "id", "nombre", "acción", "por qué no es raíz + color del catálogo"],
        [
            [p.cod, getattr(p.objeto, "pk", None) if carga.aplicado else None, p.campos["nombre"], p.accion,
             carga.propios[p.cod]]
            for p in productos if p.cod in carga.propios
        ],
    )
    tabla(
        "Códigos repetidos en el ERP",
        ["código", "id", "nombre", "activo", "tipo", "variantes", "alta"],
        [
            [cod, prod.pk, prod.nombre, "SI" if prod.activo else "NO", _clave(prod.tipo),
             getattr(prod, "n_variantes", ""), f"{prod.created_at:%Y-%m-%d}"]
            for cod, prods in sorted(carga.duplicados.items()) for prod in prods
        ],
    )
    tabla(
        "Actualizados",
        ["tipo", "código", "cambios"],
        [["Producto", p.cod, ", ".join(f"{k}: {a} -> {_corto(b)}" for k, (a, b) in p.cambios.items())]
         for p in productos if p.accion == "actualizar"]
        + [["Variante", v.fila.cod, ", ".join(f"{k}: {a} -> {_corto(b)}" for k, (a, b) in v.cambios.items())]
           for v in variantes if v.accion == "actualizar"],
    )
    tabla(
        "Existentes sin cambios",
        ["tipo", "código", "valores distintos que se respetaron"],
        [["Producto", p.cod, ", ".join(f"{k}: BD={a} archivo={_corto(b)}" for k, (a, b) in p.diferencias.items())]
         for p in productos if p.accion == "sin cambios"]
        + [["Variante", v.fila.cod, ", ".join(f"{k}: BD={a} archivo={_corto(b)}" for k, (a, b) in v.diferencias.items())]
           for v in variantes if v.accion == "sin cambios"],
    )
    tabla(
        "Omitidos",
        ["renglón", "código", "nombre", "grupo", "motivo"],
        [[o["renglon"], o["codigo"], o["nombre"], _tipo_motivo(o["motivo"]), o["motivo"]]
         for o in sorted(carga.omitidos, key=lambda o: o["renglon"])],
    )
    tabla(
        "Claves sin color",
        ["clave", "artículos", "códigos"],
        [[k, len(c), ", ".join(sorted(c))] for k, c in sorted(carga.claves_faltantes.items(), key=lambda x: (-len(x[1]), x[0]))],
    )
    tabla(
        "Observaciones",
        ["renglón", "código", "detalle"],
        [[o["renglon"], o["codigo"], o["detalle"]] for o in sorted(carga.observaciones, key=lambda o: (o["renglon"] or 0, o["codigo"]))],
    )
    v = carga.verificacion_posterior or carga.verificacion or {}
    tabla(
        "Verificación",
        ["concepto", "valor"],
        [[k, val] for k, val in v.items() if k != "fallas"] + [["FALLA", f] for f in v.get("fallas", [])]
        + ([[f"{k} (antes -> después; esperado)", f"{carga.conteos['antes'][k]} -> {carga.conteos['despues'][k]}; "
             f"{carga.conteos['esperado'][k]}"] for k in carga.conteos["antes"]] if carga.conteos else []),
    )
    libro.save(destino)

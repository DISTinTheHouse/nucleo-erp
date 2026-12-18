"""Carga del catálogo oficial de materia prima (telas y avíos) desde Proscai.

Lee la plantilla ``PLANTILLA-PRODUCTOS-MP`` (hoja ``Productos``: maestros y artículos en
la misma hoja) y, para una empresa, da de alta:

- un ``Producto`` por código raíz, con su ``cod_proscai`` tal cual viene, y
- una ``ProductoVariante`` por código de artículo: ``sku`` y ``cod_proscai`` son el código
  de Proscai literal (no se quitan ni se agregan guiones, espacios, diagonales ni nada) y
  el color es el del catálogo cuya ``cod_proscai`` es la clave del código. Sin talla: la
  materia prima se maneja por raíz y color.

La raíz y el color salen del código, sin adivinar:

- Con guion, la raíz es todo hasta el último guion, guion incluido, y lo que sigue es la
  clave del color: ``1CONFO-BLA`` = ``1CONFO-`` + ``BLA``. El renglón ``1CONFO-`` (nada
  después del guion) es el del maestro.
- Sin guion, la regla del SKU oficial (EC-1057, ``catalogo.codigos``): raíz + 3
  caracteres de color, sin separador (``2CE7C44MAR`` = ``2CE7C44`` + ``MAR``), sólo si esos
  3 caracteres son la clave de un color del catálogo.

Lo que no cabe en raíz + un color del catálogo no se carga y sale en el reporte con su
motivo: claves que no son de ningún color (un color nuevo exige ``codigo_hex``, que la
plantilla no trae, así que no se da de alta), tallas o números (``-CH``, ``3ERAZU2XC``),
dos colores (``-NEGMAR``, ``2CEF15BLAMAR``) y sufijos de otro largo.

Datos de cada tabla:

- Producto: nombre, descripción, tipo MP, categoría (TELAS/AVIOS de la empresa), unidad,
  impuesto, claves SAT, precio y ``activo`` del renglón del maestro; ``es_compras`` en
  verdadero (catálogo oficial de compras, ver el modelo). Si el archivo no trae el renglón
  del maestro, la categoría, la unidad, el impuesto y las claves SAT salen de sus
  artículos cuando todos coinciden. El nombre sale de la parte común de los nombres de sus
  artículos o, con uno solo, de su nombre sin el color al final. El precio se queda vacío.
- Variante: color, precio y ``activo`` de su renglón; el nombre lo arma el modelo
  (producto - color). Sin precio en el renglón, el del maestro, como decía la plantilla
  de variantes ("solo si es distinto al del producto"). Sin ninguno de los dos no se carga:
  ``precio_base`` es obligatorio y no se inventa.
- Un artículo cuya categoría o unidad no es la de su maestro no se carga: en el ERP la
  unidad y la categoría son del producto, y comprarlo en otra unidad descuadraría
  cantidades.

Lo que ya existe en la empresa (por ``cod_proscai`` exacto en productos y por ``sku``
exacto en variantes) no se duplica: sólo se llenan los campos vacíos y ``es_compras``. Lo
que ya tiene un valor distinto se respeta y sale en el reporte. Un código que ya existe
salvo mayúsculas o espacios, un SKU que es de otro producto o de otro color, o un
producto que ya tiene una variante de ese color no se tocan y salen como omitidos. No se
da de baja nada ni se tocan existencias, movimientos, compras ni producción.

Todo se escribe en una transacción. Antes de terminar se releen de la base todos los
registros de la carga y se comprueba que cada variante quedó ligada a su maestro y a su
color, y que las tablas protegidas tienen las mismas filas. Si algo no cuadra, o si es
simulación, se revierte entero.
"""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import DatabaseError, connection, transaction
from django.db.models import Count
from django.db.models.functions import Trim, Upper

from catalogo.codigos import LARGO_COLOR_SKU_PROSCAI
from catalogo.models import CategoriaProducto, Color, Producto, ProductoVariante, TipoProducto
from nucleo.models import Impuesto, SatClaveProdServ, SatClaveUnidad, UnidadMedida

HOJA = "Productos"
ENCABEZADOS = (
    "cod_proscai", "nombre", "descripcion", "tipo", "categoria", "unidad_medida",
    "impuesto", "sat_clave_prodserv", "sat_clave_unidad", "precio_base", "activo",
)
LARGO_CLAVE = LARGO_COLOR_SKU_PROSCAI
TIPO_MP = "MP"
# Una raíz que no viene en el archivo (``2CE7C44`` de ``2CE7C44MAR``) sólo se infiere si
# tiene al menos el largo del código maestro más corto de la plantilla oficial (5).
LARGO_MINIMO_RAIZ = 5
# Tallas que siguen a una clave de color en un código sin guion: números, CH, M, G, XG,
# XCH, 2XC, 3XG...
TALLA = re.compile(r"^(\d{1,2}|X{0,2}CH|[CMG]|X{1,2}G|\dX[CG]|XC)$")
VALORES_ACTIVO = {"SI": True, "NO": False, "": True}
# La plantilla dice "La unidad va como viene en Proscai: nosotros la homologamos". Si la
# clave de Proscai no existe tal cual en ``UnidadMedida``, se busca la unidad del ERP por
# estas claves, en orden (H87 y MTR son las claves SAT de pieza y metro), y si no por su
# nombre. Una sola coincidencia; si hay varias por nombre, no se elige ninguna.
HOMOLOGACION_UNIDADES = {
    "PZA": (("H87", "PZ", "PZS", "PIEZA", "PIEZAS", "PZAS"), ("PIEZA", "PIEZAS")),
    "MTS": (("MTR", "M", "MT", "METRO", "METROS"), ("METRO", "METROS")),
}

# Lo que la carga no debe tocar: se cuenta antes y después dentro de la transacción.
TABLAS_PROTEGIDAS = (
    ("inventarios", "Existencia"),
    ("inventarios", "MovimientoInventario"),
    ("compras", "OrdenCompra"),
    ("compras", "OrdenCompraDetalle"),
    ("compras", "Recepcion"),
    ("produccion", "OrdenProduccion"),
    ("produccion", "BomDetalle"),
)

FK_PRODUCTO = ["empresa", "categoria_producto", "unidad_medida", "impuesto", "sat_prodserv", "sat_unidad", "tipo"]
FK_VARIANTE = ["empresa", "producto", "color", "talla"]
CAMPOS_FK_A_LLENAR = ("tipo", "categoria_producto", "unidad_medida", "impuesto", "sat_prodserv", "sat_unidad")


class PlantillaInvalida(Exception):
    """La plantilla no se puede leer como se espera: no se escribe nada."""


class _Revertir(Exception):
    """Sale de la transacción y la deshace (simulación o verificación fallida)."""


@dataclass
class Fila:
    renglon: int
    cod: str
    nombre: str
    descripcion: str
    tipo: str
    categoria: str
    unidad: str
    impuesto: str
    sat_prodserv: str
    sat_unidad: str
    precio: str
    activo: str
    error: str = ""


def leer_plantilla(ruta):
    """Renglones de la hoja ``Productos`` con sus valores tal cual (texto, ``""`` vacío).

    Levanta ``PlantillaInvalida`` si falta la hoja, si los encabezados no son los de la
    plantilla o si un código se repite. Un valor que no viene como texto (salvo el precio)
    no se convierte: el renglón queda con ``error`` y no se carga.
    """
    from openpyxl import load_workbook

    try:
        libro = load_workbook(ruta, read_only=True, data_only=True)
    except Exception as exc:  # archivo inexistente, corrupto o que no es xlsx
        raise PlantillaInvalida(f"No se pudo abrir la plantilla '{ruta}': {exc}") from exc
    try:
        if HOJA not in libro.sheetnames:
            raise PlantillaInvalida(f"La plantilla no tiene la hoja '{HOJA}' (tiene {libro.sheetnames}).")
        renglones = libro[HOJA].iter_rows(values_only=True)
        encabezado = tuple(next(renglones, None) or ())
        sobrantes = encabezado[len(ENCABEZADOS):]
        if encabezado[:len(ENCABEZADOS)] != ENCABEZADOS or any(v not in (None, "") for v in sobrantes):
            raise PlantillaInvalida(
                f"Los encabezados de '{HOJA}' no son los de la plantilla: {encabezado!r}; se esperan {ENCABEZADOS!r}."
            )
        filas = []
        for numero, valores in enumerate(renglones, start=2):
            valores = tuple(valores or ())
            extra = valores[len(ENCABEZADOS):]
            valores = (valores + (None,) * len(ENCABEZADOS))[:len(ENCABEZADOS)]
            if all(v in (None, "") for v in valores + extra):
                continue
            textos, problemas = [], []
            for columna, valor in zip(ENCABEZADOS, valores):
                if valor is None:
                    textos.append("")
                elif isinstance(valor, str):
                    textos.append(valor)
                elif columna == "precio_base" and isinstance(valor, (int, float, Decimal)) and not isinstance(valor, bool):
                    textos.append(str(valor))
                else:
                    textos.append(str(valor))
                    problemas.append(f"'{columna}' no viene como texto ({type(valor).__name__})")
            if any(v not in (None, "") for v in extra):
                problemas.append("trae datos fuera de las columnas de la plantilla")
            if not textos[0]:
                problemas.append("no trae cod_proscai")
            filas.append(Fila(numero, *textos, error="; ".join(problemas)))
    finally:
        libro.close()
    repetidos = {c: n for c, n in Counter(f.cod for f in filas if f.cod).items() if n > 1}
    if repetidos:
        detalle = ", ".join(
            f"{c!r} (renglones {', '.join(str(f.renglon) for f in filas if f.cod == c)})" for c in sorted(repetidos)
        )
        raise PlantillaInvalida(f"Códigos repetidos en la plantilla: {detalle}.")
    return filas


# ------------------------------------------------------------------ clasificación


@dataclass(frozen=True)
class Clase:
    tipo: str  # MAESTRO, VARIANTE u OMITIDO
    raiz: str = ""
    clave: str = ""
    motivo: str = ""


def _motivo_sufijo(sufijo, claves):
    if len(sufijo) == 2 * LARGO_CLAVE and sufijo[:LARGO_CLAVE] in claves and sufijo[LARGO_CLAVE:] in claves:
        return (
            f"Combinación de dos colores ('{sufijo[:LARGO_CLAVE]}' + '{sufijo[LARGO_CLAVE:]}'): "
            "una variante lleva un solo color del catálogo."
        )
    if len(sufijo) == LARGO_CLAVE:
        return f"'{sufijo}' no es la clave Proscai de ningún color del catálogo."
    return (
        f"El sufijo '{sufijo}' no es una clave de color (son de {LARGO_CLAVE} caracteres); "
        "la materia prima no lleva talla."
    )


def clasificar(codigos, claves_color):
    """``{código: Clase}``. ``claves_color``: las ``cod_proscai`` del catálogo de colores.

    Se clasifica de los códigos cortos a los largos: la raíz de un código sin guion es más
    corta y ya está clasificada cuando se le pregunta si es un maestro o un artículo.
    """
    codigos = set(codigos)
    claves = set(claves_color)
    resultado = {}
    for cod in sorted(codigos, key=lambda c: (len(c), c)):
        resultado[cod] = _clasificar_uno(cod, claves, resultado, codigos)
    return resultado


def _clasificar_uno(cod, claves, previos, codigos):
    if "-" in cod:
        i = cod.rfind("-")
        raiz, sufijo = cod[:i + 1], cod[i + 1:]
        if not sufijo:
            return Clase("MAESTRO", raiz=cod)
        if len(sufijo) == LARGO_CLAVE and sufijo in claves:
            return Clase("VARIANTE", raiz, sufijo)
        return Clase("OMITIDO", raiz, sufijo, _motivo_sufijo(sufijo, claves))
    if len(cod) <= LARGO_CLAVE:
        return Clase("MAESTRO", raiz=cod)
    # Un código que en el archivo tiene artículos de color (``cod`` + clave) es maestro.
    if not any(cod + k in codigos for k in claves):
        # Color + talla (``3ERAZUCH``, ``2CIN78NAR2XC``, ``3EPAZU28``): no cabe en una
        # variante sin talla ni es un producto aparte de su raíz.
        for j in range(2, len(cod) - LARGO_CLAVE):
            clave, cola = cod[j:j + LARGO_CLAVE], cod[j + LARGO_CLAVE:]
            if clave in claves and TALLA.match(cola):
                return Clase(
                    "OMITIDO", cod[:j], clave + cola,
                    f"Es '{cod[:j]}' + color '{clave}' + talla '{cola}': la materia prima no lleva talla.",
                )
        # Un artículo del archivo (raíz + color) seguido de algo más.
        for corte in range(len(cod) - 1, LARGO_CLAVE, -1):
            previa = previos.get(cod[:corte])
            if previa is not None and previa.tipo == "VARIANTE":
                cola = cod[corte:]
                if cola in claves:
                    motivo = _motivo_sufijo(previa.clave + cola, claves)
                else:
                    motivo = (
                        f"Es el artículo '{cod[:corte]}' ('{previa.raiz}' + color '{previa.clave}') seguido de "
                        f"'{cola}', que no es clave de color; la materia prima no lleva talla."
                    )
                return Clase("OMITIDO", previa.raiz, previa.clave + cola, motivo)
    raiz, clave = cod[:-LARGO_CLAVE], cod[-LARGO_CLAVE:]
    previa = previos.get(raiz)
    if clave in claves:
        if previa is not None and previa.tipo == "VARIANTE":
            return Clase("OMITIDO", previa.raiz, previa.clave + clave, _motivo_sufijo(previa.clave + clave, claves))
        if previa is not None and previa.tipo == "OMITIDO":
            return Clase("OMITIDO", raiz, clave, f"Su raíz '{raiz}' tampoco se carga: {previa.motivo}")
        if previa is not None:
            return Clase("VARIANTE", raiz, clave)
        if raiz != raiz.strip():
            return Clase(
                "OMITIDO", raiz, clave,
                f"Su raíz '{raiz}' tiene espacios al inicio o al final: no corresponde a ningún código maestro.",
            )
        if len(raiz) > LARGO_CLAVE and raiz[-LARGO_CLAVE:] in claves:
            return Clase(
                "OMITIDO", raiz[:-LARGO_CLAVE], raiz[-LARGO_CLAVE:] + clave,
                f"Termina en dos claves de color ('{raiz[-LARGO_CLAVE:]}' + '{clave}') y '{raiz}' no viene en "
                "el archivo: no se sabe si es la raíz o una combinación de colores.",
            )
        if len(raiz) >= LARGO_MINIMO_RAIZ:
            return Clase("VARIANTE", raiz, clave)
        # Raíz más corta que cualquier código maestro (``2CESP`` es "CIERRE ESPIRAL...",
        # no '2C' + ESPECIAL): no se inventa ese maestro; el código es un producto propio.
        return Clase("MAESTRO", raiz=cod)
    if previa is not None and previa.tipo == "MAESTRO":
        # La raíz viene en el archivo: lo que sigue ocupa el lugar del color y no es una clave.
        return Clase("OMITIDO", raiz, clave, _motivo_sufijo(clave, claves))
    return Clase("MAESTRO", raiz=cod)


def nombre_de_maestro(articulos):
    """Nombre de un maestro que no trae renglón propio, a partir de sus artículos.

    ``articulos``: ``(nombre, clave, nombre_del_color)``. Con dos o más, la parte común de
    sus nombres hasta el último espacio; con uno (o sin parte común), su nombre sin el
    color al final (el nombre del color del catálogo y/o su clave). Regresa
    ``(nombre, de_dónde_salió)``.
    """
    nombres = [n for n, _, _ in articulos]
    if len(nombres) >= 2:
        comun = _prefijo_comun(nombres)
        corte = comun if all(len(n) == len(comun) or n[len(comun)].isspace() for n in nombres) else comun[:max(comun.rfind(" "), 0)]
        corte = corte.rstrip(" -")
        if corte:
            return corte, "parte común de los nombres de sus artículos"
    nombre, clave, nombre_color = articulos[0]
    recorte = nombre.rstrip()
    if nombre_color and recorte.upper().endswith(" " + nombre_color.strip().upper()):
        recorte = recorte[:-len(nombre_color.strip())].rstrip()
    for ficha in (clave, "-" + clave):
        if recorte.endswith(" " + ficha):
            recorte = recorte[:-len(ficha)].rstrip()
            break
    recorte = recorte.rstrip(" -")
    if recorte and recorte != nombre.rstrip():
        return recorte, "nombre de su artículo sin el color"
    return nombre, "nombre de su artículo"


def _prefijo_comun(textos):
    primero, ultimo = min(textos), max(textos)
    i = 0
    while i < len(primero) and i < len(ultimo) and primero[i] == ultimo[i]:
        i += 1
    return primero[:i]


# ------------------------------------------------------------------ plan


@dataclass
class PlanProducto:
    cod: str
    fila: "Fila | None"
    campos: dict
    origen_nombre: str = "renglón del maestro"
    existente: "Producto | None" = None
    cambios: dict = field(default_factory=dict)
    diferencias: dict = field(default_factory=dict)
    omitido: str = ""
    variantes: list = field(default_factory=list)
    objeto: "Producto | None" = None

    @property
    def accion(self):
        if self.omitido:
            return "omitir"
        if self.existente is None:
            return "crear"
        return "actualizar" if self.cambios else "sin cambios"


@dataclass
class PlanVariante:
    fila: Fila
    maestro: PlanProducto
    clave: str
    color: Color
    precio: Decimal
    precio_heredado: bool
    activo: bool
    existente: "ProductoVariante | None" = None
    cambios: dict = field(default_factory=dict)
    diferencias: dict = field(default_factory=dict)
    omitido: str = ""
    objeto: "ProductoVariante | None" = None

    @property
    def accion(self):
        if self.omitido:
            return "omitir"
        if self.existente is None:
            return "crear"
        return "actualizar" if self.cambios else "sin cambios"


def _precio(texto):
    """``(Decimal | None, error)``: vacío = ``None``; 10 dígitos y 2 decimales como el modelo."""
    if texto == "":
        return None, ""
    try:
        valor = Decimal(texto)
    except InvalidOperation:
        return None, f"precio_base '{texto}' no es un número"
    if not valor.is_finite() or valor < 0:
        return None, f"precio_base '{texto}' no es válido"
    if valor.as_tuple().exponent < -2:
        return None, f"precio_base '{texto}' trae más de 2 decimales"
    if valor >= Decimal(10) ** 8:
        return None, f"precio_base '{texto}' excede 10 dígitos"
    return valor, ""


def _texto_valor(valor):
    if valor is None:
        return ""
    if isinstance(valor, (CategoriaProducto, Impuesto)):
        return valor.nombre
    if isinstance(valor, UnidadMedida):
        return valor.clave
    return getattr(valor, "codigo", None) or str(valor)


class CargaMateriaPrima:
    """Planea, escribe y verifica la carga de una plantilla para una empresa."""

    def __init__(self, filas, empresa, como_vienen=True):
        self.filas = filas
        self.empresa = empresa
        # Como vienen en el Excel (decisión del negocio, 2026-12-18): un código que no es
        # raíz + color del catálogo se da de alta como producto propio con su código
        # literal; un artículo sin precio entra en 0 (marcado para completar); un artículo
        # con otra unidad o categoría queda en su maestro (la unidad es del producto).
        # ``como_vienen=False`` omite esos renglones.
        self.como_vienen = como_vienen
        self.con_separador = set()  # SKUs literales con espacio entre raíz y color
        self.propios = {}  # código -> por qué no es raíz + color (se da de alta como producto propio)
        self.precio_cero = set()  # artículos sin precio en el Excel: variante en 0
        self.duplicados = {}  # código -> productos de la empresa con ese mismo código
        self.errores = []  # fatales: no se escribe nada
        self.omitidos = []  # dicts: renglon, codigo, motivo
        self.observaciones = []  # dicts: renglon, codigo, detalle
        self.homologaciones = []
        self.claves_faltantes = defaultdict(list)
        self.productos = {}  # cod -> PlanProducto
        self.variantes = []
        self.catalogos = {}
        self.verificacion = None
        self.verificacion_posterior = None
        self.conteos = None
        self.aplicado = False
        self._planeado = False
        self._planeado_completo = False
        # Lo llama ``ejecutar`` dentro de la transacción, después de escribir (el comando
        # deja ahí su evento de auditoría, que se revierte junto con la simulación).
        self.al_escribir = None

    # ---------------------------------------------------------------- catálogos

    def _cargar_catalogos(self):
        empresa = self.empresa
        tipos = list(TipoProducto.objects.filter(codigo=TIPO_MP))
        if len(tipos) != 1:
            self.errores.append(f"No hay exactamente un tipo de producto '{TIPO_MP}' en el catálogo (hay {len(tipos)}).")
        self.tipo_mp = tipos[0] if len(tipos) == 1 else None

        self.categorias = defaultdict(list)
        for cat in CategoriaProducto.objects.filter(empresa=empresa).order_by("id"):
            self.categorias[cat.nombre.strip().upper()].append(cat)

        # Catálogo completo de unidades (son pocas) y cuántos productos de la empresa usan
        # cada una, para el reporte y la homologación.
        self.unidades_todas = list(UnidadMedida.objects.order_by("clave"))
        self.uso_unidades = dict(
            Producto.objects.filter(empresa=empresa).values_list("unidad_medida_id").annotate(n=Count("id"))
        )
        self.unidades = {u.clave: u for u in self.unidades_todas}

        valores_impuesto = {f.impuesto for f in self.filas if f.impuesto}
        self.impuestos_por_nombre = defaultdict(list)
        self.impuestos_por_codigo = {}
        for imp in Impuesto.objects.all().order_by("id"):
            self.impuestos_por_nombre[imp.nombre].append(imp)
            self.impuestos_por_codigo[imp.codigo] = imp
        self._valores_impuesto = valores_impuesto

        self.sat_prodserv = {
            s.codigo: s for s in SatClaveProdServ.objects.filter(codigo__in={f.sat_prodserv for f in self.filas if f.sat_prodserv})
        }
        self.sat_unidad = {
            s.codigo: s for s in SatClaveUnidad.objects.filter(codigo__in={f.sat_unidad for f in self.filas if f.sat_unidad})
        }
        self.colores = {c.cod_proscai: c for c in Color.objects.exclude(cod_proscai__isnull=True).exclude(cod_proscai="")}

    def _categoria(self, valor):
        candidatas = self.categorias.get(valor.strip().upper(), [])
        if not candidatas:
            return None, f"la categoría '{valor}' no existe en la empresa"
        activas = [c for c in candidatas if c.activo] or candidatas
        exactas = [c for c in activas if c.nombre == valor] or activas
        if len(exactas) > 1:
            return None, f"hay {len(exactas)} categorías '{valor}' en la empresa"
        cat = exactas[0]
        if cat.linea:
            return None, f"la categoría '{valor}' es de la línea {cat.linea}, no de materia prima"
        return cat, ""

    def _unidad(self, valor):
        if valor in self.unidades:
            return self.unidades[valor], ""
        claves, nombres = HOMOLOGACION_UNIDADES.get(valor, ((), ()))
        por_clave = {u.clave.strip().upper(): u for u in self.unidades_todas}
        destino = next((por_clave[c] for c in claves if c in por_clave), None)
        if destino is None and nombres:
            por_nombre = [u for u in self.unidades_todas if u.nombre.strip().upper() in nombres]
            if len(por_nombre) > 1:
                return None, (
                    f"la unidad '{valor}' no existe y hay {len(por_nombre)} unidades que se llaman como ella: "
                    + ", ".join(f"'{u.clave}' ({u.nombre})" for u in por_nombre)
                )
            destino = por_nombre[0] if por_nombre else None
        if destino is not None:
            nota = f"Unidad '{valor}' de Proscai homologada a '{destino.clave}' ({destino.nombre}, id {destino.pk})."
            if nota not in self.homologaciones:
                self.homologaciones.append(nota)
            return destino, ""
        return None, f"la unidad '{valor}' no existe en el catálogo de unidades"

    def _impuesto(self, valor):
        if not valor:
            return None, ""
        por_nombre = self.impuestos_por_nombre.get(valor, [])
        if len(por_nombre) == 1:
            return por_nombre[0], ""
        if len(por_nombre) > 1:
            return None, f"hay {len(por_nombre)} impuestos llamados '{valor}'"
        if valor in self.impuestos_por_codigo:
            return self.impuestos_por_codigo[valor], ""
        return None, f"el impuesto '{valor}' no existe en el catálogo de impuestos"

    def _resolver(self, fila):
        """Valores de producto de un renglón: ``(valores, bloqueos, avisos)``."""
        valores, bloqueos, avisos = {}, [], []
        if fila.tipo != TIPO_MP:
            bloqueos.append(f"tipo '{fila.tipo}' no es {TIPO_MP}")
        valores["tipo"] = self.tipo_mp
        valores["categoria_producto"], error = self._categoria(fila.categoria)
        if error:
            bloqueos.append(error)
        valores["unidad_medida"], error = self._unidad(fila.unidad)
        if error:
            bloqueos.append(error)
        valores["impuesto"], error = self._impuesto(fila.impuesto)
        if error:
            bloqueos.append(error)
        valores["sat_prodserv"] = self.sat_prodserv.get(fila.sat_prodserv) if fila.sat_prodserv else None
        if fila.sat_prodserv and valores["sat_prodserv"] is None:
            avisos.append(f"la clave SAT de producto '{fila.sat_prodserv}' no existe en el catálogo SAT: se deja vacía")
        valores["sat_unidad"] = self.sat_unidad.get(fila.sat_unidad) if fila.sat_unidad else None
        if fila.sat_unidad and valores["sat_unidad"] is None:
            avisos.append(f"la clave SAT de unidad '{fila.sat_unidad}' no existe en el catálogo SAT: se deja vacía")
        if fila.activo not in VALORES_ACTIVO:
            bloqueos.append(f"activo '{fila.activo}' no es SI ni NO")
        valores["activo"] = VALORES_ACTIVO.get(fila.activo, True)
        return valores, bloqueos, avisos

    # ---------------------------------------------------------------- plan

    def _omitir(self, fila, motivo):
        self.omitidos.append({"renglon": fila.renglon, "codigo": fila.cod, "nombre": fila.nombre, "motivo": motivo})

    def _observar(self, renglon, codigo, detalle):
        self.observaciones.append({"renglon": renglon, "codigo": codigo, "detalle": detalle})

    def planear(self):
        if self._planeado:
            return
        self._planeado = True
        self._cargar_catalogos()
        if self.errores:
            return
        validas = [f for f in self.filas if not f.error]
        for fila in self.filas:
            if fila.error:
                self._omitir(fila, f"Renglón inválido: {fila.error}.")
        self.clases = clasificar([f.cod for f in validas], self.colores)
        por_cod = {f.cod: f for f in validas}

        # Maestros con renglón propio.
        maestros_omitidos = {}
        for fila in validas:
            clase = self.clases[fila.cod]
            if clase.tipo == "OMITIDO":
                if len(clase.clave) == LARGO_CLAVE and clase.clave not in self.colores and "no es la clave" in clase.motivo:
                    self.claves_faltantes[clase.clave].append(fila.cod)
                raiz_limpia = clase.raiz.strip()
                if (
                    self.como_vienen and clase.raiz != raiz_limpia and clase.clave in self.colores
                    and self.clases.get(raiz_limpia, Clase("")).tipo == "MAESTRO"
                ):
                    # '2CMO18 BLA': artículo BLA de '2CMO18' con su código tal cual (con el espacio).
                    self.clases[fila.cod] = Clase("VARIANTE", raiz_limpia, clase.clave)
                    self.con_separador.add(fila.cod)
                    self._observar(
                        fila.renglon, fila.cod,
                        f"el código trae un espacio entre la raíz '{raiz_limpia}' y el color '{clase.clave}'; "
                        "se carga como su variante con el código tal cual viene en el Excel",
                    )
                    continue
                if not self.como_vienen:
                    self._omitir(fila, clase.motivo)
                    continue
                self.propios[fila.cod] = clase.motivo
            elif clase.tipo != "MAESTRO":
                continue
            valores, bloqueos, avisos = self._resolver(fila)
            if not fila.nombre.strip():
                bloqueos.append("no trae nombre")
            if len(fila.nombre) > Producto._meta.get_field("nombre").max_length:
                bloqueos.append("el nombre excede 100 caracteres")
            if len(fila.descripcion) > Producto._meta.get_field("descripcion").max_length:
                bloqueos.append("la descripción excede 150 caracteres")
            if len(fila.cod) > Producto._meta.get_field("cod_proscai").max_length:
                bloqueos.append("el código excede 50 caracteres")
            precio, error = _precio(fila.precio)
            if error:
                avisos.append(f"{error}: el precio del producto se deja vacío")
            if bloqueos:
                motivo = "; ".join(bloqueos)
                self._omitir(fila, motivo[0].upper() + motivo[1:] + ".")
                maestros_omitidos[fila.cod] = motivo
                continue
            for aviso in avisos:
                self._observar(fila.renglon, fila.cod, aviso)
            self.productos[fila.cod] = PlanProducto(
                cod=fila.cod, fila=fila,
                campos={
                    **valores, "nombre": fila.nombre, "descripcion": fila.descripcion, "precio_base": precio,
                    "es_compras": True,
                },
            )

        # Artículos (variantes) y maestros sin renglón.
        sin_renglon = defaultdict(list)  # raíz -> [(fila, valores, avisos)]
        candidatas = []
        for fila in validas:
            clase = self.clases[fila.cod]
            if clase.tipo != "VARIANTE":
                continue
            if clase.raiz in maestros_omitidos:
                self._omitir(fila, f"Su maestro '{clase.raiz}' no se carga: {maestros_omitidos[clase.raiz]}.")
                continue
            valores, bloqueos, avisos = self._resolver(fila)
            tipo_bloqueos = [b for b in bloqueos if b.startswith("tipo ") or b.startswith("activo ")]
            if tipo_bloqueos:
                motivo = "; ".join(tipo_bloqueos)
                self._omitir(fila, motivo[0].upper() + motivo[1:] + ".")
                continue
            precio, error = _precio(fila.precio)
            if error:
                self._omitir(fila, error[0].upper() + error[1:] + ": la variante exige un precio válido.")
                continue
            if len(fila.cod) > ProductoVariante._meta.get_field("sku").max_length:
                self._omitir(fila, "El código excede 50 caracteres (largo del SKU).")
                continue
            avisos = avisos + [b + ": no se usa" for b in bloqueos if b.startswith("el impuesto") or b.startswith("hay ") and "impuestos" in b]
            candidatas.append((fila, clase, valores, bloqueos, avisos, precio))
            if clase.raiz not in por_cod:
                sin_renglon[clase.raiz].append((fila, valores, bloqueos))

        for raiz, articulos in sin_renglon.items():
            self._planear_maestro_sin_renglon(raiz, articulos)

        for fila, clase, valores, bloqueos, avisos, precio in candidatas:
            maestro = self.productos.get(clase.raiz)
            if maestro is None or maestro.omitido:
                motivo = maestro.omitido if maestro is not None else "no se pudo armar su maestro"
                self._omitir(fila, f"Su maestro '{clase.raiz}' no se carga: {motivo}")
                continue
            problemas = []
            for campo, nombre_campo in (("categoria_producto", "categoría"), ("unidad_medida", "unidad")):
                propio = valores.get(campo)
                if propio is None:
                    problemas.append(next((b for b in bloqueos if nombre_campo in b), f"{nombre_campo} inválida"))
                elif maestro.campos.get(campo) is not None and propio.pk != maestro.campos[campo].pk:
                    texto = (
                        f"su {nombre_campo} '{_texto_valor(propio)}' no es la de su maestro "
                        f"'{_texto_valor(maestro.campos[campo])}' (en el ERP la {nombre_campo} es del producto)"
                    )
                    if self.como_vienen:
                        self._observar(fila.renglon, fila.cod, texto + ": queda la de su maestro, revisar")
                    else:
                        problemas.append(texto)
            if problemas:
                motivo = "; ".join(problemas)
                self._omitir(fila, motivo[0].upper() + motivo[1:] + ".")
                continue
            for campo, etiqueta in (("impuesto", "impuesto"), ("sat_prodserv", "clave SAT de producto"), ("sat_unidad", "clave SAT de unidad")):
                propio, del_maestro = valores.get(campo), maestro.campos.get(campo)
                if propio is not None and (del_maestro is None or propio.pk != del_maestro.pk):
                    self._observar(
                        fila.renglon, fila.cod,
                        f"{etiqueta} '{_texto_valor(propio)}' distinta a la de su maestro "
                        f"'{_texto_valor(del_maestro) or '(vacía)'}': se queda la del producto",
                    )
            for aviso in avisos:
                self._observar(fila.renglon, fila.cod, aviso)
            heredado = False
            if precio is None:
                if maestro.campos.get("precio_base") is None:
                    if not self.como_vienen:
                        self._omitir(
                            fila,
                            "Sin precio_base en el renglón ni en su maestro: la variante lo exige y no se inventa.",
                        )
                        continue
                    precio = Decimal("0")
                    self.precio_cero.add(fila.cod)
                    self._observar(
                        fila.renglon, fila.cod,
                        "el Excel no trae precio ni en el artículo ni en su maestro; la variante lo exige: "
                        "se carga en 0, completar",
                    )
                else:
                    precio, heredado = maestro.campos["precio_base"], True
            color = self.colores[clase.clave]
            largo = len(f"{maestro.campos['nombre']} - {color.nombre}")
            if largo > ProductoVariante._meta.get_field("nombre").max_length:
                self._omitir(fila, "El nombre de la variante (producto - color) excedería 150 caracteres.")
                continue
            variante = PlanVariante(
                fila=fila, maestro=maestro, clave=clase.clave, color=color, precio=precio,
                precio_heredado=heredado, activo=valores["activo"],
            )
            maestro.variantes.append(variante)
            self.variantes.append(variante)

        self._cruzar_con_existentes()
        self._planeado_completo = True
        # Un maestro sin renglón sólo existe por sus artículos: sin ninguno, no se crea.
        for plan in list(self.productos.values()):
            if plan.fila is None and not plan.omitido and not any(v.accion != "omitir" for v in plan.variantes):
                del self.productos[plan.cod]

    def _planear_maestro_sin_renglon(self, raiz, articulos):
        campos = {"tipo": self.tipo_mp, "descripcion": "", "precio_base": None, "es_compras": True}
        motivos = []
        for campo, etiqueta in (("categoria_producto", "categoría"), ("unidad_medida", "unidad")):
            distintos = {v[campo].pk: v[campo] for _, v, _ in articulos if v.get(campo) is not None}
            if len(distintos) == 1:
                campos[campo] = next(iter(distintos.values()))
            elif not distintos:
                motivos.append(f"ninguno de sus artículos trae una {etiqueta} válida")
            elif self.como_vienen:
                campos[campo] = None
                self._observar(
                    None, raiz,
                    f"maestro sin renglón: sus artículos traen {etiqueta}s distintas "
                    f"({', '.join(sorted(_texto_valor(x) for x in distintos.values()))}); se deja vacía, completar",
                )
            else:
                motivos.append(
                    f"sus artículos traen {etiqueta}s distintas ({', '.join(sorted(_texto_valor(x) for x in distintos.values()))})"
                )
        for campo, etiqueta in (("impuesto", "impuesto"), ("sat_prodserv", "clave SAT de producto"), ("sat_unidad", "clave SAT de unidad")):
            distintos = {v[campo].pk: v[campo] for _, v, _ in articulos if v.get(campo) is not None}
            campos[campo] = next(iter(distintos.values())) if len(distintos) == 1 else None
            if len(distintos) > 1:
                self._observar(
                    None, raiz,
                    f"maestro sin renglón: sus artículos traen {etiqueta} distinta "
                    f"({', '.join(sorted(_texto_valor(x) for x in distintos.values()))}); se deja vacía",
                )
        campos["activo"] = any(v["activo"] for _, v, _ in articulos)
        nombres = [
            (f.nombre, self.clases[f.cod].clave, self.colores[self.clases[f.cod].clave].nombre)
            for f, _, _ in sorted(articulos, key=lambda a: a[0].renglon)
        ]
        campos["nombre"], origen = nombre_de_maestro(nombres)
        if len(raiz) > Producto._meta.get_field("cod_proscai").max_length:
            motivos.append("el código excede 50 caracteres")
        if len(campos["nombre"]) > Producto._meta.get_field("nombre").max_length:
            motivos.append("el nombre derivado excede 100 caracteres")
        plan = PlanProducto(cod=raiz, fila=None, campos=campos, origen_nombre=origen)
        if motivos:
            plan.omitido = "no se puede armar el maestro: " + "; ".join(motivos)
        self.productos[raiz] = plan

    def _cruzar_con_existentes(self):
        empresa = self.empresa
        codigos = set(self.productos)
        exactos = defaultdict(list)
        for prod in Producto.objects.filter(empresa=empresa, cod_proscai__in=codigos).select_related("tipo").order_by("id"):
            exactos[prod.cod_proscai].append(prod)
        normales = {c.strip().upper() for c in codigos}
        casi = defaultdict(list)
        for pk, cod, normal in (
            Producto.objects.filter(empresa=empresa).annotate(_n=Upper(Trim("cod_proscai")))
            .filter(_n__in=normales).exclude(cod_proscai__in=codigos).values_list("id", "cod_proscai", "_n")
        ):
            casi[normal].append((pk, cod))
        for plan in self.productos.values():
            if plan.omitido:
                continue
            parecidos = casi.get(plan.cod.strip().upper())
            if parecidos:
                plan.omitido = (
                    "ya existe " + ", ".join(f"'{c}' (id {pk})" for pk, c in parecidos)
                    + " con el mismo código salvo mayúsculas o espacios; no se duplica"
                )
                continue
            iguales = exactos.get(plan.cod, [])
            if len(iguales) > 1:
                self.duplicados[plan.cod] = iguales
                # Como vienen: si sólo uno de los repetidos está activo y es de MP, ése es el
                # que opera (el otro está dado de baja o es de otro tipo). Si no, no se elige.
                usables = [p for p in iguales if p.activo and (p.tipo_id is None or p.tipo.codigo == TIPO_MP)]
                ids_iguales = [p.pk for p in iguales]
                criterio = f"el único activo de {TIPO_MP}"
                categoria = plan.campos.get("categoria_producto")
                if len(usables) > 1 and categoria is not None:
                    # Varios activos: el que tiene la categoría que dice el Excel, si es uno solo.
                    usables = [p for p in usables if p.categoria_producto_id == categoria.pk] or usables
                    criterio = f"el único activo de {TIPO_MP} con la categoría del Excel ({categoria.nombre})"
                if not (self.como_vienen and len(usables) == 1):
                    plan.omitido = (
                        f"hay {len(iguales)} productos con ese código en la empresa (ids {ids_iguales}, "
                        f"{len(usables)} activos de {TIPO_MP}): no se sabe a cuál ligarlo"
                    )
                    continue
                self._observar(
                    plan.fila.renglon if plan.fila is not None else None, plan.cod,
                    f"hay {len(iguales)} productos con ese código en la empresa (ids {ids_iguales}); "
                    f"se usa {criterio}: id {usables[0].pk}",
                )
                iguales = usables
            if not iguales:
                continue
            existente = iguales[0]
            if existente.tipo_id is not None and existente.tipo.codigo != TIPO_MP:
                plan.omitido = f"ya existe como producto de tipo {existente.tipo.codigo} (id {existente.pk}); no se toca"
                continue
            plan.existente = existente
            for campo in CAMPOS_FK_A_LLENAR:
                actual, nuevo = getattr(existente, campo + "_id"), plan.campos.get(campo)
                if nuevo is None:
                    continue
                if actual is None:
                    plan.cambios[campo] = (None, nuevo)
                elif actual != nuevo.pk:
                    plan.diferencias[campo] = (_texto_valor(getattr(existente, campo)), _texto_valor(nuevo))
            for campo in ("descripcion",):
                actual, nuevo = getattr(existente, campo), plan.campos.get(campo)
                if nuevo and not actual:
                    plan.cambios[campo] = (actual, nuevo)
                elif nuevo and actual != nuevo:
                    plan.diferencias[campo] = (actual, nuevo)
            if existente.precio_base is None and plan.campos.get("precio_base") is not None:
                plan.cambios["precio_base"] = (None, plan.campos["precio_base"])
            elif plan.campos.get("precio_base") is not None and existente.precio_base != plan.campos["precio_base"]:
                plan.diferencias["precio_base"] = (existente.precio_base, plan.campos["precio_base"])
            if not existente.es_compras:
                plan.cambios["es_compras"] = (False, True)
            if existente.nombre != plan.campos["nombre"]:
                plan.diferencias["nombre"] = (existente.nombre, plan.campos["nombre"])
            if existente.activo != plan.campos["activo"]:
                plan.diferencias["activo"] = (existente.activo, plan.campos["activo"])

        # Un código que se crearía como producto y ya existe como SKU de una variante sería
        # el mismo artículo dos veces.
        por_crear = defaultdict(list)
        for plan in self.productos.values():
            if not plan.omitido and plan.existente is None:
                por_crear[plan.cod.strip().upper()].append(plan)
        if por_crear:
            for pk, sku, normal, de_cod, de_nombre in (
                ProductoVariante.objects.filter(empresa=empresa).annotate(_n=Upper(Trim("sku")))
                .filter(_n__in=set(por_crear)).values_list("id", "sku", "_n", "producto__cod_proscai", "producto__nombre")
            ):
                for plan in por_crear[normal]:
                    if not plan.omitido:
                        plan.omitido = (
                            f"ya existe como variante '{sku}' (id {pk}) del producto '{de_cod or de_nombre}'; no se duplica"
                        )
        if self.duplicados:
            ids = [p.pk for prods in self.duplicados.values() for p in prods]
            con_variantes = dict(
                ProductoVariante.objects.filter(producto_id__in=ids).values_list("producto_id").annotate(n=Count("id"))
            )
            for prods in self.duplicados.values():
                for prod in prods:
                    prod.n_variantes = con_variantes.get(prod.pk, 0)

        # Variantes.
        vivas = [v for v in self.variantes if not v.omitido]
        for v in vivas:
            if v.maestro.omitido:
                v.omitido = f"Su maestro '{v.maestro.cod}' no se carga: {v.maestro.omitido}."
        vivas = [v for v in vivas if not v.omitido]
        skus = {v.fila.cod for v in vivas}
        por_sku = {
            var.sku: var
            for var in ProductoVariante.objects.filter(empresa=empresa, sku__in=skus).select_related("producto", "color", "talla")
        }
        casi_var = defaultdict(list)
        for pk, sku, normal in (
            ProductoVariante.objects.filter(empresa=empresa).annotate(_n=Upper(Trim("sku")))
            .filter(_n__in={s.strip().upper() for s in skus}).exclude(sku__in=skus).values_list("id", "sku", "_n")
        ):
            casi_var[normal].append((pk, sku))
        ids_maestros = [p.existente.pk for p in self.productos.values() if p.existente is not None and not p.omitido]
        por_color = {}
        for var in ProductoVariante.objects.filter(producto_id__in=ids_maestros, talla__isnull=True).order_by("id"):
            por_color.setdefault((var.producto_id, var.color_id), var)
        for v in vivas:
            sku = v.fila.cod
            parecidos = casi_var.get(sku.strip().upper())
            if parecidos:
                v.omitido = (
                    "Ya existe la variante " + ", ".join(f"'{s}' (id {pk})" for pk, s in parecidos)
                    + " con el mismo SKU salvo mayúsculas o espacios; no se duplica."
                )
                continue
            existente = por_sku.get(sku)
            maestro_id = v.maestro.existente.pk if v.maestro.existente is not None else None
            if existente is not None:
                if maestro_id is None or existente.producto_id != maestro_id:
                    v.omitido = (
                        f"El SKU ya existe en el producto '{existente.producto.cod_proscai or existente.producto.nombre}' "
                        f"(id {existente.producto_id}), no en su maestro '{v.maestro.cod}'; no se toca."
                    )
                    continue
                if existente.color_id != v.color.pk:
                    v.omitido = (
                        f"El SKU ya existe con el color '{existente.color.nombre}', no con '{v.color.nombre}' "
                        f"(clave {v.clave}); no se toca."
                    )
                    continue
                if existente.talla_id is not None:
                    v.omitido = f"El SKU ya existe con la talla '{existente.talla.nombre}'; no se toca."
                    continue
                v.existente = existente
                if not existente.cod_proscai:
                    v.cambios["cod_proscai"] = ("", sku)
                elif existente.cod_proscai != sku:
                    v.diferencias["cod_proscai"] = (existente.cod_proscai, sku)
                if existente.precio_base != v.precio:
                    v.diferencias["precio_base"] = (existente.precio_base, v.precio)
                if existente.activo != v.activo:
                    v.diferencias["activo"] = (existente.activo, v.activo)
                continue
            if maestro_id is not None:
                otra = por_color.get((maestro_id, v.color.pk))
                if otra is not None:
                    v.omitido = (
                        f"Su maestro ya tiene una variante de color '{v.color.nombre}' sin talla (SKU '{otra.sku}', "
                        "id {}); una variante por producto y color.".format(otra.pk)
                    )
                    continue
        for v in self.variantes:
            if v.omitido:
                self._omitir(v.fila, v.omitido)
        for plan in self.productos.values():
            # Los artículos de un maestro omitido ya salieron arriba con su motivo.
            if plan.omitido and plan.fila is not None:
                self._omitir(plan.fila, plan.omitido[0].upper() + plan.omitido[1:] + ".")

    # ---------------------------------------------------------------- escritura

    def _conteos_protegidos(self):
        conteos = {f"{app}.{modelo}": apps.get_model(app, modelo).objects.count() for app, modelo in TABLAS_PROTEGIDAS}
        conteos["productos activos de la empresa"] = Producto.objects.filter(empresa=self.empresa, activo=True).count()
        conteos["variantes activas de la empresa"] = ProductoVariante.objects.filter(empresa=self.empresa, activo=True).count()
        return conteos

    def _escribir(self):
        for plan in sorted(self.productos.values(), key=lambda p: p.cod):
            if plan.accion == "crear":
                obj = Producto(empresa=self.empresa, cod_proscai=plan.cod, **plan.campos)
                obj.clean_fields(exclude=FK_PRODUCTO)
                obj.save()
                plan.objeto = obj
            elif plan.accion in ("actualizar", "sin cambios"):
                obj = plan.existente
                if plan.cambios:
                    for campo, (_, nuevo) in plan.cambios.items():
                        setattr(obj, campo, nuevo)
                    obj.clean_fields(exclude=FK_PRODUCTO)
                    obj.save(update_fields=[*plan.cambios, "updated_at"])
                plan.objeto = obj
        for v in sorted(self.variantes, key=lambda x: x.fila.cod):
            if v.accion == "crear":
                obj = ProductoVariante(
                    empresa=self.empresa, producto=v.maestro.objeto, color=v.color, talla=None,
                    sku=v.fila.cod, cod_proscai=v.fila.cod, precio_base=v.precio, activo=v.activo,
                )
                obj.clean_fields(exclude=FK_VARIANTE)
                obj.save()
                v.objeto = obj
            elif v.accion in ("actualizar", "sin cambios"):
                obj = v.existente
                if v.cambios:
                    for campo, (_, nuevo) in v.cambios.items():
                        setattr(obj, campo, nuevo)
                    obj.clean_fields(exclude=FK_VARIANTE)
                    obj.save(update_fields=list(v.cambios))
                v.objeto = obj

    def verificar(self):
        """Relee de la base todo lo que la carga dejó (o encontró) y lo compara con el plan.

        Regresa conteos y la lista de fallas; cada falla nombra el código que no cuadra.
        """
        empresa = self.empresa
        productos = [p for p in self.productos.values() if not p.omitido]
        variantes = [v for v in self.variantes if not v.omitido]
        en_bd = defaultdict(list)
        for prod in Producto.objects.filter(empresa=empresa, cod_proscai__in=[p.cod for p in productos]).select_related("tipo"):
            en_bd[prod.cod_proscai].append(prod)
        vars_bd = {
            var.sku: var
            for var in ProductoVariante.objects.filter(empresa=empresa, sku__in=[v.fila.cod for v in variantes])
            .select_related("producto", "color")
        }
        fallas, malos_p, malas_v, ids = [], set(), set(), {}

        def falla_p(cod, texto):
            fallas.append(f"Producto '{cod}': {texto}")
            malos_p.add(cod)

        def falla_v(sku, texto):
            fallas.append(f"Variante '{sku}': {texto}")
            malas_v.add(sku)

        for plan in productos:
            encontrados = en_bd.get(plan.cod, [])
            if plan.existente is not None and plan.cod in self.duplicados:
                # Código repetido en la empresa: cuenta el que se eligió (el único activo de MP).
                encontrados = [p for p in encontrados if p.pk == plan.existente.pk]
            if len(encontrados) != 1:
                falla_p(plan.cod, f"hay {len(encontrados)} en la base (se esperaba 1).")
                continue
            prod = encontrados[0]
            ids[plan.cod] = prod.pk
            if prod.tipo_id is None or prod.tipo.codigo != TIPO_MP:
                falla_p(plan.cod, f"no quedó como {TIPO_MP}.")
            if not prod.es_compras:
                falla_p(plan.cod, "no quedó marcado es_compras.")
            if plan.existente is None:
                for campo in ("nombre", "descripcion", "precio_base", "activo"):
                    if getattr(prod, campo) != plan.campos[campo]:
                        falla_p(plan.cod, f"{campo} {getattr(prod, campo)!r} en vez de {plan.campos[campo]!r}.")
                for campo in CAMPOS_FK_A_LLENAR:
                    esperado = plan.campos.get(campo)
                    if getattr(prod, campo + "_id") != (esperado.pk if esperado is not None else None):
                        falla_p(plan.cod, f"{campo} no quedó como en el plan.")
            else:
                if plan.existente.pk != prod.pk:
                    falla_p(plan.cod, f"cambió de id ({plan.existente.pk} a {prod.pk}).")
                for campo, (_, nuevo) in plan.cambios.items():
                    actual = getattr(prod, campo + "_id") if campo in CAMPOS_FK_A_LLENAR else getattr(prod, campo)
                    if actual != (nuevo.pk if campo in CAMPOS_FK_A_LLENAR else nuevo):
                        falla_p(plan.cod, f"{campo} no quedó actualizado.")
        for v in variantes:
            sku = v.fila.cod
            var = vars_bd.get(sku)
            if var is None:
                falla_v(sku, "no está en la base.")
                continue
            if var.producto_id != ids.get(v.maestro.cod) or var.producto.cod_proscai != v.maestro.cod:
                falla_v(sku, f"no quedó ligada a su maestro '{v.maestro.cod}'.")
            if var.producto.empresa_id != empresa.pk or var.empresa_id != empresa.pk:
                falla_v(sku, "su empresa o la de su producto no es la de la carga.")
            if var.color_id != v.color.pk or var.color.cod_proscai != v.clave:
                falla_v(sku, f"no quedó con el color de clave '{v.clave}'.")
            if var.talla_id is not None:
                falla_v(sku, "quedó con talla.")
            if sku in self.con_separador:
                if not (sku.startswith(v.maestro.cod) and sku.endswith(v.clave) and sku == v.fila.cod):
                    falla_v(sku, f"el SKU no es el código del Excel ('{v.fila.cod}').")
            elif sku != v.maestro.cod + v.clave:
                falla_v(sku, f"el SKU no es su maestro '{v.maestro.cod}' + '{v.clave}'.")
            if v.existente is None:
                if var.cod_proscai != sku:
                    falla_v(sku, f"cod_proscai {var.cod_proscai!r} en vez del SKU.")
                if var.precio_base != v.precio or var.activo != v.activo:
                    falla_v(sku, "precio o activo distinto al del plan.")
            elif "cod_proscai" in v.cambios and var.cod_proscai != sku:
                falla_v(sku, "cod_proscai no quedó actualizado.")
        return {
            "productos_esperados": len(productos),
            "productos_verificados": len(productos) - len(malos_p),
            "variantes_esperadas": len(variantes),
            "variantes_verificadas": len(variantes) - len(malas_v),
            "variantes_ligadas_a_su_maestro": sum(
                1 for v in variantes
                if v.fila.cod in vars_bd and vars_bd[v.fila.cod].producto_id == ids.get(v.maestro.cod)
            ),
            "fallas": fallas,
        }

    def ejecutar(self, aplicar=False):
        """Planea y escribe en una transacción; sin ``aplicar`` (simulación) la revierte.

        La transacción de afuera corre en REPEATABLE READ: los conteos de las tablas
        protegidas se leen de una sola foto, así que lo que capture la operación mientras
        tanto (una OC, un movimiento) no se confunde con un cambio de la carga.
        """
        self.planear()
        if self.errores:
            return self
        try:
            with transaction.atomic():
                if not self._en_transaccion_previa:
                    with connection.cursor() as cursor:
                        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                antes = self._conteos_protegidos()
                self._escribir()
                if self.al_escribir is not None:
                    self.al_escribir()
                self.verificacion = self.verificar()
                despues = self._conteos_protegidos()
                esperado = dict(antes)
                esperado["productos activos de la empresa"] += sum(
                    1 for p in self.productos.values() if p.accion == "crear" and p.campos["activo"]
                )
                esperado["variantes activas de la empresa"] += sum(
                    1 for v in self.variantes if v.accion == "crear" and v.activo
                )
                self.conteos = {"antes": antes, "despues": despues, "esperado": esperado}
                if despues != esperado:
                    distintos = [k for k in despues if despues[k] != esperado[k]]
                    self.errores.append(f"Conteos que no cuadran después de escribir: {distintos}.")
                if self.verificacion["fallas"]:
                    self.errores.append(f"La verificación encontró {len(self.verificacion['fallas'])} fallas.")
                if self.errores or not aplicar:
                    raise _Revertir()
        except _Revertir:
            self.aplicado = False
        except ValidationError as exc:
            detalle = exc.message_dict if hasattr(exc, "error_dict") else exc.messages
            self.errores.append(f"Validación del modelo al escribir (se revirtió todo): {detalle}")
            self.aplicado = False
        except DatabaseError as exc:
            self.errores.append(f"Error de la base al escribir (se revirtió todo): {exc}")
            self.aplicado = False
        else:
            self.aplicado = True
            self.verificacion_posterior = self.verificar()
            if self.verificacion_posterior["fallas"]:
                self.errores.append(
                    f"La verificación posterior encontró {len(self.verificacion_posterior['fallas'])} fallas."
                )
        return self

    @property
    def _en_transaccion_previa(self):
        # En pruebas (``TestCase``) ya hay una transacción abierta: ahí no se puede
        # cambiar el aislamiento, y tampoco hace falta.
        return connection.in_atomic_block

    # ---------------------------------------------------------------- reporte

    def resumen(self):
        productos = list(self.productos.values())
        return {
            "renglones_leidos": len(self.filas),
            "productos_crear": sum(1 for p in productos if p.accion == "crear"),
            "productos_crear_sin_renglon": sum(1 for p in productos if p.accion == "crear" and p.fila is None),
            "productos_actualizar": sum(1 for p in productos if p.accion == "actualizar"),
            "productos_sin_cambios": sum(1 for p in productos if p.accion == "sin cambios"),
            "variantes_crear": sum(1 for v in self.variantes if v.accion == "crear"),
            "variantes_precio_heredado": sum(1 for v in self.variantes if v.accion == "crear" and v.precio_heredado),
            "productos_propios_crear": sum(1 for p in productos if p.accion == "crear" and p.cod in self.propios),
            "productos_propios_ya_existian": sum(
                1 for p in productos if p.accion in ("actualizar", "sin cambios") and p.cod in self.propios
            ),
            "variantes_precio_cero": sum(1 for v in self.variantes if v.accion == "crear" and v.fila.cod in self.precio_cero),
            "variantes_sku_literal_con_espacio": sum(
                1 for v in self.variantes if v.accion != "omitir" and v.fila.cod in self.con_separador
            ),
            "variantes_actualizar": sum(1 for v in self.variantes if v.accion == "actualizar"),
            "variantes_sin_cambios": sum(1 for v in self.variantes if v.accion == "sin cambios"),
            "renglones_omitidos": len(self.omitidos),
            "observaciones": len(self.observaciones),
            "colores_nuevos": 0,
            "claves_de_color_faltantes": len(self.claves_faltantes),
            "errores": len(self.errores),
        }

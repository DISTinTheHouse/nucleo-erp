"""Lectura de la Constancia de Situación Fiscal (PDF digital del SAT) para prellenar un Cliente."""
import re
import unicodedata
from datetime import datetime

from django.core.exceptions import FieldDoesNotExist
from pypdf import PdfReader

from nucleo.models import SatRegimenFiscal
from nucleo.utils import validate_rfc
from terceros.models import Cliente

MAX_BYTES = 5 * 1024 * 1024
MAX_PAGINAS = 10

# Etiqueta de la constancia -> clave interna. Se parte el texto por etiqueta, así
# funciona igual si pypdf entrega "Etiqueta: valor" o la etiqueta y el valor en líneas distintas.
# Toda etiqueta lleva sus dos puntos (EC-1114): sin ellos "RFC" o "Y Calle" coinciden
# dentro de cualquier texto de la constancia.
_ETIQUETAS = {
    "rfc": r"RFC\s*:",
    "curp": r"CURP\s*:",
    "razon": r"Denominaci[oó]n\s*/\s*Raz[oó]n Social\s*:",
    "nombre": r"Nombre \(s\)\s*:",
    "apellido1": r"Primer Apellido\s*:",
    "apellido2": r"Segundo Apellido\s*:",
    "cp": r"C[oó]digo Postal\s*:",
    "vialidad_tipo": r"Tipo de Vialidad\s*:",
    "vialidad": r"Nombre de Vialidad\s*:",
    "num_ext": r"N[uú]mero Exterior\s*:",
    "num_int": r"N[uú]mero Interior\s*:",
    "colonia": r"Nombre de la Colonia\s*:",
    "localidad": r"Nombre de la Localidad\s*:",
    "municipio": r"Nombre del Municipio o Demarcaci[oó]n Territorial\s*:",
    "estado": r"Nombre de la Entidad Federativa\s*:",
    "entre_calle": r"Entre Calle\s*:",
    "y_calle": r"Y Calle\s*:",
    "correo": r"Correo Electr[oó]nico\s*:",
    "telefono": r"Tel[eé]fono\s*:",
    # Etiquetas que no se leen pero cortan el valor anterior. Sin "Régimen Capital" la razón
    # social se llevaba "SOCIEDAD ANONIMA..."; sin "Tel. Fijo Lada" el correo se llevaba el
    # resto del documento. "Número:" (el del teléfono) no choca con "Número Exterior:".
    "fin": r"Fecha inicio de operaciones|Estatus en el padr[oó]n|Fecha de [uú]ltimo cambio de estado|Nombre Comercial|Reg[ií]menes:|Obligaciones:|Actividades Econ[oó]micas:|Datos del domicilio registrado|Datos de Identificaci[oó]n"
    r"|R[eé]gimen Capital\s*:|Tel\.\s*(?:Fijo|M[oó]vil)\s*Lada\s*:|N[uú]mero\s*:|Estado del domicilio\s*:"
    r"|Estado del contribuyente en el domicilio\s*:|Sus datos personales|Cadena Original Sello\s*:|Sello Digital\s*:",
}
# Encabezado de cada página: un salto de página a mitad de un campo lo metía en el valor.
_PIE_PAGINA = re.compile(r"P[aá]gina\s*\[\d+\]\s*de\s*\[\d+\]", re.I)
_CORREO = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
# Lo que la constancia pone cuando el domicilio no tiene localidad del catálogo.
_LOCALIDAD_SIN_CATALOGO = re.compile(r"OTRA NO ESPECIFICADA", re.I)
# Tabla de regímenes: de "Regímenes:" a lo primero que siga (EC-1114).
_FIN_TABLA_REGIMENES = re.compile(
    r"Obligaciones:|Actividades Econ[oó]micas:|Sus datos personales|Cadena Original Sello", re.I
)
# Encabezado de la tabla, entero o partido en varias líneas ("Régimen Fecha Inicio" / "Fecha Fin").
_FRAGMENTO_ENCABEZADO = re.compile(r"(?:REGIMEN|FECHA|INICIO|FIN)(?: (?:REGIMEN|FECHA|INICIO|FIN))*")
_PREFIJO_REGIMEN = re.compile(r"^REGIMEN(?: DE(?: LAS| LOS)?)? ")
_FILA_REGIMEN = re.compile(r"^(?:(?P<descripcion>.*?) )?(?P<inicio>\d{2}/\d{2}/\d{4})(?: (?P<fin>\d{2}/\d{2}/\d{4}))?$")


class CsfInvalida(ValueError):
    pass


def _sin_acentos(texto):
    return "".join(c for c in unicodedata.normalize("NFD", texto) if unicodedata.category(c) != "Mn").lower()


def extraer_texto(archivo):
    try:
        lector = PdfReader(archivo)
        return "\n".join((p.extract_text() or "") for p in lector.pages[:MAX_PAGINAS])
    except Exception:
        raise CsfInvalida("El archivo no es un PDF legible.")


def _sin_pie_de_pagina(texto):
    return _PIE_PAGINA.sub(" ", texto)


def _valores(texto):
    texto = re.sub(r"[ \t]+", " ", _sin_pie_de_pagina(texto))
    patron = re.compile(
        r"(?P<fin>%s)|%s"
        % (_ETIQUETAS["fin"], "|".join(f"(?P<{k}>{v})" for k, v in _ETIQUETAS.items() if k != "fin")),
        re.I,
    )
    hallazgos = [(m.lastgroup, m.start(), m.end()) for m in patron.finditer(texto)]
    valores = {}
    for i, (clave, _, fin) in enumerate(hallazgos):
        if clave == "fin" or clave in valores:
            continue
        siguiente = hallazgos[i + 1][1] if i + 1 < len(hallazgos) else len(texto)
        valor = re.sub(r"\s+", " ", texto[fin:siguiente]).strip(" :\n")
        if valor:
            valores[clave] = valor
    return valores


def _normalizada(descripcion):
    return re.sub(r"\s+", " ", _sin_acentos(descripcion)).strip().upper()


def _lineas_tabla_regimenes(texto):
    """Líneas de la tabla de regímenes: ``("fila", descripción, inicio, fin|None)`` o ``("texto", línea)``.

    Se quitan el encabezado (aunque venga partido) y las filas con una fecha que no
    existe: no se adivina a qué régimen pertenecen.
    """
    seccion = re.split(r"Reg[ií]menes:", _sin_pie_de_pagina(texto), maxsplit=1, flags=re.I)
    if len(seccion) < 2:
        return []
    cuerpo = _FIN_TABLA_REGIMENES.split(seccion[1], maxsplit=1)[0]
    lineas = []
    for linea in cuerpo.splitlines():
        linea = re.sub(r"\s+", " ", linea).strip()
        if not linea or _FRAGMENTO_ENCABEZADO.fullmatch(_normalizada(linea)):
            continue
        fila = _FILA_REGIMEN.match(linea)
        if not fila:
            lineas.append(("texto", linea))
            continue
        fechas = _fechas(fila)
        if fechas is not None:
            lineas.append(("fila", fila["descripcion"] or "", *fechas))
    return lineas


def _fechas(fila):
    try:
        inicio = datetime.strptime(fila["inicio"], "%d/%m/%Y").date()
        fin = datetime.strptime(fila["fin"], "%d/%m/%Y").date() if fila["fin"] else None
    except ValueError:
        return None
    return inicio, fin


def _unir(*partes):
    return " ".join(p for p in partes if p)


def _filas_regimenes(lineas, catalogo):
    """Une las líneas sin fecha a las filas: ``[[descripción, inicio, fin|None], ...]``.

    Una línea sin fecha puede ser el final de la fila anterior (pypdf dejó la fecha en
    la primera línea) o el principio de la siguiente (la dejó en la última). Para cada
    grupo de líneas sin fecha entre dos filas se prueba cada corte y gana el que deja
    más descripciones reconocidas en el catálogo; en empate, la continuación de la
    anterior. Antes de la primera fila todo es principio de ésta; después de la última,
    final de ésta.
    """
    filas, grupo = [], []
    for linea in lineas:
        if linea[0] == "texto":
            grupo.append(linea[1])
            continue
        siguiente = [linea[1], linea[2], linea[3]]
        if filas:
            _repartir(grupo, filas[-1], siguiente, catalogo)
        else:
            siguiente[0] = _unir(*grupo, siguiente[0])
        filas.append(siguiente)
        grupo = []
    if grupo and filas:
        filas[-1][0] = _unir(filas[-1][0], *grupo)
    return filas


def _repartir(grupo, previa, siguiente, catalogo):
    if not grupo:
        return
    mejor = None
    # De más continuación a menos: en empate se queda la primera (continuación de la anterior).
    for corte in range(len(grupo), -1, -1):
        anterior = _unir(previa[0], *grupo[:corte])
        posterior = _unir(*grupo[corte:], siguiente[0])
        puntos = catalogo.buscar(anterior)[1] + catalogo.buscar(posterior)[1]
        if mejor is None or puntos > mejor[0]:
            mejor = (puntos, anterior, posterior)
    previa[0], siguiente[0] = mejor[1], mejor[2]


class _Catalogo:
    """Catálogo SAT local (una consulta) para reconocer la descripción de un régimen.

    Las dos partes se comparan sin acentos, en mayúsculas y sin el prefijo
    "RÉGIMEN (DE (LAS|LOS))": el catálogo dice "PERSONAS MORALES CON FINES NO
    LUCRATIVOS" y la constancia "Régimen de las Personas Morales con Fines no Lucrativos".
    """

    EXACTA, CONTENIDA, NINGUNA = 2, 1, 0

    def __init__(self):
        self._regimenes = {}
        for regimen in SatRegimenFiscal.objects.filter(activo=True).order_by("codigo"):
            self._regimenes.setdefault(_clave_regimen(regimen.descripcion), regimen)

    def buscar(self, descripcion):
        """``(régimen|None, calidad)``: exacta, o contenida (en cualquier sentido) en uno solo."""
        clave = _clave_regimen(descripcion)
        if not clave:
            return None, self.NINGUNA
        if clave in self._regimenes:
            return self._regimenes[clave], self.EXACTA
        contenidos = {r.pk: r for c, r in self._regimenes.items() if clave in c or c in clave}
        if len(contenidos) == 1:
            return next(iter(contenidos.values())), self.CONTENIDA
        return None, self.NINGUNA


def _clave_regimen(descripcion):
    return _PREFIJO_REGIMEN.sub("", _normalizada(descripcion))


def _regimenes(texto, rfc=""):
    """Regímenes vigentes (sin Fecha Fin) en el orden de la constancia.

    Cada uno ``{id, codigo, descripcion, fecha_inicio}``; el que no se reconoce va con
    ``id``/``codigo`` en ``None`` y la descripción de la constancia. Se reconoce solo con
    coincidencia exacta (#1898: una por contención, de una descripción truncada o mal
    unida, puede ser otro régimen) y si aplica al tipo de persona del RFC (#1897,
    ``SatRegimenFiscal.aplica_a_rfc``). La contención sigue sirviendo para repartir las
    descripciones partidas en varias líneas (``_repartir``).
    """
    lineas = _lineas_tabla_regimenes(texto)
    if not any(linea[0] == "fila" for linea in lineas):
        return []
    catalogo = _Catalogo()
    vigentes = [(descripcion, inicio) for descripcion, inicio, fin in _filas_regimenes(lineas, catalogo) if fin is None]
    resultado = []
    for descripcion, inicio in vigentes:
        regimen, calidad = catalogo.buscar(descripcion)
        if calidad != catalogo.EXACTA or not regimen.aplica_a_rfc(rfc):
            regimen = None
        resultado.append({
            "id": regimen.pk if regimen else None,
            "codigo": regimen.codigo if regimen else None,
            "descripcion": regimen.descripcion if regimen else descripcion,
            "fecha_inicio": inicio.isoformat(),
        })
    return resultado


def interpretar(texto):
    v = _valores(texto)
    rfc = re.sub(r"[^A-Z0-9&Ñ]", "", v.get("rfc", "").upper())[:13]
    if not rfc:
        raise CsfInvalida("No se encontró el RFC: ¿es una Constancia de Situación Fiscal digital del SAT?")
    valido, mensaje = validate_rfc(rfc)
    if not valido:
        raise CsfInvalida(mensaje)

    if v.get("razon"):
        razon = v["razon"]
    else:
        razon = " ".join(v[k] for k in ("nombre", "apellido1", "apellido2") if v.get(k))
    calle = " ".join(x for x in (v.get("vialidad_tipo"), v.get("vialidad")) if x)
    localidad = v.get("localidad")
    if localidad and _LOCALIDAD_SIN_CATALOGO.match(localidad):
        localidad = None
    correo = _CORREO.search(v.get("correo", ""))
    regimenes = _regimenes(texto, rfc)
    # Solo con un único régimen vigente y reconocido (exacto y del tipo de persona del RFC)
    # se prellena el régimen; con varios elige el usuario. Vacío es "" (no null): el alta
    # rechaza un código null.
    regimen = regimenes[0] if len(regimenes) == 1 and regimenes[0]["id"] else None
    return _recortado({
        "rfc": rfc,
        "curp": v.get("curp") or None,
        "razon_social": razon,
        "nombre": razon,
        "sat_regimen_fiscal": regimen["id"] if regimen else None,
        "sat_regimen_fiscal_codigo": regimen["codigo"] if regimen else "",
        "regimenes_fiscales": regimenes,
        "direccion_fiscal": calle,
        "numero_exterior": v.get("num_ext") or None,
        "numero_interior": v.get("num_int") or None,
        "colonia": v.get("colonia", ""),
        "codigo_postal": v.get("cp", ""),
        "delegacion": v.get("municipio") or None,
        "ciudad": localidad or v.get("municipio") or "",
        "estado": v.get("estado", ""),
        "correo": correo.group(0) if correo else "",
        "pais": "MEX",
    })


def _recortado(datos):
    """Cada texto al ``max_length`` de su campo en ``Cliente``, para que el alta no lo rechace.

    El ``correo`` no se recorta: si no cabe, va vacío.
    """
    for campo, valor in datos.items():
        if isinstance(valor, str):
            try:
                limite = Cliente._meta.get_field(campo).max_length
            except FieldDoesNotExist:
                continue
            if limite and len(valor) > limite:
                # Un correo recortado ya no es un correo: mejor vacío que inválido.
                datos[campo] = "" if campo == "correo" else valor[:limite]
    return datos


def leer_csf(archivo):
    return interpretar(extraer_texto(archivo))

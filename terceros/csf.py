"""Lectura de la Constancia de Situación Fiscal (PDF digital del SAT) para prellenar un Cliente."""
import re
import unicodedata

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


def _regimen(texto):
    """Primer régimen del contribuyente que coincida con el catálogo SAT (por descripción)."""
    seccion = re.split(r"Reg[ií]menes:", texto, maxsplit=1, flags=re.I)
    if len(seccion) < 2:
        return None
    cuerpo = _sin_acentos(re.split(r"Obligaciones:", seccion[1], maxsplit=1, flags=re.I)[0])
    # Más largas primero: "General de Ley Personas Morales" antes que una descripción corta contenida en otra.
    catalogo = sorted(SatRegimenFiscal.objects.filter(activo=True), key=lambda r: -len(r.descripcion))
    encontrados = [(cuerpo.find(_sin_acentos(r.descripcion)), r) for r in catalogo]
    encontrados = [(pos, r) for pos, r in encontrados if pos >= 0]
    return min(encontrados, key=lambda x: x[0])[1] if encontrados else None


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
    regimen = _regimen(texto)
    return _recortado({
        "rfc": rfc,
        "curp": v.get("curp") or None,
        "razon_social": razon,
        "nombre": razon,
        "sat_regimen_fiscal": regimen.pk if regimen else None,
        "sat_regimen_fiscal_codigo": regimen.codigo if regimen else None,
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
    """Cada texto al ``max_length`` de su campo en ``Cliente``, para que el alta no lo rechace."""
    for campo, valor in datos.items():
        if isinstance(valor, str):
            try:
                limite = Cliente._meta.get_field(campo).max_length
            except FieldDoesNotExist:
                continue
            if limite:
                datos[campo] = valor[:limite]
    return datos


def leer_csf(archivo):
    return interpretar(extraer_texto(archivo))

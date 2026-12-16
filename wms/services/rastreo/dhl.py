"""Cliente de DHL Shipment Tracking - Unified (EC-1120).

``GET {DHL_BASE_URL}?trackingNumber=...&language=...`` (``DHL_BASE_URL`` es la URL completa,
``https://api-eu.dhl.com/track/shipments``) con el header
``DHL-API-Key`` (spec v1.5.8 de developer.dhl.com). ``trackingNumber`` es un solo
valor: una llamada por guía. Un 404 (problem+json) es "no encontrada"; 429 es el
límite del plan. Nunca se registra la key ni los headers de la petición.
"""

import json
import logging
import re
import time as reloj
from dataclasses import replace
from datetime import datetime, time

import requests
from urllib3.exceptions import HTTPError as Urllib3Error
from urllib3.exceptions import ReadTimeoutError
from urllib3.util import Timeout
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from wms.models import Despacho, RastreoGuia

from .base import ClienteRastreo, EventoRastreo, ResultadoRastreo
from .exceptions import GuiaNoEncontrada, RastreoError, RastreoNoConfigurado

logger = logging.getLogger(__name__)

Estatus = RastreoGuia.Estatus

# ``statusCode`` (enum StatusCode de la spec). DHL avisa que el enum puede crecer: un
# valor nuevo se trata como no definido (DESCONOCIDO).
ESTATUS_DHL = {
    "pre-transit": Estatus.PREPARACION,
    "transit": Estatus.EN_TRANSITO,
    "delivered": Estatus.ENTREGADO,
    "failure": Estatus.INCIDENCIA,
    "unknown": Estatus.DESCONOCIDO,
}

# Ubicación que DHL a veces manda como código (UN/LOCODE "SGSIN", IATA "MEX") en vez de
# un nombre legible.
_UBICACION_CODIGO = re.compile(r"[A-Z]{2}[A-Z0-9]{3}|[A-Z]{3}")

# Servicios cuyo ``id`` exacto se acepta aunque la respuesta no traiga país de origen
# (DHL Express no lo manda; en vivo, las guías de Lazzar). Cada servicio de DHL numera
# por separado, así que un id sin origen de otro servicio puede ser de otro cliente.
SERVICIOS_ID_SIN_ORIGEN = {"express"}

# Nombre del país como DHL lo pone al final de la localidad ("CUAUHTEMOC - DF - MEXICO").
NOMBRES_PAIS = {"MX": ("MEXICO", "MÉXICO")}

# Lectura del cuerpo por partes: cada ``read1`` es a lo más un ``recv`` del socket.
_BLOQUE = 64 * 1024
_SIN_JSON = object()

# La spec documenta zonas como ``+2:00``; ``parse_datetime`` pide dos dígitos.
_ZONA_UN_DIGITO = re.compile(r"([+-])(\d):(\d{2})$")


def estatus_de(codigo):
    return ESTATUS_DHL.get((codigo or "").strip().lower(), Estatus.DESCONOCIDO)


def parse_fecha(texto):
    """Fecha ISO 8601 de DHL a ``datetime`` con zona. Sin zona, DHL dice que es la hora
    local del evento: se toma como hora de México (los envíos son nacionales)."""
    texto = _ZONA_UN_DIGITO.sub(r"\g<1>0\2:\3", (texto or "").strip())
    if not texto:
        return None
    try:
        fecha = parse_datetime(texto)
        if fecha is None:
            dia = parse_date(texto)
            fecha = datetime.combine(dia, time.min) if dia else None
    except ValueError:
        return None
    if fecha is not None and timezone.is_naive(fecha):
        fecha = timezone.make_aware(fecha)
    return fecha


def _ubicacion(lugar):
    direccion = (lugar or {}).get("address") or {}
    localidad = (direccion.get("addressLocality") or "").strip()
    pais = (direccion.get("countryCode") or "").strip()
    terminaciones = (pais.upper(), *NOMBRES_PAIS.get(pais.upper(), ()))
    if localidad and pais and not localidad.upper().endswith(terminaciones):
        return f"{localidad}, {pais}"
    return localidad or pais


def _evento(dato):
    codigo = (dato.get("statusCode") or "").strip()
    # ``description`` es el texto legible; en algunos servicios ``status`` trae un código
    # (eCommerce "600", Parcel DE "ZU"), por eso va después.
    descripcion = next(
        (str(dato[c]).strip() for c in ("description", "status", "remark") if str(dato.get(c) or "").strip()),
        "",
    )
    return EventoRastreo(
        fecha=str(dato.get("timestamp") or ""),
        estatus=estatus_de(codigo),
        codigo=codigo,
        descripcion=descripcion,
        ubicacion=_ubicacion(dato.get("location")),
    )


def _es_codigo(ubicacion):
    return not ubicacion or bool(_UBICACION_CODIGO.fullmatch(ubicacion))


def _evento_mas_reciente(eventos):
    """El de ``timestamp`` más reciente; DHL los manda del más nuevo al más viejo, así que
    en empate (o sin fecha) gana el primero."""
    con_fecha = [(parse_fecha(e.fecha), -i, e) for i, e in enumerate(eventos)]
    con_fecha = [t for t in con_fecha if t[0] is not None]
    if con_fecha:
        return max(con_fecha, key=lambda t: (t[0], t[1]))[2]
    return eventos[0] if eventos else None


def normalizar_envio(envio, idioma=""):
    eventos = [_evento(e) for e in (envio.get("events") or []) if isinstance(e, dict)]
    actual = envio.get("status") if isinstance(envio.get("status"), dict) else None
    ultimo = _evento(actual) if actual else (eventos[0] if eventos else None)
    if ultimo is not None and actual and _es_codigo(ultimo.ubicacion):
        # El estatus a veces trae la ubicación como código ("SGSIN") y el evento más
        # reciente la misma con nombre legible ("Singapore, SG").
        reciente = _evento_mas_reciente(eventos)
        if reciente is not None and not _es_codigo(reciente.ubicacion):
            ultimo = replace(ultimo, ubicacion=reciente.ubicacion)
    if ultimo is None:
        return ResultadoRastreo(
            estatus=Estatus.DESCONOCIDO, codigo="", descripcion="", ubicacion="", fecha=None, idioma=idioma,
        )
    return ResultadoRastreo(
        estatus=ultimo.estatus,
        codigo=ultimo.codigo,
        descripcion=ultimo.descripcion,
        ubicacion=ultimo.ubicacion,
        fecha=parse_fecha(ultimo.fecha),
        eventos=eventos,
        idioma=idioma,
    )


class ClienteDHL(ClienteRastreo):
    paqueteria = Despacho.Paqueteria.DHL
    atribucion = "Delivered by Deutsche Post DHL Group"

    def __init__(self):
        self.api_key = (settings.DHL_API_KEY or "").strip()
        # URL completa del endpoint (``.../track/shipments``): se usa tal cual, sin la "/" final.
        self.url = settings.DHL_BASE_URL.strip().rstrip("/")
        self.timeout = int(settings.DHL_TIMEOUT)
        self.idioma = settings.DHL_IDIOMA
        self.pais_origen = (settings.DHL_PAIS_ORIGEN or "").strip().upper()
        self.limite_diario = int(settings.DHL_LIMITE_DIARIO)
        self.intervalo_segundos = int(settings.DHL_INTERVALO_SEGUNDOS)

    def configurado(self):
        return bool(self.api_key)

    def consultar(self, guia):
        if not self.configurado():
            raise RastreoNoConfigurado()
        # Tope total de ``DHL_TIMEOUT``: ``Timeout(total=...)`` cubre conectar + esperar los
        # headers, y el cuerpo se lee por partes con el socket ajustado a lo que queda.
        limite = reloj.monotonic() + self.timeout
        try:
            res = requests.get(
                self.url,
                params={"trackingNumber": guia, "language": self.idioma, "originCountryCode": self.pais_origen},
                headers={"Accept": "application/json", "Accept-Encoding": "identity",
                         "DHL-API-Key": self.api_key},
                timeout=Timeout(total=self.timeout),
                stream=True,
            )
        except requests.Timeout:
            raise _timeout()
        except requests.ConnectionError:
            raise RastreoError("No se pudo conectar con DHL.", code="RASTREO_CONEXION")
        except requests.RequestException as exc:
            # Solo el tipo: el texto de la excepción puede traer la petición completa.
            raise RastreoError(
                "Error al comunicarse con DHL.", code="RASTREO_ERROR", details=type(exc).__name__,
            )
        try:
            cuerpo = _leer_cuerpo(res, limite)
        finally:
            res.close()
        return self._respuesta(res, guia, _json(cuerpo))

    def _respuesta(self, res, guia, data):
        correlacion = res.headers.get("correlation-id", "")
        if res.status_code == 404:
            raise GuiaNoEncontrada()
        if not res.ok:
            logger.warning("Rastreo DHL: HTTP %s (correlation-id %s)", res.status_code, correlacion or "-")
            if res.status_code == 429:
                raise RastreoError(
                    "Se alcanzó el límite de consultas de DHL; intenta más tarde.",
                    code="RASTREO_LIMITE", status_code=429,
                )
            if res.status_code in (401, 403):
                raise RastreoError(
                    "DHL rechazó la credencial de rastreo. Avisa al área de sistemas.",
                    code="RASTREO_CREDENCIAL", status_code=res.status_code,
                )
            raise RastreoError(
                "DHL respondió con un error.", code="RASTREO_API_ERROR", status_code=res.status_code,
                details=_problema(data),
            )
        if data is _SIN_JSON:
            raise RastreoError("DHL respondió algo que no es JSON.", code="RASTREO_API_ERROR",
                               status_code=res.status_code)
        # "No encontrada" solo con 404 o con ``shipments`` bien formado y vacío; un cuerpo
        # que no es así es una falla de DHL (o de un proxy), no de la guía capturada.
        envios = data.get("shipments") if isinstance(data, dict) else None
        if not isinstance(envios, list) or not all(isinstance(e, dict) for e in envios):
            logger.warning("Rastreo DHL: 200 sin 'shipments' válido (correlation-id %s)", correlacion or "-")
            raise RastreoError("DHL respondió algo inesperado.", code="RASTREO_API_ERROR",
                               status_code=res.status_code)
        if not envios:
            raise GuiaNoEncontrada(status_code=res.status_code)
        envio = _envio_de_la_guia(envios, guia, self.pais_origen)
        if envio is None:
            # DHL también busca la guía en referencias de envíos de otros clientes (en
            # vivo devolvió envíos de Tailandia, Suecia y Turquía): nunca se muestran.
            logger.info("Rastreo DHL: %s envío(s) sin coincidencia con la guía (correlation-id %s)",
                        len(envios), correlacion or "-")
            raise GuiaNoEncontrada(status_code=res.status_code)
        # ``Content-Language`` tal cual: DHL lo manda aunque el texto venga en otro idioma
        # (en vivo, "en" con descripciones en español); no se expone en la API.
        return normalizar_envio(envio, idioma=res.headers.get("Content-Language", "") or "")


def _envio_de_la_guia(envios, guia, pais_origen):
    """El envío que es de verdad esta guía, o ``None``. DHL busca el número también como
    id, pieza o referencia de envíos de otros clientes en todo el mundo, así que (guía sin
    espacios y sin distinguir mayúsculas) siempre se exige el país de origen
    (``origin.address.countryCode`` igual a ``pais_origen``), en este orden de preferencia:

    1. ``id`` igual a la guía, del país; o sin país de origen en la respuesta si el
       servicio está en ``SERVICIOS_ID_SIN_ORIGEN`` (la única excepción: Express no lo manda);
    2. la guía en ``details.pieceIds``, del país;
    3. la guía en ``details.references[].number``, del país.

    Sin ``pais_origen`` solo queda la excepción del punto 1. Nunca se cae al primer envío."""
    guia = _normal(guia)
    pais = _normal(pais_origen)
    if not guia:
        return None

    def detalles(envio):
        return envio.get("details") if isinstance(envio.get("details"), dict) else {}

    def lista(valor):
        return valor if isinstance(valor, list) else []

    def pais_del_envio(envio):
        origen = envio.get("origin") if isinstance(envio.get("origin"), dict) else {}
        direccion = origen.get("address") if isinstance(origen.get("address"), dict) else {}
        return _normal(direccion.get("countryCode"))

    def del_pais(envio):
        return bool(pais) and pais_del_envio(envio) == pais

    def sin_origen_permitido(envio):
        return not pais_del_envio(envio) and str(envio.get("service") or "").strip().lower() in SERVICIOS_ID_SIN_ORIGEN

    def por_id(envio):
        return _normal(envio.get("id")) == guia and (del_pais(envio) or sin_origen_permitido(envio))

    def por_pieza(envio):
        return del_pais(envio) and any(_normal(p) == guia for p in lista(detalles(envio).get("pieceIds")))

    def por_referencia(envio):
        return del_pais(envio) and any(isinstance(r, dict) and _normal(r.get("number")) == guia
                                       for r in lista(detalles(envio).get("references")))

    for regla in (por_id, por_pieza, por_referencia):
        envio = next((e for e in envios if regla(e)), None)
        if envio is not None:
            return envio
    return None


def _normal(valor):
    return str(valor or "").strip().upper()


def _timeout():
    return RastreoError("DHL no respondió a tiempo.", code="RASTREO_TIMEOUT")


def _leer_cuerpo(res, limite):
    """Lee el cuerpo sin pasar de ``limite`` (``time.monotonic``). Antes de cada lectura el
    socket queda con el tiempo restante, así un ``recv`` lento no rebasa el tope; al
    vencer se corta (el llamador cierra la respuesta y la conexión)."""
    partes = []
    try:
        while True:
            restante = limite - reloj.monotonic()
            if restante <= 0:
                raise _timeout()
            _ajustar_socket(res, restante)
            parte = res.raw.read1(_BLOQUE, decode_content=True)
            if not parte:
                return b"".join(partes)
            partes.append(parte)
    except ReadTimeoutError:
        raise _timeout()
    except (Urllib3Error, OSError):
        if reloj.monotonic() >= limite:
            raise _timeout()
        raise RastreoError("No se pudo conectar con DHL.", code="RASTREO_CONEXION")


def _ajustar_socket(res, segundos):
    sock = getattr(getattr(res.raw, "connection", None), "sock", None)
    if sock is not None:
        sock.settimeout(segundos)


def _json(cuerpo):
    try:
        return json.loads(cuerpo)
    except ValueError:
        return _SIN_JSON


def _problema(data):
    """Campos públicos del problem+json (RFC 7807), sin el resto del cuerpo."""
    if not isinstance(data, dict):
        return None
    return {k: data[k] for k in ("title", "status", "detail") if k in data} or None

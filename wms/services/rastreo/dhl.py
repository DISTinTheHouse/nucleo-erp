"""Cliente de DHL Shipment Tracking - Unified (EC-1120).

``GET {DHL_BASE_URL}?trackingNumber=...&language=...`` (``DHL_BASE_URL`` es la URL completa,
``https://api-eu.dhl.com/track/shipments``) con el header
``DHL-API-Key`` (spec v1.5.8 de developer.dhl.com). ``trackingNumber`` es un solo
valor: una llamada por guía. Un 404 (problem+json) es "no encontrada"; 429 es el
límite del plan. Nunca se registra la key ni los headers de la petición.
"""

import logging
import re
from datetime import datetime, time

import requests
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
    if localidad and pais and not localidad.upper().endswith(pais.upper()):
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


def normalizar_envio(envio, idioma=""):
    eventos = [_evento(e) for e in (envio.get("events") or []) if isinstance(e, dict)]
    actual = envio.get("status") if isinstance(envio.get("status"), dict) else None
    ultimo = _evento(actual) if actual else (eventos[0] if eventos else None)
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
        self.limite_diario = int(settings.DHL_LIMITE_DIARIO)
        self.intervalo_segundos = int(settings.DHL_INTERVALO_SEGUNDOS)

    def configurado(self):
        return bool(self.api_key)

    def consultar(self, guia):
        if not self.configurado():
            raise RastreoNoConfigurado()
        try:
            res = requests.get(
                self.url,
                params={"trackingNumber": guia, "language": self.idioma},
                headers={"Accept": "application/json", "DHL-API-Key": self.api_key},
                timeout=self.timeout,
            )
        except requests.Timeout:
            raise RastreoError("DHL no respondió a tiempo.", code="RASTREO_TIMEOUT")
        except requests.ConnectionError:
            raise RastreoError("No se pudo conectar con DHL.", code="RASTREO_CONEXION")
        except requests.RequestException as exc:
            # Solo el tipo: el texto de la excepción puede traer la petición completa.
            raise RastreoError(
                "Error al comunicarse con DHL.", code="RASTREO_ERROR", details=type(exc).__name__,
            )
        return self._respuesta(res, guia)

    def _respuesta(self, res, guia):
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
                details=_problema(res),
            )
        try:
            data = res.json()
        except ValueError:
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
        # DHL también busca la guía como pieza o referencia: preferir el envío con ese id.
        envio = next((e for e in envios if str(e.get("id") or "").strip() == guia), envios[0])
        return normalizar_envio(envio, idioma=res.headers.get("Content-Language", "") or "")


def _problema(res):
    """Campos públicos del problem+json (RFC 7807), sin el resto del cuerpo."""
    try:
        data = res.json()
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    return {k: data[k] for k in ("title", "status", "detail") if k in data} or None

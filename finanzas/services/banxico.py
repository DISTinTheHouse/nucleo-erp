"""Tipo de cambio oficial peso/dólar de Banxico (EC-585).

Serie SIE ``SF60653``: el FIX publicado en el DOF, el que pide el SAT para el CFDI
("el publicado en el DOF el día anterior a la fecha de expedición"). Se toma el último
publicado hasta un día antes de ``fecha``. Requiere ``BANXICO_TOKEN`` (gratuito, del
SIE de Banxico); sin token o si Banxico no responde, devuelve ``None`` y el llamador
pide capturarlo como antes.
"""
import logging
from datetime import timedelta
from decimal import Decimal, InvalidOperation

import requests
from decouple import config
from django.core.cache import cache

logger = logging.getLogger(__name__)

SERIE_DOF = "SF60653"
URL = "https://www.banxico.org.mx/SieAPIRest/service/v1/series/{serie}/datos/{ini}/{fin}"


def tipo_cambio_oficial(fecha):
    """Pesos por dólar publicados en el DOF el día hábil anterior a ``fecha`` (o ``None``)."""
    token = config("BANXICO_TOKEN", default="")
    if not token:
        return None
    fin = fecha - timedelta(days=1)
    clave = f"banxico:{SERIE_DOF}:{fin.isoformat()}"
    guardado = cache.get(clave)
    if guardado:
        return Decimal(guardado)
    url = URL.format(serie=SERIE_DOF, ini=(fin - timedelta(days=10)).isoformat(), fin=fin.isoformat())
    try:
        resp = requests.get(url, headers={"Bmx-Token": token}, timeout=5)
        resp.raise_for_status()
        datos = resp.json()["bmx"]["series"][0].get("datos") or []
    except (requests.RequestException, ValueError, KeyError, IndexError):
        logger.warning("Banxico no respondió el tipo de cambio de %s", fin, exc_info=True)
        return None
    for dato in reversed(datos):
        try:
            valor = Decimal(dato["dato"].replace(",", ""))
        except (InvalidOperation, KeyError, AttributeError):
            continue  # "N/E": día sin publicación
        cache.set(clave, str(valor), 60 * 60 * 12)
        return valor
    return None

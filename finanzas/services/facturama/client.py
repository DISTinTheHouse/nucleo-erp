import os
from urllib.parse import urlparse

import requests
from django.conf import settings
from .exceptions import FacturamaAPIException

HOST_PRODUCCION = "api.facturama.mx"
HOST_SANDBOX = "apisandbox.facturama.mx"
#: Configuración inválida: no se llamó a Facturama, así que no hay CFDI (``_es_rechazo``).
CODIGO_CONFIGURACION = "FACTURAMA_CONFIGURACION"


def servidor_de_produccion():
    """``True`` en el despliegue de producción: ``VERCEL_ENV=production`` (las vistas previas
    de Vercel son ``preview``) o ``ENVIRONMENT=production``."""
    return os.environ.get("VERCEL_ENV") == "production" or settings.ENVIRONMENT.lower() == "production"


def estado_configuracion():
    """Lo que usa el cliente, sin secretos (Fase 1 CxC, 1.5, N-05): ``ambiente``
    (``produccion`` | ``sandbox`` | ``otro``), ``host``, ``servidor_produccion``,
    ``credenciales`` (si hay usuario y contraseña), ``listo``, ``motivo`` y ``bloquea``.

    ``listo`` es falso sin credenciales, o en el servidor de producción con otro host que no
    sea ``api.facturama.mx`` (el checklist oficial pide cambiar a producción; en sandbox el UUID
    no tiene validez fiscal). ``FACTURAMA_PERMITIR_SANDBOX`` permite el sandbox a propósito
    (p. ej. un piloto). Solo el servidor de producción falla cerrado (``bloquea``): en
    desarrollo y pruebas el cliente llama como antes."""
    host = (urlparse((settings.FACTURAMA_BASE_URL or "").strip()).hostname or "").lower()
    ambiente = {HOST_PRODUCCION: "produccion", HOST_SANDBOX: "sandbox"}.get(host, "otro")
    produccion = servidor_de_produccion()
    credenciales = bool(settings.FACTURAMA_USERNAME and settings.FACTURAMA_PASSWORD)
    motivo = None
    if not credenciales:
        motivo = "Facturama no está configurado: faltan FACTURAMA_USERNAME y FACTURAMA_PASSWORD."
    elif produccion and ambiente != "produccion" and not settings.FACTURAMA_PERMITIR_SANDBOX:
        motivo = (
            f"Facturama apunta a {host or 'ningún servidor'} en el servidor de producción: los CFDI "
            f"no tendrían validez fiscal. Configura FACTURAMA_BASE_URL=https://{HOST_PRODUCCION}."
        )
    return {
        "ambiente": ambiente,
        "host": host,
        "servidor_produccion": produccion,
        "credenciales": credenciales,
        "listo": motivo is None,
        "motivo": motivo,
        "bloquea": produccion and motivo is not None,
    }


class FacturamaClient:

    def __init__(self):
        self.base_url = settings.FACTURAMA_BASE_URL.rstrip("/")
        self.username = settings.FACTURAMA_USERNAME
        self.password = settings.FACTURAMA_PASSWORD
        self.timeout = int(settings.FACTURAMA_TIMEOUT)

    def _request(self, method, endpoint, **kwargs):
        estado = estado_configuracion()
        if estado["bloquea"]:  # Fase 1 CxC (1.5): en producción, antes de cualquier llamada
            raise FacturamaAPIException(message=estado["motivo"], code=CODIGO_CONFIGURACION)
        url = f"{self.base_url}/{endpoint.lstrip('/')}"
        kwargs.setdefault("timeout", self.timeout)
        kwargs.setdefault("auth",(self.username, self.password))
        headers = kwargs.pop("headers", {})
        headers.setdefault("Accept", "application/json")

        if "json" in kwargs:
            headers.setdefault("Content-Type", "application/json")

        try:
            res = requests.request(
                method=method,
                url=url,
                headers=headers,
                **kwargs
            )
        except requests.Timeout:
            raise FacturamaAPIException(
                message="Facturama request timed out.",
                code="FACTURAMA_TIMEOUT"
            )

        except requests.ConnectionError:
             raise FacturamaAPIException(
                message="Could not connect to Facturama.",
                code="FACTURAMA_CONNECTION_ERROR"
            )

        except requests.RequestException as exc:                    
            raise FacturamaAPIException(
                message="Error communicating with Facturama.",
                code="FACTURAMA_REQUEST_ERROR",
                details=str(exc)
            )

        return self._handle_response(res)
            
    def _handle_response(self, response):
        try:
            data = response.json()
        except ValueError:
            data = response.text

        if not response.ok:
            raise FacturamaAPIException(
                message="Facturama API returned an error.",
                code="FACTURAMA_API_ERROR",
                status_code=response.status_code,
                details=data
            )

        return data

    def get(self, endpoint, **kwargs):
        return self._request("GET", endpoint, **kwargs)

    def post(self, endpoint, **kwargs):
        return self._request("POST", endpoint, **kwargs)

    def put(self, endpoint, **kwargs):
        return self._request("PUT", endpoint, **kwargs)

    def delete(self, endpoint, **kwargs):
        return self._request("DELETE", endpoint, **kwargs)    
        
        
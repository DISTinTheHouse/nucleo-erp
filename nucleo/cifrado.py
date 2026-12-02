"""Cifrado en reposo de secretos guardados en la base (#850).

Tokens OAuth de Google (``ia.CloudIntegration``) y de Open Banking
(``finanzas.CuentaBancaria``). Se guardan como ``fernet:<token Fernet>``; la API y
el admin ya no los exponen, pero en claro quedaban en la base y en sus respaldos.

**Claves.** ``settings.FIELD_ENCRYPTION_KEYS`` (variable de entorno, claves Fernet
separadas por comas; la primera cifra) y, al final, una clave derivada de
``SECRET_KEY`` con HKDF. Sin la variable, funciona solo con la derivada: no hace
falta configurar nada nuevo para desplegar. **Rotar:** generar una clave
(``Fernet.generate_key()``), ponerla primero en ``FIELD_ENCRYPTION_KEYS`` (las
anteriores, después) y correr ``manage.py cifrar_tokens``, que vuelve a cifrar con
la primera. Cambiar ``SECRET_KEY`` sin declarar antes una clave propia deja
ilegibles los tokens: se leen como vacíos y la integración pide reconectar.

**Compatibilidad.** Un valor sin el prefijo es texto plano anterior al cifrado: se
lee tal cual y se cifra al volver a guardarse (o con ``cifrar_tokens``). Un valor
vacío no se cifra, así que ``filter(campo="")`` sigue funcionando; buscar por el
valor de un token no (cada cifrado es distinto).
"""

import base64
import logging
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings
from django.db import models

PREFIJO = "fernet:"

logger = logging.getLogger(__name__)


def _clave_derivada(secret_key):
    hkdf = HKDF(algorithm=hashes.SHA256(), length=32, salt=b"nucleo-erp:campos-cifrados", info=b"fernet")
    return base64.urlsafe_b64encode(hkdf.derive(secret_key.encode()))


@lru_cache(maxsize=8)
def _multifernet(claves, secret_key):
    return MultiFernet([Fernet(clave) for clave in claves] + [Fernet(_clave_derivada(secret_key))])


def claves_configuradas():
    crudas = getattr(settings, "FIELD_ENCRYPTION_KEYS", None) or ()
    if isinstance(crudas, str):
        crudas = crudas.split(",")
    return tuple(clave.strip() for clave in crudas if clave and clave.strip())


def fernet():
    return _multifernet(claves_configuradas(), settings.SECRET_KEY)


def esta_cifrado(valor):
    return isinstance(valor, str) and valor.startswith(PREFIJO)


def cifrar(texto):
    return PREFIJO + fernet().encrypt(texto.encode()).decode()


def descifrar(valor):
    """Texto plano de ``valor``; uno sin prefijo se regresa igual. ``InvalidToken`` si
    ninguna clave lo abre."""
    if not esta_cifrado(valor):
        return valor
    return fernet().decrypt(valor[len(PREFIJO):].encode()).decode()


def recifrar(valor):
    """``valor`` cifrado con la primera clave: texto plano se cifra, uno cifrado con
    otra clave se rota. ``InvalidToken`` si ninguna clave lo abre."""
    if valor in (None, ""):
        return valor
    if not esta_cifrado(valor):
        return cifrar(valor)
    return PREFIJO + fernet().rotate(valor[len(PREFIJO):].encode()).decode()


class TextoCifradoField(models.TextField):
    """``TextField`` que guarda el valor cifrado con Fernet y lo regresa descifrado."""

    def from_db_value(self, value, expression, connection):
        if not esta_cifrado(value):
            return value
        try:
            return descifrar(value)
        except InvalidToken:
            # Nunca el valor en el log. Clave distinta (p. ej. otra SECRET_KEY): se trata
            # como vacío, igual que una integración sin token.
            logger.warning("No se pudo descifrar %s.%s con las claves configuradas.",
                           self.model._meta.label, self.name)
            return None if self.null else ""

    def get_prep_value(self, value):
        value = super().get_prep_value(value)
        if value in (None, "") or esta_cifrado(value):
            return value
        return cifrar(value)

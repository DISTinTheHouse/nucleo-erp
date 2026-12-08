"""Borrado bloqueado por registros ligados (FK ``PROTECT``/``RESTRICT``).

Un solo texto y un solo 409 para la API (finanzas, hr, usuarios) y el Web Core
(#648, #1714, #1715). Vive en ``nucleo`` para que las apps de núcleo no importen de
un módulo de negocio.
"""

from django.db.models.deletion import ProtectedError, RestrictedError
from rest_framework import status
from rest_framework.exceptions import APIException

#: Lo que lanza ``Model.delete()`` cuando algo ligado lo impide (antes de borrar nada).
ERRORES_DE_BORRADO = (ProtectedError, RestrictedError)

MENSAJE_BORRADO_PROTEGIDO = "No se puede eliminar porque tiene registros ligados"


def _nombre_en_plural(modelo):
    """``verbose_name_plural`` en minúsculas, salvo las siglas (``RFID``, ``SAT``)."""
    return " ".join(
        palabra if len(palabra) > 1 and palabra.isupper() else palabra.lower()
        for palabra in str(modelo._meta.verbose_name_plural).split()
    )


def mensaje_borrado_protegido(exc, *, sugerir_desactivar=False):
    """``No se puede eliminar porque tiene registros ligados: pólizas, renglones de póliza.``

    ``exc``: el ``ProtectedError``/``RestrictedError`` de ``delete()``. "Registros" no
    depende del género de cada modelo (antes salía "pólizas ligados"). Con
    ``sugerir_desactivar`` se agrega cómo darlo de baja sin borrarlo."""
    objetos = getattr(exc, "protected_objects", None) or getattr(exc, "restricted_objects", None) or ()
    ligados = sorted({_nombre_en_plural(type(obj)) for obj in objetos})
    texto = f"{MENSAJE_BORRADO_PROTEGIDO}: {', '.join(ligados)}." if ligados else f"{MENSAJE_BORRADO_PROTEGIDO}."
    if sugerir_desactivar:
        texto += " En su lugar, desactiva el registro."
    return texto


class BorradoConDependencias(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = f"{MENSAJE_BORRADO_PROTEGIDO}."
    default_code = "con_dependencias"


class BorradoProtegidoComo409Mixin:
    """Borrar un registro con documentos ligados por FK ``PROTECT``/``RESTRICT`` daba 500
    (#648). Sale como 409 ``{"detail": ...}`` con lo que lo bloquea, el formato que el
    frontend ya muestra en un 409; mismo criterio que ``ventas`` (``PedidoConDependencias``).
    Si el modelo tiene ``activo``, sugiere desactivarlo."""

    def handle_exception(self, exc):
        if isinstance(exc, ERRORES_DE_BORRADO):
            modelo = getattr(getattr(self, "queryset", None), "model", None)
            sugerir = modelo is not None and any(f.name == "activo" for f in modelo._meta.concrete_fields)
            exc = BorradoConDependencias(mensaje_borrado_protegido(exc, sugerir_desactivar=sugerir))
        return super().handle_exception(exc)

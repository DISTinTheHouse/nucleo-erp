"""Contrato común de los clientes de rastreo (EC-1120).

Cada paquetería tiene su cliente (``dhl.py``) que traduce su respuesta a
``ResultadoRastreo`` con los estatus de ``RastreoGuia.Estatus``; el servicio
(``service.py``), el modelo y el endpoint solo conocen este contrato.
"""

from dataclasses import asdict, dataclass, field
from datetime import datetime


@dataclass(frozen=True)
class EventoRastreo:
    fecha: str  # ISO 8601 tal como lo da la paquetería (puede venir sin zona horaria)
    estatus: str  # RastreoGuia.Estatus
    codigo: str  # código crudo de la paquetería
    descripcion: str
    ubicacion: str

    def a_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class ResultadoRastreo:
    estatus: str  # RastreoGuia.Estatus
    codigo: str
    descripcion: str
    ubicacion: str
    fecha: datetime | None
    eventos: list[EventoRastreo] = field(default_factory=list)
    idioma: str = ""


class ClienteRastreo:
    """Cliente de una paquetería. ``consultar`` regresa ``ResultadoRastreo`` o levanta
    ``GuiaNoEncontrada`` / ``RastreoError`` (``exceptions.py``)."""

    paqueteria = ""
    # Leyenda que la paquetería exige mostrar junto a sus datos de rastreo.
    atribucion = ""
    limite_diario = 0
    intervalo_segundos = 0

    def configurado(self):
        raise NotImplementedError

    def consultar(self, guia):
        raise NotImplementedError

class RastreoError(Exception):
    """Falla al consultar la API de rastreo de una paquetería (mismo estilo que
    ``FacturamaAPIException``). ``message`` va en español: el front lo muestra tal cual."""

    def __init__(self, message, code=None, status_code=None, details=None):
        self.message = message
        self.code = code
        self.status_code = status_code
        self.details = details
        super().__init__(message)


class RastreoNoConfigurado(RastreoError):
    def __init__(self):
        super().__init__(
            "El rastreo de paquetería no está configurado. Avisa al área de sistemas.",
            code="RASTREO_NO_CONFIGURADO",
        )


class GuiaNoEncontrada(RastreoError):
    """La paquetería no conoce la guía: es un estado de esa guía, no una falla."""

    def __init__(self, status_code=404):
        super().__init__(
            "La paquetería no encontró la guía.", code="RASTREO_GUIA_NO_ENCONTRADA", status_code=status_code,
        )

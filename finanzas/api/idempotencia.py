"""``Idempotency-Key`` en las altas de cobros y pagos (EC-1031).

Si el front pierde la respuesta de un ``POST`` y lo reintenta, sin esto el cobro o
el pago se creaba dos veces. Con el encabezado (opcional, un UUID por intento de
captura), el reintento devuelve el documento ya creado en lugar de crear otro.

Lo usan ``CobroViewSet`` y ``PagoViewSet`` (las bases compartidas de finanzas no lo
llevan) y, desde el hotfix de WMS, las altas de surtido (picking), embarque (packing) y
traspaso (TR manual): un timeout del front duplicaba el PICK y su TR. Esas vistas no
crean con ``super().create`` y llaman ``alta_idempotente`` con su propia alta. Desde la
verificación de Compras (11 dic 2026) también las facturas de proveedor y, con
``AltaIdempotenteBase`` (sin ``create``), las altas de OC y de recepción de Compras.
Desde #1850, además, acciones que no son altas: la inspección de calidad, eliminar OC,
autorizar cotización, ``trasladar/`` del surtido y el alta de despacho.
"""

import hashlib
import json
import uuid

from django.db import IntegrityError, connection, transaction
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter
from rest_framework import status
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.response import Response

from finanzas.models import ClaveIdempotencia

ENCABEZADO = "Idempotency-Key"

# Cuánto espera la reserva a otra petición en curso con la misma clave. Pasado ese
# tiempo Postgres levanta 55P03 y ``ConcurrencyConflictsAs409Mixin`` responde un 409
# reintentable. Sólo rige para el INSERT de la reserva: el resto del alta no cambia.
LOCK_TIMEOUT_RESERVA_MS = 5000
CAMPO_ERROR = "idempotency_key"

# El front muestra estos textos tal cual: lenguaje de negocio, sin "clave", "UUID" ni
# el nombre del encabezado. ``{documento}`` es "cobro", "pago", "surtido", "embarque" o
# "traspaso"; "factura" usa los de ``MENSAJES_FEMENINO``.
MENSAJE_FORMATO = "No se pudo registrar el {documento}. Recarga la página e inténtalo de nuevo."
MENSAJE_OTRO_BODY = "Este {documento} ya se registró con otros datos. Revisa el listado antes de registrar otro."
MENSAJE_YA_NO_EXISTE = "El {documento} registrado con este envío ya fue eliminado."
# Los mismos textos en femenino (hotfix go-live: alta de facturas).
MENSAJES_FEMENINO = {
    MENSAJE_FORMATO: "No se pudo registrar la {documento}. Recarga la página e inténtalo de nuevo.",
    MENSAJE_OTRO_BODY: "Esta {documento} ya se registró con otros datos. Revisa el listado antes de registrar otra.",
    MENSAJE_YA_NO_EXISTE: "La {documento} registrada con este envío ya fue eliminada.",
}


def mensaje(plantilla, documento, femenino=False):
    """``plantilla`` con el nombre del documento, en femenino si lo es."""
    return (MENSAJES_FEMENINO[plantilla] if femenino else plantilla).format(documento=documento)

# #1639: código estable de cada error del alta, legible por máquina, para que el front
# no los distinga por el texto. Va en un encabezado y no en el cuerpo: el 409 de
# concurrencia es una lista (``["Otra operación..."]``) y no admite otra llave.
ENCABEZADO_CODIGO_ERROR = "X-Error-Code"
CODIGO_CLAVE_INVALIDA = "idempotency_key_invalid"  # 400: la clave no es un UUID
CODIGO_OTRO_BODY = "idempotency_mismatch"  # 400: la clave ya se usó con otro body
# 409: ``ConcurrentOperationConflict`` (reintentable), ``DocumentoIdempotenteYaNoExiste`` y
# ``RegistroDuplicadoConflict`` (índice único: recargar antes de reintentar).
CODIGOS_409 = ("operacion_concurrente", "idempotency_conflict", "registro_duplicado")

PARAMETRO_IDEMPOTENCY_KEY = OpenApiParameter(
    ENCABEZADO, OpenApiTypes.UUID, OpenApiParameter.HEADER, required=False,
    description=(
        "EC-1031: opcional, un UUID por intento de captura. Reenviar la misma clave con el "
        "mismo body responde el documento ya creado sin crear otro.\n\n"
        "- El reintento debe mandar **exactamente el mismo body** que la petición original "
        "(mismos campos y mismos valores, con el mismo formato: `40`, `40.0` y `\"40.00\"` son "
        "distintos, igual que un campo en `null` frente a uno omitido). Cualquier diferencia "
        "cuenta como otros datos: 400 `{\"idempotency_key\": [...]}` y no se crea nada.\n"
        "- La repetición responde el status de la petición original (201 en las altas) con el "
        "**estado actual** del documento, que puede haber cambiado desde el alta: editado, "
        "aplicado o incluso `estatus: Cancelado`. Una baja (`DELETE`) repetida responde 204.\n"
        "- #1850: en las acciones sobre un documento (`{id}/autorizar/`, `{id}/trasladar/`, "
        "`DELETE {id}/`) la clave queda ligada a ese documento: la misma clave sobre otro "
        "cuenta como otros datos (400).\n"
        "- Si el usuario ya no ve el documento (p. ej. perdió su sucursal), 404 como "
        "`GET {id}/`. Si el documento se eliminó, 409.\n"
        "- #1639: cada error trae su código estable en el encabezado `X-Error-Code` (el "
        "cuerpo no cambia): `operacion_concurrente` (409 reintentable: otra petición con la "
        "misma clave sigue en curso), `idempotency_conflict` (409: el documento se eliminó), "
        "`idempotency_key_invalid` (400: la clave no es un UUID) e `idempotency_mismatch` "
        "(400: la clave ya se usó con otro body)."
    ),
)


class _AltaNoAplicada(Exception):
    """Revierte la reserva de la clave cuando el alta responde un error sin lanzarlo."""

    def __init__(self, response):
        super().__init__(response.status_code)
        self.response = response


class DocumentoIdempotenteYaNoExiste(APIException):
    """La clave ya creó un documento que después se borró: no se recrea."""

    status_code = status.HTTP_409_CONFLICT
    default_detail = MENSAJE_YA_NO_EXISTE.format(documento="documento")
    default_code = "idempotency_conflict"


def huella_del_body(data):
    """SHA-256 del body tal como llegó, con las llaves ordenadas.

    Se compara el body crudo, no el validado: la repetición se resuelve antes de
    validar (lo validado puede cambiar entre intentos, p. ej. el saldo de una CxC).
    """
    if hasattr(data, "lists"):  # QueryDict (form o multipart)
        data = {k: v for k, v in data.lists()}
    texto = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(texto.encode("utf-8")).hexdigest()


def clave_del_encabezado(request, documento="documento", femenino=False):
    """El UUID del encabezado, ``None`` si no viene; 400 si viene mal formado."""
    valor = request.headers.get(ENCABEZADO)
    if valor is None:
        return None
    try:
        return uuid.UUID(valor.strip())
    except (ValueError, AttributeError):
        raise ValidationError({CAMPO_ERROR: [mensaje(MENSAJE_FORMATO, documento, femenino)]}, code=CODIGO_CLAVE_INVALIDA)


def codigo_de_error(exc):
    """El código de ``exc`` para ``X-Error-Code`` (#1639); ``None`` si no es uno de ellos."""
    if isinstance(exc, ValidationError):
        if not isinstance(exc.detail, dict) or CAMPO_ERROR not in exc.detail:
            return None
        codigos = exc.get_codes()[CAMPO_ERROR]
        codigo = codigos[0] if isinstance(codigos, list) and codigos else None
        return codigo if codigo in (CODIGO_CLAVE_INVALIDA, CODIGO_OTRO_BODY) else None
    codigo = getattr(exc, "default_code", None) if isinstance(exc, APIException) else None
    return codigo if codigo in CODIGOS_409 else None


class CodigoDeErrorEnEncabezadoMixin:
    """#1639: ``X-Error-Code`` en los errores que ``codigo_de_error`` reconoce; el cuerpo y
    los mensajes no cambian. En las bases de finanzas va después de
    ``ConcurrencyConflictsAs409Mixin``, para ver el 409 ya traducido."""

    def handle_exception(self, exc):
        response = super().handle_exception(exc)
        codigo = codigo_de_error(exc)
        if codigo:
            response[ENCABEZADO_CODIGO_ERROR] = codigo
        return response


class AltaIdempotenteBase:
    """``alta_idempotente(request, alta)``: un alta con ``Idempotency-Key`` opcional.

    - Sin encabezado: el alta de siempre.
    - Primera vez: reserva la clave y crea el documento en la misma transacción; si
      el alta falla, la reserva se revierte con ella y la clave queda libre.
    - Misma clave y mismo body: no crea nada y responde el documento ya creado, con
      el serializer y el status del alta original. Responde su **estado actual**, no
      una copia de la respuesta original: puede haberse editado, aplicado o cancelado
      desde el alta (``estatus`` Cancelado incluido) y aun así es un 201.
    - "Mismo body" es byte a byte en valores (ver ``huella_del_body``): el cliente
      guarda el body junto con la clave y lo reenvía igual.
    - Misma clave con otro body: 400 ``{"idempotency_key": [...]}``.

    Dos peticiones simultáneas con la misma clave: el ``INSERT`` de la segunda choca
    con la restricción única y Postgres la hace esperar hasta que la primera termine;
    si la primera confirmó, la segunda recibe ``IntegrityError`` y repite la respuesta;
    si revirtió, la segunda reserva y crea. La espera dura a lo más
    ``LOCK_TIMEOUT_RESERVA_MS``; después, 409 reintentable.

    La clave es por empresa activa, usuario y ``idempotencia_endpoint``.
    """

    idempotencia_endpoint = None
    idempotencia_documento = "documento"  # para los mensajes: "cobro", "pago"
    idempotencia_femenino = False  # "factura": "la", "esta", "registrada"
    # Ruta a la empresa del documento, para distinguir el que el usuario ya no ve (404)
    # del eliminado (409): el despacho cuelga de su packing, la inspección de su recepción.
    idempotencia_campo_empresa = "empresa_id"
    lock_timeout_reserva_ms = LOCK_TIMEOUT_RESERVA_MS

    @staticmethod
    def _limitar_espera(valor):
        """``SET LOCAL``: dura hasta el fin de la transacción (o del savepoint, si se
        revierte), así que pasa bien por el Transaction pooler."""
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute(f"SET LOCAL lock_timeout = {valor}")

    def visibles_para_repetir(self):
        """Documentos que el usuario ve en ``retrieve``, sin los filtros del listado."""
        raise NotImplementedError

    def respuesta_repetida(self, instancia):
        """Cuerpo de la repetición: el mismo serializer que respondió el alta. Lo
        sobrescriben las vistas cuyo alta responde con un serializer de lectura."""
        return self.get_serializer(instancia).data

    def objeto_id_de_respuesta(self, response):
        """``id`` del documento creado en la respuesta del alta. Lo sobrescriben las altas
        que lo anidan (``{"recepcion": {...}, "detalle": [...]}``)."""
        return response.data["id"]

    def datos_de_la_huella(self, request):
        """Lo que identifica el envío: el body y, en las acciones de detalle
        (``{id}/autorizar/``, ``DELETE {id}/``), también el documento de la URL. Así la
        misma clave sobre otro documento es otro envío (400), no la repetición del primero.
        En las altas sobre la colección es solo el body, como siempre."""
        lookup = getattr(self, "lookup_url_kwarg", None) or getattr(self, "lookup_field", "pk")
        documento = (getattr(self, "kwargs", None) or {}).get(lookup)
        if documento is None:
            return request.data
        datos = request.data
        if hasattr(datos, "lists"):  # QueryDict (form o multipart), como en ``huella_del_body``
            datos = {k: v for k, v in datos.lists()}
        return {"documento": str(documento), "body": datos}

    def repeticion_sin_documento(self, registro):
        """Respuesta de la repetición que no relee el documento (``None``: lo relee). La
        sobrescribe una baja (``DELETE``): el documento ya no está y el reintento responde
        lo mismo que la baja (204)."""
        return None

    def sustituto_del_eliminado(self, registro):
        """Documento con el que se repite un alta cuyo documento ya se eliminó (``None``:
        409). La sobrescribe un alta que crea varios: la clave solo guarda el primero y
        los demás pueden seguir vivos (#1947)."""
        return None

    def alta_idempotente(self, request, alta):
        """El cuerpo de ``create``. ``alta``: función sin argumentos que crea el
        documento y regresa la respuesta del alta (con ``id`` en ``data``)."""
        clave = clave_del_encabezado(request, self.idempotencia_documento, self.idempotencia_femenino)
        empresa_id = getattr(request.user, "empresa_id", None)
        if clave is None or empresa_id is None:
            # Sin empresa el alta responde su 400 de siempre: no hay nada que reservar.
            return alta()

        huella = huella_del_body(self.datos_de_la_huella(request))
        filtro = {
            "empresa_id": empresa_id,
            "usuario_id": request.user.pk,
            "endpoint": self.idempotencia_endpoint,
            "clave": clave,
        }
        try:
            with transaction.atomic():
                try:
                    with transaction.atomic():
                        self._limitar_espera(f"'{int(self.lock_timeout_reserva_ms)}ms'")
                        registro = ClaveIdempotencia.objects.create(huella=huella, **filtro)
                        self._limitar_espera("DEFAULT")
                except IntegrityError:
                    # El ROLLBACK TO SAVEPOINT ya devolvió ``lock_timeout`` a su valor.
                    return self._repetir_alta(ClaveIdempotencia.objects.get(**filtro), huella)
                response = alta()
                if response.status_code >= 400:
                    # Un alta que responde su error sin lanzarlo (p. ej. un 404 armado a mano)
                    # tampoco aparta la clave: se revierte como la que lanza el 400.
                    raise _AltaNoAplicada(response)
                registro.objeto_id = self.objeto_id_de_respuesta(response)
                registro.status_code = response.status_code
                registro.save(update_fields=["objeto_id", "status_code"])
        except _AltaNoAplicada as rechazo:
            return rechazo.response
        return response

    def _repetir_alta(self, registro, huella):
        if registro.huella != huella:
            raise ValidationError(
                {CAMPO_ERROR: [mensaje(MENSAJE_OTRO_BODY, self.idempotencia_documento, self.idempotencia_femenino)]},
                code=CODIGO_OTRO_BODY,
            )
        directa = self.repeticion_sin_documento(registro)
        if directa is not None:
            return directa
        # El mismo alcance que ``GET {id}/``: si el usuario ya no ve el documento
        # (p. ej. perdió la sucursal, #753), 404 como ese detalle, sin revelar que existe.
        instancia = self.visibles_para_repetir().filter(pk=registro.objeto_id).first()
        if instancia is None:
            modelo = self.visibles_para_repetir().model
            existe = modelo._default_manager.filter(
                pk=registro.objeto_id, **{self.idempotencia_campo_empresa: registro.empresa_id}
            )
            if any(campo.name == "activo" for campo in modelo._meta.get_fields()):
                existe = existe.filter(activo=True)  # borrado lógico (cobros, pagos)
            if existe.exists():
                get_object_or_404(self.visibles_para_repetir(), pk=registro.objeto_id)  # el 404 del detalle
            instancia = self.sustituto_del_eliminado(registro)
            if instancia is None:
                raise DocumentoIdempotenteYaNoExiste(
                    mensaje(MENSAJE_YA_NO_EXISTE, self.idempotencia_documento, self.idempotencia_femenino)
                )
        data = self.respuesta_repetida(instancia)
        encabezados = self.get_success_headers(data) if hasattr(self, "get_success_headers") else None
        return Response(data, status=registro.status_code, headers=encabezados)


class AltaIdempotenteMixin(AltaIdempotenteBase):
    """``create`` con ``Idempotency-Key`` opcional (ver ``AltaIdempotenteBase``). Solo en
    vistas con ``create``: el router publica ``POST`` a la colección de toda vista que lo
    tenga, así que una de solo lectura usa la base y llama ``alta_idempotente``."""

    def create(self, request, *args, **kwargs):
        crear = super().create
        return self.alta_idempotente(request, lambda: crear(request, *args, **kwargs))

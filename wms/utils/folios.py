from django.db import connection, transaction
from rest_framework.exceptions import ValidationError
from nucleo.models import SerieFolio

# #1245: espacio del candado consultivo de los folios únicos por empresa de WMS.
CANDADO_FOLIOS_WMS = 1245
# Folios ocupados que se saltan seguidos antes de rendirse.
MAX_FOLIOS_OCUPADOS = 1000


@transaction.atomic
def generate_folio(empresa_id, sucursal_id, tipo_documento: str, *, unico_en=None):
    """Shim backward-compatible. Delegación a ``SerieFolio.consumir_siguiente_folio``.

    ``unico_en`` (#1245): modelo con ``empresa`` y ``folio`` único por empresa
    (``Picking``, ``Transferencia``, ``Packing``). Toma un candado de la empresa que dura hasta el
    final de la transacción del alta (dos altas de la empresa no eligen el mismo folio)
    y salta los folios que ya tiene otro documento de la empresa: dos sucursales con la
    misma serie empezaban ambas en ``...-000001``.

    Lanza ``rest_framework.exceptions.ValidationError`` (HTTP 400 DRF).
    """
    from django.core.exceptions import ValidationError as DjangoValidationError

    empresa_pk = getattr(empresa_id, "pk", empresa_id)
    if unico_en is not None:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(%s, %s)", [CANDADO_FOLIOS_WMS, int(empresa_pk) % 2147483647]
            )
    try:
        for _ in range(MAX_FOLIOS_OCUPADOS):
            folio = SerieFolio.consumir_siguiente_folio(
                empresa_id,
                sucursal_id,
                [tipo_documento],
                descripcion_documento=tipo_documento,
            )
            if unico_en is None or not unico_en.objects.filter(empresa_id=empresa_pk, folio=folio).exists():
                return folio
    except DjangoValidationError:
        raise ValidationError("No fue posible generar el folio con los datos proporcionados.")
    raise ValidationError(
        f"La serie de {tipo_documento} choca con folios ya usados en la empresa; ajusta su folio actual."
    )


@transaction.atomic
def generate_folio_multi_tipo(
    empresa_id,
    sucursal_id,
    tipos_documento,
    *,
    descripcion_documento=None,
):
    """Shim backward-compatible. Delegación a ``SerieFolio.consumir_siguiente_folio``.

    Lanza ``rest_framework.exceptions.ValidationError`` (HTTP 400 DRF).
    """
    from django.core.exceptions import ValidationError as DjangoValidationError

    try:
        return SerieFolio.consumir_siguiente_folio(
            empresa_id,
            sucursal_id,
            tipos_documento,
            descripcion_documento=descripcion_documento,
        )
    except DjangoValidationError:
        raise ValidationError("No fue posible generar el folio con los datos proporcionados.")

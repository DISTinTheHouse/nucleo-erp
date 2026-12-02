from django.db import transaction
from django.core.exceptions import ValidationError
from nucleo.models import SerieFolio


TIPOS_DOCUMENTO_FACTURA = ["Factura", "FACTURA", "Facturas", "FAC"]
TIPOS_DOCUMENTO_POLIZA = ["Poliza", "POLIZA", "Polizas", "POL"]
TIPOS_DOCUMENTO_COBRO = ["COBROS", "Cobro", "Cobros"]


@transaction.atomic
def generate_factura_folio(empresa_id, sucursal_id):
    """Shim backward-compatible. Delegación a ``SerieFolio.consumir_siguiente_folio``."""
    return SerieFolio.consumir_siguiente_folio(
        empresa_id,
        sucursal_id,
        TIPOS_DOCUMENTO_FACTURA,
        descripcion_documento="Factura",
    )


# Tope de folios ocupados que se saltan seguidos antes de rendirse (#1573).
MAX_FOLIOS_OCUPADOS_POLIZA = 1000


def serie_poliza_de_la_empresa(empresa_id, *, lock=False):
    """La serie de pólizas de la empresa (#1573): la activa más antigua con un tipo de
    ``TIPOS_DOCUMENTO_POLIZA`` (en ese orden), en cualquier sucursal. ``None`` si no hay."""
    qs = SerieFolio.objects.filter(empresa_id=empresa_id, activo=True)
    if lock:
        qs = qs.select_for_update()
    for tipo in TIPOS_DOCUMENTO_POLIZA:
        serie = qs.filter(tipo_documento__iexact=tipo).order_by("id_serie_folio").first()
        if serie is not None:
            return serie
    return None


@transaction.atomic
def generate_poliza_folio(empresa_id, sucursal_id):
    """``(folio, consecutivo)`` de la póliza, consumido de forma atómica.

    Sustituye al ``MAX(folio_consecutivo) + 1`` que se leía sin ``select_for_update``
    ni unicidad: dos peticiones concurrentes producían el mismo ``POL-000001``.

    **Un consecutivo por empresa (#1573).** El folio es único por empresa
    (``uq_poliza_empresa_folio``): todas las sucursales consumen la misma serie,
    la de ``serie_poliza_de_la_empresa``. Antes cada sucursal estrenaba su serie
    ``POL`` en ``POL-000001`` y el folio se repetía dentro de la empresa. Si el
    folio siguiente ya lo tiene otra póliza de la empresa (datos previos o un folio
    capturado a mano antes de #1573), se salta.

    A diferencia de la factura, si la empresa no tiene serie activa **se crea** en la
    sucursal de la póliza. El folio de póliza es interno, no fiscal: que la
    contabilización falle porque nadie sembró el catálogo sería peor que estrenar la
    serie aquí. Es el único lugar del proyecto que auto-provisiona una ``SerieFolio``.
    """
    from finanzas.models import Poliza
    from nucleo.models import Empresa

    # Los call sites pasan indistintamente la instancia o el id, igual que a
    # ``generate_factura_folio``.
    empresa_pk = getattr(empresa_id, "pk", empresa_id)
    sucursal_pk = getattr(sucursal_id, "pk", sucursal_id)

    serie = serie_poliza_de_la_empresa(empresa_pk, lock=True)
    if serie is None:
        # Dos sucursales que estrenan la serie al mismo tiempo crearían una cada una y
        # las dos empezarían en 1: el candado de la empresa las forma.
        list(Empresa.objects.select_for_update().filter(pk=empresa_pk).values_list("pk", flat=True))
        serie = serie_poliza_de_la_empresa(empresa_pk, lock=True)
    if serie is None:
        # ``get_or_create`` y no ``create``: la fila puede existir desactivada y ocupar
        # ``uq_serie_folio_sucursal_tipo_serie``. Se reabre, porque
        # ``serie_poliza_de_la_empresa`` sólo ve las activas.
        serie, creada = SerieFolio.objects.select_for_update().get_or_create(
            sucursal_id=sucursal_pk,
            tipo_documento="Poliza",
            serie="POL",
            defaults={
                "empresa_id": empresa_pk,
                "folio_actual": 0,
                "relleno_ceros": 6,
            },
        )
        if not creada and not serie.activo:
            serie.activo = True
            serie.save(update_fields=["activo", "updated_at"])

    for _ in range(MAX_FOLIOS_OCUPADOS_POLIZA):
        try:
            folio, consecutivo, anio = serie.get_siguiente_folio()
        except ValueError as e:
            raise ValidationError(str(e))
        serie.folio_actual = consecutivo
        serie.ultimo_anio = anio
        if not Poliza.objects.filter(empresa_id=empresa_pk, folio=folio).exists():
            serie.save(update_fields=["folio_actual", "ultimo_anio", "updated_at"])
            return folio, consecutivo
    raise ValidationError(
        "La serie de pólizas de la empresa choca con folios ya usados; ajusta su folio actual."
    )


@transaction.atomic
def generate_cobro_folio(empresa_id, sucursal_id):
    """Folio del cobro (serie ``COBROS``) o ``None`` si la sucursal no tiene serie activa.

    El folio del cobro es de control interno: sin serie configurada el cobro se
    registra igual, a diferencia de la factura.
    """
    if SerieFolio.resolve(empresa_id, sucursal_id, TIPOS_DOCUMENTO_COBRO) is None:
        return None
    return SerieFolio.consumir_siguiente_folio(
        empresa_id, sucursal_id, TIPOS_DOCUMENTO_COBRO, descripcion_documento="Cobro"
    )

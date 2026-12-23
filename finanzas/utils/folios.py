from django.db import connection, transaction
from django.db.models import Q
from django.core.exceptions import ValidationError
from nucleo.models import SerieFolio


TIPOS_DOCUMENTO_FACTURA = ["Factura", "FACTURA", "Facturas", "FAC"]
TIPOS_DOCUMENTO_POLIZA = ["Poliza", "POLIZA", "Polizas", "POL"]
TIPOS_DOCUMENTO_COBRO = ["COBROS", "Cobro", "Cobros"]
# Solo tipos que dicen "nota de crédito" sin ambigüedad (auditoría 14 dic 2026): una serie
# cuyo tipo es otro (aunque su serie sea "C", o su tipo "NC") no se usa para notas. Se compara
# sin mayúsculas, no sin acentos: por eso van las dos formas, y las mayúsculas con acento (el
# front las guarda así) porque ``UPPER`` de PostgreSQL no convierte acentos con locale C.
TIPOS_DOCUMENTO_NOTA_CREDITO = [
    "Nota de Crédito", "Nota de Credito", "Notas de Crédito", "Notas de Credito",
    "NOTA DE CRÉDITO", "NOTAS DE CRÉDITO",
    "NOTA_CREDITO", "NOTAS_CREDITO", "Nota Credito", "NotaCredito",
]
# Folios ocupados que se saltan seguidos antes de rendirse, como en pólizas y WMS.
MAX_FOLIOS_OCUPADOS_NOTA_CREDITO = 1000

# #1904: espacio del candado consultivo de los folios de factura de la empresa (el de WMS es 1245 y
# el de las notas de crédito 1890).
CANDADO_FOLIOS_FACTURA = 1904
# Folios ocupados que se saltan seguidos antes de rendirse, como en pólizas y WMS.
MAX_FOLIOS_OCUPADOS_FACTURA = 1000
# El mismo texto que ``SerieFolio.consumir_siguiente_folio`` sin serie activa.
SIN_SERIE_FACTURA = (
    "No se encontró una serie de folio activa para Factura en la empresa y sucursal indicadas. "
    "Configure la serie antes de generar el documento."
)


def tomar_candado_folios_factura(empresa_id):
    """Candado de los folios de factura de la empresa hasta el fin de la transacción (#1904), como el
    de los folios de WMS (#1245): dos altas de la empresa no generan ni capturan el mismo folio. Va
    dentro de la transacción del alta, antes de revisar o generar el folio."""
    empresa_pk = getattr(empresa_id, "pk", empresa_id)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(%s, %s)", [CANDADO_FOLIOS_FACTURA, int(empresa_pk) % 2147483647]
        )


def folio_factura_ocupado(empresa_id, folio):
    """Otra factura activa de la empresa ya tiene ``folio`` (#1904): la regla con la que
    ``registrar-pendiente-cobro/`` rechaza un folio capturado."""
    from finanzas.models import Factura

    empresa_pk = getattr(empresa_id, "pk", empresa_id)
    return Factura.objects.filter(empresa_id=empresa_pk, folio=folio, activo=True).exists()


@transaction.atomic
def generate_factura_folio(empresa_id, sucursal_id):
    """Siguiente folio de la serie de facturas de la sucursal, consumido de forma atómica.

    #1904: con el candado de folios de factura de la empresa tomado (dura hasta el fin de la
    transacción del alta), salta los folios que ya tiene otra factura activa de la empresa (uno
    capturado a mano, o el de otra sucursal con la misma serie), como pólizas (#1573) y WMS (#1245).
    La serie queda consumida hasta el folio libre. Sin serie activa, o con su rango agotado,
    ``ValidationError`` como antes.
    """
    tomar_candado_folios_factura(empresa_id)
    serie = SerieFolio.resolve(empresa_id, sucursal_id, TIPOS_DOCUMENTO_FACTURA, lock=True)
    if serie is None:
        raise ValidationError(SIN_SERIE_FACTURA)
    for _ in range(MAX_FOLIOS_OCUPADOS_FACTURA):
        try:
            folio, consecutivo, anio = serie.get_siguiente_folio()
        except ValueError as e:
            raise ValidationError(str(e))
        serie.folio_actual = consecutivo
        serie.ultimo_anio = anio
        if not folio_factura_ocupado(empresa_id, folio):
            serie.save(update_fields=["folio_actual", "ultimo_anio", "updated_at"])
            return folio
    raise ValidationError(
        "La serie de facturas choca con folios ya usados en la empresa; ajusta su folio actual."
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
    registra igual, a diferencia de la factura. Salta los folios que ya tiene otro cobro de
    la empresa (#1957).
    """
    from finanzas.models import Cobro

    if SerieFolio.resolve(empresa_id, sucursal_id, TIPOS_DOCUMENTO_COBRO) is None:
        return None
    return SerieFolio.consumir_siguiente_folio(
        empresa_id, sucursal_id, TIPOS_DOCUMENTO_COBRO, descripcion_documento="Cobro", unico_en=Cobro,
    )


@transaction.atomic
def generate_nota_credito_folio(empresa_id, sucursal_id, ocupado):
    """Folio de una nota de crédito de la serie de notas de la sucursal (``TIPOS_DOCUMENTO_NOTA_CREDITO``),
    o ``None`` si la sucursal no tiene esa serie: entonces la nota se queda con el folio que traiga
    (o sin folio), como antes.

    ``ocupado(folio)`` dice si otra nota de la empresa ya lo tiene (un folio capturado a mano) y se
    salta, como en ``generate_poliza_folio``. La serie queda bloqueada hasta el fin de la
    transacción de la emisión: dos emisiones de la sucursal no eligen el mismo folio.
    """
    # Una sola consulta: ``SerieFolio.resolve`` hace una por tipo y aquí son diez, en cada
    # emisión sin folio (también cuando la sucursal no tiene serie de notas).
    tipos = Q()
    for tipo in TIPOS_DOCUMENTO_NOTA_CREDITO:
        tipos |= Q(tipo_documento__iexact=tipo)
    serie = (
        SerieFolio.objects.select_for_update()
        .filter(tipos, empresa=empresa_id, sucursal=sucursal_id, activo=True)
        .order_by("id_serie_folio")
        .first()
    )
    if serie is None:
        return None
    for _ in range(MAX_FOLIOS_OCUPADOS_NOTA_CREDITO):
        try:
            folio, consecutivo, anio = serie.get_siguiente_folio()
        except ValueError as e:
            raise ValidationError(str(e))
        serie.folio_actual = consecutivo
        serie.ultimo_anio = anio
        if not ocupado(folio):
            serie.save(update_fields=["folio_actual", "ultimo_anio", "updated_at"])
            return folio
    raise ValidationError(
        "La serie de notas de crédito choca con folios ya usados; ajusta su folio actual."
    )

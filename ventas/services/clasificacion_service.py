from datetime import timedelta

from django.db.models import Case, DateField, F, Func, When
from django.db.models.functions import Coalesce, TruncDate
from django.utils import timezone

# Días calendario desde la fecha base del pedido (ver ``fecha_base_compromiso``),
# según ``Pedido.Clasificacion``.
# ``X`` (Solo para facturar) no tiene compromiso de entrega -> sin rango.
_RANGOS_DIAS = {
    "A": (2, 5),
    "B": (5, 8),
    "C": (5, 15),
    "D": (4 * 7, 6 * 7),
    "E": (6 * 7, 8 * 7),
    "F": (8 * 7, 10 * 7),
}


def fecha_base_compromiso(pedido):
    """Día (hora local) desde el que corre el compromiso de entrega.

    ``fecha_confirmacion`` (la sella mesa de control al confirmar el pedido); sin
    ella, ``created_at``. ``None`` si no hay ninguna de las dos.
    """
    base = pedido.fecha_confirmacion or pedido.created_at
    return timezone.localdate(base) if base else None


def rango_fecha_entrega(pedido):
    """``(fecha_min, fecha_max)`` estimadas a partir de ``pedido.clasificacion``,
    contando desde ``pedido.fecha_clasificacion`` (el día en que se clasificó):
    capturar o cambiar ``fecha_confirmacion`` no las mueve, solo reclasificar.
    Sin ese sello (instancia sin guardar) cae en ``fecha_base_compromiso``.

    ``(None, None)`` si el pedido no tiene clasificación asignada o es ``X``.
    """
    rango = _RANGOS_DIAS.get(pedido.clasificacion)
    base = getattr(pedido, "fecha_clasificacion", None) or fecha_base_compromiso(pedido)
    if not rango or base is None:
        return None, None
    dias_min, dias_max = rango
    return base + timedelta(days=dias_min), base + timedelta(days=dias_max)


class _SumarDias(Func):
    """``fecha + n`` en SQL (``date + integer`` → ``date`` en PostgreSQL)."""

    output_field = DateField()

    def __init__(self, expresion, dias):
        super().__init__(expresion, template=f"(%(expressions)s + {int(dias)})")


def rango_fecha_entrega_sql(prefijo=""):
    """Gemela SQL de ``rango_fecha_entrega`` (EC-1048): ``(fecha_min, fecha_max)`` como
    expresiones sobre los campos de ``Pedido`` (``prefijo``, p. ej. ``"pedido__"``),
    para filtrar y ordenar en la consulta. Misma regla y mismos ``_RANGOS_DIAS``:
    base ``fecha_clasificacion`` o, sin ella, el día local (``TruncDate`` usa la zona
    del proyecto, como ``timezone.localdate``) de ``fecha_confirmacion`` o
    ``created_at``; ``NULL`` sin clasificación, con ``X`` o sin base."""
    base = Coalesce(
        F(f"{prefijo}fecha_clasificacion"),
        TruncDate(Coalesce(F(f"{prefijo}fecha_confirmacion"), F(f"{prefijo}created_at"))),
        output_field=DateField(),
    )

    def extremo(i):
        return Case(
            *[
                When(**{f"{prefijo}clasificacion": clave}, then=_SumarDias(base, dias[i]))
                for clave, dias in _RANGOS_DIAS.items()
            ],
            default=None,
            output_field=DateField(),
        )

    return extremo(0), extremo(1)

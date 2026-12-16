"""Importes por renglón y por talla de pedidos y cotizaciones (#1121).

``subtotal_talla = cantidad × (precio de la talla o, si es nulo, del renglón)`` y
``subtotal_linea = Σ subtotal_talla``. Se calculan al guardar con dos UPDATE por
documento: la lectura del detalle no hace consultas extra.

Hotfix go-live (2D): el encabezado de la cotización (``subtotal`` y ``gran_total``)
también sale del servidor, no del cliente (``recalcular_totales_cotizacion``). EC-1084:
``descuento_global`` se resta de la base antes del IVA. #1838: ``OTROS_CARGOS`` se suman
a esa base. #1832: el del pedido, con la misma cuenta (``recalcular_totales_pedido``).
"""

from decimal import ROUND_HALF_UP, Decimal

from django.db.models import DecimalField, F, OuterRef, Subquery, Sum
from django.db.models.functions import Coalesce
from rest_framework.exceptions import ValidationError

from ventas.models import (
    Cotizacion, CotizacionDetalle, CotizacionDetalleTalla, CotizacionServicioExtra, Pedido, PedidoDetalle,
    PedidoDetalleTalla, PedidoServicioExtra,
)

_DEC = DecimalField(max_digits=12, decimal_places=2)
_CENTAVO = Decimal("0.01")


def _recalcular(Detalle, Talla, fk_detalle, filtro_detalles):
    precio_renglon = Detalle.objects.filter(pk=OuterRef(fk_detalle)).values("precio_unitario")[:1]
    Talla.objects.filter(**{f"{fk_detalle}__in": filtro_detalles.values("pk")}).update(
        subtotal_talla=F("cantidad") * Coalesce("precio_unitario", Subquery(precio_renglon), output_field=_DEC)
    )
    suma = (
        Talla.objects.filter(**{fk_detalle: OuterRef("pk")})
        .values(fk_detalle).annotate(s=Sum("subtotal_talla")).values("s")[:1]
    )
    filtro_detalles.update(subtotal_linea=Coalesce(Subquery(suma, output_field=_DEC), 0, output_field=_DEC))


def recalcular_pedido(pedido):
    _recalcular(PedidoDetalle, PedidoDetalleTalla, "pedido_detalle",
                PedidoDetalle.objects.filter(pedido=pedido))


def recalcular_cotizacion(cotizacion):
    _recalcular(CotizacionDetalle, CotizacionDetalleTalla, "cotizacion_detalle",
                CotizacionDetalle.objects.filter(cotizacion=cotizacion))


# Montos del encabezado que entran a la base del IVA junto con ``flete``, ``seguros`` y
# los servicios extra (#1838, regla del negocio): ``ieps`` (la ley lo incluye en la base
# del IVA) y los cargos de servicio del formulario (``envio`` … ``reflejante``), como ya
# los sumaba el front. Antes se llamaban ``CARGOS_SIN_REGLA``: con alguno distinto de 0
# se conservaba el ``gran_total`` del cliente.
OTROS_CARGOS = (
    "ieps", "envio", "programa_bordados", "bordado_pantalones_extras", "serigrafia", "reflejante",
)

# Campos del encabezado con los que se calcula ``gran_total`` (los que lee
# ``_recalcular_totales``), más ``anticipo``: un PATCH que trae alguno
# revisa ``anticipo <= gran_total``; uno sin ninguno no (EC-571: un PATCH parcial sin
# montos no se rechaza por lo guardado). Si el recálculo lee un campo nuevo, va aquí.
CAMPOS_QUE_REVISAN_ANTICIPO = frozenset(
    ("descuento_global", "flete", "seguros", "iva", *OTROS_CARGOS, "anticipo")
)

# Mensajes de las reglas de montos; ``ventas.api.serializers`` los reusa.
MSJ_MONTO_NEGATIVO = "Debe ser mayor o igual a 0"
MSJ_ANTICIPO_MAYOR_AL_TOTAL = "El anticipo no puede ser mayor al total"
MSJ_DESCUENTO_MAYOR_AL_SUBTOTAL = "El descuento global no puede ser mayor al subtotal"


def recalcular_totales_cotizacion(cotizacion, revisar_anticipo=True):
    """Encabezado de la cotización desde sus renglones (hotfix go-live, 2D). Ya no se
    confía en lo que manda el cliente:

    - ``subtotal`` = Σ ``subtotal_linea``, bruto (los renglones ya los recalculó
      ``recalcular_cotizacion``).
    - ``gran_total`` = (``subtotal`` − ``descuento_global`` + Σ servicios extra
      ``monto × cantidad`` + ``flete`` + ``seguros`` + Σ ``OTROS_CARGOS``) ×
      (1 + ``iva``/100), a centavos con ``ROUND_HALF_UP``, siempre (#1838: ya no se
      conserva el del cliente). El descuento es un importe que manda el cliente (como
      ``flete``) y se resta antes del IVA (EC-1084). Es la misma cuenta del formulario
      de edición del front (``useQuoteEditForm``), que manda ``ieps`` en 0.

    ``descuento_global`` negativo o mayor al ``subtotal`` bruto es un 400 en ese campo:
    se revisa aquí porque sólo aquí se conoce el subtotal real (en el onboarding los
    renglones llegan en el mismo payload) y porque no todos los caminos pasan por el
    serializer (``recomprar`` copia el descuento del pedido). El llamador está en
    ``transaction.atomic``, así que el error deshace lo guardado.

    ``anticipo`` mayor al ``gran_total`` recalculado también es un 400, en ``anticipo``:
    el serializer ya no lo compara contra el ``gran_total`` del cliente, que se ignora.
    Sólo con ``revisar_anticipo`` (el default: alta, onboarding y recompra); el PATCH lo
    pasa sólo si su payload trae alguno de ``CAMPOS_QUE_REVISAN_ANTICIPO``.

    Una consulta para leer y, sólo si algo cambió, un UPDATE como el de los renglones
    (sin historial ni señales); también actualiza ``cotizacion`` en memoria. Regresa
    ``True`` si cambió algo."""
    return _recalcular_totales(
        cotizacion, Cotizacion, CotizacionDetalle, CotizacionServicioExtra, "cotizacion", revisar_anticipo,
    )


def recalcular_totales_pedido(pedido, revisar_anticipo=True):
    """Encabezado del pedido desde sus renglones (#1832): la misma cuenta, las mismas
    reglas y los mismos errores que ``recalcular_totales_cotizacion``. El ``subtotal`` y el
    ``gran_total`` que mande el cliente (o que traiga la cotización) se ignoran."""
    return _recalcular_totales(pedido, Pedido, PedidoDetalle, PedidoServicioExtra, "pedido", revisar_anticipo)


def _recalcular_totales(documento, Modelo, Detalle, ServicioExtra, fk, revisar_anticipo):
    """La cuenta de ``recalcular_totales_cotizacion`` sobre ``documento`` (cotización o
    pedido); ``fk`` es la FK al documento en ``Detalle`` y en ``ServicioExtra``."""
    lineas = (
        Detalle.objects.filter(**{fk: OuterRef("pk")}).order_by()
        .values(fk).annotate(s=Sum("subtotal_linea")).values("s")[:1]
    )
    servicios = (
        ServicioExtra.objects.filter(**{fk: OuterRef("pk")}).order_by()
        .values(fk).annotate(s=Sum(F("monto") * F("cantidad"), output_field=_DEC)).values("s")[:1]
    )
    subtotal, servicios = Modelo.objects.filter(pk=documento.pk).values_list(
        Coalesce(Subquery(lineas, output_field=_DEC), 0, output_field=_DEC),
        Coalesce(Subquery(servicios, output_field=_DEC), 0, output_field=_DEC),
    ).get()
    nuevos = {"subtotal": subtotal.quantize(_CENTAVO, ROUND_HALF_UP)}
    descuento = Decimal(documento.descuento_global or 0)
    if descuento < 0:
        raise ValidationError({"descuento_global": [MSJ_MONTO_NEGATIVO]})
    if descuento > nuevos["subtotal"]:
        raise ValidationError({"descuento_global": [MSJ_DESCUENTO_MAYOR_AL_SUBTOTAL]})
    otros_cargos = sum((Decimal(getattr(documento, campo) or 0) for campo in OTROS_CARGOS), Decimal("0"))
    base = (
        nuevos["subtotal"] - descuento + servicios + (documento.flete or 0) + (documento.seguros or 0)
        + otros_cargos
    )
    factor = Decimal("1") + Decimal(documento.iva or 0) / Decimal("100")
    nuevos["gran_total"] = (base * factor).quantize(_CENTAVO, ROUND_HALF_UP)
    if revisar_anticipo and (documento.anticipo or 0) > nuevos["gran_total"]:
        raise ValidationError({"anticipo": [MSJ_ANTICIPO_MAYOR_AL_TOTAL]})
    cambios = {campo: valor for campo, valor in nuevos.items() if getattr(documento, campo) != valor}
    if cambios:
        Modelo.objects.filter(pk=documento.pk).update(**cambios)
        for campo, valor in cambios.items():
            setattr(documento, campo, valor)
    return bool(cambios)

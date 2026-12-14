"""Regla única para cancelar una recepción antes de calidad (#1307, EC-926).

La usan ``POST recepciones/{id}/cancelar/`` (con bloqueos, dentro de su
transacción) y ``puede_cancelar`` del retrieve (sin bloqueos), para que el botón
del frontend y la acción no puedan divergir:

- Solo admin de la empresa o superusuario.
- Ya ``CANCELADA``: no.
- Antes de calidad: ``EN_CALIDAD`` (cualquier origen) o ``CERRADA`` si es de SM
  de OB/OR (``tipo_origen == "SM"``, se crea así), sin inspección ni movimiento
  de inventario.
- OP ``COMPLETADO``: no, salvo que la haya cerrado el onboarding (``cerrar_orden``)
  y ninguna recepción de la OP haya pasado por calidad (#1326): entonces la OP
  se reabre a ``REVISION``.
- Factura de proveedor sin cancelar (dada de baja o no): no, salvo la de
  maquila en Borrador, que la cancelación anula.
"""

from django.db.models import Exists, F, OuterRef, Q
from rest_framework.exceptions import ValidationError

from compras.models import CalidadInspeccion, Recepcion
from finanzas.models import FacturaProveedor
from inventarios.models import MovimientoInventario, MovimientoInventarioDetalle
from produccion.models import OrdenProduccion

# ``Recepcion.motivo_cancelacion`` (como ``Pedido.motivo_cancelacion``).
MOTIVO_CANCELACION_MAX = 500

# Anotaciones del retrieve (``anotar_bloqueos_cancelacion``): con ellas la regla
# no consulta; sin ellas (``cancelar/``, bajo sus bloqueos) consulta como siempre.
ANOT_INSPECCION = "cancelacion_tiene_inspeccion"
ANOT_MOVIMIENTO = "cancelacion_tiene_movimiento"
ANOT_FACTURA_VIVA = "cancelacion_tiene_factura_viva"
ANOT_OP_CON_CALIDAD = "cancelacion_op_con_calidad"


def _inspecciones_vivas(recepcion_ref):
    """Inspecciones que cuentan: la anulada (``calidad-inspecciones/{id}/revertir/``) no."""
    return CalidadInspeccion.objects.filter(recepcion=recepcion_ref).exclude(estado=CalidadInspeccion.ESTADO_ANULADA)


def _entradas_sin_reversa(recepcion_ref):
    """ENTRADAs de la recepción que siguen en el inventario (#1710).

    Cuenta cada ENTRADA que movió la existencia, salvo la de una inspección anulada:
    ``revertir/`` ya la sacó con su SALIDA (``CalidadInspeccion.movimiento_inventario``,
    EC-1040). Antes bastaba con que *alguna* inspección de la recepción estuviera anulada
    para descartar todos sus movimientos, también las entradas de otras inspecciones.

    No cuentan:
    - las de delta 0: tienen renglones y en todos ``cantidad_antes == cantidad_despues``
      (cancelar una devolución a proveedor no mueve la existencia). Un renglón sin la foto
      (``null``, entradas viejas) o una ENTRADA sin renglones sí cuentan: no se sabe si
      movió;
    - las SALIDAs (reversa de calidad, devolución): solo existen con una inspección, y la
      viva ya bloquea aparte (``_inspecciones_vivas``).
    """
    renglones = MovimientoInventarioDetalle.objects.filter(movimiento_inventario=OuterRef("pk"))
    movio_o_sin_foto = renglones.filter(
        Q(cantidad_antes__isnull=True) | Q(cantidad_despues__isnull=True) | ~Q(cantidad_antes=F("cantidad_despues"))
    )
    de_inspeccion_anulada = CalidadInspeccion.objects.filter(
        movimiento_inventario=OuterRef("pk"), estado=CalidadInspeccion.ESTADO_ANULADA,
    )
    return (
        MovimientoInventario.objects.filter(recepcion=recepcion_ref, tipo_movimiento="ENTRADA")
        .exclude(Exists(renglones) & ~Exists(movio_o_sin_foto))
        .exclude(Exists(de_inspeccion_anulada))
    )


def _recepciones_op_con_calidad(op_ref):
    """Recepciones vivas de la OP que ya pasaron por calidad o movieron inventario."""
    vivas = Recepcion.objects.filter(op=op_ref).exclude(estatus=Recepcion.EstatusRecepcion.CANCELADA)
    return vivas.filter(Exists(_inspecciones_vivas(OuterRef("pk"))) | Exists(_entradas_sin_reversa(OuterRef("pk"))))


def op_se_reabre(op, recepcion):
    """#1326: OP completada por ``cerrar_orden`` sin nada pasado por calidad: la
    cancelación la reabre en vez de bloquear."""
    if op is None or op.estatus_op != OrdenProduccion.EstatusOrdenProduccion.COMPLETADO or not op.cerrar_orden:
        return False
    return not _anotado_o(recepcion, ANOT_OP_CON_CALIDAD, _recepciones_op_con_calidad(op).exists)


def puede_cancelar_recepciones(user):
    """Paso 1 de la regla: quién puede cancelar."""
    return bool(user.is_superuser or getattr(user, "is_admin_empresa", False))


def _facturas_sin_cancelar(recepcion_ref):
    Factura = FacturaProveedor.FacturaProveedorStatus
    return FacturaProveedor.objects.filter(recepcion=recepcion_ref).exclude(estatus=Factura.CANCELADA)


def _bloquea(factura):
    """Una factura sin cancelar bloquea, salvo la de maquila en Borrador."""
    return not (factura.salida_maquila_id and factura.estatus == FacturaProveedor.FacturaProveedorStatus.BORRADOR)


def anotar_bloqueos_cancelacion(qs):
    """Los tres bloqueos que consultan la BD, como ``Exists`` en la misma consulta
    (FK indexadas a ``recepcion``). La factura viva sigue ``_bloquea``."""
    Factura = FacturaProveedor.FacturaProveedorStatus
    return qs.annotate(**{
        ANOT_INSPECCION: Exists(_inspecciones_vivas(OuterRef("pk"))),
        ANOT_MOVIMIENTO: Exists(_entradas_sin_reversa(OuterRef("pk"))),
        ANOT_OP_CON_CALIDAD: Exists(_recepciones_op_con_calidad(OuterRef("op_id"))),
        # NOT (de maquila AND Borrador), igual que ``_bloquea``.
        ANOT_FACTURA_VIVA: Exists(
            _facturas_sin_cancelar(OuterRef("pk")).exclude(salida_maquila__isnull=False, estatus=Factura.BORRADOR)
        ),
    })


def _anotado_o(recepcion, nombre, consulta):
    valor = getattr(recepcion, nombre, None)
    return consulta() if valor is None else valor


def validar_cancelacion_recepcion(recepcion, op=None, *, bloquear=False):
    """Estado de la recepción que impide cancelarla: lanza ``ValidationError``
    con la llave y el mensaje que responde ``cancelar/``.

    ``op`` es la OP de la recepción (la ya bloqueada en ``cancelar/``; si no se
    pasa se usa ``recepcion.op``). Regresa las facturas de proveedor sin
    cancelar (las de maquila en Borrador, que la cancelación anula); con
    ``bloquear`` se leen con ``select_for_update``. Consultas en el orden de la
    regla y solo si las anteriores no bloquearon.

    Si la recepción trae las anotaciones de ``anotar_bloqueos_cancelacion`` (el
    retrieve, nunca con ``bloquear``) se usan en vez de consultar; entonces no
    hay lista de facturas (regresa ``[]``) y el mensaje de la factura es genérico:
    solo cuenta si bloquea.
    """
    E = Recepcion.EstatusRecepcion
    if recepcion.estatus == E.CANCELADA:
        raise ValidationError({"estatus": "La recepción ya está cancelada."})
    antes_de_calidad = recepcion.estatus == E.EN_CALIDAD or (
        recepcion.tipo_origen == Recepcion.TipoOrigen.SALIDA_MAQUILA and recepcion.estatus == E.CERRADA
    )
    if (
        not antes_de_calidad
        or _anotado_o(recepcion, ANOT_INSPECCION, _inspecciones_vivas(recepcion).exists)
        or _anotado_o(recepcion, ANOT_MOVIMIENTO, _entradas_sin_reversa(recepcion).exists)
    ):
        raise ValidationError({"estatus": (
            "La recepción ya pasó por calidad y no puede cancelarse: lo aprobado ya es existencia."
        )})
    if op is None and recepcion.op_id:
        op = recepcion.op
    if (op is not None and op.estatus_op == OrdenProduccion.EstatusOrdenProduccion.COMPLETADO
            and not op_se_reabre(op, recepcion)):
        raise ValidationError({"op": f"La OP {op.folio_op} ya está completada y la recepción no puede cancelarse."})
    # Facturas sin cancelar, dadas de baja o no (como ``OrdenCompraViewSet.cancelar``).
    factura_viva = None if bloquear else getattr(recepcion, ANOT_FACTURA_VIVA, None)
    if factura_viva is not None:
        if factura_viva:
            raise ValidationError({"facturas_proveedores": (
                "La recepción tiene una factura de proveedor sin cancelar: cancélala primero en Finanzas."
            )})
        return []
    facturas_qs = _facturas_sin_cancelar(recepcion)
    if bloquear:
        facturas_qs = facturas_qs.select_for_update()
    facturas = list(facturas_qs.order_by("id"))
    for factura in facturas:
        if _bloquea(factura):
            raise ValidationError({"facturas_proveedores": (
                f"La factura de proveedor {factura.folio or factura.pk} de la recepción está "
                f"{factura.estatus.lower()}: cancélala primero en Finanzas."
            )})
    return facturas


def puede_cancelar_recepcion(user, recepcion):
    """``puede_cancelar`` del retrieve: la misma regla que ``cancelar/``, para
    ``user`` y en su empresa activa."""
    if not puede_cancelar_recepciones(user):
        return False
    empresa_id = getattr(user, "empresa_id", None)
    if not empresa_id or recepcion.empresa_id != empresa_id or not recepcion.activo:
        return False
    try:
        validar_cancelacion_recepcion(recepcion)
    except ValidationError:
        return False
    return True

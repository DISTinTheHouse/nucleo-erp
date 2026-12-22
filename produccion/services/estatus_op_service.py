"""Cambio de ``OrdenProduccion.estatus_op`` en un clic.

Concentra el mapa de transiciones, los requisitos que salen de la ruta crítica
y el registro en auditoría, para que la vista sea solo transporte.
"""
from nucleo.middleware import ip_auditoria
from django.db import transaction
from django.utils import timezone

from auditoria.models import AuditoriaEvento
from produccion.models import OrdenProduccion, OrdenProduccionRutaCritica

E = OrdenProduccion.EstatusOrdenProduccion

# Estatus de los que ya no se sale (el negocio ya cerró la OP).
TERMINALES = frozenset({E.COMPLETADO, E.CANCELADO})
# Todos los demás: la OP sigue viva, también Detenido (se reanuda).
ABIERTOS = tuple(estatus for estatus in E if estatus not in TERMINALES)

# Siguientes estatus permitidos desde cada uno. El flujo normal es
# Pendiente -> Preparación -> En producción -> Revisión -> Completado; Detenido
# y Cancelado se pueden alcanzar desde cualquier estatus abierto, y desde
# Detenido se reanuda en la etapa que corresponda.
TRANSICIONES = {
    E.PENDIENTE: (E.PREPARACION, E.DETENIDO, E.CANCELADO),
    E.PREPARACION: (E.BORDANDO, E.DETENIDO, E.CANCELADO),
    E.BORDANDO: (E.REVISION, E.PREPARACION, E.DETENIDO, E.CANCELADO),
    E.REVISION: (E.COMPLETADO, E.BORDANDO, E.DETENIDO, E.CANCELADO),
    E.DETENIDO: (E.PREPARACION, E.BORDANDO, E.REVISION, E.CANCELADO),
    E.COMPLETADO: (),
    E.CANCELADO: (),
}

# Estatus que obligan a explicar por qué (queda en auditoría).
REQUIEREN_MOTIVO = frozenset({E.DETENIDO, E.CANCELADO})

# Campos de la ruta crítica que el cliente captura en las etapas 2 a 5 (telas &
# avíos, trazo, corte y producción). Capturar alguno saca a la OP de Pendiente
# (EC-1130). No cuentan desarrollo de producto (``fecha_liberacion_paquete_tecnico``,
# ``estatus_paquete_tecnico``: fuera del flujo) ni las fechas que sella el servidor.
CAPTURE_FIELDS = (
    "existencia_tela", "sin_existencia_tela", "existencia_avios", "sin_existencia_avios",
    "fecha_real_surtido_telas", "fecha_real_surtido_avios", "corte_externo",
    "comentarios_telas_avios", "kit_completo", "fecha_embarque_materia_prima",
    "fecha_llegada_centro_confeccion",
    "fecha_trazo",
    "fecha_real_corte", "cantidad_real_corte",
    "corte_recibido",
)


def _has_value(value):
    """Un campo capturado no está vacío: un boolean en ``True``, un texto con algo
    más que espacios, y cualquier fecha o cantidad (``0`` es un valor)."""
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return bool(value.strip())
    return True


def captured_fields(before, ruta):
    """Campos de ``CAPTURE_FIELDS`` que terminaron con valor y distinto del de
    ``before`` (``{campo: valor previo}``). Limpiar o reenviar lo mismo no captura."""
    return [
        campo for campo in CAPTURE_FIELDS
        if _has_value(getattr(ruta, campo)) and getattr(ruta, campo) != before[campo]
    ]


def bloqueos_de_ruta_critica(destino, ruta):
    """Requisitos de la ruta crítica que faltan para entrar a ``destino``.

    Hoy solo "En producción" exige algo: telas & avíos con el kit completo.
    Desarrollo de producto (paquete técnico) ya no es requisito (EC-1130).
    ``ruta`` puede ser ``None`` (OP sin ruta capturada: no cumple nada).
    """
    if destino != E.BORDANDO:
        return []
    faltan = []
    if ruta is None or not ruta.kit_completo:
        faltan.append("Telas y avíos: falta marcar el kit completo.")
    return faltan


def puede_forzar(user):
    return bool(getattr(user, "is_superuser", False) or getattr(user, "is_admin_empresa", False))


def opciones(op, ruta, user):
    """Lista de destinos posibles para ``op`` (``ruta`` ya cargada o ``None``)."""
    puede = puede_forzar(user)
    resultado = []
    for destino in TRANSICIONES[E(op.estatus_op)]:
        bloqueos = bloqueos_de_ruta_critica(destino, ruta)
        resultado.append({
            "estatus_op": int(destino),
            "etiqueta": destino.label,
            "requiere_motivo": destino in REQUIEREN_MOTIVO,
            "permitido": not bloqueos,
            "bloqueos": bloqueos,
            "se_puede_forzar": bool(bloqueos) and puede,
        })
    return resultado


class EstatusOpError(Exception):
    """Cambio rechazado. ``codigo`` es el HTTP status; ``detalle`` el cuerpo."""

    def __init__(self, codigo, detalle):
        super().__init__(str(detalle))
        self.codigo = codigo
        self.detalle = detalle


def cambiar_estatus(op_id, visibles, user, destino, motivo="", forzar=False, request=None):
    """Aplica el cambio de forma atómica y deja el evento en auditoría.

    ``visibles`` es el queryset de OPs visibles para el usuario (alcance
    multi-tenant ya resuelto por la vista). Devuelve la OP actualizada.
    """
    try:
        destino = E(destino)
    except ValueError:
        raise EstatusOpError(400, {"estatus_op": "Estatus no válido."})

    if motivo is not None and not isinstance(motivo, str):
        raise EstatusOpError(400, {"motivo": "El motivo debe ser texto."})
    motivo = (motivo or "").strip()

    with transaction.atomic():
        # Bloqueo de fila: dos clics simultáneos no pueden aplicar dos
        # transiciones sobre el mismo estatus de partida.
        op = visibles.select_for_update().filter(pk=op_id).first()
        if op is None:
            raise EstatusOpError(404, {"msg": "Orden de producción no encontrada"})

        origen = E(op.estatus_op)
        if destino not in TRANSICIONES[origen]:
            raise EstatusOpError(409, {
                "msg": f"No se puede pasar de {origen.label} a {destino.label}.",
                "estatus_op": int(origen),
            })
        if destino in REQUIEREN_MOTIVO and not motivo:
            raise EstatusOpError(400, {"motivo": f"El motivo es obligatorio para pasar a {destino.label}."})

        ruta = OrdenProduccionRutaCritica.objects.filter(op_id=op.pk).first() if destino == E.BORDANDO else None
        bloqueos = bloqueos_de_ruta_critica(destino, ruta)
        forzado = False
        if bloqueos:
            if not (forzar and puede_forzar(user)):
                raise EstatusOpError(409, {
                    "msg": "Faltan requisitos de la ruta crítica.",
                    "bloqueos": bloqueos,
                    "se_puede_forzar": puede_forzar(user),
                })
            forzado = True

        if destino == E.CANCELADO:
            from rest_framework.exceptions import ValidationError
            from produccion.services.cancelacion_service import exigir_op_cancelable
            try:
                exigir_op_cancelable(op)
            except ValidationError as exc:
                raise EstatusOpError(400, exc.detail)

        ahora = timezone.now()
        op.estatus_op = int(destino)
        campos = ["estatus_op"]
        devuelto = []
        if destino == E.CANCELADO:
            from produccion.services.cancelacion_service import devolver_consumo_op, sellar
            campos += sellar(op, user, motivo)
        # El KPI de cumplimiento a tiempo mide por fecha_fin de las OPs
        # Completadas; sin esto una OP cerrada desde aquí quedaría "sin clasificar".
        if destino == E.COMPLETADO and op.fecha_fin is None:
            op.fecha_fin = ahora
            campos.append("fecha_fin")
        op.save(update_fields=campos)
        if destino == E.CANCELADO:
            # El material que consumió la OP regresa al almacén (mismo costo).
            devuelto = devolver_consumo_op(op, user, motivo, request)
            # La pre-orden convertida lo registra en su historial; se puede cancelar
            # (``pre-ordenes/{id}/cancelar/``) para que el pedido genere otra.
            from produccion.models import PreOrdenEvento, PreOrdenProduccion
            for pre in PreOrdenProduccion.objects.filter(op=op):
                PreOrdenEvento.objects.create(
                    pre_orden=pre, evento=PreOrdenEvento.Evento.OP_CANCELADA, usuario=user if getattr(user, "pk", None) else None,
                    descripcion=f"OP {op.folio_op}: {motivo}"[:500],
                )

        _record_status_change(op, origen, destino, user, request, {
            "motivo": motivo or None,
            "forzado": forzado,
            "bloqueos_omitidos": bloqueos if forzado else [],
            **({"material_devuelto": devuelto} if destino == E.CANCELADO else {}),
        })
    return op


def _record_status_change(op, origen, destino, user, request, extra):
    """El ``AuditoriaEvento`` de ``CAMBIO_ESTATUS``: el mismo para el cambio en un
    clic y para el automático de la ruta crítica."""
    ip = user_agent = None
    if request is not None:
        ip = ip_auditoria(request)
        user_agent = request.META.get("HTTP_USER_AGENT")
    AuditoriaEvento.objects.create(
        empresa_id=op.empresa_id,
        usuario=user if getattr(user, "pk", None) else None,
        modulo="produccion",
        accion="CAMBIO_ESTATUS",
        tabla="ordenes_produccion",
        id_registro=str(op.op_id),
        antes_json={"estatus_op": int(origen), "estatus": origen.label, "folio_op": op.folio_op},
        despues_json={
            "estatus_op": int(destino),
            "estatus": destino.label,
            "folio_op": op.folio_op,
            **extra,
        },
        ip=ip,
        user_agent=user_agent,
    )


def move_to_preparation_on_capture(op, ruta, user, campos, request=None):
    """Pendiente -> Preparación al capturar la ruta crítica (EC-1130).

    ``op`` ya viene bloqueada (``select_for_update``) y con su estatus leído
    después del candado; ``campos`` son los de ``captured_fields``. Solo sale de
    Pendiente y por ``TRANSICIONES``: cualquier otro estatus (Detenido,
    Preparación y siguientes) no se toca. Mismo ``op.save()`` (la bitácora) y el
    mismo evento de auditoría que ``cambiar_estatus``, con ``origen``.
    Devuelve si cambió."""
    origen = E(op.estatus_op)
    destino = E.PREPARACION
    if not campos or origen != E.PENDIENTE or destino not in TRANSICIONES[origen]:
        return False
    if bloqueos_de_ruta_critica(destino, ruta):
        return False
    op.estatus_op = int(destino)
    op.save(update_fields=["estatus_op"])
    _record_status_change(op, origen, destino, user, request, {
        "motivo": None,
        "forzado": False,
        "bloqueos_omitidos": [],
        "origen": "ruta_critica",
        "campos_capturados": list(campos),
    })
    return True

"""Rastreo de las guías de un despacho (EC-1120), independiente de la paquetería.

Bajo demanda con persistencia ligera: cada guía guarda su último rastreo
(``RastreoGuia``) y solo se vuelve a consultar cuando venció (``RASTREO_TTL_MINUTOS``).
El plan de DHL da 250 llamadas al día y una cada 5 s, y la API recibe una guía por
llamada, así que cada petición consulta **a lo más una** guía: la más atrasada. Las
demás salen con su último rastreo marcado ``vencido``. Una guía entregada no se vuelve
a consultar. Solo informativo: no toca el despacho ni llama a ``entregar``.
"""

from datetime import timedelta
from datetime import timezone as dt_timezone

from django.conf import settings
from django.db import transaction
from django.db.models.functions import Coalesce
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from wms.models import CuotaRastreo, Despacho, RastreoGuia

from .dhl import ClienteDHL
from .exceptions import GuiaNoEncontrada, RastreoError, RastreoNoConfigurado

Estatus = RastreoGuia.Estatus

# Paquetería -> cliente. Otra paquetería se agrega aquí sin tocar modelo ni endpoint.
CLIENTES = {Despacho.Paqueteria.DHL: ClienteDHL}

# Solo en la respuesta: la guía todavía no tiene ningún rastreo guardado.
SIN_CONSULTAR = "SIN_CONSULTAR"
ETIQUETAS = {**dict(Estatus.choices), SIN_CONSULTAR: "Sin consultar"}

# Términos de DHL: borrar los datos de rastreo 30 días después de la entrega.
DIAS_RETENCION_ENTREGADO = 30

MSG_PENDIENTE = "Se actualizará en una próxima consulta."
MSG_INTERVALO = "Se consultó la paquetería hace unos segundos; intenta de nuevo en un momento."
MSG_LIMITE_DIARIO = "Se alcanzó el límite diario de consultas a la paquetería; se muestra la última consulta guardada."
MSG_NO_CONFIGURADO_CON_DATOS = (
    "El rastreo de paquetería no está configurado; se muestra la última consulta guardada."
)
MSG_SNAPSHOT = " Se muestra la última consulta guardada."


def _ttl():
    return timedelta(minutes=int(settings.RASTREO_TTL_MINUTOS))


def guias_del_despacho(despacho):
    """``[(guia, caja_id, caja_numero)]``: las guías por caja o, sin ellas, ``Despacho.guia``."""
    filas = list(despacho.guias.select_related("caja").order_by("caja__numero", "id"))
    vistas, guias = set(), []
    for fila in filas:
        guia = (fila.guia or "").strip()
        if guia and guia not in vistas:
            vistas.add(guia)
            guias.append((guia, fila.caja_id, fila.caja.numero))
    if not filas:
        guia = (despacho.guia or "").strip()
        if guia:
            guias.append((guia, None, None))
    return guias


def necesita_consulta(snapshot, ahora):
    if snapshot is None:
        return True
    if snapshot.estatus == Estatus.ENTREGADO:
        return False
    return ahora - snapshot.consultado_en >= _ttl()


def purgables(qs, ahora):
    """Entregadas hace más de 30 días (por la fecha del estatus o, sin ella, la de la
    consulta) cuyos eventos siguen guardados."""
    return qs.annotate(fecha_purga=Coalesce("fecha_estatus", "consultado_en")).filter(
        estatus=Estatus.ENTREGADO, eventos_purgados_en__isnull=True,
        fecha_purga__lte=ahora - timedelta(days=DIAS_RETENCION_ENTREGADO),
    )


def purgar(qs, ahora):
    """Vacía eventos, descripción y ubicación; deja el estatus. Regresa cuántas purgó."""
    ids = list(purgables(qs, ahora).values_list("pk", flat=True))
    if not ids:
        return 0
    return RastreoGuia.objects.filter(pk__in=ids).update(
        eventos=[], descripcion="", ubicacion="", eventos_purgados_en=ahora,
    )


def reservar_llamada(cliente, ahora):
    """Aparta una llamada del plan. ``None`` si se puede llamar; si no, el mensaje.

    Fila por paquetería y día (UTC) bloqueada con ``select_for_update``: dos peticiones a
    la vez no rebasan el intervalo ni el tope diario. La reserva se confirma antes de
    llamar, así que una llamada fallida también cuenta (DHL también la cuenta).
    """
    fecha = ahora.astimezone(dt_timezone.utc).date()
    CuotaRastreo.objects.get_or_create(paqueteria=cliente.paqueteria, fecha=fecha)
    with transaction.atomic():
        cuota = CuotaRastreo.objects.select_for_update().get(paqueteria=cliente.paqueteria, fecha=fecha)
        if cuota.llamadas >= cliente.limite_diario:
            return MSG_LIMITE_DIARIO
        # La primera del día también respeta el intervalo con la última de ayer.
        ultima = cuota.ultima_llamada or (
            CuotaRastreo.objects.filter(paqueteria=cliente.paqueteria, fecha__lt=fecha)
            .order_by("-fecha").values_list("ultima_llamada", flat=True).first()
        )
        if ultima and (ahora - ultima).total_seconds() < cliente.intervalo_segundos:
            return MSG_INTERVALO
        cuota.llamadas += 1
        cuota.ultima_llamada = ahora
        cuota.save(update_fields=["llamadas", "ultima_llamada"])
    return None


def _guardar(despacho, guia, cliente, ahora, resultado=None):
    campos = {"paqueteria": cliente.paqueteria, "consultado_en": ahora, "eventos_purgados_en": None}
    if resultado is None:
        campos.update(estatus=Estatus.NO_ENCONTRADA, codigo_paqueteria="", descripcion="", ubicacion="",
                      fecha_estatus=None, eventos=[], idioma="")
    else:
        campos.update(
            estatus=resultado.estatus, codigo_paqueteria=resultado.codigo[:40], descripcion=resultado.descripcion,
            ubicacion=resultado.ubicacion[:200], fecha_estatus=resultado.fecha,
            eventos=[e.a_dict() for e in resultado.eventos], idioma=resultado.idioma[:10],
        )
    snapshot, _ = RastreoGuia.objects.update_or_create(despacho=despacho, guia=guia, defaults=campos)
    return snapshot


def validar_rastreable(despacho):
    if despacho.tipo_envio != Despacho.TipoEnvio.PAQUETERIA or despacho.paqueteria not in CLIENTES:
        raise ValidationError({"detail": "El rastreo solo está disponible para envíos por paquetería DHL."})
    if despacho.estado == Despacho.Estado.CANCELADO:
        raise ValidationError({"detail": "El envío está cancelado; no se rastrea."})


def rastrear_despacho(despacho, ahora=None):
    """Respuesta de ``GET despachos/{id}/rastreo/``. Levanta ``ValidationError`` si el
    despacho no se rastrea y ``RastreoError`` si no hay nada que mostrar."""
    validar_rastreable(despacho)
    guias = guias_del_despacho(despacho)
    if not guias:
        raise ValidationError({"detail": "El envío no tiene guía capturada."})
    ahora = ahora or timezone.now()
    cliente = CLIENTES[despacho.paqueteria]()

    rastreos = RastreoGuia.objects.filter(despacho=despacho)
    purgar(rastreos, ahora)
    snapshots = {s.guia: s for s in rastreos.filter(guia__in=[g for g, _, _ in guias])}
    pendientes = [g for g, _, _ in guias if necesita_consulta(snapshots.get(g), ahora)]

    mensaje = None
    if pendientes:
        if not cliente.configurado():
            if not snapshots:
                raise RastreoNoConfigurado()
            mensaje = MSG_NO_CONFIGURADO_CON_DATOS
        else:
            # Primero las que nunca se consultaron, luego la consulta más antigua.
            guia = min(pendientes, key=lambda g: (g in snapshots, snapshots[g].consultado_en if g in snapshots else ahora))
            mensaje = reservar_llamada(cliente, ahora)
            if mensaje is None:
                try:
                    snapshots[guia] = _guardar(despacho, guia, cliente, ahora, cliente.consultar(guia))
                except GuiaNoEncontrada:
                    snapshots[guia] = _guardar(despacho, guia, cliente, ahora)
                except RastreoError as exc:
                    if not snapshots:
                        raise
                    mensaje = exc.message + MSG_SNAPSHOT
            if mensaje is None and len(pendientes) > 1:
                mensaje = "Hay guías pendientes de actualizar. " + MSG_PENDIENTE

    return {
        "despacho": despacho.pk,
        "paqueteria": despacho.paqueteria,
        "atribucion": cliente.atribucion,
        "mensaje": mensaje,
        "guias": [_guia_respuesta(g, caja, numero, snapshots.get(g), cliente, ahora) for g, caja, numero in guias],
    }


def _guia_respuesta(guia, caja, caja_numero, snapshot, cliente, ahora):
    vencido = necesita_consulta(snapshot, ahora)
    if snapshot is None:
        return {
            "guia": guia, "caja": caja, "caja_numero": caja_numero, "paqueteria": cliente.paqueteria,
            "estatus": SIN_CONSULTAR, "estatus_display": ETIQUETAS[SIN_CONSULTAR], "codigo_paqueteria": "",
            "descripcion": "", "ultimo_evento": None, "eventos": [], "consultado_en": None,
            "vencido": True, "mensaje": MSG_PENDIENTE,
        }
    ultimo = None
    if snapshot.fecha_estatus or snapshot.descripcion:
        ultimo = {
            "fecha": snapshot.fecha_estatus.isoformat() if snapshot.fecha_estatus else None,
            "estatus": snapshot.estatus, "codigo": snapshot.codigo_paqueteria,
            "descripcion": snapshot.descripcion, "ubicacion": snapshot.ubicacion,
        }
    mensaje = None
    if snapshot.estatus == Estatus.NO_ENCONTRADA:
        mensaje = "La paquetería todavía no reconoce esta guía; revisa que esté bien capturada."
    elif snapshot.eventos_purgados_en:
        mensaje = "El historial se borró 30 días después de la entrega, como piden los términos de la paquetería."
    elif vencido:
        mensaje = MSG_PENDIENTE
    return {
        "guia": guia, "caja": caja, "caja_numero": caja_numero, "paqueteria": snapshot.paqueteria,
        "estatus": snapshot.estatus, "estatus_display": ETIQUETAS.get(snapshot.estatus, snapshot.estatus),
        "codigo_paqueteria": snapshot.codigo_paqueteria, "descripcion": snapshot.descripcion,
        "ultimo_evento": ultimo, "eventos": snapshot.eventos or [],
        "consultado_en": snapshot.consultado_en.isoformat(), "vencido": vencido, "mensaje": mensaje,
    }

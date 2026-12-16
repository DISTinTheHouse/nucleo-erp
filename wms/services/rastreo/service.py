"""Rastreo de las guías de un despacho (EC-1120), independiente de la paquetería.

Bajo demanda con persistencia ligera: cada guía guarda su último rastreo
(``RastreoGuia``) y solo se vuelve a consultar cuando venció (``RASTREO_TTL_MINUTOS``).
El plan de DHL da 250 llamadas al día y una cada 5 s, y la API recibe una guía por
llamada, así que cada petición consulta **a lo más una** guía: la más atrasada. Las
demás salen con su último rastreo marcado ``vencido``. Una guía entregada no se vuelve
a consultar. Solo informativo: no toca el despacho ni llama a ``entregar``.

Fallas: la de una guía (timeout, 5xx, 400) la deja en espera
``RASTREO_REINTENTO_MINUTOS`` y la siguiente petición consulta otra; la que afecta a
todas (429, credencial rechazada) pausa la paquetería en ``CuotaRastreo``.
"""

from datetime import timedelta
from datetime import timezone as dt_timezone

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from wms.models import CuotaRastreo, Despacho, RastreoGuia

from .dhl import ClienteDHL
from .exceptions import GuiaNoEncontrada, RastreoError, RastreoNoConfigurado

Estatus = RastreoGuia.Estatus

# Paquetería -> cliente. Otra paquetería se agrega aquí sin tocar modelo ni endpoint.
CLIENTES = {Despacho.Paqueteria.DHL: ClienteDHL}

SIN_CONSULTAR = Estatus.SIN_CONSULTAR
ETIQUETAS = dict(Estatus.choices)

# Términos de DHL: borrar los datos de rastreo 30 días después de la entrega.
DIAS_RETENCION_ENTREGADO = 30

# Errores que afectan a todas las guías -> setting con los minutos de pausa global.
PAUSAS = {
    "RASTREO_LIMITE": "RASTREO_PAUSA_LIMITE_MINUTOS",
    "RASTREO_CREDENCIAL": "RASTREO_PAUSA_CREDENCIAL_MINUTOS",
}

MSG_PENDIENTE = "Se actualizará en una próxima consulta."
MSG_INTERVALO = "Se consultó la paquetería hace unos segundos; intenta de nuevo en un momento."
MSG_LIMITE_DIARIO = "Se alcanzó el límite diario de consultas a la paquetería; se muestra la última consulta guardada."
MSG_NO_CONFIGURADO_CON_DATOS = (
    "El rastreo de paquetería no está configurado; se muestra la última consulta guardada."
)
MSG_EN_ESPERA = "Las guías pendientes fallaron hace poco; se reintentarán más tarde."
MSG_SNAPSHOT = " Se muestra la última consulta guardada."
MSG_YA_NO_DEVUELVE = "DHL ya no devuelve esta guía; se muestra el último rastreo guardado."


def _minutos(nombre):
    return timedelta(minutes=int(getattr(settings, nombre)))


def _hora(fecha):
    return timezone.localtime(fecha).strftime("%H:%M")


def _fecha_cuota(ahora):
    return ahora.astimezone(dt_timezone.utc).date()


def guias_del_despacho(despacho):
    """``[(guia, [(caja_id, caja_numero), ...])]``: una entrada por guía distinta (la que
    se repite en varias cajas se consulta y guarda una vez), en orden de caja, y al
    final ``Despacho.guia`` (sin caja) si no es ninguna de las de caja."""
    guias = {}
    for fila in despacho.guias.select_related("caja").order_by("caja__numero", "id"):
        guia = (fila.guia or "").strip()
        if guia:
            guias.setdefault(guia, []).append((fila.caja_id, fila.caja.numero))
    general = (despacho.guia or "").strip()
    if general and general not in guias:
        guias[general] = []
    return list(guias.items())


def tiene_datos(snapshot):
    return snapshot is not None and snapshot.estatus != SIN_CONSULTAR


def necesita_consulta(snapshot, ahora):
    if not tiene_datos(snapshot):
        return True
    if snapshot.estatus == Estatus.ENTREGADO:
        return False
    return ahora - snapshot.consultado_en >= _minutos("RASTREO_TTL_MINUTOS")


def en_espera(snapshot, ahora):
    return snapshot is not None and snapshot.reintentar_desde is not None and snapshot.reintentar_desde > ahora


def purgables(qs, ahora):
    """Entregadas hace más de 30 días (por la fecha del estatus o, sin ella, la de la
    consulta) cuyos eventos siguen guardados. Usa el índice parcial ``rastreo_guia_por_purgar``."""
    limite = ahora - timedelta(days=DIAS_RETENCION_ENTREGADO)
    return qs.filter(
        Q(fecha_estatus__lte=limite) | Q(fecha_estatus__isnull=True, consultado_en__lte=limite),
        estatus=Estatus.ENTREGADO, eventos_purgados_en__isnull=True,
    )


def fuera_de_retencion(snapshot, ahora):
    """Lo mismo que ``purgables`` para un snapshot ya leído: entregado hace más de 30 días
    y sin purgar todavía. Se oculta al leer, sin escribir."""
    if snapshot.estatus != Estatus.ENTREGADO or snapshot.eventos_purgados_en is not None:
        return False
    referencia = snapshot.fecha_estatus or snapshot.consultado_en
    return referencia is not None and referencia <= ahora - timedelta(days=DIAS_RETENCION_ENTREGADO)


def purgar(qs, ahora):
    """Vacía eventos, descripción y ubicación; deja el estatus. Un solo UPDATE."""
    return purgables(qs, ahora).update(eventos=[], descripcion="", ubicacion="", eventos_purgados_en=ahora)


def reservar_llamada(cliente, ahora):
    """Aparta una llamada del plan. ``None`` si se puede llamar; si no, el ``RastreoError``
    de lo que lo impide (su ``message`` es el aviso): ``RASTREO_LIMITE`` por intervalo,
    tope diario o pausa por 429, y el código guardado de la pausa (``RASTREO_CREDENCIAL``).

    Atómico: la fila de la paquetería y el día (UTC) se bloquea con
    ``select_for_update`` antes de leer pausa, tope e intervalo, y se escribe en la misma
    transacción; una petición concurrente espera el bloqueo y lee lo ya escrito. La
    reserva se confirma antes de llamar: una llamada fallida también cuenta.
    """
    fecha = _fecha_cuota(ahora)
    CuotaRastreo.objects.get_or_create(paqueteria=cliente.paqueteria, fecha=fecha)
    with transaction.atomic():
        cuota = CuotaRastreo.objects.select_for_update().get(paqueteria=cliente.paqueteria, fecha=fecha)
        # La primera del día respeta la pausa y el intervalo que dejó la de ayer.
        previa = {}
        if cuota.ultima_llamada is None or cuota.pausado_hasta is None:
            previa = (
                CuotaRastreo.objects.filter(paqueteria=cliente.paqueteria, fecha__lt=fecha).order_by("-fecha")
                .values("ultima_llamada", "pausado_hasta", "pausa_motivo", "pausa_codigo").first()
            ) or {}
        pausa, motivo, codigo = cuota.pausado_hasta, cuota.pausa_motivo, cuota.pausa_codigo
        if pausa is None:
            pausa, motivo, codigo = (
                previa.get("pausado_hasta"), previa.get("pausa_motivo", ""), previa.get("pausa_codigo", ""),
            )
        if pausa and pausa > ahora:
            return RastreoError(
                f"{motivo} Las consultas a la paquetería están en pausa hasta las {_hora(pausa)}.".strip(),
                code=codigo or "RASTREO_LIMITE",
            )
        if cuota.llamadas >= cliente.limite_diario:
            return RastreoError(MSG_LIMITE_DIARIO, code="RASTREO_LIMITE")
        ultima = cuota.ultima_llamada or previa.get("ultima_llamada")
        if ultima and (ahora - ultima).total_seconds() < cliente.intervalo_segundos:
            return RastreoError(MSG_INTERVALO, code="RASTREO_LIMITE")
        cuota.llamadas += 1
        cuota.ultima_llamada = ahora
        cuota.save(update_fields=["llamadas", "ultima_llamada"])
    return None


def pausar(cliente, ahora, exc):
    CuotaRastreo.objects.filter(paqueteria=cliente.paqueteria, fecha=_fecha_cuota(ahora)).update(
        pausado_hasta=ahora + _minutos(PAUSAS[exc.code]), pausa_motivo=exc.message[:300], pausa_codigo=exc.code,
    )


def _guardar(despacho, guia, cliente, ahora, resultado):
    snapshot, _ = RastreoGuia.objects.update_or_create(despacho=despacho, guia=guia, defaults={
        "paqueteria": cliente.paqueteria, "consultado_en": ahora, "eventos_purgados_en": None,
        "reintentar_desde": None, "ultimo_error": "",
        "estatus": resultado.estatus, "codigo_paqueteria": resultado.codigo[:40],
        "descripcion": resultado.descripcion, "ubicacion": resultado.ubicacion[:200],
        "fecha_estatus": resultado.fecha, "eventos": [e.a_dict() for e in resultado.eventos],
        "idioma": resultado.idioma[:10],
    })
    return snapshot


def _guardar_no_encontrada(despacho, guia, cliente, ahora, previo):
    """Con rastreo previo, DHL dejó de devolver la guía: se conserva lo guardado y se
    avisa. ``NO_ENCONTRADA`` solo cuando no había datos."""
    if tiene_datos(previo) and previo.estatus != Estatus.NO_ENCONTRADA:
        previo.consultado_en = ahora
        previo.reintentar_desde = None
        previo.ultimo_error = MSG_YA_NO_DEVUELVE
        previo.save(update_fields=["consultado_en", "reintentar_desde", "ultimo_error", "updated_at"])
        return previo
    snapshot, _ = RastreoGuia.objects.update_or_create(despacho=despacho, guia=guia, defaults={
        "paqueteria": cliente.paqueteria, "consultado_en": ahora, "eventos_purgados_en": None,
        "reintentar_desde": None, "ultimo_error": "", "estatus": Estatus.NO_ENCONTRADA,
        "codigo_paqueteria": "", "descripcion": "", "ubicacion": "", "fecha_estatus": None,
        "eventos": [], "idioma": "",
    })
    return snapshot


def _registrar_fallo(despacho, guia, cliente, ahora, previo, exc):
    """Falla de esta guía: se conserva su rastreo y espera antes de reintentarla."""
    reintento = ahora + _minutos("RASTREO_REINTENTO_MINUTOS")
    if previo is not None:
        previo.reintentar_desde = reintento
        previo.ultimo_error = exc.message[:300]
        previo.save(update_fields=["reintentar_desde", "ultimo_error", "updated_at"])
        return previo
    snapshot, _ = RastreoGuia.objects.update_or_create(despacho=despacho, guia=guia, defaults={
        "paqueteria": cliente.paqueteria, "estatus": SIN_CONSULTAR, "consultado_en": ahora,
        "reintentar_desde": reintento, "ultimo_error": exc.message[:300],
    })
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

    snapshots = {
        s.guia: s for s in RastreoGuia.objects.filter(despacho=despacho, guia__in=[g for g, _ in guias])
    }
    pendientes = [g for g, _ in guias if necesita_consulta(snapshots.get(g), ahora)]
    candidatas = [g for g in pendientes if not en_espera(snapshots.get(g), ahora)]

    def hay_datos():
        return any(tiene_datos(s) for s in snapshots.values())

    mensaje = None
    if pendientes:
        if not cliente.configurado():
            if not hay_datos():
                raise RastreoNoConfigurado()
            mensaje = MSG_NO_CONFIGURADO_CON_DATOS
        elif not candidatas:
            mensaje = MSG_EN_ESPERA
        else:
            # Primero las que no tienen datos, luego la consulta más antigua.
            guia = min(candidatas, key=lambda g: (
                tiene_datos(snapshots.get(g)), snapshots[g].consultado_en if g in snapshots else ahora,
            ))
            bloqueo = reservar_llamada(cliente, ahora)
            if bloqueo is not None:
                # Sin nada guardado que mostrar, el mismo error que la causa (contrato:
                # 503/502 solo cuando no hay rastreo guardado).
                if not hay_datos():
                    raise bloqueo
                mensaje = bloqueo.message
            else:
                # Sin programador de tareas: solo las peticiones que llaman a la paquetería
                # (a lo más el tope diario) purgan en bloque; al leer, lo vencido se oculta.
                purgar(RastreoGuia.objects.all(), ahora)
                previo = snapshots.get(guia)
                try:
                    snapshots[guia] = _guardar(despacho, guia, cliente, ahora, cliente.consultar(guia))
                except GuiaNoEncontrada:
                    snapshots[guia] = _guardar_no_encontrada(despacho, guia, cliente, ahora, previo)
                except RastreoError as exc:
                    if exc.code in PAUSAS:
                        pausar(cliente, ahora, exc)
                    else:
                        snapshots[guia] = _registrar_fallo(despacho, guia, cliente, ahora, previo, exc)
                    if not hay_datos():
                        raise
                    mensaje = exc.message + MSG_SNAPSHOT
            if mensaje is None and len(pendientes) > 1:
                mensaje = "Hay guías pendientes de actualizar. " + MSG_PENDIENTE

    return {
        "despacho": despacho.pk,
        "paqueteria": despacho.paqueteria,
        "atribucion": cliente.atribucion,
        "mensaje": mensaje,
        "guias": [_guia_respuesta(g, cajas, snapshots.get(g), cliente, ahora) for g, cajas in guias],
    }


def _mensaje_error(snapshot, ahora):
    texto = snapshot.ultimo_error
    if en_espera(snapshot, ahora):
        texto = f"{texto} Se reintentará después de las {_hora(snapshot.reintentar_desde)}."
    return texto


def _guia_respuesta(guia, cajas, snapshot, cliente, ahora):
    base = {
        "guia": guia,
        # ``caja``/``caja_numero``: la primera caja; ``cajas``: todas las que comparten la guía.
        "caja": cajas[0][0] if cajas else None,
        "caja_numero": cajas[0][1] if cajas else None,
        "cajas": [{"caja": caja, "caja_numero": numero} for caja, numero in cajas],
    }
    if not tiene_datos(snapshot):
        return {
            **base, "paqueteria": cliente.paqueteria, "estatus": SIN_CONSULTAR,
            "estatus_display": ETIQUETAS[SIN_CONSULTAR], "codigo_paqueteria": "", "descripcion": "",
            "ultimo_evento": None, "eventos": [], "consultado_en": None, "vencido": True,
            "mensaje": _mensaje_error(snapshot, ahora) if snapshot and snapshot.ultimo_error else MSG_PENDIENTE,
        }
    vencido = necesita_consulta(snapshot, ahora)
    # Términos de DHL: lo entregado hace más de 30 días no se muestra, aunque la purga en
    # bloque todavía no lo haya borrado.
    purgado = bool(snapshot.eventos_purgados_en) or fuera_de_retencion(snapshot, ahora)
    descripcion = "" if purgado else snapshot.descripcion
    ultimo = None
    if snapshot.fecha_estatus or descripcion:
        ultimo = {
            "fecha": snapshot.fecha_estatus.isoformat() if snapshot.fecha_estatus else None,
            "estatus": snapshot.estatus, "codigo": snapshot.codigo_paqueteria,
            "descripcion": descripcion, "ubicacion": "" if purgado else snapshot.ubicacion,
        }
    mensaje = None
    if snapshot.estatus == Estatus.NO_ENCONTRADA:
        mensaje = "La paquetería todavía no reconoce esta guía; revisa que esté bien capturada."
    elif purgado:
        mensaje = "El historial se borró 30 días después de la entrega, como piden los términos de la paquetería."
    elif snapshot.ultimo_error:
        mensaje = _mensaje_error(snapshot, ahora)
    elif vencido:
        mensaje = MSG_PENDIENTE
    return {
        **base, "paqueteria": snapshot.paqueteria,
        "estatus": snapshot.estatus, "estatus_display": ETIQUETAS.get(snapshot.estatus, snapshot.estatus),
        "codigo_paqueteria": snapshot.codigo_paqueteria, "descripcion": descripcion,
        "ultimo_evento": ultimo, "eventos": [] if purgado else (snapshot.eventos or []),
        "consultado_en": snapshot.consultado_en.isoformat(), "vencido": vencido, "mensaje": mensaje,
    }

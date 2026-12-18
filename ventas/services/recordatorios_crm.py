"""Recordatorios del CRM como notificaciones (EC-1133).

Al llegar su fecha, el vendedor dueño de la oportunidad recibe una ``Notificacion``
(la campana que ya usa el frontend) por:

- cada seguimiento pendiente (``OportunidadSeguimiento.fecha_recordatorio``), y
- el ``proximo_contacto`` de cada oportunidad.

Sin cron: Vercel es serverless. Se generan al consultar la campana
(``notificaciones/`` y ``sin-leer/count/``), a lo más una vez por minuto por
usuario (``CADA_SEGUNDOS``). Si no hay nada que avisar cuesta una consulta
(dos ``EXISTS`` con índice). Cada fecha se avisa una sola vez: se guarda en
``recordatorio_notificado`` / ``proximo_contacto_notificado``. Si la fecha cambia,
deja de coincidir y se vuelve a avisar cuando llegue.

Dueño = ``Oportunidad.vendedor``; sin vendedor, el autor del seguimiento. Solo la
empresa activa del usuario, oportunidades activas y no Perdidas; los seguimientos
completados no avisan.
"""

import logging

from django.core.cache import cache
from django.db import transaction
from django.db.models import Exists, F, Q
from django.utils import timezone

from notificaciones.models import Notificacion
from ventas.models import Oportunidad, OportunidadSeguimiento

logger = logging.getLogger(__name__)

MODULO = "ventas"
TIPO = "crm_recordatorio"
TIPO_RESUMEN = "crm_recordatorios"
# Más avisos que esto en una sola pasada (p. ej. lo vencido del primer día) van en
# una sola notificación de resumen, para no inundar la campana.
LIMITE_INDIVIDUALES = 10
CADA_SEGUNDOS = 60
TEXTO_MAXIMO = 300


def _clave_cache(user):
    return f"crm_recordatorios:{user.pk}"


def _no_avisado(campo_avisado, campo_fecha):
    return Q(**{f"{campo_avisado}__isnull": True}) | ~Q(**{campo_avisado: F(campo_fecha)})


def _seguimientos(user, hoy):
    dueno = Q(oportunidad__vendedor=user) | Q(oportunidad__vendedor__isnull=True, vendedor=user)
    return (
        OportunidadSeguimiento.objects.filter(
            dueno,
            oportunidad__empresa_id=user.empresa_id,
            oportunidad__activo=True,
            completado=False,
            fecha_recordatorio__lte=hoy,
        )
        .exclude(oportunidad__etapa=Oportunidad.Etapa.PERDIDA)
        .filter(_no_avisado("recordatorio_notificado", "fecha_recordatorio"))
    )


def _contactos(user, hoy):
    return (
        Oportunidad.objects.filter(
            empresa_id=user.empresa_id, vendedor=user, activo=True, proximo_contacto__lte=hoy,
        )
        .exclude(etapa=Oportunidad.Etapa.PERDIDA)
        .filter(_no_avisado("proximo_contacto_notificado", "proximo_contacto"))
    )


def _nombre(oportunidad):
    return (oportunidad.titulo or "").strip() or (oportunidad.nombre_contacto or "").strip() or f"Oportunidad #{oportunidad.pk}"


def _cuando(fecha, hoy):
    return "Para hoy." if fecha >= hoy else f"Vencido desde el {fecha:%d/%m/%Y}."


def _recortar(texto):
    texto = (texto or "").strip()
    return texto if len(texto) <= TEXTO_MAXIMO else texto[: TEXTO_MAXIMO - 1] + "…"


def _aviso_seguimiento(s, hoy):
    return {
        "titulo": f"Recordatorio: {s.tipo} · {_nombre(s.oportunidad)}"[:200],
        "mensaje": f"{_cuando(s.fecha_recordatorio, hoy)} {_recortar(s.detalle)}".strip(),
        "data": {
            "origen": "seguimiento", "oportunidad_id": s.oportunidad_id, "seguimiento_id": s.pk,
            "tipo_seguimiento": s.tipo, "fecha": s.fecha_recordatorio.isoformat(),
            "vencido": s.fecha_recordatorio < hoy,
        },
    }


def _aviso_contacto(o, hoy):
    return {
        "titulo": f"Próximo contacto · {_nombre(o)}"[:200],
        "mensaje": f"{_cuando(o.proximo_contacto, hoy)} Contacta a {_nombre(o)}"
        + (f" ({o.nombre_contacto.strip()})" if (o.nombre_contacto or "").strip() and o.titulo else "") + ".",
        "data": {
            "origen": "oportunidad", "oportunidad_id": o.pk, "seguimiento_id": None,
            "tipo_seguimiento": None, "fecha": o.proximo_contacto.isoformat(),
            "vencido": o.proximo_contacto < hoy,
        },
    }


def generar(user, forzar=False):
    """Crea las notificaciones de recordatorio que ya tocan a ``user``. Devuelve
    cuántas creó. Sin ``forzar`` revisa a lo más una vez cada ``CADA_SEGUNDOS``."""
    if not getattr(user, "is_authenticated", False) or not getattr(user, "empresa_id", None):
        return 0
    if not forzar and not cache.add(_clave_cache(user), 1, CADA_SEGUNDOS):
        return 0
    hoy = timezone.localdate()
    seguimientos, contactos = _seguimientos(user, hoy), _contactos(user, hoy)
    # Una consulta cuando no hay nada que avisar (lo normal).
    pendiente = type(user).objects.filter(pk=user.pk).values_list(
        Exists(seguimientos), Exists(contactos),
    ).first()
    if not pendiente or not any(pendiente):
        return 0
    with transaction.atomic():
        # ``skip_locked``: si otra petición (otra pestaña) ya los tomó, aquí no se
        # repiten; al confirmar ella, dejan de cumplir el filtro.
        segs = list(
            seguimientos.select_related("oportunidad").select_for_update(skip_locked=True, of=("self",))
            .order_by("fecha_recordatorio", "id")
        ) if pendiente[0] else []
        ops = list(
            contactos.select_for_update(skip_locked=True).order_by("proximo_contacto", "id")
        ) if pendiente[1] else []
        avisos = [_aviso_seguimiento(s, hoy) for s in segs] + [_aviso_contacto(o, hoy) for o in ops]
        if not avisos:
            return 0
        if len(avisos) > LIMITE_INDIVIDUALES:
            vencidos = sum(1 for a in avisos if a["data"]["vencido"])
            avisos = [{
                "titulo": f"Tienes {len(avisos)} recordatorios del CRM",
                "mensaje": f"{len(avisos) - vencidos} para hoy y {vencidos} vencidos. Revísalos en tu agenda.",
                "data": {
                    "origen": "resumen", "total": len(avisos), "vencidos": vencidos,
                    "seguimiento_ids": [s.pk for s in segs], "oportunidad_ids": [o.pk for o in ops],
                },
                "tipo": TIPO_RESUMEN,
            }]
        Notificacion.objects.bulk_create([
            Notificacion(
                empresa_id=user.empresa_id, usuario_id=user.pk, titulo=a["titulo"], mensaje=a["mensaje"],
                modulo=MODULO, tipo=a.get("tipo", TIPO), data=a["data"],
            )
            for a in avisos
        ])
        # ``update()``: sin historial ni bitácora por una marca interna.
        if segs:
            OportunidadSeguimiento.objects.filter(pk__in=[s.pk for s in segs]).update(
                recordatorio_notificado=F("fecha_recordatorio"))
        if ops:
            Oportunidad.objects.filter(pk__in=[o.pk for o in ops]).update(
                proximo_contacto_notificado=F("proximo_contacto"))
    return len(avisos)


def generar_sin_fallar(user):
    """Para la campana: un error aquí no debe tumbar el contador ni la lista."""
    try:
        return generar(user)
    except Exception:  # noqa: BLE001 - se registra y la campana sigue
        logger.exception("No se pudieron generar los recordatorios del CRM", extra={"usuario_id": user.pk})
        return 0

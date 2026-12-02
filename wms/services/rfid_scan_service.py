"""Recepción de lecturas del lector RFID (webhook del FX) y token por lector."""

import base64
import binascii
import json
import logging
import math

from datetime import timedelta

from django.core.cache import cache
from django.db import connection, transaction
from django.db.models import F, Q, Subquery
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django.utils import timezone

from wms.models import (
    EtiquetaRFIDDetalle,
    LectorRFID,
    RfidLecturaUltima,
    RfidScan,
    hash_token_lector,
)

logger = logging.getLogger(__name__)


def normalizar_epc(raw):
    """EPC en hex mayúsculas sin separadores (mismo formato que ``EtiquetaRFIDDetalle``)."""
    return (
        (raw or "").strip().replace(" ", "").replace(":", "").replace("-", "").upper()
    )


def variantes_epc(epc):
    """Formas en que el lector puede reportar un EPC de 96 bits que imprimimos.

    El FX puede mandar el banco con relleno a 128 bits o sin ceros a la
    izquierda; nuestras etiquetas siempre son 24 hex.
    """
    base = normalizar_epc(epc)
    if not base:
        return set()
    out = {base, base.lstrip("0"), base.rstrip("0"), base.strip("0")}
    if len(base) > 24:
        out |= {base[:24], base[-24:]}
    elif len(base) < 24:
        out |= {base.rjust(24, "0"), base.ljust(24, "0")}
    return {v for v in out if len(v) >= 8}


def formas_equivalentes_epc(epc):
    """``variantes_epc`` más el propio EPC y, de cada forma de 24 hex, su relleno a
    128 bits: así la relación es simétrica (``X`` encuentra ``X00000000`` y al
    revés). Para deduplicar la misma pieza leída en formas distintas (EC-982)."""
    base = normalizar_epc(epc)
    formas = variantes_epc(base) | ({base} if base else set())
    de_24 = [f for f in formas if len(f) == 24]
    return formas | {f.ljust(32, "0") for f in de_24} | {f.rjust(32, "0") for f in de_24}


def etiquetas_por_epc(epcs, empresa_id=None, con_producto=False):
    """``{epc_leido: EtiquetaRFIDDetalle}`` en una sola consulta.

    Con ``empresa_id`` (lector con token) solo busca en esa empresa. Sin ella
    (``/api/receive-scan/``) busca en todas: el EPC es único global. Cada
    detalle trae ``empresa_id_`` de su impresión. ``con_producto`` trae además
    la impresión con su producto y variante en la misma consulta (encuadre
    RFID de recepción, EC-982).
    """
    variantes = {epc: variantes_epc(epc) for epc in epcs}
    todas = set().union(*variantes.values()) if variantes else set()
    if not todas:
        return {}
    qs = EtiquetaRFIDDetalle.objects.filter(epc__in=todas)
    if empresa_id:
        qs = qs.filter(impresion__empresa_id=empresa_id)
    qs = qs.annotate(empresa_id_=F("impresion__empresa_id"))
    if con_producto:
        qs = qs.select_related("impresion__producto", "impresion__producto_variante__producto")
    else:
        qs = qs.only("id", "epc", "estado", "leida_at")
    por_variante = {d.epc: d for d in qs}
    out = {}
    for epc, vs in variantes.items():
        # Exacto primero; luego cualquier variante.
        detalle = por_variante.get(normalizar_epc(epc)) or next(
            (por_variante[v] for v in sorted(vs) if v in por_variante), None
        )
        if detalle is not None:
            out[epc] = detalle
    return out


def marcar_leidas(detalle_ids, cuando=None):
    """Primera lectura: ``IMPRESO``/``PENDIENTE`` → ``LEIDO`` (una sola consulta)."""
    if not detalle_ids:
        return 0
    return EtiquetaRFIDDetalle.objects.filter(
        pk__in=detalle_ids,
        estado__in=(
            EtiquetaRFIDDetalle.Estado.PENDIENTE,
            EtiquetaRFIDDetalle.Estado.IMPRESO,
        ),
    ).update(
        estado=EtiquetaRFIDDetalle.Estado.LEIDO,
        leida_at=cuando or timezone.now(),
        updated_at=timezone.now(),
    )


# #1468: espacio del candado consultivo de las lecturas de una empresa.
CANDADO_LECTURAS_RFID = 1468


def candado_lecturas_de_empresa(empresa_id):
    """Candado consultivo de transacción por empresa (#1468). Quien inserta lecturas de
    la empresa lo toma antes del ``INSERT`` y lo suelta al confirmar: los lotes toman
    ``id`` y se confirman en el mismo orden, así el feed por cursor (``id > N``) no se
    salta un lote con ``id`` menores que se confirmó después que otro. Requiere una
    transacción abierta."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(%s, %s)",
            [CANDADO_LECTURAS_RFID, int(empresa_id or 0) % 2147483647],
        )


def ligar_lecturas_previas(impresion):
    """Liga a la impresión recién registrada las lecturas que llegaron antes.

    Caso normal: la etiqueta se registra y luego se lee, y la lectura ya se liga
    al recibirse. Esto cubre el orden inverso (registro tardío o reintento).
    """
    detalles = {d.epc: d for d in impresion.etiquetas.only("id", "epc")}
    if not detalles:
        return 0
    # #1456: el lector puede reportar el EPC con relleno a 128 bits o sin ceros a la
    # izquierda; se busca por todas sus formas y cada lectura se mapea a su detalle.
    por_forma = {}
    for epc, detalle in detalles.items():
        for forma in formas_equivalentes_epc(epc):
            por_forma.setdefault(forma, detalle)
    buscar = set(por_forma)
    scans = list(
        RfidScan.objects.filter(
            Q(empresa_id=impresion.empresa_id) | Q(empresa__isnull=True, lector__isnull=True),
            etiqueta__isnull=True,
            epc__in=buscar,
        ).only("id", "epc", "created_at")
    )
    if not scans:
        return 0
    primera, ligadas = {}, []
    for scan in scans:
        detalle = por_forma.get(normalizar_epc(scan.epc))
        if detalle is None:
            continue
        scan.etiqueta_id = detalle.pk
        # Lecturas sin token: toman la empresa de la etiqueta.
        scan.empresa_id = impresion.empresa_id
        if detalle.pk not in primera or scan.created_at < primera[detalle.pk]:
            primera[detalle.pk] = scan.created_at
        ligadas.append(scan)
    RfidScan.objects.bulk_update(ligadas, ["etiqueta", "empresa"], batch_size=500)
    for detalle_id, cuando in primera.items():
        marcar_leidas([detalle_id], cuando=cuando)
    return len(ligadas)


def _es_hexadecimal_epc(value):
    s = (value or "")
    if isinstance(s, bytes):
        try:
            s = s.decode("utf-8", errors="replace")
        except Exception:
            s = ""
    s = str(s).strip().replace(" ", "").replace(":", "").replace("-", "")
    if not s:
        return False
    if len(s) < 8 or len(s) > 64:
        return False
    try:
        int(s, 16)
        return True
    except ValueError:
        return False


def _extract_epc_raw(item):
    """Devuelve el EPC hex raw de un item de scan dict o string.

    Soporta:
      - str: hex directo
      - dict top-level keys comunes FX/ZDS
      - anidado {tag:{epcHex:..}, meta:{..}} (Zebra Data Services SDK)
      - anidado {data:{hex:.., source:..}} (FX EventReport)
      - fuzzy find por substring (hex / epc / tag) con profundidad hasta 6.
    """
    if item is None:
        return None
    if isinstance(item, bytes):
        try:
            item = item.decode("utf-8", errors="replace")
        except Exception:
            item = None
    if isinstance(item, str):
        s = item.strip()
        return s if s else None

    if not isinstance(item, dict):
        return None

    top_level_keys = (
        "idHex", "data", "epc", "EPC", "tagID", "tidHex", "epcHex", "hex",
        "epcId", "epcID", "tagEpc", "tag_epc", "tid", "value", "code",
        "raw", "rawValue", "tag_id",
    )
    candidates = []
    for key in top_level_keys:
        v = item.get(key)
        if v is None:
            continue
        if isinstance(v, dict):
            for sub in top_level_keys:
                sv = v.get(sub)
                if isinstance(sv, (str, bytes)) and sv:
                    candidates.append(sv)
        elif isinstance(v, (str, bytes)):
            candidates.append(v)

    tag = item.get("tag")
    if isinstance(tag, dict):
        for sub in top_level_keys:
            sv = tag.get(sub)
            if isinstance(sv, (str, bytes)) and sv:
                candidates.append(sv)
        fuzzy_tag = _find_by_key_substr(tag, ["hex", "epc", "tag"])
        if isinstance(fuzzy_tag, (str, bytes)) and fuzzy_tag:
            candidates.append(fuzzy_tag)

    data = item.get("data")
    if isinstance(data, dict):
        for sub in top_level_keys:
            sv = data.get(sub)
            if isinstance(sv, (str, bytes)) and sv:
                candidates.append(sv)
        fuzzy_data = _find_by_key_substr(data, ["hex", "epc", "tag"])
        if isinstance(fuzzy_data, (str, bytes)) and fuzzy_data:
            candidates.append(fuzzy_data)

    reads = item.get("reads")
    if isinstance(reads, list):
        for r in reads:
            if isinstance(r, (str, bytes)) and r:
                candidates.append(r)
                break

    fuzzy_top = _find_by_key_substr(item, ["hex", "epc", "tag"])
    if isinstance(fuzzy_top, (str, bytes)) and fuzzy_top:
        candidates.append(fuzzy_top)

    # Primer candidato que de verdad sea hex: un EPC siempre lo es. Evita tomar
    # como EPC un texto cualquiera de un evento que no es lectura (heartbeat,
    # evento de gestión) cuyo nombre de llave contenga "tag"/"hex"/"epc".
    for c in candidates:
        if isinstance(c, bytes):
            try:
                c = c.decode("utf-8", errors="replace")
            except Exception:
                continue
        if isinstance(c, str) and _es_hexadecimal_epc(c):
            return c.strip()
    return None


def _extract_int(value):
    try:
        if value is None:
            return None
        if isinstance(value, bool):
            return 1 if value else 0
        if isinstance(value, float):
            return int(value) if value.is_integer() else None
        return int(value)
    except (TypeError, ValueError):
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return None
            try:
                if "." in stripped or "e" in stripped.lower():
                    as_float = float(stripped)
                    return int(as_float) if as_float.is_integer() else None
                return int(stripped)
            except (TypeError, ValueError):
                return None
        return None


def _extract_float(value):
    try:
        if value is None:
            return None
        if isinstance(value, bool):
            return 1.0 if value else 0.0
        return float(value)
    except (TypeError, ValueError):
        if isinstance(value, str) and value.strip():
            try:
                return float(value.strip())
            except (TypeError, ValueError):
                return None
        return None


def _find_by_key_substr(d, substrings):
    """Búsqueda recursiva de keys por substring a profundidad 6.

    Retorna el primer valor (no list/tuple/dict) cuya key haga match;
    si no, retorna None.
    """
    if not isinstance(d, dict) and not isinstance(d, (list, tuple)):
        return None

    def _recurse(obj, depth):
        if depth > 6:
            return None
        if isinstance(obj, dict):
            for key, value in obj.items():
                k = str(key).lower().replace("_", "").replace("-", "")
                matched = False
                for s in substrings:
                    s_norm = s.lower().replace("_", "").replace("-", "")
                    if s_norm in k:
                        matched = True
                        break
                if matched:
                    if value is not None and not isinstance(value, (list, tuple, dict)):
                        return value
                found = _recurse(value, depth + 1)
                if found is not None:
                    return found
            return None
        if isinstance(obj, (list, tuple)):
            for x in obj:
                found = _recurse(x, depth + 1)
                if found is not None:
                    return found
            return None
        return None

    return _recurse(d, 0)


_ANTENNA_INT_KEYS = (
    "antenna", "antennaID", "antennaId", "antennaPort", "antennaPortName",
    "port", "ant", "source", "antenna_number", "antennaNumber",
    "port_no", "portNo", "antPort", "ant_port", "readerPort",
    "reader_port", "inputPort", "channel", "channelIndex",
)
_RSSI_FLOAT_KEYS = (
    "peakRssi", "rssi", "rssiDbm", "peakRssiDbm", "rssi_value",
    "rssiValue", "peak_rssi", "peakRssiValue", "signal_strength",
    "signalStrength", "rssi_db", "rssiDb", "signalDb", "signalLevel",
    "signal_level", "rssiPeak", "rxRssi", "rx_rssi", "tagRSSI",
)


def _antenna_from_value(raw):
    """Convierte enteros, floats enteros, y strings estilo 'ANT-1' / 'Port#3'."""
    as_int = _extract_int(raw)
    if as_int is not None:
        return as_int
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return None
        import re as _re
        m = _re.search(r"\d+", stripped)
        if m:
            try:
                return int(m.group(0))
            except Exception:
                return None
    return None


def _extract_antenna_rssi(item, fallback_antenna=None, fallback_rssi=None):
    antenna = None
    rssi = None
    if isinstance(item, dict):
        for key in _ANTENNA_INT_KEYS:
            if key in item:
                v = _antenna_from_value(item.get(key))
                if v is not None:
                    antenna = v
                    break
        if antenna is None:
            meta = item.get("meta")
            if isinstance(meta, dict):
                for key in _ANTENNA_INT_KEYS:
                    if key in meta:
                        v = _antenna_from_value(meta.get(key))
                        if v is not None:
                            antenna = v
                            break
        if antenna is None:
            data = item.get("data")
            if isinstance(data, dict):
                for key in _ANTENNA_INT_KEYS:
                    if key in data:
                        v = _antenna_from_value(data.get(key))
                        if v is not None:
                            antenna = v
                            break
        if antenna is None:
            fuzzy_raw = _find_by_key_substr(item, ["ant", "port", "channel", "source"])
            antenna = _antenna_from_value(fuzzy_raw)

        for key in _RSSI_FLOAT_KEYS:
            if key in item:
                v = _extract_float(item.get(key))
                if v is not None:
                    rssi = v
                    break
        if rssi is None:
            meta = item.get("meta")
            if isinstance(meta, dict):
                for key in _RSSI_FLOAT_KEYS:
                    if key in meta:
                        v = _extract_float(meta.get(key))
                        if v is not None:
                            rssi = v
                            break
        if rssi is None:
            data = item.get("data")
            if isinstance(data, dict):
                for key in _RSSI_FLOAT_KEYS:
                    if key in data:
                        v = _extract_float(data.get(key))
                        if v is not None:
                            rssi = v
                            break
        if rssi is None:
            fuzzy_rssi = _find_by_key_substr(item, ["rssi", "signal", "dbm", "db"])
            rssi = _extract_float(fuzzy_rssi)

    if antenna is None:
        antenna = _antenna_from_value(fallback_antenna)
    if rssi is None:
        rssi = _extract_float(fallback_rssi)
    return _antena_valida(antenna), _rssi_valido(rssi)


# Fuera de rango se guarda ``None`` (la lectura del EPC sí vale): un FX tiene a
# lo más 8 puertos (32 con multiplexor) y el RSSI es en dBm, negativo.
ANTENA_MAX = 64
RSSI_MIN, RSSI_MAX = -150.0, 20.0


def _antena_valida(antenna):
    return antenna if isinstance(antenna, int) and 0 <= antenna <= ANTENA_MAX else None


def _rssi_valido(rssi):
    if rssi is None or not math.isfinite(rssi) or not RSSI_MIN <= rssi <= RSSI_MAX:
        return None
    return rssi


def _token_de_authorization(auth):
    """Token de ``Authorization: Bearer <token>`` o ``Basic base64(usuario:token)``.

    El endpoint HTTP POST del IoT Connector de Zebra (FX7500/FX9600) solo ofrece
    autenticación *Basic* (usuario + contraseña) o TLS: no deja mandar headers
    propios ni Bearer. Con Basic, la contraseña es el token del lector y el
    usuario es libre (si la contraseña viene vacía se toma el usuario).
    """
    scheme, _, value = (auth or "").strip().partition(" ")
    scheme = scheme.lower()
    value = value.strip()
    if scheme == "bearer":
        return value
    if scheme == "basic" and value:
        try:
            decoded = base64.b64decode(value, validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            return ""
        usuario, _, password = decoded.partition(":")
        return (password or usuario).strip()
    return ""


def token_desde_request(request):
    """Token del lector, o ``""`` si la petición no trae ninguno.

    Acepta, en este orden: header ``X-RFID-Token``, ``?token=`` en la URL y
    ``Authorization`` (Bearer o Basic con el token como contraseña).
    """
    token = (request.headers.get("X-RFID-Token") or request.GET.get("token") or "").strip()
    if not token:
        token = _token_de_authorization(request.headers.get("Authorization"))
    return token


def lector_por_token(token):
    """Lector activo dueño de ``token`` (se busca por su hash), o ``None``."""
    if not token or len(token) > 200:
        return None
    return LectorRFID.objects.filter(token_hash=hash_token_lector(token), activo=True).first()


def lector_desde_request(request):
    """Lector activo dueño del token (``None`` sin token o si no vale)."""
    return lector_por_token(token_desde_request(request))


# Sin POST del FX en este lapso, el lector se da por apagado/desconectado.
SEGUNDOS_LECTOR_VIVO = 300


def lectores_estado(user):
    """Lectores de la empresa activa de ``user`` con su último contacto (1 consulta).

    ``estado``: ``SIN_CONEXION`` (nunca se ha reportado o hace más de
    ``SEGUNDOS_LECTOR_VIVO``), ``LEYENDO`` (entraron tags en ese lapso) o
    ``CONECTADO_SIN_TAGS`` (se reporta, pero sin tags enfrente).
    """
    empresa_id = getattr(user, "empresa_id", None)
    if not empresa_id:
        return []
    ahora = timezone.now()

    def hace(ts):
        return int((ahora - ts).total_seconds()) if ts else None

    filas = []
    for lc in LectorRFID.objects.filter(empresa_id=empresa_id).order_by("nombre").values(
        "id", "nombre", "sucursal_id", "activo", "ultima_conexion", "ultima_lectura"
    ):
        filas.append({
            **lc,
            "segundos_desde_conexion": hace(lc["ultima_conexion"]),
            "segundos_desde_lectura": hace(lc["ultima_lectura"]),
            "estado": estado_lector(lc["ultima_conexion"], lc["ultima_lectura"], ahora),
        })
    return filas


def estado_lector(ultima_conexion, ultima_lectura, ahora=None):
    """``SIN_CONEXION``, ``LEYENDO`` o ``CONECTADO_SIN_TAGS`` con las dos marcas
    que ya trae la fila del lector: no consulta nada."""
    ahora = ahora or timezone.now()
    vivo = timedelta(seconds=SEGUNDOS_LECTOR_VIVO)
    if ultima_conexion is None or ahora - ultima_conexion > vivo:
        return "SIN_CONEXION"
    if ultima_lectura is not None and ahora - ultima_lectura <= vivo:
        return "LEYENDO"
    return "CONECTADO_SIN_TAGS"


# Retención de lecturas huérfanas (#1155): tags ajenos leídos por un FX sin
# token que no ligan con ninguna etiqueta del ERP. Una que sí se liga después
# toma empresa y etiqueta y deja de ser huérfana, así que el corte no la toca.
DIAS_RETENCION_HUERFANAS = 30


def huerfanas_viejas(dias=DIAS_RETENCION_HUERFANAS):
    return RfidScan.objects.filter(
        empresa__isnull=True, lector__isnull=True, etiqueta__isnull=True,
        created_at__lt=timezone.now() - timedelta(days=dias),
    )


# Retención general: el FX repite cada pocos segundos y la tabla crecía sin
# límite. Las etiquetas conservan su estado ``LEIDO``/``leida_at``; lo que se
# borra son las lecturas crudas.
DIAS_RETENCION_LECTURAS = 30
LOTE_PURGA = 5000


def purgar_lecturas_viejas(dias=DIAS_RETENCION_LECTURAS, lote=LOTE_PURGA):
    """Borra hasta ``lote`` lecturas de más de ``dias`` (las más viejas primero).
    A lo más una vez por hora por proceso, así que no pesa en la ingesta."""
    if not cache.add("wms:rfid:purga_lecturas", 1, 3600):
        return 0
    corte = timezone.now() - timedelta(days=dias)
    ids = RfidScan.objects.filter(created_at__lt=corte).order_by("created_at").values("pk")[:lote]
    _, por_modelo = RfidScan.objects.filter(pk__in=Subquery(ids)).delete()
    borradas = por_modelo.get(RfidScan._meta.label, 0)
    if borradas:
        logger.info("RFID: %s lecturas de más de %s días borradas", borradas, dias)
    return borradas


def purgar_huerfanas(dias=DIAS_RETENCION_HUERFANAS):
    """Borra las lecturas huérfanas de más de ``dias``. A lo más una vez por hora
    por proceso (``cache.add``), así que no pesa en cada lectura. Regresa cuántas."""
    if not cache.add("wms:rfid:purga_huerfanas", 1, 3600):
        return 0
    borradas, _ = huerfanas_viejas(dias).delete()
    if borradas:
        logger.info("RFID: %s lecturas huérfanas de más de %s días borradas", borradas, dias)
    return borradas


# Límites de ``receive-scan``. El FX manda un lote cada pocos segundos: 600
# peticiones por minuto por token es 10 veces el ritmo normal (1 por segundo).
MAX_PETICIONES_POR_MINUTO = 600
MAX_BYTES_PAYLOAD = 1024 * 1024
MAX_TAGS_POR_PETICION = 2000
# Misma etiqueta frente al mismo lector: se guarda a lo más una lectura en esta
# ventana (el FX la repite cada pocos segundos mientras sigue enfrente).
DEDUP_SEGUNDOS = 30


def latido_y_rate_limit(lector, ahora=None):
    """Heartbeat (``ultima_conexion``) y conteo de la ventana de 1 minuto en UN
    ``UPDATE ... RETURNING``, igual de global que la BD (Vercel no comparte
    caché entre instancias). Regresa cuántas peticiones lleva en la ventana."""
    ahora = ahora or timezone.now()
    inicio = ahora - timedelta(minutes=1)
    with connection.cursor() as cur:
        cur.execute(
            """
            UPDATE lectores_rfid
               SET ultima_conexion = %s,
                   rl_conteo = CASE WHEN rl_ventana IS NOT NULL AND rl_ventana > %s
                                    THEN rl_conteo + 1 ELSE 1 END,
                   rl_ventana = CASE WHEN rl_ventana IS NOT NULL AND rl_ventana > %s
                                     THEN rl_ventana ELSE %s END
             WHERE id = %s
         RETURNING rl_conteo
            """,
            [ahora, inicio, inicio, ahora, lector.pk],
        )
        fila = cur.fetchone()
    return fila[0] if fila else 0


def _error(mensaje, status):
    return JsonResponse({"status": "error", "message": mensaje}, status=status)


def recibir_lecturas(request, lector):
    """Parsea el payload del FX (JSON, form o texto) y guarda un ``RfidScan`` por EPC.

    ``request`` es el ``HttpRequest`` de Django (lee ``body`` y ``POST`` crudos).
    Exige lector (token válido): rate limit, tope de tamaño y deduplicación
    por (lector, EPC) en ``DEDUP_SEGUNDOS``.
    """
    if lector is None:
        return _error("Lector no autorizado.", 401)
    try:
        largo = int(request.META.get("CONTENT_LENGTH") or 0)
    except (TypeError, ValueError):
        largo = 0
    if largo > MAX_BYTES_PAYLOAD:
        return _error(f"Payload de más de {MAX_BYTES_PAYLOAD} bytes.", 413)
    # Heartbeat: cualquier POST autenticado, aunque no traiga tags.
    if latido_y_rate_limit(lector) > MAX_PETICIONES_POR_MINUTO:
        return _error("Demasiadas peticiones para este lector; intenta en un minuto.", 429)
    # ``?debug=1``: regresa el detalle del parseo (para configurar un FX nuevo).
    con_debug = request.GET.get("debug") == "1"
    # Declarado FUERA del try para que los logger.info/warning de abajo
    # (fuera del bloque try) no causen NameError si algo falló en medio.
    body = ""
    debug_payload = {
        "content_type": request.content_type or "",
        "method": request.method,
        "remote_addr": request.META.get("REMOTE_ADDR"),
    }
    try:
        remote_addr = request.META.get("REMOTE_ADDR")
        if len(request.body) > MAX_BYTES_PAYLOAD:  # sin Content-Length (chunked)
            return _error(f"Payload de más de {MAX_BYTES_PAYLOAD} bytes.", 413)
        raw_body = request.body.decode("utf-8", errors="replace")
        body = raw_body
        debug_payload["body_len"] = len(raw_body)
        debug_payload["body_prefix"] = raw_body[:512]
        logger.debug(
            "RFID receive from %s ct=%s body[:4096]=%s",
            remote_addr,
            request.content_type,
            raw_body[:4096],
        )

        # --- PARSEO MULTI CONTENT-TYPE (porque FX puede mandar text/plain, form, urlencoded, JSON)
        data = None
        parse_attempts = []

        # 1) JSON directo (mejor caso)
        try:
            if raw_body and raw_body.strip():
                data = json.loads(raw_body)
                parse_attempts.append("json_loads:OK")
        except (json.JSONDecodeError, ValueError, Exception) as e:
            parse_attempts.append(f"json_loads:FAIL:{type(e).__name__}")
            data = None

        # 1b) NDJSON: un objeto JSON por línea (lote sin corchetes ni comas)
        if data is None and raw_body and raw_body.strip():
            lineas = [ln.strip() for ln in raw_body.strip().splitlines() if ln.strip()]
            if len(lineas) > 1:
                try:
                    eventos = []
                    for ln in lineas:
                        evento = json.loads(ln)
                        if isinstance(evento, dict):
                            eventos.append(evento)
                        elif isinstance(evento, list):
                            eventos.extend(evento)
                        else:
                            # Un número suelto no es un evento: puede ser un EPC
                            # todo en dígitos de una lista en texto plano (paso 3).
                            raise ValueError("línea sin objeto JSON")
                    data = eventos
                    parse_attempts.append("ndjson:OK")
                except (json.JSONDecodeError, ValueError):
                    data = None
                    parse_attempts.append("ndjson:FAIL")

        # 2) request.POST (x-www-form-urlencoded) — FXs viejos a veces usan esto
        if data is None and request.POST:
            try:
                qd = request.POST.dict()
                # Si contiene una key llamada "data"/"payload" con JSON adentro: intentar parsearla
                for wrapper in ["data", "payload", "body", "json", "tags_json"]:
                    if wrapper in qd and isinstance(qd[wrapper], str):
                        try:
                            parsed_inner = json.loads(qd[wrapper])
                            qd[wrapper] = parsed_inner
                            break
                        except Exception:
                            pass
                data = qd
                parse_attempts.append("request.POST.dict:OK")
            except Exception as e:
                parse_attempts.append(f"request.POST.dict:FAIL:{type(e).__name__}")

        # 3) text/plain pero con EPCs separados por newlines (lista de strings sin corchetes)
        if data is None and raw_body and raw_body.strip():
            stripped = raw_body.strip()
            if "\n" in stripped or "," in stripped:
                # Lista separada por comas o saltos de línea (posiblemente con espacios)
                parts = [p.strip() for p in stripped.replace(",", "\n").splitlines() if p.strip()]
                # Si todo parece hex (chars [0-9a-fA-F: - ])
                def _looks_hex(s):
                    if not s or len(s) < 8:
                        return False
                    cl = s.replace(" ", "").replace(":", "").replace("-", "")
                    return all(c in "0123456789abcdefABCDEF" for c in cl)
                if parts and all(_looks_hex(p) for p in parts):
                    data = [{"epc": p} for p in parts]
                    parse_attempts.append("split_newlines_epc:OK")

        # 4) Si sigue None: cuerpo dict vacío {} o [] con intento final limpiar espacios
        if data is None and raw_body and raw_body.strip():
            try:
                cleaned = raw_body.strip()
                # caso texto plano con objeto JSON (sin header correcto)
                data = json.loads(cleaned)
                parse_attempts.append("json_loads_cleaned:OK")
            except Exception as e:
                parse_attempts.append(f"json_loads_cleaned:FAIL:{type(e).__name__}")
                data = None

        debug_payload["parse_attempts"] = parse_attempts

        # --- Extracción items + fallback (igual que antes)
        items = []
        fallback_antenna = None
        fallback_rssi = None
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            envuelto = (
                data.get("tagData")
                or data.get("tags")
                or data.get("events")
                or data.get("eventList")
                or data.get("data")
                or data.get("items")
                or data.get("reads")
                or data.get("readEvents")
                or data.get("tagReadEvents")
            )
            # Lista de lecturas envuelta ({"tags": [...]}) o UN solo evento. El
            # IoT Connector manda cada lectura como {"data": {"idHex": ...},
            # "timestamp": ..., "type": "SIMPLE"}: ahí ``data`` es un objeto, no
            # una lista, y antes se descartaba el evento completo (0 lecturas).
            items = envuelto if isinstance(envuelto, list) else [data]
            fallback_antenna = (
                data.get("antenna")
                or data.get("antennaID")
                or data.get("antennaPort")
                or data.get("port")
                or data.get("ant")
                or data.get("source")
                or data.get("antenna_number")
                or data.get("antennaNumber")
                or data.get("port_no")
                or data.get("portNo")
                or _find_by_key_substr(data, ["ant", "port"])
            )
            fallback_rssi = (
                data.get("peakRssi")
                or data.get("rssi")
                or data.get("rssiDbm")
                or data.get("peakRssiDbm")
                or data.get("rssi_value")
                or data.get("rssiValue")
                or data.get("peak_rssi")
                or data.get("peakRssiValue")
                or data.get("signal_strength")
                or data.get("signalStrength")
                or _find_by_key_substr(data, ["rssi", "signal"])
            )

            debug_payload["body_dict_keys"] = sorted(data.keys())
        else:
            debug_payload["body_dict_keys"] = None
            debug_payload["fallback_antenna_raw_type"] = type(data).__name__

        if not isinstance(items, list):
            items = []
        if len(items) > MAX_TAGS_POR_PETICION:
            return _error(f"Más de {MAX_TAGS_POR_PETICION} lecturas en una petición.", 413)
        debug_payload["fallback_antenna_final"] = (
            str(fallback_antenna)[:200] if fallback_antenna is not None else None
        )
        debug_payload["fallback_rssi_final"] = (
            str(fallback_rssi)[:200] if fallback_rssi is not None else None
        )
        debug_payload["items_raw_len"] = len(items)

        if not isinstance(items, list):
            return _error("Invalid data format", 400)

        tags_to_create = []
        debug_items = []
        seen_epcs_in_this_batch = set()
        for idx, item in enumerate(items):
            if isinstance(item, dict) and item.get("isHeartBeat") is True:
                continue
            epc_raw = _extract_epc_raw(item)
            if not epc_raw:
                # Debug: tag item sin EPC, igual guardamos info para saber por qué
                debug_items.append(
                    {
                        "i": idx,
                        "item_type": type(item).__name__,
                        "keys_list": sorted(item.keys())[:20] if isinstance(item, dict) else None,
                        "epc_raw": None,
                        "antenna_final": None,
                        "rssi_final": None,
                        "item_str": (str(item)[:200] if not isinstance(item, (dict, list)) else None),
                    }
                )
                continue
            # limpia / normaliza hex (mayúsculas, sin separadores), igual que la etiqueta
            epc_norm = normalizar_epc(epc_raw)
            if not _es_hexadecimal_epc(epc_norm):
                debug_items.append(
                    {
                        "i": idx,
                        "epc_raw": epc_raw[:40] if isinstance(epc_raw, str) else epc_raw,
                        "skip_reason": f"no es EPC hex de 8-64 caracteres: {epc_norm[:40]}",
                    }
                )
                continue
            # Si ya estaba dentro del mismo request (duplicado fx reader), omitimos 2da insert
            if epc_norm in seen_epcs_in_this_batch:
                debug_items.append(
                    {"i": idx, "epc_norm": epc_norm, "skip_reason": "dup_in_batch"}
                )
                continue
            seen_epcs_in_this_batch.add(epc_norm)
            antenna, rssi = _extract_antenna_rssi(
                item, fallback_antenna=fallback_antenna, fallback_rssi=fallback_rssi
            )
            # --- DEEP debug del item (se sube a INFO para que aparezca en Vercel)
            debug_item_entry = {
                "i": idx,
                "item_type": type(item).__name__,
                "epc_raw_len": (len(epc_raw) if isinstance(epc_raw, (str, bytes)) else None),
                "epc_raw_head": epc_raw[:32] if isinstance(epc_raw, str) else None,
                "epc_norm": epc_norm,
                "antenna_final": antenna,
                "rssi_final": rssi,
                "fallback_antenna_used": (
                    str(fallback_antenna)[:80] if fallback_antenna is not None else None
                ),
                "fallback_rssi_used": (
                    str(fallback_rssi)[:80] if fallback_rssi is not None else None
                ),
            }
            if isinstance(item, dict):
                debug_item_entry["keys_top20"] = sorted(item.keys())[:20]
                try:
                    dump = json.dumps(item, ensure_ascii=False, default=str)
                except Exception:
                    dump = "<unserializable>"
                debug_item_entry["item_json_prefix"] = dump[:300]
                debug_item_entry["item_json_len"] = len(dump)
            else:
                debug_item_entry["item_str_prefix"] = str(item)[:200]

            # Dump a Vercel logs
            excerpt = dict(debug_item_entry)
            try:
                excerpt_json = json.dumps(excerpt, ensure_ascii=False, default=str)
            except Exception:
                excerpt_json = f"<excerpt_unserializable keys={list(excerpt.keys())}>"
            logger.debug(
                "RFID receive tag[%s] epc=%s len=%s antenna=%s rssi=%s excerpt=%s",
                idx,
                epc_norm,
                len(epc_norm),
                antenna,
                rssi,
                excerpt_json[:1400],
            )
            debug_items.append(debug_item_entry)

            tags_to_create.append(
                RfidScan(
                    empresa_id=lector.empresa_id if lector else None,
                    lector=lector,
                    epc=epc_norm,
                    reader_ip=remote_addr,
                    antenna=antenna,
                    rssi=rssi,
                )
            )

        debug_payload["items"] = debug_items

        duplicadas = 0
        if tags_to_create:
            ahora = timezone.now()
            tags_to_create, duplicadas = _sin_repetidas(lector, tags_to_create, ahora)
            # Hubo tags enfrente aunque todos fueran repetidos: el lector está LEYENDO.
            LectorRFID.objects.filter(pk=lector.pk).update(ultima_lectura=ahora)

        if tags_to_create:
            # Log resumen DEL REQUEST ENTERO (nivel INFO).
            summary = {
                "count": len(tags_to_create),
                "items_raw_len": len(items),
                "unique_epcs_sample": sorted([s.epc for s in tags_to_create[:5]]),
                "antenna_values": sorted({s.antenna for s in tags_to_create if s.antenna is not None}),
                "rssi_values_sample": sorted([float(s.rssi) for s in tags_to_create if s.rssi is not None])[:10],
            }
            logger.debug(
                "RFID receive request: created=%s summary=%s body_sample=%s",
                len(tags_to_create),
                json.dumps(summary, ensure_ascii=False, default=str),
                (body[:200] if isinstance(body, str) else "(binary)"),
            )
            # Liga cada lectura a la etiqueta que imprimimos con ese EPC (misma
            # empresa del lector). Los tags ajenos quedan sin etiqueta.
            # Sin lector (/api/receive-scan/) busca en todas las empresas y la
            # lectura toma la empresa de su etiqueta; un tag ajeno queda sin
            # empresa: no lo ve nadie por la API (EC-884), sólo el Django admin,
            # hasta que ``ligar_lecturas_previas`` lo liga a una impresión.
            match = etiquetas_por_epc(
                [s.epc for s in tags_to_create], lector.empresa_id if lector else None
            )
            for scan in tags_to_create:
                detalle = match.get(scan.epc)
                if detalle is not None:
                    scan.etiqueta_id = detalle.pk
                    scan.empresa_id = detalle.empresa_id_
            # #1468: dos lectores de la misma empresa en paralelo se forman aquí unos ms;
            # el lote se confirma antes de que el siguiente tome sus ``id``.
            with transaction.atomic():
                candado_lecturas_de_empresa(lector.empresa_id)
                RfidScan.objects.bulk_create(tags_to_create, batch_size=200)
                _registrar_ultimas(lector, tags_to_create, ahora)
            marcar_leidas({d.pk for d in match.values()})
            purgar_lecturas_viejas()
            debug_payload["etiquetas_ligadas"] = len(match)
            debug_payload["created_epcs_sample"] = summary["unique_epcs_sample"]
            debug_payload["antenna_values"] = summary["antenna_values"]
            debug_payload["rssi_values_sample"] = summary["rssi_values_sample"]
        elif not duplicadas:
            logger.warning(
                "RFID receive request: 0 tags creadas. Tipo items=%s len_items=%s body_sample=%s",
                type(items).__name__,
                len(items) if hasattr(items, "__len__") else "(n/a)",
                (body[:500] if isinstance(body, str) else "(binary)"),
            )
            debug_payload["warn"] = (
                "0 tags creadas. Tipo items=%s len=%s"
                % (type(items).__name__, len(items) if hasattr(items, "__len__") else "n/a")
            )

        # Respuesta corta: el FX no la lee y el debug pesaba 50-125 KB por lote.
        respuesta = {"status": "success", "count": len(tags_to_create), "duplicadas": duplicadas}
        if con_debug:
            respuesta["debug"] = debug_payload
        return JsonResponse(respuesta)
    except json.JSONDecodeError as e:
        return _error(f"JSON invalido: {str(e)}", 400)
    except Exception:
        logger.exception("RFID receive error")
        return _error("Error al procesar las lecturas.", 500)


@csrf_exempt
@require_POST
def receive_scan_sin_token(request):
    """``POST /api/receive-scan/``: la URL que ya tiene configurada el FX.

    Misma lógica que ``scans/receive/``. Con token (``?token=`` en la URL,
    ``X-RFID-Token`` o Basic) usa su lector y marca su heartbeat; sin token,
    cada lectura toma la empresa de la etiqueta impresa con su EPC.

    Exige el token de un lector activo; sin token, o con uno eliminado o
    inventado, ``401``. Antes aceptaba lecturas sin token, y cualquiera que
    conociera un EPC podía inyectar lecturas y marcar etiquetas como leídas.
    """
    return recibir_lecturas(request, lector_desde_request(request))


def _sin_repetidas(lector, scans, ahora):
    """Quita los EPC que este lector ya guardó en los últimos ``DEDUP_SEGUNDOS``
    (una consulta por el índice único de ``RfidLecturaUltima``)."""
    recientes = set(
        RfidLecturaUltima.objects.filter(
            lector_id=lector.pk,
            epc__in=[s.epc for s in scans],
            visto__gte=ahora - timedelta(seconds=DEDUP_SEGUNDOS),
        ).values_list("epc", flat=True)
    )
    nuevas = [s for s in scans if s.epc not in recientes]
    return nuevas, len(scans) - len(nuevas)


def _registrar_ultimas(lector, scans, ahora):
    """Upsert de la última lectura por (lector, EPC), en una consulta."""
    RfidLecturaUltima.objects.bulk_create(
        [
            RfidLecturaUltima(
                empresa_id=s.empresa_id or lector.empresa_id,
                lector_id=lector.pk,
                epc=s.epc,
                scan_id=s.pk,
                visto=ahora,
            )
            for s in scans
        ],
        update_conflicts=True,
        unique_fields=["lector", "epc"],
        update_fields=["scan", "visto", "empresa"],
    )

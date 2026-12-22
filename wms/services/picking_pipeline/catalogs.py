from django.db.models import Exists, OuterRef, Q, Sum
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from inventarios.models import Almacen
from nucleo.listados import nombre_para_mostrar_usuario, recortar
from nucleo.models import SerieFolio
from ventas.api.selector_pedidos import nombre_cliente_pedido
from ventas.models import Pedido
from wms.services.picking_pipeline.pendientes import pedidos_por_surtir_q


def folio_preview(empresa, sucursal, tipo_documento="Picking"):
    """Preview del siguiente folio de ``SerieFolio`` sin persistir.

    Reutiliza ``SerieFolio.get_siguiente_folio()`` para coincidir con el
    formato real (serie, relleno_ceros, separador, incluir_anio, reinicios
    anuales, rangos). Si no existe la serie o falla el cálculo, devuelve
    ``None`` (no es bloqueante para el GET onboarding).
    """
    serie_folio = (
        SerieFolio.objects.filter(
            empresa=empresa,
            sucursal=sucursal,
            tipo_documento__iexact=tipo_documento,
            activo=True,
        )
        .order_by("id_serie_folio")
        .only(
            "serie",
            "folio_actual",
            "prefijo",
            "sufijo",
            "relleno_ceros",
            "separador",
            "incluir_anio",
            "reiniciar_anual",
            "ultimo_anio",
            "folio_inicial",
            "folio_final",
        )
        .first()
    )
    if not serie_folio:
        return None
    try:
        folio_formateado, _, _ = serie_folio.get_siguiente_folio()
        return folio_formateado
    except Exception:
        return None


# Destino de la programación -> almacén sugerido, por nombre (mismo criterio que
# APARTADOS). EMBARQUE tiene almacén propio: lo que se embarca ya no sale de
# APARTADOS, que queda para lo apartado al cliente (petición de almacén, 2026-12-11).
ALMACEN_POR_DESTINO = {
    "APARTADO": "APARTADOS",
    "EMBARQUE": "EMBARQUE",
    "BORDADO": "BORDADOS",
    "CORTE_MANGA": "CORTE DE MANGA",
    "REFLEJANTE": "REFLEJANTES",
}

# ``Almacen.estatus`` declara sus choices en línea (sin enum): único lugar del valor en wms.
ALMACEN_ACTIVO = "ACTIVO"


def surtido_por_destino_de_pedidos(pedido_ids, incluir_sin_destino=False):
    """{pedido_id: {programacion_destino: Σ cantidad_asignada}} de los pickings no
    cancelados (renglones no cancelados) de esos pedidos. Una consulta.

    Con ``incluir_sin_destino``, lo de los pickings sin ``programacion_destino``
    (anteriores a la programación por destino) va en la llave ``None``."""
    from wms.models import Picking, PickingDetalle

    filas = PickingDetalle.objects.filter(picking__pedido_id__in=pedido_ids)
    if not incluir_sin_destino:
        filas = filas.filter(picking__programacion_destino__isnull=False)
    filas = (
        filas.exclude(picking__estado=Picking.Estado.CANCELADO)
        .exclude(estado=PickingDetalle.EstadoLinea.CANCELADA)
        .values("picking__pedido_id", "picking__programacion_destino")
        .annotate(total=Sum("cantidad_asignada"))
    )
    out = {pid: {} for pid in pedido_ids}
    for f in filas:
        out[f["picking__pedido_id"]][f["picking__programacion_destino"]] = f["total"] or 0
    return out


def surtido_por_destino(pedido, incluir_sin_destino=False):
    """``surtido_por_destino_de_pedidos`` de un solo pedido."""
    return surtido_por_destino_de_pedidos([pedido.pk], incluir_sin_destino)[pedido.pk]


def programaciones_de(pedido, almacenes=None, surtido=None):
    """Parcialidades programadas del pedido. Con ``almacenes`` ({nombre en mayúsculas:
    Almacen}) agrega el almacén sugerido de cada destino.

    Con ``surtido`` ({destino: piezas}, ver ``surtido_por_destino``) agrega
    ``surtido``/``pendiente``: lo surtido a un destino se reparte en orden entre sus
    parcialidades y el excedente queda en la última (no se bloquea: el front avisa).
    """
    filas = []
    for p in (pedido.programacion_conf or {}).get("programaciones") or []:
        fila = {"destino": p.get("destino"), "cantidad": p.get("cantidad"), "comentarios": p.get("comentarios") or ""}
        if almacenes is not None:
            almacen = almacenes.get(ALMACEN_POR_DESTINO.get(fila["destino"]))
            fila["almacen_sugerido"] = {"id": almacen.pk, "nombre": almacen.nombre} if almacen else None
        filas.append(fila)
    if surtido is not None:
        resto = {d: float(v) for d, v in surtido.items()}
        ultima = {fila["destino"]: i for i, fila in enumerate(filas)}
        for i, fila in enumerate(filas):
            cantidad = float(fila["cantidad"] or 0)
            disponible = resto.get(fila["destino"], 0.0)
            tomado = disponible if ultima[fila["destino"]] == i else min(cantidad, disponible)
            resto[fila["destino"]] = disponible - tomado
            fila["surtido"] = tomado
            fila["pendiente"] = max(0.0, cantidad - tomado)
    return filas


def almacenes_por_destino_de_sucursales(empresa_id, sucursal_ids):
    """{sucursal_id: {nombre en mayúsculas: Almacen}} de los almacenes de
    ``ALMACEN_POR_DESTINO`` en esas sucursales de la empresa. Una consulta.

    Solo almacenes ``ACTIVO`` con ``permite_entrada`` (lo que el POST acepta como
    destino). Si una sucursal tiene dos con el mismo nombre, gana el de menor pk.
    Toda sucursal pedida aparece, con ``{}`` si no tiene ninguno.
    """
    por_sucursal = {sucursal_id: {} for sucursal_id in sucursal_ids}
    if not por_sucursal:
        return por_sucursal
    almacenes = Almacen.objects.filter(
        empresa_id=empresa_id,
        sucursal_id__in=sucursal_ids,
        estatus=ALMACEN_ACTIVO,
        permite_entrada=True,
        nombre__iregex=r"^(" + "|".join(sorted(set(ALMACEN_POR_DESTINO.values()))) + r")$",
    ).order_by("pk")
    for almacen in almacenes:
        por_sucursal[almacen.sucursal_id].setdefault(almacen.nombre.upper(), almacen)
    return por_sucursal


def almacenes_por_destino(pedido):
    """{nombre: Almacen} de ``almacenes_por_destino_de_sucursales`` para la sucursal del pedido."""
    return almacenes_por_destino_de_sucursales(pedido.empresa_id, {pedido.sucursal_id}).get(pedido.sucursal_id, {})


def resolver_apartados_safe(empresa_id, sucursal_id):
    """Busca el almacén ``APARTADOS`` (iexact) sin fallar, sin filtrar ``estatus``
    ni flags.

    Devuelve el ``Almacen`` o ``None`` si no está configurado. Lo usa el POST
    (``sugerir_apartados_por_defecto``) cuando no llega ``almacen_destino``; las
    sugerencias del GET onboarding van por ``almacenes_por_destino``, que sí filtra.
    """
    return (
        Almacen.objects.filter(
            nombre__iexact="APARTADOS",
            empresa_id=empresa_id,
            sucursal_id=sucursal_id,
        )
        .order_by("pk")
        .first()
    )


def resolver_apartados_obligatorio(pedido):
    """Legacy name (deprecated). Usa ``sugerir_apartados_por_defecto``.

    Preservado para call sites que aún no migran; su semántica de "obligatorio
    con 400" ya no se aplica en el flujo POST onboarding (ahora el usuario
    selecciona cualquier almacén destino válido).
    """
    return sugerir_apartados_por_defecto(pedido)


def sugerir_apartados_por_defecto(pedido):
    """POST: sugiere el almacén ``APARTADOS`` (iexact) como destino default.

    A diferencia del nombre anterior NO lanza 400 si falta; devuelve el
    ``Almacen`` o ``None`` si no está configurado. El POST onboarding
    luego valida y — si falta tanto el body como la sugerencia — pide al
    usuario que seleccione un destino.
    """
    return resolver_apartados_safe(pedido.empresa_id, pedido.sucursal_id)


def armar_payload_vacio(con_catalogos=True, con_pedidos=True):
    """Esqueleto del GET onboarding cuando no hay contexto suficiente.

    El ``PickingService.onboarding_payload`` lo devuelve directamente si el
    usuario no tiene ``empresa``. Debe tener el mismo shape que el payload
    completo para que Next.js no dependa de si el backend sugiere datos o no:
    con ``?vista=detalle`` tampoco trae los catálogos (``con_catalogos=False``) y con
    ``?vista=catalogos`` no trae ``pedidos`` ni ``pedidos_truncado`` (``con_pedidos=False``).
    """
    catalogos = {
        **({"pedidos": [], "pedidos_truncado": False} if con_pedidos else {}),
        "operadores": [],
        "operadores_truncado": False,
        "almacenes": [],
        "almacenes_truncado": False,
        "almacenes_origen": [],
        "almacenes_origen_truncado": False,
        "almacenes_destino": [],
        "almacenes_destino_truncado": False,
    } if con_catalogos else {}
    return {
        **catalogos,
        "almacen_origen": None,
        "almacen_destino": None,
        "header": {
            "fecha_picking_sugerida": None,
            "folio_sugerido_preview": None,
            "tracker": {
                "pct_asignado_pedido": "0.0000",
                "pct_surtido_pedido": "0.0000",
                "total_prendas_pedido": "0",
                "total_asignado": "0",
                "total_surtido": "0",
            },
        },
        "pedido": None,
        "picking_detalle": [],
    }


LIMITE_PEDIDOS = 50
LIMITE_PEDIDOS_MAX = 500
# Tope de ``operadores`` y de cada lista de almacenes.
LIMITE_CATALOGO = 100


def pedidos_en_alcance(empresa, es_staff, sucursal_ids):
    """Pedidos de la empresa activa y, si no es staff, de ``sucursal_ids``, sin la regla
    de "por surtir": el alcance de ``pedidos_visibles`` y el de ``?ids=`` de
    ``pickings/onboarding/pedidos/`` (EC-1096)."""
    pedido_qs = Pedido.objects.filter(empresa=empresa)
    return pedido_qs if es_staff else pedido_qs.filter(sucursal_id__in=sucursal_ids)


def pedidos_visibles(empresa, es_staff, sucursal_ids):
    """Pedidos por surtir del usuario: la lista del onboarding y su ``?pedido=``."""
    return (
        pedidos_en_alcance(empresa, es_staff, sucursal_ids)
        # Activo, autorizado o en proceso, programado, no retenido y con algo surtible
        # pendiente (#823): misma regla que ``surtido-pedidos/?por_surtir=1`` (EC-988).
        # Va antes del tope, para que el corte cuente solo pedidos surtibles.
        .filter(pedidos_por_surtir_q())
        # ``empresa`` además de cliente/sucursal: ``armar_header_preview`` lee
        # ``pedido.empresa`` para el preview del folio, y sin esto era una
        # consulta suelta por petición.
        .select_related("cliente", "sucursal", "empresa")
        .order_by("-id")
    )


def almacenes_visibles(empresa, es_staff, sucursal_ids):
    """Almacenes del usuario: los catálogos y el origen y destino pedidos por id."""
    # ``codigo`` se repite entre sucursales: ``pk`` desempata para que el corte sea estable.
    # #1539: solo ``ACTIVO``, lo único que acepta el alta.
    almacenes_qs = Almacen.objects.filter(empresa=empresa, estatus=ALMACEN_ACTIVO).order_by("codigo", "pk")
    return almacenes_qs if es_staff else almacenes_qs.filter(sucursal_id__in=sucursal_ids)


def _fila_almacen(almacen):
    return {
        "id": almacen.pk,
        "codigo": almacen.codigo,
        "nombre": almacen.nombre,
        "sucursal": almacen.sucursal_id,
        "tipo_almacen": almacen.tipo_almacen,
        "permite_entrada": bool(getattr(almacen, "permite_entrada", False)),
        "permite_salida": bool(getattr(almacen, "permite_salida", False)),
        "permite_transferencia": bool(getattr(almacen, "permite_transferencia", False)),
    }


def _catalogo_almacenes(almacenes_qs):
    """``almacenes``, ``almacenes_origen`` y ``almacenes_destino``, cada uno con su propio
    tope y su ``*_truncado``: el flag se filtra antes del corte (EC-987). Si todos caben,
    origen y destino salen de la misma consulta; si no, cada uno hace la suya.

    ``almacenes`` trae los primeros por código y, además, los de origen y destino que no
    quepan ahí: el paso 2 del front busca en ella el nombre del almacén elegido. Por eso
    con recorte puede pasar del tope; ``almacenes_truncado`` dice si hubo más almacenes
    que el tope, antes de agregarlos.
    """
    filas, truncado = recortar(almacenes_qs, LIMITE_CATALOGO)
    primeros = [_fila_almacen(a) for a in filas]

    def con(flag):
        if truncado:
            filas_con_flag, recortado = recortar(almacenes_qs.filter(**{flag: True}), LIMITE_CATALOGO)
            subconjunto = [_fila_almacen(a) for a in filas_con_flag]
        else:
            subconjunto, recortado = [a for a in primeros if a[flag]], False
        # #1539: sin respaldo al catálogo completo; el alta rechazaría esos almacenes.
        return subconjunto, recortado

    origen, origen_truncado = con("permite_salida")
    destino, destino_truncado = con("permite_entrada")
    return {
        # Sin repetidos: los primeros y después los que solo están en origen o destino.
        "almacenes": list({a["id"]: a for a in (*primeros, *origen, *destino)}.values()),
        "almacenes_truncado": truncado,
        "almacenes_origen": origen,
        "almacenes_origen_truncado": origen_truncado,
        "almacenes_destino": destino,
        "almacenes_destino_truncado": destino_truncado,
    }


def cargar_catalogos(user, empresa, es_staff, sucursal_ids, pedido_qs, almacenes_qs, limite_pedidos=LIMITE_PEDIDOS,
                     con_pedidos=True):
    """Catálogos del paso 1 del GET onboarding: ``(payload, almacenes_por_sucursal)``.

    ``pedido_qs`` y ``almacenes_qs`` son los de ``pedidos_visibles`` y
    ``almacenes_visibles``, que el onboarding también usa para resolver los ids pedidos.
    ``con_pedidos=False`` (``?vista=catalogos``, EC-1097): sin ``pedidos`` ni
    ``pedidos_truncado`` y sin sus consultas.
    """
    pedidos, truncado = recortar(pedido_qs, limite_pedidos) if con_pedidos else ([], False)
    # Almacén sugerido por destino: una consulta para las sucursales de los 50, no una por pedido.
    almacenes_por_sucursal = almacenes_por_destino_de_sucursales(
        empresa.pk, {pedido.sucursal_id for pedido in pedidos}
    )
    # Surtido por programación de los 50 pedidos: una consulta agrupada.
    surtido = surtido_por_destino_de_pedidos([pedido.pk for pedido in pedidos])
    pedidos_payload = [
        {
            "id": pedido.id,
            "folio": pedido.folio,
            "cliente": pedido.cliente_id,
            "cliente_nombre": nombre_cliente_pedido(pedido),
            "sucursal": pedido.sucursal_id,
            "sucursal_nombre": getattr(pedido.sucursal, "nombre", None),
            "programaciones": programaciones_de(
                pedido, almacenes_por_sucursal[pedido.sucursal_id], surtido[pedido.pk]
            ),
        }
        for pedido in pedidos
    ]

    operadores_qs = (
        user.__class__.objects.filter(empresa=empresa, is_active=True)
        .order_by("first_name", "last_name", "email")
        .only("id", "first_name", "last_name", "email")
    )
    if not es_staff:
        # #1539: como ``sucursales_permitidas()``: la sucursal por omisión o el M2M.
        por_m2m = user.__class__.sucursales.through.objects.filter(
            usuario_id=OuterRef("pk"), sucursal_id__in=sucursal_ids
        )
        operadores_qs = operadores_qs.filter(Q(sucursal_default_id__in=sucursal_ids) | Exists(por_m2m))
    operadores, operadores_truncado = recortar(operadores_qs, LIMITE_CATALOGO)

    payload = {
        **({"pedidos": pedidos_payload, "pedidos_truncado": truncado} if con_pedidos else {}),
        "operadores": [
            {"id": operador.id, "nombre": nombre_para_mostrar_usuario(operador)} for operador in operadores
        ],
        "operadores_truncado": operadores_truncado,
        **_catalogo_almacenes(almacenes_qs),
    }
    return payload, almacenes_por_sucursal


def serializar_almacen(almacen):
    """Serializer ``dict`` inline para almacenes sugeridos (origen/destino)."""
    if almacen is None:
        return None
    return {
        "id": almacen.pk,
        "codigo": almacen.codigo,
        "nombre": almacen.nombre,
        "sucursal": almacen.sucursal_id,
    }


def sugerir_origen(pedido, destino):
    """Sugiere el almacén origen del GET onboarding: el ``ACTIVO`` con
    ``permite_salida`` de menor pk en la sucursal del pedido.

    Nunca APARTADOS ni EMBARQUE (con cualquier flag), que son destinos, ni
    ``destino``, porque el POST rechaza origen = destino con 400: sin otro
    candidato devuelve ``None``.
    """
    candidatos = Almacen.objects.filter(
        empresa_id=pedido.empresa_id,
        sucursal_id=pedido.sucursal_id,
        estatus=ALMACEN_ACTIVO,
        permite_salida=True,
    ).exclude(nombre__iexact=ALMACEN_POR_DESTINO["APARTADO"]).exclude(
        nombre__iexact=ALMACEN_POR_DESTINO["EMBARQUE"])
    if destino is not None:
        candidatos = candidatos.exclude(pk=destino.pk)
    return candidatos.order_by("pk").first()


def armar_header_preview(pedido):
    """Encabezado del onboarding: fecha sugerida + preview del folio picking."""
    fecha_picking_sugerida = timezone.now()
    folio_sugerido_preview = folio_preview(pedido.empresa, pedido.sucursal)
    return {
        "fecha_picking_sugerida": fecha_picking_sugerida.isoformat(),
        "folio_sugerido_preview": folio_sugerido_preview,
    }

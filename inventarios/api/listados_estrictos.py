"""Lectores estrictos de los listados de movimientos, traspasos y ubicaciones (EC-1038).

Los listados de EC-921/EC-986 ignoran un ``?ordering=`` o un ``?vista=`` que no
reconocen; estos tres responden 400 (``error_de_parametro``), como cualquier otro
filtro inválido: un cliente que pide un orden que no existe no recibe otro en
silencio. Encima de las piezas de ``nucleo.listados``, sin cambiarlas.
"""

from datetime import datetime, time, timedelta

from django.utils import timezone

from nucleo.kpis import error_de_parametro, rango_fechas
from nucleo.listados import OrdenamientoPorColumnas, PaginacionOpcionalDocumentada

VISTA_LISTA = "lista"


class OrdenamientoPorColumnasEstricto(OrdenamientoPorColumnas):
    """``OrdenamientoPorColumnas`` (nulos al final, desempate por ``id``, nombres de
    columna del front) que responde 400 si ``?ordering=`` trae un campo fuera de
    ``ordering_fields`` de la vista. Sólo valida en acciones sin ``{id}``: en el
    detalle el parámetro no ordena nada."""

    def get_ordering(self, request, queryset, view):
        if not getattr(view, "detail", False):
            validar_ordering(request, view, self.ordering_param)
        return super().get_ordering(request, queryset, view)


def validar_ordering(request, view, nombre="ordering"):
    """400 si ``?ordering=`` trae un campo fuera de ``view.ordering_fields``."""
    valor = request.query_params.get(nombre)
    if not valor:
        return
    campos = [c.strip() for c in valor.split(",") if c.strip()]
    invalidos = [c for c in campos if c.lstrip("-") not in set(view.ordering_fields)]
    if not campos or invalidos:
        raise error_de_parametro(
            nombre,
            f"Campo de orden inválido: {', '.join(invalidos) or valor}. "
            f"Admite: {', '.join(view.ordering_fields)} (con - para descendente).",
        )


class PaginacionEstricta(PaginacionOpcionalDocumentada):
    """``PaginacionOpcionalDocumentada`` que también valida ``offset`` sin ``limit``:
    inválido → 400; válido, se ignora (sin ``limit`` sigue el arreglo completo)."""

    def paginate_queryset(self, queryset, request, view=None):
        self.get_offset(request)
        return super().paginate_queryset(queryset, request, view)


def validar_parametros_ignorados(request, view):
    """``resumen/`` y ``filtros/`` no paginan, no ordenan ni cambian de fila: un
    ``ordering``, ``vista``, ``limit`` u ``offset`` válido se ignora; inválido → 400,
    como en el listado."""
    validar_ordering(request, view)
    vista_lista(request)
    paginacion = PaginacionEstricta()
    paginacion.get_limit(request)
    paginacion.get_offset(request)


def vista_lista(request):
    """``True`` con ``?vista=lista``; sin ``vista``, ``False``; otro valor → 400."""
    valor = (request.query_params.get("vista") or "").strip()
    if not valor:
        return False
    if valor != VISTA_LISTA:
        raise error_de_parametro("vista", f"Solo admite `{VISTA_LISTA}`.")
    return True


def valores_param(request, nombre, validos, mensaje):
    """``?{nombre}=A`` o ``?{nombre}=A,B`` → lista sin repetidos; vacío → ``None``.
    Un valor fuera de ``validos`` (sensible a mayúsculas, como las ``choices``) → 400."""
    valor = (request.query_params.get(nombre) or "").strip()
    if not valor:
        return None
    lista = list(dict.fromkeys(parte.strip() for parte in valor.split(",") if parte.strip()))
    if not lista or any(v not in validos for v in lista):
        raise error_de_parametro(nombre, mensaje)
    return lista


def inicio_del_dia(fecha):
    """Medianoche de ``fecha`` en la zona del proyecto (``TIME_ZONE``, hora de México)."""
    return timezone.make_aware(datetime.combine(fecha, time.min))


def filtrar_rango_fechas(request, qs, campo):
    """``?fecha_desde=``/``?fecha_hasta=`` (``YYYY-MM-DD``, inclusivos, días de México)
    sobre el ``DateTimeField`` ``campo``, como rango ``[desde 00:00, hasta+1 00:00)``:
    usa el índice de la columna (un ``__date`` no). Inválidas o invertidas → 400."""
    desde, hasta = rango_fechas(request)
    if desde:
        qs = qs.filter(**{f"{campo}__gte": inicio_del_dia(desde)})
    if hasta:
        qs = qs.filter(**{f"{campo}__lt": inicio_del_dia(hasta + timedelta(days=1))})
    return qs

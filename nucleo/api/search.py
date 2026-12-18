"""Buscador global federado: ``GET /api/v1/search/?q=``.

Consulta varias entidades a la vez y devuelve los resultados **agrupados por tipo**,
recortando cada grupo a los primeros ``limit``. Está pensado para el buscador del
header: filas ligeras para pintar un dropdown, no vistas de detalle.

Vive en ``nucleo`` porque es infraestructura transversal —cruza ventas, terceros,
producción, catálogo y finanzas—, igual que el resto de lo que comparten las apps
(middleware, mixins, catálogos). La ruta se declara en ``nucleo/urls.py``, junto a
las demás APIView de nucleo.

Añadir una entidad
------------------
Se añade una ``EntidadBuscable`` a ``REGISTRO``. Nada más: el resto del endpoint es
genérico. Cada unidad declara de dónde salen sus filas (``alcance``), qué campos son
CÓDIGO y cuáles NOMBRE, qué columnas hacen falta, cómo ordenar y cómo serializar.

Aislamiento multi-tenant
------------------------
``alcance`` NO reimplementa nada: compone el queryset base y el predicado reales que
ya usa el ViewSet de esa entidad (``ventas.scope`` / ``terceros.scope`` /
``produccion.scope``, o el helper de aislamiento de la vista en catálogo y
finanzas). La política de superusuario es, por lo tanto, exactamente la que cada
entidad ya tenía; este endpoint no inventa una.

Permisos
--------
``IsAuthenticated`` + aislamiento por tenant, como el resto de ``/api/v1/``, MÁS un
filtro de visibilidad por entidad: éste es el primer endpoint del backend que usa
``Usuario.tiene_permiso()``, que hasta ahora no tenía ningún llamador.

Cada ``EntidadBuscable`` declara sus ``permisos_visibilidad``; basta tener UNO para
que su grupo aparezca. La entidad que el usuario no puede ver **se omite entera de
la respuesta**, así que ``grupos`` puede traer menos elementos que el ``REGISTRO``. El
superusuario y el ``is_admin_empresa`` pasan solos, por el cortocircuito que hay
dentro de ``nucleo.permisos``: aquí no hay ni un ``is_superuser``.

Los permisos se resuelven en bloque UNA vez por petición
(``permisos_efectivos()``), no clave por clave: ver ``nucleo/permisos.py`` para el
porqué y para su equivalencia con ``Usuario.tiene_permiso()``.

Ojo con la distinción: esto es visibilidad de ENTIDAD (qué tipos ve el usuario). El
alcance de FILA (qué registros concretos) lo siguen decidiendo los ``scope.py``, y
son cosas independientes.

Estrategia de coincidencia
--------------------------
- Campos CÓDIGO (``folio``): ``istartswith`` — prefijo. Es lo que se espera al teclear
  un folio.
- Campos NOMBRE: ``icontains`` — subcadena. Se eligió ``icontains`` sobre
  ``TrigramSimilarity`` porque busca subcadena (lo que quiere un dropdown: "acme"
  debe encontrar "Comercial Acme SA"), porque es la forma que ya usa el filtro
  ``?q=`` de cotizaciones, y porque ordenar por ``similarity()`` obliga a recorrer
  toda la tabla para rankear —el índice GIN acelera el filtro, no el ORDER BY—.
- Id (``busca_por_id``, sólo cotización, que no tiene folio y el front pinta
  "#01850"; #1863): si ``q`` es un id (``nucleo.selectores.id_de_busqueda``: dígitos
  ASCII, con o sin "#" y ceros a la izquierda), esa fila del alcance va primero, por
  llave primaria, también con 2 caracteres.

Índices: cómo se ejecutan de verdad estos lookups
-------------------------------------------------
En PostgreSQL Django NO emite ``ILIKE``. Compila ambos lookups como::

    UPPER("tabla"."col"::text) LIKE UPPER('P-0%')     -- istartswith
    UPPER("tabla"."col"::text) LIKE UPPER('%acme%')   -- icontains

Un índice sobre la columna cruda no sirve a ese predicado: ni el btree de
``Pedido.folio`` (``db_index=True``) ni su ``_like`` (``varchar_pattern_ops``) ni un
GIN trigram sobre ``col``. La primera versión de este módulo se verificó con
``ILIKE`` escrito a mano —que sí usa el GIN crudo—, no con el SQL del ORM; con el
SQL real y ``SET LOCAL enable_seqscan = off`` el planner caía a Seq Scan.

Por eso los índices del buscador son de EXPRESIÓN sobre ``UPPER(col)`` (declarados
en el ``Meta.indexes`` de cada modelo):

- CÓDIGO: btree ``(UPPER(col)) text_pattern_ops``. ``text_pattern_ops`` es lo que
  permite al btree resolver ``LIKE 'prefijo%'`` con cualquier collation.
- NOMBRE: GIN ``(UPPER(col)) gin_trgm_ops`` (``pg_trgm`` ya está habilitada).

PostgreSQL guarda ``UPPER(col)`` de un ``varchar`` como ``upper((col)::text)``, que es
exactamente la expresión del ORM; el planner los empareja. Sólo existen en
PostgreSQL: SQLite no conoce los opclasses (ver
``nucleo.indices``).

Los resultados NO vienen rankeados por relevancia: cada grupo sale en el orden
natural de su entidad (el más reciente primero, o alfabético en clientes), salvo el
id exacto de una cotización, que va primero (``busca_por_id``). Rankear es el
siguiente paso, no éste.
"""

from dataclasses import dataclass
from typing import Any, Callable

from django.core.exceptions import ImproperlyConfigured
from django.db.models import BooleanField, Exists, F, OuterRef, Q, Value
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import permissions
from rest_framework.response import Response
from rest_framework.views import APIView

from catalogo.api.views import _alcance_empresa as _alcance_empresa_catalogo
from catalogo.models import ProductoVariante
from finanzas.api.views import _aplicar_scope_empresa as _aplicar_scope_empresa_finanzas
from finanzas.scope import por_sucursal as por_sucursal_finanzas
from finanzas.models import Factura
from nucleo.permisos import PermisosEfectivos, permisos_efectivos
from nucleo.selectores import id_de_busqueda, q_param
from nucleo.utils import entero_acotado
from produccion.scope import (
    ordenes_bordado_base,
    ordenes_bordado_visibles,
    ordenes_corte_manga_base,
    ordenes_corte_manga_visibles,
    ordenes_reflejante_base,
    ordenes_reflejante_visibles,
)
from terceros.scope import clientes_base, clientes_visibles, ve_clientes_sin_asignacion
from ventas.api.cotizaciones_listado import ETIQUETA_SIN_CLIENTE
from ventas.api.oportunidades import con_estado as oportunidades_con_estado
from ventas.scope import (
    cotizaciones_base,
    cotizaciones_visibles,
    oportunidades_base,
    oportunidades_visibles,
    pedidos_base,
    pedidos_visibles,
)

#: Por debajo de esto no se consulta nada y se devuelven los grupos vacíos (200).
LONGITUD_MINIMA_Q = 2

#: pg_trgm parte el texto en grupos de 3 caracteres: con menos de 3 no hay trigrama
#: que buscar y el GIN no puede acotar nada. Por eso, por debajo de este umbral se
#: consultan SÓLO los campos CÓDIGO, que van por btree y sí funcionan con prefijos
#: cortos. Así el buscador nunca emite una consulta que el
#: índice no pueda servir. Se expone en la respuesta: sin él, el frontend no puede
#: distinguir "escribe más" de "no hay resultados".
LONGITUD_MINIMA_NOMBRE = 3

LIMITE_POR_DEFECTO = 5
LIMITE_MAXIMO = 25

#: ``created_at`` es NULL-able en Pedido y en Cotizacion (se añadió después, y las
#: filas previas siguen en NULL). En PostgreSQL un DESC pone los NULL PRIMERO, así
#: que sin ``nulls_last`` el buscador encabezaría cada grupo con las filas legacy sin
#: fecha. Mismo criterio que ``PedidoViewSet.get_queryset()`` y
#: ``CotizacionViewSet._apply_filters()``.
ORDEN_RECIENTE = (F("created_at").desc(nulls_last=True), "-id")


@dataclass(frozen=True)
class EntidadBuscable:
    """Una unidad del buscador federado.

    ``alcance`` recibe el usuario autenticado y devuelve el queryset YA aislado por
    tenant; es el único punto que toca el aislamiento y siempre delega en el
    predicado real de la entidad.

    ``filas``, si se declara, sustituye a ``fila``: recibe el usuario y todos los
    objetos de la página, para la entidad que necesita resolver algo una vez por
    respuesta (p. ej. qué clientes puede ver el usuario) en vez de una vez por fila.

    ``condiciones_nombre`` son condiciones extra de nombre que no caben en
    ``campos_nombre`` (p. ej. comparar contra una columna solo si el usuario la puede
    ver): cada una recibe ``q`` y devuelve un ``Q`` que puede usar las anotaciones
    del ``alcance``. Se combinan con OR y con el mismo mínimo de caracteres.

    ``campos_only`` son las columnas que ``fila()`` necesita. Se aplican con
    ``.only()`` para no arrastrar filas completas —``Pedido`` tiene ~70 columnas,
    varias de ellas ``TextField``— en un endpoint que se dispara por pulsación.

    ``permisos_visibilidad`` son las claves del catálogo que dejan ver ESTA entidad
    en el buscador: basta UNA. Declararlas es OBLIGATORIO: una tupla vacía dejaría
    la entidad invisible para todo el mundo —también para el superusuario, porque
    ``alguno()`` sobre una tupla vacía es ``False`` antes de mirar el cortocircuito—
    y eso parecería un queryset roto en vez de un olvido. Se comprueba al importar,
    debajo del ``REGISTRO``.

    ``busca_por_id``: la entidad sin folio que el front identifica por "#<id>" (#1863).
    Si ``q`` es un id, ``buscar()`` pone primero esa fila del ``alcance``.
    """

    tipo: str
    etiqueta: str
    alcance: Callable[[Any], Any]
    fila: Callable[[Any], dict] | None = None
    filas: Callable[[Any, list], list[dict]] | None = None
    campos_codigo: tuple[str, ...] = ()
    campos_nombre: tuple[str, ...] = ()
    condiciones_nombre: tuple[Callable[[str], Q], ...] = ()
    campos_only: tuple[str, ...] = ()
    permisos_visibilidad: tuple[str, ...] = ()
    orden: tuple[Any, ...] = ()
    busca_por_id: bool = False

    def visible_para(self, permisos: PermisosEfectivos) -> bool:
        """``True`` si ``permisos`` incluye AL MENOS UNA de ``permisos_visibilidad``.

        Recibe un ``PermisosEfectivos`` ya resuelto —no el usuario— porque la vista
        lo construye UNA vez por petición y lo reutiliza para todas las entidades.
        Preguntar aquí clave por clave con ``tiene_permiso()`` costaba hasta tres
        consultas por clave y ``any()`` sólo corta al acertar: quien fallaba muchas
        pagaba ~30 consultas por búsqueda, en un endpoint que se dispara por
        pulsación.

        No hay ningún ``is_superuser`` aquí a propósito: el cortocircuito de
        superusuario y ``is_admin_empresa`` vive dentro del resolutor.
        """
        return permisos.alguno(self.permisos_visibilidad)

    def predicado(self, q: str) -> Q | None:
        """``Q`` combinado: prefijo en los CÓDIGO, subcadena en los NOMBRE.

        Devuelve ``None`` —y NO un ``Q()`` vacío— cuando ningún campo aplica. Es
        deliberado: ``filter(Q())`` no filtra nada y devolvería la tabla entera del
        alcance del usuario, que es exactamente lo que un buscador no debe hacer.
        """
        condicion = Q()
        aplicado = False
        for campo in self.campos_codigo:
            condicion |= Q(**{f"{campo}__istartswith": q})
            aplicado = True
        if len(q) >= LONGITUD_MINIMA_NOMBRE:
            for campo in self.campos_nombre:
                condicion |= Q(**{f"{campo}__icontains": q})
                aplicado = True
            for condicion_nombre in self.condiciones_nombre:
                condicion |= condicion_nombre(q)
                aplicado = True
        return condicion if aplicado else None

    def buscar(self, user, q: str, limite: int) -> tuple[list, bool]:
        """Devuelve ``(filas, hay_mas)`` para esta entidad.

        Se piden ``limite + 1`` filas para saber si hay más sin pagar un ``COUNT``
        aparte: en un dropdown basta con señalar que la lista está recortada.

        Con ``busca_por_id`` y un ``q`` que es id, antes va una consulta por llave
        primaria sobre el mismo ``alcance``: esa fila encabeza el grupo y la de nombre
        (si ``q`` alcanza para ella) la excluye y pide las que faltan, así ``hay_mas``
        sigue siendo exacto. Un ``q`` que no es id no cambia nada (#1863).
        """
        pk = id_de_busqueda(q) if self.busca_por_id else None
        condicion = self.predicado(q)
        if condicion is None and pk is None:
            return [], False
        objetos = []
        if pk is not None:
            objetos = list(self._preparar(self.alcance(user).filter(pk=pk)))
        if condicion is not None:
            qs = self.alcance(user).filter(condicion)
            if objetos:
                qs = qs.exclude(pk=pk)
            objetos += list(self._preparar(qs)[: limite + 1 - len(objetos)])
        hay_mas = len(objetos) > limite
        if self.filas is not None:
            return self.filas(user, objetos[:limite]), hay_mas
        return [self.fila(obj) for obj in objetos[:limite]], hay_mas

    def _preparar(self, qs):
        """Las columnas (``campos_only``) y el orden de la entidad."""
        if self.campos_only:
            qs = qs.only(*self.campos_only)
        if self.orden:
            qs = qs.order_by(*self.orden)
        return qs


def _solo_empresa_activa(qs, user):
    """El buscador nunca mezcla empresas (#1034, EC-798): aunque el catálogo dé
    alcance global al superusuario, aquí esos grupos se acotan a su empresa
    activa; sin empresa, nada. Bordado/reflejante/corte ya se acotan así en
    ``produccion.scope`` (EC-880); el filtro queda como cinturón de seguridad."""
    empresa_id = getattr(user, "empresa_id", None)
    return qs.filter(empresa_id=empresa_id) if empresa_id else qs.none()


def _texto(valor) -> str | None:
    """Normaliza a ``None`` los vacíos: varias de estas columnas son ``blank=True``."""
    if valor is None:
        return None
    valor = str(valor).strip()
    return valor or None


def _fila_pedido(pedido) -> dict:
    # ``Pedido.folio`` es NULL-able: un pedido en BORRADOR todavía no pasó por
    # ``_asignar_folio()``. Si además coincide por los campos NOMBRE, la fila
    # llegaría al dropdown con la línea principal vacía; por eso ``titulo`` cae al
    # nombre del cliente. ``codigo`` sí se queda en ``None``: no hay folio que dar.
    cliente = _texto(pedido.cliente_razon_social) or _texto(pedido.cliente_nombre)
    folio = _texto(pedido.folio)
    return {
        "tipo": "pedido",
        "id": pedido.pk,
        "codigo": folio,
        "titulo": folio or cliente,
        "subtitulo": cliente if folio else None,
        "estatus": pedido.get_estatus_display(),
    }


def _fila_cliente(cliente) -> dict:
    return {
        "tipo": "cliente",
        "id": cliente.pk,
        "codigo": None,
        "titulo": _texto(cliente.nombre) or _texto(cliente.razon_social),
        "subtitulo": _texto(cliente.razon_social) or _texto(cliente.correo),
        "estatus": None,
    }


def _fila_producto(variante) -> dict:
    sku = _texto(variante.sku)
    producto_nombre = _texto(variante.producto.nombre)
    return {
        "tipo": "producto",
        "id": variante.pk,
        "codigo": sku,
        "titulo": sku or producto_nombre,
        "subtitulo": producto_nombre,
        "estatus": None,
    }


def _fila_factura(factura) -> dict:
    cliente = _texto(factura.cliente.razon_social) or _texto(factura.cliente.nombre)
    codigo = _texto(factura.folio)
    return {
        "tipo": "factura",
        "id": factura.pk,
        "codigo": codigo,
        "titulo": codigo or cliente,
        "subtitulo": cliente if codigo else None,
        "estatus": factura.get_estatus_display(),
    }


def _fila_cotizacion(cotizacion) -> dict:
    # ``Cotizacion`` no tiene folio (se confirmó contra el modelo): ``codigo`` va en
    # ``None`` a propósito y la identidad viaja en ``id``, que es como la referencia
    # hoy el resto de la API (el filtro ``?q=`` numérico busca por ``id``, y este
    # buscador también desde #1863). Por id sale también la cotización sin cliente:
    # ``titulo`` cae a "Sin cliente", la etiqueta del listado, y nunca va vacío.
    cliente = cotizacion.cliente
    return {
        "tipo": "cotizacion",
        "id": cotizacion.pk,
        "codigo": None,
        "titulo": (
            _texto(getattr(cliente, "razon_social", None))
            or _texto(getattr(cliente, "nombre", None))
            or ETIQUETA_SIN_CLIENTE
        ),
        "subtitulo": _texto(cotizacion.oc),
        "estatus": cotizacion.get_estatus_display(),
    }


def _nombre_oportunidad(oportunidad, cliente_visible: bool) -> tuple[str, str | None]:
    """``(titulo, subtitulo)`` con la misma regla que el resto de la app.

    Título: el título, el nombre del cliente (solo si el usuario lo ve), el contacto
    o ``"Oportunidad #<id>"``. Subtítulo: el siguiente de esa misma cadena que no
    repita el título; con título de contacto o de respaldo es ``None``, como en los
    demás grupos.
    """
    titulo = _texto(oportunidad.titulo)
    # Razón social como etiqueta principal (EC-810), con respaldo en el nombre corto (#1201).
    cliente = (
        (_texto(oportunidad.cliente.razon_social) or _texto(oportunidad.cliente.nombre))
        if cliente_visible and oportunidad.cliente_id else None
    )
    contacto = _texto(oportunidad.nombre_contacto)
    if titulo:
        candidatos = (cliente, contacto)
    elif cliente:
        titulo, candidatos = cliente, (contacto,)
    elif contacto:
        titulo, candidatos = contacto, ()
    else:
        titulo, candidatos = f"Oportunidad #{oportunidad.pk}", ()
    subtitulo = next((c for c in candidatos if c and c.casefold() != titulo.casefold()), None)
    return titulo, subtitulo


def _oportunidades_buscables(user):
    """Alcance de ``OportunidadViewSet`` con ``estado`` y ``cliente_visible`` anotados.

    ``cliente_visible`` sigue la regla de los seguimientos
    (``terceros.scope.clientes_visibles_entre``): el superusuario y el admin de empresa
    ven todos los clientes, también los dados de baja; el resto, ``clientes_visibles``.
    Va como subconsulta dentro de la misma consulta: sirve para buscar por el nombre
    del cliente y para nombrar la fila, sin consultas aparte.
    """
    qs = oportunidades_con_estado(
        oportunidades_visibles(oportunidades_base().select_related("cliente"), user)
    )
    if ve_clientes_sin_asignacion(user):
        visible = Value(True, output_field=BooleanField())
    else:
        visible = Exists(clientes_visibles(clientes_base(), user).filter(pk=OuterRef("cliente_id")))
    return qs.annotate(cliente_visible=visible)


def _filas_oportunidad(user, oportunidades) -> list[dict]:
    # ``estado`` y ``cliente_visible`` vienen anotados (``_oportunidades_buscables``).
    filas = []
    for oportunidad in oportunidades:
        titulo, subtitulo = _nombre_oportunidad(oportunidad, oportunidad.cliente_visible)
        filas.append({
            "tipo": "oportunidad",
            "id": oportunidad.pk,
            "codigo": None,
            "titulo": titulo,
            "subtitulo": subtitulo,
            "estatus": oportunidad.estado,
        })
    return filas


def _fila_orden_bordado(orden) -> dict:
    # ``folio_bordado`` es NOT NULL y único: siempre hay código y título. El
    # subtítulo junta el folio del pedido y el cliente —tomado de las columnas
    # snapshot del propio pedido, el mismo criterio que la fila de pedido— y se
    # degrada a la parte que exista (``Pedido.folio`` es NULL-able).
    pedido = orden.pedido
    cliente = _texto(pedido.cliente_razon_social) or _texto(pedido.cliente_nombre)
    partes = [p for p in (_texto(pedido.folio), cliente) if p]
    folio = _texto(orden.folio_bordado)
    return {
        "tipo": "orden_bordado",
        "id": orden.pk,
        "codigo": folio,
        "titulo": folio,
        "subtitulo": " · ".join(partes) or None,
        # Etiqueta legible, como las demás entidades: el valor crudo es un entero
        # (1–8) que no significa nada fuera del backend.
        "estatus": orden.get_estatus_bordado_display(),
    }


def _fila_orden_reflejante(orden) -> dict:
    # Misma forma que ``_fila_orden_bordado``: ``folio_reflejante`` es NOT NULL y
    # único; el subtítulo junta folio del pedido y cliente (snapshot del pedido) y
    # se degrada a la parte que exista.
    pedido = orden.pedido
    cliente = _texto(pedido.cliente_razon_social) or _texto(pedido.cliente_nombre)
    partes = [p for p in (_texto(pedido.folio), cliente) if p]
    folio = _texto(orden.folio_reflejante)
    return {
        "tipo": "orden_reflejante",
        "id": orden.pk,
        "codigo": folio,
        "titulo": folio,
        "subtitulo": " · ".join(partes) or None,
        "estatus": orden.get_estatus_reflejante_display(),
    }


def _fila_orden_corte_manga(orden) -> dict:
    # Misma forma que ``_fila_orden_bordado``. ``folio_ocm`` es NOT NULL y único.
    pedido = orden.pedido
    cliente = _texto(pedido.cliente_razon_social) or _texto(pedido.cliente_nombre)
    partes = [p for p in (_texto(pedido.folio), cliente) if p]
    folio = _texto(orden.folio_ocm)
    return {
        "tipo": "orden_corte_manga",
        "id": orden.pk,
        "codigo": folio,
        "titulo": folio,
        "subtitulo": " · ".join(partes) or None,
        "estatus": orden.get_estatus_corte_display(),
    }


#: Orden del registro = orden de los grupos en la respuesta.
REGISTRO: tuple[EntidadBuscable, ...] = (
    EntidadBuscable(
        tipo="pedido",
        etiqueta="Pedidos",
        # ``pedidos_base()`` es el MISMO queryset que usa ``PedidoViewSet``: si
        # mañana gana un filtro, el buscador lo hereda en vez de divergir.
        alcance=lambda user: pedidos_visibles(pedidos_base(), user),
        fila=_fila_pedido,
        campos_codigo=("folio",),
        # ``cliente_nombre``/``cliente_razon_social`` son columnas SNAPSHOT del propio
        # ``pedidos`` (no FKs), así que no hay JOIN y los índices GIN sobre
        # ``UPPER(col)`` son suyos.
        campos_nombre=("cliente_nombre", "cliente_razon_social"),
        campos_only=("folio", "cliente_nombre", "cliente_razon_social", "estatus"),
        # Un pedido se ve desde muchos módulos: CRM lo vende, WMS lo surte,
        # Compras lo abastece, Mesa de Control lo autoriza y Producción trabaja
        # sus órdenes. Cualquiera de esas secciones basta para encontrarlo.
        permisos_visibilidad=(
            "R-CRM-PEDIDOS",
            "R-WMS-PEDIDOS",
            "R-COMPRAS-PEDIDOS",
            "R-MESACONTROL-PEDIDOS",
            "R-PRODUCCION-OP", "R-PRODUCCION-OB",
            "R-PRODUCCION-OR",
            "R-PRODUCCION-CM",
            "R-COMPRAS-OC",
            "R-WMS-PICKING",
        ),
        orden=ORDEN_RECIENTE,
    ),
    EntidadBuscable(
        tipo="orden_bordado",
        etiqueta="Órdenes de bordado",
        # Mismo predicado que ``OrdenBordadoViewSet`` (``produccion.scope``):
        # empresa, ``activo=True`` y, para quien no es admin, sólo sus sucursales.
        # ``select_related("pedido")``: la fila lee folio y cliente del pedido.
        alcance=lambda user: _solo_empresa_activa(ordenes_bordado_visibles(
            ordenes_bordado_base().select_related("pedido"), user
        ), user),
        fila=_fila_orden_bordado,
        # Sólo por su propio folio. El folio del pedido y el cliente aparecen en
        # el subtítulo, pero NO se buscan: el pedido ya tiene su propio grupo.
        #
        # El folio va como NOMBRE (subcadena), no como CÓDIGO (prefijo): el
        # formato real es ``2026-OB-00017`` —año delante—, así que lo que se
        # teclea (``OB-00017``, ``00017``) está en medio. Consecuencia: con
        # menos de ``LONGITUD_MINIMA_NOMBRE`` caracteres el grupo llega vacío,
        # igual que clientes y cotizaciones.
        campos_nombre=("folio_bordado",),
        campos_only=(
            "folio_bordado",
            "estatus_bordado",
            "pedido__folio",
            "pedido__cliente_nombre",
            "pedido__cliente_razon_social",
        ),
        # Sólo la SECCIÓN, sin el código de módulo ``R-PRODUCCION``: en el
        # frontend el código de módulo no abre las secciones con regla propia, y
        # tanto el listado como el detalle de OB exigen ``R-PRODUCCION-OB``. Con
        # el de módulo, el buscador mostraría órdenes que el usuario no puede
        # abrir.
        permisos_visibilidad=("R-PRODUCCION-OB",),
        # ``fecha_inicio`` es ``auto_now_add`` y NOT NULL, así que ``nulls_last``
        # no cambia nada hoy; se deja por coherencia con ``ORDEN_RECIENTE``.
        orden=(F("fecha_inicio").desc(nulls_last=True), "-id"),
    ),
    EntidadBuscable(
        tipo="orden_reflejante",
        etiqueta="Órdenes de reflejante",
        # Misma plantilla que la orden de bordado. Alcance de
        # ``OrdenReflejanteViewSet`` (``produccion.scope``).
        alcance=lambda user: _solo_empresa_activa(ordenes_reflejante_visibles(
            ordenes_reflejante_base().select_related("pedido"), user
        ), user),
        fila=_fila_orden_reflejante,
        # Sólo por su folio, como NOMBRE (subcadena): el formato real es
        # ``2026-OR-00006`` —año delante—, así que el prefijo no serviría.
        campos_nombre=("folio_reflejante",),
        campos_only=(
            "folio_reflejante",
            "estatus_reflejante",
            "pedido__folio",
            "pedido__cliente_nombre",
            "pedido__cliente_razon_social",
        ),
        # Sólo la SECCIÓN: el frontend abre las órdenes de reflejante con
        # ``R-PRODUCCION-OR``; ``R-PRODUCCION`` no las abre.
        permisos_visibilidad=("R-PRODUCCION-OR",),
        orden=(F("fecha_inicio").desc(nulls_last=True), "-id"),
    ),
    EntidadBuscable(
        tipo="orden_corte_manga",
        etiqueta="Órdenes de corte de manga",
        # Misma plantilla que la orden de bordado. Alcance de
        # ``OrdenesCorteMangaViewSet`` (``produccion.scope``).
        alcance=lambda user: _solo_empresa_activa(ordenes_corte_manga_visibles(
            ordenes_corte_manga_base().select_related("pedido"), user
        ), user),
        fila=_fila_orden_corte_manga,
        # Sólo por su folio, como NOMBRE (subcadena): el formato real es
        # ``2026-CM-00005`` —año delante y serie ``CM``, no ``OCM``—.
        # Excepción: el respaldo de la generación automática (hoy desactivada,
        # ``ventas/api/views.py`` ``_generar_ordenes_corte_manga``) crea folios
        # ``OCM-<folio pedido>``; esas filas SÍ coincidirían buscando el folio
        # del pedido. Hoy no hay ninguna en la BD.
        campos_nombre=("folio_ocm",),
        campos_only=(
            "folio_ocm",
            "estatus_corte",
            "pedido__folio",
            "pedido__cliente_nombre",
            "pedido__cliente_razon_social",
        ),
        # Sólo la SECCIÓN: el frontend abre las órdenes de corte de manga con
        # ``R-PRODUCCION-CM``; ``R-PRODUCCION`` no las abre.
        permisos_visibilidad=("R-PRODUCCION-CM",),
        orden=(F("fecha_inicio").desc(nulls_last=True), "-id"),
    ),
    EntidadBuscable(
        tipo="cliente",
        etiqueta="Clientes",
        alcance=lambda user: clientes_visibles(clientes_base(), user),
        fila=_fila_cliente,
        campos_nombre=("nombre", "razon_social", "correo"),
        campos_only=("nombre", "razon_social", "correo"),
        # Además de CRM, Mesa de Control ve y edita clientes, y Contabilidad los
        # consulta para facturar. Sin esas dos, el rol Mesa-de-control se quedaba
        # sin ver en el buscador clientes que sí puede abrir y editar. En
        # Contabilidad la lectura es jerárquica (EC-746): el código de módulo
        # ``R-CONTABILIDAD`` abre también la sección de clientes, en el frontend y
        # en ``clientes-contabilidad/``.
        permisos_visibilidad=(
            "R-CRM-CLIENTES",
            "R-MESACONTROL-CLIENTES",
            "R-CONTABILIDAD-CLIENTES",
            "R-CONTABILIDAD",
        ),
        orden=("nombre", "id"),
    ),
    EntidadBuscable(
        tipo="cotizacion",
        etiqueta="Cotizaciones",
        # ``select_related("cliente")``: la fila muestra el nombre del cliente y es
        # además donde se busca. Sin esto habría un N+1 por resultado.
        alcance=lambda user: cotizaciones_visibles(
            cotizaciones_base().select_related("cliente"), user
        ),
        fila=_fila_cotizacion,
        # No tiene folio: se busca a través del cliente relacionado y por id (#1863:
        # "1850", "#01850", el "folio" que pinta el front; va primero, por llave
        # primaria). Los dos campos los sirven los mismos índices GIN ``UPPER(col)``
        # de ``clientes``.
        campos_nombre=("cliente__nombre", "cliente__razon_social"),
        campos_only=("oc", "estatus", "cliente__nombre", "cliente__razon_social"),
        busca_por_id=True,
        # Mezcla códigos de SECCIÓN y de MÓDULO a propósito. En este catálogo son
        # cadenas planas —``tiene_permiso("R-CRM")`` NO implica
        # ``R-CRM-COTIZACIONES``—, así que incluir el de módulo amplía la regla a
        # quien puede entrar al módulo aunque no tenga la sección. Es la política
        # acordada, no un descuido.
        permisos_visibilidad=(
            "R-CRM-COTIZACIONES",
            "R-CRM",
            "R-MESACONTROL-COTI",
            "R-MESACONTROL",
        ),
        orden=ORDEN_RECIENTE,
    ),
    EntidadBuscable(
        tipo="producto",
        etiqueta="Productos",
        # ``_alcance_empresa`` es el mismo helper que usa ``ProductoVarianteViewSet``
        # (``catalogo/api/views.py``). El ViewSet real NO filtra ``activo=True`` en
        # su queryset base; aquí sí se agrega explícito, a propósito: un catálogo
        # descontinuado no debe aparecer en un buscador de uso diario.
        alcance=lambda user: _solo_empresa_activa(_alcance_empresa_catalogo(
            ProductoVariante.objects.filter(activo=True), user
        ), user).select_related("producto"),
        fila=_fila_producto,
        # ``sku`` real (``10808015XG``: modelo + color + talla) empieza por lo que
        # se teclea: va por prefijo.
        #
        # Índices: con q de 2 caracteres sólo se consulta el sku y lo sirve el
        # btree ``UPPER(sku)`` de ``catalogo.ProductoVariante``. Desde 3
        # caracteres el predicado es ``sku OR nombre OR producto.nombre``: un OR
        # que cruza ``variantes_producto`` y ``productos`` sólo se puede evaluar
        # después del JOIN, así que ningún índice de una sola tabla se usa —ni
        # el btree de sku ni los GIN ``UPPER(nombre)`` de las dos tablas;
        # verificado con EXPLAIN forzado—. Misma limitación conocida que factura.
        campos_codigo=("sku",),
        campos_nombre=("nombre", "producto__nombre"),
        campos_only=("sku", "nombre", "producto__nombre"),
        # OJO: ``R-CATALOGO-PRODUCTOS`` todavía NO existe en el catálogo de
        # permisos (BD). Hasta que producto decida qué clave(s) gobiernan el
        # catálogo, sólo superusuario y ``is_admin_empresa`` ven este grupo.
        permisos_visibilidad=("R-CATALOGO-PRODUCTOS",),
        orden=("producto__nombre", "sku"),
    ),
    EntidadBuscable(
        tipo="factura",
        etiqueta="Facturas",
        # ``_aplicar_scope_empresa`` es el mismo helper que usa ``FacturaViewSet``
        # (``finanzas/api/views.py``). Ese ViewSet NO filtra ``activo=True`` en su
        # queryset base; aquí sí se agrega explícito, a propósito (mismo criterio
        # que ``producto``): una factura cancelada/soft-deleted no debe aparecer
        # en un buscador de uso diario.
        alcance=lambda user: por_sucursal_finanzas(_aplicar_scope_empresa_finanzas(
            Factura.objects.filter(activo=True).select_related("cliente"), user
        ), user, "sucursal"),
        fila=_fila_factura,
        # El folio real es ``FAC-<consecutivo>``: empieza por lo que se teclea, así
        # que va por prefijo (CÓDIGO), como el de pedido.
        #
        # Índices: con q de 2 caracteres sólo se consulta el folio y lo sirve el
        # btree ``UPPER(folio)`` de ``finanzas.Factura``. Desde 3 caracteres el
        # predicado es ``folio OR cliente.nombre OR cliente.razon_social``: un OR
        # que cruza ``facturas`` y ``clientes`` sólo se puede evaluar después del
        # JOIN, así que NI ese btree NI los GIN ``UPPER(col)`` de ``clientes`` se
        # usan (verificado con EXPLAIN forzado). Es una limitación conocida del
        # OR único de ``EntidadBuscable.predicado()``, pendiente.
        campos_codigo=("folio",),
        campos_nombre=("cliente__nombre", "cliente__razon_social"),
        campos_only=("folio", "estatus", "cliente__nombre", "cliente__razon_social"),
        # La sección y el código de módulo: en Contabilidad la lectura es
        # jerárquica (EC-746). ``R-CONTABILIDAD`` lee todo Finanzas y
        # ``R-CONTABILIDAD-FACTURACION`` sólo la facturación, igual en el frontend
        # que en ``facturas/``.
        permisos_visibilidad=("R-CONTABILIDAD-FACTURACION", "R-CONTABILIDAD"),
        orden=("-fecha_emision", "-id"),
    ),
    EntidadBuscable(
        tipo="oportunidad",
        etiqueta="Oportunidades",
        # Alcance de ``OportunidadViewSet`` (``ventas.scope``): el vendedor ve las
        # suyas, el admin de empresa las de su empresa. ``estado`` (Cotizada/Ganada)
        # se anota con dos EXISTS que solo corren para las filas que se devuelven.
        alcance=_oportunidades_buscables,
        filas=_filas_oportunidad,
        # Subcadena en título y contacto; los sirven los GIN ``UPPER(col)`` de
        # ``ventas.Oportunidad``. Y en el nombre del cliente, solo si el usuario lo ve:
        # buscar por un cliente oculto revelaría que existe.
        campos_nombre=("titulo", "nombre_contacto"),
        condiciones_nombre=(lambda q: (
            Q(cliente__nombre__icontains=q) | Q(cliente__razon_social__icontains=q)
        ) & Q(cliente_visible=True),),
        campos_only=("titulo", "nombre_contacto", "etapa", "cliente__nombre", "cliente__razon_social"),
        # La clave de la sección de oportunidades más el módulo ``R-CRM`` de respaldo:
        # en este catálogo son cadenas planas y quien ya entra al módulo la ve.
        permisos_visibilidad=("R-CRM-OPORTUNIDADES", "R-CRM"),
        orden=ORDEN_RECIENTE,
    ),
)

# Una entidad sin ``permisos_visibilidad`` no la vería NADIE, superusuario incluido:
# ``alguno()`` sobre una tupla vacía devuelve ``False`` sin llegar al cortocircuito.
# Eso es un olvido al registrar la entidad, no una política, así que revienta al
# importar en vez de convertirse en una entidad que nunca aparece y se depura
# buscando el fallo en el queryset.
_SIN_PERMISOS = [entidad.tipo for entidad in REGISTRO if not entidad.permisos_visibilidad]
if _SIN_PERMISOS:
    raise ImproperlyConfigured(
        "Entidades del buscador sin ``permisos_visibilidad``, que las haría "
        f"invisibles para todos: {', '.join(_SIN_PERMISOS)}"
    )

# Cada entidad declara exactamente uno de ``fila`` o ``filas``: con las dos, ``buscar()``
# usaría ``filas`` en silencio y ``fila`` quedaría muerta.
_FILA_AMBIGUA = [entidad.tipo for entidad in REGISTRO if (entidad.fila is None) == (entidad.filas is None)]
if _FILA_AMBIGUA:
    raise ImproperlyConfigured(
        f"Entidades del buscador sin ``fila`` ni ``filas``, o con las dos: {', '.join(_FILA_AMBIGUA)}"
    )


class BusquedaGlobalAPIView(APIView):
    """Buscador federado del header. Sólo lectura."""

    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        operation_id="busqueda_global",
        description=(
            "Busca en varias entidades a la vez y devuelve los resultados agrupados "
            "por tipo. Con `q` por debajo de la longitud mínima devuelve los grupos "
            "vacíos, no un error. Los campos de nombre requieren `longitud_minima_"
            "nombre` caracteres; por debajo sólo se consultan los de código. "
            "Las cotizaciones también se buscan por id (dígitos ASCII, con o sin `#` "
            "y con ceros a la izquierda, desde 2 caracteres): esa coincidencia va "
            "primera en su grupo. "
            "`grupos` sólo incluye las entidades que el usuario tiene permiso de "
            "ver, así que puede traer menos grupos que entidades hay."
        ),
        parameters=[
            OpenApiParameter(
                "q",
                OpenApiTypes.STR,
                description=f"Texto a buscar. Mínimo {LONGITUD_MINIMA_Q} caracteres.",
            ),
            OpenApiParameter(
                "limit",
                OpenApiTypes.INT,
                description=(
                    f"Resultados por grupo. Por defecto {LIMITE_POR_DEFECTO}, "
                    f"tope {LIMITE_MAXIMO}."
                ),
            ),
        ],
        responses=OpenApiTypes.OBJECT,
    )
    def get(self, request):
        q = q_param(request)
        limite = entero_acotado(
            request.query_params.get("limit"),
            por_defecto=LIMITE_POR_DEFECTO,
            minimo=1,
            maximo=LIMITE_MAXIMO,
        )
        suficiente = len(q) >= LONGITUD_MINIMA_Q
        # Los permisos se resuelven UNA vez por petición y se reutilizan para las
        # entidades: 1 consulta en total, o 0 si es superusuario/admin.
        permisos = permisos_efectivos(request.user)

        grupos = []
        for entidad in REGISTRO:
            # Visibilidad por permisos: la entidad que el usuario no puede ver se
            # OMITE del todo —no se consulta y no sale como grupo vacío—, para que
            # el frontend no pinte "Pedidos: sin resultados" a quien no tiene
            # acceso a pedidos. Se evalúa también con ``q`` corta, para que el
            # conjunto de secciones que ve un usuario sea siempre el mismo.
            if not entidad.visible_para(permisos):
                continue
            if suficiente:
                resultados, hay_mas = entidad.buscar(request.user, q, limite)
            else:
                resultados, hay_mas = [], False
            grupos.append(
                {
                    "tipo": entidad.tipo,
                    "etiqueta": entidad.etiqueta,
                    "resultados": resultados,
                    "hay_mas": hay_mas,
                }
            )

        return Response(
            {
                "q": q,
                "limit": limite,
                "longitud_minima": LONGITUD_MINIMA_Q,
                # Umbral real de los campos de nombre: por debajo de él sólo se
                # buscan códigos, así que un grupo sin campos de código sale vacío
                # aunque ``q`` supere ``longitud_minima``.
                "longitud_minima_nombre": LONGITUD_MINIMA_NOMBRE,
                "grupos": grupos,
            }
        )

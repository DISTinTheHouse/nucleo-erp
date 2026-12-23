"""Resolución de permisos efectivos en bloque, para consultarlos muchas veces.

``Usuario.tiene_permiso(clave)`` responde por UNA clave y gasta hasta tres consultas
en hacerlo. Eso está bien para un gate puntual, pero el buscador global pregunta por
16 claves en cada petición y ``any()`` sólo corta al ACERTAR: quien falla muchas
—Compras, Mesa de Control— pagaba ~30 consultas por búsqueda, y el buscador se
dispara con cada pulsación.

``permisos_efectivos(user)`` resuelve el conjunto entero en **1 consulta** (0 para
superusuario y admin de empresa) y devuelve un objeto que responde por pertenencia en
O(1), sin volver a tocar la BD.

Quién lo usa
------------
Este módulo es el ÚNICO cálculo en bloque del repo. Lo consumen el buscador global
(``nucleo.api.search``, para decidir qué entidades ve el usuario) y la lista de
permisos efectivos que la API de login manda al frontend (``LoginAPIView`` y
``UsuarioSerializer.get_permisos``, vía ``.claves()``). Antes cada uno de esos dos
tenía su propia copia del cálculo, con la misma precedencia escrita tres veces.

Equivalencia con ``tiene_permiso()``
------------------------------------
Es una reimplementación DELIBERADA, no una refactorización: ``tiene_permiso()`` se
queda intacto como referencia canónica para preguntar por UNA clave, y este módulo
replica su precedencia sin tocarlo. Quedan por tanto dos definiciones de la misma
regla —ésta en bloque y aquélla por clave—, y lo único que impide que se separen son
las pruebas de ``nucleo/tests.py``, que comparan ambas rutas caso por caso
(superusuario y admin con y sin DENY, DENY que gana al rol, GRANT sin rol, rol
inactivo y fallo simple).

La precedencia replicada, en el mismo orden:

1. ``is_superuser`` -> tiene todo.
2. ``is_admin_empresa`` -> tiene todo.
3. Override DENY -> no lo tiene, aunque un rol se lo conceda.
4. Rol ACTIVO que lo concede -> lo tiene.
5. Override GRANT -> lo tiene.
6. Si no, no lo tiene.

Los pasos 3-5 colapsan en ``(rol ∪ grant) - deny``, que da el mismo resultado porque
el DENY gana en ambas formulaciones.

Dos detalles de fidelidad que es fácil perder de vista:

- Empresa (#1038): sólo cuentan los roles (``UsuarioRol.empresa``) y overrides
  (``UsuarioPermiso.empresa``) de la empresa ACTIVA del usuario; un override sin
  empresa es global. La sucursal del override no se evalúa. ``tiene_permiso()``
  ya no tiene cálculo propio: delega aquí.
- Un ``tipo`` de override que no sea ni ``grant`` ni ``deny`` no cuenta como ninguno
  de los dos, igual que en ``tiene_permiso()``, que consulta cada uno por separado.
"""

from django.core.exceptions import ImproperlyConfigured
from django.db.models import CharField, F, Q, Value
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import SAFE_METHODS, BasePermission
from seguridad.models import Rol, UsuarioPermiso


class PermisosEfectivos:
    """Conjunto de claves ya resuelto. ``clave in permisos`` no consulta nada.

    ``todo=True`` representa al superusuario y al admin de empresa: contienen
    cualquier clave sin necesidad de haber leído el catálogo.
    """

    __slots__ = ("_todo", "_claves")

    def __init__(self, todo: bool, claves: frozenset):
        self._todo = todo
        self._claves = claves

    def __contains__(self, clave: str) -> bool:
        return self._todo or clave in self._claves

    def alguno(self, claves) -> bool:
        """``True`` si tiene AL MENOS UNA de ``claves``.

        Con ``claves`` vacío devuelve ``False`` incluso para superusuario: no hay
        ninguna clave que consultar. Quien reciba la lista de fuera debe validar
        que no venga vacía por descuido.
        """
        return any(clave in self for clave in claves)

    def claves(self) -> list:
        """Lista ordenada de las claves CONCRETAS que tiene el usuario.

        Para superusuario y admin de empresa devuelve ``[]``: no se leyó el
        catálogo porque lo tienen todo, y ése es justo el contrato que la API de
        login lleva publicando (el frontend los trata como "tienen todo" al ver la
        lista vacía). No confundir con "no tiene permisos": para eso está
        ``__contains__``.
        """
        return sorted(self._claves)

    def __repr__(self):  # pragma: no cover - ayuda al depurar
        if self._todo:
            return "<PermisosEfectivos: todo>"
        return f"<PermisosEfectivos: {len(self._claves)} claves>"


#: Marca de las filas de rol en la consulta única de ``permisos_efectivos``. Más
#: larga que ``UsuarioPermiso.tipo`` (``max_length=10``): ningún override puede
#: traerla y confundirse con un permiso de rol.
_DE_ROL = "__rol_activo__"


def permisos_efectivos(user) -> PermisosEfectivos:
    """Permisos efectivos del usuario, en 1 consulta (0 si es superusuario/admin)."""
    # Pasos 1 y 2: cortocircuito idéntico al de ``tiene_permiso()``. No se lee el
    # catálogo porque la respuesta es ``True`` para cualquier clave.
    if getattr(user, "is_superuser", False) or getattr(user, "is_admin_empresa", False):
        return PermisosEfectivos(todo=True, claves=frozenset())

    # Sin usuario autenticado no hay nada que resolver. ``tiene_permiso()`` no cubre
    # este caso (reventaría con ``AnonymousUser``); aquí se falla cerrado.
    if not getattr(user, "is_authenticated", False):
        return PermisosEfectivos(todo=False, claves=frozenset())

    # UNA consulta (``UNION ALL``) con las dos fuentes, cada fila ``(tipo, clave)``:
    # - los overrides del usuario, grants y denies, con su ``tipo``;
    # - lo que conceden sus roles ACTIVOS, marcados con ``_DE_ROL``.
    # Antes eran dos consultas; ésta se paga en cada lectura protegida por código
    # (``LecturaPorCodigo``), así que un viaje a la BD menos por petición.
    concedidos = set()
    denegados = set()
    empresa_id = getattr(user, "empresa_id", None)
    overrides = user.overrides_permisos.filter(
        Q(empresa__isnull=True) | Q(empresa_id=empresa_id)
    ).annotate(t=F("tipo"), c=F("permiso__clave")).values_list("t", "c")
    de_roles = user.asignaciones_roles.filter(
        rol__estatus=Rol.Estatus.ACTIVO, empresa_id=empresa_id
    ).annotate(
        t=Value(_DE_ROL, output_field=CharField()), c=F("rol__permisos__clave"),
    ).values_list("t", "c")
    for tipo, clave in overrides.union(de_roles, all=True):
        if tipo == _DE_ROL:
            # Se descartan los NULL que produce el LEFT JOIN cuando un rol no
            # tiene permisos asignados. Se compara contra ``None`` y no por
            # veracidad: una clave vacía es un dato absurdo, pero
            # ``tiene_permiso("")`` la encontraría, y aquí se replica su
            # decisión, no se corrige.
            if clave is not None:
                concedidos.add(clave)
        elif tipo == UsuarioPermiso.TIPO_DENY:
            denegados.add(clave)
        elif tipo == UsuarioPermiso.TIPO_GRANT:
            concedidos.add(clave)

    return PermisosEfectivos(todo=False, claves=frozenset(concedidos - denegados))


def permisos_efectivos_precargados(user) -> PermisosEfectivos:
    """Misma regla que ``permisos_efectivos`` leyendo ``overrides_permisos`` y
    ``asignaciones_roles__rol__permisos`` ya precargados con ``prefetch_related``
    (0 consultas por usuario). Para listados; sin precarga hace las mismas
    consultas que la versión normal por cada usuario."""
    if getattr(user, "is_superuser", False) or getattr(user, "is_admin_empresa", False):
        return PermisosEfectivos(todo=True, claves=frozenset())

    concedidos = set()
    denegados = set()
    empresa_id = getattr(user, "empresa_id", None)
    for ov in user.overrides_permisos.all():
        if ov.empresa_id is not None and ov.empresa_id != empresa_id:
            continue
        if ov.tipo == UsuarioPermiso.TIPO_DENY:
            denegados.add(ov.permiso.clave)
        elif ov.tipo == UsuarioPermiso.TIPO_GRANT:
            concedidos.add(ov.permiso.clave)
    for asignacion in user.asignaciones_roles.all():
        if asignacion.empresa_id == empresa_id and asignacion.rol.estatus == Rol.Estatus.ACTIVO:
            concedidos.update(p.clave for p in asignacion.rol.permisos.all() if p.clave is not None)

    return PermisosEfectivos(todo=False, claves=frozenset(concedidos - denegados))


# ---------------------------------------------------------------------------
# Lecturas protegidas por código (#1020)
# ---------------------------------------------------------------------------

_ATRIBUTO_PETICION = "_permisos_efectivos_peticion"


def permisos_de_la_peticion(request):
    """``permisos_efectivos(request.user)`` una sola vez por petición."""
    permisos = getattr(request, _ATRIBUTO_PETICION, None)
    if permisos is None:
        permisos = permisos_efectivos(request.user)
        setattr(request, _ATRIBUTO_PETICION, permisos)
    return permisos


def exigir_codigo(request, *codigos):
    """``403`` si el usuario no tiene ninguno de ``codigos`` (basta uno), con la regla de
    ``permisos_efectivos``: superusuario y admin de empresa pasan sin consultar. Para las
    escrituras que exigen su código dentro de la acción, antes de leer el body o de buscar
    el objeto (#1896). Mismo texto que las copias privadas de ``wms``, ``compras`` y
    ``produccion``. Sin códigos es un error de configuración, no un endpoint abierto."""
    if not codigos:
        raise ImproperlyConfigured("exigir_codigo necesita al menos un código.")
    permisos = permisos_de_la_peticion(request)
    if not any(c in permisos for c in codigos):
        raise PermissionDenied(f"No tienes permiso para esta acción ({' o '.join(codigos)}).")


class EscrituraPorCodigoMixin:
    """Alta, edición (PUT y PATCH) y baja de un ViewSet con su código (#1946, #1960), exigido
    al entrar a la acción: antes de leer el body o de buscar el objeto, como en clientes
    (#1896). El ViewSet declara ``codigos_escritura`` con las claves ``create``, ``update`` y
    ``destroy``; basta uno de los códigos de cada tupla. Las lecturas no cambian."""

    codigos_escritura = {}

    def create(self, request, *args, **kwargs):
        exigir_codigo(request, *self.codigos_escritura.get("create", ()))
        return super().create(request, *args, **kwargs)

    def update(self, request, *args, **kwargs):  # ``partial_update`` llama a ``update``
        exigir_codigo(request, *self.codigos_escritura.get("update", ()))
        return super().update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        exigir_codigo(request, *self.codigos_escritura.get("destroy", ()))
        return super().destroy(request, *args, **kwargs)


class SoloAdministradoresEscriben(BasePermission):
    """Leer, cualquier usuario con sesión; escribir, solo el superusuario o el administrador
    de la empresa (#1946). El alcance por empresa lo sigue poniendo cada ViewSet."""

    message = "Solo un administrador de la empresa puede hacer este cambio."

    def has_permission(self, request, view):
        user = request.user
        if not (user and user.is_authenticated):
            return False
        return request.method in SAFE_METHODS or user.is_superuser or bool(getattr(user, "is_admin_empresa", False))


class LecturaPorCodigo(BasePermission):
    """Exige uno de los códigos ``R-*`` que el ViewSet declara por acción.

    El ViewSet declara ``codigos_lectura = {"list": (...), "retrieve": (...), ...}``.
    Falla cerrado (#1108): una ``APIView`` (sin ``action`` ni ``action_map``) se niega,
    y una lectura (GET/HEAD) no declarada también, salvo que esté en
    ``acciones_sin_codigo``. Las escrituras no declaradas siguen con su propia regla.
    Un ViewSet sin acción para el método pasa, para que DRF responda 405 sin ejecutar
    nada, y ``metadata`` (``OPTIONS`` sin preflight) también: describe campos, no
    datos (#1505). La sesión la sigue pidiendo ``IsAuthenticated``. Superusuario y admin de empresa pasan siempre
    (``permisos_efectivos``). Mismos códigos que la ruta del frontend: el backend
    deja de depender de ella como único control (#1020).
    """

    message = "No tienes permiso para consultar esta información."

    def has_permission(self, request, view):
        accion = getattr(view, "action", None)
        if accion is None:
            return hasattr(view, "action_map")
        if accion == "metadata":
            return True
        codigos = getattr(view, "codigos_lectura", {}).get(accion)
        if not codigos:
            return request.method not in SAFE_METHODS or accion in getattr(view, "acciones_sin_codigo", ())
        permisos = permisos_de_la_peticion(request)
        return any(c in permisos for c in codigos)


class RequiereCodigo(BasePermission):
    """Exige uno de los códigos de ``view.codigos_requeridos`` en TODA petición.

    Para ``APIView``, donde ``LecturaPorCodigo`` no sirve: ahí ``view.action`` no
    existe y aquélla deja pasar todo. Misma regla de resolución (``permisos_efectivos``:
    superusuario y admin de empresa pasan, sólo cuentan roles y overrides de la
    empresa activa, el DENY gana). Falla cerrado: una vista sin códigos, o con algo
    que no sea una tupla/lista/conjunto de strings, es un error de configuración, no
    un endpoint abierto (EC-875). Un string suelto se recorrería letra por letra:
    nadie normal pasaría y el superusuario sí, así que el error pasaría inadvertido.
    """

    message = "No tienes permiso para consultar esta información."

    def has_permission(self, request, view):
        codigos = getattr(view, "codigos_requeridos", None)
        if (
            not isinstance(codigos, (tuple, list, set, frozenset))
            or not codigos
            or not all(isinstance(c, str) for c in codigos)
        ):
            raise ImproperlyConfigured(
                f"{type(view).__name__} usa RequiereCodigo sin declarar codigos_requeridos "
                "como tupla, lista o conjunto de códigos."
            )
        permisos = permisos_de_la_peticion(request)
        return any(c in permisos for c in codigos)


# Códigos de lectura de CRM (#1020). Mismos que ``routePermissions.ts`` del frontend y
# que el buscador global (``nucleo.api.search``).
CODIGOS_PEDIDO_NEUTRO = (
    # ``/orders/[id]``: desde ahí se abren la cotización y el cliente del pedido.
    "R-CRM-PEDIDOS", "R-WMS-PEDIDOS", "R-COMPRAS-PEDIDOS", "R-MESACONTROL-PEDIDOS",
    "R-PRODUCCION-OB", "R-PRODUCCION-OR", "R-PRODUCCION-CM", "R-PRODUCCION-OP",
    "R-COMPRAS-OC", "R-WMS-PICKING", "R-WMS-PACKING", "R-WMS-ENVIO",
)
CODIGOS_COTIZACIONES = ("R-CRM", "R-CRM-COTIZACIONES", "R-MESACONTROL", "R-MESACONTROL-COTI")
# Stock digital (``/ventas/stock-digital/``): solo Vendedores (CRM) y Mesa de Control.
CODIGOS_STOCK_DIGITAL = (
    "R-CRM", "R-CRM-COTIZACIONES", "R-CRM-PEDIDOS",
    "R-MESACONTROL", "R-MESACONTROL-COTI", "R-MESACONTROL-PEDIDOS",
)
# Pedidos programados de Mesa de Control (``/operations/scheduled-orders``, EC-1048):
# el código de la pantalla y el del módulo, como las demás rutas de ``/operations``.
CODIGOS_PEDIDOS_PROGRAMADOS = ("R-MESACONTROL", "R-MESACONTROL-PEDIDOS")
# Pedidos (#1740): los códigos de las rutas del frontend que leen ``/ventas/pedidos/``.
# Las pantallas de pedidos de Ventas, Mesa de Control, WMS y Compras: sus KPIs,
# indicadores, opciones de filtros y exportación. El detalle y lo que cuelga de él
# (cotización, trazabilidad, documentos, stock) son ``/orders/[id]``
# (``CODIGOS_PEDIDO_NEUTRO``).
CODIGOS_PEDIDOS = ("R-CRM-PEDIDOS", "R-MESACONTROL-PEDIDOS", "R-WMS-PEDIDOS", "R-COMPRAS-PEDIDOS")
# El listado lo leen además los selectores de pedido: la OC (``R-COMPRAS-OC``), el
# resurtido de pre-órdenes (``C-PRODUCCION-OP``), facturación y CxC (su código de
# sección o ``R-CONTABILIDAD``) y los movimientos de inventario (``R-CONFIGURACION``).
CODIGOS_PEDIDOS_LISTADO = (
    *CODIGOS_PEDIDOS, "R-COMPRAS-OC", "C-PRODUCCION-OP",
    "R-CONTABILIDAD-FACTURACION", "R-CONTABILIDAD-CXC", "R-CONTABILIDAD", "R-CONFIGURACION",
)
CODIGOS_OPORTUNIDADES = ("R-CRM", "R-CRM-OPORTUNIDADES")
CODIGOS_CLIENTES = (
    # CRM (clientes, y el selector de las cotizaciones/oportunidades), Mesa de Control
    # y Contabilidad (clientes contables y la cartera, que usa el listado de clientes).
    "R-CRM", "R-CRM-CLIENTES", "R-CRM-COTIZACIONES",
    "R-MESACONTROL", "R-MESACONTROL-CLIENTES",
    "R-CONTABILIDAD", "R-CONTABILIDAD-CLIENTES", "R-CONTABILIDAD-CXC",
)
# ``clientes/selector/`` (EC-1141): los de ``CODIGOS_CLIENTES`` más los de las pantallas de
# Finanzas que filtran o eligen cliente con él. CxC y cobros son una sección
# (``R-CONTABILIDAD-CXC``, ya incluido); notas de crédito y pagos sólo se leen con
# ``R-CONTABILIDAD`` (ya incluido); falta Facturación. Constante aparte: el listado,
# el detalle y los KPIs de clientes siguen con ``CODIGOS_CLIENTES``.
CODIGOS_CLIENTES_SELECTOR = (*CODIGOS_CLIENTES, "R-CONTABILIDAD-FACTURACION")
# Escrituras de clientes (#1896): los códigos con que el frontend muestra el alta, la
# edición y la baja (``CustomerList``, ``QuickActions``). ``ClienteViewSet`` y la
# herramienta ``create_cliente`` del asistente los exigen con ``exigir_codigo``.
CODIGO_CLIENTES_CREAR = "C-CRM-CLIENTES"
CODIGO_CLIENTES_EDITAR = "E-CRM-CLIENTES"
CODIGO_CLIENTES_BORRAR = "D-CRM-CLIENTES"
# Escrituras de proveedores (#1960): el front usa la misma lista en Compras y en
# Configuración, cada una con sus códigos; basta uno.
CODIGOS_PROVEEDORES_ESCRITURA = {
    "create": ("C-COMPRAS-PROV", "C-CONFIGURACION"),
    "update": ("E-COMPRAS-PROV", "E-CONFIGURACION"),
    "destroy": ("D-COMPRAS-PROV", "D-CONFIGURACION"),
}
# Escrituras de monedas y de series y folios (#1946): los códigos con que el front muestra
# sus botones en Configuración.
CODIGOS_CONFIGURACION_ESCRITURA = {
    "create": ("C-CONFIGURACION",), "update": ("E-CONFIGURACION",), "destroy": ("D-CONFIGURACION",),
}

# Planeación (EC-875): tablero de rotación y necesidades de materia prima leen ventas,
# clientes, existencias y BOM. Mismo código que la regla de módulo ``/manufacturing``
# de ``routePermissions.ts``; el catálogo no tiene código de sección de Planeación.
CODIGOS_PLANEACION = ("R-PRODUCCION",)

# Lecturas de producción (#1133): el código de módulo ``R-PRODUCCION`` o el de la
# sección. El de módulo basta para no dejar fuera a quien hoy entra al módulo sin
# los códigos de sección (decisión de negocio, beta de producción).
# EC-899: lectura plana; ``R-PRODUCCION`` solo abre el módulo (frontend), cada
# sección pide su propio código.
CODIGOS_PRODUCCION_OP = ("R-PRODUCCION-OP",)
CODIGOS_PRODUCCION_OB = ("R-PRODUCCION-OB",)
CODIGOS_PRODUCCION_OR = ("R-PRODUCCION-OR",)
CODIGOS_PRODUCCION_CM = ("R-PRODUCCION-CM",)
# Pre-órdenes, Fabricación Especial (pedidos especiales) y variantes de producción
# alimentan el alta de OP (EC-1046): el mismo código que sus rutas en
# ``routePermissions.ts`` (``/manufacturing/pre-orders`` y ``/special-orders``), el de
# crear una OP. Hasta EC-1046 bastaba con estar autenticado.
CODIGOS_PRODUCCION_ALTA_OP = ("C-PRODUCCION-OP",)

# Lecturas de WMS Embarque y Envíos (EC-986): lectura plana, el código de la sección
# en ``routePermissions.ts`` (``/wms/packing`` y ``/wms/shipping``). ``R-WMS`` solo abre
# el módulo.
CODIGOS_WMS_PACKING = ("R-WMS-PACKING",)
CODIGOS_WMS_ENVIO = ("R-WMS-ENVIO",)
# Avance de surtido por pedido (``/wms/surtido-pedidos/``, #1868): los códigos de las dos
# pantallas del front que lo leen, Pedidos de almacén (``/wms/orders``: pestañas, detalle,
# ``filtros/`` y ``resumen/``) y Avance de surtido (``/wms/order-fulfillment``: listado y
# detalle). Uno basta para todas las lecturas: ``filtros/`` y ``resumen/`` no dan nada que
# el listado no dé ya. Hasta #1868 bastaba la sesión.
CODIGOS_WMS_SURTIDO_PEDIDOS = ("R-WMS-PEDIDOS", "R-WMS-PICKING")

# Recepciones (#1510): lectura plana, con los códigos de las rutas del frontend que las
# leen. La lista, sus filtros, el resumen por pestaña y los KPIs: Recepciones de WMS
# (``/wms/receipts``) y de Compras (``/procurement/purchase-order-receipts``).
CODIGOS_RECEPCIONES = ("R-WMS-RECEPCIONES", "R-COMPRAS-RECEP")
# El detalle se abre además desde Calidad y los encuadres RFID (``R-WMS-RECEPCIONES``),
# la OC (``R-COMPRAS-OC``), la OP y sus salidas a maquila (``R-PRODUCCION-OP``), las
# órdenes de bordado y reflejante (``R-PRODUCCION-OB`` y ``-OR``), el detalle del pedido
# (``/orders/[id]``: ``CODIGOS_PEDIDO_NEUTRO``) y la bitácora de documentos (``/system``).
CODIGOS_RECEPCION_DETALLE = tuple(dict.fromkeys(
    (*CODIGOS_RECEPCIONES, *CODIGOS_PEDIDO_NEUTRO, "R-CORE", "R-CORE-REPORTES")
))
# Movimientos de inventario, traspasos y ubicaciones (EC-1038): sus listados, filtros y
# resumen viven en Configuración (``/config``, ``R-CONFIGURACION`` en ``routePermissions.ts``);
# los formularios de alta de movimiento y traspaso que leen las ubicaciones también.
CODIGOS_CONFIGURACION = ("R-CONFIGURACION",)
# El detalle de un movimiento del ledger se abre además desde el pedido (``/orders/[id]``,
# donde cabe también la OC), la OC (``R-COMPRAS-OC``, ya en ``CODIGOS_PEDIDO_NEUTRO``) y la
# bitácora de documentos (``/system``).
CODIGOS_MOVIMIENTO_DETALLE = tuple(dict.fromkeys(
    (*CODIGOS_CONFIGURACION, *CODIGOS_PEDIDO_NEUTRO, "R-CORE", "R-CORE-REPORTES")
))
# El detalle de un traspaso, además, desde el surtido (``/wms/picking``), el pedido y la
# bitácora de documentos.
CODIGOS_TRANSFERENCIA_DETALLE = tuple(dict.fromkeys(
    (*CODIGOS_CONFIGURACION, "R-WMS-PICKING", *CODIGOS_PEDIDO_NEUTRO, "R-CORE", "R-CORE-REPORTES")
))
# Alta de traspaso manual (#1821): mueve inventario. El código con que el front muestra
# "Nuevo traspaso" (``StockTransfersView``, en Configuración); ``R-CONFIGURACION`` solo lee.
CODIGO_TRANSFERENCIA_ALTA = "C-CONFIGURACION"
# Alta y su onboarding: los códigos de "Nuevo surtido" (EC-987), "Nuevo embarque" y
# "Nuevo envío" en el front.
CODIGO_WMS_PICKING_ALTA = "C-WMS-PICKING"
CODIGO_WMS_PACKING_ALTA = "C-WMS-PACKING"
CODIGO_WMS_ENVIO_ALTA = "C-WMS-ENVIO"

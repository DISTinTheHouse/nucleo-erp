from django.db import IntegrityError, transaction
from django.db.models import Sum, Count, Model, Q, F, Value, DecimalField
from django.db.models.functions import Coalesce
from django.utils import timezone
from datetime import datetime, timedelta
from decimal import Decimal

from rest_framework import filters, mixins, serializers as drf_serializers, status
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import SAFE_METHODS, BasePermission, IsAuthenticated

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema

from nucleo.borrado import ERRORES_DE_BORRADO, BorradoConDependencias, mensaje_borrado_protegido
from nucleo.kpis import error_de_parametro
from nucleo.listados import BusquedaSoloListadoFilter
from nucleo.selectores import (
    PARAM_ACTIVO, PARAM_Q, PaginacionSelectorPadron, filtro_activo, ids_filtro, ids_param, q_param,
    respuesta_selector,
)
from nucleo.permisos import permisos_de_la_peticion, permisos_efectivos
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import GenericViewSet
from django_filters.rest_framework import DjangoFilterBackend

from hr.models import (
    NOMINA_VIGENTE,
    fecha_local,
    Puesto,
    Empleado,
    Area,
    Contrato,
    Turno,
    Calendario,
    Asistencia,
    ControlHoras,
    Vacaciones,
    PermisoAusencia,
    Incidencia,
    Evaluacion,
    Capacitacion,
    Nomina,
    NominaDetalle,
    Productividad,
)

from hr.api.serializers import (
    CAMPOS_EMPLEADO_SELECTOR,
    EmpleadoSelectorSerializer,
    PuestoSelectorSerializer,
    PuestoSerializer,
    EmpleadoSerializer,
    AreaSerializer,
    ContratoSerializer,
    TurnoSerializer,
    CalendarioSerializer,
    AsistenciaSerializer,
    ControlHorasSerializer,
    VacacionesSerializer,
    PermisoAusenciaSerializer,
    IncidenciaSerializer,
    EvaluacionSerializer,
    CapacitacionSerializer,
    NominaSerializer,
    ProductividadSerializer,
)


FILTER_BACKENDS = [DjangoFilterBackend, BusquedaSoloListadoFilter, filters.OrderingFilter]
# Con qué se busca a un empleado (#1802): el ``q`` de ``empleados/selector/`` y el
# ``?search=`` de los documentos de un empleado (contratos, asistencias, nóminas...).
# Nunca CURP, RFC ni NSS. El ``select_related("empleado")`` de cada listado ya hace el
# JOIN: buscar por él no agrega JOIN, DISTINCT ni consultas.
CAMPOS_BUSQUEDA_EMPLEADO = ('numero_empleado', 'nombre', 'apellido_paterno', 'apellido_materno')
BUSQUEDA_POR_EMPLEADO = tuple(f'empleado__{campo}' for campo in CAMPOS_BUSQUEDA_EMPLEADO)


class ChecadaYaRegistradaError(APIException):
    """La entrada o la salida del día ya está registrada; se corrige editando el registro."""
    status_code = status.HTTP_409_CONFLICT
    default_code = "checada_ya_registrada"


class ChecadaInvalidaError(APIException):
    """400 de una checada con cuerpo ``{"detail": "<texto>"}``.

    Un ``ValidationError`` de DRF envolvería el texto en una lista; las acciones
    del checador responden ``detail`` como texto.
    """
    status_code = status.HTTP_400_BAD_REQUEST
    default_code = "checada_invalida"


class NominaPeriodoDuplicadoError(APIException):
    """``generar_periodo`` chocaría con nóminas vigentes del mismo periodo; no se crea nada."""
    status_code = status.HTTP_409_CONFLICT
    default_code = "nomina_periodo_duplicado"


MENSAJE_ENTRADA_YA_REGISTRADA = (
    "La entrada de este empleado para esta fecha ya está registrada. "
    "Para corregirla, edita el registro de asistencia."
)
MENSAJE_FALTA_REGISTRADA = (
    "El empleado tiene una falta registrada para esta fecha. "
    "Para reemplazarla, edita el registro de asistencia."
)
MENSAJE_SALIDA_YA_REGISTRADA = (
    "La salida de este empleado para esta fecha ya está registrada. "
    "Para corregirla, edita el registro de asistencia."
)


ACCIONES_EDICION = ('update', 'partial_update')


class PermisoRH(BasePermission):
    """Todo ``/api/v1/hr/`` (EC-1150; antes sólo nóminas, #401): R-RH consulta (también
    selectores y dashboard), E-RH crea, edita y ejecuta las demás acciones, D-RH borra.
    En las vistas con ``EdicionConDRHMixin`` editar pasa con E-RH o D-RH, y el mixin
    decide cuál pide cada cambio. Superusuario y admin de empresa pasan siempre."""

    def has_permission(self, request, view):
        accion = getattr(view, 'action', None)
        if request.method in SAFE_METHODS:
            claves = ('R-RH',)
        elif accion == 'destroy':
            claves = ('D-RH',)
        elif accion in ACCIONES_EDICION and isinstance(view, EdicionConDRHMixin):
            claves = ('E-RH', 'D-RH')
        else:
            claves = ('E-RH',)
        return permisos_de_la_peticion(request).alguno(claves)


def _exigir_d_rh(request, accion):
    """403 sin D-RH, para un cambio que el PATCH/PUT mezcla con la edición normal
    (E-RH) y que el frontend sólo ofrece con D-RH."""
    if 'D-RH' not in permisos_de_la_peticion(request):
        raise PermissionDenied(f'{accion} requiere el permiso D-RH.')


def _campos_que_cambian(obj, datos):
    """Campos de ``datos`` (``validated_data``) con un valor distinto al guardado en
    ``obj``. Una FK se compara por id, sin leerla; lo que no es columna del modelo
    (``detalles`` de la nómina) siempre cuenta como cambio."""
    cambian = set()
    for campo, valor in datos.items():
        columna = getattr(obj._meta.get_field(campo), 'attname', None)
        nuevo = valor.pk if isinstance(valor, Model) else valor
        if columna is None or getattr(obj, columna) != nuevo:
            cambian.add(campo)
    return cambian


class EdicionConDRHMixin:
    """Edición (PUT/PATCH) con cambios que el frontend sólo ofrece con D-RH.

    ``cambios_d_rh`` los declara por vista. Los que son sólo una transición (dar de
    baja, justificar...) bastan con D-RH; cambiar cualquier otro campo pide E-RH, y los
    dos si vienen juntos. Se valida, se compara y se guarda sobre la fila bloqueada: con
    una lectura sin bloqueo, otra petición podía cambiar el estado antes del ``save()``,
    que reescribe todas las columnas."""

    def filter_queryset(self, queryset):
        queryset = super().filter_queryset(queryset)
        if self.action in ACCIONES_EDICION:
            # ``of=("self",)``: sólo la fila editada, no las del ``select_related``.
            queryset = queryset.select_for_update(of=('self',))
        return queryset

    def update(self, request, *args, **kwargs):
        with transaction.atomic():
            return super().update(request, *args, **kwargs)

    def cambios_d_rh(self, actual, datos):
        """``[(acción para el mensaje, campos de la transición)]``; ``actual`` es la fila
        guardada. Sin campos, el cambio pide además E-RH."""
        return []

    def perform_update(self, serializer):
        actual, datos = serializer.instance, serializer.validated_data
        transicion = set()
        for accion, campos in self.cambios_d_rh(actual, datos):
            _exigir_d_rh(self.request, accion)
            transicion.update(campos)
        if 'E-RH' not in permisos_de_la_peticion(self.request) and _campos_que_cambian(actual, datos) - transicion:
            raise PermissionDenied('Editar otros datos del registro requiere el permiso E-RH.')
        serializer.save()


class BajaPorEdicionMixin(EdicionConDRHMixin):
    """Dar de baja con un PATCH/PUT de ``activo`` es lo mismo que el ``DELETE``: también
    D-RH. Reactivar lo pide sólo donde el frontend lo ofrece, con D-RH
    (``reactivar_exige_d_rh``); en los demás sigue siendo una edición (E-RH)."""

    registro = None  # "un empleado", para el mensaje
    reactivar_exige_d_rh = False

    def cambios_d_rh(self, actual, datos):
        despues = datos.get('activo', actual.activo)
        if actual.activo and not despues:
            return [(f'Dar de baja {self.registro}', ('activo',))]
        if despues and not actual.activo and self.reactivar_exige_d_rh:
            return [(f'Reactivar {self.registro}', ('activo',))]
        return []


class SoftDeleteDestroyMixin:
    """
    Siempre soft-delete. Orden de prioridad:
    1) instance.soft_delete() (StatusLifecycleModel)
    2) instance.activo = False + save() (si tiene campo 'activo')
    3) instance.delete() con ProtectedError → 409 con el texto compartido de
       ``nucleo.borrado`` (último recurso, no rompe; #1714, #1715)
    """

    def perform_destroy(self, instance):
        if hasattr(instance, "soft_delete") and callable(getattr(instance, "soft_delete")):
            instance.soft_delete()
            return
        if hasattr(instance, "activo"):
            instance.activo = False
            instance.save(update_fields=["activo", "actualizado_en"] if hasattr(instance, "actualizado_en") else ["activo"])
            return
        try:
            instance.delete()
        except ERRORES_DE_BORRADO as exc:
            raise BorradoConDependencias(mensaje_borrado_protegido(exc)) from exc


PARAM_IDS_SELECTOR = OpenApiParameter("ids", OpenApiTypes.STR, description=(
    "Ids separados por comas (máx. 500), para resolver la etiqueta de lo ya elegido. "
    "Regresa cada id de la empresa activa, activo o no, sin aplicar `q` ni los demás "
    "filtros; sin `limit` todos caben en una página."
))


def _selector_de_la_empresa(view, qs, buscar, serializer_class, filtros=()):
    """``selector/`` de RH (EC-1036) con el contrato de EC-886 (``nucleo.selectores``):
    ``q``, ``limit``, ``offset`` e ``ids``, siempre paginado; ``limit=all`` es una sola
    página con todo (``PaginacionSelectorPadron``, #1670).

    Sólo la empresa activa del usuario, también la del superusuario, y vacío sin
    ella, como el resto de RH. Con ``?ids=`` regresa esos, activos o no, sin aplicar
    ``q`` ni los demás filtros. ``buscar(q)`` es el ``Q`` de la búsqueda; cada
    ``lector(request)`` de ``filtros`` lee y valida su parámetro (400 si es inválido)
    y devuelve el ``dict`` del ``filter``, vacío si no viene. No pasa por
    ``filter_queryset``: el ``?search=`` del listado busca en más columnas."""
    request = view.request
    # Se validan siempre, también con ``ids``: un parámetro inválido es 400.
    ids = ids_param(request)
    q = q_param(request)
    condiciones = {}
    for lector in filtros:
        condiciones.update(lector(request))
    empresa = getattr(request.user, "empresa", None)
    if not empresa:
        qs = qs.none()
    else:
        qs = qs.filter(empresa=empresa)
    if ids is not None:
        qs = qs.filter(pk__in=ids)
    else:
        qs = qs.filter(**condiciones)
        if q:
            qs = qs.filter(buscar(q))
    return respuesta_selector(view, qs, serializer_class)


def _filtro_sucursal(request):
    """``?sucursal=3``, ``?sucursal=1,3`` o repetido (#1671): las de un usuario con
    varias. Mismas reglas que ``?ids=`` (400 con un id inválido o más de 500).

    Quien no es superusuario ni admin de empresa solo puede pedir sucursales de su
    empresa activa a las que tiene acceso (``sucursales_permitidas``, #1932): si no,
    400 en ``sucursal``, como stock digital. Solo valida lo que viene en el
    parámetro: sin él sigue siendo toda la empresa (pase de lista y formularios de
    RH), así que es coherencia del filtro, no control de acceso. Una consulta más,
    solo cuando aplica."""
    ids = ids_filtro(request, "sucursal")
    if ids is None:
        return {}
    user = request.user
    empresa_id = getattr(user, "empresa_id", None)
    if empresa_id and not (user.is_superuser or getattr(user, "is_admin_empresa", False)):
        from nucleo.models import Sucursal
        from nucleo.scope import sucursales_permitidas_q

        pedidas = set(ids)
        validas = Sucursal.objects.filter(pk__in=pedidas, empresa_id=empresa_id).filter(
            sucursales_permitidas_q(user, campo="pk")
        ).count()
        if validas != len(pedidas):
            raise error_de_parametro("sucursal", "No es una sucursal de tu empresa a la que tengas acceso.")
    return {"sucursal_id__in": ids}


def _buscar_empleado(q):
    """Cada palabra de ``q`` en nombre, apellidos o número de empleado
    (``CAMPOS_BUSQUEDA_EMPLEADO``; ``Juan Pérez`` encuentra a Juan Pérez López); nunca
    en CURP, RFC ni NSS."""
    filtro = Q()
    for palabra in q.split():
        coincide = Q()
        for campo in CAMPOS_BUSQUEDA_EMPLEADO:
            coincide |= Q(**{f"{campo}__icontains": palabra})
        filtro &= coincide
    return filtro


class PuestoViewSet(
    BajaPorEdicionMixin,
    SoftDeleteDestroyMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    GenericViewSet
):
    queryset = Puesto.objects.all()
    serializer_class = PuestoSerializer
    permission_classes = [IsAuthenticated, PermisoRH]
    registro = 'un puesto'
    filter_backends = FILTER_BACKENDS
    filterset_fields = ['area', 'activo', 'empresa']
    search_fields = ['nombre', 'descripcion']
    ordering_fields = ['nombre', 'salario_base']
    ordering = ['nombre']

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset().select_related("empresa", "area", "area__departamento")
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return qs.none()
        return qs.filter(empresa=empresa)

    @extend_schema(
        summary="Puestos para selectores (ligero y paginado)",
        description=(
            "EC-1036. Publica `id, nombre, area, area_nombre, activo`, sin `descripcion` "
            "ni `salario_base` (el salario se lee de `puestos/{id}/`). `q` busca en `nombre`. "
            "Siempre paginado: `limit` (50 por defecto, máx. 500) y `offset`; `limit=all` "
            "regresa todos los que cumplen los filtros en una sola página (#1670)."
        ),
        parameters=[PARAM_Q, PARAM_IDS_SELECTOR, PARAM_ACTIVO],
        responses=PuestoSelectorSerializer(many=True),
    )
    @action(detail=False, methods=['get'], pagination_class=PaginacionSelectorPadron)
    def selector(self, request):
        qs = (
            Puesto.objects.select_related("area")
            .only("id", "nombre", "activo", "area__nombre")
            .order_by("nombre", "id")
        )
        return _selector_de_la_empresa(
            self, qs, lambda q: Q(nombre__icontains=q), PuestoSelectorSerializer, filtros=(filtro_activo,),
        )


class EmpleadoViewSet(
    BajaPorEdicionMixin,
    SoftDeleteDestroyMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    GenericViewSet
):
    queryset = Empleado.objects.all()
    serializer_class = EmpleadoSerializer
    permission_classes = [IsAuthenticated, PermisoRH]
    registro = 'un empleado'
    reactivar_exige_d_rh = True
    filter_backends = FILTER_BACKENDS
    filterset_fields = ['sucursal', 'departamento', 'puesto', 'turno', 'activo', 'sexo', 'estado_civil']
    search_fields = ['nombre', 'apellido_paterno', 'apellido_materno', 'numero_empleado', 'curp', 'rfc', 'email', 'telefono', 'nss']
    ordering_fields = ['numero_empleado', 'nombre', 'apellido_paterno', 'fecha_ingreso', 'fecha_nacimiento']
    ordering = ['apellido_paterno', 'nombre']

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset().select_related(
            "empresa", "sucursal", "departamento", "puesto", "turno"
        )
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return qs.none()
        return qs.filter(empresa=empresa)

    def cambios_d_rh(self, actual, datos):
        cambios = super().cambios_d_rh(actual, datos)
        fecha_baja = datos.get('fecha_baja')
        # Una ``fecha_baja`` ya cumplida saca al empleado de ``generar_periodo`` aunque siga
        # activo: es una baja de hecho. Una futura es una baja programada (E-RH).
        if (
            actual.activo and fecha_baja and fecha_baja != actual.fecha_baja
            and fecha_baja <= timezone.localdate()
        ):
            cambios.append(('Poner una fecha de baja de hoy o anterior a un empleado activo', ()))
        return cambios

    @extend_schema(
        summary="Empleados para selectores (ligero y paginado)",
        description=(
            "EC-1036. Publica `id, numero_empleado, nombre, apellido_paterno, apellido_materno, "
            "nombre_completo, activo, sucursal, departamento, puesto, turno`, sin datos "
            "sensibles. `q` busca en nombre, apellidos y número de empleado. Siempre "
            "paginado: `limit` (50 por defecto, máx. 500) y `offset`; `limit=all` regresa "
            "todos los que cumplen los filtros en una sola página (#1670)."
        ),
        parameters=[
            PARAM_Q, PARAM_IDS_SELECTOR, PARAM_ACTIVO,
            OpenApiParameter("sucursal", OpenApiTypes.STR, description=(
                "Uno o varios ids de sucursal: `sucursal=3`, `sucursal=1,3` o el parámetro "
                "repetido (máx. 500). Si no eres superusuario ni admin de empresa, solo tus "
                "sucursales de la empresa activa; otra → 400 en `sucursal`."
            )),
        ],
        responses=EmpleadoSelectorSerializer(many=True),
    )
    @action(detail=False, methods=['get'], pagination_class=PaginacionSelectorPadron)
    def selector(self, request):
        qs = Empleado.objects.only(*CAMPOS_EMPLEADO_SELECTOR).order_by("apellido_paterno", "nombre", "id")
        return _selector_de_la_empresa(
            self, qs, _buscar_empleado, EmpleadoSelectorSerializer, filtros=(filtro_activo, _filtro_sucursal),
        )


class AreaViewSet(
    BajaPorEdicionMixin,
    SoftDeleteDestroyMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    GenericViewSet
):
    queryset = Area.objects.all()
    serializer_class = AreaSerializer
    permission_classes = [IsAuthenticated, PermisoRH]
    registro = 'un área'
    filter_backends = FILTER_BACKENDS
    filterset_fields = ['departamento', 'activo', 'responsable']
    search_fields = ['nombre', 'codigo', 'descripcion']
    ordering_fields = ['nombre', 'codigo']
    ordering = ['nombre']

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset().select_related(
            "departamento", "departamento__empresa", "responsable"
        )
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return qs.none()
        return qs.filter(departamento__empresa=empresa)


class ContratoViewSet(
    BajaPorEdicionMixin,
    SoftDeleteDestroyMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    GenericViewSet
):
    queryset = Contrato.objects.all()
    serializer_class = ContratoSerializer
    permission_classes = [IsAuthenticated, PermisoRH]
    registro = 'un contrato'
    filter_backends = FILTER_BACKENDS
    filterset_fields = {
        'empleado': ['exact'],
        'tipo': ['exact'],
        'estado': ['exact'],
        'activo': ['exact'],
        'fecha_inicio': ['gte', 'lte'],
        'fecha_fin': ['gte', 'lte'],
    }
    search_fields = [*BUSQUEDA_POR_EMPLEADO, 'observaciones', 'prestaciones']
    ordering_fields = ['fecha_inicio', 'fecha_fin', 'salario']
    ordering = ['-fecha_inicio']

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset().select_related("empleado", "empleado__empresa", "creado_por")
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return qs.none()
        return qs.filter(empleado__empresa=empresa)

    def perform_create(self, serializer):
        serializer.save(creado_por=self.request.user)


class TurnoViewSet(
    BajaPorEdicionMixin,
    SoftDeleteDestroyMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    GenericViewSet
):
    queryset = Turno.objects.all()
    serializer_class = TurnoSerializer
    permission_classes = [IsAuthenticated, PermisoRH]
    registro = 'un turno'
    filter_backends = FILTER_BACKENDS
    filterset_fields = ['activo', 'empresa', 'dias_laborales']
    search_fields = ['nombre', 'descripcion']
    ordering_fields = ['nombre', 'hora_entrada', 'hora_salida', 'horas_base_diarias']
    ordering = ['nombre']

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset().select_related("empresa")
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return qs.none()
        return qs.filter(empresa=empresa)


class CalendarioViewSet(
    SoftDeleteDestroyMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    GenericViewSet
):
    queryset = Calendario.objects.all()
    serializer_class = CalendarioSerializer
    permission_classes = [IsAuthenticated, PermisoRH]
    filter_backends = FILTER_BACKENDS
    filterset_fields = {
        'turno': ['exact'],
        'tipo': ['exact'],
        'fecha': ['gte', 'lte'],
    }
    search_fields = ['tipo', 'turno__nombre']
    ordering_fields = ['fecha', 'tipo']
    ordering = ['-fecha']

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset().select_related("turno", "turno__empresa")
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return qs.none()
        return qs.filter(turno__empresa=empresa)


def _asistencias_para_checar():
    """Asistencias bloqueadas para una checada, con el empleado y el autorizador que
    pinta la respuesta (``empleado_nombre``, ``autorizado_por_nombre``, EC-1036): sin
    el ``select_related`` cada uno era una consulta más. ``of=("self",)`` bloquea
    sólo la asistencia, como antes, y no las filas de empleado y usuario del JOIN."""
    return Asistencia.objects.select_for_update(of=("self",)).select_related("empleado", "autorizado_por")


class AsistenciaViewSet(
    EdicionConDRHMixin,
    SoftDeleteDestroyMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    GenericViewSet
):
    queryset = Asistencia.objects.all()
    serializer_class = AsistenciaSerializer
    permission_classes = [IsAuthenticated, PermisoRH]
    filter_backends = FILTER_BACKENDS
    filterset_fields = {
        'empleado': ['exact'],
        'turno': ['exact'],
        'estado': ['exact'],
        'fecha': ['exact', 'gte', 'lte'],
    }
    search_fields = [*BUSQUEDA_POR_EMPLEADO, 'observaciones']
    ordering_fields = ['fecha', 'hora_entrada', 'hora_salida', 'minutos_retardo']
    ordering = ['-fecha']

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset().select_related(
            "empleado", "empleado__empresa", "empleado__sucursal", "empleado__departamento", "turno", "autorizado_por"
        )
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return qs.none()
        return qs.filter(empleado__empresa=empresa)

    def perform_create(self, serializer):
        if serializer.validated_data.get('estado') == 'justificada':
            _exigir_d_rh(self.request, 'Justificar una asistencia')
        serializer.save()

    def cambios_d_rh(self, actual, datos):
        despues = datos.get('estado', actual.estado)
        if actual.estado != 'justificada':
            return [('Justificar una asistencia', ('estado',))] if despues == 'justificada' else []
        cambios = []
        if despues != 'justificada':
            cambios.append(('Quitar la justificación de una asistencia', ('estado',)))
        if _campos_que_cambian(actual, datos) & {'empleado', 'fecha'}:
            cambios.append(('Cambiar el empleado o la fecha de una asistencia justificada', ()))
        return cambios

    def _resolver_checada(self, request):
        """Empleado, fecha y hora de una checada; los errores se lanzan como excepciones DRF.

        Común a ``registrar_entrada`` y ``registrar_salida``. El empleado se busca
        dentro de la empresa del usuario, y la fecha local de ``hora`` tiene que
        ser ``fecha``: una hora de otro día desfasaba el retardo y las horas.
        """
        empleado_id = request.data.get('empleado_id')
        if empleado_id in (None, ''):
            raise ValidationError({'empleado_id': ['Este campo es requerido.']})
        try:
            # ``IntegerField`` rechaza 'abc', '3.5' y booleanos con su mensaje
            # estándar; un ``get(pk='abc')`` lanzaba ``ValueError`` (500).
            empleado_id = drf_serializers.IntegerField().run_validation(empleado_id)
        except ValidationError as exc:
            raise ValidationError({'empleado_id': exc.detail})

        user = request.user
        empresa = getattr(user, "empresa", None)
        if not empresa:
            raise PermissionDenied('No autorizado.')
        empleados_qs = Empleado.objects.filter(empresa=empresa)
        try:
            empleado = empleados_qs.get(pk=empleado_id)
        except Empleado.DoesNotExist:
            raise NotFound('Empleado no encontrado.')

        fecha_str = request.data.get('fecha')
        if fecha_str:
            try:
                fecha = datetime.strptime(fecha_str, '%Y-%m-%d').date()
            except ValueError:
                raise ChecadaInvalidaError('Formato de fecha inválido (YYYY-MM-DD).')
        else:
            fecha = timezone.localdate()

        hora_str = request.data.get('hora')
        if hora_str:
            try:
                ahora = datetime.strptime(hora_str, '%Y-%m-%d %H:%M:%S')
            except ValueError:
                raise ChecadaInvalidaError('Formato de hora inválido (YYYY-MM-DD HH:MM:SS).')
            ahora = timezone.make_aware(ahora, timezone.get_current_timezone())
        else:
            ahora = timezone.now()

        fecha_de_la_hora = fecha_local(ahora)
        if fecha_de_la_hora != fecha:
            raise ChecadaInvalidaError(
                f'La fecha de la hora ({fecha_de_la_hora.isoformat()}) no coincide '
                f'con la fecha del registro ({fecha.isoformat()}).'
            )
        return empleado, fecha, ahora

    def _asistencia_del_dia(self, empleado, fecha):
        """Registro del empleado en ``fecha``, bloqueado hasta el fin de la transacción.

        ``select_for_update`` serializa dos checadas simultáneas en Postgres
        (SQLite lo ignora).
        """
        return _asistencias_para_checar().filter(empleado=empleado, fecha=fecha).first()

    @action(detail=False, methods=['POST'])
    def registrar_entrada(self, request):
        empleado, fecha, ahora = self._resolver_checada(request)

        turno = empleado.turno
        if not turno:
            return Response({'detail': 'El empleado no tiene turno asignado.'}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            asistencia = self._asistencia_del_dia(empleado, fecha)
            if asistencia is None:
                try:
                    # Savepoint propio: si otra petición creó el registro entre la
                    # consulta y el INSERT, la constraint ``(empleado, fecha)``
                    # lanza ``IntegrityError`` y la transacción sigue usable.
                    with transaction.atomic():
                        asistencia = Asistencia.objects.create(
                            empleado=empleado, fecha=fecha, turno=turno, hora_entrada=ahora,
                        )
                except IntegrityError:
                    # Se relee la fila rival, bloqueada, y se trata como un
                    # registro existente: si no tiene entrada se le pone, en vez
                    # de responder que ya estaba registrada. Consulta directa y no
                    # ``_asistencia_del_dia``: es una segunda lectura, tras la
                    # colisión, de una fila que ya se sabe que existe.
                    asistencia = _asistencias_para_checar().filter(empleado=empleado, fecha=fecha).first()
                    if asistencia is None:
                        raise
                    self._poner_entrada(asistencia, turno, ahora)
            else:
                self._poner_entrada(asistencia, turno, ahora)
        serializer = self.get_serializer(asistencia)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def _poner_entrada(self, asistencia, turno, ahora):
        """Pone la entrada en un registro existente del día, ya bloqueado.

        Solo si aún no tiene entrada; si la tiene, 409. Una falta registrada no
        se reemplaza en silencio con la checada: 400, y se corrige editando el
        registro (#1333). Si ya guarda una salida, la entrada debe ser anterior.
        """
        if asistencia.hora_entrada is not None:
            raise ChecadaYaRegistradaError(MENSAJE_ENTRADA_YA_REGISTRADA)
        if asistencia.estado == 'falta':
            raise ChecadaInvalidaError(MENSAJE_FALTA_REGISTRADA)
        if asistencia.hora_salida is not None and ahora >= asistencia.hora_salida:
            raise ChecadaInvalidaError('La hora de entrada debe ser anterior a la hora de salida registrada.')
        asistencia.hora_entrada = ahora
        asistencia.turno = turno
        if asistencia.estado == 'justificada':
            # La checada libera la justificación: el estado se vuelve a derivar
            # (``puntual`` o ``retardo``). Cualquier valor distinto de
            # ``justificada`` lo reemplaza ``_calcular_estado_y_horas``; RH puede
            # volver a justificar por PATCH.
            asistencia.estado = 'falta'
        asistencia.save()

    @action(detail=False, methods=['POST'])
    def registrar_salida(self, request):
        empleado, fecha, ahora = self._resolver_checada(request)

        with transaction.atomic():
            asistencia = self._asistencia_del_dia(empleado, fecha)
            if asistencia is None:
                return Response({'detail': 'No se encontró registro de entrada para esta fecha.'}, status=status.HTTP_404_NOT_FOUND)
            if asistencia.hora_entrada is None:
                return Response(
                    {'detail': 'No se puede registrar la salida: el registro no tiene hora de entrada.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if asistencia.hora_salida is not None:
                raise ChecadaYaRegistradaError(MENSAJE_SALIDA_YA_REGISTRADA)
            if ahora <= asistencia.hora_entrada:
                return Response(
                    {'detail': 'La hora de salida debe ser posterior a la hora de entrada.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            asistencia.hora_salida = ahora
            asistencia.save()
        serializer = self.get_serializer(asistencia)
        return Response(serializer.data, status=status.HTTP_200_OK)


class ControlHorasViewSet(
    SoftDeleteDestroyMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    GenericViewSet
):
    queryset = ControlHoras.objects.all()
    serializer_class = ControlHorasSerializer
    permission_classes = [IsAuthenticated, PermisoRH]
    filter_backends = FILTER_BACKENDS
    filterset_fields = {
        'empleado': ['exact'],
        'tipo': ['exact'],
        'op': ['exact'],
        'fecha': ['exact', 'gte', 'lte'],
    }
    search_fields = [*BUSQUEDA_POR_EMPLEADO, 'descripcion']
    ordering_fields = ['fecha', 'hora_inicio', 'hora_fin', 'horas_trabajadas']
    ordering = ['-fecha', '-hora_inicio']

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset().select_related(
            "empleado", "empleado__empresa", "asistencia", "op"
        )
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return qs.none()
        return qs.filter(empleado__empresa=empresa)


class PermisoAprobarSolicitud(BasePermission):
    """Aprobar o rechazar vacaciones y permisos/ausencias exige D-RH, el código
    con el que el frontend muestra esos botones (#1319). Superusuario y admin de
    empresa pasan sin consultas (``permisos_efectivos``)."""

    message = 'Aprobar o rechazar solicitudes requiere el permiso D-RH.'

    def has_permission(self, request, view):
        return 'D-RH' in permisos_efectivos(request.user)


def _solicitud_hr(obj):
    """``(clave, etiqueta, url)`` de una solicitud de vacaciones o de permiso/ausencia."""
    if isinstance(obj, Vacaciones):
        return "vacaciones", "vacaciones", f"/rh/vacaciones/{obj.pk}"
    return "permiso_ausencia", (obj.get_tipo_display() or "permiso").lower(), f"/rh/permisos-ausencias/{obj.pk}"


def _datos_solicitud_hr(obj):
    empleado = obj.empleado
    nombre = " ".join(p for p in (empleado.nombre, empleado.apellido_paterno, empleado.apellido_materno) if p)
    clave, etiqueta, url = _solicitud_hr(obj)
    return clave, etiqueta, nombre, {
        "solicitud_id": obj.pk, "tipo_solicitud": clave, "empleado_id": empleado.pk, "empleado_nombre": nombre,
        "fecha_inicio": obj.fecha_inicio.isoformat(), "fecha_fin": obj.fecha_fin.isoformat(), "url": url,
    }


def _avisar_resolucion_hr(obj, usuario):
    """Aviso a quien capturó la solicitud al aprobarla o rechazarla (#1318), salvo
    que la resuelva él mismo. ``Empleado`` no tiene usuario: el capturista es el
    único destinatario posible. Un solo INSERT."""
    from notificaciones.services.notificacion_service import crear_notificacion_usuario

    if not obj.solicitado_por_id or obj.solicitado_por_id == getattr(usuario, "pk", None):
        return
    clave, etiqueta, nombre, data = _datos_solicitud_hr(obj)
    aprobada = obj.estado == "aprobado"
    data["estado"] = obj.estado
    if not aprobada:
        data["motivo_rechazo"] = obj.motivo_rechazo or ""
    mensaje = f"Se {'aprobó' if aprobada else 'rechazó'} la solicitud de {etiqueta} de {nombre} ({obj.fecha_inicio:%d/%m/%Y}–{obj.fecha_fin:%d/%m/%Y})."
    if not aprobada and obj.motivo_rechazo:
        mensaje += f" Motivo: {obj.motivo_rechazo}"
    crear_notificacion_usuario(
        obj.empleado.empresa, obj.solicitado_por_id,
        f"Solicitud de {etiqueta} {'aprobada' if aprobada else 'rechazada'}", mensaje,
        "rh", f"{clave}_{obj.estado}", data=data,
    )


def _estado_bajo_lock(modelo, pk):
    """``estado`` de la solicitud releído con la fila bloqueada hasta el fin de la
    transacción, como en ``perform_update``: aprobar y rechazar simultáneos ya no
    pasan los dos la guarda de ``pendiente`` (#1334)."""
    return modelo.objects.select_for_update().values_list('estado', flat=True).get(pk=pk)


def _avisar_alta_a_rh(obj):
    """Aviso al departamento de RH de una solicitud nueva por aprobar (#1318),
    al confirmar la transacción del alta."""
    from notificaciones.services.notificacion_service import crear_notificacion_por_rol
    from seguridad.role_identity import CLAVE_DEPARTAMENTO_RH

    clave, etiqueta, nombre, data = _datos_solicitud_hr(obj)
    transaction.on_commit(lambda: crear_notificacion_por_rol(
        obj.empleado.empresa, "rh", f"Solicitud de {etiqueta} por aprobar",
        f"{nombre} solicita {etiqueta} del {obj.fecha_inicio:%d/%m/%Y} al {obj.fecha_fin:%d/%m/%Y}.",
        "rh", f"{clave}_solicitada", data=data, clave_departamento=CLAVE_DEPARTAMENTO_RH,
    ))


class VacacionesViewSet(
    SoftDeleteDestroyMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    GenericViewSet
):
    queryset = Vacaciones.objects.all()
    serializer_class = VacacionesSerializer
    permission_classes = [IsAuthenticated, PermisoRH]
    filter_backends = FILTER_BACKENDS
    filterset_fields = {
        'empleado': ['exact'],
        'estado': ['exact'],
        'fecha_inicio': ['gte'],
        'fecha_fin': ['lte'],
        'fecha_solicitud': ['gte', 'lte'],
    }
    search_fields = [*BUSQUEDA_POR_EMPLEADO, 'motivo', 'motivo_rechazo']
    ordering_fields = ['fecha_solicitud', 'fecha_inicio', 'fecha_fin', 'dias_solicitados']
    ordering = ['-fecha_solicitud']

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset().select_related(
            "empleado", "empleado__empresa", "solicitado_por", "autorizado_por", "rechazado_por"
        )
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return qs.none()
        return qs.filter(empleado__empresa=empresa)

    def perform_create(self, serializer):
        _avisar_alta_a_rh(serializer.save(solicitado_por=self.request.user))

    def perform_update(self, serializer):
        # select_for_update cierra la ventana entre leer el estatus y guardar:
        # dos PATCH concurrentes sobre la misma solicitud no pueden colarse
        # ambos como "pendiente". SQLite (tests) ignora el lock; Postgres no.
        with transaction.atomic():
            actual = Vacaciones.objects.select_for_update().get(pk=serializer.instance.pk)
            if actual.estado != 'pendiente':
                raise ValidationError({'detail': 'Solo se pueden editar solicitudes pendientes.'})
            serializer.save()

    def perform_destroy(self, instance):
        with transaction.atomic():
            actual = Vacaciones.objects.select_for_update().get(pk=instance.pk)
            if actual.estado == 'rechazado':
                raise ValidationError({'detail': 'No se puede eliminar una solicitud rechazada.'})
            super().perform_destroy(instance)

    @action(detail=True, methods=['POST'], permission_classes=[IsAuthenticated, PermisoAprobarSolicitud])
    def aprobar(self, request, pk=None):
        obj = self.get_object()
        empresa = getattr(request.user, "empresa", None)
        if not empresa or obj.empleado.empresa_id != empresa.pk:
            return Response({'detail': 'No autorizado.'}, status=status.HTTP_403_FORBIDDEN)
        with transaction.atomic():
            obj.estado = _estado_bajo_lock(Vacaciones, obj.pk)
            if obj.estado != 'pendiente':
                return Response({'detail': 'Solo se pueden aprobar solicitudes pendientes.'}, status=status.HTTP_400_BAD_REQUEST)
            obj.estado = 'aprobado'
            obj.autorizado_por = request.user
            obj.fecha_aprobacion = timezone.now()
            obj.save()
        _avisar_resolucion_hr(obj, request.user)
        serializer = self.get_serializer(obj)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @action(detail=True, methods=['POST'], permission_classes=[IsAuthenticated, PermisoAprobarSolicitud])
    def rechazar(self, request, pk=None):
        obj = self.get_object()
        empresa = getattr(request.user, "empresa", None)
        if not empresa or obj.empleado.empresa_id != empresa.pk:
            return Response({'detail': 'No autorizado.'}, status=status.HTTP_403_FORBIDDEN)
        motivo = request.data.get('motivo_rechazo', '')
        with transaction.atomic():
            obj.estado = _estado_bajo_lock(Vacaciones, obj.pk)
            if obj.estado != 'pendiente':
                return Response({'detail': 'Solo se pueden rechazar solicitudes pendientes.'}, status=status.HTTP_400_BAD_REQUEST)
            obj.estado = 'rechazado'
            obj.rechazado_por = request.user
            obj.fecha_rechazo = timezone.now()
            obj.motivo_rechazo = motivo
            obj.save()
        _avisar_resolucion_hr(obj, request.user)
        serializer = self.get_serializer(obj)
        return Response(serializer.data, status=status.HTTP_200_OK)


class PermisoAusenciaViewSet(
    SoftDeleteDestroyMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    GenericViewSet
):
    queryset = PermisoAusencia.objects.all()
    serializer_class = PermisoAusenciaSerializer
    permission_classes = [IsAuthenticated, PermisoRH]
    filter_backends = FILTER_BACKENDS
    filterset_fields = {
        'empleado': ['exact'],
        'tipo': ['exact'],
        'estado': ['exact'],
        'con_goce_sueldo': ['exact'],
        'fecha_inicio': ['gte'],
        'fecha_fin': ['lte'],
        'fecha_solicitud': ['gte', 'lte'],
    }
    search_fields = [*BUSQUEDA_POR_EMPLEADO, 'motivo', 'motivo_rechazo']
    ordering_fields = ['fecha_solicitud', 'fecha_inicio', 'fecha_fin']
    ordering = ['-fecha_solicitud']

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset().select_related(
            "empleado", "empleado__empresa", "solicitado_por", "autorizado_por", "rechazado_por"
        )
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return qs.none()
        return qs.filter(empleado__empresa=empresa)

    def perform_create(self, serializer):
        _avisar_alta_a_rh(serializer.save(solicitado_por=self.request.user))

    def perform_update(self, serializer):
        with transaction.atomic():
            actual = PermisoAusencia.objects.select_for_update().get(pk=serializer.instance.pk)
            if actual.estado != 'pendiente':
                raise ValidationError({'detail': 'Solo se pueden editar solicitudes pendientes.'})
            serializer.save()

    def perform_destroy(self, instance):
        with transaction.atomic():
            actual = PermisoAusencia.objects.select_for_update().get(pk=instance.pk)
            if actual.estado == 'rechazado':
                raise ValidationError({'detail': 'No se puede eliminar una solicitud rechazada.'})
            super().perform_destroy(instance)

    @action(detail=True, methods=['POST'], permission_classes=[IsAuthenticated, PermisoAprobarSolicitud])
    def aprobar(self, request, pk=None):
        obj = self.get_object()
        empresa = getattr(request.user, "empresa", None)
        if not empresa or obj.empleado.empresa_id != empresa.pk:
            return Response({'detail': 'No autorizado.'}, status=status.HTTP_403_FORBIDDEN)
        with transaction.atomic():
            obj.estado = _estado_bajo_lock(PermisoAusencia, obj.pk)
            if obj.estado != 'pendiente':
                return Response({'detail': 'Solo se pueden aprobar solicitudes pendientes.'}, status=status.HTTP_400_BAD_REQUEST)
            obj.estado = 'aprobado'
            obj.autorizado_por = request.user
            obj.fecha_aprobacion = timezone.now()
            obj.save()
        _avisar_resolucion_hr(obj, request.user)
        serializer = self.get_serializer(obj)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @action(detail=True, methods=['POST'], permission_classes=[IsAuthenticated, PermisoAprobarSolicitud])
    def rechazar(self, request, pk=None):
        obj = self.get_object()
        empresa = getattr(request.user, "empresa", None)
        if not empresa or obj.empleado.empresa_id != empresa.pk:
            return Response({'detail': 'No autorizado.'}, status=status.HTTP_403_FORBIDDEN)
        motivo = request.data.get('motivo_rechazo', '')
        with transaction.atomic():
            obj.estado = _estado_bajo_lock(PermisoAusencia, obj.pk)
            if obj.estado != 'pendiente':
                return Response({'detail': 'Solo se pueden rechazar solicitudes pendientes.'}, status=status.HTTP_400_BAD_REQUEST)
            obj.estado = 'rechazado'
            obj.rechazado_por = request.user
            obj.fecha_rechazo = timezone.now()
            obj.motivo_rechazo = motivo
            obj.save()
        _avisar_resolucion_hr(obj, request.user)
        serializer = self.get_serializer(obj)
        return Response(serializer.data, status=status.HTTP_200_OK)


class IncidenciaViewSet(
    BajaPorEdicionMixin,
    SoftDeleteDestroyMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    GenericViewSet
):
    queryset = Incidencia.objects.all()
    serializer_class = IncidenciaSerializer
    permission_classes = [IsAuthenticated, PermisoRH]
    registro = 'una incidencia'
    reactivar_exige_d_rh = True
    filter_backends = FILTER_BACKENDS
    filterset_fields = {
        'empleado': ['exact'],
        'tipo': ['exact'],
        'gravedad': ['exact'],
        'estado': ['exact'],
        'activo': ['exact'],
        'fecha': ['exact', 'gte', 'lte'],
    }
    search_fields = [*BUSQUEDA_POR_EMPLEADO, 'descripcion', 'acciones_tomadas']
    ordering_fields = ['fecha', 'fecha_reporte', 'gravedad', 'estado']
    ordering = ['-fecha', '-fecha_reporte']

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset().select_related(
            "empleado", "empleado__empresa", "reportado_por"
        )
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return qs.none()
        return qs.filter(empleado__empresa=empresa)

    def perform_create(self, serializer):
        serializer.save(reportado_por=self.request.user)


class EvaluacionViewSet(
    SoftDeleteDestroyMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    GenericViewSet
):
    queryset = Evaluacion.objects.all()
    serializer_class = EvaluacionSerializer
    permission_classes = [IsAuthenticated, PermisoRH]
    filter_backends = FILTER_BACKENDS
    filterset_fields = {
        'empleado': ['exact'],
        'evaluador': ['exact'],
        'tipo': ['exact'],
        'periodo': ['exact'],
        'estado': ['exact'],
        'fecha': ['gte', 'lte'],
        'puntaje': ['gte', 'lte'],
    }
    search_fields = [*BUSQUEDA_POR_EMPLEADO, 'comentarios', 'evaluador__nombre']
    ordering_fields = ['fecha', 'puntaje', 'periodo']
    ordering = ['-fecha']

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset().select_related(
            "empleado", "empleado__empresa", "evaluador"
        )
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return qs.none()
        return qs.filter(empleado__empresa=empresa)


class CapacitacionViewSet(
    SoftDeleteDestroyMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    GenericViewSet
):
    queryset = Capacitacion.objects.all()
    serializer_class = CapacitacionSerializer
    permission_classes = [IsAuthenticated, PermisoRH]
    filter_backends = FILTER_BACKENDS
    filterset_fields = {
        'empleado': ['exact'],
        'estado': ['exact'],
        'institucion': ['exact'],
        'fecha_inicio': ['gte', 'lte'],
        'fecha_fin': ['gte', 'lte'],
        'calificacion': ['gte', 'lte'],
    }
    search_fields = [*BUSQUEDA_POR_EMPLEADO, 'nombre', 'institucion']
    ordering_fields = ['fecha_inicio', 'fecha_fin', 'horas', 'calificacion']
    ordering = ['-fecha_inicio']

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset().select_related("empleado", "empleado__empresa")
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return qs.none()
        return qs.filter(empleado__empresa=empresa)


def _fecha_param(nombre, valor):
    """Fecha ``YYYY-MM-DD`` del body; cualquier otro valor (también no-string) → 400."""
    try:
        return drf_serializers.DateField().run_validation(valor)
    except drf_serializers.ValidationError as exc:
        raise drf_serializers.ValidationError({nombre: exc.detail})


def _contrato_del_periodo(empleado, inicio, fin):
    """Contrato activo cuyas fechas cubren algún día de ``[inicio, fin]``."""
    return (
        empleado.contratos.filter(activo=True, fecha_inicio__lte=fin)
        .filter(Q(fecha_fin__isnull=True) | Q(fecha_fin__gte=inicio))
        .order_by('-fecha_inicio')
        .first()
    )


class NominaViewSet(
    EdicionConDRHMixin,
    SoftDeleteDestroyMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    GenericViewSet
):
    queryset = Nomina.objects.all()
    serializer_class = NominaSerializer
    permission_classes = [IsAuthenticated, PermisoRH]
    filter_backends = FILTER_BACKENDS
    filterset_fields = {
        'empleado': ['exact'],
        'sucursal': ['exact'],
        'estado': ['exact'],
        'periodo_inicio': ['gte', 'lte'],
        'periodo_fin': ['gte', 'lte'],
        'fecha_pago': ['gte', 'lte'],
    }
    search_fields = [*BUSQUEDA_POR_EMPLEADO, 'observaciones']
    ordering_fields = ['periodo_inicio', 'fecha_pago', 'neto', 'total_percepciones', 'total_deducciones']
    ordering = ['-periodo_inicio', '-fecha_generacion']

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset().select_related(
            "empresa", "sucursal", "empleado", "creado_por"
        ).prefetch_related("detalles")
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return qs.none()
        return qs.filter(empresa=empresa)

    def cambios_d_rh(self, actual, datos):
        nuevo = datos.get('estado')
        if nuevo in ('pagada', 'cancelada') and nuevo != actual.estado:
            # ``fecha_pago`` es parte de pagar: el front las manda juntas.
            return [('Pagar o cancelar una nómina', ('estado', 'fecha_pago') if nuevo == 'pagada' else ('estado',))]
        return []

    def perform_destroy(self, instance):
        if instance.estado != 'pendiente':
            raise ValidationError({'estado': f'Solo se elimina una nómina pendiente (esta está {instance.estado}).'})
        super().perform_destroy(instance)

    @action(detail=True, methods=['POST'])
    def calcular_totales(self, request, pk=None):
        obj = self.get_object()
        empresa = getattr(request.user, "empresa", None)
        if not empresa or obj.empresa_id != empresa.pk:
            return Response({'detail': 'No autorizado.'}, status=status.HTTP_403_FORBIDDEN)
        obj._recalcular_totales()
        serializer = self.get_serializer(obj)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @action(detail=False, methods=['POST'])
    def generar_periodo(self, request):
        periodo_inicio = request.data.get('periodo_inicio')
        periodo_fin = request.data.get('periodo_fin')
        sucursal_id = request.data.get('sucursal_id')
        fecha_pago = request.data.get('fecha_pago')

        if not periodo_inicio or not periodo_fin:
            return Response({
                'periodo_inicio': ['Este campo es requerido.'],
                'periodo_fin': ['Este campo es requerido.'],
            }, status=status.HTTP_400_BAD_REQUEST)

        pi = _fecha_param('periodo_inicio', periodo_inicio)
        pf = _fecha_param('periodo_fin', periodo_fin)
        if pf < pi:
            return Response({'periodo_fin': ['Debe ser posterior a periodo_inicio.']}, status=status.HTTP_400_BAD_REQUEST)
        fpago = _fecha_param('fecha_pago', fecha_pago) if fecha_pago else None

        user = request.user
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return Response({'detail': 'No autorizado.'}, status=status.HTTP_403_FORBIDDEN)

        # La sucursal es obligatoria: se genera sólo para esa sucursal de la
        # empresa activa (también el superusuario, #1314).
        if sucursal_id in (None, ''):
            return Response({'sucursal_id': ['Este campo es requerido.']}, status=status.HTTP_400_BAD_REQUEST)
        try:
            # Mismo criterio que ``AsistenciaViewSet._resolver_checada``: un
            # ``filter(pk='abc')`` lanzaba ``ValueError`` (500).
            sucursal_id = drf_serializers.IntegerField().run_validation(sucursal_id)
        except ValidationError as exc:
            return Response({'sucursal_id': exc.detail}, status=status.HTTP_400_BAD_REQUEST)
        from nucleo.models import Sucursal
        sucursal = Sucursal.objects.filter(pk=sucursal_id, empresa=empresa).first()
        if sucursal is None:
            return Response({'sucursal_id': ['La sucursal no existe o no pertenece a la empresa del usuario.']}, status=status.HTTP_400_BAD_REQUEST)

        # Cada nómina queda en la empresa y la sucursal que se pidieron.
        # Entra quien trabajó algún día del periodo, aunque ya esté dado de baja (#402).
        empleados = list(
            Empleado.objects.filter(empresa_id=sucursal.empresa_id, sucursal=sucursal, fecha_ingreso__lte=pf)
            .filter(Q(activo=True, fecha_baja__isnull=True) | Q(fecha_baja__gte=pi))
            .select_related('puesto')
        )

        # Chequeo previo, fuera de la transacción: sólo le pone mensaje. La
        # garantía es ``uq_nomina_empleado_periodo_vigente``, que también detiene
        # la carrera entre dos generaciones del mismo periodo.
        choques = self._empleados_con_nomina_vigente(empleados, pi, pf)
        if choques:
            raise NominaPeriodoDuplicadoError(self._mensaje_periodo_duplicado(pi, pf, choques))

        creadas = []
        try:
            # Todo o nada: una falla a media generación no deja medio periodo.
            with transaction.atomic():
                for empleado in empleados:
                    # Días reales trabajados dentro del periodo (#402/#403).
                    inicio = max(pi, empleado.fecha_ingreso)
                    fin = min(pf, empleado.fecha_baja) if empleado.fecha_baja else pf
                    dias = (fin - inicio).days + 1
                    salario_base = empleado.puesto.salario_base if (empleado.puesto and empleado.puesto.salario_base) else None
                    contrato = _contrato_del_periodo(empleado, inicio, fin)
                    if contrato and contrato.salario:
                        salario_base = contrato.salario

                    nomina = Nomina.objects.create(
                        empresa_id=sucursal.empresa_id,
                        sucursal=sucursal,
                        empleado=empleado,
                        periodo_inicio=pi,
                        periodo_fin=pf,
                        fecha_pago=fpago,
                        estado='pendiente',
                        salario_base=salario_base,
                        dias_pagados=dias,
                        creado_por=request.user,
                    )
                    if salario_base:
                        percepcion_monto = (salario_base / Decimal('30.0')) * Decimal(dias)
                        NominaDetalle.objects.create(
                            nomina=nomina,
                            codigo='PER001',
                            concepto='Salario base',
                            tipo='percepcion',
                            cantidad=1,
                            unidad='MXN',
                            monto=Decimal(percepcion_monto).quantize(Decimal('0.01')),
                        )
                    nomina._recalcular_totales()
                    creadas.append(nomina.pk)
        except IntegrityError as exc:
            # La transacción ya se revirtió entera. Se re-consulta en vez de leer
            # el texto del ``IntegrityError`` (PostgreSQL nombra la constraint,
            # SQLite no); cualquier otro se re-lanza.
            choques = self._empleados_con_nomina_vigente(empleados, pi, pf)
            if not choques:
                raise
            raise NominaPeriodoDuplicadoError(self._mensaje_periodo_duplicado(pi, pf, choques)) from exc

        return Response({
            'creadas': len(creadas),
            'ids': creadas,
        }, status=status.HTTP_201_CREATED)

    def _empleados_con_nomina_vigente(self, empleados, periodo_inicio, periodo_fin):
        """Cuántos de ``empleados`` ya tienen nómina vigente que se traslapa con el periodo."""
        if not empleados:
            return 0
        return (
            Nomina.objects.filter(
                NOMINA_VIGENTE,
                empleado__in=empleados,
                periodo_inicio__lte=periodo_fin,
                periodo_fin__gte=periodo_inicio,
            )
            .values('empleado')
            .distinct()
            .count()
        )

    @staticmethod
    def _mensaje_periodo_duplicado(periodo_inicio, periodo_fin, choques):
        return (
            f'El periodo {periodo_inicio.isoformat()} a {periodo_fin.isoformat()} ya tiene nóminas '
            f'vigentes para {choques} empleado(s) de esta sucursal; cancélalas antes de volver a generarlo.'
        )


class ProductividadViewSet(
    EdicionConDRHMixin,
    SoftDeleteDestroyMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    GenericViewSet
):
    queryset = Productividad.objects.all()
    serializer_class = ProductividadSerializer
    permission_classes = [IsAuthenticated, PermisoRH]
    filter_backends = FILTER_BACKENDS
    filterset_fields = {
        'empleado': ['exact'],
        'departamento': ['exact'],
        'estado': ['exact'],
        'fecha': ['exact', 'gte', 'lte'],
        'meta_unidad': ['exact'],
    }
    search_fields = [*BUSQUEDA_POR_EMPLEADO, 'descripcion']
    ordering_fields = ['fecha', 'meta', 'resultado']
    ordering = ['-fecha']

    def get_queryset(self):
        user = self.request.user
        # Sin ``prefetch_related("detalles")`` (#1664): el serializer no publica las
        # líneas y era una consulta de más por página.
        qs = super().get_queryset().select_related(
            "empresa", "departamento", "empleado", "meta_unidad", "creado_por"
        )
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return qs.none()
        return qs.filter(empresa=empresa)

    def perform_create(self, serializer):
        serializer.save(creado_por=self.request.user)

    def cambios_d_rh(self, actual, datos):
        if actual.estado != 'confirmado':
            return []
        if datos.get('estado') == 'borrador':
            return [('Devolver a borrador un registro de productividad', ('estado',))]
        # El front trata al confirmado como de sólo lectura; corregirlo es de D-RH.
        return [('Editar un registro de productividad confirmado', ())]


class DashboardRH(APIView):
    permission_classes = [IsAuthenticated, PermisoRH]

    def get(self, request):
        user = request.user
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return Response({'detail': 'No autorizado.'}, status=status.HTTP_403_FORBIDDEN)

        sucursal_id = request.query_params.get('sucursal_id')
        departamento_id = request.query_params.get('departamento_id')
        fecha_str = request.query_params.get('fecha')
        if fecha_str:
            try:
                hoy = datetime.strptime(fecha_str, '%Y-%m-%d').date()
            except ValueError:
                return Response({'detail': 'Formato de fecha inválido (YYYY-MM-DD).'}, status=status.HTTP_400_BAD_REQUEST)
        else:
            hoy = timezone.localdate()
        inicio_mes = hoy.replace(day=1)
        prox_mes = (inicio_mes + timedelta(days=32)).replace(day=1)
        fin_mes = prox_mes - timedelta(days=1)
        inicio_semana = hoy - timedelta(days=hoy.weekday())
        fin_semana = inicio_semana + timedelta(days=6)

        empleados_qs = Empleado.objects.all()
        asistencias_qs = Asistencia.objects.all()
        vacaciones_qs = Vacaciones.objects.all()
        permisos_qs = PermisoAusencia.objects.all()
        incidencias_qs = Incidencia.objects.all()
        contratos_qs = Contrato.objects.all()
        nominas_qs = Nomina.objects.all()
        capacitaciones_qs = Capacitacion.objects.all()
        evaluaciones_qs = Evaluacion.objects.all()
        # Sólo la empresa activa, también para el superusuario (EC-798, #1314).
        empleados_qs = empleados_qs.filter(empresa=empresa)
        asistencias_qs = asistencias_qs.filter(empleado__empresa=empresa)
        vacaciones_qs = vacaciones_qs.filter(empleado__empresa=empresa)
        permisos_qs = permisos_qs.filter(empleado__empresa=empresa)
        incidencias_qs = incidencias_qs.filter(empleado__empresa=empresa)
        contratos_qs = contratos_qs.filter(empleado__empresa=empresa)
        nominas_qs = nominas_qs.filter(empresa=empresa)
        capacitaciones_qs = capacitaciones_qs.filter(empleado__empresa=empresa)
        evaluaciones_qs = evaluaciones_qs.filter(empleado__empresa=empresa)
        if sucursal_id:
            empleados_qs = empleados_qs.filter(sucursal_id=sucursal_id)
            asistencias_qs = asistencias_qs.filter(empleado__sucursal_id=sucursal_id)
            vacaciones_qs = vacaciones_qs.filter(empleado__sucursal_id=sucursal_id)
            permisos_qs = permisos_qs.filter(empleado__sucursal_id=sucursal_id)
            incidencias_qs = incidencias_qs.filter(empleado__sucursal_id=sucursal_id)
            contratos_qs = contratos_qs.filter(empleado__sucursal_id=sucursal_id)
            nominas_qs = nominas_qs.filter(sucursal_id=sucursal_id)
            capacitaciones_qs = capacitaciones_qs.filter(empleado__sucursal_id=sucursal_id)
            evaluaciones_qs = evaluaciones_qs.filter(empleado__sucursal_id=sucursal_id)
        if departamento_id:
            empleados_qs = empleados_qs.filter(departamento_id=departamento_id)
            asistencias_qs = asistencias_qs.filter(empleado__departamento_id=departamento_id)
            vacaciones_qs = vacaciones_qs.filter(empleado__departamento_id=departamento_id)
            permisos_qs = permisos_qs.filter(empleado__departamento_id=departamento_id)
            incidencias_qs = incidencias_qs.filter(empleado__departamento_id=departamento_id)
            contratos_qs = contratos_qs.filter(empleado__departamento_id=departamento_id)
            capacitaciones_qs = capacitaciones_qs.filter(empleado__departamento_id=departamento_id)
            evaluaciones_qs = evaluaciones_qs.filter(empleado__departamento_id=departamento_id)

        empleados_activos = empleados_qs.filter(activo=True).count()
        altas_mes = empleados_qs.filter(fecha_ingreso__gte=inicio_mes, fecha_ingreso__lte=fin_mes).count()
        bajas_mes = empleados_qs.filter(activo=False, fecha_baja__gte=inicio_mes, fecha_baja__lte=fin_mes).count()

        asistencias_hoy_qs = asistencias_qs.filter(fecha=hoy)
        asistencias_hoy = {
            'total_registradas': asistencias_hoy_qs.count(),
            'puntual': asistencias_hoy_qs.filter(estado='puntual').count(),
            'retardo': asistencias_hoy_qs.filter(estado='retardo').count(),
            'falta': asistencias_hoy_qs.filter(estado='falta').count(),
            'salida_registrada': asistencias_hoy_qs.filter(hora_salida__isnull=False).count(),
        }
        asistencias_hoy['sin_registrar'] = max(0, empleados_activos - asistencias_hoy['total_registradas'])

        vacaciones_pendientes = vacaciones_qs.filter(estado='pendiente').count()
        permisos_pendientes = permisos_qs.filter(estado='pendiente').count()

        horas_extra_semana = asistencias_qs.filter(
            fecha__gte=inicio_semana, fecha__lte=fin_semana
        ).aggregate(total=Coalesce(Sum('horas_extra'), Value(0, output_field=DecimalField())))['total'] or Decimal('0')

        incidencias_abiertas = incidencias_qs.filter(estado='abierto').count()

        nomina_periodo_actual_qs = nominas_qs.filter(
            periodo_inicio__lte=hoy,
            periodo_fin__gte=hoy,
            estado__in=['pendiente', 'pagada'],
        )
        nominas_pendientes_pagar = nominas_qs.filter(estado='pendiente').count()
        neto_total_periodo_actual = nomina_periodo_actual_qs.aggregate(
            total=Coalesce(Sum('neto'), Value(0, output_field=DecimalField()))
        )['total'] or Decimal('0')

        # Departamento y Sucursal usan pk propias (id_departamento / id_sucursal):
        # no existe un campo 'id' que resolver. Se alias-ea para conservar
        # intactas las claves 'departamento__id' y 'sucursal__id' de la respuesta.
        distribucion_por_departamento = list(
            empleados_qs.filter(activo=True, departamento__isnull=False)
            .values('departamento__nombre', departamento__id=F('departamento__id_departamento'))
            .annotate(total=Count('id'))
            .order_by('-total')
        )
        distribucion_por_sucursal = list(
            empleados_qs.filter(activo=True, sucursal__isnull=False)
            .values('sucursal__nombre', sucursal__id=F('sucursal__id_sucursal'))
            .annotate(total=Count('id'))
            .order_by('-total')
        )

        if empleados_activos > 0:
            tasa_rotacion = round(((altas_mes + bajas_mes) / empleados_activos) * 100, 2)
        else:
            tasa_rotacion = 0.0
        rotacion_mes = {'altas': altas_mes, 'bajas': bajas_mes, 'tasa_porcentual': tasa_rotacion}

        capacitaciones_en_curso = capacitaciones_qs.filter(estado='en_curso').count()
        evaluaciones_pendientes = evaluaciones_qs.filter(estado='pendiente').count()

        return Response({
            'empleados_activos': empleados_activos,
            'altas_mes': altas_mes,
            'bajas_mes': bajas_mes,
            'asistencias_hoy': asistencias_hoy,
            'vacaciones_pendientes': vacaciones_pendientes,
            'permisos_pendientes': permisos_pendientes,
            'horas_extra_semana': horas_extra_semana,
            'incidencias_abiertas': incidencias_abiertas,
            'nominas': {
                'pendientes_pagar': nominas_pendientes_pagar,
                'neto_total_periodo_actual': neto_total_periodo_actual,
            },
            'distribucion_por_departamento': distribucion_por_departamento,
            'distribucion_por_sucursal': distribucion_por_sucursal,
            'rotacion_mes': rotacion_mes,
            'capacitaciones_en_curso': capacitaciones_en_curso,
            'evaluaciones_pendientes': evaluaciones_pendientes,
        })

from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.authtoken.models import Token
from rest_framework import permissions, viewsets, status
from rest_framework.permissions import AllowAny
from rest_framework.exceptions import PermissionDenied
from django.contrib.auth import authenticate
from rest_framework.decorators import action
from django.db.models import CharField, Exists, OuterRef, Q, Value
from django.db.models.functions import Coalesce, Concat, NullIf, Trim
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from nucleo.borrado import BorradoProtegidoComo409Mixin
from nucleo.listados import booleano_param
from nucleo.selectores import (
    PARAM_ACTIVO, PARAM_Q, PaginacionSelector, activo_param, ids_param, palabras_q, q_param,
    respuesta_selector,
)
from nucleo.permisos import permisos_de_la_peticion, permisos_efectivos
from nucleo.scope import empresa_ids_lectura
from ..models import Usuario
from .serializers import UsuarioSelectorSerializer, UsuarioSerializer

# Custom Permission
class IsSuperUserOrReadOnly(permissions.BasePermission):
    """
    Permite acceso total a superusuarios.
    Lectura permitida a usuarios autenticados (sujeta a filtros de queryset).
    Escritura prohibida para no superusuarios.
    """
    def has_permission(self, request, view):
        if request.method in permissions.SAFE_METHODS:
            return request.user and request.user.is_authenticated
        return request.user and request.user.is_superuser

# Lectura de la administración de usuarios (#1040): mismo código que la
# pantalla de Configuración del frontend. Superusuario y admin de empresa pasan.
CODIGOS_USUARIOS = ("R-CONFIGURACION",)


class LecturaUsuarios(permissions.BasePermission):
    """``list`` exige ``CODIGOS_USUARIOS``; ``retrieve`` también, salvo el propio
    perfil. ``catalogo`` (id y nombre) y ``selector`` (EC-1141) quedan abiertos a
    cualquier autenticado."""

    message = "No tienes permiso para consultar usuarios."

    def has_permission(self, request, view):
        if view.action == "list":
            return any(c in permisos_de_la_peticion(request) for c in CODIGOS_USUARIOS)
        if view.action == "retrieve":
            if str(view.kwargs.get("pk")) == str(request.user.pk):
                return True
            return any(c in permisos_de_la_peticion(request) for c in CODIGOS_USUARIOS)
        return True


class LoginAPIView(APIView):
    """
    DESHABILITADO: este endpoint legado saltaba el flujo de MFA y emitía
    tokens de authtoken sin expiración. Se conserva la clase y la ruta
    (usuarios/urls.py) para no romper referencias existentes, pero
    responde 403 antes de tocar cualquier credencial. Usa el flujo
    estándar de auth_kit (/api/auth/) en su lugar.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        return Response(
            {'error': 'Este endpoint ha sido deshabilitado. Usa el flujo de autenticación estándar.'},
            status=status.HTTP_403_FORBIDDEN,
        )

    def _legacy_post(self, request):
        email = request.data.get('email')
        password = request.data.get('password')

        # Limpieza básica
        if email:
            email = email.strip()

        print(f"DEBUG LOGIN: Email recibido: '{email}'")
        # print(f"DEBUG LOGIN: Password recibido: '{password}'") # No imprimir passwords reales en logs

        if not email or not password:
            return Response({'error': 'Email y contraseña son requeridos'}, status=status.HTTP_400_BAD_REQUEST)

        # Autenticar usando el EmailBackend configurado en settings
        user = authenticate(request, email=email, password=password)

        if user:
            if not user.is_active or getattr(user, 'estatus', '') == 'bloqueado':
                return Response({'error': 'Su cuenta está bloqueada o inactiva. Contacte al administrador.'}, status=status.HTTP_403_FORBIDDEN)

            token, created = Token.objects.get_or_create(user=user)

            # Lista de permisos efectivos ``(roles activos + grants) - denies``.
            # El cálculo vive en ``nucleo.permisos``, que es el mismo que usa el
            # buscador global; antes estaba copiado aquí y en
            # ``UsuarioSerializer.get_permisos``, con la misma precedencia escrita
            # tres veces. ``.claves()`` devuelve lista vacía para superusuario y
            # admin de empresa, que es el contrato que ya consumía el frontend.
            is_superuser = user.is_superuser
            is_admin_empresa = getattr(user, 'is_admin_empresa', False)
            permisos_finales = permisos_efectivos(user).claves()

            return Response({
                'token': token.key,
                'user_id': user.pk,
                'email': user.email,
                'username': user.username,
                'nombre_completo': f"{user.first_name} {user.last_name}".strip(),
                'es_admin': user.is_staff or user.is_superuser,
                'is_superuser': is_superuser,
                'is_admin_empresa': is_admin_empresa,
                'empresa_id': user.empresa_id if user.empresa else None,
                'permisos': permisos_finales,
            })
        else:
            return Response({'error': 'Credenciales inválidas'}, status=status.HTTP_401_UNAUTHORIZED)

            
class UsuarioViewSet(BorradoProtegidoComo409Mixin, viewsets.ModelViewSet):
    """
    API endpoint para ver y editar usuarios.
    """
    queryset = Usuario.objects.all()
    serializer_class = UsuarioSerializer
    permission_classes = [permissions.IsAuthenticated, LecturaUsuarios]

    @action(detail=False, methods=["get"], url_path="catalogo")
    def catalogo(self, request):
        """Catálogo para selectores (vendedor, operador...): solo ``id`` y
        ``nombre_completo`` de los usuarios activos de la empresa activa (#1040).
        Una consulta, sin paginar."""
        filas = (
            Usuario.objects.filter(empresa_id__in=empresa_ids_lectura(request.user), is_active=True)
            .order_by("first_name", "last_name", "id")
            .values_list("id", "first_name", "last_name", "email")
        )
        return Response([
            {"id": pk, "nombre_completo": f"{fn or ''} {ln or ''}".strip() or em}
            for pk, fn, ln, em in filas
        ])

    @extend_schema(
        summary="Usuarios para selectores (ligero y paginado)",
        description=(
            "EC-1141. Contrato de los `selector/` (EC-886): `q` busca cada una de sus primeras "
            "10 palabras en nombre o apellido; `limit` (50 por defecto, máx. 500), `offset` e "
            "`ids`. Sólo usuarios activos de la empresa activa salvo `activo`, en orden de "
            "`nombre_completo` (sin nombre, el correo) e `id`. "
            "Mismo acceso que `catalogo/`: cualquier autenticado."
        ),
        parameters=[
            PARAM_Q,
            PARAM_ACTIVO,
            OpenApiParameter("ids", OpenApiTypes.STR, description=(
                "Ids separados por comas (máx. 500), para resolver la etiqueta de lo ya "
                "elegido: regresa los de la empresa activa, también inactivos, sin aplicar "
                "`q`, `activo` ni `es_vendedor`; sin `limit` todos caben en una página."
            )),
            OpenApiParameter("es_vendedor", OpenApiTypes.BOOL, description=(
                "`true`: sólo vendedores, es decir, vendedor de alguna cotización o asignado a "
                "algún cliente de la empresa activa (los dos pasos de la regla del vendedor de "
                "una factura). Sin él o `false`, no filtra."
            )),
        ],
        responses=UsuarioSelectorSerializer(many=True),
    )
    @action(detail=False, methods=["get"], pagination_class=PaginacionSelector)
    def selector(self, request):
        """Usuarios para selectores con búsqueda en servidor (EC-1141). Sólo la empresa
        activa (``empresa_ids_lectura``, también para el superusuario); vacío sin ella."""
        # Se validan siempre, también con ``ids``: un parámetro inválido es 400.
        ids = ids_param(request)
        q = q_param(request)
        activo = activo_param(request)
        es_vendedor = booleano_param(request, "es_vendedor", False)
        empresa_ids = empresa_ids_lectura(request.user)
        qs = (
            Usuario.objects.filter(empresa_id__in=empresa_ids)
            .only("id", "first_name", "last_name", "email", "is_active")
            # La misma etiqueta que ``nombre_completo``: un usuario sin nombre se ordena
            # por su correo, no al principio.
            .annotate(etiqueta=Coalesce(
                NullIf(Trim(Concat("first_name", Value(" "), "last_name")), Value("")), "email",
                output_field=CharField(),
            ))
            .order_by("etiqueta", "id")
        )
        if ids is not None:
            return respuesta_selector(self, qs.filter(pk__in=ids), UsuarioSelectorSerializer)
        if activo is not None:
            qs = qs.filter(is_active=activo)
        if es_vendedor:
            qs = qs.filter(_es_vendedor_en(empresa_ids))
        # Sin el correo (EC-1141): el selector no lo publica, tampoco se busca por él.
        for palabra in palabras_q(q):
            qs = qs.filter(Q(first_name__icontains=palabra) | Q(last_name__icontains=palabra))
        return respuesta_selector(self, qs, UsuarioSelectorSerializer)

    def get_queryset(self):
        user = self.request.user
        # Listado más reciente primero; ``-id`` como desempate estable.
        base_qs = self.queryset.order_by('-created_at', '-id')
        # Solo los usuarios de la empresa activa, superusuario incluido (EC-843,
        # misma regla que EC-798): otra empresa da 404 y sin empresa, nada.
        qs = base_qs.filter(empresa_id__in=empresa_ids_lectura(user))
        if self.action in ('list', 'retrieve'):
            # Número fijo de consultas: el serializador lee todo de la precarga (#1043).
            qs = qs.prefetch_related(
                'sucursales', 'departamentos', 'overrides_permisos__permiso',
                'asignaciones_roles__rol__permisos',
            )
        return qs

    def check_object_permissions(self, request, obj):
        super().check_object_permissions(request, obj)
        
        # Superusuario: acceso total
        if request.user.is_superuser:
            return

        # Admin de Empresa: gestión limitada
        if getattr(request.user, 'is_admin_empresa', False):
            # Solo puede gestionar usuarios de su misma empresa
            if obj.empresa != request.user.empresa:
                raise PermissionDenied("No puedes gestionar usuarios de otra empresa.")
            
            # No puede editar/borrar superusuarios
            if obj.is_superuser:
                raise PermissionDenied("No puedes modificar a un superusuario.")
            
            return

        # Otros usuarios: solo lectura de su propio perfil o según permisos (aquí restringimos escritura)
        if request.method not in permissions.SAFE_METHODS:
             raise PermissionDenied("No tienes permisos para realizar esta acción.")

    # Las banderas de privilegio que un admin de empresa no concede (#306) se
    # bloquean en ``UsuarioSerializer.validate``, el mismo camino que usa el
    # asistente (EC-844).

    def perform_create(self, serializer):
        user = self.request.user
        
        # Caso Superusuario
        if user.is_superuser:
            # Siempre en su empresa activa (#1042); el serializador ya validó
            # sucursales y roles contra ella.
            serializer.save(empresa=user.empresa)
            return

        # Caso Admin de Empresa
        if getattr(user, 'is_admin_empresa', False):
            # Banderas, sucursales y departamentos ya se validaron contra esta
            # empresa en ``UsuarioSerializer.validate`` (EC-844).
            # Forzar asignación a la empresa del admin
            serializer.save(empresa=user.empresa)
        else:
            raise PermissionDenied("No tienes permisos para crear usuarios.")

    def perform_update(self, serializer):
        user = self.request.user
        
        # Caso Superusuario
        if user.is_superuser:
            # Puede mover a un usuario de su empresa a otra, pero no a sí mismo:
            # su empresa activa solo cambia por ``cambiar-empresa`` (EC-843), que
            # además rehace su alcance por sucursal.
            if (
                serializer.instance.pk == user.pk
                and 'empresa' in serializer.validated_data
                and getattr(serializer.validated_data['empresa'], 'pk', None) != serializer.instance.empresa_id
            ):
                raise PermissionDenied(
                    "Tu empresa activa se cambia en /api/v1/nucleo/cambiar-empresa/."
                )
            serializer.save()
            return

        # Caso Admin de Empresa
        if getattr(user, 'is_admin_empresa', False):
            # Banderas de privilegio: ``UsuarioSerializer.validate`` (EC-844).
            # Impedir cambiar la empresa del usuario
            if 'empresa' in serializer.validated_data and serializer.validated_data['empresa'] != user.empresa:
                 raise PermissionDenied("No puedes mover usuarios a otra empresa.")

            # Sucursales y departamentos: ``UsuarioSerializer.validate`` (EC-844).
            serializer.save(empresa=user.empresa)
        else:
            raise PermissionDenied("No tienes permisos para editar usuarios.")

    def perform_destroy(self, instance):
        user = self.request.user
        if not user.is_superuser:
            if not getattr(user, 'is_admin_empresa', False):
                 raise PermissionDenied("No tienes permisos para eliminar usuarios.")
            if instance.is_superuser:
                 raise PermissionDenied("No puedes eliminar a un superusuario.")
            if instance.empresa != user.empresa:
                 raise PermissionDenied("No puedes eliminar usuarios de otra empresa.")

        # Si algo ligado está protegido (p. ej. la ENTRADA de una inspección de
        # calidad que alcanza su FK ``usuario`` en CASCADE, EC-1040), ``collect`` falla
        # antes de borrar nada y ``BorradoProtegidoComo409Mixin`` responde 409.
        super().perform_destroy(instance)


def _es_vendedor_en(empresa_ids):
    """``Q`` de los usuarios que pueden ser el vendedor de una factura (EC-1141): vendedor
    de alguna cotización o asignado a algún cliente, los dos pasos de
    ``finanzas.services.factura_vendedor``. Sólo cuentan cotizaciones y clientes de
    ``empresa_ids`` (la empresa activa): una relación en otra empresa no hace vendedor a
    nadie aquí. ``EXISTS``: un usuario con varias cotizaciones o clientes sale una vez."""
    from terceros.models import Cliente
    from ventas.models import Cotizacion

    return Q(Exists(Cotizacion.objects.filter(vendedor=OuterRef("pk"), empresa_id__in=empresa_ids))) | Q(
        Exists(Cliente.objects.filter(vendedores=OuterRef("pk"), empresa_id__in=empresa_ids))
    )

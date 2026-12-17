from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from nucleo.permisos import permisos_efectivos_precargados
from nucleo.scope import empresas_activas
from seguridad.models import Rol, UsuarioRol
from seguridad.role_identity import es_mesa_control
from ..alcance import errores_de_alcance
from ..models import Usuario

class UsuarioSelectorSerializer(serializers.ModelSerializer):
    """Fila de ``usuarios/selector/`` (EC-1141). ``nombre_completo`` como en
    ``usuarios/catalogo/`` (sin nombre, el correo); sin ``email``: el selector lo lee
    cualquier autenticado. ``activo`` (``is_active``) marca a los dados de baja, que
    salen con ``?ids=`` o ``?activo=false|todos``."""

    nombre_completo = serializers.SerializerMethodField()
    activo = serializers.BooleanField(source="is_active", read_only=True)

    class Meta:
        model = Usuario
        fields = ["id", "nombre_completo", "activo"]
        read_only_fields = fields

    def get_nombre_completo(self, obj) -> str:
        return f"{obj.first_name or ''} {obj.last_name or ''}".strip() or obj.email


class UsuarioSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, required=False)
    roles = serializers.ListField(child=serializers.IntegerField(), required=False, write_only=True)
    roles_ids = serializers.SerializerMethodField(read_only=True)
    permisos = serializers.SerializerMethodField(read_only=True)
    empresa_id = serializers.SerializerMethodField(read_only=True)
    nombre_completo = serializers.SerializerMethodField(read_only=True)
    es_admin = serializers.SerializerMethodField(read_only=True)

    # Banderas que un admin de empresa no concede, ni al crear ni al editar
    # (#306). Una sola lista para ``/api/v1/usuarios/`` y el asistente (EC-844).
    BANDERAS_PRIVILEGIO = ("is_superuser", "is_admin_empresa", "is_staff")

    class Meta:
        model = Usuario
        fields = [
            'id', 'username', 'email', 'first_name', 'last_name', 
            'is_active', 'estatus', 'empresa', 'sucursal_default', 
            'sucursales', 'departamentos', 'telefono', 'avatar_url', 
            'is_admin_empresa', 'is_superuser', 'is_staff',
            'empresa_id', 'nombre_completo', 'es_admin', 'permisos',
            'password', 'roles', 'roles_ids', 'date_joined', 'last_login'
        ]
        read_only_fields = ['date_joined', 'last_login', 'is_active']
        extra_kwargs = {
            'email': {'required': True},
            'empresa': {'required': True},
            'sucursal_default': {'required': True}
        }

    def get_roles_ids(self, obj):
        # ``asignaciones_roles`` viene precargado en el listado (#1043).
        # Solo los roles de su empresa activa (#1038).
        return [a.rol_id for a in obj.asignaciones_roles.all() if a.empresa_id == obj.empresa_id]

    def get_empresa_id(self, obj):
        return getattr(obj, "empresa_id", None)

    def get_nombre_completo(self, obj):
        return f"{getattr(obj, 'first_name', '')} {getattr(obj, 'last_name', '')}".strip()

    def get_es_admin(self, obj):
        return bool(getattr(obj, "is_staff", False) or getattr(obj, "is_superuser", False))

    def get_permisos(self, obj):
        # El cálculo ``(roles activos + grants) - denies`` vive en
        # ``nucleo.permisos``, que es también el que usa el buscador global. Antes
        # estaba copiado aquí y en ``LoginAPIView``, con la misma precedencia
        # escrita tres veces: cambiarla en un sitio y no en otro dejaba al frontend
        # pintando secciones que el backend ya no servía.
        #
        # ``.claves()`` conserva el contrato publicado: lista vacía para
        # superusuario y admin de empresa, a quienes el frontend trata como que lo
        # tienen todo.
        return permisos_efectivos_precargados(obj).claves()

    def validate(self, data):
        """
        Validación cruzada de integridad.
        """
        request = self.context.get('request')
        request_user = getattr(request, 'user', None)

        roles_ids = data.get('roles')

        # El superusuario opera solo en su empresa activa (EC-798): no crea
        # usuarios sin ella (#1042) ni deja a otro usuario sin empresa, porque
        # desaparecería de su lista y no habría cómo devolvérsela (#1048).
        if self.instance is None and getattr(request_user, 'is_superuser', False)                 and not getattr(request_user, 'empresa_id', None):
            raise serializers.ValidationError({"empresa": "Elige una empresa activa antes de crear usuarios."})
        if self.instance is not None and 'empresa' in data and data['empresa'] is None                 and not self._es_admin_de_empresa(request_user):
            raise serializers.ValidationError({"empresa": "No se puede dejar al usuario sin empresa."})

        empresa_final = self._empresa_destino_id(data, request_user)

        # Sucursales, departamentos y sucursal por defecto, de la empresa del
        # usuario editado aunque llegue uno solo (EC-844). Antes solo se comparaba
        # sucursal_default cuando venía junto con empresa. Si la empresa cambia,
        # lo que no llega se valida con su valor actual: mover al usuario no lo
        # deja con sucursales de la empresa anterior.
        cambia_empresa = (
            self.instance is not None and empresa_final != self.instance.empresa_id
        )

        # Mover a alguien de empresa solo hacia una empresa activa, con el mismo
        # criterio que ``cambiar-empresa`` (EC-843). Reenviar la empresa que ya
        # tiene (el front la manda en cada edición) no cuenta, aunque esté
        # inactiva; dejarlo sin empresa (``null``) sigue permitido.
        if (
            cambia_empresa
            and empresa_final is not None
            and not empresas_activas().filter(pk=empresa_final).exists()
        ):
            raise serializers.ValidationError({"empresa": "Empresa no válida."})

        def efectivo(campo, actual):
            if campo in data:
                return data[campo]
            return actual() if cambia_empresa else None

        errores = errores_de_alcance(
            empresa_final,
            sucursal_default=efectivo('sucursal_default', lambda: self.instance.sucursal_default),
            sucursales=efectivo('sucursales', lambda: list(self.instance.sucursales.all())),
            departamentos=efectivo('departamentos', lambda: list(self.instance.departamentos.all())),
        )
        if errores:
            raise serializers.ValidationError(errores)

        if roles_ids is not None:
            if not request_user or not request_user.is_authenticated:
                raise serializers.ValidationError({"roles": "No autenticado."})
            if not (request_user.is_superuser or getattr(request_user, 'is_admin_empresa', False)):
                raise serializers.ValidationError({"roles": "No tienes permisos para asignar roles."})

            if not empresa_final:
                raise serializers.ValidationError({"roles": "No se puede validar roles sin empresa."})

            roles_qs = Rol.objects.filter(id__in=roles_ids, empresa_id=empresa_final)
            if roles_qs.count() != len(set(roles_ids)):
                raise serializers.ValidationError({"roles": "Uno o más roles no existen o no pertenecen a la empresa."})

        # Al final, como cuando vivía en ``perform_create``/``perform_update``:
        # los 400 de validación siguen saliendo antes que este 403.
        self._bloquear_concesion_de_privilegios(data, request_user)
        return data

    @staticmethod
    def _es_admin_de_empresa(request_user):
        return (
            request_user is not None
            and getattr(request_user, 'is_admin_empresa', False)
            and not getattr(request_user, 'is_superuser', False)
        )

    def _bloquear_concesion_de_privilegios(self, data, request_user):
        """Un admin de empresa no concede banderas de privilegio, ni al crear ni
        al editar. Reenviar el valor que el usuario ya tiene no cuenta. El
        superusuario sí las concede (#306)."""
        if not self._es_admin_de_empresa(request_user):
            return
        for bandera in self.BANDERAS_PRIVILEGIO:
            if data.get(bandera) and not getattr(self.instance, bandera, False):
                raise PermissionDenied(f"No puedes conceder `{bandera}`.")

    def _empresa_destino_id(self, data, request_user):
        """Id de la empresa en la que queda el usuario editado: la del admin de
        empresa (``UsuarioViewSet`` y el asistente la fuerzan al guardar); para
        el superusuario, la que llega o la que ya tenía. Por id, sin leer la
        fila de ``empresas``."""
        if self._es_admin_de_empresa(request_user):
            return getattr(request_user, 'empresa_id', None)
        # Alta por el superusuario: siempre en su empresa activa (#1042).
        if self.instance is None and request_user is not None and getattr(request_user, 'is_superuser', False):
            return getattr(request_user, 'empresa_id', None)
        # La clave manda aunque traiga ``null``: el usuario queda sin empresa.
        if 'empresa' in data:
            return data['empresa'].pk if data['empresa'] is not None else None
        return getattr(self.instance, 'empresa_id', None)

    def _set_roles(self, user, roles_ids):
        UsuarioRol.objects.filter(usuario=user).delete()
        if not roles_ids:
            return
        roles_qs = Rol.objects.filter(id__in=roles_ids, empresa=user.empresa)
        UsuarioRol.objects.bulk_create(
            [UsuarioRol(usuario=user, rol=rol, empresa=user.empresa) for rol in roles_qs]
        )

    def create(self, validated_data):
        password = validated_data.pop('password', None)
        roles_ids = validated_data.pop('roles', None)
        user = super().create(validated_data)
        if password:
            user.set_password(password)
            user.save()
        if roles_ids is not None:
            self._set_roles(user, roles_ids)
        return user

    def update(self, instance, validated_data):
        password = validated_data.pop('password', None)
        roles_ids = validated_data.pop('roles', None)
        user = super().update(instance, validated_data)
        if password:
            user.set_password(password)
            user.save()
        if roles_ids is not None:
            self._set_roles(user, roles_ids)
        return user


class PerfilUsuarioSerializer(UsuarioSerializer):
    """Perfil propio en ``/api/auth/user/`` (``AUTH_KIT['USER_SERIALIZER']``).

    ``UserView`` de auth_kit edita ``request.user`` sin más permiso que estar
    autenticado, así que aquí solo se escriben nombre, apellido, teléfono y
    avatar (EC-844). La respuesta conserva los campos de ``UsuarioSerializer``
    (NextAuth lee id, username, email, nombre, permisos y banderas). Cualquier
    otra clave se rechaza con 400 y no se guarda nada, en lugar de ignorarla con
    200; la contraseña solo cambia por ``/api/auth/password/change/``, que pide
    la actual.
    """

    CAMPOS_EDITABLES = ("first_name", "last_name", "telefono", "avatar_url")

    password = None
    roles = None
    # EC-944: la misma decisión que aplican las acciones de Mesa de Control
    # (``seguridad.role_identity.es_mesa_control``), para que el frontend muestre
    # los controles exactamente a quien el backend se los deja ejecutar. Solo en el
    # perfil propio (``/api/auth/user/``, el ``user`` del login y ``cambiar-empresa``):
    # en ``/api/v1/usuarios/`` costaría una consulta por renglón.
    es_mesa_control = serializers.SerializerMethodField(read_only=True)

    class Meta(UsuarioSerializer.Meta):
        fields = [
            f for f in UsuarioSerializer.Meta.fields if f not in ("password", "roles")
        ] + ["es_mesa_control"]
        read_only_fields = [
            f for f in fields if f not in ("first_name", "last_name", "telefono", "avatar_url")
        ]
        extra_kwargs = {}

    def get_es_mesa_control(self, obj) -> bool:
        return es_mesa_control(obj)

    def validate(self, data):
        errores = {}
        for campo in self.initial_data:
            if campo == "password":
                errores[campo] = "La contraseña se cambia en /api/auth/password/change/ con la actual."
            elif campo not in self.CAMPOS_EDITABLES:
                errores[campo] = "Este campo no se edita desde el perfil."
        if errores:
            raise serializers.ValidationError(errores)
        return data

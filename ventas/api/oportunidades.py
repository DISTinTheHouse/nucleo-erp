"""Oportunidades: lo que pasa antes de la cotización.

Cotizada y Ganada no se guardan, se calculan de las cotizaciones ligadas.
"""

from decimal import Decimal

from django.db import transaction
from django.db.models import Case, CharField, Count, Exists, F, Min, OuterRef, Q, Subquery, Sum, Value, When
from django.db.models.functions import Coalesce, NullIf, Trim
from django.utils import timezone
from django.utils.dateparse import parse_date
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.filters import OrderingFilter
from nucleo.listados import PaginacionOpcionalLimitOffset
from rest_framework.response import Response

from terceros.cartera import cartera_de_cliente
from terceros.scope import clientes_base, clientes_visibles, clientes_visibles_entre, ve_clientes_sin_asignacion
from seguridad.role_identity import (
    CLAVE_DEPARTAMENTO_MESA_CONTROL_Y_VENTAS,
    CLAVE_DEPARTAMENTO_VENTAS,
    claves_departamento_usuario,
)
from usuarios.models import Usuario
from ventas.api.views import FILTER_BACKENDS_SIN_ORDERING
from ventas.models import Cotizacion, Oportunidad, OportunidadSeguimiento, Pedido
from ventas.scope import cotizaciones_visibles, oportunidades_base, oportunidades_visibles
from nucleo.permisos import CODIGOS_OPORTUNIDADES, LecturaPorCodigo
from nucleo.selectores import q_param
from rest_framework.permissions import IsAuthenticated
from nucleo.kpis import error_de_parametro

ESTATUS_BORRADOR = 1
ESTATUS_AUTORIZADA = 3
DEPARTAMENTOS_VENTAS = {CLAVE_DEPARTAMENTO_VENTAS, CLAVE_DEPARTAMENTO_MESA_CONTROL_Y_VENTAS}
ESTADOS = ["Nueva", "Contactada", "Cotizada", "Ganada", "Perdida"]
ID_MAXIMO = 2**63 - 1  # tope de un BigAutoField


def _id_valido(valor, nombre):
    """Id que llega en un query string o en un body; si no lo es responde 400, no 500.

    Acepta un entero o un texto de solo dígitos ASCII, dentro del rango de un id. ``int()``
    también acepta ``True``, decimales, espacios, signo, ``1_0`` y dígitos de otros
    alfabetos, y un valor enorme truena en la consulta.
    """
    if isinstance(valor, bool) or not isinstance(valor, (int, str)):
        raise ValidationError({nombre: "Debe ser un número entero."})
    texto = str(valor)
    if not (texto.isascii() and texto.isdigit()) or len(texto) > 19 or int(texto) > ID_MAXIMO:
        raise ValidationError({nombre: "Debe ser un número entero."})
    return int(texto)


def _entero(params, nombre):
    """Parámetro numérico del query string; ``None`` si no viene."""
    valor = params.get(nombre)
    if not valor:
        return None
    return _id_valido(valor, nombre)


def _cuerpo(request):
    """Body como objeto; un arreglo u otro JSON cuenta como vacío y da 400, no 500 (#680)."""
    return request.data if isinstance(request.data, dict) else {}


def _se_puede_cotizar(oportunidad):
    """Para ligar y para cotizar. Ganada (el cliente aceptó) y Perdida están cerradas (#689);
    sin vendedor activo la cotización no la vería ningún vendedor (#690, #708); sin cliente
    no hay a quién cotizar (#707)."""
    if oportunidad.estado in ("Ganada", "Perdida"):
        raise ValidationError({"etapa": f"La oportunidad está {oportunidad.estado.lower()}; para vender más, abre otra."})
    if not oportunidad.vendedor_id or not oportunidad.vendedor.is_active:
        raise ValidationError({"vendedor": "La oportunidad no tiene vendedor activo; transfiérela primero."})
    if not oportunidad.cliente_id:
        raise ValidationError({"cliente": "La oportunidad no tiene cliente."})


def con_estado(qs):
    """Anota ``avance`` (Cotizada/Ganada) y ``estado`` con dos EXISTS, sin una consulta por fila."""
    cotizaciones = Cotizacion.objects.filter(oportunidad=OuterRef("pk"))
    autorizadas = cotizaciones.filter(estatus=ESTATUS_AUTORIZADA)
    qs = qs.annotate(
        avance=Case(
            When(Exists(autorizadas), then=Value("Ganada")),
            When(Exists(cotizaciones), then=Value("Cotizada")),
            default=Value(""),
            output_field=CharField(),
        )
    )
    return qs.annotate(
        estado=Case(
            When(etapa=Oportunidad.Etapa.PERDIDA, then=Value("Perdida")),
            When(~Q(avance=""), then=F("avance")),
            default=F("etapa"),
            output_field=CharField(),
        )
    )


def cliente_visible(user):
    """Expresión booleana "el usuario ve al cliente de la oportunidad", o ``None`` si los
    ve todos (superusuario y admin de empresa: sin costo).

    Misma regla que ``ClienteVisibleMixin`` (``clientes_visibles_entre``), como
    ``EXISTS`` dentro de la consulta, igual que el buscador global
    (``nucleo.api.search._oportunidades_buscables``). Sin cliente da ``False``.
    """
    if ve_clientes_sin_asignacion(user):
        return None
    return Exists(clientes_visibles(clientes_base(), user).filter(pk=OuterRef("cliente_id")))


# ``?ordering=`` por un campo del cliente: el término público, su alias en la consulta y
# lo que ordena. La razón social ordena por la etiqueta que se muestra: la razón social o,
# si está vacía, el nombre (misma regla que ``cotizaciones_listado.opciones``).
ORDEN_CLIENTE = {
    "cliente__nombre": ("orden_cliente_nombre", F("cliente__nombre")),
    "cliente__razon_social": (
        "orden_cliente_razon_social",
        Coalesce(NullIf(Trim(F("cliente__razon_social")), Value("")), F("cliente__nombre")),
    ),
}


class OrdenamientoOportunidadesFilter(OrderingFilter):
    """``OrderingFilter`` con la lista blanca de la vista, pero un cliente que el usuario
    no ve ordena como si no hubiera cliente (``NULL``): si no, el orden delataría su
    nombre o su razón social (EC-902). El ``EXISTS`` solo se arma cuando se ordena por
    un campo del cliente y el usuario no ve a todos los clientes."""

    def filter_queryset(self, request, queryset, view):
        ordering = self.get_ordering(request, queryset, view)
        if not ordering:
            return queryset
        pedidos = {campo.lstrip("-") for campo in ordering} & ORDEN_CLIENTE.keys()
        if pedidos:
            visible = cliente_visible(request.user)
            queryset = queryset.alias(**{
                alias: valor if visible is None else Case(
                    When(visible, then=valor), default=Value(None), output_field=CharField()
                )
                for alias, valor in (ORDEN_CLIENTE[campo] for campo in pedidos)
            })
        return queryset.order_by(*[
            ("-" if campo.startswith("-") else "") + ORDEN_CLIENTE.get(campo.lstrip("-"), (campo.lstrip("-"),))[0]
            for campo in ordering
        ])


FILTER_BACKENDS_OPORTUNIDADES = (*FILTER_BACKENDS_SIN_ORDERING, OrdenamientoOportunidadesFilter)


def filas_cotizaciones(qs, user, limite=None):
    """Cotizaciones visibles para la pantalla de la oportunidad, con su pedido (si ya lo hay).
    Una consulta, sin importar cuántas sean."""
    pedido = Pedido.objects.filter(cotizacion=OuterRef("pk")).order_by("-id")
    filas = (
        cotizaciones_visibles(qs, user)
        .annotate(pedido_id_=Subquery(pedido.values("id")[:1]), pedido_folio=Subquery(pedido.values("folio")[:1]))
        .order_by("-id")
        .values(
            "id", "estatus", "gran_total", "moneda__codigo_iso", "created_at", "autorizada_at",
            "pedido_id_", "pedido_folio",
        )
    )
    if limite:
        filas = filas[:limite]
    estatus = dict(Cotizacion.CHOICES_ESTATUS)
    return [
        {
            "id": c["id"], "estatus": c["estatus"], "estatus_display": estatus.get(c["estatus"]),
            "gran_total": str(c["gran_total"]), "moneda": c["moneda__codigo_iso"], "created_at": c["created_at"], "autorizada_at": c["autorizada_at"],
            "pedido_id": c["pedido_id_"], "pedido_folio": c["pedido_folio"],
        }
        for c in filas
    ]


class ClienteVisibleMixin:
    """Nombre del cliente ligado, solo si el usuario puede ver a ese cliente."""

    @staticmethod
    def _cliente_de(obj):
        return obj.cliente

    def _nombre_cliente(self, obj) -> str | None:
        cliente = self._cliente_de(obj)
        if cliente is None:
            return None
        visibles = self._clientes_visibles(obj)
        if visibles is not None and cliente.pk not in visibles:
            return None
        return cliente.nombre

    def _clientes_visibles(self, obj):
        """Ids de los clientes que ve el usuario, o ``None`` si no hay que filtrar.

        Regla de ``terceros.scope.clientes_visibles_entre``, solo sobre los clientes de
        las filas que se serializan: una consulta por respuesta, no por fila (se guarda
        en el serializer de la lista).
        """
        request = self.context.get("request")
        if request is None:
            return frozenset()
        lista = self.parent if isinstance(self.parent, serializers.ListSerializer) else None
        if lista is not None and hasattr(lista, "_clientes_visibles_ids"):
            return lista._clientes_visibles_ids
        filas = lista.instance if lista is not None else [obj]
        visibles = clientes_visibles_entre(request.user, {self._cliente_de(fila).pk for fila in filas if self._cliente_de(fila)})
        if lista is not None:
            lista._clientes_visibles_ids = visibles
        return visibles


class OportunidadSerializer(ClienteVisibleMixin, serializers.ModelSerializer):
    cliente_nombre = serializers.SerializerMethodField()
    cliente_razon_social = serializers.SerializerMethodField()
    vendedor_nombre = serializers.CharField(source="vendedor.get_full_name", read_only=True, default=None)
    estado = serializers.SerializerMethodField()

    class Meta:
        model = Oportunidad
        fields = [
            "id", "cliente", "cliente_nombre", "cliente_razon_social", "vendedor", "vendedor_nombre", "nombre_contacto",
            "telefono", "correo", "titulo", "monto_estimado", "etapa", "estado", "motivo_perdida",
            "proximo_contacto", "notas", "created_at", "updated_at",
        ]
        read_only_fields = ["vendedor", "created_at", "updated_at"]

    def get_cliente_nombre(self, obj) -> str | None:
        return self._nombre_cliente(obj)

    def get_cliente_razon_social(self, obj) -> str | None:
        # Razón social del cliente ligado (EC-902), con la misma regla que ``cliente_nombre``:
        # ``None`` sin cliente o si el usuario no lo ve. Reusa ese camino para que los dos
        # campos no puedan diferir; la consulta de visibilidad sigue siendo una por respuesta
        # (en la lista la guarda el mixin; con un solo objeto, ``_clientes_visibles``).
        # Comentario y no docstring: drf-spectacular lo publicaría como ``description``.
        if self._nombre_cliente(obj) is None:
            return None
        return obj.cliente.razon_social

    def _clientes_visibles(self, obj):
        """Como el del mixin, pero también guardado cuando se serializa un solo objeto
        (detalle, ``onboarding``, ``transferir``): ahí el mixin no tiene dónde guardarlo y
        ``cliente_nombre`` y ``cliente_razon_social`` harían la consulta dos veces."""
        if isinstance(self.parent, serializers.ListSerializer):
            return super()._clientes_visibles(obj)
        guardados = self.__dict__.setdefault("_clientes_visibles_por_cliente", {})
        cliente_id = getattr(self._cliente_de(obj), "pk", None)
        if cliente_id not in guardados:
            guardados[cliente_id] = super()._clientes_visibles(obj)
        return guardados[cliente_id]

    def get_estado(self, obj):
        if obj.etapa == Oportunidad.Etapa.PERDIDA:
            return "Perdida"
        return getattr(obj, "avance", "") or obj.etapa

    def validate_cliente(self, cliente):
        user = self.context["request"].user
        empresa_id = getattr(getattr(user, "empresa", None), "pk", None)
        if cliente is None:
            return cliente
        visible = clientes_visibles(clientes_base(), user).filter(pk=cliente.pk).exists()
        if cliente.empresa_id != empresa_id or not visible:
            raise serializers.ValidationError("Cliente no encontrado.")
        return cliente

    def validate(self, attrs):
        etapa = attrs.get("etapa", getattr(self.instance, "etapa", None))
        if etapa == Oportunidad.Etapa.PERDIDA:
            motivo = attrs.get("motivo_perdida", getattr(self.instance, "motivo_perdida", ""))
            if not (motivo or "").strip():
                raise serializers.ValidationError({"motivo_perdida": "Indica por qué se perdió."})
            if self.instance and Cotizacion.objects.filter(
                oportunidad=self.instance, estatus=ESTATUS_AUTORIZADA
            ).exists():
                raise serializers.ValidationError({"etapa": "Una oportunidad ganada no se puede perder."})
        return attrs


class OportunidadViewSet(viewsets.ModelViewSet):
    # #1020: lecturas con código R-CRM / R-CRM-OPORTUNIDADES.
    permission_classes = [IsAuthenticated, LecturaPorCodigo]
    # Lecturas sin código R-* a propósito; cualquier otra no declarada se niega (#1108).
    acciones_sin_codigo = ("cotizaciones", "onboarding")
    codigos_lectura = {
        "list": CODIGOS_OPORTUNIDADES,
        "retrieve": CODIGOS_OPORTUNIDADES,
        "embudo": CODIGOS_OPORTUNIDADES,
    }
    queryset = oportunidades_base()
    serializer_class = OportunidadSerializer
    http_method_names = ["get", "post", "patch", "delete"]
    pagination_class = PaginacionOpcionalLimitOffset  # sin ?limit= la lista completa; ?limit= topado (EC-757)
    # Explícitos: sin esto DRF acepta en ``?ordering=`` los ``source`` del serializer, y
    # ``vendedor__get_full_name`` no es una columna (500). Son los que ya se aceptaban,
    # más ``cliente__razon_social`` (EC-902). Los dos del cliente pasan por
    # ``OrdenamientoOportunidadesFilter``: un cliente oculto ordena como ``NULL``.
    ordering_fields = [
        "id", "cliente", "cliente__nombre", "cliente__razon_social", "vendedor", "nombre_contacto",
        "telefono", "correo", "titulo", "monto_estimado", "etapa", "motivo_perdida",
        "proximo_contacto", "notas", "created_at", "updated_at",
    ]
    filter_backends = FILTER_BACKENDS_OPORTUNIDADES

    def get_queryset(self):
        qs = oportunidades_visibles(super().get_queryset(), self.request.user)
        qs = con_estado(qs.select_related("cliente", "vendedor"))
        if self.action in ("list", "embudo"):
            qs = self._filtrar(qs)
        return qs.order_by("-id")

    def _filtrar(self, qs):
        params = self.request.query_params
        estado = params.get("estado")
        if estado:
            if estado not in ESTADOS:
                raise error_de_parametro("estado", f"Estado inválido. Usa uno de: {', '.join(ESTADOS)}.")
            qs = qs.filter(estado=estado)
        if _entero(params, "cliente") is not None:
            qs = qs.filter(cliente_id=_entero(params, "cliente"))
        if _entero(params, "vendedor") is not None:
            qs = qs.filter(vendedor_id=_entero(params, "vendedor"))
        buscar = q_param(self.request)
        if buscar:
            # Nombre y razón social del cliente solo cuentan si el usuario ve a ese cliente
            # (EC-902), como en el buscador global: si no, buscar delataría al cliente oculto.
            por_cliente = Q(cliente__nombre__icontains=buscar) | Q(cliente__razon_social__icontains=buscar)
            visible = cliente_visible(self.request.user)
            if visible is not None:
                qs = qs.alias(busqueda_cliente_visible=visible)
                por_cliente &= Q(busqueda_cliente_visible=True)
            qs = qs.filter(Q(titulo__icontains=buscar) | Q(nombre_contacto__icontains=buscar) | por_cliente)
        hasta = params.get("proximo_contacto_hasta")
        if hasta:
            fecha = parse_date(hasta)
            if fecha is None:
                raise error_de_parametro("proximo_contacto_hasta", "Fecha inválida (AAAA-MM-DD).")
            qs = qs.filter(proximo_contacto__lte=fecha).exclude(estado__in=["Ganada", "Perdida"])
        return qs

    def perform_create(self, serializer):
        user = self.request.user
        empresa = getattr(user, "empresa", None)
        if empresa is None:
            raise ValidationError({"empresa": "El usuario no tiene empresa asignada."})
        serializer.save(empresa=empresa, vendedor=user)

    def perform_destroy(self, instance):
        instance.soft_delete()

    @action(detail=False, methods=["get"])
    def embudo(self, request):
        """Cantidad y monto por estado, en una sola consulta."""
        filas = {
            f["estado"]: f
            for f in self.get_queryset().order_by().values("estado").annotate(
                cantidad=Count("id"), monto=Sum("monto_estimado")
            )
        }
        estados = [
            {
                "estado": e,
                "cantidad": filas.get(e, {}).get("cantidad", 0),
                "monto": str(Decimal(filas.get(e, {}).get("monto") or 0).quantize(Decimal("0.01"))),
            }
            for e in ESTADOS
        ]
        return Response({
            "estados": estados,
            "total": {
                "cantidad": sum(e["cantidad"] for e in estados),
                "monto": str(sum((Decimal(e["monto"]) for e in estados), Decimal("0.00"))),
            },
        })

    @action(detail=True, methods=["post"])
    def transferir(self, request, pk=None):
        """Pasa la oportunidad a otro vendedor de la misma empresa. Solo admin de empresa."""
        user = request.user
        if not (user.is_superuser or user.is_admin_empresa):
            raise PermissionDenied("Solo el administrador de la empresa puede transferir oportunidades.")
        oportunidad = self.get_object()
        # Misma validación que los parámetros del query string; el id llega como número o texto.
        dato = _cuerpo(request).get("vendedor")
        vendedor_id = 0 if dato in (None, "") else _id_valido(dato, "vendedor")
        vendedor = Usuario.objects.filter(
            pk=vendedor_id, empresa_id=oportunidad.empresa_id, is_active=True
        ).first()
        if vendedor is None:
            raise ValidationError({"vendedor": "Vendedor no encontrado en la empresa."})
        # Solo a alguien de Ventas: cualquier otro recibiría la oportunidad y sus cotizaciones (#709).
        if not claves_departamento_usuario(vendedor, oportunidad.empresa_id) & DEPARTAMENTOS_VENTAS:
            raise ValidationError({"vendedor": "El usuario no es del departamento de Ventas."})
        oportunidad.vendedor = vendedor
        oportunidad.save(update_fields=["vendedor", "updated_at"])
        # Las cotizaciones siguen al dueño: si no, las vería en el onboarding pero no podría abrirlas.
        Cotizacion.objects.filter(oportunidad=oportunidad).update(vendedor=vendedor)
        return Response(self.get_serializer(oportunidad).data)

    def _cartera(self, oportunidad):
        """Cartera del cliente, solo si el usuario puede ver a ese cliente."""
        if not oportunidad.cliente_id:
            return []
        visible = clientes_visibles(clientes_base(), self.request.user).filter(pk=oportunidad.cliente_id).exists()
        return cartera_de_cliente(oportunidad.cliente) if visible else []

    @action(detail=True, methods=["get"])
    def onboarding(self, request, pk=None):
        """Todo lo de la pantalla de una oportunidad en una llamada: datos, seguimientos,
        cotizaciones (con su pedido) y cartera del cliente."""
        oportunidad = self.get_object()
        seguimientos = OportunidadSeguimiento.objects.filter(oportunidad=oportunidad).select_related("vendedor")
        pendientes = seguimientos.filter(completado=False)
        # Todos son de esta oportunidad: se reusa la ya cargada en vez de reconstruirla por fila.
        recientes = list(seguimientos[:50])
        for seguimiento in recientes:
            seguimiento.oportunidad = oportunidad
        return Response({
            "oportunidad": self.get_serializer(oportunidad).data,
            "seguimientos": SeguimientoSerializer(
                recientes, many=True, context=self.get_serializer_context()
            ).data,
            "pendientes": pendientes.count(),
            "proximo_recordatorio": pendientes.aggregate(m=Min("fecha_recordatorio"))["m"],
            "cotizaciones": filas_cotizaciones(Cotizacion.objects.filter(oportunidad=oportunidad), request.user),
            "cartera": self._cartera(oportunidad),
        })

    @action(detail=True, methods=["get", "post"])
    def cotizaciones(self, request, pk=None):
        """GET: ``ligadas`` y ``disponibles`` (del mismo cliente, sin oportunidad y sin autorizar,
        las 100 más recientes). POST ``{"cotizaciones": [ids]}``: liga cotizaciones ya hechas y
        responde lo mismo."""
        oportunidad = self.get_object()
        if request.method == "POST":
            self._ligar(oportunidad, _cuerpo(request).get("cotizaciones"))
        disponibles = Cotizacion.objects.none()
        if oportunidad.cliente_id:
            disponibles = Cotizacion.objects.filter(
                empresa_id=oportunidad.empresa_id, cliente_id=oportunidad.cliente_id, oportunidad__isnull=True
            ).exclude(estatus=ESTATUS_AUTORIZADA)
        return Response({
            "ligadas": filas_cotizaciones(Cotizacion.objects.filter(oportunidad=oportunidad), request.user),
            "disponibles": filas_cotizaciones(disponibles, request.user, limite=100),
        })

    def _ligar(self, oportunidad, ids):
        """Todo o nada. Solo cotizaciones sin autorizar: autorizar es lo que gana la oportunidad,
        y una autorizada ya no se quita (#678)."""
        _se_puede_cotizar(oportunidad)
        if not isinstance(ids, list) or not ids:
            raise ValidationError({"cotizaciones": "Manda una lista de ids."})
        ids = {_id_valido(i, "cotizaciones") for i in ids}
        libres = (Q(oportunidad__isnull=True) | Q(oportunidad=oportunidad)) & ~Q(estatus=ESTATUS_AUTORIZADA)
        ligables = cotizaciones_visibles(
            Cotizacion.objects.filter(pk__in=ids, empresa_id=oportunidad.empresa_id, cliente_id=oportunidad.cliente_id),
            self.request.user,
        ).filter(libres)
        faltan = ids - set(ligables.values_list("pk", flat=True))
        if faltan:
            raise ValidationError({"cotizaciones": (
                f"No se pueden ligar: {sorted(faltan)}. Deben ser tuyas, del cliente de la oportunidad, "
                "sin autorizar y no estar en otra oportunidad."
            )})
        with transaction.atomic():
            # Pasan al dueño, como en ``transferir`` y ``cotizar`` (#679). El UPDATE repite el
            # filtro: si otra petición ligó una en medio, no se liga ninguna (#681).
            ligadas = Cotizacion.objects.filter(pk__in=ids).filter(libres).update(
                oportunidad=oportunidad, vendedor_id=oportunidad.vendedor_id
            )
            if ligadas != len(ids):
                raise ValidationError({"cotizaciones": "Otra persona cambió alguna de estas cotizaciones; vuelve a intentar."})

    @action(detail=True, methods=["delete"], url_path=r"cotizaciones/(?P<cotizacion_id>[^/.]+)")
    def desligar_cotizacion(self, request, pk=None, cotizacion_id=None):
        """Quita la cotización de la oportunidad (no la borra). Una autorizada no se quita. Sigue
        siendo del dueño de la oportunidad: al ligarla pasó a él y no se guarda el anterior (#688)."""
        oportunidad = self.get_object()
        cotizacion = cotizaciones_visibles(
            Cotizacion.objects.filter(pk=_id_valido(cotizacion_id, "cotizacion"), oportunidad=oportunidad),
            request.user,
        ).first()
        if cotizacion is None:
            raise NotFound("La cotización no está ligada a esta oportunidad.")
        if cotizacion.estatus == ESTATUS_AUTORIZADA:
            raise ValidationError({"cotizacion": "Una cotización autorizada no se quita de la oportunidad."})
        Cotizacion.objects.filter(pk=cotizacion.pk).update(oportunidad=None)
        return Response(status=204)

    @action(detail=True, methods=["post"])
    def cotizar(self, request, pk=None):
        """Crea una cotización en Borrador ligada a la oportunidad. Desde ahí sigue el flujo de siempre."""
        oportunidad = self.get_object()
        _se_puede_cotizar(oportunidad)
        # La cotización no enmascara al cliente: con uno oculto mostraría sus datos (#1347).
        # Misma regla y mismo mensaje que ``OportunidadSerializer.validate_cliente``.
        if not clientes_visibles(clientes_base(), request.user).filter(pk=oportunidad.cliente_id).exists():
            raise ValidationError({"cliente": "Cliente no encontrado."})
        sucursal = getattr(request.user, "sucursal_default", None)
        if sucursal is not None and sucursal.empresa_id != oportunidad.empresa_id:
            raise ValidationError({"sucursal": "Tu sucursal no pertenece a la empresa de la oportunidad."})
        cotizacion = Cotizacion.objects.create(
            empresa_id=oportunidad.empresa_id,
            vendedor=oportunidad.vendedor,  # el dueño, también si cotiza un admin
            sucursal=sucursal,
            cliente_id=oportunidad.cliente_id,
            oportunidad=oportunidad,
            estatus=ESTATUS_BORRADOR,
        )
        return Response({"cotizacion_id": cotizacion.pk}, status=201)


class SeguimientoSerializer(ClienteVisibleMixin, serializers.ModelSerializer):
    # Contexto para pintar la fila de la agenda sin pedir cada oportunidad. Los nombres
    # salen igual que en ``OportunidadSerializer``, salvo el del cliente, que aquí solo
    # sale si el usuario puede ver a ese cliente.
    oportunidad_titulo = serializers.CharField(source="oportunidad.titulo", read_only=True)
    oportunidad_nombre_contacto = serializers.CharField(source="oportunidad.nombre_contacto", read_only=True)
    oportunidad_cliente_nombre = serializers.SerializerMethodField()
    vendedor_nombre = serializers.CharField(source="vendedor.get_full_name", read_only=True, default=None)

    class Meta:
        model = OportunidadSeguimiento
        fields = [
            "id", "oportunidad", "oportunidad_titulo", "oportunidad_nombre_contacto",
            "oportunidad_cliente_nombre", "vendedor", "vendedor_nombre", "tipo", "detalle",
            "fecha_recordatorio", "completado", "completado_at", "created_at",
        ]
        read_only_fields = ["vendedor", "completado_at", "created_at"]

    @staticmethod
    def _cliente_de(obj):
        return obj.oportunidad.cliente

    def get_oportunidad_cliente_nombre(self, obj) -> str | None:
        return self._nombre_cliente(obj)

    def validate_oportunidad(self, oportunidad):
        if self.instance is not None and oportunidad.pk != self.instance.oportunidad_id:
            raise serializers.ValidationError("No se puede cambiar la oportunidad de un seguimiento.")
        visibles = oportunidades_visibles(oportunidades_base(), self.context["request"].user)
        if not visibles.filter(pk=oportunidad.pk).exists():
            raise serializers.ValidationError("Oportunidad no encontrada.")
        return oportunidad


class SeguimientoViewSet(viewsets.ModelViewSet):
    """Seguimientos (nota, llamada, correo, visita, tarea) con fecha de recordatorio.

    ``?pendientes=true`` lista los no completados, por fecha de recordatorio; con ``?hasta=AAAA-MM-DD``
    solo los que tocan en esa fecha o antes (``?hasta=hoy`` usa el día de hoy).
    ``?oportunidad_vendedor=<id>`` deja solo los de las oportunidades de ese vendedor.
    """

    queryset = OportunidadSeguimiento.objects.select_related("oportunidad__cliente", "vendedor")
    serializer_class = SeguimientoSerializer
    http_method_names = ["get", "post", "patch", "delete"]
    pagination_class = PaginacionOpcionalLimitOffset
    # Explícitos: sin esto DRF acepta en ``?ordering=`` los ``source`` del serializer, y
    # ``vendedor__get_full_name`` no es una columna (500).
    ordering_fields = [
        "id", "oportunidad", "vendedor", "tipo", "detalle", "fecha_recordatorio",
        "completado", "completado_at", "created_at",
    ]

    def get_queryset(self):
        visibles = oportunidades_visibles(oportunidades_base(), self.request.user).values("pk")
        qs = super().get_queryset().filter(oportunidad_id__in=visibles)
        if self.action != "list":
            return qs
        params = self.request.query_params
        if _entero(params, "oportunidad") is not None:
            qs = qs.filter(oportunidad_id=_entero(params, "oportunidad"))
        # Dueño de la oportunidad, no autor del seguimiento. Filtra sobre lo ya visible:
        # nunca amplía el alcance.
        if _entero(params, "oportunidad_vendedor") is not None:
            qs = qs.filter(oportunidad__vendedor_id=_entero(params, "oportunidad_vendedor"))
        if params.get("tipo"):
            qs = qs.filter(tipo=params["tipo"])
        pendientes = (params.get("pendientes") or "").lower() in ("1", "true", "si", "sí")
        if pendientes:
            qs = qs.filter(completado=False).exclude(oportunidad__etapa=Oportunidad.Etapa.PERDIDA)
        hasta = params.get("hasta")
        if hasta:
            fecha = timezone.localdate() if hasta == "hoy" else parse_date(hasta)
            if fecha is None:
                raise error_de_parametro("hasta", "Fecha inválida (AAAA-MM-DD o 'hoy').")
            qs = qs.filter(fecha_recordatorio__isnull=False, fecha_recordatorio__lte=fecha)
        if pendientes:
            return qs.order_by(F("fecha_recordatorio").asc(nulls_last=True), "id")
        return qs

    def perform_create(self, serializer):
        serializer.save(vendedor=self.request.user)

    def perform_update(self, serializer):
        completado = serializer.validated_data.get("completado")
        extra = {}
        if completado is not None and completado != serializer.instance.completado:
            extra["completado_at"] = timezone.now() if completado else None
        serializer.save(**extra)

    @action(detail=True, methods=["post"])
    def completar(self, request, pk=None):
        seguimiento = self.get_object()
        if not seguimiento.completado:
            seguimiento.completado, seguimiento.completado_at = True, timezone.now()
            seguimiento.save(update_fields=["completado", "completado_at"])
        return Response(self.get_serializer(seguimiento).data)


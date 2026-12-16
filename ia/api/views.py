from django.conf import settings
from django.core import signing
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.utils.text import slugify
from django.db import transaction
from rest_framework import permissions, serializers, status
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView
from dataclasses import dataclass
from typing import Callable
import json
import secrets
import urllib.error
import urllib.request

from compras.models import OrdenCompra
from finanzas.api.views import _aplicar_scope_empresa as _aplicar_scope_empresa_finanzas
from finanzas.models import Factura
from finanzas.scope import por_sucursal as por_sucursal_finanzas
from nucleo.kpis import ENTERO_MAXIMO, error_de_parametro
from nucleo.models import Empresa
from nucleo.permisos import CODIGO_CLIENTES_CREAR, CODIGOS_COTIZACIONES, exigir_codigo
from nucleo.scope import empresa_ids_lectura
from nucleo.api.serializers import EmpresaSerializer
from seguridad.models import Rol
from terceros import facturama
from terceros.api.serializers import ClienteSerializer
from usuarios.api.serializers import UsuarioSerializer
from usuarios.models import Usuario
from ventas.models import Cotizacion, Pedido
from ventas.scope import cotizaciones_base, cotizaciones_visibles
from terceros.models import Cliente
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from datetime import date
from datetime import timedelta
from email.message import EmailMessage
import base64
from concurrent.futures import ThreadPoolExecutor
import binascii
import urllib.parse
from ia.models import CloudIntegration
from ia.views import GOOGLE_DRIVE_SCOPE, _google_drive_credentials_configured, _google_drive_refresh_token, _http_json


class AIAssistantAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        api_key = getattr(settings, "OPENAI_API_KEY", "") or ""
        base_url = (getattr(settings, "OPENAI_BASE_URL", "") or "https://api.openai.com/v1").rstrip("/")
        model = getattr(settings, "OPENAI_MODEL", "") or "gpt-4o-mini"

        if not api_key:
            return Response(
                {"error": "OPENAI_API_KEY no está configurado en el servidor."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        user_message = (request.data.get("message") or "").strip()
        if not user_message:
            return Response({"error": "message es requerido."}, status=status.HTTP_400_BAD_REQUEST)

        incoming_conversation = request.data.get("conversation")
        conversation = []
        if isinstance(incoming_conversation, list):
            for m in incoming_conversation[-20:]:
                if not isinstance(m, dict):
                    continue
                role = m.get("role")
                content = m.get("content")
                if role in ("user", "assistant") and isinstance(content, str) and content.strip():
                    conversation.append({"role": role, "content": content.strip()})

        now_str = timezone.now().strftime("%Y-%m-%d %H:%M")
        system_prompt = (
            f"Eres un asistente dentro de un ERP. Responde en español. Fecha y hora actual: {now_str}. "
            "Si necesitas datos del sistema (cotizaciones, clientes, pedidos, empresas, usuarios) usa herramientas. "
            "Nunca inventes números. "
            "Para crear recursos del sistema ERP, pide los campos requeridos y valida permisos: "
            "solo superuser puede crear empresas/roles; admin de empresa puede crear usuarios; "
            "usuarios normales no pueden crear recursos en el ERP. "
            "SIN EMBARGO, para el calendario y correos, TODOS los usuarios pueden crear eventos y enviar correos, asume que siempre tienen permiso."
        )

        messages = [{"role": "system", "content": system_prompt}]
        messages.extend(conversation)
        messages.append({"role": "user", "content": user_message})

        tools = self._tools_schema()
        tool_results = []

        for _ in range(3):
            ai = self._openai_chat(base_url=base_url, api_key=api_key, model=model, messages=messages, tools=tools)
            if "error" in ai:
                return Response(ai, status=status.HTTP_502_BAD_GATEWAY)

            choice = (ai.get("choices") or [{}])[0]
            msg = choice.get("message") or {}
            messages.append(msg)

            tool_calls = msg.get("tool_calls") or []
            if not tool_calls:
                return Response(
                    {
                        "reply": (msg.get("content") or "").strip(),
                        "tool_results": tool_results,
                    }
                )

            for tc in tool_calls:
                fn = (tc.get("function") or {})
                name = fn.get("name")
                raw_args = fn.get("arguments") or "{}"
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                except Exception:
                    args = {}

                result = self._execute_tool(request=request, name=name, args=args)
                tool_results.append({"name": name, "args": args, "result": result})
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.get("id"),
                        "content": json.dumps(result, ensure_ascii=False),
                    }
                )

        return Response(
            {
                "reply": "No pude completar la solicitud en este momento. Intenta reformular la petición.",
                "tool_results": tool_results,
            },
            status=status.HTTP_200_OK,
        )

    def _openai_chat(self, base_url, api_key, model, messages, tools):
        url = f"{base_url}/chat/completions"
        payload = {
            "model": model,
            "messages": messages,
            "tools": tools,
            "tool_choice": "auto",
            "temperature": 0.2,
            "stream": False,
        }
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                body = e.read().decode("utf-8")
            except Exception:
                body = ""
            return {"error": "OpenAI HTTPError", "status_code": e.code, "body": body}
        except Exception:
            return {"error": "OpenAI request failed"}

    def _tools_schema(self):
        return [
            {
                "type": "function",
                "function": {
                    "name": "get_counts",
                    "description": "Obtiene conteos (según el alcance/permisos del usuario) de empresas, usuarios y cotizaciones.",
                    "parameters": {
                        "type": "object",
                        "properties": {},
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "get_cotizaciones_summary",
                    "description": "Obtiene conteos de cotizaciones totales y autorizadas (aprobadas) para el usuario/empresa. Permite filtrar por periodo.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "period": {
                                "type": "string",
                                "description": "Opcional. hoy | este_mes | this_month | all",
                            },
                            "date_from": {"type": "string", "description": "Opcional. Fecha ISO YYYY-MM-DD"},
                            "date_to": {"type": "string", "description": "Opcional. Fecha ISO YYYY-MM-DD"},
                        },
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "get_clientes_count",
                    "description": "Obtiene el conteo de clientes activos según permisos (empresa completa o solo los asignados al vendedor).",
                    "parameters": {
                        "type": "object",
                        "properties": {},
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "get_last_cliente_compra",
                    "description": "Obtiene el último cliente que compró (último pedido autorizado/en proceso) según permisos. Permite filtrar por periodo.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "period": {
                                "type": "string",
                                "description": "Opcional. hoy | este_mes | this_month | all",
                            },
                            "date_from": {"type": "string", "description": "Opcional. Fecha ISO YYYY-MM-DD"},
                            "date_to": {"type": "string", "description": "Opcional. Fecha ISO YYYY-MM-DD"},
                        },
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "create_empresa",
                    "description": "Crea una empresa. Solo superuser.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "codigo": {"type": "string"},
                            "razon_social": {"type": "string"},
                            "nombre_comercial": {"type": "string"},
                            "rfc": {"type": "string"},
                            "email_contacto": {"type": "string"},
                            "telefono": {"type": "string"},
                            "sitio_web": {"type": "string"},
                            "moneda_base": {"type": "string"},
                            "timezone": {"type": "string"},
                            "idioma": {"type": "string"},
                            "logo_url": {"type": "string"},
                        },
                        "required": ["codigo", "razon_social"],
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "create_rol",
                    "description": "Crea un rol para una empresa. Solo superuser.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "empresa_id": {"type": "integer"},
                            "nombre": {"type": "string"},
                            "descripcion": {"type": "string"},
                            "clave_departamento": {"type": "string"},
                            "estatus": {"type": "string"},
                        },
                        "required": ["empresa_id", "nombre"],
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "create_usuario",
                    "description": "Crea un usuario. Superuser o admin de empresa (admin crea solo en su empresa).",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "username": {"type": "string"},
                            "email": {"type": "string"},
                            "first_name": {"type": "string"},
                            "last_name": {"type": "string"},
                            "telefono": {"type": "string"},
                            "avatar_url": {"type": "string"},
                            "empresa": {"type": "integer"},
                            "sucursal_default": {"type": "integer"},
                            "sucursales": {"type": "array", "items": {"type": "integer"}},
                            "departamentos": {"type": "array", "items": {"type": "integer"}},
                            "is_admin_empresa": {"type": "boolean"},
                            "password": {"type": "string"},
                            "roles": {"type": "array", "items": {"type": "integer"}},
                        },
                        "required": ["username", "email", "empresa", "sucursal_default"],
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "create_cliente",
                    "description": "Crea un cliente y lo asigna al vendedor actual. Campos opcionales para cotizaciones rápidas.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "razon_social": {"type": "string"},
                            "nombre": {"type": "string"},
                            "telefono": {"type": "string"},
                            "correo": {"type": "string"},
                            "rfc": {"type": "string"},
                            "sat_regimen_fiscal": {"type": "integer"},
                            "direccion_fiscal": {"type": "string"},
                            "colonia": {"type": "string"},
                            "codigo_postal": {"type": "string"},
                            "ciudad": {"type": "string"},
                            "estado": {"type": "string"},
                            "giro_empresarial": {"type": "string"},
                            "sat_uso_cfdi": {"type": "integer"},
                        },
                        "required": [
                            "nombre",
                        ],
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "create_calendar_event",
                    "description": "Crea un evento en el calendario del usuario. Solo si el usuario tiene Google Calendar conectado.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "summary": {"type": "string", "description": "Título del evento"},
                            "description": {"type": "string", "description": "Descripción del evento (opcional)"},
                            "start_date": {"type": "string", "description": "Fecha de inicio YYYY-MM-DD"},
                            "start_time": {"type": "string", "description": "Hora de inicio HH:MM (opcional para eventos de todo el día)"},
                            "end_date": {"type": "string", "description": "Fecha de fin YYYY-MM-DD"},
                            "end_time": {"type": "string", "description": "Hora de fin HH:MM (opcional para eventos de todo el día)"},
                        },
                        "required": ["summary", "start_date"],
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "send_email",
                    "description": "Envía un correo electrónico desde la cuenta del usuario. Solo si el usuario tiene Gmail conectado.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "to": {"type": "string", "description": "Dirección de correo del destinatario"},
                            "subject": {"type": "string", "description": "Asunto del correo"},
                            "body": {"type": "string", "description": "Cuerpo del correo en texto plano"},
                        },
                        "required": ["to", "subject", "body"],
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "get_pending_summary",
                    "description": "Obtiene un resumen de próximos eventos en el calendario y los correos recientes recibidos en la bandeja de entrada.",
                    "parameters": {
                        "type": "object",
                        "properties": {},
                        "additionalProperties": False,
                    },
                },
            },
        ]

    def _execute_tool(self, request, name, args):
        if name == "get_counts":
            return self._tool_get_counts(request)
        if name == "get_cotizaciones_summary":
            return self._tool_get_cotizaciones_summary(request, args)
        if name == "get_clientes_count":
            return self._tool_get_clientes_count(request)
        if name == "get_last_cliente_compra":
            return self._tool_get_last_cliente_compra(request, args)
        if name == "create_empresa":
            return self._tool_create_empresa(request, args)
        if name == "create_rol":
            return self._tool_create_rol(request, args)
        if name == "create_usuario":
            return self._tool_create_usuario(request, args)
        if name == "create_cliente":
            return self._tool_create_cliente(request, args)
        if name == "create_calendar_event":
            return self._tool_create_calendar_event(request, args)
        if name == "send_email":
            return self._tool_send_email(request, args)
        if name == "get_pending_summary":
            return self._tool_get_pending_summary(request, args)
        return {"ok": False, "error": f"Herramienta desconocida: {name}"}

    def _parse_date_filters(self, args):
        period = (args or {}).get("period")
        date_from_raw = (args or {}).get("date_from")
        date_to_raw = (args or {}).get("date_to")
        if isinstance(date_from_raw, str) and date_from_raw.strip():
            try:
                d_from = date.fromisoformat(date_from_raw.strip())
            except ValueError:
                d_from = None
        else:
            d_from = None
        if isinstance(date_to_raw, str) and date_to_raw.strip():
            try:
                d_to = date.fromisoformat(date_to_raw.strip())
            except ValueError:
                d_to = None
        else:
            d_to = None
        if d_from or d_to:
            return d_from, d_to
        period = (period or "all").strip().lower()
        today = timezone.localdate()
        if period in ("hoy", "today"):
            return today, today
        if period in ("este_mes", "this_month", "mes_actual"):
            first_day = today.replace(day=1)
            return first_day, today
        return None, None

    def _tool_get_counts(self, request):
        user = request.user

        if getattr(user, "is_superuser", False):
            empresas_qs = Empresa.objects.filter(activo=True)
        else:
            empresa_ids = []
            if getattr(user, "empresa_id", None):
                empresa_ids.append(user.empresa_id)
            try:
                empresa_ids += list(user.empresas.values_list("pk", flat=True))
            except Exception:
                pass
            empresas_qs = Empresa.objects.filter(activo=True, pk__in=set(empresa_ids))

        if getattr(user, "is_superuser", False):
            usuarios_qs = Usuario.objects.all()
        else:
            empresa = getattr(user, "empresa", None)
            usuarios_qs = Usuario.objects.filter(empresa=empresa) if empresa else Usuario.objects.none()

        cot_qs = Cotizacion.objects.all()
        if not getattr(user, "is_superuser", False):
            empresa = getattr(user, "empresa", None)
            if empresa:
                cot_qs = cot_qs.filter(empresa=empresa)
                if not getattr(user, "is_admin_empresa", False):
                    cot_qs = cot_qs.filter(vendedor=user)
            else:
                cot_qs = cot_qs.none()

        return {
            "ok": True,
            "scope": {
                "is_superuser": bool(getattr(user, "is_superuser", False)),
                "is_admin_empresa": bool(getattr(user, "is_admin_empresa", False)),
                "empresa_id": getattr(user, "empresa_id", None),
            },
            "counts": {
                "empresas": empresas_qs.count(),
                "usuarios": usuarios_qs.count(),
                "cotizaciones": cot_qs.count(),
            },
        }

    def _tool_get_cotizaciones_summary(self, request, args):
        user = request.user
        cot_qs = Cotizacion.objects.all()
        if not getattr(user, "is_superuser", False):
            empresa = getattr(user, "empresa", None)
            if empresa:
                cot_qs = cot_qs.filter(empresa=empresa)
                if not getattr(user, "is_admin_empresa", False):
                    cot_qs = cot_qs.filter(vendedor=user)
            else:
                cot_qs = cot_qs.none()

        d_from, d_to = self._parse_date_filters(args)
        if d_from and d_to:
            cot_qs = cot_qs.filter(created_at__date__gte=d_from, created_at__date__lte=d_to)
        elif d_from:
            cot_qs = cot_qs.filter(created_at__date__gte=d_from)
        elif d_to:
            cot_qs = cot_qs.filter(created_at__date__lte=d_to)

        total = cot_qs.count()
        aprobadas = cot_qs.filter(estatus=3).count()
        return {
            "ok": True,
            "filters": {"date_from": d_from.isoformat() if d_from else None, "date_to": d_to.isoformat() if d_to else None},
            "counts": {"cotizaciones": total, "cotizaciones_aprobadas": aprobadas},
        }

    def _tool_get_clientes_count(self, request):
        user = request.user
        qs = Cliente.objects.filter(activo=True)
        if getattr(user, "is_superuser", False):
            return {"ok": True, "counts": {"clientes": qs.count()}}
        empresa = getattr(user, "empresa", None)
        if not empresa:
            return {"ok": True, "counts": {"clientes": 0}}
        qs = qs.filter(empresa=empresa)
        if getattr(user, "is_admin_empresa", False):
            return {"ok": True, "counts": {"clientes": qs.count()}}
        qs = qs.filter(vendedores__id=getattr(user, "id", None))
        return {"ok": True, "counts": {"clientes": qs.count()}}

    def _tool_get_last_cliente_compra(self, request, args):
        from ventas.services.pedido_field_filter_service import puede_ver_contabilidad

        user = request.user
        ver_importes = puede_ver_contabilidad(user)
        from ventas.scope import pedidos_base, pedidos_venta_real, pedidos_visibles

        # Alcance canónico de pedidos (``ventas.scope``): sólo la empresa activa,
        # superusuario incluido (EC-798/EC-839); sin empresa, nada. Encima, la
        # misma regla de "compra" que ``fecha_ultima_compra`` de Mesa de Control
        # (EC-830): sólo ventas reales, sin muestras, errores, borradores, por
        # autorizar ni cancelados.
        pedidos_qs = pedidos_venta_real(pedidos_visibles(pedidos_base(), user))
        # Dentro de la empresa, superusuario y admin ven todo; el resto, sólo los
        # pedidos de sus clientes o de sus cotizaciones.
        if not (getattr(user, "is_superuser", False) or getattr(user, "is_admin_empresa", False)):
            pedidos_qs = pedidos_qs.filter(Q(cliente__vendedores=user) | Q(cotizacion__vendedor=user))

        d_from, d_to = self._parse_date_filters(args)
        if d_from and d_to:
            pedidos_qs = pedidos_qs.filter(created_at__date__gte=d_from, created_at__date__lte=d_to)
        elif d_from:
            pedidos_qs = pedidos_qs.filter(created_at__date__gte=d_from)
        elif d_to:
            pedidos_qs = pedidos_qs.filter(created_at__date__lte=d_to)

        pedido = pedidos_qs.order_by("-created_at", "-id").select_related("cliente").first()
        if not pedido:
            return {
                "ok": True,
                "filters": {"date_from": d_from.isoformat() if d_from else None, "date_to": d_to.isoformat() if d_to else None},
                "last_purchase": None,
                "puede_ver_importes": ver_importes,
            }
        cliente = getattr(pedido, "cliente", None)
        compra = {
            "pedido_id": pedido.pk,
            "folio": getattr(pedido, "folio", None),
            "fecha": pedido.created_at.isoformat() if getattr(pedido, "created_at", None) else None,
            "cliente": {
                "id": getattr(cliente, "pk", None),
                "razon_social": getattr(cliente, "razon_social", None),
                "nombre": getattr(cliente, "nombre", None),
                "rfc": getattr(cliente, "rfc", None),
            },
        }
        # Misma regla de importes que el listado y el detalle de pedidos (EC-784):
        # el monto sólo se agrega si el usuario lo ve.
        if ver_importes:
            compra["gran_total"] = str(getattr(pedido, "gran_total", ""))
        return {
            "ok": True,
            "filters": {"date_from": d_from.isoformat() if d_from else None, "date_to": d_to.isoformat() if d_to else None},
            "last_purchase": compra,
            # El resultado va al modelo (mensaje ``tool``) y al front (``tool_results``):
            # con la señal, el asistente puede decir que el monto no está disponible.
            "puede_ver_importes": ver_importes,
        }

    def _tool_create_empresa(self, request, args):
        user = request.user
        if not getattr(user, "is_superuser", False):
            return {"ok": False, "error": "No autorizado. Solo superuser puede crear empresas."}

        serializer = EmpresaSerializer(data=args, context={"request": request})
        if not serializer.is_valid():
            return {"ok": False, "error": "Validación falló", "details": serializer.errors}

        empresa = serializer.save()

        if not getattr(user, "empresa_id", None):
            user.empresa = empresa
            user.is_admin_empresa = True
            user.save(update_fields=["empresa", "is_admin_empresa"])
        try:
            user.empresas.add(empresa)
        except Exception:
            pass

        return {"ok": True, "empresa": {"id": empresa.pk, "codigo": empresa.codigo, "razon_social": empresa.razon_social}}

    def _tool_create_rol(self, request, args):
        user = request.user
        if not getattr(user, "is_superuser", False):
            return {"ok": False, "error": "No autorizado. Solo superuser puede crear roles."}

        empresa_id = args.get("empresa_id")
        nombre = (args.get("nombre") or "").strip()
        if not empresa_id or not nombre:
            return {"ok": False, "error": "empresa_id y nombre son requeridos."}

        try:
            empresa = Empresa.objects.get(pk=empresa_id, activo=True)
        except Empresa.DoesNotExist:
            return {"ok": False, "error": "Empresa no existe o está inactiva."}

        descripcion = args.get("descripcion") or ""
        clave_departamento = args.get("clave_departamento")
        estatus = args.get("estatus") or "activo"

        rol = Rol(
            empresa=empresa,
            codigo="tmp",
            nombre=nombre,
            descripcion=descripcion,
            clave_departamento=clave_departamento,
            estatus=estatus,
        )
        rol.save()
        rol.codigo = f"{slugify(nombre)[:10]}-{rol.pk}"
        rol.save(update_fields=["codigo"])

        return {"ok": True, "rol": {"id": rol.pk, "codigo": rol.codigo, "nombre": rol.nombre, "empresa_id": empresa.pk}}

    def _tool_create_usuario(self, request, args):
        request_user = request.user
        is_superuser = bool(getattr(request_user, "is_superuser", False))
        is_admin_empresa = bool(getattr(request_user, "is_admin_empresa", False))

        if not (is_superuser or is_admin_empresa):
            return {"ok": False, "error": "No autorizado. Solo superuser o admin de empresa puede crear usuarios."}

        payload = dict(args or {})

        if not is_superuser and is_admin_empresa:
            payload["empresa"] = getattr(request_user, "empresa_id", None)

        # Banderas de privilegio, sucursal por defecto, sucursales y departamentos
        # se validan en ``UsuarioSerializer.validate``, igual que en
        # ``/api/v1/usuarios/`` (EC-844). Las banderas responden PermissionDenied.
        serializer = UsuarioSerializer(data=payload, context={"request": request})
        try:
            if not serializer.is_valid():
                return {"ok": False, "error": "Validación falló", "details": serializer.errors}
        except PermissionDenied as exc:
            return {"ok": False, "error": str(exc.detail)}

        created_user = serializer.save()
        return {
            "ok": True,
            "usuario": {
                "id": created_user.pk,
                "username": created_user.username,
                "email": created_user.email,
                "empresa_id": created_user.empresa_id,
            },
        }

    def _tool_create_cliente(self, request, args):
        user = request.user
        empresa = getattr(user, "empresa", None)
        if not empresa:  # también el superusuario: sin empresa el cliente queda huérfano (#686)
            return {"ok": False, "error": "No tienes empresa activa para crear clientes."}
        try:  # #1896: el mismo código que ``POST /terceros/clientes/``
            exigir_codigo(request, CODIGO_CLIENTES_CREAR)
        except PermissionDenied as exc:
            return {"ok": False, "error": str(exc.detail)}

        payload = dict(args or {})
        serializer = ClienteSerializer(data=payload, context={"request": request})
        if not serializer.is_valid():
            return {"ok": False, "error": "Validación falló", "details": serializer.errors}

        # Igual que ``POST /terceros/clientes/``: si Facturama no lo guarda, tampoco el ERP (#671).
        try:
            with transaction.atomic():
                cliente = serializer.save(empresa=empresa)
                try:
                    cliente.vendedores.add(user)
                except Exception:
                    pass
                sincronizado = facturama.sincronizar(cliente)
        except ValidationError as exc:
            return {"ok": False, "error": "Facturama no guardó el cliente", "details": exc.detail}

        return {
            "ok": True,
            "cliente": {"id": cliente.pk, "razon_social": cliente.razon_social, "empresa_id": cliente.empresa_id},
            "facturama_sincronizado": sincronizado,
        }

    def _tool_create_calendar_event(self, request, args):
        user = request.user
        integration = CloudIntegration.objects.filter(user=user, provider=CloudIntegration.PROVIDER_GOOGLE_DRIVE).first()
        if not integration or not integration.access_token:
            return {"ok": False, "error": "No tienes conectada la cuenta de Google para acceder a Calendario."}
            
        scopes = integration.metadata.get("scope", "") if integration.metadata else ""
        if "calendar" not in scopes.lower():
            return {"ok": False, "error": "Se requieren permisos de Calendario en tu cuenta de Google. Vuelve a conectarla."}

        try:
            access_token = _google_drive_refresh_token(integration)
        except Exception:
            return {"ok": False, "error": "Tu sesión de Google expiró. Vuelve a conectarte."}

        summary = args.get("summary")
        description = args.get("description", "")
        start_date = args.get("start_date")
        start_time = args.get("start_time")
        end_date = args.get("end_date") or start_date
        end_time = args.get("end_time")

        if not summary or not start_date:
            return {"ok": False, "error": "Faltan campos obligatorios para el evento (summary, start_date)."}

        try:
            import datetime
            # Construct ISO 8601 strings
            if start_time:
                if len(start_time) == 4: start_time = f"0{start_time}"
                start_dt = f"{start_date}T{start_time}:00"
                
                if not end_time:
                    try:
                        h, m = map(int, start_time.split(':'))
                        h = (h + 1) % 24
                        end_time = f"{h:02d}:{m:02d}"
                    except:
                        end_time = start_time
                elif len(end_time) == 4:
                    end_time = f"0{end_time}"
                    
                end_dt = f"{end_date}T{end_time}:00"
                start_data = {"dateTime": start_dt, "timeZone": getattr(settings, "TIME_ZONE", "UTC")}
                end_data = {"dateTime": end_dt, "timeZone": getattr(settings, "TIME_ZONE", "UTC")}
            else:
                # All day event
                start_data = {"date": start_date}
                try:
                    ed = datetime.datetime.strptime(end_date, "%Y-%m-%d").date() + datetime.timedelta(days=1)
                    end_date_exclusive = ed.isoformat()
                except Exception:
                    end_date_exclusive = end_date
                end_data = {"date": end_date_exclusive}

            event_body = {
                "summary": summary,
                "description": description,
                "start": start_data,
                "end": end_data,
            }

            _http_json(
                "https://www.googleapis.com/calendar/v3/calendars/primary/events",
                method="POST",
                headers={"Authorization": f"Bearer {access_token}"},
                json_data=event_body
            )
            return {"ok": True, "message": "Evento creado correctamente."}
        except Exception:
            return {"ok": False, "error": "Error al crear el evento en el calendario."}

    def _tool_send_email(self, request, args):
        user = request.user
        integration = CloudIntegration.objects.filter(user=user, provider=CloudIntegration.PROVIDER_GOOGLE_DRIVE).first()
        if not integration or not integration.access_token:
            return {"ok": False, "error": "No tienes conectada la cuenta de Google para acceder a Gmail."}

        try:
            access_token = _google_drive_refresh_token(integration)
        except Exception:
            return {"ok": False, "error": "Tu sesión de Google expiró. Vuelve a conectarte."}

        to_email = args.get("to")
        subject = args.get("subject", "(Sin asunto)")
        body = args.get("body", "")

        if not to_email or not body:
            return {"ok": False, "error": "Faltan campos obligatorios para enviar el correo (to, body)."}

        try:
            message = EmailMessage()
            message.set_content(body)
            message['To'] = to_email
            message['From'] = integration.account_email
            message['Subject'] = subject

            encoded_message = base64.urlsafe_b64encode(message.as_bytes()).decode('utf-8')

            _http_json(
                "https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
                method="POST",
                headers={"Authorization": f"Bearer {access_token}"},
                json_data={"raw": encoded_message}
            )
            return {"ok": True, "message": "Correo enviado correctamente."}
        except Exception:
            return {"ok": False, "error": "Error al enviar el correo."}

    def _tool_get_pending_summary(self, request, args):
        user = request.user
        integration = CloudIntegration.objects.filter(user=user, provider=CloudIntegration.PROVIDER_GOOGLE_DRIVE).first()
        if not integration or not integration.access_token:
            return {"ok": False, "error": "No tienes conectada la cuenta de Google. Conéctala para obtener resumen."}

        try:
            access_token = _google_drive_refresh_token(integration)
        except Exception:
            return {"ok": False, "error": "Tu sesión de Google expiró. Vuelve a conectarte."}

        summary_data = {"events": [], "emails": []}

        # Fetch upcoming events
        try:
            now = timezone.now().isoformat()
            url = f"https://www.googleapis.com/calendar/v3/calendars/primary/events?timeMin={urllib.parse.quote(now)}&maxResults=5&singleEvents=true&orderBy=startTime"
            response = _http_json(
                url,
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Accept": "application/json",
                }
            )
            for item in response.get("items", []):
                start = item.get("start", {}).get("dateTime") or item.get("start", {}).get("date")
                end = item.get("end", {}).get("dateTime") or item.get("end", {}).get("date")
                summary_data["events"].append({
                    "summary": item.get("summary") or "Sin título",
                    "start": start,
                    "end": end,
                })
        except Exception:
            pass

        # Fetch recent unread emails
        try:
            response = _http_json(
                "https://gmail.googleapis.com/gmail/v1/users/me/messages?maxResults=5&q=in:inbox is:unread",
                headers={"Authorization": f"Bearer {access_token}"}
            )
            for msg in response.get("messages", []):
                msg_detail = _http_json(
                    f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{msg['id']}?format=metadata&metadataHeaders=Subject&metadataHeaders=From",
                    headers={"Authorization": f"Bearer {access_token}"}
                )
                headers = {h['name']: h['value'] for h in msg_detail.get('payload', {}).get('headers', [])}
                from_header = headers.get('From', '')
                from_name = from_header.split('<')[0].strip().strip('"\'') if '<' in from_header else from_header
                summary_data["emails"].append({
                    "subject": headers.get('Subject', '(Sin asunto)'),
                    "from": from_name,
                })
        except Exception:
            pass

        return {"ok": True, "summary": summary_data}


# #1717: respuestas de ``calendar/events`` cuando Google responde con error. Antes
# cualquier ``HTTPError`` era un 502 «reconectar», también el 400 de un parámetro mal
# formado: el cliente no distinguía un error suyo, un acceso revocado y una caída.
CALENDARIO_RECONECTAR = {
    "ok": False,
    "error": "Google rechazó el acceso a tu calendario. Desconecta y vuelve a conectar tu cuenta de Google.",
    "reconnect_required": True,
}
CALENDARIO_SIN_RESPUESTA = {
    "ok": False,
    "error": "No se pudo consultar Google Calendar. Intenta de nuevo en unos minutos.",
}


def _instante_param(request, nombre):
    """#1718: instante ISO 8601 **con zona** del query string, como lo pide Google
    (``2026-12-08T10:00:00-06:00`` o ``2026-12-08T16:00:00.000Z`` de ``toISOString()``);
    vacío → ``None``. Inválido o sin zona → 400 ``{nombre: [...]}`` sin llamar a Google:
    antes iba tal cual, Google respondía 400 y salía como el 502 «reconectar»."""
    valor = (request.query_params.get(nombre) or "").strip()
    if not valor:
        return None
    try:
        instante = parse_datetime(valor)
    except ValueError:
        instante = None
    if instante is None or timezone.is_naive(instante):
        raise error_de_parametro(
            nombre, "Fecha y hora ISO 8601 con zona, p. ej. 2026-12-08T10:00:00-06:00 o 2026-12-08T16:00:00Z."
        )
    return instante


def _marcar_reconexion(integration):
    """#1796: Google rechazó el acceso (``invalid_grant`` al refrescar o 401/403 de su
    API). Queda en ``metadata["reconnect_required"]`` para que ``oauth/status`` lo diga
    hasta que el callback de OAuth reconecte; antes solo lo decía la llamada que falló.
    Sin migración; no escribe si ya estaba marcada."""
    metadata = integration.metadata or {}
    if metadata.get("reconnect_required"):
        return
    integration.metadata = {**metadata, "reconnect_required": True}
    integration.save(update_fields=["metadata", "updated_at"])


def _error_de_google(exc, *, integration, rechazo, reconectar, caida):
    """#1717: el código del ``HTTPError`` de Google decide la respuesta: su 400 es un
    error de la petición (``rechazo``), 401/403 piden reconectar (``reconectar``, como la
    integración sin permisos, y marcan la integración, #1796) y el resto (5xx, 429…) es un
    502 (``caida``). Lo comparten Calendar y Gmail (#1790)."""
    if exc.code == 400:
        return Response({"ok": False, "error": rechazo}, status=status.HTTP_400_BAD_REQUEST)
    if exc.code in (401, 403):
        _marcar_reconexion(integration)
        return Response(reconectar, status=status.HTTP_400_BAD_REQUEST)
    return Response(caida, status=status.HTTP_502_BAD_GATEWAY)


def _token_de_google(integration, *, reconectar, caida):
    """``(access_token, None)``, o ``(None, Response)`` si Google no refresca el token.
    Su 400 es ``invalid_grant`` (refresh token revocado o vencido): pide reconectar y
    marca la integración (#1796); otro ``HTTPError``, sin red o sin respuesta a tiempo,
    502. Antes la excepción salía como un 500 sin manejar (#1717 en Calendar, #1790 en
    Gmail)."""
    try:
        return _google_drive_refresh_token(integration), None
    except urllib.error.HTTPError as e:
        if e.code == 400:
            _marcar_reconexion(integration)
            return None, Response(reconectar, status=status.HTTP_400_BAD_REQUEST)
        return None, Response(caida, status=status.HTTP_502_BAD_GATEWAY)
    except (urllib.error.URLError, TimeoutError):  # sin red o sin respuesta a tiempo
        return None, Response(caida, status=status.HTTP_502_BAD_GATEWAY)


def _error_de_google_calendar(exc, integration):
    return _error_de_google(
        exc,
        integration=integration,
        rechazo="Google Calendar rechazó los parámetros de la consulta.",
        reconectar=CALENDARIO_RECONECTAR,
        caida=CALENDARIO_SIN_RESPUESTA,
    )


class GoogleCalendarEventsAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def _get_integration(self, user):
        integration = CloudIntegration.objects.filter(
            user=user, provider=CloudIntegration.PROVIDER_GOOGLE_DRIVE
        ).first()
        if not integration or not integration.access_token:
            return None, {
                "ok": False,
                "error": "Conecta tu cuenta de Google primero para usar Calendario.",
                "reconnect_required": True,
            }
        scopes = integration.metadata.get("scope", "") if integration.metadata else ""
        if "calendar" not in (scopes or "").lower():
            return None, {
                "ok": False,
                "error": "Se requieren permisos de Calendario. Desconecta y vuelve a conectar tu cuenta de Google.",
                "reconnect_required": True,
            }
        return integration, None

    def get(self, request):
        integration, error = self._get_integration(request.user)
        if error:
            return Response(error, status=status.HTTP_400_BAD_REQUEST)

        time_min = _instante_param(request, "timeMin")
        time_max = _instante_param(request, "timeMax")
        max_results_raw = (request.query_params.get("maxResults") or "").strip()
        page_token = (request.query_params.get("pageToken") or "").strip()

        # ``timeMax`` es exclusivo: Google rechaza un rango vacío o al revés. Sin
        # ``timeMin`` la consulta empieza ahora, así que el error es un ``timeMax`` pasado.
        time_min_enviado = time_min is not None
        if time_min is None:
            time_min = timezone.now()
        if time_max is not None and time_min >= time_max:
            if time_min_enviado:
                raise error_de_parametro("timeMin", "Debe ser anterior a `timeMax`.")
            raise error_de_parametro("timeMax", "Debe ser posterior a ahora: sin `timeMin`, la consulta empieza ahora.")

        max_results = 50
        if max_results_raw:
            try:
                max_results = int(max_results_raw)
            except Exception:
                max_results = 50
        max_results = max(1, min(max_results, 250))

        qp = {
            "timeMin": time_min.isoformat(),
            "maxResults": str(max_results),
            "singleEvents": "true",
            "orderBy": "startTime",
        }
        if time_max is not None:
            qp["timeMax"] = time_max.isoformat()
        if page_token:
            qp["pageToken"] = page_token

        url = "https://www.googleapis.com/calendar/v3/calendars/primary/events?" + urllib.parse.urlencode(
            qp, quote_via=urllib.parse.quote
        )

        # Ya con los parámetros validados: uno inválido no refresca el token.
        access_token, error = _token_de_google(
            integration, reconectar=CALENDARIO_RECONECTAR, caida=CALENDARIO_SIN_RESPUESTA
        )
        if error:
            return error

        try:
            response = _http_json(
                url,
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Accept": "application/json",
                },
            )
        except urllib.error.HTTPError as e:
            return _error_de_google_calendar(e, integration)
        except Exception:
            return Response(
                {"ok": False, "error": "Error inesperado al cargar eventos."},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        events = []
        for item in response.get("items") or []:
            start = item.get("start", {}).get("dateTime") or item.get("start", {}).get("date")
            end = item.get("end", {}).get("dateTime") or item.get("end", {}).get("date")
            events.append(
                {
                    "id": item.get("id"),
                    "summary": item.get("summary") or "Sin título",
                    "description": item.get("description") or "",
                    "htmlLink": item.get("htmlLink"),
                    "start": start,
                    "end": end,
                    "status": item.get("status"),
                    "creator": item.get("creator", {}).get("email"),
                    "updated": item.get("updated"),
                    "location": item.get("location") or "",
                }
            )

        return Response(
            {
                "ok": True,
                "events": events,
                "nextPageToken": response.get("nextPageToken"),
            }
        )

    def post(self, request):
        integration, error = self._get_integration(request.user)
        if error:
            return Response(error, status=status.HTTP_400_BAD_REQUEST)

        access_token = _google_drive_refresh_token(integration)

        summary = (request.data.get("summary") or "").strip()
        description = request.data.get("description") or ""
        start_date = (request.data.get("start_date") or "").strip()
        start_time = (request.data.get("start_time") or "").strip()
        end_date = (request.data.get("end_date") or "").strip()
        end_time = (request.data.get("end_time") or "").strip()

        if not summary or not start_date:
            return Response(
                {"ok": False, "error": "summary y start_date son requeridos."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not end_date:
            end_date = start_date

        try:
            if start_time:
                start_dt = f"{start_date}T{start_time}:00"
                if end_time:
                    end_dt = f"{end_date}T{end_time}:00"
                else:
                    try:
                        hh, mm = [int(x) for x in start_time.split(":")]
                        end_dt = f"{end_date}T{(hh + 1) % 24:02d}:{mm:02d}:00"
                    except Exception:
                        end_dt = f"{end_date}T{start_time}:00"
                start_data = {"dateTime": start_dt, "timeZone": getattr(settings, "TIME_ZONE", "UTC")}
                end_data = {"dateTime": end_dt, "timeZone": getattr(settings, "TIME_ZONE", "UTC")}
            else:
                end_exclusive = (date.fromisoformat(end_date) + timedelta(days=1)).isoformat()
                start_data = {"date": start_date}
                end_data = {"date": end_exclusive}
        except Exception:
            return Response(
                {"ok": False, "error": "Fechas u horas inválidas."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        event_body = {
            "summary": summary,
            "description": description,
            "start": start_data,
            "end": end_data,
        }

        try:
            created = _http_json(
                "https://www.googleapis.com/calendar/v3/calendars/primary/events",
                method="POST",
                headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
                json_data=event_body,
            )
        except urllib.error.HTTPError:
            return Response(
                {"ok": False, "error": "Error al crear el evento en el calendario."},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        except Exception:
            return Response(
                {"ok": False, "error": "Error inesperado al crear el evento."},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        return Response(
            {
                "ok": True,
                "event": {
                    "id": created.get("id"),
                    "htmlLink": created.get("htmlLink"),
                    "status": created.get("status"),
                },
            },
            status=status.HTTP_201_CREATED,
        )


def _is_production_like() -> bool:
    return bool(getattr(settings, "IS_VERCEL", False) or (getattr(settings, "ENVIRONMENT", "") or "").lower() == "production")


def _cookie_samesite() -> str:
    return "None" if _is_production_like() else "Lax"


IA_GOOGLE_OAUTH_STATE_COOKIE = "ia_google_oauth_state"
IA_GOOGLE_OAUTH_USER_COOKIE = "ia_google_oauth_user"
IA_GOOGLE_OAUTH_NEXT_COOKIE = "ia_google_oauth_next"
IA_GOOGLE_OAUTH_STATE_SALT = "ia-google-oauth-state"


def _clean_next_url(value: str | None) -> str:
    raw = (value or "").strip()
    if not raw:
        return ""

    parsed = urllib.parse.urlparse(raw)
    if not parsed.scheme or not parsed.netloc:
        return ""

    host = (parsed.hostname or "").lower()
    if host in ("localhost", "127.0.0.1") or host.endswith(".vercel.app") or host.endswith(".onrender.com"):
        return raw

    return ""


class GoogleOAuthConnectAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        if not _google_drive_credentials_configured():
            return Response(
                {"ok": False, "error": "Falta configurar GOOGLE_DRIVE_CLIENT_ID y GOOGLE_DRIVE_CLIENT_SECRET."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        existing = CloudIntegration.objects.filter(user=request.user).exclude(provider=CloudIntegration.PROVIDER_GOOGLE_DRIVE).first()
        if existing:
            return Response(
                {"ok": False, "error": "Ya tienes una nube conectada. Desconéctala antes de elegir otra."},
                status=status.HTTP_409_CONFLICT,
            )

        next_url = _clean_next_url(request.data.get("next") or request.query_params.get("next"))
        state_payload = {
            "uid": getattr(request.user, "id", None),
            "next": next_url,
            "nonce": secrets.token_urlsafe(16),
        }
        state = signing.dumps(state_payload, salt=IA_GOOGLE_OAUTH_STATE_SALT, compress=True)
        redirect_uri = request.build_absolute_uri(reverse("ai_google_oauth_callback"))
        client_id = (getattr(settings, "GOOGLE_DRIVE_CLIENT_ID", "") or "").strip()

        user_payload = {"uid": getattr(request.user, "id", None)}
        signed_user = signing.dumps(user_payload, salt="ia-google-oauth", compress=True)
        signed_next = signing.dumps({"next": next_url}, salt="ia-google-oauth-next", compress=True) if next_url else ""

        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "true",
            "scope": GOOGLE_DRIVE_SCOPE,
            "state": state,
        }
        auth_url = f"https://accounts.google.com/o/oauth2/v2/auth?{urllib.parse.urlencode(params)}"

        response = Response(
            {
                "ok": True,
                "provider": CloudIntegration.PROVIDER_GOOGLE_DRIVE,
                "auth_url": auth_url,
                "redirect_uri": redirect_uri,
                "scope": GOOGLE_DRIVE_SCOPE,
            },
            status=status.HTTP_200_OK,
        )

        cookie_kwargs = {
            "max_age": 600,
            "secure": _is_production_like(),
            "httponly": True,
            "samesite": _cookie_samesite(),
            "path": "/",
        }
        response.set_cookie(IA_GOOGLE_OAUTH_STATE_COOKIE, state, **cookie_kwargs)
        response.set_cookie(IA_GOOGLE_OAUTH_USER_COOKIE, signed_user, **cookie_kwargs)
        response.set_cookie(IA_GOOGLE_OAUTH_NEXT_COOKIE, signed_next, **cookie_kwargs)
        return response


class GoogleOAuthCallbackAPIView(APIView):
    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def get(self, request):
        qs = request.query_params
        oauth_error = (qs.get("error") or "").strip()
        code = (qs.get("code") or "").strip()
        state = (qs.get("state") or "").strip()

        cookies = getattr(request, "COOKIES", None) or getattr(getattr(request, "_request", None), "COOKIES", {})
        expected_state = (cookies.get(IA_GOOGLE_OAUTH_STATE_COOKIE) or "").strip()
        signed_user = (cookies.get(IA_GOOGLE_OAUTH_USER_COOKIE) or "").strip()
        cookie_next_url = _clean_next_url(cookies.get(IA_GOOGLE_OAUTH_NEXT_COOKIE) or "")

        signed_state_user_id = None
        signed_state_next_url = ""
        if state:
            try:
                signed_state = signing.loads(state, salt=IA_GOOGLE_OAUTH_STATE_SALT, max_age=900)
                signed_state_user_id = signed_state.get("uid")
                signed_state_next_url = _clean_next_url(signed_state.get("next"))
            except Exception:
                signed_state_user_id = None
                signed_state_next_url = ""

        next_url = signed_state_next_url or cookie_next_url

        redirect_uri = request.build_absolute_uri(reverse("ai_google_oauth_callback"))

        def _final_redirect(url: str, params: dict):
            if not url:
                return Response(params, status=status.HTTP_200_OK)
            parsed = urllib.parse.urlparse(url)
            existing_qs = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
            merged_qs = {**existing_qs, **params}
            new_url = urllib.parse.urlunparse(parsed._replace(query=urllib.parse.urlencode(merged_qs)))
            resp = HttpResponseRedirect(new_url)
            resp.delete_cookie(IA_GOOGLE_OAUTH_STATE_COOKIE, path="/")
            resp.delete_cookie(IA_GOOGLE_OAUTH_USER_COOKIE, path="/")
            resp.delete_cookie(IA_GOOGLE_OAUTH_NEXT_COOKIE, path="/")
            return resp

        if oauth_error:
            return _final_redirect(next_url, {"ok": "0", "error": oauth_error})

        if not code:
            return _final_redirect(next_url, {"ok": "0", "error": "missing_code"})

        if signed_state_user_id is None:
            if not state or not expected_state or state != expected_state:
                return _final_redirect(
                    next_url,
                    {
                        "ok": "0",
                        "error": "invalid_state",
                        "detail": "Inicia el flujo con POST /api/v1/ai/google/oauth/connect/ y luego redirige a auth_url.",
                    },
                )

        if signed_state_user_id is not None:
            user_id = signed_state_user_id
        else:
            try:
                payload = signing.loads(signed_user, salt="ia-google-oauth", max_age=900)
            except Exception:
                return _final_redirect(next_url, {"ok": "0", "error": "invalid_user"})

            user_id = payload.get("uid")
            if not user_id:
                return _final_redirect(next_url, {"ok": "0", "error": "invalid_user"})

        existing = CloudIntegration.objects.filter(user_id=user_id).exclude(provider=CloudIntegration.PROVIDER_GOOGLE_DRIVE).first()
        if existing:
            return _final_redirect(next_url, {"ok": "0", "error": "provider_locked"})

        try:
            token_data = _http_json(
                "https://oauth2.googleapis.com/token",
                method="POST",
                data={
                    "client_id": (getattr(settings, "GOOGLE_DRIVE_CLIENT_ID", "") or "").strip(),
                    "client_secret": (getattr(settings, "GOOGLE_DRIVE_CLIENT_SECRET", "") or "").strip(),
                    "code": code,
                    "grant_type": "authorization_code",
                    "redirect_uri": redirect_uri,
                },
            )
            access_token = (token_data.get("access_token") or "").strip()
            if not access_token:
                return _final_redirect(next_url, {"ok": "0", "error": "missing_access_token"})

            user_info = _http_json(
                "https://www.googleapis.com/oauth2/v2/userinfo",
                headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
            )
        except urllib.error.HTTPError:
            return _final_redirect(next_url, {"ok": "0", "error": "oauth_exchange_failed"})
        except Exception:
            return _final_redirect(next_url, {"ok": "0", "error": "oauth_exchange_failed"})

        integration, _ = CloudIntegration.objects.get_or_create(
            user_id=user_id,
            provider=CloudIntegration.PROVIDER_GOOGLE_DRIVE,
        )
        integration.account_email = user_info.get("email", "") or integration.account_email
        integration.access_token = access_token or integration.access_token
        incoming_refresh_token = (token_data.get("refresh_token") or "").strip()
        if incoming_refresh_token:
            integration.refresh_token = incoming_refresh_token
        expires_in = int(token_data.get("expires_in") or 3600)
        integration.token_expires_at = timezone.now() + timedelta(seconds=expires_in)
        integration.metadata = {
            **(integration.metadata or {}),
            "scope": token_data.get("scope", "") or integration.metadata.get("scope", ""),
            "token_type": token_data.get("token_type", ""),
        }
        # #1796: reconectar con éxito quita la marca de acceso rechazado.
        integration.metadata.pop("reconnect_required", None)
        integration.save()

        return _final_redirect(next_url, {"ok": "1", "provider": CloudIntegration.PROVIDER_GOOGLE_DRIVE})


class GoogleOAuthStatusAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        integration = CloudIntegration.objects.filter(
            user=request.user, provider=CloudIntegration.PROVIDER_GOOGLE_DRIVE
        ).first()
        if not integration:
            return Response({
                "ok": True, "connected": False, "provider": CloudIntegration.PROVIDER_GOOGLE_DRIVE,
                "reconnect_required": False,
            })

        scopes = integration.metadata.get("scope", "") if integration.metadata else ""
        return Response(
            {
                "ok": True,
                "connected": bool((integration.access_token or "").strip()),
                "provider": integration.provider,
                "account_email": integration.account_email,
                "token_expires_at": integration.token_expires_at,
                "has_refresh_token": bool((integration.refresh_token or "").strip()),
                "scope": scopes,
                # #1796: Google rechazó el acceso (``_marcar_reconexion``) y aún no se
                # reconecta. ``connected`` no cambia: solo dice que hay un token guardado.
                "reconnect_required": bool((integration.metadata or {}).get("reconnect_required")),
            }
        )


class GoogleOAuthDisconnectAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        CloudIntegration.objects.filter(user=request.user, provider=CloudIntegration.PROVIDER_GOOGLE_DRIVE).delete()
        return Response({"ok": True})


def _gmail_integration_or_error(user):
    integration = CloudIntegration.objects.filter(
        user=user, provider=CloudIntegration.PROVIDER_GOOGLE_DRIVE
    ).first()
    if not integration or not integration.access_token:
        return None, {
            "ok": False,
            "error": "Conecta tu cuenta de Google primero para usar Gmail.",
            "reconnect_required": True,
        }
    scopes = integration.metadata.get("scope", "") if integration.metadata else ""
    scopes_lower = (scopes or "").lower()
    if "gmail" not in scopes_lower:
        return None, {
            "ok": False,
            "error": "Se requieren permisos de Gmail. Desconecta y vuelve a conectar tu cuenta de Google.",
            "reconnect_required": True,
        }
    return integration, None


# #1790: Gmail responde los errores de Google como ``calendar/events`` (#1717). Antes
# cualquier ``HTTPError`` de Gmail era un 502 y un refresh fallido, un 500.
GMAIL_RECONECTAR = {
    "ok": False,
    "error": "Google rechazó el acceso a tu correo. Desconecta y vuelve a conectar tu cuenta de Google.",
    "reconnect_required": True,
}


def _token_de_gmail(integration, sin_respuesta):
    return _token_de_google(
        integration, reconectar=GMAIL_RECONECTAR, caida={"ok": False, "error": sin_respuesta}
    )


def _error_de_gmail(exc, *, integration, rechazo, sin_respuesta):
    return _error_de_google(
        exc, integration=integration, rechazo=rechazo, reconectar=GMAIL_RECONECTAR,
        caida={"ok": False, "error": sin_respuesta},
    )


def _gmail_headers_dict(message_payload: dict) -> dict:
    headers = {}
    for h in (message_payload.get("headers") or []):
        name = (h.get("name") or "").strip()
        value = h.get("value")
        if name:
            headers[name] = value
    return headers


def _gmail_decode_body(payload: dict) -> tuple[str, str]:
    def _decode_piece(data: str) -> str:
        if not data:
            return ""
        pad = "=" * (-len(data) % 4)
        try:
            return base64.urlsafe_b64decode((data + pad).encode("utf-8")).decode("utf-8", errors="replace")
        except Exception:
            return ""

    text_body = ""
    html_body = ""

    if "parts" in payload:
        for part in payload.get("parts") or []:
            mime = part.get("mimeType")
            body = part.get("body") or {}
            data = body.get("data")
            if mime == "text/plain" and isinstance(data, str):
                text_body += _decode_piece(data)
            elif mime == "text/html" and isinstance(data, str):
                html_body += _decode_piece(data)
            elif "parts" in part:
                sub_text, sub_html = _gmail_decode_body(part)
                text_body += sub_text
                html_body += sub_html
    else:
        body = payload.get("body") or {}
        data = body.get("data")
        mime = payload.get("mimeType")
        if isinstance(data, str):
            if mime == "text/html":
                html_body = _decode_piece(data)
            else:
                text_body = _decode_piece(data)

    return text_body, html_body


#: Detalles de Gmail pedidos a la vez (#1658): antes, uno tras otro (~21 llamadas
#: en serie, ~4 s por página). Acotado para no rebasar la cuota por usuario de Gmail.
GMAIL_DETALLES_EN_PARALELO = 8


def _gmail_resumen(msg_id, access_token):
    """Asunto, remitente, destinatario, fecha y extracto de un mensaje; solo ``id``
    si Gmail falla. Corre en un hilo: no toca la base."""
    try:
        msg_detail = _http_json(
            f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{msg_id}?format=metadata&metadataHeaders=Subject&metadataHeaders=From&metadataHeaders=Date&metadataHeaders=To",
            headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
        )
        headers = _gmail_headers_dict((msg_detail.get("payload") or {}))
        from_header = headers.get("From") or ""
        from_name = from_header.split("<")[0].strip().strip('"\'') if "<" in from_header else from_header
        return {
            "id": msg_detail.get("id") or msg_id,
            "threadId": msg_detail.get("threadId"),
            "snippet": msg_detail.get("snippet", ""),
            "subject": headers.get("Subject", "(Sin asunto)"),
            "from": from_name,
            "from_full": from_header,
            "to": headers.get("To", ""),
            "date": headers.get("Date", ""),
        }
    except Exception:
        return {"id": msg_id}


class GoogleGmailMessagesAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        integration, error = _gmail_integration_or_error(request.user)
        if error:
            return Response(error, status=status.HTTP_400_BAD_REQUEST)

        sin_respuesta = "Error al consultar Gmail."
        access_token, error = _token_de_gmail(integration, sin_respuesta)
        if error:
            return error
        max_results_raw = (request.query_params.get("maxResults") or "").strip()
        q = (request.query_params.get("q") or "").strip()
        page_token = (request.query_params.get("pageToken") or "").strip()

        max_results = 20
        if max_results_raw:
            try:
                max_results = int(max_results_raw)
            except Exception:
                max_results = 20
        max_results = max(1, min(max_results, 50))

        qp = {"maxResults": str(max_results)}
        if q:
            qp["q"] = q
        if page_token:
            qp["pageToken"] = page_token

        url = "https://gmail.googleapis.com/gmail/v1/users/me/messages?" + urllib.parse.urlencode(qp, quote_via=urllib.parse.quote)
        try:
            response = _http_json(
                url,
                headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
            )
        except urllib.error.HTTPError as e:
            return _error_de_gmail(
                e, integration=integration, rechazo="Gmail rechazó los parámetros de la consulta.",
                sin_respuesta=sin_respuesta,
            )
        except Exception:
            return Response({"ok": False, "error": "Error inesperado al consultar Gmail."}, status=status.HTTP_502_BAD_GATEWAY)

        # Detalles en paralelo y en el orden de la lista de Gmail (``map`` lo conserva).
        ids = [msg.get("id") for msg in response.get("messages") or [] if msg.get("id")]
        items = []
        if ids:
            with ThreadPoolExecutor(max_workers=min(GMAIL_DETALLES_EN_PARALELO, len(ids))) as pool:
                items = list(pool.map(lambda msg_id: _gmail_resumen(msg_id, access_token), ids))

        return Response(
            {
                "ok": True,
                "messages": items,
                "nextPageToken": response.get("nextPageToken"),
                "resultSizeEstimate": response.get("resultSizeEstimate"),
            }
        )


class GoogleGmailMessageDetailAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, msg_id: str):
        integration, error = _gmail_integration_or_error(request.user)
        if error:
            return Response(error, status=status.HTTP_400_BAD_REQUEST)

        sin_respuesta = "No pude cargar el correo."
        access_token, error = _token_de_gmail(integration, sin_respuesta)
        if error:
            return error
        try:
            msg_detail = _http_json(
                f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{msg_id}",
                headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
            )
        except urllib.error.HTTPError as e:
            return _error_de_gmail(
                e, integration=integration, rechazo="Gmail rechazó el identificador del correo.",
                sin_respuesta=sin_respuesta,
            )
        except Exception:
            return Response({"ok": False, "error": "Error inesperado al cargar el correo."}, status=status.HTTP_502_BAD_GATEWAY)

        payload = msg_detail.get("payload") or {}
        headers = _gmail_headers_dict(payload)
        from_header = headers.get("From") or ""
        from_name = from_header.split("<")[0].strip().strip('"\'') if "<" in from_header else from_header
        text_body, html_body = _gmail_decode_body(payload)

        return Response(
            {
                "ok": True,
                "email": {
                    "id": msg_detail.get("id") or msg_id,
                    "threadId": msg_detail.get("threadId"),
                    "labelIds": msg_detail.get("labelIds") or [],
                    "snippet": msg_detail.get("snippet", ""),
                    "subject": headers.get("Subject", "(Sin asunto)"),
                    "from": from_name,
                    "from_full": from_header,
                    "to": headers.get("To", ""),
                    "date": headers.get("Date", ""),
                    "body_text": text_body,
                    "body_html": html_body,
                },
            }
        )


# Gmail impone un tope de ~25 MB por mensaje. Aplicamos el límite sobre el
# contenido decodificado de los adjuntos para rechazar payloads excesivos
# antes de construir el mensaje y evitar un fallo opaco en la API de Gmail.
GMAIL_MAX_ATTACHMENTS_BYTES = 25 * 1024 * 1024  # 25 MiB


def _parse_gmail_attachments(raw_attachments):
    """Valida y decodifica los adjuntos de la petición de envío de Gmail.

    Devuelve una tupla (parsed, error):
      - En éxito, `parsed` es una lista de tuplas
        (filename, maintype, subtype, data_bytes) y `error` es None.
      - Si algo falla, `parsed` es None y `error` es un dict listo para
        responder con HTTP 400.

    Un `raw_attachments` ausente/None/vacío devuelve ([], None) — es decir,
    no altera en absoluto el comportamiento actual del endpoint.
    """
    if raw_attachments in (None, ""):
        return [], None
    if not isinstance(raw_attachments, (list, tuple)):
        return None, {"ok": False, "error": "attachments debe ser una lista."}

    parsed = []
    total_bytes = 0
    for idx, item in enumerate(raw_attachments, start=1):
        if not isinstance(item, dict):
            return None, {"ok": False, "error": f"El adjunto #{idx} es inválido: se esperaba un objeto."}

        filename = item.get("filename")
        mime_type = item.get("mimeType")
        content = item.get("content")

        if not isinstance(filename, str) or not filename.strip():
            return None, {"ok": False, "error": f"El adjunto #{idx} requiere 'filename' (texto)."}
        if not isinstance(mime_type, str) or not mime_type.strip():
            return None, {"ok": False, "error": f"El adjunto #{idx} ('{filename}') requiere 'mimeType' (texto)."}
        if not isinstance(content, str) or not content.strip():
            return None, {"ok": False, "error": f"El adjunto #{idx} ('{filename}') requiere 'content' (base64)."}

        # Acepta base64 puro o un data URI ("data:application/pdf;base64,....").
        b64 = content.strip()
        if b64.startswith("data:") and "base64," in b64:
            b64 = b64.split("base64,", 1)[1]
        b64 = "".join(b64.split())  # elimina espacios y saltos de línea

        try:
            data = base64.b64decode(b64, validate=True)
        except (binascii.Error, ValueError):
            return None, {
                "ok": False,
                "error": f"No se pudo decodificar el adjunto #{idx} ('{filename}'): contenido base64 inválido.",
            }
        if not data:
            return None, {
                "ok": False,
                "error": f"El adjunto #{idx} ('{filename}') está vacío tras decodificar.",
            }

        total_bytes += len(data)
        if total_bytes > GMAIL_MAX_ATTACHMENTS_BYTES:
            return None, {
                "ok": False,
                "error": (
                    "Los adjuntos superan el límite de 25 MB por mensaje que impone Gmail "
                    f"(máximo {GMAIL_MAX_ATTACHMENTS_BYTES} bytes decodificados)."
                ),
            }

        maintype, _, subtype = mime_type.strip().partition("/")
        if not subtype:
            maintype, subtype = "application", "octet-stream"

        parsed.append((filename.strip(), maintype, subtype, data))

    return parsed, None


# #1901: documento del ERP que manda el correo (``documento_tipo`` + ``documento_id``,
# opcionales: los dos o ninguno). Sin documento es la redacción libre, sin códigos.


@dataclass(frozen=True)
class _DocumentoDeCorreo:
    #: Tuplas de códigos: basta uno de cada tupla y se exigen todas (``exigir_codigo``).
    codigos: tuple
    #: ``user -> queryset``: el alcance del detalle de su módulo.
    visibles: Callable
    no_encontrado: str


def _facturas_visibles(user):
    """El alcance de ``GET /finanzas/facturas/{id}/``: empresa activa y, salvo superusuario
    y admin de empresa, sólo sus sucursales (#753)."""
    return por_sucursal_finanzas(_aplicar_scope_empresa_finanzas(Factura.objects.all(), user), user, "sucursal")


def _ordenes_compra_visibles(user):
    """El alcance de ``OrdenCompraViewSet``: las activas de la empresa activa, superusuario
    incluido, sin acotar por sucursal."""
    return OrdenCompra.objects.filter(activo=True, empresa_id__in=empresa_ids_lectura(user))


#: Por tipo: los códigos con que el front ofrece «Enviar correo» de ese documento (mismos
#: que sus pantallas en ``routePermissions.ts``), su alcance y el mensaje del 404.
DOCUMENTOS_DE_CORREO = {
    # ``canSendInvoiceEmail``: leer Facturación (su código o ``R-CONTABILIDAD``, como
    # ``PermisoFinanzas``) y ``E-FIN-FACTURAS``, el permiso de «Enviar CFDI» (EC-1106).
    "factura": _DocumentoDeCorreo(
        codigos=(("R-CONTABILIDAD-FACTURACION", "R-CONTABILIDAD"), ("E-FIN-FACTURAS",)),
        visibles=_facturas_visibles,
        no_encontrado="Factura no encontrada.",
    ),
    # El menú de ``/sales/quotes`` lo ofrece a quien ve la cotización: sus códigos de lectura.
    "cotizacion": _DocumentoDeCorreo(
        codigos=(CODIGOS_COTIZACIONES,),
        visibles=lambda user: cotizaciones_visibles(cotizaciones_base(), user),
        no_encontrado="Cotización no encontrada.",
    ),
    # El listado de ``/procurement/purchase-orders`` (``R-COMPRAS-OC``) lo ofrece a quien ve la OC.
    "orden_compra": _DocumentoDeCorreo(
        codigos=(("R-COMPRAS-OC",),),
        visibles=_ordenes_compra_visibles,
        no_encontrado="Orden de compra no encontrada.",
    ),
}


class DocumentoDeCorreoSerializer(serializers.Serializer):
    """``documento_tipo`` y ``documento_id`` de ``gmail/send/`` (#1901). ``null`` cuenta
    como ausente; si llega uno solo, el 400 va en el que falta."""

    documento_tipo = serializers.ChoiceField(
        choices=tuple(DOCUMENTOS_DE_CORREO), required=False, allow_null=True,
        error_messages={"invalid_choice": (
            "Tipo de documento inválido: \"{input}\". Valores permitidos: " + ", ".join(DOCUMENTOS_DE_CORREO) + "."
        )},
    )
    documento_id = serializers.IntegerField(min_value=1, max_value=ENTERO_MAXIMO, required=False, allow_null=True)

    def validate(self, attrs):
        tipo, documento_id = attrs.get("documento_tipo"), attrs.get("documento_id")
        if tipo is not None and documento_id is None:
            raise serializers.ValidationError({"documento_id": ["Requerido cuando se envía `documento_tipo`."]})
        if documento_id is not None and tipo is None:
            raise serializers.ValidationError({"documento_tipo": ["Requerido cuando se envía `documento_id`."]})
        return attrs


def _exigir_documento_de_correo(request):
    """#1901: con documento, 400 si ``documento_tipo``/``documento_id`` no vienen bien, 403
    sin los códigos de su tipo y 404 si no existe o no está en el alcance del usuario (la
    misma respuesta: no revela cuál). El permiso va antes que el alcance. Sin documento no
    hace nada ni consulta la BD."""
    datos = DocumentoDeCorreoSerializer(data=request.data)
    datos.is_valid(raise_exception=True)
    tipo = datos.validated_data.get("documento_tipo")
    if tipo is None:
        return
    documento = DOCUMENTOS_DE_CORREO[tipo]
    for codigos in documento.codigos:
        exigir_codigo(request, *codigos)
    if not documento.visibles(request.user).filter(pk=datos.validated_data["documento_id"]).exists():
        raise NotFound(documento.no_encontrado)


class GoogleGmailSendAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        # #1901: el documento que se envía, antes que todo lo demás y sin tocar Google.
        _exigir_documento_de_correo(request)

        integration, error = _gmail_integration_or_error(request.user)
        if error:
            return Response(error, status=status.HTTP_400_BAD_REQUEST)

        to_email = (request.data.get("to") or "").strip()
        subject = (request.data.get("subject") or "(Sin asunto)").strip()
        body = request.data.get("body") or ""
        html_body = request.data.get("html") or ""

        if not to_email or not str(body).strip():
            return Response({"ok": False, "error": "to y body son requeridos."}, status=status.HTTP_400_BAD_REQUEST)

        attachments, attach_error = _parse_gmail_attachments(request.data.get("attachments"))
        if attach_error:
            return Response(attach_error, status=status.HTTP_400_BAD_REQUEST)

        # Ya validada la petición, como ``calendar/events``: una inválida no refresca el token.
        sin_respuesta = "Error al enviar el correo."
        access_token, error = _token_de_gmail(integration, sin_respuesta)
        if error:
            return error

        try:
            message = EmailMessage()
            message["To"] = to_email
            message["From"] = integration.account_email or ""
            message["Subject"] = subject

            if html_body:
                message.set_content(str(body) or "Cotización adjunta.")
                message.add_alternative(str(html_body), subtype='html')
            else:
                message.set_content(str(body))

            # add_attachment promueve automáticamente el mensaje a
            # multipart/mixed, conservando el cuerpo texto/HTML como primera parte.
            for filename, maintype, subtype, data in attachments:
                message.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)

            encoded_message = base64.urlsafe_b64encode(message.as_bytes()).decode("utf-8")

            sent = _http_json(
                "https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
                method="POST",
                headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
                json_data={"raw": encoded_message},
            )
        except urllib.error.HTTPError as e:
            return _error_de_gmail(
                e, integration=integration,
                rechazo="Gmail rechazó el correo. Revisa el destinatario y el contenido.",
                sin_respuesta=sin_respuesta,
            )
        except Exception:
            return Response({"ok": False, "error": "Error inesperado al enviar el correo."}, status=status.HTTP_502_BAD_GATEWAY)

        return Response({"ok": True, "message": {"id": sent.get("id"), "threadId": sent.get("threadId")}}, status=status.HTTP_201_CREATED)

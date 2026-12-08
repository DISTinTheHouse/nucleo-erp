from nucleo.middleware import ip_auditoria
import logging
import json

from django.contrib import messages
from django.shortcuts import redirect
from django.views.generic.edit import BaseDeleteView

from nucleo.borrado import ERRORES_DE_BORRADO, mensaje_borrado_protegido

logger = logging.getLogger('audit_logger')

class AuditLogMixin:
    """
    Mixin para registrar acciones de creación, edición y eliminación en los logs de auditoría.
    Ahora soporta detección de cambios en campos específicos (UPDATE).
    """
    def get_object(self, queryset=None):
        obj = super().get_object(queryset)
        # Guardamos el estado inicial para comparar después
        if self.request.method in ['POST', 'PUT', 'PATCH']:
            self._initial_state = self._get_model_state(obj)
        return obj

    def form_valid(self, form):
        if isinstance(self, BaseDeleteView):
            return self._borrar_y_auditar(form)
        if not hasattr(form, 'instance'):
            return super().form_valid(form)

        is_creation = not form.instance.pk

        changes = {}
        if not is_creation and hasattr(self, '_initial_state'):
            current_state = form.cleaned_data
            for field, value in current_state.items():
                old_value = self._initial_state.get(field)
                if old_value != value and old_value is not None:
                    changes[field] = {'from': str(old_value), 'to': str(value)}

        response = super().form_valid(form)

        action = 'CREATE' if is_creation else 'UPDATE'
        self.log_audit_action(form.instance, action, changes if action == 'UPDATE' else None)
        return response

    def delete(self, request, *args, **kwargs):
        self.object = self.get_object()
        response = super().delete(request, *args, **kwargs)
        self.log_audit_action(self.object, 'DELETE')
        return response

    def _borrar_y_auditar(self, form):
        """Desde Django 4.0, ``DeleteView`` borra en ``post`` → ``form_valid``; ``delete()``
        solo corre con un DELETE HTTP, que los formularios del Web Core nunca mandan, así
        que sus borrados no quedaban auditados (#1712). Si algo ligado lo impide,
        ``collect`` falla antes de borrar nada: aviso y de regreso al listado, sin 500."""
        obj = self.object
        pk = obj.pk
        try:
            response = super().form_valid(form)
        except ERRORES_DE_BORRADO as exc:
            messages.error(self.request, mensaje_borrado_protegido(exc))
            return redirect(self.get_success_url())
        obj.pk = pk  # ``delete()`` lo deja en None; la auditoría lo necesita
        self.log_audit_action(obj, 'DELETE')
        return response

    def _get_model_state(self, obj):
        # Captura el estado actual de los campos del modelo
        state = {}
        for field in obj._meta.fields:
            try:
                state[field.name] = getattr(obj, field.name)
            except:
                pass
        return state

    def log_audit_action(self, obj, action, changes=None):
        from auditoria.models import AuditoriaEvento
        
        user = self.request.user
        if not user.is_authenticated:
            return

        # La empresa del objeto; el alta o edición de una empresa va a ella misma (ya
        # borrada no existe). Si no, la empresa activa del usuario: antes se leía
        # ``empresa_actual``, que ``Usuario`` no tiene, y p. ej. las monedas no se
        # auditaban (#1712).
        empresa = getattr(obj, 'empresa', None)
        if not empresa and obj._meta.model_name == 'empresa' and action != 'DELETE':
            empresa = obj
        if not empresa:
            empresa = getattr(user, 'empresa', None)

        if not empresa:
            # Si no hay contexto de empresa, no podemos guardar en AuditoriaEvento (requiere FK)
            # Fallback a log normal o ignorar
            logger.warning(f"No se pudo auditar {action} en {obj} - Falta Empresa")
            return

        ip = ip_auditoria(self.request)
        user_agent = self.request.META.get('HTTP_USER_AGENT', '')[:200] # Truncar si es necesario

        antes = None
        despues = None

        if changes:
             antes = {k: v['from'] for k, v in changes.items()}
             despues = {k: v['to'] for k, v in changes.items()}
        
        try:
            AuditoriaEvento.objects.create(
                empresa=empresa,
                usuario=user,
                modulo=obj._meta.app_label, # o verbose_name
                accion=action,
                tabla=obj._meta.db_table,
                id_registro=str(obj.pk),
                antes_json=antes,
                despues_json=despues,
                ip=ip,
                user_agent=user_agent
            )
        except Exception as e:
            logger.error(f"Error guardando auditoria DB: {e}")
